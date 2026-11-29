"""活动状态、控制命令与驱动反馈的不可变领域模型。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

ActivityState = Literal["running", "paused", "completed", "ended", "failed", "interrupted"]
CommandKind = Literal["start", "pause", "resume", "end", "adjust", "extend"]
CommandStatus = Literal["admitted", "accepted", "confirmed", "rejected", "unknown"]
CommandCause = Literal["explicit", "budget", "shutdown"]
FeedbackKind = Literal["progress", "completed", "failed", "needs_decision", "reconciled"]

TERMINAL_STATES: frozenset[ActivityState] = frozenset({"completed", "ended", "failed"})


@dataclass(frozen=True, slots=True)
class ActivityRecord:
    """一项后台活动的当前控制状态、运行预算与驱动工作快照。"""

    activity_id: str
    definition: str
    goal: str
    state: ActivityState
    version: int
    run_generation: int
    granted_seconds: float
    used_seconds: float
    checkpoint_at: float | None
    clock_running: bool
    timing_incomplete: bool
    needs_reconciliation: bool
    last_command_id: str
    work_json: str
    progress_json: str | None
    created_at: float
    updated_at: float
    control_version: int = 1
    options_json: str = "{}"

    @property
    def remaining_seconds(self) -> float:
        """返回已落盘的剩余时间预算（秒）。"""
        return max(0.0, self.granted_seconds - self.used_seconds)


@dataclass(frozen=True, slots=True)
class ActivityCommand:
    """一次活动控制命令的接管记录、目标参数与驱动确认结果。"""

    command_id: str
    activity_id: str
    command: CommandKind
    definition: str | None
    goal: str | None
    additional_seconds: float | None
    reason: str | None
    cause: CommandCause
    prior_state: ActivityState
    run_generation: int
    version: int
    status: CommandStatus
    admitted_at: float
    accepted_at: float | None = None
    confirmed_at: float | None = None
    actual_state: ActivityState | None = None
    applied: bool | None = None
    error_type: str | None = None
    error: str | None = None
    options_json: str = "{}"


@dataclass(frozen=True, slots=True)
class ActivityFeedback:
    """活动驱动上报的一条去重业务反馈（进展、完成、失败或待决策）。"""

    feedback_id: str
    activity_id: str
    command_id: str | None
    run_generation: int
    version: int
    kind: FeedbackKind
    payload_json: str
    occurred_at: float
    applied: bool
