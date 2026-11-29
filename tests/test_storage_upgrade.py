"""验证 v16/v18 -> v19 安全 Copy-Compact 迁移与不支持旧格式的拒绝边界。

严禁使用 ``connection.backup()``。迁移验证覆盖：
- 剥离检查点中 O(N^2) 传递摘要 metadata['evidence']；
- 导出保留媒体到外部 ``media/`` 目录并固定贴纸与手机头像；
- 映射旧 12 态活动到 6 态；
- 保留人工审查链接与评价（human_feedback_links + human_feedback）；
- 丢弃全部自动反思/行为评审/墓碑膨胀表与触发器；
- 升级后自动启用 WAL + auto_vacuum=INCREMENTAL 且文件大幅瘦身；
- 失败或不支持版本绝不篡改原文件。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from pathlib import Path

import pytest

from purrcept_engine.domain.evidence.models import EvidenceSnapshot
from purrcept_engine.domain.model_requests.models import RequestEvidence, RequestScope
from purrcept_engine.domain.notebook.contracts import Document
from purrcept_engine.errors import StorageError
from purrcept_engine.infrastructure.sqlite import evidence as evidence_storage
from purrcept_engine.infrastructure.sqlite import migration
from purrcept_engine.infrastructure.sqlite.store import StorageRetentionPolicy, Store
from purrcept_engine.serialization import encode


def _build_legacy_db(path: Path, *, version: int = 16) -> dict[str, str]:
    """用冻结 v16 DDL 构造含历史膨胀数据、媒体、活动、人工评价和摘要检查点的旧库样本。"""
    statements = json.loads(
        (Path(__file__).parent / "fixtures/schema_v16.json").read_text(encoding="utf-8")
    )
    now = time.time()
    request = RequestEvidence(
        "legacy-req",
        RequestScope("foreground", "turn-1"),
        "generation",
        "openai/legacy",
        '{"payload":{"messages":[{"role":"user","content":"hi"}]}}',
        "legacy-compiler",
        1,
        10,
        10,
    )
    sticker_bytes = b"\x89PNG\r\n\x1a\nsticker-bytes-payload"
    sticker_mid = hashlib.sha256(sticker_bytes).hexdigest()
    avatar_bytes = b"\x89PNG\r\n\x1a\navatar-bytes-payload"
    avatar_mid = hashlib.sha256(avatar_bytes).hexdigest()
    session_bytes = b"\x89PNG\r\n\x1a\nsession-image-payload"
    session_mid = hashlib.sha256(session_bytes).hexdigest()

    bloated_checkpoint: dict[str, object] = {
        "type": "ConversationCheckpoint",
        "history": {
            "type": "ConversationState",
            "messages": [
                {
                    "type": "Message",
                    "role": "user",
                    "content": [
                        {"type": "TextBlock", "text": "旧摘要正文"},
                        {
                            "type": "ImageBlock",
                            "source": {
                                "type": "ImageBytes",
                                "media_type": "image/png",
                                "data": {
                                    "type": "bytes",
                                    "base64": {
                                        "purrcept_media_id": session_mid,
                                        "prefix": "",
                                    },
                                },
                            },
                        },
                    ],
                    "metadata": {
                        "evidence": [
                            "summary:cov-latest",
                            "summary:cov-parent",
                            "summary:cov-grandparent",
                            *(f"input-old-{i}" for i in range(500)),
                        ]
                    },
                },
                {
                    "type": "Message",
                    "role": "assistant",
                    "content": [{"type": "TextBlock", "text": "收到"}],
                },
            ],
            "continuation": None,
            "turn_index": 1,
            "turn_boundaries": [2],
        },
        "reminders": {"type": "ReminderState", "reminders": []},
    }

    hf_snapshot = EvidenceSnapshot(
        evidence_id="human-feedback:rev-1",
        version=1,
        kind="human_feedback",
        text='{"source":"human_feedback","rating":"bad","comment":"保留这条人工评价"}',
        source_json='{"source":"human_feedback","request_id":"rev-1","rating":"bad","comment":"保留这条人工评价"}',
        occurred_at=now - 10,
    )
    fact_snapshot = EvidenceSnapshot(
        evidence_id="fact-doc",
        version=1,
        kind="document",
        text="需要保留的文档事实。",
        source_json="{}",
        occurred_at=now - 20,
    )
    redundant_input_snapshot = EvidenceSnapshot(
        evidence_id="inp-1",
        version=1,
        kind="input",
        text="重复输入副本，迁移时应跳过。",
        source_json="{}",
        occurred_at=now - 30,
    )

    with closing(sqlite3.connect(path)) as conn, conn:
        for statement in statements:
            conn.execute(statement)
        conn.execute(
            "CREATE TABLE IF NOT EXISTS human_feedback_links ("
            "evidence_id TEXT NOT NULL, version INTEGER NOT NULL, "
            "target_kind TEXT NOT NULL, target_id TEXT NOT NULL, created_at REAL NOT NULL, "
            "PRIMARY KEY(evidence_id, version))"
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS stickers ("
            "sticker_id TEXT PRIMARY KEY, tag TEXT NOT NULL UNIQUE, media_id TEXT NOT NULL, "
            "media_type TEXT NOT NULL, digest TEXT NOT NULL UNIQUE, created_at REAL NOT NULL)"
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS phone_profile ("
            "plugin TEXT PRIMARY KEY, media_id TEXT, media_type TEXT, revision INTEGER NOT NULL)"
        )
        conn.execute("PRAGMA application_id=0x50555245")
        conn.execute(f"PRAGMA user_version={version}")

        # 写入真实媒体和大量垃圾 model_bodies（模拟 GB 级膨胀表）
        conn.executemany(
            "INSERT INTO media VALUES(?,?)",
            [
                (sticker_mid, sticker_bytes),
                (avatar_mid, avatar_bytes),
                (session_mid, session_bytes),
            ],
        )
        conn.execute(
            "INSERT INTO stickers VALUES('stk-1','猫猫',?,'image/png','dig-1',?)",
            (sticker_mid, now),
        )
        conn.execute(
            "INSERT INTO phone_profile VALUES('phone',?,'image/png',1)",
            (avatar_mid,),
        )
        conn.execute(
            "INSERT INTO subject_sessions VALUES('foreground',5,?,NULL)",
            (json.dumps(bloated_checkpoint, ensure_ascii=False),),
        )
        conn.execute("INSERT INTO session_media VALUES('foreground',?)", (session_mid,))
        conn.execute(
            "INSERT INTO inputs VALUES('inp-1','console','acc','room','message','ev-1',NULL,NULL,"
            "'hello','2026-10-12T08:00:00+00:00','2026-10-12T08:00:01+00:00',5,'{}',NULL,'fp-1')"
        )
        conn.execute(
            "INSERT INTO actions VALUES("
            "'act-1','cat','pass','completed',?,?, '', NULL, NULL, 'inp-1')",
            (now - 50, now - 49),
        )
        conn.execute(
            "INSERT INTO model_requests VALUES(?,?,'succeeded',?,?)",
            (request.request_id, encode(request), now - 100, now - 99),
        )
        for idx in range(25):
            conn.execute(
                "INSERT INTO model_bodies(kind,id,content_json,digest,original_bytes,"
                "record_digest,summary,created_at,expired_at,expired_reason) "
                "VALUES('request',?,?,'dead-digest',?,'rec-dig','summary',?,?, 'expired')",
                (f"bloat-{idx}", "X" * 20_000, 20_000, now - 500, now - 400),
            )
        conn.execute(
            "INSERT INTO activities VALUES('actv-1','demo','目标','budget_exhausted',1,1,"
            "100,100,NULL,0,0,0,'cmd-1','{}',NULL,?,?,1)",
            (now - 60, now - 50),
        )
        conn.execute(
            "INSERT INTO knowledge_evidence VALUES('human-feedback:rev-1',1,?,1,?)",
            (hf_snapshot.model_dump_json(), now - 10),
        )
        conn.execute(
            "INSERT INTO human_feedback_links VALUES('human-feedback:rev-1',1,'action','act-1',?)",
            (now - 10,),
        )
        conn.execute(
            "INSERT INTO knowledge_evidence VALUES('fact-doc',1,?,1,?)",
            (fact_snapshot.model_dump_json(), now - 20),
        )
        conn.execute(
            "INSERT INTO knowledge_evidence VALUES('inp-1',1,?,1,?)",
            (redundant_input_snapshot.model_dump_json(), now - 30),
        )
        conn.execute(
            "INSERT INTO feedback_deliveries VALUES('supervision','sup-1','{}',?,NULL)",
            (now - 15,),
        )
        conn.execute(
            "INSERT INTO feedback_deliveries VALUES('human_feedback','human-feedback:rev-1',"
            '\'{"rating":"bad"}\',?,NULL)',
            (now - 10,),
        )
        conn.execute("INSERT INTO behavior_reviews VALUES('b-1',1,'{}',1)")
        conn.execute("INSERT INTO pending_knowledge VALUES('fact-doc',1,1,'pending',NULL)")

    return {
        "request_id": request.request_id,
        "sticker_mid": sticker_mid,
        "avatar_mid": avatar_mid,
        "session_mid": session_mid,
    }


def _dump(path: Path) -> tuple[str, ...]:
    with closing(sqlite3.connect(path)) as connection:
        return tuple(connection.iterdump())


@pytest.mark.parametrize("legacy_version", [16, 18])
async def test_copy_compact_migration_compacts_db_exports_media_and_strips_bloat(
    tmp_path: Path, legacy_version: int
) -> None:
    path = tmp_path / "engine.sqlite3"
    refs = _build_legacy_db(path, version=legacy_version)
    size_before = path.stat().st_size

    store = await Store.open(path)
    try:
        # 保留媒体已外置到 <db_dir>/media/，贴纸与头像被固定为 pinned=1。
        assert await store.get_media(refs["sticker_mid"]) is not None
        assert await store.get_media(refs["avatar_mid"]) is not None
        assert await store.get_media(refs["session_mid"]) is not None

        # 业务事实、人工评价与文档快照保留；冗余 input 副本不复制到 evidence_items。
        req = await store.get_request(refs["request_id"])
        assert req is not None and req.request.model == "openai/legacy"
        doc = await store.evidence.get_evidence("fact-doc")
        assert doc is not None and doc.text == "需要保留的文档事实。"
        detail = await store.human_feedback.detail("act-1")
        assert detail is not None and isinstance(detail["feedback"], list)
        assert len(detail["feedback"]) == 1

        # 旧 12 态 budget_exhausted 正确映射为 6 态 paused。
        actv = await store.get_activity("actv-1")
        assert actv is not None and actv.state == "paused"

        # 检查点中的 O(N^2) 传递摘要数组已收敛为 [own] + parent_summary。
        session = await store.get_session("foreground")
        assert session.version == 5 and session.checkpoint_json is not None
        parsed_cp = json.loads(session.checkpoint_json)
        first_meta = parsed_cp["history"]["messages"][0]["metadata"]
        assert first_meta["evidence"] == ["summary:cov-latest"]
        assert first_meta["parent_summary"] == "summary:cov-parent"
    finally:
        await store.close()

    backup = path.with_name(f"engine.sqlite3.v{legacy_version}.bak")
    assert backup.is_file()
    assert not path.with_name(f"engine.sqlite3.v{legacy_version}-backup").exists()
    assert not path.with_name("engine.sqlite3.migrating").exists()
    assert path.stat().st_size < size_before

    with closing(sqlite3.connect(path)) as conn, conn:
        assert conn.execute("PRAGMA user_version").fetchone() == (19,)
        assert conn.execute("PRAGMA journal_mode").fetchone() == ("wal",)
        assert conn.execute("PRAGMA auto_vacuum").fetchone() == (2,)
        assert conn.execute("PRAGMA quick_check").fetchone() == ("ok",)
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        triggers = conn.execute("SELECT name FROM sqlite_master WHERE type='trigger'").fetchall()
        assert triggers == []
        for removed in (
            "model_bodies",
            "retained_body_totals",
            "storage_statistics",
            "model_attempt_diagnostics",
            "summary_dependencies",
            "behavior_reviews",
            "analysis_work",
            "reflection_batches",
            "knowledge_supervision",
            "memories",
            "pending_knowledge",
            "knowledge_cursors",
        ):
            assert removed not in tables
        # 仅保留非 supervision 的投递，冗余 input 副本不入 evidence_items。
        assert conn.execute("SELECT kind FROM feedback_deliveries ORDER BY kind").fetchall() == [
            ("human_feedback",)
        ]
        assert (
            conn.execute("SELECT 1 FROM evidence_items WHERE evidence_id='inp-1'").fetchone()
            is None
        )
        pinned = {r[0]: r[1] for r in conn.execute("SELECT media_id, pinned FROM media").fetchall()}
        assert pinned[refs["sticker_mid"]] == 1
        assert pinned[refs["avatar_mid"]] == 1
        assert pinned[refs["session_mid"]] == 0


@pytest.mark.parametrize("failure", ["invalid_payload", "invalid_request_kind"])
async def test_failed_migration_leaves_legacy_db_untouched_and_cleans_staging(
    tmp_path: Path, failure: str
) -> None:
    path = tmp_path / "engine.sqlite3"
    _build_legacy_db(path, version=18)
    with closing(sqlite3.connect(path)) as conn, conn:
        if failure == "invalid_request_kind":
            payload = json.loads(
                conn.execute("SELECT evidence_json FROM model_requests").fetchone()[0]
            )
            payload["kind"] = "invalid"
            conn.execute("UPDATE model_requests SET evidence_json=?", (json.dumps(payload),))
        else:
            conn.execute("UPDATE knowledge_evidence SET payload_json='{}'")
    before = _dump(path)
    with pytest.raises(StorageError) as failed:
        await Store.open(path)
    assert failed.value.code == "invalid_record"
    assert _dump(path) == before
    assert not path.with_name("engine.sqlite3.migrating").exists()
    with closing(sqlite3.connect(path)) as conn, conn:
        assert conn.execute("PRAGMA user_version").fetchone() == (18,)


async def test_failed_final_swap_keeps_legacy_database_available_for_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """新库落位被拒绝时，原路径上的旧库仍然可以直接重试升级。"""
    path = tmp_path / "engine.sqlite3"
    _build_legacy_db(path, version=18)
    before = _dump(path)
    real_replace = os.replace

    def fail_final_swap(source: str | Path, destination: str | Path) -> None:
        if Path(source) == path.with_name("engine.sqlite3.migrating") and Path(destination) == path:
            raise PermissionError("模拟新库无法落位")
        real_replace(source, destination)

    with monkeypatch.context() as patches:
        patches.setattr(migration.os, "replace", fail_final_swap)
        with pytest.raises(PermissionError, match="模拟新库无法落位"):
            migration.migrate_if_needed(path)
    assert path.is_file()
    assert _dump(path) == before
    assert not path.with_name("engine.sqlite3.migrating").exists()

    store = await Store.open(path)
    await store.close()
    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute("SELECT text FROM inputs WHERE input_id='inp-1'").fetchone() == (
            "hello",
        )
    assert _dump(path.with_name("engine.sqlite3.v18.bak")) == before


async def test_migration_backup_contains_committed_legacy_wal(tmp_path: Path) -> None:
    """即使旧宿主退出前留下 WAL，新库和独立备份也保有最后一次提交。"""
    path = tmp_path / "engine.sqlite3"
    _build_legacy_db(path, version=18)
    script = """
import os
import sqlite3
import sys

db = sqlite3.connect(sys.argv[1])
db.execute("PRAGMA journal_mode=WAL")
db.execute("PRAGMA wal_autocheckpoint=0")
db.execute("UPDATE inputs SET text='committed-in-wal' WHERE input_id='inp-1'")
db.commit()
os._exit(0)
"""
    await asyncio.to_thread(
        subprocess.run, [sys.executable, "-c", script, str(path)], check=True, timeout=15
    )
    assert path.with_name("engine.sqlite3-wal").stat().st_size > 0

    store = await Store.open(path)
    await store.close()
    for candidate in (path, path.with_name("engine.sqlite3.v18.bak")):
        with closing(sqlite3.connect(candidate)) as conn:
            assert conn.execute("SELECT text FROM inputs WHERE input_id='inp-1'").fetchone() == (
                "committed-in-wal",
            )


async def test_automatic_migration_uses_configured_media_retention(tmp_path: Path) -> None:
    """自动升级保留超出旧默认期限、仍处在当前策略内的附件。"""
    path = tmp_path / "engine.sqlite3"
    _build_legacy_db(path, version=18)
    attachments = (("image/png", b"old image"), ("audio/wav", b"old audio"))
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute(
            "INSERT INTO input_processing VALUES ('inp-1', 1, 'processed', '', NULL, ?)",
            (time.time() - 20 * 86400,),
        )
        for ordinal, (media_type, content) in enumerate(attachments):
            mid = hashlib.sha256(content).hexdigest()
            conn.execute("INSERT INTO media VALUES (?, ?)", (mid, content))
            conn.execute(
                "INSERT INTO input_media VALUES ('inp-1', ?, ?, ?, NULL)",
                (ordinal, mid, media_type),
            )
    policy = StorageRetentionPolicy(media_retention_days=30, audio_retention_days=30)
    store = await Store.open(path, retention_policy=policy)
    try:
        for _, content in attachments:
            assert await store.get_media(hashlib.sha256(content).hexdigest()) == content
    finally:
        await store.close()


@pytest.mark.parametrize("version", [12, 13, 14, 15, 999])
async def test_unsupported_format_is_preserved(tmp_path: Path, version: int) -> None:
    path = tmp_path / "engine.sqlite3"
    _build_legacy_db(path, version=16)
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute(f"PRAGMA user_version={version}")
    before = _dump(path)
    with pytest.raises(StorageError) as failed:
        await Store.open(path)
    assert failed.value.code == "unsupported_format" and _dump(path) == before


async def test_migration_resets_legacy_opaque_notebook_work_cursor_and_keeps_valid_v19_cursor(
    tmp_path: Path,
) -> None:
    """v18 -> v19 迁移应重置旧版不透明 notebook_work.cursor，同时保留合法 v19 无状态游标。"""
    path = tmp_path / "engine.sqlite3"
    _build_legacy_db(path, version=18)
    now = time.time()
    valid_cursor = evidence_storage.encode_cursor("notebook:notes:journal/valid.md", 1, 8, 8000)

    legacy_doc = Document(
        path="journal/legacy.md",
        file_version="ver-legacy",
        evidence_id="notebook:notes:journal/legacy.md",
        version=1,
        summary="旧游标笔记",
        updated_at=now - 30,
        generated=False,
        skill=False,
    )
    valid_doc = Document(
        path="journal/valid.md",
        file_version="ver-valid",
        evidence_id="notebook:notes:journal/valid.md",
        version=1,
        summary="新游标笔记",
        updated_at=now - 20,
        generated=False,
        skill=False,
    )
    fresh_doc = Document(
        path="journal/fresh.md",
        file_version="ver-fresh",
        evidence_id="notebook:notes:journal/fresh.md",
        version=1,
        summary="无游标笔记",
        updated_at=now - 10,
        generated=False,
        skill=False,
    )

    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS notebook_documents ("
            "plugin TEXT NOT NULL, path TEXT NOT NULL, file_version TEXT NOT NULL, "
            "payload_json TEXT NOT NULL, PRIMARY KEY(plugin, path))"
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS notebook_work ("
            "plugin TEXT NOT NULL, path TEXT NOT NULL, file_version TEXT NOT NULL, "
            "cursor TEXT, queued_at REAL NOT NULL, changes INTEGER NOT NULL, "
            "next_attempt_at REAL NOT NULL DEFAULT 0, attempts INTEGER NOT NULL DEFAULT 0, "
            "reason TEXT, PRIMARY KEY(plugin, path))"
        )
        for doc, text in (
            (legacy_doc, "旧版不透明游标对应的日记正文。"),
            (valid_doc, "新版无状态游标对应的日记正文内容，足够长以供分页。"),
            (fresh_doc, "尚未开始整理的日记正文。"),
        ):
            snap = EvidenceSnapshot(
                evidence_id=doc.evidence_id,
                version=doc.version,
                kind="notebook",
                text=text,
                source_json=json.dumps({"plugin": "notes", "path": doc.path}),
                occurred_at=doc.updated_at,
            )
            conn.execute(
                "INSERT INTO knowledge_evidence VALUES (?, ?, ?, 1, ?)",
                (snap.evidence_id, snap.version, snap.model_dump_json(), doc.updated_at),
            )
            conn.execute(
                "INSERT INTO notebook_documents VALUES (?, ?, ?, ?)",
                ("notes", doc.path, doc.file_version, doc.model_dump_json()),
            )
        conn.executemany(
            "INSERT INTO notebook_work VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    "notes",
                    legacy_doc.path,
                    legacy_doc.file_version,
                    "cursor:deadbeef123456",
                    now - 30,
                    2,
                    now + 3600,
                    4,
                    "EvidenceInputError: 续读游标不存在或格式无效。",
                ),
                (
                    "notes",
                    valid_doc.path,
                    valid_doc.file_version,
                    valid_cursor,
                    now - 20,
                    1,
                    now + 60,
                    1,
                    "temp",
                ),
                (
                    "notes",
                    fresh_doc.path,
                    fresh_doc.file_version,
                    None,
                    now - 10,
                    1,
                    0.0,
                    0,
                    None,
                ),
            ],
        )

    store = await Store.open(path)
    try:
        pending = {work.document.path: work for work in await store.notebook("notes").pending()}
        assert pending["journal/legacy.md"].cursor is None
        assert pending["journal/legacy.md"].next_attempt_at == 0.0
        assert pending["journal/valid.md"].cursor == valid_cursor
        assert pending["journal/valid.md"].next_attempt_at == pytest.approx(now + 60)
        assert pending["journal/fresh.md"].cursor is None
    finally:
        await store.close()

    with closing(sqlite3.connect(path)) as conn:
        rows = {
            row[0]: row[1:]
            for row in conn.execute(
                "SELECT path, cursor, next_attempt_at, attempts, reason "
                "FROM notebook_work WHERE plugin = 'notes'"
            ).fetchall()
        }
        assert rows["journal/legacy.md"] == (None, 0.0, 0, None)
        assert rows["journal/valid.md"][0] == valid_cursor
        assert rows["journal/valid.md"][1] == pytest.approx(now + 60)
        assert rows["journal/valid.md"][2:] == (1, "temp")
        assert rows["journal/fresh.md"] == (None, 0.0, 0, None)
