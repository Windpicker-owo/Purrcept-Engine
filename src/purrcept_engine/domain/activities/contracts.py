"""后台活动的插件驱动契约、存储端口与活动受限操作句柄。"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol

from purrcept_engine.domain.activities.models import (
    ActivityCommand,
    ActivityFeedback,
    ActivityRecord,
    ActivityState,
    FeedbackKind,
)
from purrcept_engine.domain.execution.models import ActionRecord
from purrcept_engine.domain.execution.record_validation import validate_json
from purrcept_engine.errors import EngineError
from purrcept_engine.values import JsonObject

if TYPE_CHECKING:
    from purrcept_engine.domain.activities.service import ActivityService


class ActivityError(EngineError):
    """活动参数、状态转换、容量或并发冲突错误。"""

    def __init__(self, message: str, *, code: str = "activity_state") -> None:
        super().__init__(message)
        self.code = code


class ActivityStore(Protocol):
    """由 Store 实现的活动状态、命令与反馈持久化端口。"""

    async def activity_records(self) -> tuple[ActivityRecord, ...]: ...

    async def get_activity(self, activity_id: str) -> ActivityRecord | None: ...

    async def get_activity_command(self, command_id: str) -> ActivityCommand | None: ...

    async def get_activity_feedback(self, feedback_id: str) -> ActivityFeedback | None: ...

    async def commit_activity(
        self,
        record: ActivityRecord,
        *,
        expected_version: int | None,
        command: ActivityCommand | None = None,
        feedback: ActivityFeedback | None = None,
    ) -> None: ...

    async def recover_activities(self) -> tuple[ActivityRecord, ...]: ...


class ActivityInvoker(Protocol):
    """宿主注入的单能力调用入口，供活动通过共享执行器触发能力。"""

    async def __call__(
        self,
        path: str,
        arguments: JsonObject,
        *,
        input_id: str,
        before_start: Callable[[], Awaitable[float | None]],
        on_admitted: Callable[[str], None],
        timeout_seconds: float | None,
    ) -> ActionRecord: ...


@dataclass(frozen=True, slots=True)
class DriverAcceptance:
    """驱动对单次控制命令的受理结论。"""

    accepted: bool
    reason: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.accepted, bool) or not isinstance(self.reason, str):
            raise ValueError("驱动受理必须包含布尔结论与文本原因。")


@dataclass(frozen=True, slots=True)
class RecoveryObservation:
    """崩溃恢复前的只读核对结果；stopped 为 False 或 None 时禁止恢复运行。"""

    stopped: bool | None
    evidence_json: str

    def __post_init__(self) -> None:
        if self.stopped is not None and not isinstance(self.stopped, bool):
            raise ValueError("核对停止状态只能是 bool 或 None。")
        validate_json(self.evidence_json)


@dataclass(frozen=True, slots=True)
class ActivityRecovery:
    """待核对活动首次 resume/end 时返回给主脑的只读核对材料。"""

    activity_id: str
    observation: RecoveryObservation


@dataclass(frozen=True, slots=True)
class ActivityStep:
    """单次活动步骤的执行凭证，步骤实际结束后须调用 finish() 归还并发名额。"""

    activity_id: str
    run_generation: int
    step_id: str
    _service: ActivityService

    async def finish(self) -> None:
        """标记该步骤已实际收尾并归还并发名额。"""
        await self._service.finish_step(self)


class ActivityPort:
    """绑定到单个活动的驱动操作端口，提供快照读取、步骤申请、能力调用、确认与反馈。"""

    def __init__(self, service: ActivityService, activity_id: str) -> None:
        self._activity_id = activity_id
        self._service = service

    @property
    def activity_id(self) -> str:
        return self._activity_id

    async def snapshot(self) -> ActivityRecord:
        """读取当前活动的最新持久化快照。"""
        return await self._service.activity(self._activity_id)

    async def begin_step(self, *, run_generation: int) -> ActivityStep:
        """核验运行资格并占用一个活动步骤并发名额。"""
        return await self._service.begin_step(self._activity_id, run_generation)

    async def invoke(
        self,
        path: str,
        arguments: JsonObject,
        *,
        run_generation: int,
        timeout_seconds: float | None = None,
    ) -> ActionRecord:
        """通过宿主共享执行器调用指定能力路径。"""
        return await self._service.invoke(
            self._activity_id,
            path,
            arguments,
            run_generation=run_generation,
            timeout_seconds=timeout_seconds,
        )

    async def confirm(
        self,
        command_id: str,
        *,
        run_generation: int,
        version: int,
        state: ActivityState,
    ) -> ActivityCommand:
        """上报驱动对指定控制命令的实际状态确认。"""
        return await self._service.confirm(
            self._activity_id,
            command_id,
            run_generation=run_generation,
            version=version,
            state=state,
        )

    async def checkpoint(
        self, *, run_generation: int, version: int, work_json: str
    ) -> ActivityRecord:
        """保存驱动局部工作检查点 JSON。"""
        return await self._service.checkpoint_work(
            self._activity_id,
            run_generation=run_generation,
            version=version,
            work_json=work_json,
        )

    async def feedback(
        self,
        feedback_id: str,
        kind: FeedbackKind,
        payload_json: str,
        *,
        run_generation: int,
        version: int,
        command_id: str | None = None,
    ) -> ActivityFeedback:
        """提交去重业务反馈（进展、完成、失败或需要主脑决策）。"""
        return await self._service.feedback(
            self._activity_id,
            feedback_id,
            kind,
            payload_json,
            run_generation=run_generation,
            version=version,
            command_id=command_id,
        )


class ActivityDriver(Protocol):
    """插件提供的后台活动驱动实现。"""

    async def accept(self, command: ActivityCommand, port: ActivityPort) -> DriverAcceptance: ...

    async def reconcile(self, record: ActivityRecord) -> RecoveryObservation: ...

    async def close(self) -> None: ...


@dataclass(frozen=True, slots=True)
class ActivityDefinition:
    """插件声明的活动定义与驱动工厂。"""

    definition: str
    factory: Callable[[ActivityPort], ActivityDriver]
    single_instance: bool = False
    accepts_options: bool = False
