"""宿主工作状态、行动回执与动态尾部提醒（DynamicState / DynamicReminder）的呈现模块。"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import re
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import cast

from purrcept_core.models import (
    ContentBlock,
    Message,
    MessageRole,
    ModelRequest,
    PromptTemplate,
    ReminderPlacement,
    ReminderResolutionContext,
    RenderPolicy,
    SystemReminder,
    TextBlock,
    ToolResultBlock,
)

from purrcept_engine.domain.context.capacity import ENGINE_STATE_REMINDER_KEY
from purrcept_engine.domain.context.recovery import TurnMemory
from purrcept_engine.domain.evidence.models import EvidencePage
from purrcept_engine.domain.execution.models import ActionRecord, CallRecord
from purrcept_engine.serialization import encode, render_field_tree, render_yaml
from purrcept_engine.values import JsonObject, JsonValue, decode_object

VERBATIM = RenderPolicy(str)

MATERIAL_PROMPT = PromptTemplate(
    "context.material",
    "## {title}\n{fields}",
    policies={"title": VERBATIM, "fields": VERBATIM},
)
FENCED_TEXT_PROMPT = PromptTemplate(
    "context.fenced_text",
    "{fence}\n{text}\n{fence}",
    policies={"fence": VERBATIM, "text": VERBATIM},
)
ATTENTION_CONTEXT_PROMPT = PromptTemplate(
    "context.attention",
    "## 注意判断的有限工作背景（不含完整主脑历史）\n{body}",
    policies={"body": VERBATIM},
)
DYNAMIC_STATE_PROMPT = PromptTemplate(
    "context.committed_state",
    "{state}",
    policies={"state": VERBATIM},
)

_ENCODED_AUDIO = re.compile(r"(?:base64://)?(?P<data>[A-Za-z0-9+/]{128,}={0,2})")


def _audio_reference(encoded: str) -> str | None:
    try:
        head = base64.b64decode(encoded[:16], validate=True)
    except (ValueError, binascii.Error):
        return None
    if head.startswith(b"RIFF") and head[8:12] == b"WAVE":
        media_type = "audio/wav"
    elif head.startswith(b"ID3") or (
        len(head) >= 3
        and head[0] == 255
        and head[1] & 0xE0 == 0xE0
        and head[1] & 6 != 0
        and head[2] & 0xF0 not in (0, 0xF0)
    ):
        media_type = "audio/mpeg"
    else:
        return None
    try:
        data = base64.b64decode(encoded, validate=True)
    except (ValueError, binascii.Error):
        return None
    digest = hashlib.sha256(data).hexdigest()
    return f"<音频编码未交付 {media_type} bytes={len(data)} sha256={digest} 原件保留于当前回执>"


def audio_text_view(text: str, *, start: int = 0, end: int | None = None) -> str:
    """将正文切片中的内联 WAV/MP3 base64 编码替换为摘要引用，不修改原始字符坐标。"""
    stop = len(text) if end is None else end
    if not 0 <= start <= stop <= len(text):
        raise ValueError("音频回执视图范围不属于原文。")
    if start == stop:
        return ""
    pieces: list[str] = []
    position = start
    for match in _ENCODED_AUDIO.finditer(text):
        if match.end() <= start:
            continue
        if match.start() >= stop:
            break
        reference = _audio_reference(match.group("data"))
        if reference is None:
            continue
        pieces.append(text[position : max(position, match.start())])
        pieces.append(reference)
        position = min(stop, match.end())
    pieces.append(text[position:stop])
    return "".join(pieces)


def evidence_text_view(page: EvidencePage) -> str:
    """对行动/调用回执类型的证据页投影音频引用，其他来源保持原文。"""
    snapshot = page.snapshot
    if snapshot.kind not in ("action_result", "call_receipt"):
        return page.text
    if page.slice is not None and page.slice.unit == "characters":
        return audio_text_view(snapshot.text, start=page.slice.start, end=page.slice.end)
    return audio_text_view(page.text)


def receipt_messages_view(messages: tuple[Message, ...]) -> tuple[Message, ...]:
    """将历史工具消息中的内联音频编码替换为摘要引用，保持消息结构不变。"""
    projected: list[Message] = []
    for message in messages:
        if message.role is not MessageRole.TOOL:
            projected.append(message)
            continue
        blocks: list[ContentBlock] = []
        for block in message.content:
            if isinstance(block, ToolResultBlock):
                content = tuple(
                    replace(part, text=audio_text_view(part.text))
                    if isinstance(part, TextBlock)
                    else part
                    for part in block.content
                )
                block = replace(block, content=content)
            blocks.append(block)
        projected.append(replace(message, content=tuple(blocks)))
    return tuple(projected)


def execution_times(record: JsonObject) -> JsonObject:
    """将执行记录中的 Unix 秒级时间字段转换为 UTC ISO 8601 字符串。"""
    times: JsonObject = {}
    for key in ("created_at", "prepared_at", "started_at", "finished_at"):
        if key not in record:
            continue
        value = record[key]
        if value is None:
            times[key] = None
        elif isinstance(value, (int, float)) and not isinstance(value, bool):
            times[key] = datetime.fromtimestamp(value, UTC).isoformat()
        else:
            raise TypeError("执行记录时间必须是 Unix 秒数或 null。")
    return times


def _utc_iso(timestamp: float | None) -> str | None:
    return None if timestamp is None else datetime.fromtimestamp(timestamp, UTC).isoformat()


def summarize_file_call(action: ActionRecord, call: CallRecord) -> bool:
    """仅精简电脑读操作的中间结果，直接 return 整份回执时保留原有去重语义。"""
    return (
        call.target_id.endswith(":computer")
        and call.path.rpartition(".")[2] in {"read_file", "list_dir", "search_files"}
        and call.state == "confirmed"
        and call.result_json is not None
        and call.result_json != action.result_json
    )


def action_receipt(action: ActionRecord, *, summarize_files: bool = True) -> JsonObject:
    """构造面向模型的精简行动回执，省去源码回显与重复历史。"""
    calls: list[JsonValue] = []
    for call in action.calls:
        entry: JsonObject = {
            "call_id": call.call_id,
            "path": call.path,
            "state": call.state,
            "receipt_revision": call.receipt_revision,
            "started_at": _utc_iso(call.started_at),
            "finished_at": _utc_iso(call.finished_at),
        }
        if call.result_json is not None:
            value = cast(JsonValue, json.loads(audio_text_view(call.result_json)))
            if summarize_files and isinstance(value, dict) and summarize_file_call(action, call):
                # 使用独立标记，让历史回放和当前请求都能区分摘要与完整阅读。
                entry["summary_only"] = True
                value = {
                    key: item
                    for key, item in value.items()
                    if key not in ("content", "entries", "matches")
                }
            entry["result"] = value
        if call.error_type is not None:
            entry["error_type"] = call.error_type
        if call.error is not None:
            entry["error"] = call.error
        calls.append(entry)
    receipt: JsonObject = {
        "type": "ActionReceipt",
        "action_id": action.action_id,
        "state": action.state,
        "finished_at": _utc_iso(action.finished_at),
        "evidence_ref": f"action_result:{action.action_id}",
        "calls": calls,
    }
    if action.output:
        receipt["output"] = action.output
    if action.result_json is not None and action.result_json != "null":
        for call in action.calls:
            if call.state == "confirmed" and call.result_json == action.result_json:
                receipt["result_equals_call"] = call.call_id
                break
        else:
            receipt["result"] = cast(JsonValue, json.loads(audio_text_view(action.result_json)))
    if action.error is not None:
        receipt["error"] = action.error
    return receipt


def action_timeline(action: ActionRecord) -> JsonObject:
    """提取行动与逐次调用的 UTC 时间线，用于容量受限时的引用回执。"""
    return {
        "action_id": action.action_id,
        **execution_times({"created_at": action.created_at, "finished_at": action.finished_at}),
        "calls": [
            {
                "call_id": call.call_id,
                "receipt_revision": call.receipt_revision,
                **execution_times(
                    {
                        "prepared_at": call.prepared_at,
                        "started_at": call.started_at,
                        "finished_at": call.finished_at,
                    }
                ),
            }
            for call in action.calls
        ],
    }


def _fenced_text(text: str) -> str:
    longest = max((len(match.group()) for match in re.finditer(r"`+", text)), default=0)
    fence = "`" * max(3, longest + 1)
    return FENCED_TEXT_PROMPT.render({"fence": fence, "text": text})


def render_material(title: str, payload: object) -> str:
    """将公开对象渲染为带固定节标题的字段树文本，音频编码替换为引用。"""
    return audio_text_view(
        MATERIAL_PROMPT.render({"title": title, "fields": render_field_tree(payload)})
    )


def render_attention_context(background: JsonObject) -> str:
    """将注意判断的有限工作背景（当前前台、计划、活动）渲染为围栏 YAML。"""
    current = background.get("current_turn")
    plans = background.get("plans", [])
    activities = background.get("activities", [])
    if current is not None and not isinstance(current, dict):
        raise TypeError("注意背景的当前前台必须是对象或 null。")
    if not isinstance(plans, list) or not isinstance(activities, list):
        raise TypeError("注意背景的计划与活动必须是数组。")
    sections: JsonObject = {}
    if "coverage" in background:
        sections["coverage"] = background["coverage"]
    if "current_turn" in background:
        sections["foreground"] = current if current is not None else "idle"
    if "plans" in background:
        sections["plans"] = plans
    if "activities" in background:
        sections["activities"] = activities
    extensions: JsonObject = {
        key: value
        for key, value in background.items()
        if key not in ("coverage", "current_turn", "plans", "activities")
    }
    if extensions:
        sections["extra_work"] = extensions
    return ATTENTION_CONTEXT_PROMPT.render({"body": _fenced_text(render_yaml(sections))})


def render_host_state(payload: JsonObject) -> str:
    """投影宿主动态工作状态（未完成计划、活动、调用、插件状态与预算）供动态尾部提醒使用。"""
    work = payload["work"]
    if not isinstance(work, dict):
        raise TypeError("宿主工作材料必须是对象。")
    current: JsonObject = {
        key: work[key] for key in ("plans", "activities", "calls") if key in work
    }
    turn = work.get("current_turn")
    if isinstance(turn, dict):
        current["current_inputs"] = turn["input_ids"]
    activities = work.get("activities")
    if isinstance(activities, list):
        current["activities"] = [
            {
                key: activity[key]
                for key in (
                    "activity_id",
                    "version",
                    "goal",
                    "state",
                    "remaining_seconds",
                    "reconciliation_required",
                )
                if key in activity
            }
            if isinstance(activity, dict)
            else activity
            for activity in activities
        ]
    assembled_at = work.get("assembled_at")
    if isinstance(assembled_at, (int, float)):
        current["observed_at"] = datetime.fromtimestamp(assembled_at, UTC).isoformat()
    calls = work.get("calls")
    if isinstance(calls, list):
        current["calls"] = [
            {**call, "recorded_times_utc": execution_times(call)}
            if isinstance(call, dict)
            else call
            for call in calls
        ]
    budget = payload.get("budget", {})
    if not isinstance(budget, dict):
        raise TypeError("宿主预算材料必须是对象。")
    return render_material(
        "宿主当前状态（全部未决工作；设备状态是观察事实，不是行动许可）",
        {
            "request_time": payload.get("request_time", {}),
            "work": current,
            "capabilities": payload.get("request_materials", {}),
            "budget": {
                key: budget[key]
                for key in (
                    "used_requests",
                    "max_requests",
                    "remaining_seconds_at_assembly",
                )
                if key in budget
            },
        },
    )


@dataclass(frozen=True, slots=True)
class DynamicState:
    """每次模型请求动态注入到尾部的宿主状态快照（普通文本或结构化宿主投影）。"""

    text: str
    _structured: bool = field(default=False, kw_only=True, repr=False)
    notes_index_instance: str | None = field(default=None, kw_only=True)
    memory: TurnMemory | None = field(default=None, kw_only=True, repr=False)

    @classmethod
    def from_payload(
        cls, payload: JsonObject, *, notes_index_instance: str | None = None
    ) -> DynamicState:
        """冻结 Engine 结构化宿主状态对象，用于动态尾部渲染与调用去重投影。"""
        if payload.get("material_kind") != "engine_committed_state":
            raise ValueError("结构化尾部必须是 Engine 已提交状态。")
        return cls(encode(payload), _structured=True, notes_index_instance=notes_index_instance)

    @property
    def host_payload(self) -> JsonObject | None:
        return decode_object(self.text.encode("utf-8")) if self._structured else None


class DynamicReminder:
    """Core ReminderSource 适配器，在每次请求尾部同步投影当前 DynamicState。"""

    source_id = ENGINE_STATE_REMINDER_KEY

    def __init__(self, state: DynamicState) -> None:
        self.state = state

    def reminder(self) -> SystemReminder:
        payload = self.state.host_payload
        text = self.state.text if payload is None else render_host_state(payload)
        return DYNAMIC_STATE_PROMPT.reminder(
            {"state": text}, key=self.source_id, placement=ReminderPlacement.TAIL
        )

    def apply(self, request: ModelRequest, ephemeral: tuple[SystemReminder, ...]) -> ModelRequest:
        """按相同顺序替换宿主尾部与本轮提醒，预览和实际请求均不重复追加同键材料。"""
        keys = {item.key for item in ephemeral if item.key is not None}
        keys.add(self.source_id)
        retained = tuple(item for item in request.reminders if item.key not in keys)
        return replace(request, reminders=(*retained, *ephemeral, self.reminder()))

    def resolve(self, context: ReminderResolutionContext) -> Iterable[SystemReminder]:
        _ = context
        return (self.reminder(),)
