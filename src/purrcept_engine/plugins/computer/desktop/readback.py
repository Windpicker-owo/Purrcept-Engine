"""用同一窗口输入前后的控件树核实效果，不发送输入或签发引用。

session 负责窗口身份、权限与等待时限。这里只接受唯一目标的值变化、
指向明确的导航结果或多个稳定控件的一致位移，不能把任意画面变化当作成功。
"""

from __future__ import annotations

from collections import Counter

from purrcept_engine.plugins.computer.desktop import parameters as p
from purrcept_engine.plugins.computer.desktop.state import Element, WindowState


def _lines(text: str) -> str:
    """Windows RichEdit 可把换行回读为单个 CR。其他空白必须原样匹配。"""
    return text.replace("\r\n", "\n").replace("\r", "\n")


def control_changed(
    params: p.TypeText | p.Click, item: Element, before: WindowState, after: WindowState
) -> bool:
    """只接受唯一控件的明确状态转换。树截断时需要控件矩形，不能仅靠同名标签。"""
    frame = item.frame
    positioned = bool(frame and frame.get("w", 0) > 0 and frame.get("h", 0) > 0)
    if not positioned and (not item.label or before.truncated or after.truncated):
        return False

    # 原生 Edit 可能把正文同时作为 label，输入后标签变化时仍可按原位置定位。
    def matches(state: WindowState) -> list[Element]:
        return [
            e
            for e in state.elements
            if not e.is_password
            and e.role == item.role
            and (e.frame == frame if positioned else e.label == item.label)
        ]

    old, new = matches(before), matches(after)
    if len(old) != 1 or len(new) != 1:
        return False
    current = new[0]
    if isinstance(params, p.Click):
        return (
            item.selected is not None
            and current.selected is not None
            and item.selected != current.selected
        )
    if current.value is None:
        return False
    previous, actual, text = _lines(item.value or ""), _lines(current.value), _lines(params.text)
    if params.replace:
        return previous != actual and actual == text
    # 只验证一次准确插入。光标可以在任意位置，不能用子串存在来推断本次输入成功。
    if len(actual) != len(previous) + len(text):
        return False
    prefix = 0
    while prefix < len(previous) and previous[prefix] == actual[prefix]:
        prefix += 1
    # 文本与原文可能有重复前缀，后缀重合区中的任一合法插入点均可。
    suffix = 0
    while suffix < len(previous) and previous[-1 - suffix] == actual[-1 - suffix]:
        suffix += 1
    first = len(previous) - suffix
    return first <= prefix and actual.find(text, first, prefix + len(text)) >= 0


def _anchors(state: WindowState) -> dict[tuple[str, str], tuple[float, float]]:
    """同名、无矩形或密码节点不参与位移比对，避免把不同条目当成同一行。"""
    points: dict[tuple[str, str], tuple[float, float]] = {}
    repeated: set[tuple[str, str]] = set()
    for item in state.elements:
        frame = item.frame
        if item.is_password or not item.label or not frame or "x" not in frame or "y" not in frame:
            continue
        if frame.get("w", 0) <= 0 or frame.get("h", 0) <= 0:
            continue
        key = (item.role, item.label)
        if key in points:
            repeated.add(key)
        points[key] = (frame["x"], frame["y"])
    return {key: point for key, point in points.items() if key not in repeated}


def scroll_direction(params: p.Parameters) -> str | None:
    """翻页键与滚轮共享核对规则。带修饰键的组合可能切换标签页，不视为滚动。"""
    if isinstance(params, p.Scroll):
        return params.direction
    if isinstance(params, p.Press) and not params.modifiers:
        return {"pageup": "up", "pagedown": "down"}.get(params.key.lower())
    return None


def scrolled(direction: str, before: WindowState, after: WindowState) -> bool:
    """同页至少两个不同位置的控件沿预期方向等距移动时，确认滚动发生。"""
    if before.window_title != after.window_title or before.window_bounds != after.window_bounds:
        return False
    axis = 1 if direction in ("up", "down") else 0
    sign = -1 if direction in ("down", "right") else 1
    old = _anchors(before)
    offsets: Counter[int] = Counter()
    seen: set[tuple[float, float]] = set()
    for key, point in _anchors(after).items():
        origin = old.get(key)
        if not origin or origin in seen or abs(point[1 - axis] - origin[1 - axis]) > 1:
            continue
        distance = round(sign * (point[axis] - origin[axis]))
        if distance >= 4:
            seen.add(origin)
            offsets[distance] += 1
            if offsets[distance] >= 2:
                return True
    return False
