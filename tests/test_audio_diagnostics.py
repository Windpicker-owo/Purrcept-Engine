"""验证 Fish Audio 合成客户端的超时关闭、错误体脱敏、流取消与并发隔离。"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator

import httpx
import pytest
from pydantic import SecretStr
from test_audio import install_transport, metadata

from purrcept_engine.plugin_system import AudioError
from purrcept_engine.plugins.audio.models import AudioSettings, RecordParameters, SpeechParameters
from purrcept_engine.plugins.audio.tts import FishSource


async def test_partial_response_timeout_closes_stream_and_logs_stage(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """响应体读取超时后应关闭底层流并记录所属阶段，不产生误报 ERROR。"""
    caplog.set_level(logging.INFO, logger="purrcept_engine.plugins.audio.tts")
    closed = asyncio.Event()

    class PartialBody(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield b"abc"
            await asyncio.Event().wait()

        async def aclose(self) -> None:
            closed.set()

    async def respond(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return metadata(request)
        return httpx.Response(200, headers={"Content-Type": "audio/mpeg"}, stream=PartialBody())

    transport = httpx.MockTransport(respond)
    install_transport(monkeypatch, transport)
    source = FishSource(
        AudioSettings(
            api_key=SecretStr("secret-key"), model="model", voice_id="voice", timeout_seconds=0.05
        ),
        transport=transport,
    )
    try:
        with pytest.raises(AudioError, match=r"文件合成.*TimeoutError"):
            await source.synthesize(RecordParameters(text="测试文本"), "diagnostic-call")
        assert closed.is_set()
        records = [r.__dict__ for r in caplog.records if r.__dict__.get("outcome") == "failed"]
        assert len(records) == 1
        assert records[0]["call_id"] == "diagnostic-call"
        assert records[0]["stage"] == "文件合成"
        assert records[0]["status_code"] == 200
        assert not any(r.levelno >= logging.ERROR for r in caplog.records)
    finally:
        await source.close()


async def test_http_error_surfaces_upstream_body_with_secret_redaction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """上游 HTTP 错误应透传可读原因，同时掩码凭据（api_key 与 Bearer token）。"""

    async def respond(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return metadata(request)
        return httpx.Response(
            400,
            text='{"message":"invalid voice_id","auth":"Bearer sk-live-1234567890abcdef"}',
        )

    transport = httpx.MockTransport(respond)
    install_transport(monkeypatch, transport)
    source = FishSource(
        AudioSettings(api_key=SecretStr("my-fish-key-999"), model="model", voice_id="voice"),
        transport=transport,
    )
    try:
        with pytest.raises(AudioError, match=r"文件合成.*HTTP 400") as failure:
            await source.synthesize(RecordParameters(text="测试"), "err-call")
        detail = str(failure.value)
        assert "invalid voice_id" in detail
        assert "sk-live-1234567890abcdef" not in detail
        assert "my-fish-key-999" not in detail
    finally:
        await source.close()


async def test_stopping_stream_is_cancelled_without_a_false_failure(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """下游关闭流生成器时归还响应流，记为 cancelled 而非 failed。"""
    caplog.set_level(logging.INFO, logger="purrcept_engine.plugins.audio.tts")
    closed = asyncio.Event()

    class StreamBody(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield b'event: audio\ndata: {"audioBase64":"YWJj"}\n\n'
            await asyncio.Event().wait()

        async def aclose(self) -> None:
            closed.set()

    def respond(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return metadata(request)
        return httpx.Response(
            200, headers={"Content-Type": "text/event-stream"}, stream=StreamBody()
        )

    transport = httpx.MockTransport(respond)
    install_transport(monkeypatch, transport)
    source = FishSource(
        AudioSettings(api_key=SecretStr("test"), model="model", voice_id="voice"),
        transport=transport,
    )
    try:
        stream = source.stream(SpeechParameters(text="测试"), "cancel-stream")
        assert await anext(stream) == b"abc"
        await stream.aclose()
        assert closed.is_set()
        records = [r.__dict__ for r in caplog.records if r.__dict__.get("stage") == "流式合成"]
        assert [r["outcome"] for r in records] == ["cancelled"]
    finally:
        await source.close()


async def test_shared_client_keeps_concurrent_requests_independent(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """共享客户端并发发起多个合成请求时各自独立返回并分别记录日志。"""
    caplog.set_level(logging.INFO, logger="purrcept_engine.plugins.audio.tts")

    class Body(httpx.AsyncByteStream):
        def __init__(self, data: bytes) -> None:
            self.data = data

        async def __aiter__(self) -> AsyncIterator[bytes]:
            await asyncio.sleep(0)
            yield self.data

    def respond(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return metadata(request)
        data = b"abc" if request.headers["x-request-id"] == "first" else b"defgh"
        return httpx.Response(200, headers={"Content-Type": "audio/mpeg"}, stream=Body(data))

    transport = httpx.MockTransport(respond)
    install_transport(monkeypatch, transport)
    source = FishSource(
        AudioSettings(api_key=SecretStr("test"), model="model", voice_id="voice"),
        transport=transport,
    )
    try:
        results = await asyncio.gather(
            source.synthesize(RecordParameters(text="一"), "first"),
            source.synthesize(RecordParameters(text="二"), "second"),
        )
        assert [r.data for r in results] == [b"abc", b"defgh"]
        records = [
            r.__dict__
            for r in caplog.records
            if r.__dict__.get("stage") == "文件合成" and r.__dict__.get("outcome") == "completed"
        ]
        assert {r["call_id"] for r in records} == {"first", "second"}
    finally:
        await source.close()
