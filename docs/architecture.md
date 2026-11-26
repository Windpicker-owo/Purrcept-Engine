# 架构与核心原理

本文从全局直觉出发，说明 Purrcept Engine 的设计理念、五层模块边界、核心运行链路以及插件扩展契约。

---

## 1. 三分钟看懂整个系统

不要被多插件与后台能力吓到，Purrcept Engine 的核心运转非常直接：

> **所有外部事件作为刺激进入同一个主体的收件箱 → 可选专用判断模型决定要不要唤醒主脑 → 主脑在连续会话中编写一次性 Python 行动脚本 → 隔离 Worker 调用宿主侧 `me.*` / `world.*` 能力对外产生真实效果 → 一切记忆以 Markdown 落地，运行事实沉淀在自维护 SQLite v19 数据库中。**

一条消息从进入系统到完成回应，依次经过下面 5 站：

```text
[外部刺激：QQ / 手机 / 麦克风 / 终端 / 闹钟 / 同住同伴]
   │
   ▼  1. 刺激入站（app/ + infrastructure/sqlite/）
      原子写入 engine.sqlite3（大媒体落盘到 <data_dir>/media/），拿到唯一 input_id
   │
   ▼  2. 刺激协调与快速注意（domain/subject/coordinator.py + attention_service.py）
      将收件箱合批：私聊 / @ / 手机直连 / 终端保底唤醒；
      若配置了专用判断模型（如 JEV），普通背景噪音先评估为 observe / wake / urgent
   │
   ▼  3. 主脑连续会话（domain/subject/foreground_service.py + session.py）
      出现唤醒级刺激时，将整个收件箱一次性交给主脑；
      主脑输出的普通文本属于内部思考，不会自动对外发送
   │
   ▼  4. 显式行动与隔离执行（infrastructure/execution/ + plugins/*）
      主脑调用 play_action 运行受限异步 Python 代码（如 me.phone.qq.send / me.computer.screenshot）
      代码在独立 Windows Job 子进程内运行，经本地管道由宿主校验并调用对应插件，逐次记录回执
   │
   ▼  5. 长期记忆与存储维护（plugins/notebook.py + notebook_memory.py + sqlite maintenance）
      主体主动记手账（journal/），后台增量 CRUD 工作器整理 memory/ 专题页；
      后台周期清理过期临时证据、媒体与调试缓冲，保持数据库轻盈
```

---

## 2. 为什么采用这种架构？

| 传统聊天机器人 / ReAct Agent | Purrcept Engine |
| --- | --- |
| 按会话/渠道隔离上下文，换个渠道就“失忆” | **唯一主体世界**：全部感知渠道汇入同一条连续经历 |
| 每条消息都直接调用主 LLM，群聊场景成本高且吵闹 | **可选专用判断模型（如 JEV）**：低延迟、低成本完成 `observe` / `wake` / `urgent` 分流 |
| 单步 JSON Tool Call 来回多轮，模型文本直接发给用户 | **世界节点树 + 一次性 Python 行动代码**：单轮内组合多个 `await me.*` 调用；思考与外部表达彻底分离 |
| 记忆埋在不可读的私有向量库里，错了难以修正 | **Markdown 是唯一记忆权威**：人机共读可编辑，SQLite FTS5/向量仅为可随时重建的派生索引 |

---

## 3. 五层单向依赖架构

`tests/test_architecture.py` 通过静态检查守护严格的单向依赖方向（内层绝不反向导入外层，内置插件之间不跨包私自依赖）：

```text
src/purrcept_engine/
├── app/              总装层：配置 schema/迁移、CLI、宿主生命周期、Web 管理后台与调音室
├── domain/           纯业务层：刺激调度、连续会话、上下文压缩、行动目录、活动状态机（不碰 SQL/网络/进程）
├── infrastructure/   资源实现层：SQLite v19 存储、模型 HTTP 客户端、Windows 隔离 Worker 与日志
├── plugin_system/    插件公开契约：PluginBlueprint / PluginPorts / PluginRuntime / CapabilityDeclaration
└── plugins/          内置插件与默认能力（notebook / qq / phone / computer / browser / audio / voice_input / live2d ...）
```

**阅读入口建议**：
1. 从 [`EngineHost`](../src/purrcept_engine/app/host.py) 看对外嵌入门面与启动/关闭流程。
2. 进入 `domain/subject/`（`service.py`、`coordinator.py`、`attention_service.py`、`foreground_service.py`、`session.py`）看主体核心编排。
3. 进入 `infrastructure/execution/` 看一次性行动脚本如何在隔离 Worker 中执行并经 `CallDispatcher` 落库回执。
4. 进入 `plugins/notebook.py` 与 `plugins/notebook_memory.py` 看 Markdown 手账与后台增量整理实现。

---

## 4. 核心机制详解

### 4.1 刺激合批、睡眠与主动思考

- **最高级统一出队**：收件箱中一旦出现唤醒级刺激（保底唤起或注意模型判为 `wake` / `urgent`），整批收件箱（包括之前留存的 `observe` 背景消息）会一起交给主脑。主脑空闲时开启新一轮；主脑忙碌时在模型下一次请求边界并入当前轮次。
- **抢占保护**：`urgent` 仅在尚未将新批次送给模型时取消当前生成，且不会撤销已经开始的外部能力调用。
- **睡眠模式（`me.bed.rest` / `me.bed.leave`）**：进入睡眠后暂停注意模型与主动思考，普通刺激仅记录历史不吵醒主脑，同时在当轮结束后执行一次旧历史摘要压缩；高优先刺激仍可唤醒，但需显式调用 `me.bed.leave()` 才算起床。
- **主动思考**：开启 `[subject] proactive_thinking = true`（或在 WebUI 临时打开）后，空闲满指定秒数会自动提交一条 `subject.idle` 刺激，让主体有机会主动整理思绪或联系你。

### 4.2 专用判断模型（Attention）与身体表达协同

- 注意评估完全依赖 `purrcept_core` 的 `DecisionRequest` / `ChoiceQuestion` 协议，通过 `infrastructure/models/clients.py` 与 `decision_transport.py` 调用支持 LiteLLM Decisions API 的专用判断模型（如 JEV）。
- 当同时启用 Live2D 插件时，同一次注意判断请求会顺带附带 `emotion`（情绪）与 `focus`（注视方向）选择题，判断结果同步推送给 Live2D 控制器，不增加额外模型调用。

### 4.3 连续会话、上下文容量与多模态材料

- **提示词缓存友好**：固定系统指令、角色卡和能力目录放在稳定前缀，当前时间、运行状态与动态手账目录放在每轮刷新的尾部 `SystemReminder` 中。
- **多模态按需投影**：刺激和工具回执中的图片、音频保留原始位置顺序；组装请求时按目标模型的 `supports_contents` 决定交付原生字节还是原位替换为可读文字引用。
- **大媒体清理与历史摘要**：当完整请求 JSON（含 base64）超过 `[context] media_cleanup_threshold_mb`（默认 30 MB）时，已完成历史轮次中的旧图片和语音会被原位替换为过期占位提示（当前轮与原始文件不受影响）；当上下文占用超过 `summary_trigger`（默认 80%）时，自动压缩较旧的已完成轮次，同时保护近期轮次与未决工作。

### 4.4 隔离 Worker 与显式行动

- 主脑拥有的核心工具非常克制：`play_action`、`read_evidence`、`plan_wakeup`、`resolve_plan`。
- `play_action` 传入的 Python 源码先做静态 AST 校验，再在独立的 Windows Job 隔离子进程中运行（独立最小环境，限制 CPU 与内存上限，无法直接接触宿主数据库或模型凭据）。
- 脚本中每次调用 `await me.<能力>(...)` 都会通过本地管道发回宿主，经 Pydantic 参数校验与并发控制后在宿主侧执行，并将 `confirmed` / `failed` / `unknown` 回执持久化。

### 4.5 Markdown 长期记忆与增量 CRUD 后台整理

- **目录约定**：`journal/YYYY-MM-DD.md` 存放主体亲笔日记，`memory/` 存放后台整理的长期专题页，`skills/` 存放带 YAML frontmatter `description` 的技能文档，`attachments/` 存放下载保存的原始附件。
- **后台增量整理（`plugins/notebook_memory.py`）**：默认在累积 8 次源笔记变更或每 5 分钟触发一次有界多轮工具循环（最多 10 轮）。模型首轮只看到变更片段（附短编号 `S1`、`S2`...）与轻量 `memory/` 目录大纲，随后按需调用 9 个受限 CRUD 工具：
  - 检索阅读：`list_memories`、`search_memories`、`read_memory`
  - 精准维护：`create_memory`、`patch_memory`、`append_memory`、`move_memory`、`delete_memory`
  - 延后处理：`defer_work`
- 系统内部自动维护文件乐观锁版本与 `S1 -> slice:<sha256>` 来源映射，模型无需记忆或手写哈希，也不会动辄重写整篇文件。

### 4.6 WebUI 人工行为审查与直接反馈（无后台自动评审）

- **保留人工行为审查**：本机 Web 管理后台保留「审查」工作台（`GET /api/reviews`、`GET /api/reviews/{action_id}`、`GET /api/reviews/{action_id}/media/{media_id}` 与 `POST /api/controls` `operation="review"`）。用户可按「行动 / 轮次 / 能力调用」查阅当时收到的完整刺激、原始媒体与实际回执，并提交「好 / 坏」评分与留言。
- **直达前台主脑**：人工评价持久化写入证据快照与 `human_feedback_links` 表后，由 `domain/subject/feedback_service.py` 直接桥接送入前台连续会话（配合稳定系统前缀中的 `HUMAN_FEEDBACK_PROMPT`）。
- **彻底移除后台自动 LLM 行为评审**：旧版在后台周期性调用 LLM 对历史轮次打分/监督的反思服务与相关数据表已全部删除，不再产生后台评审模型开销。

### 4.7 SQLite v19 瘦身存储

- 采用 WAL 日志模式与 `auto_vacuum = INCREMENTAL`，所有媒体原字节按 SHA-256 去重外置存储在 `<data_dir>/media/<前两位>/<sha256>.<ext>`，SQLite 中仅保留轻量元数据与引用状态（固定媒体如贴纸、头像、活跃会话永不误删；临时截图、语音按 TTL 与总容量自动淘汰；人工审查读取已过期媒体时会优雅降级，不报错崩溃）。
- 模型请求与响应调试正文以 zlib 压缩存于有界环形表 `model_debug_traces`，在线维护定时执行硬删除与增量空间回收，也可在 WebUI「设置」页或 CLI `db clean` / `db vacuum` 随时手动触发。

---

## 5. 插件开发与输入契约

插件通过统一的 `purrcept_engine.plugin_system` 接入，分为两个清晰阶段：

1. **声明阶段（`prepare`）**：校验 Pydantic 配置并返回纯静态的 `PluginBlueprint`（声明挂载的对象节点 `ObjectDeclaration`、能力列表 `CapabilityDeclaration` 与可选依赖模块 `required_modules`）。此阶段不做任何网络或硬件操作。
2. **构建与运行阶段（`build` → `PluginRuntime`）**：宿主注入受限的 `PluginPorts`（如输入端口 `inputs`、证据端口 `evidence`、贴纸库 `stickers` 等，不直接暴露底层 SQLite 连接），插件返回能力实现与 `start` / `stop_inputs` / `close` / `prepare_request` / `panel` 钩子。

### 自定义刺激提供方（多模态输入块）

插件向引擎提交外部事件时，使用 `InputSubmission.with_content(...)` 交付有序的 `TextBlock` / `ImageBlock` / `AudioBlock`，框架会保留原始顺序并按模型能力自动投影：

```python
from purrcept_core.models import AudioBlock, AudioBytes, TextBlock
from purrcept_engine.plugin_system import InputContext, InputSource, InputSubmission

submission = InputSubmission(
    source=InputSource(adapter_id="my_plugin", account_id="default", conversation_id="room1", event_kind="message"),
    text="收到一条语音消息",
    occurred_at=occurred_at,
    received_at=received_at,
    context=InputContext(details_json=raw_json),
).with_content(
    "me.my_device",
    (
        TextBlock("用户发来一段语音："),
        AudioBlock(AudioBytes(wav_bytes, "audio/wav"), alt_text="语音原声"),
    ),
)
admission = await ports.inputs.submit(submission)
```

- 第三方插件可在 `purrcept.toml` 中通过 `entry = "local/包名:factory"`（放入配置目录旁的 `plugins/包名/`）或已安装 Python 包的 `entry = "pkg.mod:factory"` 显式启用。完整可离线运行的自定义插件最小范例见 [`examples/custom_plugin.py`](../examples/custom_plugin.py)。
- 若要在外部 Python 程序中直接嵌入调用本地配置与宿主，可参考最小示例 [`examples/action.py`](../examples/action.py)。
