"""在独立临时 Win32 窗口验证 Engine 的后台 CUA 链路。

只枚举当前脚本进程，控件树、图像和回执留在临时数据目录。使用不激活的
窗口测试中文赋值、复选框和状态回读，不加载个人配置或请求模型。
"""

import argparse
import asyncio
import ctypes
import os
import sys
import tempfile
import threading
from ctypes import wintypes
from pathlib import Path
from queue import Queue

if sys.platform != "win32":
    raise SystemExit("此验证脚本需要 Windows 交互式桌面。")

os.environ.setdefault("LITELLM_LOCAL_MODEL_COST_MAP", "True")

from purrcept_engine import EngineConfig, EngineHost
from purrcept_engine.values import decode_object

_TITLE = "Purrcept CUA verification"


def _window(ready: Queue[int], finish: threading.Event) -> None:
    """独立线程运行窗口消息泵，避免同步 UIA 查询与应用共用事件循环。"""
    api = ctypes.WinDLL("user32", use_last_error=True)
    api.CreateWindowExW.argtypes = (
        wintypes.DWORD,
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        wintypes.DWORD,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.HWND,
        wintypes.HMENU,
        wintypes.HINSTANCE,
        ctypes.c_void_p,
    )
    api.CreateWindowExW.restype = wintypes.HWND
    api.SetWindowPos.argtypes = (
        wintypes.HWND,
        wintypes.HWND,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.UINT,
    )
    api.DestroyWindow.argtypes = (wintypes.HWND,)
    window = api.CreateWindowExW(
        0x80, "Static", _TITLE, 0x00CF0000, 50, 40, 410, 240, None, None, None, None
    )
    if not window:
        raise ctypes.WinError()
    try:
        edit = api.CreateWindowExW(
            0x200, "Edit", "Initial", 0x50800000, 20, 42, 280, 32, window, None, None, None
        )
        check = api.CreateWindowExW(
            0, "Button", "Check", 0x50000003, 30, 90, 140, 34, window, None, None, None
        )
        # HWND_BOTTOM 和 SWP_NOACTIVATE 让用户保留当前前台窗口。
        if not edit or not check or not api.SetWindowPos(window, 1, 0, 0, 0, 0, 0x53):
            raise ctypes.WinError()
        ready.put(window)
        msg = wintypes.MSG()
        while not finish.wait(0.005):
            while api.PeekMessageW(ctypes.byref(msg), None, 0, 0, 1):
                api.TranslateMessage(ctypes.byref(msg))
                api.DispatchMessageW(ctypes.byref(msg))
    finally:
        api.DestroyWindow(window)


async def verify(directory: Path) -> None:
    """用真实行动 Worker 在自己进程的测试窗口完成两次可回读的后台输入。"""
    config = EngineConfig.validate(
        {
            "host": {"data_dir": directory},
            "console": False,
            "models": {
                "main": {
                    "kind": "generation",
                    "model": "openai/offline",
                    "api_base": "http://127.0.0.1:9999/v1",
                    "api_key": "unused",
                    "context_window": 100000,
                    "max_output_tokens": 1000,
                }
            },
            "subject": {"foreground": "main"},
            "plugins": [
                {
                    "instance_id": "computer",
                    "entry": "computer",
                    "config": {"desktop": False, "cua_mode": "background"},
                }
            ],
        },
        base_dir=directory,
    )
    host = EngineHost(config)
    await host.start()
    try:
        result = await host.execute(
            f"""
from world import me
await me.computer.connect()
ws = await me.computer.desktop.windows(pid={os.getpid()})
targets = [w for w in ws.windows if w.title == "{_TITLE}"]
if len(targets) != 1:
    return "没有找到唯一测试窗口"
window = targets[0].window_id
view = await me.computer.desktop.snapshot(window_id=window, screenshot=True)
edits = [e for e in view.elements if e.role == "Edit"]
if len(edits) != 1:
    return "没有找到唯一编辑框"
await me.computer.desktop.type(ref=edits[0].ref, text="中文测试", replace=True)
view = await me.computer.desktop.snapshot(window_id=window)
checks = [e for e in view.elements if e.role == "CheckBox"]
if len(checks) != 1:
    return "没有找到唯一复选框"
await me.computer.desktop.click(ref=checks[0].ref)
return await me.computer.desktop.wait(window_id=window, label="Check")
"""
        )
        for call in result.calls:
            print(call.path, call.state, call.error or "")
        if result.state != "completed" or not result.result_json:
            raise RuntimeError(result.error or "测试行动失败。")
        if not any(call.media for call in result.calls):
            raise RuntimeError("没有收到截图。")
        view = decode_object(result.result_json.encode())
        elements = view["elements"]
        assert isinstance(elements, list)
        rows = [e for e in elements if isinstance(e, dict)]
        if not any(
            e.get("role") == "Edit" and "中文测试" in (e.get("value"), e.get("label")) for e in rows
        ):
            raise RuntimeError("未回读到中文输入。")
        if not any(e.get("role") == "CheckBox" and e.get("selected") for e in rows):
            raise RuntimeError("复选框状态未改变。")
        disconnected = await host.invoke("me.computer.disconnect", {})
        if disconnected.state != "completed":
            raise RuntimeError(disconnected.error)
        print("已验证窗口快照、截图、中文输入、后台点击、状态回读和断开。")
    finally:
        await host.close()


def preview_overlay(window: int) -> None:
    """只显示真实提示与停止入口，不向任何应用发送输入。"""
    from purrcept_engine.plugins.computer.desktop.windows_notice import run

    done = threading.Event()
    timer = threading.Timer(8.0, done.set)
    timer.start()
    try:
        run(
            window,
            os.getpid(),
            "Purrcept",
            "接管提示预览",
            None,
            done,
            lambda: print("按 Esc 或点击停止，预览会在 8 秒后自动关闭。", flush=True),
            lambda: print("已收到停止请求。", flush=True),
        )
    finally:
        timer.cancel()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--preview-overlay", action="store_true", help="仅预览前台接管提示")
    options = parser.parse_args()
    ready, finish = Queue[int](), threading.Event()
    thread = threading.Thread(target=_window, args=(ready, finish), daemon=True)
    thread.start()
    try:
        handle = ready.get(timeout=5)
        if options.preview_overlay:
            preview_overlay(handle)
        else:
            with tempfile.TemporaryDirectory(prefix="engine-cua-") as folder:
                asyncio.run(verify(Path(folder)))
    finally:
        finish.set()
        thread.join(2)
