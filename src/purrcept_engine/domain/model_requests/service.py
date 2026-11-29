"""在 Core 模型后端边界执行有界重试、预算控制与请求证据记录。"""

from __future__ import annotations

import asyncio
import logging
import math
import re
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import replace
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Literal, cast
from uuid import uuid4

import httpx
from purrcept_core.models import (
    DecisionBackend,
    DecisionRequest,
    DecisionResponse,
    ModelAuthenticationError,
    ModelBackend,
    ModelContextWindowError,
    ModelError,
    ModelEventSink,
    ModelRateLimitError,
    ModelRequest,
    ModelRequestError,
    ModelResponse,
    ModelStreamCompleted,
    ModelStreamEvent,
    ModelStreamStarted,
    ModelUnavailableError,
    ToolCallDelta,
)

from purrcept_engine.domain.model_requests.models import (
    AttemptEvidence,
    AttemptStart,
    FailureEvidence,
    RequestEvidence,
    RequestKind,
    RequestOutcome,
    RequestScope,
)
from purrcept_engine.domain.model_requests.ports import (
    MaterialCompiler,
    RequestEvidenceSink,
    RetryPolicy,
    UsageObserver,
)
from purrcept_engine.serialization import encode

_MAX_ERROR_MESSAGE_CHARS = 2000
_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?i)(Bearer\s+)[A-Za-z0-9._~+/=-]{8,}"), r"\1***"),
    (re.compile(r"(?i)((?:authorization|x-api-key)\s*[:=]\s*)([^\s,;\"']{8,})"), r"\1***"),
    (
        re.compile(
            r"(?i)((?:api[_-]?key|access[_-]?token|refresh[_-]?token|secret|password|token)"
            r"\s*[:=]\s*['\"]?)([^\s&,'\";]{6,})"
        ),
        r"\1***",
    ),
    (re.compile(r"\bsk-[A-Za-z0-9_-]{12,}\b"), "sk-***"),
    (re.compile(r"(https?://[^/\s:@]+:)([^/\s@]+)(@)"), r"\1***\3"),
)


def redact_error_text(text: str, *, max_chars: int = _MAX_ERROR_MESSAGE_CHARS) -> str:
    """对错误文本做精确凭据掩码并截断超长正文，保留真实排障原因。"""
    cleaned = text.strip()
    for pattern, replacement in _SECRET_PATTERNS:
        cleaned = pattern.sub(replacement, cleaned)
    if len(cleaned) > max_chars:
        return cleaned[: max_chars - 3] + "..."
    return cleaned


class RequestBudgetExceeded(ModelRequestError):
    """当前轮次的逻辑请求次数上限或总截止时间已耗尽。"""


class RequestBudget:
    """单轮处理共享的模型请求次数与单调时钟总截止预算。"""

    def __init__(self, *, max_requests: int, deadline: float) -> None:
        if isinstance(max_requests, bool) or max_requests <= 0 or not math.isfinite(deadline):
            raise ValueError("请求预算需要正数上限及有限截止。")
        self._max_requests = max_requests
        self._deadline = deadline
        self._used = 0
        self._revoked = False

    @property
    def max_requests(self) -> int:
        return self._max_requests

    @property
    def deadline(self) -> float:
        return self._deadline

    @property
    def used(self) -> int:
        return self._used

    def claim(self) -> float:
        """消耗一个逻辑请求名额并返回本轮总截止时间。"""
        self.check()
        if self.used >= self.max_requests:
            raise RequestBudgetExceeded("连续批次的逻辑模型请求额度耗尽", provider="engine")
        self._used += 1
        return self.deadline

    def check(self) -> None:
        """检查预算是否已被撤销或超时。"""
        if self._revoked or asyncio.get_running_loop().time() >= self.deadline:
            raise RequestBudgetExceeded("连续批次已结束或达到截止", provider="engine")

    def revoke(self) -> None:
        """撤销后续请求资格，用于抢占或宿主关闭。"""
        self._revoked = True


async def prepare_off_loop[T](operation: Callable[[], T]) -> T:
    """在工作线程中执行同步材料编译，避免阻塞事件循环。

    Note:
        取消不能中止正在运行的 Python 线程，因此先等待线程安全归还状态，再传播 CancelledError。
    """
    task = asyncio.create_task(asyncio.to_thread(operation), name="model-local-preparation")
    cancelled = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            cancelled = True
    result = task.result()
    if cancelled:
        raise asyncio.CancelledError
    return result


class _EventBuffer:
    """校验并缓存单次流式尝试的工具参数事件与有界诊断事件。"""

    def __init__(self, limit: int) -> None:
        self.limit = limit
        self.bytes = 0
        self.events: list[ModelStreamEvent] = []
        self.arguments: list[ModelStreamEvent] = []
        self.omitted = 0
        self.active = True
        self.completed: ModelResponse | None = None
        self.seen_event = False
        self.protocol_error: TypeError | None = None

    def __call__(self, event: ModelStreamEvent) -> None:
        if not self.active:
            return
        if self.protocol_error is not None:
            raise self.protocol_error
        try:
            if not isinstance(event, ModelStreamEvent):
                raise TypeError("后端必须报告 ModelStreamEvent。")
            if self.completed is not None:
                raise TypeError("后端不能在 Completed 之后报告事件。")
            if isinstance(event, ModelStreamStarted) and self.seen_event:
                raise TypeError("Started 必须是每次尝试的第一个且唯一开始事件。")
            self.seen_event = True
        except TypeError as error:
            self.protocol_error = error
            raise
        if isinstance(event, ToolCallDelta) or (
            isinstance(event, ModelStreamStarted)
            and "purrcept_tool_arguments" in event.provider_metadata
        ):
            self.arguments.append(event)
        if isinstance(event, ModelStreamCompleted):
            self.completed = event.response
            return
        size = len(encode(event).encode("utf-8"))
        if self.bytes + size > self.limit:
            self.omitted += 1
            return
        self.bytes += size
        self.events.append(event)

    def validate_response(self, response: ModelResponse | DecisionResponse) -> None:
        if self.protocol_error is not None:
            raise self.protocol_error
        if self.completed is not None and self.completed != response:
            raise TypeError("Completed 的响应必须等于后端返回值。")


class _RetryRunner:
    """生成与判断后端共用的请求证据提交、单调截止与有界传输重试执行器。"""

    def __init__(
        self,
        sink: RequestEvidenceSink,
        *,
        compiler: MaterialCompiler,
        scope: RequestScope,
        budget: RequestBudget,
        policy: RetryPolicy,
        diagnostic_bytes: int,
        observe_usage: UsageObserver | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        can_start: Callable[[], None] | None = None,
    ) -> None:
        if diagnostic_bytes < 0:
            raise ValueError("诊断字节上限不能为负。")
        self.compiler = compiler
        self.sink = sink
        self.scope = scope
        self.budget = budget
        self.policy = policy
        self.diagnostic_bytes = diagnostic_bytes
        self.observe_usage = observe_usage
        self.sleep = sleep
        self.can_start = can_start
        self._evidence_failure: Exception | None = None
        self._closed = False
        self._tasks: set[asyncio.Task[object]] = set()
        self._commits: set[asyncio.Future[None]] = set()
        self._close_task: asyncio.Task[None] | None = None

    @property
    def pending_attempts(self) -> int:
        return len(self._tasks)

    async def close(self) -> None:
        """停止新请求，取消在途传输尝试并等待已接管的证据写入完成。"""
        self._closed = True
        if self._close_task is None:
            self._close_task = asyncio.create_task(self._drain(), name="model-attempts-close")
        await asyncio.shield(self._close_task)

    async def _drain(self) -> None:
        pending = tuple(self._tasks)
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        while self._commits:
            await asyncio.gather(*tuple(self._commits), return_exceptions=True)

    async def _commit(self, operation: Awaitable[None]) -> None:
        # Note: 取消等待者时继续等待已提交的存储任务落盘，防止丢弃证据状态。
        task = asyncio.ensure_future(operation)
        self._commits.add(task)
        task.add_done_callback(self._commit_done)
        try:
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                await asyncio.shield(task)
                raise
        except Exception as error:
            self._evidence_failure = error
            raise

    def _commit_done(self, task: asyncio.Future[None]) -> None:
        self._commits.discard(task)
        if not task.cancelled():
            error = task.exception()
            if isinstance(error, Exception):
                self._evidence_failure = error

    def _check(self) -> None:
        if self._evidence_failure is not None:
            raise self._evidence_failure
        if self._closed:
            raise ModelRequestError("模型请求所有者已开始关闭", provider="engine")
        self.budget.check()
        if self.can_start is not None:
            self.can_start()

    async def _invoke[Response](
        self,
        invoke: Callable[[_EventBuffer], Awaitable[Response]],
        buffer: _EventBuffer,
        deadline: float,
    ) -> Response:
        async def call_backend() -> Response:
            self._check()
            return await invoke(buffer)

        task = asyncio.create_task(call_backend(), name="model-attempt")
        owned = cast(asyncio.Task[object], task)
        self._tasks.add(owned)
        task.add_done_callback(self._attempt_done)
        try:
            done, _ = await asyncio.wait(
                (task,), timeout=max(0.0, deadline - asyncio.get_running_loop().time())
            )
            if not done:
                buffer.active = False
                task.cancel()
                raise TimeoutError("单次模型尝试达到截止")
            response = task.result()
            self._check()
            if asyncio.get_running_loop().time() >= deadline:
                raise TimeoutError("模型响应在截止后到达")
            return response
        except asyncio.CancelledError:
            buffer.active = False
            task.cancel()
            raise

    def _attempt_done(self, task: asyncio.Task[object]) -> None:
        self._tasks.discard(task)
        if not task.cancelled():
            task.exception()

    async def _run[Response: ModelResponse | DecisionResponse](
        self,
        request: ModelRequest | DecisionRequest,
        *,
        kind: RequestKind,
        model: str,
        invoke: Callable[[_EventBuffer], Awaitable[Response]],
        emit: ModelEventSink | None = None,
    ) -> Response:
        self._check()
        turn_deadline = self.budget.claim()
        started = asyncio.get_running_loop().time()
        deadline = min(turn_deadline, started + self.policy.total_seconds)
        materials, compiler = await prepare_off_loop(lambda: self.compiler(request, model=model))
        self._check()
        capacity_json = request.metadata.get("engine.capacity")
        if capacity_json is not None and not isinstance(capacity_json, str):
            raise TypeError("Engine 容量事实必须是完整 JSON 文本。")
        evidence = RequestEvidence(
            str(uuid4()),
            self.scope,
            kind,
            model,
            materials,
            compiler,
            self.policy.attempts,
            self.policy.attempt_seconds,
            self.policy.total_seconds,
            capacity_json,
        )
        await self._commit(self.sink.begin_request(evidence))

        for sequence in range(1, self.policy.attempts + 1):
            try:
                self._check()
            except Exception as error:
                gate_state: RequestOutcome = (
                    "cancelled"
                    if self._closed
                    else "timed_out"
                    if isinstance(error, RequestBudgetExceeded)
                    else "failed"
                )
                await self._commit(self.sink.finish_request(evidence.request_id, gate_state))
                raise
            attempt_deadline = min(
                deadline, asyncio.get_running_loop().time() + self.policy.attempt_seconds
            )
            if attempt_deadline <= asyncio.get_running_loop().time():
                await self._commit(self.sink.finish_request(evidence.request_id, "timed_out"))
                raise RequestBudgetExceeded("逻辑模型请求达到截止", provider="engine")
            start = AttemptStart(evidence.request_id, str(uuid4()), sequence, attempt_deadline)
            await self._commit(self.sink.begin_attempt(start))
            buffer = _EventBuffer(self.diagnostic_bytes)
            try:
                self._check()
                if asyncio.get_running_loop().time() >= attempt_deadline:
                    raise TimeoutError("模型尝试开始记录提交后已达到截止")
                response = await self._invoke(invoke, buffer, attempt_deadline)
                buffer.validate_response(response)
            except asyncio.CancelledError:
                await self._commit(
                    self.sink.finish_attempt(_attempt_result(start, buffer, "cancelled"))
                )
                await self._commit(self.sink.finish_request(evidence.request_id, "cancelled"))
                raise
            except Exception as error:
                failure, retryable = classify_failure(error)
                state: Literal["failed", "timed_out"] = (
                    "timed_out" if isinstance(error, TimeoutError) else "failed"
                )
                wait = max(1.0, failure.retry_after_seconds or 0.0)
                remaining = deadline - asyncio.get_running_loop().time()
                retry = retryable and sequence < self.policy.attempts and wait < remaining
                await self._commit(
                    self.sink.finish_attempt(
                        _attempt_result(
                            start,
                            buffer,
                            state,
                            failure=failure,
                            retry_wait=wait if retry else None,
                        )
                    )
                )
                logging.getLogger(__name__).log(
                    logging.WARNING
                    if retry
                    else logging.DEBUG
                    if failure.category == "unclassified" and not isinstance(error, ModelError)
                    else logging.ERROR,
                    "模型传输失败，将按预算重试：%s" if retry else "模型请求最终失败：%s",
                    failure.message or failure.error_type,
                    extra={
                        "request_id": evidence.request_id,
                        "attempt_id": start.attempt_id,
                        "scope": self.scope.owner_id,
                        "model": model,
                        "outcome": state,
                        "category": failure.category,
                        "error_type": failure.error_type,
                        "status_code": failure.status_code,
                        "attempts": sequence,
                        "duration_ms": (asyncio.get_running_loop().time() - started) * 1000,
                        "retry_wait": wait if retry else 0,
                    },
                    exc_info=(type(error), error, error.__traceback__) if not retry else None,
                )
                if not retry:
                    await self._commit(self.sink.finish_request(evidence.request_id, state))
                    raise
                try:
                    if asyncio.get_running_loop().time() + wait >= deadline:
                        await self._commit(self.sink.finish_request(evidence.request_id, state))
                        raise error
                    await self.sleep(wait)
                    self._check()
                except asyncio.CancelledError:
                    await self._commit(self.sink.finish_request(evidence.request_id, "cancelled"))
                    raise
                except RequestBudgetExceeded:
                    await self._commit(self.sink.finish_request(evidence.request_id, "timed_out"))
                    raise
                continue

            buffer.active = False
            await self._commit(
                self.sink.finish_attempt(
                    _attempt_result(start, buffer, "succeeded", response=response)
                )
            )
            await self._commit(self.sink.finish_request(evidence.request_id, "succeeded"))
            if self.observe_usage is not None:
                await self._commit(self.observe_usage(evidence, request, response))
            self._check()
            if asyncio.get_running_loop().time() >= deadline:
                raise RequestBudgetExceeded("逻辑模型请求在结果交付前达到截止", provider="engine")
            if emit is not None and isinstance(response, ModelResponse):
                for event in buffer.events:
                    emit(event)
                emit(ModelStreamCompleted(response))
            return response
        raise AssertionError("已校验重试配置必须包含首次尝试。")


class ModelGenerationBackend(_RetryRunner):
    """带证据落盘与有界重试的 Core 生成模型后端包装。"""

    def __init__(
        self,
        backend: ModelBackend,
        sink: RequestEvidenceSink,
        *,
        compiler: MaterialCompiler,
        scope: RequestScope,
        budget: RequestBudget,
        policy: RetryPolicy,
        diagnostic_bytes: int,
        observe_usage: UsageObserver | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        can_start: Callable[[], None] | None = None,
    ) -> None:
        super().__init__(
            sink,
            compiler=compiler,
            scope=scope,
            budget=budget,
            policy=policy,
            diagnostic_bytes=diagnostic_bytes,
            observe_usage=observe_usage,
            sleep=sleep,
            can_start=can_start,
        )
        self._backend = backend

    def extend_inputs(self, input_ids: tuple[str, ...]) -> None:
        """将轮次运行中并入的新输入追加到后续请求的因果 scope。"""
        self.scope = replace(self.scope, input_ids=(*self.scope.input_ids, *input_ids))

    async def generate(
        self, request: ModelRequest, *, model: str, emit: ModelEventSink | None = None
    ) -> ModelResponse:
        async def invoke(buffer: _EventBuffer) -> ModelResponse:
            return await self._backend.generate(request, model=model, emit=buffer)

        return await self._run(request, kind="generation", model=model, invoke=invoke, emit=emit)


class ModelDecisionBackend(_RetryRunner):
    """带证据落盘与有界重试的 Core 专用判断模型后端包装。"""

    def __init__(
        self,
        backend: DecisionBackend,
        sink: RequestEvidenceSink,
        *,
        compiler: MaterialCompiler,
        scope: RequestScope,
        budget: RequestBudget,
        policy: RetryPolicy,
        diagnostic_bytes: int,
        observe_usage: UsageObserver | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        can_start: Callable[[], None] | None = None,
    ) -> None:
        super().__init__(
            sink,
            compiler=compiler,
            scope=scope,
            budget=budget,
            policy=policy,
            diagnostic_bytes=diagnostic_bytes,
            observe_usage=observe_usage,
            sleep=sleep,
            can_start=can_start,
        )
        self._backend = backend

    async def decide(self, request: DecisionRequest, *, model: str) -> DecisionResponse:
        async def invoke(buffer: _EventBuffer) -> DecisionResponse:
            return await self._backend.decide(request, model=model)

        return await self._run(request, kind="decision", model=model, invoke=invoke)


def _attempt_result(
    start: AttemptStart,
    buffer: _EventBuffer,
    state: Literal["succeeded", "failed", "timed_out", "cancelled"],
    *,
    response: ModelResponse | DecisionResponse | None = None,
    failure: FailureEvidence | None = None,
    retry_wait: float | None = None,
) -> AttemptEvidence:
    buffer.active = False
    return AttemptEvidence(
        start,
        state,
        None if response is None else encode(response),
        failure,
        encode(buffer.arguments),
        encode(buffer.events),
        buffer.omitted == 0,
        buffer.omitted,
        retry_wait,
    )


def classify_failure(error: Exception) -> tuple[FailureEvidence, bool]:
    """将模型或传输异常归类为可观测的 FailureEvidence，并判断是否可重试。"""
    status = None
    code = None
    provider_message: str | None = None
    retry_after = error.retry_after_seconds if isinstance(error, ModelRateLimitError) else None
    current: BaseException | None = error
    seen: set[int] = set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        response: object = getattr(current, "response", None)
        if isinstance(response, httpx.Response):
            status = response.status_code
            header = response.headers.get("retry-after")
            if header is not None:
                suggested = _retry_after(header)
                if suggested is not None:
                    retry_after = max(retry_after or 0.0, suggested)
            try:
                body: object = response.json()
            except ValueError:
                body = None
            if isinstance(body, Mapping):
                item: object = cast(Mapping[str, object], body).get("error")
                if isinstance(item, Mapping):
                    fields = cast(Mapping[str, object], item)
                    for name in ("code", "type"):
                        value = fields.get(name)
                        if isinstance(value, str) and value == "insufficient_quota":
                            code = value
                    msg = fields.get("message")
                    if isinstance(msg, str) and msg.strip() and provider_message is None:
                        provider_message = msg
        current = current.__cause__

    if code == "insufficient_quota":
        category, retryable = "quota_exhausted", False
    elif isinstance(error, (ModelAuthenticationError, ModelRequestError, ModelContextWindowError)):
        category, retryable = "permanent_request", False
    elif isinstance(
        error,
        (
            ModelUnavailableError,
            ModelRateLimitError,
            httpx.ConnectError,
            httpx.ReadError,
            httpx.WriteError,
            httpx.RemoteProtocolError,
            httpx.TimeoutException,
            TimeoutError,
        ),
    ):
        category, retryable = "transient_transport", True
    else:
        category, retryable = "unclassified", False

    raw_message = str(error).strip() or provider_message
    message = redact_error_text(raw_message) if raw_message else None
    return (
        FailureEvidence(
            f"{type(error).__module__}.{type(error).__qualname__}",
            category,
            status,
            code,
            retry_after,
            message,
        ),
        retryable,
    )


def _retry_after(header: str) -> float | None:
    try:
        seconds = float(header)
    except ValueError:
        try:
            date = parsedate_to_datetime(header)
        except (ValueError, TypeError, OverflowError):
            return None
        if date.tzinfo is None:
            return None
        seconds = max(0.0, (date - datetime.now(UTC)).total_seconds())
    return seconds if math.isfinite(seconds) and seconds >= 0 else None
