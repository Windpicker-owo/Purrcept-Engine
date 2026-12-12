# 快速部署指南

本指南带你在一台全新的 **Windows x64** 电脑上完成安装、初始化配置与首次对话。

## 1. 环境要求与安装

需要 **Windows 10/11 (x64)** 与 **Python 3.12**（仅二次开发 WebUI 前端时需要 Node.js 24）。

### 使用 `uv`（推荐）

```powershell
git clone https://github.com/Windpicker-owo/Purrcept-Engine.git
cd Purrcept-Engine
uv sync --locked                 # 最小安装
uv sync --locked --extra web     # 推荐：附带本机 Web 管理后台
uv sync --locked --extra all     # 一次性安装全部可选依赖（见 pyproject.toml）
```

### 使用 `pip`

`purrcept_litellm` 适配库当前随仓库 `vendor/` 目录提供 wheel 文件。使用 `pip` 安装时，请先激活 Python 3.12 虚拟环境，并加上 `--find-links vendor`：

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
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
