"""语音合成与现场播放插件的配置模型及结果数据结构。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, SecretStr, model_validator

from purrcept_engine.plugin_system import BodyIntent
from purrcept_engine.values import JsonObject


class AudioSettings(BaseModel):
    """Fish Audio TTS 与本机音频播放配置。"""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    microphone_id: str = Field(default="microphone", pattern=r"^[A-Za-z][A-Za-z0-9_]*$")
    label: str = Field(default="麦克风", min_length=1, pattern=r"\S")
    api_key: SecretStr = SecretStr("")
    api_base: str = "https://fishaudio.org/api/open/v3"
    proxy: str | None = None
    model: str = Field(default="fishaudio-s21pro-flash", min_length=1, pattern=r"\S")
    voice_id: str = Field(
        default="00a1b221-6137-4b73-ad62-b0cbce134167", min_length=1, pattern=r"\S"
    )
    timeout_seconds: float = Field(default=30.0, gt=0, le=180, allow_inf_nan=False)
    playback_timeout_seconds: float = Field(default=120.0, gt=0, le=180, allow_inf_nan=False)
    playback_backend: Literal["streaming", "ffplay"] = "streaming"
    playback_executable: str = Field(default="ffplay", min_length=1)
    processing_executable: str = Field(default="ffmpeg", min_length=1)
    audio_format: Literal["mp3", "wav"] = "mp3"
    speed: float = Field(default=1.0, ge=0.5, le=2.0, allow_inf_nan=False)
    sample_rate: Literal[16000, 24000, 32000, 44100] = 32000
    max_pending: int = Field(default=4, ge=0, le=32)
    output_dir: str = Field(default=".purrcept/microphone", min_length=1, pattern=r"\S")
    postprocess_profile: str = ""

    @model_validator(mode="after")
    def explicit_endpoint(self) -> AudioSettings:
        """校验 api_base 与可选 proxy 为合法的无凭据 HTTP(S) 地址。"""
        url = urlsplit(self.api_base)
        if (
            url.scheme not in {"http", "https"}
            or not url.hostname
            or url.username
            or url.password
            or url.query
            or url.fragment
        ):
            raise ValueError("Fish Audio需要不带URL凭据/查询串的完整http(s)根端点。")
        if self.proxy is not None:
            proxy = urlsplit(self.proxy)
            # 只支持随 HTTPX 标准安装提供的 HTTP(S) 代理，声明阶段即拒绝
            # 需要可选传输依赖的协议；代理失败不自动回退直连或重发合成。
            if (
                proxy.scheme not in {"http", "https"}
                or not proxy.hostname
                or proxy.username is not None
                or proxy.password is not None
                or proxy.path not in {"", "/"}
                or proxy.query
                or proxy.fragment
            ):
                raise ValueError("Fish Audio proxy需要不带凭据、路径或查询串的http(s)代理地址。")
            # urlsplit 延迟校验端口，必须在配置阶段强制读取，不能留到首个请求。
            _ = proxy.port
        return self


# 维护者属性契约（类说明参与 schema，保持原 docstring）。
# Attributes:
#     text: 实际发给合成端点的完整发声文本。
#     speed: 显式语速；None 沿当前声音配置，不静默忽略。
#     body: 可选语义姿态，不使身体取得音频资源所有权。
class SpeechParameters(BaseModel):
    """保留公开说话参数；body 只携带语义，不允许模型分配播放身份或时钟。"""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    text: str = Field(min_length=1, max_length=10000, pattern=r"\S")
    voice_id: str = ""
    speed: float | None = Field(default=None, ge=0.5, le=2.0, allow_inf_nan=False)
    volume: float = Field(default=0.0, ge=-20, le=20, allow_inf_nan=False)
    format: Literal["", "mp3", "wav", "pcm"] = ""
    body: BodyIntent | None = None


class RecordParameters(BaseModel):
    """只生成持久文件并返回路径，不加入现场队列，也不消费 BodyIntent。"""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    text: str = Field(min_length=1, max_length=10000, pattern=r"\S")
    save_as: str = Field(default="", max_length=512)
    voice_id: str = ""
    speed: float | None = Field(default=None, ge=0.5, le=2.0, allow_inf_nan=False)
    volume: float = Field(default=0.0, ge=-20, le=20, allow_inf_nan=False)
    format: Literal["", "mp3", "wav"] = ""


@dataclass(frozen=True, slots=True)
class SpeechAudio:
    """合成或后处理完成的音频字节及其编码格式与可选时长。"""

    data: bytes
    format: Literal["mp3", "wav"]
    duration_seconds: float | None = None


@dataclass(frozen=True, slots=True)
class PlaybackResult:
    """单次播放任务的终态回执（elapsed_seconds 基于播放器媒体时钟）。"""

    status: Literal["completed", "failed", "interrupted", "timed_out", "not_started"]
    started: bool
    elapsed_seconds: float = 0.0
    error: str | None = None

    def json(self) -> JsonObject:
        """序列化为播放回执字典。"""
        return {
            "status": self.status,
            "started": self.started,
            "completed": self.status == "completed",
            "partial_playback_possible": self.started and self.status != "completed",
            "elapsed_seconds": self.elapsed_seconds,
            "progress_basis": "player_media_clock",
            "error": self.error,
        }
