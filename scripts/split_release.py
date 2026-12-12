"""在独立环境联调三个项目，按固定提交发布两个库并为 Engine 开 PR。"""

import argparse
import json
import os
import re
import subprocess
import sys
import time
import tomllib
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]
CORE, ADAPTER, ENGINE = "purrcept_core", "purrcept_litellm", "purrcept_engine"
REPOS = {
    CORE: "Windpicker-owo/Purrcept-Core",
    ADAPTER: "Windpicker-owo/Purrcept-LiteLLM",
    ENGINE: "Windpicker-owo/Purrcept-Engine",
}
WHEEL = "vendor/purrcept_litellm-0.2.3-py3-none-any.whl"
INDEX = "https://pypi.org/simple"
MONOREPO_COMMIT = "395cb351fc4ac2555fb0d5d54097123c5f446224"
VERSION = r"(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)"


def require(ok: object, message: str) -> None:
    if not ok:
        raise ValueError(message)


def run(path: Path, *args: str, capture: bool = False, timeout: int = 1200) -> str:
    result = subprocess.run(
        args,
        cwd=path,
        check=True,
        timeout=timeout,
        encoding="utf-8",
        stdout=subprocess.PIPE if capture else None,
    )
    return (result.stdout or "").strip()


def git(path: Path, *args: str) -> str:
    return run(path, "git", "--no-optional-locks", *args, capture=True, timeout=120)


def metadata(path: Path) -> dict:
    return tomllib.loads((path / "pyproject.toml").read_text(encoding="utf-8"))


def version(value: str) -> tuple[int, ...]:
    require(re.fullmatch(VERSION, value), f"仅支持正式版 x.y.z，收到 {value}")
    return tuple(map(int, value.split(".")))


def python_in(env: Path) -> str:
    return str(env / ("Scripts/python.exe" if os.name == "nt" else "bin/python"))


def test_projects(paths: list[Path], python: str) -> None:
    for path in paths:
        markers = ["-m", "not integration"] if metadata(path)["project"]["name"] == ADAPTER else []
        run(path, python, "-I", "-m", "pytest", "-q", "-o", "pythonpath=", *markers)


def joint_install(
    paths: list[Path], env: Path, extras: list[str], wheels: list[Path] | None = None
) -> None:
    """用本地版本覆盖消费方旧约束，仅对本次 uv pip 解析生效。"""
    engine = paths[-1]
    require(env.resolve() == env, f"拒绝使用重定向环境 {env}")
    owner = env / ".purrcept-split-release"
    if env.exists():
        require(
            owner.is_file() and owner.read_text(encoding="utf-8") == str(engine),
            f"{env} 非本工具在当前仓库创建，请先自行移走该目录",
        )
    else:
        env.mkdir()
        run(engine, "uv", "venv", "--python", "3.12", str(env))
        owner.write_text(str(engine), encoding="utf-8")
    python = python_in(env)
    require((env / "pyvenv.cfg").is_file() and Path(python).is_file(), f"环境无效 {env}")
    args = ["uv", "pip", "install", "--python", python, "--no-sources", "--exact"]
    pins = []
    for path in paths:
        data = metadata(path)
        project = data["project"]
        name = project["name"]
        args.extend(data["dependency-groups"]["dev"])
        args.extend(["--reinstall-package", name])
        if path != engine:
            if wheels:
                (wheel,) = [w for w in wheels if w.name.startswith(name + "-")]
                pins.append(f"{name} @ {wheel.as_uri()}")
            else:
                pins.append(f"-e {path.as_uri()}")
                args.extend(["-e", str(path)])
    if wheels:
        args.extend(map(str, wheels))
    allowed = metadata(engine)["project"]["optional-dependencies"]
    require(set(extras) <= allowed.keys(), f"可选功能应来自 {list(allowed)}")
    args.extend(["-e", str(engine) + (f"[{','.join(extras)}]" if extras else "")])
    with TemporaryDirectory() as tmp:
        overrides = Path(tmp) / "local.txt"
        overrides.write_text("\n".join(pins), encoding="utf-8")
        run(engine, *args, "--overrides", str(overrides))
    for path in paths:
        name = metadata(path)["project"]["name"]
        base = env if wheels and path != engine else path / "src"
        run(
            engine,
            python,
            "-I",
            "-c",
            (
                "from importlib import import_module; from pathlib import Path; import sys; "
                "p = Path(import_module(sys.argv[1]).__file__).resolve(); print(p); "
                "sys.exit(0 if p.is_relative_to(Path(sys.argv[2])) else '导入来源错误')"
            ),
            name,
            str(base),
        )


@dataclass
class Repo:
    path: Path
    name: str
    branch: str
    head: str
    main: str
    current: str
    target: str
    publish: bool = False
    constraint: str = ""
    resume: bool = False

    @property
    def tag(self) -> str:
        return f"v{self.target}"

    def gh(self, *args: str) -> str:
        return run(
            self.path,
            "gh",
            *args,
            "--repo",
            "github.com/" + REPOS[self.name],
            capture=True,
            timeout=60,
        )


def refs(path: Path) -> dict[str, str]:
    return {
        ref: sha
        for sha, ref in (
            line.split()
            for line in git(path, "ls-remote", "--heads", "--tags", "origin").splitlines()
        )
    }


def inspect_repo(path: Path, name: str, branch: str) -> tuple[Repo, dict[str, str]]:
    require(Path(git(path, "rev-parse", "--show-toplevel")).resolve() == path, f"非仓根 {path}")
    require(git(path, "branch", "--show-current") == branch, f"{path} 请先切到 {branch}")
    require(not git(path, "status", "--porcelain", "-uall"), f"{path} 有未提交文件")
    require(git(path, "rev-parse", "--is-shallow-repository") == "false", "请使用完整历史")
    repo = REPOS[name].lower()
    for flags in ((), ("--push",)):
        url = git(path, "remote", "get-url", "--all", *flags, "origin").lower().removesuffix(".git")
        require(
            url
            in {
                f"https://github.com/{repo}",
                f"git@github.com:{repo}",
                f"ssh://git@github.com/{repo}",
            },
            f"{path} 的 origin 应为 {repo}",
        )
    remote = refs(path)
    head = git(path, "rev-parse", "HEAD")
    main = remote["refs/heads/main"]
    git(path, "merge-base", "--is-ancestor", main, head)
    if name == ENGINE:
        history = git(path, "rev-list", head).splitlines()
        require(MONOREPO_COMMIT not in history, f"拒绝包含合仓点 {MONOREPO_COMMIT}")
    current = metadata(path)["project"]["version"]
    version(current)
    return Repo(path, name, branch, head, main, current, current), remote


def releases(name: str) -> dict:
    try:
        with urllib.request.urlopen(
            f"https://pypi.org/pypi/{name.replace('_', '-')}/json", timeout=20
        ) as response:
            data = json.load(response)
    except (OSError, ValueError) as exc:
        raise ValueError(f"查询 PyPI {name} 失败，发布状态未知，请重试：{exc}") from exc
    files = data["releases"]
    require(data["info"]["version"] in files, f"{name} 的 PyPI 数据不完整")
    return files


def complete(files: list[dict]) -> bool:
    kinds = {f["packagetype"] for f in files if not f["yanked"]}
    return {"bdist_wheel", "sdist"} <= kinds


def tag_commit(remote: dict[str, str], tag: str) -> str | None:
    ref = "refs/tags/" + tag
    return remote.get(ref + "^{}", remote.get(ref))


def plan_library(
    lib: Repo, remote: dict[str, str], bump: str | None, pending: dict, core: str = ""
) -> None:
    published = releases(lib.name)
    latest = max((v for v in published if re.fullmatch(VERSION, v)), key=version)
    lib.resume = pending.get("name") == lib.name
    if lib.resume:
        require(
            pending == {"name": lib.name, "head": lib.head, "version": lib.current},
            f"{lib.name} 与上次中断的提交不一致",
        )
        require(version(latest) <= version(lib.current), "PyPI 已有更新版本")
        require(not bump or bump in ("patch", "minor", lib.current), "请先续跑原版本")
    else:
        require(complete(published[latest]), f"{lib.name} {latest} 发行文件不完整或撤回")
    base = tag_commit(remote, f"v{latest}")
    if not base:
        raise ValueError(f"{lib.name} 缺少已发布的远端标签 v{latest}")
    if git(lib.path, "tag", "--list", f"v{latest}"):
        require(
            git(lib.path, "rev-parse", f"refs/tags/v{latest}^{{commit}}") == base,
            f"{lib.name} 本地与远端标签 v{latest} 不一致",
        )
    git(lib.path, "merge-base", "--is-ancestor", base, lib.head)
    tagged = tomllib.loads(git(lib.path, "show", f"{base}:pyproject.toml"))["project"]
    require(tagged["version"] == latest and tagged["name"] == lib.name, "已发布标签元数据冲突")
    require(version(lib.current) >= version(latest), f"{lib.name} 本地版本低于 PyPI")
    if core:
        deps = metadata(lib.path)["project"]["dependencies"]
        matches = [d for d in deps if d.startswith(CORE)]
        require(len(matches) == 1, "无法定位适配器 Core 依赖")
        bounds = re.fullmatch(rf"{CORE}>=({VERSION}),<({VERSION})", matches[0])
        if not bounds:
            raise ValueError(f"不支持的适配器约束 {matches[0]}")
        if not version(bounds[1]) <= version(core) < version(bounds[2]):
            require(version(core) >= version(bounds[1]), "拒绝放宽适配器要求的 Core 下限")
            major, minor, _ = version(core)
            lib.constraint = f"{CORE}>={core},<{major}.{minor + 1}.0"
    changed = git(lib.path, "diff", "--name-only", base, lib.head)
    if not lib.resume and not changed and not lib.constraint:
        require(not bump or bump in ("patch", "minor", latest), f"{lib.name} 无变更可发布")
        return
    lib.publish = True
    if lib.resume:
        require(not lib.constraint, "续跑期间 Core 兼容范围发生变化")
    elif bump and bump not in ("patch", "minor"):
        lib.target = bump
    elif bump or lib.current == latest:
        major, minor, patch = version(latest)
        lib.target = f"{major}.{minor + 1}.0" if bump == "minor" else f"{major}.{minor}.{patch + 1}"
    require(version(lib.target) >= version(lib.current), "拒绝降低本地版本")
    if not lib.resume:
        require(
            lib.target not in published and version(lib.target) > version(latest),
            f"{lib.tag} 已发布",
        )
    local = git(lib.path, "tag", "--list", lib.tag)
    existing = tag_commit(remote, lib.tag)
    require(
        not local or (lib.resume and git(lib.path, "rev-list", "-1", lib.tag) == lib.head),
        f"本地标签冲突 {lib.tag}",
    )
    require(not existing or (lib.resume and existing == lib.head), f"远端标签冲突 {lib.tag}")


def edit_project(path: Path, replacements: dict[str, str]) -> None:
    """只替换已知 TOML 字面量，保留其他配置和注释。"""
    file = path / "pyproject.toml"
    text = file.read_text(encoding="utf-8")
    for old, new in replacements.items():
        require(text.count(old) == 1, f"{file} 缺少唯一的 {old}")
        text = text.replace(old, new)
    tomllib.loads(text)
    file.write_text(text, encoding="utf-8", newline="\n")


def migrate(path: Path) -> list[str]:
    """公开索引安装成功后，仅迁移首次发布所用的适配库文件。"""
    sources = metadata(path).get("tool", {}).get("uv", {}).get("sources", {})
    if "purrcept-litellm" not in sources:
        require(not (path / WHEEL).exists(), "旧 wheel 仍存在，请核对来源")
        return []
    require(sources["purrcept-litellm"] == {"path": WHEEL}, "未知的适配器来源")
    files = ["vendor/README.md", WHEEL]
    for file in files:
        (path / file).unlink()
    source = f'purrcept-litellm = {{ path = "{WHEEL}" }}\n'
    if len(sources) == 1:
        source = "[tool.uv.sources]\n" + source + "\n"
    edit_project(path, {source: "", '"vendor", ': ""})
    for file in (
        "README.md",
        "docs/getting-started.md",
        "docs/operations.md",
        ".github/workflows/ci.yml",
        ".github/ISSUE_TEMPLATE/bug_report.md",
    ):
        doc = path / file
        text = doc.read_text(encoding="utf-8")
        text = re.sub(r"；由于 .+?vendor/.+?。", "。", text)
        text = text.replace("，请显式指定 `vendor/` 目录", "")
        text = re.sub(
            r"`purrcept_litellm` 适配库当前随仓库 .+?vendor`：",
            "请先激活 Python 3.12 虚拟环境：",
            text,
        )
        text = re.sub(
            r"(?ms)^### `pip install \.` 提示找不到 `purrcept_litellm.*?(?=^### |\Z)", "", text
        )
        text = re.sub(r"(?ms)^### 关于 `vendor/purrcept_litellm.*?(?=^#|\Z)", "", text)
        text = text.replace("--find-links vendor ", "")
        require(
            "--find-links vendor" not in text and "`vendor/" not in text,
            f"请检查 {file} 中的旧安装说明",
        )
        doc.write_text(text.rstrip() + "\n", encoding="utf-8", newline="\n")
        files.append(file)
    return files


def lock(path: Path, pins: dict[str, str]) -> None:
    run(path, "uv", "lock", "--no-sources", "--default-index", INDEX, "--refresh")
    packages = tomllib.loads((path / "uv.lock").read_text(encoding="utf-8"))["package"]
    for name, target in pins.items():
        entries = [p for p in packages if p["name"] == name.replace("_", "-")]
        require(
            len(entries) == 1
            and entries[0]["version"] == target
            and entries[0]["source"] == {"registry": INDEX},
            f"锁文件未固定 PyPI {name} {target}",
        )


def commit(path: Path, files: list[str], message: str) -> str:
    git(path, "add", "--", *files)
    if git(path, "diff", "--cached", "--name-only"):
        git(path, "commit", "-m", message, "--", *files)
    require(not git(path, "status", "--porcelain", "-uall"), f"{path} 产生额外改动")
    return git(path, "rev-parse", "HEAD")


def wait_for(check, description: str) -> None:
    print("等待", description, flush=True)
    deadline = time.monotonic() + 2400
    while not check():
        if time.monotonic() >= deadline:
            raise TimeoutError(f"等待 {description} 超过 40 分钟，请核对后用原命令续跑")
        time.sleep(15)


def workflow(lib: Repo) -> bool:
    runs = json.loads(
        lib.gh(
            "run",
            "list",
            "--workflow",
            "publish.yml",
            "--event",
            "release",
            "--commit",
            lib.head,
            "--json",
            "headSha,headBranch,status,conclusion,url",
        )
    )
    for item in runs:
        if item["headSha"] == lib.head and item["headBranch"] == lib.tag:
            if item["status"] != "completed":
                return False
            require(item["conclusion"] == "success", f"发布工作流失败 {item['url']}")
            return True
    return False


def unchanged(repo: Repo) -> dict[str, str]:
    now, remote = inspect_repo(repo.path, repo.name, repo.branch)
    require(now.head == repo.head and now.main == repo.main, f"{repo.name} 分支已变化，请重试")
    return remote


def publish(lib: Repo, path: Path, state: Path) -> None:
    if lib.publish:
        if not lib.resume:
            lock(path, {})
            sha = commit(path, ["pyproject.toml", "uv.lock"], f"发布 {lib.name} {lib.target}")
            require(
                sha == lib.head or git(path, "show", "-s", "--format=%P", sha) == lib.head,
                "临时仓库出现计划外提交",
            )
            require(metadata(path)["project"]["version"] == lib.target, "候选版本已变化")
            print(f"{lib.name} {lib.tag} → {sha}", flush=True)
            require(lib.target not in releases(lib.name), f"{lib.tag} 已被发布")
            require(not tag_commit(unchanged(lib), lib.tag), f"{lib.tag} 已存在")
            if sha != lib.head:
                git(lib.path, "fetch", "--no-tags", str(path), sha)
                git(lib.path, "merge", "--ff-only", sha)
                lib.head = sha
            with state.open("x", encoding="utf-8") as record:
                json.dump({"name": lib.name, "version": lib.target, "head": sha}, record)
        remote = unchanged(lib)
        existing = tag_commit(remote, lib.tag)
        if existing is None:
            require(lib.target not in releases(lib.name), f"{lib.tag} 已被发布")
            git(
                lib.path,
                "push",
                "--atomic",
                "--no-follow-tags",
                "origin",
                f"{lib.head}:refs/heads/main",
                f"{lib.head}:refs/tags/{lib.tag}",
            )
        remote = refs(lib.path)
        require(
            tag_commit(remote, lib.tag) == lib.head and remote["refs/heads/main"] == lib.head,
            f"{lib.tag} 远端提交不符",
        )
        tags = lib.gh(
            "release", "list", "--limit", "100", "--json", "tagName", "--jq", ".[].tagName"
        ).splitlines()
        if lib.tag not in tags:
            lib.gh(
                "release", "create", lib.tag, "--verify-tag", "--title", lib.tag, "--generate-notes"
            )
        wait_for(lambda: workflow(lib), f"{lib.name} {lib.tag} publish.yml")
        wait_for(lambda: complete(releases(lib.name).get(lib.target, [])), f"PyPI {lib.tag}")
    run(
        path,
        "uv",
        "pip",
        "install",
        "--target",
        str(path.parent / (lib.name + "-check")),
        "--refresh-package",
        lib.name,
        "--only-binary",
        lib.name,
        "--default-index",
        INDEX,
        f"{lib.name}=={lib.target}",
    )
    if lib.publish:
        state.unlink()


def engine_pr(engine: Repo, path: Path, pins: dict[str, str], branch: str) -> None:
    files = migrate(path)
    deps = metadata(path)["project"]["dependencies"]
    changes = {}
    for name, target in pins.items():
        (old,) = [d for d in deps if d.startswith(name)]
        changes[f'"{old}"'] = f'"{name}=={target}"'
    edit_project(path, changes)
    lock(path, pins)
    run(path, "uv", "sync", "--locked", "--no-sources", "--all-groups", "--all-extras")
    python = python_in(path / ".venv")
    run(path, "uv", "pip", "check", "--python", python)
    test_projects([path], python)
    title = f"同步 Core {pins[CORE]} 与 LiteLLM {pins[ADAPTER]}"
    sha = commit(path, [*files, "pyproject.toml", "uv.lock"], title)
    require(
        sha == engine.head or git(path, "show", "-s", "--format=%P", sha) == engine.head,
        "Engine 候选提交的父提交不符",
    )
    if sha == engine.main:
        print("Engine 已同步")
        return
    ref = "refs/heads/" + branch
    previous = unchanged(engine).get(ref)
    if previous:
        git(path, "fetch", "--no-tags", "canonical", ref)
        require(git(path, "rev-parse", "FETCH_HEAD") == previous, "候选分支发生变化")
        if previous != engine.head:
            require(
                git(path, "show", "-s", "--format=%P %T", previous)
                == git(path, "show", "-s", "--format=%P %T", sha),
                "候选分支冲突",
            )
        else:
            require(previous == sha, "候选分支冲突")
        sha = previous
    else:
        git(path, "push", "--no-follow-tags", "canonical", f"{sha}:{ref}")
    require(unchanged(engine).get(ref) == sha, "远端候选分支与验证提交不符")
    prs = json.loads(
        engine.gh(
            "pr",
            "list",
            "--base",
            "main",
            "--head",
            branch,
            "--json",
            "url,headRefOid,isCrossRepository",
        )
    )
    existing = [pr["url"] for pr in prs if not pr["isCrossRepository"] and pr["headRefOid"] == sha]
    if existing:
        print(existing[0])
    else:
        print(
            engine.gh(
                "pr",
                "create",
                "--base",
                "main",
                "--head",
                branch,
                "--title",
                title,
                "--body",
                f"基于 {engine.head}，已完成候选 wheel 联测和锁定安装测试。",
            )
        )


def release(paths: list[Path], args: argparse.Namespace) -> None:
    state = paths[-1] / ".split-release.json"
    pending = json.loads(state.read_text(encoding="utf-8")) if state.exists() else {}
    repos = []
    for name, path in zip(REPOS, paths, strict=True):
        branch = args.engine_branch if name == ENGINE else "main"
        repo, remote = inspect_repo(path, name, branch)
        if name == CORE:
            plan_library(repo, remote, args.core_version, pending)
        if name == ADAPTER:
            plan_library(repo, remote, args.litellm_version, pending, repos[0].target)
        repos.append(repo)
    core, adapter, engine = repos
    require(
        not pending or core.resume or (adapter.resume and not core.publish),
        "请先完成上次中断的发布",
    )
    pins = {CORE: core.target, ADAPTER: adapter.target}
    branch = f"release/deps-{core.target}-{adapter.target}-{engine.head[:12]}"
    for repo in repos:
        print(
            f"{REPOS[repo.name]}  {repo.path}\n  {repo.branch} {repo.head}"
            f"  origin/main {repo.main}\n  {repo.current} → {repo.target}"
        )
        if repo.publish:
            print("  续跑" if repo.resume else "  仅按需提交 pyproject.toml、uv.lock，快进 main")
            print(f"  推送 main 和 {repo.tag}，创建 GitHub Release，等待 Actions 与 PyPI")
            if repo.constraint:
                print("  同步兼容约束", repo.constraint)
        elif repo.name != ENGINE:
            print("  跳过发版，验证已发布 wheel")
    print(
        f"先隔离构建并联测。验证发布后固定 {pins}，按需移除旧适配器 wheel 和安装说明，"
        f"更新 uv.lock，复测后推送 {branch} → main 的 PR（含本地领先提交，不合并）。"
    )
    if not args.apply:
        return
    require(input("输入 release 确认执行：").strip() == "release", "已取消")
    with TemporaryDirectory() as tmp:
        copies = []
        wheels = []
        for repo in repos:
            path = Path(tmp) / repo.name
            git(
                Path(tmp),
                "clone",
                "--no-hardlinks",
                "--no-checkout",
                "--no-tags",
                "--single-branch",
                "--branch",
                repo.branch,
                str(repo.path),
                str(path),
            )
            git(path, "checkout", "--detach", repo.head)
            copies.append(path)
            if repo.name == ENGINE:
                git(
                    path,
                    "remote",
                    "add",
                    "canonical",
                    git(repo.path, "remote", "get-url", "origin"),
                )
                continue
            changes = {}
            if repo.target != repo.current:
                changes[f'version = "{repo.current}"'] = f'version = "{repo.target}"'
            if repo.constraint:
                (old,) = [
                    d for d in metadata(path)["project"]["dependencies"] if d.startswith(CORE)
                ]
                changes[f'"{old}"'] = f'"{repo.constraint}"'
            if changes:
                edit_project(path, changes)
            out = Path(tmp) / "wheels"
            run(path, "uv", "build", "--wheel", "--no-sources", "--out-dir", str(out))
            (wheel,) = out.glob(f"{repo.name}-{repo.target}-*.whl")
            wheels.append(wheel)
        env = Path(tmp) / "joint"
        joint_install(copies, env, ["all"], wheels)
        test_projects(copies, python_in(env))
        for repo in repos:
            unchanged(repo)
        publish(core, copies[0], state)
        publish(adapter, copies[1], state)
        engine_pr(engine, copies[-1], pins, branch)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    dev = commands.add_parser("dev", help="安装三仓 editable 到 .venv-dev")
    dev.add_argument("--extra", action="append", default=[], help="Engine 可选功能，可重复")
    dev.add_argument("--test", action="store_true", help="包含 all 并运行三仓离线测试")
    rel = commands.add_parser("release", help="预览发版计划，默认只读")
    rel.add_argument("--apply", action="store_true", help="展示计划后请求一次确认")
    rel.add_argument("--engine-branch", default="main", help="Engine 当前本地分支，默认 main")
    for slug in ("core", "litellm"):
        for cmd in (dev, rel):
            cmd.add_argument(f"--{slug}", type=Path, default=ROOT.parent / f"purrcept_{slug}")
        rel.add_argument(f"--{slug}-version", help="patch、minor 或 x.y.z，默认优先未发版本")
    args = parser.parse_args()
    paths = [args.core.resolve(), args.litellm.resolve(), ROOT]
    for name, path in zip(REPOS, paths, strict=True):
        require(metadata(path)["project"]["name"] == name, f"{path} 应为 {name}")
    os.environ.pop("UV_PROJECT_ENVIRONMENT", None)
    os.environ.pop("VIRTUAL_ENV", None)
    os.environ["LITELLM_LOCAL_MODEL_COST_MAP"] = "True"
    os.environ["GIT_TERMINAL_PROMPT"] = "0"
    os.environ["GIT_NO_REPLACE_OBJECTS"] = "1"
    os.environ["GH_PROMPT_DISABLED"] = "1"
    if args.command == "dev":
        env = ROOT / ".venv-dev"
        joint_install(paths, env, ["all"] if args.test else args.extra)
        if args.test:
            test_projects(paths, python_in(env))
    else:
        release(paths, args)


if __name__ == "__main__":
    try:
        main()
    except subprocess.TimeoutExpired as exc:
        sys.exit(f"停止：{exc.cmd} 超过 {exc.timeout} 秒，请检查网络和远端状态后重试")
    except (ValueError, OSError, subprocess.SubprocessError, EOFError) as exc:
        sys.exit(f"停止：{exc}")
