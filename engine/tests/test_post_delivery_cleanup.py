import json
import inspect
import os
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
        for path in (self.state, self.runs, self.sources, self.temporary_root, self.delivery):
            path.mkdir(parents=True)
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
            with self.assertRaisesRegex(factory.FactoryError, "链接或 reparse"):
                factory.post_delivery_cleanup(self.data)

        self.assertTrue((self.state / "samples" / self.sample_id / "baseline").is_dir())
        self.assertTrue(self.repository.is_dir())
        self.assertFalse(factory.cleanup_receipt_path(self.data, self.run_dir).exists())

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
        factory.write_json(self.run_dir / "gate.json", {
            "sample_id": self.sample_id,
            "run_id": self.run_id,
            "decision": "accepted",
            "controller_review": {"eligible_for_publication": True},
        })
        factory.write_json(self.run_dir / "export.json", {
            "sample_id": self.sample_id,
            **accepted_fields,
        })
        publication_receipt = (
            self.state / "publications" / self.sample_id / self.run_id
            / "publication-push-receipt.json"
        )
        factory.write_json(publication_receipt, {"decision": "published"})
        with (
            mock.patch.object(
                factory,
                "publication_push_receipt_valid",
                return_value={"remote_verified": True, "decision": "published"},
            ),
            mock.patch.object(
                factory,
                "formal_export_receipt_valid",
                return_value={"receipt_sha256": "a" * 64},
            ),
        ):
            result = factory.require_post_delivery_cleanup_preflight(
                self.data, self.run_dir
            )

        self.assertEqual(str(operation), result["operation"])
        self.assertEqual(str(self.run_dir / "gate.json"), result["gate"])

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
                factory.write_json(factory.cleanup_receipt_path(data, run), {})
                with mock.patch.object(factory, "require_valid"), mock.patch.object(
                    factory, "validate_completed_cleanup_receipt", return_value={}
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
