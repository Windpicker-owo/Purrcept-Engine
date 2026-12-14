"""提供 Notebook 的中英文分词查询规则与原文命中片段截取。"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass

_CN_STOPWORDS: frozenset[str] = frozenset(
    {
        "上次",
        "那个",
        "这个",
        "之前",
        "刚才",
        "现在",
        "今天",
        "昨天",
        "明天",
        "最近",
        "时候",
        "什么",
        "怎么",
        "为什么",
        "哪里",
        "哪个",
        "一下",
        "一点",
        "一些",
        "觉得",
        "感觉",
        "应该",
        "可能",
        "可以",
        "还是",
        "已经",
        "就是",
        "不是",
        "没有",
        "知道",
        "以为",
        "好像",
        "其实",
        "然后",
        "但是",
        "因为",
        "所以",
        "如果",
        "虽然",
        "不过",
        "对了",
        "话说",
        "咱们",
        "我们",
        "你们",
        "他们",
        "她们",
        "自己",
        "大家",
        "哈哈",
        "呵呵",
        "嗯嗯",
        "好的",
        "行吧",
        "好吧",
        "谢谢",
        "没事",
        "算了",
        "真的",
        "确实",
        "地方",
        "东西",
        "事情",
        "问题",
        "方面",
        "意思",
        "这样",
        "那样",
        "这么",
        "那么",
        "非常",
        "比较",
        "有点",
        "一起",
        "不要",
        "不能",
        "不会",
        "还要",
        "还有",
        "过来",
        "过去",
        "出来",
        "进去",
        "起来",
        "下来",
        "看看",
        "说说",
        "想想",
        "问问",
        "聊聊",
        "关于",
        "对于",
        "按照",
        "通过",
    }
)


def index_tokens(text: str) -> tuple[str, ...]:
    """提取保留词频（TF）的 FTS5 索引词元：中文单字、相邻双字与小写拉丁词。"""
    tokens: list[str] = []
    for word in re.findall(r"[\u3400-\u9fff]+|[a-z0-9_]+", text.casefold()):
        if "\u3400" <= word[0] <= "\u9fff":
            tokens.extend(word)
            tokens.extend(word[index : index + 2] for index in range(len(word) - 1))
        else:
            tokens.append(word)
    return tuple(tokens)


def index_terms(text: str) -> tuple[str, ...]:
    """提取去重后的中英文词元（按首次出现顺序），供查询词展开与覆盖率计算使用。"""
    return tuple(dict.fromkeys(index_tokens(text)))


def query_terms(query: str) -> tuple[str, ...]:
    """优先返回双字和拉丁查询词；仅当不存在此类词时才回退到中文单字。"""
    terms = index_terms(query)
    specific = tuple(term for term in terms if len(term) > 1 or term.isascii())
    return specific or terms


# 仅在日常聊天自动检索时切分掉纯虚词/代词/语气词边界，避免“推荐的蓝莓”切出“荐的”“的蓝”等伪双字词。
_CN_BOUNDARY_PARTICLES: frozenset[str] = frozenset(
    "的了吗呢啊吧呀哦嘛啦哈嗯哇哟呗么咱你我他她它这那哪谁怎"
)


def auto_query_terms(query: str) -> tuple[str, ...]:
    """为日常聊天自动检索提取去虚词边界与停用词后的高区分度查询词（仅保留双字与拉丁词）。"""
    # 先用空白打断高频虚词/代词，避免相邻实词与虚词拼成噪声双字词。
    cleaned = "".join(" " if ch in _CN_BOUNDARY_PARTICLES else ch for ch in query)
    terms = index_terms(cleaned)
    filtered = tuple(
        term
        for term in terms
        if (len(term) > 1 or (term.isascii() and len(term) >= 2))
        and term not in _CN_STOPWORDS
        and not term.isdigit()
    )
    return filtered


def lexical_coverage(query_tokens: tuple[str, ...], text: str) -> tuple[int, float]:
    """计算候选段对查询词的去重命中个数与比例，抑制长废话段靠高频词刷分。"""
    if not query_tokens:
        return 0, 0.0
    folded = text.casefold()
    matched = sum(1 for token in query_tokens if token in folded)
    return matched, matched / len(query_tokens)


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
