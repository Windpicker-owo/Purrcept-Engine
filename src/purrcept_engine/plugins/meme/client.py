"""梗百科公开 v1 API 客户端：提供串行请求、退避限流与有界响应缓存。"""

from __future__ import annotations

import asyncio
import time
from collections import OrderedDict
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from urllib.parse import quote, urlencode

import httpx
from pydantic import ValidationError

from purrcept_engine.errors import EngineError
from purrcept_engine.infrastructure.logging import redact_secrets
from purrcept_engine.plugins.meme.models import BASE_URL, Meme, MemeDetail, MemePage

_MAX_RESPONSE_BYTES = 2 * 1024 * 1024


class MemeAPIError(EngineError):
    """公开 API 请求或响应校验失败，retry_after 为建议退避秒数。"""

    def __init__(self, message: str, *, retry_after: float = 0) -> None:
        super().__init__(message)
        self.retry_after = retry_after


def _retry_after(value: str | None) -> float:
    """解析 Retry-After（秒数或 HTTP 日期），无效头返回 0。"""
    if value is None:
        return 0
    if value.isdecimal():
        return float(value)
    try:
        target = parsedate_to_datetime(value)
    except (ValueError, TypeError, OverflowError):
        return 0
    if target.utcoffset() is None:
        return 0
    return max(0, (target - datetime.now(UTC)).total_seconds())


class MemeClient:
    """梗百科只读 HTTP 客户端，内置串行锁、退避窗口与最多 64 条响应缓存。"""

    def __init__(self, timeout: float) -> None:
        self._http = httpx.AsyncClient(
            timeout=timeout,
            trust_env=False,
            follow_redirects=False,
            headers={"User-Agent": "Purrcept-Meme/1.0", "Accept": "application/json"},
        )
        self._timeout = timeout
        self._lock = asyncio.Lock()
        self._cache: OrderedDict[str, tuple[float, bytes]] = OrderedDict()
        self._not_before = 0.0

    async def _get(self, path: str, ttl: float) -> bytes:
        """串行请求公开接口并缓存 200 响应，限流期间拒绝绕过退避。"""
        async with self._lock:
            now = time.monotonic()
            cached = self._cache.get(path)
            if cached is not None and cached[0] > now:
                self._cache.move_to_end(path)
                return cached[1]
            if now < self._not_before:
                raise MemeAPIError("梗百科请求正在退避。", retry_after=self._not_before - now)
            try:
                # 公开 API 不使用账号。丢弃此前响应的 Cookie，后续请求也不携带身份。
                self._http.cookies.clear()
                async with (
                    asyncio.timeout(self._timeout),
                    self._http.stream("GET", BASE_URL + path) as response,
                ):
                    if response.status_code != 200:
                        delay = _retry_after(response.headers.get("Retry-After"))
                        if response.status_code == 429 or response.status_code >= 500:
                            delay = max(60, delay)
                        self._not_before = time.monotonic() + delay
                        raise MemeAPIError(
                            f"梗百科 API 返回 HTTP {response.status_code}。", retry_after=delay
                        )
                    body = bytearray()
                    async for chunk in response.aiter_bytes():
                        body.extend(chunk)
                        if len(body) > _MAX_RESPONSE_BYTES:
                            raise MemeAPIError("梗百科响应超过 2 MiB 上限。")
            except httpx.HTTPError as error:
                detail = redact_secrets(str(error).strip())
                suffix = f"：{detail[:240]}" if detail else ""
                raise MemeAPIError(
                    f"梗百科网络请求失败（{type(error).__name__}）{suffix}"
                ) from error
            except TimeoutError as error:
                raise MemeAPIError("梗百科请求超过完整响应期限。") from error

            data = bytes(body)
            self._cache[path] = (time.monotonic() + ttl, data)
            self._cache.move_to_end(path)
            while len(self._cache) > 64:
                self._cache.popitem(last=False)
            return data

    async def search(
        self, query: str = "", tag: str = "", limit: int = 10, offset: int = 0
    ) -> MemePage:
        """按关键词或标签分页检索公开词条，空 query 浏览最近更新。"""
        path = "/api/v1/public/memes?" + urlencode(
            {"q": query.strip(), "tag": tag.strip(), "limit": limit, "offset": offset}
        )
        data = await self._get(path, 60)
        try:
            page = MemePage.model_validate_json(data)
        except ValidationError as error:
            self._cache.pop(path, None)
            raise MemeAPIError("梗百科列表响应不符合公开 v1 契约。") from error
        if page.offset != offset or page.limit != limit or len(page.items) > limit:
            raise MemeAPIError("梗百科分页响应与请求范围不一致。")
        return page

    async def detail(self, slug: str) -> Meme:
        """按 slug 读取词条详情与正文。"""
        path = "/api/v1/public/memes/" + quote(slug, safe="")
        data = await self._get(path, 120)
        try:
            item = MemeDetail.model_validate_json(data).item
        except ValidationError as error:
            self._cache.pop(path, None)
            raise MemeAPIError("梗百科详情响应不符合公开 v1 契约。") from error
        if item.slug != slug or item.content_html is None:
            raise MemeAPIError("梗百科详情缺少正文或返回了其他词条。")
        return item

    async def close(self) -> None:
        """关闭底层 HTTP 客户端。"""
        await self._http.aclose()
