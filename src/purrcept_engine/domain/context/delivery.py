"""工具结果容量交付闸门，分开跟踪状态可见性、实际正文与笔记锚点。"""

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
)
from purrcept_core.models.tools import ToolResult

from purrcept_engine.domain.context.bookmarks import DocAnchor
from purrcept_engine.domain.context.capacity import CapacityAssessment, CapacityError
from purrcept_engine.domain.evidence.models import EvidencePage
from purrcept_engine.domain.model_requests.ports import MaterialCompiler
from purrcept_engine.serialization import encode
from purrcept_engine.values import JsonObject, decode_object

if TYPE_CHECKING:
    from purrcept_engine.domain.context.history import HistoryMedia, HistoryToolPruning


type CapacityCheck = Callable[[JsonObject], CapacityAssessment]
type DeliveryMode = Literal["full_tool_message", "reference_only"]


@dataclass(frozen=True, slots=True)
class ToolDelivery:
    """工具产出的完整结果及容量不足时可回退的紧凑引用回执。"""

    result: ToolResult
    fallback: dict[str, object]
    failure_is_error: bool = True
    doc_anchors: tuple[DocAnchor, ...] = ()
    action_statuses: frozenset[tuple[str, int, str]] = frozenset()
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


class ToolDeliveryGate:
    """在每次请求前根据模型容量决定工具结果以完整正文还是紧凑引用交付，仅在成功派发后登记正文。"""

    def __init__(self, *, compiler: MaterialCompiler) -> None:
        self.compiler = compiler
        self._pending: list[_PendingDelivery] = []
        self._frozen: list[_FrozenDelivery] = []
        self._sent_prefix = 0
        self._awaiting_presentation: list[tuple[Message, ToolDelivery]] = []
        self.action_statuses: set[tuple[str, int, str]] = set()
        self.doc_anchors: list[DocAnchor] = []
        self._presented_call_ids: set[str] = set()

    @property
    def presented_call_ids(self) -> frozenset[str]:
        return frozenset(self._presented_call_ids)

    def stage(self, call: ToolCallBlock, proposal: ToolDelivery) -> ToolResult:
        """暂存一次工具执行的完整交付候选与容量回退方案。"""
        if proposal.result.is_error:
            raise ValueError("输入错误不能登记为原文交付候选。")
        original = Message(MessageRole.TOOL, (proposal.result.to_block(call.id),), name=call.name)
        # 两种交付都保留逐项状态，下一次请求的宿主观察可立即去重。正文资格仍须等待 sent。
        self.action_statuses.update(proposal.action_statuses)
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
        for message, proposal in self._awaiting_presentation:
            if message not in request.messages:
                raise RuntimeError("真实回执呈现证明不在实际模型请求中。")
            self._presented_call_ids.update(proposal.presented_calls)
            self.doc_anchors.extend(proposal.doc_anchors)
        self._awaiting_presentation.clear()

    def prepare(
        self,
        request: ModelRequest,
        *,
        model: str,
        capacity: CapacityCheck,
        history_media: HistoryMedia | None = None,
        history_tools: HistoryToolPruning | None = None,
    ) -> ModelRequest:
        """冻结历史投影并优先回退本批工具结果，引用仍超限时才救援旧历史。"""

        current = replace(request, messages=self.project(request.messages))
        if history_media is not None:
            current = history_media.prepare(current, model=model)
        if not self._pending:
            if history_tools is not None:
                current = history_tools.prepare(current, model=model, capacity=capacity)
            return current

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
            self._check(current, model=model, capacity=capacity)
        except CapacityError as error:
            if error.code != "over_capacity":
                raise
            reason = _capacity_details(error)
        else:
            self._remember_presentations(current, positions)
            self._pending.clear()
            return current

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
            self._check(current, model=model, capacity=capacity)
        except CapacityError as error:
            # 只有全部降级仍无法派发时才允许打破已发送的历史前缀。
            if error.code != "over_capacity" or history_tools is None or history_tools.applied:
                raise
            rescued = history_tools.prepare(current, model=model, capacity=capacity)
            if rescued is current:
                raise
            current = rescued
            self._check(current, model=model, capacity=capacity)

        for position, pending in zip(positions, self._pending, strict=True):
            candidate_messages = list(current.messages)
            candidate_messages[position] = pending.original
            candidate = replace(current, messages=tuple(candidate_messages))
            try:
                self._check(candidate, model=model, capacity=capacity)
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
        return current

    def _remember_presentations(self, request: ModelRequest, positions: list[int]) -> None:
        for position, pending in zip(positions, self._pending, strict=True):
            if request.messages[position] == pending.original and pending.proposal.presented_calls:
                self._awaiting_presentation.append((pending.original, pending.proposal))

    def _check(
        self, request: ModelRequest, *, model: str, capacity: CapacityCheck
    ) -> CapacityAssessment:
        materials, _ = self.compiler(request, model=model)
        payload = decode_object(materials.encode("utf-8"))["payload"]
        if not isinstance(payload, dict):
            raise TypeError("SDK 编译材料必须包含 payload 对象。")
        return capacity(payload)
