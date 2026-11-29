"""闹铃与主体休息状态的同库存储端口定义。"""

from __future__ import annotations

from datetime import datetime
from typing import Protocol

import purrcept_engine.domain.time.models as time_models


class TimePort(Protocol):
    """宿主提供给时钟与床插件的时间业务存储端口。"""

    async def alarms(self, clock_id: str) -> tuple[time_models.Alarm, ...]:
        """读取指定时钟下最多 32 条待响闹铃。"""
        ...

    async def set_alarm(self, alarm: time_models.Alarm, now: datetime) -> time_models.Alarm:
        """保存一个未来闹铃定义。"""
        ...

    async def cancel_alarm(self, clock_id: str, alarm_id: str) -> time_models.Alarm:
        """取消指定未消耗闹铃。"""
        ...

    async def recover_daily(self, clock_id: str, now: datetime) -> None:
        """重启后推进每日重复闹铃至下一次未来触发时刻。"""
        ...

    async def fire_alarm(
        self, clock_id: str, alarm_id: str, occurrence_id: str, now: datetime
    ) -> time_models.AlarmFiring | None:
        """同事务接管闹铃触发输入并消耗/推进定义；已过期候选返回 None。"""
        ...

    async def get_rest(self) -> time_models.RestState | None:
        """读取当前休息状态；未休息返回 None。"""
        ...

    async def rest(
        self, bed_id: str, minutes: int, now: datetime, call_id: str
    ) -> time_models.RestChange:
        """按 call_id 幂等开始休息或更新预计时长。"""
        ...

    async def leave(self, now: datetime, call_id: str) -> time_models.RestChange:
        """按 call_id 幂等结束休息。"""
        ...
