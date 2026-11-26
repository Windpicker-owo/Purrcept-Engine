"""本地控制面板请求去重与业务关联持久化（ControlLedger）。"""

from __future__ import annotations

import sqlite3
import time

from purrcept_engine.domain.controls.models import ControlError, ControlRecord
from purrcept_engine.errors import StorageError
from purrcept_engine.infrastructure.sqlite.rows import (
    SqliteSubmit,
    as_float,
    as_opt_float,
    as_opt_text,
    as_text,
)
from purrcept_engine.values import JsonObject, encode_json

SCHEMA = (
    "CREATE TABLE panel_controls ("
    "request_id TEXT PRIMARY KEY, "
    "instance_id TEXT NOT NULL, "
    "payload_json TEXT NOT NULL, "
    "state TEXT NOT NULL, "
    "admitted_at REAL NOT NULL, "
    "action_id TEXT, "
    "command_id TEXT, "
    "finished_at REAL, "
    "error_code TEXT, "
    "error TEXT)",
    "CREATE INDEX panel_controls_admitted ON panel_controls(admitted_at)",
)


def initialize(connection: sqlite3.Connection) -> None:
    """校验控制记录表并将上次重启前未结束的面板控制记为中断。"""
    connection.execute("SELECT * FROM panel_controls LIMIT 0")
    connection.execute(
        "UPDATE panel_controls SET state='interrupted', finished_at=?, "
        "error_code='host_restarted', error='宿主重启；请查询原业务关联。' "
        "WHERE state IN ('admitted','running')",
        (time.time(),),
    )


def get(connection: sqlite3.Connection, request_id: str) -> ControlRecord | None:
    """按请求身份读取面板控制记录。"""
    row: tuple[object, ...] | None = connection.execute(
        "SELECT request_id, instance_id, payload_json, state, admitted_at, action_id, command_id, "
        "finished_at, error_code, error FROM panel_controls WHERE request_id = ?",
        (request_id,),
    ).fetchone()
    if row is None:
        return None
    state = as_text(row[3])
    if state not in ("admitted", "running", "finished", "rejected", "interrupted"):
        raise StorageError("面板控制状态损坏。", code="invalid_record")
    return ControlRecord(
        as_text(row[0]),
        as_text(row[1]),
        as_text(row[2]),
        state,
        as_float(row[4]),
        as_opt_text(row[5]),
        as_opt_text(row[6]),
        as_opt_float(row[7]),
        as_opt_text(row[8]),
        as_opt_text(row[9]),
    )


def _required(connection: sqlite3.Connection, request_id: str) -> ControlRecord:
    result = get(connection, request_id)
    if result is None:
        raise StorageError("已接管面板控制缺失。", code="invalid_record")
    return result


def admit(
    connection: sqlite3.Connection, request_id: str, instance_id: str, payload_json: str
) -> tuple[ControlRecord, bool]:
    """原子接管控制请求并校验 16 条并发上限，重复请求幂等返回。"""
    with connection:
        connection.execute("BEGIN IMMEDIATE")
        previous = get(connection, request_id)
        if previous is not None:
            if (previous.instance_id, previous.payload_json) != (instance_id, payload_json):
                raise ControlError("控制身份对应不同请求。", code="control_conflict")
            return previous, False
        pending: tuple[int, ...] = connection.execute(
            "SELECT count(*) FROM panel_controls WHERE state IN ('admitted','running')"
        ).fetchone()
        if pending[0] >= 16:
            raise ControlError("快捷控制接管已满。", code="control_busy")
        connection.execute(
            "INSERT INTO panel_controls(request_id, instance_id, payload_json, state, admitted_at) "
            "VALUES (?, ?, ?, 'admitted', ?)",
            (request_id, instance_id, payload_json, time.time()),
        )
        return _required(connection, request_id), True


def link(
    connection: sqlite3.Connection,
    request_id: str,
    *,
    action_id: str | None = None,
    command_id: str | None = None,
) -> None:
    """将控制请求关联到已接管的行动或活动命令身份。"""
    with connection:
        connection.execute("BEGIN IMMEDIATE")
        record = _required(connection, request_id)
        if record.action_id not in (None, action_id) or record.command_id not in (None, command_id):
            raise StorageError("控制业务关联重复分配。", code="invalid_record")
        connection.execute(
            "UPDATE panel_controls SET action_id=?, command_id=?, state='running' "
            "WHERE request_id=?",
            (action_id, command_id, request_id),
        )


def finish(
    connection: sqlite3.Connection, request_id: str, *, error_code: str | None, error: str | None
) -> ControlRecord:
    """记录控制请求的最终成功或拒绝结果。"""
    with connection:
        connection.execute("BEGIN IMMEDIATE")
        _required(connection, request_id)
        connection.execute(
            "UPDATE panel_controls SET state=?, finished_at=?, error_code=?, error=? "
            "WHERE request_id=?",
            (
                "finished" if error_code is None else "rejected",
                time.time(),
                error_code,
                error,
                request_id,
            ),
        )
        return _required(connection, request_id)


class ControlLedger:
    """Store 借出的本地控制面板去重账本门面。"""

    def __init__(self, submit: SqliteSubmit) -> None:
        self._submit = submit

    async def get(self, request_id: str) -> ControlRecord | None:
        """按身份读取控制记录。"""
        return await self._submit(lambda connection: get(connection, request_id))

    async def admit(
        self, request_id: str, instance_id: str, payload: JsonObject
    ) -> tuple[ControlRecord, bool]:
        """原子接管或幂等返回已有控制记录。"""
        encoded = encode_json(payload)
        return await self._submit(
            lambda connection: admit(connection, request_id, instance_id, encoded.decode()),
            logical_bytes=len(encoded) + len(request_id.encode()) + len(instance_id.encode()),
            control=True,
            writing=True,
        )

    async def link(
        self, request_id: str, *, action_id: str | None = None, command_id: str | None = None
    ) -> None:
        """保存控制请求关联的行动或活动命令身份。"""
        await self._submit(
            lambda connection: link(
                connection, request_id, action_id=action_id, command_id=command_id
            ),
            logical_bytes=len(encode_json((request_id, action_id, command_id))),
            control=True,
            writing=True,
        )

    async def finish(
        self, request_id: str, *, error_code: str | None = None, error: str | None = None
    ) -> ControlRecord:
        """标记控制请求结束并保存可选错误码与错误消息。"""
        return await self._submit(
            lambda connection: finish(connection, request_id, error_code=error_code, error=error),
            logical_bytes=len(encode_json((request_id, error_code, error))),
            control=True,
            writing=True,
        )
