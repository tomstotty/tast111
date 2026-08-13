from __future__ import annotations

import inspect
import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock


sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import factory  # noqa: E402


def one_shot_command(prompt: str, final: str = "/proc/self/fd/11") -> list[str]:
    return [
        "codex", "exec", "--ignore-user-config", "--ignore-rules", "--json",
        "--output-last-message", final, prompt,
    ]


def manifest(sample_id: str) -> dict:
    return {
        "sample_id": sample_id,
        "bug_id": "bug-rejected-rerun-001",
        "task_type": "bugfix",
        "bug_category": "error",
        "source": {
            "repo": "https://github.com/example/rejected-rerun",
            "base_commit": "1" * 40,
            "fix_commit": "2" * 40,
            "license_confirmed": True,
            "not_from_benchmark": True,
        },
        "go_version": {"toolchain": "1.22.12", "go_mod": "1.22", "gotooolchain": "local"},
        "reproduction": {
            "verify_cmds": ["go test ./target -run '^TestTarget$' -count=1"],
            "unit_test_cmds": ["go test ./unit -run '^TestUnit$' -count=1"],
            "integration_test_cmds": ["go test ./integration -run '^TestIntegration$' -count=1"],
            "regression_cmds": ["go test ./... -count=1"],
            "repeat": 20,
            "expected": "deterministic",
        },
        "runner": {"type": "docker", "image": "golang:1.22.12", "network": "none"},
        "user_query": "当前功能在返回错误时会丢失上游信息，导致调用方只能看到不完整的失败原因。请排查这个行为并修好，同时保持现有正常路径不变。",
        "gold_root_cause": {
            "file": "x.go",
            "symbol": "Run",
            "mechanism": "错误链在返回时被截断",
            "evidence": ["修复提交恢复了错误链"],
        },
        "success_criteria": ["专项测试通过", "单元、集成和回归测试通过"],
        "generator": {"model": "model_hub/glm-52-coding", "reasoning_effort": "high"},
    }


class RejectedRunRerunPolicyTests(unittest.TestCase):
    session_id = "019ff410-fb7f-7830-8742-562873ea0081"

    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.state_patch = mock.patch.object(factory, "STATE", self.root / "state")
        self.runs_patch = mock.patch.object(factory, "RUNS", self.root / "runs")
        self.state_patch.start()
        self.runs_patch.start()
        self.data = manifest("go-rejected-rerun-001")
        self.prompt = factory.agent_prompt(self.data)
        self.sample_state = factory.sample_state(self.data)
        baseline = self.sample_state / "baseline"
        baseline.mkdir(parents=True)
        (baseline / "go.mod").write_text("module example.test/rejected\n", encoding="utf-8")
        protected = self.sample_state / "protected"
        protected.mkdir()
        provenance_path = protected / "test-provenance.json"
        factory.write_json(provenance_path, {
            "schema_version": 1,
            "base_commit": self.data["source"]["base_commit"],
            "fix_commit": self.data["source"]["fix_commit"],
            "public_test_paths": [],
            "actual_changed_go_test_paths": [],
            "public_test_paths_complete": True,
            "tests": [],
            "factory_authored_tests": False,
        })
        factory.write_json(
            self.sample_state / "prepared.json",
            {
                "baseline_hash": factory.tree_hash(baseline),
                "manifest_sha256": factory.manifest_fingerprint(self.data),
                "preparation_sha256": factory.preparation_fingerprint(self.data),
                "prompt_sha256": hashlib.sha256(self.prompt.encode("utf-8")).hexdigest(),
                "public_test_paths": [],
                "public_test_patch_sha256": None,
                "source_provenance": {
                    "test_provenance": "protected/test-provenance.json",
                    "test_provenance_sha256": factory.sha256_file(provenance_path),
                    "public_test_patch": None,
                    "public_test_patch_sha256": None,
                },
            },
        )
        factory.write_json(self.sample_state / "manifest.json", self.data)

    def tearDown(self) -> None:
        self.runs_patch.stop()
        self.state_patch.stop()
        self.temporary.cleanup()

    def phase(self, run_dir: Path, filename: str, stage: str) -> None:
        factory.write_phase_artifact(
            run_dir / filename,
            flow="pipeline",
            stage=stage,
            status="completed",
            started_at="2026-08-12T00:00:00+00:00",
            finished_at="2026-08-12T00:00:01+00:00",
        )

    def bind_session_rollout_fixture(self, run_dir: Path) -> None:
        trajectory = run_dir / "trajectory.jsonl"
        events = run_dir / factory.TASK_STDOUT_EVENTS_NAME
        trajectory.write_text(
            json.dumps({
                "timestamp": "2026-08-12T00:00:00Z",
                "type": "session_meta",
                "payload": {"session_id": self.session_id, "id": self.session_id},
            }, separators=(",", ":"))
            + "\n"
            + json.dumps({"type": "event_msg", "payload": {"type": "task_started"}})
            + "\n"
            + json.dumps({
                "type": "event_msg",
                "payload": {"type": "user_message", "message": self.prompt},
            }, ensure_ascii=False, separators=(",", ":"))
            + "\n",
            encoding="utf-8",
        )
        trajectory_sha256, trajectory_bytes = factory.secure_path_digest(trajectory, run_dir)
        factory.write_json(run_dir / factory.TASK_SESSION_BINDING_NAME, {
            "schema_version": 1,
            "sample_run": run_dir.name,
            "session_id": self.session_id,
            "stdout_thread_id": self.session_id,
            "source_relative_to_codex_home": (
                f"sessions/2026/08/12/rollout-fixture-{self.session_id}.jsonl"
            ),
            "source_bytes": trajectory_bytes,
            "source_sha256": trajectory_sha256,
            "trajectory_bytes": trajectory_bytes,
            "trajectory_sha256": trajectory_sha256,
            "events_sha256": factory.sha256_file(events),
            "copied_byte_for_byte": True,
            "bound_at": "2026-08-12T00:00:01+00:00",
        })

    def claimed_exception_fixture(self, run_id: str):
        run_dir = factory.RUNS / self.data["sample_id"] / run_id
        workspace = run_dir / "workspace"
        workspace.mkdir(parents=True)
        prompt = self.prompt
        stored = one_shot_command("<PROMPT_FILE>", "<FINAL_OUTPUT_FD>")
        actual = one_shot_command(prompt)
        (run_dir / "agent-prompt.txt").write_text(prompt + "\n", encoding="utf-8")
        factory.write_json(run_dir / "codex-command.json", {"argv": stored})
        self.phase(run_dir, "task-agent-prepare.json", "task-agent-prepare")
        factory.commit_task_agent_launch(self.data, run_dir, prompt, actual, "a" * 64)
        metadata = {
            "sample_id": self.data["sample_id"], "run_id": run_id,
            "workspace": str(workspace), "status": "prepared", "prompt": prompt,
            "input_manifest_sha256": factory.manifest_fingerprint(self.data),
            "preparation_sha256": factory.preparation_fingerprint(self.data),
            "prompt_sha256": hashlib.sha256(prompt.encode("utf-8")).hexdigest(),
            "workspace_manifest_before_sha256": "a" * 64,
        }
        factory.write_json(run_dir / "run.json", metadata)
        records = []
        for name in (factory.TASK_STDOUT_EVENTS_NAME, "codex.stderr.log", "final.md"):
            handle, identity = factory.secure_create_text_output(run_dir / name, run_dir)
            records.append((run_dir / name, handle, identity))
        records[0][1].write(
            json.dumps({"type": "thread.started", "thread_id": self.session_id}) + "\n"
        )
        records[0][1].flush()
        self.bind_session_rollout_fixture(run_dir)
        return run_dir, metadata, records

    def make_gated_rejected_run(self, run_id: str = "20260812T000000-aaaaaaaa") -> Path:
        run_dir = factory.RUNS / self.data["sample_id"] / run_id
        run_dir.mkdir(parents=True)
        launch = factory.commit_task_agent_launch(
            self.data,
            run_dir,
            self.prompt,
            one_shot_command(self.prompt),
            "a" * 64,
        )
        self.assertEqual(run_id, launch["run_id"])
        factory.update_task_agent_launch(
            self.data["sample_id"],
            run_id,
            "completed",
            started_at="2026-08-12T00:00:00+00:00",
            finished_at="2026-08-12T00:01:00+00:00",
            returncode=0,
            timed_out=0,
        )
        (run_dir / "trajectory.jsonl").write_text("{}\n", encoding="utf-8")
        (run_dir / "codex.stderr.log").write_text("", encoding="utf-8")
        (run_dir / "final.md").write_text("完成。\n", encoding="utf-8")
        outputs = {}
        for label, name in (
            ("trajectory", "trajectory.jsonl"),
            ("stderr", "codex.stderr.log"),
            ("final", "final.md"),
        ):
            digest, size = factory.secure_path_digest(run_dir / name, run_dir)
            outputs[label] = {"sha256": digest, "bytes": size}
        factory.commit_task_agent_output_attestation(self.data, run_dir, outputs)
        for filename, stage in (
            ("task-agent-prepare.json", "task-agent-prepare"),
            ("task-agent-execute.json", "task-agent-execute"),
            ("task-agent-collect.json", "task-agent-collect"),
            ("trajectory-audit.json", "trajectory-audit"),
            ("controller-review-validation.json", "controller-review-validate"),
            ("submission-audit.json", "submission-audit"),
        ):
            self.phase(run_dir, filename, stage)
        factory.write_json(
            run_dir / "run.json",
            {
                "sample_id": self.data["sample_id"],
                "run_id": run_id,
                "status": "completed",
                "input_manifest_sha256": factory.manifest_fingerprint(self.data),
                "preparation_sha256": factory.preparation_fingerprint(self.data),
                "prompt_sha256": hashlib.sha256(self.prompt.encode("utf-8")).hexdigest(),
                "workspace_manifest_before_sha256": "a" * 64,
            },
        )
        factory.write_json(
            run_dir / "verify.json",
            {"schema_version": 2, "sample_id": self.data["sample_id"]},
        )
        factory.write_json(
            run_dir / "gate.json",
            {
                "sample_id": self.data["sample_id"],
                "run_id": run_id,
                "gated_at": "2026-08-12T00:02:00+00:00",
                "decision": "rejected",
                "checks": {"trajectory_high_quality": False},
            },
        )
        return run_dir

    def make_technical_failure_run(
        self,
        *,
        run_id: str = "20260812T000000-technical",
        returncode: int = 1,
        stderr: str = "stream disconnected before completion\n",
        final: str = "",
        turn_failed: bool = True,
    ) -> Path:
        run_dir = factory.RUNS / self.data["sample_id"] / run_id
        workspace = run_dir / "workspace"
        workspace.mkdir(parents=True)
        prompt = self.prompt
        stored_command = one_shot_command("<PROMPT_FILE>", "<FINAL_OUTPUT_FD>")
        actual_command = one_shot_command(prompt)
        (run_dir / "agent-prompt.txt").write_text(prompt + "\n", encoding="utf-8")
        factory.write_json(run_dir / "prompt-hygiene.json", factory.prompt_hygiene_report(prompt))
        factory.write_json(run_dir / "codex-command.json", {"argv": stored_command})
        self.phase(run_dir, "task-agent-prepare.json", "task-agent-prepare")
        factory.commit_task_agent_launch(
            self.data,
            run_dir,
            prompt,
            actual_command,
            "a" * 64,
        )
        launch = factory.update_task_agent_launch(
            self.data["sample_id"],
            run_id,
            "failed",
            started_at="2026-08-12T00:00:00+00:00",
            finished_at="2026-08-12T00:01:00+00:00",
            returncode=returncode,
            timed_out=0,
            error="技术失败",
        )
        factory.write_json(run_dir / "task-agent-launch.json", launch)
        events = [
            {"type": "thread.started", "thread_id": self.session_id},
            {"type": "turn.started"},
        ]
        events.append(
            {"type": "turn.failed", "error": {"message": "stream disconnected"}}
            if turn_failed
            else {"type": "turn.completed"}
        )
        (run_dir / factory.TASK_STDOUT_EVENTS_NAME).write_text(
            "".join(json.dumps(event, ensure_ascii=False) + "\n" for event in events),
            encoding="utf-8",
        )
        self.bind_session_rollout_fixture(run_dir)
        (run_dir / "codex.stderr.log").write_text(stderr, encoding="utf-8")
        (run_dir / "final.md").write_text(final, encoding="utf-8")
        outputs = {}
        for label, name in (
            ("trajectory", "trajectory.jsonl"),
            ("events", factory.TASK_STDOUT_EVENTS_NAME),
            ("stderr", "codex.stderr.log"),
            ("final", "final.md"),
        ):
            digest, size = factory.secure_path_digest(run_dir / name, run_dir)
            outputs[label] = {"sha256": digest, "bytes": size}
        attestation = factory.commit_task_agent_output_attestation(self.data, run_dir, outputs)
        reasons = factory.task_agent_technical_failure_reasons(
            {
                "returncode": returncode,
                "timed_out": False,
                "stderr": stderr,
            },
            attestation,
            run_dir / factory.TASK_STDOUT_EVENTS_NAME,
            final,
            metadata_fallback_warning=False,
        )
        factory.write_json(
            run_dir / "run.json",
            {
                "sample_id": self.data["sample_id"],
                "run_id": run_id,
                "workspace": str(workspace),
                "input_manifest_sha256": factory.manifest_fingerprint(self.data),
                "preparation_sha256": factory.preparation_fingerprint(self.data),
                "prompt_sha256": hashlib.sha256(self.prompt.encode("utf-8")).hexdigest(),
                "workspace_manifest_before_sha256": "a" * 64,
                "session_id": self.session_id,
                "session_rollout_binding_sha256": factory.sha256_file(
                    run_dir / factory.TASK_SESSION_BINDING_NAME
                ),
                "codex_events_sha256": factory.sha256_file(
                    run_dir / factory.TASK_STDOUT_EVENTS_NAME
                ),
                "status": "technical-failure",
                "started_at": "2026-08-12T00:00:00+00:00",
                "finished_at": "2026-08-12T00:01:00+00:00",
                "returncode": returncode,
                "timed_out": False,
                "agent_execution": {
                    "status": "failed",
                    "returncode": returncode,
                    "timed_out": False,
                    "failure_reasons": reasons,
                },
            },
        )
        factory.write_phase_artifact(
            run_dir / "task-agent-execute.json",
            flow="pipeline",
            stage="task-agent-execute",
            status="failed",
            started_at="2026-08-12T00:00:00+00:00",
            finished_at="2026-08-12T00:01:00+00:00",
            returncode=returncode,
            timed_out=False,
            technical_failure_reason_codes=[item["code"] for item in reasons],
        )
        with mock.patch.object(factory, "require_valid"):
            gate = factory.finalize_task_agent_technical_failure(self.data, run_dir)
        self.assertEqual("rejected", gate["decision"])
        return run_dir

    def test_fresh_run_claim_is_allowed_only_after_complete_rejected_gate(self) -> None:
        previous = self.make_gated_rejected_run()
        evidence = factory.rejected_run_rerun_evidence(self.data, previous)
        new_run = factory.RUNS / self.data["sample_id"] / "20260812T000100-bbbbbbbb"
        new_run.mkdir()
        factory.write_json(
            new_run / "rejected-rerun-authorization.json",
            {
                **evidence,
                "new_run_id": new_run.name,
                "authorized_at": "2026-08-12T00:03:00+00:00",
                "mode": "controller_explicit_fresh_run_after_rejected_gate",
            },
        )

        second = factory.commit_task_agent_launch(
            self.data,
            new_run,
            self.prompt,
            one_shot_command(self.prompt, "/proc/self/fd/12"),
            "b" * 64,
        )

        self.assertEqual(new_run.name, second["run_id"])
        self.assertEqual(1, second["prompt_count"])
        self.assertEqual(1, second["exec_count"])
        self.assertEqual(previous.name, factory.task_agent_launch(self.data["sample_id"], previous.name)["run_id"])
        with self.assertRaisesRegex(factory.FactoryError, "当前 run 已经消费|续跑|最近一次"):
            factory.commit_task_agent_launch(
                self.data,
                new_run,
                "禁止第二次",
                one_shot_command("禁止第二次", "/proc/self/fd/13"),
                "c" * 64,
            )

    def test_second_run_without_explicit_authorization_is_rejected(self) -> None:
        self.make_gated_rejected_run()
        new_run = factory.RUNS / self.data["sample_id"] / "20260812T000100-bbbbbbbb"
        new_run.mkdir()
        with self.assertRaisesRegex(factory.FactoryError, "主控制器|完整 gate"):
            factory.commit_task_agent_launch(
                self.data,
                new_run,
                "第二条提示",
                one_shot_command("第二条提示", "/proc/self/fd/12"),
                "b" * 64,
            )

    def test_rerun_workspace_is_a_fresh_copy_of_frozen_d_not_old_workspace(self) -> None:
        previous = self.make_gated_rejected_run()
        old_workspace = previous / "workspace"
        old_workspace.mkdir()
        (old_workspace / "old-run-only.txt").write_text("旧 run", encoding="utf-8")
        baseline = self.sample_state / "baseline"
        (baseline / "d-baseline.txt").write_text("冻结 D", encoding="utf-8")
        oracle = self.sample_state / "oracle"
        oracle.mkdir()
        baseline_hash = factory.tree_hash(baseline)
        oracle_hash = factory.tree_hash(oracle)
        factory.write_json(self.sample_state / "manifest.json", self.data)
        factory.write_json(
            self.sample_state / "prepared.json",
            {
                "preparation_sha256": factory.preparation_fingerprint(self.data),
                "baseline_hash": baseline_hash,
                "oracle_hash": oracle_hash,
                "manifest_sha256": factory.manifest_fingerprint(self.data),
                "prompt_sha256": hashlib.sha256(self.prompt.encode("utf-8")).hexdigest(),
                "public_test_paths": [],
                "public_test_patch_sha256": None,
                "source_provenance": {
                    "test_provenance": "protected/test-provenance.json",
                    "test_provenance_sha256": factory.sha256_file(
                        self.sample_state / "protected" / "test-provenance.json"
                    ),
                    "public_test_patch": None,
                    "public_test_patch_sha256": None,
                },
            },
        )
        factory.write_json(
            self.sample_state / "calibration.json",
            {
                "preparation_sha256": factory.preparation_fingerprint(self.data),
                "baseline_input_hash": baseline_hash,
                "oracle_input_hash": oracle_hash,
                "frozen_inputs_unchanged": True,
                "bugfix_eligible": True,
            },
        )
        evidence = factory.rejected_run_rerun_evidence(self.data, previous)
        prompt = self.prompt
        prompt_sha = hashlib.sha256(prompt.encode("utf-8")).hexdigest()
        with (
            mock.patch.object(factory, "require_valid"),
            mock.patch.object(factory, "agent_toolchain_environment", return_value=({}, [], None)),
            mock.patch.object(
                factory,
                "require_clean_prompt",
                return_value={"hard_pass": True, "content_sha256": prompt_sha, "policy_sha256": "f" * 64},
            ),
            mock.patch.object(
                factory,
                "build_task_isolation_spec",
                return_value={"profile_sha256": "e" * 64},
            ),
            mock.patch.object(
                factory,
                "probe_task_isolation",
                return_value={"ready_for_isolated_task_agent": True},
            ),
            mock.patch.object(
                factory,
                "codex_command",
                return_value=one_shot_command(prompt, "final.md"),
            ),
        ):
            prepared = factory.prepare_task_agent_under_sample_lock(
                self.data,
                rejected_rerun_evidence=evidence,
            )

        new_workspace = Path(prepared["workspace"])
        self.assertNotEqual(old_workspace.resolve(), new_workspace.resolve())
        self.assertEqual("冻结 D", (new_workspace / "d-baseline.txt").read_text(encoding="utf-8"))
        self.assertFalse((new_workspace / "old-run-only.txt").exists())
        self.assertEqual(previous.name, prepared["rerun_from_rejected_run"])
        self.assertTrue((new_workspace.parent / "rejected-rerun-authorization.json").is_file())

    def test_ungated_or_incomplete_previous_run_cannot_authorize_rerun(self) -> None:
        previous = self.make_gated_rejected_run()
        (previous / "gate.json").unlink()
        with self.assertRaisesRegex(factory.FactoryError, "缺少完整 gate"):
            factory.rejected_run_rerun_evidence(self.data, previous)

        factory.write_json(
            previous / "gate.json",
            {
                "sample_id": self.data["sample_id"],
                "run_id": previous.name,
                "gated_at": "2026-08-12T00:02:00+00:00",
                "decision": "rejected",
                "checks": {"trajectory_high_quality": False},
            },
        )
        (previous / "trajectory-audit.json").unlink()
        with self.assertRaisesRegex(factory.FactoryError, "尚未完成全部质量阶段"):
            factory.rejected_run_rerun_evidence(self.data, previous)

    def test_non_rejected_gate_cannot_authorize_rerun(self) -> None:
        previous = self.make_gated_rejected_run()
        gate = factory.load_json(previous / "gate.json")
        gate["decision"] = "accepted"
        gate["checks"] = {"all": True}
        factory.write_json(previous / "gate.json", gate)
        with self.assertRaisesRegex(factory.FactoryError, "gate=rejected"):
            factory.rejected_run_rerun_evidence(self.data, previous)

    def test_stream_disconnect_is_archived_as_terminal_technical_rejection(self) -> None:
        # Codex may report a transport failure only in JSONL, leaving stderr empty.
        previous = self.make_technical_failure_run(stderr="")
        gate = factory.load_json(previous / "gate.json")
        rejection = factory.load_json(previous / "technical-failure-rejection.json")
        launch = factory.load_json(previous / "task-agent-launch.json")

        self.assertEqual("technical_failure", gate["rejection_kind"])
        self.assertIn("stream_disconnected", gate["technical_failure_reason_codes"])
        self.assertIn("turn_failed_event", gate["technical_failure_reason_codes"])
        self.assertEqual("2026-08-12T00:00:00+00:00", launch["started_at"])
        self.assertEqual(factory.sha256_file(previous / "trajectory.jsonl"), rejection["raw_output_proof"]["trajectory"]["sha256"])
        self.assertEqual(factory.sha256_file(previous / "codex.stderr.log"), rejection["raw_output_proof"]["stderr"]["sha256"])
        self.assertFalse((previous / "task-agent-collect.json").exists())
        self.assertFalse((previous / "verify.json").exists())
        self.assertFalse((previous / "candidate").exists())

        evidence = factory.rejected_run_rerun_evidence(self.data, previous)
        self.assertEqual("technical_failure", evidence["previous_rejection_kind"])

    def test_technical_rerun_revalidates_sealed_session_binding(self) -> None:
        previous = self.make_technical_failure_run()
        binding_path = previous / factory.TASK_SESSION_BINDING_NAME
        binding_path.unlink()

        with self.assertRaisesRegex(factory.FactoryError, "session rollout"):
            factory.rejected_run_rerun_evidence(self.data, previous)

    def test_archived_technical_run_rejects_post_seal_binding_tamper(self) -> None:
        previous = self.make_technical_failure_run()
        binding_path = previous / factory.TASK_SESSION_BINDING_NAME
        binding = factory.load_json(binding_path)
        binding["bound_at"] = "2026-08-12T00:09:00+00:00"
        factory.write_json(binding_path, binding)

        with self.assertRaisesRegex(factory.FactoryError, "run 字段"):
            factory.archived_rejected_run_attestation(
                self.data["sample_id"], previous
            )

    def test_archived_technical_run_rejects_missing_session_binding(self) -> None:
        previous = self.make_technical_failure_run()
        (previous / factory.TASK_SESSION_BINDING_NAME).unlink()

        with self.assertRaisesRegex(factory.FactoryError, "session rollout"):
            factory.archived_rejected_run_attestation(
                self.data["sample_id"], previous
            )

    def test_hard_gate_does_not_downgrade_a_sealed_technical_failure(self) -> None:
        previous = self.make_technical_failure_run()
        original = factory.load_json(previous / "gate.json")

        with mock.patch.object(factory, "require_automated_source_policy"):
            rebuilt = factory.hard_gate(self.data, previous)

        self.assertEqual("technical_failure", rebuilt["rejection_kind"])
        self.assertEqual(factory.TECHNICAL_FAILURE_GATE_CHECKS, rebuilt["checks"])
        self.assertEqual(original["artifact_bindings"], rebuilt["artifact_bindings"])
        self.assertFalse((previous / "task-agent-collect.json").exists())
        self.assertFalse((previous / "verify.json").exists())

    def test_complete_technical_rejection_recovers_a_legacy_generic_gate(self) -> None:
        previous = self.make_technical_failure_run()
        factory.write_json(previous / "gate.json", {
            "sample_id": self.data["sample_id"],
            "run_id": previous.name,
            "gated_at": "2026-08-12T00:02:00+00:00",
            "decision": "rejected",
            "checks": {"trajectory_complete": False, "repeat_contract": True},
            "artifact_bindings": {},
            "batch_evidence": {},
            "source_attestation_errors": [],
            "controller_review": {},
        })

        with mock.patch.object(factory, "require_automated_source_policy"):
            rebuilt = factory.hard_gate(self.data, previous)
        evidence = factory.rejected_run_rerun_evidence(self.data, previous)

        self.assertEqual("technical_failure", rebuilt["rejection_kind"])
        self.assertEqual("technical_failure", evidence["previous_rejection_kind"])

    def test_arbitrary_minimal_generic_gate_does_not_enable_recovery(self) -> None:
        previous = self.make_technical_failure_run()
        factory.write_json(previous / "gate.json", {
            "sample_id": self.data["sample_id"],
            "run_id": previous.name,
            "gated_at": "2026-08-12T00:02:00+00:00",
            "decision": "rejected",
            "checks": {"fabricated": False},
        })

        with (
            mock.patch.object(factory, "require_automated_source_policy"),
            self.assertRaisesRegex(factory.FactoryError, "可恢复的旧普通覆盖"),
        ):
            factory.hard_gate(self.data, previous)

    def test_tampered_technical_rejection_cannot_be_rebuilt(self) -> None:
        previous = self.make_technical_failure_run()
        rejection = factory.load_json(previous / "technical-failure-rejection.json")
        rejection["reasons"][0]["detail"] = "伪造原因"
        factory.write_json(previous / "technical-failure-rejection.json", rejection)

        with (
            mock.patch.object(factory, "require_automated_source_policy"),
            self.assertRaisesRegex(factory.FactoryError, "身份/原因/哈希绑定"),
        ):
            factory.hard_gate(self.data, previous)

    def test_technical_failure_mixed_with_later_quality_artifacts_fails_closed(self) -> None:
        previous = self.make_technical_failure_run()
        self.phase(previous, "task-agent-collect.json", "task-agent-collect")
        factory.write_json(
            previous / "verify.json",
            {"schema_version": 2, "sample_id": self.data["sample_id"]},
        )

        with (
            mock.patch.object(factory, "require_automated_source_policy"),
            self.assertRaisesRegex(factory.FactoryError, "不得混入"),
        ):
            factory.hard_gate(self.data, previous)

    def test_malformed_specialized_gate_is_not_treated_as_legacy_generic_gate(self) -> None:
        previous = self.make_technical_failure_run()
        gate = factory.load_json(previous / "gate.json")
        gate["checks"].pop("raw_outputs_attested")
        factory.write_json(previous / "gate.json", gate)

        with (
            mock.patch.object(factory, "require_automated_source_policy"),
            self.assertRaisesRegex(factory.FactoryError, "既有技术失败 gate"),
        ):
            factory.hard_gate(self.data, previous)

    def test_ordinary_quality_rejection_still_requires_all_quality_phases(self) -> None:
        previous = self.make_gated_rejected_run()
        (previous / "controller-review-validation.json").unlink()

        with self.assertRaisesRegex(factory.FactoryError, "尚未完成全部质量阶段"):
            factory.rejected_run_rerun_evidence(self.data, previous)

    def test_ordinary_run_cannot_overwrite_an_unbacked_specialized_gate(self) -> None:
        previous = self.make_gated_rejected_run()
        gate = factory.load_json(previous / "gate.json")
        gate["rejection_kind"] = "technical_failure"
        factory.write_json(previous / "gate.json", gate)

        with (
            mock.patch.object(factory, "require_automated_source_policy"),
            self.assertRaisesRegex(factory.FactoryError, "普通 run 不得覆盖"),
        ):
            factory.hard_gate(self.data, previous)

    def test_empty_final_is_a_technical_failure_even_with_zero_returncode(self) -> None:
        previous = self.make_technical_failure_run(
            returncode=0,
            stderr="",
            final=" \n",
            turn_failed=False,
        )
        gate = factory.load_json(previous / "gate.json")
        self.assertIn("empty_final_message", gate["technical_failure_reason_codes"])
        self.assertNotIn("nonzero_returncode", gate["technical_failure_reason_codes"])

    def test_failed_run_cannot_be_reused_but_authorizes_one_fresh_run(self) -> None:
        previous = self.make_technical_failure_run()
        with self.assertRaisesRegex(factory.FactoryError, "已经消费|禁止"):
            factory.commit_task_agent_launch(
                self.data,
                previous,
                "禁止复用",
                one_shot_command("禁止复用", "/proc/self/fd/12"),
                "b" * 64,
            )

        evidence = factory.rejected_run_rerun_evidence(self.data, previous)
        new_run = previous.parent / "20260812T000100-freshrun"
        new_run.mkdir()
        factory.write_json(
            new_run / "rejected-rerun-authorization.json",
            {
                **evidence,
                "new_run_id": new_run.name,
                "authorized_at": "2026-08-12T00:02:00+00:00",
                "mode": "controller_explicit_fresh_run_after_rejected_gate",
            },
        )
        launch = factory.commit_task_agent_launch(
            self.data,
            new_run,
            self.prompt,
            one_shot_command(self.prompt, "/proc/self/fd/13"),
            "c" * 64,
        )
        self.assertEqual(new_run.name, launch["run_id"])
        self.assertEqual(1, launch["prompt_count"])
        self.assertEqual(1, launch["exec_count"])

    def test_execute_persists_process_started_at_in_launch_artifact(self) -> None:
        source = inspect.getsource(factory.execute_task_agent)
        self.assertIn('started_at=result["started_at"]', source)
        self.assertIn("finalize_claimed_task_agent_exception", source)

    def test_technical_failure_finalizer_never_calls_model_collect_or_verify(self) -> None:
        source = inspect.getsource(factory.finalize_task_agent_technical_failure)
        self.assertNotIn("run_codex_logged(", source)
        self.assertNotIn("collect_task_agent(", source)
        self.assertNotIn("verify_run(", source)
        self.assertNotIn("prepare_rejected_task_agent_rerun(", source)

    def test_default_pipeline_has_no_automatic_rerun_loop(self) -> None:
        source = inspect.getsource(factory.full_pipeline)
        self.assertNotIn("prepare_rejected_task_agent_rerun", source)
        parser = factory.build_parser()
        choices = next(
            action.choices for action in parser._actions
            if hasattr(action, "choices") and isinstance(action.choices, dict)
        )
        self.assertIn("rejected-rerun-prepare", choices)

    def test_claimed_popen_exception_is_terminally_rejected_with_raw_proof(self) -> None:
        run_dir, metadata, records = self.claimed_exception_fixture("20260812T000000-popen")
        try:
            with mock.patch.object(factory, "require_valid"):
                gate = factory.finalize_claimed_task_agent_exception(
                    self.data, run_dir, metadata, records,
                    OSError("Popen failed with bearer real-secret"),
                    sensitive_values=("real-secret",),
                )
        finally:
            for _path, handle, _identity in records:
                handle.close()
        self.assertEqual("technical_failure", gate["rejection_kind"])
        self.assertIn("controller_launch_exception", gate["technical_failure_reason_codes"])
        self.assertEqual("rejected", gate["decision"])
        self.assertIsNotNone(factory.task_agent_output_attestation(self.data["sample_id"], run_dir.name))
        self.assertNotIn("real-secret", (run_dir / "run.json").read_text(encoding="utf-8"))
        self.assertFalse((run_dir / "task-agent-collect.json").exists())
        self.assertFalse((run_dir / "verify.json").exists())

    def test_broker_close_exception_writes_failure_proof_and_terminal_rejection(self) -> None:
        run_dir, metadata, records = self.claimed_exception_fixture("20260812T000000-broker")
        broker = mock.Mock(spec=factory.RelayCredentialBroker)
        broker.close.side_effect = OSError("close failed")
        broker._server = None
        broker._thread = None
        broker._credential = "real-secret"
        broker._client_credential = "client-secret"
        broker._stopped_at = None
        broker._upstream = mock.Mock(scheme="https", hostname="relay.invalid")
        with self.assertRaises(factory.BrokerAttestationError) as caught:
            factory.settle_relay_broker(broker, run_dir)
        try:
            with mock.patch.object(factory, "require_valid"):
                gate = factory.finalize_claimed_task_agent_exception(
                    self.data, run_dir, metadata, records, caught.exception,
                    sensitive_values=("real-secret", "client-secret"),
                )
        finally:
            for _path, handle, _identity in records:
                handle.close()
        proof = factory.load_json(run_dir / "relay-broker-attestation.json")
        self.assertEqual("failure", proof["status"])
        self.assertEqual("broker_attestation_failure", proof["failure_reason_code"])
        self.assertEqual("technical_failure", gate["rejection_kind"])
        self.assertIn("broker_attestation_failure", gate["technical_failure_reason_codes"])
        self.assertNotIn("secret", json.dumps(proof).lower())

    def test_output_identity_tamper_becomes_terminal_indeterminate_and_authorizes_fresh_run(self) -> None:
        run_dir, metadata, records = self.claimed_exception_fixture("20260812T000000-tamper")
        path, handle, identity = records[0]
        records[0] = (path, handle, (identity[0], identity[1] + 1))
        try:
            gate = factory.finalize_claimed_task_agent_exception(
                self.data, run_dir, metadata, records, OSError("Popen failed")
            )
        finally:
            for _path, item_handle, _identity in records:
                item_handle.close()
        self.assertEqual("indeterminate_abandonment", gate["rejection_kind"])
        self.assertEqual("indeterminate", factory.load_json(run_dir / "run.json")["status"])
        self.assertIsNone(factory.task_agent_output_attestation(self.data["sample_id"], run_dir.name))
        abandonment = factory.load_json(run_dir / "indeterminate-abandonment.json")
        self.assertIsNone(abandonment["raw_output_proof"])
        evidence = factory.rejected_run_rerun_evidence(self.data, run_dir)
        self.assertEqual("indeterminate_abandonment", evidence["previous_rejection_kind"])

    def test_phase_artifact_and_rerun_authorization_reject_link_identity(self) -> None:
        run_dir = factory.RUNS / self.data["sample_id"] / "20260812T000000-link"
        run_dir.mkdir(parents=True)
        phase = run_dir / "task-agent-prepare.json"
        self.phase(run_dir, phase.name, "task-agent-prepare")
        authorization = run_dir / "rejected-rerun-authorization.json"
        factory.write_json(authorization, {"previous_run_id": "prior"})
        real_check = factory.is_link_or_reparse

        def phase_link(path: Path) -> bool:
            return Path(path) == phase or real_check(Path(path))

        with mock.patch.object(factory, "is_link_or_reparse", side_effect=phase_link):
            self.assertFalse(
                factory.phase_artifact_valid(
                    phase, "pipeline", "task-agent-prepare", status="completed"
                )
            )

        def authorization_link(path: Path) -> bool:
            return Path(path) == authorization or real_check(Path(path))

        with mock.patch.object(
            factory, "is_link_or_reparse", side_effect=authorization_link
        ):
            with self.assertRaisesRegex(factory.FactoryError, "可信普通文件"):
                factory.validate_rejected_rerun_authorization(self.data, run_dir)

    def test_indeterminate_finalizer_treats_broken_forbidden_entry_as_present(self) -> None:
        run_dir = factory.RUNS / self.data["sample_id"] / "20260812T000000-broken"
        run_dir.mkdir(parents=True)
        candidate = run_dir / "candidate"
        real_lexists = factory._path_lexists

        def broken_candidate(path: Path) -> bool:
            return Path(path) == candidate or real_lexists(Path(path))

        with mock.patch.object(factory, "_path_lexists", side_effect=broken_candidate):
            with self.assertRaisesRegex(factory.FactoryError, "collect/verify/candidate"):
                factory.finalize_task_agent_indeterminate_abandonment(
                    self.data,
                    run_dir,
                    {},
                    {"code": "transport_unknown", "detail": "output identity unknown"},
                )


if __name__ == "__main__":
    unittest.main()
