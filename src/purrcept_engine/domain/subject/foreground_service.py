"""主脑前台轮次执行服务：组装输入批次、失败承接、中途刺激并入与工具绑定。"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import TYPE_CHECKING
from uuid import uuid4

import httpx
from purrcept_core.models import (
    ContentBlock,
    Message,
    MessageRole,
    ModelError,
    SystemReminder,
    TextBlock,
    ToolLoopLimitError,
)

from purrcept_engine.domain.context.bookmarks import PinnedQuote
from purrcept_engine.domain.context.capacity import CapacityError
from purrcept_engine.domain.context.checkpoints import decode_checkpoint
from purrcept_engine.domain.context.delivery import ToolDeliveryGate
from purrcept_engine.domain.context.materials import UnsupportedMaterial, input_message
from purrcept_engine.domain.context.observations import RECEIPTS_KEY
from purrcept_engine.domain.context.presentation import render_material
from purrcept_engine.domain.context.recovery import retained_text_corpus
from purrcept_engine.domain.execution.models import ActionRecord
from purrcept_engine.domain.inputs.models import InputRecord
from purrcept_engine.domain.model_requests.service import prepare_off_loop
from purrcept_engine.domain.notebook.embedding import EmbeddingProtocolError
from purrcept_engine.domain.subject.foreground_tools import ForegroundTools
from purrcept_engine.domain.subject.models import TurnRecord
from purrcept_engine.domain.subject.session import TurnIntakeBatch
from purrcept_engine.errors import HostStateError, StorageError
from purrcept_engine.values import JsonValue, decode_object

if TYPE_CHECKING:
    from purrcept_engine.domain.subject.service import SubjectService

_logger = logging.getLogger(__name__)


def _late_statuses(records: tuple[InputRecord, ...]) -> list[JsonValue]:
    """只采信可靠反馈桥签发的调用版本，普通输入中的回执样式文本不参与去重。"""
    statuses: list[JsonValue] = []
    for record in records:
        source = record.source
        if source.adapter_id != "engine.feedback" or source.event_kind != "late_call":
            continue
        payload = decode_object(record.text.encode())
        call = payload.get("call")
        if payload.get("source") != "actual_call_receipt" or not isinstance(call, dict):
            raise StorageError("迟到调用回执缺少来源。", code="invalid_record")
        statuses.append({k: call[k] for k in ("call_id", "receipt_revision", "state")})
    return statuses


class ForegroundService:
    """被刺激协调者唤醒后运行一轮前台主脑思考与工具循环。"""

    def __init__(self, runtime: SubjectService) -> None:
        self.runtime = runtime

    async def run(self, records: tuple[InputRecord, ...], wake_ids: frozenset[str]) -> None:
        """执行一次前台轮次，记录生命周期日志并更新主动思考空闲起点。"""
        started = time.perf_counter()
        outcome = "succeeded"
        _logger.info(
            "[主脑思考] 开始处理 %d 条输入刺激（模型=%s）。",
            len(records),
            self.runtime.subject.model,
            extra={"input_count": len(records), "model": self.runtime.subject.model},
        )
        try:
            await self.run_foreground(records, wake_ids)
        except asyncio.CancelledError:
            outcome = "preempted"
            task = asyncio.current_task()
            if self.runtime.closing or task is None or task.cancelling():
                raise
            _logger.info("[主脑抢占] 当前轮次已被新到达的紧急刺激中断。")
        except (
            ModelError,
            CapacityError,
            UnsupportedMaterial,
            ToolLoopLimitError,
            TimeoutError,
            httpx.HTTPError,
            EmbeddingProtocolError,
        ) as error:
            outcome = "failed"
            _logger.error(
                "[主脑中断] 本轮思考未能完成（%s）：%s",
                type(error).__name__,
                error,
                extra={"error_type": type(error).__name__, "outcome": "failed"},
                exc_info=(type(error), error, error.__traceback__),
            )
        finally:
            self.runtime.proactive.foreground_finished()
            elapsed_ms = (time.perf_counter() - started) * 1000
            _logger.info(
                "[主脑完成] 本轮输入处理结束（状态=%s，耗时 %.2fs）。",
                outcome,
                elapsed_ms / 1000.0,
                extra={
                    "input_count": len(records),
                    "outcome": outcome,
                    "duration_ms": elapsed_ms,
                },
            )

    async def foreground_message(
        self, records: tuple[InputRecord, ...], failures: tuple[TurnRecord, ...]
    ) -> Message:
        """组装本轮初始输入消息，并附带尚未承接的前序失败轮次引用目录。"""
        blocks: list[ContentBlock] = []
        statuses = _late_statuses(records)
        current_ids = {record.input_id for record in records}
        failed_ids = tuple(
            dict.fromkeys(identity for turn in failures for identity in turn.input_ids)
        )
        evidence_ids = list(dict.fromkeys((*failed_ids, *(record.input_id for record in records))))
        if failures:
            originals: list[dict[str, object]] = []
            for input_id in failed_ids:
                if input_id in current_ids:
                    continue
                record = await self.runtime.store.get_input(input_id)
                if record is None:
                    raise StorageError("失败经历引用缺失原文。", code="invalid_record")
                originals.append(
                    {
                        "id": record.input_id,
                        "source": record.source,
                        "occurred_at": record.occurred_at.isoformat(),
                        "received_at": record.received_at.isoformat(),
                    }
                )
            actions = await self.runtime.store.actions_for_inputs(failed_ids)
            statuses.extend(
                {
                    "call_id": call.call_id,
                    "receipt_revision": call.receipt_revision,
                    "state": call.state,
                }
                for action in actions
                for call in action.calls
            )
            blocks.append(
                TextBlock(
                    render_material(
                        "此前未完成的轮次（原文按需读取）",
                        {
                            "material_kind": "prior_failed_turn",
                            "turns": failures,
                            "inputs": originals,
                            "actions": [
                                {
                                    "action_id": action.action_id,
                                    "input_id": action.input_id,
                                    "state": action.state,
                                    "calls": [
                                        {
                                            "call_id": call.call_id,
                                            "path": call.path,
                                            "target_id": call.target_id,
                                            "state": call.state,
                                            "receipt_revision": call.receipt_revision,
                                        }
                                        for call in action.calls
                                    ],
                                }
                                for action in actions
                            ],
                            "delivery": "reference_only",
                            "instruction": "这里只交接失败事实与原文引用，未展开旧正文或媒体；"
                            "需要细节时用 read_evidence(id=输入身份) 分页读取。"
                            "按最新回执版本核对状态，不要自动重放旧行动。",
                        },
                    )
                )
            )
        current = await input_message(
            self.runtime.store, records, supports_contents=self.runtime.subject.supports_contents
        )
        blocks.extend(current.content)
        processing = await self.runtime.processing(records)
        blocks.append(
            TextBlock(
                render_material(
                    "本轮唤醒时冻结的输入状态",
                    {
                        "material_kind": "input_disposition",
                        "processing": processing,
                        "assembled_at": time.time(),
                    },
                )
            )
        )
        return Message(
            MessageRole.USER,
            tuple(blocks),
            metadata={
                "evidence": evidence_ids,
                **({RECEIPTS_KEY: statuses} if statuses else {}),
                "accepted_failures": [failure.turn_id for failure in failures],
            },
        )

    async def absorb(self, turn: TurnRecord) -> TurnIntakeBatch | None:
        """在 Core 请求边界将新到达的唤醒级刺激连同收件箱一并吸收进当前轮次。"""
        if self.runtime.closing or self.runtime.failure_error is not None:
            return None
        records = await self.runtime.store.absorb_turn_inputs(turn.turn_id)
        if not records:
            return None
        _logger.info(
            "[主脑并入] 思考中途新并入 %d 条唤醒级刺激。",
            len(records),
            extra={"input_count": len(records), "turn_id": turn.turn_id},
        )
        return TurnIntakeBatch(
            tuple(record.input_id for record in records), await self.intake_message(records)
        )

    async def intake_message(self, records: tuple[InputRecord, ...]) -> Message:
        """组装中途并入刺激的 Core USER 消息。"""
        current = await input_message(
            self.runtime.store, records, supports_contents=self.runtime.subject.supports_contents
        )
        processing = await self.runtime.processing(records)
        blocks: list[ContentBlock] = [
            TextBlock(
                render_material(
                    "本轮处理期间新到达的输入",
                    {
                        "material_kind": "turn_intake",
                        "instruction": "这些输入在你本轮思考或行动期间到达，可能补充、修改或"
                        "撤回此前的要求。结合已经执行的行动及其回执继续处理，"
                        "不要重放已经完成的行动。",
                    },
                )
            ),
            *current.content,
            TextBlock(
                render_material(
                    "中途并入时的输入状态",
                    {
                        "material_kind": "input_disposition",
                        "processing": processing,
                        "assembled_at": time.time(),
                    },
                )
            ),
        ]
        statuses = _late_statuses(records)
        metadata = {**current.metadata, RECEIPTS_KEY: statuses} if statuses else current.metadata
        return Message(MessageRole.USER, tuple(blocks), metadata=metadata)

    def turn_eligible(self, generation: int) -> bool:
        if (
            self.runtime.closing
            or self.runtime.failure_error is not None
            or not self.runtime.session.eligible(generation)
        ):
            return False
        self.runtime.can_start()
        return True

    def check_turn(self, generation: int) -> None:
        self.runtime.check()
        if not self.runtime.session.eligible(generation):
            raise HostStateError("前台工具已失去原轮次资格。")

    async def run_foreground(
        self, records: tuple[InputRecord, ...], wake_ids: frozenset[str]
    ) -> None:
        """为本批输入创建工具交付闸门并启动连续会话轮次。"""
        failures = await self.runtime.store.failed_turns("foreground")
        generation = self.runtime.session.generation + 1
        delivery = ToolDeliveryGate(compiler=self.runtime.subject.compiler)
        root_input_id = records[0].input_id

        async def run_action(source: str) -> ActionRecord:
            return await self.runtime.execute(
                source,
                input_id=root_input_id,
                can_start=lambda: self.turn_eligible(generation),
                presented_call_ids=delivery.presented_call_ids,
            )

        pinned_quotes: list[PinnedQuote] = []
        tools = ForegroundTools(
            self.runtime.evidence_store,
            play_action=run_action,
            media_blocks=self.runtime.media,
            wakeup_committed=self.runtime.wakeup_committed,
            check=lambda: self.check_turn(generation),
            delivery=delivery,
            page_chars=self.runtime.evidence_page_chars,
            on_pin_quote=pinned_quotes.append if self.runtime.enable_pin_quote else None,
        )

        turn_id = uuid4().hex
        ephemeral: list[SystemReminder] = []
        if self.runtime.build_recall is not None:
            session_before = await self.runtime.store.get_session("foreground")
            retained_text = ""
            checkpoint_json = session_before.checkpoint_json
            if checkpoint_json is not None:
                retained_text = await prepare_off_loop(
                    lambda: retained_text_corpus(decode_checkpoint(checkpoint_json))
                )
            recall_reminder = await self.runtime.build_recall(
                records, wake_ids, retained_text, turn_id
            )
            if recall_reminder is not None:
                ephemeral.append(recall_reminder)

        await self.runtime.session.run(
            lambda: self.foreground_message(records, failures),
            turn_id=turn_id,
            input_ids=tuple(record.input_id for record in records),
            accepted_failures=tuple(failure.turn_id for failure in failures),
            backend=self.runtime.subject.backend,
            evidence=self.runtime.store,
            model=self.runtime.subject.model,
            instructions=self.runtime.instructions,
            tools=tools.tools,
            output_tokens=self.runtime.subject.output_tokens,
            observe_usage=self.runtime.subject.observe_usage,
            max_requests=self.runtime.settings.max_requests,
            turn_seconds=self.runtime.settings.turn_seconds,
            retry=self.runtime.subject.retry,
            diagnostic_bytes=self.runtime.settings.diagnostic_bytes,
            refresh=self.runtime.refresh,
            capacity=self.runtime.subject.capacity,
            delivery=delivery,
            prepare_history=self.runtime.prepare_history,
            intake=self.absorb,
            load_home=self.runtime.load_home,
            materialize_recovery=self.runtime.materialize_recovery,
            ephemeral_reminders=tuple(ephemeral),
            pinned_quotes=pinned_quotes,
        )
