"""将当前宿主的运行快照、人工审查、控制与真后台管理能力装配为本机 ASGI 服务。"""

from __future__ import annotations

import asyncio
import hashlib
import secrets
import socket
import time
from collections.abc import Generator, Mapping
from contextlib import contextmanager
from functools import partial
from importlib.resources import files
from pathlib import Path
from threading import Lock
from typing import TYPE_CHECKING

import uvicorn
from pydantic import ValidationError
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route
from starlette.types import ASGIApp, Receive, Scope, Send

from purrcept_engine.app.local_http import LocalHttpBoundary
from purrcept_engine.app.manifest import ProcessConfig, notebook_roots
from purrcept_engine.app.panel import ControlRequest
from purrcept_engine.domain.controls.models import ControlError
from purrcept_engine.errors import HostStateError, StorageError
from purrcept_engine.infrastructure.logging import redact_secrets, subject_logging
from purrcept_engine.values import ActionProtocolError, JsonObject, decode_object

if TYPE_CHECKING:
    from purrcept_engine.app.host import EngineHost

_MODEL_USAGE_WINDOWS = {"24h": 86400, "7d": 7 * 86400, "30d": 30 * 86400, "all": None}


def _subject_profile(key: str, current: EngineHost, process: ProcessConfig | None) -> JsonObject:
    """提取主体的角色展示名与吉祥物形象变体（兼容精简测试替身）。"""
    cfg = getattr(current, "config", None)
    if cfg is None and process is not None:
        cfg = process.subjects.get(key)
    if cfg is None:
        return {"name": "", "mascot_variant": "classic", "mascot_palette": "cobalt"}
    char = cfg.subject.character
    return {
        "name": char.name or "",
        "mascot_variant": char.mascot_variant,
        "mascot_palette": char.mascot_palette,
    }


def create_app(
    host: EngineHost | Mapping[str, EngineHost],
    *,
    port: int,
    token: str,
    config_path: Path | None = None,
    owner_data_dir: Path | None = None,
    process: ProcessConfig | None = None,
) -> ASGIApp:
    """构造本机来源边界保护下的 WebUI ASGI 应用，支持单主体与多主体路由分发。"""
    hosts = dict(host) if isinstance(host, Mapping) else {"default": host}
    if len(hosts) > 1 and process is None:
        raise ValueError("多主体 Web 服务需要绑定已校验的进程清单。")
    if not hosts or (process is not None and hosts.keys() != process.subjects.keys()):
        raise ValueError("Web 宿主登记与进程清单不一致。")
    default = "default" if "default" in hosts else next(iter(hosts))
    write_lock = Lock()
    apps = {
        key: _subject_app(
            current,
            token=token,
            config_path=process.paths[key] if process else config_path,
            owner_data_dir=process.subjects[key].host.data_dir if process else owner_data_dir,
            process=process,
            subject_id=key,
            write_lock=write_lock,
        )
        for key, current in hosts.items()
    }

    async def dispatch(scope: Scope, receive: Receive, send: Send) -> None:
        path = scope.get("path", "")
        if path == "/api/subjects" and scope["method"] in ("GET", "HEAD"):
            response = _json(
                {
                    "subjects": [
                        {"subject_id": key, "phase": current.query_health().get("phase")}
                        for key, current in hosts.items()
                    ],
                    "profiles": {
                        key: _subject_profile(key, current, process)
                        for key, current in hosts.items()
                    },
                    "default": default,
                    "manifest": process is not None
                    and process.subjects[default].manifest_dir is not None,
                }
            )
            await response(scope, receive, send)
            return
        key = default
        if path.startswith("/api/subjects/"):
            key, _, tail = path.removeprefix("/api/subjects/").partition("/")
            if key not in apps or not tail:
                await _json({"error": "subject_missing"}, 404)(scope, receive, send)
                return
            scope = {**scope, "path": "/api/" + tail}
        with subject_logging(key):
            await apps[key](scope, receive, send)

    return LocalHttpBoundary(dispatch, port=port, token=token)


def _subject_app(
    host: EngineHost,
    *,
    token: str,
    config_path: Path | None,
    owner_data_dir: Path | None,
    process: ProcessConfig | None,
    subject_id: str,
    write_lock: Lock,
) -> ASGIApp:
    """绑定单个宿主的全部 HTTP 路由与异常处理器。"""
    registered = process is not None and process.subjects[subject_id].manifest_dir is not None
    validate = partial(process.validate_save, subject_id) if process and registered else None
    roots = notebook_roots(process.subjects[subject_id]) if process and registered else None

    async def health(request: Request) -> Response:
        del request
        return _json(host.query_health())

    async def session(request: Request) -> Response:
        del request
        state = host.query_health()
        return _json({"token": token, "instance_id": state["instance_id"]})

    async def snapshot(request: Request) -> Response:
        del request
        return _json(await host.query_panel())

    async def model_usage(request: Request) -> Response:
        period = request.query_params.get("period", "7d")
        if period not in _MODEL_USAGE_WINDOWS:
            return _json(
                {"error": "invalid_period", "message": "模型用量统计的时间范围无效。"}, 400
            )
        window = _MODEL_USAGE_WINDOWS[period]
        since = 0.0 if window is None else time.time() - window
        return _json(await host.query_model_usage(since=since))

    async def submit(request: Request) -> Response:
        payload = bytearray()
        async for chunk in request.stream():
            if len(payload) + len(chunk) > 16 * 1024:
                return _json({"error": "control_size", "message": "控制参数超过接管上限。"}, 413)
            payload.extend(chunk)
        try:
            value = decode_object(bytes(payload))
            command = ControlRequest.model_validate(value)
        except (ActionProtocolError, ValidationError) as err:
            return _json(
                {
                    "error": "control_arguments",
                    "message": f"控制字段无效：{redact_secrets(str(err))}",
                },
                400,
            )
        record = await host.submit_control(command)
        return _json(record.projection(), 202)

    async def result(request: Request) -> Response:
        record = await host.query_control(request.path_params["request_id"])
        return _json({"error": "control_missing"}, 404) if record is None else _json(record)

    async def reviews(request: Request) -> Response:
        return _json(
            await host.query_reviews(
                request.query_params.get("before"), kind=request.query_params.get("kind", "action")
            )
        )

    async def review(request: Request) -> Response:
        record = await host.query_review(request.path_params["action_id"])
        return _json({"error": "review_missing"}, 404) if record is None else _json(record)

    async def review_media(request: Request) -> Response:
        value = await host.query_review_media(
            request.path_params["action_id"], request.path_params["media_id"]
        )
        if value is None:
            return Response(status_code=404)
        content, kind = value
        native = kind in {
            "image/png",
            "image/jpeg",
            "image/gif",
            "image/webp",
            "audio/wav",
            "audio/x-wav",
            "audio/mpeg",
            "audio/ogg",
            "audio/webm",
            "audio/mp4",
            "video/mp4",
            "video/webm",
        }
        headers = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}
        if not native:
            headers["Content-Disposition"] = 'attachment; filename="stimulus.bin"'
        return Response(
            content, media_type=kind if native else "application/octet-stream", headers=headers
        )

    async def preview(request: Request) -> Response:
        frame = host.query_preview(request.path_params["target"])
        if frame is None:
            return Response(status_code=204, headers={"Cache-Control": "no-store"})
        etag = '"' + hashlib.sha256(frame.data).hexdigest() + '"'
        headers = {
            "Cache-Control": "no-store",
            "ETag": etag,
            "X-Captured-At": str(frame.captured_at),
        }
        if request.headers.get("if-none-match") == etag:
            return Response(status_code=304, headers=headers)
        return Response(frame.data, media_type=frame.media_type, headers=headers)

    async def static(request: Request) -> Response:
        name = request.path_params.get("name", "index.html")
        types = {
            "index.html": "text/html",
            "panel.js": "text/javascript",
            "panel.css": "text/css",
            "purrcept.css": "text/css",
        }
        media_type = types.get(name)
        if media_type is None:
            return Response(status_code=404)
        content = files("purrcept_engine.app").joinpath("static", name).read_bytes()
        return Response(
            content,
            media_type=media_type,
            headers={
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
                "Content-Security-Policy": "default-src 'self'; connect-src 'self'; "
                "img-src 'self' blob:; media-src 'self' blob:; style-src 'self'; "
                "script-src 'self'; object-src 'none'; frame-ancestors 'none'; base-uri 'none'",
            },
        )

    async def business_error(request: Request, error: Exception) -> Response:
        del request
        if isinstance(error, ControlError):
            return _json({"error": error.code, "message": redact_secrets(str(error))}, 409)
        if isinstance(error, HostStateError):
            return _json({"error": "host_unavailable", "message": redact_secrets(str(error))}, 503)
        if isinstance(error, StorageError):
            return _json(
                {
                    "error": error.code or "authority_unavailable",
                    "message": redact_secrets(str(error)),
                },
                503,
            )
        raise error

    from purrcept_engine.app.admin_api import admin_routes
    from purrcept_engine.app.phone_web import phone_routes

    app = Starlette(
        routes=[
            *phone_routes(
                host,
                config_path,
                owner_data_dir,
                write_lock=write_lock,
                validate_resources=validate,
                web=process.web if process else None,
            ),
            *admin_routes(
                host,
                token=token,
                config_path=config_path,
                owner_data_dir=owner_data_dir,
                write_lock=write_lock,
                validate_resources=validate,
                bound_roots=roots,
            ),
            Route("/api/health", health),
            Route("/api/session", session),
            Route("/api/snapshot", snapshot),
            Route("/api/model-usage", model_usage),
            Route("/api/controls", submit, methods=["POST"]),
            Route("/api/controls/{request_id}", result),
            Route("/api/reviews", reviews),
            Route("/api/reviews/{action_id}", review),
            Route("/api/reviews/{action_id}/media/{media_id}", review_media),
            Route("/api/preview/{target}", preview),
            Route("/", static),
            Route("/assets/{name}", static),
        ],
        exception_handlers={
            ControlError: business_error,
            HostStateError: business_error,
            StorageError: business_error,
        },
    )
    return app


def _json(value: JsonObject, status: int = 200) -> JSONResponse:
    return JSONResponse(value, status_code=status, headers={"Cache-Control": "no-store"})


class _LocalServer(uvicorn.Server):
    """不接管进程信号，由 CLI 统一保留 Ctrl+C 优雅停机所有权。"""

    def __init__(self, config: uvicorn.Config) -> None:
        super().__init__(config)
        self.ready = asyncio.Event()

    async def startup(self, sockets: list[socket.socket] | None = None) -> None:
        await super().startup(sockets=sockets)
        if self.started:
            self.ready.set()

    @contextmanager
    def capture_signals(self) -> Generator[None, None, None]:
        yield


class WebServer:
    """本机回环 WebUI HTTP 监听器，借用已有宿主实例。"""

    def __init__(
        self,
        host: EngineHost | Mapping[str, EngineHost],
        *,
        port: int,
        config_path: Path | None = None,
        owner_data_dir: Path | None = None,
        process: ProcessConfig | None = None,
    ) -> None:
        self.process = process
        self.host, self.port = host, port
        self.config_path, self.owner_data_dir = config_path, owner_data_dir
        self._socket: socket.socket | None = None
        self._server: _LocalServer | None = None
        self._task: asyncio.Task[None] | None = None
        self._close_task: asyncio.Task[None] | None = None

    @property
    def url(self) -> str:
        if self._socket is None or self._server is None or not self._server.started:
            raise HostStateError("Web服务尚未启动。")
        return f"http://127.0.0.1:{self.port}"

    async def start(self) -> None:
        if self._task is not None or self._close_task is not None:
            raise HostStateError("Web服务不能重复启动。")
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            listener.bind(("127.0.0.1", self.port))
            listener.listen(64)
            listener.setblocking(False)
            self.port = listener.getsockname()[1]
            app = create_app(
                self.host,
                port=self.port,
                token=secrets.token_urlsafe(32),
                config_path=self.config_path,
                owner_data_dir=self.owner_data_dir,
                process=self.process,
            )
            self._socket = listener
            self._server = _LocalServer(
                uvicorn.Config(
                    app,
                    host="127.0.0.1",
                    port=self.port,
                    proxy_headers=False,
                    server_header=False,
                    date_header=False,
                    lifespan="off",
                    log_config=None,
                    access_log=False,
                    ws="none",
                    limit_concurrency=64,
                    timeout_graceful_shutdown=0,
                )
            )
            self._task = asyncio.create_task(
                self._server.serve(sockets=[listener]), name="engine-web"
            )
            ready = asyncio.create_task(self._server.ready.wait())
            try:
                await asyncio.wait((ready, self._task), return_when=asyncio.FIRST_COMPLETED)
            finally:
                ready.cancel()
                await asyncio.gather(ready, return_exceptions=True)
            if self._task.done():
                await self._task
                raise HostStateError("Web服务未进入监听状态。")
        except BaseException:
            if self._task is not None:
                await self.close()
            else:
                listener.close()
            raise

    async def close(self) -> None:
        if self._close_task is None:
            if self._server is not None:
                self._server.should_exit = True
            self._close_task = asyncio.create_task(self._close(), name="engine-web-close")
        await asyncio.shield(self._close_task)

    async def _close(self) -> None:
        try:
            if self._task is not None:
                await self._task
        finally:
            if self._socket is not None:
                self._socket.close()
                self._socket = None
