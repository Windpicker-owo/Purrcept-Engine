"""用交错的回复、待处理旧消息和慢速判断验证自动回想边界。"""

from __future__ import annotations

import asyncio
import json
import logging
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from purrcept_core.models import (
    Message,
    ModelResponse,
    TextBlock,
)
from test_host_subject import Backend, config, wait_processed

from purrcept_engine import EngineConfig, EngineHost
from purrcept_engine.domain.inputs.models import (
    InputContext,
    InputRecord,
    InputSource,
    InputSubmission,
)
from purrcept_engine.domain.notebook.segments import SegmentHit
from purrcept_engine.domain.subject.recall import build_recall_reminder
from purrcept_engine.domain.subject.recall_context import RecallContext, build_recall_contexts
from purrcept_engine.infrastructure.logging import CliLogging


def _record(
    index: int,
    text: str,
    *,
    room: str = "a",
    sender: str = "user",
    parent: str | None = None,
    kind: str = "message",
    wake: bool = False,
) -> InputRecord:
    now = datetime(2026, 12, 15, tzinfo=UTC) + timedelta(seconds=index)
    source = InputSource(
        "test", "acc", room, kind, str(index), sender, reply_to_native_event_id=parent
    )
    return InputRecord(
        str(index), source, text, now, now, (), "pending", 1, InputContext(minimum_wake=wake)
    )


async def test_wake_focus_excludes_old_observations_and_control_records() -> None:
    """保底唤醒不会把同批其他会话、旧话题或控制提示带进查询。"""
    rows = (
        _record(1, "更早的话题"),
        _record(100, "另一段对话", room="b"),
        _record(101, "上次那个", wake=True),
        _record(102, "收件箱观察上限折叠提示", kind="observe.overflow"),
        _record(103, "蓝莓猫粮怎么样[image]"),
        _record(104, "收到戳一戳", room="c", kind="qq.poke.received"),
    )

    async def recent(source: InputSource, excluded: frozenset[str]) -> tuple[InputRecord, ...]:
        return (
            _record(0, "过期"),
            _record(96, "重复提示", kind="observe.overflow"),
            _record(99, "别的会话", room="b"),
            _record(105, "后来消息"),
        )

    contexts = await build_recall_contexts(
        rows, wake_ids=frozenset({"100", "101", "104"}), recent_context=recent
    )
    assert len(contexts) == 1
    assert contexts[0].query() == "上次那个\n蓝莓猫粮怎么样"


async def test_reply_branches_and_focus_budget() -> None:
    """交错回复只展开准确父链，明确引用允许跨长间隔。"""
    rows = (
        _record(1, "数据库迁移"),
        _record(2, "晚饭火锅", sender="other"),
        _record(201, "我测试过", parent="1"),
        _record(202, "去哪吃", parent="2", sender="other"),
        _record(203, "[reply]@123 " + "说明" * 400 + "有丢失吗", parent="201"),
    )
    contexts = await build_recall_contexts(rows, wake_ids=frozenset(r.input_id for r in rows))
    assert len(contexts) == 2
    assert len(contexts[0].query()) == 512
    assert contexts[0].query().endswith("有丢失吗\n我测试过\n数据库迁移")
    assert contexts[1].query() == "去哪吃\n晚饭火锅"


async def test_shared_limit_and_decision_fallback(tmp_path: Path) -> None:
    """低分跳过，拒答及超时保留聚焦检索，多个语境共享去重预算。"""
    rows = tuple(_record(i, f"查询内容{i}", room=str(i)) for i in range(5))
    wake = frozenset(r.input_id for r in rows)
    calls: list[str] = []

    async def search(query: str, limit: int) -> tuple[SegmentHit, ...]:
        calls.append(query)
        return tuple(
            SegmentHit(
                seg_id=key,
                path="note",
                seg_rev=1,
                start_char=0,
                end_char=10,
                heading="",
                text="正文",
                source_context="",
                occurred_at=0,
                file_version="v",
                vector_cosine=0.9,
            )
            for key in ("same", query, query + "2")
        )

    async def judge(contexts: tuple[RecallContext, ...]) -> tuple[float | None, ...]:
        return (0.0, 2.0, None, 3.0, 1.0)

    with closing(CliLogging.open(tmp_path, include_console=False)) as logs:
        assert (
            await build_recall_reminder(
                rows, wake_ids=wake, search_segments=search, assess_needs=judge
            )
            is None
        )
        path = logs.file_path
    assert path is not None
    assert calls == ["查询内容1", "查询内容3", "查询内容2"]
    trace = json.loads(path.read_text(encoding="utf-8").splitlines()[-1])["recall"]
    assert trace["passed"] == ["same", "查询内容3", "查询内容2"]
    assert trace["contexts"][0]["searched"] is False
    assert trace["contexts"][1]["candidates"][0]["semantic"]

    async def timeout(contexts: tuple[RecallContext, ...]) -> tuple[float | None, ...]:
        raise TimeoutError

    calls.clear()
    result = await build_recall_reminder(
        rows, wake_ids=wake, search_segments=search, assess_needs=timeout, mode="inject"
    )
    assert result and isinstance(result.content[0], TextBlock)
    assert result.content[0].text.count("正文") == 3
    assert calls == ["查询内容4", "查询内容3", "查询内容2"]


async def test_shadow_decision_does_not_block_foreground(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """真实宿主中，慢速回想判断不会阻塞保底唤醒，零分不发起检索。"""
    started = asyncio.Event()
    release = asyncio.Event()

    async def respond(request: httpx.Request) -> httpx.Response:
        # 模拟 JEV 按收到的 criteria 回传 legend，覆盖 SDK 对评分标签的严格校验。
        question = json.loads(request.content)["questions"]["recall_need_0"]
        criteria: list[str] = question["criteria"]
        assert question["type"] == "score" and len(criteria) == 4
        started.set()
        await release.wait()
        return httpx.Response(
            200,
            json={
                "model": "jev-1.14.0",
                "usage": {"input_tokens": 10, "output_tokens": 2},
                "answers": {
                    "recall_need_0": {
                        "type": "score",
                        "score": 0.0,
                        "confidence": 1.0,
                        "legend": dict(enumerate(criteria)),
                        "probabilities": {"0": 1.0, "1": 0.0, "2": 0.0, "3": 0.0},
                    }
                },
            },
            request=request,
        )

    def select(client: httpx.AsyncClient, url: httpx.URL) -> httpx.MockTransport:
        return httpx.MockTransport(respond)

    monkeypatch.setattr(httpx.AsyncClient, "_transport_for_url", select)
    raw = config(tmp_path).model_dump()
    raw["models"]["attention"] = {
        "kind": "decision",
        "model": "typesafe/jev-1.14.0",
        "api_key": "synthetic",
    }
    raw["subject"]["attention"] = "attention"
    raw["context"]["recall_mode"] = "shadow"
    raw["plugins"] = [
        {
            "instance_id": "notes",
            "entry": "notebook",
            "config": {"notebook_dir": str(tmp_path / "notes"), "seed_examples": False},
        }
    ]
    backend = Backend((ModelResponse(Message.assistant("结束")),))
    host = EngineHost(
        EngineConfig.validate(raw, base_dir=tmp_path),
        generation_backends={"main": backend},
    )
    scored = asyncio.Event()

    def observe_log(record: logging.LogRecord) -> bool:
        if "decision=scored searches=0" in record.getMessage():
            scored.set()
        return True

    caplog.set_level(logging.INFO)
    caplog.handler.addFilter(observe_log)
    await host.start()
    try:
        now = datetime.now(UTC)
        item = await host.submit(
            InputSubmission(
                InputSource("test", "a", "c", "text", "evt"),
                "今天吃什么",
                now,
                now,
                context=InputContext(minimum_wake=True),
            )
        )
        await asyncio.wait_for(started.wait(), 5)
        await wait_processed(host, item.input_id)
        assert len(backend.requests) == 1
        release.set()
        await asyncio.wait_for(scored.wait(), 5)
    finally:
        caplog.handler.removeFilter(observe_log)
        release.set()
        await host.close()
