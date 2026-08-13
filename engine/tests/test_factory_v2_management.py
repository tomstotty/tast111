from __future__ import annotations

import argparse
import contextlib
import io
import json
import tempfile
import unittest
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import factory_v2
from production_v2.lifecycle import LifecycleError, load_instance_lifecycle


class _Status:
    def __init__(self, active_workflow_id: str | None) -> None:
        self.active_workflow_id = active_workflow_id

    def as_dict(self) -> dict[str, object]:
        return {"active_workflow_id": self.active_workflow_id}


@dataclass(frozen=True)
class _Tick:
    action: str
    task_id: str
    workflow_id: str
    workflow_status: str
    changed: bool
    status: _Status


class ManagementPlaneTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name) / "instance"
        for name in ("app", "bin", "config", "state"):
            (self.root / name).mkdir(parents=True, exist_ok=True)
        (self.root / "app" / "factory_v2.py").write_text(
            "print('factory')\n", encoding="utf-8"
        )
        (self.root / "bin" / "run.ps1").write_text(
            "Write-Output ok\n", encoding="utf-8"
        )
        (self.root / "config" / "policy.json").write_text(
            "{}\n", encoding="utf-8"
        )
        (self.root / "instance.json").write_text(
            json.dumps({
                "schema_version": 2,
                "instance_id": "instance-01",
                "platform": "windows-native",
                "paths": {"state_root": "state"},
                "files": {"assignments_sha256": "a" * 64},
            }),
            encoding="utf-8",
        )
        self.lifecycle = load_instance_lifecycle(self.root)
        self.lifecycle.initialize()

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def args(self, command: str, **values: object) -> argparse.Namespace:
        return argparse.Namespace(root=self.root, command=command, **values)

    def test_mode_uses_only_minimal_lifecycle_identity(self) -> None:
        with mock.patch.object(
            factory_v2, "_runtime_worker", side_effect=AssertionError("worker loaded")
        ):
            result = factory_v2.run_instance(self.args("mode"))
        self.assertTrue(result["ok"])
        self.assertEqual("maintenance", result["mode"]["mode"])

    def test_status_keeps_lifecycle_when_worker_stack_cannot_load(self) -> None:
        result = factory_v2.run_instance(self.args("status"))
        self.assertTrue(result["ok"])
        self.assertEqual("maintenance", result["mode"]["mode"])
        self.assertIsNone(result["status"])
        self.assertEqual("InstanceError", result["worker_error"]["error_type"])

    def test_stop_writes_drain_and_wake_without_loading_worker(self) -> None:
        with mock.patch.object(
            factory_v2, "_runtime_worker", side_effect=AssertionError("worker loaded")
        ):
            result = factory_v2.run_instance(self.args("stop"))
        self.assertTrue(result["drain_requested"])
        stop = json.loads(
            (self.root / "stop.requested.json").read_text(encoding="utf-8")
        )
        wake = json.loads(
            (self.root / "wake.requested.json").read_text(encoding="utf-8")
        )
        self.assertEqual("instance-01", stop["instance_id"])
        self.assertEqual(str(self.root), wake["instance_root"])

    def test_failed_begin_run_preserves_existing_drain_request(self) -> None:
        stop_path = self.root / "stop.requested.json"
        stop_path.write_text("{}\n", encoding="utf-8")
        lifecycle = mock.Mock()
        lifecycle.begin_run.side_effect = LifecycleError("cannot begin")
        worker = SimpleNamespace(lock_path=self.root / ".worker.lock")
        config = SimpleNamespace(root=self.root)
        with mock.patch.object(
            factory_v2,
            "_runtime_worker",
            return_value=(config, lifecycle, worker, None),
        ):
            with self.assertRaisesRegex(LifecycleError, "cannot begin"):
                factory_v2.run_instance(self.args("begin-run"))
        self.assertTrue(stop_path.is_file())

    def test_successful_begin_run_clears_drain_before_running(self) -> None:
        stop_path = self.root / "stop.requested.json"
        stop_path.write_text('{"schema_version":1}\n', encoding="utf-8")
        worker = SimpleNamespace(lock_path=self.root / ".worker.lock")
        config = SimpleNamespace(root=self.root)
        with mock.patch.object(
            factory_v2,
            "_runtime_worker",
            return_value=(config, self.lifecycle, worker, None),
        ):
            result = factory_v2.run_instance(self.args("begin-run"))
        self.assertEqual("running", result["mode"]["mode"])
        self.assertFalse(stop_path.exists())

    def test_finish_run_seals_active_workflow_when_task_stack_is_broken(self) -> None:
        from production_v2.workflow import WorkflowStore

        self.lifecycle.begin_run()
        store = WorkflowStore(self.root / "state" / "workflows")
        record = store.create("task-001", "instance-01")
        summary = self.root / "summary.json"
        summary.write_text(
            json.dumps({
                "overview": "task stack unavailable",
                "observations": ["assignment could not be loaded"],
                "recommended_changes": ["repair the deployed assignment"],
            }),
            encoding="utf-8",
        )

        result = factory_v2.run_instance(
            self.args("finish-run", summary=summary)
        )

        self.assertEqual("maintenance", result["mode"]["mode"])
        self.assertEqual("failed", store.get(record.workflow_id).status)
        self.assertTrue(
            (self.root / "state" / "workflows" / record.workflow_id / "maintenance-seal.json").is_file()
        )
        self.assertEqual(record.workflow_id, result["status"]["sealed_workflow_id"])

    def test_drain_blocks_new_attempt_authorization(self) -> None:
        self.lifecycle.begin_run()
        (self.root / "stop.requested.json").write_text("{}\n", encoding="utf-8")
        authorization = self.root / "authorization.json"
        authorization.write_text('{"reason":"retry"}\n', encoding="utf-8")
        worker = SimpleNamespace(lock_path=self.root / ".worker.lock")
        config = SimpleNamespace(root=self.root)
        with mock.patch.object(
            factory_v2,
            "_runtime_worker",
            return_value=(config, self.lifecycle, worker, None),
        ):
            with self.assertRaisesRegex(ValueError, "drain"):
                factory_v2.run_instance(
                    self.args(
                        "authorize-new-attempt",
                        workflow_id="wf-task-001",
                        authorization=authorization,
                    )
                )

    def test_instance_mode_does_not_load_production_policy(self) -> None:
        argv = [
            "factory_v2.py", "instance", "--root", str(self.root), "mode",
        ]
        output = io.StringIO()
        with (
            mock.patch("sys.argv", argv),
            mock.patch.dict("sys.modules", {"production_v2.policy": None}),
            contextlib.redirect_stdout(output),
        ):
            result = factory_v2.main()
        self.assertEqual(0, result)
        self.assertEqual("maintenance", json.loads(output.getvalue())["mode"]["mode"])

    def test_wake_reports_drained_without_ticking_when_no_workflow_is_active(self) -> None:
        self.lifecycle.begin_run()
        (self.root / "stop.requested.json").write_text("{}\n", encoding="utf-8")
        worker = mock.Mock()
        worker.status.return_value = _Status(None)
        config = SimpleNamespace(root=self.root)
        with mock.patch.object(
            factory_v2,
            "_runtime_worker",
            return_value=(config, self.lifecycle, worker, None),
        ):
            result = factory_v2.run_instance(self.args("wake"))
        self.assertTrue(result["drained"])
        worker.tick.assert_not_called()

    def test_wake_continues_active_workflow_during_drain(self) -> None:
        self.lifecycle.begin_run()
        (self.root / "stop.requested.json").write_text("{}\n", encoding="utf-8")
        worker = mock.Mock()
        worker.status.return_value = _Status("wf-1")
        worker.tick.return_value = _Tick(
            action="progressed",
            task_id="task-1",
            workflow_id="wf-1",
            workflow_status="verifying",
            changed=True,
            status=_Status("wf-1"),
        )
        config = SimpleNamespace(root=self.root)
        with mock.patch.object(
            factory_v2,
            "_runtime_worker",
            return_value=(config, self.lifecycle, worker, None),
        ):
            result = factory_v2.run_instance(self.args("wake"))
        self.assertEqual("progressed", result["tick"]["action"])
        worker.tick.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
