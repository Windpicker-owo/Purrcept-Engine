"""输入处置阶段、最低唤起升级观察与前台连续会话版本模型。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

type SessionScope = Literal["foreground"]

type InputStage = Literal[
    "attention",
    "priority",
    "assessing",
    "submitted",
    "foreground",
    "claimed",
    "processing",
    "processed",
    "failed",
]

type AttentionLevel = Literal["observe", "wake", "urgent"]

type TurnOutcome = Literal["running", "succeeded", "failed", "cancelled", "interrupted"]


@dataclass(frozen=True, slots=True)
class InputProcessing:
    """单条外部输入的当前处置阶段、乐观锁版本与注意判断原因。"""

    input_id: str
    version: int
    stage: InputStage
    reason: str
    attention_request_id: str | None
    admitted_at: float


@dataclass(frozen=True, slots=True)
class MinimumWakeAssessment:
    """高价值保底唤醒批次绑定的紧急抢占升级观察任务。"""

    batch_id: str
    expected: tuple[InputProcessing, ...]
    owner_id: str
    observed_generation: int


@dataclass(frozen=True, slots=True)
class SessionRecord:
    """前台连续会话的已提交版本号、检查点、冻结 HOME 快照、压缩书签与在途轮次标识。"""

    scope: SessionScope
    version: int
    checkpoint_json: str | None
    active_turn: str | None
    home_snapshot_json: str | None = None
    bookmarks_json: str | None = None


@dataclass(frozen=True, slots=True)
class TurnRecord:
    """一次主脑轮次的持久化执行记录。"""

    turn_id: str
    scope: SessionScope
    session_version: int
    generation: int
    state: TurnOutcome
    input_ids: tuple[str, ...]
    started_at: float
    finished_at: float | None
    error_json: str | None
