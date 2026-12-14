"""随检查点保存压缩周期状态、主体钉选原话与自动 LRU 文档锚点。"""

from __future__ import annotations

from collections.abc import Sequence
from typing import cast

from purrcept_core.models import Message, MessageRole, TextBlock, ToolResultBlock
from pydantic import BaseModel, ConfigDict, Field

from purrcept_engine.values import decode_object

MAX_PINNED_QUOTES = 4
MAX_PINNED_QUOTE_CHARS = 160
MAX_DOC_ANCHORS = 5


class PinnedQuote(BaseModel):
    """主体显式钉选的原话锚点，带压缩代次 TTL 自动衰减淘汰，防书签无限囤积。"""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    quote_id: str
    evidence_id: str
    text: str
    occurred_at: float
    source_context: str = ""
    compaction_ttl: int = Field(default=2, ge=1, le=6)


class DocAnchor(BaseModel):
    """引擎自动追踪的最近阅读文档/段坐标，优先绑定 seg_id 防止追加导致整文件哈希假失效。"""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    path: str
    seg_id: str | None = None
    file_version: str
    content_hash: str | None = None
    start: int = 0
    end: int = 0
    slice_ref: str = ""
    last_used_turn: int = 0


class SessionBookmarks(BaseModel):
    """随 checkpoint 同事务持久化的严格有界压缩书签集合。"""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    pinned_quotes: tuple[PinnedQuote, ...] = ()
    doc_anchors: tuple[DocAnchor, ...] = ()
    pending_recovery_version: int | None = None
    # 旧会话缺少此字段时仍有一次主动折叠机会，只有安装新摘要才重置。
    microcompact_used: bool = False


def decode_bookmarks(raw: str | None) -> SessionBookmarks:
    """从 subject_sessions.bookmarks_json 还原有界书签；缺失时返回空书签。"""
    if not raw:
        return SessionBookmarks()
    return SessionBookmarks.model_validate_json(raw)


def encode_bookmarks(bookmarks: SessionBookmarks) -> str:
    """将压缩书签编码为紧凑 JSON。"""
    return bookmarks.model_dump_json()


def add_pinned_quote(bookmarks: SessionBookmarks, quote: PinnedQuote) -> SessionBookmarks:
    """追加或刷新一条主体钉选原话，截断超长正文并强制执行硬上限淘汰。"""
    clean_text = " ".join(quote.text.split())[:MAX_PINNED_QUOTE_CHARS]
    if not clean_text:
        return bookmarks
    normalized = quote.model_copy(update={"text": clean_text})
    remaining = [
        item
        for item in bookmarks.pinned_quotes
        if not (item.evidence_id == normalized.evidence_id and item.text == normalized.text)
        and item.quote_id != normalized.quote_id
    ]
    remaining.append(normalized)
    return bookmarks.model_copy(update={"pinned_quotes": tuple(remaining[-MAX_PINNED_QUOTES:])})


def record_doc_anchor(bookmarks: SessionBookmarks, anchor: DocAnchor) -> SessionBookmarks:
    """按 LRU 登记最近阅读的文档或事件段锚点，强制不超过 MAX_DOC_ANCHORS 条。"""
    remaining = [
        item
        for item in bookmarks.doc_anchors
        if not (
            item.path == anchor.path
            and (
                (anchor.seg_id is not None and item.seg_id == anchor.seg_id)
                or (item.start == anchor.start and item.end == anchor.end)
            )
        )
    ]
    remaining.append(anchor)
    remaining.sort(key=lambda item: (item.last_used_turn, item.path, item.start))
    return bookmarks.model_copy(update={"doc_anchors": tuple(remaining[-MAX_DOC_ANCHORS:])})


def advance_compaction(bookmarks: SessionBookmarks, *, compacted_version: int) -> SessionBookmarks:
    """生成随新摘要原子安装的书签，更新原话 TTL、恢复标记和微压缩额度。"""
    kept_quotes = tuple(
        item.model_copy(update={"compaction_ttl": item.compaction_ttl - 1})
        for item in bookmarks.pinned_quotes
        if item.compaction_ttl > 1
    )
    return bookmarks.model_copy(
        update={
            "pinned_quotes": kept_quotes,
            "pending_recovery_version": compacted_version,
            "microcompact_used": False,
        }
    )


def mark_recovered(bookmarks: SessionBookmarks) -> SessionBookmarks:
    """在压缩后首轮成功提交时清除一次性恢复补缺标记。"""
    if bookmarks.pending_recovery_version is None:
        return bookmarks
    return bookmarks.model_copy(update={"pending_recovery_version": None})


def _extract_anchor_from_notebook_result(
    payload: dict[str, object], *, turn_index: int
) -> DocAnchor | None:
    path = payload.get("path")
    version = payload.get("version")
    slice_ref = payload.get("slice_ref")
    span = payload.get("range")
    if (
        not isinstance(path, str)
        or not path
        or not isinstance(version, str)
        or not version
        or not isinstance(span, dict)
    ):
        return None
    span_obj = cast(dict[str, object], span)
    start = span_obj.get("start")
    end = span_obj.get("end")
    if (
        isinstance(start, bool)
        or not isinstance(start, int)
        or isinstance(end, bool)
        or not isinstance(end, int)
    ):
        return None
    seg_id = payload.get("seg_id")
    content_hash = payload.get("content_hash")
    return DocAnchor(
        path=path,
        seg_id=seg_id if isinstance(seg_id, str) and seg_id else None,
        file_version=version,
        content_hash=content_hash if isinstance(content_hash, str) and content_hash else None,
        start=max(0, start),
        end=max(start, end),
        slice_ref=slice_ref if isinstance(slice_ref, str) else "",
        last_used_turn=turn_index,
    )


def extract_doc_anchors_from_messages(
    messages: Sequence[Message], *, turn_index: int
) -> tuple[DocAnchor, ...]:
    """从本轮工具回执中自动抽取成功读取过的 Notebook 文档范围，无需模型手工登记。"""
    found: list[DocAnchor] = []
    for message in messages:
        if message.role is not MessageRole.TOOL or message.name != "play_action":
            continue
        for block in message.content:
            if not isinstance(block, ToolResultBlock) or block.is_error:
                continue
            for part in block.content:
                if not isinstance(part, TextBlock):
                    continue
                try:
                    payload = decode_object(part.text.encode("utf-8"))
                except ValueError:
                    continue
                calls = payload.get("calls")
                if not isinstance(calls, list):
                    continue
                for raw_call in calls:
                    if not isinstance(raw_call, dict):
                        continue
                    call_path = raw_call.get("path")
                    result = raw_call.get("result")
                    if (
                        isinstance(call_path, str)
                        and call_path.endswith("notebook.read")
                        and raw_call.get("state") == "confirmed"
                        and isinstance(result, dict)
                    ):
                        anchor = _extract_anchor_from_notebook_result(
                            dict(result), turn_index=turn_index
                        )
                        if anchor is not None:
                            found.append(anchor)
    return tuple(found)
