"""主体协调、连续会话持久化与行动派发边界协议。"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Protocol

from purrcept_engine.domain.context.materials import MediaStore
from purrcept_engine.domain.execution.models import ActionRecord
from purrcept_engine.domain.inputs.models import Admission, InputRecord, InputSubmission
from purrcept_engine.domain.model_requests.models import RequestRecord
from purrcept_engine.domain.model_requests.ports import RequestEvidenceSink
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


class SessionStore(Protocol):
    """由 Store 实现的前台连续会话与轮次生命周期提交端口。"""

    async def get_session(self, scope: SessionScope) -> SessionRecord: ...

    async def get_turn(self, turn_id: str) -> TurnRecord | None: ...

    async def begin_turn(
        self,
        turn_id: str,
        scope: SessionScope,
        expected_version: int,
        generation: int,
        input_ids: tuple[str, ...],
    ) -> TurnRecord: ...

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
    ) -> SessionRecord: ...


class CoordinatorStore(SessionStore, RequestEvidenceSink, MediaStore, Protocol):
    """主体刺激协调者使用的 Store 持久化与变更通知端口。"""

    @property
    def change_revision(self) -> int: ...

    async def wait_for_change(self, after_revision: int) -> int: ...

    async def idle_input_state(self) -> tuple[int, bool]: ...

    async def apply_sleep_policy(self, owner_id: str) -> RestState | None: ...

    async def claim_sleep_compaction(self, expected: RestState) -> bool: ...

    async def admit_idle_input(
        self,
        submission: InputSubmission,
        *,
        expected_sequence: int,
        foreground_overdue: bool = False,
    ) -> Admission | None: ...

    async def get_input(self, input_id: str) -> InputRecord | None: ...

    async def input_processing(self, input_id: str) -> InputProcessing | None: ...

    async def staged_inputs(
        self, stage: InputStage, *, limit: int = 8
    ) -> tuple[InputRecord, ...]: ...

    async def submit_inputs(
        self, expected: tuple[InputProcessing, ...], *, minimum_wake: bool
    ) -> bool: ...

    async def take_foreground_inputs(
        self, *, wake_ids: set[str] | None = None
    ) -> tuple[InputRecord, ...]:
        """在同一事务中领取收件箱并保留领取前处于唤醒阶段的输入 ID。"""
        ...

    async def absorb_turn_inputs(self, turn_id: str) -> tuple[InputRecord, ...]: ...

    async def buffered_inputs(self) -> tuple[InputRecord, ...]: ...

    async def decide_inputs(
        self,
        expected: tuple[InputProcessing, ...],
        level: AttentionLevel,
        reason: str,
        *,
        request_id: str | None = None,
        observe_per_source_limit: int | None = None,
    ) -> bool: ...

    async def register_minimum_wake_assessment(
        self, expected: tuple[InputProcessing, ...], *, owner_id: str, observed_generation: int
    ) -> bool: ...

    async def minimum_wake_assessments(
        self, owner_id: str, *, limit: int = 8
    ) -> tuple[MinimumWakeAssessment, ...]: ...

    async def finish_minimum_wake_assessment(
        self,
        assessment: MinimumWakeAssessment,
        level: AttentionLevel,
        reason: str,
        *,
        request_id: str | None = None,
    ) -> bool: ...

    async def requests_for_turn(self, owner_id: str, turn_id: str) -> tuple[RequestRecord, ...]: ...

    async def failed_turns(self, scope: SessionScope) -> tuple[TurnRecord, ...]: ...

    async def actions_for_inputs(self, input_ids: tuple[str, ...]) -> tuple[ActionRecord, ...]: ...


class ActionCallback(Protocol):
    """宿主注入的隔离 Python 行动执行入口。"""

    def __call__(
        self,
        source: str,
        *,
        input_id: str | None,
        can_start: Callable[[], bool],
        presented_call_ids: frozenset[str],
    ) -> Awaitable[ActionRecord]: ...
