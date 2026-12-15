<p align="center">
  <img src="./assets/readme/hero.svg" width="100%" alt="Purrcept Engine，个人 AI 伙伴的运行引擎。示例请求：帮我把今天的想法记下来。">
</p>

**Purrcept Engine** 让个人 AI 伙伴在你的电脑或服务器上持续运行。你可以在网页里聊天，接入 QQ、语音或定时提醒，再到工作台的「轨迹」页查看它收到了什么、调用了哪些能力，以及每一步的结果。

[快速部署](docs/getting-started.md) · [运维与开发](docs/operations.md) · [离线插件示例](examples/custom_plugin.py)

## 快速开始

支持 **Windows x64** 和 **Linux x86_64**，使用 **Python 3.12**。准备好 [uv](https://docs.astral.sh/uv/) 和一个生成模型的服务地址、模型名及密钥。本机免密服务可留空密钥。

```powershell
git clone https://github.com/Windpicker-owo/Purrcept-Engine.git
cd Purrcept-Engine
uv sync --locked --extra web
uv run --no-sync purrcept-engine init
uv run --no-sync purrcept-engine doctor
uv run --no-sync purrcept-engine run
```

在交互式终端运行 `init`，按向导开启本机 WebUI。启动后打开终端打印的地址，发送第一条消息。WebUI 已随包构建，运行时无需 Node.js。

已有配置时跳过 `init`，在 `purrcept.toml` 的 `[web]` 段设置 `enabled = true`。非交互环境下，`init` 只写出模板，请先填写模型配置再运行体检。

只使用终端可省略 `--extra web`。使用 pip 时，在仓库根目录激活 Python 3.12 虚拟环境，执行 `python -m pip install ".[web]"`，再直接运行上面的 `purrcept-engine` 命令。

## 一条消息如何变成手账

<p align="center">
  <img src="./assets/readme/lifecycle.svg" width="100%" alt="记录想法的示例流程：消息进入收件箱，主脑判断意图，Python Worker 调用笔记能力，将内容写入 Markdown。">
</p>

以「帮我把今天的想法记下来」为例。在向导中保留默认的基础插件即可启用 Notebook。已有配置可用 `purrcept-engine plugins notebook` 查看配置示例。

- **接收消息**　每个主体有自己的收件箱和连续会话。默认由主脑直接处理消息，也可以配置专用判断模型做分流。
- **执行行动**　主脑通过隔离的 Python Worker 调用已启用的 `me.*` 能力。普通模型文本留在内部，发消息、写文件等操作都需要显式调用。
- **查看结果**　在「轨迹」里核对行动回执，在「日记」里查看写入的 Markdown。笔记原文保存在磁盘上，SQLite 维护检索索引。

电脑插件可以用宿主账号执行命令。按需启用文件、浏览器和桌面权限，部署前请阅读[平台要求与插件配置](docs/getting-started.md)。

## 离线试跑与排查

同步依赖后，无需模型或配置文件即可运行自定义插件示例。它在临时目录启动宿主，调用 `me.greeter.hello` 并打印执行结果。

```powershell
uv run --no-sync python examples/custom_plugin.py
```

| 目的 | 命令 |
| --- | --- |
| 查看命令帮助 | `purrcept-engine --help` |
| 写出带中文注释的配置模板 | `purrcept-engine init --template` |
| 查看内置插件和配置片段 | `purrcept-engine plugins` 或 `purrcept-engine plugins qq` |
| 校验本地配置和依赖 | `purrcept-engine check` |
| 查看当前装配的能力与参数 | `purrcept-engine catalog` |

表中命令在已激活的虚拟环境中运行。使用 uv 时可在命令前加 `uv run --no-sync`。

## 许可证

[MIT License](LICENSE)
