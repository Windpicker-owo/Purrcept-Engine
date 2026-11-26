"""用真实隔离 SQLite 与受控本地驱动验证精简后的后台活动生命周期、预算与崩溃恢复。"""

from __future__ import annotations

import asyncio
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path

import pytest

import purrcept_engine.domain.activities.models as activities_models
from purrcept_engine.domain.activities.contracts import (
    ActivityDefinition,
    ActivityError,
    ActivityPort,
    ActivityRecovery,
    DriverAcceptance,
    RecoveryObservation,
)
from purrcept_engine.domain.activities.models import (
    ActivityCommand,
    ActivityFeedback,
    ActivityRecord,
)
from purrcept_engine.domain.activities.service import ActivityService
from purrcept_engine.errors import HostStateError, StorageError
from purrcept_engine.infrastructure.sqlite import activities as sql


@dataclass(slots=True)
class _Time:
    elapsed: float = 100.0
    utc: float = 1000.0

    def monotonic(self) -> float:
        return self.elapsed

    def wall(self) -> float:
        return self.utc

    def advance(self, seconds: float) -> None:
        self.elapsed += seconds
        self.utc += seconds


class _SqliteStore:
    """测试局部拥有的 SQLite 活动表封装。"""

    def __init__(self, path: Path, clock: _Time) -> None:
        fresh = not path.exists()
        self.connection = sqlite3.connect(path)
        self.connection.execute("PRAGMA foreign_keys=ON")
        if fresh:
            with self.connection:
                for statement in sql.SCHEMA:
                    self.connection.execute(statement)
        self.clock = clock
        self.gate: asyncio.Event | None = None
        self.commit_entered = asyncio.Event()
        self.fail_commit = False
        self.accepted_events: dict[str, asyncio.Event] = {}

    def accepted_event(self, command_id: str) -> asyncio.Event:
        return self.accepted_events.setdefault(command_id, asyncio.Event())

    async def activity_records(self) -> tuple[ActivityRecord, ...]:
        return sql.activity_records(self.connection)

    async def get_activity(self, activity_id: str) -> ActivityRecord | None:
        return sql.get_activity(self.connection, activity_id)

    async def get_activity_command(self, command_id: str) -> ActivityCommand | None:
        return sql.get_activity_command(self.connection, command_id)

    async def get_activity_feedback(self, feedback_id: str) -> ActivityFeedback | None:
        return sql.get_activity_feedback(self.connection, feedback_id)

    async def recover_activities(self) -> tuple[ActivityRecord, ...]:
        return sql.recover_activities(self.connection, now=self.clock.wall())

    async def commit_activity(
        self,
        record: ActivityRecord,
        *,
        expected_version: int | None,
        command: ActivityCommand | None = None,
        feedback: ActivityFeedback | None = None,
    ) -> None:
        self.commit_entered.set()
        if self.gate is not None:
            await self.gate.wait()
        if self.fail_commit:
            raise StorageError("测试权威提交失败。")
        sql.commit_activity(
            self.connection,
            record,
            expected_version=expected_version,
            command=command,
            feedback=feedback,
        )
        if command is not None and command.status != "admitted":
            self.accepted_event(command.command_id).set()


class _Driver:
    def __init__(self, port: ActivityPort) -> None:
        self.port = port
        self.commands: list[ActivityCommand] = []
        self.entered = asyncio.Event()
        self.accept_gate: asyncio.Event | None = None
        self.recovery = RecoveryObservation(True, '{"actual":"stopped"}')
        self.closed = 0
        self.confirm_before_accept = False
        self.confirmed_in_accept = asyncio.Event()

    async def accept(self, command: ActivityCommand, port: ActivityPort) -> DriverAcceptance:
        assert port.activity_id == self.port.activity_id
        self.commands.append(command)
        self.entered.set()
        if self.confirm_before_accept:
            await self.confirm(command, "running")
            self.confirmed_in_accept.set()
        if self.accept_gate is not None and command.command in ("start", "resume", "adjust"):
            await self.accept_gate.wait()
        return DriverAcceptance(True)

    async def reconcile(self, record: ActivityRecord) -> RecoveryObservation:
        assert record.activity_id == self.port.activity_id
        return self.recovery

    async def close(self) -> None:
        self.closed += 1
        if self.accept_gate is not None:
            self.accept_gate.set()

    async def confirm(
        self, command: ActivityCommand, state: activities_models.ActivityState
    ) -> ActivityCommand:
        return await self.port.confirm(
            command.command_id,
            run_generation=command.run_generation,
            version=command.version,
            state=state,
        )


class _Fixture:
    def __init__(
        self,
        path: Path,
        *,
        initial: float = 3600.0,
        maximum: float = 3600.0,
        max_active: int = 8,
        max_steps: int = 4 * 64,
        single_instance: bool = False,
        can_start: Callable[[], None] | None = None,
        checkpoint_seconds: float = 5.0,
    ) -> None:
        self.clock = _Time()
        self.store = _SqliteStore(path, self.clock)
        self.drivers: list[_Driver] = []
        self.accept_gate: asyncio.Event | None = None
        self.confirm_before_accept = False
        self.driver_created = asyncio.Event()
        self.definition = ActivityDefinition("fixture", self.factory, single_instance)
        self.service = ActivityService(
            self.store,
            (self.definition,),
            initial_seconds=initial,
            max_remaining_seconds=maximum,
            max_active=max_active,
            max_steps=max_steps,
            checkpoint_seconds=checkpoint_seconds,
            can_start=can_start,
            monotonic=self.clock.monotonic,
            wall_time=self.clock.wall,
        )

    def factory(self, port: ActivityPort) -> _Driver:
        driver = _Driver(port)
        driver.accept_gate = self.accept_gate
        driver.confirm_before_accept = self.confirm_before_accept
        self.drivers.append(driver)
        self.driver_created.set()
        return driver

    async def start_running(self, command_id: str = "start") -> tuple[ActivityCommand, _Driver]:
        result = await self.service.command(
            command_id, "start", definition="fixture", goal="局部目标"
        )
        assert isinstance(result, ActivityCommand)
        await self.accepted(result)
        driver = next(
            driver for driver in self.drivers if driver.port.activity_id == result.activity_id
        )
        await driver.confirm(result, "running")
        return result, driver

    async def accepted(self, command: ActivityCommand) -> None:
        async with asyncio.timeout(2):
            await self.store.accepted_event(command.command_id).wait()

    async def close(self) -> None:
        try:
            await self.service.close()
        finally:
            self.store.connection.close()


async def test_start_idempotency_and_driver_confirmation(tmp_path: Path) -> None:
    fixture = _Fixture(tmp_path / "activities.sqlite3")
    await fixture.service.start()
    try:
        command = await fixture.service.command(
            "one", "start", definition="fixture", goal="局部目标"
        )
        assert isinstance(command, ActivityCommand)
        assert command.status == "admitted"
        assert command.activity_id.startswith("act_")
        await fixture.accepted(command)
        stored = await fixture.service.command_record("one")
        assert stored is not None and stored.status == "accepted"
        assert (await fixture.service.activity(command.activity_id)).state == "running"
        same = await fixture.service.command("one", "start", definition="fixture", goal="局部目标")
        assert isinstance(same, ActivityCommand) and same.activity_id == command.activity_id
        assert len(fixture.drivers) == 1 and len(fixture.drivers[0].commands) == 1
        with pytest.raises(ActivityError, match="不同"):
            await fixture.service.command("one", "start", definition="fixture", goal="另一目标")
        confirmed = await fixture.drivers[0].confirm(command, "running")
        assert confirmed.status == "confirmed"
        assert (await fixture.service.activity(command.activity_id)).state == "running"
    finally:
        await fixture.close()


async def test_pause_revokes_steps_and_preserves_elapsed_across_extend_and_resume(
    tmp_path: Path,
) -> None:
    fixture = _Fixture(tmp_path / "activities.sqlite3", initial=100, maximum=100)
    await fixture.service.start()
    try:
        command, driver = await fixture.start_running()
        fixture.clock.advance(12)
        step = await fixture.service.begin_step(command.activity_id, command.run_generation)
        pause = await fixture.service.command("pause", "pause", activity_id=command.activity_id)
        assert isinstance(pause, ActivityCommand)
        assert (await fixture.service.activity(command.activity_id)).state == "paused"
        with pytest.raises(ActivityError, match="暂停"):
            await fixture.service.begin_step(command.activity_id, command.run_generation)
        await fixture.accepted(pause)
        await driver.confirm(pause, "paused")
        record = await fixture.service.activity(command.activity_id)
        assert record.used_seconds == 12 and record.remaining_seconds == 88
        with pytest.raises(ActivityError, match="在途"):
            await fixture.service.command(
                "extend",
                "extend",
                activity_id=command.activity_id,
                additional_seconds=10,
                reason="明确核对进展",
            )
        await step.finish()
        fixture.clock.advance(500)
        extension = await fixture.service.command(
            "extend",
            "extend",
            activity_id=command.activity_id,
            additional_seconds=10,
            reason="明确核对进展",
        )
        assert isinstance(extension, ActivityCommand) and extension.status == "confirmed"
        assert (await fixture.service.activity(command.activity_id)).remaining_seconds == 98
        duplicate = await fixture.service.command(
            "extend",
            "extend",
            activity_id=command.activity_id,
            additional_seconds=10,
            reason="明确核对进展",
        )
        assert duplicate == extension
        resume = await fixture.service.command("resume", "resume", activity_id=command.activity_id)
        assert isinstance(resume, ActivityCommand)
        assert resume.run_generation == command.run_generation + 1
        await fixture.accepted(resume)
        await driver.confirm(resume, "running")
        fixture.clock.advance(4)
        pause2 = await fixture.service.command("pause2", "pause", activity_id=command.activity_id)
        assert isinstance(pause2, ActivityCommand)
        assert (await fixture.service.activity(command.activity_id)).used_seconds == 16
    finally:
        await fixture.close()


async def test_late_pause_does_not_overwrite_completion_or_old_resume_revive_end(
    tmp_path: Path,
) -> None:
    fixture = _Fixture(tmp_path / "activities.sqlite3")
    await fixture.service.start()
    try:
        _, driver = await fixture.start_running()
        current = await driver.port.snapshot()
        await driver.port.feedback(
            "done",
            "completed",
            '{"result":"完成"}',
            run_generation=current.run_generation,
            version=current.control_version,
        )
        assert (await driver.port.snapshot()).state == "completed"

        second, other = await fixture.start_running("second")
        pause2 = await fixture.service.command("pause2", "pause", activity_id=second.activity_id)
        assert isinstance(pause2, ActivityCommand)
        await fixture.accepted(pause2)
        await other.confirm(pause2, "paused")
        resume = await fixture.service.command("resume", "resume", activity_id=second.activity_id)
        assert isinstance(resume, ActivityCommand)
        await fixture.accepted(resume)
        end = await fixture.service.command("end", "end", activity_id=second.activity_id)
        assert isinstance(end, ActivityCommand)
        await fixture.accepted(end)
        await other.confirm(end, "ended")
        late = await other.confirm(resume, "running")
        assert late.applied is False
        assert (await other.port.snapshot()).state == "ended"
    finally:
        await fixture.close()


async def test_budget_exhaustion_blocks_steps_and_extend_requires_paused(tmp_path: Path) -> None:
    fixture = _Fixture(
        tmp_path / "activities.sqlite3", initial=10, maximum=10, checkpoint_seconds=0.02
    )
    await fixture.service.start()
    try:
        command, driver = await fixture.start_running()
        fixture.clock.advance(11)
        with pytest.raises(ActivityError, match="耗尽"):
            await fixture.service.begin_step(command.activity_id, command.run_generation)
        # 预算循环自动暂停并落盘累计用时。
        async with asyncio.timeout(2):
            while True:
                if (await driver.port.snapshot()).state == "paused":
                    break
                await asyncio.sleep(0.01)
        current = await driver.port.snapshot()
        assert current.used_seconds == 11 and current.remaining_seconds == 0
        before = len(driver.commands)
        ext = await fixture.service.command(
            "extend",
            "extend",
            activity_id=command.activity_id,
            additional_seconds=10,
            reason="基于实际进展继续",
        )
        assert isinstance(ext, ActivityCommand) and ext.status == "confirmed"
        after = await driver.port.snapshot()
        assert after.state == "paused" and after.remaining_seconds == 9
        assert len(driver.commands) == before
        with pytest.raises(ActivityError, match="上限"):
            await fixture.service.command(
                "too-much",
                "extend",
                activity_id=command.activity_id,
                additional_seconds=2,
                reason="超额",
            )
    finally:
        await fixture.close()


async def test_restart_marks_interrupted_and_requires_subject_reconciliation(
    tmp_path: Path,
) -> None:
    fixture = _Fixture(tmp_path / "activities.sqlite3", initial=100, maximum=100)
    await fixture.service.start()
    try:
        command, _driver = await fixture.start_running()
        fixture.clock.advance(7)
        pause = await fixture.service.command("p", "pause", activity_id=command.activity_id)
        assert isinstance(pause, ActivityCommand)
        await fixture.accepted(pause)
        resume = await fixture.service.command("r", "resume", activity_id=command.activity_id)
        assert isinstance(resume, ActivityCommand)
        await fixture.accepted(resume)
        # 复制最后成功持久化事实模拟崩溃，不让正常 close 结算进入样本。
        copied_path = tmp_path / "restart.sqlite3"
        copy = sqlite3.connect(copied_path)
        fixture.store.connection.backup(copy)
        copy.close()
        fixture.clock.advance(500)

        restarted_store = _SqliteStore(copied_path, fixture.clock)
        rebuilt: list[_Driver] = []

        def factory(port: ActivityPort) -> _Driver:
            rebuilt.append(_Driver(port))
            return rebuilt[-1]

        restarted = ActivityService(
            restarted_store,
            (ActivityDefinition("fixture", factory),),
            max_steps=4 * 64,
            initial_seconds=100,
            max_remaining_seconds=100,
            monotonic=fixture.clock.monotonic,
            wall_time=fixture.clock.wall,
        )
        await restarted.start()
        try:
            recovered = await restarted.activity(command.activity_id)
            assert recovered.state == "interrupted" and recovered.needs_reconciliation
            assert recovered.used_seconds == 7 and recovered.timing_incomplete
            assert len(rebuilt) == 0
            await restarted.command(
                "extend-after-crash",
                "extend",
                activity_id=command.activity_id,
                additional_seconds=5,
                reason="追加不解除核对",
            )
            with pytest.raises(ActivityError, match="核对"):
                await restarted.command(
                    "resume-before-check", "resume", activity_id=command.activity_id
                )
            assert len(rebuilt) == 0
            obs = await restarted.subject_command(
                "reconcile-1", "resume", activity_id=command.activity_id
            )
            assert isinstance(obs, ActivityRecovery) and obs.observation.stopped is True
            assert len(rebuilt) == 1 and rebuilt[0].commands == []
            resumed_cmd = await restarted.subject_command(
                "resume-after-check", "resume", activity_id=command.activity_id
            )
            assert isinstance(resumed_cmd, ActivityCommand)
            async with asyncio.timeout(2):
                await restarted_store.accepted_event(resumed_cmd.command_id).wait()
            await rebuilt[0].confirm(resumed_cmd, "running")
            assert (await restarted.activity(command.activity_id)).remaining_seconds == 98
        finally:
            await restarted.close()
            restarted_store.connection.close()
    finally:
        await fixture.close()


@pytest.mark.parametrize("single_instance", [False, True])
async def test_active_capacity_is_checked_before_factory(
    tmp_path: Path, single_instance: bool
) -> None:
    fixture = _Fixture(
        tmp_path / "activities.sqlite3", max_active=2, single_instance=single_instance
    )
    await fixture.service.start()
    try:
        await fixture.start_running("one")
        if not single_instance:
            await fixture.start_running("two")
        with pytest.raises(ActivityError, match=r"上限|单实例"):
            await fixture.service.command("excess", "start", definition="fixture", goal="目标")
        assert len(fixture.drivers) == (1 if single_instance else 2)
    finally:
        await fixture.close()


async def test_critical_feedback_is_idempotent_and_pauses_on_needs_decision(tmp_path: Path) -> None:
    fixture = _Fixture(tmp_path / "activities.sqlite3")
    await fixture.service.start()
    try:
        command, driver = await fixture.start_running()
        current = await driver.port.snapshot()
        notice = await driver.port.feedback(
            "critical",
            "needs_decision",
            '{"raw":"核对"}',
            run_generation=current.run_generation,
            version=current.control_version,
        )
        same = await driver.port.feedback(
            "critical",
            "needs_decision",
            '{"raw":"核对"}',
            run_generation=current.run_generation,
            version=current.control_version,
        )
        assert same == notice
        assert sql.pending_activity_feedback(fixture.store.connection) == (notice,)
        sql.acknowledge_activity_feedback(fixture.store.connection, "critical")
        assert sql.pending_activity_feedback(fixture.store.connection) == ()
        assert sql.get_activity_feedback(fixture.store.connection, "critical") == notice
        assert (await fixture.service.activity(command.activity_id)).state == "paused"
    finally:
        await fixture.close()


def test_storage_cas_rolls_back_conflicting_command_and_preserves_original(tmp_path: Path) -> None:
    store = _SqliteStore(tmp_path / "activities.sqlite3", _Time())
    try:
        record = ActivityRecord(
            "a",
            "fixture",
            "目标",
            "running",
            1,
            1,
            3600,
            0,
            None,
            False,
            False,
            False,
            "c",
            "{}",
            None,
            1000,
            1000,
        )
        command = ActivityCommand(
            "c",
            "a",
            "start",
            "fixture",
            "目标",
            None,
            None,
            "explicit",
            "paused",
            1,
            1,
            "admitted",
            1000,
        )
        sql.commit_activity(store.connection, record, expected_version=None, command=command)
        with pytest.raises(StorageError, match="身份"):
            sql.commit_activity(
                store.connection,
                replace(record, version=2, goal="不可落盘"),
                expected_version=1,
                command=replace(command, goal="冲突"),
            )
        assert sql.get_activity(store.connection, "a") == record
        assert sql.get_activity_command(store.connection, "c") == command
        with pytest.raises(StorageError, match="版本"):
            sql.commit_activity(store.connection, replace(record, version=3), expected_version=2)
    finally:
        store.connection.close()


async def test_confirmation_precedes_acceptance_without_late_overwrite(tmp_path: Path) -> None:
    """驱动在 accept 返回前真实确认，迟到受理不能把 confirmed 改回 accepted。"""
    fixture = _Fixture(tmp_path / "activities.sqlite3")
    fixture.accept_gate = asyncio.Event()
    fixture.confirm_before_accept = True
    await fixture.service.start()
    try:
        command = await fixture.service.command("early", "start", definition="fixture", goal="目标")
        assert isinstance(command, ActivityCommand)
        async with asyncio.timeout(2):
            await fixture.driver_created.wait()
            driver = fixture.drivers[0]
            await driver.confirmed_in_accept.wait()
        confirmed = await fixture.service.command_record(command.command_id)
        assert confirmed is not None
        assert confirmed.status == "confirmed" and confirmed.actual_state == "running"
        fixture.accept_gate.set()
        await fixture.service.close()
        assert await fixture.service.command_record(command.command_id) == confirmed
        assert driver.closed == 1 and fixture.service.active_steps == 0
    finally:
        await fixture.close()


async def test_pause_control_bypasses_blocked_normal_accept(tmp_path: Path) -> None:
    """普通控制等待不会占暂停入口；旧启动确认不能越过较新的暂停。"""
    fixture = _Fixture(tmp_path / "activities.sqlite3")
    fixture.accept_gate = asyncio.Event()
    await fixture.service.start()
    try:
        start = await fixture.service.command("blocked", "start", definition="fixture", goal="目标")
        assert isinstance(start, ActivityCommand)
        async with asyncio.timeout(2):
            await fixture.driver_created.wait()
            driver = fixture.drivers[0]
            await driver.entered.wait()
        pause = await fixture.service.command("priority", "pause", activity_id=start.activity_id)
        assert isinstance(pause, ActivityCommand)
        await fixture.accepted(pause)
        assert driver.commands[-1].command == "pause" and not fixture.accept_gate.is_set()
        await driver.confirm(pause, "paused")
        late = await driver.confirm(start, "running")
        assert late.applied is False and (await driver.port.snapshot()).state == "paused"
    finally:
        await fixture.close()


async def test_step_capacity_enforces_max_steps_until_finish(tmp_path: Path) -> None:
    """步骤名额达到上限时立即拒绝，真实归还后才允许继续申请。"""
    fixture = _Fixture(tmp_path / "activities.sqlite3", max_steps=1)
    await fixture.service.start()
    command, driver = await fixture.start_running()
    step = None
    try:
        step = await driver.port.begin_step(run_generation=command.run_generation)
        with pytest.raises(ActivityError) as running:
            await driver.port.begin_step(run_generation=command.run_generation)
        assert running.value.code == "activity_busy"
        current = await driver.port.snapshot()
        notice = await driver.port.feedback(
            "while-full",
            "progress",
            '{"actual":"still-running"}',
            run_generation=current.run_generation,
            version=current.control_version,
        )
        assert notice.applied
        await step.finish()
        step = None
        replacement = await driver.port.begin_step(run_generation=command.run_generation)
        await replacement.finish()
    finally:
        if step is not None:
            await step.finish()
        await fixture.close()


async def test_can_start_gate_prevents_new_steps_when_host_closing(tmp_path: Path) -> None:
    """宿主关闭门槛触发后拒绝新步骤，但仍允许收尾反馈与工作检查点。"""
    failure: HostStateError | None = None

    def can_start() -> None:
        if failure is not None:
            raise failure

    fixture = _Fixture(tmp_path / "activities.sqlite3", can_start=can_start)
    await fixture.service.start()
    command, driver = await fixture.start_running()
    try:
        failure = HostStateError("测试宿主已关闭新入口。")
        with pytest.raises(HostStateError) as denied:
            await fixture.service.begin_step(command.activity_id, command.run_generation)
        assert denied.value is failure
        observed = await driver.port.snapshot()
        notice = await driver.port.feedback(
            "closing-result",
            "progress",
            '{"fact":"真实收尾"}',
            run_generation=observed.run_generation,
            version=observed.control_version,
        )
        assert notice.applied is True
        await driver.port.checkpoint(
            run_generation=observed.run_generation,
            version=(await driver.port.snapshot()).version,
            work_json='{"checkpoint":"实际已完成"}',
        )
    finally:
        await fixture.close()
