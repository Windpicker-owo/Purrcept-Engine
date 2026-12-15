"""持久化前台会话、刺激收件箱调度、失败轮次和容量锚点。

准入模块登记输入及其初始阶段。注意评估通过 decide_inputs 提交分级并折叠积压，
前台调度随后领取收件箱。折叠提示与外部待办输入共用收件箱配额。
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from typing import cast
from uuid import uuid4

from purrcept_core.models import MessageRole, TextBlock

from purrcept_engine.domain.context.capacity import UsageAnchor
from purrcept_engine.domain.context.checkpoints import decode_checkpoint
from purrcept_engine.domain.inputs.content import PRESENTATION_KEY, InputPresentation
from purrcept_engine.domain.inputs.models import InputContext
from purrcept_engine.domain.subject.models import (
    AttentionLevel,
    InputProcessing,
    InputStage,
    MinimumWakeAssessment,
    SessionRecord,
    SessionScope,
    TurnOutcome,
    TurnRecord,
)
from purrcept_engine.errors import SessionVersionChanged, StorageError
from purrcept_engine.infrastructure.sqlite import activities as activity_storage
from purrcept_engine.infrastructure.sqlite import evidence as evidence_storage
from purrcept_engine.infrastructure.sqlite import execution as execution_storage
from purrcept_engine.infrastructure.sqlite import media as media_storage
from purrcept_engine.infrastructure.sqlite.rows import (
    as_float,
    as_int,
    as_opt_float,
    as_opt_text,
    as_text,
)
from purrcept_engine.serialization import encode
from purrcept_engine.values import JsonObject, JsonValue, decode_object

SCHEMA = (
    "CREATE TABLE input_processing ("
    "input_id TEXT PRIMARY KEY REFERENCES inputs(input_id) ON DELETE CASCADE, "
    "version INTEGER NOT NULL, "
    "stage TEXT NOT NULL, "
    "reason TEXT NOT NULL, "
    "attention_request_id TEXT, "
    "admitted_at REAL NOT NULL)",
    "CREATE TABLE minimum_wake_assessments ("
    "batch_id TEXT PRIMARY KEY, "
    "expected_json TEXT NOT NULL, "
    "owner_id TEXT NOT NULL, "
    "observed_generation INTEGER NOT NULL, "
    "state TEXT NOT NULL, "
    "level TEXT, "
    "reason TEXT, "
    "request_id TEXT, "
    "created_at REAL NOT NULL DEFAULT 0)",
    "CREATE INDEX minimum_wake_pending ON minimum_wake_assessments(owner_id, state)",
    "CREATE TABLE subject_sessions ("
    "scope TEXT PRIMARY KEY CHECK(scope = 'foreground'), "
    "version INTEGER NOT NULL, "
    "checkpoint_json TEXT, "
    "active_turn TEXT, "
    "home_snapshot_json TEXT, "
    "bookmarks_json TEXT)",
    "CREATE TABLE session_media ("
    "scope TEXT NOT NULL REFERENCES subject_sessions(scope) ON DELETE CASCADE, "
    "media_id TEXT NOT NULL, "
    "PRIMARY KEY(scope, media_id))",
    "CREATE TABLE subject_turns ("
    "turn_id TEXT PRIMARY KEY, "
    "scope TEXT NOT NULL CHECK(scope = 'foreground'), "
    "session_version INTEGER NOT NULL, "
    "generation INTEGER NOT NULL, "
    "state TEXT NOT NULL, "
    "started_at REAL NOT NULL, "
    "finished_at REAL, "
    "error_json TEXT)",
    "CREATE INDEX subject_turns_started ON subject_turns(started_at)",
    "CREATE TABLE turn_inputs ("
    "turn_id TEXT NOT NULL REFERENCES subject_turns(turn_id) ON DELETE CASCADE, "
    "ordinal INTEGER NOT NULL, "
    "input_id TEXT NOT NULL REFERENCES inputs(input_id) ON DELETE CASCADE, "
    "PRIMARY KEY(turn_id, ordinal))",
    "CREATE INDEX turn_inputs_input ON turn_inputs(input_id)",
    "CREATE TABLE failed_turns ("
    "turn_id TEXT PRIMARY KEY REFERENCES subject_turns(turn_id) ON DELETE CASCADE, "
    "presented_in TEXT REFERENCES subject_turns(turn_id) ON DELETE SET NULL)",
)

_CURRENT_CALL_SQL = (
    "(c.state IN ('prepared','started') OR (c.state='unknown' AND EXISTS("
    "SELECT 1 FROM call_results r WHERE r.call_id=c.call_id AND "
    "r.revision=c.receipt_revision AND r.finished_at>?)))"
)


def _check_scope(scope: str) -> SessionScope:
    if scope != "foreground":
        raise ValueError(f"不支持的会话作用域：{scope!r}（仅支持 foreground）。")
    return "foreground"


def register_input(
    connection: sqlite3.Connection, input_id: str, stage: InputStage, reason: str
) -> None:
    """在输入准入事务内登记该输入的初始收件箱调度阶段。"""
    connection.execute(
        "INSERT INTO input_processing(input_id, version, stage, reason, admitted_at) "
        "VALUES (?, 1, ?, ?, ?)",
        (input_id, stage, reason, time.time()),
    )


def processing(connection: sqlite3.Connection, input_id: str) -> InputProcessing | None:
    """读取指定输入的当前调度阶段、乐观锁版本与注意判断原因。"""
    row: tuple[object, ...] | None = connection.execute(
        "SELECT version, stage, reason, attention_request_id, admitted_at "
        "FROM input_processing WHERE input_id = ?",
        (input_id,),
    ).fetchone()
    if row is None:
        return None
    stage = as_text(row[1])
    if stage not in (
        "attention",
        "priority",
        "assessing",
        "submitted",
        "foreground",
        "claimed",
        "processing",
        "processed",
        "failed",
    ):
        raise StorageError("输入处置状态无效。", code="invalid_record")
    return InputProcessing(
        input_id,
        as_int(row[0]),
        stage,
        as_text(row[2]),
        as_opt_text(row[3]),
        as_float(row[4]),
    )


def pending_ids(connection: sqlite3.Connection, stage: InputStage, limit: int) -> tuple[str, ...]:
    """按接管顺序返回处于指定阶段的待处理输入身份列表。"""
    rows: list[tuple[object, ...]] = connection.execute(
        "SELECT p.input_id FROM pending_inputs p JOIN input_processing s USING(input_id) "
        "WHERE s.stage = ? ORDER BY p.sequence LIMIT ?",
        (stage, limit),
    ).fetchall()
    return tuple(as_text(row[0]) for row in rows)


def pending_input_usage(connection: sqlite3.Connection) -> tuple[int, int]:
    """读取准入和折叠事务共用的全局待办条数与逻辑字节用量。"""
    count, used = connection.execute(
        "SELECT count(*), coalesce(sum(i.logical_bytes), 0) "
        "FROM pending_inputs p JOIN inputs i USING(input_id)"
    ).fetchone()
    return as_int(count), as_int(used)


def submit_inputs(
    connection: sqlite3.Connection,
    expected: tuple[InputProcessing, ...],
    *,
    minimum_wake: bool,
) -> bool:
    """CAS 提交一批缓存输入至收件箱，高价值批次直接标为 foreground。"""
    if not expected or any(item.stage not in ("attention", "priority") for item in expected):
        raise ValueError("提交需要尚未交接的非空输入批次。")
    if minimum_wake != any(item.stage == "priority" for item in expected):
        raise ValueError("最低唤起必须由本批可信高价值输入建立。")
    with connection:
        connection.execute("BEGIN IMMEDIATE")
        if any(processing(connection, item.input_id) != item for item in expected):
            return False
        for item in expected:
            connection.execute(
                "UPDATE input_processing SET version=version+1, stage=?, reason=? WHERE input_id=?",
                (
                    "foreground" if minimum_wake else "assessing",
                    "trusted.batch_wake" if minimum_wake else "attention.pending",
                    item.input_id,
                ),
            )
    return True


def _wake_requested(connection: sqlite3.Connection) -> bool:
    row: tuple[object, ...] | None = connection.execute(
        "SELECT 1 FROM pending_inputs p JOIN input_processing s USING(input_id) "
        "WHERE s.stage IN ('priority','foreground') LIMIT 1"
    ).fetchone()
    return row is not None


def _inbox_ids(connection: sqlite3.Connection) -> tuple[str, ...]:
    rows: list[tuple[object, ...]] = connection.execute(
        "SELECT p.input_id FROM pending_inputs p JOIN input_processing s USING(input_id) "
        "WHERE s.stage IN ('attention','priority','assessing','submitted','foreground') "
        "ORDER BY p.sequence"
    ).fetchall()
    return tuple(as_text(row[0]) for row in rows)


def take_foreground_inputs(
    connection: sqlite3.Connection,
) -> tuple[tuple[str, ...], frozenset[str]]:
    """在 claimed 覆盖处理阶段前保留唤醒来源，整批输入仍按原顺序交给主脑。"""
    wake_ids = frozenset(
        as_text(row[0])
        for row in connection.execute(
            "SELECT p.input_id FROM pending_inputs p JOIN input_processing s USING(input_id) "
            "WHERE s.stage IN ('priority','foreground')"
        )
    )
    if not wake_ids:
        return (), wake_ids
    ids = _inbox_ids(connection)
    for input_id in ids:
        connection.execute(
            "UPDATE input_processing SET version=version+1, stage='claimed' WHERE input_id=?",
            (input_id,),
        )
    return ids, wake_ids


def absorb_turn_inputs(connection: sqlite3.Connection, turn_id: str) -> tuple[str, ...]:
    """存在唤醒级刺激时将收件箱原子并入正在运行的前台轮次。"""
    row: tuple[object, ...] | None = connection.execute(
        "SELECT t.state='running' AND t.scope='foreground' AND s.active_turn=t.turn_id "
        "FROM subject_turns t LEFT JOIN subject_sessions s ON s.scope=t.scope "
        "WHERE t.turn_id=?",
        (turn_id,),
    ).fetchone()
    if row is None:
        raise StorageError("中途接管引用不存在的轮次。", code="invalid_record")
    if row[0] != 1 or not _wake_requested(connection):
        return ()
    ids = _inbox_ids(connection)
    ordinal_row: tuple[object, ...] = connection.execute(
        "SELECT COALESCE(MAX(ordinal)+1, 0) FROM turn_inputs WHERE turn_id=?", (turn_id,)
    ).fetchone()
    ordinal = as_int(ordinal_row[0])
    for offset, input_id in enumerate(ids):
        connection.execute(
            "INSERT INTO turn_inputs VALUES(?,?,?)", (turn_id, ordinal + offset, input_id)
        )
        connection.execute(
            "UPDATE input_processing SET version=version+1, stage='processing' WHERE input_id=?",
            (input_id,),
        )
    return ids


OBSERVE_OVERFLOW_EVENT = "observe.overflow"
_OBSERVE_CAPPED_REASON = "observe.inbox_capped"


def _observe_overflow_fingerprint(source: tuple[str, str, str], input_id: str) -> str:
    """生成与既有数据库兼容的折叠提示指纹。"""
    return hashlib.sha256(
        json.dumps([*source, OBSERVE_OVERFLOW_EVENT, input_id], separators=(",", ":")).encode(
            "utf-8"
        )
    ).hexdigest()


def is_observe_overflow(
    event_kind: str, source: tuple[str, str, str], input_id: str, fingerprint: str
) -> bool:
    """验证记录是否由收件箱折叠生成。"""
    # 准入指纹使用不同结构的输入事实。插件可提供同名事件和任意上下文，
    # 但不能通过准入口写入折叠提示的指纹。
    return event_kind == OBSERVE_OVERFLOW_EVENT and fingerprint == _observe_overflow_fingerprint(
        source, input_id
    )


def _source_label(context_json: str) -> str | None:
    """从已保存的输入布局读取可复用的单行来源名称。"""
    try:
        fields = decode_object(context_json.encode("utf-8"))
        details_raw = fields.get("details_json")
        if isinstance(details_raw, str):
            details = decode_object(details_raw.encode("utf-8"))
            presentation = details.get(PRESENTATION_KEY)
            if isinstance(presentation, dict):
                raw_source = presentation.get("source")
                if isinstance(raw_source, str):
                    source = raw_source.strip()
                    if source and "\r" not in source and "\n" not in source:
                        return source
    except ValueError:
        return None
    return None


def _prior_dropped_count(context_json: str) -> int:
    """读取已有折叠提示的累计条数，缺失或非法计数按零处理。"""
    try:
        fields = decode_object(context_json.encode("utf-8"))
        details_raw = fields.get("details_json")
        if isinstance(details_raw, str):
            details = decode_object(details_raw.encode("utf-8"))
            dropped = details.get("dropped_count")
            if isinstance(dropped, int) and not isinstance(dropped, bool) and dropped > 0:
                return dropped
    except ValueError:
        return 0
    return 0


def _compact_observed_inbox(
    connection: sqlite3.Connection,
    input_ids: tuple[str, ...],
    limit: int,
    max_input_bytes: int,
) -> None:
    """保留各来源最近的 observe 原文，并在同一事务内更新折叠提示。"""
    sources: list[tuple[str, str, str]] = []
    seen: set[tuple[str, str, str]] = set()
    for input_id in input_ids:
        row: tuple[object, ...] | None = connection.execute(
            "SELECT adapter_id, account_id, conversation_id FROM inputs WHERE input_id=?",
            (input_id,),
        ).fetchone()
        if row is None:
            continue
        key = (as_text(row[0]), as_text(row[1]), as_text(row[2]))
        if key not in seen:
            seen.add(key)
            sources.append(key)

    for source in sources:
        adapter_id, account_id, conversation_id = source
        rows: list[tuple[object, ...]] = connection.execute(
            "SELECT p.sequence, p.input_id, i.event_kind, i.occurred_at, i.received_at, "
            "i.context_json, i.fingerprint FROM pending_inputs p "
            "JOIN input_processing s USING(input_id) "
            "JOIN inputs i USING(input_id) "
            "LEFT JOIN peer_inputs peer USING(input_id) "
            "WHERE s.stage=? AND peer.input_id IS NULL "
            "AND i.adapter_id=? AND i.account_id=? AND i.conversation_id=? "
            "ORDER BY p.sequence",
            ("submitted", *source),
        ).fetchall()
        notices: list[tuple[int, str, str, str, str]] = []
        normals: list[tuple[int, str, str, str, str]] = []
        for row in rows:
            entry = (
                as_int(row[0]),
                as_text(row[1]),
                as_text(row[3]),
                as_text(row[4]),
                as_text(row[5]),
            )
            if is_observe_overflow(as_text(row[2]), source, entry[1], as_text(row[6])):
                notices.append(entry)
            else:
                normals.append(entry)
        if len(normals) <= limit:
            continue
        to_drop = normals[:-limit]
        total_dropped = sum(_prior_dropped_count(item[4]) for item in notices) + len(to_drop)
        anchor_seq, _, occurred_at, received_at, _ = to_drop[-1]

        presentation_source: str | None = None
        for item in (*reversed(to_drop), *reversed(notices)):
            presentation_source = _source_label(item[4])
            if presentation_source is not None:
                break
        display_source = presentation_source or adapter_id

        for _, old_id, _, _, _ in (*notices, *to_drop):
            connection.execute("DELETE FROM pending_inputs WHERE input_id=?", (old_id,))
            connection.execute(
                "UPDATE input_processing SET version=version+1, stage=?, reason=? WHERE input_id=?",
                ("processed", _OBSERVE_CAPPED_REASON, old_id),
            )

        notice_text = (
            f"收件箱观察上限折叠提示：来源 {display_source}（{conversation_id}）共有 "
            f"{total_dropped} 条更早的 observe 刺激已跳过未展开（仅保留最近 {limit} 条原文）。"
            "完整历史记录仍保留在数据库中，如需回溯可查询对应会话记录。"
        )
        details: JsonObject = {
            "kind": "observe_overflow",
            "adapter_id": adapter_id,
            "account_id": account_id,
            "conversation_id": conversation_id,
            "dropped_count": total_dropped,
            "retained_limit": limit,
        }
        if presentation_source is not None:
            details[PRESENTATION_KEY] = InputPresentation(
                presentation_source, (TextBlock(notice_text),)
            ).to_json()
        context = InputContext(details_json=encode(details))
        context_json = encode(context)
        logical_bytes = len(notice_text.encode("utf-8")) + len(context.details_json.encode("utf-8"))
        notice_id = uuid4().hex
        fingerprint = _observe_overflow_fingerprint(source, notice_id)

        # 先释放被折叠原文和旧提示的配额。提示只替换一个名额，但正文可能
        # 超过释放的字节数，因此用整个收件箱的剩余额度决定是否交付提示。
        _, used = pending_input_usage(connection)
        fits = used + logical_bytes <= max_input_bytes
        connection.execute(
            "INSERT INTO inputs ("
            "input_id, adapter_id, account_id, conversation_id, event_kind, native_event_id, "
            "sender_id, display_name, text, occurred_at, received_at, logical_bytes, "
            "context_json, dedup_key, fingerprint"
            ") VALUES (?, ?, ?, ?, ?, NULL, NULL, NULL, ?, ?, ?, ?, ?, NULL, ?)",
            (
                notice_id,
                adapter_id,
                account_id,
                conversation_id,
                OBSERVE_OVERFLOW_EVENT,
                notice_text,
                occurred_at,
                received_at,
                logical_bytes,
                context_json,
                fingerprint,
            ),
        )
        if fits:
            connection.execute(
                "INSERT INTO pending_inputs(sequence, input_id) VALUES (?, ?)",
                (anchor_seq, notice_id),
            )
        register_input(
            connection, notice_id, "submitted" if fits else "processed", _OBSERVE_CAPPED_REASON
        )


def decide_inputs(
    connection: sqlite3.Connection,
    expected: tuple[InputProcessing, ...],
    level: AttentionLevel,
    reason: str,
    *,
    request_id: str | None,
    max_input_bytes: int,
    observe_per_source_limit: int | None = None,
) -> bool:
    """CAS 采用注意模型对批次的 observe / wake / urgent 分级结论。"""
    if not expected or any(item.stage != "assessing" for item in expected):
        raise ValueError("注意提交需要已进入主脑收件箱的非空批次。")
    if level not in ("observe", "wake", "urgent"):
        raise ValueError("注意级别无效。")
    if observe_per_source_limit is not None and (
        isinstance(observe_per_source_limit, bool)
        or not isinstance(observe_per_source_limit, int)
        or observe_per_source_limit <= 0
    ):
        raise ValueError("单来源 observe 留存上限必须是正整数或 None。")
    with connection:
        connection.execute("BEGIN IMMEDIATE")
        if any(processing(connection, item.input_id) != item for item in expected):
            return False
        for item in expected:
            connection.execute(
                "UPDATE input_processing SET version=version+1, stage=?, reason=?, "
                "attention_request_id=? WHERE input_id=?",
                (
                    "submitted" if level == "observe" else "foreground",
                    reason,
                    request_id,
                    item.input_id,
                ),
            )
        if level == "observe" and observe_per_source_limit is not None:
            _compact_observed_inbox(
                connection,
                tuple(item.input_id for item in expected),
                observe_per_source_limit,
                max_input_bytes,
            )
    return True


def register_minimum_wake_assessment(
    connection: sqlite3.Connection,
    expected: tuple[InputProcessing, ...],
    *,
    owner_id: str,
    observed_generation: int,
) -> bool:
    """登记保底唤醒批次在主脑忙碌期的一次紧急抢占升级评估任务。"""
    if (
        not expected
        or any(item.stage != "foreground" for item in expected)
        or not owner_id
        or observed_generation <= 0
    ):
        raise ValueError("最低唤起升级必须绑定整批待处理输入和有效旧生成。")
    with connection:
        connection.execute("BEGIN IMMEDIATE")
        if any(processing(connection, item.input_id) != item for item in expected):
            return False
        cursor = connection.execute(
            "INSERT OR IGNORE INTO minimum_wake_assessments("
            "batch_id, expected_json, owner_id, observed_generation, state, created_at) "
            "VALUES (?, ?, ?, ?, 'pending', ?)",
            (
                expected[0].input_id,
                encode({"inputs": expected}),
                owner_id,
                observed_generation,
                time.time(),
            ),
        )
        return cursor.rowcount == 1


def minimum_wake_assessments(
    connection: sqlite3.Connection, owner_id: str, *, limit: int
) -> tuple[MinimumWakeAssessment, ...]:
    """读取当前宿主尚未完成的保底唤醒升级评估列表。"""
    rows: list[tuple[object, ...]] = connection.execute(
        "SELECT batch_id, expected_json, observed_generation FROM minimum_wake_assessments "
        "WHERE owner_id = ? AND state = 'pending' ORDER BY rowid LIMIT ?",
        (owner_id, limit),
    ).fetchall()
    result: list[MinimumWakeAssessment] = []
    for row in rows:
        decoded = decode_object(as_text(row[1]).encode("utf-8")).get("inputs")
        if not isinstance(decoded, list) or not decoded:
            raise StorageError("升级判断批次材料损坏。", code="invalid_record")
        expected: list[InputProcessing] = []
        for item in decoded:
            if not isinstance(item, dict) or item.get("stage") != "foreground":
                raise StorageError("升级判断输入版本损坏。", code="invalid_record")
            expected.append(
                InputProcessing(
                    as_text(item.get("input_id")),
                    as_int(item.get("version")),
                    "foreground",
                    as_text(item.get("reason")),
                    as_opt_text(item.get("attention_request_id")),
                    as_float(item.get("admitted_at")),
                )
            )
        result.append(
            MinimumWakeAssessment(as_text(row[0]), tuple(expected), owner_id, as_int(row[2]))
        )
    return tuple(result)


def finish_minimum_wake_assessment(
    connection: sqlite3.Connection,
    assessment: MinimumWakeAssessment,
    level: AttentionLevel,
    reason: str,
    *,
    request_id: str | None,
) -> bool:
    """CAS 提交保底唤醒升级评估结论，仅在原批次仍完整停留收件箱时返回 True。"""
    if level not in ("observe", "wake", "urgent"):
        raise ValueError("注意级别无效。")
    with connection:
        connection.execute("BEGIN IMMEDIATE")
        cursor = connection.execute(
            "UPDATE minimum_wake_assessments "
            "SET state='completed', level=?, reason=?, request_id=? "
            "WHERE batch_id=? AND owner_id=? AND observed_generation=? AND expected_json=? "
            "AND state='pending'",
            (
                level,
                reason,
                request_id,
                assessment.batch_id,
                assessment.owner_id,
                assessment.observed_generation,
                encode({"inputs": assessment.expected}),
            ),
        )
        if cursor.rowcount != 1 or any(
            processing(connection, item.input_id) != item for item in assessment.expected
        ):
            return False
        for item in assessment.expected:
            connection.execute(
                "UPDATE input_processing SET version=version+1, reason=?, attention_request_id=? "
                "WHERE input_id=?",
                (reason, request_id, item.input_id),
            )
        return True


def session_state(connection: sqlite3.Connection, scope: SessionScope) -> SessionRecord:
    """只读会话版本号、在途轮次及轻量的 HOME 快照与书签元数据（不加载完整检查点正文）。"""
    checked = _check_scope(scope)
    row: tuple[object, ...] | None = connection.execute(
        "SELECT version, active_turn, home_snapshot_json, bookmarks_json "
        "FROM subject_sessions WHERE scope = ?",
        (checked,),
    ).fetchone()
    if row is None:
        return SessionRecord(checked, 0, None, None)
    return SessionRecord(
        checked,
        as_int(row[0]),
        None,
        as_opt_text(row[1]),
        as_opt_text(row[2]),
        as_opt_text(row[3]),
    )


def session(connection: sqlite3.Connection, scope: SessionScope) -> SessionRecord:
    """读取前台连续会话版本、完整还原后的 Core 检查点、冻结 HOME 快照与压缩书签。"""
    checked = _check_scope(scope)
    row: tuple[object, ...] | None = connection.execute(
        "SELECT version, checkpoint_json, active_turn, home_snapshot_json, bookmarks_json "
        "FROM subject_sessions WHERE scope = ?",
        (checked,),
    ).fetchone()
    if row is None:
        return SessionRecord(checked, 0, None, None)
    encoded = as_opt_text(row[1])
    return SessionRecord(
        checked,
        as_int(row[0]),
        None if encoded is None else media_storage.restore_core_media(connection, encoded),
        as_opt_text(row[2]),
        as_opt_text(row[3]),
        as_opt_text(row[4]),
    )


def begin_turn(
    connection: sqlite3.Connection,
    turn_id: str,
    scope: SessionScope,
    expected_version: int,
    generation: int,
    input_ids: tuple[str, ...],
) -> TurnRecord:
    """原子核对会话版本、锁定在途轮次并接管初始输入批次。"""
    checked = _check_scope(scope)
    with connection:
        connection.execute("BEGIN IMMEDIATE")
        current = session_state(connection, checked)
        if current.active_turn is not None:
            raise StorageError("会话已有在途处理。", code="session_conflict")
        if current.version != expected_version:
            raise SessionVersionChanged()
        for input_id in input_ids:
            item = processing(connection, input_id)
            if item is None or item.stage not in ("priority", "foreground", "claimed"):
                raise StorageError("输入不再具有前台交接资格。", code="input_conflict")
        connection.execute(
            "INSERT INTO subject_sessions(scope, version, active_turn) VALUES (?, ?, ?) "
            "ON CONFLICT(scope) DO UPDATE SET active_turn = excluded.active_turn",
            (checked, expected_version, turn_id),
        )
        started = time.time()
        connection.execute(
            "INSERT INTO subject_turns("
            "turn_id, scope, session_version, generation, state, started_at) "
            "VALUES (?, ?, ?, ?, 'running', ?)",
            (turn_id, checked, expected_version, generation, started),
        )
        for ordinal, input_id in enumerate(input_ids):
            connection.execute(
                "INSERT INTO turn_inputs VALUES (?, ?, ?)", (turn_id, ordinal, input_id)
            )
            connection.execute(
                "UPDATE input_processing SET version=version+1, stage='processing' "
                "WHERE input_id=?",
                (input_id,),
            )
    return TurnRecord(
        turn_id, checked, expected_version, generation, "running", input_ids, started, None, None
    )


def _accepted_failure_ids(value: object) -> tuple[str, ...] | None:
    if not isinstance(value, (tuple, list)):
        return None
    items = cast(tuple[object, ...] | list[object], value)
    if not all(isinstance(item, str) for item in items):
        return None
    return tuple(cast(str, item) for item in items)


def _session_message_count(connection: sqlite3.Connection, scope: SessionScope) -> int:
    """读取当前已提交检查点的消息条数（不展开外部媒体字节）。"""
    row: tuple[object, ...] | None = connection.execute(
        "SELECT checkpoint_json FROM subject_sessions WHERE scope = ?", (scope,)
    ).fetchone()
    if row is None or row[0] is None:
        return 0
    raw = decode_object(as_text(row[0]).encode("utf-8"))
    history = raw.get("history")
    if not isinstance(history, dict):
        raise StorageError("已保存会话检查点缺少 history 对象。", code="invalid_record")
    messages = history.get("messages")
    if not isinstance(messages, list):
        raise StorageError("已保存会话检查点缺少 messages 列表。", code="invalid_record")
    return len(messages)


def finish_turn(
    connection: sqlite3.Connection,
    turn: TurnRecord,
    outcome: TurnOutcome,
    *,
    checkpoint_json: str | None,
    error_json: str | None,
    accepted_failures: tuple[str, ...] = (),
    released_inputs: tuple[str, ...] = (),
    clear_home_snapshot: bool = False,
    home_snapshot_json: str | None = None,
    bookmarks_json: str | None = None,
) -> SessionRecord:
    """原子提交轮次终态：成功时安装新检查点，失败时记录待承接失败并可释放未回应中途输入。"""
    checked = _check_scope(turn.scope)
    if outcome == "running" or (outcome == "succeeded") != (checkpoint_json is not None):
        raise ValueError("只有成功终态可安装候选检查点。")
    if released_inputs and outcome == "succeeded":
        raise ValueError("成功轮次已回应全部中途输入，不能释放。")
    if error_json is not None:
        decode_object(error_json.encode("utf-8"))
    checkpoint = None
    expected_failures = tuple(accepted_failures)
    if expected_failures:
        if outcome != "succeeded" or checkpoint_json is None:
            raise ValueError("只有成功轮次可以确认承接失败经历。")
        checkpoint = decode_checkpoint(checkpoint_json)
        if not checkpoint.history.turn_boundaries:
            raise ValueError("成功历史初始材料没有携带待承接的失败身份。")

    with connection:
        connection.execute("BEGIN IMMEDIATE")
        current = session_state(connection, checked)
        if current.version != turn.session_version or current.active_turn != turn.turn_id:
            raise StorageError("会话提交已失去原版本资格。", code="session_conflict")
        if expected_failures:
            assert checkpoint is not None
            boundaries = checkpoint.history.turn_boundaries
            prev_boundary = boundaries[-2] if len(boundaries) > 1 else 0
            # Note: 历史摘要不占伪 turn_boundary，旧历史压缩到尾部时上一版检查点消息条数
            # 会大于最后边界；本轮初始 USER 消息始终紧接在上一版已提交消息之后。
            start = max(_session_message_count(connection, checked), prev_boundary)
            if start >= len(checkpoint.history.messages):
                raise ValueError("成功历史初始材料没有携带待承接的失败身份。")
            initial = checkpoint.history.messages[start]
            if (
                initial.role is not MessageRole.USER
                or _accepted_failure_ids(initial.metadata.get("accepted_failures"))
                != expected_failures
            ):
                raise ValueError("成功历史初始材料没有携带待承接的失败身份。")
        actual_turn = get_turn(connection, turn.turn_id)
        if actual_turn is None:
            raise StorageError("活动轮次缺少权威记录。", code="invalid_record")
        absorbed = set(actual_turn.input_ids) - set(turn.input_ids)
        if any(input_id not in absorbed for input_id in released_inputs):
            raise StorageError("释放的输入不是本轮中途接管的输入。", code="input_conflict")
        for failure_id in accepted_failures:
            row: tuple[object, ...] | None = connection.execute(
                "SELECT t.scope, f.presented_in FROM failed_turns f "
                "JOIN subject_turns t USING(turn_id) WHERE f.turn_id = ?",
                (failure_id,),
            ).fetchone()
            if row != (checked, None):
                raise StorageError("失败经历已经交接或不属于本会话。", code="session_conflict")
        version = current.version
        if checkpoint_json is not None:
            stored, media_ids = media_storage.intern_core_media(connection, checkpoint_json)
            version += 1
            next_home = (
                home_snapshot_json
                if clear_home_snapshot or home_snapshot_json is not None
                else current.home_snapshot_json
            )
            next_bookmarks = (
                bookmarks_json if bookmarks_json is not None else current.bookmarks_json
            )
            connection.execute(
                "UPDATE subject_sessions "
                "SET version=?, checkpoint_json=?, home_snapshot_json=?, bookmarks_json=? "
                "WHERE scope=?",
                (version, stored, next_home, next_bookmarks, checked),
            )
            connection.execute("DELETE FROM session_media WHERE scope=?", (checked,))
            connection.executemany(
                "INSERT INTO session_media VALUES (?, ?)", ((checked, mid) for mid in media_ids)
            )
        connection.execute(
            "UPDATE subject_sessions SET active_turn = NULL WHERE scope = ?", (checked,)
        )
        connection.execute(
            "UPDATE subject_turns SET state=?, finished_at=?, error_json=? WHERE turn_id=?",
            (outcome, time.time(), error_json, turn.turn_id),
        )
        released = set(released_inputs)
        for input_id in actual_turn.input_ids:
            if input_id in released:
                connection.execute(
                    "DELETE FROM turn_inputs WHERE turn_id=? AND input_id=?",
                    (turn.turn_id, input_id),
                )
                connection.execute(
                    "UPDATE input_processing SET version=version+1, stage='foreground' "
                    "WHERE input_id=?",
                    (input_id,),
                )
                continue
            connection.execute(
                "UPDATE input_processing SET version=version+1, stage=?, reason=? WHERE input_id=?",
                ("processed" if outcome == "succeeded" else "failed", outcome, input_id),
            )
            connection.execute("DELETE FROM pending_inputs WHERE input_id=?", (input_id,))
        if outcome != "succeeded":
            connection.execute("INSERT INTO failed_turns(turn_id) VALUES (?)", (turn.turn_id,))
        for failure_id in accepted_failures:
            connection.execute(
                "UPDATE failed_turns SET presented_in=? WHERE turn_id=?", (turn.turn_id, failure_id)
            )
    return session(connection, checked)


def failures(connection: sqlite3.Connection, scope: SessionScope) -> tuple[TurnRecord, ...]:
    """读取指定会话下尚未被后续成功轮次承接的失败轮次列表。"""
    checked = _check_scope(scope)
    rows: list[tuple[object, ...]] = connection.execute(
        "SELECT t.turn_id, t.session_version, t.generation, t.state, t.started_at, "
        "t.finished_at, t.error_json "
        "FROM subject_turns t JOIN failed_turns f USING(turn_id) "
        "WHERE t.scope = ? AND f.presented_in IS NULL ORDER BY t.started_at, t.turn_id",
        (checked,),
    ).fetchall()
    result: list[TurnRecord] = []
    for row in rows:
        state = as_text(row[3])
        if state not in ("failed", "cancelled", "interrupted"):
            raise StorageError("失败经历引用非失败轮次。", code="invalid_record")
        ids: list[tuple[object, ...]] = connection.execute(
            "SELECT input_id FROM turn_inputs WHERE turn_id = ? ORDER BY ordinal", (row[0],)
        ).fetchall()
        result.append(
            TurnRecord(
                as_text(row[0]),
                checked,
                as_int(row[1]),
                as_int(row[2]),
                state,
                tuple(as_text(item[0]) for item in ids),
                as_float(row[4]),
                as_opt_float(row[5]),
                as_opt_text(row[6]),
            )
        )
    return tuple(result)


def get_turn(connection: sqlite3.Connection, turn_id: str) -> TurnRecord | None:
    """按身份读取单个轮次的完整执行记录。"""
    row: tuple[object, ...] | None = connection.execute(
        "SELECT scope, session_version, generation, state, started_at, finished_at, error_json "
        "FROM subject_turns WHERE turn_id = ?",
        (turn_id,),
    ).fetchone()
    if row is None:
        return None
    scope = as_text(row[0])
    state = as_text(row[3])
    if scope != "foreground" or state not in (
        "running",
        "succeeded",
        "failed",
        "cancelled",
        "interrupted",
    ):
        raise StorageError("主体处理身份损坏。", code="invalid_record")
    inputs: list[tuple[object, ...]] = connection.execute(
        "SELECT input_id FROM turn_inputs WHERE turn_id = ? ORDER BY ordinal", (turn_id,)
    ).fetchall()
    return TurnRecord(
        turn_id,
        scope,
        as_int(row[1]),
        as_int(row[2]),
        state,
        tuple(as_text(item[0]) for item in inputs),
        as_float(row[4]),
        as_opt_float(row[5]),
        as_opt_text(row[6]),
    )


def _evidence_inputs(connection: sqlite3.Connection, references: tuple[str, ...]) -> frozenset[str]:
    """根据证据 ID 或片段引用解析其关联的原始输入 ID（供未决计划保护使用）。"""
    if not references:
        return frozenset()
    roots: set[str] = set()
    for ref in references:
        if ref.startswith("slice:"):
            fragment = evidence_storage.get_slice(connection, ref)
            if fragment is not None:
                roots.add(fragment.evidence_id)
        else:
            roots.add(ref)

    identities: set[str] = set()
    for root in roots:
        if connection.execute("SELECT 1 FROM inputs WHERE input_id = ?", (root,)).fetchone():
            identities.add(root)
            continue
        if root.startswith("call:"):
            call_id, sep, _ = root[len("call:") :].rpartition(":")
            if sep and call_id:
                row = connection.execute(
                    "SELECT a.input_id FROM calls c JOIN actions a USING(action_id) "
                    "WHERE c.call_id = ? AND a.input_id IS NOT NULL",
                    (call_id,),
                ).fetchone()
                if row is not None:
                    identities.add(as_text(row[0]))
            continue
        row = connection.execute(
            "SELECT payload_json FROM evidence_items WHERE evidence_id = ? "
            "ORDER BY version DESC LIMIT 1",
            (root,),
        ).fetchone()
        if row is not None:
            payload = decode_object(as_text(row[0]).encode("utf-8"))
            source_raw = payload.get("source_json")
            if isinstance(source_raw, str):
                try:
                    source = decode_object(source_raw.encode("utf-8"))
                except ValueError:
                    continue
                action_id = source.get("action_id")
                if isinstance(action_id, str):
                    arow = connection.execute(
                        "SELECT input_id FROM actions WHERE action_id = ? AND input_id IS NOT NULL",
                        (action_id,),
                    ).fetchone()
                    if arow is not None:
                        identities.add(as_text(arow[0]))
    return frozenset(identities)


def protected_input_ids(
    connection: sqlite3.Connection,
    selected: tuple[str, ...] | None,
    *,
    unknown_since: float,
) -> frozenset[str]:
    """计算当前因在途调用、近期未知回执、活跃活动、未承接失败或未完成计划而受保护的输入集合。"""
    selection = "" if selected is None else " WHERE i.input_id IN (SELECT value FROM json_each(?))"
    rows: list[tuple[object, ...]] = connection.execute(
        "WITH unresolved(input_id) AS ("
        "SELECT a.input_id FROM calls c JOIN actions a ON a.action_id = c.action_id "
        "WHERE " + _CURRENT_CALL_SQL + " UNION "
        "SELECT a.input_id FROM actions a JOIN calls c ON c.action_id = a.action_id "
        "JOIN activity_commands cmd ON cmd.command_id = c.call_id "
        "JOIN activities act ON act.activity_id = cmd.activity_id "
        "WHERE act.state NOT IN ('completed','ended','failed') AND "
        "(cmd.command NOT IN ('pause','resume') OR "
        "cmd.status NOT IN ('confirmed','rejected') OR "
        "cmd.version >= act.control_version) UNION "
        "SELECT t.input_id FROM failed_turns f JOIN turn_inputs t ON t.turn_id = f.turn_id "
        "WHERE f.presented_in IS NULL) "
        "SELECT i.input_id FROM unresolved u JOIN inputs i ON i.input_id = u.input_id" + selection,
        (unknown_since,) if selected is None else (unknown_since, json.dumps(selected)),
    ).fetchall()
    protected = {as_text(row[0]) for row in rows}
    selected_ids = None if selected is None else frozenset(selected)
    plan_rows: list[tuple[object, ...]] = connection.execute(
        "SELECT evidence FROM knowledge_plans WHERE state = 'pending'"
    ).fetchall()
    if plan_rows:
        plan_inputs = _evidence_inputs(connection, tuple(as_text(r[0]) for r in plan_rows))
        protected.update(
            identity for identity in plan_inputs if selected_ids is None or identity in selected_ids
        )
    return frozenset(protected)


def subject_work(connection: sqlite3.Connection, *, unknown_since: float) -> JsonObject:
    """组装主脑当前未决工作视图（待办计划、活跃活动、在途与近期未知调用）。"""
    now = time.time()
    current_session = session_state(connection, "foreground")
    turn = (
        None
        if current_session.active_turn is None
        else get_turn(connection, current_session.active_turn)
    )
    if current_session.active_turn is not None and turn is None:
        raise StorageError("当前会话引用缺失轮次。", code="invalid_record")
    plan_count = as_int(
        connection.execute(
            "SELECT count(*) FROM knowledge_plans WHERE state = 'pending'"
        ).fetchone()[0]
    )
    plans = () if plan_count == 0 else evidence_storage.pending_plans(connection, limit=plan_count)
    activities = activity_storage.activity_records(connection)
    protected = protected_input_ids(connection, None, unknown_since=unknown_since)

    cursor = connection.execute(
        "SELECT action_id FROM actions a WHERE a.state = 'running' OR "
        "EXISTS(SELECT 1 FROM calls c WHERE c.action_id = a.action_id AND "
        + _CURRENT_CALL_SQL
        + ") OR a.input_id IN (SELECT value FROM json_each(?)) ORDER BY created_at, action_id",
        (unknown_since, json.dumps(tuple(sorted(protected)))),
    )
    calls: list[JsonValue] = []
    while rows := cursor.fetchmany(32):
        for row in rows:
            action = execution_storage.get_action(connection, as_text(row[0]))
            if action is None:
                raise StorageError("当前调用投影引用缺失行动。", code="invalid_record")
            for call in action.calls:
                current = call.state in ("prepared", "started") or (
                    call.state == "unknown"
                    and call.finished_at is not None
                    and call.finished_at > unknown_since
                )
                if not current and (action.state != "running" and action.input_id not in protected):
                    continue
                original_ref: JsonObject | None = (
                    {"id": f"call:{call.call_id}:{call.receipt_revision}", "version": 1}
                    if call.receipt_revision > 0
                    else None
                )
                calls.append(
                    {
                        "action_id": action.action_id,
                        "action_state": action.state,
                        "input_id": action.input_id,
                        "call_id": call.call_id,
                        "path": call.path,
                        "target_id": call.target_id,
                        "arguments_json": call.arguments_json,
                        "state": call.state,
                        "receipt_revision": call.receipt_revision,
                        "started_at": call.started_at,
                        "finished_at": call.finished_at,
                        "result_json": call.result_json,
                        "error_type": call.error_type,
                        "error": call.error,
                        "original_ref": original_ref,
                    }
                )
    return {
        "coverage": "all_current_pending_plans; active_activities; "
        "inflight_or_recent_unknown_calls_and_effects_linked_to_unfinished_work",
        "assembled_at": now,
        "foreground_session_version": current_session.version,
        "current_turn": None
        if turn is None
        else {
            "turn_id": turn.turn_id,
            "input_ids": list(turn.input_ids),
            "started_at": turn.started_at,
            "generation": turn.generation,
        },
        "plans": [item.model_dump(mode="json") for item in plans],
        "activities": [
            {
                "activity_id": item.activity_id,
                "version": item.version,
                "goal": item.goal,
                "state": item.state,
                "run_generation": item.run_generation,
                "remaining_seconds": item.remaining_seconds,
                "reconciliation_required": item.needs_reconciliation,
            }
            for item in activities
        ],
        "calls": calls,
    }


def get_usage_anchor(connection: sqlite3.Connection, binding: str) -> UsageAnchor | None:
    """读取指定模型绑定的真实输入 token 用量锚点。"""
    row: tuple[object, ...] | None = connection.execute(
        "SELECT request_id, anchor_json FROM capacity_usage WHERE binding = ?", (binding,)
    ).fetchone()
    if row is None:
        return None
    try:
        value = decode_object(as_text(row[1]).encode("utf-8"))
    except ValueError as error:
        raise StorageError(f"用量锚点编码损坏：{error}", code="invalid_record") from error
    if value.get("type") != "UsageAnchor" or value.get("request_id") != row[0]:
        raise StorageError("用量锚点来源身份不一致。", code="invalid_record")
    if "tail_tokens" not in value:
        return None
    prefix = value.get("prefix")
    if not isinstance(prefix, list):
        raise StorageError("用量锚点前缀形状无效。", code="invalid_record")
    try:
        return UsageAnchor(
            as_text(value.get("request_id")),
            as_text(value.get("compiler")),
            as_text(value.get("static_digest")),
            as_text(value.get("field")),
            tuple(as_text(item) for item in prefix),
            as_int(value.get("input_tokens")),
            as_opt_text(value.get("history_digest")),
            as_int(value.get("tail_tokens")),
        )
    except ValueError as error:
        raise StorageError(f"用量锚点字段损坏：{error}", code="invalid_record") from error


def put_usage_anchor(connection: sqlite3.Connection, binding: str, anchor: UsageAnchor) -> None:
    """为已成功提交的模型请求保存真实输入用量锚点。"""
    encoded = encode(anchor)
    with connection:
        connection.execute("BEGIN IMMEDIATE")
        row: tuple[object, ...] | None = connection.execute(
            "SELECT state FROM model_requests WHERE request_id = ?", (anchor.request_id,)
        ).fetchone()
        if row != ("succeeded",):
            raise StorageError("用量锚点缺少真实成功请求。", code="invalid_record")
        connection.execute(
            "INSERT INTO capacity_usage(binding, request_id, anchor_json) VALUES (?, ?, ?) "
            "ON CONFLICT(binding) DO UPDATE SET request_id = excluded.request_id, "
            "anchor_json = excluded.anchor_json",
            (binding, anchor.request_id, encoded),
        )


def initialize(connection: sqlite3.Connection) -> None:
    """核验会话表列并在启动时恢复上次中断的收件箱和在途轮次状态。"""
    connection.execute("SELECT input_id, stage FROM input_processing LIMIT 0")
    connection.execute(
        "SELECT batch_id, expected_json, owner_id, observed_generation, state, "
        "level, reason, request_id, created_at FROM minimum_wake_assessments LIMIT 0"
    )
    connection.execute(
        "SELECT scope, version, checkpoint_json, active_turn, home_snapshot_json, bookmarks_json "
        "FROM subject_sessions LIMIT 0"
    )
    connection.execute("SELECT scope, media_id FROM session_media LIMIT 0")
    connection.execute("SELECT turn_id, scope, state FROM subject_turns LIMIT 0")
    connection.execute("SELECT turn_id, ordinal, input_id FROM turn_inputs LIMIT 0")
    connection.execute("SELECT turn_id, presented_in FROM failed_turns LIMIT 0")

    now = time.time()
    connection.execute("UPDATE minimum_wake_assessments SET state='expired' WHERE state='pending'")
    connection.execute(
        "UPDATE input_processing SET version=version+1, stage='foreground' WHERE stage='claimed'"
    )
    connection.execute(
        "UPDATE input_processing SET version=version+1, stage='attention' WHERE stage='assessing'"
    )
    running_turns: list[tuple[object, ...]] = connection.execute(
        "SELECT turn_id FROM subject_turns WHERE state = 'running'"
    ).fetchall()
    for (raw_turn_id,) in running_turns:
        tid = as_text(raw_turn_id)
        connection.execute(
            "UPDATE subject_turns SET state='interrupted', finished_at=?, error_json=? "
            "WHERE turn_id=?",
            (now, encode({"error_type": "HostInterrupted", "reason": "宿主重启前轮次未完成"}), tid),
        )
        connection.execute("INSERT OR IGNORE INTO failed_turns(turn_id) VALUES (?)", (tid,))
        input_rows: list[tuple[object, ...]] = connection.execute(
            "SELECT input_id FROM turn_inputs WHERE turn_id = ?", (tid,)
        ).fetchall()
        for (raw_input_id,) in input_rows:
            iid = as_text(raw_input_id)
            connection.execute(
                "UPDATE input_processing SET version=version+1, stage='failed', "
                "reason='interrupted' WHERE input_id=?",
                (iid,),
            )
            connection.execute("DELETE FROM pending_inputs WHERE input_id=?", (iid,))
    connection.execute(
        "UPDATE subject_sessions SET active_turn = NULL WHERE active_turn IS NOT NULL"
    )
