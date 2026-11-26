"""验证多主体根清单校验、schema_version 检查、自动迁移与资源冲突保护。"""

from __future__ import annotations

import tomllib
from pathlib import Path

import pytest

from purrcept_engine.app import manifest
from purrcept_engine.app.manifest import load_process_config, validate_root_manifest
from purrcept_engine.errors import ConfigError


def _write_child_v2(directory: Path, *, name: str, data_dir: str = ".purrcept-engine") -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    cfg = directory / "purrcept.toml"
    cfg.write_text(
        f"""schema_version = 2

[host]
data_dir = "{data_dir}"

[models.main]
model = "openai/qwen2.5:14b"
api_base = "http://127.0.0.1:11434/v1"

[subject]
foreground = "main"

[subject.character]
name = "{name}"
""",
        encoding="utf-8",
    )
    return cfg


def test_load_process_config_multi_subject_v2_and_single_subject(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    single = _write_child_v2(tmp_path / "solo", name="单主体")
    single_proc = load_process_config(single)
    assert list(single_proc.subjects) == ["default"]
    assert single_proc.subjects["default"].schema_version == 2

    _write_child_v2(tmp_path / "alice", name="爱丽丝")
    _write_child_v2(tmp_path / "bob", name="鲍勃")
    shared = tmp_path / "shared"
    shared.mkdir()

    root = tmp_path / "manifest.toml"
    root.write_text(
        """schema_version = 2
shared_media_dirs = ["shared"]

[web]
enabled = true
port = 8765

[subjects.alice]
config = "alice/purrcept.toml"
accounts = { qq = "10001" }

[subjects.bob]
config = "bob/purrcept.toml"
accounts = { qq = "10002" }
""",
        encoding="utf-8",
    )
    stub_room = object()

    def _fake_peer_room(*_args: object) -> object:
        return stub_room

    monkeypatch.setattr(manifest, "_create_peer_room", _fake_peer_room)
    proc = load_process_config(root)
    assert set(proc.subjects) == {"alice", "bob"}
    assert proc.web.enabled is True
    assert proc.shared_media_dirs == (shared.resolve(),)
    assert proc.subjects["alice"].room == ("alice", stub_room)
    assert proc.subjects["bob"].room == ("bob", stub_room)


def test_validate_root_manifest_schema_version_and_typo_suggestions() -> None:
    with pytest.raises(ConfigError, match="升级 purrcept-engine"):
        validate_root_manifest({"schema_version": 3, "subjects": {"a": {"config": "a.toml"}}})

    with pytest.raises(ConfigError, match="purrcept-engine migrate"):
        validate_root_manifest({"schema_version": 1, "subjects": {"a": {"config": "a.toml"}}})

    with pytest.raises(ConfigError, match="`subjects`"):
        validate_root_manifest(
            {"schema_version": 2, "subjetcs": {}, "subjects": {"a": {"config": "a.toml"}}}
        )

    with pytest.raises(ConfigError, match="不能混写"):
        validate_root_manifest({"subject": {}, "subjects": {"a": {"config": "a.toml"}}})


def test_load_process_config_auto_migrate_upgrades_v1_manifest_and_children(
    tmp_path: Path,
) -> None:
    alice_dir = tmp_path / "alice"
    alice_dir.mkdir()
    child = alice_dir / "purrcept.toml"
    child.write_text(
        """[models.main]
model = "openai/qwen2.5:14b"
api_base = "http://127.0.0.1:11434/v1"

[subject]
foreground = "main"
reflection = "main"
attention = "main"

[diagnostics]
retention_days = 2
""",
        encoding="utf-8",
    )

    root = tmp_path / "manifest.toml"
    root.write_text(
        """[subjects.alice]
config = "alice/purrcept.toml"
""",
        encoding="utf-8",
    )

    proc = load_process_config(root, auto_migrate=True)
    assert proc.subjects["alice"].schema_version == 2
    assert proc.subjects["alice"].subject.attention is None
    assert proc.subjects["alice"].storage.debug_trace_ttl_hours == 48
    assert tomllib.loads(root.read_text(encoding="utf-8"))["schema_version"] == 2
    assert tomllib.loads(child.read_text(encoding="utf-8"))["schema_version"] == 2


def test_process_config_detects_port_and_data_dir_conflicts(tmp_path: Path) -> None:
    _write_child_v2(tmp_path / "alice", name="A", data_dir="../shared-data")
    _write_child_v2(tmp_path / "bob", name="B", data_dir="../shared-data")
    root = tmp_path / "manifest.toml"
    root.write_text(
        """schema_version = 2

[subjects.alice]
config = "alice/purrcept.toml"

[subjects.bob]
config = "bob/purrcept.toml"
""",
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match="私有路径冲突"):
        load_process_config(root)

    # 端口冲突：QQ 反向监听与 WebUI 同占 8765
    solo = tmp_path / "solo"
    solo.mkdir()
    (solo / "purrcept.toml").write_text(
        """schema_version = 2

[web]
enabled = true
port = 8765

[models.main]
model = "openai/qwen2.5:14b"
api_base = "http://127.0.0.1:11434/v1"

[subject]
foreground = "main"

[[plugins]]
instance_id = "qq"
entry = "qq"
[plugins.config]
mode = "reverse"
port = 8765
""",
        encoding="utf-8",
    )
    root_port = tmp_path / "manifest-port.toml"
    root_port.write_text(
        """schema_version = 2

[web]
enabled = true
port = 8765

[subjects.solo]
config = "solo/purrcept.toml"
""",
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match="端口冲突"):
        load_process_config(root_port)
