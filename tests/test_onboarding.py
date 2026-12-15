"""验证交互式初始化向导、模板注释保留、服务商预设、插件速查与占位符检测。"""

from __future__ import annotations

import io
import tomllib
from collections.abc import Callable
from importlib.resources import files
from pathlib import Path

import pytest

from purrcept_engine.app import onboarding
from purrcept_engine.app.config import (
    BUILTIN_PLUGIN_ENTRIES,
    DecisionModelSettings,
    EngineConfig,
    GenerationModelSettings,
    load_config,
)
from purrcept_engine.errors import ConfigError


def _scripted_input(answers: list[str]) -> Callable[[str], str]:
    iterator = iter(answers)

    def _next(_prompt: str) -> str:
        return next(iterator, "")

    return _next


def test_run_interactive_init_deepseek_preserves_comments_and_starter_plugins(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(onboarding, "_web_extra_installed", lambda: True)
    monkeypatch.setattr(onboarding, "_tzdata_available", lambda: True)
    output = io.StringIO()
    answers = [
        "1",  # DeepSeek 预设
        "",  # 采用默认 api_base
        "",  # 采用默认 model
        "",  # 采用默认 ${DEEPSEEK_API_KEY}
        "n",  # 跳过专用决策模型
        "团子",  # 名字
        "住在桌面的温柔伙伴。",  # 一句话介绍
        "y",  # 开启基础随身插件
        "y",  # 开启 WebUI
    ]

    rendered_bytes = onboarding.run_interactive_init(
        tmp_path / "purrcept.toml",
        input_fn=_scripted_input(answers),
        output=output,
    )
    rendered = rendered_bytes.decode("utf-8")

    # 完整保留 default.toml 的中文注释说明
    assert "# 第一层：最小必填区" in rendered
    assert "# --- [插件 1/13] Notebook" in rendered
    assert "# [storage]" in rendered

    cfg_path = tmp_path / "purrcept.toml"
    cfg_path.write_bytes(rendered_bytes)
    loaded = load_config(cfg_path, environ={"DEEPSEEK_API_KEY": "sk-deepseek-demo"})
    assert loaded.schema_version == 2
    assert loaded.web.enabled is True
    assert loaded.subject.attention is None
    assert loaded.subject.character.name == "团子"
    assert loaded.subject.character.one_line == "住在桌面的温柔伙伴。"
    main_model = loaded.models["main"]
    assert isinstance(main_model, GenerationModelSettings)
    assert main_model.model == "openai/deepseek-flash"
    assert main_model.api_base == "https://api.deepseek.com/v1"
    assert [p.entry for p in loaded.plugins] == ["notebook", "bed", "clock"]


def test_run_interactive_init_local_ollama_auto_prefixes_model_and_skips_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(onboarding, "_web_extra_installed", lambda: False)
    output = io.StringIO()
    answers = [
        "4",  # 本地免密预设
        "",  # 默认 http://127.0.0.1:11434/v1
        "qwen3:8b",  # 无前缀模型名 -> 自动补全 openai/
        "",  # 留空免密
        "n",  # 跳过决策模型
        "",  # 默认名字
        "",  # 默认简介
        "n",  # 不开启基础插件
    ]

    rendered_bytes = onboarding.run_interactive_init(
        tmp_path / "purrcept.toml",
        input_fn=_scripted_input(answers),
        output=output,
    )
    assert "openai/qwen3:8b" in output.getvalue()

    cfg_path = tmp_path / "purrcept.toml"
    cfg_path.write_bytes(rendered_bytes)
    loaded = load_config(cfg_path, environ={})
    assert loaded.models["main"].model == "openai/qwen3:8b"
    assert loaded.models["main"].api_key.get_secret_value() == "local-no-auth"
    assert loaded.plugins == ()
    assert loaded.web.enabled is False


def test_run_interactive_init_with_optional_jev_decision_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(onboarding, "_web_extra_installed", lambda: False)
    output = io.StringIO()
    answers = [
        "2",  # OpenAI 预设
        "",  # 默认 api_base
        "",  # 默认 model
        "",  # 默认 ${OPENAI_API_KEY}
        "y",  # 启用专用快速注意判断模型
        "openrouter/typesafe/jev-1.13",
        "https://openrouter.ai/api",
        "${OPENROUTER_API_KEY}",
        "小咕",
        "",
        "n",
    ]

    rendered_bytes = onboarding.run_interactive_init(
        tmp_path / "purrcept.toml",
        input_fn=_scripted_input(answers),
        output=output,
    )
    cfg_path = tmp_path / "purrcept.toml"
    cfg_path.write_bytes(rendered_bytes)
    loaded = load_config(
        cfg_path,
        environ={"OPENAI_API_KEY": "sk-main", "OPENROUTER_API_KEY": "sk-or"},
    )
    assert loaded.subject.attention == "attention"
    att = loaded.models["attention"]
    assert isinstance(att, DecisionModelSettings)
    assert att.model == "openrouter/typesafe/jev-1.13"
    assert att.input_limit == 12000
    assert att.supports_contents == ("text", "image")


@pytest.mark.parametrize(
    ("scenario", "capacity", "seconds", "size", "requests", "output"),
    [
        ("1", "", 3, 12, 16, 16384),
        ("", "", 10, 20, 24, 16384),
        ("3", "", 5, 20, 24, 32768),
        ("3", "8192 2048", 5, 20, 24, 2048),
    ],
)
def test_init_writes_selected_budgets(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    scenario: str,
    capacity: str,
    seconds: int,
    size: int,
    requests: int,
    output: int,
) -> None:
    """预设写入普通字段，用户确认的端点容量优先。"""
    monkeypatch.setattr(onboarding, "_web_extra_installed", lambda: False)
    path = tmp_path / "purrcept.toml"
    path.write_bytes(
        onboarding.run_interactive_init(
            path,
            input_fn=_scripted_input(["1", "", "", "", "n", "", "", "n", scenario, capacity]),
            output=io.StringIO(),
        )
    )
    config = load_config(path, environ={"DEEPSEEK_API_KEY": "synthetic"})
    assert config.subject.attention_batch_seconds == seconds
    assert config.subject.attention_batch_size == size
    assert config.subject.foreground_turn.max_requests == requests
    model = config.models["main"]
    assert isinstance(model, GenerationModelSettings)
    assert model.max_output_tokens == output


def test_run_interactive_init_skip_option_returns_default_template(tmp_path: Path) -> None:
    output = io.StringIO()
    skip = str(len(onboarding.PROVIDER_PRESETS) + 1)
    result = onboarding.run_interactive_init(
        tmp_path / "purrcept.toml",
        input_fn=_scripted_input([skip]),
        output=output,
    )
    expected = files("purrcept_engine.app").joinpath("default.toml").read_bytes()
    assert result == expected


def test_plugin_guides_cover_all_13_builtin_plugins_cleanly() -> None:
    expected_entries = {key for key in BUILTIN_PLUGIN_ENTRIES if key != "image_generation"}
    guide_entries = {item.entry for item in onboarding.PLUGIN_GUIDES}
    assert len(onboarding.PLUGIN_GUIDES) == 13
    assert guide_entries == expected_entries

    by_entry = {item.entry: item for item in onboarding.PLUGIN_GUIDES}
    assert by_entry["clock"].extra is None
    assert by_entry["meme"].extra is None
    assert "CRUD" in by_entry["notebook"].summary
    assert 'model = "main"' in by_entry["subagent"].toml_snippet

    for item in onboarding.PLUGIN_GUIDES:
        assert "oc-deepseek-flash" not in item.toml_snippet
        assert "oc-deepseek-flash" not in item.summary
        for _, desc in item.key_fields:
            assert "oc-deepseek-flash" not in desc
        parsed = tomllib.loads(item.toml_snippet)
        assert isinstance(parsed.get("plugins"), list)
        assert parsed["plugins"][0]["entry"] == item.entry

    catalog = onboarding.render_plugin_guide()
    assert "共 13 个" in catalog
    for entry in expected_entries:
        assert entry in catalog

    detail = onboarding.render_plugin_guide("notebook")
    assert 'entry = "notebook"' in detail
    assert "consolidation" in detail

    with pytest.raises(ConfigError, match="notebook"):
        onboarding.render_plugin_guide("notebok")


def test_find_config_placeholders_detects_model_and_plugin_placeholders(tmp_path: Path) -> None:
    template_path = tmp_path / "purrcept.toml"
    template_path.write_bytes(files("purrcept_engine.app").joinpath("default.toml").read_bytes())
    default_cfg = load_config(template_path)
    findings = onboarding.find_config_placeholders(default_cfg)
    assert len(findings) == 1
    assert "models.main.model" in findings[0]

    clean_cfg = EngineConfig.validate(
        {
            "schema_version": 2,
            "models": {
                "main": {
                    "model": "openai/deepseek-chat",
                    "api_base": "http://127.0.0.1:11434/v1",
                }
            },
            "subject": {"foreground": "main"},
            "plugins": [
                {
                    "instance_id": "mic",
                    "entry": "microphone",
                    "config": {
                        "api_base": "https://example.invalid",
                        "model": "tts-1",
                        "voice_id": "replace-with-voice-id",
                    },
                }
            ],
        },
        base_dir=tmp_path,
    )
    plugin_findings = onboarding.find_config_placeholders(clean_cfg)
    assert len(plugin_findings) == 1
    assert "plugins[mic].config.voice_id" in plugin_findings[0]
