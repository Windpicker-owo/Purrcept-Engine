"""长时后台活动的 6 态生命周期、控制命令与前台可靠反馈持久化。"""

from __future__ import annotations

import sqlite3
from collections.abc import Sequence
from dataclasses import replace

from purrcept_engine.domain.activities.models import (
    TERMINAL_STATES,
    ActivityCommand,
    ActivityFeedback,
    ActivityRecord,
    ActivityState,
    CommandCause,
    CommandKind,
    CommandStatus,
    FeedbackKind,
)
from purrcept_engine.domain.execution.record_validation import validate_json
from purrcept_engine.errors import StorageError
from purrcept_engine.infrastructure.sqlite.rows import (
    as_bool,
    as_float,
    as_int,
    as_opt_float,
    as_opt_text,
    as_text,
)

_STATES: tuple[ActivityState, ...] = (
    "running",
    "paused",
    "completed",
    "ended",
    "failed",
    "interrupted",
)
_COMMANDS: tuple[CommandKind, ...] = ("start", "pause", "resume", "end", "adjust", "extend")
_STATUSES: tuple[CommandStatus, ...] = ("admitted", "accepted", "confirmed", "rejected", "unknown")
_CAUSES: tuple[CommandCause, ...] = ("explicit", "budget", "shutdown")
_FEEDBACKS: tuple[FeedbackKind, ...] = (
    "progress",
    "completed",
    "failed",
    "needs_decision",
    "reconciled",
)

SCHEMA = (
    "CREATE TABLE activities ("
    "activity_id TEXT PRIMARY KEY, "
    "definition TEXT NOT NULL, "
    "goal TEXT NOT NULL, "
    "state TEXT NOT NULL CHECK(state IN "
    "('running','paused','completed','ended','failed','interrupted')), "
    "version INTEGER NOT NULL CHECK(version > 0), "
    "run_generation INTEGER NOT NULL CHECK(run_generation >= 0), "
    "granted_seconds REAL NOT NULL CHECK(granted_seconds > 0), "
    "used_seconds REAL NOT NULL CHECK(used_seconds >= 0), "
    "checkpoint_at REAL, "
    "clock_running INTEGER NOT NULL CHECK(clock_running IN (0,1)), "
    "timing_incomplete INTEGER NOT NULL CHECK(timing_incomplete IN (0,1)), "
    "needs_reconciliation INTEGER NOT NULL CHECK(needs_reconciliation IN (0,1)), "
    "last_command_id TEXT NOT NULL, "
    "work_json TEXT NOT NULL, "
    "progress_json TEXT, "
    "created_at REAL NOT NULL, "
    "updated_at REAL NOT NULL, "
    "control_version INTEGER NOT NULL CHECK(control_version > 0), "
    "options_json TEXT NOT NULL DEFAULT '{}')",
    "CREATE TABLE activity_commands ("
    "command_id TEXT PRIMARY KEY, "
    "activity_id TEXT NOT NULL REFERENCES activities(activity_id) ON DELETE CASCADE, "
    "command TEXT NOT NULL, "
    "definition TEXT, "
    "goal TEXT, "
    "additional_seconds REAL, "
    "reason TEXT, "
    "cause TEXT NOT NULL, "
    "prior_state TEXT NOT NULL, "
    "run_generation INTEGER NOT NULL, "
    "version INTEGER NOT NULL, "
    "status TEXT NOT NULL, "
    "admitted_at REAL NOT NULL, "
    "accepted_at REAL, "
    "confirmed_at REAL, "
    "actual_state TEXT, "
    "applied INTEGER CHECK(applied IN (0,1)), "
    "error_type TEXT, "
    "error TEXT, "
    "options_json TEXT NOT NULL DEFAULT '{}')",
    "CREATE TABLE activity_feedback ("
    "feedback_id TEXT PRIMARY KEY, "
    "activity_id TEXT NOT NULL REFERENCES activities(activity_id) ON DELETE CASCADE, "
    "command_id TEXT, "
    "run_generation INTEGER NOT NULL, "
    "version INTEGER NOT NULL, "
    "kind TEXT NOT NULL, "
    "payload_json TEXT NOT NULL, "
    "occurred_at REAL NOT NULL, "
    "applied INTEGER NOT NULL CHECK(applied IN (0,1)))",
    "CREATE TABLE pending_activity_feedback ("
    "sequence INTEGER PRIMARY KEY AUTOINCREMENT, "
    "feedback_id TEXT UNIQUE NOT NULL REFERENCES activity_feedback(feedback_id) ON DELETE CASCADE)",
)

_ACTIVITY_COLUMNS = (
    "activity_id, definition, goal, state, version, run_generation, granted_seconds, "
    "used_seconds, checkpoint_at, clock_running, timing_incomplete, needs_reconciliation, "
    "last_command_id, work_json, progress_json, created_at, updated_at, control_version, "
    "options_json"
)
_COMMAND_COLUMNS = (
    "command_id, activity_id, command, definition, goal, additional_seconds, reason, cause, "
    "prior_state, run_generation, version, status, admitted_at, accepted_at, confirmed_at, "
    "actual_state, applied, error_type, error, options_json"
)
_FEEDBACK_COLUMNS = (
    "feedback_id, activity_id, command_id, run_generation, version, kind, payload_json, "
    "occurred_at, applied"
)


def _state(value: object) -> ActivityState:
    for state in _STATES:
        if value == state:
            return state
    raise StorageError(f"活动记录生命周期状态无效：{value!r}", code="invalid_record")


def _json(value: object) -> str:
    text = as_text(value)
    try:
        validate_json(text)
    except ValueError as error:
        raise StorageError(f"活动记录 JSON 无效：{error}", code="invalid_record") from error
    return text


def _activity(row: Sequence[object]) -> ActivityRecord:
    record = ActivityRecord(
        as_text(row[0]),
        as_text(row[1]),
        as_text(row[2]),
        _state(row[3]),
        as_int(row[4]),
        as_int(row[5]),
        as_float(row[6]),
        as_float(row[7]),
        as_opt_float(row[8]),
        as_bool(row[9]),
        as_bool(row[10]),
        as_bool(row[11]),
        as_text(row[12]),
        _json(row[13]),
        None if row[14] is None else _json(row[14]),
        as_float(row[15]),
        as_float(row[16]),
        as_int(row[17]),
        _json(row[18]),
    )
    if (
        record.version == 0
        or record.granted_seconds <= 0
        or record.used_seconds < 0
        or not 0 < record.control_version <= record.version
    ):
        raise StorageError("活动版本或运行累计无效。", code="invalid_record")
    return record


def _command(row: Sequence[object]) -> ActivityCommand:
    kind: CommandKind | None = next((k for k in _COMMANDS if row[2] == k), None)
    cause: CommandCause | None = next((c for c in _CAUSES if row[7] == c), None)
    status: CommandStatus | None = next((s for s in _STATUSES if row[11] == s), None)
    if kind is None or cause is None or status is None:
        raise StorageError("活动命令类别或状态无效。", code="invalid_record")
    return ActivityCommand(
        as_text(row[0]),
        as_text(row[1]),
        kind,
        as_opt_text(row[3]),
        as_opt_text(row[4]),
        as_opt_float(row[5]),
        as_opt_text(row[6]),
        cause,
        _state(row[8]),
        as_int(row[9]),
        as_int(row[10]),
        status,
        as_float(row[12]),
        as_opt_float(row[13]),
        as_opt_float(row[14]),
        None if row[15] is None else _state(row[15]),
        None if row[16] is None else as_bool(row[16]),
        as_opt_text(row[17]),
        as_opt_text(row[18]),
        _json(row[19]),
    )


def _feedback(row: Sequence[object]) -> ActivityFeedback:
    kind: FeedbackKind | None = next((k for k in _FEEDBACKS if row[5] == k), None)
    if kind is None:
        raise StorageError("活动反馈类别无效。", code="invalid_record")
    return ActivityFeedback(
        as_text(row[0]),
        as_text(row[1]),
        as_opt_text(row[2]),
        as_int(row[3]),
        as_int(row[4]),
        kind,
        _json(row[6]),
        as_float(row[7]),
        as_bool(row[8]),
    )


def get_activity(connection: sqlite3.Connection, activity_id: str) -> ActivityRecord | None:
    """按身份读取单个活动的当前状态快照。"""
    row: tuple[object, ...] | None = connection.execute(
        f"SELECT {_ACTIVITY_COLUMNS} FROM activities WHERE activity_id = ?",
        (activity_id,),
    ).fetchone()
    return None if row is None else _activity(row)


def activity_records(connection: sqlite3.Connection) -> tuple[ActivityRecord, ...]:
    """读取全部尚未终结（非 completed/ended/failed）的活动记录。"""
    rows: list[tuple[object, ...]] = connection.execute(
        f"SELECT {_ACTIVITY_COLUMNS} FROM activities "
        "WHERE state NOT IN ('completed','ended','failed') "
        "ORDER BY created_at, activity_id"
    ).fetchall()
    return tuple(_activity(row) for row in rows)


def get_activity_command(connection: sqlite3.Connection, command_id: str) -> ActivityCommand | None:
    """按身份读取活动控制命令及其确认状态。"""
    row: tuple[object, ...] | None = connection.execute(
        f"SELECT {_COMMAND_COLUMNS} FROM activity_commands WHERE command_id = ?",
        (command_id,),
    ).fetchone()
    return None if row is None else _command(row)


def get_activity_feedback(
    connection: sqlite3.Connection, feedback_id: str
) -> ActivityFeedback | None:
    """按身份读取驱动上报的活动反馈记录。"""
    row: tuple[object, ...] | None = connection.execute(
        f"SELECT {_FEEDBACK_COLUMNS} FROM activity_feedback WHERE feedback_id = ?",
        (feedback_id,),
    ).fetchone()
    return None if row is None else _feedback(row)


def _command_identity(command: ActivityCommand) -> tuple[object, ...]:
    return (
        command.command_id,
        command.activity_id,
        command.command,
        command.definition,
        command.goal,
        command.additional_seconds,
        command.reason,
        command.cause,
        command.prior_state,
        command.run_generation,
        command.version,
        command.admitted_at,
        command.options_json,
    )


def commit_activity(
    connection: sqlite3.Connection,
    record: ActivityRecord,
    *,
    expected_version: int | None,
    command: ActivityCommand | None = None,
    feedback: ActivityFeedback | None = None,
) -> None:
    """CAS 提交活动状态快照、可选控制命令以及驱动反馈。"""
    validate_json(record.work_json)
    validate_json(record.options_json, arguments=True)
    if command is not None:
        validate_json(command.options_json, arguments=True)
    validate_json(record.progress_json)
    if record.version != (1 if expected_version is None else expected_version + 1):
        raise StorageError("活动提交版本不连续。", code="activity_conflict")
    if command is not None and command.activity_id != record.activity_id:
        raise ValueError("活动命令与提交活动身份不符。")
    if feedback is not None:
        if feedback.activity_id != record.activity_id:
            raise ValueError("活动反馈与提交活动身份不符。")
        validate_json(feedback.payload_json)

    with connection:
        current = get_activity(connection, record.activity_id)
        if (current is None) != (expected_version is None) or (
            current is not None and current.version != expected_version
        ):
            raise StorageError("活动当前版本已改变。", code="activity_conflict")
        if current is not None and (
            record.used_seconds < current.used_seconds
            or record.granted_seconds < current.granted_seconds
            or record.run_generation < current.run_generation
            or (current.state in TERMINAL_STATES and record.state != current.state)
        ):
            raise StorageError("活动累计、代次或终态不能回退。", code="activity_conflict")

        assignments = ", ".join(
            name.strip() + "=excluded." + name.strip() for name in _ACTIVITY_COLUMNS.split(",")[1:]
        )
        connection.execute(
            f"INSERT INTO activities ({_ACTIVITY_COLUMNS}) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
            f"ON CONFLICT(activity_id) DO UPDATE SET {assignments}",
            (
                record.activity_id,
                record.definition,
                record.goal,
                record.state,
                record.version,
                record.run_generation,
                record.granted_seconds,
                record.used_seconds,
                record.checkpoint_at,
                int(record.clock_running),
                int(record.timing_incomplete),
                int(record.needs_reconciliation),
                record.last_command_id,
                record.work_json,
                record.progress_json,
                record.created_at,
                record.updated_at,
                record.control_version,
                record.options_json,
            ),
        )
        if command is not None:
            previous = get_activity_command(connection, command.command_id)
            if previous is not None and _command_identity(previous) != _command_identity(command):
                raise StorageError("活动命令身份被重复用于不同接管。", code="activity_conflict")
            if previous is not None and previous.status in ("confirmed", "rejected"):
                if previous != command:
                    raise StorageError("活动已确认命令不能改写。", code="activity_conflict")
            connection.execute(
                f"INSERT INTO activity_commands ({_COMMAND_COLUMNS}) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(command_id) DO UPDATE SET status=excluded.status, "
                "accepted_at=excluded.accepted_at, confirmed_at=excluded.confirmed_at, "
                "actual_state=excluded.actual_state, applied=excluded.applied, "
                "error_type=excluded.error_type, error=excluded.error",
                (
                    command.command_id,
                    command.activity_id,
                    command.command,
                    command.definition,
                    command.goal,
                    command.additional_seconds,
                    command.reason,
                    command.cause,
                    command.prior_state,
                    command.run_generation,
                    command.version,
                    command.status,
                    command.admitted_at,
                    command.accepted_at,
                    command.confirmed_at,
                    command.actual_state,
                    None if command.applied is None else int(command.applied),
                    command.error_type,
                    command.error,
                    command.options_json,
                ),
            )
        if feedback is not None:
            row: tuple[object, ...] | None = connection.execute(
                f"SELECT {_FEEDBACK_COLUMNS} FROM activity_feedback WHERE feedback_id = ?",
                (feedback.feedback_id,),
            ).fetchone()
            if row is not None and _feedback(row) != feedback:
                raise StorageError("活动反馈身份冲突。", code="activity_conflict")
            if row is None:
                connection.execute(
                    "INSERT INTO activity_feedback VALUES (?,?,?,?,?,?,?,?,?)",
                    (
                        feedback.feedback_id,
                        feedback.activity_id,
                        feedback.command_id,
                        feedback.run_generation,
                        feedback.version,
                        feedback.kind,
                        feedback.payload_json,
                        feedback.occurred_at,
                        int(feedback.applied),
                    ),
                )
                if feedback.kind in ("completed", "failed", "needs_decision"):
                    connection.execute(
                        "INSERT INTO pending_activity_feedback(feedback_id) VALUES (?)",
                        (feedback.feedback_id,),
                    )


def recover_activities(connection: sqlite3.Connection, *, now: float) -> tuple[ActivityRecord, ...]:
    """启动恢复时将仍在运行中的活动记为 interrupted，所有未终结活动标记待核对。"""
    with connection:
        for current in activity_records(connection):
            interrupted = current.clock_running or current.state == "running"
            record = replace(
                current,
                state="interrupted" if interrupted else current.state,
                version=current.version + 1,
                clock_running=False,
                timing_incomplete=current.timing_incomplete or current.clock_running,
                needs_reconciliation=True,
                control_version=current.version + 1,
                updated_at=now,
            )
            connection.execute(
                "UPDATE activities SET state=?, version=?, clock_running=0, "
                "timing_incomplete=?, needs_reconciliation=1, updated_at=?, control_version=? "
                "WHERE activity_id=?",
                (
                    record.state,
                    record.version,
                    int(record.timing_incomplete),
                    now,
                    record.control_version,
                    record.activity_id,
                ),
            )
    return activity_records(connection)


def pending_activity_feedback(
    connection: sqlite3.Connection, *, limit: int = 8
) -> tuple[ActivityFeedback, ...]:
    """读取待交付给前台的未确认活动反馈列表。"""
    if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
        raise ValueError("读取额度必须是正整数。")
    columns = ", ".join("f." + column.strip() for column in _FEEDBACK_COLUMNS.split(","))
    rows: list[tuple[object, ...]] = connection.execute(
        f"SELECT {columns} FROM pending_activity_feedback p "
        "JOIN activity_feedback f ON f.feedback_id = p.feedback_id "
        "ORDER BY p.sequence LIMIT ?",
        (limit,),
    ).fetchall()
    return tuple(_feedback(row) for row in rows)


def acknowledge_activity_feedback(connection: sqlite3.Connection, feedback_id: str) -> None:
    """确认指定活动反馈已完成前台交接。"""
    with connection:
        connection.execute(
            "DELETE FROM pending_activity_feedback WHERE feedback_id = ?", (feedback_id,)
        )
