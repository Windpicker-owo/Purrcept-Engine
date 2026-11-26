"""将完整网页 HTML 抽取为 Markdown（trafilatura 优先，回退基础 HTML 解析）或纯文本。"""

from __future__ import annotations

from html.parser import HTMLParser
from re import compile as compile_re

_WHITESPACE = compile_re(r"[ \t]+\n")
_MULTI_BLANK = compile_re(r"\n{3,}")
_SKIP_TAGS = frozenset({"script", "style", "noscript", "svg", "template"})
_BLOCK_TAGS = frozenset(
    {"p", "div", "section", "article", "header", "footer", "main", "blockquote", "br", "tr"}
)
_HEADINGS = {f"h{level}": level for level in range(1, 7)}


def html_to_markdown(html: str) -> tuple[str, str]:
    """将完整 HTML 转为 Markdown，返回 (正文, renderer 名称)。"""
    from trafilatura import extract

    extracted = extract(
        html,
        output_format="markdown",
        include_links=True,
        include_tables=True,
        include_comments=False,
    )
    if extracted is not None and extracted.strip():
        return extracted.strip(), "trafilatura"
    parser = _MarkdownParser()
    parser.feed(html)
    parser.close()
    return parser.text(), "basic-html"


def html_to_text(html: str) -> str:
    """从完整 HTML 提取可见纯文本并保留块级换行。"""
    parser = _TextParser()
    parser.feed(html)
    parser.close()
    return parser.text()


class _MarkdownParser(HTMLParser):
    """基础 HTML 到 Markdown 转换器，跳过 script/style 等不可见标签。"""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._chunks: list[str] = []
        self._skip_depth = 0
        self._href: str | None = None
        self._link_text: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in _SKIP_TAGS:
            self._skip_depth += 1
            return
        if self._skip_depth:
            return
        if tag in _HEADINGS:
            self._chunks.append("\n" + "#" * _HEADINGS[tag] + " ")
            return
        if tag in {"li"}:
            self._chunks.append("\n- ")
            return
        if tag in {"ul", "ol"}:
            self._chunks.append("\n")
            return
        if tag in _BLOCK_TAGS:
            self._chunks.append("\n")
            return
        if tag == "a":
            href = dict(attrs).get("href")
            self._href = href
            self._link_text = []
            return
        if tag in {"code", "pre"}:
            self._chunks.append("`")

    def handle_endtag(self, tag: str) -> None:
        if tag in _SKIP_TAGS and self._skip_depth:
            self._skip_depth -= 1
            return
        if self._skip_depth:
            return
        if tag == "a":
            label = "".join(self._link_text).strip()
            href = self._href
            self._href = None
            self._link_text = []
            if label and href:
                self._chunks.append(f"[{label}]({href})")
            elif label:
                self._chunks.append(label)
            return
        if tag in {"code", "pre"}:
            self._chunks.append("`")
            return
        if tag in _HEADINGS or tag in _BLOCK_TAGS or tag in {"ul", "ol", "li"}:
            self._chunks.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip_depth:
            return
        if self._href is not None:
            self._link_text.append(data)
            return
        self._chunks.append(data)

    def text(self) -> str:
        joined = "".join(self._chunks)
        joined = _WHITESPACE.sub("\n", joined)
        joined = _MULTI_BLANK.sub("\n\n", joined)
        return joined.strip()


class _TextParser(HTMLParser):
    """可见文本提取器，跳过嵌套的不可见标签。"""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._chunks: list[str] = []
        self._skip_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        del attrs
        if tag in _SKIP_TAGS:
            self._skip_depth += 1
            return
        if self._skip_depth:
            return
        if tag in _BLOCK_TAGS or tag in _HEADINGS or tag == "li" or tag == "br":
            self._chunks.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in _SKIP_TAGS and self._skip_depth:
            self._skip_depth -= 1

    def handle_data(self, data: str) -> None:
        if self._skip_depth:
            return
        self._chunks.append(data)

    def text(self) -> str:
        joined = "".join(self._chunks)
        joined = _WHITESPACE.sub("\n", joined)
        joined = _MULTI_BLANK.sub("\n\n", joined)
        return joined.strip()
