"""管理受限 Python 脚本行动与单次结构化能力调用的完整生命周期。

``ExecutionService`` 负责在接管前预留 Worker 或调用配额、将意图与回执持久化到
``ExecutionJournal``、通过 ``WorkerSession`` 管理隔离进程并通过 ``CallDispatcher``
执行来源轮转与目标串行派发。取消调用方等待不会撤销已接管行动，关闭时会停止新派发、
终止运行中的 Worker 并等待已进入 Provider 的调用完成落盘。
"""

from __future__ import annotations

import asyncio
import logging
import math
from collections import deque
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Literal
from uuid import uuid4

from purrcept_engine.domain.execution.catalog import Catalog
from purrcept_engine.domain.execution.models import (
    ActionOutcome,
    ActionRecord,
    ExecutionBusy,
    ExecutionClosed,
    ExecutionLimitError,
)
from purrcept_engine.domain.execution.ports import ExecutionJournal
from purrcept_engine.domain.execution.providers import (
    CallContext,
    CapabilityImplementation,
    bind_implementations,
)
from purrcept_engine.domain.execution.settings import ExecutionSettings
from purrcept_engine.errors import ConfigError
from purrcept_engine.infrastructure.execution.call_dispatcher import CallDispatcher
from purrcept_engine.infrastructure.execution.state import (
    CapabilityCall,
    ScriptAction,
    StructuredAction,
)
from purrcept_engine.infrastructure.execution.worker_session import WorkerSession
from purrcept_engine.values import ActionProtocolError, JsonObject, decode_object, encode_json


class ExecutionService:
    """隔离脚本 Worker 与结构化能力调用的执行服务所有者（单事件循环使用）。"""

    def __init__(
        self,
        catalog: Catalog,
        implementations: tuple[CapabilityImplementation, ...],
        store: ExecutionJournal,
        settings: ExecutionSettings,
        *,
        scratch_root: Path,
    ) -> None:
        if not scratch_root.is_absolute():
            raise ValueError("行动临时根目录必须是绝对路径。")
        self.implementations = bind_implementations(implementations)
        declarations = {
            binding.declaration.capability_id: binding.declaration
            for binding in catalog.bindings.values()
        }
        if set(declarations) != set(self.implementations):
            raise ConfigError("目录能力与实际实现缺失或多余。")
        if any(
            self.implementations[identifier].declaration != declaration
            for identifier, declaration in declarations.items()
        ):
            raise ConfigError("能力实现与冻结声明不一致。")

        self.catalog = catalog
        self.store = store
        self.settings = settings
        self.scratch_root = scratch_root
        self.actions: dict[str, ScriptAction | StructuredAction] = {}
        self.owned_actions: set[asyncio.Task[ActionRecord]] = set()
        self.owned_calls: set[asyncio.Task[None]] = set()
        self.invocation_releases: dict[str, asyncio.Future[None]] = {}
        self.pending_calls = 0
        self.pending_ordinary = 0
        self.pending_controls = 0
        self.ordinary: dict[str, deque[CapabilityCall]] = {}
        self.rotation: deque[str] = deque()
        self.controls: deque[CapabilityCall] = deque()
        self.ordinary_active = 0
        self.control_active = 0
        self.targets: set[str] = set()
        self.dispatch_timer: asyncio.TimerHandle | None = None
        self.closed = False
        self.close_task: asyncio.Task[None] | None = None
        self.failures: list[BaseException] = []

        self.worker_session = WorkerSession(self)
        self.call_dispatcher = CallDispatcher(self)

    @property
    def pending_resources(self) -> int:
        """返回当前未收尾的行动与能力调用总数。"""
        return len(self.actions) + self.pending_calls

    async def _finish_action(
        self,
        action_id: str,
        *,
        state: ActionOutcome,
        result_json: str | None,
        output: str,
        error: str | None,
    ) -> None:
        await self.store.finish_action(
            action_id, state=state, result_json=result_json, output=output, error=error
        )
        action = await self.store.get_action(action_id)
        if action is None:
            raise RuntimeError("已结束行动缺少权威结果。")
        failures = sum(call.state == "failed" for call in action.calls)
        unknown = sum(call.state == "unknown" for call in action.calls)
        level = logging.ERROR if state in ("failed", "timed_out") and not failures else logging.INFO
        if unknown and level == logging.INFO:
            level = logging.WARNING
        error_note = f"（错误：{error}）" if error else ""
        logging.getLogger(__name__).log(
            level,
            f"[行动完成] 状态={state} 调用={len(action.calls)}项{error_note}",
            extra={
                "action_id": action_id,
                "outcome": state,
                "calls": len(action.calls),
                "failed_calls": failures,
                "unknown_calls": unknown,
                "duration_ms": max(
                    0.0, (action.finished_at or action.created_at) - action.created_at
                )
                * 1000,
            },
        )

    async def execute(
        self,
        source: str,
        *,
        input_id: str | None = None,
        can_start: Callable[[], bool] | None = None,
        presented_call_ids: frozenset[str] = frozenset(),
    ) -> ActionRecord:
        """在隔离 Worker 子进程中执行一次性受限 Python 行动代码并返回持久化的行动记录。

        Note:
            ``can_start`` 仅在实际发送 execute 帧之前复核；取消调用方等待不会终止已接管的行动。
        """
        if self.closed:
            raise ExecutionClosed("执行服务已关闭接管入口。")
        if sum(isinstance(action, ScriptAction) for action in self.actions.values()) >= (
            self.settings.max_workers
        ):
            raise ExecutionBusy("行动 Worker 名额已满。")
        if not isinstance(source, str):
            raise TypeError("行动源码必须是字符串。")
        try:
            source_bytes = len(source.encode("utf-8"))
        except UnicodeEncodeError as error:
            raise ExecutionLimitError("行动源码不是有效 UTF-8。") from error
        if source_bytes > self.settings.source_bytes:
            raise ExecutionLimitError("行动源码超过字节额度。")
        if input_id is not None and (not isinstance(input_id, str) or not input_id):
            raise ValueError("输入关联必须是非空身份。")
        if not isinstance(presented_call_ids, frozenset) or any(
            not isinstance(identity, str) or not identity for identity in presented_call_ids
        ):
            raise ValueError("模型回执交付资格必须是不可变的非空调用身份集合。")

        loop = asyncio.get_running_loop()
        action = ScriptAction(
            uuid4().hex,
            source,
            input_id,
            loop.time() + self.settings.action_seconds,
            can_start,
            asyncio.Queue(maxsize=self.settings.max_calls + 2),
            presented_call_ids=presented_call_ids,
        )
        # 在首次 await 前同步占位，防止并发接管竞态突破 max_workers。
        self.actions[action.action_id] = action
        task = asyncio.create_task(self.run_action(action), name=f"action:{action.action_id}")
        self.owned_actions.add(task)
        task.add_done_callback(self.action_done)
        return await asyncio.shield(task)

    async def invoke(
        self,
        path: str,
        arguments: JsonObject,
        *,
        input_id: str | None = None,
        can_start: Callable[[], bool] | None = None,
        timeout_seconds: float | None = None,
        before_start: Callable[[], Awaitable[float | None]] | None = None,
        on_admitted: Callable[[str], None] | None = None,
    ) -> ActionRecord:
        """直接发起单次结构化能力调用（不启动 Worker），复用统一队列、账本与超时语义。"""
        if self.closed:
            raise ExecutionClosed("执行服务已关闭接管入口。")
        if not isinstance(path, str):
            raise TypeError("能力路径必须是字符串。")
        binding = self.catalog.resolve(path)
        if not isinstance(arguments, dict):
            raise TypeError("能力参数必须是 JSON 对象。")
        encoded = encode_json(arguments)
        if len(encoded) > self.settings.call_arguments_bytes:
            raise ExecutionLimitError("能力参数超过字节额度。")
        frozen_arguments = decode_object(encoded)
        if input_id is not None and (not isinstance(input_id, str) or not input_id):
            raise ValueError("输入关联必须是非空身份。")
        if timeout_seconds is not None and (
            isinstance(timeout_seconds, bool)
            or not isinstance(timeout_seconds, (int, float))
            or not math.isfinite(timeout_seconds)
            or timeout_seconds <= 0
        ):
            raise ValueError("调用等待期限必须是有限正数。")

        loop = asyncio.get_running_loop()
        seconds = min(self.settings.action_seconds, binding.declaration.timeout_seconds)
        if timeout_seconds is not None:
            seconds = min(seconds, timeout_seconds)
        action = StructuredAction(
            uuid4().hex,
            encode_json(
                {"kind": "structured_call", "path": path, "arguments": frozen_arguments}
            ).decode("utf-8"),
            input_id,
            loop.time() + seconds,
            can_start,
            loop.create_future(),
            before_start=before_start,
            start_ready=None if before_start is None else loop.create_future(),
        )
        call = CapabilityCall(
            action,
            1,
            binding,
            frozen_arguments,
            CallContext(f"{action.action_id}:1", action.action_id, action.deadline, input_id),
            not binding.declaration.control,
        )
        if not self.call_dispatcher.reserve_call(call):
            raise ExecutionBusy("能力调用等待名额已满。")
        self.invocation_releases[action.action_id] = loop.create_future()
        self.actions[action.action_id] = action
        task = asyncio.create_task(
            self.run_structured(call, encoded.decode("utf-8")), name=f"call:{action.action_id}"
        )
        self.owned_actions.add(task)
        task.add_done_callback(self.action_done)
        if on_admitted is not None:
            try:
                on_admitted(action.action_id)
            except BaseException as callback_error:
                self.stop(action, "AdmissionCallbackFailed")
                try:
                    await asyncio.shield(task)
                except BaseException as cleanup_error:
                    raise BaseExceptionGroup(
                        "调用身份交接与已接管所有者收尾均失败。", [callback_error, cleanup_error]
                    ) from None
                raise
        return await asyncio.shield(task)

    async def wait_invocation_released(self, action_id: str) -> None:
        """等待指定结构化调用实际释放其执行名额与 Provider 占用。"""
        if not isinstance(action_id, str) or not action_id:
            raise ValueError("调用归还查询必须使用非空行动身份。")
        released = self.invocation_releases.get(action_id)
        if released is not None:
            await asyncio.shield(released)

    async def run_structured(self, call: CapabilityCall, arguments_json: str) -> ActionRecord:
        """持久化结构化调用意图、入队派发并记录首版回执对应的行动终态。"""
        action = call.action
        if not isinstance(action, StructuredAction):
            raise RuntimeError("结构化行动所有者类型错误。")
        admitted = False
        queued = False
        try:
            await self.store.begin_action(
                action.action_id,
                catalog_version=self.catalog.version,
                source=action.source,
                input_id=action.input_id,
            )
            admitted = True
            await self.store.begin_call(
                call.context.call_id,
                action_id=action.action_id,
                sequence=1,
                path=call.binding.path,
                target_id=call.binding.declaration.object_id,
                arguments_json=arguments_json,
            )
            self.call_dispatcher.enqueue(call)
            queued = True
            self.call_dispatcher.dispatch()
            receipt = await action.receipt

            state: ActionOutcome = "completed" if receipt.state == "confirmed" else "failed"
            error = receipt.error
            if action.stop_error is not None:
                state = (
                    "cancelled"
                    if action.stop_error in {"ServiceClosed", "GenerationRevoked"}
                    else "failed"
                )
                error = action.stop_error
            elif action.timed_out or (
                receipt.state == "not_started"
                and asyncio.get_running_loop().time() >= action.deadline
            ):
                state = "timed_out"
            await self._finish_action(
                action.action_id,
                state=state,
                result_json=receipt.result_json,
                output="",
                error=error,
            )
        except BaseException as error:
            self.closed = True
            for owner in self.actions.values():
                self.stop(owner, "ExecutionInternalFailure")
            self.call_dispatcher.dispatch()
            if admitted:
                try:
                    await self._finish_action(
                        action.action_id,
                        state="failed",
                        result_json=None,
                        output="",
                        error=f"{type(error).__name__}: {error}",
                    )
                except BaseException as record_error:
                    raise BaseExceptionGroup(
                        "结构化行动原始故障与权威结束提交均失败。", [error, record_error]
                    ) from None
            raise
        finally:
            action.eligible = False
            self.actions.pop(action.action_id, None)
            if not queued:
                self.call_dispatcher.release_call(call)
        record = await self.store.get_action(action.action_id)
        if record is None:
            raise RuntimeError("已接管结构化行动缺少权威记录。")
        return record

    async def query(self, action_id: str) -> ActionRecord | None:
        """从持久化账本查询行动记录及其逐次能力调用回执。"""
        return await self.store.get_action(action_id)

    def stop_dispatch(self) -> None:
        """立即禁止新的行动与能力派发（已启动的 Provider 仍独立收尾）。"""
        self.closed = True

    async def close(self) -> None:
        """停止新入口、终止活动 Worker 并等待全部在途任务收尾；并发调用共享同一关闭任务。"""
        if self.close_task is None:
            self.stop_dispatch()
            for action in self.actions.values():
                self.stop(action, "ServiceClosed")
            self.call_dispatcher.dispatch()
            self.close_task = asyncio.create_task(self.finish_close())
        await asyncio.shield(self.close_task)

    async def finish_close(self) -> None:
        """等待所有行动与能力任务结束后清理定时器，并统一抛出期间记录的内部异常。"""
        while self.owned_actions or self.owned_calls:
            pending_actions = [task for task in self.owned_actions if not task.done()]
            if pending_actions:
                await asyncio.gather(*pending_actions, return_exceptions=True)
            pending_calls = [task for task in self.owned_calls if not task.done()]
            if pending_calls:
                await asyncio.gather(*pending_calls, return_exceptions=True)
            if (
                not pending_actions
                and not pending_calls
                and (self.owned_actions or self.owned_calls)
            ):
                # 已完成任务的 done_callback 在下一事件循环周期执行，让出一次调度防止空转饥饿。
                await asyncio.sleep(0)
        if self.dispatch_timer is not None:
            self.dispatch_timer.cancel()
            self.dispatch_timer = None
        if self.failures:
            raise BaseExceptionGroup("执行资源收尾期间的原始故障。", self.failures)

    def action_done(self, task: asyncio.Task[ActionRecord]) -> None:
        """回收已结束行动任务的引用，并保留未观察异常供 close 统一上报。"""
        self.owned_actions.discard(task)
        if not task.cancelled() and (error := task.exception()) is not None:
            self.failures.append(error)

    async def run_action(self, action: ScriptAction) -> ActionRecord:
        """执行脚本行动完整流程：落盘意图、启动并握手 Worker、处理调用帧、回收资源与落盘终态。"""
        monitor: asyncio.Task[None] | None = None
        admitted = False
        try:
            await self.store.begin_action(
                action.action_id,
                catalog_version=self.catalog.version,
                source=action.source,
                input_id=action.input_id,
            )
            admitted = True
            if self.closed or asyncio.get_running_loop().time() >= action.deadline:
                action.stop_error = "ServiceClosed" if self.closed else "ActionWallLimit"
            else:
                action.worker = await asyncio.to_thread(self.worker_session.launch)
                self.worker_session.start_reader(action)
                monitor = asyncio.create_task(self.worker_session.monitor(action))
                await self.worker_session.bootstrap(action)
                ready = await action.messages.get()
                if isinstance(ready, BaseException):
                    raise ready
                if ready != {
                    "kind": "ready",
                    "action_id": action.action_id,
                    "catalog_version": self.catalog.version,
                }:
                    raise ActionProtocolError("Worker ready 身份或目录版本不一致。")

                if (
                    self.closed
                    or not action.eligible
                    or asyncio.get_running_loop().time() >= action.deadline
                    or (action.can_start is not None and not action.can_start())
                ):
                    self.stop(action, action.stop_error or "GenerationRevoked")
                else:
                    # 最终资格核验后同步发送 execute 帧，避免 await 间隙被关闭/撤销打断。
                    action.worker.channel.send({"kind": "execute", "action_id": action.action_id})
                    await self.worker_session.frames(action)
        except (ActionProtocolError, EOFError, OSError) as error:
            if action.stop_error is None:
                action.stop_error = f"{type(error).__name__}: {error}"
            if action.worker is not None:
                self.stop(action, action.stop_error)
        except BaseException as error:
            action.failure = error
            self.stop(action, "ExecutionInternalFailure")
        finally:
            action.eligible = False
            self.call_dispatcher.dispatch()
            if action.worker is not None:
                cleanup_error = await self.worker_session.release_worker(
                    action.worker, action, monitor
                )
                if cleanup_error is not None:
                    action.failure = (
                        cleanup_error
                        if action.failure is None
                        else BaseExceptionGroup(
                            "行动及实际资源回收失败。", [action.failure, cleanup_error]
                        )
                    )
                else:
                    self.actions.pop(action.action_id, None)
            else:
                self.actions.pop(action.action_id, None)

        if action.failure is not None:
            if admitted:
                try:
                    await self._finish_action(
                        action.action_id,
                        state="failed",
                        result_json=None,
                        output="" if action.terminal is None else action.terminal.output,
                        error=f"{type(action.failure).__name__}: {action.failure}",
                    )
                except BaseException as record_error:
                    raise BaseExceptionGroup(
                        "行动原始故障与权威结束提交均失败。",
                        [action.failure, record_error],
                    ) from None
            raise action.failure
        if action.stop_error is not None and admitted:
            state: Literal["failed", "timed_out", "cancelled"] = "failed"
            if action.stop_error in {"ActionWallLimit", "WorkerCpuLimit"}:
                state = "timed_out"
            elif action.stop_error in {"ServiceClosed", "GenerationRevoked"}:
                state = "cancelled"
            await self._finish_action(
                action.action_id, state=state, result_json=None, output="", error=action.stop_error
            )
        elif action.terminal is not None:
            terminal = action.terminal
            await self._finish_action(
                action.action_id,
                state=terminal.state,
                result_json=terminal.result_json,
                output=terminal.output,
                error=terminal.error,
            )
        record = await self.store.get_action(action.action_id)
        if record is None:
            raise RuntimeError("已接管行动缺少权威记录。")
        return record

    def stop(self, action: ScriptAction | StructuredAction, reason: str) -> None:
        """撤销行动的新调用资格，若关联 Worker 仍在运行则请求终止其 Job。"""
        action.eligible = False
        action.stop_error = action.stop_error or reason
        if (
            isinstance(action, ScriptAction)
            and action.worker is not None
            and action.worker.process.poll() is None
        ):
            action.worker.process.terminate()


__all__ = ["ExecutionBusy", "ExecutionClosed", "ExecutionLimitError", "ExecutionService"]
