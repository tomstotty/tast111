from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from production_v2.inventory import (
    InventoryError,
    TaskInventory,
    evaluate_authoring_candidate,
    load_authoring_policy,
)
from production_v2.policy import PolicyError, load_policy
from production_v2.runner import FilesystemCopyRunner, RunnerError, validate_direct_go_test
from production_v2.trajectory import summarize_normalized_events
from production_v2.workflow import WorkflowError, WorkflowStore


ROOT = Path(__file__).resolve().parents[1]


def windows_evidence(repository: str, base: str, fix: str) -> dict[str, object]:
    authoring_policy = load_authoring_policy(
        ROOT / "config" / "windows-offline-authoring-policy.json"
    )
    return {
        "windows_compatibility": {
            "schema_version": 1,
            "kind": "windows_candidate_decision",
            "target_os": "windows",
            "decision": "accepted",
            "eligible": True,
            "candidate": {
                "repository": repository,
                "base_commit": base,
                "fix_commit": fix,
            },
            "evidence_sha256": "c" * 64,
            "policy_sha256": "d" * 64,
        },
        "authoring_policy": evaluate_authoring_candidate(
            repository=repository,
            base_commit=base,
            fix_commit=fix,
            license_spdx="MIT",
            license_evidence_sha256="e" * 64,
            policy=authoring_policy,
        ),
    }


class PolicyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.policy = load_policy(ROOT / "config" / "production-v2.json")

    def test_every_task_uses_two_real_runs(self) -> None:
        decision = self.policy.repeat_decision(bug_category="error")
        self.assertEqual(2, decision.count)
        self.assertEqual("uniform", decision.level)

    def test_concurrency_and_flaky_tasks_also_use_two(self) -> None:
        self.assertEqual(
            2, self.policy.repeat_decision(bug_category="concurrency").count
        )
        self.assertEqual(
            2,
            self.policy.repeat_decision(
                bug_category="other", risk_signals=("timing",)
            ).count,
        )

    def test_manifest_repeat_must_equal_real_policy_count(self) -> None:
        manifest = {
            "bug_category": "error",
            "reproduction": {"repeat": 20},
        }
        with self.assertRaisesRegex(PolicyError, "禁止执行次数与交付记录不一致"):
            self.policy.validate_manifest_repeat(manifest)

    def test_production_inventory_requires_one_thousand_tasks_and_four_instances(self) -> None:
        self.policy.validate_inventory_freeze({
            "capacity": 1000,
            "controllers": [f"instance-{index:02d}" for index in range(1, 5)],
        })
        with self.assertRaisesRegex(PolicyError, "1000"):
            self.policy.validate_inventory_freeze({
                "capacity": 999,
                "controllers": [f"instance-{index:02d}" for index in range(1, 5)],
            })
        with self.assertRaisesRegex(PolicyError, "4"):
            self.policy.validate_inventory_freeze({
                "capacity": 1000,
                "controllers": ["instance-01", "instance-02"],
            })
        with self.assertRaisesRegex(PolicyError, "互异"):
            self.policy.validate_inventory_freeze({
                "capacity": 1000,
                "controllers": ["instance-01"] * 4,
            })

    def test_policy_file_cannot_redefine_formal_topology(self) -> None:
        source = ROOT / "config" / "production-v2.json"
        for field, value, expected in (
            ("capacity", 999, "1000"),
            ("controller_count", 5, "4"),
        ):
            with self.subTest(field=field), tempfile.TemporaryDirectory() as temporary:
                policy = json.loads(source.read_text(encoding="utf-8"))
                policy["inventory"][field] = value
                path = Path(temporary) / "production-v2.json"
                path.write_text(json.dumps(policy), encoding="utf-8")
                with self.assertRaisesRegex(PolicyError, expected):
                    load_policy(path)


class InventoryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.inventory = TaskInventory(Path(self.temp.name) / "inventory")
        self.inventory.initialize(1000)

    def tearDown(self) -> None:
        self.temp.cleanup()

    def test_initializes_exactly_one_thousand_slots(self) -> None:
        summary = self.inventory.summary()
        self.assertEqual(1000, summary["capacity"])
        self.assertEqual(1000, summary["counts"]["empty"])

    def test_repository_cannot_cross_controller(self) -> None:
        repo = "https://github.com/Owner/Repo"
        first = self.inventory.register_candidate(
            repository=repo,
            base_commit="a" * 40,
            fix_commit="b" * 40,
            parent_count=1,
            title="真实修复一",
            task_type="bugfix",
            bug_category="other",
            repeat=2,
            evidence=windows_evidence(repo, "a" * 40, "b" * 40),
        )
        second = self.inventory.register_candidate(
            repository=repo,
            base_commit="c" * 40,
            fix_commit="d" * 40,
            parent_count=1,
            title="真实修复二",
            task_type="bugfix",
            bug_category="other",
            repeat=2,
            evidence=windows_evidence(repo, "c" * 40, "d" * 40),
        )
        self.inventory.assign(first.task_id, "slot-01")
        with self.assertRaisesRegex(InventoryError, "另一个控制会话"):
            self.inventory.assign(second.task_id, "slot-02")

    def test_duplicate_commit_is_rejected_atomically(self) -> None:
        kwargs = {
            "repository": "https://github.com/owner/repo",
            "base_commit": "a" * 40,
            "fix_commit": "b" * 40,
            "parent_count": 1,
            "title": "真实修复",
            "task_type": "bugfix",
            "bug_category": "other",
            "repeat": 2,
            "evidence": windows_evidence(
                "https://github.com/owner/repo", "a" * 40, "b" * 40
            ),
        }
        first = self.inventory.register_candidate(**kwargs)
        self.assertEqual("go-task-0001", first.task_id)
        with self.assertRaisesRegex(InventoryError, "已登记"):
            self.inventory.register_candidate(**kwargs)

    def test_user_assignment_respects_codebase_owner(self) -> None:
        slot = self.inventory.register_candidate(
            repository="https://github.com/owner/repo",
            base_commit="a" * 40,
            fix_commit="b" * 40,
            parent_count=1,
            title="真实修复",
            task_type="bugfix",
            bug_category="other",
            repeat=2,
            evidence=windows_evidence(
                "https://github.com/owner/repo", "a" * 40, "b" * 40
            ),
        )
        assigned = self.inventory.assign(slot.task_id, "slot-01")
        self.assertEqual("assigned", assigned.status)
        with self.assertRaisesRegex(InventoryError, "不能分配|已分配"):
            self.inventory.assign(slot.task_id, "slot-02")


class RunnerTests(unittest.TestCase):
    def test_only_direct_count_two_go_test_is_allowed(self) -> None:
        self.assertEqual(
            ["go", "test", "./...", "-count=2"],
            validate_direct_go_test("go test ./... -count=2"),
        )
        for command in (
            "go test ./...",
            "go test ./... -count=1",
            "go test ./... -count=2 | tee out",
        ):
            with self.assertRaises(RunnerError):
                validate_direct_go_test(command)

    def test_runner_records_truthful_non_sandbox_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "source"
            source.mkdir()
            (source / "main.go").write_text("package sample\n", encoding="utf-8")
            events = [
                {"Action": "run", "Package": "sample", "Test": "TestTarget"},
                {"Action": "pass", "Package": "sample", "Test": "TestTarget"},
            ] * 2 + [{"Action": "pass", "Package": "sample"}]
            completed = mock.Mock(
                returncode=0,
                stdout="".join(json.dumps(item) + "\n" for item in events),
                stderr="",
            )
            with mock.patch("production_v2.runner.subprocess.run", return_value=completed):
                result = FilesystemCopyRunner(root / "scratch").run_repeated(
                    source=source,
                    command="go test ./... -count=2",
                    repeat=2,
                    expect_pass=True,
                )
        self.assertEqual(2, result["repeat_actual"])
        self.assertTrue(result["expectation_met"])
        self.assertFalse(result["isolation"]["docker"])
        self.assertFalse(result["isolation"]["os_sandbox"])


class TrajectoryTests(unittest.TestCase):
    def good_events(self) -> list[dict[str, object]]:
        return [
            {"kind": "cli_invocation"},
            {"kind": "task_prompt"},
            {"kind": "file_read", "purpose": "inspect"},
            {"kind": "command", "purpose": "reproduce", "returncode": 1},
            {
                "kind": "file_change", "scope": "implementation", "succeeded": True,
            },
            {
                "kind": "command", "purpose": "verify", "command_family": "go_test",
                "returncode": 0,
            },
            {"kind": "final", "text": "已修复并验证。"},
        ]

    def test_failed_exploration_is_reported_without_quality_verdict(self) -> None:
        result = summarize_normalized_events(self.good_events(), task_type="bugfix")
        self.assertEqual(1, result["counts"]["failed_commands"])
        self.assertNotIn("hard_pass", result)
        self.assertNotIn("findings", result)
        self.assertNotIn("decision", result)

    def test_changes_and_test_results_remain_neutral_facts(self) -> None:
        events = self.good_events()
        events.insert(-2, {"kind": "file_change", "scope": "test", "succeeded": True})
        events[-2] = {"kind": "command", "command_family": "go_test", "returncode": 1}
        result = summarize_normalized_events(events, task_type="bugfix")
        self.assertEqual(1, result["change_scope_counts"]["test"])
        self.assertEqual(0, result["counts"]["successful_go_tests"])
        self.assertNotIn("severity", json.dumps(result))


class WorkflowTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.store = WorkflowStore(Path(self.temp.name) / "workflows")
        self.record = self.store.create("go-task-0001", "slot-01")

    def tearDown(self) -> None:
        self.temp.cleanup()

    def test_script_advances_to_controller_wakeup(self) -> None:
        seen: list[str] = []

        def handler(_record, stage):
            seen.append(stage)
            return {"ok": True, "stage": stage}

        result = self.store.advance(self.record.workflow_id, "slot-01", handler)
        self.assertEqual("awaiting_controller_review", result.status)
        self.assertEqual("controller_review", result.current_stage)
        self.assertEqual(1, result.cli_invocations)
        self.assertEqual(4, len(seen))

    def test_failed_cli_is_never_retried(self) -> None:
        def handler(_record, stage):
            if stage == "solver_execute":
                raise RuntimeError("upstream failed")
            return {"ok": True}

        with self.assertRaisesRegex(RuntimeError, "upstream failed"):
            self.store.advance(self.record.workflow_id, "slot-01", handler)
        failed = self.store.get(self.record.workflow_id)
        self.assertEqual("technical_failed", failed.status)
        self.assertEqual(1, failed.cli_invocations)
        self.assertEqual("solver_execute", failed.current_stage)
        self.assertEqual(failed, self.store.advance(
            self.record.workflow_id, "slot-01", handler
        ))


if __name__ == "__main__":
    unittest.main()
