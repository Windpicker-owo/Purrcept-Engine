"""管理 Linux 行动 Worker 和命令的进程寿命，供执行服务及电脑插件调用。

Worker 在获得首帧之前受硬配额约束，命令使用独立监督进程等待整棵树。
宿主事件循环独占 poll、terminate 和 close，管道读写由调用方持有。
"""

from __future__ import annotations

import asyncio
import math
import os
import resource
import signal
import subprocess
import sys
from pathlib import Path
from typing import Self

if sys.platform != "linux":
    raise ImportError("Linux 进程监督仅支持 Linux。")

_TICKS = os.sysconf("SC_CLK_TCK")


class LinuxProcess:
    """持有一个新会话的直接子进程，退出时缓存其 CPU 统计。"""

    def __init__(self, process: subprocess.Popen[bytes], *, worker: bool) -> None:
        self._process = process
        self._worker = worker
        self._cpu = 0.0

    @classmethod
    def launch(
        cls,
        command: tuple[str, ...],
        *,
        cpu_seconds: float | None = 15.0,
        memory_bytes: int | None = 512 * 1024 * 1024,
        inherited_handles: tuple[int, ...] = (),
        standard_handles: tuple[int, int, int] | None = None,
        directory: Path | None = None,
        inherit_environment: bool = False,
    ) -> Self:
        """用白名单传递管道，Worker 不继承宿主环境，真实命令沿用当前账号。"""
        if (cpu_seconds is None) != (memory_bytes is None):
            raise ValueError("须同时指定 CPU 和内存限额。")
        if not command or not Path(command[0]).is_absolute():
            raise ValueError("子进程可执行文件必须是绝对路径。")
        worker = cpu_seconds is not None
        if worker:
            # 限制 glibc 为线程预留的虚拟地址空间，避免小额度被空闲 arena 占满。
            environment = {"LANG": "C.UTF-8", "MALLOC_ARENA_MAX": "1"}
            stdin = stdout = stderr = subprocess.DEVNULL
        else:
            if not inherit_environment or standard_handles is None:
                raise ValueError("宿主命令必须显式指定标准流与环境。")
            stdin, stdout, stderr = standard_handles
            environment = None
            # Popen 已经重定向标准流，不再把原始写端传给脚本。
            inherited_handles = ()
            if not os.access(command[0], os.X_OK):
                raise FileNotFoundError(f"找不到可执行的 shell：{command[0]}")
            command = (
                sys.executable,
                "-I",
                "-S",
                str(Path(__file__).with_name("supervisor.py")),
                str(os.getpid()),
                *command,
            )

        process = subprocess.Popen(
            command,
            stdin=stdin,
            stdout=stdout,
            stderr=stderr,
            cwd=directory,
            env=environment,
            pass_fds=inherited_handles,
            start_new_session=True,
        )
        try:
            if cpu_seconds is not None and memory_bytes is not None:
                # 此时仅可信入口可执行，宿主尚未发送 bootstrap。设限失败必须先回收，
                # 不能把未受限的进程交给执行服务。小数秒精度由宿主监控补足。
                budget = math.ceil(cpu_seconds)
                resource.prlimit(process.pid, resource.RLIMIT_CPU, (budget, budget + 1))
                resource.prlimit(process.pid, resource.RLIMIT_AS, (memory_bytes, memory_bytes))
            return cls(process, worker=worker)
        except BaseException:
            process.kill()
            process.wait()
            raise

    @property
    def pid(self) -> int:
        """返回宿主持有的进程 ID。"""
        return self._process.pid

    def poll(self) -> int | None:
        """仅在 Worker 或命令监督进程已退出时返回退出码。"""
        if self._worker and self._process.returncode is None:
            # 先取样再回收，避免 PID 被复用后读取其他进程的统计。
            stat = Path(f"/proc/{self.pid}/stat").read_bytes().rsplit(b")", 1)[1].split()
            self._cpu = (int(stat[11]) + int(stat[12])) / _TICKS
        return self._process.poll()

    @property
    def total_cpu_seconds(self) -> float:
        """返回最近一次 poll 采集的 Worker 用户态和内核态 CPU 总秒数。"""
        return self._cpu

    async def wait(self) -> int:
        """等待资源所有者退出，取消等待不影响之后的终止和再次等待。"""
        while True:
            if (code := self.poll()) is not None:
                return code
            await asyncio.sleep(0.02)

    def terminate(self) -> None:
        """直接终止 Worker，命令则通知监督进程清理所有后代再退出。"""
        if self._worker:
            self._process.kill()
        else:
            self._process.send_signal(signal.SIGTERM)

    def close(self) -> None:
        """Popen 在 poll 中回收子进程，调用方仍须先等待退出。"""
        if self.poll() is None:
            raise RuntimeError("进程仍在运行，须先终止并等待实际退出。")
