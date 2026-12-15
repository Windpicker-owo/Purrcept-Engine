"""验证 CLI 初始化向导、插件配置速查、参数覆盖与信号退出行为。"""

import asyncio
import io
import os
import signal
import subprocess
import sys
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import cast

import pytest

from purrcept_engine.app import cli
from purrcept_engine.app.cli import main
from purrcept_engine.app.config import EngineConfig, load_config
from purrcept_engine.app.host import EngineHost, HostSnapshot
from purrcept_engine.app.onboarding import render_plugin_guide, run_interactive_init


@pytest.mark.parametrize(
    ("module", "expected_option", "other_option"),
    [
        ("purrcept_engine", "doctor", "--profile"),
        ("purrcept_engine.app.studio", "--profile", "doctor"),
    ],
)
def test_module_entrypoints_keep_engine_and_studio_commands_separate(
    tmp_path: Path, module: str, expected_option: str, other_option: str
) -> None:
    """在新进程实际执行模块入口，防止导入缓存掩盖循环或入口错误。

    只读取帮助，不启动服务或模型；从空目录运行以确认入口无需现成配置。
    """
    source = Path(__file__).parents[1] / "src"
    result = subprocess.run(
        [sys.executable, "-X", "utf8", "-m", module, "--help"],
        cwd=tmp_path,
        env={**os.environ, "PYTHONPATH": str(source)},
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=20,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert expected_option in result.stdout and other_option not in result.stdout
    assert list(tmp_path.iterdir()) == []


def test_init_check_plugins_and_force_backup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config_path = tmp_path / "purrcept.toml"
    monkeypatch.setattr(
        "sys.argv", ["purrcept-engine", "--config", str(config_path), "init", "--template"]
    )
    assert main() == 0
    original = config_path.read_bytes()
    config = load_config(config_path)
    assert config.console is True and not config.web.enabled
    assert not config.host.data_dir.exists()

    monkeypatch.setattr("sys.argv", ["purrcept-engine", "--config", str(config_path), "check"])
    assert main() == 0
    assert not config.host.data_dir.exists()

    monkeypatch.setattr("sys.argv", ["purrcept-engine", "--config", str(config_path), "catalog"])
    assert main() == 0
    assert not config.host.data_dir.exists()

    monkeypatch.setattr("sys.argv", ["purrcept-engine", "plugins"])
    assert main() == 0
    assert "notebook" in capsys.readouterr().out

    monkeypatch.setattr("sys.argv", ["purrcept-engine", "plugins", "qq"])
    assert main() == 0
    assert "OneBot" in capsys.readouterr().out

    # 默认不覆盖已有文件；传入 --force 时自动备份并重新生成
    monkeypatch.setattr(
        "sys.argv", ["purrcept-engine", "--config", str(config_path), "init", "--template"]
    )
    assert main() == 1
    assert config_path.read_bytes() == original

    monkeypatch.setattr(
        "sys.argv",
        ["purrcept-engine", "--config", str(config_path), "init", "--template", "--force"],
    )
    assert main() == 0
    backups = list(tmp_path.glob("purrcept.toml.bak-*"))
    assert len(backups) == 1 and backups[0].read_bytes() == original


def test_interactive_init_wizard_generates_valid_cloud_and_local_configs(tmp_path: Path) -> None:
    cloud_answers = iter(
        [
            "1",
            "https://api.deepseek.com/v1",
            "deepseek-chat",
            "${DEEPSEEK_KEY}",
            "n",
            "杰瑞喵",
            "傲娇猫娘助手",
            "y",
            "n",
            "",
            "",
        ]
    )
    buf = io.StringIO()
    cloud_toml = run_interactive_init(
        tmp_path / "cloud.toml",
        input_fn=lambda _: next(cloud_answers),
        output=buf,
    )
    (tmp_path / "cloud.toml").write_bytes(cloud_toml)
    loaded_cloud = load_config(
        tmp_path / "cloud.toml", environ={"DEEPSEEK_KEY": "sk-test-12345678"}
    )
    assert loaded_cloud.models["main"].model == "openai/deepseek-chat"
    assert loaded_cloud.subject.character.name == "杰瑞喵"
    assert any(p.entry == "notebook" for p in loaded_cloud.plugins)

    local_answers = iter(
        ["2", "http://127.0.0.1:11434/v1", "qwen2.5:14b", "", "n", "小咕", "", "n", "n", "", ""]
    )
    local_toml = run_interactive_init(
        tmp_path / "local.toml",
        input_fn=lambda _: next(local_answers),
        output=io.StringIO(),
    )
    (tmp_path / "local.toml").write_bytes(local_toml)
    loaded_local = load_config(tmp_path / "local.toml")
    assert loaded_local.models["main"].api_key.get_secret_value() == "local-no-auth"
    assert "notebook" in render_plugin_guide("notebook")


@pytest.fixture
def signal_owner() -> Iterator[object]:
    def owner(signum: int, frame: object) -> None:
        del signum, frame

    previous = signal.signal(signal.SIGINT, owner)
    try:
        yield owner
    finally:
        signal.signal(signal.SIGINT, previous)


@pytest.mark.parametrize("pending", [(), ("plugin:browser", "storage", "data_directory_lock")])
@pytest.mark.parametrize("delayed", [False, True])
@pytest.mark.parametrize("cancelled_group", [False, True])
def test_close_failure_preserves_force_exit_only_while_resources_remain(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    pending: tuple[str, ...],
    delayed: bool,
    cancelled_group: bool,
    signal_owner: object,
) -> None:
    template = Path(cli.__file__).with_name("default.toml")
    config_path = tmp_path / "purrcept.toml"
    config_path.write_bytes(template.read_bytes())
    host = EngineHost(load_config(config_path))
    original = RuntimeError("synthetic browser close failure")
    failure = (
        BaseExceptionGroup("failed accounting", [original, asyncio.CancelledError()])
        if cancelled_group
        else original
    )
    close_calls = 0
    handlers: list[object] = []

    def press_ctrl_c() -> None:
        handler = signal.getsignal(signal.SIGINT)
        handlers.append(handler)
        if not callable(handler):
            raise SystemExit(131)
        handler(signal.SIGINT, None)

    async def start() -> HostSnapshot:
        asyncio.get_running_loop().call_soon(press_ctrl_c)
        return HostSnapshot("offline", 1, "running", ())

    async def close() -> HostSnapshot:
        nonlocal close_calls
        close_calls += 1
        if delayed:
            return HostSnapshot("offline", 2, "closing", pending)
        raise failure

    async def wait_closed(*, wait_seconds: float | None = None) -> HostSnapshot:
        del wait_seconds
        raise failure

    def query() -> HostSnapshot:
        return HostSnapshot("offline", 2, "failed", pending)

    def force_exit(code: int) -> None:
        raise SystemExit(code)

    def create_host(
        config: EngineConfig, *, on_data_dir_acquired: Callable[[Path], None] | None = None
    ) -> EngineHost:
        del on_data_dir_acquired
        del config
        return host

    original_report = cli.ComponentHealth.fail
    reported: list[BaseException] = []

    def report(owner: cli.ComponentHealth, error: BaseException) -> None:
        original_report(owner, error)
        reported.append(error)
        if pending and owner.component == "shutdown":
            asyncio.get_running_loop().call_soon(press_ctrl_c)

    monkeypatch.setattr(host, "start", start)
    monkeypatch.setattr(host, "close", close)
    monkeypatch.setattr(host, "wait_closed", wait_closed)
    monkeypatch.setattr(host, "query", query)
    monkeypatch.setattr(cli, "EngineHost", create_host)
    monkeypatch.setattr(cli.os, "_exit", force_exit)
    monkeypatch.setattr(cli.ComponentHealth, "fail", report)
    monkeypatch.setattr("sys.argv", ["purrcept-engine", "--config", str(config_path), "run"])
    if pending:
        with pytest.raises(SystemExit) as forced:
            main()
        assert forced.value.code == 130
        assert len(handlers) == 2 and handlers[0] is handlers[1]
        output = capsys.readouterr()
        assert "关闭失败，仍占用" in output.out and "storage" in output.out
        assert "synthetic browser close failure" in output.err
    else:
        assert main() == 1
        if delayed:
            assert reported[-1] is failure
        else:
            group = cast(BaseExceptionGroup[BaseException], reported[-1])
            assert group.exceptions == (failure,)
    assert close_calls == 1
    assert signal.getsignal(signal.SIGINT) is signal_owner


def test_cli_migrate_dry_run_apply_and_check_migrate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """验证 check 检测旧配置不改写，migrate --dry-run/apply 与 check --migrate 正确迁移并备份。"""
    legacy_toml = (
        "# 用户自定义注释\n"
        "[host]\n"
        'data_dir = ".purrcept-engine"\n'
        "\n"
        "[models.main]\n"
        'kind = "generation"\n'
        'model = "openai/gpt-4o-mini"\n'
        'api_base = "http://127.0.0.1:11434/v1"\n'
        'api_key = "local-no-auth"\n'
        "context_window = 128000\n"
        "max_output_tokens = 4096\n"
        "\n"
        "[subject]\n"
        'foreground = "main"\n'
        'reflection = "main"\n'
        "behavior_review_enabled = true\n"
    )
    cfg1 = tmp_path / "legacy1.toml"
    cfg1.write_text(legacy_toml, encoding="utf-8")

    # check 默认不修改文件，提示需要迁移
    monkeypatch.setattr("sys.argv", ["purrcept-engine", "--config", str(cfg1), "check"])
    assert main() == 1
    out = capsys.readouterr().out
    assert "schema_version = 2" in out and cfg1.read_text(encoding="utf-8") == legacy_toml

    # migrate --dry-run 仅预览
    monkeypatch.setattr(
        "sys.argv", ["purrcept-engine", "--config", str(cfg1), "migrate", "--dry-run"]
    )
    assert main() == 0
    out = capsys.readouterr().out
    assert "[预览]" in out and cfg1.read_text(encoding="utf-8") == legacy_toml

    # migrate 正式迁移并保留注释与备份
    monkeypatch.setattr("sys.argv", ["purrcept-engine", "--config", str(cfg1), "migrate"])
    assert main() == 0
    migrated_text = cfg1.read_text(encoding="utf-8")
    assert "schema_version = 2" in migrated_text
    assert "# 用户自定义注释" in migrated_text
    assert "reflection" not in migrated_text
    assert "behavior_review_enabled" not in migrated_text
    backup_dir = tmp_path / ".purrcept-engine" / "config-backups"
    assert backup_dir.is_dir() and any(
        p.name.startswith("legacy1.toml.v1-") and p.name.endswith(".bak")
        for p in backup_dir.iterdir()
    )

    # 迁移后 check 通过
    monkeypatch.setattr("sys.argv", ["purrcept-engine", "--config", str(cfg1), "check"])
    assert main() == 0

    # check --migrate 一步迁移并校验
    cfg2 = tmp_path / "legacy2.toml"
    cfg2.write_text(legacy_toml, encoding="utf-8")
    monkeypatch.setattr(
        "sys.argv", ["purrcept-engine", "--config", str(cfg2), "check", "--migrate"]
    )
    assert main() == 0
    assert "schema_version = 2" in cfg2.read_text(encoding="utf-8")


def test_cli_doctor_reports_missing_placeholders_and_probe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """验证 doctor 离线诊断缺失配置、模板占位值与模拟 --probe 连通性探测。"""
    import httpx

    missing = tmp_path / "missing.toml"
    monkeypatch.setattr("sys.argv", ["purrcept-engine", "--config", str(missing), "doctor"])
    assert main() == 1
    assert "配置文件不存在" in capsys.readouterr().out

    cfg_path = tmp_path / "purrcept.toml"
    monkeypatch.setattr(
        "sys.argv", ["purrcept-engine", "--config", str(cfg_path), "init", "--template"]
    )
    assert main() == 0
    capsys.readouterr()

    # 模板包含占位值，doctor 应输出告警；--probe 通过受控 mock 验证 HTTP 探测路径
    probed: list[str] = []

    class _FakeClient:
        def __init__(self, *args: object, **kwargs: object) -> None:
            del args, kwargs

        def __enter__(self) -> "_FakeClient":
            return self

        def __exit__(self, *args: object) -> None:
            del args

        def get(self, url: str, *, headers: dict[str, str] | None = None) -> httpx.Response:
            del headers
            probed.append(url)
            return httpx.Response(200)

    monkeypatch.setattr(cli.httpx, "Client", _FakeClient)
    monkeypatch.setattr(
        "sys.argv", ["purrcept-engine", "--config", str(cfg_path), "doctor", "--probe"]
    )
    assert main() == 0
    out = capsys.readouterr().out
    assert "配置校验通过" in out
    assert probed and "端点可达" in out


async def test_cli_db_subcommands_check_stats_clean_vacuum(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """验证 db {check, stats, clean, vacuum} 支持 --config 与 --data-dir 并输出结构化 JSON。"""
    import json

    from purrcept_engine.infrastructure.sqlite.store import Store

    cfg_path = tmp_path / "purrcept.toml"
    monkeypatch.setattr(
        "sys.argv", ["purrcept-engine", "--config", str(cfg_path), "init", "--template"]
    )
    assert main() == 0
    capsys.readouterr()
    config = load_config(cfg_path)
    config.host.data_dir.mkdir(parents=True, exist_ok=True)
    store = await Store.open(config.host.data_dir / "engine.sqlite3")
    await store.close()

    for action in ("stats", "check", "clean", "vacuum"):
        monkeypatch.setattr(
            "sys.argv", ["purrcept-engine", "--config", str(cfg_path), "db", action]
        )
        assert main() == 0
        payload = json.loads(capsys.readouterr().out)
        assert isinstance(payload, dict)

    monkeypatch.setattr(
        "sys.argv", ["purrcept-engine", "db", "stats", "--data-dir", str(config.host.data_dir)]
    )
    assert main() == 0
    direct = json.loads(capsys.readouterr().out)
    assert direct["quick_check"] == "ok" and direct["journal_mode"] == "wal"


def test_domain_context_import_before_subject_has_no_circular_import(tmp_path: Path) -> None:
    """在新子进程中先导入 domain.context.history 再导入 domain.subject.session，回归防循环导入。"""
    source = Path(__file__).parents[1] / "src"
    result = subprocess.run(
        [
            sys.executable,
            "-X",
            "utf8",
            "-c",
            "import purrcept_engine.domain.context.history; "
            "import purrcept_engine.domain.subject.session",
        ],
        cwd=tmp_path,
        env={**os.environ, "PYTHONPATH": str(source)},
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=20,
        check=False,
    )
    assert result.returncode == 0, result.stderr
