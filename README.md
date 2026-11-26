<p align="center">
  <img src="./assets/readme/hero.svg" width="100%" alt="Purrcept Engine 示意图：持续在线的 AI 主体宿主，收到消息、语音或到点提醒后自主决定观察或行动。">
</p>

<h1 align="center">Purrcept Engine</h1>

<p align="center">
  <strong>连续主体宿主与显式行动引擎</strong> — 为个人 AI 伙伴打造的统一感知世界、一次性 Python 行动沙箱与 Markdown 长期记忆框架。
</p>

<p align="center">
  <a href="docs/getting-started.md">快速部署</a> ·
  <a href="docs/configuration.md">配置说明</a> ·
  <a href="docs/architecture.md">架构与原理</a> ·
  <a href="docs/plugins/README.md">插件目录</a> ·
  <a href="docs/operations.md">运维与开发</a> ·
  <a href="CONTRIBUTING.md">贡献指南</a>
</p>

---

**Purrcept Engine** 是一个面向个人场景的实验性连续主体宿主。它有意跳出传统“一问一答 / 多轮 ReAct 调工具 / 按聊天窗口隔离”的聊天机器人范式，把模型放进一个持续运行的单一世界里：

- **唯一主体世界（Single-Subject Unified World）**：QQ 群聊与私聊、安卓手机、本机麦克风、终端输入、定时闹钟与空闲思考，全部作为**刺激（Stimulus）**汇入同一个主体的连续上下文，不再按渠道割裂记忆。
- **世界节点树 + 一次性 Python 行动代码**：能力挂载在清晰的对象树下（`me.*` 与同住同伴 `world.*`）。主脑无需多轮 JSON 工具来回乒乓，直接编写一段简短的异步 Python 行动脚本，由隔离 Worker 进程一次编排完成；**只有显式调用 `me.*` 才会对外产生效果**，主脑输出的普通文本只是内心思考。
- **专用轻量判断模型（可选，如 JEV）**：面对高频群聊等背景噪音，可接入独立的专用判断模型（`kind = "decision"`）以极低延迟完成 `observe` / `wake` / `urgent` 分级分流，决定是否唤醒主脑。新手可完全省略，默认直接唤醒主脑。
- **Markdown 长期记忆 + 增量 CRUD 后台整理**：磁盘上的 Markdown 手账（`journal/` 与 `memory/`）是长期记忆的唯一权威来源，人类可直接用任意编辑器翻看修改；后台整理通过 9 个精准 CRUD 工具对 `memory/` 做增量维护，配合 SQLite FTS5 与可选向量混合检索。
- **单机自维护 SQLite v19 存储**：WAL 模式 + 增量空间回收，大媒体自动外置到 `<data_dir>/media/` 并按保留策略自动清理，避免长期运行导致数据库膨胀。

## 一段真实的行动代码长什么样？

主脑被唤醒后，可以在一轮思考中通过 `play_action` 执行如下异步 Python 代码（由隔离 Worker 沙箱通过本地 IPC 调度宿主侧真实能力）：

```python
from world import me

# 截取当前屏幕，将截图发回 QQ，同时顺手记一条日记
shot = await me.computer.screenshot(target="foreground_monitor")
await me.phone.qq.send(chat="private", target_id="123456", text="我刚看了一眼屏幕", images=[shot["path"]])
await me.notebook.append(content="帮对方检查了当前窗口状态。")
```

多主体同住模式下，不同主体还可以彼此感知和互动：

```python
from world import kuri

state = await kuri.status()
if state.online and not state.sleeping:
    await kuri.whisper(text="要休息一会儿吗？")
```

运行 `uv run purrcept-engine catalog` 可随时查看当前配置下已装配的全部 `me.*` 能力与调用示例。

## 工作循环

<p align="center">
  <img src="./assets/readme/lifecycle.svg" width="100%" alt="刺激生命周期：01 刺激入站 -> 02 轻量注意评估（observe/wake/urgent）-> 03 主脑连续会话 -> 04 隔离 Worker 执行 me.* 显式行动 -> 05 Markdown Notebook 长期记忆。">
</p>

1. **刺激入站**：终端、QQ、手机、麦克风、闹钟等来源把文本、图片或音频写入收件箱。
2. **注意分流（可选）**：私聊、直接 `@`、手机直连与终端输入保底唤醒；配置了专用判断模型（如 JEV）后，普通群聊等背景刺激先经其评估为 `observe`（留存收件箱）、`wake`（唤醒主脑）或 `urgent`（抢占当前生成）。
3. **主脑思考**：一旦出现唤醒级刺激，整个收件箱随它一起交给连续会话中的主脑。
4. **显式行动**：主脑通过隔离 Worker 运行 Python 行动脚本调用 `me.*` 能力，每次调用均记录清晰回执。
5. **记忆沉淀**：主体主动用 `me.notebook.append` 记手账，后台增量整理工作器按需将稳定事实整理进 `memory/`。

## 快速开始

> [!IMPORTANT]
> 当前运行平台支持 **Windows x64 + Python 3.12**。
> 推荐使用 [`uv`](https://docs.astral.sh/uv/) 管理环境；由于 `purrcept_litellm` 适配库当前随仓库 `vendor/` 目录分发，`uv sync --locked` 会自动从本地 wheel 解析，无需手动处理。

### 1. 克隆并安装依赖

```powershell
git clone https://github.com/Windpicker-owo/Purrcept-Engine.git
cd Purrcept-Engine
uv sync --locked
```

按需安装可选依赖（例如启用 Web 后台和 QQ）：

```powershell
uv sync --locked --extra web --extra qq
# 或一次性安装全部内置插件依赖：
uv sync --locked --extra all
```

如使用传统 `pip`（需 Python 3.12 虚拟环境），请显式指定 `vendor/` 目录：

```powershell
python -m pip install --find-links vendor .
# 带可选功能：
python -m pip install --find-links vendor ".[web,qq]"
```

### 2. 初始化配置并体检

```powershell
uv run purrcept-engine init        # 交互式向导，1 分钟生成带完整注释的 purrcept.toml
uv run purrcept-engine doctor      # 检查环境、依赖、占位符与数据库状态
```

- 只需配置 **1 个生成模型**（支持 DeepSeek、OpenAI、Gemini、OpenRouter 以及本地 Ollama / vLLM / LM Studio 免密接口）即可跑通。
- `api_key` 支持 `${OPENAI_API_KEY}` 等环境变量引用；本机或局域网免密服务可直接留空 `""`。
- 专用判断模型（JEV 等）为**完全可选项**：省略时所有刺激直接唤醒主脑，随时可后续追加。

### 3. 启动引擎

```powershell
uv run purrcept-engine run          # 默认开启终端对话并输出人类可读日志
uv run purrcept-engine --debug run  # 需要排障时开启 DEBUG 日志与详细堆栈
```

安装 `--extra web` 并在 `purrcept.toml` 中开启 `[web] enabled = true` 后，启动会输出本机管理后台地址（默认 `http://127.0.0.1:8765`），提供 8 项桌面导航工作台（`首页 / 对话 / 审查 / 记忆 / 设备 / 记录 / 用量 / 设置`）：支持网页对话调试、人工行为审查（逐轮查看刺激与回执并提交好/坏评价直达前台主脑；后台自动 LLM 行为评审已移除）、Markdown 手账管理、可视化/源码双模配置编辑、SQLite 存储体积监控与一键清理，以及内嵌声线调音室与 Live2D 表演调节。

想离线体验隔离 Worker 与嵌入调用，可运行仓库随附的两个示例：

```powershell
uv run python examples/custom_plugin.py   # 零配置离线运行：演示自定义插件声明与隔离 Worker 调用
uv run python examples/action.py          # 加载本地 purrcept.toml（需先 init 且 console = true）执行控制台行动
```

更完整的全新环境部署步骤与常见问题排查，请参阅 **[快速部署指南](docs/getting-started.md)**。

## 内置插件与能力

所有插件均在 `purrcept.toml` 中显式启用；仅声明配置不会打开硬件或联网。使用 `uv run purrcept-engine plugins [插件名]` 可随时查看字段说明与 TOML 示例。

| 插件 | 能力路径 | 功能简介 | 额外依赖 |
| --- | --- | --- | --- |
| `notebook` | `me.notebook.*` | Markdown 手账、局部编辑、附件保存、技能与后台增量记忆整理 | 无 |
| `clock` | `me.clock.*` | 读取当前时间与单次/每日闹钟 | 无（Windows `tzdata` 已内置） |
| `bed` | `me.bed.*` | 自主睡眠与起床（入睡后普通刺激只记历史，不吵醒） | 无 |
| `qq` | `me.phone.qq.*` | 经 OneBot v11 WebSocket 收发 QQ 消息、图片、语音、文件与空间 | `qq` |
| `phone` | `me.phone.*` | 连接 Purrcept Go 安卓端聊天、头像同步与基础操作 | `phone` |
| `computer` | `me.computer.*` | 桌面截图、连续观察与宿主 PowerShell 前/后台命令 | 无 |
| `browser` | `me.computer.browser.*` | 网页搜索、打开、正文提取、点击输入与截图 | `browser` |
| `meme` | `me.computer.meme.*` | 中文热梗检索、本地收藏与每日新梗提醒 | 无 |
| `microphone` | `me.microphone.*` | TTS 语音合成、FFmpeg DSP 音效处理与本地播放 | 本机 FFmpeg / FFplay |
| `voice_input` | `me.voice_input.*` | 本地麦克风收音、Silero VAD 分段打断与实时 ASR / 原声输入 | `voice-input` |
| `live2d` | `me.live2d.*` | VTube Studio 表情、注视、语音韵律动作与口型同步 | `live2d` |
| `gpt_image` | `me.computer.gpt_image.*` | 调用 OpenAI Images API 生成与编辑图像 | 无 |
| `subagent` | `me.activity` | 受控后台子代理（调研 / 起草 / 自定义白名单能力委托） | 无 |

此外，宿主默认装配看图（`me.view_image`）、听音频（`me.listen_audio`）与跨通道贴纸库（`me.stickers.*`）。仓库根目录 `plugins/bilibili/` 还随仓提供了一个只读 B 站本地插件（`local/bilibili:factory`）。详细说明见 **[插件目录](docs/plugins/README.md)**。

## 常用 CLI 命令

```powershell
uv run purrcept-engine init [--template] [--force]     # 交互式配置向导（--template 生成注释模板；--force 备份后覆盖）
uv run purrcept-engine check [--migrate]               # 校验配置语法、模型引用与待迁移项（--migrate 自动升级 v1）
uv run purrcept-engine doctor [--probe]                # 体检环境、依赖、外部程序与数据库（--probe 探测模型接口）
uv run purrcept-engine migrate [--dry-run]             # 将旧版 v1 配置无损升级至 schema_version = 2（--dry-run 仅预览）
uv run purrcept-engine plugins [名称]                  # 查看内置插件列表与可直接复制的配置片段
uv run purrcept-engine catalog                         # 打印当前配置装配的 me.* 能力目录
uv run purrcept-engine run                             # 启动宿主（--debug / --log-level 调整日志详细度）
uv run purrcept-engine db stats|clean|vacuum|check|migrate  # 离线统计、清理、压缩、校验与升级 SQLite 数据库
```

## 项目结构

```text
src/purrcept_engine/
├── app/              配置 schema 与迁移、CLI、宿主装配与本地 Web 后台
├── domain/           纯领域编排：刺激协调、连续会话、上下文容量、行动目录与活动状态
├── infrastructure/   SQLite v19 存储、模型传输客户端、Windows 隔离 Worker 与日志
├── plugin_system/    面向插件作者的统一契约（Blueprint / Ports / Runtime）
└── plugins/          13 个内置插件与默认基础能力实现
```

## 文档导航

| 文档 | 内容 |
| --- | --- |
| [快速部署指南](docs/getting-started.md) | 干净 Windows 环境从零克隆、安装、配置、体检到首次对话与 WebUI |
| [配置说明](docs/configuration.md) | `schema_version = 2` 配置详解、自动迁移、JEV 判断模型、存储保留与多主体同住 |
| [架构与核心原理](docs/architecture.md) | 3 分钟全局导读、五层依赖边界、完整运行链路与插件开发契约 |
| [插件目录](docs/plugins/README.md) | 全部 13 个内置插件与 B 站本地插件的配置与用法说明 |
| [运维、调试与开发](docs/operations.md) | SQLite v19 维护与升级、日志与 VS Code 调试、前端构建与发版打包 |
| [贡献指南](CONTRIBUTING.md) | 工程哲学、注释规范、类型与测试验证流程 |

## 许可证

本项目基于 [MIT License](LICENSE) 开源。
