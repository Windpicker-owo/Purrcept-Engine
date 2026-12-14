"""Notebook 派生文档目录、事件段主表、段级 FTS5/向量索引与增量整理/复核队列。"""

from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Callable

from purrcept_engine.domain.evidence.models import EvidencePage, EvidenceSnapshot
from purrcept_engine.domain.notebook.contracts import Document, Publication
from purrcept_engine.domain.notebook.search import (
    auto_query_terms,
    index_tokens,
    lexical_coverage,
    query_terms,
)
from purrcept_engine.domain.notebook.segments import (
    NoteSegment,
    SegmentHit,
    SegmentWork,
    diff_segments,
    parse_segments,
)
from purrcept_engine.infrastructure.sqlite import evidence
from purrcept_engine.infrastructure.sqlite.rows import (
    SqliteSubmit,
    as_float,
    as_int,
    as_opt_text,
    as_text,
)
from purrcept_engine.values import JsonObject, decode_object

SCHEMA = (
    "CREATE TABLE notebook_documents ("
    "plugin TEXT NOT NULL, "
    "path TEXT NOT NULL, "
    "file_version TEXT NOT NULL, "
    "payload_json TEXT NOT NULL, "
    "mtime_ns INTEGER NOT NULL DEFAULT 0, "
    "byte_size INTEGER NOT NULL DEFAULT 0, "
    "is_skill INTEGER NOT NULL DEFAULT 0, "
    "PRIMARY KEY(plugin, path))",
    "CREATE TABLE notebook_segments ("
    "plugin TEXT NOT NULL, "
    "seg_id TEXT NOT NULL, "
    "path TEXT NOT NULL, "
    "ordinal INTEGER NOT NULL, "
    "seg_rev INTEGER NOT NULL DEFAULT 1, "
    "start_char INTEGER NOT NULL, "
    "end_char INTEGER NOT NULL, "
    "content_hash TEXT NOT NULL, "
    "heading TEXT NOT NULL DEFAULT '', "
    "text TEXT NOT NULL, "
    "source_context TEXT NOT NULL DEFAULT '', "
    "occurred_at REAL NOT NULL, "
    "status TEXT NOT NULL DEFAULT 'active', "
    "PRIMARY KEY(plugin, seg_id))",
    "CREATE INDEX notebook_segments_path ON notebook_segments(plugin, path, ordinal)",
    "CREATE VIRTUAL TABLE notebook_segment_fts USING fts5("
    "plugin UNINDEXED, seg_id UNINDEXED, path UNINDEXED, heading, terms)",
    "CREATE TABLE notebook_segment_vectors ("
    "plugin TEXT NOT NULL, "
    "seg_id TEXT NOT NULL, "
    "content_hash TEXT NOT NULL, "
    "model TEXT NOT NULL, "
    "dim INTEGER NOT NULL, "
    "vector_blob BLOB NOT NULL, "
    "PRIMARY KEY(plugin, seg_id, model))",
    "CREATE TABLE notebook_segment_work ("
    "plugin TEXT NOT NULL, "
    "seg_id TEXT NOT NULL, "
    "path TEXT NOT NULL, "
    "target_rev INTEGER NOT NULL, "
    "kind TEXT NOT NULL, "
    "target_memory_path TEXT NOT NULL DEFAULT '', "
    "diff_json TEXT, "
    "queued_at REAL NOT NULL, "
    "attempts INTEGER NOT NULL DEFAULT 0, "
    "next_attempt_at REAL NOT NULL DEFAULT 0, "
    "state TEXT NOT NULL DEFAULT 'pending', "
    "reason TEXT, "
    "PRIMARY KEY(plugin, seg_id, kind, target_memory_path))",
    "CREATE INDEX notebook_segment_work_queue ON notebook_segment_work(plugin, state, queued_at)",
    "CREATE TABLE notebook_memory_citations ("
    "plugin TEXT NOT NULL, "
    "memory_path TEXT NOT NULL, "
    "seg_id TEXT NOT NULL, "
    "seg_rev INTEGER NOT NULL, "
    "PRIMARY KEY(plugin, memory_path, seg_id))",
    "CREATE INDEX notebook_citations_seg ON notebook_memory_citations(plugin, seg_id)",
    "CREATE TABLE notebook_publications ("
    "plugin TEXT NOT NULL, "
    "identity TEXT NOT NULL, "
    "payload_json TEXT NOT NULL, "
    "state TEXT NOT NULL, "
    "PRIMARY KEY(plugin, identity))",
)


def initialize(connection: sqlite3.Connection) -> None:
    """校验 Notebook v20 派生索引与段级队列所需表列齐全。"""
    connection.execute(
        "SELECT plugin, path, file_version, payload_json, mtime_ns, byte_size, is_skill "
        "FROM notebook_documents LIMIT 0"
    )
    connection.execute(
        "SELECT plugin, seg_id, path, ordinal, seg_rev, start_char, end_char, content_hash, "
        "heading, text, source_context, occurred_at, status FROM notebook_segments LIMIT 0"
    )
    connection.execute(
        "SELECT plugin, seg_id, content_hash, model, dim, vector_blob "
        "FROM notebook_segment_vectors LIMIT 0"
    )
    connection.execute(
        "SELECT plugin, seg_id, path, target_rev, kind, target_memory_path, diff_json, "
        "queued_at, attempts, next_attempt_at, state, reason FROM notebook_segment_work LIMIT 0"
    )
    connection.execute(
        "SELECT plugin, memory_path, seg_id, seg_rev FROM notebook_memory_citations LIMIT 0"
    )
    connection.execute(
        "SELECT plugin, identity, payload_json, state FROM notebook_publications LIMIT 0"
    )


def _row_to_segment(row: tuple[object, ...]) -> NoteSegment:
    status = as_text(row[11])
    if status not in ("active", "deleted"):
        raise ValueError(f"无效段状态：{status!r}")
    return NoteSegment(
        seg_id=as_text(row[0]),
        path=as_text(row[1]),
        ordinal=as_int(row[2]),
        seg_rev=as_int(row[3]),
        start_char=as_int(row[4]),
        end_char=as_int(row[5]),
        content_hash=as_text(row[6]),
        heading=as_text(row[7]),
        text=as_text(row[8]),
        source_context=as_text(row[9]),
        occurred_at=as_float(row[10]),
        status=status,
    )


def _load_path_segments(
    connection: sqlite3.Connection, plugin: str, path: str, *, include_deleted: bool = False
) -> tuple[NoteSegment, ...]:
    where = "" if include_deleted else "AND status = 'active' "
    rows = connection.execute(
        "SELECT seg_id, path, ordinal, seg_rev, start_char, end_char, content_hash, "
        "heading, text, source_context, occurred_at, status "
        f"FROM notebook_segments WHERE plugin = ? AND path = ? {where}ORDER BY ordinal, seg_id",
        (plugin, path),
    ).fetchall()
    return tuple(_row_to_segment(r) for r in rows)


def _upsert_fts(connection: sqlite3.Connection, plugin: str, segment: NoteSegment) -> None:
    connection.execute(
        "DELETE FROM notebook_segment_fts WHERE plugin = ? AND seg_id = ?",
        (plugin, segment.seg_id),
    )
    body_tokens = " ".join(index_tokens(segment.heading + "\n" + segment.text))
    connection.execute(
        "INSERT INTO notebook_segment_fts VALUES (?, ?, ?, ?, ?)",
        (plugin, segment.seg_id, segment.path, segment.heading, body_tokens),
    )


def _enqueue_reconcile_for_segment(
    connection: sqlite3.Connection,
    plugin: str,
    seg_id: str,
    path: str,
    target_rev: int,
    diff_payload: dict[str, object],
    now: float,
) -> None:
    cited = connection.execute(
        "SELECT memory_path FROM notebook_memory_citations WHERE plugin = ? AND seg_id = ?",
        (plugin, seg_id),
    ).fetchall()
    if not cited:
        return
    encoded_diff = json.dumps(diff_payload, ensure_ascii=False, separators=(",", ":"))
    for (raw_mem_path,) in cited:
        mem_path = as_text(raw_mem_path)
        connection.execute(
            "INSERT INTO notebook_segment_work("
            "plugin, seg_id, path, target_rev, kind, target_memory_path, diff_json, "
            "queued_at, attempts, next_attempt_at, state, reason) "
            "VALUES (?, ?, ?, ?, 'reconcile', ?, ?, ?, 0, 0, 'pending', NULL) "
            "ON CONFLICT(plugin, seg_id, kind, target_memory_path) DO UPDATE SET "
            "path = excluded.path, target_rev = excluded.target_rev, "
            "diff_json = excluded.diff_json, queued_at = excluded.queued_at, "
            "attempts = 0, next_attempt_at = 0, state = 'pending', reason = NULL",
            (plugin, seg_id, path, target_rev, mem_path, encoded_diff, now),
        )


def _extract_body_start(snapshot: EvidenceSnapshot) -> int:
    try:
        src = decode_object(snapshot.source_json.encode("utf-8"))
        raw = src.get("body_start")
        if isinstance(raw, int) and not isinstance(raw, bool) and 0 <= raw <= len(snapshot.text):
            return raw
    except ValueError:
        pass
    return 0


def _move_memory_paths(c: sqlite3.Connection, plugin: str, src: str, dest: str) -> None:
    """在旧路径被移除前，按完整路径边界迁移文件或目录的引用和复核任务。"""
    for table, column in (
        ("notebook_memory_citations", "memory_path"),
        ("notebook_segment_work", "target_memory_path"),
    ):
        c.execute(
            f"UPDATE OR REPLACE {table} SET {column} = ? || substr({column}, length(?) + 1) "
            f"WHERE plugin = ? AND ({column} = ? OR substr({column}, 1, length(?) + 1) = ? || '/')",
            (dest, src, plugin, src, src, src),
        )


class NotebookLedger:
    """按插件实例隔离的 Notebook 段级派生索引与增量整理账本。"""

    def __init__(self, submit: SqliteSubmit, instance_id: str) -> None:
        self._submit = submit
        self.instance_id = instance_id

    async def _run[T](
        self, operation: Callable[[sqlite3.Connection], T], *, write: bool = False
    ) -> T:
        return await self._submit(operation, logical_bytes=0, writing=write)

    async def documents(self) -> tuple[Document, ...]:
        """读取本实例当前已登记的派生文档目录。"""
        return await self._run(
            lambda c: tuple(
                Document.model_validate_json(as_text(row[0]))
                for row in c.execute(
                    "SELECT payload_json FROM notebook_documents WHERE plugin = ? ORDER BY path",
                    (self.instance_id,),
                )
            )
        )

    async def segments_for_path(
        self, path: str, *, include_deleted: bool = False
    ) -> tuple[NoteSegment, ...]:
        """读取指定路径的事件段列表。"""
        return await self._run(
            lambda c: _load_path_segments(
                c, self.instance_id, path, include_deleted=include_deleted
            )
        )

    async def get_segment(self, seg_id: str) -> NoteSegment | None:
        """按段 ID 查询单条事件段（包含 deleted 供恢复时标明已删除）。"""

        def query(c: sqlite3.Connection) -> NoteSegment | None:
            row = c.execute(
                "SELECT seg_id, path, ordinal, seg_rev, start_char, end_char, content_hash, "
                "heading, text, source_context, occurred_at, status "
                "FROM notebook_segments WHERE plugin = ? AND seg_id = ?",
                (self.instance_id, seg_id),
            ).fetchone()
            return None if row is None else _row_to_segment(row)

        return await self._run(query)

    async def register(
        self,
        document: Document,
        segments: tuple[NoteSegment, ...] = (),
        *,
        needs_work: bool,
    ) -> None:
        """登记新版本文档并按段差分更新 FTS5、向量与整理/复核队列，未变段零开销。"""

        def commit(c: sqlite3.Connection) -> None:
            with c:
                c.execute("BEGIN IMMEDIATE")
                prior = c.execute(
                    "SELECT file_version FROM notebook_documents WHERE plugin = ? AND path = ?",
                    (self.instance_id, document.path),
                ).fetchone()
                old_segments = _load_path_segments(
                    c, self.instance_id, document.path, include_deleted=False
                )
                if prior is not None and prior[0] == document.file_version and old_segments:
                    return
                snapshot = evidence.get_evidence(c, document.evidence_id, version=document.version)
                if snapshot is None:
                    raise ValueError("Notebook 登记缺少确切原文快照。")

                all_existing = _load_path_segments(
                    c, self.instance_id, document.path, include_deleted=True
                )
                aligned = (
                    segments
                    if segments
                    else parse_segments(
                        document.path,
                        snapshot.text,
                        body_start=_extract_body_start(snapshot),
                        occurred_at=document.updated_at,
                        existing=all_existing,
                    )
                )

                c.execute(
                    "INSERT INTO notebook_documents("
                    "plugin, path, file_version, payload_json, mtime_ns, byte_size, is_skill) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(plugin, path) DO UPDATE SET "
                    "file_version = excluded.file_version, payload_json = excluded.payload_json, "
                    "mtime_ns = excluded.mtime_ns, byte_size = excluded.byte_size, "
                    "is_skill = excluded.is_skill",
                    (
                        self.instance_id,
                        document.path,
                        document.file_version,
                        document.model_dump_json(),
                        document.mtime_ns,
                        document.byte_size,
                        1 if document.skill else 0,
                    ),
                )

                diff = diff_segments(old_segments, aligned)
                now = time.time()

                for seg in diff.unchanged:
                    c.execute(
                        "UPDATE notebook_segments "
                        "SET ordinal = ?, start_char = ?, end_char = ?, status = 'active' "
                        "WHERE plugin = ? AND seg_id = ?",
                        (seg.ordinal, seg.start_char, seg.end_char, self.instance_id, seg.seg_id),
                    )

                deleted_ids = {s.seg_id for s in all_existing if s.status == "deleted"}
                for seg in diff.added:
                    if seg.seg_id in deleted_ids:
                        # 恢复与删除可能在同一批复核开始前发生，旧删除任务不能再生效。
                        c.execute(
                            "DELETE FROM notebook_segment_work WHERE plugin = ? AND seg_id = ?",
                            (self.instance_id, seg.seg_id),
                        )
                        if needs_work:
                            _enqueue_reconcile_for_segment(
                                c,
                                self.instance_id,
                                seg.seg_id,
                                seg.path,
                                seg.seg_rev,
                                {
                                    "event": "restored",
                                    "seg_id": seg.seg_id,
                                    "path": seg.path,
                                    "new_rev": seg.seg_rev,
                                    "new_text": seg.text,
                                },
                                now,
                            )
                    c.execute(
                        "INSERT INTO notebook_segments("
                        "plugin, seg_id, path, ordinal, seg_rev, start_char, end_char, "
                        "content_hash, heading, text, source_context, occurred_at, status) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'active') "
                        "ON CONFLICT(plugin, seg_id) DO UPDATE SET "
                        "path = excluded.path, ordinal = excluded.ordinal, "
                        "seg_rev = excluded.seg_rev, start_char = excluded.start_char, "
                        "end_char = excluded.end_char, content_hash = excluded.content_hash, "
                        "heading = excluded.heading, text = excluded.text, "
                        "source_context = excluded.source_context, "
                        "occurred_at = excluded.occurred_at, status = 'active'",
                        (
                            self.instance_id,
                            seg.seg_id,
                            seg.path,
                            seg.ordinal,
                            seg.seg_rev,
                            seg.start_char,
                            seg.end_char,
                            seg.content_hash,
                            seg.heading,
                            seg.text,
                            seg.source_context,
                            seg.occurred_at,
                        ),
                    )
                    _upsert_fts(c, self.instance_id, seg)
                    if needs_work:
                        c.execute(
                            "INSERT INTO notebook_segment_work("
                            "plugin, seg_id, path, target_rev, kind, target_memory_path, "
                            "diff_json, queued_at, attempts, next_attempt_at, state, reason) "
                            "VALUES (?, ?, ?, ?, 'ingest', '', NULL, ?, 0, 0, 'pending', NULL) "
                            "ON CONFLICT(plugin, seg_id, kind, target_memory_path) DO UPDATE SET "
                            "path = excluded.path, target_rev = excluded.target_rev, "
                            "queued_at = excluded.queued_at, attempts = 0, next_attempt_at = 0, "
                            "state = 'pending', reason = NULL",
                            (self.instance_id, seg.seg_id, seg.path, seg.seg_rev, now),
                        )

                for old_seg, new_seg in diff.modified:
                    c.execute(
                        "UPDATE notebook_segments SET ordinal = ?, seg_rev = ?, start_char = ?, "
                        "end_char = ?, content_hash = ?, heading = ?, text = ?, "
                        "source_context = ?, occurred_at = ?, status = 'active' "
                        "WHERE plugin = ? AND seg_id = ?",
                        (
                            new_seg.ordinal,
                            new_seg.seg_rev,
                            new_seg.start_char,
                            new_seg.end_char,
                            new_seg.content_hash,
                            new_seg.heading,
                            new_seg.text,
                            new_seg.source_context,
                            new_seg.occurred_at,
                            self.instance_id,
                            new_seg.seg_id,
                        ),
                    )
                    _upsert_fts(c, self.instance_id, new_seg)
                    c.execute(
                        "DELETE FROM notebook_segment_vectors WHERE plugin = ? AND seg_id = ?",
                        (self.instance_id, new_seg.seg_id),
                    )
                    if needs_work:
                        c.execute(
                            "INSERT INTO notebook_segment_work("
                            "plugin, seg_id, path, target_rev, kind, target_memory_path, "
                            "diff_json, queued_at, attempts, next_attempt_at, state, reason) "
                            "VALUES (?, ?, ?, ?, 'ingest', '', NULL, ?, 0, 0, 'pending', NULL) "
                            "ON CONFLICT(plugin, seg_id, kind, target_memory_path) DO UPDATE SET "
                            "path = excluded.path, target_rev = excluded.target_rev, "
                            "queued_at = excluded.queued_at, attempts = 0, next_attempt_at = 0, "
                            "state = 'pending', reason = NULL",
                            (self.instance_id, new_seg.seg_id, new_seg.path, new_seg.seg_rev, now),
                        )
                        _enqueue_reconcile_for_segment(
                            c,
                            self.instance_id,
                            new_seg.seg_id,
                            new_seg.path,
                            new_seg.seg_rev,
                            {
                                "event": "modified",
                                "seg_id": new_seg.seg_id,
                                "path": new_seg.path,
                                "old_rev": old_seg.seg_rev,
                                "new_rev": new_seg.seg_rev,
                                "old_text": old_seg.text,
                                "new_text": new_seg.text,
                            },
                            now,
                        )

                for deleted_seg in diff.deleted:
                    next_rev = deleted_seg.seg_rev + 1
                    c.execute(
                        "UPDATE notebook_segments SET status = 'deleted', seg_rev = ? "
                        "WHERE plugin = ? AND seg_id = ?",
                        (next_rev, self.instance_id, deleted_seg.seg_id),
                    )
                    c.execute(
                        "DELETE FROM notebook_segment_fts WHERE plugin = ? AND seg_id = ?",
                        (self.instance_id, deleted_seg.seg_id),
                    )
                    c.execute(
                        "DELETE FROM notebook_segment_vectors WHERE plugin = ? AND seg_id = ?",
                        (self.instance_id, deleted_seg.seg_id),
                    )
                    c.execute(
                        "DELETE FROM notebook_segment_work "
                        "WHERE plugin = ? AND seg_id = ? AND kind = 'ingest'",
                        (self.instance_id, deleted_seg.seg_id),
                    )
                    if needs_work:
                        _enqueue_reconcile_for_segment(
                            c,
                            self.instance_id,
                            deleted_seg.seg_id,
                            deleted_seg.path,
                            next_rev,
                            {
                                "event": "deleted",
                                "seg_id": deleted_seg.seg_id,
                                "path": deleted_seg.path,
                                "old_rev": deleted_seg.seg_rev,
                                "old_text": deleted_seg.text,
                            },
                            now,
                        )

                if not needs_work:
                    c.execute(
                        "DELETE FROM notebook_segment_work "
                        "WHERE plugin = ? AND path = ? AND kind = 'ingest'",
                        (self.instance_id, document.path),
                    )

        await self._run(commit, write=True)

    async def remove(self, paths: tuple[str, ...]) -> None:
        """移除已删除路径的文档、段索引与向量，并为引用其段的 memory/ 页入队复核。"""

        def commit(c: sqlite3.Connection) -> None:
            now = time.time()
            with c:
                for path in paths:
                    active = _load_path_segments(c, self.instance_id, path, include_deleted=False)
                    for seg in active:
                        next_rev = seg.seg_rev + 1
                        c.execute(
                            "UPDATE notebook_segments SET status = 'deleted', seg_rev = ? "
                            "WHERE plugin = ? AND seg_id = ?",
                            (next_rev, self.instance_id, seg.seg_id),
                        )
                        c.execute(
                            "DELETE FROM notebook_segment_fts WHERE plugin = ? AND seg_id = ?",
                            (self.instance_id, seg.seg_id),
                        )
                        c.execute(
                            "DELETE FROM notebook_segment_vectors WHERE plugin = ? AND seg_id = ?",
                            (self.instance_id, seg.seg_id),
                        )
                        c.execute(
                            "DELETE FROM notebook_segment_work "
                            "WHERE plugin = ? AND seg_id = ? AND kind = 'ingest'",
                            (self.instance_id, seg.seg_id),
                        )
                        if not path.lower().startswith("memory/"):
                            _enqueue_reconcile_for_segment(
                                c,
                                self.instance_id,
                                seg.seg_id,
                                path,
                                next_rev,
                                {
                                    "event": "deleted",
                                    "seg_id": seg.seg_id,
                                    "path": path,
                                    "old_rev": seg.seg_rev,
                                    "old_text": seg.text,
                                },
                                now,
                            )
                    if path.lower().startswith("memory/"):
                        c.execute(
                            "DELETE FROM notebook_memory_citations "
                            "WHERE plugin = ? AND memory_path = ?",
                            (self.instance_id, path),
                        )
                        c.execute(
                            "DELETE FROM notebook_segment_work "
                            "WHERE plugin = ? AND kind = 'reconcile' AND target_memory_path = ?",
                            (self.instance_id, path),
                        )
                    c.execute(
                        "DELETE FROM notebook_documents WHERE plugin = ? AND path = ?",
                        (self.instance_id, path),
                    )

        if paths:
            await self._run(commit, write=True)

    async def pending(self, *, limit: int = 32) -> tuple[SegmentWork, ...]:
        """先按可执行性再按排队时间取任务，避免退避中的旧段占满整批名额。"""
        if not 1 <= limit <= 64:
            raise ValueError("Notebook 每批待办必须在 1 至 64 之间。")

        def query(c: sqlite3.Connection) -> tuple[SegmentWork, ...]:
            rows = c.execute(
                "SELECT seg_id, path, target_rev, kind, target_memory_path, diff_json, "
                "queued_at, attempts, next_attempt_at, state, reason "
                "FROM notebook_segment_work "
                "WHERE plugin = ? AND state = 'pending' "
                "ORDER BY next_attempt_at > ?, queued_at, seg_id, kind, target_memory_path LIMIT ?",
                (self.instance_id, time.time(), limit),
            ).fetchall()
            result: list[SegmentWork] = []
            for row in rows:
                kind = as_text(row[3])
                state = as_text(row[9])
                if kind not in ("ingest", "reconcile") or state not in ("pending", "dead_letter"):
                    continue
                result.append(
                    SegmentWork(
                        seg_id=as_text(row[0]),
                        path=as_text(row[1]),
                        target_rev=as_int(row[2]),
                        kind=kind,
                        target_memory_path=as_text(row[4]),
                        diff_json=as_opt_text(row[5]),
                        queued_at=as_float(row[6]),
                        attempts=as_int(row[7]),
                        next_attempt_at=as_float(row[8]),
                        state=state,
                        reason=as_opt_text(row[10]),
                    )
                )
            return tuple(result)

        return await self._run(query)

    async def complete_work(
        self,
        work: SegmentWork,
        *,
        citations: tuple[tuple[str, str, int], ...] = (),
        deleted_memory_paths: tuple[str, ...] = (),
        memory_moves: tuple[tuple[str, str], ...] = (),
        publications: tuple[Publication, ...] = (),
    ) -> None:
        """原子结案匹配修订号的段级任务，并同步更新衍生记忆引用反查表。"""

        def commit(c: sqlite3.Connection) -> None:
            with c:
                removed = c.execute(
                    "DELETE FROM notebook_segment_work "
                    "WHERE plugin = ? AND seg_id = ? AND target_rev = ? "
                    "AND kind = ? AND target_memory_path = ?",
                    (
                        self.instance_id,
                        work.seg_id,
                        work.target_rev,
                        work.kind,
                        work.target_memory_path,
                    ),
                )
                if not removed.rowcount:
                    if publications:
                        raise ValueError("发布期间整理任务已被替换。")
                    return
                for src, dest in memory_moves:
                    _move_memory_paths(c, self.instance_id, src, dest)
                for mem_path, seg_id, seg_rev in citations:
                    c.execute(
                        "INSERT INTO notebook_memory_citations("
                        "plugin, memory_path, seg_id, seg_rev) VALUES (?, ?, ?, ?) "
                        "ON CONFLICT(plugin, memory_path, seg_id) DO UPDATE SET "
                        "seg_rev = excluded.seg_rev",
                        (self.instance_id, mem_path, seg_id, seg_rev),
                    )
                for mem_path in deleted_memory_paths:
                    c.execute(
                        "DELETE FROM notebook_memory_citations "
                        "WHERE plugin = ? AND memory_path = ?",
                        (self.instance_id, mem_path),
                    )
                if work.kind == "reconcile" and work.target_memory_path:
                    seg_row = c.execute(
                        "SELECT status FROM notebook_segments WHERE plugin = ? AND seg_id = ?",
                        (self.instance_id, work.seg_id),
                    ).fetchone()
                    if seg_row is None or as_text(seg_row[0]) == "deleted":
                        c.execute(
                            "DELETE FROM notebook_memory_citations "
                            "WHERE plugin = ? AND memory_path = ? AND seg_id = ?",
                            (self.instance_id, work.target_memory_path, work.seg_id),
                        )

                # 文件全部落位后，引用、待办和发布状态以同一事务为提交点。
                for pub in publications:
                    confirmed = c.execute(
                        "UPDATE notebook_publications SET state = 'confirmed', payload_json = ? "
                        "WHERE plugin = ? AND identity = ? AND state = 'pending'",
                        (
                            pub.model_dump_json(exclude={"rollback_content"}),
                            self.instance_id,
                            pub.identity,
                        ),
                    )
                    if confirmed.rowcount != 1:
                        raise ValueError("记忆页缺少待确认的发布意图。")

        await self._run(commit, write=True)

    async def move_memory_paths(self, src: str, dest: str) -> None:
        """前台文件移动已落盘，在目录对账前同步其引用和复核任务。"""

        def commit(c: sqlite3.Connection) -> None:
            with c:
                _move_memory_paths(c, self.instance_id, src, dest)

        await self._run(commit, write=True)

    async def postpone(
        self,
        works: tuple[SegmentWork, ...],
        reason: str,
        *,
        max_attempts: int = 5,
    ) -> None:
        """对单段失败任务按指数退避延后重试，超出重试上限后转入 dead_letter 暴露排障。"""

        def commit(c: sqlite3.Connection) -> None:
            now = time.time()
            with c:
                for work in works:
                    c.execute(
                        "UPDATE notebook_segment_work SET "
                        "next_attempt_at = ? + min(3600, 60 * (1 << min(attempts, 6))), "
                        "attempts = attempts + 1, "
                        "state = CASE WHEN attempts + 1 >= ? "
                        "THEN 'dead_letter' ELSE 'pending' END, "
                        "reason = ? "
                        "WHERE plugin = ? AND seg_id = ? AND target_rev = ? "
                        "AND kind = ? AND target_memory_path = ?",
                        (
                            now,
                            max_attempts,
                            reason,
                            self.instance_id,
                            work.seg_id,
                            work.target_rev,
                            work.kind,
                            work.target_memory_path,
                        ),
                    )

        if works:
            await self._run(commit, write=True)

    async def exclude_home(self, path: str) -> None:
        """迁移时没有插件配置，首次加载才知道哪一页不能作为后台整理来源。"""

        def commit(c: sqlite3.Connection) -> None:
            with c:
                c.execute(
                    "DELETE FROM notebook_segment_work WHERE plugin = ? AND "
                    "(path = ? COLLATE NOCASE OR target_memory_path = ? COLLATE NOCASE)",
                    (self.instance_id, path, path),
                )

        await self._run(commit, write=True)

    async def publications(self) -> tuple[Publication, ...]:
        """读取尚未结案的待恢复发布记录。"""
        return await self._run(
            lambda c: tuple(
                Publication.model_validate_json(as_text(r[0]))
                for r in c.execute(
                    "SELECT payload_json FROM notebook_publications "
                    "WHERE plugin = ? AND state = 'pending'",
                    (self.instance_id,),
                )
            )
        )

    async def intend(self, publication: Publication) -> None:
        """在写入磁盘前记录发布意图。"""

        def commit(c: sqlite3.Connection) -> None:
            with c:
                c.execute(
                    "INSERT INTO notebook_publications VALUES (?, ?, ?, 'pending')",
                    (self.instance_id, publication.identity, publication.model_dump_json()),
                )

        await self._run(commit, write=True)

    async def settle(self, identity: str, state: str) -> None:
        """更新发布记录的最终状态（confirmed / conflict / unknown）。"""
        if state not in ("confirmed", "conflict", "unknown"):
            raise ValueError("未知 Notebook 发布状态。")

        def commit(c: sqlite3.Connection) -> None:
            with c:
                c.execute(
                    "UPDATE notebook_publications SET state = ?, "
                    "payload_json = json_remove(payload_json, '$.rollback_content') "
                    "WHERE plugin = ? AND identity = ?",
                    (state, self.instance_id, identity),
                )

        await self._run(commit, write=True)

    async def search_segments(
        self,
        query: str,
        *,
        path: str = "",
        limit: int = 40,
        conversational: bool = False,
    ) -> tuple[SegmentHit, ...]:
        """按事件段粒度执行保留词频的 FTS5 BM25 检索，并计算查询覆盖率。"""
        if not 1 <= limit <= 100:
            raise ValueError("Notebook 检索条数必须在 1 至 100 之间。")
        terms = auto_query_terms(query) if conversational else query_terms(query)
        if not terms:
            return ()
        expression = " OR ".join('"' + term + '"' for term in terms)

        def select(c: sqlite3.Connection) -> tuple[SegmentHit, ...]:
            rows = c.execute(
                "SELECT s.seg_id, s.path, s.seg_rev, s.start_char, s.end_char, "
                "s.heading, s.text, s.source_context, s.occurred_at, d.file_version, "
                "bm25(notebook_segment_fts) AS rank_score "
                "FROM notebook_segment_fts f "
                "JOIN notebook_segments s ON f.plugin = s.plugin AND f.seg_id = s.seg_id "
                "JOIN notebook_documents d ON s.plugin = d.plugin AND s.path = d.path "
                "WHERE notebook_segment_fts MATCH ? AND f.plugin = ? AND s.status = 'active' "
                "AND (? = '' OR s.path = ? OR substr(s.path, 1, length(?) + 1) = ? || '/') "
                "ORDER BY rank_score, s.path, s.ordinal LIMIT ?",
                (expression, self.instance_id, path, path, path, path, limit),
            ).fetchall()
            hits: list[SegmentHit] = []
            for row in rows:
                heading = as_text(row[5])
                body = as_text(row[6])
                matched, coverage = lexical_coverage(terms, heading + "\n" + body)
                hits.append(
                    SegmentHit(
                        seg_id=as_text(row[0]),
                        path=as_text(row[1]),
                        seg_rev=as_int(row[2]),
                        start_char=as_int(row[3]),
                        end_char=as_int(row[4]),
                        heading=heading,
                        text=body,
                        source_context=as_text(row[7]),
                        occurred_at=as_float(row[8]),
                        file_version=as_text(row[9]),
                        bm25_score=as_float(row[10]),
                        idf_coverage=coverage,
                        matched_terms=matched,
                    )
                )
            return tuple(hits)

        return await self._run(select)

    async def search(
        self, query: str, *, path: str = "", limit: int = 40
    ) -> tuple[EvidenceSnapshot, ...]:
        """按段级 FTS5 检索并按路径聚合返回对应文档快照。"""
        hits = await self.search_segments(query, path=path, limit=min(100, max(limit * 3, 40)))
        if not hits:
            return ()
        ordered_paths = tuple(dict.fromkeys(hit.path for hit in hits))[:limit]

        def resolve(c: sqlite3.Connection) -> tuple[EvidenceSnapshot, ...]:
            snapshots: list[EvidenceSnapshot] = []
            for doc_path in ordered_paths:
                row = c.execute(
                    "SELECT payload_json FROM notebook_documents WHERE plugin = ? AND path = ?",
                    (self.instance_id, doc_path),
                ).fetchone()
                if row is None:
                    continue
                doc = Document.model_validate_json(as_text(row[0]))
                snap = evidence.get_evidence(c, doc.evidence_id, version=doc.version)
                if snap is not None:
                    snapshots.append(snap)
            return tuple(snapshots)

        return await self._run(resolve)

    async def unembedded_segments(self, model: str, *, limit: int = 64) -> tuple[NoteSegment, ...]:
        """查询活跃但尚未建立或已过期的事件段，供后台批量计算向量。"""

        def query(c: sqlite3.Connection) -> tuple[NoteSegment, ...]:
            rows = c.execute(
                "SELECT s.seg_id, s.path, s.ordinal, s.seg_rev, s.start_char, s.end_char, "
                "s.content_hash, s.heading, s.text, s.source_context, s.occurred_at, s.status "
                "FROM notebook_segments s "
                "LEFT JOIN notebook_segment_vectors v "
                "ON v.plugin = s.plugin AND v.seg_id = s.seg_id AND v.model = ? "
                "WHERE s.plugin = ? AND s.status = 'active' "
                "AND (v.content_hash IS NULL OR v.content_hash != s.content_hash) "
                "ORDER BY s.occurred_at DESC, s.seg_id LIMIT ?",
                (model, self.instance_id, limit),
            ).fetchall()
            return tuple(_row_to_segment(r) for r in rows)

        return await self._run(query)

    async def segment_vectors(self, model: str) -> tuple[tuple[NoteSegment, str, bytes], ...]:
        """读取指定向量空间下全部当前活跃事件段的归一化 float32 BLOB。"""

        def query(c: sqlite3.Connection) -> tuple[tuple[NoteSegment, str, bytes], ...]:
            rows = c.execute(
                "SELECT s.seg_id, s.path, s.ordinal, s.seg_rev, s.start_char, s.end_char, "
                "s.content_hash, s.heading, s.text, s.source_context, s.occurred_at, s.status, "
                "d.file_version, v.vector_blob "
                "FROM notebook_segment_vectors v "
                "JOIN notebook_segments s "
                "ON v.plugin = s.plugin AND v.seg_id = s.seg_id "
                "AND v.content_hash = s.content_hash "
                "JOIN notebook_documents d ON s.plugin = d.plugin AND s.path = d.path "
                "WHERE v.plugin = ? AND v.model = ? AND s.status = 'active'",
                (self.instance_id, model),
            ).fetchall()
            result: list[tuple[NoteSegment, str, bytes]] = []
            for row in rows:
                blob = row[13]
                if not isinstance(blob, (bytes, bytearray)):
                    continue
                result.append((_row_to_segment(row[:12]), as_text(row[12]), bytes(blob)))
            return tuple(result)

        return await self._run(query)

    async def install_segment_vector(
        self, seg_id: str, content_hash: str, model: str, dim: int, vector_blob: bytes
    ) -> None:
        """仅为仍处于活跃且哈希匹配的事件段安装归一化语义向量。"""

        def commit(c: sqlite3.Connection) -> None:
            with c:
                c.execute(
                    "INSERT OR REPLACE INTO notebook_segment_vectors("
                    "plugin, seg_id, content_hash, model, dim, vector_blob) "
                    "SELECT plugin, seg_id, content_hash, ?, ?, ? FROM notebook_segments "
                    "WHERE plugin = ? AND seg_id = ? AND content_hash = ? AND status = 'active'",
                    (model, dim, vector_blob, self.instance_id, seg_id, content_hash),
                )

        await self._run(commit, write=True)

    async def snapshot_for_path(self, path: str) -> EvidenceSnapshot | None:
        """按路径解析当前文档的权威证据快照。"""

        def query(c: sqlite3.Connection) -> EvidenceSnapshot | None:
            row = c.execute(
                "SELECT payload_json FROM notebook_documents WHERE plugin = ? AND path = ?",
                (self.instance_id, path),
            ).fetchone()
            if row is None:
                return None
            doc = Document.model_validate_json(as_text(row[0]))
            return evidence.get_evidence(c, doc.evidence_id, version=doc.version)

        return await self._run(query)

    async def read_segment_evidence(self, seg_id: str) -> EvidencePage | None:
        """按活跃段字符范围在当前文档快照上签发精确 EvidencePage 与 slice_ref。"""

        def read(c: sqlite3.Connection) -> EvidencePage | None:
            row = c.execute(
                "SELECT s.start_char, s.end_char, s.status, d.payload_json "
                "FROM notebook_segments s "
                "JOIN notebook_documents d ON s.plugin = d.plugin AND s.path = d.path "
                "WHERE s.plugin = ? AND s.seg_id = ?",
                (self.instance_id, seg_id),
            ).fetchone()
            if row is None or as_text(row[2]) != "active":
                return None
            doc = Document.model_validate_json(as_text(row[3]))
            start = max(0, as_int(row[0]))
            end = max(start + 1, as_int(row[1]))
            span = end - start
            cursor = evidence.encode_cursor(doc.evidence_id, doc.version, start, span)
            return evidence.read_evidence(
                c, doc.evidence_id, version=doc.version, cursor=cursor, max_chars=span
            )

        return await self._run(read, write=True)

    async def pending_vector_count(self, model: str) -> int:
        """统计当前活跃段中缺少匹配语义向量的条数。"""

        def query(c: sqlite3.Connection) -> int:
            row = c.execute(
                "SELECT count(*) FROM notebook_segments s "
                "LEFT JOIN notebook_segment_vectors v "
                "ON v.plugin = s.plugin AND v.seg_id = s.seg_id AND v.model = ? "
                "WHERE s.plugin = ? AND s.status = 'active' "
                "AND (v.content_hash IS NULL OR v.content_hash != s.content_hash)",
                (model, self.instance_id),
            ).fetchone()
            return as_int(row[0])

        return await self._run(query)

    async def status(self) -> JsonObject:
        """返回待整理段数、死信数、活跃段数及最早排队与下次重试时间戳。"""

        def query(c: sqlite3.Connection) -> JsonObject:
            row = c.execute(
                "SELECT count(*), min(queued_at), min(next_attempt_at) "
                "FROM notebook_segment_work WHERE plugin = ? AND state = 'pending'",
                (self.instance_id,),
            ).fetchone()
            dead = c.execute(
                "SELECT count(*) FROM notebook_segment_work "
                "WHERE plugin = ? AND state = 'dead_letter'",
                (self.instance_id,),
            ).fetchone()
            active = c.execute(
                "SELECT count(*) FROM notebook_segments WHERE plugin = ? AND status = 'active'",
                (self.instance_id,),
            ).fetchone()
            return {
                "pending": as_int(row[0]),
                "dead_letter": as_int(dead[0]),
                "active_segments": as_int(active[0]),
                "oldest_queued_at": row[1],
                "next_attempt_at": row[2],
            }

        return await self._run(query)
