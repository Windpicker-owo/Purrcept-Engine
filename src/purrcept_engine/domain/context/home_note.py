"""常驻 HOME.md 的冻结快照、稳定前缀指令渲染与外部修改尾部补丁。"""

from __future__ import annotations

from purrcept_core.models import (
    PromptStability,
    PromptTemplate,
    ReminderPlacement,
    ReminderScope,
    RenderPolicy,
    SystemInstruction,
    SystemReminder,
    TextBlock,
)
from pydantic import BaseModel, ConfigDict

HOME_DIRTY_REMINDER_KEY = "engine.home_override"

_VERBATIM = RenderPolicy(str)

HOME_INSTRUCTION_PROMPT = PromptTemplate(
    "context.home_note",
    "## 主体常驻主页（{path}）\n"
    "以下内容由你亲笔维护，只存放长期偏好、整体认知与重要主题入口（不含短期日程；"
    "具体承诺、计划与在途动作始终以宿主引擎当前状态为准）。\n"
    "需要更新长期变化或新增主题入口时，自行使用 me.notebook.write / edit 修改 {path}；"
    "后台记忆整理不会改写此文件。\n\n"
    "{content}",
    policies={"path": _VERBATIM, "content": _VERBATIM},
)

HOME_DIRTY_REMINDER_PROMPT = PromptTemplate(
    "context.home_override",
    "【{path} 外部更新提示】\n"
    "会话期间磁盘上的 {path} 已更新为新版本（{version}），顶部冻结前缀尚未重建；"
    "请以以下最新版正文为准（下次压缩后将自动合并回稳定前缀）：\n\n"
    "{content}",
    policies={"path": _VERBATIM, "version": _VERBATIM, "content": _VERBATIM},
)


class HomeSnapshot(BaseModel):
    """会话启动或压缩边界冻结的 HOME.md 不可变快照，用于保持请求前缀缓存稳定。"""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    path: str = "HOME.md"
    version: str
    content: str


def decode_home_snapshot(raw: str | None) -> HomeSnapshot | None:
    """从 subject_sessions.home_snapshot_json 反序列化冻结的 HOME 快照。"""
    if not raw:
        return None
    return HomeSnapshot.model_validate_json(raw)


def encode_home_snapshot(snapshot: HomeSnapshot | None) -> str | None:
    """将冻结的 HOME 快照编码为紧凑 JSON。"""
    return None if snapshot is None else snapshot.model_dump_json()


def render_home_instruction(snapshot: HomeSnapshot) -> SystemInstruction:
    """将冻结的 HOME.md 渲染为稳定 system 前缀指令（保 KV Cache）。"""
    text = HOME_INSTRUCTION_PROMPT.render({"path": snapshot.path, "content": snapshot.content})
    return SystemInstruction((TextBlock(text),), stability=PromptStability.STABLE)


def render_home_dirty_reminder(latest: HomeSnapshot) -> SystemReminder:
    """当会话中途磁盘 HOME.md 发生外部变更时，在尾部注入一次性最新版提示而不破坏前缀缓存。"""
    text = HOME_DIRTY_REMINDER_PROMPT.render(
        {"path": latest.path, "version": latest.version[:12], "content": latest.content}
    )
    return SystemReminder(
        (TextBlock(text),),
        key=HOME_DIRTY_REMINDER_KEY,
        scope=ReminderScope.NEXT_REQUEST,
        placement=ReminderPlacement.TAIL,
        priority=20,
    )
