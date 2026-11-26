"""从 20 ms 单声道 PCM 提取重音与停顿候选，按媒体播放时钟触发语音表演动作。"""

from __future__ import annotations

import math
import struct
from collections import deque
from dataclasses import dataclass
from typing import Literal

from purrcept_engine.plugin_system.body import BodyIntent
from purrcept_engine.plugins.live2d.models import BodyStyle


@dataclass(frozen=True, slots=True)
class SpeechCue:
    """一次已到播放时刻的机会；接收方可以因显式动作占用而丢弃，不得排队补演。"""

    gesture: Literal["nod", "shake", "tilt"] | None
    effort: float
    scale: float
    pause: bool


@dataclass(frozen=True, slots=True)
class _Event:
    """只保存候选发生的媒体秒数，不保存原始声音或单调墙钟。"""

    at: float
    kind: Literal["accent", "pause"]


class SpeechPerformance:
    """基于能量包络与停顿的单发言韵律分析与动作机会调度器。"""

    def __init__(self, style: BodyStyle) -> None:
        self._style = style
        self.reset()

    def reset(self) -> None:
        """清空全部缓存候选与发言状态。"""
        self._identity: str | None = None
        self._retired: str | None = None
        self._active = False
        self._events: deque[_Event] = deque()
        self._intent = BodyIntent()
        self._deadline = 0.0
        self._cursor = -1.0
        self._next_sample = 0
        self._selected = 0
        self._last_gesture = -math.inf
        self._dropped = 0
        self._reset_envelope()

    def _reset_envelope(self) -> None:
        self._fast = self._baseline = 0.0
        self._voiced = self._quiet = 0.0
        self._last_accent = -math.inf

    def feed(self, playback: str, sample_rate: int, sample: int, pcm: bytes) -> bool:
        """输入一块 20 ms 单声道 s16le PCM 提取重音/停顿候选，被接纳返回 True。"""
        if playback == self._retired or (self._active and playback != self._identity):
            return False
        if playback != self._identity:
            if sample != 0:
                return False
            self._identity = playback
            self._events.clear()
            self._next_sample = 0
            self._reset_envelope()
        if sample < self._next_sample:
            return False
        gap = sample != self._next_sample
        if gap:
            self._reset_envelope()
        values = struct.unpack("<" + "h" * (len(pcm) // 2), pcm)
        energy = math.sqrt(sum(value * value for value in values) / len(values)) / 32768
        self._next_sample = sample + len(values)
        at = self._next_sample / sample_rate

        previous = self._fast
        if gap:
            self._fast = self._baseline = energy
        else:
            self._fast += (energy - self._fast) * (-math.expm1(-0.02 / 0.04))
        if energy >= 0.012:
            self._voiced += 0.02
            self._quiet = 0.0
            # 相对包络突出且仍在上升才是候选；恒定的大音量不会持续触发动作。
            if (
                self._voiced >= 0.12
                and self._fast > max(0.025, self._baseline * 1.65)
                and self._fast - previous > 0.003
                and at - self._last_accent >= 0.8
            ):
                self._enqueue(_Event(at, "accent"))
                self._last_accent = at
        else:
            self._quiet += 0.02
            if self._quiet >= 0.28:
                if self._voiced >= 0.18:
                    self._enqueue(_Event(at, "pause"))
                self._voiced = 0.0
        self._baseline += (energy - self._baseline) * (-math.expm1(-0.02 / 0.8))
        return True

    def _enqueue(self, event: _Event) -> None:
        """保留即将播放的早期候选；超过上限只丢视觉机会，不影响声音。"""
        if len(self._events) < 512:
            self._events.append(event)
        else:
            self._dropped += 1

    def begin(self, playback: str, intent: BodyIntent | None, deadline: float) -> None:
        """播放开始时绑定本次发言意图与截止时刻，保留同身份已提取的候选。"""
        if playback != self._identity:
            self._events.clear()
            self._next_sample = 0
            self._reset_envelope()
        self._identity, self._active = playback, True
        self._intent, self._deadline = intent or BodyIntent(), deadline
        self._cursor = -1.0
        self._selected = 0
        self._last_gesture = -math.inf

    def sample(self, elapsed: float, now: float) -> SpeechCue | None:
        """按播放器已播放秒数提取当前时刻附近的一次动作机会，超时 250 ms 的旧候选直接略过。"""
        if not self._active or now >= self._deadline or elapsed <= self._cursor:
            return None
        self._cursor = elapsed
        latest: _Event | None = None
        while self._events and self._events[0].at <= elapsed:
            event = self._events.popleft()
            if elapsed - event.at <= 0.25:
                latest = event
        if latest is None:
            return None

        delivery = self._intent.delivery or "neutral"
        gesture: Literal["nod", "shake", "tilt"] | None = None
        if (
            self._selected < 6
            and elapsed - self._last_gesture >= self._style.speech_gesture_interval_seconds
            and self._intent.gesture is None
        ):
            if latest.kind == "pause" and delivery == "question":
                gesture = "tilt"
            elif latest.kind == "accent":
                if delivery in ("explain", "emphasize"):
                    gesture = "nod"
                elif delivery == "deny":
                    gesture = "shake"
        if gesture is not None:
            self._last_gesture = elapsed
            self._selected += 1
        effort = self._intent.effort
        return SpeechCue(
            gesture,
            self._style.default_effort if effort is None else effort,
            self._style.speech_gesture_scale * (0.7 if delivery == "explain" else 1.0),
            latest.kind == "pause",
        )

    def finish(self, playback: str) -> None:
        """撤销同身份材料与资格；旧结束不能清除后来发言的候选。

        Args:
            playback: 已结束或中断的实际播放身份。
        """
        if playback == self._identity:
            self._retired = playback
            self._identity, self._active = None, False
            self._events.clear()

    @property
    def deadline(self) -> float:
        """返回本次发言动作不得超过的宿主单调期限。"""
        return self._deadline

    @property
    def pending_events(self) -> int:
        """返回有界候选数，仅供诊断，不代表已经采用的动作。"""
        return len(self._events)

    @property
    def dropped_events(self) -> int:
        """返回连接期间因容量限制略过的候选数。"""
        return self._dropped
