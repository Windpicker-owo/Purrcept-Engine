"""工具结果容量交付闸门与动态尾部调用去重（按 call_id + receipt_revision 追踪）。"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Literal

from purrcept_core.models import (
    Message,
    MessageRole,
    ModelRequest,
    TextBlock,
    ToolCallBlock,
    ToolResultBlock,
)
from purrcept_core.models.tools import ToolResult

from purrcept_engine.domain.context.capacity import CapacityAssessment, CapacityError
from purrcept_engine.domain.context.presentation import render_host_state
from purrcept_engine.domain.evidence.models import EvidencePage
from purrcept_engine.domain.model_requests.ports import MaterialCompiler
from purrcept_engine.serialization import encode
from purrcept_engine.values import JsonObject, JsonValue, decode_object

if TYPE_CHECKING:
    from purrcept_engine.domain.context.history import HistoryMedia, HistoryToolPruning

_TAIL_ARGUMENTS_MAX_BYTES = 1024

type CapacityCheck = Callable[[JsonObject], CapacityAssessment]
type DeliveryMode = Literal["full_tool_message", "reference_only"]


@dataclass(frozen=True, slots=True)
class ToolDelivery:
    """工具产出的完整结果及容量不足时可回退的紧凑引用回执。"""

    result: ToolResult
    fallback: dict[str, object]
    failure_is_error: bool = True
    presented_calls: frozenset[str] = field(default=frozenset(), kw_only=True)


@dataclass(frozen=True, slots=True)
class _PendingDelivery:
    call: ToolCallBlock
    original: Message
    proposal: ToolDelivery


@dataclass(frozen=True, slots=True)
class _FrozenDelivery:
    position: int
    original: Message
    delivered: Message


def presented_evidence_calls(page: EvidencePage) -> frozenset[str]:
    """从完整交付的 action_result / call_receipt 证据页中提取已确认的 call_id 集合。"""
    snapshot = page.snapshot
    if page.level != "evidence" or page.text != snapshot.text:
        return frozenset()
    source = decode_object(snapshot.source_json.encode("utf-8"))
    if snapshot.kind == "action_result":
        if source.get("source") != "actual_action_result":
            raise RuntimeError("行动结果缺少真实内部来源。")
        payload = decode_object(snapshot.text.encode("utf-8"))
        if payload.get("action_id") != source.get("action_id"):
            raise RuntimeError("行动结果正文与来源身份不一致。")
        calls = payload.get("calls")
        if not isinstance(calls, list):
            raise RuntimeError("行动结果没有完整调用记录。")
    elif snapshot.kind == "call_receipt":
        payload = decode_object(snapshot.text.encode("utf-8"))
        call = payload.get("call")
        if payload.get("source") != "actual_call_receipt" or not isinstance(call, dict):
            raise RuntimeError("调用原文缺少真实内部来源。")
        if call.get("call_id") != source.get("call_id"):
            raise RuntimeError("调用原文与来源身份不一致。")
        calls = [call]
    else:
        return frozenset()
    identities: set[str] = set()
    for call in calls:
        if not isinstance(call, dict) or not isinstance(call.get("call_id"), str):
            raise RuntimeError("真实回执调用身份无效。")
        if call.get("state") == "confirmed" and call.get("result_json") is not None:
            identities.add(str(call["call_id"]))
    return frozenset(identities)


def evidence_fallback(page: EvidencePage, *, cursor: str | None) -> dict[str, object]:
    """构造容量不足时返回给模型的证据引用回执，提示使用更小 max_chars 重读。"""
    snapshot = page.snapshot
    reference = {"id": snapshot.evidence_id, "version": snapshot.version}
    return {
        "delivery": "not_delivered",
        "stored_ref": reference,
        "derived": False,
        "level": page.level,
        "retry": {
            "tool": "read_evidence",
            "id": reference["id"],
            "version": reference["version"],
            "cursor": cursor,
            "level": "evidence",
            "instruction": "使用更小的 max_chars 重读原页；正文与媒体均未获得阅读覆盖。",
        },
    }


def _capacity_details(error: CapacityError) -> dict[str, object]:
    result: dict[str, object] = {
        "code": error.code,
        "reason": str(error),
        "scope": "complete_next_request",
    }
    if error.assessment is not None:
        assessment = error.assessment
        result.update(
            input_units=assessment.estimate.input_units,
            input_budget=assessment.input_budget,
            method=assessment.estimate.method,
            unit=assessment.estimate.unit,
        )
    return result


def _collect_delivered_calls(messages: tuple[Message, ...]) -> set[tuple[str, int]]:
    """扫描历史工具消息，收集已以完整正文交付给模型的 (call_id, receipt_revision) 集合。"""
    full: set[tuple[str, int]] = set()
    for message in messages:
        if message.role is not MessageRole.TOOL or message.name not in (
            "play_action",
            "read_evidence",
        ):
            continue
        for block in message.content:
            if not isinstance(block, ToolResultBlock) or block.is_error or not block.content:
                continue
            first = block.content[0]
            if not isinstance(first, TextBlock):
                continue
            try:
                payload = decode_object(first.text.encode("utf-8"))
            except ValueError:
                continue
            if message.name == "play_action":
                if payload.get("type") in ("ActionReceipt", "ActionRecord"):
                    _add_call_keys(full, payload.get("calls"))
            elif (
                payload.get("level") == "evidence"
                and payload.get("next_cursor") is None
                and isinstance(item := payload.get("item"), dict)
                and item.get("kind") in ("action_result", "call_receipt")
                and isinstance(span := payload.get("range"), dict)
                and span.get("unit") == "characters"
                and span.get("start") == 0
                and isinstance(body := item.get("text"), str)
            ):
                try:
                    original = decode_object(body.encode("utf-8"))
                except ValueError:
                    continue
                if item["kind"] == "action_result":
                    _add_call_keys(full, original.get("calls"))
                elif isinstance(call := original.get("call"), dict):
                    _add_call_keys(full, [call])
    return full


def _add_call_keys(target: set[tuple[str, int]], calls: JsonValue) -> None:
    if not isinstance(calls, list):
        return
    for item in calls:
        if not isinstance(item, dict) or item.get("summary_only") is True:
            continue
        call_id = item.get("call_id")
        revision = item.get("receipt_revision")
        if (
            isinstance(call_id, str)
            and isinstance(revision, int)
            and not isinstance(revision, bool)
        ):
            target.add((call_id, revision))


class ToolDeliveryGate:
    """在每次请求前根据模型容量决定工具结果以完整正文还是紧凑引用交付，并去重动态尾部。"""

    def __init__(self, *, compiler: MaterialCompiler) -> None:
        self.compiler = compiler
        self._pending: list[_PendingDelivery] = []
        self._frozen: list[_FrozenDelivery] = []
        self._sent_prefix = 0
        self._awaiting_presentation: list[tuple[Message, frozenset[str]]] = []
        self._presented_call_ids: set[str] = set()

    @property
    def presented_call_ids(self) -> frozenset[str]:
        return frozenset(self._presented_call_ids)

    def stage(self, call: ToolCallBlock, proposal: ToolDelivery) -> ToolResult:
        """暂存一次工具执行的完整交付候选与容量回退方案。"""
        if proposal.result.is_error:
            raise ValueError("输入错误不能登记为原文交付候选。")
        original = Message(MessageRole.TOOL, (proposal.result.to_block(call.id),), name=call.name)
        self._pending.append(_PendingDelivery(call, original, proposal))
        return proposal.result

    def project(self, messages: tuple[Message, ...]) -> tuple[Message, ...]:
        """将已冻结的容量回退投影回消息历史，确保后续请求与最终检查点保持一致。"""
        projected = list(messages)
        for decision in self._frozen:
            position = decision.position
            if position >= len(projected) or projected[position] not in (
                decision.original,
                decision.delivered,
            ):
                raise RuntimeError("Core 工具历史与已冻结交付位置不一致。")
            projected[position] = decision.delivered
        return tuple(projected)

    def sent(self, request: ModelRequest) -> None:
        """请求成功派发后冻结已发送前缀并确认本批已呈现调用身份。"""
        self._sent_prefix = len(request.messages)
        for message, identities in self._awaiting_presentation:
            if message not in request.messages:
                raise RuntimeError("真实回执呈现证明不在实际模型请求中。")
            self._presented_call_ids.update(identities)
        self._awaiting_presentation.clear()

    def prepare(
        self,
        request: ModelRequest,
        *,
        model: str,
        capacity: CapacityCheck,
        host_state: JsonObject | None = None,
        reminder_key: str | None = None,
        history_media: HistoryMedia | None = None,
        history_tools: HistoryToolPruning | None = None,
    ) -> ModelRequest:
        """冻结历史投影并优先回退本批工具结果，引用仍超限时才救援旧历史。"""

        def project_tail(candidate: ModelRequest) -> ModelRequest:
            # 折叠证据正文可能改变回执可见性，候选和原请求各自重算尾部。
            return self._project_tail(candidate, host_state, reminder_key)

        current = replace(request, messages=self.project(request.messages))
        if history_media is not None:
            current = history_media.prepare(
                current,
                model=model,
                measured_request=project_tail(current),
            )
        if not self._pending:
            if history_tools is not None:
                current = history_tools.prepare(
                    current, model=model, capacity=capacity, project_tail=project_tail
                )
            return project_tail(current)

        if history_tools is not None:
            current = replace(current, messages=history_tools.project(current.messages))

        positions: list[int] = []
        search_from = self._sent_prefix
        for pending in self._pending:
            for position in range(search_from, len(current.messages)):
                if current.messages[position] == pending.original:
                    positions.append(position)
                    search_from = position + 1
                    break
            else:
                raise RuntimeError("待交付工具结果不在 Core 的真实下一请求中。")

        try:
            self._check(project_tail(current), model=model, capacity=capacity)
        except CapacityError as error:
            if error.code != "over_capacity":
                raise
            reason = _capacity_details(error)
        else:
            self._remember_presentations(current, positions)
            self._pending.clear()
            return project_tail(current)

        # 容量不足：先将本批待交付工具全部降级为引用回执，再按顺序逐个尝试恢复完整正文。
        selected = list(current.messages)
        for position, pending in zip(positions, self._pending, strict=True):
            result = ToolResult(
                content=(TextBlock(encode({**pending.proposal.fallback, "capacity": reason})),),
                is_error=pending.proposal.failure_is_error,
            )
            selected[position] = Message(
                MessageRole.TOOL,
                (result.to_block(pending.call.id),),
                name=pending.original.name,
            )
        current = replace(current, messages=tuple(selected))
        try:
            self._check(project_tail(current), model=model, capacity=capacity)
        except CapacityError as error:
            # 只有全部降级仍无法派发时才允许打破已发送的历史前缀。
            if error.code != "over_capacity" or history_tools is None or history_tools.applied:
                raise
            rescued = history_tools.prepare(
                current, model=model, capacity=capacity, project_tail=project_tail
            )
            if rescued is current:
                raise
            current = rescued
            self._check(project_tail(current), model=model, capacity=capacity)

        for position, pending in zip(positions, self._pending, strict=True):
            candidate_messages = list(current.messages)
            candidate_messages[position] = pending.original
            candidate = replace(current, messages=tuple(candidate_messages))
            try:
                self._check(project_tail(candidate), model=model, capacity=capacity)
            except CapacityError as error:
                if error.code != "over_capacity":
                    raise
            else:
                current = candidate

        for position, pending in zip(positions, self._pending, strict=True):
            delivered = current.messages[position]
            if delivered != pending.original:
                self._frozen.append(_FrozenDelivery(position, pending.original, delivered))
        self._remember_presentations(current, positions)
        self._pending.clear()
        return project_tail(current)

    def _remember_presentations(self, request: ModelRequest, positions: list[int]) -> None:
        for position, pending in zip(positions, self._pending, strict=True):
            if request.messages[position] == pending.original and pending.proposal.presented_calls:
                self._awaiting_presentation.append(
                    (pending.original, pending.proposal.presented_calls)
                )

    @staticmethod
    def _project_tail(
        request: ModelRequest, host_state: JsonObject | None, reminder_key: str | None
    ) -> ModelRequest:
        """动态尾部按回执版本标注结果交付状态，有原文引用时省略结果和超长参数。"""
        if host_state is None:
            return request
        if reminder_key is None:
            raise RuntimeError("结构化宿主尾部缺少明确提醒身份。")
        work = host_state.get("work")
        if not isinstance(work, dict):
            raise RuntimeError("宿主结构化状态缺少明确当前调用列表。")
        calls = work.get("calls")
        if not isinstance(calls, list):
            raise RuntimeError("宿主结构化状态缺少明确当前调用列表。")
        if not calls:
            return request

        delivered_full = _collect_delivered_calls(request.messages)
        selected: list[JsonValue] = []
        for raw in calls:
            if not isinstance(raw, dict):
                raise RuntimeError("宿主当前调用记录不是对象。")
            original_ref = raw.get("original_ref")
            if original_ref is None:
                selected.append(raw)
                continue
            call_id = raw.get("call_id")
            revision = raw.get("receipt_revision")
            presented = (
                isinstance(call_id, str)
                and isinstance(revision, int)
                and not isinstance(revision, bool)
                and (call_id, revision) in delivered_full
            )
            mode: DeliveryMode = "full_tool_message" if presented else "reference_only"
            projected: JsonObject = {
                key: value for key, value in raw.items() if key != "result_json"
            }
            # 原始回执已包含参数；只精简动态尾部，不改工作快照和历史证据。
            arguments = projected.get("arguments_json")
            if isinstance(arguments, str):
                size = len(arguments.encode("utf-8"))
                if size > _TAIL_ARGUMENTS_MAX_BYTES:
                    del projected["arguments_json"]
                    projected["arguments_omitted_bytes"] = size
            projected["result_delivery"] = {
                "mode": mode,
                "original_ref": original_ref,
                "details_presented": presented,
            }
            selected.append(projected)

        projected_state: JsonObject = {**host_state, "work": {**work, "calls": selected}}
        original_text = render_host_state(host_state)
        projected_text = render_host_state(projected_state)
        reminders = list(request.reminders)
        for index, reminder in enumerate(reminders):
            if reminder.key == reminder_key:
                if reminder.content != (TextBlock(original_text),):
                    raise RuntimeError("当前 Engine 提醒与结构化宿主快照不一致。")
                reminders[index] = replace(reminder, content=(TextBlock(projected_text),))
                break
        else:
            raise RuntimeError("实际请求缺少待投影的 Engine 提醒。")
        return replace(request, reminders=tuple(reminders))

    def _check(
        self, request: ModelRequest, *, model: str, capacity: CapacityCheck
    ) -> CapacityAssessment:
        materials, _ = self.compiler(request, model=model)
        payload = decode_object(materials.encode("utf-8"))["payload"]
        if not isinstance(payload, dict):
            raise TypeError("SDK 编译材料必须包含 payload 对象。")
        return capacity(payload)
