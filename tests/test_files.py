"""验证 infrastructure/files.py 的错误细节保留、凭据精准脱敏与超时区分。"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable

import httpx
import pytest

from purrcept_engine.infrastructure.files import DownloadError, download_file


def _install_http(
    monkeypatch: pytest.MonkeyPatch, handler: Callable[[httpx.Request], httpx.Response]
) -> None:
    transport = httpx.MockTransport(handler)

    def select(client: httpx.AsyncClient, url: httpx.URL) -> httpx.MockTransport:
        del client, url
        return transport

    monkeypatch.setattr(httpx.AsyncClient, "_transport_for_url", select)


async def test_download_error_preserves_redacted_transport_detail(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """传输异常保留可读根因，仅对明确凭据做脱敏，不吞成黑盒错误。"""

    def fail(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(
            "connection refused while sending Authorization: Bearer secret-token-123456 "
            "with api_key=sk-1234567890abcdef",
            request=request,
        )

    _install_http(monkeypatch, fail)
    async with httpx.AsyncClient() as client:
        with pytest.raises(DownloadError) as exc_info:
            await download_file(
                client, "https://files.example/report.pdf", max_bytes=1024, timeout_seconds=5.0
            )
    message = str(exc_info.value)
    assert "ConnectError" in message
    assert "connection refused" in message
    assert "secret-token-123456" not in message
    assert "sk-1234567890abcdef" not in message
    assert "[REDACTED]" in message


async def test_download_timeout_preserves_timeout_reason(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """超时错误保留超时标识与真实传输原因，区别于一般连接错误。"""

    def timeout_transport(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("read timed out after 0.5s", request=request)

    _install_http(monkeypatch, timeout_transport)
    async with httpx.AsyncClient() as client:
        with pytest.raises(DownloadError) as exc_info:
            await download_file(
                client, "https://files.example/slow.bin", max_bytes=1024, timeout_seconds=5.0
            )
    message = str(exc_info.value)
    assert "超时" in message
    assert "read timed out after 0.5s" in message


async def test_download_overall_deadline_reports_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """流式读取超出整体截止时间时报告超时错误。"""

    class _Stalled(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield b"abc"
            await asyncio.Event().wait()

    def stalled(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=_Stalled(), request=request)

    _install_http(monkeypatch, stalled)
    async with httpx.AsyncClient() as client:
        with pytest.raises(DownloadError, match="超时"):
            await download_file(
                client, "https://files.example/stalled.bin", max_bytes=1024, timeout_seconds=0.02
            )
