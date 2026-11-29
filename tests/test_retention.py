"""验证 v19 模型调试环形缓冲（model_debug_traces）硬删除淘汰与结构化遥测保留。"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from purrcept_core.models import Message, ModelResponse, TokenUsage

from purrcept_engine.domain.model_requests.models import (
    AttemptEvidence,
    AttemptStart,
    FailureEvidence,
    RequestEvidence,
    RequestScope,
)
from purrcept_engine.infrastructure.sqlite import maintenance, model_requests, schema
from purrcept_engine.serialization import encode


def _open_database(path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(path)
    schema.initialize(connection)
    return connection


def _record_request(
    connection: sqlite3.Connection,
    request_id: str,
    created_at: float,
    *,
    payload_text: str = "hello",
    input_tokens: int = 120,
    output_tokens: int = 30,
    failure: FailureEvidence | None = None,
) -> None:
    request = RequestEvidence(
        request_id,
        RequestScope("foreground", f"turn-{request_id}"),
        "generation",
        "openai/demo",
        encode({"payload": {"messages": [{"role": "user", "content": payload_text}]}}),
        "test-compiler",
        1,
        30.0,
        60.0,
    )
    model_requests.begin_request(connection, request)
    start = AttemptStart(request_id, f"{request_id}:1", 1, created_at + 30.0)
    model_requests.begin_attempt(connection, start)
    if failure is None:
        response = ModelResponse(
            Message.assistant("回复：" + payload_text),
            usage=TokenUsage(input_tokens=input_tokens, output_tokens=output_tokens),
        )
        attempt = AttemptEvidence(
            start,
            "succeeded",
            encode(response),
            None,
            '[{"type":"TextDelta","text":"ok"}]',
            "[]",
            True,
            0,
        )
        final_state = "succeeded"
    else:
        attempt = AttemptEvidence(start, "failed", None, failure, "[]", "[]", True, 0)
        final_state = "failed"
    model_requests.finish_attempt(connection, attempt)
    model_requests.finish_request(connection, request_id, final_state)
    with connection:
        connection.execute(
            "UPDATE model_requests SET created_at=?, finished_at=? WHERE request_id=?",
            (created_at, created_at + 0.5, request_id),
        )
        connection.execute(
            "UPDATE model_attempts SET created_at=?, finished_at=? WHERE request_id=?",
            (created_at, created_at + 0.5, request_id),
        )
        connection.execute(
            "UPDATE model_debug_traces SET created_at=? WHERE request_id=?",
            (created_at, request_id),
        )


def test_debug_trace_ttl_and_count_eviction_hard_deletes_without_losing_telemetry(
    tmp_path: Path,
) -> None:
    """调试载荷按 TTL 与条数硬删除（无墓碑），结构化用量与错误消息完好保留。"""
    connection = _open_database(tmp_path / "retention.sqlite3")
    try:
        _record_request(connection, "req-old", 1_000.0, payload_text="old " * 200)
        _record_request(
            connection,
            "req-fail",
            100_000.0,
            payload_text="fail " * 100,
            failure=FailureEvidence(
                "ModelRateLimitError",
                "rate_limit",
                status_code=429,
                message="429 Too Many Requests: quota slow down",
            ),
        )
        _record_request(connection, "req-recent-1", 100_100.0, payload_text="r1 " * 100)
        _record_request(connection, "req-recent-2", 100_200.0, payload_text="r2 " * 100)

        before_stats = model_requests.usage_statistics(connection, since=0.0)

        # TTL 48h（172800s）+ 最多保留 2 条调试载荷：req-old 因 TTL 删除，req-fail 因条数上限删除。
        deleted_count, deleted_bytes = model_requests.trim_debug_traces(
            connection,
            now=200_000.0,
            max_count=2,
            max_mb=32,
            ttl_hours=48,
        )
        assert deleted_count == 2
        assert deleted_bytes > 0

        remaining = [
            row[0]
            for row in connection.execute(
                "SELECT request_id FROM model_debug_traces ORDER BY request_id"
            ).fetchall()
        ]
        assert remaining == ["req-recent-1", "req-recent-2"]

        # 被淘汰请求的规范元数据、BodyStatus(expired) 及详细错误消息完整保留。
        evicted_old = model_requests.get_request(connection, "req-old")
        assert evicted_old is not None
        assert evicted_old.request.materials_json is None
        assert evicted_old.materials_status is not None
        assert not evicted_old.materials_status.available
        assert evicted_old.materials_status.reason == "expired"
        assert evicted_old.attempts[0].result is not None
        assert evicted_old.attempts[0].result.response_json is None
        assert evicted_old.attempts[0].result.body_status is not None
        assert evicted_old.attempts[0].result.body_status.reason == "expired"

        evicted_fail = model_requests.get_request(connection, "req-fail")
        assert evicted_fail is not None and evicted_fail.attempts[0].result is not None
        assert evicted_fail.attempts[0].result.failure is not None
        assert (
            evicted_fail.attempts[0].result.failure.message
            == "429 Too Many Requests: quota slow down"
        )
        assert connection.execute(
            "SELECT error_type, error_message FROM model_attempts WHERE request_id='req-fail'"
        ).fetchone() == ("ModelRateLimitError", "429 Too Many Requests: quota slow down")

        # 仍在环内的最近请求可完整解压还原。
        recent = model_requests.get_request(connection, "req-recent-2")
        assert recent is not None and recent.request.materials_json is not None
        assert "r2 " in recent.request.materials_json
        assert recent.attempts[0].result is not None
        assert recent.attempts[0].result.response_json is not None

        # 用量统计完全不依赖调试载荷，淘汰前后完全一致。
        after_stats = model_requests.usage_statistics(connection, since=0.0)
        assert after_stats["total"] == before_stats["total"]
    finally:
        connection.close()


def test_debug_trace_size_cap_and_maintenance_report(tmp_path: Path) -> None:
    """单表总 MB 上限与在线维护协同工作，不会产生墓碑行。"""
    connection = _open_database(tmp_path / "budget.sqlite3")
    try:
        # 构造高熵随机文本避免 zlib 过度压缩，验证 max_mb=0 时立即全部淘汰。
        for index in range(3):
            _record_request(
                connection,
                f"req-{index}",
                1000.0 + index,
                payload_text=f"payload-{index}-" + ("abc123XYZ" * 100),
            )
        policy = maintenance.StorageRetentionPolicy(
            debug_trace_max_count=10,
            debug_trace_max_mb=0,
            debug_trace_ttl_hours=48,
        )
        report = maintenance.run_maintenance(connection, policy, now=1500.0)
        assert report.deleted_debug_traces == 3
        assert report.deleted_debug_trace_bytes > 0
        assert connection.execute("SELECT count(*) FROM model_debug_traces").fetchone() == (0,)
        assert connection.execute("SELECT count(*) FROM model_requests").fetchone() == (3,)
    finally:
        connection.close()
