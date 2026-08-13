from __future__ import annotations

import hashlib
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from production_v2.delivery import (
    WORKBOOK_NAME,
    DeliveryError,
    export_delivery,
    verify_result_from_evidence,
)


def sha256(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def canonical_sha(value: object) -> str:
    return sha256(
        json.dumps(
            value,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    )


class DeliveryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.instance = Path(self.temporary.name) / "instance-01"
        for name in ("delivery", "state", "work", "config"):
            (self.instance / name).mkdir(parents=True, exist_ok=True)
        self.template = self.instance / "config" / "delivery-template.xlsx"
        self.template.write_bytes(b"xlsx-template-bytes")
        self.trajectory = self.instance / "work" / "trajectory.jsonl"
        self.trajectory.write_bytes(
            b'{"type":"session_meta","payload":{"id":"019ff000-0000-7000-8000-000000000001"}}\r\n'
            b'{"type":"event_msg","payload":{"type":"task_complete"}}\n'
        )
        self.dockerfile = self.instance / "work" / "Dockerfile"
        self.dockerfile.write_text(
            "FROM golang:1.25\nWORKDIR /workspace\nCOPY . .\nRUN go mod download\n"
            "CMD [\"sh\", \"-lc\", \"go test ./... -count=2\"]\n",
            encoding="utf-8",
        )
        self.cwd = r"C:\work\sample"
        self.target = "go test . -race -count=2 -run '^TestReadError$'"
        self.regression = "go test ./... -race -count=2"
        self.before_stdout = self.instance / "work" / "before.stdout"
        self.target_stdout = self.instance / "work" / "target.stdout"
        self.regression_stdout = self.instance / "work" / "regression.stdout"
        self.before_stdout.write_text(
            json.dumps(
                {
                    "Action": "output",
                    "Output": "--- FAIL: TestReadError (0.00s)\nFAIL\n",
                }
            )
            + "\n",
            encoding="utf-8",
        )
        self.target_stdout.write_text(
            json.dumps(
                {"Action": "output", "Output": "ok example/sample 0.01s\n"}
            )
            + "\n",
            encoding="utf-8",
        )
        self.regression_stdout.write_text(
            "ok example/sample 0.02s\nok example/sample/sub 0.01s\n",
            encoding="utf-8",
        )
        self.evidence = {
            "schema_version": 1,
            "before": [self.execution("target", self.target, 1, self.before_stdout)],
            "after": [
                self.execution("target", self.target, 0, self.target_stdout),
                self.execution("regression", self.regression, 0, self.regression_stdout),
            ],
        }
        self.verify_result, _ = verify_result_from_evidence(
            self.evidence, instance_root=self.instance
        )
        self.row = self.valid_row()
        self.row_path = self.instance / "work" / "row.json"
        self.evidence_path = self.instance / "work" / "evidence.json"
        self.write_inputs()

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def execution(
        self, label: str, command: str, returncode: int, stdout: Path
    ) -> dict[str, object]:
        content = stdout.read_bytes()
        return {
            "label": label,
            "cwd": self.cwd,
            "command": command,
            "returncode": returncode,
            "timed_out": False,
            "repeat_requested": 2,
            "repeat_actual": 2,
            "stdout_path": str(stdout.resolve()),
            "stdout_sha256": sha256(content),
        }

    def valid_row(self, **overrides: str) -> dict[str, str]:
        row = {
            "Sample_id": "bugfix_sample_001",
            "Bug_id": "0123abcd",
            "session_id": "019ff000-0000-7000-8000-000000000001",
            "Task_type": "bugfix",
            "Bug_category": "error",
            "repo + setup": (
                "https://github.com/example/sample/commit/0123abcd0123abcd0123abcd0123abcd0123abcd; "
                "attachment=bugfix_sample_001_Dockerfile; "
                "docker build -t bugfix_sample_001 .; docker run --rm bugfix_sample_001"
            ),
            "唯一性判断": "base commit and repository are unique",
            "go_version": "go1.25.1 windows/amd64",
            "repro_determinism": "deterministic",
            "user_query": "输入读取失败时应保留底层错误，并且不得返回部分结果。",
            "trajectory": "bugfix_sample_001_run-001_trajectory.jsonl",
            "verify_cmds": (
                f"cwd={self.cwd}\n"
                f"target: {self.target}\n"
                f"regression: {self.regression}\n"
                "docker build -t bugfix_sample_001 .\n"
                "docker run --rm bugfix_sample_001"
            ),
            "gold_root_cause": "reader.go 的 ReadAll 吞掉了迭代器返回的错误，导致失败输入被当作完整结果。",
            "gold_patch": "https://github.com/example/sample/commit/" + "a" * 40,
            "success_criteria": "目标用例和全量回归均通过",
            "verify_result": self.verify_result,
            "harness": "codex-cli 1.2.3",
            "generator_model": "model_hub/glm-52-coding",
        }
        row.update(overrides)
        return row

    def write_inputs(self) -> None:
        self.row_path.write_text(
            json.dumps(self.row, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        self.evidence_path.write_text(
            json.dumps(self.evidence, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

    def builder_result(
        self, args: list[str], **_kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        template = Path(args[args.index("--template") + 1])
        row_path = Path(args[args.index("--row") + 1])
        output = Path(args[args.index("--output") + 1])
        row = json.loads(row_path.read_text(encoding="utf-8"))
        input_bytes = template.read_bytes()
        idempotent = input_bytes.endswith(b"\nv2-appended-row")
        output.write_bytes(input_bytes if idempotent else input_bytes + b"\nv2-appended-row")
        result = {
            "ok": True,
            "idempotent": idempotent,
            "input_sha256": sha256(template.read_bytes()),
            "output_sha256": sha256(output.read_bytes()),
            "row_sha256": canonical_sha(row),
            "sheet": "Goleta 生产数据",
            "row_number": 2,
            "table_count": 0,
        }
        return subprocess.CompletedProcess(args, 0, json.dumps(result), "")

    def call_export(self) -> dict[str, object]:
        return export_delivery(
            instance_root=self.instance,
            row_json=self.row_path,
            evidence_json=self.evidence_path,
            trajectory_source=self.trajectory,
            dockerfile_source=self.dockerfile,
            template_path=self.template,
            run_id="run-001",
        )

    def test_verify_result_is_derived_from_real_stdout(self) -> None:
        self.assertEqual(
            "Before:\n--- FAIL: TestReadError (0.00s)\nFAIL\n"
            "After:\nok example/sample 0.01s\n"
            "ok example/sample 0.02s\nok example/sample/sub 0.01s",
            self.verify_result,
        )

    def test_export_copies_raw_session_bytes_and_writes_one_bound_receipt(self) -> None:
        with mock.patch(
            "production_v2.delivery.subprocess.run", side_effect=self.builder_result
        ) as run:
            receipt = self.call_export()

        self.assertEqual(1, run.call_count)
        formal_trajectory = self.instance / "delivery" / self.row["trajectory"]
        formal_dockerfile = self.instance / "delivery" / "bugfix_sample_001_Dockerfile"
        self.assertEqual(self.trajectory.read_bytes(), formal_trajectory.read_bytes())
        self.assertEqual(self.dockerfile.read_bytes(), formal_dockerfile.read_bytes())
        self.assertTrue((self.instance / "delivery" / WORKBOOK_NAME).is_file())
        receipt_path = Path(str(receipt["receipt_path"]))
        self.assertTrue(receipt_path.is_file())
        receipts = list((self.instance / "state" / "delivery-receipts").rglob("*.json"))
        self.assertEqual(1, len(receipts))
        self.assertTrue(receipt_path.samefile(receipts[0]))
        self.assertEqual(sha256(self.trajectory.read_bytes()), receipt["trajectory_sha256"])
        self.assertEqual(canonical_sha(self.row), receipt["row_sha256"])
        self.assertEqual(sha256(self.template.read_bytes()), receipt["template_sha256"])
        self.assertFalse(receipt["idempotent"])
        self.assertFalse(any(path.name.startswith(".staging-") for path in (self.instance / "delivery").iterdir()))
        self.assertEqual(
            sorted((self.instance / "delivery").iterdir()),
            sorted(
                [
                    self.instance / "delivery" / WORKBOOK_NAME,
                    formal_trajectory,
                    formal_dockerfile,
                ]
            ),
        )

    def test_exact_same_hash_is_idempotent_after_workbook_revalidation(self) -> None:
        with mock.patch(
            "production_v2.delivery.subprocess.run", side_effect=self.builder_result
        ) as run:
            first = self.call_export()
            second = self.call_export()
        self.assertEqual(2, run.call_count)
        self.assertFalse(first["idempotent"])
        self.assertTrue(second["idempotent"])
        self.assertEqual(first["row_sha256"], second["row_sha256"])
        self.assertEqual(first["trajectory_sha256"], second["trajectory_sha256"])

    def test_builder_failure_leaves_formal_delivery_unchanged(self) -> None:
        formal = self.instance / "delivery" / WORKBOOK_NAME
        formal.write_bytes(b"existing-workbook")
        failure = subprocess.CompletedProcess([], 1, "", "fixture failure")
        with mock.patch("production_v2.delivery.subprocess.run", return_value=failure):
            with self.assertRaisesRegex(DeliveryError, "fixture failure"):
                self.call_export()
        self.assertEqual(b"existing-workbook", formal.read_bytes())
        self.assertFalse((self.instance / "delivery" / self.row["trajectory"]).exists())
        self.assertFalse((self.instance / "state" / "delivery-receipts" / self.row["Sample_id"] / "run-001" / "delivery-receipt.json").exists())

    def test_receipt_failure_rolls_back_workbook_and_trajectory(self) -> None:
        formal = self.instance / "delivery" / WORKBOOK_NAME
        formal.write_bytes(b"existing-workbook")
        with (
            mock.patch(
                "production_v2.delivery.subprocess.run", side_effect=self.builder_result
            ),
            mock.patch(
                "production_v2.delivery._write_json_exclusive",
                side_effect=DeliveryError("receipt failure"),
            ),
        ):
            with self.assertRaisesRegex(DeliveryError, "receipt failure"):
                self.call_export()
        self.assertEqual(b"existing-workbook", formal.read_bytes())
        self.assertFalse((self.instance / "delivery" / self.row["trajectory"]).exists())

    def test_rejects_fabricated_result_and_non_two_count(self) -> None:
        for overrides, pattern in [
            ({"verify_result": "Before: fail\nAfter: pass"}, "stdout"),
            (
                {
                    "verify_cmds": (
                        f"cwd={self.cwd}\n"
                        "target: go test . -race -count=20 -run '^TestReadError$'\n"
                        f"regression: {self.regression}"
                    )
                },
                "-count=2",
            ),
        ]:
            with self.subTest(overrides=overrides):
                self.row = self.valid_row(**overrides)
                self.write_inputs()
                with self.assertRaisesRegex(DeliveryError, pattern):
                    self.call_export()
                self.assertEqual([], list((self.instance / "delivery").iterdir()))

    def test_rejects_inexact_fields_and_flow_narrative(self) -> None:
        bad_rows = [
            {**self.valid_row(), "unexpected": "value"},
            self.valid_row(user_query="Use an AI Agent automation harness for this change."),
        ]
        for bad in bad_rows:
            with self.subTest(keys=tuple(bad)):
                self.row = bad
                self.write_inputs()
                with self.assertRaises(DeliveryError):
                    self.call_export()
                self.assertEqual([], list((self.instance / "delivery").iterdir()))

    def test_evidence_paths_cannot_escape_instance(self) -> None:
        outside = Path(self.temporary.name) / "outside.stdout"
        outside.write_text("FAIL\n", encoding="utf-8")
        self.evidence["before"][0]["stdout_path"] = str(outside)
        self.evidence["before"][0]["stdout_sha256"] = sha256(outside.read_bytes())
        self.write_inputs()
        with self.assertRaisesRegex(DeliveryError, "当前实例目录"):
            self.call_export()


if __name__ == "__main__":
    unittest.main()
