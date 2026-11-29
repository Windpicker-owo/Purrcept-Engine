"""严格 JSON 值校验、编码与解码工具。"""

import json
import math
from collections.abc import Mapping, Sequence
from typing import TypeGuard

type JsonValue = str | int | float | bool | list[JsonValue] | dict[str, JsonValue] | None


type JsonObject = dict[str, JsonValue]


_MAX_DEPTH = 64


class ActionProtocolError(ValueError):
    """JSON 载荷、协议帧或管道边界错误，通过 code 区分具体失败类别。"""

    def __init__(self, message: str, *, code: str = "invalid_payload") -> None:
        super().__init__(message)
        self.code = code


def _valid_text(value: str) -> None:
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as error:
        raise ActionProtocolError("JSON 字符串包含孤立代理项。") from error


def _is_container(value: object) -> TypeGuard[Mapping[object, object] | Sequence[object]]:
    return isinstance(value, (Mapping, Sequence))


def _to_pod(value: object, active: set[int], depth: int) -> JsonValue:
    """将输入递归规范化为纯 JSON 值，拒绝非有限数值、字节、循环引用与过深嵌套。"""
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, str):
        _valid_text(value)
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ActionProtocolError("JSON 不接受非有限数值。")
        return value
    if isinstance(value, (bytes, bytearray, memoryview)):
        raise ActionProtocolError("二进制内容必须通过媒体引用交付。")
    if not _is_container(value):
        raise ActionProtocolError("值不是受支持的 JSON 数据类型。")
    if depth >= _MAX_DEPTH:
        raise ActionProtocolError("JSON 容器嵌套过深。", code="max_depth")
    identity = id(value)
    if identity in active:
        raise ActionProtocolError("JSON 数据包含循环引用。")

    active.add(identity)
    try:
        if isinstance(value, Mapping):
            mapping: Mapping[object, object] = value
            result: JsonObject = {}
            for key, item in mapping.items():
                if not isinstance(key, str):
                    raise ActionProtocolError("JSON 对象的键必须是字符串。")
                _valid_text(key)
                result[key] = _to_pod(item, active, depth + 1)
            return result
        sequence: Sequence[object] = value
        return [_to_pod(item, active, depth + 1) for item in sequence]
    finally:
        active.remove(identity)


def normalize_object(value: object) -> JsonObject:
    """校验并将映射规范化为独立的纯 JSON 对象快照，无需经过 JSON 文本往返。"""
    pod = _to_pod(value, set(), 0)
    if not isinstance(pod, dict):
        raise ActionProtocolError("帧正文必须是 JSON 对象。")
    return pod


def encode_json(value: object) -> bytes:
    """将受支持的 JSON 值编码为紧凑 UTF-8 字节，拒绝非有限数值、循环与超过 64 层嵌套。"""
    pod = _to_pod(value, set(), 0)
    try:
        return json.dumps(pod, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode(
            "utf-8"
        )
    except (ValueError, RecursionError) as error:
        raise ActionProtocolError("JSON 数据无法编码。") from error


def _object_pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    """拒绝重复键，避免解析结果产生歧义。"""
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ActionProtocolError("JSON 对象包含重复字段。")
        result[key] = value
    return result


def _reject_constant(value: str) -> None:
    raise ActionProtocolError("JSON 不接受 NaN 或 Infinity。")


def decode_object(data: bytes) -> JsonObject:
    """将完整 UTF-8 JSON 字节解码为纯 JSON 对象，拒绝顶层数组、重复键与非法数值。"""
    if not isinstance(data, bytes):
        raise ActionProtocolError("JSON 正文必须是不可变 bytes。")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as error:
        raise ActionProtocolError("JSON 正文不是完整的 UTF-8。") from error
    try:
        decoded: object = json.loads(
            text, object_pairs_hook=_object_pairs, parse_constant=_reject_constant, strict=True
        )
    except ActionProtocolError:
        raise
    except RecursionError as error:
        raise ActionProtocolError("JSON 容器嵌套过深。", code="max_depth") from error
    except ValueError as error:
        raise ActionProtocolError("JSON 正文格式无效。") from error
    return normalize_object(decoded)
