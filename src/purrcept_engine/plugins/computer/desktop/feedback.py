"""把一次桌面操作的目标映射为 Windows 提示，管理显示和停止的异步边界。

DesktopSession 在输入前等待 show，最后用 linger 延长可见时间。权限变化
只发出关闭信号，不等待消息泵；断开或更换窗口时须用 close 等待热键释放。
窗口线程从不直接修改会话，停止按钮和 Esc 通过事件循环归还控制权。
"""

from __future__ import annotations

import asyncio
import logging
import sys
import threading
from collections.abc import Callable

from purrcept_engine.plugin_system import CapabilityInputError
from purrcept_engine.plugins.computer.desktop import parameters as p
from purrcept_engine.plugins.computer.desktop.state import Element, View

_LOG = logging.getLogger(__name__)


def pointer_position(
    view: View, params: p.Parameters, item: Element | None
) -> tuple[int, int] | None:
    """控件矩形已是物理坐标；像素输入先按本次截图比例映射。无精确位置时标记窗口。"""
    if item and item.frame:
        frame = item.frame
        if all(k in frame for k in ("x", "y", "w", "h")) and frame["w"] > 0 and frame["h"] > 0:
            return round(frame["x"] + frame["w"] / 2), round(frame["y"] + frame["h"] / 2)
    state = view.state
    box = state.window_bounds or view.window.bounds
    if not box or box.width <= 0 or box.height <= 0 or view.window.minimized:
        return None
    if (
        isinstance(params, (p.Click, p.Move))
        and params.x is not None
        and params.y is not None
        and state.screenshot_width
        and state.screenshot_height
    ):
        return (
            round(box.x + params.x * box.width / state.screenshot_width),
            round(box.y + params.y * box.height / state.screenshot_height),
        )
    return round(box.x + box.width / 2), round(box.y + min(24, box.height / 2))


class InputNotice:
    """一个提示独占一条短命消息线程和一组 HWND，关闭后不复用。"""

    def __init__(
        self, view: View, actor: str, point: tuple[int, int] | None, pause: Callable[[], None]
    ) -> None:
        self.window = view.window
        self.actor = actor
        self.point = point
        self._pause = pause
        self._done = threading.Event()
        self._ready = asyncio.Event()
        self._ended = asyncio.Event()
        self._error: Exception | None = None
        self._timer: asyncio.TimerHandle | None = None
        self._loop = asyncio.get_running_loop()

    @property
    def visible(self) -> bool:
        """只有就绪且尚未撤销的提示可用于输入。"""
        return self._ready.is_set() and not self._done.is_set()

    def _run(self) -> None:
        """专属线程只传递信号。先关闭本地投递资格，再通知宿主切换模式。"""

        def ready() -> None:
            self._loop.call_soon_threadsafe(self._ready.set)

        def stop() -> None:
            self._done.set()
            self._loop.call_soon_threadsafe(self._pause)

        try:
            if sys.platform != "win32":
                raise OSError("桌面提示需要 Windows。")
            from purrcept_engine.plugins.computer.desktop import windows_notice

            assert self.window.pid is not None
            windows_notice.run(
                self.window.window_id,
                self.window.pid,
                self.actor,
                self.window.app_name,
                self.point,
                self._done,
                ready,
                stop,
            )
        except Exception as error:
            self._error = error
            _LOG.warning("桌面提示未能保持显示。", exc_info=True)
            if self.point is None and not self._done.is_set():
                stop()
        finally:
            self._done.set()
            self._loop.call_soon_threadsafe(self._ready.set)
            self._loop.call_soon_threadsafe(self._ended.set)

    async def show(self) -> None:
        """先等待原生窗口完成合成，首次前台操作再留出明确的人工暂停时间。"""
        thread = threading.Thread(target=self._run, name="purrcept-cua-notice", daemon=True)
        try:
            thread.start()
        except RuntimeError:
            # 未启动的线程不会走 finally，不能让断开永久等待。
            self._ended.set()
            raise
        try:
            await asyncio.wait_for(self._ready.wait(), 3)
            if self.point is None:
                if self._error:
                    raise CapabilityInputError(f"无法显示接管提示，已拒绝前台操作：{self._error}")
                if self.visible:
                    # 预告期间即可停止，无需等到 650ms 到期才能释放桌面串行锁。
                    try:
                        await asyncio.wait_for(self._ended.wait(), 0.65)
                    except TimeoutError:
                        return
        except BaseException:
            self.hide()
            raise

    def linger(self) -> None:
        """短暂保留提示与停止入口，避免快速操作一闪而过。"""
        if self.visible:
            self._timer = self._loop.call_later(2.0 if self.point is None else 0.9, self.hide)

    def resume(self) -> None:
        """同一前台窗口连续操作时沿用已显示的提示和热键。"""
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None

    def hide(self) -> None:
        """同步撤销显示资格，原生线程自行销毁窗口和热键。"""
        self.resume()
        self._done.set()

    async def close(self) -> None:
        """等待窗口线程已释放全部资源，避免下一次注册热键发生竞争。"""
        self.hide()
        await self._ended.wait()
