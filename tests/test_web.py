"""本机HTTP来源、有限路由、真后台管理接口与真实监听生命周期测试。"""

from __future__ import annotations

import asyncio
import hashlib
import signal
import time
import tomllib
from pathlib import Path
from typing import cast

import httpx
import pytest

from purrcept_engine.app import cli
from purrcept_engine.app.admin_config import (
    PluginPayload,
    VisualSave,
    read_config_view,
    save_config_file,
)
from purrcept_engine.app.admin_notebooks import list_notebooks_sync
from purrcept_engine.app.config import DecisionModelSettings, GenerationModelSettings, load_config
from purrcept_engine.app.host import EngineHost
from purrcept_engine.app.panel import ControlRequest
from purrcept_engine.app.web import WebServer, create_app
from purrcept_engine.domain.controls.models import ControlRecord
from purrcept_engine.plugin_system.panels import PairingOperation, PreviewFrame
from purrcept_engine.values import JsonObject, encode_json


class Host:
    """只证明HTTP接缝，真实业务去重与副作用另由test_panel的Host/Store验证。"""

    def __init__(self) -> None:
        self.requests: list[ControlRequest] = []
        self.chats: list[tuple[str, str]] = []

    def query_health(self) -> JsonObject:
        return {
            "instance_id": "current",
            "phase": "starting",
            "can_process": False,
            "startup_stage": "sqlite",
            "components": [],
        }

    async def phone_pairing(
        self,
        target: str,
        *,
        operation: PairingOperation = "read",
        expected_device_id: str | None = None,
    ) -> JsonObject:
        del target, operation, expected_device_id
        return {"status": "closed"}

    async def query_panel(self) -> JsonObject:
        return {"instance_id": "current", "phase": "running"}

    async def query_model_usage(self, *, since: float) -> JsonObject:
        return {"since": since}

    async def query_chat(self, *, limit: int = 40) -> JsonObject:
        return {
            "inputs": [
                {
                    "input_id": f"in-{idx}",
                    "adapter_id": "console",
                    "conversation_id": "web-admin",
                    "display_name": sender,
                    "text": text,
                    "occurred_at": "2026-11-15T12:00:00Z",
                    "received_at": "2026-11-15T12:00:00Z",
                    "stage": "processed",
                    "reason": None,
                    "turn_id": None,
                }
                for idx, (sender, text) in enumerate(self.chats[:limit])
            ],
            "actions": [
                {
                    "replies": [
                        {"channel": "qq", "state": "confirmed", "text": "群聊回复"},
                        {"channel": "phone", "state": "confirmed", "text": "手机回复"},
                        {"channel": "console", "state": "unknown", "text": "投递未确认"},
                        {"channel": "console", "state": "confirmed", "text": "网页回复"},
                    ]
                }
            ],
            "console_enabled": True,
            "character_name": "杰瑞喵",
            "foreground_busy": False,
            "can_process": True,
        }

    async def submit_chat(self, text: str, *, sender_name: str = "Web 管理员") -> JsonObject:
        self.chats.append((sender_name, text))
        return {"input_id": f"in-{len(self.chats)}", "duplicate": False}

    async def submit_control(self, request: ControlRequest) -> ControlRecord:
        self.requests.append(request)
        return ControlRecord(
            request.request_id,
            request.instance_id,
            encode_json({"operation": request.operation}).decode(),
            "admitted",
            time.time(),
            None,
            None,
            None,
            None,
            None,
        )

    async def query_control(self, request_id: str) -> JsonObject | None:
        return {"request_id": request_id, "state": "admitted"} if request_id == "one" else None

    async def query_reviews(self, before: str | None = None, *, kind: str = "action") -> JsonObject:
        del kind
        return {"items": [], "next_cursor": before}

    async def query_review(self, action_id: str) -> JsonObject | None:
        return {"action_id": action_id, "stimuli": []} if action_id == "one" else None

    async def query_review_media(self, action_id: str, media_id: str) -> tuple[bytes, str] | None:
        if action_id == "one" and media_id == "image":
            return b"original-image", "image/png"
        if action_id == "one" and media_id == "unsafe":
            return b"<script>untrusted</script>", "text/html"
        return None

    def query_preview(self, target: str) -> PreviewFrame | None:
        return PreviewFrame(b"cached-image", "image/jpeg", 1.0) if target == "computer" else None

    async def storage_stats(self) -> JsonObject:
        return {
            "db_bytes": 4096,
            "wal_bytes": 0,
            "logical_db_bytes": 4096,
            "freelist_pages": 0,
            "freelist_bytes": 0,
            "media_disk_bytes": 0,
            "media_count": 0,
            "pinned_media_count": 0,
            "debug_trace_bytes": 0,
            "journal_mode": "wal",
            "auto_vacuum": 2,
            "table_counts": {},
            "top_tables": [],
        }

    async def run_storage_maintenance(self, *, optimize: bool = False) -> JsonObject:
        del optimize
        return {
            "report": {"deleted_debug_traces": 0, "deleted_media_files": 0},
            "stats": await self.storage_stats(),
        }


@pytest.fixture(autouse=True)
def local_asgi_only(monkeypatch: pytest.MonkeyPatch) -> None:
    """在防外网夹具之上只允许明确传入的ASGI传输，不放行真实HTTP客户端。"""
    transports: dict[httpx.AsyncClient, httpx.ASGITransport] = {}

    def initialize(client: httpx.AsyncClient, **options: object) -> httpx.ASGITransport:
        transport = options.get("transport")
        assert isinstance(transport, httpx.ASGITransport)
        transports[client] = transport
        return transport

    def selected(client: httpx.AsyncClient, url: httpx.URL) -> httpx.ASGITransport:
        del url
        return transports[client]

    monkeypatch.setattr(httpx.AsyncClient, "_init_transport", initialize)
    monkeypatch.setattr(httpx.AsyncClient, "_transport_for_url", selected)


def command() -> dict[str, object]:
    return {
        "request_id": "one",
        "instance_id": "current",
        "target": "computer",
        "operation": "connect",
        "expected_revision": "1",
        "arguments": {},
    }


async def test_read_query_and_preview_have_finite_current_facts() -> None:
    host = Host()
    transport = httpx.ASGITransport(
        create_app(cast(EngineHost, host), port=8765, token="token"), client=("127.0.0.1", 123)
    )
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8765") as client:
        session = await client.get("/api/session")
        assert session.json() == {"token": "token", "instance_id": "current"}
        assert session.headers["cache-control"] == "no-store"
        assert (await client.get("/api/snapshot")).json()["phase"] == "running"
        assert (await client.get("/api/model-usage?period=all")).json() == {"since": 0.0}
        before = time.time()
        usage = await client.get("/api/model-usage?period=24h")
        assert before <= usage.json()["since"] + 86400 <= time.time()
        assert usage.headers["cache-control"] == "no-store"
        assert (await client.get("/api/model-usage?period=invalid")).status_code == 400
        image = await client.get("/api/preview/computer")
        assert image.content == b"cached-image" and image.headers["x-captured-at"] == "1.0"
        assert (
            await client.get(
                "/api/preview/computer", headers={"If-None-Match": image.headers["etag"]}
            )
        ).status_code == 304
        assert (await client.get("/api/preview/missing")).status_code == 204
        assert (await client.get("/api/controls/missing")).status_code == 404
        assert (await client.get("/api/reviews?before=older")).json()["next_cursor"] == "older"
        assert (await client.get("/api/reviews/one")).json()["action_id"] == "one"
        assert (await client.get("/api/reviews/missing")).status_code == 404
        assert (await client.get("/api/reviews/one/media/image")).content == b"original-image"
        assert (await client.get("/api/reviews/one/media/missing")).status_code == 404
        unsafe = await client.get("/api/reviews/one/media/unsafe")
        assert unsafe.headers["content-type"] == "application/octet-stream"
        assert unsafe.headers["content-disposition"].startswith("attachment")
        assert host.requests == []


@pytest.mark.parametrize(
    "headers,remote",
    [
        ({"Host": "evil.invalid:8765"}, "127.0.0.1"),
        ({"Host": "127.0.0.1:8766"}, "127.0.0.1"),
        ({"Origin": "http://evil.invalid"}, "127.0.0.1"),
        ({"Sec-Fetch-Site": "cross-site"}, "127.0.0.1"),
        ({"X-Forwarded-For": "127.0.0.1"}, "192.0.2.1"),
    ],
)
async def test_read_and_write_reject_wrong_host_origin_or_real_client(
    headers: dict[str, str], remote: str
) -> None:
    host = Host()
    transport = httpx.ASGITransport(
        create_app(cast(EngineHost, host), port=8765, token="token"), client=(remote, 123)
    )
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8765") as client:
        assert (await client.get("/api/session", headers=headers)).status_code == 403
        assert (await client.get("/api/model-usage", headers=headers)).status_code == 403
        assert (
            await client.post(
                "/api/controls", json=command(), headers=headers | {"X-Purrcept-Token": "token"}
            )
        ).status_code == 403
        assert host.requests == []


async def test_write_needs_token_and_closed_shape_and_blocks_raw_python_exec() -> None:
    host = Host()
    transport = httpx.ASGITransport(
        create_app(cast(EngineHost, host), port=8765, token="token"), client=("127.0.0.1", 123)
    )
    headers = {"X-Purrcept-Token": "token", "Origin": "http://127.0.0.1:8765"}
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8765") as client:
        assert (await client.post("/api/controls", json=command())).status_code == 403
        assert (await client.post("/api/chat", json={"text": "hi"})).status_code == 403
        assert (
            await client.post(
                "/api/controls", json=command() | {"source": "return 1"}, headers=headers
            )
        ).status_code == 400
        assert (
            await client.post(
                "/api/controls", content=b'{"request_id":"one","request_id":"two"}', headers=headers
            )
        ).status_code == 400
        assert (
            await client.post("/api/controls", content=b"x" * 16385, headers=headers)
        ).status_code == 413
        assert (
            await client.post("/api/execute", json={"source": "return 1"}, headers=headers)
        ).status_code == 404

        assert (
            await client.post("/api/chat", json={"text": "   "}, headers=headers)
        ).status_code == 400
        chat_post = await client.post(
            "/api/chat", json={"text": "你好，杰瑞喵！", "sender_name": "拾风"}, headers=headers
        )
        assert chat_post.status_code == 202 and chat_post.json()["input_id"] == "in-1"
        chat_get = await client.get("/api/chat")
        assert chat_get.status_code == 200
        assert chat_get.json()["inputs"][0]["text"] == "你好，杰瑞喵！"
        assert chat_get.json()["actions"][0]["replies"] == [
            {"channel": "console", "state": "confirmed", "text": "网页回复"}
        ]

        response = await client.post("/api/controls", json=command(), headers=headers)
        assert response.status_code == 202 and response.json()["state"] == "admitted"
        assert len(host.requests) == 1
        assert (await client.get("/api/controls/one")).json()["state"] == "admitted"


def test_notebook_list_only_previews_paths_accepted_by_resolver(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """模拟解析目录项时得到根外目标；预览列表与正文详情共用解析后的路径。"""
    config = tmp_path / "purrcept.toml"
    config.write_text("", encoding="utf-8")
    root = tmp_path / "notes"
    root.mkdir()
    local = root / "local.md"
    local.write_text("# local", encoding="utf-8")
    alias = root / "alias.md"
    alias.write_text("# alias", encoding="utf-8")
    outside = tmp_path / "outside.md"
    outside.write_text("# outside", encoding="utf-8")
    resolve = Path.resolve

    def resolve_entry(path: Path, strict: bool = False) -> Path:
        return outside if path == alias else resolve(path, strict)

    monkeypatch.setattr(Path, "resolve", resolve_entry)
    listed = list_notebooks_sync(config)
    assert "local.md" in str(listed) and "alias.md" not in str(listed)


@pytest.mark.parametrize("endpoint", ["https://api.openai.com/v1", "https://gateway.invalid/v1"])
def test_switch_model_provider_uses_new_credential_and_preserves_custom_gateway(
    tmp_path: Path, endpoint: str
) -> None:
    """已保存的旧表单也能从 OpenAI 切到 Gemini；自建网关仍按显式配置使用。"""
    config = tmp_path / "purrcept.toml"
    config.write_text(
        f'[models.main]\nmodel="openai/model"\napi_base="{endpoint}"\napi_key="old"\n'
        '[subject]\nforeground="main"\n',
        encoding="utf-8",
    )
    payload = VisualSave.model_validate(
        {
            "mode": "visual",
            "revision": hashlib.sha256(config.read_bytes()).hexdigest(),
            "general": {"data_dir": "data", "web_port": 8765},
            "subject": {"foreground": "main"},
            "models": [
                {"name": "main", "model": "gemini/model", "api_base": endpoint, "api_key": "new"}
            ],
        }
    )
    save_config_file(config, payload, owner_data_dir=None)
    model = load_config(config).models["main"]
    assert model.api_base == (None if "api.openai.com" in endpoint else endpoint)
    assert model.api_key.get_secret_value() == "new"


@pytest.mark.parametrize("kind", ["generation", "decision"])
def test_visual_save_preserves_reasoning_effort_for_generation(tmp_path: Path, kind: str) -> None:
    """普通表单保存保留 TOML 中的强度，转换为专用判断时清理生成参数。"""
    config = tmp_path / "purrcept.toml"
    config.write_text(
        '[models.main]\nmodel="openai/main"\napi_key="synthetic"\n'
        '[models.gate]\nmodel="openai/gate"\napi_key="synthetic"\nreasoning_effort="high"\n'
        '[subject]\nforeground="main"\n',
        encoding="utf-8",
    )
    payload = VisualSave.model_validate(
        {
            "mode": "visual",
            "revision": hashlib.sha256(config.read_bytes()).hexdigest(),
            "general": {"data_dir": "data", "web_port": 8765},
            "subject": {"foreground": "main", "attention": "gate" if kind == "decision" else ""},
            "models": [
                {"name": "main", "model": "openai/main"},
                {
                    "name": "gate",
                    "kind": kind,
                    "model": "openai/gate" if kind == "generation" else "typesafe/gate",
                    "api_key": "synthetic",
                },
            ],
        }
    )
    save_config_file(config, payload, owner_data_dir=None)
    gate = load_config(config).models["gate"]
    if kind == "generation":
        assert isinstance(gate, GenerationModelSettings)
        assert gate.reasoning_effort == "high"
    else:
        assert isinstance(gate, DecisionModelSettings)
        assert "reasoning_effort" not in config.read_text(encoding="utf-8")


@pytest.mark.parametrize(
    "change", ["general", "edit", "clear", "reorder_add", "delete", "delete_all"]
)
@pytest.mark.parametrize("following_section", [False, True])
def test_visual_save_preserves_plugin_comments(
    tmp_path: Path, change: str, following_section: bool
) -> None:
    config = tmp_path / "purrcept.toml"
    commented_plugin = '# [[plugins]]\n# instance_id = "disabled"\n# entry = "notebook"'
    original = (
        '[models.main]\nmodel = "openai/model"\napi_key = "synthetic-model-key"\n'
        '\n[[plugins]] # first header\ninstance_id = "first"\nentry = "notebook"\n'
        'enabled = true # toggle\nconfig = {label = "old", remove = true} # inline config\n'
        "\n# between plugins\n"
        '\n[[plugins]] # second header\ninstance_id = "second"\nentry = "notebook"\n'
        '[plugins.config]\n# config note\nlabel = "old" # label\n'
        "flags.inner = true # dotted key\nitems = [\n    1, # array item\n] # array field\n"
        "[plugins.config.options]\ncount = 1 # count\nremove = true # removed key\n"
        f"\n{commented_plugin}"
    )
    if following_section:
        original += "\n\n[context]\nsummary_trigger = 0.8"
    config.write_bytes(original.encode())
    view = read_config_view(config)
    plugin_views = view["plugins"]
    assert isinstance(plugin_views, list)
    first, second = [PluginPayload.model_validate(item) for item in plugin_views]
    plugins = [first, second]
    if change == "edit":
        plugins = [
            first.model_copy(
                update={"enabled": False, "config": {"label": "new", "options": {"count": 2}}}
            ),
            second.model_copy(
                update={
                    "config": {
                        "label": "new",
                        "flags": {},
                        "items": [2],
                        "options": {"count": 2, "extra": True},
                    }
                }
            ),
        ]
    elif change == "clear":
        plugins = [first, second.model_copy(update={"config": {}})]
    elif change == "reorder_add":
        plugins = [second, first, PluginPayload(instance_id="added", entry="notebook")]
    elif change == "delete":
        plugins = [first.model_copy(update={"entry": "qq", "enabled": False, "config": {}})]
    elif change == "delete_all":
        plugins = []

    payload = VisualSave.model_validate(
        {
            "mode": "visual",
            "revision": view["revision"],
            "general": {"data_dir": "data", "web_port": 8765, "log_level": "DEBUG"},
            "subject": {"foreground": "main", "character": {"name": "杰瑞喵"}},
            "models": [{"name": "main", "model": "openai/updated"}],
            "plugins": plugins,
        }
    )
    saved = save_config_file(config, payload, owner_data_dir=None)
    backup_name = saved["backup_name"]
    assert isinstance(backup_name, str)
    assert (tmp_path / "data" / "config-backups" / backup_name).read_bytes() == original.encode()

    written = config.read_text(encoding="utf-8")
    parsed = tomllib.loads(written)
    updated = load_config(config)
    assert [(item.instance_id, item.entry, item.enabled) for item in updated.plugins] == [
        (item.instance_id, item.entry, item.enabled) for item in plugins
    ]
    assert parsed["models"]["main"]["model"] == "openai/updated"
    assert parsed["subject"]["character"]["name"] == "杰瑞喵"
    for comment in (
        "# first header",
        "# second header",
        "# between plugins",
        "# config note",
        "# array item",
        "# dotted key",
    ):
        assert written.count(comment) == 1
    assert written.count(commented_plugin) == 1
    if plugins:
        assert written.rindex("\n[[plugins]]") < written.index(commented_plugin)
        assert [item.get("config", {}) for item in parsed["plugins"]] == [
            item.config for item in plugins
        ]
    if following_section:
        assert parsed["context"]["summary_trigger"] == 0.8
    if change == "general":
        assert (
            'enabled = true # toggle\nconfig = {label = "old", remove = true} # inline config'
            in written
        )
        assert 'label = "old" # label' in written and "count = 1 # count" in written
    elif change == "edit":
        assert "enabled = false # toggle" in written
        assert "} # inline config" in written
        assert 'label = "new" # label' in written and "count = 2 # count" in written
        assert "items = [2] # array field" in written and "# removed key" in written
    elif change == "clear":
        assert "[plugins.config]\n" in written and "[plugins.config.options]" not in written
    elif change == "delete":
        assert '[[plugins]] # first header\ninstance_id = "first"\nentry = "qq"' in written
        assert "config = {" in written and "} # inline config" in written
    elif change == "delete_all":
        assert "plugins" not in parsed

    save_config_file(
        config, payload.model_copy(update={"revision": saved["revision"]}), owner_data_dir=None
    )
    assert config.read_text(encoding="utf-8") == written


@pytest.mark.parametrize("clear_api_base", [False, True])
async def test_true_admin_config_notebooks_and_studio_endpoints(
    tmp_path: Path, clear_api_base: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    template = Path(cli.__file__).with_name("default.toml")
    config_path = tmp_path / "purrcept.toml"
    raw_text = template.read_text(encoding="utf-8").replace(
        '\napi_key = ""',
        '\napi_key = "${PURRCEPT_TEST_KEY:-synthetic-fallback}"\nproxy = "${PURRCEPT_TEST_PROXY}"',
        1,
    )
    monkeypatch.setenv("PURRCEPT_TEST_PROXY", "http://127.0.0.1:9080")
    raw_text += (
        '\n[[plugins]]\ninstance_id = "social"\nentry = "qq"\n'
        'config = {access_token = "synthetic-qq-secret"}\n'
        '\n[[plugins]]\ninstance_id = "notes2"\nentry = "notebook"\n'
        '[plugins.config.embedding]\napi_key = "synthetic-embedding-secret"\n'
    )
    config_path.write_text(raw_text, encoding="utf-8")
    data_dir = (tmp_path / ".purrcept-engine").resolve()
    data_dir.mkdir(parents=True, exist_ok=True)

    host = Host()
    transport = httpx.ASGITransport(
        create_app(
            cast(EngineHost, host),
            port=8765,
            token="token",
            config_path=config_path,
            owner_data_dir=data_dir,
        ),
        client=("127.0.0.1", 123),
    )
    headers = {"X-Purrcept-Token": "token", "Origin": "http://127.0.0.1:8765"}
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8765") as client:
        cfg_resp = await client.get("/api/config")
        assert cfg_resp.status_code == 200
        cfg = cfg_resp.json()
        assert cfg["available"] is True
        assert cfg["validation_error"] is None
        for secret in ("synthetic-fallback", "synthetic-qq-secret", "synthetic-embedding-secret"):
            assert secret not in cfg_resp.text
        assert "********" in cfg["raw_toml"]
        raw_save = await client.post(
            "/api/config",
            headers=headers,
            json={"mode": "raw", "revision": cfg["revision"], "raw_toml": cfg["raw_toml"]},
        )
        assert raw_save.status_code == 200
        cfg = raw_save.json()

        visual_save = await client.post(
            "/api/config",
            headers=headers,
            json={
                "mode": "visual",
                "revision": cfg["revision"],
                "general": {
                    "data_dir": ".purrcept-engine",
                    "console": True,
                    "web_enabled": True,
                    "web_port": 8765,
                    "log_level": "DEBUG",
                },
                "subject": {
                    **cfg["subject"],
                    "character": {
                        **cfg["subject"]["character"],
                        "name": "杰瑞喵",
                    },
                },
                "models": [
                    {
                        "name": m["name"],
                        "kind": m["kind"],
                        "model": m["model"],
                        "api_base": "" if clear_api_base else m["api_base"],
                        "api_key": "",
                        "keep_existing_key": True,
                        "context_window": m["context_window"],
                        "max_output_tokens": m["max_output_tokens"],
                        "input_limit": m["input_limit"],
                    }
                    for m in cfg["models"]
                ],
                "plugins": [
                    *reversed(cfg["plugins"]),
                    {
                        "instance_id": "notebook",
                        "entry": "notebook",
                        "enabled": True,
                        "config": {"notebook_dir": "notes"},
                    },
                ],
            },
        )
        assert visual_save.status_code == 200 and visual_save.json()["saved"] is True
        disk_after = config_path.read_text(encoding="utf-8")
        assert "${PURRCEPT_TEST_KEY:-synthetic-fallback}" in disk_after
        assert "${PURRCEPT_TEST_PROXY}" in disk_after
        assert "synthetic-qq-secret" in disk_after and "synthetic-embedding-secret" in disk_after
        assert 'name = "杰瑞喵"' in disk_after
        assert 'level = "DEBUG"' in disk_after
        if clear_api_base:
            saved_config = await client.get("/api/config")
            assert all(model["api_base"] == "" for model in saved_config.json()["models"])

        note_save = await client.post(
            "/api/notebooks/file",
            headers=headers,
            json={
                "instance": "notebook",
                "path": "journal/2026-11-15.md",
                "content": "# 今日随笔\n今天完成了真后台重构！\n",
                "revision": "missing",
            },
        )
        assert note_save.status_code == 200
        note_rev = note_save.json()["revision"]
        duplicate = await client.post(
            "/api/notebooks/file",
            headers=headers,
            json={
                "instance": "notebook",
                "path": "journal/2026-11-15.md",
                "content": "另一篇随笔",
                "revision": "missing",
            },
        )
        assert duplicate.status_code == 409

        nb_list = await client.get("/api/notebooks")
        assert nb_list.status_code == 200
        listed = next(
            item for item in nb_list.json()["instances"] if item["instance_id"] == "notebook"
        )
        assert listed["files"][0]["path"] == "journal/2026-11-15.md"

        note_read = await client.get(
            "/api/notebooks/file?instance=notebook&path=journal/2026-11-15.md"
        )
        assert note_read.status_code == 200 and note_read.json()["revision"] == note_rev

        traversal = await client.get("/api/notebooks/file?instance=notebook&path=../purrcept.toml")
        assert traversal.status_code == 400

        studio_prof = await client.get("/api/studio/profile")
        assert studio_prof.status_code == 200 and studio_prof.json()["revision"] == "missing"
        studio_save = await client.post(
            "/api/studio/profile",
            headers=headers,
            json={
                "revision": "missing",
                "profile": {
                    "version": 1,
                    "enabled": True,
                    "pitch_semitones": 1.5,
                    "highpass_hz": 80.0,
                    "low_db": 0.0,
                    "mid_db": 1.0,
                    "mid_hz": 1800.0,
                    "mid_q": 0.8,
                    "high_db": 0.5,
                    "gain_db": 0.0,
                    "limiter": True,
                },
            },
        )
        assert studio_save.status_code == 200
        assert (tmp_path / ".purrcept-engine" / "voice-profile.json").is_file()


async def test_real_loopback_listener_keeps_signal_owner_and_closes_port() -> None:
    before = signal.getsignal(signal.SIGINT)
    server = WebServer(cast(EngineHost, Host()), port=0)
    await server.start()
    try:
        assert signal.getsignal(signal.SIGINT) == before
        assert server.url.startswith("http://127.0.0.1:")
        reader, writer = await asyncio.open_connection("127.0.0.1", server.port)
        try:
            writer.write(
                (
                    "GET /api/snapshot HTTP/1.1\r\n"
                    f"Host: 127.0.0.1:{server.port}\r\nConnection: close\r\n\r\n"
                ).encode()
            )
            await writer.drain()
            result = await asyncio.wait_for(reader.read(), 5)
            assert result.startswith(b"HTTP/1.1 200") and b'"phase":"running"' in result
        finally:
            writer.close()
            await writer.wait_closed()
    finally:
        await asyncio.wait_for(server.close(), 5)
    with pytest.raises(OSError):
        await asyncio.open_connection("127.0.0.1", server.port)
    assert signal.getsignal(signal.SIGINT) == before


async def test_v2_config_storage_maintenance_and_notebook_rename_delete_endpoints(
    tmp_path: Path,
) -> None:
    """验证 v2 配置视图、存储维护接口与笔记删除/重命名及路径越界防护。"""
    template = Path(cli.__file__).with_name("default.toml")
    config_path = tmp_path / "purrcept.toml"
    raw_text = (
        template.read_text(encoding="utf-8")
        + '\n[[plugins]]\ninstance_id = "notebook"\nentry = "notebook"\n'
        'config = {notebook_dir = "notes"}\n'
    )
    config_path.write_text(raw_text, encoding="utf-8")
    data_dir = (tmp_path / ".purrcept-engine").resolve()
    data_dir.mkdir(parents=True, exist_ok=True)

    host = Host()
    transport = httpx.ASGITransport(
        create_app(
            cast(EngineHost, host),
            port=8765,
            token="token",
            config_path=config_path,
            owner_data_dir=data_dir,
        ),
        client=("127.0.0.1", 123),
    )
    headers = {"X-Purrcept-Token": "token", "Origin": "http://127.0.0.1:8765"}
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8765") as client:
        # 1. GET /api/config 返回 v2 结构、10 项 storage、占位提示与全部 13 个内置插件
        cfg_resp = await client.get("/api/config")
        assert cfg_resp.status_code == 200
        cfg = cfg_resp.json()
        assert cfg["schema_version"] == 2
        assert "reflection" not in cfg["subject"]
        assert "behavior_review_enabled" not in cfg["subject"]
        assert set(cfg["storage"].keys()) == {
            "history_retention_days",
            "evidence_ttl_hours",
            "evidence_max_mb",
            "media_retention_days",
            "audio_retention_days",
            "media_max_mb",
            "debug_trace_max_count",
            "debug_trace_max_mb",
            "debug_trace_ttl_hours",
            "maintenance_interval_minutes",
        }
        assert isinstance(cfg["placeholder_warnings"], list)
        assert len(cfg["plugin_catalog"]) == 13
        assert "proxy" in cfg["models"][0] and "supports_contents" in cfg["models"][0]
        assert "reasoning_effort" in cfg["models"][0]

        # PUT /api/config 支持同步保存 storage 配置并保留注释
        put_resp = await client.put(
            "/api/config",
            headers=headers,
            json={
                "mode": "visual",
                "revision": cfg["revision"],
                "general": cfg["general"],
                "subject": cfg["subject"],
                "storage": {**cfg["storage"], "media_max_mb": 1024},
                "models": [
                    {
                        "name": m["name"],
                        "kind": m["kind"],
                        "model": m["model"],
                        "api_base": m["api_base"],
                        "proxy": m["proxy"],
                        "api_key": "",
                        "keep_existing_key": True,
                        "supports_contents": m["supports_contents"],
                        "context_window": m["context_window"],
                        "max_output_tokens": m["max_output_tokens"],
                        "input_limit": m["input_limit"],
                        "reasoning_effort": m["reasoning_effort"],
                    }
                    for m in cfg["models"]
                ],
                "plugins": cfg["plugins"],
            },
        )
        assert put_resp.status_code == 200 and put_resp.json()["storage"]["media_max_mb"] == 1024
        assert "media_max_mb = 1024" in config_path.read_text(encoding="utf-8")

        # 2. GET /api/storage/stats 与 POST /api/storage/clean 鉴权与响应
        stats_resp = await client.get("/api/storage/stats")
        assert stats_resp.status_code == 200 and stats_resp.json()["journal_mode"] == "wal"
        clean_unauth = await client.post("/api/storage/clean")
        assert clean_unauth.status_code == 403
        clean_resp = await client.post("/api/storage/clean", headers=headers)
        assert clean_resp.status_code == 200
        clean_body = clean_resp.json()
        assert "report" in clean_body and "stats" in clean_body

        # 3. GET /api/snapshot 不包含已删除的后台行为审查键
        snap = (await client.get("/api/snapshot")).json()
        for removed in (
            "behavior_review",
            "analysis",
            "supervision_observations",
            "storage_statistics",
            "sessions",
        ):
            assert removed not in snap

        # 4. Notebook 列表 total_files/truncated、重命名与删除及越界拒绝
        create = await client.post(
            "/api/notebooks/file",
            headers=headers,
            json={
                "instance": "notebook",
                "path": "journal/old-note.md",
                "content": "# 旧标题\n内容\n",
                "revision": "missing",
            },
        )
        assert create.status_code == 200
        nb_list = (await client.get("/api/notebooks")).json()
        inst = next(item for item in nb_list["instances"] if item["instance_id"] == "notebook")
        assert inst["total_files"] == 1 and inst["truncated"] is False

        bad_rename = await client.post(
            "/api/notebooks/rename",
            headers=headers,
            json={
                "instance": "notebook",
                "path": "journal/old-note.md",
                "new_path": "../escape.md",
            },
        )
        assert bad_rename.status_code in (400, 409)

        renamed = await client.post(
            "/api/notebooks/rename",
            headers=headers,
            json={
                "instance": "notebook",
                "path": "journal/old-note.md",
                "new_path": "journal/new-note.md",
            },
        )
        assert renamed.status_code == 200 and renamed.json()["path"] == "journal/new-note.md"
        assert not (tmp_path / "notes" / "journal" / "old-note.md").exists()
        assert (tmp_path / "notes" / "journal" / "new-note.md").is_file()

        del_unauth = await client.delete(
            "/api/notebooks/file?instance=notebook&path=journal/new-note.md"
        )
        assert del_unauth.status_code == 403
        deleted = await client.delete(
            "/api/notebooks/file?instance=notebook&path=journal/new-note.md",
            headers=headers,
        )
        assert deleted.status_code == 200 and deleted.json()["ok"] is True
        assert not (tmp_path / "notes" / "journal" / "new-note.md").exists()


def test_visual_save_preserves_implicit_limits_and_ephemeral_port(tmp_path: Path) -> None:
    """只修改调度参数时，动态端口、小窗口和局部重试配置都应保留。"""
    config = tmp_path / "purrcept.toml"
    config.write_text(
        '[models.main]\nmodel="openai/test"\napi_key="synthetic"\ncontext_window=8192\n'
        '[subject]\nforeground="main"\nattention_batch_seconds=0.0\n'
        "[subject.foreground_retry]\nattempts=3\n[web]\nport=0\n",
        encoding="utf-8",
    )
    view = read_config_view(config)
    subject = view["subject"]
    models = view["models"]
    assert isinstance(subject, dict) and isinstance(models, list) and isinstance(models[0], dict)
    assert models[0]["max_output_tokens"] == 8192 // 3
    assert subject["attention_batch_seconds"] == 0
    assert subject["foreground_retry"] == {
        "attempts": 3,
        "attempt_seconds": 240.0,
        "total_seconds": 420.0,
    }
    payload = VisualSave.model_validate(
        {
            "mode": "visual",
            "revision": view["revision"],
            "general": view["general"],
            "subject": {
                **subject,
                "attention_batch_size": 15,
                "foreground_turn": {"max_requests": 10, "total_seconds": 1200},
            },
            "models": [
                {
                    "name": "main",
                    "model": "openai/test",
                    "context_window": 8192,
                    "max_output_tokens": models[0]["max_output_tokens"],
                }
            ],
        }
    )
    save_config_file(config, payload, owner_data_dir=None)
    written = tomllib.loads(config.read_text(encoding="utf-8"))
    assert written["web"]["port"] == 0
    assert "max_output_tokens" not in written["models"]["main"]
    assert written["subject"]["foreground_retry"] == {"attempts": 3}
    assert written["subject"]["foreground_turn"] == {"max_requests": 10}
    assert written["subject"]["attention_batch_size"] == 15


def test_mascot_variant_persists_in_config_and_subjects(tmp_path: Path) -> None:
    """角色猫头变体默认回退 classic，可视化保存写入 purrcept.toml 后可稳定读回。"""
    from purrcept_engine.app.config import load_config

    config = tmp_path / "purrcept.toml"
    config.write_text(
        '[models.main]\nmodel = "openai/model"\napi_key = "synthetic"\n'
        '[subject]\nforeground = "main"\n[subject.character]\nname = "杰瑞喵"\n',
        encoding="utf-8",
    )
    view = read_config_view(config)
    subj = view["subject"]
    assert isinstance(subj, dict)
    char = subj["character"]
    assert isinstance(char, dict)
    assert char["mascot_variant"] == "classic"
    assert char["mascot_palette"] == "cobalt"
    payload = VisualSave.model_validate(
        {
            "mode": "visual",
            "revision": view["revision"],
            "general": view["general"],
            "subject": {
                "foreground": "main",
                "character": {**char, "mascot_variant": "flop", "mascot_palette": "dusk"},
            },
            "models": [{"name": "main", "model": "openai/model"}],
        }
    )
    saved = save_config_file(config, payload, owner_data_dir=None)
    saved_subj = saved["subject"]
    assert isinstance(saved_subj, dict)
    saved_char = saved_subj["character"]
    assert isinstance(saved_char, dict)
    assert saved_char["mascot_variant"] == "flop"
    assert saved_char["mascot_palette"] == "dusk"
    loaded = load_config(config)
    assert loaded.subject.character.mascot_variant == "flop"
    assert loaded.subject.character.mascot_palette == "dusk"
