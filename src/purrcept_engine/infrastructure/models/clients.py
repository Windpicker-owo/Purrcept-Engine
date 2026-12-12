"""管理 LiteLLM 生成与专用判断模型（Decisions API）的实例客户端及关闭生命周期。"""

from __future__ import annotations

import asyncio
import ipaddress
import sys
from collections.abc import Awaitable, Callable
from importlib import import_module
from typing import TYPE_CHECKING, Protocol, cast
from urllib.parse import urlsplit

import httpx
from openai import AsyncOpenAI
from purrcept_core.models import (
    DecisionRequest,
    DecisionResponse,
    ModelEventSink,
    ModelRequest,
    ModelRequestError,
    ModelResponse,
)
from pydantic import SecretStr

from purrcept_engine.errors import ConfigError
from purrcept_engine.infrastructure.models.decision_transport import DecisionHttp, send_decision

if TYPE_CHECKING:
    from purrcept_litellm import LiteLLMBackend, LiteLLMDecisionBackend

__all__ = ["DecisionResource", "GenerationResource", "ModelConnection"]

_LOCAL_NO_AUTH_PLACEHOLDER = "local-no-auth"
# LiteLLM 的本地免密判断服务商会将此占位符剥离为 None，避免发送多余的 Authorization 头。
_LITELLM_PLACEHOLDER_KEY = "fake-api-key"

# LiteLLM 1.109.1 的兼容服务商中，以下走独立原生 HTTP 分支，需用 AsyncHTTPHandler；
# 其余 OpenAI 兼容服务商复用 AsyncOpenAI 实例客户端。
_NATIVE_COMPATIBLE_PROVIDERS = frozenset(
    {
        "deepseek",
        "azure_ai",
        "fireworks_ai",
        "together_ai",
        "ragflow",
        "xai",
        "groq",
        "opencode_go",
        "cometapi",
        "hosted_vllm",
        "edenai",
    }
)

# 与 LiteLLM 1.109.1 ProviderConfigManager.get_provider_decisions_config 对齐的已知服务商，
# 用于在未导入 litellm 时保持零导入延迟初始化；未知前缀及实际调用时均按 LiteLLM 注册表动态核验。
_KNOWN_DECISION_PROVIDERS = frozenset(
    {
        "azure",
        "azure_ai",
        "bespoke",
        "cloudflare",
        "databricks",
        "eu_jev",
        "fireworks_ai",
        "hosted_vllm",
        "laya",
        "lm_studio",
        "nace",
        "ollama",
        "ollama_chat",
        "openai",
        "openrouter",
        "perplexity",
        "strands_decider",
        "typesafe",
    }
)

_NO_AUTH_DECISION_PROVIDERS = frozenset({"hosted_vllm", "lm_studio", "ollama", "ollama_chat"})


class ModelConnection(Protocol):
    """模型传输所需的最小只读连接配置。"""

    @property
    def model(self) -> str: ...

    @property
    def api_base(self) -> str | None: ...

    @property
    def api_key(self) -> SecretStr: ...

    @property
    def proxy(self) -> str | None: ...


def _is_local_or_private_endpoint(api_base: str | None) -> bool:
    """判断端点地址是否指向本机回环或局域网私有地址。"""
    if not api_base:
        return False
    try:
        hostname = (urlsplit(api_base).hostname or "").strip().lower()
    except ValueError:
        return False
    if not hostname:
        return False
    if hostname in {"localhost", "localhost.localdomain"} or hostname.endswith((".local", ".lan")):
        return True
    try:
        ip = ipaddress.ip_address(hostname)
    except ValueError:
        return False
    return ip.is_loopback or ip.is_private or ip.is_link_local


def _resolve_decision_api_key(settings: ModelConnection, provider: str) -> str:
    """解析判断模型的有效凭据；本机/局域网或免密本地服务商允许留空且不回退到环境变量。"""
    raw = settings.api_key.get_secret_value().strip()
    if raw:
        return raw
    if provider in _NO_AUTH_DECISION_PROVIDERS:
        return _LITELLM_PLACEHOLDER_KEY
    if _is_local_or_private_endpoint(settings.api_base):
        return _LOCAL_NO_AUTH_PLACEHOLDER
    raise ConfigError(
        "远程判断模型端点必须提供非空 api_key（仅本机、局域网或本地推理服务可留空）。"
    )


def _validate_decision_provider(model: str, *, api_base: str | None, api_key: str) -> str:
    """按 LiteLLM 实际注册表校验模型是否支持 Decisions API，返回规范化服务商名。"""
    from litellm import get_llm_provider
    from litellm.types.utils import LlmProviders  # pyright: ignore[reportMissingTypeStubs]
    from litellm.utils import ProviderConfigManager

    try:
        upstream_model, provider, _, _ = get_llm_provider(
            model=model, api_base=api_base, api_key=api_key
        )
    except Exception as error:
        raise ConfigError(f"无法解析专用判断模型 '{model}' 的服务商：{error}") from error

    provider_enum: LlmProviders | None
    try:
        provider_enum = LlmProviders(provider)
    except ValueError:
        provider_enum = None

    config = (
        ProviderConfigManager.get_provider_decisions_config(
            model=upstream_model, provider=provider_enum
        )
        if provider_enum is not None
        else None
    )
    if config is None:
        raise ConfigError(
            f"模型 '{model}'（服务商 '{provider}'）不支持 LiteLLM 专用判断协议（Decisions API）。"
        )
    return provider


def _openai_endpoint(settings: ModelConnection) -> str | None:
    """按 LiteLLM 路由判断是否复用 OpenAI SDK 客户端并返回对应端点地址。"""
    from litellm import get_llm_provider
    from litellm.constants import openai_compatible_providers
    from litellm.llms.openai_like.json_loader import (  # pyright: ignore[reportMissingTypeStubs]
        JSONProviderRegistry,
    )

    _, provider, _, resolved_base = get_llm_provider(
        settings.model, api_base=settings.api_base, api_key=settings.api_key.get_secret_value()
    )
    if provider == "openai":
        return settings.api_base or "https://api.openai.com/v1"
    if provider in _NATIVE_COMPATIBLE_PROVIDERS:
        return None
    if (
        provider in openai_compatible_providers
        or provider in {"custom_openai", "bigmodel"}
        or JSONProviderRegistry.exists(provider)
    ):
        endpoint = settings.api_base or resolved_base
        if not endpoint:
            raise ConfigError(f"{provider} 未提供默认服务地址，请填写 api_base。")
        return endpoint
    return None


class GenerationResource:
    """生成模型的独占传输资源，首次调用时按服务商延迟装配实例客户端并在 close 时收回。"""

    def __init__(
        self,
        settings: ModelConnection,
        *,
        reasoning_effort: str | None = None,
        allowed_openai_params: tuple[str, ...] = (),
        responses_developer_prefix: bool = False,
    ) -> None:
        self._http: httpx.AsyncClient | None = None
        self._client: AsyncOpenAI | None = None
        self._native_handler: object | None = None
        self._settings = settings
        self._reasoning_effort = reasoning_effort
        self._allowed_openai_params = allowed_openai_params
        self._responses_developer_prefix = responses_developer_prefix
        self._backend: LiteLLMBackend | None = None
        self._close_task: asyncio.Task[None] | None = None

    @classmethod
    def create(
        cls,
        settings: ModelConnection,
        *,
        reasoning_effort: str | None = None,
        allowed_openai_params: tuple[str, ...] = (),
        responses_developer_prefix: bool = False,
    ) -> GenerationResource:
        """根据已校验的模型连接配置创建生成资源（延迟导入 SDK，不建立网络连接）。"""
        return cls(
            settings,
            reasoning_effort=reasoning_effort,
            allowed_openai_params=allowed_openai_params,
            responses_developer_prefix=responses_developer_prefix,
        )

    @property
    def backend(self) -> GenerationResource:
        """返回供 Core 调用的生成后端边界。"""
        return self

    def _effective_api_key(self) -> str:
        raw = self._settings.api_key.get_secret_value().strip()
        if raw:
            return raw
        if _is_local_or_private_endpoint(self._settings.api_base):
            return _LOCAL_NO_AUTH_PLACEHOLDER
        return self._settings.api_key.get_secret_value()

    async def generate(
        self, request: ModelRequest, *, model: str, emit: ModelEventSink | None = None
    ) -> ModelResponse:
        """执行一次生成请求；首次调用时延迟初始化 LiteLLM 后端，关闭后拒绝新请求。"""
        if self._close_task is not None:
            raise ModelRequestError("生成模型资源已开始关闭", provider="engine")
        if self._backend is None:
            # 延迟导入 SDK，避免配置装配与未使用资源的关闭触发第三方价格表加载。
            from purrcept_litellm import LiteLLMBackend

            from purrcept_engine.infrastructure.models.compiler import generation_default_options

            self._backend = LiteLLMBackend(
                api_key=self._effective_api_key(),
                api_base=self._settings.api_base,
                default_options=generation_default_options(self._reasoning_effort),
                completion=self._complete,
            )
        return await self._backend.generate(request, model=model, emit=emit)

    async def close(self) -> None:
        """关闭本实例持有的 HTTP 连接池；并发或重复调用共享同一次关闭任务。"""
        if self._close_task is None:
            self._close_task = asyncio.create_task(self._close_client(), name="generation-close")
        await asyncio.shield(self._close_task)

    async def _close_client(self) -> None:
        if self._client is not None:
            await self._client.close()
        elif self._http is not None:
            await self._http.aclose()

    async def _complete(self, **kwargs: object) -> object:
        """使用本实例独占客户端发起单次 LiteLLM 补全调用，禁用底层重试与环境代理。"""
        if self._client is None and self._native_handler is None:
            endpoint = _openai_endpoint(self._settings)
            if endpoint is not None and not self._responses_developer_prefix:
                http = httpx.AsyncClient(
                    trust_env=False,
                    proxy=self._settings.proxy,
                    event_hooks={"request": [self._remove_implicit_account_headers]},
                )
                try:
                    self._client = AsyncOpenAI(
                        api_key=self._effective_api_key(),
                        base_url=endpoint,
                        organization="",
                        project="",
                        max_retries=0,
                        http_client=http,
                    )
                except Exception:
                    await http.aclose()
                    raise
            else:
                transport_module = import_module("litellm.llms.custom_httpx.http_handler")
                create_handler = cast(
                    Callable[..., object], transport_module.__dict__["AsyncHTTPHandler"]
                )
                hooks = (
                    {"request": [self._remove_implicit_account_headers]}
                    if self._responses_developer_prefix
                    else None
                )
                handler = create_handler(
                    event_hooks=hooks,
                    transport=httpx.AsyncHTTPTransport(
                        proxy=self._settings.proxy, retries=0, trust_env=False
                    ),
                )
                self._native_handler = handler
                self._http = cast(httpx.AsyncClient, getattr(handler, "client"))  # noqa: B009
        if self._responses_developer_prefix:
            from purrcept_engine.infrastructure.models.responses_prefix import complete_with_prefix

            return await complete_with_prefix(self._native_handler, **kwargs)
        module = import_module("litellm")
        function = cast(Callable[..., Awaitable[object]], module.__dict__["acompletion"])
        client = self._client if self._client is not None else self._native_handler
        if self._allowed_openai_params:
            kwargs.setdefault("allowed_openai_params", list(self._allowed_openai_params))
        return await function(client=client, **kwargs)

    async def _remove_implicit_account_headers(self, request: httpx.Request) -> None:
        """移除可能从环境变量继承的 OpenAI 组织与项目请求头。"""
        request.headers.pop("OpenAI-Organization", None)
        request.headers.pop("OpenAI-Project", None)


class DecisionResource:
    """专用判断模型（LiteLLM Decisions API）的独占传输资源。

    支持 LiteLLM 注册表中的全部判断服务商，包括 JEV（``eu_jev/...``）、OpenAI 兼容
    判断网关（``openai/...`` + ``api_base``）、本地推理服务（``hosted_vllm/``、``ollama/``、
    ``lm_studio/``）、``typesafe/`` 与 ``openrouter/``。
    """

    def __init__(self, settings: ModelConnection) -> None:
        provider, sep, upstream = settings.model.partition("/")
        if not sep or not provider.strip() or not upstream.strip():
            raise ConfigError(
                "专用判断模型必须使用 '<provider>/<model>' 格式"
                f"（例如 eu_jev/...、openai/...、typesafe/...），当前为：{settings.model!r}"
            )
        api_key = _resolve_decision_api_key(settings, provider)
        # 若 litellm 已加载或遇到未知前缀，立即查询 LiteLLM 实际注册表校验；
        # 已知有效前缀在未加载 litellm 时保持延迟导入，首次 decide() 再动态复核。
        self._validated_model: str | None = None
        if "litellm" in sys.modules or provider not in _KNOWN_DECISION_PROVIDERS:
            _validate_decision_provider(settings.model, api_base=settings.api_base, api_key=api_key)
            self._validated_model = settings.model

        self._settings = settings
        self._api_key = api_key
        self._handler: DecisionHttp | None = None
        self._http: httpx.AsyncClient | None = None
        self._backend: LiteLLMDecisionBackend | None = None
        self._close_task: asyncio.Task[None] | None = None

    @classmethod
    def create(cls, settings: ModelConnection) -> DecisionResource:
        """根据模型配置创建专用判断资源（延迟导入 SDK，不建立网络连接）。"""
        return cls(settings)

    @property
    def backend(self) -> DecisionResource:
        """返回供 Core 调用的专用判断后端边界。"""
        return self

    async def decide(self, request: DecisionRequest, *, model: str) -> DecisionResponse:
        """发起一次专用判断请求；首次调用时校验服务商注册表并创建实例 HTTP 客户端。"""
        if self._close_task is not None:
            raise ModelRequestError("判断模型资源已开始关闭", provider="engine")
        if self._validated_model != model:
            _validate_decision_provider(
                model, api_base=self._settings.api_base, api_key=self._api_key
            )
            self._validated_model = model
        if self._backend is None:
            from purrcept_litellm import LiteLLMDecisionBackend

            self._http = httpx.AsyncClient(
                trust_env=False,
                transport=httpx.AsyncHTTPTransport(
                    proxy=self._settings.proxy, retries=0, trust_env=False
                ),
            )
            self._handler = DecisionHttp(self._http)
            self._backend = LiteLLMDecisionBackend(
                api_key=self._api_key,
                api_base=self._settings.api_base,
                default_options={"num_retries": 0, "max_retries": 0},
                decision=self._decide,
            )
        return await self._backend.decide(request, model=model)

    async def close(self) -> None:
        """关闭本实例持有的 HTTP 连接池；并发或重复调用共享同一次关闭任务。"""
        if self._close_task is None:
            self._close_task = asyncio.create_task(self._close_http(), name="decision-close")
        await asyncio.shield(self._close_task)

    async def _close_http(self) -> None:
        if self._http is not None:
            await self._http.aclose()

    async def _decide(self, **kwargs: object) -> object:
        assert self._handler is not None
        return await send_decision(self._handler, kwargs)
