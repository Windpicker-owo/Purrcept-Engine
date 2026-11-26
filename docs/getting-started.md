# 快速部署指南

本指南带你在一台全新的 **Windows x64** 电脑上，从克隆仓库到跑通第一次对话与 Web 管理后台。整个流程约 3–5 分钟。

---

## 1. 环境要求

- **操作系统**：Windows 10 / 11（x64）
- **Python**：3.12（`>=3.12,<3.13`）
- **包管理工具**：推荐 [`uv`](https://docs.astral.sh/uv/)（自动拉取 Python 3.12 并解析仓内锁文件）
- **模型接口**：任意 OpenAI 兼容 API（DeepSeek、OpenAI、OpenRouter、SiliconFlow 等）、Gemini 原生 API，或本机运行的 Ollama / vLLM / LM Studio

> 仅在二次开发 WebUI 前端时才需要 Node.js 24；日常运行直接使用随包预编译的静态资源，**无需安装 Node.js**。

---

## 2. 克隆仓库并安装

### 方式 A：使用 `uv`（推荐）

```powershell
git clone https://github.com/Windpicker-owo/Purrcept-Engine.git
cd Purrcept-Engine

# 最小安装（终端对话 + Notebook + Clock + Bed + Computer 等无额外依赖插件）
uv sync --locked

# 推荐安装（加上本机 Web 管理后台）
uv sync --locked --extra web

# 按需组合多个插件依赖（例如 Web + QQ + 浏览器）
uv sync --locked --extra web --extra qq --extra browser

# 或一次性安装全部内置插件依赖
uv sync --locked --extra all
```

### 方式 B：使用传统 `pip`

`purrcept_litellm` 适配库当前随仓库 `vendor/` 目录提供 wheel 文件。使用 `pip` 安装时，请先激活 Python 3.12 虚拟环境，并加上 `--find-links vendor`：

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1

python -m pip install --find-links vendor .
# 带 Web 管理后台与 QQ：
python -m pip install --find-links vendor ".[web,qq]"
# 全部可选依赖：
python -m pip install --find-links vendor ".[all]"
```

**可选依赖（extras）一览：**

| Extra 名称 | 对应功能 | 备注 |
| --- | --- | --- |
| `web` | 本机 Web 管理后台、声线调音室、Live2D 调节室 | 推荐新手安装 |
| `qq` | QQ 插件（OneBot v11 WebSocket） | — |
| `phone` | 安卓 Purrcept Go 手机接入与配对 | 包含 TLS 证书与二维码生成依赖 |
| `browser` | 浏览器检索与网页阅读 | 需本机已安装 Chrome / Edge |
| `voice-input` | 本机麦克风收音、VAD 与 ASR | 额外需运行 `setup` 下载 Silero VAD 模型 |
| `live2d` | VTube Studio 身体表达 | 需本机运行 VTube Studio |
| `all` | 上述全部内置可选依赖 | 一键装齐 |

> `tomlkit`（配置迁移与无损保存）与 Windows 所需的 `tzdata`（IANA 时区数据）已内置为核心依赖，不再需要额外安装。

---

## 3. 生成配置文件

运行交互式向导生成 `purrcept.toml`（该文件已在 `.gitignore` 中忽略，不会被意外提交）：

```powershell
uv run purrcept-engine init
```

向导会依次引导你：
1. 选择模型服务商预设（DeepSeek / OpenAI / OpenRouter / 本地免密 Ollama·LM Studio·vLLM / 自定义兼容网关）
2. 填写接口地址、主对话模型 ID 与密钥（支持 `${OPENAI_API_KEY}` 等环境变量；本机/局域网免密服务直接回车留空）
3. 询问是否配置可选的**专用快速判断模型（如 JEV）**——新手直接回车跳过即可（消息直连主脑）
4. 设定角色名字与一句话简介
5. 询问是否默认开启基础随身插件（Notebook + Bed + Clock），以及在已安装 `web` extra 时是否默认开启本机 WebUI

如果你偏好手写配置，可以直接导出带逐项中文注释的标准模板（目标文件已存在时加 `--force` 会先备份再覆盖）：

```powershell
uv run purrcept-engine init --template
```

---

## 4. 环境体检与校验

首次启动前，运行一次 `doctor` 确认环境与配置无误：

```powershell
uv run purrcept-engine doctor
```

`doctor` 会自动检查：
- Python 版本与已安装的 extras 是否覆盖了已启用插件
- 配置文件 `schema_version` 合法性与未替换的占位符（如 `replace-with-your-model`）
- 外部依赖程序是否存在（例如启用语音输出时的 `ffmpeg` / `ffplay`）
- SQLite 数据目录与数据库健康状况

如果希望同时测试模型接口连通性，可追加 `--probe`：

```powershell
uv run purrcept-engine doctor --probe
```

只想做纯静态配置校验，也可以运行 `uv run purrcept-engine check`（遇到旧版 v1 配置时，可加 `--migrate` 自动备份升级后再校验）。

---

## 5. 跑通第一次对话

```powershell
uv run purrcept-engine run
```

启动后你会看到带本地时间戳的生命周期日志（`[刺激入站]`、`[主脑思考]`、`[能力调用]`、`[行动完成]`）。

当 `console = true` 时，直接在终端输入一句话并按回车即可对话。

> **小提示**：在 Purrcept Engine 中，主脑输出的普通文本属于内部思考，只有显式调用 `me.console.output(...)`（或 `me.phone.qq.send(...)` 等其他输出能力）才会真正向你表达。这是引擎设计的核心特征。

按 `Ctrl+C` 触发优雅关闭；关闭过程中再次按 `Ctrl+C` 可强制退出。

想在不消耗任何模型 Token 的情况下验证隔离 Worker 沙箱与嵌入调用，可以运行随仓示例：

```powershell
uv run python examples/custom_plugin.py   # 零配置离线运行：演示自定义插件与隔离 Worker 调用
uv run python examples/action.py          # 加载当前目录 purrcept.toml（需 console = true）执行一次控制台行动
```

---

## 6. 开启 Web 管理后台

1. 确保已安装 `web` 依赖：`uv sync --locked --extra web`
2. 在 `purrcept.toml` 中开启 Web 开关：

```toml
[web]
enabled = true
port = 8765
```

3. 重新运行 `uv run purrcept-engine run`，在浏览器打开终端打印的本机地址（默认 `http://127.0.0.1:8765`）。

后台桌面端提供 **8 项统一导航工作台**（`首页 / 对话 / 审查 / 记忆 / 设备 / 记录 / 用量 / 设置`）：
- **首页**：实时查看运行状态、行动路径摘要、配置异常或占位符提醒横幅以及桌角活页手账摘录
- **对话**：在网页里实时发消息、查看思考进度并跳转到本轮时间线详情
- **审查**：人工行为审查工作台——逐轮（或按行动 / 能力调用）查看当时的完整刺激与执行回执，并提交「好 / 坏」评价与留言，评价直接送达前台主脑（后台自动 LLM 行为评审已移除）
- **记忆**：浏览、搜索、新建、在线编辑、重命名/移动与删除 Notebook 的 Markdown 手账与技能卡，支持未保存离开提醒与 GFM 表格预览
- **设备**：查看与控制安卓手机扫码配对、QQ、电脑画面预览、麦克风收音与 VAD 自动停播开关，以及内嵌**声线调音室**（A/B 干湿声同步对比）与 **Live2D 表演**滑块热调
- **记录**：按时间线查看每轮行动的代码、输出与逐次调用回执，并查看后台活动（如 `subagent`），支持一键跳转到「审查」页
- **用量**：按模型与时间范围统计 Token 消耗、缓存命中率与延迟趋势
- **设置**：顶部展示配置校验错误与占位符横幅；可视化（人设与主脑 / 模型与插件 / 存储策略）或 TOML 源码双模式编辑配置（快速注意下拉框仅列 `kind = "decision"` 专用判断模型，`tomlkit` 无损写回并自动滚动备份），同时监控 SQLite 与外置媒体占用并支持**一键清理过期数据**

---

## 7. 下一步：接入插件与可选 JEV 判断模型

### 启用第一个插件

随时查看内置插件说明与可直接复制的 TOML 片段：

```powershell
uv run purrcept-engine plugins           # 查看全部 13 个内置插件
uv run purrcept-engine plugins notebook  # 查看 Notebook 记忆插件配置示例
uv run purrcept-engine plugins qq        # 查看 QQ 插件配置示例
```

把需要的 `[[plugins]]` 片段复制到 `purrcept.toml` 末尾，重启宿主即可生效。详见 **[插件目录](plugins/README.md)**。

### 配置专用快速判断模型（可选）

当你接入高频 QQ 群聊等嘈杂渠道、不希望每条群消息都唤醒昂贵的主脑模型时，可以配置一个专用的轻量判断模型（`kind = "decision"`，例如 JEV）：

```toml
[models.attention]
kind = "decision"
model = "eu_jev/jev-1"
api_base = "https://your-jev-gateway.example/v1"
api_key = "${JEV_API_KEY}"
input_limit = 12000
supports_contents = ["text", "image"]

[subject]
foreground = "main"
attention = "attention"
```

详细协议与支持的服务商前缀（含本地 Ollama / vLLM / LM Studio 与 OpenRouter）见 **[配置说明](configuration.md#专用判断模型与快速注意可选)**。

---

## 8. 常见问题排查

### 运行测试或独立脚本时卡在 LiteLLM 联网拉取价格表

`purrcept-engine` CLI 与 `import purrcept_engine` 已默认启用本地价格表；如果在执行 `pytest` 或其他先于 `purrcept_engine` 导入 `litellm` 的脚本时遇到网络阻塞，可在 PowerShell 中显式设置：

```powershell
$env:LITELLM_LOCAL_MODEL_COST_MAP = "True"
```

### `pip install .` 提示找不到 `purrcept_litellm>=0.2.3`

请改用 `uv sync --locked`，或在 `pip` 命令中加上 `--find-links vendor`：

```powershell
python -m pip install --find-links vendor .
```

### 升级仓库后旧版 `purrcept.toml` 报错

新版配置采用 `schema_version = 2`，移除了已下线的旧版 v1 后台反思配置，并将快速注意评估限定为专用判断模型。运行自动迁移命令即可无损升级并自动备份原文件：

```powershell
uv run purrcept-engine migrate --dry-run   # 先预览将要做的变更
uv run purrcept-engine migrate             # 执行升级（保留原有注释与环境变量）
```

### 想看更详细的错误堆栈

在任意命令前加上 `--debug`（例如 `uv run purrcept-engine --debug run`），同时可在 `<data_dir>/logs/` 下查看结构化 JSON Lines 日志文件。
