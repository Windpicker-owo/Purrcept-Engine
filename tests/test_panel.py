"""真实宿主/执行器验证面板控制去重、取消、版本和查询无副作用。"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from pathlib import Path

import pytest
from pydantic import BaseModel, ConfigDict

from purrcept_engine import EngineConfig, EngineHost
from purrcept_engine.app.panel import ControlRequest
from purrcept_engine.domain.controls.models import ControlError
from purrcept_engine.domain.execution.catalog import CapabilityDeclaration, ObjectDeclaration
from purrcept_engine.domain.execution.models import CallOutcome as CallState
from purrcept_engine.domain.execution.providers import CallContext, CallOutcome, FunctionCapability
from purrcept_engine.domain.inputs.models import InputContext, InputSource, InputSubmission
from purrcept_engine.infrastructure.sqlite.inputs import PeerAdmission
from purrcept_engine.infrastructure.sqlite.store import Store
from purrcept_engine.plugin_system.contracts import (
    PluginBlueprint,
    PluginPorts,
    PluginRuntime,
    typed_factory,
)
from purrcept_engine.plugin_system.panels import DevicePanel, PanelControl, PreviewFrame


async def test_chat_keeps_stimulus_signals_without_private_context(tmp_path: Path) -> None:
    """验证空闲心跳和任意插件输入都能分级，私有上下文不随信号投影。"""
    store = await Store.open(tmp_path / "stimuli.sqlite3")
    now = datetime.now(UTC)
    try:
        for source, kind, context, peer in (
            ("subject.idle", "subject.idle", InputContext(minimum_wake=True), None),
            ("garden", "soil", InputContext('{"value":1}', interrupt_generation=True), None),
            ("peer", "message", InputContext(), PeerAdmission("friend")),
        ):
            await store.admit(
                InputSubmission(
                    InputSource(source, "test", "room", kind), "内容", now, now, context=context
                ),
                peer=peer,
            )
        feed = await store.chat_projection()
        inputs = feed["inputs"]
        assert isinstance(inputs, list)
        assert [
            (item["event_kind"], item["minimum_wake"], item["disposition"])
            for item in inputs
            if isinstance(item, dict)
        ] == [("subject.idle", True, None), ("soil", True, None), ("message", False, "observe")]
        assert "value" not in str(inputs)
    finally:
        await store.close()


async def test_chat_projects_only_confirmed_expressions(tmp_path: Path) -> None:
    """尝试、半途停止和素材合成都保留行动记录；聊天正文只认已确认表达。"""
    store = await Store.open(tmp_path / "chat.sqlite3")
    try:
        await store.begin_action(
            "action", catalog_version="catalog", source="source", input_id=None
        )
        calls: list[tuple[str, str, CallState, str]] = [
            ("qq", "send", "failed", "null"),
            ("qq", "send", "unknown", "null"),
            ("qq", "send", "confirmed", "{}"),
            ("microphone", "record", "confirmed", '"local.wav"'),
            ("microphone", "speak", "confirmed", '{"completed":false}'),
            ("microphone", "speak", "confirmed", '{"completed":true}'),
            ("chat", "send", "confirmed", '{"delivery_state":"queued"}'),
        ]
        for sequence, (target, name, state, result) in enumerate(calls):
            identity = str(sequence)
            await store.begin_call(
                identity,
                action_id="action",
                sequence=sequence,
                path=f"me.custom.{name}",
                target_id=f"instance:{target}",
                arguments_json='{"text":"你好"}',
            )
            await store.mark_call_started(identity)
            await store.record_call_result(
                identity, state=state, result_json=result, error_type=None, error=None
            )
        feed = await store.chat_projection(limit=10)
        actions = feed["actions"]
        assert isinstance(actions, list) and isinstance(actions[0], dict)
        replies = actions[0]["replies"]
        assert isinstance(replies, list)
        assert [r["call_id"] for r in replies if isinstance(r, dict)] == ["2", "5", "6"]
        recorded = actions[0]["calls"]
        assert isinstance(recorded, list) and len(recorded) == len(calls)
    finally:
        await store.close()


class _Empty(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


def _host(tmp_path: Path, *, release: asyncio.Event | None = None, instance_id: str = "local"):
    """测试能力只产生本地计数，保持真正的 Host/Journal/Provider 生命周期。"""
    calls: list[str] = []
    revision = ["1"]
    entered = asyncio.Event()

    def declare(instance_id: str, settings: _Empty, base_dir: Path) -> PluginBlueprint:
        del settings, base_dir
        declaration = CapabilityDeclaration(
            "local.control",
            "local",
            "control",
            "执行本地控制。",
            _Empty,
            10.0,
            "await {path}()",
            control=True,
        )

        async def build(ports: PluginPorts) -> PluginRuntime:
            del ports

            async def invoke(parameters: _Empty, context: CallContext) -> CallOutcome:
                del parameters
                calls.append(context.call_id)
                entered.set()
                if release is not None:
                    await release.wait()
                return CallOutcome("confirmed", {"actual": "done"})

            return PluginRuntime(
                (FunctionCapability(declaration, invoke),),
                snapshot=lambda: {"revision": revision[0]},
                panel=DevicePanel(
                    "computer",
                    (PanelControl("connect", "连接电脑", declaration.capability_id),),
                    lambda: revision[0],
                    lambda: PreviewFrame(b"cached", "image/jpeg", 1.0),
                ),
            )

        return PluginBlueprint(
            (ObjectDeclaration("local", "test", "本地测试", "subject"),), (declaration,), build
        )

    config = EngineConfig.validate(
        {
            "host": {"data_dir": tmp_path},
            "console": False,
            "models": {
                "model": {
                    "kind": "generation",
                    "model": "openai/test",
                    "api_base": "http://127.0.0.1:9999/v1",
                    "api_key": "synthetic",
                    "context_window": 100_000,
                    "max_output_tokens": 1000,
                }
            },
            "subject": {"foreground": "model"},
            "plugins": [{"instance_id": instance_id, "entry": "local"}],
        },
        base_dir=tmp_path,
    )
    return (
        EngineHost(config, plugin_factories={"local": typed_factory(_Empty, declare)}),
        calls,
        revision,
        entered,
    )


def _request(host: EngineHost, identity: str, *, revision: str = "1", operation: str = "connect"):
    return ControlRequest(
        request_id=identity,
        instance_id=host.query().instance_id,
        target="local",
        operation=operation,
        expected_revision=revision,
    )


async def test_subject_named_plugin_keeps_its_original_shortcut(tmp_path: Path) -> None:
    """宿主新增选项不能截获恰好名为 subject 的第三方插件普通快捷操作。"""
    host, calls, _, _ = _host(tmp_path, instance_id="subject")
    await host.start()
    try:
        request = _request(host, "named-plugin").model_copy(update={"target": "subject"})
        record = await host.submit_control(request)
        assert record.state == "finished" and record.action_id is not None and len(calls) == 1
    finally:
        await host.close()


async def test_snapshot_preview_and_repeated_query_do_not_open_devices(tmp_path: Path) -> None:
    host, calls, _, _ = _host(tmp_path)
    await host.start()
    try:
        first = await host.query_panel()
        second = await host.query_panel()
        assert first["instance_id"] == second["instance_id"]
        assert first["pending_inputs"] == [] and first["recent_actions"] == []
        assert host.query_preview("local") == PreviewFrame(b"cached", "image/jpeg", 1.0)
        assert calls == []
    finally:
        await host.close()


async def test_human_review_uses_control_identity_without_replaying_action(tmp_path: Path) -> None:
    """真实 Worker 行动只执行一次；评价持久化与控制重传使用同一宿主。"""
    host, calls, _, _ = _host(tmp_path)
    await host.start()
    try:
        actual = await host.execute("from world import me\nawait me.test.control()")
        assert actual.state == "completed" and len(actual.calls) == 1, actual
        detail = await host.query_review(actual.action_id)
        assert detail is not None and isinstance(detail["revision"], str)
        request = ControlRequest(
            request_id="human-review",
            instance_id=host.query().instance_id,
            target="action:" + actual.action_id,
            operation="review",
            expected_revision=detail["revision"],
            arguments={"rating": "bad", "comment": "先询问，再操作。"},
        )
        saved = await host.submit_control(request)
        assert saved.state == "finished" and saved.error is None
        assert await host.submit_control(request) == saved
        reviewed = await host.query_review(actual.action_id)
        assert reviewed is not None and isinstance(reviewed["feedback"], list)
        assert len(reviewed["feedback"]) == 1
        assert len(calls) == 1
        invalid = await host.submit_control(
            request.model_copy(
                update={
                    "request_id": "invalid-rating",
                    "arguments": {"rating": "unknown"},
                }
            )
        )
        assert invalid.state == "rejected"
    finally:
        await host.close()


async def test_disconnect_of_observer_does_not_repeat_or_cancel_control(tmp_path: Path) -> None:
    release = asyncio.Event()
    host, calls, _, entered = _host(tmp_path, release=release)
    await host.start()
    observer = asyncio.create_task(host.submit_control(_request(host, "once")))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        observer.cancel()
        with pytest.raises(asyncio.CancelledError):
            await observer
        duplicate = asyncio.create_task(host.submit_control(_request(host, "once")))
        release.set()
        result = await asyncio.wait_for(duplicate, 5)
        assert result.state == "finished" and result.action_id is not None
        assert await host.submit_control(_request(host, "once")) == result
        actual = await host.query_control("once")
        assert actual is not None and actual["action"] is not None
        assert len(calls) == 1
        with pytest.raises(ControlError, match="不同请求"):
            await host.submit_control(_request(host, "once", revision="2"))
    finally:
        release.set()
        await host.close()


async def test_stale_revision_and_arbitrary_action_are_rejected_without_effect(
    tmp_path: Path,
) -> None:
    host, calls, revision, _ = _host(tmp_path)
    await host.start()
    try:
        revision[0] = "2"
        result = await host.submit_control(_request(host, "stale"))
        assert result.state == "rejected" and result.error_code == "stale_revision"
        result = await host.submit_control(
            _request(host, "python", revision="2", operation="execute")
        )
        assert result.state == "rejected" and result.error_code == "control_target"
        assert calls == []
        assert (await host.query_panel())["authority_available"] is True
        with pytest.raises(ControlError, match="过期"):
            await host.submit_control(
                ControlRequest(
                    request_id="old",
                    instance_id="old-instance",
                    target="local",
                    operation="connect",
                    expected_revision="2",
                )
            )
    finally:
        await host.close()


async def test_reopen_preserves_control_identity_without_replaying(tmp_path: Path) -> None:
    path = tmp_path / "engine.sqlite3"
    store = await Store.open(path)
    try:
        record, fresh = await store.controls.admit("one", "instance", {"operation": "connect"})
        assert fresh and record.state == "admitted"
        with pytest.raises(ControlError, match="不同请求"):
            await store.controls.admit("one", "instance", {"operation": "disconnect"})
        assert store.authority_available
    finally:
        await store.close()
    reopened = await Store.open(path)
    try:
        retained = await reopened.controls.get("one")
        assert retained is not None and retained.state == "interrupted"
        same, fresh = await reopened.controls.admit("one", "instance", {"operation": "connect"})
        assert not fresh and same == retained
        assert await reopened.pending() == ()
    finally:
        await reopened.close()
