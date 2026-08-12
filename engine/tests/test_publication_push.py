from __future__ import annotations

import inspect
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock


sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import factory  # noqa: E402


@unittest.skipUnless(shutil.which("git"), "git is required")
class PublicationPushTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.original_state = factory.STATE
        self.original_runs = factory.RUNS
        factory.STATE = self.root / "state"
        factory.RUNS = self.root / "runs"
        self.data = {
            "sample_id": "bugfix_repo_001",
            "bug_id": "bug-repo-001",
            "task_type": "bugfix",
            "bug_category": "error",
            "source": {
                "repo": "source",
                "upstream_repo": "https://github.com/acme/repo",
                "base_commit": "1" * 40,
                "fix_commit": "2" * 40,
                "license_confirmed": True,
                "not_from_benchmark": True,
                "public_test_paths": [],
            },
            "go_version": {"toolchain": "1.22.12", "go_mod": "1.22", "gotooolchain": "local"},
            "reproduction": {
                "verify_cmds": ["go test ./... -count=1"],
                "unit_test_cmds": ["go test ./... -run '^TestUnit$' -count=1"],
                "integration_test_cmds": ["go test ./... -run '^TestIntegration$' -count=1"],
                "regression_cmds": ["go test ./... -count=1"],
                "repeat": 20,
                "expected": "deterministic",
            },
            "runner": {"type": "docker", "image": "golang:1.22.12", "network": "none"},
            "user_query": "请复现错误并完成范围最小的修复。",
            "gold_root_cause": {
                "file": "x.go",
                "symbol": "Run",
                "mechanism": "错误没有正确向上传递",
                "evidence": ["失败用例覆盖了错误返回路径"],
            },
            "success_criteria": ["目标测试通过", "相关回归测试通过"],
            "generator": {"model": "provider/model", "reasoning_effort": "high"},
        }
        self.run_dir = factory.RUNS / self.data["sample_id"] / "run-001"
        self.candidate = self.run_dir / "candidate"
        self.candidate.mkdir(parents=True)
        (self.candidate / "LICENSE").write_text("MIT License\n", encoding="utf-8")
        (self.candidate / "x.go").write_text("package repo\n", encoding="utf-8")
        (self.candidate / ".git").mkdir()
        (self.candidate / ".git" / "config").write_text("internal history\n", encoding="utf-8")
        state = factory.sample_state(self.data)
        baseline = state / "baseline"
        baseline.mkdir(parents=True)
        (baseline / "LICENSE").write_text("MIT License\n", encoding="utf-8")
        (baseline / "x.go").write_text("package repo\n", encoding="utf-8")
        protected = state / "protected"
        protected.mkdir()
        base_tree = "3" * 40
        fix_tree = "4" * 40
        mode_record = protected / "source-file-modes.json"
        factory.write_json(mode_record, {
            "schema_version": 2,
            "base_tree": base_tree,
            "fix_tree": fix_tree,
            "baseline": {"LICENSE": "100644", "x.go": "100644"},
            "oracle": {"LICENSE": "100644", "x.go": "100644"},
            "new_implementation_file_default": "100644",
        })
        upstream_attestation = protected / "upstream-attestation.json"
        factory.write_json(upstream_attestation, {
            "schema_version": 1,
            "production_eligible": True,
            "trees_match": True,
            "base_tree": base_tree,
            "fix_tree": fix_tree,
        })
        factory.write_json(protected / "test-provenance.json", {
            "schema_version": 1,
            "base_commit": self.data["source"]["base_commit"],
            "fix_commit": self.data["source"]["fix_commit"],
            "public_test_paths": [],
            "actual_changed_go_test_paths": [],
            "public_test_paths_complete": True,
            "tests": [],
            "factory_authored_tests": False,
        })
        factory.write_json(state / "prepared.json", {
            "public_test_paths": [],
            "public_test_patch_sha256": None,
            "source_provenance": {
                "base_tree": base_tree,
                "fix_tree": fix_tree,
                "source_file_modes": "protected/source-file-modes.json",
                "source_file_modes_sha256": factory.sha256_file(mode_record),
                "upstream_attestation": "protected/upstream-attestation.json",
                "upstream_attestation_sha256": factory.sha256_file(upstream_attestation),
                "test_provenance": "protected/test-provenance.json",
                "test_provenance_sha256": factory.sha256_file(protected / "test-provenance.json"),
                "public_test_patch": None,
                "public_test_patch_sha256": None,
            },
        })
        factory.write_json(self.run_dir / "run.json", {
            "candidate_workspace": str(self.candidate),
            "candidate_manifest_sha256": factory.tree_file_manifest_sha256(self.candidate),
            "patch_reconstructs_workspace": True,
        })
        factory.write_json(self.run_dir / "gate.json", {"decision": "accepted"})
        factory.write_json(self.run_dir / "submission-audit.json", {"hard_pass": True})
        factory.write_json(self.run_dir / "controller-review-validation.json", {
            "derived_trajectory_quality": "high",
            "accepted_by_controller": True,
            "structurally_valid": True,
            "errors": [],
        })
        factory.write_json(self.run_dir / "verify.json", {"schema_version": 2})
        self.home = self.root / "home"
        self.home.mkdir()
        (self.home / ".gitconfig").write_text(
            "[user]\n\tname = Release Maintainer\n\temail = maintainer@example.com\n",
            encoding="utf-8",
        )
        self.git_env = {
            key: value for key, value in os.environ.items()
            if key.upper() in {
                "PATH", "SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT", "TEMP", "TMP",
                "USERPROFILE", "HOMEDRIVE", "HOMEPATH", "APPDATA", "LOCALAPPDATA",
            }
        }
        self.git_env["HOME"] = str(self.home)
        self.remote = self.root / "remote.git"
        subprocess.run(
            ["git", "init", "--bare", "--quiet", str(self.remote)],
            check=True,
            env=factory.publication_git_environment(self.git_env),
        )
        self.patches = (
            mock.patch.object(factory, "require_valid"),
            mock.patch.object(factory, "require_automated_source_policy"),
            mock.patch.object(factory, "audit_submission_artifacts", return_value={"hard_pass": True}),
            mock.patch.object(
                factory,
                "hard_gate",
                return_value={"decision": "accepted", "checks": {"all": True}},
            ),
        )
        for patcher in self.patches:
            patcher.start()

    def tearDown(self) -> None:
        for patcher in reversed(self.patches):
            patcher.stop()
        factory.STATE = self.original_state
        factory.RUNS = self.original_runs
        self.temp.cleanup()

    def push(self, **kwargs):
        if factory.publication_job(self.data["sample_id"], self.run_dir.name) is None:
            factory.prepare_github_publication(self.data, self.run_dir)
        return factory.push_github_publication(
            self.data,
            self.run_dir,
            _remote_for_test=str(self.remote),
            _environment_for_test=self.git_env,
            **kwargs,
        )

    def test_push_requires_separate_prepare_receipt(self) -> None:
        with self.assertRaisesRegex(factory.FactoryError, "publication-prepare"):
            factory.push_github_publication(
                self.data,
                self.run_dir,
                _remote_for_test=str(self.remote),
                _environment_for_test=self.git_env,
            )
        self.assertIsNone(factory.publication_job(self.data["sample_id"], self.run_dir.name))

    def seed_commit(self, branch: str | None = None) -> str:
        work = Path(tempfile.mkdtemp(prefix="seed-", dir=self.root))
        environment = factory.publication_git_environment(self.git_env)
        factory.checked_publication_git(work, ["init", "--quiet"], environment)
        (work / "seed.txt").write_text("seed\n", encoding="utf-8")
        factory.checked_publication_git(work, ["add", "seed.txt"], environment)
        factory.checked_publication_git(
            work, ["-c", "commit.gpgsign=false", "commit", "--quiet", "-m", "Seed state"], environment
        )
        commit = factory.checked_publication_git(work, ["rev-parse", "HEAD"], environment).strip()
        target = branch or "seed-object"
        factory.checked_publication_git(
            work,
            ["push", "--quiet", str(self.remote), f"HEAD:refs/heads/{target}"],
            environment,
        )
        return commit

    def test_success_creates_one_orphan_commit_and_verified_receipt(self) -> None:
        receipt = self.push()
        self.assertEqual("published", receipt["decision"])
        self.assertEqual("bugfix_repo_001", receipt["branch"])
        self.assertEqual(0, receipt["commit_parent_count"])
        self.assertTrue(receipt["remote_scan_hard_pass"])
        self.assertEqual(receipt, factory.publication_push_receipt_valid(self.data, self.run_dir))
        environment = factory.publication_git_environment(self.git_env)
        remote_commit = factory.checked_publication_git(
            self.remote, ["rev-parse", "refs/heads/bugfix_repo_001"], environment
        ).strip()
        self.assertEqual(receipt["commit_sha"], remote_commit)
        self.assertEqual(
            "Implement task fix",
            factory.checked_publication_git(self.remote, ["show", "-s", "--format=%B", remote_commit], environment).strip(),
        )
        self.assertEqual(
            ["LICENSE", "x.go"],
            sorted(
                factory.checked_publication_git(
                    self.remote, ["ls-tree", "-r", "--name-only", remote_commit], environment
                ).splitlines()
            ),
        )
        tree_entries = factory.checked_publication_git(
            self.remote, ["ls-tree", "-r", remote_commit], environment
        ).splitlines()
        self.assertEqual(["100644", "100644"], [line.split(" ", 1)[0] for line in tree_entries])

    def test_attested_mode_record_drift_is_rejected_before_commit(self) -> None:
        mode_record = factory.sample_state(self.data) / "protected" / "source-file-modes.json"
        record = factory.load_json(mode_record)
        record["baseline"]["x.go"] = "100755"
        factory.write_json(mode_record, record)
        with self.assertRaisesRegex(factory.FactoryError, "文件模式清单缺失或发生漂移"):
            self.push()
        self.assertIsNone(factory.publication_job(self.data["sample_id"], self.run_dir.name))

    def test_existing_branch_is_terminally_blocked(self) -> None:
        self.seed_commit("bugfix_repo_001")
        with self.assertRaisesRegex(factory.FactoryError, "分支已存在"):
            self.push()
        self.assertEqual(
            "awaiting-publish-configuration",
            factory.publication_job(self.data["sample_id"], self.run_dir.name)["status"],
        )

    def test_empty_branch_lease_rejects_race(self) -> None:
        def create_branch(_remote, branch, _environment):
            self.seed_commit(branch)

        with self.assertRaises(factory.FactoryError):
            self.push(_before_push_for_test=create_branch)
        self.assertEqual(
            "publication-blocked",
            factory.publication_job(self.data["sample_id"], self.run_dir.name)["status"],
        )

    def test_missing_existing_identity_does_not_change_prepared_job(self) -> None:
        empty_home = self.root / "empty-home"
        empty_home.mkdir()
        environment = dict(self.git_env)
        environment["HOME"] = str(empty_home)
        factory.prepare_github_publication(self.data, self.run_dir)
        with self.assertRaises(factory.FactoryError):
            factory.push_github_publication(
                self.data,
                self.run_dir,
                _remote_for_test=str(self.remote),
                _environment_for_test=environment,
            )
        self.assertEqual(
            "awaiting-publish-configuration",
            factory.publication_job(self.data["sample_id"], self.run_dir.name)["status"],
        )

    def test_unreachable_remote_does_not_change_prepared_job(self) -> None:
        factory.prepare_github_publication(self.data, self.run_dir)
        missing = self.root / "missing-remote.git"
        with self.assertRaises(factory.FactoryError):
            factory.push_github_publication(
                self.data,
                self.run_dir,
                _remote_for_test=str(missing),
                _environment_for_test=self.git_env,
            )
        self.assertEqual(
            "awaiting-publish-configuration",
            factory.publication_job(self.data["sample_id"], self.run_dir.name)["status"],
        )

    def test_publication_push_lock_rejects_local_concurrent_caller_without_mutation(self) -> None:
        factory.prepare_github_publication(self.data, self.run_dir)
        lock = factory.acquire_publication_push_lock(self.data["sample_id"], self.run_dir.name)
        try:
            with self.assertRaisesRegex(factory.FactoryError, "另一进程"):
                self.push()
            self.assertEqual(
                "awaiting-publish-configuration",
                factory.publication_job(self.data["sample_id"], self.run_dir.name)["status"],
            )
        finally:
            factory.release_publication_push_lock(
                lock, self.data["sample_id"], self.run_dir.name
            )

    def test_trace_commit_message_and_source_blob_are_rejected(self) -> None:
        with self.subTest("commit-message"):
            self.data["publication"] = {"public_commit_message": "Generated by ChatGPT"}
            with self.assertRaisesRegex(factory.FactoryError, "commit message"):
                self.push()
            self.assertEqual(
                "awaiting-publish-configuration",
                factory.publication_job(self.data["sample_id"], self.run_dir.name)["status"],
            )

        # A separate sample proves source bytes are scanned before any Git repository is created.
        self.tearDown()
        self.setUp()
        (self.candidate / "x.go").write_text("// Generated by ChatGPT\npackage repo\n", encoding="utf-8")
        run = factory.load_json(self.run_dir / "run.json")
        run["candidate_manifest_sha256"] = factory.tree_file_manifest_sha256(self.candidate)
        run["changed_paths"] = ["x.go"]
        factory.write_json(self.run_dir / "run.json", run)
        with self.assertRaisesRegex(factory.FactoryError, "扫描未通过"):
            self.push()
        self.assertIsNone(factory.publication_job(self.data["sample_id"], self.run_dir.name))

    def test_postpush_remote_ref_mismatch_is_blocked(self) -> None:
        other = self.seed_commit()

        def replace_ref(_remote, branch, environment):
            factory.checked_publication_git(
                self.remote, ["update-ref", f"refs/heads/{branch}", other], environment
            )

        with self.assertRaisesRegex(factory.FactoryError, "远端 ref"):
            self.push(_after_push_for_test=replace_ref)
        self.assertEqual(
            "publication-blocked",
            factory.publication_job(self.data["sample_id"], self.run_dir.name)["status"],
        )

    def test_wrong_configured_remote_is_rejected(self) -> None:
        with mock.patch.object(
            factory,
            "load_defaults",
            return_value={"publication": {"remote": "git@github.com:elsewhere/repo.git"}},
        ):
            with self.assertRaisesRegex(factory.FactoryError, "严格等于"):
                self.push()
        self.assertEqual(
            "awaiting-publish-configuration",
            factory.publication_job(self.data["sample_id"], self.run_dir.name)["status"],
        )

    def test_old_accepted_run_is_rejected_when_a_newer_run_exists(self) -> None:
        (factory.RUNS / self.data["sample_id"] / "run-002").mkdir()
        with self.assertRaisesRegex(factory.FactoryError, "最新"):
            self.push()
        self.assertIsNone(factory.publication_job(self.data["sample_id"], self.run_dir.name))

    def test_export_requires_a_current_published_receipt(self) -> None:
        with mock.patch.object(
            factory,
            "publication_push_receipt_valid",
            side_effect=factory.FactoryError("尚未 published"),
        ) as check:
            with self.assertRaisesRegex(factory.FactoryError, "尚未 published"):
                factory.export_sample(self.data, promote=True)
        check.assert_called_once_with(self.data, self.run_dir)

    def test_full_pipeline_stops_at_explicit_publication_boundary(self) -> None:
        source = inspect.getsource(factory.full_pipeline)
        self.assertIn('workflow_state = "awaiting_publication"', source)
        self.assertIn('workflow_state = "awaiting_export"', source)
        accepted_block = source.split('if gate_result["decision"] == "accepted":', 1)[1]
        self.assertNotIn('record_pipeline_stage(operation_path, operation, "export"', accepted_block)
        self.assertIn('"publication-prepare", "publication-push", "export"', accepted_block)
        self.assertIn('workflow_state == "accepted"', accepted_block)


if __name__ == "__main__":
    unittest.main()
