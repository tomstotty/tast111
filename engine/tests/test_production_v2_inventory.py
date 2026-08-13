from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from production_v2.inventory import (
    InventoryError,
    TaskInventory,
    evaluate_authoring_candidate,
    load_authoring_policy,
)


ROOT = Path(__file__).resolve().parents[1]


class StaticInventoryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name) / "inventory"
        self.inventory = TaskInventory(self.root)
        self.authoring_policy = load_authoring_policy(
            ROOT / "config" / "windows-offline-authoring-policy.json"
        )

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def _register(self, index: int, repo: str, *, license_spdx: str = "MIT") -> str:
        base = f"{index * 2 + 1:040x}"
        fix = f"{index * 2 + 2:040x}"
        slot = self.inventory.register_candidate(
            repository=repo,
            base_commit=base,
            fix_commit=fix,
            parent_count=1,
            title=f"Windows 原生缺陷 {index}",
            task_type="bugfix",
            bug_category="other",
            repeat=2,
            evidence={
                "windows_compatibility": {
                    "schema_version": 1,
                    "kind": "windows_candidate_decision",
                    "target_os": "windows",
                    "decision": "accepted",
                    "eligible": True,
                    "candidate": {
                        "repository": repo,
                        "base_commit": base,
                        "fix_commit": fix,
                    },
                    "evidence_sha256": "c" * 64,
                    "policy_sha256": "d" * 64,
                },
                "authoring_policy": evaluate_authoring_candidate(
                    repository=repo,
                    base_commit=base,
                    fix_commit=fix,
                    license_spdx=license_spdx,
                    license_evidence_sha256="e" * 64,
                    policy=self.authoring_policy,
                ),
            },
        )
        return slot.task_id

    def test_migrated_policy_keeps_history_and_license_scope(self) -> None:
        policy = self.authoring_policy
        self.assertEqual({"charmbracelet"}, set(policy.excluded_repository_owners))
        self.assertEqual(12, len(policy.excluded_repositories))
        self.assertEqual(7, len(policy.excluded_commits))
        self.assertEqual(
            {"Apache-2.0", "BSD-2-Clause", "BSD-3-Clause", "ISC", "MIT", "MPL-2.0"},
            set(policy.approved_license_spdx),
        )
        self.assertIn("https://github.com/spf13/cobra", policy.excluded_repositories)
        self.assertIn(
            (
                "https://github.com/shopspring/decimal",
                "400829b4bf08b784ab60ce5598c3fafb3ce36e35",
            ),
            policy.excluded_commits,
        )

    def test_history_and_license_decisions_are_bound_before_registration(self) -> None:
        self.inventory.initialize(2)
        with self.assertRaisesRegex(InventoryError, "不满足冻结"):
            self._register(1, "https://github.com/spf13/cobra")
        with self.assertRaisesRegex(InventoryError, "不满足冻结"):
            self._register(2, "https://github.com/owner/new", license_spdx="GPL-3.0")

    def test_freeze_requires_every_slot_to_be_real_and_assigned(self) -> None:
        self.inventory.initialize(2)
        first = self._register(1, "https://github.com/owner/one")
        self.inventory.assign(first, "instance-01")
        with self.assertRaisesRegex(InventoryError, "未填入真实候选"):
            self.inventory.freeze()

    def test_frozen_catalog_emits_independent_instance_files(self) -> None:
        self.inventory.initialize(3)
        first = self._register(1, "https://github.com/owner/one")
        second = self._register(2, "https://github.com/owner/one")
        third = self._register(3, "https://github.com/owner/two")
        self.inventory.assign_repository(
            "https://github.com/owner/one", "instance-01"
        )
        self.inventory.assign(third, "instance-02")
        manifest = self.inventory.freeze()

        self.assertEqual(3, manifest["capacity"])
        self.assertEqual(2, manifest["controller_count"])
        self.assertEqual(2, manifest["assignments"]["instance-01"]["task_count"])
        self.assertEqual(1, manifest["assignments"]["instance-02"]["task_count"])
        assignment = json.loads(
            (self.root / "assignments" / "instance-01.json").read_text(encoding="utf-8")
        )
        self.assertEqual({first, second}, {item["task_id"] for item in assignment["tasks"]})
        with self.assertRaisesRegex(InventoryError, "已冻结"):
            self._register(4, "https://github.com/owner/three")

    def test_repository_cannot_be_split_between_instances(self) -> None:
        self.inventory.initialize(2)
        first = self._register(1, "https://github.com/owner/one")
        second = self._register(2, "https://github.com/owner/one")
        self.inventory.assign(first, "instance-01")
        with self.assertRaisesRegex(InventoryError, "另一个控制会话"):
            self.inventory.assign(second, "instance-02")

    def test_corrupted_duplicate_fix_is_rejected_on_read(self) -> None:
        self.inventory.initialize(2)
        self._register(1, "https://github.com/owner/one")
        catalog_path = self.root / "catalog.json"
        catalog = json.loads(catalog_path.read_text(encoding="utf-8"))
        catalog["slots"][1] = dict(catalog["slots"][0])
        catalog["slots"][1]["task_id"] = "go-task-0002"
        catalog["slots"][1]["sequence"] = 2
        catalog_path.write_text(json.dumps(catalog), encoding="utf-8")
        with self.assertRaisesRegex(InventoryError, "commit 不得重复"):
            self.inventory.summary()


if __name__ == "__main__":
    unittest.main()
