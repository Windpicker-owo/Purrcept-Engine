"""将低频语境表情与注意对象评估转换为平滑衰减的背景情绪与注视目标。"""

import math
from dataclasses import dataclass

from purrcept_engine.plugin_system import ExpressionAssessment
from purrcept_engine.plugins.live2d.models import BodyStyle, FocusLayout

# 表演姿态按 valence、arousal、tension、左眉、右眉、眼睑排列。
# 它们是角色风格参数，不是对人的心理或肌肉活动的测量。
_EMOTIONS = {
    "neutral": (0.0, 0.0, 0.0, 0.0, 0.0, 0.0),
    "warm": (0.65, 0.15, 0.0, 0.08, 0.08, -0.03),
    "concerned": (-0.25, 0.25, 0.35, 0.14, 0.14, -0.08),
    "curious": (0.15, 0.3, 0.0, 0.3, 0.08, -0.03),
    "excited": (0.8, 0.7, 0.05, 0.28, 0.28, 0.0),
    "displeased": (-0.5, 0.3, 0.55, -0.16, -0.16, -0.10),
}
_CHANNELS = ("valence", "arousal", "tension", "context_brow_l", "context_brow_r", "context_lid")


@dataclass(frozen=True, slots=True)
class _Focus:
    """一个有限候选；等待停留门槛不延长事件本身的期限。"""

    name: str
    expires: float
    urgent: bool


class ContextController:
    """语境情绪与注视控制器：按置信度接纳评估并按指数曲线进入与自然衰减。"""

    def __init__(self, style: BodyStyle, layout: FocusLayout) -> None:
        self._style = style
        self._points = {
            "audience": layout.audience,
            "chat": layout.chat,
            "game": layout.game,
            "work": layout.work,
            "speaker": layout.speaker,
            "away": layout.away,
        }
        self._baseline = (style.baseline_valence, style.baseline_arousal, 0.0, 0.0, 0.0, 0.0)
        self.reset(0.0)

    def reset(self, now: float) -> None:
        """重连时清空历史评估并恢复基线姿态。"""
        self._from = self._goal = self._baseline
        self._emotion_started = self._emotion_expires = now
        self._focus = _Focus("audience", now, False)
        self._focus_since = -math.inf
        self._pending: _Focus | None = None

    def observe(
        self, assessment: ExpressionAssessment, *, now: float, deadline: float, urgent: bool
    ) -> None:
        """接纳满足置信度门槛的情绪与注视评估，并将有效期收紧到 deadline。"""
        if deadline <= now:
            return
        style = self._style
        if (
            assessment.emotion != "unchanged"
            and assessment.emotion_confidence >= style.context_confidence
        ):
            # 先采样旧曲线再更新目标，连续评估不会从中性重新起步。
            self._from = self._emotion(now)
            self._goal = _EMOTIONS[assessment.emotion]
            self._emotion_started = now
            self._emotion_expires = min(deadline, now + style.context_emotion_seconds)
        if (
            assessment.focus != "unchanged"
            and assessment.focus_confidence >= style.context_confidence
        ):
            self._pending = _Focus(
                assessment.focus, min(deadline, now + style.context_focus_seconds), urgent
            )
        self._advance_focus(now)

    def sample(self, now: float) -> dict[str, float]:
        """返回当前时刻的背景情绪通道与目标注视坐标。"""
        self._advance_focus(now)
        values: dict[str, float] = dict(zip(_CHANNELS, self._emotion(now), strict=True))
        values["gaze_x"], values["gaze_y"] = self._points[self._focus.name]
        return values

    def has_focus(self, now: float) -> bool:
        """返回当前是否存在未过期的语境注视目标（含 audience）。"""
        return self._focus.expires > now

    def _emotion(self, now: float) -> tuple[float, ...]:
        """期限前缓慢进入，期限后从当时姿态连续衰减到基线。"""
        age = max(0.0, min(now, self._emotion_expires) - self._emotion_started)
        attack = -math.expm1(-age / self._style.context_emotion_attack_seconds)
        decay = math.exp(
            -max(0.0, now - self._emotion_expires) / self._style.context_emotion_decay_seconds
        )
        return tuple(
            baseline + (start + (goal - start) * attack - baseline) * decay
            for baseline, start, goal in zip(self._baseline, self._from, self._goal, strict=True)
        )

    def _advance_focus(self, now: float) -> None:
        """丢弃过期候选；相同目标可续期但不重新开始停留窗口。"""
        pending = self._pending
        if pending is not None and pending.expires <= now:
            self._pending = pending = None
        if pending is not None and (
            pending.name == self._focus.name
            or pending.urgent
            or now - self._focus_since >= self._style.context_focus_hold_seconds
        ):
            if pending.name != self._focus.name:
                self._focus_since = now
            self._focus, self._pending = pending, None
        if self._focus.expires <= now:
            self._focus = _Focus("audience", now, False)
