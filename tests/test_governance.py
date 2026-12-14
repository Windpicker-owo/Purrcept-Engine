"""用真实临时库验证 SQLite v19 保留治理、模型用量遥测、外部媒体回收与无行动轮次人工评价。"""

from __future__ import annotations

import base64
import io
import sqlite3
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image
from purrcept_core.models import Message, ModelResponse, TokenUsage

from purrcept_engine.domain.context.capacity import UsageAnchor
from purrcept_engine.domain.model_requests.models import (
    AttemptEvidence,
    AttemptStart,
    RequestEvidence,
    RequestScope,
)
from purrcept_engine.domain.subject.human_feedback import HumanFeedback
from purrcept_engine.errors import StorageError
from purrcept_engine.infrastructure.sqlite import model_requests as model_storage
from purrcept_engine.infrastructure.sqlite import projections
from purrcept_engine.infrastructure.sqlite.maintenance import StorageRetentionPolicy
from purrcept_engine.infrastructure.sqlite.maintenance_cli import maintain
from purrcept_engine.infrastructure.sqlite.store import Store
from purrcept_engine.serialization import encode


async def _request(
    store: Store,
    identity: str = "request",
    scope: str = "foreground",
    *,
    model: str = "test",
    usage: TokenUsage | None = None,
) -> tuple[RequestEvidence, AttemptEvidence]:
    """写入一项有完整模型材料、响应与已提交终态的合成调用。"""
    request = RequestEvidence(
        identity,
        RequestScope(scope, identity),
        "generation",
        model,
        '{"payload":{"messages":[{"role":"user","content":"' + "x" * 2048 + '"}]}}',
        "compiler",
        1,
        10,
        10,
    )
    await store.begin_request(request)
    start = AttemptStart(identity, identity + ":attempt", 1, time.monotonic() + 10)
    await store.begin_attempt(start)
    result = AttemptEvidence(
        start,
        "succeeded",
        encode(ModelResponse(Message.assistant("ok"), usage=usage)),
        None,
        "[]",
        "[]",
        True,
        0,
    )
    await store.finish_attempt(result)
    await store.finish_request(identity, "succeeded")
    return request, result


async def test_trimmed_debug_traces_keep_digest_identity_usage_and_business_records(
    tmp_path: Path,
) -> None:
    path = tmp_path / "engine.sqlite3"
    store = await Store.open(path)
    try:
        request, result = await _request(store)
        policy = StorageRetentionPolicy(
            debug_trace_max_count=0, debug_trace_max_mb=0, debug_trace_ttl_hours=0
        )
        report = await store.run_maintenance(policy, now=time.time() + 10)
        assert report.deleted_debug_traces == 1
        record = await store.get_request(request.request_id)
        assert record is not None and record.request.materials_json is None
        assert record.materials_status is not None and not record.materials_status.available
        assert record.materials_status.reason == "expired"
        attempt = record.attempts[0].result
        assert attempt is not None and attempt.response_json is None
        assert attempt.state == "succeeded" and attempt.body_status is not None
        await store.begin_request(request)
        await store.finish_attempt(result)
        with pytest.raises(StorageError):
            await store.begin_request(replace(request, materials_json='{"payload":{}}'))
    finally:
        await store.close()
    summary = maintain(tmp_path, "db-stats")
    assert summary["quick_check"] == "ok" and summary["db_bytes"] is not None
    maintain(tmp_path, "db-vacuum")


async def test_usage_anchor_survives_without_pinning_debug_traces(tmp_path: Path) -> None:
    """容量锚点只依赖永久指纹，引用成功请求不会永久保留压缩调试载荷。"""
    store = await Store.open(tmp_path / "engine.sqlite3")
    try:
        request, _ = await _request(store)
        anchor = UsageAnchor(request.request_id, "compiler", "a" * 64, "messages", ("b" * 64,), 42)
        await store.put_usage_anchor("foreground", anchor)

        policy = StorageRetentionPolicy(
            debug_trace_max_count=0, debug_trace_max_mb=0, debug_trace_ttl_hours=0
        )
        report = await store.run_maintenance(policy, now=time.time() + 10)
        assert report.deleted_debug_traces == 1
        assert await store.get_usage_anchor("foreground") == anchor
        record = await store.get_request(request.request_id)
        assert record is not None and record.request.materials_json is None
    finally:
        await store.close()


async def test_model_usage_uses_weighted_totals_after_trace_trim(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """按开始时间筛选持久用量，缺失回执仍计尝试，命中率由输入 token 加权。"""
    clock = [1_800_000_000.0]
    monkeypatch.setattr(model_storage, "time", SimpleNamespace(time=lambda: clock[0]))
    store = await Store.open(tmp_path / "usage.sqlite3")
    try:
        await _request(store, "old", model="small", usage=TokenUsage(10, 2, cached_input_tokens=10))
        clock[0] += 10
        await _request(
            store,
            "recent",
            "attention",
            model="large",
            usage=TokenUsage(90, 18, cache_write_input_tokens=30, reasoning_tokens=7),
        )
        await _request(store, "no-usage", model="large")
        policy = StorageRetentionPolicy(
            debug_trace_max_count=0, debug_trace_max_mb=0, debug_trace_ttl_hours=0
        )
        await store.run_maintenance(policy, now=clock[0] + 10)
        record = await store.get_request("old")
        assert record is not None
        attempt = record.attempts[0].result
        assert attempt is not None and attempt.response_json is None

        usage = await store.model_usage_statistics(since=0)
        assert usage["total"] == {
            "attempts": 3,
            "reported_attempts": 2,
            "input_tokens": 100,
            "output_tokens": 20,
            "total_tokens": 120,
            "cached_input_tokens": 10,
            "cache_write_input_tokens": 30,
            "reasoning_tokens": 7,
            "cache_hit_rate": 0.1,
        }
        models = usage["models"]
        assert isinstance(models, list) and len(models) == 2
        large, small = models
        assert isinstance(large, dict) and large["model"] == "large"
        assert (large["attempts"], large["reported_attempts"], large["cache_hit_rate"]) == (2, 1, 0)
        assert isinstance(small, dict) and small["model"] == "small"
        assert small["cache_hit_rate"] == 1.0

        recent = await store.model_usage_statistics(since=clock[0])
        assert recent["models"] == [large]
        empty = await store.model_usage_statistics(since=clock[0] + 1)
        assert empty["models"] == []
        assert isinstance(empty["total"], dict) and empty["total"]["cache_hit_rate"] is None
    finally:
        await store.close()


async def test_model_usage_projects_latency_percentiles_series_and_scopes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """遥测投影在保持 total/models 兼容的同时输出延迟分位、时序分桶、重试与认知作用域。"""
    clock = [1_800_010_000.0]
    monkeypatch.setattr(model_storage, "time", SimpleNamespace(time=lambda: clock[0]))
    store = await Store.open(tmp_path / "telemetry.sqlite3")
    try:
        req1 = RequestEvidence(
            "req-fg",
            RequestScope("foreground", "t1"),
            "generation",
            "openai/gpt-4.1",
            '{"payload":{}}',
            "compiler",
            2,
            30,
            60,
        )
        await store.begin_request(req1)
        start_1a = AttemptStart("req-fg", "att-fg-1", 1, 10.0)
        await store.begin_attempt(start_1a)
        clock[0] += 0.4
        await store.finish_attempt(
            AttemptEvidence(start_1a, "timed_out", None, None, None, "[]", True, 0, 1.0)
        )
        clock[0] += 0.2
        start_1b = AttemptStart("req-fg", "att-fg-2", 2, 20.0)
        await store.begin_attempt(start_1b)
        clock[0] += 1.2
        await store.finish_attempt(
            AttemptEvidence(
                start_1b,
                "succeeded",
                encode(
                    ModelResponse(
                        Message.assistant("ok"),
                        usage=TokenUsage(200, 60, cached_input_tokens=150, reasoning_tokens=12),
                    )
                ),
                None,
                "[]",
                "[]",
                True,
                0,
            )
        )
        await store.finish_request("req-fg", "succeeded")

        clock[0] += 3600.0
        req2 = RequestEvidence(
            "req-att",
            RequestScope("attention", "t2"),
            "decision",
            "openai/gpt-4.1-mini",
            '{"payload":{}}',
            "compiler",
            1,
            10,
            20,
        )
        await store.begin_request(req2)
        start_2 = AttemptStart("req-att", "att-2", 1, 30.0)
        await store.begin_attempt(start_2)
        clock[0] += 0.2
        await store.finish_attempt(
            AttemptEvidence(
                start_2,
                "succeeded",
                encode(
                    ModelResponse(
                        Message.assistant('{"decision":"ignore"}'),
                        usage=TokenUsage(50, 10, cached_input_tokens=0),
                    )
                ),
                None,
                "[]",
                "[]",
                True,
                0,
            )
        )
        await store.finish_request("req-att", "succeeded")

        usage = await store.model_usage_statistics(since=clock[0] - 86400)
        overview = usage["overview"]
        assert isinstance(overview, dict)
        assert overview["requests"] == 2
        assert overview["succeeded_attempts"] == 2
        assert overview["failed_attempts"] == 1
        assert overview["timed_out_attempts"] == 1
        assert overview["retry_attempts"] == 1
        assert overview["avg_latency_ms"] == 600.0
        assert overview["p50_latency_ms"] == 400.0
        assert overview["p95_latency_ms"] == 1120.0
        assert overview["max_latency_ms"] == 1200.0
        assert overview["avg_tokens_per_second"] == 50.0

        scopes = usage["scopes"]
        assert isinstance(scopes, list) and [s["scope"] for s in scopes if isinstance(s, dict)] == [
            "foreground",
            "attention",
        ]
        series = usage["series"]
        assert isinstance(series, list) and len(series) == 24
        assert (
            sum(
                b["total_tokens"]
                for b in series
                if isinstance(b, dict) and isinstance(b["total_tokens"], int)
            )
            == 320
        )
        recent = usage["recent_attempts"]
        assert isinstance(recent, list) and len(recent) == 3
        assert isinstance(recent[0], dict) and recent[0]["attempt_id"] == "att-2"
    finally:
        await store.close()


async def test_running_request_survives_trace_trim(tmp_path: Path) -> None:
    store = await Store.open(tmp_path / "engine.sqlite3")
    try:
        request = RequestEvidence(
            "running",
            RequestScope("foreground", "turn"),
            "generation",
            "test",
            '{"payload":{}}',
            "compiler",
            1,
            10,
            10,
        )
        await store.begin_request(request)
        policy = StorageRetentionPolicy(
            debug_trace_max_count=0, debug_trace_max_mb=0, debug_trace_ttl_hours=0
        )
        report = await store.run_maintenance(policy, now=time.time() + 10)
        assert report.deleted_debug_traces == 0
        actual = await store.get_request("running")
        assert actual is not None and actual.request.materials_json == request.materials_json
    finally:
        await store.close()


async def test_panel_projection_does_not_restore_checkpoint_or_read_media(tmp_path: Path) -> None:
    path = tmp_path / "engine.sqlite3"
    store = await Store.open(path)
    await store.close()
    with sqlite3.connect(path) as connection:
        connection.execute(
            "INSERT INTO subject_sessions(scope, version, checkpoint_json, active_turn) "
            "VALUES('foreground',7,'not-a-checkpoint',NULL)"
        )
        connection.commit()
        trace: list[str] = []
        connection.set_trace_callback(trace.append)
        result = projections.runtime(connection)
        assert "pending_inputs" in result and "recent_actions" in result
        assert not any("checkpoint_json" in sql or "FROM media" in sql for sql in trace)


async def test_normal_reopen_skips_full_database_audits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """v19 启动只核验结构与恢复资格；完整审计由维护命令独立执行。"""
    path = tmp_path / "reopen.sqlite3"
    store = await Store.open(path)
    await store.close()
    original = sqlite3.connect
    trace: list[str] = []

    def traced(database: str | Path, *, uri: bool = False) -> sqlite3.Connection:
        connection = original(database, uri=uri)
        connection.set_trace_callback(trace.append)
        return connection

    monkeypatch.setattr("purrcept_engine.infrastructure.sqlite.queue.sqlite3.connect", traced)
    reopened = await Store.open(path)
    await reopened.close()
    assert trace
    assert not any(
        "quick_check" in statement or "foreign_key_check" in statement for statement in trace
    )


async def test_no_action_turn_can_receive_reliable_human_feedback(tmp_path: Path) -> None:
    store = await Store.open(tmp_path / "engine.sqlite3")
    try:
        turn = await store.begin_turn("omission", "foreground", 0, 1, ())
        await store.finish_turn(turn, "failed", error_json='{"reason":"synthetic"}')
        detail = await store.human_feedback.detail("turn:omission")
        assert detail is not None and detail["action"] is None and detail["actions"] == []
        revision = detail["revision"]
        assert isinstance(revision, str)
        await store.human_feedback.submit(
            "review-omission",
            "turn:omission",
            revision,
            HumanFeedback(rating="bad", comment="应当回应却没有回应。"),
        )
        updated = await store.human_feedback.detail("turn:omission")
        assert updated is not None
        history = updated["feedback"]
        assert isinstance(history, list) and len(history) == 1
    finally:
        await store.close()


async def test_large_request_materials_are_recorded_and_trimmed_cleanly(tmp_path: Path) -> None:
    """带内联图片的大调试材料按原始字节记账，清理后立即释放调试表体积。"""
    with Image.new("RGB", (64, 64), (12, 34, 56)) as image, io.BytesIO() as output:
        image.save(output, format="PNG", compress_level=0)
        image_data = output.getvalue()
    materials = encode(
        {
            "payload": {
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {
                                "type": "image_url",
                                "image_url": {
                                    "url": "data:image/png;base64,"
                                    + base64.b64encode(image_data).decode()
                                },
                            }
                        ],
                    }
                ]
            }
        }
    )
    request = RequestEvidence(
        "media-budget",
        RequestScope("foreground", "synthetic"),
        "generation",
        "test",
        materials,
        "compiler",
        1,
        10,
        10,
    )
    store = await Store.open(tmp_path / "media-budget.sqlite3")
    try:
        await store.begin_request(request)
        await store.finish_request(request.request_id, "cancelled")
        result = await store.get_request(request.request_id)
        assert result is not None and result.materials_status is not None
        assert result.materials_status.original_bytes == len(materials.encode("utf-8"))
        stats_before = await store.storage_stats()
        assert isinstance(stats_before["debug_trace_bytes"], int)
        assert stats_before["debug_trace_bytes"] > 0

        policy = StorageRetentionPolicy(
            debug_trace_max_count=0, debug_trace_max_mb=0, debug_trace_ttl_hours=0
        )
        report = await store.run_maintenance(policy, now=time.time() + 10)
        assert report.deleted_debug_traces == 1
        expired = await store.get_request(request.request_id)
        assert expired is not None and expired.request.materials_json is None
        stats_after = await store.storage_stats()
        assert stats_after["debug_trace_bytes"] == 0
    finally:
        await store.close()
