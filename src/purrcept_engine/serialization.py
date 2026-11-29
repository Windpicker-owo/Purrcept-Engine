"""公开领域对象与模型材料的 JSON / YAML / 字段树序列化工具。"""

from __future__ import annotations

import base64
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import fields, is_dataclass
from enum import Enum
from typing import cast

from purrcept_engine.values import JsonObject, JsonValue, encode_json, normalize_object

_PLAIN_KEY = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_YAML_RESERVED = frozenset({"true", "false", "null", "yes", "no", "on", "off", "y", "n"})


def _yaml_scalar(value: JsonValue) -> str:
    """将 JSON 标量格式化为无歧义的 YAML 标量文本（字符串统一加引号）。"""
    text = encode_json(value).decode("utf-8")
    text = text.replace("\x85", "\\u0085").replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")
    if isinstance(value, float) and "e" in text and "." not in text.partition("e")[0]:
        mantissa, exponent = text.split("e", 1)
        return mantissa + ".0e" + exponent
    return text


def _yaml_lines(value: JsonValue, *, depth: int) -> list[str]:
    prefix = "  " * depth
    if isinstance(value, dict) and value:
        lines: list[str] = []
        for key, item in value.items():
            plain = _PLAIN_KEY.fullmatch(key) is not None and key.lower() not in _YAML_RESERVED
            label = key if plain else _yaml_scalar(key)
            if isinstance(item, (dict, list)) and item:
                lines.append(f"{prefix}{label}:")
                lines.extend(_yaml_lines(item, depth=depth + 1))
            else:
                lines.append(f"{prefix}{label}: {_yaml_scalar(item)}")
        return lines
    if isinstance(value, list) and value:
        lines = []
        for item in value:
            children = _yaml_lines(item, depth=depth + 1)
            lines.append(prefix + "- " + children[0][len(prefix) + 2 :])
            lines.extend(children[1:])
        return lines
    return [prefix + _yaml_scalar(value)]


def render_yaml(payload: JsonObject) -> str:
    """将 JSON 对象渲染为两空格缩进的 YAML 子集文本，保持字段顺序与标量类型语义。"""
    snapshot = normalize_object(payload)
    return "\n".join(_yaml_lines(snapshot, depth=0))


def _field_lines(value: JsonValue, *, depth: int) -> list[str]:
    prefix = "  " * depth
    if isinstance(value, dict) and value:
        lines: list[str] = []
        for key, item in value.items():
            children = _field_lines(item, depth=depth + 1)
            if not isinstance(item, (dict, list)) and len(children) == 1:
                lines.append(f"{prefix}- {encode(key)}: {children[0][len(prefix) + 2 :]}")
            else:
                lines.append(f"{prefix}- {encode(key)}:")
                lines.extend(children)
        return lines
    if isinstance(value, list) and value:
        lines = []
        for index, item in enumerate(value, 1):
            lines.append(f"{prefix}- [{index}]")
            lines.extend(_field_lines(item, depth=depth + 1))
        return lines
    if isinstance(value, str) and value:
        return [prefix + "> " + line for line in value.split("\n")]
    return [prefix + encode(value)]


def render_field_tree(payload: object) -> str:
    """将公开对象渲染为保留类型标签与多行空白的可读字段树文本。"""
    snapshot = normalize_object(public_value(payload))
    return "\n".join(_field_lines(snapshot, depth=0))


def encode(value: object) -> str:
    """将公开值（JSON 容器、Enum、bytes 或 dataclass）编码为紧凑 JSON 文本。"""
    return json.dumps(
        public_value(value), ensure_ascii=False, separators=(",", ":"), allow_nan=False
    )


def public_value(value: object) -> object:
    """将公开值递归转换为带 dataclass 类型标签与 base64 字节表示的 JSON 结构。"""
    if isinstance(value, Enum):
        return value.value
    if value is None or isinstance(value, (str, bool, int, float)):
        return value
    if isinstance(value, bytes):
        return {"type": "bytes", "base64": base64.b64encode(value).decode("ascii")}
    if isinstance(value, Mapping):
        mapping = cast(Mapping[object, object], value)
        result: dict[str, object] = {}
        for key, item in mapping.items():
            if not isinstance(key, str):
                raise TypeError("公开 JSON 对象只接受字符串键。")
            result[key] = public_value(item)
        return result
    if isinstance(value, Sequence):
        return [public_value(item) for item in cast(Sequence[object], value)]
    if is_dataclass(value) and not isinstance(value, type):
        result: dict[str, object] = {"type": type(value).__name__}
        for item in fields(value):
            field_value: object = getattr(value, item.name)
            result[item.name] = public_value(field_value)
        return result
    raise TypeError(f"公开模型材料无法编码：{type(value).__name__}")
