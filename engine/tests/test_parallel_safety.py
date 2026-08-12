from __future__ import annotations

import concurrent.futures
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock


sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import factory  # noqa: E402
from repository_catalog import (  # noqa: E402
    RepositoryCatalog,
    write_repository_lease_proof,
)


class ParallelJsonTests(unittest.TestCase):
    def test_concurrent_writers_leave_one_complete_document_and_no_shared_temp(self) -> None:
        with tempfile.TemporaryDirectory() as raw_root:
            root = Path(raw_root)
            target = root / "state.json"
            values = [
                {"writer": index, "payload": str(index) * 2000}
                for index in range(32)
            ]

            with concurrent.futures.ThreadPoolExecutor(max_workers=8) as executor:
                list(executor.map(lambda value: factory.write_json(target, value), values))

            self.assertIn(json.loads(target.read_text(encoding="utf-8")), values)
            self.assertEqual([], list(root.glob(f".{target.name}.*.tmp")))


class TaskAgentResourceLeaseTests(unittest.TestCase):
    def test_default_policy_has_five_slots_without_cross_session_stagger(self) -> None:
        with (
            mock.patch.object(factory, "load_defaults", return_value={"concurrency": {}}),
            mock.patch.dict(os.environ, {}, clear=True),
        ):
            policy = factory.task_agent_resource_policy()
        self.assertEqual(5, policy["slots"])
        self.assertEqual(0, policy["cooldown_seconds"])

    def test_default_relay_interval_adds_no_artificial_wait_and_is_configurable(self) -> None:
        with (
            mock.patch.object(factory, "load_defaults", return_value={"concurrency": {}}),
            mock.patch.dict(os.environ, {}, clear=True),
        ):
            self.assertEqual(0, factory.relay_request_interval_seconds())
        with (
            mock.patch.object(factory, "load_defaults", return_value={"concurrency": {}}),
            mock.patch.dict(
                os.environ,
                {"GO_FACTORY_RELAY_REQUEST_INTERVAL_SECONDS": "90"},
                clear=True,
            ),
        ):
            self.assertEqual(90, factory.relay_request_interval_seconds())

    def test_default_capacity_allows_five_independent_leases(self) -> None:
        with tempfile.TemporaryDirectory() as raw_root, (
            mock.patch.object(factory, "STATE", Path(raw_root) / "state")
        ), mock.patch.object(
            factory, "load_defaults", return_value={"concurrency": {}}
        ), mock.patch.dict(
            os.environ,
            {"GO_FACTORY_TASK_AGENT_LAUNCH_COOLDOWN_SECONDS": "0"},
            clear=True,
        ):
            leases = [
                factory.acquire_task_agent_resource_lease(
                    f"run-{index}", execution_timeout_seconds=30, wait_seconds=0
                )
                for index in range(5)
            ]
            try:
                self.assertEqual([0, 1, 2, 3, 4], [lease["slot"] for lease in leases])
                self.assertTrue(all(lease["slot_count"] == 5 for lease in leases))
                with self.assertRaisesRegex(factory.FactoryError, "并发额度暂不可用"):
                    factory.acquire_task_agent_resource_lease(
                        "run-six", execution_timeout_seconds=30, wait_seconds=0
                    )
            finally:
                for lease in leases:
                    factory.release_resource_lease(lease)

    def test_zero_cooldown_ignores_stale_launch_limiter_row(self) -> None:
        with tempfile.TemporaryDirectory() as raw_root, (
            mock.patch.object(factory, "STATE", Path(raw_root) / "state")
        ), mock.patch.object(
            factory,
            "load_defaults",
            return_value={
                "concurrency": {
                    "task_agent_slots": 5,
                    "task_agent_launch_cooldown_seconds": 0,
                    "task_agent_lease_grace_seconds": 30,
                }
            },
        ), mock.patch.dict(
            os.environ,
            {
                "GO_FACTORY_TASK_AGENT_LAUNCH_COOLDOWN_SECONDS": "0",
                "GO_FACTORY_TASK_AGENT_SLOT_WAIT_SECONDS": "0",
            },
            clear=True,
        ):
            connection = factory.queue_connection()
            try:
                connection.execute(
                    """
                    INSERT OR REPLACE INTO resource_rate_limits(
                        resource, next_allowed_at, updated_at
                    )
                    VALUES ('task_agent_launch', ?, ?)
                    """,
                    (10**12, 1.0),
                )
                connection.commit()
            finally:
                connection.close()

            lease = factory.acquire_task_agent_resource_lease(
                "run-after-pacing-migration",
                execution_timeout_seconds=30,
                wait_seconds=0,
            )
            try:
                self.assertEqual(0, lease["slot"])
                self.assertEqual(0, lease["launch_cooldown_seconds"])
            finally:
                factory.release_resource_lease(lease)

    def test_single_global_slot_prevents_parallel_cli_launches(self) -> None:
        with tempfile.TemporaryDirectory() as raw_root, mock.patch.object(
            factory, "STATE", Path(raw_root) / "state"
        ), mock.patch.object(
            factory,
            "load_defaults",
            return_value={
                "concurrency": {
                    "task_agent_slots": 1,
                    "task_agent_launch_cooldown_seconds": 0,
                    "task_agent_lease_grace_seconds": 30,
                }
            },
        ), mock.patch.dict(
            os.environ,
            {
                "GO_FACTORY_TASK_AGENT_SLOTS": "1",
                "GO_FACTORY_TASK_AGENT_LAUNCH_COOLDOWN_SECONDS": "0",
                "GO_FACTORY_TASK_AGENT_LEASE_GRACE_SECONDS": "30",
            },
            clear=True,
        ):
            first = factory.acquire_task_agent_resource_lease(
                "run-one", execution_timeout_seconds=30, wait_seconds=0
            )
            with self.assertRaisesRegex(factory.FactoryError, "并发额度暂不可用"):
                factory.acquire_task_agent_resource_lease(
                    "run-two", execution_timeout_seconds=30, wait_seconds=0
                )
            factory.release_resource_lease(first)
            second = factory.acquire_task_agent_resource_lease(
                "run-two", execution_timeout_seconds=30, wait_seconds=0
            )
            self.assertEqual(0, second["slot"])
            self.assertEqual(1, second["slot_count"])
            factory.release_resource_lease(second)


class WorkerLeaseTests(unittest.TestCase):
    def test_expired_job_is_recovered_with_new_fencing_token(self) -> None:
        with tempfile.TemporaryDirectory() as raw_root, mock.patch.object(
            factory, "STATE", Path(raw_root) / "state"
        ), mock.patch.object(
            factory,
            "load_defaults",
            return_value={
                "concurrency": {
                    "job_lease_seconds": 30,
                    "job_heartbeat_seconds": 1,
                }
            },
        ):
            connection = factory.queue_connection()
            try:
                connection.execute(
                    """
                    INSERT INTO jobs(sample_id, bug_id, task_type, manifest_path, status, updated_at)
                    VALUES ('sample-one', 'bug-one', 'bugfix', 'manifest.json', 'pending', ?)
                    """,
                    (factory.utc_now(),),
                )
                connection.commit()
                old = factory.claim_next_job(
                    connection, worker_id="worker-one", lease_seconds=30
                )
                connection.execute(
                    "UPDATE jobs SET lease_expires_at=0 WHERE sample_id='sample-one'"
                )
                connection.commit()

                recovered = factory.claim_next_job(
                    connection, worker_id="worker-two", lease_seconds=30
                )

                self.assertEqual(1, recovered["resume_required"])
                self.assertGreater(recovered["fencing_token"], old["fencing_token"])
                with self.assertRaisesRegex(factory.FactoryError, "所有权已丢失"):
                    factory.finish_claimed_job(connection, old, "failed", error="stale")
                factory.finish_claimed_job(
                    connection,
                    recovered,
                    "awaiting_controller_review",
                    result={"workflow_state": "awaiting_controller_review"},
                )
            finally:
                connection.close()

    def test_campaign_bound_job_is_only_claimable_by_current_catalog_owner(self) -> None:
        with tempfile.TemporaryDirectory() as raw_root:
            state = Path(raw_root) / "shared-state"
            url = "https://github.com/example/queue-library"
            base = "1" * 40
            fix = "2" * 40
            policy = {
                "source_policy": {
                    "repository_claim_scope": "campaign",
                    "require_repository_campaign_binding": True,
                },
                "concurrency": {
                    "job_lease_seconds": 30,
                    "job_heartbeat_seconds": 1,
                },
            }
            with (
                mock.patch.object(factory, "STATE", state),
                mock.patch.object(factory, "load_defaults", return_value=policy),
                mock.patch.object(factory, "ensure_slot_clean_before_next_sample"),
                mock.patch.dict(
                    os.environ, {"GO_FACTORY_INSTANCE_ID": "slot-01"}, clear=True
                ),
            ):
                catalog = RepositoryCatalog(state / "control.sqlite3")
                catalog.register(url)
                lease = catalog.claim("slot-01", key_or_url=url)
                catalog.freeze_scan(lease, "a" * 40, [{
                    "fix_sha": fix,
                    "base_sha": base,
                    "changed_paths": ["x.go", "x_test.go"],
                }])
                proof = state / "repository-leases" / "slot-01.json"
                write_repository_lease_proof(proof, lease)
                manifest = state / "manifest.json"
                factory.write_json(manifest, {"source": {
                    "upstream_repo": url,
                    "repository_campaign_id": lease.campaign_id,
                    "base_commit": base,
                    "fix_commit": fix,
                }})
                attestation = factory.verify_repository_campaign_lease(
                    factory.load_json(manifest)
                )
                self.assertIsNotNone(attestation)
                connection = factory.queue_connection()
                try:
                    connection.execute(
                        """
                        INSERT INTO jobs(
                            sample_id, bug_id, task_type, manifest_path, status, updated_at,
                            repository_repo_key, repository_campaign_id,
                            repository_enqueued_owner, repository_enqueued_fencing_token,
                            repository_enqueued_token_sha256
                        ) VALUES (?, ?, ?, ?, 'pending', ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            "sample-bound", "bug-bound", "bugfix", str(manifest),
                            factory.utc_now(), attestation["repo_key"],
                            attestation["campaign_id"], attestation["owner"],
                            attestation["fencing_token"],
                            attestation["lease_token_sha256"],
                        ),
                    )
                    connection.commit()
                    with mock.patch.dict(
                        os.environ, {"GO_FACTORY_INSTANCE_ID": "slot-02"}, clear=True
                    ):
                        self.assertIsNone(factory.claim_next_job(
                            connection, worker_id="worker-two",
                            repository_owner="slot-02", lease_seconds=30,
                        ))
                    claimed = factory.claim_next_job(
                        connection, worker_id="worker-one",
                        repository_owner="slot-01", lease_seconds=30,
                    )
                    self.assertIsNotNone(claimed)
                    self.assertEqual("slot-01", claimed["repository_claim_owner"])
                    self.assertEqual(
                        lease.fencing_token,
                        claimed["repository_claim_fencing_token"],
                    )
                finally:
                    connection.close()


if __name__ == "__main__":
    unittest.main()
