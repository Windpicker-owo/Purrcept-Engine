# 电脑与浏览器插件（`computer` & `browser`）

这两个插件让主体可以查看当前 Windows 桌面、执行受控宿主命令以及上网检索和阅读网页。`browser` 挂载在 `computer` 节点下（`me.computer.browser.*`），使用前需同时启用 `computer`。

---

## 电脑插件（`computer`）

无需额外 Python 依赖。默认不会自动采集桌面或运行命令，主体必须先显式调用 `me.computer.connect()`。

### 配置示例

```toml
[[plugins]]
instance_id = "computer"
entry = "computer"

[plugins.config]
screenshot_dir = ".purrcept/computer-screenshots"   # 显式截图的本地保存目录
```

### 桌面截图与连续观察

- `await me.computer.connect()` / `await me.computer.disconnect()`：显式建立或断开桌面观察会话。
- `await me.computer.screenshot(target="foreground_monitor")`：在独立采集子进程中截取原始分辨率 JPEG，保存为数据库媒体并在 `screenshot_dir` 写入本地文件，返回绝对 `path`（默认位于 `.purrcept/` 内，可直接交给 `me.phone.qq.send(images=[shot["path"]])` 发送）。
- 连续观察（通过活动控制）：按间隔监测画面变化并交付主脑，不逐帧落盘。

### 宿主 PowerShell 命令（前台 & 后台托管）

> [!WARNING]
> `me.computer.command` 以当前 Engine 进程的 Windows 账号和环境变量在宿主机直接运行 PowerShell 脚本，拥有该账号的文件、程序与网络权限。请仅在你明确信任的场景下启用 `computer` 插件。

**前台同步命令**（默认超时 30 秒，范围 0.1–300 秒，每路输出保留前缀上限默认 32 KiB）：

```python
from world import me

await me.computer.connect()
res = await me.computer.command(
    command="Get-ChildItem -Force",
    cwd=".",
    timeout_seconds=30,
)
```

**后台托管长时任务**（适合下载、构建、长脚本等）：

```python
from world import me

await me.computer.connect()
job = await me.computer.command(
    command="curl.exe -L -o model.bin https://example.com/model.bin",
    background=True,
    label="下载模型",
    max_runtime_seconds=3600,   # 最长运行秒数（1..86400，null 不限时）
    notify_on_exit=True,        # 完成或异常退出时自动投递唤醒通知
)

# 列出任务、读取末尾输出、增量续读或随时终止整个进程树
await me.computer.command_task(operation="list")
out = await me.computer.command_task(operation="read", task_id=job["task_id"], tail_bytes=8192)
more = await me.computer.command_task(
    operation="read",
    task_id=job["task_id"],
    stdout_offset=out["next_stdout_offset"],
)
await me.computer.command_task(operation="stop", task_id=job["task_id"])
```

- 每个命令运行在独立的 Windows Job 对象中；超时、显式 `stop`、`disconnect()` 或关闭 Engine 时会自动回收整棵子孙进程树。
- 后台任务 `stdout` / `stderr` 各自维护有界滚动缓冲（默认 256 KiB），并自动提取 `\r` 进度条的最新一行。

---

## 浏览器插件（`browser`）

基于 `patchright` + `trafilatura`，为模型提供网页搜索、打开、正文提取、节点快照交互与截图能力。首次实际调用时才延迟启动浏览器进程。

### 安装与配置

```powershell
uv sync --locked --extra browser
```

在 `purrcept.toml` 中同时启用 `computer` 与 `browser`：

```toml
[[plugins]]
instance_id = "computer"
entry = "computer"

[[plugins]]
instance_id = "browser"
entry = "browser"

[plugins.config]
computer_id = "computer"
channel = "chrome"                       # 本机浏览器渠道（如 "chrome" / "msedge"），或改用 executable_path
headless = true                          # 是否无头运行
user_data_dir = ".purrcept/browser-profile"
search_engine = "bing"                   # 可选 "bing" 或 "duckduckgo"
allowed_hosts = []                       # 可选域名白名单（支持 "*.example.com"）
blocked_hosts = []                       # 可选域名黑名单（优先于白名单，覆盖重定向与弹窗）
```

### 主脑可用能力（`me.computer.browser.*`）

| 能力 | 说明 |
| --- | --- |
| `search` | 通过配置的搜索引擎检索并返回结构化结果列表 |
| `open` | 导航到指定 HTTP(S) URL，返回页面标题、状态与重定向/验证码拦截线索 |
| `read` | 使用 `trafilatura` 提取页面正文为 Markdown 或纯文本，支持大页面分页续读 |
| `snapshot` | 生成当前页面的可交互节点树与临时元素句柄 `ref` |
| `click` / `type` / `scroll` | 基于当前 `ref` 执行点击、输入（可选回车提交）与页面滚动 |
| `screenshot` / `save_image` | 截取视口/整页 JPEG 或保存页面原图 |
| `status` | 查看当前浏览器标签页状态 |

### 常用配置项

| 字段 | 默认值 | 说明 |
| --- | --- | --- |
| `cdp_url` | `""` | 可选：连接已开启远程调试端口的浏览器实例 |
| `executable_path` | `None` | 手动指定浏览器可执行文件路径 |
| `navigation_timeout_seconds` | `45` | 页面加载超时（秒） |
| `action_timeout_seconds` | `30` | 单次点击/输入超时（秒） |
| `max_chars` | `8000` | 单次正文读取最大字符数 |
| `screenshot_max_files` | `20` | 本地截图缓存保留上限 |
