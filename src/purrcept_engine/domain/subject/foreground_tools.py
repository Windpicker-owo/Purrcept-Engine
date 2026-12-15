"""主脑前台 Core 工具（play_action/read_evidence/plan_wakeup/resolve_plan/pin_quote）与指令组装。"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from functools import wraps
from uuid import uuid4

from purrcept_core.models import ContentBlock, SystemInstruction, TextBlock
from purrcept_core.models.tools import FunctionTool, ToolContext, ToolResult, ToolSet
from pydantic import ValidationError

from purrcept_engine.domain.context.bookmarks import (
    MAX_PINNED_QUOTE_CHARS,
    PinnedQuote,
    returned_doc_anchors,
)
from purrcept_engine.domain.context.delivery import (
    ToolDelivery,
    ToolDeliveryGate,
    evidence_fallback,
    presented_evidence_calls,
)
from purrcept_engine.domain.context.presentation import (
    action_receipt,
    audio_text_view,
    evidence_text_view,
)
from purrcept_engine.domain.evidence.models import (
    EvidenceInputError,
    EvidenceSnapshot,
    Version,
    WakeupPlan,
)
from purrcept_engine.domain.evidence.ports import EvidenceStore
from purrcept_engine.domain.execution.catalog import Catalog
from purrcept_engine.domain.execution.imports import IMPORT_GUIDE
from purrcept_engine.domain.execution.models import ActionRecord, CallRecord
from purrcept_engine.domain.execution.validation import ActionSourceError
from purrcept_engine.domain.inputs.models import MediaReference
from purrcept_engine.domain.subject.prompts import (
    CATALOG_INSTRUCTION_PROMPT,
    CHARACTER_CARD_PROMPT,
    CHARACTER_DETAIL_PROMPT,
    CHARACTER_NOTES_PROMPT,
    FOREGROUND_PROMPT,
    HUMAN_FEEDBACK_PROMPT,
)
from purrcept_engine.serialization import encode
from purrcept_engine.values import JsonValue, decode_object, encode_json


def model_input_boundary[**P, R](
    function: Callable[P, Awaitable[R]],
) -> Callable[P, Awaitable[R | ToolResult]]:
    """将可纠正的模型工具输入错误转为结构化 ToolResult，保留内部和存储异常原型。"""

    @wraps(function)
    async def invoke(*args: P.args, **kwargs: P.kwargs) -> R | ToolResult:
        try:
            return await function(*args, **kwargs)
        except (EvidenceInputError, ActionSourceError, ValidationError) as error:
            if isinstance(error, ValidationError):
                issues = error.errors(include_input=False, include_context=False, include_url=False)
                description = "; ".join(
                    f"{'.'.join(str(part) for part in issue['loc'])}: {issue['msg']}"
                    for issue in issues
                )
            else:
                description = str(error)
            return ToolResult(
                content=(
                    TextBlock(encode({"error_type": type(error).__name__, "error": description})),
                ),
                is_error=True,
            )

    return invoke


def format_character_card(character: dict[str, str | None]) -> str:
    """将角色身份配置渲染为结构化角色卡文本。"""
    one_line = character.get("one_line")
    notes = character.get("notes")
    values: dict[str, object] = {
        key: value for key in CHARACTER_CARD_PROMPT.fields if (value := character.get(key))
    }
    values["one_line"] = CHARACTER_DETAIL_PROMPT.render({"text": one_line}) if one_line else None
    values["notes"] = CHARACTER_NOTES_PROMPT.render({"text": notes}) if notes else None
    return CHARACTER_CARD_PROMPT.render(values)


def foreground_instructions(
    character: dict[str, str | None], catalog: Catalog
) -> tuple[SystemInstruction, ...]:
    """构造主脑前台的稳定 system 指令前缀（核心人设指令、冻结世界能力目录与人工反馈说明）。"""
    return (
        FOREGROUND_PROMPT.instruction({"profile": format_character_card(character)}),
        CATALOG_INSTRUCTION_PROMPT.instruction({"catalog": catalog.instructions}),
        HUMAN_FEEDBACK_PROMPT.instruction(),
    )


def _returned_calls(action: ActionRecord, result: JsonValue) -> tuple[CallRecord, ...]:
    """在实际交付的 return 中核对完整结果，支持将多份回执组合为对象或数组。"""
    if result is None:
        return ()
    root = encode_json(result).decode()
    candidates = {
        call.result_json
        for call in action.calls
        if call.state == "confirmed"
        and call.result_json is not None
        and call.result_json not in ("null", root)
        and call.result_json.startswith(("{", "["))
        and call.result_json in root
    }
    # 字段切片、字符串中提及的 JSON 和相同的标量字段都不能证明完整阅读。
    # 只对可能匹配的容器做序列化，避免为大型数组中的每一个元素构造副本。
    visible = {root}
    pending = [result]
    while pending and candidates:
        value = pending.pop()
        if isinstance(value, dict):
            children = value.values()
        elif isinstance(value, list):
            children = value
        else:
            continue
        for child in children:
            if isinstance(child, (dict, list)) and child:
                pending.append(child)
                encoded = encode_json(child).decode()
                if encoded in candidates:
                    visible.add(encoded)
                    candidates.remove(encoded)
    return tuple(
        call for call in action.calls if call.state == "confirmed" and call.result_json in visible
    )


class ForegroundTools:
    """绑定单次前台轮次的行动、证据和计划工具，按宿主配置提供原话钉选。"""

    def __init__(
        self,
        store: EvidenceStore,
        *,
        play_action: Callable[[str], Awaitable[ActionRecord]],
        media_blocks: Callable[[tuple[MediaReference, ...]], Awaitable[tuple[ContentBlock, ...]]],
        wakeup_committed: Callable[[], None],
        check: Callable[[], None],
        delivery: ToolDeliveryGate | None = None,
        page_chars: int = 8000,
        on_pin_quote: Callable[[PinnedQuote], None] | None = None,
    ) -> None:
        self.store = store
        self._play_action = play_action
        self._media_blocks = media_blocks
        self._wakeup_committed = wakeup_committed
        self.check = check
        self.delivery = delivery
        self.page_chars = page_chars
        self._on_pin_quote = on_pin_quote
        registered: list[FunctionTool] = [
            FunctionTool(
                self._deliver_action,
                name="play_action",
                description=f"{self.play_action.__doc__}\n{IMPORT_GUIDE}",
            ),
            FunctionTool(
                self._deliver_evidence,
                name="read_evidence",
                description=self.read_evidence.__doc__,
            ),
            FunctionTool(self.plan_wakeup),
            FunctionTool(self.resolve_plan),
        ]
        if on_pin_quote is not None:
            registered.append(FunctionTool(self.pin_quote))
        self.tools = ToolSet(tuple(registered))

    @model_input_boundary
    async def play_action(self, action_code: str) -> ToolResult:
        """执行 Python 行动代码；只调用本轮目录中的世界路径，返回真实回执。
        你对外部世界的全部表达与控制（说话、发QQ、调神态动作、记笔记、定闹铃）必须通过此工具进行。
        每次调用都在全新的隔离环境中运行，不保留上次变量或导入，me 不自动存在。
        使用路径前必须写 from world import me, world；能力必须 await 并传 schema 关键字。
        直接写顶层 await 和 return，可用局部 def 和 lambda 复用逻辑。dotted_path 是调用路径。
        用 from world import RemoteCapabilityError 和 try/except RemoteCapabilityError as error
        处理单个可选能力的失败，可查看 error.error_type 和 str(error)，然后继续独立步骤。
        只有显式 return 的值会作为结果正文返回。中间结果可在脚本内完整使用，请只返回所需字段。
        无返回值时只报告执行状态。print 留在原始证据，原生媒体仍随回执交付。
        需要中间原文时用 read_evidence(id="call:<call_id>:<receipt_revision>")，不要重做行动。
        本机文件优先使用 me.computer 文件能力。禁止反射、直接读写文件、联网和类定义。
        失败后按回执纠正，不猜测已经完成，也不重放 UNKNOWN。
        """
        return (await self._action_result(action_code)).result

    async def _action_result(self, action_code: str) -> ToolDelivery:
        self.check()
        result = await self._play_action(action_code)
        media = tuple(dict.fromkeys(reference for call in result.calls for reference in call.media))
        original = encode(result)
        identity = f"action_result:{result.action_id}"
        if self.delivery is not None:
            if result.finished_at is None:
                raise RuntimeError("行动端口没有返回已保存的结束事实。")
            await self.store.put_evidence(
                EvidenceSnapshot(
                    evidence_id=identity,
                    version=1,
                    kind="action_result",
                    text=original,
                    source_json=encode(
                        {"source": "actual_action_result", "action_id": result.action_id}
                    ),
                    occurred_at=result.finished_at,
                    media=media,
                )
            )
        native = await self._media_blocks(media)
        receipt = action_receipt(result)
        returned = _returned_calls(result, receipt.get("result"))
        return ToolDelivery(
            ToolResult(
                content=(
                    TextBlock(audio_text_view(encode(receipt))),
                    *native,
                )
            ),
            {
                "delivery": "reference_only",
                "original_content": "not_delivered",
                "stored_ref": {"id": identity, "version": 1},
                **{
                    key: value
                    for key, value in receipt.items()
                    if key not in ("result", "evidence_ref")
                },
                "retry": {
                    "tool": "read_evidence",
                    "id": identity,
                    "instruction": "正文和平台详细字段尚未交付；依赖它们时用更小的 max_chars "
                    "先 read_evidence，不要重放原行动。",
                },
            },
            failure_is_error=False,
            presented_calls=frozenset(call.call_id for call in returned),
            doc_anchors=returned_doc_anchors(returned),
            action_statuses=frozenset(
                (call.call_id, call.receipt_revision, call.state) for call in result.calls
            ),
        )

    @model_input_boundary
    async def _deliver_action(self, action_code: str, *, context: ToolContext) -> ToolResult:
        """让注册工具借用 Core 调用身份，容量选择留到完整下一请求门槛。"""
        proposal = await self._action_result(action_code)
        if self.delivery is None:
            return proposal.result
        return self.delivery.stage(context.call, proposal)

    @model_input_boundary
    async def read_evidence(
        self,
        id: str,
        level: str = "evidence",
        cursor: str | None = None,
        max_chars: int | None = None,
        version: Version | None = None,
    ) -> ToolResult:
        """展开已存原文的确切版本，深入查阅未展开细节与原生媒体。
        在需要准确核验用户原始输入、对话细节或笔记引用原文时调用，省略 version 首读当前版本。

        历史引用可指定 version；cursor 绑定同一版本，不能用新的版本
        改写后续页。summary 和 overview 均不授予原文阅读资格。
        """
        return (await self._evidence_result(id, level, cursor, max_chars, version)).result

    async def _evidence_result(
        self,
        id: str,
        level: str,
        cursor: str | None,
        max_chars: int | None,
        version: int | None,
    ) -> ToolDelivery:
        self.check()
        limit = self.page_chars if max_chars is None else max_chars
        page = await self.store.read_evidence(
            id, level=level, cursor=cursor, max_chars=limit, version=version
        )
        snapshot = page.snapshot
        item = {
            "id": snapshot.evidence_id,
            "version": snapshot.version,
            "kind": snapshot.kind,
            "text": evidence_text_view(page),
            "source": decode_object(snapshot.source_json.encode("utf-8")),
            "occurred_at": snapshot.occurred_at,
            "valid": snapshot.valid,
            "media": snapshot.media,
        }
        payload = {
            "item": item,
            "derived": False,
            "evidence_ref": {"id": snapshot.evidence_id, "version": snapshot.version},
            "slice_ref": None if page.slice is None else page.slice.slice_ref,
            "range": None
            if page.slice is None
            else {"unit": page.slice.unit, "start": page.slice.start, "end": page.slice.end},
            "level": page.level,
            "next_cursor": page.next_cursor,
        }
        blocks: list[ContentBlock] = [TextBlock(encode(payload))]
        if page.slice is not None:
            selected = tuple(
                media for media in page.snapshot.media if media.media_id in page.slice.media_ids
            )
            blocks.extend(await self._media_blocks(selected))
        return ToolDelivery(
            ToolResult(content=tuple(blocks)),
            evidence_fallback(page, cursor=cursor),
            presented_calls=presented_evidence_calls(page),
        )

    @model_input_boundary
    async def _deliver_evidence(
        self,
        id: str,
        level: str = "evidence",
        cursor: str | None = None,
        max_chars: int | None = None,
        version: Version | None = None,
        *,
        context: ToolContext,
    ) -> ToolResult:
        """登记当前工具完整结果，直接调用 read_evidence 仍返回取得的原页。"""
        proposal = await self._evidence_result(id, level, cursor, max_chars, version)
        if self.delivery is None:
            return proposal.result
        return self.delivery.stage(context.call, proposal)

    @model_input_boundary
    async def plan_wakeup(self, id: str, due: float, reason: str, evidence: str) -> str:
        """为未来的约定、关怀或承诺保存定时唤醒计划。
        到期后调度器将主动唤起前台，使你能守时履行对用户的承诺与提醒。口头约定在此落入计划。
        """
        self.check()
        result = await self.store.plan_wakeup(
            WakeupPlan(id=id, due=due, reason=reason, evidence=evidence)
        )
        self._wakeup_committed()
        return result.model_dump_json()

    @model_input_boundary
    async def resolve_plan(self, id: str, outcome: str, evidence: str) -> str:
        """以真实行动事实与闭环证据关闭已履行的计划，守护信任，告别口头应付。"""
        self.check()
        result = await self.store.resolve_plan(id, outcome, evidence)
        self._wakeup_committed()
        return result.model_dump_json()

    @model_input_boundary
    async def pin_quote(self, evidence_id: str, quote: str, source_context: str = "") -> str:
        """钉选一句关键原话进压缩恢复书签（最多保留 4 条、单条限 160 字、跨两次压缩自动淘汰）。"""
        self.check()
        clean_id = evidence_id.strip()
        clean_quote = " ".join(quote.split())
        if not clean_id or not clean_quote:
            raise EvidenceInputError("evidence_id 与 quote 必须为非空字符串。")
        snapshot = await self.store.get_evidence(clean_id)
        if snapshot is None or clean_quote not in " ".join(snapshot.text.split()):
            raise EvidenceInputError("请提供有效的证据 ID 和该证据中的连续原话。")
        self.check()
        item = PinnedQuote(
            quote_id=uuid4().hex[:12],
            evidence_id=clean_id,
            text=clean_quote[:MAX_PINNED_QUOTE_CHARS],
            occurred_at=snapshot.occurred_at,
            source_context=source_context.strip()[:64],
        )
        if self._on_pin_quote is not None:
            self._on_pin_quote(item)
        return item.model_dump_json()
