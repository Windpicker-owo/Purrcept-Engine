# 独立声线调音室（Voice Studio）

本模块提供基于 FFmpeg DSP 滤镜链（`audio.dsp.VoiceProfile`）的声线可视化调校与 A/B 试听服务，既内嵌在 Engine 主 Web 管理后台中，也可独立启动：

```powershell
uv run purrcept-voice-studio --profile .purrcept/microphone/voice-profile.json --port 8766 --ffmpeg ffmpeg
```

需要安装 `web` extra 与本机 FFmpeg，静态资源随 Python 包分发，无需 Node.js。详细说明见 **[语音输出与本机收音指南](../../../../docs/plugins/audio-voice.md#声线调音室voice-studio)**。
