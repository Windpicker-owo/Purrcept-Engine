"""Phone 插件使用的同库手机账本存储契约。"""

from typing import Protocol

from purrcept_engine.domain.inputs.models import MediaAsset
from purrcept_engine.values import JsonObject


class PhoneStore(Protocol):
    """按插件实例与设备隔离的手机配对、事件流、附件与进度存储端口。"""

    async def begin_command(self, identity: str, intent: JsonObject) -> bool:
        """持久登记派发意图；已存在时返回 False。"""
        ...

    async def complete_command(self, identity: str, result: JsonObject) -> JsonObject:
        """保存设备回执并返回原始派发记录。"""
        ...

    async def commands(self, *, identity: str | None = None) -> list[JsonObject]:
        """读取指定派发记录或最多 100 条未决命令。"""
        ...

    async def recover_inputs(self, device_id: str) -> int:
        """从已接管原文修复最多 100 条缺失的手机聊天索引。"""
        ...

    async def put_media(self, device_id: str, content: bytes, media_type: str) -> str:
        """保存设备上传附件并返回媒体 ID。"""
        ...

    async def media(self, device_id: str, media_id: str) -> MediaAsset | None:
        """读取本设备附件或当前 Bot 头像。"""
        ...

    async def set_avatar(self, media_id: str | None) -> JsonObject:
        """设置 Bot 头像（None 表示恢复默认），返回已提交的头像版本。"""
        ...

    async def avatar(self) -> JsonObject | None:
        """读取当前 Bot 头像版本。"""
        ...

    async def pair(self, device_id: str, name: str, token_hash: str) -> None:
        """绑定设备并保存凭据摘要；更换设备前须先撤销。"""
        ...

    async def authenticate(self, token_hash: str) -> str | None:
        """根据凭据摘要校验已配对设备 ID。"""
        ...

    async def revoke(self) -> None:
        """撤销当前手机配对。"""
        ...

    async def append(self, device_id: str, identity: str, event: JsonObject) -> JsonObject:
        """按 identity 幂等追加事件，返回带持久 seq 的记录。"""
        ...

    async def events(self, device_id: str, after: int, limit: int = 100) -> list[JsonObject]:
        """按持久 seq 升序读取增量事件。"""
        ...

    async def acknowledge(self, device_id: str, through: int) -> None:
        """单调推进手机端已确认落盘的事件序号。"""
        ...

    async def device(self) -> JsonObject:
        """返回当前设备状态与已确认游标（不含凭据摘要）。"""
        ...

    async def progress(self, device_id: str) -> JsonObject:
        """查询本设备最近消息的处理阶段与当前前台活动摘要。"""
        ...
