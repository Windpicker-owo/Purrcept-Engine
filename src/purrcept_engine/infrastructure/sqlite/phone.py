"""手机插件配对设备、事件日志、头像资料与外部媒体附件账本（PhoneLedger）。"""

from __future__ import annotations

import io
import sqlite3
from collections.abc import Callable

from PIL import Image, UnidentifiedImageError

from purrcept_engine.domain.inputs.models import MediaAsset
from purrcept_engine.errors import StorageError
from purrcept_engine.infrastructure.sqlite import media as media_storage
from purrcept_engine.infrastructure.sqlite.rows import SqliteSubmit
from purrcept_engine.values import JsonObject, JsonValue, decode_object, encode_json

SCHEMA = (
    "CREATE TABLE IF NOT EXISTS phone_profile ("
    "plugin TEXT PRIMARY KEY, "
    "media_id TEXT, "
    "media_type TEXT, "
    "revision INTEGER NOT NULL)",
    "CREATE TABLE IF NOT EXISTS phone_commands ("
    "plugin TEXT NOT NULL, "
    "identity TEXT NOT NULL, "
    "intent TEXT NOT NULL, "
    "result TEXT, "
    "PRIMARY KEY(plugin, identity))",
    # 手机历史附件对 media 采用软引用，允许超过保留期的旧附件被自动 GC。
    "CREATE TABLE IF NOT EXISTS phone_media ("
    "plugin TEXT NOT NULL, "
    "device_id TEXT NOT NULL, "
    "media_id TEXT NOT NULL, "
    "media_type TEXT NOT NULL, "
    "PRIMARY KEY(plugin, device_id, media_id))",
    "CREATE TABLE IF NOT EXISTS phone_devices ("
    "plugin TEXT PRIMARY KEY, "
    "device_id TEXT NOT NULL, "
    "name TEXT NOT NULL, "
    "token_hash TEXT NOT NULL, "
    "ack INTEGER NOT NULL DEFAULT 0)",
    "CREATE TABLE IF NOT EXISTS phone_events ("
    "seq INTEGER PRIMARY KEY AUTOINCREMENT, "
    "plugin TEXT NOT NULL, "
    "device_id TEXT NOT NULL, "
    "identity TEXT NOT NULL, "
    "payload TEXT NOT NULL, "
    "UNIQUE(plugin, device_id, identity))",
    "CREATE INDEX IF NOT EXISTS phone_events_device ON phone_events(plugin, device_id, seq)",
)


class PhoneLedger:
    """按插件实例隔离的手机会话、命令、头像与外部媒体持久化门面。"""

    def __init__(self, submit: SqliteSubmit, instance_id: str) -> None:
        self._submit = submit
        self._plugin = instance_id

    async def progress(self, device_id: str) -> JsonObject:
        """读取近期手机输入处理阶段及前台当前思考/行动状态。"""

        def read(c: sqlite3.Connection) -> JsonObject:
            c.execute("BEGIN")
            try:
                rows = c.execute(
                    "SELECT json_extract(payload, '$.message_id'), "
                    "json_extract(payload, '$.input_id') FROM phone_events "
                    "WHERE plugin = ? AND device_id = ? AND identity LIKE 'in:%' "
                    "ORDER BY seq DESC LIMIT 24",
                    (self._plugin, device_id),
                ).fetchall()
                messages: list[JsonValue] = []
                for message_id, input_id in rows:
                    processing = c.execute(
                        "SELECT version, stage, reason, admitted_at FROM input_processing "
                        "WHERE input_id = ?",
                        (input_id,),
                    ).fetchone()
                    if processing is None:
                        continue
                    message: JsonObject = {
                        "message_id": str(message_id),
                        "input_id": str(input_id),
                        "version": int(processing[0]),
                        "stage": str(processing[1]),
                        "reason": str(processing[2]),
                        "admitted_at": float(processing[3]),
                    }
                    associated = c.execute(
                        "SELECT t.turn_id, t.state FROM turn_inputs ti "
                        "JOIN subject_turns t USING(turn_id) "
                        "WHERE ti.input_id = ? AND t.scope = 'foreground' "
                        "ORDER BY t.started_at DESC LIMIT 1",
                        (input_id,),
                    ).fetchone()
                    if associated is not None:
                        message.update(turn_id=str(associated[0]), turn_state=str(associated[1]))
                        if processing[1] == "processed" and associated[1] == "succeeded":
                            replied = c.execute(
                                "SELECT EXISTS(SELECT 1 FROM turn_inputs ti "
                                "JOIN actions a ON a.input_id = ti.input_id "
                                "JOIN calls call ON call.action_id = a.action_id "
                                "JOIN phone_events event "
                                "ON event.identity = 'out:' || call.call_id "
                                "WHERE ti.turn_id = ? AND event.plugin = ? "
                                "AND event.device_id = ?)",
                                (associated[0], self._plugin, device_id),
                            ).fetchone()[0]
                            message["replied"] = bool(replied)
                    last_call = c.execute(
                        "SELECT calls.path, calls.state FROM actions a "
                        "JOIN calls ON calls.action_id = a.action_id "
                        "WHERE a.input_id = ? AND calls.started_at IS NOT NULL "
                        "ORDER BY a.created_at DESC, calls.sequence DESC LIMIT 1",
                        (input_id,),
                    ).fetchone()
                    if last_call is not None:
                        message["last_action"] = {
                            "path": str(last_call[0]),
                            "state": str(last_call[1]),
                        }
                    messages.append(message)

                activity: JsonObject = {"phase": "idle"}
                turn = c.execute(
                    "SELECT t.turn_id, t.started_at FROM subject_sessions s "
                    "JOIN subject_turns t ON t.turn_id = s.active_turn "
                    "WHERE s.scope = 'foreground' AND t.state = 'running'"
                ).fetchone()
                if turn is not None:
                    turn_id = str(turn[0])
                    activity = {
                        "phase": "processing",
                        "turn_id": turn_id,
                        "started_at": float(turn[1]),
                    }
                    action = c.execute(
                        "SELECT a.action_id, a.created_at FROM actions a "
                        "JOIN turn_inputs ti ON ti.input_id = a.input_id "
                        "WHERE ti.turn_id = ? AND a.state = 'running' "
                        "ORDER BY a.created_at DESC LIMIT 1",
                        (turn_id,),
                    ).fetchone()
                    request = c.execute(
                        "SELECT created_at FROM model_requests "
                        "WHERE owner_id = 'foreground' AND turn_id = ? AND state = 'running' "
                        "ORDER BY created_at DESC LIMIT 1",
                        (turn_id,),
                    ).fetchone()
                    if action is not None:
                        activity.update(
                            phase="acting", action_id=str(action[0]), started_at=float(action[1])
                        )
                        call = c.execute(
                            "SELECT path FROM calls WHERE action_id = ? AND state = 'started' "
                            "ORDER BY sequence DESC LIMIT 1",
                            (action[0],),
                        ).fetchone()
                        if call is not None:
                            activity["call_path"] = str(call[0])
                    elif request is not None:
                        activity.update(phase="thinking", started_at=float(request[0]))
                return {"activity": activity, "messages": messages}
            finally:
                c.rollback()

        return await self._submit(read)

    async def _write[T](
        self,
        operation: Callable[[sqlite3.Connection], T],
        *,
        logical_bytes: int = 0,
        control: bool = False,
    ) -> T:
        def commit(connection: sqlite3.Connection) -> T:
            with connection:
                connection.execute("BEGIN IMMEDIATE")
                return operation(connection)

        return await self._submit(
            commit, writing=True, logical_bytes=logical_bytes, control=control
        )

    async def begin_command(self, identity: str, intent: JsonObject) -> bool:
        """登记一次手机命令派发意图，重复相同意图返回 ``False``。"""
        payload = encode_json(intent).decode()

        def write(c: sqlite3.Connection) -> bool:
            old = c.execute(
                "SELECT intent FROM phone_commands WHERE plugin = ? AND identity = ?",
                (self._plugin, identity),
            ).fetchone()
            if old is not None:
                if old[0] != payload:
                    raise StorageError("命令身份冲突。", code="phone_identity_conflict")
                return False
            c.execute(
                "INSERT INTO phone_commands(plugin, identity, intent) VALUES (?, ?, ?)",
                (self._plugin, identity, payload),
            )
            return True

        return await self._write(write, logical_bytes=len(payload.encode()))

    async def complete_command(self, identity: str, result: JsonObject) -> JsonObject:
        """记录手机命令的最终回执并返回原始派发意图。"""
        payload = encode_json(result).decode()

        def write(c: sqlite3.Connection) -> JsonObject:
            old = c.execute(
                "SELECT intent, result FROM phone_commands WHERE plugin = ? AND identity = ?",
                (self._plugin, identity),
            ).fetchone()
            if old is None:
                raise StorageError("手机回执没有原派发身份。", code="phone_command_missing")
            if old[1] is not None and old[1] != payload:
                raise StorageError("手机回执与首次事实冲突。", code="phone_identity_conflict")
            c.execute(
                "UPDATE phone_commands SET result = ? WHERE plugin = ? AND identity = ?",
                (payload, self._plugin, identity),
            )
            return decode_object(str(old[0]).encode())

        return await self._write(write, logical_bytes=len(payload.encode()), control=True)

    async def commands(self, *, identity: str | None = None) -> list[JsonObject]:
        """查询未决或指定身份的手机命令记录。"""

        def read(c: sqlite3.Connection) -> list[JsonObject]:
            if identity is None:
                rows = c.execute(
                    "SELECT identity, intent, result FROM phone_commands "
                    "WHERE plugin = ? AND result IS NULL LIMIT 100",
                    (self._plugin,),
                )
            else:
                rows = c.execute(
                    "SELECT identity, intent, result FROM phone_commands "
                    "WHERE plugin = ? AND identity = ?",
                    (self._plugin, identity),
                )
            return [
                {
                    "command_id": str(row[0]),
                    "intent": decode_object(str(row[1]).encode()),
                    "result": None if row[2] is None else decode_object(str(row[2]).encode()),
                }
                for row in rows
            ]

        return await self._submit(read)

    async def recover_inputs(self, device_id: str) -> int:
        """补齐已入站但尚未写入 ``phone_events`` 的手机聊天消息事件。"""

        def write(c: sqlite3.Connection) -> int:
            rows = c.execute(
                "SELECT i.native_event_id, i.text, i.occurred_at, i.input_id FROM inputs i "
                "WHERE i.adapter_id = ? AND i.account_id = ? "
                "AND i.event_kind = 'phone.chat.message' "
                "AND NOT EXISTS(SELECT 1 FROM phone_events p WHERE p.plugin = i.adapter_id "
                "AND p.device_id = i.account_id AND p.identity = 'in:' || i.native_event_id) "
                "ORDER BY i.rowid LIMIT 100",
                (self._plugin, device_id),
            ).fetchall()
            for identity, text, occurred_at, input_id in rows:
                event: JsonObject = {
                    "type": "chat.message",
                    "message_id": str(identity),
                    "direction": "incoming",
                    "text": str(text),
                    "occurred_at": str(occurred_at),
                    "input_id": str(input_id),
                }
                c.execute(
                    "INSERT INTO phone_events(plugin, device_id, identity, payload) "
                    "VALUES (?, ?, ?, ?)",
                    (self._plugin, device_id, "in:" + str(identity), encode_json(event).decode()),
                )
            return len(rows)

        return await self._write(write)

    async def put_media(self, device_id: str, content: bytes, media_type: str) -> str:
        """将手机附件写入外部去重媒体库并绑定到当前设备。"""

        def write(c: sqlite3.Connection) -> str:
            identity = media_storage.put_media(c, content, media_type=media_type)
            c.execute(
                "INSERT OR IGNORE INTO phone_media(plugin, device_id, media_id, media_type) "
                "VALUES (?, ?, ?, ?)",
                (self._plugin, device_id, identity, media_type),
            )
            return identity

        return await self._write(write, logical_bytes=len(content))

    async def media(self, device_id: str, media_id: str) -> MediaAsset | None:
        """读取属于当前设备或当前头像的媒体字节，已清理的旧附件优雅返回 ``None``。"""

        def read(c: sqlite3.Connection) -> MediaAsset | None:
            row = c.execute(
                "SELECT media_type FROM phone_media "
                "WHERE plugin = ? AND device_id = ? AND media_id = ? "
                "UNION ALL SELECT media_type FROM phone_profile "
                "WHERE plugin = ? AND media_id = ? LIMIT 1",
                (self._plugin, device_id, media_id, self._plugin, media_id),
            ).fetchone()
            if row is None or row[0] is None:
                return None
            data = media_storage.read_media(c, media_id)
            if data is None:
                return None
            return MediaAsset(data, str(row[0]))

        return await self._submit(read)

    async def set_avatar(self, media_id: str | None) -> JsonObject:
        """校验图片格式与尺寸后更新头像，并将头像媒体固定（``pinned=1``）防止被清理。"""

        def write(c: sqlite3.Connection) -> JsonObject:
            media_type = None
            if media_id is not None:
                data = media_storage.read_media(c, media_id)
                formats = {
                    "PNG": "image/png",
                    "JPEG": "image/jpeg",
                    "GIF": "image/gif",
                    "WEBP": "image/webp",
                }
                if data is None or not 0 < len(data) <= 8 * 1024 * 1024:
                    raise StorageError("头像图片缺失或超过 8 MiB。", code="phone_invalid_avatar")
                try:
                    with Image.open(io.BytesIO(data)) as image:
                        media_type = formats.get(image.format or "")
                        if media_type is None or image.width * image.height > 32_000_000:
                            raise StorageError(
                                "头像格式或尺寸不受支持。", code="phone_invalid_avatar"
                            )
                        image.verify()
                except (
                    UnidentifiedImageError,
                    OSError,
                    SyntaxError,
                    Image.DecompressionBombError,
                ) as error:
                    raise StorageError(
                        f"头像图片损坏：{error}", code="phone_invalid_avatar"
                    ) from error
                media_storage.pin_media(c, media_id)
            revision = c.execute(
                "INSERT INTO phone_profile VALUES (?, ?, ?, 1) ON CONFLICT(plugin) DO UPDATE SET "
                "media_id = excluded.media_id, media_type = excluded.media_type, "
                "revision = revision + 1 RETURNING revision",
                (self._plugin, media_id, media_type),
            ).fetchone()[0]
            return {"media_id": media_id, "media_type": media_type, "revision": int(revision)}

        return await self._write(write)

    async def avatar(self) -> JsonObject | None:
        """读取当前手机端公开头像资料。"""

        def read(c: sqlite3.Connection) -> JsonObject | None:
            row = c.execute(
                "SELECT media_id, media_type, revision FROM phone_profile WHERE plugin = ?",
                (self._plugin,),
            ).fetchone()
            return (
                None
                if row is None
                else {"media_id": row[0], "media_type": row[1], "revision": int(row[2])}
            )

        return await self._submit(read)

    async def pair(self, device_id: str, name: str, token_hash: str) -> None:
        """原子绑定唯一配对设备。"""

        def write(c: sqlite3.Connection) -> None:
            old = c.execute(
                "SELECT device_id FROM phone_devices WHERE plugin = ?", (self._plugin,)
            ).fetchone()
            if old is not None and old[0] != device_id:
                raise StorageError("请先撤销已有手机配对。", code="phone_already_paired")
            c.execute(
                "INSERT INTO phone_devices(plugin, device_id, name, token_hash) "
                "VALUES (?, ?, ?, ?) ON CONFLICT(plugin) DO UPDATE SET "
                "name = excluded.name, token_hash = excluded.token_hash",
                (self._plugin, device_id, name, token_hash),
            )

        await self._write(write, logical_bytes=512)

    async def authenticate(self, token_hash: str) -> str | None:
        """按凭据摘要核验配对设备并返回 ``device_id``。"""

        def read(c: sqlite3.Connection) -> str | None:
            row = c.execute(
                "SELECT device_id FROM phone_devices WHERE plugin = ? AND token_hash = ?",
                (self._plugin, token_hash),
            ).fetchone()
            return None if row is None else str(row[0])

        return await self._submit(read)

    async def revoke(self) -> None:
        """撤销当前手机配对凭据（保留历史事件）。"""

        def write(c: sqlite3.Connection) -> None:
            c.execute("DELETE FROM phone_devices WHERE plugin = ?", (self._plugin,))

        await self._write(write)

    async def append(self, device_id: str, identity: str, event: JsonObject) -> JsonObject:
        """幂等追加一条手机事件并返回分配的全局递增 ``seq``。"""
        payload = encode_json(event).decode()

        def write(c: sqlite3.Connection) -> JsonObject:
            row = c.execute(
                "SELECT seq, payload FROM phone_events "
                "WHERE plugin = ? AND device_id = ? AND identity = ?",
                (self._plugin, device_id, identity),
            ).fetchone()
            if row is not None:
                if row[1] != payload:
                    raise StorageError("消息身份与首次内容冲突。", code="phone_identity_conflict")
                return {**event, "seq": int(row[0])}
            cursor = c.execute(
                "INSERT INTO phone_events(plugin, device_id, identity, payload) "
                "VALUES (?, ?, ?, ?)",
                (self._plugin, device_id, identity, payload),
            )
            assert cursor.lastrowid is not None
            return {**event, "seq": cursor.lastrowid}

        return await self._write(write, logical_bytes=len(payload.encode()))

    async def events(self, device_id: str, after: int, limit: int = 100) -> list[JsonObject]:
        """分页读取指定设备在 ``after`` 之后的事件列表。"""
        if after < 0 or not 1 <= limit <= 100:
            raise ValueError("手机事件分页超出范围。")

        def read(c: sqlite3.Connection) -> list[JsonObject]:
            return [
                {**decode_object(str(payload).encode()), "seq": int(seq)}
                for seq, payload in c.execute(
                    "SELECT seq, payload FROM phone_events "
                    "WHERE plugin = ? AND device_id = ? AND seq > ? ORDER BY seq LIMIT ?",
                    (self._plugin, device_id, after, limit),
                )
            ]

        return await self._submit(read)

    async def acknowledge(self, device_id: str, through: int) -> None:
        """推进设备已确认的事件游标。"""

        def write(c: sqlite3.Connection) -> None:
            maximum = c.execute(
                "SELECT COALESCE(MAX(seq), 0) FROM phone_events WHERE plugin = ? AND device_id = ?",
                (self._plugin, device_id),
            ).fetchone()[0]
            if through < 0 or through > maximum:
                raise StorageError("手机确认游标无效。", code="phone_invalid_cursor")
            c.execute(
                "UPDATE phone_devices SET ack = MAX(ack, ?) WHERE plugin = ? AND device_id = ?",
                (through, self._plugin, device_id),
            )

        await self._write(write, control=True)

    async def device(self) -> JsonObject:
        """返回当前配对设备的非敏感状态信息。"""

        def read(c: sqlite3.Connection) -> JsonObject:
            row = c.execute(
                "SELECT device_id, name, ack FROM phone_devices WHERE plugin = ?", (self._plugin,)
            ).fetchone()
            return (
                {}
                if row is None
                else {"device_id": str(row[0]), "name": str(row[1]), "ack": int(row[2])}
            )

        return await self._submit(read)
