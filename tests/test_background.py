"""真实 Store 与 SubjectService 核验前台可靠反馈桥接（迟到回执、活动反馈、计划与人工评价）。

模型替身只在关闭边界场景阻止意外调用，不依赖已移除的后台反思/自动行为评审循环。
"""

from __future__ import annotations

import asyncio
import sqlite3
import threading
import time
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

import pytest
from purrcept_core.models import ModelEventSink, ModelRequest, ModelResponse

import purrcept_engine.domain.subject.feedback_models as subject_feedback_models
from purrcept_engine.app.config import RetrySettings
from purrcept_engine.domain.activities.models import ActivityFeedback, ActivityRecord
from purrcept_engine.domain.context.capacity import GenerationCapacity, check_capacity
from purrcept_engine.domain.context.materials import media_blocks
from purrcept_engine.domain.evidence.models import EvidenceSnapshot, WakeupPlan
from purrcept_engine.domain.execution.catalog import Catalog, ObjectDeclaration
from purrcept_engine.domain.execution.models import ActionRecord
from purrcept_engine.domain.inputs.models import (
    InputContext,
    InputSource,
    InputSubmission,
    MediaAsset,
    MediaReference,
)
from purrcept_engine.domain.model_requests.service import RequestBudget
from purrcept_engine.domain.subject.human_feedback import HumanFeedback
from purrcept_engine.domain.subject.service import SubjectService
from purrcept_engine.domain.subject.session import DynamicState
from purrcept_engine.domain.subject.settings import CoordinatorSettings, SubjectModel
from purrcept_engine.errors import StorageError
from purrcept_engine.infrastructure.models.compiler import compile_materials
from purrcept_engine.infrastructure.sqlite import feedback as feedback_sql
from purrcept_engine.infrastructure.sqlite.rows import AdmitInput
from purrcept_engine.infrastructure.sqlite.store import Store
from purrcept_engine.values import JsonObject, decode_object


@pytest.fixture
async def store(tmp_path: Path) -> AsyncIterator[Store]:
    database = await Store.open(tmp_path / "state.sqlite3")
    try:
        yield database
    finally:
        await database.close()


async def _source(store: Store, identity: str, text: str = "真实来源") -> None:
    await store.evidence.put_evidence(
        EvidenceSnapshot(
            evidence_id=identity,
            version=1,
            kind="external",
            text=text,
            source_json='{"adapter":"local"}',
            occurred_at=time.time(),
        )
    )


async def _admit(store: Store, identity: str, *, media: tuple[MediaAsset, ...] = ()) -> str:
    now = datetime.now(UTC)
    result = await store.admit(
        InputSubmission(
            InputSource("test", "account", "conversation", "text", identity),
            "实际输入",
            now,
            now,
            media=media,
            context=InputContext(minimum_wake=True),
        )
    )
    return result.input_id


async def _call(store: Store, identity: str = "call", *, input_id: str | None = None) -> None:
    await store.begin_action(
        f"action:{identity}", catalog_version="catalog", source="return None", input_id=input_id
    )
    await store.begin_call(
        identity,
        action_id=f"action:{identity}",
        sequence=0,
        path="me.console.say",
        target_id="console",
        arguments_json='{"text":"x"}',
    )
    await store.mark_call_started(identity)


async def _result(
    store: Store,
    identity: str,
    state: Literal["unknown", "confirmed", "failed"],
    *,
    media: tuple[MediaReference, ...] = (),
) -> None:
    await store.record_call_result(
        identity,
        state=state,
        result_json='{"receipt":"actual"}' if state == "confirmed" else None,
        error_type="Uncertain" if state == "unknown" else None,
        error="尚待核对" if state == "unknown" else None,
        media=media,
    )


async def test_first_receipt_clears_pending_and_late_version_wakes_foreground_once(
    tmp_path: Path,
) -> None:
    path = tmp_path / "state.sqlite3"
    store = await Store.open(path)
    try:
        await _call(store)
        await _result(store, "call", "unknown")
        first = await store.feedback.bridge(now=time.time())
        assert first.foreground_ids == () and first.changed
        assert await store.pending_call_receipts() == ()
        with sqlite3.connect(path) as conn:
            assert conn.execute(
                "SELECT count(*) FROM evidence_items WHERE evidence_id='call:call:1'"
            ).fetchone() == (0,)

        await _result(store, "call", "confirmed")
        second = await store.feedback.bridge(now=time.time())
        assert len(second.foreground_ids) == 1
        wake = await store.get_input(second.foreground_ids[0])
        assert wake is not None and wake.context.minimum_wake and '"state":"confirmed"' in wake.text
        assert (await store.feedback.bridge(now=time.time())).foreground_ids == ()
        late_snapshot = await store.evidence.get_evidence("call:call:2")
        assert late_snapshot is not None and '"state":"confirmed"' in late_snapshot.text
    finally:
        await store.close()


async def test_human_review_delivers_directly_to_foreground_inbox(store: Store) -> None:
    """人工审查评价保存后由反馈桥接直接送入主脑前台收件箱。"""
    await _call(store)
    await _result(store, "call", "confirmed")
    await store.finish_action(
        "action:call", state="completed", result_json=None, output="", error=None
    )
    detail = await store.human_feedback.detail("action:call")
    assert detail is not None and isinstance(detail["revision"], str)
    await store.human_feedback.submit(
        "review-to-foreground",
        "action:call",
        detail["revision"],
        HumanFeedback(rating="bad", comment="对方说正在忙，先等待回应，不要连续发送。"),
    )
    bridged = await store.feedback.bridge(now=time.time())
    assert len(bridged.foreground_ids) == 1 and not bridged.blocked
    delivered = await store.get_input(bridged.foreground_ids[0])
    assert delivered is not None and delivered.source.event_kind == "human_feedback"
    assert delivered.context.minimum_wake
    payload = decode_object(delivered.text.encode("utf-8"))
    assert payload["rating"] == "bad"
    assert payload["comment"] == "对方说正在忙，先等待回应，不要连续发送。"
    assert (await store.feedback.bridge(now=time.time())).foreground_ids == ()


async def test_receipt_media_is_real_same_blob_for_evidence_and_foreground(store: Store) -> None:
    input_id = await _admit(store, "media", media=(MediaAsset(b"actual-pixels", "image/png"),))
    original = await store.get_input(input_id)
    assert original is not None
    await _call(store, input_id=input_id)
    await _result(store, "call", "unknown")
    await store.feedback.bridge(now=time.time())
    await _result(store, "call", "confirmed", media=original.media)
    result = await store.feedback.bridge(now=time.time())
    wake = await store.get_input(result.foreground_ids[0])
    snapshot = await store.evidence.get_evidence("call:call:2")
    assert wake is not None and snapshot is not None
    assert wake.media == original.media == snapshot.media
    assert await store.get_media(wake.media[0].media_id) == b"actual-pixels"


async def test_due_plan_wakes_foreground_once_without_resolving_plan(store: Store) -> None:
    await _source(store, "source")
    plan = WakeupPlan(id="plan", due=time.time() + 0.01, reason="独立后续约定", evidence="source")
    await store.evidence.plan_wakeup(plan)
    assert await store.feedback.next_plan_at() == plan.due
    assert not (await store.feedback.bridge(now=plan.due - 1)).foreground_ids
    actual = await store.feedback.bridge(now=plan.due)
    assert len(actual.foreground_ids) == 1
    assert await store.feedback.next_plan_at() is None
    assert await store.evidence.pending_plans() == (plan,)
    assert not (await store.feedback.bridge(now=plan.due + 100)).foreground_ids


async def test_empty_bridge_is_readonly(store: Store) -> None:
    revision = store.change_revision
    result = await store.feedback.bridge(now=time.time())
    assert not result.changed and not result.blocked and result.foreground_ids == ()
    assert store.change_revision == revision


async def test_atomic_outbox_survives_input_capacity_and_reopen(tmp_path: Path) -> None:
    path = tmp_path / "state.sqlite3"
    store = await Store.open(path, max_inputs=1)
    try:
        occupied = await _admit(store, "occupied")
        await _call(store)
        await _result(store, "call", "unknown")
        await store.feedback.bridge(now=time.time())
        await _result(store, "call", "confirmed")
        blocked = await store.feedback.bridge(now=time.time())
        assert blocked.blocked and blocked.foreground_ids == ()
        assert await store.pending_call_receipts() == ()
        assert await store.evidence.get_evidence("call:call:2") is not None
    finally:
        await store.close()

    reopened = await Store.open(path, max_inputs=1)
    try:
        await reopened.complete_input(occupied)
        recovered = await reopened.feedback.bridge(now=time.time())
        assert len(recovered.foreground_ids) == 1 and not recovered.blocked
        assert not (await reopened.feedback.bridge(now=time.time())).changed
    finally:
        await reopened.close()

    with sqlite3.connect(path) as connection:
        row = connection.execute(
            "SELECT input_id FROM feedback_deliveries WHERE kind='late_call'"
        ).fetchone()
        assert row is not None and row[0] == recovered.foreground_ids[0]


async def test_activity_feedback_transfers_to_durable_foreground_outbox(tmp_path: Path) -> None:
    path = tmp_path / "state.sqlite3"
    store = await Store.open(path, max_inputs=1)
    try:
        occupied = await _admit(store, "occupied")
        now = time.time()
        record = ActivityRecord(
            activity_id="activity",
            definition="local",
            goal="实际目标",
            state="paused",
            version=1,
            run_generation=0,
            granted_seconds=10,
            used_seconds=0,
            checkpoint_at=None,
            clock_running=False,
            timing_incomplete=False,
            needs_reconciliation=False,
            last_command_id="command",
            work_json="{}",
            progress_json=None,
            created_at=now,
            updated_at=now,
        )
        feedback = ActivityFeedback(
            "feedback",
            "activity",
            None,
            0,
            1,
            "needs_decision",
            '{"problem":"实际需要选择"}',
            now,
            True,
        )
        await store.commit_activity(record, expected_version=None, feedback=feedback)
        assert await store.pending_activity_feedback() == (feedback,)
        result = await store.feedback.bridge(now=now)
        assert result.blocked and not result.foreground_ids
        assert await store.pending_activity_feedback() == ()
        await store.complete_input(occupied)
        actual = await store.feedback.bridge(now=now)
        assert len(actual.foreground_ids) == 1
        delivered = await store.get_input(actual.foreground_ids[0])
        assert delivered is not None and "实际需要选择" in delivered.text
    finally:
        await store.close()

    with sqlite3.connect(path) as connection:
        assert connection.execute("SELECT count(*) FROM activity_feedback").fetchone() == (1,)
        assert connection.execute(
            "SELECT input_id FROM feedback_deliveries WHERE kind='activity'"
        ).fetchone() == (actual.foreground_ids[0],)


async def test_feedback_sql_failure_retains_original_receipt_and_stops_new_writes(
    tmp_path: Path,
) -> None:
    path = tmp_path / "state.sqlite3"
    store = await Store.open(path)
    try:
        await _call(store)
        await _result(store, "call", "unknown")
        await store.feedback.bridge(now=time.time())
        await _result(store, "call", "confirmed")
        with sqlite3.connect(path) as sample:
            sample.execute(
                "CREATE TRIGGER feedback_fault BEFORE INSERT ON evidence_items "
                "WHEN NEW.kind='call_receipt' "
                "BEGIN SELECT RAISE(ABORT,'sample bridge failure'); END"
            )
        with pytest.raises(StorageError):
            await store.feedback.bridge(now=time.time())
        pending = await store.pending_call_receipts()
        assert len(pending) == 1 and pending[0].state == "confirmed"
        with pytest.raises(StorageError):
            await store.begin_action("blocked", catalog_version="catalog", source="return None")
    finally:
        await store.close()

    with sqlite3.connect(path) as sample:
        assert sample.execute(
            "SELECT count(*) FROM evidence_items WHERE evidence_id='call:call:2'"
        ).fetchone() == (0,)
        assert sample.execute("SELECT count(*) FROM feedback_deliveries").fetchone() == (0,)
        assert sample.execute("SELECT count(*) FROM pending_call_receipts").fetchone() == (1,)


async def test_close_holds_cancelled_feedback_commit_until_real_database_return(
    store: Store,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _UnusedBackend:
        async def generate(
            self, request: ModelRequest, *, model: str, emit: ModelEventSink | None = None
        ) -> ModelResponse:
            del request, model, emit
            raise AssertionError("本场景只测试反馈关闭等待，不应发起模型请求。")

    async def _refresh(budget: RequestBudget) -> DynamicState:
        return DynamicState(f"used={budget.used}")

    async def _bg() -> JsonObject:
        return {}

    async def _execute(
        source: str,
        *,
        input_id: str | None,
        can_start: Callable[[], bool],
        presented_call_ids: frozenset[str],
    ) -> ActionRecord:
        del source, input_id, can_start, presented_call_ids
        raise AssertionError("本场景不应执行行动。")

    await _call(store)
    await _result(store, "call", "unknown")
    await store.feedback.bridge(now=time.time())
    await _result(store, "call", "confirmed")

    entered, release = threading.Event(), threading.Event()
    original = feedback_sql.bridge

    def blocked(
        connection: sqlite3.Connection,
        admit: AdmitInput,
        work: subject_feedback_models.FeedbackWork,
        *,
        now: float,
        limit: int = 16,
    ) -> subject_feedback_models.FeedbackBridge:
        entered.set()
        if not release.wait(3):
            raise TimeoutError("测试没有释放数据库交接。")
        return original(connection, admit, work, now=now, limit=limit)

    monkeypatch.setattr(feedback_sql, "bridge", blocked)
    service = SubjectService(
        store,
        store.evidence,
        Catalog((ObjectDeclaration("me", "me", "主体"),), ()),
        subject=SubjectModel(
            _UnusedBackend(),
            "openai/test",
            1000,
            lambda payload: check_capacity(payload, GenerationCapacity(200_000, 1000)),
            RetrySettings(),
            compiler=compile_materials,
        ),
        attention=None,
        settings=CoordinatorSettings(4096, coalesce_seconds=60.0),
        instructions=(),
        execute=_execute,
        media=lambda references: media_blocks(store, references),
        refresh=_refresh,
        attention_context=_bg,
        can_start=lambda: None,
        feedback=store.feedback,
    )
    await service.start()
    try:
        assert await asyncio.to_thread(entered.wait, 3)
        closing = asyncio.create_task(service.close())
        await asyncio.sleep(0.02)
        assert not closing.done() and service.pending_resources > 0
    finally:
        release.set()
    await closing
    assert service.pending_resources == 0
    assert await store.pending_call_receipts() == ()
    assert await store.evidence.get_evidence("call:call:2") is not None


@pytest.mark.parametrize("limit", [0, -1, False, True])
async def test_feedback_public_scan_limit_rejects_invalid_values(store: Store, limit: int) -> None:
    revision = store.change_revision
    with pytest.raises(ValueError, match="正整数"):
        await store.feedback.bridge(now=time.time(), limit=limit)
    assert store.change_revision == revision
