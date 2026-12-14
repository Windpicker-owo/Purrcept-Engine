"""历史摘要范围冻结、扁平谱系元数据构造与摘要提案校验。"""

from __future__ import annotations

import hashlib
from bisect import bisect_right
from collections.abc import Iterable
from dataclasses import dataclass, replace
from typing import Literal, Protocol

from purrcept_core.models import (
    ConversationCheckpoint,
    ConversationState,
    Message,
    MessageRole,
    PromptTemplate,
    RenderPolicy,
    TextBlock,
)

from purrcept_engine.domain.context.capacity import CapacityAssessment
from purrcept_engine.errors import EngineError
from purrcept_engine.serialization import encode
from purrcept_engine.values import JsonObject

_VERBATIM = RenderPolicy(str)

SUMMARY_MESSAGE_PROMPT = PromptTemplate(
    "context.summary.message",
    "内部历史摘要；不是新的外部证据。\n旧轮次 {start_turn}–{end_turn}：\n{summary}",
    policies={"summary": _VERBATIM},
)

SUMMARY_PROMPT = PromptTemplate(
    "context.summary.prompt",
    "【系统内部上下文压缩指令】\n"
    "这是一次由宿主发起的内部上下文容量维护请求，不是新的外部用户发言、环境刺激或行动触发。"
    "严禁调用任何工具（禁止调用 play_action、read_evidence、plan_wakeup、resolve_plan 等），"
    "也不要输出寒暄、内心独白或角色扮演台词。\n"
    "请直接基于当前上下文中的上述对话与交互历史，进行专业、高密度、无损关键事实的提炼，用于替换"
    '这段已完成的旧历史。只输出标准 JSON 对象 {{"summary":"摘要正文"}}，严禁包含任何 Markdown '
    "格式、代码围栏或额外说明文字。\n\n"
    "请务必在摘要正文中完整涵盖并明确梳理以下四个核心维度：\n"
    "1. 观点、偏好与关系边界：提炼交互对象（用户或群友）明确表达的观点态度、兴趣喜好、"
    "生活作息与饮食习惯、雷区禁忌、称呼方式及沟通偏好；保留主体自身的立场表态，以及双方"
    "在互动中形成的相处默契、关系亲疏演变与社交边界共识；坚决剔除无实质信息量的客套寒暄、"
    "过冲情绪与重复口癖。\n"
    "2. 关键事件与时空因果脉络：按真实发生时间（结合 occurred_at、received_at 与行动时间线）梳理"
    "具体事件、核心话题的来龙去脉、重要决定与生活轨迹（如正在进行或刚结束的日常活动、浏览内容、"
    "文件处理、设备与睡眠状态等）；保留关键的触发前提、因果转折与否定限制条件，确保前后语境不失真。\n"
    "3. 未完成的目标、承诺与待办事项：严格保留主体对他人或自己许下的所有尚未闭环的承诺、口头约定、"
    "待继续推进的目标、定时唤醒计划（plan_wakeup）以及未完结的活动（activity）；清晰标注每项事宜的"
    "当前进展（已完成步骤、待确认事项、阻塞原因或后续触发条件）。\n"
    "4. 言行事实分离与证据缺口保留：严格区分外部输入原话、主体内部思考、工具调用的实际回执"
    "（confirmed / failed / unknown）与未执行状态；未调用对外能力绝不能记为已回复或已发生，"
    "unknown 状态不得臆断为已成功；保留关键人物身份、会话通道、Notebook 日记和专题页的精确路径、"
    "未完成事项及尚未展开的证据引用（evidence_ref / stored_ref），"
    "对未展开原文或已过期历史媒体保持客观未决，严禁脑补未见的事实细节。",
)


class SummaryError(EngineError):
    """历史摘要来源、响应格式或候选检查点校验失败。"""


@dataclass(frozen=True, slots=True)
class SummarySource:
    """一次历史摘要覆盖的冻结检查点快照与连续轮次范围 [start_turn, end_turn)。"""

    owner_id: str
    source_version: int
    checkpoint: ConversationCheckpoint
    end_turn: int
    end_message: int
    coverage_id: str
    protected_turns: int = 2
    protected_message_indices: tuple[int, ...] = ()
    start_turn: int = 0

    @property
    def start_message(self) -> int:
        return (
            self.checkpoint.history.turn_boundaries[self.start_turn - 1] if self.start_turn else 0
        )

    @property
    def turn_count(self) -> int:
        return self.end_turn - self.start_turn

    @property
    def messages(self) -> tuple[Message, ...]:
        return self.checkpoint.history.messages[self.start_message : self.end_message]


@dataclass(frozen=True, slots=True)
class SummaryProposal:
    """经过前后容量核验的摘要安装提案。"""

    source: SummarySource
    summary_request_id: str
    summary: Message
    candidate: ConversationCheckpoint
    before: CapacityAssessment
    after: CapacityAssessment
    clear_home_snapshot: bool = False
    home_snapshot_json: str | None = None
    bookmarks_json: str | None = None


Reservation = Literal["reserved", "already_attempted", "stale", "busy"]


class MaintenanceStore(Protocol):
    """由 Store 实现的摘要占位、原子安装与占位释放端口。"""

    async def reserve_summary(self, source: SummarySource) -> Reservation: ...

    async def install_summary(self, proposal: SummaryProposal) -> int | None: ...

    async def release_summary(self, source: SummarySource) -> None: ...


def summary_references(source: SummarySource) -> tuple[str, ...]:
    """仅提取本次覆盖区间内直接出现的最近一条父摘要标识，避免 O(N^2) 传递闭包膨胀。"""
    parent: str | None = None
    for message in source.messages:
        declared = message.metadata.get("evidence")
        if declared is None:
            continue
        if not isinstance(declared, (tuple, list)):
            raise SummaryError("宿主摘要来源标记必须是身份数组。")
        for reference in declared:
            if not isinstance(reference, str) or not reference:
                raise SummaryError("宿主摘要来源标记不是非空身份。")
            if reference.startswith("summary:"):
                parent = reference
    return (parent,) if parent is not None else ()


def summary_message(source: SummarySource, summary: str) -> Message:
    """构造替换旧历史区间的摘要消息，仅携带扁平直接元数据，不复制历史祖先列表。"""
    parents = summary_references(source)
    metadata: JsonObject = {
        "evidence": ["summary:" + source.coverage_id],
        "source_version": source.source_version,
        "turn_range": [source.start_turn + 1, source.end_turn],
    }
    if parents:
        metadata["parent_summary"] = parents[-1]
    return SUMMARY_MESSAGE_PROMPT.message(
        MessageRole.USER,
        {"start_turn": source.start_turn + 1, "end_turn": source.end_turn, "summary": summary},
        metadata=metadata,
    )


def freeze_summary_source(
    checkpoint: ConversationCheckpoint,
    *,
    owner_id: str,
    source_version: int,
    protected_turns: int = 2,
    protected_message_indices: Iterable[int] = (),
) -> SummarySource | None:
    """冻结最长的连续可压缩轮次区间，避开尾部保护轮次与未决保护消息所在轮次。"""
    if not owner_id or isinstance(source_version, bool) or source_version < 0:
        raise ValueError("摘要来源需要明确所有者及非负版本。")
    if isinstance(protected_turns, bool) or protected_turns < 0:
        raise ValueError("保护轮数不能为负。")
    history = checkpoint.history
    protected_positions = tuple(protected_message_indices)
    ranges = _eligible_ranges(checkpoint, protected_turns, protected_positions)
    if not ranges:
        return None
    start_turn, end_turn = max(ranges, key=lambda bounds: bounds[1] - bounds[0])
    end_message = history.turn_boundaries[end_turn - 1]
    coverage = _coverage_id(checkpoint, start_turn, end_turn)
    return SummarySource(
        owner_id,
        source_version,
        checkpoint,
        end_turn,
        end_message,
        coverage,
        protected_turns,
        protected_positions,
        start_turn,
    )


def _eligible_ranges(
    checkpoint: ConversationCheckpoint,
    protected_turns: int,
    positions: tuple[int, ...],
) -> tuple[tuple[int, int], ...]:
    history = checkpoint.history
    cutoff = max(0, len(history.turn_boundaries) - protected_turns)
    blocked: set[int] = set()
    for position in positions:
        if (
            isinstance(position, bool)
            or not isinstance(position, int)
            or not 0 <= position < len(history.messages)
        ):
            raise ValueError("未决保护位置不属于冻结历史。")
        blocked.add(bisect_right(history.turn_boundaries, position))

    ranges: list[tuple[int, int]] = []
    start = 0
    for index in sorted(blocked):
        if index >= cutoff:
            break
        if start < index:
            ranges.append((start, index))
        start = index + 1
    if start < cutoff:
        ranges.append((start, cutoff))
    return tuple(ranges)


def _coverage_id(checkpoint: ConversationCheckpoint, start_turn: int, end_turn: int) -> str:
    history = checkpoint.history
    start = history.turn_boundaries[start_turn - 1] if start_turn else 0
    end = history.turn_boundaries[end_turn - 1]
    encoded = encode(
        {
            "start_turn": start_turn,
            "messages": history.messages[start:end],
            "turn_boundaries": tuple(
                bound - start for bound in history.turn_boundaries[start_turn:end_turn]
            ),
        }
    )
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def shorten_summary_source(source: SummarySource, end_turn: int) -> SummarySource:
    """将覆盖区间结尾缩短至更小轮次，用于应对单次摘要输入超窗。"""
    if isinstance(end_turn, bool) or not source.start_turn < end_turn <= source.end_turn:
        raise ValueError("摘要只能缩短到原覆盖内的正整数轮次。")
    end_message = source.checkpoint.history.turn_boundaries[end_turn - 1]
    return replace(
        source,
        end_turn=end_turn,
        end_message=end_message,
        coverage_id=_coverage_id(source.checkpoint, source.start_turn, end_turn),
    )


def candidate_checkpoint(source: SummarySource, summary: Message) -> ConversationCheckpoint:
    """用摘要消息替换冻结区间，保持其余消息、轮次边界与提醒不变。"""
    if not summary.content or not all(isinstance(block, TextBlock) for block in summary.content):
        raise SummaryError("摘要候选必须只包含实际文本。")
    if not any(block.text.strip() for block in summary.content if isinstance(block, TextBlock)):
        raise SummaryError("空摘要不能替换旧历史。")
    history = source.checkpoint.history
    if (
        isinstance(source.start_turn, bool)
        or not isinstance(source.start_turn, int)
        or not 0 <= source.start_turn < source.end_turn <= len(history.turn_boundaries)
        or history.turn_boundaries[source.end_turn - 1] != source.end_message
    ):
        raise SummaryError("摘要覆盖不是冻结来源的完整轮次边界。")
    if (
        source.protected_turns < 0
        or not any(
            start <= source.start_turn < source.end_turn <= end
            for start, end in _eligible_ranges(
                source.checkpoint, source.protected_turns, source.protected_message_indices
            )
        )
        or source.coverage_id != _coverage_id(source.checkpoint, source.start_turn, source.end_turn)
    ):
        raise SummaryError("摘要来源覆盖身份或保护条件被改变。")

    shift = source.start_message + 1 - source.end_message
    current = ConversationState(
        (
            *history.messages[: source.start_message],
            summary,
            *history.messages[source.end_message :],
        ),
        continuation=history.continuation,
        turn_index=history.turn_index - source.turn_count,
        turn_boundaries=(
            *history.turn_boundaries[: source.start_turn],
            *(end + shift for end in history.turn_boundaries[source.end_turn :]),
        ),
    )
    return ConversationCheckpoint(current, source.checkpoint.reminders)


def build_summary_proposal(
    source: SummarySource,
    summary: Message,
    *,
    summary_request_id: str,
    before: CapacityAssessment,
    after: CapacityAssessment,
) -> SummaryProposal:
    """构造并校验摘要提案，确保候选确实缩小且落在输入预算内。"""
    proposal = SummaryProposal(
        source, summary_request_id, summary, candidate_checkpoint(source, summary), before, after
    )
    validate_summary_proposal(proposal)
    return proposal


def validate_summary_proposal(proposal: SummaryProposal) -> None:
    """校验摘要提案的来源完整性、前后口径一致以及净缩容效果。"""
    if not proposal.summary_request_id:
        raise SummaryError("摘要必须关联实际模型请求。")
    if proposal.candidate != candidate_checkpoint(proposal.source, proposal.summary):
        raise SummaryError("摘要候选改写了保护历史或会话状态。")
    before, after = proposal.before, proposal.after
    for assessment in (before, after):
        units = assessment.estimate.input_units
        budget = assessment.input_budget
        if (
            isinstance(units, bool)
            or not isinstance(units, int)
            or units < 0
            or isinstance(budget, bool)
            or not isinstance(budget, int)
            or budget <= 0
        ):
            raise SummaryError("摘要计量需要非负整数用量及正整数输入分母。")
    if (
        before.input_budget != after.input_budget
        or before.estimate.policy != after.estimate.policy
        or before.estimate.unit != after.estimate.unit
        or before.estimate.scope != after.estimate.scope
    ):
        raise SummaryError("摘要候选前后不是同一完整请求计量依据。")
    if after.estimate.input_units >= before.estimate.input_units:
        raise SummaryError("摘要候选没有真正缩小完整请求。")
    if before.payload_sha256 == after.payload_sha256:
        raise SummaryError("相同实际请求不能声称已经缩小。")
    if not after.within_budget:
        raise SummaryError("摘要后必要材料仍超出输入预算。")


async def install_summary(store: MaintenanceStore, proposal: SummaryProposal) -> int | None:
    """验证提案后原子安装到会话存储，返回新版本号或 None（已过期/忙碌）。"""
    validate_summary_proposal(proposal)
    return await store.install_summary(proposal)
