"""外部输入的来源标识、原文、媒体附件与接管记录模型。"""

from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Literal

from purrcept_core.models import AudioBlock, AudioBytes, ImageBlock, ImageBytes, TextBlock

from purrcept_engine.domain.inputs.content import (
    PRESENTATION_KEY,
    InputMediaIndex,
    InputPresentation,
)
from purrcept_engine.values import decode_object, encode_json

type InputBlock = TextBlock | ImageBlock | AudioBlock


def _nonempty(value: object, field: str) -> None:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} 必须是非空字符串。")


def _optional_text(value: str | None, field: str) -> None:
    if value is not None:
        _nonempty(value, field)


def _aware(value: datetime, field: str) -> None:
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ValueError(f"{field} 必须是带时区的时间。")


@dataclass(frozen=True, slots=True)
class InputSource:
    """外部输入的来源标识，用于按通道与原生事件 ID 去重及通用回复链定位。"""

    adapter_id: str
    account_id: str
    conversation_id: str
    event_kind: str
    native_event_id: str | None = None
    sender_id: str | None = None
    display_name: str | None = None
    reply_to_native_event_id: str | None = None

    def __post_init__(self) -> None:
        _nonempty(self.adapter_id, "adapter_id")
        _nonempty(self.account_id, "account_id")
        _nonempty(self.conversation_id, "conversation_id")
        _nonempty(self.event_kind, "event_kind")
        _optional_text(self.native_event_id, "native_event_id")
        _optional_text(self.sender_id, "sender_id")
        _optional_text(self.display_name, "display_name")
        _optional_text(self.reply_to_native_event_id, "reply_to_native_event_id")


@dataclass(frozen=True, slots=True)
class MediaAsset:
    """随输入或能力传入的完整媒体字节与 MIME 类型。"""

    content: bytes
    media_type: str
    name: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.content, bytes):
            raise ValueError("content 必须是不可变 bytes。")
        _nonempty(self.media_type, "media_type")
        _optional_text(self.name, "name")


@dataclass(frozen=True, slots=True)
class InputContext:
    """接入层提供的扩展元信息与调度信号（最低唤醒、抢占代次、起音打断与缺失材料说明）。"""

    details_json: str = "{}"
    minimum_wake: bool = False
    interrupt_generation: bool = False
    speech_started: bool = False
    missing_materials: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.details_json, str):
            raise ValueError("details_json 必须是 JSON 对象文本。")
        details = decode_object(self.details_json.encode("utf-8"))
        if not isinstance(details, dict):
            raise ValueError("details_json 必须是 JSON 对象文本。")
        for value in (self.minimum_wake, self.interrupt_generation, self.speech_started):
            if type(value) is not bool:
                raise ValueError("程序输入信号必须是 bool。")
        if not isinstance(self.missing_materials, tuple):
            raise ValueError("missing_materials 必须是不可变缺口说明元组。")
        for reason in self.missing_materials:
            _nonempty(reason, "missing_materials")
        if PRESENTATION_KEY in details:
            InputPresentation.from_json(details[PRESENTATION_KEY])
        object.__setattr__(self, "details_json", encode_json(details).decode("utf-8"))

    @property
    def presentation(self) -> InputPresentation | None:
        """读取已冻结的内容展示布局；未提供时返回 None。"""
        details = decode_object(self.details_json.encode("utf-8"))
        if PRESENTATION_KEY not in details:
            return None
        return InputPresentation.from_json(details[PRESENTATION_KEY])


@dataclass(frozen=True, slots=True)
class InputSubmission:
    """一次待接管的外部输入提交包，包含来源、原文、带时区时间、媒体与上下文信号。"""

    source: InputSource
    text: str
    occurred_at: datetime
    received_at: datetime
    media: tuple[MediaAsset, ...] = ()
    context: InputContext = InputContext()

    def __post_init__(self) -> None:
        if not isinstance(self.source, InputSource):
            raise ValueError("source 必须是 InputSource。")
        if not isinstance(self.context, InputContext):
            raise ValueError("context 必须是 InputContext。")
        if not isinstance(self.text, str):
            raise ValueError("text 必须是字符串。")
        _aware(self.occurred_at, "occurred_at")
        _aware(self.received_at, "received_at")
        if not isinstance(self.media, tuple) or any(
            not isinstance(asset, MediaAsset) for asset in self.media
        ):
            raise ValueError("media 必须是 MediaAsset 元组。")
        presentation = self.context.presentation
        if presentation is not None:
            indices = {
                block.index for block in presentation.blocks if isinstance(block, InputMediaIndex)
            }
            if indices != set(range(len(self.media))):
                raise ValueError("输入展示必须准确引用本次提交的全部附件。")

    def with_content(self, source: str, blocks: Sequence[InputBlock]) -> "InputSubmission":
        """将有序文字/图片/音频块冻结为展示布局，并把原生字节并入 media 元组。"""
        if not isinstance(blocks, (tuple, list)) or not blocks:
            raise ValueError("输入内容必须是非空的块序列。")
        assets = list(self.media)
        layout: list[TextBlock | InputMediaIndex] = []
        used: set[int] = set()
        for block in blocks:
            if isinstance(block, TextBlock):
                layout.append(block)
                continue
            if not isinstance(block, (ImageBlock, AudioBlock)) or not isinstance(
                block.source, (ImageBytes, AudioBytes)
            ):
                raise ValueError("输入只接受文字与已取得原生字节的图片/音频块。")
            native = block.source
            if isinstance(block, ImageBlock) and native.media_type not in (
                "image/png",
                "image/jpeg",
                "image/webp",
                "image/gif",
            ):
                raise ValueError("图片输入必须使用可原生交付的图片媒体类型。")
            matches = [
                index
                for index, asset in enumerate(assets)
                if asset.content == native.data and asset.media_type == native.media_type
            ]
            unused = [index for index in matches if index not in used]
            if unused:
                index = unused[0]
            elif matches:
                index = matches[0]
            else:
                index = len(assets)
                assets.append(MediaAsset(native.data, native.media_type))
            used.add(index)
            layout.append(InputMediaIndex(index, block.alt_text))
        presentation = InputPresentation(source, tuple(layout))
        details = decode_object(self.context.details_json.encode("utf-8"))
        details[PRESENTATION_KEY] = presentation.to_json()
        context = replace(self.context, details_json=encode_json(details).decode("utf-8"))
        return replace(self, media=tuple(assets), context=context)


@dataclass(frozen=True, slots=True)
class MediaReference:
    """已入库媒体的内容摘要与引用元信息。"""

    media_id: str
    media_type: str
    byte_length: int
    name: str | None = None


@dataclass(frozen=True, slots=True)
class Admission:
    """输入提交落库后的确认凭证；重复原生事件返回首次 input_id 并标记 duplicate=True。"""

    input_id: str
    duplicate: bool
    disposition: str = "accepted"


@dataclass(frozen=True, slots=True)
class InputRecord:
    """已接管输入的持久化查询快照。"""

    input_id: str
    source: InputSource
    text: str
    occurred_at: datetime
    received_at: datetime
    media: tuple[MediaReference, ...]
    state: Literal["pending", "processed"]
    logical_bytes: int
    context: InputContext = InputContext()
