"""插件向本地 WebUI 暴露的快捷控制、缓存预览帧与手机配对端口。"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Literal

from purrcept_engine.values import JsonObject, decode_object


@dataclass(frozen=True, slots=True)
class PanelControl:
    """面板快捷操作，可绑定能力或仅供用户切换本地权限的同步回调。

    仅面板回调不进入模型目录，宿主完成去重和版本校验后在事件循环内调用。
    回调只能修改当前插件内存里的授权状态，不得接受参数或执行设备操作。
    """

    key: str
    title: str
    capability_id: str | None
    arguments_json: str = "{}"
    fields: tuple[str, ...] = ()
    local: Callable[[], None] | None = None

    def arguments(self, supplied: JsonObject) -> JsonObject:
        """校验并合并页面提供的允许字段与固定参数。"""
        fixed = decode_object(self.arguments_json.encode("utf-8"))
        if any(name not in self.fields or name in fixed for name in supplied):
            raise ValueError("快捷控制不接受这些参数。")
        return fixed | supplied


@dataclass(frozen=True, slots=True)
class PreviewFrame:
    """从设备缓存中只读借出的最新预览帧字节与时间戳。"""

    data: bytes
    media_type: str
    captured_at: float


@dataclass(frozen=True, slots=True)
class DevicePanel:
    """插件提供的面板快捷控制清单、状态修订号与可选预览入口。"""

    kind: Literal["computer", "qq", "voice_input", "audio", "live2d", "phone"]
    controls: tuple[PanelControl, ...]
    revision: Callable[[], str]
    preview: Callable[[], PreviewFrame | None] | None = None


@dataclass(frozen=True, slots=True)
class PhonePairing:
    """Phone 插件向本地 WebUI 提供的配对窗口读取、开启与换绑端口。"""

    read: Callable[[], Awaitable[JsonObject]]
    open: Callable[[], Awaitable[JsonObject]]
    replace: Callable[[str], Awaitable[JsonObject]]


type PairingOperation = Literal["read", "open", "replace"]
