"""用临时库和可控线程核验 v19 存储热路径的查询计划与排队诊断。"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest
from purrcept_core.models import Message, ModelResponse, TokenUsage

from purrcept_engine.domain.evidence.models import EvidenceSnapshot
from purrcept_engine.domain.model_requests.models import (
    AttemptEvidence,
    AttemptStart,
    RequestEvidence,
    RequestScope,
)
from purrcept_engine.infrastructure.sqlite import model_requests, queue
from purrcept_engine.infrastructure.sqlite.schema import initialize
from purrcept_engine.infrastructure.sqlite.store import Store
from purrcept_engine.serialization import encode


def test_usage_statistics_uses_attempt_time_index(tmp_path: Path) -> None:
    """结构化用量统计直接走 model_attempts_created 索引，不触发全表 JSON 扫描。"""
    with sqlite3.connect(tmp_path / "engine.sqlite3") as connection:
        initialize(connection)
        for number in range(50):
            req_id = f"req-{number}"
            req = RequestEvidence(
                req_id,
                RequestScope("foreground", f"turn-{number}"),
                "generation",
                "openai/test",
                '{"payload":{}}',
                "compiler",
                1,
                10,
                20,
            )
            model_requests.begin_request(connection, req)
            start = AttemptStart(req_id, f"{req_id}:1", 1, 100.0)
            model_requests.begin_attempt(connection, start)
            resp = ModelResponse(
                Message.assistant("ok"),
                usage=TokenUsage(input_tokens=10, output_tokens=5),
            )
            model_requests.finish_attempt(
                connection,
                AttemptEvidence(start, "succeeded", encode(resp), None, "[]", "[]", True, 0),
            )
            model_requests.finish_request(connection, req_id, "succeeded")

        statements: list[str] = []
        connection.set_trace_callback(statements.append)
        stats = model_requests.usage_statistics(connection, since=0.0)
        connection.set_trace_callback(None)
        assert isinstance(stats["total"], dict)
        assert stats["total"]["attempts"] == 50
        query = next(sql for sql in statements if "FROM model_attempts a" in sql)
        plan = connection.execute("EXPLAIN QUERY PLAN " + query).fetchall()
        assert any("model_attempts_created" in row[3] for row in plan)


async def test_storage_diagnostics_separate_queue_wait_from_execution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """真实线程先执行长操作，再处理排队请求；日志只含代码身份和计时。"""
    clock = [0.0]
    monkeypatch.setattr(queue, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    entered, release = threading.Event(), threading.Event()
    executor = queue.SqliteExecutor(tmp_path / "engine.sqlite3", 8, 1024)
    await executor.start()
    caplog.set_level(logging.WARNING, logger="purrcept_engine.infrastructure.sqlite.queue")

    def blocked(connection: sqlite3.Connection) -> str:
        entered.set()
        if not release.wait(5):
            raise TimeoutError("synthetic gate")
        return "secret-result"

    first = asyncio.create_task(executor.submit(blocked))
    second: asyncio.Task[int] | None = None
    try:
        assert await asyncio.to_thread(entered.wait, 3)
        second = asyncio.create_task(executor.submit(lambda connection: 1, control=True))
        await asyncio.sleep(0)
        clock[0] = 3.0
        release.set()
        assert await first == "secret-result"
        assert await second == 1
        records = [r for r in caplog.records if r.name.endswith("sqlite.queue")]
        assert len(records) == 2
        assert records[0].__dict__["execution_ms"] == 3000
        assert records[0].__dict__["queue_wait_ms"] == 0
        assert records[1].__dict__["execution_ms"] == 0
        assert records[1].__dict__["queue_wait_ms"] == 3000
        assert records[1].__dict__["queue"] == "control"
        assert records[0].__dict__["operation"] == (
            "test_sqlite_latency."
            "test_storage_diagnostics_separate_queue_wait_from_execution.<locals>.blocked"
        )
        assert "secret-result" not in caplog.text
    finally:
        release.set()
        await first
        if second is not None:
            await second
        await executor.close()


async def test_current_work_locates_originals_without_scanning_historical_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """v19 工作投影直接从 calls/call_results 构造原始引用，不扫描历史 JSON 与媒体表。"""
    measuring = threading.Event()
    instructions = 0
    statements: list[str] = []

    def progress() -> int:
        nonlocal instructions
        if measuring.is_set():
            instructions += 100
        return int(instructions > 40_000)

    def prepare(connection: sqlite3.Connection) -> None:
        initialize(connection)
        for number in range(1000):
            snapshot = EvidenceSnapshot(
                evidence_id=f"historical-{number}",
                version=1,
                kind="document",
                text="unrelated-body" * 50,
                source_json="{}",
                occurred_at=1.0,
            )
            payload = snapshot.model_dump_json()
            connection.execute(
                "INSERT INTO evidence_items VALUES(?,?,?,?,?,1,1.0)",
                (snapshot.evidence_id, 1, "document", payload, len(payload)),
            )
        connection.execute(
            "INSERT INTO subject_sessions(scope, version, checkpoint_json, active_turn) "
            "VALUES('foreground',7,'not-a-checkpoint',NULL)"
        )
        connection.commit()
        connection.set_progress_handler(progress, 100)
        connection.set_trace_callback(
            lambda sql: statements.append(sql) if measuring.is_set() else None
        )

    monkeypatch.setattr(queue, "initialize", prepare)
    path = tmp_path / "engine.sqlite3"
    store = await Store.open(path)
    try:
        await store.begin_action("current", catalog_version="test", source="return None")
        await store.begin_call(
            "current-call",
            action_id="current",
            sequence=0,
            path="me.test.read",
            target_id="test",
            arguments_json="{}",
        )
        await store.mark_call_started("current-call")
        await store.record_call_result(
            "current-call",
            state="unknown",
            result_json=None,
            error_type="TimeoutError",
            error="not confirmed",
        )
        await store.feedback.bridge(now=10.0)
        measuring.set()
        try:
            result = await store.subject_work()
        finally:
            measuring.clear()
        assert result["foreground_session_version"] == 7
        calls = result["calls"]
        assert isinstance(calls, list) and len(calls) == 1
        assert isinstance(calls[0], dict)
        assert calls[0]["original_ref"] == {"id": "call:current-call:1", "version": 1}
        assert not any(
            "checkpoint_json" in sql or "FROM media" in sql or "FROM evidence_items" in sql
            for sql in statements
        )
    finally:
        measuring.clear()
        await store.close()
