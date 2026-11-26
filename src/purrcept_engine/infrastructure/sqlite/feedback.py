"""前台可靠反馈桥接（迟到调用回执、活动反馈与到期计划）与 FeedbackLedger 门面。"""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime
from typing import cast

from pydantic import ValidationError

import purrcept_engine.domain.evidence.models as evidence_models
import purrcept_engine.domain.execution.models as execution_models
from purrcept_engine.domain.inputs.models import (
    InputContext,
    InputSource,
    InputSubmission,
    MediaAsset,
    MediaReference,
)
from purrcept_engine.domain.subject.feedback_models import FeedbackBridge, FeedbackWork
from purrcept_engine.errors import StorageError
from purrcept_engine.infrastructure.sqlite import activities, evidence, execution
from purrcept_engine.infrastructure.sqlite import media as media_storage
from purrcept_engine.infrastructure.sqlite.rows import (
    AdmitInput,
    SqliteSubmit,
    as_float,
    as_opt_text,
    as_text,
)
from purrcept_engine.serialization import encode

SCHEMA = (
    "CREATE TABLE feedback_deliveries ("
    "kind TEXT NOT NULL, "
    "identity TEXT NOT NULL, "
    "payload_json TEXT NOT NULL, "
    "occurred_at REAL NOT NULL, "
    "media_json TEXT NOT NULL DEFAULT '[]', "
    "input_id TEXT, "
    "PRIMARY KEY(kind, identity))",
    "CREATE INDEX feedback_deliveries_pending ON feedback_deliveries(occurred_at, kind, identity) "
    "WHERE input_id IS NULL",
)


def initialize(connection: sqlite3.Connection) -> None:
    """校验可靠反馈投递表结构存在。"""
    connection.execute(
        "SELECT kind, identity, payload_json, occurred_at, media_json, input_id "
        "FROM feedback_deliveries LIMIT 0"
    )


def _decode_plan(value: object) -> evidence_models.WakeupPlan:
    try:
        return evidence_models.WakeupPlan.model_validate_json(as_text(value))
    except ValidationError as error:
        raise StorageError(f"反馈账本计划记录损坏：{error}", code="invalid_record") from error


def call_material(call: execution_models.CallRecord) -> dict[str, object]:
    """构造单次调用回执版本的事实投影，按引用关联旧版本而非嵌套复制历史。"""
    return {
        "call_id": call.call_id,
        "action_id": call.action_id,
        "sequence": call.sequence,
        "path": call.path,
        "target_id": call.target_id,
        "arguments_json": call.arguments_json,
        "state": call.state,
        "prepared_at": call.prepared_at,
        "started_at": call.started_at,
        "finished_at": call.finished_at,
        "receipt_revision": call.receipt_revision,
        "result_json": call.result_json,
        "error_type": call.error_type,
        "error": call.error,
        "media": call.media,
        "receipt_history_refs": tuple(
            f"call:{item.call_id}:{item.revision}" for item in call.history
        ),
    }


def prepare(connection: sqlite3.Connection, *, now: float, limit: int = 16) -> FeedbackWork:
    """扫描当前待桥接的调用回执、活动反馈、到期计划与未投递 outbox。"""
    calls = execution.pending_call_receipts(connection, limit)
    activity = activities.pending_activity_feedback(connection, limit=limit)
    plan_rows: list[tuple[object, ...]] = connection.execute(
        "SELECT payload_json FROM knowledge_plans p "
        "WHERE p.state = 'pending' AND p.due <= ? "
        "AND NOT EXISTS(SELECT 1 FROM feedback_deliveries d "
        "WHERE d.kind = 'plan' AND d.identity = p.id) "
        "ORDER BY p.due, p.id LIMIT ?",
        (now, limit),
    ).fetchall()
    deliveries = (
        connection.execute(
            "SELECT 1 FROM feedback_deliveries WHERE input_id IS NULL LIMIT 1"
        ).fetchone()
        is not None
    )
    return FeedbackWork(
        calls=calls,
        activity=activity,
        plans=tuple(_decode_plan(row[0]) for row in plan_rows),
        deliveries=deliveries,
    )


def _enqueue_delivery(
    connection: sqlite3.Connection,
    kind: str,
    identity: str,
    payload: str,
    occurred_at: float,
    media: tuple[MediaReference, ...] = (),
) -> None:
    media_json = (
        "[]"
        if not media
        else encode(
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
    )
    connection.execute(
        "INSERT OR IGNORE INTO feedback_deliveries("
        "kind, identity, payload_json, occurred_at, media_json, input_id) "
        "VALUES (?, ?, ?, ?, ?, NULL)",
        (kind, identity, payload, occurred_at, media_json),
    )


def record_human_feedback(
    connection: sqlite3.Connection, snapshot: evidence_models.EvidenceSnapshot
) -> None:
    """在调用方事务中持久化人工审查评价，并直接加入前台可靠投递队列。"""
    if snapshot.kind != "human_feedback":
        raise ValueError("人工反馈入口只接收人工评价证据。")
    evidence.put_evidence_in_transaction(connection, snapshot)
    _enqueue_delivery(
        connection, "human_feedback", snapshot.evidence_id, snapshot.text, snapshot.occurred_at
    )


def _admit_deliveries(
    connection: sqlite3.Connection, admit: AdmitInput, *, now: float, limit: int
) -> FeedbackBridge:
    rows: list[tuple[object, ...]] = connection.execute(
        "SELECT kind, identity, payload_json, occurred_at, media_json "
        "FROM feedback_deliveries WHERE input_id IS NULL "
        "ORDER BY occurred_at, kind, identity LIMIT ?",
        (limit,),
    ).fetchall()
    delivered_ids: list[str] = []
    blocked = False
    for row in rows:
        kind = as_text(row[0])
        identity = as_text(row[1])
        if kind == "plan":
            current = connection.execute(
                "SELECT state FROM knowledge_plans WHERE id = ?", (identity,)
            ).fetchone()
            if current is None or current[0] != "pending":
                connection.execute(
                    "DELETE FROM feedback_deliveries WHERE kind = ? AND identity = ?",
                    (kind, identity),
                )
                continue
        stamp = datetime.fromtimestamp(as_float(row[3]), UTC)
        media_assets: list[MediaAsset] = []
        raw_media: object = json.loads(as_text(row[4]))
        if isinstance(raw_media, list):
            for raw_entry in cast(list[object], raw_media):
                if not isinstance(raw_entry, dict):
                    continue
                entry = cast(dict[str, object], raw_entry)
                mid = as_text(entry.get("media_id"))
                mtype = as_text(entry.get("media_type"))
                mname = as_opt_text(entry.get("name"))
                content = media_storage.read_media(connection, mid)
                if content is None:
                    raise StorageError("反馈媒体缺少权威字节。", code="invalid_record")
                media_assets.append(MediaAsset(content, mtype, mname))
        submission = InputSubmission(
            InputSource("engine.feedback", "engine", kind, kind, identity),
            as_text(row[2]),
            stamp,
            datetime.fromtimestamp(now, UTC),
            media=tuple(media_assets),
            context=InputContext(minimum_wake=True),
        )
        connection.execute("SAVEPOINT feedback_input")
        try:
            admission = admit(connection, submission)
        except StorageError as error:
            connection.execute("ROLLBACK TO feedback_input")
            connection.execute("RELEASE feedback_input")
            if error.code != "input_capacity":
                raise
            blocked = True
            break
        connection.execute("RELEASE feedback_input")
        connection.execute(
            "UPDATE feedback_deliveries SET input_id = ? WHERE kind = ? AND identity = ?",
            (admission.input_id, kind, identity),
        )
        delivered_ids.append(admission.input_id)
    return FeedbackBridge(
        foreground_ids=tuple(delivered_ids),
        changed=bool(delivered_ids),
        blocked=blocked,
    )


def bridge(
    connection: sqlite3.Connection,
    admit: AdmitInput,
    work: FeedbackWork,
    *,
    now: float,
    limit: int = 16,
) -> FeedbackBridge:
    """原子桥接迟到调用回执、活动反馈与到期计划到前台收件箱。

    首版调用回执（``receipt_revision == 1``）已存于 ``calls`` / ``call_results``，
    仅消费待办队标而不重复复制；迟到修订（``receipt_revision > 1``）才保存证据并投递前台。
    """
    with connection:
        connection.execute("BEGIN IMMEDIATE")
        changed = False
        for call in work.calls:
            row = connection.execute(
                "SELECT input_id FROM actions WHERE action_id = ?", (call.action_id,)
            ).fetchone()
            if row is None or call.finished_at is None:
                raise StorageError("真实回执缺少行动或完成时刻。", code="invalid_record")
            if call.receipt_revision > 1:
                identity = f"call:{call.call_id}:{call.receipt_revision}"
                payload = encode(
                    {
                        "source": "actual_call_receipt",
                        "call": call_material(call),
                        "causal_input_id": row[0],
                    }
                )
                evidence.put_evidence_in_transaction(
                    connection,
                    evidence_models.EvidenceSnapshot(
                        evidence_id=identity,
                        version=1,
                        kind="call_receipt",
                        text=payload,
                        source_json=encode(
                            {
                                "call_id": call.call_id,
                                "action_id": call.action_id,
                                "receipt_revision": call.receipt_revision,
                            }
                        ),
                        occurred_at=call.finished_at,
                        media=call.media,
                    ),
                )
                _enqueue_delivery(
                    connection, "late_call", identity, payload, call.finished_at, call.media
                )
            connection.execute(
                "DELETE FROM pending_call_receipts WHERE call_id = ? AND revision = ?",
                (call.call_id, call.receipt_revision),
            )
            changed = True

        for item in work.activity:
            identity = f"activity:{item.feedback_id}"
            payload = encode({"source": "actual_activity_feedback", "feedback": item})
            _enqueue_delivery(connection, "activity", identity, payload, item.occurred_at)
            connection.execute(
                "DELETE FROM pending_activity_feedback WHERE feedback_id = ?", (item.feedback_id,)
            )
            changed = True

        for plan in work.plans:
            _enqueue_delivery(
                connection,
                "plan",
                plan.id,
                encode({"source": "due_plan", "plan": plan.model_dump(mode="json")}),
                plan.due,
            )
            changed = True

        result = _admit_deliveries(connection, admit, now=now, limit=limit)
        return FeedbackBridge(
            foreground_ids=result.foreground_ids,
            changed=changed or result.changed,
            blocked=result.blocked,
        )


def next_plan_at(connection: sqlite3.Connection) -> float | None:
    """返回尚未投递的最近一条待触发唤醒计划的 Unix 到期时间。"""
    row: tuple[object, ...] = connection.execute(
        "SELECT min(p.due) FROM knowledge_plans p "
        "WHERE p.state = 'pending' AND NOT EXISTS("
        "SELECT 1 FROM feedback_deliveries d WHERE d.kind = 'plan' AND d.identity = p.id)"
    ).fetchone()
    return None if row[0] is None else as_float(row[0])


class FeedbackLedger:
    """Store 借出的前台可靠反馈桥接门面，实现 ``FeedbackPort`` 契约。"""

    def __init__(self, submit: SqliteSubmit, admit: AdmitInput) -> None:
        self._submit = submit
        self._admit = admit

    async def bridge(self, *, now: float, limit: int = 16) -> FeedbackBridge:
        """扫描并桥接一批迟到回执、活动反馈与到期计划到前台收件箱。"""
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise ValueError("limit 必须是正整数。")

        def step(connection: sqlite3.Connection) -> FeedbackBridge:
            work = prepare(connection, now=now, limit=limit)
            if not work.available:
                return FeedbackBridge()
            return bridge(connection, self._admit, work, now=now, limit=limit)

        return await self._submit(step, control=True, writing=True)

    async def next_plan_at(self) -> float | None:
        """查询下一次待触发唤醒计划的时间戳（无计划时返回 ``None``）。"""
        return await self._submit(next_plan_at)
