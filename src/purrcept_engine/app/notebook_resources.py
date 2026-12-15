"""装配 Notebook 的命名模型和派生检索资源，业务任务仍由插件持有。

每个实例有隔离账本、向量空间及可选重排借用。模型请求通过现有证据/重试包装，
先检查完整编译容量，再发给后端；本模块不调度整理、不修改笔记。
"""

from __future__ import annotations

import logging
import math
from array import array
from collections.abc import Callable
from functools import partial

from purrcept_core.models import (
    Message,
    ModelBackend,
    ModelRequest,
    ModelResponse,
    ModelSettings,
    SystemInstruction,
    ToolSpec,
)
from purrcept_core.models.tools import ToolSet

from purrcept_engine.app.config import EngineConfig, GenerationModelSettings
from purrcept_engine.app.subject import diagnostic_trace_bytes
from purrcept_engine.domain.context.capacity import GenerationCapacity, check_capacity
from purrcept_engine.domain.evidence.models import (
    EvidenceCandidate,
    EvidencePage,
    EvidenceReference,
    EvidenceSnapshot,
)
from purrcept_engine.domain.model_requests.models import RequestScope
from purrcept_engine.domain.model_requests.ports import RetryPolicy
from purrcept_engine.domain.model_requests.service import (
    ModelGenerationBackend,
    RequestBudget,
    prepare_off_loop,
)
from purrcept_engine.domain.notebook.contracts import Document, Publication
from purrcept_engine.domain.notebook.embedding import EmbeddingProvider, Reranker, validate_vectors
from purrcept_engine.domain.notebook.segments import (
    NoteSegment,
    SegmentHit,
    SegmentWork,
    normalize_vector,
    pack_vector,
    unpack_vector,
)
from purrcept_engine.domain.notebook.settings import EmbeddingSettings
from purrcept_engine.infrastructure.models.compiler import compile_materials
from purrcept_engine.infrastructure.models.embedding import OpenAIEmbeddingResource
from purrcept_engine.infrastructure.sqlite.evidence import EvidenceLedger
from purrcept_engine.infrastructure.sqlite.notebook import NotebookLedger
from purrcept_engine.infrastructure.sqlite.store import Store
from purrcept_engine.values import JsonObject, decode_object

_logger = logging.getLogger(__name__)


class PluginModel:
    """为插件别名绑定一个生成配置，客户端由宿主共享，单次包装由调用者归还。"""

    def __init__(
        self,
        store: Store,
        backend: ModelBackend,
        settings: GenerationModelSettings,
        config: EngineConfig,
        owner: str,
        can_start: Callable[[], None],
        retry: RetryPolicy,
    ) -> None:
        """借入命名后端及明确容量，不创建会话或定时任务。"""
        self.store, self.backend, self.settings = store, backend, settings
        self.config, self.owner, self.can_start = config, owner, can_start
        self.retry = retry
        self.supports_images = "image" in settings.supports_contents

    async def generate(
        self,
        instructions: tuple[SystemInstruction, ...],
        messages: tuple[Message, ...],
        *,
        batch_id: str,
        sources: tuple[str, ...],
        budget: RequestBudget,
        tools: ToolSet | tuple[ToolSpec, ...] | None = None,
    ) -> ModelResponse:
        """检查完整请求后记录全部尝试；关闭包装等待其权威提交实际归还。"""
        budget.check()
        compiler = partial(compile_materials, reasoning_effort=self.settings.reasoning_effort)
        request = ModelRequest(
            messages,
            instructions=instructions,
            tools=tools.specs if isinstance(tools, ToolSet) else tools or (),
            settings=ModelSettings(max_output_tokens=self.settings.max_output_tokens),
        )

        def assess() -> None:
            materials, _ = compiler(request, model=self.settings.model)
            payload = decode_object(materials.encode())["payload"]
            if not isinstance(payload, dict):
                raise TypeError("模型编译缺少完整 payload。")
            check_capacity(
                payload,
                GenerationCapacity(
                    self.settings.context_window,
                    self.settings.max_output_tokens,
                    self.settings.input_limit,
                ),
                reserve_fraction=self.config.context.input_reserve_fraction,
                trigger=self.config.context.summary_trigger,
                target=self.config.context.summary_target,
            )

        await prepare_off_loop(assess)
        wrapper = ModelGenerationBackend(
            self.backend,
            self.store,
            compiler=compiler,
            scope=RequestScope(self.owner, batch_id, material_refs=sources),
            budget=budget,
            policy=self.retry,
            diagnostic_bytes=diagnostic_trace_bytes(self.config.storage),
            can_start=self.can_start,
        )
        try:
            return await wrapper.generate(request, model=self.settings.model)
        finally:
            await wrapper.close()


class NotebookAccess:
    """应用为一个 Notebook 创建的有限资源门面；工作器与文件仍由插件持有。

    所有提交通过实例账本。注入的向量/重排器由调用方关闭，本对象只释放自己
    创建的 HTTP 池。宿主在插件归还所有借用后调用 close，再关闭母 Store。
    """

    def __init__(
        self,
        ledger: NotebookLedger,
        evidence: EvidenceLedger,
        settings: EmbeddingSettings | None,
        *,
        embedding: EmbeddingProvider | None = None,
        reranker: Reranker | None = None,
    ) -> None:
        """绑定命名空间与向量资源，配置不完整时明确拒绝而不猜测默认。"""
        if embedding is not None and (settings is None or embedding.model_id != settings.model_id):
            raise ValueError("Notebook 借入向量资源必须匹配显式 embedding 空间。")
        self.ledger, self.evidence, self.reranker = ledger, evidence, reranker
        self.owned = (
            OpenAIEmbeddingResource(settings)
            if settings is not None and embedding is None
            else None
        )
        self.embedding = embedding if embedding is not None else self.owned

    async def documents(self) -> tuple[Document, ...]:
        """读取本实例可重建的当前文件登记。"""
        return await self.ledger.documents()

    async def register(
        self,
        document: Document,
        segments: tuple[NoteSegment, ...] = (),
        *,
        needs_work: bool,
    ) -> None:
        """登记确认发布的文件并按段差分更新索引与整理队列。"""
        await self.ledger.register(document, segments, needs_work=needs_work)

    async def remove(self, paths: tuple[str, ...]) -> None:
        """撤销明确不存在路径的当前索引并入队衍生记忆复核。"""
        await self.ledger.remove(paths)

    async def segments_for_path(
        self, path: str, *, include_deleted: bool = False
    ) -> tuple[NoteSegment, ...]:
        """读取指定路径当前已登记的事件段列表。"""
        return await self.ledger.segments_for_path(path, include_deleted=include_deleted)

    async def get_segment(self, seg_id: str) -> NoteSegment | None:
        """按段 ID 查询单条事件段（包含 deleted）。"""
        return await self.ledger.get_segment(seg_id)

    async def read_segment_evidence(self, seg_id: str) -> EvidencePage | None:
        """按活跃段坐标在对应文档快照上签发精确原文页与 slice_ref。"""
        return await self.ledger.read_segment_evidence(seg_id)

    async def pending(self, *, limit: int = 32) -> tuple[SegmentWork, ...]:
        """读取当前实例的有限段级整理与复核待办。"""
        return await self.ledger.pending(limit=limit)

    async def complete_work(
        self,
        work: SegmentWork,
        *,
        citations: tuple[tuple[str, str, int], ...] = (),
        deleted_memory_paths: tuple[str, ...] = (),
        memory_moves: tuple[tuple[str, str], ...] = (),
        publications: tuple[Publication, ...] = (),
    ) -> None:
        """原子结案单条段级任务并更新衍生引用反查表。"""
        await self.ledger.complete_work(
            work,
            citations=citations,
            deleted_memory_paths=deleted_memory_paths,
            memory_moves=memory_moves,
            publications=publications,
        )

    async def postpone(
        self,
        works: tuple[SegmentWork, ...],
        reason: str,
        *,
        max_attempts: int = 5,
    ) -> None:
        """对单段失败任务登记指数退避冷却，超限转入 dead_letter。"""
        await self.ledger.postpone(works, reason, max_attempts=max_attempts)

    async def move_memory_paths(self, src: str, dest: str) -> None:
        """将已移动的记忆页引用和复核任务一并转移到新路径。"""
        await self.ledger.move_memory_paths(src, dest)

    async def exclude_home(self, path: str) -> None:
        """在工作器启动前让旧待办遵循当前主页配置。"""
        await self.ledger.exclude_home(path)

    async def publications(self) -> tuple[Publication, ...]:
        """读取本实例尚需文件核验的发布意图。"""
        return await self.ledger.publications()

    async def intend(self, publication: Publication) -> None:
        """先保存发布意图，再由 Notebook 进入实际文件写入。"""
        await self.ledger.intend(publication)

    async def settle(self, identity: str, state: str) -> None:
        """登记发布的实际核验结论，不重放文件操作。"""
        await self.ledger.settle(identity, state)

    async def maintain_index(self) -> None:
        """至多计算 32 个活跃事件段缺失的归一化语义向量，网络等待在 SQL 事务之外。"""
        if self.embedding is None:
            return
        segments = await self.ledger.unembedded_segments(self.embedding.model_id, limit=32)
        if not segments:
            return
        texts = tuple(
            f"{seg.heading}\n{seg.text}".strip() if seg.heading else seg.text for seg in segments
        )
        vectors = validate_vectors(await self.embedding.embed(texts), len(segments))
        for seg, vector in zip(segments, vectors, strict=True):
            await self.ledger.install_segment_vector(
                seg.seg_id,
                seg.content_hash,
                self.embedding.model_id,
                len(vector),
                pack_vector(vector),
            )

    async def search_segments(
        self,
        query: str,
        *,
        path: str = "",
        limit: int = 20,
        conversational: bool = False,
    ) -> tuple[SegmentHit, ...]:
        """在事件段粒度融合 FTS5 BM25 与归一化段向量（RRF），零额外三方依赖。"""
        batches = await self.search_segment_batches(
            (query,), path=path, limit=limit, conversational=conversational
        )
        return batches[0]

    async def search_segment_batches(
        self,
        queries: tuple[str, ...],
        *,
        path: str = "",
        limit: int = 20,
        conversational: bool = True,
    ) -> tuple[tuple[SegmentHit, ...], ...]:
        """独立保留各查询的词法排名，一轮共用一次向量读取和批量嵌入。"""
        if not queries:
            return ()
        lexical = [
            await self.ledger.search_segments(
                query, path=path, limit=min(100, max(limit * 2, 40)), conversational=conversational
            )
            for query in queries
        ]
        vectors: tuple[tuple[NoteSegment, str, bytes], ...] = ()
        embeddings: tuple[tuple[float, ...], ...] = ()
        if self.embedding is not None:
            vectors = await self.ledger.segment_vectors(self.embedding.model_id)
            if vectors or not conversational:
                try:
                    embeddings = validate_vectors(await self.embedding.embed(queries), len(queries))
                except Exception as error:
                    if not conversational:
                        raise
                    _logger.warning(
                        "[笔记回想] 语义向量服务不可用，自动回想跳过语义通道（%s）：%s",
                        type(error).__name__,
                        error,
                    )

        # 全库相似度计算移出事件循环，避免影子检索拖延主脑或注意处理。
        return await prepare_off_loop(
            lambda: tuple(
                self._rank_segments(
                    hits, embeddings[i] if embeddings else None, vectors, path, limit
                )
                for i, hits in enumerate(lexical)
            )
        )

    @staticmethod
    def _rank_segments(
        lexical: tuple[SegmentHit, ...],
        query_raw: tuple[float, ...] | None,
        vectors: tuple[tuple[NoteSegment, str, bytes], ...],
        path: str,
        limit: int,
    ) -> tuple[SegmentHit, ...]:
        """每个语境单独融合两路排名，避免不同话题给同一段重复加分。"""
        hits_by_id: dict[str, SegmentHit] = {}
        rrf_scores: dict[str, float] = {}
        for rank, hit in enumerate(lexical, 1):
            hits_by_id[hit.seg_id] = hit
            rrf_scores[hit.seg_id] = 1.0 / (60.0 + rank)

        if query_raw is not None:
            query_vec = array("f", normalize_vector(query_raw))
            q_len = len(query_vec)

            scored: list[tuple[float, NoteSegment, str]] = []
            for seg, file_version, blob in vectors:
                if path and seg.path != path and not seg.path.startswith(path + "/"):
                    continue
                vec = unpack_vector(blob)
                if len(vec) != q_len:
                    raise ValueError("Notebook 同空间向量维度不一致。")
                cos = math.sumprod(query_vec, vec)
                scored.append((cos, seg, file_version))
            scored.sort(key=lambda item: (-item[0], item[1].path, item[1].ordinal))
            for rank, (cos, seg, file_version) in enumerate(scored[:40], 1):
                rrf_scores[seg.seg_id] = rrf_scores.get(seg.seg_id, 0.0) + 1.0 / (60.0 + rank)
                existing = hits_by_id.get(seg.seg_id)
                if existing is not None:
                    hits_by_id[seg.seg_id] = existing.model_copy(update={"vector_cosine": cos})
                else:
                    hits_by_id[seg.seg_id] = SegmentHit(
                        seg_id=seg.seg_id,
                        path=seg.path,
                        seg_rev=seg.seg_rev,
                        start_char=seg.start_char,
                        end_char=seg.end_char,
                        heading=seg.heading,
                        text=seg.text,
                        source_context=seg.source_context,
                        occurred_at=seg.occurred_at,
                        file_version=file_version,
                        vector_cosine=cos,
                    )

        ranked_ids = sorted(
            hits_by_id,
            key=lambda sid: (
                -rrf_scores[sid],
                hits_by_id[sid].path,
                hits_by_id[sid].start_char,
            ),
        )
        return tuple(
            hits_by_id[sid].model_copy(update={"rrf_score": rrf_scores[sid]})
            for sid in ranked_ids[:limit]
        )

    async def search(
        self, query: str, *, path: str = "", limit: int = 40
    ) -> tuple[EvidenceSnapshot, ...]:
        """按段级混合检索并聚合返回本实例当前文档快照，可选经过 Reranker 重排。"""
        segment_hits = await self.search_segments(
            query, path=path, limit=min(100, max(limit * 3, 40))
        )
        if not segment_hits:
            return ()
        path_scores: dict[str, float] = {}
        for hit in segment_hits:
            if hit.path not in path_scores or hit.rrf_score > path_scores[hit.path]:
                path_scores[hit.path] = hit.rrf_score
        ordered_paths = sorted(path_scores, key=lambda p: (-path_scores[p], p))
        snapshots: dict[tuple[str, int], EvidenceSnapshot] = {}
        ordered_keys: list[tuple[str, int]] = []
        for doc_path in ordered_paths[: max(limit, 40)]:
            snap = await self.ledger.snapshot_for_path(doc_path)
            if snap is None:
                continue
            key = (snap.evidence_id, snap.version)
            if key not in snapshots:
                snapshots[key] = snap
                ordered_keys.append(key)
        if self.reranker is not None and ordered_keys:
            candidates = tuple(
                EvidenceCandidate(
                    reference=EvidenceReference(kind="evidence", id=key[0], version=key[1]),
                    record=snapshots[key],
                )
                for key in ordered_keys
            )
            references = await self.reranker.rank(query, candidates)
            proposed = [(ref.id, ref.version) for ref in references]
            if len(set(proposed)) != len(proposed) or not set(proposed) <= set(snapshots):
                raise ValueError("Notebook 重排返回未知或重复版本。")
            ordered_keys = [*proposed, *(key for key in ordered_keys if key not in proposed)]
        return tuple(snapshots[key] for key in ordered_keys[:limit])

    async def status(self) -> JsonObject:
        """报告段级待办、死信及语义向量积压状态。"""
        missing = 0
        if self.embedding is not None:
            missing = await self.ledger.pending_vector_count(self.embedding.model_id)
        return {
            **await self.ledger.status(),
            "semantic_enabled": self.embedding is not None,
            "semantic_pending": missing,
        }

    async def close(self) -> None:
        """在插件归还借用后关闭本对象创建的向量 HTTP 池。"""
        if self.owned is not None:
            await self.owned.close()
