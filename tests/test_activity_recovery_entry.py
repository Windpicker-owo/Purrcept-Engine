"""通过两次真实宿主启动和 Worker 验证主脑活动崩溃恢复核对与后续决定。

本地驱动只记录显式控制和只读核对，不连接设备或模型。重启后的首次模型控制
先返回只读核对材料，后续新调用在核对确认已停止后才允许恢复，或随时允许结束；
普通宿主控制不能绕过主脑只读核对。
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from pathlib import Path

import pytest
from purrcept_core.models import (
    Message,
    MessageRole,
    ModelEventSink,
    ModelRequest,
    ModelResponse,
    TextBlock,
    ToolCallBlock,
    ToolResultBlock,
)
from pydantic import BaseModel, ConfigDict

from purrcept_engine import EngineConfig, EngineHost, InputSource, InputSubmission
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
    ActivityRecord,
    ActivityState,
)
from purrcept_engine.domain.activities.service import ActivityService
from purrcept_engine.infrastructure.sqlite.store import Store
from purrcept_engine.plugin_system.contracts import (
    PluginBlueprint,
    PluginFactory,
    PluginPorts,
    PluginRuntime,
    typed_factory,
)
from purrcept_engine.values import JsonObject, decode_object


class _Settings(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


class _Driver:
    def __init__(self, port: ActivityPort, fixture: _Fixture) -> None:
        self.port = port
        self.fixture = fixture
        fixture.drivers.append(self)

    async def accept(self, command: ActivityCommand, port: ActivityPort) -> DriverAcceptance:
        self.fixture.commands.append(command)
        if command.command == "end" and self.fixture.end_release is not None:
            await self.fixture.end_release.wait()
        states: dict[str, ActivityState] = {"start": "running", "resume": "running", "end": "ended"}
        await port.confirm(
            command.command_id,
            run_generation=command.run_generation,
            version=command.version,
            state=states[command.command],
        )
        self.fixture.confirmed.set()
        return DriverAcceptance(True)

    async def reconcile(self, record: ActivityRecord) -> RecoveryObservation:
        assert record.activity_id == self.port.activity_id
        self.fixture.observations.append(record)
        self.fixture.observation_started.set()
        if self.fixture.observation_release is not None:
            await self.fixture.observation_release.wait()
        return RecoveryObservation(
            self.fixture.stopped, '{"actual":"local driver has no running task","work":"saved"}'
        )

    async def close(self) -> None:
        self.fixture.closed += 1


class _Fixture:
    def __init__(self, *, stopped: bool | None = True) -> None:
        self.stopped = stopped
        self.drivers: list[_Driver] = []
        self.commands: list[ActivityCommand] = []
        self.observations: list[ActivityRecord] = []
        self.closed = 0
        self.confirmed = asyncio.Event()
        self.observation_started = asyncio.Event()
        self.observation_release: asyncio.Event | None = None
        self.end_release: asyncio.Event | None = None

    def factory(self) -> PluginFactory:
        def declare(instance_id: str, settings: _Settings, base_dir: Path) -> PluginBlueprint:
            del instance_id, settings, base_dir

            def driver(port: ActivityPort) -> _Driver:
                return _Driver(port, self)

            async def build(ports: PluginPorts) -> PluginRuntime:
                del ports
                return PluginRuntime(())

            return PluginBlueprint(
                (), (), build, activities=(ActivityDefinition("local-task", driver),)
            )

        return typed_factory(_Settings, declare)


def _config(directory: Path) -> EngineConfig:
    raw: dict[str, object] = {
        "host": {"data_dir": directory},
        "console": False,
        "models": {
            "local": {
                "kind": "generation",
                "model": "openai/test",
                "api_base": "http://127.0.0.1:9999/v1",
                "api_key": "synthetic",
                "context_window": 100000,
                "max_output_tokens": 1000,
            }
        },
        "subject": {"foreground": "local", "attention_batch_seconds": 0.0},
        "plugins": [{"instance_id": "fixture", "entry": "local", "config": {}}],
    }
    return EngineConfig.validate(raw, base_dir=directory)


async def _create(directory: Path) -> tuple[str, ActivityRecord]:
    first = _Fixture()
    host = EngineHost(_config(directory), plugin_factories={"local": first.factory()})
    await host.start()
    try:
        command = await host.control_activity("start", definition="local-task", goal="继续已存工作")
        async with asyncio.timeout(5):
            await first.confirmed.wait()
        current = await host.query_activity(command.activity_id)
        assert current is not None and current.state == "running"
        await first.drivers[0].port.checkpoint(
            run_generation=current.run_generation,
            version=current.version,
            work_json='{"checkpoint":"saved","side_effects":1}',
        )
    finally:
        await host.close()
    return command.activity_id, current


def _action(request: ModelRequest, identity: str) -> JsonObject:
    for message in request.messages:
        for block in message.content:
            if isinstance(block, ToolResultBlock) and block.tool_call_id == identity:
                content = block.content[0]
                assert isinstance(content, TextBlock)
                return decode_object(content.text.encode("utf-8"))
    raise AssertionError("实际模型请求缺少完整活动行动结果。")


def _material(request: ModelRequest, identity: str) -> JsonObject:
    action = _action(request, identity)
    calls = action["calls"]
    assert isinstance(calls, list) and len(calls) == 1
    call = calls[0]
    assert isinstance(call, dict)
    assert "result" not in call
    result = action.get("result")
    assert isinstance(result, dict)
    return result


def _call(identity: str, command: str, activity_id: str) -> ToolCallBlock:
    return ToolCallBlock(
        identity,
        "play_action",
        arguments={
            "action_code": "from world import me\n"
            f"return await me.activity(command={command!r}, activity_id={activity_id!r})"
        },
    )


class _Backend:
    def __init__(self, activity_id: str, decision: str) -> None:
        self.activity_id = activity_id
        self.decision = decision
        self.requests: list[ModelRequest] = []
        self.host: EngineHost | None = None
        self.material: JsonObject | None = None
        self.decision_action: JsonObject | None = None

    async def generate(
        self, request: ModelRequest, *, model: str, emit: ModelEventSink | None = None
    ) -> ModelResponse:
        del model, emit
        self.requests.append(request)
        if len(self.requests) == 1:
            command, identity = "resume", "observe"
        elif len(self.requests) == 2:
            self.material = _material(request, "observe")
            assert self.material["command"] is None and self.material["decision_required"] is True
            assert self.host is not None
            with pytest.raises(ActivityError, match="核对"):
                await self.host.control_activity("resume", activity_id=self.activity_id)
            command, identity = self.decision, "decide"
        elif len(self.requests) == 3:
            self.decision_action = _action(request, "decide")
            return ModelResponse(
                Message.assistant("核对材料与明确选择已交回，确认仍以实际驱动为准。")
            )
        else:
            raise AssertionError("活动样例出现了未安排的模型请求。")
        return ModelResponse(
            Message(
                MessageRole.ASSISTANT,
                (_call(identity, command, self.activity_id),),
            )
        )


async def _submit(host: EngineHost) -> None:
    now = datetime.now(UTC)
    admission = await host.submit(
        InputSubmission(
            InputSource("local", "account", "dialog", "text", "decision"), "核对活动", now, now
        )
    )
    async with asyncio.timeout(10):
        while True:
            record = await host.query_input(admission.input_id)
            assert record is not None
            if record.state == "processed":
                result = await host.query_processing(admission.input_id)
                assert result is not None and result.stage == "processed"
                return
            await asyncio.sleep(0.01)


@pytest.mark.parametrize("decision", ["resume", "end"])
async def test_model_recovery_delivers_actual_evidence_before_new_decision(
    tmp_path: Path, decision: str
) -> None:
    activity_id, original = await _create(tmp_path)
    fixture = _Fixture()
    backend = _Backend(activity_id, decision)
    host = EngineHost(
        _config(tmp_path),
        plugin_factories={"local": fixture.factory()},
        generation_backends={"local": backend},
    )
    backend.host = host
    await host.start()
    try:
        assert fixture.drivers == [] and fixture.observations == []
        recovered = await host.query_activity(activity_id)
        assert recovered is not None and recovered.needs_reconciliation
        with pytest.raises(ActivityError, match="核对"):
            await host.control_activity("resume", activity_id=activity_id)
        assert fixture.drivers == []

        await _submit(host)
        material = backend.material
        assert material is not None
        assert material["command"] is None and material["decision_required"] is True
        assert material["reconciliation"] == {
            "stopped": True,
            "evidence_json": '{"actual":"local driver has no running task","work":"saved"}',
        }
        assert backend.decision_action is not None
        calls = backend.decision_action["calls"]
        assert isinstance(calls, list) and len(calls) == 1
        assert isinstance(calls[0], dict) and calls[0]["state"] == "confirmed"
        async with asyncio.timeout(5):
            await fixture.confirmed.wait()
        final = await host.query_activity(activity_id)
        assert final is not None and final.state == ("running" if decision == "resume" else "ended")
        assert [command.command for command in fixture.commands] == [decision]
        assert len(fixture.observations) == 1
        assert final.work_json == '{"checkpoint":"saved","side_effects":1}'
        assert final.granted_seconds == original.granted_seconds
        assert final.used_seconds >= original.used_seconds
        assert final.run_generation == recovered.run_generation + (decision == "resume")
    finally:
        await host.close()


async def _restarted_service(
    directory: Path, *, stopped: bool | None = True
) -> tuple[ActivityService, Store, _Fixture, str]:
    initial = _Fixture()
    store = await Store.open(directory / "activities.sqlite3")
    service = ActivityService(
        store,
        (ActivityDefinition("local-task", lambda port: _Driver(port, initial)),),
        max_steps=4,
        initial_seconds=10,
        max_remaining_seconds=20,
    )
    await service.start()
    command = await service.command("start", "start", definition="local-task", goal="保留工作")
    assert isinstance(command, ActivityCommand)
    async with asyncio.timeout(5):
        await initial.confirmed.wait()
    await service.close()
    await store.close()

    resumed = _Fixture(stopped=stopped)
    store = await Store.open(directory / "activities.sqlite3")
    service = ActivityService(
        store,
        (ActivityDefinition("local-task", lambda port: _Driver(port, resumed)),),
        max_steps=4,
        initial_seconds=10,
        max_remaining_seconds=20,
    )
    await service.start()
    return service, store, resumed, command.activity_id


async def test_state_change_invalidates_readonly_recovery_before_decision(tmp_path: Path) -> None:
    """活动版本因追加预算变化后，需要重新核对后才能继续恢复。"""
    service, store, fixture, activity_id = await _restarted_service(tmp_path)
    try:
        first = await service.subject_command(
            "read:1", "resume", action_id="read", activity_id=activity_id
        )
        assert isinstance(first, ActivityRecovery)
        await service.command(
            "extend",
            "extend",
            activity_id=activity_id,
            additional_seconds=1,
            reason="追加不采用旧核对",
        )
        again = await service.subject_command(
            "decision:1",
            "resume",
            action_id="decision",
            activity_id=activity_id,
        )
        assert isinstance(again, ActivityRecovery)
        assert len(fixture.observations) == 2 and fixture.commands == []
    finally:
        await service.close()
        await store.close()


@pytest.mark.parametrize("stopped", [False, None])
async def test_unconfirmed_stop_rejects_resume_but_allows_end(
    tmp_path: Path, stopped: bool | None
) -> None:
    """核对未确认旧执行停止时拒绝 resume，但允许显式 end。"""
    service, store, fixture, activity_id = await _restarted_service(tmp_path, stopped=stopped)
    try:
        first = await service.subject_command("obs", "resume", activity_id=activity_id)
        assert isinstance(first, ActivityRecovery) and first.observation.stopped is stopped
        with pytest.raises(ActivityError, match="未确认旧执行已停止"):
            await service.subject_command("try-resume", "resume", activity_id=activity_id)
        assert fixture.commands == []

        ended = await service.subject_command("do-end", "end", activity_id=activity_id)
        assert isinstance(ended, ActivityCommand)
        async with asyncio.timeout(5):
            await fixture.confirmed.wait()
        final = await service.activity(activity_id)
        assert final.state == "ended"
        assert [cmd.command for cmd in fixture.commands] == ["end"]
    finally:
        await service.close()
        await store.close()
