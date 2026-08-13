from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from typing import Any

from production_v2.assignment import TaskDefinition, VerificationPlan
from production_v2.instance import InstanceConfig, InstancePaths
from production_v2.pipeline import PipelineError, ProductionPipeline
from production_v2.publication import PublicationReceipt
from production_v2.source import SourceArtifacts
from production_v2.workflow import WorkflowStore


def sha(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


PROMPT = (
    "当前解析入口在处理超过合法范围的数值时仍会返回成功，并产生无法代表原始输入的结果。"
    "请让越界输入明确返回现有错误类型，同时保持范围内数值、空输入、大小写变体以及已有非法形式的行为不变。"
    "实现不能针对固定样例做特殊判断，也不能改写调用方传入的数据；相同输入的重复调用必须稳定。"
    "十进制与二进制单位、可选空白、带符号形式和接近上下界但仍合法的值都应继续沿用现有换算语义。"
    "其他格式化入口和无关类型不属于本次变化范围，不能为了处理该边界扩大公开行为。"
)


class FakeSolver:
    def __init__(self, stage_calls: list[str] | None = None) -> None:
        self.stage_calls = stage_calls

    def execute_once(
        self,
        *,
        workspace: Path,
        prompt_path: Path,
        run_dir: Path,
        forbidden_commit_shas: tuple[str, ...] = (),
    ) -> dict[str, Any]:
        if self.stage_calls is not None:
            self.stage_calls.append("solver_execute")
        self.workspace = workspace
        self.prompt = prompt_path.read_text(encoding="utf-8")
        self.forbidden_commit_shas = forbidden_commit_shas
        run_dir.mkdir(parents=True)
        trajectory = run_dir / "trajectory.jsonl"
        records = [
            {"type": "session_meta", "payload": {"id": "session-1", "session_id": "session-1"}},
            {"type": "event_msg", "payload": {"type": "task_started", "turn_id": "turn-1"}},
            {"type": "event_msg", "payload": {"type": "user_message", "message": self.prompt}},
            {"type": "event_msg", "payload": {"type": "agent_message", "message": "修复完成。"}},
            {"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "turn-1"}},
        ]
        trajectory.write_bytes(b"".join(
            (json.dumps(item, ensure_ascii=False) + "\n").encode("utf-8") for item in records
        ))
        return {
            "status": "completed",
            "invocation_count": 1,
            "session_id": "session-1",
            "artifacts": {"trajectory": {
                "name": trajectory.name,
                "bytes": trajectory.stat().st_size,
                "sha256": sha(trajectory.read_bytes()),
                "copied_byte_for_byte": True,
            }},
        }


class PipelineTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name) / "instance"
        for name in ("assignment", "state", "source", "work", "cache", "temp", "delivery", "config", "app/tools"):
            (self.root / name).mkdir(parents=True, exist_ok=True)
        self.template = self.root / "config" / "delivery-template.xlsx"
        self.template.write_bytes(b"template")
        self.builder = self.root / "app" / "tools" / "builder.mjs"
        self.builder.write_text("export {};", encoding="utf-8")
        self.cli_profile = self.root / "cli-profile"
        self.codex_home = self.cli_profile / ".codex"
        (self.codex_home / "sessions").mkdir(parents=True)
        (self.codex_home / "config.toml").write_text(
            "include_apps_instructions = false\n"
            "include_collaboration_mode_instructions = false\n"
            "[skills]\ninclude_instructions = false\n"
            "[skills.bundled]\nenabled = false\n"
            "[orchestrator.skills]\nenabled = false\n"
            "[orchestrator.mcp]\nenabled = false\n",
            encoding="utf-8",
        )
        self.config = InstanceConfig(
            root=self.root,
            instance_id="instance-01",
            paths=InstancePaths(*(
                self.root / name
                for name in ("assignment", "state", "source", "work", "cache", "temp", "delivery")
            )),
            assignment_file=self.root / "assignment" / "assigned.json",
            assignment_sha256="a" * 64,
            delivery_template=self.template,
            delivery_builder=self.builder,
            publication_remote="git@example.invalid:owner/tasks.git",
            cli_credential_environment_variable="SUPER_RELAY_KEY",
            node_executable="node",
            artifact_tool_node_modules=str(self.root / "app"),
            cli_profile_root=self.cli_profile,
            codex_home=self.codex_home,
        )
        plan = VerificationPlan(
            ".",
            ("go test -race . -run '^TestBoundary$' -count=2",),
            (),
            (),
            ("go test -race ./... -count=2",),
        )
        commands_sha = sha(json.dumps({
            "working_directory": ".",
            "target": list(plan.target),
            "unit": [],
            "integration": [],
            "regression": list(plan.regression),
        }, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode())
        self.task = TaskDefinition(
            task_id="go-task-0001",
            sample_id="bugfix_sample_001",
            sequence=1,
            repository="https://github.com/example/sample",
            base_commit="1" * 40,
            fix_commit="2" * 40,
            task_type="bugfix",
            bug_category="error",
            title="边界解析失败",
            prompt=PROMPT,
            gold_root_cause="parser.go 的 ParseValue 在窄化换算结果前未检查边界，导致溢出输入被错误地当成成功值返回。",
            success_criteria="越界输入报错且合法输入无回归",
            expected_source_paths=("parser.go",),
            expected_hidden_test_paths=("parser_test.go",),
            verification=plan,
            windows_compatibility_sha256="3" * 64,
            test_delta_sha256="4" * 64,
            prompt_sha256=sha(PROMPT.encode()),
            commands_sha256=commands_sha,
        )
        self.stage_calls: list[str] = []
        self.solver = FakeSolver(self.stage_calls)
        self.delivery_receipt = self.root / "state" / "delivery-receipt.json"

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def source_materializer(self, candidate: Any, root: Path, *, output_name: str, **_: Any) -> SourceArtifacts:
        target = root / output_name
        for name in ("solver", "baseline", "gold"):
            (target / name).mkdir(parents=True)
            (target / name / "parser.go").write_text("package sample\n", encoding="utf-8")
            (target / name / "Dockerfile").write_text(
                "FROM golang:1.26\nWORKDIR /workspace\nCOPY . .\nRUN go mod download\n"
                "CMD [\"sh\", \"-lc\", \"go test ./... -count=2\"]\n",
                encoding="utf-8",
            )
            (target / name / "parser_test.go").write_text("package sample\n", encoding="utf-8")
        manifest = target / "artifact-manifest.json"
        docker_sha = sha((target / "baseline" / "Dockerfile").read_bytes())
        manifest.write_text(json.dumps({
            "candidate": {
                "base_commit": candidate.base_commit,
                "fix_commit": candidate.fix_commit,
                "prompt_sha256": candidate.prompt_sha256,
                "commands_sha256": candidate.commands_sha256,
            },
            "dockerfile": {"path": "Dockerfile", "sha256": docker_sha},
        }), encoding="utf-8")
        return SourceArtifacts(target, target / "solver", target / "baseline", target / "gold", manifest, sha(manifest.read_bytes()))

    @staticmethod
    def record(command: str, code: int, outcome: str) -> dict[str, Any]:
        return {
            "command": command,
            "categories": ["target" if "TestBoundary" in command else "regression"],
            "working_directory": ".",
            "expectation": "fail" if code else "pass",
            "returncode": code,
            "timed_out": False,
            "repeat_actual": 2,
            "duration_seconds": 0.1,
            "stdout": f"{outcome}\n",
            "stderr": "",
        }

    def calibration(self, task: TaskDefinition, **_: Any) -> dict[str, Any]:
        self.stage_calls.append("calibrating")
        before = self.record(task.verification.target[0], 1, "FAIL")
        gold = [self.record(command, 0, "ok") for command in task.verification.unique_commands]
        return {
            "kind": "windows-calibration", "task_id": task.task_id,
            "sample_id": task.sample_id, "repeat_required": 2,
            "working_directory": ".", "before": {"commands": [before]},
            "gold": {"commands": gold}, "accepted": True,
            "receipt_sha256": "5" * 64,
        }

    def verification(self, task: TaskDefinition, **_: Any) -> dict[str, Any]:
        return {
            "accepted": True,
            "repeat_required": 2,
            "candidate_changes": {"changed_paths": ["parser.go"]},
            "model": {"commands": [
                self.record(command, 0, "ok") for command in task.verification.unique_commands
            ]},
        }

    @staticmethod
    def container_verifier(_root: Path, *, phase: str, expect_pass: bool, **_: Any) -> dict[str, Any]:
        expected = phase != "buggy"
        if expect_pass != expected:
            raise AssertionError("unexpected Docker phase expectation")
        return {
            "accepted": True,
            "phase": phase,
            "expectation": "pass" if expect_pass else "fail",
            "dockerfile_sha256": "6" * 64,
            "build": {"returncode": 0},
            "run": {"returncode": 0 if expect_pass else 1},
        }

    @staticmethod
    def publisher(request: Any) -> PublicationReceipt:
        Path(request.receipt_path).write_text("{}", encoding="utf-8")
        return PublicationReceipt(
            1, "7" * 64, "8" * 64, "bugfix_sample_001", "9" * 40,
            "a" * 64, "b" * 64, "c" * 64, "c" * 64,
            {"parser_test.go": "d" * 64}, 2, "Go Task Maintainer",
            "go-task-maintainer@users.noreply.github.com", "Reproduce repository bug", 1, True,
        )

    def delivery(self, **kwargs: Any) -> dict[str, Any]:
        row = json.loads(Path(kwargs["row_json"]).read_text(encoding="utf-8"))
        evidence = json.loads(Path(kwargs["evidence_json"]).read_text(encoding="utf-8"))
        self.assertEqual(2, evidence["before"][0]["repeat_actual"])
        self.assertIn("-count=2", row["verify_cmds"])
        self.delivery_receipt.write_text("{}", encoding="utf-8")
        return {
            "sample_id": self.task.sample_id,
            "run_id": kwargs["run_id"],
            "trajectory_sha256": sha(Path(kwargs["trajectory_source"]).read_bytes()),
            "dockerfile_name": f"{self.task.sample_id}_Dockerfile",
            "dockerfile_sha256": sha(Path(kwargs["dockerfile_source"]).read_bytes()),
            "receipt_path": str(self.delivery_receipt),
        }

    def pipeline(
        self, workflow_dir: Path, *, rollout: Any = None, solver: Any = None
    ) -> ProductionPipeline:
        arguments: dict[str, Any] = {
            "runner": object(),  # injected calibration/verification do not call it
            "solver": solver or self.solver,
            "source_materializer": self.source_materializer,
            "calibration_runner": self.calibration,
            "candidate_verifier": self.verification,
            "container_verifier": self.container_verifier,
            "publisher": self.publisher,
            "delivery_exporter": self.delivery,
            "go_version_reader": lambda: "go1.26.0 windows/amd64",
            "patch_reader": lambda _root: b"diff --git a/parser.go b/parser.go\n",
            "allow_local_repository": True,
        }
        if rollout is not None:
            arguments["rollout_attestor"] = rollout
        return ProductionPipeline(
            self.config,
            self.task,
            workflow_dir,
            **arguments,
        )

    def test_full_worker_facing_flow_pauses_once_then_delivers_and_cleans(self) -> None:
        store = WorkflowStore(self.root / "state" / "workflows")
        record = store.create(self.task.task_id, self.config.instance_id)
        pipeline = self.pipeline(self.root / "state" / "workflows" / record.workflow_id)

        awaiting = store.advance(record.workflow_id, self.config.instance_id, pipeline.handle_stage)
        self.assertEqual("awaiting_controller_review", awaiting.status)
        status = pipeline.status(awaiting)
        self.assertIsNotNone(status.review_bundle_path)
        review = pipeline.validate_controller_review(awaiting, {
            "decision": "accept",
            "summary": "调查、实现变更、修改后测试和最终陈述形成完整闭环。",
            "semantic_findings": [],
            "tool_call_efficiency_score": 4,
            "reasoning_efficiency_score": 5,
            "review_bundle_sha256": status.review_bundle_sha256,
        })
        decided = store.controller_decide(
            awaiting.workflow_id, self.config.instance_id, accept=True, review=review
        )
        delivered = store.advance(decided.workflow_id, self.config.instance_id, pipeline.handle_stage)

        self.assertEqual("delivered", delivered.status)
        self.assertEqual(
            ["calibrating", "solver_execute"], self.stage_calls[:2]
        )
        self.assertTrue(self.delivery_receipt.is_file())
        self.assertFalse(pipeline.source_attempt.exists())
        self.assertFalse(pipeline.work_attempt.exists())
        self.assertFalse(pipeline.cache_attempt.exists())
        self.assertFalse(pipeline.temp_attempt.exists())
        self.assertTrue((pipeline.artifacts / "review-bundle.json").is_file())
        self.assertTrue((pipeline.artifacts / "cleaning.json").is_file())

    def test_controller_decision_is_not_overridden_by_script_quality_scoring(self) -> None:
        store = WorkflowStore(self.root / "state" / "workflows")
        record = store.create(self.task.task_id, self.config.instance_id)

        def fact_only_rollout(*_: Any, **__: Any) -> dict[str, Any]:
            return {
                "facts": {
                    "kind": "trajectory_fact_summary",
                    "counts": {"failed_commands": 3, "successful_go_tests": 0},
                }
            }

        pipeline = self.pipeline(
            self.root / "state" / "workflows" / record.workflow_id,
            rollout=fact_only_rollout,
        )
        awaiting = store.advance(record.workflow_id, self.config.instance_id, pipeline.handle_stage)
        status = pipeline.status(awaiting)
        review = pipeline.validate_controller_review(awaiting, {
            "decision": "accept",
            "summary": "已阅读原始轨迹、补丁与真实验证，探索失败属于合理诊断过程。",
            "semantic_findings": [],
            "tool_call_efficiency_score": 4,
            "reasoning_efficiency_score": 4,
            "review_bundle_sha256": status.review_bundle_sha256,
        })
        self.assertEqual("accept", review["decision"])

        with self.assertRaisesRegex(PipelineError, "均至少 4 分"):
            pipeline.validate_controller_review(awaiting, {
                "decision": "accept",
                "summary": "控制器认为轨迹结果正确，但工具调用存在明显冗余。",
                "semantic_findings": ["tool-call efficiency below acceptance threshold"],
                "tool_call_efficiency_score": 3,
                "reasoning_efficiency_score": 4,
                "review_bundle_sha256": status.review_bundle_sha256,
            })

    def test_trajectory_must_match_the_initial_solver_capture(self) -> None:
        class TamperingSolver(FakeSolver):
            def execute_once(self, **kwargs: Any) -> dict[str, Any]:
                result = super().execute_once(**kwargs)
                trajectory = Path(kwargs["run_dir"]) / result["artifacts"]["trajectory"]["name"]
                trajectory.write_bytes(trajectory.read_bytes() + b'{"extra":true}\n')
                return result

        store = WorkflowStore(self.root / "state" / "workflows")
        record = store.create(self.task.task_id, self.config.instance_id)
        pipeline = self.pipeline(
            self.root / "state" / "workflows" / record.workflow_id,
            solver=TamperingSolver(),
        )
        with self.assertRaisesRegex(PipelineError, "首次采集收据"):
            store.advance(record.workflow_id, self.config.instance_id, pipeline.handle_stage)

    def test_attention_time_trajectory_drift_cannot_reach_publisher(self) -> None:
        store = WorkflowStore(self.root / "state" / "workflows")
        record = store.create(self.task.task_id, self.config.instance_id)
        pipeline = self.pipeline(self.root / "state" / "workflows" / record.workflow_id)
        awaiting = store.advance(record.workflow_id, self.config.instance_id, pipeline.handle_stage)
        status = pipeline.status(awaiting)
        review = pipeline.validate_controller_review(awaiting, {
            "decision": "accept",
            "summary": "原始轨迹、候选补丁和真实两次验证一致。",
            "semantic_findings": [],
            "tool_call_efficiency_score": 4,
            "reasoning_efficiency_score": 4,
            "review_bundle_sha256": status.review_bundle_sha256,
        })
        decided = store.controller_decide(
            awaiting.workflow_id, self.config.instance_id, accept=True, review=review
        )
        trajectory = pipeline.work_attempt / "solver-run" / "trajectory.jsonl"
        trajectory.write_bytes(trajectory.read_bytes() + b'{"tampered":true}\n')
        publisher_called = False

        def publisher_must_not_run(_request: Any) -> PublicationReceipt:
            nonlocal publisher_called
            publisher_called = True
            raise AssertionError("publisher must not run after trajectory drift")

        pipeline.publisher = publisher_must_not_run
        with self.assertRaisesRegex(PipelineError, "发布前 trajectory"):
            store.advance(decided.workflow_id, self.config.instance_id, pipeline.handle_stage)
        self.assertFalse(publisher_called)

    def test_checking_and_review_bundle_bind_both_publication_input_trees(self) -> None:
        store = WorkflowStore(self.root / "state" / "workflows")
        record = store.create(self.task.task_id, self.config.instance_id)
        pipeline = self.pipeline(self.root / "state" / "workflows" / record.workflow_id)

        awaiting = store.advance(record.workflow_id, self.config.instance_id, pipeline.handle_stage)
        checking = json.loads(
            (pipeline.artifacts / "checking.json").read_text(encoding="utf-8")
        )["payload"]
        bundle = json.loads(
            (pipeline.artifacts / "review-bundle.json").read_text(encoding="utf-8")
        )
        for key in ("candidate_tree", "public_test_tree", "public_bug_tree"):
            self.assertEqual(checking[key], bundle[key])
            self.assertRegex(checking[key]["manifest_sha256"], r"^[0-9a-f]{64}$")
            self.assertGreater(checking[key]["file_count"], 0)
        self.assertEqual("awaiting_controller_review", awaiting.status)

    def test_attention_time_candidate_tree_drift_cannot_reach_publisher(self) -> None:
        store = WorkflowStore(self.root / "state" / "workflows")
        record = store.create(self.task.task_id, self.config.instance_id)
        pipeline = self.pipeline(self.root / "state" / "workflows" / record.workflow_id)
        awaiting = store.advance(record.workflow_id, self.config.instance_id, pipeline.handle_stage)
        status = pipeline.status(awaiting)
        review = pipeline.validate_controller_review(awaiting, {
            "decision": "accept",
            "summary": "原始轨迹、候选补丁和真实两次验证一致。",
            "semantic_findings": [],
            "tool_call_efficiency_score": 4,
            "reasoning_efficiency_score": 4,
            "review_bundle_sha256": status.review_bundle_sha256,
        })
        decided = store.controller_decide(
            awaiting.workflow_id, self.config.instance_id, accept=True, review=review
        )
        candidate = pipeline.source_attempt / "materialized-source" / "solver" / "parser.go"
        candidate.write_text("package sample\n// drift after review\n", encoding="utf-8")
        publisher_called = False

        def publisher_must_not_run(_request: Any) -> PublicationReceipt:
            nonlocal publisher_called
            publisher_called = True
            raise AssertionError("publisher must not run after candidate tree drift")

        pipeline.publisher = publisher_must_not_run
        with self.assertRaisesRegex(PipelineError, "发布前候选实现树"):
            store.advance(decided.workflow_id, self.config.instance_id, pipeline.handle_stage)
        self.assertFalse(publisher_called)

    def test_attention_time_hidden_overlay_drift_cannot_reach_publisher(self) -> None:
        store = WorkflowStore(self.root / "state" / "workflows")
        record = store.create(self.task.task_id, self.config.instance_id)
        pipeline = self.pipeline(self.root / "state" / "workflows" / record.workflow_id)
        awaiting = store.advance(record.workflow_id, self.config.instance_id, pipeline.handle_stage)
        status = pipeline.status(awaiting)
        review = pipeline.validate_controller_review(awaiting, {
            "decision": "accept",
            "summary": "原始轨迹、候选补丁和真实两次验证一致。",
            "semantic_findings": [],
            "tool_call_efficiency_score": 4,
            "reasoning_efficiency_score": 4,
            "review_bundle_sha256": status.review_bundle_sha256,
        })
        decided = store.controller_decide(
            awaiting.workflow_id, self.config.instance_id, accept=True, review=review
        )
        overlay = pipeline.work_attempt / "public-reproduction-tests" / "parser_test.go"
        overlay.write_text("package sample\n// drift after review\n", encoding="utf-8")
        publisher_called = False

        def publisher_must_not_run(_request: Any) -> PublicationReceipt:
            nonlocal publisher_called
            publisher_called = True
            raise AssertionError("publisher must not run after hidden overlay drift")

        pipeline.publisher = publisher_must_not_run
        with self.assertRaisesRegex(PipelineError, "发布前冻结公开复现测试树"):
            store.advance(decided.workflow_id, self.config.instance_id, pipeline.handle_stage)
        self.assertFalse(publisher_called)

    def test_reject_decision_never_publishes(self) -> None:
        store = WorkflowStore(self.root / "state" / "workflows")
        record = store.create(self.task.task_id, self.config.instance_id)
        pipeline = self.pipeline(self.root / "state" / "workflows" / record.workflow_id)
        awaiting = store.advance(record.workflow_id, self.config.instance_id, pipeline.handle_stage)
        status = pipeline.status(awaiting)
        review = pipeline.validate_controller_review(awaiting, {
            "decision": "reject",
            "summary": "最终陈述与实际补丁存在实质矛盾。",
            "semantic_findings": ["final contradiction"],
            "tool_call_efficiency_score": 4,
            "reasoning_efficiency_score": 4,
            "review_bundle_sha256": status.review_bundle_sha256,
        })
        rejected = store.controller_decide(
            awaiting.workflow_id, self.config.instance_id, accept=False, review=review
        )
        self.assertEqual("rejected", rejected.status)
        self.assertFalse((pipeline.artifacts / "publication-receipt.json").exists())


if __name__ == "__main__":
    unittest.main()
