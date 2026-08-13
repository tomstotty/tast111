from __future__ import annotations

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from production_v2.assignment import TaskDefinition, VerificationPlan
from production_v2.verification import (
    VerificationError,
    inspect_candidate_changes,
    run_verification_matrix,
)


def task_with(plan: VerificationPlan, *, hidden: tuple[str, ...] = ("bug_test.go",)) -> TaskDefinition:
    return TaskDefinition(
        task_id="task-001",
        sample_id="bugfix_sample_001",
        sequence=1,
        repository="https://github.com/example/sample",
        base_commit="a" * 40,
        fix_commit="b" * 40,
        task_type="bugfix",
        bug_category="other",
        title="sample",
        prompt="p" * 200,
        gold_root_cause="root cause " * 3,
        success_criteria="passes",
        expected_source_paths=("logic.go",),
        expected_hidden_test_paths=hidden,
        verification=plan,
        windows_compatibility_sha256="c" * 64,
        test_delta_sha256="d" * 64,
        prompt_sha256="e" * 64,
        commands_sha256="f" * 64,
    )


class FakeRunner:
    def __init__(self, root: Path, *, fail_call: int | None = None):
        self.scratch_root = root / "scratch"
        self.cache_root = root / "cache"
        self.calls: list[dict[str, object]] = []
        self.fail_call = fail_call

    def run_repeated(self, **kwargs: object) -> dict[str, object]:
        self.calls.append(dict(kwargs))
        expect_pass = bool(kwargs["expect_pass"])
        returncode = 0 if expect_pass else 1
        expectation_met = len(self.calls) != self.fail_call
        return {
            "expectation_met": expectation_met,
            "process_invocations": 1,
            "repeat_actual": 2,
            "working_directory": kwargs["working_directory"],
            "source_unchanged": True,
            "protected_paths_unchanged": True,
            "attempts": [{
                "returncode": returncode,
                "timed_out": False,
                "duration_seconds": 0.01,
                "stdout": f"raw stdout {len(self.calls)}",
                "stderr": f"raw stderr {len(self.calls)}",
            }],
        }


class VerificationMatrixTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.baseline = self.root / "baseline"
        self.candidate = self.root / "candidate"
        self.gold = self.root / "gold"
        self.base_test = """package sample

func TestBug() {
	want := 1
	_ = want
}

func unchangedOne() {}
func unchangedTwo() {}
func unchangedThree() {}
func unchangedFour() {}
"""
        self.fixed_test = self.base_test.replace("want := 1", "want := 2")
        self.base_testdata = "before=one\nstable=two\nline=three\nline=four\n"
        self.fixed_testdata = self.base_testdata.replace("before=one", "before=fixed")
        for tree in (self.baseline, self.candidate, self.gold):
            tree.mkdir()
            (tree / "logic.go").write_text("package sample\n", encoding="utf-8")
        (self.candidate / "bug_test.go").write_text(self.base_test, encoding="utf-8")
        (self.candidate / "testdata").mkdir()
        (self.candidate / "testdata" / "case.txt").write_text(
            self.base_testdata, encoding="utf-8"
        )
        (self.candidate / ".gitignore").write_text(
            "new_hidden_test.go\n", encoding="utf-8"
        )
        for tree in (self.baseline, self.gold):
            (tree / "bug_test.go").write_text(self.fixed_test, encoding="utf-8")
            (tree / "testdata").mkdir()
            (tree / "testdata" / "case.txt").write_text(
                self.fixed_testdata, encoding="utf-8"
            )
        self.git = shutil.which("git.exe") or shutil.which("git")
        if self.git is None:
            self.skipTest("Git is required for Windows verification tests")
        self._git("init", "--initial-branch=work", "--quiet")
        self._git("config", "user.name", "Verification Test")
        self._git("config", "user.email", "verification@example.invalid")
        self._git("config", "core.autocrlf", "false")
        self._git("add", "--all")
        self._git("commit", "--quiet", "-m", "neutral baseline")

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def _git(self, *arguments: str) -> None:
        subprocess.run(
            [self.git, *arguments],
            cwd=self.candidate,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=True,
        )

    @staticmethod
    def plan() -> VerificationPlan:
        return VerificationPlan(
            working_directory="core",
            target=("go test . -count=2 -run '^TestBug$'",),
            unit=(
                "go test . -count=2 -run '^TestBug$'",
                "go test ./... -count=2",
            ),
            integration=("go test ./... -count=2",),
            regression=("go test . -count=2 -run '^TestBug$'",),
        )

    def test_deduplicates_commands_maps_categories_and_keeps_raw_output(self) -> None:
        runner = FakeRunner(self.root)
        with mock.patch(
            "production_v2.verification._git_changed_paths",
            return_value=("logic.go", "helper.go"),
        ):
            receipt = run_verification_matrix(
                task_with(self.plan()),
                baseline_root=self.baseline,
                candidate_root=self.candidate,
                gold_root=self.gold,
                runner=runner,  # type: ignore[arg-type]
            )

        # One unique target for before; two unique commands each for gold/model.
        self.assertEqual(5, len(runner.calls))
        self.assertEqual(
            ["target", "unit", "regression"],
            receipt["command_classification"][0]["categories"],
        )
        self.assertEqual(
            ["unit", "integration"],
            receipt["command_classification"][1]["categories"],
        )
        self.assertEqual("2/2 red", receipt["before"]["outcome"])
        self.assertEqual("2/2 green", receipt["model"]["outcome"])
        self.assertEqual("2/2 green", receipt["gold"]["outcome"])
        self.assertEqual("raw stdout 1", receipt["before"]["commands"][0]["stdout"])
        self.assertEqual("raw stderr 1", receipt["before"]["commands"][0]["stderr"])
        self.assertTrue(receipt["accepted"])
        self.assertEqual(64, len(receipt["receipt_sha256"]))
        self.assertTrue(all(call["repeat"] == 2 for call in runner.calls))
        self.assertTrue(
            all(call["working_directory"] == "core" for call in runner.calls)
        )

    def test_existing_hidden_test_and_testdata_changes_are_replaced_in_disposable_copy(self) -> None:
        candidate_test = self.base_test + "\nfunc TestSolverAddition() {}\n"
        candidate_testdata = self.base_testdata + "solver=addition\n"
        (self.candidate / "logic.go").write_text(
            "package sample\n\nfunc Fixed() bool { return true }\n", encoding="utf-8"
        )
        (self.candidate / "bug_test.go").write_text(candidate_test, encoding="utf-8")
        (self.candidate / "testdata" / "case.txt").write_text(
            candidate_testdata, encoding="utf-8"
        )

        class InspectingRunner(FakeRunner):
            def run_repeated(inner_self, **kwargs: object) -> dict[str, object]:
                source = Path(kwargs["source"])  # type: ignore[arg-type]
                if len(inner_self.calls) >= 3:
                    merged_test = (source / "bug_test.go").read_text(encoding="utf-8")
                    merged_testdata = (source / "testdata" / "case.txt").read_text(
                        encoding="utf-8"
                    )
                    self.assertIn("want := 2", merged_test)
                    self.assertNotIn("TestSolverAddition", merged_test)
                    self.assertIn("before=fixed", merged_testdata)
                    self.assertNotIn("solver=addition", merged_testdata)
                return super(InspectingRunner, inner_self).run_repeated(**kwargs)

        runner = InspectingRunner(self.root)
        receipt = run_verification_matrix(
            task_with(
                self.plan(), hidden=("bug_test.go", "testdata/case.txt")
            ),
            baseline_root=self.baseline,
            candidate_root=self.candidate,
            gold_root=self.gold,
            runner=runner,  # type: ignore[arg-type]
        )
        self.assertTrue(receipt["accepted"])
        self.assertEqual(
            candidate_test,
            (self.candidate / "bug_test.go").read_text(encoding="utf-8"),
        )
        self.assertEqual(
            candidate_testdata,
            (self.candidate / "testdata" / "case.txt").read_text(encoding="utf-8"),
        )

    def test_candidate_cannot_forge_c_added_hidden_file_even_when_gitignored(self) -> None:
        (self.baseline / "new_hidden_test.go").write_text(
            "package sample\n\nfunc TestHidden() {}\n", encoding="utf-8"
        )
        (self.gold / "new_hidden_test.go").write_text(
            "package sample\n\nfunc TestHidden() {}\n", encoding="utf-8"
        )
        (self.candidate / "new_hidden_test.go").write_text(
            "package sample\n\n// forged by candidate\n", encoding="utf-8"
        )
        (self.candidate / "logic.go").write_text(
            "package sample\n\nfunc Fixed() bool { return true }\n", encoding="utf-8"
        )

        with self.assertRaisesRegex(VerificationError, "新增隐藏验证路径"):
            run_verification_matrix(
                task_with(self.plan(), hidden=("new_hidden_test.go",)),
                baseline_root=self.baseline,
                candidate_root=self.candidate,
                gold_root=self.gold,
                runner=FakeRunner(self.root),  # type: ignore[arg-type]
            )

    def test_candidate_cannot_delete_d_existing_hidden_file(self) -> None:
        (self.candidate / "bug_test.go").unlink()
        (self.candidate / "logic.go").write_text(
            "package sample\n\nfunc Fixed() bool { return true }\n", encoding="utf-8"
        )

        with self.assertRaisesRegex(VerificationError, "删除了 D 中已有的隐藏验证文件"):
            run_verification_matrix(
                task_with(self.plan()),
                baseline_root=self.baseline,
                candidate_root=self.candidate,
                gold_root=self.gold,
                runner=FakeRunner(self.root),  # type: ignore[arg-type]
            )

    def test_same_hunk_candidate_test_change_is_replaced_by_frozen_fix_file(self) -> None:
        (self.candidate / "bug_test.go").write_text(
            self.base_test.replace("want := 1", "want := 99"), encoding="utf-8"
        )
        (self.candidate / "logic.go").write_text(
            "package sample\n\nfunc Fixed() bool { return true }\n", encoding="utf-8"
        )

        class InspectingRunner(FakeRunner):
            def run_repeated(inner_self, **kwargs: object) -> dict[str, object]:
                source = Path(kwargs["source"])  # type: ignore[arg-type]
                if len(inner_self.calls) >= 3:
                    hidden = (source / "bug_test.go").read_text(encoding="utf-8")
                    self.assertIn("want := 2", hidden)
                    self.assertNotIn("want := 99", hidden)
                return super(InspectingRunner, inner_self).run_repeated(**kwargs)

        receipt = run_verification_matrix(
            task_with(self.plan()),
            baseline_root=self.baseline,
            candidate_root=self.candidate,
            gold_root=self.gold,
            runner=InspectingRunner(self.root),  # type: ignore[arg-type]
        )
        self.assertTrue(receipt["accepted"])

    def test_baseline_that_is_not_two_of_two_red_fails_closed(self) -> None:
        runner = FakeRunner(self.root, fail_call=1)
        with mock.patch(
            "production_v2.verification._git_changed_paths", return_value=("logic.go",)
        ):
            with self.assertRaisesRegex(VerificationError, "真实 2/2"):
                run_verification_matrix(
                    task_with(self.plan()),
                    baseline_root=self.baseline,
                    candidate_root=self.candidate,
                    gold_root=self.gold,
                    runner=runner,  # type: ignore[arg-type]
                )
        self.assertEqual(1, len(runner.calls))

    def test_candidate_without_changes_is_rejected(self) -> None:
        with mock.patch(
            "production_v2.verification._git_changed_paths", return_value=()
        ):
            with self.assertRaisesRegex(VerificationError, "没有任何实现变更"):
                inspect_candidate_changes(self.candidate, ("bug_test.go",))

    def test_candidate_must_change_a_go_implementation_file(self) -> None:
        with mock.patch(
            "production_v2.verification._git_changed_paths", return_value=("README.md",)
        ):
            with self.assertRaisesRegex(VerificationError, "没有 Go 实现文件"):
                inspect_candidate_changes(self.candidate, ("bug_test.go",))

    def test_protected_candidate_paths_are_rejected(self) -> None:
        cases = (
            "logic_test.go",
            "testdata/input.json",
            "fixture/case.json",
            "fixtures.json",
            "go.mod",
            "nested/go.sum",
            "vendor/example/code.go",
        )
        for relative in cases:
            with self.subTest(relative=relative), mock.patch(
                "production_v2.verification._git_changed_paths",
                return_value=("logic.go", relative),
            ):
                with self.assertRaisesRegex(VerificationError, "受保护内容"):
                    inspect_candidate_changes(self.candidate, ("bug_test.go",))

    def test_non_count_two_command_is_rejected_before_any_git_or_test(self) -> None:
        plan = VerificationPlan(
            working_directory=".",
            target=("go test . -count=1",),
            unit=(),
            integration=(),
            regression=("go test ./... -count=2",),
        )
        runner = FakeRunner(self.root)
        with mock.patch("production_v2.verification._git_changed_paths") as changed:
            with self.assertRaisesRegex(VerificationError, "-count=2"):
                run_verification_matrix(
                    task_with(plan),
                    baseline_root=self.baseline,
                    candidate_root=self.candidate,
                    gold_root=self.gold,
                    runner=runner,  # type: ignore[arg-type]
                )
        changed.assert_not_called()
        self.assertEqual([], runner.calls)


if __name__ == "__main__":
    unittest.main()
