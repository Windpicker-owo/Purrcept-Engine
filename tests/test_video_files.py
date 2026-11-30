"""默认视频读取能力 me.watch_video、容量估算与历史过期测试。"""

from __future__ import annotations

import io
import shutil
from fractions import Fraction
from pathlib import Path
from typing import TYPE_CHECKING, Protocol, cast

import av
import httpx
import numpy as np
import pytest
from purrcept_core.models import (
    ConversationCheckpoint,
    ConversationState,
    ImageBlock,
    ImageBytes,
    Message,
    MessageRole,
    ModelRequest,
    ReminderState,
    TextBlock,
    ToolResultBlock,
)
from test_images import Inputs, offline_transport

from purrcept_engine.domain.context.capacity import estimate_tokens
from purrcept_engine.domain.context.history import EXPIRED_VIDEO_PROMPT, expire_history_media
from purrcept_engine.domain.context.materials import media_blocks
from purrcept_engine.domain.inputs.models import MediaAsset
from purrcept_engine.infrastructure.models.compiler import compile_materials
from purrcept_engine.plugin_system import (
    CallContext,
    CapabilityInputError,
    EvidencePort,
    EvidenceSnapshot,
    PluginPorts,
)
from purrcept_engine.plugins.video_files import (
    DEFAULT_MAX_VIDEO_BYTES,
    HARD_MAX_VIDEO_BYTES,
    video_files_blueprint,
)
from purrcept_engine.values import JsonObject, decode_object

if TYPE_CHECKING:
    from av.video.stream import VideoStream


class _VideoOutput(Protocol):
    def add_stream(self, codec_name: str, rate: int) -> VideoStream: ...


def _make_mp4(seconds: float = 1.0, width: int = 160, height: int = 144, fps: int = 5) -> bytes:
    buf = io.BytesIO()
    with av.open(buf, mode="w", format="mp4") as container:
        stream = cast(_VideoOutput, container).add_stream("mpeg4", fps)
        stream.width = width
        stream.height = height
        stream.pix_fmt = "yuv420p"
        stream.time_base = Fraction(1, fps)
        img = np.full((height, width, 3), (200, 40, 40), dtype=np.uint8)
        for i in range(max(1, round(seconds * fps))):
            frame = av.VideoFrame.from_ndarray(img, format="rgb24")
            frame.pts = i
            for packet in stream.encode(frame):
                container.mux(packet)
        for packet in stream.encode():
            container.mux(packet)
    return buf.getvalue()


class _MemEv:
    def __init__(self) -> None:
        self.media: dict[str, bytes] = {}

    async def capture(
        self, snapshot: EvidenceSnapshot, media: tuple[MediaAsset, ...] = ()
    ) -> EvidenceSnapshot:
        for ref, asset in zip(snapshot.media, media, strict=True):
            self.media[ref.media_id] = asset.content
        return snapshot

    async def get_media(self, media_id: str) -> bytes | None:
        return self.media.get(media_id)


def _snap() -> JsonObject:
    return {}


def _ports(ev: _MemEv) -> PluginPorts:
    return PluginPorts(Inputs(), _snap, evidence=cast(EvidencePort, ev))


def _ctx() -> CallContext:
    return CallContext("c1", "a1", 9999999999.0, "i1")


async def test_watch_video_reads_local_mp4_and_estimates_tokens(tmp_path: Path) -> None:
    data = _make_mp4(seconds=1.2, width=160, height=144)
    (tmp_path / "sample.mp4").write_bytes(data)
    ev = _MemEv()
    rt = await video_files_blueprint(tmp_path).build(_ports(ev))
    try:
        out = await rt.capabilities[0].invoke({"source": "sample.mp4"}, _ctx())
        assert out.state == "confirmed" and isinstance(out.value, dict)
        val = cast(JsonObject, out.value)
        assert val["media_type"] == "video/mp4"
        assert val["width"] == 160 and val["height"] == 144
        assert val["size"] == len(data) and val["max_bytes"] == DEFAULT_MAX_VIDEO_BYTES
        assert val["transcoded"] is False
        blocks = await media_blocks(ev, out.media)
        assert len(blocks) == 1 and isinstance(blocks[0], ImageBlock)
        src = blocks[0].source
        assert isinstance(src, ImageBytes) and src.media_type == "video/mp4"
        req = ModelRequest((Message(MessageRole.USER, (TextBlock("看"), blocks[0])),))
        raw_payload, _ = compile_materials(req, model="openai/gemini-4-neon")
        compiled = cast(JsonObject, decode_object(raw_payload.encode("utf-8"))["payload"])
        assert estimate_tokens(compiled) >= 290
    finally:
        assert rt.close is not None and rt.resources_released is not None
        await rt.close()
        assert rt.resources_released()


async def test_watch_video_enforces_max_bytes_and_ranges(tmp_path: Path) -> None:
    data = _make_mp4(seconds=1.0)
    (tmp_path / "clip.mp4").write_bytes(data)
    rt = await video_files_blueprint(tmp_path).build(_ports(_MemEv()))
    try:
        cap = rt.capabilities[0]
        with pytest.raises(CapabilityInputError, match="超过上限"):
            await cap.invoke(
                {"source": "clip.mp4", "max_bytes": max(1, len(data) - 10)}, _ctx()
            )
        with pytest.raises(CapabilityInputError):
            await cap.invoke(
                {"source": "clip.mp4", "max_bytes": HARD_MAX_VIDEO_BYTES + 1}, _ctx()
            )
        with pytest.raises(CapabilityInputError):
            await cap.invoke(
                {"source": "clip.mp4", "start_seconds": 2.0, "end_seconds": 1.0}, _ctx()
            )
    finally:
        assert rt.close is not None
        await rt.close()


async def test_watch_video_rejects_outside_media_roots(tmp_path: Path) -> None:
    ok_dir = tmp_path / "ok"
    bad_dir = tmp_path / "bad"
    ok_dir.mkdir()
    bad_dir.mkdir()
    clip = bad_dir / "secret.mp4"
    clip.write_bytes(_make_mp4(seconds=0.6))
    rt = await video_files_blueprint(ok_dir, media_roots=(ok_dir,)).build(_ports(_MemEv()))
    try:
        with pytest.raises(CapabilityInputError, match="允许读取"):
            await rt.capabilities[0].invoke({"source": str(clip)}, _ctx())
    finally:
        assert rt.close is not None
        await rt.close()


async def test_watch_video_downloads_remote_and_transcodes_clip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = _make_mp4(seconds=1.2, width=320, height=240)
    (tmp_path / "src.mp4").write_bytes(data)

    def handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=data, headers={"content-type": "video/mp4"})

    offline_transport(monkeypatch, httpx.MockTransport(handler))
    rt = await video_files_blueprint(tmp_path).build(_ports(_MemEv()))
    try:
        out = await rt.capabilities[0].invoke(
            {"source": "https://example.test/demo.mp4"}, _ctx()
        )
        assert out.state == "confirmed" and isinstance(out.value, dict)
        assert cast(JsonObject, out.value)["media_type"] == "video/mp4"
        if shutil.which("ffmpeg") is not None:
            cut = await rt.capabilities[0].invoke(
                {
                    "source": "src.mp4",
                    "start_seconds": 0.0,
                    "end_seconds": 0.6,
                    "max_height": 144,
                },
                _ctx(),
            )
            assert cut.state == "confirmed" and isinstance(cut.value, dict)
            cval = cast(JsonObject, cut.value)
            assert cval["transcoded"] is True and cval["height"] == 144
    finally:
        assert rt.close is not None
        await rt.close()


def test_expire_history_media_uses_video_placeholder() -> None:
    vid = ImageBlock(ImageBytes(b"fake", "video/mp4"))
    state = ConversationState(
        (
            Message(MessageRole.USER, (TextBlock("a"), vid)),
            Message(MessageRole.USER, (ToolResultBlock("c1", content=(vid,)),)),
            Message(MessageRole.USER, (TextBlock("b"),)),
        ),
        turn_index=1,
        turn_boundaries=(2,),
    )
    expired = expire_history_media(ConversationCheckpoint(state, ReminderState()))
    ph = TextBlock(EXPIRED_VIDEO_PROMPT.render())
    assert expired.history.messages[0].content[1] == ph
    tr = expired.history.messages[1].content[0]
    assert isinstance(tr, ToolResultBlock) and tr.content[0] == ph
