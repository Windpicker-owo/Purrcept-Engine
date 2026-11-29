"""跨通道通用贴纸记录与共享贴纸库契约。"""

from dataclasses import dataclass
from typing import Protocol

from purrcept_engine.domain.inputs.models import MediaAsset
from purrcept_engine.values import JsonObject


class StickerError(ValueError):
    """贴纸不存在、标签冲突或图片无效。"""


@dataclass(frozen=True, slots=True)
class StickerRecord:
    """跨通道贴纸记录；digest 为图片内容 MD5，供平台适配器匹配。"""

    sticker_id: str
    tag: str
    media_id: str
    media_type: str
    digest: str
    created_at: str

    def value(self) -> JsonObject:
        """导出可供检索、发送和预览的元数据（不含图片字节）。"""
        return {
            "sticker_id": self.sticker_id,
            "tag": self.tag,
            "media_id": self.media_id,
            "media_type": self.media_type,
            "created_at": self.created_at,
        }


class StickerLibrary(Protocol):
    """宿主注入给通用能力与聊天插件的共享贴纸库接口。"""

    async def save(self, media_id: str, *, tag: str) -> StickerRecord:
        """收藏宿主媒体库中已有的图片。"""
        ...

    async def save_image(self, asset: MediaAsset, *, tag: str) -> StickerRecord:
        """原子导入图片字节并保存为贴纸收藏。"""
        ...

    async def list(self) -> tuple[StickerRecord, ...]:
        """按创建顺序列出所有贴纸元数据。"""
        ...

    async def read(
        self, *, sticker_id: str = "", tag: str = "", media_id: str = ""
    ) -> tuple[StickerRecord, MediaAsset]:
        """按 sticker_id、media_id、tag 优先级读取贴纸记录与完整图片。"""
        ...

    async def delete(self, sticker_id: str) -> None:
        """删除指定 sticker_id 的贴纸收藏。"""
        ...
