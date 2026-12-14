"""为容量预览与实际派发组装本轮记忆，并在压缩后恢复缺失片段、核对未决动作。"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime

from purrcept_core.models import (
    ConversationCheckpoint,
    ReminderPlacement,
    ReminderScope,
    SystemInstruction,
    SystemReminder,
    TextBlock,
    ToolResultBlock,
)

from purrcept_engine.domain.context.bookmarks import SessionBookmarks
from purrcept_engine.domain.context.home_note import (
    HomeSnapshot,
    render_home_dirty_reminder,
    render_home_instruction,
)
from purrcept_engine.domain.notebook.segments import NoteSegment
from purrcept_engine.values import JsonObject

COMPACTION_RECOVERY_REMINDER_KEY = "engine.compaction_recovery"
_MAX_RECOVERY_DOC_CHARS = 1500
_PER_DOC_SNIPPET_CHARS = 420


type MaterializeRecovery = Callable[
    [ConversationCheckpoint, SessionBookmarks, JsonObject | None],
    Awaitable[SystemReminder | None],
]


@dataclass(frozen=True, slots=True)
class MemoryLayout:
    """一次容量预览或实际派发采用的主页、稳定指令与临时提醒。"""

    home: HomeSnapshot | None
    instructions: tuple[SystemInstruction, ...]
    reminders: tuple[SystemReminder, ...]


@dataclass(frozen=True, slots=True)
class TurnMemory:
    """冻结一轮的磁盘主页和回想材料，按压缩前后的不同检查点计算恢复内容。"""

    latest_home: HomeSnapshot | None
    ephemeral: tuple[SystemReminder, ...] = ()
    recover: MaterializeRecovery | None = None

    async def layout(
        self,
        instructions: tuple[SystemInstruction, ...],
        checkpoint: ConversationCheckpoint | None,
        frozen: HomeSnapshot | None,
        bookmarks: SessionBookmarks,
        host_payload: JsonObject | None,
    ) -> MemoryLayout:
        """统一预览与派发，旧主页只在同一路径仍存在时维持前缀缓存。"""
        home = self.latest_home
        reminders = list(self.ephemeral)
        if home is not None:
            if frozen is not None and frozen.path == home.path:
                if frozen.version != home.version:
                    reminders.append(render_home_dirty_reminder(home))
                home = frozen
            instructions = (*instructions, render_home_instruction(home))

        if (
            self.recover is not None
            and checkpoint is not None
            and bookmarks.pending_recovery_version is not None
        ):
            work = host_payload.get("work") if host_payload else None
            recovered = await self.recover(
                checkpoint, bookmarks, work if isinstance(work, dict) else None
            )
            if recovered is not None:
                reminders.append(recovered)
        return MemoryLayout(home, instructions, tuple(reminders))


def retained_text_corpus(checkpoint: ConversationCheckpoint) -> str:
    """汇集压缩后保留在近期历史中的全部文本，用于判断书签片段是否已可见（只补缺失）。"""
    parts: list[str] = []
    for message in checkpoint.history.messages:
        for block in message.content:
            if isinstance(block, TextBlock):
                parts.append(block.text)
            elif isinstance(block, ToolResultBlock):
                parts.extend(part.text for part in block.content if isinstance(part, TextBlock))
    return "\n".join(parts)


def _format_ts(ts: float) -> str:
    return datetime.fromtimestamp(ts, UTC).strftime("%Y-%m-%d %H:%M UTC")


async def materialize_compaction_recovery(
    *,
    checkpoint: ConversationCheckpoint,
    bookmarks: SessionBookmarks,
    read_segment: Callable[[str], Awaitable[NoteSegment | None]] | None = None,
    read_doc: Callable[[str], Awaitable[tuple[str, str] | None]] | None = None,
    latest_work: JsonObject | None = None,
) -> SystemReminder | None:
    """在压缩后首轮只补齐已从近期历史消失的书签片段，并实时核对未决与未知动作回执。"""
    if bookmarks.pending_recovery_version is None:
        return None

    retained = retained_text_corpus(checkpoint)
    sections: list[str] = []

    # 1. 补齐缺失的主体钉选原话
    quote_lines: list[str] = []
    for quote in bookmarks.pinned_quotes:
        if quote.text in retained:
            continue
        origin = f"，来源：{quote.source_context}" if quote.source_context else ""
        quote_lines.append(
            f"- [{_format_ts(quote.occurred_at)}{origin} | ref={quote.evidence_id}] "
            f"「{quote.text}」"
        )
    if quote_lines:
        sections.append("### 钉选原话（已从近期轮次移出，按原文补齐）\n" + "\n".join(quote_lines))

    # 2. 补齐缺失的最近阅读文档/段锚点（版本变化或不可取时明确标明）
    doc_lines: list[str] = []
    used_chars = 0
    for anchor in reversed(bookmarks.doc_anchors):
        if anchor.slice_ref and anchor.slice_ref in retained:
            continue
        if used_chars >= _MAX_RECOVERY_DOC_CHARS:
            doc_lines.append(f"- {anchor.path}（恢复预算已满，需要请用 me.notebook.read 重读）")
            continue

        if anchor.seg_id is not None and read_segment is not None:
            seg = await read_segment(anchor.seg_id)
            if seg is None or seg.status == "deleted":
                doc_lines.append(
                    f"- {anchor.path} [{anchor.seg_id}]："
                    "原片段已删除或不可取，切勿假定其内容仍有效。"
                )
                continue
            snippet = seg.text[: min(_PER_DOC_SNIPPET_CHARS, _MAX_RECOVERY_DOC_CHARS - used_chars)]
            if anchor.content_hash is None or seg.content_hash == anchor.content_hash:
                doc_lines.append(f"- {anchor.path} [{seg.seg_id} · 版本未变]：\n  {snippet}")
                used_chars += len(snippet)
            else:
                doc_lines.append(
                    f"- {anchor.path} [{seg.seg_id} · 内容已变更为 rev={seg.seg_rev}，"
                    "以下为最新版节选]：\n"
                    f"  {snippet}"
                )
                used_chars += len(snippet)
            continue

        if read_doc is not None:
            current = await read_doc(anchor.path)
            if current is None:
                doc_lines.append(
                    f"- {anchor.path}：文档已删除或不可读取，"
                    f"旧范围 [{anchor.start}:{anchor.end}] 失效。"
                )
                continue
            cur_ver, cur_text = current
            if cur_ver == anchor.file_version:
                end = min(len(cur_text), max(anchor.start, anchor.end))
                size = min(_PER_DOC_SNIPPET_CHARS, _MAX_RECOVERY_DOC_CHARS - used_chars)
                snippet = cur_text[anchor.start : end][:size]
                doc_lines.append(
                    f"- {anchor.path} [{anchor.start}:{anchor.end} · 版本未变]：\n  {snippet}"
                )
                used_chars += len(snippet)
            else:
                doc_lines.append(
                    f"- {anchor.path}：文档版本已变化"
                    f"（{anchor.file_version[:8]} -> {cur_ver[:8]}），"
                    f"旧范围 [{anchor.start}:{anchor.end}] 已失效，需要时请重新 me.notebook.read。"
                )
        else:
            doc_lines.append(
                f"- {anchor.path} [{anchor.start}:{anchor.end} · v={anchor.file_version[:8]}]："
                "当前无直读通道，需要时请重新 me.notebook.read。"
            )

    if doc_lines:
        sections.append("### 压缩前相关文档片段（仅补缺失项）\n" + "\n".join(doc_lines))

    # 3. 实时核对未决与未知状态动作（以引擎最新回执为准，unknown 严禁自动重放）
    action_lines: list[str] = []
    if latest_work is not None:
        raw_calls = latest_work.get("calls")
        if isinstance(raw_calls, list):
            for raw_call in raw_calls:
                if not isinstance(raw_call, dict):
                    continue
                state = raw_call.get("state")
                call_id = raw_call.get("call_id")
                path = raw_call.get("path")
                rev = raw_call.get("receipt_revision")
                if state == "unknown":
                    action_lines.append(
                        f"- call_id={call_id} ({path}, rev={rev}) 状态=unknown："
                        "结果未知，严禁自动重放，须先核对外部实际状态。"
                    )
                elif state in ("prepared", "started"):
                    action_lines.append(
                        f"- call_id={call_id} ({path}, rev={rev}) 状态={state}"
                        "（仍在途，等待最新回执）。"
                    )
    if action_lines:
        sections.append("### 未决与未知动作最新核对（以引擎事实为准）\n" + "\n".join(action_lines))

    if not sections:
        return None

    header = (
        "【压缩恢复补齐 · 宿主事实材料，非新指令】\n"
        "上一轮前发生了历史压缩，以下仅补充已移出近期轮次的必要锚点与实时动作核对：\n\n"
    )
    return SystemReminder(
        (TextBlock(header + "\n\n".join(sections)),),
        key=COMPACTION_RECOVERY_REMINDER_KEY,
        scope=ReminderScope.NEXT_REQUEST,
        placement=ReminderPlacement.TAIL,
        priority=15,
    )
