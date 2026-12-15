"""通过真实 Worker 验证无桌面连接、宿主脚本及 Linux 后代回收。"""

import asyncio
import os
import sys
from pathlib import Path

import pytest
from pydantic import ValidationError
from test_host_subject import config

from purrcept_engine import EngineConfig, EngineHost
from purrcept_engine.plugins.computer.command import (
    CommandParameters,
    CommandRunner,
    CommandTaskParameters,
)
from purrcept_engine.values import decode_object


async def test_headless_connection_and_catalog(tmp_path: Path) -> None:
    """不装配采集时仍需显式连接，且文件和命令共享连接的撤销边界。"""
    raw = config(tmp_path / "data").model_dump()
    settings = {"desktop": False} if os.name == "nt" else {}
    raw["plugins"] = [{"instance_id": "computer", "entry": "computer", "config": settings}]
    host = EngineHost(EngineConfig.validate(raw, base_dir=tmp_path))
    await host.start()
    try:
        for name in ("screenshot", "foreground", "observe"):
            assert f"me.computer.{name}" not in host.catalog.bindings
        before = await host.execute(
            'from world import me\nreturn await me.computer.command(command="echo no")'
        )
        assert before.calls[-1].state == "failed"
        result = await host.execute(
            "from world import me\nawait me.computer.connect()\n"
            'await me.computer.write_file(path="note.txt", content="测试")\n'
            'await me.computer.command(command="echo ok")\n'
            "return await me.computer.disconnect()"
        )
        assert result.state == "completed", result.error
        assert (tmp_path / "note.txt").read_text(encoding="utf8") == "测试"
        status = decode_object(str(result.calls[0].result_json).encode())
        assert status["connected"] and not status["desktop_capture"] and not status["observing"]
        assert status["platform"] == sys.platform
        command = decode_object(str(result.calls[2].result_json).encode())
        assert command["shell"] == ("bash" if sys.platform == "linux" else "powershell")
        assert command["exit_code"] == 0 and str(command["stdout"]).strip() == "ok"
        after = await host.execute(
            'from world import me\nreturn await me.computer.read_file(path="note.txt")'
        )
        assert after.calls[-1].state == "failed"
    finally:
        await host.close()


@pytest.mark.skipif(sys.platform != "linux", reason="Linux 命令后端")
async def test_linux_shell_schema_errors_and_output(tmp_path: Path) -> None:
    """Linux 拒绝 WSL 参数，保留独立工作目录、非零退出码和中文双流。"""
    fields = CommandParameters.model_json_schema()["properties"]
    assert "distro" not in fields and fields["shell"]["default"] == "bash"
    with pytest.raises(ValidationError):
        CommandParameters.model_validate({"command": "pwd", "shell": "wsl"})
    with pytest.raises(ValidationError):
        CommandParameters.model_validate({"command": "pwd", "distro": "test"})

    runner = CommandRunner(tmp_path)
    (tmp_path / "子目录").mkdir()
    try:
        result = await runner.run(
            CommandParameters(command="pwd; printf 错误 >&2; exit 7", shell="sh", cwd="子目录"),
            asyncio.get_running_loop().time() + 10,
        )
        assert result.state == "failed" and isinstance(result.value, dict)
        assert result.value["exit_code"] == 7 and result.value["stderr"] == "错误"
        assert str(result.value["stdout"]).strip() == str(tmp_path / "子目录")
    finally:
        await runner.stop()


@pytest.mark.skipif(sys.platform != "linux", reason="Linux 进程树监督")
@pytest.mark.parametrize("background", [False, True])
async def test_linux_detached_child_released(tmp_path: Path, background: bool) -> None:
    """即使脚本已退出，超时和断开也必须回收脱离进程组且仍持有输出管道的后代。"""
    runner = CommandRunner(tmp_path)
    marker = tmp_path / "child"
    script = "setsid sh -c 'echo $$ > child.tmp; mv child.tmp child; exec sleep 60' &"
    try:
        async with asyncio.timeout(10):
            result = await runner.run(
                CommandParameters(command=script, background=background, timeout_seconds=1),
                asyncio.get_running_loop().time() + 8,
            )
            assert isinstance(result.value, dict)
            if background:
                while not marker.exists():
                    assert runner.running_count() == 1
                    await asyncio.sleep(0.02)
                await runner.stop()
                receipt = await runner.manage_task(
                    CommandTaskParameters(operation="read", task_id=str(result.value["task_id"])),
                    asyncio.get_running_loop().time() + 5,
                )
                assert isinstance(receipt.value, dict) and receipt.value["status"] == "interrupted"
            else:
                assert result.state == "unknown" and result.value["timed_out"]
            child_pid = int(marker.read_text())
            with pytest.raises(ProcessLookupError):
                os.kill(child_pid, 0)
    finally:
        await runner.stop()
