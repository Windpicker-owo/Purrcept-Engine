"""Engine 的核心嵌入门面：统一暴露启动、关闭、刺激接管、行动执行与状态/审查/存储查询。"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from purrcept_core.models import DecisionBackend, ModelBackend

from purrcept_engine.app.bootstrap import EngineAssembly
from purrcept_engine.app.config import EngineConfig
from purrcept_engine.app.ingress import InputAdmissionService
from purrcept_engine.app.lifecycle import (
    EngineState,
    ExecutorFactory,
    HostLifecycle,
    HostPhase,
    HostSnapshot,
)
from purrcept_engine.app.panel import ControlRequest
from purrcept_engine.app.queries import HostQueries
from purrcept_engine.domain.activities.models import ActivityCommand, ActivityRecord, CommandKind
from purrcept_engine.domain.controls.models import ControlRecord
from purrcept_engine.domain.execution.catalog import Catalog
from purrcept_engine.domain.execution.models import ActionRecord
from purrcept_engine.domain.inputs.models import (
    Admission,
    InputContext,
    InputRecord,
    InputSource,
    InputSubmission,
)
from purrcept_engine.domain.model_requests.models import RequestRecord
from purrcept_engine.domain.notebook.embedding import EmbeddingProvider, Reranker
from purrcept_engine.domain.subject.models import InputProcessing
from purrcept_engine.errors import HostStateError
from purrcept_engine.infrastructure.sqlite import PeerAdmission, PeerCheckpoint
from purrcept_engine.plugin_system import PairingOperation, PluginFactory, PreviewFrame
from purrcept_engine.values import JsonObject

__all__ = ["EngineHost", "ExecutorFactory", "HostPhase", "HostSnapshot"]


class EngineHost:
    """单主体连续运行宿主，负责管理存储、模型、插件、隔离执行器与主脑生命周期。"""

    def __init__(
        self,
        config: EngineConfig,
        *,
        plugin_factories: Mapping[str, PluginFactory] | None = None,
        executor_factory: ExecutorFactory | None = None,
        console_output: Callable[[str], None] = print,
        generation_backends: Mapping[str, ModelBackend] | None = None,
        decision_backends: Mapping[str, DecisionBackend] | None = None,
        plugin_embeddings: Mapping[str, EmbeddingProvider] | None = None,
        plugin_rerankers: Mapping[str, Reranker] | None = None,
        on_data_dir_acquired: Callable[[Path], None] | None = None,
    ) -> None:
        """校验配置与插件声明并创建尚未启动的宿主实例（构造期不连接外部服务）。"""
        self._state = EngineState(
            config,
            plugin_factories=plugin_factories,
            executor_factory=executor_factory,
            console_output=console_output,
            generation_backends=generation_backends,
            decision_backends=decision_backends,
            plugin_embeddings=plugin_embeddings,
            plugin_rerankers=plugin_rerankers,
            on_data_dir_acquired=on_data_dir_acquired,
        )
        self._lifecycle = HostLifecycle(self._state)
        self._inputs = InputAdmissionService(self._state, self._lifecycle)
        self._queries = HostQueries(self._state, self._lifecycle)
        self._assembly = EngineAssembly(self._state, self, self._lifecycle)
        self._lifecycle.bind_start(self._assembly.start)

    @property
    def config(self) -> EngineConfig:
        """返回本宿主启动时的不可变配置快照。"""
        return self._state.config

    @property
    def catalog(self) -> Catalog:
        """返回冻结的能力目录。"""
        return self._state.prepared.catalog

    async def start(self) -> HostSnapshot:
        """按依赖顺序启动存储、模型、插件、执行器与主体循环，返回生命周期快照。"""
        if self.config.room:
            key, room = self.config.room
            current = room.hosts.get(key)
            if current is None or current.query().phase in {"closed", "failed"}:
                room.hosts[key] = self
        snapshot = await self._lifecycle.start()
        if self.config.room and snapshot.phase == "running":
            key, room = self.config.room
            room.checkpoint = max(await self.peer_checkpoint(), room.checkpoint)
            room.hosts[key] = self
        return snapshot

    async def is_resting(self) -> bool:
        """读取本主体当前是否处于睡眠休息状态。"""
        return await self._lifecycle.running_store().time.get_rest() is not None

    async def peer_checkpoint(self) -> PeerCheckpoint:
        """读取同住同伴互动防循环步数检查点。"""
        return await self._lifecycle.running_store().peer_checkpoint()

    async def receive_peer(self, submission: InputSubmission, peer: PeerAdmission) -> Admission:
        """接管来自同住同伴的显式室内互动刺激。"""
        return await self._inputs.submit(submission, peer=peer)

    async def submit(self, submission: InputSubmission) -> Admission:
        """向收件箱提交外部刺激输入并返回接管凭证。"""
        return await self._inputs.submit(submission)

    async def query_input(self, input_id: str) -> InputRecord | None:
        """按输入 ID 查询原文、来源与媒体引用。"""
        return await self._queries.query_input(input_id)

    async def query_native_input(self, source: InputSource) -> InputRecord | None:
        """按平台原生来源五元组查询首次接管记录。"""
        return await self._queries.query_native_input(source)

    async def query_processing(self, input_id: str) -> InputProcessing | None:
        """查询指定输入的当前调度阶段与处置原因。"""
        return await self._queries.query_processing(input_id)

    async def execute(
        self,
        source: str,
        *,
        input_id: str | None = None,
        can_start: Callable[[], bool] | None = None,
        presented_call_ids: frozenset[str] = frozenset(),
    ) -> ActionRecord:
        """在隔离 Worker 中执行一段 Python 行动代码，返回完整调用回执。"""
        self._lifecycle.check_ready_dispatch()
        execution = self._state.execution
        if execution is None:
            raise HostStateError("执行服务尚未装配。")

        def eligible() -> bool:
            if self._state.phase in ("closing", "closed"):
                return False
            self._lifecycle.check_ready_dispatch()
            return can_start is None or can_start()

        return await execution.execute(
            source,
            input_id=input_id,
            can_start=eligible,
            presented_call_ids=presented_call_ids,
        )

    async def query_action(self, action_id: str) -> ActionRecord | None:
        """查询行动记录及其逐次能力调用回执历史。"""
        return await self._queries.query_action(action_id)

    async def invoke(
        self,
        path: str,
        arguments: JsonObject,
        *,
        input_id: str | None = None,
        can_start: Callable[[], bool] | None = None,
        timeout_seconds: float | None = None,
        before_start: Callable[[], Awaitable[float | None]] | None = None,
        on_admitted: Callable[[str], None] | None = None,
    ) -> ActionRecord:
        """按能力路径直接调用单项已注册能力并返回行动回执。"""
        self._lifecycle.check_ready_dispatch()
        execution = self._state.execution
        if execution is None:
            raise HostStateError("执行服务尚未装配。")

        def eligible() -> bool:
            if self._state.phase in ("closing", "closed"):
                return False
            self._lifecycle.check_ready_dispatch()
            return can_start is None or can_start()

        return await execution.invoke(
            path,
            arguments,
            input_id=input_id,
            can_start=eligible,
            timeout_seconds=timeout_seconds,
            before_start=before_start,
            on_admitted=on_admitted,
        )

    async def control_activity(
        self,
        command: CommandKind,
        *,
        activity_id: str | None = None,
        definition: str | None = None,
        goal: str | None = None,
        additional_seconds: float | None = None,
        reason: str | None = None,
        instructions: str | None = None,
        capabilities: list[str] | None = None,
    ) -> ActivityCommand:
        """提交后台活动控制命令并返回受理与确认记录。"""
        self._lifecycle.running_store()
        service = self._state.activities
        if service is None:
            raise HostStateError("活动服务尚未装配。")
        result = await service.command(
            uuid4().hex,
            command,
            activity_id=activity_id,
            definition=definition,
            goal=goal,
            additional_seconds=additional_seconds,
            reason=reason,
            instructions=instructions,
            capabilities=capabilities,
        )
        if not isinstance(result, ActivityCommand):
            raise HostStateError("该活动需要先由主脑完成恢复核对。")
        return result

    async def query_activity(self, activity_id: str) -> ActivityRecord | None:
        """查询后台活动的控制状态、预算与核对标记。"""
        return await self._queries.query_activity(activity_id)

    async def query_request(self, request_id: str) -> RequestRecord | None:
        """读取逻辑模型请求记录及其传输尝试明细。"""
        return await self._queries.query_request(request_id)

    async def query_model_usage(self, *, since: float) -> JsonObject:
        """汇总从指定 Unix 时间戳开始的模型调用与 token 用量。"""
        return await self._queries.query_model_usage(since=since)

    async def storage_stats(self) -> JsonObject:
        """读取 SQLite 数据库体积、WAL 体积、空闲页与外部媒体目录统计。"""
        return await self._queries.storage_stats()

    async def run_storage_maintenance(self, *, optimize: bool = False) -> JsonObject:
        """立即执行一次在线数据清理与增量空间回收，返回清理报告与最新存储统计。"""
        return await self._lifecycle.run_storage_maintenance(optimize=optimize)

    def query_health(self) -> JsonObject:
        """读取宿主及各组件的健康状态快照。"""
        return self._queries.query_health()

    async def phone_pairing(
        self,
        target: str,
        *,
        operation: PairingOperation = "read",
        expected_device_id: str | None = None,
    ) -> JsonObject:
        """查询、开启或替换已装配 Phone 插件的扫码配对窗口。"""
        runtime = self._state.plugins.get(target)
        if self._state.phase != "running" or runtime is None or runtime.phone_pairing is None:
            raise HostStateError("Phone 尚未启用。请在设备页保存手机设置，再正常重启 Engine。")
        pairing = runtime.phone_pairing
        if operation == "replace":
            if expected_device_id is None:
                raise HostStateError("重新配对需要当前手机身份，请先读取配对状态。")
            return await pairing.replace(expected_device_id)
        return await (pairing.open() if operation == "open" else pairing.read())

    async def query_chat(self, *, limit: int = 40) -> JsonObject:
        """读取本机 Web 对话调试台的近期消息与能力输出流水。"""
        return await self._queries.query_chat(limit=limit)

    async def submit_chat(self, text: str, *, sender_name: str = "Web 管理员") -> JsonObject:
        """从本机 Web 后台向主体发送一条直接唤醒消息。"""
        now = datetime.now(UTC)
        source = InputSource(
            "console",
            "local",
            "web-admin",
            "text",
            uuid4().hex,
            sender_id="web-admin",
            display_name=sender_name,
        )
        admitted = await self.submit(
            InputSubmission(source, text, now, now, context=InputContext(minimum_wake=True))
        )
        return {"input_id": admitted.input_id, "duplicate": admitted.duplicate}

    async def query_panel(self) -> JsonObject:
        """读取 Web 面板所需的运行概况与设备状态快照。"""
        return await self._queries.query_panel()

    async def submit_control(self, request: ControlRequest) -> ControlRecord:
        """提交本机面板快捷控制或人工审查评价，返回受理记录。"""
        self._lifecycle.check_ready_dispatch()
        if self._state.panel is None:
            raise HostStateError("面板控制尚未装配。")
        return await self._state.panel.submit(request)

    async def query_control(self, request_id: str) -> JsonObject | None:
        """查询面板控制请求记录及关联行动/活动命令回执。"""
        return await self._queries.query_control(request_id)

    def query_preview(self, target: str) -> PreviewFrame | None:
        """读取设备当前缓存的预览画面帧。"""
        return self._queries.query_preview(target)

    async def query_reviews(self, before: str | None = None, *, kind: str = "action") -> JsonObject:
        """分页读取可人工审查的行动、调用或前台轮次列表。"""
        return await self._queries.query_reviews(before, kind=kind)

    async def query_review(self, action_id: str) -> JsonObject | None:
        """读取行动所见刺激、完整执行材料与人工评价历史。"""
        return await self._queries.query_review(action_id)

    async def query_review_media(self, action_id: str, media_id: str) -> tuple[bytes, str] | None:
        """读取审查关联的原始刺激媒体字节与 MIME 类型。"""
        return await self._queries.query_review_media(action_id, media_id)

    def query(self) -> HostSnapshot:
        """同步返回当前宿主生命周期快照。"""
        return self._lifecycle.query()

    async def close(self) -> HostSnapshot:
        """停止接收新工作，并在关闭期限内等待所有资源归还。"""
        return await self._lifecycle.close()

    async def wait_closed(self, *, wait_seconds: float | None = None) -> HostSnapshot:
        """继续等待已发起的宿主关闭流程结束。"""
        return await self._lifecycle.wait_closed(wait_seconds=wait_seconds)
