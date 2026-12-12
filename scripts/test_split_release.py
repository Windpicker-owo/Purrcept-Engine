"""离线演练。Git 只允许本地文件传输，GitHub、PyPI、构建与安装均用替身。"""

import argparse
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import split_release as cli
from split_release import ADAPTER, CORE, ENGINE, REPOS, WHEEL, git

FILES = [{"packagetype": kind, "yanked": False} for kind in ("sdist", "bdist_wheel")]
DOCS = (
    "README.md",
    "docs/getting-started.md",
    "docs/operations.md",
    ".github/workflows/ci.yml",
    ".github/ISSUE_TEMPLATE/bug_report.md",
)


def change(path: Path, file: str, content: str) -> str:
    dest = path / file
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(content, encoding="utf-8")
    return cli.commit(path, [file], "演练提交")


real_releases = cli.releases
real_install = cli.joint_install


class ReleaseTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(
            patch.dict(
                os.environ,
                {
                    "GIT_ALLOW_PROTOCOL": "file",
                    "HOME": str(self.tmp),
                    "XDG_CONFIG_HOME": str(self.tmp),
                    "GIT_CONFIG_GLOBAL": os.devnull,
                    "GIT_CONFIG_NOSYSTEM": "1",
                    "GIT_AUTHOR_NAME": "fixture",
                    "GIT_COMMITTER_NAME": "fixture",
                    "GIT_AUTHOR_EMAIL": "test@example.org",
                    "GIT_COMMITTER_EMAIL": "test@example.org",
                },
            )
        )
        self.enterContext(patch.object(tempfile, "tempdir", str(self.tmp)))
        self.paths = [self.tmp / name for name in REPOS]
        self.core, self.adapter, self.engine = self.paths
        self.pypi = {CORE: {"0.6.0": FILES}, ADAPTER: {"0.2.0": FILES}}
        self.events = []
        self.prs = []
        self.created = []
        self.failed = False
        self.args = argparse.Namespace(
            apply=True, engine_branch="feat/split-release", core_version=None, litellm_version=None
        )
        self.enterContext(patch("builtins.input", return_value="release"))
        self.enterContext(patch.object(cli, "releases", side_effect=self.pypi.__getitem__))
        self.enterContext(patch.object(cli.Repo, "gh", autospec=True, side_effect=self.gh))
        self.enterContext(patch.object(cli, "lock", side_effect=self.lock))
        self.enterContext(patch.object(cli, "joint_install"))
        self.execute = cli.run
        self.enterContext(patch.object(cli, "run", side_effect=self.command))

    def command(self, path, *args, **kwargs):
        self.assertTrue(path.resolve().is_relative_to(self.tmp))
        if args[0] == "git":
            if args[2:4] == ("remote", "get-url") and "--all" in args:
                return "https://github.com/" + REPOS[path.name]
            return self.execute(path, *args, **kwargs)
        if args[:2] == ("uv", "build"):
            out = Path(args[-1])
            out.mkdir(exist_ok=True)
            tag = cli.metadata(path)["project"]["version"]
            (out / f"{path.name}-{tag}-py3-none-any.whl").touch()
        elif "--target" in args:
            self.assertIn("--only-binary", args)
            self.events.append(args[-1])
        elif "pytest" in args:
            self.assertIn("pythonpath=", args)
            self.events.append(f"测试 {path.name}")
        elif args[:2] == ("uv", "sync"):
            self.assertIn("--locked", args)
            self.assertIn("--no-sources", args)
        else:
            self.assertEqual(args[:3], ("uv", "pip", "check"))
        return ""

    def lock(self, path, pins):
        if pins:
            self.assertFalse((path / WHEEL).exists())
            for name, v in pins.items():
                self.assertIn(v, self.pypi[name])
        elif path.name == ADAPTER:
            self.assertIn(cli.metadata(self.core)["project"]["version"], self.pypi[CORE])
        self.events.append("锁定 " + path.name)

    def gh(self, repo, *args):
        if args[:2] == ("release", "list"):
            return "\n".join(tag for name, tag in self.created if repo.name == name)
        if args[:2] == ("release", "create"):
            self.assertIn("--verify-tag", args)
            self.assertEqual(cli.tag_commit(cli.refs(repo.path), repo.tag), repo.head)
            self.created.append((repo.name, args[2]))
        elif args[:2] == ("run", "list"):
            self.assertIn("publish.yml", args)
            self.assertIn(repo.head, args)
            if not self.failed:
                self.pypi[repo.name][repo.target] = FILES
            return json.dumps(
                [
                    dict(
                        headSha=repo.head,
                        headBranch=repo.tag,
                        status="completed",
                        conclusion="failure" if self.failed else "success",
                        url="演练",
                    )
                ]
            )
        elif args[:2] == ("pr", "list"):
            return json.dumps(self.prs)
        else:
            self.assertEqual(args[:2], ("pr", "create"))
            self.assertEqual(args[args.index("--base") + 1], "main")
            ref = "refs/heads/" + args[args.index("--head") + 1]
            sha = cli.refs(repo.path)[ref]
            self.prs.append(dict(url=ref, headRefOid=sha, isCrossRepository=False))
        return ""

    def prepare(self):
        for path, v in zip(self.paths, ["0.6.0", "0.2.0", "0.1.0"], strict=True):
            origin = self.tmp / (path.name + ".git")
            git(self.tmp, "init", "--bare", "-b", "main", str(origin))
            git(self.tmp, "init", "-b", "main", str(path))
            git(path, "remote", "add", "origin", str(origin))
            change(path, ".gitignore", ".split-release.json\n")
            change(path, "uv.lock", "# 离线演练占位\n")
            data = f'[project]\nname = "{path.name}"\nversion = "{v}"\n'
            if path == self.adapter:
                data += 'dependencies = ["purrcept_core>=0.6.0,<0.7.0"]\n'
            if path == self.engine:
                data += (
                    'dependencies = ["purrcept_core>=0.6.0,<0.7", "purrcept_litellm>=0.2.3,<0.3"]\n'
                    f'[tool.uv.sources]\npurrcept-litellm = {{ path = "{WHEEL}" }}\n\n'
                    '[tool.hatch.build.targets.sdist]\nonly-include = ["vendor", "assets"]\n'
                )
                change(path, "vendor/README.md", "旧说明")
                change(path, WHEEL, "演练")
                change(path, "frontend/vendor/design", "保留")
                for doc in DOCS:
                    change(path, doc, "pip install --find-links vendor .")
            change(path, "pyproject.toml", data)
            if path != self.engine:
                git(path, "tag", f"v{v}")
            git(path, "push", "--tags", "origin", "main")
        git(self.engine, "switch", "-c", self.args.engine_branch)
        for i in range(4):
            change(self.engine, "配套.txt", str(i))
        change(self.adapter, "src/a.py", "a = 1")
        change(self.adapter, "src/a.py", "a = 2")
        data = (self.adapter / "pyproject.toml").read_text(encoding="utf-8")
        change(self.adapter, "pyproject.toml", data.replace("0.2.0", "0.2.3"))

    def test_first_release_recovery_and_next_patch(self):
        self.prepare()
        self.args.apply = False
        cli.release(self.paths, self.args)
        self.assertFalse(self.events)
        self.args.apply = True
        self.failed = True
        with self.assertRaisesRegex(ValueError, "工作流失败"):
            cli.release(self.paths, self.args)
        self.assertFalse(self.prs)
        self.assertTrue((self.engine / WHEEL).exists())
        self.assertEqual(self.created, [(ADAPTER, "v0.2.3")])
        self.assertEqual(self.events[:3], ["测试 " + name for name in REPOS])
        self.failed = False
        cli.release(self.paths, self.args)
        self.assertEqual(self.created, [(ADAPTER, "v0.2.3")])
        self.assertEqual(len(self.prs), 1)
        remote = self.tmp / (ENGINE + ".git")
        head = self.prs[0]["headRefOid"]
        self.assertEqual(
            git(remote, "rev-parse", head + "^"), git(self.engine, "rev-parse", "HEAD")
        )
        self.assertEqual(git(remote, "rev-parse", "main"), git(self.engine, "rev-parse", "main"))
        files = git(remote, "ls-tree", "-r", "--name-only", head).splitlines()
        self.assertNotIn(WHEEL, files)
        self.assertNotIn("vendor/README.md", files)
        self.assertIn("frontend/vendor/design", files)
        project = git(remote, "show", head + ":pyproject.toml")
        self.assertIn("purrcept_litellm==0.2.3", project)
        self.assertIn("purrcept_core==0.6.0", project)
        self.assertNotIn("vendor", project)
        cli.release(self.paths, self.args)
        self.assertEqual(len(self.prs), 1)
        change(self.adapter, "src/a.py", "a = 3")
        cli.release(self.paths, self.args)
        self.assertEqual(self.created, [(ADAPTER, "v0.2.3"), (ADAPTER, "v0.2.4")])
        change(self.core, "src/b.py", "b = 1")
        self.args.core_version = "minor"
        cli.release(self.paths, self.args)
        self.assertEqual(self.created[-2:], [(CORE, "v0.7.0"), (ADAPTER, "v0.2.5")])
        self.assertEqual(
            cli.metadata(self.adapter)["project"]["dependencies"], ["purrcept_core>=0.7.0,<0.8.0"]
        )

    def test_refuse_unsafe_inputs(self):
        self.prepare()
        with self.assertRaisesRegex(ValueError, "切到"):
            cli.inspect_repo(self.engine, ENGINE, "main")
        with patch.object(
            cli,
            "git",
            side_effect=lambda p, *a: cli.MONOREPO_COMMIT if a[0] == "rev-list" else git(p, *a),
        ):
            with self.assertRaisesRegex(ValueError, "合仓点"):
                cli.inspect_repo(self.engine, ENGINE, self.args.engine_branch)
        git(self.adapter, "push", "origin", "HEAD:refs/tags/v0.2.3")
        with self.assertRaisesRegex(ValueError, "标签冲突"):
            cli.release(self.paths, self.args)
        (self.core / "dirty").touch()
        with self.assertRaisesRegex(ValueError, "未提交"):
            cli.release(self.paths, self.args)
        self.assertFalse(self.events)

    def test_existing_docs(self):
        if not (cli.ROOT / WHEEL).exists():
            self.skipTest("首次迁移已完成")
        for file in [*DOCS, "pyproject.toml", "vendor/README.md", WHEEL]:
            target = self.tmp / file
            target.parent.mkdir(exist_ok=True, parents=True)
            shutil.copyfile(cli.ROOT / file, target)
        cli.migrate(self.tmp)
        for file in [*DOCS, "pyproject.toml"]:
            text = (self.tmp / file).read_text(encoding="utf-8")
            self.assertNotIn("vendor", text)
        self.assertIn("### 升级仓库", (self.tmp / DOCS[1]).read_text(encoding="utf-8"))

    def test_network_failure_and_partial_files(self):
        with patch.object(cli.urllib.request, "urlopen", side_effect=TimeoutError):
            with self.assertRaisesRegex(ValueError, "发布状态未知"):
                real_releases(CORE)
        self.assertFalse(cli.complete(FILES[:1]))
        self.assertFalse(cli.complete([FILES[0], {**FILES[1], "yanked": True}]))

    def test_foreign_environment(self):
        env = self.engine / ".venv-dev"
        env.mkdir(parents=True)
        with self.assertRaisesRegex(ValueError, "非本工具"):
            real_install(self.paths, env, [])
        self.assertFalse(list(env.iterdir()))


if __name__ == "__main__":
    unittest.main()
