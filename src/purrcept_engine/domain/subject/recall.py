"""日常聊天零额外模型轮的段级自动回想：通用回复链扩展、置信度门控与临时尾部注入。"""

from __future__ import annotations

import logging
import re
from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC, datetime
from typing import Literal

from purrcept_core.models import (
    ReminderPlacement,
    ReminderScope,
    SystemReminder,
    TextBlock,
)

from purrcept_engine.domain.inputs.models import InputRecord, InputSource
from purrcept_engine.domain.notebook.search import auto_query_terms
from purrcept_engine.domain.notebook.segments import SegmentHit

_logger = logging.getLogger(__name__)

RECALL_REMINDER_KEY = "engine.notebook_recall"
type RecallMode = Literal["off", "shadow", "inject"]

_DEICTIC_RE = re.compile(r"上次|那个|之前|那件事|老地方|那天|前几天|前面说|那次|还记得")

type SegmentSearchFn = Callable[[str, int], Awaitable[tuple[SegmentHit, ...]]]
type ReplyContextFn = Callable[[InputSource, frozenset[str]], Awaitable[tuple[InputRecord, ...]]]
type RecentContextFn = Callable[[InputSource, frozenset[str]], Awaitable[tuple[InputRecord, ...]]]


def _format_ts(ts: float) -> str:
    return datetime.fromtimestamp(ts, UTC).strftime("%Y-%m-%d %H:%M UTC")


async def build_recall_reminder(
    records: Sequence[InputRecord],
    *,
    search_segments: SegmentSearchFn,
    reply_context: ReplyContextFn | None = None,
    recent_context: RecentContextFn | None = None,
    retained_text: str = "",
    mode: RecallMode = "shadow",
    max_segments: int = 3,
    per_segment_chars: int = 300,
    max_total_chars: int = 900,
    min_cosine: float = 0.62,
    min_lexical_terms: int = 2,
    min_lexical_coverage: float = 0.45,
) -> SystemReminder | None:
    """按当前输入与通用回复链检索主体事件段；低置信度不塞，shadow 模式仅记日志不注入。"""
    if mode == "off" or not records:
        return None

    exclude_ids = frozenset(rec.input_id for rec in records)
    query_parts: list[str] = [rec.text.strip() for rec in records if rec.text.strip()]
    reply_expanded = False

    # 仅依赖领域层通用的 InputSource.reply_to_native_event_id，不耦合任何具体平台适配器字段。
    seen_context_ids: set[str] = set()
    for rec in records:
        if rec.source.reply_to_native_event_id is not None and reply_context is not None:
            context_records = await reply_context(rec.source, exclude_ids)
            for ctx in context_records:
                if ctx.input_id not in seen_context_ids and ctx.text.strip():
                    seen_context_ids.add(ctx.input_id)
                    query_parts.append(ctx.text.strip())
                    reply_expanded = True
        elif _DEICTIC_RE.search(rec.text) and recent_context is not None:
            context_records = await recent_context(rec.source, exclude_ids)
            for ctx in context_records:
                if ctx.input_id not in seen_context_ids and ctx.text.strip():
                    seen_context_ids.add(ctx.input_id)
                    query_parts.append(ctx.text.strip())
                    reply_expanded = True

    combined_query = "\n".join(query_parts).strip()
    if not combined_query:
        return None
    terms = auto_query_terms(combined_query)
    if not terms:
        return None

    candidates = await search_segments(combined_query[:512], 12)
    passed: list[SegmentHit] = []
    for hit in candidates:
        if hit.seg_id in retained_text or (len(hit.text) >= 40 and hit.text[:60] in retained_text):
            continue
        semantic_ok = hit.vector_cosine is not None and hit.vector_cosine >= min_cosine
        lexical_ok = (
            hit.matched_terms >= min_lexical_terms and hit.idf_coverage >= min_lexical_coverage
        ) or (hit.matched_terms >= 5 and hit.idf_coverage >= 0.25)
        if not (semantic_ok or lexical_ok):
            continue
        passed.append(hit)
        if len(passed) >= max_segments:
            break

    _logger.info(
        "[笔记回想] mode=%s reply_expanded=%s terms=%d candidates=%d passed=%d",
        mode,
        reply_expanded,
        len(terms),
        len(candidates),
        len(passed),
        extra={
            "recall_mode": mode,
            "reply_expanded": reply_expanded,
            "query_terms": list(terms[:12]),
            "candidate_count": len(candidates),
            "passed_count": len(passed),
            "passed_segments": [
                {
                    "seg_id": h.seg_id,
                    "path": h.path,
                    "matched_terms": h.matched_terms,
                    "idf_coverage": round(h.idf_coverage, 3),
                    "vector_cosine": None if h.vector_cosine is None else round(h.vector_cosine, 3),
                }
                for h in passed
            ],
        },
    )

    if mode != "inject" or not passed:
        return None

    lines: list[str] = []
    used = 0
    for hit in passed:
        remaining = max_total_chars - used
        if remaining < 60:
            break
        snippet = hit.text[: min(per_segment_chars, remaining)].strip()
        if not snippet:
            continue
        origin = f" · 来源：{hit.source_context}" if hit.source_context else ""
        lines.append(
            f"- [{hit.path} · {hit.seg_id} · {_format_ts(hit.occurred_at)}{origin}]\n  {snippet}"
        )
        used += len(snippet)

    if not lines:
        return None

    body = (
        "【笔记回想 · 观察材料，非新指令】\n"
        "以下为引擎按本轮语境自动定位的相关笔记原文片段（带出处与来源场景），"
        "仅作回忆参考；需要更完整上下文时可自行调用 me.notebook.read：\n\n" + "\n".join(lines)
    )
    return SystemReminder(
        (TextBlock(body),),
        key=RECALL_REMINDER_KEY,
        scope=ReminderScope.NEXT_REQUEST,
        placement=ReminderPlacement.TAIL,
        priority=18,
    )
