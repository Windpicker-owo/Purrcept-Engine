"""执行记录中的 UTF-8 字节计数与标准有限 JSON 文本校验。"""

from __future__ import annotations

import json
import math
from collections.abc import Mapping
from typing import cast


def payload_bytes(*values: str | None) -> int:
    """校验多个可选文本字段均为合法 UTF-8，并返回其总字节数。"""
    total = 0
    for value in values:
        if value is None:
            continue
        if not isinstance(value, str):
            raise ValueError("执行记录字段必须是字符串或 None。")
        try:
            total += len(value.encode("utf-8"))
        except UnicodeEncodeError as error:
            raise ValueError("执行记录不能表示为 UTF-8。") from error
    return total


def validate_json(value: str | None, *, arguments: bool = False) -> None:
    """校验 JSON 文本格式合法且不含 NaN/Infinity；arguments=True 时要求顶层为对象。"""
    if value is None:
        if arguments:
            raise ValueError("调用参数 JSON 不能缺失。")
        return
    if not isinstance(value, str):
        raise ValueError("执行记录 JSON 必须是字符串。")
    try:
        parsed: object = json.loads(value, parse_constant=_reject_constant)
        _finite_json(parsed)
    except (ValueError, TypeError, RecursionError) as error:
        raise ValueError("执行记录不是标准有限 JSON。") from error
    if arguments and not isinstance(parsed, Mapping):
        raise ValueError("调用参数 JSON 必须表示对象。")


def _reject_constant(value: str) -> object:
    raise ValueError(f"非标准 JSON 常量：{value}")


def _finite_json(value: object) -> None:
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError("JSON 数字必须有限。")
    if isinstance(value, Mapping):
        for item in cast(Mapping[str, object], value).values():
            _finite_json(item)
    elif isinstance(value, list):
        for item in cast(list[object], value):
            _finite_json(item)
