"""QQ 消息投影、入站过滤、转发 ID 解析、精简元数据提取与会话历史缓存。"""

from __future__ import annotations

import hashlib
import json
import re
from collections import OrderedDict
from dataclasses import dataclass

from purrcept_engine.plugins.qq.settings import QQSettings
from purrcept_engine.values import (
    ActionProtocolError,
    JsonObject,
    JsonValue,
    decode_object,
    encode_json,
)

_MAX_META_FIELD_LEN = 256


def id_text(value: JsonValue) -> str:
    """将平台整数或字符串身份统一转为字符串；拒绝将 bool 视为数字。"""
    if isinstance(value, str):
        return value
    if type(value) is int:
        return str(value)
    return ""


def nonempty_text(value: JsonValue) -> str:
    """返回含非空白字符的文本；纯空白或非字符串统一归为空串。"""
    return value if isinstance(value, str) and value.strip() else ""


def object_value(value: JsonValue) -> JsonObject:
    """若值为 JSON 对象则原样返回，否则返回空字典。"""
    return value if isinstance(value, dict) else {}


def event_digest(payload: JsonObject) -> str:
    """计算原始 OneBot 事件规范 JSON 的 SHA-256 摘要，用于重放冲突检测。"""
    canonical = json.dumps(payload, sort_keys=True, allow_nan=False, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def message_text(value: JsonValue) -> str:
    """将 OneBot 消息段展开为可读文本，保留非文字段的占位标记。"""
    if isinstance(value, str):
        return value
    if not isinstance(value, list):
        return ""
    parts: list[str] = []
    for segment in value:
        node = object_value(segment)
        data = object_value(node.get("data"))
        kind = node.get("type")
        if kind == "text":
            text = data.get("text")
            if isinstance(text, str):
                parts.append(text)
        elif kind == "at":
            parts.append("@" + id_text(data.get("qq")))
        elif kind in ("forward", "node"):
            content = data.get("content", data.get("message"))
            if isinstance(content, (str, list)):
                parts.append("[转发节点]" + message_text(content))
            else:
                parts.append("[" + kind + "]")
        elif isinstance(kind, str):
            parts.append("[" + kind + "]")
        else:
            parts.append("[无法投影的消息段]")
    return "".join(parts)


def image_references(value: JsonValue) -> list[JsonValue]:
    """提取消息段中的图片/商城表情引用元数据（不下载像素）。"""
    result: list[JsonValue] = []
    if isinstance(value, list):
        for segment in value:
            node = object_value(segment)
            if node.get("type") in ("image", "mface"):
                result.append(
                    {
                        **object_value(node.get("data")),
                        "kind": node["type"],
                        "pixels_acquired": False,
                    }
                )
    return result


def filter_reason(payload: JsonObject, settings: QQSettings) -> str | None:
    """按黑/白名单与屏蔽用户过滤入站推送；允许时返回 None。"""
    group = id_text(payload.get("group_id"))
    sender = id_text(payload.get("user_id"))
    if sender in settings.ban_user_id:
        return "ignored_sender"
    if group:
        excluded = group in settings.group_list
        allowed = excluded if settings.group_list_type == "whitelist" else not excluded
        return None if allowed else "group_out_of_scope"
    excluded = sender in settings.private_list
    allowed = excluded if settings.private_list_type == "whitelist" else not excluded
    return None if allowed else "private_out_of_scope"


def project_message(payload: JsonObject, *, chat: str, target_id: str) -> JsonObject:
    """从原始 OneBot 消息事件提取公开字段、@与回复关系及原生段。"""
    sender = object_value(payload.get("sender"))
    raw = payload.get("message", payload.get("raw_message"))
    self_id = id_text(payload.get("self_id"))
    mentioned: bool | None = None if isinstance(raw, str) or not self_id else False
    reply_id = ""
    if isinstance(raw, list):
        for segment in raw:
            node = object_value(segment)
            data = object_value(node.get("data"))
            if node.get("type") == "at" and self_id and id_text(data.get("qq")) == self_id:
                mentioned = True
            if node.get("type") == "reply":
                reply_id = id_text(data.get("id"))
    sender_name = nonempty_text(sender.get("card")) or nonempty_text(sender.get("nickname"))
    return {
        "chat": chat,
        "target_id": target_id,
        "target_name": payload.get("group_name") if chat == "group" else sender.get("nickname"),
        "sender_id": id_text(payload.get("user_id", sender.get("user_id"))),
        "sender_name": sender_name,
        "message_id": id_text(payload.get("message_id")),
        "text": message_text(raw),
        "self_id": self_id,
        "time": payload.get("time"),
        "images": image_references(raw),
        "mentioned_self": mentioned,
        "reply_message_id": reply_id,
        "reply_to_self": None if reply_id or mentioned is None else False,
        "authored_text": "".join(
            str(object_value(object_value(part).get("data")).get("text", ""))
            for part in raw
            if object_value(part).get("type") == "text"
        )
        if isinstance(raw, list)
        else raw
        if isinstance(raw, str)
        else "",
        "raw_message": raw,
    }


def compact_message_metadata(message: JsonObject, payload: JsonObject) -> JsonObject:
    """提取写入 `inputs.context_json` 的精简元数据，剔除原始 OneBot 段、转发大包和 base64。"""
    sender = object_value(payload.get("sender"))
    meta: JsonObject = {
        "chat": message.get("chat"),
        "target_id": message.get("target_id"),
        "target_name": message.get("target_name"),
        "sender_id": message.get("sender_id"),
        "sender_name": message.get("sender_name"),
        "message_id": message.get("message_id"),
        "self_id": message.get("self_id"),
        "time": message.get("time"),
        "mentioned_self": message.get("mentioned_self"),
        "reply_message_id": message.get("reply_message_id"),
        "reply_to_self": message.get("reply_to_self"),
    }
    role = sender.get("role")
    if isinstance(role, str) and role:
        meta["sender_role"] = role

    images = message.get("images")
    if isinstance(images, list) and images:
        compact_images: list[JsonValue] = []
        for raw_img in images:
            if not isinstance(raw_img, dict):
                continue
            item: JsonObject = {}
            for key in ("kind", "file_id", "sticker_id", "tag", "pixels_acquired"):
                value = raw_img.get(key)
                if value is None:
                    continue
                if isinstance(value, (bool, int)):
                    item[key] = value
                elif isinstance(value, str) and not value.startswith("base64://"):
                    item[key] = value[:_MAX_META_FIELD_LEN]
            if item:
                compact_images.append(item)
        if compact_images:
            meta["images"] = compact_images

    forward = message.get("forward")
    if isinstance(forward, dict):
        raw_nodes = forward.get("nodes")
        ids: list[JsonValue] = (
            [
                node["id"]
                for node in raw_nodes
                if isinstance(node, dict) and isinstance(node.get("id"), str)
            ]
            if isinstance(raw_nodes, list)
            else []
        )
        raw_issues = forward.get("issues")
        meta["forward"] = {
            "ids": ids,
            "complete": bool(forward.get("complete", False)),
            "issue_count": len(raw_issues) if isinstance(raw_issues, list) else 0,
        }
    return meta


def forward_ids(value: JsonValue) -> tuple[str, ...]:
    """从消息段（含 forward/JSON/XML 卡片）中提取合并转发的 resid/id 列表。"""
    if not isinstance(value, list):
        return ()
    found: list[str] = []
    for segment in value:
        node = object_value(segment)
        data = object_value(node.get("data"))
        kind = node.get("type")
        if kind == "forward":
            identity = id_text(data.get("id", data.get("resid")))
            if identity:
                found.append(identity)
        elif kind in ("json", "lightapp", "card"):
            raw = data.get("data")
            if not isinstance(raw, str):
                continue
            try:
                card = decode_object(raw.encode())
            except ActionProtocolError:
                continue
            marker = id_text(card.get("app")) + " " + id_text(card.get("view"))
            if not any(
                name in marker.lower()
                for name in ("multimsg", "multi_forward", "forwardmsg", "longmsg")
            ):
                continue
            pending: list[JsonValue] = [card]
            while pending:
                item = pending.pop()
                if isinstance(item, dict):
                    for key, child in item.items():
                        if key in {"resid", "resId", "resid_", "res_id"} and id_text(child):
                            found.append(id_text(child))
                        elif isinstance(child, (dict, list)):
                            pending.append(child)
                elif isinstance(item, list):
                    pending.extend(item)
        elif kind == "xml":
            raw = data.get("data")
            if isinstance(raw, str) and re.search(r'service(?:ID|id)=["\'](?:33|35)["\']', raw):
                match = re.search(r'resid=["\']([^"\']+)["\']', raw)
                if match:
                    found.append(match.group(1))
    return tuple(dict.fromkeys(found))


def directory(data: JsonValue, *, kind: str) -> JsonObject:
    """将好友/群/成员列表接口的原生 data 规范化为结构化条目与异常清单。"""
    if not isinstance(data, list):
        return {kind: None, "issues": [{"position": None, "reason": "平台未提供实际列表"}]}
    rows: list[JsonValue] = []
    issues: list[JsonValue] = []
    identity = "group_id" if kind == "groups" else "user_id"
    fields = (
        ("group_name", "member_count")
        if kind == "groups"
        else ("nickname", "remark")
        if kind == "friends"
        else ("nickname", "card", "role")
    )
    for position, item in enumerate(data):
        if not isinstance(item, dict) or not id_text(item.get(identity)):
            issues.append({"position": position, "reason": "条目缺少实际对象或身份"})
            rows.append({"position": position, "unavailable": True})
            continue
        row: JsonObject = {identity: id_text(item.get(identity))}
        row.update({field: item.get(field) for field in fields})
        rows.append(row)
    return {kind: rows, "issues": issues}


@dataclass(slots=True)
class _Conversation:
    messages: list[JsonObject]
    size: int


class HistoryCache:
    """按账号和会话隔离的 LRU 消息缓存，用于回复关系核对与平台历史读取降级。"""

    def __init__(self, settings: QQSettings) -> None:
        self._settings = settings
        self._conversations: OrderedDict[tuple[str, str, str], _Conversation] = OrderedDict()
        self._bytes = 0

    def remember(self, scope: str, message: JsonObject) -> None:
        """记录单条消息投影，按会话数和总字节数淘汰最旧会话。"""
        chat, target = message.get("chat"), message.get("target_id")
        if not isinstance(chat, str) or not isinstance(target, str):
            raise ValueError("QQ 缓存消息缺少实际会话。")
        key = (scope, chat, target)
        conversation = self._conversations.pop(key, _Conversation([], 0))
        self._bytes -= conversation.size
        message_id = message.get("message_id")
        if message_id:
            conversation.messages = [
                item for item in conversation.messages if item.get("message_id") != message_id
            ]
        conversation.messages.append(message)
        conversation.messages = conversation.messages[-100:]
        conversation.size = len(encode_json(conversation.messages))
        if conversation.size <= self._settings.cache_bytes:
            self._conversations[key] = conversation
            self._bytes += conversation.size
        while self._conversations and (
            len(self._conversations) > self._settings.cache_conversations
            or self._bytes > self._settings.cache_bytes
        ):
            _, removed = self._conversations.popitem(last=False)
            self._bytes -= removed.size

    def read(self, scope: str, chat: str, target_id: str, count: int) -> list[JsonValue]:
        """读取指定会话最近 `count` 条缓存消息。"""
        value = self._conversations.get((scope, chat, target_id))
        return [] if value is None else list(value.messages[-count:])

    def find(self, scope: str, chat: str, target_id: str, message_id: str) -> JsonObject | None:
        """按消息 ID 在同账号同会话缓存中查找原消息（用于判断 reply_to_self）。"""
        value = self._conversations.get((scope, chat, target_id))
        if value is None:
            return None
        return next((item for item in value.messages if item.get("message_id") == message_id), None)
