"""离线验证 CUA 的目录、窗口引用、面板降权与回执，真实 Worker 不接触用户桌面。"""

import asyncio
import io
import sys
import threading
from collections.abc import Callable
from pathlib import Path
from typing import cast

import pytest
from PIL import Image
from test_host_subject import config

from purrcept_engine import EngineConfig, EngineHost
from purrcept_engine.app.panel import ControlRequest
from purrcept_engine.plugins.computer.desktop import session, state
from purrcept_engine.plugins.computer.desktop.driver import Reply
from purrcept_engine.plugins.computer.plugin import make_factory
from purrcept_engine.plugins.subagent.policy import Profile, Settings, select_tools
from purrcept_engine.values import JsonObject, decode_object


class Driver:
    """只按显式命令模拟一个窗口，可以在投递前后分别阻塞。"""

    def __init__(self) -> None:
        self.calls: list[tuple[str, JsonObject]] = []
        self.window: JsonObject = {"pid": 42, "window_id": 7, "title": "测试", "app_name": "app"}
        self.result = Reply(effect="confirmed")
        self.closed = 0
        self.toggle = False
        self.selected = False
        self.block = ""
        self.entered, self.release = asyncio.Event(), asyncio.Event()

    async def call(self, tool: str, arguments: JsonObject) -> Reply:
        self.calls.append((tool, arguments))
        if self.block == tool:
            self.entered.set()
            await self.release.wait()
        if tool == "list_windows":
            return Reply({"windows": [self.window]})
        if tool == "get_window_state":
            data: JsonObject = {
                **self.window,
                "ui_tree_revision": 5,
                "elements": [
                    {
                        "role": "CheckBox",
                        "label": "检查",
                        "element_token": "s00000001:0",
                        "selected": self.selected,
                    },
                    {
                        "role": "Edit",
                        "label": "秘密",
                        "value": "秘密",
                        "element_token": "s00000001:1",
                        "is_password": True,
                    },
                ],
            }
            if arguments.get("include_screenshot"):
                out = io.BytesIO()
                Image.new("RGB", (40, 30)).save(out, format="PNG")
                data.update(screenshot_width=40, screenshot_height=30, capture_id="local-image")
                return Reply(data, image=out.getvalue(), mime="image/png")
            return Reply(data)
        if self.toggle:
            self.selected = not self.selected
        return self.result

    async def close(self) -> None:
        self.closed += 1


def _host(tmp_path: Path, driver: Driver, mode: str = "background") -> EngineHost:
    raw = config(tmp_path / "data").model_dump()
    raw["plugins"] = [
        {
            "instance_id": "pc",
            "entry": "fixture",
            "config": {
                "computer_id": "pc",
                "desktop": False,
                "cua_mode": mode,
            },
        }
    ]
    return EngineHost(
        EngineConfig.validate(raw, base_dir=tmp_path),
        plugin_factories={"fixture": make_factory(None, cua_factory=lambda: driver)},
    )


async def _view(host: EngineHost) -> JsonObject:
    result = await host.execute(
        "from world import me\nawait me.pc.connect()\n"
        "ws = await me.pc.desktop.windows()\n"
        "return await me.pc.desktop.snapshot(window_id=ws.windows[0].window_id, screenshot=True)"
    )
    assert result.state == "completed" and result.result_json, result.error
    assert len(result.calls[-1].media) == 1
    assert "秘密" not in result.result_json and "s00000001" not in result.result_json
    return decode_object(result.result_json.encode())


def _ref(view: JsonObject) -> str:
    return str(cast(list[JsonObject], view["elements"])[0]["ref"])


async def test_disabled_readonly_and_subagent_boundaries(tmp_path: Path) -> None:
    driver = Driver()
    for mode in ("off", "observe", "background"):
        host = _host(tmp_path / mode, driver, mode)
        await host.start()
        try:
            names = host.catalog.bindings
            assert ("me.pc.desktop.windows" in names) == (mode != "off")
            assert ("me.pc.desktop.click" in names) == (mode == "background")
            assert "me.pc.desktop.window" not in names
            assert not select_tools(
                host.catalog, Settings(), "custom", Profile(), ["me.pc.desktop.click"]
            )
            if mode != "off":
                rejected = await host.invoke("me.pc.desktop.windows", {})
                assert rejected.calls[0].state == "failed"
            assert not driver.calls
        finally:
            await host.close()


async def test_native_refs_are_single_use_and_bound_to_screenshot(tmp_path: Path) -> None:
    driver = Driver()
    host = _host(tmp_path, driver)
    await host.start()
    try:
        first = await _view(host)
        latest = await _view(host)
        path = "me.pc.desktop.click"
        for payload in (
            {"ref": _ref(first)},
            {"ref": _ref(latest), "foreground": True},
            {"snapshot_id": latest["snapshot_id"], "x": 40, "y": 0},
        ):
            assert (await host.invoke(path, cast(JsonObject, payload))).calls[0].state == "failed"
        assert not any(tool == "click" for tool, _ in driver.calls)
        args: JsonObject = {"snapshot_id": latest["snapshot_id"], "x": 39, "y": 0}
        assert (await host.invoke(path, args)).calls[0].state == "confirmed"
        assert driver.calls[-1] == (
            "click",
            {
                "window_id": 7,
                "pid": 42,
                "ui_tree_revision": 5,
                "capture_id": "local-image",
                "x": 39,
                "y": 0,
                "delivery_mode": "background",
                "count": 1,
                "button": "left",
            },
        )
        assert (await host.invoke(path, args)).calls[0].state == "failed"
        await host.invoke("me.pc.disconnect", {})
        assert driver.closed == 1
        await host.invoke("me.pc.connect", {})
        assert (
            await host.invoke("me.pc.desktop.snapshot", {"window_id": latest["window_id"]})
        ).calls[0].state == "failed"
    finally:
        await host.close()


@pytest.mark.parametrize(
    ("reply", "toggle", "expected"),
    [
        (Reply(effect="unverifiable"), False, "unknown"),
        (Reply(effect="unverifiable"), True, "confirmed"),
        (Reply(effect="refused", error="background_unavailable"), False, "failed"),
    ],
)
async def test_verify_without_replaying(
    tmp_path: Path, reply: Reply, toggle: bool, expected: str
) -> None:
    driver = Driver()
    driver.result, driver.toggle = reply, toggle
    host = _host(tmp_path, driver)
    await host.start()
    try:
        ref = _ref(await _view(host))
        result = await host.invoke("me.pc.desktop.click", {"ref": ref})
        assert result.calls[0].state == expected
        assert [a for name, a in driver.calls if name == "click"] == [
            {
                "element_token": "s00000001:0",
                "ui_tree_revision": 5,
                "delivery_mode": "background",
                "button": "left",
                "count": 1,
            }
        ]
    finally:
        await host.close()


@pytest.mark.parametrize("in_flight", [False, True])
async def test_panel_revocation_during_input(tmp_path: Path, in_flight: bool) -> None:
    """权限撤销不能排在被阻塞的输入之后，已投递的请求不得伪报未执行。"""
    driver = Driver()
    host = _host(tmp_path, driver)
    await host.start()
    try:
        ref = _ref(await _view(host))
        devices = cast(list[JsonObject], (await host.query_panel())["devices"])
        device = next(d for d in devices if d["instance_id"] == "pc")
        assert "cua_foreground" not in str(device["controls"])
        request = ControlRequest(
            request_id="user-pause",
            instance_id=host.query().instance_id,
            target="pc",
            operation="cua_pause",
            expected_revision=str(device["revision"]),
        )
        driver.block = "click" if in_flight else "list_windows"
        action = asyncio.create_task(host.invoke("me.pc.desktop.click", {"ref": ref}))
        await asyncio.wait_for(driver.entered.wait(), 3)
        saved = await asyncio.wait_for(host.submit_control(request), 3)
        assert saved.state == "finished" and saved.action_id is None
        driver.release.set()
        assert (await action).calls[0].state == ("unknown" if in_flight else "failed")
        assert sum(name == "click" for name, _ in driver.calls) == int(in_flight)
        await host.invoke("me.pc.disconnect", {})
        ref = _ref(await _view(host))
        denied = await host.invoke("me.pc.desktop.click", {"ref": ref})
        assert denied.calls[0].state == "failed"
    finally:
        driver.release.set()
        await host.close()


async def test_window_changed_and_human_input_revoke_focus(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tick = 1
    monkeypatch.setattr(session, "last_input", lambda: tick)
    monkeypatch.setattr(state, "last_input", lambda: tick)
    driver = Driver()
    host = _host(tmp_path, driver, "foreground")
    await host.start()
    try:
        ref = _ref(await _view(host))
        driver.window["pid"] = 8
        assert (await host.invoke("me.pc.desktop.click", {"ref": ref})).calls[0].state == "failed"
        ref = _ref(await _view(host))
        tick = 2
        result = await host.invoke("me.pc.desktop.click", {"ref": ref, "foreground": True})
        if state.sys.platform == "win32":
            assert result.calls[0].state == "failed"
            assert not any(tool == "click" for tool, _ in driver.calls)
        else:
            assert result.calls[0].state == "confirmed"
            assert driver.calls[-1][1]["delivery_mode"] == "foreground"
    finally:
        await host.close()


@pytest.mark.skipif(sys.platform != "win32", reason="仅 Windows 使用原生接管提示")
@pytest.mark.parametrize("phase", ["before", "after", "failed", "background"])
async def test_notice_owns_input_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, phase: str
) -> None:
    """替换原生消息泵，验证显示失败、投递前停止与投递后停止的不同回执。"""
    from purrcept_engine.plugins.computer.desktop import windows_notice
    from purrcept_engine.plugins.computer.desktop.driver import CuaWorker

    driver = Driver()
    driver.window["bounds"] = {"x": -400, "y": 0, "width": 200, "height": 90}
    shown: list[tuple[int, int] | None] = []
    stopped = threading.Event()
    request_stop = threading.Event()

    async def send(worker: CuaWorker, tool: str, arguments: JsonObject) -> Reply:
        del worker
        return await driver.call(tool, arguments)

    def run(
        window: int,
        pid: int,
        actor: str,
        app: str,
        point: tuple[int, int] | None,
        done: threading.Event,
        ready: Callable[[], None],
        pause: Callable[[], None],
    ) -> None:
        assert (window, pid, actor, app) == (7, 42, "小白", "app")
        shown.append(point)
        try:
            if phase == "failed":
                raise OSError("热键已被其他程序占用")
            ready()
            if phase == "background":
                assert done.wait(4)
                return
            if phase == "after":
                assert request_stop.wait(4)
            pause()
        finally:
            stopped.set()

    monkeypatch.setattr(CuaWorker, "call", send)
    monkeypatch.setattr(windows_notice, "run", run)

    def uninterrupted(*args: object) -> bool:
        return False

    monkeypatch.setattr(session, "user_intervened", uninterrupted)
    raw = config(tmp_path / "data").model_dump()
    raw["subject"]["character"] = {"name": "小白"}
    raw["plugins"] = [
        {
            "instance_id": "pc",
            "entry": "computer",
            "config": {"computer_id": "pc", "desktop": False, "cua_mode": "foreground"},
        }
    ]
    host = EngineHost(EngineConfig.validate(raw, base_dir=tmp_path))
    await host.start()
    try:
        view = await _view(host)
        assert not shown
        if phase == "background":
            result = await host.invoke(
                "me.pc.desktop.click", {"snapshot_id": view["snapshot_id"], "x": 20, "y": 10}
            )
            assert result.calls[0].state == "confirmed"
            assert shown == [(-300, 30)]
            await host.invoke("me.pc.disconnect", {})
            assert stopped.is_set()
            return

        if phase == "after":
            driver.block = "click"
        action = asyncio.create_task(
            host.invoke("me.pc.desktop.click", {"ref": _ref(view), "foreground": True})
        )
        if phase == "after":
            await asyncio.wait_for(driver.entered.wait(), 3)
            request_stop.set()
            assert await asyncio.to_thread(stopped.wait, 2)
            driver.release.set()
        record = (await asyncio.wait_for(action, 5)).calls[0]
        assert shown == [None] and stopped.is_set()
        assert record.state == ("unknown" if phase == "after" else "failed")
        assert sum(tool == "click" for tool, _ in driver.calls) == int(phase == "after")
        status = await host.invoke("me.pc.desktop.status", {})
        assert decode_object(str(status.calls[0].result_json).encode())["cua_mode"] == "observe"
    finally:
        request_stop.set()
        driver.release.set()
        await host.close()


async def test_fresh_snapshot_in_same_clock_tick(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """同一时钟刻度内的新快照仍然有效，另一个主体的旧引用必须失效。"""
    from types import SimpleNamespace

    tick = session.time.monotonic()
    monkeypatch.setattr(
        session, "time", SimpleNamespace(monotonic=lambda: tick, time=session.time.time)
    )
    left = _host(tmp_path / "one", Driver())
    right = _host(tmp_path / "two", Driver())
    await left.start()
    await right.start()
    try:
        path = "me.pc.desktop.click"
        first = _ref(await _view(left))
        other = _ref(await _view(right))
        assert (await left.invoke(path, {"ref": first})).calls[0].state == "confirmed"
        assert (await right.invoke(path, {"ref": other})).calls[0].state == "failed"
        latest = _ref(await _view(right))
        assert (await right.invoke(path, {"ref": latest})).calls[0].state == "confirmed"
    finally:
        await right.close()
        await left.close()


class PageDriver(Driver):
    """复现浏览器切页、截断的元素树和仅能确认投递的输入。"""

    def __init__(self) -> None:
        super().__init__()
        self.window.update(app_name="msedge.exe", title="首页")
        self.text = ""
        self.offset = 0
        self.result = Reply(effect="unverifiable")

    async def call(self, tool: str, arguments: JsonObject) -> Reply:
        reply = await super().call(tool, arguments)
        if tool == "type_text" and arguments.get("delivery_mode") == "background":
            return Reply(error="background_unavailable")
        if tool == "type_text":
            self.text += str(arguments["text"])
        if tool == "press_key" and arguments.get("key") == "Enter":
            self.window["title"] = "猫 - 搜索结果"
        if tool == "scroll" or arguments.get("key") == "PageDown":
            self.offset += 90
        if tool == "get_window_state":
            reply.data.update(
                window_title=self.window["title"],
                truncated=True,
                elements=[
                    {
                        "role": "Edit",
                        "label": "搜索",
                        "value": self.text or None,
                        "element_token": "edit",
                        "in_web_content": True,
                        "frame": {"x": 10, "y": 10, "w": 150, "h": 20},
                    },
                    *[
                        {
                            "role": "Hyperlink",
                            "label": f"视频{row}",
                            "element_token": f"video{row}",
                            "frame": {
                                "x": 10,
                                "y": 200 + 30 * row - self.offset,
                                "w": 120,
                                "h": 18,
                            },
                        }
                        for row in range(3)
                    ],
                ],
            )
        return reply


async def test_browser_chain_uses_readback_without_replay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """输入、搜索和滚动共用一次行动，旧快照仍不可用，用户干预检查不变。"""
    monkeypatch.setattr(session, "last_input", lambda: 1)
    monkeypatch.setattr(state, "last_input", lambda: 1)
    driver = PageDriver()
    host = _host(tmp_path, driver, "foreground")
    await host.start()
    try:
        result = await host.execute("""
from world import me
await me.pc.connect()
windows = await me.pc.desktop.windows()
view = await me.pc.desktop.snapshot(window_id=windows.windows[0].window_id, limit=1)
typed = await me.pc.desktop.type(ref=view.elements[0].ref, text="猫", foreground="if_needed")
page = await me.pc.desktop.press(
    snapshot_id=typed.next_snapshot_id, key="Enter", foreground=True, expect_title="搜索结果"
)
scrolled = await me.pc.desktop.scroll(
    snapshot_id=page.after.snapshot_id, direction="down", foreground=True
)
paged = await me.pc.desktop.press(
    snapshot_id=scrolled.after.snapshot_id, key="PageDown", foreground=True
)
return [view, page.after.title, paged.after.snapshot_id]
""")
        assert result.state == "completed", result.error
        assert [call.state for call in result.calls] == ["confirmed"] * 7
        assert [
            (tool, args["delivery_mode"]) for tool, args in driver.calls if "delivery_mode" in args
        ] == [
            ("type_text", "background"),
            ("type_text", "foreground"),
            ("press_key", "foreground"),
            ("scroll", "foreground"),
            ("press_key", "foreground"),
        ]
        assert decode_object(str(result.calls[3].result_json).encode())["background_refused"]
        assert sum(tool == "get_window_state" for tool, _ in driver.calls) == 5
        view = decode_object(str(result.calls[2].result_json).encode())
        assert len(cast(list[JsonObject], view["elements"])) == 1
        assert driver.calls[1][1]["max_elements"] == 100
        assert cast(list[JsonObject], view["elements"])[0]["in_web_content"] is True
        assert "搜索结果" in str(result.result_json)
        stale = await host.invoke("me.pc.desktop.type", {"ref": _ref(view), "text": "猫"})
        assert stale.calls[0].state == "failed" and driver.text == "猫"
    finally:
        await host.close()


async def test_navigation_rechecks_observed_title(tmp_path: Path) -> None:
    """枚举后的换页以最新观察为准，观察后的换页仍阻止误点，旧标题不能证明跳转。"""
    driver = PageDriver()
    host = _host(tmp_path, driver)
    await host.start()
    try:
        first = await _view(host)
        driver.window["title"] = "新页面"
        path = "me.pc.desktop.click"
        assert (await host.invoke(path, {"ref": _ref(first)})).calls[0].state == "failed"
        result = await host.invoke("me.pc.desktop.snapshot", {"window_id": first["window_id"]})
        latest = decode_object(str(result.calls[0].result_json).encode())
        click = await host.invoke(path, {"ref": _ref(latest), "expect_title": "新页面"})
        assert click.calls[0].state == "unknown"
        assert sum(tool == "click" for tool, _ in driver.calls) == 1
    finally:
        await host.close()


@pytest.mark.parametrize(
    ("mode", "reply", "expected"),
    [
        ("background", Reply(error="background_unavailable"), "failed"),
        ("foreground", Reply(error="background_unavailable", committed="unproven"), "unknown"),
        ("foreground", Reply(effect="unverifiable"), "unknown"),
        ("foreground", Reply(error="stale_revision"), "failed"),
    ],
)
async def test_conditional_foreground_never_replays_uncertain_input(
    tmp_path: Path, mode: str, reply: Reply, expected: str
) -> None:
    """条件前台不能越权，不能把不确定或其他类型的失败当作后台拒绝。"""
    driver = Driver()
    driver.result = reply
    host = _host(tmp_path, driver, mode)
    await host.start()
    try:
        view = await _view(host)
        action = await host.invoke(
            "me.pc.desktop.scroll",
            {"snapshot_id": view["snapshot_id"], "direction": "down", "foreground": "if_needed"},
        )
        assert action.calls[0].state == expected
        assert [args["delivery_mode"] for tool, args in driver.calls if tool == "scroll"] == [
            "background"
        ]
    finally:
        await host.close()
