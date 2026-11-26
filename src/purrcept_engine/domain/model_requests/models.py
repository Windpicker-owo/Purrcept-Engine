"""模型请求、传输尝试、失败证据与输入内容类型声明。"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

type ContentKind = Literal["text", "image", "audio", "video"]

RequestKind = Literal["generation", "decision"]
RequestOutcome = Literal["succeeded", "failed", "timed_out", "cancelled", "interrupted"]
AttemptOutcome = Literal["succeeded", "failed", "timed_out", "cancelled", "interrupted"]


def validate_supported_contents(contents: tuple[ContentKind, ...]) -> None:
    """校验模型支持的内容类型元组，必须包含 text 且不能重复。"""
    if (
        not isinstance(contents, tuple)
        or any(item not in ("text", "image", "audio", "video") for item in contents)
        or "text" not in contents
        or len(set(contents)) != len(contents)
    ):
        raise ValueError("supports_contents 必须包含 text，且仅含不重复的 text/image/audio/video。")


@dataclass(frozen=True, slots=True)
class BodyStatus:
    """请求或响应正文的留存状态，过期后仍保留摘要、字节数与原因。"""

    available: bool
    digest: str
    original_bytes: int
    expired_at: float | None = None
    reason: str | None = None
    summary: str | None = None


@dataclass(frozen=True, slots=True)
class RequestScope:
    """单次逻辑模型请求的因果归属信息（所有者、轮次与关联输入/材料引用）。"""

    owner_id: str
    turn_id: str
    input_ids: tuple[str, ...] = ()
    material_refs: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class RequestEvidence:
    """一次逻辑模型请求的编译材料、超时预算与容量估算快照。"""

    request_id: str
    scope: RequestScope
    kind: RequestKind
    model: str
    materials_json: str | None
    compiler: str
    attempts: int
    attempt_seconds: float
    total_seconds: float
    capacity_json: str | None = None


@dataclass(frozen=True, slots=True)
class AttemptStart:
    """单次模型传输尝试开始前登记的身份、序号与单调时钟截止时间。"""

    request_id: str
    attempt_id: str
    sequence: int
    deadline: float


@dataclass(frozen=True, slots=True)
class FailureEvidence:
    """单次尝试的结构化错误分类与脱敏后的可读错误说明。"""

    error_type: str
    category: str
    status_code: int | None = None
    provider_code: str | None = None
    retry_after_seconds: float | None = None
    message: str | None = None


@dataclass(frozen=True, slots=True)
class AttemptEvidence:
    """单次传输尝试的终态结果、完整响应、工具参数流与有界诊断事件。"""

    start: AttemptStart
    state: AttemptOutcome
    response_json: str | None
    failure: FailureEvidence | None
    argument_events_json: str | None
    diagnostic_events_json: str
    diagnostics_complete: bool
    omitted_events: int
    retry_wait_seconds: float | None = None
    diagnostics_expired_at: float | None = None
    diagnostics_unavailable: bool = False
    body_status: BodyStatus | None = field(default=None, compare=False)
    usage_json: str | None = field(default=None, compare=False)


@dataclass(frozen=True, slots=True)
class AttemptRecord:
    """持久化的单次传输尝试查询投影。"""

    start: AttemptStart
    created_at: float
    finished_at: float | None
    result: AttemptEvidence | None


@dataclass(frozen=True, slots=True)
class RequestRecord:
    """持久化的逻辑模型请求及其历次尝试记录。"""

    request: RequestEvidence
    state: RequestOutcome | Literal["running"]
    created_at: float
    finished_at: float | None
    attempts: tuple[AttemptRecord, ...]
    materials_status: BodyStatus | None = None
