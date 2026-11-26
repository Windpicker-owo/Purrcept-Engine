"""内容寻址外部磁盘媒体存储（含内存库回退）、SHA-256 校验与检查点/请求媒体去重。"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import math
import os
import sqlite3
import time
from collections.abc import Mapping
from pathlib import Path
from typing import cast
from uuid import uuid4

from purrcept_core.models import ConversationCheckpoint

from purrcept_engine.domain.context.checkpoints import CheckpointError, decode_checkpoint
from purrcept_engine.errors import StorageError
from purrcept_engine.infrastructure.sqlite.rows import as_int, as_opt_text, as_text
from purrcept_engine.serialization import encode

_logger = logging.getLogger(__name__)

SCHEMA = (
    "CREATE TABLE media ("
    "media_id TEXT PRIMARY KEY, "
    "media_type TEXT NOT NULL DEFAULT 'application/octet-stream', "
    "byte_length INTEGER NOT NULL CHECK(byte_length >= 0), "
    "rel_path TEXT, "
    "content BLOB, "
    "created_at REAL NOT NULL, "
    "last_accessed_at REAL NOT NULL, "
    "pinned INTEGER NOT NULL DEFAULT 0 CHECK(pinned IN (0, 1)))",
    "CREATE INDEX media_gc ON media(pinned, last_accessed_at, created_at)",
)

_MEDIA_EXTENSIONS: dict[str, str] = {
    "image/png": "png",
    "image/jpeg": "jpg",
    "image/jpg": "jpg",
    "image/gif": "gif",
    "image/webp": "webp",
    "image/bmp": "bmp",
    "audio/wav": "wav",
    "audio/x-wav": "wav",
    "audio/mpeg": "mp3",
    "audio/mp3": "mp3",
    "audio/ogg": "ogg",
    "audio/flac": "flac",
    "audio/mp4": "m4a",
    "audio/aac": "aac",
    "video/mp4": "mp4",
    "video/webm": "webm",
    "application/pdf": "pdf",
    "text/plain": "txt",
}


def extension_for_media_type(media_type: str) -> str:
    """根据 MIME 类型返回外部存储文件扩展名。"""
    normalized = media_type.split(";", 1)[0].strip().lower()
    return _MEDIA_EXTENSIONS.get(normalized, "bin")


def media_root(connection: sqlite3.Connection) -> Path | None:
    """返回当前主数据库旁的 ``media/`` 目录；内存库返回 ``None``。"""
    rows: list[tuple[object, ...]] = connection.execute("PRAGMA database_list").fetchall()
    for row in rows:
        if row[1] == "main":
            file_path = row[2]
            if isinstance(file_path, str) and file_path and file_path != ":memory:":
                return Path(file_path).parent / "media"
            return None
    return None


def write_blob_to_disk(root: Path, media_id: str, content: bytes, media_type: str) -> str:
    """原子写入去重媒体文件到 ``<root>/<sha[:2]>/<sha256>.<ext>`` 并返回相对路径。"""
    ext = extension_for_media_type(media_type)
    shard = media_id[:2]
    rel_path = f"{shard}/{media_id}.{ext}"
    target = root / shard / f"{media_id}.{ext}"
    if target.is_file():
        return rel_path
    target.parent.mkdir(parents=True, exist_ok=True)
    temp = target.with_name(f".{media_id}.{uuid4().hex[:8]}.tmp")
    try:
        temp.write_bytes(content)
        os.replace(temp, target)
    except BaseException:
        temp.unlink(missing_ok=True)
        raise
    return rel_path


def put_media(
    connection: sqlite3.Connection,
    content: bytes,
    *,
    media_type: str = "application/octet-stream",
    pinned: bool = False,
    now: float | None = None,
    root_override: Path | None = None,
) -> str:
    """以 SHA-256 去重保存媒体：文件库落盘到 ``media/``，内存库回退存 BLOB 列。"""
    if not isinstance(content, (bytes, bytearray)):
        raise TypeError("媒体内容必须是字节串。")
    raw = bytes(content)
    media_id = hashlib.sha256(raw).hexdigest()
    ts = time.time() if now is None else now
    normalized_type = media_type.strip() or "application/octet-stream"
    root = root_override if root_override is not None else media_root(connection)

    existing: tuple[object, ...] | None = connection.execute(
        "SELECT rel_path, content, byte_length, media_type, pinned FROM media WHERE media_id=?",
        (media_id,),
    ).fetchone()

    if root is not None:
        rel_path: str | None = None
        if existing is not None and isinstance(existing[0], str) and existing[0]:
            candidate = root / existing[0]
            if candidate.is_file():
                rel_path = existing[0]
        if rel_path is None:
            rel_path = write_blob_to_disk(root, media_id, raw, normalized_type)
        connection.execute(
            "INSERT INTO media(media_id, media_type, byte_length, rel_path, content, "
            "created_at, last_accessed_at, pinned) VALUES (?, ?, ?, ?, NULL, ?, ?, ?) "
            "ON CONFLICT(media_id) DO UPDATE SET "
            "media_type = CASE "
            "  WHEN media.media_type = 'application/octet-stream' "
            "       AND excluded.media_type != 'application/octet-stream' "
            "  THEN excluded.media_type ELSE media.media_type END, "
            "byte_length = excluded.byte_length, "
            "rel_path = excluded.rel_path, "
            "content = NULL, "
            "last_accessed_at = MAX(media.last_accessed_at, excluded.last_accessed_at), "
            "pinned = MAX(media.pinned, excluded.pinned)",
            (media_id, normalized_type, len(raw), rel_path, ts, ts, int(pinned)),
        )
        return media_id

    if existing is not None and existing[1] is not None and bytes(cast(bytes, existing[1])) != raw:
        raise StorageError("已保存媒体与内容摘要不符。", code="invalid_record")
    connection.execute(
        "INSERT INTO media(media_id, media_type, byte_length, rel_path, content, "
        "created_at, last_accessed_at, pinned) VALUES (?, ?, ?, NULL, ?, ?, ?, ?) "
        "ON CONFLICT(media_id) DO UPDATE SET "
        "media_type = CASE "
        "  WHEN media.media_type = 'application/octet-stream' "
        "       AND excluded.media_type != 'application/octet-stream' "
        "  THEN excluded.media_type ELSE media.media_type END, "
        "last_accessed_at = MAX(media.last_accessed_at, excluded.last_accessed_at), "
        "pinned = MAX(media.pinned, excluded.pinned)",
        (media_id, normalized_type, len(raw), raw, ts, ts, int(pinned)),
    )
    return media_id


def read_media(
    connection: sqlite3.Connection,
    media_id: str,
    *,
    root_override: Path | None = None,
) -> bytes | None:
    """按 SHA-256 身份读取媒体字节并校验摘要；已清理的外部文件优雅返回 ``None``。"""
    row: tuple[object, ...] | None = connection.execute(
        "SELECT rel_path, content FROM media WHERE media_id=?", (media_id,)
    ).fetchone()
    if row is None:
        return None
    rel_path = as_opt_text(row[0])
    blob = row[1]
    data: bytes | None = None
    if rel_path is not None:
        root = root_override if root_override is not None else media_root(connection)
        if root is None:
            return None
        target = root / rel_path
        if not target.is_file():
            return None
        try:
            data = target.read_bytes()
        except OSError as error:
            raise StorageError(f"读取外部媒体文件失败（{rel_path}）：{error}") from error
    elif blob is not None:
        if not isinstance(blob, (bytes, bytearray)):
            raise StorageError("正式媒体内容类型损坏。", code="invalid_record")
        data = bytes(blob)
    else:
        return None
    if hashlib.sha256(data).hexdigest() != media_id:
        raise StorageError("正式媒体内容与摘要不符。", code="invalid_record")
    return data


def media_exists(connection: sqlite3.Connection, media_id: str) -> tuple[bool, int]:
    """检查媒体记录及底层数据是否完整可读，返回 ``(exists, byte_length)``。"""
    row: tuple[object, ...] | None = connection.execute(
        "SELECT rel_path, content, byte_length FROM media WHERE media_id=?", (media_id,)
    ).fetchone()
    if row is None:
        return False, 0
    byte_length = as_int(row[2])
    rel_path = as_opt_text(row[0])
    if rel_path is not None:
        root = media_root(connection)
        if root is None or not (root / rel_path).is_file():
            return False, byte_length
        return True, byte_length
    return isinstance(row[1], (bytes, bytearray)), byte_length


def pin_media(connection: sqlite3.Connection, media_id: str) -> None:
    """将指定媒体标记为常驻保护，禁止被自动维护回收。"""
    connection.execute("UPDATE media SET pinned = 1 WHERE media_id = ?", (media_id,))


def collect_gc_candidates(
    connection: sqlite3.Connection,
    *,
    now: float,
    media_retention_days: int,
    audio_retention_days: int,
    media_max_mb: int,
) -> tuple[list[tuple[str, str | None, int]], int]:
    """按 TTL 与容量上限筛选并从数据库删除可回收的未固定媒体，返回待删磁盘路径清单。

    Note:
        调用方应在事务提交后再调用 ``unlink_media_files`` 删除磁盘文件，确保回滚安全。
    """
    protected_sql = (
        "SELECT media_id FROM session_media "
        "UNION SELECT media_id FROM stickers "
        "UNION SELECT media_id FROM phone_profile WHERE media_id IS NOT NULL "
        "UNION SELECT im.media_id FROM input_media im "
        "  JOIN pending_inputs p ON p.input_id = im.input_id "
        "UNION SELECT json_extract(m.value, '$.media_id') FROM feedback_deliveries fd, "
        "  json_each(fd.media_json) m WHERE fd.input_id IS NULL "
        "  AND json_extract(m.value, '$.media_id') IS NOT NULL"
    )
    media_cutoff = now - media_retention_days * 86400.0
    audio_cutoff = now - audio_retention_days * 86400.0

    expired_rows: list[tuple[object, ...]] = connection.execute(
        f"SELECT media_id, rel_path, byte_length FROM media "
        f"WHERE pinned = 0 AND media_id NOT IN ({protected_sql}) "
        f"AND ((media_type LIKE 'audio/%' AND created_at < ?) "
        f"     OR (media_type NOT LIKE 'audio/%' AND created_at < ?))",
        (audio_cutoff, media_cutoff),
    ).fetchall()

    to_delete: list[tuple[str, str | None, int]] = [
        (as_text(r[0]), as_opt_text(r[1]), as_int(r[2])) for r in expired_rows
    ]
    if to_delete:
        connection.executemany(
            "DELETE FROM media WHERE media_id = ?", ((item[0],) for item in to_delete)
        )

    budget_bytes = max(0, media_max_mb) * 1024 * 1024
    total_row: tuple[object, ...] = connection.execute(
        "SELECT coalesce(sum(byte_length), 0) FROM media"
    ).fetchone()
    total_bytes = as_int(total_row[0])

    if total_bytes > budget_bytes:
        overflow = total_bytes - budget_bytes
        lru_rows: list[tuple[object, ...]] = connection.execute(
            f"SELECT media_id, rel_path, byte_length FROM media "
            f"WHERE pinned = 0 AND media_id NOT IN ({protected_sql}) "
            f"ORDER BY last_accessed_at ASC, created_at ASC, media_id ASC"
        ).fetchall()
        evicted: list[tuple[str, str | None, int]] = []
        reclaimed = 0
        for row in lru_rows:
            if reclaimed >= overflow:
                break
            entry = (as_text(row[0]), as_opt_text(row[1]), as_int(row[2]))
            evicted.append(entry)
            reclaimed += entry[2]
        if evicted:
            connection.executemany(
                "DELETE FROM media WHERE media_id = ?", ((item[0],) for item in evicted)
            )
            to_delete.extend(evicted)

    total_removed_bytes = sum(item[2] for item in to_delete)
    return to_delete, total_removed_bytes


def unlink_media_files(root: Path | None, entries: list[tuple[str, str | None, int]]) -> int:
    """在事务提交后清理已删除媒体对应的磁盘文件与残留临时文件，返回实际删除文件数。"""
    if root is None or not root.exists():
        return 0
    removed = 0
    touched_dirs: set[Path] = set()
    for _, rel_path, _ in entries:
        if not rel_path:
            continue
        target = root / rel_path
        try:
            target.unlink()
            removed += 1
            touched_dirs.add(target.parent)
        except FileNotFoundError:
            pass
        except OSError as error:
            _logger.warning("删除过期媒体文件失败（%s）：%s", target, error)
    for directory in touched_dirs:
        if directory != root and directory.is_dir():
            try:
                directory.rmdir()
            except OSError:
                pass
    # 顺带清理 1 小时前崩溃遗留的 .tmp 写入临时文件
    cutoff = time.time() - 3600.0
    for tmp in root.glob("*/*.tmp"):
        try:
            if tmp.stat().st_mtime < cutoff:
                tmp.unlink(missing_ok=True)
        except OSError:
            pass
    return removed


def media_disk_bytes(connection: sqlite3.Connection) -> int:
    """统计外部媒体目录实际占用字节数；内存库返回表内 byte_length 合计。"""
    root = media_root(connection)
    if root is None:
        row: tuple[object, ...] = connection.execute(
            "SELECT coalesce(sum(byte_length), 0) FROM media"
        ).fetchone()
        return as_int(row[0])
    if not root.exists():
        return 0
    total = 0
    for path in root.rglob("*"):
        if path.is_file() and not path.name.endswith(".tmp"):
            try:
                total += path.stat().st_size
            except OSError:
                pass
    return total


# ---------------------------------------------------------------------------
# Core 检查点与编译请求的媒体内联/还原
# ---------------------------------------------------------------------------


class _Fields(dict[str, object]):
    def __missing__(self, key: str) -> object:
        raise StorageError(f"媒体材料缺少字段：{key}", code="invalid_record")


def _reject_constant(value: str) -> object:
    raise ValueError(f"非标准 JSON 常量：{value}")


def _finite_float(value: str) -> float:
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("JSON 数字必须有限。")
    return number


def load_strict_json(encoded: str) -> object:
    """解析持久化 JSON，拒绝 NaN/Infinity 与损坏结构。"""
    try:
        return json.loads(encoded, parse_constant=_reject_constant, parse_float=_finite_float)
    except (ValueError, TypeError, RecursionError) as error:
        raise StorageError(f"持久化 JSON 损坏：{error}", code="invalid_record") from error


def _mapping(value: object) -> Mapping[str, object]:
    if not isinstance(value, Mapping):
        raise StorageError("媒体材料对象结构损坏。", code="invalid_record")
    return _Fields(cast(Mapping[str, object], value))


def _media_slot(
    connection: sqlite3.Connection,
    value: object,
    media: set[str],
    *,
    restore: bool,
    data_uri: bool = False,
    media_type_hint: str = "application/octet-stream",
    allow_missing: bool = False,
) -> object:
    if restore and isinstance(value, Mapping):
        reference = _mapping(cast(object, value))
        media_id = as_text(reference["purrcept_media_id"])
        prefix = as_text(reference["prefix"])
        data = read_media(connection, media_id)
        if data is None:
            if allow_missing:
                return f"{prefix}<media_expired:{media_id[:12]}>"
            raise StorageError("模型引用媒体缺失。", code="invalid_record")
        return prefix + base64.b64encode(data).decode("ascii")
    original = as_text(value)
    if restore:
        return original
    prefix, encoded = "", original
    detected_type = media_type_hint
    if data_uri:
        header, separator, body = original.partition(",")
        if not separator or not header.startswith("data:") or not header.endswith(";base64"):
            return original
        prefix, encoded = header + separator, body
        mime = header[len("data:") : -len(";base64")].strip()
        if mime:
            detected_type = mime
    try:
        content = base64.b64decode(encoded, validate=True)
    except ValueError:
        if data_uri:
            return original
        raise StorageError("媒体内容不是有效 base64。", code="invalid_record") from None
    if base64.b64encode(content).decode("ascii") != encoded:
        if data_uri:
            return original
        raise StorageError("媒体编码不是规范 base64。", code="invalid_record")
    media_id = put_media(connection, content, media_type=detected_type)
    media.add(media_id)
    return {"purrcept_media_id": media_id, "prefix": prefix}


def _wire_media(
    connection: sqlite3.Connection,
    value: object,
    media: set[str],
    *,
    restore: bool,
    allow_missing: bool = False,
) -> object:
    part = _mapping(value)
    result = dict(part)
    if part.get("type") == "image_url":
        image = _mapping(part["image_url"])
        result["image_url"] = {
            **image,
            "url": _media_slot(
                connection,
                image["url"],
                media,
                restore=restore,
                data_uri=True,
                media_type_hint="image/png",
                allow_missing=allow_missing,
            ),
        }
    elif part.get("type") == "input_image":
        result["image_url"] = _media_slot(
            connection,
            part["image_url"],
            media,
            restore=restore,
            data_uri=True,
            media_type_hint="image/png",
            allow_missing=allow_missing,
        )
    elif part.get("type") == "input_audio":
        audio = _mapping(part["input_audio"])
        fmt = audio.get("format")
        hint = f"audio/{fmt}" if isinstance(fmt, str) and fmt else "audio/wav"
        result["input_audio"] = {
            **audio,
            "data": _media_slot(
                connection,
                audio["data"],
                media,
                restore=restore,
                media_type_hint=hint,
                allow_missing=allow_missing,
            ),
        }
    return result


def _core_media(
    connection: sqlite3.Connection,
    value: object,
    media: set[str],
    *,
    restore: bool,
    allow_missing: bool = False,
) -> object:
    if isinstance(value, list):
        return [
            _core_media(connection, item, media, restore=restore, allow_missing=allow_missing)
            for item in cast(list[object], value)
        ]
    item = _mapping(value)
    result = dict(item)
    kind = item.get("type")
    fields: tuple[str, ...] = ()
    if kind == "ConversationCheckpoint":
        fields = ("history", "reminders")
    elif kind == "ConversationState":
        fields = ("messages",)
    elif kind == "ReminderState":
        fields = ("reminders",)
    elif kind == "ModelRequest":
        fields = ("messages", "instructions", "reminders")
    elif kind == "ModelResponse":
        fields = ("message",)
    elif kind in ("Message", "SystemInstruction", "SystemReminder", "ToolResultBlock"):
        fields = ("content",)
    elif kind in ("ImageBlock", "AudioBlock"):
        fields = ("source",)
    elif kind in ("ImageBytes", "AudioBytes"):
        data = _mapping(item["data"])
        if data.get("type") != "bytes":
            raise StorageError("Core 媒体字节表示损坏。", code="invalid_record")
        raw_mime = item.get("media_type")
        hint = (
            raw_mime
            if isinstance(raw_mime, str) and raw_mime
            else ("image/png" if kind == "ImageBytes" else "audio/wav")
        )
        result["data"] = {
            **data,
            "base64": _media_slot(
                connection,
                data["base64"],
                media,
                restore=restore,
                media_type_hint=hint,
                allow_missing=allow_missing,
            ),
        }
    for field in fields:
        result[field] = _core_media(
            connection, item[field], media, restore=restore, allow_missing=allow_missing
        )
    return result


def intern_request_media(
    connection: sqlite3.Connection, encoded: str
) -> tuple[str, tuple[str, ...]]:
    """将编译后的模型请求载荷中的 base64 图片/音频替换为媒体引用。"""
    media: set[str] = set()
    result = _transform_request_media(connection, encoded, media, restore=False)
    return result, tuple(sorted(media))


def restore_request_media(
    connection: sqlite3.Connection, encoded: str, *, allow_missing: bool = False
) -> str:
    """将模型请求载荷中的媒体引用还原为原始 base64 表示。"""
    return _transform_request_media(
        connection, encoded, set(), restore=True, allow_missing=allow_missing
    )


def _transform_request_media(
    connection: sqlite3.Connection,
    encoded: str,
    media: set[str],
    *,
    restore: bool,
    allow_missing: bool = False,
) -> str:
    root = load_strict_json(encoded)
    if not isinstance(root, dict):
        raise StorageError("模型请求材料对象损坏。", code="invalid_record")
    value = _Fields(cast(dict[str, object], root))
    payload = _mapping(value["payload"])
    result = dict(payload)
    for field in ("messages", "input"):
        messages = payload.get(field)
        if not isinstance(messages, list):
            continue
        rewritten: list[object] = []
        for raw in cast(list[object], messages):
            message = _mapping(raw)
            replacement = dict(message)
            content = message.get("content")
            if isinstance(content, list):
                replacement["content"] = [
                    _wire_media(
                        connection, part, media, restore=restore, allow_missing=allow_missing
                    )
                    for part in cast(list[object], content)
                ]
            rewritten.append(replacement)
        result[field] = rewritten
    return encode({**value, "payload": result})


def intern_core_media(connection: sqlite3.Connection, encoded: str) -> tuple[str, tuple[str, ...]]:
    """将 Core 编码材料中的图片/音频字节缩为去重媒体引用，返回新 JSON 与媒体 ID 元组。"""
    value = load_strict_json(encoded)
    media: set[str] = set()
    return encode(_core_media(connection, value, media, restore=False)), tuple(sorted(media))


def restore_core_media(
    connection: sqlite3.Connection, encoded: str, *, allow_missing: bool = False
) -> str:
    """将 Core 编码材料中的媒体引用还原为字节表示。"""
    value = load_strict_json(encoded)
    return encode(_core_media(connection, value, set(), restore=True, allow_missing=allow_missing))


def intern_checkpoint(connection: sqlite3.Connection, encoded: str) -> tuple[str, tuple[str, ...]]:
    """先校验检查点结构，再提取其中的媒体引用用于持久化保存。"""
    decode_checkpoint(encoded)
    return intern_core_media(connection, encoded)


def _unique_checkpoint_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise CheckpointError(f"检查点 JSON 包含重复字段：{key}")
        result[key] = value
    return result


def restore_checkpoint(connection: sqlite3.Connection, encoded: str) -> ConversationCheckpoint:
    """还原检查点中的活动会话媒体并解码为 ``ConversationCheckpoint``。"""
    try:
        json.loads(
            encoded,
            parse_constant=_reject_constant,
            parse_float=_finite_float,
            object_pairs_hook=_unique_checkpoint_fields,
        )
    except CheckpointError:
        raise
    except (ValueError, TypeError, RecursionError) as error:
        raise CheckpointError(f"检查点 JSON 损坏：{error}") from error
    return decode_checkpoint(restore_core_media(connection, encoded))
