"""将音频能量与 OVR 视素目标平滑为带惯性和短间隙保持的嘴部动作。"""

from __future__ import annotations

import math

from purrcept_engine.plugins.live2d.models import VISEMES, BodyStyle
from purrcept_engine.plugins.live2d.preferences import Preferences


def viseme_mouth_form(weights: tuple[float, ...]) -> float:
    """将 OVR 视素权重投影为 [-1, 1] 的展唇/圆唇轴（E/ih 为正，oh/ou 为负）。"""
    if len(weights) != len(VISEMES):
        raise ValueError("口型视素数量无效。")
    return max(-1.0, min(1.0, weights[11] + weights[12] - weights[13] - weights[14]))


class MouthController:
    """口型平滑控制器，支持攻/释时间常数、速度限幅、抖动死区与短间隙保持。"""

    def __init__(self, style: BodyStyle) -> None:
        self._style = style
        self._preferences: Preferences | None = None
        self.reset(0.0)

    def configure(self, preferences: Preferences) -> None:
        """更新实时偏好（增益、伽马与开合时间），保留当前嘴部状态。"""
        self._preferences = preferences

    def reset(self, now: float) -> None:
        """重连时清空口型与视素状态，从闭口重新开始。"""
        self._time = now
        self._opening = self._target = self._held = 0.0
        self._voiced_at = -math.inf
        self._weights = (0.0,) * len(VISEMES)

    def release(self) -> None:
        """播放结束或切换时立即清除短间隙保持，让开度平滑收回。"""
        self._held = 0.0
        self._voiced_at = -math.inf

    def sample(
        self, now: float, opening: float, weights: tuple[float, ...], *, active: bool
    ) -> tuple[float, tuple[float, ...]]:
        """按单调时钟采样一步口型开度与归一化视素权重；active=False 时平滑闭口。"""
        if not math.isfinite(now) or now < self._time or len(weights) != len(VISEMES):
            raise ValueError("口型时钟或视素数量无效。")
        delta, self._time = min(0.25, now - self._time), now
        style = self._style
        preferences = self._preferences
        timing = preferences or style
        target = max(0.0, min(1.0, opening)) if active else 0.0
        if not active:
            self.release()
        elif target >= 0.07:
            self._held, self._voiced_at = target, now
        elif target < 0.035:
            target = self._held if now - self._voiced_at <= timing.mouth_gap_hold_seconds else 0.0

        target *= style.mouth_open_scale
        if preferences is not None:
            target = min(1.0, target**preferences.mouth_gamma * preferences.mouth_gain)
        # 零目标必须采用，不能被死区留下常开嘴；微小非零变化合并为同一开度。
        if target == 0 or abs(target - self._target) >= 0.045:
            self._target = target
        response = (
            timing.mouth_attack_seconds
            if self._target > self._opening
            else timing.mouth_release_seconds
        )
        change = (self._target - self._opening) * (-math.expm1(-delta / response))
        self._opening += max(-3.5 * delta, min(4.5 * delta, change))
        if self._target == 0 and self._opening < 0.003:
            self._opening = 0.0

        smoothed: list[float] = []
        for old, raw in zip(self._weights, weights, strict=True):
            goal = max(0.0, min(1.0, raw)) if active else 0.0
            response = timing.mouth_attack_seconds if goal > old else timing.mouth_release_seconds
            value = old + (goal - old) * (-math.expm1(-delta / response))
            smoothed.append(0.0 if goal == 0 and value < 0.003 else value)
        total = max(1.0, sum(smoothed))
        self._weights = tuple(value / total for value in smoothed)
        return self._opening, self._weights
