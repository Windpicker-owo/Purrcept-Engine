"""将 Cua 原生窗口和控件投影为有界回执。原生 token、PID 与坐标变换由宿主持有。

一次观察产生一个新快照，引用仅在本次连接的最新快照内有效。密码控件既不
返回正文也不签发引用。导出限长字段，不把整棵原生树或图片编码写入行动 JSON。
"""

from __future__ import annotations

import ctypes
import sys
import time
from dataclasses import dataclass, field
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field

from purrcept_engine.plugin_system import CapabilityInputError
from purrcept_engine.values import JsonObject


class Bounds(BaseModel):
    x: float
    y: float
    width: float
    height: float


class NativeWindow(BaseModel):
    model_config = ConfigDict(strict=True)
    pid: int | None = None
    window_id: int
    app_name: str = ""
    title: str = ""
    bounds: Bounds | None = None
    minimized: bool | None = None

    @property
    def target(self) -> JsonObject:
        """只用窗口清单已经给出的身份定位，拒绝进程级模糊寻址。"""
        if not self.pid or self.window_id <= 0:
            raise CapabilityInputError("窗口缺少有效身份。")
        return {"pid": self.pid, "window_id": self.window_id}

    def matches(self, other: NativeWindow) -> bool:
        """应用名、进程或原生窗口变化都需要重新枚举。"""
        return (self.pid, self.window_id, self.app_name) == (
            other.pid,
            other.window_id,
            other.app_name,
        )


class WindowList(BaseModel):
    windows: list[NativeWindow]


class Element(BaseModel):
    role: str
    frame: dict[str, float] | None = None
    element_token: str | None = None
    label: str | None = None
    value: str | None = None
    selected: bool | None = None
    enabled: bool | None = None
    is_password: bool | None = None
    in_web_content: bool | None = None
    actions: list[str] | None = None
    depth: int = 0


class WindowState(BaseModel):
    model_config = ConfigDict(strict=True)
    pid: int
    window_id: int
    window_title: str | None = None
    elements: list[Element] = Field(default_factory=list[Element])
    ui_tree_revision: int | None = None
    capture_id: str | None = None
    window_bounds: Bounds | None = None
    screenshot_width: int | None = None
    screenshot_height: int | None = None
    screenshot_frame_valid: bool | None = None
    truncated: bool = False
    degraded: bool = False


class _LastInput(ctypes.Structure):
    _fields_ = [("size", ctypes.c_uint32), ("tick", ctypes.c_uint32)]
    tick: int


def last_input() -> int | None:
    """Windows 只读取输入时刻，不监听按键内容。无法确定时拒绝前台输入。"""
    if sys.platform != "win32":
        return None
    info = _LastInput(ctypes.sizeof(_LastInput), 0)
    if not ctypes.windll.user32.GetLastInputInfo(ctypes.byref(info)):
        return None
    return info.tick


def user_intervened(window_id: int, tick: int | None, foreground: bool) -> bool:
    """前台动作遇到新输入时暂停，后台只在用户切回目标窗口操作时让出控制权。"""
    if sys.platform != "win32":
        return False
    if not foreground:
        current = ctypes.windll.user32.GetForegroundWindow
        current.restype = ctypes.c_void_p
        if current() != window_id:
            return False
    return tick is None or last_input() != tick


@dataclass(slots=True)
class View:
    """保留本轮有效引用，宿主刷新、撤销或尝试输入时整体作废。"""

    window_id: str
    window: NativeWindow
    state: WindowState
    input_tick: int | None
    started: float
    has_image: bool
    input_generation: int
    identity: str = field(default_factory=lambda: "s" + uuid4().hex[:16])
    refs: dict[str, Element] = field(default_factory=dict[str, Element])

    def describe(self) -> JsonObject:
        """只投影界面数据，短引用映射不随 provider 私有字段变化。"""
        result: JsonObject = {
            "window_id": self.window_id,
            "snapshot_id": self.identity,
            "title": (self.state.window_title or self.window.title)[:256],
            "truncated": self.state.truncated,
            "degraded": self.state.degraded,
        }
        if self.has_image:
            result.update(width=self.state.screenshot_width, height=self.state.screenshot_height)
        elements: list[JsonObject] = []
        for index, item in enumerate(self.state.elements[:250]):
            row: JsonObject = {"role": item.role[:64], "depth": item.depth}
            if item.is_password:
                row["protected"] = True
            else:
                if item.label:
                    row["label"] = item.label[:160]
                if item.value is not None and item.value != item.label:
                    row["value"] = item.value[:240]
                if item.in_web_content is not None:
                    row["in_web_content"] = item.in_web_content
                if item.actions:
                    row["actions"] = [action[:32] for action in item.actions[:6]]
                if item.enabled is not None:
                    row["enabled"] = item.enabled
                if item.selected is not None:
                    row["selected"] = item.selected
                if item.element_token and item.enabled is not False and not self.state.degraded:
                    ref = f"{self.identity}:e{index + 1}"
                    self.refs[ref] = item
                    row["ref"] = ref
            elements.append(row)
        result["elements"] = list(elements)
        return result

    def validate_point(self, x: int, y: int) -> None:
        """仅接受交付给模型的窗口截图像素，禁止换算为全屏坐标后盲点。"""
        if (
            not self.has_image
            or self.state.screenshot_frame_valid is False
            or not 0 <= x < (self.state.screenshot_width or 0)
            or not 0 <= y < (self.state.screenshot_height or 0)
        ):
            raise CapabilityInputError("请获取有效窗口截图并使用图内像素坐标。")

    def check_age(self) -> None:
        """用户长时间离开后不再沿用旧定位。"""
        if time.monotonic() - self.started > 120:
            raise CapabilityInputError("快照已过期，请重新 snapshot。")
