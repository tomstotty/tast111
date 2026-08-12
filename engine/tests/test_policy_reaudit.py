from __future__ import annotations

import hashlib
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import factory


def manifest(sample_id: str) -> dict:
    return {
        "sample_id": sample_id,
        "bug_id": f"bug-{sample_id}",
        "task_type": "bugfix",
        "bug_category": "error",
        "source": {
            "repo": "https://github.com/example/policy-reaudit-fixture",
            "base_commit": "1" * 40,
            "fix_commit": "2" * 40,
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
            "unit_test_cmds": ["go test ./... -run '^TestUnit$' -count=1"],
            "integration_test_cmds": [
                "go test ./... -run '^TestIntegration$' -count=1"
            ],
            "regression_cmds": ["go test ./... -count=1"],
            "repeat": 20,
            "expected": "deterministic",
        },
        "runner": {
            "type": "docker",
            "image": "golang:1.22.12",
            "network": "none",
        },
        "user_query": "错误返回路径会丢失上游失败信息，请修复该行为并保持正常路径不变。",
        "gold_root_cause": {
            "file": "x.go",
            "symbol": "Run",
            "mechanism": "错误链在返回时被截断",
            "evidence": ["修复提交恢复了完整错误链"],
        },
        "success_criteria": ["目标测试通过", "单元、集成和回归测试通过"],
        "generator": {"model": "provider/model", "reasoning_effort": "high"},
    }


def write_prepared_manifest_binding(data: dict) -> None:
    state = factory.sample_state(data)
    factory.write_json(state / "manifest.json", data)
    factory.write_json(
        state / "prepared.json",
        {
            "manifest_sha256": factory.manifest_fingerprint(data),
            "preparation_sha256": factory.preparation_fingerprint(data),
            "prompt_sha256": hashlib.sha256(
                factory.agent_prompt(data).encode("utf-8")
            ).hexdigest(),
            "public_test_paths": [],
            "public_test_patch_sha256": None,
            "source_provenance": {
                "public_test_patch": None,
                "public_test_patch_sha256": None,
            },
        },
    )


class PolicyReauditTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.state = self.root / "state"
        self.runs = self.root / "runs"
        self.sample_id = "bugfix-policy-reaudit-001"
        self.run_dir = self.runs / self.sample_id / "run-001"
        self.run_dir.mkdir(parents=True)
        self.data = manifest(self.sample_id)
        old_state = factory.STATE
        factory.STATE = self.state
        try:
            write_prepared_manifest_binding(self.data)
        finally:
            factory.STATE = old_state
        self.operation_path = (
            self.state / "operations" / self.sample_id / "op-rejected" / "operation.json"
        )
        self.operation = {
            "schema_version": 2,
            "operation_id": "op-rejected",
            "sample_id": self.sample_id,
            "manifest_sha256": factory.manifest_fingerprint(self.data),
            "stage_contract_sha256": factory.sha256_file(factory.STAGE_CONTRACT_PATH),
            "run_dir": str(self.run_dir),
            "status": "rejected",
            "workflow_state": "rejected",
            "finished_at": factory.utc_now(),
            "stages": [],
        }
        factory.write_json(self.operation_path, self.operation)
        factory.write_json(
            self.operation_path.parent / "pipeline-result.json",
            {
                **factory.workflow_state_fields("rejected"),
                "completed": False,
                "pipeline_complete": True,
                "operation": str(self.operation_path),
            },
        )
        factory.write_json(
            self.state / "operations" / self.sample_id / "active.json",
            {
                "sample_id": self.sample_id,
                "operation": str(self.operation_path.relative_to(self.state)),
            },
        )
        for name in factory.POLICY_REAUDIT_CORE_ARTIFACTS:
            (self.run_dir / name).write_bytes((name + "\n").encode())
        factory.write_json(
            self.run_dir / "trajectory-audit.json",
            {
                "schema_version": 1,
                "flow": "pipeline",
                "stage": "trajectory-audit",
                "status": "completed",
                "hard_pass": False,
                "anomalies": [
                    {"code": "wrapped_test_command", "severity": "fatal"},
                ],
            },
        )
        factory.write_json(self.run_dir / "controller-review.json", {"recommendation": "reject"})
        factory.write_json(
            self.run_dir / "controller-review-validation.json",
            {"status": "completed", "hard_pass": True},
        )
        factory.write_json(
            self.run_dir / "submission-audit.json",
            {"status": "completed", "hard_pass": True},
        )
        factory.write_json(self.run_dir / "gate.json", {"decision": "rejected"})
        factory.write_json(self.run_dir / "timing-report.json", {"old": True})
        factory.write_json(self.operation_path.parent / "timing-report.json", {"old": True})

    def tearDown(self) -> None:
        self.temp.cleanup()

    def new_audit(self, _data, run_dir):
        result = {
            "schema_version": 1,
            "flow": "pipeline",
            "stage": "trajectory-audit",
            "owner": factory.stage_owner("pipeline", "trajectory-audit"),
            "status": "completed",
            "started_at": factory.utc_now(),
            "updated_at": factory.utc_now(),
            "policy_version": factory.TRAJECTORY_AUDIT_POLICY_VERSION,
            "policy_sha256": factory.TRAJECTORY_AUDIT_POLICY_SHA256,
            "hard_pass": True,
            "checks": {},
            "anomalies": [],
        }
        factory.write_json(run_dir / "trajectory-audit.json", result)
        return result

    def test_archives_rejection_and_reaudits_same_run_without_model(self) -> None:
        old_state, old_runs = factory.STATE, factory.RUNS
        factory.STATE, factory.RUNS = self.state, self.runs
        try:
            with (
                mock.patch.object(factory, "require_valid"),
                mock.patch.object(factory, "latest_run", return_value=self.run_dir),
                mock.patch.object(
                    factory,
                    "resumable_external_run",
                    return_value=(self.run_dir, {"status": "completed"}, None),
                ),
                mock.patch.object(factory, "trajectory_audit", side_effect=self.new_audit),
                mock.patch.object(factory, "execute_task_agent") as execute,
            ):
                result = factory.prepare_policy_trajectory_reaudit(self.data)
        finally:
            factory.STATE, factory.RUNS = old_state, old_runs

        execute.assert_not_called()
        self.assertEqual("awaiting_controller_review", result["workflow_state"])
        self.assertEqual("run-001", result["run_id"])
        archive = Path(result["archive"])
        request = factory.load_json(archive / "request.json")
        receipt = factory.load_json(archive / "receipt.json")
        self.assertEqual(
            factory.LEGACY_TRAJECTORY_AUDIT_POLICY_V1_SHA256,
            request["old_trajectory_policy"]["sha256"],
        )
        self.assertEqual(
            factory.TRAJECTORY_AUDIT_POLICY_SHA256,
            request["new_trajectory_policy"]["sha256"],
        )
        self.assertFalse(request["model_invocation_performed"])
        self.assertEqual(
            request["core_artifacts"]["trajectory.jsonl"]["sha256"],
            factory.sha256_file(self.run_dir / "trajectory.jsonl"),
        )
        self.assertTrue((archive / "prior" / "run" / "gate.json").is_file())
        self.assertTrue((archive / "prior" / "operation" / "operation.json").is_file())
        self.assertFalse((self.run_dir / "gate.json").exists())
        self.assertFalse((self.run_dir / "controller-review.json").exists())
        self.assertEqual(
            receipt["task_agent_launch_sha256_before"],
            receipt["task_agent_launch_sha256_after"],
        )
        active = factory.load_json(
            self.state / "operations" / self.sample_id / "active.json"
        )
        active_operation = factory.load_json(self.state / active["operation"])
        self.assertEqual("awaiting_controller_review", active_operation["workflow_state"])
        self.assertEqual(str(self.run_dir), active_operation["run_dir"])
        self.assertEqual("same_run_no_model", active_operation["policy_reaudit"]["mode"])

    def test_refuses_reaudit_when_policy_fingerprint_is_unchanged(self) -> None:
        audit = factory.load_json(self.run_dir / "trajectory-audit.json")
        audit["policy_version"] = factory.TRAJECTORY_AUDIT_POLICY_VERSION
        audit["policy_sha256"] = factory.TRAJECTORY_AUDIT_POLICY_SHA256
        factory.write_json(self.run_dir / "trajectory-audit.json", audit)
        old_state, old_runs = factory.STATE, factory.RUNS
        factory.STATE, factory.RUNS = self.state, self.runs
        try:
            with (
                mock.patch.object(factory, "require_valid"),
                mock.patch.object(factory, "latest_run", return_value=self.run_dir),
                mock.patch.object(
                    factory,
                    "resumable_external_run",
                    return_value=(self.run_dir, {"status": "completed"}, None),
                ),
                mock.patch.object(factory, "trajectory_audit") as audit_call,
            ):
                with self.assertRaisesRegex(factory.FactoryError, "政策没有变化"):
                    factory.prepare_policy_trajectory_reaudit(self.data)
        finally:
            factory.STATE, factory.RUNS = old_state, old_runs
        audit_call.assert_not_called()

    def test_policy_resume_fails_closed_before_any_missing_task_agent_stage(self) -> None:
        operation_path = self.root / "new-operation" / "operation.json"
        operation_path.parent.mkdir()
        operation = {
            "schema_version": 2,
            "operation_id": "op-reaudit",
            "sample_id": self.sample_id,
            "status": "awaiting_controller_review",
            "workflow_state": "awaiting_controller_review",
            "started_at": factory.utc_now(),
            "updated_at": factory.utc_now(),
            "stages": [],
            "policy_reaudit": {"mode": "same_run_no_model"},
        }

        def completed(_data, stage):
            if stage in {"workspace-prepare", "calibrate"}:
                return {"status": "completed"}
            return None

        with (
            mock.patch.object(factory, "STATE", self.state),
            mock.patch.object(factory, "RUNS", self.runs),
            mock.patch.object(factory, "ensure_slot_clean_before_next_sample"),
            mock.patch.object(factory, "operation_paths", return_value=(operation_path, operation)),
            mock.patch.object(factory, "completed_stage_result", side_effect=completed),
            mock.patch.object(factory, "record_pipeline_stage", return_value={}),
            mock.patch.object(factory, "execute_task_agent") as execute,
        ):
            with self.assertRaisesRegex(factory.FactoryError, "禁止准备或执行 CLI"):
                factory.full_pipeline(
                    self.data,
                    force=False,
                    allow_host_exec=False,
                    dry_run_agents=False,
                    resume=True,
                )
        execute.assert_not_called()

    def test_parser_exposes_explicit_policy_reaudit_command(self) -> None:
        choices = factory.build_parser()._subparsers._group_actions[0].choices
        self.assertIn("policy-reaudit-prepare", choices)


if __name__ == "__main__":
    unittest.main()
