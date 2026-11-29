"""简洁的后台活动生命周期管理服务：控制命令、预算计时、受控能力调用与优雅关闭。"""

from __future__ import annotations

import asyncio
import logging
import math
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from typing import Literal
from uuid import uuid4

from purrcept_engine.domain.activities.contracts import (
    ActivityDefinition,
    ActivityDriver,
    ActivityError,
    ActivityInvoker,
    ActivityPort,
    ActivityRecovery,
    ActivityStep,
    ActivityStore,
    RecoveryObservation,
)
from purrcept_engine.domain.activities.models import (
    TERMINAL_STATES,
    ActivityCommand,
    ActivityFeedback,
    ActivityRecord,
    ActivityState,
    CommandCause,
    CommandKind,
    FeedbackKind,
)
from purrcept_engine.domain.execution.models import ActionRecord
from purrcept_engine.domain.execution.record_validation import validate_json
from purrcept_engine.errors import HostStateError
from purrcept_engine.values import JsonObject, decode_object, encode_json

_logger = logging.getLogger(__name__)


def _validate_text(value: object, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ActivityError(f"{name} 必须是非空字符串。", code="activity_arguments")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as error:
        raise ActivityError(f"{name} 不能表示为 UTF-8。", code="activity_arguments") from error
    return value


def _positive_seconds(value: object, name: str) -> float:
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or value <= 0
    ):
        raise ActivityError(f"{name} 必须是正有限数。", code="activity_arguments")
    return float(value)


@dataclass(slots=True)
class _ActivityClock:
    run_generation: int
    used_at_start: float
    started_at: float
    checkpoint_at: float


@dataclass(frozen=True, slots=True)
class _ParsedRequest:
    command_id: str
    command: CommandKind
    activity_id: str | None
    definition: str | None
    goal: str | None
    additional_seconds: float | None
    reason: str | None
    cause: CommandCause = "explicit"
    options_json: str = "{}"


def _parse_request(
    command_id: str,
    command: CommandKind,
    *,
    activity_id: str | None,
    definition: str | None,
    goal: str | None,
    additional_seconds: float | None,
    reason: str | None,
    cause: CommandCause = "explicit",
    instructions: str | None = None,
    capabilities: list[str] | None = None,
) -> _ParsedRequest:
    _validate_text(command_id, "command_id")
    if command not in ("start", "pause", "resume", "end", "adjust", "extend"):
        raise ActivityError("活动命令无效。", code="activity_arguments")
    options: JsonObject = {}
    if instructions is not None:
        options["instructions"] = _validate_text(instructions, "instructions")
    if capabilities is not None:
        if not isinstance(capabilities, list):
            raise ActivityError("capabilities 须为能力路径列表。", code="activity_arguments")
        options["capabilities"] = [_validate_text(path, "capabilities") for path in capabilities]
    if options and command not in ("start", "adjust"):
        raise ActivityError("只有 start/adjust 接受委托选项。", code="activity_arguments")

    if command == "start":
        if activity_id is not None or additional_seconds is not None or reason is not None:
            raise ActivityError(
                "start 不接受 activity_id、追加额度或原因。", code="activity_arguments"
            )
        _validate_text(definition, "definition")
        _validate_text(goal, "goal")
    else:
        _validate_text(activity_id, "activity_id")
        if definition is not None:
            raise ActivityError("后续命令不接受 definition。", code="activity_arguments")
        if command == "adjust":
            if goal is not None or not options:
                _validate_text(goal, "goal")
            if additional_seconds is not None or reason is not None:
                raise ActivityError(
                    "adjust 只接受 goal、instructions 和 capabilities。", code="activity_arguments"
                )
        elif command == "extend":
            if goal is not None:
                raise ActivityError("extend 不接受 goal。", code="activity_arguments")
            additional_seconds = _positive_seconds(additional_seconds, "additional_seconds")
            _validate_text(reason, "reason")
        elif goal is not None or additional_seconds is not None or reason is not None:
            raise ActivityError("该控制只接受 activity_id。", code="activity_arguments")

    return _ParsedRequest(
        command_id=command_id,
        command=command,
        activity_id=activity_id,
        definition=definition,
        goal=goal,
        additional_seconds=additional_seconds,
        reason=reason,
        cause=cause,
        options_json=encode_json(options).decode(),
    )


class ActivityService:
    """单一后台活动状态提交者，负责命令校验、预算计时、受控能力派发与关闭收尾。"""

    def __init__(
        self,
        store: ActivityStore,
        definitions: tuple[ActivityDefinition, ...],
        *,
        max_steps: int,
        max_active: int = 8,
        initial_seconds: float = 3600.0,
        max_remaining_seconds: float = 3600.0,
        checkpoint_seconds: float = 5.0,
        can_start: Callable[[], None] | None = None,
        invoke: ActivityInvoker | None = None,
        wait_invocation_released: Callable[[str], Awaitable[None]] | None = None,
        monotonic: Callable[[], float] = time.monotonic,
        wall_time: Callable[[], float] = time.time,
    ) -> None:
        if isinstance(max_active, bool) or not isinstance(max_active, int) or max_active <= 0:
            raise ValueError("max_active 必须是正整数。")
        if isinstance(max_steps, bool) or not isinstance(max_steps, int) or max_steps <= 0:
            raise ValueError("max_steps 必须是正整数。")
        if (invoke is None) != (wait_invocation_released is None):
            raise ValueError("活动调用与实际资源归还端口必须成对提供。")
        self._initial = _positive_seconds(initial_seconds, "initial_seconds")
        self._maximum = _positive_seconds(max_remaining_seconds, "max_remaining_seconds")
        self._checkpoint = _positive_seconds(checkpoint_seconds, "checkpoint_seconds")
        if self._initial > self._maximum:
            raise ValueError("活动初始预算不能大于最大剩余预算。")

        by_name: dict[str, ActivityDefinition] = {}
        for item in definitions:
            _validate_text(item.definition, "definition")
            if item.definition in by_name:
                raise ValueError(f"活动定义重复：{item.definition}")
            by_name[item.definition] = item

        self._store = store
        self._definitions = by_name
        self._max_active = max_active
        self._max_steps = max_steps
        self._can_start = can_start
        self._invoke = invoke
        self._wait_released = wait_invocation_released
        self._monotonic = monotonic
        self._wall = wall_time

        self._lock = asyncio.Lock()
        self._started = False
        self._closing = False
        self._close_task: asyncio.Task[None] | None = None
        self._drivers: dict[str, ActivityDriver] = {}
        self._ports: dict[str, ActivityPort] = {}
        self._clocks: dict[str, _ActivityClock] = {}
        self._steps: dict[str, set[str]] = {}
        self._release_tasks: set[asyncio.Task[None]] = set()
        self._dispatch_tasks: set[asyncio.Task[None]] = set()
        self._timer_task: asyncio.Task[None] | None = None
        self._reconciled: dict[tuple[str, int], RecoveryObservation] = {}

    @property
    def active_steps(self) -> int:
        return sum(len(items) for items in self._steps.values())

    @property
    def definition_names(self) -> tuple[str, ...]:
        return tuple(sorted(self._definitions))

    async def start(self) -> tuple[ActivityRecord, ...]:
        """启动活动服务：标记上次进程崩溃遗留的活动为 interrupted 并启动计时器。"""
        if self._closing:
            raise HostStateError("活动服务已关闭。")
        if self._started:
            return await self._store.activity_records()
        recovered = await self._store.recover_activities()
        self._started = True
        self._timer_task = asyncio.create_task(self._budget_loop(), name="activity-budget-loop")
        return recovered

    async def close(self) -> None:
        """禁止新步骤，关闭所有驱动、等待在途调用归还并落盘最终计时。"""
        self._closing = True
        if self._close_task is None:
            self._close_task = asyncio.create_task(self._drain_close(), name="activity-close")
        await asyncio.shield(self._close_task)

    async def _drain_close(self) -> None:
        if self._timer_task is not None:
            self._timer_task.cancel()
            await asyncio.gather(self._timer_task, return_exceptions=True)
            self._timer_task = None

        drivers = list(self._drivers.values())
        if drivers:
            results = await asyncio.gather(*(d.close() for d in drivers), return_exceptions=True)
            for item in results:
                if isinstance(item, Exception):
                    _logger.exception("关闭活动驱动失败", exc_info=item)

        if self._dispatch_tasks:
            await asyncio.gather(*tuple(self._dispatch_tasks), return_exceptions=True)
        if self._release_tasks:
            await asyncio.gather(*tuple(self._release_tasks), return_exceptions=True)

        # 结清所有仍在计时的活动，避免关闭丢失最后一段累计用时。
        for activity_id in list(self._clocks):
            try:
                await self._flush_clock(activity_id, stop_clock=True)
            except Exception:
                _logger.exception("关闭时落盘活动计时失败：%s", activity_id)

    async def activities(self) -> tuple[ActivityRecord, ...]:
        """返回当前所有未结束活动的持久化记录。"""
        return await self._store.activity_records()

    async def activity(self, activity_id: str) -> ActivityRecord:
        """按活动身份读取当前快照，不存在时抛出 ActivityError。"""
        record = await self._store.get_activity(activity_id)
        if record is None:
            raise ActivityError(f"活动不存在：{activity_id}", code="activity_not_found")
        return record

    async def command_record(self, command_id: str) -> ActivityCommand | None:
        """查询已登记的控制命令记录。"""
        return await self._store.get_activity_command(command_id)

    async def subject_command(
        self,
        command_id: str,
        command: CommandKind,
        *,
        action_id: str | None = None,
        presented_call_ids: frozenset[str] = frozenset(),
        activity_id: str | None = None,
        definition: str | None = None,
        goal: str | None = None,
        additional_seconds: float | None = None,
        reason: str | None = None,
        instructions: str | None = None,
        capabilities: list[str] | None = None,
    ) -> ActivityCommand | ActivityRecovery:
        """主脑通过 me.activity 调用的控制入口，支持崩溃恢复活动的首次只读核对。"""
        _ = (action_id, presented_call_ids)
        return await self.command(
            command_id,
            command,
            activity_id=activity_id,
            definition=definition,
            goal=goal,
            additional_seconds=additional_seconds,
            reason=reason,
            instructions=instructions,
            capabilities=capabilities,
            allow_reconcile=True,
        )

    async def command(
        self,
        command_id: str,
        command: CommandKind,
        *,
        activity_id: str | None = None,
        definition: str | None = None,
        goal: str | None = None,
        additional_seconds: float | None = None,
        reason: str | None = None,
        cause: CommandCause = "explicit",
        expected_version: int | None = None,
        instructions: str | None = None,
        capabilities: list[str] | None = None,
        allow_reconcile: bool = False,
    ) -> ActivityCommand | ActivityRecovery:
        """校验并提交一条活动控制命令，必要时异步派发给驱动执行。"""
        request = _parse_request(
            command_id,
            command,
            activity_id=activity_id,
            definition=definition,
            goal=goal,
            additional_seconds=additional_seconds,
            reason=reason,
            cause=cause,
            instructions=instructions,
            capabilities=capabilities,
        )
        self._ensure_open()

        # 幂等去重：相同 command_id 且内容一致时直接返回已保存记录。
        existing = await self._store.get_activity_command(request.command_id)
        if existing is not None:
            self._check_idempotent(existing, request)
            return existing

        # 待核对活动（崩溃恢复）在允许核对的首次 resume/end 时返回只读核对结果。
        if request.activity_id is not None and request.command in ("resume", "end"):
            current = await self.activity(request.activity_id)
            if current.needs_reconciliation:
                if not allow_reconcile:
                    raise ActivityError("恢复或结束前需要主脑先完成只读核对。")
                key = (current.activity_id, current.version)
                observation = self._reconciled.get(key)
                if observation is None:
                    driver = self._get_or_create_driver(current)
                    observation = await driver.reconcile(current)
                    self._reconciled[key] = observation
                    return ActivityRecovery(current.activity_id, observation)
                if request.command == "resume" and observation.stopped is not True:
                    raise ActivityError("核对未确认旧执行已停止，不能直接恢复。")

        async with self._lock:
            self._ensure_open()
            existing = await self._store.get_activity_command(request.command_id)
            if existing is not None:
                self._check_idempotent(existing, request)
                return existing

            now = self._wall()
            if request.command == "start":
                record, cmd = await self._admit_start(request, now)
            else:
                assert request.activity_id is not None
                record, cmd = await self._admit_control(
                    request.activity_id, request, now, expected_version=expected_version
                )

            if cmd.command != "extend":
                driver = self._get_or_create_driver(record)
                port = self._ports[record.activity_id]
                self._spawn_dispatch(driver, cmd, port)
            return cmd

    async def _admit_start(
        self, request: _ParsedRequest, now: float
    ) -> tuple[ActivityRecord, ActivityCommand]:
        assert request.definition is not None and request.goal is not None
        spec = self._definitions.get(request.definition)
        if spec is None:
            raise ActivityError(
                f"未登记的活动定义：{request.definition}", code="activity_arguments"
            )
        if request.options_json != "{}" and not spec.accepts_options:
            raise ActivityError("该活动定义不支持委托选项。", code="activity_arguments")

        active = [
            item
            for item in await self._store.activity_records()
            if item.state not in TERMINAL_STATES
        ]
        if len(active) >= self._max_active:
            raise ActivityError("未结束活动数量已达上限。", code="activity_busy")
        if spec.single_instance and any(item.definition == spec.definition for item in active):
            raise ActivityError(f"活动 {spec.definition} 仅允许单实例运行。", code="activity_busy")

        activity_id = f"act_{uuid4().hex}"
        record = ActivityRecord(
            activity_id=activity_id,
            definition=spec.definition,
            goal=request.goal,
            state="running",
            version=1,
            run_generation=1,
            granted_seconds=self._initial,
            used_seconds=0.0,
            checkpoint_at=now,
            clock_running=True,
            timing_incomplete=False,
            needs_reconciliation=False,
            last_command_id=request.command_id,
            work_json="{}",
            progress_json=None,
            created_at=now,
            updated_at=now,
            control_version=1,
            options_json=request.options_json,
        )
        cmd = ActivityCommand(
            command_id=request.command_id,
            activity_id=activity_id,
            command="start",
            definition=spec.definition,
            goal=request.goal,
            additional_seconds=None,
            reason=None,
            cause=request.cause,
            prior_state="paused",
            run_generation=1,
            version=1,
            status="admitted",
            admitted_at=now,
            options_json=request.options_json,
        )
        await self._store.commit_activity(record, expected_version=None, command=cmd)
        self._clocks[activity_id] = _ActivityClock(1, 0.0, self._monotonic(), now)
        return record, cmd

    async def _admit_control(
        self,
        activity_id: str,
        request: _ParsedRequest,
        now: float,
        *,
        expected_version: int | None,
    ) -> tuple[ActivityRecord, ActivityCommand]:
        current = await self.activity(activity_id)
        if expected_version is not None and current.version != expected_version:
            raise ActivityError("活动版本已变化，请重读最新状态。", code="activity_conflict")
        if current.state in TERMINAL_STATES:
            raise ActivityError("已结束活动不能再控制或恢复。")

        in_flight = bool(self._steps.get(activity_id))
        used_seconds = self._current_used(current)
        base = replace(current, used_seconds=used_seconds)
        next_version = current.version + 1

        if request.command == "extend":
            if current.state not in ("paused", "interrupted") or in_flight:
                raise ActivityError("仅允许对已暂停或已中断且无在途步骤的活动追加预算。")
            assert request.additional_seconds is not None
            if base.remaining_seconds + request.additional_seconds > self._maximum:
                raise ActivityError("追加后剩余额度超过上限。", code="activity_budget")
            next_record = replace(
                base,
                version=next_version,
                last_command_id=request.command_id,
                granted_seconds=current.granted_seconds + request.additional_seconds,
                updated_at=now,
            )
            cmd = ActivityCommand(
                command_id=request.command_id,
                activity_id=activity_id,
                command="extend",
                definition=None,
                goal=None,
                additional_seconds=request.additional_seconds,
                reason=request.reason,
                cause=request.cause,
                prior_state=current.state,
                run_generation=current.run_generation,
                version=next_version,
                status="confirmed",
                admitted_at=now,
                confirmed_at=now,
                actual_state=current.state,
                applied=True,
            )
            await self._store.commit_activity(
                next_record, expected_version=current.version, command=cmd
            )
            return next_record, cmd

        next_gen = current.run_generation
        next_state: ActivityState = current.state
        clock_running = current.clock_running

        if request.command == "pause":
            if current.state != "running":
                raise ActivityError("只有运行中的活动可以暂停。")
            next_state = "paused"
            clock_running = False
        elif request.command == "resume":
            if current.state not in ("paused", "interrupted"):
                raise ActivityError("当前状态不能恢复。")
            if in_flight:
                raise ActivityError("活动仍有在途步骤未结束，不能恢复。")
            if base.remaining_seconds <= 0:
                raise ActivityError("活动预算耗尽，须明确追加后再恢复。", code="activity_budget")
            next_state = "running"
            next_gen = current.run_generation + 1
            clock_running = True
        elif request.command == "end":
            next_state = "ended"
            clock_running = False
        elif request.command == "adjust":
            spec = self._definitions.get(current.definition)
            if request.options_json != "{}" and (spec is None or not spec.accepts_options):
                raise ActivityError("该活动定义不支持委托选项。", code="activity_arguments")
            if current.state not in ("running", "paused"):
                raise ActivityError("当前状态不能调整目标。")
            next_state = current.state

        merged_options = (
            encode_json(
                {
                    **decode_object(current.options_json.encode()),
                    **decode_object(request.options_json.encode()),
                }
            ).decode()
            if request.options_json != "{}"
            else current.options_json
        )
        next_record = replace(
            base,
            state=next_state,
            version=next_version,
            control_version=next_version,
            run_generation=next_gen,
            clock_running=clock_running,
            checkpoint_at=now if clock_running else None,
            needs_reconciliation=False,
            last_command_id=request.command_id,
            goal=request.goal if request.goal is not None else current.goal,
            options_json=merged_options,
            updated_at=now,
        )
        cmd = ActivityCommand(
            command_id=request.command_id,
            activity_id=activity_id,
            command=request.command,
            definition=None,
            goal=request.goal,
            additional_seconds=None,
            reason=request.reason,
            cause=request.cause,
            prior_state=current.state,
            run_generation=next_gen,
            version=next_version,
            status="admitted",
            admitted_at=now,
            options_json=request.options_json,
        )
        await self._store.commit_activity(
            next_record, expected_version=current.version, command=cmd
        )
        self._reconciled.pop((activity_id, current.version), None)

        if clock_running:
            self._clocks[activity_id] = _ActivityClock(
                next_gen, next_record.used_seconds, self._monotonic(), now
            )
        else:
            self._clocks.pop(activity_id, None)
        return next_record, cmd

    def _spawn_dispatch(
        self, driver: ActivityDriver, cmd: ActivityCommand, port: ActivityPort
    ) -> None:
        task = asyncio.create_task(
            self._dispatch_to_driver(driver, cmd, port), name=f"activity-cmd-{cmd.command_id}"
        )
        self._dispatch_tasks.add(task)
        task.add_done_callback(self._dispatch_tasks.discard)

    async def _dispatch_to_driver(
        self, driver: ActivityDriver, cmd: ActivityCommand, port: ActivityPort
    ) -> None:
        try:
            acceptance = await driver.accept(cmd, port)
        except Exception as error:
            _logger.exception("活动驱动受理命令失败：%s (%s)", cmd.activity_id, cmd.command)
            await self._update_command_status(
                cmd,
                status="rejected",
                error_type=type(error).__name__,
                error=str(error),
            )
            return
        if acceptance.accepted:
            await self._update_command_status(cmd, status="accepted", accepted_at=self._wall())
        else:
            await self._update_command_status(
                cmd, status="rejected", error_type="DriverRejected", error=acceptance.reason
            )

    async def _update_command_status(
        self,
        cmd: ActivityCommand,
        *,
        status: Literal["accepted", "rejected"],
        accepted_at: float | None = None,
        error_type: str | None = None,
        error: str | None = None,
    ) -> None:
        async with self._lock:
            current = await self._store.get_activity(cmd.activity_id)
            stored = await self._store.get_activity_command(cmd.command_id)
            if current is None or stored is None or stored.status == "confirmed":
                return
            updated_cmd = replace(
                stored,
                status=status,
                accepted_at=accepted_at if accepted_at is not None else stored.accepted_at,
                error_type=error_type,
                error=error,
            )
            await self._store.commit_activity(
                replace(current, version=current.version + 1, updated_at=self._wall()),
                expected_version=current.version,
                command=updated_cmd,
            )

    async def confirm(
        self,
        activity_id: str,
        command_id: str,
        *,
        run_generation: int,
        version: int,
        state: ActivityState,
    ) -> ActivityCommand:
        """记录驱动对控制命令的确认结果；过时命令仅留存历史，不覆盖更新状态。"""
        async with self._lock:
            current = await self.activity(activity_id)
            stored = await self._store.get_activity_command(command_id)
            if stored is None or stored.activity_id != activity_id:
                raise ActivityError("待确认命令不存在。", code="activity_not_found")
            if stored.status == "confirmed":
                return stored

            now = self._wall()
            applied = (
                current.control_version == version
                and current.run_generation == run_generation
                and (
                    current.state not in TERMINAL_STATES
                    or (stored.command == "end" and current.state == "ended")
                )
            )
            updated_cmd = replace(
                stored,
                status="confirmed",
                confirmed_at=now,
                actual_state=state,
                applied=applied,
            )
            next_record = replace(current, version=current.version + 1, updated_at=now)
            if applied:
                clock_running = state == "running"
                used = self._current_used(current)
                next_record = replace(
                    current,
                    state=state,
                    version=current.version + 1,
                    used_seconds=used,
                    clock_running=clock_running,
                    checkpoint_at=now if clock_running else None,
                    updated_at=now,
                )
                if not clock_running:
                    self._clocks.pop(activity_id, None)
            await self._store.commit_activity(
                next_record, expected_version=current.version, command=updated_cmd
            )
            return updated_cmd

    async def checkpoint_work(
        self, activity_id: str, *, run_generation: int, version: int, work_json: str
    ) -> ActivityRecord:
        """在同一运行代次与匹配版本下保存驱动局部工作检查点 JSON。"""
        validate_json(work_json, arguments=True)
        async with self._lock:
            current = await self.activity(activity_id)
            if current.run_generation != run_generation or current.version != version:
                raise ActivityError("活动版本或运行代次已变化。", code="activity_conflict")
            now = self._wall()
            next_record = replace(
                current,
                version=current.version + 1,
                work_json=work_json,
                used_seconds=self._current_used(current),
                updated_at=now,
            )
            await self._store.commit_activity(next_record, expected_version=current.version)
            return next_record

    async def feedback(
        self,
        activity_id: str,
        feedback_id: str,
        kind: FeedbackKind,
        payload_json: str,
        *,
        run_generation: int,
        version: int,
        command_id: str | None = None,
    ) -> ActivityFeedback:
        """提交活动业务反馈；终态反馈（completed/failed/needs_decision）同步推进活动状态。"""
        _validate_text(feedback_id, "feedback_id")
        validate_json(payload_json, arguments=True)
        async with self._lock:
            existing = await self._store.get_activity_feedback(feedback_id)
            if existing is not None:
                return existing
            current = await self.activity(activity_id)
            now = self._wall()
            applied = (
                current.run_generation == run_generation
                and current.control_version == version
                and current.state not in TERMINAL_STATES
            )
            fb = ActivityFeedback(
                feedback_id=feedback_id,
                activity_id=activity_id,
                command_id=command_id,
                run_generation=run_generation,
                version=version,
                kind=kind,
                payload_json=payload_json,
                occurred_at=now,
                applied=applied,
            )
            next_record = replace(current, version=current.version + 1, updated_at=now)
            if applied:
                used = self._current_used(current)
                next_state = current.state
                clock_running = current.clock_running
                if kind == "completed":
                    next_state, clock_running = "completed", False
                elif kind == "failed":
                    next_state, clock_running = "failed", False
                elif kind == "needs_decision":
                    next_state, clock_running = "paused", False
                if not clock_running:
                    self._clocks.pop(activity_id, None)
                next_record = replace(
                    current,
                    state=next_state,
                    version=current.version + 1,
                    used_seconds=used,
                    clock_running=clock_running,
                    checkpoint_at=now if clock_running else None,
                    progress_json=payload_json,
                    updated_at=now,
                )
            await self._store.commit_activity(
                next_record, expected_version=current.version, feedback=fb
            )
            return fb

    async def begin_step(self, activity_id: str, run_generation: int) -> ActivityStep:
        """核验运行状态与剩余预算后分配一个步骤执行凭证。"""
        async with self._lock:
            self._ensure_open()
            if self.active_steps >= self._max_steps:
                raise ActivityError("活动并发步骤数已达上限。", code="activity_busy")
            current = await self.activity(activity_id)
            remaining = self._remaining_seconds(current, run_generation)
            if remaining <= 0:
                raise ActivityError("活动已暂停、结束或预算耗尽。", code="activity_state")
            step_id = f"step_{uuid4().hex}"
            self._steps.setdefault(activity_id, set()).add(step_id)
            return ActivityStep(activity_id, run_generation, step_id, self)

    async def finish_step(self, step: ActivityStep) -> None:
        """释放步骤并发名额（幂等）。"""
        async with self._lock:
            items = self._steps.get(step.activity_id)
            if items is not None:
                items.discard(step.step_id)
                if not items:
                    self._steps.pop(step.activity_id, None)

    async def invoke(
        self,
        activity_id: str,
        path: str,
        arguments: JsonObject,
        *,
        run_generation: int,
        timeout_seconds: float | None = None,
    ) -> ActionRecord:
        """在共享执行器上代表活动执行一次结构化能力调用，并跟踪资源释放。"""
        if self._invoke is None or self._wait_released is None:
            raise ActivityError("当前活动服务未配置能力执行器。", code="activity_unavailable")
        step = await self.begin_step(activity_id, run_generation)
        admitted_action_id: str | None = None

        async def before_start() -> float | None:
            if self._closing:
                return None
            if self._can_start is not None:
                self._can_start()
            current = await self._store.get_activity(activity_id)
            if current is None:
                return None
            remaining = self._remaining_seconds(current, run_generation)
            return remaining if remaining > 0 else None

        def on_admitted(action_id: str) -> None:
            nonlocal admitted_action_id
            admitted_action_id = action_id

        action: ActionRecord | None = None
        released = False
        try:
            action = await self._invoke(
                path,
                arguments,
                input_id=f"activity:{activity_id}",
                before_start=before_start,
                on_admitted=on_admitted,
                timeout_seconds=timeout_seconds,
            )
            if admitted_action_id is not None and all(
                call.state != "unknown" for call in action.calls
            ):
                await self._wait_released(admitted_action_id)
                await self.finish_step(step)
                released = True
            return action
        finally:
            if not released:
                if admitted_action_id is not None:
                    wait_fn = self._wait_released
                    action_id = admitted_action_id

                    async def release_when_done() -> None:
                        try:
                            await wait_fn(action_id)
                        finally:
                            await self.finish_step(step)

                    task = asyncio.create_task(
                        release_when_done(), name=f"activity-release-{action_id}"
                    )
                    self._release_tasks.add(task)
                    task.add_done_callback(self._release_tasks.discard)
                else:
                    await self.finish_step(step)

    async def _budget_loop(self) -> None:
        """定期将运行中活动的累计用时写盘，并在预算耗尽时自动发起暂停。"""
        while not self._closing:
            await asyncio.sleep(self._checkpoint)
            for activity_id in list(self._clocks):
                if self._closing:
                    return
                try:
                    exhausted = await self._flush_clock(activity_id, stop_clock=False)
                    if exhausted:
                        await self.command(
                            f"budget_{uuid4().hex}",
                            "pause",
                            activity_id=activity_id,
                            cause="budget",
                        )
                except ActivityError:
                    pass
                except Exception:
                    _logger.exception("活动预算检查点失败：%s", activity_id)

    async def _flush_clock(self, activity_id: str, *, stop_clock: bool) -> bool:
        async with self._lock:
            clock = self._clocks.get(activity_id)
            if clock is None:
                return False
            current = await self._store.get_activity(activity_id)
            if (
                current is None
                or current.state != "running"
                or current.run_generation != clock.run_generation
            ):
                self._clocks.pop(activity_id, None)
                return False
            used = self._current_used(current)
            exhausted = used >= current.granted_seconds
            now = self._wall()
            next_record = replace(
                current,
                version=current.version + 1,
                used_seconds=used,
                checkpoint_at=None if stop_clock else now,
                clock_running=not stop_clock,
                updated_at=now,
            )
            await self._store.commit_activity(next_record, expected_version=current.version)
            if stop_clock:
                self._clocks.pop(activity_id, None)
            else:
                clock.checkpoint_at = now
            return exhausted

    def _current_used(self, record: ActivityRecord) -> float:
        clock = self._clocks.get(record.activity_id)
        if (
            clock is None
            or not record.clock_running
            or clock.run_generation != record.run_generation
        ):
            return record.used_seconds
        elapsed = max(0.0, self._monotonic() - clock.started_at)
        return max(record.used_seconds, clock.used_at_start + elapsed)

    def _remaining_seconds(self, record: ActivityRecord, run_generation: int) -> float:
        if record.state != "running" or record.run_generation != run_generation:
            return 0.0
        return max(0.0, record.granted_seconds - self._current_used(record))

    def _get_or_create_driver(self, record: ActivityRecord) -> ActivityDriver:
        driver = self._drivers.get(record.activity_id)
        if driver is not None:
            return driver
        spec = self._definitions.get(record.definition)
        if spec is None:
            raise ActivityError(f"活动定义未装配：{record.definition}", code="activity_state")
        port = ActivityPort(self, record.activity_id)
        driver = spec.factory(port)
        self._ports[record.activity_id] = port
        self._drivers[record.activity_id] = driver
        return driver

    def _ensure_open(self) -> None:
        if self._closing:
            raise ActivityError("活动服务正在关闭。", code="activity_closed")
        if not self._started:
            raise HostStateError("活动服务尚未启动。")
        if self._can_start is not None:
            self._can_start()

    @staticmethod
    def _check_idempotent(existing: ActivityCommand, request: _ParsedRequest) -> None:
        if (
            existing.command != request.command
            or (request.activity_id is not None and existing.activity_id != request.activity_id)
            or existing.definition != request.definition
            or existing.goal != request.goal
            or existing.additional_seconds != request.additional_seconds
            or existing.reason != request.reason
            or existing.options_json != request.options_json
        ):
            raise ActivityError("相同 command_id 携带了不同的命令参数。", code="activity_conflict")
