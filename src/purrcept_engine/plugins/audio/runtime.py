"""现场语音运行时：管理串行 TTS 合成/播放队列、停音控制与录音文件导出。"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import aclosing
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from purrcept_engine.errors import HostStateError
from purrcept_engine.plugin_system import (
    AudioError,
    AudioPort,
    BodyPort,
    CallContext,
    CallOutcome,
    LateResultPort,
    make_fact,
)
from purrcept_engine.plugin_system.captions import SpeechCaption
from purrcept_engine.plugins.audio.dsp import check_program, decode_pcm, process_audio, read_profile
from purrcept_engine.plugins.audio.models import (
    AudioSettings,
    PlaybackResult,
    RecordParameters,
    SpeechAudio,
    SpeechParameters,
)
from purrcept_engine.plugins.audio.player import AudioPlayer
from purrcept_engine.plugins.audio.tts import SpeechSource
from purrcept_engine.values import JsonObject, JsonValue

_LOG = logging.getLogger(__name__)

type _OwnedTask = asyncio.Task[None] | asyncio.Task[CallOutcome]


@dataclass(slots=True)
class _Speech:
    """保存一次已接管声音工作的任务、阶段与真实播放身份。"""

    context: CallContext
    playback_id: str
    parameters: SpeechParameters
    result: asyncio.Future[CallOutcome]
    stage: str = "queued"
    revoked: str | None = None
    synthesis_started: bool = False
    synthesized: bool = False
    started: bool = False
    byte_size: int = 0
    elapsed_seconds: float = 0.0
    late: bool = False
    body: JsonObject | None = None
    admission: asyncio.Task[None] | None = None
    expiration: asyncio.TimerHandle | None = None
    cancellation: asyncio.Task[None] | None = None
    player_stop: asyncio.Task[None] | None = None


@dataclass(slots=True)
class _Stop:
    context: CallContext
    affected: tuple[_Speech, ...]
    player_stop: asyncio.Task[None] | None
    record_late: bool
    revision: int
    pending_reported: bool = False


@dataclass(slots=True)
class _Recording:
    """导出等待者是否已离开，不拥有或取消真实合成/文件资源。"""

    late: bool = False


class AudioRuntime:
    """现场语音与录音导出运行时，实现 AudioOutputPort。"""

    def __init__(
        self,
        instance_id: str,
        settings: AudioSettings,
        source: SpeechSource,
        player: AudioPlayer,
        ledger: AudioPort,
        output_dir: Path,
        profile_path: Path | None,
        *,
        late_results: LateResultPort | None = None,
        monotonic: Callable[[], float] = time.monotonic,
        decode: bool = True,
    ) -> None:
        self.instance_id, self.settings = instance_id, settings
        self._source, self._player, self._ledger = source, player, ledger
        self._output_dir, self._profile_path, self._clock = output_dir, profile_path, monotonic
        self._late_results, self._decode = late_results, decode
        self._body: BodyPort | None = None
        self._body_bound = False
        self._queue: deque[_Speech] = deque()
        self._active: _Speech | None = None
        self._runner: asyncio.Task[None] | None = None
        self._close_task: asyncio.Task[None] | None = None
        self._resources_released = False
        self._stopping, self._ready = False, False
        self._last: JsonObject | None = None
        self._last_control: JsonObject | None = None
        self._failure: BaseException | None = None
        self._revision = 0
        self._records: set[asyncio.Task[CallOutcome]] = set()
        self._cleanup: set[asyncio.Task[None]] = set()
        self._controls: set[asyncio.Task[CallOutcome]] = set()
        self._admissions: set[asyncio.Task[None]] = set()

    @property
    def resources_released(self) -> bool:
        """返回播放器、合成客户端与全部后台任务是否均已释放。"""
        return self._resources_released

    def bind_body(self, body: BodyPort | None) -> None:
        """启动前一次性绑定可选 Live2D 身体端口（传 None 表示无身体）。"""
        if self._body_bound or self._ready:
            raise RuntimeError("音频身体端口必须在启动前且只绑定一次。")
        self._body, self._body_bound = body, True

    async def start(self) -> None:
        """确认身体端口接线完成后进入就绪状态，允许接管发言。"""
        if not self._body_bound:
            raise RuntimeError("音频启动前尚未完成身体端口接线。")
        if self._stopping:
            raise HostStateError("音频已经停止新工作。")
        self._ready = True

    async def _fact(self, identity: str, stage: str, payload: JsonObject) -> None:
        await self._ledger.append(
            make_fact(self.instance_id, identity, stage, time.time(), payload)
        )

    def _payload(self, speech: _Speech, playback: PlaybackResult) -> JsonObject:
        result: JsonObject = {
            "playback_id": speech.playback_id,
            "accepted": True,
            "synthesis_started": speech.synthesis_started,
            "synthesized": speech.synthesized,
            "byte_size": speech.byte_size,
            **playback.json(),
        }
        if speech.revoked is not None:
            result["stop_reason"] = speech.revoked
        if speech.body is not None:
            result["body"] = speech.body
        return result

    async def speak(self, parameters: SpeechParameters, context: CallContext) -> CallOutcome:
        """将发言加入串行播报队列并等待最终播放回执（队列满时立即拒绝）。

        Note: 能力声明采用 parallel 以由本队列统一排序与响应 interrupt。
        """
        if not self._ready or self._stopping:
            raise HostStateError("音频不再接管新说话。")
        if self._failure is not None:
            raise self._failure
        if context.deadline <= self._clock():
            return CallOutcome(
                "confirmed",
                {
                    "accepted": False,
                    "status": "not_started",
                    "started": False,
                    "completed": False,
                    "reason": "调用期限已到。",
                },
            )
        if self._active is not None and len(self._queue) >= self.settings.max_pending:
            return CallOutcome(
                "failed",
                {"accepted": False, "status": "not_started", "started": False, "completed": False},
                "AudioQueueFull",
                "现场语音候播队列已满。",
            )
        speech = _Speech(
            context, uuid4().hex, parameters, asyncio.get_running_loop().create_future()
        )
        # 接管没有 await；明确停止与新 speak 的先后不由后台合成完成时间猜测。
        if self._active is None:
            self._active = speech
        else:
            self._queue.append(speech)
        speech.admission = asyncio.create_task(
            self._accepted(speech), name="audio-admit:" + context.call_id
        )
        self._admissions.add(speech.admission)
        speech.admission.add_done_callback(self._admission_done)
        speech.expiration = asyncio.get_running_loop().call_later(
            max(0.0, context.deadline - self._clock()), self._expire, speech
        )
        if self._runner is None or self._runner.done():
            self._runner = asyncio.create_task(self._run(), name="audio:" + self.instance_id)
            self._runner.add_done_callback(self._runner_done)
        try:
            return await asyncio.shield(speech.result)
        except asyncio.CancelledError:
            # 等待者撤销不代表世界动作撤销；同身份最终事实仍由 runner 保存。
            speech.late = True
            raise

    def _admission_done(self, task: asyncio.Task[None]) -> None:
        """接管短事务异常由队列和close继续报告，不留无人观察的Future。"""
        if not task.cancelled() and (error := task.exception()) is not None:
            self._failure = error
        else:
            self._admissions.discard(task)

    def _expire(self, speech: _Speech) -> None:
        """期限撤资格并立即释放候播位置，不等前一项同步合成返回。"""
        if speech.result.done():
            return
        if speech.revoked is None:
            speech.revoked = "DeadlineExpired"
        if speech is self._active:
            self._stop_player(speech)
            return
        else:
            if speech in self._queue:
                self._queue.remove(speech)
            operation = self._cancel_queued(speech)
        task = asyncio.create_task(operation, name="audio-expire:" + speech.context.call_id)
        self._cleanup.add(task)
        task.add_done_callback(self._cleanup_done)

    def _stop_player(self, speech: _Speech) -> asyncio.Task[None]:
        """同播放只持有一份定向停音任务，旧控制不能停掉后来新声音。"""
        if speech.player_stop is None:
            speech.player_stop = asyncio.create_task(
                self._player.interrupt(speech.playback_id),
                name="audio-player-stop:" + speech.playback_id,
            )
            self._cleanup.add(speech.player_stop)
            speech.player_stop.add_done_callback(self._cleanup_done)
        return speech.player_stop

    def _cleanup_done(self, task: asyncio.Task[None]) -> None:
        """收尾失败保留原型到close，成功任务及时收回。"""
        if not task.cancelled() and (error := task.exception()) is not None:
            self._failure = error
            _LOG.error(
                "音频期限收尾失败。",
                exc_info=(type(error), error, error.__traceback__),
                extra={"plugin_id": self.instance_id},
            )
        else:
            self._cleanup.discard(task)

    def _runner_done(self, task: asyncio.Task[None]) -> None:
        """后台程序/权威失败保留并记录一次，close 仍等待并报告原异常。"""
        if not task.cancelled() and (error := task.exception()) is not None:
            self._failure = error
            _LOG.error(
                "现场音频任务失败。",
                exc_info=(type(error), error, error.__traceback__),
                extra={"plugin_id": self.instance_id},
            )

    async def _run(self) -> None:
        """串行前进，不预先并行合成候播；错误取消资格而不吞掉故障。"""
        try:
            while (speech := self._active) is not None:
                outcome = await self._execute(speech)
                await self._finish(speech, outcome)
                self._active = self._queue.popleft() if self._queue else None
        except BaseException as error:
            # 资源所有者终止整个序列，等待者收到原错误；这不是错误转成功。
            for speech in (() if self._active is None else (self._active,)) + tuple(self._queue):
                speech.revoked = "AudioOwnerFailed"
                if not speech.result.done():
                    speech.result.set_exception(error)
                    speech.result.exception()
            self._queue.clear()
            raise

    async def _accepted(self, speech: _Speech) -> None:
        """正式接管在入队时立即保存，排队身份不等TTS开始才出现。"""
        await self._fact(
            speech.playback_id,
            "accepted",
            {
                "action_id": speech.context.action_id,
                "call_id": speech.context.call_id,
                "input_id": speech.context.input_id,
                "deadline": speech.context.deadline,
                "accepted": True,
            },
        )

    def _eligible(self, speech: _Speech) -> bool:
        if speech.revoked is None and speech.context.deadline <= self._clock():
            speech.revoked = "DeadlineExpired"
        return speech.revoked is None and not self._stopping

    async def _execute(self, speech: _Speech) -> CallOutcome:
        """接受/依赖/合成/播放阶段保持可见，资格在每个外部交接前复核。"""
        if speech.admission is None:
            raise RuntimeError("现场语音尚未登记接管事务。")
        await asyncio.shield(speech.admission)
        if not self._eligible(speech):
            return CallOutcome(
                "confirmed", self._payload(speech, PlaybackResult("not_started", False))
            )
        try:
            self._player.check_available()
            if self._decode:
                check_program(self.settings.processing_executable)
            profile = await asyncio.to_thread(read_profile, self._profile_path)
            profile.filters(self.settings.sample_rate)
            if not self._eligible(speech):
                return CallOutcome(
                    "confirmed", self._payload(speech, PlaybackResult("not_started", False))
                )

            speech.stage, speech.synthesis_started = "synthesizing", True
            await self._fact(speech.playback_id, "synthesis_started", {"synthesis_started": True})
            if not self._eligible(speech):
                return CallOutcome(
                    "confirmed", self._payload(speech, PlaybackResult("not_started", False))
                )
            if self.settings.playback_backend == "streaming":
                encoded = self._stream(speech)
            else:
                audio = await self._source.synthesize(speech.parameters, speech.context.call_id)
                speech.synthesized, speech.byte_size = True, len(audio.data)
                await self._fact(
                    speech.playback_id,
                    "synthesized",
                    {"synthesized": True, "byte_size": speech.byte_size},
                )
                if not self._eligible(speech):
                    return CallOutcome(
                        "confirmed", self._payload(speech, PlaybackResult("not_started", False))
                    )
                encoded = self._chunks(audio)

            async with aclosing(encoded):
                pcm = (
                    decode_pcm(
                        encoded,
                        executable=self.settings.processing_executable,
                        sample_rate=self.settings.sample_rate,
                        profile=profile,
                    )
                    if self._decode
                    else encoded
                )
                async with aclosing(pcm):
                    async with aclosing(self._body_pcm(pcm, speech)) as tracked:
                        result = await self._player.play(
                            tracked,
                            playback_id=speech.playback_id,
                            deadline=min(
                                speech.context.deadline,
                                self._clock() + self.settings.playback_timeout_seconds,
                            ),
                            started=lambda: self._started(speech),
                            progress=lambda elapsed, energy: self._progress(
                                speech, elapsed, energy
                            ),
                        )
            return CallOutcome(
                "failed" if result.status == "failed" else "confirmed",
                self._payload(speech, result),
                "AudioPlaybackFailed" if result.status == "failed" else None,
                result.error if result.status == "failed" else None,
            )
        except AudioError as error:
            result = PlaybackResult("failed", speech.started, speech.elapsed_seconds, str(error))
            return CallOutcome(
                "failed", self._payload(speech, result), type(error).__name__, str(error)
            )
        finally:
            if self._body is not None and speech.started:
                speech.body = self._body.playback_finished(speech.playback_id)

    async def _chunks(self, audio: SpeechAudio) -> AsyncGenerator[bytes, None]:
        yield audio.data

    async def _body_pcm(
        self, pcm: AsyncGenerator[bytes, None], speech: _Speech
    ) -> AsyncGenerator[bytes, None]:
        """调音后20ms块借给身体分析；视觉接管不等于实际播放开始。

        BodyPort只登记有界采样，禁止同步DLL或网络等待；原字节顺序及
        音频背压仍由播放器拥有。身体分析失败/落后不能阻断声音。
        """
        pending = bytearray()
        offset, size = 0, self.settings.sample_rate // 50 * 2
        async for chunk in pcm:
            if self._body is not None and self._eligible(speech):
                pending.extend(chunk)
                while len(pending) >= size:
                    frame = bytes(pending[:size])
                    del pending[:size]
                    self._body.playback_pcm(
                        speech.playback_id, self.settings.sample_rate, offset, frame
                    )
                    offset += size // 2
            yield chunk

    async def _stream(self, speech: _Speech) -> AsyncGenerator[bytes, None]:
        """stream 只有自然 completed 才记录合成完成，撤资格不刷新旧尾帧。"""
        async with aclosing(
            self._source.stream(speech.parameters, speech.context.call_id)
        ) as source:
            async for chunk in source:
                speech.byte_size += len(chunk)
                if not self._eligible(speech):
                    return
                yield chunk
        speech.synthesized = True
        await self._fact(
            speech.playback_id,
            "synthesized",
            {"synthesized": True, "byte_size": speech.byte_size},
        )

    async def _started(self, speech: _Speech) -> None:
        """只由实际媒体时钟触发，先存真实事实再交身体最新姿态。"""
        speech.started, speech.stage = True, "playing"
        await self._fact(
            speech.playback_id,
            "playback_started",
            {"started": True, "progress_basis": "player_media_clock"},
        )
        if self._body is not None and self._eligible(speech):
            speech.body = self._body.playback_started(
                speech.playback_id, speech.parameters.body, speech.context.deadline
            )

    def _progress(self, speech: _Speech, elapsed: float, energy: float) -> None:
        speech.elapsed_seconds = elapsed
        if self._body is not None and self._eligible(speech):
            self._body.playback_progress(speech.playback_id, elapsed, energy)

    async def _finish(self, speech: _Speech, outcome: CallOutcome) -> None:
        """声音事实不依赖 Worker/会话成功；取消等待者追加真实迟到逐次回执。"""
        if not isinstance(outcome.value, dict):
            raise RuntimeError("现场播放必须返回结构化真实结果。")
        if speech.body is not None:
            outcome.value["body"] = speech.body
        await self._fact(speech.playback_id, "finished", outcome.value)
        if speech.expiration is not None:
            speech.expiration.cancel()
        speech.stage, self._last = "finished", outcome.value
        if not speech.result.done():
            speech.result.set_result(outcome)
        if speech.late and self._late_results is not None:
            await self._late_results.record(speech.context, outcome)

    async def _cancel_queued(self, speech: _Speech) -> None:
        """明确停音和期限竞争共用一个候播收尾，不能写两份不同终态。"""
        if speech.cancellation is None:
            speech.cancellation = asyncio.create_task(
                self._finish_cancel(speech), name="audio-cancel:" + speech.context.call_id
            )
            self._cleanup.add(speech.cancellation)
            speech.cancellation.add_done_callback(self._cleanup_done)
        await asyncio.shield(speech.cancellation)

    async def _finish_cancel(self, speech: _Speech) -> None:
        """候播只取得accepted/finished事实，永不进入合成阶段。"""
        if speech.admission is None:
            raise RuntimeError("候播取消缺少接管事务。")
        try:
            await asyncio.shield(speech.admission)
            await self._finish(
                speech,
                CallOutcome(
                    "confirmed", self._payload(speech, PlaybackResult("not_started", False))
                ),
            )
        except BaseException as error:
            # 权威失败也必须唤醒候播等待者，不能让被移出队列的Future永远悬空。
            if not speech.result.done():
                speech.result.set_exception(error)
                speech.result.exception()
            raise

    async def interrupt(self, context: CallContext, *, record_late: bool = False) -> CallOutcome:
        """撤销当前及队列中的待播发言并中止播放器，超时未收尾时返回 unknown。"""
        if self._close_task is not None:
            raise HostStateError("音频正在释放资源，不再接管新的输出控制。")
        if len(self._controls) >= 16:
            return CallOutcome(
                "failed",
                {"accepted": False, "confirmed": False, "status": "control_full"},
                "AudioControlFull",
                "音频未确认控制通道已满。",
            )
        active = self._active
        affected = (() if active is None else (active,)) + tuple(self._queue)
        self._queue.clear()
        self._revision += 1
        for speech in affected:
            if speech.revoked is None:
                speech.revoked = "ExplicitInterrupt"
        # 收尾任务在首次await前归所有者登记。调用者取消不能让当前声音
        # 留在已经撤销资格、却没人真正停止播放器的中间状态。
        stop = _Stop(
            context,
            affected,
            None if active is None else self._stop_player(active),
            record_late,
            self._revision,
        )
        self._last_control = self._stop_result(stop, confirmed=False)
        task = asyncio.create_task(self._interrupt(stop), name="audio-stop:" + context.call_id)
        self._controls.add(task)
        task.add_done_callback(self._control_done)
        try:
            done, _ = await asyncio.wait(
                (task,), timeout=max(0.0, context.deadline - self._clock())
            )
            if done:
                return task.result()
            stop.pending_reported = True
            return CallOutcome("unknown", self._stop_result(stop, confirmed=False))
        except asyncio.CancelledError:
            stop.pending_reported = True
            raise

    def _control_done(self, task: asyncio.Task[CallOutcome]) -> None:
        """控制等待者可离开，真实任务和错误仍由音频所有者收回。"""
        if not task.cancelled() and (error := task.exception()) is not None:
            self._failure = error
            _LOG.error(
                "音频控制收尾失败。",
                exc_info=(type(error), error, error.__traceback__),
                extra={"plugin_id": self.instance_id},
            )
        else:
            self._controls.discard(task)

    async def _interrupt(self, stop: _Stop) -> CallOutcome:
        """已撤资格后的正式控制接管和实际收尾，不要求actions/calls已有行。"""
        await self._fact(
            stop.context.call_id,
            "control_accepted",
            {
                "accepted": True,
                "affected": [speech.playback_id for speech in stop.affected],
                "input_id": stop.context.input_id,
            },
        )
        await self._fact(
            stop.context.call_id, "control_result", self._stop_result(stop, confirmed=False)
        )
        if stop.player_stop is not None:
            await asyncio.shield(stop.player_stop)
        for speech in stop.affected:
            if speech is not self._active and not speech.result.done():
                await self._cancel_queued(speech)
        if stop.affected:
            await asyncio.gather(*(asyncio.shield(speech.result) for speech in stop.affected))
        result = self._stop_result(stop, confirmed=True)
        await self._fact(stop.context.call_id, "control_confirmed", result)
        if stop.revision == self._revision:
            self._last_control = result
        outcome = CallOutcome("confirmed", result)
        if stop.pending_reported and stop.record_late and self._late_results is not None:
            await self._late_results.record(stop.context, outcome)
        return outcome

    def _stop_result(self, stop: _Stop, *, confirmed: bool) -> JsonObject:
        """控制整体确认须实际清理完成，逐个播放仍保留部分效果。"""
        results: list[JsonValue] = []
        for speech in stop.affected:
            if speech.result.done():
                outcome = speech.result.result()
                if isinstance(outcome.value, dict):
                    results.append(outcome.value)
            else:
                results.append(
                    {
                        "playback_id": speech.playback_id,
                        "status": "stopping",
                        "started": speech.started,
                        "synthesis_started": speech.synthesis_started,
                        "synthesized": speech.synthesized,
                        "confirmed": False,
                    }
                )
        return {
            "control_id": stop.context.call_id,
            "accepted": True,
            "confirmed": confirmed,
            "status": "confirmed" if confirmed else "pending",
            "affected": results,
        }

    async def record(self, parameters: RecordParameters, context: CallContext) -> CallOutcome:
        """合成并后处理语音为本地文件（不进入现场播放队列），返回文件路径。"""
        if self._stopping:
            raise HostStateError("音频已停止新合成。")
        recording = _Recording()
        task = asyncio.create_task(
            self._record(parameters, context, recording), name="audio-record:" + context.call_id
        )
        self._records.add(task)
        task.add_done_callback(self._record_done)
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            recording.late = True
            if task.done() and not task.cancelled() and task.exception() is None:
                late = asyncio.create_task(
                    self._record_receipt(context, task.result()),
                    name="audio-record-late:" + context.call_id,
                )
                self._cleanup.add(late)
                late.add_done_callback(self._cleanup_done)
            raise

    def _record_done(self, task: asyncio.Task[CallOutcome]) -> None:
        """已清理的业务失败不阻止关闭；内部异常仍保留原型供close报告。"""
        if task.cancelled():
            return
        error = task.exception()
        if error is None or isinstance(error, AudioError):
            self._records.discard(task)

    async def _record(
        self, parameters: RecordParameters, context: CallContext, recording: _Recording
    ) -> CallOutcome:
        """导出实际结果不依赖等待者；已离开时追加同调用真实回执。"""
        try:
            outcome = await self._render_record(parameters, context)
        except AudioError as error:
            outcome = CallOutcome("failed", None, type(error).__name__, str(error))
        if recording.late:
            await self._record_receipt(context, outcome)
        return outcome

    async def _record_receipt(self, context: CallContext, outcome: CallOutcome) -> None:
        """只有真实record能力拥有CallJournal身份；VAD不会进入此分支。"""
        if self._late_results is not None:
            await self._late_results.record(context, outcome)

    async def _render_record(
        self, parameters: RecordParameters, context: CallContext
    ) -> CallOutcome:
        """先拒绝沙箱逃逸，再开始合成；真实文件写入不随等待者取消回滚。"""
        if context.deadline <= self._clock():
            raise AudioError("文件合成期限已到。")
        target: Path | None = None
        if parameters.save_as:
            relative = Path(parameters.save_as)
            target = (self._output_dir / relative).resolve()
            if (
                relative.is_absolute()
                or ".." in relative.parts
                or not target.is_relative_to(self._output_dir)
            ):
                raise AudioError("音频保存路径超出沙箱。")
        profile = await asyncio.to_thread(read_profile, self._profile_path)
        profile.filters(self.settings.sample_rate)
        if profile.enabled:
            check_program(self.settings.processing_executable)
        if context.deadline <= self._clock():
            raise AudioError("预设读取后文件合成期限已到。")
        audio = await self._source.synthesize(parameters, context.call_id)
        audio = await process_audio(
            audio,
            executable=self.settings.processing_executable,
            sample_rate=self.settings.sample_rate,
            profile=profile,
        )
        if target is None:
            # 默认同样落盘，返回短路径供下一能力直接发送；传输字节不进入
            # Worker 返回值、能力参数账本和模型可见的行动历史。
            target = self._output_dir / (uuid4().hex + "." + audio.format)
        if not target.suffix:
            target = target.with_suffix("." + audio.format)
        await asyncio.to_thread(self._write_audio, target, audio.data)
        return CallOutcome("confirmed", str(target))

    def _write_audio(self, target: Path, data: bytes) -> None:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)

    def snapshot(self) -> JsonObject:
        """返回音频队列、当前播放阶段、最近控制结果与错误状态的诊断快照。"""
        active = self._active
        return {
            "ready": self._ready and not self._stopping,
            "revision": self._revision,
            "active": None
            if active is None
            else {
                "playback_id": active.playback_id,
                "call_id": active.context.call_id,
                "stage": active.stage,
                "started": active.started,
                "synthesized": active.synthesized,
                "elapsed_seconds": active.elapsed_seconds,
                "revoked": active.revoked,
            },
            "queued": [
                {
                    "playback_id": speech.playback_id,
                    "call_id": speech.context.call_id,
                    "deadline": speech.context.deadline,
                    "stage": speech.stage,
                }
                for speech in self._queue
            ],
            "max_pending": self.settings.max_pending,
            "last": self._last,
            "control": self._last_control,
            "pending_controls": len(self._controls),
            "error": None
            if self._failure is None
            else {"error_type": type(self._failure).__name__, "message": str(self._failure)},
        }

    def caption(self) -> SpeechCaption | None:
        """返回播放器已经开始的当前台词，撤销或结束立即清除。

        Returns:
            speak 台词及真实播放身份；排队、合成、录音导出或没有播放时为 None。

        Note:
            仅读取本声音所有者；不公开主脑最终文字、思考、工具参数或候播台词。
        """
        active = self._active
        if (
            active is None
            or not self._ready
            or self._stopping
            or not active.started
            or active.stage != "playing"
            or active.revoked is not None
        ):
            return None
        return SpeechCaption(active.playback_id, active.parameters.text, active.elapsed_seconds)

    async def prepare_request(self) -> JsonObject:
        """为前台请求准备当前语音播放状态、队列与最近控制回执。"""
        state = self.snapshot()
        return {
            "ready": state["ready"],
            "active": state["active"],
            "queued": [
                {
                    "playback_id": speech.playback_id,
                    "call_id": speech.context.call_id,
                    "stage": speech.stage,
                }
                for speech in self._queue
            ],
            "last": state["last"],
            "control": state["control"],
            "pending_controls": state["pending_controls"],
            "error": state["error"],
        }

    async def stop_inputs(self) -> None:
        """宿主关闭先撤全部现场资格，再收回输出。

        Raises:
            BaseExceptionGroup: 音频停止接入失败。

        Note:
            不关闭身体或 Store。
        """
        self._stopping, self._ready = True, False
        affected = (() if self._active is None else (self._active,)) + tuple(self._queue)
        self._queue.clear()
        for speech in affected:
            if speech.revoked is None:
                speech.revoked = "HostClosing"
        failures: list[BaseException] = []
        if self._active is not None:
            try:
                await asyncio.shield(self._stop_player(self._active))
            except BaseException as error:
                failures.append(error)
        for speech in affected:
            if speech is not self._active and not speech.result.done():
                try:
                    await self._cancel_queued(speech)
                except BaseException as error:
                    failures.append(error)
        if failures:
            raise BaseExceptionGroup("音频停止接入失败。", failures)

    async def close(self) -> None:
        """重复调用等同一收尾，未结束合成/导出不能冒充 closed。"""
        if self._close_task is None:
            self._close_task = asyncio.create_task(
                self._close(), name="audio-close:" + self.instance_id
            )
        await asyncio.shield(self._close_task)

    async def _close(self) -> None:
        """先归还全部任务借用，再取得实际关闭明证，最后报告历史故障。"""
        failures: list[BaseException] = []
        try:
            await self.stop_inputs()
        except BaseException as error:
            failures.append(error)

        # 队列故障可能已经移除候播，但它们的入库和取消任务仍借用 Store。
        # 收尾任务还可产生迟到回执，所以每轮等待后复核新的真实任务。
        observed: set[_OwnedTask] = set()
        while tasks := [task for task in self._owned_tasks() if task not in observed]:
            observed.update(tasks)
            operations: list[Awaitable[object]] = list(tasks)
            results = await asyncio.gather(*operations, return_exceptions=True)
            failures.extend(result for result in results if isinstance(result, BaseException))

        closed = 0
        for operation in (self._player.close(), self._source.close()):
            try:
                await operation
            except BaseException as error:
                failures.append(error)
            else:
                closed += 1
        # 实际 close 成功是独立证据；原 runner/control 错误不推翻它，也不能
        # 用已结束任务数量替代播放器/连接的关闭确认。
        self._resources_released = closed == 2 and all(task.done() for task in self._owned_tasks())
        if failures:
            raise BaseExceptionGroup("音频资源收尾失败。", failures)

    def _owned_tasks(self) -> tuple[_OwnedTask, ...]:
        """列出仍归本资源所有者的任务，包括已脱离候播列表的事务。"""
        tasks: list[_OwnedTask] = []
        tasks.extend(self._admissions)
        tasks.extend(self._records)
        tasks.extend(self._cleanup)
        tasks.extend(self._controls)
        if self._runner is not None:
            tasks.append(self._runner)
        return tuple(tasks)
