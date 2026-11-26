"""QQ 插件配置模型与相对路径解析。"""

from __future__ import annotations

import math
import os
import re
from collections.abc import Sequence
from pathlib import Path
from typing import Annotated, Literal, cast

from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator, model_validator

Positive = Annotated[float, Field(gt=0, allow_inf_nan=False)]
NonNegative = Annotated[float, Field(ge=0, allow_inf_nan=False)]
ListMode = Literal["blacklist", "whitelist"]
Mode = Literal["reverse", "direct"]


def _array(value: object) -> tuple[object, ...]:
    if not isinstance(value, (list, tuple)):
        raise ValueError("配置字段必须是数组。")
    return tuple(cast(Sequence[object], value))


def _ids(value: object) -> tuple[str, ...]:
    result: list[str] = []
    for item in _array(value):
        if isinstance(item, bool) or not isinstance(item, (str, int)):
            raise ValueError("范围条目必须是数字 QQ 号。")
        text = str(item).strip()
        if not text.isascii() or not text.isdigit() or int(text) <= 0:
            raise ValueError("范围条目必须是正数字 QQ 号。")
        result.append(text)
    return tuple(dict.fromkeys(result))


class QQSettings(BaseModel):
    """单个 QQ 插件实例的连接、过滤范围与媒体配额配置。"""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    phone_id: str = "phone"
    segment: str = "qq"
    label: str = "QQ"
    mode: Mode = "reverse"
    host: str = "127.0.0.1"
    port: int = Field(default=8095, ge=1, le=65535)
    access_token: SecretStr = SecretStr("")
    group_list_type: ListMode = "blacklist"
    group_list: tuple[str, ...] = ()
    private_list_type: ListMode = "blacklist"
    private_list: tuple[str, ...] = ()
    ban_user_id: tuple[str, ...] = ()
    inbox_size: int = Field(default=50, gt=0)
    cache_conversations: int = Field(default=128, gt=0)
    cache_bytes: int = Field(default=8 * 1024 * 1024, gt=0)
    frame_bytes: int = Field(default=1024 * 1024, gt=0)
    pending_calls: int = Field(default=16, gt=0)
    call_timeout_seconds: Positive = 15.0
    connect_attempts: int = Field(default=5, ge=1, le=32)
    connect_timeout_seconds: Positive = 10.0
    backoff_seconds: tuple[float, ...] = (1.0, 2.0, 4.0, 8.0)
    stable_seconds: Positive = 60.0
    typing_delay_base_seconds: NonNegative = 0.35
    typing_delay_per_char_seconds: NonNegative = 0.04
    typing_delay_max_seconds: NonNegative = 1.8
    media_dir: str = ".purrcept/qq-media"
    extra_media_roots: tuple[str, ...] = ()
    image_max_bytes: int = Field(default=2 * 1024 * 1024, gt=0)
    file_max_bytes: int = Field(default=20 * 1024 * 1024, gt=0)

    @field_validator("group_list", "private_list", "ban_user_id", mode="before")
    @classmethod
    def freeze_ids(cls, value: object) -> tuple[str, ...]:
        return _ids(value)

    @field_validator("extra_media_roots", mode="before")
    @classmethod
    def freeze_paths(cls, value: object) -> tuple[str, ...]:
        values = _array(value)
        if any(not isinstance(item, str) or not item.strip() for item in values):
            raise ValueError("extra_media_roots 必须是非空路径数组。")
        return tuple(str(item) for item in values)

    @field_validator("backoff_seconds", mode="before")
    @classmethod
    def freeze_backoff(cls, value: object) -> tuple[float, ...]:
        result: list[float] = []
        for item in _array(value):
            if isinstance(item, bool) or not isinstance(item, (float, int)):
                raise ValueError("退避时长必须是有限非负数。")
            if not math.isfinite(item) or item < 0:
                raise ValueError("退避时长必须是有限非负数。")
            result.append(float(item))
        return tuple(result)

    @model_validator(mode="after")
    def coherent(self) -> QQSettings:
        if len(self.backoff_seconds) != self.connect_attempts - 1:
            raise ValueError("backoff_seconds 数量须等于 connect_attempts - 1。")
        for name in (self.phone_id, self.segment):
            if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
                raise ValueError("phone_id/segment 必须是明确对象标识。")
        if not self.label.strip() or not self.media_dir.strip():
            raise ValueError("标签及资源目录不能留空。")
        if not self.host or any(char in self.host for char in "/?#@ \r\n"):
            raise ValueError("host 只能填写主机名或 IP，不能携带路径、凭据或查询。")
        return self

    def typing_pause_seconds(self, text: str) -> float:
        """按消息长度计算发送前的模拟打字间隔（秒）。"""
        return min(
            self.typing_delay_max_seconds,
            self.typing_delay_base_seconds + self.typing_delay_per_char_seconds * len(text),
        )


def resolve_path(value: str, base_dir: Path) -> Path:
    """将配置路径相对 `base_dir` 解析为规范化绝对路径。"""
    path = Path(value).expanduser()
    return Path(os.path.abspath(path if path.is_absolute() else base_dir / path))
