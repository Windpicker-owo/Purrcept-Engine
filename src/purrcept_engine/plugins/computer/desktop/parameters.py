"""桌面工具的公开参数。每次输入都绑定一个控件引用或一张窗口快照。"""

from __future__ import annotations

from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

Mode = Literal["off", "observe", "background", "foreground"]
Id = Annotated[str, Field(min_length=1, max_length=80)]
Pixel = Annotated[int, Field(ge=0, le=65535)]


class Parameters(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


class Windows(Parameters):
    pid: int | None = Field(None, ge=1, le=2**32 - 1)


class Screenshot(Parameters):
    window_id: Id


class Snapshot(Screenshot):
    query: str | None = Field(None, min_length=1, max_length=128)
    limit: int = Field(100, ge=1, le=250)
    screenshot: bool = False


class Wait(Screenshot):
    label: str = Field(min_length=1, max_length=128)
    timeout_seconds: float = Field(4, gt=0, le=10, allow_inf_nan=False)


class Target(Parameters):
    ref: Id | None = None
    snapshot_id: Id | None = None
    foreground: bool | Literal["if_needed"] = False

    @model_validator(mode="after")
    def validate_target(self) -> Self:
        """引用自带快照身份，禁止两个目标互相覆盖。"""
        if (self.ref is None) == (self.snapshot_id is None):
            raise ValueError("ref 与 snapshot_id 必须且只能提供一个。")
        return self


class Click(Target):
    expect_title: str | None = Field(None, min_length=1, max_length=128, pattern=r"\S")
    x: Pixel | None = None
    y: Pixel | None = None
    button: Literal["left", "right", "middle"] = "left"
    count: int = Field(1, ge=1, le=3)

    @model_validator(mode="after")
    def validate_point(self) -> Self:
        """像素点击只接受同一张截图上的完整坐标。"""
        if self.ref is not None:
            if self.x is not None or self.y is not None:
                raise ValueError("按 ref 点击不能同时指定坐标。")
        elif self.x is None or self.y is None:
            raise ValueError("截图点击需要 x 和 y。")
        return self


class TypeText(Target):
    text: str = Field(min_length=1, max_length=8192)
    replace: bool = False

    @model_validator(mode="after")
    def validate_text(self) -> Self:
        """整体替换必须明确绑定编辑控件。"""
        if self.replace and self.ref is None:
            raise ValueError("replace 需要指定控件 ref。")
        if "\x00" in self.text:
            raise ValueError("桌面输入不能包含空字符。")
        return self


class Press(Target):
    expect_title: str | None = Field(None, min_length=1, max_length=128, pattern=r"\S")
    key: str = Field(min_length=1, max_length=40, pattern=r"^\S+$")
    modifiers: list[Literal["ctrl", "alt", "shift", "win", "meta"]] = Field(
        default_factory=list[Literal["ctrl", "alt", "shift", "win", "meta"]], max_length=4
    )


class Scroll(Parameters):
    snapshot_id: Id
    direction: Literal["up", "down", "left", "right"]
    amount: int = Field(3, ge=1, le=50)
    by: Literal["line", "page"] = "line"
    foreground: bool | Literal["if_needed"] = False


class Move(Parameters):
    snapshot_id: Id
    x: Pixel
    y: Pixel


class Drag(Move):
    to_x: Pixel
    to_y: Pixel
    duration_ms: int = Field(500, ge=50, le=3000)
    foreground: bool = False


class Window(Parameters):
    snapshot_id: Id
    operation: Literal["activate", "set_frame"]
    x: int | None = Field(None, ge=-65535, le=65535)
    y: int | None = Field(None, ge=-65535, le=65535)
    width: int | None = Field(None, gt=0, le=65535)
    height: int | None = Field(None, gt=0, le=65535)

    @model_validator(mode="after")
    def validate_frame(self) -> Self:
        """窗口位置允许负数，以容纳左侧副屏。"""
        values = (self.x, self.y, self.width, self.height)
        if any((v is None) != (self.operation == "activate") for v in values):
            raise ValueError("仅 set_frame 需要且必须同时提供 x、y、width、height。")
        return self
