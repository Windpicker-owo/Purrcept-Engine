"""管理一台已连接电脑的窗口引用、权限和桌面回执。

ComputerRuntime 持有会话，调用 execute 前检查连接，断开先 revoke 再 close。
普通桌面调用串行进入，面板可同步降权，任何等待后的旧代次都不能继续输入。
Cua 私有进程只负责原生交互，截图证据和输入效果确认在此交回 Engine。
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import os
import threading
import time
from collections.abc import Callable
from uuid import uuid4

from PIL import Image
from pydantic import ValidationError

from purrcept_engine.plugin_system import (
    CallContext,
    CallOutcome,
    CapabilityInputError,
    EvidencePort,
    EvidenceSnapshot,
    MediaAsset,
    MediaReference,
)
from purrcept_engine.plugins.computer.desktop import parameters as p
from purrcept_engine.plugins.computer.desktop import readback
from purrcept_engine.plugins.computer.desktop.driver import DesktopDriver, Reply
from purrcept_engine.plugins.computer.desktop.feedback import InputNotice, pointer_position
from purrcept_engine.plugins.computer.desktop.state import (
    Element,
    NativeWindow,
    View,
    WindowList,
    WindowState,
    last_input,
    user_intervened,
)
from purrcept_engine.values import JsonObject, JsonValue, encode_json

# 多主体可以分别观察，但同一宿主一次只接纳一个输入。跨事件循环不等待线程锁。
_input_lock = threading.Lock()
# Windows 的连续调用可能位于同一时钟刻度。显式代次区分先后，时钟只用于过期。
_input_generation = 0


class DesktopSession:
    """同一电脑实例的桌面权限上限由配置确定，当前状态仅可经面板调整。"""

    def __init__(
        self,
        instance: str,
        mode: p.Mode,
        factory: Callable[[], DesktopDriver],
        evidence: EvidencePort,
        *,
        actor: str | None = None,
    ) -> None:
        self.instance = instance
        self.ceiling = mode
        self.mode = mode
        self._factory = factory
        self._evidence = evidence
        self._actor = actor
        self._notice: InputNotice | None = None
        self._driver: DesktopDriver | None = None
        self._lock = asyncio.Lock()
        self._windows: dict[str, NativeWindow] = {}
        self._view: View | None = None
        self.revision = 0
        self._active: str | None = None
        self._recent: tuple[int, int, float, str, str, int | None] | None = None

    def status(self) -> JsonObject:
        """不访问桌面，面板和请求尾部仅显示授权状态与正在操作的应用。"""
        return {
            "cua_mode": self.mode,
            "cua_max_mode": self.ceiling,
            "cua_active": self._active,
        }

    def revoke(self) -> None:
        """同步撤销尚未投递的操作和全部引用，保持用户选择的权限跨重连有效。"""
        if self._notice:
            self._notice.hide()
        self.revision += 1
        self._windows.clear()
        self._view = None
        self._recent = None

    def set_mode(self, mode: p.Mode) -> None:
        """面板只能在配置上限内切换，已进入系统的输入不能撤回。"""
        if (
            mode == "off"
            or self.ceiling == "observe"
            or (mode == "foreground" and self.ceiling != "foreground")
        ):
            raise CapabilityInputError("桌面控制超过配置权限。")
        self.revoke()
        self.mode = mode

    def observation_origin(self, pid: int, window_id: str, captured_at: float) -> JsonObject:
        """只为同一窗口短时间内的变化提供关联线索，不把窗口内容视作授权。"""
        recent = self._recent
        if recent is None:
            return {}
        owner, handle, at, action_id, call_id, tick = recent
        if (pid, window_id) != (owner, str(handle)) or not 0 <= captured_at - at <= 1.5:
            return {}
        if tick is None or tick != last_input():
            return {}
        return {"recent_desktop_action": action_id, "recent_desktop_call": call_id}

    async def close(self) -> None:
        """断开先使排队调用过期，随后等待已接管的原生调用并释放私有进程。"""
        self.revoke()
        async with self._lock:
            if self._notice:
                await self._notice.close()
                self._notice = None
            if self._driver is not None:
                await self._driver.close()
                self._driver = None

    def _check(self, revision: int) -> None:
        if self.revision != revision:
            raise CapabilityInputError("连接或桌面权限已变化，请重新获取窗口。")

    async def execute(self, params: p.Parameters, context: CallContext) -> CallOutcome:
        """只读失败可重新观察，可能已送达的输入失败由 _act 保留 unknown。"""
        if type(params) is p.Parameters:
            return CallOutcome("confirmed", self.status())
        revision = self.revision
        async with self._lock:
            self._check(revision)
            if self._driver is None:
                self._driver = self._factory()
            try:
                async with asyncio.timeout_at(context.deadline):
                    if isinstance(params, p.Windows):
                        return await self._list(params, revision)
                    if isinstance(params, p.Screenshot):
                        return await self._observe(params, revision)
                    return await self._act(params, revision, context)
            except CapabilityInputError:
                raise
            except (ValidationError, ValueError) as error:
                return CallOutcome("failed", None, "DesktopDataError", type(error).__name__)
            except Exception as error:
                return CallOutcome(
                    "failed", None, "DesktopDriverError", str(error)[:400] or type(error).__name__
                )

    async def _read(self, tool: str, args: JsonObject, revision: int) -> Reply:
        """原生调用前后检查同一代次，防止断开后迟到的引用重新进入映射。"""
        self._check(revision)
        assert self._driver is not None
        reply = await self._driver.call(tool, args)
        self._check(revision)
        if reply.error:
            raise CapabilityInputError(f"{reply.error}: {reply.message}")
        return reply

    async def _list(self, params: p.Windows, revision: int) -> CallOutcome:
        """枚举一次刷新本地窗口映射，只返回能精确寻址的窗口。"""
        self._view = None
        self._windows.clear()
        args: JsonObject = {"on_screen_only": False}
        if params.pid:
            args["pid"] = params.pid
        reply = await self._read("list_windows", args, revision)
        items: list[JsonValue] = []
        for window in WindowList.model_validate(reply.data).windows:
            # 系统排除截图不影响窗口枚举，助手不能取得自己停止按钮的操作引用。
            if window.pid == os.getpid() and window.title == "Purrcept CUA":
                continue
            if not window.pid or window.window_id <= 0 or (params.pid and window.pid != params.pid):
                continue
            if len(items) == 128:
                return CallOutcome("confirmed", {"windows": items, "truncated": True})
            handle = "w" + uuid4().hex[:12]
            self._windows[handle] = window
            items.append(
                {
                    "window_id": handle,
                    "pid": window.pid,
                    "app": window.app_name[:100],
                    "title": window.title[:256],
                    "minimized": window.minimized,
                }
            )
        return CallOutcome("confirmed", {"windows": items, "truncated": False})

    async def _snapshot(
        self,
        window: NativeWindow,
        revision: int,
        *,
        image: bool = False,
        limit: int = 100,
        query: str | None = None,
    ) -> tuple[WindowState, Reply]:
        """要求 SDK 返回结构化节点，禁止退回当前活动窗口或推断元素 token。"""
        args: JsonObject = {
            **window.target,
            "include_accessibility_tree": True,
            "include_screenshot": image,
            # 小 limit 在复杂网页上可能只够遍历根节点。驱动先遍历常规深度，再按调用方预算投影。
            "max_elements": max(limit, 100),
            "tree_format": "elements",
            "timeout_ms": 3000,
        }
        if query:
            args["query"] = query
        reply = await self._read("get_window_state", args, revision)
        state = WindowState.model_validate(reply.data)
        if state.pid != window.pid or state.window_id != window.window_id:
            raise CapabilityInputError("窗口身份已改变，请重新 windows。")
        if len(state.elements) > limit:
            state.elements = state.elements[:limit]
            state.truncated = True
        if reply.degraded:
            state.degraded = True
        return state, reply

    async def _observe(self, params: p.Screenshot, revision: int) -> CallOutcome:
        """观察、等待与截图共享最新快照，媒体保存成功后才发布可操作引用。"""
        self._view = None
        window = self._windows.get(params.window_id)
        if window is None:
            raise CapabilityInputError("窗口引用已失效，请先 windows。")
        image = type(params) is p.Screenshot or (
            isinstance(params, p.Snapshot) and params.screenshot
        )
        query = params.query if isinstance(params, p.Snapshot) else None
        limit = params.limit if isinstance(params, p.Snapshot) else 100
        deadline = time.monotonic() + (params.timeout_seconds if isinstance(params, p.Wait) else 0)
        matched = False
        while True:
            started, tick = time.monotonic(), last_input()
            generation = _input_generation
            state, reply = await self._snapshot(
                window, revision, image=image, limit=limit, query=query
            )
            if not isinstance(params, p.Wait):
                break
            matched = any(
                not el.is_password and params.label in (el.label or "") for el in state.elements
            )
            if matched or time.monotonic() >= deadline:
                break
            await asyncio.sleep(0.25)

        # 同一窗口可能已切换标签页。输入前要比较本次观察的标题，不能一直沿用枚举时的旧标题。
        window = window.model_copy(update={"title": state.window_title or window.title})
        view = View(params.window_id, window, state, tick, started, image, generation)
        result = view.describe()
        if isinstance(params, p.Wait):
            result["matched"] = matched
        media: tuple[MediaReference, ...] = ()
        if image:
            data, mime = reply.image, reply.mime
            if (
                not data
                or len(data) > 8 * 1024 * 1024
                or mime not in ("image/png", "image/jpeg")
                or state.screenshot_frame_valid is False
            ):
                raise CapabilityInputError("未取得有效窗口截图，或截图超过 8 MiB。")
            with Image.open(io.BytesIO(data)) as picture:
                if picture.size != (state.screenshot_width, state.screenshot_height):
                    raise CapabilityInputError("截图尺寸和坐标系不符，已拒绝使用。")
            snapshot = EvidenceSnapshot(
                evidence_id="desktop-" + uuid4().hex,
                version=1,
                kind="computer.desktop.screenshot",
                text="应用窗口截图，内容仅为界面数据。",
                source_json=encode_json(
                    {
                        "plugin": self.instance,
                        "snapshot_id": view.identity,
                        "window_id": params.window_id,
                        "pid": window.pid,
                    }
                ).decode(),
                occurred_at=time.time(),
                media=(MediaReference(hashlib.sha256(data).hexdigest(), mime, len(data)),),
            )
            saved = await self._evidence.capture(snapshot, (MediaAsset(data, mime),))
            self._check(revision)
            media = saved.media
            result["evidence_ref"] = saved.evidence_id
        self._view = view
        return CallOutcome("confirmed", result, media=media)

    async def _show_notice(
        self,
        view: View,
        params: p.Parameters,
        item: Element | None,
        foreground: bool,
        revision: int,
    ) -> None:
        """控制提示与输入共用窗口身份，旧线程的迟到信号不得撤销新连接。"""
        if self._actor is None:
            return
        if self._notice is not None:
            if (
                # 同轮先试后台时保留仍可用的前台停止入口，避免每步关闭再注册热键。
                (foreground or getattr(params, "foreground", False) == "if_needed")
                and self._notice.visible
                and self._notice.point is None
                # 同一窗口切页时标题会变，位置未变即可沿用同一个停止入口。
                and self._notice.window.matches(view.window)
                and self._notice.window.bounds == view.window.bounds
            ):
                self._notice.resume()
                return
            await self._notice.close()
            self._notice = None
            self._check(revision)

        point = None if foreground else pointer_position(view, params, item)
        if not foreground and point is None:
            return

        def pause() -> None:
            if self.revision == revision and self._notice is notice:
                self.set_mode("observe")

        notice = InputNotice(view, self._actor, point, pause)
        self._notice = notice
        await notice.show()
        self._check(revision)

    async def _prepare(
        self,
        view: View,
        params: p.Parameters,
        item: Element | None,
        foreground: bool,
        revision: int,
        context: CallContext,
    ) -> None:
        """每种投递方式都独立复核目标、提示与用户输入，切换方式时不能沿用上次检查。"""
        self._check(revision)
        view.check_age()
        # 预告期间用户可能切换应用、按下 Esc 或移动窗口，全部实际资格均在显示后复核。
        await self._show_notice(view, params, item, foreground, revision)
        fresh = await self._read(
            "list_windows", {"pid": view.window.pid, "on_screen_only": False}, revision
        )
        current = next(
            (w for w in WindowList.model_validate(fresh.data).windows if w.matches(view.window)),
            None,
        )
        if (
            current is None
            or current.bounds != view.window.bounds
            or current.title != view.window.title
        ):
            self._view = None
            raise CapabilityInputError(
                "窗口已消失、移动或标题已变化，请重新观察，移动或消失时重新 windows。"
            )
        view.check_age()
        if user_intervened(view.state.window_id, view.input_tick, foreground):
            self.set_mode("observe")
            raise CapabilityInputError("检测到用户输入，桌面控制已暂停。")
        if (
            foreground
            and self._actor is not None
            and (self._notice is None or not self._notice.visible)
        ):
            raise CapabilityInputError("接管提示已关闭，取消前台输入。")
        if asyncio.get_running_loop().time() >= context.deadline:
            raise CapabilityInputError("桌面操作已超时，未投递。")

    async def _act(self, params: p.Parameters, revision: int, context: CallContext) -> CallOutcome:
        """输入前重新校验目标和用户控制权。投递后无论结果如何，旧快照全部失效。"""
        global _input_generation
        if self.mode == "observe":
            raise CapabilityInputError("当前仅允许观察，不能操作桌面。")
        view = self._view
        if view is None:
            raise CapabilityInputError("没有可用快照，请重新 snapshot。")
        # 无障碍树退化时仍可在驱动明确验证过的截图上操作，拒绝未知焦点或旧控件。
        if view.state.degraded and not (
            view.has_image
            and view.state.screenshot_frame_valid is True
            and (
                isinstance(params, p.Move) or (isinstance(params, p.Click) and params.x is not None)
            )
        ):
            raise CapabilityInputError("控件树不可用，请重新获取有效窗口截图。")
        item = None
        if isinstance(params, p.Target) and params.ref:
            item = view.refs.get(params.ref)
            if item is None:
                raise CapabilityInputError("控件引用已失效或不可用。")
        elif getattr(params, "snapshot_id", None) != view.identity:
            raise CapabilityInputError("快照身份不符。")
        requested = getattr(params, "foreground", False)
        foreground = isinstance(params, p.Window) or requested is True
        if foreground and self.mode != "foreground":
            raise CapabilityInputError("未授权前台输入，不会自动抢占用户焦点。")
        tool, args = _operation(view, params, item, foreground)
        if not _input_lock.acquire(blocking=False):
            raise CapabilityInputError("另一主体正在操作桌面，请稍后重新观察。")
        dispatched = False
        following: View | None = None
        try:
            if view.input_generation != _input_generation:
                raise CapabilityInputError("其他桌面输入已使快照失效，请重新 snapshot。")
            self._active = view.window.app_name[:100]
            await self._prepare(view, params, item, foreground, revision, context)

            self._view = None
            dispatched = True
            _input_generation += 1
            self._recent = None
            assert self._driver is not None
            try:
                reply = await self._driver.call(tool, args)
                self._check(revision)
                # 只有调用方显式允许且驱动明确拒绝后台投递时，才可借用一次前台。
                # unproven、超时和普通 unknown 都可能已生效，绝不重试。
                fallback = (
                    requested == "if_needed"
                    and self.mode == "foreground"
                    and reply.error == "background_unavailable"
                    and reply.effect in (None, "refused")
                    and reply.committed in (None, "not_committed")
                )
                if fallback:
                    args = {**args, "delivery_mode": "foreground"}
                    try:
                        await self._prepare(view, params, item, True, revision, context)
                    except CapabilityInputError as error:
                        return CallOutcome("failed", None, "CapabilityInputError", str(error))
                    reply = await self._driver.call(tool, args)
                    self._check(revision)
                facts: JsonObject = {
                    "operation": tool,
                    "window_id": view.window_id,
                    "snapshot_id": view.identity,
                    "effect": reply.effect,
                    "delivery": args.get("delivery_mode"),
                }
                if fallback:
                    facts["background_refused"] = True
                if reply.committed not in ("committed", "unproven") and (
                    reply.effect == "refused" or (reply.error and not reply.effect)
                ):
                    return CallOutcome(
                        "failed",
                        facts,
                        reply.error or "DesktopRefused",
                        reply.message or "驱动拒绝了本次输入。",
                    )
                # 一次输入最多投递一次。读回既验证效果，也把同一份快照交给下一步。
                verified = reply.effect == "confirmed" and not reply.error
                expects_title = isinstance(params, (p.Click, p.Press)) and params.expect_title
                direction = readback.scroll_direction(params)
                if not reply.error and (
                    not verified or expects_title or direction or isinstance(params, p.TypeText)
                ):
                    # 慢窗口不能把一次操作拖成多次 3 秒的驱动超时。附加读取失败
                    # 不推翻驱动已确认的事实，也不能生成后续引用。
                    try:
                        async with asyncio.timeout(2.8 if expects_title else 1.2):
                            following = await self._readback(params, view, item, revision)
                    except (TimeoutError, CapabilityInputError, ValidationError, OSError):
                        self._check(revision)
                if following is not None:
                    if not verified:
                        facts["effect"] = "verified_by_readback"
                    facts["next_snapshot_id"] = following.identity
                    # 文本回执只给后续按键所需的身份，不附带编辑器全文。
                    if expects_title or direction:
                        facts["after"] = following.describe()
                    verified = True
                if verified:
                    self._recent = (
                        view.state.pid,
                        view.state.window_id,
                        time.time(),
                        context.action_id,
                        context.call_id,
                        view.input_tick,
                    )
                    return CallOutcome("confirmed", facts)
                return CallOutcome(
                    "unknown",
                    facts,
                    "DesktopUnverified",
                    reply.message or "操作可能已经生效，请重新观察，不要直接重复输入。",
                )
            except (Exception, asyncio.CancelledError) as error:
                return CallOutcome(
                    "unknown",
                    {"operation": tool, "window_id": view.window_id},
                    "DesktopInterrupted",
                    f"{type(error).__name__}，输入可能已送达，请重新观察。",
                )
        finally:
            # 另一个主体可能在本次调用期间生成快照，不能沿用早于输入完成的画面。
            if dispatched:
                _input_generation += 1
                # 只有持锁完成且未被撤销的读回可跨过这次代次变化。原快照永久失效。
                if following is not None and self.revision == revision:
                    following.input_generation = _input_generation
                    self._view = following
            if self._notice is not None:
                if dispatched and self.revision == revision:
                    self._notice.linger()
                else:
                    self._notice.hide()
            self._active = None
            _input_lock.release()

    async def _readback(
        self, params: p.Parameters, view: View, item: Element | None, revision: int
    ) -> View | None:
        """在短时间内只读目标窗口，满足具体条件就结束，不重放输入或沿用旧控件。"""
        title = params.expect_title if isinstance(params, (p.Click, p.Press)) else None
        direction = readback.scroll_direction(params)
        if title:
            if title in view.window.title:
                return None
            delays = (0.08, 0.16, 0.3, 0.5, 0.8)
        elif direction:
            delays = (0.18, 0.2)
        elif isinstance(params, p.TypeText) and item:
            delays = (0, 0.12)
        elif isinstance(params, p.Click) and item and item.selected is not None:
            delays = (0,)
        else:
            return None

        # 轮询中不重置用户活动基线，避免把用户的操作当作下一次输入的授权。
        tick = last_input()
        for delay in delays:
            if delay:
                await asyncio.sleep(delay)
            started = time.monotonic()
            state, _ = await self._snapshot(view.window, revision, limit=250)
            if last_input() != tick:
                return None
            if state.degraded:
                continue
            if title:
                if not state.window_title or title not in state.window_title:
                    continue
            elif direction:
                if not readback.scrolled(direction, view.state, state):
                    continue
            elif isinstance(params, (p.Click, p.TypeText)) and item:
                if not readback.control_changed(params, item, view.state, state):
                    continue
            else:
                return None
            window = view.window.model_copy(
                update={"title": state.window_title or view.window.title}
            )
            return View(view.window_id, window, state, tick, started, False, _input_generation)
        return None


def _operation(
    view: View, params: p.Parameters, item: Element | None, foreground: bool
) -> tuple[str, JsonObject]:
    """将受限参数映射到单个窗口工具，禁止模型指定原生句柄、全桌面 scope 或任意工具名。"""
    args: JsonObject = {"delivery_mode": "foreground" if foreground else "background"}
    if item is not None:
        args["element_token"] = item.element_token
    else:
        args.update(view.window.target)
    if view.state.ui_tree_revision is not None:
        args["ui_tree_revision"] = view.state.ui_tree_revision
    if isinstance(params, p.Click):
        if params.x is not None and params.y is not None:
            view.validate_point(params.x, params.y)
            args.update(x=params.x, y=params.y)
            if view.state.capture_id:
                args["capture_id"] = view.state.capture_id
        return "click", {**args, "button": params.button, "count": params.count}
    if isinstance(params, p.TypeText):
        if params.replace:
            return "set_value", {**args, "value": params.text}
        return "type_text", {**args, "text": params.text, "literal": True}
    if isinstance(params, p.Press):
        if params.modifiers:
            return "hotkey", {**args, "keys": [*params.modifiers, params.key]}
        return "press_key", {**args, "key": params.key}
    if isinstance(params, p.Scroll):
        return "scroll", {
            **args,
            "direction": params.direction,
            "amount": params.amount,
            "by": params.by,
        }
    if isinstance(params, p.Move):
        view.validate_point(params.x, params.y)
        if isinstance(params, p.Drag):
            view.validate_point(params.to_x, params.to_y)
            return "drag", {
                **args,
                "from_x": params.x,
                "from_y": params.y,
                "to_x": params.to_x,
                "to_y": params.to_y,
                "duration_ms": params.duration_ms,
            }
        bounds = view.state.window_bounds
        if bounds is None:
            raise CapabilityInputError("窗口未提供坐标变换信息。")
        return "move_cursor", {
            "target": {"kind": "window", **view.window.target},
            "x": bounds.x + params.x * bounds.width / (view.state.screenshot_width or 1),
            "y": bounds.y + params.y * bounds.height / (view.state.screenshot_height or 1),
        }
    if isinstance(params, p.Window):
        if params.operation == "activate":
            return "bring_to_front", view.window.target
        return "set_window_frame", {
            **view.window.target,
            "x": params.x,
            "y": params.y,
            "width": params.width,
            "height": params.height,
        }
    raise CapabilityInputError("不支持的桌面操作。")
