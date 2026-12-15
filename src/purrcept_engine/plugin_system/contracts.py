"""插件配置工厂、声明蓝图、运行端口、身体/音频/字幕接口与生命周期契约。"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field

from purrcept_engine.domain.activities.contracts import ActivityDefinition
from purrcept_engine.domain.audio import AudioPort
from purrcept_engine.domain.context.home_note import HomeSnapshot
from purrcept_engine.domain.evidence.models import EvidencePage, EvidenceSnapshot
from purrcept_engine.domain.execution.catalog import (
    CapabilityDeclaration,
    Catalog,
    ObjectDeclaration,
)
from purrcept_engine.domain.execution.models import CallRecord
from purrcept_engine.domain.execution.providers import (
    CallContext,
    CallOutcome,
    CapabilityImplementation,
)
from purrcept_engine.domain.health import ComponentHealth
from purrcept_engine.domain.inputs.models import (
    Admission,
    InputRecord,
    InputSource,
    InputSubmission,
    MediaAsset,
)
from purrcept_engine.domain.notebook.contracts import (
    BackgroundModels,
    ModelRequirement,
    NotebookRequirement,
    NotebookStore,
)
from purrcept_engine.domain.notebook.segments import NoteSegment, SegmentHit
from purrcept_engine.domain.phone.contracts import PhoneStore
from purrcept_engine.domain.stickers import StickerLibrary
from purrcept_engine.domain.subject.expression import ExpressionSink
from purrcept_engine.domain.subject.models import InputProcessing
from purrcept_engine.domain.time.ports import TimePort
from purrcept_engine.plugin_system.panels import DevicePanel, PhonePairing
from purrcept_engine.values import JsonObject


class BodyIntent(BaseModel):
    """音频与 Live2D 共用的身体情绪、注视与手势语义意图。"""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    valence: float | None = Field(default=None, ge=-1, le=1, allow_inf_nan=False)
    arousal: float | None = Field(default=None, ge=0, le=1, allow_inf_nan=False)
    tension: float | None = Field(default=None, ge=0, le=1, allow_inf_nan=False)
    gaze_x: float | None = Field(default=None, ge=-1, le=1, allow_inf_nan=False)
    gaze_y: float | None = Field(default=None, ge=-1, le=1, allow_inf_nan=False)
    gesture: Literal["none", "nod", "shake", "tilt"] | None = None
    effort: float | None = Field(default=None, ge=0, le=1, allow_inf_nan=False)
    delivery: Literal["neutral", "explain", "question", "deny", "emphasize"] | None = None


@dataclass(frozen=True, slots=True)
class SpeechCaption:
    """正在实际播放的语音台词与媒体进度快照。"""

    playback_id: str
    text: str
    elapsed_seconds: float


class BodyPort(Protocol):
    """由 Live2D 等身体插件提供、供音频运行时在播音期间调用的同步联动端口。"""

    def playback_started(
        self, playback_id: str, intent: BodyIntent | None, deadline: float
    ) -> JsonObject: ...

    def playback_progress(
        self, playback_id: str, elapsed_seconds: float, energy: float
    ) -> None: ...

    def playback_pcm(
        self, playback_id: str, sample_rate: int, sample_offset: int, pcm: bytes
    ) -> None: ...

    def playback_finished(self, playback_id: str) -> JsonObject: ...


class AudioOutputPort(Protocol):
    """由音频插件提供给宿主和收音打断使用的受限控制端口。"""

    def bind_body(self, body: BodyPort | None) -> None: ...

    async def interrupt(self, context: CallContext) -> CallOutcome: ...

    def snapshot(self) -> JsonObject: ...


class InputPort(Protocol):
    """宿主借给输入插件的刺激接管与状态查询端口。"""

    async def submit(self, submission: InputSubmission) -> Admission: ...

    async def query_input(self, input_id: str) -> InputRecord | None: ...

    async def query_processing(self, input_id: str) -> InputProcessing | None: ...


class NativeInputPort(Protocol):
    """按原生平台事件身份查询首次接管记录的只读端口。"""

    async def query_native_input(self, source: InputSource) -> InputRecord | None: ...


class EvidencePort(Protocol):
    """插件借用的原文快照、分页续读与同库媒体查询端口。"""

    @property
    def page_chars(self) -> int: ...

    async def record_document(self, snapshot: EvidenceSnapshot) -> EvidenceSnapshot: ...

    async def read_slice(self, reference: str) -> EvidencePage: ...

    async def capture(
        self, snapshot: EvidenceSnapshot, assets: tuple[MediaAsset, ...]
    ) -> EvidenceSnapshot: ...

    async def get_media(self, media_id: str) -> bytes | None: ...

    async def put_evidence(self, snapshot: EvidenceSnapshot) -> EvidenceSnapshot: ...

    async def read_evidence(
        self,
        evidence_id: str,
        *,
        level: str = "evidence",
        cursor: str | None = None,
        max_chars: int = 8000,
        version: int | None = None,
    ) -> EvidencePage: ...

    async def read_evidence_cursor(self, cursor: str, *, max_chars: int = 8000) -> EvidencePage: ...


class LateResultPort(Protocol):
    """插件为先前处于 unknown 状态的调用追加迟到真实回执的端口。"""

    async def record(self, context: CallContext, outcome: CallOutcome) -> CallRecord: ...


@dataclass(frozen=True, slots=True)
class PluginPorts:
    """宿主在插件 build 阶段显式注入的受限端口集合。"""

    inputs: InputPort
    snapshot: Callable[[], JsonObject]
    evidence: EvidencePort | None = None
    time: TimePort | None = None
    late_results: LateResultPort | None = None
    audio: AudioPort | None = None
    native_audio_enabled: bool = False
    native_inputs: NativeInputPort | None = None
    captions: Callable[[], tuple[SpeechCaption, ...]] | None = None
    background_models: BackgroundModels = MappingProxyType({})
    notebook: NotebookStore | None = None
    phone: PhoneStore | None = None
    subject_name: str | None = None
    stickers: StickerLibrary | None = None
    catalog: Catalog | None = None


@dataclass(frozen=True, slots=True)
class PluginRuntime:
    """插件 build 返回的运行期能力绑定、生命周期钩子与可选扩展端口。"""

    capabilities: tuple[CapabilityImplementation, ...]
    start: Callable[[], Awaitable[None]] | None = None
    stop_inputs: Callable[[], Awaitable[None]] | None = None
    close: Callable[[], Awaitable[None]] | None = None
    snapshot: Callable[[], JsonObject] | None = None
    prepare_request: Callable[[], Awaitable[JsonObject]] | None = None
    panel: DevicePanel | None = None
    phone_pairing: PhonePairing | None = None
    audio_output: AudioOutputPort | None = None
    body: BodyPort | None = None
    resources_released: Callable[[], bool] | None = None
    caption: Callable[[], SpeechCaption | None] | None = None
    expression_sink: ExpressionSink | None = None
    start_background: Callable[[], Awaitable[None]] | None = None
    health: ComponentHealth | None = None
    load_home: Callable[[], Awaitable[HomeSnapshot | None]] | None = None
    read_segment: Callable[[str], Awaitable[NoteSegment | None]] | None = None
    read_document: Callable[[str], Awaitable[tuple[str, str] | None]] | None = None
    search_segments: Callable[[str, int], Awaitable[tuple[SegmentHit, ...]]] | None = None
    search_segment_batches: (
        Callable[[tuple[str, ...], int], Awaitable[tuple[tuple[SegmentHit, ...], ...]]] | None
    ) = None


@dataclass(frozen=True, slots=True)
class PluginBlueprint:
    """配置校验阶段产出的纯插件声明与异步 build 工厂函数。"""

    objects: tuple[ObjectDeclaration, ...]
    capabilities: tuple[CapabilityDeclaration[BaseModel], ...]
    build: Callable[[PluginPorts], Awaitable[PluginRuntime]]
    required_modules: tuple[str, ...] = ()
    activities: tuple[ActivityDefinition, ...] = ()
    model_requirements: tuple[ModelRequirement, ...] = ()
    notebook: NotebookRequirement | None = None


@dataclass(frozen=True, slots=True)
class PluginFactory:
    """将原始插件配置与基准目录解析为 PluginBlueprint 的纯工厂入口。"""

    prepare: Callable[[str, object, Path], PluginBlueprint]


def typed_factory[Settings: BaseModel](
    settings_type: type[Settings],
    declare: Callable[[str, Settings, Path], PluginBlueprint],
) -> PluginFactory:
    """用 Pydantic 配置模型包装插件声明函数，生成类型安全的 PluginFactory。"""

    def prepare(instance_id: str, raw: object, base_dir: Path) -> PluginBlueprint:
        settings = settings_type.model_validate(raw)
        return declare(instance_id, settings, base_dir)

    return PluginFactory(prepare)
