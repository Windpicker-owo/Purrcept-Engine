"""历史媒体批量清理、会话上下文摘要计算与请求前自动历史准备。"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass, replace
from functools import partial
from typing import TYPE_CHECKING, Protocol

from purrcept_core.models import (
    AudioBlock,
    ContentBlock,
    ConversationCheckpoint,
    FinishReason,
    ImageBlock,
    ImageBytes,
    Message,
    MessageRole,
    Model,
    ModelBackend,
    ModelContextWindowError,
    ModelError,
    ModelRequest,
    ModelSettings,
    PromptTemplate,
    SystemInstruction,
    TextBlock,
    ToolResultBlock,
    ToolSet,
    ToolSpec,
)
from purrcept_core.models.effects import Generate

from purrcept_engine.domain.context.capacity import CapacityAssessment, CapacityError, UsageMeter
from purrcept_engine.domain.context.checkpoints import decode_checkpoint
from purrcept_engine.domain.context.delivery import CapacityCheck, ToolDeliveryGate
from purrcept_engine.domain.context.maintenance import (
    SUMMARY_PROMPT,
    MaintenanceStore,
    Reservation,
    SummaryError,
    SummaryProposal,
    SummarySource,
    build_summary_proposal,
    candidate_checkpoint,
    freeze_summary_source,
    shorten_summary_source,
    summary_message,
)
from purrcept_engine.domain.context.notes_index import NotesIndexHistory
from purrcept_engine.domain.context.presentation import (
    DynamicReminder,
    DynamicState,
    receipt_messages_view,
)
from purrcept_engine.domain.model_requests.models import (
    AttemptEvidence,
    AttemptStart,
    RequestEvidence,
    RequestOutcome,
    RequestScope,
)
from purrcept_engine.domain.model_requests.ports import (
    MaterialCompiler,
    RequestEvidenceSink,
    RetryPolicy,
    UsageObserver,
)
from purrcept_engine.domain.model_requests.service import (
    ModelGenerationBackend,
    RequestBudget,
    prepare_off_loop,
)
from purrcept_engine.errors import HostStateError
from purrcept_engine.serialization import encode
from purrcept_engine.values import decode_object

if TYPE_CHECKING:
    from purrcept_engine.domain.subject.models import SessionRecord, SessionScope

_logger = logging.getLogger(__name__)

DEFAULT_MEDIA_CLEANUP_THRESHOLD_BYTES = 30_000_000

EXPIRED_AUDIO_PROMPT = PromptTemplate("context.expired_audio", "历史语音输入已过期")
EXPIRED_IMAGE_PROMPT = PromptTemplate("context.expired_image", "历史图片已过期")
EXPIRED_VIDEO_PROMPT = PromptTemplate("context.expired_video", "历史视频已过期")

type SourceLayout = Callable[[ConversationCheckpoint], ModelRequest]


class HistoryContext(Protocol):
    """历史压缩触发与保护轮次的只读配置视图。"""

    @property
    def protected_turns(self) -> int: ...

    @property
    def summary_trigger(self) -> float: ...

    @property
    def media_cleanup_threshold_bytes(self) -> int: ...


class HistoryStore(Protocol):
    """请求前历史准备所需的会话读取与未决保护查询端口。"""

    async def get_session(self, scope: SessionScope) -> SessionRecord: ...

    async def protected_input_ids(self, input_ids: tuple[str, ...]) -> frozenset[str]: ...


# ---------------------------------------------------------------------------
# 历史媒体批量清理
# ---------------------------------------------------------------------------


def _expire_block(block: ContentBlock) -> ContentBlock:
    if isinstance(block, AudioBlock):
        return TextBlock(EXPIRED_AUDIO_PROMPT.render())
    if isinstance(block, ImageBlock):
        if isinstance(block.source, ImageBytes) and block.source.media_type.startswith("video/"):
            return TextBlock(EXPIRED_VIDEO_PROMPT.render())
        return TextBlock(EXPIRED_IMAGE_PROMPT.render())
    if isinstance(block, ToolResultBlock):
        content = tuple(_expire_block(item) for item in block.content)
        if any(item is not original for item, original in zip(content, block.content, strict=True)):
            return replace(block, content=content)
    return block


def _expire_message(message: Message) -> Message:
    content = tuple(_expire_block(block) for block in message.content)
    if any(item is not original for item, original in zip(content, message.content, strict=True)):
        return replace(message, content=content)
    return message


def _expire_messages(messages: tuple[Message, ...]) -> tuple[Message, ...]:
    return tuple(_expire_message(message) for message in receipt_messages_view(messages))


def expire_history_media(checkpoint: ConversationCheckpoint) -> ConversationCheckpoint:
    """将检查点中已完成轮次的历史图片、音频和回执音频编码替换为过期占位文本。"""
    history = checkpoint.history
    if not history.turn_boundaries:
        return checkpoint
    end = history.turn_boundaries[-1]
    older = history.messages[:end]
    projected = _expire_messages(older)
    if projected == older:
        return checkpoint
    return replace(
        checkpoint,
        history=replace(history, messages=(*projected, *history.messages[end:])),
    )


class HistoryMedia:
    """单轮处理内冻结的历史媒体批量清理控制器，当前轮次的新媒体始终保留。"""

    def __init__(
        self,
        completed_messages: int,
        *,
        compiler: MaterialCompiler,
        threshold_bytes: int = DEFAULT_MEDIA_CLEANUP_THRESHOLD_BYTES,
    ) -> None:
        if completed_messages < 0 or threshold_bytes <= 0:
            raise ValueError("历史媒体边界必须非负，清理阈值必须为正。")
        self.completed_messages = completed_messages
        self.compiler = compiler
        self.threshold_bytes = threshold_bytes
        self._original_prefix: tuple[Message, ...] = ()
        self._expired_prefix: tuple[Message, ...] | None = None

    def project(self, messages: tuple[Message, ...]) -> tuple[Message, ...]:
        if self._expired_prefix is None:
            return messages
        if len(messages) < self.completed_messages:
            raise RuntimeError("媒体清理边界超出实际历史。")
        older = messages[: self.completed_messages]
        if older == self._expired_prefix:
            return messages
        if older != self._original_prefix:
            raise RuntimeError("已清理的历史媒体前缀在轮次中发生变化。")
        return (*self._expired_prefix, *messages[self.completed_messages :])

    def prepare(
        self,
        request: ModelRequest,
        *,
        model: str,
        measured_request: ModelRequest | None = None,
    ) -> ModelRequest:
        if self._expired_prefix is None and self.completed_messages:
            materials, _ = self.compiler(measured_request or request, model=model)
            payload = decode_object(materials.encode("utf-8"))["payload"]
            if not isinstance(payload, dict):
                raise TypeError("SDK 编译材料必须包含 payload 对象。")
            request_bytes = len(encode(payload).encode("utf-8"))
            if request_bytes > self.threshold_bytes:
                self._original_prefix = request.messages[: self.completed_messages]
                self._expired_prefix = _expire_messages(self._original_prefix)
                _logger.info(
                    "[历史媒体清理] 请求 %d 字节超过阈值 %d，批量清理已完成历史的媒体。",
                    request_bytes,
                    self.threshold_bytes,
                )
        messages = self.project(request.messages)
        return request if messages is request.messages else replace(request, messages=messages)


# ---------------------------------------------------------------------------
# 历史摘要计算与安装（HistoryMaintenance）
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class HistoryResult:
    """一次历史摘要维护的执行结果，仅当 installed_version 非 None 时代表已安装。"""

    reservation: Reservation
    proposal: SummaryProposal | None = None
    installed_version: int | None = None


class _RequestCapture:
    def __init__(self, sink: RequestEvidenceSink) -> None:
        self.sink = sink
        self.request_id: str | None = None

    async def begin_request(self, request: RequestEvidence) -> None:
        if self.request_id is not None:
            raise RuntimeError("摘要只能提交一个逻辑请求。")
        await self.sink.begin_request(request)
        self.request_id = request.request_id

    async def begin_attempt(self, start: AttemptStart) -> None:
        await self.sink.begin_attempt(start)

    async def finish_attempt(self, result: AttemptEvidence) -> None:
        await self.sink.finish_attempt(result)

    async def finish_request(self, request_id: str, state: RequestOutcome) -> None:
        await self.sink.finish_request(request_id, state)


def summary_request(
    source: SummarySource,
    output_tokens: int,
    *,
    instructions: tuple[SystemInstruction, ...] = (),
    tools: ToolSet | tuple[ToolSpec, ...] = (),
) -> ModelRequest:
    """复用原会话静态前缀与原生可压缩历史，并在末尾追加压缩指令构造摘要请求。"""
    visible = source.checkpoint.history.messages[source.start_message : source.end_message]
    specs = tools.specs if isinstance(tools, ToolSet) else tuple(tools)
    return ModelRequest(
        (*visible, SUMMARY_PROMPT.message(MessageRole.USER)),
        instructions=instructions,
        tools=specs,
        settings=ModelSettings(max_output_tokens=output_tokens),
        metadata={"purpose": "context_maintenance", "target": source.owner_id},
    )


def _assessment(
    request: ModelRequest, model: str, capacity: CapacityCheck, compiler: MaterialCompiler
) -> CapacityAssessment:
    materials, _ = compiler(request, model=model)
    envelope = decode_object(materials.encode())
    payload = envelope.get("payload")
    if not isinstance(payload, dict):
        raise TypeError("摘要容量计量缺少SDK公开payload对象。")
    return capacity(payload)


async def prepare_summary_request(
    source: SummarySource,
    *,
    output_tokens: int,
    model: str,
    capacity: CapacityCheck,
    check_budget: Callable[[], None],
    compiler: MaterialCompiler,
    instructions: tuple[SystemInstruction, ...] = (),
    tools: ToolSet | tuple[ToolSpec, ...] = (),
    media_cleanup_threshold_bytes: int = DEFAULT_MEDIA_CLEANUP_THRESHOLD_BYTES,
) -> tuple[SummarySource, ModelRequest]:
    """按模型预算二分缩短覆盖区间，选出可装下的最长旧历史片段。"""
    while True:
        check_budget()
        request = await prepare_off_loop(
            partial(
                summary_request,
                source,
                output_tokens,
                instructions=instructions,
                tools=tools,
            )
        )
        media = HistoryMedia(
            len(request.messages) - 1,
            compiler=compiler,
            threshold_bytes=media_cleanup_threshold_bytes,
        )
        request = await prepare_off_loop(partial(media.prepare, request, model=model))
        try:
            measured = await prepare_off_loop(
                partial(_assessment, request, model, capacity, compiler)
            )
        except CapacityError as error:
            if error.code != "over_capacity" or error.assessment is None:
                raise
            measured = error.assessment
        check_budget()
        if measured.within_budget:
            return source, replace(
                request, metadata={**request.metadata, "engine.capacity": encode(measured)}
            )
        if source.turn_count == 1:
            raise SummaryError("最早一个完整历史轮次超过摘要输入预算，原文保持不变。")
        source = await prepare_off_loop(
            partial(
                shorten_summary_source, source, source.start_turn + max(1, source.turn_count // 2)
            )
        )


class HistoryMaintenance:
    """串行执行历史压缩请求、核验净缩容并原子安装到会话存储。"""

    def __init__(
        self,
        store: MaintenanceStore,
        evidence: RequestEvidenceSink,
        backend: ModelBackend,
        *,
        compiler: MaterialCompiler,
        model: str,
        summary_capacity: CapacityCheck,
        retry: RetryPolicy,
        output_tokens: int,
        diagnostic_bytes: int,
        can_start: Callable[[], None] | None = None,
        observe_usage: UsageObserver | None = None,
        media_cleanup_threshold_bytes: int = DEFAULT_MEDIA_CLEANUP_THRESHOLD_BYTES,
    ) -> None:
        if (
            isinstance(output_tokens, bool)
            or not isinstance(output_tokens, int)
            or output_tokens < 1
        ):
            raise ValueError("摘要输出上限必须是正整数。")
        self.compiler = compiler
        self.store, self.evidence, self.backend = store, evidence, backend
        self.model, self.summary_capacity, self.retry = model, summary_capacity, retry
        self.output_tokens, self.diagnostic_bytes, self.can_start = (
            output_tokens,
            diagnostic_bytes,
            can_start,
        )
        self.observe_usage = observe_usage
        self.media_cleanup_threshold_bytes = media_cleanup_threshold_bytes
        self._closed = False
        self._active = False
        self._wrappers: set[ModelGenerationBackend] = set()
        self._cleanups: set[asyncio.Task[None]] = set()
        self._cleanup_failure: Exception | None = None
        self._close_task: asyncio.Task[None] | None = None

    def _check(self) -> None:
        if self._cleanup_failure is not None:
            raise self._cleanup_failure
        if self._closed:
            raise HostStateError("历史维护已开始关闭。")
        if self.can_start is not None:
            self.can_start()

    async def run(
        self,
        source: SummarySource,
        *,
        source_layout: SourceLayout,
        source_model: str,
        source_capacity: CapacityCheck,
        deadline: float,
    ) -> HistoryResult:
        """对冻结历史区间生成摘要并安装；若远端报超窗则减半区间重试。"""
        self._check()
        if self._active:
            raise HostStateError("同一历史维护所有者已有计算在途。")
        self._active = True
        try:
            budget = RequestBudget(max_requests=source.turn_count.bit_length(), deadline=deadline)
            base = await prepare_off_loop(partial(source_layout, source.checkpoint))
            while True:
                budget.check()
                source, request = await prepare_summary_request(
                    source,
                    output_tokens=self.output_tokens,
                    model=self.model,
                    capacity=self.summary_capacity,
                    check_budget=budget.check,
                    compiler=self.compiler,
                    instructions=base.instructions,
                    tools=base.tools,
                    media_cleanup_threshold_bytes=self.media_cleanup_threshold_bytes,
                )
                try:
                    return await self._attempt(
                        source,
                        request,
                        budget=budget,
                        source_layout=source_layout,
                        source_model=source_model,
                        source_capacity=source_capacity,
                    )
                except ModelContextWindowError:
                    if source.turn_count == 1:
                        raise
                    source = await prepare_off_loop(
                        partial(
                            shorten_summary_source,
                            source,
                            source.start_turn + max(1, source.turn_count // 2),
                        )
                    )
        finally:
            self._active = False

    async def _attempt(
        self,
        source: SummarySource,
        request: ModelRequest,
        *,
        budget: RequestBudget,
        source_layout: SourceLayout,
        source_model: str,
        source_capacity: CapacityCheck,
    ) -> HistoryResult:
        reservation = await self._reserve(source)
        if reservation != "reserved":
            return HistoryResult(reservation)
        wrapper: ModelGenerationBackend | None = None
        try:
            budget.check()
            self._check()
            before = await prepare_off_loop(
                lambda: _assessment(
                    source_layout(source.checkpoint), source_model, source_capacity, self.compiler
                )
            )
            capture = _RequestCapture(self.evidence)
            reference = "summary:" + source.coverage_id
            wrapper = ModelGenerationBackend(
                self.backend,
                capture,
                scope=RequestScope(source.owner_id, reference, material_refs=(reference,)),
                budget=budget,
                policy=self.retry,
                diagnostic_bytes=self.diagnostic_bytes,
                can_start=self._check,
                observe_usage=self.observe_usage,
                compiler=self.compiler,
            )
            self._wrappers.add(wrapper)
            response = await wrapper.generate(request, model=self.model)
            budget.check()
            self._check()
            if response.tool_calls or response.finish_reason is not FinishReason.STOP:
                raise SummaryError("摘要需要完整无工具的STOP响应。")
            try:
                result = decode_object(response.text.encode())
            except ValueError as error:
                raise SummaryError("摘要响应不是完整JSON对象。") from error
            text = result.get("summary")
            if not isinstance(text, str) or not text.strip():
                raise SummaryError("摘要响应缺少非空summary正文。")
            if capture.request_id is None:
                raise RuntimeError("摘要响应缺少真实请求提交身份。")

            summary = summary_message(source, text)
            candidate = candidate_checkpoint(source, summary)
            after = await prepare_off_loop(
                lambda: _assessment(
                    source_layout(candidate), source_model, source_capacity, self.compiler
                )
            )
            proposal = build_summary_proposal(
                source, summary, summary_request_id=capture.request_id, before=before, after=after
            )
            budget.check()
            self._check()
            installed = await self.store.install_summary(proposal)
            return HistoryResult(reservation, proposal, installed)
        finally:
            try:
                if wrapper is not None:
                    await wrapper.close()
                    self._wrappers.discard(wrapper)
            finally:
                await self.store.release_summary(source)

    async def _reserve(self, source: SummarySource) -> Reservation:
        claim = asyncio.create_task(self.store.reserve_summary(source))
        try:
            return await asyncio.shield(claim)
        except asyncio.CancelledError:

            async def settle() -> None:
                if await claim == "reserved":
                    await self.store.release_summary(source)

            cleanup = asyncio.create_task(settle(), name="summary-claim-cleanup")
            self._cleanups.add(cleanup)
            cleanup.add_done_callback(self._cleanup_done)
            await asyncio.shield(cleanup)
            raise

    def _cleanup_done(self, task: asyncio.Task[None]) -> None:
        self._cleanups.discard(task)
        if not task.cancelled():
            error = task.exception()
            if isinstance(error, Exception):
                self._cleanup_failure = error

    async def close(self) -> None:
        """停止新压缩任务并收回在途模型包装与占位清理任务。"""
        self._closed = True
        if self._close_task is None:
            self._close_task = asyncio.create_task(self._drain(), name="history-maintenance-close")
        await asyncio.shield(self._close_task)

    async def _drain(self) -> None:
        if self._wrappers:
            await asyncio.gather(*(wrapper.close() for wrapper in tuple(self._wrappers)))
        while self._cleanups:
            pending = [task for task in self._cleanups if not task.done()]
            if pending:
                await asyncio.gather(*pending)
            elif self._cleanups:
                await asyncio.sleep(0)
        if self._cleanup_failure is not None:
            raise self._cleanup_failure


# ---------------------------------------------------------------------------
# 请求前自动历史准备（HistoryPreparation）
# ---------------------------------------------------------------------------


def preview_request(
    backend: ModelBackend,
    model: str,
    checkpoint: ConversationCheckpoint | None,
    message: Message,
    *,
    instructions: tuple[SystemInstruction, ...],
    tools: ToolSet,
    settings: ModelSettings,
    dynamic: DynamicState,
    max_requests: int,
) -> ModelRequest:
    """借用 Core 对话状态机预览下一条将发出的完整 ModelRequest，不触发模型调用。"""
    reminder = DynamicReminder(dynamic)
    conversation = Model(backend, model).conversation(
        instructions=instructions,
        tools=tools,
        settings=settings,
        reminder_sources=(reminder,),
        max_model_rounds=max_requests,
        continuation_policy="client_managed",
        request_budget=None,
    )
    if checkpoint is not None:
        conversation.restore(checkpoint)
    flow = conversation.ask(message)
    try:
        effect = next(flow)
        if not isinstance(effect, Generate):
            raise TypeError("Core 首个公开请求预览没有返回 Generate。")
        return effect.request
    finally:
        flow.close()


class HistoryPreparation:
    """在会话空闲边界检查上下文占用并在达到阈值或显式睡眠时触发一次摘要压缩。"""

    def __init__(
        self,
        store: HistoryStore,
        maintenance: HistoryMaintenance,
        *,
        compiler: MaterialCompiler,
        backend: ModelBackend,
        model: str,
        assess: CapacityCheck,
        context: HistoryContext,
        usage: UsageMeter | None = None,
    ) -> None:
        self.compiler = compiler
        self.store, self.maintenance = store, maintenance
        self.backend, self.model, self.assess, self.context = backend, model, assess, context
        self.last_failure: str | None = None
        self.usage = usage

    async def __call__(
        self,
        session: SessionRecord,
        message: Message,
        *,
        instructions: tuple[SystemInstruction, ...],
        tools: ToolSet,
        settings: ModelSettings,
        dynamic: DynamicState,
        budget: RequestBudget,
        force: bool = False,
    ) -> SessionRecord:
        budget.check()
        checkpoint = None
        checkpoint_json = session.checkpoint_json
        if checkpoint_json is not None:
            checkpoint = await prepare_off_loop(lambda: decode_checkpoint(checkpoint_json))

        def layout(candidate: ConversationCheckpoint | None) -> ModelRequest:
            tail, observation = (
                NotesIndexHistory(dynamic.notes_index_instance, candidate).project(dynamic)
                if session.scope == "foreground" and dynamic.notes_index_instance is not None
                else (dynamic, None)
            )
            preview = preview_request(
                self.backend,
                self.model,
                candidate,
                message,
                instructions=instructions,
                tools=tools,
                settings=settings,
                dynamic=tail,
                max_requests=budget.max_requests,
            )
            if observation is not None:
                preview = replace(preview, messages=(*preview.messages, observation))
            return ToolDeliveryGate(compiler=self.compiler).prepare(
                preview,
                model=self.model,
                capacity=self.assess,
                host_state=tail.host_payload,
                reminder_key=DynamicReminder.source_id,
                history_media=HistoryMedia(
                    candidate.history.turn_boundaries[-1]
                    if candidate is not None and candidate.history.turn_boundaries
                    else 0,
                    compiler=self.compiler,
                    threshold_bytes=self.context.media_cleanup_threshold_bytes,
                ),
            )

        def measure() -> tuple[CapacityAssessment, int | None]:
            request = layout(checkpoint)
            materials, _ = self.compiler(request, model=self.model)
            payload = decode_object(materials.encode("utf-8")).get("payload")
            if not isinstance(payload, dict):
                raise TypeError("Core 实际布局缺少 SDK payload。")
            history_unchanged = (
                checkpoint is None
                or request.messages[: len(checkpoint.history.messages)]
                == checkpoint.history.messages
            )
            observed = (
                self.usage.history_input_tokens(payload, checkpoint_json)
                if self.usage and history_unchanged
                else None
            )
            return self.assess(payload), observed

        before, observed = await prepare_off_loop(measure)
        budget.check()
        observed_due = (
            observed is not None and observed / before.input_budget >= self.context.summary_trigger
        )
        if (not force and not before.maintenance_due and not observed_due) or checkpoint is None:
            return session

        identities: list[str] = []
        sources: list[tuple[str, ...]] = []
        for item in checkpoint.history.messages:
            evidence = item.metadata.get("evidence", ())
            if not isinstance(evidence, (tuple, list)):
                raise TypeError("Engine 历史来源元数据格式无效。")
            selected: list[str] = []
            for value in evidence:
                if not isinstance(value, str):
                    raise TypeError("Engine 历史来源元数据格式无效。")
                selected.append(value)
            sources.append(tuple(selected))
            identities.extend(selected)
        protected = await self.store.protected_input_ids(tuple(identities))
        positions = tuple(
            index
            for index, source_ids in enumerate(sources)
            if any(identity in protected for identity in source_ids)
        )
        source = freeze_summary_source(
            checkpoint,
            owner_id=session.scope,
            source_version=session.version,
            protected_turns=self.context.protected_turns,
            protected_message_indices=positions,
        )
        if source is None and (observed_due or not before.within_budget):
            source = freeze_summary_source(
                checkpoint,
                owner_id=session.scope,
                source_version=session.version,
                protected_turns=0,
                protected_message_indices=positions,
            )
        if source is None:
            return session
        budget.check()
        try:
            await self.maintenance.run(
                source,
                source_layout=layout,
                source_model=self.model,
                source_capacity=self.assess,
                deadline=budget.deadline,
            )
        except (SummaryError, CapacityError, ModelError, TimeoutError) as error:
            budget.check()
            self.last_failure = f"{type(error).__name__}: {error}"
            _logger.warning(
                "历史维护失败，保留原版本继续运行：%s",
                self.last_failure,
                extra={"error_type": type(error).__name__},
                exc_info=True,
            )
        else:
            self.last_failure = None
        budget.check()
        return await self.store.get_session(session.scope)

    async def close(self) -> None:
        await self.maintenance.close()
