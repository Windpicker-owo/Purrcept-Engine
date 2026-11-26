"""WebUI 人工审查评价输入模型，保存后直接投递至前台主脑。"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class HumanFeedback(BaseModel):
    """本机 WebUI 提交的人工审查评价，评分与留言直接交付前台主脑参考。"""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    rating: Literal["good", "bad"]
    comment: str = Field(default="", max_length=2000)
