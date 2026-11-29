"""模型材料编译、重试策略与请求证据持久化端口。"""

from collections.abc import Awaitable, Callable
from typing import Protocol

from purrcept_core.models import DecisionRequest, DecisionResponse, ModelRequest, ModelResponse

from purrcept_engine.domain.model_requests.models import (
    AttemptEvidence,
    AttemptStart,
    RequestEvidence,
    RequestOutcome,
)

type UsageObserver = Callable[
    [RequestEvidence, ModelRequest | DecisionRequest, ModelResponse | DecisionResponse],
    Awaitable[None],
]


class MaterialCompiler(Protocol):
    """将 Core 请求按真实 SDK 协议编译为 JSON 材料与编译器标识的纯函数。"""

    def __call__(
        self, request: ModelRequest | DecisionRequest, *, model: str
    ) -> tuple[str, str]: ...


class RetryPolicy(Protocol):
    """单次逻辑请求的尝试次数与超时预算配置。"""

    @property
    def attempts(self) -> int: ...

    @property
    def attempt_seconds(self) -> float: ...

    @property
    def total_seconds(self) -> float: ...


class RequestEvidenceSink(Protocol):
    """由 Store 实现的模型请求与传输尝试证据持久化接口。"""

    async def begin_request(self, request: RequestEvidence) -> None: ...

    async def begin_attempt(self, start: AttemptStart) -> None: ...

    async def finish_attempt(self, result: AttemptEvidence) -> None: ...

    async def finish_request(self, request_id: str, state: RequestOutcome) -> None: ...
