from __future__ import annotations

import copy
import hashlib
import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from production_v2.assignment import TaskDefinition
from production_v2.worker import (
    InstanceWorker,
    PipelineStatus,
    WorkerBusyError,
    _instance_lock,
)
from production_v2.workflow import WorkflowRecord, WorkflowStore


PROMPT = (
    "当前解析接口在处理一个超过合法范围的边界输入时仍然返回成功，随后得到的值已经无法代表原始输入。"
    "请让这个输入明确返回既有错误类型，同时保持范围内数据、空值、大小写变体以及原本非法形式的行为不变。"
    "调用过程中不能改写传入数据，也不能依赖某个固定示例做特殊判断；相同输入的多次调用应保持稳定，"
    "并继续兼容现有公开接口、返回类型和普通使用方式。十进制与二进制单位、带或不带单位后缀、"
    "数值与后缀之间的可选空白，以及接近上下界但仍合法的值都应沿用既有换算语义。"
    "其他格式化入口和不相关类型不属于这次行为变化，不能为了处理边界而扩大修改范围。"
)


def _slot(index: int, controller: str) -> dict[str, Any]:
    repository = f"https://github.com/example/library-{index}"
    base = f"{index:040x}"
    fix = f"{index + 1000:040x}"
    return {
        "task_id": f"go-task-{index:04d}",
        "sequence": index,
        "status": "assigned",
        "repository": repository,
        "base_commit": base,
        "fix_commit": fix,
        "parent_count": 1,
        "assigned_controller": controller,
        "task_type": "bugfix",
        "bug_category": "error",
        "repeat": 2,
        "title": f"边界解析错误 {index}",
        "evidence": {
            "windows_compatibility": {
                "eligible": True,
                "evidence_sha256": hashlib.sha256(
                    f"windows-{index}".encode()
                ).hexdigest(),
            },
            "source_attestation": {
                "test_delta_sha256": hashlib.sha256(
                    f"tests-{index}".encode()
                ).hexdigest()
            },
            "task_definition": {
                "sample_id": f"bugfix_library-{index}_{index:03d}",
                "prompt": PROMPT,
                "gold_root_cause": (
                    "parser.go 的 ParseValue 在边界换算后直接窄化结果，缺少范围检查，"
                    "因此溢出输入被当成成功值返回。"
                ),
                "success_criteria": "边界输入报错且合法输入无回归",
                "expected_source_paths": ["parser.go"],
                "expected_hidden_test_paths": ["parser_test.go"],
                "verification": {
                    "working_directory": ".",
                    "target": ["go test -race . -run '^TestBoundary$' -count=2"],
                    "unit": [],
                    "integration": [],
                    "regression": ["go test -race ./... -count=2"],
                },
            },
        },
    }


def _assignment(controller: str, count: int) -> dict[str, Any]:
    tasks = [_slot(index, controller) for index in range(1, count + 1)]
    return {
        "schema_version": 1,
        "controller": controller,
        "catalog_sha256": "3" * 64,
        "task_count": len(tasks),
        "repositories": sorted(task["repository"] for task in tasks),
        "tasks": tasks,
    }


class FakePipeline:
    def __init__(
        self,
        task: TaskDefinition,
        workflow_dir: Path,
        calls: list[tuple[str, str]],
        *,
        fail_stage: str | None = None,
    ) -> None:
        self.task = task
        self.workflow_dir = workflow_dir
        self.calls = calls
        self.fail_stage = fail_stage
        self.bundle = workflow_dir / "artifacts" / "review-bundle.json"

    def handle_stage(self, record: WorkflowRecord, stage: str) -> dict[str, Any]:
        self.calls.append((self.task.task_id, stage))
        if stage == self.fail_stage:
            raise RuntimeError(f"simulated {stage} failure")
        if stage == "checking":
            self.bundle.parent.mkdir(parents=True, exist_ok=True)
            self.bundle.write_text(
                json.dumps(
                    {"task_id": self.task.task_id, "workflow_id": record.workflow_id},
                    sort_keys=True,
                ),
                encoding="utf-8",
            )
        return {"ok": True, "task_id": self.task.task_id, "stage": stage}

    def status(self, _record: WorkflowRecord) -> PipelineStatus:
        return PipelineStatus(
            review_bundle_path=self.bundle,
            review_bundle_sha256=(
                hashlib.sha256(self.bundle.read_bytes()).hexdigest()
                if self.bundle.is_file()
                else None
            ),
        )


class WorkerFixture:
    def __init__(
        self,
        root: Path,
        *,
        controller: str = "instance-01",
        task_count: int = 2,
        failures: dict[str, str] | None = None,
    ) -> None:
        self.root = root
        self.controller = controller
        self.assignment_path = root / "assignment.json"
        self.assignment_path.parent.mkdir(parents=True, exist_ok=True)
        self.assignment_path.write_text(
            json.dumps(_assignment(controller, task_count), ensure_ascii=False),
            encoding="utf-8",
        )
        assignment_sha = hashlib.sha256(self.assignment_path.read_bytes()).hexdigest()
        self.calls: list[tuple[str, str]] = []
        self.pipelines: dict[str, FakePipeline] = {}
        failures = failures or {}

        def factory(task: TaskDefinition, workflow_dir: Path) -> FakePipeline:
            key = workflow_dir.name
            if key not in self.pipelines:
                self.pipelines[key] = FakePipeline(
                    task,
                    workflow_dir,
                    self.calls,
                    fail_stage=failures.get(task.task_id),
                )
            return self.pipelines[key]

        self.worker = InstanceWorker(
            assignment_path=self.assignment_path,
            expected_controller=controller,
            expected_assignment_sha256=assignment_sha,
            instance_root=root / "instance",
            handler_factory=factory,
        )


class InstanceWorkerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def test_tick_advances_one_task_to_evidence_bound_attention(self) -> None:
        fixture = WorkerFixture(self.root)

        result = fixture.worker.tick()

        self.assertEqual("attention_required", result.action)
        self.assertEqual("go-task-0001", result.task_id)
        self.assertEqual("awaiting_controller_review", result.workflow_status)
        self.assertTrue(result.changed)
        self.assertEqual(
            [
                ("go-task-0001", "preparing"),
                ("go-task-0001", "solver_execute"),
                ("go-task-0001", "calibrating"),
                ("go-task-0001", "checking"),
            ],
            fixture.calls,
        )
        self.assertFalse(
            (fixture.worker.workflow_root / "wf-go-task-0002").exists(),
            "同一个 tick 不得触碰第二道题",
        )
        attention = fixture.worker.attention()
        self.assertIsNotNone(attention)
        assert attention is not None
        self.assertEqual("go-task-0001", attention["task"]["task_id"])
        self.assertEqual(result.workflow_id, attention["workflow"]["workflow_id"])
        self.assertEqual(
            result.status.active_revision, attention["workflow"]["revision"]
        )
        bundle = fixture.worker.instance_root / attention["review_bundle"]["path"]
        self.assertEqual(
            hashlib.sha256(bundle.read_bytes()).hexdigest(),
            attention["review_bundle"]["sha256"],
        )

    def test_attention_is_read_only_and_repeated_tick_does_not_advance(self) -> None:
        fixture = WorkerFixture(self.root)
        first = fixture.worker.tick()
        calls = list(fixture.calls)
        revision = first.status.active_revision
        one = copy.deepcopy(fixture.worker.attention())
        two = fixture.worker.attention()
        second = fixture.worker.tick()

        self.assertEqual(one, two)
        self.assertEqual(calls, fixture.calls)
        self.assertEqual(revision, second.status.active_revision)
        self.assertFalse(second.changed)
        self.assertEqual("attention_required", second.action)
        self.assertFalse((fixture.worker.workflow_root / "wf-go-task-0002").exists())

    def test_decision_then_next_tick_finishes_delivery(self) -> None:
        fixture = WorkerFixture(self.root)
        first = fixture.worker.tick()
        assert first.workflow_id is not None
        fixture.worker.store.controller_decide(
            first.workflow_id,
            fixture.controller,
            accept=True,
            review={"quality": "accepted", "evidence": "review bundle checked"},
        )

        result = fixture.worker.tick()

        self.assertEqual("delivered", result.workflow_status)
        self.assertEqual(1, result.status.delivered)
        self.assertEqual(1, result.status.accepted)
        self.assertIsNone(fixture.worker.attention())
        self.assertEqual(
            ["publishing", "exporting", "cleaning"],
            [stage for task, stage in fixture.calls if task == "go-task-0001"][-3:],
        )
        self.assertFalse((fixture.worker.workflow_root / "wf-go-task-0002").exists())

    def test_terminal_rejection_is_counted_and_next_tick_selects_next_task(self) -> None:
        fixture = WorkerFixture(self.root)
        first = fixture.worker.tick()
        assert first.workflow_id is not None
        fixture.worker.store.controller_decide(
            first.workflow_id,
            fixture.controller,
            accept=False,
            review={"quality": "rejected", "reason": "substantive contradiction"},
        )

        result = fixture.worker.tick()

        self.assertEqual("go-task-0002", result.task_id)
        self.assertEqual("attention_required", result.action)
        self.assertEqual(1, result.status.rejected)
        solver_tasks = [task for task, stage in fixture.calls if stage == "solver_execute"]
        self.assertEqual(["go-task-0001", "go-task-0002"], solver_tasks)

    def test_technical_failure_returns_naturally_and_never_touches_second_task(self) -> None:
        fixture = WorkerFixture(
            self.root, failures={"go-task-0001": "solver_execute"}
        )

        first = fixture.worker.tick()

        self.assertEqual("technical_failed", first.workflow_status)
        self.assertEqual(1, first.status.technical_failed)
        self.assertFalse((fixture.worker.workflow_root / "wf-go-task-0002").exists())
        second = fixture.worker.tick()
        self.assertEqual("go-task-0002", second.task_id)
        self.assertEqual("attention_required", second.action)

    def test_instance_lock_conflict_fails_immediately(self) -> None:
        fixture = WorkerFixture(self.root)

        with _instance_lock(fixture.worker.lock_path):
            started = time.monotonic()
            with self.assertRaises(WorkerBusyError):
                fixture.worker.tick()
            self.assertLess(time.monotonic() - started, 1.0)

    def test_runtime_guard_runs_before_any_stage(self) -> None:
        fixture = WorkerFixture(self.root)
        calls: list[str] = []

        def guard() -> None:
            calls.append("guard")
            raise RuntimeError("maintenance")

        fixture.worker.runtime_guard = guard
        with self.assertRaisesRegex(RuntimeError, "maintenance"):
            fixture.worker.tick()
        self.assertEqual(["guard"], calls)
        self.assertEqual([], fixture.calls)
        self.assertFalse(fixture.worker.workflow_root.joinpath("wf-go-task-0001").exists())

    def test_runtime_guard_rechecks_after_each_completed_stage(self) -> None:
        fixture = WorkerFixture(self.root)
        checks = 0

        def guard() -> None:
            nonlocal checks
            checks += 1
            if checks >= 3:
                raise RuntimeError("release changed")

        fixture.worker.runtime_guard = guard
        with self.assertRaisesRegex(RuntimeError, "release changed"):
            fixture.worker.tick()

        self.assertEqual([("go-task-0001", "preparing")], fixture.calls)
        record = fixture.worker.store.get("wf-go-task-0001")
        self.assertEqual("solver_execute", record.current_stage)
        self.assertEqual("running", record.status)

    def test_drain_before_first_task_does_not_create_workflow(self) -> None:
        fixture = WorkerFixture(self.root)
        fixture.worker.drain_path.write_text("{}\n", encoding="utf-8")

        result = fixture.worker.tick()

        self.assertEqual("drained", result.action)
        self.assertFalse(result.changed)
        self.assertEqual([], fixture.calls)
        self.assertFalse(fixture.worker.workflow_root.joinpath("wf-go-task-0001").exists())

    def test_drain_rejected_current_task_without_selecting_next(self) -> None:
        fixture = WorkerFixture(self.root)
        first = fixture.worker.tick()
        assert first.workflow_id is not None
        fixture.worker.drain_path.write_text("{}\n", encoding="utf-8")
        fixture.worker.store.controller_decide(
            first.workflow_id,
            fixture.controller,
            accept=False,
            review={"quality": "rejected", "reason": "controller decision"},
        )

        result = fixture.worker.tick()

        self.assertEqual("drained", result.action)
        self.assertEqual(1, result.status.rejected)
        self.assertFalse(fixture.worker.workflow_root.joinpath("wf-go-task-0002").exists())

    def test_drain_accepted_current_task_finishes_then_stops(self) -> None:
        fixture = WorkerFixture(self.root)
        first = fixture.worker.tick()
        assert first.workflow_id is not None
        fixture.worker.drain_path.write_text("{}\n", encoding="utf-8")
        fixture.worker.store.controller_decide(
            first.workflow_id,
            fixture.controller,
            accept=True,
            review={"quality": "accepted"},
        )

        delivered = fixture.worker.tick()
        drained = fixture.worker.tick()

        self.assertEqual("delivered", delivered.workflow_status)
        self.assertEqual("drained", drained.action)
        self.assertEqual(1, drained.status.delivered)
        self.assertFalse(fixture.worker.workflow_root.joinpath("wf-go-task-0002").exists())

    def test_run_loop_reports_attention_while_draining_active_task(self) -> None:
        fixture = WorkerFixture(self.root)
        first = fixture.worker.tick()
        self.assertEqual("attention_required", first.action)
        fixture.worker.drain_path.write_text("{}\n", encoding="utf-8")

        outcome = fixture.worker.run_loop(30.0, fixture.worker.drain_path)

        self.assertEqual("attention_required", outcome.reason)
        self.assertEqual(first.workflow_id, outcome.status.active_workflow_id)
        self.assertFalse(fixture.worker.workflow_root.joinpath("wf-go-task-0002").exists())

    def test_one_hundred_deliveries_do_not_stop_a_larger_assignment(self) -> None:
        fixture = WorkerFixture(self.root, task_count=101)
        read_persisted_record = fixture.worker._latest_record

        def latest_record(task: TaskDefinition) -> WorkflowRecord | None:
            if task.sequence <= 100:
                return WorkflowRecord(
                    workflow_id=f"wf-{task.task_id}",
                    task_id=task.task_id,
                    controller=fixture.controller,
                    status="delivered",
                    current_stage=None,
                    cli_invocations=1,
                    revision=1,
                    next_action="none",
                )
            return read_persisted_record(task)

        with mock.patch.object(
            fixture.worker, "_latest_record", side_effect=latest_record
        ):
            status = fixture.worker.status()
            next_task = fixture.worker.tick()

        self.assertEqual(100, status.delivered)
        self.assertEqual(1, status.pending)
        self.assertEqual("running", status.lifecycle)
        self.assertEqual("go-task-0101", next_task.task_id)
        self.assertEqual("attention_required", next_task.action)

    def test_campaign_target_is_the_complete_frozen_assignment(self) -> None:
        fixture = WorkerFixture(self.root, task_count=3)

        status = fixture.worker.status()

        self.assertEqual(3, status.target)
        self.assertEqual("ready", status.lifecycle)

    def test_run_loops_have_private_interruptible_waits(self) -> None:
        first = WorkerFixture(self.root / "one", controller="instance-01", task_count=1)
        second = WorkerFixture(self.root / "two", controller="instance-02", task_count=1)
        outcomes: dict[str, Any] = {}

        def run(name: str, fixture: WorkerFixture) -> None:
            outcomes[name] = fixture.worker.run_loop(
                30.0, fixture.worker.drain_path
            )

        thread_one = threading.Thread(target=run, args=("one", first), daemon=True)
        thread_two = threading.Thread(target=run, args=("two", second), daemon=True)
        thread_one.start()
        thread_two.start()
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if first.worker.attention_path.is_file() and second.worker.attention_path.is_file():
                break
            time.sleep(0.01)
        self.assertTrue(first.worker.attention_path.is_file())
        self.assertTrue(second.worker.attention_path.is_file())

        first.worker.request_stop()
        thread_one.join(2)
        self.assertFalse(thread_one.is_alive())
        self.assertTrue(thread_two.is_alive(), "一个实例的唤醒/停止不得影响另一个实例")
        second.worker.request_stop()
        thread_two.join(2)
        self.assertFalse(thread_two.is_alive())
        self.assertEqual("stopped", outcomes["one"].reason)
        self.assertEqual("stopped", outcomes["two"].reason)

    def test_external_file_wakeup_is_instance_local(self) -> None:
        fixture = WorkerFixture(self.root, task_count=1)
        outcome: dict[str, Any] = {}

        def run() -> None:
            outcome["value"] = fixture.worker.run_loop(
                30.0, fixture.worker.drain_path
            )

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and not fixture.worker.attention_path.is_file():
            time.sleep(0.01)
        self.assertTrue(fixture.worker.attention_path.is_file())

        # Simulate a separate controller process by constructing another worker
        # against the same instance and writing only the per-instance wake file.
        fixture.worker.wake()
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline and fixture.worker.wake_path.exists():
            time.sleep(0.01)
        self.assertFalse(fixture.worker.wake_path.exists())

        fixture.worker.request_stop()
        thread.join(2)
        self.assertFalse(thread.is_alive())
        self.assertEqual("stopped", outcome["value"].reason)


if __name__ == "__main__":
    unittest.main()
