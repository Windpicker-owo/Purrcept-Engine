"""解析 Markdown 笔记的 frontmatter 元数据、技能目录条目与记忆来源区块。"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import PurePosixPath

from purrcept_engine.values import JsonObject

MEMORY_POINTS = "## 要点\n"
MEMORY_SOURCES = "\n## 来源\n"
_SOURCE_LINE = re.compile(r"- (slice:[0-9a-f]{64})")


@dataclass(frozen=True, slots=True)
class ParsedNote:
    """已解析的 Markdown 笔记及其 frontmatter、正文偏移和内容哈希。"""

    path: str
    name: str
    description: str | None
    content: str
    body_start: int
    version: str
    byte_count: int
    occurred_at: float
    summary: str | None = None

    @property
    def skill(self) -> bool:
        """声明了 description 适用说明的笔记视为技能。"""
        return self.description is not None

    def catalog_entry(self, read_path: str) -> JsonObject:
        """生成不含正文的技能目录条目。"""
        return {
            "path": self.path,
            "name": self.name,
            "description": self.description,
            "version": self.version,
            "read": read_path,
        }


def parse_note(
    path: str, content: str, *, version: str, byte_count: int, occurred_at: float
) -> ParsedNote:
    """解析笔记首部的单行 frontmatter（name / description / summary）及正文起点。"""
    lines = content.splitlines(keepends=True)
    metadata: dict[str, str] = {}
    body_start = 0
    if lines and lines[0].lstrip("\ufeff").strip() == "---":
        offset = len(lines[0])
        for index, line in enumerate(lines[1:], 1):
            offset += len(line)
            if line.strip() == "---":
                body_start = offset
                for item in lines[1:index]:
                    key, separator, value = item.strip().partition(":")
                    if separator and key.lower() in ("name", "description", "summary"):
                        value = value.strip()
                        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
                            value = value[1:-1]
                        if value.strip():
                            metadata[key.lower()] = value.strip()
                break
    note_path = PurePosixPath(path)
    default_name = (
        note_path.parent.name
        if note_path.name.lower() == "skill.md" and note_path.parent.name
        else note_path.stem
    )
    return ParsedNote(
        path,
        metadata.get("name", default_name),
        metadata.get("description"),
        content,
        body_start,
        version,
        byte_count,
        occurred_at,
        metadata.get("summary"),
    )


def note_preview(note: ParsedNote, *, max_chars: int = 140) -> str:
    """优先返回 frontmatter 摘要，否则取正文首个非空行作为简短线索。"""
    if note.summary:
        return " ".join(note.summary.split())[:max_chars]
    for line in note.content[note.body_start :].splitlines():
        preview = " ".join(line.lstrip("# ").split())
        if preview:
            return preview[:max_chars]
    return ""


def memory_sections(body: str) -> tuple[str, tuple[str, ...]]:
    """分离记忆正文与文末的 `## 来源` slice 引用区。"""
    text = body.replace("\r\n", "\n").strip()
    points, separator, source_text = text.rpartition(MEMORY_SOURCES)
    lines = [line.strip() for line in source_text.splitlines() if line.strip()]
    if separator and lines and all(_SOURCE_LINE.fullmatch(line) for line in lines):
        return points.removeprefix(MEMORY_POINTS).strip(), tuple(line[2:] for line in lines)
    return text.removeprefix(MEMORY_POINTS).strip(), ()


def note_overview(note: ParsedNote) -> str:
    """返回笔记概览：memory/ 页返回去除来源区后的凝练正文，普通页沿用 `## 概览` 或首行预览。"""
    body = note.content[note.body_start :].replace("\r\n", "\n").lstrip()
    if note.path.startswith("memory/"):
        points, _ = memory_sections(body)
        if points:
            return points
    marker = "## 概览\n"
    if marker in body:
        return body.split(marker, 1)[1].split("\n## ", 1)[0].strip()
    return note_preview(note)


def render_memory_page(summary: str, content: str, sources: Sequence[str] = ()) -> str:
    """将摘要、自由 Markdown 正文与可选来源列表渲染为标准记忆页。"""
    clean_summary = summary.strip()
    clean_body = content.replace("\r\n", "\n").strip()
    parts = [f"---\nsummary: {clean_summary}\n---\n\n{clean_body}\n"]
    unique_sources = tuple(dict.fromkeys(sources))
    if unique_sources:
        parts.append("\n## 来源\n" + "\n".join(f"- {ref}" for ref in unique_sources) + "\n")
    return "".join(parts)


def update_frontmatter_summary(content: str, summary: str) -> str:
    """更新或插入笔记首部 frontmatter 中的 summary 字段，保留其余正文不变。"""
    clean_summary = summary.strip()
    newline = "\r\n" if "\r\n" in content else "\n"
    lines = content.splitlines(keepends=True)
    if lines and lines[0].lstrip("\ufeff").strip() == "---":
        for index, line in enumerate(lines[1:], 1):
            if line.strip() == "---":
                header = list(lines[1:index])
                for pos, item in enumerate(header):
                    key, sep, _ = item.strip().partition(":")
                    if sep and key.lower() == "summary":
                        header[pos] = f"summary: {clean_summary}{newline}"
                        break
                else:
                    header.append(f"summary: {clean_summary}{newline}")
                return "".join([lines[0], *header, *lines[index:]])
    return f"---{newline}summary: {clean_summary}{newline}---{newline}{newline}{content}"


def merge_memory_sources(content: str, add_sources: Sequence[str]) -> str:
    """将新增 slice 引用去重合并到文末 `## 来源` 区块，保留已有历史来源。"""
    unique_add = tuple(dict.fromkeys(add_sources))
    if not unique_add:
        return content
    normalized = content.replace("\r\n", "\n")
    head, separator, tail = normalized.rpartition(MEMORY_SOURCES)
    tail_lines = [line.strip() for line in tail.splitlines() if line.strip()]
    if separator and tail_lines and all(_SOURCE_LINE.fullmatch(line) for line in tail_lines):
        existing = tuple(line[2:] for line in tail_lines)
        merged = tuple(dict.fromkeys((*existing, *unique_add)))
        if merged == existing:
            return content
        return head.rstrip() + "\n\n## 来源\n" + "\n".join(f"- {ref}" for ref in merged) + "\n"
    return (
        normalized.rstrip() + "\n\n## 来源\n" + "\n".join(f"- {ref}" for ref in unique_add) + "\n"
    )


def append_memory_body(content: str, addition: str, add_sources: Sequence[str] = ()) -> str:
    """在文末 `## 来源` 区块之前追加新正文，并合并新增来源引用。"""
    clean_addition = addition.replace("\r\n", "\n").strip()
    normalized = content.replace("\r\n", "\n")
    head, separator, tail = normalized.rpartition(MEMORY_SOURCES)
    tail_lines = [line.strip() for line in tail.splitlines() if line.strip()]
    if separator and tail_lines and all(_SOURCE_LINE.fullmatch(line) for line in tail_lines):
        existing_sources = tuple(line[2:] for line in tail_lines)
        merged_sources = tuple(dict.fromkeys((*existing_sources, *add_sources)))
        body_part = head.rstrip()
        combined = f"{body_part}\n{clean_addition}\n" if body_part else f"{clean_addition}\n"
        return combined + "\n## 来源\n" + "\n".join(f"- {ref}" for ref in merged_sources) + "\n"
    body_part = normalized.rstrip()
    combined = f"{body_part}\n{clean_addition}\n" if body_part else f"{clean_addition}\n"
    return merge_memory_sources(combined, add_sources)
