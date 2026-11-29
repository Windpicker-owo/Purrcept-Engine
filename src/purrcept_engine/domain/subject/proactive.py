"""主动思考定时调度：管理静默间隔、主脑空闲保底唤醒及运行期开关。"""

from __future__ import annotations

import asyncio
import time
from datetime import UTC, datetime
from typing import TYPE_CHECKING
from uuid import uuid4

from purrcept_engine.domain.controls.models import ControlError
from purrcept_engine.domain.inputs.models import InputContext, InputSource, InputSubmission
from purrcept_engine.domain.subject.prompts import IDLE_STIMULUS_PROMPT
from purrcept_engine.errors import StorageError
from purrcept_engine.values import JsonObject

if TYPE_CHECKING:
    from purrcept_engine.domain.subject.service import SubjectService


class ProactiveThinking:
    """运行期主动思考开关与双期限（静默期限 / 主脑空闲期限）计时器。"""

    def __init__(self, runtime: SubjectService) -> None:
        self.runtime = runtime
        self.enabled = runtime.settings.proactive_thinking
        self.seconds = runtime.settings.proactive_idle_seconds
        self.revision: int = 0
        self.changed = asyncio.Event()
        self.lock = asyncio.Lock()
        self.quiet_deadline: float | None = None
        self.wake_deadline: float | None = None
        self.next_attempt: float | None = None
        self.sequence: int | None = None
        self.blocked = False
        self.last_idle_at: float | None = None
        self.last_error: str | None = None

    def snapshot(self) -> JsonObject:
        """返回主动思考开关、修订号与最近触发状态投影。"""
        return {
            "enabled": self.enabled,
            "revision": str(self.revision),
            "idle_seconds": self.seconds,
            "waiting_for_idle": self.blocked,
            "last_idle_at": self.last_idle_at,
            "last_error": self.last_error,
        }

    async def set_enabled(self, enabled: bool, *, expected_revision: str) -> None:
        """校验修订号后切换运行期主动思考开关。"""
        if not isinstance(enabled, bool):
            raise ControlError("主动思考开关必须是布尔值。")
        async with self.lock:
            self.runtime.check()
            if expected_revision != str(self.revision):
                raise ControlError("主动思考设置已变化，请刷新。", code="stale_revision")
            if self.enabled != enabled:
                self.enabled = enabled
                self.revision += 1
                self.quiet_deadline = None
                self.wake_deadline = None
                self.next_attempt = None
                self.sequence = None
                self.blocked = False
                self.last_error = None
            self.changed.set()

    def foreground_finished(self) -> None:
        """前台轮次结束后重置静默与空闲唤醒计时起点。"""
        now = asyncio.get_running_loop().time()
        self.quiet_deadline = now + self.seconds
        self.wake_deadline = now + self.seconds
        self.next_attempt = None

    async def tick(
        self, *, foreground_busy: bool, attention_busy: bool, sleeping: bool = False
    ) -> float | None:
        """检查是否达到主动思考触发期限；触发时提交空闲刺激，否则返回距下次检查的秒数。"""
        async with self.lock:
            if sleeping:
                self.quiet_deadline = None
                self.wake_deadline = None
                self.next_attempt = None
                self.sequence = None
                self.blocked = True
                return None
            if not self.enabled:
                return None
            self.runtime.check()
            sequence, pending = await self.runtime.store.idle_input_state()
            now = asyncio.get_running_loop().time()
            if self.wake_deadline is None:
                self.wake_deadline = now + self.seconds
            blocked = foreground_busy or attention_busy or pending
            if self.quiet_deadline is None or sequence != self.sequence or blocked or self.blocked:
                self.quiet_deadline = now + self.seconds
            self.sequence, self.blocked = sequence, blocked
            if foreground_busy:
                return None
            if self.next_attempt is not None and self.next_attempt > now:
                return self.next_attempt - now
            remaining = self.wake_deadline - now
            if not blocked:
                remaining = min(remaining, self.quiet_deadline - now)
            if remaining > 0:
                return remaining

            foreground_overdue = self.wake_deadline <= now
            occurred = datetime.now(UTC)
            submission = InputSubmission(
                InputSource("subject.idle", "subject", "self", "subject.idle", uuid4().hex),
                IDLE_STIMULUS_PROMPT.render(
                    {
                        "seconds": self.seconds,
                        "condition": "主脑空闲"
                        if foreground_overdue
                        else "没有新的刺激且注意处理空闲",
                    }
                ),
                occurred,
                occurred,
                context=InputContext(minimum_wake=True),
            )
            self.runtime.check()
            try:
                admission = await self.runtime.commit(
                    self.runtime.store.admit_idle_input(
                        submission,
                        expected_sequence=sequence,
                        foreground_overdue=foreground_overdue,
                    )
                )
            except StorageError as error:
                if error.code != "input_capacity":
                    raise
                self.last_error = error.code
                self.next_attempt = asyncio.get_running_loop().time() + self.seconds
                return self.seconds
            self.last_error = None
            self.next_attempt = asyncio.get_running_loop().time() + self.seconds
            if admission is not None:
                self.last_idle_at = time.time()
                return 0.0
            return self.seconds
