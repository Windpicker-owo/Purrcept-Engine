"""端到端验证笔记千篇扩容地基、HOME.md 常驻前缀、压缩恢复书签、旧工具微压缩与段级自动回想。"""

from __future__ import annotations

import json
import sqlite3
import time
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pytest
from purrcept_core.models import (
    ConversationCheckpoint,
    ConversationState,
    Message,
    MessageRole,
    ModelEventSink,
    ModelRequest,
    ModelResponse,
    ReminderState,
    SystemInstruction,
    TextBlock,
    ToolCallBlock,
    ToolResultBlock,
    ToolSet,
)

from purrcept_engine.app.assembly import EvidenceAccess
from purrcept_engine.app.config import ContextSettings, RetrySettings
from purrcept_engine.app.notebook_resources import NotebookAccess
from purrcept_engine.domain.context.bookmarks import (
    DocAnchor,
    PinnedQuote,
    SessionBookmarks,
    add_pinned_quote,
    advance_compaction,
    decode_bookmarks,
    encode_bookmarks,
    record_doc_anchor,
)
from purrcept_engine.domain.context.capacity import (
    GenerationCapacity,
    assess_capacity,
    check_capacity,
    estimate_text_tokens,
)
from purrcept_engine.domain.context.history import (
    HistoryMaintenance,
    HistoryPreparation,
    prune_history_tools,
)
from purrcept_engine.domain.context.home_note import (
    HOME_DIRTY_REMINDER_KEY,
    HomeSnapshot,
    decode_home_snapshot,
)
from purrcept_engine.domain.context.recovery import (
    COMPACTION_RECOVERY_REMINDER_KEY,
    materialize_compaction_recovery,
)
from purrcept_engine.domain.inputs.models import InputContext, InputSource, InputSubmission
from purrcept_engine.domain.model_requests.service import RequestBudget
from purrcept_engine.domain.notebook.search import index_tokens
from purrcept_engine.domain.subject.recall import RECALL_REMINDER_KEY, build_recall_reminder
from purrcept_engine.domain.subject.session import ContinuousSession, DynamicState
from purrcept_engine.errors import StorageError
from purrcept_engine.infrastructure.models.compiler import compile_materials
from purrcept_engine.infrastructure.sqlite.store import Store
from purrcept_engine.plugins.notebook import Notebook, NotebookError
from purrcept_engine.serialization import encode
from purrcept_engine.values import JsonObject


async def test_incremental_stat_scan_scales_past_500_without_rereading_unchanged(
    tmp_path: Path,
) -> None:
    """超过 500 篇笔记时内部同步不截断，且二次同步对未变文件零重读。"""
    store = await Store.open(tmp_path / "scale.sqlite3")
    access = NotebookAccess(store.notebook("notes"), store.evidence, None)
    notes = Notebook(
        tmp_path / "notes",
        EvidenceAccess(store.evidence, 8000),
        instance_id="notes",
        store=access,
        max_entries=500,
        seed_examples=False,
    )
    await notes.start()
    try:
        journal_dir = tmp_path / "notes" / "journal"
        journal_dir.mkdir(parents=True)
        for idx in range(520):
            (journal_dir / f"note-{idx:04d}.md").write_text(
                f"# 记录 {idx}\n\n### 10:00:00 [#{idx:08x}]\n内容编号 {idx}。", encoding="utf-8"
            )
        first = await notes.synchronize()
        assert not first.issues
        assert len(first.notes) == 520
        assert len(await access.documents()) == 520

        # tree() 仍严格遵守 max_entries=500 保护面向模型的目录输出。
        tree = await notes.tree()
        assert tree["truncated"] is True

        # 监测真正的文件打开操作，避免只统计内部辅助函数的调用。
        with patch("purrcept_engine.plugins.notebook.open", wraps=open) as opened:
            second = await notes.synchronize()
            assert len(second.notes) == 520
            opened.assert_not_called()

            changed = journal_dir / "note-0010.md"
            changed.write_text(
                "# 记录 10\n\n### 10:00:00 [#0000000a]\n更新后的内容 10。", encoding="utf-8"
            )
            await notes.synchronize()
            opened.assert_called_once_with(changed, "rb")
    finally:
        await notes.close()
        await access.close()
        await store.close()


def test_tool_microcompaction_folds_old_results_and_preserves_call_identity() -> None:
    """超过 keep_turns 的大段旧工具结果确定性折叠，保留 call_id 与 receipt_revision 且幂等。"""
    big_action = encode(
        {
            "type": "ActionReceipt",
            "action_id": "act-old",
            "state": "completed",
            "finished_at": "2026-12-12T10:00:00+00:00",
            "evidence_ref": "action_result:act-old",
            "calls": [
                {
                    "call_id": "call-old-1",
                    "path": "me.notebook.read",
                    "state": "confirmed",
                    "receipt_revision": 2,
                    "result": {"content": "长文本" * 1200},
                }
            ],
        }
    )
    big_evidence = encode(
        {
            "level": "evidence",
            "slice_ref": "slice:" + "a" * 64,
            "range": {"unit": "characters", "start": 0, "end": 3000},
            "item": {
                "id": "notebook:notes:a.md",
                "version": 1,
                "kind": "notebook",
                "text": "原文内容" * 800,
            },
        }
    )
    messages: list[Message] = [
        Message.user("第1轮"),
        Message(MessageRole.ASSISTANT, (ToolCallBlock("tc1", "play_action", arguments={}),)),
        Message(
            MessageRole.TOOL,
            (ToolResultBlock("tc1", content=(TextBlock(big_action),)),),
            name="play_action",
        ),
        Message(
            MessageRole.TOOL,
            (ToolResultBlock("tc2", content=(TextBlock(big_evidence),)),),
            name="read_evidence",
        ),
        Message.assistant("第1轮完毕"),
    ]
    boundaries: list[int] = [len(messages)]
    for turn_no in range(2, 7):
        messages.extend(
            [
                Message.user(f"第{turn_no}轮"),
                Message(
                    MessageRole.TOOL,
                    (ToolResultBlock(f"tc-recent-{turn_no}", content=(TextBlock("近" * 2000),)),),
                    name="read_evidence",
                ),
                Message.assistant(f"第{turn_no}轮答复"),
            ]
        )
        boundaries.append(len(messages))

    cp = ConversationCheckpoint(
        ConversationState(tuple(messages), turn_index=6, turn_boundaries=tuple(boundaries)),
        ReminderState(),
    )
    pruned = prune_history_tools(cp, keep_turns=4, max_chars=1500)
    assert pruned is not cp
    # 幂等：再次折叠不产生变化。
    assert prune_history_tools(pruned, keep_turns=4, max_chars=1500) is pruned
    # 第 1 轮两条大工具返回显著缩小，且保留 call_id/receipt_revision
    # 供 _collect_delivered_calls 识别。
    folded_action = pruned.history.messages[2].content[0]
    assert isinstance(folded_action, ToolResultBlock)
    folded_action_text = folded_action.content[0]
    assert isinstance(folded_action_text, TextBlock)
    assert len(folded_action_text.text) < 500
    call = json.loads(folded_action_text.text)["calls"][0]
    assert (call["call_id"], call["receipt_revision"]) == ("call-old-1", 2)

    # 结构化折叠后仍可能大于阈值，二次处理也必须保留每一条回执。
    receipt = json.loads(big_action)
    receipt["calls"] = [
        dict(call_id=str(i), receipt_revision=2, result="x" * 400) for i in range(20)
    ]
    messages[2] = Message.tool("tc1", encode(receipt), name="play_action")
    many = replace(cp, history=replace(cp.history, messages=tuple(messages)))
    folded = prune_history_tools(many)
    assert prune_history_tools(folded) is folded
    block = folded.history.messages[2].content[0]
    assert isinstance(block, ToolResultBlock) and isinstance(block.content[0], TextBlock)
    assert len(json.loads(block.content[0].text)["calls"]) == 20

    folded_ev = pruned.history.messages[3].content[0]
    assert isinstance(folded_ev, ToolResultBlock)
    folded_ev_text = folded_ev.content[0]
    assert isinstance(folded_ev_text, TextBlock)
    assert "旧证据原文已折叠" in folded_ev_text.text and "slice:" + "a" * 64 in folded_ev_text.text
    # 最近 4 轮的工具返回原样保留。
    recent_block = pruned.history.messages[-2].content[0]
    assert isinstance(recent_block, ToolResultBlock)
    assert isinstance(recent_block.content[0], TextBlock)
    assert len(recent_block.content[0].text) == 2000


async def test_home_note_budget_prefix_freeze_dirty_patch_and_compaction_refresh(
    tmp_path: Path,
) -> None:
    """HOME.md 硬 token 校验、免进后台整理、前缀冻结保缓存、外部改盘尾部补丁与压缩刷新。"""
    store = await Store.open(tmp_path / "home.sqlite3")
    access = NotebookAccess(store.notebook("notes"), store.evidence, None)
    notes = Notebook(
        tmp_path / "notes",
        EvidenceAccess(store.evidence, 8000),
        instance_id="notes",
        store=access,
        home_max_tokens=120,
        seed_examples=False,
    )
    await notes.start()
    try:
        # 1. 超出 120 token 硬上限直接拒写，不静默截断。
        oversized = "长期偏好记录：" + "喜欢安静的午后阅读与手冲咖啡。" * 20
        assert estimate_text_tokens(oversized) > 120
        with pytest.raises(NotebookError) as err:
            await notes.write("HOME.md", oversized)
        assert err.value.code == "home_budget_exceeded"
        assert not (tmp_path / "notes" / "HOME.md").exists()

        # 2. 合法写入 HOME.md：不进入后台整理队列，且 prepare_request 不再列 notes_index。
        await notes.mkdir("journal")
        await notes.write("journal/2026-12-12.md", "# 日记\n\n### 09:00:00 [#11111111]\n去散步。")
        written = await notes.write(
            "HOME.md", "## 长期偏好\n- 喜欢手冲咖啡\n## 主题入口\n- memory/people/"
        )
        assert all(w.path != "HOME.md" for w in await access.pending())
        prepared = await notes.prepare_request()
        assert prepared["notes_index"] == []
        assert isinstance(prepared["home_note"], dict)
        assert prepared["home_note"]["version"] == written["version"]

        # 3. 连续会话首轮将 HOME.md 冻结入稳定 system 前缀；中途外部改盘则注入尾部补丁而不破前缀。
        requests: list[ModelRequest] = []

        class CaptureBackend:
            async def generate(
                self,
                request: ModelRequest,
                *,
                model: str,
                emit: ModelEventSink | None = None,
            ) -> ModelResponse:
                del model, emit
                requests.append(request)
                if request.metadata.get("purpose") == "context_maintenance":
                    return ModelResponse(Message.assistant('{"summary":"第一阶段摘要"}'))
                return ModelResponse(Message.assistant("知道了。"))

        backend = CaptureBackend()
        session = ContinuousSession(
            store, "foreground", compiler=compile_materials, can_start=lambda: None
        )
        base_inst = (SystemInstruction.from_text("基础指令"),)

        async def refresh(_budget: RequestBudget) -> DynamicState:
            return DynamicState("宿主当前状态")

        def cap(payload: JsonObject):
            return check_capacity(payload, GenerationCapacity(8000, 100))

        # 首轮：HOME.md 冻结在 instructions 末尾，无 dirty reminder
        # （正文足够长，使后续压缩能真实缩小上下文）。
        await session.run(
            Message.user("你好，" + "今天我们详细梳理了长程上下文压缩与长期偏好的整体方案。" * 12),
            turn_id="t1",
            input_ids=(),
            backend=backend,
            evidence=store,
            model="openai/test",
            instructions=base_inst,
            tools=ToolSet(),
            output_tokens=100,
            max_requests=4,
            turn_seconds=30.0,
            retry=RetrySettings(),
            diagnostic_bytes=0,
            refresh=refresh,
            capacity=cap,
            load_home=notes.load_home_snapshot,
        )
        assert len(requests[0].instructions) == 2
        first_home = requests[0].instructions[1].content[0]
        assert isinstance(first_home, TextBlock) and "喜欢手冲咖啡" in first_home.text
        assert not any(r.key == HOME_DIRTY_REMINDER_KEY for r in requests[0].reminders)
        sess_after_t1 = await store.get_session("foreground")
        frozen = decode_home_snapshot(sess_after_t1.home_snapshot_json)
        assert frozen is not None and frozen.version == written["version"]

        # 外部编辑器直接修改磁盘上的 HOME.md。
        (tmp_path / "notes" / "HOME.md").write_text(
            "## 长期偏好\n- 改喝乌龙茶了\n", encoding="utf-8"
        )
        await session.run(
            Message.user("聊聊近况"),
            turn_id="t2",
            input_ids=(),
            backend=backend,
            evidence=store,
            model="openai/test",
            instructions=base_inst,
            tools=ToolSet(),
            output_tokens=100,
            max_requests=4,
            turn_seconds=30.0,
            retry=RetrySettings(),
            diagnostic_bytes=0,
            refresh=refresh,
            capacity=cap,
            load_home=notes.load_home_snapshot,
        )
        # 前缀与首轮逐字节一致（保 KV Cache），尾部挂上一次性 dirty reminder。
        assert requests[1].instructions == requests[0].instructions
        dirty = [r for r in requests[1].reminders if r.key == HOME_DIRTY_REMINDER_KEY]
        assert len(dirty) == 1 and "改喝乌龙茶了" in str(dirty[0].content)

        # 4. 触发历史压缩：压缩同事务把 home_snapshot_json 刷新为最新版 HOME.md。
        prep = HistoryPreparation(
            store,
            HistoryMaintenance(
                store,
                store,
                backend,
                compiler=compile_materials,
                model="openai/test",
                summary_capacity=cap,
                retry=RetrySettings(),
                output_tokens=100,
                diagnostic_bytes=0,
            ),
            compiler=compile_materials,
            backend=backend,
            model="openai/test",
            assess=lambda p: assess_capacity(p, GenerationCapacity(8000, 100)),
            context=ContextSettings(protected_turns=1),
            load_home=notes.load_home_snapshot,
        )
        sess_before_compact = await store.get_session("foreground")
        await prep(
            sess_before_compact,
            Message.user("压缩预览"),
            instructions=base_inst,
            tools=ToolSet(),
            settings=requests[0].settings,
            dynamic=DynamicState("宿主状态"),
            budget=RequestBudget(max_requests=4, deadline=time.monotonic() + 30),
            force=True,
        )
        sess_after_compact = await store.get_session("foreground")
        refreshed = decode_home_snapshot(sess_after_compact.home_snapshot_json)
        assert refreshed is not None and "改喝乌龙茶了" in refreshed.content
        bm_after_compact = decode_bookmarks(sess_after_compact.bookmarks_json)
        assert bm_after_compact.pending_recovery_version == sess_after_compact.version
    finally:
        await notes.close()
        await access.close()
        await store.close()


async def test_compaction_bookmarks_ttl_and_lossless_recovery_patches_missing_only(
    tmp_path: Path,
) -> None:
    """书签硬配额与 TTL 淘汰；压缩恢复只补缺失片段、标明版本变化/删除、绝不重放 unknown 动作。"""
    store = await Store.open(tmp_path / "recovery.sqlite3")
    access = NotebookAccess(store.notebook("notes"), store.evidence, None)
    notes = Notebook(
        tmp_path / "notes",
        EvidenceAccess(store.evidence, 8000),
        instance_id="notes",
        store=access,
        seed_examples=False,
    )
    await notes.start()
    try:
        await notes.append("周六上午九点在南门集合。")
        segs = await access.segments_for_path(f"journal/{datetime.now().astimezone():%Y-%m-%d}.md")
        seg_keep = segs[0]

        await notes.write("plan.md", "原始版本内容：去图书馆。")
        plan_info = await notes.read("plan.md")
        plan_ver = str(plan_info["version"])
        # 模拟外部更新 plan.md，使原版本锚点失效。
        await notes.write("plan.md", "已改期：不去图书馆了。", expected_version=plan_ver)

        bm = SessionBookmarks()
        # 超过 4 条原话应自动淘汰最旧项。
        for i in range(6):
            bm = add_pinned_quote(
                bm,
                PinnedQuote(
                    quote_id=f"q{i}",
                    evidence_id=f"ev-{i}",
                    text=f"关键原话-{i}",
                    occurred_at=1700000000.0 + i,
                    source_context="私聊·小雨",
                    compaction_ttl=2 if i != 2 else 1,
                ),
            )
        assert len(bm.pinned_quotes) == 4
        bm = record_doc_anchor(
            bm,
            DocAnchor(
                path=seg_keep.path,
                seg_id=seg_keep.seg_id,
                file_version="any",
                content_hash=seg_keep.content_hash,
                start=seg_keep.start_char,
                end=seg_keep.end_char,
                slice_ref="slice:missing-in-retained",
                last_used_turn=1,
            ),
        )
        bm = record_doc_anchor(
            bm,
            DocAnchor(
                path="plan.md",
                seg_id=None,
                file_version=plan_ver,
                start=0,
                end=12,
                slice_ref="slice:plan-changed",
                last_used_turn=2,
            ),
        )
        bm = record_doc_anchor(
            bm,
            DocAnchor(
                path="gone.md",
                seg_id=None,
                file_version="deadver",
                start=0,
                end=10,
                slice_ref="slice:gone",
                last_used_turn=3,
            ),
        )
        bm = record_doc_anchor(
            bm,
            DocAnchor(
                path="already.md",
                seg_id=None,
                file_version="v-retained",
                start=0,
                end=10,
                slice_ref="slice:already-visible",
                last_used_turn=4,
            ),
        )
        # 经过一次压缩：ttl=1 的 q2 被淘汰，ttl=2 的保留且 ttl 变为 1。
        bm = advance_compaction(bm, compacted_version=5)
        assert all(q.quote_id != "q2" for q in bm.pinned_quotes)
        assert all(q.compaction_ttl == 1 for q in bm.pinned_quotes)

        # 保留轮次中已包含 slice:already-visible 和 关键原话-5，恢复时不应重复补入。
        cp = ConversationCheckpoint(
            ConversationState(
                (
                    Message.user("旧摘要 + 关键原话-5"),
                    Message.tool(
                        "read", '{"slice_ref":"slice:already-visible"}', name="play_action"
                    ),
                    Message.assistant("继续处理。"),
                ),
                turn_index=1,
                turn_boundaries=(3,),
            ),
            ReminderState(),
        )
        reminder = await materialize_compaction_recovery(
            checkpoint=cp,
            bookmarks=bm,
            read_segment=notes.read_segment_record,
            read_doc=notes.read_document_text,
            latest_work={
                "calls": [
                    {
                        "call_id": "call-u1",
                        "path": "me.qq.send",
                        "state": "unknown",
                        "receipt_revision": 1,
                    }
                ]
            },
        )
        assert reminder is not None and reminder.key == COMPACTION_RECOVERY_REMINDER_KEY
        assert isinstance(reminder.content[0], TextBlock)
        text = reminder.content[0].text
        assert "周六上午九点在南门集合" in text and "版本未变" in text
        assert "plan.md" in text and "版本已变化" in text
        assert "gone.md" in text and "已删除或不可读取" in text
        assert "already.md" not in text
        assert "关键原话-5" not in text and "关键原话-4" in text
        assert "call-u1" in text and "严禁自动重放" in text
        assert encode_bookmarks(decode_bookmarks(encode_bookmarks(bm)))
    finally:
        await notes.close()
        await access.close()
        await store.close()


async def test_segment_recall_generic_reply_chain_and_tf_ranking(tmp_path: Path) -> None:
    """段级自动回想：通用 reply_to_native_event_id 回复链扩展、低置信度不塞与 shadow 模式。"""
    # 1. 验证 index_tokens 保留词频（未去重）。
    tokens = index_tokens("猫粮猫粮猫粮")
    assert tokens.count("猫粮") == 3

    store = await Store.open(tmp_path / "recall.sqlite3")
    access = NotebookAccess(store.notebook("notes"), store.evidence, None)
    notes = Notebook(
        tmp_path / "notes",
        EvidenceAccess(store.evidence, 8000),
        instance_id="notes",
        store=access,
        seed_examples=False,
    )
    await notes.start()
    try:
        await notes.mkdir("journal")
        await notes.write(
            "journal/2026-11-18.md",
            "# 2026-11-18 随笔\n\n"
            "### 18:00:00 [#aaaa1111]\n"
            "[来源: 私聊·小雨] 小雨推荐的蓝莓冻干猫粮口碑很好，"
            "买猫粮时重点看配料表里的猫粮蛋白质含量。\n\n"
            "### 22:00:00 [#bbbb2222]\n"
            "[来源: 群·摸鱼] 晚上随便聊了会儿天气，顺口提了一嘴猫粮。\n",
        )
        ts = datetime(2026, 12, 12, 10, 0, tzinfo=UTC)
        # 模拟平台无关通用输入：m1 提到了蓝莓冻干猫粮，
        # m2 通过 reply_to_native_event_id 回复 m1 说“上次那个”。
        m1 = await store.admit(
            InputSubmission(
                source=InputSource(
                    "generic-chat", "acc-1", "room-42", "message", "evt-100", "u1", "小雨"
                ),
                text="你记得我推荐的那款蓝莓冻干猫粮的配料表吗",
                occurred_at=ts,
                received_at=ts + timedelta(seconds=1),
                context=InputContext(minimum_wake=True),
            )
        )
        m2 = await store.admit(
            InputSubmission(
                source=InputSource(
                    "generic-chat",
                    "acc-1",
                    "room-42",
                    "message",
                    "evt-101",
                    "u1",
                    "小雨",
                    reply_to_native_event_id="evt-100",
                ),
                text="上次那个怎么样了？",
                occurred_at=ts + timedelta(minutes=5),
                received_at=ts + timedelta(minutes=5, seconds=1),
                context=InputContext(minimum_wake=True),
            )
        )
        rec_reply = await store.get_input(m2.input_id)
        assert rec_reply is not None and rec_reply.source.reply_to_native_event_id == "evt-100"

        async def _reply_ctx(source: InputSource, exclude: frozenset[str]):
            return await store.evidence.reply_context_inputs(
                source, window=2, exclude_input_ids=exclude
            )

        async def _recent_ctx(source: InputSource, exclude: frozenset[str]):
            return await store.evidence.recent_conversation_inputs(
                source, limit=3, exclude_input_ids=exclude
            )

        # shadow 模式只记录不注入。
        shadow_res = await build_recall_reminder(
            (rec_reply,),
            search_segments=notes.recall_segments,
            reply_context=_reply_ctx,
            recent_context=_recent_ctx,
            mode="shadow",
        )
        assert shadow_res is None

        # inject 模式顺着通用回复链拿到“蓝莓冻干猫粮”，精准召回并优先排序高 TF 段！
        injected = await build_recall_reminder(
            (rec_reply,),
            search_segments=notes.recall_segments,
            reply_context=_reply_ctx,
            recent_context=_recent_ctx,
            mode="inject",
        )
        assert injected is not None and injected.key == RECALL_REMINDER_KEY
        assert isinstance(injected.content[0], TextBlock)
        body = injected.content[0].text
        assert "蓝莓冻干猫粮" in body and "私聊·小雨" in body
        if "bbbb2222" in body:
            assert body.index("aaaa1111") < body.index("bbbb2222")

        (tmp_path / "notes/journal/2026-11-18.md").unlink()
        assert (
            await build_recall_reminder(
                (rec_reply,),
                search_segments=notes.recall_segments,
                reply_context=_reply_ctx,
                mode="inject",
            )
            is None
        )

        # 纯寒暄短消息（全是停用词）不触发注入。
        m3 = await store.admit(
            InputSubmission(
                source=InputSource("generic-chat", "acc-1", "room-42", "message", "evt-102"),
                text="哈哈好的嗯嗯",
                occurred_at=ts + timedelta(minutes=6),
                received_at=ts + timedelta(minutes=6, seconds=1),
                context=InputContext(minimum_wake=True),
            )
        )
        rec_chitchat = await store.get_input(m3.input_id)
        assert rec_chitchat is not None
        assert (
            await build_recall_reminder(
                (rec_chitchat,),
                search_segments=notes.recall_segments,
                mode="inject",
            )
            is None
        )
        assert m1.input_id != m2.input_id
    finally:
        await notes.close()
        await access.close()
        await store.close()


async def test_v19_database_auto_migrates_losslessly_to_v20(tmp_path: Path) -> None:
    """模拟 v19 库自动 Copy-Compact 升级为 v20，保留原输入/遥测/笔记并重建段索引。"""
    db_path = tmp_path / "engine.sqlite3"
    store = await Store.open(db_path)
    access = NotebookAccess(store.notebook("notes"), store.evidence, None)
    notes = Notebook(
        tmp_path / "notes",
        EvidenceAccess(store.evidence, 8000),
        instance_id="notes",
        store=access,
        seed_examples=False,
    )
    await notes.start()
    ts = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
    submission = InputSubmission(
        source=InputSource("cli", "a", "c", "msg", "e1"),
        text="保留的 v19 消息",
        occurred_at=ts,
        received_at=ts,
        context=InputContext(minimum_wake=True),
    )
    original = await store.admit(submission)
    await notes.mkdir("journal")
    await notes.write(
        "journal/2026-12-10.md",
        "# 2026-12-10\n\n### 10:00:00 [#feedbeef]\n一起去城南书店买了摄影画册。\n",
    )
    await notes.close()
    await access.close()
    await store.close()

    with closing(sqlite3.connect(db_path)) as conn, conn:
        # 插入一条真实 v19 形状的 model_requests 与 model_debug_traces，检验无损迁移。
        conn.execute(
            "INSERT INTO model_requests VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "req-v19",
                "foreground",
                "turn-1",
                "generation",
                "openai/test",
                "v1",
                "succeeded",
                "{}",
                "deadbeef",
                128,
                1700000000.0,
                1700000001.0,
            ),
        )
        conn.execute(
            "INSERT INTO model_debug_traces VALUES (?, ?, ?, ?, ?)",
            ("req-v19", b"req", b"resp", 7, 1700000001.0),
        )
        # 降级为 v19 标志并移除 v20 新增表与新增列，模拟既有 v19 生产库。
        for tbl in (
            "notebook_segments",
            "notebook_segment_fts",
            "notebook_segment_vectors",
            "notebook_segment_work",
            "notebook_memory_citations",
        ):
            conn.execute(f"DROP TABLE IF EXISTS {tbl}")
        # 此签名由 v19 实际准入同一条 submission 产生，不能用当前算法重新计算。
        conn.execute(
            "UPDATE inputs SET fingerprint=? WHERE input_id=?",
            ("7c5c4095083c6aec6e2ce90ade1c0405261418f0d56435dc8d20108bb0bb8c47", original.input_id),
        )
        conn.execute("ALTER TABLE inputs DROP COLUMN reply_to_native_event_id")
        conn.execute("ALTER TABLE subject_sessions DROP COLUMN home_snapshot_json")
        conn.execute("ALTER TABLE subject_sessions DROP COLUMN bookmarks_json")
        conn.execute("PRAGMA user_version = 19")

    reopened = await Store.open(db_path)
    try:
        with closing(sqlite3.connect(db_path)) as conn:
            assert conn.execute("PRAGMA user_version").fetchone() == (20,)
            row = conn.execute("SELECT text FROM inputs WHERE native_event_id = 'e1'").fetchone()
            assert row == ("保留的 v19 消息",)
            req_row = conn.execute(
                "SELECT materials_digest, materials_bytes FROM model_requests "
                "WHERE request_id = 'req-v19'"
            ).fetchone()
            assert req_row == ("deadbeef", 128)
            trace_row = conn.execute(
                "SELECT byte_length FROM model_debug_traces WHERE request_id = 'req-v19'"
            ).fetchone()
            assert trace_row == (7,)
            seg_rows = conn.execute(
                "SELECT seg_id, path FROM notebook_segments WHERE plugin = 'notes'"
            ).fetchall()
            assert any(
                sid.endswith(":feedbeef") and path == "journal/2026-12-10.md"
                for sid, path in seg_rows
            )
            fts_count = conn.execute("SELECT COUNT(*) FROM notebook_segment_fts").fetchone()
            assert fts_count is not None and fts_count[0] >= 1
        assert db_path.with_name("engine.sqlite3.v19.bak").is_file()
        replay = await reopened.admit(submission)
        assert replay.duplicate and replay.input_id == original.input_id
        with pytest.raises(StorageError) as conflict:
            await reopened.admit(replace(submission, text="内容已被改变"))
        assert conflict.value.code == "source_conflict"
    finally:
        await reopened.close()


async def test_document_metadata_and_home_import_limits(tmp_path: Path) -> None:
    """手动搜索覆盖标题和摘要，移动或外部导入同样受主页预算限制。"""
    store = await Store.open(tmp_path / "metadata.sqlite3")
    access = NotebookAccess(store.notebook("notes"), store.evidence, None)
    notes = Notebook(
        tmp_path / "notes",
        EvidenceAccess(store.evidence, 8000),
        instance_id="notes",
        store=access,
        seed_examples=False,
        home_max_tokens=12,
    )
    await notes.start()
    try:
        page = await notes.write(
            "page.md", "---\nsummary: distinctkeyword\n---\n# Secretphrase\n\n## 第二章\n普通正文"
        )
        for term in ("distinctkeyword", "Secretphrase"):
            items = (await notes.search(term))["items"]
            assert isinstance(items, list) and len(items) == 1
            assert isinstance(items[0], dict) and items[0]["path"] == "page.md"
        with pytest.raises(NotebookError, match="超出上限"):
            await notes.move("page.md", "HOME.md", expected_version=str(page["version"]))
        (tmp_path / "notes/HOME.md").write_text("超" * 13, encoding="utf-8")
        assert await notes.load_home_snapshot() is None
        material = await notes.prepare_request()
        assert material["incomplete"] and "home_budget_exceeded" in str(material["issues"])
    finally:
        await notes.close()
        await access.close()
        await store.close()


async def test_home_override_triggers_compaction_and_removal_clears_prefix(tmp_path: Path) -> None:
    """只有计入主页补丁才会触发本次压缩，删除后即使再次压缩也不能保留旧主页。"""
    store = await Store.open(tmp_path / "budget.sqlite3")
    requests: list[ModelRequest] = []

    class Backend:
        async def generate(
            self,
            request: ModelRequest,
            *,
            model: str,
            emit: ModelEventSink | None = None,
        ) -> ModelResponse:
            requests.append(request)
            if request.metadata.get("purpose") == "context_maintenance":
                return ModelResponse(Message.assistant('{"summary":"已压缩"}'))
            return ModelResponse(Message.assistant("已收到。"))

    async def refresh(_budget: RequestBudget) -> DynamicState:
        return DynamicState("宿主状态")

    def cap(payload: JsonObject):
        return check_capacity(payload, GenerationCapacity(8000, 100))

    async def load_home() -> HomeSnapshot | None:
        return home

    backend = Backend()
    base = (SystemInstruction.from_text("基础指令"),)
    session = ContinuousSession(
        store, "foreground", compiler=compile_materials, can_start=lambda: None
    )
    prep = HistoryPreparation(
        store,
        HistoryMaintenance(
            store,
            store,
            backend,
            compiler=compile_materials,
            model="openai/test",
            summary_capacity=cap,
            retry=RetrySettings(),
            output_tokens=100,
            diagnostic_bytes=0,
        ),
        compiler=compile_materials,
        backend=backend,
        model="openai/test",
        assess=lambda p: assess_capacity(p, GenerationCapacity(8000, 100)),
        context=ContextSettings(protected_turns=1),
        load_home=load_home,
    )
    home: HomeSnapshot | None = HomeSnapshot(version="v1", content="甲" * 1100)
    try:
        for turn in range(6):
            if turn == 4:
                home = HomeSnapshot(version="v2", content="丙" * 1100)
            if turn == 5:
                home = None
                compacted = await prep(
                    await store.get_session("foreground"),
                    Message.user("预览"),
                    instructions=base,
                    tools=ToolSet(),
                    settings=requests[0].settings,
                    dynamic=DynamicState("宿主状态"),
                    budget=RequestBudget(max_requests=4, deadline=time.monotonic() + 30),
                    force=True,
                )
                assert compacted.home_snapshot_json is None
            await session.run(
                Message.user("乙" * 1030),
                turn_id=f"turn-{turn}",
                input_ids=(),
                backend=backend,
                evidence=store,
                model="openai/test",
                instructions=base,
                tools=ToolSet(),
                output_tokens=100,
                max_requests=4,
                turn_seconds=30,
                retry=RetrySettings(),
                diagnostic_bytes=0,
                refresh=refresh,
                capacity=cap,
                load_home=load_home,
                prepare_history=prep,
            )
            if turn == 4:
                assert requests[-2].metadata.get("purpose") == "context_maintenance"
                assert "丙" * 1100 in str(requests[-1].instructions)
        assert requests[-1].instructions == base
        assert (await store.get_session("foreground")).home_snapshot_json is None
    finally:
        await prep.close()
        await session.close()
        await store.close()
