from __future__ import annotations

import contextlib
import io
import json
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path

from production_v2.windows_native import (
    WindowsEvidenceError,
    evaluate_windows_candidate,
    freeze_windows_compatibility,
    load_windows_policy,
    main,
)


ROOT = Path(__file__).resolve().parents[1]


def pure_go_evidence() -> dict[str, object]:
    return {
        "schema_version": 1,
        "candidate": {
            "repository": "https://github.com/owner/pure-go",
            "base_commit": "a" * 40,
            "fix_commit": "b" * 40,
        },
        "inspection": {
            "task_files": [{
                "path": "parser/parser.go",
                "build_constraints": [],
                "imports": ["fmt", "strings"],
                "symbols": ["strings.TrimSpace"],
            }],
            "required_tools": ["go"],
            "required_commands": [["go", "test", "./...", "-count=2"]],
            "requires_cgo": False,
            "cgo_external_dependencies": [],
            "linux_only_syscalls": [],
            "unknowns": [],
        },
        "windows_test": {
            "platform": "windows",
            "command": ["go", "test", "./...", "-count=2"],
            "returncode": 0,
            "timed_out": False,
            "stdout_sha256": "c" * 64,
            "stderr_sha256": "d" * 64,
        },
    }


class WindowsNativeCandidateTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.policy = load_windows_policy(ROOT / "config" / "windows-candidate-policy.json")

    def test_accepts_complete_pure_go_windows_evidence(self) -> None:
        result = evaluate_windows_candidate(pure_go_evidence(), self.policy)
        self.assertTrue(result["eligible"])
        self.assertEqual("accepted", result["decision"])
        self.assertEqual([], result["findings"])

    def test_rejects_linux_only_file_and_build_constraint(self) -> None:
        evidence = pure_go_evidence()
        evidence["inspection"]["task_files"][0].update({
            "path": "poller/poller_linux.go",
            "build_constraints": ["//go:build linux && amd64"],
        })
        result = evaluate_windows_candidate(evidence, self.policy)
        codes = {finding["code"] for finding in result["findings"]}
        self.assertFalse(result["eligible"])
        self.assertIn("linux_only_build_scope", codes)

    def test_windows_capable_build_expression_is_not_linux_only(self) -> None:
        evidence = pure_go_evidence()
        evidence["inspection"]["task_files"][0]["build_constraints"] = [
            "//go:build linux || windows"
        ]
        result = evaluate_windows_candidate(evidence, self.policy)
        self.assertTrue(result["eligible"])

    def test_rejects_linux_syscall_and_non_native_tools(self) -> None:
        evidence = pure_go_evidence()
        file_evidence = evidence["inspection"]["task_files"][0]
        file_evidence["imports"] = ["golang.org/x/sys/unix"]
        file_evidence["symbols"] = ["unix.EpollWait"]
        evidence["inspection"]["required_tools"] = ["go", "bash", "docker"]
        result = evaluate_windows_candidate(evidence, self.policy)
        codes = {finding["code"] for finding in result["findings"]}
        self.assertIn("linux_only_syscall", codes)
        self.assertIn("non_windows_runtime_dependency", codes)

    def test_rejects_required_cgo_external_dependency(self) -> None:
        evidence = pure_go_evidence()
        evidence["inspection"]["requires_cgo"] = True
        evidence["inspection"]["cgo_external_dependencies"] = ["libnative"]
        result = evaluate_windows_candidate(evidence, self.policy)
        self.assertIn(
            "required_cgo_dependency",
            {finding["code"] for finding in result["findings"]},
        )

    def test_non_windows_or_failed_test_is_rejected(self) -> None:
        evidence = pure_go_evidence()
        evidence["windows_test"].update({"platform": "linux", "returncode": 1})
        result = evaluate_windows_candidate(evidence, self.policy)
        codes = {finding["code"] for finding in result["findings"]}
        self.assertIn("windows_test_not_native", codes)
        self.assertIn("windows_go_test_failed", codes)

    def test_windows_test_must_use_customer_count_two(self) -> None:
        evidence = pure_go_evidence()
        evidence["windows_test"]["command"] = [
            "go", "test", "./...", "-count=1"
        ]
        result = evaluate_windows_candidate(evidence, self.policy)
        self.assertFalse(result["eligible"])
        self.assertIn(
            "windows_go_test_invalid",
            {finding["code"] for finding in result["findings"]},
        )

    def test_unknown_risk_fails_closed(self) -> None:
        evidence = pure_go_evidence()
        evidence["inspection"]["unknowns"] = ["native dependency not inspected"]
        result = evaluate_windows_candidate(evidence, self.policy)
        self.assertFalse(result["eligible"])
        self.assertIn(
            "unknown_compatibility_risk",
            {finding["code"] for finding in result["findings"]},
        )

        incomplete = pure_go_evidence()
        del incomplete["inspection"]["requires_cgo"]
        result = evaluate_windows_candidate(incomplete, self.policy)
        self.assertIn(
            "evidence_incomplete",
            {finding["code"] for finding in result["findings"]},
        )

    def test_freeze_is_immutable(self) -> None:
        evidence = pure_go_evidence()
        decision = evaluate_windows_candidate(evidence, self.policy)
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "windows-compatibility.json"
            receipt = freeze_windows_compatibility(evidence, decision, path)
            self.assertTrue(receipt["created"])
            frozen = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(decision, frozen["decision"])
            same = freeze_windows_compatibility(evidence, decision, path)
            self.assertFalse(same["created"])
            self.assertEqual(receipt["sha256"], same["sha256"])
            changed = {**evidence, "extra": True}
            changed_decision = evaluate_windows_candidate(changed, self.policy)
            with self.assertRaisesRegex(WindowsEvidenceError, "内容不同"):
                freeze_windows_compatibility(changed, changed_decision, path)

    def test_cli_can_evaluate_and_freeze(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "evidence.json"
            frozen = root / "frozen.json"
            source.write_text(
                json.dumps(pure_go_evidence(), ensure_ascii=False), encoding="utf-8"
            )
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                code = main(["--evidence", str(source), "--freeze", str(frozen)])
            payload = json.loads(output.getvalue())
            self.assertEqual(0, code)
            self.assertTrue(payload["ok"])
            self.assertTrue(frozen.is_file())


if __name__ == "__main__":
    unittest.main()
