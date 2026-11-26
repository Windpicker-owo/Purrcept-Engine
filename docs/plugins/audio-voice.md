# 语音输出与本机收音（`microphone` & `voice_input`）

声音输出与麦克风收音由两个独立插件负责，互不绑定，可以按需单独启用或组合使用。

---

## 语音输出（`microphone`）

`microphone` 插件接入 Fish Audio v3（同步文件合成与流式 SSE 播放），配合本机 FFmpeg / FFplay 实现带 DSP 声线处理的语音外放与录音文件导出。

### 前置条件与配置

需在本机预先安装 **FFmpeg** 与 **FFplay**（在 PATH 中可用或配置完整路径）：

```toml
[[plugins]]
instance_id = "microphone"
entry = "microphone"

[plugins.config]
api_base = "https://fishaudio.org/api/open/v3"
api_key = "${FISHAUDIO_API_KEY}"
model = "fishaudio-s21pro-flash"
voice_id = "替换为实际音色ID"
playback_backend = "streaming"                      # "streaming" 或 "sync"
processing_executable = "C:/tools/ffmpeg/bin/ffmpeg.exe"
playback_executable = "C:/tools/ffmpeg/bin/ffplay.exe"
sample_rate = 32000
max_pending = 4                                     # 最多 1 条正在播放 + 4 条排队
output_dir = ".purrcept/microphone"
postprocess_profile = ".purrcept/microphone/voice-profile.json"
# proxy = "http://127.0.0.1:10808"                  # 可选 HTTP(S) 代理
# timeout_seconds = 30.0                            # 总超时（默认 30 秒，上限 180 秒）
```

### 主脑可用能力（`me.microphone.*`）

- `await me.microphone.speak(text="...", body={...})`：排队合成并播放语音。同时启用 `live2d` 时，可通过 `body={"delivery": "explain", "effort": 0.2, "valence": 0.3}` 联动口型与韵律动作（可选 `delivery`：`neutral`、`explain`、`question`、`deny`、`emphasize`）。
- `await me.microphone.record(text="...", save_as="clip.mp3")`：合成并导出持久化音频文件，返回绝对路径，可直接传给 `me.phone.qq.send(voice=path, ...)`。
- `await me.microphone.interrupt()`：立即中断当前播放并清空尚未开始的候播队列。

### 声线调音室（Voice Studio）

你可以用 FFmpeg DSP 滤镜微调音色（均衡器、压缩器、混响等），预设保存在 `postprocess_profile` 并自动应用于后续语音播放：

- **推荐**：直接通过 Engine 主 Web 管理后台（`--extra web`）进入 **设备 → 声线调音室**，调节音高、高通与三段均衡等参数，并在播放过程中直接进行保留进度的 A/B 干湿声同步对比试听与保存。
- **独立启动**（无需启动主体与 TTS）：

```powershell
uv run purrcept-voice-studio --profile .purrcept/microphone/voice-profile.json --port 8766 --ffmpeg ffmpeg
```

---

## 本机收音（`voice_input`）

`voice_input` 插件负责本机麦克风采集、Silero VAD 人声分段、人声持续打断（自动停播）以及实时 ASR 转写或原声输入。

### 1. 安装依赖并下载 Silero VAD 模型

```powershell
uv sync --locked --extra voice-input
uv run python -m purrcept_engine.plugins.voice_input.setup --output .purrcept/voice-input/silero_vad.onnx
```

`setup` 脚本会下载官方 Silero VAD ONNX 模型并自动校验 SHA-256（`2623a2953f6ff3d2c1e61740c6cdb7168133479b267dfef114a4a3cc5bdd788f`）。若网络无法直连，也可自行下载后放入同一路径。

### 2. 配置示例

```toml
[[plugins]]
instance_id = "voice_input"
entry = "voice_input"

[plugins.config]
source_name = "本机麦克风"
vad_model_path = ".purrcept/voice-input/silero_vad.onnx"
asr_api_key = "${DASHSCOPE_API_KEY}"
asr_url = "wss://dashscope.aliyuncs.com/api-ws/v1/inference"
asr_model = "fun-asr-realtime"
interrupt_ms = 2000                  # 持续人声达到该毫秒数后触发自动停播
vad_interrupt_enabled = true         # 启动时是否开启 VAD 自动停播
```

### 3. 两种收听模式

- **`asr` 模式**（默认）：将 VAD 分段后的人声流式送往百炼 Fun-ASR WebSocket，转写为文字刺激提交给主脑。
- **`audio` 模式（原声输入）**：将录制的原始 16 kHz 单声道 WAV 直接作为 `AudioBlock` 提交给主脑（要求前台模型配置 `supports_contents = ["text", "audio"]` 或含 `"image"`）。

### 4. 控制与能力（`me.voice_input.*`）

启用插件不会自动打开麦克风，需在 WebUI 设备页或通过能力显式启停：

- `await me.voice_input.devices()`：枚举本机可用输入设备。
- `await me.voice_input.start(mode="asr", device=None)`：开始收音（省略 `device` 使用系统默认麦克风）。
- `await me.voice_input.stop()`：停止收音并释放声卡。
- `await me.voice_input.set_vad_interrupt(enabled=False)`：运行期间随时开关 VAD 自动停播（WebUI 设备页也提供同名开关），不影响正常分段与识别。
- `await me.voice_input.status()`：查看当前收音模式、阶段与最近发言状态。
