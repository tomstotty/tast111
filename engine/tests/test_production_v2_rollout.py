from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from production_v2.rollout import RolloutError, attest_raw_rollout


SESSION = "11111111-2222-3333-4444-555555555555"
TURN = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
PROMPT = "修复边界输入会返回错误结果的问题，并保持现有合法输入行为。"


def line(record: dict[str, object]) -> str:
    return json.dumps(record, ensure_ascii=False) + "\n"


def fixture(*, turns: int = 1, prompt: str = PROMPT) -> bytes:
    records: list[dict[str, object]] = [
        {"type": "session_meta", "payload": {"id": SESSION, "session_id": SESSION}},
    ]
    for index in range(turns):
        turn = TURN if index == 0 else TURN + "-second"
        records.extend([
            {"type": "event_msg", "payload": {"type": "task_started", "turn_id": turn}},
            {"type": "event_msg", "payload": {"type": "user_message", "message": prompt}},
            {"type": "response_item", "payload": {
                "type": "function_call", "name": "exec_command", "call_id": f"read-{index}",
                "arguments": json.dumps({"cmd": "rg -n boundary ."}),
            }},
            {"type": "response_item", "payload": {
                "type": "function_call_output", "call_id": f"read-{index}",
                "output": "Process exited with code 0\nOutput:\nmain.go:1",
            }},
            {"type": "response_item", "payload": {
                "type": "function_call", "name": "apply_patch", "call_id": f"patch-{index}",
                "arguments": json.dumps({"patch": "*** Begin Patch\n*** Update File: main.go\n*** End Patch"}),
            }},
            {"type": "response_item", "payload": {
                "type": "function_call_output", "call_id": f"patch-{index}",
                "output": "Exit code: 0\nSuccess",
            }},
            {"type": "response_item", "payload": {
                "type": "function_call", "name": "exec_command", "call_id": f"test-{index}",
                "arguments": json.dumps({"cmd": "go test -race ./... -count=2"}),
            }},
            {"type": "response_item", "payload": {
                "type": "function_call_output", "call_id": f"test-{index}",
                "output": "Process exited with code 0\nOutput:\nok example",
            }},
            {"type": "event_msg", "payload": {"type": "agent_message", "message": "修复完成，测试通过。"}},
            {"type": "event_msg", "payload": {"type": "task_complete", "turn_id": turn}},
        ])
    return "".join(line(item) for item in records).encode("utf-8")


def shell_patch_fixture() -> bytes:
    content = fixture()
    records = [json.loads(item) for item in content.decode("utf-8").splitlines()]
    for record in records:
        payload = record.get("payload", {})
        if payload.get("type") == "function_call" and payload.get("name") == "apply_patch":
            payload["name"] = "exec_command"
            payload["arguments"] = json.dumps({
                "cmd": "apply_patch <<'PATCH'\n*** Begin Patch\n*** Update File: main.go\n*** End Patch\nPATCH"
            })
    return "".join(line(item) for item in records).encode("utf-8")


class RawRolloutTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.path = Path(self.temporary.name) / "trajectory.jsonl"

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def audit(self, **overrides: object) -> dict[str, object]:
        arguments = {
            "task_type": "bugfix",
            "expected_prompt": PROMPT,
            "expected_session_id": SESSION,
            "changed_paths": ["main.go"],
            "protected_paths": ["hidden_test.go"],
        }
        arguments.update(overrides)
        return attest_raw_rollout(self.path, **arguments)  # type: ignore[arg-type]

    def test_raw_one_turn_is_bound_and_only_neutral_facts_are_derived(self) -> None:
        content = fixture()
        self.path.write_bytes(content)
        result = self.audit()
        self.assertTrue(result["raw_preserved"])
        self.assertEqual(SESSION, result["session_id"])
        self.assertEqual(TURN, result["turn_id"])
        self.assertEqual(len(content), result["trajectory_bytes"])
        facts = result["facts"]
        self.assertEqual(1, facts["counts"]["successful_go_tests"])  # type: ignore[index]
        self.assertNotIn("hard_pass", facts)  # type: ignore[operator]
        self.assertNotIn("findings", facts)  # type: ignore[operator]

    def test_shell_wrapped_apply_patch_is_recorded_as_a_fact(self) -> None:
        self.path.write_bytes(shell_patch_fixture())
        result = self.audit()
        self.assertEqual(1, result["facts"]["counts"]["changes"])  # type: ignore[index]

    def test_missing_final_is_left_for_controller_judgment(self) -> None:
        records = [json.loads(item) for item in fixture().decode("utf-8").splitlines()]
        records = [
            item for item in records
            if not (
                item.get("type") == "event_msg"
                and item.get("payload", {}).get("type") == "agent_message"
            )
        ]
        self.path.write_bytes("".join(line(item) for item in records).encode("utf-8"))
        result = self.audit()
        self.assertEqual(0, result["facts"]["counts"]["nonempty_finals"])  # type: ignore[index]

    def test_multiple_turns_are_rejected(self) -> None:
        self.path.write_bytes(fixture(turns=2))
        with self.assertRaisesRegex(RolloutError, "一轮完整任务"):
            self.audit()

    def test_prompt_and_session_must_match(self) -> None:
        self.path.write_bytes(fixture())
        with self.assertRaisesRegex(RolloutError, "冻结题面"):
            self.audit(expected_prompt="另一题面")
        with self.assertRaisesRegex(RolloutError, "session_id"):
            self.audit(expected_session_id="different")

    def test_hidden_test_change_is_recorded_but_not_judged(self) -> None:
        self.path.write_bytes(fixture())
        result = self.audit(changed_paths=["main.go", "hidden_test.go"])
        self.assertEqual(["hidden_test.go", "main.go"], result["candidate_changed_paths"])
        self.assertNotIn("decision", result)

    def test_upstream_commit_identity_is_a_fact_for_controller_review(self) -> None:
        sha = "a" * 40
        self.path.write_bytes(fixture() + line({"note": sha}).encode("utf-8"))
        result = self.audit(reference_commit_shas=[sha])
        self.assertEqual([sha], result["reference_commit_occurrences"])


if __name__ == "__main__":
    unittest.main()
