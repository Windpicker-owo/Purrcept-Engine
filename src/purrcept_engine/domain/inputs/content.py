"""输入内容的图文/音频有序布局定义，用于在不复制媒体字节的前提下保留块顺序。"""

from dataclasses import dataclass

from purrcept_core.models import TextBlock

from purrcept_engine.values import JsonObject, JsonValue

PRESENTATION_KEY = "engine.input_presentation"


@dataclass(frozen=True, slots=True)
class InputMediaIndex:
    """有序内容布局中对同次提交附件列表的位置引用。"""

    index: int
    alt_text: str | None = None

    def __post_init__(self) -> None:
        if type(self.index) is not int or self.index < 0:
            raise ValueError("输入媒体索引必须是非负整数。")
        if self.alt_text is not None and (
            not isinstance(self.alt_text, str) or not self.alt_text.strip()
        ):
            raise ValueError("输入媒体说明必须是非空字符串或 None。")


@dataclass(frozen=True, slots=True)
class InputPresentation:
    """接入方冻结的来源分组标识与文字/媒体交错序列。"""

    source: str
    blocks: tuple[TextBlock | InputMediaIndex, ...]

    def __post_init__(self) -> None:
        if (
            not isinstance(self.source, str)
            or not self.source.strip()
            or any(char in self.source for char in "\r\n")
        ):
            raise ValueError("输入展示来源必须是非空单行标识。")
        if (
            not isinstance(self.blocks, tuple)
            or not self.blocks
            or any(not isinstance(block, (TextBlock, InputMediaIndex)) for block in self.blocks)
        ):
            raise ValueError("输入展示必须是非空的文字块与媒体位置元组。")

    def to_json(self) -> JsonObject:
        """序列化为仅含文字与附件索引的 JSON 对象。"""
        blocks: list[JsonValue] = []
        for block in self.blocks:
            if isinstance(block, TextBlock):
                blocks.append({"type": "text", "text": block.text})
            else:
                blocks.append({"type": "media", "index": block.index, "alt_text": block.alt_text})
        return {"source": self.source, "blocks": blocks}

    @classmethod
    def from_json(cls, value: JsonValue) -> "InputPresentation":
        """从持久化 JSON 恢复内容布局，字段或块类型异常时抛出 ValueError。"""
        if not isinstance(value, dict) or set(value) != {"source", "blocks"}:
            raise ValueError("输入展示字段不符合契约。")
        source, raw_blocks = value["source"], value["blocks"]
        if not isinstance(source, str) or not isinstance(raw_blocks, list):
            raise ValueError("输入展示来源和内容列表无效。")
        blocks: list[TextBlock | InputMediaIndex] = []
        for block in raw_blocks:
            if not isinstance(block, dict):
                raise ValueError("输入展示块必须是对象。")
            if block.get("type") == "text" and set(block) == {"type", "text"}:
                text = block["text"]
                if not isinstance(text, str):
                    raise ValueError("输入文字块必须保留字符串原文。")
                blocks.append(TextBlock(text))
            elif block.get("type") == "media" and set(block) == {"type", "index", "alt_text"}:
                index, alt_text = block["index"], block["alt_text"]
                if isinstance(index, bool) or not isinstance(index, int):
                    raise ValueError("输入媒体索引必须是整数。")
                if alt_text is not None and not isinstance(alt_text, str):
                    raise ValueError("输入媒体说明无效。")
                blocks.append(InputMediaIndex(index, alt_text))
            else:
                raise ValueError("输入展示块的种类或字段不符合契约。")
        return cls(source, tuple(blocks))
