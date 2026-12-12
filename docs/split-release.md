# 三仓联调与发版

在 Engine 根目录用 Windows PowerShell、Python 3.12 和 uv 0.9.27。默认同级目录为 `purrcept_core`、`purrcept_litellm`。两个子命令都接受 `--core D:\src\Core --litellm D:\src\LiteLLM`。

## 日常联调

```powershell
python scripts/split_release.py dev --extra web --extra qq
python scripts/split_release.py dev --test
```

三包都以 editable 安装到独立的 `.venv-dev`，随后检查实际导入位置。用 `.\.venv-dev\Scripts\python.exe` 运行自己的脚本。改源码直接生效，改依赖或切换 extras 后重跑。每次按本次选项精确同步，别在此环境存放其他工具。已有目录若没有本工具的归属标记会停止。

`--test` 启用 Engine 的 `all` 并分别跑三仓 pytest，排除适配器的真实供应商集成测试。联调用临时覆盖允许本地源码跨过旧版本约束，正式声明、锁与 `.venv` 保持原样。正式兼容性由发布流程的干净安装复测。

## 一次性准备

- 使用完整 Git 历史，配置临时克隆也可用的 Git 提交身份。三个 `origin` 的读写地址应分别指向 GitHub 上 `Windpicker-owo` 的 `Purrcept-Core`、`Purrcept-LiteLLM`、`Purrcept-Engine`，支持标准 HTTPS 或 SSH 地址。
- Git 和 GitHub CLI 已登录，能推两个库的 main、创建标签和 Release、查看 Actions、推 Engine 候选分支及开 PR。沿用两个库现有的 `release.published`、`publish.yml` 和 PyPI Trusted Publishing，不配置 PyPI 密钥。使用公开 PyPI，避免额外索引或镜像覆盖。
- 先由维护者检查并提交所有预期改动（含工具、配套代码和必要的变更说明），三仓保持干净。两个库必须在 main。Engine 默认在 main，其他本地分支必须显式指定。允许领先远端 main，远端 main 必须是本地 HEAD 的祖先或与之相同。缺少历史时先自行 fetch 核对。Engine 拒绝合仓点 `395cb351fc4ac2555fb0d5d54097123c5f446224` 及其后代。

## 首次发布

```powershell
# 只读预览，会查询远端 Git 和 PyPI
python scripts/split_release.py release
# 执行时同样展示计划，输入 release 确认一次
python scripts/split_release.py release --apply
```

首发默认从本地 `main` 准备 PR，不改写本地 `main`（如需从其他本地分支发布，可显式传入 `--engine-branch <branch>`）。按当前基线，Core 已在 v0.6.0，跳过发布；适配器沿用尚未发布的 0.2.3。

1. 以 PyPI 最新正式版对应的远端标签为基准比较文件树。无变更跳过，有变更优先使用已写高的版本，否则加 patch。可传 `--core-version minor`、`--litellm-version 0.3.0` 等，只支持三段正式版。Core 达到适配器约束上限时，将下限设为本次 Core、上限设为下一个 minor，并联动发版。
2. 从计划中的提交创建临时克隆，先构建两个候选 wheel，和 Engine 联测。按 Core、适配器顺序更新各自的版本与锁并按需提交，快进本地库 main，原子推送 main 和固定提交的标签。用 GitHub Release 触发现有工作流。每步核对提交、标签、工作流结果、PyPI 未撤回的 wheel 与 sdist，并验证安装。新 Core 可安装后才解析适配器正式锁。
3. 在临时 Engine 克隆中固定两个依赖为 `==`，首次移除旧适配库分发文件和安装指引，保留前端设计包。由 uv 生成锁，干净同步全部 extras、检查依赖并复测。仅推送候选分支，向远端 main 开 PR，包含所选分支的所有领先提交。Engine 自身版本不变，合并仍需审查。

## 中断与恢复

发布期间不要并行发版或修改三个仓库。工作流和 PyPI 各最多等待 40 分钟。网络错误、冲突或验证失败会停止，已完成的远端操作不会回滚。

- 先核对日志、标签提交、Actions 和 PyPI 文件。暂时性失败可在 GitHub 重跑对应失败任务，然后用原命令续跑。保留 Engine 根目录的 `.split-release.json`，它记录正在发布的库、提交和版本。成功后工具自动移除。重复运行会检查已有候选分支并复用匹配的开放 PR。
- 遇到版本占用、标签冲突、部分上传或需改代码时停止自动重试。核实远端结果后由维护者归档中断记录、提交修复并显式指定更高版本。不要移动标签、覆盖发行文件或强推分支。

离线演练用 `python scripts/test_split_release.py`。它只在临时假仓进行 Git 写入，替换 GitHub、PyPI 和构建安装命令。
