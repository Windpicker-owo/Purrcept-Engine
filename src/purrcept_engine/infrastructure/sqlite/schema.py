"""SQLite v20 权威模式定义、WAL/增量回收 PRAGMA 配置与启动恢复入口。"""

from __future__ import annotations

import sqlite3

from purrcept_engine.errors import StorageError
from purrcept_engine.infrastructure.sqlite import activities as activity_storage
from purrcept_engine.infrastructure.sqlite import audio as audio_storage
from purrcept_engine.infrastructure.sqlite import controls as control_storage
from purrcept_engine.infrastructure.sqlite import evidence as evidence_storage
from purrcept_engine.infrastructure.sqlite import execution as execution_storage
from purrcept_engine.infrastructure.sqlite import feedback as feedback_storage
from purrcept_engine.infrastructure.sqlite import human_feedback as human_feedback_storage
from purrcept_engine.infrastructure.sqlite import inputs as input_storage
from purrcept_engine.infrastructure.sqlite import maintenance as maintenance_storage
from purrcept_engine.infrastructure.sqlite import media as media_storage
from purrcept_engine.infrastructure.sqlite import model_requests as model_storage
from purrcept_engine.infrastructure.sqlite import notebook as notebook_storage
from purrcept_engine.infrastructure.sqlite import phone as phone_storage
from purrcept_engine.infrastructure.sqlite import stickers as sticker_storage
from purrcept_engine.infrastructure.sqlite import subject as subject_storage
from purrcept_engine.infrastructure.sqlite import time as time_storage
from purrcept_engine.infrastructure.sqlite.rows import as_int

FORMAT_VERSION = 20
APPLICATION_ID = 0x50555245

_SCHEMA: tuple[str, ...] = (
    *media_storage.SCHEMA,
    *input_storage.SCHEMA,
    *execution_storage.SCHEMA,
    *model_storage.SCHEMA,
    *activity_storage.SCHEMA,
    *subject_storage.SCHEMA,
    *evidence_storage.SCHEMA,
    *maintenance_storage.SCHEMA,
    *time_storage.SCHEMA,
    *feedback_storage.SCHEMA,
    *human_feedback_storage.SCHEMA,
    *control_storage.SCHEMA,
    *audio_storage.SCHEMA,
    *notebook_storage.SCHEMA,
    *phone_storage.SCHEMA,
    *sticker_storage.SCHEMA,
)


def configure_pragmas(connection: sqlite3.Connection) -> None:
    """在连接打开后立即启用增量回收、WAL、外键约束与防 WAL 膨胀上限。

    Note:
        ``PRAGMA auto_vacuum = INCREMENTAL`` 必须在 ``journal_mode = WAL`` 之前执行，
        否则新建空库在切换 WAL 写入首页面时会锁定为 ``auto_vacuum = 0``。
    """
    connection.execute("PRAGMA auto_vacuum = INCREMENTAL")
    connection.execute("PRAGMA journal_mode = WAL")
    connection.execute("PRAGMA synchronous = NORMAL")
    connection.execute("PRAGMA foreign_keys = ON")
    connection.execute("PRAGMA temp_store = MEMORY")
    connection.execute("PRAGMA busy_timeout = 5000")
    connection.execute("PRAGMA journal_size_limit = 67108864")
    connection.execute("PRAGMA wal_autocheckpoint = 1000")


def initialize(connection: sqlite3.Connection) -> None:
    """初始化空库为 v20 格式或校验已有 v20 库并执行启动中断恢复。"""
    version = as_int(connection.execute("PRAGMA user_version").fetchone()[0])
    identity = as_int(connection.execute("PRAGMA application_id").fetchone()[0])
    tables: list[tuple[object, ...]] = connection.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
    ).fetchall()
    is_fresh = version == 0 and identity == 0 and not tables
    if not is_fresh and (version != FORMAT_VERSION or identity != APPLICATION_ID):
        raise StorageError(
            f"数据库不是支持的 Engine v{FORMAT_VERSION} 格式"
            f"（user_version={version}, application_id={identity:#x}）。",
            code="unsupported_format",
        )

    configure_pragmas(connection)

    with connection:
        connection.execute("BEGIN IMMEDIATE")
        if is_fresh:
            for statement in _SCHEMA:
                connection.execute(statement)
            connection.execute(f"PRAGMA application_id = {APPLICATION_ID}")
            connection.execute(f"PRAGMA user_version = {FORMAT_VERSION}")

        # 装配期验证核心表列齐全，防止后续运行中才暴露缺表或结构损坏。
        connection.execute(
            "SELECT media_id, media_type, byte_length, rel_path, content, "
            "created_at, last_accessed_at, pinned FROM media LIMIT 0"
        )
        input_storage.initialize(connection)
        execution_storage.initialize(connection)
        model_storage.initialize(connection)
        subject_storage.initialize(connection)
        evidence_storage.initialize(connection)
        maintenance_storage.initialize(connection)
        time_storage.initialize(connection)
        feedback_storage.initialize(connection)
        human_feedback_storage.initialize(connection)
        control_storage.initialize(connection)
        audio_storage.initialize(connection)
        notebook_storage.initialize(connection)
        activity_storage.activity_records(connection)
