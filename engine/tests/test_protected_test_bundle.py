from __future__ import annotations

import copy
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock


sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import factory  # noqa: E402


class ProtectedTestBundleGateTests(unittest.TestCase):
    """The controller must bind the complete C test delta before running suites."""

    MODIFIED_TEST = "existing_test.go"
    NEW_TEST = "new_regression_test.go"

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.original_state = factory.STATE
        self.original_runs = factory.RUNS
        factory.STATE = self.root / "state"
        factory.RUNS = self.root / "runs"
        self.repo, self.base, self.fix = self.make_repository()
        self.data = self.make_manifest()

    def tearDown(self) -> None:
        factory.STATE = self.original_state
        factory.RUNS = self.original_runs
        self.temp.cleanup()

    @staticmethod
    def git(repository: Path, *arguments: str) -> str:
        result = subprocess.run(
            ["git", "-C", str(repository), *arguments],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )
        if result.returncode != 0:
            raise AssertionError(result.stderr.decode("utf-8", "replace"))
        return result.stdout.decode("utf-8", "replace").strip()

    @staticmethod
    def write_lf(path: Path, value: str) -> None:
        path.write_bytes(value.encode("utf-8"))

    def make_repository(self) -> tuple[Path, str, str]:
        repository = self.root / "repository"
        repository.mkdir()
        self.git(repository, "init", "--quiet")
        self.git(repository, "config", "user.name", "Test")
        self.git(repository, "config", "user.email", "test@example.invalid")
        self.git(repository, "config", "core.autocrlf", "false")
        self.git(repository, "config", "core.fileMode", "false")
        self.write_lf(
            repository / "go.mod", "module example.test/protected\n\ngo 1.22\n"
        )
        self.write_lf(
            repository / "value.go", "package protected\n\nfunc Value() int { return 1 }\n"
        )
        self.write_lf(
            repository / self.MODIFIED_TEST,
            "package protected\n\n"
            "import \"testing\"\n\n"
            "func TestExisting(t *testing.T) {\n"
            "\tif Value() != 1 { t.Fatal(Value()) }\n"
            "}\n",
        )
        self.write_lf(
            repository / "native_test.go",
            "package protected\n\nfunc TestNativeContract() {}\n",
        )
        self.git(repository, "add", "-A")
        self.git(repository, "commit", "--quiet", "-m", "base")
        base = self.git(repository, "rev-parse", "HEAD")

        self.write_lf(
            repository / "value.go", "package protected\n\nfunc Value() int { return 2 }\n"
        )
        self.write_lf(
            repository / self.MODIFIED_TEST,
            "package protected\n\n"
            "import \"testing\"\n\n"
            "func TestExisting(t *testing.T) {\n"
            "\tif Value() != 2 { t.Fatal(Value()) }\n"
            "}\n",
        )
        self.write_lf(
            repository / self.NEW_TEST,
            "package protected\n\n"
            "import \"testing\"\n\n"
            "func TestRegression(t *testing.T) {\n"
            "\tif Value() != 2 { t.Fatal(Value()) }\n"
            "}\n",
        )
        self.git(repository, "add", "-A")
        self.git(repository, "commit", "--quiet", "-m", "fix")
        fix = self.git(repository, "rev-parse", "HEAD")
        return repository, base, fix

    def make_manifest(self) -> dict:
        evidence = self.root / "source-import.json"
        factory.write_json(evidence, {"schema_version": 2, "production_eligible": True})
        return {
            "sample_id": "go-protected-bundle-001",
            "bug_id": "bug-protected-bundle-001",
            "task_type": "bugfix",
            "bug_category": "other",
            "source": {
                "repo": str(self.repo),
                "upstream_repo": "https://github.com/example/protected",
                "base_commit": self.base,
                "fix_commit": self.fix,
                "upstream_base_commit": self.base,
                "upstream_fix_commit": self.fix,
                "source_import_evidence": str(evidence),
                "source_import_evidence_sha256": factory.sha256_file(evidence),
                "public_test_paths": [self.MODIFIED_TEST, self.NEW_TEST],
                "license_confirmed": True,
                "not_from_benchmark": True,
            },
            "go_version": {
                "toolchain": "1.22.12",
                "go_mod": "1.22",
                "gotooolchain": "local",
            },
            "reproduction": {
                "verify_cmds": ["go test ./... -count=1"],
                "unit_test_cmds": ["go test ./... -run '^TestExisting$' -count=1"],
                "integration_test_cmds": ["go test ./... -run '^TestRegression$' -count=1"],
                "regression_cmds": ["go test ./... -count=1"],
                "repeat": 20,
                "expected": "deterministic",
            },
            "runner": {
                "type": "docker",
                "image": "golang:1.22.12",
                "network": "none",
            },
            "user_query": "计算结果不符合项目约定，请排查并修好。",
            "gold_root_cause": {
                "file": "value.go",
                "symbol": "Value",
                "mechanism": "返回结果与项目约定不一致",
                "evidence": ["修复提交同步调整实现和回归测试"],
            },
            "success_criteria": ["目标行为恢复正常", "原有测试继续通过"],
            "generator": {
                "model": "model_hub/glm-52-coding",
                "reasoning_effort": "high",
            },
        }

    def fake_upstream_attestation(self, data: dict, repository: Path) -> dict:
        return {
            "schema_version": 1,
            "attestation_type": "github-exact-fetch",
            "verification_method": "unauthenticated-git-fetch",
            "production_eligible": True,
            "attested_at": factory.utc_now(),
            "upstream_repo": data["source"]["upstream_repo"],
            "base_commit": self.base,
            "fix_commit": self.fix,
            "fix_parent": self.base,
            "base_tree": self.git(repository, "rev-parse", f"{self.base}^{{tree}}"),
            "fix_tree": self.git(repository, "rev-parse", f"{self.fix}^{{tree}}"),
            "local_base_tree": self.git(repository, "rev-parse", f"{self.base}^{{tree}}"),
            "local_fix_tree": self.git(repository, "rev-parse", f"{self.fix}^{{tree}}"),
            "trees_match": True,
            "preparation_sha256": factory.preparation_fingerprint(data),
            "source_import_evidence_sha256": data["source"]["source_import_evidence_sha256"],
            "fetch_policy": {
                "credentials_disabled": True,
                "no_tags": True,
                "depth": 2,
            },
        }

    def prepare(self, data: dict | None = None) -> dict:
        manifest = data or self.data
        with mock.patch.object(factory, "require_automated_source_policy"), mock.patch.object(
            factory,
            "fetch_github_upstream_attestation",
            side_effect=self.fake_upstream_attestation,
        ):
            return factory.prepare(manifest, force=False)

    def patch_bytes(self, target: str, *paths: str) -> bytes:
        result = subprocess.run(
            ["git", "-C", str(self.repo), "diff", "--binary", self.base, target, "--", *paths],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )
        if result.returncode != 0 or not result.stdout:
            raise AssertionError(result.stderr.decode("utf-8", "replace"))
        return result.stdout

    def replace_patch_and_rebind_recorded_sha(self, patch: bytes) -> Path:
        state = factory.sample_state(self.data)
        patch_path = state / "protected" / "public-tests.patch"
        patch_path.write_bytes(patch)
        prepared_path = state / "prepared.json"
        prepared = factory.load_json(prepared_path)
        digest = factory.sha256_file(patch_path)
        prepared["public_test_patch_sha256"] = digest
        prepared["source_provenance"]["public_test_patch_sha256"] = digest
        factory.write_json(prepared_path, prepared)
        return patch_path

    def assert_calibrate_rejects_before_test_command(self) -> None:
        with mock.patch.object(factory, "run_suite") as suite:
            with self.assertRaises(factory.FactoryError):
                factory.calibrate(self.data, allow_host_exec=False)
        suite.assert_not_called()

    @staticmethod
    def attested_attempts(
        repeat: int,
        *,
        passed: bool,
        contract: dict,
        mode: str,
    ) -> list[dict]:
        return [
            {
                "iteration": index + 1,
                "passed": passed,
                "commands_passed": passed,
                "source_unchanged": True,
                "docker_isolation_enforced": True,
                "source_hash": "a" * 64,
                "before_hash": "a" * 64,
                "after_hash": "a" * 64,
                "protected_tests_injected": mode == "inject",
                "protected_test_mode": mode,
                "protected_test_patch_sha256": contract["public_test_patch_sha256"],
                "public_test_bundle_sha256": contract["bundle_sha256"],
                "injected_public_test_paths": contract["public_test_paths"],
                "injected_path_set_exact": True,
                "injected_fix_blobs_exact": True,
                "commands": [{"returncode": 0 if passed else 1}],
            }
            for index in range(repeat)
        ]

    def make_verify_run(self) -> Path:
        state = factory.sample_state(self.data)
        baseline = state / "baseline"
        run_dir = factory.RUNS / self.data["sample_id"] / "run-001"
        candidate = run_dir / "candidate"
        candidate.parent.mkdir(parents=True)
        shutil.copytree(baseline, candidate, ignore=shutil.ignore_patterns(".git"))
        contract = factory.withheld_test_contract(self.data, baseline)
        factory.write_json(run_dir / "withheld-tests.json", contract)
        candidate_manifest = factory.tree_file_manifest(candidate)
        visible_manifest = {
            path: value
            for path, value in candidate_manifest.items()
            if path not in set(contract["withheld_paths"])
        }
        factory.write_json(
            run_dir / "run.json",
            {
                "after_hash": factory.tree_hash(candidate),
                "candidate_workspace": str(candidate),
                "patch_reconstructs_workspace": True,
                "candidate_manifest_sha256": factory.tree_file_manifest_sha256(candidate),
                "candidate_visible_manifest_sha256": factory.publication_manifest_sha256(
                    visible_manifest
                ),
                "withheld_test_contract_sha256": contract["contract_sha256"],
            },
        )
        return run_dir

    def test_prepare_rejects_any_omitted_c_test_change(self) -> None:
        for index, declared in enumerate(([self.MODIFIED_TEST], [self.NEW_TEST]), start=1):
            with self.subTest(declared=declared):
                data = copy.deepcopy(self.data)
                data["sample_id"] = f"go-protected-omission-{index:03d}"
                data["bug_id"] = f"bug-protected-omission-{index:03d}"
                data["source"]["public_test_paths"] = declared
                with self.assertRaises(factory.FactoryError):
                    self.prepare(data)

    def test_calibrate_rejects_patch_sha_drift_before_suite(self) -> None:
        self.prepare()
        patch = factory.sample_state(self.data) / "protected" / "public-tests.patch"
        patch.write_bytes(patch.read_bytes() + b"\n")
        with mock.patch.object(factory, "run_fresh_suite") as fresh:
            with self.assertRaises(factory.FactoryError):
                factory.calibrate(self.data, allow_host_exec=False)
        fresh.assert_not_called()

    def test_verify_rejects_patch_sha_drift_before_suite(self) -> None:
        self.prepare()
        self.make_verify_run()
        patch = factory.sample_state(self.data) / "protected" / "public-tests.patch"
        patch.write_bytes(patch.read_bytes() + b"\n")
        with mock.patch.object(factory, "run_fresh_suite") as fresh:
            with self.assertRaises(factory.FactoryError):
                factory.verify_run(self.data, allow_host_exec=False)
        fresh.assert_not_called()

    def test_calibrate_rejects_patch_missing_a_declared_path_before_suite(self) -> None:
        self.prepare()
        self.replace_patch_and_rebind_recorded_sha(
            self.patch_bytes(self.fix, self.MODIFIED_TEST)
        )
        self.assert_calibrate_rejects_before_test_command()

    def test_calibrate_rejects_patch_with_an_extra_path_before_suite(self) -> None:
        self.prepare()
        rogue = "rogue_test.go"
        self.write_lf(
            self.repo / rogue, "package protected\n\nfunc TestRogue() {}\n"
        )
        self.git(self.repo, "add", rogue)
        self.git(self.repo, "commit", "--quiet", "-m", "rogue test")
        forged = self.git(self.repo, "rev-parse", "HEAD")
        self.replace_patch_and_rebind_recorded_sha(
            self.patch_bytes(forged, self.MODIFIED_TEST, self.NEW_TEST, rogue)
        )
        self.assert_calibrate_rejects_before_test_command()

    def test_calibrate_rejects_wrong_c_blobs_before_suite(self) -> None:
        self.prepare()
        self.write_lf(
            self.repo / self.MODIFIED_TEST,
            "package protected\n\nfunc TestExisting() {}\n",
        )
        self.write_lf(
            self.repo / self.NEW_TEST,
            "package protected\n\nfunc TestRegression() {}\n",
        )
        self.git(self.repo, "add", self.MODIFIED_TEST, self.NEW_TEST)
        self.git(self.repo, "commit", "--quiet", "-m", "wrong test blobs")
        forged = self.git(self.repo, "rev-parse", "HEAD")
        self.replace_patch_and_rebind_recorded_sha(
            self.patch_bytes(forged, self.MODIFIED_TEST, self.NEW_TEST)
        )
        self.assert_calibrate_rejects_before_test_command()

    def test_canonical_patch_injects_modified_and_new_c_tests_only_in_copy(self) -> None:
        self.prepare()
        state = factory.sample_state(self.data)
        baseline = state / "baseline"
        contract = factory.protected_public_test_contract(self.data)
        observed: list[tuple[str, str]] = []

        def inspect(_commands, workspace, _runner, *, allow_host_exec):
            self.assertFalse(allow_host_exec)
            observed.append(
                (
                    (workspace / self.MODIFIED_TEST).read_text(encoding="utf-8"),
                    (workspace / self.NEW_TEST).read_text(encoding="utf-8"),
                )
            )
            return [{
                "returncode": 0,
                "docker_isolation": {
                    "network_none": True,
                    "rootfs_read_only": True,
                    "workspace_read_only": True,
                    "capabilities_dropped": True,
                    "no_new_privileges": True,
                    "non_root_user": True,
                    "ephemeral_tmpfs": True,
                    "module_downloads_disabled": True,
                },
            }]

        with mock.patch.object(factory, "run_suite", side_effect=inspect):
            attempts = factory.run_fresh_suite(
                baseline,
                state / "scratch",
                "protected-tests",
                ["go test ./... -count=1"],
                1,
                self.data["runner"],
                allow_host_exec=False,
                protected_test_contract=contract,
                protected_test_mode="inject",
            )

        self.assertEqual(1, len(observed))
        self.assertIn("Value() != 2", observed[0][0])
        self.assertIn("Value() != 2", observed[0][1])
        self.assertIn("Value() != 1", (baseline / self.MODIFIED_TEST).read_text())
        self.assertFalse((baseline / self.NEW_TEST).exists())
        self.assertTrue(attempts[0]["protected_tests_injected"])

    def test_one_bad_attestation_among_twenty_makes_calibration_ineligible(self) -> None:
        self.prepare()
        contract = factory.protected_public_test_contract(self.data)
        mutations = {
            "bundle": ("public_test_bundle_sha256", "f" * 64),
            "patch": ("protected_test_patch_sha256", "e" * 64),
            "paths": (
                "injected_public_test_paths",
                list(reversed(contract["public_test_paths"])),
            ),
            "path_set": ("injected_path_set_exact", False),
            "fix_blobs": ("injected_fix_blobs_exact", False),
            "mode": ("protected_test_mode", "already_present"),
        }

        for label, (field, bad_value) in mutations.items():
            with self.subTest(label=label):
                def fresh(
                    _source,
                    _scratch,
                    suite_name,
                    _commands,
                    repeat,
                    _runner,
                    *,
                    allow_host_exec,
                    **_kwargs,
                ):
                    self.assertFalse(allow_host_exec)
                    mode = "inject" if suite_name == "base-target" else "already_present"
                    attempts = self.attested_attempts(
                        repeat,
                        passed=suite_name != "base-target",
                        contract=contract,
                        mode=mode,
                    )
                    if suite_name == "base-target":
                        attempts[9][field] = bad_value
                    return attempts

                with mock.patch.object(factory, "run_fresh_suite", side_effect=fresh):
                    calibration = factory.calibrate(self.data, allow_host_exec=False)
                self.assertFalse(calibration["calibration_c_test_delta_exact"])
                self.assertFalse(calibration["bugfix_eligible"])

    def test_oracle_suites_use_already_present_mode_with_the_same_bundle(self) -> None:
        self.prepare()
        contract = factory.protected_public_test_contract(self.data)
        calls: dict[str, tuple[object, object]] = {}

        def fresh(
            _source,
            _scratch,
            suite_name,
            _commands,
            repeat,
            _runner,
            *,
            allow_host_exec,
            **kwargs,
        ):
            self.assertFalse(allow_host_exec)
            calls[suite_name] = (
                kwargs.get("protected_test_contract"),
                kwargs.get("protected_test_mode"),
            )
            mode = "inject" if suite_name == "base-target" else "already_present"
            return self.attested_attempts(
                repeat,
                passed=suite_name != "base-target",
                contract=contract,
                mode=mode,
            )

        with mock.patch.object(factory, "run_fresh_suite", side_effect=fresh):
            calibration = factory.calibrate(self.data, allow_host_exec=False)

        self.assertTrue(calibration["bugfix_eligible"])
        self.assertEqual((contract, "inject"), calls["base-target"])
        for suite_name in (
            "oracle-target",
            "oracle-unit",
            "oracle-integration",
            "oracle-regression",
        ):
            with self.subTest(suite=suite_name):
                self.assertEqual((contract, "already_present"), calls[suite_name])

    def test_oracle_bundle_drift_makes_calibration_ineligible(self) -> None:
        self.prepare()
        contract = factory.protected_public_test_contract(self.data)

        def fresh(
            _source,
            _scratch,
            suite_name,
            _commands,
            repeat,
            _runner,
            *,
            allow_host_exec,
            **_kwargs,
        ):
            self.assertFalse(allow_host_exec)
            mode = "inject" if suite_name == "base-target" else "already_present"
            attempts = self.attested_attempts(
                repeat,
                passed=suite_name != "base-target",
                contract=contract,
                mode=mode,
            )
            if suite_name == "oracle-target":
                attempts[-1]["public_test_bundle_sha256"] = "d" * 64
            return attempts

        with mock.patch.object(factory, "run_fresh_suite", side_effect=fresh):
            calibration = factory.calibrate(self.data, allow_host_exec=False)
        self.assertFalse(calibration["calibration_c_test_delta_exact"])
        self.assertFalse(calibration["bugfix_eligible"])

    def test_verify_rejects_missing_or_drifted_unmodified_d_test(self) -> None:
        self.prepare()
        run_dir = self.make_verify_run()
        native_test = run_dir / "candidate" / "native_test.go"
        original = native_test.read_bytes()

        for mutation in ("missing", "drift"):
            with self.subTest(mutation=mutation):
                native_test.write_bytes(original)
                if mutation == "missing":
                    native_test.unlink()
                else:
                    native_test.write_bytes(original + b"\n// drift\n")
                with mock.patch.object(factory, "run_fresh_suite") as fresh:
                    with self.assertRaises(factory.FactoryError):
                        factory.verify_run(self.data, allow_host_exec=False)
                fresh.assert_not_called()


if __name__ == "__main__":
    unittest.main()
