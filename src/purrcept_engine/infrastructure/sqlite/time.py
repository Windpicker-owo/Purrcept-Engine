"""时钟闹铃、可靠闹铃触发、唯一主体休息状态持久化与 TimeLedger 门面。"""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime
from uuid import uuid4

from pydantic import BaseModel, ValidationError

import purrcept_engine.domain.time.models as time_models
from purrcept_engine.domain.inputs.models import (
    InputContext,
    InputSource,
    InputSubmission,
)
from purrcept_engine.domain.time.models import (
    Alarm,
    AlarmFiring,
    RestChange,
    RestState,
    TimeError,
    validate_aware_datetime,
)
from purrcept_engine.domain.time.scheduling import next_daily_occurrence
from purrcept_engine.errors import StorageError
from purrcept_engine.infrastructure.sqlite.rows import AdmitInput, SqliteSubmit, as_text
from purrcept_engine.serialization import encode
from purrcept_engine.values import JsonObject, encode_json

MAX_ALARMS = 32

SCHEMA = (
    "CREATE TABLE clock_alarms ("
    "id TEXT PRIMARY KEY, "
    "clock_id TEXT NOT NULL, "
    "at_utc REAL NOT NULL, "
    "state TEXT NOT NULL CHECK(state IN ('pending','consumed','cancelled')), "
    "payload_json TEXT NOT NULL)",
    "CREATE INDEX clock_alarms_due ON clock_alarms(clock_id, state, at_utc, id)",
    "CREATE TABLE alarm_firings ("
    "occurrence_id TEXT PRIMARY KEY, "
    "clock_id TEXT NOT NULL, "
    "alarm_id TEXT NOT NULL REFERENCES clock_alarms(id) ON DELETE CASCADE, "
    "input_id TEXT NOT NULL UNIQUE REFERENCES inputs(input_id), "
    "payload_json TEXT NOT NULL)",
    "CREATE TABLE subject_rest ("
    "id INTEGER PRIMARY KEY CHECK(id = 1), "
    "version INTEGER NOT NULL, "
    "payload_json TEXT)",
    "CREATE TABLE rest_changes ("
    "call_id TEXT PRIMARY KEY, "
    "operation TEXT NOT NULL, "
    "payload_json TEXT NOT NULL)",
)


def _decode[Record: BaseModel](value: object, model: type[Record]) -> Record:
    try:
        return model.model_validate_json(as_text(value))
    except ValidationError as error:
        raise StorageError(f"时间账本记录形状损坏：{error}", code="invalid_record") from error


def _alarm_record(row: tuple[object, ...]) -> Alarm:
    alarm = _decode(row[0], Alarm)
    if (
        row[1] != alarm.state
        or row[2] != alarm.at.timestamp()
        or row[3] != alarm.clock_id
        or row[4] != alarm.id
    ):
        raise StorageError("时间账本索引与定义不一致。", code="invalid_record")
    return alarm


def _get_alarm(connection: sqlite3.Connection, clock_id: str, alarm_id: str) -> Alarm | None:
    row: tuple[object, ...] | None = connection.execute(
        "SELECT payload_json, state, at_utc, clock_id, id FROM clock_alarms "
        "WHERE clock_id = ? AND id = ?",
        (clock_id, alarm_id),
    ).fetchone()
    return None if row is None else _alarm_record(row)


def alarms(connection: sqlite3.Connection, clock_id: str) -> tuple[Alarm, ...]:
    """读取指定时钟下全部待响闹铃（上限 32 条）。"""
    rows: list[tuple[object, ...]] = connection.execute(
        "SELECT payload_json, state, at_utc, clock_id, id FROM clock_alarms "
        "WHERE clock_id = ? AND state = 'pending' ORDER BY at_utc, id LIMIT 33",
        (clock_id,),
    ).fetchall()
    if len(rows) > MAX_ALARMS:
        raise StorageError("持久化待闹铃数量超出既定额度。", code="invalid_record")
    return tuple(_alarm_record(row) for row in rows)


def _save_alarm(connection: sqlite3.Connection, alarm: Alarm) -> None:
    connection.execute(
        "INSERT INTO clock_alarms VALUES (?, ?, ?, ?, ?) ON CONFLICT(id) DO UPDATE SET "
        "at_utc = excluded.at_utc, state = excluded.state, payload_json = excluded.payload_json",
        (alarm.id, alarm.clock_id, alarm.at.timestamp(), alarm.state, alarm.model_dump_json()),
    )


def set_alarm(connection: sqlite3.Connection, alarm: Alarm, now: datetime) -> Alarm:
    """校验 32 条上限并保存新闹铃（同定义幂等返回）。"""
    validate_aware_datetime(now)
    if alarm.state != "pending" or alarm.version != 1 or alarm.at <= now:
        raise TimeError("新闹铃须是未来的初始待响定义。", code="invalid_time")
    with connection:
        connection.execute("BEGIN IMMEDIATE")
        owner: tuple[object, ...] | None = connection.execute(
            "SELECT clock_id FROM clock_alarms WHERE id = ?", (alarm.id,)
        ).fetchone()
        if owner is not None and owner != (alarm.clock_id,):
            raise TimeError("闹铃身份已属于另一个时钟。", code="alarm_conflict")
        existing = _get_alarm(connection, alarm.clock_id, alarm.id)
        if existing is not None:
            if existing != alarm:
                raise TimeError("闹铃身份已有不同定义。", code="alarm_conflict")
            return existing
        if len(alarms(connection, alarm.clock_id)) >= MAX_ALARMS:
            raise TimeError("最多32条闹铃待响。", code="alarm_capacity")
        _save_alarm(connection, alarm)
    return alarm


def cancel_alarm(connection: sqlite3.Connection, clock_id: str, alarm_id: str) -> Alarm:
    """取消指定的待响闹铃。"""
    with connection:
        connection.execute("BEGIN IMMEDIATE")
        current = _get_alarm(connection, clock_id, alarm_id)
        if current is None or current.state != "pending":
            raise TimeError("闹铃不存在或已经响完。", code="unknown_alarm")
        cancelled = current.model_copy(
            update={"state": "cancelled", "version": current.version + 1}
        )
        _save_alarm(connection, cancelled)
    return cancelled


def recover_daily(connection: sqlite3.Connection, clock_id: str, now: datetime) -> None:
    """启动恢复时将已过期的每日闹铃推进至下一次未来触发时刻。"""
    validate_aware_datetime(now)
    with connection:
        connection.execute("BEGIN IMMEDIATE")
        for alarm in alarms(connection, clock_id):
            if alarm.repeat == "daily" and alarm.at <= now:
                next_at = next_daily_occurrence(alarm.at, timezone=alarm.timezone, now=now)
                _save_alarm(
                    connection,
                    alarm.model_copy(
                        update={
                            "at": next_at,
                            "occurrence_id": str(uuid4()),
                            "version": alarm.version + 1,
                        }
                    ),
                )


def fire_alarm(
    connection: sqlite3.Connection,
    clock_id: str,
    alarm_id: str,
    occurrence_id: str,
    now: datetime,
    admit: AdmitInput,
) -> AlarmFiring | None:
    """同事务触发到期闹铃、投递唤醒输入并推进每日闹铃或消耗单次闹铃。"""
    validate_aware_datetime(now)
    with connection:
        connection.execute("BEGIN IMMEDIATE")
        row: tuple[object, ...] | None = connection.execute(
            "SELECT payload_json FROM alarm_firings WHERE occurrence_id = ?", (occurrence_id,)
        ).fetchone()
        if row is not None:
            existing = _decode(row[0], AlarmFiring)
            if (existing.clock_id, existing.alarm_id) != (clock_id, alarm_id):
                raise TimeError("闹铃发生身份冲突。", code="alarm_conflict")
            return existing
        current = _get_alarm(connection, clock_id, alarm_id)
        if (
            current is None
            or current.state != "pending"
            or current.occurrence_id != occurrence_id
            or current.at > now
        ):
            return None
        next_at = (
            next_daily_occurrence(current.at, timezone=current.timezone, now=now)
            if current.repeat == "daily"
            else None
        )
        payload: JsonObject = {
            "alarm_id": current.id,
            "at": current.at.isoformat(),
            "timezone": current.timezone,
            "message": current.message,
            "repeat": current.repeat,
            "fired_at": now.isoformat(),
            "late_seconds": max(0.0, (now - current.at).total_seconds()),
        }
        if next_at is not None:
            payload["next_at"] = next_at.isoformat()
        submission = InputSubmission(
            InputSource(clock_id, "clock", clock_id, "clock.alarm.fired", occurrence_id),
            encode_json(payload).decode(),
            now,
            now,
            context=InputContext(minimum_wake=True),
        )
        admitted = admit(connection, submission)
        changed = current.model_copy(
            update={
                "version": current.version + 1,
                "state": "consumed" if next_at is None else "pending",
                **({} if next_at is None else {"at": next_at, "occurrence_id": str(uuid4())}),
            }
        )
        _save_alarm(connection, changed)
        firing = AlarmFiring(
            clock_id=clock_id,
            alarm_id=alarm_id,
            occurrence_id=occurrence_id,
            input_id=admitted.input_id,
            scheduled_at=current.at,
            fired_at=now,
            next_at=next_at,
        )
        connection.execute(
            "INSERT INTO alarm_firings VALUES (?, ?, ?, ?, ?)",
            (occurrence_id, clock_id, alarm_id, admitted.input_id, firing.model_dump_json()),
        )
    return firing


def get_rest(connection: sqlite3.Connection) -> RestState | None:
    """读取主体当前休息状态（未在休息时返回 ``None``）。"""
    row: tuple[object, ...] | None = connection.execute(
        "SELECT payload_json, version FROM subject_rest WHERE id = 1"
    ).fetchone()
    if row is None or row[0] is None:
        return None
    state = _decode(row[0], RestState)
    if row[1] != state.version:
        raise StorageError("休息版本索引与正文不一致。", code="invalid_record")
    return state


def _rest_version(connection: sqlite3.Connection) -> int:
    row: tuple[object, ...] | None = connection.execute(
        "SELECT version FROM subject_rest WHERE id = 1"
    ).fetchone()
    if row is None:
        return 0
    if isinstance(row[0], bool) or not isinstance(row[0], int) or row[0] < 1:
        raise StorageError("休息版本损坏。", code="invalid_record")
    return row[0]


def rest(
    connection: sqlite3.Connection, bed_id: str, minutes: int, now: datetime, call_id: str
) -> RestChange:
    """进入休息或更新预计休息时长（同 ``call_id`` 幂等返回）。"""
    validate_aware_datetime(now)
    with connection:
        connection.execute("BEGIN IMMEDIATE")
        row: tuple[object, ...] | None = connection.execute(
            "SELECT operation, payload_json FROM rest_changes WHERE call_id = ?", (call_id,)
        ).fetchone()
        if row is not None:
            if row[0] != "rest":
                raise TimeError("休息调用身份冲突。", code="rest_conflict")
            existing = _decode(row[1], RestChange)
            if (
                existing.state is None
                or existing.state.bed_id != bed_id
                or existing.state.expected_duration_minutes != minutes
            ):
                raise TimeError("休息调用身份已有不同参数。", code="rest_conflict")
            return existing
        previous = get_rest(connection)
        state = RestState(
            bed_id=bed_id,
            expected_duration_minutes=minutes,
            started_at=previous.started_at if previous is not None else now.astimezone(UTC),
            version=_rest_version(connection) + 1,
            history_compaction_claimed=previous.history_compaction_claimed
            if previous is not None
            else False,
        )
        change = RestChange(
            at=now, state=state, previous=previous, changed=True, updated=previous is not None
        )
        connection.execute(
            "INSERT INTO subject_rest VALUES (1, ?, ?) ON CONFLICT(id) DO UPDATE SET "
            "version = excluded.version, payload_json = excluded.payload_json",
            (state.version, state.model_dump_json()),
        )
        connection.execute(
            "INSERT INTO rest_changes VALUES (?, 'rest', ?)", (call_id, change.model_dump_json())
        )
    return change


def claim_rest_compaction(connection: sqlite3.Connection, expected: RestState) -> bool:
    """原子领取当前睡眠周期唯一一次历史摘要压缩机会。"""
    with connection:
        connection.execute("BEGIN IMMEDIATE")
        current = get_rest(connection)
        if current is None or current != expected or current.history_compaction_claimed:
            return False
        claimed = current.model_copy(
            update={"version": current.version + 1, "history_compaction_claimed": True}
        )
        connection.execute(
            "UPDATE subject_rest SET version = ?, payload_json = ? WHERE id = 1",
            (claimed.version, claimed.model_dump_json()),
        )
    return True


def leave(connection: sqlite3.Connection, now: datetime, call_id: str) -> RestChange:
    """结束休息状态并返回本次变更回执（清醒时仅查询不写入）。"""
    validate_aware_datetime(now)
    with connection:
        connection.execute("BEGIN IMMEDIATE")
        row: tuple[object, ...] | None = connection.execute(
            "SELECT operation, payload_json FROM rest_changes WHERE call_id = ?", (call_id,)
        ).fetchone()
        if row is not None:
            if row[0] != "leave":
                raise TimeError("休息调用身份冲突。", code="rest_conflict")
            return _decode(row[1], RestChange)
        previous = get_rest(connection)
        change = RestChange(at=now, state=None, previous=previous, changed=previous is not None)
        if previous is None:
            return change
        connection.execute(
            "UPDATE subject_rest SET version = version + 1, payload_json = NULL WHERE id = 1"
        )
        connection.execute(
            "INSERT INTO rest_changes VALUES (?, 'leave', ?)", (call_id, change.model_dump_json())
        )
    return change


def initialize(connection: sqlite3.Connection) -> None:
    """校验时钟与休息状态表存在。"""
    for table in ("clock_alarms", "alarm_firings", "subject_rest", "rest_changes"):
        connection.execute(f"SELECT * FROM {table} LIMIT 0")


class TimeLedger:
    """Store 借出的时钟与休息异步账本，实现 ``TimePort`` 契约。"""

    def __init__(self, submit: SqliteSubmit, admit: AdmitInput) -> None:
        self._submit = submit
        self._admit = admit

    async def alarms(self, clock_id: str) -> tuple[time_models.Alarm, ...]:
        """读取指定时钟下的待响闹铃列表。"""
        return await self._submit(
            lambda connection: alarms(connection, clock_id),
            logical_bytes=len(clock_id.encode("utf-8")),
        )

    async def set_alarm(self, alarm: time_models.Alarm, now: datetime) -> time_models.Alarm:
        """持久化新闹铃定义并返回保存后的记录。"""
        return await self._submit(
            lambda connection: set_alarm(connection, alarm, now),
            logical_bytes=len(
                encode((alarm.model_dump(mode="json"), now.isoformat())).encode("utf-8")
            ),
            control=True,
            writing=True,
        )

    async def cancel_alarm(self, clock_id: str, alarm_id: str) -> time_models.Alarm:
        """取消指定待响闹铃。"""
        return await self._submit(
            lambda connection: cancel_alarm(connection, clock_id, alarm_id),
            logical_bytes=len(encode((clock_id, alarm_id)).encode("utf-8")),
            control=True,
            writing=True,
        )

    async def recover_daily(self, clock_id: str, now: datetime) -> None:
        """在启动阶段推进已错过的每日闹铃至未来触发时刻。"""
        await self._submit(
            lambda connection: recover_daily(connection, clock_id, now),
            logical_bytes=len(encode((clock_id, now.isoformat())).encode("utf-8")),
            control=True,
            writing=True,
        )

    async def fire_alarm(
        self, clock_id: str, alarm_id: str, occurrence_id: str, now: datetime
    ) -> time_models.AlarmFiring | None:
        """触发到期闹铃并同事务投递唤醒刺激。"""
        return await self._submit(
            lambda connection: fire_alarm(
                connection, clock_id, alarm_id, occurrence_id, now, self._admit
            ),
            logical_bytes=len(
                encode((clock_id, alarm_id, occurrence_id, now.isoformat())).encode("utf-8")
            ),
            control=True,
            writing=True,
        )

    async def get_rest(self) -> time_models.RestState | None:
        """读取当前主体休息状态。"""
        return await self._submit(get_rest)

    async def rest(
        self, bed_id: str, minutes: int, now: datetime, call_id: str
    ) -> time_models.RestChange:
        """进入或更新休息状态。"""
        return await self._submit(
            lambda connection: rest(connection, bed_id, minutes, now, call_id),
            logical_bytes=len(encode((bed_id, minutes, now.isoformat(), call_id)).encode("utf-8")),
            control=True,
            writing=True,
        )

    async def leave(self, now: datetime, call_id: str) -> time_models.RestChange:
        """结束休息状态。"""
        return await self._submit(
            lambda connection: leave(connection, now, call_id),
            logical_bytes=len(encode((now.isoformat(), call_id)).encode("utf-8")),
            control=True,
            writing=True,
        )
