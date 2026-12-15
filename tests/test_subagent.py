"""用离线模型和真实宿主核对子代理的权限、执行回执和重启边界。"""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import subprocess
import tomllib
from contextlib import closing
from pathlib import Path

import pytest
from purrcept_core.models import (
    Message,
    MessageRole,
    ModelEventSink,
    ModelRequest,
    ModelResponse,
    ToolCallBlock,
)
from pydantic import BaseModel

from purrcept_engine import EngineConfig, EngineHost
from purrcept_engine.app.onboarding import PLUGIN_GUIDES
from purrcept_engine.domain.activities.models import ActivityRecord
from purrcept_engine.infrastructure.sqlite.schema import initialize
from purrcept_engine.infrastructure.sqlite.store import Store
from purrcept_engine.plugin_system import (
    CapabilityDeclaration,
    Catalog,
    ObjectDeclaration,
)
from purrcept_engine.plugins.subagent import factory
from purrcept_engine.plugins.subagent.policy import Profile, Settings, select_tools


def test_configuration_and_guide(tmp_path: Path) -> None:
    guide = next(item for item in PLUGIN_GUIDES if item.entry == "subagent")
    snippet = tomllib.loads(guide.toml_snippet)["plugins"][0]
    blueprint = factory.prepare(snippet["instance_id"], snippet["config"], tmp_path)
    assert [a.definition for a in blueprint.activities] == [
        "subagent.research",
        "subagent.draft",
        "subagent.custom",
    ]
    assert {r.model for r in blueprint.model_requirements} == {"main"}
    blueprint = factory.prepare(
        "worker", {"model": "main", "profiles": {"proof": {"model": "editor"}}}, tmp_path
    )
    assert {r.alias: r.model for r in blueprint.model_requirements} == {
        "research": "main",
        "draft": "main",
        "custom": "main",
        "proof": "editor",
    }
    assert blueprint.activities[-1].definition == "worker.proof"


def test_permissions_include_frozen_declarations_and_resist_aliases() -> None:
    class Empty(BaseModel):
        pass

    targets = {
        "subject": ("activity", "view_image"),
        "x:qq": (
            "send",
            "send_sticker",
            "send_bilibili",
            "poke",
            "react",
            "recall",
            "mute",
            "unmute",
            "forward",
            "compose_forward",
            "qzone_list",
            "read",
        ),
        "x:chat": ("send", "set_avatar"),
        "x:microphone": ("speak",),
        "x:live2d": ("apply",),
        "x:bed": ("rest",),
        "console": ("output",),
        "phone": ("tap", "swipe", "input_text", "key", "open_app"),
        "x:computer": (
            "command",
            "command_task",
            "read_file",
            "write_file",
            "edit_file",
            "list_dir",
            "search_files",
        ),
        "x:codex": ("run",),
        "x:notebook": (
            "search",
            "read",
            "tree",
            "file_info",
            "write",
            "edit",
            "append",
            "mkdir",
            "delete",
        ),
        "x:browser": ("open", "read", "search", "type"),
        "x:bilibili": ("watch",),
        "x:meme": ("search", "favorite"),
        "x:clock": ("read", "set_alarm"),
    }
    objects = (
        ObjectDeclaration("subject", "me", "主体"),
        *(
            ObjectDeclaration(
                identity,
                "alias_" + identity.split(":")[-1] if ":" in identity else identity,
                identity,
                "subject",
            )
            for identity in targets
            if identity != "subject"
        ),
    )
    catalog = Catalog(
        objects,
        tuple(
            CapabilityDeclaration(target + "." + n, target, n, n, Empty, 5, "示例")
            for target, names in targets.items()
            for n in names
        ),
    )
    paths = list(catalog.bindings)
    settings = Settings(denied_capabilities=["*.set_alarm"])

    def allowed(
        name: str,
        requested: list[str] | None = None,
        cfg: Settings = settings,
        profile: Profile | None = None,
    ) -> set[str]:
        return {
            b.path
            for b in select_tools(catalog, cfg, name, profile or Profile(), requested).values()
        }

    research = allowed("research", paths)
    assert research == {
        "me.view_image",
        "me.alias_clock.read",
        "me.alias_meme.search",
        "me.alias_bilibili.watch",
        *("me.alias_browser." + n for n in ("open", "read", "search")),
        *("me.alias_notebook." + n for n in ("search", "read", "tree", "file_info")),
    }
    assert allowed("draft", paths) == research | {
        "me.alias_notebook." + n for n in ("edit", "write", "mkdir", "append")
    }
    custom = allowed("custom", paths)
    assert "me.alias_qq.read" in custom
    assert all(
        p not in custom
        for p in paths
        if any(
            x in p
            for x in (
                "alias_computer",
                "alias_codex",
                "phone.",
                "alias_microphone",
                "alias_bed",
                "alias_live2d",
                "alias_chat",
                "console",
                "activity",
                "set_alarm",
            )
        )
    )
    assert {p for p in custom if "alias_qq" in p} == {"me.alias_qq.read"}
    admin = Settings(
        allowed_high_risk_capabilities=[
            "me.alias_computer.command",
            "me.alias_computer.read_file",
            "me.phone.tap",
            "me.alias_qq.send",
            "me.activity",
        ]
    )
    assert allowed("custom", admin.allowed_high_risk_capabilities, admin) == {
        "me.alias_computer.command",
        "me.alias_computer.read_file",
        "me.phone.tap",
    }
    assert allowed("custom", paths, profile=Profile(capabilities=["me.view_image"])) == {
        "me.view_image"
    }
    assert allowed("custom", []) == set()


class _Backend:
    def __init__(self) -> None:
        self.foreground: asyncio.Queue[ModelRequest] = asyncio.Queue()
        self.requests: asyncio.Queue[tuple[ModelRequest, asyncio.Future[ModelResponse]]] = (
            asyncio.Queue()
        )

    async def generate(
        self, request: ModelRequest, *, model: str, emit: ModelEventSink | None = None
    ) -> ModelResponse:
        if model == "openai/main":
            await self.foreground.put(request)
            return ModelResponse(Message.assistant("已收到"))
        result = asyncio.get_running_loop().create_future()
        await self.requests.put((request, result))
        return await result

    async def next(self) -> tuple[ModelRequest, asyncio.Future[ModelResponse]]:
        async with asyncio.timeout(6):
            return await self.requests.get()


def _host(tmp_path: Path, backend: _Backend, **settings: object) -> EngineHost:
    config = EngineConfig.validate(
        {
            "host": {"data_dir": tmp_path / "state"},
            "models": {
                name: {
                    "model": "openai/" + name,
                    "api_base": "http://127.0.0.1:1/v1",
                    "context_window": 60000,
                    "max_output_tokens": 1200,
                }
                for name in ("main", "worker")
            },
            "subject": {
                "foreground": "main",
            },
            "plugins": [
                {"instance_id": "clock", "entry": "clock"},
                {
                    "instance_id": "notes",
                    "entry": "notebook",
                    "config": {"notebook_dir": "notes", "seed_examples": False},
                },
                {
                    "instance_id": "subagent",
                    "entry": "subagent",
                    "config": {"model": "worker", **settings},
                },
            ],
        },
        base_dir=tmp_path,
    )
    return EngineHost(config, generation_backends={"worker": backend, "main": backend})


async def _state(host: EngineHost, identity: str, expected: str) -> ActivityRecord:
    async with asyncio.timeout(8):
        while True:
            current = await host.query_activity(identity)
            if current and current.state == expected:
                return current
            await asyncio.sleep(0.01)


def _calls(*calls: ToolCallBlock) -> ModelResponse:
    return ModelResponse(Message(MessageRole.ASSISTANT, calls))


async def test_real_tools_and_evidence_delivery(tmp_path: Path) -> None:
    backend = _Backend()
    host = _host(tmp_path, backend)
    await host.start()
    try:
        assert "subagent.custom" in host.catalog.instructions
        result = await host.invoke(
            "me.activity", {"command": "start", "definition": "subagent.draft", "goal": "保存草稿"}
        )
        identity = json.loads(result.result_json or "")["command"]["activity_id"]
        first, reply = await backend.next()
        names = {spec.name for spec in first.tools}
        assert {"me-clock-read", "me-notebook-write"} <= names
        assert "me-console-output" not in names
        reply.set_result(
            _calls(
                ToolCallBlock("a", "me-console-output", arguments={"text": "伪造"}),
                ToolCallBlock(
                    "b",
                    "me-notebook-write",
                    arguments={"path": " ./MeMoRy\\p.md", "content": "越权"},
                ),
                ToolCallBlock(
                    "c", "me-notebook-write", arguments={"path": "draft.md", "content": "已核对"}
                ),
            )
        )
        second, reply = await backend.next()
        assert first.instructions == second.instructions
        results = [m.text for m in second.messages if m.role == MessageRole.TOOL]
        assert (
            len(results) == 3
            and "授权" in results[0]
            and "memory/" in results[1]
            and "confirmed" in results[2]
        )
        assert (tmp_path / "notes/draft.md").read_text(encoding="utf8") == "已核对"
        assert not (tmp_path / "notes/memory/p.md").exists()
        reply.set_result(
            ModelResponse(Message.assistant("核心结论：草稿已保存。来源：draft.md。未决缺口：无。"))
        )
        current = await _state(host, identity, "completed")
        with sqlite3.connect(tmp_path / "state/engine.sqlite3") as db:
            payload = json.loads(
                db.execute(
                    "SELECT payload_json FROM activity_feedback WHERE activity_id=? "
                    "AND kind='completed'",
                    (identity,),
                ).fetchone()[0]
            )
            assert "draft.md" in payload["summary"] and "entries" not in payload
            work = json.loads(current.work_json)
            assert (payload["evidence_ref"], payload["evidence_version"]) == (
                work["evidence_ref"],
                work["evidence_version"],
            )
            snapshot = json.loads(
                db.execute(
                    "SELECT payload_json FROM evidence_items WHERE evidence_id=? AND version=?",
                    (work["evidence_ref"], work["evidence_version"]),
                ).fetchone()[0]
            )
            entries = json.loads(snapshot["text"])["entries"]
            assert [e["state"] for e in entries if "path" in e] == [
                "rejected",
                "rejected",
                "confirmed",
            ]
            assert entries[-2]["arguments"] == {
                "path": "draft.md",
                "content": "已核对",
                "draft_only": True,
            }
            assert entries[-2]["action_id"] in results[2]
        async with asyncio.timeout(8):
            while True:
                foreground = await backend.foreground.get()
                material = "\n".join(m.text for m in foreground.messages)
                if payload["evidence_ref"] in material:
                    assert payload["summary"] in material and '"entries"' not in material
                    break
    finally:
        await host.close()


async def test_adjust_pause_resume_and_reconcile(tmp_path: Path) -> None:
    backend = _Backend()
    host = _host(tmp_path, backend)
    await host.start()
    try:
        command = await host.control_activity(
            "start",
            definition="subagent.custom",
            goal="写一次",
            instructions="先留草稿",
            capabilities=["me.notebook.append"],
        )
        identity = command.activity_id
        _, reply = await backend.next()
        reply.set_result(
            _calls(
                ToolCallBlock(
                    "one", "me-notebook-append", arguments={"path": "one.md", "content": "写一次"}
                )
            )
        )
        await backend.next()
        await host.control_activity(
            "adjust",
            activity_id=identity,
            goal="查时间",
            instructions="仅读取时钟",
            capabilities=["me.clock.read", "me.console.output"],
        )
        adjusted, reply = await backend.next()
        assert [s.name for s in adjusted.tools] == ["me-clock-read"]
        assert "仅读取时钟" in adjusted.messages[-1].text
        assert "one.md" in str(adjusted.messages)
        await host.control_activity("pause", activity_id=identity)
        reply.set_result(_calls(ToolCallBlock("skip", "me-clock-read")))
        paused = await _state(host, identity, "paused")
        await host.control_activity("resume", activity_id=identity)
        resumed, _ = await backend.next()
        assert "one.md" in str(resumed.messages)
        assert paused.run_generation + 1 == (await _state(host, identity, "running")).run_generation
    finally:
        await host.close()
    before = (tmp_path / "notes/one.md").read_bytes()
    rebuilt = _host(tmp_path, backend)
    await rebuilt.start()
    try:
        result = await rebuilt.invoke("me.activity", {"command": "resume", "activity_id": identity})
        notice = json.loads(result.result_json or "")
        assert notice["decision_required"] and notice["reconciliation"]["stopped"]
        assert (
            json.loads(notice["reconciliation"]["evidence_json"])["evidence_ref"]
            == "subagent:" + identity
        )
        assert backend.requests.empty() and (tmp_path / "notes/one.md").read_bytes() == before
        decision = await rebuilt.execute(
            "from world import me\n"
            f"return await me.activity(command='resume', activity_id={identity!r})",
            presented_call_ids=frozenset({result.calls[0].call_id}),
        )
        assert decision.state == "completed"
        restored, _ = await backend.next()
        assert "one.md" in str(restored.messages)
        assert [s.name for s in restored.tools] == ["me-clock-read"]
        await rebuilt.control_activity("end", activity_id=identity)
        await _state(rebuilt, identity, "ended")
        assert (tmp_path / "notes/one.md").read_bytes() == before
    finally:
        await rebuilt.close()


@pytest.mark.parametrize("times_out", [False, True])
async def test_exhaustion_and_failure_deliver_partial_evidence(
    tmp_path: Path, times_out: bool
) -> None:
    backend = _Backend()
    host = _host(tmp_path, backend, max_steps=1, step_timeout_seconds=0.7 if times_out else 10)
    await host.start()
    try:
        cmd = await host.control_activity("start", definition="subagent.research", goal="核对时间")
        _, reply = await backend.next()
        if not times_out:
            reply.set_result(_calls(ToolCallBlock("clock", "me-clock-read")))
        await _state(host, cmd.activity_id, "failed" if times_out else "paused")
        with sqlite3.connect(tmp_path / "state/engine.sqlite3") as db:
            kind, body = db.execute(
                "SELECT kind,payload_json FROM activity_feedback WHERE activity_id=?",
                (cmd.activity_id,),
            ).fetchone()
            assert kind == ("failed" if times_out else "needs_decision")
            payload = json.loads(body)
            assert payload["steps"] == 1 and payload["evidence_ref"] and payload["summary"]
            if not times_out:
                assert "action_id" in payload["last_result"]
    finally:
        await host.close()


@pytest.mark.parametrize("version", [16, 17])
async def test_existing_activity_rows_migrate_losslessly(tmp_path: Path, version: int) -> None:
    path = tmp_path / "old.sqlite3"
    with closing(sqlite3.connect(path)) as db, db:
        legacy = Path(__file__).with_name("fixtures") / "schema_v16.json"
        historical = json.loads(legacy.read_text(encoding="utf8"))
        if version == 16:
            for statement in historical:
                db.execute(statement)
        else:
            initialize(db)
            # 用历史 DDL 建立 17 库相同的活动表，其余账本沿用现行结构。
            for table in ("activity_commands", "activities"):
                db.execute(f"DROP TABLE {table}")
            for statement in historical:
                if statement.startswith(
                    ("CREATE TABLE activities (", "CREATE TABLE activity_commands (")
                ):
                    db.execute(statement)
        db.execute(f"PRAGMA user_version={version}")
        db.execute("PRAGMA application_id=0x50555245")
        db.execute(
            "INSERT INTO activities VALUES ('a','legacy','旧目标','paused',2,1,60,9,"
            "NULL,0,0,0,'c','{}',NULL,1,2,1)"
        )
        db.execute(
            "INSERT INTO activity_commands VALUES ('c','a','start','legacy','旧目标',NULL,NULL,"
            "'explicit','starting',1,1,'confirmed',1,NULL,2,'running',1,NULL,NULL)"
        )
        db.commit()
    migrated = await Store.open(path)
    await migrated.close()
    reopened = await Store.open(path)
    try:
        record = await reopened.get_activity("a")
        command = await reopened.get_activity_command("c")
        assert record and command and record.options_json == command.options_json == "{}"
        assert record.goal == command.goal == "旧目标" and record.used_seconds == 9
        assert record.version == 2 and command.applied
    finally:
        await reopened.close()
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


async def test_draft_cannot_follow_junction_into_memory(tmp_path: Path) -> None:
    backend = _Backend()
    host = _host(tmp_path, backend)
    await host.start()
    link = tmp_path / "notes" / "drafts"
    try:
        memory = tmp_path / "notes" / "memory"
        memory.mkdir(exist_ok=True)
        if os.name == "nt":
            await asyncio.to_thread(
                subprocess.run,
                ["cmd.exe", "/c", "mklink", "/J", str(link), str(memory)],
                capture_output=True,
                check=True,
            )
        else:
            link.symlink_to(memory, target_is_directory=True)
        command = await host.control_activity("start", definition="subagent.draft", goal="保存草稿")
        _, reply = await backend.next()
        reply.set_result(
            _calls(
                ToolCallBlock(
                    "link",
                    "me-notebook-write",
                    arguments={"path": "drafts/attempt.md", "content": "测试", "draft_only": False},
                )
            )
        )
        request, reply = await backend.next()
        assert "protected_memory" in next(
            m.text for m in request.messages if m.role == MessageRole.TOOL
        )
        assert not (memory / "attempt.md").exists()
        reply.set_result(ModelResponse(Message.assistant("路径位于整理区，未写入。")))
        await _state(host, command.activity_id, "completed")
    finally:
        await host.close()
        if link.is_symlink():
            link.unlink()
        elif link.is_junction():
            link.rmdir()
