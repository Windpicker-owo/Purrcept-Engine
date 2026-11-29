# 常用工具、生图、子代理与默认基础能力

本页汇总无需额外第三方可选依赖的 5 个内置插件（`clock`、`bed`、`meme`、`gpt_image`、`subagent`），以及宿主默认装配的 3 项基础能力。

---

## 宿主默认基础能力

无需在 `purrcept.toml` 中声明任何 `[[plugins]]`，主脑启动即可使用：

| 能力 | 功能说明 |
| --- | --- |
| `me.view_image(source=...)` | 读取本地路径或 HTTP(S) 图片（PNG / JPEG / GIF / WebP，上限 8 MiB），保存原图并返回 `media_id` 供模型看图或收藏贴纸 |
| `me.listen_audio(source=...)` | 读取本地或 HTTP(S) 的 WAV / MP3 文件（上限 20 MiB、10 分钟），作为原生音频材料交付给支持音频输入的主脑模型 |
| `me.stickers.{save,list,view,delete}` | 跨渠道共享贴纸库（QQ 与手机聊天共用同一套 `sticker_id`）：通过 `media_id` 收藏、按标签分页检索、显式看图或删除 |

---

## 时钟与闹钟（`clock`）

提供当前本地时间查询以及单次/每日持久化闹钟（到期后作为刺激唤醒主体）。Windows 所需 `tzdata` 已内置为核心依赖。

```toml
[[plugins]]
instance_id = "clock"
entry = "clock"

[plugins.config]
timezone = "Asia/Shanghai"
```

能力：`me.clock.read()`、`me.clock.set_alarm(at="08:30", message="早安提醒", repeat="daily")`、`me.clock.cancel_alarm(alarm_id=...)`。

---

## 睡眠与起床（`bed`）

允许主体显式进入和退出睡眠状态。

```toml
[[plugins]]
instance_id = "bed"
entry = "bed"
```

- `await me.bed.rest(expected_duration_minutes=480)`：进入睡眠。睡眠期间暂停注意模型与主动思考，普通刺激只记录历史不吵醒主脑，并在当前轮结束后触发一次旧历史摘要压缩；预计时间到达不会自动起床。
- `await me.bed.leave()`：明确起床，恢复常规注意与主动思考计时。

---

## 中文梗百科（`meme`）

接入 [梗Wiki 公开 v1 API](https://cnmeme.wiki/developers/api)，无需登录或 API Key，挂在 `computer` 节点下（无需连接实体电脑）。支持词条搜索、详情查看、本地离线收藏以及每日定时新梗提醒。

```toml
[[plugins]]
instance_id = "computer"
entry = "computer"

[[plugins]]
instance_id = "meme"
entry = "meme"

[plugins.config]
computer_id = "computer"
state_dir = ".purrcept/meme"
daily_enabled = true
daily_at = "09:00"
timezone = "Asia/Shanghai"
```

能力：`me.computer.meme.{search,detail,favorite,list_favorites,refresh_updates}`。

配套技能文档位于 [`src/purrcept_engine/plugins/meme/skills/meme-library/SKILL.md`](../../src/purrcept_engine/plugins/meme/skills/meme-library/SKILL.md)，可复制到 Notebook 的 `skills/meme-library/SKILL.md` 中，引导主体遇到不认识的新梗先查百科。

---

## OpenAI 生图与编辑（`gpt_image`）

挂在 `computer` 节点下，直接调用 OpenAI Images API 进行文生图与图像编辑（无需先执行 `me.computer.connect()`）。

```toml
[[plugins]]
instance_id = "computer"
entry = "computer"

[[plugins]]
instance_id = "gpt_image"
entry = "gpt_image"

[plugins.config]
computer_id = "computer"
api_key = "${OPENAI_API_KEY}"
model = "gpt-image-2.6-flare"
output_dir = ".purrcept/image-generation"
```

- `await me.computer.gpt_image.generate(prompt=..., size="1536x1024", output_format="png")`：支持 PNG / JPEG / WebP / GIF / SVG 输出，以及流式中间预览图（`partial_images=1..3`）。
- `await me.computer.gpt_image.edit(images=[media_id], prompt=...)`：支持传入 `media_id`、入站图片引用 `{"input_id": ..., "image_index": 0}`、HTTPS URL、OpenAI `file_id` 以及透明 PNG `mask`。
- 生成图片默认保存在 `.purrcept/image-generation`（已在 QQ 默认媒体目录内），返回的 `path` 可直接交给 `me.phone.qq.send(images=[path])` 发送；主脑支持看图时还可传 `include_media=True` 直接预览成品。

---

## 后台子代理（`subagent`）

将耗时的信息检索、多网页调研或草稿整理委托给独立运行的后台子代理活动，完成后将报告与证据索引交回主脑，且可在 Web 管理后台的「记录」页查看或中止。

```toml
[[plugins]]
instance_id = "subagent"
entry = "subagent"

[plugins.config]
model = "main"                    # 引用的生成模型名称
max_steps = 12                    # 单个委托最多模型步数
step_timeout_seconds = 45.0       # 单步超时秒数

# 可选：自定义专属工种 profile（如 subagent.factcheck）
# [plugins.config.profiles.factcheck]
# model = "main"
# extra_instructions = "逐条列出可核验来源，并标出矛盾信息。"
# capabilities = ["me.computer.browser.search", "me.computer.browser.read", "me.notebook.read"]
```

### 内置工种与安全边界

| 定义 | 默认可用能力 |
| --- | --- |
| `subagent.research` | 只读调研：浏览器检索/阅读、B 站、梗百科、笔记查询、看图与时钟读取 |
| `subagent.draft` | 在调研基础上增加笔记 `write` / `edit` / `append` / `mkdir`（写入范围禁止触碰 `memory/` 目录） |
| `subagent.custom` | 按现场传入的 `capabilities` 白名单选工具；传空列表表示纯模型推理任务 |

```python
from world import me

task = await me.activity(
    command="start",
    definition="subagent.custom",
    goal="核对已有笔记里的日程安排",
    instructions="列出文档路径与原句",
    capabilities=["me.notebook.search", "me.notebook.read"],
)
```

**内置权限防护**：
- 消息外发（QQ / 手机 / 控制台）、语音、Live2D、睡眠与递归启动子代理属于固定禁区，子代理永远不能对外发消息。
- 宿主命令（`me.computer.command`）与手机手势操作默认禁止，只有管理员显式写入 `allowed_high_risk_capabilities` 的完整路径才允许子代理调用。
- 可通过 `denied_capabilities`（支持通配符）追加自定义限制。
