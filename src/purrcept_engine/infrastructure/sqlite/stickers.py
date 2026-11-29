"""跨通道共享贴纸库：贴纸图片自动标记为常驻固定（pinned=1），免受自动 GC 清理。"""

from __future__ import annotations

import hashlib
import io
import sqlite3
from datetime import UTC, datetime
from uuid import uuid4

from PIL import Image, UnidentifiedImageError

from purrcept_engine.domain.inputs.models import MediaAsset
from purrcept_engine.domain.stickers import StickerError, StickerRecord
from purrcept_engine.infrastructure.sqlite import media as media_storage
from purrcept_engine.infrastructure.sqlite.rows import SqliteSubmit

SCHEMA = (
    "CREATE TABLE IF NOT EXISTS stickers ("
    "sticker_id TEXT PRIMARY KEY, "
    "tag TEXT NOT NULL UNIQUE, "
    "media_id TEXT NOT NULL UNIQUE, "
    "media_type TEXT NOT NULL, "
    "digest TEXT NOT NULL, "
    "created_at TEXT NOT NULL)",
)
_FORMATS = {"PNG": "image/png", "JPEG": "image/jpeg", "GIF": "image/gif", "WEBP": "image/webp"}


def _record(row: tuple[str, ...]) -> StickerRecord:
    return StickerRecord(*row)


def _save(connection: sqlite3.Connection, data: bytes, tag: str) -> StickerRecord:
    tag = tag.strip()
    if not tag or len(tag) > 64:
        raise StickerError("贴纸标签必须为 1—64 个字符且不能全为空白。")
    if not data or len(data) > 8 * 1024 * 1024:
        raise StickerError("贴纸图片必须非空且不超过 8 MiB。")
    try:
        with Image.open(io.BytesIO(data)) as image:
            media_type = _FORMATS.get(image.format or "")
            if media_type is None or image.width * image.height > 32_000_000:
                raise StickerError("贴纸必须是受支持且尺寸有界的图片。")
            image.verify()
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError) as error:
        raise StickerError("贴纸图片损坏或格式不受支持。") from error

    media_id = hashlib.sha256(data).hexdigest()
    conflict = connection.execute("SELECT media_id FROM stickers WHERE tag = ?", (tag,)).fetchone()
    if conflict is not None and conflict[0] != media_id:
        raise StickerError("贴纸标签已被另一张图片使用。")
    existing = connection.execute(
        "SELECT sticker_id, created_at FROM stickers WHERE media_id = ?", (media_id,)
    ).fetchone()
    identity = existing[0] if existing else "st" + uuid4().hex
    created_at = existing[1] if existing else datetime.now(UTC).isoformat()
    digest = hashlib.md5(data, usedforsecurity=False).hexdigest()
    media_storage.put_media(connection, data, media_type=media_type, pinned=True)
    connection.execute(
        "INSERT INTO stickers VALUES (?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(media_id) DO UPDATE SET tag = excluded.tag",
        (identity, tag, media_id, media_type, digest, created_at),
    )
    return StickerRecord(identity, tag, media_id, media_type, digest, created_at)


class SqliteStickerLibrary:
    """Store 借出的跨通道贴纸库门面，实现 ``domain.stickers.StickerLibrary`` 契约。"""

    def __init__(self, submit: SqliteSubmit) -> None:
        self._submit = submit

    async def save(self, media_id: str, *, tag: str) -> StickerRecord:
        """将已持久化的媒体加入贴纸库并标记为常驻保护。"""

        def write(connection: sqlite3.Connection) -> StickerRecord:
            with connection:
                connection.execute("BEGIN IMMEDIATE")
                data = media_storage.read_media(connection, media_id)
                if data is None:
                    raise StickerError("指定媒体不存在，请先读取或上传实际图片。")
                return _save(connection, data, tag)

        return await self._submit(write, writing=True)

    async def save_image(self, asset: MediaAsset, *, tag: str) -> StickerRecord:
        """将图片直接导入外部媒体库并收藏为常驻贴纸。"""

        def write(connection: sqlite3.Connection) -> StickerRecord:
            with connection:
                connection.execute("BEGIN IMMEDIATE")
                return _save(connection, asset.content, tag)

        return await self._submit(write, writing=True, logical_bytes=len(asset.content))

    async def list(self) -> tuple[StickerRecord, ...]:
        """按收藏顺序读取全部贴纸元数据目录。"""

        def read(connection: sqlite3.Connection) -> tuple[StickerRecord, ...]:
            rows = connection.execute(
                "SELECT sticker_id, tag, media_id, media_type, digest, created_at "
                "FROM stickers ORDER BY rowid"
            )
            return tuple(_record(row) for row in rows)

        return await self._submit(read)

    async def read(
        self, *, sticker_id: str = "", tag: str = "", media_id: str = ""
    ) -> tuple[StickerRecord, MediaAsset]:
        """按贴纸 ID、标签或媒体 ID 读取贴纸记录及其完整图片字节。"""

        def read(connection: sqlite3.Connection) -> tuple[StickerRecord, MediaAsset]:
            if sticker_id:
                key, value = "sticker_id", sticker_id
            elif media_id:
                key, value = "media_id", media_id
            else:
                key, value = "tag", tag
            row = connection.execute(
                "SELECT sticker_id, tag, media_id, media_type, digest, created_at "
                f"FROM stickers WHERE {key} = ?",
                (value,),
            ).fetchone()
            if row is None:
                raise StickerError("未找到指定贴纸。")
            data = media_storage.read_media(connection, str(row[2]))
            if data is None:
                raise StickerError("贴纸图片文件缺失。")
            return _record(tuple(row)), MediaAsset(data, str(row[3]))

        return await self._submit(read)

    async def delete(self, sticker_id: str) -> None:
        """删除贴纸收藏条目（并解除对应媒体的固定保护标记）。"""

        def write(connection: sqlite3.Connection) -> None:
            with connection:
                connection.execute("BEGIN IMMEDIATE")
                row = connection.execute(
                    "SELECT media_id FROM stickers WHERE sticker_id = ?", (sticker_id,)
                ).fetchone()
                if row is None:
                    raise StickerError("未找到指定贴纸。")
                connection.execute("DELETE FROM stickers WHERE sticker_id = ?", (sticker_id,))
                # 若该媒体不再被手机头像固定引用，解除 pinned 标记以便未来维护回收。
                still_avatar = connection.execute(
                    "SELECT 1 FROM phone_profile WHERE media_id = ? LIMIT 1", (row[0],)
                ).fetchone()
                if still_avatar is None:
                    connection.execute("UPDATE media SET pinned = 0 WHERE media_id = ?", (row[0],))

        await self._submit(write, writing=True)
