"""将已初始化的模型客户端、存储与插件装配为前台主体服务与历史摘要维护器。"""

from __future__ import annotations

import asyncio
import hashlib
import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime
from functools import partial

from purrcept_core.models import (
    ContentBlock,
    ConversationCheckpoint,
    DecisionBackend,
    MessageRole,
    ModelBackend,
    ModelError,
    ModelSettings,
    SystemReminder,
)

from purrcept_engine.app.config import (
    BUILTIN_PLUGIN_ENTRIES,
    DecisionModelSettings,
    EngineConfig,
    GenerationModelSettings,
    StorageSettings,
)
from purrcept_engine.domain.context.bookmarks import PinnedQuote, SessionBookmarks
from purrcept_engine.domain.context.capacity import (
    CapacityAssessment,
    CapacityError,
    DecisionCapacity,
    GenerationCapacity,
    UsageMeter,
    assess_capacity,
    check_capacity,
)
from purrcept_engine.domain.context.delivery import ToolDeliveryGate
from purrcept_engine.domain.context.history import HistoryMaintenance, HistoryPreparation
from purrcept_engine.domain.context.maintenance import SummaryError
from purrcept_engine.domain.context.materials import media_blocks
from purrcept_engine.domain.context.recovery import TurnMemory, materialize_compaction_recovery
from purrcept_engine.domain.execution.catalog import Catalog
from purrcept_engine.domain.execution.models import ActionRecord
from purrcept_engine.domain.inputs.models import InputRecord, InputSource, MediaReference
from purrcept_engine.domain.model_requests.service import RequestBudget, prepare_off_loop
from purrcept_engine.domain.subject.attention import AttentionModel
from purrcept_engine.domain.subject.foreground_tools import (
    ForegroundTools,
    foreground_instructions,
    format_character_card,
)
from purrcept_engine.domain.subject.ports import ActionCallback
from purrcept_engine.domain.subject.prompts import SLEEP_HISTORY_PREVIEW_PROMPT
from purrcept_engine.domain.subject.recall import build_recall_reminder
from purrcept_engine.domain.subject.service import SubjectService
from purrcept_engine.domain.subject.session import DynamicState
from purrcept_engine.domain.subject.settings import CoordinatorSettings, SubjectModel
from purrcept_engine.infrastructure.models.compiler import compile_materials, compiler_identity
from purrcept_engine.infrastructure.sqlite.store import Store
from purrcept_engine.plugin_system.contracts import PluginRuntime
from purrcept_engine.serialization import encode
from purrcept_engine.values import JsonObject

_logger = logging.getLogger(__name__)


def diagnostic_trace_bytes(storage: StorageSettings) -> int:
    """按存储调试策略换算单次模型请求的流式诊断缓冲字节上限。"""
    if storage.debug_trace_max_count == 0 or storage.debug_trace_max_mb == 0:
        return 0
    return min(262_144, storage.debug_trace_max_mb * 1024 * 1024)


@dataclass(frozen=True, slots=True)
class SubjectAssembly:
    """宿主持有的主体服务与前台/睡眠历史维护所有者。"""

    service: SubjectService
    foreground_history: HistoryPreparation
    sleep_history: HistoryPreparation


async def build_subject(
    config: EngineConfig,
    store: Store,
    catalog: Catalog,
    generation: Mapping[str, ModelBackend],
    decisions: Mapping[str, DecisionBackend],
    *,
    execute: ActionCallback,
    plugins: Mapping[str, PluginRuntime],
    can_start: Callable[[], None],
    wakeup_committed: Callable[[], None],
) -> SubjectAssembly:
    """装配前台主脑、可选专用注意判断模型、历史摘要压缩与直达前台的可靠反馈桥接。"""
    foreground_name = config.subject.foreground
    foreground_settings = config.models[foreground_name]
    if not isinstance(foreground_settings, GenerationModelSettings):
        raise TypeError("subject.foreground 必须绑定生成模型声明。")

    foreground_compiler = partial(
        compile_materials, reasoning_effort=foreground_settings.reasoning_effort
    )

    async def usage_for(name: str, owner: str) -> UsageMeter:
        settings = config.models[name]
        binding = hashlib.sha256(
            encode(
                {
                    "owner": owner,
                    "name": name,
                    "endpoint": settings.api_base,
                    "model": settings.model,
                    "kind": settings.kind,
                    "usage_policy": "exact-prefix-v1",
                }
            ).encode("utf-8")
        ).hexdigest()
        identity = await prepare_off_loop(lambda: compiler_identity(settings.kind))
        return UsageMeter(store, binding, identity, await store.get_usage_anchor(binding))

    foreground_usage = await usage_for(foreground_name, "foreground")

    def capacity_for(
        settings: GenerationModelSettings | DecisionModelSettings,
        *,
        enforce: bool,
        usage: UsageMeter,
    ) -> Callable[[JsonObject], CapacityAssessment]:
        declaration = (
            GenerationCapacity(
                settings.context_window,
                settings.max_output_tokens,
                settings.input_limit,
            )
            if isinstance(settings, GenerationModelSettings)
            else DecisionCapacity(settings.input_limit)
        )

        def measure(payload: JsonObject) -> CapacityAssessment:
            operation = check_capacity if enforce else assess_capacity
            return operation(
                payload,
                declaration,
                reserve_fraction=config.context.input_reserve_fraction,
                trigger=config.context.summary_trigger,
                target=config.context.summary_target,
                usage=usage,
            )

        return measure

    ledger = store.evidence
    diagnostic_bytes = diagnostic_trace_bytes(config.storage)

    notebooks = [
        item.instance_id
        for item in config.plugins
        if item.enabled and item.factory_entry == BUILTIN_PLUGIN_ENTRIES["notebook"]
    ]
    primary_notebook = plugins.get(notebooks[0]) if len(notebooks) == 1 else None
    load_home_fn = primary_notebook.load_home if primary_notebook is not None else None
    read_segment_fn = primary_notebook.read_segment if primary_notebook is not None else None
    read_document_fn = primary_notebook.read_document if primary_notebook is not None else None
    search_segments_fn = primary_notebook.search_segments if primary_notebook is not None else None

    async def history_for(owner: str) -> HistoryPreparation:
        summary_usage = await usage_for(foreground_name, "summary:" + owner)
        return HistoryPreparation(
            store,
            HistoryMaintenance(
                store,
                store,
                generation[foreground_name],
                model=foreground_settings.model,
                summary_capacity=capacity_for(
                    foreground_settings, enforce=True, usage=summary_usage
                ),
                retry=config.subject.summary_retry,
                output_tokens=foreground_settings.max_output_tokens,
                observe_usage=summary_usage.observe,
                media_cleanup_threshold_bytes=config.context.media_cleanup_threshold_bytes,
                diagnostic_bytes=diagnostic_bytes,
                can_start=can_start,
                compiler=foreground_compiler,
            ),
            backend=generation[foreground_name],
            model=foreground_settings.model,
            assess=capacity_for(foreground_settings, enforce=False, usage=foreground_usage),
            context=config.context,
            usage=foreground_usage,
            compiler=foreground_compiler,
            load_home=load_home_fn,
        )

    history = await history_for("foreground")
    sleep_history = await history_for("sleep")

    async def native(media: tuple[MediaReference, ...]) -> tuple[ContentBlock, ...]:
        return await media_blocks(store, media)

    async def attention_work() -> JsonObject:
        session = await store.get_session_state("foreground")
        turn = None if session.active_turn is None else await store.get_turn(session.active_turn)
        plans = await ledger.pending_plans(limit=32)
        activities = await store.activity_records()
        return {
            "coverage": "当前前台输入、至多32项待办计划与活动；不含完整前台历史。",
            "current_turn": None
            if turn is None
            else {
                "input_ids": list(turn.input_ids),
                "started_at": turn.started_at,
            },
            "plans": [item.model_dump(mode="json") for item in plans],
            "activities": [
                {
                    "activity_id": item.activity_id,
                    "version": item.version,
                    "goal": item.goal,
                    "state": item.state,
                    "remaining_seconds": item.remaining_seconds,
                    "reconciliation_required": item.needs_reconciliation,
                }
                for item in activities
            ],
        }

    index_instance = (
        notebooks[0]
        if config.context.foreground_notes_index_history and len(notebooks) == 1
        else None
    )

    async def refresh(budget: RequestBudget) -> DynamicState:
        budget.check()
        work = await store.subject_work()
        materials: JsonObject = {}
        for name, runtime in plugins.items():
            if runtime.prepare_request is not None:
                materials[name] = await runtime.prepare_request()
        budget.check()
        now = datetime.now().astimezone()
        return DynamicState.from_payload(
            {
                "material_kind": "engine_committed_state",
                "request_time": {
                    "current_time": now.isoformat(),
                },
                "work": work,
                "request_materials": materials,
                "budget": {
                    "used_requests": budget.used,
                    "max_requests": budget.max_requests,
                    "remaining_seconds_at_assembly": max(
                        0, budget.deadline - asyncio.get_running_loop().time()
                    ),
                },
            },
            notes_index_instance=index_instance,
        )

    async def _sleep_action_blocked(source: str) -> ActionRecord:
        del source
        raise RuntimeError("睡眠历史预览仅用于容量计量，不允许执行行动。")

    def _sleep_pin_blocked(quote: PinnedQuote) -> None:
        del quote
        raise RuntimeError("睡眠历史预览仅用于容量计量，不允许修改书签。")

    sleep_tools = ForegroundTools(
        ledger,
        play_action=_sleep_action_blocked,
        media_blocks=native,
        wakeup_committed=wakeup_committed,
        check=can_start,
        delivery=ToolDeliveryGate(compiler=foreground_compiler),
        page_chars=config.context.page_chars,
        on_pin_quote=_sleep_pin_blocked,
    ).tools

    instructions = foreground_instructions(config.subject.character.record(), catalog)

    async def compact_sleep_history() -> None:
        budget = RequestBudget(
            max_requests=1,
            deadline=asyncio.get_running_loop().time() + config.subject.summary_retry.total_seconds,
        )
        try:
            session = await store.get_session("foreground")
            dynamic = await refresh(budget)
            memory = TurnMemory(
                await load_home_fn() if load_home_fn is not None else None,
                recover=_materialize_recovery,
            )
            await sleep_history(
                session,
                SLEEP_HISTORY_PREVIEW_PROMPT.message(MessageRole.USER),
                instructions=instructions,
                tools=sleep_tools,
                settings=ModelSettings(max_output_tokens=foreground_settings.max_output_tokens),
                dynamic=replace(dynamic, memory=memory),
                budget=budget,
                force=True,
            )
        except (CapacityError, ModelError, SummaryError, TimeoutError) as error:
            sleep_history.last_failure = f"{type(error).__name__}: {error}"
            _logger.warning(
                "睡眠历史维护保留原版本：%s",
                sleep_history.last_failure,
                extra={"error_type": type(error).__name__},
                exc_info=True,
            )

    expression_sinks = [
        plugin.expression_sink for plugin in plugins.values() if plugin.expression_sink is not None
    ]
    if len(expression_sinks) > 1:
        raise ValueError("同一主体只能装配一个身体注意判断接收方。")
    expression_sink = expression_sinks[0] if expression_sinks else None

    attention: AttentionModel | None = None
    attention_name = config.subject.attention
    if attention_name is not None:
        att_settings = config.models[attention_name]
        if not isinstance(att_settings, DecisionModelSettings):
            raise TypeError("subject.attention 仅支持专用决策模型（kind = 'decision'）。")
        attention_usage = await usage_for(attention_name, "attention")
        attention = AttentionModel(
            decisions[attention_name],
            att_settings.model,
            capacity_for(att_settings, enforce=True, usage=attention_usage),
            config.subject.attention_retry,
            expression=expression_sink is not None,
            compiler=compile_materials,
            profile=format_character_card(config.subject.character.record()),
            observe_usage=attention_usage.observe,
            supports_contents=att_settings.supports_contents,
        )

    async def _materialize_recovery(
        checkpoint: ConversationCheckpoint,
        bookmarks: SessionBookmarks,
        latest_work: JsonObject | None,
    ) -> SystemReminder | None:
        # 未决调用由 ObservationHistory 对照实际历史补齐，恢复提醒只负责引用。
        return await materialize_compaction_recovery(
            checkpoint=checkpoint,
            bookmarks=bookmarks,
            read_segment=read_segment_fn,
            read_doc=read_document_fn,
        )

    async def _reply_ctx(source: InputSource, exclude: frozenset[str]) -> tuple[InputRecord, ...]:
        return await ledger.reply_context_inputs(source, window=0, exclude_input_ids=exclude)

    async def _recent_ctx(source: InputSource, exclude: frozenset[str]) -> tuple[InputRecord, ...]:
        return await ledger.recent_conversation_inputs(source, limit=3, exclude_input_ids=exclude)

    async def _build_recall(
        records: tuple[InputRecord, ...], wake_ids: frozenset[str], retained_text: str, turn_id: str
    ) -> SystemReminder | None:
        if search_segments_fn is None or primary_notebook is None:
            return None
        recall = partial(
            build_recall_reminder,
            records,
            wake_ids=wake_ids,
            turn_id=turn_id,
            search_segments=search_segments_fn,
            search_batches=primary_notebook.search_segment_batches,
            assess_needs=partial(service.attention_service.recall_needs, turn_id)
            if attention is not None
            else None,
            reply_context=_reply_ctx,
            recent_context=_recent_ctx,
            retained_text=retained_text,
            mode=config.context.recall_mode,
        )
        if config.context.recall_mode != "shadow":
            return await recall()

        async def observe() -> None:
            # 影子请求随主体关闭而取消，独立失败只记录诊断，不打断前台生成。
            try:
                await recall()
            except Exception:
                _logger.exception("[笔记回想] 影子评估失败。", extra={"turn_id": turn_id})

        task = asyncio.create_task(observe(), name="subject-shadow-recall")
        service.tasks.add(task)
        task.add_done_callback(service.worker_done)
        return None

    service = SubjectService(
        store,
        ledger,
        catalog,
        subject=SubjectModel(
            generation[foreground_name],
            foreground_settings.model,
            foreground_settings.max_output_tokens,
            capacity_for(foreground_settings, enforce=True, usage=foreground_usage),
            config.subject.foreground_retry,
            compiler=foreground_compiler,
            supports_contents=foreground_settings.supports_contents,
            observe_usage=foreground_usage.observe,
        ),
        attention=attention,
        expression_sink=expression_sink,
        settings=CoordinatorSettings(
            diagnostic_bytes,
            config.subject.attention_batch_seconds,
            config.subject.attention_batch_size,
            config.subject.foreground_turn.max_requests,
            config.subject.foreground_turn.total_seconds,
            config.subject.proactive_thinking,
            config.subject.proactive_idle_seconds,
            config.subject.observe_inbox_per_source_limit,
        ),
        instructions=instructions,
        execute=execute,
        media=native,
        refresh=refresh,
        attention_context=attention_work,
        feedback=store.feedback,
        wakeup_committed=wakeup_committed,
        can_start=can_start,
        prepare_history=history,
        compact_sleep_history=compact_sleep_history,
        media_cleanup_threshold_bytes=config.context.media_cleanup_threshold_bytes,
        evidence_page_chars=config.context.page_chars,
        load_home=load_home_fn,
        materialize_recovery=_materialize_recovery,
        build_recall=_build_recall
        if search_segments_fn is not None and config.context.recall_mode != "off"
        else None,
        enable_pin_quote=True,
    )
    return SubjectAssembly(service, history, sleep_history)
