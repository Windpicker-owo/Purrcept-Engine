"""Notebook 事件段切分、跨编辑段 ID 对齐、增量差分与归一化向量序列化。"""

from __future__ import annotations

import difflib
import hashlib
import math
import re
from array import array
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict

_HEADING_RE = re.compile(r"^(#{2,3})\s+(.+?)\s*$", re.MULTILINE)
_EXPLICIT_ID_RE = re.compile(r"\s*\[#([0-9a-fA-F]{6,16})\]\s*$")
_SOURCE_TAG_RE = re.compile(r"\[来源[:：]\s*([^\[\]\n]{1,64})\]")
_MAX_SEGMENT_CHARS = 1800
_FUZZY_MATCH_THRESHOLD = 0.55


def new_segment_id() -> str:
    """生成 8 位短十六进制追加段标识，供日记标题 `[#<id>]` 使用。"""
    return uuid4().hex[:8]


class NoteSegment(BaseModel):
    """单篇笔记切分出的事件段及其稳定段 ID、修订号与来源场景。"""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    seg_id: str
    path: str
    ordinal: int
    seg_rev: int = 1
    start_char: int
    end_char: int
    content_hash: str
    heading: str = ""
    text: str
    source_context: str = ""
    occurred_at: float
    status: Literal["active", "deleted"] = "active"


class SegmentWork(BaseModel):
    """后台段级增量整理（ingest）或源段改删后的衍生页靶向复核（reconcile）任务。"""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    seg_id: str
    path: str
    target_rev: int
    kind: Literal["ingest", "reconcile"]
    target_memory_path: str = ""
    diff_json: str | None = None
    queued_at: float
    attempts: int = 0
    next_attempt_at: float = 0.0
    state: Literal["pending", "dead_letter"] = "pending"
    reason: str | None = None


class SegmentHit(BaseModel):
    """段级混合检索命中的单条事件段及其词面/语义/融合得分。"""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    seg_id: str
    path: str
    seg_rev: int
    start_char: int
    end_char: int
    heading: str
    text: str
    source_context: str
    occurred_at: float
    file_version: str
    bm25_score: float = 0.0
    idf_coverage: float = 0.0
    matched_terms: int = 0
    vector_cosine: float | None = None
    rrf_score: float = 0.0


@dataclass(frozen=True, slots=True)
class SegmentDiff:
    """同一路径新旧活跃段列表的增量对比结果。"""

    unchanged: tuple[NoteSegment, ...]
    added: tuple[NoteSegment, ...]
    modified: tuple[tuple[NoteSegment, NoteSegment], ...]
    deleted: tuple[NoteSegment, ...]


@dataclass(frozen=True, slots=True)
class _RawBlock:
    start_char: int
    end_char: int
    heading: str
    explicit_id: str | None
    text: str
    source_context: str
    content_hash: str


def _hash_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _path_prefix(path: str) -> str:
    return hashlib.sha256(path.encode("utf-8")).hexdigest()[:8]


def _extract_source_context(heading: str, text: str) -> str:
    match = _SOURCE_TAG_RE.search(heading)
    if match is not None:
        return match.group(1).strip()
    first_line = text.splitlines()[0] if text else ""
    match = _SOURCE_TAG_RE.search(first_line)
    if match is not None:
        return match.group(1).strip()
    return ""


def _split_long_block(
    full_content: str,
    start: int,
    end: int,
    heading: str,
    explicit_id: str | None,
) -> list[_RawBlock]:
    """将超过单段上限的长节按空行段落边界拆分，保留精确字符偏移。"""
    chunk = full_content[start:end]
    if len(chunk) <= _MAX_SEGMENT_CHARS:
        stripped = chunk.strip()
        if not stripped:
            return []
        lead = len(chunk) - len(chunk.lstrip())
        trail = len(chunk) - len(chunk.rstrip())
        s = start + lead
        e = end - trail
        text = full_content[s:e]
        return [
            _RawBlock(
                start_char=s,
                end_char=e,
                heading=heading,
                explicit_id=explicit_id,
                text=text,
                source_context=_extract_source_context(heading, text),
                content_hash=_hash_text(text),
            )
        ]

    # 按双换行切段，过长单段按硬窗口兜底，确保偏移始终落在原文件坐标内。
    blocks: list[_RawBlock] = []
    pos = start
    part_index = 0
    while pos < end:
        while pos < end and full_content[pos].isspace():
            pos += 1
        if pos >= end:
            break
        limit = min(end, pos + _MAX_SEGMENT_CHARS)
        cut = limit
        if limit < end:
            para = full_content.rfind("\n\n", pos + 200, limit)
            if para != -1:
                cut = para
            else:
                line = full_content.rfind("\n", pos + 200, limit)
                if line != -1:
                    cut = line
        seg_text = full_content[pos:cut].rstrip()
        if seg_text:
            seg_end = pos + len(seg_text)
            part_id = (
                f"{explicit_id}-{part_index}"
                if explicit_id is not None and part_index > 0
                else explicit_id
            )
            blocks.append(
                _RawBlock(
                    start_char=pos,
                    end_char=seg_end,
                    heading=heading,
                    explicit_id=part_id,
                    text=seg_text,
                    source_context=_extract_source_context(heading, seg_text),
                    content_hash=_hash_text(seg_text),
                )
            )
            part_index += 1
        pos = max(cut, pos + 1)
    return blocks


def _raw_blocks(content: str, *, body_start: int) -> list[_RawBlock]:
    body = content[body_start:]
    matches = list(_HEADING_RE.finditer(body))
    if not matches:
        return _split_long_block(content, body_start, len(content), "", None)

    blocks: list[_RawBlock] = []
    # 处理首标题之前的非空导语（忽略单行 H1 标题如 "# 2026-12-12 随笔"）。
    lead_end = body_start + matches[0].start()
    lead_text = content[body_start:lead_end].strip()
    if lead_text and not (lead_text.startswith("# ") and "\n" not in lead_text):
        blocks.extend(_split_long_block(content, body_start, lead_end, "", None))

    for index, match in enumerate(matches):
        sec_start = body_start + match.start()
        sec_end = (
            body_start + matches[index + 1].start() if index + 1 < len(matches) else len(content)
        )
        raw_heading = match.group(2).strip()
        id_match = _EXPLICIT_ID_RE.search(raw_heading)
        if id_match is not None:
            explicit_id: str | None = id_match.group(1).lower()
            clean_heading = raw_heading[: id_match.start()].strip()
        else:
            explicit_id = None
            clean_heading = raw_heading
        blocks.extend(_split_long_block(content, sec_start, sec_end, clean_heading, explicit_id))
    return blocks


def parse_segments(
    path: str,
    content: str,
    *,
    body_start: int,
    occurred_at: float,
    existing: Sequence[NoteSegment] = (),
) -> tuple[NoteSegment, ...]:
    """将 Markdown 正文切分为事件段，并与同路径旧活跃段对齐以稳定保留段 ID 和修订号。"""
    raw = _raw_blocks(content, body_start=body_start)
    if not raw:
        return ()

    prefix = _path_prefix(path)
    active_old = [seg for seg in existing if seg.status == "active"]
    # 删除后的显式 ID 仍有修订历史。恢复时必须跨过墓碑版本，避免旧任务误认新段。
    old_by_id = {seg.seg_id: seg for seg in existing}
    used_old_ids: set[str] = set()
    assigned: list[NoteSegment | None] = [None] * len(raw)

    # 第一轮：按显式 `[#id]` 精确对齐。
    for idx, block in enumerate(raw):
        if block.explicit_id is None:
            continue
        candidate_id = f"seg:{prefix}:{block.explicit_id}"
        if candidate_id in used_old_ids:
            continue
        prior = old_by_id.get(candidate_id)
        used_old_ids.add(candidate_id)
        revision = 1
        timestamp = occurred_at
        if prior is not None:
            if prior.status == "active" and prior.content_hash == block.content_hash:
                revision = prior.seg_rev
                timestamp = prior.occurred_at
            else:
                revision = prior.seg_rev + 1
        assigned[idx] = NoteSegment(
            seg_id=candidate_id,
            path=path,
            ordinal=idx,
            seg_rev=revision,
            start_char=block.start_char,
            end_char=block.end_char,
            content_hash=block.content_hash,
            heading=block.heading,
            text=block.text,
            source_context=block.source_context,
            occurred_at=timestamp,
        )

    # 第二轮：按相同 content_hash 精确对齐未改动段（避免插入新段导致后续隐式段重算）。
    old_by_hash: dict[str, list[NoteSegment]] = {}
    for seg in active_old:
        if seg.seg_id not in used_old_ids:
            old_by_hash.setdefault(seg.content_hash, []).append(seg)
    for idx, block in enumerate(raw):
        if assigned[idx] is not None:
            continue
        candidates = old_by_hash.get(block.content_hash)
        if candidates:
            prior = candidates.pop(0)
            used_old_ids.add(prior.seg_id)
            assigned[idx] = NoteSegment(
                seg_id=prior.seg_id,
                path=path,
                ordinal=idx,
                seg_rev=prior.seg_rev,
                start_char=block.start_char,
                end_char=block.end_char,
                content_hash=block.content_hash,
                heading=block.heading,
                text=block.text,
                source_context=block.source_context,
                occurred_at=prior.occurred_at,
                status="active",
            )

    # 第三轮：对编辑后的剩余段按标题/文本相似度贪心对齐，保活段 ID 并递增 seg_rev。
    unmatched_old = [seg for seg in active_old if seg.seg_id not in used_old_ids]
    unmatched_new = [idx for idx, seg in enumerate(assigned) if seg is None]
    if unmatched_old and unmatched_new:
        scored_pairs: list[tuple[float, int, NoteSegment]] = []
        for idx in unmatched_new:
            block = raw[idx]
            for old_seg in unmatched_old:
                ratio = difflib.SequenceMatcher(None, old_seg.text, block.text).ratio()
                if block.heading and block.heading == old_seg.heading:
                    ratio = max(ratio, 0.75)
                if ratio >= _FUZZY_MATCH_THRESHOLD:
                    scored_pairs.append((ratio, idx, old_seg))
        scored_pairs.sort(key=lambda item: (-item[0], item[1], item[2].ordinal))
        matched_new: set[int] = set()
        for _, idx, old_seg in scored_pairs:
            if idx in matched_new or old_seg.seg_id in used_old_ids:
                continue
            matched_new.add(idx)
            used_old_ids.add(old_seg.seg_id)
            block = raw[idx]
            assigned[idx] = NoteSegment(
                seg_id=old_seg.seg_id,
                path=path,
                ordinal=idx,
                seg_rev=old_seg.seg_rev + 1,
                start_char=block.start_char,
                end_char=block.end_char,
                content_hash=block.content_hash,
                heading=block.heading,
                text=block.text,
                source_context=block.source_context,
                occurred_at=occurred_at,
                status="active",
            )

    # 第四轮：为真正新增的隐式段分配确定性且不碰撞的新段 ID。
    used_final_ids = {seg.seg_id for seg in assigned if seg is not None} | {
        seg.seg_id for seg in existing
    }
    result: list[NoteSegment] = []
    for idx, block in enumerate(raw):
        existing_seg = assigned[idx]
        if existing_seg is not None:
            result.append(existing_seg)
            continue
        salt = 0
        while True:
            seed = f"{path}:{block.heading}:{block.content_hash[:12]}:{salt}"
            local = hashlib.sha256(seed.encode("utf-8")).hexdigest()[:8]
            candidate_id = f"seg:{prefix}:{local}"
            if candidate_id not in used_final_ids:
                used_final_ids.add(candidate_id)
                break
            salt += 1
        result.append(
            NoteSegment(
                seg_id=candidate_id,
                path=path,
                ordinal=idx,
                seg_rev=1,
                start_char=block.start_char,
                end_char=block.end_char,
                content_hash=block.content_hash,
                heading=block.heading,
                text=block.text,
                source_context=block.source_context,
                occurred_at=occurred_at,
                status="active",
            )
        )
    return tuple(result)


def diff_segments(old: Sequence[NoteSegment], new: Sequence[NoteSegment]) -> SegmentDiff:
    """计算同一路径新旧活跃段的未变、新增、修改与删除集合。"""
    old_map = {seg.seg_id: seg for seg in old if seg.status == "active"}
    new_map = {seg.seg_id: seg for seg in new if seg.status == "active"}
    unchanged: list[NoteSegment] = []
    added: list[NoteSegment] = []
    modified: list[tuple[NoteSegment, NoteSegment]] = []
    for seg in new:
        if seg.status != "active":
            continue
        prior = old_map.get(seg.seg_id)
        if prior is None:
            added.append(seg)
        elif prior.content_hash == seg.content_hash and prior.heading == seg.heading:
            unchanged.append(seg)
        else:
            modified.append((prior, seg))
    deleted = tuple(seg for seg in old if seg.status == "active" and seg.seg_id not in new_map)
    return SegmentDiff(tuple(unchanged), tuple(added), tuple(modified), deleted)


def normalize_vector(vector: Sequence[float]) -> tuple[float, ...]:
    """将有限非零向量做 L2 归一化，便于后续直接用点积计算余弦相似度。"""
    norm = math.hypot(*vector)
    if norm == 0 or not math.isfinite(norm):
        raise ValueError("向量范数必须为有限正数。")
    return tuple(component / norm for component in vector)


def pack_vector(vector: Sequence[float]) -> bytes:
    """将向量归一化并编码为紧凑 float32 BLOB。"""
    return array("f", normalize_vector(vector)).tobytes()


def unpack_vector(blob: bytes) -> array[float]:
    """从 float32 BLOB 解码只读浮点数组，配合 math.sumprod 计算余弦点积。"""
    values: array[float] = array("f")
    values.frombytes(blob)
    return values
