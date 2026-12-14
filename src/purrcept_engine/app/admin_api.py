"""真后台模式本机管理 HTTP 路由：对话调试、双模配置编辑、手账管理、存储统计清理与调音/Live2D。"""

from __future__ import annotations

import asyncio
import tomllib
from collections.abc import Callable
from pathlib import Path
from threading import Lock
from typing import TYPE_CHECKING

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route
from tomlkit.exceptions import ParseError

from purrcept_engine.app.admin_config import (
    RawSave,
    VisualSave,
    read_config_view,
    resolve_live2d_target,
    resolve_studio_target,
    save_config_file,
)
from purrcept_engine.app.admin_notebooks import (
    NoteRename,
    NoteSave,
    delete_note_sync,
    list_notebooks_sync,
    read_note_sync,
    rename_note_sync,
    save_note_sync,
)
from purrcept_engine.app.config import EngineConfig
from purrcept_engine.app.studio.server import Studio
from purrcept_engine.errors import ConfigError, StorageError
from purrcept_engine.infrastructure.logging import redact_secrets
from purrcept_engine.plugins.live2d.preferences import (
    PreferenceConflict,
    Preferences,
    load_preferences,
    save_preferences,
)
from purrcept_engine.values import ActionProtocolError, JsonObject, decode_object

if TYPE_CHECKING:
    from purrcept_engine.app.host import EngineHost

_MAX_JSON_BODY = 256 * 1024


class _ChatPost(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    text: str = Field(min_length=1, max_length=8000)
    sender_name: str = Field(default="Web 管理员", min_length=1, max_length=64)


class _Live2DSave(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    revision: str = Field(min_length=1, max_length=128)
    preferences: Preferences


def _json(value: JsonObject, status: int = 200) -> JSONResponse:
    return JSONResponse(value, status_code=status, headers={"Cache-Control": "no-store"})


async def _read_json(request: Request, *, max_bytes: int = _MAX_JSON_BODY) -> JsonObject:
    payload = bytearray()
    async for chunk in request.stream():
        if len(payload) + len(chunk) > max_bytes:
            raise ValueError("payload_too_large")
        payload.extend(chunk)
    return decode_object(bytes(payload))


def _format_validation_error(err: ActionProtocolError | ValidationError | ValueError) -> str:
    if isinstance(err, ValidationError):
        parts = [
            f"{'.'.join(str(p) for p in item['loc'])}: {item['msg']}"
            for item in err.errors(include_input=False, include_url=False)
        ]
        return redact_secrets("; ".join(parts))
    return redact_secrets(str(err))


def admin_routes(
    host: EngineHost,
    *,
    token: str,
    config_path: Path | None,
    owner_data_dir: Path | None,
    write_lock: Lock | None = None,
    validate_resources: Callable[[EngineConfig], None] | None = None,
    bound_roots: dict[str, Path] | None = None,
) -> list[Route]:
    """构造挂载在统一本机来源边界下的真后台管理路由。"""
    config_lock = write_lock or Lock()
    note_lock = asyncio.Lock()
    live2d_lock = asyncio.Lock()

    voice_path, sample_rate, ffmpeg_exe = resolve_studio_target(config_path)
    studio = Studio(voice_path, sample_rate, ffmpeg_exe, token)

    async def chat_endpoint(request: Request) -> Response:
        if request.method == "GET":
            limit_param = request.query_params.get("limit", "40")
            limit = int(limit_param) if limit_param.isdigit() else 40
            feed = await host.query_chat(limit=limit)
            # 存储投影保留所有渠道的投递事实。网页只接收明确投向控制台且已确认的正文，
            # 不按触发本轮的输入来源判断，因为同一次行动可能同时回复多个渠道。
            actions = feed.get("actions")
            if isinstance(actions, list):
                for action in actions:
                    if not isinstance(action, dict):
                        continue
                    replies = action.get("replies")
                    if isinstance(replies, list):
                        action["replies"] = [
                            reply
                            for reply in replies
                            if isinstance(reply, dict)
                            and reply.get("channel") == "console"
                            and reply.get("state") == "confirmed"
                        ]
            return _json(feed)
        try:
            body = _ChatPost.model_validate(await _read_json(request, max_bytes=32 * 1024))
        except (ActionProtocolError, ValidationError) as err:
            return _json(
                {
                    "error": "chat_invalid",
                    "message": f"请填写非空的聊天消息（{_format_validation_error(err)}）。",
                },
                400,
            )
        except ValueError as err:
            status = 413 if str(err) == "payload_too_large" else 400
            return _json(
                {"error": "chat_invalid", "message": f"消息内容无效或超过长度上限：{err}"},
                status,
            )
        if not body.text.strip():
            return _json({"error": "chat_empty", "message": "消息内容不能为空白。"}, 400)
        try:
            receipt = await host.submit_chat(body.text, sender_name=body.sender_name.strip())
        except StorageError as err:
            return _json({"error": err.code, "message": redact_secrets(str(err))}, 409)
        return _json(receipt, 202)

    async def config_endpoint(request: Request) -> Response:
        if config_path is None:
            return _json(
                {
                    "available": False,
                    "message": "当前以嵌入式模式运行，未绑定 purrcept.toml 配置文件。",
                }
            )
        if request.method == "GET":
            try:
                view = await asyncio.to_thread(read_config_view, config_path)
                return _json(view)
            except (OSError, UnicodeError, tomllib.TOMLDecodeError, ParseError) as err:
                return _json(
                    {"error": "config_read_failed", "message": redact_secrets(str(err))}, 409
                )

        try:
            raw_payload = await _read_json(request, max_bytes=_MAX_JSON_BODY)
            mode = raw_payload.get("mode")
            parsed_save: VisualSave | RawSave = (
                RawSave.model_validate(raw_payload)
                if mode == "raw"
                else VisualSave.model_validate(raw_payload)
            )
        except (ActionProtocolError, ValidationError) as err:
            return _json(
                {
                    "error": "config_invalid",
                    "message": f"配置字段格式有误：{_format_validation_error(err)}",
                },
                400,
            )
        except ValueError as err:
            status = 413 if str(err) == "payload_too_large" else 400
            return _json(
                {"error": "config_invalid", "message": f"配置提交内容过大或格式无效：{err}"},
                status,
            )

        def save() -> JsonObject:
            with config_lock:
                return save_config_file(
                    config_path,
                    parsed_save,
                    owner_data_dir=owner_data_dir,
                    validate_resources=validate_resources,
                )

        try:
            saved = await asyncio.to_thread(save)
            studio.path, studio.rate, studio.executable = await asyncio.to_thread(
                resolve_studio_target, config_path
            )
            return _json(saved)
        except (ConfigError, ParseError, tomllib.TOMLDecodeError) as err:
            return _json({"error": "config_rejected", "message": redact_secrets(str(err))}, 409)
        except OSError as err:
            return _json({"error": "config_io", "message": f"配置写入失败：{err}"}, 500)

    async def storage_stats_endpoint(request: Request) -> Response:
        del request
        return _json(await host.storage_stats())

    async def storage_clean_endpoint(request: Request) -> Response:
        del request
        return _json(await host.run_storage_maintenance(optimize=True))

    async def notebooks_list(request: Request) -> Response:
        del request
        return _json(
            await asyncio.to_thread(list_notebooks_sync, config_path, bound_roots=bound_roots)
        )

    async def notebooks_file(request: Request) -> Response:
        if request.method == "GET":
            instance = request.query_params.get("instance", "").strip()
            rel_path = request.query_params.get("path", "").strip()
            if not instance or not rel_path:
                return _json({"error": "note_invalid", "message": "缺少笔记实例或路径参数。"}, 400)
            try:
                note = await asyncio.to_thread(
                    read_note_sync, config_path, instance, rel_path, bound_roots=bound_roots
                )
                return _json(note)
            except FileNotFoundError as err:
                return _json({"error": "note_missing", "message": str(err)}, 404)
            except (ValueError, UnicodeError, OSError) as err:
                return _json({"error": "note_invalid", "message": str(err)}, 400)

        if request.method == "DELETE":
            instance = request.query_params.get("instance", "").strip()
            rel_path = request.query_params.get("path", "").strip()
            if not instance or not rel_path:
                return _json({"error": "note_invalid", "message": "缺少笔记实例或路径参数。"}, 400)
            async with note_lock:
                try:
                    deleted = await asyncio.to_thread(
                        delete_note_sync, config_path, instance, rel_path, bound_roots=bound_roots
                    )
                    return _json(deleted)
                except FileNotFoundError as err:
                    return _json({"error": "note_missing", "message": str(err)}, 404)
                except (ValueError, OSError) as err:
                    return _json({"error": "note_invalid", "message": str(err)}, 400)

        try:
            body = NoteSave.model_validate(await _read_json(request, max_bytes=_MAX_JSON_BODY))
        except (ActionProtocolError, ValidationError, ValueError) as err:
            status = 413 if str(err) == "payload_too_large" else 400
            return _json(
                {
                    "error": "note_invalid",
                    "message": f"笔记保存参数无效：{_format_validation_error(err)}",
                },
                status,
            )
        async with note_lock:
            try:
                saved = await asyncio.to_thread(
                    save_note_sync, config_path, body, bound_roots=bound_roots
                )
                return _json(saved)
            except FileNotFoundError as err:
                return _json({"error": "note_missing", "message": str(err)}, 404)
            except (ValueError, OSError) as err:
                return _json({"error": "note_conflict", "message": str(err)}, 409)

    async def notebooks_rename(request: Request) -> Response:
        try:
            body = NoteRename.model_validate(await _read_json(request, max_bytes=16 * 1024))
        except (ActionProtocolError, ValidationError, ValueError) as err:
            return _json(
                {
                    "error": "note_invalid",
                    "message": f"笔记重命名参数无效：{_format_validation_error(err)}",
                },
                400,
            )
        async with note_lock:
            try:
                renamed = await asyncio.to_thread(
                    rename_note_sync, config_path, body, bound_roots=bound_roots
                )
                return _json(renamed)
            except FileNotFoundError as err:
                return _json({"error": "note_missing", "message": str(err)}, 404)
            except (ValueError, OSError) as err:
                return _json({"error": "note_conflict", "message": str(err)}, 409)

    async def studio_status(request: Request) -> Response:
        del request
        live2d_target = await asyncio.to_thread(resolve_live2d_target, config_path)
        return _json(
            {
                "voice": {
                    "profile_name": studio.path.name,
                    "sample_rate": studio.rate,
                    "clip_id": studio.clip or None,
                    "duration": len(studio.pcm) / 2 / studio.rate if studio.rate else 0.0,
                },
                "live2d_available": live2d_target is not None,
            }
        )

    async def live2d_endpoint(request: Request) -> Response:
        target = await asyncio.to_thread(resolve_live2d_target, config_path)
        if target is None:
            return _json(
                {
                    "available": False,
                    "message": "尚未在 purrcept.toml 配置 Live2D 插件或其模型校准文件不存在。",
                }
            )
        pref_path, model_id = target
        if request.method == "GET":
            try:
                prefs, rev = await asyncio.to_thread(load_preferences, pref_path, model_id)
                return _json(
                    {
                        "available": True,
                        "model_id": model_id,
                        "preferences": decode_object(prefs.model_dump_json().encode("utf-8")),
                        "revision": rev,
                    }
                )
            except (ValueError, OSError) as err:
                return _json({"error": "live2d_invalid", "message": str(err)}, 409)

        try:
            body = _Live2DSave.model_validate(await _read_json(request, max_bytes=32 * 1024))
        except (ActionProtocolError, ValidationError, ValueError) as err:
            return _json(
                {
                    "error": "live2d_invalid",
                    "message": f"Live2D 表演参数格式无效：{_format_validation_error(err)}",
                },
                400,
            )
        if body.preferences.model_id != model_id:
            return _json({"error": "live2d_model", "message": "模型身份与当前校准不一致。"}, 409)
        async with live2d_lock:
            try:
                rev = await asyncio.to_thread(
                    save_preferences, pref_path, body.preferences, body.revision
                )
                return _json(
                    {
                        "available": True,
                        "saved": True,
                        "model_id": model_id,
                        "preferences": decode_object(
                            body.preferences.model_dump_json().encode("utf-8")
                        ),
                        "revision": rev,
                    }
                )
            except PreferenceConflict as err:
                return _json({"error": "live2d_conflict", "message": str(err)}, 409)
            except (ValueError, OSError) as err:
                return _json({"error": "live2d_io", "message": str(err)}, 500)

    return [
        Route("/api/chat", chat_endpoint, methods=["GET", "POST"]),
        Route("/api/config", config_endpoint, methods=["GET", "POST", "PUT"]),
        Route("/api/storage/stats", storage_stats_endpoint, methods=["GET"]),
        Route("/api/storage/clean", storage_clean_endpoint, methods=["POST"]),
        Route("/api/notebooks", notebooks_list, methods=["GET"]),
        Route("/api/notebooks/file", notebooks_file, methods=["GET", "POST", "DELETE"]),
        Route("/api/notebooks/rename", notebooks_rename, methods=["POST"]),
        Route("/api/studio/status", studio_status, methods=["GET"]),
        Route("/api/studio/profile", studio.profile, methods=["GET", "POST"]),
        Route("/api/studio/source", studio.upload, methods=["POST"]),
        Route("/api/studio/source/{clip}", studio.original, methods=["GET"]),
        Route("/api/studio/render", studio.render, methods=["POST"]),
        Route("/api/live2d/preferences", live2d_endpoint, methods=["GET", "POST"]),
    ]
