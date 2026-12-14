"""真实临时 SQLite 验证 v19 扁平单父摘要资格、CAS、媒体更新与安装事务回滚。"""

from __future__ import annotations

import hashlib
import sqlite3
import time
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path

import pytest
from purrcept_core.models import (
    ConversationCheckpoint,
    ConversationState,
    ImageBlock,
    ImageBytes,
    Message,
    MessageRole,
    ModelContinuation,
    ModelResponse,
    ReminderState,
    SystemReminder,
    TextBlock,
)

from purrcept_engine.domain.context.capacity import GenerationCapacity, assess_capacity
from purrcept_engine.domain.context.checkpoints import decode_checkpoint, encode_checkpoint
from purrcept_engine.domain.context.maintenance import (
    SummaryError,
    SummaryProposal,
    SummarySource,
    build_summary_proposal,
    candidate_checkpoint,
    freeze_summary_source,
    summary_message,
)
from purrcept_engine.domain.model_requests.models import (
    AttemptEvidence,
    AttemptStart,
    RequestEvidence,
    RequestScope,
)
from purrcept_engine.infrastructure.sqlite import maintenance, model_requests, schema, subject
from purrcept_engine.infrastructure.sqlite.media import intern_checkpoint
from purrcept_engine.serialization import encode


@pytest.fixture
def connection(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    database = sqlite3.connect(tmp_path / "maintenance.sqlite3")
    schema.initialize(database)
    try:
        yield database
    finally:
        database.close()


def checkpoint() -> ConversationCheckpoint:
    """六个完整轮次含旧/近期不同媒体，提醒和 continuation 必须完整保留。"""
    messages: list[Message] = []
    boundaries: list[int] = []
    for index in range(6):
        content = (TextBlock("source:" + str(index) + "x" * 500),)
        if index in (0, 5):
            messages.append(Message.user("media"))
            messages.append(
                Message(
                    MessageRole.USER,
                    (*content, ImageBlock(ImageBytes(f"image-{index}".encode(), "image/png"))),
                    metadata={"evidence": ("input-source",)},
                )
            )
        else:
            messages.append(Message.user(content[0].text, metadata={"evidence": ("input-source",)}))
        messages.append(Message.assistant("complete response"))
        boundaries.append(len(messages))
    return ConversationCheckpoint(
        ConversationState(
            tuple(messages),
            turn_index=6,
            turn_boundaries=tuple(boundaries),
            continuation=ModelContinuation("provider", {"cursor": "opaque"}),
        ),
        ReminderState((SystemReminder((TextBlock("unchanged-tail"),)),)),
    )


def saved_source(connection: sqlite3.Connection, *, version: int = 3) -> SummarySource:
    original = checkpoint()
    with connection:
        connection.execute("BEGIN IMMEDIATE")
        stored, media = intern_checkpoint(connection, encode_checkpoint(original))
        connection.execute(
            "INSERT INTO subject_sessions(scope, version, checkpoint_json, active_turn) "
            "VALUES('foreground',?,?,NULL)",
            (version, stored),
        )
        connection.executemany(
            "INSERT INTO session_media VALUES('foreground',?)", ((identity,) for identity in media)
        )
    frozen = freeze_summary_source(original, owner_id="foreground", source_version=version)
    assert frozen is not None
    return frozen


def assessment_payload(value: ConversationCheckpoint) -> dict[str, object]:
    """计量两侧都包含固定前缀和实时尾部，验证摘要缩容效果。"""
    return {
        "model": "same-model",
        "max_tokens": 100,
        "messages": [
            {"role": "system", "content": "fixed " + "z" * 1200},
            *(
                {"role": message.role.value, "content": message.text}
                for message in value.history.messages
            ),
            {"role": "user", "content": "same-dynamic-tail"},
        ],
    }


def proposal(
    connection: sqlite3.Connection,
    source: SummarySource,
    *,
    request_id: str = "summary-request",
    state: str = "succeeded",
    owner: str = "foreground",
) -> SummaryProposal:
    summary = summary_message(source, "实际摘要正文")
    candidate = candidate_checkpoint(source, summary)
    large = GenerationCapacity(100_000, 100)
    candidate_size = assess_capacity(assessment_payload(candidate), large).estimate.input_units
    limits = GenerationCapacity(int(candidate_size / 0.6 / 0.9) + 100, 100)
    before = assess_capacity(assessment_payload(source.checkpoint), limits)
    after = assess_capacity(assessment_payload(candidate), limits)
    reference = "summary:" + source.coverage_id
    req = RequestEvidence(
        request_id,
        RequestScope(owner, reference, material_refs=(reference,)),
        "generation",
        "model",
        '{"payload":{"messages":[]}}',
        "test-compiler",
        1,
        120.0,
        180.0,
    )
    model_requests.begin_request(connection, req)
    start = AttemptStart(request_id, request_id + ":attempt", 1, time.monotonic() + 120)
    model_requests.begin_attempt(connection, start)
    model_requests.finish_attempt(
        connection,
        AttemptEvidence(
            start,
            "succeeded",
            encode(ModelResponse(Message.assistant('{"summary":"实际摘要正文"}'))),
            None,
            "[]",
            "[]",
            True,
            0,
        ),
    )
    model_requests.finish_request(
        connection, request_id, "succeeded" if state == "succeeded" else "failed"
    )
    return build_summary_proposal(
        source, summary, summary_request_id=request_id, before=before, after=after
    )


def test_atomic_install_clears_source_checkpoint_and_updates_session_media(
    connection: sqlite3.Connection,
) -> None:
    """安装成功后清空旧占位检查点，仅固定新会话仍引用的媒体，消除旧媒体锁死。"""
    source = saved_source(connection)
    assert maintenance.reserve_summary(connection, source) == "reserved"
    candidate = proposal(connection, source)
    assert candidate.after.within_budget and not candidate.after.target_met
    assert maintenance.install_summary(connection, candidate) == 4
    current = subject.session(connection, "foreground")
    assert current.version == 4 and current.checkpoint_json is not None
    row = connection.execute(
        "SELECT source_checkpoint_json, summary_request_id, installed_version, parent_coverage_id "
        "FROM summary_attempts"
    ).fetchone()
    assert row == (None, candidate.summary_request_id, 4, None)
    assert candidate.candidate.history.turn_index == 2
    assert candidate.candidate.history.continuation == source.checkpoint.history.continuation
    assert candidate.candidate.reminders == source.checkpoint.reminders
    # 旧轮次中的 image-0 已不再被 session_media 锁定，只剩 image-5。
    old_media = hashlib.sha256(b"image-0").hexdigest()
    recent_media = hashlib.sha256(b"image-5").hexdigest()
    session_media_ids = {
        r[0] for r in connection.execute("SELECT media_id FROM session_media").fetchall()
    }
    assert session_media_ids == {recent_media}
    assert old_media not in session_media_ids


def test_middle_summary_reopens_with_protected_original_media_and_exact_order(
    connection: sqlite3.Connection,
) -> None:
    """区间摘要正式安装后重开库，前置保护轮次、原媒体和近期历史保持可恢复。"""
    original = saved_source(connection)
    source = freeze_summary_source(
        original.checkpoint,
        owner_id="foreground",
        source_version=original.source_version,
        protected_message_indices=(0,),
    )
    assert source is not None and source.start_turn == 1
    assert maintenance.reserve_summary(connection, source) == "reserved"
    candidate = proposal(connection, source)
    assert maintenance.install_summary(connection, candidate) == 4
    database = connection.execute("PRAGMA database_list").fetchone()[2]
    with sqlite3.connect(database) as reopened:
        current = subject.session(reopened, "foreground")
        assert current.checkpoint_json is not None
        restored = decode_checkpoint(current.checkpoint_json)
        assert restored == candidate.candidate
        assert (
            restored.history.messages[: source.start_message]
            == source.checkpoint.history.messages[: source.start_message]
        )
        assert (
            restored.history.messages[source.start_message + 1 :]
            == source.checkpoint.history.messages[source.end_message :]
        )
        assert restored.history.turn_boundaries == (3, 6, 9)
        assert restored.history.turn_index == 3
        assert reopened.execute("SELECT count(*) FROM session_media").fetchone() == (2,)
        assert "旧轮次 2–4" in restored.history.messages[source.start_message].text


@pytest.mark.parametrize("change", ("stale", "busy"))
@pytest.mark.parametrize("middle", (False, True))
def test_reserve_and_install_version_and_idle_are_real_database_gates(
    connection: sqlite3.Connection,
    change: str,
    middle: bool,
) -> None:
    source = saved_source(connection)
    if middle:
        selected = freeze_summary_source(
            source.checkpoint,
            owner_id="foreground",
            source_version=source.source_version,
            protected_message_indices=(0,),
        )
        assert selected is not None and selected.start_turn == 1
        source = selected
    with connection:
        if change == "stale":
            connection.execute("UPDATE subject_sessions SET version=4")
        else:
            connection.execute("UPDATE subject_sessions SET active_turn='active'")
    assert maintenance.reserve_summary(connection, source) == change
    assert connection.execute("SELECT count(*) FROM summary_attempts").fetchone() == (0,)
    with connection:
        connection.execute("UPDATE subject_sessions SET version=3, active_turn=NULL")
    assert maintenance.reserve_summary(connection, source) == "reserved"
    candidate = proposal(connection, source)
    with connection:
        if change == "stale":
            connection.execute("UPDATE subject_sessions SET version=4")
        else:
            connection.execute("UPDATE subject_sessions SET active_turn='active'")
    assert maintenance.install_summary(connection, candidate) is None
    assert connection.execute("SELECT installed_version FROM summary_attempts").fetchone() == (
        None,
    )
    assert subject.session(connection, "foreground").checkpoint_json == encode_checkpoint(
        source.checkpoint
    )


def test_startup_releases_failed_coverage_after_version_and_tail_change(
    connection: sqlite3.Connection,
) -> None:
    source = saved_source(connection)
    assert maintenance.reserve_summary(connection, source) == "reserved"
    changed = replace(
        source.checkpoint,
        reminders=ReminderState((SystemReminder((TextBlock("different-tail"),)),)),
    )
    with connection:
        stored, _ = intern_checkpoint(connection, encode_checkpoint(changed))
        connection.execute("UPDATE subject_sessions SET version=9, checkpoint_json=?", (stored,))
    frozen = freeze_summary_source(changed, owner_id="foreground", source_version=9)
    assert frozen is not None and frozen.coverage_id == source.coverage_id
    with connection:
        maintenance.initialize(connection)
    assert maintenance.reserve_summary(connection, frozen) == "reserved"


@pytest.mark.parametrize(
    "field", ("checkpoint", "protection", "text", "request_owner", "request_state", "capacity")
)
def test_forged_or_failed_candidates_never_replace_committed_history(
    connection: sqlite3.Connection, field: str
) -> None:
    source = saved_source(connection)
    assert maintenance.reserve_summary(connection, source) == "reserved"
    candidate = proposal(
        connection,
        source,
        owner="other" if field == "request_owner" else "foreground",
        state="failed" if field == "request_state" else "succeeded",
    )
    if field == "checkpoint":
        candidate = replace(
            candidate, candidate=replace(candidate.candidate, reminders=ReminderState())
        )
    elif field == "protection":
        candidate = replace(candidate, source=replace(source, protected_turns=1))
    elif field == "text":
        fake = summary_message(source, "不是实际响应正文")
        candidate = replace(candidate, summary=fake, candidate=candidate_checkpoint(source, fake))
    elif field == "capacity":
        candidate = replace(candidate, after=candidate.before)
    with pytest.raises(SummaryError):
        maintenance.install_summary(connection, candidate)
    assert subject.session(connection, "foreground").version == 3
    assert subject.session(connection, "foreground").checkpoint_json == encode_checkpoint(
        source.checkpoint
    )
    assert connection.execute("SELECT installed_version FROM summary_attempts").fetchone() == (
        None,
    )


def test_session_media_failure_rolls_back_summary_install(
    connection: sqlite3.Connection,
) -> None:
    """更新 session_media 失败时整体回滚，会话版本与占位记录不受污染。"""
    source = saved_source(connection)
    assert maintenance.reserve_summary(connection, source) == "reserved"
    candidate = proposal(connection, source)
    connection.execute(
        "CREATE TRIGGER reject_session_media BEFORE INSERT ON session_media "
        "BEGIN SELECT RAISE(ABORT,'synthetic session_media failure'); END"
    )
    with pytest.raises(sqlite3.IntegrityError, match="synthetic session_media"):
        maintenance.install_summary(connection, candidate)
    assert subject.session(connection, "foreground").version == 3
    assert subject.session(connection, "foreground").checkpoint_json == encode_checkpoint(
        source.checkpoint
    )
    assert connection.execute(
        "SELECT installed_version, summary_request_id FROM summary_attempts"
    ).fetchone() == (None, None)
    assert connection.execute("SELECT count(*) FROM session_media").fetchone() == (2,)


def test_flat_parent_summary_lineage_is_recorded_and_validated(
    connection: sqlite3.Connection,
) -> None:
    """多代摘要仅记录直接父 coverage_id，拒绝未安装或版本倒挂的父摘要。"""
    source = saved_source(connection)
    first_coverage = source.coverage_id
    assert maintenance.reserve_summary(connection, source) == "reserved"
    first_prop = proposal(connection, source, request_id="gen-1")
    assert maintenance.install_summary(connection, first_prop) == 4

    # 追加两轮新对话，令第二代摘要覆盖第一代摘要。
    session = subject.session(connection, "foreground")
    assert session.checkpoint_json is not None
    cp = decode_checkpoint(session.checkpoint_json)
    history = cp.history
    extra = (
        Message.user("new turn 1 " * 100),
        Message.assistant("reply 1"),
        Message.user("new turn 2 " * 100),
        Message.assistant("reply 2"),
    )
    expanded = replace(
        cp,
        history=replace(
            history,
            messages=(*history.messages, *extra),
            turn_index=history.turn_index + 2,
            turn_boundaries=(
                *history.turn_boundaries,
                len(history.messages) + 2,
                len(history.messages) + 4,
            ),
        ),
    )
    with connection:
        stored, media = intern_checkpoint(connection, encode_checkpoint(expanded))
        connection.execute(
            "UPDATE subject_sessions SET version=5, checkpoint_json=? WHERE scope='foreground'",
            (stored,),
        )
        connection.execute("DELETE FROM session_media WHERE scope='foreground'")
        connection.executemany(
            "INSERT INTO session_media VALUES('foreground', ?)", ((m,) for m in media)
        )

    second_source = freeze_summary_source(expanded, owner_id="foreground", source_version=5)
    assert second_source is not None
    assert maintenance.reserve_summary(connection, second_source) == "reserved"
    second_prop = proposal(connection, second_source, request_id="gen-2")
    assert maintenance.install_summary(connection, second_prop) == 6

    parent_row = connection.execute(
        "SELECT parent_coverage_id FROM summary_attempts WHERE coverage_id = ?",
        (second_source.coverage_id,),
    ).fetchone()
    assert parent_row == (first_coverage,)

    # 第二代摘要消息 metadata['evidence'] 不再 O(N^2) 传递堆积。
    assert second_prop.summary.metadata is not None
    ev_list = second_prop.summary.metadata.get("evidence")
    assert ev_list == ("summary:" + second_source.coverage_id,)
    assert second_prop.summary.metadata.get("parent_summary") == "summary:" + first_coverage

    # 若父摘要版本号倒挂（大于冻结来源版本），必须拒绝。
    with connection:
        connection.execute(
            "DELETE FROM summary_attempts WHERE coverage_id = ?", (second_source.coverage_id,)
        )
        connection.execute(
            "UPDATE summary_attempts SET installed_version = 99 WHERE coverage_id = ?",
            (first_coverage,),
        )
        connection.execute(
            "UPDATE subject_sessions SET version = 5, checkpoint_json = ? WHERE scope='foreground'",
            (stored,),
        )
    with pytest.raises(SummaryError, match="更新"):
        maintenance.reserve_summary(connection, second_source)
