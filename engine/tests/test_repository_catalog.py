from __future__ import annotations

import concurrent.futures
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock


sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from repository_catalog import (  # noqa: E402
    CatalogError,
    RepositoryCatalog,
    scan_local_git_repository,
    stable_digest,
)
from tools import repository_campaign  # noqa: E402


FIX_ONE = "1" * 40
BASE_ONE = "2" * 40
FIX_TWO = "3" * 40
BASE_TWO = "4" * 40


class RepositoryCatalogTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.catalog = RepositoryCatalog(self.root / "control.sqlite3")
        self.url = "https://github.com/example/library"
        self.catalog.register(self.url)

    def tearDown(self) -> None:
        self.temp.cleanup()

    @staticmethod
    def candidates() -> list[dict]:
        return [
            {"fix_sha": FIX_ONE, "base_sha": BASE_ONE, "changed_paths": ["a.go", "a_test.go"]},
            {"fix_sha": FIX_TWO, "base_sha": BASE_TWO, "changed_paths": ["b.go", "b_test.go"]},
        ]

    def test_one_claim_can_finish_multiple_commits_then_repository_is_permanently_exhausted(self) -> None:
        lease = self.catalog.claim("slot-01", key_or_url=self.url)
        with self.assertRaisesRegex(CatalogError, "另一控制会话"):
            self.catalog.claim("slot-02", key_or_url=self.url)

        repository = self.catalog.freeze_scan(lease, "a" * 40, self.candidates())
        self.assertEqual("active", repository["status"])
        self.catalog.set_candidate_status(
            lease, FIX_ONE, "accepted", reason="已通过完整验收", sample_id="bugfix_library_001"
        )
        self.catalog.set_candidate_status(
            lease, FIX_TWO, "rejected", reason="无法稳定复现"
        )

        completion = self.catalog.complete(lease)

        self.assertEqual("exhausted", completion["status"])
        self.assertEqual(2, completion["candidate_count"])
        self.assertEqual(1, completion["candidate_terminal_counts"]["accepted"])
        self.assertEqual(1, completion["candidate_terminal_counts"]["rejected"])
        with self.assertRaisesRegex(CatalogError, "耗尽或排除"):
            self.catalog.claim("slot-01", key_or_url=self.url)

    def test_registration_policy_excludes_historical_repository_before_claim(self) -> None:
        url = "https://github.com/ShopSpring/Decimal"
        reason = repository_campaign.configured_repository_exclusion_reason(url)

        registered = self.catalog.register(url, excluded_reason=reason)

        self.assertEqual("excluded", registered["status"])
        self.assertIn("历史仓库", registered["terminal_reason"])
        with self.assertRaisesRegex(CatalogError, "耗尽或排除"):
            self.catalog.claim("slot-01", key_or_url=url)

    def test_registration_policy_excludes_configured_owner(self) -> None:
        reason = repository_campaign.configured_repository_exclusion_reason(
            "https://github.com/CharmBracelet/BubbleTea"
        )
        self.assertIn("GitHub owner", reason or "")

    def test_registration_policy_allows_new_repository(self) -> None:
        self.assertIsNone(
            repository_campaign.configured_repository_exclusion_reason(
                "https://github.com/example/new-library"
            )
        )

    def test_repository_cannot_complete_with_unclassified_candidate(self) -> None:
        lease = self.catalog.claim("slot-01", key_or_url=self.url)
        self.catalog.freeze_scan(lease, "a" * 40, self.candidates())
        self.catalog.set_candidate_status(lease, FIX_ONE, "ineligible", reason="不满足测试增量要求")

        with self.assertRaisesRegex(CatalogError, "未进入终态"):
            self.catalog.complete(lease)

    def test_controller_can_auditably_recover_only_ineligible_calibration_misclassification(self) -> None:
        lease = self.catalog.claim("slot-01", key_or_url=self.url)
        self.catalog.freeze_scan(lease, "a" * 40, self.candidates())
        old_reason = "批处理只记录了一轮 panic，误判为复现不足"
        new_reason = "可恢复的技术校准拒绝：等待单容器内二十个独立测试进程"
        self.catalog.set_candidate_status(lease, FIX_ONE, "ineligible", reason=old_reason)

        recovered = self.catalog.recover_technical_calibration(
            lease, FIX_ONE, reason=new_reason
        )

        self.assertEqual("failed", recovered["status"])
        self.assertEqual(new_reason, recovered["terminal_reason"])
        events = self.catalog.candidate_status_events(self.url, FIX_ONE)
        self.assertEqual(1, len(events))
        self.assertEqual("ineligible", events[0]["previous_status"])
        self.assertEqual("failed", events[0]["new_status"])
        self.assertEqual(old_reason, events[0]["previous_reason"])
        self.assertEqual(new_reason, events[0]["reason"])
        with self.assertRaisesRegex(CatalogError, "未进入终态"):
            self.catalog.complete(lease)
        with self.assertRaisesRegex(CatalogError, "只允许撤销当前 ineligible"):
            self.catalog.recover_technical_calibration(lease, FIX_ONE, reason=new_reason)

    def test_technical_calibration_recovery_cannot_reopen_accepted_or_rejected(self) -> None:
        lease = self.catalog.claim("slot-01", key_or_url=self.url)
        self.catalog.freeze_scan(lease, "a" * 40, self.candidates())
        self.catalog.set_candidate_status(lease, FIX_ONE, "accepted", reason="已验收")
        self.catalog.set_candidate_status(lease, FIX_TWO, "rejected", reason="语义拒收")

        for fix_sha in (FIX_ONE, FIX_TWO):
            with self.assertRaisesRegex(CatalogError, "只允许撤销当前 ineligible"):
                self.catalog.recover_technical_calibration(
                    lease, fix_sha, reason="不得恢复"
                )

    def test_repeated_live_claim_is_idempotent_and_does_not_overwrite_proof(self) -> None:
        old = self.catalog.claim("slot-01", key_or_url=self.url)
        current = self.catalog.claim("slot-01", key_or_url=self.url)
        self.assertEqual(old, current)
        self.catalog.heartbeat(current)

    def test_owner_cannot_hold_two_live_campaigns(self) -> None:
        second_url = "https://github.com/example/second-library"
        self.catalog.register(second_url)
        self.catalog.claim("slot-01", key_or_url=self.url)
        with self.assertRaisesRegex(CatalogError, "另一个有效"):
            self.catalog.claim("slot-01", key_or_url=second_url)

    def test_concurrent_same_owner_claims_leave_exactly_one_campaign(self) -> None:
        second_url = "https://github.com/example/second-library"
        self.catalog.register(second_url)
        barrier = threading.Barrier(2)

        def attempt(url: str):
            barrier.wait(timeout=5)
            try:
                return self.catalog.claim("slot-01", key_or_url=url)
            except CatalogError as exc:
                return str(exc)

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
            outcomes = list(executor.map(attempt, (self.url, second_url)))
        leases = [item for item in outcomes if not isinstance(item, str)]
        failures = [item for item in outcomes if isinstance(item, str)]
        self.assertEqual(1, len(leases))
        self.assertEqual(1, len(failures))
        self.assertIn("另一个有效", failures[0])

    def test_expired_leased_campaign_is_taken_over_without_new_campaign(self) -> None:
        with mock.patch("repository_catalog.time.time", return_value=1_000.0):
            old = self.catalog.claim("slot-01", key_or_url=self.url, lease_seconds=30)

        with mock.patch("repository_catalog.time.time", return_value=1_010.0):
            with self.assertRaisesRegex(CatalogError, "另一控制会话"):
                self.catalog.claim("slot-02", key_or_url=self.url, lease_seconds=30)

        with mock.patch("repository_catalog.time.time", return_value=1_031.0):
            recovered = self.catalog.claim(
                "slot-02", key_or_url=self.url, lease_seconds=30
            )

        self.assertEqual(old.campaign_id, recovered.campaign_id)
        self.assertEqual(old.fencing_token + 1, recovered.fencing_token)
        self.assertEqual("slot-02", self.catalog.repository(self.url)["lease_owner"])
        self.assertEqual("leased", self.catalog.repository(self.url)["status"])

    def test_expired_active_campaign_preserves_frozen_inventory_and_fences_old_owner(self) -> None:
        with mock.patch("repository_catalog.time.time", return_value=2_000.0):
            old = self.catalog.claim("slot-01", key_or_url=self.url, lease_seconds=30)
            frozen = self.catalog.freeze_scan(old, "a" * 40, self.candidates())
            self.catalog.set_candidate_status(old, FIX_ONE, "running")
            inventory_before = self.catalog.candidates(self.url)
            inventory_sha_before = stable_digest(inventory_before)

        with mock.patch("repository_catalog.time.time", return_value=2_010.0):
            with self.assertRaisesRegex(CatalogError, "另一控制会话"):
                self.catalog.claim("slot-02", key_or_url=self.url, lease_seconds=30)

        with mock.patch("repository_catalog.time.time", return_value=2_031.0):
            recovered = self.catalog.claim(
                "slot-02", key_or_url=self.url, lease_seconds=30
            )
            inventory_after_recovery = self.catalog.candidates(self.url)
            with self.assertRaisesRegex(CatalogError, "fencing token"):
                self.catalog.heartbeat(old)
            stale_manifest = {"source": {
                "upstream_repo": self.url,
                "repository_campaign_id": old.campaign_id,
                "base_commit": BASE_ONE,
                "fix_commit": FIX_ONE,
            }}
            self.assertTrue(any(
                "fencing token" in error
                for error in self.catalog.manifest_claim_errors(
                    stale_manifest, lease=old, expected_owner="slot-01"
                )
            ))
            self.catalog.set_candidate_status(
                recovered, FIX_ONE, "accepted", reason="恢复后完成验收",
                sample_id="bugfix_library_001",
            )

        repository = self.catalog.repository(self.url)
        inventory_after_takeover = self.catalog.candidates(self.url)
        # 接管本身不得重扫、重建或丢失冻结清单。
        self.assertEqual(inventory_before, inventory_after_recovery)
        self.assertEqual(inventory_sha_before, stable_digest(inventory_after_recovery))
        # 唯一的 inventory 变化是新 owner 持有 fencing token 后显式完成了 FIX_ONE。
        expected_after = [dict(item) for item in inventory_before]
        expected_after[0]["status"] = "accepted"
        expected_after[0]["terminal_reason"] = "恢复后完成验收"
        expected_after[0]["sample_id"] = "bugfix_library_001"
        expected_after[0]["updated_at"] = 2_031.0
        self.assertEqual(expected_after, inventory_after_takeover)
        self.assertNotEqual(inventory_sha_before, stable_digest(inventory_after_takeover))
        self.assertEqual("active", repository["status"])
        self.assertTrue(repository["scan_complete"])
        self.assertEqual(frozen["scan_head_sha"], repository["scan_head_sha"])
        self.assertEqual(frozen["scan_scope_sha256"], repository["scan_scope_sha256"])
        self.assertEqual(old.campaign_id, recovered.campaign_id)
        self.assertEqual(old.fencing_token + 1, recovered.fencing_token)

    def test_implicit_claim_recovers_expired_active_campaign_before_new_queue(self) -> None:
        second_url = "https://github.com/example/second-library"
        with mock.patch("repository_catalog.time.time", return_value=3_000.0):
            old = self.catalog.claim("slot-01", key_or_url=self.url, lease_seconds=30)
            self.catalog.freeze_scan(old, "a" * 40, self.candidates())
            self.catalog.register(second_url)

        with mock.patch("repository_catalog.time.time", return_value=3_031.0):
            recovered = self.catalog.claim("slot-02", lease_seconds=30)

        self.assertEqual(old.repo_key, recovered.repo_key)
        self.assertEqual(old.campaign_id, recovered.campaign_id)
        self.assertEqual("queued", self.catalog.repository(second_url)["status"])

    def test_five_controllers_racing_expired_campaign_yield_one_new_owner(self) -> None:
        with mock.patch("repository_catalog.time.time", return_value=4_000.0):
            old = self.catalog.claim("slot-01", key_or_url=self.url, lease_seconds=30)
            self.catalog.freeze_scan(old, "a" * 40, self.candidates())

        barrier = threading.Barrier(5)

        def attempt(owner: str):
            barrier.wait(timeout=5)
            try:
                return self.catalog.claim(owner, key_or_url=self.url, lease_seconds=30)
            except CatalogError as exc:
                return str(exc)

        with (
            mock.patch("repository_catalog.time.time", return_value=4_031.0),
            concurrent.futures.ThreadPoolExecutor(max_workers=5) as executor,
        ):
            outcomes = list(executor.map(attempt, [f"slot-{index:02d}" for index in range(2, 7)]))

        leases = [item for item in outcomes if not isinstance(item, str)]
        failures = [item for item in outcomes if isinstance(item, str)]
        self.assertEqual(1, len(leases))
        self.assertEqual(4, len(failures))
        self.assertTrue(all("另一控制会话" in item for item in failures))
        self.assertEqual(old.campaign_id, leases[0].campaign_id)
        self.assertEqual(old.fencing_token + 1, leases[0].fencing_token)
        repository = self.catalog.repository(self.url)
        self.assertEqual(leases[0].owner, repository["lease_owner"])
        self.assertEqual(leases[0].fencing_token, repository["fencing_token"])
        self.assertEqual("active", repository["status"])

    def test_manifest_claim_allows_same_campaign_but_only_frozen_commits(self) -> None:
        lease = self.catalog.claim("slot-01", key_or_url=self.url)
        self.catalog.freeze_scan(lease, "a" * 40, self.candidates())
        manifest = {
            "source": {
                "upstream_repo": self.url,
                "repository_campaign_id": lease.campaign_id,
                "base_commit": BASE_ONE,
                "fix_commit": FIX_ONE,
            }
        }
        self.assertEqual(
            [],
            self.catalog.manifest_claim_errors(
                manifest, lease=lease, expected_owner="slot-01"
            ),
        )
        self.assertTrue(
            any(
                "不属于当前 slot" in error
                for error in self.catalog.manifest_claim_errors(
                    manifest, lease=lease, expected_owner="slot-02"
                )
            )
        )
        manifest["source"]["repository_campaign_id"] = "repo-other"
        self.assertIn(
            "repository_campaign_id 与中心仓库租约不一致",
            self.catalog.manifest_claim_errors(manifest),
        )


class RepositoryScannerTests(unittest.TestCase):
    def test_scanner_returns_parent_d_for_fix_c_with_production_and_test_delta(self) -> None:
        with tempfile.TemporaryDirectory() as raw_root:
            root = Path(raw_root)
            subprocess.run(["git", "init", "-q", str(root)], check=True)
            subprocess.run(["git", "config", "user.name", "Fixture Maintainer"], cwd=root, check=True)
            subprocess.run(["git", "config", "user.email", "fixture@example.invalid"], cwd=root, check=True)
            (root / "go.mod").write_text("module example.test/catalog\n\ngo 1.22\n", encoding="utf-8")
            (root / "value.go").write_text("package catalog\n\nfunc Value() int { return 1 }\n", encoding="utf-8")
            (root / "value_test.go").write_text("package catalog\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=root, check=True)
            subprocess.run(["git", "commit", "-qm", "base"], cwd=root, check=True)
            base = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip()
            (root / "value.go").write_text("package catalog\n\nfunc Value() int { return 2 }\n", encoding="utf-8")
            (root / "value_test.go").write_text(
                "package catalog\n\nimport \"testing\"\n\nfunc TestValue(t *testing.T) {}\n",
                encoding="utf-8",
            )
            subprocess.run(["git", "add", "."], cwd=root, check=True)
            subprocess.run(["git", "commit", "-qm", "fix value"], cwd=root, check=True)
            fix = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip()

            inventory = scan_local_git_repository(root)

            self.assertEqual(fix, inventory["scan_head_sha"])
            self.assertEqual(1, inventory["candidate_count"])
            self.assertEqual(base, inventory["candidates"][0]["base_sha"])
            self.assertEqual(fix, inventory["candidates"][0]["fix_sha"])
            self.assertEqual(["value_test.go"], inventory["candidates"][0]["changed_go_test_paths"])


class RepositoryCampaignCliConfigurationTests(unittest.TestCase):
    def test_default_database_is_inside_shared_state_root(self) -> None:
        with tempfile.TemporaryDirectory() as raw_root:
            state_root = Path(raw_root) / "shared-state"
            with mock.patch.dict(
                os.environ,
                {"GO_FACTORY_STATE_ROOT": str(state_root)},
                clear=True,
            ):
                database = repository_campaign.database_default()
        self.assertEqual(state_root.resolve() / "control.sqlite3", database)

    def test_default_database_never_falls_back_to_harness_tree(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=True):
            with self.assertRaisesRegex(CatalogError, "GO_FACTORY_STATE_ROOT"):
                repository_campaign.database_default()

    def test_database_environment_override_must_remain_in_shared_state(self) -> None:
        with tempfile.TemporaryDirectory() as raw_root:
            root = Path(raw_root)
            environment = {
                "GO_FACTORY_STATE_ROOT": str(root / "shared-state"),
                "GO_FACTORY_DATABASE_PATH": str(root / "private-slot" / "control.sqlite3"),
            }
            with mock.patch.dict(os.environ, environment, clear=True):
                with self.assertRaisesRegex(CatalogError, "共享 GO_FACTORY_STATE_ROOT"):
                    repository_campaign.database_default()


if __name__ == "__main__":
    unittest.main()
