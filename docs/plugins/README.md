# 插件目录

Purrcept Engine 的所有设备与平台能力均以插件方式按需装配：只有在 `purrcept.toml` 中显式声明 `[[plugins]]` 才会启用，纯声明配置不会打开硬件或建立网络连接。

在终端随时可以查看任意内置插件的字段说明与可直接粘贴的 TOML 片段：

```powershell
uv run purrcept-engine plugins           # 列出所有内置插件
uv run purrcept-engine plugins <插件名>  # 查看详细配置模板
uv run purrcept-engine catalog           # 查看当前配置实际装配的 me.* 能力目录
```

---

## 内置插件（13 个）

| 插件 (`entry`) | 能力路径 | 可选依赖 (`extra`) | 详细文档 |
| --- | --- | --- | --- |
| `notebook` | `me.notebook.*` | 无 | [Notebook 长期记忆与技能](notebook.md) |
| `qq` | `me.phone.qq.*` | `qq` | [QQ（OneBot v11）](qq.md) |
| `phone` | `me.phone.*` | `phone` | [安卓手机（Purrcept Go）](phone.md) |
| `computer` | `me.computer.*` | 无 | [电脑与浏览器](computer-browser.md#电脑插件computer) |
| `browser` | `me.computer.browser.*` | `browser` | [电脑与浏览器](computer-browser.md#浏览器插件browser) |
| `microphone` | `me.microphone.*` | 本机 FFmpeg / FFplay | [语音输出与本机收音](audio-voice.md#语音输出microphone) |
| `voice_input` | `me.voice_input.*` | `voice-input` | [语音输出与本机收音](audio-voice.md#本机收音voice_input) |
| `live2d` | `me.live2d.*` | `live2d` | [Live2D 身体表达](live2d.md) |
| `clock` | `me.clock.*` | 无 | [常用工具、生图与子代理](utilities.md#时钟与闹钟clock) |
| `bed` | `me.bed.*` | 无 | [常用工具、生图与子代理](utilities.md#睡眠与起床bed) |
| `meme` | `me.computer.meme.*` | 无 | [常用工具、生图与子代理](utilities.md#中文梗百科meme) |
| `gpt_image` | `me.computer.gpt_image.*` | 无 | [常用工具、生图与子代理](utilities.md#openai-生图与编辑gpt_image) |
| `subagent` | `me.activity` | 无 | [常用工具、生图与子代理](utilities.md#后台子代理subagent) |

## 宿主默认能力与随仓本地插件

- **默认装配的基础能力**（无需写 `[[plugins]]` 即可使用）：`me.view_image`、`me.listen_audio`、`me.stickers.*`，说明见 [常用工具、生图与子代理](utilities.md#宿主默认基础能力)。
- **随仓提供的本地插件**：[B 站只读插件（`local/bilibili:factory`）](bilibili.md)，位于仓库根目录 `plugins/bilibili/`（不随 wheel 发行，克隆仓库即可启用）。

## 编写与加载外部插件

Purrcept Engine 不会自动扫描插件目录。启用外部插件时，在 `purrcept.toml` 中通过 `entry` 显式指定工厂路径：

- **本地工作区插件**：将插件包放在配置文件同级的 `plugins/<包名>/` 中，配置 `entry = "local/<包名>:factory"`。
- **已安装的 Python 包**：配置 `entry = "your_package.module:factory"`。

插件契约与开发入口说明见 [架构与核心原理](../architecture.md#5-插件开发与输入契约)，完整离线可运行的最小自定义插件代码见 [`examples/custom_plugin.py`](../../examples/custom_plugin.py)。
