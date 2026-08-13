from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from production_v2.lifecycle import InstanceLifecycle, LifecycleError


class InstanceLifecycleTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name) / "instance"
        (self.root / "app").mkdir(parents=True)
        (self.root / "bin").mkdir()
        (self.root / "config").mkdir()
        (self.root / "state").mkdir()
        (self.root / "work").mkdir()
        (self.root / "app" / "factory.py").write_text("print('v1')\n", encoding="utf-8")
        (self.root / "bin" / "run.ps1").write_text("Write-Output ok\n", encoding="utf-8")
        (self.root / "config" / "template.xlsx").write_bytes(b"template")
        (self.root / "instance.json").write_text("{}\n", encoding="utf-8")
        self.lifecycle = InstanceLifecycle(
            self.root, instance_id="instance-01", assignment_sha256="a" * 64
        )
        self.lifecycle.initialize()

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def summary(self) -> dict[str, object]:
        return {
            "overview": "本轮结束，先汇总观察再进入维护。",
            "observations": ["没有未封存的活动题目"],
            "recommended_changes": ["根据本轮证据更新实现并重新验证"],
        }

    def idle_status(self) -> dict[str, object]:
        return {"active_workflow_id": None, "accepted": 1, "failed": 0}

    def test_initial_state_is_maintenance_and_begin_freezes_application(self) -> None:
        self.assertEqual("maintenance", self.lifecycle.status().mode)
        running = self.lifecycle.begin_run()
        self.assertEqual("running", running.mode)
        self.assertEqual(1, running.cycle_index)
        self.assertEqual(running, self.lifecycle.require_running())

    def test_task_workspace_may_change_while_application_stays_frozen(self) -> None:
        self.lifecycle.begin_run()
        (self.root / "work" / "candidate.go").write_text("package p\n", encoding="utf-8")
        self.assertEqual("running", self.lifecycle.require_running().mode)

    def test_harness_change_is_detected_during_running(self) -> None:
        self.lifecycle.begin_run()
        (self.root / "app" / "factory.py").write_text("print('changed')\n", encoding="utf-8")
        with self.assertRaisesRegex(LifecycleError, "Harness 已变化"):
            self.lifecycle.require_running()
        inspection = self.lifecycle.inspect()
        self.assertEqual("running", inspection["mode"])
        self.assertFalse(inspection["application_integrity"])

    def test_launcher_change_is_also_detected(self) -> None:
        self.lifecycle.begin_run()
        (self.root / "bin" / "run.ps1").write_text("Write-Output changed\n", encoding="utf-8")
        with self.assertRaisesRegex(LifecycleError, "Harness 已变化"):
            self.lifecycle.require_running()

    def test_detected_drift_can_be_summarized_before_maintenance(self) -> None:
        self.lifecycle.begin_run()
        (self.root / "app" / "factory.py").write_text("print('accidental')\n", encoding="utf-8")
        maintenance = self.lifecycle.finish_run(
            {
                "overview": "运行版本发生漂移，停止后进入维护。",
                "observations": ["Harness 指纹变化"],
                "recommended_changes": ["恢复并重新验证发布内容"],
            },
            worker_status=self.idle_status(),
        )
        self.assertEqual("maintenance", maintenance.mode)
        summary = json.loads(
            (self.root / str(maintenance.summary_path)).read_text(encoding="utf-8")
        )
        self.assertTrue(summary["application_changed"])
        self.assertNotEqual(
            summary["application_sha256"], summary["current_application_sha256"]
        )

    def test_finish_requires_terminal_boundary_and_controller_summary(self) -> None:
        self.lifecycle.begin_run()
        with self.assertRaisesRegex(LifecycleError, "尚未到达终态"):
            self.lifecycle.finish_run(
                self.summary(),
                worker_status={"active_workflow_id": "wf-task-1"},
            )
        with self.assertRaisesRegex(LifecycleError, "overview"):
            self.lifecycle.finish_run(
                {"overview": "", "observations": [], "recommended_changes": []},
                worker_status=self.idle_status(),
            )

    def test_summary_precedes_maintenance_and_next_release(self) -> None:
        first = self.lifecycle.begin_run()
        maintenance = self.lifecycle.finish_run(
            self.summary(), worker_status=self.idle_status()
        )
        self.assertEqual("maintenance", maintenance.mode)
        assert maintenance.summary_path is not None
        self.assertTrue((self.root / maintenance.summary_path).is_file())

        (self.root / "app" / "factory.py").write_text("print('v2')\n", encoding="utf-8")
        second = self.lifecycle.begin_run()
        self.assertEqual(2, second.cycle_index)
        self.assertNotEqual(first.application_sha256, second.application_sha256)


if __name__ == "__main__":
    unittest.main()
