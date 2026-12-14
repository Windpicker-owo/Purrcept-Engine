"""精简原文证据存储、无状态分页游标、唤醒计划与 EvidenceLedger 门面。

规范事实（inputs / actions / calls / call_results）不再被冗余复制到证据表；
按需读取时直接从权威表即时组装快照。evidence_items 仅保存独立文档快照（如 Notebook）、
捕获产物及迟到调用回执，并受 TTL 与容量维护约束。
"""

from __future__ import annotations

import base64
import hashlib
import json
import math
import sqlite3
import time
from collections.abc import Sequence
from typing import cast

from pydantic import BaseModel, ValidationError

import purrcept_engine.domain.evidence.models as evidence_models
from purrcept_engine.domain.evidence.models import (
    EvidenceConflict,
    EvidenceInputError,
    EvidencePage,
    EvidenceSlice,
    EvidenceSnapshot,
    RangeUnit,
    WakeupPlan,
)
from purrcept_engine.domain.inputs.models import (
    InputRecord,
    InputSource,
    MediaAsset,
    MediaReference,
)
from purrcept_engine.errors import StorageError
from purrcept_engine.infrastructure.sqlite import execution as execution_storage
from purrcept_engine.infrastructure.sqlite import inputs as input_storage
from purrcept_engine.infrastructure.sqlite import media as media_storage
from purrcept_engine.infrastructure.sqlite.rows import (
    SqliteSubmit,
    as_int,
    as_text,
)
from purrcept_engine.serialization import encode

EvidencePage.model_rebuild()

SCHEMA = (
    "CREATE TABLE evidence_items ("
    "evidence_id TEXT NOT NULL, "
    "version INTEGER NOT NULL, "
    "kind TEXT NOT NULL, "
    "payload_json TEXT NOT NULL, "
    "byte_length INTEGER NOT NULL CHECK(byte_length >= 0), "
    "valid INTEGER NOT NULL CHECK(valid IN (0, 1)), "
    "created_at REAL NOT NULL, "
    "PRIMARY KEY(evidence_id, version))",
    "CREATE INDEX evidence_items_kind_created ON evidence_items(kind, created_at)",
    # 轻量范围映射表：满足 slice:<sha256> 固定 64 位十六进制引用契约，维护期自动清理孤儿行。
    "CREATE TABLE evidence_slices ("
    "slice_ref TEXT PRIMARY KEY, "
    "evidence_id TEXT NOT NULL, "
    "version INTEGER NOT NULL, "
    "start_pos INTEGER NOT NULL CHECK(start_pos >= 0), "
    "end_pos INTEGER NOT NULL CHECK(end_pos >= start_pos), "
    "unit TEXT NOT NULL CHECK(unit IN ('characters', 'items')), "
    "media_ids_json TEXT NOT NULL DEFAULT '[]', "
    "created_at REAL NOT NULL)",
    "CREATE INDEX evidence_slices_source ON evidence_slices(evidence_id, version)",
    "CREATE TABLE knowledge_plans ("
    "id TEXT PRIMARY KEY, "
    "state TEXT NOT NULL CHECK(state IN ('pending', 'completed')), "
    "due REAL NOT NULL, "
    "evidence TEXT NOT NULL, "
    "payload_json TEXT NOT NULL)",
    "CREATE INDEX knowledge_plans_pending ON knowledge_plans(state, due, id)",
)


def _page_limit(value: int) -> None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise EvidenceInputError("limit 必须是正整数。")


def _decode[Record: BaseModel](value: object, model: type[Record]) -> Record:
    try:
        return model.model_validate_json(as_text(value))
    except ValidationError as error:
        raise StorageError(f"证据存储记录形状损坏：{error}", code="invalid_record") from error


def _one(
    connection: sqlite3.Connection, sql: str, parameters: Sequence[object]
) -> tuple[object, ...] | None:
    row: tuple[object, ...] | None = connection.execute(sql, parameters).fetchone()
    return row


def encode_cursor(evidence_id: str, version: int, start: int, page_chars: int) -> str:
    """将续读坐标编码为无状态 base64url 游标令牌（无需额外数据库表）。"""
    payload = json.dumps(
        {"e": evidence_id, "v": version, "s": start, "p": page_chars},
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    return "cursor:" + base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")


def decode_cursor(cursor: str) -> tuple[str, int, int, int]:
    """解码无状态续读游标，返回 ``(evidence_id, version, start, page_chars)``。"""
    if not isinstance(cursor, str) or not cursor.startswith("cursor:"):
        raise EvidenceInputError("续读游标不存在或格式无效。")
    body = cursor[len("cursor:") :]
    padding = "=" * (-len(body) % 4)
    try:
        raw = base64.urlsafe_b64decode(body + padding)
        parsed: object = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as error:
        raise EvidenceInputError("续读游标不存在或格式无效。") from error
    if not isinstance(parsed, dict):
        raise EvidenceInputError("续读游标不存在或格式无效。")
    fields = cast(dict[str, object], parsed)
    if set(fields) != {"e", "v", "s", "p"}:
        raise EvidenceInputError("续读游标不存在或格式无效。")
    ev_id = fields["e"]
    ver = fields["v"]
    start = fields["s"]
    page_chars = fields["p"]
    if (
        not isinstance(ev_id, str)
        or not ev_id
        or isinstance(ver, bool)
        or not isinstance(ver, int)
        or ver < 1
        or isinstance(start, bool)
        or not isinstance(start, int)
        or start < 0
        or isinstance(page_chars, bool)
        or not isinstance(page_chars, int)
        or page_chars < 1
    ):
        raise EvidenceInputError("续读游标参数无效。")
    return ev_id, ver, start, page_chars


def _synthesize_canonical_evidence(
    connection: sqlite3.Connection, evidence_id: str, version: int | None
) -> EvidenceSnapshot | None:
    """按需从 inputs / calls / activity_feedback 权威表即时构造快照，消除多份冗余复制。"""
    if version not in (None, 1):
        return None
    record = input_storage.get_input(connection, evidence_id)
    if record is not None:
        evidence_source: dict[str, object] = {
            "source": record.source,
            "context": record.context,
        }
        peer_row = _one(
            connection,
            "SELECT sender, disposition FROM peer_inputs WHERE input_id = ?",
            (evidence_id,),
        )
        if peer_row is not None:
            evidence_source["peer"] = {
                "sender": as_text(peer_row[0]),
                "disposition": as_text(peer_row[1]),
            }
        return EvidenceSnapshot(
            evidence_id=record.input_id,
            version=1,
            kind="input",
            text=record.text,
            source_json=encode(evidence_source),
            occurred_at=record.occurred_at.timestamp(),
            media=record.media,
            valid=True,
        )
    if evidence_id.startswith("call:"):
        body = evidence_id[len("call:") :]
        call_id, sep, rev_str = body.rpartition(":")
        if sep and call_id and rev_str.isdigit():
            rev = int(rev_str)
            found = execution_storage.get_call_revision(connection, call_id, rev)
            if found is not None:
                call, causal_input_id = found
                return EvidenceSnapshot(
                    evidence_id=evidence_id,
                    version=1,
                    kind="call_receipt",
                    text=encode(
                        {
                            "source": "actual_call_receipt",
                            "call": {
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
                            },
                            "causal_input_id": causal_input_id,
                        }
                    ),
                    source_json=encode(
                        {
                            "call_id": call.call_id,
                            "action_id": call.action_id,
                            "receipt_revision": call.receipt_revision,
                        }
                    ),
                    occurred_at=(
                        call.finished_at if call.finished_at is not None else call.prepared_at
                    ),
                    media=call.media,
                    valid=True,
                )
    return None


def _stored_evidence(
    connection: sqlite3.Connection, evidence_id: str, version: int | None
) -> EvidenceSnapshot | None:
    row = _one(
        connection,
        "SELECT payload_json, valid FROM evidence_items WHERE evidence_id = ? "
        + ("ORDER BY version DESC LIMIT 1" if version is None else "AND version = ?"),
        (evidence_id,) if version is None else (evidence_id, version),
    )
    if row is None:
        return None
    if row[1] not in (0, 1):
        raise StorageError("原文有效性字段损坏。", code="invalid_record")
    return _decode(row[0], EvidenceSnapshot).model_copy(update={"valid": row[1] == 1})


def _evidence(
    connection: sqlite3.Connection, evidence_id: str, version: int | None
) -> EvidenceSnapshot | None:
    stored = _stored_evidence(connection, evidence_id, version)
    if stored is not None:
        return stored
    return _synthesize_canonical_evidence(connection, evidence_id, version)


def put_evidence(connection: sqlite3.Connection, snapshot: EvidenceSnapshot) -> EvidenceSnapshot:
    """在独立写事务中保存不可变原文快照。"""
    with connection:
        connection.execute("BEGIN IMMEDIATE")
        return put_evidence_in_transaction(connection, snapshot)


def put_evidence_in_transaction(
    connection: sqlite3.Connection, snapshot: EvidenceSnapshot
) -> EvidenceSnapshot:
    """在调用方已开启的事务中幂等保存原文快照并校验所引用媒体的完整性。"""
    if not connection.in_transaction:
        raise RuntimeError("原文接管必须处于调用方拥有的事务中。")
    for reference in snapshot.media:
        data = media_storage.read_media(connection, reference.media_id)
        if data is None:
            raise StorageError("原文引用的权威媒体缺失。", code="invalid_record")
        if len(data) != reference.byte_length:
            raise StorageError("原文引用的权威媒体长度不匹配。", code="invalid_record")
    existing = _stored_evidence(connection, snapshot.evidence_id, snapshot.version)
    if existing is not None:
        if existing.model_dump(exclude={"valid"}) != snapshot.model_dump(exclude={"valid"}):
            raise EvidenceConflict("原文版本已有不同内容。")
        return existing
    payload = snapshot.model_dump_json()
    connection.execute(
        "INSERT INTO evidence_items("
        "evidence_id, version, kind, payload_json, byte_length, valid, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            snapshot.evidence_id,
            snapshot.version,
            snapshot.kind,
            payload,
            len(payload.encode("utf-8")),
            int(snapshot.valid),
            time.time(),
        ),
    )
    return snapshot


def get_evidence(
    connection: sqlite3.Connection,
    evidence_id: str,
    *,
    version: int | None = None,
    include_inactive: bool = False,
) -> EvidenceSnapshot | None:
    """按身份与可选版本查询原文快照；默认仅返回仍有效的快照。"""
    snapshot = _evidence(connection, evidence_id, version)
    return snapshot if snapshot is not None and (snapshot.valid or include_inactive) else None


def revoke_evidence(connection: sqlite3.Connection, evidence_id: str, version: int) -> None:
    """撤销指定快照版本的引用资格；若目标是规范输入则写入轻量撤销记录。"""
    if isinstance(version, bool) or not isinstance(version, int) or version < 1:
        raise EvidenceInputError("version 必须是正整数。")
    with connection:
        connection.execute("BEGIN IMMEDIATE")
        updated = connection.execute(
            "UPDATE evidence_items SET valid = 0 WHERE evidence_id = ? AND version = ?",
            (evidence_id, version),
        ).rowcount
        if updated:
            return
        canonical = _synthesize_canonical_evidence(connection, evidence_id, version)
        if canonical is None:
            raise EvidenceConflict("要撤销的原文版本不存在。")
        revoked = canonical.model_copy(update={"valid": False})
        payload = revoked.model_dump_json()
        connection.execute(
            "INSERT INTO evidence_items("
            "evidence_id, version, kind, payload_json, byte_length, valid, created_at) "
            "VALUES (?, ?, ?, ?, ?, 0, ?)",
            (
                revoked.evidence_id,
                revoked.version,
                revoked.kind,
                payload,
                len(payload.encode("utf-8")),
                time.time(),
            ),
        )


def get_slice(connection: sqlite3.Connection, slice_ref: str) -> EvidenceSlice | None:
    """按宿主签发的 ``slice:<sha256>`` 引用读取精确原文范围。"""
    row = _one(
        connection,
        "SELECT slice_ref, evidence_id, version, start_pos, end_pos, unit, media_ids_json "
        "FROM evidence_slices WHERE slice_ref = ?",
        (slice_ref,),
    )
    if row is None:
        return None
    unit = as_text(row[5])
    if unit not in ("characters", "items"):
        raise StorageError("原文片段单位损坏。", code="invalid_record")
    try:
        raw_media: object = json.loads(as_text(row[6]))
    except ValueError as error:
        raise StorageError(f"原文片段媒体列表损坏：{error}", code="invalid_record") from error
    if not isinstance(raw_media, list):
        raise StorageError("原文片段媒体列表必须是数组。", code="invalid_record")
    media_list = cast(list[object], raw_media)
    return EvidenceSlice(
        slice_ref=as_text(row[0]),
        evidence_id=as_text(row[1]),
        version=as_int(row[2], minimum=1),
        start=as_int(row[3]),
        end=as_int(row[4]),
        unit=unit,
        media_ids=tuple(as_text(item) for item in media_list),
    )


def _put_slice(
    connection: sqlite3.Connection,
    snapshot: EvidenceSnapshot,
    start: int,
    end: int,
    unit: RangeUnit,
    media_ids: tuple[str, ...],
) -> EvidenceSlice:
    identity = json.dumps(
        (snapshot.evidence_id, snapshot.version, unit, start, end, media_ids),
        ensure_ascii=False,
        separators=(",", ":"),
    )
    reference = "slice:" + hashlib.sha256(identity.encode("utf-8")).hexdigest()
    result = EvidenceSlice(
        slice_ref=reference,
        evidence_id=snapshot.evidence_id,
        version=snapshot.version,
        start=start,
        end=end,
        unit=unit,
        media_ids=media_ids,
    )
    connection.execute(
        "INSERT OR IGNORE INTO evidence_slices("
        "slice_ref, evidence_id, version, start_pos, end_pos, unit, media_ids_json, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            reference,
            snapshot.evidence_id,
            snapshot.version,
            start,
            end,
            unit,
            json.dumps(list(media_ids), ensure_ascii=False, separators=(",", ":")),
            time.time(),
        ),
    )
    return result


def read_evidence(
    connection: sqlite3.Connection,
    evidence_id: str,
    *,
    level: str = "evidence",
    cursor: str | None = None,
    max_chars: int = 8000,
    version: int | None = None,
) -> EvidencePage:
    """分页读取指定快照的正文或概要，签发固定格式片段引用与无状态续读游标。"""
    if level not in ("summary", "overview", "evidence"):
        raise EvidenceInputError("level 只接受 summary、overview 或 evidence。")
    if isinstance(max_chars, bool) or not isinstance(max_chars, int) or max_chars < 1:
        raise EvidenceInputError("max_chars 必须是正整数。")
    if version is not None and (
        isinstance(version, bool) or not isinstance(version, int) or version < 1
    ):
        raise EvidenceInputError("version 必须是正整数。")

    start = 0
    if cursor is not None:
        cur_ev_id, cur_ver, cur_start, _ = decode_cursor(cursor)
        if cur_ev_id != evidence_id or level != "evidence":
            raise EvidenceInputError("续读必须对应同一来源、版本及层次。")
        if version is not None and version != cur_ver:
            raise EvidenceInputError("续读不能替换原游标的确切版本。")
        start, version = cur_start, cur_ver

    with connection:
        connection.execute("BEGIN IMMEDIATE")
        snapshot = _evidence(connection, evidence_id, version)
        if snapshot is None:
            raise EvidenceConflict("原文版本不存在；旧认识引用不可用。")
        if not snapshot.valid:
            raise EvidenceConflict("原文已撤销。")
        if level != "evidence":
            text = (
                (snapshot.summary if level == "summary" else snapshot.overview)
                or snapshot.items_json
                or snapshot.text
            )
            return EvidencePage(snapshot=snapshot, slice=None, text=text, level=level)

        unit: RangeUnit = "characters"
        if snapshot.items_json is None:
            total = len(snapshot.text)
            if start > total:
                raise EvidenceInputError("续读游标起点超出原文范围。")
            end = min(total, start + max_chars)
            text = snapshot.text[start:end]
        else:
            unit = "items"
            items = cast(list[object], json.loads(snapshot.items_json))
            total = len(items)
            if start > total:
                raise EvidenceInputError("续读游标起点超出条目范围。")
            end = start
            parts: list[str] = []
            page_chars = 2
            while end < total:
                encoded_item = json.dumps(
                    items[end], ensure_ascii=False, separators=(",", ":"), allow_nan=False
                )
                proposed_chars = page_chars + len(encoded_item) + int(bool(parts))
                if proposed_chars > max_chars:
                    if end == start:
                        raise EvidenceInputError("单个结构化条目超过页长，无法切分。")
                    break
                parts.append(encoded_item)
                page_chars, end = proposed_chars, end + 1
            text = "[" + ",".join(parts) + "]"

        media_ids = tuple(item.media_id for item in snapshot.media) if start == 0 else ()
        fragment = _put_slice(connection, snapshot, start, end, unit, media_ids)
        next_cursor = (
            encode_cursor(evidence_id, snapshot.version, end, max_chars) if end < total else None
        )
        return EvidencePage(
            snapshot=snapshot, slice=fragment, text=text, level="evidence", next_cursor=next_cursor
        )


def read_evidence_cursor(
    connection: sqlite3.Connection, cursor: str, *, max_chars: int = 8000
) -> EvidencePage:
    """直接按无状态游标续读同一快照版本的下一页内容。"""
    evidence_id, _, _, _ = decode_cursor(cursor)
    return read_evidence(connection, evidence_id, cursor=cursor, max_chars=max_chars)


def read_slice(connection: sqlite3.Connection, reference: str) -> EvidencePage:
    """按已保存的片段引用 ``slice:<sha256>`` 读取对应精确原文区间。"""
    fragment = get_slice(connection, reference)
    if fragment is None:
        raise EvidenceInputError("引用的原文片段不存在。")
    snapshot = get_evidence(connection, fragment.evidence_id, version=fragment.version)
    if snapshot is None:
        raise EvidenceConflict("引用来源缺失或已撤销。")
    if fragment.unit == "items":
        text = json.dumps(
            json.loads(snapshot.items_json or "[]")[fragment.start : fragment.end],
            ensure_ascii=False,
            allow_nan=False,
        )
    else:
        text = snapshot.text[fragment.start : fragment.end]
    return EvidencePage(snapshot=snapshot, slice=fragment, text=text, level="evidence")


def record_document(connection: sqlite3.Connection, snapshot: EvidenceSnapshot) -> EvidenceSnapshot:
    """为稳定文档（如 Notebook）幂等分配递增快照版本，内容未变时返回最新快照。"""
    with connection:
        connection.execute("BEGIN IMMEDIATE")
        latest = _evidence(connection, snapshot.evidence_id, None)
        if latest is not None and all(
            getattr(latest, key) == getattr(snapshot, key)
            for key in ("kind", "text", "source_json", "summary", "overview")
        ):
            return latest
        version = 1 if latest is None else latest.version + 1
        updated = snapshot.model_copy(update={"version": version})
        return put_evidence_in_transaction(connection, updated)


def _require_plan_evidence(connection: sqlite3.Connection, identity: str) -> None:
    snapshot = _evidence(connection, identity, None)
    if snapshot is not None:
        if not snapshot.valid:
            raise EvidenceConflict("计划来源已失效。")
        return
    fragment = get_slice(connection, identity)
    if fragment is None:
        raise EvidenceConflict("引用的原文片段不存在。")
    target = _evidence(connection, fragment.evidence_id, fragment.version)
    if target is None or not target.valid:
        raise EvidenceConflict("引用的来源版本已失效。")


def plan_wakeup(connection: sqlite3.Connection, plan: WakeupPlan) -> WakeupPlan:
    """持久化一条带未来触发时刻与有效依据的定时唤醒计划。"""
    if plan.due <= time.time() or plan.state != "pending":
        raise EvidenceInputError("计划需要未来期限与未完成状态。")
    with connection:
        connection.execute("BEGIN IMMEDIATE")
        _require_plan_evidence(connection, plan.evidence)
        row = _one(connection, "SELECT payload_json FROM knowledge_plans WHERE id = ?", (plan.id,))
        if row is not None:
            existing = _decode(row[0], WakeupPlan)
            if existing != plan:
                raise EvidenceConflict("计划身份已有不同内容。")
            return existing
        connection.execute(
            "INSERT INTO knowledge_plans(id, state, due, evidence, payload_json) "
            "VALUES (?, ?, ?, ?, ?)",
            (plan.id, plan.state, plan.due, plan.evidence, plan.model_dump_json()),
        )
        return plan


def resolve_plan(
    connection: sqlite3.Connection, identity: str, outcome: str, evidence: str
) -> WakeupPlan:
    """使用明确结论与有效证据将唤醒计划标记为已完成。"""
    if not outcome.strip():
        raise EvidenceInputError("计划完成需要实际结果说明。")
    with connection:
        connection.execute("BEGIN IMMEDIATE")
        _require_plan_evidence(connection, evidence)
        row = _one(connection, "SELECT payload_json FROM knowledge_plans WHERE id = ?", (identity,))
        if row is None:
            raise EvidenceConflict("计划不存在。")
        plan = _decode(row[0], WakeupPlan)
        if plan.state == "completed":
            if (plan.outcome, plan.result_evidence) != (outcome, evidence):
                raise EvidenceConflict("计划已有不同完成事实。")
            return plan
        completed = plan.model_copy(
            update={"state": "completed", "outcome": outcome, "result_evidence": evidence}
        )
        connection.execute(
            "UPDATE knowledge_plans SET state='completed', payload_json=? WHERE id=?",
            (completed.model_dump_json(), identity),
        )
        return completed


def pending_plans(
    connection: sqlite3.Connection, *, due_before: float | None = None, limit: int = 32
) -> tuple[WakeupPlan, ...]:
    """按到期时间顺序读取未完成的唤醒计划列表。"""
    _page_limit(limit)
    if due_before is not None and not math.isfinite(due_before):
        raise ValueError("期限必须是有限时间。")
    rows: list[tuple[object, ...]] = connection.execute(
        "SELECT payload_json FROM knowledge_plans WHERE state = 'pending' "
        + ("" if due_before is None else "AND due <= ? ")
        + "ORDER BY due, id LIMIT ?",
        (limit,) if due_before is None else (due_before, limit),
    ).fetchall()
    return tuple(_decode(row[0], WakeupPlan) for row in rows)


def initialize(connection: sqlite3.Connection) -> None:
    """校验证据与唤醒计划表结构完整。"""
    connection.execute(
        "SELECT evidence_id, version, kind, payload_json, byte_length, valid, created_at "
        "FROM evidence_items LIMIT 0"
    )
    connection.execute(
        "SELECT slice_ref, evidence_id, version, start_pos, end_pos, unit, media_ids_json, "
        "created_at FROM evidence_slices LIMIT 0"
    )
    connection.execute("SELECT id, state, due, evidence, payload_json FROM knowledge_plans LIMIT 0")


def _bytes(*values: object) -> int:
    return len(encode(values).encode("utf-8"))


class EvidenceLedger:
    """Store 创建的异步证据端口，实现 ``domain.evidence.ports.EvidenceStore`` 契约。"""

    def __init__(self, submit: SqliteSubmit) -> None:
        self._submit = submit

    async def put_evidence(self, snapshot: EvidenceSnapshot) -> EvidenceSnapshot:
        """保存不可变原文快照，重复写入相同内容时幂等返回。"""
        return await self._submit(
            lambda connection: put_evidence(connection, snapshot),
            logical_bytes=_bytes(snapshot.model_dump(mode="json")),
            control=True,
            writing=True,
        )

    async def get_evidence(
        self, evidence_id: str, *, version: int | None = None, include_inactive: bool = False
    ) -> EvidenceSnapshot | None:
        """按身份与可选版本号查询原文快照。"""
        return await self._submit(
            lambda connection: get_evidence(
                connection, evidence_id, version=version, include_inactive=include_inactive
            ),
            logical_bytes=_bytes(evidence_id),
        )

    async def get_slice(self, slice_ref: str) -> EvidenceSlice | None:
        """按不可变片段引用读取对应的精确原文范围。"""
        return await self._submit(
            lambda connection: get_slice(connection, slice_ref), logical_bytes=_bytes(slice_ref)
        )

    async def read_evidence(
        self,
        evidence_id: str,
        *,
        level: str = "evidence",
        cursor: str | None = None,
        max_chars: int = 8000,
        version: int | None = None,
    ) -> EvidencePage:
        """读取或续读指定快照的一页内容，并返回下一页无状态游标。"""
        return await self._submit(
            lambda connection: read_evidence(
                connection,
                evidence_id,
                level=level,
                cursor=cursor,
                max_chars=max_chars,
                version=version,
            ),
            logical_bytes=_bytes(evidence_id, cursor),
            control=True,
            writing=True,
        )

    async def revoke_evidence(self, evidence_id: str, version: int) -> None:
        """撤销指定快照版本的有效引用资格。"""
        await self._submit(
            lambda connection: revoke_evidence(connection, evidence_id, version),
            logical_bytes=_bytes(evidence_id),
            control=True,
            writing=True,
        )

    async def read_evidence_cursor(self, cursor: str, *, max_chars: int = 8000) -> EvidencePage:
        """通过宿主签发的不透明游标续读同一快照版本的下一页内容。"""
        return await self._submit(
            lambda connection: read_evidence_cursor(connection, cursor, max_chars=max_chars),
            logical_bytes=_bytes(cursor),
            control=True,
            writing=True,
        )

    async def record_document(self, snapshot: EvidenceSnapshot) -> EvidenceSnapshot:
        """为稳定文档幂等分配快照版本。"""
        return await self._submit(
            lambda connection: record_document(connection, snapshot),
            logical_bytes=_bytes(snapshot.model_dump(mode="json")),
            writing=True,
        )

    async def read_slice(self, reference: str) -> EvidencePage:
        """按已保存片段引用读取对应原文区间。"""
        return await self._submit(lambda connection: read_slice(connection, reference))

    async def capture(
        self, snapshot: EvidenceSnapshot, assets: tuple[MediaAsset, ...]
    ) -> EvidenceSnapshot:
        """在同一事务内保存工具捕获的外部媒体与原文快照。"""
        expected = tuple(
            MediaReference(
                hashlib.sha256(asset.content).hexdigest(),
                asset.media_type,
                len(asset.content),
                asset.name,
            )
            for asset in assets
        )
        if expected != snapshot.media:
            raise evidence_models.EvidenceInputError("捕获原文的媒体引用与完整字节不一致。")

        def commit(connection: sqlite3.Connection) -> EvidenceSnapshot:
            with connection:
                connection.execute("BEGIN IMMEDIATE")
                for asset in assets:
                    media_storage.put_media(connection, asset.content, media_type=asset.media_type)
                return put_evidence_in_transaction(connection, snapshot)

        return await self._submit(
            commit,
            logical_bytes=_bytes(snapshot.model_dump(mode="json"))
            + sum(len(asset.content) for asset in assets),
            writing=True,
        )

    async def get_media(self, media_id: str) -> bytes | None:
        """按 SHA-256 摘要读取媒体字节（已清理的临时媒体返回 ``None``）。"""
        return await self._submit(lambda connection: media_storage.read_media(connection, media_id))

    async def plan_wakeup(self, plan: WakeupPlan) -> WakeupPlan:
        """保存一条带触发时刻与有效依据的定时唤醒计划。"""
        return await self._submit(
            lambda connection: plan_wakeup(connection, plan),
            logical_bytes=_bytes(plan.model_dump(mode="json")),
            control=True,
            writing=True,
        )

    async def resolve_plan(self, identity: str, outcome: str, evidence: str) -> WakeupPlan:
        """使用明确结论与有效证据将唤醒计划标记为已完成。"""
        return await self._submit(
            lambda connection: resolve_plan(connection, identity, outcome, evidence),
            logical_bytes=_bytes(identity, outcome, evidence),
            control=True,
            writing=True,
        )

    async def pending_plans(
        self, *, due_before: float | None = None, limit: int = 32
    ) -> tuple[WakeupPlan, ...]:
        """按到期时间筛选尚未完成的唤醒计划。"""
        return await self._submit(
            lambda connection: pending_plans(connection, due_before=due_before, limit=limit)
        )

    async def reply_context_inputs(
        self,
        source: InputSource,
        *,
        window: int = 2,
        exclude_input_ids: frozenset[str] = frozenset(),
    ) -> tuple[InputRecord, ...]:
        """按通用 reply_to_native_event_id 查询同会话被回复原消息及局部窗口。"""
        return await self._submit(
            lambda connection: input_storage.reply_context_inputs(
                connection, source, window=window, exclude_input_ids=exclude_input_ids
            )
        )

    async def recent_conversation_inputs(
        self,
        source: InputSource,
        *,
        limit: int = 3,
        exclude_input_ids: frozenset[str] = frozenset(),
    ) -> tuple[InputRecord, ...]:
        """读取同会话最近若干条历史输入供指代语境补全。"""
        return await self._submit(
            lambda connection: input_storage.recent_conversation_inputs(
                connection, source, limit=limit, exclude_input_ids=exclude_input_ids
            )
        )
