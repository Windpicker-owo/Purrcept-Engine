"""真实Patchright单页资源、逐跳文档导航保护与最近快照句柄。

SDK只在start加载，所有取得的资源立即保存；close逆序收回监听、上下文和
SDK。目标程序解析见locate，不安装软件。普通_blank链接仍保留click handler
并改成当前页；脚本popup被阻止。内部错误不伪造空树、旧标题或成功请求。
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from typing import TYPE_CHECKING, Protocol, cast

from purrcept_engine.plugins.browser.driver import (
    BrowserActionError,
    BrowserError,
    BrowserInputError,
    ImageCapture,
    PageView,
    SnapshotResult,
)
from purrcept_engine.plugins.browser.navigation import NavigationPolicy
from purrcept_engine.plugins.browser.settings import BrowserSettings
from purrcept_engine.values import JsonObject

if TYPE_CHECKING:
    from patchright.async_api import Browser, BrowserContext, Locator, Page, Playwright, Route


class _DocumentSession(Protocol):
    """SDK的CDP标注不完整，只声明实际使用的JSON/ACK接缝，不另造传输层。"""

    def on(self, event: str, callback: Callable[[dict[str, object]], None]) -> None:
        """登记当前文档会话的原生事件回调。

        Args:
            event: 当前协议实际交付的事件，不从状态猜测事件发生。
            callback: 底层库调用的同步回调，跨线程状态交回所属事件循环。
        """
        ...

    async def send(self, method: str, params: JsonObject | None = None) -> object:
        """向当前文档会话发送一次明确协议方法。

        Args:
            method: 底层文档协议的方法名。
            params: 当前原生协议方法使用的显式参数。
        """
        ...

    async def detach(self) -> None:
        """释放当前文档协议会话与页面的借用关系。"""
        ...


_LOG = logging.getLogger(__name__)
_DOCUMENT_BACKLOG = 256
_ROLES = (
    "button",
    "link",
    "textbox",
    "searchbox",
    "checkbox",
    "radio",
    "combobox",
    "tab",
    "menuitem",
    "slider",
    "switch",
)


class _DocumentGuard:
    """在一个页面的 CDP 会话内校验文档，把判定结果按到达顺序交还浏览器。"""

    def __init__(
        self, session: _DocumentSession, policy: NavigationPolicy, timeout_seconds: float
    ) -> None:
        self.session = session
        self.policy = policy
        self.timeout_seconds = timeout_seconds
        self.pending = asyncio.Queue[tuple[str, bool]](_DOCUMENT_BACKLOG)
        self.error: BaseException | None = None
        self.worker: asyncio.Task[None] | None = None
        self.stopped = False
        self.ready = False
        self.sending = False

    async def start(self) -> None:
        self.session.on("Fetch.requestPaused", self._paused)
        self.session.on("close", lambda _: self.fail(BrowserError("文档保护 CDP 会话已断开。")))
        self.worker = asyncio.create_task(self._send_decisions(), name="browser-document-guard")
        await self.session.send("Network.setBypassServiceWorker", {"bypass": True})
        await self.session.send(
            "Fetch.enable", {"patterns": [{"resourceType": "Document", "requestStage": "Request"}]}
        )
        self.ready = self.error is None

    def fail(self, error: BaseException) -> None:
        if not self.stopped and self.error is None:
            self.error = error
            self.ready = False
            _LOG.error(
                "浏览器文档请求保护失败。", exc_info=(type(error), error, error.__traceback__)
            )

    def _paused(self, event: dict[str, object]) -> None:
        if self.stopped or self.error is not None:
            return
        request_id, request = event.get("requestId"), event.get("request")
        if not isinstance(request_id, str) or not isinstance(request, dict):
            self.fail(BrowserError("CDP文档请求事件形状无效。"))
            return
        url = cast(dict[str, object], request).get("url")
        if not isinstance(url, str):
            self.fail(BrowserError("CDP文档请求缺少URL。"))
            return
        try:
            self.policy(url)
            allowed = True
        except ValueError:
            allowed = False
        except Exception as error:
            self.fail(error)
            return
        try:
            self.pending.put_nowait((request_id, allowed))
        except asyncio.QueueFull:
            self.fail(BrowserError(f"待处理文档请求超过 {_DOCUMENT_BACKLOG} 项。"))

    async def _send_decisions(self) -> None:
        from patchright.async_api import Error

        while self.error is None:
            request_id, allowed = await self.pending.get()
            try:
                if self.error is not None:
                    return
                self.sending = True
                async with asyncio.timeout(self.timeout_seconds):
                    if allowed:
                        await self.session.send("Fetch.continueRequest", {"requestId": request_id})
                    else:
                        await self.session.send(
                            "Fetch.failRequest",
                            {"requestId": request_id, "errorReason": "BlockedByClient"},
                        )
            except Error as error:
                # 导航被取代或 iframe 已移除时，Chromium 可能已撤销这个暂停编号。
                if str(error).rsplit(": ", 1)[-1].rstrip(".") == "Invalid InterceptionId":
                    _LOG.debug("文档请求在保护应答前已撤销。", exc_info=True)
                else:
                    self.fail(error)
            except Exception as error:
                self.fail(error)
            finally:
                self.sending = False
                self.pending.task_done()

    async def stop(self) -> None:
        self.stopped = True
        self.ready = False
        if self.worker is not None:
            self.worker.cancel()
            await asyncio.gather(self.worker, return_exceptions=True)


class PatchrightDriver:
    """由BrowserSession创建的单页驱动，配置/句柄都不进入行动Worker。"""

    def __init__(self, settings: BrowserSettings) -> None:
        """构造不加载SDK、不找程序或建立网络连接。

        Args:
            settings: 当前组件已校验的配置或纯声明。
        """
        self.settings = settings
        self._playwright: Playwright | None = None
        self._browser: Browser | None = None
        self._context: BrowserContext | None = None
        self._page: Page | None = None
        self._guard: _DocumentGuard | None = None
        self._policy: NavigationPolicy | None = None
        self._handles: dict[str, Locator] = {}
        self._popup_blocked = False
        self._error_page_pending = False
        self._close_task: asyncio.Task[None] | None = None

    @property
    def alive(self) -> bool:
        """只查实际页面资源状态，不重新读取页面。"""
        return self._page is not None and not self._page.is_closed()

    async def start(self) -> None:
        """原有CDP或持久上下文选择，失败不自动重发另一会话。

        Raises:
            BrowserError: 浏览器资源已开始关闭；CDP浏览器没有可借用的上下文。
        """
        from patchright.async_api import async_playwright

        from purrcept_engine.plugins.browser.locate import resolve_launch

        if self._close_task is not None:
            raise BrowserError("浏览器资源已开始关闭。")
        if self._playwright is not None:
            return
        self._playwright = await async_playwright().start()
        settings = self.settings
        if settings.cdp_url:
            self._browser = await self._playwright.chromium.connect_over_cdp(settings.cdp_url)
            if not self._browser.contexts:
                raise BrowserError("CDP浏览器没有可借用的上下文。")
            self._context = self._browser.contexts[0]
        else:
            launch = await asyncio.to_thread(resolve_launch, settings)
            # Lifecycle: Windows 会把控制台 Ctrl+C 同时交给 SDK 驱动进程。
            # 退出只由宿主发起；否则 SDK 会抢先关闭浏览器，破坏后续 CDP/上下文收尾。
            self._context = await self._playwright.chromium.launch_persistent_context(
                str(settings.user_data_dir),
                executable_path=launch.executable_path,
                channel=launch.channel,
                headless=settings.headless,
                no_viewport=not settings.headless,
                handle_sigint=False,
                handle_sigterm=False,
                handle_sighup=False,
            )
        pages = self._context.pages
        self._page = pages[0] if pages else await self._context.new_page()

    def _invalidate_handles(self, _frame: object) -> None:
        """实际文档跳转也失效快照，不仅依赖模型调用open。"""
        self._handles.clear()

    async def set_navigation_policy(self, policy: NavigationPolicy) -> None:
        """CDP Fetch逐跳暂停Document。

        Args:
            policy: 覆盖文档请求、逐跳重定向及弹窗的站点访问规则。

        Raises:
            BrowserError: 浏览器尚未取得上下文。

        Note:
            上下文路由拒绝衍生或归属未知的新页面。
        """
        context = self._context
        if context is None or self._page is None:
            raise BrowserError("浏览器尚未取得上下文。")
        self._policy = policy
        await context.route("**/*", self._guard_other_pages)
        await self._protect_page(context, self._page, policy)

    async def _protect_page(
        self, context: BrowserContext, page: Page, policy: NavigationPolicy
    ) -> None:
        guard = _DocumentGuard(
            cast(_DocumentSession, await context.new_cdp_session(page)),
            policy,
            self.settings.navigation_timeout_seconds,
        )
        self._guard = guard
        page.on("framenavigated", self._invalidate_handles)
        page.on("crash", lambda _: guard.fail(BrowserError("浏览器页面已崩溃。")))
        try:
            await guard.start()
        except BaseException as error:
            guard.fail(error)
            raise

    async def _restore_page(self, *, replace: bool = False) -> None:
        """在下一次导航或状态查询前替换故障页，保留原上下文和站点策略。"""
        context, page, guard = self._context, self._page, self._guard
        if context is None or page is None or self._policy is None or self._close_task is not None:
            raise BrowserError("浏览器页面尚未就绪或已关闭。")
        if guard is not None and guard.ready and not page.is_closed() and not replace:
            return
        # 先创建空页保留上下文。旧页关闭前保留其 Fetch 拦截，暂停的文档随旧页丢弃。
        replacement = await context.new_page()
        try:
            if guard is not None:
                await guard.stop()
            if not page.is_closed():
                await page.close()
        except BaseException:
            await replacement.close()
            raise
        self._page, self._guard = replacement, None
        self._handles.clear()
        self._popup_blocked = False
        self._error_page_pending = False
        await self._protect_page(context, replacement, self._policy)

    async def _guard_other_pages(self, route: Route) -> None:
        """SDK拥有的路由对象，popup不能绕过当前页的CDP保护。"""
        from patchright.async_api import Error

        request = route.request
        if request.is_navigation_request():
            try:
                page = request.frame.page
            except Error as error:
                if "Frame for this navigation request is not available" not in str(error):
                    raise
                self._popup_blocked = True
                await route.abort("blockedbyclient")
                return
            if page is self._page:
                if self._guard is None or not self._guard.ready:
                    await route.abort("blockedbyclient")
                    return
            else:
                opener = await page.opener()
                while opener is not None:
                    if opener is self._page:
                        self._popup_blocked = True
                        await route.abort("blockedbyclient")
                        return
                    opener = await opener.opener()
        await route.continue_()

    def _require_page(self) -> Page:
        if self._guard is not None and (error := self._guard.error) is not None:
            reason = str(error) or type(error).__name__
            raise BrowserError(f"实际文档导航保护已失败：{reason}") from error
        if (
            self._page is None
            or self._guard is None
            or not self._guard.ready
            or self._close_task is not None
        ):
            raise BrowserError("浏览器页面尚未就绪或已关闭。")
        return self._page

    def _handle(self, handle: str) -> Locator:
        self._require_page()
        result = self._handles.get(handle)
        if result is None:
            raise BrowserInputError("snapshot句柄已失效，请重新取得snapshot。")
        return result

    async def open(self, url: str, *, timeout_seconds: float) -> PageView:
        """导航前的session预检之外，每一次请求仍由已安装策略核验。

        Args:
            url: 本次明确访问的资源 URL，实际请求仍须通过对应策略。
            timeout_seconds: 本次操作的等待上限（秒），不得扩大所属行动或活动期限。

        Returns:
            此次操作实际取得的页面 URL、标题与可用的状态信息。

        Raises:
            BrowserActionError: 导航已完成，但页面状态取得失败。
        """
        from patchright.async_api import Error

        await self._restore_page(replace=self._error_page_pending)
        self._handles.clear()
        self._popup_blocked = False
        try:
            response = await self._require_page().goto(
                url, wait_until="domcontentloaded", timeout=timeout_seconds * 1000
            )
        except Error as error:
            # 主文档被拦后 goto 先报错，Chromium 随后提交错误页，可能打断下一次 goto。
            if error.message.partition(" at ")[0].endswith("net::ERR_BLOCKED_BY_CLIENT"):
                self._error_page_pending = True
            self._require_page()
            raise
        try:
            return await self._view(None if response is None else response.status)
        except Error as error:
            raise BrowserActionError(
                "导航已完成，但页面状态取得失败。",
                {"operation": "open", "navigation": "confirmed", "url": self._require_page().url},
            ) from error

    async def _view(self, status: int | None = None) -> PageView:
        page = self._require_page()
        title = await page.title()
        return PageView(page.url, title, status, "popup" if self._popup_blocked else None)

    async def view(self) -> PageView:
        """当前身份，不把上次HTTP状态猜成此次读取的状态。

        Returns:
            此次操作实际取得的页面 URL、标题与可用的状态信息。
        """
        await self._restore_page()
        return await self._view()

    async def html(self) -> str:
        """完整渲染HTML。

        Raises:
            BrowserError: 实际页面HTML读取失败。

        Note:
            明确SDK读取故障供Session保留已完成交互。
        """
        from patchright.async_api import Error

        try:
            return await self._require_page().content()
        except Error as error:
            raise BrowserError("实际页面HTML读取失败。") from error

    async def inner_text(self) -> str:
        """HTML没有可抽取正文时取得实际body文本。"""
        return await self._require_page().inner_text("body")

    async def snapshot(self, *, interactive: bool) -> SnapshotResult:
        """保留原角色/每种最多40个节点，不吞掉实际SDK读取失败。

        Args:
            interactive: 是否仅投影可交互节点。

        Returns:
            当次节点树及有效 ref 映射，页面变化后旧 ref 不能继续使用。
        """
        page = self._require_page()
        self._handles.clear()
        lines = [f'- document "{await page.title()}"']
        refs: dict[str, str] = {}
        roles = _ROLES if interactive else (*_ROLES, "heading")
        for role in roles:
            locator = page.get_by_role(role)
            for offset in range(min(await locator.count(), 40)):
                target = locator.nth(offset)
                if not await target.is_visible():
                    continue
                name = await _accessible_name(target)
                index = len(refs) + 1
                ref, handle = f"e{index}", f"pr:{index}"
                lines.append(f'- {role} "{name.replace(chr(34), chr(39))[:80]}" [ref={ref}]')
                refs[ref], self._handles[handle] = handle, target
        return SnapshotResult("\n".join(lines), refs)

    async def _after_action(self, operation: str) -> PageView:
        """SDK已完成交互后的读取失败必须保留前一阶段真实完成事实。"""
        from patchright.async_api import Error

        try:
            return await self._view()
        except Error as error:
            facts: JsonObject = {
                "operation": operation,
                "interaction": "confirmed",
                "page_state": "failed",
                "error_type": type(error).__name__,
            }
            raise BrowserActionError("实际交互已完成，但后续页面状态取得失败。", facts) from error

    async def click(self, handle: str) -> PageView:
        """只修改_blank目标，不用goto代替真实click handler。

        Args:
            handle: 当前所有者持有的原生句柄。

        Returns:
            此次操作实际取得的页面 URL、标题与可用的状态信息。
        """
        locator = self._handle(handle)
        self._handles.clear()
        self._popup_blocked = False
        await locator.evaluate("""el => {
            const link = el.closest('a[href], area[href]');
            if (!link) return;
            const target = link.getAttribute('target')
                ?? document.querySelector('base[target]')?.getAttribute('target');
            if (target?.toLowerCase() === '_blank') link.setAttribute('target', '_self');
        }""")
        await locator.click(timeout=self.settings.action_timeout_seconds * 1000)
        return await self._after_action("click")

    async def type_text(self, handle: str, text: str, *, delay_ms: float, submit: bool) -> PageView:
        """实际清空/输入/Enter分阶段。

        Args:
            handle: 当前所有者持有的原生句柄。
            text: 本次明确传输、输入或呈现的完整文本。
            delay_ms: 逐字输入的延迟毫秒数。
            submit: 是否在完成文字输入后明确发送 Enter。

        Returns:
            此次操作实际取得的页面 URL、标题与可用的状态信息。

        Raises:
            BrowserActionError: 浏览器输入部分步骤失败，实际效果见回执。

        Note:
            不因后续状态失败重做输入。
        """
        from patchright.async_api import Error

        locator = self._handle(handle)
        self._handles.clear()
        self._popup_blocked = False
        timeout = self.settings.action_timeout_seconds * 1000
        facts: JsonObject = {
            "operation": "type",
            "focus": "unknown",
            "cleared": "not_started",
            "input": "not_started",
            "submission": "not_started",
        }
        try:
            await locator.click(timeout=timeout)
            facts["focus"], facts["cleared"] = "confirmed", "unknown"
            await locator.fill("", timeout=timeout)
            facts["cleared"], facts["input"] = "confirmed", "unknown"
            if delay_ms > 0:
                await locator.press_sequentially(text, delay=delay_ms, timeout=timeout)
            else:
                await locator.fill(text, timeout=timeout)
            facts["input"] = "confirmed"
            if submit:
                facts["submission"] = "unknown"
                await locator.press("Enter", timeout=timeout)
                facts["submission"] = "confirmed"
        except Error as error:
            # SDK未确认的那一步仍可能已产生效果；前一步确认不能被后来异常抹掉。
            raise BrowserActionError("浏览器输入部分步骤失败，实际效果见回执。", facts) from error
        return await self._after_action("type")

    async def scroll(self, *, direction: str, handle: str | None, amount: int) -> PageView:
        """保留元素滚入/视口滚动，不做未知方向回退。

        Args:
            direction: 明确的滚动方向，由浏览器边界校验。
            handle: 当前所有者持有的原生句柄。
            amount: 本次滚动的像素数量。

        Returns:
            此次操作实际取得的页面 URL、标题与可用的状态信息。

        Raises:
            BrowserInputError: 未知滚动方向。
        """
        page = self._require_page()
        if handle is not None:
            await self._handle(handle).scroll_into_view_if_needed(
                timeout=self.settings.action_timeout_seconds * 1000
            )
        elif direction == "top":
            await page.evaluate("window.scrollTo(0,0)")
        elif direction == "bottom":
            await page.evaluate("window.scrollTo(0,document.body.scrollHeight)")
        elif direction in ("up", "down"):
            await page.mouse.wheel(0, -amount if direction == "up" else amount)
        else:
            raise BrowserInputError("未知滚动方向。")
        return await self._after_action("scroll")

    async def screenshot(self, *, full_page: bool) -> ImageCapture:
        """完整JPEG，不先按缓存图片边长裁剪。

        Args:
            full_page: 是否截取完整页面，而非仅当前视口。

        Returns:
            实际取得的完整图像、编码与获取方式。
        """
        data = await self._require_page().screenshot(
            type="jpeg", quality=self.settings.screenshot_quality, full_page=full_page
        )
        return ImageCapture(data, "image/jpeg", "page-screenshot")

    async def save(self, handle: str) -> ImageCapture:
        """原图不可取得时沿用元素截图，但明确保留原图失败原因。

        Args:
            handle: 当前所有者持有的原生句柄。

        Returns:
            实际取得的完整图像、编码与获取方式。
        """
        from patchright.async_api import Error

        locator, page = self._handle(handle), self._require_page()
        tag: object = await locator.evaluate("el => el.tagName.toLowerCase()")
        original_error: str | None = None
        if tag == "img":
            src = await locator.get_attribute("src")
            if src:
                try:
                    response = await page.request.get(src)
                    body = await response.body()
                    media_type = response.headers.get("content-type", "").split(";", 1)[0].strip()
                    if response.ok and body and media_type.startswith("image/"):
                        return ImageCapture(body, media_type, "original-image")
                    original_error = (
                        f"原图响应不可用：status={response.status}，type={media_type}。"
                    )
                except Error as error:
                    original_error = f"原图取得失败：{type(error).__name__}。"
            else:
                original_error = "img没有可取得的src。"
        data = await locator.screenshot(type="jpeg", quality=self.settings.screenshot_quality)
        return ImageCapture(data, "image/jpeg", "element-screenshot", original_error)

    async def close(self) -> None:
        """重复加入同一关闭任务，取消观察不撤销实际资源回收。"""
        if self._close_task is None:
            self._close_task = asyncio.create_task(self._close(), name="browser-driver-close")
        await asyncio.shield(self._close_task)

    async def _close(self) -> None:
        """失败保留对应引用，仍继续后续清理，避免半关闭被当作可重建资源。"""
        failures: list[BaseException] = []
        context, guard, page = self._context, self._guard, self._page
        if guard is not None:
            # 尚有暂停请求时，先关闭目标页；直接 detach 会解除 Chromium 的暂停。
            discard_page = not guard.ready or guard.sending or not guard.pending.empty()
            await guard.stop()
            try:
                if page is not None and not page.is_closed():
                    if discard_page:
                        await page.close()
                    else:
                        await guard.session.detach()
                self._guard = None
            except BaseException as error:
                failures.append(error)
        if context is not None and self._policy is not None:
            try:
                await context.unroute("**/*", self._guard_other_pages)
            except BaseException as error:
                failures.append(error)
        if self._browser is not None:
            try:
                await self._browser.close()
                self._browser, self._context, self._page = None, None, None
            except BaseException as error:
                failures.append(error)
        elif self._context is not None:
            try:
                await self._context.close()
                self._context, self._page = None, None
            except BaseException as error:
                failures.append(error)
        if self._playwright is not None:
            try:
                await self._playwright.stop()
                self._playwright = None
            except BaseException as error:
                failures.append(error)
        self._handles.clear()
        if failures:
            raise BaseExceptionGroup("浏览器资源收尾失败。", failures)


async def _accessible_name(locator: Locator) -> str:
    """沿用aria-label、可见文本、placeholder次序，不吞掉真实读取异常。"""
    label = await locator.get_attribute("aria-label")
    if label and label.strip():
        return label.strip()
    text = await locator.inner_text()
    if text.strip():
        return " ".join(text.split())
    placeholder = await locator.get_attribute("placeholder")
    return "" if placeholder is None else placeholder.strip()
