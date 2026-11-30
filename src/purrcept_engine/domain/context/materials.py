"""按来源分组与目标模型支持类型组装刺激消息及原生媒体内容块。"""

from collections.abc import Awaitable, Callable
from dataclasses import replace
from typing import Protocol

from purrcept_core.models import (
    AudioBlock,
    AudioBytes,
    ContentBlock,
    ImageBlock,
    ImageBytes,
    Message,
    MessageRole,
    PromptTemplate,
    RenderPolicy,
    TextBlock,
)

from purrcept_engine.domain.inputs.content import InputMediaIndex, InputPresentation
from purrcept_engine.domain.inputs.models import InputRecord, MediaReference
from purrcept_engine.domain.model_requests.models import ContentKind, validate_supported_contents
from purrcept_engine.errors import EngineError, StorageError
from purrcept_engine.serialization import render_yaml
from purrcept_engine.values import JsonObject

_VERBATIM = RenderPolicy(str)

INPUT_BATCH_PROMPT = PromptTemplate(
    "context.input_batch",
    "以下为本批已接管的最新刺激（按来源分组）：",
)
INPUT_SOURCE_PROMPT = PromptTemplate(
    "context.input_source",
    "===来自 {source} 的最新刺激===",
    policies={"source": _VERBATIM},
)
INPUT_EVIDENCE_PROMPT = PromptTemplate(
    "context.input_evidence",
    "输入证据：{input_id}\n"
    "来源发生时间 occurred_at：{occurred_at}\n"
    "宿主接收时间 received_at：{received_at}\n"
    "时间含日期与时区；来源时间由提供方报告，跨来源分组及历史呈现位置不代表实际先后。",
    policies={"input_id": _VERBATIM, "occurred_at": _VERBATIM, "received_at": _VERBATIM},
)
MEDIA_REFERENCE_PROMPT = PromptTemplate(
    "context.media_reference",
    "{reason}\n{reference}",
    policies={"reason": _VERBATIM, "reference": _VERBATIM},
)
MISSING_MATERIALS_PROMPT = PromptTemplate(
    "context.missing_materials",
    "材料缺口：\n{items}",
    policies={"items": _VERBATIM},
)

type InputMediaResolver = Callable[
    [tuple[MediaReference, ...]], Awaitable[tuple[ContentBlock, ...]]
]


class MediaStore(Protocol):
    """按内容摘要读取媒体字节的只读存储端口。"""

    async def get_media(self, media_id: str) -> bytes | None: ...


class UnsupportedMaterial(EngineError):
    """当前原生模型材料路径不支持该媒体类型。"""


async def media_blocks(
    store: MediaStore, media: tuple[MediaReference, ...]
) -> tuple[ContentBlock, ...]:
    """按顺序从存储展开媒体引用为 Core 图片/音频内容块（SVG 返回引用文本）。"""
    blocks: list[ContentBlock] = []
    for reference in media:
        content = await store.get_media(reference.media_id)
        if content is None:
            raise StorageError("原生媒体引用不存在的 BLOB。", code="invalid_record")
        if len(content) != reference.byte_length:
            raise StorageError("原生媒体长度与引用不符。", code="invalid_record")
        if reference.media_type in ("image/png", "image/jpeg", "image/webp", "image/gif"):
            blocks.append(ImageBlock(ImageBytes(content, reference.media_type)))
        elif reference.media_type in ("audio/wav", "audio/mpeg", "audio/mp3"):
            media_type = (
                "audio/mpeg" if reference.media_type == "audio/mp3" else reference.media_type
            )
            blocks.append(AudioBlock(AudioBytes(content, media_type)))
        elif reference.media_type in ("video/mp4", "video/webm"):
            blocks.append(ImageBlock(ImageBytes(content, reference.media_type)))
        elif reference.media_type == "image/svg+xml":
            blocks.append(_media_reference(reference, None, reason="SVG 矢量图可作为文件获取。"))
        else:
            raise UnsupportedMaterial(f"当前原生材料路径不支持媒体类型 {reference.media_type}。")
    return tuple(blocks)


def _media_kind(reference: MediaReference) -> ContentKind | None:
    category = reference.media_type.partition("/")[0]
    if category in ("image", "audio", "video"):
        return category
    return None


def _media_reference(reference: MediaReference, alt_text: str | None, *, reason: str) -> TextBlock:
    fields: JsonObject = {
        "media_id": reference.media_id,
        "media_type": reference.media_type,
        "byte_length": reference.byte_length,
    }
    if reference.name is not None:
        fields["name"] = reference.name
    if alt_text is not None:
        fields["alt_text"] = alt_text
    return TextBlock(
        MEDIA_REFERENCE_PROMPT.render({"reason": reason, "reference": render_yaml(fields)})
    )


async def _record_content(
    record: InputRecord,
    presentation: InputPresentation | None,
    media: InputMediaResolver,
    *,
    media_as_references: bool,
    supports_contents: tuple[ContentKind, ...],
) -> tuple[ContentBlock, ...]:
    layout = (
        presentation.blocks
        if presentation is not None
        else (
            TextBlock(record.text),
            *(InputMediaIndex(index) for index in range(len(record.media))),
        )
    )
    indices = {block.index for block in layout if isinstance(block, InputMediaIndex)}
    if indices != set(range(len(record.media))):
        raise StorageError("输入内容布局与已接管附件不一致。", code="invalid_record")
    selected = tuple(
        index
        for index, reference in enumerate(record.media)
        if not media_as_references and _media_kind(reference) in supports_contents
    )
    native: dict[int, ContentBlock] = {}
    if selected:
        resolved = await media(tuple(record.media[index] for index in selected))
        if len(resolved) != len(selected):
            raise StorageError("原生媒体端口没有返回完整附件序列。", code="invalid_record")
        native = dict(zip(selected, resolved, strict=True))
    blocks: list[ContentBlock] = []
    for block in layout:
        if isinstance(block, TextBlock):
            blocks.append(block)
            continue
        reference = record.media[block.index]
        if media_as_references or block.index not in native:
            reason = (
                "仅提供引用，未展开像素或音频："
                if media_as_references
                else "当前模型输入通道不支持此媒体，未交付原件；以下仅为引用与提供方说明："
            )
            blocks.append(_media_reference(reference, block.alt_text, reason=reason))
        else:
            original = native[block.index]
            if not isinstance(original, (ImageBlock, AudioBlock)):
                raise UnsupportedMaterial("input.unsupported_native_content")
            if isinstance(original, ImageBlock):
                kind = (
                    "video"
                    if isinstance(original.source, ImageBytes)
                    and original.source.media_type.startswith("video/")
                    else "image"
                )
            else:
                kind = "audio"
            if kind != _media_kind(reference):
                raise StorageError(
                    "原生媒体端口返回的类型与附件引用不一致。", code="invalid_record"
                )
            blocks.append(replace(original, alt_text=block.alt_text))
    if record.context.missing_materials:
        blocks.append(
            TextBlock(
                MISSING_MATERIALS_PROMPT.render(
                    {"items": "\n".join(record.context.missing_materials)}
                )
            )
        )
    return tuple(blocks)


async def input_blocks(
    records: tuple[InputRecord, ...],
    *,
    media: InputMediaResolver,
    media_as_references: bool = False,
    supports_contents: tuple[ContentKind, ...] = ("text",),
) -> tuple[ContentBlock, ...]:
    """按来源分组组装输入批次内容块，模型不支持的媒体在原位置替换为文本引用。"""
    if not records:
        raise ValueError("前台输入批次不能为空。")
    validate_supported_contents(supports_contents)
    groups: dict[tuple[str, str, str], list[tuple[InputRecord, InputPresentation | None]]] = {}
    for record in records:
        presentation = record.context.presentation
        source = record.source.adapter_id if presentation is None else presentation.source
        source = source.replace("\r", "\\r").replace("\n", "\\n")
        key = (source, record.source.adapter_id, record.source.account_id)
        groups.setdefault(key, []).append((record, presentation))

    blocks: list[ContentBlock] = [TextBlock(INPUT_BATCH_PROMPT.render())]
    for (source, _, _), entries in groups.items():
        blocks.append(TextBlock(INPUT_SOURCE_PROMPT.render({"source": source})))
        for record, presentation in entries:
            blocks.append(
                TextBlock(
                    INPUT_EVIDENCE_PROMPT.render(
                        {
                            "input_id": record.input_id,
                            "occurred_at": record.occurred_at.isoformat(),
                            "received_at": record.received_at.isoformat(),
                        }
                    )
                )
            )
            blocks.extend(
                await _record_content(
                    record,
                    presentation,
                    media,
                    media_as_references=media_as_references,
                    supports_contents=supports_contents,
                )
            )
    return tuple(blocks)


async def input_message(
    store: MediaStore,
    records: tuple[InputRecord, ...],
    *,
    media_as_references: bool = False,
    supports_contents: tuple[ContentKind, ...] = ("text",),
) -> Message:
    """将按来源分组的刺激内容块封装为 Core USER 消息，并附加 input_id 证据元数据。"""

    async def native(references: tuple[MediaReference, ...]) -> tuple[ContentBlock, ...]:
        return await media_blocks(store, references)

    blocks = await input_blocks(
        records,
        media=native,
        media_as_references=media_as_references,
        supports_contents=supports_contents,
    )
    return Message(
        MessageRole.USER,
        blocks,
        metadata={"evidence": tuple(record.input_id for record in records)},
    )
