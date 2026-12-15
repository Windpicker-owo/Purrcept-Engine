"""从本轮收件箱恢复局部对话，不改变主脑接收的输入或唤醒结果。

build_recall_contexts 先按来源隔离连续发言，再从唤醒输入反向追踪回复。
只允许明确引用跨越长时间间隔。RecallContext 将三类证据限长后交给需求判断和
检索共用，话题是否值得回忆由上层决定。
"""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass

from purrcept_engine.domain.inputs.models import InputRecord, InputSource
from purrcept_engine.domain.notebook.search import auto_query_terms

type ContextLookup = Callable[[InputSource, frozenset[str]], Awaitable[tuple[InputRecord, ...]]]
type Conversation = tuple[str, str, str]

_DEICTIC = re.compile(r"上次|那个|之前|那件事|老地方|那天|前几天|前面说|那次|还记得")
_MARKERS = re.compile(r"\[(?:image|face|reply|video|audio|record|sticker)\]|@\d+", re.I)


def _conversation(record: InputRecord) -> Conversation:
    source = record.source
    return source.adapter_id, source.account_id, source.conversation_id


def _is_control(record: InputRecord) -> bool:
    """主输入和扩展历史遵守相同边界，避免被折叠的通知经回复链重新入选。"""
    return record.context.speech_started or record.source.event_kind in (
        "observe.overflow",
        "subject.idle",
        "computer.observation",
        "computer.command_task",
    )


def _content(record: InputRecord) -> str:
    """保留附件的结构位置，避免把占位符、通知文案和原生账号当作关键词。"""
    if record.source.event_kind.endswith((".poke.received", ".reaction.received")):
        return ""
    return _MARKERS.sub(" ", record.text).strip()


@dataclass(frozen=True, slots=True)
class RecallContext:
    """单个焦点的原始证据，回复按由近及远排列，发言按接管顺序排列。"""

    focus: tuple[InputRecord, ...]
    replies: tuple[InputRecord, ...]
    surrounding: tuple[InputRecord, ...]

    def parts(self) -> tuple[str, str, str]:
        """优先保留最新发言和直接回复，空余预算依次回流给焦点、回复和背景。"""
        texts = [
            "\n".join(filter(None, map(_content, group)))
            for group in (self.focus, self.replies, self.surrounding)
        ]
        # 换行也算入 512 字符，避免送给向量模型时再次截掉尾部语境。
        sizes = [min(len(t), cap) for t, cap in zip(texts, (256, 160, 96), strict=True)]
        available = 512 - max(0, sum(bool(t) for t in texts) - 1)
        sizes[2] = min(sizes[2], available - sizes[0] - sizes[1])
        for index, text in enumerate(texts):
            sizes[index] += min(len(text) - sizes[index], available - sum(sizes))
        return texts[0][-sizes[0] :], texts[1][: sizes[1]], texts[2][-sizes[2] :]

    def query(self) -> str:
        """按判断材料的顺序生成独立检索文本。"""
        return "\n".join(filter(None, self.parts()))


def _priority(record: InputRecord) -> int:
    if record.context.interrupt_generation:
        return 2
    return int(record.context.minimum_wake)


async def build_recall_contexts(
    records: Sequence[InputRecord],
    *,
    wake_ids: frozenset[str] | None = None,
    reply_context: ContextLookup | None = None,
    recent_context: ContextLookup | None = None,
) -> tuple[RecallContext, ...]:
    """按唤醒优先级和新近程度选取至多六个候选，供同一次 Decision 比较。"""
    groups: dict[Conversation, list[list[InputRecord]]] = {}
    native: dict[tuple[Conversation, str], InputRecord] = {}
    excluded = frozenset(r.input_id for r in records)
    for record in records:
        source = record.source
        if _is_control(record):
            continue
        key = _conversation(record)
        if source.native_event_id:
            native[key, source.native_event_id] = record
        fragments = groups.setdefault(key, [])
        previous = fragments[-1][-1] if fragments else None
        # 回复新目标时断开，后续补发的文字或附件仍可跟随这条回复。
        if (
            previous is not None
            and source.sender_id is not None
            and source.sender_id == previous.source.sender_id
            and 0 <= (record.received_at - previous.received_at).total_seconds() <= 15
            and _priority(record) <= _priority(previous)
            and source.reply_to_native_event_id is None
        ):
            fragments[-1].append(record)
        else:
            fragments.append([record])

    # 保底唤醒会把整批缓冲记录提交到 foreground，只有携带可信信号的才是直接焦点。
    direct = frozenset(
        r.input_id
        for r in records
        if _priority(r) and not _is_control(r) and (not wake_ids or r.input_id in wake_ids)
    )
    anchors = direct or wake_ids
    candidates: list[tuple[InputRecord, ...]] = []
    for fragments in groups.values():
        for fragment in fragments:
            if anchors and not any(r.input_id in anchors for r in fragment):
                continue
            if any(_content(r) or r.source.reply_to_native_event_id for r in fragment):
                candidates.append(tuple(fragment))
    candidates.sort(key=lambda f: (max(map(_priority, f)), f[-1].received_at), reverse=True)

    contexts: list[RecallContext] = []
    covered: set[str] = set()
    for focus in candidates:
        if len(contexts) >= 6:
            break
        if any(r.input_id in covered for r in focus):
            continue
        first = focus[0]
        key = _conversation(first)
        seen = {r.input_id for r in focus}
        replies: list[InputRecord] = []
        current = first
        for _ in range(3):
            target = current.source.reply_to_native_event_id
            if not target:
                break
            parent = native.get((key, target))
            if parent is None and reply_context is not None:
                history = await reply_context(current.source, excluded)
                parent = next(
                    (
                        r
                        for r in history
                        if r.source.native_event_id == target and _conversation(r) == key
                    ),
                    None,
                )
            if (
                parent is None
                or parent.input_id in seen
                or parent.received_at > current.received_at
                or _is_control(parent)
            ):
                break
            replies.append(parent)
            seen.add(parent.input_id)
            current = parent

        # 无显式分支时才借用邻近发言。独立唤醒和其他回复分支不互相充当背景。
        nearby: list[InputRecord] = []
        if not first.source.reply_to_native_event_id:
            for fragment in reversed(groups[key]):
                last = fragment[-1]
                if last.received_at >= first.received_at:
                    continue
                if (first.received_at - last.received_at).total_seconds() > 30:
                    break
                if fragment[0].source.reply_to_native_event_id or _priority(fragment[0]):
                    break
                if anchors and any(r.input_id in anchors for r in fragment):
                    break
                nearby = [
                    r
                    for r in fragment[-3:]
                    if (first.received_at - r.received_at).total_seconds() <= 30
                ]
                break
            if not nearby and recent_context and any(_DEICTIC.search(r.text) for r in focus):
                history = await recent_context(first.source, excluded)
                nearby = [
                    r
                    for r in history
                    if _conversation(r) == key
                    and r.input_id not in excluded
                    and not _is_control(r)
                    and not r.source.reply_to_native_event_id
                    and 0 <= (first.received_at - r.received_at).total_seconds() <= 90
                ][-3:]

        context = RecallContext(focus, tuple(replies), tuple(nearby))
        if auto_query_terms(context.query()):
            contexts.append(context)
            covered.update(seen)
            if not anchors:
                break
    return tuple(contexts)
