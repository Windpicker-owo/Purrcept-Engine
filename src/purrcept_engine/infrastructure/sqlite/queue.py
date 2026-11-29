"""独占 SQLite 工作线程、连接生命周期、变更通知与有界提交队列。"""

from __future__ import annotations

import asyncio
import logging
import os
import sqlite3
import threading
import time
from collections import deque
from collections.abc import Callable
from contextvars import copy_context
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

import purrcept_engine.domain.controls.models as controls_models
import purrcept_engine.domain.evidence.models as evidence_models
import purrcept_engine.domain.time.models as time_models
from purrcept_engine.domain.context.maintenance import SummaryError
from purrcept_engine.domain.health import ComponentHealth
from purrcept_engine.domain.stickers import StickerError
from purrcept_engine.errors import StorageError
from purrcept_engine.infrastructure.sqlite.maintenance import (
    DEFAULT_RETENTION_POLICY,
    StorageRetentionPolicy,
)
from purrcept_engine.infrastructure.sqlite.migration import migrate_if_needed
from purrcept_engine.infrastructure.sqlite.schema import initialize

_logger = logging.getLogger(__name__)
_SLOW_OPERATION_SECONDS = 1.0


class _QueuedJob(Protocol):
    logical_bytes: int
    writing: bool

    def run(self, connection: sqlite3.Connection) -> Callable[[], None]: ...

    def fail(self, error: BaseException) -> None: ...


@dataclass(slots=True)
class _Job[Result]:
    operation: Callable[[sqlite3.Connection], Result]
    future: asyncio.Future[Result]
    loop: asyncio.AbstractEventLoop
    logical_bytes: int
    writing: bool
    enqueued_at: float
    control: bool

    def run(self, connection: sqlite3.Connection) -> Callable[[], None]:
        began = time.monotonic()
        try:
            result = self.operation(connection)
        finally:
            elapsed = time.monotonic() - began
            queued = began - self.enqueued_at
            if max(elapsed, queued) >= _SLOW_OPERATION_SECONDS:
                name = getattr(self.operation, "__qualname__", None)
                operation = name if isinstance(name, str) else type(self.operation).__qualname__
                owner = getattr(self.operation, "__module__", None)
                module = owner if isinstance(owner, str) else type(self.operation).__module__
                _logger.warning(
                    "存储操作耗时较长（%s.%s，排队=%.1fms，执行=%.1fms）。",
                    module,
                    operation,
                    queued * 1000,
                    elapsed * 1000,
                    extra={
                        "operation": f"{module}.{operation}",
                        "queue": "control" if self.control else "ordinary",
                        "queue_wait_ms": round(queued * 1000, 3),
                        "execution_ms": round(elapsed * 1000, 3),
                    },
                )

        def publish() -> None:
            self.loop.call_soon_threadsafe(self.future.set_result, result)

        return publish

    def fail(self, error: BaseException) -> None:
        self.loop.call_soon_threadsafe(self.future.set_exception, error)


def _observe_result[Result](future: asyncio.Future[Result]) -> None:
    if not future.cancelled():
        future.exception()


class SqliteExecutor:
    """在独立线程中串行执行 SQLite 短事务的连接所有者。"""

    def __init__(
        self,
        path: Path,
        max_inputs: int,
        max_input_bytes: int,
        *,
        retention_policy: StorageRetentionPolicy = DEFAULT_RETENTION_POLICY,
    ) -> None:
        """初始化提交队列与工作线程，调用 ``start()`` 后正式打开数据库。"""
        self.health = ComponentHealth("storage")
        self._initialize = initialize
        self._path = Path(os.path.abspath(path))
        self._max_inputs = max_inputs
        self._max_input_bytes = max_input_bytes
        self._retention_policy = retention_policy
        self._loop = asyncio.get_running_loop()
        self._ready: asyncio.Future[None] = self._loop.create_future()
        self._closed: asyncio.Future[None] = self._loop.create_future()
        self._ready.add_done_callback(_observe_result)
        self._closed.add_done_callback(_observe_result)
        self._condition = threading.Condition()
        self._ordinary: deque[_QueuedJob] = deque()
        self._control: deque[_QueuedJob] = deque()
        self._ordinary_count = 0
        self._ordinary_bytes = 0
        self._control_count = 0
        self._control_bytes = 0
        self._closing = False
        self._connection_closing = False
        self._failure: BaseException | None = None
        self._thread = threading.Thread(
            target=copy_context().run, args=(self._run,), name="purrcept-storage", daemon=False
        )
        self._change_revision = 0
        self._changed = asyncio.Event()

    @property
    def path(self) -> Path:
        """返回数据库文件的绝对路径。"""
        return self._path

    async def start(self) -> None:
        """启动专属数据库线程并等待迁移与初始化完成。"""
        self._thread.start()
        try:
            await asyncio.shield(self._ready)
        except asyncio.CancelledError:
            self._begin_close()
            await asyncio.shield(self._closed)
            raise
        except BaseException:
            await asyncio.shield(self._closed)
            raise

    @property
    def change_revision(self) -> int:
        """返回本进程已提交写入的通知序号。"""
        return self._change_revision

    async def wait_for_change(self, after_revision: int) -> int:
        """等待晚于 ``after_revision`` 的下一次写入提交或关闭事件。"""
        while self._change_revision <= after_revision and not self._closing:
            self._changed.clear()
            if self._change_revision > after_revision:
                break
            await self._changed.wait()
        return self._change_revision

    def _notify_change(self) -> None:
        self._change_revision += 1
        self._changed.set()

    @property
    def failure(self) -> BaseException | None:
        """返回锁存的底层存储故障，无故障时为 ``None``。"""
        with self._condition:
            return self._failure

    @property
    def authority_available(self) -> bool:
        """检查存储当前是否仍可接受新的写入操作。"""
        with self._condition:
            return self._failure is None and not self._closing and not self._connection_closing

    async def close(self) -> None:
        """拒绝新的写入，排空队列，执行 WAL 截断检查点并关闭连接。"""
        self._check_loop()
        self._begin_close()
        await asyncio.shield(self._closed)

    def _check_loop(self) -> None:
        if asyncio.get_running_loop() is not self._loop:
            raise RuntimeError("Store 只能在创建它的事件循环上使用。")

    async def submit[Result](
        self,
        operation: Callable[[sqlite3.Connection], Result],
        *,
        logical_bytes: int = 0,
        control: bool = False,
        writing: bool = False,
    ) -> Result:
        """向数据库线程提交一次同步短事务并等待其结果。"""
        self._check_loop()
        future: asyncio.Future[Result] = self._loop.create_future()
        future.add_done_callback(_observe_result)
        job = _Job(operation, future, self._loop, logical_bytes, writing, time.monotonic(), control)
        with self._condition:
            if self._connection_closing or (self._closing and writing):
                raise StorageError("存储已开始关闭。", code="store_closed")
            if writing and self._failure is not None:
                raise StorageError(
                    f"权威存储已故障，拒绝新的写入：{self._failure}"
                ) from self._failure

            if control:
                if (
                    self._control_count >= self._max_inputs
                    or self._control_bytes + logical_bytes > self._max_input_bytes
                ):
                    raise StorageError("存储控制提交已满。", code="store_busy")
                self._control_count += 1
                self._control_bytes += logical_bytes
                self._control.append(job)
            else:
                if (
                    self._ordinary_count >= self._max_inputs
                    or self._ordinary_bytes + logical_bytes > self._max_input_bytes
                ):
                    raise StorageError("存储普通提交已满。", code="store_busy")
                self._ordinary_count += 1
                self._ordinary_bytes += logical_bytes
                self._ordinary.append(job)
            self._condition.notify()
        return await asyncio.shield(future)

    def _begin_close(self) -> None:
        with self._condition:
            self._closing = True
            self._condition.notify()
        self._loop.call_soon_threadsafe(self._notify_change)

    def _run(self) -> None:
        connection: sqlite3.Connection | None = None
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            migrate_if_needed(
                self._path,
                media_retention_days=self._retention_policy.media_retention_days,
                audio_retention_days=self._retention_policy.audio_retention_days,
            )
            connection = sqlite3.connect(self._path)
            self._initialize(connection)
        except (OSError, sqlite3.Error, StorageError) as error:
            failure = self._storage_failure(error)
            self._loop.call_soon_threadsafe(self._ready.set_exception, failure)
        except BaseException as error:
            self._loop.call_soon_threadsafe(self._ready.set_exception, error)
        else:
            self._loop.call_soon_threadsafe(self._ready.set_result, None)
            self._drain(connection)
        finally:
            with self._condition:
                self._connection_closing = True
            try:
                if connection is not None:
                    try:
                        connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                    except sqlite3.Error as checkpoint_error:
                        _logger.warning("关闭前 WAL 截断检查点失败：%s", checkpoint_error)
                    connection.close()
            except sqlite3.Error as error:
                self._loop.call_soon_threadsafe(
                    self._closed.set_exception, self._storage_failure(error)
                )
            else:
                self._loop.call_soon_threadsafe(self._closed.set_result, None)

    def _drain(self, connection: sqlite3.Connection) -> None:
        while True:
            with self._condition:
                self._condition.wait_for(
                    lambda: bool(self._control or self._ordinary) or self._closing
                )
                if not self._control and not self._ordinary:
                    self._connection_closing = True
                    return
                control = bool(self._control)
                job = self._control.popleft() if control else self._ordinary.popleft()
            fatal: BaseException | None = None
            error_to_send: BaseException | None = None
            publish: Callable[[], None] | None = None
            changes_before = connection.total_changes
            try:
                with self._condition:
                    if job.writing and self._failure is not None:
                        raise StorageError(
                            f"权威存储已故障，拒绝排队写入：{self._failure}"
                        ) from self._failure
                publish = job.run(connection)
            except StorageError as error:
                if error.code in {"invalid_record", "unsupported_format"}:
                    self._latch_failure(error)
                error_to_send = error
            except (
                evidence_models.EvidenceInputError,
                SummaryError,
                time_models.TimeError,
                controls_models.ControlError,
                StickerError,
            ) as error:
                error_to_send = error
            except sqlite3.Error as error:
                failure = self._storage_failure(error)
                self._latch_failure(failure)
                error_to_send = failure
            except BaseException as error:
                fatal = error
                error_to_send = error
            finally:
                with self._condition:
                    if control:
                        self._control_count -= 1
                        self._control_bytes -= job.logical_bytes
                    else:
                        self._ordinary_count -= 1
                        self._ordinary_bytes -= job.logical_bytes
            # 先归还队列名额再公布结果，避免 max_inputs=1 时紧随其后的提交误报 store_busy。
            if error_to_send is not None:
                job.fail(error_to_send)
            else:
                assert publish is not None
                if job.writing and connection.total_changes > changes_before:
                    self._loop.call_soon_threadsafe(self._notify_change)
                publish()
            if fatal is not None:
                self._abort_pending(fatal)
                return

    def _abort_pending(self, error: BaseException) -> None:
        self._latch_failure(error)
        with self._condition:
            self._closing = True
            self._connection_closing = True
            pending = (*self._control, *self._ordinary)
            self._control_count -= len(self._control)
            self._control_bytes -= sum(queued.logical_bytes for queued in self._control)
            self._ordinary_count -= len(self._ordinary)
            self._ordinary_bytes -= sum(queued.logical_bytes for queued in self._ordinary)
            self._control.clear()
            self._ordinary.clear()
            self._loop.call_soon_threadsafe(self._notify_change)
            for queued in pending:
                queued.fail(error)

    def _latch_failure(self, failure: BaseException) -> None:
        with self._condition:
            if self._failure is None:
                self._failure = failure
                self._loop.call_soon_threadsafe(self.health.fail, failure)
                self._loop.call_soon_threadsafe(self._notify_change)

    @staticmethod
    def _storage_failure(error: BaseException) -> StorageError:
        if isinstance(error, StorageError):
            return error
        result = StorageError(
            f"权威 SQLite 操作失败（{type(error).__name__}: {error}），原数据库已保留。"
        )
        result.__cause__ = error
        return result

    def check_writing(self) -> None:
        """在事务入口核验当前没有锁存的底层存储故障。"""
        with self._condition:
            if self._failure is not None:
                raise StorageError(
                    f"权威存储已故障，拒绝新的写入：{self._failure}"
                ) from self._failure
