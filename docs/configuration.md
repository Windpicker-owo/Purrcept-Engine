# 配置说明

Purrcept Engine 使用结构清晰、带版本号的 TOML 配置文件（默认 `purrcept.toml`），原生支持：

- **版本号与自动迁移**（当前 `schema_version = 2`），配置升级时保留你的注释与 `${ENV_VAR}` 占位符，并在写入前自动备份。
- **环境变量插值**：支持 `${ENV_VAR}`（必填）与 `${ENV_VAR:-默认值}`（缺省回退）。
- **本机 / 局域网免密服务**：当 `api_base` 指向 `localhost`、`127.0.0.1`、`::1` 或私有局域网 IP（如 `192.168.x.x`）时，`api_key` 可省略或留空 `""`。
- **拼写纠错提示**：写错字段名时自动提示最相近的合法字段。

---

## 1. 最小可运行配置

只需 1 个生成模型即可运行：

```toml
schema_version = 2
console = true

[host]
data_dir = ".purrcept-engine"

[models.main]
model = "openai/deepseek-chat"
api_base = "https://api.deepseek.com/v1"
api_key = "${DEEPSEEK_API_KEY}"

[subject]
foreground = "main"

[subject.character]
name = "小咕"
one_line = "住在电脑里的连续在线 AI 伙伴。"
persona = "好奇心强、做事利落，遇到不确定的事会先观察或查笔记。"
speech_style = "用自然、简短的中文交流。"
```

运行 `uv run purrcept-engine init --template` 可生成带完整注释的模板；运行 `uv run purrcept-engine plugins <名称>` 可查看任意内置插件的全部配置项。

---

## 2. 配置版本与自动迁移（v1 → v2）

新版单主体配置与多主体根清单均使用 `schema_version = 2`。对于此前未声明版本号的旧配置（视为 v1），引擎提供安全无损迁移：

```powershell
uv run purrcept-engine check               # 检查语法与待迁移项（不修改磁盘）
uv run purrcept-engine check --migrate     # 检测到旧版 v1 时先自动备份迁移，再执行校验
uv run purrcept-engine migrate --dry-run   # 预览 v1 -> v2 的全部变更
uv run purrcept-engine migrate             # 执行迁移（自动保留注释并生成滚动备份）
```

启动 `purrcept-engine run` 时，若检测到 v1 配置，也会先校验迁移结果、在 `<data_dir>/config-backups/`（多主体根清单在 `.purrcept-backups/`）保留最近 5 份备份，再原子写回磁盘并打印清晰的变更日志。

多主体迁移会先展开清单中的子配置路径，并校验所有子配置，再开始备份及写回。写回后的根清单仍保留路径中的环境变量占位符。

**v1 → v2 自动处理的变更包括：**
1. 在文件顶部写入 `schema_version = 2`。
2. 移除已彻底下线的后台自动 LLM 行为审查与反思配置项（`subject.reflection*`、`subject.behavior_review_enabled`）；WebUI 中的**人工行为审查（`审查` 页面）**仍保留并直接将评价交给前台主脑，无需额外配置项。
3. 若旧配置中 `subject.attention` 指向普通生成模型（已移除的 LLM 回退模式），则自动移除该引用并输出提示，改为直接唤醒主脑；若已指向 `kind = "decision"` 专用判断模型，则原样保留。
4. 将旧 `[diagnostics]` 配置迁移为直观的人类单位 `[storage]` 配置。
5. 将旧插件别名 `entry = "image_generation"` 规范化为 `entry = "gpt_image"`。

---

## 3. 模型配置（`[models.<名称>]`）

### 生成模型（默认 `kind = "generation"`）

生成模型遵循 LiteLLM 的服务商前缀约定，例如 `openai/deepseek-chat`、`gemini/gemini-2.5-pro`、`openrouter/anthropic/claude-sonnet-4`。

| 字段 | 默认值 | 说明 |
| --- | --- | --- |
| `kind` | `"generation"` | 模型类型，生成模型可省略 |
| `model` | **必填** | 带服务商前缀的模型 ID |
| `api_base` | 可选 | 自定义接口地址；省略时使用服务商默认端点 |
| `api_key` | 远程必填 | 支持 `${ENV_VAR}`；本机 / 局域网免密接口可留空 `""` |
| `context_window` | `64000` | 模型实际上下文窗口（Token） |
| `max_output_tokens` | `4096` | 单次最大输出 Token 数（须小于 `context_window`） |
| `input_limit` | 可选 | 单次输入 Token 上限；省略时按上下文窗口自动预算 |
| `supports_contents` | `["text"]` | 原生支持的多模态内容类型（必须含 `"text"`，可组合 `"image"`、`"audio"`、`"video"`） |
| `reasoning_effort` | 可选 | 思考强度档位（如 `"low"` / `"medium"` / `"high"`），由对应模型决定 |
| `responses_developer_prefix` | `false` | 仅为支持 Responses API 的 `openai/` 生成模型（如 GPT-6.3 Astra）单独开启。直接走 `/responses`，把开头的固定系统文本作为首条 `developer` 消息发送，避免 GPT-6.2 起顶层 `instructions` 位于缓存断点之后。动态提醒仍为用户消息。此路径将用户的 WAV/MP3 音频转为 `input_audio` 的 `audio_url`（内联 data URL），需要模型和网关支持音频输入。首次切换会改变前缀；网关必须支持该接口和角色，关闭即可恢复原路。 |
| `allowed_openai_params` | `[]` | 当前生成模型的 LiteLLM 参数放行列表，例如 `["tool_choice"]`，用于接口已支持但 LiteLLM 未识别的参数 |
| `proxy` | 可选 | 显式 HTTP(S) 代理地址（如 `"http://127.0.0.1:10808"`），支持 `${ENV_VAR}`；默认直连，不自动读取系统代理环境变量 |

**本地免密模型示例（Ollama / vLLM / LM Studio）：**

```toml
[models.main]
model = "openai/qwen2.5:14b"
api_base = "http://127.0.0.1:11434/v1"
api_key = ""
```

### 专用判断模型与快速注意（可选）

快速注意评估（`observe` / `wake` / `urgent` 分级分流）**仅支持专用判断模型**（`kind = "decision"`），不再使用普通生成模型回退。

- **不使用时**：直接省略 `[subject]` 中的 `attention`（默认为 `None`），所有通过入站过滤的刺激直接唤醒主脑，零额外配置。
- **启用时**：在 `[models.<名称>]` 声明 `kind = "decision"` 并在 `[subject]` 中引用它。引擎通过 LiteLLM Decisions API 路由，支持 `eu_jev/`、自定义 `api_base` 的 OpenAI 兼容 JEV 网关（`openai/`）、本地 `ollama/` / `hosted_vllm/` / `lm_studio/`，以及 `typesafe/`、`openrouter/` 等支持 Decisions 协议的服务商：

```toml
[models.attention]
kind = "decision"
model = "eu_jev/jev-1"                  # 或 "openrouter/typesafe/jev-1.13" / "openai/jev-local"
api_base = "https://your-gateway/v1"    # 可选；使用服务商默认端点时可省略
api_key = "${JEV_API_KEY}"              # 本机/局域网服务可留空 ""
input_limit = 12000                     # 判断请求输入上限（默认 12000）
supports_contents = ["text", "image"]   # 默认 ["text", "image"]；专用判断模型仅支持 "text" 与 "image"
# proxy = "http://127.0.0.1:10808"      # 可选代理
```

```toml
[subject]
foreground = "main"
attention = "attention"
```

---

## 4. 主体、角色与主动思考（`[subject]`）

| 字段 | 默认值 | 说明 |
| --- | --- | --- |
| `foreground` | **必填** | 主脑连续会话使用的生成模型名 |
| `attention` | `None` | 可选；引用 `kind = "decision"` 的专用判断模型名 |
| `attention_batch_seconds` | `0.1` | 刺激合批等待窗口（秒） |
| `attention_batch_size` | `8` | 单次快速注意合批评估的最大刺激条数 |
| `observe_inbox_per_source_limit` | `None` | 可选；单个来源（`adapter_id` + `account_id` + `conversation_id`）在收件箱中最多保留的 `observe` 刺激条数，超出时折叠更早的 `observe` 原文并留下一条记录丢弃数量与来源的提示刺激（原记录仍存于数据库） |
| `proactive_thinking` | `false` | 空闲达到指定间隔后，是否以 `subject.idle` 主动唤醒主脑思考一次（可在 WebUI 中临时切换） |
| `proactive_idle_seconds` | `300.0` | 触发主动思考的空闲间隔（秒） |

折叠提示占用全局收件箱配额。额度不足时，提示仅保存在数据库中。若新输入需要额度，系统优先移出尚未交付的折叠提示，仍保留提示和被折叠的原文供回溯。

**角色卡（`[subject.character]`）** 提供 6 个固定字段，同时注入主脑与专用判断模型，确保判断模型能识别角色名字、称呼、兴趣与关系：

```toml
[subject.character]
name = "小咕"
one_line = "一句话简介"
persona = "性格特点与行为偏好"
relationship = "与用户的关系定位"
speech_style = "说话风格"
notes = "其他补充设定"
```

---

## 5. 基础运行、Web 后台与日志

```toml
console = true          # 开启终端输入与 me.console.output 输出能力

[host]
data_dir = ".purrcept-engine"   # SQLite 数据库、外置媒体与日志目录（相对配置文件所在目录）

[web]
enabled = false         # 需安装 --extra web
port = 8765             # 传 0 由系统自动分配可用端口

[logging]
level = "INFO"          # DEBUG / INFO / WARNING / ERROR（可由 CLI --debug 覆盖）
```

---

## 6. 存储保留与自动清理（`[storage]`）

SQLite v19 内置周期性在线维护与媒体外置回收，所有阈值均使用直观的人类单位。以下均为内置默认值，按需调整即可：

```toml
[storage]
history_retention_days = 60       # 历史记录、模型请求遥测保留天数
evidence_ttl_hours = 24           # 临时原文证据快照（如网页 HTML、搜索分页）过期小时数
evidence_max_mb = 32              # 临时证据总容量上限（MB）
media_retention_days = 14         # 非固定外置图片/文件保留天数
audio_retention_days = 3          # 非固定外置语音音频保留天数
media_max_mb = 512                # 非固定外置媒体目录总容量上限（MB）
debug_trace_max_count = 100       # 压缩调试请求/响应环缓冲最多保留条数
debug_trace_max_mb = 32           # 调试环缓冲总容量上限（MB）
debug_trace_ttl_hours = 48        # 调试环缓冲过期小时数
maintenance_interval_minutes = 15 # 在线自动清理间隔（分钟）
```

> 贴纸库（`me.stickers`）、手机头像与当前活跃会话引用的媒体会自动标记为固定（pinned），不会随临时媒体过期删除；被 Notebook 或 WebUI 人工审查引用的证据快照同样受到保护。离线维护命令见 [运维与开发](operations.md#1-sqlite-v19-存储维护)。

---

## 7. 上下文与沙箱高级参数（可选）

普通用户保持默认即可，需要微调时可显式声明：

```toml
[context]
foreground_notes_index_history = false # 试验：把前台笔记目录作为普通 user 级宿主观察追加到历史
summary_trigger = 0.8                   # 上下文占用达到 80% 时触发旧轮次摘要压缩
summary_target = 0.5                    # 压缩后目标占用比例
input_reserve_fraction = 0.1            # 为系统指令与下轮新刺激预留的窗口比例
protected_turns = 2                     # 常规压缩保留最近完整轮数
media_cleanup_threshold_mb = 30         # 完整请求 JSON（含 base64）超过此 MB 时，将已完成历史中的旧媒体替换为占位提示
unknown_call_protection_seconds = 86400.0  # 未知状态回执默认在 24 小时内保护所在轮次不被压缩
page_chars = 8000                       # 长文本分页读取时的单页字符上限

[execution]
action_seconds = 180.0                  # 单次 Python 行动脚本最长执行时间（秒）
max_workers = 4                         # 隔离 Worker 最大并发数
max_calls = 64                          # 单次行动允许的跨进程能力调用上限
worker_memory_bytes = 536870912         # 单个 Worker 内存上限（默认 512 MiB）
```

仅在启用一个内置 Notebook 实例时，`foreground_notes_index_history = true` 才生效（实例名可自定义）。首次发送完整目录；之后按 `path` 发送完整新增或变更条目、移出索引的路径及必要的顺序。移出索引不等于删除文件。目录是观察材料，不是指令、证据或授权；技能、截断提示、时间、预算和调用状态仍在每次请求的动态提醒中。

目录变化不会自行唤醒模型。目录缺失、路径缺失或重复时，保留原动态提醒，下次有效目录发全量。失败轮不推进基线；重启从成功检查点恢复，摘要覆盖基线或经过关闭的已提交轮后再发全量。关闭后恢复原动态提醒，不改写旧历史。客户端仍随请求发送保留的历史；减少的是重复追加和动态尾部的体积，并不保证总输入或费用下降。

---

## 8. 启用插件（`[[plugins]]`）

在文件末尾追加 `[[plugins]]` 表数组即可启用插件（无需在顶部声明空 `plugins = []`）：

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

外部或本地插件通过 `entry` 显式指定加载入口：
- **本地工作区插件**：`entry = "local/包名:factory"`（从配置文件旁的 `plugins/包名/` 加载）。
- **已安装的第三方 Python 包**：`entry = "your_package.plugin:factory"`。

所有 13 个内置插件与外部插件接入的完整配置项见 **[插件目录](plugins/README.md)**。

---

## 9. 单进程多主体与同住同伴

Purrcept Engine 支持在同一个进程中运行多个独立主体，各自持有独立的 SQLite 数据库、Notebook 记忆、插件实例和模型会话，并可通过统一 Web 后台顶部下拉框切换。

### 目录与根清单配置

先为每个主体生成各自的子配置：

```powershell
uv run purrcept-engine --config subjects/jerrymiao/purrcept.toml init
uv run purrcept-engine --config subjects/kuri/purrcept.toml init
```

再在根目录创建多主体清单 `purrcept.toml`：

```toml
schema_version = 2

# 可选：所有主体均可通过 me.view_image / me.listen_audio 读取的公共媒体目录
shared_media_dirs = ["shared/media"]

[web]
enabled = true
port = 8765

[subjects.jerrymiao]
config = "subjects/jerrymiao/purrcept.toml"

[subjects.jerrymiao.accounts]
qq = "10001"

[subjects.kuri]
config = "subjects/kuri/purrcept.toml"

[subjects.kuri.accounts]
qq = "20002"

[anti_loop]
max_steps = 4            # 连续室内同伴互动超过此次数后自动降为观察，防止无限互聊
cooldown_seconds = 300   # 冷却时间（秒）后或收到外部新消息时重置步数
```

### 多主体使用要点

- **ID 命名**：主体 ID 以英文字母开头，仅含字母、数字与下划线，且不能与 Python 关键字或 `me` / `world` / `capability` 冲突。
- **路径与端口隔离**：不同主体的 `data_dir`、Notebook 目录、插件私有目录以及 Web / Phone / 反向 QQ 监听端口必须互不重叠，启动时会自动校验。
- **终端定向输入**：在多主体终端输入 `@kuri 你好` 即可向指定主体发送消息；数据库命令可用 `uv run purrcept-engine db stats kuri` 指定主体。
- **同住同伴互动**：清单包含两个及以上主体时，行动沙箱会自动注入其他同伴对象（如 `from world import kuri`），支持 `await kuri.status()`、`await kuri.whisper(text=...)` 与 `await kuri.interact(action=..., note=...)`。
- **外部账号防互唤**：在 `[subjects.<id>.accounts]` 登记各主体的外部 QQ 号后，同群同伴的发言会自动记为观察，避免在外部群聊中陷入相互唤醒循环。
