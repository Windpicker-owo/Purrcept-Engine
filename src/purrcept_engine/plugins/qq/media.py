"""QQ 媒体资源管理：本地附件校验、临时文件暂存、图片读取与入站语音 WAV 解码。"""

from __future__ import annotations

import asyncio
import base64
import binascii
import io
import os
import tempfile
import wave
from collections.abc import Callable
from pathlib import Path
from urllib.parse import unquote, urlparse

import av
import httpx
from av.error import FFmpegError

from purrcept_engine.infrastructure.files import DownloadError, download_file
from purrcept_engine.infrastructure.logging import redact_secrets
from purrcept_engine.plugin_system import MediaAsset
from purrcept_engine.plugins.qq.parameters import Send
from purrcept_engine.plugins.qq.settings import QQSettings, resolve_path
from purrcept_engine.plugins.qq.websocket import encode_request, message_request
from purrcept_engine.values import JsonObject, JsonValue, encode_json

MAX_VOICE_BYTES = 20 * 1024 * 1024
MAX_VOICE_SECONDS = 600
_VOICE_RATE = 16000


class QQMediaError(ValueError):
    """媒体路径越界、格式不受支持、超限或下载失败。"""


class MediaBusy(QQMediaError):
    """媒体后台文件工作并发名额已满。"""


class VoiceError(ValueError):
    """入站 QQ 语音不完整、格式不受支持或超过体积/时长限制。"""


def decode_voice(data: bytes) -> bytes:
    """将 AMR/WAV/MP3 语音解码为 16 kHz 单声道 WAV，并限制解压后的体积和时长。"""
    if not data or len(data) > MAX_VOICE_BYTES:
        raise VoiceError("QQ 语音为空或超过 20 MiB。")
    pcm = bytearray()
    limit = min(MAX_VOICE_BYTES - 44, MAX_VOICE_SECONDS * _VOICE_RATE * 2)
    try:
        # 禁用嵌套协议，防止解码器跟随外部引用读取文件或网络
        with av.open(io.BytesIO(data), mode="r", options={"protocol_whitelist": ""}) as source:
            formats = set(source.format.name.split(","))
            if not formats.intersection({"amr", "wav", "mp3"}) or not source.streams.audio:
                raise VoiceError("QQ 语音格式不受支持或没有音轨。")
            resampler = av.AudioResampler(format="s16", layout="mono", rate=_VOICE_RATE)
            for frame in source.decode(audio=0):
                for converted in resampler.resample(frame):
                    pcm.extend(bytes(converted.planes[0])[: converted.samples * 2])
                    if len(pcm) > limit:
                        raise VoiceError("QQ 语音解码后超过大小或时长限制。")
            for converted in resampler.resample(None):
                pcm.extend(bytes(converted.planes[0])[: converted.samples * 2])
                if len(pcm) > limit:
                    raise VoiceError("QQ 语音解码后超过大小或时长限制。")
    except (FFmpegError, OSError, ValueError) as error:
        if isinstance(error, VoiceError):
            raise
        raise VoiceError(f"QQ 语音无法完整解码：{error}") from error
    if not pcm:
        raise VoiceError("QQ 语音没有可解码的音频。")
    output = io.BytesIO()
    with wave.open(output, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(_VOICE_RATE)
        wav.writeframes(pcm)
    return output.getvalue()


def is_url(value: str) -> bool:
    """判断来源是否为包含主机且不含内嵌凭据的 HTTP(S) URL。"""
    parsed = urlparse(value)
    return parsed.scheme in {"http", "https"} and bool(parsed.hostname) and parsed.username is None


def sniff_type(data: bytes) -> str:
    """根据文件魔数识别常见图片格式（PNG/GIF/JPEG/WebP）。"""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "image/webp"
    raise QQMediaError("媒体字节不是支持的 PNG/GIF/JPEG/WebP 图片。")


class MediaOwner:
    """管理单个 QQ 实例的媒体下载、允许目录校验、文件线程及临时发送文件。

    Note:
        文件操作通过独立后台任务执行，`asyncio.shield` 避免调用取消时丢弃仍在运行
        的文件线程；临时文件在对应发送回包确认或关闭时统一清理。
    """

    def __init__(self, settings: QQSettings, base_dir: Path) -> None:
        self.settings = settings
        self.base_dir = base_dir
        self.media_dir = resolve_path(settings.media_dir, base_dir)
        self.roots = (
            base_dir / ".purrcept",
            self.media_dir,
            *(resolve_path(value, base_dir) for value in settings.extra_media_roots),
        )
        self._http = httpx.AsyncClient(timeout=10.0, follow_redirects=False, trust_env=False)
        self._threads: set[asyncio.Task[object]] = set()
        self._detached: set[asyncio.Task[object]] = set()
        self._failures: list[BaseException] = []
        self._file_lock = asyncio.Lock()
        self._temporary: set[Path] = set()
        self._closed = False

    async def io[Result](self, operation: Callable[[], Result]) -> Result:
        """在串行受限的后台线程任务中执行文件操作，受 `pending_calls` 并发名额约束。"""
        if self._closed:
            raise RuntimeError("QQ 媒体资源已关闭。")
        if len(self._threads) >= self.settings.pending_calls:
            raise MediaBusy("QQ 实际文件工作名额已满。")

        async def run() -> Result:
            async with self._file_lock:
                return await asyncio.to_thread(operation)

        task = asyncio.create_task(run(), name="qq-media-file")
        self._threads.add(task)

        def finished(owner: asyncio.Task[Result]) -> None:
            self._threads.discard(owner)
            if not owner.cancelled():
                error = owner.exception()
                if owner in self._detached and error is not None:
                    self._failures.append(error)
            self._detached.discard(owner)

        task.add_done_callback(finished)
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            if task.done() and not task.cancelled():
                if (error := task.exception()) is not None:
                    self._failures.append(error)
            else:
                self._detached.add(task)
            raise

    async def voice(self, url: str) -> bytes:
        """下载平台语音链接并在后台线程解码为 WAV 字节。"""
        try:
            data = await download_file(
                self._http, url, max_bytes=MAX_VOICE_BYTES, timeout_seconds=15
            )
            return await self.io(lambda: decode_voice(data))
        except (DownloadError, VoiceError) as error:
            raise QQMediaError(str(error)) from error

    def path(self, raw: str) -> Path:
        """解析本地文件路径并校验其位于允许目录内（防 symlink 逃逸）且大小合规。"""
        if raw.startswith("file:"):
            parsed = urlparse(raw)
            if parsed.netloc:
                raise QQMediaError("不允许远程 file URI。")
            raw = unquote(parsed.path).lstrip("/") if os.name == "nt" else unquote(parsed.path)
        path = resolve_path(raw, self.base_dir).resolve(strict=True)
        if not any(path.is_relative_to(root.resolve()) for root in self.roots):
            raise QQMediaError("QQ 文件超出允许目录或经 symlink 指向外部。")
        size = path.stat().st_size
        if not path.is_file() or size <= 0 or size > self.settings.file_max_bytes:
            raise QQMediaError("QQ 文件必须为非空普通文件且满足 file_max_bytes。")
        return path

    def read(self, raw: str) -> bytes:
        """读取已校验本地文件字节，按流上限复核体积。"""
        path = self.path(raw)
        with path.open("rb") as stream:
            content = stream.read(self.settings.file_max_bytes + 1)
        if not content or len(content) > self.settings.file_max_bytes:
            raise QQMediaError("QQ 文件读取时为空或已超过容量。")
        return content

    async def image(self, raw: str) -> MediaAsset:
        """从 HTTP(S) URL、base64 或允许目录内的本地路径加载并识别图片。"""
        if is_url(raw):
            try:
                async with self._http.stream("GET", raw) as response:
                    response.raise_for_status()
                    parts: list[bytes] = []
                    size = 0
                    async for part in response.aiter_bytes():
                        size += len(part)
                        if size > self.settings.file_max_bytes:
                            raise QQMediaError("QQ 图片下载超过 file_max_bytes。")
                        parts.append(part)
                    content = b"".join(parts)
            except (httpx.HTTPError, TimeoutError) as error:
                detail = redact_secrets(str(error)).strip()
                suffix = f"：{detail}" if detail else ""
                raise QQMediaError(f"QQ 图片未取得（{type(error).__name__}）{suffix}") from error
        elif raw.startswith("base64://"):
            content = self.decode_base64(raw.removeprefix("base64://"))
        else:
            content = await self.io(lambda: self.read(raw))
        return MediaAsset(content, sniff_type(content))

    def decode_base64(self, raw: str) -> bytes:
        """解码标准 base64 媒体内容，在解码前后检查容量上限。"""
        if len(raw) > (self.settings.file_max_bytes + 2) // 3 * 4 + 4096:
            raise QQMediaError("QQ 内联媒体编码超过容量。")
        try:
            data = base64.b64decode("".join(raw.split()), validate=True)
        except (ValueError, binascii.Error) as error:
            raise QQMediaError("QQ 内联媒体必须为标准 base64。") from error
        if not data or len(data) > self.settings.file_max_bytes:
            raise QQMediaError("QQ 内联媒体为空或超过容量。")
        return data

    def prepare(self, parameters: Send) -> tuple[JsonValue, tuple[Path, ...]]:
        """组装待发送的 OneBot 消息段；若准备中途失败则自动清理本次新建临时文件。"""
        previous = set(self._temporary)
        try:
            return self._prepare(parameters)
        except BaseException as original:
            try:
                self.release(tuple(self._temporary - previous))
            except BaseException as cleanup:
                raise BaseExceptionGroup(
                    "QQ 附件准备与临时文件收回失败。", [original, cleanup]
                ) from None
            raise

    def _prepare(self, parameters: Send) -> tuple[JsonValue, tuple[Path, ...]]:
        if not any(
            (parameters.images, parameters.files, parameters.voice, parameters.at, parameters.reply)
        ):
            return parameters.text, ()
        segments: list[JsonValue] = []
        action, params = message_request(parameters.chat, parameters.target_id, segments)
        prepared_bytes = len(encode_request(action, params))

        def add(segment: JsonValue) -> None:
            nonlocal prepared_bytes
            prepared_bytes += len(encode_json(segment)) + int(bool(segments))
            segments.append(segment)

        temporary: list[Path] = []
        if parameters.reply:
            add({"type": "reply", "data": {"id": parameters.reply}})
        if parameters.at:
            add({"type": "at", "data": {"qq": parameters.at}})
        if parameters.at and (parameters.voice or not parameters.text.strip()):
            add({"type": "text", "data": {"text": " "}})
        if parameters.voice:
            raw = parameters.voice.strip()
            if is_url(raw):
                source = raw
            elif raw.startswith(("file:", ".", "/", "\\")) or (len(raw) >= 2 and raw[1] == ":"):
                source = self.path(raw).as_uri()
            else:
                candidate = resolve_path(raw, self.base_dir) if len(raw) < 240 else None
                if candidate is not None and candidate.is_file():
                    source = self.path(raw).as_uri()
                else:
                    data = self.decode_base64(raw)
                    suffix = ".wav" if data.startswith(b"RIFF") else ".mp3"
                    path = self._stage_media(data, prefix="voice-", suffix=suffix)
                    temporary.append(path)
                    source = path.as_uri()
            add({"type": "record", "data": {"file": source}})
        if parameters.text.strip():
            text = parameters.text
            if parameters.at and not parameters.voice and not text[0].isspace():
                text = " " + text
            add({"type": "text", "data": {"text": text}})

        # 先按最小引用尺寸核算总帧预算，再视剩余空间决定哪些图片内联 base64
        local_images: list[tuple[JsonObject, Path, int]] = []
        encoded_images: list[tuple[JsonObject, str, bytes]] = []
        for raw in parameters.images or []:
            image_data: JsonObject = {"file": raw}
            if raw.startswith("base64://"):
                content = self.decode_base64(raw.removeprefix("base64://"))
                encoded_images.append((image_data, raw, content))
            elif not is_url(raw):
                path = self.path(raw)
                uri = path.as_uri()
                reference_bytes = len(encode_json(uri))
                inline = self._inline_image(path, capacity=reference_bytes)
                image_data["file"] = inline or uri
                if inline is None:
                    local_images.append((image_data, path, reference_bytes))
            add({"type": "image", "data": image_data})
        for raw in parameters.files or []:
            if is_url(raw):
                raise QQMediaError("files 必须为允许目录内的本地文件。")
            path = self.path(raw)
            add({"type": "file", "data": {"file": path.as_uri(), "name": path.name}})

        limit = self.settings.frame_bytes
        for image_data, raw, content in sorted(
            encoded_images, key=lambda image: len(image[1]), reverse=True
        ):
            if prepared_bytes <= limit:
                break
            try:
                suffix = "." + sniff_type(content).split("/")[1]
            except QQMediaError:
                continue
            path = self._stage_media(content, prefix="image-", suffix=suffix)
            uri = path.as_uri()
            saved = len(encode_json(raw)) - len(encode_json(uri))
            if saved > 0:
                image_data["file"] = uri
                prepared_bytes -= saved
                temporary.append(path)
            else:
                self.release((path,))
        if prepared_bytes > limit:
            raise QQMediaError(
                "QQ 附件组合超过请求帧容量，尚未发送。"
                f"需要 {prepared_bytes} 字节，上限 {limit} 字节。"
            )

        for image_data, path, reference_bytes in local_images:
            capacity = limit - prepared_bytes + reference_bytes
            source = self._inline_image(path, capacity=capacity)
            if source is not None:
                image_data["file"] = source
                prepared_bytes += len(encode_json(source)) - reference_bytes
        return segments, tuple(temporary)

    def _stage_media(self, content: bytes, *, prefix: str, suffix: str) -> Path:
        if len(self._temporary) >= self.settings.pending_calls:
            raise QQMediaError("QQ 未确认附件的临时文件名额已满。")
        self.media_dir.mkdir(parents=True, exist_ok=True)
        descriptor, name = tempfile.mkstemp(prefix=prefix, suffix=suffix, dir=self.media_dir)
        path = Path(name)
        self._temporary.add(path)
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(content)
        return path

    def image_source(self, raw: str) -> str:
        """为小图返回 base64 内联串，大图返回本地 file URI，URL 原样返回。"""
        if is_url(raw):
            return raw
        if raw.startswith("base64://"):
            self.decode_base64(raw.removeprefix("base64://"))
            return raw
        path = self.path(raw)
        return self._inline_image(path) or path.as_uri()

    def _inline_image(self, path: Path, *, capacity: int | None = None) -> str | None:
        size = path.stat().st_size
        if size > self.settings.image_max_bytes:
            return None
        if capacity is not None and len('"base64://"') + 4 * ((size + 2) // 3) > capacity:
            return None
        source = "base64://" + base64.b64encode(self.read(str(path))).decode("ascii")
        return source if capacity is None or len(encode_json(source)) <= capacity else None

    def qzone_sources(self, values: list[str]) -> list[JsonValue]:
        """校验空间图片列表并控制总体积不超过请求帧上限。"""
        sources: list[JsonValue] = []
        size = 2
        for raw in values:
            source = self.image_source(raw)
            size += len(encode_json(source)) + int(bool(sources))
            if size > self.settings.frame_bytes:
                raise QQMediaError("QZone 图片组合超过请求帧容量，尚未发送。")
            sources.append(source)
        return sources

    def release(self, paths: tuple[Path, ...]) -> None:
        """删除由本实例创建的指定临时附件文件。"""
        for path in paths:
            if path in self._temporary:
                path.unlink(missing_ok=True)
                self._temporary.remove(path)

    def resources_released(self) -> bool:
        """返回文件线程、临时文件与 HTTP 客户端是否均已关闭释放。"""
        return self._closed

    async def close(self) -> None:
        """等待在途文件任务完成，清理残留临时文件并关闭 HTTP 客户端。"""
        if self._closed:
            return
        if self._threads:
            await asyncio.gather(*tuple(self._threads), return_exceptions=True)
        try:
            await self.io(lambda: self.release(tuple(self._temporary)))
        finally:
            await self._http.aclose()
        self._closed = True
        if len(self._failures) == 1:
            raise self._failures[0]
        if self._failures:
            raise BaseExceptionGroup("取消等待后的 QQ 文件工作失败。", self._failures)
