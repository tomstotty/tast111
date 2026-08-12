from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path


sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import factory  # noqa: E402


def manifest_without_git(root: Path) -> dict[str, str]:
    return {
        path: value
        for path, value in factory.tree_file_manifest(root).items()
        if path != ".git" and not path.startswith(".git/")
    }


def go_test_manifest(root: Path) -> dict[str, str]:
    return {
        path: value
        for path, value in manifest_without_git(root).items()
        if path.endswith("_test.go")
    }


class CronDTestVisibilityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        manifest_path = factory.ROOT / "samples" / "bugfix_cron_001" / "manifest.json"
        if not manifest_path.is_file():
            raise unittest.SkipTest(
                "production cron sample is intentionally excluded from the deployable Harness package"
            )
        cls.data = factory.load_json(manifest_path)
        cls.state = factory.sample_state(cls.data)
        cls.baseline = cls.state / "baseline"
        if not cls.baseline.is_dir():
            raise unittest.SkipTest("cron frozen baseline is unavailable")

    def make_workspace(self, root: Path) -> Path:
        workspace = root / "workspace"
        factory.copy_opaque_agent_workspace(self.data, self.baseline, workspace)
        return workspace

    def frozen_test_bundle(self) -> dict:
        """Adapt the pre-policy-v3 cron fixture without changing its evidence."""
        provenance_path = self.state / "protected" / "test-provenance.json"
        patch_path = self.state / "protected" / "public-tests.patch"
        provenance = factory.load_json(provenance_path)
        d_contract = factory.withheld_test_contract(self.data, self.baseline)
        public = {
            item["path"]: item
            for item in provenance["tests"]
            if item["path"] in self.data["source"]["public_test_paths"]
        }
        bundle = {
            "schema_version": 1,
            "base_commit": self.data["source"]["base_commit"],
            "fix_commit": self.data["source"]["fix_commit"],
            "public_test_paths": self.data["source"]["public_test_paths"],
            "source_base_blob_sha256": {
                path: public[path]["base_blob_sha256"] for path in public
            },
            "expected_base_blob_sha256": d_contract["public_test_base_blob_sha256"],
            "expected_fix_blob_sha256": {
                path: public[path]["fix_blob_sha256"] for path in public
            },
            "public_test_patch_sha256": factory.sha256_file(patch_path),
            "test_provenance_sha256": factory.sha256_file(provenance_path),
            "withheld_test_contract_sha256": d_contract["contract_sha256"],
        }
        return {
            **bundle,
            "patch_path": patch_path,
            "bundle_sha256": factory.manifest_fingerprint(bundle),
        }

    def test_cli_workspace_is_exact_d_without_git_and_keeps_every_d_test(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            workspace = self.make_workspace(Path(temp))

            self.assertFalse((workspace / ".git").exists())
            self.assertEqual(
                manifest_without_git(self.baseline),
                factory.tree_file_manifest(workspace),
            )
            self.assertEqual(
                {
                    "constantdelay_test.go",
                    "cron_test.go",
                    "option_test.go",
                    "parser_test.go",
                    "spec_test.go",
                },
                set(go_test_manifest(workspace)),
            )

    def test_c_modified_test_files_expose_only_their_exact_d_versions(self) -> None:
        provenance = factory.load_json(
            self.state / "protected" / "test-provenance.json"
        )
        changed_existing = {
            item["path"]: item
            for item in provenance["tests"]
            if item["path"] in self.data["source"]["public_test_paths"]
            and item["base_blob_sha256"] is not None
            and item["base_blob_sha256"] != item["fix_blob_sha256"]
        }
        self.assertEqual({"parser_test.go", "spec_test.go"}, set(changed_existing))

        with tempfile.TemporaryDirectory() as temp:
            workspace = self.make_workspace(Path(temp))
            for relative, item in changed_existing.items():
                visible_digest = factory.sha256_file(workspace / relative)
                self.assertEqual(item["base_blob_sha256"], visible_digest)
                self.assertNotEqual(item["fix_blob_sha256"], visible_digest)

    def test_visible_test_manifest_fails_closed_on_extra_missing_or_drift(self) -> None:
        for mutation in ("extra", "missing", "drift"):
            with self.subTest(mutation=mutation), tempfile.TemporaryDirectory() as temp:
                workspace = self.make_workspace(Path(temp))
                if mutation == "extra":
                    (workspace / "controller_added_test.go").write_text(
                        "package cron\n", encoding="utf-8"
                    )
                elif mutation == "missing":
                    (workspace / "constantdelay_test.go").unlink()
                else:
                    path = workspace / "cron_test.go"
                    path.write_text(
                        path.read_text(encoding="utf-8") + "\n// drift\n",
                        encoding="utf-8",
                    )
                with self.assertRaises(factory.FactoryError):
                    factory.require_opaque_agent_workspace(
                        self.data, self.baseline, workspace
                    )

    def test_collect_and_diff_restore_full_d_tests_unchanged(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            workspace = self.make_workspace(root)
            diff_repo = root / "diff-repo"
            parser = workspace / "parser.go"
            parser.write_text(
                parser.read_text(encoding="utf-8") + "\n", encoding="utf-8"
            )
            collected = factory.require_collected_workspace_contract(
                self.data,
                self.baseline,
                workspace,
                factory.withheld_test_contract(self.data, self.baseline),
            )
            self.assertEqual(["parser.go"], collected["changed_paths"])

            factory.materialize_controller_diff_repo(
                self.data, self.baseline, workspace, diff_repo
            )
            self.assertEqual(go_test_manifest(self.baseline), go_test_manifest(diff_repo))
            status = factory.run_process(
                [
                    "git", "-c", "core.fileMode=false", "diff",
                    "--name-only", "HEAD", "--",
                ],
                cwd=diff_repo,
                timeout=30,
            )
            self.assertEqual(0, status["returncode"])
            self.assertEqual(["parser.go"], status["stdout"].splitlines())

    def test_controller_injects_c_tests_only_after_candidate_collection(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            workspace = self.make_workspace(root)
            candidate = root / "candidate"
            parser = workspace / "parser.go"
            parser.write_text(
                parser.read_text(encoding="utf-8") + "\n", encoding="utf-8"
            )
            factory.materialize_controller_diff_repo(
                self.data, self.baseline, workspace, candidate
            )

            before = go_test_manifest(candidate)
            self.assertEqual(go_test_manifest(self.baseline), before)
            factory.inject_protected_test_patch(
                candidate, self.frozen_test_bundle()
            )

            provenance = factory.load_json(
                self.state / "protected" / "test-provenance.json"
            )
            expected_c = {
                item["path"]: item["fix_blob_sha256"]
                for item in provenance["tests"]
                if item["path"] in self.data["source"]["public_test_paths"]
            }
            for relative, digest in expected_c.items():
                self.assertEqual(digest, factory.sha256_file(candidate / relative))
                self.assertNotEqual(before[relative].removeprefix("file:"), digest)


class SyntheticCOnlyTestVisibilityTests(unittest.TestCase):
    def test_c_new_test_file_is_absent_while_all_d_tests_remain_visible(self) -> None:
        data = {
            "source": {
                "public_test_paths": [
                    "pkg/existing_test.go",
                    "pkg/fix_regression_test.go",
                ]
            }
        }
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            baseline = root / "baseline"
            workspace = root / "workspace"
            (baseline / "pkg").mkdir(parents=True)
            (baseline / "pkg" / "source.go").write_text(
                "package pkg\n", encoding="utf-8"
            )
            d_test = baseline / "pkg" / "existing_test.go"
            d_test.write_text(
                "package pkg\n\nfunc TestExisting() {}\n", encoding="utf-8"
            )

            factory.copy_opaque_agent_workspace(data, baseline, workspace)

            self.assertEqual(
                factory.sha256_file(d_test),
                factory.sha256_file(workspace / "pkg" / "existing_test.go"),
            )
            self.assertFalse((workspace / "pkg" / "fix_regression_test.go").exists())
            self.assertEqual(
                {"pkg/existing_test.go"}, set(go_test_manifest(workspace))
            )

    def test_non_test_controller_and_gold_paths_are_never_copied(self) -> None:
        data = {"source": {"public_test_paths": []}}
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            baseline = root / "baseline"
            workspace = root / "workspace"
            baseline.mkdir()
            (baseline / "source.go").write_text("package sample\n", encoding="utf-8")
            (baseline / "source_test.go").write_text(
                "package sample\n", encoding="utf-8"
            )
            # A real frozen D may contain .git for controller-side provenance.
            (baseline / ".git").mkdir()
            (baseline / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
            (root / "controller").mkdir()
            (root / "controller" / "private.json").write_text("{}\n", encoding="utf-8")
            (root / "gold").mkdir()
            (root / "gold" / "answer.patch").write_text("secret\n", encoding="utf-8")

            factory.copy_opaque_agent_workspace(data, baseline, workspace)

            self.assertFalse((workspace / ".git").exists())
            self.assertFalse((workspace / "controller").exists())
            self.assertFalse((workspace / "gold").exists())
            self.assertTrue((workspace / "source_test.go").is_file())


if __name__ == "__main__":
    unittest.main()
