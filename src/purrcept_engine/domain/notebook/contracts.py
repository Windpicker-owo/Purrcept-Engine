"""定义 Notebook 的派生存储、发布意图与后台模型契约。"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Protocol

from purrcept_core.models import Message, ModelResponse, SystemInstruction, ToolSpec
from purrcept_core.models.tools import ToolSet
from pydantic import BaseModel, ConfigDict, Field

from purrcept_engine.domain.evidence.models import EvidencePage, EvidenceSnapshot
from purrcept_engine.domain.model_requests.service import RequestBudget
from purrcept_engine.domain.notebook.segments import NoteSegment, SegmentHit, SegmentWork
from purrcept_engine.domain.notebook.settings import EmbeddingSettings
from purrcept_engine.values import JsonObject


class Document(BaseModel):
    """当前笔记文件的可重建索引登记，正文仍以磁盘 Markdown 或证据快照为准。"""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    path: str
    file_version: str
    evidence_id: str
    version: int
    summary: str
    updated_at: float
    generated: bool
    skill: bool
    mtime_ns: int = 0
    byte_size: int = 0


class Work(BaseModel):
    """兼容类型别名：旧版文件级待办结构，仅用于只读迁移测试兼容。"""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    document: Document
    cursor: str | None = None
    queued_at: float
    changes: int
    next_attempt_at: float


class Publication(BaseModel):
    """写入磁盘前登记的发布意图，用于崩溃恢复时按文件哈希核对结果。"""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    identity: str
    path: str
    expected_version: str | None
    result_version: str | None
    # 有批次号的意图与工作项一起确认；未确认时只允许按哈希回滚本次变更。
    batch_id: str | None = None
    rollback_content: str | None = None
    sources: tuple[str, ...] = Field(default=(), strict=False)
    retained_sources: tuple[str, ...] = Field(default=(), strict=False)


class NotebookStore(Protocol):
    """按插件实例隔离的段级派生索引与整理队列存储接口。"""

    async def documents(self) -> tuple[Document, ...]:
        """读取本实例当前已登记的笔记目录。"""
        ...

    async def register(
        self,
        document: Document,
        segments: tuple[NoteSegment, ...] = (),
        *,
        needs_work: bool,
    ) -> None:
        """登记最新文件版本并按段差分更新 FTS5、向量与整理/复核队列。"""
        ...

    async def remove(self, paths: tuple[str, ...]) -> None:
        """移除已删除路径的索引，并为引用其段的 memory/ 页入队复核任务。"""
        ...

    async def segments_for_path(
        self, path: str, *, include_deleted: bool = False
    ) -> tuple[NoteSegment, ...]:
        """读取指定路径当前已登记的事件段列表。"""
        ...

    async def get_segment(self, seg_id: str) -> NoteSegment | None:
        """按段 ID 读取单条事件段（含已删除状态供恢复标明）。"""
        ...

    async def read_segment_evidence(self, seg_id: str) -> EvidencePage | None:
        """按段字符坐标签发对应文档快照的精确原文片段页与 slice_ref。"""
        ...

    async def pending(self, *, limit: int = 32) -> tuple[SegmentWork, ...]:
        """优先返回已到重试时间的任务，同组按入队时间排序。"""
        ...

    async def complete_work(
        self,
        work: SegmentWork,
        *,
        citations: tuple[tuple[str, str, int], ...] = (),
        deleted_memory_paths: tuple[str, ...] = (),
        memory_moves: tuple[tuple[str, str], ...] = (),
        publications: tuple[Publication, ...] = (),
    ) -> None:
        """原子结案单条段级整理/复核任务并更新衍生引用反查表。"""
        ...

    async def postpone(
        self,
        works: tuple[SegmentWork, ...],
        reason: str,
        *,
        max_attempts: int = 5,
    ) -> None:
        """对单段失败任务登记指数退避冷却，超过重试上限转入 dead_letter。"""
        ...

    async def move_memory_paths(self, src: str, dest: str) -> None:
        """前台移动记忆页或目录后迁移反向引用和未完成复核，不改变来源段身份。"""
        ...

    async def exclude_home(self, path: str) -> None:
        """启动时按当前主页配置清除旧库或旧配置遗留的后台整理任务。"""
        ...

    async def publications(self) -> tuple[Publication, ...]:
        """读取尚未确认的发布意图，供启动恢复核对。"""
        ...

    async def intend(self, publication: Publication) -> None:
        """在写入磁盘前记录发布意图。"""
        ...

    async def settle(self, identity: str, state: str) -> None:
        """记录发布意图的最终状态（confirmed / conflict / unknown）。"""
        ...

    async def search(
        self, query: str, *, path: str = "", limit: int = 40
    ) -> tuple[EvidenceSnapshot, ...]:
        """按段级混合检索并聚合返回本实例当前笔记文档快照。"""
        ...

    async def search_segments(
        self,
        query: str,
        *,
        path: str = "",
        limit: int = 20,
        conversational: bool = False,
    ) -> tuple[SegmentHit, ...]:
        """按事件段粒度执行 FTS5 BM25 + 可选段向量的混合检索。"""
        ...

    async def search_segment_batches(
        self, queries: tuple[str, ...], *, limit: int = 20
    ) -> tuple[tuple[SegmentHit, ...], ...]:
        """按输入顺序返回独立排名的对话候选，语义服务不可用时保留各自词法结果。"""
        ...

    async def maintain_index(self) -> None:
        """增量补充活跃事件段缺失的语义向量索引。"""
        ...

    async def status(self) -> JsonObject:
        """返回待办段数、死信数、向量积压等运行状态摘要。"""
        ...


class BackgroundModel(Protocol):
    """宿主提供给插件的后台生成模型调用接口。"""

    @property
    def supports_images(self) -> bool:
        """当前模型是否支持原生图像输入。"""
        ...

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
        """在给定预算内发起一次模型生成请求，支持传入工具声明。"""
        ...


class BackgroundRetrySettings(BaseModel):
    """插件后台模型请求的重试与超时预算。"""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    attempts: int = Field(default=2, ge=1)
    attempt_seconds: float = Field(default=120.0, gt=0, allow_inf_nan=False)
    total_seconds: float = Field(default=180.0, gt=0, allow_inf_nan=False)


class ModelRequirement(BaseModel):
    """插件在声明阶段请求的命名生成模型依赖。"""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    retry: BackgroundRetrySettings = Field(default_factory=BackgroundRetrySettings)
    alias: str
    model: str


class NotebookRequirement(BaseModel):
    """插件声明所需的隔离笔记索引及可选向量配置。"""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    embedding: EmbeddingSettings | None = None


type BackgroundModels = Mapping[str, BackgroundModel]
