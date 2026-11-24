"""在真实请求前或明确睡眠机会协调历史容量、保护范围与一次摘要维护。

借用同一会话的已提交版本及保护身份，生成布局与正式派发共用编译端口。
这里只协调领域步骤，不取得 SQLite 连接、模型凭据或客户端；容量不足明确
失败，内部故障不能伪装为一个空历史。
"""

import logging

from purrcept_core.models import (
    ConversationCheckpoint,
    Message,
    Model,
    ModelBackend,
    ModelError,
    ModelRequest,
    ModelSettings,
    SystemInstruction,
    ToolSet,
)
from purrcept_core.models.effects import Generate

from purrcept_engine.domain.context.capacity import CapacityAssessment, CapacityError
from purrcept_engine.domain.context.checkpoints import decode_checkpoint
from purrcept_engine.domain.context.delivery import ToolDeliveryGate
from purrcept_engine.domain.context.history import HistoryMaintenance
from purrcept_engine.domain.context.history_ports import HistoryContext, HistoryStore
from purrcept_engine.domain.context.maintenance import SummaryError, freeze_summary_source
from purrcept_engine.domain.context.media_history import HistoryMedia
from purrcept_engine.domain.context.usage import UsageMeter
from purrcept_engine.domain.model_requests.ports import MaterialCompiler
from purrcept_engine.domain.model_requests.service import RequestBudget, prepare_off_loop
from purrcept_engine.domain.subject.models import SessionRecord
from purrcept_engine.domain.subject.session import CapacityCheck, DynamicReminder, DynamicState
from purrcept_engine.values import decode_object

_logger = logging.getLogger(__name__)


def preview_request(
    backend: ModelBackend,
    model: str,
    checkpoint: ConversationCheckpoint | None,
    message: Message,
    *,
    instructions: tuple[SystemInstruction, ...],
    tools: ToolSet,
    settings: ModelSettings,
    dynamic: DynamicState,
    max_requests: int,
) -> ModelRequest:
    """取得 Core 真正首个请求，关闭未执行流程，不复制编译器或工具循环。

    Args:
        backend: 显式注入的模型后端，资源取得和关闭归装配层。
        model: 本次调用使用的显式模型名，不在领域层推断替代模型。
        checkpoint: 完整 Core 检查点；None 表示尚无已提交历史。
        message: 当前请求中实际存在的完整 Core 消息。
        instructions: 稳定 system 指令序列，实时状态不得混入缓存前缀。
        tools: 本会话允许使用的固定 Core 工具集合。
        settings: 当前组件已校验的配置或纯声明。
        dynamic: 当前逻辑请求实际采用的动态状态材料。
        max_requests: 本轮逻辑模型请求总上限，传输重试不重复占名额。

    Returns:
        按实际消息顺序构造的完整 Core 请求。

    Raises:
        TypeError: Core 首个公开请求预览没有返回 Generate。
    """
    reminder = DynamicReminder(dynamic)
    conversation = Model(backend, model).conversation(
        instructions=instructions,
        tools=tools,
        settings=settings,
        reminder_sources=(reminder,),
        max_model_rounds=max_requests,
        continuation_policy="client_managed",
        request_budget=None,
    )
    if checkpoint is not None:
        # 这里只恢复 Core 的完整前缀；调用方在真实 SDK 布局形成后判断媒体大小。
        conversation.restore(checkpoint)
    flow = conversation.ask(message)
    try:
        effect = next(flow)
        if not isinstance(effect, Generate):
            raise TypeError("Core 首个公开请求预览没有返回 Generate。")
        return effect.request
    finally:
        flow.close()


class HistoryPreparation:
    """app 为每份连续历史创建的维护所有者，不共享在途摘要状态。

    assess 允许返回超额比例，真正请求使用独立 check 门槛。已分类模型或
    候选失败保留旧历史及实际请求证据并归还占位；后续维护可恢复同覆盖，旧布局仍超额时由
    正常请求门槛明确拒绝。内部和权威故障不降级成正常摘要失败。
    """

    def __init__(
        self,
        store: HistoryStore,
        maintenance: HistoryMaintenance,
        *,
        compiler: MaterialCompiler,
        backend: ModelBackend,
        model: str,
        assess: CapacityCheck,
        context: HistoryContext,
        usage: UsageMeter | None = None,
    ) -> None:
        """借用有限模型与同库账本，构造不读库或启动摘要。

        Args:
            store: 应用借出的领域存储端口，实际连接和关闭归资源所有者。
            maintenance: 当前会话唯一的历史摘要计算所有者。
            compiler: 按实际 SDK 布局冻结完整请求材料的纯编译器。
            backend: 显式注入的模型后端，资源取得和关闭归装配层。
            model: 本次调用使用的显式模型名，不在领域层推断替代模型。
            assess: 只生成完整请求容量评估的函数。
            context: 宿主或 Core 注入的可信调用上下文，不由模型自行填写。
            usage: 同用途实际用量所有者；观察只触发维护，不改变当前计量。
        """
        self.compiler = compiler
        self.store, self.maintenance = store, maintenance
        self.backend, self.model, self.assess, self.context = backend, model, assess, context
        self.last_failure: str | None = None
        self.usage = usage

    async def __call__(
        self,
        session: SessionRecord,
        message: Message,
        *,
        instructions: tuple[SystemInstruction, ...],
        tools: ToolSet,
        settings: ModelSettings,
        dynamic: DynamicState,
        budget: RequestBudget,
        force: bool = False,
    ) -> SessionRecord:
        """按容量阈值或明确睡眠机会摘要旧区间，返回实际权威版本。

        Args:
            session: 当前已提交会话版本及完整检查点。
            message: 当前请求或明确维护容量预览的 Core 消息；预览不提交新输入。
            instructions: 稳定 system 指令序列，实时状态不得混入缓存前缀。
            tools: 本会话允许使用的固定 Core 工具集合。
            settings: 当前组件已校验的配置或纯声明。
            dynamic: 当前逻辑请求实际采用的动态状态材料。
            budget: 当前连续批次共享的请求数量与单调截止预算。
            force: 明确睡眠维护跳过占用阈值，仍保护近期轮次、未决事实和同覆盖资格。

        Returns:
            会话已提交版本与完整检查点，不包含尚未提交的临时历史。

        Raises:
            TypeError: Engine 历史来源元数据格式无效。
        """
        budget.check()
        checkpoint = None
        checkpoint_json = session.checkpoint_json
        if checkpoint_json is not None:
            # 原声连续历史包含完整媒体；恢复同样属于纯材料准备，不能阻塞收音。
            checkpoint = await prepare_off_loop(lambda: decode_checkpoint(checkpoint_json))

        def layout(candidate: ConversationCheckpoint | None) -> ModelRequest:
            """用当前完整请求布局核验候选历史的真实交付容量。"""
            preview = preview_request(
                self.backend,
                self.model,
                candidate,
                message,
                instructions=instructions,
                tools=tools,
                settings=settings,
                dynamic=dynamic,
                max_requests=budget.max_requests,
            )
            # 首发预览与真实请求使用同一回执引用投影，不能因尚未按需读取的
            # 动态正文副本提前触发摘要；没有待工具结果，因此这里只复用纯投影。
            return ToolDeliveryGate(compiler=self.compiler).prepare(
                preview,
                model=self.model,
                capacity=self.assess,
                host_state=dynamic.host_payload,
                reminder_key=DynamicReminder.source_id,
                history_media=HistoryMedia(
                    candidate.history.turn_boundaries[-1]
                    if candidate is not None and candidate.history.turn_boundaries
                    else 0,
                    compiler=self.compiler,
                    threshold_bytes=self.context.media_cleanup_threshold_bytes,
                ),
            )

        def measure() -> tuple[CapacityAssessment, int | None]:
            """完整媒体布局和 JSON 编码可能较大，准备工作不能阻塞麦克风采集。"""
            request = layout(checkpoint)
            materials, _ = self.compiler(request, model=self.model)
            payload = decode_object(materials.encode("utf-8")).get("payload")
            if not isinstance(payload, dict):
                raise TypeError("Core 实际布局缺少 SDK payload。")
            # 批量清理已改变旧媒体输入，旧实际用量不能再要求这份新布局做摘要。
            history_unchanged = (
                checkpoint is None
                or request.messages[: len(checkpoint.history.messages)]
                == checkpoint.history.messages
            )
            observed = (
                self.usage.history_input_tokens(payload, checkpoint_json)
                if self.usage and history_unchanged
                else None
            )
            return self.assess(payload), observed

        before, observed = await prepare_off_loop(measure)
        budget.check()
        observed_due = (
            observed is not None and observed / before.input_budget >= self.context.summary_trigger
        )
        if (not force and not before.maintenance_due and not observed_due) or checkpoint is None:
            return session

        # 未决保护来自数据库中的因果关系；外界正文或工具 JSON 同名字段不能
        # 授予保护或完成资格。保护所在的完整轮次原样保留，其后的独立旧区间仍可压缩。
        identities: list[str] = []
        sources: list[tuple[str, ...]] = []
        for item in checkpoint.history.messages:
            evidence = item.metadata.get("evidence", ())
            if not isinstance(evidence, (tuple, list)):
                raise TypeError("Engine 历史来源元数据格式无效。")
            selected: list[str] = []
            for value in evidence:
                if not isinstance(value, str):
                    raise TypeError("Engine 历史来源元数据格式无效。")
                selected.append(value)
            sources.append(tuple(selected))
            identities.extend(selected)
        protected = await self.store.protected_input_ids(tuple(identities))
        positions = tuple(
            index
            for index, source_ids in enumerate(sources)
            if any(identity in protected for identity in source_ids)
        )
        source = freeze_summary_source(
            checkpoint,
            owner_id=session.scope,
            source_version=session.version,
            protected_turns=self.context.protected_turns,
            protected_message_indices=positions,
        )
        if source is None and (observed_due or not before.within_budget):
            # 实际用量已达预警线或估算已超额，最近两轮保护不能形成死锁。仅在没有
            # 更旧区间时允许压缩已完成近期轮次；当前输入和真实未决保护仍不可覆盖。
            source = freeze_summary_source(
                checkpoint,
                owner_id=session.scope,
                source_version=session.version,
                protected_turns=0,
                protected_message_indices=positions,
            )
        if source is None:
            return session
        budget.check()
        try:
            await self.maintenance.run(
                source,
                source_layout=layout,
                source_model=self.model,
                source_capacity=self.assess,
                deadline=budget.deadline,
            )
        except (SummaryError, CapacityError, ModelError, TimeoutError) as error:
            # 摘要请求有自己的期限，调用方预算仍有效时才降级保留原版本。
            budget.check()
            self.last_failure = type(error).__name__
            _logger.warning("历史维护保留原版本。", extra={"error_type": type(error).__name__})
        else:
            self.last_failure = None
        budget.check()
        return await self.store.get_session(session.scope)

    async def close(self) -> None:
        """在会话撤销后收回真实摘要借用，不关闭 app 拥有的客户端。"""
        await self.maintenance.close()
