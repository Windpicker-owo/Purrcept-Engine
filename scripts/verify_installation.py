"""核对非 editable 安装的 SDK、包内静态资源、统一容量预检与真实隔离 Worker。"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import importlib.metadata
import importlib.util
import io
import json
import os
import sys
import tempfile
from importlib.resources import files
from pathlib import Path


def installed_packages() -> dict[str, str]:
    """核对核心 SDK 均从非 editable 的 site-packages 安装加载，并返回实际版本号。"""
    if os.environ.get("LITELLM_LOCAL_MODEL_COST_MAP") != "True":
        raise RuntimeError("请显式设置 LITELLM_LOCAL_MODEL_COST_MAP=True，以离线导入 SDK。")
    import purrcept_core
    import purrcept_litellm

    import purrcept_engine

    packages = ("purrcept_core", "purrcept_litellm", "purrcept_engine", "litellm")
    for module in (purrcept_core, purrcept_engine, purrcept_litellm):
        if module.__file__ is None or "site-packages" not in Path(module.__file__).parts:
            raise AssertionError(f"{module.__name__} 未从独立安装加载。")
        direct = importlib.metadata.distribution(module.__name__).read_text("direct_url.json")
        if direct is not None and json.loads(direct).get("dir_info", {}).get("editable", False):
            raise AssertionError(f"{module.__name__} 不能引用 editable 源码。")
    versions = {name: importlib.metadata.version(name) for name in packages}
    for name, version in versions.items():
        if not version:
            raise AssertionError(f"无法读取已安装版本：{name}")
    return versions


async def verify_host(directory: Path) -> dict[str, object]:
    """用生产入口验证 v2 配置、统一容量预检、临时宿主、真实 Worker 与媒体重开。"""
    from PIL import Image
    from purrcept_core.models import (
        AudioBlock,
        AudioBytes,
        Message,
        MessageRole,
        ModelEventSink,
        ModelRequest,
        ModelResponse,
        ModelSettings,
        TextBlock,
        ToolCallBlock,
        ToolResultBlock,
    )

    from purrcept_engine import EngineConfig, EngineHost
    from purrcept_engine.domain.context.capacity import GenerationCapacity, check_capacity
    from purrcept_engine.domain.context.presentation import audio_text_view
    from purrcept_engine.infrastructure.audio.wav import encode_wav
    from purrcept_engine.infrastructure.models.compiler import compile_materials
    from purrcept_engine.infrastructure.sqlite.store import Store
    from purrcept_engine.serialization import encode

    class OfflineBackend:
        async def generate(
            self, request: ModelRequest, *, model: str, emit: ModelEventSink | None = None
        ) -> ModelResponse:
            raise AssertionError("独立安装冒烟不允许发起模型调用。")

    with Image.new("RGB", (17, 9), (10, 20, 30)) as image, io.BytesIO() as stream:
        image.save(stream, format="PNG")
        pixels = stream.getvalue()
    source = directory / "synthetic.png"
    source.write_bytes(pixels)
    config = EngineConfig.validate(
        {
            "schema_version": 2,
            "host": {"data_dir": directory},
            "console": True,
            "models": {
                "main": {
                    "kind": "generation",
                    "model": "openai/never-called",
                    "api_base": "http://127.0.0.1:9999/v1",
                    "api_key": "synthetic",
                    "context_window": 100000,
                    "max_output_tokens": 1000,
                }
            },
            "subject": {"foreground": "main"},
        },
        base_dir=directory,
    )
    audio = encode_wav(bytes(32_000 * 60), 16_000)
    encoded_audio = base64.b64encode(audio).decode()
    legacy_receipt = json.dumps({"result_json": json.dumps(encoded_audio), "state": "confirmed"})
    projected_receipt = audio_text_view(legacy_receipt)
    assert encoded_audio not in projected_receipt
    assert hashlib.sha256(audio).hexdigest() in projected_receipt
    assert json.loads(projected_receipt)["state"] == "confirmed"
    payload = {
        "model": "openai/never-called",
        "max_tokens": 100,
        "messages": [
            {
                "role": "user",
                "content": [
                    {
                        "type": "image_url",
                        "image_url": {
                            "url": "data:image/png;base64," + base64.b64encode(pixels).decode()
                        },
                    },
                    {
                        "type": "input_audio",
                        "input_audio": {"format": "wav", "data": base64.b64encode(audio).decode()},
                    },
                ],
            }
        ],
    }
    measured = check_capacity(payload, GenerationCapacity(10_000, 100))
    assert measured.estimate.method == "multimodal-heuristic-v1"
    assert 1920 + 512 <= measured.estimate.input_units < 3000
    assert measured.payload_sha256 == hashlib.sha256(encode(payload).encode()).hexdigest()
    assert importlib.util.find_spec("purrcept_engine.infrastructure.models.capacity") is None

    tool_request = ModelRequest(
        (
            Message(MessageRole.ASSISTANT, (ToolCallBlock("audio", "listen"),)),
            Message(
                MessageRole.TOOL,
                (
                    ToolResultBlock(
                        "audio",
                        content=(TextBlock("loaded"), AudioBlock(AudioBytes(audio, "audio/wav"))),
                    ),
                ),
            ),
        ),
        settings=ModelSettings(max_output_tokens=100),
    )
    compiled, _ = compile_materials(tool_request, model="openai/never-called")
    tool_payload = json.loads(compiled)["payload"]
    assert [message["role"] for message in tool_payload["messages"]] == [
        "assistant",
        "tool",
        "user",
    ]
    assert tool_payload["messages"][1]["content"] == "loaded"
    assert tool_payload["messages"][2]["content"][-1]["type"] == "input_audio"
    assert check_capacity(tool_payload, GenerationCapacity(10_000, 100)).estimate.input_units < 3000

    shown: list[str] = []
    host = EngineHost(
        config, generation_backends={"main": OfflineBackend()}, console_output=shown.append
    )
    await host.start()
    try:
        assert host.query().phase == "running" and "me.view_image" in host.catalog.bindings
        assert "me.listen_audio" in host.catalog.bindings
        assert (await host.query_panel())["authority_available"] is True
        action = await host.execute(
            'from world import me\nawait me.console.output(text="installed-worker")'
        )
        assert action.state == "completed" and len(action.calls) == 1
        assert action.calls[0].state == "confirmed" and shown == ["installed-worker"]
        image_action = await host.invoke("me.view_image", {"source": str(source)})
        assert image_action.state == "completed" and len(image_action.calls) == 1
        call = image_action.calls[0]
        assert call.state == "confirmed" and len(call.media) == 1
        reference = call.media[0]
        assert reference.media_id == hashlib.sha256(pixels).hexdigest()
        assert reference.byte_length == len(pixels) and reference.media_type == "image/png"
        source_audio = directory / "audio.wav"
        source_audio.write_bytes(audio)
        audio_action = await host.invoke("me.listen_audio", {"source": str(source_audio)})
        assert audio_action.state == "completed" and audio_action.calls[0].state == "confirmed"
        audio_reference = audio_action.calls[0].media[0]
        assert audio_reference.media_type == "audio/wav"
        assert audio_reference.media_id == hashlib.sha256(audio).hexdigest()
    finally:
        assert (await host.close()).phase == "closed"

    store = await Store.open(directory / "engine.sqlite3")
    try:
        saved = await store.get_action(image_action.action_id)
        assert saved is not None and saved.calls[0].media == call.media
        assert await store.get_media(reference.media_id) == pixels
        assert await store.get_media(audio_reference.media_id) == audio
    finally:
        await store.close()
    reopened = EngineHost(
        config, generation_backends={"main": OfflineBackend()}, console_output=shown.append
    )
    await reopened.start()
    try:
        assert await reopened.query_action(action.action_id) == action
    finally:
        assert (await reopened.close()).phase == "closed"
    return {
        "worker": "confirmed",
        "image": "pixels-and-reference-reopened",
        "audio_file": "original-bytes-and-reference-reopened",
        "audio_transport": "text-tool-and-native-user-media",
        "receipt_audio": "binary-references-only",
        "capacity": measured.estimate.method,
        "models_called": 0,
    }


async def main() -> None:
    """使用独立环境与临时副本验收，不修改现有配置、数据或安装。"""
    if not sys.flags.isolated or sys.platform not in ("win32", "linux"):
        raise RuntimeError("请使用待验收的 Windows 或 Linux Python 3.12，以 -I 运行本脚本。")
    versions = installed_packages()
    asset_count = 0
    # 按各入口实际引用的文件核验，避免无关资源掩盖缺失的脚本或样式。
    for folder, names in (
        ("app/static", ("index.html", "panel.css", "panel.js")),
        ("app/studio/static", ("index.html", "studio.css", "studio.js", "purrcept.css")),
        ("app/live2d_studio/static", ("index.html", "studio.css", "studio.js")),
    ):
        directory = files("purrcept_engine").joinpath(folder)
        for name in names:
            assert directory.joinpath(name).read_bytes(), f"静态资源为空：{folder}/{name}"
            asset_count += 1
    with tempfile.TemporaryDirectory(prefix="purrcept-installed-") as temporary:
        async with asyncio.timeout(60.0):
            result = await verify_host(Path(temporary))
    print(
        json.dumps(
            {
                "versions": versions,
                "assets": asset_count,
                "web_installed": importlib.util.find_spec("starlette") is not None,
                **result,
            }
        )
    )


if __name__ == "__main__":
    asyncio.run(main())
