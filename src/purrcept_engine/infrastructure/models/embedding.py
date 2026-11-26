"""基于 OpenAI 兼容接口的独立 Embedding HTTP 资源。"""

from __future__ import annotations

import asyncio
from typing import Annotated

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from purrcept_engine.domain.notebook.embedding import EmbeddingProtocolError, validate_vectors
from purrcept_engine.domain.notebook.settings import EmbeddingSettings
from purrcept_engine.errors import HostStateError


class _EmbeddingRow(BaseModel):
    model_config = ConfigDict(strict=True)

    index: int
    embedding: list[Annotated[int | float, Field(allow_inf_nan=False)]]


class _EmbeddingPayload(BaseModel):
    model_config = ConfigDict(strict=True)

    data: list[_EmbeddingRow]


def _vectors(response: httpx.Response, expected: int) -> tuple[tuple[float, ...], ...]:
    """解析并校验响应向量，按 index 恢复输入顺序。"""
    try:
        payload = _EmbeddingPayload.model_validate(response.json())
    except (ValueError, ValidationError) as error:
        raise EmbeddingProtocolError(f"Embedding 响应格式无效：{error}") from error
    if len(payload.data) != expected:
        raise EmbeddingProtocolError("Embedding 响应数量与请求不一致。")

    indexed: dict[int, tuple[float, ...]] = {}
    for row in payload.data:
        if not 0 <= row.index < expected or row.index in indexed:
            raise EmbeddingProtocolError("Embedding 响应包含越界或重复的 index。")
        indexed[row.index] = tuple(float(value) for value in row.embedding)
    try:
        return validate_vectors(tuple(indexed[i] for i in range(expected)), expected)
    except ValueError as error:
        raise EmbeddingProtocolError(str(error)) from error


class OpenAIEmbeddingResource:
    """面向 OpenAI 兼容 `/embeddings` 端点的独占 HTTP 连接池与生命周期管理。"""

    def __init__(
        self, settings: EmbeddingSettings, *, transport: httpx.AsyncBaseTransport | None = None
    ) -> None:
        self.settings = settings
        headers = (
            {"Authorization": "Bearer " + settings.api_key.get_secret_value()}
            if settings.api_key is not None
            else {}
        )
        self._http = httpx.AsyncClient(
            trust_env=False,
            transport=transport or httpx.AsyncHTTPTransport(retries=0, trust_env=False),
            headers=headers,
            timeout=settings.timeout_seconds,
            follow_redirects=False,
        )
        self._requests: set[asyncio.Task[tuple[tuple[float, ...], ...]]] = set()
        self._close_task: asyncio.Task[None] | None = None

    @property
    def model_id(self) -> str:
        """返回配置声明的向量空间标识。"""
        return self.settings.model_id

    @property
    def pending_resources(self) -> int:
        """返回当前在途的 HTTP 请求数。"""
        return len(self._requests)

    async def embed(self, texts: tuple[str, ...]) -> tuple[tuple[float, ...], ...]:
        """批量请求文本向量，按输入顺序返回经过校验的浮点向量。"""
        if self._close_task is not None:
            raise HostStateError("Embedding 资源已开始关闭。")
        if not texts:
            return ()
        if len(texts) > 32 or any(not isinstance(text, str) for text in texts):
            raise ValueError("Embedding 一次需要至多 32 个完整字符串。")
        task = asyncio.create_task(self._request(texts), name="embedding-request")
        self._requests.add(task)
        try:
            return await task
        finally:
            self._requests.discard(task)

    async def _request(self, texts: tuple[str, ...]) -> tuple[tuple[float, ...], ...]:
        async with asyncio.timeout(self.settings.timeout_seconds):
            response = await self._http.post(
                self.settings.api_base.rstrip("/") + "/embeddings",
                json={"model": self.settings.model.removeprefix("openai/"), "input": list(texts)},
            )
        response.raise_for_status()
        return _vectors(response, len(texts))

    async def close(self) -> None:
        """取消在途请求并关闭底层 HTTP 连接池；重复调用共享同一次关闭任务。"""
        if self._close_task is None:
            self._close_task = asyncio.create_task(self._close(), name="embedding-close")
        await asyncio.shield(self._close_task)

    async def _close(self) -> None:
        requests = tuple(self._requests)
        for request in requests:
            request.cancel()
        if requests:
            await asyncio.gather(*requests, return_exceptions=True)
            self._requests.difference_update(requests)
        await self._http.aclose()
