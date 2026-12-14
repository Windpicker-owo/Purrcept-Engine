"""全面验证 SQLite v19 瘦身架构、PRAGMA、媒体外置 GC、压缩调试缓冲、在线维护与只读时间线。"""

from __future__ import annotations

import io
import sqlite3
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from PIL import Image
from purrcept_core.models import (
    ConversationCheckpoint,
    ConversationState,
    ImageBlock,
    ImageBytes,
    Message,
    MessageRole,
    ModelResponse,
    ReminderState,
    TokenUsage,
)

from purrcept_engine.domain.context.checkpoints import encode_checkpoint
from purrcept_engine.domain.inputs.models import (
    InputContext,
    InputSource,
    InputSubmission,
    MediaAsset,
)
from purrcept_engine.domain.model_requests.models import (
    AttemptEvidence,
    AttemptStart,
    RequestEvidence,
    RequestScope,
)
from purrcept_engine.errors import StorageError
from purrcept_engine.infrastructure.sqlite import (
    StorageRetentionPolicy,
    Store,
    maintenance_cli,
    schema,
)
from purrcept_engine.infrastructure.sqlite import media as media_storage
from purrcept_engine.infrastructure.sqlite.human_feedback import HumanFeedback
from purrcept_engine.serialization import encode


def _png_bytes(rgb: tuple[int, int, int]) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (4, 4), rgb).save(buf, format="PNG")
    return buf.getvalue()


def _submission(
    event_id: str,
    *,
    text: str = "测试消息",
    media: tuple[MediaAsset, ...] = (),
    at: datetime | None = None,
    wake: bool = False,
) -> InputSubmission:
    ts = at or datetime(2026, 10, 12, 8, 0, tzinfo=UTC)
    return InputSubmission(
        source=InputSource("qq-1", "acc-1", "group:1", "message", event_id, "user-1", "小明"),
        text=text,
        occurred_at=ts,
        received_at=ts + timedelta(seconds=1),
        media=media,
        context=InputContext(minimum_wake=wake),
    )


async def test_v19_schema_pragmas_table_diet_and_close_wal_truncate(tmp_path: Path) -> None:
    """新建 v19 库自动启用 WAL + INCREMENTAL、零触发器、精简表清单，关闭时截断 WAL。"""
    path = tmp_path / "engine.sqlite3"
    store = await Store.open(path)
    try:
        stats = await store.storage_stats()
        assert stats["journal_mode"] == "wal"
        assert stats["auto_vacuum"] == 2
        await store.admit(_submission("evt-1", text="触发写入生成 WAL"))
    finally:
        await store.close()

    # 关闭后执行过 PRAGMA wal_checkpoint(TRUNCATE)，WAL 文件为 0 或已被回收。
    wal = path.with_name("engine.sqlite3-wal")
    assert not wal.exists() or wal.stat().st_size == 0

    with sqlite3.connect(path) as conn:
        schema.configure_pragmas(conn)
        assert conn.execute("PRAGMA user_version").fetchone() == (20,)
        assert conn.execute("PRAGMA application_id").fetchone() == (0x50555245,)
        assert conn.execute("PRAGMA journal_mode").fetchone() == ("wal",)
        assert conn.execute("PRAGMA synchronous").fetchone() == (1,)
        assert conn.execute("PRAGMA auto_vacuum").fetchone() == (2,)
        assert conn.execute("PRAGMA foreign_keys").fetchone() == (1,)
        assert conn.execute("PRAGMA journal_size_limit").fetchone() == (67108864,)
        assert conn.execute("PRAGMA wal_autocheckpoint").fetchone() == (1000,)

        triggers = conn.execute("SELECT name FROM sqlite_master WHERE type='trigger'").fetchall()
        assert triggers == []
        tables = {
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' "
                "AND name NOT LIKE 'sqlite_%' AND name NOT LIKE 'notebook_segment_fts_%'"
            ).fetchall()
        }
        # v20 共 49 张规范业务表（含段主表、段级 FTS5/向量、衍生引用反查表与人工审查表）。
        assert len(tables) == 49
        assert "notebook_segments" in tables
        assert "notebook_memory_citations" in tables
        assert "human_feedback_links" in tables
        assert "model_debug_traces" in tables
        for banned in (
            "behavior_reviews",
            "analysis_work",
            "reflection_batches",
            "reflection_deliveries",
            "knowledge_supervision",
            "feedback_sources",
            "model_bodies",
            "retained_body_totals",
            "storage_statistics",
            "model_attempt_diagnostics",
            "summary_dependencies",
            "summary_source_media",
            "summary_candidate_media",
            "knowledge_cursors",
        ):
            assert banned not in tables


async def test_media_disk_externalization_pinned_vs_ephemeral_gc_and_graceful_missing(
    tmp_path: Path,
) -> None:
    """媒体落盘去重：固定媒体免删，临时媒体按 TTL 与上限回收且优雅降级。"""
    path = tmp_path / "engine.sqlite3"
    store = await Store.open(path)
    try:
        img_old = _png_bytes((10, 20, 30))
        audio_old = b"RIFF" + b"a" * 2048
        img_sticker = _png_bytes((40, 50, 60))
        img_avatar = _png_bytes((70, 80, 90))
        img_session = _png_bytes((100, 110, 120))
        img_pending = _png_bytes((130, 140, 150))

        # 1. 临时图片与语音输入（均已完成处置，不再处于 pending_inputs）
        adm_img = await store.admit(
            _submission("img-old", media=(MediaAsset(img_old, "image/png", "old.png"),))
        )
        adm_aud = await store.admit(
            _submission("aud-old", media=(MediaAsset(audio_old, "audio/wav", "voice.wav"),))
        )
        await store.complete_input(adm_img.input_id)
        await store.complete_input(adm_aud.input_id)

        # 挂起输入上的媒体应受保护，直到输入被完成处置
        adm_pending = await store.admit(
            _submission("img-pending", media=(MediaAsset(img_pending, "image/png"),))
        )
        pending_rec = await store.get_input(adm_pending.input_id)
        old_img_rec = await store.get_input(adm_img.input_id)
        old_aud_rec = await store.get_input(adm_aud.input_id)
        assert pending_rec and old_img_rec and old_aud_rec
        pending_mid = pending_rec.media[0].media_id
        old_img_mid = old_img_rec.media[0].media_id
        old_aud_mid = old_aud_rec.media[0].media_id

        # 2. 固定媒体：贴纸、手机头像、活跃会话检查点中的图片
        sticker = await store.stickers.save_image(MediaAsset(img_sticker, "image/png"), tag="常驻")
        phone = store.phone("phone-1")
        await phone.pair("dev-1", "MyPhone", "hash-token-1")
        avatar_mid = await phone.put_media("dev-1", img_avatar, "image/png")
        await phone.set_avatar(avatar_mid)
        avatar_rec = await phone.avatar()
        assert avatar_rec is not None and avatar_rec["media_id"] == avatar_mid
        # 另外上传一份非头像手机附件，验证过期后 phone.media() 也优雅返回 None。
        phone_temp_mid = await phone.put_media("dev-1", _png_bytes((200, 10, 10)), "image/png")

        turn = await store.begin_turn("t-1", "foreground", 0, 1, ())
        cp = ConversationCheckpoint(
            ConversationState(
                (
                    Message(
                        MessageRole.USER,
                        (ImageBlock(ImageBytes(img_session, "image/png")),),
                    ),
                    Message.assistant("看到了"),
                ),
                turn_index=1,
                turn_boundaries=(2,),
            ),
            ReminderState(),
        )
        await store.finish_turn(turn, "succeeded", checkpoint_json=encode_checkpoint(cp))

        # 绑定一个行动到已完成的 old_img，以验证 human_feedback.media 过期后优雅返回 None。
        await store.begin_action(
            "act-media", catalog_version="c1", source="pass", input_id=adm_img.input_id
        )
        await store.finish_action(
            "act-media", state="completed", result_json=None, output="", error=None
        )
        assert await store.human_feedback.media("act-media", old_img_mid) == (img_old, "image/png")

        # 核验磁盘落盘路径 <db_dir>/media/<sha[:2]>/<sha256>.<ext> 且表内 content 为 NULL。
        old_img_file = tmp_path / "media" / old_img_mid[:2] / f"{old_img_mid}.png"
        old_aud_file = tmp_path / "media" / old_aud_mid[:2] / f"{old_aud_mid}.wav"
        assert old_img_file.is_file() and old_aud_file.is_file()
        with sqlite3.connect(path) as conn:
            assert conn.execute(
                "SELECT content FROM media WHERE media_id=?", (old_img_mid,)
            ).fetchone() == (None,)

        # 3. 模拟 4 天后维护（audio 3 天过期，图片 14 天未过期）：语音应被删，图片保留。
        future_4d = time.time() + 4 * 86400.0
        report_4d = await store.run_maintenance(StorageRetentionPolicy(), now=future_4d)
        assert report_4d.deleted_media_files == 1
        assert not old_aud_file.exists()
        assert await store.get_media(old_aud_mid) is None
        assert await store.get_media(old_img_mid) == img_old

        # 4. 模拟 20 天后维护：旧临时图片与手机旧附件过期被删，但贴纸/头像/活跃会话/待办完好！
        future_20d = time.time() + 20 * 86400.0
        report_20d = await store.run_maintenance(StorageRetentionPolicy(), now=future_20d)
        assert report_20d.deleted_media_files == 2
        assert not old_img_file.exists()
        assert await store.get_media(old_img_mid) is None
        # human_feedback.media 与 phone.media 面对已过期外部媒体优雅返回 None 而非崩溃！
        assert await store.human_feedback.media("act-media", old_img_mid) is None
        assert await phone.media("dev-1", phone_temp_mid) is None

        # 受保护与固定媒体全数幸存
        assert await store.get_media(sticker.media_id) == img_sticker
        assert await store.get_media(avatar_mid) == img_avatar
        assert await store.get_media(pending_mid) == img_pending
        restored_session = await store.get_session("foreground")
        assert restored_session.checkpoint_json is not None
    finally:
        await store.close()


def test_media_in_memory_fallback() -> None:
    """纯 :memory: 数据库没有磁盘目录时自动安全回退到 BLOB 列存储与读取。"""
    conn = sqlite3.connect(":memory:")
    try:
        schema.initialize(conn)
        raw = b"in-memory-payload"
        mid = media_storage.put_media(conn, raw, media_type="image/png")
        assert media_storage.read_media(conn, mid) == raw
        assert media_storage.media_disk_bytes(conn) == len(raw)
    finally:
        conn.close()


async def test_no_duplication_on_admit_and_late_call_receipt_bridging(tmp_path: Path) -> None:
    """常规输入与首次调用回执不复制到 evidence_items；仅迟到修订 (revision > 1) 入表并桥接前台。"""
    path = tmp_path / "engine.sqlite3"
    store = await Store.open(path)
    try:
        adm = await store.admit(_submission("evt-no-dup", text="不复制原文"))
        await store.begin_action(
            "act-1", catalog_version="c1", source="await me.send()", input_id=adm.input_id
        )
        await store.begin_call(
            "call-1",
            action_id="act-1",
            sequence=0,
            path="me.send",
            target_id="qq-1",
            arguments_json='{"text":"hi"}',
        )
        await store.mark_call_started("call-1")
        await store.record_call_result(
            "call-1", state="unknown", result_json=None, error_type="Timeout", error="等待回执"
        )
        await store.finish_action(
            "act-1", state="completed", result_json=None, output="", error=None
        )

        # 首次回执 (revision=1) 桥接后不向 evidence_items 写冗余副本，但 get_evidence 仍可即时合成。
        first_bridge = await store.feedback.bridge(now=time.time())
        assert first_bridge.changed and not first_bridge.foreground_ids
        with sqlite3.connect(path) as conn:
            assert conn.execute("SELECT count(*) FROM evidence_items").fetchone() == (0,)
        synthesized_input = await store.evidence.get_evidence(adm.input_id)
        synthesized_call = await store.evidence.get_evidence("call:call-1:1")
        assert synthesized_input is not None and synthesized_input.text == "不复制原文"
        assert synthesized_call is not None and '"state":"unknown"' in synthesized_call.text

        # 迟到确认 (revision=2) 属于延迟到达的新事实，桥接后写入 evidence_items 并通知前台。
        await store.record_call_result(
            "call-1",
            state="confirmed",
            result_json='{"msg_id":42}',
            error_type=None,
            error=None,
        )
        late_bridge = await store.feedback.bridge(now=time.time())
        assert late_bridge.changed and len(late_bridge.foreground_ids) == 1
        with sqlite3.connect(path) as conn:
            assert conn.execute(
                "SELECT evidence_id FROM evidence_items WHERE kind='call_receipt'"
            ).fetchall() == [("call:call-1:2",)]
    finally:
        await store.close()


async def test_readonly_action_timeline_list_and_detail_queries(tmp_path: Path) -> None:
    """WebUI 时间线只读查询无需旧评审表即可分页展示触发刺激、Python 源码、stdout 与回执历史。"""
    store = await Store.open(tmp_path / "engine.sqlite3")
    try:
        in1 = await store.admit(_submission("s-1", text="第一条触发刺激", wake=True))
        in2 = await store.admit(_submission("s-2", text="第二条触发刺激", wake=True))
        turn = await store.begin_turn("turn-1", "foreground", 0, 1, (in1.input_id, in2.input_id))
        for idx in range(3):
            act_id = f"act-{idx}"
            await store.begin_action(
                act_id,
                catalog_version="cat-1",
                source=f"print('step {idx}')",
                input_id=in1.input_id,
            )
            await store.begin_call(
                f"call-{idx}",
                action_id=act_id,
                sequence=0,
                path="me.console.say",
                target_id="console",
                arguments_json='{"text":"hi"}',
            )
            await store.mark_call_started(f"call-{idx}")
            await store.record_call_result(
                f"call-{idx}",
                state="confirmed",
                result_json='{"ok":true}',
                error_type=None,
                error=None,
            )
            await store.finish_action(
                act_id,
                state="completed",
                result_json='{"done":true}',
                output=f"out-{idx}",
                error=None,
            )
        await store.finish_turn(turn, "cancelled", error_json='{"error_type":"Cancelled"}')

        page1 = await store.list_actions(limit=2)
        assert page1["has_more"] is True
        items1 = page1["items"]
        assert isinstance(items1, list) and len(items1) == 2
        next_before = page1["next_before"]
        assert isinstance(next_before, str)

        page2 = await store.list_actions(before=next_before, limit=2)
        assert page2["has_more"] is False
        items2 = page2["items"]
        assert isinstance(items2, list) and len(items2) == 1

        detail = await store.get_action_detail("act-2")
        assert detail is not None
        assert detail["source"] == "print('step 2')"
        assert detail["output"] == "out-2"
        triggers = detail["triggers"]
        assert isinstance(triggers, list) and len(triggers) == 2
        calls = detail["calls"]
        assert isinstance(calls, list) and len(calls) == 1
        assert await store.get_action_detail("missing") is None
    finally:
        await store.close()


async def test_online_maintenance_stats_vacuum_and_cli_commands(tmp_path: Path) -> None:
    """验证 run_maintenance、storage_stats、vacuum、integrity_check 以及 5 个离线 CLI 维护命令。"""
    db_path = tmp_path / "engine.sqlite3"
    store = await Store.open(db_path)
    try:
        # 制造可清理的调试载荷与旧记录，并提交一条人工审查记录确认其免于被 TTL 误删。
        await store.begin_action("act-hf", catalog_version="c1", source="pass")
        await store.finish_action(
            "act-hf", state="completed", result_json=None, output="", error=None
        )
        detail = await store.human_feedback.detail("act-hf")
        assert detail is not None and isinstance(detail["revision"], str)
        await store.human_feedback.submit(
            "hf-1", "act-hf", detail["revision"], HumanFeedback(rating="good", comment="很棒")
        )

        for idx in range(5):
            rid = f"req-{idx}"
            await store.begin_request(
                RequestEvidence(
                    rid,
                    RequestScope("foreground", f"turn-{idx}"),
                    "generation",
                    "openai/test",
                    encode({"payload": {"messages": [{"role": "user", "content": "Z" * 10_000}]}}),
                    "compiler",
                    1,
                    10,
                    20,
                )
            )
            st = AttemptStart(rid, f"{rid}:1", 1, 100.0)
            await store.begin_attempt(st)
            await store.finish_attempt(
                AttemptEvidence(
                    st,
                    "succeeded",
                    encode(
                        ModelResponse(
                            Message.assistant("A" * 5000),
                            usage=TokenUsage(input_tokens=50, output_tokens=20),
                        )
                    ),
                    None,
                    "[]",
                    "[]",
                    True,
                    0,
                )
            )
            await store.finish_request(rid, "succeeded")

        assert await store.integrity_check() == {"quick_check": "ok", "foreign_key_check": "ok"}
        stats = await store.storage_stats()
        assert isinstance(stats["db_bytes"], int) and stats["db_bytes"] > 0
        assert isinstance(stats["table_counts"], dict)
        assert isinstance(stats["top_tables"], list)

        # 超过 48h 后维护：调试载荷被清空，人工评价受 human_feedback_links 保护不丢失。
        report = await store.run_maintenance(
            StorageRetentionPolicy(debug_trace_ttl_hours=1, evidence_ttl_hours=1),
            now=time.time() + 7200.0,
            optimize=True,
        )
        assert report.deleted_debug_traces == 5
        assert await store.evidence.get_evidence("human-feedback:hf-1", version=1) is not None

        vac = await store.vacuum()
        assert vac["quick_check"] == "ok" and vac["foreign_key_check"] == "ok"
    finally:
        await store.close()

    # 离线 CLI 维护入口（db-check / db-stats / db-clean / db-vacuum / db-migrate）
    assert maintenance_cli.maintain(tmp_path, "db-check") == {
        "quick_check": "ok",
        "foreign_key_check": "ok",
    }
    cli_stats = maintenance_cli.maintain(tmp_path, "db-stats")
    assert cli_stats["journal_mode"] == "wal" and cli_stats["auto_vacuum"] == 2
    cli_clean = maintenance_cli.maintain(tmp_path, "db-clean")
    assert isinstance(cli_clean["maintenance"], dict)
    cli_vac = maintenance_cli.maintain(tmp_path, "db-vacuum")
    assert isinstance(cli_vac["vacuum"], dict)
    cli_mig = maintenance_cli.maintain(tmp_path, "db-migrate")
    assert cli_mig["migrated"] is False and cli_mig["format_version"] == 20


async def test_storage_error_preserves_original_sqlite_error_message(tmp_path: Path) -> None:
    """遵守 AGENTS.md 2.1：SQLite 原始错误消息必须保留在 StorageError 文本中，禁止黑盒抹除。"""
    path = tmp_path / "engine.sqlite3"
    store = await Store.open(path)
    try:
        with sqlite3.connect(path) as conn:
            conn.execute(
                "CREATE TRIGGER fail_msg BEFORE INSERT ON inputs "
                "BEGIN SELECT RAISE(ABORT, 'disk_quota_exceeded_detail_42'); END"
            )
        with pytest.raises(StorageError) as exc:
            await store.admit(_submission("trigger-err"))
        assert "disk_quota_exceeded_detail_42" in str(exc.value)
        assert isinstance(exc.value.__cause__, sqlite3.Error)
    finally:
        await store.close()


def test_storage_retention_policy_validation() -> None:
    """StorageRetentionPolicy 暴露 10 个精确人类单位字段并拒绝负数与布尔值。"""
    default = StorageRetentionPolicy()
    assert (
        default.history_retention_days,
        default.evidence_ttl_hours,
        default.evidence_max_mb,
        default.media_retention_days,
        default.audio_retention_days,
        default.media_max_mb,
        default.debug_trace_max_count,
        default.debug_trace_max_mb,
        default.debug_trace_ttl_hours,
        default.maintenance_interval_minutes,
    ) == (60, 24, 32, 14, 3, 512, 100, 32, 48, 15)
    with pytest.raises(ValueError):
        StorageRetentionPolicy(media_retention_days=-1)
    with pytest.raises(ValueError):
        StorageRetentionPolicy(debug_trace_max_count=True)
