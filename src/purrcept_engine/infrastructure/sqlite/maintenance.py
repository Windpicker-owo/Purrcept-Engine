"""在线维护策略、历史摘要原子安装、自动清理（硬 DELETE + 增量回收）与存储统计。"""

from __future__ import annotations

import logging
import sqlite3
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from purrcept_core.models import ConversationCheckpoint, Message

from purrcept_engine.domain.context.checkpoints import encode_checkpoint
from purrcept_engine.domain.context.maintenance import (
    Reservation,
    SummaryError,
    SummaryProposal,
    SummarySource,
    candidate_checkpoint,
    summary_message,
    summary_references,
    validate_summary_proposal,
)
from purrcept_engine.domain.subject.models import SessionScope
from purrcept_engine.errors import StorageError
from purrcept_engine.infrastructure.sqlite import media as media_storage
from purrcept_engine.infrastructure.sqlite import model_requests as model_storage
from purrcept_engine.infrastructure.sqlite import subject as subject_storage
from purrcept_engine.infrastructure.sqlite.rows import as_float, as_int, as_text, to_timestamp
from purrcept_engine.serialization import encode
from purrcept_engine.values import JsonObject, JsonValue, decode_object

_logger = logging.getLogger(__name__)

SCHEMA = (
    # 扁平单父谱系摘要表：安装后清空 source_checkpoint_json，彻底消除 O(N^2) 依赖表膨胀。
    "CREATE TABLE summary_attempts ("
    "owner_id TEXT NOT NULL REFERENCES subject_sessions(scope), "
    "coverage_id TEXT NOT NULL, "
    "source_version INTEGER NOT NULL, "
    "parent_coverage_id TEXT, "
    "source_json TEXT NOT NULL, "
    "source_checkpoint_json TEXT, "
    "proposal_json TEXT, "
    "summary_request_id TEXT, "
    "attempted_at REAL NOT NULL, "
    "installed_at REAL, "
    "installed_version INTEGER, "
    "PRIMARY KEY(owner_id, coverage_id))",
)


@dataclass(frozen=True, slots=True)
class StorageRetentionPolicy:
    """面向用户的 SQLite 与外部媒体自动保留策略（统一使用人类直观单位）。"""

    history_retention_days: int = 60
    evidence_ttl_hours: int = 24
    evidence_max_mb: int = 32
    media_retention_days: int = 14
    audio_retention_days: int = 3
    media_max_mb: int = 512
    debug_trace_max_count: int = 100
    debug_trace_max_mb: int = 32
    debug_trace_ttl_hours: int = 48
    maintenance_interval_minutes: int = 15

    def __post_init__(self) -> None:
        for field_name in (
            "history_retention_days",
            "evidence_ttl_hours",
            "evidence_max_mb",
            "media_retention_days",
            "audio_retention_days",
            "media_max_mb",
            "debug_trace_max_count",
            "debug_trace_max_mb",
            "debug_trace_ttl_hours",
            "maintenance_interval_minutes",
        ):
            value = getattr(self, field_name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ValueError(f"存储保留参数 {field_name} 必须是非负整数。")


DEFAULT_RETENTION_POLICY = StorageRetentionPolicy()


@dataclass(frozen=True, slots=True)
class MaintenanceReport:
    """一次在线自动维护执行的清理与空间回收统计。"""

    ran_at: float
    deleted_evidence_items: int
    deleted_evidence_slices: int
    deleted_debug_traces: int
    deleted_debug_trace_bytes: int
    deleted_media_files: int
    deleted_media_bytes: int
    deleted_history_rows: int
    incremental_vacuum_pages: int
    freelist_pages_before: int
    freelist_pages_after: int
    db_bytes_after: int
    wal_bytes_after: int
    media_disk_bytes_after: int

    def to_dict(self) -> JsonObject:
        """序列化为 JSON 兼容字典，便于日志、CLI 与 WebUI 展示。"""
        return {
            "ran_at": self.ran_at,
            "deleted_evidence_items": self.deleted_evidence_items,
            "deleted_evidence_slices": self.deleted_evidence_slices,
            "deleted_debug_traces": self.deleted_debug_traces,
            "deleted_debug_trace_bytes": self.deleted_debug_trace_bytes,
            "deleted_media_files": self.deleted_media_files,
            "deleted_media_bytes": self.deleted_media_bytes,
            "deleted_history_rows": self.deleted_history_rows,
            "incremental_vacuum_pages": self.incremental_vacuum_pages,
            "freelist_pages_before": self.freelist_pages_before,
            "freelist_pages_after": self.freelist_pages_after,
            "db_bytes_after": self.db_bytes_after,
            "wal_bytes_after": self.wal_bytes_after,
            "media_disk_bytes_after": self.media_disk_bytes_after,
        }


# ---------------------------------------------------------------------------
# 历史摘要占位、核验与原子安装（扁平单父谱系）
# ---------------------------------------------------------------------------


def _scope(owner_id: str) -> SessionScope:
    if owner_id != "foreground":
        raise SummaryError("摘要所有者必须是前台会话 foreground。")
    return "foreground"


def _source_identity(source: SummarySource) -> str:
    return encode(
        {
            "owner_id": source.owner_id,
            "source_version": source.source_version,
            "start_turn": source.start_turn,
            "start_message": source.start_message,
            "end_turn": source.end_turn,
            "end_message": source.end_message,
            "coverage_id": source.coverage_id,
            "protected_turns": source.protected_turns,
            "protected_message_indices": source.protected_message_indices,
        }
    )


def _current(
    connection: sqlite3.Connection, source: SummarySource
) -> tuple[Reservation, ConversationCheckpoint | None]:
    row: tuple[object, ...] | None = connection.execute(
        "SELECT version, checkpoint_json, active_turn FROM subject_sessions WHERE scope = ?",
        (_scope(source.owner_id),),
    ).fetchone()
    if row is None or as_int(row[0]) != source.source_version:
        return "stale", None
    if row[2] is not None:
        return "busy", None
    if row[1] is None:
        raise SummaryError("摘要没有真实已提交的来源检查点。")
    current = media_storage.restore_checkpoint(connection, as_text(row[1]))
    if current != source.checkpoint:
        raise SummaryError("摘要来源与该版本已提交检查点不一致。")
    return "reserved", current


def _verify_parent_summary(connection: sqlite3.Connection, source: SummarySource) -> str | None:
    """校验本次覆盖区间中直接出现的最近一条父摘要已真实安装且早于当前版本。"""
    parents = summary_references(source)
    if not parents:
        return None
    parent_ref = parents[-1]
    coverage = parent_ref.removeprefix("summary:")
    row: tuple[object, ...] | None = connection.execute(
        "SELECT installed_version FROM summary_attempts WHERE owner_id = ? AND coverage_id = ?",
        (source.owner_id, coverage),
    ).fetchone()
    if row is None or row[0] is None:
        raise SummaryError("原历史引用的摘要尚未实际安装。")
    installed_version = as_int(row[0])
    if installed_version > source.source_version:
        raise SummaryError("来源引用的摘要比冻结会话更新。")
    return coverage


def reserve_summary(connection: sqlite3.Connection, source: SummarySource) -> Reservation:
    """在发起摘要模型请求前独占占位本次覆盖区间。"""
    _scope(source.owner_id)
    if (
        isinstance(source.source_version, bool)
        or not isinstance(source.source_version, int)
        or source.source_version < 0
    ):
        raise SummaryError("摘要来源版本必须是非负整数。")
    candidate_checkpoint(source, Message.user("来源保护核验占位"))
    encoded = encode_checkpoint(source.checkpoint)
    with connection:
        connection.execute("BEGIN IMMEDIATE")
        state, _ = _current(connection, source)
        if state != "reserved":
            return state
        existing = connection.execute(
            "SELECT 1 FROM summary_attempts WHERE owner_id = ? AND coverage_id = ?",
            (source.owner_id, source.coverage_id),
        ).fetchone()
        if existing is not None:
            return "already_attempted"
        parent_coverage = _verify_parent_summary(connection, source)
        archived, _ = media_storage.intern_checkpoint(connection, encoded)
        connection.execute(
            "INSERT INTO summary_attempts("
            "owner_id, coverage_id, source_version, parent_coverage_id, source_json, "
            "source_checkpoint_json, attempted_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                source.owner_id,
                source.coverage_id,
                source.source_version,
                parent_coverage,
                _source_identity(source),
                archived,
                time.time(),
            ),
        )
    return "reserved"


def _object(value: JsonValue) -> JsonObject:
    if not isinstance(value, dict):
        raise StorageError("摘要模型响应对象形状损坏。", code="invalid_record")
    return value


def _response_summary(response_json: str) -> str:
    response = decode_object(response_json.encode("utf-8"))
    if response.get("type") != "ModelResponse" or response.get("finish_reason") != "stop":
        raise SummaryError("摘要请求没有完整STOP响应。")
    message = _object(response.get("message"))
    if message.get("type") != "Message" or message.get("role") != "assistant":
        raise StorageError("摘要模型响应缺少assistant消息。", code="invalid_record")
    raw = message.get("content")
    if not isinstance(raw, list):
        raise StorageError("摘要模型响应内容形状损坏。", code="invalid_record")
    texts: list[str] = []
    for value in raw:
        block = _object(value)
        if block.get("type") == "TextBlock":
            texts.append(as_text(block.get("text")))
        elif block.get("type") != "ReasoningBlock":
            raise SummaryError("摘要响应包含工具或非文本正文。")
    try:
        result = decode_object("".join(texts).encode("utf-8"))
    except ValueError as error:
        raise SummaryError("摘要响应正文不是完整JSON对象。") from error
    summary = result.get("summary")
    if not isinstance(summary, str) or not summary.strip():
        raise SummaryError("摘要响应没有非空summary正文。")
    return summary


def _verified_response(connection: sqlite3.Connection, proposal: SummaryProposal) -> None:
    row: tuple[object, ...] | None = connection.execute(
        "SELECT evidence_json, state FROM model_requests WHERE request_id = ?",
        (proposal.summary_request_id,),
    ).fetchone()
    if row is None or row[1] != "succeeded":
        raise SummaryError("摘要尚无已提交的成功模型请求。")
    request = model_storage.decode_request(as_text(row[0]))
    reference = "summary:" + proposal.source.coverage_id
    if (
        request.kind != "generation"
        or request.scope.owner_id != proposal.source.owner_id
        or request.scope.turn_id != reference
        or request.scope.material_refs != (reference,)
    ):
        raise SummaryError("摘要请求与冻结来源的因果身份不一致。")
    attempt: tuple[object, ...] | None = connection.execute(
        "SELECT result_json FROM model_attempts WHERE request_id = ? "
        "ORDER BY sequence DESC LIMIT 1",
        (proposal.summary_request_id,),
    ).fetchone()
    if attempt is None or attempt[0] is None:
        raise SummaryError("摘要模型请求缺少实际成功尝试。")
    result = model_storage.restore_attempt(connection, as_text(attempt[0]))
    if result.state != "succeeded" or result.response_json is None:
        raise SummaryError("摘要最后尝试没有已确认正文。")
    summary = _response_summary(result.response_json)
    if proposal.summary != summary_message(proposal.source, summary):
        raise SummaryError("摘要候选正文或来源标签与实际响应不一致。")


def install_summary(connection: sqlite3.Connection, proposal: SummaryProposal) -> int | None:
    """在会话空闲且版本未变时原子安装摘要检查点，并释放旧占位检查点正文。"""
    validate_summary_proposal(proposal)
    source = proposal.source
    _scope(source.owner_id)
    with connection:
        connection.execute("BEGIN IMMEDIATE")
        state, current = _current(connection, source)
        if state != "reserved":
            return None
        row: tuple[object, ...] | None = connection.execute(
            "SELECT source_json, source_checkpoint_json, installed_version FROM summary_attempts "
            "WHERE owner_id = ? AND coverage_id = ?",
            (source.owner_id, source.coverage_id),
        ).fetchone()
        if row is None:
            raise SummaryError("摘要来源覆盖没有在模型开始前保留尝试资格。")
        if (
            as_text(row[0]) != _source_identity(source)
            or row[1] is None
            or media_storage.restore_checkpoint(connection, as_text(row[1])) != current
        ):
            raise SummaryError("摘要尝试的冻结保护或完整来源被改变。")
        if row[2] is not None:
            raise StorageError("已安装摘要仍指向旧会话版本。", code="invalid_record")
        _verify_parent_summary(connection, source)
        _verified_response(connection, proposal)
        candidate, media_ids = media_storage.intern_checkpoint(
            connection, encode_checkpoint(proposal.candidate)
        )
        next_version = source.source_version + 1
        proposal_json = encode(
            {
                "source": _source_identity(source),
                "summary": proposal.summary,
                "summary_request_id": proposal.summary_request_id,
                "before": proposal.before,
                "after": proposal.after,
            }
        )
        # 安装成功后清空 source_checkpoint_json，避免在 summary_attempts 中永久囤积完整历史副本。
        connection.execute(
            "UPDATE summary_attempts SET source_checkpoint_json = NULL, proposal_json = ?, "
            "summary_request_id = ?, installed_at = ?, installed_version = ? "
            "WHERE owner_id = ? AND coverage_id = ?",
            (
                proposal_json,
                proposal.summary_request_id,
                time.time(),
                next_version,
                source.owner_id,
                source.coverage_id,
            ),
        )
        existing_meta: tuple[object, ...] | None = connection.execute(
            "SELECT home_snapshot_json, bookmarks_json FROM subject_sessions WHERE scope = ?",
            (source.owner_id,),
        ).fetchone()
        next_home = (
            proposal.home_snapshot_json
            if proposal.clear_home_snapshot or proposal.home_snapshot_json is not None
            else (None if existing_meta is None else existing_meta[0])
        )
        next_bookmarks = (
            proposal.bookmarks_json
            if proposal.bookmarks_json is not None
            else (None if existing_meta is None else existing_meta[1])
        )
        connection.execute(
            "UPDATE subject_sessions "
            "SET version = ?, checkpoint_json = ?, home_snapshot_json = ?, bookmarks_json = ? "
            "WHERE scope = ?",
            (next_version, candidate, next_home, next_bookmarks, source.owner_id),
        )
        connection.execute("DELETE FROM session_media WHERE scope = ?", (source.owner_id,))
        connection.executemany(
            "INSERT INTO session_media VALUES (?, ?)",
            ((source.owner_id, mid) for mid in media_ids),
        )
    return next_version


def release_summary(connection: sqlite3.Connection, source: SummarySource) -> None:
    """归还尚未安装的摘要占位记录。"""
    with connection:
        connection.execute("BEGIN IMMEDIATE")
        row: tuple[object, ...] | None = connection.execute(
            "SELECT source_json, installed_version FROM summary_attempts "
            "WHERE owner_id = ? AND coverage_id = ?",
            (source.owner_id, source.coverage_id),
        ).fetchone()
        if row is None or row[1] is not None:
            return
        if row[0] != _source_identity(source):
            raise SummaryError("不能归还其它冻结版本的摘要占位。")
        connection.execute(
            "DELETE FROM summary_attempts WHERE owner_id = ? AND coverage_id = ?",
            (source.owner_id, source.coverage_id),
        )


def initialize(connection: sqlite3.Connection) -> None:
    """校验摘要表结构并在启动时清理上次进程遗留的未安装占位。"""
    connection.execute(
        "SELECT owner_id, coverage_id, source_version, parent_coverage_id, source_json, "
        "source_checkpoint_json, proposal_json, summary_request_id, attempted_at, "
        "installed_at, installed_version FROM summary_attempts LIMIT 0"
    )
    connection.execute("DELETE FROM summary_attempts WHERE installed_version IS NULL")


# ---------------------------------------------------------------------------
# 在线自动维护、存储统计与离线压缩
# ---------------------------------------------------------------------------


def _main_db_path(connection: sqlite3.Connection) -> Path | None:
    for row in connection.execute("PRAGMA database_list").fetchall():
        if row[1] == "main" and isinstance(row[2], str) and row[2] and row[2] != ":memory:":
            return Path(row[2])
    return None


def _file_size(path: Path | None) -> int:
    if path is None or not path.is_file():
        return 0
    try:
        return path.stat().st_size
    except OSError:
        return 0


def _protected_evidence_keys(connection: sqlite3.Connection) -> set[tuple[str, int]]:
    """收集不得被 TTL 清理的证据快照键（Notebook 活跃文档、未完成计划与人工审查链接）。"""
    protected: set[tuple[str, int]] = set()
    for (raw,) in connection.execute("SELECT payload_json FROM notebook_documents").fetchall():
        doc = decode_object(as_text(raw).encode("utf-8"))
        ev_id = doc.get("evidence_id")
        ev_ver = doc.get("version")
        if isinstance(ev_id, str) and isinstance(ev_ver, int):
            protected.add((ev_id, ev_ver))
    for (ev_ref,) in connection.execute(
        "SELECT evidence FROM knowledge_plans WHERE state = 'pending'"
    ).fetchall():
        ref = as_text(ev_ref)
        if ref.startswith("slice:"):
            srow = connection.execute(
                "SELECT evidence_id, version FROM evidence_slices WHERE slice_ref = ?", (ref,)
            ).fetchone()
            if srow is not None:
                protected.add((as_text(srow[0]), as_int(srow[1])))
        else:
            for (ver,) in connection.execute(
                "SELECT version FROM evidence_items WHERE evidence_id = ?", (ref,)
            ).fetchall():
                protected.add((ref, as_int(ver)))
    for ev_id, ev_ver in connection.execute(
        "SELECT evidence_id, version FROM human_feedback_links"
    ).fetchall():
        protected.add((as_text(ev_id), as_int(ev_ver)))
    return protected


def _prune_evidence(
    connection: sqlite3.Connection,
    *,
    now: float,
    ttl_hours: int,
    max_mb: int,
) -> tuple[int, int]:
    protected = _protected_evidence_keys(connection)
    ttl_cutoff = now - ttl_hours * 3600.0
    deleted_items = 0

    candidates: list[tuple[object, ...]] = connection.execute(
        "SELECT evidence_id, version, byte_length, created_at FROM evidence_items "
        "ORDER BY created_at ASC, evidence_id ASC, version ASC"
    ).fetchall()
    expired_keys: list[tuple[str, int]] = []
    surviving: list[tuple[str, int, int]] = []
    total_bytes = 0
    for row in candidates:
        key = (as_text(row[0]), as_int(row[1]))
        size = as_int(row[2])
        created_at = as_float(row[3])
        if key not in protected and created_at < ttl_cutoff:
            expired_keys.append(key)
        else:
            total_bytes += size
            if key not in protected:
                surviving.append((key[0], key[1], size))

    if expired_keys:
        connection.executemany(
            "DELETE FROM evidence_items WHERE evidence_id = ? AND version = ?", expired_keys
        )
        deleted_items += len(expired_keys)

    budget_bytes = max(0, max_mb) * 1024 * 1024
    if total_bytes > budget_bytes:
        overflow = total_bytes - budget_bytes
        evict_keys: list[tuple[str, int]] = []
        reclaimed = 0
        for ev_id, ev_ver, size in surviving:
            if reclaimed >= overflow:
                break
            evict_keys.append((ev_id, ev_ver))
            reclaimed += size
        if evict_keys:
            connection.executemany(
                "DELETE FROM evidence_items WHERE evidence_id = ? AND version = ?", evict_keys
            )
            deleted_items += len(evict_keys)

    # 清理不再对应任何有效 evidence_items 或 inputs 的孤儿切片（保留 pending 计划引用）。
    deleted_slices = connection.execute(
        "DELETE FROM evidence_slices WHERE slice_ref NOT IN ("
        "  SELECT evidence FROM knowledge_plans WHERE state = 'pending'"
        ") AND NOT EXISTS ("
        "  SELECT 1 FROM evidence_items e "
        "  WHERE e.evidence_id = evidence_slices.evidence_id "
        "    AND e.version = evidence_slices.version"
        ") AND NOT EXISTS ("
        "  SELECT 1 FROM inputs i "
        "  WHERE i.input_id = evidence_slices.evidence_id AND evidence_slices.version = 1"
        ")"
    ).rowcount
    return deleted_items, max(0, deleted_slices)


def _prune_old_history(
    connection: sqlite3.Connection,
    *,
    now: float,
    history_retention_days: int,
) -> int:
    """硬删除超过保留天数的历史记录，严格保护未决收件箱、在途轮次、未完成计划与活跃活动。"""
    cutoff = now - history_retention_days * 86400.0
    cutoff_iso = to_timestamp(datetime.fromtimestamp(max(0.0, cutoff), UTC))
    deleted = 0

    deleted += max(
        0,
        connection.execute("DELETE FROM audio_facts WHERE occurred_at < ?", (cutoff,)).rowcount,
    )
    deleted += max(
        0,
        connection.execute(
            "DELETE FROM panel_controls WHERE state NOT IN ('admitted','running') "
            "AND admitted_at < ?",
            (cutoff,),
        ).rowcount,
    )
    deleted += max(
        0,
        connection.execute(
            "DELETE FROM minimum_wake_assessments WHERE state != 'pending' AND created_at < ?",
            (cutoff,),
        ).rowcount,
    )
    deleted += max(
        0,
        connection.execute(
            "DELETE FROM feedback_deliveries WHERE input_id IS NOT NULL AND occurred_at < ?",
            (cutoff,),
        ).rowcount,
    )
    deleted += max(
        0,
        connection.execute(
            "DELETE FROM model_requests WHERE state != 'running' AND created_at < ?",
            (cutoff,),
        ).rowcount,
    )

    protected_inputs = subject_storage.protected_input_ids(connection, None, unknown_since=cutoff)
    # 同时保护近期未结束行动、挂起待办、闹铃触发记录、活跃轮次所引用的输入。
    old_actions: list[tuple[object, ...]] = connection.execute(
        "SELECT action_id, input_id FROM actions "
        "WHERE state != 'running' AND created_at < ? "
        "AND NOT EXISTS(SELECT 1 FROM calls c WHERE c.action_id = actions.action_id "
        "  AND c.state IN ('prepared', 'started')) "
        "AND NOT EXISTS(SELECT 1 FROM pending_call_receipts p "
        "  JOIN calls c ON c.call_id = p.call_id WHERE c.action_id = actions.action_id)",
        (cutoff,),
    ).fetchall()
    drop_action_ids = [
        (as_text(r[0]),)
        for r in old_actions
        if r[1] is None or as_text(r[1]) not in protected_inputs
    ]
    if drop_action_ids:
        connection.executemany("DELETE FROM actions WHERE action_id = ?", drop_action_ids)
        deleted += len(drop_action_ids)

    deleted += max(
        0,
        connection.execute(
            "DELETE FROM subject_turns WHERE state != 'running' AND started_at < ? "
            "AND turn_id NOT IN ("
            "  SELECT active_turn FROM subject_sessions WHERE active_turn IS NOT NULL"
            ") AND turn_id NOT IN ("
            "  SELECT turn_id FROM failed_turns WHERE presented_in IS NULL"
            ")",
            (cutoff,),
        ).rowcount,
    )

    old_inputs: list[tuple[object, ...]] = connection.execute(
        "SELECT i.input_id FROM inputs i "
        "WHERE i.received_at < ? "
        "AND NOT EXISTS(SELECT 1 FROM pending_inputs p WHERE p.input_id = i.input_id) "
        "AND NOT EXISTS(SELECT 1 FROM turn_inputs ti WHERE ti.input_id = i.input_id) "
        "AND NOT EXISTS(SELECT 1 FROM alarm_firings af WHERE af.input_id = i.input_id)",
        (cutoff_iso,),
    ).fetchall()
    drop_input_ids = [(as_text(r[0]),) for r in old_inputs if as_text(r[0]) not in protected_inputs]
    if drop_input_ids:
        connection.executemany("DELETE FROM inputs WHERE input_id = ?", drop_input_ids)
        deleted += len(drop_input_ids)

    # 清理已终结的旧活动与已完成旧计划
    deleted += max(
        0,
        connection.execute(
            "DELETE FROM activities WHERE state IN ('completed','ended','failed') "
            "AND updated_at < ? "
            "AND NOT EXISTS(SELECT 1 FROM pending_activity_feedback p "
            "  JOIN activity_feedback f USING(feedback_id) "
            "  WHERE f.activity_id = activities.activity_id)",
            (cutoff,),
        ).rowcount,
    )
    deleted += max(
        0,
        connection.execute(
            "DELETE FROM knowledge_plans WHERE state = 'completed' AND due < ?",
            (cutoff,),
        ).rowcount,
    )
    return deleted


def run_maintenance(
    connection: sqlite3.Connection,
    policy: StorageRetentionPolicy = DEFAULT_RETENTION_POLICY,
    *,
    now: float | None = None,
    vacuum_pages: int = 256,
    optimize: bool = False,
) -> MaintenanceReport:
    """执行一次低开销在线维护：硬删除过期数据、清理未固定外部媒体并执行增量页回收。"""
    ts = time.time() if now is None else now
    freelist_before = as_int(connection.execute("PRAGMA freelist_count").fetchone()[0])

    media_to_unlink: list[tuple[str, str | None, int]] = []
    with connection:
        connection.execute("BEGIN IMMEDIATE")
        deleted_ev, deleted_slices = _prune_evidence(
            connection,
            now=ts,
            ttl_hours=policy.evidence_ttl_hours,
            max_mb=policy.evidence_max_mb,
        )
        deleted_traces, deleted_trace_bytes = model_storage.trim_debug_traces(
            connection,
            now=ts,
            max_count=policy.debug_trace_max_count,
            max_mb=policy.debug_trace_max_mb,
            ttl_hours=policy.debug_trace_ttl_hours,
        )
        deleted_history = _prune_old_history(
            connection, now=ts, history_retention_days=policy.history_retention_days
        )
        media_to_unlink, deleted_media_bytes = media_storage.collect_gc_candidates(
            connection,
            now=ts,
            media_retention_days=policy.media_retention_days,
            audio_retention_days=policy.audio_retention_days,
            media_max_mb=policy.media_max_mb,
        )

    # 仅在 SQLite 事务成功提交后再实际删除外部磁盘文件。
    deleted_media_files = media_storage.unlink_media_files(
        media_storage.media_root(connection), media_to_unlink
    )
    if media_storage.media_root(connection) is None:
        deleted_media_files = len(media_to_unlink)

    if vacuum_pages > 0:
        connection.execute(f"PRAGMA incremental_vacuum({int(vacuum_pages)})")
    connection.execute("PRAGMA wal_checkpoint(PASSIVE)")
    if optimize:
        connection.execute("PRAGMA optimize")

    freelist_after = as_int(connection.execute("PRAGMA freelist_count").fetchone()[0])
    reclaimed_pages = max(0, freelist_before - freelist_after)
    db_path = _main_db_path(connection)
    wal_path = None if db_path is None else db_path.with_name(db_path.name + "-wal")

    return MaintenanceReport(
        ran_at=ts,
        deleted_evidence_items=deleted_ev,
        deleted_evidence_slices=deleted_slices,
        deleted_debug_traces=deleted_traces,
        deleted_debug_trace_bytes=deleted_trace_bytes,
        deleted_media_files=deleted_media_files,
        deleted_media_bytes=deleted_media_bytes,
        deleted_history_rows=deleted_history,
        incremental_vacuum_pages=reclaimed_pages,
        freelist_pages_before=freelist_before,
        freelist_pages_after=freelist_after,
        db_bytes_after=_file_size(db_path),
        wal_bytes_after=_file_size(wal_path),
        media_disk_bytes_after=media_storage.media_disk_bytes(connection),
    )


def check_database(connection: sqlite3.Connection) -> JsonObject:
    """检查数据库页完整性与外键一致性，发现问题立即抛出 ``StorageError``。"""
    rows = connection.execute("PRAGMA quick_check").fetchall()
    broken = connection.execute("PRAGMA foreign_key_check").fetchmany(20)
    if rows != [("ok",)] or broken:
        raise StorageError(
            f"数据库完整性或外键检查失败（quick_check={rows!r}, fk_errors={len(broken)}），"
            "原库已保留。",
            code="invalid_record",
        )
    return {"quick_check": "ok", "foreign_key_check": "ok"}


def vacuum_database(connection: sqlite3.Connection) -> JsonObject:
    """先执行完整性检查，再执行 WAL 截断与全库 ``VACUUM`` 回收所有空闲页。"""
    checked = check_database(connection)
    db_path = _main_db_path(connection)
    before = _file_size(db_path)
    connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    connection.execute("VACUUM")
    connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    after = _file_size(db_path)
    return {
        **checked,
        "db_bytes_before": before,
        "db_bytes_after": after,
        "reclaimed_bytes": max(0, before - after),
    }


def storage_stats(connection: sqlite3.Connection, db_path: Path | None = None) -> JsonObject:
    """采集数据库体积、WAL 体积、空闲页、外部媒体目录大小及各表行数排行。"""
    resolved = db_path if db_path is not None else _main_db_path(connection)
    wal_path = None if resolved is None else resolved.with_name(resolved.name + "-wal")
    page_size = as_int(connection.execute("PRAGMA page_size").fetchone()[0])
    page_count = as_int(connection.execute("PRAGMA page_count").fetchone()[0])
    freelist_count = as_int(connection.execute("PRAGMA freelist_count").fetchone()[0])
    journal_mode = as_text(connection.execute("PRAGMA journal_mode").fetchone()[0])
    auto_vacuum = as_int(connection.execute("PRAGMA auto_vacuum").fetchone()[0])

    tables: list[str] = [
        as_text(r[0])
        for r in connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' "
            "AND name NOT LIKE 'sqlite_%' AND name NOT LIKE 'notebook_search_%' ORDER BY name"
        ).fetchall()
    ]
    table_counts: dict[str, JsonValue] = {}
    ranked: list[tuple[str, int]] = []
    for name in tables:
        count = as_int(connection.execute(f'SELECT count(*) FROM "{name}"').fetchone()[0])
        table_counts[name] = count
        ranked.append((name, count))
    ranked.sort(key=lambda item: (-item[1], item[0]))

    top_tables: list[JsonValue] = []
    try:
        dbstat_rows = connection.execute(
            "SELECT name, sum(pgsize) AS bytes FROM dbstat "
            "WHERE name NOT LIKE 'sqlite_%' GROUP BY name ORDER BY bytes DESC LIMIT 10"
        ).fetchall()
        top_tables = [{"name": as_text(r[0]), "bytes": as_int(r[1])} for r in dbstat_rows]
    except sqlite3.OperationalError:
        top_tables = [{"name": name, "rows": count} for name, count in ranked[:10]]

    media_count = as_int(connection.execute("SELECT count(*) FROM media").fetchone()[0])
    pinned_media_count = as_int(
        connection.execute("SELECT count(*) FROM media WHERE pinned = 1").fetchone()[0]
    )
    debug_trace_row = connection.execute(
        "SELECT coalesce(sum(byte_length), 0) FROM model_debug_traces"
    ).fetchone()
    debug_trace_bytes = as_int(debug_trace_row[0])

    return {
        "db_bytes": _file_size(resolved),
        "wal_bytes": _file_size(wal_path),
        "logical_db_bytes": page_size * page_count,
        "freelist_pages": freelist_count,
        "freelist_bytes": page_size * freelist_count,
        "media_disk_bytes": media_storage.media_disk_bytes(connection),
        "media_count": media_count,
        "pinned_media_count": pinned_media_count,
        "debug_trace_bytes": debug_trace_bytes,
        "journal_mode": journal_mode,
        "auto_vacuum": auto_vacuum,
        "table_counts": table_counts,
        "top_tables": top_tables,
    }
