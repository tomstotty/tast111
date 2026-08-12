import copy
import contextlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import factory  # noqa: E402
from tools import run_campaign  # noqa: E402


BASE_SHA = "1" * 40
FIX_SHA = "2" * 40


def valid_manifest(repo: str | None = None):
    repo = repo or str(factory.ROOT / "fixtures" / "source-repos" / "error-wrap")
    return {
        "sample_id": "go-test-001",
        "bug_id": "bug-test-001",
        "task_type": "bugfix",
        "bug_category": "error",
        "source": {
            "repo": repo,
            "base_commit": BASE_SHA,
            "fix_commit": FIX_SHA,
            "license_confirmed": True,
            "not_from_benchmark": True,
        },
        "go_version": {"toolchain": "1.22.12", "go_mod": "1.22", "gotooolchain": "local"},
        "reproduction": {
            "verify_cmds": ["go test ./... -count=1"],
            "unit_test_cmds": ["go test ./... -run '^TestUnit' -count=1"],
            "integration_test_cmds": ["go test ./... -run '^TestIntegration' -count=1"],
            "regression_cmds": ["go test ./... -count=1"],
            "repeat": 20,
            "expected": "deterministic",
        },
        "runner": {"type": "docker", "image": "golang:1.22.12", "network": "none"},
        "user_query": "项目当前有个功能异常，麻烦排查并修好。",
        "gold_root_cause": {
            "file": "x.go",
            "symbol": "Run",
            "mechanism": "错误链被截断",
            "evidence": ["修复提交改变了 Run 的行为"],
        },
        "success_criteria": ["目标测试通过", "回归通过"],
        "generator": {"model": "gpt-5.6-sol", "reasoning_effort": "high"},
    }


def write_empty_c_test_provenance(data: dict, state: Path, prepared: dict) -> None:
    """Bind an explicit empty C-test delta for lightweight contract tests."""
    protected = state / "protected"
    protected.mkdir(parents=True, exist_ok=True)
    provenance_path = protected / "test-provenance.json"
    factory.write_json(provenance_path, {
        "schema_version": 1,
        "base_commit": data["source"]["base_commit"],
        "fix_commit": data["source"]["fix_commit"],
        "public_test_paths": [],
        "actual_changed_go_test_paths": [],
        "public_test_paths_complete": True,
        "tests": [],
        "factory_authored_tests": False,
    })
    prepared.update({
        "manifest_sha256": factory.manifest_fingerprint(data),
        "preparation_sha256": factory.preparation_fingerprint(data),
        "prompt_sha256": factory.hashlib.sha256(
            data["user_query"].strip().encode("utf-8")
        ).hexdigest(),
        "public_test_paths": [],
        "public_test_patch_sha256": None,
        "source_provenance": {
            "test_provenance": "protected/test-provenance.json",
            "test_provenance_sha256": factory.sha256_file(provenance_path),
            "public_test_patch": None,
            "public_test_patch_sha256": None,
        },
    })
    factory.write_json(state / "manifest.json", data)
    factory.write_json(state / "prepared.json", prepared)


class ValidationTests(unittest.TestCase):
    def test_valid_manifest(self):
        self.assertEqual([], factory.validate_manifest(valid_manifest()))

    def test_manifest_rejects_nonfixed_docker_user(self):
        data = valid_manifest()
        data["runner"]["user"] = "1000:1000"
        errors = factory.validate_manifest(data)
        self.assertTrue(any("65534:65534" in error for error in errors), errors)

    def test_manifest_rejects_english_only_human_facing_text(self):
        data = valid_manifest()
        data["user_query"] = "Please reproduce and fix the failing behavior. 中"
        errors = factory.validate_manifest(data)
        self.assertIn("user_query 必须使用中文", errors)

    def test_diagnosis_requires_no_edit_language(self):
        data = valid_manifest()
        data["task_type"] = "diagnosis"
        data["user_query"] = "项目当前有个功能异常，麻烦帮我看看"
        errors = factory.validate_manifest(data)
        self.assertTrue(any("不要改代码" in error for error in errors))
        data["user_query"] = "项目当前有个功能异常，先不要改代码，只排查是什么导致的"
        self.assertEqual([], factory.validate_manifest(data))

    def test_all_task_categories_require_twenty_repeats(self):
        for task_type, category in (("bugfix", "error"), ("bugfix", "other"), ("diagnosis", "concurrency")):
            with self.subTest(task_type=task_type, category=category):
                data = valid_manifest()
                data["task_type"] = task_type
                data["bug_category"] = category
                data["reproduction"]["repeat"] = 19
                if task_type == "diagnosis":
                    data["user_query"] = "项目当前有个功能异常，先不要改代码，只排查是什么导致的"
                self.assertTrue(any("至少 20" in error for error in factory.validate_manifest(data)))

    def test_manifest_requires_separate_unit_and_integration_commands(self):
        for field in ("unit_test_cmds", "integration_test_cmds"):
            with self.subTest(field=field):
                data = valid_manifest()
                data["reproduction"][field] = []
                self.assertTrue(any(field in error for error in factory.validate_manifest(data)))

    def test_manifest_rejects_untrusted_test_command_shapes(self):
        cases = (
            ("go test ./...", "-count=1"),
            ("go test ./... -count=1 | head", "管道"),
            ("make test", "直接的 go test"),
        )
        for command, expected in cases:
            with self.subTest(command=command):
                data = valid_manifest()
                data["reproduction"]["verify_cmds"] = [command]
                errors = factory.validate_manifest(data)
                self.assertTrue(any(expected in error for error in errors), errors)

    def test_automated_source_policy_rejects_bundled_fixture_for_production(self):
        data = valid_manifest(str(factory.ROOT / "fixtures" / "source-repos" / "error-wrap"))
        errors = factory.automated_source_policy_errors(data)
        self.assertTrue(any("fixture" in error and "禁止" in error for error in errors))

    def test_automated_source_policy_rejects_unattested_external_repo(self):
        errors = factory.automated_source_policy_errors(valid_manifest("C:/unattested-repo"))
        self.assertTrue(any("公开 GitHub" in error for error in errors))
        self.assertTrue(any("source_import_evidence" in error for error in errors))

    def test_cross_host_path_identity_equates_windows_and_wsl_ntfs_paths(self):
        windows = r"C:\Users\Example\workspace\repo"
        wsl = "/mnt/c/Users/Example/workspace/repo"
        self.assertEqual(
            factory.cross_host_path_identity(windows),
            factory.cross_host_path_identity(wsl),
        )

    def test_cross_host_path_identity_keeps_distinct_paths_distinct(self):
        self.assertNotEqual(
            factory.cross_host_path_identity("C:/workspace/repo-a"),
            factory.cross_host_path_identity("/mnt/c/workspace/repo-b"),
        )

    def test_source_exclusion_policy_rejects_configured_repository_owner_and_commit(self):
        cases = (
            (
                "https://github.com/Go-Gorm/GORM",
                BASE_SHA,
                "明确排除列表",
            ),
            (
                "https://github.com/CharmBracelet/BubbleTea",
                BASE_SHA,
                "GitHub 组织已在排除列表",
            ),
            (
                "https://github.com/SPF13/COBRA",
                "f2878bab8c96afd6e36968af96343b35dbb82a82",
                "commit 已在明确排除列表",
            ),
        )
        for upstream, fix, expected in cases:
            with self.subTest(upstream=upstream, fix=fix):
                data = valid_manifest()
                data["source"].update({"upstream_repo": upstream, "fix_commit": fix})
                errors = factory.source_exclusion_and_uniqueness_errors(data)
                self.assertTrue(any(expected in error for error in errors), errors)

    def test_source_exclusion_policy_requires_exact_lowercase_commit_sha(self):
        data = valid_manifest()
        data["source"]["upstream_repo"] = "https://github.com/example/repo"
        policy = {
            "excluded_commits": [{
                "repository": "https://github.com/example/repo",
                "commit": "ABC123",
            }],
            "reject_repository_reuse_across_samples": False,
            "reject_commit_reuse_across_samples": False,
        }
        errors = factory.source_exclusion_and_uniqueness_errors(data, policy=policy)
        self.assertTrue(any("40 位小写" in error for error in errors), errors)

    def test_source_uniqueness_ignores_current_manifest_but_rejects_new_sample(self):
        with tempfile.TemporaryDirectory() as temp:
            samples = Path(temp) / "samples"
            current = valid_manifest()
            current["source"]["upstream_repo"] = "https://github.com/HashiCorp/golang-lru"
            current_path = samples / current["sample_id"] / "manifest.json"
            factory.write_json(current_path, current)
            policy = {
                "reject_repository_reuse_across_samples": True,
                "reject_commit_reuse_across_samples": True,
            }

            self.assertEqual(
                [],
                factory.source_exclusion_and_uniqueness_errors(
                    current, policy=policy, samples_root=samples
                ),
            )

            duplicate = copy.deepcopy(current)
            duplicate["sample_id"] = "go-test-002"
            duplicate["source"]["upstream_repo"] = "https://github.com/hashicorp/GOLANG-LRU"
            errors = factory.source_exclusion_and_uniqueness_errors(
                duplicate, policy=policy, samples_root=samples
            )
            self.assertTrue(any("仓库已由样本" in error for error in errors), errors)
            self.assertTrue(any("commit 已由样本" in error for error in errors), errors)

    def test_repository_campaign_allows_distinct_commits_only_inside_same_claim(self):
        with tempfile.TemporaryDirectory() as temp:
            samples = Path(temp) / "samples"
            first = valid_manifest()
            first["source"].update({
                "upstream_repo": "https://github.com/example/library",
                "repository_campaign_id": "repo-campaign-one",
            })
            factory.write_json(samples / first["sample_id"] / "manifest.json", first)
            policy = {
                "repository_claim_scope": "campaign",
                "forbid_cross_campaign_reuse": True,
                "reject_repository_reuse_across_samples": False,
                "reject_commit_reuse_across_samples": True,
            }
            second = copy.deepcopy(first)
            second["sample_id"] = "go-test-002"
            second["source"]["base_commit"] = "3" * 40
            second["source"]["fix_commit"] = "4" * 40

            self.assertEqual(
                [],
                factory.source_exclusion_and_uniqueness_errors(
                    second, policy=policy, samples_root=samples
                ),
            )

            second["source"]["repository_campaign_id"] = "repo-campaign-two"
            errors = factory.source_exclusion_and_uniqueness_errors(
                second, policy=policy, samples_root=samples
            )
            self.assertTrue(any("跨 campaign" in error for error in errors), errors)

    def test_source_policy_rejects_english_only_benchmark_basis(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            repo = root / "repo"
            repo.mkdir()
            license_path = repo / "LICENSE"
            license_path.write_text("MIT License\n", encoding="utf-8")
            evidence_path = root / "source-import.json"
            data = valid_manifest(str(repo))
            data["source"].update({
                "upstream_repo": "https://github.com/example/repo",
                "upstream_base_commit": BASE_SHA,
                "upstream_fix_commit": FIX_SHA,
                "license_spdx": "MIT",
                "source_import_evidence": str(evidence_path),
            })
            factory.write_json(evidence_path, {
                "schema_version": 2,
                "import_method": "git-fetch",
                "production_eligible": True,
                "upstream": {
                    "repository": data["source"]["upstream_repo"],
                    "base_commit": data["source"]["upstream_base_commit"],
                    "fix_commit": data["source"]["upstream_fix_commit"],
                },
                "local_repository": {
                    "path": str(repo),
                    "base_commit": BASE_SHA,
                    "fix_commit": FIX_SHA,
                },
                "license_review": {
                    "confirmed": True,
                    "exists": True,
                    "spdx": "MIT",
                    "path": str(license_path),
                    "sha256": factory.sha256_file(license_path),
                },
                "benchmark_review": {
                    "confirmed_not_from_benchmark": True,
                    "basis": "This is an upstream product repository.",
                },
            })
            data["source"]["source_import_evidence_sha256"] = factory.sha256_file(evidence_path)
            errors = factory.automated_source_policy_errors(data)
            self.assertIn("来源证据的非 benchmark 判定依据必须使用中文", errors)

    def test_changed_test_files_detects_tracked_untracked_and_renamed_tests(self):
        self.assertEqual(
            ["pkg/a_test.go", "pkg/b_test.go", "pkg/new_test.go"],
            factory.changed_test_files([
                " M pkg/a_test.go",
                "?? pkg/b_test.go",
                "R  pkg/old_test.go -> pkg/new_test.go",
                " M pkg/production.go",
            ]),
        )


class CodexCommandTests(unittest.TestCase):
    def test_doctor_accepts_relay_auth_without_codex_login(self):
        def probe(args, **_kwargs):
            return {
                "returncode": 1 if args[:3] == ["codex", "login", "status"] else 0,
                "stdout": "",
                "stderr": "",
                "timed_out": False,
            }

        with mock.patch.object(factory.shutil, "which", return_value="/usr/bin/tool"), mock.patch.object(
            factory, "run_process", side_effect=probe
        ), mock.patch.object(factory, "running_in_wsl2", return_value=True), mock.patch.dict(
            factory.os.environ, {"SUPER_RELAY_KEY": "test-sentinel"}, clear=False
        ):
            result = factory.doctor()
        self.assertTrue(result["ready_for_agent"])
        self.assertEqual("relay", result["agent_auth_mode"])

    def test_stage_contract_has_exactly_one_owner_per_stage(self):
        contract = factory.load_stage_contract()
        model_stages = set()
        for flow, stages in contract["flows"].items():
            names = [stage["stage"] for stage in stages]
            self.assertEqual(len(names), len(set(names)), flow)
            for stage in stages:
                self.assertIn(stage["owner"], {"script", "controller", "task_agent"})
                self.assertNotEqual("mixed", stage["owner"])
                if stage["owner"] == "task_agent":
                    model_stages.add((flow, stage["stage"]))
        self.assertEqual({("pipeline", "task-agent-execute")}, model_stages)

    def test_plan_exposes_owner_for_every_pipeline_stage(self):
        planned = factory.plan(valid_manifest())
        self.assertEqual(
            [item["stage"] for item in factory.load_stage_contract()["flows"]["pipeline"]],
            [item["stage"] for item in planned["stages"]],
        )
        self.assertTrue(all(item["owner"] in {"script", "controller", "task_agent"} for item in planned["stages"]))

    def test_global_approval_flag_precedes_exec(self):
        data = valid_manifest()
        command = factory.codex_command(data, Path("C:/work"), Path("C:/final.md"), prompt="do it")
        self.assertLess(command.index("--ask-for-approval"), command.index("exec"))
        self.assertEqual("workspace-write", command[command.index("--sandbox") + 1])
        self.assertNotIn("--ephemeral", command)
        self.assertIn("--ignore-user-config", command)
        self.assertIn("--json", command)
        self.assertIn('model_provider="super_relay"', command)
        self.assertIn('model_providers.super_relay.env_key="SUPER_RELAY_KEY"', command)
        if factory.os.name == "nt":
            self.assertIn('windows.sandbox="elevated"', command)
        self.assertIn("--skip-git-repo-check", command)
        self.assertLess(command.index('model_provider="super_relay"'), command.index("exec"))

    def test_diagnosis_is_read_only(self):
        data = valid_manifest()
        data["task_type"] = "diagnosis"
        command = factory.codex_command(data, Path("C:/work"), Path("C:/final.md"), prompt="inspect")
        self.assertEqual("read-only", command[command.index("--sandbox") + 1])

    def test_auto_transport_does_not_override_provider(self):
        defaults = factory.load_defaults()
        defaults["transport"] = "auto"
        self.assertEqual([], factory.codex_transport_args(defaults))

    def test_streaming_preserves_stdout_and_stderr(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            stdout_path = root / "trace.jsonl"
            stderr_path = root / "stderr.log"
            visible_stdout = io.StringIO()
            visible_stderr = io.StringIO()
            with contextlib.redirect_stdout(visible_stdout), contextlib.redirect_stderr(visible_stderr):
                result = factory.run_process_streaming(
                    [
                        sys.executable,
                        "-c",
                        "import sys; print('{\"type\":\"done\"}'); print('warning', file=sys.stderr)",
                    ],
                    cwd=root,
                    timeout=30,
                    stdout_path=stdout_path,
                    stderr_path=stderr_path,
                )
            self.assertEqual(0, result["returncode"])
            self.assertIn("started_at", result)
            self.assertIn("finished_at", result)
            self.assertGreaterEqual(result["duration_seconds"], 0)
            self.assertIn('"type":"done"', stdout_path.read_text(encoding="utf-8"))
            self.assertIn("warning", stderr_path.read_text(encoding="utf-8"))
            self.assertIn("发送给 CLI 的完整提示词", visible_stdout.getvalue())
            self.assertIn("[CLI JSONL]", visible_stdout.getvalue())
            self.assertIn("[CLI STDERR]", visible_stderr.getvalue())

    def test_docker_runner_uses_read_only_isolation_and_non_login_shell(self):
        completed = {
            "returncode": 0,
            "stdout": "",
            "stderr": "",
            "timed_out": False,
            "duration_seconds": 0,
        }
        with mock.patch.object(factory, "run_process", return_value=completed) as execute:
            factory.command_in_runner(
                "go version",
                Path("C:/work"),
                {"type": "docker", "image": "golang:1.22.12", "network": "none"},
                allow_host_exec=False,
            )
        command = execute.call_args.args[0]
        self.assertEqual("none", command[command.index("--network") + 1])
        self.assertIn("--read-only", command)
        self.assertEqual("ALL", command[command.index("--cap-drop") + 1])
        self.assertEqual("no-new-privileges", command[command.index("--security-opt") + 1])
        self.assertEqual("65534:65534", command[command.index("--user") + 1])
        mount = command[command.index("--mount") + 1]
        self.assertIn("target=/workspace", mount)
        self.assertTrue(mount.endswith(",readonly"))
        self.assertGreaterEqual(command.count("--tmpfs"), 2)
        self.assertIn("GOCACHE=/cache/go-build", command)
        self.assertIn("GOPROXY=off", command)
        self.assertIn("GOFLAGS=-mod=readonly", command)
        self.assertEqual("sh", command[-3])
        self.assertEqual("-c", command[-2])

    def test_docker_runner_rejects_explicit_root_user(self):
        with self.assertRaisesRegex(factory.FactoryError, "固定"):
            factory.command_in_runner(
                "go version",
                Path("C:/work"),
                {
                    "type": "docker",
                    "image": "golang:1.22.12",
                    "network": "none",
                    "user": "0:0",
                },
                allow_host_exec=False,
            )

    def test_docker_runner_rejects_noncanonical_user(self):
        with self.assertRaisesRegex(factory.FactoryError, "固定"):
            factory.command_in_runner(
                "go version",
                Path("C:/work"),
                {
                    "type": "docker",
                    "image": "golang:1.22.12",
                    "network": "none",
                    "user": "00:0",
                },
                allow_host_exec=False,
            )

    def test_docker_runner_supports_explicit_legacy_module_mode(self):
        completed = {
            "returncode": 0,
            "stdout": "",
            "stderr": "",
            "timed_out": False,
            "duration_seconds": 0,
        }
        with mock.patch.object(factory, "run_process", return_value=completed) as execute:
            factory.command_in_runner(
                "go test ./... -count=1",
                Path("C:/work"),
                {
                    "type": "docker",
                    "image": "golang:1.26.0",
                    "network": "none",
                    "go111module": "off",
                },
                allow_host_exec=False,
            )
        command = execute.call_args.args[0]
        self.assertIn("GO111MODULE=off", command)

    @unittest.skipUnless(os.name == "posix", "POSIX permission probe")
    def test_disposable_runner_tree_is_readable_without_exposing_parent(self):
        with tempfile.TemporaryDirectory() as temp:
            parent = Path(temp) / "private"
            root = parent / "workspace"
            nested = root / "nested"
            nested.mkdir(parents=True)
            regular = nested / "x.go"
            executable = root / "setup.sh"
            regular.write_text("package x\n", encoding="utf-8")
            executable.write_text("#!/bin/sh\n", encoding="utf-8")
            parent.chmod(0o755)
            root.chmod(0o700)
            nested.chmod(0o700)
            regular.chmod(0o600)
            executable.chmod(0o700)

            factory.make_disposable_runner_tree_readable(root)

            self.assertEqual(0o700, parent.stat().st_mode & 0o777)
            self.assertEqual(0o755, root.stat().st_mode & 0o777)
            self.assertEqual(0o755, nested.stat().st_mode & 0o777)
            self.assertEqual(0o644, regular.stat().st_mode & 0o777)
            self.assertEqual(0o755, executable.stat().st_mode & 0o777)

    @unittest.skipUnless(os.name == "posix", "POSIX permission probe")
    def test_disposable_runner_tree_rejects_symlinks(self):
        with tempfile.TemporaryDirectory() as temp:
            parent = Path(temp) / "private"
            root = parent / "workspace"
            root.mkdir(parents=True)
            (root / "target.go").write_text("package x\n", encoding="utf-8")
            (root / "link.go").symlink_to(root / "target.go")
            with self.assertRaisesRegex(factory.FactoryError, "链接"):
                factory.make_disposable_runner_tree_readable(root)

    def test_agent_toolchain_environment_is_isolated(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            go_root = root / "toolchain"
            executable = go_root / "bin" / ("go.exe" if factory.os.name == "nt" else "go")
            executable.parent.mkdir(parents=True)
            executable.write_bytes(b"fixed-go-toolchain")
            defaults = factory.load_defaults()
            defaults["agent_go_root"] = str(go_root)
            defaults["agent_go_executable_sha256"] = factory.sha256_file(executable)
            with mock.patch.object(factory, "load_defaults", return_value=defaults):
                env, extra_dirs, metadata = factory.agent_toolchain_environment(root / "run")
            self.assertEqual("local", env["GOTOOLCHAIN"])
            self.assertEqual("/cache/go-build", env["GOCACHE"])
            self.assertEqual("/opt/go", env["GOROOT"])
            self.assertEqual(metadata["go_sandbox_root"], env["GOROOT"])
            self.assertEqual(1, len(extra_dirs))
            self.assertEqual("tool-cache", extra_dirs[0].name)
            self.assertTrue((extra_dirs[0] / "go-build").is_dir())
            self.assertEqual(str(extra_dirs[0]), metadata["cache_root"])
            self.assertNotIn(Path(metadata["go_root"]), extra_dirs)

    def test_deployment_environment_selects_agent_toolchain_and_ripgrep(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            go_root = root / "go"
            go_executable = go_root / "bin" / (
                "go.exe" if factory.os.name == "nt" else "go"
            )
            go_executable.parent.mkdir(parents=True)
            go_executable.write_bytes(b"server-go-toolchain")
            rg = root / ("rg.exe" if factory.os.name == "nt" else "rg")
            rg.write_bytes(b"server-ripgrep")
            deployment_environment = {
                "GO_FACTORY_AGENT_GO_ROOT": str(go_root),
                "GO_FACTORY_AGENT_GO_SHA256": factory.sha256_file(go_executable),
                "GO_FACTORY_AGENT_RG": str(rg),
                "GO_FACTORY_AGENT_RG_SHA256": factory.sha256_file(rg),
            }
            defaults = factory.load_defaults()
            defaults.update({
                "agent_go_root": "",
                "agent_go_executable_sha256": "",
                "agent_rg_path": "",
                "agent_rg_sha256": "",
            })
            with (
                mock.patch.dict(factory.os.environ, deployment_environment, clear=False),
                mock.patch.object(factory, "load_defaults", return_value=defaults),
            ):
                _env, _extra_dirs, metadata = factory.agent_toolchain_environment(
                    root / "run"
                )
                resolved_rg = factory.configured_task_rg()
            self.assertEqual(go_root.resolve(), Path(metadata["go_root"]))
            self.assertEqual(rg.resolve(), resolved_rg)

    def test_diagnosis_prompt_does_not_disclose_precompiled_runtime(self):
        data = valid_manifest()
        data["task_type"] = "diagnosis"
        data["user_query"] = "项目当前有个功能异常，先不要改代码，只排查是什么导致的"
        prompt = factory.agent_prompt(
            data,
            {"go_root": "/opt/go"},
            {"commands": [r".\.test-runtime\package-000.test.exe -test.run '^TestX$' -test.count=1"]},
        )
        self.assertEqual(data["user_query"], prompt)
        self.assertNotIn("package-000.test.exe", prompt)
        self.assertNotIn("TestX", prompt)
        self.assertNotIn("factory", prompt.casefold())
        self.assertTrue(factory.prompt_hygiene_report(prompt)["hard_pass"])

    def test_task_prompt_contains_only_normal_engineering_context(self):
        data = valid_manifest()
        prompt = factory.agent_prompt(data, {"go_root": "/opt/go"})
        self.assertEqual(data["user_query"].strip(), prompt)
        for forbidden in ("唯一一次会话", "唯一一条用户提示", "轨迹", "gold", "工厂", "Codex", "Agent"):
            self.assertNotIn(forbidden.casefold(), prompt.casefold())
        self.assertTrue(factory.prompt_hygiene_report(prompt)["hard_pass"])
        with self.assertRaises(TypeError):
            factory.agent_prompt(valid_manifest(), additional_prompt="禁止出现")

    def test_task_prompt_rejects_controller_disclosures_but_allows_cron_steps(self):
        data = valid_manifest()
        data["user_query"] = (
            "项目里的表达式在 */10 时会漏掉时间。\n\n"
            "这种写法、*/1 和 1-31/10 都应保持各自的字段含义，麻烦排查并修好。"
        )
        self.assertEqual(data["user_query"], factory.agent_prompt(data))
        for disclosure in (
            "请运行 go test ./... -count=1",
            "请查看 Git commit 历史",
            "请修改 parser.go 文件中的函数",
            "根因是条件组合错误，请按这个解法修复",
            "请把 CLI 轨迹和交付字段补齐",
            "请查看 internal/parser 目录中的内容",
        ):
            with self.subTest(disclosure=disclosure):
                changed = valid_manifest()
                changed["user_query"] = disclosure
                with self.assertRaises(factory.FactoryError):
                    factory.agent_prompt(changed)

    def test_only_task_agent_model_prompt_requires_chinese(self):
        data = valid_manifest()
        prompt = factory.agent_prompt(data, {"go_root": "/opt/go"})
        self.assertTrue(factory.contains_chinese(prompt))
        self.assertNotIn("Use $", prompt)
        self.assertNotIn("Return only JSON", prompt)

    def test_language_policy_is_enabled(self):
        policy = factory.load_defaults()["language_policy"]
        self.assertEqual("zh-CN", policy["human_facing_language"])
        self.assertTrue(policy["require_chinese_manifest_text"])
        self.assertFalse(policy["require_chinese_agent_final"])
        self.assertTrue(policy["require_chinese_judgment_text"])

    def test_project_skills_and_ui_metadata_are_utf8_chinese(self):
        skill_root = factory.ROOT / ".agents" / "skills"
        skills = sorted(
            path for path in skill_root.iterdir()
            if path.is_dir() and (path / "SKILL.md").is_file()
        )
        self.assertEqual(
            [
                "go-data-factory-controller",
                "go-repository-task-author",
                "go-task-acceptance",
                "go-trajectory-review",
            ],
            [path.name for path in skills],
        )
        for skill in skills:
            skill_text = (skill / "SKILL.md").read_text(encoding="utf-8")
            metadata_text = (skill / "agents" / "openai.yaml").read_text(encoding="utf-8")
            self.assertTrue(factory.contains_chinese(skill_text), skill.name)
            self.assertTrue(factory.contains_chinese(metadata_text), skill.name)
            self.assertIn(f"${skill.name}", metadata_text)
            self.assertNotIn("Use $", metadata_text)

    def test_all_checked_in_sample_manifests_use_chinese_contract(self):
        for manifest_path in sorted((factory.ROOT / "samples").glob("*/manifest.json")):
            data = factory.load_json(manifest_path)
            self.assertEqual([], factory.validate_manifest(data), str(manifest_path))


class HashTests(unittest.TestCase):
    def test_hash_ignores_git_and_detects_source_change(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "a.go").write_text("package a\n", encoding="utf-8")
            first = factory.tree_hash(root)
            (root / ".git").mkdir()
            (root / ".git" / "index").write_text("ignored", encoding="utf-8")
            self.assertEqual(first, factory.tree_hash(root))
            (root / "a.go").write_text("package changed\n", encoding="utf-8")
            self.assertNotEqual(first, factory.tree_hash(root))

    @unittest.skipIf(sys.platform == "win32", "Windows chmod does not expose stable POSIX modes")
    def test_hash_ignores_host_permission_bits(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "a.go"
            source.write_text("package a\n", encoding="utf-8")
            source.chmod(0o644)
            first = factory.tree_hash(root)
            source.chmod(0o755)
            self.assertEqual(first, factory.tree_hash(root))


class LocalRunArtifactPathTests(unittest.TestCase):
    def test_wsl_recorded_candidate_falls_back_to_controller_run_directory(self):
        with tempfile.TemporaryDirectory() as temp:
            run_dir = Path(temp) / "run-001"
            fallback = run_dir / "candidate"
            fallback.mkdir(parents=True)

            recorded_in_wsl = f"/mnt/c/controller-path-not-present/{run_dir.name}/candidate"

            self.assertEqual(
                fallback,
                factory.local_run_artifact_path(recorded_in_wsl, fallback),
            )

    def test_existing_local_recorded_directory_is_used_when_it_is_the_fallback(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            fallback = root / "run-001" / "candidate"
            fallback.mkdir(parents=True)

            self.assertEqual(
                fallback,
                factory.local_run_artifact_path(str(fallback), fallback),
            )

    def test_existing_directory_outside_the_run_never_overrides_fallback(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            recorded = root / "outside-candidate"
            fallback = root / "run-001" / "candidate"
            recorded.mkdir()
            fallback.mkdir(parents=True)

            self.assertEqual(
                fallback,
                factory.local_run_artifact_path(str(recorded), fallback),
            )


class VerificationContractTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.original_state = factory.STATE
        self.original_runs = factory.RUNS
        factory.STATE = self.root / "state"
        factory.RUNS = self.root / "runs"
        self.data = valid_manifest()

    def tearDown(self):
        factory.STATE = self.original_state
        factory.RUNS = self.original_runs
        self.temp.cleanup()

    def test_sanitized_repo_uses_canonical_git_modes_and_disables_filemode_probe(self):
        repository = self.root / "mode-repo"
        repository.mkdir()
        (repository / "main.go").write_text("package mode\n", encoding="utf-8")
        (repository / "upstream-script.sh").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")

        factory.init_baseline_repo(repository, {
            "main.go": "100644",
            "upstream-script.sh": "100755",
        })

        configured = factory.run_process(
            ["git", "config", "--bool", "core.fileMode"], cwd=repository
        )
        self.assertEqual("false", configured["stdout"].strip())
        self.assertEqual({
            "main.go": "100644",
            "upstream-script.sh": "100755",
        }, factory.git_tree_file_modes(repository))

    def test_agent_patch_mode_gate_rejects_mode_churn_and_executable_additions(self):
        findings = factory.git_patch_mode_findings(
            "diff --git a/main.go b/main.go\n"
            "old mode 100644\n"
            "new mode 100755\n"
            "diff --git a/new.go b/new.go\n"
            "new file mode 100755\n"
        )
        self.assertEqual(
            ["source_mode_change", "source_mode_change", "unexpected_executable_addition"],
            [item["rule"] for item in findings],
        )
        self.assertEqual([], factory.git_patch_mode_findings(
            "diff --git a/main.go b/main.go\n"
            "index 1111111..2222222 100644\n"
            "--- a/main.go\n+++ b/main.go\n@@ -1 +1 @@\n-old\n+new\n"
            "diff --git a/new.go b/new.go\nnew file mode 100644\n"
        ))

    @staticmethod
    def attempts(repeat, *, passed, test_contract=None, protected_test_mode=None):
        attempts = [{
            "iteration": index + 1,
            "passed": passed,
            "commands_passed": passed,
            "source_unchanged": True,
            "docker_isolation_enforced": True,
            "source_hash": "a" * 64,
            "before_hash": "a" * 64,
            "after_hash": "a" * 64,
            "commands": [{"returncode": 0 if passed else 1}],
        } for index in range(repeat)]
        if test_contract is not None:
            for item in attempts:
                item.update({
                    "public_test_bundle_sha256": test_contract["bundle_sha256"],
                    "protected_test_patch_sha256": test_contract["public_test_patch_sha256"],
                    "injected_public_test_paths": test_contract["public_test_paths"],
                    "injected_path_set_exact": True,
                    "injected_fix_blobs_exact": True,
                    "protected_test_mode": protected_test_mode,
                })
        return attempts

    def test_calibration_v2_requires_red20_green20_unit_and_integration(self):
        state = factory.sample_state(self.data)
        (state / "baseline").mkdir(parents=True)
        (state / "oracle").mkdir()
        write_empty_c_test_provenance(self.data, state, {
            "prepared": True,
            "baseline_hash": factory.tree_hash(state / "baseline"),
            "oracle_hash": factory.tree_hash(state / "oracle"),
        })
        calls = []

        def fresh(_source, _scratch, suite, _commands, repeat, _runner, *, allow_host_exec, **kwargs):
            calls.append((suite, repeat, allow_host_exec))
            return self.attempts(
                repeat,
                passed=suite != "base-target",
                test_contract=kwargs.get("protected_test_contract"),
                protected_test_mode=kwargs.get("protected_test_mode"),
            )

        with mock.patch.object(factory, "run_fresh_suite", side_effect=fresh):
            result = factory.calibrate(self.data, allow_host_exec=False)
        self.assertEqual(2, result["schema_version"])
        self.assertEqual(20, result["before_attempted"])
        self.assertEqual(20, result["before_failed"])
        self.assertEqual(20, result["after_attempted"])
        self.assertEqual(20, result["after_passed"])
        self.assertTrue(result["oracle_unit_passed"])
        self.assertTrue(result["oracle_integration_passed"])
        self.assertTrue(result["all_source_hashes_unchanged"])
        self.assertTrue(result["docker_isolation_enforced"])
        self.assertTrue(result["bugfix_eligible"])
        self.assertEqual(
            [("base-target", 20), ("oracle-target", 20), ("oracle-unit", 1),
             ("oracle-integration", 1), ("oracle-regression", 1), ("base-native-regression", 1)],
            [(suite, repeat) for suite, repeat, _allow_host in calls],
        )

    def test_changed_test_artifacts_protects_fixtures_golden_and_module_files(self):
        self.assertEqual(
            ["go.mod", "pkg/case.golden", "pkg/testdata/input.json"],
            factory.changed_test_artifacts([
                " M pkg/testdata/input.json",
                " M pkg/case.golden",
                " M go.mod",
                " M pkg/production.go",
            ]),
        )

    def test_verify_v2_runs_target20_and_unit_integration_in_fresh_suites(self):
        run_dir = factory.RUNS / self.data["sample_id"] / "run-001"
        workspace = run_dir / "candidate"
        workspace.mkdir(parents=True)
        (workspace / "x.go").write_text("package x\n", encoding="utf-8")
        baseline = factory.sample_state(self.data) / "baseline"
        baseline.mkdir(parents=True)
        (baseline / "x.go").write_text("package x\n", encoding="utf-8")
        write_empty_c_test_provenance(self.data, factory.sample_state(self.data), {})
        withheld_contract = factory.withheld_test_contract(self.data, baseline)
        factory.write_json(run_dir / "withheld-tests.json", withheld_contract)
        factory.write_json(run_dir / "run.json", {
            "after_hash": factory.tree_hash(workspace),
            "candidate_workspace": str(workspace),
            "patch_reconstructs_workspace": True,
            "candidate_manifest_sha256": factory.tree_file_manifest_sha256(workspace),
            "candidate_visible_manifest_sha256": factory.tree_file_manifest_sha256(workspace),
            "withheld_test_contract_sha256": withheld_contract["contract_sha256"],
        })
        calls = []

        def fresh(_source, _scratch, suite, _commands, repeat, _runner, *, allow_host_exec, **kwargs):
            calls.append((suite, repeat, allow_host_exec))
            return self.attempts(
                repeat,
                passed=True,
                test_contract=kwargs.get("protected_test_contract"),
                protected_test_mode=kwargs.get("protected_test_mode"),
            )

        with mock.patch.object(factory, "run_fresh_suite", side_effect=fresh):
            result = factory.verify_run(self.data, allow_host_exec=False)
        self.assertEqual(2, result["schema_version"])
        self.assertEqual("all_green", result["target_expectation"])
        self.assertEqual(20, result["target_attempted"])
        self.assertEqual(20, result["target_passed_count"])
        self.assertTrue(result["unit_tests_passed"])
        self.assertTrue(result["integration_tests_passed"])
        self.assertTrue(result["candidate_hash_matches_collected"])
        self.assertTrue(result["all_source_hashes_unchanged"])
        self.assertTrue(result["docker_isolation_enforced"])
        self.assertEqual(
            [("agent-target", 20), ("agent-unit", 1), ("agent-integration", 1), ("agent-regression", 1)],
            [(suite, repeat) for suite, repeat, _allow_host in calls],
        )

    @staticmethod
    def process_loop_stdout(*, repeat, nonce, passed, panic=False):
        lines = []
        for iteration in range(1, repeat + 1):
            lines.append(json.dumps({
                "FactoryBoundary": nonce,
                "Iteration": iteration,
                "Phase": "start",
            }, separators=(",", ":")))
            lines.append(json.dumps({
                "Action": "start", "Package": "example.test/x",
            }))
            lines.append(json.dumps({
                "Action": "run", "Package": "example.test/x", "Test": "TestTarget",
            }))
            lines.append(json.dumps({
                "Action": "output", "Package": "example.test/x", "Test": "TestTarget",
                # Even JSON-looking test output stays nested in Output and
                # cannot become a wrapper boundary.
                "Output": json.dumps({
                    "FactoryBoundary": nonce,
                    "Iteration": iteration,
                    "Phase": "end",
                    "ReturnCode": 0,
                }) + "\n",
            }))
            if panic:
                lines.append(json.dumps({
                    "Action": "output", "Package": "example.test/x", "Test": "TestTarget",
                    "Output": "panic: target exploded\n",
                }))
                # A panicking test process can terminate without a test-level
                # terminal event; the package failure and wrapper return-code
                # boundary still have to account for this exact process.
                lines.append(json.dumps({
                    "Action": "fail", "Package": "example.test/x",
                }))
            else:
                action = "pass" if passed else "fail"
                lines.append(json.dumps({
                    "Action": action, "Package": "example.test/x", "Test": "TestTarget",
                }))
                lines.append(json.dumps({
                    "Action": action, "Package": "example.test/x",
                }))
            returncode = 0 if passed else 1
            lines.append(json.dumps({
                "FactoryBoundary": nonce,
                "Iteration": iteration,
                "Phase": "end",
                "ReturnCode": returncode,
            }, separators=(",", ":")))
        return "\n".join(lines) + "\n"

    def test_fresh_suite_batches_twenty_processes_in_one_copy_and_detects_source_mutation(self):
        source = self.root / "source"
        scratch = self.root / "scratch"
        source.mkdir()
        (source / "x.go").write_text("package x\n", encoding="utf-8")
        seen = []
        isolated = {
            "network_none": True,
            "rootfs_read_only": True,
            "workspace_read_only": True,
            "capabilities_dropped": True,
            "no_new_privileges": True,
            "non_root_user": True,
            "ephemeral_tmpfs": True,
            "module_downloads_disabled": True,
        }

        def successful_suite(commands, workspace, _runner, *, allow_host_exec):
            self.assertFalse(allow_host_exec)
            self.assertTrue((workspace / "x.go").is_file())
            seen.append(workspace)
            command = list(commands)[0]
            self.assertIn("-json", command)
            self.assertIn("-count=1", command)
            self.assertNotIn("-count=20", command)
            self.assertIn("while [ \"$factory_iteration\" -le 20 ]", command)
            return [{
                "args": [
                    "docker", "run", "--name", "go-factory-test-batch",
                    "--mount", f"type=bind,source={workspace},target=/workspace,readonly",
                    "sh", "-c", command,
                ],
                "command": command,
                "returncode": 0,
                "stdout": self.process_loop_stdout(
                    repeat=20, nonce="b" * 64, passed=True,
                ),
                "stderr": "",
                "timed_out": False,
                "started_at": "2026-08-13T00:00:00Z",
                "finished_at": "2026-08-13T00:00:01Z",
                "docker_resource_lease": {
                    "resource": "docker", "slot": 0, "released": True,
                },
                "docker_isolation": isolated,
            }]

        with mock.patch.object(factory.secrets, "token_hex", return_value="b" * 64), mock.patch.object(
            factory, "run_suite", side_effect=successful_suite,
        ):
            attempts = factory.run_fresh_suite(
                source, scratch, "target", ["go test ./... -count=1"], 20,
                {"type": "docker", "image": "golang:1.22.12", "network": "none"},
                allow_host_exec=False,
            )
        self.assertEqual(1, len(seen))
        self.assertEqual(20, len(attempts))
        self.assertEqual({"go-test-process-loop-json-batch"}, {item["execution_mode"] for item in attempts})
        self.assertEqual({1}, {item["batch_invocation_count"] for item in attempts})
        self.assertTrue(all(item["source_unchanged"] for item in attempts))
        self.assertTrue(all(item["docker_isolation_enforced"] for item in attempts))
        self.assertTrue(all(not path.exists() for path in seen))
        validation = factory.validate_batched_go_test_evidence(
            attempts, "go test ./... -count=1", 20, expected_passed=True,
        )
        self.assertTrue(validation["valid"], validation["errors"])
        self.assertEqual(20, validation["reparsed_iteration_count"])

        tampered = copy.deepcopy(attempts)
        tampered[7]["passed"] = False
        rejected = factory.validate_batched_go_test_evidence(
            tampered, "go test ./... -count=1", 20, expected_passed=True,
        )
        self.assertFalse(rejected["valid"])
        self.assertTrue(any("第 8 轮" in error for error in rejected["errors"]))

        duplicate_raw = copy.deepcopy(attempts)
        duplicate_raw[1]["commands"][0]["batch_raw_stdout"] = (
            duplicate_raw[0]["commands"][0]["batch_raw_stdout"]
        )
        rejected_raw = factory.validate_batched_go_test_evidence(
            duplicate_raw, "go test ./... -count=1", 20, expected_passed=True,
        )
        self.assertFalse(rejected_raw["valid"])
        self.assertTrue(any("唯一原始 stdout" in error for error in rejected_raw["errors"]))

        tampered_boundary = copy.deepcopy(attempts)
        tampered_boundary[0]["commands"][0]["batch_raw_stdout"] = (
            tampered_boundary[0]["commands"][0]["batch_raw_stdout"].replace(
                '"ReturnCode":0', '"ReturnCode":1', 1,
            )
        )
        rejected_boundary = factory.validate_batched_go_test_evidence(
            tampered_boundary, "go test ./... -count=1", 20, expected_passed=True,
        )
        self.assertFalse(rejected_boundary["valid"])
        self.assertTrue(any("原始" in error or "返回码" in error for error in rejected_boundary["errors"]))

        def mutating_suite(_commands, workspace, _runner, *, allow_host_exec):
            (workspace / "x.go").write_text("package changed\n", encoding="utf-8")
            return [{"returncode": 0, "docker_isolation": isolated}]

        with mock.patch.object(factory, "run_suite", side_effect=mutating_suite):
            mutated = factory.run_fresh_suite(
                source, scratch, "mutating", ["go test"], 1,
                {"type": "docker", "image": "golang:1.22.12", "network": "none"},
                allow_host_exec=False,
            )
        self.assertTrue(mutated[0]["commands_passed"])
        self.assertFalse(mutated[0]["source_unchanged"])

    def test_fresh_suite_records_twenty_red_processes_when_every_test_panics(self):
        source = self.root / "panic-source"
        scratch = self.root / "panic-scratch"
        source.mkdir()
        (source / "x.go").write_text("package x\n", encoding="utf-8")
        nonce = "c" * 64
        isolated = {
            "network_none": True,
            "rootfs_read_only": True,
            "workspace_read_only": True,
            "capabilities_dropped": True,
            "no_new_privileges": True,
            "non_root_user": True,
            "ephemeral_tmpfs": True,
            "module_downloads_disabled": True,
        }
        seen_commands = []

        def panicking_suite(commands, workspace, _runner, *, allow_host_exec):
            self.assertFalse(allow_host_exec)
            command = list(commands)[0]
            seen_commands.append(command)
            return [{
                "args": [
                    "docker", "run", "--name", "go-factory-panic-batch",
                    "--mount", f"type=bind,source={workspace},target=/workspace,readonly",
                    "sh", "-c", command,
                ],
                "command": command,
                "returncode": 1,
                "stdout": self.process_loop_stdout(
                    repeat=20, nonce=nonce, passed=False, panic=True,
                ),
                "stderr": "",
                "timed_out": False,
                "started_at": "2026-08-13T00:00:00Z",
                "finished_at": "2026-08-13T00:00:01Z",
                "docker_resource_lease": {
                    "resource": "docker", "slot": 0, "released": True,
                },
                "docker_isolation": isolated,
            }]

        with mock.patch.object(factory.secrets, "token_hex", return_value=nonce), mock.patch.object(
            factory, "run_suite", side_effect=panicking_suite,
        ):
            attempts = factory.run_fresh_suite(
                source, scratch, "panic-target", ["go test ./... -count=1"], 20,
                {"type": "docker", "image": "golang:1.22.12", "network": "none"},
                allow_host_exec=False,
            )

        self.assertEqual(1, len(seen_commands), "the suite must use one docker invocation")
        self.assertEqual(20, len(attempts))
        self.assertTrue(all(item["passed"] is False for item in attempts))
        self.assertEqual(
            [1] * 20,
            [item["commands"][0]["returncode"] for item in attempts],
        )
        self.assertEqual(
            list(range(1, 21)),
            [item["commands"][0]["batch_iteration"] for item in attempts],
        )
        self.assertTrue(all(item["source_unchanged"] for item in attempts))
        validation = factory.validate_batched_go_test_evidence(
            attempts, "go test ./... -count=1", 20, expected_passed=False,
        )
        self.assertTrue(validation["valid"], validation["errors"])
        self.assertEqual(20, validation["reparsed_iteration_count"])
        parsed = factory.parse_go_test_json_batch(
            attempts[0]["commands"][0]["batch_raw_stdout"],
            20,
            boundary_nonce=nonce,
        )
        self.assertEqual(40, parsed["boundary_count"])
        self.assertEqual([1] * 20, parsed["iteration_returncodes"])
        self.assertEqual(["TestTarget"], parsed["top_level_tests"])

    def test_process_loop_requires_direct_cache_disabled_go_test(self):
        nonce = "d" * 64
        command = factory.batched_go_test_command(
            "go test ./... -run '^TestTarget$' -count=1",
            20,
            boundary_nonce=nonce,
        )
        self.assertEqual(1, command.count("go test"))
        self.assertIn("-count=1", command)
        self.assertNotIn("-count=20", command)
        with self.assertRaisesRegex(factory.FactoryError, "缺少 -count=1"):
            factory.batched_go_test_command(
                "go test ./...", 20, boundary_nonce=nonce,
            )
        with self.assertRaisesRegex(factory.FactoryError, "只含一个 -count=1"):
            factory.batched_go_test_command(
                "go test ./... -count=20", 20, boundary_nonce=nonce,
            )


@unittest.skipUnless(shutil.which("git"), "git is required")
class PrepareTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.original_state = factory.STATE
        self.original_runs = factory.RUNS
        factory.STATE = self.root / "state"
        factory.RUNS = self.root / "runs"

    def tearDown(self):
        factory.STATE = self.original_state
        factory.RUNS = self.original_runs
        self.temp.cleanup()

    def git(self, repo, *args):
        return subprocess.run(["git", "-C", str(repo), *args], check=True, text=True, stdout=subprocess.PIPE).stdout.strip()

    def make_repo(self):
        repo = self.root / "repo"
        repo.mkdir()
        self.git(repo, "init", "--quiet")
        self.git(repo, "config", "user.name", "Test")
        self.git(repo, "config", "user.email", "test@example.invalid")
        (repo / "go.mod").write_text("module example.test/x\n\ngo 1.22\n", encoding="utf-8")
        (repo / "x.go").write_text("package x\n\nfunc Value() int { return 1 }\n", encoding="utf-8")
        self.git(repo, "add", "-A")
        self.git(repo, "commit", "--quiet", "-m", "base")
        base = self.git(repo, "rev-parse", "HEAD")
        (repo / "x.go").write_text("package x\n\nfunc Value() int { return 2 }\n", encoding="utf-8")
        self.git(repo, "add", "-A")
        self.git(repo, "commit", "--quiet", "-m", "fix")
        fix = self.git(repo, "rev-parse", "HEAD")
        return repo, base, fix

    def attach_source_evidence(self, data):
        evidence_path = self.root / f"{data['sample_id']}-source-import.json"
        factory.write_json(evidence_path, {"schema_version": 2, "production_eligible": True})
        data["source"].update({
            "upstream_repo": "https://github.com/example/repo",
            "upstream_base_commit": data["source"]["base_commit"],
            "upstream_fix_commit": data["source"]["fix_commit"],
            "source_import_evidence": str(evidence_path),
            "source_import_evidence_sha256": factory.sha256_file(evidence_path),
        })

    def fake_upstream_attestation(self, data, repo):
        base = data["source"]["base_commit"]
        fix = data["source"]["fix_commit"]
        base_tree = self.git(repo, "rev-parse", f"{base}^{{tree}}")
        fix_tree = self.git(repo, "rev-parse", f"{fix}^{{tree}}")
        return {
            "schema_version": 1,
            "attestation_type": "github-exact-fetch",
            "verification_method": "unauthenticated-git-fetch",
            "production_eligible": True,
            "attested_at": factory.utc_now(),
            "upstream_repo": data["source"]["upstream_repo"],
            "base_commit": base,
            "fix_commit": fix,
            "fix_parent": base,
            "base_tree": base_tree,
            "fix_tree": fix_tree,
            "local_base_tree": base_tree,
            "local_fix_tree": fix_tree,
            "trees_match": True,
            "preparation_sha256": factory.preparation_fingerprint(data),
            "source_import_evidence_sha256": data["source"]["source_import_evidence_sha256"],
            "fetch_policy": {"credentials_disabled": True, "no_tags": True, "depth": 2},
        }

    def test_prepare_creates_sanitized_baseline_and_oracle(self):
        repo, base, fix = self.make_repo()
        data = valid_manifest(str(repo))
        data["source"]["base_commit"] = base
        data["source"]["fix_commit"] = fix
        self.attach_source_evidence(data)
        with mock.patch.object(factory, "require_automated_source_policy"), mock.patch.object(
            factory, "fetch_github_upstream_attestation", side_effect=self.fake_upstream_attestation
        ):
            result = factory.prepare(data, force=False)
        sample = factory.sample_state(data)
        self.assertTrue((sample / "baseline" / ".git").is_dir())
        self.assertEqual("package x\n\nfunc Value() int { return 1 }\n", (sample / "baseline" / "x.go").read_text())
        self.assertEqual("package x\n\nfunc Value() int { return 2 }\n", (sample / "oracle" / "x.go").read_text())
        self.assertTrue((sample / "protected" / "gold.patch").is_file())
        self.assertTrue((sample / "protected" / "upstream-attestation.json").is_file())
        self.assertEqual(
            result["source_provenance"]["upstream_attestation_sha256"],
            factory.sha256_file(sample / "protected" / "upstream-attestation.json"),
        )
        self.assertNotIn(b"\r", (sample / "protected" / "gold.patch").read_bytes())
        self.assertNotEqual(result["baseline_hash"], result["oracle_hash"])

    def test_prepare_claims_a_precreated_empty_sample_directory(self):
        repo, base, fix = self.make_repo()
        data = valid_manifest(str(repo))
        data["source"]["base_commit"] = base
        data["source"]["fix_commit"] = fix
        self.attach_source_evidence(data)
        sample = factory.sample_state(data)
        sample.mkdir(parents=True)
        with mock.patch.object(factory, "require_automated_source_policy"), mock.patch.object(
            factory, "fetch_github_upstream_attestation", side_effect=self.fake_upstream_attestation
        ):
            result = factory.prepare(data, force=False)
        self.assertEqual(data["sample_id"], result["sample_id"])
        self.assertTrue((sample / "prepared.json").is_file())
        self.assertTrue((sample / "manifest.json").is_file())

    def test_prepare_preserves_fix_blob_bytes_with_hostile_global_line_endings(self):
        repo = self.root / "line-ending-repo"
        repo.mkdir()
        self.git(repo, "init", "--quiet")
        self.git(repo, "config", "user.name", "Test")
        self.git(repo, "config", "user.email", "test@example.invalid")
        # Freeze the synthetic upstream itself to canonical LF.  The hostile
        # global config below must affect only prepare's newly initialized repos.
        self.git(repo, "config", "core.autocrlf", "false")
        self.git(repo, "config", "core.eol", "lf")
        self.git(repo, "config", "core.safecrlf", "false")
        (repo / "go.mod").write_bytes(b"module example.test/lineendings\n\ngo 1.22\n")
        (repo / "x.go").write_bytes(b"package lineendings\n\nfunc Value() int { return 1 }\n")
        (repo / "x_test.go").write_bytes(
            b'package lineendings\n\nimport "testing"\n\n'
            b"func TestValue(t *testing.T) { if Value() != 1 { t.Fatal(Value()) } }\n"
        )
        self.git(repo, "add", "-A")
        self.git(repo, "commit", "--quiet", "-m", "base")
        base = self.git(repo, "rev-parse", "HEAD")
        (repo / "x.go").write_bytes(b"package lineendings\n\nfunc Value() int { return 2 }\n")
        (repo / "x_test.go").write_bytes(
            b'package lineendings\n\nimport "testing"\n\n'
            b"func TestValue(t *testing.T) { if Value() != 2 { t.Fatal(Value()) } }\n"
        )
        self.git(repo, "add", "-A")
        self.git(repo, "commit", "--quiet", "-m", "fix")
        fix = self.git(repo, "rev-parse", "HEAD")

        data = valid_manifest(str(repo))
        data["sample_id"] = "go-test-hostile-autocrlf"
        data["source"].update({
            "base_commit": base,
            "fix_commit": fix,
            "public_test_paths": ["x_test.go"],
        })
        self.attach_source_evidence(data)
        hostile_global = self.root / "hostile-global.gitconfig"
        hostile_global.write_text(
            "[core]\n\tautocrlf = true\n\teol = crlf\n\tsafecrlf = false\n",
            encoding="utf-8",
            newline="\n",
        )
        hostile_environment = {
            "GIT_CONFIG_GLOBAL": str(hostile_global),
            "GIT_CONFIG_NOSYSTEM": "1",
        }
        with mock.patch.dict(os.environ, hostile_environment, clear=False), mock.patch.object(
            factory, "require_automated_source_policy"
        ), mock.patch.object(
            factory, "fetch_github_upstream_attestation", side_effect=self.fake_upstream_attestation
        ):
            factory.prepare(data, force=False)
            expected_fix_test = subprocess.run(
                ["git", "-C", str(repo), "show", f"{fix}:x_test.go"],
                check=True,
                stdout=subprocess.PIPE,
            ).stdout

        sample = factory.sample_state(data)
        oracle = sample / "oracle"
        self.assertEqual(expected_fix_test, (oracle / "x_test.go").read_bytes())
        self.assertNotIn(b"\r", (oracle / "x_test.go").read_bytes())
        self.assertEqual(
            factory.git_blob_sha256(repo, fix, "x_test.go"),
            factory.sha256_file(oracle / "x_test.go"),
        )
        for key, expected in (
            ("core.autocrlf", "false"),
            ("core.eol", "lf"),
            ("core.safecrlf", "false"),
        ):
            configured = self.git(oracle, "config", "--local", "--get", key)
            self.assertEqual(expected, configured)

    def test_prepare_keeps_c_only_test_patch_out_of_frozen_base(self):
        # 复现生产布局：工厂状态目录嵌套在外层 Git 工作树中。补丁仍必须应用到解压后的
        # baseline/oracle 快照，不能落到外层仓库。
        self.git(self.root, "init", "--quiet")
        repo = self.root / "public-test-repo"
        repo.mkdir()
        self.git(repo, "init", "--quiet")
        self.git(repo, "config", "user.name", "Test")
        self.git(repo, "config", "user.email", "test@example.invalid")
        (repo / "go.mod").write_text("module example.test/public\n\ngo 1.22\n", encoding="utf-8")
        (repo / "x.go").write_text("package public\n\nfunc Value() int { return 1 }\n", encoding="utf-8")
        (repo / "x_test.go").write_text(
            "package public\n\nimport \"testing\"\n\nfunc TestValue(t *testing.T) { if Value() != 1 { t.Fatal(Value()) } }\n",
            encoding="utf-8",
        )
        self.git(repo, "add", "-A")
        self.git(repo, "commit", "--quiet", "-m", "base")
        base = self.git(repo, "rev-parse", "HEAD")
        (repo / "x.go").write_text("package public\n\nfunc Value() int { return 2 }\n", encoding="utf-8")
        (repo / "x_test.go").write_text(
            "package public\n\nimport \"testing\"\n\nfunc TestValue(t *testing.T) { if Value() != 2 { t.Fatal(Value()) } }\n",
            encoding="utf-8",
        )
        self.git(repo, "add", "-A")
        self.git(repo, "commit", "--quiet", "-m", "fix with public test")
        fix = self.git(repo, "rev-parse", "HEAD")
        data = valid_manifest(str(repo))
        data["sample_id"] = "go-test-public-test"
        data["source"].update({
            "base_commit": base,
            "fix_commit": fix,
            "public_test_paths": ["x_test.go"],
        })
        self.attach_source_evidence(data)
        with mock.patch.object(factory, "require_automated_source_policy"), mock.patch.object(
            factory, "fetch_github_upstream_attestation", side_effect=self.fake_upstream_attestation
        ):
            result = factory.prepare(data, force=False)
        sample = factory.sample_state(data)
        self.assertIn("Value() != 1", (sample / "baseline" / "x_test.go").read_text())
        self.assertNotIn("Value() != 2", (sample / "baseline" / "x_test.go").read_text())
        self.assertIn("return 1", (sample / "baseline" / "x.go").read_text())
        self.assertIn("return 2", (sample / "oracle" / "x.go").read_text())
        self.assertEqual(["x_test.go"], result["public_test_paths"])
        self.assertTrue((sample / "protected" / "public-tests.patch").is_file())
        self.assertNotIn(b"\r", (sample / "protected" / "public-tests.patch").read_bytes())

        agent_workspace = self.root / "agent-visible"
        contract = factory.copy_opaque_agent_workspace(data, sample / "baseline", agent_workspace)
        self.assertFalse((agent_workspace / ".git").exists())
        self.assertTrue((agent_workspace / "x_test.go").is_file())
        self.assertIn("Value() != 1", (agent_workspace / "x_test.go").read_text())
        self.assertNotIn("Value() != 2", (agent_workspace / "x_test.go").read_text())
        self.assertEqual([], contract["withheld_paths"])
        self.assertEqual(["x_test.go"], contract["visible_d_test_paths"])
        for hidden in ("public-tests.patch", "test-provenance.json", "gold.patch", "manifest.json"):
            self.assertFalse((agent_workspace / hidden).exists())

        observed = []
        complete_isolation = {
            "network_none": True,
            "rootfs_read_only": True,
            "workspace_read_only": True,
            "capabilities_dropped": True,
            "no_new_privileges": True,
            "non_root_user": True,
            "ephemeral_tmpfs": True,
            "module_downloads_disabled": True,
        }

        def inspect_injected(_commands, workspace, _runner, *, allow_host_exec):
            self.assertFalse(allow_host_exec)
            observed.append((workspace / "x_test.go").read_text(encoding="utf-8"))
            return [{"returncode": 0, "docker_isolation": complete_isolation}]

        with mock.patch.object(factory, "run_suite", side_effect=inspect_injected):
            test_contract = factory.protected_public_test_contract(data)
            attempts = factory.run_fresh_suite(
                sample / "baseline",
                sample / "scratch",
                "hidden-test",
                ["go test ./... -count=1"],
                1,
                data["runner"],
                allow_host_exec=False,
                protected_test_contract=test_contract,
                protected_test_mode="inject",
            )
        self.assertIn("Value() != 2", observed[0])
        self.assertTrue(attempts[0]["protected_tests_injected"])
        self.assertTrue(attempts[0]["source_unchanged"])
        self.assertIn("Value() != 1", (sample / "baseline" / "x_test.go").read_text())

    def test_host_calibration_cannot_become_production_eligible(self):
        repo, base, fix = self.make_repo()
        data = valid_manifest(str(repo))
        data["source"]["base_commit"] = base
        data["source"]["fix_commit"] = fix
        self.attach_source_evidence(data)
        data["reproduction"].update({
            "verify_cmds": ["go test ./... -run '^TestTarget$' -count=1"],
            "unit_test_cmds": ["go test ./... -run '^TestUnit$' -count=1"],
            "integration_test_cmds": ["go test ./... -run '^TestIntegration$' -count=1"],
            "regression_cmds": ["go test ./... -count=1"],
        })
        data["runner"] = {"type": "host", "timeout_seconds": 30}

        def fake_host_command(command, workspace, _runner, *, allow_host_exec):
            self.assertTrue(allow_host_exec)
            is_target = "TestTarget" in command
            passed = not is_target or "return 2" in (workspace / "x.go").read_text(encoding="utf-8")
            stdout = ""
            if "-json" in command and "-count=1" in command and "while" in command:
                nonce_match = re.search(r'FactoryBoundary":"([0-9a-f]{64})', command)
                self.assertIsNotNone(nonce_match)
                stdout = VerificationContractTests.process_loop_stdout(
                    repeat=20,
                    nonce=nonce_match.group(1),
                    passed=passed,
                )
            return {
                "returncode": 0 if passed else 1,
                "stdout": stdout,
                "stderr": "",
                "timed_out": False,
                "duration_seconds": 0,
                "docker_isolation": {
                    "network_none": False,
                    "rootfs_read_only": False,
                },
            }

        with mock.patch.object(factory, "require_automated_source_policy"), mock.patch.object(
            factory, "fetch_github_upstream_attestation", side_effect=self.fake_upstream_attestation
        ), mock.patch.object(
            factory, "command_in_runner", side_effect=fake_host_command
        ):
            factory.prepare(data, force=False)
            calibration = factory.calibrate(data, allow_host_exec=True)
        self.assertTrue(calibration["before_always_red"])
        self.assertTrue(calibration["after_always_green"])
        self.assertEqual(20, calibration["before_attempted"])
        self.assertEqual(20, calibration["after_attempted"])
        self.assertFalse(calibration["docker_isolation_enforced"])
        self.assertFalse(calibration["bugfix_eligible"])

    def test_prepare_refuses_locally_forged_commits_without_github_exact_fetch(self):
        repo, base, fix = self.make_repo()
        data = valid_manifest(str(repo))
        data["sample_id"] = "go-test-local-forgery"
        data["source"]["base_commit"] = base
        data["source"]["fix_commit"] = fix
        self.attach_source_evidence(data)
        with mock.patch.object(factory, "require_automated_source_policy"), mock.patch.object(
            factory,
            "fetch_github_upstream_attestation",
            side_effect=factory.FactoryError("GitHub exact-fetch 找不到该本地伪造 commit"),
        ) as exact_fetch:
            with self.assertRaisesRegex(factory.FactoryError, "exact-fetch"):
                factory.prepare(data, force=False)
        exact_fetch.assert_called_once_with(data, repo.resolve())
        self.assertFalse(factory.sample_state(data).exists())

    def test_attest_source_refreshes_only_provenance_artifacts(self):
        repo, base, fix = self.make_repo()
        data = valid_manifest(str(repo))
        data["sample_id"] = "go-test-attestation-refresh"
        data["source"]["base_commit"] = base
        data["source"]["fix_commit"] = fix
        self.attach_source_evidence(data)
        with mock.patch.object(factory, "require_automated_source_policy"), mock.patch.object(
            factory, "fetch_github_upstream_attestation", side_effect=self.fake_upstream_attestation
        ):
            factory.prepare(data, force=False)
        state = factory.sample_state(data)
        calibration = state / "calibration.json"
        calibration.write_bytes(b"calibration-sentinel\n")
        before_calibration = calibration.read_bytes()

        with mock.patch.object(factory, "require_automated_source_policy"), mock.patch.object(
            factory, "fetch_github_upstream_attestation", side_effect=self.fake_upstream_attestation
        ) as exact_fetch:
            refreshed = factory.refresh_upstream_attestation(data)

        self.assertTrue(refreshed["refreshed"])
        self.assertFalse(refreshed["calibration_rerun"])
        self.assertFalse(refreshed["task_agent_rerun"])
        self.assertEqual(before_calibration, calibration.read_bytes())
        exact_fetch.assert_called_once_with(data, repo.resolve())
        prepared = factory.load_json(state / "prepared.json")
        self.assertEqual(data, factory.load_json(state / "manifest.json"))
        self.assertEqual(factory.manifest_fingerprint(data), prepared["manifest_sha256"])
        self.assertFalse((state / "protected" / "manifest-migration.json").exists())
        attestation = state / "protected" / "upstream-attestation.json"
        self.assertEqual(
            factory.sha256_file(attestation),
            prepared["source_provenance"]["upstream_attestation_sha256"],
        )
        parsed = factory.build_parser().parse_args(["attest-source", "manifest.json"])
        self.assertEqual("attest-source", parsed.command)

    def test_attest_source_refuses_problem_statement_migration(self):
        repo, base, fix = self.make_repo()
        data = valid_manifest(str(repo))
        data["sample_id"] = "go-test-attestation-prompt-drift"
        data["source"]["base_commit"] = base
        data["source"]["fix_commit"] = fix
        self.attach_source_evidence(data)
        with mock.patch.object(factory, "require_automated_source_policy"), mock.patch.object(
            factory, "fetch_github_upstream_attestation", side_effect=self.fake_upstream_attestation
        ):
            factory.prepare(data, force=False)
        state = factory.sample_state(data)
        frozen = factory.load_json(state / "manifest.json")
        changed = copy.deepcopy(data)
        changed["user_query"] += "\n追加要求"
        with mock.patch.object(factory, "require_automated_source_policy"), mock.patch.object(
            factory, "fetch_github_upstream_attestation"
        ) as exact_fetch:
            with self.assertRaisesRegex(factory.FactoryError, "完整 manifest"):
                factory.refresh_upstream_attestation(changed)
        exact_fetch.assert_not_called()
        self.assertEqual(frozen, factory.load_json(state / "manifest.json"))

    def test_frozen_manifest_refuses_generator_drift_even_with_existing_run(self):
        repo, base, fix = self.make_repo()
        data = valid_manifest(str(repo))
        data["sample_id"] = "go-test-started-run-manifest-drift"
        data["source"]["base_commit"] = base
        data["source"]["fix_commit"] = fix
        self.attach_source_evidence(data)
        with mock.patch.object(factory, "require_automated_source_policy"), mock.patch.object(
            factory, "fetch_github_upstream_attestation", side_effect=self.fake_upstream_attestation
        ):
            factory.prepare(data, force=False)
        run_dir = factory.RUNS / data["sample_id"] / "run-001"
        run_dir.mkdir(parents=True)
        factory.write_json(run_dir / "run.json", {
            "sample_id": data["sample_id"],
            "run_id": run_dir.name,
            "input_manifest_sha256": factory.manifest_fingerprint(data),
        })
        changed = copy.deepcopy(data)
        changed["generator"] = {"model": "another-model", "timeout_seconds": 7200}
        with self.assertRaisesRegex(factory.FactoryError, "完整 manifest"):
            factory.require_frozen_prepared_manifest(changed)
        self.assertEqual(data, factory.load_json(factory.sample_state(data) / "manifest.json"))

    def test_frozen_manifest_rejects_acceptance_and_publication_policy_drift(self):
        repo, base, fix = self.make_repo()
        data = valid_manifest(str(repo))
        data["sample_id"] = "go-test-frozen-acceptance-policy"
        data["source"]["base_commit"] = base
        data["source"]["fix_commit"] = fix
        self.attach_source_evidence(data)
        with mock.patch.object(factory, "require_automated_source_policy"), mock.patch.object(
            factory, "fetch_github_upstream_attestation", side_effect=self.fake_upstream_attestation
        ):
            factory.prepare(data, force=False)

        mutations = {
            "gold": lambda value: value["gold_root_cause"].update(
                {"mechanism": "看过轨迹后改写的失效机制"}
            ),
            "success": lambda value: value["success_criteria"].append("新增验收条件"),
            "publication": lambda value: value.update(
                {"publication": {"allow_new_source_paths": ["new.go"]}}
            ),
            "generator": lambda value: value["generator"].update(
                {"reasoning_effort": "medium"}
            ),
        }
        for field, mutate in mutations.items():
            with self.subTest(field=field):
                changed = copy.deepcopy(data)
                mutate(changed)
                self.assertEqual([], factory.validate_manifest(changed))
                with self.assertRaisesRegex(factory.FactoryError, "完整 manifest"):
                    factory.require_frozen_prepared_manifest(changed)
        self.assertEqual(
            data,
            factory.load_json(factory.sample_state(data) / "manifest.json"),
        )

    def test_force_prepare_and_direct_verify_cannot_bypass_frozen_manifest(self):
        repo, base, fix = self.make_repo()
        data = valid_manifest(str(repo))
        data["sample_id"] = "go-test-force-prepare-frozen-manifest"
        data["source"]["base_commit"] = base
        data["source"]["fix_commit"] = fix
        self.attach_source_evidence(data)
        with mock.patch.object(factory, "require_automated_source_policy"), mock.patch.object(
            factory, "fetch_github_upstream_attestation", side_effect=self.fake_upstream_attestation
        ):
            factory.prepare(data, force=False)

        state = factory.sample_state(data)
        frozen_manifest = (state / "manifest.json").read_bytes()
        frozen_prepared = (state / "prepared.json").read_bytes()
        changed = copy.deepcopy(data)
        changed["success_criteria"].append("看过结果后新增的验收条件")

        with mock.patch.object(factory, "fetch_github_upstream_attestation") as exact_fetch:
            with self.assertRaisesRegex(factory.FactoryError, "完整 manifest"):
                factory.prepare(changed, force=True)
        exact_fetch.assert_not_called()
        self.assertEqual(frozen_manifest, (state / "manifest.json").read_bytes())
        self.assertEqual(frozen_prepared, (state / "prepared.json").read_bytes())

        with mock.patch.object(factory, "latest_run") as latest:
            with self.assertRaisesRegex(factory.FactoryError, "完整 manifest"):
                factory.verify_run(changed, allow_host_exec=False)
        latest.assert_not_called()

    def test_failed_force_rebuild_cannot_erase_manifest_freeze(self):
        repo, base, fix = self.make_repo()
        data = valid_manifest(str(repo))
        data["sample_id"] = "go-test-failed-force-keeps-freeze"
        data["source"]["base_commit"] = base
        data["source"]["fix_commit"] = fix
        self.attach_source_evidence(data)
        with mock.patch.object(factory, "require_automated_source_policy"), mock.patch.object(
            factory, "fetch_github_upstream_attestation", side_effect=self.fake_upstream_attestation
        ):
            factory.prepare(data, force=False)

        freeze_path = factory.manifest_freeze_path(data)
        frozen_bytes = freeze_path.read_bytes()
        with mock.patch.object(factory, "require_automated_source_policy"), mock.patch.object(
            factory, "fetch_github_upstream_attestation", side_effect=self.fake_upstream_attestation
        ), mock.patch.object(
            factory, "safe_extract_tar", side_effect=factory.FactoryError("forced rebuild failure")
        ):
            with self.assertRaisesRegex(factory.FactoryError, "forced rebuild failure"):
                factory.prepare(data, force=True)

        self.assertEqual(frozen_bytes, freeze_path.read_bytes())
        changed = copy.deepcopy(data)
        changed["gold_root_cause"]["mechanism"] = "失败重建后试图改写的金标"
        with mock.patch.object(factory, "fetch_github_upstream_attestation") as exact_fetch:
            with self.assertRaisesRegex(factory.FactoryError, "不可变控制记录"):
                factory.prepare(changed, force=True)
        exact_fetch.assert_not_called()
        self.assertEqual(frozen_bytes, freeze_path.read_bytes())

    def test_prepare_serializes_the_complete_sample_transaction(self):
        data = valid_manifest(str(self.root / "unused-repo"))
        data["sample_id"] = "go-test-prepare-transaction-lock"
        entered = threading.Event()
        release = threading.Event()
        results = []
        errors = []

        def blocking_prepare(_data, _force):
            entered.set()
            if not release.wait(timeout=5):
                raise AssertionError("prepare transaction test timed out")
            return {"sample_id": data["sample_id"]}

        def run_first():
            try:
                results.append(factory.prepare(data, force=False))
            except BaseException as exc:
                errors.append(exc)

        with mock.patch.object(factory, "_prepare_impl", side_effect=blocking_prepare):
            worker = threading.Thread(target=run_first, daemon=True)
            worker.start()
            try:
                self.assertTrue(entered.wait(timeout=5))
                with self.assertRaisesRegex(factory.FactoryError, "全局资源"):
                    factory.prepare(data, force=True)
            finally:
                release.set()
                worker.join(timeout=5)

        self.assertFalse(worker.is_alive())
        self.assertEqual([], errors)
        self.assertEqual([{"sample_id": data["sample_id"]}], results)

    def test_force_can_recover_same_manifest_from_one_sided_state_only(self):
        repo, base, fix = self.make_repo()
        data = valid_manifest(str(repo))
        data["sample_id"] = "go-test-force-recovers-one-sided-state"
        data["source"]["base_commit"] = base
        data["source"]["fix_commit"] = fix
        self.attach_source_evidence(data)
        with mock.patch.object(factory, "require_automated_source_policy"), mock.patch.object(
            factory, "fetch_github_upstream_attestation", side_effect=self.fake_upstream_attestation
        ):
            factory.prepare(data, force=False)

        state = factory.sample_state(data)
        (state / "manifest.json").unlink()
        with self.assertRaisesRegex(factory.FactoryError, "状态不完整"):
            factory.require_frozen_prepared_manifest(data)

        changed = copy.deepcopy(data)
        changed["success_criteria"].append("试图改变验收条件")
        with self.assertRaisesRegex(factory.FactoryError, "不可变控制记录"):
            factory.require_frozen_prepared_manifest(
                changed, allow_incomplete_rebuild=True
            )

        with mock.patch.object(factory, "require_automated_source_policy"), mock.patch.object(
            factory, "fetch_github_upstream_attestation", side_effect=self.fake_upstream_attestation
        ):
            result = factory.prepare(data, force=True)
        self.assertEqual(data["sample_id"], result["sample_id"])
        self.assertEqual(data, factory.load_json(state / "manifest.json"))

    def test_attest_source_refuses_changes_that_require_reprepare_or_recalibration(self):
        repo, base, fix = self.make_repo()
        data = valid_manifest(str(repo))
        data["sample_id"] = "go-test-attestation-input-drift"
        data["source"]["base_commit"] = base
        data["source"]["fix_commit"] = fix
        self.attach_source_evidence(data)
        with mock.patch.object(factory, "require_automated_source_policy"), mock.patch.object(
            factory, "fetch_github_upstream_attestation", side_effect=self.fake_upstream_attestation
        ):
            factory.prepare(data, force=False)

        mutations = {
            "source": lambda manifest: manifest["source"].update({"fix_commit": "0" * 40}),
            "reproduction": lambda manifest: manifest["reproduction"]["verify_cmds"].append(
                "go test ./changed/... -count=1"
            ),
            "runner": lambda manifest: manifest["runner"].update({"image": "golang:1.22.13"}),
        }
        for field, mutate in mutations.items():
            with self.subTest(field=field):
                changed = copy.deepcopy(data)
                mutate(changed)
                with mock.patch.object(factory, "require_automated_source_policy"), mock.patch.object(
                    factory, "fetch_github_upstream_attestation"
                ) as exact_fetch:
                    with self.assertRaisesRegex(factory.FactoryError, "完整 manifest"):
                        factory.refresh_upstream_attestation(changed)
                exact_fetch.assert_not_called()


class QueueTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.original_state = factory.STATE
        self.original_runs = factory.RUNS
        factory.STATE = self.root / "state"
        factory.RUNS = self.root / "runs"

    def tearDown(self):
        factory.STATE = self.original_state
        factory.RUNS = self.original_runs
        self.temp.cleanup()

    def write_manifest(self, name, data):
        path = self.root / name
        path.write_text(json.dumps(data), encoding="utf-8")
        return path

    def test_prepared_run_table_migrates_withheld_contract_column(self):
        factory.STATE.mkdir(parents=True)
        connection = factory.sqlite3.connect(factory.STATE / "queue.sqlite3")
        connection.execute(
            """
            CREATE TABLE task_agent_prepared_runs (
                sample_id TEXT NOT NULL, run_id TEXT NOT NULL,
                input_manifest_sha256 TEXT NOT NULL, preparation_sha256 TEXT NOT NULL,
                prompt_sha256 TEXT NOT NULL, prompt_policy_sha256 TEXT NOT NULL,
                workspace_manifest_sha256 TEXT NOT NULL, git_metadata_sha256 TEXT NOT NULL,
                prepared_artifacts_sha256 TEXT NOT NULL,
                isolation_profile_sha256 TEXT NOT NULL, committed_at TEXT NOT NULL,
                PRIMARY KEY(sample_id, run_id)
            )
            """
        )
        connection.commit()
        connection.close()

        migrated = factory.queue_connection()
        try:
            columns = {
                row[1]
                for row in migrated.execute(
                    "PRAGMA table_info(task_agent_prepared_runs)"
                ).fetchall()
            }
        finally:
            migrated.close()
        self.assertIn("withheld_test_contract_sha256", columns)

    def test_queue_tracks_ratio_and_allows_only_one_pair(self):
        bugfix = valid_manifest()
        diagnosis = copy.deepcopy(bugfix)
        diagnosis["sample_id"] = "go-test-002"
        diagnosis["task_type"] = "diagnosis"
        diagnosis["user_query"] = "项目当前有个功能异常，先不要改代码，只排查是什么导致的"
        with mock.patch.object(factory, "require_automated_source_policy"):
            factory.enqueue_manifests([
                self.write_manifest("bugfix.json", bugfix),
                self.write_manifest("diagnosis.json", diagnosis),
            ])
        status = factory.queue_status()
        self.assertEqual(2, status["total_samples"])
        self.assertEqual(0.5, status["bugfix_ratio"])
        self.assertEqual(1.0, status["paired_bug_ratio"])
        duplicate = copy.deepcopy(bugfix)
        duplicate["sample_id"] = "go-test-003"
        with mock.patch.object(factory, "require_automated_source_policy"), self.assertRaises(factory.FactoryError):
            factory.enqueue_manifests([self.write_manifest("duplicate.json", duplicate)])

    def test_external_review_terminal_cannot_be_requeued(self):
        path = self.write_manifest("review.json", valid_manifest())
        with mock.patch.object(factory, "require_automated_source_policy"):
            factory.enqueue_manifests([path])
        connection = factory.queue_connection()
        connection.execute("UPDATE jobs SET status='manual_review'")
        connection.commit()
        connection.close()
        with self.assertRaisesRegex(factory.FactoryError, "尚未启动 Task Agent"):
            factory.requeue("go-test-001")


class SchemaTests(unittest.TestCase):
    def test_all_schemas_are_json_objects(self):
        for path in factory.SCHEMAS.glob("*.json"):
            value = json.loads(path.read_text(encoding="utf-8"))
            self.assertIsInstance(value, dict)
            self.assertEqual("object", value.get("type"))


class DeliveryRoutingTests(unittest.TestCase):
    def test_campaign_indexes_only_accepted_samples(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            state_path = root / "campaign.json"
            state = {
                "campaign_id": "campaign-test",
                "entries": [
                    {
                        "sample_id": "accepted-1",
                        "manifest": "accepted.json",
                        "status": "accepted",
                        "evidence_index": str(root / "accepted-run" / "evidence-index.json"),
                        "timing_report": str(root / "accepted-run" / "timing-report.json"),
                    },
                    {
                        "sample_id": "rejected-1",
                        "manifest": "rejected.json",
                        "status": "rejected",
                    },
                ],
            }
            indexes = run_campaign.write_delivery_indexes(state_path, state)
            self.assertEqual({"confirmed"}, set(indexes))
            self.assertEqual(1, indexes["confirmed"]["count"])
            confirmed = factory.load_json(Path(indexes["confirmed"]["path"]))
            self.assertEqual(["accepted-1"], [item["sample_id"] for item in confirmed["samples"]])
            self.assertTrue(confirmed["eligible_for_final_dataset"])


if __name__ == "__main__":
    unittest.main()
