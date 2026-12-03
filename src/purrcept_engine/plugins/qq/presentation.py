"""将 QQ 入站事件与消息投影渲染为供主脑阅读的稳定 YAML 刺激文本。"""

from collections.abc import Sequence
from datetime import datetime

from purrcept_engine.plugins.qq.messages import id_text, object_value
from purrcept_engine.serialization import render_yaml
from purrcept_engine.values import JsonObject, JsonValue, encode_json


def _label(value: str) -> str:
    """名称和动作只占一行；原始换行仍保存在平台记录中，不让它伪造新的发言。"""
    return value.replace("\r", "\\r").replace("\n", "\\n")


def _name(identity: str, known: Sequence[JsonValue]) -> str:
    """只从当前账号和会话的已知消息取最后一个实际昵称，不向平台补查。"""
    for value in reversed(known):
        message = object_value(value)
        if id_text(message.get("sender_id")) == identity:
            name = id_text(message.get("sender_name"))
            if name.strip():
                return name
    return ""


def _person(identity: str, name: str, *, account: str) -> str:
    """稳定账号决定是否为主体；同名不获得“你”的身份。"""
    if not identity:
        return "未知对象"
    suffix = "，你" if identity == account else ""
    if name:
        return f"{_label(name)}({identity}{suffix})"
    if suffix:
        return f"{identity}（你）"
    return identity


def _message_details(message: JsonObject) -> list[JsonValue]:
    """补齐正文投影之外的回复、媒体引用和未能展开的材料，不声明读过像素。"""
    lines: list[JsonValue] = []
    images = message.get("images")
    if isinstance(images, list):
        for value in images:
            image = object_value(value)
            # 引用不是原生媒体交付；保留可定位字段和贴纸标签，不注入原始事件信封。
            references = [
                f"{label}={_label(id_text(image[key]))}"
                for key, label in (
                    ("url", "地址"),
                    ("file", "文件"),
                    ("file_id", "文件标识"),
                    ("sticker_id", "贴纸标识"),
                    ("tag", "标签"),
                )
                if key in image and id_text(image[key])
            ]
            location = "；".join(references) if references else "平台未提供可定位地址"
            lines.append(f"[图片/贴纸引用，未读取像素：{location}]")
    raw = message.get("raw_message")
    if isinstance(raw, list):
        for value in raw:
            segment = object_value(value)
            if segment.get("type") not in (
                "text",
                "at",
                "reply",
                "image",
                "mface",
                "forward",
                "node",
            ):
                # JSON/XML 卡片、文件和未知消息段不能只剩一个 [类型] 占位符。
                lines.append("[消息段原文：" + encode_json(value).decode("utf-8") + "]")
    forwarded = message.get("forward")
    if isinstance(forwarded, dict) and forwarded.get("issues"):
        lines.append("[转发材料缺口：" + encode_json(forwarded["issues"]).decode("utf-8") + "]")
    return lines


def _reactions(value: JsonValue) -> str:
    """常见回应呈现表情与数量；不认识的回应保持原值，避免猜测表情含义。"""
    if value is None:
        return "平台未提供具体回应"
    if not isinstance(value, list):
        return encode_json(value).decode("utf-8")
    descriptions: list[str] = []
    for item in value:
        reaction = object_value(item)
        identity = id_text(reaction.get("emoji_id"))
        count = reaction.get("count")
        if identity and type(count) is int and set(reaction) == {"emoji_id", "count"}:
            descriptions.append(f"表情{identity} × {count}")
        else:
            descriptions.append(encode_json(item).decode("utf-8"))
    return "；".join(descriptions) if descriptions else "平台回应列表为空"


def parse_qq_input(
    payload: JsonObject,
    message: JsonObject,
    occurred_at: datetime,
    *,
    known_messages: Sequence[JsonValue] = (),
) -> JsonObject:
    """将单条 QQ 入站事件整理为含 group/private 与 messages 的结构化字典。"""
    if occurred_at.utcoffset() is None:
        raise ValueError("QQ 展示时间必须带时区。")

    # 先从已取得的同会话事实确认展示名称，渲染阶段不引入平台 I/O 或新的身份映射。
    account = id_text(payload.get("self_id"))
    sender = id_text(payload.get("user_id"))
    group = id_text(payload.get("group_id"))
    raw_name = id_text(message.get("sender_name"))
    name = raw_name if raw_name.strip() else _name(sender, known_messages)
    actor = _person(sender, name, account=account)
    if group:
        raw_group_name = id_text(payload.get("group_name"))
        group_name = raw_group_name if raw_group_name.strip() else ""
        if not group_name:
            for value in reversed(known_messages):
                candidate = id_text(object_value(value).get("target_name"))
                if candidate.strip():
                    group_name = candidate
                    break
        label = f"{_label(group_name)}({group})" if group_name else group
        scope: JsonObject = {"group": label}
    else:
        scope = {"private": _person(sender, name, account=account)}

    stamp = occurred_at.astimezone().strftime("%H:%M")
    notice = payload.get("notice_type")
    entry: JsonObject = {}
    message_id = id_text(payload.get("message_id"))
    if payload.get("post_type") != "notice" and message_id:
        entry["message_id"] = message_id
    entry.update({"type": "message", "time": stamp, "sender": actor})
    if notice == "notify" and payload.get("sub_type") == "poke":
        target = id_text(payload.get("target_id"))
        target_name = id_text(payload.get("target_name")) or _name(target, known_messages)
        recipient = _person(target, target_name, account=account)
        entry.update(
            {
                "type": "poke",
                "target": recipient,
                "text": id_text(payload.get("action")) or "戳了戳",
            }
        )
        suffix = id_text(payload.get("suffix"))
        if suffix:
            entry["suffix"] = suffix
    elif notice in {"group_upload", "offline_file"}:
        entry.update({"type": "file", "text": "收到文件", "file": payload.get("file")})
    elif notice == "group_msg_emoji_like":
        entry["type"] = "reaction"
        if message_id:
            entry["target"] = "message:" + message_id
        entry["text"] = _reactions(payload.get("likes"))
    else:
        body = message.get("text")
        if not isinstance(body, str):
            raise ValueError("QQ 消息投影必须保留完整字符串正文。")
        reply = id_text(message.get("reply_message_id"))
        if reply:
            entry.update({"type": "reply", "target": "message:" + reply})
            relation = message.get("reply_to_self")
            if type(relation) is bool:
                entry["reply_to_self"] = relation
        entry["text"] = body
        if message.get("mentioned_self") is True:
            entry["mentioned_self"] = True
        details = _message_details(message)
        if details:
            entry["notes"] = details
    scope["messages"] = [entry]
    return scope


def render_qq_input(
    payload: JsonObject,
    message: JsonObject,
    occurred_at: datetime,
    *,
    known_messages: Sequence[JsonValue] = (),
) -> str:
    """将 QQ 入站事件序列化为供主脑展示的 YAML 文本。"""
    fields = parse_qq_input(payload, message, occurred_at, known_messages=known_messages)
    return render_yaml(fields)
