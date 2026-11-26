"""OneBot WebSocket 传输契约与基于 `websockets` 的默认实现。

支持 direct（主动连接）与 reverse（反向监听）两种模式；`websockets` 仅在
实际建连或监听时按需导入，避免纯配置声明阶段强依赖可选包。
"""

from __future__ import annotations

import asyncio
import hmac
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal, Protocol, cast
from urllib.parse import parse_qs, urlsplit

from purrcept_engine.errors import EngineError
from purrcept_engine.plugins.qq.settings import QQSettings
from purrcept_engine.values import JsonObject, JsonValue, encode_json

if TYPE_CHECKING:
    from websockets.asyncio.connection import Connection as WebSocketConnection
    from websockets.asyncio.server import Server, ServerConnection


def encode_request(action: str, params: JsonObject, *, echo: str = "0" * 32) -> bytes:
    """编码 OneBot 请求帧；容量预估时默认预留 32 字节 echo 长度。"""
    return encode_json({"action": action, "params": params, "echo": echo})


def message_request(chat: str, target_id: str, message: JsonValue) -> tuple[str, JsonObject]:
    """根据群聊或私聊生成 OneBot 发送动作名与参数。"""
    if chat == "group":
        return "send_group_msg", {"group_id": int(target_id), "message": message}
    return "send_private_msg", {"user_id": int(target_id), "message": message}


@dataclass(frozen=True, slots=True)
class Reply:
    """同一连接代次内收到的原始 OneBot RPC 回包。"""

    action: str
    generation: int
    echo: str
    response: JsonObject
    received_at: float


class ConnectionUnavailable(EngineError):
    """临时网络或服务不可用错误，可由重连循环按有限退避重试。"""


class ConnectionRejected(EngineError):
    """凭据、配置或协议错误，重试同一配置无法恢复，应立即停止重连。"""


class QQCallError(EngineError):
    """单次 OneBot RPC 调用失败或超时，记录调用阶段、连接代次与原始响应。"""

    def __init__(
        self,
        message: str,
        *,
        action: str,
        phase: Literal["not_started", "unknown", "rejected"],
        generation: int,
        echo: str | None = None,
        response: JsonObject | None = None,
    ) -> None:
        super().__init__(message)
        self.action = action
        self.phase = phase
        self.generation = generation
        self.echo = echo
        self.response = response


class Connection(Protocol):
    """单条 OneBot WebSocket 连接的收发与关闭边界。"""

    async def send(self, data: str) -> None:
        """发送单帧 JSON 文本，不做内部重试。"""
        ...

    async def receive(self) -> str | bytes:
        """读取下一帧消息，断线或协议错误时抛出明确异常。"""
        ...

    async def close(self) -> None:
        """关闭连接并解除正在等待的读取。"""
        ...


class Listener(Protocol):
    """reverse 模式 WebSocket 监听句柄。"""

    @property
    def port(self) -> int:
        """返回实际绑定的监听端口。"""
        ...

    async def stop_accepting(self) -> None:
        """停止接收新连接，同时保留已在处理的既有连接。"""
        ...

    async def close(self) -> None:
        """关闭监听及所有仍存活的连接。"""
        ...


class Connector(Protocol):
    """OneBot 传输连接器，生产环境为 `WebSocketConnector`，测试可注入替身。"""

    async def connect(self, settings: QQSettings) -> Connection:
        """发起一次 direct 模式连接。"""
        ...

    async def listen(
        self, settings: QQSettings, accepted: Callable[[Connection], Awaitable[None]]
    ) -> Listener:
        """启动 reverse 模式监听，鉴权通过的连接交由 `accepted` 接管。"""
        ...


class _Connection:
    """对 `websockets` 单条连接的薄适配，翻译断线与协议关闭异常。"""

    def __init__(self, connection: WebSocketConnection) -> None:
        self.connection = connection

    async def send(self, data: str) -> None:
        from websockets.exceptions import ConnectionClosed

        try:
            await self.connection.send(data)
        except ConnectionClosed as error:
            raise ConnectionUnavailable("QQ WebSocket 在发送阶段断开。") from error

    async def receive(self) -> str | bytes:
        from websockets.exceptions import ConnectionClosed

        try:
            return await self.connection.recv()
        except ConnectionClosed as error:
            if error.rcvd is not None and error.rcvd.code in {1002, 1007, 1008, 1009, 4401}:
                raise ConnectionRejected(
                    f"QQ WebSocket 协议关闭，code={error.rcvd.code}。"
                ) from error
            raise ConnectionUnavailable("QQ WebSocket 已断开。") from error

    async def close(self) -> None:
        await self.connection.close()


class _Listener:
    """对 `websockets` 反向服务端的薄适配，分离停止握手与彻底关停。"""

    def __init__(self, server: Server) -> None:
        self.server = server

    @property
    def port(self) -> int:
        sockets = tuple(self.server.sockets or ())
        if not sockets:
            raise RuntimeError("QQ reverse 监听缺少实际绑定套接字。")
        address: object = sockets[0].getsockname()
        if not isinstance(address, tuple):
            raise RuntimeError("QQ reverse 监听地址形状异常。")
        parts = cast(tuple[object, ...], address)
        if len(parts) < 2 or not isinstance(parts[1], int):
            raise RuntimeError("QQ reverse 监听地址形状异常。")
        return parts[1]

    async def stop_accepting(self) -> None:
        self.server.close(close_connections=False)

    async def close(self) -> None:
        self.server.close(close_connections=False)
        if self.server.connections:
            await asyncio.gather(*(connection.close() for connection in self.server.connections))
        await self.server.wait_closed()


class WebSocketConnector:
    """基于 `websockets` asyncio API 的 OneBot WebSocket 传输实现。"""

    async def connect(self, settings: QQSettings) -> Connection:
        from websockets.asyncio.client import connect
        from websockets.exceptions import InvalidHandshake, InvalidStatus

        host = settings.host
        if ":" in host and not host.startswith("["):
            host = "[" + host + "]"
        token = settings.access_token.get_secret_value()
        headers = {} if not token else {"Authorization": "Bearer " + token}
        try:
            socket = await connect(
                f"ws://{host}:{settings.port}",
                additional_headers=headers,
                proxy=None,
                open_timeout=settings.connect_timeout_seconds,
                max_size=settings.frame_bytes,
                max_queue=settings.inbox_size,
                close_timeout=settings.connect_timeout_seconds,
            )
        except (OSError, TimeoutError, EOFError) as error:
            raise ConnectionUnavailable("QQ direct 网络或服务暂时不可用。") from error
        except InvalidStatus as error:
            code = error.response.status_code
            if code in {500, 502, 503, 504}:
                raise ConnectionUnavailable(f"QQ direct 服务暂时不可用，HTTP {code}。") from error
            raise ConnectionRejected(f"QQ direct 握手被拒绝，HTTP {code}。") from error
        except InvalidHandshake as error:
            raise ConnectionRejected("QQ direct WebSocket 协议握手无效。") from error
        return _Connection(socket)

    async def listen(
        self, settings: QQSettings, accepted: Callable[[Connection], Awaitable[None]]
    ) -> Listener:
        from websockets.asyncio.server import serve

        token = settings.access_token.get_secret_value()

        async def received(socket: ServerConnection) -> None:
            request = socket.request
            if request is None:
                raise RuntimeError("QQ reverse SDK 缺少完成握手的 request。")
            header = request.headers.get("Authorization", "")
            supplied = parse_qs(urlsplit(request.path).query).get("access_token", [])
            authorized = (
                not token
                or hmac.compare_digest(header, "Bearer " + token)
                or (len(supplied) == 1 and hmac.compare_digest(supplied[0], token))
            )
            if not authorized:
                await socket.close(code=4401, reason="unauthorized")
                return
            await accepted(_Connection(socket))

        server = await serve(
            received,
            settings.host,
            settings.port,
            open_timeout=settings.connect_timeout_seconds,
            close_timeout=settings.connect_timeout_seconds,
            max_size=settings.frame_bytes,
            max_queue=settings.inbox_size,
        )
        return _Listener(server)
