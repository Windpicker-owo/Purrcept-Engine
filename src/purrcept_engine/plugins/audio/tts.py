"""Fish Audio v3 语音合成客户端（支持同步文件合成与 aligned SSE 流式合成）。"""

from __future__ import annotations

import asyncio
import base64
import binascii
import logging
import time
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import Protocol
from urllib.parse import quote

import httpx

from purrcept_engine.infrastructure.logging import redact_secrets
from purrcept_engine.plugin_system import AudioError
from purrcept_engine.plugins.audio.models import (
    AudioSettings,
    RecordParameters,
    SpeechAudio,
    SpeechParameters,
)
from purrcept_engine.values import ActionProtocolError, JsonObject, decode_object

MAX_AUDIO_BYTES = 8 * 1024 * 1024
_MAX_ERROR_BODY_CHARS = 500
_LOG = logging.getLogger(__name__)


def _sanitize(text: str, secret_key: str) -> str:
    """对错误文本执行凭据脱敏并隐藏当前实例配置的 api_key。"""
    cleaned = redact_secrets(text)
    if secret_key:
        cleaned = cleaned.replace(secret_key, "***")
    return cleaned.strip()


def _transfer_error(
    stage: str,
    error: httpx.HTTPError | TimeoutError | ActionProtocolError,
    *,
    response_body: str = "",
    secret_key: str = "",
) -> AudioError:
    """将传输或协议错误转为可读的 AudioError，保留阶段、状态码与脱敏后的上游原因。"""
    if isinstance(error, httpx.HTTPStatusError):
        detail = f"{type(error).__name__}；HTTP {error.response.status_code}"
        body = _sanitize(response_body, secret_key)
        if body:
            detail += f"；{body}"
    else:
        detail = type(error).__name__
        message = _sanitize(str(error), secret_key)
        if message:
            detail += f"：{message}"
    return AudioError(f"Fish Audio {stage}失败（{detail}）。")


class SpeechSource(Protocol):
    """语音合成源边界，默认实现为 `FishSource`，测试可注入离线替身。"""

    async def synthesize(
        self, parameters: SpeechParameters | RecordParameters, identity: str
    ) -> SpeechAudio:
        """执行一次完整文件合成并返回校验后的音频字节。"""
        ...

    def stream(self, parameters: SpeechParameters, identity: str) -> AsyncGenerator[bytes, None]:
        """发起一次流式合成并按序产出音频字节块。"""
        ...

    async def close(self) -> None:
        """关闭底层网络客户端。"""
        ...


def validate_request(
    payload: JsonObject, catalog: JsonObject, voice: JsonObject, *, streaming: bool
) -> None:
    """在发起合成前校验目标模型、音色、输出格式及语速/音量范围是否受支持。"""
    models = catalog.get("models")
    if not isinstance(models, list):
        raise AudioError("Fish Audio 能力目录缺少 models。")
    model = next(
        (
            item
            for item in models
            if isinstance(item, dict) and item.get("id") == payload["modelId"]
        ),
        None,
    )
    if model is None or model.get("available") is not True:
        raise AudioError("Fish Audio 模型不可用。")
    operations = model.get("supportedOperations")
    operation = "alignedStreaming" if streaming else "synchronous"
    if not isinstance(operations, dict) or operations.get(operation) is not True:
        raise AudioError("Fish Audio 模型不支持所需合成方式。")
    formats = model.get("outputFormats")
    if not isinstance(formats, list) or payload["format"] not in formats:
        raise AudioError("Fish Audio 模型不支持所需格式。")
    info = voice.get("voice")
    compatible = info.get("modelIds") if isinstance(info, dict) else None
    if not isinstance(compatible, list) or payload["modelId"] not in compatible:
        raise AudioError("Fish Audio 音色与模型不兼容。")
    maximum, text = model.get("maxTextLength"), payload["text"]
    if not isinstance(maximum, int) or isinstance(maximum, bool) or not isinstance(text, str):
        raise AudioError("Fish Audio 文本能力字段无效。")
    if len(text) > maximum:
        raise AudioError("Fish Audio 文本超过模型上限。")
    controls = model.get("controls")
    for name in ("speed", "volume"):
        bounds = controls.get(name) if isinstance(controls, dict) else None
        low = bounds.get("min") if isinstance(bounds, dict) else None
        high = bounds.get("max") if isinstance(bounds, dict) else None
        value = payload[name]
        if (
            not isinstance(low, (int, float))
            or isinstance(low, bool)
            or not isinstance(high, (int, float))
            or isinstance(high, bool)
            or not isinstance(value, (int, float))
            or isinstance(value, bool)
            or not low <= value <= high
        ):
            raise AudioError("Fish Audio 控制范围无效或参数不受支持。")


class FishSource:
    """基于 `httpx.AsyncClient` 的 Fish Audio v3 合成客户端。"""

    def __init__(
        self, settings: AudioSettings, *, transport: httpx.AsyncBaseTransport | None = None
    ) -> None:
        self.settings = settings
        self.http = httpx.AsyncClient(
            timeout=settings.timeout_seconds,
            proxy=settings.proxy,
            transport=transport,
            follow_redirects=False,
            trust_env=False,
        )

    def _headers(self, identity: str) -> dict[str, str]:
        key = self.settings.api_key.get_secret_value()
        if not key.strip():
            raise AudioError("Fish Audio api_key 为空。")
        return {
            "Authorization": "Bearer " + key,
            "Content-Type": "application/json",
            "X-Request-Id": identity,
            "Idempotency-Key": identity,
        }

    def _payload(
        self, parameters: SpeechParameters | RecordParameters, *, streaming: bool
    ) -> JsonObject:
        requested = parameters.format
        if streaming and requested not in ("", "pcm"):
            raise AudioError("流式 speak 的本地输出只接受省略格式或 pcm。")
        if not streaming and requested == "pcm":
            raise AudioError("文件合成不能请求无容器 PCM。")
        return {
            "text": parameters.text.strip(),
            "voiceId": parameters.voice_id.strip() or self.settings.voice_id,
            "modelId": self.settings.model,
            "format": "mp3" if streaming else requested or self.settings.audio_format,
            "speed": self.settings.speed if parameters.speed is None else parameters.speed,
            "volume": parameters.volume,
        }

    async def _metadata(
        self, payload: JsonObject, headers: dict[str, str], *, streaming: bool, deadline: float
    ) -> None:
        root = self.settings.api_base.rstrip("/")
        identity = headers["X-Request-Id"]
        catalog = await self._json(
            root + "/speech/tts/capabilities",
            {},
            stage="能力目录查询",
            deadline=deadline,
            identity=identity,
        )
        voice_id = payload["voiceId"]
        if not isinstance(voice_id, str):
            raise RuntimeError("归一化音色身份必须为字符串。")
        voice = await self._json(
            root + "/voices/" + quote(voice_id, safe=""),
            {"Authorization": headers["Authorization"]},
            stage="音色查询",
            deadline=deadline,
            identity=identity,
        )
        validate_request(payload, catalog, voice, streaming=streaming)

    async def _json(
        self,
        url: str,
        headers: dict[str, str],
        *,
        stage: str,
        deadline: float,
        identity: str,
    ) -> JsonObject:
        async with self._request(
            "GET", url, headers, stage=stage, deadline=deadline, identity=identity
        ) as response:
            raw = bytearray()
            async for piece in response.aiter_bytes():
                raw.extend(piece)
                if len(raw) > 1_048_576:
                    raise AudioError(f"Fish Audio {stage}元数据超容量。")
            return decode_object(bytes(raw))

    @asynccontextmanager
    async def _request(
        self,
        method: str,
        url: str,
        headers: dict[str, str],
        *,
        stage: str,
        deadline: float,
        identity: str,
        payload: JsonObject | None = None,
    ) -> AsyncGenerator[httpx.Response, None]:
        started = time.monotonic()
        status_code: int | None = None
        outcome = "failed"
        error_body = ""
        secret_key = self.settings.api_key.get_secret_value().strip()
        try:
            async with asyncio.timeout_at(deadline):
                async with self.http.stream(method, url, headers=headers, json=payload) as response:
                    status_code = response.status_code
                    if response.is_error:
                        raw_body = bytearray()
                        async for piece in response.aiter_bytes():
                            raw_body.extend(piece)
                            if len(raw_body) >= _MAX_ERROR_BODY_CHARS * 2:
                                break
                        error_body = raw_body.decode("utf-8", errors="replace")[
                            :_MAX_ERROR_BODY_CHARS
                        ]
                        response.raise_for_status()
                    yield response
            outcome = "completed"
        except (asyncio.CancelledError, GeneratorExit):
            outcome = "cancelled"
            raise
        except (httpx.HTTPError, TimeoutError, ActionProtocolError) as error:
            raise _transfer_error(
                stage, error, response_body=error_body, secret_key=secret_key
            ) from error
        finally:
            duration_ms = round((time.monotonic() - started) * 1000, 1)
            _LOG.info(
                "Fish Audio %s %s (status=%s, %.1fms)",
                stage,
                outcome,
                status_code,
                duration_ms,
                extra={
                    "call_id": identity,
                    "stage": stage,
                    "outcome": outcome,
                    "status_code": status_code,
                    "duration_ms": duration_ms,
                },
            )

    async def synthesize(
        self, parameters: SpeechParameters | RecordParameters, identity: str
    ) -> SpeechAudio:
        """执行同步文件合成，全程共享同一超时预算。"""
        headers, payload = self._headers(identity), self._payload(parameters, streaming=False)
        deadline = asyncio.get_running_loop().time() + self.settings.timeout_seconds
        await self._metadata(payload, headers, streaming=False, deadline=deadline)
        async with self._request(
            "POST",
            self.settings.api_base.rstrip("/") + "/speech/tts",
            headers,
            stage="文件合成",
            deadline=deadline,
            identity=identity,
            payload=payload,
        ) as response:
            mime = response.headers.get("content-type", "").split(";")[0]
            actual = {
                "audio/mpeg": "mp3",
                "audio/mp3": "mp3",
                "audio/wav": "wav",
                "audio/x-wav": "wav",
                "audio/wave": "wav",
            }.get(mime)
            if actual != payload["format"] or actual not in ("mp3", "wav"):
                raise AudioError("Fish Audio 音频 Content-Type 与请求不符。")
            raw = bytearray()
            async for chunk in response.aiter_bytes():
                raw.extend(chunk)
                if len(raw) > MAX_AUDIO_BYTES:
                    raise AudioError("合成音频超过8 MiB。")
            if not raw:
                raise AudioError("Fish Audio 返回空音频。")
            return SpeechAudio(bytes(raw), actual)

    async def stream(
        self, parameters: SpeechParameters, identity: str
    ) -> AsyncGenerator[bytes, None]:
        """执行 aligned SSE 流式合成，逐块产出解码后的音频字节，直到收到 completed 事件。"""
        headers, payload = self._headers(identity), self._payload(parameters, streaming=True)
        deadline = (
            asyncio.get_running_loop().time()
            + self.settings.timeout_seconds
            + self.settings.playback_timeout_seconds
        )
        await self._metadata(payload, headers, streaming=True, deadline=deadline)
        async with self._request(
            "POST",
            self.settings.api_base.rstrip("/") + "/speech/tts/aligned",
            headers,
            stage="流式合成",
            deadline=deadline,
            identity=identity,
            payload=payload,
        ) as response:
            if response.headers.get("content-type", "").split(";")[0] != "text/event-stream":
                raise AudioError("Fish Audio 流式响应格式无效。")
            event, size, total = "", 0, 0
            lines: list[str] = []
            async for line in response.aiter_lines():
                size += len(line.encode())
                if size > 8_000_000:
                    raise AudioError("Fish Audio 流式事件超容量。")
                if line.startswith("event:"):
                    event = line[6:].strip()
                elif line.startswith("data:"):
                    lines.append(line[5:].lstrip())
                elif not line:
                    if event == "error":
                        detail = _sanitize(
                            "\n".join(lines)[:_MAX_ERROR_BODY_CHARS],
                            self.settings.api_key.get_secret_value().strip(),
                        )
                        raise AudioError(
                            f"Fish Audio 流式合成失败：{detail}"
                            if detail
                            else "Fish Audio 流式合成明确失败。"
                        )
                    if event == "completed":
                        if total == 0:
                            raise AudioError("Fish Audio completed前没有实际音频。")
                        return
                    if event == "audio":
                        data = decode_object("\n".join(lines).encode())
                        encoded = data.get("audioBase64")
                        if not isinstance(encoded, str) or not encoded:
                            raise AudioError("Fish Audio audio 事件缺少音频。")
                        try:
                            chunk = base64.b64decode(encoded, validate=True)
                        except binascii.Error as error:
                            raise AudioError("Fish Audio 音频编码无效。") from error
                        total += len(chunk)
                        if total > MAX_AUDIO_BYTES:
                            raise AudioError("流式音频超过8 MiB。")
                        if chunk:
                            yield chunk
                    event, lines, size = "", [], 0
            raise AudioError("Fish Audio 流在 completed 前结束。")

    async def close(self) -> None:
        """关闭共享 HTTPX 连接池。"""
        await self.http.aclose()
