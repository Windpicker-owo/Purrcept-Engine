"""宿主与隔离 Worker 之间的有界长度前缀 UTF-8 JSON 帧 IPC 通道。"""

import os
import struct
import threading
from collections.abc import Mapping
from typing import TypeGuard

from purrcept_engine.values import (
    ActionProtocolError,
    JsonObject,
    JsonValue,
    decode_object,
    encode_json,
)

_HEADER = struct.Struct("!I")
_MAX_FRAME_LENGTH = (1 << 32) - 1


def _validate_fd(fd: int) -> None:
    if type(fd) is not int or fd < 0:
        raise ActionProtocolError("管道 FD 必须是非负整数。", code="invalid_channel")


def _validate_limit(max_bytes: int) -> None:
    if type(max_bytes) is not int or not 0 < max_bytes <= _MAX_FRAME_LENGTH:
        raise ActionProtocolError("帧上限必须是四字节长度可表示的正整数。", code="invalid_channel")


def _read_exact(fd: int, count: int, *, code: str, clean_eof: bool = False) -> bytes:
    result = bytearray()
    while len(result) < count:
        try:
            chunk = os.read(fd, count - len(result))
        except OSError as error:
            raise ActionProtocolError("管道读取失败。", code="io_error") from error
        if not chunk:
            if clean_eof and not result:
                raise EOFError("行动管道已正常结束。")
            raise ActionProtocolError("行动帧在声明长度前结束。", code=code)
        result.extend(chunk)
    return bytes(result)


def _is_mapping(value: object) -> TypeGuard[Mapping[object, object]]:
    return isinstance(value, Mapping)


def read_frame(fd: int, *, max_bytes: int) -> JsonObject:
    """读取一帧长度前缀 JSON 对象；完整帧之间遇 EOF 抛 EOFError，超限或截断抛协议错误。"""
    _validate_fd(fd)
    _validate_limit(max_bytes)
    header = _read_exact(fd, _HEADER.size, code="truncated_header", clean_eof=True)
    length: int = _HEADER.unpack(header)[0]
    if length > max_bytes:
        raise ActionProtocolError("行动帧超过接收上限。", code="frame_too_large")
    payload = _read_exact(fd, length, code="truncated_payload")
    return decode_object(payload)


def _write_all(fd: int, data: bytes) -> None:
    remaining = memoryview(data)
    while remaining:
        try:
            written = os.write(fd, remaining)
        except OSError as error:
            raise ActionProtocolError("管道写入失败。", code="io_error") from error
        if written <= 0:
            raise ActionProtocolError("管道写入没有推进。", code="io_error")
        remaining = remaining[written:]


def write_frame(fd: int, payload: object, *, max_bytes: int) -> None:
    """将 JSON 对象编码并写入一帧，超过 ``max_bytes`` 在写入前直接拒绝。"""
    _validate_fd(fd)
    _validate_limit(max_bytes)
    if not _is_mapping(payload):
        raise ActionProtocolError("帧正文必须是 JSON 对象。")
    data = encode_json(payload)
    if len(data) > max_bytes:
        raise ActionProtocolError("行动帧超过发送上限。", code="frame_too_large")
    _write_all(fd, _HEADER.pack(len(data)) + data)


class FrameChannel:
    """独占读写管道 FD 的线程安全帧通道（支持多写单读，须在读取结束后关闭）。"""

    def __init__(self, read_fd: int, write_fd: int, max_bytes: int) -> None:
        _validate_fd(read_fd)
        _validate_fd(write_fd)
        _validate_limit(max_bytes)
        self._read_fd = read_fd
        self._write_fd = write_fd
        self._max_bytes = max_bytes
        self._send_lock = threading.Lock()
        self._read_lock = threading.Lock()
        self._closed = False
        self._close_error: ActionProtocolError | None = None

    def send(self, payload: object) -> None:
        """加锁发送一整帧 JSON 对象；通道已关闭时抛出 ActionProtocolError。"""
        with self._send_lock:
            if self._closed:
                raise ActionProtocolError("行动通道已关闭。", code="channel_closed")
            write_frame(self._write_fd, payload, max_bytes=self._max_bytes)

    def read(self) -> JsonObject:
        """读取下一帧完整 JSON 对象；禁止并发读取。"""
        if not self._read_lock.acquire(blocking=False):
            raise ActionProtocolError("行动通道已有实际读取者。", code="active_reader")
        try:
            if self._closed:
                raise ActionProtocolError("行动通道已关闭。", code="channel_closed")
            return read_frame(self._read_fd, max_bytes=self._max_bytes)
        finally:
            self._read_lock.release()

    def close(self) -> None:
        """幂等关闭读写两个 FD；若仍有活跃读取者则拒绝关闭以防 FD 复用竞态。"""
        if not self._read_lock.acquire(blocking=False):
            raise ActionProtocolError("实际接收尚未结束，不能关闭 FD。", code="active_reader")
        try:
            with self._send_lock:
                if self._closed:
                    if self._close_error is not None:
                        raise self._close_error
                    return
                self._closed = True
                errors: list[OSError] = []
                for fd in dict.fromkeys((self._read_fd, self._write_fd)):
                    try:
                        os.close(fd)
                    except OSError as error:
                        errors.append(error)
                if errors:
                    self._close_error = ActionProtocolError(
                        "行动通道资源释放失败。", code="close_failed"
                    )
                    self._close_error.__cause__ = ExceptionGroup("管道端点关闭失败。", errors)
                    raise self._close_error
        finally:
            self._read_lock.release()


__all__ = [
    "ActionProtocolError",
    "FrameChannel",
    "JsonObject",
    "JsonValue",
    "decode_object",
    "encode_json",
    "read_frame",
    "write_frame",
]
