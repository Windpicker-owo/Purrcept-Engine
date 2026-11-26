"""执行器与执行账本之间的边界协议。"""

from collections.abc import Awaitable, Callable
from typing import Protocol

from purrcept_engine.domain.execution.models import (
    ActionOutcome,
    ActionRecord,
    CallOutcome,
    CallRecord,
)
from purrcept_engine.domain.inputs.models import MediaReference
from purrcept_engine.values import JsonObject


class ExecutionJournal(Protocol):
    """由 Store 实现的行动与逐次调用持久化接口。"""

    async def begin_action(
        self, action_id: str, *, catalog_version: str, source: str, input_id: str | None = None
    ) -> None: ...

    async def begin_call(
        self,
        call_id: str,
        *,
        action_id: str,
        sequence: int,
        path: str,
        target_id: str,
        arguments_json: str,
    ) -> None: ...

    async def mark_call_started(self, call_id: str) -> None: ...

    async def record_call_result(
        self,
        call_id: str,
        *,
        state: CallOutcome,
        result_json: str | None,
        error_type: str | None,
        error: str | None,
        media: tuple[MediaReference, ...] = (),
    ) -> CallRecord: ...

    async def finish_action(
        self,
        action_id: str,
        *,
        state: ActionOutcome,
        result_json: str | None,
        output: str,
        error: str | None,
    ) -> None: ...

    async def get_action(self, action_id: str) -> ActionRecord | None: ...


class ActionExecutor(Protocol):
    """受控隔离行动执行器接口（内置实现为 ExecutionService）。"""

    @property
    def pending_resources(self) -> int: ...

    async def execute(
        self,
        source: str,
        *,
        input_id: str | None = None,
        can_start: Callable[[], bool] | None = None,
        presented_call_ids: frozenset[str] = frozenset(),
    ) -> ActionRecord: ...

    async def invoke(
        self,
        path: str,
        arguments: JsonObject,
        *,
        input_id: str | None = None,
        can_start: Callable[[], bool] | None = None,
        timeout_seconds: float | None = None,
        before_start: Callable[[], Awaitable[float | None]] | None = None,
        on_admitted: Callable[[str], None] | None = None,
    ) -> ActionRecord: ...

    async def wait_invocation_released(self, action_id: str) -> None: ...

    async def query(self, action_id: str) -> ActionRecord | None: ...

    def stop_dispatch(self) -> None: ...

    async def close(self) -> None: ...
