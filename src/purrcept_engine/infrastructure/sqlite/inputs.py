"""接管外部输入，处理去重、睡眠分流、同伴步数与待办配额。

Store 在准入事务中调用本模块持久化原文和附件，主体存储负责后续调度。
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import dataclass
from time import time
from uuid import uuid4

import purrcept_engine.serialization as serialization
from purrcept_engine.domain.inputs.models import (
    Admission,
    InputContext,
    InputRecord,
    InputSource,
    InputSubmission,
    MediaReference,
)
from purrcept_engine.domain.subject.models import InputStage
from purrcept_engine.domain.time.models import RestState
from purrcept_engine.errors import StorageError
from purrcept_engine.infrastructure.sqlite import media as media_storage
from purrcept_engine.infrastructure.sqlite import subject as subject_storage
from purrcept_engine.infrastructure.sqlite import time as time_storage
from purrcept_engine.infrastructure.sqlite.rows import (
    as_datetime,
    as_float,
    as_int,
    as_opt_text,
    as_text,
    to_timestamp,
)
from purrcept_engine.values import ActionProtocolError, decode_object

type PeerCheckpoint = tuple[float, int, float]

SCHEMA = (
    "CREATE TABLE inputs ("
    "input_id TEXT PRIMARY KEY, "
    "adapter_id TEXT NOT NULL, "
    "account_id TEXT NOT NULL, "
    "conversation_id TEXT NOT NULL, "
    "event_kind TEXT NOT NULL, "
    "native_event_id TEXT, "
    "sender_id TEXT, "
    "display_name TEXT, "
    "reply_to_native_event_id TEXT, "
    "text TEXT NOT NULL, "
    "occurred_at TEXT NOT NULL, "
    "received_at TEXT NOT NULL, "
    "logical_bytes INTEGER NOT NULL CHECK(logical_bytes >= 0), "
    "context_json TEXT NOT NULL, "
    "dedup_key TEXT UNIQUE, "
    "fingerprint TEXT NOT NULL)",
    "CREATE INDEX inputs_received ON inputs(received_at)",
    "CREATE INDEX inputs_native_event ON inputs("
    "adapter_id, account_id, conversation_id, native_event_id)",
    # 历史输入媒体采用软引用，不设指向 media 的阻塞外键，便于到期自动 GC。
    "CREATE TABLE input_media ("
    "input_id TEXT NOT NULL REFERENCES inputs(input_id) ON DELETE CASCADE, "
    "ordinal INTEGER NOT NULL, "
    "media_id TEXT NOT NULL, "
    "media_type TEXT NOT NULL, "
    "byte_length INTEGER NOT NULL DEFAULT 0 CHECK(byte_length >= 0), "
    "name TEXT, "
    "PRIMARY KEY(input_id, ordinal))",
    "CREATE TABLE pending_inputs ("
    "sequence INTEGER PRIMARY KEY AUTOINCREMENT, "
    "input_id TEXT UNIQUE NOT NULL REFERENCES inputs(input_id) ON DELETE CASCADE)",
    "CREATE TABLE peer_inputs ("
    "input_id TEXT PRIMARY KEY REFERENCES inputs(input_id) ON DELETE CASCADE, "
    "sender TEXT NOT NULL, "
    "disposition TEXT NOT NULL, "
    "epoch REAL NOT NULL, "
    "steps INTEGER NOT NULL, "
    "last_interaction REAL NOT NULL)",
)

_INPUT_COLUMNS = (
    "input_id, adapter_id, account_id, conversation_id, event_kind, native_event_id, "
    "sender_id, display_name, reply_to_native_event_id, text, occurred_at, received_at, "
    "logical_bytes, context_json"
)


@dataclass(frozen=True, slots=True)
class PeerAdmission:
    """接入层确认的同伴来源与连续互动步数配置。"""

    sender: str
    max_steps: int | None = None
    cooldown_seconds: float = 0
    previous: PeerCheckpoint = (0, 0, 0)


def initialize(connection: sqlite3.Connection) -> None:
    """校验输入相关表与必需列存在。"""
    connection.execute(f"SELECT {_INPUT_COLUMNS}, dedup_key, fingerprint FROM inputs LIMIT 0")
    connection.execute(
        "SELECT input_id, ordinal, media_id, media_type, byte_length, name FROM input_media LIMIT 0"
    )
    connection.execute("SELECT sequence, input_id FROM pending_inputs LIMIT 0")
    connection.execute(
        "SELECT input_id, sender, disposition, epoch, steps, last_interaction "
        "FROM peer_inputs LIMIT 0"
    )


def peer_checkpoint(connection: sqlite3.Connection) -> PeerCheckpoint:
    """读取最近一条实际接管的输入所冻结的同伴互动状态。"""
    rows = connection.execute(
        "SELECT coalesce(p.epoch, s.admitted_at), coalesce(p.steps, 0), "
        "coalesce(p.last_interaction, 0), i.event_kind, i.adapter_id, i.account_id, "
        "i.conversation_id, i.input_id, i.fingerprint "
        "FROM inputs i JOIN input_processing s USING(input_id) "
        "LEFT JOIN peer_inputs p USING(input_id) ORDER BY i.rowid DESC"
    )
    # 折叠由注意评估触发，可能晚于更新同伴步数的输入落库。
    # 读取时跳过折叠提示，真正的普通输入仍会开启新的同伴互动轮次。
    for epoch, steps, last, event, adapter, account, conversation, input_id, fingerprint in rows:
        if not subject_storage.is_observe_overflow(
            event, (adapter, account, conversation), input_id, fingerprint
        ):
            return as_float(epoch), as_int(steps), as_float(last)
    return 0.0, 0, 0.0


def decode_input_context(value: object) -> InputContext:
    """校验并还原持久化的 ``InputContext`` JSON 字段。"""
    try:
        fields = decode_object(as_text(value).encode("utf-8"))
        if (
            set(fields)
            != {
                "type",
                "details_json",
                "minimum_wake",
                "interrupt_generation",
                "speech_started",
                "missing_materials",
            }
            or fields["type"] != "InputContext"
        ):
            raise ValueError("持久化输入关系的类型或字段不符合格式。")
        if any(
            type(fields[key]) is not bool
            for key in ("minimum_wake", "interrupt_generation", "speech_started")
        ):
            raise ValueError("持久化程序信号必须是 bool。")
        missing = fields["missing_materials"]
        if not isinstance(missing, list):
            raise ValueError("持久化材料缺口必须是数组。")
        return InputContext(
            details_json=as_text(fields["details_json"]),
            minimum_wake=fields["minimum_wake"] is True,
            interrupt_generation=fields["interrupt_generation"] is True,
            speech_started=fields["speech_started"] is True,
            missing_materials=tuple(as_text(item) for item in missing),
        )
    except (ActionProtocolError, ValueError, KeyError) as error:
        raise StorageError(f"输入关系和程序信号损坏：{error}", code="invalid_record") from error


def _sleep_record_only(adapter_id: str, context: InputContext) -> bool:
    return adapter_id == "subject.idle" or not (
        context.minimum_wake or context.interrupt_generation or context.speech_started
    )


def _record_sleep_input(connection: sqlite3.Connection, identity: str) -> None:
    connection.execute(
        "UPDATE input_processing SET version=version+1, stage='processed', "
        "reason='subject.sleeping.recorded' WHERE input_id=?",
        (identity,),
    )
    connection.execute("DELETE FROM pending_inputs WHERE input_id=?", (identity,))


def record_sleep_inputs(connection: sqlite3.Connection) -> RestState | None:
    """若主体正在休息，将当前普通待办直接记为已记录历史并释放收件箱名额。"""
    rest = time_storage.get_rest(connection)
    if rest is None:
        return None
    rows: list[tuple[str, str, str, str | None]] = connection.execute(
        "SELECT p.input_id, i.adapter_id, i.context_json, peer.sender FROM pending_inputs p "
        "JOIN input_processing s USING(input_id) JOIN inputs i USING(input_id) "
        "LEFT JOIN peer_inputs peer USING(input_id) "
        "WHERE s.stage IN ('attention','assessing','submitted','foreground','priority')"
    ).fetchall()
    for identity, adapter_id, context_json, sender in rows:
        if sender is not None or _sleep_record_only(adapter_id, decode_input_context(context_json)):
            _record_sleep_input(connection, identity)
    return rest


def input_logical_bytes(submission: InputSubmission) -> int:
    """计算单条输入的正文、上下文与媒体总逻辑字节数。"""
    try:
        text_bytes = len(submission.text.encode("utf-8"))
    except UnicodeEncodeError as error:
        raise StorageError("输入正文不能表示为 UTF-8。", code="invalid_input") from error
    context_bytes = (
        0
        if submission.context.details_json == "{}"
        else len(submission.context.details_json.encode("utf-8"))
    )
    context_bytes += sum(
        len(reason.encode("utf-8")) for reason in submission.context.missing_materials
    )
    return text_bytes + context_bytes + sum(len(asset.content) for asset in submission.media)


def admit_in_transaction(
    connection: sqlite3.Connection,
    submission: InputSubmission,
    *,
    max_inputs: int,
    max_input_bytes: int,
    logical_bytes: int,
    peer: PeerAdmission | None = None,
) -> Admission:
    """在调用方事务内原子落盘输入原文、外部媒体与收件箱状态（不再重复复制到证据表）。"""
    source = submission.source
    media_ids = tuple(hashlib.sha256(asset.content).hexdigest() for asset in submission.media)
    source_facts = (
        source.adapter_id,
        source.account_id,
        source.conversation_id,
        source.event_kind,
        source.native_event_id,
        source.sender_id,
        source.display_name,
        source.reply_to_native_event_id,
    )
    dedup_key = (
        json.dumps(source_facts[:5], separators=(",", ":"))
        if source.native_event_id is not None
        else None
    )
    facts = (
        source_facts,
        submission.text,
        serialization.encode(submission.context),
        to_timestamp(submission.occurred_at),
        tuple(
            (media_id, asset.media_type, asset.name)
            for media_id, asset in zip(media_ids, submission.media, strict=True)
        ),
    )
    fingerprint = hashlib.sha256(
        json.dumps(facts, separators=(",", ":")).encode("utf-8")
    ).hexdigest()

    if dedup_key is not None:
        existing: tuple[object, ...] | None = connection.execute(
            "SELECT input_id, fingerprint FROM inputs WHERE dedup_key = ?", (dedup_key,)
        ).fetchone()
        if existing is not None:
            if as_text(existing[1]) != fingerprint:
                # v19 只对七个来源字段签名。只接受同一批事实的精确旧签名，
                # 避免改变 v20 中已记录的回复目标也能通过重放校验。
                legacy_facts = (source_facts[:-1], *facts[1:])
                legacy = hashlib.sha256(
                    json.dumps(legacy_facts, separators=(",", ":")).encode("utf-8")
                ).hexdigest()
                if as_text(existing[1]) != legacy:
                    raise StorageError("原生输入身份与已接管事实冲突。", code="source_conflict")
            identity = as_text(existing[0])
            decision = (
                connection.execute(
                    "SELECT disposition FROM peer_inputs WHERE input_id=?", (identity,)
                ).fetchone()
                if peer
                else None
            )
            return Admission(identity, True, decision[0] if decision else "accepted")

    rest = record_sleep_inputs(connection)
    record_only = rest is not None and _sleep_record_only(source.adapter_id, submission.context)
    disposition = "accepted"
    epoch, steps, last = 0.0, 0, 0.0
    if peer is not None:
        epoch, steps, last = peer_checkpoint(connection)
        if peer.max_steps is not None:
            epoch, steps, last = max((epoch, steps, last), peer.previous)
            now = time()
            if last and now - last >= peer.cooldown_seconds:
                epoch, steps = now, 0
            if rest is None:
                disposition = "wake" if steps < peer.max_steps else "observe"
                steps = min(steps + 1, peer.max_steps)
                last = now
        else:
            disposition = "observe"
        if rest is not None:
            disposition, record_only = "sleeping", True

    count, used = subject_storage.pending_input_usage(connection)
    if not record_only and (count >= max_inputs or used + logical_bytes > max_input_bytes):
        # 先回收尚未交付的折叠提示，再沿用原有的同伴 observe 淘汰顺序。
        # 准入失败时由调用方回滚，已经领取的前台输入继续由轮次持有。
        observations = connection.execute(
            "SELECT p.input_id, i.logical_bytes, i.event_kind, i.adapter_id, i.account_id, "
            "i.conversation_id, i.fingerprint, peer.disposition FROM pending_inputs p "
            "LEFT JOIN peer_inputs peer USING(input_id) "
            "JOIN input_processing s USING(input_id) JOIN inputs i USING(input_id) "
            "WHERE s.stage='submitted' AND (peer.disposition='observe' OR "
            "(peer.input_id IS NULL AND i.event_kind=?)) "
            "ORDER BY peer.input_id IS NOT NULL, p.sequence",
            (subject_storage.OBSERVE_OVERFLOW_EVENT,),
        ).fetchall()
        for (
            old_id,
            size,
            event,
            adapter,
            account,
            conversation,
            old_fingerprint,
            peer_kind,
        ) in observations:
            if peer_kind is None and not subject_storage.is_observe_overflow(
                event, (adapter, account, conversation), old_id, old_fingerprint
            ):
                continue
            connection.execute("DELETE FROM pending_inputs WHERE input_id=?", (old_id,))
            connection.execute(
                "UPDATE input_processing SET stage='processed', version=version+1 WHERE input_id=?",
                (old_id,),
            )
            count, used = count - 1, used - size
            if count < max_inputs and used + logical_bytes <= max_input_bytes:
                break
        else:
            if disposition == "observe":
                record_only = True
            else:
                raise StorageError("未处置输入的接管额度已满。", code="input_capacity")
    if logical_bytes > max_input_bytes:
        raise StorageError("单条输入超过逻辑负载额度。", code="input_capacity")

    input_id = uuid4().hex
    connection.execute(
        "INSERT INTO inputs (" + _INPUT_COLUMNS + ", dedup_key, fingerprint) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            input_id,
            *source_facts,
            submission.text,
            to_timestamp(submission.occurred_at),
            to_timestamp(submission.received_at),
            logical_bytes,
            serialization.encode(submission.context),
            dedup_key,
            fingerprint,
        ),
    )
    for ordinal, (media_id, asset) in enumerate(zip(media_ids, submission.media, strict=True)):
        media_storage.put_media(connection, asset.content, media_type=asset.media_type)
        connection.execute(
            "INSERT INTO input_media (input_id, ordinal, media_id, media_type, byte_length, name) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (input_id, ordinal, media_id, asset.media_type, len(asset.content), asset.name),
        )

    stage: InputStage
    if peer is not None:
        connection.execute(
            "INSERT INTO peer_inputs VALUES(?,?,?,?,?,?)",
            (input_id, peer.sender, disposition, epoch, steps, last),
        )
        stage = "foreground" if disposition == "wake" else "submitted"
        reason = "peer.external" if peer.max_steps is None else "peer." + disposition
    else:
        ctx = submission.context
        minimum_wake = ctx.minimum_wake or ctx.interrupt_generation or ctx.speech_started
        stage = "priority" if minimum_wake else "attention"
        reason = "trusted.minimum_wake" if minimum_wake else "admitted"

    if not record_only:
        connection.execute("INSERT INTO pending_inputs (input_id) VALUES (?)", (input_id,))
    elif peer is not None:
        stage = "processed"

    subject_storage.register_input(connection, input_id, stage, reason)
    if record_only and peer is None:
        _record_sleep_input(connection, input_id)
    return Admission(input_id, False, disposition)


def get_input(connection: sqlite3.Connection, input_id: str) -> InputRecord | None:
    """按输入身份读取输入原文、媒体引用列表与待办状态。"""
    row: tuple[object, ...] | None = connection.execute(
        f"SELECT {_INPUT_COLUMNS} FROM inputs WHERE input_id = ?", (input_id,)
    ).fetchone()
    if row is None:
        return None
    media_rows: list[tuple[object, ...]] = connection.execute(
        "SELECT media_id, media_type, byte_length, name FROM input_media "
        "WHERE input_id = ? ORDER BY ordinal",
        (input_id,),
    ).fetchall()
    pending: tuple[object, ...] | None = connection.execute(
        "SELECT 1 FROM pending_inputs WHERE input_id = ?", (input_id,)
    ).fetchone()
    try:
        source = InputSource(
            as_text(row[1]),
            as_text(row[2]),
            as_text(row[3]),
            as_text(row[4]),
            as_opt_text(row[5]),
            as_opt_text(row[6]),
            as_opt_text(row[7]),
            as_opt_text(row[8]),
        )
    except ValueError as error:
        raise StorageError(f"权威记录中的输入来源无效：{error}", code="invalid_record") from error
    media = tuple(
        MediaReference(as_text(item[0]), as_text(item[1]), as_int(item[2]), as_opt_text(item[3]))
        for item in media_rows
    )
    context = decode_input_context(row[13])
    return InputRecord(
        as_text(row[0]),
        source,
        as_text(row[9]),
        as_datetime(row[10]),
        as_datetime(row[11]),
        media,
        "pending" if pending is not None else "processed",
        as_int(row[12]),
        context,
    )


def get_native_input(connection: sqlite3.Connection, source: InputSource) -> InputRecord | None:
    """按平台原生事件五元组查询首次接管的输入记录。"""
    if source.native_event_id is None:
        return None
    scope = (
        source.adapter_id,
        source.account_id,
        source.conversation_id,
        source.event_kind,
        source.native_event_id,
    )
    key = json.dumps(scope, separators=(",", ":"))
    row: tuple[object, ...] | None = connection.execute(
        "SELECT input_id FROM inputs WHERE dedup_key = ?", (key,)
    ).fetchone()
    if row is None:
        return None
    record = get_input(connection, as_text(row[0]))
    if (
        record is None
        or (
            record.source.adapter_id,
            record.source.account_id,
            record.source.conversation_id,
            record.source.event_kind,
            record.source.native_event_id,
        )
        != scope
    ):
        raise StorageError("原生身份索引与首次事实不符。", code="invalid_record")
    return record


def pending_inputs(connection: sqlite3.Connection, limit: int) -> tuple[InputRecord, ...]:
    """按接管顺序读取一批待处置输入。"""
    rows: list[tuple[object, ...]] = connection.execute(
        "SELECT input_id FROM pending_inputs ORDER BY sequence LIMIT ?", (limit,)
    ).fetchall()
    records: list[InputRecord] = []
    for row in rows:
        record = get_input(connection, as_text(row[0]))
        if record is None:
            raise StorageError("待办引用不存在的输入。", code="invalid_record")
        records.append(record)
    return tuple(records)


def complete_input(connection: sqlite3.Connection, input_id: str) -> None:
    """标记输入已处置并移出待办表，保留历史输入原文。"""
    with connection:
        existing: tuple[object, ...] | None = connection.execute(
            "SELECT 1 FROM inputs WHERE input_id = ?", (input_id,)
        ).fetchone()
        if existing is None:
            raise StorageError("待处置输入不存在。", code="input_missing")
        connection.execute("DELETE FROM pending_inputs WHERE input_id = ?", (input_id,))
        connection.execute(
            "UPDATE input_processing SET version=version+1, stage='processed', "
            "reason='explicit.complete' WHERE input_id=?",
            (input_id,),
        )


def idle_input_state(connection: sqlite3.Connection) -> tuple[int, bool]:
    """返回最新输入 rowid 游标与当前是否存在未调度输入。"""
    row: tuple[int, int] = connection.execute(
        "SELECT COALESCE((SELECT MAX(rowid) FROM inputs), 0), "
        "EXISTS(SELECT 1 FROM input_processing "
        "WHERE stage NOT IN ('submitted','processed','failed'))"
    ).fetchone()
    return row[0], bool(row[1])


def buffered_inputs(connection: sqlite3.Connection) -> tuple[InputRecord, ...]:
    """按接管顺序读取尚未提交收件箱的缓存输入。"""
    rows: list[tuple[str]] = connection.execute(
        "SELECT p.input_id FROM pending_inputs p JOIN input_processing s USING(input_id) "
        "WHERE s.stage IN ('attention','priority') ORDER BY p.sequence"
    ).fetchall()
    records: list[InputRecord] = []
    for (input_id,) in rows:
        record = get_input(connection, input_id)
        if record is None:
            raise StorageError("缓存引用不存在的原文。", code="invalid_record")
        records.append(record)
    return tuple(records)


def reply_context_inputs(
    connection: sqlite3.Connection,
    source: InputSource,
    *,
    window: int = 2,
    exclude_input_ids: frozenset[str] = frozenset(),
) -> tuple[InputRecord, ...]:
    """按通用 reply_to_native_event_id 查同会话被回复原消息及其前后局部窗口。"""
    reply_id = source.reply_to_native_event_id
    if reply_id is None:
        return ()
    anchor: tuple[object, ...] | None = connection.execute(
        "SELECT rowid, input_id FROM inputs "
        "WHERE adapter_id = ? AND account_id = ? AND conversation_id = ? AND native_event_id = ? "
        "ORDER BY rowid DESC LIMIT 1",
        (source.adapter_id, source.account_id, source.conversation_id, reply_id),
    ).fetchone()
    if anchor is None:
        return ()
    anchor_rowid = as_int(anchor[0])
    before_rows = connection.execute(
        "SELECT input_id FROM inputs "
        "WHERE adapter_id = ? AND account_id = ? AND conversation_id = ? AND rowid < ? "
        "ORDER BY rowid DESC LIMIT ?",
        (source.adapter_id, source.account_id, source.conversation_id, anchor_rowid, window),
    ).fetchall()
    after_rows = connection.execute(
        "SELECT input_id FROM inputs "
        "WHERE adapter_id = ? AND account_id = ? AND conversation_id = ? AND rowid > ? "
        "ORDER BY rowid ASC LIMIT ?",
        (source.adapter_id, source.account_id, source.conversation_id, anchor_rowid, window),
    ).fetchall()
    ordered_ids = [
        *(as_text(r[0]) for r in reversed(before_rows)),
        as_text(anchor[1]),
        *(as_text(r[0]) for r in after_rows),
    ]
    records: list[InputRecord] = []
    for iid in dict.fromkeys(ordered_ids):
        if iid in exclude_input_ids:
            continue
        rec = get_input(connection, iid)
        if rec is not None:
            records.append(rec)
    return tuple(records)


def recent_conversation_inputs(
    connection: sqlite3.Connection,
    source: InputSource,
    *,
    limit: int = 3,
    exclude_input_ids: frozenset[str] = frozenset(),
) -> tuple[InputRecord, ...]:
    """读取同一会话最近若干条历史输入，用于无显式回复链时的指代语境补全。"""
    rows = connection.execute(
        "SELECT input_id FROM inputs "
        "WHERE adapter_id = ? AND account_id = ? AND conversation_id = ? "
        "ORDER BY rowid DESC LIMIT ?",
        (
            source.adapter_id,
            source.account_id,
            source.conversation_id,
            limit + len(exclude_input_ids),
        ),
    ).fetchall()
    records: list[InputRecord] = []
    for row in rows:
        iid = as_text(row[0])
        if iid in exclude_input_ids:
            continue
        rec = get_input(connection, iid)
        if rec is not None:
            records.append(rec)
        if len(records) >= limit:
            break
    records.reverse()
    return tuple(records)
