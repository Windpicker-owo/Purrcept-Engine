"""WebUI 人工审查账本：支持行动/调用/轮次分页浏览、完整现场读取与评价直达前台。"""

from __future__ import annotations

import hashlib
import sqlite3
import time
from dataclasses import dataclass
from typing import Literal, Protocol

from purrcept_engine.domain.controls.models import ControlError
from purrcept_engine.domain.evidence.models import EvidenceSnapshot
from purrcept_engine.errors import StorageError
from purrcept_engine.infrastructure.sqlite import evidence, execution, feedback
from purrcept_engine.infrastructure.sqlite import media as media_storage
from purrcept_engine.infrastructure.sqlite.projections import action_projection
from purrcept_engine.infrastructure.sqlite.rows import SqliteSubmit
from purrcept_engine.serialization import encode
from purrcept_engine.values import JsonObject, JsonValue, decode_object, encode_json

SCHEMA = (
    "CREATE TABLE human_feedback_links ("
    "evidence_id TEXT NOT NULL, "
    "version INTEGER NOT NULL, "
    "target_kind TEXT NOT NULL CHECK(target_kind IN ('action','call','turn')), "
    "target_id TEXT NOT NULL, "
    "created_at REAL NOT NULL, "
    "PRIMARY KEY(evidence_id, version), "
    "FOREIGN KEY(evidence_id, version) "
    "REFERENCES evidence_items(evidence_id, version) ON DELETE CASCADE)",
    "CREATE INDEX human_feedback_links_target "
    "ON human_feedback_links(target_kind, target_id, created_at DESC, evidence_id DESC)",
)


class HumanFeedbackLike(Protocol):
    """兼容领域层与存储层的人工评价输入结构协议。"""

    @property
    def rating(self) -> Literal["good", "bad"]: ...

    @property
    def comment(self) -> str: ...


@dataclass(frozen=True, slots=True)
class HumanFeedback:
    """一条人工审查评价（好/坏与可选留言）。"""

    rating: Literal["good", "bad"]
    comment: str = ""

    def __post_init__(self) -> None:
        if self.rating not in ("good", "bad"):
            raise ValueError("人工评价等级只接受 good 或 bad。")
        if not isinstance(self.comment, str) or len(self.comment) > 2000:
            raise ValueError("人工评价留言必须是长度不超过 2000 的字符串。")


def initialize(connection: sqlite3.Connection) -> None:
    """校验人工审查关联表存在。"""
    connection.execute(
        "SELECT evidence_id, version, target_kind, target_id, created_at "
        "FROM human_feedback_links LIMIT 0"
    )


def read_context(connection: sqlite3.Connection, action_id: str) -> JsonObject | None:
    """在一致性读快照中读取行动、调用或轮次的完整审查现场。"""
    if connection.in_transaction:
        return _target_context(connection, action_id)
    with connection:
        connection.execute("BEGIN")
        return _target_context(connection, action_id)


def _read_context(connection: sqlite3.Connection, action_id: str) -> JsonObject | None:
    action = execution.get_action_in_transaction(connection, action_id)
    if action is None:
        return None
    turn: tuple[str] | None = connection.execute(
        "SELECT t.turn_id FROM subject_turns t JOIN turn_inputs i USING(turn_id) "
        "WHERE t.scope='foreground' AND i.input_id=? AND t.started_at<=? "
        "ORDER BY t.started_at DESC, t.turn_id DESC LIMIT 1",
        (action.input_id, action.created_at),
    ).fetchone()
    unresolved: str | None = None
    if turn is None:
        exists = (
            action.input_id is not None
            and connection.execute(
                "SELECT 1 FROM inputs WHERE input_id=?", (action.input_id,)
            ).fetchone()
            is not None
        )
        input_ids = (action.input_id,) if exists and action.input_id is not None else ()
        unresolved = action.input_id if action.input_id is not None and not exists else None
    else:
        rows: list[tuple[str]] = connection.execute(
            "SELECT input_id FROM turn_inputs WHERE turn_id=? ORDER BY ordinal", turn
        ).fetchall()
        input_ids = tuple(row[0] for row in rows)

    stimuli = _stimuli(connection, input_ids)
    return {
        "turn_id": None if turn is None else turn[0],
        "unresolved_input_id": unresolved,
        "stimuli": stimuli,
        "action": decode_object(encode(action).encode()),
        "actions": [],
        "target": {"kind": "action", "id": action_id, "state": action.state},
    }


def _target_context(connection: sqlite3.Connection, identity: str) -> JsonObject | None:
    if identity.startswith("call:"):
        call_id = identity.removeprefix("call:")
        row = connection.execute(
            "SELECT action_id, state FROM calls WHERE call_id=?", (call_id,)
        ).fetchone()
        if row is None:
            return None
        context = _read_context(connection, row[0])
        if context is not None:
            context["target"] = {"kind": "call", "id": call_id, "state": row[1]}
        return context
    if not identity.startswith("turn:"):
        return _read_context(connection, identity)
    turn_id = identity.removeprefix("turn:")
    row = connection.execute(
        "SELECT state FROM subject_turns WHERE turn_id=? AND scope='foreground'", (turn_id,)
    ).fetchone()
    if row is None:
        return None
    inputs = tuple(
        item[0]
        for item in connection.execute(
            "SELECT input_id FROM turn_inputs WHERE turn_id=? ORDER BY ordinal", (turn_id,)
        ).fetchall()
    )
    actions: list[JsonValue] = []
    rows = connection.execute(
        "SELECT DISTINCT a.action_id FROM actions a JOIN turn_inputs i ON "
        "a.input_id=i.input_id JOIN subject_turns t ON t.turn_id=i.turn_id "
        "WHERE i.turn_id=? AND a.created_at>=t.started_at "
        "AND (t.finished_at IS NULL OR a.created_at<=t.finished_at) "
        "ORDER BY a.created_at, a.action_id",
        (turn_id,),
    ).fetchall()
    for (action_id,) in rows:
        action = execution.get_action_in_transaction(connection, action_id)
        if action is not None:
            actions.append(decode_object(encode(action).encode()))
    return {
        "target": {"kind": "turn", "id": turn_id, "state": row[0]},
        "turn_id": turn_id,
        "stimuli": _stimuli(connection, inputs),
        "action": None,
        "actions": actions,
    }


def _target(identity: str) -> tuple[str, str]:
    for kind in ("turn", "call"):
        if identity.startswith(kind + ":"):
            return kind, identity.removeprefix(kind + ":")
    return "action", identity


def _stimuli(connection: sqlite3.Connection, input_ids: tuple[str, ...]) -> list[JsonValue]:
    stimuli: list[JsonValue] = []
    for identity in input_ids:
        row: tuple[str, ...] | None = connection.execute(
            "SELECT input_id, adapter_id, account_id, conversation_id, event_kind, "
            "sender_id, display_name, text, occurred_at, received_at FROM inputs WHERE input_id=?",
            (identity,),
        ).fetchone()
        if row is None:
            raise StorageError("行动关联的原始刺激缺失。", code="invalid_record")
        fields = (
            "input_id",
            "adapter_id",
            "account_id",
            "conversation_id",
            "event_kind",
            "sender_id",
            "display_name",
            "text",
            "occurred_at",
            "received_at",
        )
        stimulus: JsonObject = dict(zip(fields, row, strict=True))
        media_rows: list[tuple[str, str, str | None]] = connection.execute(
            "SELECT media_id, media_type, name FROM input_media WHERE input_id=? ORDER BY ordinal",
            (identity,),
        ).fetchall()
        stimulus["media"] = [
            {"media_id": mid, "media_type": kind, "name": name} for mid, kind, name in media_rows
        ]
        stimuli.append(stimulus)
    return stimuli


def _revision(context: JsonObject) -> str:
    return hashlib.sha256(encode_json(context)).hexdigest()


def _history(connection: sqlite3.Connection, action_id: str) -> list[JsonValue]:
    rows: list[tuple[str, int]] = connection.execute(
        "SELECT evidence_id, version FROM human_feedback_links "
        "WHERE target_kind=? AND target_id=? ORDER BY created_at DESC, evidence_id DESC LIMIT 32",
        _target(action_id),
    ).fetchall()
    result: list[JsonValue] = []
    for identity, version in rows:
        snapshot = evidence.get_evidence(connection, identity, version=version)
        if snapshot is None:
            raise StorageError("人工评价原文缺失。", code="invalid_record")
        result.append(
            {
                **decode_object(snapshot.source_json.encode()),
                "evidence_id": identity,
                "created_at": snapshot.occurred_at,
            }
        )
    return result


class HumanFeedbackLedger:
    """WebUI 人工审查账本门面，负责行动分页、审查详情、外部媒体读取与人工评价直达前台。"""

    def __init__(self, submit: SqliteSubmit) -> None:
        self._submit = submit

    async def page(self, before: str | None = None, *, kind: str = "action") -> JsonObject:
        """按稳定游标分页列出最近 20 条可审查的行动、调用或前台轮次。"""

        def read(connection: sqlite3.Connection) -> JsonObject:
            if kind in ("turn", "call"):
                table, key, created = (
                    ("subject_turns", "turn_id", "started_at")
                    if kind == "turn"
                    else ("calls", "call_id", "prepared_at")
                )
                conditions = "scope='foreground'" if kind == "turn" else "1=1"
                parameters: tuple[object, ...] = ()
                if before is not None:
                    boundary = connection.execute(
                        f"SELECT {created}, {key} FROM {table} WHERE {key}=?", (before,)
                    ).fetchone()
                    if boundary is None:
                        raise ControlError("审查游标不存在。", code="review_cursor")
                    conditions += f" AND ({created}, {key}) < (?, ?)"
                    parameters = tuple(boundary)
                target_rows = connection.execute(
                    f"SELECT {key}, state, {created} FROM {table} WHERE {conditions} "
                    f"ORDER BY {created} DESC, {key} DESC LIMIT 21",
                    parameters,
                ).fetchall()
                return {
                    "items": [
                        {
                            "target_kind": kind,
                            "target_id": row[0],
                            "state": row[1],
                            "created_at": row[2],
                            "label": "前台轮次" if kind == "turn" else "能力调用",
                        }
                        for row in target_rows[:20]
                    ],
                    "next_cursor": target_rows[19][0] if len(target_rows) > 20 else None,
                }
            if kind != "action":
                raise ControlError("未知审查目标种类。", code="review_target")
            boundary_action: tuple[float, str] | None = None
            if before is not None:
                boundary_action = connection.execute(
                    "SELECT created_at, action_id FROM actions WHERE action_id=?", (before,)
                ).fetchone()
                if boundary_action is None:
                    raise ControlError("历史审查游标不存在。", code="review_cursor")
            where = "" if boundary_action is None else "WHERE (created_at, action_id) < (?, ?) "
            rows: list[tuple[str]] = connection.execute(
                "SELECT action_id FROM actions "
                + where
                + "ORDER BY created_at DESC, action_id DESC LIMIT 21",
                boundary_action or (),
            ).fetchall()
            items: list[JsonValue] = []
            for (identity,) in rows[:20]:
                action = execution.get_action(connection, identity)
                if action is None:
                    raise StorageError("审查行动记录缺失。", code="invalid_record")
                items.append(
                    {
                        **action_projection(action),
                        "target_kind": "action",
                        "target_id": action.action_id,
                        "label": f"{len(action.calls)} 项操作",
                    }
                )
            return {"items": items, "next_cursor": rows[19][0] if len(rows) > 20 else None}

        return await self._submit(read)

    async def detail(self, action_id: str) -> JsonObject | None:
        """读取指定目标的完整刺激、行动回执、当前版本摘要与最近 32 条人工评价。"""

        def read(connection: sqlite3.Connection) -> JsonObject | None:
            context = read_context(connection, action_id)
            if context is None:
                return None
            return {
                **context,
                "revision": _revision(context),
                "feedback": _history(connection, action_id),
            }

        return await self._submit(read)

    async def submit(
        self, request_id: str, action_id: str, revision: str, value: HumanFeedbackLike
    ) -> None:
        """核验审查版本后原子保存人工评价并入队前台可靠投递（同请求身份幂等）。"""
        context = await self._submit(lambda connection: read_context(connection, action_id))
        if context is None:
            raise ControlError("找不到这次行动。", code="review_missing")
        prepared_revision = _revision(context)
        target_kind, target_id = _target(action_id)
        source: JsonObject = {
            "source": "human_feedback",
            "request_id": request_id,
            "action_id": action_id if target_kind == "action" else None,
            "target_kind": target_kind,
            "target_id": target_id,
            "revision": revision,
            "rating": value.rating,
            "comment": value.comment,
        }
        stimuli = context["stimuli"]
        assert isinstance(stimuli, list)
        stimulus_references: list[JsonValue] = []
        for stimulus in stimuli:
            assert isinstance(stimulus, dict)
            stimulus_references.append(
                {
                    "input_id": stimulus["input_id"],
                    "evidence_ref": {"id": stimulus["input_id"], "version": 1},
                }
            )
        source["input_ids"] = [item["input_id"] for item in stimuli if isinstance(item, dict)]
        source["turn_id"] = context["turn_id"]
        reviewed_context = {**context, "stimuli": stimulus_references}
        payload = encode_json({**source, "reviewed_context": reviewed_context}).decode()
        identity = "human-feedback:" + request_id
        rating_label = "好" if value.rating == "good" else "坏"

        def write(connection: sqlite3.Connection) -> None:
            with connection:
                connection.execute("BEGIN IMMEDIATE")
                existing = evidence.get_evidence(connection, identity, version=1)
                if existing is not None:
                    if existing.source_json != encode_json(source).decode():
                        raise ControlError("评价身份对应不同参数。", code="control_conflict")
                    return
                current = read_context(connection, action_id)
                if (
                    prepared_revision != revision
                    or current is None
                    or _revision(current) != revision
                ):
                    raise ControlError("行动材料已更新，请重新阅读后评价。", code="stale_revision")
                target = current["target"]
                if not isinstance(target, dict) or target["state"] in (
                    "running",
                    "prepared",
                    "started",
                ):
                    raise ControlError("请等待这次行动结束后再评价。", code="review_running")
                snapshot = EvidenceSnapshot(
                    evidence_id=identity,
                    version=1,
                    kind="human_feedback",
                    text=payload,
                    source_json=encode_json(source).decode(),
                    occurred_at=time.time(),
                    summary=f"人工评价：{rating_label}。{value.comment}",
                )
                feedback.record_human_feedback(connection, snapshot)
                connection.execute(
                    "INSERT INTO human_feedback_links("
                    "evidence_id, version, target_kind, target_id, created_at) "
                    "VALUES (?, 1, ?, ?, ?)",
                    (identity, target_kind, target_id, snapshot.occurred_at),
                )

        await self._submit(write, logical_bytes=len(payload.encode()), control=True, writing=True)

    async def media(self, action_id: str, media_id: str) -> tuple[bytes, str] | None:
        """读取审查目标所关联的外部媒体字节；若历史临时媒体已过期清理则优雅返回 ``None``。"""

        def read(connection: sqlite3.Connection) -> tuple[bytes, str] | None:
            context = read_context(connection, action_id)
            if context is None:
                return None
            stimuli = context["stimuli"]
            assert isinstance(stimuli, list)
            for stimulus in stimuli:
                assert isinstance(stimulus, dict)
                references = stimulus["media"]
                assert isinstance(references, list)
                for reference in references:
                    assert isinstance(reference, dict)
                    if reference["media_id"] != media_id:
                        continue
                    data = media_storage.read_media(connection, media_id)
                    if data is None:
                        return None
                    kind = reference["media_type"]
                    assert isinstance(kind, str)
                    return data, kind
            return None

        return await self._submit(read)
