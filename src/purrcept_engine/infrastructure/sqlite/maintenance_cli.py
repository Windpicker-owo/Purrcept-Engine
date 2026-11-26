"""离线数据库维护命令行入口（db-check / db-stats / db-clean / db-vacuum / db-migrate）。"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from purrcept_engine.errors import StorageError
from purrcept_engine.infrastructure.locking import InstanceLock
from purrcept_engine.infrastructure.sqlite.maintenance import (
    DEFAULT_RETENTION_POLICY,
    StorageRetentionPolicy,
    check_database,
    run_maintenance,
    storage_stats,
    vacuum_database,
)
from purrcept_engine.infrastructure.sqlite.migration import migrate_if_needed
from purrcept_engine.infrastructure.sqlite.schema import (
    APPLICATION_ID,
    FORMAT_VERSION,
    configure_pragmas,
)
from purrcept_engine.values import JsonObject

__all__ = ["check_database", "maintain"]


def maintain(
    data_dir: Path,
    command: str,
    *,
    policy: StorageRetentionPolicy = DEFAULT_RETENTION_POLICY,
) -> JsonObject:
    """在目录锁保护下对 ``<data_dir>/engine.sqlite3`` 执行离线维护操作。"""
    path = data_dir / "engine.sqlite3"
    if not path.is_file():
        raise StorageError("数据目录中没有 Engine 数据库。", code="database_missing")

    lock = InstanceLock(data_dir)
    lock.acquire()
    try:
        if command == "db-migrate":
            migrated = migrate_if_needed(
                path,
                media_retention_days=policy.media_retention_days,
                audio_retention_days=policy.audio_retention_days,
            )
            if migrated is None:
                with sqlite3.connect(path.as_uri() + "?mode=rw", uri=True) as conn:
                    configure_pragmas(conn)
                    version = conn.execute("PRAGMA user_version").fetchone()[0]
                    if (
                        conn.execute("PRAGMA application_id").fetchone() != (APPLICATION_ID,)
                        or version != FORMAT_VERSION
                    ):
                        raise StorageError(
                            "数据库不是支持的 Engine 格式。", code="unsupported_format"
                        )
                    return {
                        "migrated": False,
                        "format_version": FORMAT_VERSION,
                        **storage_stats(conn, path),
                    }
            return {
                "migrated": True,
                "source_version": migrated.source_version,
                "target_version": migrated.target_version,
                "bytes_before": migrated.bytes_before,
                "bytes_after": migrated.bytes_after,
                "backup_path": str(migrated.backup_path),
                "exported_media_count": migrated.exported_media_count,
                "exported_media_bytes": migrated.exported_media_bytes,
            }

        connection = sqlite3.connect(path.as_uri() + "?mode=rw", uri=True)
        try:
            configure_pragmas(connection)
            if connection.execute("PRAGMA application_id").fetchone() != (APPLICATION_ID,):
                raise StorageError("该文件不是 Engine 数据库。", code="unsupported_format")
            checked = check_database(connection)
            if command == "db-check":
                return checked
            if connection.execute("PRAGMA user_version").fetchone() != (FORMAT_VERSION,):
                raise StorageError(
                    f"请先运行 db-migrate 或启动 Engine 升级至格式 v{FORMAT_VERSION}，再执行维护。",
                    code="unsupported_format",
                )
            previous = path.stat().st_size
            extra: JsonObject = {}
            if command == "db-clean":
                report = run_maintenance(connection, policy, vacuum_pages=1024, optimize=True)
                extra["maintenance"] = report.to_dict()
            elif command == "db-vacuum":
                extra["vacuum"] = vacuum_database(connection)
            elif command != "db-stats":
                raise ValueError(f"未知数据库维护命令：{command}")
            return {
                **checked,
                **storage_stats(connection, path),
                **extra,
                "file_bytes_before": previous,
                "file_bytes_after": path.stat().st_size,
            }
        finally:
            connection.close()
    finally:
        lock.release()
