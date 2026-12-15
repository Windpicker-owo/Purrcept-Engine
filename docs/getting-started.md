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
- 无桌面的 Linux 不装配前台窗口、截图或持续观察能力。Windows 保留原有 PowerShell、WSL 和桌面采集行为。Windows 无桌面服务可在 `computer` 的 `[plugins.config]` 下设置 `desktop = false`。
- `me.computer.status()` 提供 `platform`、`shell`、`desktop_capture` 和连接状态。浏览器独立启动，使用专用配置目录，不依赖屏幕采集。

### 可选的桌面操作（Cua Driver）

默认配置不启用 CUA，也不会启动驱动。Windows 需要已登录且解锁的桌面。安装时保留已用的其他 extra。以下命令在 Engine 仓库根目录执行。

```powershell
uv sync --locked --extra web --extra cua
uv run --no-sync python scripts/verify_cua_windows.py
```

验证脚本创建不激活的临时窗口，只查询本进程的窗口，通过真实 Worker 写入中文并切换复选框。它使用临时数据目录，不读取个人配置，不请求模型。若 Windows 提示启动器正被占用，可先正常停止运行中的 Engine。当前环境已安装驱动时可直接执行第二条命令。

在 `purrcept.toml` 中找到现有的 `computer` 实例，在它的 `[plugins.config]` 中加入 `cua_mode`。没有该实例时才添加整段。

```toml
[[plugins]]
instance_id = "computer"
entry = "computer"
[plugins.config]
cua_mode = "background"
```

重启后用 `uv run --no-sync purrcept-engine catalog` 检查 `me.computer.desktop.*`。原有的 `desktop` 布尔开关只控制 Windows 原生截图和持续观察，两者可以独立使用。

| cua_mode | 可用范围 |
| --- | --- |
| `off` | 默认值，不装配窗口工具 |
| `observe` | 枚举窗口，读控件树、窗口截图和等待标签 |
| `background` | 允许后台点击、输入、按键、滚动、拖动和助手光标标记 |
| `foreground` | 增加窗口激活、位置与大小控制。其他输入仍默认后台，须逐次显式传 `foreground=True` 或支持的 `foreground="if_needed"` 才可借用焦点 |

**Windows 接管提示**　覆盖层沿用 WebUI 的猫头标志和配色，深浅色跟随 Windows 应用主题。只读观察不弹窗。后台输入时，目标位置短暂显示带角色名的橙色助手光标。实际请求前台操作时，目标显示器先显示橙色边框与顶部提示条，首次输入前留出 0.65 秒。连续操作同一窗口会复用提示，最后一次前台动作结束约 2 秒后自动隐藏。提示不抢焦点，除停止按钮外可穿透点击。

提示条出现时按 `Esc` 或点击「停止」即可将该电脑的 CUA 切换为只读。Esc 仅在提示显示期间被占用。若快捷键冲突或提示无法显示，Engine 会拒绝这次前台输入。提示使用 Windows 10 2004 及以上版本的截图排除功能，第三方录屏工具不一定遵守。Linux 保留 Web 设备页控制。

只预览接管条和停止入口可运行以下命令。预览会在 8 秒后自动退出，不向应用发送输入。

```powershell
uv run --no-sync python scripts/verify_cua_windows.py --preview-overlay
```

Web 设备页可以暂停桌面输入，或在配置上限内切换权限。暂停后仍能读取窗口，断开连接会释放驱动。断开重连保留面板选择，重启恢复配置值。暂停不能撤销已送达系统的输入。Windows 在前台操作前检测用户输入，后台操作时只在目标处于前台时检查。检测到快照之后的新输入会暂停控制，需通过面板恢复或重启。Linux 没有这项输入检测。

**真实权限**　CUA 的模式只约束这些窗口工具。宿主文件和命令仍有当前账号的权限。控件文字、截图和输入参数可能出现在模型上下文与本地回执中，请勿使用敏感窗口或传入密码。首次尝试建议使用测试账号和空白文档。

主脑可先在一次行动中枚举窗口。

```python
from world import me

await me.computer.connect()
return await me.computer.desktop.windows()
```

选择回执中的目标 `window_id` 后，用 `snapshot(window_id=...)` 获取控件引用。需要像素定位时加 `screenshot=True`，再用 `click(snapshot_id=..., x=..., y=...)`。坐标以本次窗口截图左上角为原点。优先使用 `click(ref=...)` 或 `type(ref=..., text=...)`，整体赋值需传 `replace=True`。

**连续操作**　把能确定的步骤写在同一次行动里。点击、输入、按键和滚动默认只走后台。任务允许借用前台时，可以逐次传 `foreground="if_needed"`。仅当前台权限已开启且驱动明确拒绝后台投递时，才在本次调用内重新检查窗口、显示接管条并切换到前台。结果未知、超时或用户干预都不会触发重试。

例如，已知网页只有一个搜索框，搜索结果页标题包含“搜索结果”，可以在同一次行动里完成输入和提交。示例中的 `window_id` 用实际窗口引用替换。

```python
from world import me

view = await me.computer.desktop.snapshot(window_id="w...", limit=250)
fields = [e for e in view.elements if e.role == "Edit" and e.get("in_web_content") and e.get("ref")]
if len(fields) != 1:
    return "需要定位搜索框"
typed = await me.computer.desktop.type(ref=fields[0].ref, text="猫", foreground="if_needed")
if not typed.get("next_snapshot_id"):
    return "需观察输入结果，不要重复输入"
page = await me.computer.desktop.press(
    snapshot_id=typed.next_snapshot_id, key="Enter", foreground="if_needed", expect_title="搜索结果"
)
return page.get("after")
```

- 每次输入消耗一张快照，引用最长有效 120 秒。核实文本插入或替换后可用 `next_snapshot_id` 继续。按键、点击可传 `expect_title` 等待同一窗口的标题出现新片段。网页整页翻动优先用 `press(key="PageDown", ...)` 或 `PageUp`，精细滚动用 `scroll`。命中标题或确认滚动位移时，`after` 包含可直接使用的新快照。仅标题命中不能证明页面已经加载完毕。
- 需要补看时，在原窗口用 `snapshot` 或 `wait` 等待目标控件。换页后可沿用窗口 ID，移动、换窗口或重连后重新枚举。重新枚举会刷新窗口 ID，重新观察会更新快照。
- 回执为 `unknown` 时，行动代码可捕获 `RemoteCapabilityError` 并在同一行动内重新观察，禁止盲目重放。助手光标只标记位置，不保证触发悬停。
- Linux 图形环境需要可用的 X11、D-Bus 和 AT-SPI 等系统组件。用桌面登录账号启动，保留该会话的显示与总线环境。Wayland 的可用操作依赖合成器，详见 [驱动平台说明](https://cua.ai/docs/cua-driver/concepts/platform-support)。无桌面服务器保持 `off` 即可。

### 使用 `pip`

在仓库根目录使用 Python 3.12 创建虚拟环境。以下示例包含 WebUI，两个 Purrcept 依赖均从 PyPI 安装。

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1  # Linux 使用 source .venv/bin/activate
python -m pip install ".[web]"
```

## 2. 初始化、体检与启动

以下命令适用于上面已同步的 uv 环境。使用 pip 时，保持虚拟环境激活并去掉 `uv run --no-sync` 前缀。

```powershell
uv run --no-sync purrcept-engine init      # 交互式向导生成 purrcept.toml（--template 导出注释模板）
uv run --no-sync purrcept-engine doctor    # 检查依赖、占位符、外部程序与 SQLite（--probe 探测模型端点）
uv run --no-sync purrcept-engine run       # 启动宿主（--debug 输出详细调试日志）
```

- 仅需 1 个生成模型即可跑通；支持 `${ENV_VAR}` / `${ENV_VAR:-default}` 插值，本机/局域网免密服务可直接留空 `api_key = ""`。
- 旧版 v1 配置可运行 `uv run --no-sync purrcept-engine migrate --dry-run` 预览，确认后去掉 `--dry-run` 执行备份和升级。
- 查看全部内置插件配置片段与当前 `me.*` 能力目录：运行 `uv run --no-sync purrcept-engine plugins [名称]` 与 `uv run --no-sync purrcept-engine catalog`。
- 启用 Web 后台：安装 `--extra web` 并在向导中选择开启，或在 `purrcept.toml` 的 `[web]` 段设置 `enabled = true`，重启后访问终端打印的本机地址。

### 选择使用场景

交互式 `init` 会把预设写成普通 TOML 字段。之后可以分别调整，重启时不会重新套用预设。直接使用模板或省略调度参数时，采用「高频社交」的预算。

| 场景 | 普通消息等待 / 满批条数 | 每轮请求上限 / 整轮时限 | 单次尝试 / 含重试的请求时限 |
| --- | --- | --- | --- |
| 日常陪伴 | 3 秒 / 12 条 | 16 次 / 15 分钟 | 180 秒 / 300 秒 |
| 高频社交（默认） | 10 秒 / 20 条 | 24 次 / 20 分钟 | 240 秒 / 420 秒 |
| 复杂任务 | 5 秒 / 20 条 | 24 次 / 20 分钟 | 240 秒 / 420 秒 |

普通消息从第一条开始计时，后续消息不会延长等待。满批或收到优先输入时提前提交。QQ 私聊、群内直接 @、网页对话和语音输入可优先唤醒。没有判断模型时，普通消息仍会合批，随后唤醒主脑。需要立即处理时，在 `[subject]` 中设置 `attention_batch_seconds = 0`。

- **模型容量**　向导会请你确认上下文窗口与最大输出，先核对实际端点限额。通用模板为 64,000 / 16,384。省略 `max_output_tokens` 时，上限取 16,384 和窗口三分之一中的较小值。复杂任务在大窗口预设下建议 32,768。本地部署请按实际加载的窗口调整。输出预留越大，可用输入和历史空间越少。
- **判断与观察**　判断模型的默认输入上限为 12,000，单次尝试 5 秒、含重试共 8 秒。每个来源最近 20 条仅观察消息保留在收件箱中，较早消息折叠后仍可查历史。
- **后台调用**　主动思考默认关闭，开启后默认空闲 600 秒触发。笔记自动召回也默认关闭，仍能主动使用笔记工具。要把检索到的相关片段送入主脑，可在 `[context]` 中设置 `recall_mode = "inject"`。`"shadow"` 只评估不注入，两种模式在配置了判断模型时都可能增加调用。
- **QQ 接入**　新示例使用空白名单，先在 `private_list` 和 `group_list` 中填入允许的号码字符串。已有配置省略过滤设置时仍使用空黑名单。用 `purrcept-engine check` 或 `doctor` 核对接入范围。

升级会保留已写入的参数，省略项按新默认值生效。旧文件中的 `max_output_tokens = 4096` 仍会限制输出。在 WebUI「设置 → 模型」中编辑模型容量，或进入「消息与轮次」调整等待、次数和时限。保存后重启生效。放宽请求预算可能增加等待时间和模型费用。

## 3. 常见问题

### 升级仓库后旧版 `purrcept.toml` 报错

运行 `uv run --no-sync purrcept-engine migrate --dry-run` 预览变更，确认后执行 `uv run --no-sync purrcept-engine migrate` 自动备份升级至 `schema_version = 2`。

### 排查详细异常

在命令前加 `--debug`（如 `uv run --no-sync purrcept-engine --debug run`），结构化文件日志位于 `<data_dir>/logs/`。
