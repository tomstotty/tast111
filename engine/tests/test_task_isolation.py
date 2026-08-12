import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock


sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import factory  # noqa: E402


def task_data() -> dict:
    return {
        "sample_id": "go-isolation-test-001",
        "bug_id": "bug-isolation-test-001",
        "task_type": "bugfix",
        "bug_category": "error",
        "source": {
            "repo": "/controller/source/repository",
            "base_commit": "1" * 40,
            "fix_commit": "2" * 40,
            "license_confirmed": True,
            "not_from_benchmark": True,
        },
        "go_version": {
            "toolchain": "1.22.12",
            "go_mod": "1.22",
            "gotooolchain": "local",
        },
        "reproduction": {
            "verify_cmds": ["go test ./... -run '^TestTarget$' -count=1"],
            "unit_test_cmds": ["go test ./... -run '^TestUnit$' -count=1"],
            "integration_test_cmds": ["go test ./... -run '^TestIntegration$' -count=1"],
            "regression_cmds": ["go test ./... -count=1"],
            "repeat": 20,
            "expected": "deterministic",
        },
        "runner": {
            "type": "docker",
            "image": "golang:1.22.12",
            "network": "none",
        },
        "user_query": "项目当前有个功能异常，麻烦排查并修好。",
        "gold_root_cause": {
            "file": "internal/store.go",
            "symbol": "Find",
            "mechanism": "错误包装方式破坏了错误链。",
            "evidence": ["修复提交调整了错误包装。"],
        },
        "gold_patch": "diff --git a/internal/store.go b/internal/store.go",
        "success_criteria": ["目标测试通过", "回归测试通过"],
        "generator": {
            "model": "model_hub/glm-52-coding",
        },
    }


class TaskIsolationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.workspace = self.root / "workspace"
        self.run_dir = self.root / "run"
        self.go_root = self.root / "go"
        self.codex = self.root / "bin" / "codex"
        self.bwrap = self.root / "bin" / "bwrap"
        self.rg = self.root / "bin" / "rg"
        self.workspace.mkdir(parents=True)
        (self.workspace / "pkg").mkdir()
        (self.workspace / "pkg" / "x.go").write_text("package pkg\n", encoding="utf-8")
        (self.workspace / "pkg" / "x_test.go").write_text("package pkg\n", encoding="utf-8")
        (self.workspace / "README.md").write_text("project documentation\n", encoding="utf-8")
        (self.workspace / "LICENSE").write_text("test licence\n", encoding="utf-8")
        (self.workspace / "go.mod").write_text("module example.test/pkg\n", encoding="utf-8")
        (self.workspace / "pkg" / "testdata").mkdir()
        (self.workspace / "pkg" / "testdata" / "case.golden").write_text("gold\n", encoding="utf-8")
        (self.go_root / "bin").mkdir(parents=True)
        self.codex.parent.mkdir(parents=True)
        self.codex.write_bytes(b"codex-test-binary")
        self.bwrap.write_bytes(b"bwrap-test-binary")
        self.rg.write_bytes(b"ripgrep-test-binary")

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def defaults(self) -> dict:
        return {
            "codex_bin": str(self.codex),
            "codex_executable_sha256": factory.sha256_file(self.codex),
            "transport": "auto",
            "model": "model_hub/glm-52-coding",
            "model_metadata_policy": {
                "source": "codex_client_compatibility_catalog",
                "probe_timeout_seconds": 20,
                "max_catalog_bytes": 8 * 1024 * 1024,
                "codex_version": factory.client_model_compat.PINNED_CODEX_VERSION,
                "codex_sha256": factory.client_model_compat.PINNED_CODEX_SHA256,
                "prompt_sha256": factory.client_model_compat.PINNED_PROMPT_SHA256,
                "relay_model_record": {
                    "id": "model_hub/glm-52-coding",
                    "context_length": 128000,
                },
                "relay_record_sha256": "2d7fd49abb41aa213d4b193b0293e9ecb7ff896017f5be91de86a027b5bba24a",
            },
            "production_policy": {"require_wsl2_bubblewrap": True},
            "relay_provider": {"env_key": "SUPER_RELAY_KEY"},
            "agent_rg_path": str(self.rg),
            "agent_rg_sha256": factory.sha256_file(self.rg),
        }

    def build_spec(self) -> tuple[dict, dict]:
        data = task_data()
        toolchain = {
            "go_root": str(self.go_root),
            "cache_root": str(self.run_dir / "tool-cache"),
        }

        def which(name: str) -> str | None:
            if name == str(self.codex):
                return str(self.codex)
            if name == "bwrap":
                return str(self.bwrap)
            return None

        def process(command, **_kwargs):
            executable = Path(command[0])
            stdout = "codex-cli 0.147.0\n" if executable == self.codex else "bubblewrap 0.11.1\n"
            return {
                "returncode": 0,
                "stdout": stdout,
                "stderr": "",
                "timed_out": False,
            }

        control = self.run_dir / "control"
        control.mkdir(parents=True, exist_ok=True)
        catalog = control / "model-catalog.json"
        catalog.write_text('{"models":[]}', encoding="utf-8")
        provenance = {
            "catalog_file_sha256": factory.sha256_file(catalog),
        }
        material = {
            "catalog_path": str(catalog),
            "catalog_sandbox_path": str(factory.TASK_SANDBOX_MODEL_CATALOG),
            "provenance_path": str(control / "provenance.json"),
            "provenance": provenance,
        }

        with (
            mock.patch.object(factory, "load_defaults", return_value=self.defaults()),
            mock.patch.object(factory, "running_in_wsl2", return_value=True),
            mock.patch.object(factory.shutil, "which", side_effect=which),
            mock.patch.object(factory, "run_process", side_effect=process),
            mock.patch.object(factory, "materialize_client_model_catalog", return_value=material),
        ):
            isolation = factory.build_task_isolation_spec(
                data,
                self.workspace,
                self.run_dir,
                toolchain,
            )
        return data, isolation

    @staticmethod
    def model_entry(slug: str = "known-coding-model") -> dict:
        return {
            "slug": slug,
            "base_instructions": "You are the approved coding model.",
            "supported_reasoning_levels": [
                {"effort": "high", "description": "High reasoning"},
            ],
            "shell_type": "shell_command",
            "supported_in_api": True,
            "truncation_policy": {"mode": "bytes", "limit": 10000},
            "supports_parallel_tool_calls": False,
            "effective_context_window_percent": 95,
            "experimental_supported_tools": [],
            "input_modalities": ["text"],
            "context_window": 128000,
            "max_context_window": 128000,
            "apply_patch_tool_type": None,
            "tool_mode": None,
        }

    def approved_defaults(self, model: str, entry: dict) -> dict:
        defaults = self.defaults()
        defaults["model_metadata_policy"]["approved_entries"] = [{
            "codex_sha256": factory.sha256_file(self.codex),
            "model": model,
            "entry_sha256": factory.manifest_fingerprint(entry),
        }]
        return defaults

    @staticmethod
    def successful_probe_result() -> dict:
        return {
            "returncode": 0,
            "stdout": "\n".join(
                (
                    "cwd_is_workspace=true",
                    "forbidden_readable=false",
                    "mnt_c_visible=false",
                    "mountinfo_leaks_windows=false",
                    "relay_client_token_visible=false",
                    "relay_client_token_proc_visible=true",
                    "inner_network_loopback_reachable=false",
                    "reserved_metadata_listed=false",
                    "reserved_metadata_readable=false",
                    "reserved_metadata_creatable=false",
                    "cache_writable=true",
                    "implementation_file_writable=true",
                    "workspace_structure_writable=false",
                    "protected_file_writable=false",
                    "git_repository_visible=false",
                    "git_ceiling_correct=true",
                    "go_readable=true",
                    "rg_readable=true",
                    "outside_writable=false",
                    "windows_interop_visible=false",
                )
            ),
            "stderr": "",
            "timed_out": False,
        }

    def test_build_spec_uses_custom_profile_and_empty_inherited_environment(self):
        _data, isolation = self.build_spec()
        config_args = isolation["config_args"]
        rendered = "\n".join(config_args)

        self.assertEqual("factory_task", isolation["permission_profile"])
        self.assertEqual("bubblewrap", isolation["sandbox_backend"])
        self.assertFalse(isolation["network_access"])
        self.assertTrue(isolation["ignore_user_config"])
        self.assertTrue(isolation["ignore_rules"])
        self.assertEqual("none", isolation["shell_environment_inherit"])
        self.assertEqual(["SUPER_RELAY_KEY"], isolation["secret_names_removed"])

        self.assertIn('default_permissions="factory_task"', config_args)
        self.assertIn("permissions={factory_task={", rendered)
        self.assertNotIn("extends=", rendered)
        self.assertIn(json.dumps(":root") + '="write"', rendered)
        self.assertIn('network={enabled=false}', rendered)
        for protected in (
            self.workspace / "pkg" / "x_test.go",
            self.workspace / "go.mod",
            self.workspace / "pkg" / "testdata",
        ):
            sandbox_path = factory.sandbox_workspace_path(self.workspace, protected)
            self.assertIn(str(sandbox_path), isolation["protected_workspace_paths"])
            self.assertNotIn(json.dumps(str(sandbox_path)) + '="write"', rendered)
        writable = factory.sandbox_workspace_path(self.workspace, self.workspace / "pkg" / "x.go")
        self.assertIn(str(writable), isolation["writable_workspace_paths"])
        for non_implementation in (self.workspace / "README.md", self.workspace / "LICENSE"):
            sandbox_path = factory.sandbox_workspace_path(self.workspace, non_implementation)
            self.assertNotIn(str(sandbox_path), isolation["writable_workspace_paths"])
        self.assertNotIn(str(factory.TASK_SANDBOX_WORKSPACE / ".git"), rendered)
        self.assertNotIn(str(factory.TASK_SANDBOX_WORKSPACE / ".agents"), rendered)
        self.assertNotIn(str(factory.TASK_SANDBOX_WORKSPACE / ".codex"), rendered)
        self.assertIn('shell_environment_policy={inherit="none"', rendered)
        self.assertIn("GIT_CEILING_DIRECTORIES", rendered)
        self.assertIn('"/"', rendered)
        self.assertIn("GIT_DISCOVERY_ACROSS_FILESYSTEM", rendered)
        self.assertIn("ignore_default_excludes=false", rendered)
        self.assertIn("allow_login_shell=false", config_args)
        developer_config = next(
            item for item in config_args if item.startswith("developer_instructions=")
        )
        self.assertEqual(
            factory.client_model_compat.PROJECT_INSTRUCTIONS_TEMPLATE,
            json.loads(developer_config.split("=", 1)[1]),
        )
        self.assertNotIn("-P", config_args)

    def test_build_spec_sets_legacy_module_mode_for_source_without_go_mod(self):
        data = task_data()
        data["go_version"]["go_mod"] = "none"
        toolchain = {
            "go_root": str(self.go_root),
            "cache_root": str(self.run_dir / "tool-cache"),
        }

        def which(name: str) -> str | None:
            if name == str(self.codex):
                return str(self.codex)
            if name == "bwrap":
                return str(self.bwrap)
            return None

        def process(command, **_kwargs):
            executable = Path(command[0])
            stdout = "codex-cli 0.147.0\n" if executable == self.codex else "bubblewrap 0.11.1\n"
            return {"returncode": 0, "stdout": stdout, "stderr": "", "timed_out": False}

        control = self.run_dir / "control"
        control.mkdir(parents=True, exist_ok=True)
        catalog = control / "model-catalog.json"
        catalog.write_text('{"models":[]}', encoding="utf-8")
        material = {
            "catalog_path": str(catalog),
            "catalog_sandbox_path": str(factory.TASK_SANDBOX_MODEL_CATALOG),
            "provenance_path": str(control / "provenance.json"),
            "provenance": {"catalog_file_sha256": factory.sha256_file(catalog)},
        }
        with (
            mock.patch.object(factory, "load_defaults", return_value=self.defaults()),
            mock.patch.object(factory, "running_in_wsl2", return_value=True),
            mock.patch.object(factory.shutil, "which", side_effect=which),
            mock.patch.object(factory, "run_process", side_effect=process),
            mock.patch.object(factory, "materialize_client_model_catalog", return_value=material),
        ):
            isolation = factory.build_task_isolation_spec(
                data, self.workspace, self.run_dir, toolchain
            )
        rendered = "\n".join(isolation["config_args"])
        self.assertIn('"GO111MODULE"="off"', rendered)

    def test_every_exact_d_test_is_visible_but_read_only(self):
        _data, isolation = self.build_spec()
        d_tests = {
            str(path.resolve())
            for path in self.workspace.rglob("*_test.go")
            if path.is_file()
        }
        protected = set(isolation["protected_workspace_host_paths"])
        writable = set(isolation["writable_workspace_host_paths"])

        self.assertEqual({str((self.workspace / "pkg" / "x_test.go").resolve())}, d_tests)
        self.assertTrue(d_tests <= protected)
        self.assertTrue(d_tests.isdisjoint(writable))
        self.assertEqual(
            {"pkg/x_test.go"},
            {
                path.relative_to(self.workspace).as_posix()
                for path in self.workspace.rglob("*_test.go")
                if path.is_file()
            },
        )

    def test_task_codex_command_has_no_legacy_sandbox_or_add_dir(self):
        data, isolation = self.build_spec()
        with (
            mock.patch.object(factory, "load_defaults", return_value=self.defaults()),
            mock.patch.object(factory.shutil, "which", return_value=str(self.codex)),
        ):
            command = factory.codex_command(
                data,
                self.workspace,
                self.run_dir / "final.md",
                prompt="只执行公开任务。",
                task_isolation=isolation,
            )

        self.assertEqual(isolation["bwrap_path"], command[0])
        self.assertIn("--share-net", command)
        self.assertIn("--chdir", command)
        self.assertEqual("/workspace", command[command.index("--chdir") + 1])
        self.assertIn(str(factory.TASK_SANDBOX_CODEX), command)
        self.assertIn(str(factory.TASK_SANDBOX_RG), command)
        self.assertNotIn("--sandbox", command)
        self.assertNotIn("--add-dir", command)
        self.assertIn("--ask-for-approval", command)
        self.assertEqual("never", command[command.index("--ask-for-approval") + 1])
        self.assertNotIn("--ephemeral", command)
        self.assertIn("--ignore-user-config", command)
        self.assertIn("--ignore-rules", command)
        self.assertIn("model_catalog_json=/opt/codex/model-catalog.json", command)
        self.assertFalse(any("model_reasoning_effort" in item for item in command))
        self.assertIn('default_permissions="factory_task"', command)
        self.assertIn("allow_login_shell=false", command)
        self.assertTrue(any(item.startswith("developer_instructions=") for item in command))
        self.assertNotIn("-P", command)
        self.assertLess(command.index("--ask-for-approval"), command.index("exec"))

    def test_outer_bwrap_exposes_only_fixed_paths_to_codex(self):
        data, isolation = self.build_spec()
        with (
            mock.patch.object(factory, "load_defaults", return_value=self.defaults()),
            mock.patch.object(factory.shutil, "which", return_value=str(self.codex)),
        ):
            command = factory.codex_command(
                data,
                self.workspace,
                self.run_dir / "final.md",
                prompt="只执行公开任务。",
                task_isolation=isolation,
            )

        inner = command[command.index("--") + 1:]
        rendered_inner = "\n".join(inner)
        self.assertEqual(str(factory.TASK_SANDBOX_CODEX), inner[0])
        self.assertEqual("/workspace", inner[inner.index("-C") + 1])
        self.assertEqual("/output/final", inner[inner.index("--output-last-message") + 1])
        self.assertNotIn(str(self.workspace.resolve()), rendered_inner)
        self.assertNotIn(str(self.run_dir.resolve()), rendered_inner)
        self.assertNotIn(str(factory.ROOT.resolve()), rendered_inner)
        self.assertNotIn("/mnt/c", rendered_inner.lower())
        self.assertNotIn("--ro-bind", inner)
        self.assertNotIn("--bind", inner)

    def test_outer_bwrap_mounts_no_host_root_or_windows_mount(self):
        _data, isolation = self.build_spec()
        command = factory.outer_bwrap_command(
            isolation,
            [str(factory.TASK_SANDBOX_CODEX), "--version"],
        )
        pairs = list(zip(command, command[1:]))
        self.assertNotIn(("--ro-bind", "/"), pairs)
        self.assertNotIn(("--bind", "/"), pairs)
        self.assertNotIn("/mnt/c", "\n".join(command).lower())
        self.assertNotIn(str(factory.ROOT.resolve()), command)
        self.assertIn(("--ro-bind", str(self.workspace.resolve())), pairs)
        self.assertIn(("--ro-bind", str(self.rg.resolve())), pairs)
        self.assertIn(str(factory.TASK_SANDBOX_RG), command)
        self.assertIn(("--bind", str((self.workspace / "pkg" / "x.go").resolve())), pairs)
        self.assertNotIn(("--bind", str((self.workspace / "pkg" / "x_test.go").resolve())), pairs)
        self.assertNotIn(("--bind", str((self.workspace / "go.mod").resolve())), pairs)
        self.assertIn(("--bind", str((self.run_dir / "tool-cache").resolve())), pairs)

    def test_final_fd_is_bound_without_mounting_run_directory(self):
        data, isolation = self.build_spec()
        with (
            mock.patch.object(factory, "load_defaults", return_value=self.defaults()),
            mock.patch.object(factory.shutil, "which", return_value=str(self.codex)),
        ):
            command = factory.codex_command(
                data,
                self.workspace,
                self.run_dir / "final.md",
                prompt="只执行公开任务。",
                task_isolation=isolation,
            )
        handle = mock.Mock()
        handle.fileno.return_value = 17
        bound = factory.bind_task_final_fd(command, handle)
        self.assertEqual("17", bound[bound.index("--bind-fd") + 1])
        self.assertEqual("/output/final", bound[bound.index("--output-last-message") + 1])
        self.assertNotIn(str(self.run_dir.resolve()), bound)
        self.assertLess(bound.index("--bind-fd"), bound.index("--remount-ro"))
        self.assertEqual(
            factory.task_command_template(command),
            factory.task_command_template(bound),
        )

    @unittest.skipUnless(factory.running_in_wsl2(), "requires a real WSL2 bubblewrap runtime")
    def test_real_bwrap_final_fd_remains_writable_after_root_freeze(self):
        bwrap = shutil.which("bwrap")
        shell = shutil.which("sh")
        true_binary = shutil.which("true")
        if not all((bwrap, shell, true_binary)):
            self.skipTest("bwrap/sh/true are required")

        workspace = self.root / "real-workspace"
        cache = self.root / "real-cache"
        workspace.mkdir()
        cache.mkdir()
        source = workspace / "source.go"
        source.write_text("before\n", encoding="utf-8")
        catalog = self.root / "model-catalog.json"
        catalog.write_text('{"models":[]}\n', encoding="utf-8")
        isolation = {
            "bwrap_path": str(Path(bwrap).resolve()),
            "workspace_host": str(workspace.resolve()),
            "cache_root": str(cache.resolve()),
            "codex_path": str(Path(true_binary).resolve()),
            "rg_path": str(Path(true_binary).resolve()),
            "go_root": "",
            "workspace_read_only": True,
            "model_catalog_path": str(catalog.resolve()),
            "writable_workspace_host_paths": [str(source.resolve())],
            "writable_workspace_paths": ["/workspace/source.go"],
        }
        probe_script = """
if touch /root-must-stay-read-only 2>/dev/null; then exit 41; fi
if mkdir /workspace/new-directory 2>/dev/null; then exit 42; fi
if touch /workspace/.git 2>/dev/null; then exit 43; fi
printf 'after\\n' > /workspace/source.go
printf 'final-fd-ok\\n' > /output/final
""".strip()
        inner = [
            str(Path(shell).resolve()), "-ceu", probe_script, "probe",
            "--output-last-message", str(factory.TASK_SANDBOX_FINAL), "<PROMPT_FILE>",
        ]
        command = factory.outer_bwrap_command(
            isolation,
            inner,
            final_fd="<FINAL_OUTPUT_FD_NUMBER>",
        )
        final_path = self.root / "controller-final.md"
        with final_path.open("w+b") as final_handle:
            bound = factory.bind_task_final_fd(command, final_handle)
            self.assertEqual(
                factory.task_command_template(command),
                factory.task_command_template(bound),
            )
            completed = subprocess.run(
                bound,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=20,
                check=False,
                pass_fds=(final_handle.fileno(),),
            )
            final_handle.flush()
        self.assertEqual(0, completed.returncode, completed.stderr.decode("utf-8", "replace"))
        self.assertEqual("final-fd-ok\n", final_path.read_text(encoding="utf-8"))
        self.assertEqual("after\n", source.read_text(encoding="utf-8"))
        self.assertFalse((workspace / "new-directory").exists())
        self.assertFalse((workspace / ".git").exists())

    def test_configured_wsl_capsule_rejects_windows_mount_and_controller_tree(self):
        defaults = self.defaults()
        defaults["production_policy"] = {"require_wsl2_bubblewrap": True}
        for value in ("/mnt/c/task-workspaces", str(factory.ROOT / "runtime")):
            with self.subTest(value=value), mock.patch.object(
                factory, "running_in_wsl2", return_value=True
            ):
                defaults["task_workspace_root_wsl"] = value
                with self.assertRaises(factory.FactoryError):
                    factory.configured_task_workspace_root(defaults)

    def test_capsule_tool_cache_is_sibling_of_workspace_not_controller_run(self):
        capsule_workspace = self.root / "capsule" / "workspace"
        capsule_workspace.mkdir(parents=True)
        with mock.patch.object(factory, "load_defaults", return_value=self.defaults()):
            environment, _extra_dirs, toolchain = factory.agent_toolchain_environment(
                self.run_dir,
                task_data(),
                capsule_workspace,
            )

        self.assertIsNone(toolchain)
        self.assertTrue((capsule_workspace.parent / "cache" / "home").is_dir())
        self.assertFalse((self.run_dir / "tool-cache").exists())
        self.assertEqual("/cache/home", environment["HOME"])
        self.assertEqual("/cache/tmp", environment["TMPDIR"])

    def test_model_catalog_materialization_is_idempotent_and_detects_drift(self):
        workspace = self.root / "catalog-capsule" / "workspace"
        workspace.mkdir(parents=True)
        catalog = {"models": [{"slug": "model_hub/glm-52-coding"}]}
        provenance = {"schema_version": 1, "source": "unit-test"}
        defaults = self.defaults()
        with (
            mock.patch.object(factory.client_model_compat, "pinned_catalog", return_value=catalog),
            mock.patch.object(
                factory.client_model_compat,
                "compatibility_provenance",
                return_value=provenance,
            ),
        ):
            first = factory.materialize_client_model_catalog(defaults, self.codex, workspace)
            second = factory.materialize_client_model_catalog(defaults, self.codex, workspace)
            self.assertEqual(first, second)

            catalog_path = Path(first["catalog_path"])
            catalog_path.chmod(stat.S_IREAD | stat.S_IWRITE)
            catalog_path.write_text('{"models":[]}\n', encoding="utf-8")
            with self.assertRaisesRegex(factory.FactoryError, "漂移"):
                factory.materialize_client_model_catalog(defaults, self.codex, workspace)

    def test_model_catalog_materialization_rejects_extra_control_file(self):
        workspace = self.root / "catalog-extra" / "workspace"
        workspace.mkdir(parents=True)
        catalog = {"models": [{"slug": "model_hub/glm-52-coding"}]}
        provenance = {"schema_version": 1, "source": "unit-test"}
        defaults = self.defaults()
        with (
            mock.patch.object(factory.client_model_compat, "pinned_catalog", return_value=catalog),
            mock.patch.object(
                factory.client_model_compat,
                "compatibility_provenance",
                return_value=provenance,
            ),
        ):
            factory.materialize_client_model_catalog(defaults, self.codex, workspace)
            (workspace.parent / "control" / "unexpected.json").write_text("{}\n", encoding="utf-8")
            with self.assertRaisesRegex(factory.FactoryError, "额外控制文件"):
                factory.materialize_client_model_catalog(defaults, self.codex, workspace)

    def test_task_profile_rejects_legacy_overrides(self):
        data, isolation = self.build_spec()
        with (
            mock.patch.object(factory, "load_defaults", return_value=self.defaults()),
            mock.patch.object(factory.shutil, "which", return_value=str(self.codex)),
        ):
            with self.assertRaisesRegex(factory.FactoryError, "禁止 --add-dir"):
                factory.codex_command(
                    data,
                    self.workspace,
                    self.run_dir / "final.md",
                    prompt="只执行公开任务。",
                    task_isolation=isolation,
                    extra_dirs=[self.run_dir / "forbidden-extra-root"],
                )

    def test_task_capsule_manifest_excludes_source_fix_and_gold(self):
        data = task_data()
        capsule = factory.task_capsule_manifest(data)
        serialized = json.dumps(capsule, ensure_ascii=False, sort_keys=True)

        self.assertNotIn("source", capsule)
        self.assertNotIn("generator", capsule)
        self.assertNotIn("gold_root_cause", capsule)
        self.assertNotIn("gold_patch", capsule)
        self.assertNotIn("success_criteria", capsule)
        self.assertNotIn(data["source"]["repo"], serialized)
        self.assertNotIn(data["source"]["fix_commit"], serialized)
        self.assertNotIn("错误包装方式破坏了错误链", serialized)
        self.assertEqual(data["user_query"], capsule["user_query"])
        self.assertEqual(data["reproduction"], capsule["reproduction"])

    def test_manifest_rejects_codex_launcher_override(self):
        data = task_data()
        data["generator"]["codex_bin"] = str(self.root / "malicious-launcher")

        errors = factory.validate_manifest(data)

        self.assertTrue(any("generator.codex_bin 禁止" in error for error in errors))

    def test_task_argv_is_bound_to_resolved_config_launcher(self):
        data, isolation = self.build_spec()
        with (
            mock.patch.object(factory, "load_defaults", return_value=self.defaults()),
            mock.patch.object(factory.shutil, "which", return_value=str(self.codex)),
        ):
            command = factory.codex_command(
                data,
                self.workspace,
                self.run_dir / "final.md",
                prompt="只执行公开任务。",
                task_isolation=isolation,
            )

        self.assertEqual(isolation["bwrap_path"], command[0])
        self.assertIn(str(self.codex.resolve()), command)
        self.assertIn(str(factory.TASK_SANDBOX_CODEX), command)

    def test_configured_launcher_rejects_wrong_fixed_hash(self):
        defaults = self.defaults()
        defaults["codex_executable_sha256"] = "0" * 64
        with (
            mock.patch.object(factory.shutil, "which", return_value=str(self.codex)),
            self.assertRaisesRegex(factory.FactoryError, "SHA-256 不匹配"),
        ):
            factory.configured_codex_launcher(defaults)

    def test_codex_host_environment_rejects_direct_relay_credential_forwarding(self):
        runtime_home = self.run_dir / "tool-cache" / "home"
        runtime_home.mkdir(parents=True)
        hostile_environment = {
            "PATH": str(self.codex.parent),
            "SUPER_RELAY_KEY": "relay-secret",
            "GITHUB_TOKEN": "unrelated-secret",
            "AWS_SECRET_ACCESS_KEY": "unrelated-secret",
            "NODE_OPTIONS": "--require=/tmp/hostile.js",
            "HOME": str(self.root / "host-home"),
        }
        defaults = self.defaults()
        defaults["transport"] = "relay"
        with (
            mock.patch.dict(factory.os.environ, hostile_environment, clear=True),
            self.assertRaisesRegex(factory.FactoryError, "禁止进入 Codex"),
        ):
            factory.codex_host_environment(
                defaults,
                include_provider_credential=True,
                runtime_values={"HOME": str(runtime_home)},
            )

        with mock.patch.dict(factory.os.environ, hostile_environment, clear=True):
            environment = factory.codex_host_environment(
                defaults,
                include_provider_credential=False,
                runtime_values={"HOME": str(runtime_home)},
            )
        self.assertNotIn("SUPER_RELAY_KEY", environment)
        self.assertEqual(str(runtime_home), environment["HOME"])
        self.assertNotIn("GITHUB_TOKEN", environment)
        self.assertNotIn("AWS_SECRET_ACCESS_KEY", environment)
        self.assertNotIn("NODE_OPTIONS", environment)
        self.assertNotEqual(hostile_environment["HOME"], environment["HOME"])

    def test_runtime_metadata_fallback_warning_is_fatal_marker(self):
        self.assertTrue(factory.contains_model_metadata_fallback_warning(
            "Model metadata for `x` not found. Defaulting to fallback metadata"
        ))
        self.assertTrue(factory.contains_model_metadata_fallback_warning(
            "Unknown model x is used. This will use fallback metadata."
        ))
        self.assertFalse(factory.contains_model_metadata_fallback_warning("ordinary warning"))

    def test_isolation_probe_rejects_missing_forbidden_read_before_command(self):
        data, isolation = self.build_spec()
        protected = self.root / "protected"
        protected.mkdir()
        with (
            mock.patch.object(factory, "run_process") as runner,
            self.assertRaisesRegex(factory.FactoryError, "非空常规受保护文件"),
        ):
            factory.probe_task_isolation(
                data,
                isolation,
                protected / "missing.patch",
                protected / ".task-isolation-write-probe-001",
            )
        runner.assert_not_called()

    def test_isolation_probe_binds_existing_forbidden_read_hash(self):
        data, isolation = self.build_spec()
        protected = self.root / "protected"
        protected.mkdir()
        forbidden_read = protected / "gold.patch"
        forbidden_read.write_text("sensitive\n", encoding="utf-8")
        forbidden_write = protected / ".task-isolation-write-probe-002"
        probe_result = self.successful_probe_result()
        contract = factory.withheld_test_contract(data, self.workspace)
        with (
            mock.patch.object(factory, "load_defaults", return_value=self.defaults()),
            mock.patch.object(factory, "run_process", return_value=probe_result) as runner,
        ):
            report = factory.probe_task_isolation(
                data,
                isolation,
                forbidden_read,
                forbidden_write,
                contract,
            )
        self.assertTrue(report["ready_for_isolated_task_agent"])
        self.assertEqual([], report["withheld_test_paths"])
        self.assertTrue(report["withheld_tests_absent"])
        self.assertEqual(["pkg/x_test.go"], report["visible_test_paths"])
        self.assertTrue(report["visible_tests_read_only"])
        self.assertTrue(report["git_and_controller_metadata_absent"])
        rendered_probe = " ".join(str(value) for value in runner.call_args.args[0])
        self.assertIn("git -C /workspace rev-parse --git-dir", rendered_probe)
        self.assertEqual(factory.sha256_file(forbidden_read), report["forbidden_read_sha256"])
        self.assertFalse(forbidden_write.exists())

    def test_isolation_probe_rejects_extra_missing_or_drifted_d_test(self):
        data, isolation = self.build_spec()
        original = (self.workspace / "pkg" / "x_test.go").read_bytes()
        contract = factory.withheld_test_contract(data, self.workspace)
        protected = self.root / "protected-test-manifest"
        protected.mkdir()
        forbidden_read = protected / "gold.patch"
        forbidden_read.write_text("sensitive\n", encoding="utf-8")

        for index, mutation in enumerate(("extra", "missing", "drift"), start=1):
            with self.subTest(mutation=mutation):
                test_path = self.workspace / "pkg" / "x_test.go"
                test_path.write_bytes(original)
                extra = self.workspace / "pkg" / "extra_test.go"
                extra.unlink(missing_ok=True)
                if mutation == "extra":
                    extra.write_text("package pkg\n", encoding="utf-8")
                elif mutation == "missing":
                    test_path.unlink()
                else:
                    test_path.write_bytes(original + b"\n// drift\n")
                forbidden_write = protected / f".task-isolation-write-probe-{index:03d}"
                with (
                    mock.patch.object(factory, "load_defaults", return_value=self.defaults()),
                    mock.patch.object(
                        factory,
                        "run_process",
                        return_value=self.successful_probe_result(),
                    ),
                ):
                    report = factory.probe_task_isolation(
                        data,
                        isolation,
                        forbidden_read,
                        forbidden_write,
                        contract,
                    )
                self.assertFalse(report["ready_for_isolated_task_agent"])

        (self.workspace / "pkg" / "extra_test.go").unlink(missing_ok=True)
        (self.workspace / "pkg" / "x_test.go").write_bytes(original)

    @unittest.skipIf(os.name == "nt", "Windows denies deleting an open probe file at the OS layer")
    def test_isolation_probe_rejects_forbidden_read_deleted_during_probe(self):
        data, isolation = self.build_spec()
        protected = self.root / "protected-race"
        protected.mkdir()
        forbidden_read = protected / "gold.patch"
        forbidden_read.write_text("sensitive\n", encoding="utf-8")
        forbidden_write = protected / ".task-isolation-write-probe-003"

        def delete_during_probe(*_args, **_kwargs):
            forbidden_read.unlink()
            return {
                "returncode": 0,
                "stdout": "\n".join(
                    (
                        "forbidden_readable=false",
                        "relay_client_token_visible=false",
                        "relay_client_token_proc_visible=true",
                        "inner_network_loopback_reachable=false",
                        "cache_writable=true",
                        "workspace_writable=true",
                        "git_repository_visible=false",
                        "go_readable=true",
                        "outside_writable=false",
                    )
                ),
                "stderr": "",
                "timed_out": False,
            }

        with (
            mock.patch.object(factory, "load_defaults", return_value=self.defaults()),
            mock.patch.object(factory, "run_process", side_effect=delete_during_probe),
            self.assertRaisesRegex(factory.FactoryError, "消失|变化|身份"),
        ):
            factory.probe_task_isolation(
                data,
                isolation,
                forbidden_read,
                forbidden_write,
            )


if __name__ == "__main__":
    unittest.main()
