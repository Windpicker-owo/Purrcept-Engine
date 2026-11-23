# 配置说明

Purrcept Engine 使用清晰易读的 `purrcept.toml` 进行配置，支持**交互式问答向导**、**环境变量插值**（`${ENV_VAR}`）以及**本机/局域网免密模型接入**（如 Ollama、vLLM、LM Studio）。

## 1. 一分钟快速初始化

在终端运行以下命令启动交互式引导向导：

```powershell
uv run purrcept-engine init
```

向导会依次引导你选择模型接入类型（云端 API 或本地免密服务）、填写模型地址与密钥、设定角色名字，并自动为你开启常用的 `notebook`（随身笔记记忆）与 `bed`（自主休息）插件。

如果你更喜欢直接编辑带完整注释的模板文件，可加 `--template` 参数（若需备份覆盖已有文件加 `--force`）：

```powershell
uv run purrcept-engine init --template
```

随时可在终端查阅内置插件的依赖与完整配置示例：

```powershell
uv run purrcept-engine plugins          # 列出所有内置插件概览
uv run purrcept-engine plugins qq       # 查看指定插件的字段解释与可直接粘贴的 TOML 片段
```

校验与启动：

```powershell
uv run purrcept-engine check            # 校验配置语法、模型引用与插件依赖
uv run purrcept-engine run              # 正常启动（终端默认输出人话生命周期日志）
uv run purrcept-engine --debug run      # 开启 DEBUG 级别日志与详细堆栈排查问题
```

## 在同一进程运行多个主体

为每个主体准备独立目录。先运行下面两条命令，分别填写模型、角色和插件配置。

```powershell
uv run purrcept-engine --config subjects/jerrymiao/purrcept.toml init
uv run purrcept-engine --config subjects/kuri/purrcept.toml init
```

在它们上方创建根清单 `purrcept.toml`。

```toml
# 可选：两个主体都可以用看图、听音频能力读取这里的文件。
shared_media_dirs = ["shared/media"]

[web]
enabled = true
port = 8765

[subjects.jerrymiao]
config = "subjects/jerrymiao/purrcept.toml"

[subjects.kuri]
config = "subjects/kuri/purrcept.toml"
```

- 在根清单目录执行 `purrcept-engine check` 或 `purrcept-engine run`。同一进程内，每个主体各自持有数据库、手账、插件实例和模型会话。一个主体休息或停止后，其余主体仍可接收消息。
- 主体 ID 以英文字母开头，后续可用英文字母、数字和下划线。Python 关键字、沙箱保留属性及 `me`、`world`、`capability`、`RemoteCapabilityError` 均不能用作主体 ID。已有清单若使用连字符，须先改名，例如把 `little-cat` 改成 `little_cat`。根清单的 `[web]` 管理整个进程的面板监听。子配置沿用单主体格式，各自支持环境变量插值；根清单不能同时声明 `[subject]`。
- 子配置路径和公共媒体目录相对根清单解析。数据、手账和插件相对路径以各自的子配置目录为基准。`local/包名:factory` 优先查找子配置旁的 `plugins/包名`，缺少该包时再查找根清单旁的同名包。
- 启动和后台保存子配置时均会检查路径和监听地址。不同主体的配置目录、`host.data_dir`、Notebook 根目录及已知内置插件的私有写入路径必须互不重叠，包括规范化后相同或彼此包含。显式公共媒体目录也须与私有路径分开。Web、Phone 与反向 QQ 监听应使用不同端口或互不冲突的绑定地址。
- 多主体清单中的 `me.view_image` 和 `me.listen_audio` 可读取本主体配置目录、数据目录、手账根目录及 `shared_media_dirs` 内的本地文件。检查按文件实际路径进行。
- 终端输入 `@kuri 你好` 即可定向发送，目标需在子配置中开启 `console`。主体输出带 ID，文件日志分别保存在各自数据目录的 `logs/`。数据库维护可用 `purrcept-engine db-stats kuri` 选择主体。
- 面板顶部可切换主体。`GET /api/subjects` 返回登记顺序、主体阶段及默认 ID。如需调试指定主体，可访问 `/api/subjects/kuri/chat`、`/api/subjects/kuri/config` 或 `/api/subjects/kuri/notebooks`。后台配置保存仅写入所选子文件，保留最近五份配置备份，重启后生效。
- 已有单主体配置可继续原样使用，内部 ID 为 `default`，终端仍可直接输入消息，本地媒体仍沿用原读取范围。旧 `/api/...` 路径在多主体下优先指向名为 `default` 的主体，否则指向清单的首个主体。

### 同住同伴与输入准入

清单中有两个以上主体时，每个主体的行动目录都会列出其他同伴。以 jerrymiao 的行动为例：

```python
from world import kuri

state = await kuri.status()
if state.online and not state.sleeping:
    await kuri.whisper(text="要喝茶吗？")
    await kuri.interact(action="递茶", note="杯子有点烫")
```

`status()` 返回主体 ID、展示名、宿主阶段、在线和睡眠状态。离线时睡眠状态为 `None`。两种互动都走普通行动审计，返回接收方的 `input_id` 和准入决定。正文附带发送者 ID 和展示名。清醒时 `wake` 表示已取得前台处理资格，`observe` 表示已记录并等候下一次唤醒。睡眠中返回 `sleeping`，只记历史。目标离线时调用失败。

在根清单登记真实外部账号，并按需调整室内互动上限。账号使用带引号的字符串；同一通道的同一个账号只能归一个主体。

```toml
[subjects.jerrymiao.accounts]
qq = "10001"

[subjects.kuri.accounts]
qq = "20002"

[anti_loop]
max_steps = 4
cooldown_seconds = 300
```

- QQ 群里另一位已登记同伴的普通发言、@ 本主体的消息及其私聊均直接记为观察。入站仍沿用 QQ 的群组和账号过滤设置。自己的发送回声跳过，未登记的发送者沿用普通输入规则。
- 发出一次室内悄悄话或动作计一步，两人轮流说话也共用步数。前四步可唤醒清醒的接收方，从第五步开始只观察。设置 `max_steps = 0` 可将全部室内互动记为观察。非同伴新输入或距离上次室内互动达到冷却秒数后重新计步；外部同伴发言和重放的原生消息均不会重置上限。
- 原文、媒体、证据和准入决定保存在接收方自己的 SQLite。重新启动会从库中恢复步数。待处理的观察可随下一次人类发言、闹钟或空闲唤醒进入前台；收件箱达到容量时优先释放旧同伴观察的待办名额，原文及证据继续保留。

## 2. 最小单模型配置示例

只需声明一个 OpenAI 兼容模型即可同时驱动主脑（`foreground`）、后台反思（`reflection`，省略时自动沿用 `foreground`）与收件箱注意评估（`attention`）：

```toml
console = true

[host]
data_dir = ".purrcept-engine"

[models.main]
model = "openai/deepseek-chat"
api_base = "https://api.deepseek.com/v1"
api_key = "${DEEPSEEK_API_KEY}"   # 支持 ${VAR} 与 ${VAR:-默认值} 环境变量引用

[subject]
foreground = "main"
attention = "main"

[subject.character]
name = "小咕"
one_line = "住在你电脑里的连续在线 AI 伙伴。"
speech_style = "用自然、简短的中文交流。"
```

`api_base` 为可选字段，省略时使用模型服务商的默认地址。生成模型按 LiteLLM
前缀选择协议，例如 `openai/模型名` 使用 OpenAI 兼容协议，`gemini/模型名`
使用 Gemini 原生协议；自建或第三方网关仍可显式填写 `api_base`。
省略地址时仍需提供远程模型的 `api_key`。

### 设置生成模型的思考强度

在现有的 `[models.<名称>]` 下添加 `reasoning_effort = "high"`。请填写该模型支持的档位，例如
`"low"`、`"medium"` 或 `"high"`。省略时由服务商选择默认强度。保存配置后重启 Engine。

强度跟随配置名。若主脑和后台反思引用同一个配置名，它们会使用相同强度。需要不同强度时，
可为同一个服务端模型声明两个配置名，再为 `foreground` 和 `reflection` 分别选择。
专用判断模型 `kind = "decision"` 使用自己的协议。

### 为模型启用代理

在需要代理的模型下填写 `proxy`，支持 HTTP(S) 代理和混合端口的 HTTP 协议：

```toml
[models.studio]
model = "gemini/gemini-4-hydrogen"
api_key = "${GEMINI_API_KEY}"
proxy = "http://127.0.0.1:10808"
```

将端口替换为代理软件的 HTTP 或混合代理端口。`proxy` 也支持 `${ENV_VAR}`
插值；省略时直连，不自动读取 `HTTP_PROXY`、`HTTPS_PROXY` 或 `ALL_PROXY`。
生成、缓存查询及缓存创建共用此模型的代理；专用判断模型也支持该字段。
`api_base` 继续表示模型服务端点，不用于填写本地代理。

### 本地免密模型（Ollama / vLLM / LM Studio）

当 `api_base` 指向本机回环（`localhost`、`127.0.0.1`、`::1`）或局域网私有地址（如 `192.168.x.x`）时，`api_key` 可直接省略或留空 `""`：

```toml
[models.main]
model = "openai/qwen2.5:14b"
api_base = "http://127.0.0.1:11434/v1"
api_key = ""
```

## 3. 核心配置表速查

| 配置块 / 字段 | 默认值 | 说明 |
| --- | --- | --- |
| `console` | `true` | 是否开启终端打字输入与 `me.console.output` 控制台表达能力。 |
| `[web] enabled` / `port` | `false` / `8765` | 启用本机 WebUI 面板（需安装 `uv sync --extra web`）。 |
| `[logging] level` | `"INFO"` | 日志级别：`DEBUG` / `INFO` / `WARNING` / `ERROR`，也可通过 CLI `--debug` 或 `--log-level` 覆盖。 |
| `[models.<名称>]` | — | `model`（如 `openai/模型ID` 或 `gemini/模型ID`）、可选的 `api_base`（省略使用服务商默认地址）、`api_key`、`context_window`（默认 `64000`）、`max_output_tokens`（默认 `4096`）、`supports_contents`（默认 `["text"]`，可选加 `"image"`、`"audio"`）。 |
| `[subject] foreground` | 必填 | 主脑连续对话与行动引用的生成模型名。 |
| `[subject] reflection` | 同 `foreground` | 后台行为评审引用的生成模型名。 |
| `[subject] attention` | `None` | 收件箱合批注意评估引用的模型名（可填同一个生成模型，或独立 `kind = "decision"` 专用判断模型）。 |
| `[subject] proactive_thinking` | `false` | 从主脑轮次结束起空闲满 `proactive_idle_seconds`（默认 `300.0` 秒）时是否自动唤醒思考一次。 |
| `[context] media_cleanup_threshold_mb` | `30` | 完整 SDK 请求的 UTF-8 JSON 超过此 MB 数时，一次清理已完成历史中的媒体；包含 base64 编码，1 MB = 1,000,000 字节。当前轮次媒体保留。 |
| `[subject.character]` | 全空 | 固定角色卡六项：`name`、`one_line`、`persona`、`relationship`、`speech_style`、`notes`。 |

## 4. 启用内置插件

在 `purrcept.toml` 末尾直接追加 `[[plugins]]` 段落即可启用插件（无需在文件顶部写 `plugins = []`）：

```toml
[[plugins]]
instance_id = "notebook"
entry = "notebook"
[plugins.config]
notebook_dir = "notes"
skills_dir = "skills"
seed_examples = true

[[plugins]]
instance_id = "clock"
entry = "clock"
[plugins.config]
timezone = "Asia/Shanghai"

[[plugins]]
instance_id = "bed"
entry = "bed"
```

内置插件的带注释配置示例见 [default.toml](../src/purrcept_engine/app/default.toml)，也可运行 `uv run purrcept-engine plugins <插件名>` 查看。外部 B 站插件的本地清单与替换适配器见 [B 站插件](bilibili.md)。

### 后台子代理

已有 `[models.oc-deepseek-flash]` 生成模型的配置可直接追加下面的片段。重新启动宿主后，
WebUI 的活动面板可查看和控制委托，`purrcept-engine plugins subagent` 可查看字段说明。

```toml
[[plugins]]
instance_id = "subagent"
entry = "subagent"
[plugins.config]
model = "oc-deepseek-flash"
```

`me.activity` 的能力说明列出当前定义，名称由实例名和工种名组成。

| 定义 | 可用能力 |
| --- | --- |
| `subagent.research` | 已装配的浏览器调研、B 站、梗百科、笔记查询、看图和时钟读取 |
| `subagent.draft` | 在调研基础上增加笔记 write、edit、append、mkdir，写入目标须在 `memory/` 之外 |
| `subagent.custom` | 省略现场名单时默认只读调研，传入名单时按实际路径选择工具，空列表表示纯模型任务 |

```python
task = await me.activity(command="start", definition="subagent.custom",
                         goal="核对已有笔记中的发布日期", instructions="列出文档路径和原句",
                         capabilities=["me.notebook.search", "me.notebook.read"])
await me.activity(command="adjust", activity_id=task.command.activity_id,
                  instructions="只核对最终公告", capabilities=["me.notebook.read"])
```

省略的调整字段沿用原值。每个活动默认累计最多 12 轮模型调用，每一步最多等待 45 秒，可在
`[plugins.config]` 设置 `max_steps` 和 `step_timeout_seconds`。暂停、调整、恢复和延长
活动时间都沿用已经消耗的轮数。子代理模型声明支持图像时，工具回执中的图片可作为原生内容
交给模型。文本模型收到媒体引用。

可紧跟插件配置追加下例，注册 `subagent.factcheck`。同样的写法也可覆盖预设的模型或
补充指令。预设 research 和 draft 的能力上限固定，自定义工种默认按 research 选工具。

```toml
[plugins.config.profiles.factcheck]
model = "oc-deepseek-flash"
extra_instructions = "逐条给出可核验来源，并标出互相矛盾的说法。"
capabilities = ["me.computer.browser.search", "me.computer.browser.read", "me.notebook.read"]
```

现场名单只使用完整能力路径。配置了 profile 的 `capabilities` 后，它也是现场请求的上限。
插件级 `denied_capabilities` 可用通配符追加禁区。递归活动、消息发送、QQ 空间、声音、
身体与床等固定禁区始终生效。宿主命令、Codex 和手机手势等能力还需管理员在
`allowed_high_risk_capabilities` 中逐项列出实际路径。放行宿主命令会授予该命令本身的宿主权限。

前台收到结论、轮数以及 `evidence_ref` 和 `evidence_version`，可按该版本用
`read_evidence` 展开逐步参数、回执摘要与行动身份。重启后首次恢复只核对，前台看到核对
材料后再作恢复或结束决定。已经登记派发但缺少结果的步骤会标为待核对。

### OpenAI 生图与编辑

启用 Computer 插件，并在运行 Engine 的环境中提供 `OPENAI_API_KEY`。
在 `purrcept.toml` 追加下列配置。`computer_id` 对应 Computer 插件的 `instance_id`。
生图插件直接调用 OpenAI Images API，Computer 设备无需先执行 `connect()`。

```toml
[[plugins]]
instance_id = "gpt_image"
entry = "gpt_image"
[plugins.config]
computer_id = "computer"
api_key = "${OPENAI_API_KEY}"
model = "gpt-image-2.6-flare"
```

Bot 可用 `me.computer.gpt_image.generate(prompt=..., size="1536x1024")` 从文字生图，
用 `me.computer.gpt_image.edit(images=[media_id], prompt=...)` 继续编辑。
已有的 `entry = "image_generation"` 配置也会注册到新路径。

两个工具都接受可选的 `model`，省略时使用插件配置。要比较 `gpt-image-2.6-flare`
和 `gpt-image-2.6-sunburst`，可用相同的提示词与出图设置分别调用，回执中的 `model`
会标明每张图所用的模型。

`images` 依次接受底图和参考图。入站图片可用 `{"input_id": input_id, "image_index": 0}`
指定，序号从 0 开始。也可传 `me.view_image` 或生图结果的 `media_id`、
HTTPS 图像 URL 或 OpenAI Files API 的 `file_id`。局部编辑可传首张底图对应的
透明 PNG `mask` 或 `markup`。本地原件通过 data URL 上传，单图最大约 15 MiB，
每次上传的本地原件合计最多 64 MiB。

两个工具支持自定义尺寸、质量、背景和张数，输出 PNG、JPEG、WebP 或动画 GIF。
使用兼容模型时可设置复杂度、压缩率以及 GIF 帧数与时长。生成工具还支持 SVG，
以文件形式交付。使用 `partial_images=1` 至 `3` 时会接收并保存流式中间图，
在动作完成回执的 `previews` 中提供。模型、组织验证和预览功能的权限要求见
[OpenAI 图像生成指南](https://developers.openai.com/api/docs/guides/image-generation)。

结果中的 `images[i].path` 默认位于主配置目录的 `.purrcept/image-generation` 下，
QQ 可用 `me.phone.qq.send(chat=..., target_id=..., images=[path])` 发送位图，
也可用 `files=[path]` 发送 SVG 文件。
QQ 插件按完整请求帧核算图片空间。帧装不下时，本地图片可通过 `file://` 引用随消息发送，
OneBot 网关须能读取该路径。
若自定义 `output_dir` 到 QQ 默认媒体根目录之外，请将该目录加入 QQ 插件的
`extra_media_roots`。默认回执提供文件路径和媒体 ID，适用于纯文本主脑。
主脑模型声明 `supports_contents = ["text", "image"]` 时，可设置 `include_media=True`
让主脑同时查看位图。
其他字段与默认值可运行 `uv run purrcept-engine plugins gpt_image` 查看。

## 5. 高级参数与资源配额

上下文压缩（`[context]`）、隔离沙箱配额（`[execution]`）、持续活动额度（`[activities]`）与诊断保留期（`[diagnostics]`）均已内置稳妥的默认值，普通用户无需配置；需要精细调优时参见 `src/purrcept_engine/app/config.py` 中的字段定义。
