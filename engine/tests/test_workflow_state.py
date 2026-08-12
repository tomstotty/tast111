from __future__ import annotations

import hashlib
import tempfile
import inspect
import unittest
from pathlib import Path
from unittest import mock

import factory
from tools import audit_campaign, run_campaign


def manifest(sample_id: str) -> dict:
    return {
        "sample_id": sample_id,
        "bug_id": f"bug-{sample_id}",
        "task_type": "bugfix",
        "bug_category": "error",
        "source": {
            "repo": "https://github.com/example/workflow-fixture",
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


class WorkflowStateContractTests(unittest.TestCase):
    def test_gate_acceptance_is_not_terminal_delivery_acceptance(self) -> None:
        awaiting = factory.workflow_state_fields("awaiting_publication")
        self.assertEqual("accepted", awaiting["decision"])
        self.assertFalse(awaiting["workflow_terminal"])
        self.assertFalse(awaiting["workflow_complete"])
        self.assertFalse(awaiting["eligible_for_final_dataset"])

        terminal = factory.workflow_state_fields("accepted")
        self.assertTrue(terminal["workflow_terminal"])
        self.assertTrue(terminal["workflow_complete"])
        self.assertTrue(terminal["eligible_for_final_dataset"])

    def test_result_fields_must_agree_with_workflow_state(self) -> None:
        contradictory = {
            **factory.workflow_state_fields("awaiting_publication"),
            "workflow_complete": True,
        }
        with self.assertRaisesRegex(factory.FactoryError, "矛盾"):
            factory.require_workflow_state(contradictory)

    def test_terminal_accepted_transition_requires_export_stage(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            state = Path(raw) / "state"
            sample_id = "sample-workflow-001"
            run_dir = Path(raw) / "runs" / sample_id / "run-001"
            operation_path = state / "operations" / sample_id / "op-001" / "operation.json"
            operation = {
                "schema_version": 2,
                "operation_id": "op-001",
                "sample_id": sample_id,
                "run_dir": str(run_dir),
                "status": "awaiting_export",
                "workflow_state": "awaiting_export",
                "started_at": factory.utc_now(),
                "updated_at": factory.utc_now(),
                "finished_at": None,
                "current_stage": None,
                "stages": [],
            }
            with mock.patch.object(factory, "STATE", state):
                factory.write_json(operation_path, operation)
                factory.write_json(
                    state / "operations" / sample_id / "active.json",
                    {
                        "sample_id": sample_id,
                        "operation": str(operation_path.relative_to(state)),
                    },
                )
                with self.assertRaisesRegex(factory.FactoryError, "export"):
                    factory.transition_active_workflow_state(
                        {"sample_id": sample_id}, run_dir, "accepted"
                    )
                factory.transition_active_workflow_state(
                    {"sample_id": sample_id},
                    run_dir,
                    "accepted",
                    stage="export",
                    stage_result={"export": str(run_dir / "export.json")},
                )
                persisted = factory.load_json(operation_path)
            self.assertEqual("accepted", persisted["workflow_state"])
            self.assertEqual("accepted", persisted["status"])
            self.assertIsNotNone(persisted["finished_at"])
            self.assertEqual("export", persisted["stages"][-1]["stage"])


class PipelineWorkflowTests(unittest.TestCase):
    def test_resume_adopts_existing_successful_external_run_without_executing_agent_again(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            state = root / "state"
            runs = root / "runs"
            sample_id = "sample-adopt-001"
            run_dir = runs / sample_id / "run-002"
            run_dir.mkdir(parents=True)
            factory.write_json(run_dir / "run.json", {
                "sample_id": sample_id,
                "run_id": run_dir.name,
                "status": "agent-completed",
            })
            factory.write_json(run_dir / "task-agent-prepare.json", {"status": "completed"})
            factory.write_json(
                run_dir / "rejected-rerun-authorization.json",
                {"previous_run_id": "run-001"},
            )
            data = manifest(sample_id)
            adopted = (run_dir, factory.load_json(run_dir / "run.json"), {
                "previous_run_id": "run-001",
            })

            def existing_stage(_data, stage):
                if stage in {
                    "workspace-prepare", "calibrate", "task-agent-prepare",
                    "task-agent-execute", "task-agent-collect", "verify",
                    "trajectory-audit",
                }:
                    return {"status": "completed"}
                return None

            recorded: list[str] = []

            def record_stage(_path, current, stage, _action):
                recorded.append(stage)
                current["stages"].append({
                    "flow": "pipeline",
                    "stage": stage,
                    "owner": factory.stage_owner("pipeline", stage),
                    "status": "completed",
                })
                return {}

            old_state, old_runs = factory.STATE, factory.RUNS
            factory.STATE, factory.RUNS = state, runs
            try:
                write_prepared_manifest_binding(data)
                with mock.patch.object(
                    factory, "resumable_external_run", return_value=adopted
                ):
                    operation_path, operation = factory.operation_paths(data, resume=True)
                self.assertEqual(str(run_dir), operation["run_dir"])
                self.assertEqual(
                    "validated_external_run",
                    operation["external_run_adoption"]["mode"],
                )

                with (
                    mock.patch.object(factory, "operation_paths", return_value=(operation_path, operation)),
                    mock.patch.object(factory, "latest_run", return_value=run_dir),
                    mock.patch.object(factory, "completed_stage_result", side_effect=existing_stage),
                    mock.patch.object(factory, "record_pipeline_stage", side_effect=record_stage),
                ):
                    result = factory.full_pipeline(
                        data,
                        force=False,
                        allow_host_exec=False,
                        dry_run_agents=False,
                        resume=True,
                    )
            finally:
                factory.STATE, factory.RUNS = old_state, old_runs

        self.assertEqual("awaiting_controller_review", result["workflow_state"])
        self.assertNotIn("task-agent-execute", recorded)

    def test_rejected_terminal_operation_only_adopts_authorized_next_run(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            state = root / "state"
            runs = root / "runs"
            sample_id = "sample-adopt-002"
            old_run = runs / sample_id / "run-001"
            new_run = runs / sample_id / "run-002"
            old_run.mkdir(parents=True)
            new_run.mkdir()
            factory.write_json(new_run / "run.json", {
                "sample_id": sample_id,
                "run_id": new_run.name,
                "status": "agent-completed",
            })
            factory.write_json(new_run / "task-agent-prepare.json", {"status": "completed"})
            factory.write_json(
                new_run / "rejected-rerun-authorization.json",
                {"previous_run_id": old_run.name},
            )
            data = {"sample_id": sample_id}
            parent = state / "operations" / sample_id
            previous_path = parent / "op-old" / "operation.json"
            previous = {
                "schema_version": 2,
                "operation_id": "op-old",
                "sample_id": sample_id,
                "manifest_sha256": factory.manifest_fingerprint(data),
                "stage_contract_sha256": factory.sha256_file(factory.STAGE_CONTRACT_PATH),
                "run_dir": str(old_run),
                "status": "rejected",
                "workflow_state": "rejected",
                "stages": [],
            }
            factory.write_json(previous_path, previous)
            factory.write_json(parent / "active.json", {
                "sample_id": sample_id,
                "operation": str(previous_path.relative_to(state)),
            })
            old_state, old_runs = factory.STATE, factory.RUNS
            factory.STATE, factory.RUNS = state, runs
            try:
                with (
                    mock.patch.object(factory, "latest_run", return_value=new_run),
                    mock.patch.object(factory, "resumable_external_run", return_value=(
                        new_run,
                        factory.load_json(new_run / "run.json"),
                        {"previous_run_id": old_run.name},
                    )),
                ):
                    operation_path, operation = factory.operation_paths(data, resume=True)
            finally:
                factory.STATE, factory.RUNS = old_state, old_runs

            self.assertNotEqual(previous_path, operation_path)
            self.assertEqual(str(new_run), operation["run_dir"])
            self.assertEqual(old_run.name, operation["external_run_adoption"]["predecessor_run_id"])

    def test_rejected_terminal_operation_refuses_unauthorized_next_run(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            state = root / "state"
            runs = root / "runs"
            sample_id = "sample-adopt-003"
            old_run = runs / sample_id / "run-001"
            new_run = runs / sample_id / "run-002"
            old_run.mkdir(parents=True)
            new_run.mkdir()
            factory.write_json(new_run / "run.json", {"status": "agent-completed"})
            factory.write_json(new_run / "task-agent-prepare.json", {"status": "completed"})
            data = {"sample_id": sample_id}
            parent = state / "operations" / sample_id
            previous_path = parent / "op-old" / "operation.json"
            factory.write_json(previous_path, {
                "schema_version": 2,
                "operation_id": "op-old",
                "sample_id": sample_id,
                "manifest_sha256": factory.manifest_fingerprint(data),
                "stage_contract_sha256": factory.sha256_file(factory.STAGE_CONTRACT_PATH),
                "run_dir": str(old_run),
                "status": "rejected",
                "workflow_state": "rejected",
                "stages": [],
            })
            factory.write_json(parent / "active.json", {
                "sample_id": sample_id,
                "operation": str(previous_path.relative_to(state)),
            })
            old_state, old_runs = factory.STATE, factory.RUNS
            factory.STATE, factory.RUNS = state, runs
            try:
                with (
                    mock.patch.object(factory, "latest_run", return_value=new_run),
                    mock.patch.object(factory, "resumable_external_run", return_value=(
                        new_run,
                        factory.load_json(new_run / "run.json"),
                        None,
                    )),
                ):
                    with self.assertRaisesRegex(factory.FactoryError, "缺少完整 rejected 重跑授权"):
                        factory.operation_paths(data, resume=True)
            finally:
                factory.STATE, factory.RUNS = old_state, old_runs

    def test_full_pipeline_gate_accepts_into_awaiting_publication(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            run_dir = root / "runs" / "sample-pipeline-001" / "run-001"
            run_dir.mkdir(parents=True)
            (run_dir / "controller-review.json").write_text("{}\n", encoding="utf-8")
            operation_path = root / "operation" / "operation.json"
            operation_path.parent.mkdir()
            operation = {
                "schema_version": 2,
                "operation_id": "op-001",
                "sample_id": "sample-pipeline-001",
                "status": "running",
                "workflow_state": "running",
                "started_at": factory.utc_now(),
                "updated_at": factory.utc_now(),
                "finished_at": None,
                "current_stage": None,
                "stages": [],
            }

            def record_stage(_path, current, stage, _action):
                current["stages"].append({
                    "flow": "pipeline",
                    "stage": stage,
                    "owner": factory.stage_owner("pipeline", stage),
                    "status": "completed",
                })
                return {"decision": "accepted"} if stage == "gate" else {}

            data = manifest("sample-pipeline-001")
            with (
                mock.patch.object(factory, "STATE", root / "state"),
                mock.patch.object(factory, "RUNS", root / "runs"),
                mock.patch.object(factory, "operation_paths", return_value=(operation_path, operation)),
                mock.patch.object(factory, "latest_run", return_value=run_dir),
                mock.patch.object(factory, "record_pipeline_stage", side_effect=record_stage),
                mock.patch.object(factory, "publication_job", return_value=None),
            ):
                write_prepared_manifest_binding(data)
                result = factory.full_pipeline(
                    data,
                    force=False,
                    allow_host_exec=False,
                    dry_run_agents=False,
                )

            self.assertEqual("awaiting_publication", result["workflow_state"])
            self.assertEqual("accepted", result["decision"])
            self.assertFalse(result["workflow_terminal"])
            self.assertFalse(result["workflow_complete"])
            self.assertFalse(result["eligible_for_final_dataset"])
            self.assertEqual(
                ["publication-prepare", "publication-push", "export"],
                result["next_stages"],
            )

    def test_worker_persists_awaiting_publication_instead_of_accepted(self) -> None:
        connection = mock.MagicMock()
        job = {
            "sample_id": "sample-worker-001",
            "manifest_path": "manifest.json",
            "attempts": 1,
            "resume_required": 0,
            "lease_token": "lease-one",
            "fencing_token": 1,
        }
        pipeline_result = {
            **factory.workflow_state_fields("awaiting_publication"),
            "operation": "operation.json",
        }
        with (
            mock.patch.object(factory, "queue_connection", return_value=connection),
            mock.patch.object(factory, "claim_next_job", side_effect=[job, None]),
            mock.patch.object(factory, "load_json", return_value={"sample_id": job["sample_id"]}),
            mock.patch.object(factory, "full_pipeline", return_value=pipeline_result),
            mock.patch.object(factory, "finish_claimed_job") as finish_job,
            mock.patch.object(factory, "queue_status", return_value={"total_samples": 1}),
        ):
            result = factory.run_worker(
                limit=2,
                allow_host_exec=False,
                dry_run_agents=False,
            )
        finish_job.assert_called_once_with(
            connection,
            job,
            "awaiting_publication",
            result=pipeline_result,
        )
        self.assertEqual(
            [{"sample_id": job["sample_id"], "status": "awaiting_publication"}],
            result["processed"],
        )

    def test_publication_push_advances_only_to_awaiting_export(self) -> None:
        data = {"sample_id": "sample-push-001"}
        run_dir = Path("runs/sample-push-001/run-001")
        receipt = {"decision": "published"}
        with (
            mock.patch.object(factory, "acquire_publication_push_lock", return_value=Path("push.lock")),
            mock.patch.object(factory, "_push_github_publication_locked", return_value=receipt),
            mock.patch.object(factory, "transition_active_workflow_state") as transition,
            mock.patch.object(factory, "release_publication_push_lock"),
        ):
            self.assertIs(receipt, factory.push_github_publication(data, run_dir))
        transition.assert_called_once_with(data, run_dir, "awaiting_export")

    def test_export_is_the_only_production_path_to_terminal_accepted(self) -> None:
        source = inspect.getsource(factory.export_sample)
        self.assertIn('transition_active_workflow_state(', source)
        self.assertIn('"accepted",\n        stage="export"', source)

    def test_pipeline_requires_formal_promotion_receipt_for_existing_export(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            run_dir = root / "runs" / "sample-export-001" / "run-001"
            run_dir.mkdir(parents=True)
            (run_dir / "controller-review.json").write_text("{}\n", encoding="utf-8")
            factory.write_json(run_dir / "export.json", {
                "sample_id": "sample-export-001",
                "delivery_status": "accepted",
                **factory.workflow_state_fields("accepted"),
            })
            operation_path = root / "operation" / "operation.json"
            operation_path.parent.mkdir()
            operation = {
                "schema_version": 2,
                "operation_id": "op-001",
                "sample_id": "sample-export-001",
                "status": "running",
                "workflow_state": "running",
                "started_at": factory.utc_now(),
                "updated_at": factory.utc_now(),
                "finished_at": None,
                "current_stage": None,
                "stages": [],
            }

            def record_stage(_path, current, stage, _action):
                current["stages"].append({
                    "flow": "pipeline",
                    "stage": stage,
                    "owner": factory.stage_owner("pipeline", stage),
                    "status": "completed",
                })
                return {"decision": "accepted"} if stage == "gate" else {}

            data = manifest("sample-export-001")
            with (
                mock.patch.object(factory, "STATE", root / "state"),
                mock.patch.object(factory, "RUNS", root / "runs"),
                mock.patch.object(factory, "operation_paths", return_value=(operation_path, operation)),
                mock.patch.object(factory, "latest_run", return_value=run_dir),
                mock.patch.object(factory, "record_pipeline_stage", side_effect=record_stage),
                mock.patch.object(
                    factory, "publication_push_receipt_valid", return_value={"decision": "published"}
                ),
                mock.patch.object(
                    factory,
                    "formal_export_receipt_valid",
                    side_effect=factory.FactoryError("缺少正式晋升签收"),
                ) as formal_receipt,
            ):
                write_prepared_manifest_binding(data)
                with self.assertRaisesRegex(factory.FactoryError, "缺少正式晋升签收"):
                    factory.full_pipeline(
                        data,
                        force=False,
                        allow_host_exec=False,
                        dry_run_agents=False,
                    )

            formal_receipt.assert_called_once_with(data, run_dir)

    def test_campaign_keeps_publication_and_export_as_nonterminal_states(self) -> None:
        entries = [
            {"sample_id": "a", "workflow_state": "accepted"},
            {"sample_id": "b", "workflow_state": "awaiting_publication"},
            {"sample_id": "c", "workflow_state": "awaiting_export"},
        ]
        progress = run_campaign.campaign_progress(entries)
        self.assertEqual("awaiting_publication", progress["status"])
        self.assertFalse(progress["workflow_complete"])
        self.assertEqual(["b"], progress["awaiting_publication"])
        self.assertEqual(["c"], progress["awaiting_export"])

    def test_campaign_audit_reads_authoritative_workflow_state(self) -> None:
        entry = {
            "sample_id": "sample-audit-001",
            "status": "accepted",
            "workflow_state": "awaiting_publication",
        }
        self.assertEqual(
            "awaiting_publication",
            audit_campaign.entry_workflow_state(entry),
        )
        self.assertEqual(
            "awaiting_controller_review",
            audit_campaign.entry_workflow_state({"status": "awaiting-controller-review"}),
        )

    def test_campaign_audit_reports_earliest_verified_barrier(self) -> None:
        samples = [
            {
                "workflow_state": "accepted",
                "workflow_state_verified": True,
            },
            {
                "workflow_state": "awaiting_export",
                "workflow_state_verified": True,
            },
            {
                "workflow_state": "awaiting_publication",
                "workflow_state_verified": True,
            },
        ]
        self.assertEqual(
            "awaiting_publication",
            audit_campaign.verified_campaign_stage(samples),
        )
        samples[1]["workflow_state_verified"] = False
        self.assertIsNone(audit_campaign.verified_campaign_stage(samples))


if __name__ == "__main__":
    unittest.main()
