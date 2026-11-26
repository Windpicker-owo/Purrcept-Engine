"""行动意图、逐次能力调用回执持久化与 WebUI 行动时间线只读查询。"""

from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Sequence
from dataclasses import replace
from typing import cast

from purrcept_engine.domain.execution.models import (
    ActionOutcome,
    ActionRecord,
    CallOutcome,
    CallRecord,
    CallResultRecord,
)
from purrcept_engine.domain.execution.record_validation import validate_json
from purrcept_engine.domain.inputs.models import MediaReference
from purrcept_engine.errors import StorageError
from purrcept_engine.infrastructure.sqlite.rows import as_float, as_int, as_opt_text, as_text
from purrcept_engine.serialization import encode
from purrcept_engine.values import JsonObject, JsonValue

SCHEMA = (
    "CREATE TABLE actions ("
    "action_id TEXT PRIMARY KEY, "
    "catalog_version TEXT NOT NULL, "
    "source TEXT NOT NULL, "
    "state TEXT NOT NULL CHECK(state IN ('running','completed','failed','timed_out','cancelled')), "
    "created_at REAL NOT NULL, "
    "finished_at REAL, "
    "output TEXT NOT NULL DEFAULT '', "
    "result_json TEXT, "
    "error TEXT, "
    "input_id TEXT)",
    "CREATE INDEX actions_input ON actions(input_id, created_at)",
    "CREATE INDEX actions_created ON actions(created_at DESC, action_id DESC)",
    "CREATE TABLE calls ("
    "call_id TEXT PRIMARY KEY, "
    "action_id TEXT NOT NULL REFERENCES actions(action_id) ON DELETE CASCADE, "
    "sequence INTEGER NOT NULL CHECK(sequence >= 0), "
    "path TEXT NOT NULL, "
    "target_id TEXT NOT NULL, "
    "arguments_json TEXT NOT NULL, "
    "state TEXT NOT NULL CHECK(state IN "
    "('prepared','started','confirmed','failed','unknown','not_started')), "
    "prepared_at REAL NOT NULL, "
    "started_at REAL, "
    "receipt_revision INTEGER NOT NULL DEFAULT 0 CHECK(receipt_revision >= 0), "
    "UNIQUE(action_id, sequence))",
    "CREATE TABLE call_results ("
    "call_id TEXT NOT NULL REFERENCES calls(call_id) ON DELETE CASCADE, "
    "revision INTEGER NOT NULL CHECK(revision > 0), "
    "state TEXT NOT NULL CHECK(state IN ('confirmed','failed','unknown','not_started')), "
    "finished_at REAL NOT NULL, "
    "result_json TEXT, "
    "error_type TEXT, "
    "error TEXT, "
    "media_json TEXT NOT NULL DEFAULT '[]', "
    "PRIMARY KEY(call_id, revision))",
    "CREATE TABLE pending_call_receipts ("
    "sequence INTEGER PRIMARY KEY AUTOINCREMENT, "
    "call_id TEXT NOT NULL, "
    "revision INTEGER NOT NULL, "
    "UNIQUE(call_id, revision), "
    "FOREIGN KEY(call_id, revision) REFERENCES call_results(call_id, revision) ON DELETE CASCADE)",
)

_CALL_COLUMNS = (
    "call_id, action_id, sequence, path, target_id, arguments_json, state, prepared_at, "
    "started_at, receipt_revision"
)
_RESULT_COLUMNS = (
    "call_id, revision, state, finished_at, result_json, error_type, error, media_json"
)
_ACTION_COLUMNS = (
    "action_id, catalog_version, source, state, created_at, finished_at, output, "
    "result_json, error, input_id"
)


def _json(value: object, *, arguments: bool = False) -> str | None:
    text = as_opt_text(value)
    try:
        validate_json(text, arguments=arguments)
    except ValueError as error:
        raise StorageError(f"执行记录 JSON 无效：{error}", code="invalid_record") from error
    return text


def _encode_media_refs(media: tuple[MediaReference, ...]) -> str:
    if not media:
        return "[]"
    return encode(
        [
            {
                "media_id": item.media_id,
                "media_type": item.media_type,
                "byte_length": item.byte_length,
                "name": item.name,
            }
            for item in media
        ]
    )


def _decode_media_refs(raw: object) -> tuple[MediaReference, ...]:
    text = as_text(raw)
    if text == "[]":
        return ()
    try:
        items: object = json.loads(text)
    except ValueError as error:
        raise StorageError(f"调用回执媒体引用损坏：{error}", code="invalid_record") from error
    if not isinstance(items, list):
        raise StorageError("调用回执媒体引用必须是数组。", code="invalid_record")
    result: list[MediaReference] = []
    for raw_item in cast(list[object], items):
        if not isinstance(raw_item, dict):
            raise StorageError("调用回执媒体条目格式损坏。", code="invalid_record")
        item = cast(dict[str, object], raw_item)
        result.append(
            MediaReference(
                as_text(item.get("media_id")),
                as_text(item.get("media_type")),
                as_int(item.get("byte_length")),
                as_opt_text(item.get("name")),
            )
        )
    return tuple(result)


def _result(row: Sequence[object]) -> CallResultRecord:
    state = row[2]
    if state not in ("confirmed", "failed", "unknown", "not_started"):
        raise StorageError("调用回执状态无效。", code="invalid_record")
    revision = as_int(row[1], minimum=1)
    return CallResultRecord(
        as_text(row[0]),
        revision,
        state,
        as_float(row[3]),
        _json(row[4]),
        as_opt_text(row[5]),
        as_opt_text(row[6]),
        _decode_media_refs(row[7]),
    )


def _call(connection: sqlite3.Connection, row: Sequence[object]) -> CallRecord:
    call_id = as_text(row[0])
    state = row[6]
    if state not in ("prepared", "started", "confirmed", "failed", "unknown", "not_started"):
        raise StorageError("调用派发状态无效。", code="invalid_record")
    current_revision = as_int(row[9])
    result_rows: list[tuple[object, ...]] = connection.execute(
        f"SELECT {_RESULT_COLUMNS} FROM call_results WHERE call_id = ? ORDER BY revision",
        (call_id,),
    ).fetchall()
    history = tuple(_result(item) for item in result_rows)
    if len(history) != current_revision or any(
        item.revision != index for index, item in enumerate(history, 1)
    ):
        raise StorageError("调用回执历史与版本指针不一致。", code="invalid_record")
    if history and history[-1].state != state:
        raise StorageError("调用状态与最新回执不一致。", code="invalid_record")
    if not history and state not in ("prepared", "started"):
        raise StorageError("终态调用缺少真实回执。", code="invalid_record")
    latest = history[-1] if history else None
    started_at = None if row[8] is None else as_float(row[8])
    if (state == "prepared" and started_at is not None) or (
        state in ("started", "confirmed", "unknown") and started_at is None
    ):
        raise StorageError("调用状态与持久启动门槛不一致。", code="invalid_record")
    arguments = _json(row[5], arguments=True)
    assert arguments is not None
    return CallRecord(
        call_id,
        as_text(row[1]),
        as_int(row[2]),
        as_text(row[3]),
        as_text(row[4]),
        arguments,
        latest.state if latest else state,
        as_float(row[7]),
        started_at,
        latest.finished_at if latest else None,
        current_revision,
        latest.result_json if latest else None,
        latest.error_type if latest else None,
        latest.error if latest else None,
        history,
        latest.media if latest else (),
    )


def _get_call(connection: sqlite3.Connection, call_id: str) -> CallRecord:
    row: tuple[object, ...] | None = connection.execute(
        f"SELECT {_CALL_COLUMNS} FROM calls WHERE call_id = ?", (call_id,)
    ).fetchone()
    if row is None:
        raise StorageError("调用身份不存在。", code="call_missing")
    return _call(connection, row)


def begin_action(
    connection: sqlite3.Connection,
    action_id: str,
    catalog_version: str,
    source: str,
    input_id: str | None = None,
) -> None:
    """在行动启动前持久化行动源码、目录版本与关联输入（相同内容幂等）。"""
    with connection:
        connection.execute("BEGIN IMMEDIATE")
        row: tuple[object, ...] | None = connection.execute(
            "SELECT catalog_version, source, input_id FROM actions WHERE action_id = ?",
            (action_id,),
        ).fetchone()
        if row is not None:
            if row != (catalog_version, source, input_id):
                raise StorageError("行动身份与既有意图冲突。", code="action_conflict")
            return
        connection.execute(
            "INSERT INTO actions(action_id, catalog_version, source, state, created_at, input_id) "
            "VALUES (?, ?, ?, 'running', ?, ?)",
            (action_id, catalog_version, source, time.time(), input_id),
        )


def begin_call(
    connection: sqlite3.Connection,
    call_id: str,
    action_id: str,
    sequence: int,
    path: str,
    target_id: str,
    arguments_json: str,
) -> None:
    """在能力调用派发前记录准备意图与严格 JSON 参数。"""
    with connection:
        connection.execute("BEGIN IMMEDIATE")
        existing: tuple[object, ...] | None = connection.execute(
            "SELECT action_id, sequence, path, target_id, arguments_json "
            "FROM calls WHERE call_id = ?",
            (call_id,),
        ).fetchone()
        facts = (action_id, sequence, path, target_id, arguments_json)
        if existing is not None:
            if existing != facts:
                raise StorageError("调用身份与既有派发意图冲突。", code="call_conflict")
            return
        action: tuple[object, ...] | None = connection.execute(
            "SELECT state FROM actions WHERE action_id = ?", (action_id,)
        ).fetchone()
        if action != ("running",):
            raise StorageError("行动不接受新的调用。", code="action_inactive")
        occupied: tuple[object, ...] | None = connection.execute(
            "SELECT 1 FROM calls WHERE action_id = ? AND sequence = ?", (action_id, sequence)
        ).fetchone()
        if occupied is not None:
            raise StorageError("行动调用顺序身份已存在。", code="call_conflict")
        connection.execute(
            "INSERT INTO calls(call_id, action_id, sequence, path, target_id, arguments_json, "
            "state, prepared_at) VALUES (?, ?, ?, ?, ?, ?, 'prepared', ?)",
            (call_id, *facts, time.time()),
        )


def mark_call_started(connection: sqlite3.Connection, call_id: str) -> None:
    """将处于 prepared 状态的调用推进为 started，保证单次派发门槛。"""
    with connection:
        connection.execute("BEGIN IMMEDIATE")
        call = _get_call(connection, call_id)
        action: tuple[object, ...] | None = connection.execute(
            "SELECT state FROM actions WHERE action_id = ?", (call.action_id,)
        ).fetchone()
        if call.state != "prepared" or action != ("running",):
            raise StorageError("调用已失去启动资格。", code="call_inactive")
        connection.execute(
            "UPDATE calls SET state='started', started_at=? WHERE call_id=?",
            (time.time(), call_id),
        )


def record_call_result(
    connection: sqlite3.Connection,
    call_id: str,
    state: CallOutcome,
    result_json: str | None,
    error_type: str | None,
    error: str | None,
    media: tuple[MediaReference, ...] = (),
) -> CallRecord:
    """追加不可变调用回执版本并写入待桥接队列。"""
    with connection:
        connection.execute("BEGIN IMMEDIATE")
        call = _get_call(connection, call_id)
        facts = (state, result_json, error_type, error, media)
        if call.receipt_revision:
            if (call.state, call.result_json, call.error_type, call.error, call.media) == facts:
                return call
            if call.state != "unknown" or state not in ("confirmed", "failed", "unknown"):
                raise StorageError("已保存的真实回执不能被覆盖。", code="receipt_conflict")
        elif state in ("confirmed", "unknown") and call.state != "started":
            raise StorageError("未通过启动门槛的调用没有外界效果。", code="call_inactive")
        revision = call.receipt_revision + 1
        connection.execute(
            "INSERT INTO call_results(call_id, revision, state, finished_at, result_json, "
            "error_type, error, media_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                call_id,
                revision,
                state,
                time.time(),
                result_json,
                error_type,
                error,
                _encode_media_refs(media),
            ),
        )
        connection.execute(
            "UPDATE calls SET state=?, receipt_revision=? WHERE call_id=?",
            (state, revision, call_id),
        )
        connection.execute(
            "INSERT INTO pending_call_receipts(call_id, revision) VALUES (?, ?)",
            (call_id, revision),
        )
        return _get_call(connection, call_id)


def finish_action(
    connection: sqlite3.Connection,
    action_id: str,
    state: ActionOutcome,
    result_json: str | None,
    output: str,
    error: str | None,
) -> None:
    """记录行动终态、标准输出与错误信息，保持已有逐次调用回执不变。"""
    with connection:
        connection.execute("BEGIN IMMEDIATE")
        row: tuple[object, ...] | None = connection.execute(
            "SELECT state, result_json, output, error FROM actions WHERE action_id=?", (action_id,)
        ).fetchone()
        if row is None:
            raise StorageError("行动身份不存在。", code="action_missing")
        if row[0] != "running":
            if row != (state, result_json, output, error):
                raise StorageError("行动结束结果不能被覆盖。", code="action_conflict")
            return
        connection.execute(
            "UPDATE actions SET state=?, finished_at=?, result_json=?, output=?, error=? "
            "WHERE action_id=?",
            (state, time.time(), result_json, output, error, action_id),
        )


def get_action(connection: sqlite3.Connection, action_id: str) -> ActionRecord | None:
    """在一致性读快照中读取完整行动记录及其所有调用回执历史。"""
    with connection:
        connection.execute("BEGIN")
        return get_action_in_transaction(connection, action_id)


def get_action_in_transaction(
    connection: sqlite3.Connection, action_id: str
) -> ActionRecord | None:
    """在调用方已开启的事务中读取完整行动记录。"""
    if not connection.in_transaction:
        raise RuntimeError("行动快照读取需要调用者持有事务。")
    row: tuple[object, ...] | None = connection.execute(
        f"SELECT {_ACTION_COLUMNS} FROM actions WHERE action_id=?", (action_id,)
    ).fetchone()
    if row is None:
        return None
    state = row[3]
    if state not in ("running", "completed", "failed", "timed_out", "cancelled"):
        raise StorageError("行动状态无效。", code="invalid_record")
    call_rows: list[tuple[object, ...]] = connection.execute(
        f"SELECT {_CALL_COLUMNS} FROM calls WHERE action_id=? ORDER BY sequence", (action_id,)
    ).fetchall()
    return ActionRecord(
        as_text(row[0]),
        as_text(row[1]),
        as_text(row[2]),
        state,
        as_float(row[4]),
        None if row[5] is None else as_float(row[5]),
        as_text(row[6]),
        _json(row[7]),
        as_opt_text(row[8]),
        tuple(_call(connection, item) for item in call_rows),
        as_opt_text(row[9]),
    )


def get_call_revision(
    connection: sqlite3.Connection, call_id: str, revision: int
) -> tuple[CallRecord, str | None] | None:
    """按调用身份与确切回执版本号返回冻结的 ``(CallRecord, causal_input_id)``。"""
    row: tuple[object, ...] | None = connection.execute(
        f"SELECT {_CALL_COLUMNS} FROM calls WHERE call_id = ?", (call_id,)
    ).fetchone()
    if row is None:
        return None
    call = _call(connection, row)
    if revision < 1 or revision > call.receipt_revision:
        return None
    result = call.history[revision - 1]
    action_row: tuple[object, ...] | None = connection.execute(
        "SELECT input_id FROM actions WHERE action_id = ?", (call.action_id,)
    ).fetchone()
    causal_input_id = None if action_row is None else as_opt_text(action_row[0])
    frozen = replace(
        call,
        state=result.state,
        finished_at=result.finished_at,
        receipt_revision=revision,
        result_json=result.result_json,
        error_type=result.error_type,
        error=result.error,
        history=call.history[:revision],
        media=result.media,
    )
    return frozen, causal_input_id


def pending_call_receipts(connection: sqlite3.Connection, limit: int) -> tuple[CallRecord, ...]:
    """按入队顺序读取待桥接交付的调用回执版本（读取本身不消费队列）。"""
    with connection:
        connection.execute("BEGIN")
        identities: list[tuple[object, ...]] = connection.execute(
            "SELECT call_id, revision FROM pending_call_receipts ORDER BY sequence LIMIT ?",
            (limit,),
        ).fetchall()
        records: list[CallRecord] = []
        for identity in identities:
            call = _get_call(connection, as_text(identity[0]))
            revision = as_int(identity[1], minimum=1)
            if revision > call.receipt_revision:
                raise StorageError("待办引用无效回执版本。", code="invalid_record")
            result = call.history[revision - 1]
            records.append(
                replace(
                    call,
                    state=result.state,
                    finished_at=result.finished_at,
                    receipt_revision=revision,
                    result_json=result.result_json,
                    error_type=result.error_type,
                    error=result.error,
                    history=call.history[:revision],
                    media=result.media,
                )
            )
        return tuple(records)


def list_actions(
    connection: sqlite3.Connection,
    *,
    before: str | None = None,
    limit: int = 20,
) -> JsonObject:
    """分页列出最近行动摘要与关联触发刺激，供 WebUI 行动时间线只读展示。"""
    bounded = max(1, min(limit, 100))
    anchor: tuple[float, str] | None = None
    if before is not None:
        row: tuple[object, ...] | None = connection.execute(
            "SELECT created_at, action_id FROM actions WHERE action_id = ?", (before,)
        ).fetchone()
        if row is not None:
            anchor = (as_float(row[0]), as_text(row[1]))

    if anchor is None:
        action_rows: list[tuple[object, ...]] = connection.execute(
            "SELECT action_id FROM actions ORDER BY created_at DESC, action_id DESC LIMIT ?",
            (bounded + 1,),
        ).fetchall()
    else:
        action_rows = connection.execute(
            "SELECT action_id FROM actions "
            "WHERE created_at < ? OR (created_at = ? AND action_id < ?) "
            "ORDER BY created_at DESC, action_id DESC LIMIT ?",
            (anchor[0], anchor[0], anchor[1], bounded + 1),
        ).fetchall()

    has_more = len(action_rows) > bounded
    selected = action_rows[:bounded]
    items: list[JsonValue] = []
    next_before: str | None = None
    for (raw_id,) in selected:
        action_id = as_text(raw_id)
        action = get_action(connection, action_id)
        if action is None:
            continue
        next_before = action_id
        trigger = _trigger_preview(connection, action.input_id)
        items.append(
            {
                "action_id": action.action_id,
                "state": action.state,
                "created_at": action.created_at,
                "finished_at": action.finished_at,
                "input_id": action.input_id,
                "trigger": trigger,
                "source_preview": action.source[:240],
                "output_preview": action.output[:240],
                "error": action.error,
                "call_count": len(action.calls),
                "calls": [
                    {
                        "call_id": c.call_id,
                        "path": c.path,
                        "state": c.state,
                        "receipt_revision": c.receipt_revision,
                        "error_type": c.error_type,
                        "error": c.error,
                    }
                    for c in action.calls
                ],
            }
        )
    return {
        "items": items,
        "has_more": has_more,
        "next_before": next_before if has_more else None,
    }


def get_action_detail(connection: sqlite3.Connection, action_id: str) -> JsonObject | None:
    """读取单次行动的完整代码、stdout、触发刺激批次与全部调用回执详情。"""
    with connection:
        connection.execute("BEGIN")
        action = get_action_in_transaction(connection, action_id)
        if action is None:
            return None
        triggers = _turn_stimuli(connection, action.input_id)
        return {
            "action_id": action.action_id,
            "catalog_version": action.catalog_version,
            "state": action.state,
            "created_at": action.created_at,
            "finished_at": action.finished_at,
            "input_id": action.input_id,
            "source": action.source,
            "output": action.output,
            "result_json": action.result_json,
            "error": action.error,
            "triggers": triggers,
            "calls": [
                {
                    "call_id": c.call_id,
                    "sequence": c.sequence,
                    "path": c.path,
                    "target_id": c.target_id,
                    "arguments_json": c.arguments_json,
                    "state": c.state,
                    "prepared_at": c.prepared_at,
                    "started_at": c.started_at,
                    "finished_at": c.finished_at,
                    "receipt_revision": c.receipt_revision,
                    "result_json": c.result_json,
                    "error_type": c.error_type,
                    "error": c.error,
                    "media": [
                        {
                            "media_id": m.media_id,
                            "media_type": m.media_type,
                            "byte_length": m.byte_length,
                            "name": m.name,
                        }
                        for m in c.media
                    ],
                    "history": [
                        {
                            "revision": h.revision,
                            "state": h.state,
                            "finished_at": h.finished_at,
                            "result_json": h.result_json,
                            "error_type": h.error_type,
                            "error": h.error,
                        }
                        for h in c.history
                    ],
                }
                for c in action.calls
            ],
        }


def _trigger_preview(connection: sqlite3.Connection, input_id: str | None) -> JsonObject | None:
    if input_id is None:
        return None
    row: tuple[object, ...] | None = connection.execute(
        "SELECT input_id, adapter_id, display_name, text, occurred_at FROM inputs WHERE input_id=?",
        (input_id,),
    ).fetchone()
    if row is None:
        return None
    text = as_text(row[3])
    return {
        "input_id": as_text(row[0]),
        "adapter_id": as_text(row[1]),
        "display_name": as_opt_text(row[2]),
        "text_preview": text[:200],
        "occurred_at": as_text(row[4]),
    }


def _turn_stimuli(connection: sqlite3.Connection, input_id: str | None) -> list[JsonValue]:
    if input_id is None:
        return []
    turn_row: tuple[object, ...] | None = connection.execute(
        "SELECT ti.turn_id FROM turn_inputs ti JOIN subject_turns t USING(turn_id) "
        "WHERE ti.input_id=? ORDER BY t.started_at DESC LIMIT 1",
        (input_id,),
    ).fetchone()
    if turn_row is not None:
        rows: list[tuple[object, ...]] = connection.execute(
            "SELECT i.input_id, i.adapter_id, i.conversation_id, i.display_name, i.text, "
            "i.occurred_at FROM turn_inputs ti JOIN inputs i USING(input_id) "
            "WHERE ti.turn_id=? ORDER BY ti.ordinal",
            (turn_row[0],),
        ).fetchall()
    else:
        rows = connection.execute(
            "SELECT input_id, adapter_id, conversation_id, display_name, text, occurred_at "
            "FROM inputs WHERE input_id=?",
            (input_id,),
        ).fetchall()
    return [
        {
            "input_id": as_text(r[0]),
            "adapter_id": as_text(r[1]),
            "conversation_id": as_text(r[2]),
            "display_name": as_opt_text(r[3]),
            "text": as_text(r[4]),
            "occurred_at": as_text(r[5]),
        }
        for r in rows
    ]


def initialize(connection: sqlite3.Connection) -> None:
    """核验执行账本表结构，并将上次宿主异常退出时在途的行动和调用记为中断。"""
    connection.execute(f"SELECT {_ACTION_COLUMNS} FROM actions LIMIT 0")
    connection.execute(f"SELECT {_CALL_COLUMNS} FROM calls LIMIT 0")
    connection.execute(f"SELECT {_RESULT_COLUMNS} FROM call_results LIMIT 0")
    connection.execute("SELECT sequence, call_id, revision FROM pending_call_receipts LIMIT 0")
    interrupted: list[tuple[object, ...]] = connection.execute(
        "SELECT call_id, state FROM calls WHERE state IN ('prepared','started') "
        "ORDER BY prepared_at"
    ).fetchall()
    now = time.time()
    for row in interrupted:
        call = _get_call(connection, as_text(row[0]))
        state: CallOutcome = "not_started" if call.state == "prepared" else "unknown"
        connection.execute(
            "INSERT INTO call_results(call_id, revision, state, finished_at, "
            "error_type, error, media_json) VALUES (?, 1, ?, ?, 'host_interrupted', "
            "'宿主结束前未取得回执', '[]')",
            (call.call_id, state, now),
        )
        connection.execute(
            "UPDATE calls SET state=?, receipt_revision=1 WHERE call_id=?",
            (state, call.call_id),
        )
        connection.execute(
            "INSERT INTO pending_call_receipts(call_id, revision) VALUES (?, 1)",
            (call.call_id,),
        )
    connection.execute(
        "UPDATE actions SET state='failed', finished_at=?, error='host_interrupted' "
        "WHERE state='running'",
        (now,),
    )
