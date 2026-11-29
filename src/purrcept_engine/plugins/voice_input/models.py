"""本机收音插件配置与内部数据结构/驱动协议。"""

from __future__ import annotations

from collections.abc import AsyncGenerator, AsyncIterator
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, SecretStr, model_validator

from purrcept_engine.errors import EngineError


class VoiceInputError(EngineError):
    """收音设备、VAD、转写协议或缓冲队列失败。"""


class VoiceInputSettings(BaseModel):
    """本机收音、VAD 分段与 Fun-ASR 转写配置。"""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, allow_inf_nan=False)
    voice_input_id: str = Field(default="voice_input", pattern=r"^[A-Za-z][A-Za-z0-9_]*$")
    label: str = Field(default="本机收音", min_length=1, pattern=r"\S")
    source_name: str = Field(default="本机麦克风", min_length=1, pattern=r"\S")
    vad_model_path: Path = Field(
        default=Path(".purrcept/voice-input/silero_vad.onnx"), strict=False
    )
    asr_api_key: SecretStr = SecretStr("")
    asr_url: str = "wss://dashscope.aliyuncs.com/api-ws/v1/inference"
    asr_model: str = Field(default="fun-asr-realtime", min_length=1)
    workspace_id: str = ""
    speech_threshold: float = Field(default=0.5, gt=0, lt=1)
    pre_roll_ms: int = Field(default=300, ge=100, le=1000)
    start_ms: int = Field(default=96, ge=32, le=500)
    end_ms: int = Field(default=500, ge=200, le=2000)
    min_speech_ms: int = Field(default=160, ge=32, le=1000)
    vad_interrupt_enabled: bool = True
    interrupt_ms: int = Field(default=2000, ge=32, le=10000)
    interrupt_gap_ms: int = Field(default=96, ge=0, le=500)
    asr_timeout_seconds: float = Field(default=10.0, ge=1, le=60)
    max_pending_utterances: int = Field(default=4, ge=1, le=8)
    frame_queue_size: int = Field(default=64, ge=8, le=256)

    @model_validator(mode="after")
    def validate_order(self) -> VoiceInputSettings:
        """校验预卷、起音、打断与静音分段时长约束，以及 ASR 地址协议。"""
        if self.pre_roll_ms < self.start_ms:
            raise ValueError("前置缓存必须覆盖起音确认。")
        if self.interrupt_ms < self.start_ms or self.interrupt_gap_ms >= self.end_ms:
            raise ValueError("持续人声确认与停顿分段顺序无效。")
        if not self.asr_url.startswith("wss://"):
            raise ValueError("ASR 必须使用显式安全 WebSocket 地址。")
        return self


@dataclass(frozen=True, slots=True)
class InputDevice:
    """PortAudio 枚举到的音频输入设备。"""

    device_id: int
    name: str


@dataclass(frozen=True, slots=True)
class CaptureGap:
    """标记前后 PCM 不连续，运行时据此丢弃残句并重置 VAD 状态。"""

    reason: str


class CaptureDriver(Protocol):
    """音频采集驱动协议，按顺序产出 512 样本 16 kHz mono S16 帧或 CaptureGap。"""

    async def devices(self) -> tuple[InputDevice, ...]:
        """枚举可用输入设备。"""
        ...

    def frames(self, device: int | None) -> AsyncGenerator[bytes | CaptureGap]:
        """打开输入流并持续产出 32 ms PCM 帧或丢样标记。"""
        ...

    def resources_released(self) -> bool:
        """返回底层输入设备是否已全部成功释放。"""
        ...


class VoiceDetector(Protocol):
    """单次收音会话独占的 VAD 协议，每帧 32 ms（512 样本）。"""

    def probability(self, pcm: bytes) -> float:
        """返回当前 32 ms PCM 帧的人声概率。"""
        ...


@dataclass(frozen=True, slots=True)
class TranscriptUpdate:
    """流式识别产出的一次句子修订。"""

    sentence_id: str
    text: str
    final: bool


class StreamingTranscriber(Protocol):
    """流式语音识别协议（默认实现为 FunASRTranscriber）。"""

    def transcribe(self, frames: AsyncIterator[bytes]) -> AsyncIterator[TranscriptUpdate]:
        """并发推流 PCM 帧并返回句子修订，收到远端完成后退出。"""
        ...


type InputMode = Literal["asr", "audio"]
