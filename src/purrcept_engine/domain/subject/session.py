"""前台连续会话管理：冻结整轮预算、中途刺激并入、动态尾部刷新与原子检查点提交。"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, replace
from typing import Protocol

from purrcept_core import AgentDriver, Effect, ExecutionContext, InlineExecutor
from purrcept_core.models import (
    ConversationCheckpoint,
    Message,
    Model,
    ModelBackend,
    ModelEventSink,
    ModelRequest,
    ModelResponse,
    ModelSettings,
    ModelStreamCompleted,
    ModelStreamEvent,
    SystemInstruction,
    SystemReminder,
    ToolLoopLimitError,
    ToolSet,
)

from purrcept_engine.domain.context.bookmarks import (
    PinnedQuote,
    add_pinned_quote,
    decode_bookmarks,
    encode_bookmarks,
    mark_recovered,
    record_doc_anchor,
)
from purrcept_engine.domain.context.capacity import CapacityAssessment, history_fingerprint
from purrcept_engine.domain.context.checkpoints import decode_checkpoint, encode_checkpoint
from purrcept_engine.domain.context.delivery import CapacityCheck, ToolDeliveryGate
from purrcept_engine.domain.context.history import (
    DEFAULT_MEDIA_CLEANUP_THRESHOLD_BYTES,
    DEFAULT_TOOL_PRUNE_KEEP_TURNS,
    HistoryMedia,
    HistoryToolPruning,
)
from purrcept_engine.domain.context.home_note import (
    HomeSnapshot,
    decode_home_snapshot,
    encode_home_snapshot,
)
from purrcept_engine.domain.context.observations import ObservationHistory, external_input
from purrcept_engine.domain.context.presentation import DynamicReminder, DynamicState
from purrcept_engine.domain.context.recovery import MaterializeRecovery as MaterializeRecovery
from purrcept_engine.domain.context.recovery import TurnMemory
from purrcept_engine.domain.model_requests.models import RequestScope
from purrcept_engine.domain.model_requests.ports import (
    MaterialCompiler,
    RequestEvidenceSink,
    RetryPolicy,
    UsageObserver,
)
from purrcept_engine.domain.model_requests.service import (
    ModelGenerationBackend,
    RequestBudget,
    RequestBudgetExceeded,
    prepare_off_loop,
    redact_error_text,
)
from purrcept_engine.domain.subject.models import SessionRecord, SessionScope, TurnRecord
from purrcept_engine.domain.subject.ports import SessionStore
from purrcept_engine.errors import HostStateError, SessionVersionChanged
from purrcept_engine.serialization import encode
from purrcept_engine.values import JsonObject, decode_object, encode_json

type RefreshState = Callable[[RequestBudget], Awaitable[DynamicState]]
type TurnInput = Message | Callable[[], Awaitable[Message]]
type LoadHome = Callable[[], Awaitable[HomeSnapshot | None]]


class PrepareHistory(Protocol):
    """在会话空闲边界触发历史容量检查与自动摘要维护的回调。"""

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
    ) -> SessionRecord: ...


@dataclass(frozen=True, slots=True)
class TurnIntakeBatch:
    """一次在途轮次中途并入的新刺激输入身份与对应 Core USER 消息。"""

    input_ids: tuple[str, ...]
    message: Message


class TurnIntake(Protocol):
    """在 Core 每次请求前/响应后轮询并入新到达唤醒级刺激的异步入口。"""

    async def __call__(self, turn: TurnRecord) -> TurnIntakeBatch | None: ...


class TurnIntakeLedger:
    """记录本轮中途并入的输入前缀：区分已派发给模型（dispatched）与已得到回应（answered）。"""

    def __init__(self) -> None:
        self.absorbed: list[str] = []
        self.dispatched = 0
        self.answered = 0

    def unanswered(self, input_ids: Iterable[str]) -> tuple[str, ...]:
        """筛选出模型尚未成功回应的中途输入，供轮次失败时释放回收件箱。"""
        answered = set(self.absorbed[: self.answered])
        return tuple(input_id for input_id in input_ids if input_id not in answered)

    def unseen(self, input_ids: Iterable[str]) -> bool:
        """判断给定输入是否均已并入本轮但尚未随任何请求发送给模型。"""
        pending = set(self.absorbed[self.dispatched :])
        identities = tuple(input_ids)
        return bool(identities) and all(item in pending for item in identities)


class _TurnIntakeEffect(Effect[tuple[Message, ...]]):
    __slots__ = ("_poll",)

    def __init__(self, poll: Callable[[], Awaitable[tuple[Message, ...]]]) -> None:
        self._poll = poll

    async def execute(self, context: ExecutionContext[object]) -> tuple[Message, ...]:
        _ = context
        return await self._poll()


class PreparedGenerationBackend:
    """在每次模型请求前刷新动态尾部、运行工具交付闸门并执行容量预检的 Core 后端包装。"""

    def __init__(
        self,
        backend: ModelGenerationBackend,
        reminder: DynamicReminder,
        *,
        refresh: RefreshState | None,
        capacity: CapacityCheck,
        delivery: ToolDeliveryGate | None = None,
        history_digest: str | None = None,
        intake: TurnIntakeLedger | None = None,
        history_media: HistoryMedia | None = None,
        history_tools: HistoryToolPruning | None = None,
        ephemeral_reminders: tuple[SystemReminder, ...] = (),
    ) -> None:
        self.backend = backend
        self.reminder = reminder
        self.refresh = refresh
        self.capacity = capacity
        self.delivery = delivery
        self.history_digest = history_digest
        self.intake = intake
        self.history_media = history_media
        self.history_tools = history_tools
        self.ephemeral_reminders = ephemeral_reminders
        self.last_capacity: CapacityAssessment | None = None

    async def generate(
        self, request: ModelRequest, *, model: str, emit: ModelEventSink | None = None
    ) -> ModelResponse:
        self.backend.budget.check()
        if self.refresh is not None:
            self.reminder.state = await self.refresh(self.backend.budget)
        self.backend.budget.check()
        current = self.reminder.apply(request, self.ephemeral_reminders)
        current = await prepare_off_loop(lambda: self._prepare(current, model))
        self.backend.budget.check()

        seen = len(self.intake.absorbed) if self.intake is not None else 0
        if self.intake is not None:
            self.intake.dispatched = max(self.intake.dispatched, seen)
        events: list[ModelStreamEvent] = []
        response = await self.backend.generate(
            current, model=model, emit=events.append if emit is not None else None
        )
        if self.intake is not None:
            self.intake.answered = max(self.intake.answered, seen)
        if self.delivery is not None:
            self.delivery.sent(current)
        self.backend.budget.check()
        if emit is not None:
            for event in events:
                emit(event)
            if not events:
                emit(ModelStreamCompleted(response))
        return response

    def _prepare(self, current: ModelRequest, model: str) -> ModelRequest:
        if self.delivery is not None:
            current = self.delivery.prepare(
                current,
                model=model,
                capacity=self.capacity,
                history_media=self.history_media,
                history_tools=self.history_tools,
            )
        else:
            if self.history_media is not None:
                current = self.history_media.prepare(current, model=model)
            if self.history_tools is not None:
                current = self.history_tools.prepare(current, model=model, capacity=self.capacity)
        materials, _ = self.backend.compiler(current, model=model)
        envelope = decode_object(materials.encode("utf-8"))
        payload = envelope["payload"]
        if not isinstance(payload, dict):
            raise TypeError("SDK 编译材料必须包含 payload 对象。")
        self.last_capacity = self.capacity(payload)
        metadata = {**current.metadata, "engine.capacity": encode(self.last_capacity)}
        if self.history_digest is not None:
            metadata["engine.history_digest"] = self.history_digest
        return replace(current, metadata=metadata)


@dataclass(frozen=True, slots=True)
class SessionResult:
    """一次成功提交的前台轮次结果（final_text 为主脑内心思考文本，不会自动外发）。"""

    turn: TurnRecord
    session: SessionRecord
    checkpoint: ConversationCheckpoint
    final_text: str


class ContinuousSession:
    """前台连续会话执行器：串行管理检查点恢复、整轮预算、紧急抢占与原子提交。"""

    def __init__(
        self,
        store: SessionStore,
        scope: SessionScope,
        *,
        compiler: MaterialCompiler,
        can_start: Callable[[], None],
        media_cleanup_threshold_bytes: int = DEFAULT_MEDIA_CLEANUP_THRESHOLD_BYTES,
    ) -> None:
        self.compiler = compiler
        self.store = store
        self.scope: SessionScope = scope
        self.media_cleanup_threshold_bytes = media_cleanup_threshold_bytes
        self.can_start = can_start
        self._generation = 0
        self._interrupted_generation = 0
        self._settling_generation = 0
        self._active: asyncio.Task[SessionResult] | None = None
        self._budgets: set[RequestBudget] = set()
        self._backends: set[ModelGenerationBackend] = set()
        self._commits: set[asyncio.Future[SessionRecord]] = set()
        self._closing = False
        self._close_task: asyncio.Task[None] | None = None
        self._intake: TurnIntakeLedger | None = None

    @property
    def generation(self) -> int:
        return self._generation

    @property
    def busy(self) -> bool:
        return self._active is not None and not self._active.done()

    async def wait_idle(self) -> None:
        """等待当前在途轮次任务结束，不取消该轮次。"""
        active = self._active
        if active is not None:
            await asyncio.wait((active,))

    def eligible(self, generation: int) -> bool:
        """检查指定生成代次当前是否仍具备派发新行动或模型请求的资格。"""
        return (
            not self._closing
            and self.busy
            and generation == self._generation
            and generation != self._interrupted_generation
            and generation != self._settling_generation
            and any(asyncio.get_running_loop().time() < budget.deadline for budget in self._budgets)
        )

    def absorbed_unseen(self, generation: int, input_ids: tuple[str, ...]) -> bool:
        """判断给定输入是否已中途并入指定代次、但尚未随请求发送给模型。"""
        ledger = self._intake
        if ledger is None or generation != self._generation or not self.busy:
            return False
        return ledger.unseen(input_ids)

    def snapshot(self) -> JsonObject:
        """返回会话当前繁忙状态与在途预算摘要。"""
        now = asyncio.get_running_loop().time()
        return {
            "scope": self.scope,
            "generation": self.generation,
            "busy": self.busy,
            "closing": self._closing,
            "budgets": [
                {
                    "max_requests": budget.max_requests,
                    "used_requests": budget.used,
                    "remaining_seconds": max(0.0, budget.deadline - now),
                }
                for budget in self._budgets
            ],
        }

    async def run(
        self,
        message: TurnInput,
        *,
        turn_id: str,
        input_ids: tuple[str, ...],
        backend: ModelBackend,
        evidence: RequestEvidenceSink,
        model: str,
        instructions: tuple[SystemInstruction, ...],
        tools: ToolSet,
        output_tokens: int,
        max_requests: int,
        turn_seconds: float,
        retry: RetryPolicy,
        diagnostic_bytes: int,
        refresh: RefreshState,
        capacity: CapacityCheck,
        delivery: ToolDeliveryGate | None = None,
        accepted_failures: tuple[str, ...] = (),
        prepare_history: PrepareHistory | None = None,
        observe_usage: UsageObserver | None = None,
        intake: TurnIntake | None = None,
        load_home: LoadHome | None = None,
        materialize_recovery: MaterializeRecovery | None = None,
        ephemeral_reminders: tuple[SystemReminder, ...] = (),
        pinned_quotes: list[PinnedQuote] | None = None,
    ) -> SessionResult:
        """推进一轮连续对话：恢复检查点、运行 Core 工具循环并原子落盘新检查点。"""
        if self._closing or self.busy:
            raise HostStateError("会话正在处理或收尾。")
        self.can_start()
        self._generation += 1
        generation = self._generation
        budget = RequestBudget(
            max_requests=max_requests, deadline=asyncio.get_running_loop().time() + turn_seconds
        )
        self._budgets.add(budget)
        self._active = asyncio.create_task(
            self._run(
                message,
                turn_id=turn_id,
                input_ids=input_ids,
                backend=backend,
                evidence=evidence,
                model=model,
                instructions=instructions,
                tools=tools,
                output_tokens=output_tokens,
                budget=budget,
                generation=generation,
                retry=retry,
                diagnostic_bytes=diagnostic_bytes,
                refresh=refresh,
                capacity=capacity,
                delivery=delivery,
                accepted_failures=accepted_failures,
                prepare_history=prepare_history,
                observe_usage=observe_usage,
                intake=intake,
                load_home=load_home,
                materialize_recovery=materialize_recovery,
                ephemeral_reminders=ephemeral_reminders,
                pinned_quotes=pinned_quotes,
            ),
            name=f"subject-{self.scope}-{generation}",
        )
        return await asyncio.shield(self._active)

    async def _run(
        self,
        message: TurnInput,
        *,
        turn_id: str,
        input_ids: tuple[str, ...],
        backend: ModelBackend,
        evidence: RequestEvidenceSink,
        model: str,
        instructions: tuple[SystemInstruction, ...],
        tools: ToolSet,
        output_tokens: int,
        budget: RequestBudget,
        generation: int,
        retry: RetryPolicy,
        diagnostic_bytes: int,
        refresh: RefreshState,
        capacity: CapacityCheck,
        delivery: ToolDeliveryGate | None,
        accepted_failures: tuple[str, ...],
        prepare_history: PrepareHistory | None,
        observe_usage: UsageObserver | None,
        intake: TurnIntake | None,
        load_home: LoadHome | None,
        materialize_recovery: MaterializeRecovery | None,
        ephemeral_reminders: tuple[SystemReminder, ...],
        pinned_quotes: list[PinnedQuote] | None,
    ) -> SessionResult:
        wrapped: ModelGenerationBackend | None = None
        turn: TurnRecord | None = None
        turn_timeout: asyncio.Timeout | None = None
        ledger: TurnIntakeLedger | None = None
        try:
            previous = await self.store.get_session(self.scope)
            budget.check()
            prepared_message = message if isinstance(message, Message) else await message()
            prepared_message = external_input(prepared_message)
            budget.check()
            settings = ModelSettings(max_output_tokens=output_tokens)
            while True:
                budget.check()
                preview_version = previous.version
                dynamic = await refresh(budget)
                # 预览和本轮实际派发共享同一份磁盘快照，版本竞争重试时整体刷新。
                memory = TurnMemory(
                    await load_home() if load_home is not None else None,
                    ephemeral_reminders,
                    materialize_recovery,
                )
                dynamic = replace(dynamic, memory=memory)
                if prepare_history is not None:
                    previous = await prepare_history(
                        previous,
                        prepared_message,
                        instructions=instructions,
                        tools=tools,
                        settings=settings,
                        dynamic=dynamic,
                        budget=budget,
                    )
                budget.check()
                try:
                    turn = await self.store.begin_turn(
                        turn_id, self.scope, previous.version, generation, input_ids
                    )
                except SessionVersionChanged:
                    budget.check()
                    previous = await self.store.get_session(self.scope)
                    continue
                break

            wrapped = ModelGenerationBackend(
                backend,
                evidence,
                scope=RequestScope(self.scope, turn_id, input_ids),
                budget=budget,
                policy=retry,
                diagnostic_bytes=diagnostic_bytes,
                observe_usage=observe_usage,
                can_start=self.can_start,
                compiler=self.compiler,
            )
            self._backends.add(wrapped)
            reminder = DynamicReminder(dynamic)
            if intake is not None:
                ledger = TurnIntakeLedger()
                self._intake = ledger

            restored = None
            previous_checkpoint = previous.checkpoint_json
            if previous_checkpoint is not None:
                restored = await prepare_off_loop(lambda: decode_checkpoint(previous_checkpoint))
                budget.check()

            bookmarks = decode_bookmarks(previous.bookmarks_json)
            layout = await memory.layout(
                instructions,
                restored,
                decode_home_snapshot(previous.home_snapshot_json),
                bookmarks,
                dynamic.host_payload,
            )
            recovery_applied = (
                bookmarks.pending_recovery_version is not None
                and restored is not None
                and memory.recover is not None
            )

            history_media = HistoryMedia(
                restored.history.turn_boundaries[-1]
                if restored is not None and restored.history.turn_boundaries
                else 0,
                compiler=self.compiler,
                threshold_bytes=self.media_cleanup_threshold_bytes,
            )
            prunable_boundary = (
                restored.history.turn_boundaries[
                    len(restored.history.turn_boundaries) - DEFAULT_TOOL_PRUNE_KEEP_TURNS - 1
                ]
                if restored is not None
                and len(restored.history.turn_boundaries) > DEFAULT_TOOL_PRUNE_KEEP_TURNS
                else 0
            )
            history_tools = HistoryToolPruning(
                prunable_boundary,
                compiler=self.compiler,
                # 安装摘要后先派发新布局，避免首轮又改写刚计量过的历史。
                allow_proactive=(
                    not bookmarks.microcompact_used and previous.version == preview_version
                ),
            )
            observations = None
            if dynamic.host_payload is not None:
                notes_instance = dynamic.notes_index_instance if layout.home is None else None
                observations = await prepare_off_loop(
                    lambda: ObservationHistory(restored, notes_instance)
                )
                observations.observe_input(prepared_message)
            prepared = PreparedGenerationBackend(
                wrapped,
                reminder,
                refresh=refresh if observations is None else None,
                capacity=capacity,
                delivery=delivery,
                history_digest=history_fingerprint(previous.checkpoint_json),
                intake=ledger,
                history_media=history_media,
                history_tools=history_tools,
                ephemeral_reminders=layout.reminders,
            )
            conversation = Model(prepared, model).conversation(
                instructions=layout.instructions,
                tools=tools,
                settings=settings,
                reminder_sources=(reminder,),
                max_model_rounds=budget.max_requests,
                continuation_policy="client_managed",
                request_budget=None,
            )
            if restored is not None:
                conversation.restore(restored)

            input_poll: _TurnIntakeEffect | None = None
            if intake is not None or observations is not None:
                started = turn
                intake_ledger = ledger
                generation_backend = wrapped
                before_request = True

                async def poll() -> tuple[Message, ...]:
                    """Core 在生成前和回复后各 poll 一次；只有前者可追加宿主观察。"""
                    nonlocal before_request
                    request_poll = before_request
                    before_request = not before_request
                    if budget.used >= budget.max_requests:
                        return ()
                    try:
                        budget.check()
                    except RequestBudgetExceeded:
                        return ()
                    incoming: list[Message] = []
                    if intake is not None and intake_ledger is not None:
                        batch = await intake(started)
                        if batch is not None:
                            intake_ledger.absorbed.extend(batch.input_ids)
                            generation_backend.extend_inputs(batch.input_ids)
                            item = external_input(batch.message)
                            incoming.append(item)
                            if observations is not None:
                                observations.observe_input(item)
                    if request_poll and observations is not None:
                        state = await refresh(budget)
                        statuses = delivery.action_statuses if delivery is not None else ()
                        reminder.state, additions = observations.project(state, statuses)
                        incoming.extend(additions)
                    return tuple(incoming)

                input_poll = _TurnIntakeEffect(poll)

            turn_timeout = asyncio.timeout_at(budget.deadline)
            async with turn_timeout:
                result = await AgentDriver[None](InlineExecutor()).run(
                    conversation.ask(prepared_message, input_poll=input_poll),
                    host=None,
                )
            budget.check()
            checkpoint = conversation.snapshot()
            if delivery is not None:
                checkpoint = replace(
                    checkpoint,
                    history=replace(
                        checkpoint.history,
                        messages=delivery.project(checkpoint.history.messages),
                    ),
                )
            checkpoint = replace(
                checkpoint,
                history=replace(
                    checkpoint.history,
                    messages=history_tools.project(
                        history_media.project(checkpoint.history.messages)
                    ),
                ),
            )
            if observations is not None and observations.notes is not None:
                checkpoint = observations.notes.seal(
                    checkpoint, len(restored.history.messages) if restored else 0
                )
            next_bookmarks = mark_recovered(bookmarks) if recovery_applied else bookmarks
            # 与折叠后的检查点共用一次成功提交，失败或抢占不会消耗压缩额度。
            if history_tools.applied:
                next_bookmarks = next_bookmarks.model_copy(update={"microcompact_used": True})
            if delivery is not None:
                for anchor in delivery.doc_anchors:
                    updated = anchor.model_copy(
                        update={"last_used_turn": checkpoint.history.turn_index}
                    )
                    next_bookmarks = record_doc_anchor(next_bookmarks, updated)
            if pinned_quotes:
                for quote in pinned_quotes:
                    next_bookmarks = add_pinned_quote(next_bookmarks, quote)
            next_bookmarks_json = (
                encode_bookmarks(next_bookmarks)
                if next_bookmarks != bookmarks or previous.bookmarks_json is not None
                else None
            )
            checkpoint_json = await prepare_off_loop(lambda: encode_checkpoint(checkpoint))
            budget.check()
            # Note: 封存代次后再提交终态，防止迟到抢占取消已经进入落盘的结案。
            self._settling_generation = generation
            committed = await self._commit(
                self.store.finish_turn(
                    turn,
                    "succeeded",
                    checkpoint_json=checkpoint_json,
                    accepted_failures=accepted_failures,
                    home_snapshot_json=encode_home_snapshot(layout.home),
                    clear_home_snapshot=layout.home is None,
                    bookmarks_json=next_bookmarks_json,
                )
            )
            return SessionResult(turn, committed, checkpoint, result.response.message.text)
        except BaseException as error:
            self._settling_generation = generation
            if turn is None:
                turn = await self.store.get_turn(turn_id)
            if turn is None:
                try:
                    current = await self.store.get_session(self.scope)
                    turn = await self.store.begin_turn(
                        turn_id, self.scope, current.version, generation, input_ids
                    )
                except BaseException as commit_error:
                    raise BaseExceptionGroup(
                        "会话准备及失败身份提交失败。", [error, commit_error]
                    ) from None

            outcome = "cancelled" if isinstance(error, asyncio.CancelledError) else "failed"
            failure: JsonObject = {"error_type": type(error).__name__}
            if str(error).strip():
                failure["error"] = redact_error_text(str(error))
            if isinstance(error, (RequestBudgetExceeded, ToolLoopLimitError)) or (
                isinstance(error, TimeoutError)
                and turn_timeout is not None
                and turn_timeout.expired()
            ):
                failure["category"] = "budget_exhausted"
            try:
                current = await self.store.get_session(self.scope)
                if current.active_turn == turn.turn_id:
                    released: tuple[str, ...] = ()
                    if ledger is not None:
                        actual = await self.store.get_turn(turn.turn_id)
                        if actual is not None:
                            initial = set(turn.input_ids)
                            released = ledger.unanswered(
                                item for item in actual.input_ids if item not in initial
                            )
                    await self._commit(
                        self.store.finish_turn(
                            turn,
                            outcome,
                            error_json=encode_json(failure).decode("utf-8"),
                            released_inputs=released,
                        )
                    )
            except BaseException as commit_error:
                raise BaseExceptionGroup(
                    "会话处理及失败经历提交失败。", [error, commit_error]
                ) from None
            raise
        finally:
            self._settling_generation = generation
            if self._intake is ledger:
                self._intake = None
            budget.revoke()
            self._budgets.discard(budget)
            if wrapped is not None:
                await wrapped.close()
                self._backends.discard(wrapped)

    async def _commit(self, operation: Awaitable[SessionRecord]) -> SessionRecord:
        task = asyncio.ensure_future(operation)
        self._commits.add(task)
        task.add_done_callback(self._commit_done)
        return await asyncio.shield(task)

    def _commit_done(self, task: asyncio.Future[SessionRecord]) -> None:
        self._commits.discard(task)
        if not task.cancelled():
            task.exception()

    def interrupt(self, generation: int) -> bool:
        """仅抢占仍匹配的在途生成代次，已进入落盘结案的代次返回 False。"""
        if (
            generation != self._generation
            or generation == self._interrupted_generation
            or generation == self._settling_generation
            or not self.busy
        ):
            return False
        self._interrupted_generation = generation
        for budget in self._budgets:
            budget.revoke()
        assert self._active is not None
        self._active.cancel()
        return True

    async def close(self) -> None:
        """停止新轮次并等待当前在途轮次、提交任务与模型后端包装退出。"""
        if self._close_task is None:
            self._close_task = asyncio.create_task(self._close())
        await asyncio.shield(self._close_task)

    async def _close(self) -> None:
        self._closing = True
        self.interrupt(self._generation)
        if self._active is not None:
            await asyncio.gather(self._active, return_exceptions=True)
        if self._commits:
            await asyncio.gather(*tuple(self._commits))
        for backend in tuple(self._backends):
            await backend.close()
