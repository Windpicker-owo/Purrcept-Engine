<p align="center">
  <img src="./assets/readme/hero.svg" width="100%" alt="Purrcept Engine 示意图：持续在线的 AI 主体宿主，收到消息、语音或到点提醒后自主决定观察或行动。">
</p>

<h1 align="center">Purrcept Engine</h1>

<p align="center">
  <strong>连续主体宿主与显式行动引擎</strong> — 为个人 AI 伙伴打造的统一感知世界、一次性 Python 行动沙箱与 Markdown 长期记忆框架。
</p>

<p align="center">
  <a href="docs/getting-started.md">快速部署</a> ·
  <a href="docs/operations.md">运维与开发</a>
</p>

---

**Purrcept Engine** 是一个面向个人场景的实验性连续主体宿主：

- **唯一主体世界**：所有外部事件作为刺激进入统一收件箱，由可选专用判断模型（`kind = "decision"`）分流，主脑在连续会话中自主决策。
- **显式 Python 行动沙箱**：主脑通过隔离的 Python Worker 运行受限异步 Python 代码显式调用 `me.*` / `world.*` 能力对外产生效果；普通文本仅为内部思考。
- **Markdown 长期记忆 + 自维护 SQLite v19**：磁盘上的 Markdown 手账是唯一记忆权威，大媒体外置存储并按保留策略自动回收。

<p align="center">
  <img src="./assets/readme/lifecycle.svg" width="100%" alt="刺激生命周期：01 刺激入站 -> 02 轻量注意评估 -> 03 主脑连续会话 -> 04 隔离 Worker 执行 me.* 显式行动 -> 05 Markdown Notebook 长期记忆。">
</p>

## 快速开始

> [!IMPORTANT]
> 支持 **Windows x64** 和 **Linux x86_64 无桌面部署**，两者均使用 **Python 3.12**。
> Linux 可用文件、Shell、后台任务和无头浏览器，Windows 另支持桌面采集与持续观察。有图形会话时可选装 [Cua Driver 窗口操作](docs/getting-started.md#可选的桌面操作cua-driver)。
> 推荐使用 [`uv`](https://docs.astral.sh/uv/) 管理环境；由于 `purrcept_litellm` 适配库当前随仓库 `vendor/` 目录分发，`uv sync --locked` 会自动从本地 wheel 解析，无需手动处理。

```powershell
git clone https://github.com/Windpicker-owo/Purrcept-Engine.git
cd Purrcept-Engine
uv sync --locked                  # 最小安装；按需追加 --extra web / --extra all
uv run purrcept-engine init       # 交互式配置向导（仅需 1 个模型，本机免密可留空 api_key）
uv run purrcept-engine doctor     # 环境与配置体检
uv run purrcept-engine run        # 启动宿主
```

如使用传统 `pip`（需 Python 3.12 虚拟环境），请显式指定 `vendor/` 目录：

```powershell
python -m pip install --find-links vendor .
```

更多安装选项、Web 后台与排查见 [快速部署指南](docs/getting-started.md)；运维、调试与发版见 [运维与开发](docs/operations.md)。

## 自省命令与离线示例

全部配置模板、13 个内置插件说明、当前已装配 `me.*` 能力目录及命令行帮助均直接由引擎本身提供：

```powershell
uv run purrcept-engine --help               # 完整子命令说明
uv run purrcept-engine init --template      # 导出带完整中文注释的配置模板
uv run purrcept-engine plugins [插件名]     # 查看全部内置插件字段说明与 TOML 片段
uv run purrcept-engine catalog              # 查看当前配置装配的 me.* 能力与参数 Schema
uv run python examples/custom_plugin.py     # 零配置离线运行：自定义插件与隔离 Worker 示例
uv run python examples/action.py            # 加载本地 purrcept.toml 执行控制台行动示例
```

## 许可证

本项目基于 [MIT License](LICENSE) 开源。
