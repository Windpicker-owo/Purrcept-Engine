"""记录组件所有者的首个故障，供日志与只读健康查询共享。"""

from __future__ import annotations

import logging
import time
from typing import cast
from uuid import uuid4

from purrcept_engine.errors import StorageError
from purrcept_engine.values import JsonObject


def _causes(error: BaseException) -> tuple[BaseException, ...]:
    """有界遍历异常原因链与异常组，避免同一故障被重复上报。"""
    result: list[BaseException] = []
    pending: list[BaseException] = [error]
    while pending and len(result) < 32:
        current = pending.pop()
        if any(current is item for item in result):
            continue
        result.append(current)
        cause = current.__cause__ or (None if current.__suppress_context__ else current.__context__)
        if cause is not None:
            pending.append(cause)
        if isinstance(current, BaseExceptionGroup):
            group = cast(BaseExceptionGroup[BaseException], current)
            pending.extend(group.exceptions[:32])
    return tuple(result)


class ComponentHealth:
    """锁存组件的首次运行故障并输出只读健康快照。"""

    def __init__(self, component: str) -> None:
        self.component = component
        self.error: BaseException | None = None
        self.failed_at: float | None = None
        self.error_id: str | None = None
        self.error_code: str | None = None

    def fail(self, error: BaseException) -> None:
        """记录并上报首个故障；重复调用或跨层转发不重复输出日志。"""
        if self.error is not None:
            return
        self.error, self.failed_at, self.error_id = error, time.time(), uuid4().hex
        self.error_code = error.code if isinstance(error, StorageError) else "component_failed"
        causes = _causes(error)
        for cause in causes:
            identity = cause.__dict__.get("_purrcept_diagnostic_id")
            occurred = cause.__dict__.get("_purrcept_diagnostic_at")
            if isinstance(identity, str) and isinstance(occurred, float):
                self.error_id, self.failed_at = identity, occurred
                return
        for cause in causes:
            cause.__dict__["_purrcept_diagnostic_id"] = self.error_id
            cause.__dict__["_purrcept_diagnostic_at"] = self.failed_at
        logging.getLogger(__name__).error(
            "组件已停止处理新工作。",
            extra={
                "component": self.component,
                "error_id": self.error_id,
                "error_code": self.error_code,
                "error_type": type(error).__name__,
            },
            exc_info=(type(error), error, error.__traceback__),
        )

    def snapshot(self) -> JsonObject:
        """返回组件当前的只读健康状态快照。"""
        return {
            "component": self.component,
            "state": "healthy" if self.error is None else "failed",
            "failed_at": self.failed_at,
            "error_id": self.error_id,
            "error_code": self.error_code,
            "error_type": None if self.error is None else type(self.error).__name__,
            "can_process": self.error is None,
        }
