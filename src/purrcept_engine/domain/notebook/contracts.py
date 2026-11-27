"""定义 Notebook 的派生存储、发布意图与后台模型契约。"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Protocol

from purrcept_core.models import Message, ModelResponse, SystemInstruction, ToolSpec
from purrcept_core.models.tools import ToolSet
from pydantic import BaseModel, ConfigDict, Field

from purrcept_engine.domain.evidence.models import EvidenceSnapshot
from purrcept_engine.domain.model_requests.service import RequestBudget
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


class Work(BaseModel):
    """一个待整理源文件的版本与分页游标。"""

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
    result_version: str
    sources: tuple[str, ...] = Field(default=(), strict=False)
    retained_sources: tuple[str, ...] = Field(default=(), strict=False)


class NotebookStore(Protocol):
    """按插件实例隔离的派生索引与整理队列存储接口。"""

    async def documents(self) -> tuple[Document, ...]:
        """读取本实例当前已登记的笔记目录。"""
        ...

    async def register(self, document: Document, *, needs_work: bool) -> None:
        """登记最新文件版本；相同哈希幂等，新版本按需入队整理。"""
        ...

    async def remove(self, paths: tuple[str, ...]) -> None:
        """移除已删除路径的当前索引与整理待办。"""
        ...

    async def pending(self, *, limit: int = 32) -> tuple[Work, ...]:
        """按入队先后读取待整理任务。"""
        ...

    async def advance(self, work: Work, cursor: str | None) -> None:
        """推进匹配文件版本的整理游标；cursor 为 None 时结案。"""
        ...

    async def reset_cursor(self, work: Work) -> None:
        """重置匹配文件版本的失效续读游标与退避状态，使其从头整理。"""
        ...

    async def postpone(self, works: tuple[Work, ...], reason: str) -> None:
        """对未完成任务登记指数退避冷却并记录原因。"""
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
        """检索本实例当前笔记版本（关键词及可选向量/重排）。"""
        ...

    async def maintain_index(self) -> None:
        """增量补充当前笔记缺失的语义向量索引。"""
        ...

    async def status(self) -> JsonObject:
        """返回待办数量、向量积压等运行状态摘要。"""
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
