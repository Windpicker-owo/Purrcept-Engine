"""基于 FFplay 子进程的流式 PCM 播放器与媒体时钟解析器。"""

from __future__ import annotations

import asyncio
import math
import re
import struct
import subprocess
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Protocol

from purrcept_engine.plugin_system import AudioError
from purrcept_engine.plugins.audio.dsp import check_program
from purrcept_engine.plugins.audio.models import PlaybackResult

_CLOCK = re.compile(rb"^\s*(-?\d+(?:\.\d+)?)\s+[AM]-[AV]:")
_TERMINAL_CONTROL = re.compile(rb"\x1b\[[0-?]*[ -/]*[@-~]")


class AudioPlayer(Protocol):
    """串行音频播放器协议（内置实现为 FFplayPlayer 与 StreamingPlayer）。"""

    def check_available(self) -> None:
        """检查本地播放依赖是否可用。"""
        ...

    async def play(
        self,
        pcm: AsyncIterator[bytes],
        *,
        playback_id: str,
        deadline: float,
        started: Callable[[], Awaitable[None]],
        progress: Callable[[float, float], None],
    ) -> PlaybackResult:
        """流式播放单声道 S16 PCM，在真实时钟启动后回调 started 并持续上报进度。"""
        ...

    async def interrupt(self, playback_id: str | None = None) -> None:
        """中止当前播放并等待底层资源释放。"""
        ...

    async def close(self) -> None:
        """关闭播放器并拒绝后续播放。"""
        ...


async def launch(*arguments: str) -> asyncio.subprocess.Process:
    """启动外部音视频子进程（Windows 下隐藏控制台窗口）。

    Note: 屏蔽创建阶段取消，避免取消窗口在 Windows 上遗留孤儿进程。
    """
    task = asyncio.create_task(
        asyncio.create_subprocess_exec(
            *arguments,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    )
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        process = await task
        if process.returncode is None:
            process.kill()
        await process.wait()
        raise


class FFplayPlayer:
    """通过 FFplay 子进程 stdin 管道播放 PCM，并从 stderr stats 解析媒体时钟。"""

    def __init__(
        self,
        executable: str = "ffplay",
        *,
        sample_rate: int = 32000,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._executable, self._rate, self._clock = executable, sample_rate, monotonic
        self._process: asyncio.subprocess.Process | None = None
        self._closed, self._revoked = False, False
        self._playing = False
        self._identity: str | None = None
        self._feeding: asyncio.Task[None] | None = None

    def check_available(self) -> None:
        """确认播放器未关闭且 ffplay 可执行。"""
        if self._closed:
            raise AudioError("音频播放器已关闭。")
        check_program(self._executable)

    async def play(
        self,
        pcm: AsyncIterator[bytes],
        *,
        playback_id: str,
        deadline: float,
        started: Callable[[], Awaitable[None]],
        progress: Callable[[float, float], None],
    ) -> PlaybackResult:
        """启动 FFplay 流式播放 PCM，返回最终播放状态与已播放秒数。"""
        self.check_available()
        if self._playing:
            raise RuntimeError("音频队列违反单播放器不变量。")
        self._playing, self._revoked = True, False
        self._identity = playback_id
        adopted, elapsed = False, 0.0
        clock_changed, clock_ended = asyncio.Event(), False
        energies: list[float] = []
        pending = bytearray()
        frame_size = max(2, self._rate // 50 * 2)
        failures: list[bytes] = []
        status: str = "completed"
        process: asyncio.subprocess.Process | None = None
        tasks: list[asyncio.Task[None]] = []
        try:
            process = await launch(
                self._executable,
                "-nodisp",
                "-hide_banner",
                "-autoexit",
                "-loglevel",
                "error",
                "-stats",
                # PCM 格式已知。Debian 12 的 FFplay 默认会等更多数据甚至 EOF 才启动时钟，
                # 而供给端在预读达到 0.75 秒后会等待时钟，须限制探测窗口。
                "-probesize",
                "32",
                "-analyzeduration",
                "1",
                "-f",
                "s16le",
                "-ar",
                str(self._rate),
                # FFplay 使用输入声道布局选项；现代版本已移除旧的 -ac。
                # FFmpeg 的输出 -ac 仍有效，不能把两种程序的参数混用。
                "-ch_layout",
                "mono",
                "-i",
                "pipe:0",
            )
            self._process = process
            stdin, stderr = process.stdin, process.stderr
            if stdin is None or stderr is None:
                raise RuntimeError("播放器缺少已请求管道。")
            if self._revoked or self._closed:
                if process.returncode is None:
                    process.kill()
                return PlaybackResult("not_started", False)

            async def feed() -> None:
                written = 0
                try:
                    async for chunk in pcm:
                        if self._revoked or self._closed:
                            return
                        pending.extend(chunk)
                        while len(pending) >= frame_size:
                            frame = bytes(pending[:frame_size])
                            del pending[:frame_size]
                            samples = struct.unpack("<" + "h" * (len(frame) // 2), frame)
                            energy = (
                                math.sqrt(sum(sample * sample for sample in samples) / len(samples))
                                / 32768
                            )
                            energies.append(min(1.0, energy * 4))
                        stdin.write(chunk)
                        await stdin.drain()
                        written += len(chunk)
                        # 管道 drain 只说明 OS 接收，不表示声音已播放。等待媒体时钟
                        # 再取下一块，上游的 PCM/视素准备因此保持有限领先；停止仍由
                        # interrupt 取消本任务，时钟失效由外层总期限终止。
                        while (
                            written / (self._rate * 2) - elapsed > 0.75
                            and process.returncode is None
                            and not self._revoked
                            and not clock_ended
                        ):
                            clock_changed.clear()
                            await clock_changed.wait()
                finally:
                    stdin.close()

            async def observe() -> None:
                nonlocal adopted, elapsed, clock_ended
                buffer = bytearray()
                while piece := await stderr.read(2048):
                    buffer.extend(piece)
                    if len(buffer) > 8192:
                        raise AudioError("播放器诊断帧超过8 KiB。")
                    while (boundary := re.search(rb"[\r\n]", buffer)) is not None:
                        # 新版 FFplay 的 stats 会附带 ANSI 清行指令，管道输出也
                        # 可能保留它；这是显示控制，不是解码或设备错误。
                        line = _TERMINAL_CONTROL.sub(b"", bytes(buffer[: boundary.start()]))
                        del buffer[: boundary.end()]
                        if match := _CLOCK.match(line):
                            position = float(match.group(1))
                            if not math.isfinite(position) or position > 300:
                                raise AudioError("播放器媒体时钟无效。")
                            if position >= 0 and not self._revoked:
                                if not adopted:
                                    adopted = True
                                    await started()
                                elapsed = max(elapsed, position)
                                clock_changed.set()
                                index = min(len(energies) - 1, max(0, int(position * 50)))
                                progress(position, 0.0 if index < 0 else energies[index])
                        elif line.strip() and b"nan" not in line:
                            failures.append(line[:1024])
                            if len(failures) > 8:
                                raise AudioError("播放器报告过多错误。")
                tail = _TERMINAL_CONTROL.sub(b"", bytes(buffer))
                if tail.strip() and _CLOCK.match(tail) is None and b"nan" not in tail:
                    failures.append(tail[:1024])
                # EOF 唤醒预读等待，让进程退出或管道错误沿原终态路径结算。
                clock_ended = True
                clock_changed.set()

            tasks = [
                asyncio.create_task(feed(), name="audio-player-feed"),
                asyncio.create_task(observe(), name="audio-player-clock"),
            ]
            self._feeding = tasks[0]
            try:
                async with asyncio.timeout(max(0.0, deadline - self._clock())):
                    await asyncio.gather(*tasks)
                    code = await process.wait()
                if self._revoked:
                    status = "interrupted" if adopted else "not_started"
                elif code != 0 or failures or not adopted:
                    status = "failed"
            except TimeoutError:
                status = "timed_out" if adopted else "not_started"
            except asyncio.CancelledError:
                status = "interrupted" if adopted else "not_started"
            except (BrokenPipeError, ConnectionResetError):
                if not self._revoked:
                    status = "failed"
                    # 启动失败会先关闭 stdin，写入异常可能早于 stderr 排空。
                    # 归还进程前等待诊断任务，不能让通用管道错误覆盖真实原因。
                    try:
                        async with asyncio.timeout(max(0.0, deadline - self._clock())):
                            await process.wait()
                            await tasks[1]
                    except TimeoutError:
                        failures.append("播放器诊断等待超时。".encode())
                else:
                    status = "interrupted" if adopted else "not_started"
            if status == "completed":
                return PlaybackResult("completed", adopted, elapsed)
            if status == "interrupted":
                return PlaybackResult("interrupted", adopted, elapsed)
            if status == "timed_out":
                return PlaybackResult("timed_out", adopted, elapsed, "现场播放期限已到。")
            if status == "not_started":
                return PlaybackResult("not_started", False, elapsed, "播放资格已撤销或期限已到。")
            diagnostics = b"\n".join(failures).decode("utf-8", errors="replace").strip()
            exit_code = "未取得" if process.returncode is None else str(process.returncode)
            reason = diagnostics or (
                "未收到有效播放时钟。" if not adopted else "播放器未确认正常结束。"
            )
            return PlaybackResult(
                "failed", adopted, elapsed, f"FFplay 播放失败（退出码 {exit_code}）：{reason}"
            )
        finally:
            self._revoked = True
            if process is not None and process.returncode is None:
                process.kill()
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            if process is not None:
                await process.wait()
            if self._process is process:
                self._process = None
            self._playing = False
            if self._identity == playback_id:
                self._identity = None
                self._feeding = None

    async def interrupt(self, playback_id: str | None = None) -> None:
        """中止当前（或指定 playback_id 的）FFplay 播放并等待子进程退出。"""
        if playback_id is not None and playback_id != self._identity:
            return
        self._revoked = True
        # 杀播放器不会唤醒正在等网络或解码输出的 feed。主动取消本次消费者，
        # 让 play 的取消分支收回全部管道并交回真实终态，释放 AudioRuntime 队列。
        # 重复停止不能再次取消正在退出的迭代器，否则会打断其资源清理。
        feeding = self._feeding
        if feeding is not None and not feeding.done() and not feeding.cancelling():
            feeding.cancel()
        process = self._process
        if process is not None:
            if process.returncode is None:
                process.kill()
            await process.wait()

    async def close(self) -> None:
        """释放音频资源，完全不触碰身体连接。"""
        self._closed = True
        await self.interrupt()
