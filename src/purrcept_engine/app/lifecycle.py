"""宿主内部资源台账、生命周期快照、有序资源释放与 SQLite 自动在线维护。"""

from __future__ import annotations

import asyncio
import importlib.util
import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Literal
from uuid import uuid4

from purrcept_core.models import DecisionBackend, ModelBackend

from purrcept_engine.app.assembly import prepare_plugins
from purrcept_engine.app.config import (
    EngineConfig,
    ExecutionSettings,
    GenerationModelSettings,
    StorageSettings,
)
from purrcept_engine.app.notebook_resources import NotebookAccess
from purrcept_engine.app.panel import PanelController
from purrcept_engine.app.subject import SubjectAssembly
from purrcept_engine.domain.activities.service import ActivityService
from purrcept_engine.domain.execution.catalog import Catalog
from purrcept_engine.domain.execution.ports import ActionExecutor, ExecutionJournal
from purrcept_engine.domain.execution.providers import CallOutcome, CapabilityImplementation
from purrcept_engine.domain.health import ComponentHealth
from purrcept_engine.domain.inputs.models import Admission
from purrcept_engine.domain.notebook.embedding import EmbeddingProvider, Reranker
from purrcept_engine.errors import ConfigError, HostStateError, StorageError
from purrcept_engine.infrastructure.locking import InstanceLock
from purrcept_engine.infrastructure.models.clients import DecisionResource, GenerationResource
from purrcept_engine.infrastructure.sqlite.maintenance import StorageRetentionPolicy
from purrcept_engine.infrastructure.sqlite.store import Store
from purrcept_engine.plugin_system import AudioOutputPort, PluginFactory, PluginRuntime
from purrcept_engine.values import JsonObject

_logger = logging.getLogger("purrcept_engine.app.host")

type HostPhase = Literal["new", "starting", "running", "closing", "closed", "failed"]

type ExecutorFactory = Callable[
    [Catalog, tuple[CapabilityImplementation, ...], ExecutionJournal, ExecutionSettings, Path],
    ActionExecutor,
]


@dataclass(frozen=True, slots=True)
class HostSnapshot:
    """宿主当前生命周期阶段与未归还资源快照。"""

    instance_id: str
    version: int
    phase: HostPhase
    pending_resources: tuple[str, ...]


def storage_retention_policy(settings: StorageSettings) -> StorageRetentionPolicy:
    """将配置中的 ``[storage]`` 字段转换为 SQLite 在线维护策略。"""
    return StorageRetentionPolicy(
        history_retention_days=settings.history_retention_days,
        evidence_ttl_hours=settings.evidence_ttl_hours,
        evidence_max_mb=settings.evidence_max_mb,
        media_retention_days=settings.media_retention_days,
        audio_retention_days=settings.audio_retention_days,
        media_max_mb=settings.media_max_mb,
        debug_trace_max_count=settings.debug_trace_max_count,
        debug_trace_max_mb=settings.debug_trace_max_mb,
        debug_trace_ttl_hours=settings.debug_trace_ttl_hours,
        maintenance_interval_minutes=settings.maintenance_interval_minutes,
    )


class EngineState:
    """单个 EngineHost 独占的运行资源台账。"""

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
        if not config.host.data_dir.is_absolute():
            raise HostStateError("创建宿主前必须显式解析数据目录。")
        if config.web.enabled:
            for module in ("starlette", "uvicorn"):
                if importlib.util.find_spec(module) is None:
                    raise ConfigError(f"web.enabled: 缺少依赖 {module}，请安装web extra。")
        self.config = config
        peers = ()
        if config.room:
            sender, room = config.room
            peers = tuple(
                (f"peer:{key}", room.blueprint(sender, key)) for key in room.names if key != sender
            )
        self.prepared = prepare_plugins(
            config.plugins,
            base_dir=config.plugin_base_dir,
            manifest_dir=config.manifest_dir,
            media_roots=config.media_roots,
            peers=peers,
            factories={} if plugin_factories is None else plugin_factories,
            console_output=console_output if config.console else None,
        )
        self.executor_factory = executor_factory
        self.generation_backends = MappingProxyType(dict(generation_backends or {}))
        self.decision_backends = MappingProxyType(dict(decision_backends or {}))
        self.plugin_embeddings = dict(plugin_embeddings or {})
        self.plugin_rerankers = dict(plugin_rerankers or {})
        instances = {
            instance_id
            for instance_id, blueprint in self.prepared.blueprints
            if blueprint.notebook is not None
        }
        if not (set(self.plugin_embeddings) | set(self.plugin_rerankers)) <= instances:
            raise ConfigError("向量和重排资源必须绑定已声明 Notebook 资源的插件实例。")
        for instance_id, blueprint in self.prepared.blueprints:
            for requirement in blueprint.model_requirements:
                if not isinstance(config.models.get(requirement.model), GenerationModelSettings):
                    raise ConfigError(f"plugins.{instance_id}: 后台模型必须引用已声明生成模型。")
        for name in self.generation_backends:
            if not isinstance(config.models.get(name), GenerationModelSettings):
                raise ConfigError("生成后端必须绑定已声明的生成配置名。")
        for name in self.decision_backends:
            settings = config.models.get(name)
            if settings is None or isinstance(settings, GenerationModelSettings):
                raise ConfigError("判断后端必须绑定已声明的判断配置名。")
        self.on_data_dir_acquired = on_data_dir_acquired
        self.startup_stage: str | None = None
        self.startup_failed_stage: str | None = None
        self.startup_timings: dict[str, float] = {}
        self.startup_health = ComponentHealth("startup")
        self.input_health = ComponentHealth("input_handoff")
        self.maintenance_health = ComponentHealth("maintenance")
        self.instance_id = str(uuid4())
        self.phase: HostPhase = "new"
        self.version = 0
        self.lock = InstanceLock(config.host.data_dir)
        self.store: Store | None = None
        self.models: dict[str, GenerationResource | DecisionResource] = {}
        self.plugins: dict[str, PluginRuntime] = {}
        self.audio_output: AudioOutputPort | None = None
        self.input_tasks: set[asyncio.Task[Admission]] = set()
        self.vad_tasks: set[asyncio.Task[CallOutcome]] = set()
        self.input_failure: BaseException | None = None
        self.maintenance_stop = asyncio.Event()
        self.maintenance_task: asyncio.Task[None] | None = None
        self.maintenance_failure: BaseException | None = None
        self.storage_maintenance: JsonObject | None = None
        self.execution: ActionExecutor | None = None
        self.activities: ActivityService | None = None
        self.subject: SubjectAssembly | None = None
        self.notebook_resources: dict[str, NotebookAccess] = {}
        self.panel: PanelController | None = None
        self.panel_close_task: asyncio.Task[None] | None = None
        self.subject_close_task: asyncio.Task[None] | None = None
        self.subject_released = False
        self.work_changed = asyncio.Event()
        self.activity_close_task: asyncio.Task[None] | None = None
        self.execution_close_task: asyncio.Task[None] | None = None
        self.plugin_stop_tasks: dict[str, asyncio.Task[None]] = {}
        self.plugin_close_tasks: dict[str, asyncio.Task[None]] = {}
        self.model_close_tasks: dict[str, asyncio.Task[None]] = {}
        self.start_task: asyncio.Task[None] | None = None
        self.close_task: asyncio.Task[None] | None = None
        self.close_deadline: float | None = None
        self.owns_lock = False


class HostLifecycle:
    """管理宿主启动、在线存储维护循环、运行资格检查与按依赖有序关闭。"""

    def __init__(self, state: EngineState) -> None:
        self.state = state
        self.start_operation: Callable[[], Awaitable[None]] | None = None

    def bind_start(self, operation: Callable[[], Awaitable[None]]) -> None:
        """由 EngineHost 在构造时绑定唯一启动装配操作。"""
        if self.start_operation is not None:
            raise HostStateError("启动操作已经装配。")
        self.start_operation = operation

    async def start(self) -> HostSnapshot:
        """启动宿主并合并并发 start 调用，返回当前生命周期快照。"""
        if self.state.phase in ("closing", "closed", "failed"):
            raise HostStateError("该宿主不能启动。")
        if self.start_operation is None:
            raise HostStateError("宿主启动操作尚未装配。")
        if self.state.start_task is None:
            self.transition("starting")
            self.state.start_task = asyncio.create_task(
                self.call_lifecycle(self.start_operation), name="engine-start"
            )
        # Note: 取消等待者不能中止已开始的资源装配，由宿主继续持有清理责任。
        await asyncio.shield(self.state.start_task)
        return self.query()

    async def run_storage_maintenance(self, *, optimize: bool = False) -> JsonObject:
        """立即执行一次 SQLite 在线清理并更新最新维护报告与存储统计。"""
        store = self.running_store()
        policy = storage_retention_policy(self.state.config.storage)
        report = await store.run_maintenance(policy, optimize=optimize)
        report_dict = report.to_dict()
        self.state.storage_maintenance = report_dict
        stats = await store.storage_stats()
        return {"report": report_dict, "stats": stats}

    async def maintain_storage(self) -> None:
        """启动后立即执行一次在线维护，之后按配置的间隔周期性运行清理与增量回收。"""
        store = self.state.store
        assert store is not None
        policy = storage_retention_policy(self.state.config.storage)
        interval = max(1, policy.maintenance_interval_minutes) * 60.0
        while not self.state.maintenance_stop.is_set():
            try:
                report = await store.run_maintenance(policy)
                self.state.storage_maintenance = report.to_dict()
                delay = interval
            except StorageError as error:
                if error.code != "store_busy":
                    raise
                self.state.storage_maintenance = {
                    "state": "deferred",
                    "error_type": type(error).__name__,
                }
                delay = 60.0
            try:
                async with asyncio.timeout(delay):
                    await self.state.maintenance_stop.wait()
            except TimeoutError:
                continue

    def maintenance_done(self, task: asyncio.Task[None]) -> None:
        """回收在线维护任务，锁存真实异常。"""
        if not task.cancelled() and (error := task.exception()) is not None:
            self.state.maintenance_failure = error
            self.state.maintenance_health.fail(error)

    def query(self) -> HostSnapshot:
        """同步返回当前生命周期快照（不触达存储、插件或模型）。"""
        resources: list[str] = []
        if self.state.phase in ("closing", "failed"):
            if self.state.start_task is not None and not self.state.start_task.done():
                resources.append("startup")
            if self.state.store is not None:
                resources.append("storage")
            if self.state.input_tasks:
                resources.append(f"input_handoffs:{len(self.state.input_tasks)}")
            if self.state.vad_tasks:
                resources.append(f"vad_controls:{len(self.state.vad_tasks)}")
            if self.state.maintenance_task is not None and not self.state.maintenance_task.done():
                resources.append("storage_maintenance")
            if self.state.execution is not None:
                resources.append(f"execution:{self.state.execution.pending_resources}")
            resources.extend(f"plugin:{name}" for name in self.state.plugins)
            if self.state.activities is not None:
                resources.append(f"activities:{self.state.activities.active_steps}")
            if self.state.subject is not None:
                resources.append(f"subject:{self.state.subject.service.pending_resources}")
            resources.extend(f"notebook:{name}" for name in self.state.notebook_resources)
            resources.extend(f"model:{name}" for name in self.state.models)
            if self.state.owns_lock:
                resources.append("data_directory_lock")
        return HostSnapshot(
            self.state.instance_id, self.state.version, self.state.phase, tuple(resources)
        )

    async def close(self) -> HostSnapshot:
        """停止接收新工作并在关闭期限内等待所有资源归还。"""
        if self.state.close_task is None:
            loop = asyncio.get_running_loop()
            self.state.close_deadline = loop.time() + self.state.config.host.close_seconds
            self.transition("closing")
            if self.state.execution is not None:
                self.state.execution.stop_dispatch()
            self.state.close_task = asyncio.create_task(self.finish_close(), name="engine-close")

        close_task = self.state.close_task
        deadline = self.state.close_deadline
        assert deadline is not None
        remaining = max(0.0, deadline - asyncio.get_running_loop().time())
        if close_task.done():
            await asyncio.shield(close_task)
        elif remaining > 0:
            try:
                async with asyncio.timeout(remaining):
                    await asyncio.shield(close_task)
            except TimeoutError:
                if close_task.done():
                    await close_task
        return self.query()

    async def wait_closed(self, *, wait_seconds: float | None = None) -> HostSnapshot:
        """继续等待已经发起的宿主关闭任务完成。"""
        if self.state.close_task is None:
            raise HostStateError("尚未发起关闭。")
        async with asyncio.timeout(wait_seconds):
            await asyncio.shield(self.state.close_task)
        return self.query()

    async def finish_close(self) -> None:
        try:
            if self.state.start_task is not None:
                try:
                    await self.state.start_task
                except BaseException:
                    if self.state.store is not None or self.state.owns_lock:
                        raise

            await self.release_resources()
        except BaseException:
            self.transition("failed")
            raise
        self.transition("closed")

    async def release_resources(self) -> None:
        """按依赖顺序回收所有后台任务、主体、执行器、插件、模型、存储与目录锁。"""
        errors: list[BaseException] = []
        self.state.maintenance_stop.set()
        if self.state.maintenance_task is not None:
            results = await asyncio.gather(self.state.maintenance_task, return_exceptions=True)
            errors.extend(result for result in results if isinstance(result, BaseException))
            self.state.maintenance_task = None
        for name in reversed(tuple(self.state.plugins)):
            runtime = self.state.plugins[name]
            if runtime.stop_inputs is not None:
                task = self.state.plugin_stop_tasks.get(name)
                if task is None:
                    task = asyncio.create_task(self.call_lifecycle(runtime.stop_inputs))
                    self.state.plugin_stop_tasks[name] = task
                try:
                    await asyncio.shield(task)
                except BaseException as error:
                    errors.append(error)
        if self.state.input_tasks:
            results = await asyncio.gather(*tuple(self.state.input_tasks), return_exceptions=True)
            errors.extend(result for result in results if isinstance(result, BaseException))
        for failure in (self.state.input_failure, self.state.maintenance_failure):
            if failure is not None and all(error is not failure for error in errors):
                errors.append(failure)

        # Note: 先同时建立主体、面板、活动与执行器的停止任务，防止收尾期互相等待死锁。
        if self.state.subject is not None and self.state.subject_close_task is None:
            self.state.subject_close_task = asyncio.create_task(self.close_subject())
        if self.state.panel is not None and self.state.panel_close_task is None:
            self.state.panel_close_task = asyncio.create_task(self.state.panel.close())
        if self.state.activities is not None and self.state.activity_close_task is None:
            self.state.activity_close_task = asyncio.create_task(self.state.activities.close())
        if self.state.execution is not None:
            if self.state.execution_close_task is None:
                self.state.execution_close_task = asyncio.create_task(self.state.execution.close())
            try:
                await asyncio.shield(self.state.execution_close_task)
            except BaseException as error:
                errors.append(error)
                if self.state.execution.pending_resources == 0:
                    self.state.execution = None
            else:
                self.state.execution = None
        if self.state.vad_tasks:
            results = await asyncio.gather(*tuple(self.state.vad_tasks), return_exceptions=True)
            errors.extend(result for result in results if isinstance(result, BaseException))
        if self.state.activity_close_task is not None:
            try:
                await asyncio.shield(self.state.activity_close_task)
            except BaseException as error:
                errors.append(error)
                if self.state.activities is not None and self.state.activities.active_steps == 0:
                    self.state.activities = None
            else:
                self.state.activities = None
        if self.state.subject_close_task is not None:
            try:
                await asyncio.shield(self.state.subject_close_task)
            except BaseException as error:
                errors.append(error)
                if self.state.subject_released:
                    self.state.subject = None
            else:
                self.state.subject = None
        if self.state.panel_close_task is not None:
            try:
                await asyncio.shield(self.state.panel_close_task)
            except BaseException as error:
                errors.append(error)
            self.state.panel = None

        if (
            self.state.execution is None
            and self.state.activities is None
            and self.state.subject is None
            and self.state.panel is None
        ):
            for name in reversed(tuple(self.state.plugins)):
                runtime = self.state.plugins[name]
                if runtime.close is not None:
                    task = self.state.plugin_close_tasks.get(name)
                    if task is None:
                        task = asyncio.create_task(self.call_lifecycle(runtime.close))
                        self.state.plugin_close_tasks[name] = task
                    try:
                        await asyncio.shield(task)
                    except BaseException as error:
                        errors.append(error)
                        if runtime.resources_released is None:
                            continue
                        try:
                            released = runtime.resources_released()
                        except BaseException as release_error:
                            errors.append(release_error)
                            continue
                        if released is not True:
                            continue
                del self.state.plugins[name]
        if not self.state.plugins and self.state.notebook_resources:
            for instance_id, resource in tuple(self.state.notebook_resources.items()):
                try:
                    await resource.close()
                except BaseException as error:
                    errors.append(error)
                else:
                    del self.state.notebook_resources[instance_id]

        if not self.state.plugins:
            self.state.audio_output = None
        model_borrowers = {
            name
            for name, blueprint in self.state.prepared.blueprints
            if blueprint.model_requirements
        }
        if self.state.subject is None and not model_borrowers.intersection(self.state.plugins):
            for name in reversed(tuple(self.state.models)):
                task = self.state.model_close_tasks.get(name)
                if task is None:
                    task = asyncio.create_task(self.state.models[name].close())
                    self.state.model_close_tasks[name] = task
                try:
                    await asyncio.shield(task)
                except BaseException as error:
                    errors.append(error)
                else:
                    del self.state.models[name]

        borrowers_remain = (
            bool(self.state.input_tasks or self.state.vad_tasks or self.state.plugins)
            or self.state.execution is not None
            or self.state.activities is not None
            or self.state.subject is not None
            or self.state.panel is not None
            or bool(self.state.notebook_resources)
        )
        if not borrowers_remain and self.state.store is not None:
            if self.state.store.authority_available and self.state.phase == "closing":
                try:
                    policy = storage_retention_policy(self.state.config.storage)
                    report = await self.state.store.run_maintenance(
                        policy, vacuum_pages=64, optimize=True
                    )
                    self.state.storage_maintenance = report.to_dict()
                except StorageError as error:
                    if error.code != "store_busy":
                        _logger.warning("关闭前在线存储维护跳过：%s", error)
                except Exception as error:
                    _logger.warning("关闭前在线存储维护失败：%s", error)
            try:
                await self.state.store.close()
            except BaseException as error:
                errors.append(error)
            else:
                self.state.store = None
        if not borrowers_remain and self.state.store is None and not self.state.models:
            try:
                self.state.lock.release()
            except BaseException as error:
                errors.append(error)
            else:
                self.state.owns_lock = False

        if len(errors) == 1:
            raise errors[0]
        if errors:
            raise BaseExceptionGroup("宿主资源收尾失败。", errors)
        if borrowers_remain or self.state.store is not None or self.state.models:
            raise HostStateError("资源关闭已结束，但尚未确认全部借用归还。")

    async def call_lifecycle(self, operation: Callable[[], Awaitable[None]]) -> None:
        await operation()

    async def close_subject(self) -> None:
        """关闭主体服务及前台/睡眠历史维护所有者。"""
        subject = self.state.subject
        assert subject is not None
        worker_result = (await asyncio.gather(subject.service.close(), return_exceptions=True))[0]
        borrowers = tuple(
            await asyncio.gather(
                subject.service.session.close(),
                subject.foreground_history.close(),
                subject.sleep_history.close(),
                return_exceptions=True,
            )
        )
        self.state.subject_released = (
            all(not isinstance(result, BaseException) for result in borrowers)
            and subject.service.pending_resources == 0
            and (
                not isinstance(worker_result, BaseException)
                or worker_result is subject.service.failure
            )
        )
        errors = [
            result for result in (worker_result, *borrowers) if isinstance(result, BaseException)
        ]
        if errors:
            raise BaseExceptionGroup("主体与摘要收尾失败。", errors)

    def projection(self) -> JsonObject:
        snapshot = self.query()
        return {
            "instance_id": snapshot.instance_id,
            "version": snapshot.version,
            "phase": snapshot.phase,
            "pending_resources": list(snapshot.pending_resources),
        }

    def check_dispatch(self) -> None:
        """检查宿主运行状态与权威存储是否允许派发新工作。"""
        store = self.running_store()
        if self.state.input_failure is not None:
            raise self.state.input_failure
        if self.state.maintenance_failure is not None:
            raise self.state.maintenance_failure
        subject = self.state.subject
        if subject is not None and subject.service.failure is not None:
            raise subject.service.failure
        if not store.authority_available:
            raise StorageError("权威存储当前不能接管新派发。") from store.authority_failure

    def check_ready_dispatch(self) -> None:
        if self.state.startup_stage is not None:
            raise HostStateError("宿主仍在启动，请等待全部资源就绪。")
        self.check_dispatch()

    def check_owned_dispatch(self) -> None:
        if self.state.phase in ("closing", "closed"):
            raise asyncio.CancelledError
        self.check_dispatch()

    def running_store(self) -> Store:
        if self.state.phase != "running" or self.state.store is None:
            raise HostStateError("宿主当前不接管新输入。")
        return self.state.store

    def transition(self, phase: HostPhase) -> None:
        self.state.phase = phase
        self.state.version += 1
