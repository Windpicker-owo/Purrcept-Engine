"""经真实 Host、Windows Worker 和临时 Store 验证语音表演与 Live2D 联动的完整接入。

仅合成源、播放器时钟和 VTS 传输使用替身。PCM 沿 AudioRuntime 的正式
交接路径准备，Worker 通过已发布的 speak schema 选择交流意图与力度，
测试同时观察开始前静止、播放期间表情/动作/口型，以及结束后的回落。
"""

from __future__ import annotations

import asyncio
import struct
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path

from purrcept_core.models import (
    ChoiceAnswer,
    ChoiceProbability,
    ChoiceQuestion,
    DecisionRequest,
    DecisionResponse,
    Message,
    MessageRole,
    ModelEventSink,
    ModelRequest,
    ModelResponse,
    ToolCallBlock,
)

from purrcept_engine import EngineConfig, EngineHost, InputSource, InputSubmission
from purrcept_engine.plugin_system import PluginFactory
from purrcept_engine.plugins.audio.models import (
    PlaybackResult,
    RecordParameters,
    SpeechAudio,
    SpeechParameters,
)
from purrcept_engine.plugins.audio.player import AudioPlayer
from purrcept_engine.plugins.audio.plugin import make_factory as audio_factory
from purrcept_engine.plugins.live2d.plugin import make_factory as body_factory
from purrcept_engine.values import decode_object

_SCENES = (
    ("阅读聊天：友好解释", "warm", "chat", "explain"),
    ("查看工作：好奇疑问", "curious", "work", "question"),
    ("倾听反馈：关切回应", "concerned", "speaker", "neutral"),
    ("关注游戏：兴奋强调", "excited", "game", "emphasize"),
)


class _PreviewAttention:
    """逐轮返回情绪与注视判断，核验三项选择问题完整传入。"""

    def __init__(self) -> None:
        self.rounds = 0

    async def decide(self, request: DecisionRequest, *, model: str) -> DecisionResponse:
        del model
        if self.rounds >= len(_SCENES):
            raise RuntimeError("演示收到超出场景数量的注意请求。")
        _, emotion, focus, _ = _SCENES[self.rounds]
        self.rounds += 1
        choices = {"attention": "wake", "emotion": emotion, "focus": focus}
        assert tuple(q.name for q in request.questions) == tuple(choices)
        answers: list[ChoiceAnswer] = []
        for question in request.questions:
            assert isinstance(question, ChoiceQuestion)
            choice = choices[question.name]
            answers.append(
                ChoiceAnswer(
                    question.name,
                    choice,
                    tuple(
                        ChoiceProbability(option.value, float(option.value == choice))
                        for option in question.choices
                    ),
                    0.9,
                )
            )
        return DecisionResponse(tuple(answers))


class _PreviewBrain:
    """通过真实 play_action/Worker 提交 speak，不绕过隔离执行器。"""

    def __init__(self) -> None:
        self.calls = 0

    async def generate(
        self, request: ModelRequest, *, model: str, emit: ModelEventSink | None = None
    ) -> ModelResponse:
        del request, model, emit
        index, finishing = divmod(self.calls, 2)
        self.calls += 1
        if finishing:
            return ModelResponse(Message.assistant("本轮本地演示结束。"))
        if index >= len(_SCENES):
            raise RuntimeError("演示收到超出场景数量的前台请求。")
        delivery = _SCENES[index][3]
        code = (
            'from world import me\nreturn await me.microphone.speak(text="本地测试语音", '
            f'body={{"delivery":"{delivery}","effort":0.15}})'
        )
        return ModelResponse(
            Message(
                MessageRole.ASSISTANT,
                (
                    ToolCallBlock(
                        f"preview-{index}", "play_action", arguments={"action_code": code}
                    ),
                ),
            )
        )


class _LocalSpeech:
    """提供确定性内存流式 PCM，替代在线 TTS。"""

    def __init__(self, pcm: bytes) -> None:
        self._pcm = pcm
        self.plays = 0

    async def synthesize(
        self, parameters: SpeechParameters | RecordParameters, identity: str
    ) -> SpeechAudio:
        del parameters, identity
        raise RuntimeError("本地演示仅支持流式播放。")

    async def stream(
        self, parameters: SpeechParameters, identity: str
    ) -> AsyncGenerator[bytes, None]:
        del parameters, identity
        self.plays += 1
        for offset in range(0, len(self._pcm), 1280):
            yield self._pcm[offset : offset + 1280]

    async def close(self) -> None:
        pass


def _build_dialogue_host(
    profile: Path,
    token: Path,
    data_dir: Path,
    source: _LocalSpeech,
    player: AudioPlayer,
    body: PluginFactory,
) -> tuple[EngineHost, _PreviewAttention, _PreviewBrain]:
    config = EngineConfig.validate(
        {
            "schema_version": 2,
            "host": {"data_dir": data_dir.resolve()},
            "console": False,
            "models": {
                "main": {
                    "kind": "generation",
                    "model": "openai/offline",
                    "api_key": "synthetic",
                    "api_base": "http://127.0.0.1:9999/v1",
                    "context_window": 100000,
                    "max_output_tokens": 1000,
                },
                "attention": {
                    "kind": "decision",
                    "model": "offline",
                    "api_key": "synthetic",
                    "api_base": "http://127.0.0.1:9999/v1",
                    "input_limit": 100000,
                },
            },
            "subject": {
                "foreground": "main",
                "attention": "attention",
                "attention_batch_seconds": 0.0,
            },
            "plugins": [
                {
                    "instance_id": "audio",
                    "entry": "local-audio",
                    "config": {"playback_backend": "streaming"},
                },
                {
                    "instance_id": "body",
                    "entry": "local-body",
                    "config": {
                        "profile_path": str(profile.resolve()),
                        "token_path": str(token.resolve()),
                    },
                },
            ],
        },
        base_dir=data_dir.resolve(),
    )
    attention, brain = _PreviewAttention(), _PreviewBrain()
    host = EngineHost(
        config,
        plugin_factories={
            "local-audio": audio_factory(lambda _: source, lambda _: player, decode=False),
            "local-body": body,
        },
        generation_backends={"main": brain},
        decision_backends={"attention": attention},
    )
    return host, attention, brain


async def _run_round(host: EngineHost, index: int) -> None:
    now = datetime.now(UTC)
    admission = await host.submit(
        InputSubmission(
            InputSource("preview", "local", "dialogue", "text", str(index)),
            _SCENES[index][0],
            now,
            now,
        )
    )
    async with asyncio.timeout(45):
        while True:
            record = await host.query_processing(admission.input_id)
            if record is not None and record.stage == "failed":
                raise RuntimeError("本地演示输入处理失败：" + record.reason)
            if record is not None and record.stage == "processed":
                return
            await asyncio.sleep(0.05)


class Source:
    """提供确定性流式 PCM，记录 Worker 实际交给合成源的已校验参数。"""

    def __init__(self) -> None:
        self.parameters: SpeechParameters | None = None

    async def synthesize(
        self, parameters: SpeechParameters | RecordParameters, identity: str
    ) -> SpeechAudio:
        raise AssertionError("语音表演集成测试不应走文件合成路径。")

    async def stream(
        self, parameters: SpeechParameters, identity: str
    ) -> AsyncGenerator[bytes, None]:
        del identity
        self.parameters = parameters
        levels = [0.02] * 25 + [0.18] * 6 + [0.03] * 19 + [0.0] * 20
        for level in levels:
            value = round(level * 32767)
            yield struct.pack("<hh", value, -value) * 320

    async def close(self) -> None:
        pass


class Driver:
    """记录正式帧循环的输出，以帧事件协调播放替身。"""

    def __init__(self) -> None:
        self.frames: list[dict[str, float]] = []
        self.frame = asyncio.Event()
        self.closed = False

    async def connect(self) -> None:
        pass

    async def send(self, channels: dict[str, float]) -> None:
        self.frames.append(dict(channels))
        self.frame.set()

    async def close(self) -> None:
        self.closed = True

    async def next_frame(self) -> None:
        self.frame.clear()
        await asyncio.wait_for(self.frame.wait(), 1.0)


class Player:
    """无声媒体时钟替身：先消费准备材料，再显式开始并逐步报告进度。"""

    def __init__(self, driver: Driver) -> None:
        self.driver = driver
        self.before_start: dict[str, float] = {}
        self.playing: list[dict[str, float]] = []
        self.closed = False

    def check_available(self) -> None:
        pass

    async def play(
        self,
        pcm: AsyncIterator[bytes],
        *,
        playback_id: str,
        deadline: float,
        started: Callable[[], Awaitable[None]],
        progress: Callable[[float, float], None],
    ) -> PlaybackResult:
        del playback_id, deadline
        blocks = [block async for block in pcm]
        assert len(blocks) == 70 and all(len(block) == 1280 for block in blocks)
        await self.driver.next_frame()
        self.before_start = self.driver.frames[-1]
        await started()
        for index in range(70):
            progress((index + 1) / 50, 0.7 if index < 50 else 0.0)
            await self.driver.next_frame()
            self.playing.append(self.driver.frames[-1])
        return PlaybackResult("completed", True, 1.4)

    async def interrupt(self, playback_id: str | None = None) -> None:
        del playback_id

    async def close(self) -> None:
        self.closed = True


async def test_context_reaches_body_through_continuous_host_dialogue(tmp_path: Path) -> None:
    """连续输入实际走注意、前台、Worker、声音与身体，自动判断不依赖 apply。"""
    driver = Driver()
    player = Player(driver)
    source = _LocalSpeech(struct.pack("<hh", 1000, -1000) * 320 * 70)
    profile = tmp_path / "profile.json"
    profile.write_text(
        '{"model_id":"offline","bindings":[{"parameter":"PurrceptHead","sources":{"head_x":1.0}}]}',
        encoding="utf-8",
    )
    host, attention, brain = _build_dialogue_host(
        profile,
        tmp_path / "token",
        tmp_path / "dialogue",
        source,
        player,
        body_factory(lambda _settings, _token, _profile: driver),
    )
    await host.start()
    try:
        await driver.next_frame()
        for index in range(3):
            player.playing.clear()
            await _run_round(host, index)
            assert source.plays == index + 1
            assert attention.rounds == index + 1 and brain.calls == 2 * (index + 1)
            assert len(player.playing) == 70
            if index == 0:
                assert min(frame["body_x"] for frame in player.playing) < -0.1
                assert max(frame["smile"] for frame in player.playing) > 0.25
            elif index == 1:
                assert max(frame["brow_l"] - frame["brow_r"] for frame in player.playing) > 0.25
            else:
                assert player.playing[-1]["mouth_form"] < player.playing[0]["mouth_form"]
        assert host.query_health()["can_process"] is True
    finally:
        await host.close()
    assert player.closed and driver.closed and host.query().phase == "closed"


async def test_real_worker_delivery_reaches_body_and_releases_after_speech(tmp_path: Path) -> None:
    """公开 schema、宿主接线、PCM 候选和最终通道必须在同一次调用中贯通。"""
    source, driver = Source(), Driver()
    player = Player(driver)
    profile = tmp_path / "profile.json"
    profile.write_text(
        '{"model_id":"offline","bindings":[{"parameter":"PurrceptHeadY","sources":{"head_y":1.0}}]}',
        encoding="utf-8",
    )
    config = EngineConfig.validate(
        {
            "schema_version": 2,
            "host": {"data_dir": tmp_path / "data"},
            "console": False,
            "models": {
                "offline": {
                    "kind": "generation",
                    "model": "openai/offline",
                    "api_base": "http://127.0.0.1:9999/v1",
                    "api_key": "synthetic",
                    "context_window": 100000,
                    "max_output_tokens": 1000,
                }
            },
            "subject": {"foreground": "offline"},
            "plugins": [
                {
                    "instance_id": "audio",
                    "entry": "audio-test",
                    "config": {"playback_backend": "streaming"},
                },
                {
                    "instance_id": "body",
                    "entry": "body-test",
                    "config": {"profile_path": str(profile), "style": {"idle_motion_scale": 0.0}},
                },
            ],
        },
        base_dir=tmp_path,
    )
    host = EngineHost(
        config,
        plugin_factories={
            "audio-test": audio_factory(lambda _: source, lambda _: player, decode=False),
            "body-test": body_factory(lambda _settings, _token, _profile: driver),
        },
    )
    await host.start()
    try:
        action = await host.execute(
            'from world import me\nreturn await me.microphone.speak(text="解释一下", '
            'body={"delivery":"explain","effort":0.0,"valence":0.6})'
        )
        assert action.state == "completed" and len(action.calls) == 1
        call = action.calls[0]
        assert call.state == "confirmed" and call.result_json is not None
        result = decode_object(call.result_json.encode())
        assert result["started"] is True and result["completed"] is True
        body_result = result["body"]
        assert isinstance(body_result, dict) and body_result["adopted"] is True
        assert source.parameters is not None and source.parameters.body is not None
        assert source.parameters.body.delivery == "explain" and source.parameters.body.effort == 0

        assert player.before_start["mouth_open"] == player.before_start["head_y"] == 0
        assert player.before_start["smile"] == 0
        assert max(frame["head_y"] for frame in player.playing) > 0.05
        assert max(frame["brow_l"] for frame in player.playing) > 0.10
        assert max(frame["smile"] for frame in player.playing) > 0.35
        assert 0.2 < max(frame["mouth_open"] for frame in player.playing) <= 0.75

        for _ in range(60):
            await driver.next_frame()
        settled = driver.frames[-1]
        assert settled["mouth_open"] == 0 and abs(settled["head_y"]) < 0.001
        assert settled["smile"] < 0.01 and abs(settled["brow_l"]) < 0.01
    finally:
        await host.close()
    assert driver.closed and player.closed
