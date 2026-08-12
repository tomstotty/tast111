from __future__ import annotations

import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path


sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import factory  # noqa: E402


SESSION_ID = "019ff410-fb7f-7830-8742-562873ea0081"


class SessionRolloutCaptureTests(unittest.TestCase):
    def make_files(self, root: Path, *, session_id: str = SESSION_ID) -> tuple[Path, Path, bytes]:
        run_dir = root / "run-001"
        run_dir.mkdir()
        codex_home = root / "codex-home"
        session_dir = codex_home / "sessions" / "2026" / "08" / "12"
        session_dir.mkdir(parents=True)
        rollout = session_dir / f"rollout-2026-08-12T00-00-00-{session_id}.jsonl"
        prompt = "请修复当前项目中稳定复现的版本递增溢出问题。"
        records = [
            {
                "timestamp": "2026-08-12T00:00:00Z",
                "type": "session_meta",
                "payload": {"session_id": session_id, "id": session_id},
            },
            {
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "developer",
                    "content": [{"type": "input_text", "text": "project instructions"}],
                },
            },
            {
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": "<environment_context />"}],
                },
            },
            {"type": "event_msg", "payload": {"type": "task_started"}},
            {
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": prompt}],
                },
            },
            {"type": "event_msg", "payload": {"type": "user_message", "message": prompt}},
            {"type": "event_msg", "payload": {"type": "task_complete"}},
        ]
        content = (
            "".join(
                json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"
                for record in records
            ).encode("utf-8")
        )
        rollout.write_bytes(content)
        (run_dir / "agent-prompt.txt").write_text(prompt + "\n", encoding="utf-8")
        events = run_dir / factory.TASK_STDOUT_EVENTS_NAME
        events.write_text(
            json.dumps({"type": "thread.started", "thread_id": session_id}) + "\n",
            encoding="utf-8",
        )
        return run_dir, codex_home, content

    def test_binds_unique_rollout_byte_for_byte_and_hashes(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            run_dir, codex_home, content = self.make_files(Path(temporary))
            binding = factory.bind_unique_session_rollout(
                run_dir, codex_home, run_dir / factory.TASK_STDOUT_EVENTS_NAME
            )
            self.assertEqual(content, (run_dir / "trajectory.jsonl").read_bytes())
            self.assertEqual(hashlib.sha256(content).hexdigest(), binding["trajectory_sha256"])
            self.assertEqual(SESSION_ID, binding["session_id"])
            self.assertEqual(1, binding["rollout_one_shot"]["user_message_count"])
            self.assertEqual(2, binding["rollout_one_shot"]["response_user_item_count"])
            self.assertTrue(binding["rollout_one_shot"]["prompt_matches"])
            self.assertEqual(binding, factory.verify_session_rollout_binding(run_dir))

    def test_rejects_second_real_user_message_but_not_injected_user_context(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            run_dir, codex_home, _content = self.make_files(Path(temporary))
            rollout = next((codex_home / "sessions").rglob("rollout-*.jsonl"))
            with rollout.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps({
                    "type": "event_msg",
                    "payload": {"type": "user_message", "message": "第二条提示"},
                }, ensure_ascii=False) + "\n")
            with self.assertRaisesRegex(factory.FactoryError, "恰好包含一条真实 user_message"):
                factory.bind_unique_session_rollout(
                    run_dir, codex_home, run_dir / factory.TASK_STDOUT_EVENTS_NAME
                )

    def test_rejects_multiple_rollouts(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            run_dir, codex_home, _content = self.make_files(Path(temporary))
            extra = next((codex_home / "sessions").rglob("rollout-*.jsonl")).with_name(
                f"rollout-extra-{SESSION_ID}.jsonl"
            )
            extra.write_text("{}\n", encoding="utf-8")
            with self.assertRaises(factory.FactoryError):
                factory.bind_unique_session_rollout(
                    run_dir, codex_home, run_dir / factory.TASK_STDOUT_EVENTS_NAME
                )

    def test_rejects_session_id_mismatch_with_stdout(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            run_dir, codex_home, _content = self.make_files(Path(temporary))
            (run_dir / factory.TASK_STDOUT_EVENTS_NAME).write_text(
                json.dumps(
                    {
                        "type": "thread.started",
                        "thread_id": "019ff410-fb7f-7830-8742-562873ea0082",
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            with self.assertRaises(factory.FactoryError):
                factory.bind_unique_session_rollout(
                    run_dir, codex_home, run_dir / factory.TASK_STDOUT_EVENTS_NAME
                )

    def test_rejects_rollout_filename_id_mismatch(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            run_dir, codex_home, _content = self.make_files(Path(temporary))
            rollout = next((codex_home / "sessions").rglob("rollout-*.jsonl"))
            rollout.rename(rollout.with_name("rollout-wrong-id.jsonl"))
            with self.assertRaises(factory.FactoryError):
                factory.bind_unique_session_rollout(
                    run_dir, codex_home, run_dir / factory.TASK_STDOUT_EVENTS_NAME
                )


if __name__ == "__main__":
    unittest.main()
