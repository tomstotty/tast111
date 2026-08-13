from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from production_v2.assignment import AssignmentError, load_assignment


def assignment() -> dict[str, object]:
    repository = "https://github.com/example/sample"
    base = "1" * 40
    fix = "2" * 40
    return {
        "schema_version": 1,
        "controller": "instance-01",
        "catalog_sha256": "3" * 64,
        "task_count": 1,
        "repositories": [repository],
        "tasks": [{
            "task_id": "go-task-0001",
            "sequence": 1,
            "status": "assigned",
            "repository": repository,
            "base_commit": base,
            "fix_commit": fix,
            "parent_count": 1,
            "assigned_controller": "instance-01",
            "task_type": "bugfix",
            "bug_category": "error",
            "repeat": 2,
            "title": "边界解析错误",
            "evidence": {
                "windows_compatibility": {
                    "eligible": True,
                    "evidence_sha256": "4" * 64,
                },
                "authoring_policy": {
                    "schema_version": 1,
                    "kind": "windows_offline_authoring_decision",
                    "target_os": "windows",
                    "decision": "accepted",
                    "eligible": True,
                    "candidate": {
                        "repository": repository,
                        "base_commit": base,
                        "fix_commit": fix,
                    },
                    "license_spdx": "MIT",
                    "license_evidence_sha256": "7" * 64,
                    "finding_codes": [],
                    "policy_sha256": "8" * 64,
                },
                "source_attestation": {"test_delta_sha256": "6" * 64},
                "task_definition": {
                    "sample_id": "bugfix_sample_001",
                    "prompt": "当前解析接口在处理一个超过合法范围的边界输入时仍然返回成功，随后得到的值已经无法代表原始输入。请让这个输入明确返回既有错误类型，同时保持范围内数据、空值、大小写变体以及原本非法形式的行为不变。调用过程中不能改写传入数据，也不能依赖某个固定示例做特殊判断；相同输入的多次调用应保持稳定，并继续兼容现有公开接口、返回类型和普通使用方式。十进制与二进制单位、带或不带单位后缀、数值与后缀之间的可选空白，以及接近上下界但仍合法的值都应沿用既有换算语义。其他格式化入口和不相关类型不属于这次行为变化，不能为了处理边界而扩大修改范围。",
                    "gold_root_cause": "parser.go 的 ParseValue 在边界换算后直接窄化结果，缺少范围检查，因此溢出输入被当成成功值返回。",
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
        }],
    }


class AssignmentTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.path = Path(self.temporary.name) / "assigned.json"

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def write(self, value: dict[str, object]) -> str:
        self.path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
        return hashlib.sha256(self.path.read_bytes()).hexdigest()

    def test_complete_assignment_is_bound_and_count_two(self) -> None:
        sha = self.write(assignment())
        loaded = load_assignment(
            self.path, expected_controller="instance-01", expected_sha256=sha
        )
        self.assertEqual(1, len(loaded.tasks))
        self.assertEqual("bugfix_sample_001", loaded.tasks[0].branch)
        self.assertEqual(2, len(loaded.tasks[0].verification.unique_commands))
        self.assertEqual("MIT", loaded.tasks[0].license_spdx)
        self.assertEqual("7" * 64, loaded.tasks[0].license_evidence_sha256)
        self.assertEqual("8" * 64, loaded.tasks[0].authoring_policy_sha256)
        self.assertEqual(("parser_test.go",), loaded.tasks[0].public_reproduction_test_paths)
        self.assertEqual("6" * 64, loaded.tasks[0].reproduction_test_delta_sha256)

    def test_public_reproduction_field_names_are_accepted(self) -> None:
        value = assignment()
        evidence = value["tasks"][0]["evidence"]  # type: ignore[index]
        source = evidence["source_attestation"]
        source["reproduction_test_delta_sha256"] = source.pop("test_delta_sha256")
        definition = evidence["task_definition"]
        definition["public_reproduction_test_paths"] = definition.pop(
            "expected_hidden_test_paths"
        )
        sha = self.write(value)
        loaded = load_assignment(
            self.path, expected_controller="instance-01", expected_sha256=sha
        )
        self.assertEqual(("parser_test.go",), loaded.tasks[0].public_reproduction_test_paths)

    def test_prompt_must_not_leak_internal_controls(self) -> None:
        value = assignment()
        value["tasks"][0]["evidence"]["task_definition"]["prompt"] += " 请运行 go test。"  # type: ignore[index]
        self.write(value)
        with self.assertRaisesRegex(AssignmentError, "题面泄露"):
            load_assignment(self.path, expected_controller="instance-01")

    def test_commands_and_assignment_sha_are_strict(self) -> None:
        value = assignment()
        value["tasks"][0]["evidence"]["task_definition"]["verification"]["target"] = [  # type: ignore[index]
            "go test . -count=1"
        ]
        self.write(value)
        with self.assertRaisesRegex(AssignmentError, "count=2"):
            load_assignment(self.path, expected_controller="instance-01")
        self.write(assignment())
        with self.assertRaisesRegex(AssignmentError, "SHA"):
            load_assignment(
                self.path, expected_controller="instance-01", expected_sha256="0" * 64
            )

    def test_cross_role_commit_reuse_is_rejected(self) -> None:
        value = assignment()
        second = json.loads(json.dumps(value["tasks"][0]))  # type: ignore[index]
        second["task_id"] = "go-task-0002"
        second["sequence"] = 2
        second["base_commit"] = "2" * 40
        second["fix_commit"] = "5" * 40
        second["evidence"]["task_definition"]["sample_id"] = "bugfix_sample_002"
        second["evidence"]["authoring_policy"]["candidate"]["base_commit"] = "2" * 40
        second["evidence"]["authoring_policy"]["candidate"]["fix_commit"] = "5" * 40
        value["tasks"].append(second)  # type: ignore[union-attr]
        value["task_count"] = 2
        self.write(value)
        with self.assertRaisesRegex(AssignmentError, "跨角色"):
            load_assignment(self.path, expected_controller="instance-01")

    def test_authoring_policy_evidence_must_stay_bound_to_candidate(self) -> None:
        value = assignment()
        value["tasks"][0]["evidence"]["authoring_policy"]["candidate"][  # type: ignore[index]
            "fix_commit"
        ] = "9" * 40
        self.write(value)
        with self.assertRaisesRegex(AssignmentError, "许可证或离线出题策略证据"):
            load_assignment(self.path, expected_controller="instance-01")


if __name__ == "__main__":
    unittest.main()
