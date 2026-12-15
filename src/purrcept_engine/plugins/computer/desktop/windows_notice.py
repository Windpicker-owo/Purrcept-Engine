"""Windows 接管提示的原生边界，只在专属消息线程操作窗口与快捷键。

run 建立无焦点分层窗口，确认截图排除和 Esc 注册后才通知宿主允许输入。
消息线程不调用 SDK，不读用户画面或键盘正文。停止信号由会话线程处理，
退出时在创建线程逆序释放所有 HWND、热键和 GDI 资源。
"""

from __future__ import annotations

import ctypes as c
import struct
import sys
import threading
from collections.abc import Callable
from contextlib import ExitStack
from ctypes import wintypes as w

from PIL import Image

from purrcept_engine.plugins.computer.desktop import notice_art

if sys.platform != "win32":
    raise ImportError("桌面接管提示使用 Windows 窗口 API。")

import winreg

_user = c.WinDLL("user32", use_last_error=True)
_gdi = c.WinDLL("gdi32", use_last_error=True)
_shell = c.WinDLL("shcore", use_last_error=True)
_dwm = c.WinDLL("dwmapi", use_last_error=True)

# HWND、HDC 和 DPI 上下文都是指针宽度，不能沿用 ctypes 默认的 int。
_ptr = c.c_void_p
_user.SetThreadDpiAwarenessContext.argtypes = [_ptr]
_user.SetThreadDpiAwarenessContext.restype = _ptr
_user.MonitorFromWindow.argtypes = [w.HWND, w.DWORD]
_user.MonitorFromWindow.restype = _ptr
_user.MonitorFromPoint.argtypes = [w.POINT, w.DWORD]
_user.MonitorFromPoint.restype = _ptr
_user.GetMonitorInfoW.argtypes = [_ptr, _ptr]
_shell.GetDpiForMonitor.argtypes = [_ptr, c.c_int, _ptr, _ptr]
_user.GetWindowThreadProcessId.argtypes = [w.HWND, _ptr]
_user.CreateWindowExW.argtypes = [
    w.DWORD,
    w.LPCWSTR,
    w.LPCWSTR,
    w.DWORD,
    c.c_int,
    c.c_int,
    c.c_int,
    c.c_int,
    w.HWND,
    w.HMENU,
    w.HINSTANCE,
    _ptr,
]
_user.CreateWindowExW.restype = w.HWND
_user.SetWindowDisplayAffinity.argtypes = [w.HWND, w.DWORD]
_user.UpdateLayeredWindow.argtypes = [
    w.HWND,
    w.HDC,
    _ptr,
    _ptr,
    w.HDC,
    _ptr,
    w.DWORD,
    _ptr,
    w.DWORD,
]
_user.SetWindowPos.argtypes = [
    w.HWND,
    w.HWND,
    c.c_int,
    c.c_int,
    c.c_int,
    c.c_int,
    w.UINT,
]
_user.DestroyWindow.argtypes = [w.HWND]
_user.IsWindowVisible.argtypes = [w.HWND]
_gdi.CreateCompatibleDC.argtypes = [w.HDC]
_gdi.CreateCompatibleDC.restype = w.HDC
_gdi.CreateDIBSection.argtypes = [w.HDC, _ptr, w.UINT, _ptr, _ptr, w.DWORD]
_gdi.CreateDIBSection.restype = _ptr
_gdi.SelectObject.argtypes = [w.HDC, _ptr]
_gdi.SelectObject.restype = _ptr
_gdi.DeleteObject.argtypes = [_ptr]
_gdi.DeleteDC.argtypes = [w.HDC]

_HOTKEY = 0x5055
_WM_HOTKEY = 0x0312
_WM_LBUTTONDOWN = 0x0201
_WDA_EXCLUDEFROMCAPTURE = 0x11
_WS_EX_TRANSPARENT = 0x20
_WS_EX_LAYERED = 0x80000
_WS_EX_NOACTIVATE = 0x08000000
_WS_EX_TOOLWINDOW = 0x80


class _Monitor(c.Structure):
    _fields_ = [("size", w.DWORD), ("bounds", w.RECT), ("work", w.RECT), ("flags", w.DWORD)]
    bounds: w.RECT
    work: w.RECT


def _check(value: int | None) -> int:
    if not value:
        raise c.WinError(c.get_last_error())
    return value


def _paint(hwnd: int, image: Image.Image, left: int, top: int) -> None:
    """一次性上传预乘透明度的 BGRA 位图。窗口持有合成副本，立即归还绘图对象。"""
    width, height = image.size
    header = struct.pack("<IiiHHIIiiII", 40, width, -height, 1, 32, 0, 0, 0, 0, 0, 0)
    pixels = _ptr()
    with ExitStack() as owned:
        dc = _check(_gdi.CreateCompatibleDC(None))
        owned.callback(_gdi.DeleteDC, dc)
        bitmap = _check(_gdi.CreateDIBSection(dc, header, 0, c.byref(pixels), None, 0))
        owned.callback(_gdi.DeleteObject, bitmap)
        previous = _check(_gdi.SelectObject(dc, bitmap))
        owned.callback(_gdi.SelectObject, dc, previous)
        data = image.convert("RGBa").tobytes("raw", "BGRa")
        c.memmove(pixels, data, len(data))
        blend = (c.c_ubyte * 4)(0, 0, 255, 1)
        _check(
            _user.UpdateLayeredWindow(
                hwnd,
                None,
                c.byref(w.POINT(left, top)),
                c.byref(w.SIZE(width, height)),
                dc,
                c.byref(w.POINT(0, 0)),
                0,
                c.byref(blend),
                2,
            )
        )


def _layer(stack: ExitStack, image: Image.Image, x: int, y: int, *, button: bool = False) -> int:
    """除停止按钮外全部鼠标穿透。窗口先排除采集再置顶，始终不激活。"""
    style = _WS_EX_NOACTIVATE | _WS_EX_TOOLWINDOW | _WS_EX_LAYERED
    if not button:
        style |= _WS_EX_TRANSPARENT
    # SS_NOTIFY 使独立的停止按钮接收点击。用系统类避免注册 Python 窗口过程。
    hwnd = _check(
        _user.CreateWindowExW(
            style,
            "STATIC",
            "Purrcept CUA",
            0x80000000 | (0x100 if button else 0),
            x,
            y,
            image.width,
            image.height,
            None,
            None,
            None,
            None,
        )
    )
    stack.callback(_user.DestroyWindow, hwnd)
    _check(_user.SetWindowDisplayAffinity(hwnd, _WDA_EXCLUDEFROMCAPTURE))
    _paint(hwnd, image, x, y)
    # HWND_TOPMOST, SWP_SHOWWINDOW | SWP_NOACTIVATE | SWP_NOMOVE | SWP_NOSIZE
    _check(_user.SetWindowPos(hwnd, -1, 0, 0, 0, 0, 0x53))
    _check(_user.IsWindowVisible(hwnd))
    return hwnd


def _palette() -> notice_art.Palette:
    """浏览器的主题是各自的本地偏好，原生提示在创建时读取当前 Windows 应用主题。"""
    path = r"SOFTWARE\Microsoft\Windows\CurrentVersion\Themes\Personalize"
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, path) as key:
            light, _ = winreg.QueryValueEx(key, "AppsUseLightTheme")
    except OSError:
        # 精简系统或组策略限制读取时沿用 WebUI 的默认浅色，不影响停止入口。
        return notice_art.DAY
    return notice_art.NIGHT if light == 0 else notice_art.DAY


def run(
    window: int,
    pid: int,
    name: str,
    app: str,
    point: tuple[int, int] | None,
    done: threading.Event,
    ready: Callable[[], None],
    pause: Callable[[], None],
) -> None:
    """point 指定后台标记的物理坐标，省略时在目标所在显示器绘制接管条及四边。"""
    if sys.getwindowsversion().build < 19041:
        raise OSError("排除接管提示需要 Windows 10 2004 或更高版本。")
    _check(_user.SetThreadDpiAwarenessContext(-4))
    owner = w.DWORD()
    _check(_user.GetWindowThreadProcessId(window, c.byref(owner)))
    if owner.value != pid:
        raise OSError("桌面目标窗口已改变。")
    # 跨屏窗口的后台标记跟随操作点，前台控制条跟随窗口占据面积最大的屏幕。
    monitor = _check(
        _user.MonitorFromWindow(window, 2)
        if point is None
        else _user.MonitorFromPoint(w.POINT(*point), 2)
    )
    info = _Monitor(c.sizeof(_Monitor))
    _check(_user.GetMonitorInfoW(monitor, c.byref(info)))
    area = info.bounds
    dpi, vertical = w.UINT(), w.UINT()
    if _shell.GetDpiForMonitor(monitor, 0, c.byref(dpi), c.byref(vertical)) != 0:
        raise OSError("无法读取目标显示器的缩放比例。")
    scale = dpi.value / 96
    width, height = area.right - area.left, area.bottom - area.top
    palette = _palette()
    button = None
    with ExitStack() as stack:
        if point is None:
            # 仅在前台接管期间占用 Esc，其他时间不安装全局监听。
            if not _user.RegisterHotKey(None, _HOTKEY, 0x4000, 0x1B):
                raise OSError("无法注册 Esc 停止键，请检查快捷键冲突。")
            stack.callback(_user.UnregisterHotKey, None, _HOTKEY)
            card, stop = notice_art.banner(name, app, scale, width, palette)
            horizontal = notice_art.border(width, scale, palette)
            side = notice_art.border(height, scale, palette).transpose(Image.Transpose.TRANSPOSE)
            _layer(stack, horizontal, area.left, area.top)
            _layer(
                stack,
                horizontal.transpose(Image.Transpose.FLIP_TOP_BOTTOM),
                area.left,
                area.bottom - horizontal.height,
            )
            _layer(stack, side, area.left, area.top)
            _layer(
                stack,
                side.transpose(Image.Transpose.FLIP_LEFT_RIGHT),
                area.right - side.width,
                area.top,
            )
            left = area.left + (width - card.width) // 2
            top = info.work.top + round(6 * scale)
            _layer(stack, card, left, top)
            button = _layer(
                stack,
                stop,
                left + card.width - round(89 * scale),
                top + round(18 * scale),
                button=True,
            )
        else:
            cursor = notice_art.pointer(name, scale, palette)
            x, y = point
            _layer(
                stack,
                cursor,
                max(area.left, min(x, area.right - cursor.width)),
                max(area.top, min(y, area.bottom - cursor.height)),
            )

        if _dwm.DwmFlush() != 0:
            raise OSError("无法确认桌面提示已合成。")
        ready()
        msg = w.MSG()
        while not done.wait(0.016):
            while _user.PeekMessageW(c.byref(msg), None, 0, 0, 1):
                if button and (
                    (msg.message == _WM_HOTKEY and msg.wParam == _HOTKEY)
                    or (msg.message == _WM_LBUTTONDOWN and msg.hWnd == button)
                ):
                    pause()
                    return
                _user.TranslateMessage(c.byref(msg))
                _user.DispatchMessageW(c.byref(msg))
