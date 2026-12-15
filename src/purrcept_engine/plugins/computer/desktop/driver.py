"""封装 Cua Driver 私有进程的启动、原生调用与关闭。

仅桌面会话构造请求。SDK 只在首次读取时导入，不注册全局服务或开放 MCP。
工具使用同一隐式会话，结构化回执和图像在此分离，权限与引用有效期由 session 维护。
"""

from __future__ import annotations

import asyncio
import base64
import importlib
import os
import sys
from dataclasses import dataclass, field
from enum import Enum
from typing import Protocol, cast

from purrcept_engine.values import JsonObject, JsonValue, decode_object, encode_json


@dataclass(frozen=True, slots=True)
class Reply:
    """保留驱动实际报告的效果，缺少验证信息不代表已完成。"""

    data: JsonObject = field(default_factory=dict[str, JsonValue])
    error: str | None = None
    message: str = ""
    effect: str | None = None
    committed: str | None = None
    image: bytes | None = None
    mime: str | None = None
    degraded: bool = False


class DesktopDriver(Protocol):
    """电脑插件为每次连接创建一个窗口驱动，DesktopSession 串行调用。

    生产环境使用 CuaWorker，测试可在装配时替换。call 只接收宿主构造的参数，
    拒绝返回带 error 的回执，传输故障抛出异常。宿主不会重放可能已送达的输入。
    close 在最后一次借用后调用，须释放会话和全部私有资源。
    """

    async def call(self, tool: str, arguments: JsonObject) -> Reply:
        """执行一次指定工具，返回结构化结果及可选的原生图像。"""
        ...

    async def close(self) -> None:
        """关闭本次连接拥有的驱动。"""
        ...


class _Action(Protocol):
    effect: Enum
    committed: Enum | None


class _Image(Protocol):
    data_base64: str
    mime_type: str


class _Result(Protocol):
    structured_json: str | None
    action: _Action | None
    images: list[_Image]
    error_code: str | None
    text: str
    is_error: bool
    degraded: bool


class _Worker(Protocol):
    """只使用可选 SDK 的两个异步入口，不将原生模型泄漏到插件契约。"""

    async def call_tool(self, tool: str, arguments_json: str) -> _Result: ...
    async def shutdown(self) -> None: ...


def _start() -> _Worker:
    """在工作线程加载可选 SDK，只给私有进程标准权限及 Linux 图形会话所需环境。"""
    sdk = importlib.import_module("cua_driver")
    mode = sdk.SessionPermissionMode.STANDARD
    auth = sdk.RuntimeAuthorizationOptions(
        allowed_modes=[mode],
        compatibility_mode=mode,
        compatibility_bounded_manifest_path=None,
        unrestricted_acknowledged=False,
        max_session_ttl_seconds=3600,
        max_idle_ttl_seconds=900,
    )
    environment: list[object] = []
    if sys.platform == "linux":
        for name in (
            "DISPLAY",
            "WAYLAND_DISPLAY",
            "XAUTHORITY",
            "XDG_RUNTIME_DIR",
            "DBUS_SESSION_BUS_ADDRESS",
            "XDG_CURRENT_DESKTOP",
            "XDG_SESSION_TYPE",
        ):
            if value := os.environ.get(name):
                environment.append(sdk.EmbeddedEnvironmentVariable(name=name, value=value))
    return cast(
        _Worker,
        sdk.CuaDriver.create_private_worker(
            sdk.PrivateWorkerOptions(
                binary_path=str(sdk.get_binary_path()),
                host_bundle_id="org.purrcept.engine",
                startup_timeout_ms=8000,
                shutdown_timeout_ms=2500,
                configured_driver=sdk.ConfiguredDriverOptions(
                    claude_code_compatibility=False, authorization=auth
                ),
                environment=environment,
                inherit_stderr=False,
            )
        ),
    )


class CuaWorker:
    """同一连接复用一个私有 Worker，启动期间取消也保留将来关闭它的责任。"""

    def __init__(self) -> None:
        self._start: asyncio.Task[_Worker] | None = None

    async def call(self, tool: str, arguments: JsonObject) -> Reply:
        """使用 SDK 的 JSON 工具契约，保留元素 token、截图身份和明确的投递方式。"""
        if self._start is None:
            self._start = asyncio.create_task(asyncio.to_thread(_start))
        try:
            worker = await asyncio.shield(self._start)
        except Exception:
            self._start = None
            raise

        # 部分类型化接口没有 delivery_mode 或 element_token，JSON 接口可显式约束
        # 目标和投递方式。工具名与参数均来自宿主的有限映射，不接受模型透传。
        sdk = importlib.import_module("cua_driver")
        try:
            result = await worker.call_tool(tool, encode_json(arguments).decode())
        except sdk.DriverError.ActionInterrupted as error:
            if error.completion == sdk.ActionCompletion.NOT_STARTED:
                return Reply(error="not_started", message=str(error)[:400])
            raise
        except (sdk.DriverError.InvalidArguments, sdk.DriverError.Tool) as error:
            return Reply(
                error=getattr(error, "error_code", None) or "refused", message=str(error)[:400]
            )

        data = decode_object(result.structured_json.encode()) if result.structured_json else {}
        action = result.action
        image = result.images[0] if result.images else None
        return Reply(
            data=data,
            error=(result.error_code or "driver_error") if result.is_error else None,
            message=result.text[:400] if result.is_error else "",
            effect=action.effect.name.lower() if action else None,
            committed=action.committed.name.lower() if action and action.committed else None,
            image=base64.b64decode(image.data_base64, validate=True) if image else None,
            mime=image.mime_type if image else None,
            degraded=result.degraded,
        )

    async def close(self) -> None:
        """等待已经开始的构造，关闭整个私有会话，不影响用户应用。"""
        if self._start is not None:
            worker = await asyncio.shield(self._start)
            await worker.shutdown()
            self._start = None
