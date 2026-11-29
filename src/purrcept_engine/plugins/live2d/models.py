"""Live2D 身体动作风格、模型参数校准与错误类型定义。"""

from __future__ import annotations

from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, model_validator

from purrcept_engine.errors import EngineError

VISEMES = ("sil", "PP", "FF", "TH", "DD", "kk", "CH", "SS", "nn", "RR", "aa", "E", "ih", "oh", "ou")


class BodyError(EngineError):
    """Live2D 驱动不可恢复的协议、鉴权或模型不匹配错误。"""


class BodyUnavailable(BodyError):
    """VTS 连接或请求暂时不可用，允许运行时在重试预算内自动重连。"""


class BodyStyle(BaseModel):
    """角色动作、眨眼、语音手势、口型惯性与语境情绪的风格参数。"""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, allow_inf_nan=False)
    baseline_valence: float = Field(default=0.0, ge=-1, le=1)
    baseline_arousal: float = Field(default=0.0, ge=0, le=1)
    motion_scale: float = Field(default=1.0, ge=0, le=2)
    blink_interval_seconds: float = Field(default=3.75, ge=1, le=10)
    gesture_cooldown_seconds: float = Field(default=2.0, ge=0.9, le=10)
    idle_motion_scale: float = Field(default=1.0, ge=0, le=2)
    head_turn_seconds: float = Field(default=0.24, ge=0.08, le=1)
    relaxed_head_turn_seconds: float = Field(default=0.70, ge=0.08, le=2)
    default_effort: float = Field(default=0.15, ge=0, le=1)
    body_response_seconds: float = Field(default=0.65, ge=0.1, le=3)
    body_gaze_scale: float = Field(default=0.50, ge=0, le=1)
    speech_gesture_scale: float = Field(default=0.80, ge=0, le=1)
    speech_gesture_interval_seconds: float = Field(default=3.0, ge=2, le=10)
    speech_expression_scale: float = Field(default=0.90, ge=0, le=1)
    mouth_open_scale: float = Field(default=0.75, ge=0, le=1)
    mouth_attack_seconds: float = Field(default=0.07, ge=0.02, le=0.3)
    mouth_release_seconds: float = Field(default=0.14, ge=0.03, le=0.4)
    mouth_gap_hold_seconds: float = Field(default=0.08, ge=0, le=0.2)
    gaze_hold_seconds: float = Field(default=0.35, ge=0, le=2)
    head_delay_seconds: float = Field(default=0.12, ge=0, le=1)
    body_delay_seconds: float = Field(default=0.55, ge=0, le=2)
    context_confidence: float = Field(default=0.65, ge=0, le=1)
    context_focus_hold_seconds: float = Field(default=1.2, ge=0, le=5)
    context_focus_seconds: float = Field(default=6.0, ge=0.5, le=15)
    context_emotion_seconds: float = Field(default=8.0, ge=0.5, le=15)
    context_emotion_attack_seconds: float = Field(default=1.2, ge=0.1, le=5)
    context_emotion_decay_seconds: float = Field(default=6.0, ge=0.2, le=20)


type FocusPoint = tuple[Annotated[float, Field(ge=-1, le=1)], Annotated[float, Field(ge=-1, le=1)]]


class FocusLayout(BaseModel):
    """六类语境对象在角色归一化注视空间中的目标坐标。"""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, allow_inf_nan=False)
    audience: FocusPoint = (0.0, 0.0)
    chat: FocusPoint = (-0.65, -0.1)
    game: FocusPoint = (0.5, 0.0)
    work: FocusPoint = (0.25, -0.45)
    speaker: FocusPoint = (0.0, 0.08)
    away: FocusPoint = (-0.35, 0.25)


class GazeCalibration(BaseModel):
    """头身归一化输出到注视偏移的换算系数，用于眼球反向补偿。"""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, allow_inf_nan=False)
    head_x: float = Field(default=0.8, ge=-3, le=3)
    head_y: float = Field(default=0.8, ge=-3, le=3)
    body_x: float = Field(default=0.3, ge=-3, le=3)
    body_y: float = Field(default=0.3, ge=-3, le=3)


class ParameterBinding(BaseModel):
    """单个 VTS 自定义输入参数与归一化身体通道的加权映射。"""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    parameter: str = Field(pattern=r"^Purrcept[A-Za-z0-9]{1,24}$")
    sources: dict[str, float] = Field(min_length=1)
    minimum: float = Field(default=-1.0, allow_inf_nan=False)
    maximum: float = Field(default=1.0, allow_inf_nan=False)
    neutral: float = Field(default=0.0, allow_inf_nan=False)
    default_value: float | None = Field(default=None, allow_inf_nan=False)

    @model_validator(mode="after")
    def check_range(self) -> ParameterBinding:
        """校验参数范围、源通道名与映射系数。"""
        allowed = {
            "valence",
            "arousal",
            "tension",
            "gaze_x",
            "gaze_y",
            "head_x",
            "head_y",
            "head_z",
            "eye_open",
            "mouth_open",
            "mouth_form",
            "breath",
            "body_x",
            "body_y",
            "body_z",
            "eye_l",
            "eye_r",
            "brow_l",
            "brow_r",
            "smile",
            *("viseme_" + name for name in VISEMES),
        }
        if not self.minimum <= self.neutral <= self.maximum or self.minimum == self.maximum:
            raise ValueError("身体参数范围必须包含中性值并有非零宽度。")
        if not self.sources.keys() <= allowed:
            raise ValueError("身体参数含未知通道。")
        for value in self.sources.values():
            if not -10 <= value <= 10:
                raise ValueError("身体映射系数必须在[-10,10]。")
        if (
            self.default_value is not None
            and not self.minimum <= self.default_value <= self.maximum
        ):
            raise ValueError("身体参数默认值必须在校准范围内。")
        return self

    def map(self, channels: dict[str, float]) -> float:
        """将各归一化通道加权求和限幅后，按中性值非对称缩放到 VTS 参数区间。"""
        value = max(
            -1.0, min(1.0, sum(channels[key] * scale for key, scale in self.sources.items()))
        )
        span = self.maximum - self.neutral if value >= 0 else self.neutral - self.minimum
        return self.neutral + value * span


class ModelProfile(BaseModel):
    """指定 VTS 模型的 ID、参数绑定表与眼头/注视校准。"""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    model_id: str = Field(min_length=1)
    bindings: tuple[ParameterBinding, ...] = Field(min_length=1, max_length=100)
    lip_sync_offset_ms: float = Field(default=0.0, ge=-200, le=200, allow_inf_nan=False)
    gaze: GazeCalibration = Field(default_factory=GazeCalibration)
    focus: FocusLayout = Field(default_factory=FocusLayout)

    @model_validator(mode="after")
    def unique_inputs(self) -> ModelProfile:
        """禁止同一 VTS 参数名在绑定表中重复声明。"""
        if len({item.parameter for item in self.bindings}) != len(self.bindings):
            raise ValueError("身体校准输入重复。")
        return self
