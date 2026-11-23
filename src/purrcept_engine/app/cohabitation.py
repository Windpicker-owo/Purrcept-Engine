"""把同住同伴作为 world 下的可审计能力，向接收方收件箱投递互动。"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from purrcept_core.models import TextBlock
from pydantic import BaseModel, ConfigDict, Field

from purrcept_engine.domain.execution.catalog import CapabilityDeclaration, ObjectDeclaration
from purrcept_engine.domain.execution.providers import CallContext, CallOutcome, FunctionCapability
from purrcept_engine.domain.inputs.models import Admission, InputSource, InputSubmission
from purrcept_engine.errors import HostStateError
from purrcept_engine.infrastructure.logging import subject_logging
from purrcept_engine.infrastructure.sqlite.store import Store
from purrcept_engine.infrastructure.sqlite.store_inputs import PeerAdmission, PeerCheckpoint
from purrcept_engine.plugin_system.contracts import PluginBlueprint, PluginPorts, PluginRuntime

if TYPE_CHECKING:
    from purrcept_engine.app.host import EngineHost


class _Status(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


class _Whisper(_Status):
    text: str = Field(min_length=1)


class _Interact(_Status):
    action: str = Field(min_length=1)
    note: str = ""


class PeerRoom:
    """按根清单登记同伴名称和通道身份，将显式行动路由到已启动的宿主。"""

    def __init__(
        self,
        names: dict[str, str],
        accounts: dict[tuple[str, str], str],
        max_steps: int,
        cooldown_seconds: float,
    ) -> None:
        self.names = names
        self.accounts = accounts
        self.max_steps = max_steps
        self.cooldown_seconds = cooldown_seconds
        self.hosts: dict[str, EngineHost] = {}
        self.delivery_lock = asyncio.Lock()
        self.checkpoint: PeerCheckpoint = (0, 0, 0)

    def external_peer(self, receiver: str, source: InputSource) -> PeerAdmission | None:
        """用通道的原生消息类型与发送者账号识别同伴发言。"""
        channel, _, event = source.event_kind.partition(".")
        if event != "message.received" or not source.sender_id:
            return None
        sender = self.accounts.get((channel, source.sender_id))
        if sender is None or sender == receiver or source.sender_id == source.account_id:
            return None
        return PeerAdmission(sender)

    async def admit(
        self, store: Store, submission: InputSubmission, peer: PeerAdmission | None
    ) -> Admission:
        """在接收方所有的接管任务中串行分配室内步数，提交后才向全室公布。"""
        if peer is not None and peer.max_steps is not None:
            async with self.delivery_lock:
                peer = replace(peer, previous=max(peer.previous, self.checkpoint))
                admission = await store.admit(submission, peer=peer)
                self.checkpoint = max(await store.peer_checkpoint(), self.checkpoint)
                return admission
        admission = await store.admit(submission, peer=peer)
        if peer is None and not admission.duplicate:
            self.checkpoint = max(await store.peer_checkpoint(), self.checkpoint)
        return admission

    def blueprint(self, sender: str, target: str) -> PluginBlueprint:
        """为一个同伴冻结三项能力；调用时才取得目标宿主。"""
        identity = f"peer:{target}"
        status = CapabilityDeclaration(
            identity + ".status",
            identity,
            "status",
            "查询同住同伴的展示名、在线和休息状态。",
            _Status,
            5,
            "await {path}()",
            usage=f"可用 from world import {target} 导入这位同伴。",
        )
        whisper = CapabilityDeclaration(
            identity + ".whisper",
            identity,
            "whisper",
            "给同住同伴说一句悄悄话。",
            _Whisper,
            10,
            'await {path}(text="早安")',
        )
        interact = CapabilityDeclaration(
            identity + ".interact",
            identity,
            "interact",
            "向同住同伴做一个小动作，可附一句说明。",
            _Interact,
            10,
            'await {path}(action="递茶")',
        )

        async def show_status(params: _Status, context: CallContext) -> CallOutcome:
            host = self.hosts.get(target)
            phase = host.query().phase if host else "new"
            sleeping = None
            if host is not None and phase == "running":
                sleeping = await host.is_resting()
            return CallOutcome(
                "confirmed",
                {
                    "subject_id": target,
                    "display_name": self.names[target],
                    "phase": phase,
                    "online": phase == "running",
                    "sleeping": sleeping,
                },
            )

        async def deliver(kind: str, text: str, context: CallContext) -> CallOutcome:
            host = self.hosts.get(target)
            if host is None or host.query().phase != "running":
                return CallOutcome("failed", None, "peer_offline", f"同伴 {target} 当前离线。")
            origin = self.hosts.get(sender)
            if origin is None:
                return CallOutcome("failed", None, "peer_unavailable", f"主体 {sender} 尚未就绪。")
            previous = await origin.peer_checkpoint()
            peer = PeerAdmission(sender, self.max_steps, self.cooldown_seconds, previous)
            now = datetime.now(UTC)
            name = self.names[sender]
            source = InputSource("world", target, sender, kind, context.call_id, sender, name)
            label = "悄悄话" if kind == "world.whisper" else "动作"
            submission = InputSubmission(source, text, now, now).with_content(
                f"world.{sender}", (TextBlock(f"同住同伴 {name}（{sender}）的{label}：{text}"),)
            )
            try:
                with subject_logging(target):
                    admission = await host.receive_peer(submission, peer)
            except HostStateError as error:
                return CallOutcome("failed", None, "peer_unavailable", str(error))
            return CallOutcome(
                "confirmed",
                {
                    "subject_id": target,
                    "delivered": True,
                    "input_id": admission.input_id,
                    "disposition": admission.disposition,
                    "sleeping": admission.disposition == "sleeping",
                },
            )

        async def say(params: _Whisper, context: CallContext) -> CallOutcome:
            return await deliver("world.whisper", params.text, context)

        async def act(params: _Interact, context: CallContext) -> CallOutcome:
            text = params.action + ("：" + params.note if params.note else "")
            return await deliver("world.interact", text, context)

        async def build(ports: PluginPorts) -> PluginRuntime:
            return PluginRuntime(
                (
                    FunctionCapability(status, show_status),
                    FunctionCapability(whisper, say),
                    FunctionCapability(interact, act),
                )
            )

        return PluginBlueprint(
            (ObjectDeclaration(identity, target, self.names[target], "world"),),
            (status, whisper, interact),
            build,
        )
