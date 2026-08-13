from __future__ import annotations

import hashlib
import json
import multiprocessing
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from production_v2.workflow import (
    WorkflowError,
    WorkflowStore,
    _task_lock,
    _write_json_exclusive,
)


class SimulatedCrash(BaseException):
    """模拟解释器/进程在处理器返回前退出，不走普通异常收据。"""


def _hold_process_lock(path: str, ready: multiprocessing.synchronize.Event) -> None:
    with _task_lock(Path(path)):
        ready.set()
        time.sleep(30)


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


class WorkflowRecoveryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name) / "workflows"
        self.store = WorkflowStore(self.root)
        self.record = self.store.create("go-task-0001", "slot-01")
        self.directory = self.root / self.record.workflow_id

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def test_immutable_receipt_is_published_only_after_complete_temp_file(self) -> None:
        target = self.directory / "atomic-receipt.json"
        with mock.patch(
            "production_v2.workflow.os.link", side_effect=OSError("publish crash")
        ):
            with self.assertRaisesRegex(OSError, "publish crash"):
                _write_json_exclusive(target, {"complete": True})
        self.assertFalse(target.exists())
        self.assertEqual([], list(self.directory.glob(".atomic-receipt.json.*.tmp")))

        _write_json_exclusive(target, {"complete": True})
        before = target.read_bytes()
        with self.assertRaisesRegex(WorkflowError, "不可变收据已存在"):
            _write_json_exclusive(target, {"complete": False})
        self.assertEqual(before, target.read_bytes())

    def test_process_lock_is_nonblocking_and_released_when_process_exits(self) -> None:
        context = multiprocessing.get_context("spawn")
        ready = context.Event()
        lock_path = self.directory / ".process-test.lock"
        process = context.Process(
            target=_hold_process_lock, args=(str(lock_path), ready)
        )
        process.start()
        try:
            self.assertTrue(ready.wait(10), "子进程未及时取得测试锁")
            with self.assertRaisesRegex(WorkflowError, "唯一控制进程"):
                with _task_lock(lock_path):
                    pass
        finally:
            process.terminate()
            process.join(10)
            if process.is_alive():
                process.kill()
                process.join(10)
        with _task_lock(lock_path):
            pass

    def test_reconcile_restarts_started_idempotent_script_stage(self) -> None:
        calls: list[str] = []

        def crash_once(_record, stage):
            calls.append(stage)
            if stage == "preparing" and calls.count("preparing") == 1:
                raise SimulatedCrash()
            return {"ok": True, "stage": stage}

        with self.assertRaises(SimulatedCrash):
            self.store.advance(self.record.workflow_id, "slot-01", crash_once)
        started = self.directory / "stages" / "00-preparing.started.json"
        self.assertTrue(started.is_file())

        result = self.store.advance(
            self.record.workflow_id, "slot-01", crash_once
        )
        self.assertEqual("awaiting_controller_review", result.status)
        self.assertEqual(2, calls.count("preparing"))
        self.assertEqual(1, result.cli_invocations)

    def test_reconcile_advances_from_completed_receipt_when_snapshot_lags(self) -> None:
        started = self.directory / "stages" / "00-preparing.started.json"
        completed = self.directory / "stages" / "00-preparing.completed.json"
        _write_json_exclusive(started, {
            "schema_version": 1,
            "stage": "preparing",
            "owner": "script",
            "status": "running",
            "started_at": "2026-08-13T00:00:00+00:00",
        })
        _write_json_exclusive(completed, {
            "schema_version": 1,
            "stage": "preparing",
            "owner": "script",
            "status": "completed",
            "finished_at": "2026-08-13T00:00:01+00:00",
            "result": {"ok": True},
        })

        recovered = self.store.reconcile(
            self.record.workflow_id, "slot-01"
        )
        self.assertEqual("solver_execute", recovered.current_stage)
        self.assertEqual("run_script", recovered.next_action)

    def test_unknown_cli_result_is_terminal_for_original_attempt(self) -> None:
        calls: list[str] = []

        def crash_cli(_record, stage):
            calls.append(stage)
            if stage == "solver_execute":
                raise SimulatedCrash()
            return {"ok": True, "stage": stage}

        with self.assertRaises(SimulatedCrash):
            self.store.advance(self.record.workflow_id, "slot-01", crash_cli)
        recovered = self.store.reconcile(
            self.record.workflow_id, "slot-01"
        )
        self.assertEqual("technical_failed", recovered.status)
        self.assertEqual("authorize_new_attempt", recovered.next_action)
        self.assertEqual(1, recovered.cli_invocations)
        failure = json.loads(
            (self.directory / "stages" / "01-solver_execute.failed.json").read_text(
                encoding="utf-8"
            )
        )
        self.assertEqual("unknown_after_crash", failure["failure_kind"])

        before = list(calls)
        unchanged = self.store.advance(
            self.record.workflow_id, "slot-01", crash_cli
        )
        self.assertEqual("technical_failed", unchanged.status)
        self.assertEqual(before, calls, "原 attempt 不得再次发送 CLI")

    def test_controller_authorizes_separate_attempt_bound_to_failure(self) -> None:
        def crash_cli(_record, stage):
            if stage == "solver_execute":
                raise SimulatedCrash()
            return {"ok": True}

        with self.assertRaises(SimulatedCrash):
            self.store.advance(self.record.workflow_id, "slot-01", crash_cli)
        self.store.reconcile(self.record.workflow_id, "slot-01")
        authorization = {"reason": "transient transport failure confirmed"}
        fresh = self.store.authorize_new_attempt(
            self.record.workflow_id,
            "slot-01",
            authorization=authorization,
        )

        self.assertEqual(f"{self.record.workflow_id}-attempt-002", fresh.workflow_id)
        self.assertEqual("ready", fresh.status)
        self.assertEqual(0, fresh.cli_invocations)
        old_failure = self.directory / "stages" / "01-solver_execute.failed.json"
        authorization_path = self.directory / "retry-authorization.json"
        new_state = json.loads(
            (self.root / fresh.workflow_id / "state.json").read_text(encoding="utf-8")
        )
        self.assertEqual(_sha256(old_failure), new_state["retry_binding"]["previous_failure_sha256"])
        self.assertEqual(_sha256(authorization_path), new_state["retry_binding"]["authorization_sha256"])
        self.assertEqual(self.record.workflow_id, new_state["retry_binding"]["previous_workflow_id"])

        same = self.store.authorize_new_attempt(
            self.record.workflow_id,
            "slot-01",
            authorization=authorization,
        )
        self.assertEqual(fresh, same)
        with self.assertRaisesRegex(WorkflowError, "授权与本次请求不一致"):
            self.store.authorize_new_attempt(
                self.record.workflow_id,
                "slot-01",
                authorization={"reason": "different"},
            )

    def test_authorization_uses_failed_attempt_stage_index_after_reorder(self) -> None:
        def crash_cli(_record, stage):
            if stage == "solver_execute":
                raise SimulatedCrash()
            return {"ok": True}

        with self.assertRaises(SimulatedCrash):
            self.store.advance(self.record.workflow_id, "slot-01", crash_cli)
        self.store.reconcile(self.record.workflow_id, "slot-01")

        current_failure = self.directory / "stages" / "01-solver_execute.failed.json"
        historical_failure = self.directory / "stages" / "02-solver_execute.failed.json"
        current_failure.replace(historical_failure)
        state_path = self.directory / "state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state["stage_index"] = 2
        state_path.write_text(
            json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )

        fresh = self.store.authorize_new_attempt(
            self.record.workflow_id,
            "slot-01",
            authorization={"reason": "release reordered stages"},
        )
        new_state = json.loads(
            (self.root / fresh.workflow_id / "state.json").read_text(encoding="utf-8")
        )
        self.assertEqual(
            _sha256(historical_failure),
            new_state["retry_binding"]["previous_failure_sha256"],
        )

    def test_maintenance_seal_is_terminal_and_idempotent(self) -> None:
        evidence = {
            "expected_application_sha256": "a" * 64,
            "current_application_sha256": "b" * 64,
        }

        first = self.store.seal_for_maintenance(
            self.record.workflow_id,
            "slot-01",
            reason="release drift",
            evidence=evidence,
        )
        second = self.store.seal_for_maintenance(
            self.record.workflow_id,
            "slot-01",
            reason="release drift",
            evidence=evidence,
        )

        self.assertEqual("failed", first.status)
        self.assertEqual(first, second)
        self.assertTrue((self.directory / "maintenance-seal.json").is_file())
        self.assertEqual(
            "sealed_for_maintenance",
            self.store.events(self.record.workflow_id)[-1]["event"],
        )

    def test_reconcile_consumes_attention_only_after_decision_receipt(self) -> None:
        result = self.store.advance(
            self.record.workflow_id,
            "slot-01",
            lambda _record, stage: {"ok": True, "stage": stage},
        )
        self.assertEqual("awaiting_controller_review", result.status)
        attention = self.directory / "attention.json"
        self.assertTrue(attention.is_file())

        decision = self.directory / "stages" / "04-controller_review.completed.json"
        _write_json_exclusive(decision, {
            "schema_version": 1,
            "stage": "controller_review",
            "owner": "controller",
            "status": "completed",
            "finished_at": "2026-08-13T00:00:00+00:00",
            "decision": "accept",
            "result": {"trajectory": "acceptable"},
        })
        # 模拟决定收据已经持久化，但快照更新和通知消费前进程崩溃。
        recovered = self.store.reconcile(
            self.record.workflow_id, "slot-01"
        )
        self.assertEqual("publishing", recovered.current_stage)
        self.assertFalse(attention.exists())
        consumed = json.loads(
            (self.directory / "attention.consumed.json").read_text(encoding="utf-8")
        )
        self.assertEqual(_sha256(decision), consumed["decision_sha256"])


if __name__ == "__main__":
    unittest.main()
