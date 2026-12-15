"""在临时目录验证宿主命令、进程树回收和真实行动回执，不连接桌面或网络。"""

from __future__ import annotations

import asyncio
import base64
import ctypes
import sys
import tempfile
from pathlib import Path
from typing import Any, Literal, Protocol

import pytest
from pydantic import ValidationError
from test_computer import Inputs, OfflineDriver

from purrcept_engine import EngineConfig, EngineHost
from purrcept_engine.app.assembly import EvidenceAccess
from purrcept_engine.domain.inputs.models import InputSource
from purrcept_engine.infrastructure.sqlite.store import Store
from purrcept_engine.plugin_system import CapabilityInputError
from purrcept_engine.plugins.computer.command import (
    BackgroundTaskNotification,
    CommandParameters,
    CommandRunner,
    CommandTaskParameters,
)
from purrcept_engine.plugins.computer.models import ObservationPolicy
from purrcept_engine.plugins.computer.plugin import make_factory
from purrcept_engine.plugins.computer.runtime import ComputerRuntime
from purrcept_engine.values import decode_object

if sys.platform != "win32":
    raise pytest.skip.Exception("PowerShell 与 WSL 原生接口", allow_module_level=True)

from purrcept_engine.infrastructure.processes.windows import WindowsProcess


class _Function(Protocol):
    """原生测试探针的签名元数据，避免 64 位句柄截断。"""

    argtypes: tuple[object, ...]
    restype: object


class _Open(_Function, Protocol):
    def __call__(self, access: int, inherit: bool, pid: int) -> int | None: ...


class _Wait(_Function, Protocol):
    def __call__(self, handle: int, milliseconds: int) -> int: ...


class _Close(_Function, Protocol):
    def __call__(self, handle: int) -> int: ...


class _Probe(ctypes.WinDLL):
    """只取得测试子进程的句柄和退出事实，不按 PID 终止外部进程。"""

    OpenProcess: _Open
    WaitForSingleObject: _Wait
    CloseHandle: _Close


def _probe() -> _Probe:
    api = _Probe("kernel32", use_last_error=True)
    api.OpenProcess.argtypes = (ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32)
    api.OpenProcess.restype = ctypes.c_void_p
    api.WaitForSingleObject.argtypes = (ctypes.c_void_p, ctypes.c_uint32)
    api.WaitForSingleObject.restype = ctypes.c_uint32
    api.CloseHandle.argtypes = (ctypes.c_void_p,)
    api.CloseHandle.restype = ctypes.c_int
    return api


async def _wait_file(path: Path) -> None:
    """外部进程不能发 asyncio.Event；有限轮询等待临时文件写入完成。"""

    def written() -> bool:
        return path.exists() and path.stat().st_size > 0

    for _ in range(500):
        if await asyncio.to_thread(written):
            return
        await asyncio.sleep(0.02)
    raise AssertionError(f"测试命令没有写入 {path.name}。")


@pytest.mark.parametrize(
    "payload",
    [
        {"command": " "},
        {"command": "x" * 65537},
        {"command": "echo ok", "timeout_seconds": True},
        {"command": "echo ok", "timeout_seconds": float("nan")},
        {"command": "echo ok", "timeout_seconds": 301},
        {"command": "echo ok", "max_output_bytes": True},
        {"command": "echo ok", "max_output_bytes": 262145},
    ],
)
def test_command_parameters_reject_invalid_budgets(payload: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        CommandParameters.model_validate(payload)


@pytest.mark.parametrize(
    "fields",
    [
        {"shell": "bash"},
        {"distro": "Ubuntu"},
        {"shell": "powershell", "distro": None},
        *(
            {"shell": "wsl", "distro": name}
            for name in ("", " \t", "-d", " \t-x", "a\0b", "a\nb", "a" * 129)
        ),
        *(
            {"shell": shell, "cwd": path}
            for shell in ("powershell", "wsl")
            for path in ("bad\0path", "/bad\npath", "~/bad\r")
        ),
    ],
)
def test_invalid_shell_distro_or_cwd(fields: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        CommandParameters.model_validate({"command": "pwd", **fields})


def test_command_catalog_exposes_shell_and_distro(tmp_path: Path) -> None:
    blueprint = make_factory(OfflineDriver).prepare("computer", {}, tmp_path)
    command = next(item for item in blueprint.capabilities if item.name == "command")
    schema = command.parameters.model_json_schema()
    assert schema["properties"]["shell"]["enum"] == ["powershell", "wsl"]
    assert schema["properties"]["shell"]["default"] == "powershell"
    assert schema["properties"]["distro"]["default"] is None
    assert schema["required"] == ["command"]
    defaults = command.parameters.model_validate({"command": "pwd"})
    assert command.parameters.model_validate(defaults.model_dump()) == defaults


def _stub_wsl(
    monkeypatch: pytest.MonkeyPatch, program: str
) -> list[tuple[tuple[str, ...], Path, bytes]]:
    """仅将 wsl.exe 换成本机 Python，保留真实 Job、标准流与临时文件的生命周期。"""
    calls: list[tuple[tuple[str, ...], Path, bytes]] = []
    launch = WindowsProcess.launch

    def substitute(argv: tuple[str, ...], **options: Any) -> WindowsProcess:
        assert Path(argv[0]).name == "wsl.exe"
        calls.append((argv, options["directory"], Path(argv[-1]).read_bytes()))
        return launch((sys.executable, "-X", "utf8", "-c", program), **options)

    monkeypatch.setattr(WindowsProcess, "launch", staticmethod(substitute))
    return calls


@pytest.mark.parametrize(
    "cwd,distro",
    [
        (None, None),
        ("工作 目录", "Ubuntu"),
        ("absolute", None),
        ("/tmp/目录", "Ubuntu-24.04"),
        ("~", None),
        ("~/目录", "Ubuntu"),
    ],
)
async def test_wsl_argv_script_and_working_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cwd: str | None, distro: str | None
) -> None:
    folder = tmp_path / "工作 目录"
    folder.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(folder))
    if cwd == "absolute":
        cwd = str(folder)
    script = """printf '%s\\n' '"中文" $HOME'\r\nfalse\rprintf '结束'\n"""
    script += "#" * (65536 - len(script))
    calls = _stub_wsl(
        monkeypatch,
        "import sys; assert sys.stdin.buffer.read() == b''; "
        "sys.stdout.buffer.write('中文'.encode())",
    )
    runner = CommandRunner(tmp_path)
    try:
        result = await runner.run(
            CommandParameters(command=script, shell="wsl", distro=distro, cwd=cwd),
            asyncio.get_running_loop().time() + 10,
        )
        assert result.state == "confirmed" and isinstance(result.value, dict)
        assert result.value["shell"] == "wsl" and result.value["stdout"] == "中文"
        assert result.value["exit_code"] == 0
        assert result.value.get("distro") == distro
        ((argv, directory, content),) = calls
        expected_directory = folder if cwd in (folder.name, str(folder)) else tmp_path
        expected_cwd = cwd if cwd and cwd.startswith(("/", "~")) else str(expected_directory)
        assert directory == expected_directory and result.value["cwd"] == expected_cwd
        assert argv[1:-3] == (
            *(("-d", distro) if distro else ()),
            "--cd",
            expected_cwd,
            "--exec",
            "bash",
            "--noprofile",
            "--norc",
            "-c",
        )
        assert (
            'wslpath -u "$1"' in argv[-3] and 'exec bash --noprofile --norc "$script"' in argv[-3]
        )
        assert argv[-2] == "bash"
        path = Path(argv[-1])
        assert path.parent == folder and path.suffix == ".sh"
        assert not await asyncio.to_thread(path.exists)
        assert content == script.replace("\r\n", "\n").replace("\r", "\n").encode()
    finally:
        await runner.stop()


@pytest.mark.parametrize("background", [False, True])
async def test_wsl_system_error_output_and_offsets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, background: bool
) -> None:
    # 首次增量读取恰好切在代理对中间，续读仍需拼回完整诊断。
    message = "Wsl/Service/".ljust(127) + "🐈 找不到发行版\r\n"
    stderr = "Bash 提示：你好"
    stderr_bytes = b"\xff\xfe" + stderr.encode("utf-16le") if background else stderr.encode()
    calls = _stub_wsl(
        monkeypatch,
        f"import sys; sys.stdout.buffer.write({message.encode('utf-16le')!r}); "
        f"sys.stderr.buffer.write({stderr_bytes!r}); sys.exit(7)",
    )
    runner = CommandRunner(tmp_path)
    deadline = asyncio.get_running_loop().time() + 10
    try:
        result = await runner.run(
            CommandParameters(command="exit 7", shell="wsl", background=background), deadline
        )
        assert isinstance(result.value, dict)
        if background:
            task_id = str(result.value["task_id"])
            params = CommandTaskParameters(operation="read", task_id=task_id, wait_seconds=5)
            result = await runner.manage_task(params, deadline)
            first = await runner.manage_task(
                params.model_copy(update={"stdout_offset": 0, "tail_bytes": 257}), deadline
            )
            assert isinstance(first.value, dict)
            assert first.value["next_stdout_offset"] == 254
            rest = await runner.manage_task(
                params.model_copy(update={"stdout_offset": 254}), deadline
            )
            assert isinstance(rest.value, dict)
            assert str(first.value["stdout"]) + str(rest.value["stdout"]) == message
            assert rest.value["next_stdout_offset"] == len(message.encode("utf-16le"))
        else:
            assert result.state == "failed" and result.error_type == "CommandExitError"
        assert isinstance(result.value, dict) and result.value["exit_code"] == 7
        assert result.value["stdout"] == message and result.value["stderr"] == stderr
        assert not await asyncio.to_thread(Path(calls[0][0][-1]).exists)
    finally:
        await runner.stop()


@pytest.mark.parametrize("operation", ["timeout", "stop", "disconnect"])
async def test_wsl_timeout_stop_and_disconnect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, operation: str
) -> None:
    calls = _stub_wsl(monkeypatch, "import time; time.sleep(60)")
    runner = CommandRunner(tmp_path)
    deadline = asyncio.get_running_loop().time() + 10
    try:
        result = await runner.run(
            CommandParameters(
                command="sleep 60",
                shell="wsl",
                distro="Ubuntu",
                cwd="~",
                background=operation != "timeout",
                timeout_seconds=0.1,
            ),
            deadline,
        )
        assert isinstance(result.value, dict)
        script = Path(calls[0][0][-1])
        if operation == "timeout":
            assert result.state == "unknown" and result.error_type == "CommandTimeout"
        else:
            assert result.value["status"] == "running" and await asyncio.to_thread(script.is_file)
            assert result.value["shell"] == "wsl" and result.value["distro"] == "Ubuntu"
            task_id = str(result.value["task_id"])
            listed = await runner.manage_task(CommandTaskParameters(), deadline)
            assert (
                isinstance(listed.value, dict) and listed.value["tasks"] == runner.snapshot_tasks()
            )
            summary = runner.snapshot_tasks()[0]
            assert summary["shell"] == "wsl" and summary["distro"] == "Ubuntu"
            if operation == "disconnect":
                await runner.stop()
            result = await runner.manage_task(
                CommandTaskParameters(
                    operation="stop" if operation == "stop" else "read", task_id=task_id
                ),
                deadline,
            )
            assert isinstance(result.value, dict)
            assert result.value["status"] == ("stopped" if operation == "stop" else "interrupted")
        assert result.value["shell"] == "wsl" and result.value["distro"] == "Ubuntu"
        assert not await asyncio.to_thread(script.exists)
    finally:
        await runner.stop()


async def test_wsl_launch_failure_cleans_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SystemRoot", str(tmp_path))
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    runner = CommandRunner(tmp_path)
    try:
        result = await runner.run(
            CommandParameters(command="pwd", shell="wsl"), asyncio.get_running_loop().time() + 10
        )
        assert result.error_type == "CommandStartFailed" and isinstance(result.value, dict)
        assert not result.value["started"] and "wsl.exe" in str(result.error)
        assert not await asyncio.to_thread(lambda: list(tmp_path.glob("purrcept-cmd-*.sh")))
        with pytest.raises(CapabilityInputError, match="工作目录"):
            await runner.run(
                CommandParameters(command="pwd", shell="wsl", cwd="missing"),
                asyncio.get_running_loop().time() + 10,
            )
    finally:
        await runner.stop()


async def test_command_uses_config_directory_host_environment_and_utf8(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = tmp_path / "工作 目录"
    directory.mkdir()
    monkeypatch.setenv("PURRCEPT_COMMAND_TEST", "环境值")
    runner = CommandRunner(tmp_path)
    try:
        outcome = await runner.run(
            CommandParameters(
                command="[Console]::Out.Write('中文\"$'); [Console]::Error.Write('提示'); "
                "Set-Content -LiteralPath 'proof.txt' "
                "-Value $env:PURRCEPT_COMMAND_TEST -Encoding UTF8",
                cwd="工作 目录",
            ),
            asyncio.get_running_loop().time() + 15,
        )
        assert outcome.state == "confirmed" and isinstance(outcome.value, dict)
        assert outcome.value["exit_code"] == 0
        assert outcome.value["stdout"] == '中文"$'
        assert outcome.value["stderr"] == "提示"
        assert outcome.value["cwd"] == str(directory)
        assert (directory / "proof.txt").read_text(encoding="utf-8-sig").strip() == "环境值"
        # 每次都是独立 shell，不能把上一命令的 Set-Location 泄漏成下一次默认目录。
        await runner.run(
            CommandParameters(command="Set-Location .."), asyncio.get_running_loop().time() + 15
        )
        second = await runner.run(
            CommandParameters(command="(Get-Location).Path"), asyncio.get_running_loop().time() + 15
        )
        assert isinstance(second.value, dict) and str(tmp_path) in str(second.value["stdout"])
    finally:
        await runner.stop()


@pytest.mark.parametrize(
    "script,code", [("exit 7", 7), ("throw '明确失败'", 1), ("& cmd /c exit 9", 9)]
)
async def test_command_preserves_nonzero_exit_and_errors(
    tmp_path: Path, script: str, code: int
) -> None:
    runner = CommandRunner(tmp_path)
    try:
        outcome = await runner.run(
            CommandParameters(command=script), asyncio.get_running_loop().time() + 15
        )
        assert outcome.state == "failed" and outcome.error_type == "CommandExitError"
        assert isinstance(outcome.value, dict) and outcome.value["exit_code"] == code
        if "throw" in script:
            assert "明确失败" in str(outcome.value["stderr"])
    finally:
        await runner.stop()


async def test_command_drains_both_streams_after_output_limit(tmp_path: Path) -> None:
    runner = CommandRunner(tmp_path)
    try:
        outcome = await runner.run(
            CommandParameters(
                command="[Console]::Out.Write('x' * 200000); [Console]::Error.Write('y' * 200000)",
                max_output_bytes=256,
            ),
            asyncio.get_running_loop().time() + 15,
        )
        assert outcome.state == "confirmed" and isinstance(outcome.value, dict)
        assert outcome.value["stdout"] == "x" * 256 and outcome.value["stderr"] == "y" * 256
        assert outcome.value["stdout_truncated"] and outcome.value["stderr_truncated"]
    finally:
        await runner.stop()


async def test_timeout_keeps_output_and_prior_effects(tmp_path: Path) -> None:
    runner = CommandRunner(tmp_path)
    try:
        outcome = await runner.run(
            CommandParameters(
                command="Set-Content 'before.txt' '已完成'; "
                "[Console]::Out.Write('partial'); Start-Sleep 20",
                timeout_seconds=3,
            ),
            asyncio.get_running_loop().time() + 15,
        )
        assert outcome.state == "unknown" and outcome.error_type == "CommandTimeout"
        assert isinstance(outcome.value, dict) and outcome.value["timed_out"]
        assert outcome.value["stdout"] == "partial"
        assert (tmp_path / "before.txt").exists()
    finally:
        await runner.stop()


async def test_stop_reclaims_descendants_after_cancelled_waiter(tmp_path: Path) -> None:
    runner = CommandRunner(tmp_path)
    child_script = base64.b64encode("Start-Sleep 30".encode("utf-16-le")).decode("ascii")
    script = (
        "$p = Start-Process -WindowStyle Hidden -PassThru -FilePath "
        "($env:SystemRoot + '/System32/WindowsPowerShell/v1.0/powershell.exe') "
        f"-ArgumentList '-NoProfile -NonInteractive -EncodedCommand {child_script}'; "
        "Set-Content -LiteralPath 'child.pid' -Value $p.Id; Start-Sleep 30"
    )
    waiting = asyncio.create_task(
        runner.run(CommandParameters(command=script), asyncio.get_running_loop().time() + 20)
    )
    api, handle = _probe(), None
    try:
        await _wait_file(tmp_path / "child.pid")
        pid = int((tmp_path / "child.pid").read_text().strip())
        handle = api.OpenProcess(0x00100000 | 0x1000, False, pid)
        assert handle is not None and api.WaitForSingleObject(handle, 0) == 258
        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting
        assert api.WaitForSingleObject(handle, 0) == 258
        await asyncio.wait_for(runner.stop(), 5)
        assert api.WaitForSingleObject(handle, 0) == 0
    finally:
        await runner.stop()
        await asyncio.gather(waiting, return_exceptions=True)
        if handle is not None:
            assert api.CloseHandle(handle)


async def test_stop_before_scheduled_start_and_expired_deadline_do_not_launch(
    tmp_path: Path,
) -> None:
    runner = CommandRunner(tmp_path)
    pending = asyncio.create_task(
        runner.run(
            CommandParameters(command="Set-Content 'unexpected.txt' yes"),
            asyncio.get_running_loop().time() + 15,
        )
    )
    await asyncio.sleep(0)
    await runner.stop()
    outcome = await pending
    assert outcome.state == "failed" and not (tmp_path / "unexpected.txt").exists()
    expired = await runner.run(
        CommandParameters(command="echo late"), asyncio.get_running_loop().time() - 1
    )
    assert isinstance(expired.value, dict) and expired.value["started"] is False


@pytest.mark.parametrize("script,cwd", [("echo ok", "missing"), ("echo\0bad", None)])
async def test_command_rejects_invalid_input_before_launch(
    tmp_path: Path, script: str, cwd: str | None
) -> None:
    runner = CommandRunner(tmp_path)
    with pytest.raises(CapabilityInputError):
        await runner.run(
            CommandParameters(command=script, cwd=cwd), asyncio.get_running_loop().time() + 15
        )
    await runner.stop()


async def test_launch_failure_returns_explicit_not_started(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SystemRoot", str(tmp_path / "missing-windows"))
    runner = CommandRunner(tmp_path)
    outcome = await runner.run(
        CommandParameters(command="echo ok"), asyncio.get_running_loop().time() + 15
    )
    assert outcome.error_type == "CommandStartFailed" and isinstance(outcome.value, dict)
    assert outcome.value["started"] is False and outcome.value["exit_code"] is None
    await runner.stop()


def _host(tmp_path: Path) -> EngineHost:
    """只装配离线电脑驱动与真实执行器，模型端点不会被调用。"""
    config = EngineConfig.validate(
        {
            "host": {"data_dir": tmp_path / "data"},
            "console": False,
            "models": {
                "test": {
                    "kind": "generation",
                    "model": "openai/offline",
                    "api_base": "http://127.0.0.1:9999/v1",
                    "api_key": "synthetic",
                    "context_window": 100000,
                    "max_output_tokens": 1000,
                }
            },
            "subject": {"foreground": "test"},
            "plugins": [{"instance_id": "computer", "entry": "computer-fixture"}],
        },
        base_dir=tmp_path,
    )
    return EngineHost(config, plugin_factories={"computer-fixture": make_factory(OfflineDriver)})


async def test_host_worker_requires_connection_and_persists_command_receipt(tmp_path: Path) -> None:
    host = _host(tmp_path)
    await host.start()
    try:
        rejected = await host.execute(
            'from world import me\nreturn await me.computer.command(command="echo forbidden")'
        )
        assert rejected.calls[-1].state == "failed"
        action = await host.execute(
            "from world import me\nawait me.computer.connect()\n"
            "return await me.computer.command("
            'command="Set-Content receipt.txt ok; Write-Output 已执行")'
        )
        assert action.state == "completed" and len(action.calls) == 2
        receipt = action.calls[-1]
        assert receipt.state == "confirmed" and receipt.result_json is not None
        result = decode_object(receipt.result_json.encode())
        assert result["started"] and result["exit_code"] == 0
        assert "已执行" in str(result["stdout"]) and (tmp_path / "receipt.txt").exists()
    finally:
        await host.close()


async def test_disconnect_interrupts_running_command_and_reconnect_allows_new_call(
    tmp_path: Path,
) -> None:
    host = _host(tmp_path)
    await host.start()
    running: asyncio.Task[object] | None = None
    try:
        await host.execute("from world import me\nawait me.computer.connect()")
        running = asyncio.create_task(
            host.execute(
                "from world import me\nawait me.computer.command("
                'command="Set-Content started.txt yes; Start-Sleep 30")'
            )
        )
        await _wait_file(tmp_path / "started.txt")
        await host.execute("from world import me\nawait me.computer.disconnect()")
        action = await running
        receipt = action.calls[-1]
        assert receipt.state == "unknown" and receipt.result_json is not None
        assert decode_object(receipt.result_json.encode())["interrupted"] is True
        again = await host.execute(
            "from world import me\nawait me.computer.connect()\n"
            'return await me.computer.command(command="echo 再次运行")'
        )
        assert again.calls[-1].state == "confirmed"
    finally:
        await host.close()
        if running is not None:
            await asyncio.gather(running, return_exceptions=True)


@pytest.mark.parametrize(
    "payload",
    [
        {"command": "echo ok", "label": "前台不允许"},
        {"command": "echo ok", "max_runtime_seconds": 10},
        {"command": "echo ok", "background": True, "max_runtime_seconds": 0.5},
        {"command": "echo ok", "background": True, "max_runtime_seconds": 86401},
        {"command": "echo ok", "background": True, "label": "   "},
    ],
)
def test_background_command_parameters_reject_invalid_fields(
    payload: dict[str, object],
) -> None:
    with pytest.raises(ValidationError):
        CommandParameters.model_validate(payload)


@pytest.mark.parametrize(
    "payload",
    [
        {"operation": "read"},
        {"operation": "stop"},
        {"operation": "list", "task_id": "abc"},
        {"operation": "list", "wait_seconds": 1},
        {"operation": "list", "stdout_offset": 0},
        {"operation": "stop", "task_id": "abc", "stderr_offset": 0},
        {"operation": "stop", "task_id": "abc", "wait_seconds": 1},
        {"operation": "read", "task_id": "abc", "tail_bytes": 128},
        {"operation": "read", "task_id": "abc", "wait_seconds": 61},
    ],
)
def test_command_task_parameters_reject_invalid_fields(payload: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        CommandTaskParameters.model_validate(payload)


async def test_background_rolling_buffer_tail_and_incremental_utf8_offsets(
    tmp_path: Path,
) -> None:
    runner = CommandRunner(tmp_path, stream_buffer_bytes=1600)
    try:
        deadline = asyncio.get_running_loop().time() + 20
        script = (
            "[Console]::Out.Write(('中文日志行0123456789' * 140)); "
            '[Console]::Out.Write("`r下载进度 42%`r下载进度 100%")'
        )
        launched = await runner.run(
            CommandParameters(command=script, background=True, label="大输出任务"),
            deadline,
        )
        assert launched.state == "confirmed" and isinstance(launched.value, dict)
        task_id = launched.value["task_id"]
        assert isinstance(task_id, str)
        assert launched.value["background"] is True and launched.value["status"] == "running"

        # 等待自然结束后先从偏移 0 分页续读，验证滑出字节统计与多字节 UTF-8 边界无乱码。
        first = await runner.manage_task(
            CommandTaskParameters(
                operation="read", task_id=task_id, stdout_offset=0, tail_bytes=300, wait_seconds=10
            ),
            asyncio.get_running_loop().time() + 15,
        )
        assert isinstance(first.value, dict) and first.value["status"] == "completed"
        assert first.value["exit_code"] == 0
        assert int(str(first.value["stdout_dropped_bytes"])) > 0
        assert first.value["stdout_has_more"] is True
        chunks = [str(first.value["stdout"])]
        next_offset = int(str(first.value["next_stdout_offset"]))
        has_more = True
        while has_more:
            page = await runner.manage_task(
                CommandTaskParameters(
                    operation="read", task_id=task_id, stdout_offset=next_offset, tail_bytes=300
                ),
                asyncio.get_running_loop().time() + 10,
            )
            assert isinstance(page.value, dict)
            chunks.append(str(page.value["stdout"]))
            next_offset = int(str(page.value["next_stdout_offset"]))
            has_more = bool(page.value["stdout_has_more"])
        combined = "".join(chunks)
        assert "\ufffd" not in combined and "下载进度 100%" in combined

        tail = await runner.manage_task(
            CommandTaskParameters(operation="read", task_id=task_id, tail_bytes=256),
            asyncio.get_running_loop().time() + 10,
        )
        assert isinstance(tail.value, dict)
        assert "\ufffd" not in str(tail.value["stdout"])
        assert "下载进度 100%" in str(tail.value["stdout"])
        assert tail.value["last_output_line"] == "下载进度 100%"

        with pytest.raises(CapabilityInputError):
            await runner.manage_task(
                CommandTaskParameters(operation="read", task_id="missing-task"),
                asyncio.get_running_loop().time() + 10,
            )
    finally:
        await runner.stop()


async def test_background_read_wait_seconds_returns_on_exit_or_running_timeout(
    tmp_path: Path,
) -> None:
    runner = CommandRunner(tmp_path)
    try:
        short = await runner.run(
            CommandParameters(
                command="Start-Sleep -Milliseconds 150; Write-Output 短任务完成",
                background=True,
            ),
            asyncio.get_running_loop().time() + 15,
        )
        assert isinstance(short.value, dict)
        short_id = str(short.value["task_id"])
        waited = await runner.manage_task(
            CommandTaskParameters(operation="read", task_id=short_id, wait_seconds=10),
            asyncio.get_running_loop().time() + 15,
        )
        assert isinstance(waited.value, dict)
        assert waited.value["status"] == "completed" and waited.value["exit_code"] == 0
        assert "短任务完成" in str(waited.value["stdout"])

        long_task = await runner.run(
            CommandParameters(command="Write-Output 正在下载; Start-Sleep 20", background=True),
            asyncio.get_running_loop().time() + 15,
        )
        assert isinstance(long_task.value, dict)
        long_id = str(long_task.value["task_id"])
        partial = await runner.manage_task(
            CommandTaskParameters(operation="read", task_id=long_id, wait_seconds=0.35),
            asyncio.get_running_loop().time() + 15,
        )
        assert isinstance(partial.value, dict)
        assert partial.value["status"] == "running" and partial.value["exit_code"] is None
    finally:
        await runner.stop()


async def test_background_max_runtime_seconds_terminates_and_notifies(tmp_path: Path) -> None:
    events: list[BackgroundTaskNotification] = []

    async def on_exit(event: BackgroundTaskNotification) -> None:
        events.append(event)

    runner = CommandRunner(tmp_path, on_background_exit=on_exit)
    try:
        launched = await runner.run(
            CommandParameters(
                command="Set-Content before.txt 1; [Console]::Out.Write('ticking'); Start-Sleep 20",
                background=True,
                max_runtime_seconds=1.0,
            ),
            asyncio.get_running_loop().time() + 15,
        )
        assert isinstance(launched.value, dict)
        task_id = str(launched.value["task_id"])
        read_outcome = await runner.manage_task(
            CommandTaskParameters(operation="read", task_id=task_id, wait_seconds=10),
            asyncio.get_running_loop().time() + 15,
        )
        assert isinstance(read_outcome.value, dict)
        assert read_outcome.value["status"] == "timed_out"
        assert read_outcome.value["exit_code"] is None
        assert "ticking" in str(read_outcome.value["stdout"])
        assert (tmp_path / "before.txt").exists()

        for _ in range(100):
            if events:
                break
            await asyncio.sleep(0.02)
        assert len(events) == 1
        assert events[0].task_id == task_id and events[0].status == "timed_out"
        assert events[0].exit_code is None
    finally:
        await runner.stop()


async def test_background_stop_reclaims_descendants_without_exit_notification(
    tmp_path: Path,
) -> None:
    events: list[BackgroundTaskNotification] = []

    async def on_exit(event: BackgroundTaskNotification) -> None:
        events.append(event)

    runner = CommandRunner(tmp_path, on_background_exit=on_exit)
    child_script = base64.b64encode("Start-Sleep 30".encode("utf-16-le")).decode("ascii")
    script = (
        "$p = Start-Process -WindowStyle Hidden -PassThru -FilePath "
        "($env:SystemRoot + '/System32/WindowsPowerShell/v1.0/powershell.exe') "
        f"-ArgumentList '-NoProfile -NonInteractive -EncodedCommand {child_script}'; "
        "Set-Content -LiteralPath 'bg_child.pid' -Value $p.Id; Start-Sleep 30"
    )
    api, handle = _probe(), None
    try:
        launched = await runner.run(
            CommandParameters(command=script, background=True, label="含孙进程任务"),
            asyncio.get_running_loop().time() + 15,
        )
        assert isinstance(launched.value, dict)
        task_id = str(launched.value["task_id"])
        await _wait_file(tmp_path / "bg_child.pid")
        pid = int((tmp_path / "bg_child.pid").read_text().strip())
        handle = api.OpenProcess(0x00100000 | 0x1000, False, pid)
        assert handle is not None and api.WaitForSingleObject(handle, 0) == 258

        stopped = await runner.manage_task(
            CommandTaskParameters(operation="stop", task_id=task_id),
            asyncio.get_running_loop().time() + 15,
        )
        assert isinstance(stopped.value, dict)
        assert stopped.value["already_finished"] is False
        assert stopped.value["status"] == "stopped"
        assert stopped.value["exit_code"] is None
        assert api.WaitForSingleObject(handle, 0) == 0

        repeated = await runner.manage_task(
            CommandTaskParameters(operation="stop", task_id=task_id),
            asyncio.get_running_loop().time() + 15,
        )
        assert isinstance(repeated.value, dict)
        assert repeated.value["already_finished"] is True
        assert repeated.value["status"] == "stopped"
        await asyncio.sleep(0.05)
        assert events == []
    finally:
        await runner.stop()
        if handle is not None:
            assert api.CloseHandle(handle)


async def test_background_concurrency_limit_and_history_pruning(tmp_path: Path) -> None:
    runner = CommandRunner(tmp_path, max_background_tasks=2, max_finished_history=2)
    try:
        first = await runner.run(
            CommandParameters(command="Start-Sleep 20", background=True, label="常驻1"),
            asyncio.get_running_loop().time() + 15,
        )
        second = await runner.run(
            CommandParameters(command="Start-Sleep 20", background=True, label="常驻2"),
            asyncio.get_running_loop().time() + 15,
        )
        assert isinstance(first.value, dict) and isinstance(second.value, dict)
        first_id = str(first.value["task_id"])
        second_id = str(second.value["task_id"])

        with pytest.raises(CapabilityInputError):
            await runner.run(
                CommandParameters(command="echo over-limit", background=True),
                asyncio.get_running_loop().time() + 15,
            )

        # 停掉一个常驻任务，仅保留 second_id 运行，连续完成 3 个短任务验证历史只保留最新 2 条。
        await runner.manage_task(
            CommandTaskParameters(operation="stop", task_id=first_id),
            asyncio.get_running_loop().time() + 10,
        )
        finished_ids: list[str] = []
        for index in range(3):
            item = await runner.run(
                CommandParameters(
                    command=f"Write-Output fin-{index}", background=True, label=f"短任务{index}"
                ),
                asyncio.get_running_loop().time() + 15,
            )
            assert isinstance(item.value, dict)
            tid = str(item.value["task_id"])
            finished_ids.append(tid)
            await runner.manage_task(
                CommandTaskParameters(operation="read", task_id=tid, wait_seconds=10),
                asyncio.get_running_loop().time() + 15,
            )

        listed = await runner.manage_task(
            CommandTaskParameters(operation="list"), asyncio.get_running_loop().time() + 10
        )
        assert isinstance(listed.value, dict)
        assert listed.value["running_count"] == 1
        tasks = listed.value["tasks"]
        assert isinstance(tasks, list)
        kept_ids = {str(entry["task_id"]) for entry in tasks if isinstance(entry, dict)}
        # 已结束任务（first_id 与 finished_ids[0..2]）上限为 2，只保留 newest [1],[2]；
        # 运行中的 second_id 绝不能被淘汰。
        assert second_id in kept_ids
        assert finished_ids[1] in kept_ids and finished_ids[2] in kept_ids
        assert first_id not in kept_ids and finished_ids[0] not in kept_ids
    finally:
        await runner.stop()


@pytest.mark.parametrize("shell", ["powershell", "wsl"])
async def test_runtime_background_context_and_wakeup_submission(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shell: Literal["powershell", "wsl"]
) -> None:
    database = await Store.open(tmp_path / "bg.sqlite3")
    driver = OfflineDriver()
    runtime = ComputerRuntime(
        "computer",
        lambda: driver,
        Inputs(database),
        EvidenceAccess(database.evidence, 8000),
        ObservationPolicy(),
        tmp_path / "preferences.json",
        screenshot_dir=tmp_path / ".purrcept" / "computer-screenshots",
        command_base_dir=tmp_path,
    )
    try:
        await runtime.connect()
        running_res = await runtime.command(
            CommandParameters(
                command="Write-Output 构建中; Start-Sleep 20", background=True, label="编译"
            ),
            asyncio.get_running_loop().time() + 15,
        )
        assert isinstance(running_res.value, dict)
        running_id = str(running_res.value["task_id"])

        context = await runtime.prepare_request()
        bg_ctx = context.get("background_commands")
        assert isinstance(bg_ctx, list) and len(bg_ctx) == 1
        assert isinstance(bg_ctx[0], dict) and bg_ctx[0]["task_id"] == running_id
        assert bg_ctx[0]["label"] == "编译" and bg_ctx[0]["status"] == "running"

        await runtime.command_task(
            CommandTaskParameters(operation="stop", task_id=running_id),
            asyncio.get_running_loop().time() + 10,
        )
        quiet = await runtime.command(
            CommandParameters(
                command="Write-Output quiet-exit", background=True, notify_on_exit=False
            ),
            asyncio.get_running_loop().time() + 15,
        )
        assert isinstance(quiet.value, dict)
        await runtime.command_task(
            CommandTaskParameters(
                operation="read", task_id=str(quiet.value["task_id"]), wait_seconds=10
            ),
            asyncio.get_running_loop().time() + 15,
        )
        await asyncio.sleep(0.05)
        assert not await database.pending()

        params = CommandParameters(
            command="Write-Output hello-notify",
            background=True,
            label="下载完成通知",
            notify_on_exit=True,
        )
        if shell == "wsl":
            _stub_wsl(monkeypatch, "print('hello-notify')")
            params = CommandParameters(
                command="echo hello-notify",
                shell="wsl",
                distro="Ubuntu",
                background=True,
                label="下载完成通知",
            )
        notify = await runtime.command(
            params,
            asyncio.get_running_loop().time() + 15,
        )
        assert isinstance(notify.value, dict)
        notify_id = str(notify.value["task_id"])
        for _ in range(150):
            pending = await database.pending()
            if pending:
                break
            await asyncio.sleep(0.02)
        pending = await database.pending()
        assert len(pending) == 1
        assert pending[0].source.event_kind == "computer.command_task"
        assert pending[0].source.native_event_id == f"{notify_id}:completed"
        assert pending[0].context.minimum_wake is True
        details = decode_object(pending[0].context.details_json.encode())
        assert details["shell"] == shell
        if shell == "wsl":
            assert details["distro"] == "Ubuntu"
        assert "下载完成通知" in pending[0].text and "hello-notify" in pending[0].text
    finally:
        await runtime.close()
        await database.close()


async def test_host_e2e_background_parallel_foreground_notification_and_disconnect(
    tmp_path: Path,
) -> None:
    host = _host(tmp_path)
    await host.start()
    child_script = base64.b64encode("Start-Sleep 30".encode("utf-16-le")).decode("ascii")
    long_script = (
        "$p = Start-Process -WindowStyle Hidden -PassThru -FilePath "
        "($env:SystemRoot + '/System32/WindowsPowerShell/v1.0/powershell.exe') "
        f"-ArgumentList '-NoProfile -NonInteractive -EncodedCommand {child_script}'; "
        "Set-Content -LiteralPath 'e2e_child.pid' -Value $p.Id; Start-Sleep 30"
    )
    api, handle = _probe(), None
    try:
        conn_act = await host.execute("from world import me\nreturn await me.computer.connect()")
        assert conn_act.result_json is not None
        conn_receipt = decode_object(conn_act.result_json.encode())
        assert conn_receipt["connected"] is True

        panel = await host.query_panel()
        devices = panel.get("devices")
        assert isinstance(devices, list)
        comp_dev = next(
            d for d in devices if isinstance(d, dict) and d.get("instance_id") == "computer"
        )
        comp_snap = comp_dev["state"]
        assert isinstance(comp_snap, dict)
        connection_id = comp_snap["connection_id"]
        assert isinstance(connection_id, str)

        # 启动长时后台任务与短时通知任务，并验证同步前台 command 不被阻塞。
        launch_act = await host.execute(
            "from world import me\nreturn await me.computer.command("
            f'command={long_script!r}, background=True, label="长时下载")'
        )
        assert launch_act.state == "completed" and launch_act.result_json is not None
        bg_info = decode_object(launch_act.result_json.encode())
        long_id = str(bg_info["task_id"])
        assert bg_info["status"] == "running"

        fg_act = await host.execute(
            "from world import me\nreturn await me.computer.command("
            'command="Write-Output 前台即时完成", timeout_seconds=5)'
        )
        assert fg_act.state == "completed" and fg_act.result_json is not None
        assert "前台即时完成" in str(decode_object(fg_act.result_json.encode())["stdout"])

        short_act = await host.execute(
            "from world import me\n"
            't = await me.computer.command(command="Write-Output 自然完成", background=True)\n'
            'await me.computer.command_task(operation="read", '
            'task_id=t["task_id"], wait_seconds=10)\n'
            "return t"
        )
        assert short_act.state == "completed" and short_act.result_json is not None
        short_id = str(decode_object(short_act.result_json.encode())["task_id"])

        notified = None
        source = InputSource(
            "computer", "host", connection_id, "computer.command_task", f"{short_id}:completed"
        )
        for _ in range(100):
            notified = await host.query_native_input(source)
            if notified is not None:
                break
            await asyncio.sleep(0.02)
        assert notified is not None and notified.context.minimum_wake is True

        await _wait_file(tmp_path / "e2e_child.pid")
        pid = int((tmp_path / "e2e_child.pid").read_text().strip())
        handle = api.OpenProcess(0x00100000 | 0x1000, False, pid)
        assert handle is not None and api.WaitForSingleObject(handle, 0) == 258

        await host.execute("from world import me\nawait me.computer.disconnect()")
        assert api.WaitForSingleObject(handle, 0) == 0

        # 断开后仍可查询被中断任务状态，且不投递 interrupted 唤醒通知。
        after_disc = await host.execute(
            "from world import me\nreturn await me.computer.command_task("
            f'operation="read", task_id="{long_id}")'
        )
        assert after_disc.state == "completed" and after_disc.result_json is not None
        assert decode_object(after_disc.result_json.encode())["status"] == "interrupted"
        assert (
            await host.query_native_input(
                InputSource(
                    "computer",
                    "host",
                    connection_id,
                    "computer.command_task",
                    f"{long_id}:interrupted",
                )
            )
            is None
        )

        # 重连后仍可继续启动新后台任务。
        relaunch = await host.execute(
            "from world import me\nawait me.computer.connect()\n"
            't = await me.computer.command(command="Write-Output 重连成功", background=True)\n'
            'return await me.computer.command_task(operation="read", '
            'task_id=t["task_id"], wait_seconds=10)'
        )
        assert relaunch.state == "completed" and relaunch.result_json is not None
        re_data = decode_object(relaunch.result_json.encode())
        assert re_data["status"] == "completed" and "重连成功" in str(re_data["stdout"])
    finally:
        await host.close()
        if handle is not None:
            assert api.CloseHandle(handle)


def _list_temp_ps1(directory: Path) -> set[str]:
    return {p.name for p in directory.glob("purrcept-cmd-*.ps1")}


async def test_long_command_uses_temp_file_utf8_and_cleans_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """超过命令行编码阈值的长脚本自动经临时 UTF-8 BOM 文件执行，前台与后台结束后均无残留。"""
    temp_dir = tmp_path / "cmd_tmp"
    temp_dir.mkdir()
    monkeypatch.setenv("TEMP", str(temp_dir))
    monkeypatch.setenv("TMP", str(temp_dir))

    # 12000+ 字符在 UTF-16LE + Base64 下超过 32000 字符，必然走 -File 临时脚本分支。
    padding = "# " + ("长脚本填充" * 2400) + "\n"
    script = (
        padding
        + "$scriptPath = $PSCommandPath\n"
        + "[Console]::Out.Write('超长中文成功|' + [IO.Path]::GetFileName($scriptPath))"
    )
    assert len(script) > 12000

    runner = CommandRunner(tmp_path)
    try:
        outcome = await runner.run(
            CommandParameters(command=script),
            asyncio.get_running_loop().time() + 25,
        )
        assert outcome.state == "confirmed" and isinstance(outcome.value, dict)
        assert outcome.value["exit_code"] == 0
        fg_out = str(outcome.value["stdout"])
        assert fg_out.startswith("超长中文成功|purrcept-cmd-") and fg_out.endswith(".ps1")
        assert _list_temp_ps1(temp_dir) == set()

        bg = await runner.run(
            CommandParameters(command=script, background=True, label="long-bg"),
            asyncio.get_running_loop().time() + 25,
        )
        assert bg.state == "confirmed" and isinstance(bg.value, dict)
        task_id = str(bg.value["task_id"])
        read = await runner.manage_task(
            CommandTaskParameters(operation="read", task_id=task_id, wait_seconds=20.0),
            asyncio.get_running_loop().time() + 25,
        )
        assert read.state == "confirmed" and isinstance(read.value, dict)
        assert read.value["status"] == "completed"
        bg_out = str(read.value["stdout"])
        assert bg_out.startswith("超长中文成功|purrcept-cmd-") and bg_out.endswith(".ps1")
    finally:
        await runner.stop()
    assert _list_temp_ps1(temp_dir) == set()


async def test_worker_searches_branches_and_edits_files_without_shell(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """真实隔离 Worker 在一次行动中读取完整结果，按版本修改再复核。"""

    async def forbidden(*args: object, **kwargs: object) -> None:
        pytest.fail("文件能力不应借用宿主命令。")

    monkeypatch.setattr(CommandRunner, "run", forbidden)
    host = _host(tmp_path)
    await host.start()
    try:
        denied = await host.execute(
            'from world import me\nreturn await me.computer.write_file(path="a", content="x")'
        )
        assert denied.calls[0].state == "failed" and not (tmp_path / "a").exists()
        action = await host.execute(
            """from world import me
import tomllib
await me.computer.connect()
await me.computer.write_file(path="配置.toml", content="debug = true")
listing = await me.computer.list_dir()
hits = await me.computer.search_files(pattern="*.toml", query="debug", recursive=False)
file = await me.computer.read_file(path=hits.matches[0].path)
if listing.count and tomllib.loads(file.content)["debug"]:
    updated = await me.computer.edit_file(
        path=file.path, old_text="debug = true", new_text="debug = false",
        expected_version=file.version
    )
    check = await me.computer.read_file(path=file.path)
    return {"changed": updated.changed, "ok": check.version == updated.version}
"""
        )
        assert action.state == "completed", action.error
        assert action.result_json and decode_object(action.result_json.encode()) == {
            "changed": True,
            "ok": True,
        }
        assert (tmp_path / "配置.toml").read_bytes() == b"debug = false"
        assert len(action.calls) == 7
        assert all(c.state == "confirmed" for c in action.calls)
    finally:
        await host.close()
