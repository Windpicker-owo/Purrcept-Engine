"""用离线模型、真实宿主和临时配置验证同进程内的主体隔离。"""

import asyncio
import json
import logging
import signal
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
from purrcept_core.models import Message, ModelResponse
from test_host_subject import Backend, wait_processed
from test_images import pixels
from test_web import Host

from purrcept_engine import EngineHost, InputSource, InputSubmission
from purrcept_engine.app import cli
from purrcept_engine.app.config import EngineConfig, load_config
from purrcept_engine.app.manifest import load_process_config
from purrcept_engine.app.web import create_app
from purrcept_engine.errors import ConfigError
from purrcept_engine.infrastructure.audio.wav import encode_wav
from purrcept_engine.infrastructure.locking import InstanceLock
from purrcept_engine.infrastructure.logging import CliLogging, subject_logging
from purrcept_engine.values import JsonObject

_CHILD = """# 保留角色的配置注释
[host]
data_dir = "data"
[models.main]
model = "openai/offline"
api_base = "http://127.0.0.1:9999/v1"
api_key = "${TEST_SUBJECT_KEY}"
context_window = 100000
[subject]
foreground = "main"
[subject.character]
name = "角色"
[[plugins]]
instance_id = "bed"
entry = "bed"
[[plugins]]
instance_id = "book"
entry = "notebook"
[plugins.config]
notebook_dir = "${TEST_SUBJECT_NOTES}"
seed_examples = false
"""


@pytest.fixture
def manifest(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("TEST_SUBJECT_KEY", "fixture-key")
    monkeypatch.setenv("TEST_SUBJECT_NOTES", "notes")
    root = tmp_path / "purrcept.toml"
    lines = ['shared_media_dirs = ["common"]', "[web]", "enabled = true", "port = 8765"]
    for key in ("miao", "kuri"):
        child = tmp_path / key / "subject.toml"
        child.parent.mkdir()
        child.write_text(_CHILD.replace("角色", key), encoding="utf-8")
        lines.extend((f"[subjects.{key}]", f'config = "{key}/subject.toml"'))
    root.write_text("\n".join(lines), encoding="utf-8")
    return root


def test_manifest_and_legacy_config(manifest: Path) -> None:
    process = load_process_config(manifest)
    assert list(process.subjects) == ["miao", "kuri"]
    child = process.paths["miao"]
    original = load_config(child)
    assert process.web.enabled and not original.web.enabled
    assert process.subjects["miao"].host.data_dir == child.parent / "data"
    legacy = load_process_config(child)
    assert legacy.paths == {"default": child}
    assert legacy.subjects == {"default": original}
    assert original.media_roots is None


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ('"kuri/subject.toml"', '"miao/subject.toml"'),
        ('["common"]', '["miao/notes"]'),
        ("[subjects.miao]", "[subject]\n[subjects.miao]"),
    ],
)
def test_invalid_root(manifest: Path, before: str, after: str) -> None:
    manifest.write_text(manifest.read_text("utf-8").replace(before, after), encoding="utf-8")
    with pytest.raises(ConfigError, match=r"冲突|重叠|混写"):
        load_process_config(manifest)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ('"data"', '"../miao/data"'),
        ('"data"', '"../miao/data/subdir"'),
        ('"${TEST_SUBJECT_NOTES}"', '"../miao/data"'),
        ('"${TEST_SUBJECT_NOTES}"', '".."'),
    ],
)
def test_cross_subject_directories(manifest: Path, field: str, value: str) -> None:
    path = manifest.parent / "kuri/subject.toml"
    path.write_text(_CHILD.replace(field, value), encoding="utf-8")
    with pytest.raises(ConfigError, match="私有路径冲突"):
        load_process_config(manifest)


@pytest.mark.parametrize("port", [8095, 8765])
def test_listeners_share_one_process(manifest: Path, port: int) -> None:
    root = load_process_config(manifest)
    for key, entry in (("miao", "qq"), ("kuri", "phone")):
        path = root.paths[key]
        with path.open("a", encoding="utf-8") as file:
            file.write(f'\n[[plugins]]\nentry = "{entry}"\ninstance_id = "{entry}"\n')
            if entry == "phone":
                file.write(f"[plugins.config]\nport = {port}\n")
    with pytest.raises(ConfigError, match=f"端口冲突：{port}"):
        load_process_config(manifest)


def test_local_factory_fallback_and_child_priority(manifest: Path) -> None:
    for key in ("miao", "kuri"):
        path = manifest.parent / key / "subject.toml"
        path.write_text(
            _CHILD.replace('entry = "bed"', 'entry = "local/bed:factory"'), encoding="utf-8"
        )
    package = manifest.parent / "plugins/bed"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text(
        "from purrcept_engine.plugins.rest import factory\n", encoding="utf-8"
    )
    process = load_process_config(manifest)
    assert "me.bed.rest" in EngineHost(process.subjects["miao"]).catalog.bindings
    local = manifest.parent / "kuri/plugins/bed"
    local.mkdir(parents=True)
    (local / "__init__.py").write_text("factory = 42\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="PluginFactory"):
        EngineHost(process.subjects["kuri"])


async def test_running_hosts_sleep_media_notebooks_and_inputs(manifest: Path) -> None:
    process = load_process_config(manifest)
    hosts = {
        key: EngineHost(
            config,
            generation_backends={
                "main": Backend((ModelResponse(Message.assistant("已收到")),) * 4)
            },
        )
        for key, config in process.subjects.items()
    }
    a, b = hosts.values()
    try:
        await asyncio.gather(a.start(), b.start())
        for key, host in hosts.items():
            record = await host.invoke("me.notebook.write", {"path": "same.md", "content": key})
            assert record.state == "completed", record
            assert (manifest.parent / key / "notes/same.md").read_text("utf-8") == key

        common = manifest.parent / "common"
        common.mkdir()
        for capability, filename, data in (
            ("me.view_image", "a.png", pixels()),
            ("me.listen_audio", "a.wav", encode_wav(bytes(8000), 16000)),
        ):
            for directory in (
                common,
                manifest.parent / "miao/notes",
                manifest.parent / "kuri/data",
            ):
                path = directory / filename
                path.write_bytes(data)
                result = await a.invoke(capability, {"source": str(path)})
                if directory == manifest.parent / "kuri/data":
                    assert result.calls[0].state == "failed"
                    assert "允许读取" in str(result.calls[0].error)
                else:
                    assert result.state == "completed", result

        assert (
            await a.invoke("me.bed.rest", {"expected_duration_minutes": 30})
        ).state == "completed"
        now = datetime.now(UTC)
        same = InputSource("test", "account", "chat", "text", "same-id")
        first, second = await asyncio.gather(
            a.submit(InputSubmission(same, "给猫", now, now)),
            b.submit(InputSubmission(same, "给栗", now, now)),
        )
        assert not first.duplicate and not second.duplicate
        assert (await b.submit(InputSubmission(same, "给栗", now, now))).duplicate
        await wait_processed(b, second.input_id)
        assert await a.query_input(second.input_id) is None
        assert await b.query_input(first.input_id) is None
        await a.close()
        third = await b.submit(
            InputSubmission(
                InputSource("test", "account", "chat", "text", "next"), "继续", now, now
            )
        )
        await wait_processed(b, third.input_id)
        assert b.query().phase == "running"
    finally:
        await asyncio.gather(a.close(), b.close())


async def test_logging_routes_tasks_and_threads(tmp_path: Path) -> None:
    logger = logging.getLogger("purrcept_engine.multi")
    package = logging.getLogger("purrcept_engine")
    previous = package.level
    owners = {
        key: CliLogging.open(tmp_path / key, subject_id=key, include_console=False)
        for key in ("a", "b")
    }

    async def emit(key: str) -> None:
        with subject_logging(key):
            await asyncio.to_thread(logger.warning, "消息 %s", key)

    try:
        await asyncio.gather(emit("a"), emit("b"))
        owners["a"].close()
        await emit("b")
        for key, log in owners.items():
            assert log.file_path
            rows = [json.loads(line) for line in log.file_path.read_text("utf-8").splitlines()]
            assert [(row["subject_id"], row["message"]) for row in rows] == [
                (key, f"消息 {key}")
            ] * (1 if key == "a" else 2)
    finally:
        for log in owners.values():
            log.close()
    assert package.level == previous


async def test_admin_routes_and_config_transaction(manifest: Path) -> None:
    process = load_process_config(manifest)

    class RunningHost(Host):
        def query_health(self) -> JsonObject:
            return {**super().query_health(), "phase": "running"}

    transport = httpx.ASGITransport(
        create_app(
            {key: RunningHost() for key in process.subjects},
            process=process,
            port=8765,
            token="local",
        )
    )

    async def request(path: str, body: Mapping[str, object] | None = None) -> httpx.Response:
        response = await transport.handle_async_request(
            httpx.Request(
                "GET" if body is None else "POST",
                "http://127.0.0.1:8765" + path,
                headers={"X-Purrcept-Token": "local"},
                json=body,
            )
        )
        await response.aread()
        return response

    assert (await request("/api/subjects")).json()["subjects"] == [
        {"subject_id": key, "phase": "running"} for key in process.subjects
    ]
    assert (await request("/api/subjects/missing/config")).status_code == 404
    a = "/api/subjects/miao"
    b = "/api/subjects/kuri"
    assert (await request(b + "/chat", {"text": "给栗"})).status_code == 202
    assert not (await request(a + "/chat")).json()["inputs"]
    assert not (await request("/api/chat")).json()["inputs"]
    for prefix in (a, b):
        response = await request(
            prefix + "/notebooks/file", {"instance": "book", "path": "same.md", "content": prefix}
        )
        assert response.status_code == 200, response.text
    assert (await request(a + "/notebooks/file?instance=book&path=same.md")).json()["content"] == a
    assert (await request(b + "/notebooks/file?instance=book&path=same.md")).json()["content"] == b
    sibling = process.paths["kuri"].read_bytes()
    view = (await request(a + "/config")).json()
    payload = {
        "mode": "raw",
        "revision": view["revision"],
        "raw_toml": view["raw_toml"].replace("miao", "新名字"),
    }
    invalid = {
        **payload,
        "raw_toml": view["raw_toml"].replace("${TEST_SUBJECT_NOTES}", "../kuri/notes"),
    }
    assert (await request(a + "/config", invalid)).status_code == 409
    assert not (manifest.parent / "miao/data/config-backups").exists()
    assert (await request(a + "/config", payload)).status_code == 200
    assert (await request(a + "/config", payload)).status_code == 409
    written = process.paths["miao"].read_text("utf-8")
    for expected in ("新名字", "# 保留", "${TEST_SUBJECT_KEY}", "${TEST_SUBJECT_NOTES}"):
        assert expected in written
    assert process.paths["kuri"].read_bytes() == sibling

    # 两个并发编辑都把笔记搬到同一新目录时，只能发布其中一份。
    async def move_notes(prefix: str) -> int:
        current = (await request(prefix + "/config")).json()
        new_text = current["raw_toml"].replace("${TEST_SUBJECT_NOTES}", "../new-notes")
        response = await request(
            prefix + "/config",
            {"mode": "raw", "revision": current["revision"], "raw_toml": new_text},
        )
        return response.status_code

    assert sorted(await asyncio.gather(move_notes(a), move_notes(b))) == [200, 409]
    # 旧 API 和默认主体共用一个待提交预览，其他主体不能接手。
    preview = await request(
        a + "/phone/setup", {"action": "preview", "address": "192.0.2.10", "port": 9009}
    )
    assert preview.status_code == 200, preview.text
    commit = {"action": "save", "preview_id": preview.json()["preview_id"]}
    assert (await request(b + "/phone/setup", commit)).status_code == 409
    assert (await request("/api/phone/setup", commit)).status_code == 200
    preview = await request(
        b + "/phone/setup", {"action": "preview", "address": "192.0.2.10", "port": 9009}
    )
    assert preview.status_code == 200
    conflict = await request(
        b + "/phone/setup", {"action": "save", "preview_id": preview.json()["preview_id"]}
    )
    assert conflict.status_code == 409 and "9009" in conflict.text
    assert not (manifest.parent / "kuri/.purrcept/phone").exists()


async def test_cli_routes_input_after_one_start_fails(
    manifest: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """一个数据目录已占用时，另一个宿主仍能通过同一个 stdin 接收并处理消息。"""
    source = await asyncio.to_thread(manifest.read_text, "utf-8")
    await asyncio.to_thread(
        manifest.write_text, source.replace("enabled = true", "enabled = false"), encoding="utf-8"
    )
    reader_ready = asyncio.Event()
    hosts: dict[str, EngineHost] = {}
    answered = asyncio.Event()
    lines: asyncio.Queue[str] = asyncio.Queue()
    readers = 0

    class Reader:
        def __init__(self, stream: object, *, max_bytes: int) -> None:
            nonlocal readers
            readers += 1
            reader_ready.set()

        async def read_line(self) -> str:
            return await lines.get()

    class Reply(Backend):
        async def generate(self, *args: object, **kwargs: object) -> ModelResponse:
            answered.set()
            return ModelResponse(Message.assistant("收到终端输入"))

    def create(
        config: EngineConfig,
        *,
        console_output: Callable[[str], None],
        on_data_dir_acquired: Callable[[Path], None],
    ) -> EngineHost:
        host = EngineHost(
            config,
            generation_backends={"main": Reply(())},
            console_output=console_output,
            on_data_dir_acquired=on_data_dir_acquired,
        )
        assert config.subject.character.name
        hosts[config.subject.character.name] = host
        return host

    monkeypatch.setattr(cli, "EngineHost", create)
    monkeypatch.setattr(cli, "_has_readable_stdin", lambda: True)
    monkeypatch.setattr(cli, "WindowsLineReader", Reader)
    lock = InstanceLock(manifest.parent / "miao/data")
    lock.acquire()
    old_handler = signal.getsignal(signal.SIGINT)
    try:
        with cli.console_logging():
            task = asyncio.create_task(cli._run(manifest))  # pyright: ignore[reportPrivateUsage]
            try:
                async with asyncio.timeout(10):
                    await reader_ready.wait()
                    assert hosts["miao"].query().phase == "failed"
                    await lines.put("@miao 未能接入")
                    await lines.put("@kuri 发给栗")
                    await answered.wait()
                assert readers == 1
            finally:
                handler = signal.getsignal(signal.SIGINT)
                if callable(handler) and handler != old_handler:
                    handler(signal.SIGINT, None)
                await asyncio.wait_for(task, 15)
        assert signal.getsignal(signal.SIGINT) == old_handler
        assert hosts["kuri"].query().phase == "closed"
    finally:
        lock.release()
