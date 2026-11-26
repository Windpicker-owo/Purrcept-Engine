# Notebook 长期记忆与技能（`notebook`）

`notebook` 是 Purrcept Engine 强烈推荐开启的核心插件。它把磁盘上的 Markdown 文件作为主体的**唯一长期记忆权威**，同时提供技能目录（`skills/`）、附件保存（`attachments/`）、SQLite FTS5 / 向量混合检索，以及基于 9 个增量 CRUD 工具的后台记忆整理。

---

## 快速配置

```toml
[[plugins]]
instance_id = "notebook"
entry = "notebook"

[plugins.config]
notebook_dir = "notes"       # 笔记根目录（相对 purrcept.toml 所在目录）
skills_dir = "skills"        # 技能子目录（相对 notebook_dir，即 notes/skills）
seed_examples = true         # 首次启动时写入示例笔记与休息技能说明

# 可选：开启后台增量记忆整理（将零散日记沉淀到 memory/）
[plugins.config.consolidation]
enabled = true
model = "main"               # 启用时需指定已声明的生成模型名（如 "main"）
batch_seconds = 300.0        # 默认 5 分钟合批一次
batch_changes = 8            # 或累积 8 次源笔记变更触发
max_rounds = 10              # 每次整理工具循环最多执行 10 轮

# 可选：接入 Embedding 模型开启语义 + 关键词混合检索（不配置时使用内置 FTS5 关键词检索）
# [plugins.config.embedding]
# model = "openai/text-embedding-3-small"
# model_id = "embedding-v1"
# api_base = "https://api.openai.com/v1"
# api_key = "${OPENAI_API_KEY}"
```

### 常用配置项

| 字段 | 默认值 | 说明 |
| --- | --- | --- |
| `notebook_dir` | **必填** | Markdown 笔记根目录（常用 `"notes"`，相对配置文件目录） |
| `skills_dir` | `""` | 技能子目录（相对 `notebook_dir`，常用 `"skills"`）；带 YAML frontmatter `description` 的 `.md` 文件会自动出现在每轮技能目录中 |
| `seed_examples` | `true` | 目录为空时是否写入入门示例 |
| `file_max_bytes` | `20 MiB` | `save_file` 下载保存单个附件的体积上限 |
| `file_timeout_seconds` | `30.0` | `save_file` 下载超时（秒） |

---

## 目录约定

```text
notes/
├── journal/                 主体通过 me.notebook.append 主动记录的每日随笔（YYYY-MM-DD.md）
├── memory/                  后台增量整理维护的长期专题记忆页（如 people/、projects/、lessons.md）
├── skills/                  面向主体的技能说明书（例如 how-to-rest、meme-library）
└── attachments/             通过 me.notebook.save_file 下载保存的 PDF / ZIP 等原始附件
```

所有 `.md` 文件都是普通文本，你可以在本地编辑器或 Web 管理后台的「记忆」页面中随时浏览、搜索、新建、在线编辑、重命名/移动或删除（支持未保存离开提醒与 GFM 表格预览），引擎会在下次扫描时自动同步派生索引。

---

## 主脑可用能力（`me.notebook.*`）

| 能力 | 典型用法 | 说明 |
| --- | --- | --- |
| `append` | `await me.notebook.append(content="...")` | 追加记录；省略 `path` 时自动写入当日 `journal/YYYY-MM-DD.md` |
| `read` | `await me.notebook.read(path="journal/2026-11-26.md", level="content")` | 支持 `summary` / `overview` / `content` 分层按需阅读与分页续读 |
| `edit` | `await me.notebook.edit(path=..., old_text=..., new_text=..., expected_version=...)` | 局部精确替换，只传旧片段、新片段和读取到的 `version`，无需重写整篇 |
| `write` | `await me.notebook.write(path=..., content=..., expected_version=...)` | 新建笔记或整体覆盖（覆盖已有文件须提供 `expected_version` 防冲突） |
| `search` | `await me.notebook.search(query="周五约定", path="memory")` | 关键词 BM25（中文按双字召回）+ 可选向量 RRF 融合检索，返回连续原文片段 |
| `tree` | `await me.notebook.tree(path="")` | 列出目录结构 |
| `mkdir` / `move` / `delete` | `await me.notebook.move(src=..., dest=...)` | 整理目录与文件（移动和删除校验版本） |
| `save_file` / `file_info` | `await me.notebook.save_file(url=..., path="attachments/report.pdf")` | 下载远程 HTTP(S) 文件并保存原字节（不覆盖已有文件，不解析正文） |

### 局部编辑示例

```python
from world import me

note = await me.notebook.read(path="journal/2026-11-26.md")
await me.notebook.edit(
    path="journal/2026-11-26.md",
    old_text="待确认：周五见面",
    new_text="已确认：周五 18:00 见面",
    expected_version=note["version"],
)
```

---

## 后台增量 CRUD 记忆整理

开启 `[plugins.config.consolidation]` 后，Notebook 插件会独立运行一个轻量后台工作器，把日记和手写笔记中有长期价值的稳定事实沉淀到 `memory/` 目录下。

与传统“把所有记忆拼进一个巨型 Prompt 再整篇重写”的做法不同，后台整理采用**有界多轮增量工具循环**：

1. 首轮只向模型提供本次变更的源笔记片段（标记为短编号 `S1`、`S2`...）以及轻量的 `memory/` 目录大纲（路径 + 单行摘要 + 大小），大幅节省 Token。
2. 模型根据需要自主调用以下 9 个工具精准操作 `memory/`（写入范围严格限定在 `memory/` 内，绝不改动你的亲笔日记）：
   - **查找与阅读**：`list_memories`、`search_memories`、`read_memory`
   - **增量维护**：`create_memory`、`patch_memory`（局部替换）、`append_memory`（末尾追加）、`move_memory`、`delete_memory`
   - **暂缓**：`defer_work`（上下文尚不完整时留待后续）
3. 文件版本（乐观锁）与来源引用（`S1 -> slice:<sha256>`）均由框架内部自动跟踪合并，模型无需手写 SHA-256 哈希；如果没有值得沉淀的新事实，模型直接结束即可，不会产生冗余改写。
4. 生成或更新的 `memory/` 页面只更新检索索引，不会再次触发整理循环。
