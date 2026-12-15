"""主体前台模型声明与刺激协调参数设置。"""

from __future__ import annotations

import math
from dataclasses import dataclass

from purrcept_core.models import ModelBackend

from purrcept_engine.domain.context.delivery import CapacityCheck
from purrcept_engine.domain.model_requests.models import ContentKind, validate_supported_contents
from purrcept_engine.domain.model_requests.ports import MaterialCompiler, RetryPolicy, UsageObserver

# TOML 和嵌入式协调器共用调度基线。优先输入仍由协调器立即提交。
DEFAULT_BATCH_SECONDS = 10.0
DEFAULT_BATCH_SIZE = 20
DEFAULT_OBSERVE_LIMIT = 20
DEFAULT_TURN_REQUESTS = 24
DEFAULT_TURN_SECONDS = 1200.0
DEFAULT_IDLE_SECONDS = 600.0


@dataclass(frozen=True, slots=True)
class SubjectModel:
    """主脑前台生成模型的后端绑定、容量校验、重试策略与内容类型声明。"""

    backend: ModelBackend
    model: str
    output_tokens: int
    capacity: CapacityCheck
    retry: RetryPolicy
    compiler: MaterialCompiler
    supports_contents: tuple[ContentKind, ...] = ("text",)
    observe_usage: UsageObserver | None = None

    def __post_init__(self) -> None:
        validate_supported_contents(self.supports_contents)


@dataclass(frozen=True, slots=True)
class CoordinatorSettings:
    """刺激合批、单轮预算与主动思考间隔参数。"""

    diagnostic_bytes: int
    coalesce_seconds: float = DEFAULT_BATCH_SECONDS
    attention_batch: int = DEFAULT_BATCH_SIZE
    max_requests: int = DEFAULT_TURN_REQUESTS
    turn_seconds: float = DEFAULT_TURN_SECONDS
    proactive_thinking: bool = False
    proactive_idle_seconds: float = DEFAULT_IDLE_SECONDS
    observe_inbox_per_source_limit: int | None = DEFAULT_OBSERVE_LIMIT

    def __post_init__(self) -> None:
        for value in (self.attention_batch, self.max_requests):
            if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                raise ValueError("主体批量和请求次数必须是正整数。")
        if (
            isinstance(self.diagnostic_bytes, bool)
            or not isinstance(self.diagnostic_bytes, int)
            or self.diagnostic_bytes < 0
        ):
            raise ValueError("诊断字节额度必须是非负整数。")
        for value in (self.coalesce_seconds, self.turn_seconds):
            if isinstance(value, bool) or not math.isfinite(value) or value < 0:
                raise ValueError("调度时间必须是有限非负数。")
        if self.turn_seconds == 0:
            raise ValueError("整轮期限必须为正数。")
        if not isinstance(self.proactive_thinking, bool):
            raise ValueError("主动思考开关必须是布尔值。")
        if (
            isinstance(self.proactive_idle_seconds, bool)
            or not isinstance(self.proactive_idle_seconds, (int, float))
            or not math.isfinite(self.proactive_idle_seconds)
            or self.proactive_idle_seconds <= 0
        ):
            raise ValueError("主动思考空闲间隔必须是有限正数。")
        if self.observe_inbox_per_source_limit is not None and (
            isinstance(self.observe_inbox_per_source_limit, bool)
            or not isinstance(self.observe_inbox_per_source_limit, int)
            or self.observe_inbox_per_source_limit <= 0
        ):
            raise ValueError("单来源 observe 留存上限必须是正整数或 None。")
