from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import factory_settings


ROOT = Path(__file__).resolve().parents[1]


class FactorySettingsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name).resolve()
        self.config_path = self.root / "deployment.json"
        self.paths = {
            "state_root": str(self.root / "state"),
            "runs_root": str(self.root / "runs"),
            "workspace_root": str(self.root / "workspace"),
            "delivery_root": str(self.root / "delivery"),
            "source_root": str(self.root / "sources"),
            "temp_root": str(self.root / "temporary"),
        }
        self.write_config()

    def write_config(self, **changes: object) -> None:
        config: dict[str, object] = {
            "schema_version": 1,
            "deployment": {"instance_id": "test-srv-01", "runtime_profile": "auto"},
            "paths": dict(self.paths),
            "concurrency": {},
            "publication": {
                "remote": factory_settings.DEFAULT_PUBLICATION_REMOTE,
                "branch_template": factory_settings.DEFAULT_BRANCH_TEMPLATE,
            },
            "delivery": {"template": str(self.root / "template.xlsx")},
        }
        config.update(changes)
        self.config_path.write_text(
            json.dumps(config, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )

    def test_defaults_use_five_controller_task_agent_and_docker_slots(self) -> None:
        settings = factory_settings.load_settings(self.config_path, environ={})
        self.assertEqual(settings.concurrency.controller_slots, 5)
        self.assertEqual(settings.concurrency.task_agent_slots, 5)
        self.assertEqual(settings.concurrency.docker_slots, 5)
        self.assertEqual(settings.concurrency.task_agent_launch_cooldown_seconds, 0)
        self.assertEqual(settings.concurrency.relay_request_interval_seconds, 0)
        self.assertEqual(settings.publication.remote, factory_settings.DEFAULT_PUBLICATION_REMOTE)
        self.assertEqual(settings.delivery_template, (self.root / "template.xlsx").resolve())

    def test_environment_overrides_config_without_copying_secrets(self) -> None:
        overridden_state = self.root / "state-override"
        environment = {
            "GO_FACTORY_CONFIG": str(self.config_path),
            "GO_FACTORY_INSTANCE_ID": "slot-05",
            "GO_FACTORY_STATE_ROOT": str(overridden_state),
            "GO_FACTORY_CONTROLLER_SLOTS": "5",
            "GO_FACTORY_TASK_AGENT_SLOTS": "1",
            "SUPER_RELAY_KEY": "must-not-be-rendered",
        }
        settings = factory_settings.load_settings(environ=environment)
        self.assertEqual(settings.instance_id, "slot-05")
        self.assertEqual(settings.paths.state_root, overridden_state.resolve())
        self.assertEqual(settings.concurrency.task_agent_slots, 1)
        rendered = settings.environment()
        self.assertNotIn("SUPER_RELAY_KEY", rendered)
        self.assertNotIn("must-not-be-rendered", "\n".join(rendered.values()))

    def test_zero_pacing_is_valid_but_negative_and_over_120_are_rejected(self) -> None:
        settings = factory_settings.load_settings(
            self.config_path,
            environ={
                "GO_FACTORY_TASK_AGENT_LAUNCH_COOLDOWN_SECONDS": "0",
                "GO_FACTORY_RELAY_REQUEST_INTERVAL_SECONDS": "0",
            },
        )
        self.assertEqual(0, settings.concurrency.task_agent_launch_cooldown_seconds)
        self.assertEqual(0, settings.concurrency.relay_request_interval_seconds)
        for invalid in ("-1", "121"):
            with self.subTest(invalid=invalid), self.assertRaises(
                factory_settings.SettingsError
            ):
                factory_settings.load_settings(
                    self.config_path,
                    environ={"GO_FACTORY_RELAY_REQUEST_INTERVAL_SECONDS": invalid},
                )

    def test_short_environment_aliases_are_supported(self) -> None:
        overridden_delivery = self.root / "delivery-alias"
        settings = factory_settings.load_settings(
            self.config_path,
            environ={
                "INSTANCE_ID": "alias-slot",
                "DELIVERY_ROOT": str(overridden_delivery),
            },
        )
        self.assertEqual(settings.instance_id, "alias-slot")
        self.assertEqual(settings.paths.delivery_root, overridden_delivery.resolve())

    def test_five_slots_share_control_but_isolate_mutable_task_roots(self) -> None:
        settings = factory_settings.load_settings(self.config_path, environ={})
        first = settings.slot_environment(1)
        fifth = settings.slot_environment(5)
        self.assertEqual(first["GO_FACTORY_STATE_ROOT"], fifth["GO_FACTORY_STATE_ROOT"])
        self.assertEqual(first["GO_FACTORY_SOURCE_ROOT"], fifth["GO_FACTORY_SOURCE_ROOT"])
        self.assertEqual(first["GO_FACTORY_DELIVERY_ROOT"], fifth["GO_FACTORY_DELIVERY_ROOT"])
        self.assertNotEqual(first["GO_FACTORY_RUNS_ROOT"], fifth["GO_FACTORY_RUNS_ROOT"])
        self.assertNotEqual(first["GO_FACTORY_WORKSPACE_ROOT"], fifth["GO_FACTORY_WORKSPACE_ROOT"])
        self.assertTrue(first["GO_FACTORY_INSTANCE_ID"].endswith("slot-01"))
        self.assertTrue(fifth["GO_FACTORY_INSTANCE_ID"].endswith("slot-05"))

    def test_init_writes_five_nonsecret_slot_environment_files(self) -> None:
        settings = factory_settings.load_settings(self.config_path, environ={})
        result = factory_settings.initialize_directories(settings)
        self.assertEqual(5, len(result["slot_environment_files"]))
        contents = [Path(path).read_text(encoding="utf-8") for path in result["slot_environment_files"]]
        self.assertTrue(all("GO_FACTORY_STATE_ROOT" in item for item in contents))
        self.assertEqual(5, len({
            next(line for line in item.splitlines() if "GO_FACTORY_RUNS_ROOT" in line)
            for item in contents
        }))
        self.assertFalse(any("SUPER_RELAY_KEY" in item for item in contents))

    def test_detects_native_linux_and_wsl2_separately(self) -> None:
        self.assertEqual(
            factory_settings.detect_runtime_profile(
                {}, platform_name="Linux", osrelease="6.8.0-generic"
            ),
            "linux",
        )
        self.assertEqual(
            factory_settings.detect_runtime_profile(
                {"WSL_DISTRO_NAME": "Ubuntu"},
                platform_name="Linux",
                osrelease="5.15.0-microsoft-standard-WSL2",
            ),
            "wsl2",
        )

    def test_rejects_overlapping_roots(self) -> None:
        paths = dict(self.paths)
        paths["runs_root"] = str(Path(paths["state_root"]) / "runs")
        self.write_config(paths=paths)
        with self.assertRaisesRegex(factory_settings.SettingsError, "嵌套"):
            factory_settings.load_settings(self.config_path, environ={})

    def test_rejects_workspace_inside_harness(self) -> None:
        paths = dict(self.paths)
        paths["workspace_root"] = str(ROOT / ".unsafe-task-workspaces")
        self.write_config(paths=paths)
        with self.assertRaisesRegex(factory_settings.SettingsError, "Harness"):
            factory_settings.load_settings(self.config_path, environ={})

    def test_initialization_and_status_are_offline_and_hash_bound(self) -> None:
        settings = factory_settings.load_settings(self.config_path, environ={})
        initialized = factory_settings.initialize_directories(settings)
        self.assertTrue(initialized["ok"])
        self.assertEqual(initialized["deployment"]["model_invocations"], 0)
        status = factory_settings.deployment_status(settings)
        self.assertTrue(status["ok"])
        self.assertEqual(status["processes_started_by_deploy_skeleton"], 0)
        self.assertTrue(all(item["ready"] for item in status["roots"].values()))

    def test_preflight_only_resolves_executable_paths(self) -> None:
        settings = factory_settings.load_settings(self.config_path, environ={})
        looked_up: list[str] = []

        def finder(name: str) -> str:
            looked_up.append(name)
            return f"/verified-tools/{name}"

        result = factory_settings.preflight_report(settings, executable_finder=finder)
        self.assertEqual(
            looked_up, ["python3", "git", "docker", "bwrap", "codex", "node"]
        )
        self.assertEqual(result["model_invocations"], 0)

    def test_deploy_entry_renders_environment_without_model_or_secret(self) -> None:
        environment = os.environ.copy()
        environment.update({
            "GO_FACTORY_CONFIG": str(self.config_path),
            "SUPER_RELAY_KEY": "must-not-leak",
        })
        result = subprocess.run(
            [sys.executable, str(ROOT / "ops" / "deploy.py"), "render-env"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            env=environment,
            timeout=30,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("GO_FACTORY_CONTROLLER_SLOTS=5", result.stdout)
        self.assertIn("GO_FACTORY_TASK_AGENT_SLOTS=5", result.stdout)
        self.assertIn("GO_FACTORY_DOCKER_SLOTS=5", result.stdout)
        self.assertIn("GO_FACTORY_RELAY_REQUEST_INTERVAL_SECONDS=0", result.stdout)
        self.assertNotIn("SUPER_RELAY_KEY", result.stdout)
        self.assertNotIn("must-not-leak", result.stdout)

    def test_factory_runtime_consumes_deployment_paths_and_remote(self) -> None:
        settings = factory_settings.load_settings(self.config_path, environ={})
        environment = {**os.environ, **settings.slot_environment(3)}
        result = subprocess.run(
            [
                sys.executable,
                "-c",
                (
                    "import json, factory; "
                    "print(json.dumps({'state':str(factory.STATE),'runs':str(factory.RUNS),"
                    "'aggregate':str(factory.DELIVERY_RUNS_ROOT),"
                    "'remote':factory.configured_publication_remote()}))"
                ),
            ],
            cwd=ROOT,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            env=environment,
            timeout=30,
            check=False,
        )
        self.assertEqual(0, result.returncode, result.stderr)
        observed = json.loads(result.stdout)
        self.assertEqual(observed["state"], str(settings.paths.state_root))
        self.assertTrue(observed["runs"].endswith("test-srv-01-slot-03"))
        self.assertEqual(observed["aggregate"], str(settings.paths.runs_root))
        self.assertEqual(observed["remote"], factory_settings.DEFAULT_PUBLICATION_REMOTE)

    def test_example_declares_server_defaults(self) -> None:
        example = json.loads(
            (ROOT / "config" / "deployment.example.json").read_text(encoding="utf-8")
        )
        self.assertEqual(example["concurrency"]["controller_slots"], 5)
        self.assertEqual(example["concurrency"]["task_agent_slots"], 5)
        self.assertEqual(example["concurrency"]["docker_slots"], 5)
        self.assertEqual(example["concurrency"]["task_agent_launch_cooldown_seconds"], 0)
        self.assertEqual(example["concurrency"]["relay_request_interval_seconds"], 0)
        self.assertEqual(example["publication"]["remote"], factory_settings.DEFAULT_PUBLICATION_REMOTE)
        self.assertEqual(
            factory_settings.DEFAULT_PUBLICATION_REMOTE,
            "git@github.com:Hulalalalalalalalalalala/Go_task.git",
        )
        self.assertEqual(
            example["delivery"]["template"],
            "/etc/go-data-factory/Goleta-Go 专项数据生产.xlsx",
        )


if __name__ == "__main__":
    unittest.main()
