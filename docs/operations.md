# 运维、调试与开发指南

## 1. 离线数据库维护与体检

停止同目录运行的 Engine 后，可通过 CLI 执行 SQLite v19 统计、清理、压缩、校验与旧版（v16–v18）备份升级：

```powershell
uv run purrcept-engine db stats|clean|vacuum|check|migrate [--data-dir PATH] [subject_id]
uv run purrcept-engine doctor [--probe]
```

## 2. 验证、构建与独立安装冒烟

完整校验命令以 [`.github/workflows/ci.yml`](../.github/workflows/ci.yml) 为唯一权威定义（涵盖前端 `typecheck`/`test`/`styles`/`build`、后端 `pytest`/`ruff`/`pyright`/`compileall`、`scripts/test_split_release.py` 以及独立 wheel 安装冒烟）。

三仓本地联调与顺序发版见 `python scripts/split_release.py --help`。

```powershell
uv build --no-sources
uv venv --python 3.12 build/install-smoke
uv pip install --python build/install-smoke/Scripts/python.exe --find-links vendor "dist/purrcept_engine-0.1.0-py3-none-any.whl[all]"
uv pip check --python build/install-smoke/Scripts/python.exe
$env:LITELLM_LOCAL_MODEL_COST_MAP = "True"
build/install-smoke/Scripts/python.exe -I -X utf8 scripts/verify_installation.py
```

### 关于 `vendor/purrcept_litellm-*.whl`

当前 `purrcept_litellm` 适配库 wheel 随仓提供在 `vendor/` 目录（来源与 SHA-256 见 [`vendor/README.md`](../vendor/README.md)，由 `tests/test_architecture.py` 自动校验）：
- 开发环境通过 `pyproject.toml` 中的 `[tool.uv.sources]` 自动解析。
- 独立安装或 `pip` 安装需附加 `--find-links vendor`。
- 待 `purrcept_litellm` 发布至 PyPI 并经 `scripts/split_release.py release --apply` 验证后自动移除。

## 3. Linux 进程监督

行动 Worker 使用隔离解释器和显式继承的管道。宿主在下发行动前配置 CPU 时间和虚拟地址空间硬上限，通过 `/proc/<pid>/stat` 监督小数秒预算，另有独立墙钟期限。Linux 的内存配额按 Worker 的虚拟地址空间计算，与 Windows Job 的统计口径不同。

`computer.command` 以宿主账号运行，单独启动监督进程，借助 Linux subreaper 回收脱离原进程组的后代。超时、停止、断开或宿主退出时，监督进程按父子关系逐层终止仍在运行的命令。部署环境需允许 `prlimit`、`PR_SET_CHILD_SUBREAPER` 和读取 `/proc/self/task/<pid>/children`。没有写入 cgroup 的要求。

如需限制整个服务及所有命令的总体资源，可在 systemd 或容器层配置 cgroup 限额。避免向 Engine 服务账号授予超出任务需要的权限。无头浏览器只访问自己的页面，桌面驱动未启用时不会创建采样进程。
