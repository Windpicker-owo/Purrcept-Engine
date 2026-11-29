"""在独占临时库中测量 SQLite v19 的启动、面板投影、行动分页、检查点恢复与存储统计耗时。"""

from __future__ import annotations

import argparse
import asyncio
import io
import json
import platform
import sqlite3
import statistics
import tempfile
import time
from contextlib import closing
from pathlib import Path

from PIL import Image
from purrcept_core.models import (
    ConversationCheckpoint,
    ConversationState,
    ImageBlock,
    ImageBytes,
    Message,
    MessageRole,
    ReminderState,
)

from purrcept_engine.domain.context.checkpoints import encode_checkpoint
from purrcept_engine.infrastructure.sqlite.store import Store


async def measure(directory: Path, *, actions: int, media: int, repeats: int) -> dict[str, object]:
    """在临时目录生成固定合成规模记录并测量核心只读路径中位数延迟。"""
    path = directory / "engine.sqlite3"
    store = await Store.open(path)
    try:
        blocks: list[ImageBlock] = []
        for index in range(media):
            image = Image.new("RGB", (1024, 1024), (index % 256, index // 256, 42))
            output = io.BytesIO()
            image.save(output, format="PNG", compress_level=0)
            blocks.append(ImageBlock(ImageBytes(output.getvalue(), "image/png")))
        checkpoint = ConversationCheckpoint(
            ConversationState(
                (Message(MessageRole.USER, tuple(blocks)), Message.assistant("合成轮次已完成。")),
                turn_index=1,
                turn_boundaries=(2,),
            ),
            ReminderState(),
        )
        turn = await store.begin_turn("benchmark", "foreground", 0, 1, ())
        await store.finish_turn(turn, "succeeded", checkpoint_json=encode_checkpoint(checkpoint))
    finally:
        await store.close()
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.executemany(
            "INSERT INTO actions(action_id,catalog_version,source,state,created_at,finished_at) "
            "VALUES(?,'synthetic','pass','completed',?,?)",
            ((f"action:{index:08d}", float(index), float(index)) for index in range(actions)),
        )
    timings: dict[str, list[float]] = {
        key: [] for key in ("open", "panel", "history", "actions", "restore")
    }
    stats: dict[str, object] = {}
    for _ in range(repeats):
        started = time.perf_counter()
        store = await Store.open(path)
        timings["open"].append((time.perf_counter() - started) * 1000)
        try:
            started = time.perf_counter()
            await store.runtime_projection()
            timings["panel"].append((time.perf_counter() - started) * 1000)
            started = time.perf_counter()
            await store.human_feedback.page()
            timings["history"].append((time.perf_counter() - started) * 1000)
            started = time.perf_counter()
            await store.list_actions(limit=20)
            timings["actions"].append((time.perf_counter() - started) * 1000)
            started = time.perf_counter()
            await store.get_session("foreground")
            timings["restore"].append((time.perf_counter() - started) * 1000)
            stats = dict(await store.storage_stats())
        finally:
            await store.close()
    with closing(sqlite3.connect(path)) as connection, connection:
        started = time.perf_counter()
        if connection.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
            raise RuntimeError("合成库完整性检查失败。")
        if connection.execute("PRAGMA foreign_key_check").fetchone() is not None:
            raise RuntimeError("合成库外键检查失败。")
        integrity = (time.perf_counter() - started) * 1000
        plans = connection.execute(
            "EXPLAIN QUERY PLAN SELECT action_id FROM actions "
            "ORDER BY created_at DESC,action_id DESC LIMIT 20"
        ).fetchall()
    return {
        "python": platform.python_version(),
        "platform": platform.platform(),
        "actions": actions,
        "png_count": media,
        "png_dimensions": [1024, 1024],
        "repeats": repeats,
        "median_ms": {key: statistics.median(values) for key, values in timings.items()},
        "full_integrity_ms": integrity,
        "action_query_plan": plans,
        "database_bytes": path.stat().st_size,
        "storage_stats": stats,
        "synthetic_only": True,
    }


def main() -> None:
    """运行合成基准并输出 JSON 格式的延迟与存储统计。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--actions", type=int, default=10_000)
    parser.add_argument("--media", type=int, default=4)
    parser.add_argument("--repeats", type=int, default=5)
    args = parser.parse_args()
    if not 0 <= args.actions <= 100_000 or not 1 <= args.media <= 32 or not 1 <= args.repeats <= 20:
        parser.error("规模须为0—100000项行动、1—32份媒体和1—20次测量。")
    with tempfile.TemporaryDirectory(prefix="purrcept-benchmark-") as temporary:
        result = asyncio.run(
            measure(Path(temporary), actions=args.actions, media=args.media, repeats=args.repeats)
        )
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
