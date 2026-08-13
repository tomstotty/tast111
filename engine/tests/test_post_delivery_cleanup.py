import json
import inspect
import os
import stat
import subprocess
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock
from xml.sax.saxutils import escape

import factory
from repository_catalog import RepositoryCatalog


class PostDeliveryCleanupTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.state = self.root / "state"
        self.runs = self.root / "runs"
        self.sources = self.root / "sources"
        self.temporary_root = self.root / "slot-temp"
        self.delivery = self.root / "delivery"
        self.definitions = self.root / "sample-definitions"
        for path in (
            self.state,
            self.runs,
            self.sources,
            self.temporary_root,
            self.delivery,
            self.definitions,
        ):
            path.mkdir(parents=True)
        self.original_definitions_root = os.environ.get(
            "GO_FACTORY_SAMPLE_DEFINITIONS_ROOT"
        )
        os.environ["GO_FACTORY_SAMPLE_DEFINITIONS_ROOT"] = str(self.definitions)
        self.original = {
            "STATE": factory.STATE,
            "RUNS": factory.RUNS,
            "SOURCE_ROOT": factory.SOURCE_ROOT,
            "TEMP_ROOT": factory.TEMP_ROOT,
        }
        factory.STATE = self.state
        factory.RUNS = self.runs
        factory.SOURCE_ROOT = self.sources
        factory.TEMP_ROOT = self.temporary_root
        self.sample_id = "bugfix_repo_001"
        self.run_id = "run-001"
        self.run_dir = self.runs / self.sample_id / self.run_id
        self.run_dir.mkdir(parents=True)
        self.repository = self.sources / "repo-task-001"
        self.repository.mkdir()
        (self.repository / "source.go").write_text("package repo\n", encoding="utf-8")
        self.data = {
            "sample_id": self.sample_id,
            "source": {
                "repo": str(self.repository),
                "upstream_repo": "https://github.com/acme/repo",
                "base_commit": "1" * 40,
                "fix_commit": "2" * 40,
                "repository_campaign_id": "repo-campaign-001",
            },
        }
        self._write_source_binding()

    def tearDown(self) -> None:
        for name, value in self.original.items():
            setattr(factory, name, value)
        if self.original_definitions_root is None:
            os.environ.pop("GO_FACTORY_SAMPLE_DEFINITIONS_ROOT", None)
        else:
            os.environ["GO_FACTORY_SAMPLE_DEFINITIONS_ROOT"] = (
                self.original_definitions_root
            )
        self.temporary.cleanup()

    def _write_source_binding(self) -> None:
        protected = self.state / "samples" / self.sample_id / "protected"
        protected.mkdir(parents=True)
        evidence = {
            "schema_version": 2,
            "import_method": "git-fetch",
            "production_eligible": True,
            "upstream": {
                "repository": self.data["source"]["upstream_repo"],
                "base_commit": self.data["source"]["base_commit"],
                "fix_commit": self.data["source"]["fix_commit"],
                "fix_parent": self.data["source"]["base_commit"],
            },
            "local_repository": {
                "path": str(self.repository),
                "base_commit": self.data["source"]["base_commit"],
                "fix_commit": self.data["source"]["fix_commit"],
            },
        }
        factory.write_json(protected / "source-import.json", evidence)
        digest = factory.sha256_file(protected / "source-import.json")
        self.data["source"]["source_import_evidence_sha256"] = digest
        factory.write_json(
            self.state / "samples" / self.sample_id / "prepared.json",
            {"source_provenance": {"source_import_evidence_sha256": digest}},
        )

    def _write_cleanup_acceptance_artifacts(self) -> tuple[dict, Path]:
        accepted_fields = factory.workflow_state_fields("accepted")
        factory.write_json(
            self.state / "samples" / self.sample_id / "manifest.json", self.data
        )
        factory.write_json(self.run_dir / "gate.json", {
            "sample_id": self.sample_id,
            "run_id": self.run_id,
            "decision": "accepted",
            "controller_review": {"eligible_for_publication": True},
        })
        factory.write_json(self.run_dir / "export.json", {
            "sample_id": self.sample_id,
            "delivery_status": "accepted",
            **accepted_fields,
        })
        publication_receipt = (
            self.state / "publications" / self.sample_id / self.run_id
            / "publication-push-receipt.json"
        )
        factory.write_json(publication_receipt, {"decision": "published"})
        formal_receipt = self.run_dir / "formal-export-receipt.json"
        factory.write_json(formal_receipt, {
            "sample_id": self.sample_id,
            "run_id": self.run_id,
        })
        manifest = self.state / "samples" / self.sample_id / "manifest.json"
        factory.write_json(factory.slot_lifecycle_path(), {
            "schema_version": 1,
            "slot_id": factory.controller_slot_identity(),
            "status": "cleanup_required",
            "sample_id": self.sample_id,
            "run_id": self.run_id,
            "manifest": str(manifest),
            "manifest_sha256": factory.manifest_fingerprint(self.data),
            "formal_export_receipt": str(formal_receipt),
            "formal_export_receipt_sha256": factory.sha256_file(formal_receipt),
        })
        return accepted_fields, formal_receipt

    def _populate_cleanup_targets(self, capsule_root: Path) -> Path:
        sample_state = self.state / "samples" / self.sample_id
        for name in ("baseline", "oracle", "calibration-scratch"):
            directory = sample_state / name
            directory.mkdir()
            (directory / "build.bin").write_bytes(b"compiled")
        for name in ("workspace", "tool-cache", "candidate", "verify-scratch"):
            directory = self.run_dir / name
            directory.mkdir()
            (directory / "build.bin").write_bytes(b"compiled")
        factory.write_json(
            self.run_dir / "run.json",
            {"workspace": str(self.run_dir / "workspace")},
        )
        capsule = capsule_root / self.sample_id / self.run_id
        capsule.mkdir(parents=True)
        (capsule / "cache.bin").write_bytes(b"compiled")
        slot_temp = self.temporary_root / self.sample_id
        slot_temp.mkdir()
        (slot_temp / "temp.bin").write_bytes(b"compiled")
        publication_source = (
            self.state / "publications" / self.sample_id / self.run_id / "source"
        )
        publication_source.mkdir(parents=True)
        (publication_source / "source.go").write_text("package repo\n", encoding="utf-8")
        return publication_source

    def test_cleanup_removes_only_sample_code_and_preserves_evidence(self) -> None:
        capsule_root = self.root / "capsules"
        capsule_root.mkdir()
        publication_source = self._populate_cleanup_targets(capsule_root)
        trajectory = self.run_dir / "trajectory.jsonl"
        trajectory.write_text('{"type":"thread.started"}\n', encoding="utf-8")
        formal_workbook = self.delivery / factory.FORMAL_DELIVERY_WORKBOOK_NAME
        formal_workbook.write_bytes(b"formal-workbook")
        formal_trajectory = self.delivery / factory.delivery_trajectory_name(
            self.data, self.run_dir
        )
        formal_trajectory.write_bytes(trajectory.read_bytes())
        shared_mirror = self.state / "source-catalog" / "acme-repo.git"
        shared_mirror.mkdir(parents=True)
        (shared_mirror / "mirror.bin").write_bytes(b"shared")

        preserved = [{
            "path": str(trajectory),
            "size": trajectory.stat().st_size,
            "sha256": factory.sha256_file(trajectory),
        }]
        with mock.patch.object(factory, "require_valid"), mock.patch.object(
            factory, "require_automated_source_policy"
        ), mock.patch.object(
            factory, "require_post_delivery_cleanup_preflight", return_value={"accepted": True}
        ), mock.patch.object(
            factory, "formal_export_receipt_valid", return_value={"valid": True}
        ), mock.patch.object(
            factory, "configured_task_workspace_root", return_value=capsule_root
        ), mock.patch.object(
            factory, "_cleanup_preserved_evidence", return_value=preserved
        ), mock.patch.object(
            factory, "_validate_completed_cleanup_preflight"
        ):
            result = factory.post_delivery_cleanup(self.data)

        self.assertEqual("completed", result["status"])
        self.assertGreater(result["bytes_reclaimed"], 0)
        self.assertFalse(self.repository.exists())
        self.assertFalse((capsule_root / self.sample_id).exists())
        self.assertFalse((self.temporary_root / self.sample_id).exists())
        self.assertFalse(publication_source.exists())
        self.assertFalse((self.run_dir / "workspace").exists())
        self.assertFalse((self.state / "samples" / self.sample_id / "baseline").exists())
        self.assertTrue(trajectory.is_file())
        self.assertTrue(formal_workbook.is_file())
        self.assertTrue(formal_trajectory.is_file())
        self.assertTrue(shared_mirror.is_dir())
        self.assertFalse(result["shared_docker_image_removed"])
        receipt = factory.cleanup_receipt_path(self.data, self.run_dir)
        self.assertTrue(receipt.is_file())
        self.assertTrue(all(item["after"] == {"exists": False} for item in result["targets"]))

    def test_all_targets_are_scanned_before_first_delete_and_reparse_fails_closed(self) -> None:
        capsule_root = self.root / "capsules"
        capsule_root.mkdir()
        self._populate_cleanup_targets(capsule_root)
        bad = self.run_dir / "candidate" / "bad-link"
        bad.mkdir()
        trajectory = self.run_dir / "trajectory.jsonl"
        trajectory.write_text("{}\n", encoding="utf-8")
        preserved = [{
            "path": str(trajectory),
            "size": trajectory.stat().st_size,
            "sha256": factory.sha256_file(trajectory),
        }]
        real_check = factory.is_link_or_reparse

        def fake_reparse(path: Path) -> bool:
            return Path(path) == bad or real_check(Path(path))

        with mock.patch.object(factory, "require_valid"), mock.patch.object(
            factory, "require_automated_source_policy"
        ), mock.patch.object(
            factory, "require_post_delivery_cleanup_preflight", return_value={"accepted": True}
        ), mock.patch.object(
            factory, "formal_export_receipt_valid", return_value={"valid": True}
        ), mock.patch.object(
            factory, "configured_task_workspace_root", return_value=capsule_root
        ), mock.patch.object(
            factory, "_cleanup_preserved_evidence", return_value=preserved
        ), mock.patch.object(factory, "is_link_or_reparse", side_effect=fake_reparse):
            with self.assertRaisesRegex(factory.FactoryError, "reparse"):
                factory.post_delivery_cleanup(self.data)

        self.assertTrue((self.state / "samples" / self.sample_id / "baseline").is_dir())
        self.assertTrue(self.repository.is_dir())
        self.assertFalse(factory.cleanup_receipt_path(self.data, self.run_dir).exists())

    def test_cleanup_snapshot_records_symlink_without_following_its_target(self) -> None:
        cleanup_root = self.root / "symlink-cleanup"
        cleanup_root.mkdir()
        external = self.root / "external.txt"
        external.write_text("preserve me", encoding="utf-8")
        os.chmod(external, stat.S_IRUSR)
        external_mode = stat.S_IMODE(external.stat().st_mode)
        link = cleanup_root / "generated-tool-link"
        try:
            link.symlink_to(external)
        except OSError as exc:
            self.skipTest(f"symlink unavailable: {exc}")

        snapshot = factory.cleanup_tree_snapshot(
            cleanup_root, self.root, "generated task cache"
        )
        self.assertEqual(1, snapshot["symlink_count"])
        self.assertEqual(0, snapshot["file_count"])

        def exercise_onerror(_path, *, onexc=None, onerror=None):
            callback = onexc or onerror
            self.assertIsNotNone(callback)
            callback(os.unlink, str(link), (PermissionError, PermissionError(), None))
            cleanup_root.rmdir()

        with mock.patch.object(factory.shutil, "rmtree", side_effect=exercise_onerror):
            factory.safe_remove_tree(cleanup_root, self.root)
        self.assertFalse(cleanup_root.exists())
        self.assertEqual("preserve me", external.read_text(encoding="utf-8"))
        self.assertEqual(external_mode, stat.S_IMODE(external.stat().st_mode))

    def test_completed_receipt_rejects_forged_target_and_source_binding(self) -> None:
        expected = {
            "path": str((self.root / "deleted").absolute()),
            "parent": str(self.root.absolute()),
            "categories": ["run-workspace"],
        }
        missing = {
            "exists": False,
            "file_count": 0,
            "directory_count": 0,
            "symlink_count": 0,
            "bytes": 0,
            "tree_sha256": None,
        }
        receipt = {
            "schema_version": 1,
            "flow": "maintenance",
            "stage": "post-delivery-cleanup",
            "owner": factory.stage_owner("maintenance", "post-delivery-cleanup"),
            "status": "completed",
            "started_at": "2026-08-13T00:00:00Z",
            "finished_at": "2026-08-13T00:00:01Z",
            "updated_at": "2026-08-13T00:00:01Z",
            "sample_id": self.sample_id,
            "run_id": self.run_id,
            "manifest_sha256": factory.manifest_fingerprint(self.data),
            "preflight": {},
            "source_binding": {"binding": "trusted"},
            "preserved_evidence": [],
            "targets": [{
                **expected,
                "path": str((self.root / "attacker-chosen").absolute()),
                "before": missing,
                "after": {"exists": False},
            }],
            "shared_docker_image_removed": False,
            "bytes_reclaimed": 0,
            "files_removed": 0,
        }
        receipt_path = factory.cleanup_receipt_path(self.data, self.run_dir)
        factory.write_json(receipt_path, receipt)
        with (
            mock.patch.object(factory, "_validate_preserved_evidence"),
            mock.patch.object(factory, "_validate_completed_cleanup_preflight"),
            mock.patch.object(
                factory,
                "_cleanup_target_specs",
                return_value=([expected], {"binding": "trusted"}),
            ),
        ):
            with self.assertRaisesRegex(factory.FactoryError, "target"):
                factory.validate_completed_cleanup_receipt(
                    self.data, self.run_dir, receipt
                )

        receipt["targets"][0]["path"] = expected["path"]
        receipt["source_binding"] = {"binding": "forged"}
        factory.write_json(receipt_path, receipt)
        with (
            mock.patch.object(factory, "_validate_preserved_evidence"),
            mock.patch.object(factory, "_validate_completed_cleanup_preflight"),
            mock.patch.object(
                factory,
                "_cleanup_target_specs",
                return_value=([expected], {"binding": "trusted"}),
            ),
        ):
            with self.assertRaisesRegex(factory.FactoryError, "source_binding"):
                factory.validate_completed_cleanup_receipt(
                    self.data, self.run_dir, receipt
                )

    def test_completed_receipt_rejects_link_or_reparse_receipt_identity(self) -> None:
        receipt_path = factory.cleanup_receipt_path(self.data, self.run_dir)
        factory.write_json(receipt_path, {"status": "completed"})
        real_check = factory.is_link_or_reparse

        def fake_link(path: Path) -> bool:
            return Path(path) == receipt_path or real_check(Path(path))

        with mock.patch.object(factory, "is_link_or_reparse", side_effect=fake_link):
            with self.assertRaisesRegex(factory.FactoryError, "可信普通文件"):
                factory.validate_completed_cleanup_receipt(
                    self.data, self.run_dir, {"status": "completed"}
                )

    def test_missing_active_pointer_with_operation_record_fails_closed(self) -> None:
        operation = (
            self.state / "operations" / self.sample_id / "op-orphan" / "operation.json"
        )
        factory.write_json(operation, {"sample_id": self.sample_id})
        with self.assertRaisesRegex(factory.FactoryError, "指针缺失"):
            factory.active_operation_if_present(self.data)

    def test_external_sample_definition_root_prevents_shared_source_cleanup(self) -> None:
        definitions = self.root / "task-definitions"
        other = definitions / "bugfix_repo_002"
        other.mkdir(parents=True)
        manifest = other / "manifest.json"
        factory.write_json(manifest, {
            "sample_id": "bugfix_repo_002",
            "source": {"repo": str(self.repository)},
        })
        with mock.patch.dict(
            os.environ,
            {"GO_FACTORY_SAMPLE_DEFINITIONS_ROOT": str(definitions)},
        ):
            references = factory._manifest_paths_referencing_repository(
                self.repository, self.sample_id
            )
        self.assertIn(str(manifest), references)

    def test_external_sample_definition_link_or_invalid_manifest_fails_closed(self) -> None:
        definitions = self.root / "task-definitions"
        other = definitions / "bugfix_repo_002"
        other.mkdir(parents=True)
        manifest = other / "manifest.json"
        manifest.write_text("not-json", encoding="utf-8")
        with mock.patch.dict(
            os.environ,
            {"GO_FACTORY_SAMPLE_DEFINITIONS_ROOT": str(definitions)},
        ):
            with self.assertRaisesRegex(factory.FactoryError, "JSON"):
                factory._manifest_paths_referencing_repository(
                    self.repository, self.sample_id
                )

        factory.write_json(manifest, {
            "sample_id": "bugfix_repo_002",
            "source": {"repo": str(self.sources / "other")},
        })
        real_check = factory.is_link_or_reparse

        def fake_link(path: Path) -> bool:
            return Path(path) == manifest or real_check(Path(path))

        with (
            mock.patch.dict(
                os.environ,
                {"GO_FACTORY_SAMPLE_DEFINITIONS_ROOT": str(definitions)},
            ),
            mock.patch.object(factory, "is_link_or_reparse", side_effect=fake_link),
        ):
            with self.assertRaisesRegex(factory.FactoryError, "manifest"):
                factory._manifest_paths_referencing_repository(
                    self.repository, self.sample_id
                )

    def test_manifest_migration_receipt_is_preserved_from_prepared_binding(self) -> None:
        sample = self.state / "samples" / self.sample_id
        protected = sample / "protected"
        migration = protected / "manifest-migration.json"
        factory.write_json(migration, {
            "schema_version": 1,
            "sample_id": self.sample_id,
            "previous_manifest_sha256": "a" * 64,
            "manifest_sha256": "b" * 64,
            "preparation_sha256": "c" * 64,
            "prompt_sha256": "d" * 64,
        })
        prepared_path = sample / "prepared.json"
        prepared = factory.load_json(prepared_path)
        prepared.update({
            "manifest_migration": "protected/manifest-migration.json",
            "manifest_migration_sha256": factory.sha256_file(migration),
        })
        factory.write_json(prepared_path, prepared)
        required = [
            self.run_dir / "trajectory.jsonl",
            self.run_dir / factory.TASK_STDOUT_EVENTS_NAME,
            self.run_dir / factory.TASK_SESSION_BINDING_NAME,
            self.run_dir / "verify.json",
            self.run_dir / "trajectory-audit.json",
            self.run_dir / "controller-review.json",
            self.run_dir / "controller-review-validation.json",
            self.run_dir / "gate.json",
            self.run_dir / "export.json",
            self.run_dir / "formal-export-receipt.json",
            sample / "calibration.json",
            protected / "upstream-attestation.json",
            protected / "test-provenance.json",
            protected / "gold.patch",
            self.state / "publications" / self.sample_id / self.run_id / "publication-receipt.json",
            self.state / "publications" / self.sample_id / self.run_id / "publication-push-intent.json",
            self.state / "publications" / self.sample_id / self.run_id / "publication-push-receipt.json",
            self.state / "internal-delivery-evidence" / "confirmed" / self.sample_id
            / self.run_id / "evidence-index.json",
        ]
        for path in required:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("{}\n", encoding="utf-8")

        records = factory._cleanup_preserved_evidence(self.data, self.run_dir)
        migration_records = [item for item in records if item["path"] == str(migration.absolute())]
        self.assertEqual(1, len(migration_records))
        self.assertEqual(factory.sha256_file(migration), migration_records[0]["sha256"])

    def test_delivery_rebuild_setup_archive_is_write_once_and_byte_bound(self) -> None:
        self.data["task_type"] = "bugfix"
        definition = self.definitions / self.sample_id
        definition.mkdir()
        factory.write_json(definition / "manifest.json", self.data)
        setup = definition / "setup.sh"
        setup_bytes = (
            "#!/usr/bin/env bash\n"
            f"git clone {self.data['source']['upstream_repo']} \"$1\"\n"
            f"git -C \"$1\" checkout {self.data['source']['base_commit']}\n"
        ).encode("utf-8")
        setup.write_bytes(setup_bytes)

        archived = factory.archive_delivery_rebuild_setup(self.data, self.run_dir)
        self.assertIsNotNone(archived)
        self.assertEqual(f"{self.sample_id}/{self.run_id}", archived["archive_id"])
        self.assertEqual("setup.sh", archived["setup_file"])
        self.assertEqual("setup-receipt.json", archived["receipt_file"])
        self.assertEqual(factory.sha256_file(setup), archived["setup_sha256"])
        self.assertEqual(
            archived,
            factory.validate_delivery_rebuild_setup_archive(
                self.data, self.run_dir
            ),
        )

        # The archive is create-only.  A later mutable definition cannot rewrite it.
        setup.write_text("changed after acceptance\n", encoding="utf-8")
        self.assertEqual(
            archived,
            factory.archive_delivery_rebuild_setup(self.data, self.run_dir),
        )
        archived_setup = (
            factory.delivery_rebuild_setup_root(self.data, self.run_dir)
            / archived["setup_file"]
        )
        self.assertEqual(
            setup_bytes,
            archived_setup.read_bytes(),
        )

        archived_setup.write_bytes(b"tampered\n")
        with self.assertRaisesRegex(factory.FactoryError, "setup.*绑定无效"):
            factory.validate_delivery_rebuild_setup_archive(
                self.data, self.run_dir
            )

    def test_cleanup_preserves_export_bound_setup_archive(self) -> None:
        self.data["task_type"] = "bugfix"
        definition = self.definitions / self.sample_id
        definition.mkdir()
        factory.write_json(definition / "manifest.json", self.data)
        (definition / "setup.sh").write_text(
            "#!/usr/bin/env bash\n"
            f"git clone {self.data['source']['upstream_repo']} \"$1\"\n"
            f"git -C \"$1\" checkout {self.data['source']['base_commit']}\n",
            encoding="utf-8",
        )
        archived = factory.archive_delivery_rebuild_setup(self.data, self.run_dir)

        sample = self.state / "samples" / self.sample_id
        protected = sample / "protected"
        required = [
            self.run_dir / "trajectory.jsonl",
            self.run_dir / factory.TASK_STDOUT_EVENTS_NAME,
            self.run_dir / factory.TASK_SESSION_BINDING_NAME,
            self.run_dir / "verify.json",
            self.run_dir / "trajectory-audit.json",
            self.run_dir / "controller-review.json",
            self.run_dir / "controller-review-validation.json",
            self.run_dir / "gate.json",
            self.run_dir / "formal-export-receipt.json",
            sample / "calibration.json",
            protected / "upstream-attestation.json",
            protected / "test-provenance.json",
            protected / "gold.patch",
            self.state / "publications" / self.sample_id / self.run_id / "publication-receipt.json",
            self.state / "publications" / self.sample_id / self.run_id / "publication-push-intent.json",
            self.state / "publications" / self.sample_id / self.run_id / "publication-push-receipt.json",
            self.state / "internal-delivery-evidence" / "confirmed" / self.sample_id
            / self.run_id / "evidence-index.json",
        ]
        for path in required:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("{}\n", encoding="utf-8")
        factory.write_json(
            self.run_dir / "export.json",
            {"delivery_rebuild_setup": archived},
        )

        records = factory._cleanup_preserved_evidence(self.data, self.run_dir)
        by_name = {Path(item["path"]).name: item for item in records}
        self.assertEqual(archived["setup_sha256"], by_name["setup.sh"]["sha256"])
        self.assertEqual(
            archived["receipt_sha256"],
            by_name["setup-receipt.json"]["sha256"],
        )

    def test_completed_cleanup_remains_valid_after_slot_lifecycle_becomes_clean(self) -> None:
        _, formal_receipt_path = self._write_cleanup_acceptance_artifacts()
        trajectory = self.run_dir / "trajectory.jsonl"
        trajectory.write_text("{}\n", encoding="utf-8")
        preserved = [{
            "path": str(trajectory.absolute()),
            "size": trajectory.stat().st_size,
            "sha256": factory.sha256_file(trajectory),
        }]
        lifecycle_path = factory.slot_lifecycle_path()
        publication_path = (
            self.state / "publications" / self.sample_id / self.run_id
            / "publication-push-receipt.json"
        )
        formal = {
            "receipt": str(formal_receipt_path),
            "receipt_sha256": factory.sha256_file(formal_receipt_path),
            "output_dir": str(self.delivery),
            "workbook": str(self.delivery / factory.FORMAL_DELIVERY_WORKBOOK_NAME),
            "workbook_sha256": "a" * 64,
            "trajectory": str(self.delivery / "trajectory.jsonl"),
            "trajectory_sha256": "b" * 64,
            "evidence_index": str(self.state / "evidence-index.json"),
            "evidence_index_sha256": "c" * 64,
        }
        preflight = {
            "workflow_mode": "standalone-stage-receipts",
            "operation": None,
            "operation_sha256": None,
            "pipeline_result": None,
            "pipeline_result_sha256": None,
            "gate": str(self.run_dir / "gate.json"),
            "gate_sha256": factory.sha256_file(self.run_dir / "gate.json"),
            "publication_push_receipt": str(publication_path),
            "publication_push_receipt_sha256": factory.sha256_file(publication_path),
            "publication_commit_sha": None,
            "publication_tree_sha": None,
            "formal_export": formal,
            "export": str(self.run_dir / "export.json"),
            "export_sha256": factory.sha256_file(self.run_dir / "export.json"),
            "slot_cleanup_requirement": str(lifecycle_path),
            "slot_cleanup_requirement_sha256": factory.sha256_file(lifecycle_path),
        }
        with (
            mock.patch.object(factory, "require_valid"),
            mock.patch.object(factory, "require_automated_source_policy"),
            mock.patch.object(
                factory, "require_post_delivery_cleanup_preflight", return_value=preflight
            ),
            mock.patch.object(factory, "formal_export_receipt_valid", return_value=formal),
            mock.patch.object(factory, "_cleanup_preserved_evidence", return_value=preserved),
        ):
            receipt = factory.post_delivery_cleanup(self.data)

        receipt_path = factory.cleanup_receipt_path(self.data, self.run_dir)
        lifecycle = factory.load_json(lifecycle_path)
        lifecycle.update({
            "status": "clean",
            "cleanup_requirement_sha256": preflight["slot_cleanup_requirement_sha256"],
            "cleanup_receipt": str(receipt_path),
            "cleanup_receipt_sha256": factory.sha256_file(receipt_path),
        })
        factory.write_json(lifecycle_path, lifecycle)
        with mock.patch.object(factory, "formal_export_receipt_valid", return_value=formal):
            first = factory.validate_completed_cleanup_receipt(self.data, self.run_dir, receipt)
            second = factory.validate_completed_cleanup_receipt(self.data, self.run_dir, receipt)
        self.assertEqual("completed", first["status"])
        self.assertEqual(first, second)

    def test_preflight_rejects_nonaccepted_workflow_before_publication_check(self) -> None:
        operation = self.state / "operations" / self.sample_id / "op-001" / "operation.json"
        factory.write_json(operation, {
            "workflow_state": "running",
            "run_dir": str(self.run_dir),
            "manifest_sha256": factory.manifest_fingerprint(self.data),
        })
        factory.write_json(
            operation.parent.parent / "active.json",
            {
                "sample_id": self.sample_id,
                "operation": str(operation.relative_to(self.state)),
            },
        )
        with mock.patch.object(factory, "publication_push_receipt_valid") as publication:
            with self.assertRaisesRegex(factory.FactoryError, "终态 accepted"):
                factory.require_post_delivery_cleanup_preflight(self.data, self.run_dir)
        publication.assert_not_called()

    def test_preflight_reads_nested_gate_publication_eligibility(self) -> None:
        operation = self.state / "operations" / self.sample_id / "op-accepted" / "operation.json"
        accepted_fields = factory.workflow_state_fields("accepted")
        factory.write_json(operation, {
            "schema_version": 2,
            "operation_id": "op-accepted",
            "sample_id": self.sample_id,
            "run_dir": str(self.run_dir),
            "manifest_sha256": factory.manifest_fingerprint(self.data),
            "stages": [],
            **accepted_fields,
        })
        factory.write_json(operation.parent / "pipeline-result.json", {
            "sample_id": self.sample_id,
            **accepted_fields,
        })
        factory.write_json(
            operation.parent.parent / "active.json",
            {
                "sample_id": self.sample_id,
                "operation": str(operation.relative_to(self.state)),
            },
        )
        _, formal_receipt = self._write_cleanup_acceptance_artifacts()
        publication_receipt = (
            self.state / "publications" / self.sample_id / self.run_id
            / "publication-push-receipt.json"
        )
        with (
            mock.patch.object(
                factory,
                "hard_gate",
                return_value={
                    "decision": "accepted",
                    "controller_review": {"eligible_for_publication": True},
                },
            ),
            mock.patch.object(
                factory,
                "publication_push_receipt_valid",
                return_value={"remote_verified": True, "decision": "published"},
            ),
            mock.patch.object(
                factory,
                "formal_export_receipt_valid",
                return_value={"receipt_sha256": factory.sha256_file(formal_receipt)},
            ),
        ):
            result = factory.require_post_delivery_cleanup_preflight(
                self.data, self.run_dir
            )

        self.assertEqual(operation.resolve(), Path(result["operation"]))
        self.assertEqual("pipeline-operation", result["workflow_mode"])
        self.assertEqual(str(self.run_dir / "gate.json"), result["gate"])

    def test_preflight_accepts_standalone_stage_receipts_without_fabricating_operation(self) -> None:
        _, formal_receipt = self._write_cleanup_acceptance_artifacts()
        with (
            mock.patch.object(
                factory,
                "hard_gate",
                return_value={
                    "decision": "accepted",
                    "controller_review": {"eligible_for_publication": True},
                },
            ) as gate,
            mock.patch.object(
                factory,
                "publication_push_receipt_valid",
                return_value={"remote_verified": True, "decision": "published"},
            ),
            mock.patch.object(
                factory,
                "formal_export_receipt_valid",
                return_value={"receipt_sha256": factory.sha256_file(formal_receipt)},
            ),
        ):
            result = factory.require_post_delivery_cleanup_preflight(
                self.data, self.run_dir
            )

        gate.assert_called_once_with(self.data, run_dir=self.run_dir)
        self.assertEqual("standalone-stage-receipts", result["workflow_mode"])
        self.assertIsNone(result["operation"])
        self.assertIsNone(result["pipeline_result"])

    def test_preflight_accepts_runtime_only_manifest_change(self) -> None:
        self.data["generator"] = {
            "model": "model_hub/glm-52-coding",
            "timeout_seconds": 7200,
        }
        _, formal_receipt = self._write_cleanup_acceptance_artifacts()
        stored = factory.load_json(
            self.state / "samples" / self.sample_id / "manifest.json"
        )
        stored["generator"]["timeout_seconds"] = 1800
        factory.write_json(
            self.state / "samples" / self.sample_id / "manifest.json", stored
        )
        with (
            mock.patch.object(
                factory,
                "hard_gate",
                return_value={
                    "decision": "accepted",
                    "controller_review": {"eligible_for_publication": True},
                },
            ),
            mock.patch.object(
                factory,
                "publication_push_receipt_valid",
                return_value={"remote_verified": True, "decision": "published"},
            ),
            mock.patch.object(
                factory,
                "formal_export_receipt_valid",
                return_value={"receipt_sha256": factory.sha256_file(formal_receipt)},
            ),
        ):
            result = factory.require_post_delivery_cleanup_preflight(
                self.data, self.run_dir
            )
        self.assertEqual("standalone-stage-receipts", result["workflow_mode"])

    def test_preflight_rejects_task_semantic_manifest_change(self) -> None:
        _, formal_receipt = self._write_cleanup_acceptance_artifacts()
        stored = factory.load_json(
            self.state / "samples" / self.sample_id / "manifest.json"
        )
        stored["source"]["base_commit"] = "3" * 40
        factory.write_json(
            self.state / "samples" / self.sample_id / "manifest.json", stored
        )
        with (
            mock.patch.object(
                factory,
                "hard_gate",
                return_value={
                    "decision": "accepted",
                    "controller_review": {"eligible_for_publication": True},
                },
            ),
            mock.patch.object(
                factory,
                "publication_push_receipt_valid",
                return_value={"remote_verified": True, "decision": "published"},
            ),
            mock.patch.object(
                factory,
                "formal_export_receipt_valid",
                return_value={"receipt_sha256": factory.sha256_file(formal_receipt)},
            ),
        ):
            with self.assertRaisesRegex(factory.FactoryError, "受控 manifest"):
                factory.require_post_delivery_cleanup_preflight(
                    self.data, self.run_dir
                )

    def test_standalone_preflight_fails_closed_without_slot_cleanup_binding(self) -> None:
        _, formal_receipt = self._write_cleanup_acceptance_artifacts()
        factory.slot_lifecycle_path().unlink()
        with (
            mock.patch.object(
                factory,
                "hard_gate",
                return_value={
                    "decision": "accepted",
                    "controller_review": {"eligible_for_publication": True},
                },
            ),
            mock.patch.object(
                factory,
                "publication_push_receipt_valid",
                return_value={"remote_verified": True, "decision": "published"},
            ),
            mock.patch.object(
                factory,
                "formal_export_receipt_valid",
                return_value={"receipt_sha256": factory.sha256_file(formal_receipt)},
            ),
        ):
            with self.assertRaisesRegex(factory.FactoryError, "slot"):
                factory.require_post_delivery_cleanup_preflight(
                    self.data, self.run_dir
                )

    def test_standalone_preflight_stops_after_recomputed_gate_rejection(self) -> None:
        self._write_cleanup_acceptance_artifacts()
        with (
            mock.patch.object(
                factory,
                "hard_gate",
                return_value={
                    "decision": "rejected",
                    "controller_review": {"eligible_for_publication": False},
                },
            ),
            mock.patch.object(factory, "publication_push_receipt_valid") as publication,
            mock.patch.object(factory, "formal_export_receipt_valid") as formal,
        ):
            with self.assertRaisesRegex(factory.FactoryError, "gate"):
                factory.require_post_delivery_cleanup_preflight(
                    self.data, self.run_dir
                )
        publication.assert_not_called()
        formal.assert_not_called()

    def test_existing_corrupt_active_pointer_never_falls_back_to_standalone(self) -> None:
        self._write_cleanup_acceptance_artifacts()
        active = self.state / "operations" / self.sample_id / "active.json"
        factory.write_json(active, {
            "sample_id": "bugfix_other_999",
            "operation": "operations/other/op/operation.json",
        })
        with mock.patch.object(factory, "hard_gate") as gate:
            with self.assertRaisesRegex(factory.FactoryError, "active operation"):
                factory.require_post_delivery_cleanup_preflight(
                    self.data, self.run_dir
                )
        gate.assert_not_called()

    def test_standalone_preflight_rejects_drifted_formal_receipt_binding(self) -> None:
        _, formal_receipt = self._write_cleanup_acceptance_artifacts()
        lifecycle = factory.load_json(factory.slot_lifecycle_path())
        lifecycle["formal_export_receipt_sha256"] = "0" * 64
        factory.write_json(factory.slot_lifecycle_path(), lifecycle)
        with (
            mock.patch.object(
                factory,
                "hard_gate",
                return_value={
                    "decision": "accepted",
                    "controller_review": {"eligible_for_publication": True},
                },
            ),
            mock.patch.object(
                factory,
                "publication_push_receipt_valid",
                return_value={"remote_verified": True, "decision": "published"},
            ),
            mock.patch.object(
                factory,
                "formal_export_receipt_valid",
                return_value={"receipt_sha256": factory.sha256_file(formal_receipt)},
            ),
        ):
            with self.assertRaisesRegex(factory.FactoryError, "\u6f02\u79fb"):
                factory.require_post_delivery_cleanup_preflight(
                    self.data, self.run_dir
                )

    def test_cleanup_parser_is_explicit_and_mirror_path_is_required(self) -> None:
        parser = factory.build_parser()
        manifest = self.root / "manifest.json"
        cleanup = parser.parse_args(["cleanup", str(manifest)])
        mirror = parser.parse_args([
            "cleanup-mirror", str(manifest), "--mirror", str(self.root / "repo.git")
        ])
        self.assertEqual("cleanup", cleanup.command)
        self.assertEqual(self.root / "repo.git", mirror.mirror)

    def test_slot_gate_automatically_cleans_previous_sample_before_advancing(self) -> None:
        previous_manifest = self.state / "samples" / self.sample_id / "manifest.json"
        factory.write_json(previous_manifest, self.data)
        lifecycle = factory.slot_lifecycle_path()
        factory.write_json(lifecycle, {
            "schema_version": 1,
            "slot_id": factory.controller_slot_identity(),
            "status": "cleanup_required",
            "sample_id": self.sample_id,
            "run_id": self.run_id,
            "manifest": str(previous_manifest),
            "manifest_sha256": factory.manifest_fingerprint(self.data),
        })
        receipt = factory.cleanup_receipt_path(self.data, self.run_dir)

        def cleanup(_data):
            factory.write_json(receipt, {"status": "completed"})
            return {"status": "completed"}

        with mock.patch.object(factory, "post_delivery_cleanup", side_effect=cleanup) as invoked:
            result = factory.ensure_slot_clean_before_next_sample("bugfix_next_002")

        invoked.assert_called_once()
        self.assertTrue(result["cleanup_performed"])
        self.assertEqual("clean", factory.load_json(lifecycle)["status"])
        self.assertEqual(factory.sha256_file(receipt), result["cleanup_receipt_sha256"])

    def test_slot_gate_uses_definition_for_runtime_only_manifest_change(self) -> None:
        current = dict(self.data)
        current["generator"] = {
            "model": "model_hub/glm-52-coding",
            "timeout_seconds": 7200,
        }
        stored = dict(current)
        stored["generator"] = dict(current["generator"])
        stored["generator"]["timeout_seconds"] = 1800
        previous_manifest = self.state / "samples" / self.sample_id / "manifest.json"
        factory.write_json(previous_manifest, stored)
        definitions = self.root / "definitions"
        definition = definitions / self.sample_id / "manifest.json"
        factory.write_json(definition, current)
        lifecycle = factory.slot_lifecycle_path()
        factory.write_json(lifecycle, {
            "schema_version": 1,
            "slot_id": factory.controller_slot_identity(),
            "status": "cleanup_required",
            "sample_id": self.sample_id,
            "run_id": self.run_id,
            "manifest": str(previous_manifest),
            "manifest_sha256": factory.manifest_fingerprint(current),
        })
        receipt = factory.cleanup_receipt_path(current, self.run_dir)

        def cleanup(cleanup_data):
            self.assertEqual(current, cleanup_data)
            factory.write_json(receipt, {"status": "completed"})
            return {"status": "completed"}

        with (
            mock.patch.dict(
                os.environ,
                {"GO_FACTORY_SAMPLE_DEFINITIONS_ROOT": str(definitions)},
            ),
            mock.patch.object(
                factory, "post_delivery_cleanup", side_effect=cleanup
            ) as invoked,
        ):
            result = factory.ensure_slot_clean_before_next_sample(
                "bugfix_next_002"
            )

        invoked.assert_called_once_with(current)
        self.assertTrue(result["cleanup_performed"])
        self.assertEqual("clean", factory.load_json(lifecycle)["status"])

    def test_export_registers_cleanup_fence_before_terminal_transition(self) -> None:
        source = inspect.getsource(factory.export_sample)
        self.assertLess(
            source.index("register_slot_cleanup_requirement"),
            source.index("transition_active_workflow_state"),
        )

    def test_slot_gate_allows_same_sample_resume_without_cleanup(self) -> None:
        previous_manifest = self.state / "samples" / self.sample_id / "manifest.json"
        factory.write_json(previous_manifest, self.data)
        factory.write_json(factory.slot_lifecycle_path(), {
            "schema_version": 1,
            "slot_id": factory.controller_slot_identity(),
            "status": "cleanup_required",
            "sample_id": self.sample_id,
            "run_id": self.run_id,
            "manifest": str(previous_manifest),
            "manifest_sha256": factory.manifest_fingerprint(self.data),
        })
        with mock.patch.object(factory, "post_delivery_cleanup") as cleanup:
            result = factory.ensure_slot_clean_before_next_sample(self.sample_id)
        cleanup.assert_not_called()
        self.assertTrue(result["same_sample_resume"])

    def test_next_prepare_and_pipeline_fail_before_work_when_slot_cleanup_fails(self) -> None:
        failure = factory.FactoryError("上一题清理失败")
        with mock.patch.object(
            factory, "ensure_slot_clean_before_next_sample", side_effect=failure
        ) as ensure, mock.patch.object(factory, "require_valid") as validate:
            with self.assertRaisesRegex(factory.FactoryError, "上一题清理失败"):
                factory.prepare(self.data, force=False)
        ensure.assert_called_once_with(self.sample_id)
        validate.assert_not_called()

        with mock.patch.object(
            factory, "ensure_slot_clean_before_next_sample", side_effect=failure
        ) as ensure, mock.patch.object(factory, "operation_paths") as operation:
            with self.assertRaisesRegex(factory.FactoryError, "上一题清理失败"):
                factory.full_pipeline(
                    self.data,
                    force=False,
                    allow_host_exec=False,
                    dry_run_agents=False,
                )
        ensure.assert_called_once_with(self.sample_id)
        operation.assert_not_called()

    def test_worker_claim_fails_before_queue_transaction_when_cleanup_fails(self) -> None:
        connection = factory.queue_connection()
        try:
            connection.execute(
                """
                INSERT INTO jobs(sample_id, bug_id, task_type, manifest_path, status, updated_at)
                VALUES (?, ?, 'bugfix', ?, 'pending', ?)
                """,
                (self.sample_id, "bug-001", str(self.root / "manifest.json"), factory.utc_now()),
            )
            connection.commit()
            with mock.patch.object(
                factory,
                "ensure_slot_clean_before_next_sample",
                side_effect=factory.FactoryError("上一题清理失败"),
            ):
                with self.assertRaisesRegex(factory.FactoryError, "上一题清理失败"):
                    factory.claim_next_job(connection, worker_id="worker-01")
            row = connection.execute(
                "SELECT status, attempts FROM jobs WHERE sample_id=?", (self.sample_id,)
            ).fetchone()
            self.assertEqual("pending", row["status"])
            self.assertEqual(0, row["attempts"])
        finally:
            connection.close()


class FormalWorkbookVerificationTests(unittest.TestCase):
    def _workbook(self, root: Path, headers: list[str]) -> Path:
        workbook = root / "delivery.xlsx"
        header_cells = "".join(
            f'<c r="{chr(ord("A") + index)}1" t="inlineStr"><is><t>{escape(value)}</t></is></c>'
            for index, value in enumerate(headers)
        )
        trajectory = "bugfix_repo_001_run-001_trajectory.jsonl"
        sheet = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            f'<sheetData><row r="1">{header_cells}</row><row r="3">'
            '<c r="A3" t="inlineStr"><is><t>bugfix_repo_001</t></is></c>'
            f'<c r="K3" t="inlineStr"><is><t>{trajectory}</t></is></c>'
            '</row></sheetData></worksheet>'
        )
        workbook_xml = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            '<sheets><sheet name="Goleta 生产数据" sheetId="1" r:id="rId1"/></sheets></workbook>'
        )
        relationships = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" '
            'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
            'Target="worksheets/sheet1.xml"/></Relationships>'
        )
        with zipfile.ZipFile(workbook, "w") as archive:
            archive.writestr("xl/workbook.xml", workbook_xml)
            archive.writestr("xl/_rels/workbook.xml.rels", relationships)
            archive.writestr("xl/worksheets/sheet1.xml", sheet)
        return workbook

    def test_reopens_workbook_and_proves_exact_row(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            workbook = self._workbook(Path(temporary), factory.DELIVERY_TABLE_HEADERS)
            result = factory.verify_formal_workbook_row(
                workbook,
                sample_id="bugfix_repo_001",
                trajectory_name="bugfix_repo_001_run-001_trajectory.jsonl",
            )
        self.assertEqual(1, result["matching_rows"])

    def test_header_drift_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            headers = list(factory.DELIVERY_TABLE_HEADERS)
            headers[0] = "sample_id"
            workbook = self._workbook(Path(temporary), headers)
            with self.assertRaisesRegex(factory.FactoryError, "十八字段表头"):
                factory.verify_formal_workbook_row(
                    workbook,
                    sample_id="bugfix_repo_001",
                    trajectory_name="bugfix_repo_001_run-001_trajectory.jsonl",
                )


class ExhaustedMirrorCleanupTests(unittest.TestCase):
    def _git(self, directory: Path, *arguments: str) -> str:
        completed = subprocess.run(
            ["git", *arguments],
            cwd=directory,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            check=False,
        )
        if completed.returncode != 0:
            self.fail(completed.stderr or completed.stdout)
        return completed.stdout.strip()

    def test_active_campaign_mirror_is_never_removed(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            state = root / "state"
            runs = root / "runs"
            sources = root / "sources"
            mirror = state / "source-catalog" / "acme-repo.git"
            run = runs / "bugfix_repo_001" / "run-001"
            mirror.mkdir(parents=True)
            run.mkdir(parents=True)
            database = state / "control.sqlite3"
            catalog = RepositoryCatalog(database)
            catalog.register("https://github.com/acme/repo")
            lease = catalog.claim("owner-1", key_or_url="https://github.com/acme/repo")
            data = {
                "sample_id": "bugfix_repo_001",
                "source": {
                    "upstream_repo": "https://github.com/acme/repo",
                    "repository_campaign_id": lease.campaign_id,
                },
            }
            old = (factory.STATE, factory.RUNS, factory.SOURCE_ROOT)
            factory.STATE, factory.RUNS, factory.SOURCE_ROOT = state, runs, sources
            try:
                receipt_path = factory.cleanup_receipt_path(data, run)
                factory.write_json(receipt_path, {})
                with mock.patch.object(factory, "require_valid"), mock.patch.object(
                    factory, "validate_completed_cleanup_receipt", return_value={}
                ):
                    with self.assertRaisesRegex(factory.FactoryError, "terminal exhausted"):
                        factory.exhausted_repository_mirror_cleanup(
                            data, mirror, catalog_database=database
                        )
            finally:
                factory.STATE, factory.RUNS, factory.SOURCE_ROOT = old
            self.assertTrue(mirror.is_dir())

    def test_exhausted_campaign_removes_nested_github_catalog_mirror(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            state = root / "state"
            runs = root / "runs"
            sources = root / "sources"
            working = root / "working"
            mirror = sources / "github.com" / "acme" / "repo.git"
            run = runs / "bugfix_repo_001" / "run-001"
            for path in (state, sources, working, run):
                path.mkdir(parents=True, exist_ok=True)

            self._git(working, "init", "--quiet")
            (working / "value.go").write_text("package value\n", encoding="utf-8")
            self._git(working, "add", "value.go")
            self._git(
                working,
                "-c", "user.name=Fixture",
                "-c", "user.email=fixture@example.test",
                "commit", "--quiet", "-m", "base",
            )
            base_sha = self._git(working, "rev-parse", "HEAD")
            (working / "value.go").write_text(
                "package value\n\nconst Fixed = true\n", encoding="utf-8"
            )
            self._git(working, "add", "value.go")
            self._git(
                working,
                "-c", "user.name=Fixture",
                "-c", "user.email=fixture@example.test",
                "commit", "--quiet", "-m", "fix",
            )
            fix_sha = self._git(working, "rev-parse", "HEAD")
            mirror.parent.mkdir(parents=True)
            self._git(root, "clone", "--quiet", "--bare", str(working), str(mirror))
            self._git(mirror, "remote", "set-url", "origin", "https://github.com/acme/repo")

            database = state / "control.sqlite3"
            catalog = RepositoryCatalog(database)
            catalog.register("https://github.com/acme/repo")
            lease = catalog.claim(
                "owner-1",
                key_or_url="https://github.com/acme/repo",
                lease_seconds=3600,
            )
            catalog.freeze_scan(lease, fix_sha, [{
                "fix_sha": fix_sha,
                "base_sha": base_sha,
                "changed_paths": ["value.go"],
            }])
            catalog.set_candidate_status(
                lease,
                fix_sha,
                "accepted",
                reason="正式交付完成",
                sample_id="bugfix_repo_001",
            )
            catalog.complete(lease)
            data = {
                "sample_id": "bugfix_repo_001",
                "source": {
                    "upstream_repo": "https://github.com/acme/repo",
                    "repository_campaign_id": lease.campaign_id,
                },
            }
            old = (factory.STATE, factory.RUNS, factory.SOURCE_ROOT)
            factory.STATE, factory.RUNS, factory.SOURCE_ROOT = state, runs, sources
            try:
                definitions = root / "sample-definitions"
                definitions.mkdir()
                factory.write_json(factory.cleanup_receipt_path(data, run), {})
                with mock.patch.object(factory, "require_valid"), mock.patch.object(
                    factory, "validate_completed_cleanup_receipt", return_value={}
                ), mock.patch.dict(
                    os.environ,
                    {"GO_FACTORY_SAMPLE_DEFINITIONS_ROOT": str(definitions)},
                ):
                    result = factory.exhausted_repository_mirror_cleanup(
                        data, mirror, catalog_database=database
                    )
            finally:
                factory.STATE, factory.RUNS, factory.SOURCE_ROOT = old

            self.assertEqual("completed", result["status"])
            self.assertFalse(mirror.exists())
            self.assertTrue(mirror.parent.is_dir())

    def test_nested_github_catalog_near_miss_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            state = root / "state"
            runs = root / "runs"
            sources = root / "sources"
            run = runs / "bugfix_repo_001" / "run-001"
            wrong_mirror = sources / "github.com" / "acme" / "other.git"
            run.mkdir(parents=True)
            wrong_mirror.mkdir(parents=True)
            data = {
                "sample_id": "bugfix_repo_001",
                "source": {
                    "upstream_repo": "https://github.com/acme/repo",
                    "repository_campaign_id": "repo-campaign-001",
                },
            }
            old = (factory.STATE, factory.RUNS, factory.SOURCE_ROOT)
            factory.STATE, factory.RUNS, factory.SOURCE_ROOT = state, runs, sources
            try:
                factory.write_json(factory.cleanup_receipt_path(data, run), {})
                with mock.patch.object(factory, "require_valid"), mock.patch.object(
                    factory, "validate_completed_cleanup_receipt", return_value={}
                ):
                    with self.assertRaisesRegex(factory.FactoryError, "必须精确匹配"):
                        factory.exhausted_repository_mirror_cleanup(data, wrong_mirror)
            finally:
                factory.STATE, factory.RUNS, factory.SOURCE_ROOT = old

            self.assertTrue(wrong_mirror.is_dir())


if __name__ == "__main__":
    unittest.main()
