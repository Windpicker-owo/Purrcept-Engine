"""统一刺激协调者：合批、睡眠策略、专用注意评估、前台唤醒与紧急抢占。"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import TYPE_CHECKING

from purrcept_engine.domain.inputs.models import InputRecord
from purrcept_engine.domain.subject.attention_service import AttentionResult
from purrcept_engine.domain.subject.models import InputProcessing, MinimumWakeAssessment
from purrcept_engine.errors import StorageError
from purrcept_engine.serialization import encode

if TYPE_CHECKING:
    from purrcept_engine.domain.subject.service import SubjectService

_logger = logging.getLogger(__name__)

_LEVEL_LABELS = {
    "observe": "observe（留存收件箱）",
    "wake": "wake（唤醒主脑）",
    "urgent": "urgent（紧急抢占）",
}


class StimulusCoordinator:
    """单主体的刺激收件箱调度循环，最多并发持有一个前台轮次和一个注意判断任务。"""

    def __init__(self, runtime: SubjectService) -> None:
        self.runtime = runtime
        self.foreground: asyncio.Task[None] | None = None
        self.evaluation: asyncio.Task[AttentionResult] | None = None
        self.expected: tuple[InputProcessing, ...] = ()
        self.observed = 0
        self.minimum_wake: MinimumWakeAssessment | None = None
        self.discard_evaluation = False
        self.compaction: asyncio.Task[None] | None = None
        self.batch_anchor: str | None = None
        self.batch_deadline = 0.0

    async def run(self) -> None:
        """持续协调刺激合批、睡眠策略、主动思考、注意判断与前台唤醒。"""
        try:
            while True:
                self.runtime.check()
                self.runtime.proactive.changed.clear()
                revision = self.runtime.store.change_revision

                rest = await self.runtime.commit(
                    self.runtime.store.apply_sleep_policy(self.runtime.attention_owner)
                )
                sleeping = rest is not None
                if sleeping and self.evaluation is not None:
                    self.discard_evaluation = True
                    if not self.evaluation.done() and not self.evaluation.cancelling():
                        self.evaluation.cancel()

                if self.evaluation is not None and self.evaluation.done():
                    if not self.evaluation.cancelled():
                        result = self.evaluation.result()
                        if not self.discard_evaluation:
                            await self.adopt(result)
                    self.evaluation = None
                    self.discard_evaluation = False
                if self.compaction is not None and self.compaction.done():
                    self.compaction.result()
                    self.compaction = None
                if self.foreground is not None and self.foreground.done():
                    self.foreground.result()
                    self.foreground = None

                # 高价值输入立即整批提交并保底唤醒，不被注意模型延迟阻塞。
                priority = await self.runtime.store.staged_inputs("priority", limit=1)
                if priority:
                    records = await self.runtime.store.buffered_inputs()
                    expected = await self.runtime.processing(records)
                    if (
                        not expected
                        or any(item.stage not in ("attention", "priority") for item in expected)
                        or not any(item.stage == "priority" for item in expected)
                    ):
                        continue
                    if await self.runtime.commit(
                        self.runtime.store.submit_inputs(expected, minimum_wake=True)
                    ):
                        submitted = await self.runtime.processing(records)
                        if any(item.stage != "foreground" for item in submitted):
                            continue
                        observed = self.runtime.session.generation
                        has_upgrade_input = any(
                            not record.context.speech_started
                            and (record.context.minimum_wake or record.context.interrupt_generation)
                            for record in records
                        )
                        if (
                            has_upgrade_input
                            and not sleeping
                            and self.runtime.attention is not None
                            and self.runtime.session.eligible(observed)
                        ):
                            await self.runtime.commit(
                                self.runtime.store.register_minimum_wake_assessment(
                                    submitted,
                                    owner_id=self.runtime.attention_owner,
                                    observed_generation=observed,
                                )
                            )
                    continue

                # 前台空闲且存在唤醒级刺激时，原子取走整个收件箱启动新一轮主脑思考。
                if self.foreground is None:
                    ready = await self.runtime.store.staged_inputs("foreground", limit=1)
                    if ready:
                        wake_ids: set[str] = set()
                        records = await self.runtime.commit(
                            self.runtime.store.take_foreground_inputs(wake_ids=wake_ids)
                        )
                        if records:
                            self.runtime.check()
                            self.foreground = asyncio.create_task(
                                self.runtime.foreground_service.run(records, frozenset(wake_ids)),
                                name="subject-foreground",
                            )
                            self.runtime.tasks.add(self.foreground)
                            self.foreground.add_done_callback(self.runtime.worker_done)
                        continue

                # 睡眠期间利用前台空闲机会触发一次历史摘要压缩。
                if (
                    rest is not None
                    and not rest.history_compaction_claimed
                    and self.foreground is None
                    and self.compaction is None
                    and self.runtime.compact_sleep_history is not None
                ):
                    if await self.runtime.commit(self.runtime.store.claim_sleep_compaction(rest)):
                        self.compaction = asyncio.create_task(
                            self.compact_history(), name="sleep-history-compaction"
                        )
                        self.runtime.tasks.add(self.compaction)
                        self.compaction.add_done_callback(self.runtime.worker_done)
                    continue

                remaining = await self.runtime.proactive.tick(
                    foreground_busy=self.foreground is not None,
                    attention_busy=self.evaluation is not None,
                    sleeping=sleeping,
                )
                if remaining == 0:
                    continue

                if not sleeping and self.evaluation is None:
                    assessments = await self.runtime.store.minimum_wake_assessments(
                        self.runtime.attention_owner, limit=1
                    )
                    if assessments:
                        assessment = assessments[0]
                        records = await self.records_for(assessment)
                        absorbed = self.runtime.session.absorbed_unseen(
                            assessment.observed_generation,
                            tuple(item.input_id for item in assessment.expected),
                        )
                        if not self.runtime.session.eligible(assessment.observed_generation) or (
                            not absorbed
                            and await self.runtime.processing(records) != assessment.expected
                        ):
                            await self.runtime.commit(
                                self.runtime.store.finish_minimum_wake_assessment(
                                    assessment, "wake", "attention.minimum_wake_observation_expired"
                                )
                            )
                            continue
                        self.launch(records, assessment.expected, assessment=assessment)
                        continue

                    records = await self.runtime.store.staged_inputs(
                        "attention", limit=self.runtime.settings.attention_batch
                    )
                    if records:
                        expected = await self.runtime.processing(records)
                        if any(item.stage != "attention" for item in expected):
                            continue
                        if self.batch_anchor != records[0].input_id:
                            self.batch_anchor = records[0].input_id
                            first = expected[0].admitted_at
                            batch_remaining = min(
                                self.runtime.settings.coalesce_seconds,
                                max(
                                    0.0,
                                    first + self.runtime.settings.coalesce_seconds - time.time(),
                                ),
                            )
                            self.batch_deadline = (
                                asyncio.get_running_loop().time() + batch_remaining
                            )
                        batch_remaining = max(
                            0.0, self.batch_deadline - asyncio.get_running_loop().time()
                        )
                        if (
                            len(records) == self.runtime.settings.attention_batch
                            or batch_remaining <= 0
                        ):
                            if await self.runtime.commit(
                                self.runtime.store.submit_inputs(expected, minimum_wake=False)
                            ):
                                submitted = await self.runtime.processing(records)
                                if all(item.stage == "assessing" for item in submitted):
                                    self.launch(records, submitted)
                            continue
                        remaining = (
                            batch_remaining
                            if remaining is None
                            else min(remaining, batch_remaining)
                        )
                await self.wait(revision, seconds=remaining)
        finally:
            if self.evaluation is not None:
                if not self.evaluation.done() and not self.evaluation.cancelling():
                    self.evaluation.cancel()
                await asyncio.gather(self.evaluation, return_exceptions=True)
            if self.compaction is not None:
                if not self.compaction.done() and not self.compaction.cancelling():
                    self.compaction.cancel()
                await asyncio.gather(self.compaction, return_exceptions=True)

    async def compact_history(self) -> None:
        compact = self.runtime.compact_sleep_history
        if compact is None:
            raise RuntimeError("未装配睡眠历史维护。")
        await compact()

    async def records_for(self, assessment: MinimumWakeAssessment) -> tuple[InputRecord, ...]:
        records: list[InputRecord] = []
        for item in assessment.expected:
            record = await self.runtime.store.get_input(item.input_id)
            if record is None:
                raise StorageError("最低唤起批次缺少原文。", code="invalid_record")
            records.append(record)
        return tuple(records)

    def launch(
        self,
        records: tuple[InputRecord, ...],
        expected: tuple[InputProcessing, ...],
        *,
        assessment: MinimumWakeAssessment | None = None,
    ) -> None:
        self.expected = expected
        self.minimum_wake = assessment
        self.observed = (
            assessment.observed_generation if assessment else self.runtime.session.generation
        )

        async def evaluate() -> AttentionResult:
            try:
                background = await self.runtime.attention_context()
                observed = self.observed
                return await self.runtime.attention_service.evaluate(
                    records,
                    background=background,
                    eligible=(lambda: self.runtime.session.eligible(observed))
                    if assessment is not None
                    else None,
                )
            except Exception as error:
                self.runtime.failure_error = self.runtime.failure_error or error
                raise

        self.evaluation = asyncio.create_task(evaluate(), name="subject-attention")

    async def adopt(self, result: AttentionResult) -> None:
        """按乐观锁版本采用注意结果，必要时触发紧急抢占并同步推送身体表达。"""
        if self.minimum_wake is None:
            applied = await self.runtime.commit(
                self.runtime.store.decide_inputs(
                    self.expected,
                    result.level,
                    result.reason,
                    request_id=result.request_id,
                    observe_per_source_limit=self.runtime.settings.observe_inbox_per_source_limit,
                )
            )
        else:
            applied = await self.runtime.commit(
                self.runtime.store.finish_minimum_wake_assessment(
                    self.minimum_wake,
                    result.level,
                    encode(
                        {
                            "attention": "minimum_wake_assessment",
                            "minimum_level": "wake",
                            "assessed_level": result.level,
                            "reason": result.reason,
                            "observed_generation": self.observed,
                        }
                    ),
                    request_id=result.request_id,
                )
            )
        if applied:
            reason_preview = " ".join(result.reason.split())
            if len(reason_preview) > 72:
                reason_preview = reason_preview[:72] + "…"
            _logger.info(
                "[注意评估] 批次 %d 条 -> %s | %s",
                len(self.expected),
                _LEVEL_LABELS.get(result.level, result.level),
                reason_preview,
                extra={"input_count": len(self.expected), "outcome": result.level},
            )
        if result.level == "urgent" and (
            applied
            or self.runtime.session.absorbed_unseen(
                self.observed, tuple(item.input_id for item in self.expected)
            )
        ):
            _logger.info("[注意抢占] 收到紧急刺激，正在中断第 %d 代旧思考。", self.observed)
            self.runtime.session.interrupt(self.observed)
        if applied and result.expression is not None and self.runtime.expression_sink is not None:
            self.runtime.expression_sink(
                result.expression,
                deadline=result.expression_deadline,
                urgent=result.level == "urgent",
            )

    async def wait(self, revision: int, *, seconds: float | None) -> None:
        changed = asyncio.create_task(
            self.runtime.store.wait_for_change(revision), name="stimulus-change"
        )

        def remember_failure[Result](task: asyncio.Task[Result]) -> None:
            if not task.cancelled() and (error := task.exception()) is not None:
                self.runtime.failure_error = self.runtime.failure_error or error

        changed.add_done_callback(remember_failure)
        options = asyncio.create_task(self.runtime.proactive.changed.wait(), name="subject-options")
        options.add_done_callback(remember_failure)
        calls = [
            task for task in (self.foreground, self.evaluation, self.compaction) if task is not None
        ]
        try:
            done, _ = await asyncio.wait(
                [changed, options, *calls], timeout=seconds, return_when=asyncio.FIRST_COMPLETED
            )
            if changed in done:
                changed.result()
            if options in done:
                options.result()
        finally:
            changed.cancel()
            options.cancel()
            await asyncio.gather(changed, options, return_exceptions=True)
