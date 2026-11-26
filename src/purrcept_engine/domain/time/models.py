"""带显式时区的闹铃、触发记录与主体休息状态模型。"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from purrcept_engine.errors import EngineError
from purrcept_engine.values import JsonObject

Text = Annotated[str, Field(min_length=1, pattern=r"\S", strict=True)]
Minutes = Annotated[int, Field(ge=1, le=20160, strict=True)]
Version = Annotated[int, Field(ge=1, strict=True)]


class TimeError(EngineError):
    """时间参数非法、时区无效或闹铃/休息业务拒绝。"""

    def __init__(self, message: str, *, code: str) -> None:
        super().__init__(message)
        self.code = code


class _Record(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


class Alarm(_Record):
    """时钟闹铃定义及当前触发身份，at 为配置时区下的下一次应响时刻。"""

    id: Text
    clock_id: Text
    at: AwareDatetime
    timezone: Text
    message: Annotated[str, Field(max_length=500)] = ""
    repeat: Literal["once", "daily"] = "once"
    occurrence_id: Text
    version: Version = 1
    state: Literal["pending", "consumed", "cancelled"] = "pending"
    call_id: Text | None = None

    def to_json(self) -> JsonObject:
        """导出供能力调用返回的闹铃字段。"""
        return {
            "id": self.id,
            "at": self.at.isoformat(),
            "timezone": self.timezone,
            "message": self.message,
            "repeat": self.repeat,
        }


class AlarmFiring(_Record):
    """与外部输入同事务提交的闹铃触发记录。"""

    clock_id: Text
    alarm_id: Text
    occurrence_id: Text
    input_id: Text
    scheduled_at: AwareDatetime
    fired_at: AwareDatetime
    next_at: AwareDatetime | None = None


class RestState(_Record):
    """主体当前休息状态；已休息分钟数按查询时刻动态计算，超期不自动退出。"""

    bed_id: Text
    expected_duration_minutes: Minutes
    started_at: AwareDatetime
    version: Version
    history_compaction_claimed: bool = False

    def to_json(self, now: datetime) -> JsonObject:
        """按当前时刻计算已休息整分钟数并导出 JSON。"""
        validate_aware_datetime(now)
        elapsed = max(
            0, int((now.astimezone(UTC) - self.started_at.astimezone(UTC)).total_seconds() // 60)
        )
        return {
            "resting": True,
            "expected_duration_minutes": self.expected_duration_minutes,
            "started_at": self.started_at.isoformat(),
            "elapsed_minutes": elapsed,
            "bed_id": self.bed_id,
        }


class RestChange(_Record):
    """一次开始/更新/结束休息操作的前后状态变更。"""

    at: AwareDatetime
    state: RestState | None
    previous: RestState | None
    changed: bool
    updated: bool = False

    def to_json(self) -> JsonObject:
        """导出 rest/leave 能力返回结果。"""
        if self.state is not None:
            return {**self.state.to_json(self.at), "changed": self.changed, "updated": self.updated}
        if self.previous is not None:
            return {**self.previous.to_json(self.at), "resting": False, "changed": self.changed}
        return {"resting": False, "changed": False}


def validate_aware_datetime(value: datetime) -> None:
    """校验 datetime 必须携带明确时区，否则抛出 TimeError。"""
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise TimeError("时间必须带明确时区。", code="invalid_time")
