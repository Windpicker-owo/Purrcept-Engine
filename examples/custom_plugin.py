"""自定义插件开发最小范例：声明配置模型、对象与能力，并导出 PluginFactory。

在 `purrcept.toml` 中通过以下片段即可启用本插件（无需修改引擎核心代码）：

    [[plugins]]
    instance_id = "greeter"
    entry = "examples.custom_plugin:factory"
    [plugins.config]
    prefix = "你好"

启用后，主脑可在 `play_action` 中调用：

    from world import me
    reply = await me.greeter.hello(name="世界")
"""

from __future__ import annotations

import asyncio
import tempfile
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from purrcept_engine import EngineConfig, EngineHost
from purrcept_engine.plugin_system import (
    CallContext,
    CallOutcome,
    CapabilityDeclaration,
    FunctionCapability,
    ObjectDeclaration,
    PluginBlueprint,
    PluginPorts,
    PluginRuntime,
    typed_factory,
)


class GreeterSettings(BaseModel):
    """插件配置项，在启动前由引擎自动校验。"""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    prefix: str = Field(default="你好", min_length=1, max_length=64)


class HelloParameters(BaseModel):
    """主脑调用 me.greeter.hello(...) 时必须提供的参数。"""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    name: str = Field(min_length=1, max_length=64)


def declare_greeter(instance_id: str, settings: GreeterSettings, base_dir: Path) -> PluginBlueprint:
    """声明插件挂载的对象节点、能力契约与运行时构造函数。"""
    del base_dir
    declaration = CapabilityDeclaration(
        capability_id=f"{instance_id}.hello",
        object_id=instance_id,
        name="hello",
        description="向指定对象生成一条问候语。",
        parameters=HelloParameters,
        timeout_seconds=5.0,
        example='await {path}(name="小咕")',
    )

    async def build(ports: PluginPorts) -> PluginRuntime:
        del ports

        async def handle_hello(params: HelloParameters, context: CallContext) -> CallOutcome:
            del context
            return CallOutcome("confirmed", {"greeting": f"{settings.prefix}，{params.name}！"})

        return PluginRuntime(
            capabilities=(FunctionCapability(declaration, handle_hello),),
            snapshot=lambda: {"prefix": settings.prefix},
        )

    return PluginBlueprint(
        objects=(ObjectDeclaration(instance_id, instance_id, "示例问候插件", "subject"),),
        capabilities=(declaration,),
        build=build,
    )


factory = typed_factory(GreeterSettings, declare_greeter)


async def _demo() -> None:
    """本地离线运行演示：注册自定义插件并执行一次行动调用。"""
    with tempfile.TemporaryDirectory(prefix="purrcept-custom-plugin-") as tmp:
        root = Path(tmp)
        config = EngineConfig.validate(
            {
                "schema_version": 2,
                "host": {"data_dir": root / "data"},
                "console": False,
                "models": {
                    "main": {
                        "model": "openai/demo",
                        "api_base": "http://127.0.0.1:11434/v1",
                    }
                },
                "subject": {"foreground": "main"},
                "plugins": [
                    {
                        "instance_id": "greeter",
                        "entry": "custom-greeter",
                        "config": {"prefix": "早安"},
                    }
                ],
            },
            base_dir=root,
        )
        host = EngineHost(config, plugin_factories={"custom-greeter": factory})
        await host.start()
        try:
            action = await host.execute(
                'from world import me\nreturn await me.greeter.hello(name="Purrcept")'
            )
            print("执行状态：", action.state, "返回值：", action.result_json)
        finally:
            await host.close()


if __name__ == "__main__":
    asyncio.run(_demo())
