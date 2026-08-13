from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import production_v2.publication as publication_module
from production_v2.publication import (
    AUTHOR_EMAIL,
    AUTHOR_NAME,
    COMMIT_MESSAGE,
    PublicationError,
    PublicationRequest,
    publish_clean_branch,
)


def _git(*arguments: str, cwd: Path | None = None) -> str:
    completed = subprocess.run(
        ["git", *arguments],
        cwd=str(cwd) if cwd is not None else None,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        shell=False,
        timeout=30,
    )
    if completed.returncode != 0:
        raise AssertionError(
            f"git {arguments[0]} failed ({completed.returncode}): {completed.stderr}"
        )
    return completed.stdout


class PublicationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.candidate = self.root / "candidate"
        self.overlay = self.root / "overlay"
        self.scratch = self.root / "scratch"
        self.remote = self.root / "remote.git"
        self.receipt = self.root / "receipts" / "publication.json"
        self.candidate.mkdir()
        self.overlay.mkdir()
        self.scratch.mkdir()
        (self.candidate / "go.mod").write_text(
            "module example.test/widget\n\ngo 1.22\n", encoding="utf-8"
        )
        (self.candidate / "widget.go").write_text(
            "package widget\n\nfunc Value() int { return 2 }\n", encoding="utf-8"
        )
        (self.overlay / "widget_test.go").write_text(
            "package widget\n\nimport \"testing\"\n\n"
            "func TestValue(t *testing.T) { if Value() != 2 { t.Fatal(Value()) } }\n",
            encoding="utf-8",
        )
        _git("init", "--bare", str(self.remote))

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def request(
        self,
        *,
        receipt: Path | None = None,
        sequence: int = 1,
    ) -> PublicationRequest:
        return PublicationRequest(
            candidate_root=self.candidate,
            hidden_overlay_root=self.overlay,
            hidden_paths=("widget_test.go",),
            remote_url=str(self.remote),
            task_type="bugfix",
            repo_slug="widget",
            sequence=sequence,
            receipt_path=receipt or self.receipt,
            scratch_root=self.scratch,
        )

    def test_success_pushes_clean_single_commit_and_writes_real_receipt(self) -> None:
        # 即使候选有自己的基线仓库，发布也必须从文件树重建历史。
        _git("init", cwd=self.candidate)
        _git("config", "user.name", "Upstream Author", cwd=self.candidate)
        _git("config", "user.email", "upstream@example.test", cwd=self.candidate)
        _git("add", "--all", cwd=self.candidate)
        _git("commit", "-m", "upstream history", cwd=self.candidate)

        receipt = publish_clean_branch(self.request())

        self.assertEqual(receipt.branch, "bugfix_widget_001")
        self.assertTrue(receipt.remote_verified)
        self.assertEqual(receipt.history_commit_count, 1)
        self.assertEqual(receipt.author_name, AUTHOR_NAME)
        self.assertEqual(receipt.author_email, AUTHOR_EMAIL)
        self.assertEqual(receipt.commit_message, COMMIT_MESSAGE)
        self.assertEqual(receipt.file_count, 3)
        self.assertIn("widget_test.go", receipt.hidden_test_sha256)
        stored = json.loads(self.receipt.read_text(encoding="utf-8"))
        self.assertEqual(stored["remote_sha"], receipt.remote_sha)
        self.assertEqual(stored["remote_tree_manifest_sha256"], receipt.remote_tree_manifest_sha256)

        checkout = self.root / "assert-checkout"
        _git("clone", "--quiet", "--branch", receipt.branch, str(self.remote), str(checkout))
        self.assertTrue((checkout / "widget_test.go").is_file())
        self.assertFalse((checkout / ".git" / "logs" / "refs" / "heads" / "master").exists())
        metadata = _git(
            "show",
            "-s",
            "--format=%an%x00%ae%x00%cn%x00%ce%x00%s",
            "HEAD",
            cwd=checkout,
        ).rstrip("\r\n").split("\x00")
        self.assertEqual(
            metadata,
            [AUTHOR_NAME, AUTHOR_EMAIL, AUTHOR_NAME, AUTHOR_EMAIL, COMMIT_MESSAGE],
        )
        self.assertEqual(_git("rev-list", "--count", "HEAD", cwd=checkout).strip(), "1")

        # 同一请求和同一 receipt 只做回读，是幂等成功。
        repeated = publish_clean_branch(self.request())
        self.assertEqual(repeated, receipt)

    def test_existing_remote_branch_without_matching_receipt_is_rejected(self) -> None:
        first = publish_clean_branch(self.request(receipt=self.root / "first.json"))
        self.assertEqual(first.branch, "bugfix_widget_001")

        with self.assertRaisesRegex(PublicationError, "已存在"):
            publish_clean_branch(self.request(receipt=self.root / "second.json"))
        self.assertFalse((self.root / "second.json").exists())

    def test_branch_created_after_precheck_makes_push_fail_closed(self) -> None:
        racer = self.root / "racer"
        racer.mkdir()
        (racer / "README.md").write_text("racing writer\n", encoding="utf-8")
        _git("init", cwd=racer)
        _git("config", "user.name", "Another Maintainer", cwd=racer)
        _git("config", "user.email", "maintainer@example.test", cwd=racer)
        _git("add", "--all", cwd=racer)
        _git("commit", "-m", "Create target branch", cwd=racer)

        original_remote_ref = publication_module._remote_ref
        race_created = False

        def remote_ref_with_race(remote_url: str, branch: str) -> str | None:
            nonlocal race_created
            result = original_remote_ref(remote_url, branch)
            if result is None and not race_created:
                _git(
                    "push",
                    remote_url,
                    f"HEAD:refs/heads/{branch}",
                    cwd=racer,
                )
                race_created = True
            return result

        with patch.object(
            publication_module, "_remote_ref", side_effect=remote_ref_with_race
        ):
            with self.assertRaisesRegex(PublicationError, "Git push 失败"):
                publish_clean_branch(self.request())

        self.assertTrue(race_created)
        self.assertFalse(self.receipt.exists())
        remote_sha = self._remote_branch()
        racer_sha = _git("rev-parse", "HEAD", cwd=racer).strip()
        self.assertIsNotNone(remote_sha)
        self.assertTrue(remote_sha.startswith(racer_sha))

    def test_same_sha_race_is_not_mistaken_for_a_new_branch(self) -> None:
        publish_clean_branch(self.request(receipt=self.root / "first.json"))
        original_remote_ref = publication_module._remote_ref
        precheck_calls = 0

        def stale_precheck(remote_url: str, branch: str) -> str | None:
            nonlocal precheck_calls
            precheck_calls += 1
            if precheck_calls == 1:
                return None
            return original_remote_ref(remote_url, branch)

        second_receipt = self.root / "second.json"
        with patch.object(
            publication_module, "_remote_ref", side_effect=stale_precheck
        ):
            with self.assertRaisesRegex(PublicationError, "未确认创建新分支"):
                publish_clean_branch(self.request(receipt=second_receipt))

        self.assertFalse(second_receipt.exists())

    def test_internal_file_path_is_rejected_before_git_publish(self) -> None:
        internal = self.candidate / ".codex"
        internal.mkdir()
        (internal / "session.jsonl").write_text("{}\n", encoding="utf-8")

        with self.assertRaisesRegex(PublicationError, "内部文件痕迹"):
            publish_clean_branch(self.request())
        self.assertIsNone(self._remote_branch())

    def test_internal_text_trace_is_rejected_before_git_publish(self) -> None:
        (self.candidate / "notes.txt").write_text(
            "Generated by an AI Agent automation workflow.\n", encoding="utf-8"
        )

        with self.assertRaisesRegex(PublicationError, "内部文本痕迹"):
            publish_clean_branch(self.request())
        self.assertIsNone(self._remote_branch())

    def test_hidden_overlay_replaces_candidate_test_and_is_verified_remotely(self) -> None:
        (self.candidate / "widget_test.go").write_text(
            "package widget\n\n// stale candidate test\n", encoding="utf-8"
        )
        expected = (self.overlay / "widget_test.go").read_bytes()

        receipt = publish_clean_branch(self.request(sequence=7))

        checkout = self.root / "overlay-checkout"
        _git("clone", "--quiet", "--branch", receipt.branch, str(self.remote), str(checkout))
        self.assertEqual((checkout / "widget_test.go").read_bytes(), expected)
        self.assertEqual(receipt.branch, "bugfix_widget_007")

    def test_hidden_test_is_published_even_when_upstream_gitignore_matches_it(self) -> None:
        (self.candidate / ".gitignore").write_text("*_test.go\n", encoding="utf-8")

        receipt = publish_clean_branch(self.request(sequence=8))

        checkout = self.root / "ignored-overlay-checkout"
        _git("clone", "--quiet", "--branch", receipt.branch, str(self.remote), str(checkout))
        self.assertTrue((checkout / "widget_test.go").is_file())
        tracked = _git("ls-files", "widget_test.go", cwd=checkout).strip()
        self.assertEqual(tracked, "widget_test.go")

    def test_overlay_must_exactly_match_hidden_manifest(self) -> None:
        (self.overlay / "unlisted.txt").write_text("not public\n", encoding="utf-8")

        with self.assertRaisesRegex(PublicationError, "覆盖层与清单不一致"):
            publish_clean_branch(self.request())
        self.assertIsNone(self._remote_branch())

    def test_existing_receipt_is_only_idempotent_for_same_identity(self) -> None:
        publish_clean_branch(self.request())
        (self.candidate / "widget.go").write_text(
            "package widget\n\nfunc Value() int { return 3 }\n", encoding="utf-8"
        )

        with self.assertRaisesRegex(PublicationError, "身份不一致"):
            publish_clean_branch(self.request())

    def _remote_branch(self) -> str | None:
        output = _git(
            "ls-remote", "--heads", str(self.remote), "refs/heads/bugfix_widget_001"
        ).strip()
        return output or None


if __name__ == "__main__":
    unittest.main()
