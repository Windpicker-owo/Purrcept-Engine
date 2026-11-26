"""从正式 Store/Host 验证 SQLite v19 在线维护调度与调试表故障不损坏权威请求。"""

from __future__ import annotations

import asyncio
import sqlite3
import time
from pathlib import Path

import pytest

from purrcept_engine import EngineConfig, EngineHost
from purrcept_engine.domain.model_requests.models import (
    AttemptEvidence,
    AttemptStart,
    RequestEvidence,
    RequestScope,
)
from purrcept_engine.infrastructure.sqlite import model_requests as sql
from purrcept_engine.infrastructure.sqlite.maintenance import (
    DEFAULT_RETENTION_POLICY,
    MaintenanceReport,
    StorageRetentionPolicy,
)
from purrcept_engine.infrastructure.sqlite.store import Store


def evidence() -> tuple[RequestEvidence, AttemptEvidence]:
    """构造带完整请求材料与响应的合成模型调用样本。"""
    request = RequestEvidence(
        "request-1",
        RequestScope("foreground", "turn-1"),
        "generation",
        "offline",
        '{"payload":{"messages":[]}}',
        "offline-source-digest",
        2,
        120,
        180,
    )
    result = AttemptEvidence(
        AttemptStart("request-1", "attempt-1", 1, 1000),
        "succeeded",
        '{"message":{"content":[]}}',
        None,
        '[{"raw":"before-repair"}]',
        '[{"text":"diagnostic-preview"}]',
        True,
        0,
    )
    return request, result


async def test_host_online_maintenance_trims_old_debug_traces_and_keeps_authority(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """宿主启动即按 storage 策略运行在线维护，淘汰旧调试载荷而不损坏请求权威记录。"""
    path = tmp_path / "engine.sqlite3"
    store = await Store.open(path)
    request, result = evidence()
    try:
        await store.begin_request(request)
        await store.begin_attempt(result.start)
        await store.finish_attempt(result)
        await store.finish_request(request.request_id, "succeeded")
    finally:
        await store.close()

    with sqlite3.connect(path) as connection:
        connection.execute(
            "UPDATE model_debug_traces SET created_at = ?", (time.time() - 86400 * 10,)
        )

    config = EngineConfig.validate(
        {
            "schema_version": 2,
            "host": {"data_dir": tmp_path},
            "console": False,
            "storage": {
                "debug_trace_ttl_hours": 1,
                "maintenance_interval_minutes": 1,
            },
            "models": {
                "main": {
                    "kind": "generation",
                    "model": "openai/offline",
                    "api_base": "http://127.0.0.1:9999/v1",
                    "api_key": "synthetic",
                    "context_window": 100000,
                    "max_output_tokens": 1000,
                }
            },
            "subject": {"foreground": "main"},
        }
    )
    host = EngineHost(config)
    cleaned = asyncio.Event()
    original_maintenance = Store.run_maintenance

    async def observed_maintenance(
        store_obj: Store,
        policy: StorageRetentionPolicy = DEFAULT_RETENTION_POLICY,
        *,
        now: float | None = None,
        vacuum_pages: int = 256,
        optimize: bool = False,
    ) -> MaintenanceReport:
        report = await original_maintenance(
            store_obj,
            policy=policy,
            now=now,
            vacuum_pages=vacuum_pages,
            optimize=optimize,
        )
        cleaned.set()
        return report

    monkeypatch.setattr(Store, "run_maintenance", observed_maintenance)
    await host.start()
    try:
        await asyncio.wait_for(cleaned.wait(), 3)
        record = await host.query_request(request.request_id)
        assert record is not None and record.state == "succeeded"
        assert record.request.materials_json is None
        actual = record.attempts[0].result
        assert actual is not None and actual.state == "succeeded"
        assert host.query().phase == "running"

        stats = await host.storage_stats()
        assert stats["debug_trace_bytes"] == 0
        manual = await host.run_storage_maintenance(optimize=True)
        assert isinstance(manual["report"], dict) and isinstance(manual["stats"], dict)
    finally:
        await host.close()


def test_debug_trace_trim_keeps_authority_and_digest_identity() -> None:
    """调试载荷表被清理后，权威模型请求、摘要指纹与尝试终态记录必须保持完整且不可改写。"""
    connection = sqlite3.connect(":memory:")
    try:
        for statement in sql.SCHEMA:
            connection.execute(statement)
        request, result = evidence()
        sql.begin_request(connection, request)
        sql.begin_attempt(connection, result.start)
        sql.finish_attempt(connection, result)
        sql.finish_request(connection, request.request_id, "succeeded")
        deleted, _ = sql.trim_debug_traces(
            connection, now=time.time() + 10, max_count=0, max_mb=0, ttl_hours=0
        )
        assert deleted == 1
        record = sql.get_request(connection, request.request_id)
        assert record is not None and record.state == "succeeded"
        assert record.request.materials_json is None
        assert record.materials_status is not None and not record.materials_status.available
        actual = record.attempts[0].result
        assert actual is not None and actual.state == "succeeded" and actual.response_json is None
    finally:
        connection.close()
