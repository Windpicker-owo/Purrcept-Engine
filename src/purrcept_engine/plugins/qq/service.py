"""QQ 业务服务：入站消息过滤/重放/语音解码、转发展开、历史分页与 RPC 回执管理。"""

from __future__ import annotations

import asyncio
import json
import math
import re
import time
from collections import deque
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from purrcept_core.models import AudioBlock, AudioBytes, TextBlock

from purrcept_engine.domain.stickers import StickerRecord
from purrcept_engine.errors import HostStateError, StorageError
from purrcept_engine.infrastructure.logging import redact_secrets
from purrcept_engine.plugin_system import (
    Admission,
    CallContext,
    CallOutcome,
    EvidenceInputError,
    EvidencePage,
    EvidencePort,
    EvidenceSnapshot,
    InputContext,
    InputSource,
    InputSubmission,
    NativeInputPort,
    PluginPorts,
)
from purrcept_engine.plugins.qq.client import QQClient
from purrcept_engine.plugins.qq.media import (
    MAX_VOICE_BYTES,
    MediaBusy,
    MediaOwner,
    QQMediaError,
    VoiceError,
    decode_voice,
)
from purrcept_engine.plugins.qq.messages import (
    HistoryCache,
    compact_message_metadata,
    event_digest,
    filter_reason,
    forward_ids,
    id_text,
    image_references,
    message_text,
    object_value,
    project_message,
)
from purrcept_engine.plugins.qq.parameters import Read
from purrcept_engine.plugins.qq.presentation import render_qq_input
from purrcept_engine.plugins.qq.settings import QQSettings
from purrcept_engine.plugins.qq.websocket import ConnectionRejected, Connector, QQCallError, Reply
from purrcept_engine.values import JsonObject, JsonValue, decode_object, encode_json

# 即使全局证据页长较大，QQ 历史分页单页也不超过 4000 字符，避免一次填满上下文。
_READ_PAGE_CHARS = 4000


def platform_data(reply: Reply) -> JsonValue:
    """校验 OneBot status/retcode/data 信封并返回 data；平台拒绝时抛出 QQCallError。"""
    response = reply.response
    status, retcode = response.get("status"), response.get("retcode")
    if status not in ("ok", "failed") or type(retcode) is not int or "data" not in response:
        raise ConnectionRejected("QQ 回包不符合已冻结 status/retcode/data 信封。")
    if status != "ok" or retcode != 0:
        message = response.get("message") or response.get("wording") or "平台明确拒绝"
        raise QQCallError(
            str(message),
            action=reply.action,
            phase="rejected",
            generation=reply.generation,
            echo=reply.echo,
            response=response,
        )
    return response["data"]


class QQService:
    """连接 QQ 传输层与宿主输入、证据、贴纸库和迟到回执端口的业务所有者。"""

    def __init__(
        self,
        instance_id: str,
        settings: QQSettings,
        base_dir: Path,
        ports: PluginPorts,
        connector: Connector,
    ) -> None:
        if (
            ports.evidence is None
            or ports.late_results is None
            or ports.native_inputs is None
            or ports.stickers is None
        ):
            raise RuntimeError("QQ 必须装配宿主原文、原生接管查询与迟到回执端口。")
        self.instance_id = instance_id
        self.settings = settings
        self.ports = ports
        self.evidence: EvidencePort = ports.evidence
        self.native_inputs: NativeInputPort = ports.native_inputs
        self.media = MediaOwner(settings, base_dir)
        self.stickers = ports.stickers
        self.cache = HistoryCache(settings)
        self.client = QQClient(settings, connector, self.event, self.gap)
        self._account = ""
        self._account_generation = 0
        self._diagnostics: deque[JsonObject] = deque(maxlen=64)
        self._counts: dict[str, int] = {}

    def snapshot(self) -> JsonObject:
        """返回连接状态、已确认账号、近期诊断与缺口计数。"""
        return {
            **self.client.snapshot(),
            "account_id": self._account or None,
            "diagnostics": list(self._diagnostics),
            "gap_counts": dict(self._counts),
        }

    async def prepare_request(self) -> JsonObject:
        """向模型动态上下文提供精简的账号、连接状态与缺口计数。"""
        state = self.snapshot()
        return {key: state[key] for key in ("account_id", "mode", "state", "reason", "gap_counts")}

    def gap(self, payload: JsonObject, reason: str) -> None:
        """记录一条不含正文与凭据的入站过滤或接管缺口诊断。"""
        self._counts[reason] = self._counts.get(reason, 0) + 1
        self._diagnostics.append(
            {
                "reason": reason,
                "self_id": id_text(payload.get("self_id")),
                "group_id": id_text(payload.get("group_id")),
                "user_id": id_text(payload.get("user_id")),
                "message_id": id_text(payload.get("message_id")),
                "received_at": time.time(),
            }
        )

    def scope(self, generation: int) -> str:
        """返回当前连接代次的缓存命名空间（未确认账号前按代次隔离）。"""
        return (
            self._account
            if self._account and self._account_generation == generation
            else "connection:" + str(generation)
        )

    def confirm_account(self, account: str, generation: int) -> None:
        """登记当前连接代次对应的已确认 QQ 账号。"""
        self._account, self._account_generation = account, generation

    async def event(self, payload: JsonObject, generation: int) -> None:
        """处理单条 OneBot 推送事件：过滤、去重重放、转发/语音准备并提交宿主输入。"""
        post_type = payload.get("post_type")
        if post_type not in ("message", "message_sent", "notice"):
            return
        if reason := filter_reason(payload, self.settings):
            self.gap(payload, reason)
            return
        account = id_text(payload.get("self_id")).strip()
        sender = id_text(payload.get("user_id")).strip()
        group = id_text(payload.get("group_id")).strip()
        if not account.isascii() or not account.isdigit() or int(account) <= 0 or not sender:
            self.gap(payload, "invalid_source_identity")
            return
        self._account, self._account_generation = account, generation
        if post_type == "message" and account == sender:
            return
        chat = "group" if group else "private"
        target = group or sender
        message = project_message(payload, chat=chat, target_id=target)
        received = datetime.now(UTC)
        native_identity = id_text(payload.get("message_id")).strip()
        if post_type == "message" and native_identity:
            source = InputSource(
                self.instance_id,
                account,
                chat + ":" + target,
                "qq.message.received",
                native_identity,
                sender,
                id_text(message.get("sender_name")).strip() or None,
                reply_to_native_event_id=id_text(message.get("reply_message_id")).strip() or None,
            )
            # 先按原生事件摘要核对重放，避免重连后因缓存/贴纸变化误判为新事件
            if await self._replay_native(source, payload, received):
                return
        missing: list[str] = []
        raw_time = payload.get("time")
        if (
            type(raw_time) in (int, float)
            and isinstance(raw_time, (int, float))
            and math.isfinite(raw_time)
        ):
            try:
                occurred = datetime.fromtimestamp(raw_time, UTC)
            except (ValueError, OSError, OverflowError) as error:
                raise ConnectionRejected("QQ 事件时间超出实际时间范围。") from error
        elif raw_time is None:
            occurred = received
            missing.append("平台没有提供发生时间；occurred_at 使用明确接收时间。")
        else:
            raise ConnectionRejected("QQ 事件 time 必须为有限 Unix 秒。")

        if post_type == "notice":
            notice = payload.get("notice_type")
            if notice == "notify" and payload.get("sub_type") == "poke":
                kind, text = "qq.poke.received", "收到戳一戳"
            elif notice == "group_msg_emoji_like":
                if sender == account:
                    return
                kind, text = "qq.reaction.received", "收到消息回应"
            elif notice in {"group_upload", "offline_file"}:
                if not isinstance(payload.get("file"), dict):
                    raise ConnectionRejected("QQ 文件通知缺少文件信息。")
                kind, text = "qq.file.received", "收到文件"
            else:
                return
            native_id = None  # notice 的 message_id 指向目标消息，不能作为通知去重键
        else:
            try:
                message = await self.resolve_message(
                    payload, chat=chat, target_id=target, generation=generation
                )
            except MediaBusy:
                self.gap(payload, "media_work_capacity")
                return
            kind, text = "qq.message.received", str(message["text"])
            native_id = id_text(payload.get("message_id")).strip() or None
            if post_type == "message_sent":
                self.cache.remember(account, message)
                return

        voices: list[AudioBlock] = []
        segments = payload.get("message")
        voice_segments = (
            [
                object_value(value)
                for value in segments
                if object_value(value).get("type") == "record"
            ]
            if isinstance(segments, list)
            else []
        )
        voice_size = 0
        for index, segment in enumerate(voice_segments, start=1):
            voice_data = object_value(segment.get("data"))
            url = voice_data.get("url")
            file = voice_data.get("file")
            if index > 4:
                missing.append(f"QQ 语音第 {index} 段超过单条消息的读取数量上限。")
                continue
            try:
                try:
                    if not isinstance(url, str) or not url.strip():
                        raise QQMediaError("平台没有提供可下载的地址。")
                    audio = await self.media.voice(url)
                except QQMediaError:
                    # QQ 可能以 .amr 命名 SILK；降级请求 OneBot 服务端转码
                    if not isinstance(file, str) or not file.strip():
                        raise
                    audio = await self._converted_voice(file, generation)
                if voice_size + len(audio) > MAX_VOICE_BYTES:
                    raise QQMediaError("同一消息的语音总量超过 20 MiB。")
            except QQMediaError as error:
                missing.append(f"QQ 语音第 {index} 段未取得：{error}")
            else:
                voice_size += len(audio)
                voices.append(
                    AudioBlock(AudioBytes(audio, "audio/wav"), alt_text=f"QQ 语音第 {index} 段")
                )

        # 仅写入精简元数据与事件 SHA-256，避免将数百 KB 的原始 OneBot 帧和转发大包灌入 SQLite
        compact_message = compact_message_metadata(message, payload)
        details: JsonObject = {
            "plugin": self.instance_id,
            "post_type": payload.get("post_type"),
            "event_type": (
                payload.get("notice_type") if post_type == "notice" else payload.get("message_type")
            ),
            "raw_event_sha256": event_digest(payload),
            "message": compact_message,
            "pixels_acquired": False,
            "media_acquired_count": 0,
            "media_expected_count": len(image_references(payload.get("message"))),
            "voice_expected_count": len(voice_segments),
            "voice_acquired_count": len(voices),
        }
        readable_text = render_qq_input(
            payload,
            message,
            occurred,
            known_messages=self.cache.read(account, chat, target, 100),
        )
        # 私聊消息/私聊附件及群聊直接 @ 获得保底最低唤起资格
        input_context = InputContext(
            encode_json(details).decode(),
            minimum_wake=message["mentioned_self"] is True
            or (kind in {"qq.message.received", "qq.file.received"} and chat == "private"),
            missing_materials=tuple(missing),
        )
        submission = InputSubmission(
            InputSource(
                self.instance_id,
                account,
                chat + ":" + target,
                kind,
                native_id,
                sender,
                id_text(message.get("sender_name")).strip() or None,
                reply_to_native_event_id=id_text(message.get("reply_message_id")).strip() or None,
            ),
            text,
            occurred,
            received,
            (),
            input_context,
        ).with_content(
            f"me.{self.settings.phone_id}.{self.settings.segment}",
            (TextBlock(readable_text), *voices),
        )
        if await self._submit_input(submission, payload) is not None and post_type == "message":
            self.cache.remember(account, message)

    async def _converted_voice(self, file: str, generation: int) -> bytes:
        """请求 OneBot 将 SILK 等语音转为 MP3 后解码为 WAV。"""
        try:
            resolved = await self.client.request(
                "get_record", {"file": file}, generation=generation
            )
            source = object_value(platform_data(resolved)).get("file")
            if not isinstance(source, str) or not source:
                raise QQMediaError("平台未返回可转换的语音来源。")
            reply = await self.client.request(
                "get_record", {"file": source, "out_format": "mp3"}, generation=generation
            )
            result = object_value(platform_data(reply))
            encoded = result.get("base64")
            if isinstance(encoded, str) and encoded:
                data = self.media.decode_base64(encoded.removeprefix("base64://"))
                return await self.media.io(lambda: decode_voice(data))
            url = result.get("url")
            if isinstance(url, str) and url:
                return await self.media.voice(url)
            raise QQMediaError("平台未返回可读取的转码音频。")
        except (QQCallError, ConnectionRejected, VoiceError) as error:
            detail = redact_secrets(str(error)).strip()
            suffix = f"：{detail}" if detail else "。"
            raise QQMediaError(f"平台无法转换或提供 QQ 语音{suffix}") from error

    async def _replay_native(
        self, source: InputSource, payload: JsonObject, received: datetime
    ) -> bool:
        """检测同原生消息 ID 的重放事件；内容一致则复用首次接管，冲突则拒收并记录缺口。"""
        previous = await self.native_inputs.query_native_input(source)
        if previous is None:
            return False
        details = decode_object(previous.context.details_json.encode())
        message = details.get("message")
        digest = details.get("raw_event_sha256")
        raw_event = details.get("raw_event")
        if not isinstance(message, dict) or (
            not isinstance(digest, str) and not isinstance(raw_event, dict)
        ):
            raise StorageError("QQ 权威接管缺少原生事件摘要或消息元数据。", code="invalid_record")

        if isinstance(digest, str):
            same = digest == event_digest(payload)
        else:
            assert isinstance(raw_event, dict)
            same = json.dumps(raw_event, sort_keys=True, allow_nan=False) == json.dumps(
                payload, sort_keys=True, allow_nan=False
            )
        if not same:
            self.gap(payload, "source_conflict")
            return True

        cached_message: JsonObject = (
            message if "text" in message else {**message, "text": previous.text}
        )
        if previous.media:
            self.cache.remember(source.account_id, cached_message)
            return True

        replay = InputSubmission(
            previous.source,
            previous.text,
            previous.occurred_at,
            received,
            (),
            previous.context,
        )
        if await self._submit_input(replay, payload) is not None:
            self.cache.remember(source.account_id, cached_message)
        return True

    async def _submit_input(
        self, submission: InputSubmission, payload: JsonObject
    ) -> Admission | None:
        """向宿主提交输入，捕获预期冲突/容量拒收并记入缺口诊断。"""
        try:
            return await self.ports.inputs.submit(submission)
        except StorageError as error:
            if error.code == "source_conflict":
                self.gap(payload, "source_conflict")
            elif error.code == "input_capacity":
                self.gap(payload, "host_input_capacity")
            else:
                raise
            return None
        except HostStateError:
            if self.client.snapshot()["state"] not in ("stopping", "closed"):
                raise
            self.gap(payload, "host_ingress_stopped")
            return None

    async def resolve_message(
        self,
        payload: JsonObject,
        *,
        chat: str,
        target_id: str,
        generation: int,
        context: CallContext | None = None,
    ) -> JsonObject:
        """补全消息投影：匹配贴纸标签、检查回复归属并展开最多 3 层/12 次合并转发。"""
        result = project_message(payload, chat=chat, target_id=target_id)
        image_items = result.get("images")
        if isinstance(image_items, list) and image_items:
            for image in image_items:
                if isinstance(image, dict):
                    matched = await self._match_sticker(image)
                    if matched is not None:
                        image.update(
                            {
                                "kind": "sticker",
                                "sticker_id": matched.sticker_id,
                                "tag": matched.tag,
                            }
                        )
        reply_id = id_text(result.get("reply_message_id"))
        if reply_id:
            quoted = self.cache.find(self.scope(generation), chat, target_id, reply_id)
            result["reply_to_self"] = (
                None
                if quoted is None
                else quoted.get("sender_id") in (self.scope(generation), "self")
            )
        pending = [(identity, 0) for identity in forward_ids(payload.get("message"))]
        seen: set[str] = set()
        forwards: list[JsonValue] = []
        issues: list[JsonValue] = []
        while pending:
            identity, depth = pending.pop(0)
            if identity in seen:
                continue
            if depth >= 3 or len(seen) >= 12:
                issues.append({"id": identity, "reason": "转发展开已达到既定层数/调用边界"})
                continue
            seen.add(identity)
            try:
                reply = await self.client.request(
                    "get_forward_msg",
                    {"id": identity, "message_id": identity},
                    context=context,
                    generation=generation,
                )
                data = platform_data(reply)
            except QQCallError as error:
                issues.append({"id": identity, "phase": error.phase, "reason": str(error)})
                continue
            nodes = object_value(data).get("messages", object_value(data).get("message"))
            if not isinstance(nodes, list):
                raise ConnectionRejected("get_forward_msg 缺少实际节点数组。")
            forwards.append(
                {
                    "id": identity,
                    "nodes": nodes,
                    "node_count": len(nodes),
                    "depth": depth,
                }
            )
            lines: list[str] = []
            for node in nodes:
                if not isinstance(node, dict):
                    issues.append({"id": identity, "reason": "转发节点不是对象"})
                    continue
                body = object_value(node.get("data")) if node.get("type") == "node" else node
                content = body.get("content", body.get("message"))
                sender = object_value(body.get("sender"))
                label = id_text(sender.get("nickname", body.get("nickname", body.get("name"))))
                lines.append((label + ": " if label else "") + message_text(content))
                pending.extend((child, depth + 1) for child in forward_ids(content))
            result["text"] = (
                str(result["text"]) + "\n[合并转发 id=" + identity + "]\n" + "\n".join(lines)
            )
        if forwards or issues:
            result["forward"] = {"nodes": forwards, "issues": issues, "complete": not issues}
        return result

    async def raw_reply(self, reply: Reply) -> str:
        """将原始 RPC 响应保存为证据快照并返回 evidence_id。"""
        snapshot = EvidenceSnapshot(
            evidence_id=self.instance_id + ":qq:rpc:" + reply.echo,
            version=1,
            kind="qq.rpc",
            text=encode_json(reply.response).decode(),
            source_json=encode_json(
                {
                    "plugin": self.instance_id,
                    "action": reply.action,
                    "generation": reply.generation,
                    "echo": reply.echo,
                }
            ).decode(),
            occurred_at=reply.received_at,
        )
        saved = await self.evidence.put_evidence(snapshot)
        return saved.evidence_id

    async def reply_outcome(
        self, reply: Reply, project: Callable[[JsonValue], JsonObject]
    ) -> CallOutcome:
        """保存原始回包后校验协议并投影为能力回执。"""
        reference = await self.raw_reply(reply)
        try:
            data = platform_data(reply)
            value = project(data)
        except QQCallError as error:
            return self.error_outcome(error, reference)
        except ConnectionRejected as error:
            return CallOutcome(
                "unknown",
                {
                    "action": reply.action,
                    "phase": "received_invalid_response",
                    "raw_ref": reference,
                },
                type(error).__name__,
                str(error),
            )
        value["raw_ref"] = reference
        return CallOutcome("confirmed", value)

    def error_outcome(self, error: QQCallError, reference: str | None = None) -> CallOutcome:
        """将 QQCallError 转换为 failed 或 unknown 能力回执。"""
        value: JsonObject = {"action": error.action, "phase": error.phase}
        if reference is not None:
            value["raw_ref"] = reference
        if error.response is not None and "retcode" in error.response:
            value["retcode"] = error.response.get("retcode")
        return CallOutcome(
            "unknown" if error.phase == "unknown" else "failed",
            value,
            type(error).__name__,
            str(error),
        )

    async def rpc(
        self,
        action: str,
        params: JsonObject,
        context: CallContext,
        project: Callable[[JsonValue], JsonObject],
        *,
        temporary: tuple[Path, ...] = (),
        generation: int | None = None,
    ) -> CallOutcome:
        """发起一次 OneBot RPC，并挂载迟到回包记录与临时附件回收。"""
        late_port = self.ports.late_results
        if late_port is None:
            raise RuntimeError("QQ 迟到回执端口消失。")

        async def late(reply: Reply) -> None:
            try:
                await late_port.record(context, await self.reply_outcome(reply, project))
            finally:
                if temporary:
                    await self.media.io(lambda: self.media.release(temporary))

        try:
            reply = await self.client.request(
                action, params, context=context, generation=generation, on_late=late
            )
        except QQCallError as error:
            if error.phase != "unknown" and temporary:
                await self.media.io(lambda: self.media.release(temporary))
            return self.error_outcome(error)
        outcome = await self.reply_outcome(reply, project)
        if temporary:
            await self.media.io(lambda: self.media.release(temporary))
        return outcome

    async def lookup(
        self,
        action: str,
        params: JsonObject,
        context: CallContext,
        *,
        generation: int | None = None,
    ) -> tuple[JsonValue, str]:
        """执行前置只读查询，返回平台 data 与原始回包 evidence_id。"""
        reply = await self.client.request(action, params, context=context, generation=generation)
        reference = await self.raw_reply(reply)
        return platform_data(reply), reference

    async def file_result(
        self, context: CallContext, operation: Callable[[], Awaitable[CallOutcome]]
    ) -> CallOutcome:
        """托管贴纸入库等本地持久化操作；若等待被取消则在完成后走迟到回执上报。"""
        late_port = self.ports.late_results
        if late_port is None:
            raise RuntimeError("QQ 迟到回执端口消失。")
        future: asyncio.Future[CallOutcome] = asyncio.get_running_loop().create_future()
        observed = asyncio.Event()
        detached = False

        def consume(owner: asyncio.Future[CallOutcome]) -> None:
            if not owner.cancelled():
                owner.exception()

        future.add_done_callback(consume)

        async def actual() -> None:
            try:
                outcome = await operation()
            except BaseException as error:
                future.set_exception(error)
                await observed.wait()
                if detached:
                    raise
                return
            future.set_result(outcome)
            await observed.wait()
            if detached:
                await late_port.record(context, outcome)

        self.client.own_file_result(actual)
        try:
            return await asyncio.shield(future)
        except asyncio.CancelledError:
            detached = True
            raise
        finally:
            observed.set()

    async def read(self, parameters: Read, context: CallContext) -> CallOutcome:
        """读取私聊或群聊历史消息（失败时降级本地缓存），以受限快照分页返回。"""
        if parameters.cursor is not None:
            page = await self.evidence.read_evidence_cursor(
                parameters.cursor, max_chars=min(self.evidence.page_chars, _READ_PAGE_CHARS)
            )
            return self.history_page(page)
        chat, target = parameters.chat, parameters.target_id
        if chat is None or target is None:
            raise RuntimeError("QQ 首读参数未经真实边界校验。")
        count = min(100, max(1, parameters.count if parameters.count is not None else 20))
        action = "get_group_msg_history" if chat == "group" else "get_friend_msg_history"
        params: JsonObject = {
            "group_id" if chat == "group" else "user_id": int(target),
            "count": count,
        }
        source = "platform"
        failure: JsonObject | None = None
        raw_reference: str | None = None
        generation = self.client.generation
        try:
            data, raw_reference = await self.lookup(action, params, context)
            items = data if isinstance(data, list) else object_value(data).get("messages")
            if not isinstance(items, list) or any(not isinstance(item, dict) for item in items):
                raise ConnectionRejected("QQ 历史响应没有完整 messages 对象数组。")
            messages: list[JsonValue] = []
            for item in items:
                message = await self.resolve_message(
                    object_value(item),
                    chat=chat,
                    target_id=target,
                    generation=generation,
                    context=context,
                )
                messages.append(message)
                self.cache.remember(self.scope(generation), message)
        except QQCallError as error:
            if error.response is not None and error.echo is not None:
                raw_reference = self.instance_id + ":qq:rpc:" + error.echo
            messages = self.cache.read(self.scope(generation), chat, target, count)
            if not messages:
                value = self.error_outcome(error).value
                failure_result: JsonObject = {
                    "chat": chat,
                    "target_id": target,
                    "source": "unavailable",
                    "messages": None,
                    "platform_failure": value,
                    "coverage": {"complete": None, "cache_available": False},
                }
                if raw_reference is not None:
                    failure_result["raw_ref"] = raw_reference
                return CallOutcome("failed", failure_result, type(error).__name__, str(error))
            source = "cache"
            failure = {
                "type": type(error).__name__,
                "message": str(error),
                "phase": error.phase,
                "retcode": None if error.response is None else error.response.get("retcode"),
            }
        metadata: JsonObject = {
            "plugin": self.instance_id,
            "kind": "qq.history",
            "chat": chat,
            "target_id": target,
            "source": source,
            "platform_failure": failure,
            "raw_ref": raw_reference,
            "requested_count": count,
            "coverage": {
                "known_count": len(messages),
                "complete": None,
                "remote_total": None,
            },
        }
        page_items: list[JsonValue] = []
        for item in messages:
            projected = await self.history_item(object_value(item), metadata)
            page_items.append(projected)
        snapshot = EvidenceSnapshot(
            evidence_id=self.instance_id + ":qq:history:" + uuid4().hex,
            version=1,
            kind="qq.history",
            text=encode_json(messages).decode(),
            items_json=encode_json(page_items).decode(),
            source_json=encode_json(metadata).decode(),
            occurred_at=time.time(),
        )
        saved = await self.evidence.put_evidence(snapshot)
        try:
            page = await self.evidence.read_evidence(
                saved.evidence_id, max_chars=min(self.evidence.page_chars, _READ_PAGE_CHARS)
            )
        except EvidenceInputError as error:
            return CallOutcome(
                "failed",
                {
                    **metadata,
                    "messages": None,
                    "capacity_error": str(error),
                    "evidence_ref": saved.evidence_id,
                    "version": saved.version,
                    "entry": "read_evidence",
                },
                type(error).__name__,
                str(error),
            )
        return self.history_page(page)

    async def history_item(self, message: JsonObject, source: JsonObject) -> JsonObject:
        """保存单条历史消息原文证据，并生成适合分页展示的精简条目（超长正文拆为 body_ref）。"""
        identity = self.instance_id + ":qq:message:" + uuid4().hex
        metadata = {**source, "message_id": message.get("message_id")}
        original = EvidenceSnapshot(
            evidence_id=identity,
            version=1,
            kind="qq.history.message",
            text=encode_json(message).decode(),
            source_json=encode_json(metadata).decode(),
            occurred_at=time.time(),
        )
        await self.evidence.put_evidence(original)
        item: JsonObject = {
            "message_id": message.get("message_id"),
            "sender_id": message.get("sender_id"),
            "sender_name": message.get("sender_name"),
            "time": message.get("time"),
            "text": message.get("text"),
            "original_ref": original.evidence_id,
        }
        page_chars = min(self.evidence.page_chars, _READ_PAGE_CHARS)
        if len(encode_json(item).decode()) + 2 <= page_chars:
            return item

        body = EvidenceSnapshot(
            evidence_id=identity + ":body",
            version=1,
            kind="qq.history.body",
            text=id_text(message.get("text")),
            source_json=encode_json({**metadata, "original_ref": identity}).decode(),
            occurred_at=time.time(),
        )
        await self.evidence.put_evidence(body)
        return {
            "message_id": message.get("message_id"),
            "sender_id": message.get("sender_id"),
            "time": message.get("time"),
            "text": None,
            "body_ref": body.evidence_id,
            "original_ref": original.evidence_id,
        }

    def history_page(self, page: EvidencePage) -> CallOutcome:
        """校验游标归属并将分页快照转换为能力回执。"""
        snapshot = page.snapshot
        if snapshot.kind != "qq.history":
            raise EvidenceInputError("游标不是 QQ 历史快照。")
        metadata = decode_object(snapshot.source_json.encode())
        if metadata.get("plugin") != self.instance_id or metadata.get("kind") != "qq.history":
            raise EvidenceInputError("QQ 历史游标不属于当前插件。")
        raw_items: object = json.loads(page.text)
        items = decode_object(encode_json({"items": raw_items}))["items"]
        value: JsonObject = {
            "chat": metadata.get("chat"),
            "target_id": metadata.get("target_id"),
            "source": metadata.get("source"),
            "requested_count": metadata.get("requested_count"),
            "coverage": {
                key: object_value(metadata.get("coverage")).get(key)
                for key in ("known_count", "complete", "remote_total")
            },
            "messages": items,
            "evidence_ref": snapshot.evidence_id,
            "next_cursor": page.next_cursor,
        }
        if metadata.get("platform_failure") is not None:
            value["platform_failure"] = metadata["platform_failure"]
        if metadata.get("raw_ref") is not None:
            value["raw_ref"] = metadata["raw_ref"]
        return CallOutcome("confirmed", value, media=snapshot.media)

    async def _match_sticker(self, image: JsonObject) -> StickerRecord | None:
        digests: set[str] = set()
        for key in ("md5", "file_md5", "file_unique", "file", "file_id", "filename", "name"):
            value = image.get(key)
            if isinstance(value, str) and (match := re.search(r"[0-9a-fA-F]{32}", value)):
                digests.add(match.group().lower())
        if not digests:
            return None
        return next((item for item in await self.stickers.list() if item.digest in digests), None)

    def resources_released(self) -> bool:
        """返回传输连接与媒体资源是否均已释放。"""
        return self.client.resources_released() and self.media.resources_released()

    async def close(self) -> None:
        """先关闭传输连接和在途 echo，再清理媒体临时文件与 HTTP 客户端。"""
        results = list(await asyncio.gather(self.client.close(), return_exceptions=True))
        results.extend(await asyncio.gather(self.media.close(), return_exceptions=True))
        errors = [result for result in results if isinstance(result, BaseException)]
        if len(errors) == 1:
            raise errors[0]
        if errors:
            raise BaseExceptionGroup("QQ 插件资源收尾失败。", errors)
