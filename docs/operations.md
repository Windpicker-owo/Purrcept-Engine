# 运维、调试与开发指南

本文面向日常运维者与仓库开发者，汇总 SQLite v19 数据库维护与迁移、日志排障、VS Code 断点调试、前端构建以及发行包打包验证流程。

---

## 1. SQLite v19 存储维护

Purrcept Engine 使用单库 `engine.sqlite3`（WAL + 增量回收模式）搭配 `<data_dir>/media/` 外置媒体目录。运行期间宿主会按 `[storage] maintenance_interval_minutes`（默认 15 分钟）自动执行过期记录与临时媒体清理，也可以随时在 WebUI **设置 → 存储空间与一键清理** 中查看各模块占用并点击「立即清理过期数据」（对应 `GET /api/storage/stats` 与 `POST /api/storage/clean`）。

### 离线维护命令

需要先停止同目录正在运行的 Engine（命令会获取目录实例锁，防止并发冲突）：

```powershell
# 查看数据库大小、WAL、空闲页、外置媒体体积及各表行数
uv run purrcept-engine db stats

# 按当前配置（或默认策略）立即执行一次清理
uv run purrcept-engine db clean

# 显式压缩磁盘空闲页（VACUUM），彻底收回磁盘空间
uv run purrcept-engine db vacuum

# 执行 SQLite quick_check 与外键完整性检查
uv run purrcept-engine db check

# 离线将旧版 v16 / v17 / v18 数据库 Copy-Compact 升级至 v19（自动备份原库）
uv run purrcept-engine db migrate
```

指定数据目录或多主体中的特定主体：

```powershell
uv run purrcept-engine db stats --data-dir C:\data\purrcept
uv run purrcept-engine db stats kuri          # 多主体模式下指定主体 ID
```

### 从旧版数据库（v16 / v17 / v18）升级到 v19

升级前建议先停止宿主并做好数据目录备份。你可以离线运行 `uv run purrcept-engine db migrate`，或直接启动新版 Engine——两种方式都会采用**安全复制压缩（Copy-Compact）**流程完成升级：

1. 以只读方式打开旧库，新建启用了 WAL 与 `auto_vacuum = INCREMENTAL` 的 `engine.sqlite3.migrating`。
2. 仅迁移有效业务数据（保留前台会话、活动、贴纸、手机记录与 WebUI 人工审查记录 `human_feedback_links`），自动剥离旧版膨胀的后台反思/自动评审表、历史巨型模型请求正文与冗余检查点元数据，并将保留的媒体 BLOB 外置到 `<data_dir>/media/`。
3. 完整性核验通过后，将旧库 WAL 中已提交的数据合入原库，保留可独立打开的 `engine.sqlite3.v<旧版本>.bak`，再原子切换新库。
4. 切换失败时，旧库仍可从原路径打开并重试升级。确认新版运行正常后，可手动删除 `.bak` 备份释放磁盘空间。

> 更早的远古格式（v15 及以前）不被自动升级，启动时会安全拒绝并保持原文件不变。

---

## 2. 日志排查与健康检查

### 终端与文件日志

- **终端日志**：默认输出本地时区、短模块标签与生命周期前缀（`[刺激入站]`、`[注意评估]`、`[主脑思考]`、`[能力调用]`、`[行动完成]`）。
- **文件日志**：以结构化 JSON Lines 格式滚动保存在 `<data_dir>/logs/engine-YYYYMMDD-NNNNNN.log`（默认保留 7 天、单文件上限 10 MiB、最多 7 个文件），保留脱敏后的可读错误详情与异常堆栈。
- **凭据脱敏**：仅针对 `api_key`、`access_token`、`Authorization`、`Bearer`、`sk-*` 等敏感字段精确掩码，保留上游报错正文以便快速定位问题。

切换日志级别：

```powershell
uv run purrcept-engine --debug run
# 或：
uv run purrcept-engine --log-level DEBUG run
```

### 环境体检与健康接口

- 命令行体检：`uv run purrcept-engine doctor`（加 `--probe` 可顺带探测配置的模型端点）。
- Web 健康接口：启用 `[web]` 后可访问 `GET /api/health`，即使在启动装配阶段也可立即查询当前阶段与组件健康状态。

---

## 3. VS Code 断点调试

1. 用 VS Code 打开仓库根目录，确认已安装 `ms-python.python` 与 `ms-python.debugpy` 扩展，且 `.venv` 已就绪。
2. 按 `Ctrl+Shift+D` 打开“运行和调试”，选择 `.vscode/launch.json` 中的预设配置并按 `F5` 启动。

**常用断点位置速查：**

| 阶段 | 文件与入口 | 可观察内容 |
| --- | --- | --- |
| 1. 刺激入站 | `src/purrcept_engine/app/ingress.py` → `admit_input` | 输入来源、内容块与分配的 `input_id` |
| 2. 注意调度 | `src/purrcept_engine/domain/subject/coordinator.py` → `launch` / `adopt` | 合批输入与 `observe` / `wake` / `urgent` 决策 |
| 3. 专用判断 | `src/purrcept_engine/domain/subject/attention_service.py` → `assess` | 发给 JEV / 判断模型的请求与返回选项 |
| 4. 主脑轮次 | `src/purrcept_engine/domain/subject/foreground_service.py` → `run_foreground` | 唤醒输入快照与连续会话推进 |
| 5. 能力执行 | `src/purrcept_engine/infrastructure/execution/call_dispatcher.py` → `enter_provider` | `me.*` 能力路径、校验参数与执行回执 |

> 断点长时间暂停期间真实墙钟仍在推进；如需单步停留较久，可在 `purrcept.toml` 临时调大 `[subject.foreground_retry]` / `[subject.attention_retry]` 的超时秒数。

---

## 4. 开发验证与前端构建

### Python 质量验证

安装开发依赖组与全部 extras 后运行完整校验：

```powershell
uv sync --locked --all-groups --all-extras
$env:LITELLM_LOCAL_MODEL_COST_MAP = "True"
uv run python -m pytest -q
uv run ruff check src tests examples scripts
uv run ruff format --check src tests examples scripts
uv run pyright
uv run python -m compileall -q src tests examples scripts
```

### 前端 WebUI 构建

前端位于 `frontend/`（React 19 + TypeScript + Vite 8 + 仓内 `@purrcept/cel`），编译输出写入 `src/purrcept_engine/app/static/` 并随 Python wheel 一起分发：

```powershell
npm ci --prefix frontend
npm run typecheck --prefix frontend
npm test --prefix frontend
npm run styles --prefix frontend
npm run build --prefix frontend
```

前端目录结构与浏览器冒烟检查详见 [`frontend/README.md`](../frontend/README.md)。

---

## 5. 构建发行包与独立安装冒烟

### 构建 wheel 与 sdist

```powershell
uv build --no-sources
```

产物输出在 `dist/` 下（包含内置插件、配置模板与预编译静态资源；不包含根目录 `plugins/` 私有插件、`purrcept.toml` 与运行数据）。

### 全新独立环境验证

在不依赖开发源码树的隔离虚拟环境中验证 wheel、静态资源、真实 Windows Worker 与 SQLite 持久化：

```powershell
uv venv --python 3.12 build/install-smoke
uv pip install --python build/install-smoke/Scripts/python.exe --find-links vendor "dist/purrcept_engine-0.1.0-py3-none-any.whl[all]"
uv pip check --python build/install-smoke/Scripts/python.exe
$env:LITELLM_LOCAL_MODEL_COST_MAP = "True"
build/install-smoke/Scripts/python.exe -I -X utf8 scripts/verify_installation.py
```

### 关于 `vendor/purrcept_litellm-*.whl`

当前 `purrcept_litellm` 适配库 wheel 随仓提供在 `vendor/` 目录（来源与 SHA-256 见 [`vendor/README.md`](../vendor/README.md)）：
- 开发环境通过 `pyproject.toml` 中的 `[tool.uv.sources]` 自动解析。
- 独立安装或 `pip` 安装需附加 `--find-links vendor`。
- 待 `purrcept_litellm` 对应版本公开发布至 PyPI 并完成公开索引安装验证后，即可移除该本地覆盖。
