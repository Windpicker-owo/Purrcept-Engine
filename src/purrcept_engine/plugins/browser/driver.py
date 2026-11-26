"""浏览器插件配置、URL 导航策略与驱动契约（默认实现见 `patchright.py`）。"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from types import MappingProxyType
from typing import Annotated, Protocol
from urllib.parse import urlparse

from pydantic import BaseModel, ConfigDict, Field, field_validator

from purrcept_engine.errors import EngineError
from purrcept_engine.values import JsonObject

Identifier = Annotated[str, Field(pattern=r"^[A-Za-z][A-Za-z0-9_]*$")]
Positive = Annotated[int, Field(gt=0, strict=True)]
Finite = Annotated[float, Field(allow_inf_nan=False)]

type NavigationPolicy = Callable[[str], str]
"""导航前校验 URL 的回调函数；返回规范 URL，拒绝时抛出 ValueError。"""


class SearchEngine(StrEnum):
    """内置支持的搜索引擎 HTML 结果解析格式。"""

    BING = "bing"
    DUCKDUCKGO = "duckduckgo"


class BrowserSettings(BaseModel):
    """浏览器插件配置，路径在声明期按主配置目录解析。"""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    computer_id: Identifier = "computer"
    browser_id: Identifier = "browser"
    label: str = Field(default="浏览器", min_length=1, pattern=r"\S")
    user_data_dir: Path = Field(default=Path(".purrcept/browser-profile"), strict=False)
    screenshot_dir: Path | None = Field(default=None, strict=False)
    channel: str = "chrome"
    executable_path: Path | None = Field(default=None, strict=False)
    headless: bool = True
    cdp_url: str = ""
    search_engine: SearchEngine = Field(default=SearchEngine.BING, strict=False)
    search_url: str = ""
    allowed_hosts: tuple[str, ...] = Field(default=(), strict=False)
    blocked_hosts: tuple[str, ...] = Field(default=(), strict=False)
    navigation_timeout_seconds: Finite = Field(default=45, gt=0)
    action_timeout_seconds: Finite = Field(default=30, gt=0)
    max_chars: Positive = 8000
    max_search_results: Positive = 8
    screenshot_max_files: Positive = 20
    screenshot_quality: Positive = Field(default=60, le=100)
    typing_delay_per_char_seconds: Finite = Field(default=0.04, ge=0)
    typing_delay_max_seconds: Finite = Field(default=1.2, ge=0)

    @field_validator("allowed_hosts", "blocked_hosts")
    @classmethod
    def known_host_strings(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if any(not host.strip() for host in value):
            raise ValueError("主机名单不能包含空项。")
        return tuple(host.strip().lower() for host in value)

    def typing_pause_seconds(self, text: str) -> float:
        """按文本长度计算输入停顿时长（秒），上限为 `typing_delay_max_seconds`。"""
        return min(len(text) * self.typing_delay_per_char_seconds, self.typing_delay_max_seconds)

    def resolve_paths(self, base_dir: Path) -> BrowserSettings:
        """将相对配置路径按 `base_dir` 解析为绝对路径副本。"""
        replacements: dict[str, object] = {}
        for name in ("user_data_dir", "screenshot_dir", "executable_path"):
            value: object = getattr(self, name)
            if isinstance(value, Path) and not value.is_absolute():
                replacements[name] = base_dir / value
        return self.model_copy(update=replacements)


def normalize_and_authorize_url(
    url: str,
    *,
    allowed_hosts: tuple[str, ...],
    blocked_hosts: tuple[str, ...],
) -> str:
    """补全 https 协议、限制 http(s)，并按黑名单优先规则校验主机名。"""
    if not isinstance(url, str) or not url.strip():
        raise ValueError("url must not be empty.")
    stripped = url.strip()
    parsed = urlparse(stripped)
    if not parsed.scheme:
        stripped = "https://" + stripped
        parsed = urlparse(stripped)
    if parsed.scheme not in {"http", "https"}:
        raise ValueError("url must use http or https.")
    host = parsed.hostname
    if not host:
        raise ValueError("url must include a host.")
    lowered = host.lower().rstrip(".")
    if any(_host_matches(lowered, pattern) for pattern in blocked_hosts):
        raise ValueError(f"Host {host!r} is blocked.")
    if allowed_hosts and not any(_host_matches(lowered, pattern) for pattern in allowed_hosts):
        raise ValueError(f"Host {host!r} is not in allowed_hosts.")
    return stripped


def _host_matches(host: str, pattern: str) -> bool:
    needle = pattern.lower().rstrip(".")
    if needle.startswith("*."):
        return host == needle[2:] or host.endswith(needle[1:])
    return host == needle


class BrowserError(EngineError):
    """浏览器驱动或协议级故障。"""


class BrowserInputError(ValueError):
    """URL、ref 句柄等调用参数错误，可由调用方修正重试。"""


class BrowserActionError(BrowserError):
    """页面交互已开始但后续状态读取失败，`facts` 记录已确认的局部进展。"""

    def __init__(self, message: str, facts: JsonObject) -> None:
        super().__init__(message)
        self.facts = facts


@dataclass(frozen=True, slots=True)
class PageView:
    """当前页面 URL、标题及可选 HTTP 状态/拦截原因。"""

    url: str
    title: str
    status: int | None = None
    blocked: str | None = None

    def payload(self) -> JsonObject:
        """导出为返回给模型的 JSON 对象。"""
        result: JsonObject = {"url": self.url, "title": self.title}
        if self.status is not None:
            result["status"] = self.status
        if self.blocked is not None:
            result["blocked"] = self.blocked
        return result


@dataclass(frozen=True, slots=True)
class SnapshotResult:
    """页面可访问性角色树文本及 ref 到原生句柄的只读映射。"""

    text: str
    refs: Mapping[str, str]

    def __post_init__(self) -> None:
        object.__setattr__(self, "refs", MappingProxyType(dict(self.refs)))


@dataclass(frozen=True, slots=True)
class ImageCapture:
    """抓取到的图像字节、MIME 类型、获取方式及原图失败说明（若有）。"""

    data: bytes
    media_type: str
    acquired_via: str
    original_error: str | None = None


class BrowserDriver(Protocol):
    """单页浏览器驱动接口，生产实现为 `PatchrightDriver`，测试可注入离线替身。"""

    async def start(self) -> None:
        """启动或连接浏览器上下文并打开受控页面。"""
        ...

    async def set_navigation_policy(self, policy: NavigationPolicy) -> None:
        """安装逐跳文档请求与弹窗拦截策略。"""
        ...

    async def close(self) -> None:
        """关闭页面、上下文与驱动进程。"""
        ...

    async def open(self, url: str, *, timeout_seconds: float) -> PageView:
        """导航到指定 URL 并返回页面视图。"""
        ...

    async def view(self) -> PageView:
        """读取当前页面 URL 与标题。"""
        ...

    async def html(self) -> str:
        """返回当前页面完整渲染后的 HTML。"""
        ...

    async def inner_text(self) -> str:
        """返回页面可见纯文本（HTML 抽取为空时的兜底）。"""
        ...

    async def snapshot(self, *, interactive: bool) -> SnapshotResult:
        """构建当前页面可见角色树并签发交互 ref 句柄。"""
        ...

    async def click(self, handle: str) -> PageView:
        """点击指定句柄元素并返回更新后的页面视图。"""
        ...

    async def type_text(self, handle: str, text: str, *, delay_ms: float, submit: bool) -> PageView:
        """向指定输入元素写入文本，可选按 Enter 提交。"""
        ...

    async def scroll(self, *, direction: str, handle: str | None, amount: int) -> PageView:
        """滚动页面视口或将指定元素滚入视野。"""
        ...

    async def screenshot(self, *, full_page: bool) -> ImageCapture:
        """截取当前视口或整页 JPEG 图像。"""
        ...

    async def save(self, handle: str) -> ImageCapture:
        """优先下载图片元素的原图，失败时降级为元素截图并保留失败原因。"""
        ...
