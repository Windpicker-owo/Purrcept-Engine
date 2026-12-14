"""安全 Copy-Compact 迁移器：将旧版 v16/v17/v18/v19 数据库无损迁移为 v20 WAL+INCREMENTAL 格式。

严禁使用 ``connection.backup()``。迁移器只读打开源库、校验完整性、在同目录创建
``engine.sqlite3.migrating`` 写入精简后的规范实时数据、将保留的媒体导出到外部
``media/`` 目录并剥离检查点中膨胀的传递摘要数组，最后原子替换并保留 ``.v{old}.bak``。
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import sqlite3
import time
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from purrcept_engine.domain.notebook.search import index_tokens
from purrcept_engine.domain.notebook.segments import parse_segments
from purrcept_engine.errors import StorageError
from purrcept_engine.infrastructure.sqlite import media as media_storage
from purrcept_engine.infrastructure.sqlite.rows import as_int, as_opt_text, as_text

_logger = logging.getLogger(__name__)

_APPLICATION_ID = 0x50555245
_TARGET_VERSION = 20
_LEGACY_VERSIONS = (16, 17, 18, 19)

_LEGACY_ACTIVITY_STATE_MAP: dict[str, str] = {
    "running": "running",
    "paused": "paused",
    "completed": "completed",
    "ended": "ended",
    "failed": "failed",
    "interrupted": "interrupted",
    "starting": "interrupted",
    "resume_requested": "interrupted",
    "adjust_requested": "interrupted",
    "pause_requested": "paused",
    "budget_exhausted": "paused",
    "awaiting_decision": "paused",
    "end_requested": "ended",
}


@dataclass(frozen=True, slots=True)
class MigrationResult:
    """单次旧版数据库 Copy-Compact 迁移的执行结果摘要。"""

    source_version: int
    target_version: int
    bytes_before: int
    bytes_after: int
    backup_path: Path
    exported_media_count: int
    exported_media_bytes: int


def _open_readonly(path: Path) -> sqlite3.Connection:
    """以只读方式打开旧库；若旧库带有未检查点 WAL 导致 URI mode=ro 受阻，则回退 query_only=ON。"""
    conn = None
    try:
        conn = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
        conn.execute("PRAGMA query_only = ON")
        conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchall()
        return conn
    except sqlite3.Error:
        if conn is not None:
            conn.close()
        conn = sqlite3.connect(path)
        conn.execute("PRAGMA query_only = ON")
        return conn


def _table_set(connection: sqlite3.Connection) -> set[str]:
    rows = connection.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
    ).fetchall()
    return {as_text(r[0]) for r in rows}


def _column_set(connection: sqlite3.Connection, table: str) -> set[str]:
    rows = connection.execute(f"PRAGMA table_info({table})").fetchall()
    return {as_text(r[1]) for r in rows}


def _int_or_zero(value: object) -> int:
    if isinstance(value, bool):
        return 0
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    return 0


def _strip_transitive_summary_metadata(checkpoint_json: str) -> tuple[str, set[str]]:
    """剥离旧版摘要消息中 O(N^2) 传递膨胀的 metadata['evidence'] 数组并收集活动媒体 ID。"""
    data: object = json.loads(checkpoint_json)
    media_ids: set[str] = set()

    def _walk(node: object) -> None:
        if isinstance(node, list):
            for item in cast(list[object], node):
                _walk(item)
            return
        if not isinstance(node, dict):
            return
        obj = cast(dict[str, object], node)
        mid = obj.get("purrcept_media_id")
        if isinstance(mid, str) and mid:
            media_ids.add(mid)
        if obj.get("type") == "Message":
            raw_meta = obj.get("metadata")
            if isinstance(raw_meta, dict):
                meta = cast(dict[str, object], raw_meta)
                raw_ev = meta.get("evidence")
                if isinstance(raw_ev, list):
                    ev = cast(list[object], raw_ev)
                    if ev and isinstance(ev[0], str) and ev[0].startswith("summary:"):
                        own = ev[0]
                        parent = meta.get("parent_summary")
                        if not isinstance(parent, str):
                            for candidate in ev[1:]:
                                if isinstance(candidate, str) and candidate.startswith("summary:"):
                                    parent = candidate
                                    break
                        meta["evidence"] = [own]
                        if isinstance(parent, str):
                            meta["parent_summary"] = parent
        for value in obj.values():
            _walk(value)

    _walk(data)
    return json.dumps(data, ensure_ascii=False, separators=(",", ":")), media_ids


def _map_activity_state(value: object) -> str:
    raw = as_text(value)
    return _LEGACY_ACTIVITY_STATE_MAP.get(raw, "interrupted")


def _cleanup_sqlite_files(path: Path) -> None:
    for suffix in ("", "-wal", "-shm"):
        candidate = path.with_name(path.name + suffix)
        candidate.unlink(missing_ok=True)


def migrate_if_needed(
    path: Path,
    *,
    media_retention_days: int = 14,
    audio_retention_days: int = 3,
) -> MigrationResult | None:
    """检测并在必要时将旧版 v16 至 v19 数据库通过 Copy-Compact 升级为 v20。

    若目标不存在、为空库、已是 v20 或非旧版 Purrcept 格式，返回 ``None`` 且绝不修改原文件。
    """
    if not path.is_file() or path.stat().st_size == 0:
        return None

    src = _open_readonly(path)
    try:
        identity = as_int(src.execute("PRAGMA application_id").fetchone()[0])
        version = as_int(src.execute("PRAGMA user_version").fetchone()[0])
        if identity != _APPLICATION_ID or version not in _LEGACY_VERSIONS:
            return None
        quick = src.execute("PRAGMA quick_check").fetchone()
        if quick != ("ok",):
            raise StorageError(
                f"旧版 v{version} 数据库完整性检查失败（{quick}），原文件已保留，未执行迁移。",
                code="invalid_record",
            )
    finally:
        src.close()

    bytes_before = path.stat().st_size
    migrating_path = path.with_name(path.name + ".migrating")
    _cleanup_sqlite_files(migrating_path)
    media_dir = path.parent / "media"

    try:
        exported_count, exported_bytes = _copy_compact(
            path,
            migrating_path,
            media_dir=media_dir,
            media_retention_days=media_retention_days,
            audio_retention_days=audio_retention_days,
        )
    except (ValueError, KeyError, TypeError) as error:
        _cleanup_sqlite_files(migrating_path)
        raise StorageError(
            f"旧版 v{version} 数据库记录损坏（{type(error).__name__}: {error}），原文件已保留。",
            code="invalid_record",
        ) from error
    except BaseException:
        _cleanup_sqlite_files(migrating_path)
        raise

    backup_path = path.with_name(f"{path.name}.v{version}.bak")
    if backup_path.exists():
        backup_path = path.with_name(f"{path.name}.v{version}.{time.time_ns()}.bak")

    try:
        # 目录锁保护下收齐旧 WAL 的已提交数据，使备份可以独立打开，
        # 并确保 SQLite 不会把旧 WAL 附着到迁移后的新库。
        with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True)) as source:
            checkpoint = source.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        if checkpoint[0] != 0 or any(
            path.with_name(path.name + suffix).exists() for suffix in ("-wal", "-shm")
        ):
            raise StorageError("旧库仍有连接占用，关闭后再升级。", code="database_busy")

        # 保留原路径直到新库原子落位。优先硬链接，避免为大库再写一份原始字节。
        try:
            os.link(path, backup_path)
        except OSError:
            try:
                with path.open("rb") as original, backup_path.open("xb") as backup:
                    shutil.copyfileobj(original, backup)
                    backup.flush()
                    os.fsync(backup.fileno())
            except FileExistsError:
                raise
            except OSError:
                backup_path.unlink(missing_ok=True)
                raise
        try:
            os.replace(migrating_path, path)
        except OSError:
            # 落位失败时移除别名，旧库仍位于原路径，可直接重试。
            backup_path.unlink()
            raise
    finally:
        _cleanup_sqlite_files(migrating_path)

    bytes_after = path.stat().st_size
    _logger.info(
        "数据库已从 v%d Copy-Compact 迁移至 v%d：%.2f MiB -> %.2f MiB"
        "（导出外部媒体 %d 项 / %.2f MiB，原库已备份至 %s，确认运行正常后可手动删除备份）。",
        version,
        _TARGET_VERSION,
        bytes_before / (1024 * 1024),
        bytes_after / (1024 * 1024),
        exported_count,
        exported_bytes / (1024 * 1024),
        backup_path.name,
    )
    return MigrationResult(
        source_version=version,
        target_version=_TARGET_VERSION,
        bytes_before=bytes_before,
        bytes_after=bytes_after,
        backup_path=backup_path,
        exported_media_count=exported_count,
        exported_media_bytes=exported_bytes,
    )


def _copy_compact(
    src_path: Path,
    dst_path: Path,
    *,
    media_dir: Path,
    media_retention_days: int,
    audio_retention_days: int,
) -> tuple[int, int]:
    from purrcept_engine.infrastructure.sqlite import schema as schema_storage

    src = _open_readonly(src_path)
    dst = sqlite3.connect(dst_path)
    exported_ids: set[str] = set()
    exported_bytes = 0
    now = time.time()
    src_tables = _table_set(src)
    media_cols: set[str] = _column_set(src, "media") if "media" in src_tables else set()
    media_has_rel_path = "rel_path" in media_cols

    def export_media(
        media_id: str,
        *,
        media_type: str = "application/octet-stream",
        pinned: bool = False,
        created_at: float | None = None,
    ) -> int:
        nonlocal exported_bytes
        if media_id in exported_ids:
            if pinned:
                dst.execute("UPDATE media SET pinned = 1 WHERE media_id = ?", (media_id,))
            row_len = dst.execute(
                "SELECT byte_length FROM media WHERE media_id = ?", (media_id,)
            ).fetchone()
            return as_int(row_len[0]) if row_len is not None else 0
        if media_has_rel_path:
            row = src.execute(
                "SELECT media_id, media_type, byte_length, rel_path, content, "
                "created_at, last_accessed_at, pinned FROM media WHERE media_id = ?",
                (media_id,),
            ).fetchone()
            if row is None:
                return 0
            dst.execute(
                "INSERT OR IGNORE INTO media VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    row[0],
                    row[1],
                    row[2],
                    row[3],
                    row[4],
                    row[5],
                    row[6],
                    1 if pinned or as_int(row[7]) else 0,
                ),
            )
            exported_ids.add(media_id)
            return as_int(row[2])
        row = src.execute("SELECT content FROM media WHERE media_id = ?", (media_id,)).fetchone()
        if row is None or not isinstance(row[0], (bytes, bytearray)):
            return 0
        raw = bytes(row[0])
        media_storage.put_media(
            dst,
            raw,
            media_type=media_type,
            pinned=pinned,
            now=created_at if created_at is not None else now,
            root_override=media_dir,
        )
        exported_ids.add(media_id)
        exported_bytes += len(raw)
        return len(raw)

    try:
        schema_storage.initialize(dst)
        tables = src_tables

        with dst:
            dst.execute("BEGIN IMMEDIATE")

            # 1. 常驻固定媒体：贴纸库与手机头像
            if "stickers" in tables:
                for row in src.execute(
                    "SELECT sticker_id, tag, media_id, media_type, digest, created_at FROM stickers"
                ):
                    export_media(as_text(row[2]), media_type=as_text(row[3]), pinned=True)
                    dst.execute(
                        "INSERT OR IGNORE INTO stickers VALUES (?, ?, ?, ?, ?, ?)", tuple(row)
                    )

            if "phone_profile" in tables:
                for row in src.execute(
                    "SELECT plugin, media_id, media_type, revision FROM phone_profile"
                ):
                    if row[1] is not None:
                        export_media(
                            as_text(row[1]),
                            media_type=as_opt_text(row[2]) or "image/png",
                            pinned=True,
                        )
                    dst.execute(
                        "INSERT OR IGNORE INTO phone_profile VALUES (?, ?, ?, ?)", tuple(row)
                    )

            for phone_table in ("phone_devices", "phone_commands", "phone_events"):
                if phone_table in tables:
                    cols = _column_set(src, phone_table)
                    ordered = sorted(cols)
                    placeholders = ",".join("?" for _ in ordered)
                    col_list = ",".join(ordered)
                    cursor = src.execute(f"SELECT {col_list} FROM {phone_table}")
                    while batch := cursor.fetchmany(256):
                        dst.executemany(
                            f"INSERT OR IGNORE INTO {phone_table}({col_list}) "
                            f"VALUES ({placeholders})",
                            batch,
                        )

            if "phone_media" in tables:
                pm_rows = src.execute(
                    "SELECT plugin, device_id, media_id, media_type FROM phone_media"
                )
                for row in pm_rows:
                    export_media(as_text(row[2]), media_type=as_text(row[3]), pinned=False)
                    dst.execute("INSERT OR IGNORE INTO phone_media VALUES (?, ?, ?, ?)", tuple(row))

            # 2. 前台连续会话（剥离传递摘要膨胀，并导出当前活动 session_media）
            if "subject_sessions" in tables:
                sess_cols = _column_set(src, "subject_sessions")
                home_expr = "home_snapshot_json" if "home_snapshot_json" in sess_cols else "NULL"
                bm_expr = "bookmarks_json" if "bookmarks_json" in sess_cols else "NULL"
                srow = src.execute(
                    f"SELECT scope, version, checkpoint_json, active_turn, {home_expr}, {bm_expr} "
                    "FROM subject_sessions WHERE scope = 'foreground'"
                ).fetchone()
                if srow is not None:
                    checkpoint_raw = as_opt_text(srow[2])
                    session_media_ids: set[str] = set()
                    cleaned_checkpoint = checkpoint_raw
                    if checkpoint_raw is not None:
                        cleaned_checkpoint, session_media_ids = _strip_transitive_summary_metadata(
                            checkpoint_raw
                        )
                    dst.execute(
                        "INSERT INTO subject_sessions("
                        "scope, version, checkpoint_json, active_turn, "
                        "home_snapshot_json, bookmarks_json) "
                        "VALUES ('foreground', ?, ?, ?, ?, ?)",
                        (
                            as_int(srow[1]),
                            cleaned_checkpoint,
                            as_opt_text(srow[3]),
                            as_opt_text(srow[4]),
                            as_opt_text(srow[5]),
                        ),
                    )
                    for mid in sorted(session_media_ids):
                        export_media(mid, pinned=False)
                        dst.execute(
                            "INSERT OR IGNORE INTO session_media(scope, media_id) "
                            "VALUES ('foreground', ?)",
                            (mid,),
                        )

            # 3. 输入记录、待办、同伴准入、调度状态与最低唤起评估
            pending_input_ids: set[str] = set()
            if "pending_inputs" in tables:
                for (iid,) in src.execute("SELECT input_id FROM pending_inputs"):
                    pending_input_ids.add(as_text(iid))

            if "inputs" in tables:
                in_cols = _column_set(src, "inputs")
                reply_expr = (
                    "reply_to_native_event_id" if "reply_to_native_event_id" in in_cols else "NULL"
                )
                cursor = src.execute(
                    "SELECT input_id, adapter_id, account_id, conversation_id, event_kind, "
                    f"native_event_id, sender_id, display_name, {reply_expr}, text, occurred_at, "
                    "received_at, logical_bytes, context_json, dedup_key, fingerprint "
                    "FROM inputs ORDER BY rowid"
                )
                while batch := cursor.fetchmany(256):
                    dst.executemany(
                        "INSERT OR IGNORE INTO inputs VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        batch,
                    )

            if "input_media" in tables:
                im_cols = _column_set(src, "input_media")
                media_cutoff = now - media_retention_days * 86400.0
                audio_cutoff = now - audio_retention_days * 86400.0
                blen_expr = (
                    "r.byte_length"
                    if "byte_length" in im_cols
                    else "coalesce(length(m.content), 0)"
                )
                cursor = src.execute(
                    f"SELECT r.input_id, r.ordinal, r.media_id, r.media_type, r.name, "
                    f"{blen_expr}, coalesce(p.admitted_at, ?) "
                    "FROM input_media r "
                    "LEFT JOIN media m ON m.media_id = r.media_id "
                    "LEFT JOIN input_processing p ON p.input_id = r.input_id",
                    (now,),
                )
                while batch := cursor.fetchmany(256):
                    rows_to_insert: list[tuple[object, ...]] = []
                    for row in batch:
                        iid = as_text(row[0])
                        mid = as_text(row[2])
                        mtype = as_text(row[3])
                        blen = as_int(row[5])
                        admitted_at = float(row[6]) if isinstance(row[6], (int, float)) else now
                        cutoff = (
                            audio_cutoff if mtype.lower().startswith("audio/") else media_cutoff
                        )
                        if iid in pending_input_ids or admitted_at >= cutoff:
                            actual = export_media(mid, media_type=mtype, created_at=admitted_at)
                            if actual:
                                blen = actual
                        rows_to_insert.append((iid, as_int(row[1]), mid, mtype, blen, row[4]))
                    dst.executemany(
                        "INSERT OR IGNORE INTO input_media("
                        "input_id, ordinal, media_id, media_type, byte_length, name) "
                        "VALUES (?, ?, ?, ?, ?, ?)",
                        rows_to_insert,
                    )

            if "pending_inputs" in tables:
                cursor = src.execute(
                    "SELECT sequence, input_id FROM pending_inputs ORDER BY sequence"
                )
                while batch := cursor.fetchmany(256):
                    dst.executemany(
                        "INSERT OR IGNORE INTO pending_inputs(sequence, input_id) VALUES (?, ?)",
                        batch,
                    )

            if "peer_inputs" in tables:
                cursor = src.execute(
                    "SELECT input_id, sender, disposition, epoch, steps, last_interaction "
                    "FROM peer_inputs"
                )
                while batch := cursor.fetchmany(256):
                    dst.executemany(
                        "INSERT OR IGNORE INTO peer_inputs VALUES (?, ?, ?, ?, ?, ?)", batch
                    )

            if "input_processing" in tables:
                cursor = src.execute(
                    "SELECT input_id, version, stage, reason, attention_request_id, admitted_at "
                    "FROM input_processing"
                )
                while batch := cursor.fetchmany(256):
                    dst.executemany(
                        "INSERT OR IGNORE INTO input_processing VALUES (?, ?, ?, ?, ?, ?)", batch
                    )

            if "minimum_wake_assessments" in tables:
                mwa_cols = _column_set(src, "minimum_wake_assessments")
                created_expr = "created_at" if "created_at" in mwa_cols else "?"
                params: tuple[object, ...] = () if "created_at" in mwa_cols else (now,)
                cursor = src.execute(
                    "SELECT batch_id, expected_json, owner_id, observed_generation, state, "
                    f"level, reason, request_id, {created_expr} FROM minimum_wake_assessments",
                    params,
                )
                while batch := cursor.fetchmany(256):
                    dst.executemany(
                        "INSERT OR IGNORE INTO minimum_wake_assessments("
                        "batch_id, expected_json, owner_id, observed_generation, state, "
                        "level, reason, request_id, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                        batch,
                    )

            # 4. 前台轮次与未承接失败
            fg_turns: set[str] = set()
            if "subject_turns" in tables:
                cursor = src.execute(
                    "SELECT turn_id, scope, session_version, generation, state, started_at, "
                    "finished_at, error_json FROM subject_turns WHERE scope = 'foreground'"
                )
                while batch := cursor.fetchmany(256):
                    for r in batch:
                        fg_turns.add(as_text(r[0]))
                    dst.executemany(
                        "INSERT OR IGNORE INTO subject_turns VALUES (?,?,?,?,?,?,?,?)", batch
                    )

            if "turn_inputs" in tables and fg_turns:
                cursor = src.execute("SELECT turn_id, ordinal, input_id FROM turn_inputs")
                while batch := cursor.fetchmany(256):
                    filtered = [r for r in batch if as_text(r[0]) in fg_turns]
                    if filtered:
                        dst.executemany(
                            "INSERT OR IGNORE INTO turn_inputs VALUES (?, ?, ?)", filtered
                        )

            if "failed_turns" in tables and fg_turns:
                cursor = src.execute("SELECT turn_id, presented_in FROM failed_turns")
                while batch := cursor.fetchmany(256):
                    filtered = [
                        (r[0], r[1] if r[1] in fg_turns else None)
                        for r in batch
                        if as_text(r[0]) in fg_turns
                    ]
                    if filtered:
                        dst.executemany(
                            "INSERT OR IGNORE INTO failed_turns VALUES (?, ?)", filtered
                        )

            # 5. 行动与逐次能力调用回执（折叠 call_result_media 到 media_json）
            if "actions" in tables:
                cursor = src.execute(
                    "SELECT action_id, catalog_version, source, state, created_at, finished_at, "
                    "output, result_json, error, input_id FROM actions"
                )
                while batch := cursor.fetchmany(256):
                    dst.executemany(
                        "INSERT OR IGNORE INTO actions VALUES (?,?,?,?,?,?,?,?,?,?)", batch
                    )

            if "calls" in tables:
                cursor = src.execute(
                    "SELECT call_id, action_id, sequence, path, target_id, arguments_json, "
                    "state, prepared_at, started_at, receipt_revision FROM calls"
                )
                while batch := cursor.fetchmany(256):
                    dst.executemany(
                        "INSERT OR IGNORE INTO calls VALUES (?,?,?,?,?,?,?,?,?,?)", batch
                    )

            call_media_map: dict[tuple[str, int], list[dict[str, object]]] = {}
            if "call_result_media" in tables:
                for row in src.execute(
                    "SELECT call_id, revision, media_id, media_type, byte_length, name "
                    "FROM call_result_media ORDER BY call_id, revision, ordinal"
                ):
                    key = (as_text(row[0]), as_int(row[1]))
                    mid = as_text(row[2])
                    mtype = as_text(row[3])
                    blen = as_int(row[4])
                    actual = export_media(mid, media_type=mtype)
                    if actual:
                        blen = actual
                    call_media_map.setdefault(key, []).append(
                        {
                            "media_id": mid,
                            "media_type": mtype,
                            "byte_length": blen,
                            "name": as_opt_text(row[5]),
                        }
                    )

            if "call_results" in tables:
                cr_cols = _column_set(src, "call_results")
                if "media_json" in cr_cols:
                    cursor = src.execute(
                        "SELECT call_id, revision, state, finished_at, result_json, "
                        "error_type, error, media_json FROM call_results"
                    )
                    while batch := cursor.fetchmany(256):
                        for r in batch:
                            raw_media = as_opt_text(r[7])
                            if raw_media:
                                try:
                                    refs = json.loads(raw_media)
                                except ValueError:
                                    refs = []
                                if isinstance(refs, list):
                                    for item in cast(list[object], refs):
                                        if isinstance(item, dict):
                                            entry = cast(dict[str, object], item)
                                            mid_val = entry.get("media_id")
                                            if isinstance(mid_val, str):
                                                mtype_val = entry.get(
                                                    "media_type", "application/octet-stream"
                                                )
                                                export_media(
                                                    mid_val,
                                                    media_type=str(mtype_val),
                                                )
                        dst.executemany(
                            "INSERT OR IGNORE INTO call_results VALUES (?,?,?,?,?,?,?,?)", batch
                        )
                else:
                    cursor = src.execute(
                        "SELECT call_id, revision, state, finished_at, result_json, "
                        "error_type, error FROM call_results"
                    )
                    while batch := cursor.fetchmany(256):
                        converted_cr: list[tuple[object, ...]] = []
                        for r in batch:
                            refs = call_media_map.get((as_text(r[0]), as_int(r[1])), [])
                            media_json = json.dumps(refs, ensure_ascii=False, separators=(",", ":"))
                            converted_cr.append((*r, media_json))
                        dst.executemany(
                            "INSERT OR IGNORE INTO call_results VALUES (?,?,?,?,?,?,?,?)",
                            converted_cr,
                        )

            if "pending_call_receipts" in tables:
                cursor = src.execute(
                    "SELECT sequence, call_id, revision FROM pending_call_receipts "
                    "ORDER BY sequence"
                )
                while batch := cursor.fetchmany(256):
                    dst.executemany(
                        "INSERT OR IGNORE INTO pending_call_receipts VALUES (?, ?, ?)", batch
                    )

            # 6. 模型请求与尝试结构化遥测（不复制 GB 级旧 model_bodies / model_attempt_diagnostics）
            if "model_requests" in tables:
                mr_cols = _column_set(src, "model_requests")
                if "owner_id" in mr_cols:
                    cursor = src.execute(
                        "SELECT request_id, owner_id, turn_id, kind, model, compiler, state, "
                        "evidence_json, materials_digest, materials_bytes, created_at, finished_at "
                        "FROM model_requests"
                    )
                    while batch := cursor.fetchmany(256):
                        dst.executemany(
                            "INSERT OR IGNORE INTO model_requests VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                            batch,
                        )
                else:
                    cursor = src.execute(
                        "SELECT request_id, evidence_json, state, created_at, finished_at "
                        "FROM model_requests"
                    )
                    while batch := cursor.fetchmany(256):
                        converted_reqs: list[tuple[object, ...]] = []
                        for r in batch:
                            ev_text = as_text(r[1])
                            parsed = cast(dict[str, object], json.loads(ev_text))
                            scope = cast(dict[str, object], parsed.get("scope") or {})
                            owner_id = str(scope.get("owner_id") or "foreground")
                            turn_id = str(scope.get("turn_id") or "")
                            kind = str(parsed.get("kind") or "")
                            if kind not in ("generation", "decision"):
                                raise StorageError(
                                    f"旧库模型请求 {r[0]!r} 的 kind 字段无效：{kind!r}。",
                                    code="invalid_record",
                                )
                            model_name = str(parsed.get("model") or "unknown")
                            compiler = str(parsed.get("compiler") or "unknown")
                            converted_reqs.append(
                                (
                                    r[0],
                                    owner_id,
                                    turn_id,
                                    kind,
                                    model_name,
                                    compiler,
                                    r[2],
                                    ev_text,
                                    "",
                                    0,
                                    r[3],
                                    r[4],
                                )
                            )
                        dst.executemany(
                            "INSERT OR IGNORE INTO model_requests VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                            converted_reqs,
                        )

            if "model_attempts" in tables:
                ma_cols = _column_set(src, "model_attempts")
                if "has_usage" in ma_cols:
                    cursor = src.execute(
                        "SELECT attempt_id, request_id, sequence, state, start_json, result_json, "
                        "error_type, error_message, has_usage, input_tokens, output_tokens, "
                        "cached_input_tokens, cache_write_input_tokens, reasoning_tokens, "
                        "created_at, finished_at FROM model_attempts"
                    )
                    while batch := cursor.fetchmany(256):
                        dst.executemany(
                            "INSERT OR IGNORE INTO model_attempts "
                            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                            batch,
                        )
                else:
                    cursor = src.execute(
                        "SELECT attempt_id, request_id, sequence, start_json, result_json, "
                        "created_at, finished_at FROM model_attempts"
                    )
                    while batch := cursor.fetchmany(256):
                        converted_att: list[tuple[object, ...]] = []
                        for r in batch:
                            res_text = as_opt_text(r[4])
                            st: object = None
                            err_type: object = None
                            err_msg: object = None
                            has_u = 0
                            in_t = out_t = cached_t = cw_t = reason_t = 0
                            if res_text is not None:
                                res_obj = cast(dict[str, object], json.loads(res_text))
                                st = res_obj.get("state")
                                raw_fail = res_obj.get("failure")
                                if isinstance(raw_fail, dict):
                                    fail = cast(dict[str, object], raw_fail)
                                    err_type = fail.get("error_type")
                                    err_msg = fail.get("message")
                                usage_raw = res_obj.get("usage_json")
                                if isinstance(usage_raw, str):
                                    try:
                                        uobj = cast(dict[str, object], json.loads(usage_raw))
                                    except ValueError:
                                        uobj = None
                                    if isinstance(uobj, dict):
                                        has_u = 1
                                        in_t = _int_or_zero(uobj.get("input_tokens"))
                                        out_t = _int_or_zero(uobj.get("output_tokens"))
                                        cached_t = _int_or_zero(uobj.get("cached_input_tokens"))
                                        cw_t = _int_or_zero(uobj.get("cache_write_input_tokens"))
                                        reason_t = _int_or_zero(uobj.get("reasoning_tokens"))
                            converted_att.append(
                                (
                                    r[0],
                                    r[1],
                                    r[2],
                                    st,
                                    r[3],
                                    res_text,
                                    err_type,
                                    err_msg,
                                    has_u,
                                    in_t,
                                    out_t,
                                    cached_t,
                                    cw_t,
                                    reason_t,
                                    r[5],
                                    r[6],
                                )
                            )
                        dst.executemany(
                            "INSERT OR IGNORE INTO model_attempts "
                            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                            converted_att,
                        )
            if "model_debug_traces" in tables:
                trace_cols = sorted(
                    _column_set(src, "model_debug_traces") & _column_set(dst, "model_debug_traces")
                )
                if trace_cols:
                    placeholders = ",".join("?" for _ in trace_cols)
                    col_list = ",".join(trace_cols)
                    cursor = src.execute(f"SELECT {col_list} FROM model_debug_traces")
                    while batch := cursor.fetchmany(256):
                        dst.executemany(
                            f"INSERT OR IGNORE INTO model_debug_traces({col_list}) "
                            f"VALUES ({placeholders})",
                            batch,
                        )

            if "capacity_usage" in tables:
                cap_rows = src.execute(
                    "SELECT binding, request_id, anchor_json FROM capacity_usage"
                )
                for row in cap_rows:
                    dst.execute("INSERT OR IGNORE INTO capacity_usage VALUES (?, ?, ?)", tuple(row))

            # 7. 后台活动（映射旧 12 态到 6 态，并补齐 v16/v17 缺失的 options_json）
            if "activities" in tables:
                act_cols = _column_set(src, "activities")
                opt_expr = "options_json" if "options_json" in act_cols else "'{}'"
                for row in src.execute(
                    "SELECT activity_id, definition, goal, state, version, run_generation, "
                    "granted_seconds, used_seconds, checkpoint_at, clock_running, "
                    "timing_incomplete, needs_reconciliation, last_command_id, work_json, "
                    "progress_json, created_at, updated_at, control_version, "
                    f"{opt_expr} FROM activities"
                ):
                    values = list(row)
                    values[3] = _map_activity_state(values[3])
                    dst.execute(
                        "INSERT OR IGNORE INTO activities "
                        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        values,
                    )

            if "activity_commands" in tables:
                cmd_cols = _column_set(src, "activity_commands")
                opt_expr = "options_json" if "options_json" in cmd_cols else "'{}'"
                for row in src.execute(
                    "SELECT command_id, activity_id, command, definition, goal, "
                    "additional_seconds, reason, cause, prior_state, run_generation, version, "
                    "status, admitted_at, accepted_at, confirmed_at, actual_state, applied, "
                    f"error_type, error, {opt_expr} FROM activity_commands"
                ):
                    values = list(row)
                    values[8] = _map_activity_state(values[8])
                    if values[15] is not None:
                        values[15] = _map_activity_state(values[15])
                    dst.execute(
                        "INSERT OR IGNORE INTO activity_commands "
                        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        values,
                    )

            if "activity_feedback" in tables:
                for row in src.execute(
                    "SELECT feedback_id, activity_id, command_id, run_generation, version, "
                    "kind, payload_json, occurred_at, applied FROM activity_feedback"
                ):
                    dst.execute(
                        "INSERT OR IGNORE INTO activity_feedback VALUES (?,?,?,?,?,?,?,?,?)",
                        tuple(row),
                    )

            if "pending_activity_feedback" in tables:
                paf_cols = _column_set(src, "pending_activity_feedback")
                where = "WHERE foreground = 1" if "foreground" in paf_cols else ""
                for row in src.execute(
                    f"SELECT sequence, feedback_id FROM pending_activity_feedback {where} "
                    "ORDER BY sequence"
                ):
                    dst.execute(
                        "INSERT OR IGNORE INTO pending_activity_feedback(sequence, feedback_id) "
                        "VALUES (?, ?)",
                        tuple(row),
                    )

            # 8. 唤醒计划、Notebook 文档证据与有效非输入证据
            active_plan_evidence: set[str] = set()
            if "knowledge_plans" in tables:
                for (raw_payload,) in src.execute("SELECT payload_json FROM knowledge_plans"):
                    pobj = cast(dict[str, object], json.loads(as_text(raw_payload)))
                    pid = str(pobj["id"])
                    state = str(pobj.get("state") or "pending")
                    due = float(cast(float, pobj["due"]))
                    ev_ref = str(pobj["evidence"])
                    if state == "pending":
                        active_plan_evidence.add(ev_ref)
                    dst.execute(
                        "INSERT OR IGNORE INTO knowledge_plans("
                        "id, state, due, evidence, payload_json) VALUES (?, ?, ?, ?, ?)",
                        (pid, state, due, ev_ref, as_text(raw_payload)),
                    )

            notebook_ev_refs: set[tuple[str, int]] = set()
            if "notebook_documents" in tables:
                nd_cols = _column_set(src, "notebook_documents")
                mt_expr = "mtime_ns" if "mtime_ns" in nd_cols else "0"
                bs_expr = "byte_size" if "byte_size" in nd_cols else "0"
                sk_expr = "is_skill" if "is_skill" in nd_cols else "0"
                for row in src.execute(
                    f"SELECT plugin, path, file_version, payload_json, "
                    f"{mt_expr}, {bs_expr}, {sk_expr} FROM notebook_documents"
                ):
                    doc = cast(dict[str, object], json.loads(as_text(row[3])))
                    ev_id = doc.get("evidence_id")
                    ev_ver = doc.get("version")
                    if isinstance(ev_id, str) and isinstance(ev_ver, int):
                        notebook_ev_refs.add((ev_id, ev_ver))
                    is_skill = 1 if doc.get("skill") is True or as_int(row[6]) else 0
                    dst.execute(
                        "INSERT OR IGNORE INTO notebook_documents("
                        "plugin, path, file_version, payload_json, mtime_ns, byte_size, is_skill) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (row[0], row[1], row[2], row[3], row[4], row[5], is_skill),
                    )

            if "evidence_items" in tables:
                cursor = src.execute(
                    "SELECT evidence_id, version, kind, payload_json, byte_length, valid, "
                    "created_at FROM evidence_items"
                )
                while batch := cursor.fetchmany(256):
                    dst.executemany(
                        "INSERT OR IGNORE INTO evidence_items VALUES (?,?,?,?,?,?,?)", batch
                    )
            if "evidence_slices" in tables:
                cursor = src.execute(
                    "SELECT slice_ref, evidence_id, version, start_pos, end_pos, unit, "
                    "media_ids_json, created_at FROM evidence_slices"
                )
                while batch := cursor.fetchmany(256):
                    dst.executemany(
                        "INSERT OR IGNORE INTO evidence_slices VALUES (?,?,?,?,?,?,?,?)", batch
                    )

            if "knowledge_evidence" in tables:
                # 仅迁移 Notebook 活跃快照、人工评价与未完成计划引用，跳过冗余 input/反思快照。
                needed_slice_refs = {
                    ref for ref in active_plan_evidence if ref.startswith("slice:")
                }
                needed_ev_ids = {
                    ref for ref in active_plan_evidence if not ref.startswith("slice:")
                }
                if needed_slice_refs and "knowledge_slices" in tables:
                    for sref in needed_slice_refs:
                        srow = src.execute(
                            "SELECT slice_ref, evidence_id, version, payload_json "
                            "FROM knowledge_slices WHERE slice_ref = ?",
                            (sref,),
                        ).fetchone()
                        if srow is not None:
                            sp = cast(dict[str, object], json.loads(as_text(srow[3])))
                            dst.execute(
                                "INSERT OR IGNORE INTO evidence_slices("
                                "slice_ref, evidence_id, version, start_pos, end_pos, unit, "
                                "media_ids_json, created_at) VALUES (?,?,?,?,?,?,?,?)",
                                (
                                    as_text(srow[0]),
                                    as_text(srow[1]),
                                    as_int(srow[2]),
                                    _int_or_zero(sp.get("start")),
                                    _int_or_zero(sp.get("end")),
                                    str(sp.get("unit", "characters")),
                                    json.dumps(sp.get("media_ids", []), separators=(",", ":")),
                                    now,
                                ),
                            )
                            notebook_ev_refs.add((as_text(srow[1]), as_int(srow[2])))

                cursor = src.execute(
                    "SELECT evidence_id, version, payload_json, valid, created_at "
                    "FROM knowledge_evidence"
                )
                while batch := cursor.fetchmany(256):
                    for r in batch:
                        ev_id = as_text(r[0])
                        ev_ver = as_int(r[1])
                        payload = as_text(r[2])
                        ev_obj = cast(dict[str, object], json.loads(payload))
                        if not isinstance(ev_obj, dict) or "evidence_id" not in ev_obj:
                            raise StorageError(
                                f"旧库证据 {ev_id!r}@{ev_ver} 载荷损坏，已终止迁移并保留原库。",
                                code="invalid_record",
                            )
                        kind = str(ev_obj.get("kind") or "")
                        if not kind:
                            raise StorageError(
                                f"旧库证据 {ev_id!r}@{ev_ver} 缺少 kind 字段，已终止迁移。",
                                code="invalid_record",
                            )
                        # 跳过规范表已完整保存的冗余副本以及已废弃的反思/行为评审记录。
                        if kind in (
                            "input",
                            "foreground_failure",
                            "reflection",
                            "behavior_review",
                            "supervision",
                            "action_result",
                        ):
                            if r[3] == 1 and ev_id not in needed_ev_ids:
                                continue
                        keep = (
                            (ev_id, ev_ver) in notebook_ev_refs
                            or ev_id in needed_ev_ids
                            or kind not in ("input", "foreground_failure")
                            or r[3] == 0
                        )
                        if not keep:
                            continue
                        dst.execute(
                            "INSERT OR IGNORE INTO evidence_items("
                            "evidence_id, version, kind, payload_json, byte_length, valid, "
                            "created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                            (
                                ev_id,
                                ev_ver,
                                kind,
                                payload,
                                len(payload.encode("utf-8")),
                                as_int(r[3]),
                                float(r[4]),
                            ),
                        )

            # 9. Notebook 发布记录、段主表与段级 FTS5 索引重建（旧文件级 work 转为段级待办）
            pending_doc_keys: dict[tuple[str, str], float] = {}
            if "notebook_work" in tables:
                for row in src.execute("SELECT plugin, path, queued_at FROM notebook_work"):
                    pending_doc_keys[(as_text(row[0]), as_text(row[1]))] = float(
                        cast(float, row[2])
                    )
            if "notebook_publications" in tables:
                cols = sorted(_column_set(src, "notebook_publications"))
                placeholders = ",".join("?" for _ in cols)
                col_list = ",".join(cols)
                cursor = src.execute(f"SELECT {col_list} FROM notebook_publications")
                while batch := cursor.fetchmany(256):
                    dst.executemany(
                        f"INSERT OR IGNORE INTO notebook_publications({col_list}) "
                        f"VALUES ({placeholders})",
                        batch,
                    )
            for row in dst.execute(
                "SELECT plugin, path, file_version, payload_json FROM notebook_documents"
            ).fetchall():
                plugin_id = as_text(row[0])
                doc_path = as_text(row[1])
                doc = cast(dict[str, object], json.loads(as_text(row[3])))
                ev_row = dst.execute(
                    "SELECT payload_json FROM evidence_items WHERE evidence_id = ? AND version = ?",
                    (doc.get("evidence_id"), doc.get("version")),
                ).fetchone()
                if ev_row is None:
                    continue
                ev_obj = cast(dict[str, object], json.loads(as_text(ev_row[0])))
                text = str(ev_obj.get("text") or "")
                body_start = 0
                raw_source = ev_obj.get("source_json")
                if isinstance(raw_source, str):
                    try:
                        parsed_src = json.loads(raw_source)
                        if isinstance(parsed_src, dict):
                            src_dict = cast(dict[str, object], parsed_src)
                            bs = src_dict.get("body_start")
                            if isinstance(bs, int) and not isinstance(bs, bool):
                                body_start = max(0, min(bs, len(text)))
                    except ValueError:
                        pass
                updated_at = float(cast(float, doc.get("updated_at") or now))
                segments = parse_segments(
                    doc_path, text, body_start=body_start, occurred_at=updated_at
                )
                queued_at = pending_doc_keys.get((plugin_id, doc_path))
                for seg in segments:
                    dst.execute(
                        "INSERT OR IGNORE INTO notebook_segments("
                        "plugin, seg_id, path, ordinal, seg_rev, start_char, end_char, "
                        "content_hash, heading, text, source_context, occurred_at, status) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'active')",
                        (
                            plugin_id,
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
                    dst.execute(
                        "INSERT INTO notebook_segment_fts VALUES (?, ?, ?, ?, ?)",
                        (
                            plugin_id,
                            seg.seg_id,
                            seg.path,
                            seg.heading,
                            " ".join(index_tokens(seg.heading + "\n" + seg.text)),
                        ),
                    )
                    if queued_at is not None:
                        dst.execute(
                            "INSERT OR IGNORE INTO notebook_segment_work("
                            "plugin, seg_id, path, target_rev, kind, target_memory_path, "
                            "diff_json, queued_at, attempts, next_attempt_at, state, reason) "
                            "VALUES (?, ?, ?, ?, 'ingest', '', NULL, ?, 0, 0, 'pending', NULL)",
                            (plugin_id, seg.seg_id, seg.path, seg.seg_rev, queued_at),
                        )

            if "human_feedback_links" in tables:
                for row in src.execute(
                    "SELECT evidence_id, version, target_kind, target_id, created_at "
                    "FROM human_feedback_links"
                ):
                    dst.execute(
                        "INSERT OR IGNORE INTO human_feedback_links VALUES (?, ?, ?, ?, ?)",
                        tuple(row),
                    )

            # 10. 可靠反馈 outbox（保留 human_feedback/plan/activity/late_call，过滤 supervision）
            delivery_media_map: dict[tuple[str, str], list[dict[str, object]]] = {}
            if "feedback_delivery_media" in tables:
                for row in src.execute(
                    "SELECT kind, identity, media_id, media_type, name "
                    "FROM feedback_delivery_media ORDER BY kind, identity, ordinal"
                ):
                    key = (as_text(row[0]), as_text(row[1]))
                    mid = as_text(row[2])
                    mtype = as_text(row[3])
                    blen = export_media(mid, media_type=mtype)
                    delivery_media_map.setdefault(key, []).append(
                        {
                            "media_id": mid,
                            "media_type": mtype,
                            "byte_length": blen,
                            "name": as_opt_text(row[4]),
                        }
                    )

            if "feedback_deliveries" in tables:
                fd_cols = _column_set(src, "feedback_deliveries")
                if "media_json" in fd_cols:
                    for row in src.execute(
                        "SELECT kind, identity, payload_json, occurred_at, media_json, input_id "
                        "FROM feedback_deliveries"
                    ):
                        kind = as_text(row[0])
                        if kind == "supervision":
                            continue
                        dst.execute(
                            "INSERT OR IGNORE INTO feedback_deliveries("
                            "kind, identity, payload_json, occurred_at, media_json, input_id) "
                            "VALUES (?, ?, ?, ?, ?, ?)",
                            tuple(row),
                        )
                else:
                    for row in src.execute(
                        "SELECT kind, identity, payload_json, occurred_at, input_id "
                        "FROM feedback_deliveries"
                    ):
                        kind = as_text(row[0])
                        if kind == "supervision":
                            continue
                        refs = delivery_media_map.get((kind, as_text(row[1])), [])
                        dst.execute(
                            "INSERT OR IGNORE INTO feedback_deliveries("
                            "kind, identity, payload_json, occurred_at, media_json, input_id) "
                            "VALUES (?, ?, ?, ?, ?, ?)",
                            (
                                kind,
                                row[1],
                                row[2],
                                row[3],
                                json.dumps(refs, ensure_ascii=False, separators=(",", ":")),
                                row[4],
                            ),
                        )

            # 11. 时钟、休息、音频事实、面板控制与已安装的前台摘要元数据
            for simple_table in (
                "clock_alarms",
                "alarm_firings",
                "subject_rest",
                "rest_changes",
                "audio_facts",
                "panel_controls",
            ):
                if simple_table in tables:
                    cols = sorted(_column_set(src, simple_table))
                    placeholders = ",".join("?" for _ in cols)
                    col_list = ",".join(cols)
                    cursor = src.execute(f"SELECT {col_list} FROM {simple_table}")
                    while batch := cursor.fetchmany(256):
                        dst.executemany(
                            f"INSERT OR IGNORE INTO {simple_table}({col_list}) "
                            f"VALUES ({placeholders})",
                            batch,
                        )

            if "summary_attempts" in tables:
                sa_cols = _column_set(src, "summary_attempts")
                parent_expr = "parent_coverage_id" if "parent_coverage_id" in sa_cols else "NULL"
                for row in src.execute(
                    "SELECT owner_id, coverage_id, source_version, "
                    f"{parent_expr}, source_json, proposal_json, "
                    "summary_request_id, attempted_at, installed_at, installed_version "
                    "FROM summary_attempts "
                    "WHERE owner_id = 'foreground' AND installed_version IS NOT NULL"
                ):
                    dst.execute(
                        "INSERT OR IGNORE INTO summary_attempts("
                        "owner_id, coverage_id, source_version, parent_coverage_id, source_json, "
                        "source_checkpoint_json, proposal_json, summary_request_id, attempted_at, "
                        "installed_at, installed_version) "
                        "VALUES (?, ?, ?, ?, ?, NULL, ?, ?, ?, ?, ?)",
                        tuple(row),
                    )

            # v19 起 media 表已外置且已走留存维护，补充搬运未被前置路径引用的媒体索引行。
            if media_has_rel_path:
                cursor = src.execute(
                    "SELECT media_id, media_type, byte_length, rel_path, content, "
                    "created_at, last_accessed_at, pinned FROM media"
                )
                while batch := cursor.fetchmany(256):
                    dst.executemany(
                        "INSERT OR IGNORE INTO media VALUES (?, ?, ?, ?, ?, ?, ?, ?)", batch
                    )

        dst.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        return len(exported_ids), exported_bytes
    finally:
        src.close()
        dst.close()
