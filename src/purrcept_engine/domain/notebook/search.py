"""提供 Notebook 的中英文分词查询规则与原文命中片段截取。"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass


def index_terms(text: str) -> tuple[str, ...]:
    """提取用于 FTS5 索引的中文单字、相邻双字与小写拉丁词（按首次出现顺序去重）。"""
    terms: list[str] = []
    for word in re.findall(r"[\u3400-\u9fff]+|[a-z0-9_]+", text.casefold()):
        if "\u3400" <= word[0] <= "\u9fff":
            terms.extend(word)
            terms.extend(word[index : index + 2] for index in range(len(word) - 1))
        else:
            terms.append(word)
    return tuple(dict.fromkeys(terms))


def query_terms(query: str) -> tuple[str, ...]:
    """优先返回双字和拉丁查询词；仅当不存在此类词时才回退到中文单字。"""
    terms = index_terms(query)
    specific = tuple(term for term in terms if len(term) > 1 or term.isascii())
    return specific or terms


@dataclass(frozen=True, slots=True)
class SearchSnippet:
    """命中笔记的连续原文片段及其字符半开区间。"""

    text: str
    start: int
    end: int
    matched: bool


def search_snippet(
    text: str, query: str, *, body_start: int = 0, max_chars: int = 240
) -> SearchSnippet:
    """从原文中截取完整查询或覆盖最多不同查询词的连续窗口。"""
    if not 0 <= body_start <= len(text) or max_chars < 1:
        raise ValueError("Notebook 片段范围或字符上限无效。")
    terms = query_terms(query)
    literal = query.strip()
    exact = re.search(re.escape(literal), text, re.IGNORECASE) if literal else None
    anchor: int | None = None
    if exact is not None:
        anchor = exact.start()
        context = max(0, min(40, max_chars - len(exact.group())))
    elif terms:
        pattern = "(?=(" + "|".join(re.escape(term) for term in terms) + "))"
        matches = tuple(re.finditer(pattern, text, re.IGNORECASE))
        if matches:
            anchor = matches[0].start()
        matches = tuple(match for match in matches if len(match.group(1)) <= max_chars)
        counts: Counter[str] = Counter()
        right, best = 0, 0
        for left, match in enumerate(matches):
            while right < len(matches) and matches[right].end(1) - match.start() <= max_chars:
                counts[matches[right].group(1).casefold()] += 1
                right += 1
            if len(counts) > best:
                best, anchor = len(counts), match.start()
            term = matches[left].group(1).casefold()
            counts[term] -= 1
            if not counts[term]:
                del counts[term]
        context = 0
    else:
        context = 0

    matched = anchor is not None
    start = max(0, anchor - context) if anchor is not None else body_start
    if not matched:
        while start < len(text) and text[start].isspace():
            start += 1
    end = min(len(text), start + max_chars)
    return SearchSnippet(text[start:end], start, end, matched)
