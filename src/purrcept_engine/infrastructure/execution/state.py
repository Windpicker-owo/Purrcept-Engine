"""执行服务运行期的行动、Worker 与能力调用内存状态对象。"""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from tempfile import TemporaryDirectory
from typing import Literal

from purrcept_engine.domain.execution.catalog import Binding
from purrcept_engine.domain.execution.models import CallRecord
from purrcept_engine.domain.execution.providers import CallContext
from purrcept_engine.infrastructure.execution.protocol import FrameChannel
from purrcept_engine.infrastructure.processes.windows import WindowsProcess
from purrcept_engine.values import JsonObject


@dataclass(slots=True)
class WorkerHandle:
    """一次隔离行动持有的子进程、IPC 通道、临时目录与读取线程。"""

    process: WindowsProcess
    channel: FrameChannel
    directory: TemporaryDirectory[str]
    reader: threading.Thread | None = None


@dataclass(slots=True)
class ScriptAction:
    """一次受限 Python 脚本行动的内存调度状态。"""

    action_id: str
    source: str
    input_id: str | None
    deadline: float
    can_start: Callable[[], bool] | None
    messages: asyncio.Queue[JsonObject | BaseException]
    presented_call_ids: frozenset[str] = frozenset()
    worker: WorkerHandle | None = None
    eligible: bool = True
    sequence: int = 0
    stop_error: str | None = None
    failure: BaseException | None = None
    terminal: WorkerTerminal | None = None


@dataclass(frozen=True, slots=True)
class WorkerTerminal:
    """Worker 上报并经协议校验后的脚本终态快照。"""

    state: Literal["completed", "failed"]
    result_json: str | None
    output: str
    error: str | None


@dataclass(slots=True)
class StructuredAction:
    """单次结构化能力调用的调度状态（不启动 Worker）。"""

    action_id: str
    source: str
    input_id: str | None
    deadline: float
    can_start: Callable[[], bool] | None
    receipt: asyncio.Future[CallRecord]
    before_start: Callable[[], Awaitable[float | None]] | None = None
    start_ready: asyncio.Future[None] | None = None
    eligible: bool = True
    stop_error: str | None = None
    timed_out: bool = False


@dataclass(slots=True)
class CapabilityCall:
    """等待派发或正在执行的单次能力调用上下文。"""

    action: ScriptAction | StructuredAction
    sequence: int
    binding: Binding
    arguments: JsonObject
    context: CallContext
    ordinary: bool
    target_reserved: bool = False
    provider_started: bool = False
    # 仅借用到对应回执日志写出后即清空，避免 traceback 长期持有外部对象。
    diagnostic_error: BaseException | None = None

    @property
    def source_id(self) -> str:
        """返回轮转调度使用的来源标识。"""
        if isinstance(self.action, StructuredAction) and self.action.input_id is not None:
            return f"structured:{self.action.input_id}"
        return self.action.action_id
