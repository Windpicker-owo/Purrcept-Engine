"""本机控制台接管记录与控制业务错误定义。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from purrcept_engine.errors import EngineError
from purrcept_engine.values import JsonObject, decode_object

type ControlState = Literal["admitted", "running", "finished", "rejected", "interrupted"]


class ControlError(EngineError):
    """控制台参数、版本冲突或容量受限导致的业务错误。"""

    def __init__(self, message: str, *, code: str = "control_arguments") -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True, slots=True)
class ControlRecord:
    """一次控制台快捷控制请求的持久化记录。"""

    request_id: str
    instance_id: str
    payload_json: str
    state: ControlState
    admitted_at: float
    action_id: str | None
    command_id: str | None
    finished_at: float | None
    error_code: str | None
    error: str | None

    def projection(self) -> JsonObject:
        """转换为可供前端查询展示的 JSON 结构。"""
        return {
            "request_id": self.request_id,
            "instance_id": self.instance_id,
            "request": decode_object(self.payload_json.encode()),
            "state": self.state,
            "admitted_at": self.admitted_at,
            "action_id": self.action_id,
            "command_id": self.command_id,
            "finished_at": self.finished_at,
            "error_code": self.error_code,
            "error": self.error,
        }
