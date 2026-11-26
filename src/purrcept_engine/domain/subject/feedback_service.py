"""前台可靠反馈桥接服务：将迟到调用回执、活动反馈与到期唤醒计划投递给主脑。"""

from __future__ import annotations

import asyncio
import time
from typing import TYPE_CHECKING, Protocol

from purrcept_engine.domain.subject.feedback_models import FeedbackBridge
from purrcept_engine.errors import HostStateError

if TYPE_CHECKING:
    from purrcept_engine.domain.subject.service import SubjectService


class FeedbackPort(Protocol):
    """由 Store 实现的前台反馈桥接与计划到期时间查询端口。"""

    async def bridge(self, *, now: float, limit: int = 16) -> FeedbackBridge: ...

    async def next_plan_at(self) -> float | None: ...


class FeedbackService:
    """直接挂载在 SubjectService 上的后台桥接循环，负责投递迟到回执、活动反馈与到期计划。"""

    def __init__(self, runtime: SubjectService, port: FeedbackPort) -> None:
        self.runtime = runtime
        self.port = port
        self.task: asyncio.Task[None] | None = None

    def start(self) -> asyncio.Task[None]:
        """启动唯一的反馈桥接后台任务。"""
        if self.task is not None:
            raise HostStateError("反馈桥接工作器已经启动。")
        self.task = asyncio.create_task(self.run(), name="subject-feedback")
        return self.task

    async def run(self) -> None:
        """持续桥接迟到回执、活动反馈与到期计划，空闲时按变更序号和下次计划时刻休眠。"""
        while not self.runtime.closing:
            self.runtime.check()
            revision = self.runtime.store.change_revision
            result = await self.runtime.commit(self.port.bridge(now=time.time()))
            if result.changed and not result.blocked:
                continue
            if result.blocked:
                revision = self.runtime.store.change_revision
            next_plan_at = await self.port.next_plan_at()
            seconds = None if next_plan_at is None else max(0.0, next_plan_at - time.time())
            await self._wait(revision, seconds)

    async def _wait(self, revision: int, seconds: float | None) -> None:
        changed = asyncio.create_task(
            self.runtime.store.wait_for_change(revision), name="feedback-change"
        )
        try:
            done, _ = await asyncio.wait((changed,), timeout=seconds)
            if changed in done:
                changed.result()
        finally:
            if not changed.done():
                changed.cancel()
            await asyncio.gather(changed, return_exceptions=True)
