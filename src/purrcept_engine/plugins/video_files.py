"""主体默认视频读取能力（me.watch_video）：读取校验或截取压缩 MP4/WebM 并存入 EvidencePort。"""

from __future__ import annotations

import asyncio
import hashlib
import io
import math
import shutil
import subprocess
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from uuid import uuid4

import httpx
from pydantic import BaseModel, ConfigDict, Field, model_validator

from purrcept_engine.errors import ConfigError, HostStateError
from purrcept_engine.infrastructure.files import DownloadError, download_file, local_media_source
from purrcept_engine.plugin_system import (
    CallContext,
    CallOutcome,
    CapabilityDeclaration,
    CapabilityInputError,
    EvidencePort,
    EvidenceSnapshot,
    FunctionCapability,
    MediaAsset,
    MediaReference,
    PluginBlueprint,
    PluginPorts,
    PluginRuntime,
)
from purrcept_engine.values import JsonObject, encode_json

DEFAULT_MAX_VIDEO_BYTES = 15 * 1024 * 1024
HARD_MAX_VIDEO_BYTES = 35 * 1024 * 1024
MAX_VIDEO_SECONDS = 300.0
_FFMPEG_TIMEOUT_SECONDS = 45.0


class _WatchVideo(BaseModel):
    """声明视频来源、体积上限与可选截取/压制参数；media_id 仅用于来源归因。"""

    model_config = ConfigDict(extra="forbid", strict=True)
    source: str = Field(
        min_length=1,
        pattern=r"\S",
        description="MP4/WebM 视频的本地文件路径或 HTTP(S) URL。",
    )
    max_bytes: int | None = Field(
        default=None,
        gt=0,
        le=HARD_MAX_VIDEO_BYTES,
        description="可选字节上限（默认 15 MiB，硬上限 35 MiB，适配网关 50 MB 请求体限制）。",
    )
    start_seconds: float | None = Field(
        default=None,
        ge=0.0,
        allow_inf_nan=False,
        description="可选片段起始秒数（传入时通过 ffmpeg 截取压缩为紧凑 MP4，不修改源文件）。",
    )
    end_seconds: float | None = Field(
        default=None,
        gt=0.0,
        allow_inf_nan=False,
        description="可选片段结束秒数，必须大于 start_seconds。",
    )
    max_height: int | None = Field(
        default=None,
        ge=144,
        le=1080,
        description="可选压制最大高度（如 480、720）；指定时用 ffmpeg 转码为紧凑 MP4。",
    )
    media_id: str = Field(default="", description="可选原始刺激媒体 ID，不填写消息 ID。")

    @model_validator(mode="after")
    def _validate_range(self) -> _WatchVideo:
        start = self.start_seconds or 0.0
        if self.end_seconds is not None and self.end_seconds <= start:
            raise ValueError("end_seconds 必须大于 start_seconds。")
        if self.end_seconds is not None and (self.end_seconds - start) > MAX_VIDEO_SECONDS:
            raise ValueError(f"单次截取视频片段不能超过 {int(MAX_VIDEO_SECONDS)} 秒。")
        return self


class VideoFileInputError(ValueError):
    """视频路径、格式、体积或时长不满足契约，可由模型调整参数后重试。"""


def _resolve_local_path(source: str | Path, base_dir: Path) -> Path:
    path = Path(source).expanduser()
    if not path.is_absolute():
        path = base_dir / path
    return path


def _local_bytes(source: str | Path, base_dir: Path, max_bytes: int) -> bytes:
    """相对路径沿主配置目录解析，多读 1 字节以准确识别超限。"""
    with _resolve_local_path(source, base_dir).open("rb") as stream:
        return stream.read(max_bytes + 1)


def _video_properties(data: bytes, *, max_bytes: int) -> tuple[str, float, int, int, bool]:
    """按真实容器校验 MP4/WebM 与首条视频轨，返回 (mime, 时长, 宽, 高, 是否含音轨)。"""
    if not data:
        raise VideoFileInputError("视频文件为空。")
    if len(data) > max_bytes:
        limit_mb = max_bytes / (1024 * 1024)
        actual_mb = len(data) / (1024 * 1024)
        raise VideoFileInputError(
            f"视频体积 {actual_mb:.2f} MiB 超过上限 {limit_mb:.2f} MiB；"
            "可传 max_height=480 或 start_seconds/end_seconds 截取压缩，"
            "或调高 max_bytes（硬上限 35 MiB）。"
        )
    import av
    from av.error import FFmpegError

    try:
        with av.open(io.BytesIO(data), mode="r", options={"protocol_whitelist": ""}) as container:
            formats = set(container.format.name.split(","))
            media_type = (
                "video/mp4"
                if "mp4" in formats or "mov" in formats
                else "video/webm"
                if "webm" in formats or "matroska" in formats
                else None
            )
            if media_type is None:
                raise VideoFileInputError("当前原生视频读取仅支持 MP4 和 WebM 容器。")
            if not container.streams.video:
                raise VideoFileInputError("文件没有可解码的视频轨。")
            stream = container.streams.video[0]
            width = int(stream.codec_context.width or 0)
            height = int(stream.codec_context.height or 0)
            has_audio = bool(container.streams.audio)
            duration: float | None = None
            if container.duration is not None and container.duration > 0:
                duration = float(container.duration) / float(av.time_base)
            elif stream.duration is not None and stream.time_base is not None:
                duration = float(stream.duration * stream.time_base)
            else:
                last_pts = 0.0
                frames = 0
                for frame in container.decode(video=0):
                    frames += 1
                    if frame.time > last_pts:
                        last_pts = float(frame.time)
                    if last_pts > MAX_VIDEO_SECONDS:
                        raise VideoFileInputError(
                            f"视频超过 {int(MAX_VIDEO_SECONDS)} 秒，"
                            "请传 start_seconds/end_seconds 分段观看。"
                        )
                if frames > 0:
                    fps = float(stream.average_rate) if stream.average_rate else 25.0
                    duration = last_pts + (1.0 / max(fps, 1.0))
    except VideoFileInputError:
        raise
    except (FFmpegError, OSError, ValueError, ZeroDivisionError) as error:
        raise VideoFileInputError("未取得完整、可解码的 MP4/WebM 视频。") from error
    if width <= 0 or height <= 0:
        raise VideoFileInputError("视频分辨率无效。")
    if duration is None or not math.isfinite(duration) or duration <= 0:
        raise VideoFileInputError("视频时长无效。")
    if duration > MAX_VIDEO_SECONDS:
        raise VideoFileInputError(
            f"视频时长 {duration:.1f} 秒超过上限 {int(MAX_VIDEO_SECONDS)} 秒，"
            "请传 start_seconds/end_seconds 分段观看。"
        )
    return media_type, duration, width, height, has_audio


def _transcode_clip(
    input_path: Path,
    *,
    start_seconds: float | None,
    end_seconds: float | None,
    max_height: int | None,
    max_bytes: int,
) -> bytes:
    """调用本机 ffmpeg 将指定片段或分辨率压制为紧凑 MP4，不改动源文件。"""
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        raise VideoFileInputError(
            "本机未安装 ffmpeg，无法截取或压缩视频；请直接提供不超过体积上限的 MP4/WebM 文件。"
        )
    if not input_path.is_file():
        raise VideoFileInputError(f"找不到视频文件：{input_path}")
    with tempfile.TemporaryDirectory(prefix="purrcept-video-") as td:
        out_path = Path(td) / "clip.mp4"
        cmd = [ffmpeg, "-y", "-hide_banner", "-loglevel", "error"]
        if start_seconds is not None and start_seconds > 0:
            cmd.extend(["-ss", f"{start_seconds:.3f}"])
        cmd.extend(["-i", str(input_path)])
        if end_seconds is not None:
            clip_dur = end_seconds - (start_seconds or 0.0)
            cmd.extend(["-t", f"{clip_dur:.3f}"])
        if max_height is not None:
            cmd.extend(["-vf", rf"scale=-2:min(ih\,{max_height})"])
        cmd.extend(
            [
                "-c:v",
                "libx264",
                "-preset",
                "veryfast",
                "-crf",
                "28",
                "-pix_fmt",
                "yuv420p",
                "-movflags",
                "+faststart",
                "-c:a",
                "aac",
                "-b:a",
                "96k",
                str(out_path),
            ]
        )
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=_FFMPEG_TIMEOUT_SECONDS,
                check=False,
            )
        except subprocess.TimeoutExpired as error:
            raise VideoFileInputError("ffmpeg 截取/压缩视频超时，请缩短片段时长。") from error
        if proc.returncode != 0 or not out_path.is_file():
            detail = (proc.stderr or "").strip().splitlines()
            hint = detail[-1] if detail else f"exit={proc.returncode}"
            raise VideoFileInputError(f"ffmpeg 处理视频失败：{hint}")
        with out_path.open("rb") as stream:
            return stream.read(max_bytes + 1)


class VideoFileRuntime:
    """管理视频文件读取的 HTTP 客户端与在途任务，关闭时统一收回。"""

    def __init__(
        self,
        base_dir: Path,
        evidence: EvidencePort,
        client: httpx.AsyncClient,
        media_roots: tuple[Path, ...] | None = None,
        default_max_bytes: int = DEFAULT_MAX_VIDEO_BYTES,
    ) -> None:
        self.media_roots = media_roots
        self.base_dir, self.evidence, self.client = base_dir, evidence, client
        self.default_max_bytes = default_max_bytes
        self._tasks: set[asyncio.Task[CallOutcome]] = set()
        self._closing = False
        self._closed = False
        self._close_task: asyncio.Task[None] | None = None

    async def watch_video(self, parameters: _WatchVideo, context: CallContext) -> CallOutcome:
        """读取校验（或按需截取压缩）MP4/WebM 视频，写入 EvidencePort 后返回媒体引用。

        Note: 屏蔽调用方取消以免中途中断写库，由 close 统一收回。
        """
        if self._closing:
            raise HostStateError("视频文件读取资源正在关闭。")
        task = asyncio.create_task(
            self._read(parameters, context), name="video-file:" + context.call_id
        )
        self._tasks.add(task)
        task.add_done_callback(self._read_done)
        return await asyncio.shield(task)

    def _read_done(self, task: asyncio.Task[CallOutcome]) -> None:
        """收回已结束的工作，并取回无人继续等待的异常。"""
        self._tasks.discard(task)
        if not task.cancelled():
            task.exception()

    async def _read(self, parameters: _WatchVideo, context: CallContext) -> CallOutcome:
        """有界读取与容器核验结束后才正式接管；存储故障保持原类型。"""
        source = parameters.source.strip()
        limit = parameters.max_bytes if parameters.max_bytes is not None else self.default_max_bytes
        needs_transcode = (
            parameters.start_seconds is not None
            or parameters.end_seconds is not None
            or parameters.max_height is not None
        )
        try:
            if "://" in source:
                download_limit = HARD_MAX_VIDEO_BYTES if needs_transcode else limit
                raw = await download_file(
                    self.client, source, max_bytes=download_limit, timeout_seconds=30.0
                )
                if needs_transcode:
                    data = await asyncio.to_thread(
                        self._transcode_bytes,
                        raw,
                        start_seconds=parameters.start_seconds,
                        end_seconds=parameters.end_seconds,
                        max_height=parameters.max_height,
                        max_bytes=limit,
                    )
                else:
                    data = raw
            else:
                local = local_media_source(source, self.base_dir, self.media_roots)
                if needs_transcode:
                    local_path = _resolve_local_path(local, self.base_dir)
                    data = await asyncio.to_thread(
                        _transcode_clip,
                        local_path,
                        start_seconds=parameters.start_seconds,
                        end_seconds=parameters.end_seconds,
                        max_height=parameters.max_height,
                        max_bytes=limit,
                    )
                else:
                    data = await asyncio.to_thread(_local_bytes, local, self.base_dir, limit)
            media_type, duration, width, height, has_audio = await asyncio.to_thread(
                _video_properties, data, max_bytes=limit
            )
        except (VideoFileInputError, DownloadError, OSError) as error:
            raise CapabilityInputError(str(error)) from error

        reference = MediaReference(hashlib.sha256(data).hexdigest(), media_type, len(data))
        metadata: JsonObject = {
            "source": source,
            "call_id": context.call_id,
            "action_id": context.action_id,
            "input_id": context.input_id,
            "duration_seconds": duration,
            "width": width,
            "height": height,
            "has_audio": has_audio,
            "max_bytes": limit,
            "transcoded": needs_transcode,
        }
        if parameters.media_id:
            metadata["origin_media_id"] = parameters.media_id
        saved = await self.evidence.capture(
            EvidenceSnapshot(
                evidence_id="video-file-" + uuid4().hex,
                version=1,
                kind="video.watch",
                text="视频读取能力实际取得的视频文件。",
                source_json=encode_json(metadata).decode("utf-8"),
                occurred_at=time.time(),
                media=(reference,),
            ),
            (MediaAsset(data, media_type),),
        )
        return CallOutcome(
            "confirmed",
            {
                "source": source,
                "media_type": media_type,
                "size": len(data),
                "max_bytes": limit,
                "duration_seconds": duration,
                "width": width,
                "height": height,
                "has_audio": has_audio,
                "transcoded": needs_transcode,
                "evidence_ref": saved.evidence_id,
            },
            media=saved.media,
        )

    @staticmethod
    def _transcode_bytes(
        raw: bytes,
        *,
        start_seconds: float | None,
        end_seconds: float | None,
        max_height: int | None,
        max_bytes: int,
    ) -> bytes:
        with tempfile.TemporaryDirectory(prefix="purrcept-video-src-") as td:
            src = Path(td) / "source.bin"
            src.write_bytes(raw)
            return _transcode_clip(
                src,
                start_seconds=start_seconds,
                end_seconds=end_seconds,
                max_height=max_height,
                max_bytes=max_bytes,
            )

    def snapshot(self) -> JsonObject:
        """返回当前运行阶段与在途读取数。"""
        return {
            "state": "closed" if self._closed else "closing" if self._closing else "ready",
            "pending_reads": len(self._tasks),
        }

    async def prepare_request(self) -> JsonObject:
        """返回供请求上下文使用的轻量状态。"""
        return {"state": self.snapshot()["state"]}

    @property
    def resources_released(self) -> bool:
        """返回 HTTP 客户端是否已关闭。"""
        return self._closed

    async def close(self) -> None:
        """拒绝新读取、等待在途任务完成后关闭 HTTP 客户端。"""
        self._closing = True
        if self._close_task is None:
            self._close_task = asyncio.create_task(self._close(), name="video-file-close")
        await asyncio.shield(self._close_task)

    async def _close(self) -> None:
        results = await asyncio.gather(*tuple(self._tasks), return_exceptions=True)
        failures = [
            result
            for result in results
            if isinstance(result, BaseException) and not isinstance(result, CapabilityInputError)
        ]
        try:
            await self.client.aclose()
        except BaseException as error:
            failures.append(error)
        else:
            self._closed = True
        if failures:
            raise BaseExceptionGroup("视频文件读取或正式接管收尾失败。", failures)


def video_files_blueprint(
    base_dir: Path,
    *,
    media_roots: tuple[Path, ...] | None = None,
    client_factory: Callable[[], httpx.AsyncClient] | None = None,
    default_max_bytes: int = DEFAULT_MAX_VIDEO_BYTES,
) -> PluginBlueprint:
    """构造宿主默认 me.watch_video 能力蓝图。"""
    if not base_dir.is_absolute():
        raise ConfigError("视频文件读取必须提供绝对的主配置基准目录。")
    if isinstance(default_max_bytes, bool) or not 0 < default_max_bytes <= HARD_MAX_VIDEO_BYTES:
        raise ConfigError("视频默认体积上限必须为正且不超过 35 MiB。")
    declaration = CapabilityDeclaration(
        "engine:watch_video",
        "subject",
        "watch_video",
        "读取本地或远程视频文件，将原生视频交给后续模型请求直接观看。",
        _WatchVideo,
        60.0,
        'await me.watch_video(source="preview.mp4", max_height=480)',
        "支持 MP4/WebM，默认上限 15 MiB（可用 max_bytes 调整，硬上限 35 MiB），"
        "单次最长 5 分钟。相对路径沿配置目录解析；"
        "可传 start_seconds/end_seconds 截取片段或 max_height 压缩。",
    )

    async def build(ports: PluginPorts) -> PluginRuntime:
        """只在宿主构造资源时创建客户端；真实读取才加载视频解码器。"""
        if ports.evidence is None:
            raise ConfigError("默认视频文件读取需要宿主原文/媒体端口。")
        client = (
            httpx.AsyncClient(timeout=30.0, trust_env=False)
            if client_factory is None
            else client_factory()
        )
        runtime = VideoFileRuntime(
            base_dir, ports.evidence, client, media_roots, default_max_bytes=default_max_bytes
        )
        return PluginRuntime(
            (FunctionCapability(declaration, runtime.watch_video),),
            close=runtime.close,
            snapshot=runtime.snapshot,
            prepare_request=runtime.prepare_request,
            resources_released=lambda: runtime.resources_released,
        )

    return PluginBlueprint((), (declaration,), build)

