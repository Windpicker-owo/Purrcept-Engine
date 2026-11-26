"""本机 WebUI 的 Phone 设置与扫码配对路由。"""

from __future__ import annotations

import asyncio
import tomllib
from collections.abc import Callable
from pathlib import Path
from threading import Lock
from typing import TYPE_CHECKING
from uuid import uuid4

from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from purrcept_engine.app.config import EngineConfig, WebSettings
from purrcept_engine.errors import ConfigError, HostStateError
from purrcept_engine.infrastructure.logging import redact_secrets
from purrcept_engine.plugin_system.panels import PairingOperation
from purrcept_engine.values import JsonObject, decode_object, encode_json

if TYPE_CHECKING:
    from purrcept_engine.app.host import EngineHost


def phone_routes(
    host: EngineHost,
    config_path: Path | None,
    owner_data_dir: Path | None,
    *,
    write_lock: Lock | None = None,
    validate_resources: Callable[[EngineConfig], None] | None = None,
    web: WebSettings | None = None,
) -> list[Route]:
    """构造挂载在统一本机来源边界下的 Phone 配置与配对路由。"""
    from purrcept_engine.app.config import load_config
    from purrcept_engine.app.phone_setup import PhoneSetupPlan, apply, candidate_addresses, prepare
    from purrcept_engine.plugins.phone.plugin import PhoneSettings

    plan: PhoneSetupPlan | None = None
    preview_id: str | None = None
    saving = asyncio.Lock()
    config_lock = write_lock or Lock()

    def save_plan(current: PhoneSetupPlan) -> Path:
        with config_lock:
            if validate_resources is not None:
                validate_resources(
                    EngineConfig.validate(
                        tomllib.loads(current.proposed),
                        base_dir=current.path.parent,
                        interpolate_env=True,
                    )
                )
            return apply(current, owner_data_dir=owner_data_dir)

    async def setup(request: Request) -> JSONResponse:
        nonlocal plan, preview_id
        if config_path is None or owner_data_dir is None:
            return _json(
                {"available": False, "message": "此嵌入式宿主未提供配置文件；已有 Phone 仍可配对。"}
            )
        try:
            if request.method == "GET":
                from urllib.parse import urlsplit

                config = await asyncio.to_thread(load_config, config_path)
                plugin = next((item for item in config.plugins if item.entry == "phone"), None)
                settings = (
                    None if plugin is None else PhoneSettings.model_validate(plugin.configuration())
                )
                port = 8766 if settings is None else settings.port
                listener = web or config.web
                if listener.enabled and port == listener.port:
                    port = 8767 if port == 8766 else 8766
                addresses = await asyncio.to_thread(candidate_addresses)
                return _json(
                    {
                        "available": True,
                        "config_name": config_path.name,
                        "address": ""
                        if settings is None
                        else urlsplit(settings.public_url).hostname,
                        "port": port,
                        "addresses": list(addresses),
                        "configured": plugin is not None,
                    }
                )
            if host.query_health().get("phase") != "running":
                raise HostStateError("Engine 尚未运行，暂时不能保存手机设置。")
            content = bytearray()
            async for chunk in request.stream():
                content.extend(chunk)
                if len(content) > 4096:
                    return _json({"message": "设置请求过大。"}, 413)
            value = decode_object(bytes(content))
            async with saving:
                if value.get("action") == "preview":
                    address, port = value.get("address"), value.get("port")
                    if not isinstance(address, str) or type(port) is not int:
                        return _json({"message": "请填写电脑地址和端口。"}, 400)
                    plan = None
                    preview_id = None
                    prepared = await asyncio.to_thread(prepare, config_path, address, port, web=web)
                    plan, preview_id = prepared, uuid4().hex
                    return _json(
                        {
                            "preview_id": preview_id,
                            "url": prepared.public_url,
                            "create_identity": prepared.create_identity,
                        }
                    )
                if (
                    value.get("action") != "save"
                    or plan is None
                    or value.get("preview_id") != preview_id
                ):
                    return _json({"message": "预览已失效，请重新查看改动。"}, 409)
                current = plan
                plan, preview_id = None, None
                backup = await asyncio.to_thread(save_plan, current)
                return _json({"saved": True, "restart_required": True, "backup_name": backup.name})
        except ConfigError as error:
            return _json({"message": redact_secrets(str(error))}, 409)
        except OSError as error:
            return _json(
                {"message": f"无法读写手机设置：{redact_secrets(str(error))}"},
                409,
            )
        except ValueError as error:
            return _json(
                {"message": f"配置或设置字段无效：{redact_secrets(str(error))}"},
                400,
            )

    async def pairing(request: Request) -> JSONResponse:
        operation: PairingOperation = "read"
        expected_device_id: str | None = None
        if request.method == "POST":
            operation = "open"
            if request.url.path.endswith("/replace"):
                operation = "replace"
                body = bytearray()
                async for chunk in request.stream():
                    body.extend(chunk)
                    if len(body) > 4096:
                        return _json({"message": "重新配对请求过大。"}, 413)
                try:
                    value = decode_object(bytes(body))
                except ValueError as error:
                    return _json(
                        {"message": f"请先读取当前配对，再确认重新配对（{error}）。"},
                        400,
                    )
                identity = value.get("device_id")
                if not isinstance(identity, str) or not 1 <= len(identity) <= 128:
                    return _json({"message": "请先读取当前配对，再确认重新配对。"}, 400)
                expected_device_id = identity
        value = await host.phone_pairing(
            request.path_params["target"],
            operation=operation,
            expected_device_id=expected_device_id,
        )
        if value.get("status") != "ready":
            return _json(value)
        from qrcode import QRCode
        from qrcode.constants import ERROR_CORRECT_M

        payload = {key: item for key, item in value.items() if key != "status"}
        qr = QRCode(error_correction=ERROR_CORRECT_M, border=4)
        qr.add_data(encode_json(payload))
        qr.make(fit=True)
        matrix = qr.get_matrix()
        path = "".join(
            f"M{x} {y}h1v1h-1z"
            for y, row in enumerate(matrix)
            for x, filled in enumerate(row)
            if filled
        )
        return _json(
            {
                "status": "ready",
                "url": value["url"],
                "certificate_sha256": value["certificate_sha256"],
                "expires_at": value["expires_at"],
                "qr_size": len(matrix),
                "qr_path": path,
            }
        )

    return [
        Route("/api/phone/setup", setup, methods=["GET", "POST"]),
        Route("/api/phone/{target}/pairing", pairing, methods=["GET", "POST"]),
        Route("/api/phone/{target}/pairing/replace", pairing, methods=["POST"]),
    ]


def _json(value: JsonObject, status: int = 200) -> JSONResponse:
    return JSONResponse(
        value, status, headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}
    )
