# 快速部署指南

本指南适用于 Windows 桌面和无桌面的 Linux 服务器。

## 1. 环境要求与安装

需要 **Windows 10/11 x64** 或 **Linux x86_64**，以及 **Python 3.12**（仅二次开发 WebUI 前端时需要 Node.js 24）。

### 使用 `uv`（推荐）

```powershell
git clone https://github.com/Windpicker-owo/Purrcept-Engine.git
cd Purrcept-Engine
uv sync --locked                 # 最小安装
uv sync --locked --extra web     # 推荐：附带本机 Web 管理后台
uv sync --locked --extra all     # 一次性安装全部可选依赖（见 pyproject.toml）
```

### Linux 无桌面部署

建议用普通账号在 Debian 12 或 Ubuntu 22.04/24.04 上运行。安装 Git 和 uv 后，在仓库根目录执行以下命令。若只需要文件和命令，可省略 `--extra browser` 和 Chromium 安装步骤。

```bash
uv sync --locked --python 3.12 --extra web --extra browser
uv run --no-sync patchright install chromium
uv run --no-sync purrcept-engine init
uv run --no-sync purrcept-engine doctor
uv run --no-sync purrcept-engine run
```

服务器已安装 Chrome 或 Chromium 时可跳过浏览器下载。最小系统还需浏览器的系统库，可由管理员运行 `.venv/bin/patchright install-deps chromium`。调音室和音频处理需要 FFmpeg。作为服务启动时可在配置顶层设置 `console = false`，并配置 Web 或其他输入渠道。容器中请保留可读的 `/proc`、可写的临时目录和持久化的数据目录。

按需添加下列配置，每个实例只声明一次。

```toml
[[plugins]]
instance_id = "computer"
entry = "computer"

[[plugins]]
instance_id = "browser"
entry = "browser"
[plugins.config]
headless = true
```

- `me.computer.connect()` 显式连接本机。Linux 默认使用 Bash，可指定 `shell="sh"`，安装 PowerShell 后还可指定 `shell="pwsh"`。真实命令继承 Engine 账号的环境和权限。断开会终止托管任务。
- Linux 不装配前台窗口、截图或持续观察能力。Windows 保留原有 PowerShell、WSL 和桌面采集行为。Windows 无桌面服务可在 `computer` 的 `[plugins.config]` 下设置 `desktop = false`。
- `me.computer.status()` 提供 `platform`、`shell`、`desktop_capture` 和连接状态。浏览器独立启动，使用专用配置目录，不依赖屏幕采集。

### 使用 `pip`

`purrcept_litellm` 适配库当前随仓库 `vendor/` 目录提供 wheel 文件。使用 `pip` 安装时，请先激活 Python 3.12 虚拟环境，并加上 `--find-links vendor`：

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1  # Linux 使用 source .venv/bin/activate
python -m pip install --find-links vendor ".[web]"
```

## 2. 初始化、体检与启动

```powershell
uv run purrcept-engine init      # 交互式向导生成 purrcept.toml（--template 导出注释模板）
uv run purrcept-engine doctor    # 检查依赖、占位符、外部程序与 SQLite（--probe 探测模型端点）
uv run purrcept-engine run       # 启动宿主（--debug 输出详细调试日志）
```

- 仅需 1 个生成模型即可跑通；支持 `${ENV_VAR}` / `${ENV_VAR:-default}` 插值，本机/局域网免密服务可直接留空 `api_key = ""`。
- 旧版 v1 配置可运行 `uv run purrcept-engine migrate --dry-run` 预览并自动备份升级至 `schema_version = 2`。
- 查看全部内置插件配置片段与当前 `me.*` 能力目录：运行 `uv run purrcept-engine plugins [名称]` 与 `uv run purrcept-engine catalog`。
- 启用 Web 后台：安装 `--extra web` 并在 `purrcept.toml` 中设置 `[web] enabled = true`，重启后访问终端打印的本机地址。

## 3. 常见问题

### `pip install .` 提示找不到 `purrcept_litellm>=0.2.3`

请改用 `uv sync --locked`，或在 `pip` 命令中加上 `--find-links vendor`：

```powershell
python -m pip install --find-links vendor .
```

### 升级仓库后旧版 `purrcept.toml` 报错

运行 `uv run purrcept-engine migrate --dry-run` 预览变更，确认后执行 `uv run purrcept-engine migrate` 自动备份升级至 `schema_version = 2`。

### 排查详细异常

在命令前加 `--debug`（如 `uv run purrcept-engine --debug run`），结构化文件日志位于 `<data_dir>/logs/`。
