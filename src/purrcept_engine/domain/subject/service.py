"""主体运行服务：统一编排刺激协调者、专用注意评估、前台主脑会话与可靠反馈桥接。"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import cast
from uuid import uuid4

from purrcept_core.models import SystemInstruction, SystemReminder

from purrcept_engine.domain.context.history import DEFAULT_MEDIA_CLEANUP_THRESHOLD_BYTES
from purrcept_engine.domain.evidence.ports import EvidenceStore
from purrcept_engine.domain.execution.catalog import Catalog
from purrcept_engine.domain.health import ComponentHealth
from purrcept_engine.domain.inputs.models import InputRecord
from purrcept_engine.domain.model_requests.service import ModelDecisionBackend
from purrcept_engine.domain.subject.attention import AttentionModel, NativeMedia
from purrcept_engine.domain.subject.attention_service import AttentionService
from purrcept_engine.domain.subject.coordinator import StimulusCoordinator
from purrcept_engine.domain.subject.expression import ExpressionSink
from purrcept_engine.domain.subject.feedback_service import FeedbackPort, FeedbackService
from purrcept_engine.domain.subject.foreground_service import ForegroundService
from purrcept_engine.domain.subject.models import InputProcessing
from purrcept_engine.domain.subject.ports import ActionCallback, CoordinatorStore
from purrcept_engine.domain.subject.proactive import ProactiveThinking
from purrcept_engine.domain.subject.session import (
    ContinuousSession,
    LoadHome,
    MaterializeRecovery,
    PrepareHistory,
    RefreshState,
)
from purrcept_engine.domain.subject.settings import CoordinatorSettings, SubjectModel
from purrcept_engine.errors import HostStateError, StorageError
from purrcept_engine.values import JsonObject


class SubjectService:
    """单一主体工作编排所有者，负责启动与收回刺激协调、前台会话与反馈桥接。"""

    def __init__(
        self,
        store: CoordinatorStore,
        evidence_store: EvidenceStore,
        catalog: Catalog,
        *,
        subject: SubjectModel,
        attention: AttentionModel | None,
        settings: CoordinatorSettings,
        instructions: tuple[SystemInstruction, ...],
        execute: ActionCallback,
        media: NativeMedia,
        refresh: RefreshState,
        attention_context: Callable[[], Awaitable[JsonObject]],
        can_start: Callable[[], None],
        feedback: FeedbackPort | None = None,
        wakeup_committed: Callable[[], None] = lambda: None,
        prepare_history: PrepareHistory | None = None,
        compact_sleep_history: Callable[[], Awaitable[None]] | None = None,
        expression_sink: ExpressionSink | None = None,
        media_cleanup_threshold_bytes: int = DEFAULT_MEDIA_CLEANUP_THRESHOLD_BYTES,
        evidence_page_chars: int = 8000,
        load_home: LoadHome | None = None,
        materialize_recovery: MaterializeRecovery | None = None,
        build_recall: Callable[
            [tuple[InputRecord, ...], frozenset[str], str, str], Awaitable[SystemReminder | None]
        ]
        | None = None,
        enable_pin_quote: bool = False,
    ) -> None:
        self.store = store
        self.evidence_store = evidence_store
        self.catalog = catalog
        self.subject = subject
        self.attention = attention
        self.settings = settings
        self.instructions = instructions
        self.execute = execute
        self.media = media
        self.refresh = refresh
        self.attention_context = attention_context
        self.wakeup_committed = wakeup_committed
        self.can_start = can_start
        self.prepare_history = prepare_history
        self.compact_sleep_history = compact_sleep_history
        self.expression_sink = expression_sink
        self.evidence_page_chars = evidence_page_chars
        self.load_home = load_home
        self.materialize_recovery = materialize_recovery
        self.build_recall = build_recall
        self.enable_pin_quote = enable_pin_quote
        self.session = ContinuousSession(
            store,
            "foreground",
            can_start=self.check,
            compiler=subject.compiler,
            media_cleanup_threshold_bytes=media_cleanup_threshold_bytes,
        )
        self.attention_owner = uuid4().hex
        self.tasks: set[asyncio.Task[None]] = set()
        self.commits: set[asyncio.Future[object]] = set()
        self.attention_backends: set[ModelDecisionBackend] = set()
        self.started = False
        self.closing = False
        self.failure_error: BaseException | None = None
        self.health = ComponentHealth("subject")
        self.close_task: asyncio.Task[None] | None = None

        self.feedback_service = FeedbackService(self, feedback) if feedback is not None else None
        self.attention_service = AttentionService(self)
        self.foreground_service = ForegroundService(self)
        self.coordinator = StimulusCoordinator(self)
        self.proactive = ProactiveThinking(self)

    @property
    def generation(self) -> int:
        return self.session.generation

    @property
    def failure(self) -> BaseException | None:
        return self.failure_error

    @property
    def pending_resources(self) -> int:
        return (
            len(self.tasks)
            + len(self.commits)
            + int(self.session.busy)
            + sum(backend.pending_attempts for backend in self.attention_backends)
        )

    async def start(self) -> None:
        """启动刺激协调任务，并在装配了反馈端口时同步启动可靠反馈桥接任务。"""
        if self.started:
            raise HostStateError("主体工作器已经启动。")
        self.check()
        self.started = True
        coordinator_task = asyncio.create_task(self.coordinator.run(), name="stimulus-coordinator")
        self.tasks.add(coordinator_task)
        coordinator_task.add_done_callback(self.worker_done)

        if self.feedback_service is not None:
            feedback_task = self.feedback_service.start()
            self.tasks.add(feedback_task)
            feedback_task.add_done_callback(self.worker_done)

    async def input_admitted(self, input_id: str, *, observed_generation: int) -> bool:
        """接管新输入后核对可信急停抢占信号，返回是否已触发对旧代次的抢占。"""
        self.check()
        record = await self.store.get_input(input_id)
        processing = await self.store.input_processing(input_id)
        if record is None or processing is None:
            raise StorageError("可信接管通知引用不存在的输入。", code="invalid_record")
        if processing.stage not in (
            "priority",
            "foreground",
            "assessing",
            "submitted",
            "processing",
        ):
            return False
        if record.context.interrupt_generation and not record.context.speech_started:
            return self.session.interrupt(observed_generation)
        return False

    def check(self) -> None:
        """校验主体未故障、未关闭且宿主仍允许派发新工作。"""
        if self.failure_error is not None:
            raise self.failure_error
        if self.closing:
            raise HostStateError("主体已开始关闭。")
        self.can_start()

    def worker_done(self, task: asyncio.Task[None]) -> None:
        """回收已结束后台任务，若发生未捕获异常则锁存故障并停止其他工作器。"""
        self.tasks.discard(task)
        if not task.cancelled() and (error := task.exception()) is not None:
            self.failure_error = self.failure_error or error
            self.health.fail(error)
            self.session.interrupt(self.session.generation)
            for other in self.tasks:
                if not other.cancelling():
                    other.cancel()

    async def processing(self, records: tuple[InputRecord, ...]) -> tuple[InputProcessing, ...]:
        """批量查询输入当前的乐观锁处置版本。"""
        result: list[InputProcessing] = []
        for record in records:
            item = await self.store.input_processing(record.input_id)
            if item is None:
                raise StorageError("原文缺少处理身份。", code="invalid_record")
            result.append(item)
        return tuple(result)

    async def commit[Result](self, operation: Awaitable[Result]) -> Result:
        """托管存储写入任务，避免外部取消丢弃已受理事务。"""
        task = asyncio.ensure_future(operation)
        owned = cast(asyncio.Future[object], task)
        self.commits.add(owned)
        task.add_done_callback(self.commit_done)
        return await asyncio.shield(task)

    def commit_done[Result](self, task: asyncio.Future[Result]) -> None:
        self.commits.discard(cast(asyncio.Future[object], task))
        if not task.cancelled() and (error := task.exception()) is not None:
            self.failure_error = self.failure_error or error
            self.health.fail(error)

    async def close(self) -> None:
        """关闭主体：撤销新派发、取消工作器并等待会话、注意后端与存储提交归还。"""
        if self.close_task is None:
            self.closing = True
            tasks = tuple(self.tasks)
            for task in tasks:
                if not task.cancelling():
                    task.cancel()
            self.close_task = asyncio.create_task(self.finish_close(tasks), name="subject-close")
        await asyncio.shield(self.close_task)

    async def finish_close(self, tasks: tuple[asyncio.Task[None], ...]) -> None:
        errors: list[BaseException] = []
        try:
            await self.session.close()
        except BaseException as error:
            errors.append(error)
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        for backend in tuple(self.attention_backends):
            try:
                await backend.close()
            except BaseException as error:
                errors.append(error)
            else:
                self.attention_backends.discard(backend)
        while self.commits:
            await asyncio.wait(tuple(self.commits))
        if self.failure_error is not None and all(
            error is not self.failure_error for error in errors
        ):
            errors.append(self.failure_error)
        if len(errors) == 1:
            raise errors[0]
        if errors:
            raise BaseExceptionGroup("主体资源收尾失败。", errors)
