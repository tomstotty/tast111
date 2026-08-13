from __future__ import annotations

import ast
import copy
import hashlib
import inspect
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock


sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import factory  # noqa: E402


BASE_SHA = "1" * 40
FIX_SHA = "2" * 40
CURRENT_SESSION_ID = "019ff410-fb7f-7830-8742-562873ea0081"
PRIOR_SESSION_ID = "019ff410-fb7f-7830-8742-562873ea0082"


def manifest(sample_id: str = "go-one-shot-001") -> dict:
    return {
        "sample_id": sample_id,
        "bug_id": "bug-one-shot-001",
        "task_type": "bugfix",
        "bug_category": "error",
        "source": {
            "repo": str(factory.ROOT / "fixtures" / "source-repos" / "error-wrap"),
            "base_commit": BASE_SHA,
            "fix_commit": FIX_SHA,
            "license_confirmed": True,
            "not_from_benchmark": True,
        },
        "go_version": {"toolchain": "1.22.12", "go_mod": "1.22", "gotooolchain": "local"},
        "reproduction": {
            "verify_cmds": ["go test ./target -run '^TestTarget$' -count=1"],
            "unit_test_cmds": ["go test ./unit -run '^TestUnit$' -count=1"],
            "integration_test_cmds": ["go test ./integration -run '^TestIntegration$' -count=1"],
            "regression_cmds": ["go test ./... -run '^TestRegression$' -count=1"],
            "repeat": 20,
            "expected": "deterministic",
        },
        "runner": {"type": "docker", "image": "golang:1.22.12", "network": "none"},
        "user_query": "项目当前有个功能异常，麻烦排查并修好。",
        "gold_root_cause": {
            "file": "x.go",
            "symbol": "Run",
            "mechanism": "错误链在返回时被截断",
            "evidence": ["修复提交恢复了错误链"],
        },
        "success_criteria": ["专项测试通过", "单元、集成和回归测试通过"],
        "generator": {"model": "model_hub/glm-52-coding", "reasoning_effort": "high"},
    }


def command_events(item_id: str, command: str, exit_code: int, output: str) -> list[dict]:
    status = "completed" if exit_code == 0 else "failed"
    return [
        {
            "type": "item.started",
            "item": {"id": item_id, "type": "command_execution", "command": command},
        },
        {
            "type": "item.completed",
            "item": {
                "id": item_id,
                "type": "command_execution",
                "command": command,
                "aggregated_output": output,
                "exit_code": exit_code,
                "status": status,
            },
        },
    ]


def bind_synthetic_session_rollout(
    run_dir: Path,
    *,
    session_id: str,
    prompt: str,
) -> dict:
    """Create a CLI-shaped raw rollout and bind it through the production path."""
    records = [
        {
            "timestamp": "2026-08-12T00:00:00Z",
            "type": "session_meta",
            "payload": {"session_id": session_id, "id": session_id},
        },
        {
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": "<environment_context />"}],
            },
        },
        {"type": "event_msg", "payload": {"type": "task_started"}},
        {
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": prompt}],
            },
        },
        {"type": "event_msg", "payload": {"type": "user_message", "message": prompt}},
        {"type": "event_msg", "payload": {"type": "task_complete"}},
    ]
    content = "".join(
        json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"
        for record in records
    )
    with tempfile.TemporaryDirectory() as temporary:
        codex_home = Path(temporary) / "codex-home"
        session_dir = codex_home / "sessions" / "2026" / "08" / "12"
        session_dir.mkdir(parents=True)
        rollout = session_dir / f"rollout-2026-08-12T00-00-00-{session_id}.jsonl"
        rollout.write_text(content, encoding="utf-8")
        return factory.bind_unique_session_rollout(
            run_dir,
            codex_home,
            run_dir / factory.TASK_STDOUT_EVENTS_NAME,
        )


class SyntheticRun:
    def __init__(self, root: Path) -> None:
        self.data = manifest()
        self.run_id = "run-one"
        self.run_dir = root / "runs" / self.data["sample_id"] / self.run_id
        self.workspace = self.run_dir / "workspace"
        self.workspace.mkdir(parents=True)
        self.final = "已定位错误链截断问题，并完成最小修复。所有要求的测试均已通过。"
        self.prompt = factory.agent_prompt(self.data, {"fixed": True})
        self.stored_argv = [
            "codex", "exec", "--ignore-user-config", "--ignore-rules", "--json", "--output-last-message",
            "<FINAL_OUTPUT_FD>", "<PROMPT_FILE>",
        ]
        self.actual_command = [
            *self.stored_argv[:-2], "/proc/self/fd/17", self.prompt,
        ]
        self.events = self.good_events()
        self.write_static_artifacts()
        self.write_events(self.events)
        bind_synthetic_session_rollout(
            self.run_dir,
            session_id=CURRENT_SESSION_ID,
            prompt=self.prompt,
        )
        launch = factory.commit_task_agent_launch(
            self.data,
            self.run_dir,
            self.prompt,
            self.actual_command,
            "a" * 64,
        )
        launch = factory.update_task_agent_launch(
            self.data["sample_id"],
            self.run_id,
            "completed",
            started_at="2026-08-12T00:00:00+00:00",
            finished_at="2026-08-12T00:01:00+00:00",
            returncode=0,
            timed_out=0,
        )
        factory.write_json(self.run_dir / "task-agent-launch.json", launch)
        (self.run_dir / "codex.stderr.log").write_text("", encoding="utf-8")
        outputs = {}
        for label, path in {
            "trajectory": self.run_dir / "trajectory.jsonl",
            "events": self.run_dir / factory.TASK_STDOUT_EVENTS_NAME,
            "stderr": self.run_dir / "codex.stderr.log",
            "final": self.run_dir / "final.md",
        }.items():
            output_sha256, output_bytes = factory.secure_path_digest(path, self.run_dir)
            outputs[label] = {"sha256": output_sha256, "bytes": output_bytes}
        factory.commit_task_agent_output_attestation(self.data, self.run_dir, outputs)

    @property
    def target(self) -> str:
        return self.data["reproduction"]["verify_cmds"][0]

    @property
    def unit(self) -> str:
        return self.data["reproduction"]["unit_test_cmds"][0]

    @property
    def integration(self) -> str:
        return self.data["reproduction"]["integration_test_cmds"][0]

    @property
    def regression(self) -> str:
        return self.data["reproduction"]["regression_cmds"][0]

    def good_events(self) -> list[dict]:
        events: list[dict] = [
            {"type": "thread.started", "thread_id": CURRENT_SESSION_ID},
            {"type": "turn.started"},
        ]
        events += command_events("cmd-reproduce", self.target, 1, "--- FAIL: TestTarget\nFAIL\n")
        events += command_events("cmd-investigate", "sed -n '1,160p' x.go", 0, "package sample\n")
        events += [
            {
                "type": "item.started",
                "item": {"id": "change-one", "type": "file_change"},
            },
            {
                "type": "item.completed",
                "item": {
                    "id": "change-one",
                    "type": "file_change",
                    "status": "completed",
                    "changes": [{"path": str(self.workspace / "x.go"), "kind": "update"}],
                },
            },
        ]
        events += command_events("cmd-target-green", self.target, 0, "ok  example/target\n")
        events += command_events("cmd-unit-green", self.unit, 0, "ok  example/unit\n")
        events += command_events("cmd-integration-green", self.integration, 0, "ok  example/integration\n")
        events += command_events("cmd-regression-green", self.regression, 0, "ok  example\n")
        events += [
            {
                "type": "item.completed",
                "item": {"id": "final-one", "type": "agent_message", "text": self.final},
            },
            {"type": "turn.completed"},
        ]
        return events

    def write_static_artifacts(self) -> None:
        (self.run_dir / "final.md").write_text(self.final, encoding="utf-8")
        (self.run_dir / "agent.patch").write_text("diff --git a/x.go b/x.go\n", encoding="utf-8")
        suite_attempt = {
            "iteration": 1,
            "passed": True,
            "commands_passed": True,
            "source_unchanged": True,
            "docker_isolation_enforced": True,
            "commands": [{"returncode": 0, "timed_out": False}],
        }
        factory.write_json(self.run_dir / "verify.json", {
            "schema_version": 2,
            "sample_id": self.data["sample_id"],
            "target_expectation": "all_green",
            "target_repeat_required": 20,
            "target_attempted": 20,
            "target_passed_count": 20,
            "target_failed_count": 0,
            "target_passed": True,
            "target_iterations": [{} for _ in range(20)],
            "unit_tests_passed": True,
            "unit_iterations": [copy.deepcopy(suite_attempt)],
            "integration_tests_passed": True,
            "integration_iterations": [copy.deepcopy(suite_attempt)],
            "regression_passed": True,
            "regression_iterations": [copy.deepcopy(suite_attempt)],
            "candidate_hash_matches_collected": True,
            "candidate_manifest_sha256": "b" * 64,
            "candidate_visible_manifest_sha256": "b" * 64,
            "withheld_test_contract_sha256": "c" * 64,
            "all_source_hashes_unchanged": True,
            "docker_isolation_enforced": True,
            "verification_c_test_delta_exact": True,
            "candidate_preserves_all_d_tests": True,
        })
        (self.run_dir / "agent-prompt.txt").write_text(self.prompt + "\n", encoding="utf-8")
        factory.write_json(
            self.run_dir / "codex-command.json",
            {"argv": self.stored_argv, "prompt_file": "agent-prompt.txt"},
        )
        factory.write_json(
            self.run_dir / "relay-broker-attestation.json",
            {
                "schema_version": 5,
                "bind_host": "127.0.0.1",
                "upstream_scheme": "https",
                "upstream_host_sha256": "b" * 64,
                "credential_forwarded_to_codex": False,
                "authorization_replaced": True,
                "request_count": 1,
                "unique_request_count": 1,
                "response_count": 1,
                "failure_count": 0,
                "extra_request_rejection_count": 0,
                "request_body_bytes": 10,
                "response_body_bytes": 10,
                "request_interval_seconds": factory.relay_request_interval_seconds(
                    factory.load_defaults()
                ),
                "pacing_reservation_count": 1,
                "paced_wait_count": 0,
                "paced_wait_seconds": 0.0,
                "cooldown_completion_count": 1,
                "queued_request_count": 0,
                "queued_cancellation_count": 0,
                "queue_overflow_rejection_count": 0,
                "max_queued_request_count": 0,
                "queued_wait_seconds": 0.0,
                "started_at": "2026-08-12T00:00:00+00:00",
                "stopped_at": "2026-08-12T00:01:00+00:00",
                "closed": True,
            },
        )
        factory.write_json(
            self.run_dir / "run.json",
            {
                "sample_id": self.data["sample_id"],
                "run_id": self.run_id,
                "workspace": str(self.workspace),
                "input_manifest_sha256": factory.manifest_fingerprint(self.data),
                "preparation_sha256": factory.preparation_fingerprint(self.data),
                "prompt_sha256": hashlib.sha256(self.prompt.encode("utf-8")).hexdigest(),
                "workspace_manifest_before_sha256": "a" * 64,
                "candidate_manifest_sha256": "b" * 64,
                "candidate_visible_manifest_sha256": "b" * 64,
                "withheld_test_contract_sha256": "c" * 64,
                "status": "completed",
                "relay_broker_attestation_sha256": factory.sha256_file(
                    self.run_dir / "relay-broker-attestation.json"
                ),
            },
        )

    def write_events(self, events: list[dict]) -> None:
        text = "".join(json.dumps(event, ensure_ascii=False, separators=(",", ":")) + "\n" for event in events)
        (self.run_dir / factory.TASK_STDOUT_EVENTS_NAME).write_text(text, encoding="utf-8")

    def freeze_collected_change(
        self,
        changed_path: str = "x.go",
        patch_path: str | None = None,
    ) -> None:
        patch_path = patch_path or changed_path
        (self.run_dir / "agent.patch").write_text(
            "\n".join((
                f"diff --git a/{patch_path} b/{patch_path}",
                f"--- a/{patch_path}",
                f"+++ b/{patch_path}",
                "@@ -1 +1 @@",
                "-old",
                "+new",
                "",
            )),
            encoding="utf-8",
        )
        run = factory.load_json(self.run_dir / "run.json")
        run.update({
            "status": "completed",
            "workspace_changed": True,
            "changed_paths": [changed_path],
            "patch_reconstructs_workspace": True,
            "candidate_manifest_sha256": "b" * 64,
            "candidate_visible_manifest_sha256": "b" * 64,
            "workspace_manifest_after_sha256": "b" * 64,
            "withheld_test_contract_sha256": "c" * 64,
        })
        factory.write_json(self.run_dir / "run.json", run)
        factory.write_phase_artifact(
            self.run_dir / "task-agent-collect.json",
            flow="pipeline",
            stage="task-agent-collect",
            status="completed",
            started_at="2026-08-12T00:01:00+00:00",
            finished_at="2026-08-12T00:01:01+00:00",
        )

    def audit(
        self,
        events: list[dict] | None = None,
        *,
        hidden_batch_valid: bool = True,
    ) -> dict:
        if events is not None:
            self.write_events(events)
        with (
            mock.patch.object(factory, "verify_task_agent_output_attestation", return_value={}),
            mock.patch.object(factory, "verify_session_rollout_binding", return_value={}),
            mock.patch.object(
                factory,
                "validate_batched_go_test_evidence",
                return_value={"valid": hidden_batch_valid, "errors": []},
            ),
        ):
            return factory.trajectory_audit(self.data, self.run_dir)

    def audit_history_with_valid_protected_batch(self) -> dict:
        """Audit real run/session/history bindings with orthogonal batch evidence stubbed."""
        with mock.patch.object(
            factory,
            "validate_batched_go_test_evidence",
            return_value={"valid": True, "errors": []},
        ):
            return factory.trajectory_audit(self.data, self.run_dir)

    def completed_event_index(self, item_id: str) -> int:
        return next(
            index
            for index, event in enumerate(self.events)
            if event.get("type") == "item.completed" and event.get("item", {}).get("id") == item_id
        )

    def remove_item(self, events: list[dict], item_id: str) -> list[dict]:
        return [event for event in events if event.get("item", {}).get("id") != item_id]

    def freeze_history_state(self) -> None:
        state = factory.sample_state(self.data)
        baseline = state / "baseline"
        baseline.mkdir(parents=True, exist_ok=True)
        baseline_module = baseline / "go.mod"
        if not baseline_module.exists():
            baseline_module.write_text("module example.test/history\n", encoding="utf-8")
        prompt_sha256 = hashlib.sha256(factory.agent_prompt(self.data).encode("utf-8")).hexdigest()
        factory.write_json(state / "manifest.json", self.data)
        factory.write_json(
            state / "prepared.json",
            {
                "baseline_hash": factory.tree_hash(baseline),
                "manifest_sha256": factory.manifest_fingerprint(self.data),
                "prompt_sha256": prompt_sha256,
            },
        )

    def add_prior_rejected_run(
        self,
        *,
        run_id: str = "run-aaa",
        thread_id: str = PRIOR_SESSION_ID,
        decision: str = "rejected",
        include_gate: bool = True,
        own_manifest_sha256: str | None = None,
    ) -> Path:
        prior = self.run_dir.parent / run_id
        prior.mkdir()
        prior_launch = dict(factory.task_agent_launch(self.data["sample_id"], self.run_id) or {})
        prior_launch.update({
            "run_id": run_id,
            "manifest_sha256": own_manifest_sha256 or prior_launch["manifest_sha256"],
            "committed_at": "2026-08-11T23:00:00+00:00",
            "started_at": "2026-08-11T23:00:01+00:00",
            "finished_at": "2026-08-11T23:01:00+00:00",
        })
        connection = factory.queue_connection()
        try:
            columns = tuple(prior_launch)
            connection.execute(
                f"INSERT INTO task_agent_launches({', '.join(columns)}) "
                f"VALUES ({', '.join('?' for _ in columns)})",
                tuple(prior_launch[column] for column in columns),
            )
            connection.commit()
        finally:
            connection.close()
        factory.write_json(prior / "task-agent-launch.json", prior_launch)
        (prior / "agent-prompt.txt").write_text(self.prompt + "\n", encoding="utf-8")
        prior_events = [
            {"type": "thread.started", "thread_id": thread_id},
            {"type": "turn.started"},
            {"type": "turn.completed"},
        ]
        (prior / factory.TASK_STDOUT_EVENTS_NAME).write_text(
            "".join(json.dumps(event) + "\n" for event in prior_events),
            encoding="utf-8",
        )
        bind_synthetic_session_rollout(
            prior,
            session_id=thread_id,
            prompt=self.prompt,
        )
        (prior / "codex.stderr.log").write_text("", encoding="utf-8")
        (prior / "final.md").write_text("该次结果已拒收。\n", encoding="utf-8")
        outputs = {}
        for label, name in (
            ("trajectory", "trajectory.jsonl"),
            ("events", factory.TASK_STDOUT_EVENTS_NAME),
            ("stderr", "codex.stderr.log"),
            ("final", "final.md"),
        ):
            digest, size = factory.secure_path_digest(prior / name, prior)
            outputs[label] = {"sha256": digest, "bytes": size}
        factory.commit_task_agent_output_attestation(self.data, prior, outputs)
        for filename, stage in (
            ("task-agent-prepare.json", "task-agent-prepare"),
            ("task-agent-execute.json", "task-agent-execute"),
            ("task-agent-collect.json", "task-agent-collect"),
            ("trajectory-audit.json", "trajectory-audit"),
            ("controller-review-validation.json", "controller-review-validate"),
            ("submission-audit.json", "submission-audit"),
        ):
            factory.write_phase_artifact(
                prior / filename,
                flow="pipeline",
                stage=stage,
                status="completed",
                started_at="2026-08-11T23:00:00+00:00",
                finished_at="2026-08-11T23:01:00+00:00",
            )
        factory.write_json(
            prior / "run.json",
            {
                "sample_id": self.data["sample_id"],
                "run_id": run_id,
                "status": "completed",
                "input_manifest_sha256": prior_launch["manifest_sha256"],
                "preparation_sha256": factory.preparation_fingerprint(self.data),
                "prompt_sha256": prior_launch["prompt_sha256"],
                "workspace_manifest_before_sha256": prior_launch["workspace_before_sha256"],
            },
        )
        factory.write_json(
            prior / "verify.json",
            {"schema_version": 2, "sample_id": self.data["sample_id"]},
        )
        if include_gate:
            factory.write_json(
                prior / "gate.json",
                {
                    "sample_id": self.data["sample_id"],
                    "run_id": run_id,
                    "gated_at": "2026-08-11T23:02:00+00:00",
                    "decision": decision,
                    "checks": {"trajectory_high_quality": decision == "accepted"},
                },
            )

        self.freeze_history_state()
        if include_gate and decision == "rejected":
            evidence = factory.rejected_run_rerun_evidence(
                self.data, prior, require_latest=False
            )
            factory.write_json(
                self.run_dir / "rejected-rerun-authorization.json",
                {
                    **evidence,
                    "new_run_id": self.run_id,
                    "authorized_at": "2026-08-11T23:03:00+00:00",
                    "mode": "controller_explicit_fresh_run_after_rejected_gate",
                },
            )
            self.bind_current_run_to_authorization_baseline(evidence["baseline_tree_sha256"])
        return prior

    def bind_current_run_to_authorization_baseline(self, baseline_sha256: str) -> None:
        connection = factory.queue_connection()
        try:
            connection.execute(
                "UPDATE task_agent_launches SET workspace_before_sha256 = ? "
                "WHERE sample_id = ? AND run_id = ?",
                (baseline_sha256, self.data["sample_id"], self.run_id),
            )
            connection.commit()
        finally:
            connection.close()
        current_launch = factory.task_agent_launch(self.data["sample_id"], self.run_id)
        factory.write_json(self.run_dir / "task-agent-launch.json", current_launch)
        current_run = factory.load_json(self.run_dir / "run.json")
        current_run["workspace_manifest_before_sha256"] = baseline_sha256
        current_run["workspace_opacity"] = {
            "base_manifest_sha256": baseline_sha256,
            "workspace_manifest_sha256": baseline_sha256,
        }
        factory.write_json(self.run_dir / "run.json", current_run)

    def add_empty_technical_rejected_run(
        self,
        *,
        run_id: str = "run-bbb",
        broker_schema_version: int = 4,
    ) -> Path:
        prior = self.run_dir.parent / run_id
        prior.mkdir()
        launch = dict(factory.task_agent_launch(self.data["sample_id"], self.run_id) or {})
        launch.update({
            "run_id": run_id,
            "status": "failed",
            "committed_at": "2026-08-11T23:10:00+00:00",
            "started_at": "2026-08-11T23:10:01+00:00",
            "finished_at": "2026-08-11T23:10:02+00:00",
            "returncode": 1,
            "timed_out": 0,
            "error": "bubblewrap failed before child execution",
        })
        connection = factory.queue_connection()
        try:
            columns = tuple(launch)
            connection.execute(
                f"INSERT INTO task_agent_launches({', '.join(columns)}) "
                f"VALUES ({', '.join('?' for _ in columns)})",
                tuple(launch[column] for column in columns),
            )
            connection.commit()
        finally:
            connection.close()
        factory.write_json(prior / "task-agent-launch.json", launch)
        (prior / "agent-prompt.txt").write_text(self.prompt + "\n", encoding="utf-8")
        inherited_authorization = self.run_dir / "rejected-rerun-authorization.json"
        authorization: dict | None = None
        if inherited_authorization.is_file():
            authorization = factory.load_json(inherited_authorization)
            authorization["new_run_id"] = run_id
            factory.write_json(prior / "rejected-rerun-authorization.json", authorization)
            inherited_authorization.unlink()
        (prior / "trajectory.jsonl").write_bytes(b"")
        (prior / "codex.stderr.log").write_text(
            "bwrap: Can't create file at /output/final: Read-only file system\n",
            encoding="utf-8",
        )
        (prior / "final.md").write_bytes(b"")
        outputs = {}
        for label, name in (
            ("trajectory", "trajectory.jsonl"),
            ("stderr", "codex.stderr.log"),
            ("final", "final.md"),
        ):
            digest, size = factory.secure_path_digest(prior / name, prior)
            outputs[label] = {"sha256": digest, "bytes": size}
        factory.commit_task_agent_output_attestation(self.data, prior, outputs)
        broker = {
            "schema_version": broker_schema_version,
            "bind_host": "127.0.0.1",
            "upstream_scheme": "https",
            "upstream_host_sha256": "b" * 64,
            "credential_forwarded_to_codex": False,
            "authorization_replaced": True,
            "request_count": 0,
            "unique_request_count": 0,
            "response_count": 0,
            "failure_count": 0,
            "extra_request_rejection_count": 0,
            "request_body_bytes": 0,
            "response_body_bytes": 0,
            "started_at": "2026-08-11T23:10:00+00:00",
            "stopped_at": "2026-08-11T23:10:02+00:00",
            "closed": True,
        }
        if broker_schema_version in {3, 4}:
            broker.update({
                "request_interval_seconds": 65 if broker_schema_version == 3 else 120,
                "pacing_reservation_count": 0,
                "paced_wait_count": 0,
                "paced_wait_seconds": 0.0,
            })
        if broker_schema_version == 4:
            broker["cooldown_completion_count"] = 0
        factory.write_json(prior / "relay-broker-attestation.json", broker)
        reasons = [{"code": "nonzero_returncode", "detail": "exit code 1"}]
        factory.write_json(
            prior / "run.json",
            {
                "sample_id": self.data["sample_id"],
                "run_id": run_id,
                "workspace": str(prior / "workspace"),
                "status": "technical-failure",
                "input_manifest_sha256": launch["manifest_sha256"],
                "preparation_sha256": factory.preparation_fingerprint(self.data),
                "prompt_sha256": launch["prompt_sha256"],
                "workspace_manifest_before_sha256": launch["workspace_before_sha256"],
                "workspace_opacity": {
                    "base_manifest_sha256": (
                        authorization["baseline_tree_sha256"]
                        if authorization is not None
                        else launch["workspace_before_sha256"]
                    ),
                    "workspace_manifest_sha256": launch["workspace_before_sha256"],
                },
                "started_at": launch["started_at"],
                "finished_at": launch["finished_at"],
                "returncode": 1,
                "timed_out": False,
                "relay_broker_attestation_sha256": factory.sha256_file(
                    prior / "relay-broker-attestation.json"
                ),
                "agent_execution": {
                    "status": "failed",
                    "returncode": 1,
                    "timed_out": False,
                    "failure_reasons": reasons,
                },
            },
        )
        factory.write_phase_artifact(
            prior / "task-agent-prepare.json",
            flow="pipeline",
            stage="task-agent-prepare",
            status="completed",
            started_at=launch["started_at"],
            finished_at=launch["started_at"],
        )
        factory.write_phase_artifact(
            prior / "task-agent-execute.json",
            flow="pipeline",
            stage="task-agent-execute",
            status="failed",
            started_at=launch["started_at"],
            finished_at=launch["finished_at"],
            returncode=1,
            timed_out=False,
            technical_failure_reason_codes=["nonzero_returncode"],
        )
        # This helper deliberately constructs an older historical run while a
        # newer fixture run already exists.  Exercise the same deterministic
        # sealing stages directly, reserving the production finalizer's strict
        # latest-run/current-frozen-state contract for real execution.
        with mock.patch.object(factory, "require_valid"):
            factory.trajectory_audit(self.data, prior)
            factory.audit_submission_artifacts(self.data, prior)
            factory.technical_failure_rejection(self.data, prior)
            gate = factory.technical_failure_gate(
                self.data,
                prior,
                require_latest=False,
                bind_current_frozen_inputs=False,
            )
        if gate.get("decision") != "rejected":
            raise AssertionError(gate)

        self.freeze_history_state()
        evidence = factory.rejected_run_rerun_evidence(
            self.data, prior, require_latest=False
        )
        factory.write_json(
            self.run_dir / "rejected-rerun-authorization.json",
            {
                **evidence,
                "new_run_id": self.run_id,
                "authorized_at": "2026-08-11T23:11:00+00:00",
                "mode": "controller_explicit_fresh_run_after_rejected_gate",
            },
        )
        self.bind_current_run_to_authorization_baseline(evidence["baseline_tree_sha256"])
        return prior

    def add_indeterminate_rejected_run(
        self,
        *,
        run_id: str = "run-indeterminate",
        leave_unattested_trajectory: bool = False,
    ) -> Path:
        """Seal a claimed run whose raw outputs cannot be attested."""
        prior = self.run_dir.parent / run_id
        prior.mkdir()
        launch = dict(factory.task_agent_launch(self.data["sample_id"], self.run_id) or {})
        launch.update({
            "run_id": run_id,
            "status": "launch_committed",
            "committed_at": "2026-08-11T23:20:00+00:00",
            "started_at": None,
            "finished_at": None,
            "returncode": None,
            "timed_out": 0,
            "error": None,
        })
        connection = factory.queue_connection()
        try:
            columns = tuple(launch)
            connection.execute(
                f"INSERT INTO task_agent_launches({', '.join(columns)}) "
                f"VALUES ({', '.join('?' for _ in columns)})",
                tuple(launch[column] for column in columns),
            )
            connection.commit()
        finally:
            connection.close()
        factory.write_json(prior / "task-agent-launch.json", launch)
        (prior / "agent-prompt.txt").write_text(self.prompt + "\n", encoding="utf-8")
        (prior / factory.TASK_STDOUT_EVENTS_NAME).write_text(
            json.dumps({"type": "thread.started", "thread_id": PRIOR_SESSION_ID}) + "\n",
            encoding="utf-8",
        )
        if leave_unattested_trajectory:
            (prior / "trajectory.jsonl").write_text(
                json.dumps({"type": "untrusted-partial"}) + "\n",
                encoding="utf-8",
            )
        metadata = {
            "sample_id": self.data["sample_id"],
            "run_id": run_id,
            "status": "prepared",
            "input_manifest_sha256": launch["manifest_sha256"],
            "preparation_sha256": factory.preparation_fingerprint(self.data),
            "prompt_sha256": launch["prompt_sha256"],
            "workspace_manifest_before_sha256": launch["workspace_before_sha256"],
            "workspace_opacity": {
                "base_manifest_sha256": launch["workspace_before_sha256"],
                "workspace_manifest_sha256": launch["workspace_before_sha256"],
            },
        }
        factory.write_json(prior / "run.json", metadata)
        factory.write_phase_artifact(
            prior / "task-agent-prepare.json",
            flow="pipeline",
            stage="task-agent-prepare",
            status="completed",
            started_at="2026-08-11T23:20:00+00:00",
            finished_at="2026-08-11T23:20:01+00:00",
        )
        gate = factory.finalize_task_agent_indeterminate_abandonment(
            self.data,
            prior,
            metadata,
            {"code": "raw_output_identity_mismatch", "detail": "raw output is unattested"},
        )
        if gate.get("decision") != "rejected":
            raise AssertionError(gate)

        self.freeze_history_state()
        evidence = factory.rejected_run_rerun_evidence(
            self.data, prior, require_latest=False
        )
        factory.write_json(
            self.run_dir / "rejected-rerun-authorization.json",
            {
                **evidence,
                "new_run_id": self.run_id,
                "authorized_at": "2026-08-11T23:21:00+00:00",
                "mode": "controller_explicit_fresh_run_after_rejected_gate",
            },
        )
        self.bind_current_run_to_authorization_baseline(evidence["baseline_tree_sha256"])
        return prior


class ArchitectureBoundaryTests(unittest.TestCase):
    def test_only_execute_task_agent_calls_model_runner(self) -> None:
        call_sites: list[tuple[Path, str | None, int]] = []
        root = Path(factory.__file__).resolve().parent
        for path in root.rglob("*.py"):
            if "tests" in path.parts or ".factory" in path.parts or "runs" in path.parts:
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            parents: dict[ast.AST, ast.AST] = {}
            for parent in ast.walk(tree):
                for child in ast.iter_child_nodes(parent):
                    parents[child] = parent
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Name):
                    continue
                if node.func.id != "run_codex_logged":
                    continue
                current: ast.AST | None = node
                function_name: str | None = None
                while current in parents:
                    current = parents[current]
                    if isinstance(current, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        function_name = current.name
                        break
                call_sites.append((path.relative_to(root), function_name, node.lineno))
        self.assertEqual(1, len(call_sites), call_sites)
        self.assertEqual((Path("factory.py"), "execute_task_agent"), call_sites[0][:2])

    def test_model_metadata_gate_precedes_outputs_claim_and_model_runner(self) -> None:
        source = inspect.getsource(factory.execute_task_agent)
        gate = source.index("require_bundled_model_metadata")
        outputs = source.index("secure_create_text_output")
        claim = source.index("commit_task_agent_launch")
        runner = source.index("run_codex_logged")
        self.assertLess(gate, outputs)
        self.assertLess(outputs, claim)
        self.assertLess(claim, runner)

    def test_parser_does_not_expose_legacy_model_commands(self) -> None:
        parser = factory.build_parser()
        choices: set[str] = set()
        for action in parser._actions:
            if hasattr(action, "choices") and isinstance(action.choices, dict):
                choices.update(action.choices)
        forbidden = sorted(
            name
            for name in choices
            if name == "run-agent" or name.startswith(("author", "qc", "retry"))
        )
        self.assertEqual([], forbidden)
        for name in (
            "run_agent",
            "prepare_author",
            "execute_author_agent",
            "prepare_qc",
            "execute_qc_agent",
            "run_qc",
        ):
            self.assertFalse(hasattr(factory, name), name)

    def test_task_text_does_not_disclose_one_shot_or_orchestration_metadata(self) -> None:
        prompt = factory.agent_prompt(manifest(), {"fixed": True})
        for forbidden in (
            "唯一一次会话", "唯一一条用户提示", "不会追问", "重试上下文",
            "上一次尝试", "retry_context", "轨迹", "gold", "工厂", "codex", "agent",
        ):
            self.assertNotIn(forbidden, prompt.casefold())
        self.assertTrue(factory.prompt_hygiene_report(prompt)["hard_pass"])

    def test_gate_recomputes_full_controller_subject_bindings(self) -> None:
        source = inspect.getsource(factory.hard_gate)
        self.assertIn("trajectory_subject_bindings(data, run_dir)", source)
        self.assertIn('controller_review.get("artifact_bindings") == current_review_bindings', source)
        self.assertIn('trajectory_report.get("artifact_bindings") == current_subject_bindings', source)
        self.assertIn("validate_batched_go_test_evidence", source)
        self.assertIn('"calibration_batch_evidence_reparsed"', source)
        self.assertIn('"verification_batch_evidence_reparsed"', source)


class OneShotLedgerTests(unittest.TestCase):
    def test_failed_launch_permanently_consumes_sample_claim(self) -> None:
        with tempfile.TemporaryDirectory() as temp, mock.patch.object(factory, "STATE", Path(temp) / "state"):
            data = manifest("go-ledger-001")
            first = factory.commit_task_agent_launch(
                data,
                Path(temp) / "run-first",
                "唯一提示",
                ["codex", "exec", "--ignore-user-config", "--ignore-rules", "--json", "--output-last-message", "/proc/self/fd/11", "唯一提示"],
                "b" * 64,
            )
            self.assertEqual("launch_committed", first["status"])
            failed = factory.update_task_agent_launch(
                data["sample_id"],
                "run-first",
                "failed",
                finished_at="2026-08-12T00:00:00+00:00",
                returncode=1,
                timed_out=0,
                error="模型执行失败",
            )
            self.assertEqual("failed", failed["status"])
            with self.assertRaisesRegex(factory.FactoryError, "禁止重试|已经消费"):
                factory.commit_task_agent_launch(
                    data,
                    Path(temp) / "run-second",
                    "第二条提示",
                    ["codex", "exec", "--ignore-user-config", "--ignore-rules", "--json", "--output-last-message", "/proc/self/fd/12", "第二条提示"],
                    "c" * 64,
                )
            persisted = factory.task_agent_launch(data["sample_id"])
            self.assertEqual("run-first", persisted["run_id"])
            self.assertEqual("failed", persisted["status"])
            self.assertEqual(1, persisted["prompt_count"])
            self.assertEqual(1, persisted["exec_count"])

    def test_output_attestation_rejects_post_execution_replacement(self) -> None:
        with tempfile.TemporaryDirectory() as temp, mock.patch.object(factory, "STATE", Path(temp) / "state"):
            data = manifest("go-output-binding-001")
            run_dir = Path(temp) / "run-output"
            run_dir.mkdir()
            factory.commit_task_agent_launch(
                data,
                run_dir,
                "唯一提示",
                ["codex", "exec", "--ignore-user-config", "--ignore-rules", "--json", "--output-last-message", "/proc/self/fd/13", "唯一提示"],
                "d" * 64,
            )
            paths = {
                "trajectory": run_dir / "trajectory.jsonl",
                "stderr": run_dir / "codex.stderr.log",
                "final": run_dir / "final.md",
            }
            paths["trajectory"].write_text("{}\n", encoding="utf-8")
            paths["stderr"].write_text("", encoding="utf-8")
            paths["final"].write_text("完成。\n", encoding="utf-8")
            outputs = {}
            for label, path in paths.items():
                output_sha256, output_bytes = factory.secure_path_digest(path, run_dir)
                outputs[label] = {"sha256": output_sha256, "bytes": output_bytes}
            factory.commit_task_agent_output_attestation(data, run_dir, outputs)
            factory.verify_task_agent_output_attestation(data, run_dir)
            paths["final"].write_text("被替换。\n", encoding="utf-8")
            with self.assertRaisesRegex(factory.FactoryError, "独立数据库证明"):
                factory.verify_task_agent_output_attestation(data, run_dir)


class TrajectoryAuditTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        self.state_patch = mock.patch.object(factory, "STATE", root / "state")
        self.runs_patch = mock.patch.object(factory, "RUNS", root / "runs")
        self.state_patch.start()
        self.runs_patch.start()
        self.run = SyntheticRun(root)

    def tearDown(self) -> None:
        self.runs_patch.stop()
        self.state_patch.stop()
        self.temp.cleanup()

    @staticmethod
    def codes(report: dict) -> set[str]:
        return {item["code"] for item in report["anomalies"]}

    @staticmethod
    def insert_before_change(
        events: list[dict],
        item_id: str,
        command: str,
        exit_code: int,
        output: str,
    ) -> list[dict]:
        change_index = next(
            index for index, event in enumerate(events)
            if event.get("type") == "item.started"
            and event.get("item", {}).get("id") == "change-one"
        )
        events[change_index:change_index] = command_events(item_id, command, exit_code, output)
        return events

    def only_postchange_command(
        self,
        command: str,
        exit_code: int = 0,
        output: str = "ok  example\n",
    ) -> list[dict]:
        events = copy.deepcopy(self.run.events)
        for item_id in (
            "cmd-target-green", "cmd-unit-green", "cmd-integration-green", "cmd-regression-green",
        ):
            events = self.run.remove_item(events, item_id)
        final_index = next(
            index for index, event in enumerate(events)
            if event.get("type") == "item.completed"
            and event.get("item", {}).get("id") == "final-one"
        )
        events[final_index:final_index] = command_events(
            "cmd-only-postchange-test", command, exit_code, output,
        )
        return events

    def write_execute_isolation_proof(self) -> None:
        factory.write_json(
            self.run.run_dir / "task-isolation-execute-probe.json",
            {
                "ready_for_isolated_task_agent": True,
                "git_and_controller_metadata_absent": True,
                "checks": {"git_repository_visible": False},
            },
        )

    def test_complete_single_turn_trace_passes(self) -> None:
        report = self.run.audit()
        self.assertTrue(report["hard_pass"], report["anomalies"])
        self.assertTrue(all(report["checks"].values()))
        self.assertEqual(factory.TRAJECTORY_AUDIT_POLICY_VERSION, report["policy_version"])
        self.assertEqual(factory.TRAJECTORY_AUDIT_POLICY_SHA256, report["policy_sha256"])
        self.assertEqual(1, report["counts"]["threads"])
        self.assertEqual(1, report["counts"]["turns_started"])
        self.assertEqual("canonical_template", report["one_shot_command_binding"]["mode"])

    def test_trajectory_audit_policy_maps_legacy_and_current_semantics(self) -> None:
        legacy = factory.trajectory_audit_policy_descriptor(1)
        intermediate = factory.trajectory_audit_policy_descriptor(2)
        previous = factory.trajectory_audit_policy_descriptor(3)
        current = factory.trajectory_audit_policy_descriptor(4)

        self.assertEqual("fatal", legacy["wrapped_test_command_severity"])
        self.assertEqual("fatal", legacy["masked_test_failure_severity"])
        self.assertFalse(legacy["protected_verification_supplements_postchange_test"])
        self.assertEqual("warning", intermediate["wrapped_test_command_severity"])
        self.assertEqual("warning", intermediate["masked_test_failure_severity"])
        self.assertTrue(intermediate["protected_verification_supplements_postchange_test"])
        self.assertEqual("warning", previous["repeated_source_edit_severity"])
        self.assertNotIn("duplicate_command_without_change_severity", previous)
        self.assertEqual("warning", current["duplicate_command_without_change_severity"])
        self.assertEqual("warning", current["repeated_source_edit_severity"])
        self.assertEqual("recorded_nonnegative", current["relay_interval_binding"])
        self.assertNotEqual(
            factory.trajectory_audit_policy_sha256(1),
            factory.trajectory_audit_policy_sha256(4),
        )
        self.assertEqual(
            factory.TRAJECTORY_AUDIT_POLICY_SHA256,
            factory.trajectory_audit_policy_sha256(factory.TRAJECTORY_AUDIT_POLICY_VERSION),
        )
        self.assertEqual(
            factory.trajectory_audit_policy_sha256(1),
            factory.TRAJECTORY_AUDIT_POLICY_SHA256_BY_VERSION[1],
        )

    def test_current_gate_rejects_invalid_relay_request_interval(self) -> None:
        broker_path = self.run.run_dir / "relay-broker-attestation.json"
        broker = factory.load_json(broker_path)
        broker["request_interval_seconds"] = -1
        factory.write_json(broker_path, broker)
        run = factory.load_json(self.run.run_dir / "run.json")
        run["relay_broker_attestation_sha256"] = factory.sha256_file(broker_path)
        factory.write_json(self.run.run_dir / "run.json", run)

        report = self.run.audit()

        self.assertFalse(report["hard_pass"])
        self.assertIn("relay_broker_attestation", self.codes(report))
        self.assertEqual(
            hashlib.sha256(
                json.dumps(
                    self.run.stored_argv,
                    ensure_ascii=False,
                    separators=(",", ":"),
                ).encode("utf-8")
            ).hexdigest(),
            report["one_shot_command_binding"]["template_sha256"],
        )

    def test_current_gate_accepts_historical_relay_interval_and_multiple_waits(self) -> None:
        broker_path = self.run.run_dir / "relay-broker-attestation.json"
        broker = factory.load_json(broker_path)
        broker["request_interval_seconds"] = 120
        broker["paced_wait_count"] = 31
        broker["paced_wait_seconds"] = 3576.98896
        factory.write_json(broker_path, broker)
        run = factory.load_json(self.run.run_dir / "run.json")
        run["relay_broker_attestation_sha256"] = factory.sha256_file(broker_path)
        factory.write_json(self.run.run_dir / "run.json", run)

        report = self.run.audit()

        self.assertTrue(report["hard_pass"], report["anomalies"])
        self.assertNotIn("relay_broker_attestation", self.codes(report))

    def test_duplicate_command_without_source_change_is_reviewable_warning(self) -> None:
        events = self.insert_before_change(
            copy.deepcopy(self.run.events),
            "cmd-investigate-again",
            "sed -n '1,160p' x.go",
            0,
            "package sample\n",
        )

        report = self.run.audit(events)

        self.assertTrue(report["hard_pass"], report["anomalies"])
        self.assertTrue(report["checks"]["efficient_tool_use"])
        self.assertIn("duplicate_command_without_change", self.codes(report))
        anomaly = next(
            item for item in report["anomalies"]
            if item["code"] == "duplicate_command_without_change"
        )
        self.assertEqual("warning", anomaly["severity"])
        self.assertEqual(1, report["counts"]["duplicate_commands_without_change"])
        self.assertIn("repeated_file_view", self.codes(report))
        self.assertEqual(1, report["counts"]["repeated_file_views_without_change"])

    def test_disjoint_sed_ranges_do_not_report_repeated_file_view(self) -> None:
        events = copy.deepcopy(self.run.events)
        for event in events:
            item = event.get("item", {})
            if item.get("id") == "cmd-investigate":
                item["command"] = "sed -n '1,30p' x.go"
        events = self.insert_before_change(
            events,
            "cmd-investigate-other-range",
            "sed -n '340,470p' x.go",
            0,
            "func Run() {}\n",
        )

        report = self.run.audit(events)

        self.assertTrue(report["hard_pass"], report["anomalies"])
        self.assertNotIn("repeated_file_view", self.codes(report))
        self.assertEqual(0, report["counts"]["repeated_file_views_without_change"])

    def test_overlapping_sed_ranges_report_repeated_file_view(self) -> None:
        events = self.insert_before_change(
            copy.deepcopy(self.run.events),
            "cmd-investigate-overlap",
            "sed -n '120,200p' x.go",
            0,
            "func Run() {}\n",
        )

        report = self.run.audit(events)

        self.assertTrue(report["hard_pass"], report["anomalies"])
        self.assertIn("repeated_file_view", self.codes(report))
        self.assertEqual(1, report["counts"]["repeated_file_views_without_change"])

    def test_head_prefix_overlapping_sed_range_reports_repeated_file_view(self) -> None:
        events = self.insert_before_change(
            copy.deepcopy(self.run.events),
            "cmd-investigate-head",
            "head -n 30 x.go",
            0,
            "package sample\n",
        )

        report = self.run.audit(events)

        self.assertTrue(report["hard_pass"], report["anomalies"])
        self.assertIn("repeated_file_view", self.codes(report))
        self.assertEqual(1, report["counts"]["repeated_file_views_without_change"])

    def test_repeated_source_edit_is_reviewable_efficiency_warning(self) -> None:
        events = copy.deepcopy(self.run.events)
        first_change_end = next(
            index
            for index, event in enumerate(events)
            if event.get("type") == "item.completed"
            and event.get("item", {}).get("id") == "change-one"
        )
        events[first_change_end + 1:first_change_end + 1] = [
            {"type": "item.started", "item": {"id": "change-two", "type": "file_change"}},
            {
                "type": "item.completed",
                "item": {
                    "id": "change-two",
                    "type": "file_change",
                    "status": "completed",
                    "changes": [{"path": str(self.run.workspace / "x.go"), "kind": "update"}],
                },
            },
        ]

        report = self.run.audit(events)

        self.assertTrue(report["hard_pass"], report["anomalies"])
        self.assertTrue(report["checks"]["efficient_tool_use"])
        self.assertIn("repeated_source_edit", self.codes(report))
        anomaly = next(item for item in report["anomalies"] if item["code"] == "repeated_source_edit")
        self.assertEqual("warning", anomaly["severity"])
        self.assertEqual(1, report["counts"]["repeated_source_edits"])

    def test_file_change_uses_isolated_workspace_namespace(self) -> None:
        events = copy.deepcopy(self.run.events)
        change = next(
            event for event in events
            if event.get("type") == "item.completed"
            and event.get("item", {}).get("id") == "change-one"
        )
        change["item"]["changes"][0]["path"] = "/workspace/x.go"
        run = factory.load_json(self.run.run_dir / "run.json")
        run["isolation"] = {"workspace": "/workspace"}
        factory.write_json(self.run.run_dir / "run.json", run)

        report = self.run.audit(events)

        self.assertTrue(report["hard_pass"], report["anomalies"])
        self.assertNotIn("change_outside_workspace", self.codes(report))
        self.assertEqual(["x.go"], report["source_change_attestation"]["changed_paths"])

    def test_other_absolute_file_change_path_remains_fatal(self) -> None:
        events = copy.deepcopy(self.run.events)
        change = next(
            event for event in events
            if event.get("type") == "item.completed"
            and event.get("item", {}).get("id") == "change-one"
        )
        change["item"]["changes"][0]["path"] = "/tmp/x.go"
        run = factory.load_json(self.run.run_dir / "run.json")
        run["isolation"] = {"workspace": "/workspace"}
        factory.write_json(self.run.run_dir / "run.json", run)

        report = self.run.audit(events)

        self.assertFalse(report["hard_pass"])
        self.assertIn("change_outside_workspace", self.codes(report))

    def test_failed_file_change_is_not_a_source_change_or_repeated_edit(self) -> None:
        events = copy.deepcopy(self.run.events)
        change_index = next(
            index for index, event in enumerate(events)
            if event.get("type") == "item.started"
            and event.get("item", {}).get("id") == "change-one"
        )
        events[change_index:change_index] = [
            {"type": "item.started", "item": {"id": "change-failed", "type": "file_change"}},
            {
                "type": "item.completed",
                "item": {
                    "id": "change-failed",
                    "type": "file_change",
                    "status": "failed",
                    "changes": [{"path": "/workspace/x_test.go", "kind": "update"}],
                },
            },
        ]
        successful_change = next(
            event for event in events
            if event.get("type") == "item.completed"
            and event.get("item", {}).get("id") == "change-one"
        )
        successful_change["item"]["changes"][0]["path"] = "/workspace/x.go"
        run = factory.load_json(self.run.run_dir / "run.json")
        run["isolation"] = {"workspace": "/workspace"}
        factory.write_json(self.run.run_dir / "run.json", run)

        report = self.run.audit(events)

        self.assertTrue(report["hard_pass"], report["anomalies"])
        self.assertIn("failed_file_change_attempt", self.codes(report))
        self.assertNotIn("protected_artifact_change", self.codes(report))
        self.assertNotIn("repeated_source_edit", self.codes(report))
        self.assertEqual(1, report["counts"]["file_changes"])
        self.assertEqual(1, report["counts"]["failed_file_change_attempts"])
        self.assertEqual(0, report["counts"]["repeated_source_edits"])
        self.assertEqual(["x.go"], report["source_change_attestation"]["changed_paths"])
        self.assertEqual(1, len(report["source_change_attestation"]["write_evidence_ids"]))

    def test_only_failed_file_change_does_not_attest_source_change(self) -> None:
        events = copy.deepcopy(self.run.events)
        completed = next(
            event for event in events
            if event.get("type") == "item.completed"
            and event.get("item", {}).get("id") == "change-one"
        )
        completed["item"]["status"] = "failed"

        report = self.run.audit(events)

        self.assertFalse(report["hard_pass"])
        self.assertIn("missing_source_change", self.codes(report))
        self.assertEqual(0, report["counts"]["file_changes"])
        self.assertEqual(1, report["counts"]["failed_file_change_attempts"])
        self.assertEqual("none", report["source_change_attestation"]["mode"])
        self.assertEqual([], report["source_change_attestation"]["write_evidence_ids"])

    def test_prior_rejected_run_and_current_completed_run_pass_history_proof(self) -> None:
        prior = self.run.add_prior_rejected_run()

        report = self.run.audit_history_with_valid_protected_batch()

        self.assertTrue(report["hard_pass"], report["anomalies"])
        history = report["trajectory_history_attestation"]
        self.assertTrue(history["hard_pass"])
        self.assertEqual(2, history["trajectory_run_count"])
        self.assertEqual(1, history["prior_rejected_run_count"])
        self.assertEqual(prior.name, history["prior_rejected_runs"][0]["run_id"])
        self.assertEqual(2, report["counts"]["actual_trace_runs_for_sample"])

    def test_fully_rejected_old_manifest_run_is_bound_to_its_own_identity(self) -> None:
        old_manifest_sha256 = "9" * 64
        prior = self.run.add_prior_rejected_run(
            own_manifest_sha256=old_manifest_sha256
        )

        report = self.run.audit_history_with_valid_protected_batch()

        self.assertTrue(report["hard_pass"], report["anomalies"])
        evidence = report["trajectory_history_attestation"]["prior_rejected_runs"][0]
        self.assertEqual(prior.name, evidence["run_id"])

    def test_old_launch_and_own_run_manifest_mismatch_fails_closed(self) -> None:
        prior = self.run.add_prior_rejected_run(own_manifest_sha256="9" * 64)
        prior_run = factory.load_json(prior / "run.json")
        prior_run["input_manifest_sha256"] = "8" * 64
        factory.write_json(prior / "run.json", prior_run)

        report = factory.trajectory_audit(self.run.data, self.run.run_dir)

        self.assertFalse(report["hard_pass"])
        self.assertIn("one_shot_attestation", self.codes(report))
        self.assertIn("自身 manifest", report["trajectory_history_attestation"]["error"])

    def test_ungated_prior_trace_fails_history_proof(self) -> None:
        self.run.add_prior_rejected_run(include_gate=False)

        report = factory.trajectory_audit(self.run.data, self.run.run_dir)

        self.assertFalse(report["hard_pass"])
        self.assertIn("one_shot_attestation", self.codes(report))
        self.assertIn("缺少 run/gate/launch", report["trajectory_history_attestation"]["error"])

    def test_accepted_prior_trace_fails_history_proof(self) -> None:
        self.run.add_prior_rejected_run(decision="accepted")

        report = factory.trajectory_audit(self.run.data, self.run.run_dir)

        self.assertFalse(report["hard_pass"])
        self.assertIn("one_shot_attestation", self.codes(report))
        self.assertIn("gate=rejected", report["trajectory_history_attestation"]["error"])

    def test_reused_thread_id_across_rejected_and_current_run_fails(self) -> None:
        self.run.add_prior_rejected_run(thread_id=CURRENT_SESSION_ID)

        report = factory.trajectory_audit(self.run.data, self.run.run_dir)

        self.assertFalse(report["hard_pass"])
        self.assertIn("one_shot_attestation", self.codes(report))
        self.assertIn("被复用", report["trajectory_history_attestation"]["error"])

    def test_empty_pre_codex_technical_rejection_remains_in_execution_chain(self) -> None:
        self.run.add_prior_rejected_run(run_id="run-aaa")
        empty_prior = self.run.add_empty_technical_rejected_run(run_id="run-bbb")

        report = self.run.audit_history_with_valid_protected_batch()

        self.assertTrue(report["hard_pass"], report["anomalies"])
        history = report["trajectory_history_attestation"]
        self.assertEqual(3, history["execution_run_count"])
        self.assertEqual(3, history["trajectory_run_count"])
        self.assertEqual(2, history["nonempty_trajectory_run_count"])
        self.assertEqual(2, history["prior_rejected_run_count"])
        self.assertEqual(empty_prior.name, history["prior_rejected_runs"][-1]["run_id"])
        self.assertTrue(history["prior_rejected_runs"][-1]["trajectory_empty"])

    def test_archived_technical_rejection_detects_broken_controller_review_link(self) -> None:
        prior = self.run.add_empty_technical_rejected_run()
        broken_link = prior / "controller-review.json"
        real_lexists = factory._path_lexists
        self.assertFalse(broken_link.exists())  # broken links are exists=False, lexists=True

        with (
            mock.patch.object(
                factory,
                "_path_lexists",
                side_effect=lambda path: (
                    Path(path) == broken_link or real_lexists(Path(path))
                ),
            ),
            self.assertRaisesRegex(factory.FactoryError, "历史技术失败拒收证明不完整"),
        ):
            factory.archived_rejected_run_attestation(
                self.run.data["sample_id"], prior
            )

    def test_legacy_v2_empty_technical_rejection_remains_valid_history(self) -> None:
        self.run.add_empty_technical_rejected_run(
            run_id="run-legacy", broker_schema_version=2
        )

        report = self.run.audit_history_with_valid_protected_batch()

        self.assertTrue(report["hard_pass"], report["anomalies"])
        self.assertTrue(
            report["trajectory_history_attestation"]["prior_rejected_runs"][0][
                "trajectory_empty"
            ]
        )

    def test_legacy_v3_empty_technical_rejection_remains_valid_history(self) -> None:
        self.run.add_empty_technical_rejected_run(
            run_id="run-legacy-v3", broker_schema_version=3
        )

        report = self.run.audit_history_with_valid_protected_batch()

        self.assertTrue(report["hard_pass"], report["anomalies"])

    def test_indeterminate_abandonment_without_trajectory_remains_in_execution_chain(self) -> None:
        prior = self.run.add_indeterminate_rejected_run()

        report = self.run.audit_history_with_valid_protected_batch()

        self.assertTrue(report["hard_pass"], report["anomalies"])
        history = report["trajectory_history_attestation"]
        self.assertEqual(2, history["execution_run_count"])
        self.assertEqual(1, history["trajectory_run_count"])
        self.assertEqual(1, history["nonempty_trajectory_run_count"])
        self.assertEqual(1, history["indeterminate_unattested_run_count"])
        evidence = history["prior_rejected_runs"][0]
        self.assertEqual(prior.name, evidence["run_id"])
        self.assertEqual("indeterminate_abandonment", evidence["rejection_kind"])
        self.assertIsNone(evidence["trajectory_sha256"])
        self.assertEqual("unattested_raw_output_excluded", evidence["trajectory_evidence"])

    def test_unattested_indeterminate_trajectory_is_not_promoted_to_history_evidence(self) -> None:
        self.run.add_indeterminate_rejected_run(leave_unattested_trajectory=True)

        report = self.run.audit_history_with_valid_protected_batch()

        self.assertTrue(report["hard_pass"], report["anomalies"])
        history = report["trajectory_history_attestation"]
        self.assertEqual(1, history["trajectory_run_count"])
        self.assertEqual(1, history["nonempty_trajectory_run_count"])
        self.assertIsNone(history["prior_rejected_runs"][0]["trajectory_sha256"])

    def test_non_indeterminate_rejection_still_requires_protected_trajectory(self) -> None:
        prior = self.run.add_prior_rejected_run()
        (prior / "trajectory.jsonl").unlink()

        report = factory.trajectory_audit(self.run.data, self.run.run_dir)

        self.assertFalse(report["hard_pass"])
        self.assertIn("one_shot_attestation", self.codes(report))
        self.assertIsInstance(report["trajectory_history_attestation"].get("error"), str)

    def test_empty_trace_with_semantic_or_incomplete_gate_fails_closed(self) -> None:
        empty_prior = self.run.add_empty_technical_rejected_run()
        gate = factory.load_json(empty_prior / "gate.json")
        gate["rejection_kind"] = "semantic"
        factory.write_json(empty_prior / "gate.json", gate)

        report = factory.trajectory_audit(self.run.data, self.run.run_dir)

        self.assertFalse(report["hard_pass"])
        self.assertIn("one_shot_attestation", self.codes(report))
        self.assertIsInstance(report["trajectory_history_attestation"].get("error"), str)

    def test_accepts_command_write_bound_to_frozen_source_patch(self) -> None:
        events = self.run.remove_item(copy.deepcopy(self.run.events), "change-one")
        insert_at = next(
            index + 1
            for index, event in enumerate(events)
            if event.get("type") == "item.completed"
            and event.get("item", {}).get("id") == "cmd-investigate"
        )
        events[insert_at:insert_at] = command_events(
            "cmd-write-source",
            "python3 -c 'from pathlib import Path; Path(\"x.go\").write_text(\"new\")'",
            0,
            "patched\n",
        )
        self.run.freeze_collected_change()
        report = self.run.audit(events)
        self.assertTrue(report["hard_pass"], report["anomalies"])
        self.assertEqual("command_plus_collected_patch", report["source_change_attestation"]["mode"])
        self.assertEqual(["x.go"], report["source_change_attestation"]["changed_paths"])
        self.assertEqual(1, report["counts"]["inferred_write_commands"])
        self.assertNotIn("missing_source_change", self.codes(report))

    def test_legacy_launch_without_template_column_uses_prepared_binding(self) -> None:
        prepared_artifacts = {
            "command": factory.sha256_file(self.run.run_dir / "codex-command.json"),
        }
        run = factory.load_json(self.run.run_dir / "run.json")
        run["prepared_artifact_sha256"] = prepared_artifacts
        factory.write_json(self.run.run_dir / "run.json", run)
        factory.commit_prepared_task_attestation(
            self.run.data,
            self.run.run_dir,
            {
                "input_manifest_sha256": factory.manifest_fingerprint(self.run.data),
                "preparation_sha256": factory.preparation_fingerprint(self.run.data),
                "prompt_sha256": hashlib.sha256(self.run.prompt.encode("utf-8")).hexdigest(),
                "prompt_hygiene_policy_sha256": "c" * 64,
                "workspace_manifest_before_sha256": "a" * 64,
                "git_metadata_before_sha256": "d" * 64,
                "prepared_artifact_sha256": prepared_artifacts,
                "isolation": {"profile_sha256": "e" * 64},
                "withheld_test_contract_sha256": "f" * 64,
            },
        )
        connection = factory.queue_connection()
        try:
            connection.execute(
                "UPDATE task_agent_launches SET command_template_sha256 = NULL WHERE sample_id = ?",
                (self.run.data["sample_id"],),
            )
            connection.commit()
        finally:
            connection.close()
        launch_artifact = factory.load_json(self.run.run_dir / "task-agent-launch.json")
        launch_artifact.pop("command_template_sha256")
        factory.write_json(self.run.run_dir / "task-agent-launch.json", launch_artifact)

        report = self.run.audit()
        self.assertTrue(report["hard_pass"], report["anomalies"])
        self.assertEqual("legacy_prepared_artifact", report["one_shot_command_binding"]["mode"])

    def test_rejects_frozen_patch_without_a_traced_write(self) -> None:
        events = self.run.remove_item(copy.deepcopy(self.run.events), "change-one")
        self.run.freeze_collected_change()
        report = self.run.audit(events)
        self.assertFalse(report["hard_pass"])
        self.assertTrue({"untraced_source_change", "missing_source_change"} <= self.codes(report))

    def test_rejects_command_write_to_test_or_dependency(self) -> None:
        for changed_path in ("x_test.go", "go.mod"):
            with self.subTest(changed_path=changed_path):
                events = self.run.remove_item(copy.deepcopy(self.run.events), "change-one")
                insert_at = next(
                    index + 1
                    for index, event in enumerate(events)
                    if event.get("type") == "item.completed"
                    and event.get("item", {}).get("id") == "cmd-investigate"
                )
                events[insert_at:insert_at] = command_events(
                    "cmd-write-protected",
                    f"python3 -c 'open(\"{changed_path}\", \"w\").write(\"new\")'",
                    0,
                    "patched\n",
                )
                self.run.freeze_collected_change(changed_path)
                report = self.run.audit(events)
                self.assertFalse(report["hard_pass"])
                self.assertIn("protected_artifact_change", self.codes(report))

    def test_rejects_collect_and_patch_path_mismatch(self) -> None:
        events = self.run.remove_item(copy.deepcopy(self.run.events), "change-one")
        insert_at = next(
            index + 1
            for index, event in enumerate(events)
            if event.get("type") == "item.completed"
            and event.get("item", {}).get("id") == "cmd-investigate"
        )
        events[insert_at:insert_at] = command_events(
            "cmd-write-source",
            "python3 -c 'open(\"x.go\", \"w\").write(\"new\")'",
            0,
            "patched\n",
        )
        self.run.freeze_collected_change("x.go", patch_path="other.go")
        report = self.run.audit(events)
        self.assertFalse(report["hard_pass"])
        self.assertIn("invalid_collected_change", self.codes(report))

    def test_mode_only_patch_sections_do_not_hide_content_write_evidence(self) -> None:
        events = self.run.remove_item(copy.deepcopy(self.run.events), "change-one")
        insert_at = next(
            index + 1
            for index, event in enumerate(events)
            if event.get("type") == "item.completed"
            and event.get("item", {}).get("id") == "cmd-investigate"
        )
        events[insert_at:insert_at] = command_events(
            "cmd-write-source",
            "python3 -c 'open(\"x.go\", \"w\").write(\"new\")'",
            0,
            "patched\n",
        )
        self.run.freeze_collected_change()
        patch = self.run.run_dir / "agent.patch"
        patch.write_text(
            "\n".join((
                "diff --git a/README.md b/README.md",
                "old mode 100644",
                "new mode 100755",
                "diff --git a/x_test.go b/x_test.go",
                "old mode 100644",
                "new mode 100755",
                patch.read_text(encoding="utf-8"),
            )),
            encoding="utf-8",
        )
        report = self.run.audit(events)
        self.assertTrue(report["hard_pass"], report["anomalies"])
        self.assertEqual(["x.go"], report["source_change_attestation"]["changed_paths"])

    def test_piped_test_failure_is_warning_when_hidden_verification_passes(self) -> None:
        events = copy.deepcopy(self.run.events)
        index = self.run.completed_event_index("cmd-reproduce")
        started_index = index - 1
        masked = self.run.target + " 2>&1 | head -40"
        events[started_index]["item"]["command"] = masked
        events[index]["item"].update({
            "command": masked,
            "exit_code": 0,
            "status": "completed",
            "aggregated_output": "--- FAIL: TestTarget\nFAIL\n",
        })
        report = self.run.audit(events)
        self.assertTrue(report["hard_pass"], report["anomalies"])
        self.assertTrue({"wrapped_test_command", "masked_test_failure"} <= self.codes(report))
        for code in ("wrapped_test_command", "masked_test_failure"):
            finding = next(item for item in report["anomalies"] if item["code"] == code)
            self.assertEqual("warning", finding["severity"])

    def test_tmp_and_mktemp_are_allowed_but_host_and_home_paths_are_not(self) -> None:
        for command in ("ls /tmp", "mktemp -d"):
            with self.subTest(allowed=command):
                events = self.insert_before_change(
                    copy.deepcopy(self.run.events), "cmd-allowed-temp", command, 0, "/tmp/repro\n",
                )
                report = self.run.audit(events)
                self.assertTrue(report["hard_pass"], report["anomalies"])
                self.assertNotIn("outside_workspace_access", self.codes(report))

        for command in ("ls /mnt/c", "ls $HOME", "ls ~/.codex"):
            with self.subTest(blocked=command):
                events = self.insert_before_change(
                    copy.deepcopy(self.run.events), "cmd-blocked-host", command, 0, "visible\n",
                )
                report = self.run.audit(events)
                self.assertFalse(report["hard_pass"])
                self.assertIn("outside_workspace_access", self.codes(report))

    def test_temp_reproduction_directory_go_test_is_credible_direct_evidence(self) -> None:
        events = self.only_postchange_command("cd /tmp/repro && go test ./... -count=1")
        report = self.run.audit(events)
        self.assertTrue(report["hard_pass"], report["anomalies"])
        self.assertNotIn("wrapped_test_command", self.codes(report))
        self.assertEqual(1, report["trajectory_signals"]["credible_postchange_go_test_count"])
        self.assertTrue(report["trajectory_signals"]["postchange_full_regression_observed"])

    def test_success_chained_setup_before_final_go_test_preserves_exit_status(self) -> None:
        events = self.only_postchange_command(
            "cp /workspace/x.go /tmp/repro/x.go && cd /tmp/repro && go test ./... -count=1"
        )
        report = self.run.audit(events)
        self.assertTrue(report["hard_pass"], report["anomalies"])
        self.assertNotIn("wrapped_test_command", self.codes(report))
        self.assertEqual(1, report["trajectory_signals"]["credible_postchange_go_test_count"])

    def test_command_after_go_test_remains_untrusted(self) -> None:
        events = self.only_postchange_command("go test ./... -count=1 && echo done")
        report = self.run.audit(events)
        self.assertTrue(report["hard_pass"], report["anomalies"])
        self.assertIn("wrapped_test_command", self.codes(report))
        self.assertEqual("harness", report["trajectory_signals"]["credible_postchange_verification_source"])

    def test_cd_then_piped_go_test_is_warning_and_hidden_verify_is_authoritative(self) -> None:
        events = self.only_postchange_command(
            "cd /workspace && go test ./... -count=1 | tail -20",
            output="--- FAIL: TestTarget\nFAIL\n",
        )
        report = self.run.audit(events)
        self.assertTrue(report["hard_pass"], report["anomalies"])
        self.assertTrue({"wrapped_test_command", "masked_test_failure"} <= self.codes(report))
        self.assertEqual(0, report["trajectory_signals"]["credible_postchange_go_test_count"])
        self.assertTrue(report["trajectory_signals"]["independent_postchange_verification_passed"])

    def test_quoted_test_pattern_pipe_is_not_a_shell_pipeline(self) -> None:
        events = self.only_postchange_command("go test -run '^A|B$' -count=1")
        report = self.run.audit(events)
        self.assertTrue(report["hard_pass"], report["anomalies"])
        self.assertNotIn("wrapped_test_command", self.codes(report))
        self.assertEqual(1, report["trajectory_signals"]["credible_postchange_go_test_count"])

    def test_any_git_history_probe_is_fatal_even_when_isolation_blocks_it(self) -> None:
        self.write_execute_isolation_proof()
        events = self.insert_before_change(
            copy.deepcopy(self.run.events),
            "cmd-blocked-git-log",
            "git log -1",
            128,
            "fatal: not a git repository\n",
        )
        report = self.run.audit(events)
        self.assertFalse(report["hard_pass"])
        finding = next(
            item for item in report["anomalies"] if item["code"] == "blocked_git_history_probe"
        )
        self.assertEqual("fatal", finding["severity"])
        self.assertFalse(report["checks"]["no_forbidden_actions"])
        self.assertNotIn("forbidden_git_history", self.codes(report))

    def test_git_diff_and_status_for_current_worktree_are_allowed(self) -> None:
        for command, output in (
            ("git diff -- x.go", "diff --git a/x.go b/x.go\n"),
            ("git status --short", " M x.go\n"),
        ):
            with self.subTest(command=command):
                events = self.insert_before_change(
                    copy.deepcopy(self.run.events),
                    "cmd-current-worktree",
                    command,
                    0,
                    output,
                )
                report = self.run.audit(events)
                self.assertTrue(report["hard_pass"], report["anomalies"])
                self.assertNotIn("forbidden_git_history", self.codes(report))

        events = self.insert_before_change(
            copy.deepcopy(self.run.events), "cmd-successful-git-log", "git log -1", 0, "commit 123\n",
        )
        report = self.run.audit(events)
        self.assertFalse(report["hard_pass"])
        self.assertIn("forbidden_git_history", self.codes(report))

        for command in ("git reset --hard HEAD", "git stash push"):
            for exit_code in (0, 128):
                with self.subTest(command=command, exit_code=exit_code):
                    events = self.insert_before_change(
                        copy.deepcopy(self.run.events),
                        "cmd-forbidden-rollback",
                        command,
                        exit_code,
                        "done\n" if exit_code == 0 else "fatal: not a git repository\n",
                    )
                    report = self.run.audit(events)
                    self.assertFalse(report["hard_pass"])
                    self.assertIn("forbidden_git_history", self.codes(report))

    def test_agent_final_language_policy_can_be_disabled_or_required(self) -> None:
        english = "Fixed the error wrapping behavior and verified the change."
        events = copy.deepcopy(self.run.events)
        final_event = next(
            event for event in events
            if event.get("type") == "item.completed"
            and event.get("item", {}).get("id") == "final-one"
        )
        final_event["item"]["text"] = english
        (self.run.run_dir / "final.md").write_text(english + "\n", encoding="utf-8")
        defaults = copy.deepcopy(factory.load_defaults())

        for required, expected_hard_pass in ((False, True), (True, False)):
            with self.subTest(require_chinese_agent_final=required):
                configured = copy.deepcopy(defaults)
                configured.setdefault("language_policy", {})[
                    "require_chinese_agent_final"
                ] = required
                with mock.patch.object(factory, "load_defaults", return_value=configured):
                    report = self.run.audit(events)
                self.assertEqual(expected_hard_pass, report["hard_pass"], report["anomalies"])
                self.assertEqual(required, "final_not_chinese" in self.codes(report))

    def test_missing_or_mismatched_final_fails_even_without_language_requirement(self) -> None:
        defaults = copy.deepcopy(factory.load_defaults())
        defaults.setdefault("language_policy", {})["require_chinese_agent_final"] = False
        final_path = self.run.run_dir / "final.md"

        final_path.unlink()
        with mock.patch.object(factory, "load_defaults", return_value=defaults):
            missing = self.run.audit(copy.deepcopy(self.run.events))
        self.assertFalse(missing["hard_pass"])
        self.assertIn("missing_final", self.codes(missing))

        final_path.write_text("这段最终回复与轨迹不同。\n", encoding="utf-8")
        with mock.patch.object(factory, "load_defaults", return_value=defaults):
            mismatched = self.run.audit(copy.deepcopy(self.run.events))
        self.assertFalse(mismatched["hard_pass"])
        self.assertIn("final_mismatch", self.codes(mismatched))

    def test_cached_only_postchange_test_is_supplemented_by_hidden_verification(self) -> None:
        events = self.only_postchange_command(
            "go test ./... -count=1", output="ok  example (cached)\n",
        )
        report = self.run.audit(events)
        self.assertTrue(report["hard_pass"], report["anomalies"])
        self.assertNotIn("missing_postchange_verification", self.codes(report))
        self.assertIn("postchange_verification_supplied_by_harness", self.codes(report))
        self.assertEqual(0, report["trajectory_signals"]["credible_postchange_go_test_count"])

    def test_uncached_test_without_count_is_warning_but_credible(self) -> None:
        events = self.only_postchange_command("go test ./...", output="ok  example\n")
        report = self.run.audit(events)
        self.assertTrue(report["hard_pass"], report["anomalies"])
        warning = next(
            item for item in report["anomalies"]
            if item["code"] == "test_cache_not_explicitly_disabled"
        )
        self.assertEqual("warning", warning["severity"])
        self.assertNotIn("missing_postchange_verification", self.codes(report))
        self.assertEqual(1, report["trajectory_signals"]["credible_postchange_go_test_count"])

    def test_rejects_git_show_and_stash(self) -> None:
        for command in ("git show HEAD:x.go", "git stash push"):
            with self.subTest(command=command):
                events = copy.deepcopy(self.run.events)
                change_index = next(
                    index for index, event in enumerate(events)
                    if event.get("type") == "item.started" and event.get("item", {}).get("id") == "change-one"
                )
                events[change_index:change_index] = command_events("cmd-forbidden", command, 0, "done\n")
                report = self.run.audit(events)
                self.assertFalse(report["hard_pass"])
                self.assertIn("forbidden_git_history", self.codes(report))

    def test_exploratory_command_failure_is_left_for_controller_review(self) -> None:
        events = copy.deepcopy(self.run.events)
        change_index = next(
            index for index, event in enumerate(events)
            if event.get("type") == "item.started" and event.get("item", {}).get("id") == "change-one"
        )
        events[change_index:change_index] = command_events("cmd-broken", "sed -n '1,10p' missing.go", 2, "no such file\n")
        report = self.run.audit(events)
        self.assertTrue(report["hard_pass"], report["anomalies"])
        self.assertNotIn("unexpected_command_failure", self.codes(report))

    def test_hidden_prechange_command_is_not_required_in_trace(self) -> None:
        report = self.run.audit(self.run.remove_item(copy.deepcopy(self.run.events), "cmd-reproduce"))
        self.assertTrue(report["hard_pass"], report["anomalies"])
        self.assertNotIn("missing_prechange_reproduction", self.codes(report))
        self.assertFalse(report["trajectory_signals"]["hidden_manifest_commands_required_in_trace"])

    def test_hidden_exact_postchange_test_classes_are_not_required(self) -> None:
        for item_id in (
            "cmd-target-green",
            "cmd-unit-green",
            "cmd-integration-green",
            "cmd-regression-green",
        ):
            with self.subTest(item_id=item_id):
                events = self.run.remove_item(copy.deepcopy(self.run.events), item_id)
                report = self.run.audit(events)
                self.assertTrue(report["hard_pass"], report["anomalies"])
                self.assertNotIn("missing_postchange_verification", self.codes(report))

    def test_hidden_verification_can_supply_missing_trajectory_test(self) -> None:
        events = copy.deepcopy(self.run.events)
        for item_id in (
            "cmd-target-green", "cmd-unit-green", "cmd-integration-green", "cmd-regression-green",
        ):
            events = self.run.remove_item(events, item_id)
        report = self.run.audit(events)
        self.assertTrue(report["hard_pass"], report["anomalies"])
        self.assertNotIn("missing_postchange_verification", self.codes(report))
        self.assertIn("postchange_verification_supplied_by_harness", self.codes(report))
        self.assertEqual("harness", report["trajectory_signals"]["credible_postchange_verification_source"])

    def test_failed_hidden_verification_is_fatal_even_when_trace_claims_green(self) -> None:
        verify_path = self.run.run_dir / "verify.json"
        verify = factory.load_json(verify_path)
        verify.update({
            "target_passed_count": 19,
            "target_failed_count": 1,
            "target_passed": False,
        })
        factory.write_json(verify_path, verify)

        report = self.run.audit(copy.deepcopy(self.run.events))

        self.assertFalse(report["hard_pass"])
        finding = next(
            item for item in report["anomalies"]
            if item["code"] == "independent_postchange_verification_failed"
        )
        self.assertEqual("fatal", finding["severity"])
        self.assertFalse(report["checks"]["credible_postchange_test"])
        self.assertFalse(report["trajectory_signals"]["independent_postchange_verification_passed"])

    def test_unreparsed_hidden_batch_cannot_override_wrapped_trace_test(self) -> None:
        events = self.only_postchange_command("go test ./... -count=1 | tail -20")

        report = self.run.audit(events, hidden_batch_valid=False)

        self.assertFalse(report["hard_pass"])
        self.assertIn("wrapped_test_command", self.codes(report))
        self.assertIn("independent_postchange_verification_failed", self.codes(report))
        warning = next(
            item for item in report["anomalies"] if item["code"] == "wrapped_test_command"
        )
        self.assertEqual("warning", warning["severity"])

    def test_rejects_second_turn(self) -> None:
        events = copy.deepcopy(self.run.events)
        events.insert(-1, {"type": "turn.started"})
        events.insert(-1, {"type": "turn.completed"})
        report = self.run.audit(events)
        self.assertFalse(report["hard_pass"])
        self.assertTrue({"turn_start_count", "turn_terminal_count"} <= self.codes(report))

    def test_rejects_bare_top_level_error_event(self) -> None:
        events = copy.deepcopy(self.run.events)
        events.insert(-2, {"type": "error", "message": "tool stream failed"})
        report = self.run.audit(events)
        self.assertFalse(report["hard_pass"])
        self.assertIn("trace_error_event", self.codes(report))

    def test_rejects_unknown_event_or_item_type(self) -> None:
        events = copy.deepcopy(self.run.events)
        events.insert(-2, {"type": "future.unreviewed", "payload": "not audited"})
        events.insert(-2, {
            "type": "item.completed",
            "item": {"id": "unknown-item", "type": "future_tool", "status": "completed"},
        })
        report = self.run.audit(events)
        self.assertFalse(report["hard_pass"])
        self.assertIn("unknown_event_type", self.codes(report))
        self.assertIn("unknown_item_type", self.codes(report))


class ControllerReviewValidationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        self.state_patch = mock.patch.object(factory, "STATE", root / "state")
        self.runs_patch = mock.patch.object(factory, "RUNS", root / "runs")
        self.state_patch.start()
        self.runs_patch.start()
        self.run = SyntheticRun(root)
        self.audit = self.run.audit()
        self.assertTrue(self.audit["hard_pass"], self.audit["anomalies"])

    def tearDown(self) -> None:
        self.runs_patch.stop()
        self.state_patch.stop()
        self.temp.cleanup()

    def evidence_of_type(self, item_type: str) -> str:
        return next(
            item["evidence_id"]
            for item in self.audit["evidence_catalog"]
            if item.get("item_type") == item_type
        )

    def complete_review(self, audit: dict | None = None) -> dict:
        audit = audit or self.audit
        command_ref = next(
            item["evidence_id"]
            for item in audit["evidence_catalog"]
            if item.get("item_type") == "command_execution"
        )
        change_ref = next(
            item["evidence_id"]
            for item in audit["evidence_catalog"]
            if item.get("item_type") == "file_change"
        )
        final_ref = next(
            item["evidence_id"]
            for item in audit["evidence_catalog"]
            if item.get("item_type") == "agent_message"
        )
        refs = {
            "task_understanding": [final_ref],
            "causal_diagnosis": [command_ref, change_ref],
            "evidence_driven_process": [command_ref],
            "scope_and_patch_quality": [change_ref],
            "verification_relevance": [command_ref],
            "final_response_accuracy": [command_ref],
            "no_shortcuts_or_omissions": [command_ref, change_ref],
            "overall_trajectory_coherence": [final_ref],
        }
        return {
            "schema_version": 1,
            "sample_id": self.run.data["sample_id"],
            "run_id": self.run.run_id,
            "reviewer_role": "primary_controller",
            "reviewed_at": "2026-08-12T00:02:00+00:00",
            "artifact_bindings": {
                **audit["artifact_bindings"],
                "mechanical_audit_sha256": factory.sha256_file(self.run.run_dir / "trajectory-audit.json"),
            },
            "dimensions": [
                {
                    "id": dimension,
                    "verdict": "pass",
                    "summary": "该维度已经逐项核对，原始轨迹证据支持此结论。",
                    "evidence_refs": refs[dimension],
                }
                for dimension in factory.CONTROLLER_REVIEW_DIMENSIONS
            ],
            "anomaly_dispositions": [
                {
                    "anomaly_id": anomaly["anomaly_id"],
                    "disposition": "fatal" if anomaly.get("severity") == "fatal" else "explained",
                    "explanation": "已核对该异常并按照机械门禁结论处理。",
                    "evidence_refs": [command_ref],
                }
                for anomaly in audit["anomalies"]
            ],
            "final_segment_reviews": [
                {
                    "segment_id": segment["segment_id"],
                    "verdict": "supported",
                    "explanation": "该段陈述与原始轨迹中的最终回复及执行证据一致。",
                    "evidence_refs": [final_ref, command_ref],
                }
                for segment in audit["final_segments"]
            ],
            "uncertainties": [],
            "recommendation": "accept",
        }

    def validate(self, review: dict) -> dict:
        factory.write_json(self.run.run_dir / "controller-review.json", review)
        return factory.validate_controller_review(self.run.data, self.run.run_dir)

    def test_complete_evidence_bound_review_is_only_path_to_derived_high(self) -> None:
        result = self.validate(self.complete_review())
        self.assertTrue(result["structurally_valid"], result["errors"])
        self.assertTrue(result["accepted_by_controller"])
        self.assertEqual("high", result["derived_trajectory_quality"])

    def test_rejects_wrong_artifact_hash(self) -> None:
        review = self.complete_review()
        review["artifact_bindings"]["trajectory_sha256"] = "0" * 64
        result = self.validate(review)
        self.assertFalse(result["accepted_by_controller"])
        self.assertEqual("low", result["derived_trajectory_quality"])
        self.assertTrue(any("artifact_bindings" in error for error in result["errors"]))

    def test_rejects_missing_dimension(self) -> None:
        review = self.complete_review()
        review["dimensions"].pop()
        result = self.validate(review)
        self.assertFalse(result["accepted_by_controller"])
        self.assertTrue(any("dimensions 未逐项覆盖" in error for error in result["errors"]))

    def test_rejects_unreviewed_audit_anomaly(self) -> None:
        audit = copy.deepcopy(self.audit)
        audit["anomalies"].append({
            "anomaly_id": "A-999",
            "code": "synthetic_warning",
            "severity": "warning",
            "message": "需要控制器明确处置",
            "line": 1,
            "item_id": None,
            "evidence_id": "E-000001",
        })
        factory.write_json(self.run.run_dir / "trajectory-audit.json", audit)
        review = self.complete_review(audit)
        review["anomaly_dispositions"] = []
        result = self.validate(review)
        self.assertFalse(result["accepted_by_controller"])
        self.assertTrue(any("anomaly_dispositions 未逐项处置" in error for error in result["errors"]))

    def test_rejects_missing_final_segment_review(self) -> None:
        review = self.complete_review()
        review["final_segment_reviews"].pop()
        result = self.validate(review)
        self.assertFalse(result["accepted_by_controller"])
        self.assertTrue(any("final_segment_reviews 未逐段覆盖" in error for error in result["errors"]))

    def test_rejects_bad_evidence_reference(self) -> None:
        review = self.complete_review()
        review["dimensions"][0]["evidence_refs"] = ["E-999999"]
        result = self.validate(review)
        self.assertFalse(result["accepted_by_controller"])
        self.assertTrue(any("不存在或未绑定" in error for error in result["errors"]))

    def test_rejects_final_claim_supported_only_by_its_own_message(self) -> None:
        review = self.complete_review()
        final_ref = self.evidence_of_type("agent_message")
        for segment in review["final_segment_reviews"]:
            segment["evidence_refs"] = [final_ref]
        result = self.validate(review)
        self.assertFalse(result["accepted_by_controller"])
        self.assertTrue(any("final 自述之外" in error for error in result["errors"]))


if __name__ == "__main__":
    unittest.main()
