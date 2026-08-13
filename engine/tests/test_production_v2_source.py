from __future__ import annotations

import dataclasses
import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from production_v2.source import (
    FrozenSourceCandidate,
    SourceError,
    materialize_source,
)


class WindowsSourceMaterializerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        found = shutil.which("git.exe")
        if not found:
            self.skipTest("Windows git.exe is required")
        self.git = Path(found)
        self.repository = self.root / "upstream"
        self.repository.mkdir()
        self._git("init", "--initial-branch=main")
        self._git("config", "user.name", "Fixture Maintainer")
        self._git("config", "user.email", "fixture@localhost")
        self._write("README.md", "local fixture\n")
        self._git("add", "--all")
        self._git("commit", "--no-gpg-sign", "-m", "earliest")
        self.earliest = self._git("rev-parse", "HEAD").strip()

        self._write("go.mod", "module example.test/source\n\ngo 1.24\n")
        self._write(
            "value.go",
            "package source\n\nfunc Value() int { return 1 }\n",
        )
        self._write(
            "existing_test.go",
            "package source\n\nfunc TestExistingBefore() {}\n",
        )
        self._write(".gitignore", "ignored.go\n")
        self._write(".gitattributes", "ignored.go export-ignore\n")
        self._write("ignored.go", "package source\n\nconst Ignored = true\n")
        self._git("add", "--all")
        self._git("add", "--force", "ignored.go")
        self._git("commit", "--no-gpg-sign", "-m", "buggy state")
        self.base = self._git("rev-parse", "HEAD").strip()

        self._write(
            "value.go",
            "package source\n\nfunc Value() int { return 2 }\n",
        )
        self._write(
            "existing_test.go",
            "package source\n\nfunc TestExistingAfter() {}\n",
        )
        self._write(
            "regression_test.go",
            "package source\n\nfunc TestRegression() {}\n",
        )
        self._write("testdata/case.txt", "expected=2\n")
        self._git("add", "--all")
        self._git("commit", "--no-gpg-sign", "-m", "fix value")
        self.fix = self._git("rev-parse", "HEAD").strip()
        self.hidden_paths = (
            "existing_test.go",
            "regression_test.go",
            "testdata/case.txt",
        )
        self.candidate = FrozenSourceCandidate(
            repo_url=str(self.repository),
            base_commit=self.base,
            fix_commit=self.fix,
            c_only_test_paths=self.hidden_paths,
            test_delta_sha256=self._delta_sha(
                self.base, self.fix, self.hidden_paths
            ),
            prompt_sha256="a" * 64,
            commands_sha256="b" * 64,
        )
        self.instance = self.root / "instance"
        self.instance.mkdir()

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def _git(self, *arguments: str, input_bytes: bytes | None = None) -> str:
        completed = subprocess.run(
            [str(self.git), *arguments],
            cwd=self.repository,
            input=input_bytes,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            shell=False,
            check=False,
        )
        if completed.returncode:
            raise AssertionError(completed.stderr.decode("utf-8", errors="replace"))
        return completed.stdout.decode("utf-8", errors="strict")

    def _write(self, relative: str, value: str) -> None:
        target = self.repository / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(value, encoding="utf-8", newline="\n")

    def _delta_sha(
        self, base: str, fix: str, paths: tuple[str, ...]
    ) -> str:
        completed = subprocess.run(
            [
                str(self.git), "diff", "--binary", "--full-index",
                "--no-ext-diff", "--no-renames", base, fix, "--", *paths,
            ],
            cwd=self.repository,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            shell=False,
            check=False,
        )
        self.assertEqual(0, completed.returncode, completed.stderr)
        return hashlib.sha256(completed.stdout).hexdigest()

    def _materialize(self, candidate: FrozenSourceCandidate | None = None):
        return materialize_source(
            candidate or self.candidate,
            self.instance,
            git_executable=self.git,
            allow_local_repository=True,
        )

    def test_materializes_bound_solver_baseline_and_gold_trees(self) -> None:
        artifacts = self._materialize()

        self.assertIn("return 1", (artifacts.solver / "value.go").read_text())
        self.assertIn(
            "TestExistingAfter",
            (artifacts.solver / "existing_test.go").read_text(),
        )
        self.assertTrue((artifacts.solver / "regression_test.go").is_file())
        self.assertEqual(
            "expected=2\n",
            (artifacts.solver / "testdata" / "case.txt").read_text(),
        )
        self.assertTrue((artifacts.solver / "Dockerfile").is_file())
        self.assertTrue((artifacts.solver / "ignored.go").is_file())

        self.assertIn("return 1", (artifacts.baseline / "value.go").read_text())
        self.assertIn(
            "TestExistingAfter",
            (artifacts.baseline / "existing_test.go").read_text(),
        )
        self.assertTrue((artifacts.baseline / "regression_test.go").is_file())
        self.assertEqual(
            "expected=2\n",
            (artifacts.baseline / "testdata" / "case.txt").read_text(),
        )
        self.assertIn("return 2", (artifacts.gold / "value.go").read_text())
        self.assertFalse((artifacts.baseline / ".git").exists())
        self.assertFalse((artifacts.gold / ".git").exists())

        manifest = json.loads(artifacts.manifest.read_text(encoding="utf-8"))
        self.assertEqual(self.base, manifest["candidate"]["base_commit"])
        self.assertEqual(self.fix, manifest["candidate"]["fix_commit"])
        self.assertEqual(1, manifest["parent_verification"]["parent_count"])
        self.assertEqual(
            list(self.hidden_paths),
            [item["path"] for item in manifest["public_reproduction_tests"]["files"]],
        )
        self.assertTrue(manifest["public_reproduction_tests"]["visible_to_task_agent"])
        self.assertEqual("Dockerfile", manifest["dockerfile"]["path"])
        self.assertEqual(
            hashlib.sha256(artifacts.manifest.read_bytes()).hexdigest(),
            artifacts.manifest_sha256,
        )
        for tree in ("solver", "baseline", "gold"):
            self.assertRegex(
                manifest["trees"][tree]["worktree_sha256"], r"^[0-9a-f]{64}$"
            )
            self.assertTrue(manifest["trees"][tree]["files"])
        self.assertEqual(
            [], list(self.instance.glob(".materialized-source.*.tmp"))
        )

    def test_reuses_instance_local_bare_repository_cache(self) -> None:
        cache_root = self.instance / "cache" / "repositories"
        first = materialize_source(
            self.candidate,
            self.instance,
            git_executable=self.git,
            output_name="first-source",
            allow_local_repository=True,
            repository_cache_root=cache_root,
            instance_boundary=self.instance,
        )
        first_manifest = json.loads(first.manifest.read_text(encoding="utf-8"))
        self.assertEqual(
            {"mode": "instance-bare-mirror", "cache_hit": False},
            first_manifest["repository_cache"],
        )
        mirrors = list(cache_root.glob("*.git"))
        self.assertEqual(1, len(mirrors))
        bare = subprocess.run(
            [str(self.git), "-C", str(mirrors[0]), "rev-parse", "--is-bare-repository"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            shell=False,
            check=True,
        ).stdout.strip()
        self.assertEqual(b"true", bare)

        second = materialize_source(
            self.candidate,
            self.instance,
            git_executable=self.git,
            output_name="second-source",
            allow_local_repository=True,
            repository_cache_root=cache_root,
            instance_boundary=self.instance,
        )
        second_manifest = json.loads(second.manifest.read_text(encoding="utf-8"))
        self.assertEqual(
            {"mode": "instance-bare-mirror", "cache_hit": True},
            second_manifest["repository_cache"],
        )
        self.assertEqual(1, len(list(cache_root.glob("*.git"))))
        self.assertEqual(
            (first.solver / "value.go").read_bytes(),
            (second.solver / "value.go").read_bytes(),
        )

    def test_solver_has_one_neutral_clean_commit_and_no_upstream_identity(self) -> None:
        artifacts = self._materialize()
        log = subprocess.run(
            [str(self.git), "log", "--all", "--format=%H%x00%s"],
            cwd=artifacts.solver,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            shell=False,
            check=True,
        ).stdout
        self.assertEqual(1, len(log.strip().splitlines()))
        _commit, message = log.strip().split(b"\0", 1)
        self.assertEqual(b"Baseline source", message)
        remote = subprocess.run(
            [str(self.git), "remote"], cwd=artifacts.solver,
            stdout=subprocess.PIPE, shell=False, check=True,
        ).stdout
        status = subprocess.run(
            [str(self.git), "status", "--porcelain=v1"], cwd=artifacts.solver,
            stdout=subprocess.PIPE, shell=False, check=True,
        ).stdout
        tags = subprocess.run(
            [str(self.git), "tag", "--list"], cwd=artifacts.solver,
            stdout=subprocess.PIPE, shell=False, check=True,
        ).stdout
        self.assertEqual(b"", remote)
        self.assertEqual(b"", status)
        self.assertEqual(b"", tags)
        self.assertTrue((artifacts.solver / ".git").is_dir())
        tracked = subprocess.run(
            [str(self.git), "ls-files", "--", "ignored.go"],
            cwd=artifacts.solver,
            stdout=subprocess.PIPE,
            shell=False,
            check=True,
        ).stdout
        self.assertEqual(b"ignored.go\n", tracked)
        needles = (self.base.encode("ascii"), self.fix.encode("ascii"))
        for path in artifacts.solver.rglob("*"):
            if path.is_file():
                payload = path.read_bytes()
                self.assertFalse(any(needle in payload for needle in needles), path)
        with (artifacts.solver / "value.go").open("a", encoding="utf-8") as handle:
            handle.write("\n// local change\n")
        own_diff = subprocess.run(
            [str(self.git), "diff", "--", "value.go"],
            cwd=artifacts.solver,
            stdout=subprocess.PIPE,
            shell=False,
            check=True,
        ).stdout
        self.assertIn(b"local change", own_diff)

    def test_wrong_parent_is_rejected_and_staging_is_removed(self) -> None:
        invalid = dataclasses.replace(self.candidate, base_commit=self.earliest)
        with self.assertRaisesRegex(SourceError, "父提交"):
            self._materialize(invalid)
        self.assertFalse((self.instance / "materialized-source").exists())
        self.assertEqual(
            [], list(self.instance.glob(".materialized-source.*.tmp"))
        )

    def test_hidden_delta_hash_mismatch_is_rejected(self) -> None:
        invalid = dataclasses.replace(self.candidate, test_delta_sha256="0" * 64)
        with self.assertRaisesRegex(SourceError, "增量.*不一致"):
            self._materialize(invalid)
        self.assertFalse((self.instance / "materialized-source").exists())

    def test_unsafe_hidden_path_cannot_write_outside_instance(self) -> None:
        invalid = dataclasses.replace(
            self.candidate,
            c_only_test_paths=("../outside_test.go",),
        )
        with self.assertRaisesRegex(SourceError, "不安全"):
            self._materialize(invalid)
        self.assertFalse((self.root / "outside_test.go").exists())

    def test_git_symlink_tree_entry_is_rejected(self) -> None:
        link_payload = self.repository / "link-payload.txt"
        link_payload.write_text("value.go", encoding="utf-8")
        blob = self._git("hash-object", "-w", str(link_payload)).strip()
        link_payload.unlink()
        self._git("update-index", "--add", "--cacheinfo", "120000", blob, "linked")
        self._write(
            "regression_test.go",
            "package source\n\nfunc TestRegressionChanged() {}\n",
        )
        self._git("add", "regression_test.go")
        self._git("commit", "--no-gpg-sign", "-m", "unsafe linked tree")
        linked_fix = self._git("rev-parse", "HEAD").strip()
        paths = ("regression_test.go",)
        candidate = dataclasses.replace(
            self.candidate,
            base_commit=self.fix,
            fix_commit=linked_fix,
            c_only_test_paths=paths,
            test_delta_sha256=self._delta_sha(self.fix, linked_fix, paths),
        )
        with self.assertRaisesRegex(SourceError, "链接、子模块或非常规"):
            self._materialize(candidate)

    def test_reparse_instance_root_is_rejected_when_supported(self) -> None:
        actual = self.root / "actual-instance"
        actual.mkdir()
        linked = self.root / "linked-instance"
        try:
            os.symlink(actual, linked, target_is_directory=True)
        except OSError:
            created = subprocess.run(
                [
                    "cmd.exe", "/d", "/c", "mklink", "/J",
                    str(linked), str(actual),
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                shell=False,
                check=False,
            )
            if created.returncode:
                self.skipTest("当前 Windows 策略不允许创建目录链接")
        with self.assertRaisesRegex(SourceError, "链接或重解析点"):
            materialize_source(
                self.candidate,
                linked,
                git_executable=self.git,
                allow_local_repository=True,
            )

    def test_reparse_repository_cache_is_rejected_when_supported(self) -> None:
        cache_parent = self.instance / "cache"
        cache_parent.mkdir()
        actual = cache_parent / "actual-repositories"
        actual.mkdir()
        linked = cache_parent / "repositories"
        try:
            os.symlink(actual, linked, target_is_directory=True)
        except OSError:
            created = subprocess.run(
                [
                    "cmd.exe", "/d", "/c", "mklink", "/J",
                    str(linked), str(actual),
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                shell=False,
                check=False,
            )
            if created.returncode:
                self.skipTest("当前 Windows 策略不允许创建目录链接")
        with self.assertRaisesRegex(SourceError, "仓库缓存路径不得经过链接或重解析点"):
            materialize_source(
                self.candidate,
                self.instance,
                git_executable=self.git,
                allow_local_repository=True,
                repository_cache_root=linked,
            )


if __name__ == "__main__":
    unittest.main()
