from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from production_v2.solver import (
    APPLY_PATCH_PROBE_AFTER,
    APPLY_PATCH_PROBE_FILENAME,
    APPLY_PATCH_PROBE_PATCH,
    CLAIM_ARTIFACT,
    FIXED_CODEX_ARGUMENTS,
    REQUEST_ARTIFACT,
    RESULT_ARTIFACT,
    STDERR_ARTIFACT,
    STDOUT_ARTIFACT,
    TRAJECTORY_ARTIFACT,
    CodexLauncher,
    SolverError,
    WindowsCodexSolver,
    probe_apply_patch,
    resolve_codex_launcher,
)


SESSION_ID = "12345678-1234-1234-1234-123456789abc"
TURN_ID = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"


def jsonl(*records: dict[str, object]) -> bytes:
    return b"".join(
        (json.dumps(record, ensure_ascii=False) + "\n").encode("utf-8")
        for record in records
    )


def rollout_bytes(prompt: str) -> bytes:
    return jsonl(
        {
            "timestamp": "2026-01-01T00:00:00Z",
            "type": "session_meta",
            "payload": {"id": SESSION_ID, "session_id": SESSION_ID},
        },
        {
            "timestamp": "2026-01-01T00:00:01Z",
            "type": "event_msg",
            "payload": {"type": "task_started", "turn_id": TURN_ID},
        },
        {
            "timestamp": "2026-01-01T00:00:01Z",
            "type": "event_msg",
            "payload": {"type": "user_message", "message": prompt},
        },
        {
            "timestamp": "2026-01-01T00:00:02Z",
            "type": "event_msg",
            "payload": {"type": "task_complete", "turn_id": TURN_ID},
        },
    )


class WindowsCodexSolverTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        (self.workspace / "main.go").write_text("package sample\n", encoding="utf-8")
        subprocess.run(["git", "init", "-q", str(self.workspace)], check=True)
        subprocess.run(
            ["git", "-C", str(self.workspace), "config", "user.name", "Source Maintainer"],
            check=True,
        )
        subprocess.run(
            ["git", "-C", str(self.workspace), "config", "user.email", "maintainer@example.invalid"],
            check=True,
        )
        subprocess.run(["git", "-C", str(self.workspace), "add", "--all"], check=True)
        subprocess.run(
            ["git", "-C", str(self.workspace), "commit", "-q", "-m", "Baseline source"],
            check=True,
        )
        self.run_dir = self.root / "run"
        self.profile = self.root / "profile"
        self.codex_home = self.profile / ".codex"
        self.codex_home.mkdir(parents=True)
        (self.codex_home / "config.toml").write_text(
            "include_apps_instructions = false\n"
            "include_collaboration_mode_instructions = false\n"
            "[skills]\ninclude_instructions = false\n"
            "[skills.bundled]\nenabled = false\n"
            "[orchestrator.skills]\nenabled = false\n"
            "[orchestrator.mcp]\nenabled = false\n"
            '[model_providers.super_relay]\nname="OpenAI"\n',
            encoding="utf-8",
        )
        self.sessions = self.codex_home / "sessions"
        self.session_day = self.sessions / "2026" / "01" / "01"
        self.session_day.mkdir(parents=True)
        self.native_exe = self.root / "codex.exe"
        self.native_exe.write_bytes(b"MZ")
        self.launcher = CodexLauncher(
            "native-exe", (str(self.native_exe),), str(self.native_exe)
        )
        self.preflight_result = {
            "schema_version": 1,
            "status": "passed",
            "checked_at": "2026-01-01T00:00:00Z",
            "launcher_kind": "native-exe",
            "patch_sha256": "1" * 64,
            "before_sha256": "2" * 64,
            "after_sha256": "3" * 64,
            "returncode": 0,
        }
        self.probe_patcher = mock.patch(
            "production_v2.solver.probe_apply_patch",
            return_value=self.preflight_result,
        )
        self.probe_mock = self.probe_patcher.start()

    def tearDown(self) -> None:
        self.probe_patcher.stop()
        self.temporary.cleanup()

    def write_session(self, prompt: str) -> bytes:
        content = rollout_bytes(prompt)
        path = self.session_day / f"rollout-2026-01-01T00-00-00-{SESSION_ID}.jsonl"
        path.write_bytes(content)
        return content

    def solver(self) -> WindowsCodexSolver:
        return WindowsCodexSolver(
            codex_home=self.codex_home,
            launcher=self.launcher,
            sessions_root=self.sessions,
            environment={"PATH": str(self.root), "USERPROFILE": str(self.root / "profile")},
        )

    def test_valid_npm_install_is_preferred_over_visible_native_exe(self) -> None:
        npm = self.root / "npm"
        npm.mkdir()
        native = npm / "codex.exe"
        shim = npm / "codex.cmd"
        native.write_bytes(b"MZ")
        shim.write_text("@echo off\n", encoding="utf-8")
        (npm / "node.exe").write_bytes(b"MZ")
        script = npm / "node_modules" / "@openai" / "codex" / "bin" / "codex.js"
        script.parent.mkdir(parents=True)
        script.write_text("", encoding="utf-8")

        def which(name: str, *, path: str) -> str | None:
            self.assertEqual("ignored", path)
            return str(native if name == "codex.exe" else shim)

        with mock.patch("production_v2.solver.shutil.which", side_effect=which):
            launcher = resolve_codex_launcher(path_env="ignored")
        self.assertEqual("npm-node", launcher.kind)
        self.assertEqual(
            (str((npm / "node.exe").resolve()), str(script.resolve())),
            launcher.argv_prefix,
        )

    def test_npm_cmd_is_replaced_by_direct_node_and_javascript_entry(self) -> None:
        npm = self.root / "npm"
        npm.mkdir()
        shim = npm / "codex.cmd"
        shim.write_text("@echo off\n", encoding="utf-8")
        node = npm / "node.exe"
        node.write_bytes(b"MZ")
        script = npm / "node_modules" / "@openai" / "codex" / "bin" / "codex.js"
        script.parent.mkdir(parents=True)
        script.write_text("", encoding="utf-8")

        def which(name: str, *, path: str) -> str | None:
            return None if name == "codex.exe" else str(shim)

        with mock.patch("production_v2.solver.shutil.which", side_effect=which):
            launcher = resolve_codex_launcher(path_env="ignored")
        self.assertEqual("npm-node", launcher.kind)
        self.assertEqual((str(node.resolve()), str(script.resolve())), launcher.argv_prefix)
        self.assertNotIn(str(shim), launcher.argv_prefix)

    def test_solver_removes_parent_codex_arg0_helper_from_path(self) -> None:
        stale = self.root / ".codex" / "tmp" / "arg0" / "codex-arg0broken"
        stable = self.root / "stable-bin"
        solver = WindowsCodexSolver(
            codex_home=self.codex_home,
            launcher=self.launcher,
            environment={
                "PATH": os.pathsep.join((str(stale), str(stable), str(stable))),
                "PATHEXT": ".EXE",
                "USERPROFILE": str(self.root / "profile"),
            },
        )
        self.assertEqual(str(stable), solver.environment["PATH"])
        self.assertEqual(".EXE;.BAT;.CMD", solver.environment["PATHEXT"])

    def test_incomplete_npm_install_falls_back_to_native_exe(self) -> None:
        npm = self.root / "npm"
        npm.mkdir()
        shim = npm / "codex.cmd"
        shim.write_text("@echo off\n", encoding="utf-8")
        native = npm / "codex.exe"
        native.write_bytes(b"MZ")

        def which(name: str, *, path: str) -> str | None:
            self.assertEqual("ignored", path)
            return str(shim if name == "codex.cmd" else native)

        with mock.patch("production_v2.solver.shutil.which", side_effect=which):
            launcher = resolve_codex_launcher(path_env="ignored")
        self.assertEqual("native-exe", launcher.kind)
        self.assertEqual((str(native.resolve()),), launcher.argv_prefix)

    def test_apply_patch_probe_uses_hidden_local_mode_and_verifies_exact_edit(self) -> None:
        observed: dict[str, object] = {}

        def invoke(
            argv: list[str],
            *,
            cwd: Path,
            environment: dict[str, str],
            timeout_seconds: int,
        ) -> subprocess.CompletedProcess[bytes]:
            observed.update(
                argv=argv,
                cwd=cwd,
                environment=environment,
                timeout_seconds=timeout_seconds,
            )
            (cwd / APPLY_PATCH_PROBE_FILENAME).write_bytes(APPLY_PATCH_PROBE_AFTER)
            return subprocess.CompletedProcess(argv, 0, b"Done!\n", b"")

        with mock.patch(
            "production_v2.solver._invoke_apply_patch_probe", side_effect=invoke
        ) as local_call:
            result = probe_apply_patch(
                self.launcher,
                environment={"PATH": str(self.root), "PATHEXT": ".EXE;.BAT;.CMD"},
            )

        self.assertEqual(1, local_call.call_count)
        self.assertEqual("passed", result["status"])
        self.assertEqual(0, result["returncode"])
        argv = observed["argv"]
        self.assertEqual(str(self.native_exe), argv[0])
        self.assertEqual("--codex-run-as-apply-patch", argv[1])
        self.assertEqual(APPLY_PATCH_PROBE_PATCH, argv[2])
        self.assertNotIn("exec", argv)
        self.assertNotIn("model_hub/glm-52-coding", argv)

    def test_apply_patch_probe_rejects_nonzero_or_missing_exact_edit(self) -> None:
        completed = subprocess.CompletedProcess(
            [], 9, b"", b"apply patch unavailable"
        )
        with mock.patch(
            "production_v2.solver._invoke_apply_patch_probe", return_value=completed
        ):
            with self.assertRaisesRegex(SolverError, "未完成精确修改"):
                probe_apply_patch(self.launcher, environment={"PATH": str(self.root)})

    def test_probe_failure_does_not_consume_claim_or_call_formal_codex(self) -> None:
        prompt_path = self.root / "prompt.txt"
        prompt_path.write_text("修复问题。", encoding="utf-8")
        self.probe_mock.side_effect = SolverError("apply_patch helper unavailable")
        with mock.patch("production_v2.solver._invoke_codex") as invoke:
            with self.assertRaisesRegex(SolverError, "helper unavailable"):
                self.solver().execute_once(
                    workspace=self.workspace,
                    prompt_path=prompt_path,
                    run_dir=self.run_dir,
                )
        invoke.assert_not_called()
        self.assertFalse((self.run_dir / CLAIM_ARTIFACT).exists())
        self.assertFalse((self.run_dir / REQUEST_ARTIFACT).exists())

    def test_model_catalog_is_validated_and_hash_rechecked_after_probe(self) -> None:
        catalog_path = self.root / "catalog.json"
        source_catalog = (
            Path(__file__).resolve().parents[1]
            / "config"
            / "codex-model-catalog.json"
        )
        catalog_path.write_bytes(source_catalog.read_bytes())
        prompt_path = self.root / "prompt.txt"
        prompt_path.write_text("修复问题。", encoding="utf-8")

        def change_catalog(*_args: object, **_kwargs: object) -> dict[str, object]:
            catalog_path.write_bytes(catalog_path.read_bytes() + b"\n")
            return self.preflight_result

        self.probe_mock.side_effect = change_catalog
        solver = WindowsCodexSolver(
            codex_home=self.codex_home,
            launcher=self.launcher,
            model_catalog_path=catalog_path,
            sessions_root=self.sessions,
            environment={"PATH": str(self.root), "USERPROFILE": str(self.root / "profile")},
        )
        with mock.patch("production_v2.solver._invoke_codex") as invoke:
            with self.assertRaisesRegex(SolverError, "model catalog 在探针期间发生变化"):
                solver.execute_once(
                    workspace=self.workspace,
                    prompt_path=prompt_path,
                    run_dir=self.run_dir,
                )
        invoke.assert_not_called()
        self.assertFalse((self.run_dir / CLAIM_ARTIFACT).exists())

    def test_invalid_model_catalog_is_rejected_before_probe_or_formal_call(self) -> None:
        bad_catalog = self.root / "bad-catalog.json"
        bad_catalog.write_text(
            json.dumps(
                {
                    "models": [
                        {
                            "slug": "model_hub/glm-52-coding",
                            "shell_type": "shell_command",
                            "apply_patch_tool_type": "shell",
                            "base_instructions": "Windows PowerShell apply_patch",
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )
        prompt_path = self.root / "prompt.txt"
        prompt_path.write_text("修复问题。", encoding="utf-8")
        solver = WindowsCodexSolver(
            codex_home=self.codex_home,
            launcher=self.launcher,
            model_catalog_path=bad_catalog,
            sessions_root=self.sessions,
            environment={"PATH": str(self.root), "USERPROFILE": str(self.root / "profile")},
        )
        self.probe_mock.reset_mock()
        with mock.patch("production_v2.solver._invoke_codex") as invoke:
            with self.assertRaisesRegex(SolverError, "apply_patch_tool_type"):
                solver.execute_once(
                    workspace=self.workspace,
                    prompt_path=prompt_path,
                    run_dir=self.run_dir,
                )
        self.probe_mock.assert_not_called()
        invoke.assert_not_called()

    def test_environment_normalizes_required_windows_pathext_entries(self) -> None:
        solver = WindowsCodexSolver(
            codex_home=self.codex_home,
            launcher=self.launcher,
            environment={
                "Path": str(self.root),
                "Pathext": ".com;.ps1;.exe",
                "UserProfile": str(self.root / "profile"),
            },
        )
        self.assertEqual(str(self.root), solver.environment["PATH"])
        self.assertEqual(
            [".COM", ".PS1", ".EXE", ".BAT", ".CMD"],
            solver.environment["PATHEXT"].split(";"),
        )

    def test_isolated_profile_overrides_all_inherited_user_locations(self) -> None:
        controller = self.root / "controller-profile"
        solver = WindowsCodexSolver(
            codex_home=self.codex_home,
            launcher=self.launcher,
            environment={
                "PATH": str(self.root),
                "USERPROFILE": str(controller),
                "HOME": str(controller),
                "APPDATA": str(controller / "AppData" / "Roaming"),
                "LOCALAPPDATA": str(controller / "AppData" / "Local"),
                "CODEX_HOME": str(controller / ".codex"),
                "GO_FACTORY_CONTROLLER_CODEX_HOME": str(controller / ".codex"),
            },
        )
        self.assertEqual(str(self.codex_home.resolve()), solver.environment["CODEX_HOME"])
        self.assertEqual(str(self.profile.resolve()), solver.environment["USERPROFILE"])
        self.assertEqual(str(self.profile.resolve()), solver.environment["HOME"])
        self.assertEqual(
            str((self.profile / "AppData" / "Roaming").resolve()),
            solver.environment["APPDATA"],
        )
        self.assertEqual(
            str((self.profile / "AppData" / "Local").resolve()),
            solver.environment["LOCALAPPDATA"],
        )
        self.assertNotIn(str(controller), "\n".join(solver.environment.values()))
        self.assertNotIn("GO_FACTORY_CONTROLLER_CODEX_HOME", solver.environment)

    def test_sessions_root_cannot_escape_isolated_codex_home(self) -> None:
        with self.assertRaisesRegex(SolverError, "sessions_root"):
            WindowsCodexSolver(
                codex_home=self.codex_home,
                launcher=self.launcher,
                sessions_root=self.root / "shared" / ".codex" / "sessions",
                environment={"PATH": str(self.root)},
            )

    def test_rollout_with_skills_instructions_fails_closed(self) -> None:
        prompt = "修复边界值。"
        prompt_path = self.root / "prompt.txt"
        prompt_path.write_text(prompt, encoding="utf-8")
        contaminated = rollout_bytes(prompt) + jsonl(
            {
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "developer",
                    "content": "<skills_instructions>leak</skills_instructions>",
                },
            }
        )
        path = self.session_day / f"rollout-2026-01-01T00-00-00-{SESSION_ID}.jsonl"
        path.write_bytes(contaminated)
        stdout = jsonl(
            {"type": "thread.started", "thread_id": SESSION_ID},
            {"type": "turn.started"},
            {"type": "turn.completed"},
        )
        completed = subprocess.CompletedProcess([], 0, stdout, b"")
        with mock.patch("production_v2.solver._invoke_codex", return_value=completed):
            result = self.solver().execute_once(
                workspace=self.workspace,
                prompt_path=prompt_path,
                run_dir=self.run_dir,
            )
        self.assertEqual("technical_failed", result["status"])
        self.assertTrue(any("Skills" in error for error in result["errors"]))
        self.assertFalse((self.run_dir / TRAJECTORY_ARTIFACT).exists())

    def test_one_native_invocation_uses_fixed_argv_and_copies_raw_session(self) -> None:
        prompt = '修复包含空格、"引号"、& | > % ! 和换行\n的解析问题。'
        prompt_path = self.root / "prompt.txt"
        # 用冻结字节写入，避免 Windows 文本层把 LF 改写为 CRLF。
        prompt_path.write_bytes(prompt.encode("utf-8"))
        expected_trajectory = self.write_session(prompt)
        stdout = jsonl(
            {"type": "thread.started", "thread_id": SESSION_ID},
            {"type": "turn.started"},
            {
                "type": "item.completed",
                "item": {"id": "0", "type": "agent_message", "text": "完成"},
            },
            {"type": "turn.completed"},
        )
        stderr = "警告原始字节\r\n".encode("utf-8")
        completed = subprocess.CompletedProcess(
            args=[], returncode=0, stdout=stdout, stderr=stderr
        )

        with mock.patch(
            "production_v2.solver._invoke_codex", return_value=completed
        ) as run:
            result = self.solver().execute_once(
                workspace=self.workspace,
                prompt_path=prompt_path,
                run_dir=self.run_dir,
            )

        self.assertEqual(1, run.call_count)
        argv = run.call_args.args[0]
        self.assertIsInstance(argv, list)
        self.assertEqual(str(self.native_exe), argv[0])
        fixed_end = 1 + len(FIXED_CODEX_ARGUMENTS)
        self.assertEqual(list(FIXED_CODEX_ARGUMENTS), argv[1:fixed_end])
        self.assertIn("--sandbox", argv[1:fixed_end])
        sandbox_index = argv.index("--sandbox")
        self.assertEqual("danger-full-access", argv[sandbox_index + 1])
        self.assertIn("--strict-config", argv[1:fixed_end])
        self.assertIn("--ignore-rules", argv[1:fixed_end])
        self.assertIn("skills.include_instructions=false", argv[1:fixed_end])
        self.assertIn("skills.bundled.enabled=false", argv[1:fixed_end])
        self.assertIn("orchestrator.skills.enabled=false", argv[1:fixed_end])
        self.assertIn("orchestrator.mcp.enabled=false", argv[1:fixed_end])
        for feature in (
            "plugins", "apps", "remote_plugin", "skill_search",
            "skill_mcp_dependency_install",
        ):
            index = argv.index(feature)
            self.assertEqual("--disable", argv[index - 1])
        self.assertEqual("--config", argv[fixed_end])
        self.assertTrue(argv[fixed_end + 1].startswith("model_catalog_json="))
        catalog_path = Path(json.loads(argv[fixed_end + 1].split("=", 1)[1]))
        catalog = json.loads(catalog_path.read_text(encoding="utf-8"))
        model = catalog["models"][0]
        self.assertEqual("model_hub/glm-52-coding", model["slug"])
        self.assertEqual("shell_command", model["shell_type"])
        self.assertEqual("freeform", model["apply_patch_tool_type"])
        self.assertEqual("codex-model-catalog.json", catalog_path.name)
        self.assertEqual(prompt, argv[-1])
        self.assertEqual(self.workspace.resolve(), run.call_args.kwargs["cwd"])
        self.assertNotIn("cmd.exe", " ".join(argv).lower())
        self.assertEqual("completed", result["status"])
        self.assertEqual(1, result["invocation_count"])
        self.assertEqual(0, result["retry_count"])
        self.assertEqual(
            "invocation-request-and-session-rollout",
            result["prompt_evidence"]["source"],
        )
        self.assertEqual(0, result["prompt_evidence"]["stdout_user_prompt_count"])
        self.assertEqual(1, result["prompt_evidence"]["rollout_user_prompt_count"])
        self.assertEqual(stdout, (self.run_dir / STDOUT_ARTIFACT).read_bytes())
        self.assertEqual(stderr, (self.run_dir / STDERR_ARTIFACT).read_bytes())
        self.assertEqual(
            expected_trajectory, (self.run_dir / TRAJECTORY_ARTIFACT).read_bytes()
        )
        self.assertTrue(result["artifacts"]["trajectory"]["copied_byte_for_byte"])
        request = json.loads((self.run_dir / REQUEST_ARTIFACT).read_text(encoding="utf-8"))
        self.assertEqual(1, request["prompt_argument_count"])
        self.assertEqual(prompt, request["argv"][-1])
        self.assertEqual(self.preflight_result, request["apply_patch_preflight"])
        self.assertEqual(
            request["model_catalog"]["config_argument_index"],
            len(request["argv"]) - 2,
        )
        self.assertEqual(64, len(request["model_catalog"]["source_sha256"]))
        self.assertFalse(request["shell"])
        self.assertEqual("closed", request["stdin"])
        self.assertEqual(str(self.codex_home.resolve()), request["profile_isolation"]["codex_home"])
        self.assertTrue(request["profile_isolation"]["skills_injection_forbidden"])
        self.assertTrue((self.run_dir / CLAIM_ARTIFACT).is_file())
        self.assertTrue((self.run_dir / RESULT_ARTIFACT).is_file())

    def test_explicit_stdout_prompt_must_still_be_unique_and_match(self) -> None:
        prompt = "修复边界值。"
        prompt_path = self.root / "prompt.txt"
        prompt_path.write_text(prompt, encoding="utf-8")
        self.write_session(prompt)
        stdout = jsonl(
            {"type": "thread.started", "thread_id": SESSION_ID},
            {"type": "turn.started"},
            {"type": "user_message", "message": prompt},
            {"type": "turn.completed"},
        )
        completed = subprocess.CompletedProcess(
            args=[], returncode=0, stdout=stdout, stderr=b""
        )
        with mock.patch("production_v2.solver._invoke_codex", return_value=completed):
            result = self.solver().execute_once(
                workspace=self.workspace, prompt_path=prompt_path, run_dir=self.run_dir
            )
        self.assertEqual("completed", result["status"])
        self.assertEqual("stdout-and-session-rollout", result["prompt_evidence"]["source"])
        self.assertEqual(1, result["prompt_evidence"]["stdout_user_prompt_count"])

    def test_nonzero_failure_saves_raw_streams_and_permanent_claim(self) -> None:
        prompt_path = self.root / "prompt.txt"
        prompt_path.write_text("修复问题。", encoding="utf-8")
        completed = subprocess.CompletedProcess(
            args=[], returncode=7, stdout=b"gateway failure\r\n", stderr=b"rate limited\r\n"
        )
        with mock.patch(
            "production_v2.solver._invoke_codex", return_value=completed
        ) as run:
            solver = self.solver()
            result = solver.execute_once(
                workspace=self.workspace, prompt_path=prompt_path, run_dir=self.run_dir
            )
            with self.assertRaisesRegex(SolverError, "禁止再次调用"):
                solver.execute_once(
                    workspace=self.workspace, prompt_path=prompt_path, run_dir=self.run_dir
                )

        self.assertEqual(1, run.call_count)
        self.assertEqual("technical_failed", result["status"])
        self.assertEqual(b"gateway failure\r\n", (self.run_dir / STDOUT_ARTIFACT).read_bytes())
        self.assertEqual(b"rate limited\r\n", (self.run_dir / STDERR_ARTIFACT).read_bytes())
        self.assertTrue((self.run_dir / CLAIM_ARTIFACT).is_file())
        saved = json.loads((self.run_dir / RESULT_ARTIFACT).read_text(encoding="utf-8"))
        self.assertEqual(7, saved["returncode"])
        self.assertEqual(1, saved["invocation_count"])

    def test_internal_workspace_metadata_is_rejected_before_invocation(self) -> None:
        (self.workspace / ".agents").mkdir()
        prompt_path = self.root / "prompt.txt"
        prompt_path.write_text("修复问题。", encoding="utf-8")
        with mock.patch("production_v2.solver._invoke_codex") as run:
            with self.assertRaisesRegex(SolverError, "禁止的内部"):
                self.solver().execute_once(
                    workspace=self.workspace,
                    prompt_path=prompt_path,
                    run_dir=self.run_dir,
                )
        run.assert_not_called()

    def test_sanitized_git_allows_model_to_use_git_diff(self) -> None:
        prompt = "修复问题。"
        prompt_path = self.root / "prompt.txt"
        prompt_path.write_text(prompt, encoding="utf-8")
        self.write_session(prompt)
        stdout = jsonl(
            {"type": "thread.started", "thread_id": SESSION_ID},
            {"type": "turn.started"},
            {"type": "turn.completed"},
        )

        def invoke(*_args: object, **_kwargs: object) -> subprocess.CompletedProcess[bytes]:
            (self.workspace / "main.go").write_text("package sample\n// changed\n", encoding="utf-8")
            diff = subprocess.run(
                ["git", "-C", str(self.workspace), "diff", "--", "main.go"],
                check=True,
                stdout=subprocess.PIPE,
                text=True,
            ).stdout
            self.assertIn("changed", diff)
            return subprocess.CompletedProcess([], 0, stdout, b"")

        with mock.patch("production_v2.solver._invoke_codex", side_effect=invoke):
            result = self.solver().execute_once(
                workspace=self.workspace, prompt_path=prompt_path, run_dir=self.run_dir
            )
        self.assertEqual("completed", result["status"])

    def test_remote_or_multiple_turns_are_rejected(self) -> None:
        subprocess.run(
            ["git", "-C", str(self.workspace), "remote", "add", "origin", "https://example.invalid/repo"],
            check=True,
        )
        prompt_path = self.root / "prompt.txt"
        prompt_path.write_text("修复问题。", encoding="utf-8")
        with mock.patch("production_v2.solver._invoke_codex") as invoke:
            with self.assertRaisesRegex(SolverError, "remote"):
                self.solver().execute_once(
                    workspace=self.workspace, prompt_path=prompt_path, run_dir=self.run_dir
                )
        invoke.assert_not_called()

        subprocess.run(
            ["git", "-C", str(self.workspace), "remote", "remove", "origin"], check=True
        )
        self.write_session("修复问题。")
        stdout = jsonl(
            {"type": "thread.started", "thread_id": SESSION_ID},
            {"type": "turn.started"},
            {"type": "turn.completed"},
            {"type": "turn.started"},
            {"type": "turn.completed"},
        )
        completed = subprocess.CompletedProcess([], 0, stdout, b"")
        with mock.patch("production_v2.solver._invoke_codex", return_value=completed):
            result = self.solver().execute_once(
                workspace=self.workspace,
                prompt_path=prompt_path,
                run_dir=self.root / "second-run",
            )
        self.assertEqual("technical_failed", result["status"])
        self.assertTrue(any("一轮" in item for item in result["errors"]))


if __name__ == "__main__":
    unittest.main()
