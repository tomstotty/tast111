from __future__ import annotations

import concurrent.futures
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import factory


class DockerResourcePolicyTests(unittest.TestCase):
    def test_default_is_five_docker_slots(self) -> None:
        with (
            mock.patch.object(factory, "DEPLOYMENT_SETTINGS", None),
            mock.patch.object(factory, "load_defaults", return_value={"concurrency": {}}),
            mock.patch.dict(os.environ, {}, clear=True),
        ):
            self.assertEqual(5, factory.docker_resource_policy()["slots"])

    def test_deployment_settings_supply_docker_slot_count(self) -> None:
        deployment = SimpleNamespace(
            concurrency=SimpleNamespace(docker_slots=3),
        )
        with (
            mock.patch.object(factory, "DEPLOYMENT_SETTINGS", deployment),
            mock.patch.object(factory, "load_defaults", return_value={"concurrency": {}}),
            mock.patch.dict(os.environ, {}, clear=True),
        ):
            self.assertEqual(3, factory.docker_resource_policy()["slots"])

    def test_environment_override_has_priority(self) -> None:
        deployment = SimpleNamespace(
            concurrency=SimpleNamespace(docker_slots=3),
        )
        with (
            mock.patch.object(factory, "DEPLOYMENT_SETTINGS", deployment),
            mock.patch.object(factory, "load_defaults", return_value={"concurrency": {}}),
            mock.patch.dict(os.environ, {"GO_FACTORY_DOCKER_SLOTS": "4"}, clear=True),
        ):
            self.assertEqual(4, factory.docker_resource_policy()["slots"])


class DockerResourceConcurrencyTests(unittest.TestCase):
    def test_explicit_two_slot_limit_caps_four_commands(self) -> None:
        with tempfile.TemporaryDirectory() as raw_root:
            root = Path(raw_root)
            state = root / "state"
            workspace = root / "workspace"
            workspace.mkdir()
            # 在启动并发线程前建好 SQLite schema，使测试只聚焦槽位争用。
            with mock.patch.object(factory, "STATE", state):
                connection = factory.queue_connection()
                connection.close()

            lock = threading.Lock()
            two_started = threading.Event()
            release = threading.Event()
            active = 0
            started = 0
            maximum_active = 0

            def simulated_process(args, **_kwargs):
                nonlocal active, started, maximum_active
                self.assertEqual(["docker", "run"], args[:2])
                with lock:
                    active += 1
                    started += 1
                    maximum_active = max(maximum_active, active)
                    if started >= 2:
                        two_started.set()
                if not release.wait(5):
                    raise AssertionError("模拟 Docker 命令等待超时")
                with lock:
                    active -= 1
                return {
                    "args": args,
                    "started_at": factory.utc_now(),
                    "finished_at": factory.utc_now(),
                    "returncode": 0,
                    "stdout": "",
                    "stderr": "",
                    "timed_out": False,
                    "duration_seconds": 0,
                }

            defaults = {
                "command_timeout_seconds": 30,
                "concurrency": {"docker_slots": 2},
            }
            environment = {
                "GO_FACTORY_DOCKER_SLOTS": "2",
                "GO_FACTORY_DOCKER_SLOT_WAIT_SECONDS": "5",
            }
            with (
                mock.patch.object(factory, "STATE", state),
                mock.patch.object(factory, "DEPLOYMENT_SETTINGS", None),
                mock.patch.object(factory, "load_defaults", return_value=defaults),
                mock.patch.object(factory, "run_process", side_effect=simulated_process),
                mock.patch.dict(os.environ, environment, clear=True),
                concurrent.futures.ThreadPoolExecutor(max_workers=4) as executor,
            ):
                futures = [
                    executor.submit(
                        factory.command_in_runner,
                        "go test ./...",
                        workspace,
                        {
                            "type": "docker",
                            "image": "example.invalid/go:local",
                            "network": "none",
                            "timeout_seconds": 30,
                        },
                        allow_host_exec=False,
                    )
                    for _ in range(4)
                ]
                self.assertTrue(two_started.wait(5))
                time.sleep(0.2)
                with lock:
                    self.assertEqual(2, started)
                    self.assertEqual(2, active)
                    self.assertEqual(2, maximum_active)
                release.set()
                results = [future.result(timeout=5) for future in futures]

            self.assertEqual(2, maximum_active)
            self.assertEqual(4, started)
            self.assertTrue(
                all(result["docker_resource_lease"]["released"] for result in results)
            )
            self.assertTrue(
                all(result["docker_resource_lease"]["slot_count"] == 2 for result in results)
            )
            with mock.patch.object(factory, "STATE", state):
                connection = factory.queue_connection()
                try:
                    remaining = connection.execute(
                        "SELECT COUNT(*) FROM resource_leases WHERE resource='docker'"
                    ).fetchone()[0]
                finally:
                    connection.close()
            self.assertEqual(0, remaining)


if __name__ == "__main__":
    unittest.main()
