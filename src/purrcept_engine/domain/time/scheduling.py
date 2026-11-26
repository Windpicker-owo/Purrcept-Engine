"""显式时区解析与闹铃下次触发时刻计算。"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta, tzinfo
from functools import cache
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from purrcept_engine.domain.time.models import (
    TimeError,
    validate_aware_datetime,
)

_TIME_OF_DAY = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)(?::([0-5]\d))?$")


@cache
def resolve_timezone(name: str) -> tzinfo:
    """解析 IANA 时区名称（UTC/GMT 直接返回 UTC），无效时抛出 TimeError。"""
    if name in ("UTC", "GMT"):
        return UTC
    try:
        return ZoneInfo(name)
    except ZoneInfoNotFoundError as error:
        raise TimeError("IANA时区不存在或缺少tzdata。", code="timezone") from error


def parse_alarm_at(value: str, *, timezone: str, now: datetime) -> datetime:
    """解析 HH:MM(:SS) 或 ISO 时间字符串并返回下一次未来触发时刻。"""
    validate_aware_datetime(now)
    if not isinstance(value, str) or not value.strip():
        raise TimeError("闹铃时间不能为空。", code="invalid_time")
    zone = resolve_timezone(timezone)
    current = now.astimezone(zone)
    text = value.strip()
    match = _TIME_OF_DAY.fullmatch(text)
    if match is not None:
        candidate = current.replace(
            hour=int(match[1]), minute=int(match[2]), second=int(match[3] or "0"), microsecond=0
        )
        return candidate + timedelta(days=1) if candidate <= current else candidate
    try:
        candidate = datetime.fromisoformat(
            text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
        )
    except ValueError as error:
        raise TimeError("时间必须为HH:MM、HH:MM:SS或ISO日期时间。", code="invalid_time") from error
    candidate = (
        candidate.replace(tzinfo=zone)
        if candidate.utcoffset() is None
        else candidate.astimezone(zone)
    )
    if candidate <= current:
        raise TimeError("完整日期闹铃必须在未来。", code="invalid_time")
    return candidate


def next_daily_occurrence(at: datetime, *, timezone: str, now: datetime) -> datetime:
    """计算严格晚于 now 的下一次每日同一墙钟时刻。"""
    validate_aware_datetime(at)
    validate_aware_datetime(now)
    zone = resolve_timezone(timezone)
    candidate, current = at.astimezone(zone), now.astimezone(zone)
    if candidate <= current:
        days = max(1, (current.date() - candidate.date()).days)
        candidate += timedelta(days=days)
        if candidate <= current:
            candidate += timedelta(days=1)
    return candidate
