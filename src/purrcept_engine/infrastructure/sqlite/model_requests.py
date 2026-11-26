"""模型请求结构化遥测、压缩调试环形缓冲（model_debug_traces）与用量统计。"""

from __future__ import annotations

import hashlib
import json
import math
import sqlite3
import time
import zlib
from collections.abc import Mapping
from dataclasses import replace
from typing import cast

from purrcept_engine.domain.model_requests.models import (
    AttemptEvidence,
    AttemptRecord,
    AttemptStart,
    BodyStatus,
    FailureEvidence,
    RequestEvidence,
    RequestOutcome,
    RequestRecord,
    RequestScope,
)
from purrcept_engine.errors import StorageError
from purrcept_engine.infrastructure.sqlite import media as media_storage
from purrcept_engine.infrastructure.sqlite.rows import (
    as_float,
    as_int,
    as_opt_float,
    as_opt_text,
    as_text,
)
from purrcept_engine.serialization import encode
from purrcept_engine.values import JsonObject, JsonValue

SCHEMA = (
    "CREATE TABLE model_requests ("
    "request_id TEXT PRIMARY KEY, "
    "owner_id TEXT NOT NULL, "
    "turn_id TEXT NOT NULL, "
    "kind TEXT NOT NULL CHECK(kind IN ('generation','decision')), "
    "model TEXT NOT NULL, "
    "compiler TEXT NOT NULL, "
    "state TEXT NOT NULL CHECK(state IN "
    "('running','succeeded','failed','timed_out','cancelled','interrupted')), "
    "evidence_json TEXT NOT NULL, "
    "materials_digest TEXT NOT NULL, "
    "materials_bytes INTEGER NOT NULL DEFAULT 0 CHECK(materials_bytes >= 0), "
    "created_at REAL NOT NULL, "
    "finished_at REAL)",
    "CREATE INDEX model_requests_scope ON model_requests(owner_id, turn_id, created_at)",
    "CREATE INDEX model_requests_created ON model_requests(created_at)",
    "CREATE TABLE model_attempts ("
    "attempt_id TEXT PRIMARY KEY, "
    "request_id TEXT NOT NULL REFERENCES model_requests(request_id) ON DELETE CASCADE, "
    "sequence INTEGER NOT NULL CHECK(sequence > 0), "
    "state TEXT CHECK(state IS NULL OR state IN "
    "('succeeded','failed','timed_out','cancelled','interrupted')), "
    "start_json TEXT NOT NULL, "
    "result_json TEXT, "
    "error_type TEXT, "
    "error_message TEXT, "
    "has_usage INTEGER NOT NULL DEFAULT 0 CHECK(has_usage IN (0, 1)), "
    "input_tokens INTEGER NOT NULL DEFAULT 0, "
    "output_tokens INTEGER NOT NULL DEFAULT 0, "
    "cached_input_tokens INTEGER NOT NULL DEFAULT 0, "
    "cache_write_input_tokens INTEGER NOT NULL DEFAULT 0, "
    "reasoning_tokens INTEGER NOT NULL DEFAULT 0, "
    "created_at REAL NOT NULL, "
    "finished_at REAL, "
    "UNIQUE(request_id, sequence))",
    "CREATE INDEX model_attempts_created ON model_attempts(created_at, sequence)",
    # 压缩调试环形缓冲：zlib 压缩保存最近少量完整请求与尝试响应，淘汰时直接硬 DELETE。
    "CREATE TABLE model_debug_traces ("
    "request_id TEXT PRIMARY KEY REFERENCES model_requests(request_id) ON DELETE CASCADE, "
    "request_blob BLOB, "
    "response_blob BLOB, "
    "byte_length INTEGER NOT NULL CHECK(byte_length >= 0), "
    "created_at REAL NOT NULL)",
    "CREATE INDEX model_debug_traces_created ON model_debug_traces(created_at)",
    "CREATE TABLE capacity_usage ("
    "binding TEXT PRIMARY KEY, "
    "request_id TEXT NOT NULL, "
    "anchor_json TEXT NOT NULL)",
)

_USAGE_COUNT_FIELDS = (
    "attempts",
    "reported_attempts",
    "input_tokens",
    "output_tokens",
    "cached_input_tokens",
    "cache_write_input_tokens",
    "reasoning_tokens",
)

_BUCKET_STEPS_SECONDS = (
    300,
    900,
    1800,
    3600,
    7200,
    21600,
    43200,
    86400,
    2 * 86400,
    7 * 86400,
    14 * 86400,
    30 * 86400,
)


def _compress_text(text: str) -> bytes:
    return zlib.compress(text.encode("utf-8"), level=6)


def _decompress_text(blob: object) -> str:
    if not isinstance(blob, (bytes, bytearray)):
        raise StorageError("模型调试载荷类型损坏。", code="invalid_record")
    try:
        return zlib.decompress(bytes(blob)).decode("utf-8")
    except (zlib.error, UnicodeDecodeError) as error:
        raise StorageError(f"模型调试载荷解压失败：{error}", code="invalid_record") from error


def _object(encoded: str) -> Mapping[str, object]:
    value = media_storage.load_strict_json(encoded)
    if not isinstance(value, dict):
        raise StorageError("模型材料对象损坏。", code="invalid_record")
    return _Fields(cast(dict[str, object], value))


class _Fields(dict[str, object]):
    def __missing__(self, key: str) -> object:
        raise StorageError(f"模型材料缺少字段：{key}", code="invalid_record")


def _strings(value: object) -> tuple[str, ...]:
    if not isinstance(value, list):
        raise StorageError("模型引用列表损坏。", code="invalid_record")
    return tuple(as_text(item) for item in cast(list[object], value))


def _extract_usage(response_json: str | None) -> tuple[str | None, bool, int, int, int, int, int]:
    if response_json is None:
        return None, False, 0, 0, 0, 0, 0
    raw = _object(response_json).get("usage")
    if not isinstance(raw, dict):
        return None, False, 0, 0, 0, 0, 0
    usage = cast(dict[str, object], raw)

    def _tok(key: str) -> int:
        val = usage.get(key)
        return val if isinstance(val, int) and not isinstance(val, bool) and val >= 0 else 0

    return (
        encode(usage),
        True,
        _tok("input_tokens"),
        _tok("output_tokens"),
        _tok("cached_input_tokens"),
        _tok("cache_write_input_tokens"),
        _tok("reasoning_tokens"),
    )


def _load_response_map(blob: object) -> dict[str, dict[str, str | None]]:
    if blob is None:
        return {}
    decoded = json.loads(_decompress_text(blob))
    if not isinstance(decoded, dict):
        raise StorageError("模型调试响应映射损坏。", code="invalid_record")
    return cast(dict[str, dict[str, str | None]], decoded)


def begin_request(connection: sqlite3.Connection, request: RequestEvidence) -> None:
    """持久化逻辑模型请求元数据，并将编译载荷压缩写入调试环形缓冲。"""
    with connection:
        connection.execute("BEGIN IMMEDIATE")
        if request.materials_json is None:
            raise ValueError("新请求必须包含完整材料。")
        raw_bytes = request.materials_json.encode("utf-8")
        materials_bytes = len(raw_bytes)
        materials_digest = hashlib.sha256(raw_bytes).hexdigest()
        interned_materials, _ = media_storage.intern_request_media(
            connection, request.materials_json
        )
        encoded_meta = encode(replace(request, materials_json=None))
        row: tuple[object, ...] | None = connection.execute(
            "SELECT evidence_json, materials_digest FROM model_requests WHERE request_id = ?",
            (request.request_id,),
        ).fetchone()
        if row is not None:
            if row != (encoded_meta, materials_digest):
                raise StorageError("模型请求身份与材料冲突。", code="request_conflict")
            return
        now = time.time()
        connection.execute(
            "INSERT INTO model_requests("
            "request_id, owner_id, turn_id, kind, model, compiler, state, "
            "evidence_json, materials_digest, materials_bytes, created_at, finished_at) "
            "VALUES (?, ?, ?, ?, ?, ?, 'running', ?, ?, ?, ?, NULL)",
            (
                request.request_id,
                request.scope.owner_id,
                request.scope.turn_id,
                request.kind,
                request.model,
                request.compiler,
                encoded_meta,
                materials_digest,
                materials_bytes,
                now,
            ),
        )
        compressed = _compress_text(interned_materials)
        connection.execute(
            "INSERT OR REPLACE INTO model_debug_traces("
            "request_id, request_blob, response_blob, byte_length, created_at) "
            "VALUES (?, ?, NULL, ?, ?)",
            (request.request_id, compressed, len(compressed), now),
        )


def begin_attempt(connection: sqlite3.Connection, start: AttemptStart) -> None:
    """登记单次模型传输尝试的序号与截止时间，校验请求仍处于运行中。"""
    with connection:
        connection.execute("BEGIN IMMEDIATE")
        row: tuple[object, ...] | None = connection.execute(
            "SELECT state FROM model_requests WHERE request_id = ?", (start.request_id,)
        ).fetchone()
        if row != ("running",):
            raise StorageError("逻辑请求不再接受尝试。", code="request_inactive")
        previous: tuple[object, ...] = connection.execute(
            "SELECT count(*), coalesce(max(sequence), 0) FROM model_attempts WHERE request_id = ?",
            (start.request_id,),
        ).fetchone()
        if previous != (start.sequence - 1, start.sequence - 1):
            raise StorageError("模型尝试顺序冲突。", code="attempt_conflict")
        connection.execute(
            "INSERT INTO model_attempts("
            "attempt_id, request_id, sequence, state, start_json, result_json, "
            "created_at, finished_at) VALUES (?, ?, ?, NULL, ?, NULL, ?, NULL)",
            (start.attempt_id, start.request_id, start.sequence, encode(start), time.time()),
        )


def _encode_attempt_metadata(
    result: AttemptEvidence,
    *,
    usage_json: str | None,
    body_digest: str,
    body_bytes: int,
) -> str:
    payload = dict(
        _object(
            encode(
                replace(
                    result,
                    response_json=None,
                    argument_events_json=None,
                    diagnostic_events_json="[]",
                    diagnostics_expired_at=None,
                    diagnostics_unavailable=False,
                )
            )
        )
    )
    payload.pop("body_status", None)
    payload["usage_json"] = usage_json
    payload["_body_digest"] = body_digest
    payload["_body_bytes"] = body_bytes
    return encode(payload)


def finish_attempt(connection: sqlite3.Connection, result: AttemptEvidence) -> None:
    """持久化单次尝试的结构化状态、错误说明与用量指标，并把完整响应写入压缩调试缓冲。"""
    with connection:
        connection.execute("BEGIN IMMEDIATE")
        raw_body = encode(
            {
                "response_json": result.response_json,
                "argument_events_json": result.argument_events_json,
                "diagnostic_events_json": result.diagnostic_events_json,
            }
        ).encode("utf-8")
        body_bytes = len(raw_body)
        body_digest = hashlib.sha256(raw_body).hexdigest()

        interned_response = result.response_json
        if interned_response is not None:
            interned_response, _ = media_storage.intern_core_media(connection, interned_response)

        usage_json, has_usage, in_tok, out_tok, cached_tok, cache_write_tok, reason_tok = (
            _extract_usage(interned_response)
        )
        encoded_meta = _encode_attempt_metadata(
            result, usage_json=usage_json, body_digest=body_digest, body_bytes=body_bytes
        )
        error_type = None if result.failure is None else result.failure.error_type
        error_message = None if result.failure is None else result.failure.message

        row: tuple[object, ...] | None = connection.execute(
            "SELECT start_json, result_json FROM model_attempts WHERE attempt_id = ?",
            (result.start.attempt_id,),
        ).fetchone()
        if row is None or row[0] != encode(result.start):
            raise StorageError("模型尝试身份不存在或不匹配。", code="attempt_conflict")
        if row[1] is not None:
            if row[1] != encoded_meta:
                raise StorageError("模型尝试结果不能被覆盖。", code="attempt_conflict")
            return

        now = time.time()
        connection.execute(
            "UPDATE model_attempts SET state=?, result_json=?, error_type=?, error_message=?, "
            "has_usage=?, input_tokens=?, output_tokens=?, cached_input_tokens=?, "
            "cache_write_input_tokens=?, reasoning_tokens=?, finished_at=? WHERE attempt_id=?",
            (
                result.state,
                encoded_meta,
                error_type,
                error_message,
                int(has_usage),
                in_tok,
                out_tok,
                cached_tok,
                cache_write_tok,
                reason_tok,
                now,
                result.start.attempt_id,
            ),
        )

        # 将本尝试的完整响应/工具流/诊断并入所属请求的压缩调试条目。
        trace_row: tuple[object, ...] | None = connection.execute(
            "SELECT request_blob, response_blob FROM model_debug_traces WHERE request_id = ?",
            (result.start.request_id,),
        ).fetchone()
        req_blob = None if trace_row is None else trace_row[0]
        responses = _load_response_map(None if trace_row is None else trace_row[1])
        responses[result.start.attempt_id] = {
            "response_json": interned_response,
            "argument_events_json": result.argument_events_json,
            "diagnostic_events_json": result.diagnostic_events_json,
        }
        resp_blob = _compress_text(encode(responses))
        req_len = len(req_blob) if isinstance(req_blob, (bytes, bytearray)) else 0
        total_len = req_len + len(resp_blob)
        connection.execute(
            "INSERT INTO model_debug_traces("
            "request_id, request_blob, response_blob, byte_length, created_at) "
            "VALUES (?, ?, ?, ?, ?) ON CONFLICT(request_id) DO UPDATE SET "
            "response_blob = excluded.response_blob, byte_length = excluded.byte_length",
            (result.start.request_id, req_blob, resp_blob, total_len, now),
        )


def finish_request(connection: sqlite3.Connection, request_id: str, state: RequestOutcome) -> None:
    """记录逻辑模型请求的最终状态，幂等接受相同终态。"""
    with connection:
        connection.execute("BEGIN IMMEDIATE")
        row: tuple[object, ...] | None = connection.execute(
            "SELECT state FROM model_requests WHERE request_id = ?", (request_id,)
        ).fetchone()
        if row is None:
            raise StorageError("模型请求身份不存在。", code="request_missing")
        if row[0] != "running":
            if row != (state,):
                raise StorageError("模型请求结束结果冲突。", code="request_conflict")
            return
        connection.execute(
            "UPDATE model_requests SET state=?, finished_at=? WHERE request_id=?",
            (state, time.time(), request_id),
        )


def get_request(connection: sqlite3.Connection, request_id: str) -> RequestRecord | None:
    """在单一读快照中重建逻辑请求与所有尝试记录（压缩调试载荷仍在环内时一并还原）。"""
    if connection.in_transaction:
        return _read_request_in_snapshot(connection, request_id)
    with connection:
        connection.execute("BEGIN")
        return _read_request_in_snapshot(connection, request_id)


def _read_request_in_snapshot(
    connection: sqlite3.Connection, request_id: str
) -> RequestRecord | None:
    row: tuple[object, ...] | None = connection.execute(
        "SELECT evidence_json, state, materials_digest, materials_bytes, "
        "created_at, finished_at FROM model_requests WHERE request_id = ?",
        (request_id,),
    ).fetchone()
    if row is None:
        return None
    request = decode_request(as_text(row[0]))
    state = row[1]
    if state not in ("running", "succeeded", "failed", "timed_out", "cancelled", "interrupted"):
        raise StorageError("模型请求状态损坏。", code="invalid_record")
    materials_digest = as_text(row[2])
    materials_bytes = as_int(row[3])

    trace_row: tuple[object, ...] | None = connection.execute(
        "SELECT request_blob, response_blob FROM model_debug_traces WHERE request_id = ?",
        (request_id,),
    ).fetchone()
    req_blob = None if trace_row is None else trace_row[0]
    response_map = _load_response_map(None if trace_row is None else trace_row[1])

    if req_blob is not None:
        materials_text = media_storage.restore_request_media(
            connection, _decompress_text(req_blob), allow_missing=True
        )
        request = replace(request, materials_json=materials_text)
        materials_status = BodyStatus(
            available=True, digest=materials_digest, original_bytes=materials_bytes
        )
    else:
        materials_status = BodyStatus(
            available=False,
            digest=materials_digest,
            original_bytes=materials_bytes,
            reason="expired",
        )

    attempt_rows: list[tuple[object, ...]] = connection.execute(
        "SELECT attempt_id, start_json, created_at, finished_at, result_json "
        "FROM model_attempts WHERE request_id = ? ORDER BY sequence",
        (request_id,),
    ).fetchall()
    attempts = tuple(
        AttemptRecord(
            decode_start(as_text(item[1])),
            as_float(item[2]),
            as_opt_float(item[3]),
            None
            if item[4] is None
            else _restore_attempt_from_trace(
                connection, as_text(item[4]), response_map.get(as_text(item[0]))
            ),
        )
        for item in attempt_rows
    )
    return RequestRecord(
        request, state, as_float(row[4]), as_opt_float(row[5]), attempts, materials_status
    )


def _restore_attempt_from_trace(
    connection: sqlite3.Connection,
    encoded_meta: str,
    trace_entry: dict[str, str | None] | None,
) -> AttemptEvidence:
    raw = _object(encoded_meta)
    result = decode_attempt(encoded_meta)
    digest = as_opt_text(raw.get("_body_digest")) or ""
    body_bytes = as_int(raw.get("_body_bytes")) if raw.get("_body_bytes") is not None else 0
    if trace_entry is None:
        return replace(
            result,
            response_json=None,
            argument_events_json=None,
            diagnostic_events_json="[]",
            diagnostics_unavailable=True,
            body_status=BodyStatus(
                available=False, digest=digest, original_bytes=body_bytes, reason="expired"
            ),
        )
    response_json = trace_entry.get("response_json")
    if response_json is not None:
        response_json = media_storage.restore_core_media(
            connection, response_json, allow_missing=True
        )
    return replace(
        result,
        response_json=response_json,
        argument_events_json=trace_entry.get("argument_events_json"),
        diagnostic_events_json=trace_entry.get("diagnostic_events_json") or "[]",
        diagnostics_unavailable=False,
        body_status=BodyStatus(available=True, digest=digest, original_bytes=body_bytes),
    )


def restore_attempt(connection: sqlite3.Connection, encoded: str) -> AttemptEvidence:
    """从单次尝试元数据及其所属请求的调试缓冲中恢复完整尝试记录。"""
    result = decode_attempt(encoded)
    trace_row: tuple[object, ...] | None = connection.execute(
        "SELECT response_blob FROM model_debug_traces WHERE request_id = ?",
        (result.start.request_id,),
    ).fetchone()
    response_map = _load_response_map(None if trace_row is None else trace_row[0])
    return _restore_attempt_from_trace(
        connection, encoded, response_map.get(result.start.attempt_id)
    )


def trim_debug_traces(
    connection: sqlite3.Connection,
    *,
    now: float,
    max_count: int,
    max_mb: int,
    ttl_hours: int,
) -> tuple[int, int]:
    """按 TTL、条数上限和总 MB 上限硬删除过期调试载荷，返回 ``(删除条数, 释放字节数)``。"""
    if connection.in_transaction:
        return _trim_debug_traces_in_tx(
            connection, now=now, max_count=max_count, max_mb=max_mb, ttl_hours=ttl_hours
        )
    with connection:
        connection.execute("BEGIN IMMEDIATE")
        return _trim_debug_traces_in_tx(
            connection, now=now, max_count=max_count, max_mb=max_mb, ttl_hours=ttl_hours
        )


def _trim_debug_traces_in_tx(
    connection: sqlite3.Connection,
    *,
    now: float,
    max_count: int,
    max_mb: int,
    ttl_hours: int,
) -> tuple[int, int]:
    deleted_count = 0
    deleted_bytes = 0

    ttl_cutoff = now - ttl_hours * 3600.0
    expired = connection.execute(
        "SELECT request_id, byte_length FROM model_debug_traces "
        "WHERE created_at < ? "
        "AND request_id NOT IN (SELECT request_id FROM model_requests WHERE state = 'running')",
        (ttl_cutoff,),
    ).fetchall()
    if expired:
        connection.executemany(
            "DELETE FROM model_debug_traces WHERE request_id = ?",
            ((as_text(r[0]),) for r in expired),
        )
        deleted_count += len(expired)
        deleted_bytes += sum(as_int(r[1]) for r in expired)

    rows: list[tuple[object, ...]] = connection.execute(
        "SELECT request_id, byte_length FROM model_debug_traces "
        "WHERE request_id NOT IN (SELECT request_id FROM model_requests WHERE state = 'running') "
        "ORDER BY created_at DESC, request_id DESC"
    ).fetchall()
    max_bytes = max(0, max_mb) * 1024 * 1024
    kept_bytes = 0
    to_drop: list[tuple[str, int]] = []
    for index, row in enumerate(rows):
        req_id = as_text(row[0])
        size = as_int(row[1])
        if index >= max_count or kept_bytes + size > max_bytes:
            to_drop.append((req_id, size))
        else:
            kept_bytes += size
    if to_drop:
        connection.executemany(
            "DELETE FROM model_debug_traces WHERE request_id = ?",
            ((item[0],) for item in to_drop),
        )
        deleted_count += len(to_drop)
        deleted_bytes += sum(item[1] for item in to_drop)
    return deleted_count, deleted_bytes


# ---------------------------------------------------------------------------
# 结构化遥测聚合统计
# ---------------------------------------------------------------------------


def _zero_counts() -> dict[str, int]:
    return dict.fromkeys(_USAGE_COUNT_FIELDS, 0)


def _percentile_ms(sorted_values: list[float], q: float) -> float | None:
    if not sorted_values:
        return None
    if len(sorted_values) == 1:
        return round(sorted_values[0], 1)
    pos = (len(sorted_values) - 1) * q
    lo = int(pos)
    hi = min(lo + 1, len(sorted_values) - 1)
    frac = pos - lo
    return round(sorted_values[lo] * (1.0 - frac) + sorted_values[hi] * frac, 1)


def _latency_summary(latencies_ms: list[float]) -> JsonObject:
    if not latencies_ms:
        return {
            "avg_latency_ms": None,
            "p50_latency_ms": None,
            "p95_latency_ms": None,
            "min_latency_ms": None,
            "max_latency_ms": None,
        }
    ordered = sorted(latencies_ms)
    return {
        "avg_latency_ms": round(sum(ordered) / len(ordered), 1),
        "p50_latency_ms": _percentile_ms(ordered, 0.50),
        "p95_latency_ms": _percentile_ms(ordered, 0.95),
        "min_latency_ms": round(ordered[0], 1),
        "max_latency_ms": round(ordered[-1], 1),
    }


def _select_bucket_grid(
    *, since: float, now: float, first_at: float | None, last_at: float | None
) -> tuple[float, int, int]:
    end_anchor = max(now, since, last_at if last_at is not None else now)
    if since > 0.0:
        span = max(end_anchor - since, 300.0)
        if span <= 2 * 3600:
            step = 300
        elif span <= 36 * 3600:
            step = 3600
        elif span <= 10 * 86400:
            step = 21600
        elif span <= 45 * 86400:
            step = 86400
        else:
            step = next((s for s in _BUCKET_STEPS_SECONDS if math.ceil(span / s) <= 28), 30 * 86400)
        count = max(1, min(32, math.ceil(span / step)))
        return max(0.0, end_anchor - count * step), step, count

    if first_at is None:
        return max(0.0, end_anchor - 12 * 7200), 7200, 12

    raw_span = max(end_anchor - first_at, 3600.0)
    step = next(
        (s for s in _BUCKET_STEPS_SECONDS if math.ceil(raw_span / s) <= 24),
        max(30 * 86400, math.ceil(raw_span / 24.0)),
    )
    count = max(8, min(28, math.ceil(raw_span / step)))
    return max(0.0, end_anchor - count * step), step, count


class _TelemetryBucket:
    __slots__ = (
        "counts",
        "failed_attempts",
        "gen_duration_s",
        "gen_output_tokens",
        "last_used_at",
        "latencies_ms",
        "requests",
        "retry_attempts",
        "running_attempts",
        "succeeded_attempts",
        "timed_out_attempts",
    )

    def __init__(self) -> None:
        self.counts: dict[str, int] = _zero_counts()
        self.requests: set[str] = set()
        self.succeeded_attempts = 0
        self.failed_attempts = 0
        self.timed_out_attempts = 0
        self.running_attempts = 0
        self.retry_attempts = 0
        self.latencies_ms: list[float] = []
        self.gen_output_tokens = 0
        self.gen_duration_s = 0.0
        self.last_used_at: float | None = None

    def add(
        self,
        *,
        request_id: str,
        sequence: int,
        created_at: float,
        duration_s: float | None,
        state: str | None,
        has_usage: bool,
        in_tok: int,
        out_tok: int,
        cached_tok: int,
        cache_write_tok: int,
        reasoning_tok: int,
    ) -> None:
        self.requests.add(request_id)
        self.counts["attempts"] += 1
        if has_usage:
            self.counts["reported_attempts"] += 1
            self.counts["input_tokens"] += in_tok
            self.counts["output_tokens"] += out_tok
            self.counts["cached_input_tokens"] += cached_tok
            self.counts["cache_write_input_tokens"] += cache_write_tok
            self.counts["reasoning_tokens"] += reasoning_tok
        if sequence > 1:
            self.retry_attempts += 1
        if state is None:
            self.running_attempts += 1
        elif state == "succeeded":
            self.succeeded_attempts += 1
        else:
            self.failed_attempts += 1
            if state == "timed_out":
                self.timed_out_attempts += 1
        if duration_s is not None:
            self.latencies_ms.append(duration_s * 1000.0)
            if has_usage and out_tok > 0 and duration_s > 0.001:
                self.gen_output_tokens += out_tok
                self.gen_duration_s += duration_s
        if self.last_used_at is None or created_at > self.last_used_at:
            self.last_used_at = created_at

    def success_rate(self) -> float | None:
        finished = self.succeeded_attempts + self.failed_attempts
        return round(self.succeeded_attempts / finished, 4) if finished > 0 else None

    def avg_tokens_per_second(self) -> float | None:
        if self.gen_duration_s <= 0.0 or self.gen_output_tokens <= 0:
            return None
        return round(self.gen_output_tokens / self.gen_duration_s, 1)


def _usage_summary(counts: dict[str, int]) -> JsonObject:
    inputs = counts["input_tokens"]
    cached = counts["cached_input_tokens"]
    return {
        **counts,
        "total_tokens": inputs + counts["output_tokens"],
        "cache_hit_rate": cached / inputs if 0 < inputs and cached <= inputs else None,
    }


type _ParsedUsageRow = tuple[
    str,
    str,
    int,
    float,
    float | None,
    str | None,
    bool,
    int,
    int,
    int,
    int,
    int,
    str,
    str,
    str,
]


def usage_statistics(connection: sqlite3.Connection, *, since: float) -> JsonObject:
    """直接基于结构化列汇总指定时间以来的模型用量、延迟分位与时序趋势。"""
    now = float(time.time())
    rows: list[tuple[object, ...]] = connection.execute(
        "SELECT a.attempt_id, a.request_id, a.sequence, a.created_at, a.finished_at, "
        "a.state, a.has_usage, a.input_tokens, a.output_tokens, a.cached_input_tokens, "
        "a.cache_write_input_tokens, a.reasoning_tokens, r.model, r.owner_id, r.kind "
        "FROM model_attempts a JOIN model_requests r ON r.request_id = a.request_id "
        "WHERE a.created_at >= ? ORDER BY a.created_at ASC, a.sequence ASC, a.attempt_id ASC",
        (since,),
    ).fetchall()

    overall = _TelemetryBucket()
    by_model: dict[str, _TelemetryBucket] = {}
    by_scope: dict[str, _TelemetryBucket] = {}

    parsed_rows: list[_ParsedUsageRow] = []
    for raw in rows:
        attempt_id = as_text(raw[0])
        request_id = as_text(raw[1])
        sequence = as_int(raw[2])
        created_at = as_float(raw[3])
        finished_at = as_opt_float(raw[4])
        duration_s = (
            finished_at - created_at
            if finished_at is not None and finished_at >= created_at
            else None
        )
        state = as_opt_text(raw[5])
        has_usage = as_int(raw[6]) != 0
        in_tok = as_int(raw[7])
        out_tok = as_int(raw[8])
        cached_tok = as_int(raw[9])
        cache_write_tok = as_int(raw[10])
        reasoning_tok = as_int(raw[11])
        model_name = as_text(raw[12])
        scope_name = as_text(raw[13]) or "other"
        kind_name = as_text(raw[14]) or "generation"

        parsed_rows.append(
            (
                attempt_id,
                request_id,
                sequence,
                created_at,
                duration_s,
                state,
                has_usage,
                in_tok,
                out_tok,
                cached_tok,
                cache_write_tok,
                reasoning_tok,
                model_name,
                scope_name,
                kind_name,
            )
        )
        for bucket in (
            overall,
            by_model.setdefault(model_name, _TelemetryBucket()),
            by_scope.setdefault(scope_name, _TelemetryBucket()),
        ):
            bucket.add(
                request_id=request_id,
                sequence=sequence,
                created_at=created_at,
                duration_s=duration_s,
                state=state,
                has_usage=has_usage,
                in_tok=in_tok,
                out_tok=out_tok,
                cached_tok=cached_tok,
                cache_write_tok=cache_write_tok,
                reasoning_tok=reasoning_tok,
            )

    first_at = parsed_rows[0][3] if parsed_rows else None
    last_at = parsed_rows[-1][3] if parsed_rows else None
    grid_start, bucket_seconds, bucket_count = _select_bucket_grid(
        since=since, now=now, first_at=first_at, last_at=last_at
    )
    time_buckets = [_TelemetryBucket() for _ in range(bucket_count)]
    for item in parsed_rows:
        idx = int((item[3] - grid_start) // bucket_seconds)
        clamped_idx = min(bucket_count - 1, max(0, idx))
        time_buckets[clamped_idx].add(
            request_id=item[1],
            sequence=item[2],
            created_at=item[3],
            duration_s=item[4],
            state=item[5],
            has_usage=item[6],
            in_tok=item[7],
            out_tok=item[8],
            cached_tok=item[9],
            cache_write_tok=item[10],
            reasoning_tok=item[11],
        )

    sorted_models = sorted(
        by_model,
        key=lambda m: (
            -(by_model[m].counts["input_tokens"] + by_model[m].counts["output_tokens"]),
            m,
        ),
    )
    models: list[JsonValue] = [
        {"model": m, **_usage_summary(by_model[m].counts)} for m in sorted_models
    ]
    model_metrics: list[JsonValue] = []
    for m in sorted_models:
        mb = by_model[m]
        lat = _latency_summary(mb.latencies_ms)
        model_metrics.append(
            {
                "model": m,
                "requests": len(mb.requests),
                **_usage_summary(mb.counts),
                "succeeded_attempts": mb.succeeded_attempts,
                "failed_attempts": mb.failed_attempts,
                "timed_out_attempts": mb.timed_out_attempts,
                "running_attempts": mb.running_attempts,
                "retry_attempts": mb.retry_attempts,
                "success_rate": mb.success_rate(),
                "avg_latency_ms": lat["avg_latency_ms"],
                "p50_latency_ms": lat["p50_latency_ms"],
                "p95_latency_ms": lat["p95_latency_ms"],
                "max_latency_ms": lat["max_latency_ms"],
                "avg_tokens_per_second": mb.avg_tokens_per_second(),
                "last_used_at": mb.last_used_at,
            }
        )

    sorted_scopes = sorted(
        by_scope,
        key=lambda s: (
            -(by_scope[s].counts["input_tokens"] + by_scope[s].counts["output_tokens"]),
            -by_scope[s].counts["attempts"],
            s,
        ),
    )
    scopes: list[JsonValue] = []
    for s in sorted_scopes:
        sb = by_scope[s]
        lat = _latency_summary(sb.latencies_ms)
        scopes.append(
            {
                "scope": s,
                "requests": len(sb.requests),
                **_usage_summary(sb.counts),
                "succeeded_attempts": sb.succeeded_attempts,
                "failed_attempts": sb.failed_attempts,
                "retry_attempts": sb.retry_attempts,
                "success_rate": sb.success_rate(),
                "avg_latency_ms": lat["avg_latency_ms"],
                "p95_latency_ms": lat["p95_latency_ms"],
            }
        )

    series: list[JsonValue] = []
    for i, tb in enumerate(time_buckets):
        b_start = round(grid_start + i * bucket_seconds, 3)
        b_end = round(b_start + bucket_seconds, 3)
        lat = _latency_summary(tb.latencies_ms)
        series.append(
            {
                "start_at": b_start,
                "end_at": b_end,
                **_usage_summary(tb.counts),
                "succeeded_attempts": tb.succeeded_attempts,
                "failed_attempts": tb.failed_attempts,
                "retry_attempts": tb.retry_attempts,
                "avg_latency_ms": lat["avg_latency_ms"],
                "p95_latency_ms": lat["p95_latency_ms"],
            }
        )

    recent_attempts: list[JsonValue] = [
        {
            "attempt_id": item[0],
            "request_id": item[1],
            "model": item[12],
            "scope": item[13],
            "kind": item[14],
            "sequence": item[2],
            "outcome": item[5] if item[5] is not None else "running",
            "created_at": item[3],
            "latency_ms": round(item[4] * 1000.0, 1) if item[4] is not None else None,
            "has_usage": item[6],
            "input_tokens": item[7],
            "output_tokens": item[8],
            "total_tokens": item[7] + item[8],
            "cached_input_tokens": item[9],
            "reasoning_tokens": item[11],
        }
        for item in reversed(parsed_rows[-12:])
    ]

    overall_lat = _latency_summary(overall.latencies_ms)
    overview: JsonObject = {
        "requests": len(overall.requests),
        "succeeded_attempts": overall.succeeded_attempts,
        "failed_attempts": overall.failed_attempts,
        "timed_out_attempts": overall.timed_out_attempts,
        "running_attempts": overall.running_attempts,
        "retry_attempts": overall.retry_attempts,
        "success_rate": overall.success_rate(),
        **overall_lat,
        "avg_tokens_per_second": overall.avg_tokens_per_second(),
        "since": since,
        "observed_at": now,
        "bucket_seconds": bucket_seconds,
        "first_attempt_at": first_at,
        "last_attempt_at": last_at,
    }
    return {
        "total": _usage_summary(overall.counts),
        "models": models,
        "overview": overview,
        "series": series,
        "model_metrics": model_metrics,
        "scopes": scopes,
        "recent_attempts": recent_attempts,
    }


def initialize(connection: sqlite3.Connection) -> None:
    """核验模型账本表列，并将上次宿主异常退出时运行中的请求与尝试标记为中断。"""
    connection.execute(
        "SELECT request_id, owner_id, turn_id, kind, model, state, evidence_json "
        "FROM model_requests LIMIT 0"
    )
    connection.execute(
        "SELECT attempt_id, request_id, state, start_json, result_json, error_message "
        "FROM model_attempts LIMIT 0"
    )
    connection.execute(
        "SELECT request_id, request_blob, response_blob, byte_length, created_at "
        "FROM model_debug_traces LIMIT 0"
    )
    connection.execute("SELECT binding, request_id, anchor_json FROM capacity_usage LIMIT 0")
    now = time.time()
    rows: list[tuple[object, ...]] = connection.execute(
        "SELECT start_json FROM model_attempts WHERE result_json IS NULL"
    ).fetchall()
    for row in rows:
        start = decode_start(as_text(row[0]))
        result = AttemptEvidence(
            start,
            "interrupted",
            None,
            FailureEvidence("host_interrupted", "interrupted", message="宿主重启前未取得完整响应"),
            "[]",
            "[]",
            False,
            0,
        )
        raw_body = encode(
            {"response_json": None, "argument_events_json": "[]", "diagnostic_events_json": "[]"}
        ).encode("utf-8")
        metadata = _encode_attempt_metadata(
            result,
            usage_json=None,
            body_digest=hashlib.sha256(raw_body).hexdigest(),
            body_bytes=len(raw_body),
        )
        connection.execute(
            "UPDATE model_attempts SET state='interrupted', result_json=?, "
            "error_type='host_interrupted', error_message=?, finished_at=? WHERE attempt_id=?",
            (metadata, "宿主重启前未取得完整响应", now, start.attempt_id),
        )
    connection.execute(
        "UPDATE model_requests SET state='interrupted', finished_at=? WHERE state='running'",
        (now,),
    )


def decode_request(encoded: str) -> RequestEvidence:
    """将数据库保存的 ``evidence_json`` 解码为 ``RequestEvidence``。"""
    row = _object(encoded)
    scope = _object(encode(row["scope"]))
    kind = row["kind"]
    if kind not in ("generation", "decision"):
        raise StorageError("模型请求种类损坏。", code="invalid_record")
    return RequestEvidence(
        as_text(row["request_id"]),
        RequestScope(
            as_text(scope["owner_id"]),
            as_text(scope["turn_id"]),
            _strings(scope["input_ids"]),
            _strings(scope["material_refs"]),
        ),
        kind,
        as_text(row["model"]),
        as_opt_text(row["materials_json"]),
        as_text(row["compiler"]),
        as_int(row["attempts"], minimum=None),
        as_float(row["attempt_seconds"]),
        as_float(row["total_seconds"]),
        as_opt_text(row["capacity_json"]),
    )


def decode_start(encoded: str) -> AttemptStart:
    """将数据库保存的 ``start_json`` 解码为 ``AttemptStart``。"""
    row = _object(encoded)
    return AttemptStart(
        as_text(row["request_id"]),
        as_text(row["attempt_id"]),
        as_int(row["sequence"], minimum=None),
        as_float(row["deadline"]),
    )


def decode_attempt(encoded: str) -> AttemptEvidence:
    """将数据库保存的尝试元数据解码为 ``AttemptEvidence``（含 ``FailureEvidence.message``）。"""
    row = _object(encoded)
    state = row["state"]
    if state not in ("succeeded", "failed", "timed_out", "cancelled", "interrupted"):
        raise StorageError("模型尝试结果损坏。", code="invalid_record")
    failure = None
    if row["failure"] is not None:
        item = _object(encode(row["failure"]))
        failure = FailureEvidence(
            as_text(item["error_type"]),
            as_text(item["category"]),
            None if item["status_code"] is None else as_int(item["status_code"], minimum=None),
            as_opt_text(item["provider_code"]),
            as_opt_float(item["retry_after_seconds"]),
            as_opt_text(item.get("message")),
        )
    complete = row["diagnostics_complete"]
    unavailable = row["diagnostics_unavailable"]
    if not isinstance(complete, bool) or not isinstance(unavailable, bool):
        raise StorageError("诊断覆盖标记损坏。", code="invalid_record")
    return AttemptEvidence(
        decode_start(encode(row["start"])),
        state,
        as_opt_text(row["response_json"]),
        failure,
        as_opt_text(row["argument_events_json"]),
        as_text(row["diagnostic_events_json"]),
        complete,
        as_int(row["omitted_events"], minimum=None),
        as_opt_float(row["retry_wait_seconds"]),
        as_opt_float(row["diagnostics_expired_at"]),
        unavailable,
        usage_json=as_opt_text(row.get("usage_json")),
    )
