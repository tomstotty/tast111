import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import factory  # noqa: E402
from tools import import_github_snapshots as importer  # noqa: E402


class InputValidationTests(unittest.TestCase):
    def test_canonical_github_repository(self):
        self.assertEqual(
            "https://github.com/example/project",
            importer.canonical_github_repository("https://github.com/example/project"),
        )
        self.assertEqual(
            "https://github.com/example/project",
            importer.canonical_github_repository("https://github.com/example/project.git"),
        )

    def test_rejects_ambiguous_or_lookalike_github_urls(self):
        invalid = [
            "http://github.com/example/project",
            "https://github.com.evil/example/project",
            "https://user@github.com/example/project",
            "https://github.com:443/example/project",
            "https://github.com/example/project/extra",
            "https://github.com/example/project/",
            "https://github.com/example/project?ref=main",
            "https://github.com/example/project#readme",
        ]
        for value in invalid:
            with self.subTest(value=value), self.assertRaises(RuntimeError):
                importer.canonical_github_repository(value)

    def test_requires_full_lowercase_commit_sha(self):
        self.assertEqual("a" * 40, importer.require_full_commit("a" * 40, "commit"))
        for value in ("a" * 39, "a" * 41, "A" * 40, "g" * 40, "main"):
            with self.subTest(value=value), self.assertRaisesRegex(RuntimeError, "40 位"):
                importer.require_full_commit(value, "commit")

    def test_license_path_must_be_safe_repository_relative_path(self):
        self.assertEqual("docs/LICENSE.md", importer.normalized_license_path("docs/LICENSE.md"))
        for value in ("", "/LICENSE", "../LICENSE", "docs/../LICENSE", "docs\\LICENSE", "README.md"):
            with self.subTest(value=value), self.assertRaises(RuntimeError):
                importer.normalized_license_path(value)

    def test_declared_spdx_must_match_license_content(self):
        with self.assertRaisesRegex(RuntimeError, "不匹配"):
            importer.verify_license_content("MIT", b"This is a README, not a license.")


@unittest.skipUnless(shutil.which("git"), "git is required")
class RepositoryImportTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)

    def tearDown(self):
        self.temporary.cleanup()

    def git(self, repo: Path, *args: str) -> str:
        result = subprocess.run(
            ["git", "-C", str(repo), *args],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        if result.returncode != 0:
            self.fail(f"git {' '.join(args)} failed: {result.stderr}")
        return result.stdout.strip()

    def initialize_work_repository(self, name: str) -> Path:
        repo = self.root / name
        repo.mkdir()
        self.git(repo, "init", "--quiet")
        self.git(repo, "config", "core.autocrlf", "false")
        self.git(repo, "config", "user.name", "Importer Test")
        self.git(repo, "config", "user.email", "importer-test@example.invalid")
        return repo

    def bare_remote(self, source: Path, name: str) -> str:
        bare = self.root / name
        result = subprocess.run(
            ["git", "clone", "--quiet", "--bare", str(source), str(bare)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        if result.returncode != 0:
            self.fail(f"git clone --bare failed: {result.stderr}")
        return bare.resolve().as_uri()

    def make_linear_remote(self, *, with_license: bool = True) -> tuple[str, str, str, bytes]:
        repo = self.initialize_work_repository("linear-source")
        license_content = (
            b"MIT License\nPermission is hereby granted, free of charge, to any person.\n"
            b'THE SOFTWARE IS PROVIDED "AS IS".\n'
        )
        if with_license:
            (repo / "LICENSE").write_bytes(license_content)
        (repo / "value.go").write_text("package value\n\nconst Value = 1\n", encoding="utf-8")
        self.git(repo, "add", "-A")
        self.git(repo, "commit", "--quiet", "-m", "base")
        base = self.git(repo, "rev-parse", "HEAD")
        (repo / "value.go").write_text("package value\n\nconst Value = 2\n", encoding="utf-8")
        self.git(repo, "add", "-A")
        self.git(repo, "commit", "--quiet", "-m", "fix")
        fix = self.git(repo, "rev-parse", "HEAD")
        return self.bare_remote(repo, "linear.git"), base, fix, license_content

    def make_merge_remote(self) -> tuple[str, str]:
        repo = self.initialize_work_repository("merge-source")
        (repo / "LICENSE").write_text(
            'MIT License\nPermission is hereby granted, free of charge, to any person.\n'
            'THE SOFTWARE IS PROVIDED "AS IS".\n',
            encoding="utf-8",
        )
        (repo / "base.go").write_text("package merge\n", encoding="utf-8")
        self.git(repo, "add", "-A")
        self.git(repo, "commit", "--quiet", "-m", "base")
        main_branch = self.git(repo, "rev-parse", "--abbrev-ref", "HEAD")
        self.git(repo, "checkout", "--quiet", "-b", "feature")
        (repo / "feature.go").write_text("package merge\n", encoding="utf-8")
        self.git(repo, "add", "-A")
        self.git(repo, "commit", "--quiet", "-m", "feature")
        self.git(repo, "checkout", "--quiet", main_branch)
        (repo / "main.go").write_text("package merge\n", encoding="utf-8")
        self.git(repo, "add", "-A")
        self.git(repo, "commit", "--quiet", "-m", "main")
        self.git(repo, "merge", "--quiet", "--no-ff", "feature", "-m", "merge fix")
        merge = self.git(repo, "rev-parse", "HEAD")
        return self.bare_remote(repo, "merge.git"), merge

    def import_linear(self, remote: str, base: str, fix: str):
        target = self.root / "imported"
        evidence = self.root / "source-import.json"
        record = importer.import_repository(
            target=target,
            evidence=evidence,
            upstream_repo="https://github.com/example/project.git",
            upstream_fix=fix,
            upstream_base=base,
            license_spdx="MIT",
            license_path="LICENSE",
            benchmark_basis="该仓库是公开产品源码，不是已有基准题库。",
            _fetch_remote_for_test=remote,
        )
        return target, evidence, record

    def test_test_double_preserves_commits_but_is_not_production_eligible(self):
        remote, base, fix, license_content = self.make_linear_remote()
        target, evidence, record = self.import_linear(remote, base, fix)

        base_tree = self.git(target, "rev-parse", f"{base}^{{tree}}")
        fix_tree = self.git(target, "rev-parse", f"{fix}^{{tree}}")
        expected_upstream = {
            "repository": "https://github.com/example/project",
            "base_commit": base,
            "fix_commit": fix,
            "fix_parent": base,
            "base_tree": base_tree,
            "fix_tree": fix_tree,
        }
        self.assertEqual(2, record["schema_version"])
        self.assertEqual("git-fetch-test-double", record["import_method"])
        self.assertIs(record["production_eligible"], False)
        self.assertEqual(expected_upstream, record["upstream"])
        self.assertEqual(base, self.git(target, "rev-parse", "refs/go-data-factory/base"))
        self.assertEqual(fix, self.git(target, "rev-parse", "refs/go-data-factory/fix"))
        self.assertEqual(fix, self.git(target, "rev-parse", "HEAD"))
        self.assertEqual(
            "https://github.com/example/project",
            self.git(target, "remote", "get-url", "origin"),
        )
        self.assertEqual(
            {
                "path": "LICENSE",
                "sha256": hashlib.sha256(license_content).hexdigest(),
            },
            record["license_review"]["base"],
        )
        self.assertEqual(record["license_review"]["base"], record["license_review"]["fix"])
        self.assertEqual(record, json.loads(evidence.read_text(encoding="utf-8")))
        self.assertNotIn("archives", record)
        self.assertNotIn("local_mirror", record)

        data = {
            "source": {
                "repo": str(target),
                "base_commit": base,
                "fix_commit": fix,
                "upstream_repo": record["upstream"]["repository"],
                "upstream_base_commit": base,
                "upstream_fix_commit": fix,
                "license_spdx": "MIT",
                "license_confirmed": True,
                "not_from_benchmark": True,
                "source_import_evidence": str(evidence),
                "source_import_evidence_sha256": hashlib.sha256(evidence.read_bytes()).hexdigest(),
            },
            "runner": {"type": "docker", "network": "none"},
        }
        policy_errors = factory.automated_source_policy_errors(data)
        self.assertTrue(any("source-import v2" in error for error in policy_errors))
        self.assertTrue(any("production_eligible" in error for error in policy_errors))

    def test_upstream_base_is_optional_and_inferred_from_fix(self):
        remote, base, fix, _license = self.make_linear_remote()
        target = self.root / "inferred"
        evidence = self.root / "inferred.json"
        record = importer.import_repository(
            target=target,
            evidence=evidence,
            upstream_repo="https://github.com/example/project",
            upstream_fix=fix,
            upstream_base=None,
            license_spdx="MIT",
            license_path="LICENSE",
            benchmark_basis="该仓库不是基准数据集。",
            _fetch_remote_for_test=remote,
        )
        self.assertEqual(base, record["upstream"]["base_commit"])
        self.assertEqual(base, record["upstream"]["fix_parent"])

    def test_rejects_declared_base_that_is_not_fix_parent(self):
        remote, _base, fix, _license = self.make_linear_remote()
        target = self.root / "wrong-base"
        with self.assertRaisesRegex(RuntimeError, "唯一父提交不一致"):
            importer.import_repository(
                target=target,
                evidence=self.root / "wrong-base.json",
                upstream_repo="https://github.com/example/project",
                upstream_fix=fix,
                upstream_base="0" * 40,
                license_spdx="MIT",
                license_path="LICENSE",
                benchmark_basis="该仓库不是基准数据集。",
                _fetch_remote_for_test=remote,
            )
        self.assertFalse(target.exists())

    def test_rejects_merge_fix(self):
        remote, merge = self.make_merge_remote()
        target = self.root / "merge-import"
        with self.assertRaisesRegex(RuntimeError, "非 merge commit"):
            importer.import_repository(
                target=target,
                evidence=self.root / "merge.json",
                upstream_repo="https://github.com/example/project",
                upstream_fix=merge,
                upstream_base=None,
                license_spdx="MIT",
                license_path="LICENSE",
                benchmark_basis="该仓库不是基准数据集。",
                _fetch_remote_for_test=remote,
            )
        self.assertFalse(target.exists())

    def test_rejects_missing_license_in_either_commit(self):
        remote, base, fix, _license = self.make_linear_remote(with_license=False)
        with self.assertRaisesRegex(RuntimeError, "LICENSE"):
            self.import_linear(remote, base, fix)
        self.assertFalse((self.root / "imported").exists())
        self.assertFalse((self.root / "source-import.json").exists())

    def test_rejects_english_only_benchmark_basis_before_fetch(self):
        remote, base, fix, _license = self.make_linear_remote()
        with self.assertRaisesRegex(RuntimeError, "中文"):
            importer.import_repository(
                target=self.root / "english-basis",
                evidence=self.root / "english-basis.json",
                upstream_repo="https://github.com/example/project",
                upstream_fix=fix,
                upstream_base=base,
                license_spdx="MIT",
                license_path="LICENSE",
                benchmark_basis="This is not a benchmark.",
                _fetch_remote_for_test=remote,
            )

    def test_rejects_evidence_path_inside_imported_repository(self):
        remote, base, fix, _license = self.make_linear_remote()
        target = self.root / "repository-with-evidence"
        with self.assertRaisesRegex(RuntimeError, "仓库之外"):
            importer.import_repository(
                target=target,
                evidence=target / "source-import.json",
                upstream_repo="https://github.com/example/project",
                upstream_fix=fix,
                upstream_base=base,
                license_spdx="MIT",
                license_path="LICENSE",
                benchmark_basis="该仓库不是基准数据集。",
                _fetch_remote_for_test=remote,
            )
        self.assertFalse(target.exists())


if __name__ == "__main__":
    unittest.main()
