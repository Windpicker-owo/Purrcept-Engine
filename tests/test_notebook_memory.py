"""验证 Notebook 后台增量 CRUD 记忆整理闭环、工具安全边界与恢复语义。"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime
from pathlib import Path

import pytest
from purrcept_core.models import (
    Message,
    MessageRole,
    ModelError,
    ModelEventSink,
    ModelRequest,
    ModelResponse,
    SystemInstruction,
    ToolCallBlock,
    ToolResultBlock,
    ToolSpec,
)
from purrcept_core.models.tools import ToolSet

from purrcept_engine import EngineConfig, EngineHost, InputSource, InputSubmission
from purrcept_engine.app.assembly import EvidenceAccess
from purrcept_engine.app.notebook_resources import NotebookAccess
from purrcept_engine.domain.context.capacity import CapacityError
from purrcept_engine.domain.evidence.models import EvidenceSnapshot
from purrcept_engine.domain.model_requests.service import RequestBudget
from purrcept_engine.domain.notebook.contracts import Publication
from purrcept_engine.domain.notebook.settings import EmbeddingSettings
from purrcept_engine.errors import StorageError
from purrcept_engine.infrastructure.sqlite.store import Store
from purrcept_engine.plugins.notebook import Notebook, NotebookError, NotebookRegistrationError
from purrcept_engine.plugins.notebook_memory import ConsolidationSettings, NotebookMemory

type ScriptStep = Callable[[tuple[Message, ...], tuple[str, ...]], ModelResponse]


async def observe_progress() -> None:
    """让事件循环推进一次磁盘或数据库后台调度。"""
    await asyncio.sleep(0.01)


def _tool_call(call_id: str, name: str, **arguments: object) -> Message:
    """构造带单个工具调用的助手消息。"""
    return Message(
        MessageRole.ASSISTANT,
        (ToolCallBlock(call_id, name, arguments=arguments),),  # type: ignore[arg-type]
    )


def _last_tool_payload(messages: tuple[Message, ...]) -> tuple[dict[str, object], bool]:
    """提取最近一条工具返回消息的 JSON 载荷与 is_error 标记。"""
    last = messages[-1]
    assert last.role is MessageRole.TOOL
    block = last.content[0]
    assert isinstance(block, ToolResultBlock)
    text = "".join(item.text for item in block.content if hasattr(item, "text"))  # type: ignore[union-attr]
    return json.loads(text), block.is_error


class ScriptedModel:
    """按轮次脚本驱动后台 CRUD 工具调用的确定性模型替身。"""

    supports_images = False

    def __init__(self, steps: list[ScriptStep] | None = None) -> None:
        self.steps: list[ScriptStep] = list(steps or [])
        self.requests: list[tuple[Message, ...]] = []
        self.tool_names: list[tuple[str, ...]] = []
        self.entered = asyncio.Event()
        self.release: asyncio.Event | None = None

    async def generate(
        self,
        instructions: tuple[SystemInstruction, ...],
        messages: tuple[Message, ...],
        *,
        batch_id: str,
        sources: tuple[str, ...],
        budget: RequestBudget,
        tools: ToolSet | tuple[ToolSpec, ...] | None = None,
    ) -> ModelResponse:
        budget.claim()
        assert instructions and batch_id
        self.requests.append(messages)
        if isinstance(tools, ToolSet):
            self.tool_names.append(tuple(spec.name for spec in tools.specs))
        elif tools is not None:
            self.tool_names.append(tuple(spec.name for spec in tools))
        else:
            self.tool_names.append(())
        self.entered.set()
        if self.release is not None:
            await self.release.wait()
        if not self.steps:
            return ModelResponse(Message.assistant("整理完成。"))
        step = self.steps.pop(0)
        return step(messages, sources)


@pytest.fixture
async def resources(
    tmp_path: Path,
) -> AsyncIterator[tuple[Store, Notebook, NotebookAccess, ScriptedModel]]:
    store = await Store.open(tmp_path / "engine.sqlite3")
    access = NotebookAccess(store.notebook("notes"), store.evidence, None)
    model = ScriptedModel()
    notebook = Notebook(
        tmp_path / "notes",
        EvidenceAccess(store.evidence, 8000),
        instance_id="notes",
        store=access,
        model=model,
        seed_examples=False,
    )
    await notebook.start()
    try:
        yield store, notebook, access, model
    finally:
        await notebook.close()
        await access.close()
        await store.close()


def test_consolidation_settings_defaults_and_optional_model() -> None:
    """验证整理配置具备合理默认值，且未填 model 时不抛校验错误。"""
    settings = ConsolidationSettings()
    assert settings.batch_seconds == 300.0
    assert settings.batch_changes == 8
    assert settings.max_rounds == 10
    assert settings.model is None

    enabled_without_model = ConsolidationSettings(enabled=True, model="   ")
    assert enabled_without_model.enabled is True
    assert enabled_without_model.model is None


async def test_enabled_without_model_falls_back_gracefully(
    resources: tuple[Store, Notebook, NotebookAccess, ScriptedModel],
) -> None:
    """启用整理但未绑定模型时，降级为 disabled 并记录可读提示，不中断索引同步。"""
    _, notebook, access, _ = resources
    worker = NotebookMemory(notebook, access, None, ConsolidationSettings(enabled=True))
    await worker.start()
    try:
        snap = worker.snapshot()
        assert snap["state"] == "disabled"
        assert snap["consolidation_enabled"] is False
        assert isinstance(snap["last_error"], str) and "consolidation.model" in snap["last_error"]
    finally:
        await worker.close()


async def test_append_serializes_and_reuses_document_snapshot(
    resources: tuple[Store, Notebook, NotebookAccess, ScriptedModel], tmp_path: Path
) -> None:
    """并发追加不丢段落，重复读取同内容不制造多余快照或整理队列。"""
    _, notebook, access, _ = resources
    results = await asyncio.gather(
        *(notebook.append(f"随笔-{number}", timestamp=False) for number in range(12))
    )
    path = f"journal/{datetime.now().astimezone():%Y-%m-%d}.md"
    text = (tmp_path / "notes" / path).read_text(encoding="utf-8")
    assert all(f"随笔-{number}" in text for number in range(12))
    assert all(result["path"] == path for result in results)
    first = await notebook.read(path)
    second = await notebook.read(path)
    assert first["evidence_version"] == second["evidence_version"] == 12
    work = await access.pending()
    assert len(work) == 1 and work[0].changes == 12
    with sqlite3.connect(tmp_path / "engine.sqlite3") as connection:
        assert connection.execute("SELECT count(*) FROM evidence_items").fetchone() == (12,)


async def test_overflow_empty_and_unsafe_append_leave_original(
    resources: tuple[Store, Notebook, NotebookAccess, ScriptedModel], tmp_path: Path
) -> None:
    _, notebook, _, _ = resources
    await notebook.append("原始内容", path="daily.md")
    original = (tmp_path / "notes/daily.md").read_bytes()
    for content, path in [
        (" ", "daily.md"),
        ("内容", "../escape.md"),
        ("内容", "attachments/a.md"),
        ("内容", "CON.md"),
        ("文" * 30_000, "daily.md"),
    ]:
        with pytest.raises(NotebookError):
            await notebook.append(content, path)
    assert (tmp_path / "notes/daily.md").read_bytes() == original


async def test_layered_index_search_and_move_remove_ghosts(
    resources: tuple[Store, Notebook, NotebookAccess, ScriptedModel],
) -> None:
    _, notebook, access, _ = resources
    await notebook.write("ordinary.md", "---\nsummary: 共同经历\n---\n主体记下喝茶。\n秘密细节。")
    await notebook.write("skill.md", "---\ndescription: 操作时使用\n---\n秘密技能。")
    material = await notebook.prepare_request()
    assert "秘密细节" not in str(material) and "秘密技能" not in str(material)
    assert "共同经历" in str(material["notes_index"])
    assert "skill.md" in str(material["skills"])
    items = (await notebook.search("喝茶"))["items"]
    assert isinstance(items, list) and len(items) == 1
    page = await notebook.read("ordinary.md")
    assert isinstance(page["version"], str)
    await notebook.move("ordinary.md", "moved.md", expected_version=page["version"])
    assert "ordinary.md" not in str((await notebook.search("喝茶"))["items"])
    moved = await notebook.read("moved.md")
    assert isinstance(moved["version"], str)
    await notebook.delete("moved.md", expected_version=moved["version"])
    assert (await notebook.search("喝茶"))["items"] == []
    assert {document.path for document in await access.documents()} == {"skill.md"}


async def test_crud_tools_create_list_search_read_patch_append_move_delete(
    resources: tuple[Store, Notebook, NotebookAccess, ScriptedModel], tmp_path: Path
) -> None:
    """完整验证 9 个 CRUD 工具中的创建、列举、检索、按需读取、局部补丁、追加、移动与删除。"""
    _, notebook, access, model = resources
    await notebook.append("小雨喜欢喝乌龙茶，我们正在推进 Purrcept 开源项目，另外旧计划已作废。")
    source = (await access.pending())[0]
    original_source = (tmp_path / "notes" / source.document.path).read_bytes()

    # 预先放一篇无关的记忆页，验证首轮提示仅含目录大纲、不含全文，且随后可被删除。
    await notebook.mkdir("memory/archive")
    await notebook.write(
        "memory/archive/obsolete.md", "---\nsummary: 过时草稿\n---\n这是旧计划秘密正文。"
    )
    await notebook.synchronize()

    observed_tool_results: list[tuple[dict[str, object], bool]] = []

    def step1_inspect_and_create(
        messages: tuple[Message, ...], sources: tuple[str, ...]
    ) -> ModelResponse:
        del sources
        initial = json.loads(messages[0].text)
        # 首轮不包含既有记忆页正文，仅提供目录大纲与 S1 短编号。
        assert "这是旧计划秘密正文" not in messages[0].text
        assert initial["source_pages"][0]["alias"] == "S1"
        assert any(
            item["path"] == "memory/archive/obsolete.md" for item in initial["memory_outline"]
        )
        return ModelResponse(
            Message(
                MessageRole.ASSISTANT,
                (
                    ToolCallBlock("c1", "list_memories", arguments={"prefix": "memory"}),
                    ToolCallBlock(
                        "c2",
                        "create_memory",
                        arguments={
                            "path": "memory/projects/purrcept.md",
                            "summary": "Purrcept 开源项目进展",
                            "content": "- 正在推进 Purrcept 开源重构。",
                            "sources": ["S1"],
                        },
                    ),
                ),
            )
        )

    def step2_search_and_read(
        messages: tuple[Message, ...], sources: tuple[str, ...]
    ) -> ModelResponse:
        del sources
        payload, is_error = _last_tool_payload(messages)
        observed_tool_results.append((payload, is_error))
        assert is_error is False and payload["created"] is True
        return ModelResponse(
            Message(
                MessageRole.ASSISTANT,
                (
                    ToolCallBlock(
                        "c3", "search_memories", arguments={"query": "Purrcept", "limit": 5}
                    ),
                    ToolCallBlock(
                        "c4", "read_memory", arguments={"path": "memory/projects/purrcept.md"}
                    ),
                    ToolCallBlock(
                        "c5", "read_memory", arguments={"path": "memory/archive/obsolete.md"}
                    ),
                ),
            )
        )

    def step3_patch_append_move_delete(
        messages: tuple[Message, ...], sources: tuple[str, ...]
    ) -> ModelResponse:
        del sources
        payload, is_error = _last_tool_payload(messages)
        observed_tool_results.append((payload, is_error))
        assert is_error is False
        # read_memory 不向模型暴露 64 位 SHA-256 哈希。
        assert "version" not in payload
        return ModelResponse(
            Message(
                MessageRole.ASSISTANT,
                (
                    ToolCallBlock(
                        "c6",
                        "patch_memory",
                        arguments={
                            "path": "memory/projects/purrcept.md",
                            "old_text": "开源重构",
                            "new_text": "开源架构重构",
                            "summary": "Purrcept 开源架构重构",
                            "add_sources": ["S1"],
                        },
                    ),
                    ToolCallBlock(
                        "c7",
                        "append_memory",
                        arguments={
                            "path": "memory/projects/purrcept.md",
                            "content": "- 小雨喜欢喝乌龙茶。",
                            "add_sources": ["S1"],
                        },
                    ),
                    ToolCallBlock(
                        "c8",
                        "move_memory",
                        arguments={
                            "src": "memory/projects/purrcept.md",
                            "dest": "memory/projects/purrcept-overhaul.md",
                        },
                    ),
                    ToolCallBlock(
                        "c9",
                        "delete_memory",
                        arguments={
                            "path": "memory/archive/obsolete.md",
                            "reason": "旧计划已作废",
                        },
                    ),
                ),
            )
        )

    def step4_finish(messages: tuple[Message, ...], sources: tuple[str, ...]) -> ModelResponse:
        del sources
        payload, is_error = _last_tool_payload(messages)
        observed_tool_results.append((payload, is_error))
        assert is_error is False and payload["deleted"] is True
        return ModelResponse(Message.assistant("已按需增量整理记忆。"))

    model.steps = [
        step1_inspect_and_create,
        step2_search_and_read,
        step3_patch_append_move_delete,
        step4_finish,
    ]
    worker = NotebookMemory(
        notebook, access, model, ConsolidationSettings(enabled=True, model="test")
    )
    await worker.consolidate((source,))

    assert len(model.requests) == 4
    assert set(model.tool_names[0]) == {
        "list_memories",
        "search_memories",
        "read_memory",
        "create_memory",
        "patch_memory",
        "append_memory",
        "move_memory",
        "delete_memory",
        "defer_work",
    }
    assert await access.pending() == ()
    assert await access.publications() == ()
    assert (tmp_path / "notes" / source.document.path).read_bytes() == original_source
    assert not (tmp_path / "notes/memory/archive/obsolete.md").exists()
    assert not (tmp_path / "notes/memory/projects/purrcept.md").exists()

    final_text = (tmp_path / "notes/memory/projects/purrcept-overhaul.md").read_text(
        encoding="utf-8"
    )
    assert "summary: Purrcept 开源架构重构" in final_text
    assert "- 正在推进 Purrcept 开源架构重构。\n- 小雨喜欢喝乌龙茶。" in final_text
    assert final_text.count("- slice:") == 1
    assert "## 来源\n- slice:" in final_text


async def test_patch_conflict_and_unread_errors_allow_in_turn_recovery(
    resources: tuple[Store, Notebook, NotebookAccess, ScriptedModel], tmp_path: Path
) -> None:
    """未先读取或文件被外部改写时，工具返回可恢复错误，模型可在同轮重新读取并成功修补。"""
    _, notebook, access, model = resources
    await notebook.mkdir("memory/people")
    await notebook.write("memory/people/小雨.md", "---\nsummary: 小雨\n---\n- 喜欢绿茶。\n")
    await notebook.append("小雨说现在改喝乌龙茶了。")

    target_file = tmp_path / "notes/memory/people/小雨.md"

    def step1_patch_without_read(
        messages: tuple[Message, ...], sources: tuple[str, ...]
    ) -> ModelResponse:
        del messages, sources
        return ModelResponse(
            _tool_call(
                "c1",
                "patch_memory",
                path="memory/people/小雨.md",
                old_text="绿茶",
                new_text="乌龙茶",
            )
        )

    def step2_read_after_rejection(
        messages: tuple[Message, ...], sources: tuple[str, ...]
    ) -> ModelResponse:
        del sources
        payload, is_error = _last_tool_payload(messages)
        assert is_error is True and "read_memory" in str(payload["error"])
        return ModelResponse(_tool_call("c2", "read_memory", path="memory/people/小雨.md"))

    def step3_external_edit_then_stale_patch(
        messages: tuple[Message, ...], sources: tuple[str, ...]
    ) -> ModelResponse:
        del sources
        payload, is_error = _last_tool_payload(messages)
        assert is_error is False and "绿茶" in str(payload["content"])
        # 模拟外部编辑器在模型读取之后改写了文件。
        target_file.write_text(
            "---\nsummary: 小雨\n---\n- 喜欢绿茶（外部备注）。\n", encoding="utf-8"
        )
        return ModelResponse(
            _tool_call(
                "c3",
                "patch_memory",
                path="memory/people/小雨.md",
                old_text="绿茶",
                new_text="乌龙茶",
                add_sources=["S1"],
            )
        )

    def step4_reread_after_conflict(
        messages: tuple[Message, ...], sources: tuple[str, ...]
    ) -> ModelResponse:
        del sources
        payload, is_error = _last_tool_payload(messages)
        assert is_error is True and "版本冲突" in str(payload["error"])
        return ModelResponse(_tool_call("c4", "read_memory", path="memory/people/小雨.md"))

    def step5_patch_with_latest(
        messages: tuple[Message, ...], sources: tuple[str, ...]
    ) -> ModelResponse:
        del sources
        payload, is_error = _last_tool_payload(messages)
        assert is_error is False and "外部备注" in str(payload["content"])
        return ModelResponse(
            _tool_call(
                "c5",
                "patch_memory",
                path="memory/people/小雨.md",
                old_text="喜欢绿茶（外部备注）",
                new_text="改喝乌龙茶（外部备注）",
                add_sources=["S1"],
            )
        )

    def step6_done(messages: tuple[Message, ...], sources: tuple[str, ...]) -> ModelResponse:
        del sources
        payload, is_error = _last_tool_payload(messages)
        assert is_error is False and payload["changed"] is True
        return ModelResponse(Message.assistant("冲突已恢复并更新完成。"))

    model.steps = [
        step1_patch_without_read,
        step2_read_after_rejection,
        step3_external_edit_then_stale_patch,
        step4_reread_after_conflict,
        step5_patch_with_latest,
        step6_done,
    ]
    worker = NotebookMemory(
        notebook, access, model, ConsolidationSettings(enabled=True, model="test")
    )
    await worker.consolidate(await access.pending())

    assert await access.pending() == ()
    content = target_file.read_text(encoding="utf-8")
    assert "改喝乌龙茶（外部备注）" in content and "- slice:" in content


async def test_guardrails_reject_outside_memory_unknown_alias_and_unread_delete(
    resources: tuple[Store, Notebook, NotebookAccess, ScriptedModel], tmp_path: Path
) -> None:
    """工具严守 memory/ 写入边界、合法短编号映射与删除前必读要求。"""
    _, notebook, access, model = resources
    await notebook.mkdir("memory")
    await notebook.write("memory/keep.md", "---\nsummary: 保留\n---\n- 保留正文。\n")
    await notebook.append("需要核对的笔记。")

    errors: list[str] = []

    def step1_bad_calls(messages: tuple[Message, ...], sources: tuple[str, ...]) -> ModelResponse:
        del messages, sources
        return ModelResponse(
            Message(
                MessageRole.ASSISTANT,
                (
                    ToolCallBlock(
                        "b1",
                        "create_memory",
                        arguments={
                            "path": "journal/forged.md",
                            "summary": "越界",
                            "content": "不应写入",
                            "sources": ["S1"],
                        },
                    ),
                    ToolCallBlock(
                        "b2",
                        "create_memory",
                        arguments={
                            "path": "memory/bad-source.md",
                            "summary": "未知来源",
                            "content": "不应写入",
                            "sources": ["S99"],
                        },
                    ),
                    ToolCallBlock(
                        "b3",
                        "delete_memory",
                        arguments={"path": "memory/keep.md", "reason": "未读先删"},
                    ),
                ),
            )
        )

    def step2_verify_and_stop(
        messages: tuple[Message, ...], sources: tuple[str, ...]
    ) -> ModelResponse:
        del sources
        for msg in messages[-3:]:
            assert msg.role is MessageRole.TOOL
            block = msg.content[0]
            assert isinstance(block, ToolResultBlock) and block.is_error is True
            errors.append(msg.text)
        return ModelResponse(Message.assistant("确认无需修改。"))

    model.steps = [step1_bad_calls, step2_verify_and_stop]
    worker = NotebookMemory(
        notebook, access, model, ConsolidationSettings(enabled=True, model="test")
    )
    await worker.consolidate(await access.pending())

    assert len(errors) == 3
    assert "memory/" in errors[0]
    assert "未知来源编号" in errors[1]
    assert "read_memory" in errors[2]
    assert not (tmp_path / "notes/journal/forged.md").exists()
    assert not (tmp_path / "notes/memory/bad-source.md").exists()
    assert (tmp_path / "notes/memory/keep.md").exists()
    assert await access.pending() == ()


async def test_defer_work_postpones_with_reason_and_max_rounds_guards_runaway_loop(
    resources: tuple[Store, Notebook, NotebookAccess, ScriptedModel],
) -> None:
    """defer_work 显式暂缓并保留待办；超过 max_rounds 仍未结束时也安全暂缓。"""
    _, notebook, access, model = resources
    await notebook.append("上下文尚未完整，等待补充。")

    model.steps = [
        lambda _m, _s: ModelResponse(_tool_call("d1", "defer_work", reason="等待对方确认具体日期"))
    ]
    worker = NotebookMemory(
        notebook, access, model, ConsolidationSettings(enabled=True, model="test")
    )
    await worker.consolidate(await access.pending())
    pending = await access.pending()
    assert len(pending) == 1 and pending[0].next_attempt_at > 0

    # 测试失控循环触达 max_rounds=2 时安全停止并暂缓。
    await notebook.append("追加一条新内容重置待办。")
    model.steps = [
        lambda _m, _s: ModelResponse(_tool_call("r1", "list_memories")),
        lambda _m, _s: ModelResponse(_tool_call("r2", "list_memories")),
    ]
    bounded = NotebookMemory(
        notebook, access, model, ConsolidationSettings(enabled=True, model="test", max_rounds=2)
    )
    await bounded.consolidate(await access.pending())
    pending_after = await access.pending()
    assert len(pending_after) == 1 and pending_after[0].next_attempt_at > 0


async def test_model_error_preserves_redacted_message_and_logs_traceback(
    resources: tuple[Store, Notebook, NotebookAccess, ScriptedModel],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """模型调用失败时保留脱敏后的真实报错文本与堆栈，不再退化为孤立异常类名。"""
    _, notebook, access, model = resources
    await notebook.append("触发报错诊断的测试笔记。")

    def fail_with_secret(_m: tuple[Message, ...], _s: tuple[str, ...]) -> ModelResponse:
        raise ModelError("上游鉴权失败：Bearer sk-secret1234567890abcdef 超出额度")

    model.steps = [fail_with_secret]
    worker = NotebookMemory(
        notebook, access, model, ConsolidationSettings(enabled=True, model="test")
    )
    with caplog.at_level("WARNING"):
        await worker.consolidate(await access.pending())

    assert worker.state == "cooldown"
    assert worker.last_error is not None
    assert "ModelError:" in worker.last_error
    assert "超出额度" in worker.last_error
    assert "sk-secret1234567890abcdef" not in worker.last_error
    assert any(record.exc_info is not None for record in caplog.records)


async def test_source_changes_during_generation_reject_late_publication(
    resources: tuple[Store, Notebook, NotebookAccess, ScriptedModel], tmp_path: Path
) -> None:
    """整理期间源笔记发生新写入时，放弃过期版本的写入，保留新版本立即可整理。"""
    _, notebook, access, model = resources
    await notebook.append("原本的计划。")
    old = (await access.pending())[0]
    model.release = asyncio.Event()
    model.steps = [
        lambda _m, _s: ModelResponse(
            _tool_call(
                "c1",
                "create_memory",
                path="memory/people/小雨.md",
                summary="旧计划",
                content="- 原本的计划。",
                sources=["S1"],
            )
        )
    ]
    worker = NotebookMemory(
        notebook, access, model, ConsolidationSettings(enabled=True, model="test")
    )
    task = asyncio.create_task(worker.consolidate((old,)))
    await model.entered.wait()
    await notebook.append("计划已经改期。")
    model.release.set()
    await task

    assert not (tmp_path / "notes/memory/people/小雨.md").exists()
    current = (await access.pending())[0]
    assert current.document.file_version != old.document.file_version
    assert current.next_attempt_at == 0


async def test_successive_append_retains_historical_provenance_and_deduplicates(
    resources: tuple[Store, Notebook, NotebookAccess, ScriptedModel], tmp_path: Path
) -> None:
    """连续多批增量追加保留历史来源，且重复条目幂等不产生冗余写入。"""
    _, notebook, access, model = resources
    worker = NotebookMemory(
        notebook, access, model, ConsolidationSettings(enabled=True, model="test")
    )

    await notebook.append("初次一起喝茶。")
    model.steps = [
        lambda _m, _s: ModelResponse(
            _tool_call(
                "c1",
                "create_memory",
                path="memory/people/小雨.md",
                summary="小雨喜欢喝茶",
                content="- 小雨与主体一起喝过茶。",
                sources=["S1"],
            )
        ),
        lambda _m, _s: ModelResponse(Message.assistant("已创建。")),
    ]
    await worker.consolidate(await access.pending())
    first_text = (tmp_path / "notes/memory/people/小雨.md").read_text(encoding="utf-8")
    old_source = first_text.rsplit("\n## 来源\n", 1)[-1].strip()

    await notebook.append("后来约定周末一起看书。")
    model.steps = [
        lambda _m, _s: ModelResponse(
            _tool_call(
                "c2",
                "append_memory",
                path="memory/people/小雨.md",
                content="- 周末约好看书，仍待完成。",
                add_sources=["S1"],
            )
        ),
        lambda _m, _s: ModelResponse(Message.assistant("已增量追加。")),
    ]
    await worker.consolidate(await access.pending())
    second_text = (tmp_path / "notes/memory/people/小雨.md").read_text(encoding="utf-8")
    assert old_source in second_text and second_text.count("- slice:") == 2
    assert "- 小雨与主体一起喝过茶。\n- 周末约好看书，仍待完成。" in second_text

    # 再次尝试追加相同内容应幂等跳过，不改版本也不追加冗余来源。
    version_before = (await notebook.read("memory/people/小雨.md"))["version"]
    await notebook.append("再次提及周末看书。")
    model.steps = [
        lambda _m, _s: ModelResponse(
            _tool_call(
                "c3",
                "append_memory",
                path="memory/people/小雨.md",
                content="- 周末约好看书，仍待完成。",
                add_sources=["S1"],
            )
        ),
        lambda _m, _s: ModelResponse(Message.assistant("无新事实。")),
    ]
    await worker.consolidate(await access.pending())
    assert (await notebook.read("memory/people/小雨.md"))["version"] == version_before
    assert await access.pending() == ()


async def test_blog_no_op_finishes_cleanly_without_creating_memory(
    resources: tuple[Store, Notebook, NotebookAccess, ScriptedModel], tmp_path: Path
) -> None:
    """草稿无需入库时模型不调用工具直接结束即可结案。"""
    _, notebook, access, model = resources
    await notebook.mkdir("blog")
    await notebook.write("blog/surf-picks.md", "随手分享今天看到的三个链接。")
    worker = NotebookMemory(
        notebook, access, model, ConsolidationSettings(enabled=True, model="test")
    )
    model.steps = [lambda _m, _s: ModelResponse(Message.assistant("仅普通分享，无需沉淀记忆。"))]
    await worker.consolidate(await access.pending())
    assert await access.pending() == () and await access.publications() == ()
    assert not (tmp_path / "notes/memory").exists()
    material = json.loads(model.requests[0][0].text)
    assert material["source_pages"][0]["source"]["path"] == "blog/surf-picks.md"


async def test_legacy_fragments_remain_searchable_without_filling_notes_index(
    resources: tuple[Store, Notebook, NotebookAccess, ScriptedModel], tmp_path: Path
) -> None:
    """旧日期碎片保留检索能力，但不会挤占自动摘要目录；任意清晰主题记忆页均优先展示。"""
    _, notebook, _, _ = resources
    memory = tmp_path / "notes/memory"
    memory.mkdir()
    for number in range(65):
        (memory / f"2026-11-16-surf-{number}.md").write_text("旧冲浪记录", encoding="utf-8")
    await notebook.mkdir("blog")
    for number in range(6):
        await notebook.write(f"blog/surf-{number}.md", f"草稿正文 {number}")
    await notebook.mkdir("memory/people")
    await notebook.write("memory/people/小雨.md", "- 小雨喜欢喝茶。")
    await notebook.mkdir("memory/projects")
    await notebook.write("memory/projects/purrcept.md", "- 开源引擎重构。")
    await notebook.write("ordinary.md", "共同经历。")

    material = await notebook.prepare_request()
    index = material["notes_index"]
    assert isinstance(index, list)
    paths = [str(note["path"]) for note in index if isinstance(note, dict)]
    assert set(paths[:2]) == {"memory/people/小雨.md", "memory/projects/purrcept.md"}
    assert "ordinary.md" in paths
    assert len(paths) == 7 and sum(path.startswith("blog/") for path in paths) == 4
    assert material["notes_truncated"] is True
    assert "2026-11-16-surf-" in str((await notebook.search("旧冲浪记录", path="memory"))["items"])


async def test_optional_vectors_never_return_a_file_changed_during_query(
    resources: tuple[Store, Notebook, NotebookAccess, ScriptedModel],
    tmp_path: Path,
) -> None:
    """向量检索等待期间若磁盘文件被外部改写，不能返回过期版本命中。"""

    class Embedding:
        model_id = "isolated-space"

        def __init__(self) -> None:
            self.entered = asyncio.Event()
            self.release = asyncio.Event()

        async def embed(self, texts: tuple[str, ...]) -> tuple[tuple[float, ...], ...]:
            if texts == ("unseen-query",):
                self.entered.set()
                await self.release.wait()
            return tuple((1.0, 0.0) for _ in texts)

    store, notebook, _, _ = resources
    embedding = Embedding()
    settings = EmbeddingSettings(
        model="openai/offline", model_id=embedding.model_id, api_base="https://embedding.invalid/v1"
    )
    access = NotebookAccess(store.notebook("notes"), store.evidence, settings, embedding=embedding)
    notebook_with_vectors = Notebook(
        tmp_path / "notes",
        EvidenceAccess(store.evidence, 8000),
        instance_id="notes",
        store=access,
        seed_examples=False,
    )
    await notebook.write("daily.md", "查询之前的正文。")
    await access.maintain_index()
    task = asyncio.create_task(notebook_with_vectors.search("unseen-query"))
    try:
        await embedding.entered.wait()
        (tmp_path / "notes/daily.md").write_text("查询等待期间外部已修改。", encoding="utf-8")
        embedding.release.set()
        result = await task
        assert result["items"] == [] and result["semantic_pending"] == 1
        assert (await access.status())["semantic_enabled"] is True
    finally:
        embedding.release.set()
        await asyncio.gather(task, return_exceptions=True)
        await notebook_with_vectors.close()
        await access.close()


async def test_external_edit_reconciles_and_instances_are_isolated(
    resources: tuple[Store, Notebook, NotebookAccess, ScriptedModel], tmp_path: Path
) -> None:
    store, notebook, access, _ = resources
    await notebook.write("daily.md", "最初的笔记。")
    (tmp_path / "notes/daily.md").write_text("外部修改后的喝茶约定。", encoding="utf-8")
    await notebook.synchronize()
    assert (await access.pending())[0].changes == 2
    assert (await notebook.search("喝茶"))["items"]
    other = NotebookAccess(store.notebook("other"), store.evidence, None)
    assert await other.search("喝茶") == ()
    (tmp_path / "notes/daily.md").unlink()
    await notebook.synchronize()
    assert await access.pending() == ()
    assert await access.search("喝茶") == ()


async def test_explicit_source_is_delivered_with_short_aliases(
    resources: tuple[Store, Notebook, NotebookAccess, ScriptedModel],
) -> None:
    """显式引用的 slice 证据随 S2 短编号交付，未引用交互不自动注入。"""
    store, notebook, access, model = resources
    for identity in ("referenced", "unrelated"):
        await store.evidence.put_evidence(
            EvidenceSnapshot(
                evidence_id=identity,
                version=1,
                kind="input",
                text=identity,
                source_json="{}",
                occurred_at=1.0,
            )
        )
    quoted = await store.evidence.read_evidence("referenced")
    assert quoted.slice is not None
    await notebook.append("喝茶的原文依据：" + quoted.slice.slice_ref)
    model.steps = [lambda _m, _s: ModelResponse(Message.assistant("已审阅。"))]
    worker = NotebookMemory(
        notebook, access, model, ConsolidationSettings(enabled=True, model="test")
    )
    await worker.consolidate(await access.pending())
    delivered = json.loads(model.requests[0][0].text)["source_pages"]
    assert {page["alias"] for page in delivered} == {"S1", "S2"}
    assert {page["id"] for page in delivered} == {
        "referenced",
        f"notebook:notes:journal/{datetime.now().astimezone():%Y-%m-%d}.md",
    }


async def test_recovery_only_observes_publication_without_replaying(
    resources: tuple[Store, Notebook, NotebookAccess, ScriptedModel],
    tmp_path: Path,
) -> None:
    """启动恢复仅按磁盘实际哈希结算未确认发布，不重放写入。"""
    _, notebook, access, model = resources
    written = await notebook.append("已发布的真实笔记。", path="daily.md")
    assert isinstance(written["version"], str)
    await access.intend(
        Publication(
            identity="confirmed",
            path="daily.md",
            expected_version=None,
            result_version=written["version"],
        )
    )
    await access.intend(
        Publication(
            identity="unknown",
            path="missing.md",
            expected_version=None,
            result_version="not-an-actual-hash",
        )
    )
    worker = NotebookMemory(notebook, access, model, ConsolidationSettings())
    await worker.start()
    await worker.close()
    assert await access.publications() == ()
    assert not (tmp_path / "notes/missing.md").exists() and not model.requests
    with sqlite3.connect(tmp_path / "engine.sqlite3") as connection:
        assert dict(connection.execute("SELECT identity,state FROM notebook_publications")) == {
            "confirmed": "confirmed",
            "unknown": "unknown",
        }


async def test_registration_failure_keeps_actual_file_and_requires_reconciliation(
    tmp_path: Path,
) -> None:
    """数据库登记失败保留真实文件；恢复扫描只对账，不重复追加。"""

    class Broken(EvidenceAccess):
        async def record_document(self, snapshot: EvidenceSnapshot) -> EvidenceSnapshot:
            raise StorageError("合成接管背压。", code="store_busy")

    store = await Store.open(tmp_path / "engine.sqlite3")
    access = NotebookAccess(store.notebook("notes"), store.evidence, None)
    notebook = Notebook(
        tmp_path / "notes",
        Broken(store.evidence, 8000),
        instance_id="notes",
        store=access,
        seed_examples=False,
    )
    await notebook.start()
    try:
        with pytest.raises(NotebookRegistrationError) as failure:
            await notebook.append("只能出现一次。", path="daily.md")
        assert isinstance(failure.value.__cause__, StorageError)
        assert (tmp_path / "notes/daily.md").read_text(encoding="utf-8").count(
            "只能出现一次。"
        ) == 1
        notebook.evidence = EvidenceAccess(store.evidence, 8000)
        await notebook.synchronize()
        assert len(await access.pending()) == 1
    finally:
        await notebook.close()
        await access.close()
        await store.close()


async def test_host_worker_action_and_next_foreground_share_only_notebook_files(
    tmp_path: Path,
) -> None:
    """真实 Host/Worker 写笔记，后台 CRUD 工具整理后，下一轮前台动态目录自动可见。"""

    class Backend:
        def __init__(self, *, organize: bool = False) -> None:
            self.organize = organize
            self.requests: list[ModelRequest] = []

        async def generate(
            self, request: ModelRequest, *, model: str, emit: ModelEventSink | None = None
        ) -> ModelResponse:
            del model, emit
            self.requests.append(request)
            if not self.organize:
                return ModelResponse(Message.assistant("内部思考结束。"))
            assert {tool.name for tool in request.tools} >= {
                "create_memory",
                "patch_memory",
                "append_memory",
            }
            if len(request.messages) == 1:
                return ModelResponse(
                    _tool_call(
                        "call-create",
                        "create_memory",
                        path="memory/people/小雨.md",
                        summary="与小雨喝茶的共同经历。",
                        content="- 与小雨一起喝过茶。",
                        sources=["S1"],
                    )
                )
            return ModelResponse(Message.assistant("已沉淀小雨的记忆页。"))

    declaration = {
        "kind": "generation",
        "model": "openai/offline",
        "api_key": "synthetic",
        "api_base": "http://127.0.0.1:9999/v1",
        "context_window": 100_000,
        "max_output_tokens": 1000,
    }
    config = EngineConfig.validate(
        {
            "host": {"data_dir": tmp_path / "state"},
            "console": False,
            "models": {"main": declaration, "organize": declaration},
            "subject": {
                "foreground": "main",
            },
            "plugins": [
                {
                    "instance_id": "notes",
                    "entry": "notebook",
                    "config": {
                        "notebook_dir": "notes",
                        "seed_examples": False,
                        "consolidation": {
                            "enabled": True,
                            "model": "organize",
                            "batch_changes": 1,
                            "scan_seconds": 0.01,
                        },
                    },
                }
            ],
        },
        base_dir=tmp_path,
    )
    foreground, organize = Backend(), Backend(organize=True)
    host = EngineHost(config, generation_backends={"main": foreground, "organize": organize})
    await host.start()
    try:
        action = await host.execute(
            'from world import me\nawait me.notebook.append(content="今天和小雨一起喝茶。")'
        )
        assert action.state == "completed"
        async with asyncio.timeout(10):
            while not (tmp_path / "notes/memory/people/小雨.md").exists():
                await observe_progress()
        now = datetime.now(UTC)
        admitted = await host.submit(
            InputSubmission(
                InputSource("test", "local", "chat", "text", "first"),
                "想起一起喝茶的事。",
                now,
                now,
            )
        )
        async with asyncio.timeout(10):
            while not foreground.requests:
                await observe_progress()
            while (
                record := await host.query_input(admitted.input_id)
            ) is not None and record.state != "processed":
                await observe_progress()
        assert "memory/people/小雨.md" in str(foreground.requests[0].reminders)
        assert len(organize.requests) == 2
        panel = await host.query_panel()
        notebooks = panel["notebooks"]
        assert isinstance(notebooks, dict) and "notes" in notebooks
    finally:
        await host.close()


async def test_invalid_legacy_cursor_self_heals_and_consolidates_cleanly(
    resources: tuple[Store, Notebook, NotebookAccess, ScriptedModel],
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """已迁移 v19 库若遗留失效续读游标，整理时应告警、重置游标并当轮从头完成整理。"""
    _, notebook, access, model = resources
    await notebook.append("小雨约好周五晚上一起去天文馆。")
    with sqlite3.connect(tmp_path / "engine.sqlite3") as connection:
        connection.execute(
            "UPDATE notebook_work SET cursor = ?, attempts = 3, reason = 'old' "
            "WHERE plugin = 'notes'",
            ("cursor:deadbeef123456",),
        )
    pending_before = await access.pending()
    assert len(pending_before) == 1 and pending_before[0].cursor == "cursor:deadbeef123456"

    model.steps = [
        lambda _m, _s: ModelResponse(
            _tool_call(
                "c1",
                "create_memory",
                path="memory/people/小雨.md",
                summary="与小雨约定周五去天文馆",
                content="- 小雨约好周五晚上一起去天文馆。",
                sources=["S1"],
            )
        ),
        lambda _m, _s: ModelResponse(Message.assistant("已重置游标并完成整理。")),
    ]
    worker = NotebookMemory(
        notebook, access, model, ConsolidationSettings(enabled=True, model="test")
    )
    with caplog.at_level("WARNING"):
        await worker.consolidate(pending_before)

    assert worker.state != "cooldown"
    assert worker.last_error is None
    assert await access.pending() == ()
    assert any("续读游标已失效，自动重置并从头整理" in record.message for record in caplog.records)
    material = json.loads(model.requests[0][0].text)
    assert "天文馆" in material["source_pages"][0]["text"]
    assert (tmp_path / "notes/memory/people/小雨.md").exists()


async def test_invalid_cursor_self_heal_carries_reset_across_capacity_retry_and_postpone(
    resources: tuple[Store, Notebook, NotebookAccess, ScriptedModel],
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """游标重置后的 Work 应同步传给超容收缩重试与失败暂缓，避免重复重置或退避不归零。"""
    _, notebook, access, model = resources
    await notebook.append("周五去天文馆看流星雨。" * 40)
    with sqlite3.connect(tmp_path / "engine.sqlite3") as connection:
        connection.execute(
            "UPDATE notebook_work SET cursor = ?, attempts = 5, reason = 'legacy_bad' "
            "WHERE plugin = 'notes'",
            ("cursor:deadbeef123456",),
        )
    pending_before = await access.pending()
    stale_work = pending_before[0]

    def fail_capacity(_m: tuple[Message, ...], _s: tuple[str, ...]) -> ModelResponse:
        raise CapacityError("单页材料过大，需收缩页长重试。", code="capacity_exceeded")

    def fail_upstream(_m: tuple[Message, ...], _s: tuple[str, ...]) -> ModelResponse:
        raise ModelError("上游服务临时超时")

    model.steps = [fail_capacity, fail_upstream]
    worker = NotebookMemory(
        notebook, access, model, ConsolidationSettings(enabled=True, model="test")
    )
    with caplog.at_level("WARNING"):
        await worker.consolidate(pending_before)

    reset_warnings = [
        record
        for record in caplog.records
        if "续读游标已失效，自动重置并从头整理" in record.message
    ]
    assert len(reset_warnings) == 1
    assert worker.state == "cooldown"
    pending_after = await access.pending()
    assert len(pending_after) == 1 and pending_after[0].cursor is None
    with sqlite3.connect(tmp_path / "engine.sqlite3") as connection:
        row = connection.execute(
            "SELECT cursor, attempts, reason FROM notebook_work WHERE plugin = 'notes'"
        ).fetchone()
        assert row is not None and row[0] is None and row[1] == 1 and "ModelError" in row[2]

    # 确认 reset_cursor 仅作用于匹配 file_version 的行，不会误伤更新后的新版本。
    await notebook.append("追加新内容生成新版本。")
    with sqlite3.connect(tmp_path / "engine.sqlite3") as connection:
        connection.execute(
            "UPDATE notebook_work SET attempts = 2, reason = 'keep' WHERE plugin = 'notes'"
        )
    await access.reset_cursor(stale_work)
    with sqlite3.connect(tmp_path / "engine.sqlite3") as connection:
        row = connection.execute(
            "SELECT attempts, reason FROM notebook_work WHERE plugin = 'notes'"
        ).fetchone()
        assert row == (2, "keep")
