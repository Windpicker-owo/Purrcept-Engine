"""只替换SDK对象取得接缝，验证真实PatchrightDriver注册与执行保护流程。

不启动浏览器、不发HTTP。窄替身实现本批实际使用的SDK方法，类型cast仅在
SDK回调要求具体Route的位置确认替身边界，不借助Any或跳过生产参数校验。
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Literal, cast

import pytest
from patchright import async_api
from patchright.async_api import Error, Route

from purrcept_engine.app.evidence import EvidenceAccess
from purrcept_engine.infrastructure.sqlite.store import Store
from purrcept_engine.plugins.browser.driver import (
    BrowserActionError,
    BrowserError,
    BrowserInputError,
)
from purrcept_engine.plugins.browser.patchright import PatchrightDriver
from purrcept_engine.plugins.browser.session import BrowserSession
from purrcept_engine.plugins.browser.settings import BrowserSettings
from purrcept_engine.values import JsonObject


class DocumentSession:
    """公开CDP JSON回调替身，事件ACK留日志，能冻结实际发送以验证有界任务。"""

    def __init__(self) -> None:
        self.callback: Callable[[dict[str, object]], None] | None = None
        self.on_close: Callable[[dict[str, object]], None] | None = None
        self.sent: list[tuple[str, JsonObject | None]] = []
        self.changed = asyncio.Event()
        self.sending = asyncio.Event()
        self.release = asyncio.Event()
        self.block = False
        self.detached = False
        self.send_error: Error | None = None

    def on(self, event: str, callback: Callable[[dict[str, object]], None]) -> None:
        if event == "close":
            self.on_close = callback
        else:
            assert event == "Fetch.requestPaused"
            self.callback = callback

    async def send(self, method: str, params: JsonObject | None = None) -> object:
        if self.block:
            self.sending.set()
            await self.release.wait()
        self.sent.append((method, params))
        self.changed.set()
        if self.send_error is not None:
            error, self.send_error = self.send_error, None
            raise error
        return {}

    async def detach(self) -> None:
        self.detached = True
        if self.on_close is not None:
            self.on_close({})

    async def event(self, request_id: str, url: str) -> None:
        assert self.callback is not None
        self.changed.clear()
        self.callback({"requestId": request_id, "request": {"url": url}})
        await asyncio.wait_for(self.changed.wait(), 1)


class Locator:
    """确认次序/默认参数替身，Enter失败仍可检验前面已写文本。"""

    def __init__(self) -> None:
        self.calls: list[tuple[str, object]] = []
        self.enter_error = False

    async def count(self) -> int:
        return 1

    def nth(self, offset: int) -> Locator:
        assert offset == 0
        return self

    async def is_visible(self) -> bool:
        return True

    async def get_attribute(self, name: str) -> str | None:
        return "示例" if name == "aria-label" else None

    async def inner_text(self) -> str:
        return "示例"

    async def evaluate(self, expression: str) -> object:
        self.calls.append(("evaluate", expression))
        return "button"

    async def click(self, **options: float) -> None:
        self.calls.append(("click", options["timeout"]))

    async def fill(self, text: str, **options: float) -> None:
        self.calls.append(("fill", (text, options["timeout"])))

    async def press_sequentially(self, text: str, *, delay: float, **options: float) -> None:
        self.calls.append(("type", (text, delay, options["timeout"])))

    async def press(self, text: str, **options: float) -> None:
        self.calls.append(("press", (text, options["timeout"])))
        if self.enter_error:
            raise Error("offline Enter failure")

    async def screenshot(self, *, type: Literal["jpeg"], quality: int) -> bytes:
        self.calls.append(("screenshot", (type, quality)))
        return b"offline image"


class Page:
    """只有当前URL和题名，没有网络或真实页面对象。"""

    def __init__(self, *, opener: Page | None = None) -> None:
        self.url = "https://allowed.example/start"
        self.locator = Locator()
        self.parent = opener
        self.title_error = False
        self.closed = False
        self.session = DocumentSession()
        self.on_goto: Callable[[], None] | None = None
        self.visits: list[str] = []
        self.navigated: Callable[[object], None] | None = None

    def on(self, event: str, callback: Callable[[object], None]) -> None:
        if event == "crash":
            return
        assert event == "framenavigated"
        self.navigated = callback

    async def goto(self, url: str, **options: object) -> None:
        assert options["wait_until"] == "domcontentloaded"
        self.visits.append(url)
        if self.on_goto is not None:
            self.on_goto()
        self.url = url

    async def close(self) -> None:
        self.closed = True
        await self.session.detach()

    def is_closed(self) -> bool:
        return self.closed

    async def title(self) -> str:
        if self.title_error:
            raise Error("offline title failure")
        return "离线网页"

    async def content(self) -> str:
        return "<p>离线内容</p>"

    async def opener(self) -> Page | None:
        return self.parent

    def get_by_role(self, role: str) -> Locator:
        return self.locator


class Frame:
    def __init__(self, page: Page) -> None:
        self.page = page


class Request:
    def __init__(self, page: Page | None, *, document: bool = True) -> None:
        self.page = page
        self.document = document

    def is_navigation_request(self) -> bool:
        return self.document

    @property
    def frame(self) -> Frame:
        if self.page is None:
            raise Error("Frame for this navigation request is not available")
        return Frame(self.page)


class RouteSpy:
    def __init__(self, page: Page | None, *, document: bool = True) -> None:
        self.request = Request(page, document=document)
        self.calls: list[str] = []

    async def abort(self, reason: str) -> None:
        self.calls.append("abort:" + reason)

    async def continue_(self) -> None:
        self.calls.append("continue")


class Context:
    """记下生产注册的真实route回调，不另写相同策略算法。"""

    def __init__(self) -> None:
        self.pages = [Page()]
        self.guard: Callable[[Route], Awaitable[None]] | None = None
        self.unrouted = False
        self.closed = False

    @property
    def session(self) -> DocumentSession:
        return self.pages[-1].session

    async def new_page(self) -> Page:
        page = Page()
        page.url = "about:blank"
        self.pages.append(page)
        return page

    async def new_cdp_session(self, page: Page) -> DocumentSession:
        assert page in self.pages
        return page.session

    async def route(self, pattern: str, callback: Callable[[Route], Awaitable[None]]) -> None:
        assert pattern == "**/*" and self.guard is None
        self.guard = callback

    async def unroute(self, pattern: str, callback: Callable[[Route], Awaitable[None]]) -> None:
        assert pattern == "**/*" and callback == self.guard
        self.unrouted = True

    async def close(self) -> None:
        self.closed = True
        for page in self.pages:
            page.closed = True


class Browser:
    def __init__(self, context: Context) -> None:
        self.contexts = [context]
        self.closed = False

    async def close(self) -> None:
        self.closed = True
        await self.contexts[0].close()


class Chromium:
    def __init__(self, browser: Browser) -> None:
        self.browser = browser
        self.calls: list[str] = []
        self.launch_options: dict[str, object] = {}

    async def launch_persistent_context(self, directory: str, **options: object) -> Context:
        """冻结 SDK 启动选项，校验本机资源的信号所有权。"""
        self.calls.append(directory)
        self.launch_options = options
        return self.browser.contexts[0]

    async def connect_over_cdp(self, url: str) -> Browser:
        self.calls.append(url)
        return self.browser


class Playwright:
    def __init__(self, browser: Browser) -> None:
        self.chromium = Chromium(browser)
        self.stopped = False

    async def start(self) -> Playwright:
        return self

    async def stop(self) -> None:
        self.stopped = True


def setup(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> tuple[PatchrightDriver, Context, Playwright]:
    context = Context()
    sdk = Playwright(Browser(context))
    monkeypatch.setattr(async_api, "async_playwright", lambda: sdk)
    settings = BrowserSettings(user_data_dir=tmp_path, cdp_url="http://offline.invalid:9222")
    return PatchrightDriver(settings), context, sdk


def policy(url: str) -> str:
    if not url.startswith("https://allowed.example/"):
        raise BrowserInputError("offline blocked URL")
    return url


@pytest.mark.asyncio
async def test_owned_browser_leaves_shutdown_signals_to_host(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """SDK 不得抢先响应进程信号，否则宿主的 CDP 收尾会失去连接。"""
    _, context, sdk = setup(monkeypatch, tmp_path)
    driver = PatchrightDriver(BrowserSettings(user_data_dir=tmp_path, channel=""))
    await driver.start()
    try:
        await driver.set_navigation_policy(policy)
        assert sdk.chromium.launch_options["handle_sigint"] is False
        assert sdk.chromium.launch_options["handle_sigterm"] is False
        assert sdk.chromium.launch_options["handle_sighup"] is False
    finally:
        await driver.close()
    assert context.session.detached and context.closed and sdk.stopped


@pytest.mark.asyncio
async def test_registered_document_guard_checks_each_redirect_without_subresource_policy(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    driver, context, sdk = setup(monkeypatch, tmp_path)
    await driver.start()
    try:
        await driver.set_navigation_policy(policy)
        session = context.session
        assert session.sent[:2] == [
            ("Network.setBypassServiceWorker", {"bypass": True}),
            (
                "Fetch.enable",
                {"patterns": [{"resourceType": "Document", "requestStage": "Request"}]},
            ),
        ]
        await session.event("first", "https://allowed.example/start")
        await session.event("redirect", "https://blocked.example/after")
        assert session.sent[-2:] == [
            ("Fetch.continueRequest", {"requestId": "first"}),
            ("Fetch.failRequest", {"requestId": "redirect", "errorReason": "BlockedByClient"}),
        ]
        assert context.guard is not None
        subresource = RouteSpy(None, document=False)
        await context.guard(cast(Route, subresource))
        assert subresource.calls == ["continue"]
    finally:
        await driver.close()
    assert context.unrouted and context.closed and context.session.detached and sdk.stopped
    assert sdk.chromium.calls == ["http://offline.invalid:9222"]


@pytest.mark.asyncio
async def test_registered_route_blocks_popup_unknown_frame_and_descendants(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    driver, context, _ = setup(monkeypatch, tmp_path)
    await driver.start()
    try:
        await driver.set_navigation_policy(policy)
        assert context.guard is not None
        for page in (
            None,
            Page(opener=context.pages[0]),
            Page(opener=Page(opener=context.pages[0])),
        ):
            route = RouteSpy(page)
            await context.guard(cast(Route, route))
            assert route.calls == ["abort:blockedbyclient"]
        unrelated = RouteSpy(Page())
        await context.guard(cast(Route, unrelated))
        assert unrelated.calls == ["continue"]
        assert (await driver.view()).blocked == "popup"
    finally:
        await driver.close()


@pytest.mark.asyncio
async def test_real_click_keeps_handler_and_actual_navigation_invalidates_handles(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    driver, context, _ = setup(monkeypatch, tmp_path)
    await driver.start()
    try:
        await driver.set_navigation_policy(policy)
        snapshot = await driver.snapshot(interactive=True)
        handle = snapshot.refs["e1"]
        await driver.click(handle)
        calls = context.pages[0].locator.calls
        assert calls[0][0] == "evaluate" and "'_blank'" in str(calls[0][1])
        assert "'_self'" in str(calls[0][1]) and calls[1] == ("click", 30000.0)
        snapshot = await driver.snapshot(interactive=False)
        callback = context.pages[0].navigated
        assert callback is not None
        callback(object())
        with pytest.raises(BrowserInputError):
            await driver.click(snapshot.refs["e1"])
    finally:
        await driver.close()


@pytest.mark.asyncio
async def test_enter_failure_preserves_confirmed_text_and_unknown_submission(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    driver, context, _ = setup(monkeypatch, tmp_path)
    await driver.start()
    try:
        await driver.set_navigation_policy(policy)
        snapshot = await driver.snapshot(interactive=True)
        context.pages[0].locator.enter_error = True
        with pytest.raises(BrowserActionError) as raised:
            await driver.type_text(snapshot.refs["e1"], "测试", delay_ms=40, submit=True)
        assert raised.value.facts == {
            "operation": "type",
            "focus": "confirmed",
            "cleared": "confirmed",
            "input": "confirmed",
            "submission": "unknown",
        }
        assert context.pages[0].locator.calls == [
            ("click", 30000.0),
            ("fill", ("", 30000.0)),
            ("type", ("测试", 40, 30000.0)),
            ("press", ("Enter", 30000.0)),
        ]
    finally:
        await driver.close()


@pytest.mark.asyncio
async def test_document_burst_checks_every_request_without_poisoning_page(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    driver, context, _ = setup(monkeypatch, tmp_path)
    await driver.start()
    try:
        await driver.set_navigation_policy(policy)
        callback = context.session.callback
        assert callback is not None
        context.session.block = True
        for offset in range(80):
            host = "blocked" if offset % 2 else "allowed"
            callback({"requestId": str(offset), "request": {"url": f"https://{host}.example/doc"}})
        context.session.release.set()
        await context.session.event("last", "https://allowed.example/doc")
        for offset, (method, params) in enumerate(context.session.sent[2:-1]):
            assert method == ("Fetch.failRequest" if offset % 2 else "Fetch.continueRequest")
            assert params is not None and params["requestId"] == str(offset)
        assert len(context.session.sent) == 83
        assert (await driver.view()).url == context.pages[0].url
        assert len(context.pages) == 1
    finally:
        await driver.close()
    assert context.session.detached and context.closed


@pytest.mark.parametrize("host", ["allowed", "blocked"])
async def test_withdrawn_request_does_not_invalidate_guard(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, host: str
) -> None:
    driver, context, _ = setup(monkeypatch, tmp_path)
    await driver.start()
    try:
        await driver.set_navigation_policy(policy)
        session = context.session
        session.send_error = Error("Protocol error: Invalid InterceptionId.")
        await session.event("gone", f"https://{host}.example/frame")
        await session.event("next", "https://blocked.example/frame")
        assert session.sent[-1] == (
            "Fetch.failRequest",
            {"requestId": "next", "errorReason": "BlockedByClient"},
        )
        assert (await driver.view()).url == context.pages[0].url
        assert len(context.pages) == 1
    finally:
        await driver.close()


async def test_navigation_timeout_keeps_current_guard_and_does_not_replay(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    driver, context, _ = setup(monkeypatch, tmp_path)
    await driver.start()
    try:
        await driver.set_navigation_policy(policy)
        page = context.pages[0]

        def timed_out() -> None:
            raise async_api.TimeoutError("navigation timed out")

        page.on_goto = timed_out
        with pytest.raises(async_api.TimeoutError, match="navigation timed out"):
            await driver.open("https://allowed.example/slow", timeout_seconds=1)
        assert (await driver.view()).url == "https://allowed.example/start"
        page.on_goto = None
        url = "https://allowed.example/next"
        assert (await driver.open(url, timeout_seconds=1)).url == url
        assert page.visits == ["https://allowed.example/slow", url]
        assert len(context.pages) == 1
    finally:
        await driver.close()


async def test_rejected_main_document_cannot_interrupt_next_open(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    driver, context, _ = setup(monkeypatch, tmp_path)
    await driver.start()
    try:
        await driver.set_navigation_policy(policy)
        old = context.pages[0]
        url = "https://allowed.example/redirect"

        def blocked() -> None:
            raise Error(f"Page.goto: net::ERR_BLOCKED_BY_CLIENT at {url}")

        old.on_goto = blocked
        with pytest.raises(Error, match="ERR_BLOCKED_BY_CLIENT"):
            await driver.open(url, timeout_seconds=1)
        assert (await driver.view()).url == old.url
        next_url = "https://allowed.example/after"
        assert (await driver.open(next_url, timeout_seconds=1)).url == next_url
        assert old.visits == [url] and old.closed
        assert context.pages[-1].visits == [next_url]
    finally:
        await driver.close()


async def test_shutdown_closes_page_with_unconfirmed_document_denial(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    driver, context, _ = setup(monkeypatch, tmp_path)
    await driver.start()
    session = context.session
    try:
        await driver.set_navigation_policy(policy)
        detach = session.detach

        async def detach_after_page_close() -> None:
            assert context.pages[0].closed
            await detach()

        monkeypatch.setattr(session, "detach", detach_after_page_close)
        session.block = True
        assert session.callback is not None
        session.callback({"requestId": "blocked", "request": {"url": "https://blocked.example/"}})
        await asyncio.wait_for(session.sending.wait(), 1)
    finally:
        await driver.close()
    assert session.detached and not session.release.is_set()
    assert len(session.sent) == 2


@pytest.mark.parametrize("first_call", ["open", "status", "search"])
async def test_guard_failure_recovers_in_same_browser_session(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, first_call: str
) -> None:
    driver, context, sdk = setup(monkeypatch, tmp_path)
    settings = driver.settings.model_copy(update={"blocked_hosts": ("blocked.example",)})
    store = await Store.open(tmp_path / "evidence.sqlite3")
    browser = BrowserSession("browser", driver, settings, EvidenceAccess(store.evidence, 8000))
    try:
        await browser.start()
        old = context.pages[0]
        callback = old.session.callback
        assert callback is not None

        def overflow() -> None:
            for offset in range(1024):
                callback({"requestId": str(offset), "request": {"url": "https://blocked.example/"}})

        old.on_goto = overflow
        with pytest.raises(BrowserError, match="待处理文档请求超过"):
            await browser.open("https://allowed.example/burst")
        assert old.visits == ["https://allowed.example/burst"]
        assert len(old.session.sent) == 2
        if first_call == "status":
            assert (await browser.status())["url"] == "about:blank"
        elif first_call == "search":
            assert (await browser.search("next"))["query"] == "next"
        else:
            url = "https://allowed.example/new"
            assert (await browser.open(url))["url"] == url
        assert old.closed and old.session.detached and len(context.pages) == 2
        callback({})  # 已释放页面的迟到事件不能写入新页面。
        await context.session.event("redirect", "https://blocked.example/path")
        assert context.session.sent[-1] == (
            "Fetch.failRequest",
            {"requestId": "redirect", "errorReason": "BlockedByClient"},
        )
        url = "https://allowed.example/after"
        assert (await browser.open(url))["url"] == url
        assert (await browser.status())["url"] == url
        assert sdk.chromium.calls == [driver.settings.cdp_url]
    finally:
        await browser.close()
        await store.close()


@pytest.mark.parametrize("failure", ["cdp_closed", "page_closed", "invalid_event", "ack_failed"])
async def test_broken_guard_requires_successful_reinstall_before_navigation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, failure: str
) -> None:
    driver, context, _ = setup(monkeypatch, tmp_path)
    await driver.start()
    try:
        await driver.set_navigation_policy(policy)
        old = context.pages[0]
        ref = (await driver.snapshot(interactive=True)).refs["e1"]
        if failure == "cdp_closed":
            await old.session.detach()
        elif failure == "page_closed":
            await old.close()
        elif failure == "invalid_event":
            assert old.session.callback is not None
            old.session.callback({"requestId": "missing-url", "request": {}})
        else:
            old.session.send_error = Error("Protocol error: Internal error")
            await old.session.event("blocked", "https://blocked.example/")

        assert context.guard is not None
        route = RouteSpy(old)
        await context.guard(cast(Route, route))
        assert route.calls == ["abort:blockedbyclient"]
        new_page = context.new_page

        async def unprotected_page() -> Page:
            page = await new_page()
            page.session.send_error = Error("offline guard installation failure")
            return page

        url = "https://allowed.example/next"
        with monkeypatch.context() as patch:
            patch.setattr(context, "new_page", unprotected_page)
            with pytest.raises(Error, match="guard installation failure"):
                await driver.open(url, timeout_seconds=1)
            assert not context.pages[-1].visits

        assert (await driver.open(url, timeout_seconds=1)).url == url
        assert old.closed and context.pages[1].closed
        assert context.pages[-1].visits == [url]
        with pytest.raises(BrowserInputError, match="句柄已失效"):
            await driver.click(ref)
        assert context.session.sent[:2] == old.session.sent[:2]
    finally:
        await driver.close()
