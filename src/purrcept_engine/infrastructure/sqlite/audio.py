"""语音合成与播放阶段事实持久化及 AudioLedger 异步门面。"""

from __future__ import annotations

import logging
import math
import sqlite3

from purrcept_engine.domain.audio import AudioFact
from purrcept_engine.errors import StorageError
from purrcept_engine.infrastructure.sqlite.rows import SqliteSubmit
from purrcept_engine.values import decode_object

_logger = logging.getLogger(__name__)

SCHEMA = (
    "CREATE TABLE audio_facts ("
    "sequence INTEGER PRIMARY KEY AUTOINCREMENT, "
    "plugin_id TEXT NOT NULL, "
    "identity TEXT NOT NULL, "
    "fact TEXT NOT NULL, "
    "occurred_at REAL NOT NULL, "
    "payload_json TEXT NOT NULL, "
    "UNIQUE(plugin_id, identity, fact))",
    "CREATE INDEX audio_facts_occurred ON audio_facts(occurred_at)",
)


def initialize(connection: sqlite3.Connection) -> None:
    """校验音频事实表列存在。"""
    connection.execute(
        "SELECT sequence, plugin_id, identity, fact, occurred_at, payload_json "
        "FROM audio_facts LIMIT 0"
    )


def append(connection: sqlite3.Connection, fact: AudioFact) -> None:
    """追加一条音频阶段事实；同身份同阶段幂等，不同载荷抛出冲突错误。"""
    decode_object(fact.payload_json.encode("utf-8"))
    existing = connection.execute(
        "SELECT payload_json FROM audio_facts WHERE plugin_id = ? AND identity = ? AND fact = ?",
        (fact.plugin_id, fact.identity, fact.fact),
    ).fetchone()
    if existing is not None:
        if existing[0] != fact.payload_json:
            raise StorageError("音频事实身份冲突。", code="audio_fact_conflict")
        return
    with connection:
        connection.execute(
            "INSERT INTO audio_facts(plugin_id, identity, fact, occurred_at, payload_json) "
            "VALUES (?, ?, ?, ?, ?)",
            (fact.plugin_id, fact.identity, fact.fact, fact.occurred_at, fact.payload_json),
        )


def facts(connection: sqlite3.Connection, plugin_id: str, identity: str) -> tuple[AudioFact, ...]:
    """按写入顺序读取指定播放或控制身份的全部音频阶段事实。"""
    rows = connection.execute(
        "SELECT plugin_id, identity, fact, occurred_at, payload_json FROM audio_facts "
        "WHERE plugin_id = ? AND identity = ? ORDER BY sequence",
        (plugin_id, identity),
    ).fetchall()
    result: list[AudioFact] = []
    for row in rows:
        plugin, item, stage, occurred, payload = tuple(row)
        if (
            not isinstance(plugin, str)
            or not isinstance(item, str)
            or not isinstance(stage, str)
            or not isinstance(payload, str)
        ):
            raise StorageError("音频事实字段无效。", code="invalid_record")
        if (
            not isinstance(occurred, (float, int))
            or isinstance(occurred, bool)
            or not math.isfinite(occurred)
        ):
            raise StorageError("音频事实时间无效。", code="invalid_record")
        try:
            result.append(AudioFact(plugin, item, stage, float(occurred), payload))
        except ValueError as error:
            raise StorageError(f"权威音频事实格式无效：{error}", code="invalid_record") from error
    return tuple(result)


class AudioLedger:
    """Store 借出的音频阶段事实门面，实现 ``domain.audio.AudioPort`` 契约。"""

    def __init__(self, submit: SqliteSubmit) -> None:
        self._submit = submit

    async def append(self, fact: AudioFact) -> None:
        """提交一条音频阶段事实并记录结构化日志。"""
        size = len((fact.plugin_id + fact.identity + fact.fact + fact.payload_json).encode("utf-8"))
        await self._submit(
            lambda connection: append(connection, fact),
            logical_bytes=size,
            control=True,
            writing=True,
        )
        identity_key = "call_id" if fact.fact.startswith("control_") else "playback_id"
        _logger.info(
            "音频阶段已入账。",
            extra={"plugin_id": fact.plugin_id, identity_key: fact.identity, "outcome": fact.fact},
        )

    async def facts(self, plugin_id: str, identity: str) -> tuple[AudioFact, ...]:
        """读取指定播放或控制身份的全部阶段事实。"""
        return await self._submit(
            lambda connection: facts(connection, plugin_id, identity),
            logical_bytes=len((plugin_id + identity).encode("utf-8")),
        )
