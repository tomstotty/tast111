from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from production_v2.runner import FilesystemCopyRunner, RunnerError


def json_stream(*, repeat: int, outcomes: list[str]) -> str:
    events: list[dict[str, object]] = [
        {"Time": "2026-01-01T00:00:00Z", "Action": "start", "Package": "sample"}
    ]
    for index in range(repeat):
        events.extend(
            [
                {
                    "Time": f"2026-01-01T00:00:0{index + 1}Z",
                    "Action": "run",
                    "Package": "sample",
                    "Test": "TestTarget",
                },
                {
                    "Time": f"2026-01-01T00:00:0{index + 1}Z",
                    "Action": outcomes[index],
                    "Package": "sample",
                    "Test": "TestTarget",
                    "Elapsed": 0.01,
                },
            ]
        )
    package_action = "fail" if "fail" in outcomes else "pass"
    events.append(
        {
            "Time": "2026-01-01T00:00:09Z",
            "Action": package_action,
            "Package": "sample",
            "Elapsed": 0.1,
        }
    )
    return "".join(json.dumps(event) + "\n" for event in events)


class FilesystemCopyRunnerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.source = self.root / "source"
        self.source.mkdir()
        (self.source / "main.go").write_text("package sample\n", encoding="utf-8")

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def test_one_process_uses_real_count_and_json_evidence(self) -> None:
        completed = subprocess.CompletedProcess(
            args=[],
            returncode=0,
            stdout=json_stream(repeat=2, outcomes=["pass", "pass"]),
            stderr="",
        )
        with mock.patch(
            "production_v2.runner.subprocess.run", return_value=completed
        ) as run:
            result = FilesystemCopyRunner(self.root / "scratch").run_repeated(
                source=self.source,
                command="go test ./... -race -count=2",
                repeat=2,
                expect_pass=True,
            )

        self.assertEqual(1, run.call_count)
        argv = run.call_args.args[0]
        self.assertIn("-count=2", argv)
        self.assertIn("-json", argv)
        self.assertNotIn("-count=1", argv)
        self.assertEqual(1, result["process_invocations"])
        self.assertEqual(2, result["repeat_actual"])
        self.assertTrue(result["expectation_met"])
        self.assertEqual(
            "top-level-test-events-and-package-completion",
            result["repeat_evidence"]["method"],
        )
        self.assertFalse(result["workspace_changed_by_test"])
        self.assertFalse(result["isolation"]["security_boundary"])
        self.assertFalse(result["isolation"]["docker"])
        self.assertFalse(result["isolation"]["os_sandbox"])
        workspace = Path(run.call_args.kwargs["cwd"])
        for key in ("HOME", "TMPDIR", "GOCACHE", "GOMODCACHE"):
            self.assertFalse(
                Path(run.call_args.kwargs["env"][key]).is_relative_to(workspace)
            )

    def test_all_repetitions_must_fail_before_red_is_accepted(self) -> None:
        mixed = subprocess.CompletedProcess(
            args=[],
            returncode=1,
            stdout=json_stream(repeat=2, outcomes=["fail", "pass"]),
            stderr="",
        )
        with mock.patch("production_v2.runner.subprocess.run", return_value=mixed):
            result = FilesystemCopyRunner(self.root / "scratch").run_repeated(
                source=self.source,
                command="go test . -count=2 -run '^TestTarget$'",
                repeat=2,
                expect_pass=False,
            )
        self.assertEqual(2, result["repeat_actual"])
        self.assertFalse(result["expectation_met"])
        self.assertEqual([], result["repeat_evidence"]["tests_failed_each_repeat"])

    def test_two_repetitions_can_be_verified_red_in_one_process(self) -> None:
        failed = subprocess.CompletedProcess(
            args=[],
            returncode=1,
            stdout=json_stream(repeat=2, outcomes=["fail"] * 2),
            stderr="target failed\n",
        )
        with mock.patch("production_v2.runner.subprocess.run", return_value=failed) as run:
            result = FilesystemCopyRunner(self.root / "scratch").run_repeated(
                source=self.source,
                command="go test . -count=2 -run '^TestTarget$'",
                repeat=2,
                expect_pass=False,
            )
        self.assertEqual(1, run.call_count)
        self.assertEqual(2, result["repeat_actual"])
        self.assertTrue(result["expectation_met"])

    def test_missing_json_completion_never_claims_repetitions(self) -> None:
        completed = subprocess.CompletedProcess(
            args=[], returncode=0, stdout="ok sample 0.01s\n", stderr=""
        )
        with mock.patch("production_v2.runner.subprocess.run", return_value=completed):
            result = FilesystemCopyRunner(self.root / "scratch").run_repeated(
                source=self.source,
                command="go test . -count=2",
                repeat=2,
                expect_pass=True,
            )
        self.assertEqual(0, result["repeat_actual"])
        self.assertFalse(result["expectation_met"])
        self.assertEqual("unverified", result["repeat_evidence"]["method"])

    def test_package_completion_is_named_as_weaker_no_test_fallback(self) -> None:
        output = json.dumps(
            {
                "Time": "2026-01-01T00:00:01Z",
                "Action": "pass",
                "Package": "sample",
                "Elapsed": 0.01,
            }
        ) + "\n"
        completed = subprocess.CompletedProcess(
            args=[], returncode=0, stdout=output, stderr=""
        )
        with mock.patch("production_v2.runner.subprocess.run", return_value=completed):
            result = FilesystemCopyRunner(self.root / "scratch").run_repeated(
                source=self.source,
                command="go test . -count=2",
                repeat=2,
                expect_pass=True,
            )
        self.assertEqual(2, result["repeat_actual"])
        self.assertTrue(result["expectation_met"])
        self.assertEqual(
            "count-flag-and-package-completion-no-test-events",
            result["repeat_evidence"]["method"],
        )

    def test_filtered_command_cannot_pass_when_target_test_did_not_run(self) -> None:
        output = json.dumps(
            {
                "Time": "2026-01-01T00:00:01Z",
                "Action": "pass",
                "Package": "sample",
                "Elapsed": 0.01,
            }
        ) + "\n"
        completed = subprocess.CompletedProcess(
            args=[], returncode=0, stdout=output, stderr=""
        )
        with mock.patch("production_v2.runner.subprocess.run", return_value=completed):
            result = FilesystemCopyRunner(self.root / "scratch").run_repeated(
                source=self.source,
                command="go test . -count=2 -run '^TestMissing$'",
                repeat=2,
                expect_pass=True,
            )
        self.assertEqual(0, result["repeat_actual"])
        self.assertFalse(result["expectation_met"])
        self.assertEqual("unverified", result["repeat_evidence"]["method"])

    def test_scratch_directory_inside_source_is_rejected(self) -> None:
        with self.assertRaisesRegex(RunnerError, "不能位于源码目录内"):
            FilesystemCopyRunner(self.source / "scratch").run_repeated(
                source=self.source,
                command="go test . -count=2",
                repeat=2,
                expect_pass=True,
            )

    def test_module_subdirectory_and_persistent_cache_are_used(self) -> None:
        module = self.source / "core"
        module.mkdir()
        (module / "core.go").write_text("package core\n", encoding="utf-8")
        completed = subprocess.CompletedProcess(
            args=[], returncode=0,
            stdout=json_stream(repeat=2, outcomes=["pass", "pass"]), stderr="",
        )
        cache = self.root / "instance-cache"
        with mock.patch("production_v2.runner.subprocess.run", return_value=completed) as run:
            result = FilesystemCopyRunner(
                self.root / "scratch", cache_root=cache
            ).run_repeated(
                source=self.source,
                working_directory="core",
                command="go test . -count=2",
                repeat=2,
                expect_pass=True,
            )
        self.assertEqual("core", result["working_directory"])
        self.assertEqual("core", Path(run.call_args.kwargs["cwd"]).name)
        self.assertTrue(
            Path(run.call_args.kwargs["env"]["GOCACHE"]).is_relative_to(cache.resolve())
        )

    def test_working_directory_cannot_escape(self) -> None:
        with self.assertRaisesRegex(RunnerError, "相对目录"):
            FilesystemCopyRunner(self.root / "scratch").run_repeated(
                source=self.source,
                working_directory="../outside",
                command="go test . -count=2",
                repeat=2,
                expect_pass=True,
            )


if __name__ == "__main__":
    unittest.main()
