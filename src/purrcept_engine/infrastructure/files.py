"""有界 HTTP 文件下载与本地媒体目录边界校验。"""

from __future__ import annotations

import asyncio
from pathlib import Path
from urllib.parse import urljoin

import httpx

from purrcept_engine.infrastructure.logging import redact_secrets


class DownloadError(Exception):
    """文件下载失败或未取得完整内容。"""


def local_media_source(source: str, base: Path, roots: tuple[Path, ...] | None) -> str:
    """校验本地媒体路径位于允许目录之内，返回解析后的绝对路径。"""
    if roots is None:
        return source
    target = (base / Path(source).expanduser()).resolve()
    if not any(target.is_relative_to(root) for root in roots):
        raise PermissionError("媒体文件位于当前主体允许读取的目录之外。")
    return str(target)


def validate_download_url(value: str) -> str:
    """校验下载地址为不含内嵌凭据与锚点的 HTTP(S) URL。"""
    try:
        url = httpx.URL(value)
    except httpx.InvalidURL as error:
        raise DownloadError("下载链接无效。") from error
    if url.scheme not in {"http", "https"} or not url.host or url.userinfo or url.fragment:
        raise DownloadError("下载链接须为不含用户凭据和片段的 HTTP(S) 地址。")
    return str(url)


def _format_download_error(error: httpx.HTTPError | TimeoutError) -> str:
    """保留脱敏后的真实传输错误描述，区分超时与其他网络异常。"""
    raw = redact_secrets(str(error).strip())
    detail = raw or type(error).__name__
    if isinstance(error, (TimeoutError, httpx.TimeoutException)):
        return f"文件下载超时（{detail}），未保存文件。"
    prefix = "" if detail == type(error).__name__ else f"{type(error).__name__}: "
    return f"文件下载失败（{prefix}{detail}），未保存文件。"


async def download_file(
    client: httpx.AsyncClient, url: str, *, max_bytes: int, timeout_seconds: float
) -> bytes:
    """在总超时和最大字节数限制内下载完整文件，逐跳校验重定向（最多 3 次）。"""
    current = validate_download_url(url)
    try:
        async with asyncio.timeout(timeout_seconds):
            for redirect in range(4):
                async with client.stream("GET", current) as response:
                    if response.status_code in {301, 302, 303, 307, 308}:
                        location = response.headers.get("location")
                        if not location or redirect == 3:
                            raise DownloadError("文件下载重定向缺少目标或超过三次。")
                        current = validate_download_url(urljoin(current, location))
                        continue
                    if response.status_code != 200:
                        raise DownloadError(f"文件下载返回 HTTP {response.status_code}。")
                    declared = response.headers.get("content-length")
                    length: int | None = None
                    if declared is not None:
                        if not declared.isascii() or not declared.isdecimal():
                            raise DownloadError("文件下载返回无效长度。")
                        length = int(declared)
                        if length > max_bytes:
                            raise DownloadError("文件超过附件字节上限。")
                    data = bytearray()
                    async for chunk in response.aiter_bytes():
                        if len(data) + len(chunk) > max_bytes:
                            raise DownloadError("文件超过附件字节上限。")
                        data.extend(chunk)
                    if (
                        length is not None
                        and not response.headers.get("content-encoding")
                        and len(data) != length
                    ):
                        raise DownloadError("文件下载不完整，实际长度与响应声明不符。")
                    return bytes(data)
    except (httpx.HTTPError, TimeoutError) as error:
        raise DownloadError(_format_download_error(error)) from error
    raise DownloadError("文件下载未取得完整响应。")
