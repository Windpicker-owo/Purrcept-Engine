"""最小嵌入式宿主示例：加载 v2 配置并在隔离 Worker 中执行一次显式控制台行动。

运行前请先通过 `uv run purrcept-engine init` 生成 `purrcept.toml`（确保 `console = true`）。
如果使用多主体清单文件，请传入具体单个主体的子配置文件路径。
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

from purrcept_engine import ConfigError, EngineHost, load_config


async def main() -> None:
    """读取本地 v2 配置，执行一次明确控制台行动并优雅关闭宿主。"""
    config_path = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("purrcept.toml")
    config = load_config(config_path)
    if not config.console:
        raise ConfigError("本示例要求配置 console = true。")
    host = EngineHost(config)
    try:
        await host.start()
        result = await host.execute('from world import me\nawait me.console.output(text="你好。")')
        for call in result.calls:
            print(f"{call.call_id}: {call.state}")
    finally:
        snapshot = await host.close()
        if snapshot.phase != "closed":
            print(f"关闭未完成：{snapshot.pending_resources}")
            await host.wait_closed()


if __name__ == "__main__":
    asyncio.run(main())
