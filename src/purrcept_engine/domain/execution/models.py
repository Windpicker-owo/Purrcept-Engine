"""行动执行记录、调用回执历史与执行边界错误类型。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from purrcept_engine.domain.inputs.models import MediaReference
from purrcept_engine.errors import EngineError

CallOutcome = Literal["confirmed", "failed", "unknown", "not_started"]
CallState = Literal["prepared", "started", "confirmed", "failed", "unknown", "not_started"]
ActionOutcome = Literal["completed", "failed", "timed_out", "cancelled"]
ActionState = Literal["running", "completed", "failed", "timed_out", "cancelled"]


class ExecutionBusy(EngineError):
    """执行 Worker 或能力调用并发名额已满。"""


class ExecutionClosed(EngineError):
    """执行服务已关闭，不再接管新行动。"""


class ExecutionLimitError(EngineError):
    """行动源码或结构化参数超出配置允许的字节上限。"""


@dataclass(frozen=True, slots=True)
class CallResultRecord:
    """单次能力调用的一个不可变回执版本（首次为 1，迟到澄清追加新版本）。"""

    call_id: str
    revision: int
    state: CallOutcome
    finished_at: float
    result_json: str | None
    error_type: str | None
    error: str | None
    media: tuple[MediaReference, ...] = ()


@dataclass(frozen=True, slots=True)
class CallRecord:
    """一次能力调用的派发意图、当前状态与完整结果版本历史。"""

    call_id: str
    action_id: str
    sequence: int
    path: str
    target_id: str
    arguments_json: str
    state: CallState
    prepared_at: float
    started_at: float | None
    finished_at: float | None
    receipt_revision: int
    result_json: str | None
    error_type: str | None
    error: str | None
    history: tuple[CallResultRecord, ...]
    media: tuple[MediaReference, ...] = ()


@dataclass(frozen=True, slots=True)
class ActionRecord:
    """一次行动执行的冻结目录版本、源码、整体终态与逐次能力调用记录。"""

    action_id: str
    catalog_version: str
    source: str
    state: ActionState
    created_at: float
    finished_at: float | None
    output: str
    result_json: str | None
    error: str | None
    calls: tuple[CallRecord, ...]
    input_id: str | None = None
