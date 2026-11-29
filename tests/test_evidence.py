"""临时 SQLite 验证 v19 原文证据版本、无状态游标、唤醒计划与规范输入透明合成。"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest

from purrcept_engine.domain.evidence.models import (
    EvidenceConflict,
    EvidenceInputError,
    EvidencePage,
    EvidenceSnapshot,
    WakeupPlan,
)
from purrcept_engine.domain.inputs.models import (
    InputSource,
    InputSubmission,
    MediaReference,
)
from purrcept_engine.errors import StorageError
from purrcept_engine.infrastructure.sqlite import evidence as ledger
from purrcept_engine.infrastructure.sqlite import inputs as input_storage
from purrcept_engine.infrastructure.sqlite import media as media_storage
from purrcept_engine.infrastructure.sqlite import schema as schema_storage


@pytest.fixture
def connection(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    database = sqlite3.connect(tmp_path / "evidence.sqlite3")
    schema_storage.initialize(database)
    try:
        yield database
    finally:
        database.close()


def _snapshot(
    identity: str = "source",
    text: str = "我喜欢茶，也不喝咖啡。",
    *,
    kind: str = "document",
    version: int = 1,
    occurred_at: float = 10.0,
) -> EvidenceSnapshot:
    return EvidenceSnapshot(
        evidence_id=identity,
        version=version,
        kind=kind,
        text=text,
        source_json='{"adapter":"console","conversation":"local"}',
        occurred_at=occurred_at,
    )


def _page(
    connection: sqlite3.Connection,
    identity: str = "source",
    text: str = "我喜欢茶，也不喝咖啡。",
    *,
    max_chars: int = 8000,
) -> EvidencePage:
    ledger.put_evidence(connection, _snapshot(identity, text))
    return ledger.read_evidence(connection, identity, max_chars=max_chars)


def test_same_source_facts_are_idempotent_and_conflicts_do_not_overwrite(
    connection: sqlite3.Connection,
) -> None:
    source = _snapshot()
    assert ledger.put_evidence(connection, source) == ledger.put_evidence(connection, source)
    with pytest.raises(EvidenceConflict):
        ledger.put_evidence(connection, _snapshot(text="冲突正文"))
    ledger.revoke_evidence(connection, source.evidence_id, source.version)
    assert not ledger.put_evidence(connection, source).valid
    assert ledger.get_evidence(connection, source.evidence_id) is None
    assert ledger.get_evidence(connection, source.evidence_id, include_inactive=True) is not None


def test_same_transaction_media_validation_and_corrupt_disk_rejection(
    connection: sqlite3.Connection, tmp_path: Path
) -> None:
    content = b"original-media"
    identity = hashlib.sha256(content).hexdigest()
    snapshot = _snapshot().model_copy(
        update={"media": (MediaReference(identity, "image/png", len(content)),)}
    )
    with pytest.raises(StorageError):
        ledger.put_evidence(connection, snapshot)
    assert ledger.get_evidence(connection, "source") is None
    with connection:
        connection.execute("BEGIN IMMEDIATE")
        media_storage.put_media(connection, content, media_type="image/png")
        ledger.put_evidence_in_transaction(connection, snapshot)
    assert ledger.get_evidence(connection, "source") == snapshot
    with pytest.raises(RuntimeError):
        ledger.put_evidence_in_transaction(connection, _snapshot("outside"))
    broken = _snapshot("bad-length").model_copy(
        update={"media": (MediaReference(identity, "image/png", len(content) + 1),)}
    )
    with pytest.raises(StorageError):
        ledger.put_evidence(connection, broken)

    # 磁盘文件被篡改后，校验读取必须拒绝而不是返回坏数据。
    media_file = tmp_path / "media" / identity[:2] / f"{identity}.png"
    assert media_file.is_file()
    media_file.write_bytes(b"corrupted-disk-bytes")
    with pytest.raises(StorageError, match="摘要不符"):
        media_storage.read_media(connection, identity)


def test_stateless_cursor_resolves_saved_snapshot_and_changes_page_width(
    connection: sqlite3.Connection,
) -> None:
    first = _page(connection, text="abcdefghijkl", max_chars=4)
    assert first.next_cursor is not None
    assert first.next_cursor.startswith("cursor:")
    ledger.put_evidence(connection, _snapshot(text="changed new version", version=2))
    second = ledger.read_evidence_cursor(connection, first.next_cursor, max_chars=5)
    assert second.text == "efghi" and second.snapshot is not None and second.snapshot.version == 1
    assert ledger.read_evidence_cursor(connection, first.next_cursor, max_chars=5) == second
    with pytest.raises(EvidenceInputError):
        ledger.read_evidence_cursor(connection, "cursor:unknown")


@pytest.mark.parametrize("limit", (-1, 0, True))
def test_negative_sql_limit_cannot_make_pending_plans_unbounded(
    connection: sqlite3.Connection, limit: int
) -> None:
    with pytest.raises(EvidenceInputError):
        ledger.pending_plans(connection, limit=limit)


def test_wakeup_plan_lifecycle_and_revocation_guard(connection: sqlite3.Connection) -> None:
    page = _page(connection)
    assert page.slice is not None
    plan = WakeupPlan(
        id="later", due=time.time() + 60, reason="检查实际结果", evidence=page.slice.slice_ref
    )
    assert ledger.plan_wakeup(connection, plan) == plan
    assert ledger.pending_plans(connection, due_before=time.time()) == ()
    assert len(ledger.pending_plans(connection)) == 1
    assert ledger.resolve_plan(connection, "later", "已有真实结果", "source").state == "completed"
    assert not ledger.pending_plans(connection)
    ledger.revoke_evidence(connection, "source", 1)
    with pytest.raises(EvidenceConflict):
        ledger.plan_wakeup(connection, plan.model_copy(update={"id": "invalid"}))


def test_cursor_replays_original_version_after_new_snapshot(connection: sqlite3.Connection) -> None:
    first = _page(connection, text="abcdef", max_chars=3)
    assert first.slice is not None and first.next_cursor is not None
    ledger.put_evidence(connection, _snapshot(text="new-version", version=2))
    second = ledger.read_evidence(connection, "source", cursor=first.next_cursor, max_chars=3)
    assert second.text == "def" and second.snapshot is not None and second.snapshot.version == 1
    assert second == ledger.read_evidence(
        connection, "source", cursor=first.next_cursor, max_chars=3
    )
    with pytest.raises(EvidenceInputError):
        ledger.read_evidence(connection, "another", cursor=first.next_cursor, max_chars=3)


def test_structured_page_never_splits_a_json_entry(connection: sqlite3.Connection) -> None:
    source = _snapshot(text="").model_copy(update={"items_json": '[{"text":"一"},{"text":"二"}]'})
    ledger.put_evidence(connection, source)
    first = ledger.read_evidence(connection, "source", max_chars=16)
    assert first.slice is not None and first.slice.unit == "items"
    assert json.loads(first.text) == [{"text": "一"}]
    assert first.next_cursor is not None
    assert json.loads(
        ledger.read_evidence(connection, "source", cursor=first.next_cursor, max_chars=16).text
    ) == [{"text": "二"}]
    assert ledger.read_slice(connection, first.slice.slice_ref).text == '[{"text": "一"}]'
    with pytest.raises(EvidenceInputError, match="单个结构化条目"):
        ledger.read_evidence(connection, "source", max_chars=2)


def test_record_document_and_canonical_input_synthesis_avoid_duplication(
    connection: sqlite3.Connection,
) -> None:
    """规范输入不重复写入 evidence_items，读取与撤销仍完全兼容。"""
    now = datetime(2026, 10, 12, 8, 0, tzinfo=UTC)
    sub = InputSubmission(
        source=InputSource("console", "local", "room", "message", "evt-1"),
        text="来自规范输入表的原文",
        occurred_at=now,
        received_at=now,
    )
    with connection:
        connection.execute("BEGIN IMMEDIATE")
        admission = input_storage.admit_in_transaction(
            connection,
            sub,
            max_inputs=16,
            max_input_bytes=1024 * 1024,
            logical_bytes=input_storage.input_logical_bytes(sub),
        )

    assert connection.execute("SELECT count(*) FROM evidence_items").fetchone() == (0,)
    synthesized = ledger.get_evidence(connection, admission.input_id)
    assert synthesized is not None
    assert synthesized.kind == "input" and synthesized.text == "来自规范输入表的原文"
    page = ledger.read_evidence(connection, admission.input_id, max_chars=5)
    assert page.text == "来自规范输" and page.slice is not None
    assert ledger.read_slice(connection, page.slice.slice_ref).text == "来自规范输"

    # 撤销规范输入后写入轻量无效标记，get_evidence 默认返回 None。
    ledger.revoke_evidence(connection, admission.input_id, 1)
    assert ledger.get_evidence(connection, admission.input_id) is None
    inactive = ledger.get_evidence(connection, admission.input_id, include_inactive=True)
    assert inactive is not None and not inactive.valid

    # record_document 为稳定文档幂等分配递增版本。
    doc_v1 = ledger.record_document(connection, _snapshot("doc:notes", "第一版"))
    assert doc_v1.version == 1
    assert ledger.record_document(connection, _snapshot("doc:notes", "第一版")) == doc_v1
    doc_v2 = ledger.record_document(connection, _snapshot("doc:notes", "第二版"))
    assert doc_v2.version == 2
