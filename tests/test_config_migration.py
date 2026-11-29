"""验证 v1 -> v2 注释保留迁移、原子写入与滚动备份、dry-run 及多主体递归升级。"""

from __future__ import annotations

import tomllib
from pathlib import Path

import pytest
import tomlkit

from purrcept_engine.app.config import load_config
from purrcept_engine.app.config_migration import (
    detect_schema_version,
    has_legacy_v1_fields,
    migrate_config_file,
    migrate_v1_to_v2,
    needs_migration,
    save_toml_atomic,
)
from purrcept_engine.errors import ConfigError

_LEGACY_V1_TOML = """# 我的个人 Purrcept 配置（勿删这条头部注释）
# 第二行头部注释

console = true

[host]
data_dir = ".purrcept-engine"

[models.main]
model = "openai/deepseek-chat" # 主模型行内注释
api_base = "https://api.deepseek.com/v1"
api_key = "${DEEPSEEK_API_KEY}"

[subject]
foreground = "main"
reflection = "main"
reflection_batch_seconds = 60.0
reflection_batch_turns = 5
behavior_review_enabled = false
attention = "main" # 旧版生成模型回退

[subject.reflection_retry]
attempts = 2

[subject.reflection_turn]
max_requests = 4

[subject.character]
name = "小咕"

[diagnostics]
retention_days = 3
retained_bytes = 1073741824
max_bytes = 0

[[plugins]]
instance_id = "img"
entry = "image_generation"
[plugins.config]
computer_id = "computer"
api_key = "${OPENAI_API_KEY}"
"""


def test_migrate_v1_to_v2_preserves_comments_env_vars_and_transforms_legacy_fields() -> None:
    doc = tomlkit.parse(_LEGACY_V1_TOML)
    raw_before = tomllib.loads(_LEGACY_V1_TOML)
    assert detect_schema_version(raw_before) == 1
    assert needs_migration(raw_before) is True
    assert has_legacy_v1_fields(raw_before) is True

    changes, warnings = migrate_v1_to_v2(doc)
    assert doc["schema_version"] == 2
    assert len(changes) >= 4
    assert len(warnings) == 1
    assert "专用决策模型" in warnings[0]

    rendered = tomlkit.dumps(doc)
    assert "# 我的个人 Purrcept 配置（勿删这条头部注释）" in rendered
    assert "# 第二行头部注释" in rendered
    assert "# 主模型行内注释" in rendered
    assert 'api_key = "${DEEPSEEK_API_KEY}"' in rendered
    assert rendered.index("# 第二行头部注释") < rendered.index("schema_version = 2")
    assert rendered.index("schema_version = 2") < rendered.index("console = true")

    parsed = tomllib.loads(rendered)
    assert parsed["schema_version"] == 2
    assert "diagnostics" not in parsed
    assert parsed["storage"] == {
        "debug_trace_ttl_hours": 72,
        "debug_trace_max_mb": 32,
        "debug_trace_max_count": 0,
    }
    subject = parsed["subject"]
    assert isinstance(subject, dict)
    assert subject["foreground"] == "main"
    assert "attention" not in subject
    for removed in (
        "reflection",
        "reflection_retry",
        "reflection_turn",
        "reflection_batch_seconds",
        "reflection_batch_turns",
        "behavior_review_enabled",
    ):
        assert removed not in subject
    plugins = parsed["plugins"]
    assert isinstance(plugins, list)
    assert plugins[0]["entry"] == "gpt_image"
    assert has_legacy_v1_fields(parsed) is False
    assert needs_migration(parsed) is False


def test_migrate_v1_preserves_decision_model_attention() -> None:
    text = """# 专用决策模型配置
[models.main]
model = "openai/qwen2.5:14b"
api_base = "http://127.0.0.1:11434/v1"

[models.jev]
kind = "decision"
model = "openrouter/typesafe/jev-1.13"
api_base = "http://127.0.0.1:8080/v1"

[subject]
foreground = "main"
reflection = "main"
attention = "jev"
"""
    doc = tomlkit.parse(text)
    changes, warnings = migrate_v1_to_v2(doc)
    assert changes
    assert warnings == []
    parsed = tomllib.loads(tomlkit.dumps(doc))
    assert parsed["schema_version"] == 2
    assert parsed["subject"]["attention"] == "jev"
    assert "reflection" not in parsed["subject"]


def test_migrate_v1_handles_out_of_order_subject_tables() -> None:
    text = """# 乱序表测试
[subject]
foreground = "main"
reflection = "main"

[models.main]
model = "openai/qwen2.5:14b"
api_base = "http://127.0.0.1:11434/v1"

[subject.character]
name = "小咕"
"""
    doc = tomlkit.parse(text)
    changes, warnings = migrate_v1_to_v2(doc)
    assert changes
    assert warnings == []
    parsed = tomllib.loads(tomlkit.dumps(doc))
    assert parsed["schema_version"] == 2
    assert parsed["subject"]["foreground"] == "main"
    assert parsed["subject"]["character"]["name"] == "小咕"
    assert "reflection" not in parsed["subject"]


def test_migrate_v1_diagnostics_custom_retained_bytes_converts_to_mb() -> None:
    text = """[models.main]
model = "openai/qwen2.5:14b"
api_base = "http://127.0.0.1:11434/v1"

[subject]
foreground = "main"

[diagnostics]
retained_bytes = 67108864
"""
    doc = tomlkit.parse(text)
    migrate_v1_to_v2(doc)
    parsed = tomllib.loads(tomlkit.dumps(doc))
    assert parsed["storage"]["debug_trace_max_mb"] == 64


def test_migrate_v1_preserves_standalone_comment_between_diagnostics_and_plugins() -> None:
    text = """# 顶部注释不应重复

[models.main]
model = "openai/qwen2.5:14b"
api_base = "http://127.0.0.1:11434/v1"

[subject]
foreground = "main"

[diagnostics]
retention_days = 3
retained_bytes = 1073741824

# 图片生成旧插件入口测试
# 第二行插件说明注释
[[plugins]]
instance_id = "img"
entry = "image_generation"
[plugins.config]
computer_id = "computer"
api_key = "${OPENAI_API_KEY}"
"""
    doc = tomlkit.parse(text)
    migrate_v1_to_v2(doc)

    rendered = tomlkit.dumps(doc)
    assert rendered.count("# 顶部注释不应重复") == 1
    assert rendered.count("# 图片生成旧插件入口测试") == 1
    assert "# 图片生成旧插件入口测试\n# 第二行插件说明注释\n[[plugins]]" in rendered

    parsed = tomllib.loads(rendered)
    assert "diagnostics" not in parsed
    assert parsed["storage"] == {
        "debug_trace_ttl_hours": 72,
        "debug_trace_max_mb": 32,
    }
    assert parsed["plugins"][0]["entry"] == "gpt_image"


def test_migrate_config_file_dry_run_and_idempotent_upgrade_with_unset_env_vars(
    tmp_path: Path,
) -> None:
    cfg = tmp_path / "purrcept.toml"
    cfg.write_text(_LEGACY_V1_TOML, encoding="utf-8")
    original = cfg.read_bytes()

    dry = migrate_config_file(cfg, dry_run=True, environ={})
    assert dry.migrated is True
    assert dry.from_version == 1
    assert dry.to_version == 2
    assert dry.backup_path is None
    assert dry.changes
    assert dry.warnings
    assert cfg.read_bytes() == original

    applied = migrate_config_file(cfg, dry_run=False, environ={})
    assert applied.migrated is True
    assert applied.backup_path is not None
    assert applied.backup_path.is_file()
    assert applied.backup_path.read_bytes() == original
    assert "${DEEPSEEK_API_KEY}" in cfg.read_text(encoding="utf-8")

    # 再次迁移应幂等且不重复创建备份
    again = migrate_config_file(cfg, dry_run=False, environ={})
    assert again.migrated is False
    assert again.changes == ()
    assert again.backup_path is None

    loaded = load_config(
        cfg,
        environ={"DEEPSEEK_API_KEY": "sk-test", "OPENAI_API_KEY": "sk-img"},
    )
    assert loaded.schema_version == 2
    assert loaded.subject.attention is None
    assert loaded.storage.debug_trace_ttl_hours == 72
    assert loaded.storage.debug_trace_max_mb == 32
    assert loaded.storage.debug_trace_max_count == 0
    assert loaded.plugins[0].entry == "gpt_image"


def test_migrate_config_file_aborts_without_modifying_disk_on_invalid_config(
    tmp_path: Path,
) -> None:
    cfg = tmp_path / "broken.toml"
    broken = """[models.main]
model = "openai/test"
api_base = "http://127.0.0.1:11434/v1"
context_window = 4096
max_output_tokens = 8192

[subject]
foreground = "main"
reflection = "main"
"""
    cfg.write_text(broken, encoding="utf-8")
    with pytest.raises(ConfigError, match="max_output_tokens"):
        migrate_config_file(cfg)
    assert cfg.read_text(encoding="utf-8") == broken
    assert not (tmp_path / ".purrcept-engine" / "config-backups").exists()


def test_migrate_config_file_rejects_future_schema_version(tmp_path: Path) -> None:
    cfg = tmp_path / "future.toml"
    cfg.write_text("schema_version = 99\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="升级 purrcept-engine"):
        migrate_config_file(cfg)


def test_save_toml_atomic_rolling_backup_retention(tmp_path: Path) -> None:
    target = tmp_path / "purrcept.toml"
    backup_dir = tmp_path / "backups"
    target.write_text("schema_version = 2\nconsole = true\n", encoding="utf-8")

    for index in range(6):
        backup = save_toml_atomic(
            target,
            f"schema_version = 2\n# rev {index}\nconsole = true\n",
            backup_dir=backup_dir,
            keep_backups=3,
            backup_tag=f"step-{index:02d}",
        )
        assert backup is not None
        assert backup.is_file()

    remaining = list(backup_dir.glob("purrcept.toml.*.bak"))
    assert len(remaining) == 3
    assert "# rev 5" in target.read_text(encoding="utf-8")


def test_load_config_auto_migrate_upgrades_v1_in_place(tmp_path: Path) -> None:
    cfg = tmp_path / "purrcept.toml"
    cfg.write_text(
        """[models.main]
model = "openai/qwen2.5:14b"
api_base = "http://127.0.0.1:11434/v1"

[subject]
foreground = "main"
reflection = "main"
attention = "main"
""",
        encoding="utf-8",
    )
    loaded = load_config(cfg, auto_migrate=True)
    assert loaded.schema_version == 2
    assert loaded.subject.attention is None
    assert "schema_version = 2" in cfg.read_text(encoding="utf-8")
    assert "reflection" not in cfg.read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("config_ref", "environ"),
    [
        ("${PURRCEPT_ALICE:-alice/purrcept.toml}", {}),
        ("${PURRCEPT_ALICE}", {"PURRCEPT_ALICE": "alice/purrcept.toml"}),
    ],
)
def test_migrate_root_manifest_recursively_upgrades_root_and_children(
    tmp_path: Path, config_ref: str, environ: dict[str, str]
) -> None:
    alice_dir = tmp_path / "alice"
    bob_dir = tmp_path / "bob"
    alice_dir.mkdir()
    bob_dir.mkdir()

    child_v1 = """[models.main]
model = "openai/qwen2.5:14b"
api_base = "http://127.0.0.1:11434/v1"

[subject]
foreground = "main"
reflection = "main"
"""
    (alice_dir / "purrcept.toml").write_text(child_v1, encoding="utf-8")
    (bob_dir / "purrcept.toml").write_text(child_v1, encoding="utf-8")

    root = tmp_path / "manifest.toml"
    root.write_text(
        f"""# 多主体清单注释
[subjects.alice]
config = "{config_ref}"

[subjects.bob]
config = "bob/purrcept.toml"
""",
        encoding="utf-8",
    )

    dry_run = migrate_config_file(root, dry_run=True, environ=environ)
    assert dry_run.migrated and dry_run.backup_path is None
    result = migrate_config_file(root, environ=environ)
    assert result.migrated is True
    assert result.backup_path is not None
    assert len(result.child_results) == 2
    assert all(child.migrated for child in result.child_results)
    assert "# 多主体清单注释" in root.read_text(encoding="utf-8")
    assert tomllib.loads(root.read_text(encoding="utf-8"))["schema_version"] == 2
    alice_parsed = tomllib.loads((alice_dir / "purrcept.toml").read_text(encoding="utf-8"))
    assert alice_parsed["schema_version"] == 2
    assert "reflection" not in (bob_dir / "purrcept.toml").read_text(encoding="utf-8")
    assert config_ref in root.read_text(encoding="utf-8")
    assert not migrate_config_file(root, environ=environ).migrated


@pytest.mark.parametrize("schema_version", [1, 2])
def test_invalid_later_subject_never_writes_earlier_migration(
    tmp_path: Path, schema_version: int
) -> None:
    """后面的子配置校验失败时，根清单和先校验的子配置仍保留原文。"""
    root = tmp_path / "manifest.toml"
    first = tmp_path / "first.toml"
    last = tmp_path / "last.toml"
    originals = {
        root: '[subjects.first]\nconfig = "first.toml"\n[subjects.last]\nconfig = "last.toml"\n',
        first: _LEGACY_V1_TOML,
        last: f'schema_version = {schema_version}\n[subject]\nforeground = "missing"\n',
    }
    for path, original in originals.items():
        path.write_text(original, encoding="utf-8")

    with pytest.raises(ConfigError, match="主体 last"):
        migrate_config_file(root, environ={})
    for path, original in originals.items():
        assert path.read_text(encoding="utf-8") == original
    assert not list(tmp_path.rglob("*.bak"))
