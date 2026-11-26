"""从 Bing / DuckDuckGo 搜索结果页 HTML 中提取标题、链接与摘要。"""

from __future__ import annotations

from html.parser import HTMLParser
from urllib.parse import parse_qs, quote_plus, unquote, urlparse

from purrcept_engine.plugins.browser.driver import BrowserSettings, SearchEngine

_BING = "https://www.bing.com/search?q={query}"
_DUCKDUCKGO = "https://html.duckduckgo.com/html/?q={query}"


def build_search_url(settings: BrowserSettings, query: str) -> str:
    """根据搜索引擎配置与查询词构造搜索 URL。"""
    encoded = quote_plus(query.strip())
    template = settings.search_url.strip() if settings.search_url else ""
    if not template:
        template = _BING if settings.search_engine is SearchEngine.BING else _DUCKDUCKGO
    if "{query}" in template:
        return template.replace("{query}", encoded)
    separator = "&" if "?" in template else "?"
    return f"{template}{separator}q={encoded}"


def parse_search_results(html: str, *, engine: SearchEngine, limit: int) -> list[dict[str, str]]:
    """解析搜索引擎结果页 HTML 并去重截断至 limit 条。"""
    if engine is SearchEngine.DUCKDUCKGO:
        hits = _DuckDuckGoParser.collect(html)
    else:
        hits = _BingParser.collect(html)
    unique: list[dict[str, str]] = []
    seen: set[str] = set()
    for hit in hits:
        url = hit["url"]
        if not url or url in seen:
            continue
        seen.add(url)
        unique.append(hit)
        if len(unique) >= limit:
            break
    return unique


class _BingParser(HTMLParser):
    """提取 Bing 搜索页 ``li.b_algo`` 中的标题、链接与摘要。"""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.hits: list[dict[str, str]] = []
        self._in_algo = 0
        self._in_title = False
        self._in_snippet = False
        self._href = ""
        self._title: list[str] = []
        self._snippet: list[str] = []

    @classmethod
    def collect(cls, html: str) -> list[dict[str, str]]:
        parser = cls()
        parser.feed(html)
        parser.close()
        return parser.hits

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        mapping = {key: value or "" for key, value in attrs}
        classes = mapping.get("class", "")
        if tag == "li" and "b_algo" in classes.split():
            self._in_algo += 1
            self._href = ""
            self._title = []
            self._snippet = []
            return
        if not self._in_algo:
            return
        if tag in {"h2", "h3"}:
            self._in_title = True
            return
        if tag == "a" and self._in_title and not self._href:
            self._href = mapping.get("href", "")
            return
        if tag == "p" and "b_algoSlug" not in classes:
            self._in_snippet = True

    def handle_endtag(self, tag: str) -> None:
        if tag in {"h2", "h3"} and self._in_title:
            self._in_title = False
            return
        if tag == "p" and self._in_snippet:
            self._in_snippet = False
            return
        if tag == "li" and self._in_algo:
            self._flush()
            self._in_algo -= 1

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self._title.append(data)
        elif self._in_snippet:
            self._snippet.append(data)

    def _flush(self) -> None:
        title = "".join(self._title).strip()
        url = _clean_bing_url(self._href)
        snippet = "".join(self._snippet).strip()
        if title and url:
            self.hits.append({"title": title, "url": url, "snippet": snippet})


class _DuckDuckGoParser(HTMLParser):
    """提取 DuckDuckGo 结果页中的 ``result__a`` 与 ``result__snippet``。"""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.hits: list[dict[str, str]] = []
        self._in_title = False
        self._in_snippet = False
        self._href = ""
        self._title: list[str] = []
        self._snippet: list[str] = []

    @classmethod
    def collect(cls, html: str) -> list[dict[str, str]]:
        parser = cls()
        parser.feed(html)
        parser.close()
        parser._flush()
        return parser.hits

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        mapping = {key: value or "" for key, value in attrs}
        classes = mapping.get("class", "")
        tokens = classes.split()
        if tag == "a" and "result__a" in tokens:
            self._flush()
            self._in_title = True
            self._href = mapping.get("href", "")
            self._title = []
            return
        if tag in {"a", "td"} and "result__snippet" in tokens:
            self._in_snippet = True
            self._snippet = []

    def handle_endtag(self, tag: str) -> None:
        if tag == "a" and self._in_title:
            self._in_title = False
            return
        if tag in {"a", "td"} and self._in_snippet:
            self._in_snippet = False

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self._title.append(data)
        elif self._in_snippet:
            self._snippet.append(data)

    def _flush(self) -> None:
        title = "".join(self._title).strip()
        url = _clean_ddg_url(self._href)
        snippet = "".join(self._snippet).strip()
        if title and url:
            self.hits.append({"title": title, "url": url, "snippet": snippet})
        self._href = ""
        self._title = []
        self._snippet = []


def _clean_bing_url(url: str) -> str:
    """展开 Bing 已知跳转参数中的目标链接。"""
    stripped = url.strip()
    if not stripped:
        return ""
    parsed = urlparse(stripped)
    if parsed.path == "/ck/a" or "bing.com/ck/" in stripped:
        query = parse_qs(parsed.query)
        for key in ("u", "r"):
            raw = query.get(key, [""])[0]
            if raw:
                return unquote(raw)
    return stripped


def _clean_ddg_url(url: str) -> str:
    """展开 DuckDuckGo 跳转链接中的 uddg 参数。"""
    stripped = url.strip()
    if not stripped:
        return ""
    parsed = urlparse(stripped)
    if "duckduckgo.com/l/" in stripped:
        query = parse_qs(parsed.query)
        target = query.get("uddg", [""])[0]
        if target:
            return unquote(target)
    return stripped


__all__ = ["build_search_url", "parse_search_results"]
