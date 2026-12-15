"""验证 schema_version = 2 配置加载、环境变量插值、专用决策门控、存储留存与友好报错。"""

from __future__ import annotations

from importlib.resources import files
from pathlib import Path
from types import MappingProxyType

import pytest
from pydantic import SecretStr, ValidationError

from purrcept_engine.app.config import (
    CURRENT_SCHEMA_VERSION,
    DecisionModelSettings,
    EngineConfig,
    ExecutionSettings,
    GenerationModelSettings,
    HostSettings,
    StorageSettings,
    SubjectSettings,
    expand_env_vars,
    load_config,
)
from purrcept_engine.errors import ConfigError


def _configuration() -> dict[str, object]:
    return {
        "schema_version": CURRENT_SCHEMA_VERSION,
        "models": {
            "local": {
                "kind": "generation",
                "model": "fixture-generation",
                "api_base": "http://127.0.0.1:4000/v1",
                "api_key": "fixture-secret",
                "context_window": 32000,
                "max_output_tokens": 4096,
            },
            "gate": {
                "kind": "decision",
                "model": "fixture-decision",
                "api_base": "http://127.0.0.1:4001/v1",
                "api_key": "fixture-gate-secret",
                "input_limit": 8192,
            },
        },
        "subject": {
            "foreground": "local",
            "attention": "gate",
        },
    }


def test_configuration_resolves_and_freezes_startup_snapshot(tmp_path: Path) -> None:
    raw = _configuration()
    config = EngineConfig.validate(raw, base_dir=tmp_path)
    raw.clear()

    assert config.schema_version == 2
    assert config.host.data_dir == tmp_path / ".purrcept-engine"
    assert config.logging.level == "INFO"
    assert config.subject.foreground == "local"
    assert config.subject.attention == "gate"
    assert not hasattr(config.subject, "reflection")
    assert not hasattr(config.subject, "behavior_review_enabled")
    assert config.subject.foreground_retry.attempts == 2
    assert config.subject.foreground_retry.attempt_seconds == 240
    assert config.subject.foreground_retry.total_seconds == 420
    assert config.subject.summary_retry.attempts == 2
    assert config.subject.attention_retry.attempt_seconds == 5
    assert config.subject.attention_retry.total_seconds == 8
    assert config.subject.foreground_turn.max_requests == 24
    assert config.subject.foreground_turn.total_seconds == 1200
    assert config.subject.proactive_thinking is False
    assert config.subject.proactive_idle_seconds == 600
    assert config.storage == StorageSettings()
    assert config.storage.history_retention_days == 60
    assert config.storage.evidence_ttl_hours == 24
    assert config.storage.evidence_max_mb == 32
    assert config.storage.media_retention_days == 14
    assert config.storage.audio_retention_days == 3
    assert config.storage.media_max_mb == 512
    assert config.storage.debug_trace_max_count == 100
    assert config.storage.debug_trace_max_mb == 32
    assert config.storage.debug_trace_ttl_hours == 48
    assert config.storage.maintenance_interval_minutes == 15
    assert config.execution.worker_memory_bytes == 512 * 1024 * 1024
    assert config.execution.pending_input_bytes == 256 * 1024 * 1024
    assert config.activities.initial_seconds == 3600
    assert config.context.page_chars == 8000
    assert config.models["local"].supports_contents == ("text",)
    assert isinstance(config.models, MappingProxyType)


def test_minimal_single_model_config_infers_defaults_and_local_no_auth(tmp_path: Path) -> None:
    """省略 schema_version、kind、本机 api_key 与 attention 时采用合理默认值。"""
    minimal = {
        "models": {
            "main": {
                "model": "openai/qwen2.5:14b",
                "api_base": "http://127.0.0.1:11434/v1",
            }
        },
        "subject": {
            "foreground": "main",
        },
    }
    config = EngineConfig.validate(minimal, base_dir=tmp_path)
    main_model = config.models["main"]
    assert config.schema_version == 2
    assert isinstance(main_model, GenerationModelSettings)
    assert main_model.context_window == 64000
    assert main_model.max_output_tokens == 16384
    assert main_model.reasoning_effort is None
    assert main_model.api_key.get_secret_value() == "local-no-auth"
    assert config.subject.attention is None


@pytest.mark.parametrize(
    ("override", "expected"),
    [
        ({}, (2, 5, 8)),
        ({"attempts": 1}, (1, 5, 8)),
        ({"attempt_seconds": 3.0}, (2, 3, 8)),
        ({"attempts": 3, "attempt_seconds": 4.0, "total_seconds": 11.0}, (3, 4, 11)),
    ],
)
def test_partial_attention_retry_preserves_short_deadlines(
    override: dict[str, int | float], expected: tuple[int, int, int]
) -> None:
    """判断重试的部分配置不能继承前台几分钟的超时。"""
    subject = SubjectSettings.model_validate({"foreground": "main", "attention_retry": override})
    retry = subject.attention_retry
    assert (retry.attempts, retry.attempt_seconds, retry.total_seconds) == expected


def test_small_window_only_limits_implicit_output() -> None:
    """小窗口保留输入空间；显式输出限额必须原样保留或明确拒绝。"""
    data = {"model": "local", "api_key": "synthetic", "context_window": 8192}
    assert GenerationModelSettings.model_validate(data).max_output_tokens == 8192 // 3
    explicit = GenerationModelSettings.model_validate({**data, "max_output_tokens": 4096})
    assert explicit.max_output_tokens == 4096
    with pytest.raises(ValidationError, match="max_output_tokens"):
        GenerationModelSettings.model_validate({**data, "max_output_tokens": 8192})


def test_attention_requires_dedicated_decision_model(tmp_path: Path) -> None:
    """subject.attention 只允许引用 kind = 'decision' 模型，拒绝生成模型回退。"""
    raw = {
        "schema_version": 2,
        "models": {
            "main": {
                "model": "openai/deepseek-chat",
                "api_base": "http://127.0.0.1:4000/v1",
            },
        },
        "subject": {
            "foreground": "main",
            "attention": "main",
        },
    }
    with pytest.raises(ConfigError, match="专用决策模型"):
        EngineConfig.validate(raw, base_dir=tmp_path)


def test_decision_model_defaults_and_local_or_no_auth_providers() -> None:
    """专用决策模型默认 input_limit=12000、supports_contents=('text','image') 且支持本地免密。"""
    local_decision = DecisionModelSettings.model_validate(
        {
            "kind": "decision",
            "model": "openai/jev-local",
            "api_base": "http://127.0.0.1:8080/v1",
        }
    )
    assert local_decision.input_limit == 12000
    assert local_decision.supports_contents == ("text", "image")
    assert local_decision.api_key.get_secret_value() == "local-no-auth"

    ollama_decision = DecisionModelSettings.model_validate(
        {
            "kind": "decision",
            "model": "ollama/jev-1.13",
        }
    )
    assert ollama_decision.api_base is None
    assert ollama_decision.api_key.get_secret_value() == ""


def test_schema_version_rejects_future_and_explicit_v1(tmp_path: Path) -> None:
    future = _configuration()
    future["schema_version"] = 3
    with pytest.raises(ConfigError, match="升级 purrcept-engine"):
        EngineConfig.validate(future, base_dir=tmp_path)

    legacy = _configuration()
    legacy["schema_version"] = 1
    with pytest.raises(ConfigError, match="purrcept-engine migrate"):
        EngineConfig.validate(legacy, base_dir=tmp_path)

    for bad in (0, -1, True, "2"):
        invalid = _configuration()
        invalid["schema_version"] = bad
        with pytest.raises(ConfigError):
            EngineConfig.validate(invalid, base_dir=tmp_path)


def test_storage_settings_allows_zero_trace_limits_and_rejects_invalid_values(
    tmp_path: Path,
) -> None:
    raw = _configuration()
    raw["storage"] = {
        "history_retention_days": 90,
        "debug_trace_max_count": 0,
        "debug_trace_max_mb": 0,
        "maintenance_interval_minutes": 30,
    }
    config = EngineConfig.validate(raw, base_dir=tmp_path)
    assert config.storage.history_retention_days == 90
    assert config.storage.debug_trace_max_count == 0
    assert config.storage.debug_trace_max_mb == 0
    assert config.storage.maintenance_interval_minutes == 30

    for bad_storage in (
        {"history_retention_days": 0},
        {"media_max_mb": -1},
        {"debug_trace_max_count": -1},
        {"evidence_ttl_hours": True},
    ):
        bad = _configuration()
        bad["storage"] = bad_storage
        with pytest.raises(ConfigError):
            EngineConfig.validate(bad, base_dir=tmp_path)


def test_unknown_fields_report_typo_suggestions_and_v1_migration_hints(tmp_path: Path) -> None:
    typo_subject = _configuration()
    typo_subject["subject"] = {"foreground": "local", "forground": "local"}
    with pytest.raises(ConfigError, match="`foreground`"):
        EngineConfig.validate(typo_subject, base_dir=tmp_path)

    typo_storage = _configuration()
    typo_storage["storage"] = {"history_retention_day": 30}
    with pytest.raises(ConfigError, match="`history_retention_days`"):
        EngineConfig.validate(typo_storage, base_dir=tmp_path)

    legacy_diag = _configuration()
    legacy_diag["diagnostics"] = {"retention_days": 7}
    with pytest.raises(ConfigError, match="purrcept-engine migrate"):
        EngineConfig.validate(legacy_diag, base_dir=tmp_path)

    legacy_reflection = _configuration()
    legacy_reflection["subject"] = {"foreground": "local", "reflection": "local"}
    with pytest.raises(ConfigError, match="purrcept-engine migrate"):
        EngineConfig.validate(legacy_reflection, base_dir=tmp_path)

    legacy_review = _configuration()
    legacy_review["subject"] = {"foreground": "local", "behavior_review_enabled": False}
    with pytest.raises(ConfigError, match="purrcept-engine migrate"):
        EngineConfig.validate(legacy_review, base_dir=tmp_path)


def test_model_endpoint_can_be_omitted_without_weakening_explicit_url_validation(
    tmp_path: Path,
) -> None:
    config = EngineConfig.validate(
        {
            "schema_version": 2,
            "models": {
                "main": {"model": "gemini/gemini-2.5-flash", "api_key": "synthetic-key"},
                "gate": {
                    "kind": "decision",
                    "model": "typesafe/jev-1.13.0",
                    "api_key": "synthetic-key",
                },
            },
            "subject": {"foreground": "main", "attention": "gate"},
        },
        base_dir=tmp_path,
    )
    assert config.models["main"].api_base is None
    assert config.models["gate"].api_base is None
    with pytest.raises(ValidationError):
        GenerationModelSettings.model_validate(
            {"model": "openai/test", "api_key": "synthetic-key", "api_base": ""}
        )
    with pytest.raises(ValidationError, match="api_key"):
        GenerationModelSettings.model_validate({"model": "openai/test"})


def test_environment_variable_interpolation_and_missing_var_error(tmp_path: Path) -> None:
    toml_file = tmp_path / "purrcept.toml"
    toml_file.write_text(
        """
schema_version = 2

[logging]
level = "${LOG_LEVEL:-debug}"

[models.main]
model = "openai/deepseek-chat"
api_base = "${CUSTOM_BASE:-https://api.deepseek.com/v1}"
api_key = "${DEEPSEEK_API_KEY}"
reasoning_effort = "${EFFORT:-high}"

[subject]
foreground = "main"

[subject.character]
notes = "价格符号转义 $$100"
""",
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match="DEEPSEEK_API_KEY"):
        load_config(toml_file, environ={})

    loaded = load_config(toml_file, environ={"DEEPSEEK_API_KEY": "sk-live-test-key"})
    assert loaded.logging.level == "DEBUG"
    model = loaded.models["main"]
    assert isinstance(model, GenerationModelSettings)
    assert model.api_base == "https://api.deepseek.com/v1"
    assert model.api_key.get_secret_value() == "sk-live-test-key"
    assert model.reasoning_effort == "high"
    assert loaded.subject.character.notes == "价格符号转义 $100"


@pytest.mark.parametrize("settings", [GenerationModelSettings, DecisionModelSettings])
def test_model_proxy_accepts_http_and_rejects_unsupported_or_ambiguous_urls(
    settings: type[GenerationModelSettings] | type[DecisionModelSettings],
) -> None:
    """显式代理在启动时校验，避免 SOCKS 依赖或错填服务地址导致运行期失败。"""
    values: dict[str, object] = {
        "kind": "decision" if settings is DecisionModelSettings else "generation",
        "model": "synthetic-model",
        "api_key": "synthetic-key",
        "input_limit": 8192,
    }
    assert settings.model_validate(values).proxy is None
    for proxy in ("http://127.0.0.1:10808", "https://proxy.invalid:8443"):
        assert settings.model_validate({**values, "proxy": proxy}).proxy == proxy
    for proxy in (
        "",
        "127.0.0.1:10808",
        "socks5://127.0.0.1:10808",
        "http://user:password@proxy.invalid",
        "http://proxy.invalid:invalid",
        "http://proxy.invalid?token=secret",
        "http://proxy.invalid#fragment",
        "http://proxy.invalid/path",
    ):
        with pytest.raises(ValidationError):
            settings.model_validate({**values, "proxy": proxy})


def test_models_mapping_and_values_are_immutable(tmp_path: Path) -> None:
    config = EngineConfig.validate(_configuration(), base_dir=tmp_path)
    with pytest.raises(ValidationError, match="frozen"):
        config.models["local"].model = "replacement"
    assert "fixture-secret" not in config.model_dump_json()
    assert "fixture-secret" not in repr(config)


def test_programmatic_construction_requires_explicit_relative_base(tmp_path: Path) -> None:
    model = GenerationModelSettings(
        kind="generation",
        model="fixture",
        api_base="http://127.0.0.1:4000/v1",
        api_key=SecretStr("fixture-secret"),
        context_window=32000,
        max_output_tokens=4096,
    )
    config = EngineConfig(
        host=HostSettings(data_dir=Path("state")),
        models={"local": model},
        subject=SubjectSettings(foreground="local"),
    )
    with pytest.raises(ConfigError, match="base_dir"):
        config.resolve()
    assert config.resolve(base_dir=tmp_path).host.data_dir == tmp_path / "state"


@pytest.mark.parametrize(
    "section",
    [
        {"host": {"close_seconds": 0}},
        {"host": {"close_seconds": float("inf")}},
        {"host": {"close_seconds": "30"}},
        {"console": "true"},
        {"logging": {"level": "VERBOSE"}},
        {"execution": {"max_workers": True}},
        {"execution": {"max_calls": -1}},
        {"context": {"summary_trigger": 0.5, "summary_target": 0.8}},
        {"context": {"media_cleanup_threshold_mb": 0}},
        {"context": {"media_cleanup_threshold_mb": True}},
        {"activities": {"initial_seconds": 3601, "max_remaining_seconds": 3600}},
        {"subject": {"foreground": "missing"}},
        {"subject": {"foreground": "gate"}},
        {"subject": {"foreground": "local", "attention": "missing"}},
        {"subject": {"foreground": "local", "summary": "local"}},
        {"unrecognized": True},
        {"plugins": [{"id": "unknown", "entrypoint": "unknown:plugin", "enabled": True}]},
    ],
)
def test_invalid_shapes_and_relationships_are_rejected(
    section: dict[str, object], tmp_path: Path
) -> None:
    raw = _configuration()
    raw.update(section)
    with pytest.raises(ConfigError):
        EngineConfig.validate(raw, base_dir=tmp_path)


def test_frame_must_leave_room_for_protocol_envelope() -> None:
    with pytest.raises(ValidationError, match="协议帧"):
        ExecutionSettings(frame_bytes=1024 * 1024)


@pytest.mark.parametrize(
    "changes",
    [
        {"api_base": "https://api.openai.com/v1", "api_key": ""},
        {"api_base": "https://api.openai.com/v1", "api_key": "   "},
        {"api_base": "localhost:4000"},
        {"api_base": "http://account:password@localhost:4000/v1"},
        {"api_base": "http://localhost:bad-port/v1"},
        {"context_window": True},
        {"max_output_tokens": 32000},
        {"capacity_rule": "removed-rule"},
        {"media_rule": "removed-rule"},
        {"temperature": 0.7},
        {"reasoning_effort": " "},
        {"reasoning_effort": 1},
    ],
)
def test_model_boundaries_reject_remote_empty_key_and_bad_urls(
    changes: dict[str, object],
) -> None:
    values: dict[str, object] = {
        "kind": "generation",
        "model": "fixture",
        "api_base": "http://127.0.0.1:4000/v1",
        "api_key": "fixture-secret",
        "context_window": 32000,
        "max_output_tokens": 4096,
    }
    values.update(changes)
    with pytest.raises(ValidationError):
        GenerationModelSettings.model_validate(values)


@pytest.mark.parametrize(
    "field, value", [("max_output_tokens", 4096), ("reasoning_effort", "high")]
)
def test_decision_configuration_rejects_generation_fields(field: str, value: object) -> None:
    with pytest.raises(ValidationError, match=field):
        DecisionModelSettings.model_validate(
            {
                "kind": "decision",
                "model": "fixture",
                "api_base": "http://127.0.0.1:4001/v1",
                "api_key": "fixture-secret",
                "input_limit": 8192,
                field: value,
            }
        )


def test_supported_content_declarations_for_generation_and_decision() -> None:
    gen_values: dict[str, object] = {
        "kind": "generation",
        "model": "fixture",
        "api_base": "http://127.0.0.1:4000/v1",
        "api_key": "fixture-secret",
        "context_window": 32000,
        "max_output_tokens": 4096,
    }
    assert GenerationModelSettings.model_validate(gen_values).supports_contents == ("text",)
    declared = ["text", "image", "audio", "video"]
    gen_values["supports_contents"] = declared
    gen_cfg = GenerationModelSettings.model_validate(gen_values)
    declared.clear()
    assert gen_cfg.supports_contents == ("text", "image", "audio", "video")
    assert gen_cfg.model_dump(mode="json")["supports_contents"] == [
        "text",
        "image",
        "audio",
        "video",
    ]

    dec_values: dict[str, object] = {
        "kind": "decision",
        "model": "fixture",
        "api_base": "http://127.0.0.1:4001/v1",
        "api_key": "fixture-secret",
    }
    assert DecisionModelSettings.model_validate(dec_values).supports_contents == ("text", "image")
    dec_values["supports_contents"] = ["text"]
    assert DecisionModelSettings.model_validate(dec_values).supports_contents == ("text",)


@pytest.mark.parametrize(
    "value",
    [
        [],
        ["image"],
        ["text", "audio"],
        ["text", "video"],
        ["text", "text"],
        ["text", "pdf"],
        ["text", 1],
        "text",
        True,
    ],
)
def test_decision_supported_content_declaration_rejects_invalid_values(value: object) -> None:
    with pytest.raises(ValidationError):
        DecisionModelSettings.model_validate(
            {
                "kind": "decision",
                "model": "fixture",
                "api_base": "http://127.0.0.1:4000/v1",
                "api_key": "fixture-secret",
                "input_limit": 8192,
                "supports_contents": value,
            }
        )


def test_toml_syntax_error_reports_line_number_and_conflict_hint_without_echoing_secret(
    tmp_path: Path,
) -> None:
    raw = _configuration()
    raw["host"] = {"close_seconds": "private-account-material"}
    with pytest.raises(ConfigError) as captured:
        EngineConfig.validate(raw, base_dir=tmp_path)
    assert "host.close_seconds" in str(captured.value)
    assert "private-account-material" not in str(captured.value)

    invalid_path = tmp_path / "invalid.toml"
    invalid_path.write_text('api_key = "private-account-material\n', encoding="utf-8")
    with pytest.raises(ConfigError) as syntax_error:
        load_config(invalid_path)
    assert "第 1 行第 " in str(syntax_error.value) and " 列" in str(syntax_error.value)
    assert "private-account-material" not in str(syntax_error.value)

    conflict_path = tmp_path / "conflict.toml"
    conflict_body = 'plugins = []\n\n[[plugins]]\ninstance_id = "bed"\nentry = "bed"\n'
    conflict_path.write_text(conflict_body, encoding="utf-8")
    with pytest.raises(ConfigError, match="删除顶部的 `plugins = \\[\\]`"):
        load_config(conflict_path)


def test_default_toml_is_valid_v2_starter_with_all_13_plugins_documented(tmp_path: Path) -> None:
    template_bytes = files("purrcept_engine.app").joinpath("default.toml").read_bytes()
    template_text = template_bytes.decode("utf-8")
    copied_path = tmp_path / "engine.toml"
    copied_path.write_bytes(template_bytes)
    config = load_config(copied_path)

    assert config.schema_version == 2
    assert config.console is True
    assert config.web.enabled is False
    assert config.host.data_dir == tmp_path / ".purrcept-engine"
    assert config.subject.foreground == "main"
    assert config.subject.attention is None
    defaults = SubjectSettings(foreground="main")
    assert config.subject.attention_batch_seconds == defaults.attention_batch_seconds == 10
    assert config.subject.attention_batch_size == defaults.attention_batch_size == 20
    assert (
        config.subject.observe_inbox_per_source_limit
        == defaults.observe_inbox_per_source_limit
        == 20
    )
    assert config.subject.foreground_turn == defaults.foreground_turn
    assert config.subject.foreground_retry == defaults.foreground_retry
    assert config.subject.proactive_idle_seconds == defaults.proactive_idle_seconds
    assert config.context.recall_mode == "off"
    assert config.subject.character.name == "小咕"
    assert config.plugins == ()
    assert expand_env_vars("$$literal") == "$literal"

    # 确认模板涵盖全部 13 个内置插件、[storage] 与 [models.attention]，且无历史个人配置泄漏
    assert "oc-deepseek-flash" not in template_text
    assert "# [storage]" in template_text
    assert "# [models.attention]" in template_text
    for idx in range(1, 14):
        assert f"[插件 {idx}/13]" in template_text


def test_subject_observe_inbox_per_source_limit_config(tmp_path: Path) -> None:
    base = files("purrcept_engine.app").joinpath("default.toml").read_text(encoding="utf-8")
    marker = "observe_inbox_per_source_limit = 20"
    ok_path = tmp_path / "ok.toml"
    ok_path.write_text(
        base.replace(marker, "observe_inbox_per_source_limit = 12", 1),
        encoding="utf-8",
    )
    cfg = load_config(ok_path)
    assert cfg.subject.observe_inbox_per_source_limit == 12

    bad_path = tmp_path / "bad.toml"
    bad_path.write_text(
        base.replace(marker, "observe_inbox_per_source_limit = 0", 1),
        encoding="utf-8",
    )
    with pytest.raises(ConfigError):
        load_config(bad_path)
