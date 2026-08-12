from __future__ import annotations

import copy
import hashlib
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock


sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import factory  # noqa: E402


def manifest(sample_id: str = "go-publication-001") -> dict:
    return {
        "sample_id": sample_id,
        "bug_id": "bug-publication-001",
        "task_type": "bugfix",
        "bug_category": "error",
        "source": {
            "repo": "source",
            "base_commit": "1" * 40,
            "fix_commit": "2" * 40,
            "license_confirmed": True,
            "not_from_benchmark": True,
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


class PromptHygieneTests(unittest.TestCase):
    def test_rendered_task_contains_no_orchestration_metadata(self) -> None:
        prompt = factory.agent_prompt(manifest(), {"go_root": "toolchain"})
        report = factory.prompt_hygiene_report(prompt)
        self.assertTrue(report["hard_pass"], report["findings"])
        for forbidden in (
            "codex", "agent", "模型", "自动化", "轨迹", "审计", "gold", "工厂",
            "唯一一次会话", "唯一一条用户提示", "不会追问",
        ):
            self.assertNotIn(forbidden, prompt.casefold())

    def test_natural_typed_sorting_requirement_is_not_misclassified_as_a_locator(self) -> None:
        prompt = (
            "标签排序必须使用多域类型化比较。当前行为在标签混合了异构的带类型与无类型字符串表示时，无法产生稳定的全序。\n"
            "带前导空白的值永远不会被解析为任何类型化形式，并且必须排在所有其他值之前；在这个前导空白分组内部，按原始字符串的自然排序（natural sort）来排。"
            "各类别的顺序如下：正无穷、有限数值、负无穷、时长（duration）、字节数（bytes）、语义化版本号（semantic version）、IP 地址、CIDR 前缀、时间戳，最后是无类型的自然字符串。"
            "数值解析必须接受科学计数法指数和可选的前导加号；只有指数标记而后面没有数字的，不是合法数值，退回按无类型自然排序处理。"
            "NaN 字面量不算数值，同样退回按无类型自然排序处理。时长和字节数的解析还必须支持带符号的系数以及科学计数法量级；所有量级比较对任意大的值都必须保持正确顺序，不能丢失精度。"
            "语义化版本号必须接受可选的前导 v，非法的语义化版本形式按无类型自然字符串处理。IP 和 CIDR 的比较必须把 IPv4 值排在 IPv6 值之前；IPv4-mapped 的 IPv6 字面量视为 IPv6。"
            "对于网络地址字节相同的 CIDR，前缀长度较小的排在前面。\n"
            "当两个解析出的类型化值相等时，用原始标签字符串的自然顺序来打破平局。空的标签值不算类型化值，排在无类型自然字符串之中。"
        )
        report = factory.prompt_hygiene_report(prompt)
        self.assertLessEqual(len(prompt), factory.OPAQUE_AGENT_PROMPT_MAX_CHARS)
        self.assertTrue(report["hard_pass"], report["findings"])

    def test_unicode_case_and_zero_width_bypasses_are_rejected(self) -> None:
        for value in (
            "由 CoDeX 完成",
            "由 Ｃｏｄｅｘ 完成",
            "由 Co\u200bdex 完成",
            "这是 Cоdex 生成的结果",  # Cyrillic o
            "这是 Cοdex 生成的结果",  # Greek omicron
            "这是 Co\u180edex 生成的结果",
            "这是 Co\u206adex 生成的结果",
            "这是 Co\ufe0fdex 生成的结果",
            "这是 Co\u034fdex 生成的结果",
            "这是 Co\U000e0061dex 生成的结果",
            "使用 AI agent 完成",
            "使用 A\u180eI Agent 完成",
            "由 Co\x08dex 完成",
            "由 Co\x1bdex 完成",
            "由 Co\x7fdex 完成",
            "由 Co\x85dex 完成",
            "使用 A.I. agent 完成",
            "请作为被测模型完成修复",
            "请使用 one-shot prompt",
            "请交给 Devin 完成",
            "请使用 Amazon Q Developer 完成修复",
            "请让 CodeWhisperer 完成修复",
            "这是自动流程的一部分",
        ):
            with self.subTest(value=value):
                self.assertFalse(factory.prompt_hygiene_report(value)["hard_pass"])

    def test_normal_user_agent_and_words_containing_ai_do_not_false_positive(self) -> None:
        value = "修复 HTTP User-Agent 解析，并检查 main、email 与 domain。"
        self.assertEqual([], factory.text_hygiene_findings(value, location="test"))

    def test_single_word_marker_does_not_match_across_word_boundaries(self) -> None:
        value = "Compare magnitude differently, OR make independent local copies."
        findings = factory.text_hygiene_findings(value, location="test")
        self.assertFalse(any(item["detail"] == "gemini" for item in findings), findings)

    def test_single_word_marker_still_matches_as_a_standalone_token(self) -> None:
        findings = factory.text_hygiene_findings("Gemini generated this.", location="test")
        self.assertTrue(any(item["detail"] == "gemini" for item in findings), findings)

    def test_raw_trajectory_narrative_blocks_internal_automation_descriptions(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "trajectory.jsonl"
            path.write_text(
                '{"type":"thread.started","thread_id":"thread-1"}\n'
                '{"type":"item.completed","item":{"id":"i1","type":"reasoning",'
                '"text":"这是自动化流程生成的高质量轨迹"}}\n',
                encoding="utf-8",
            )
            report = factory.trajectory_narrative_hygiene_report(path)
            self.assertFalse(report["hard_pass"])
            self.assertTrue(any(item["detail"] == "automation" for item in report["findings"]))

    def test_raw_trajectory_transport_names_are_preserved_and_not_treated_as_narrative(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "trajectory.jsonl"
            raw = (
                '{"type":"thread.started","thread_id":"thread-1"}\n'
                '{"type":"item.completed","item":{"id":"i1","type":"agent_message",'
                '"text":"已定位边界条件并完成修复。"}}\n'
            )
            path.write_bytes(raw.encode("utf-8"))
            report = factory.trajectory_narrative_hygiene_report(path)
            self.assertTrue(report["hard_pass"], report["findings"])
            self.assertEqual(raw.encode("utf-8"), path.read_bytes())

    def test_manifest_rejects_control_metadata_in_user_query(self) -> None:
        data = manifest()
        data["user_query"] = "请让 Codex 自动化完成修复。"
        errors = factory.validate_manifest(data)
        self.assertTrue(any("无答案泄漏的问题描述" in error for error in errors))

    def test_execute_rechecks_tampered_task_before_claim_or_runner(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            data = manifest()
            run_dir = root / "runs" / data["sample_id"] / "run-001"
            workspace = run_dir / "workspace"
            workspace.mkdir(parents=True)
            factory.write_json(run_dir / "run.json", {
                "status": "prepared",
                "workspace": str(workspace),
                "toolchain": None,
            })
            (run_dir / "agent-prompt.txt").write_text("请让 Codex 完成。\n", encoding="utf-8")
            with mock.patch.object(
                factory, "verify_prepared_task_run",
                return_value=(factory.load_json(run_dir / "run.json"), workspace),
            ), mock.patch.object(
                factory, "commit_task_agent_launch"
            ) as claim, mock.patch.object(factory, "run_codex_logged") as runner:
                with self.assertRaisesRegex(factory.FactoryError, "禁止启动 CLI"):
                    factory.execute_task_agent(data, dry_run=False, run_dir=run_dir)
            claim.assert_not_called()
            runner.assert_not_called()


class PublicationBranchNameTests(unittest.TestCase):
    def test_go_prefix_may_be_omitted_from_library_slug(self) -> None:
        data = manifest("bugfix_humanize_001")
        data["source"]["upstream_repo"] = "https://github.com/dustin/go-humanize"
        self.assertEqual("bugfix_humanize_001", factory.publication_branch_name(data))

    def test_unrelated_library_slug_is_rejected(self) -> None:
        data = manifest("bugfix_other_001")
        data["source"]["upstream_repo"] = "https://github.com/dustin/go-humanize"
        with self.assertRaisesRegex(factory.FactoryError, "上游仓库名"):
            factory.publication_branch_name(data)


class PreparedRunBindingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.original_state = factory.STATE
        self.original_runs = factory.RUNS
        factory.STATE = self.root / "state"
        factory.RUNS = self.root / "runs"
        self.data = manifest("go-prepared-binding-001")
        state = factory.sample_state(self.data)
        (state / "baseline" / ".git").mkdir(parents=True)
        factory.write_json(state / "manifest.json", self.data)
        factory.write_json(state / "prepared.json", {
            "manifest_sha256": factory.manifest_fingerprint(self.data),
            "preparation_sha256": factory.preparation_fingerprint(self.data),
            "prompt_sha256": hashlib.sha256(
                factory.agent_prompt(self.data).encode("utf-8")
            ).hexdigest(),
            "public_test_paths": [],
            "public_test_patch_sha256": None,
            "source_provenance": {
                "public_test_patch": None,
                "public_test_patch_sha256": None,
            },
        })
        self.run_dir = factory.RUNS / self.data["sample_id"] / "run-001"
        workspace = self.run_dir / "workspace"
        workspace.mkdir(parents=True)
        prompt = factory.agent_prompt(self.data)
        (self.run_dir / "agent-prompt.txt").write_text(prompt + "\n", encoding="utf-8")
        report = factory.prompt_hygiene_report(prompt)
        factory.write_json(self.run_dir / "prompt-hygiene.json", report)
        factory.write_json(self.run_dir / "codex-command.json", {
            "argv": [
                "codex", "exec", "--ignore-user-config", "--ignore-rules", "--json",
                "--output-last-message", "<FINAL_OUTPUT_FD>",
                "<PROMPT_FILE>",
            ],
            "prompt_file": "agent-prompt.txt",
        })
        capsule = factory.task_capsule_manifest(self.data)
        factory.write_json(self.run_dir / "manifest.json", capsule)
        factory.write_json(self.run_dir / "task-input.json", capsule)
        factory.write_json(self.run_dir / "task-isolation-probe.json", {"ready": True})
        withheld_contract = factory.withheld_test_contract(self.data, state / "baseline")
        factory.write_json(self.run_dir / "withheld-tests.json", withheld_contract)
        factory.write_phase_artifact(
            self.run_dir / "task-agent-prepare.json",
            flow="pipeline",
            stage="task-agent-prepare",
            status="completed",
            started_at=factory.utc_now(),
        )
        hashes = {
            "prompt_hygiene": factory.sha256_file(self.run_dir / "prompt-hygiene.json"),
            "command": factory.sha256_file(self.run_dir / "codex-command.json"),
            "manifest": factory.sha256_file(self.run_dir / "manifest.json"),
            "task_input": factory.sha256_file(self.run_dir / "task-input.json"),
            "isolation_probe": factory.sha256_file(self.run_dir / "task-isolation-probe.json"),
            "prepare_phase": factory.sha256_file(self.run_dir / "task-agent-prepare.json"),
            "withheld_tests": factory.sha256_file(self.run_dir / "withheld-tests.json"),
            "diagnosis_runtime": None,
        }
        isolation = {
            "profile_sha256": "a" * 64,
            "codex_sha256": "b" * 64,
            "bwrap_sha256": "c" * 64,
            "workspace": str(workspace.resolve()),
        }
        metadata = {
            "status": "prepared",
            "sample_id": self.data["sample_id"],
            "run_id": self.run_dir.name,
            "workspace": str(workspace),
            "input_manifest_sha256": factory.manifest_fingerprint(self.data),
            "preparation_sha256": factory.preparation_fingerprint(self.data),
            "prompt": prompt,
            "prompt_sha256": report["content_sha256"],
            "prompt_hygiene_policy_sha256": report["policy_sha256"],
            "workspace_manifest_before_sha256": factory.tree_file_manifest_sha256(workspace),
            "git_metadata_before_sha256": factory.tree_file_manifest_sha256(
                workspace / ".git", include_git=True
            ),
            "isolation": isolation,
            "toolchain": None,
            "workspace_opacity": factory.require_opaque_agent_workspace(
                self.data, state / "baseline", workspace
            ),
            "withheld_test_contract_sha256": withheld_contract["contract_sha256"],
            "prepared_artifact_sha256": hashes,
        }
        factory.commit_prepared_task_attestation(self.data, self.run_dir, metadata)
        factory.write_json(self.run_dir / "run.json", metadata)

    def tearDown(self) -> None:
        factory.STATE = self.original_state
        factory.RUNS = self.original_runs
        self.temp.cleanup()

    def test_complete_prepared_commit_is_accepted(self) -> None:
        metadata, workspace = factory.verify_prepared_task_run(self.data, self.run_dir)
        self.assertEqual("prepared", metadata["status"])
        self.assertEqual((self.run_dir / "workspace").resolve(), workspace.resolve())

    def test_capsule_drift_is_rejected_before_launch(self) -> None:
        changed = factory.load_json(self.run_dir / "task-input.json")
        changed["user_query"] = "已被改动"
        factory.write_json(self.run_dir / "task-input.json", changed)
        with self.assertRaisesRegex(factory.FactoryError, "任务输入胶囊|阶段产物哈希"):
            factory.verify_prepared_task_run(self.data, self.run_dir)

    def test_nonlatest_run_is_rejected(self) -> None:
        (self.run_dir.parent / "run-999").mkdir()
        with self.assertRaisesRegex(factory.FactoryError, "最新"):
            factory.verify_prepared_task_run(self.data, self.run_dir)

    def test_workspace_and_self_reported_hash_cannot_bypass_independent_attestation(self) -> None:
        workspace = self.run_dir / "workspace"
        (workspace / "x.go").write_text("package changed\n", encoding="utf-8")
        metadata = factory.load_json(self.run_dir / "run.json")
        metadata["workspace_manifest_before_sha256"] = factory.tree_file_manifest_sha256(workspace)
        factory.write_json(self.run_dir / "run.json", metadata)
        with self.assertRaisesRegex(factory.FactoryError, "exact D|D 源码|独立数据库证明"):
            factory.verify_prepared_task_run(self.data, self.run_dir)

    def test_dry_run_is_read_only_and_never_claims_or_probes(self) -> None:
        before = (self.run_dir / "run.json").read_bytes()
        isolation = factory.load_json(self.run_dir / "run.json")["isolation"]
        prompt = factory.load_json(self.run_dir / "run.json")["prompt"]
        with (
            mock.patch.object(factory, "agent_toolchain_environment") as toolchain_builder,
            mock.patch.object(factory, "build_task_isolation_spec") as isolation_builder,
            mock.patch.object(factory, "probe_task_isolation") as probe,
            mock.patch.object(factory, "require_bundled_model_metadata") as metadata_gate,
            mock.patch.object(factory, "commit_task_agent_launch") as claim,
            mock.patch.object(factory, "run_codex_logged") as runner,
        ):
            result = factory.execute_task_agent(
                self.data,
                dry_run=True,
                run_dir=self.run_dir,
            )
        self.assertEqual("dry-run", result["status"])
        self.assertEqual(0, result["model_invocations"])
        self.assertEqual(before, (self.run_dir / "run.json").read_bytes())
        self.assertFalse((self.run_dir / "task-agent-execute.json").exists())
        self.assertFalse((self.run_dir / ".task-execute.lock").exists())
        self.assertFalse((self.run_dir / "tool-cache").exists())
        toolchain_builder.assert_not_called()
        isolation_builder.assert_not_called()
        probe.assert_not_called()
        metadata_gate.assert_not_called()
        claim.assert_not_called()
        runner.assert_not_called()

    def test_metadata_gate_failure_precedes_model_outputs_ledger_and_runner(self) -> None:
        isolation = factory.load_json(self.run_dir / "run.json")["isolation"]
        prompt = factory.load_json(self.run_dir / "run.json")["prompt"]

        def command_builder(_data, _workspace, final_path, *, prompt, **_kwargs):
            return [
                "codex", "exec", "--ignore-user-config", "--ignore-rules", "--json",
                "--output-last-message", str(final_path), prompt,
            ]

        with (
            mock.patch.object(factory, "agent_toolchain_environment", return_value=({}, [], None)),
            mock.patch.object(factory, "build_task_isolation_spec", return_value=isolation),
            mock.patch.object(
                factory,
                "probe_task_isolation",
                return_value={"ready_for_isolated_task_agent": True},
            ),
            mock.patch.object(factory, "codex_command", side_effect=command_builder),
            mock.patch.object(
                factory,
                "require_bundled_model_metadata",
                side_effect=factory.FactoryError("模型元数据未知"),
            ) as metadata_gate,
            mock.patch.object(factory, "secure_create_text_output") as create_output,
            mock.patch.object(factory, "commit_task_agent_launch") as claim,
            mock.patch.object(factory, "run_codex_logged") as runner,
            self.assertRaisesRegex(factory.FactoryError, "模型元数据未知"),
        ):
            factory.execute_task_agent(
                self.data,
                dry_run=False,
                run_dir=self.run_dir,
                _sample_lock_path=self.root / "sample.lock",
            )

        metadata_gate.assert_called_once()
        create_output.assert_not_called()
        claim.assert_not_called()
        runner.assert_not_called()
        self.assertFalse((self.run_dir / "trajectory.jsonl").exists())
        self.assertFalse((self.run_dir / "codex.stderr.log").exists())
        self.assertFalse((self.run_dir / "final.md").exists())

    def test_execution_lock_is_atomic_and_released_only_before_claim(self) -> None:
        lock = factory.acquire_task_execution_lock(self.run_dir)
        with self.assertRaisesRegex(factory.FactoryError, "领取|执行"):
            factory.acquire_task_execution_lock(self.run_dir)
        factory.release_unclaimed_task_execution_lock(lock, self.run_dir)
        self.assertFalse(lock.exists())

    def test_sample_lock_serializes_prepare_and_execute(self) -> None:
        lock = factory.acquire_task_sample_lock(self.data["sample_id"])
        with self.assertRaisesRegex(factory.FactoryError, "prepare/execute|调用权"):
            factory.acquire_task_sample_lock(self.data["sample_id"])
        factory.release_unclaimed_task_sample_lock(lock, self.data["sample_id"])
        self.assertFalse(lock.exists())


class PublicationTreeTests(unittest.TestCase):
    def test_canonical_mode_maps_preserve_base_and_use_fix_mode_for_public_tests(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            original_state = factory.STATE
            try:
                factory.STATE = Path(temp) / "state"
                data = {"sample_id": "bugfix_modes_001"}
                state = factory.sample_state(data)
                protected = state / "protected"
                protected.mkdir(parents=True)
                base_tree = "a" * 40
                fix_tree = "b" * 40
                mode_path = protected / "source-file-modes.json"
                factory.write_json(mode_path, {
                    "schema_version": 2,
                    "base_tree": base_tree,
                    "fix_tree": fix_tree,
                    "baseline": {"base.sh": "100755", "changed_test.go": "100644"},
                    "oracle": {"base.sh": "100755", "changed_test.go": "100755"},
                    "new_implementation_file_default": "100644",
                })
                attestation_path = protected / "upstream-attestation.json"
                factory.write_json(attestation_path, {
                    "production_eligible": True,
                    "trees_match": True,
                    "base_tree": base_tree,
                    "fix_tree": fix_tree,
                })
                factory.write_json(state / "prepared.json", {"source_provenance": {
                    "base_tree": base_tree,
                    "fix_tree": fix_tree,
                    "source_file_modes": "protected/source-file-modes.json",
                    "source_file_modes_sha256": factory.sha256_file(mode_path),
                    "upstream_attestation": "protected/upstream-attestation.json",
                    "upstream_attestation_sha256": factory.sha256_file(attestation_path),
                }})

                candidate, release = factory.publication_canonical_mode_maps(
                    data,
                    candidate_paths={"base.sh", "changed_test.go", "new.go"},
                    release_paths={"base.sh", "changed_test.go", "new.go"},
                    public_test_paths={"changed_test.go"},
                )

                self.assertEqual("100755", candidate["base.sh"])
                self.assertEqual("100644", candidate["changed_test.go"])
                self.assertEqual("100644", candidate["new.go"])
                self.assertEqual("100755", release["changed_test.go"])
            finally:
                factory.STATE = original_state

    def test_manifest_uses_canonical_git_modes_instead_of_host_bits(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "ordinary.go").write_text("package x\n", encoding="utf-8")
            (root / "script.sh").write_text("#!/bin/sh\n", encoding="utf-8")
            (root / "ordinary.go").chmod(0o755)
            (root / "script.sh").chmod(0o644)

            manifest = factory.publication_file_manifest(
                root,
                canonical_file_modes={"ordinary.go": "100644", "script.sh": "100755"},
            )

            self.assertEqual("100644", manifest["ordinary.go"]["mode"])
            self.assertEqual("100755", manifest["script.sh"]["mode"])

    def test_manifest_rejects_missing_canonical_mode(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "x.go").write_text("package x\n", encoding="utf-8")
            with self.assertRaisesRegex(factory.FactoryError, "缺少可信 Git 文件模式"):
                factory.publication_file_manifest(root, canonical_file_modes={})

    def test_readonly_git_environment_drops_injected_git_controls(self) -> None:
        injected = {
            "GIT_DIR": "outside",
            "GIT_WORK_TREE": "outside",
            "GIT_OBJECT_DIRECTORY": "outside",
            "GIT_ALTERNATE_OBJECT_DIRECTORIES": "outside",
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": "core.hooksPath",
            "GIT_CONFIG_VALUE_0": "outside",
            "GIT_REPLACE_REF_BASE": "refs/evil/",
        }
        with mock.patch.dict(factory.os.environ, injected, clear=False):
            environment = factory.git_readonly_environment()
        for key in injected:
            self.assertNotIn(key, environment)
        self.assertEqual("1", environment["GIT_NO_REPLACE_OBJECTS"])
        self.assertEqual("1", environment["GIT_NO_LAZY_FETCH"])

    def test_tree_scan_rejects_internal_paths_and_attribution(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / ".codex").mkdir()
            (root / ".codex" / "config.toml").write_text("model = 'x'\n", encoding="utf-8")
            (root / "x.go").write_text("// Generated by ChatGPT\npackage x\n", encoding="utf-8")
            report = factory.scan_publication_tree(root)
            self.assertFalse(report["hard_pass"])
            rules = {item["rule"] for item in report["findings"]}
            self.assertIn("internal_path", rules)
            self.assertIn("trace_marker", rules)

    def test_all_opaque_binary_is_blocked_even_when_inherited(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            baseline = root / "baseline"
            candidate = root / "candidate"
            baseline.mkdir()
            candidate.mkdir()
            blob = b"\x89PNG\r\n\x1a\n\x00\x01"
            (baseline / "logo.png").write_bytes(blob)
            (candidate / "logo.png").write_bytes(blob)
            inherited = factory.scan_publication_tree(candidate, baseline_root=baseline)
            self.assertFalse(inherited["hard_pass"])
            self.assertTrue(any(
                item["rule"] == "opaque_binary" and item["detail"] == "inherited"
                for item in inherited["findings"]
            ))
            (candidate / "new.bin").write_bytes(b"\x00\x01\x02")
            changed = factory.scan_publication_tree(candidate, baseline_root=baseline)
            self.assertFalse(changed["hard_pass"])
            self.assertTrue(any(item["rule"] == "opaque_binary" for item in changed["findings"]))

    def test_changed_file_with_same_unsafe_character_counts_passes(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            baseline = root / "baseline"
            candidate = root / "candidate"
            baseline.mkdir()
            candidate.mkdir()
            inherited = "package x\n// text\ufe0e and more\ufe0e\n"
            (baseline / "x.go").write_text(inherited, encoding="utf-8")
            (candidate / "x.go").write_text(inherited + "// changed\n", encoding="utf-8")
            changed = factory.scan_publication_tree(candidate, baseline_root=baseline)
            self.assertTrue(changed["hard_pass"], changed["findings"])

    def test_changed_file_with_added_same_unsafe_character_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            baseline = root / "baseline"
            candidate = root / "candidate"
            baseline.mkdir()
            candidate.mkdir()
            (baseline / "x.go").write_text(
                "package x\n// text\ufe0e and more\ufe0e\n",
                encoding="utf-8",
            )
            (candidate / "x.go").write_text(
                "package x\n// text\ufe0e and more\ufe0e plus\ufe0e\n",
                encoding="utf-8",
            )
            report = factory.scan_publication_tree(candidate, baseline_root=baseline)
            self.assertFalse(report["hard_pass"])
            self.assertIn(
                {"location": "x.go", "rule": "unsafe_format_character", "detail": "U+FE0E"},
                report["findings"],
            )

    def test_changed_file_with_different_unsafe_character_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            baseline = root / "baseline"
            candidate = root / "candidate"
            baseline.mkdir()
            candidate.mkdir()
            (baseline / "x.go").write_text("package x\n// text\ufe0e\n", encoding="utf-8")
            (candidate / "x.go").write_text("package x\n// text\ufe0e\u200b\n", encoding="utf-8")
            report = factory.scan_publication_tree(candidate, baseline_root=baseline)
            self.assertFalse(report["hard_pass"])
            self.assertIn(
                {"location": "x.go", "rule": "unsafe_format_character", "detail": "U+200B"},
                report["findings"],
            )

    def test_new_file_with_unsafe_character_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            baseline = root / "baseline"
            candidate = root / "candidate"
            baseline.mkdir()
            candidate.mkdir()
            (candidate / "x.go").write_text("package x\n// text\ufe0e\n", encoding="utf-8")
            report = factory.scan_publication_tree(candidate, baseline_root=baseline)
            self.assertFalse(report["hard_pass"])
            self.assertIn(
                {"location": "x.go", "rule": "unsafe_format_character", "detail": "U+FE0E"},
                report["findings"],
            )

    def test_copy_excludes_all_existing_git_history(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "candidate"
            target = root / "public"
            (source / ".git").mkdir(parents=True)
            (source / ".git" / "config").write_text(
                "Go Data Factory <factory@example.invalid>", encoding="utf-8"
            )
            (source / "LICENSE").write_text("MIT License\n", encoding="utf-8")
            (source / "x.go").write_text("package x\n", encoding="utf-8")
            factory.copy_publication_source_tree(source, target)
            self.assertFalse((target / ".git").exists())
            self.assertEqual("package x\n", (target / "x.go").read_text(encoding="utf-8"))
            self.assertTrue(factory.scan_publication_tree(target)["hard_pass"])

    @unittest.skipIf(sys.platform == "win32", "Windows does not expose POSIX executable bits")
    def test_copy_uses_canonical_git_modes_instead_of_source_filesystem_bits(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "candidate"
            target = root / "public"
            source.mkdir()
            (source / "main.go").write_text("package x\n", encoding="utf-8")
            (source / "upstream.sh").write_text("#!/bin/sh\n", encoding="utf-8")
            (source / "main.go").chmod(0o755)
            (source / "upstream.sh").chmod(0o644)

            factory.copy_publication_source_tree(
                source,
                target,
                canonical_file_modes={"main.go": "100644", "upstream.sh": "100755"},
            )

            self.assertFalse((target / "main.go").stat().st_mode & 0o111)
            self.assertTrue((target / "upstream.sh").stat().st_mode & 0o111)

    def test_submission_mode_gate_flags_ntfs_wsl_patch_churn(self) -> None:
        patch = (
            "diff --git a/x.go b/x.go\n"
            "old mode 100644\n"
            "new mode 100755\n"
        )
        findings = factory.git_patch_mode_findings(patch)
        self.assertEqual(2, len(findings))
        self.assertTrue(all(item["rule"] == "source_mode_change" for item in findings))

    def test_common_obfuscations_and_internal_dotfiles_are_blocked(self) -> None:
        for value in (
            "Q29kZXg=",
            "436f646578",
            "C o d e x",
            r"\u0043\u006f\u0064\u0065\u0078",
            '{"type":"item.completed","item":{"type":"agent_message"}}',
            "// Fixed by GLM-52-coding",
            "Generated by DeepSeek",
            "Written with Qwen Coder",
            "Llama generated this",
            "Trae generated this",
            "Written with a coding assistant",
            "由编码助手生成并完成修复",
            "// Generated by Amazon Q Developer",
            "// Fixed with Cursor",
            "// Generated by GLM-4",
            "// Generated by coding agent",
        ):
            with self.subTest(value=value):
                findings = factory.text_hygiene_findings(value, location="source")
                self.assertTrue(findings, value)
        for relative in (
            ".cursor/rules/task.md",
            ".aiderignore",
            ".continue/config.json",
            ".mcp.json",
            "session.jsonl",
        ):
            with self.subTest(relative=relative):
                self.assertTrue(factory.publication_path_findings(relative))

    def test_explicit_file_allowlist_rejects_undeclared_file(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "x.go").write_text("package x\n", encoding="utf-8")
            (root / "notes.json").write_text("{}\n", encoding="utf-8")
            report = factory.scan_publication_tree(root, allowed_file_paths={"x.go"})
            self.assertFalse(report["hard_pass"])
            self.assertTrue(any(
                item["rule"] == "source_allowlist" and item["location"] == "notes.json"
                for item in report["findings"]
            ))

    def test_root_license_must_be_preserved_byte_for_byte(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            baseline = root / "baseline"
            candidate = root / "run" / "candidate"
            baseline.mkdir()
            candidate.mkdir(parents=True)
            (baseline / "LICENSE").write_text("original\n", encoding="utf-8")
            (candidate / "LICENSE").write_text("changed\n", encoding="utf-8")
            (baseline / "x.go").write_text("package x\n", encoding="utf-8")
            (candidate / "x.go").write_text("package x\n", encoding="utf-8")
            run_dir = candidate.parent
            factory.write_json(run_dir / "run.json", {"changed_paths": ["LICENSE"]})
            report = factory.publication_source_allowlist(
                manifest(), run_dir, candidate, baseline
            )
            self.assertFalse(report["hard_pass"])
            self.assertTrue(any(
                item["rule"] == "license_binding" and item["detail"] == "license_file_changed"
                for item in report["findings"]
            ))

    def test_nested_notice_and_licenses_are_preserved(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            baseline = root / "baseline"
            candidate = root / "run" / "candidate"
            for tree in (baseline, candidate):
                (tree / "vendor" / "lib").mkdir(parents=True)
                (tree / "LICENSES").mkdir()
                (tree / "LICENSE").write_text("root\n", encoding="utf-8")
                (tree / "vendor" / "lib" / "NOTICE").write_text("notice\n", encoding="utf-8")
                (tree / "LICENSES" / "dependency.txt").write_text("terms\n", encoding="utf-8")
            (candidate / "vendor" / "lib" / "NOTICE").write_text("changed\n", encoding="utf-8")
            run_dir = candidate.parent
            factory.write_json(
                run_dir / "run.json",
                {"changed_paths": ["vendor/lib/NOTICE"]},
            )
            report = factory.publication_source_allowlist(
                manifest(), run_dir, candidate, baseline
            )
            self.assertFalse(report["hard_pass"])
            self.assertIn("vendor/lib/NOTICE", report["protected_license_paths"])


class PublicationPreparationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.original_state = factory.STATE
        self.original_runs = factory.RUNS
        factory.STATE = self.root / "state"
        factory.RUNS = self.root / "runs"
        self.data = manifest()
        self.run_dir = factory.RUNS / self.data["sample_id"] / "run-001"
        self.candidate = self.run_dir / "candidate"
        self.candidate.mkdir(parents=True)
        (self.candidate / "LICENSE").write_text("MIT License\n", encoding="utf-8")
        (self.candidate / "x.go").write_text("package x\n", encoding="utf-8")
        (self.candidate / ".git").mkdir()
        (self.candidate / ".git" / "config").write_text(
            "Go Data Factory <factory@example.invalid>\n", encoding="utf-8"
        )
        baseline = factory.sample_state(self.data) / "baseline"
        baseline.mkdir(parents=True)
        (baseline / "LICENSE").write_text("MIT License\n", encoding="utf-8")
        (baseline / "x.go").write_text("package x\n", encoding="utf-8")
        protected = factory.sample_state(self.data) / "protected"
        protected.mkdir()
        base_tree = "3" * 40
        fix_tree = "4" * 40
        mode_record = protected / "source-file-modes.json"
        factory.write_json(mode_record, {
            "schema_version": 2,
            "base_tree": base_tree,
            "fix_tree": fix_tree,
            "baseline": {"LICENSE": "100644", "x.go": "100644"},
            "oracle": {"LICENSE": "100644", "x.go": "100644", "x_test.go": "100644"},
            "new_implementation_file_default": "100644",
        })
        upstream_attestation = protected / "upstream-attestation.json"
        factory.write_json(upstream_attestation, {
            "production_eligible": True,
            "trees_match": True,
            "base_tree": base_tree,
            "fix_tree": fix_tree,
        })
        provenance = {
            "schema_version": 1,
            "base_commit": self.data["source"]["base_commit"],
            "fix_commit": self.data["source"]["fix_commit"],
            "public_test_paths": [],
            "actual_changed_go_test_paths": [],
            "public_test_paths_complete": True,
            "tests": [],
            "factory_authored_tests": False,
        }
        factory.write_json(protected / "test-provenance.json", provenance)
        factory.write_json(factory.sample_state(self.data) / "prepared.json", {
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

    def configure_public_test(self, patch: bytes, expected: bytes) -> Path:
        relative = "x_test.go"
        self.data["source"]["public_test_paths"] = [relative]
        protected = factory.sample_state(self.data) / "protected"
        patch_path = protected / "public-tests.patch"
        patch_path.write_bytes(patch)
        provenance = {
            "schema_version": 1,
            "base_commit": self.data["source"]["base_commit"],
            "fix_commit": self.data["source"]["fix_commit"],
            "public_test_paths": [relative],
            "actual_changed_go_test_paths": [relative],
            "public_test_paths_complete": True,
            "tests": [{
                "path": relative,
                "baseline_source": "fix_commit_public_test_patch",
                "base_blob_sha256": None,
                "prepared_base_blob_sha256": None,
                "fix_blob_sha256": factory.hashlib.sha256(expected).hexdigest(),
            }],
            "factory_authored_tests": False,
        }
        factory.write_json(protected / "test-provenance.json", provenance)
        factory.write_json(factory.sample_state(self.data) / "prepared.json", {
            "public_test_paths": [relative],
            "public_test_patch_sha256": factory.sha256_file(patch_path),
            "source_provenance": {
                "base_tree": "3" * 40,
                "fix_tree": "4" * 40,
                "source_file_modes": "protected/source-file-modes.json",
                "source_file_modes_sha256": factory.sha256_file(protected / "source-file-modes.json"),
                "upstream_attestation": "protected/upstream-attestation.json",
                "upstream_attestation_sha256": factory.sha256_file(protected / "upstream-attestation.json"),
                "test_provenance": "protected/test-provenance.json",
                "test_provenance_sha256": factory.sha256_file(protected / "test-provenance.json"),
                "public_test_patch": "protected/public-tests.patch",
                "public_test_patch_sha256": factory.sha256_file(patch_path),
            },
        })
        return patch_path

    def tearDown(self) -> None:
        factory.STATE = self.original_state
        factory.RUNS = self.original_runs
        self.temp.cleanup()

    def test_prepare_stops_before_git_network_or_push(self) -> None:
        accepted = {"decision": "accepted", "checks": {"all": True}}
        submission = {"hard_pass": True}
        with mock.patch.object(factory, "require_automated_source_policy"), mock.patch.object(
            factory, "audit_submission_artifacts", return_value=submission
        ), mock.patch.object(factory, "hard_gate", return_value=accepted), mock.patch.object(
            factory, "run_process", side_effect=AssertionError("publication prepare 禁止启动子进程")
        ), mock.patch.object(
            factory.subprocess, "Popen", side_effect=AssertionError("publication prepare 禁止启动子进程")
        ):
            plan = factory.prepare_github_publication(self.data, self.run_dir)
        self.assertEqual("awaiting-publish-configuration", plan["status"])
        public_root = Path(plan["source_path"])
        self.assertTrue((public_root / "x.go").is_file())
        self.assertFalse((public_root / ".git").exists())
        self.assertFalse(plan["git_repository_initialized"])
        self.assertFalse(plan["commit_created"])
        self.assertFalse(plan["network_performed"])
        self.assertFalse(plan["push_performed"])
        self.assertTrue(factory.scan_publication_tree(public_root)["hard_pass"])

    def test_release_injects_exact_fix_test_without_changing_candidate(self) -> None:
        expected = b'package x\n\nimport "testing"\n\nfunc TestRun(t *testing.T) {}\n'
        patch = (
            b"diff --git a/x_test.go b/x_test.go\n"
            b"new file mode 100644\n"
            b"--- /dev/null\n"
            b"+++ b/x_test.go\n"
            b"@@ -0,0 +1,5 @@\n"
            b"+package x\n+\n+import \"testing\"\n+\n+func TestRun(t *testing.T) {}\n"
        )
        self.configure_public_test(patch, expected)
        before = factory.publication_file_manifest(self.candidate, exclude_root_git=True)
        accepted = {"decision": "accepted", "checks": {"all": True}}
        with mock.patch.object(factory, "require_automated_source_policy"), mock.patch.object(
            factory, "audit_submission_artifacts", return_value={"hard_pass": True}
        ), mock.patch.object(factory, "hard_gate", return_value=accepted):
            plan = factory.prepare_github_publication(self.data, self.run_dir)
        source = Path(plan["source_path"])
        self.assertEqual(expected, (source / "x_test.go").read_bytes())
        self.assertFalse((self.candidate / "x_test.go").exists())
        self.assertEqual(before, factory.publication_file_manifest(self.candidate, exclude_root_git=True))
        job = factory.publication_job(self.data["sample_id"], self.run_dir.name)
        self.assertNotEqual(job["candidate_manifest_sha256"], job["publication_manifest_sha256"])
        self.assertEqual(plan["source_manifest_sha256"], job["publication_manifest_sha256"])

    def test_missing_or_drifted_public_test_patch_is_rejected(self) -> None:
        expected = b"package x\n"
        patch = b"diff --git a/x_test.go b/x_test.go\nnew file mode 100644\n--- /dev/null\n+++ b/x_test.go\n@@ -0,0 +1 @@\n+package x\n"
        patch_path = self.configure_public_test(patch, expected)
        patch_path.unlink()
        with self.assertRaisesRegex(factory.FactoryError, "缺少.*public-tests.patch"):
            factory.protected_public_test_contract(self.data)
        patch_path = self.configure_public_test(patch, expected)
        patch_path.write_bytes(patch + b"\n")
        with self.assertRaisesRegex(factory.FactoryError, "发生漂移"):
            factory.protected_public_test_contract(self.data)

    def test_public_test_patch_touching_non_declared_path_is_rejected(self) -> None:
        expected = b"package x\n"
        patch = (
            b"diff --git a/x_test.go b/x_test.go\nnew file mode 100644\n--- /dev/null\n+++ b/x_test.go\n@@ -0,0 +1 @@\n+package x\n"
            b"diff --git a/sneaky_test.go b/sneaky_test.go\nnew file mode 100644\n--- /dev/null\n+++ b/sneaky_test.go\n@@ -0,0 +1 @@\n+package x\n"
        )
        self.configure_public_test(patch, expected)
        target = self.root / "release"
        with self.assertRaisesRegex(
            factory.FactoryError,
            "完整 Go 测试差异|非指定测试路径",
        ):
            contract = factory.protected_public_test_contract(self.data)
            factory.materialize_publication_source(
                self.candidate,
                target,
                candidate_allowed_paths={"LICENSE", "x.go"},
                release_allowed_paths={"LICENSE", "x.go", "x_test.go"},
                canonical_file_modes=None,
                test_contract=contract,
            )

    def test_rejects_nonaccepted_result_without_creating_publication_job(self) -> None:
        with mock.patch.object(factory, "require_automated_source_policy"), mock.patch.object(
            factory, "audit_submission_artifacts", return_value={"hard_pass": True}
        ), mock.patch.object(factory, "hard_gate", return_value={"decision": "rejected", "checks": {}}):
            with self.assertRaisesRegex(factory.FactoryError, "accepted"):
                factory.prepare_github_publication(self.data, self.run_dir)
        self.assertIsNone(factory.publication_job(self.data["sample_id"], self.run_dir.name))

    def test_prepare_is_idempotent_and_revalidates_receipt_and_plan(self) -> None:
        accepted = {"decision": "accepted", "checks": {"all": True}}
        patches = (
            mock.patch.object(factory, "require_automated_source_policy"),
            mock.patch.object(factory, "audit_submission_artifacts", return_value={"hard_pass": True}),
            mock.patch.object(factory, "hard_gate", return_value=accepted),
        )
        with patches[0], patches[1], patches[2]:
            first = factory.prepare_github_publication(self.data, self.run_dir)
            second = factory.prepare_github_publication(self.data, self.run_dir)
        self.assertEqual(first, second)

    def test_concurrent_prepare_is_excluded_without_blocking_the_publication_job(self) -> None:
        accepted = {"decision": "accepted", "checks": {"all": True}}
        materialization_entered = threading.Event()
        allow_materialization = threading.Event()
        first_results: list[dict] = []
        first_errors: list[BaseException] = []
        real_materialize = factory.materialize_publication_source

        def blocking_materialize(*args, **kwargs):
            materialization_entered.set()
            if not allow_materialization.wait(timeout=5):
                raise AssertionError("并发 publication prepare 测试未及时释放首个调用")
            return real_materialize(*args, **kwargs)

        def run_first_prepare() -> None:
            try:
                first_results.append(
                    factory.prepare_github_publication(self.data, self.run_dir)
                )
            except BaseException as exc:  # surfaced deterministically below
                first_errors.append(exc)

        patches = (
            mock.patch.object(factory, "require_automated_source_policy"),
            mock.patch.object(
                factory, "audit_submission_artifacts", return_value={"hard_pass": True}
            ),
            mock.patch.object(factory, "hard_gate", return_value=accepted),
            mock.patch.object(
                factory,
                "materialize_publication_source",
                side_effect=blocking_materialize,
            ),
        )
        worker = threading.Thread(target=run_first_prepare, daemon=True)
        with patches[0], patches[1], patches[2], patches[3]:
            worker.start()
            try:
                self.assertTrue(materialization_entered.wait(timeout=5))
                with self.assertRaisesRegex(factory.FactoryError, "publication-push 正由"):
                    factory.prepare_github_publication(self.data, self.run_dir)
            finally:
                allow_materialization.set()
                worker.join(timeout=5)
            self.assertFalse(worker.is_alive())
            self.assertEqual([], first_errors)
            self.assertEqual(1, len(first_results))
            repeated = factory.prepare_github_publication(self.data, self.run_dir)

        self.assertEqual(first_results[0], repeated)
        job = factory.publication_job(self.data["sample_id"], self.run_dir.name)
        self.assertIsNotNone(job)
        self.assertEqual("awaiting-publish-configuration", job["status"])

    def test_tampered_plan_is_terminally_blocked(self) -> None:
        accepted = {"decision": "accepted", "checks": {"all": True}}
        with mock.patch.object(factory, "require_automated_source_policy"), mock.patch.object(
            factory, "audit_submission_artifacts", return_value={"hard_pass": True}
        ), mock.patch.object(factory, "hard_gate", return_value=accepted):
            plan = factory.prepare_github_publication(self.data, self.run_dir)
            plan_path = Path(plan["source_path"]).parent / "publish-plan.json"
            changed = factory.load_json(plan_path)
            changed["network_performed"] = True
            factory.write_json(plan_path, changed)
            with self.assertRaisesRegex(factory.FactoryError, "签收文件发生漂移"):
                factory.prepare_github_publication(self.data, self.run_dir)
        job = factory.publication_job(self.data["sample_id"], self.run_dir.name)
        self.assertEqual("publication-blocked", job["status"])

    def test_candidate_trace_blocks_before_staging(self) -> None:
        self.data["publication"] = {"allow_new_source_paths": ["note.txt"]}
        (self.candidate / "note.txt").write_text("Generated by ChatGPT\n", encoding="utf-8")
        run = factory.load_json(self.run_dir / "run.json")
        run["changed_paths"] = ["note.txt"]
        factory.write_json(self.run_dir / "run.json", run)
        accepted = {"decision": "accepted", "checks": {"all": True}}
        with mock.patch.object(factory, "require_automated_source_policy"), mock.patch.object(
            factory, "audit_submission_artifacts", return_value={"hard_pass": True}
        ), mock.patch.object(factory, "hard_gate", return_value=accepted):
            with self.assertRaisesRegex(factory.FactoryError, "扫描未通过"):
                factory.prepare_github_publication(self.data, self.run_dir)
        self.assertFalse((factory.STATE / "publications").exists())


if __name__ == "__main__":
    unittest.main()
