from __future__ import annotations

import contextlib
import io
import sys
import unittest
from pathlib import Path
from unittest import mock


sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import factory  # noqa: E402


FROZEN_PROMPT = "请排查当前项目中的功能异常并完成修复。"


def valid_task_command() -> list[str]:
    """Return the fixed one-shot Task Agent command shape without executing it."""
    return [
        "codex",
        "exec",
        "--ignore-user-config",
        "--ignore-rules",
        "--json",
        "--color",
        "never",
        "--skip-git-repo-check",
        "--output-last-message",
        "/tmp/final.txt",
        FROZEN_PROMPT,
    ]


class OneShotTaskCommandTests(unittest.TestCase):
    def assert_command_rejected(self, command: list[str]) -> None:
        with self.assertRaises(factory.FactoryError):
            factory.validate_one_shot_task_command(command, FROZEN_PROMPT)

    def test_accepts_fixed_persistent_exec_shape(self) -> None:
        command = valid_task_command()
        self.assertIs(
            factory.validate_one_shot_task_command(command, FROZEN_PROMPT),
            command,
        )

    def test_rejects_all_resume_and_continue_spellings(self) -> None:
        for forbidden in ("resume", "--resume", "continue", "--continue"):
            with self.subTest(forbidden=forbidden):
                command = valid_task_command()
                command.insert(-1, forbidden)
                self.assert_command_rejected(command)

    def test_rejects_prompt_appearing_twice(self) -> None:
        command = valid_task_command()
        command.insert(-1, FROZEN_PROMPT)
        self.assert_command_rejected(command)

    def test_rejects_when_frozen_prompt_is_not_last(self) -> None:
        command = valid_task_command()
        command.append("额外内容")
        self.assert_command_rejected(command)

    def test_rejects_ephemeral_flag(self) -> None:
        command = valid_task_command()
        command.insert(command.index("--ignore-user-config"), "--ephemeral")
        self.assert_command_rejected(command)

    def test_rejects_output_schema(self) -> None:
        command = valid_task_command()
        command[-1:-1] = ["--output-schema", "/tmp/schema.json"]
        self.assert_command_rejected(command)


class OneShotTaskPolicyTests(unittest.TestCase):
    REQUIRED_POLICY = {
        "max_model_invocations_per_run": 1,
        "max_user_prompts_per_session": 1,
        "allow_session_retry": False,
        "fresh_run_after_rejected_gate": "controller_explicit_only",
        "failure_mode": "complete_gate_then_controller_may_create_fresh_run",
    }

    def require_policy(self, policy: object) -> dict:
        with mock.patch.object(factory, "load_defaults", return_value={"task_agent_policy": policy}):
            return factory.require_one_shot_task_agent_policy()

    def test_exact_policy_is_accepted(self) -> None:
        policy = dict(self.REQUIRED_POLICY)
        result = self.require_policy(policy)
        self.assertEqual(self.REQUIRED_POLICY, result)
        self.assertIsNot(policy, result)

    def test_every_individual_policy_field_drift_is_rejected(self) -> None:
        replacements = {
            "max_model_invocations_per_run": 2,
            "max_user_prompts_per_session": 2,
            "allow_session_retry": True,
            "fresh_run_after_rejected_gate": "automatic",
            "failure_mode": "retry_same_session",
        }
        for field, replacement in replacements.items():
            with self.subTest(field=field):
                policy = dict(self.REQUIRED_POLICY)
                policy[field] = replacement
                with self.assertRaises(factory.FactoryError):
                    self.require_policy(policy)

    def test_multiple_policy_fields_drifting_are_rejected(self) -> None:
        policy = dict(self.REQUIRED_POLICY)
        policy.update(
            {
                "max_model_invocations_per_run": 3,
                "max_user_prompts_per_session": 2,
                "allow_session_retry": True,
            }
        )
        with self.assertRaises(factory.FactoryError):
            self.require_policy(policy)

    def test_extra_policy_field_is_rejected(self) -> None:
        policy = dict(self.REQUIRED_POLICY)
        policy["append_prompt"] = True
        with self.assertRaises(factory.FactoryError):
            self.require_policy(policy)


class OneShotArchitectureTests(unittest.TestCase):
    def test_factory_source_contains_no_retry_or_prompt_addendum_helpers(self) -> None:
        source = (factory.ROOT / "factory.py").read_text(encoding="utf-8")
        for forbidden in (
            "retry_prompt_addendum",
            "prompt_addendum",
            "pipeline_with_retry_policy",
            "run_retry_advisor",
            "execute_retry_agent",
        ):
            with self.subTest(forbidden=forbidden):
                self.assertNotIn(forbidden, source)

    def test_task_agent_execute_parser_rejects_extra_positional_prompt(self) -> None:
        parser = factory.build_parser()
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as raised:
                parser.parse_args(["task-agent-execute", "manifest.json", "追加提示"])
        self.assertEqual(2, raised.exception.code)

    def test_task_agent_execute_parser_rejects_resume_and_continue_flags(self) -> None:
        parser = factory.build_parser()
        for forbidden in ("--resume", "--continue"):
            with self.subTest(forbidden=forbidden):
                with contextlib.redirect_stderr(io.StringIO()):
                    with self.assertRaises(SystemExit) as raised:
                        parser.parse_args(["task-agent-execute", "manifest.json", forbidden])
                self.assertEqual(2, raised.exception.code)


if __name__ == "__main__":
    unittest.main()
