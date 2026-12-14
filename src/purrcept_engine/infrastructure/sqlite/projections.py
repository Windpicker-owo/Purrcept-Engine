"""WebUI 运行概况与本地对话调试流水只读投影。"""

from __future__ import annotations

import json
import sqlite3
from typing import cast

import purrcept_engine.domain.execution.models as execution_models
from purrcept_engine.errors import StorageError
from purrcept_engine.infrastructure.sqlite import activities, execution
from purrcept_engine.infrastructure.sqlite.rows import as_int, as_opt_text, as_text
from purrcept_engine.values import JsonObject, JsonValue, decode_object


def runtime(connection: sqlite3.Connection) -> JsonObject:
    """读取待处理积压、前台会话状态、近期行动与活跃活动概况。"""
    counts: list[tuple[object, ...]] = connection.execute(
        "SELECT s.stage, count(*), sum(i.logical_bytes) FROM pending_inputs p "
        "JOIN inputs i USING(input_id) JOIN input_processing s USING(input_id) GROUP BY s.stage"
    ).fetchall()
    pending: list[JsonValue] = [
        {"stage": as_text(row[0]), "count": as_int(row[1]), "logical_bytes": as_int(row[2])}
        for row in counts
    ]
    row = connection.execute(
        "SELECT version, active_turn FROM subject_sessions WHERE scope = 'foreground'"
    ).fetchone()
    sessions: list[JsonValue] = [
        {
            "scope": "foreground",
            "version": 0 if row is None else as_int(row[0]),
            "active_turn": None if row is None else as_opt_text(row[1]),
        }
    ]
    action_rows: list[tuple[object, ...]] = connection.execute(
        "SELECT action_id FROM actions ORDER BY created_at DESC, action_id DESC LIMIT 12"
    ).fetchall()
    recent: list[JsonValue] = []
    for arow in action_rows:
        action = execution.get_action(connection, as_text(arow[0]))
        if action is None:
            raise StorageError("行动概况关联损坏。", code="invalid_record")
        recent.append(action_projection(action))
    active: list[JsonValue] = []
    for activity in activities.activity_records(connection):
        command = activities.get_activity_command(connection, activity.last_command_id)
        active.append(
            {
                "activity_id": activity.activity_id,
                "definition": activity.definition,
                "goal": activity.goal,
                "state": activity.state,
                "version": activity.version,
                "run_generation": activity.run_generation,
                "remaining_seconds": activity.remaining_seconds,
                "budget_basis": "committed_checkpoint",
                "needs_reconciliation": activity.needs_reconciliation,
                "timing_incomplete": activity.timing_incomplete,
                "last_command_id": activity.last_command_id,
                "progress_preview": _preview(activity.progress_json),
                "last_command": None
                if command is None
                else {
                    "command_id": command.command_id,
                    "command": command.command,
                    "status": command.status,
                    "actual_state": command.actual_state,
                    "applied": command.applied,
                    "error": _preview(command.error),
                },
            }
        )
    return {
        "pending_inputs": pending,
        "sessions": sessions,
        "recent_actions": recent,
        "activities": active,
    }


def chat_feed(connection: sqlite3.Connection, *, limit: int = 40) -> JsonObject:
    """读取最近的用户刺激与主体回复/能力行动流水，供 Web 对话调试台展示。"""
    bounded = max(1, min(limit, 80))
    input_rows: list[tuple[object, ...]] = connection.execute(
        "SELECT i.input_id, i.adapter_id, i.conversation_id, i.display_name, i.text, "
        # 处理结束后 stage 只表示结果。保留来源声明的唤醒信号，无需把完整上下文传给网页。
        "i.occurred_at, i.received_at, p.stage, p.reason, i.event_kind, "
        "(json_extract(i.context_json, '$.minimum_wake') OR "
        "json_extract(i.context_json, '$.interrupt_generation') OR "
        "json_extract(i.context_json, '$.speech_started')), peer.disposition "
        "FROM inputs i LEFT JOIN input_processing p USING(input_id) "
        "LEFT JOIN peer_inputs peer USING(input_id) "
        "ORDER BY i.rowid DESC LIMIT ?",
        (bounded,),
    ).fetchall()
    input_rows.reverse()

    turn_by_input: dict[str, str] = {}
    for row in input_rows:
        iid = as_text(row[0])
        turn_row = connection.execute(
            "SELECT t.turn_id FROM turn_inputs ti JOIN subject_turns t USING(turn_id) "
            "WHERE ti.input_id = ? AND t.scope = 'foreground' "
            "ORDER BY t.started_at DESC LIMIT 1",
            (iid,),
        ).fetchone()
        if turn_row is not None and isinstance(turn_row[0], str):
            turn_by_input[iid] = turn_row[0]

    inputs_out: list[JsonValue] = [
        {
            "input_id": as_text(row[0]),
            "adapter_id": as_text(row[1]),
            "conversation_id": as_text(row[2]),
            "display_name": as_opt_text(row[3]),
            "text": as_text(row[4]),
            "occurred_at": as_text(row[5]),
            "received_at": as_text(row[6]),
            "stage": as_opt_text(row[7]) or "unknown",
            "reason": as_opt_text(row[8]),
            "event_kind": as_text(row[9]),
            "minimum_wake": row[10] == 1,
            "disposition": as_opt_text(row[11]),
            "turn_id": turn_by_input.get(as_text(row[0])),
        }
        for row in input_rows
    ]

    action_rows: list[tuple[object, ...]] = connection.execute(
        "SELECT action_id FROM actions ORDER BY created_at DESC, action_id DESC LIMIT ?",
        (bounded,),
    ).fetchall()
    action_rows.reverse()
    actions_out: list[JsonValue] = []
    for (raw_aid,) in action_rows:
        action = execution.get_action(connection, as_text(raw_aid))
        if action is None:
            continue
        replies: list[JsonValue] = []
        calls_summary: list[JsonValue] = []
        for call in action.calls:
            reply_info = _extract_reply(call)
            if reply_info is not None:
                replies.append(reply_info)
            calls_summary.append(
                {
                    "call_id": call.call_id,
                    "path": call.path,
                    "state": call.state,
                    "error": _preview(call.error),
                }
            )
        actions_out.append(
            {
                "action_id": action.action_id,
                "input_id": action.input_id,
                "turn_id": None if action.input_id is None else turn_by_input.get(action.input_id),
                "state": action.state,
                "created_at": action.created_at,
                "finished_at": action.finished_at,
                "error": _preview(action.error),
                "replies": replies,
                "calls": calls_summary,
            }
        )
    return {"inputs": inputs_out, "actions": actions_out}


def _extract_reply(call: execution_models.CallRecord) -> JsonObject | None:
    if call.state != "confirmed":
        return None
    target = call.target_id.rsplit(":", 1)[-1]
    operation = call.path.rsplit(".", 1)[-1]
    if (target, operation) == ("console", "output"):
        channel = "console"
    elif (target, operation) == ("microphone", "speak"):
        playback = cast(JsonValue, json.loads(call.result_json)) if call.result_json else None
        if not isinstance(playback, dict) or playback.get("completed") is not True:
            return None
        channel = "voice"
    elif (target, operation) == ("qq", "send"):
        channel = "qq"
    elif (target, operation) == ("chat", "send"):
        channel = "phone"
    else:
        return None
    text = decode_object(call.arguments_json.encode()).get("text")
    if not isinstance(text, str) or not text.strip():
        return None
    return {
        "call_id": call.call_id,
        "channel": channel,
        "path": call.path,
        "state": call.state,
        "text": text[:4000],
        "truncated": len(text) > 4000,
    }


def action_projection(action: execution_models.ActionRecord) -> JsonObject:
    """将行动及其逐次调用转换为带截断预览的轻量 JSON 投影。"""
    return {
        "action_id": action.action_id,
        "state": action.state,
        "created_at": action.created_at,
        "finished_at": action.finished_at,
        "error": _preview(action.error),
        "calls": [
            {
                "call_id": call.call_id,
                "path": call.path,
                "state": call.state,
                "receipt_revision": call.receipt_revision,
                "started_at": call.started_at,
                "finished_at": call.finished_at,
                "error_type": call.error_type,
                "error": _preview(call.error),
                "result": _preview(call.result_json),
                "media_count": len(call.media),
            }
            for call in action.calls
        ],
    }


def _preview(value: str | None) -> JsonObject | None:
    if value is None:
        return None
    return {"text": value[:512], "truncated": len(value) > 512, "original_chars": len(value)}
