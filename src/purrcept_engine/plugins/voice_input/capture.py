"""基于 PortAudio（sounddevice）与 PyAV 重采样的本机麦克风采集驱动。"""

from __future__ import annotations

import asyncio
import logging
import queue
import time
from collections import deque
from collections.abc import AsyncGenerator, Callable
from importlib import import_module
from typing import TYPE_CHECKING, Any, cast

from purrcept_engine.plugins.voice_input.models import CaptureGap, InputDevice, VoiceInputError

if TYPE_CHECKING:
    import av as av_module

_logger = logging.getLogger(__name__)
_OVERFLOW_WINDOW_SECONDS = 5.0
_MAX_OVERFLOW_GAPS = 3


async def _work[T](call: Callable[[], T]) -> T:
    """在工作线程执行同步设备操作；即使调用方取消也等待线程归还，防止设备竞争。"""
    task = asyncio.create_task(asyncio.to_thread(call), name="voice-device-operation")
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        await task
        raise


class SoundDeviceCapture:
    """打开本机声卡原生输入流，并将音频重采样为固定 512 样本（16 kHz mono S16）VAD 帧。"""

    def __init__(self, queue_size: int = 64) -> None:
        self.queue_size = queue_size
        self._released = True

    def resources_released(self) -> bool:
        """返回底层输入流是否已通过实际 close 释放。"""
        return self._released

    async def devices(self) -> tuple[InputDevice, ...]:
        """枚举本机可用的音频输入设备列表。"""
        sd: Any = import_module("sounddevice")

        def query() -> tuple[InputDevice, ...]:
            result: list[InputDevice] = []
            for index, item in enumerate(sd.query_devices()):
                channels, name = item.get("max_input_channels"), item.get("name")
                if not isinstance(channels, int) or not isinstance(name, str):
                    raise VoiceInputError("PortAudio 返回了无效设备信息。")
                if channels > 0:
                    result.append(InputDevice(index, name))
            return tuple(result)

        try:
            return await _work(query)
        except sd.PortAudioError as error:
            raise VoiceInputError(f"输入设备枚举失败，请检查本机音频设备：{error}") from error

    async def frames(self, device: int | None) -> AsyncGenerator[bytes | CaptureGap]:
        """打开指定输入设备流并持续产出 32ms PCM 帧；遇到孤立溢出时产出 CaptureGap。"""
        sd: Any = import_module("sounddevice")
        av_lib = cast("av_module", import_module("av"))
        chunks: queue.Queue[tuple[bytes, int, float, bool]] = queue.Queue(maxsize=self.queue_size)
        failure: queue.Queue[str] = queue.Queue(maxsize=1)
        acquired: list[Any] = []
        overflows: deque[float] = deque()
        last_delivery = time.monotonic()

        def callback(raw: Any, frames: int, timing: object, status: Any) -> None:
            del timing
            try:
                chunks.put_nowait(
                    (bytes(raw), frames, time.monotonic(), bool(status.input_overflow))
                )
            except queue.Full:
                if failure.empty():
                    failure.put_nowait("麦克风缓存已满，收音已暂停，当前发言存在缺样。")
                raise sd.CallbackAbort from None

        def open_stream() -> tuple[Any, int]:
            info: Any = sd.query_devices(device, "input")
            raw_rate: object = info.get("default_samplerate")
            if not isinstance(raw_rate, (float, int)) or not 8000 <= raw_rate <= 192000:
                raise VoiceInputError("输入设备的原生采样率无效。")
            rate = round(raw_rate)
            stream: Any = sd.RawInputStream(
                samplerate=rate,
                channels=1,
                dtype="int16",
                # 由 PortAudio 选定回调块大小，避免固定小块在高负载下丢样
                blocksize=0,
                device=device,
                callback=callback,
            )
            acquired.append(stream)
            return stream, rate

        try:
            self._released = False
            try:
                stream, rate = await _work(open_stream)
            except sd.PortAudioError as error:
                raise VoiceInputError(
                    f"麦克风无法打开，收音未开始，请检查设备及系统权限：{error}"
                ) from error
            resampler = av_lib.AudioResampler(format="s16", layout="mono", rate=16000)
            pending = bytearray()
            try:
                await _work(stream.start)
            except sd.PortAudioError as error:
                raise VoiceInputError(f"麦克风无法开始采集，请检查设备：{error}") from error
            while True:
                if not failure.empty():
                    message = failure.get_nowait()
                    _logger.warning(
                        "%s device=%s sample_rate=%d queued_blocks=%d consumer_delay_ms=%.1f",
                        message,
                        device,
                        rate,
                        chunks.qsize(),
                        (time.monotonic() - last_delivery) * 1000,
                    )
                    raise VoiceInputError(message)
                if not stream.active:
                    raise VoiceInputError("麦克风已断开，当前未完成发言已释放。")
                try:
                    raw, count, captured_at, overflow = chunks.get_nowait()
                except queue.Empty:
                    await asyncio.sleep(0.005)
                    continue
                if count < 1 or len(raw) != count * 2:
                    raise VoiceInputError("设备采样帧不连续，当前发言已释放。")
                if overflow:
                    while overflows and captured_at - overflows[0] >= _OVERFLOW_WINDOW_SECONDS:
                        overflows.popleft()
                    overflows.append(captured_at)
                    repeated = len(overflows) > _MAX_OVERFLOW_GAPS
                    message = "麦克风输入溢出，当前发言存在缺样。"
                    _logger.warning(
                        "%s device=%s sample_rate=%d queued_blocks=%d consumer_delay_ms=%.1f "
                        "recovery=%s overflow_count=%d",
                        message,
                        device,
                        rate,
                        chunks.qsize(),
                        (time.monotonic() - last_delivery) * 1000,
                        "paused" if repeated else "gap",
                        len(overflows),
                    )
                    if repeated:
                        raise VoiceInputError("麦克风连续输入溢出，五秒内超过三次，收音已暂停。")
                    # 丢样后丢弃残留缓冲并重置重采样器，防止跨缺口拼接
                    pending.clear()
                    resampler = av_lib.AudioResampler(format="s16", layout="mono", rate=16000)
                    yield CaptureGap(message)
                frame = av_lib.AudioFrame(format="s16", layout="mono", samples=count)
                frame.sample_rate = rate
                frame.planes[0].update(raw)
                for output in resampler.resample(frame):
                    pending.extend(bytes(output.planes[0])[: output.samples * 2])
                while len(pending) >= 1024:
                    pcm = bytes(pending[:1024])
                    del pending[:1024]
                    last_delivery = time.monotonic()
                    yield pcm
        finally:

            def release() -> None:
                for active_stream in acquired:
                    try:
                        active_stream.abort()
                    finally:
                        active_stream.close()

            await _work(release)
            self._released = True
