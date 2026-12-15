"""以真实 Core、SDK 编译/响应转换及临时 Store 验证工具交付门槛。

仅 CompletionCallable 替代最终模型传输；请求布局、顺序、媒体转换、证据
账本和连续检查点均走生产实现。容量规则覆盖完整 SDK payload，不从字符
页长或远端 usage 推断本地额度，测试不会调用网络或设备。
"""

from __future__ import annotations

import base64
import hashlib
import io
import time
from collections import deque
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path

import pytest
import pytest_asyncio
from PIL import Image
from purrcept_core.models import (
    ContentBlock,
    ImageBlock,
    ImageBytes,
    Message,
    SystemInstruction,
    TextBlock,
    ToolCallBlock,
    ToolResultBlock,
    ToolSet,
)
from purrcept_core.models.tools import ToolResult

from purrcept_engine.app.config import RetrySettings
from purrcept_engine.domain.context.bookmarks import PinnedQuote, decode_bookmarks
from purrcept_engine.domain.context.capacity import (
    CapacityError,
    GenerationCapacity,
    check_capacity,
)
from purrcept_engine.domain.context.delivery import ToolDeliveryGate
from purrcept_engine.domain.evidence.models import EvidenceSnapshot, WakeupPlan
from purrcept_engine.domain.execution.models import ActionRecord, CallOutcome
from purrcept_engine.domain.inputs.models import (
    InputContext,
    InputSource,
    InputSubmission,
    MediaAsset,
    MediaReference,
)
from purrcept_engine.domain.model_requests.service import RequestBudget
from purrcept_engine.domain.subject.foreground_tools import ForegroundTools
from purrcept_engine.domain.subject.models import SessionScope
from purrcept_engine.domain.subject.session import (
    CapacityCheck,
    ContinuousSession,
    DynamicState,
    RefreshState,
    SessionResult,
)
from purrcept_engine.errors import StorageError
from purrcept_engine.infrastructure.audio.wav import encode_wav
from purrcept_engine.infrastructure.models.compiler import compile_materials
from purrcept_engine.infrastructure.sqlite.store import Store
from purrcept_engine.serialization import encode
from purrcept_engine.values import JsonObject, JsonValue, decode_object


@pytest_asyncio.fixture
async def store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Store]:
    """每项测试持有独立数据库线程，并在断言失败后也等待真实关闭。"""
    # SDK 导入使用安装包本地价格表，不能因测试编译而下载第三方元数据。
    monkeypatch.setenv("LITELLM_LOCAL_MODEL_COST_MAP", "True")
    database = await Store.open(tmp_path / "engine.sqlite3")
    try:
        yield database
    finally:
        await database.close()


class SDKTransport:
    """记录 SDK 传输的完整参数，返回同一协议的合成 Provider 响应。"""

    def __init__(self, responses: tuple[tuple[ToolCallBlock, ...] | str, ...]) -> None:
        self.responses = deque(responses)
        self.payloads: list[JsonObject] = []

    async def __call__(self, **kwargs: object) -> object:
        self.payloads.append(decode_object(encode(kwargs).encode("utf-8")))
        response = self.responses.popleft()
        if isinstance(response, str):
            message: dict[str, object] = {"role": "assistant", "content": response}
            finish = "stop"
        else:
            message = {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": call.id,
                        "type": "function",
                        "function": {"name": call.name, "arguments": encode(call.arguments)},
                    }
                    for call in response
                ],
            }
            finish = "tool_calls"
        return {
            "id": f"response-{len(self.payloads)}",
            "model": "synthetic",
            "choices": [{"index": 0, "message": message, "finish_reason": finish}],
        }


class Ports:
    """真实 Store 媒体与合成行动端口；所有状态先提交再返回工具。"""

    def __init__(self, store: Store) -> None:
        self.store = store
        self.actions = 0
        self.failure: RuntimeError | None = None

    async def media_blocks(self, media: tuple[MediaReference, ...]) -> tuple[ContentBlock, ...]:
        if self.failure is not None:
            raise self.failure
        blocks: list[ContentBlock] = []
        for reference in media:
            content = await self.store.get_media(reference.media_id)
            assert content is not None
            blocks.append(ImageBlock(ImageBytes(content, reference.media_type)))
        return tuple(blocks)

    async def play_action(self, source: str) -> ActionRecord:
        self.actions += 1
        await self.store.begin_action("actual-action", catalog_version="catalog", source=source)
        outcomes: tuple[CallOutcome, ...] = ("confirmed", "unknown")
        for sequence, state in enumerate(outcomes):
            identity = f"actual-call-{sequence}"
            await self.store.begin_call(
                identity,
                action_id="actual-action",
                sequence=sequence,
                path="world.actual",
                target_id="actual-device",
                arguments_json="{}",
            )
            await self.store.mark_call_started(identity)
            await self.store.record_call_result(
                identity,
                state=state,
                result_json='{"content":"' + "X" * 60_000 + '"}' if sequence == 0 else None,
                error_type=None,
                error=None,
            )
        await self.store.finish_action(
            "actual-action",
            state="completed",
            result_json=encode({"content": "X" * 60_000}) if source == "return large" else "null",
            output="仅留作诊断",
            error=None,
        )
        result = await self.store.get_action("actual-action")
        assert result is not None
        return result

    def wakeup_committed(self) -> None:
        pass


async def source(store: Store, identity: str, text: str) -> None:
    await store.evidence.put_evidence(
        EvidenceSnapshot(
            evidence_id=identity,
            version=1,
            kind="actual-test-source",
            text=text,
            source_json='{"source":"test"}',
            occurred_at=10.0,
        )
    )


async def refresh(budget: RequestBudget) -> DynamicState:
    return DynamicState(f"实际动态尾部，已使用请求 {budget.used}")


async def run(
    store: Store,
    tools: ToolSet,
    delivery: ToolDeliveryGate,
    responses: tuple[tuple[ToolCallBlock, ...] | str, ...],
    *,
    scope: SessionScope = "foreground",
    refresh_state: RefreshState = refresh,
    window: int = 8_000,
    capacity_check: CapacityCheck | None = None,
    turn_id: str = "actual-turn",
    foreground_input: str | None = None,
) -> tuple[SessionResult, SDKTransport]:
    """通过生产会话启动真实 Core 循环，传输和设备资源均由测试局部拥有。"""
    from purrcept_litellm import LiteLLMBackend

    transport = SDKTransport(responses)
    backend = LiteLLMBackend(
        completion=transport,
        default_options={"num_retries": 0, "max_retries": 0, "drop_params": False},
    )
    session = ContinuousSession(
        store,
        scope,
        can_start=lambda: None,
        compiler=compile_materials,
    )
    input_ids: tuple[str, ...] = ()
    if scope == "foreground":
        if foreground_input is None:
            now = datetime.now(UTC)
            admitted = await store.admit(
                InputSubmission(
                    InputSource("test", "test", "test", "text", turn_id),
                    "实际输入",
                    now,
                    now,
                    context=InputContext(minimum_wake=True),
                )
            )
            foreground_input = admitted.input_id
        input_ids = (foreground_input,)
    try:
        result = await session.run(
            Message.user("请核对已存材料。"),
            turn_id=turn_id,
            input_ids=input_ids,
            backend=backend,
            evidence=store,
            model="openai/synthetic",
            instructions=(SystemInstruction.from_text("固定规则与目录必须共同计量。"),),
            tools=tools,
            output_tokens=1000,
            max_requests=8,
            turn_seconds=60,
            retry=RetrySettings(attempts=1),
            diagnostic_bytes=0,
            refresh=refresh_state,
            capacity=capacity_check
            or (lambda payload: check_capacity(payload, GenerationCapacity(window, 1000))),
            delivery=delivery,
        )
        return result, transport
    finally:
        await session.close()


def foreground(store: Store, gate: ToolDeliveryGate, ports: Ports | None = None) -> ForegroundTools:
    active = ports or Ports(store)
    return ForegroundTools(
        store.evidence,
        play_action=active.play_action,
        media_blocks=active.media_blocks,
        wakeup_committed=active.wakeup_committed,
        check=lambda: None,
        delivery=gate,
    )


async def test_pin_quote_requires_active_evidence_and_original_words(store: Store) -> None:
    """压缩恢复只能使用有效证据里的原话和原始时间。"""
    await source(store, "proof", "小雨约在周日见面。")
    quotes: list[PinnedQuote] = []
    ports = Ports(store)
    tools = ForegroundTools(
        store.evidence,
        play_action=ports.play_action,
        media_blocks=ports.media_blocks,
        wakeup_committed=ports.wakeup_committed,
        check=lambda: None,
        on_pin_quote=quotes.append,
    )
    for identity, quote in (("missing", "周日见面"), ("proof", "周一见面")):
        result = await tools.pin_quote(identity, quote)
        assert isinstance(result, ToolResult) and result.is_error
    assert not quotes
    await tools.pin_quote("proof", "周日见面")
    assert len(quotes) == 1 and quotes[0].occurred_at == 10.0
    await store.evidence.revoke_evidence("proof", 1)
    rejected = await tools.pin_quote("proof", "周日见面")
    assert isinstance(rejected, ToolResult) and rejected.is_error and len(quotes) == 1


def delivered(result: SessionResult) -> tuple[ToolResultBlock, ...]:
    """检查最终权威检查点中的工具内容，不从 Provider 字符串推断覆盖。"""
    return tuple(
        block
        for message in result.checkpoint.history.messages
        for block in message.content
        if isinstance(block, ToolResultBlock)
    )


def payload(block: ToolResultBlock) -> JsonObject:
    assert isinstance(block.content[0], TextBlock)
    return decode_object(block.content[0].text.encode("utf-8"))


def obj(value: JsonValue) -> JsonObject:
    assert isinstance(value, dict)
    return value


def items(value: JsonValue) -> list[JsonValue]:
    assert isinstance(value, list)
    return value


async def test_oversized_page_can_retry_and_reused_call_id_does_not_rewrite_history(
    store: Store,
) -> None:
    text = "原文前缀：" + "X" * 60_000
    await source(store, "large", text)
    gate = ToolDeliveryGate(compiler=compile_materials)
    tools = foreground(store, gate)
    result, transport = await run(
        store,
        tools.tools,
        gate,
        (
            (
                ToolCallBlock(
                    "reused", "read_evidence", arguments={"id": "large", "max_chars": 60000}
                ),
            ),
            (ToolCallBlock("reused", "read_evidence", arguments={"id": "large", "max_chars": 32}),),
            (ToolCallBlock("third", "read_evidence", arguments={"id": "large", "max_chars": 16}),),
            "结束",
        ),
    )
    first, second, _ = delivered(result)
    assert first.is_error and not second.is_error
    assert obj(payload(first)["capacity"])["code"] == "over_capacity"
    assert payload(first)["stored_ref"] == {"id": "large", "version": 1}
    assert obj(payload(first)["retry"])["cursor"] is None
    assert "slice_ref" not in payload(first) and "next_cursor" not in payload(first)
    assert obj(payload(second)["item"])["text"] == text[:32]
    first_delivery = obj(items(transport.payloads[1]["messages"])[3])
    later_delivery = obj(items(transport.payloads[3]["messages"])[3])
    assert first_delivery["content"] == later_delivery["content"]
    assert first_delivery["tool_call_id"] == later_delivery["tool_call_id"] == "reused"
    stored = await store.evidence.get_evidence("large")
    assert stored is not None and stored.text == text
    requests = await store.requests_for_turn("foreground", "actual-turn")
    assert len(requests) == 4
    for record, actual in zip(requests, transport.payloads, strict=True):
        assert record.request.materials_json is not None
        expected = obj(decode_object(record.request.materials_json.encode("utf-8"))["payload"])
        assert expected["messages"] == actual["messages"]
        assert expected["tools"] == actual["tools"]

    resumed_gate = ToolDeliveryGate(compiler=compile_materials)
    resumed_tools = foreground(store, resumed_gate)
    resumed, resumed_transport = await run(
        store,
        resumed_tools.tools,
        resumed_gate,
        ("下一批结束",),
        turn_id="resumed-turn",
    )
    assert resumed.checkpoint.history.turn_index == 2
    assert delivered(resumed) == delivered(result)
    restored_first = obj(items(resumed_transport.payloads[0]["messages"])[3])
    assert restored_first["content"] == first_delivery["content"]


async def test_multiple_real_results_and_fresh_tail_are_measured_as_one_request(
    store: Store,
) -> None:
    await source(store, "first", "A" * 8000)
    await source(store, "second", "B" * 8000)
    gate = ToolDeliveryGate(compiler=compile_materials)
    tools = foreground(store, gate)

    async def fresh_tail(budget: RequestBudget) -> DynamicState:
        return DynamicState("F" * (8000 if budget.used else 1))

    result, transport = await run(
        store,
        tools.tools,
        gate,
        (
            (
                ToolCallBlock("one", "read_evidence", arguments={"id": "first"}),
                ToolCallBlock("two", "read_evidence", arguments={"id": "second"}),
            ),
            "结束",
        ),
        refresh_state=fresh_tail,
        window=8_000,
    )
    first, second = delivered(result)
    assert not first.is_error and second.is_error
    assert obj(payload(first)["item"])["text"] == "A" * 8000
    assert payload(second)["stored_ref"] == {"id": "second", "version": 1}
    assessment = check_capacity(transport.payloads[1], GenerationCapacity(8000, 1000))
    assert assessment.within_budget
    assert "F" * 8000 in encode(transport.payloads[1]["messages"])


def png_pixels(size: int) -> bytes:
    """生成可验证的压缩图片，以尺寸而非伪造文件体积改变媒体 token 估计。"""
    buffer = io.BytesIO()
    with Image.new("L", (size, size)) as image:
        image.save(buffer, format="PNG")
    return buffer.getvalue()


@pytest.mark.parametrize("explicit", [False, True])
async def test_action_capacity_receipt_preserves_each_actual_effect_and_saved_original(
    store: Store,
    explicit: bool,
) -> None:
    gate = ToolDeliveryGate(compiler=compile_materials)
    ports = Ports(store)
    tools = foreground(store, gate, ports)
    source_code = "return large" if explicit else "return None"
    result, _ = await run(
        store,
        tools.tools,
        gate,
        ((ToolCallBlock("action", "play_action", arguments={"action_code": source_code}),), "结束"),
    )
    block = delivered(result)[0]
    assert not block.is_error
    receipt = payload(block)
    assert receipt["state"] == "completed"
    calls = [obj(call) for call in items(receipt["calls"])]
    assert [(c["call_id"], c["state"], c["receipt_revision"]) for c in calls] == [
        ("actual-call-0", "confirmed", 1),
        ("actual-call-1", "unknown", 1),
    ]
    assert all("result" not in call for call in calls)
    assert "output" not in receipt and "result" not in receipt
    assert ports.actions == 1 and not gate.presented_call_ids
    if explicit:
        assert obj(receipt["capacity"])["code"] == "over_capacity"
    else:
        assert "capacity" not in receipt
    original = await store.evidence.get_evidence("action_result:actual-action")
    action = await store.get_action("actual-action")
    assert action is not None and original is not None and original.text == encode(action)
    assert action.source == source_code and action.calls[1].state == "unknown"
    assert action.finished_at is not None
    assert "仅留作诊断" in original.text and "X" * 60_000 in original.text
    assert receipt["finished_at"] == datetime.fromtimestamp(action.finished_at, UTC).isoformat()
    assert "finished_at" not in calls[0]
    unknown = action.calls[1]
    assert unknown.finished_at is not None
    assert calls[1]["finished_at"] == datetime.fromtimestamp(unknown.finished_at, UTC).isoformat()


async def test_internal_media_failure_is_not_a_correctable_capacity_receipt(store: Store) -> None:
    await source(store, "source", "原文")
    gate = ToolDeliveryGate(compiler=compile_materials)
    ports = Ports(store)
    ports.failure = RuntimeError("真实媒体内部故障")
    tools = foreground(store, gate, ports)
    with pytest.raises(RuntimeError) as caught:
        await run(
            store,
            tools.tools,
            gate,
            ((ToolCallBlock("read", "read_evidence", arguments={"id": "source"}),), "不会请求"),
        )
    assert caught.value is ports.failure
    assert len(await store.requests_for_turn("foreground", "actual-turn")) == 1


async def test_direct_tools_preserve_registered_parameters_and_explicit_read_version(
    store: Store,
) -> None:
    await source(store, "source", "原文")
    gate = ToolDeliveryGate(compiler=compile_materials)
    tools = foreground(store, gate)
    read = await tools.read_evidence("source")
    assert isinstance(read.content[0], TextBlock) and "原文" in read.content[0].text
    specifications = {spec.name: spec for spec in tools.tools.specs}
    schema = decode_object(encode(specifications["read_evidence"].parameters).encode("utf-8"))
    assert set(obj(schema["properties"])) == {"id", "level", "cursor", "max_chars", "version"}
    action = decode_object(encode(specifications["play_action"].parameters).encode("utf-8"))
    assert set(obj(action["properties"])) == {"action_code"}


async def test_capacity_receipt_itself_cannot_hide_an_unusable_existing_request(
    store: Store,
) -> None:
    await source(store, "source", "X" * 60_000)
    gate = ToolDeliveryGate(compiler=compile_materials)
    tools = foreground(store, gate)

    async def oversized_tail(budget: RequestBudget) -> DynamicState:
        return DynamicState("Z" * (60_000 if budget.used else 1))

    with pytest.raises(CapacityError) as caught:
        await run(
            store,
            tools.tools,
            gate,
            ((ToolCallBlock("read", "read_evidence", arguments={"id": "source"}),), "不会请求"),
            refresh_state=oversized_tail,
        )
    assert caught.value.code == "over_capacity"
    assert len(await store.requests_for_turn("foreground", "actual-turn")) == 1
    snapshot = await store.evidence.get_evidence("source")
    assert snapshot is not None and snapshot.text == "X" * 60_000


async def test_native_media_and_adjacent_tool_order_survive_accepted_delivery(store: Store) -> None:
    """媒体实际 SDK 附件与全部相邻工具结果一并计量，Gate 不自行重排协议。"""
    content = png_pixels(32)
    reference = MediaReference(hashlib.sha256(content).hexdigest(), "image/png", len(content))
    await store.evidence.capture(
        EvidenceSnapshot(
            evidence_id="native",
            version=1,
            kind="known-test-image",
            text="实际媒体来源",
            source_json='{"source":"test"}',
            occurred_at=10.0,
            media=(reference,),
        ),
        (MediaAsset(content, "image/png"),),
    )
    await source(store, "huge", "X" * 60_000)
    gate = ToolDeliveryGate(compiler=compile_materials)
    tools = foreground(store, gate)

    def capacity(payload: JsonObject):
        """原生媒体与相邻回执统一使用内置完整多模态 token 估算。"""
        return check_capacity(payload, GenerationCapacity(8_000, 1000))

    result, transport = await run(
        store,
        tools.tools,
        gate,
        (
            (
                ToolCallBlock("native", "read_evidence", arguments={"id": "native"}),
                ToolCallBlock(
                    "oversized", "read_evidence", arguments={"id": "huge", "max_chars": 60000}
                ),
            ),
            "结束",
        ),
        capacity_check=capacity,
    )
    first, second = delivered(result)
    assert not first.is_error and second.is_error
    assert isinstance(first.content[1], ImageBlock)
    assert isinstance(first.content[1].source, ImageBytes)
    assert first.content[1].source.data == content
    sdk_messages = items(transport.payloads[1]["messages"])
    tool_positions = [
        index for index, message in enumerate(sdk_messages) if obj(message)["role"] == "tool"
    ]
    assert [obj(sdk_messages[index])["tool_call_id"] for index in tool_positions] == [
        "native",
        "oversized",
    ]
    assert tool_positions[1] == tool_positions[0] + 1
    companion = obj(sdk_messages[tool_positions[-1] + 1])
    assert companion["role"] == "user" and "image_url" in encode(companion)
    assert capacity(transport.payloads[1]).within_budget


async def test_action_snapshot_save_failure_keeps_actual_effect_and_original_error(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """不可展开的引用不交付；额外原文保存失败也不能覆盖已发生行动。"""
    gate = ToolDeliveryGate(compiler=compile_materials)
    ports = Ports(store)
    tools = foreground(store, gate, ports)
    failure = StorageError("保存真实结果快照失败", code="input_capacity")

    async def reject(snapshot: EvidenceSnapshot) -> EvidenceSnapshot:
        del snapshot
        raise failure

    monkeypatch.setattr(store.evidence, "put_evidence", reject)
    with pytest.raises(StorageError) as caught:
        await run(
            store,
            tools.tools,
            gate,
            (
                (ToolCallBlock("action", "play_action", arguments={"action_code": "return 1"}),),
                "不会请求",
            ),
        )
    assert caught.value is failure and ports.actions == 1
    action = await store.get_action("actual-action")
    assert action is not None and action.state == "completed"
    assert [call.state for call in action.calls] == ["confirmed", "unknown"]
    assert await store.evidence.get_evidence("action_result:actual-action") is None
    assert len(await store.requests_for_turn("foreground", "actual-turn")) == 1


class WorkPorts(Ports):
    """同一真实行动包含大读取、平台确认和未知发送，保留输入因果关系。"""

    async def play_action(self, source: str) -> ActionRecord:
        self.actions += 1
        await self.store.begin_action(
            "work-action", catalog_version="catalog", source=source, input_id=self.input_id
        )
        calls: tuple[tuple[str, CallOutcome, str, str | None], ...] = (
            ("long-read", "confirmed", '{"max_chars":60000}', encode({"content": "L" * 60_000})),
            (
                "platform-send",
                "confirmed",
                '{"target_id":"qq-scope","text":"实际发送内容"}',
                '{"message_id":"platform-confirmed-42","status":"confirmed"}',
            ),
            ("unknown-send", "unknown", '{"target_id":"qq-scope","text":"未知发送内容"}', None),
        )
        for sequence, (identity, state, arguments, result) in enumerate(calls):
            await self.store.begin_call(
                identity,
                action_id="work-action",
                sequence=sequence,
                path="world.read" if sequence == 0 else "world.send",
                target_id="platform-instance",
                arguments_json=arguments,
            )
            await self.store.mark_call_started(identity)
            await self.store.record_call_result(
                identity, state=state, result_json=result, error_type=None, error=None
            )
        await self.store.finish_action(
            "work-action", state="completed", result_json=calls[0][3], output="", error=None
        )
        action = await self.store.get_action("work-action")
        assert action is not None
        return action

    def __init__(self, store: Store, input_id: str) -> None:
        super().__init__(store)
        self.input_id = input_id


async def actual_work_state(store: Store, budget: RequestBudget) -> DynamicState:
    """使用生产 subject_work 查询和明确宿主入口，不自制轻量调用事实。"""
    return DynamicState.from_payload(
        {
            "material_kind": "engine_committed_state",
            "work": await store.subject_work(),
            "plugin_states": {},
            "request_materials": {},
            "budget": {"used_requests": budget.used, "max_requests": budget.max_requests},
        }
    )


def tail_text(sdk: JsonObject) -> str:
    """读取最终 SDK user 尾部；呈现文本不再承担 JSON 存储协议。"""
    last = obj(items(sdk["messages"])[-1])
    assert last["role"] == "user" and isinstance(last["content"], str)
    assert last["content"].startswith("## 宿主当前状态")
    return last["content"]


def observed_calls(sdk: JsonObject) -> list[JsonObject]:
    """只统计宿主追加的调用观察，排除历史工具正文和临时提醒。"""
    calls: list[JsonObject] = []
    for entry in items(sdk["messages"]):
        message = obj(entry)
        text = message.get("content")
        if message["role"] == "user" and isinstance(text, str) and text.startswith("宿主观察（"):
            update = decode_object(text.split("\n", 1)[1].encode())
            calls.extend(obj(call) for call in items(update.get("calls", [])))
    return calls


async def test_tail_folds_large_arguments_only_with_a_receipt(store: Store) -> None:
    """同一输入受未知调用保护时，大参数只留引用，仍可按回执取回原文。"""
    now = datetime.now(UTC)
    admission = await store.admit(
        InputSubmission(
            InputSource("test", "test", "test", "text", "large-arguments"),
            "核对未决工作",
            now,
            now,
            context=InputContext(minimum_wake=True),
        )
    )
    await store.begin_action(
        "batch", catalog_version="catalog", source="test", input_id=admission.input_id
    )
    limit = encode({"x": "a" * 1016})
    over = encode({"x": "喵" * 339})
    large = encode({"command": "abcd" * 15_000})
    inflight = encode({"x": "z" * 1100})
    assert len(limit.encode()) == 1024 and len(over.encode()) == 1025
    for sequence, arguments in enumerate((limit, over, large, inflight)):
        identity = f"batch:{sequence}"
        await store.begin_call(
            identity,
            action_id="batch",
            sequence=sequence,
            path="world.send",
            target_id="device",
            arguments_json=arguments,
        )
        await store.mark_call_started(identity)
        if arguments != inflight:
            await store.record_call_result(
                identity,
                state="unknown" if arguments == over else "confirmed",
                result_json=None,
                error_type=None,
                error=None,
            )

    gate = ToolDeliveryGate(compiler=compile_materials)
    _, transport = await run(
        store,
        foreground(store, gate).tools,
        gate,
        ("核对状态",),
        refresh_state=lambda budget: actual_work_state(store, budget),
    )
    tail = tail_text(transport.payloads[0])
    assert "batch:" not in tail
    calls = observed_calls(transport.payloads[0])
    assert [call["call_id"] for call in calls] == ["batch:1", "batch:3"]
    assert calls[1]["arguments_json"] == inflight
    assert "arguments_json" not in calls[0]
    assert calls[0]["state"] == "unknown" and calls[1]["state"] == "started"
    assert gate.presented_call_ids == frozenset()
    for ref, expected in (("call:batch:1:1", over), ("call:batch:2:1", large)):
        assert (ref in [c.get("ref") for c in calls]) == (expected == over)
        receipt = await store.evidence.get_evidence(ref)
        assert receipt is not None
        assert obj(decode_object(receipt.text.encode())["call"])["arguments_json"] == expected


async def test_failed_action_result_is_referenced_without_installed_tool_history(
    store: Store,
) -> None:
    """模型尚未收到行动结果就失败时，下一轮不自动重新展开回包或获得已读资格。"""
    now = datetime.now(UTC)
    admission = await store.admit(
        InputSubmission(
            InputSource("test", "test", "test", "text", "failed-source"),
            "此前已经执行的输入",
            now,
            now,
            context=InputContext(minimum_wake=True),
        )
    )
    ports = WorkPorts(store, admission.input_id)
    failed_gate = ToolDeliveryGate(compiler=compile_materials)
    await foreground(store, failed_gate, ports).play_action("actual code")
    turn = await store.begin_turn("failed-before-result", "foreground", 0, 1, (admission.input_id,))
    await store.finish_turn(turn, "failed", error_json='{"error_type":"ModelUnavailableError"}')
    assert (await store.get_session("foreground")).checkpoint_json is None

    gate = ToolDeliveryGate(compiler=compile_materials)
    tools = foreground(store, gate)
    _, transport = await run(
        store,
        tools.tools,
        gate,
        ("新的短输入可以结束",),
        refresh_state=lambda budget: actual_work_state(store, budget),
        turn_id="after-failure",
    )
    tail = tail_text(transport.payloads[0])
    assert '"result_json"' not in tail
    assert "unknown-send" not in tail
    missing = observed_calls(transport.payloads[0])
    assert len(missing) == 1 and missing[0]["state"] == "unknown"
    assert missing[0]["ref"] == "call:unknown-send:1"
    assert "platform-confirmed-42" not in encode(transport.payloads[0])
    assert "L" * 60_000 not in encode(transport.payloads[0])
    assert gate.presented_call_ids == frozenset()

    read_gate = ToolDeliveryGate(compiler=compile_materials)
    _, read_transport = await run(
        store,
        foreground(store, read_gate).tools,
        read_gate,
        (
            (
                ToolCallBlock(
                    "read-old-result",
                    "read_evidence",
                    arguments={
                        "id": "action_result:work-action",
                        "version": 1,
                        "max_chars": 200000,
                    },
                ),
            ),
            "已核对真实原文",
        ),
        refresh_state=lambda budget: actual_work_state(store, budget),
        turn_id="read-failed-result",
        window=200_000,
    )
    assert "platform-confirmed-42" in encode(read_transport.payloads[1])
    assert "L" * 60_000 in encode(read_transport.payloads[1])
    assert read_gate.presented_call_ids == frozenset(("long-read", "platform-send"))
    assert ports.actions == 1


@pytest.mark.parametrize("full_delivery", (False, True))
async def test_current_tail_does_not_duplicate_or_bypass_frozen_action_delivery(
    store: Store, full_delivery: bool
) -> None:
    """同一大读取/平台确认/未知行动跨轮复用，迟到版本仍在实际请求中可见。"""
    now = datetime.now(UTC)
    admission = await store.admit(
        InputSubmission(
            InputSource("test", "test", "test", "text", "work-source"),
            "仍待核对的实际工作",
            now,
            now,
            context=InputContext(minimum_wake=True),
        )
    )
    await store.evidence.plan_wakeup(
        WakeupPlan(
            id="unfinished-plan",
            due=time.time() + 1000,
            reason="未完事项仍须保留真实效果",
            evidence=admission.input_id,
        )
    )
    ports = WorkPorts(store, admission.input_id)
    gate = ToolDeliveryGate(compiler=compile_materials)
    tools = foreground(store, gate, ports)

    async def current(budget: RequestBudget) -> DynamicState:
        return await actual_work_state(store, budget)

    result, transport = await run(
        store,
        tools.tools,
        gate,
        ((ToolCallBlock("work", "play_action", arguments={"action_code": "actual code"}),), "结束"),
        window=200_000 if full_delivery else 8_000,
        foreground_input=admission.input_id,
        refresh_state=current,
    )
    call_material = tail_text(transport.payloads[1])
    assert "unknown-send" not in call_material and "platform-send" not in call_material
    assert not observed_calls(transport.payloads[1])
    receipt = payload(delivered(result)[0])
    calls = [obj(item) for item in items(receipt["calls"])]
    assert [c["call_id"] for c in calls] == ["long-read", "platform-send", "unknown-send"]
    assert calls[2]["state"] == "unknown" and calls[2]["receipt_revision"] == 1
    assert all("result" not in call for call in calls)
    assert gate.presented_call_ids == ({"long-read"} if full_delivery else set())
    transmitted = encode(transport.payloads[1]["messages"])
    assert transmitted.count("L" * 60_000) == (1 if full_delivery else 0)
    assert "platform-confirmed-42" not in transmitted
    original = await store.evidence.get_evidence("action_result:work-action")
    assert original is not None
    page = await store.evidence.read_evidence(original.evidence_id, max_chars=len(original.text))
    assert page.text == original.text and "platform-confirmed-42" in page.text
    if not full_delivery:
        instruction = obj(payload(delivered(result)[0])["retry"])["instruction"]
        assert isinstance(instruction, str) and "平台详细字段尚未交付" in instruction
        assert "result" not in receipt
    else:
        assert receipt["type"] == "ActionReceipt"
        assert obj(receipt["result"])["content"] == "L" * 60_000
        assert "source" not in receipt and "catalog_version" not in receipt
        assert "history" not in calls[1] and "arguments_json" not in calls[1]

    resumed_gate = ToolDeliveryGate(compiler=compile_materials)
    resumed_tools = foreground(store, resumed_gate)
    _, resumed_transport = await run(
        store,
        resumed_tools.tools,
        resumed_gate,
        ("下一批结束",),
        turn_id="work-resumed",
        window=200_000 if full_delivery else 8_000,
        refresh_state=current,
    )
    resumed_calls = tail_text(resumed_transport.payloads[0])
    assert '"result_json"' not in resumed_calls
    assert "unknown-send" not in resumed_calls and not observed_calls(resumed_transport.payloads[0])

    late_result = await store.record_call_result(
        "unknown-send",
        state="confirmed",
        result_json='{"message_id":"platform-late-99","status":"confirmed"}',
        error_type=None,
        error=None,
    )
    late_gate = ToolDeliveryGate(compiler=compile_materials)
    late_tools = foreground(store, late_gate)
    _, late_transport = await run(
        store,
        late_tools.tools,
        late_gate,
        ("核对迟到事实",),
        turn_id="work-late",
        window=200_000 if full_delivery else 8_000,
        refresh_state=current,
    )
    assert "unknown-send" not in tail_text(late_transport.payloads[0])
    updates = observed_calls(late_transport.payloads[0])
    assert len(updates) == 1
    late = updates[0]
    assert late["state"] == "confirmed" and late["receipt_revision"] == 2
    assert "result_json" not in late and late["ref"] == "call:unknown-send:2"
    assert ports.actions == 1
    assert late_result.finished_at is not None
    assert datetime.fromtimestamp(late_result.finished_at, UTC).isoformat() == late["finished_at"]

    if not full_delivery:
        # 真实 bridge 之后才有最新调用原文；旧 action_result 仍固定在未知版。
        await store.feedback.bridge(now=time.time())
        receipt_page = await store.evidence.read_evidence("call:unknown-send:2")
        assert receipt_page.next_cursor is None and "platform-late-99" in receipt_page.text
        receipt_gate = ToolDeliveryGate(compiler=compile_materials)
        receipt_tools = foreground(store, receipt_gate)
        _, receipt_transport = await run(
            store,
            receipt_tools.tools,
            receipt_gate,
            (
                (
                    ToolCallBlock(
                        "late-receipt", "read_evidence", arguments={"id": "call:unknown-send:2"}
                    ),
                ),
                "已读最新原文",
            ),
            turn_id="work-receipt",
            refresh_state=current,
        )
        for sdk in receipt_transport.payloads:
            assert "unknown-send" not in tail_text(sdk)
            assert observed_calls(sdk) == [late]
        assert receipt_gate.presented_call_ids == {"unknown-send"}
        assert "platform-late-99" in encode(receipt_transport.payloads[1]["messages"])


async def test_legacy_audio_receipt_is_projected_before_sdk_delivery_and_original_stays_readable(
    store: Store,
) -> None:
    """真实工具、SDK、检查点和分页都只显示音频引用，权威回执保留完整字节编码。"""
    encoded = base64.b64encode(encode_wav(bytes(32000), 16000)).decode()
    await store.begin_action("legacy-audio", catalog_version="catalog", source="generated locally")
    await store.begin_call(
        "legacy-call",
        action_id="legacy-audio",
        sequence=0,
        path="me.microphone.record",
        target_id="microphone",
        arguments_json="{}",
    )
    await store.mark_call_started("legacy-call")
    await store.record_call_result(
        "legacy-call", state="confirmed", result_json=encode(encoded), error_type=None, error=None
    )
    await store.finish_action(
        "legacy-audio", state="completed", result_json=encode(encoded), output="", error=None
    )
    original = await store.get_action("legacy-audio")
    assert original is not None

    class LegacyPorts(Ports):
        async def play_action(self, source: str) -> ActionRecord:
            """返回已真实提交的旧版音频结果，不执行设备或再合成声音。"""
            assert original is not None
            return original

    gate = ToolDeliveryGate(compiler=compile_materials)
    tools = foreground(store, gate, LegacyPorts(store))
    result, transport = await run(
        store,
        tools.tools,
        gate,
        ((ToolCallBlock("audio", "play_action", arguments={"action_code": "legacy"}),), "内部结束"),
    )
    assert len(transport.payloads) == 2
    assert encoded not in encode(transport.payloads)
    assert "音频编码未交付" in encode(transport.payloads)
    assert encoded not in encode(result.checkpoint)
    saved = await store.evidence.get_evidence("action_result:legacy-audio")
    assert saved is not None and encoded in saved.text
    page = await tools.read_evidence("action_result:legacy-audio", max_chars=8000)
    text = encode(page)
    assert "音频编码未交付" in text and encoded[:200] not in text
    assert await store.get_action("legacy-audio") == original


@pytest.mark.parametrize("return_read", [False, True])
async def test_file_intermediates_preserve_evidence_and_explicit_return(
    store: Store, return_read: bool
) -> None:
    """摘要不能标成全文交付，直接返回整个读回执时正文恰好展示一次。"""
    now = datetime.now(UTC)
    admission = await store.admit(
        InputSubmission(
            InputSource("test", "test", "test", "text", "file-work"),
            "检查文件",
            now,
            now,
            context=InputContext(minimum_wake=True),
        )
    )
    # 仅未决工作会进入动态尾部，保留关联输入以同时检查结果交付标记。
    await store.evidence.plan_wakeup(
        WakeupPlan(
            id="file-plan", due=time.time() + 1000, reason="复核文件", evidence=admission.input_id
        )
    )
    records = {
        "read_file": {"content": "unique-file-content", "version": "v1"},
        "list_dir": {"entries": [{"name": "private-entry"}], "count": 1},
        "search_files": {"matches": [{"snippet": "private-snippet"}], "count": 1},
    }

    class FilePorts(Ports):
        async def play_action(self, source: str) -> ActionRecord:
            await store.begin_action(
                "files", catalog_version="catalog", source=source, input_id=admission.input_id
            )
            for sequence, (name, value) in enumerate(records.items()):
                await store.begin_call(
                    name,
                    action_id="files",
                    sequence=sequence,
                    path="me.workstation." + name,
                    target_id="alias:computer",
                    arguments_json="{}",
                )
                await store.mark_call_started(name)
                await store.record_call_result(
                    name, state="confirmed", result_json=encode(value), error_type=None, error=None
                )
            await store.finish_action(
                "files",
                state="completed",
                output="",
                error=None,
                result_json=encode(records["read_file"] if return_read else {"found": True}),
            )
            action = await store.get_action("files")
            assert action
            return action

    gate = ToolDeliveryGate(compiler=compile_materials)
    tools = foreground(store, gate, FilePorts(store))
    result, transport = await run(
        store,
        tools.tools,
        gate,
        ((ToolCallBlock("files", "play_action", arguments={"action_code": "code"}),), "结束"),
        refresh_state=lambda budget: actual_work_state(store, budget),
        foreground_input=admission.input_id,
        window=32_000,
    )
    receipt = payload(delivered(result)[0])
    transmitted = encode(transport.payloads[1]["messages"])
    assert "private-snippet" not in transmitted and "private-entry" not in transmitted
    assert transmitted.count("unique-file-content") == int(return_read)
    assert gate.presented_call_ids == ({"read_file"} if return_read else set())
    assert not observed_calls(transport.payloads[1])
    assert "read_file" not in tail_text(transport.payloads[1])
    assert receipt["result"] == (records["read_file"] if return_read else {"found": True})
    original = await store.evidence.get_evidence("action_result:files")
    assert original and "unique-file-content" in original.text and "private-entry" in original.text
    assert "private-snippet" in original.text
    description = encode(transport.payloads[0]["tools"])
    assert "urllib.parse" in description and "gather" in description and "tomllib" in description


@pytest.mark.parametrize("mode", ["nested", "partial", "fallback"])
async def test_notebook_anchor_requires_actual_delivery(store: Store, mode: str) -> None:
    """嵌套返回完整笔记时记录锚点，局部字段与容量回退均不登记。"""
    document = {
        "path": "journal.md",
        "version": "v1",
        "range": {"start": 0, "end": 3},
        "slice_ref": "slice:doc",
        "content": "正文",
    }
    if mode == "fallback":
        document["content"] = "x" * 60_000

    class NotebookPorts(Ports):
        async def play_action(self, source: str) -> ActionRecord:
            """保存真实调用与脚本选择的最终结果。"""
            await store.begin_action("book", catalog_version="cat", source=source)
            await store.begin_call(
                "note",
                action_id="book",
                sequence=0,
                path="me.notebook.read",
                target_id="me:notebook",
                arguments_json="{}",
            )
            await store.mark_call_started("note")
            await store.record_call_result(
                "note", state="confirmed", result_json=encode(document), error_type=None, error=None
            )
            chosen = {"path": document["path"]} if mode == "partial" else {"pages": [document]}
            await store.finish_action(
                "book", state="completed", result_json=encode(chosen), output="", error=None
            )
            action = await store.get_action("book")
            assert action
            return action

    gate = ToolDeliveryGate(compiler=compile_materials)
    result, _ = await run(
        store,
        foreground(store, gate, NotebookPorts(store)).tools,
        gate,
        ((ToolCallBlock("book", "play_action", arguments={"action_code": "read"}),), "完成"),
    )
    assert gate.presented_call_ids == ({"note"} if mode == "nested" else set())
    anchors = decode_bookmarks(result.session.bookmarks_json).doc_anchors
    assert [a.slice_ref for a in anchors] == (["slice:doc"] if mode == "nested" else [])
    assert ("capacity" in payload(delivered(result)[0])) == (mode == "fallback")
