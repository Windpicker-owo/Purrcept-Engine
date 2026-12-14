"""用真实 SDK 布局和临时会话库验证微压缩的前缀稳定性、摘要优先级与超限救援。

模型传输由脚本替代。检查点和书签必须在同一轮成功提交，重启后继续生效。
"""

from dataclasses import replace
from pathlib import Path

import pytest
from purrcept_core.models import (
    ConversationCheckpoint,
    ConversationState,
    Message,
    MessageRole,
    ModelRequest,
    ModelResponse,
    ModelSettings,
    ReminderState,
    TextBlock,
    ToolCallBlock,
    ToolSet,
)
from purrcept_core.models.tools import ToolResult
from test_subject_session import ScriptedBackend, admitted, refresh

from purrcept_engine.app.config import ContextSettings, RetrySettings
from purrcept_engine.domain.context.bookmarks import decode_bookmarks
from purrcept_engine.domain.context.capacity import (
    CapacityAssessment,
    CapacityError,
    GenerationCapacity,
    assess_capacity,
    check_capacity,
)
from purrcept_engine.domain.context.checkpoints import encode_checkpoint
from purrcept_engine.domain.context.delivery import ToolDelivery, ToolDeliveryGate
from purrcept_engine.domain.context.history import (
    HistoryMaintenance,
    HistoryPreparation,
    HistoryToolPruning,
)
from purrcept_engine.domain.subject.session import ContinuousSession, SessionResult
from purrcept_engine.infrastructure.models.compiler import compile_materials
from purrcept_engine.infrastructure.sqlite.store import Store
from purrcept_engine.values import JsonObject

MODEL = "openai/main"
CAPACITY = GenerationCapacity(20_100, 100)


def _check(payload: JsonObject) -> CapacityAssessment:
    return check_capacity(payload, CAPACITY, reserve_fraction=0, trigger=0.7)


def _tool_turn(identity: str, chars: int) -> tuple[Message, ...]:
    return (
        Message.user("读取"),
        Message(MessageRole.ASSISTANT, (ToolCallBlock(identity, "lookup", arguments={}),)),
        Message.tool(identity, "x" * chars, name="lookup"),
        Message.assistant("已读"),
    )


@pytest.mark.parametrize(
    ("chars", "used", "folded"),
    [(2_000, 13_200, False), (5_000, 13_800, False), (8_000, 13_200, True), (8_000, 14_000, False)],
)
def test_anchored_savings_and_first_request_only(chars: int, used: int, folded: bool) -> None:
    """锚点与启发式绝对值相差很大时仍按净收益判断，工具循环中不重新触发。"""
    request = ModelRequest(_tool_turn("old", chars), settings=ModelSettings(max_output_tokens=100))

    def anchored(payload: JsonObject) -> CapacityAssessment:
        actual = _check(payload)
        return replace(
            actual,
            estimate=replace(
                actual.estimate, input_units=used, method="provider-usage-plus-delta-v1"
            ),
            maintenance_due=used >= 14_000,
        )

    pruning = HistoryToolPruning(4, compiler=compile_materials)
    candidate = pruning.prepare(request, model=MODEL, capacity=anchored)
    assert (candidate != request) == folded
    assert pruning.applied == folded

    frozen = HistoryToolPruning(4, compiler=compile_materials)
    assert frozen.prepare(request, model=MODEL, capacity=_check) is request
    assert frozen.prepare(request, model=MODEL, capacity=anchored) is request


def test_pruning_preserves_dispatchable_anchor_when_full_estimate_exceeds_budget() -> None:
    """服务端锚点支持原请求时，不能让可选折叠引入全量估算超限。"""
    request = ModelRequest(_tool_turn("old", 8_000), settings=ModelSettings(max_output_tokens=100))
    measured = replace(request, messages=(*request.messages, Message.user("a" * 81_000)))

    def anchored(payload: JsonObject) -> CapacityAssessment:
        actual = assess_capacity(payload, CAPACITY, reserve_fraction=0, trigger=0.7)
        assert not actual.within_budget
        return replace(
            actual,
            estimate=replace(
                actual.estimate, input_units=13_200, method="provider-usage-plus-delta-v1"
            ),
            maintenance_due=False,
        )

    pruning = HistoryToolPruning(4, compiler=compile_materials)
    assert (
        pruning.prepare(request, model=MODEL, capacity=anchored, measured_request=measured)
        is request
    )
    assert not pruning.applied


@pytest.mark.parametrize(("padding", "rescue"), [(0, False), (74_000, True), (82_000, None)])
def test_pending_delivery_falls_back_before_emergency_pruning(
    padding: int, rescue: bool | None
) -> None:
    """先回退本批工具，引用也超限才突破周期锁，折叠仍超限则拒绝派发。"""
    gate = ToolDeliveryGate(compiler=compile_materials)
    pruning = HistoryToolPruning(4, compiler=compile_materials, allow_proactive=False)
    history = _tool_turn("old", 8_000)
    call = ToolCallBlock("new", "lookup", arguments={})
    result = gate.stage(call, ToolDelivery(ToolResult(content=(TextBlock("z" * 84_000),)), {}))
    request = ModelRequest(
        (
            *history,
            Message.user("读取" + "a" * padding),
            Message(MessageRole.ASSISTANT, (call,)),
            Message(MessageRole.TOOL, (result.to_block(call.id),), name=call.name),
        ),
        settings=ModelSettings(max_output_tokens=100),
    )
    if rescue is None:
        with pytest.raises(CapacityError) as blocked:
            gate.prepare(request, model=MODEL, capacity=_check, history_tools=pruning)
        assert blocked.value.code == "over_capacity"
        return
    prepared = gate.prepare(request, model=MODEL, capacity=_check, history_tools=pruning)
    assert prepared.messages[-1] != request.messages[-1]
    assert (prepared.messages[:4] != history) == rescue
    assert pruning.project(gate.project(request.messages)) == prepared.messages


async def test_microcompact_commit_restart_and_summary_priority(tmp_path: Path) -> None:
    """连续两轮各有大结果移出保护区，失败可重试，提交后跨重启锁定，摘要安装才重置。"""
    path = tmp_path / "history.sqlite3"
    store = await Store.open(path)
    session = ContinuousSession(
        store, "foreground", compiler=compile_materials, can_start=lambda: None
    )
    ok = ModelResponse(Message.assistant("完成"))
    backend = ScriptedBackend((RuntimeError("派发失败"), ok, ok, ok))
    summary = ScriptedBackend((ModelResponse(Message.assistant('{"summary":"已保留结论"}')),))

    async def run(name: str, size: int, prep: HistoryPreparation | None = None) -> SessionResult:
        """每次走真实会话入口，按本轮新增输入控制占用。"""
        return await session.run(
            Message.user("u" * size),
            turn_id=name,
            input_ids=(await admitted(store, name, "输入"),),
            backend=backend,
            evidence=store,
            model=MODEL,
            instructions=(),
            tools=ToolSet(),
            output_tokens=100,
            max_requests=2,
            turn_seconds=30,
            retry=RetrySettings(attempts=1),
            diagnostic_bytes=1024,
            refresh=refresh,
            capacity=_check,
            delivery=ToolDeliveryGate(compiler=compile_materials),
            prepare_history=prep,
        )

    try:
        messages = _tool_turn("first", 8_000) + _tool_turn("second", 8_000)
        messages += (Message.user("旧输入"), Message.assistant("回复")) * 3
        checkpoint = ConversationCheckpoint(
            ConversationState(messages, turn_index=5, turn_boundaries=(4, 8, 10, 12, 14)),
            ReminderState(),
        )
        turn = await store.begin_turn(
            "seed", "foreground", 0, 1, (await admitted(store, "seed", "旧"),)
        )
        original = await store.finish_turn(
            turn, "succeeded", checkpoint_json=encode_checkpoint(checkpoint), bookmarks_json="{}"
        )
        with pytest.raises(RuntimeError, match="派发失败"):
            await run("failed", 36_000)
        assert backend.requests[0].messages[2] != messages[2]
        assert await store.get_session("foreground") == original

        first = await run("first", 36_000)
        assert decode_bookmarks(first.session.bookmarks_json).microcompact_used
        assert first.checkpoint.history.messages[2] == backend.requests[1].messages[2]
        assert first.checkpoint.history.messages[6] == messages[6]
    finally:
        await session.close()
        await store.close()

    store = await Store.open(path)
    session = ContinuousSession(
        store, "foreground", compiler=compile_materials, can_start=lambda: None
    )
    prep = HistoryPreparation(
        store,
        HistoryMaintenance(
            store,
            store,
            summary,
            compiler=compile_materials,
            model=MODEL,
            summary_capacity=_check,
            retry=RetrySettings(attempts=1),
            output_tokens=100,
            diagnostic_bytes=1024,
        ),
        compiler=compile_materials,
        backend=backend,
        model=MODEL,
        assess=lambda payload: assess_capacity(payload, CAPACITY, reserve_fraction=0, trigger=0.7),
        context=ContextSettings(summary_trigger=0.7, protected_turns=2),
    )
    try:
        second = await run("second", 7_600, prep)
        prefix = first.checkpoint.history.messages
        assert second.checkpoint.history.messages[: len(prefix)] == prefix
        assert backend.requests[2].messages[: len(prefix)] == prefix
        assert not summary.requests

        # 再增加约 1,000 tokens。若预览先折叠第二轮，原本应触发的摘要会被跳过。
        third = await run("third", 4_000, prep)
        assert len(summary.requests) == 1
        assert summary.requests[0].messages[6] == messages[6]
        assert "已保留结论" in backend.requests[3].messages[0].text
        assert not decode_bookmarks(third.session.bookmarks_json).microcompact_used
    finally:
        await prep.close()
        await session.close()
        await store.close()
