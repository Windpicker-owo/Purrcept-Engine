"""SQLite v19 权威存储门面：统一拥有专属连接线程、有界队列、各业务账本与在线维护入口。"""

from __future__ import annotations

import logging
import math
import sqlite3
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

import purrcept_engine.domain.execution.record_validation as record_validation
import purrcept_engine.serialization as serialization
from purrcept_engine.domain.activities.models import (
    ActivityCommand,
    ActivityFeedback,
    ActivityRecord,
)
from purrcept_engine.domain.context.capacity import UsageAnchor
from purrcept_engine.domain.context.maintenance import (
    Reservation,
    SummaryProposal,
    SummarySource,
)
from purrcept_engine.domain.execution.models import (
    ActionOutcome,
    ActionRecord,
    CallOutcome,
    CallRecord,
)
from purrcept_engine.domain.inputs.models import (
    Admission,
    InputRecord,
    InputSource,
    InputSubmission,
    MediaReference,
)
from purrcept_engine.domain.model_requests.models import (
    AttemptEvidence,
    AttemptStart,
    RequestEvidence,
    RequestOutcome,
    RequestRecord,
)
from purrcept_engine.domain.subject.models import (
    AttentionLevel,
    InputProcessing,
    InputStage,
    MinimumWakeAssessment,
    SessionRecord,
    SessionScope,
    TurnOutcome,
    TurnRecord,
)
from purrcept_engine.domain.time.models import RestState
from purrcept_engine.errors import StorageError
from purrcept_engine.infrastructure.sqlite import activities as activity_storage
from purrcept_engine.infrastructure.sqlite import execution as execution_storage
from purrcept_engine.infrastructure.sqlite import inputs as input_storage
from purrcept_engine.infrastructure.sqlite import maintenance as maintenance_storage
from purrcept_engine.infrastructure.sqlite import media as media_storage
from purrcept_engine.infrastructure.sqlite import model_requests as model_storage
from purrcept_engine.infrastructure.sqlite import projections as projection_storage
from purrcept_engine.infrastructure.sqlite import subject as subject_storage
from purrcept_engine.infrastructure.sqlite import time as time_storage
from purrcept_engine.infrastructure.sqlite.audio import AudioLedger
from purrcept_engine.infrastructure.sqlite.controls import ControlLedger
from purrcept_engine.infrastructure.sqlite.evidence import EvidenceLedger
from purrcept_engine.infrastructure.sqlite.feedback import FeedbackLedger
from purrcept_engine.infrastructure.sqlite.human_feedback import HumanFeedbackLedger
from purrcept_engine.infrastructure.sqlite.inputs import (
    PeerAdmission,
    PeerCheckpoint,
    admit_in_transaction,
    input_logical_bytes,
)
from purrcept_engine.infrastructure.sqlite.maintenance import (
    DEFAULT_RETENTION_POLICY,
    MaintenanceReport,
    StorageRetentionPolicy,
)
from purrcept_engine.infrastructure.sqlite.notebook import NotebookLedger
from purrcept_engine.infrastructure.sqlite.phone import PhoneLedger
from purrcept_engine.infrastructure.sqlite.queue import SqliteExecutor
from purrcept_engine.infrastructure.sqlite.rows import as_text, require_positive, validate_id
from purrcept_engine.infrastructure.sqlite.stickers import SqliteStickerLibrary
from purrcept_engine.infrastructure.sqlite.time import TimeLedger
from purrcept_engine.values import JsonObject

__all__ = [
    "MaintenanceReport",
    "PeerAdmission",
    "PeerCheckpoint",
    "StorageRetentionPolicy",
    "Store",
    "admit_in_transaction",
    "input_logical_bytes",
]

_logger = logging.getLogger(__name__)


class Store:
    """拥有专属 SQLite 连接线程、有界提交队列与全业务账本的统一权威存储服务。"""

    def __init__(
        self,
        path: Path,
        max_inputs: int,
        max_input_bytes: int,
        unknown_call_protection_seconds: float,
        *,
        retention_policy: StorageRetentionPolicy = DEFAULT_RETENTION_POLICY,
    ) -> None:
        self._max_inputs = max_inputs
        self._max_input_bytes = max_input_bytes
        self._unknown_call_protection_seconds = unknown_call_protection_seconds
        self._queue = SqliteExecutor(
            path, max_inputs, max_input_bytes, retention_policy=retention_policy
        )
        self._evidence = EvidenceLedger(self._submit)
        self._feedback = FeedbackLedger(self._submit, self._admit_business)
        self._time = TimeLedger(self._submit, self._admit_business)
        self._audio = AudioLedger(self._submit)
        self._controls = ControlLedger(self._submit)
        self._human_feedback = HumanFeedbackLedger(self._submit)
        self._stickers = SqliteStickerLibrary(self._submit)

    @classmethod
    async def open(
        cls,
        path: Path,
        *,
        max_inputs: int = 1024,
        max_input_bytes: int = 256 * 1024 * 1024,
        unknown_call_protection_seconds: float = 86400.0,
        retention_policy: StorageRetentionPolicy = DEFAULT_RETENTION_POLICY,
    ) -> Store:
        """打开 SQLite 权威库（必要时自动 Copy-Compact 升级旧版 v16/v17/v18 至 v19）。"""
        if not isinstance(path, Path):
            raise ValueError("path 必须是 Path。")
        require_positive(max_inputs, "max_inputs")
        require_positive(max_input_bytes, "max_input_bytes")
        if (
            isinstance(unknown_call_protection_seconds, bool)
            or not isinstance(unknown_call_protection_seconds, (int, float))
            or not math.isfinite(unknown_call_protection_seconds)
            or unknown_call_protection_seconds <= 0
        ):
            raise ValueError("unknown_call_protection_seconds 必须是有限正数。")
        store = cls(
            path,
            max_inputs,
            max_input_bytes,
            unknown_call_protection_seconds,
            retention_policy=retention_policy,
        )
        await store._queue.start()
        return store

    async def close(self) -> None:
        """停止新写入、排空队列、截断 WAL 并关闭唯一数据库连接。"""
        await self._queue.close()

    async def _submit[Result](
        self,
        operation: Callable[[sqlite3.Connection], Result],
        *,
        logical_bytes: int = 0,
        control: bool = False,
        writing: bool = False,
    ) -> Result:
        return await self._queue.submit(
            operation, logical_bytes=logical_bytes, control=control, writing=writing
        )

    def _admit_business(
        self, connection: sqlite3.Connection, submission: InputSubmission
    ) -> Admission:
        return admit_in_transaction(
            connection,
            submission,
            max_inputs=self._max_inputs,
            max_input_bytes=self._max_input_bytes,
            logical_bytes=input_logical_bytes(submission),
        )

    # -----------------------------------------------------------------------
    # 子账本访问入口
    # -----------------------------------------------------------------------

    def notebook(self, instance_id: str) -> NotebookLedger:
        """借出按插件实例隔离的 Notebook 派生索引账本。"""
        return NotebookLedger(self._submit, instance_id)

    def phone(self, instance_id: str) -> PhoneLedger:
        """借出按插件实例隔离的手机会话账本。"""
        return PhoneLedger(self._submit, instance_id)

    @property
    def stickers(self) -> SqliteStickerLibrary:
        """借出跨通道共享贴纸库。"""
        return self._stickers

    @property
    def evidence(self) -> EvidenceLedger:
        """借出共享原文证据与唤醒计划账本。"""
        return self._evidence

    @property
    def time(self) -> TimeLedger:
        """借出时钟闹铃与休息状态账本。"""
        return self._time

    @property
    def feedback(self) -> FeedbackLedger:
        """借出前台可靠反馈桥接账本。"""
        return self._feedback

    @property
    def controls(self) -> ControlLedger:
        """借出面板快捷控制去重账本。"""
        return self._controls

    @property
    def human_feedback(self) -> HumanFeedbackLedger:
        """借出 WebUI 人工审查账本。"""
        return self._human_feedback

    @property
    def audio(self) -> AudioLedger:
        """借出语音合成与播放阶段事实账本。"""
        return self._audio

    # -----------------------------------------------------------------------
    # 输入准入与收件箱调度
    # -----------------------------------------------------------------------

    async def peer_checkpoint(self) -> PeerCheckpoint:
        """读取最近一次已落库的同伴步数或普通输入重置时间戳。"""
        return await self._submit(input_storage.peer_checkpoint)

    async def admit(
        self, submission: InputSubmission, *, peer: PeerAdmission | None = None
    ) -> Admission:
        """原子接管外部刺激，原生重复事件幂等返回首次凭证。"""
        if not isinstance(submission, InputSubmission):
            raise ValueError("submission 必须是 InputSubmission。")
        logical_bytes = input_logical_bytes(submission)
        if logical_bytes > self._max_input_bytes:
            raise StorageError("单条输入超过逻辑负载额度。", code="input_capacity")
        admission = await self._submit(
            lambda connection: self._admit(connection, submission, logical_bytes, peer),
            logical_bytes=logical_bytes,
            writing=True,
        )
        if not admission.duplicate:
            _logger.debug("输入已正式接管。", extra={"input_id": admission.input_id})
        return admission

    def _admit(
        self,
        connection: sqlite3.Connection,
        submission: InputSubmission,
        logical_bytes: int,
        peer: PeerAdmission | None = None,
    ) -> Admission:
        self._queue.check_writing()
        connection.execute("BEGIN IMMEDIATE")
        try:
            admission = admit_in_transaction(
                connection,
                submission,
                max_inputs=self._max_inputs,
                max_input_bytes=self._max_input_bytes,
                logical_bytes=logical_bytes,
                peer=peer,
            )
            connection.commit()
            return admission
        except (sqlite3.Error, StorageError):
            connection.rollback()
            raise
        except UnicodeEncodeError as error:
            connection.rollback()
            raise StorageError(
                "输入来源或媒体信息不能表示为 UTF-8。", code="invalid_input"
            ) from error

    async def idle_input_state(self) -> tuple[int, bool]:
        """返回最新输入游标及是否存在尚未调度完成的输入。"""
        return await self._submit(input_storage.idle_input_state)

    async def apply_sleep_policy(self, owner_id: str) -> RestState | None:
        """读取休息状态并将普通待办仅记历史，保留高优先唤醒输入。"""
        validate_id(owner_id)

        def apply(connection: sqlite3.Connection) -> RestState | None:
            self._queue.check_writing()
            with connection:
                connection.execute("BEGIN IMMEDIATE")
                rest = input_storage.record_sleep_inputs(connection)
                if rest is None:
                    return None
                connection.execute(
                    "UPDATE minimum_wake_assessments SET state='completed', level='wake', "
                    "reason='subject.sleeping' WHERE owner_id=? AND state='pending'",
                    (owner_id,),
                )
                return rest

        return await self._submit(apply, control=True, writing=True)

    async def claim_sleep_compaction(self, expected: RestState) -> bool:
        """原子领取当前睡眠周期唯一一次历史摘要压缩机会。"""
        return await self._submit(
            lambda connection: time_storage.claim_rest_compaction(connection, expected),
            control=True,
            writing=True,
        )

    async def admit_idle_input(
        self,
        submission: InputSubmission,
        *,
        expected_sequence: int,
        foreground_overdue: bool = False,
    ) -> Admission | None:
        """原子复查静默或主脑未激活期限并写入主动思考刺激。"""
        if (
            isinstance(expected_sequence, bool)
            or not isinstance(expected_sequence, int)
            or expected_sequence < 0
        ):
            raise ValueError("接管游标必须是非负整数。")
        if not isinstance(foreground_overdue, bool):
            raise ValueError("主脑到期标记必须是布尔值。")
        if not isinstance(submission, InputSubmission) or (
            not submission.context.minimum_wake
            or submission.context.interrupt_generation
            or submission.context.speech_started
        ):
            raise ValueError("空闲刺激必须保底唤起，且不能停音或直接抢占。")
        logical_bytes = input_logical_bytes(submission)

        def admit(connection: sqlite3.Connection) -> Admission | None:
            self._queue.check_writing()
            with connection:
                connection.execute("BEGIN IMMEDIATE")
                if time_storage.get_rest(connection) is not None:
                    return None
                if foreground_overdue:
                    scheduled = connection.execute(
                        "SELECT 1 FROM input_processing "
                        "WHERE stage IN ('priority','foreground','claimed','processing') LIMIT 1"
                    ).fetchone()
                    if scheduled is not None:
                        return None
                else:
                    sequence, pending = input_storage.idle_input_state(connection)
                    if sequence != expected_sequence or pending:
                        return None
                return admit_in_transaction(
                    connection,
                    submission,
                    max_inputs=self._max_inputs,
                    max_input_bytes=self._max_input_bytes,
                    logical_bytes=logical_bytes,
                )

        return await self._submit(admit, logical_bytes=logical_bytes, writing=True)

    async def get_input(self, input_id: str) -> InputRecord | None:
        """按输入身份读取输入原文、媒体引用与待办状态。"""
        validate_id(input_id)
        return await self._submit(lambda connection: input_storage.get_input(connection, input_id))

    async def get_native_input(self, source: InputSource) -> InputRecord | None:
        """按平台原生事件五元组查询首次接管记录。"""
        if not isinstance(source, InputSource):
            raise ValueError("source 必须是 InputSource。")
        return await self._submit(
            lambda connection: input_storage.get_native_input(connection, source)
        )

    async def pending(self, *, limit: int = 8) -> tuple[InputRecord, ...]:
        """按接管顺序读取一批待处置输入。"""
        require_positive(limit, "limit")
        bounded_limit = min(limit, self._max_inputs)
        return await self._submit(
            lambda connection: input_storage.pending_inputs(connection, bounded_limit)
        )

    async def complete_input(self, input_id: str) -> None:
        """标记输入已处置并移出待办表。"""
        validate_id(input_id)

        def complete(connection: sqlite3.Connection) -> None:
            self._queue.check_writing()
            input_storage.complete_input(connection, input_id)

        await self._submit(complete, control=True, writing=True)

    async def input_processing(self, input_id: str) -> InputProcessing | None:
        """读取指定输入的当前调度阶段与乐观锁版本。"""
        validate_id(input_id)
        return await self._submit(
            lambda connection: subject_storage.processing(connection, input_id)
        )

    async def staged_inputs(self, stage: InputStage, *, limit: int = 8) -> tuple[InputRecord, ...]:
        """按接管顺序加载处于指定阶段的输入批次。"""
        require_positive(limit, "limit")

        def read(connection: sqlite3.Connection) -> tuple[InputRecord, ...]:
            records: list[InputRecord] = []
            for input_id in subject_storage.pending_ids(connection, stage, limit):
                record = input_storage.get_input(connection, input_id)
                if record is None:
                    raise StorageError("处理队列引用不存在的原文。", code="invalid_record")
                records.append(record)
            return tuple(records)

        return await self._submit(read)

    async def submit_inputs(
        self, expected: tuple[InputProcessing, ...], *, minimum_wake: bool
    ) -> bool:
        """CAS 提交缓存输入批次至收件箱。"""
        return await self._submit(
            lambda connection: subject_storage.submit_inputs(
                connection, expected, minimum_wake=minimum_wake
            ),
            control=True,
            writing=True,
        )

    async def take_foreground_inputs(
        self, *, wake_ids: set[str] | None = None
    ) -> tuple[InputRecord, ...]:
        """领取整个收件箱，可选地将领取前的唤醒来源写入调用方的空集合。"""

        def take(connection: sqlite3.Connection) -> tuple[tuple[InputRecord, ...], frozenset[str]]:
            records: list[InputRecord] = []
            with connection:
                connection.execute("BEGIN IMMEDIATE")
                input_storage.record_sleep_inputs(connection)
                ids, waking = subject_storage.take_foreground_inputs(connection)
                for input_id in ids:
                    record = input_storage.get_input(connection, input_id)
                    if record is None:
                        raise StorageError("处理队列引用不存在的原文。", code="invalid_record")
                    records.append(record)
            return tuple(records), waking

        # 等事务完成再交付快照，SQLite 工作线程不持有调用方的可变集合。
        records, waking = await self._submit(take, control=True, writing=True)
        if wake_ids is not None:
            wake_ids.update(waking)
        return records

    async def absorb_turn_inputs(self, turn_id: str) -> tuple[InputRecord, ...]:
        """存在唤醒级刺激时将收件箱原子并入正在运行的前台轮次。"""
        validate_id(turn_id)

        def absorb(connection: sqlite3.Connection) -> tuple[InputRecord, ...]:
            records: list[InputRecord] = []
            with connection:
                connection.execute("BEGIN IMMEDIATE")
                input_storage.record_sleep_inputs(connection)
                for input_id in subject_storage.absorb_turn_inputs(connection, turn_id):
                    record = input_storage.get_input(connection, input_id)
                    if record is None:
                        raise StorageError("处理队列引用不存在的原文。", code="invalid_record")
                    records.append(record)
            return tuple(records)

        return await self._submit(absorb, control=True, writing=True)

    async def buffered_inputs(self) -> tuple[InputRecord, ...]:
        """读取尚未提交收件箱的缓存输入批次。"""
        return await self._submit(input_storage.buffered_inputs)

    async def decide_inputs(
        self,
        expected: tuple[InputProcessing, ...],
        level: AttentionLevel,
        reason: str,
        *,
        request_id: str | None = None,
        observe_per_source_limit: int | None = None,
    ) -> bool:
        """CAS 采用注意模型对批次的处置分级。"""
        if observe_per_source_limit is not None and (
            isinstance(observe_per_source_limit, bool)
            or not isinstance(observe_per_source_limit, int)
            or observe_per_source_limit <= 0
        ):
            raise ValueError("单来源 observe 留存上限必须是正整数或 None。")
        return await self._submit(
            lambda connection: subject_storage.decide_inputs(
                connection,
                expected,
                level,
                reason,
                request_id=request_id,
                max_input_bytes=self._max_input_bytes,
                observe_per_source_limit=observe_per_source_limit,
            ),
            logical_bytes=len(serialization.encode((expected, reason)).encode("utf-8")),
            control=True,
            writing=True,
        )

    async def register_minimum_wake_assessment(
        self, expected: tuple[InputProcessing, ...], *, owner_id: str, observed_generation: int
    ) -> bool:
        """登记保底唤醒批次在主脑忙碌期的紧急升级评估资格。"""
        return await self._submit(
            lambda connection: subject_storage.register_minimum_wake_assessment(
                connection, expected, owner_id=owner_id, observed_generation=observed_generation
            ),
            control=True,
            writing=True,
        )

    async def minimum_wake_assessments(
        self, owner_id: str, *, limit: int = 8
    ) -> tuple[MinimumWakeAssessment, ...]:
        """读取当前宿主尚未完成的保底唤醒升级评估列表。"""
        require_positive(limit, "limit")
        return await self._submit(
            lambda connection: subject_storage.minimum_wake_assessments(
                connection, owner_id, limit=limit
            )
        )

    async def finish_minimum_wake_assessment(
        self,
        assessment: MinimumWakeAssessment,
        level: AttentionLevel,
        reason: str,
        *,
        request_id: str | None = None,
    ) -> bool:
        """CAS 提交保底唤醒升级评估结论。"""
        return await self._submit(
            lambda connection: subject_storage.finish_minimum_wake_assessment(
                connection, assessment, level, reason, request_id=request_id
            ),
            logical_bytes=len(reason.encode("utf-8")),
            control=True,
            writing=True,
        )

    # -----------------------------------------------------------------------
    # 连续会话、轮次、历史摘要与容量锚点
    # -----------------------------------------------------------------------

    async def get_session_state(self, scope: SessionScope) -> SessionRecord:
        """读取会话版本与在途轮次元数据（不加载检查点正文）。"""
        return await self._submit(
            lambda connection: subject_storage.session_state(connection, scope)
        )

    async def get_session(self, scope: SessionScope) -> SessionRecord:
        """读取前台连续会话版本与完整还原后的检查点。"""
        return await self._submit(lambda connection: subject_storage.session(connection, scope))

    async def protected_input_ids(self, input_ids: tuple[str, ...]) -> frozenset[str]:
        """查询给定输入中因未决工作而不得被历史摘要压缩的输入集合。"""
        for identity in input_ids:
            validate_id(identity)
        return await self._submit(
            lambda connection: subject_storage.protected_input_ids(
                connection,
                input_ids,
                unknown_since=time.time() - self._unknown_call_protection_seconds,
            ),
            logical_bytes=sum(len(value.encode("utf-8")) for value in input_ids),
        )

    async def subject_work(self) -> JsonObject:
        """组装主脑当前未决工作视图（待办计划、活跃活动、在途与近期未知调用）。"""
        return await self._submit(
            lambda connection: subject_storage.subject_work(
                connection,
                unknown_since=time.time() - self._unknown_call_protection_seconds,
            )
        )

    async def get_usage_anchor(self, binding: str) -> UsageAnchor | None:
        """读取指定模型绑定的真实输入 token 用量锚点。"""
        return await self._submit(
            lambda connection: subject_storage.get_usage_anchor(connection, binding)
        )

    async def put_usage_anchor(self, binding: str, anchor: UsageAnchor) -> None:
        """保存指定模型绑定的真实输入用量锚点。"""
        encoded = serialization.encode(anchor)
        await self._submit(
            lambda connection: subject_storage.put_usage_anchor(connection, binding, anchor),
            logical_bytes=len(encoded.encode("utf-8")),
            writing=True,
        )

    async def reserve_summary(self, source: SummarySource) -> Reservation:
        """在发起摘要模型请求前独占占位历史压缩范围。"""
        return await self._submit(
            lambda connection: maintenance_storage.reserve_summary(connection, source),
            logical_bytes=len(serialization.encode(source).encode("utf-8")),
            control=True,
            writing=True,
        )

    async def release_summary(self, source: SummarySource) -> None:
        """归还未安装摘要候选的占位记录。"""
        await self._submit(
            lambda connection: maintenance_storage.release_summary(connection, source),
            control=True,
            writing=True,
        )

    async def install_summary(self, proposal: SummaryProposal) -> int | None:
        """在会话空闲且版本匹配时原子安装摘要检查点。"""
        return await self._submit(
            lambda connection: maintenance_storage.install_summary(connection, proposal),
            logical_bytes=len(serialization.encode(proposal).encode("utf-8")),
            control=True,
            writing=True,
        )

    async def begin_turn(
        self,
        turn_id: str,
        scope: SessionScope,
        expected_version: int,
        generation: int,
        input_ids: tuple[str, ...],
    ) -> TurnRecord:
        """原子锁定会话版本并登记在途轮次与初始输入。"""
        return await self._submit(
            lambda connection: subject_storage.begin_turn(
                connection, turn_id, scope, expected_version, generation, input_ids
            ),
            logical_bytes=len(serialization.encode(input_ids).encode("utf-8")),
            control=True,
            writing=True,
        )

    async def finish_turn(
        self,
        turn: TurnRecord,
        outcome: TurnOutcome,
        *,
        checkpoint_json: str | None = None,
        error_json: str | None = None,
        accepted_failures: tuple[str, ...] = (),
        released_inputs: tuple[str, ...] = (),
        clear_home_snapshot: bool = False,
        home_snapshot_json: str | None = None,
        bookmarks_json: str | None = None,
    ) -> SessionRecord:
        """原子结束轮次：成功时安装新检查点，失败时记录待承接失败经历。"""
        return await self._submit(
            lambda connection: subject_storage.finish_turn(
                connection,
                turn,
                outcome,
                checkpoint_json=checkpoint_json,
                error_json=error_json,
                accepted_failures=accepted_failures,
                released_inputs=released_inputs,
                clear_home_snapshot=clear_home_snapshot,
                home_snapshot_json=home_snapshot_json,
                bookmarks_json=bookmarks_json,
            ),
            logical_bytes=len((checkpoint_json or "").encode("utf-8"))
            + len((error_json or "").encode("utf-8")),
            control=True,
            writing=True,
        )

    async def failed_turns(self, scope: SessionScope) -> tuple[TurnRecord, ...]:
        """读取指定会话下尚未承接的失败轮次列表。"""
        return await self._submit(lambda connection: subject_storage.failures(connection, scope))

    async def get_turn(self, turn_id: str) -> TurnRecord | None:
        """按身份读取轮次记录。"""
        validate_id(turn_id)
        return await self._submit(lambda connection: subject_storage.get_turn(connection, turn_id))

    async def get_media(self, media_id: str) -> bytes | None:
        """按 SHA-256 摘要读取媒体字节（已清理的临时外部媒体优雅返回 ``None``）。"""
        validate_id(media_id)
        return await self._submit(lambda connection: media_storage.read_media(connection, media_id))

    # -----------------------------------------------------------------------
    # 行动执行、模型请求遥测与长时活动
    # -----------------------------------------------------------------------

    async def begin_action(
        self, action_id: str, *, catalog_version: str, source: str, input_id: str | None = None
    ) -> None:
        """在启动执行前持久化行动源码、能力目录版本与关联输入。"""
        validate_id(action_id)
        validate_id(catalog_version)
        if not isinstance(source, str):
            raise ValueError("行动源码必须是字符串。")
        size = record_validation.payload_bytes(action_id, catalog_version, source, input_id)
        await self._submit(
            lambda connection: execution_storage.begin_action(
                connection, action_id, catalog_version, source, input_id
            ),
            control=True,
            writing=True,
            logical_bytes=size,
        )

    async def begin_call(
        self,
        call_id: str,
        *,
        action_id: str,
        sequence: int,
        path: str,
        target_id: str,
        arguments_json: str,
    ) -> None:
        """在能力派发前记录完整调用意图与参数。"""
        for identity in (call_id, action_id, path, target_id):
            validate_id(identity)
        if isinstance(sequence, bool) or not isinstance(sequence, int) or sequence < 0:
            raise ValueError("调用顺序必须是非负整数。")
        size = record_validation.payload_bytes(call_id, action_id, path, target_id, arguments_json)
        record_validation.validate_json(arguments_json, arguments=True)
        await self._submit(
            lambda connection: execution_storage.begin_call(
                connection, call_id, action_id, sequence, path, target_id, arguments_json
            ),
            control=True,
            writing=True,
            logical_bytes=size,
        )

    async def mark_call_started(self, call_id: str) -> None:
        """将准备好的调用标记为已进入 Provider 执行。"""
        validate_id(call_id)
        await self._submit(
            lambda connection: execution_storage.mark_call_started(connection, call_id),
            control=True,
            writing=True,
            logical_bytes=record_validation.payload_bytes(call_id),
        )

    async def record_call_result(
        self,
        call_id: str,
        *,
        state: CallOutcome,
        result_json: str | None,
        error_type: str | None,
        error: str | None,
        media: tuple[MediaReference, ...] = (),
    ) -> CallRecord:
        """持久化能力调用回执、修订历史及待桥接队列记录。"""
        validate_id(call_id)
        if state not in ("confirmed", "failed", "unknown", "not_started"):
            raise ValueError("调用结果状态无效。")
        size = record_validation.payload_bytes(call_id, result_json, error_type, error)
        size += len(serialization.encode(media).encode("utf-8"))
        record_validation.validate_json(result_json)
        return await self._submit(
            lambda connection: execution_storage.record_call_result(
                connection, call_id, state, result_json, error_type, error, media
            ),
            control=True,
            writing=True,
            logical_bytes=size,
        )

    async def finish_action(
        self,
        action_id: str,
        *,
        state: ActionOutcome,
        result_json: str | None,
        output: str,
        error: str | None,
    ) -> None:
        """保存行动终态、标准输出与错误信息。"""
        validate_id(action_id)
        if state not in ("completed", "failed", "timed_out", "cancelled"):
            raise ValueError("行动结果状态无效。")
        if not isinstance(output, str):
            raise ValueError("行动输出必须是字符串。")
        size = record_validation.payload_bytes(action_id, result_json, output, error)
        record_validation.validate_json(result_json)
        await self._submit(
            lambda connection: execution_storage.finish_action(
                connection, action_id, state, result_json, output, error
            ),
            control=True,
            writing=True,
            logical_bytes=size,
        )

    async def get_action(self, action_id: str) -> ActionRecord | None:
        """按身份读取完整行动记录及逐次调用回执历史。"""
        validate_id(action_id)
        return await self._submit(
            lambda connection: execution_storage.get_action(connection, action_id)
        )

    async def list_actions(self, *, before: str | None = None, limit: int = 20) -> JsonObject:
        """分页列出近期行动摘要与触发刺激，供 WebUI 行动时间线只读展示。"""
        require_positive(limit, "limit")
        if before is not None:
            validate_id(before)
        return await self._submit(
            lambda connection: execution_storage.list_actions(
                connection, before=before, limit=limit
            )
        )

    async def get_action_detail(self, action_id: str) -> JsonObject | None:
        """读取单次行动的完整触发刺激、Python 源码、stdout 与调用回执详情。"""
        validate_id(action_id)
        return await self._submit(
            lambda connection: execution_storage.get_action_detail(connection, action_id)
        )

    async def actions_for_inputs(self, input_ids: tuple[str, ...]) -> tuple[ActionRecord, ...]:
        """按因果输入身份集合查询关联行动记录。"""
        for input_id in input_ids:
            validate_id(input_id)

        def read(connection: sqlite3.Connection) -> tuple[ActionRecord, ...]:
            rows: list[tuple[object, ...]] = connection.execute(
                "SELECT action_id FROM actions "
                "WHERE input_id IN (SELECT value FROM json_each(?)) "
                "ORDER BY created_at, action_id",
                (serialization.encode(input_ids),),
            ).fetchall()
            result: list[ActionRecord] = []
            for row in rows:
                action = execution_storage.get_action(connection, as_text(row[0]))
                if action is None:
                    raise StorageError("因果行动引用损坏。", code="invalid_record")
                result.append(action)
            return tuple(result)

        return await self._submit(
            read, logical_bytes=len(serialization.encode(input_ids).encode("utf-8"))
        )

    async def pending_call_receipts(self, *, limit: int = 16) -> tuple[CallRecord, ...]:
        """读取待桥接交付的调用回执版本批次。"""
        require_positive(limit, "limit")
        bounded_limit = min(limit, self._max_inputs)
        return await self._submit(
            lambda connection: execution_storage.pending_call_receipts(connection, bounded_limit)
        )

    async def begin_request(self, request: RequestEvidence) -> None:
        """保存逻辑模型请求元数据并将编译材料压缩写入调试环形缓冲。"""
        await self._submit(
            lambda connection: model_storage.begin_request(connection, request),
            logical_bytes=len(serialization.encode(request).encode("utf-8")),
            control=True,
            writing=True,
        )

    async def begin_attempt(self, start: AttemptStart) -> None:
        """登记单次模型传输尝试的序号与截止时间。"""
        await self._submit(
            lambda connection: model_storage.begin_attempt(connection, start),
            logical_bytes=len(serialization.encode(start).encode("utf-8")),
            control=True,
            writing=True,
        )

    async def finish_attempt(self, result: AttemptEvidence) -> None:
        """保存单次模型尝试的结构化结果、错误说明、token 用量与压缩响应载荷。"""
        await self._submit(
            lambda connection: model_storage.finish_attempt(connection, result),
            logical_bytes=len(serialization.encode(result).encode("utf-8")),
            control=True,
            writing=True,
        )

    async def finish_request(self, request_id: str, state: RequestOutcome) -> None:
        """记录逻辑模型请求的最终状态。"""
        validate_id(request_id)
        await self._submit(
            lambda connection: model_storage.finish_request(connection, request_id, state),
            logical_bytes=len(request_id.encode("utf-8")),
            control=True,
            writing=True,
        )

    async def get_request(self, request_id: str) -> RequestRecord | None:
        """按身份读取逻辑模型请求及其按序保存的尝试记录。"""
        validate_id(request_id)
        return await self._submit(
            lambda connection: model_storage.get_request(connection, request_id)
        )

    async def model_usage_statistics(self, *, since: float) -> JsonObject:
        """按指定起始 Unix 时间戳汇总结构化模型用量与延迟分位。"""
        return await self._submit(
            lambda connection: model_storage.usage_statistics(connection, since=since)
        )

    async def requests_for_turn(self, owner_id: str, turn_id: str) -> tuple[RequestRecord, ...]:
        """按所有者与轮次身份读取该轮全部逻辑模型请求。"""

        def read(connection: sqlite3.Connection) -> tuple[RequestRecord, ...]:
            rows: list[tuple[object, ...]] = connection.execute(
                "SELECT request_id FROM model_requests "
                "WHERE owner_id = ? AND turn_id = ? ORDER BY created_at, request_id",
                (owner_id, turn_id),
            ).fetchall()
            records: list[RequestRecord] = []
            for row in rows:
                record = model_storage.get_request(connection, as_text(row[0]))
                if record is None:
                    raise StorageError("批次请求身份损坏。", code="invalid_record")
                records.append(record)
            return tuple(records)

        return await self._submit(read)

    async def activity_records(self) -> tuple[ActivityRecord, ...]:
        """读取全部尚未终结的活动状态快照。"""
        return await self._submit(activity_storage.activity_records)

    async def get_activity(self, activity_id: str) -> ActivityRecord | None:
        """按身份读取活动当前快照。"""
        validate_id(activity_id)
        return await self._submit(
            lambda connection: activity_storage.get_activity(connection, activity_id)
        )

    async def get_activity_command(self, command_id: str) -> ActivityCommand | None:
        """按身份读取活动控制命令及确认状态。"""
        validate_id(command_id)
        return await self._submit(
            lambda connection: activity_storage.get_activity_command(connection, command_id)
        )

    async def get_activity_feedback(self, feedback_id: str) -> ActivityFeedback | None:
        """按身份读取驱动上报的活动反馈记录。"""
        validate_id(feedback_id)
        return await self._submit(
            lambda connection: activity_storage.get_activity_feedback(connection, feedback_id)
        )

    async def commit_activity(
        self,
        record: ActivityRecord,
        *,
        expected_version: int | None,
        command: ActivityCommand | None = None,
        feedback: ActivityFeedback | None = None,
    ) -> None:
        """CAS 提交活动状态、控制命令与驱动反馈。"""
        size = len(serialization.encode((record, command, feedback)).encode("utf-8"))
        await self._submit(
            lambda connection: activity_storage.commit_activity(
                connection,
                record,
                expected_version=expected_version,
                command=command,
                feedback=feedback,
            ),
            logical_bytes=size,
            control=True,
            writing=True,
        )

    async def recover_activities(self) -> tuple[ActivityRecord, ...]:
        """在启动恢复阶段标记上次运行中断的活动。"""
        return await self._submit(
            lambda connection: activity_storage.recover_activities(
                connection, now=datetime.now(UTC).timestamp()
            ),
            control=True,
            writing=True,
        )

    async def pending_activity_feedback(self, *, limit: int = 8) -> tuple[ActivityFeedback, ...]:
        """读取尚未确认的前台活动反馈队列。"""
        require_positive(limit, "limit")
        return await self._submit(
            lambda connection: activity_storage.pending_activity_feedback(connection, limit=limit)
        )

    async def acknowledge_activity_feedback(self, feedback_id: str) -> None:
        """确认指定活动反馈已完成前台交接。"""
        validate_id(feedback_id)
        await self._submit(
            lambda connection: activity_storage.acknowledge_activity_feedback(
                connection, feedback_id
            ),
            control=True,
            writing=True,
        )

    # -----------------------------------------------------------------------
    # 投影视图、在线维护与健康状态
    # -----------------------------------------------------------------------

    async def runtime_projection(self) -> JsonObject:
        """读取 WebUI 所需的轻量运行概况投影。"""
        return await self._submit(projection_storage.runtime)

    async def chat_projection(self, *, limit: int = 40) -> JsonObject:
        """读取近期对话输入与主体能力输出流水。"""
        return await self._submit(lambda conn: projection_storage.chat_feed(conn, limit=limit))

    async def run_maintenance(
        self,
        policy: StorageRetentionPolicy = DEFAULT_RETENTION_POLICY,
        *,
        now: float | None = None,
        vacuum_pages: int = 256,
        optimize: bool = False,
    ) -> MaintenanceReport:
        """在线执行一次低开销数据清理、外部媒体 GC、增量页回收与 WAL 检查点。"""
        return await self._submit(
            lambda connection: maintenance_storage.run_maintenance(
                connection, policy, now=now, vacuum_pages=vacuum_pages, optimize=optimize
            ),
            writing=True,
        )

    async def storage_stats(self) -> JsonObject:
        """返回数据库体积、WAL 体积、空闲页、外部媒体目录体积及各表行数统计。"""
        return await self._submit(
            lambda connection: maintenance_storage.storage_stats(connection, self._queue.path)
        )

    async def vacuum(self) -> JsonObject:
        """先校验完整性，再执行 WAL 截断与全库 ``VACUUM`` 回收所有空闲页。"""
        return await self._submit(maintenance_storage.vacuum_database, writing=True)

    async def integrity_check(self) -> JsonObject:
        """执行 ``PRAGMA quick_check`` 与 ``PRAGMA foreign_key_check`` 完整性核验。"""
        return await self._submit(maintenance_storage.check_database)

    @property
    def change_revision(self) -> int:
        """返回提交器已发布的事务通知代次。"""
        return self._queue.change_revision

    async def wait_for_change(self, after_revision: int) -> int:
        """等待晚于指定代次的下一次事务提交或关闭通知。"""
        return await self._queue.wait_for_change(after_revision)

    def health_snapshot(self) -> JsonObject:
        """返回存储层健康状态快照。"""
        return self._queue.health.snapshot()

    @property
    def authority_failure(self) -> BaseException | None:
        """返回锁存的底层存储故障（无故障时为 ``None``）。"""
        return self._queue.failure

    @property
    def authority_available(self) -> bool:
        """同步检查提交器当前是否仍具备写入资格。"""
        return self._queue.authority_available
