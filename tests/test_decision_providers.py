"""验证专用判断模型（JEV、OpenAI 兼容网关、本地服务及注册表校验）的端到端传输与错误处理。"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import types
from dataclasses import dataclass, field
from importlib.util import find_spec
from pathlib import Path
from typing import cast

import httpx
import pytest
from purrcept_core.models import (
    ChoiceAnswer,
    ChoiceOption,
    ChoiceQuestion,
    DecisionRefusal,
    DecisionRequest,
    ModelRequestError,
    PredicateAnswer,
    PredicateQuestion,
    TextBlock,
)
from pydantic import SecretStr

from purrcept_engine.errors import ConfigError
from purrcept_engine.infrastructure.models.clients import DecisionResource
from purrcept_engine.infrastructure.models.decision_transport import DecisionHttp, send_decision


@dataclass(frozen=True)
class _Conn:
    model: str
    api_base: str | None = None
    api_key: SecretStr = field(default_factory=lambda: SecretStr(""))
    proxy: str | None = None


def _sample_request() -> DecisionRequest:
    return DecisionRequest(
        (TextBlock("source=qq; text=hello"),),
        (
            PredicateQuestion("attend", "Should this input receive attention?"),
            ChoiceQuestion(
                "route",
                "Choose a route.",
                (ChoiceOption("foreground", "Engage."), ChoiceOption("observe", "Record.")),
            ),
            PredicateQuestion("restricted", "Evaluate restricted evidence."),
        ),
    )


def _install_mock_transport(
    monkeypatch: pytest.MonkeyPatch,
    handler: httpx.MockTransport,
) -> None:
    def select(client: httpx.AsyncClient, url: httpx.URL) -> httpx.MockTransport:
        del client, url
        return handler

    class _MockAsyncTransport(httpx.MockTransport):
        def __init__(self, *args: object, **kwargs: object) -> None:
            del args, kwargs
            super().__init__(handler.handle_async_request)

    monkeypatch.setattr(httpx.AsyncClient, "_transport_for_url", select)
    monkeypatch.setattr(httpx, "AsyncHTTPTransport", _MockAsyncTransport)


@pytest.mark.parametrize(
    ("model", "api_base", "api_key", "expected_url", "expected_auth"),
    [
        (
            "eu_jev/jev-1.0",
            None,
            "eu-jev-secret",
            "https://eu-jev.com/v1/systemone",
            "Bearer eu-jev-secret",
        ),
        (
            "eu_jev/jev-1.0",
            "http://127.0.0.1:8080",
            "",
            "http://127.0.0.1:8080/v1/systemone",
            "Bearer local-no-auth",
        ),
        (
            "hosted_vllm/jev-7b",
            "http://127.0.0.1:8000",
            "",
            "http://127.0.0.1:8000/v1/systemone",
            None,
        ),
        (
            "ollama/jev",
            None,
            "",
            "http://localhost:11434/v1/systemone",
            None,
        ),
        (
            "lm_studio/jev",
            "http://127.0.0.1:1234",
            "",
            "http://127.0.0.1:1234/v1/systemone",
            None,
        ),
    ],
)
async def test_jev_and_local_systemone_decision_providers_work(
    monkeypatch: pytest.MonkeyPatch,
    model: str,
    api_base: str | None,
    api_key: str,
    expected_url: str,
    expected_auth: str | None,
) -> None:
    """eu_jev 与本地免密 SystemOne 判断服务商可直接发送请求且不泄露环境变量凭据。"""
    monkeypatch.setenv("EU_JEV_API_KEY", "ambient-eu-key")
    monkeypatch.setenv("OLLAMA_API_KEY", "ambient-ollama-key")
    monkeypatch.setenv("HOSTED_VLLM_API_KEY", "ambient-vllm-key")
    monkeypatch.setenv("LM_STUDIO_API_KEY", "ambient-lm-key")

    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            200,
            json={
                "model": model.split("/", 1)[1],
                "usage": {"input_tokens": 16, "output_tokens": 3},
                "answers": {
                    "attend": {"type": "noul", "noul": 0.85},
                    "route": {
                        "type": "choice",
                        "choice": "foreground",
                        "confidence": 0.9,
                        "probabilities": {"foreground": 0.9, "observe": 0.1},
                    },
                },
            },
            request=request,
        )

    _install_mock_transport(monkeypatch, httpx.MockTransport(respond))
    resource = DecisionResource.create(
        _Conn(model=model, api_base=api_base, api_key=SecretStr(api_key))
    )
    try:
        response = await resource.backend.decide(_sample_request(), model=model)
    finally:
        await resource.close()

    assert len(requests) == 1
    assert str(requests[0].url) == expected_url
    assert requests[0].headers.get("authorization") == expected_auth
    body = cast(dict[str, object], json.loads(requests[0].content))
    assert body["model"] == model.split("/", 1)[1]
    assert isinstance(response.answer("attend"), PredicateAnswer)
    assert isinstance(response.answer("route"), ChoiceAnswer)
    assert isinstance(response.answer("restricted"), DecisionRefusal)


async def test_openai_compatible_local_decision_gateway_works_without_api_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """openai/ 前缀配合本机 api_base 与空 api_key 可走 /v1/decisions 且不回退到环境变量。"""
    monkeypatch.setenv("OPENAI_API_KEY", "ambient-openai-key")
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            200,
            json={
                "model": "jev-local",
                "answers": [
                    {"type": "predicate", "name": "attend", "probability": 0.8},
                    {
                        "type": "choice",
                        "name": "route",
                        "choice": "foreground",
                        "confidence": 0.9,
                        "probabilities": [
                            {"value": "foreground", "probability": 0.9},
                            {"value": "observe", "probability": 0.1},
                        ],
                    },
                    {"type": "refusal", "name": "restricted"},
                ],
                "usage": {"input_tokens": 12, "output_tokens": 2, "total_tokens": 14},
            },
            request=request,
        )

    _install_mock_transport(monkeypatch, httpx.MockTransport(respond))
    resource = DecisionResource.create(
        _Conn(model="openai/jev-local", api_base="http://127.0.0.1:8000/v1", api_key=SecretStr(""))
    )
    try:
        response = await resource.backend.decide(_sample_request(), model="openai/jev-local")
    finally:
        await resource.close()

    assert len(requests) == 1
    assert str(requests[0].url) == "http://127.0.0.1:8000/v1/decisions"
    assert requests[0].headers["authorization"] == "Bearer local-no-auth"
    assert isinstance(response.answer("attend"), PredicateAnswer)
    assert isinstance(response.answer("route"), ChoiceAnswer)
    assert isinstance(response.answer("restricted"), DecisionRefusal)


@pytest.mark.parametrize(
    ("model", "api_base", "api_key"),
    [
        ("jev-1.0", None, "explicit-key"),
        ("anthropic/claude-3-5-sonnet", None, "explicit-key"),
        ("deepseek/deepseek-chat", None, "explicit-key"),
        ("eu_jev/jev-1.0", None, ""),
        ("openai/jev-remote", "https://remote.invalid/v1", ""),
    ],
)
def test_decision_resource_rejects_invalid_provider_or_missing_remote_key(
    model: str, api_base: str | None, api_key: str
) -> None:
    """缺少前缀、不支持 Decisions API 的服务商或远程空凭据均在构造期报 ConfigError。"""
    with pytest.raises(ConfigError):
        DecisionResource.create(_Conn(model=model, api_base=api_base, api_key=SecretStr(api_key)))


@pytest.mark.parametrize(
    ("model", "api_base", "api_key"),
    [
        ("eu_jev/jev-1.0", None, "synthetic-key"),
        ("openai/jev-local", "http://127.0.0.1:8000/v1", ""),
    ],
)
def test_jev_and_openai_decision_construction_keeps_litellm_lazy(
    model: str, api_base: str | None, api_key: str
) -> None:
    """已知有效判断服务商构造与关闭时不提前导入 litellm。"""
    script = """
import asyncio, sys
from pydantic import SecretStr
from purrcept_engine.infrastructure.models.clients import DecisionResource

class Conn:
    def __init__(self, model, api_base, api_key):
        self.model = model
        self.api_base = api_base or None
        self.api_key = SecretStr(api_key)
        self.proxy = None

assert 'litellm' not in sys.modules
resource = DecisionResource.create(Conn(sys.argv[1], sys.argv[2], sys.argv[3]))
asyncio.run(resource.close())
assert 'litellm' not in sys.modules
"""
    dep = find_spec("litellm")
    assert dep is not None and dep.origin is not None
    inherited = ("SYSTEMROOT", "WINDIR", "TEMP", "TMP", "APPDATA", "LOCALAPPDATA")
    env = {name: os.environ[name] for name in inherited if name in os.environ}
    env.update(
        LITELLM_LOCAL_MODEL_COST_MAP="True",
        PYTHONIOENCODING="utf-8",
        PYTHONPATH=os.pathsep.join(
            (
                str(Path(dep.origin).resolve().parent.parent),
                str(Path(__file__).resolve().parent.parent / "src"),
            )
        ),
    )
    result = subprocess.run(
        [sys.executable, "-c", script, model, api_base or "", api_key],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr


async def test_send_decision_reports_actionable_error_when_litellm_hook_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """当 LiteLLM 内部接缝变更缺失时抛出明确的 ModelRequestError，而非裸 KeyError。"""
    import purrcept_engine.infrastructure.models.decision_transport as transport

    def empty_module(name: str) -> types.ModuleType:
        return types.ModuleType(name)

    monkeypatch.setattr(transport, "import_module", empty_module)
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda req: httpx.Response(200))
    ) as client:
        with pytest.raises(ModelRequestError, match="缺少内部接口"):
            await send_decision(DecisionHttp(client), {"model": "eu_jev/jev-1.0"})
