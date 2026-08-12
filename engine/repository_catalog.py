#!/usr/bin/env python3
"""Central repository campaigns and candidate inventory for parallel controllers.

This module is deterministic and never launches the task model.  A repository is
claimed once, may yield several tasks inside that claim, and becomes permanently
unavailable only after its frozen commit inventory is exhausted.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import math
import os
import re
import secrets
import sqlite3
import stat
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import urlsplit


FULL_SHA = re.compile(r"^[0-9a-f]{40}$")
SAFE_OWNER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
REPOSITORY_STATES = {"queued", "leased", "active", "exhausted", "excluded"}
CANDIDATE_STATES = {
    "discovered", "qualified", "running", "accepted", "rejected", "ineligible", "failed",
}
TERMINAL_CANDIDATE_STATES = {"accepted", "rejected", "ineligible"}
LEASE_PROOF_SCHEMA_VERSION = 1
LEASE_TOKEN = re.compile(r"^[0-9a-f]{48}$")


class CatalogError(RuntimeError):
    pass


def canonical_repository_url(value: str) -> str:
    try:
        parsed = urlsplit(value.strip())
        port = parsed.port
    except (AttributeError, ValueError) as exc:
        raise CatalogError("repository URL 无法解析") from exc
    if (
        parsed.scheme != "https"
        or parsed.hostname != "github.com"
        or parsed.username is not None
        or parsed.password is not None
        or port is not None
        or parsed.query
        or parsed.fragment
    ):
        raise CatalogError("repository 必须是规范的公开 GitHub HTTPS URL")
    parts = [item for item in parsed.path.strip("/").split("/") if item]
    if len(parts) != 2:
        raise CatalogError("repository URL 必须只含 owner/repository")
    owner, repository = parts
    repository = repository.removesuffix(".git")
    if not SAFE_OWNER.fullmatch(owner) or not SAFE_OWNER.fullmatch(repository):
        raise CatalogError("repository owner/name 含非法字符")
    return f"https://github.com/{owner}/{repository}"


def repository_key(value: str) -> str:
    canonical = canonical_repository_url(value)
    return urlsplit(canonical).path.strip("/").casefold()


def stable_digest(value: Any) -> str:
    payload = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class RepositoryLease:
    repo_key: str
    canonical_url: str
    campaign_id: str
    owner: str
    lease_token: str
    fencing_token: int
    lease_expires_at: float


def lease_payload(lease: RepositoryLease) -> dict[str, Any]:
    """Return the capability fields whose digest is stored in a slot proof."""
    return {
        "repo_key": lease.repo_key,
        "canonical_url": lease.canonical_url,
        "campaign_id": lease.campaign_id,
        "owner": lease.owner,
        "lease_token": lease.lease_token,
        "fencing_token": lease.fencing_token,
        "lease_expires_at": lease.lease_expires_at,
    }


def repository_lease_proof(lease: RepositoryLease) -> dict[str, Any]:
    payload = lease_payload(lease)
    return {
        "schema_version": LEASE_PROOF_SCHEMA_VERSION,
        "kind": "repository-campaign-lease",
        **payload,
        "lease_payload_sha256": stable_digest(payload),
    }


def read_repository_lease_proof(
    path: Path,
    *,
    expected_owner: str | None = None,
) -> RepositoryLease:
    """Read one ordinary, private slot lease file and validate its shape."""
    target = path.expanduser().absolute()
    try:
        info = target.lstat()
    except OSError as exc:
        raise CatalogError(f"repository lease proof 不存在: {target}") from exc
    if not stat.S_ISREG(info.st_mode) or target.is_symlink():
        raise CatalogError("repository lease proof 必须是普通文件，禁止符号链接")
    if os.name != "nt" and info.st_mode & 0o077:
        raise CatalogError("repository lease proof 权限必须限制为 0600")
    if info.st_size <= 0 or info.st_size > 16384:
        raise CatalogError("repository lease proof 大小非法")
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise CatalogError("repository lease proof 不是有效 UTF-8 JSON") from exc
    if not isinstance(data, dict):
        raise CatalogError("repository lease proof 必须是 JSON 对象")
    if "schema_version" in data and (
        data.get("schema_version") != LEASE_PROOF_SCHEMA_VERSION
        or data.get("kind") != "repository-campaign-lease"
    ):
        raise CatalogError("repository lease proof schema/kind 不受支持")
    try:
        lease = RepositoryLease(**{
            key: data[key]
            for key in (
                "repo_key", "canonical_url", "campaign_id", "owner", "lease_token",
                "fencing_token", "lease_expires_at",
            )
        })
    except (KeyError, TypeError) as exc:
        raise CatalogError("repository lease proof 缺少必需字段") from exc
    if (
        not isinstance(lease.repo_key, str)
        or repository_key(lease.canonical_url) != lease.repo_key
        or not isinstance(lease.campaign_id, str)
        or not SAFE_OWNER.fullmatch(lease.campaign_id)
        or not isinstance(lease.owner, str)
        or not SAFE_OWNER.fullmatch(lease.owner)
        or not isinstance(lease.lease_token, str)
        or not LEASE_TOKEN.fullmatch(lease.lease_token)
        or not isinstance(lease.fencing_token, int)
        or isinstance(lease.fencing_token, bool)
        or lease.fencing_token < 1
        or not isinstance(lease.lease_expires_at, (int, float))
        or isinstance(lease.lease_expires_at, bool)
        or not math.isfinite(float(lease.lease_expires_at))
        or float(lease.lease_expires_at) <= 0
    ):
        raise CatalogError("repository lease proof 字段非法")
    if expected_owner is not None and lease.owner != expected_owner:
        raise CatalogError("repository lease proof 不属于当前 slot")
    expected_digest = data.get("lease_payload_sha256")
    if expected_digest is not None and expected_digest != stable_digest(lease_payload(lease)):
        raise CatalogError("repository lease proof payload 摘要不匹配")
    return lease


def write_repository_lease_proof(path: Path, lease: RepositoryLease) -> bool:
    """Atomically persist a private capability; an identical live claim is a no-op."""
    target = path.expanduser().absolute()
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if target.parent.is_symlink():
        raise CatalogError("repository lease proof 目录禁止符号链接")
    if os.name != "nt":
        target.parent.chmod(0o700)
    if target.exists() or target.is_symlink():
        existing = read_repository_lease_proof(target, expected_owner=lease.owner)
        if lease_payload(existing) == lease_payload(lease):
            return False
    document = json.dumps(
        repository_lease_proof(lease), ensure_ascii=False, indent=2
    ) + "\n"
    descriptor, raw_temp = tempfile.mkstemp(
        prefix=f".{target.name}.", suffix=".tmp", dir=target.parent
    )
    temporary = Path(raw_temp)
    try:
        if os.name != "nt":
            os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as handle:
            descriptor = -1
            handle.write(document)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, target)
        if os.name != "nt":
            target.chmod(0o600)
    finally:
        if descriptor >= 0:
            os.close(descriptor)
        with contextlib.suppress(OSError):
            temporary.unlink()
    return True


class RepositoryCatalog:
    def __init__(self, database: Path) -> None:
        self.database = database.resolve()

    def connect(self) -> sqlite3.Connection:
        self.database.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(self.database, timeout=30, isolation_level=None)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("PRAGMA busy_timeout=30000")
        self._migrate(connection)
        return connection

    @staticmethod
    def _migrate(connection: sqlite3.Connection) -> None:
        connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS repository_campaigns (
                repo_key TEXT PRIMARY KEY,
                canonical_url TEXT NOT NULL UNIQUE,
                status TEXT NOT NULL,
                campaign_id TEXT UNIQUE,
                scan_head_sha TEXT,
                scan_scope_sha256 TEXT,
                scan_complete INTEGER NOT NULL DEFAULT 0,
                lease_owner TEXT,
                lease_token TEXT,
                lease_expires_at REAL,
                fencing_token INTEGER NOT NULL DEFAULT 0,
                registered_at REAL NOT NULL,
                updated_at REAL NOT NULL,
                completed_at REAL,
                terminal_reason TEXT
            );
            CREATE TABLE IF NOT EXISTS commit_candidates (
                repo_key TEXT NOT NULL,
                fix_sha TEXT NOT NULL,
                base_sha TEXT NOT NULL,
                status TEXT NOT NULL,
                changed_paths_json TEXT NOT NULL,
                terminal_reason TEXT,
                sample_id TEXT,
                updated_at REAL NOT NULL,
                PRIMARY KEY(repo_key, fix_sha),
                UNIQUE(repo_key, base_sha, fix_sha),
                FOREIGN KEY(repo_key) REFERENCES repository_campaigns(repo_key)
            );
            CREATE UNIQUE INDEX IF NOT EXISTS candidate_sample_unique
                ON commit_candidates(sample_id) WHERE sample_id IS NOT NULL;
            CREATE TABLE IF NOT EXISTS candidate_status_events (
                event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                repo_key TEXT NOT NULL,
                fix_sha TEXT NOT NULL,
                previous_status TEXT NOT NULL,
                new_status TEXT NOT NULL,
                previous_reason TEXT,
                reason TEXT NOT NULL,
                owner TEXT NOT NULL,
                fencing_token INTEGER NOT NULL,
                created_at REAL NOT NULL,
                FOREIGN KEY(repo_key, fix_sha) REFERENCES commit_candidates(repo_key, fix_sha)
            );
            """
        )

    def register(self, url: str, *, excluded_reason: str | None = None) -> dict[str, Any]:
        canonical = canonical_repository_url(url)
        key = repository_key(canonical)
        now = time.time()
        requested_state = "excluded" if excluded_reason else "queued"
        with contextlib.closing(self.connect()) as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT * FROM repository_campaigns WHERE repo_key=?", (key,)
            ).fetchone()
            if row is None:
                connection.execute(
                    """
                    INSERT INTO repository_campaigns(
                        repo_key, canonical_url, status, registered_at, updated_at, terminal_reason
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (key, canonical, requested_state, now, now, excluded_reason),
                )
            elif row["canonical_url"] != canonical:
                connection.rollback()
                raise CatalogError("规范化仓库身份冲突")
            elif excluded_reason and row["status"] == "queued":
                connection.execute(
                    "UPDATE repository_campaigns SET status='excluded', terminal_reason=?, updated_at=? WHERE repo_key=?",
                    (excluded_reason, now, key),
                )
            connection.commit()
        return self.repository(key)

    def repository(self, key_or_url: str) -> dict[str, Any]:
        key = repository_key(key_or_url) if "://" in key_or_url else key_or_url.casefold()
        with contextlib.closing(self.connect()) as connection:
            row = connection.execute(
                "SELECT * FROM repository_campaigns WHERE repo_key=?", (key,)
            ).fetchone()
            if row is None:
                raise CatalogError(f"仓库尚未登记: {key}")
            result = dict(row)
            result["scan_complete"] = bool(result["scan_complete"])
            return result

    def claim(
        self,
        owner: str,
        *,
        key_or_url: str | None = None,
        lease_seconds: int = 900,
    ) -> RepositoryLease:
        if not SAFE_OWNER.fullmatch(owner) or lease_seconds < 30:
            raise CatalogError("owner 非法或 lease_seconds 小于 30")
        requested_key = None
        if key_or_url:
            requested_key = repository_key(key_or_url) if "://" in key_or_url else key_or_url.casefold()
        now = time.time()
        with contextlib.closing(self.connect()) as connection:
            connection.execute("BEGIN IMMEDIATE")
            owned = connection.execute(
                """
                SELECT * FROM repository_campaigns
                WHERE status IN ('leased', 'active') AND lease_owner=?
                  AND COALESCE(lease_expires_at, 0)>?
                ORDER BY repo_key
                """,
                (owner, now),
            ).fetchall()
            if len(owned) > 1:
                connection.rollback()
                raise CatalogError("catalog 已存在同一 owner 的多个有效 campaign，状态损坏")
            if owned:
                current = owned[0]
                if requested_key is not None and current["repo_key"] != requested_key:
                    connection.rollback()
                    raise CatalogError("同一 owner 已持有另一个有效 repository campaign")
                connection.rollback()
                return RepositoryLease(
                    repo_key=str(current["repo_key"]),
                    canonical_url=str(current["canonical_url"]),
                    campaign_id=str(current["campaign_id"]),
                    owner=owner,
                    lease_token=str(current["lease_token"]),
                    fencing_token=int(current["fencing_token"]),
                    lease_expires_at=float(current["lease_expires_at"]),
                )
            if requested_key:
                row = connection.execute(
                    "SELECT * FROM repository_campaigns WHERE repo_key=?", (requested_key,)
                ).fetchone()
            else:
                row = connection.execute(
                    """
                    SELECT * FROM repository_campaigns
                    WHERE status='queued'
                       OR (status IN ('leased', 'active') AND COALESCE(lease_expires_at, 0)<=?)
                    ORDER BY
                        CASE WHEN status IN ('leased', 'active') THEN 0 ELSE 1 END,
                        registered_at,
                        repo_key
                    LIMIT 1
                    """,
                    (now,),
                ).fetchone()
            if row is None:
                connection.rollback()
                raise CatalogError("没有可领取的仓库")
            if row["status"] in {"exhausted", "excluded"}:
                connection.rollback()
                raise CatalogError("仓库已耗尽或排除，禁止再次领取")
            current_status = str(row["status"])
            if current_status != "queued":
                lease_expired = float(row["lease_expires_at"] or 0) <= now
                if row["lease_owner"] != owner and not lease_expired:
                    connection.rollback()
                    raise CatalogError("仓库已由另一控制会话独占")
                campaign_id = row["campaign_id"]
                if not isinstance(campaign_id, str) or not campaign_id:
                    connection.rollback()
                    raise CatalogError("已领取仓库缺少不可变 campaign_id")
            else:
                campaign_id = f"repo-{secrets.token_hex(12)}"
            next_status = "active" if current_status == "active" else "leased"
            lease_token = secrets.token_hex(24)
            fencing = int(row["fencing_token"]) + 1
            expires = now + lease_seconds
            connection.execute(
                """
                UPDATE repository_campaigns
                SET status=?, campaign_id=?, lease_owner=?, lease_token=?,
                    lease_expires_at=?, fencing_token=?, updated_at=?
                WHERE repo_key=?
                """,
                (
                    next_status, campaign_id, owner, lease_token, expires, fencing,
                    now, row["repo_key"],
                ),
            )
            connection.commit()
            return RepositoryLease(
                repo_key=str(row["repo_key"]),
                canonical_url=str(row["canonical_url"]),
                campaign_id=campaign_id,
                owner=owner,
                lease_token=lease_token,
                fencing_token=fencing,
                lease_expires_at=expires,
            )

    @staticmethod
    def _require_lease(
        connection: sqlite3.Connection,
        repo_key: str,
        owner: str,
        lease_token: str,
        fencing_token: int,
    ) -> sqlite3.Row:
        row = connection.execute(
            "SELECT * FROM repository_campaigns WHERE repo_key=?", (repo_key.casefold(),)
        ).fetchone()
        if row is None:
            raise CatalogError("仓库尚未登记")
        if (
            row["status"] not in {"leased", "active"}
            or row["lease_owner"] != owner
            or row["lease_token"] != lease_token
            or int(row["fencing_token"]) != fencing_token
            or float(row["lease_expires_at"] or 0) <= time.time()
        ):
            raise CatalogError("仓库租约已失效或 fencing token 不匹配")
        return row

    def heartbeat(self, lease: RepositoryLease, *, lease_seconds: int = 900) -> RepositoryLease:
        if lease_seconds < 30:
            raise CatalogError("lease_seconds 小于 30")
        expires = time.time() + lease_seconds
        with contextlib.closing(self.connect()) as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._require_lease(
                connection, lease.repo_key, lease.owner, lease.lease_token, lease.fencing_token
            )
            connection.execute(
                "UPDATE repository_campaigns SET lease_expires_at=?, updated_at=? WHERE repo_key=?",
                (expires, time.time(), lease.repo_key),
            )
            connection.commit()
        return RepositoryLease(**{**lease.__dict__, "lease_expires_at": expires})

    def verify_lease(self, lease: RepositoryLease) -> dict[str, Any]:
        """Verify the capability token/fence and return the authoritative campaign row."""
        with contextlib.closing(self.connect()) as connection:
            row = self._require_lease(
                connection, lease.repo_key, lease.owner,
                lease.lease_token, lease.fencing_token,
            )
            if (
                row["canonical_url"] != lease.canonical_url
                or row["campaign_id"] != lease.campaign_id
            ):
                raise CatalogError("repository lease proof 的仓库或 campaign 身份不匹配")
            result = dict(row)
            result["scan_complete"] = bool(result["scan_complete"])
            return result

    def freeze_scan(
        self,
        lease: RepositoryLease,
        scan_head_sha: str,
        candidates: Iterable[dict[str, Any]],
    ) -> dict[str, Any]:
        if not FULL_SHA.fullmatch(scan_head_sha):
            raise CatalogError("scan_head_sha 必须是完整 commit SHA")
        normalized: list[dict[str, Any]] = []
        for item in candidates:
            fix_sha = str(item.get("fix_sha") or "")
            base_sha = str(item.get("base_sha") or "")
            paths = sorted(set(str(path) for path in item.get("changed_paths", [])))
            if not FULL_SHA.fullmatch(fix_sha) or not FULL_SHA.fullmatch(base_sha) or fix_sha == base_sha:
                raise CatalogError("candidate 必须含不同的完整 base/fix SHA")
            if not paths or any(path.startswith("/") or ".." in path.split("/") for path in paths):
                raise CatalogError("candidate.changed_paths 不是安全仓库相对路径")
            normalized.append({"fix_sha": fix_sha, "base_sha": base_sha, "changed_paths": paths})
        normalized.sort(key=lambda item: item["fix_sha"])
        if len({item["fix_sha"] for item in normalized}) != len(normalized):
            raise CatalogError("candidate fix_sha 重复")
        scope_sha = stable_digest({"scan_head_sha": scan_head_sha, "candidates": normalized})
        now = time.time()
        with contextlib.closing(self.connect()) as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = self._require_lease(
                connection, lease.repo_key, lease.owner, lease.lease_token, lease.fencing_token
            )
            if bool(row["scan_complete"]):
                if row["scan_head_sha"] != scan_head_sha or row["scan_scope_sha256"] != scope_sha:
                    connection.rollback()
                    raise CatalogError("冻结后的仓库扫描范围禁止漂移")
                connection.rollback()
                return self.repository(lease.repo_key)
            for item in normalized:
                connection.execute(
                    """
                    INSERT INTO commit_candidates(
                        repo_key, fix_sha, base_sha, status, changed_paths_json, updated_at
                    ) VALUES (?, ?, ?, 'discovered', ?, ?)
                    """,
                    (
                        lease.repo_key,
                        item["fix_sha"],
                        item["base_sha"],
                        json.dumps(item["changed_paths"], ensure_ascii=False, separators=(",", ":")),
                        now,
                    ),
                )
            connection.execute(
                """
                UPDATE repository_campaigns
                SET status='active', scan_head_sha=?, scan_scope_sha256=?,
                    scan_complete=1, updated_at=? WHERE repo_key=?
                """,
                (scan_head_sha, scope_sha, now, lease.repo_key),
            )
            connection.commit()
        return self.repository(lease.repo_key)

    def candidates(self, key_or_url: str) -> list[dict[str, Any]]:
        key = repository_key(key_or_url) if "://" in key_or_url else key_or_url.casefold()
        with contextlib.closing(self.connect()) as connection:
            rows = connection.execute(
                "SELECT * FROM commit_candidates WHERE repo_key=? ORDER BY fix_sha", (key,)
            ).fetchall()
            result = []
            for raw in rows:
                item = dict(raw)
                item["changed_paths"] = json.loads(item.pop("changed_paths_json"))
                result.append(item)
            return result

    def set_candidate_status(
        self,
        lease: RepositoryLease,
        fix_sha: str,
        status: str,
        *,
        reason: str | None = None,
        sample_id: str | None = None,
    ) -> dict[str, Any]:
        if status not in CANDIDATE_STATES or not FULL_SHA.fullmatch(fix_sha):
            raise CatalogError("candidate status 或 fix_sha 非法")
        if status in TERMINAL_CANDIDATE_STATES and not reason:
            raise CatalogError("终态 candidate 必须记录原因")
        now = time.time()
        with contextlib.closing(self.connect()) as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._require_lease(
                connection, lease.repo_key, lease.owner, lease.lease_token, lease.fencing_token
            )
            current = connection.execute(
                "SELECT * FROM commit_candidates WHERE repo_key=? AND fix_sha=?",
                (lease.repo_key, fix_sha),
            ).fetchone()
            if current is None:
                connection.rollback()
                raise CatalogError("candidate 不在冻结扫描清单中")
            if current["status"] in TERMINAL_CANDIDATE_STATES and current["status"] != status:
                connection.rollback()
                raise CatalogError("candidate 终态禁止改写")
            connection.execute(
                """
                UPDATE commit_candidates
                SET status=?, terminal_reason=?, sample_id=COALESCE(?, sample_id), updated_at=?
                WHERE repo_key=? AND fix_sha=?
                """,
                (status, reason, sample_id, now, lease.repo_key, fix_sha),
            )
            connection.commit()
        return next(item for item in self.candidates(lease.repo_key) if item["fix_sha"] == fix_sha)

    def recover_technical_calibration(
        self,
        lease: RepositoryLease,
        fix_sha: str,
        *,
        reason: str,
    ) -> dict[str, Any]:
        """Undo only a controller-confirmed calibration misclassification.

        This is deliberately narrower than ``set_candidate_status``: it cannot
        reopen accepted/rejected work or an arbitrary ineligible candidate.  The
        candidate remains unfinished as ``failed`` until the controller reruns
        calibration after the Harness defect is fixed.
        """
        if not FULL_SHA.fullmatch(fix_sha) or not isinstance(reason, str) or not reason.strip():
            raise CatalogError("技术校准恢复必须提供合法 fix_sha 与非空原因")
        reason = reason.strip()
        now = time.time()
        with contextlib.closing(self.connect()) as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._require_lease(
                connection, lease.repo_key, lease.owner, lease.lease_token, lease.fencing_token
            )
            current = connection.execute(
                "SELECT * FROM commit_candidates WHERE repo_key=? AND fix_sha=?",
                (lease.repo_key, fix_sha),
            ).fetchone()
            if current is None:
                connection.rollback()
                raise CatalogError("candidate 不在冻结扫描清单中")
            if current["status"] != "ineligible":
                connection.rollback()
                raise CatalogError("技术校准恢复只允许撤销当前 ineligible 误判")
            connection.execute(
                """
                INSERT INTO candidate_status_events(
                    repo_key, fix_sha, previous_status, new_status, previous_reason,
                    reason, owner, fencing_token, created_at
                ) VALUES (?, ?, ?, 'failed', ?, ?, ?, ?, ?)
                """,
                (
                    lease.repo_key,
                    fix_sha,
                    current["status"],
                    current["terminal_reason"],
                    reason,
                    lease.owner,
                    lease.fencing_token,
                    now,
                ),
            )
            connection.execute(
                """
                UPDATE commit_candidates
                SET status='failed', terminal_reason=?, updated_at=?
                WHERE repo_key=? AND fix_sha=?
                """,
                (reason, now, lease.repo_key, fix_sha),
            )
            connection.commit()
        return next(item for item in self.candidates(lease.repo_key) if item["fix_sha"] == fix_sha)

    def candidate_status_events(self, key_or_url: str, fix_sha: str) -> list[dict[str, Any]]:
        if not FULL_SHA.fullmatch(fix_sha):
            raise CatalogError("fix_sha 非法")
        key = repository_key(key_or_url) if "://" in key_or_url else key_or_url.casefold()
        with contextlib.closing(self.connect()) as connection:
            rows = connection.execute(
                """
                SELECT * FROM candidate_status_events
                WHERE repo_key=? AND fix_sha=? ORDER BY event_id
                """,
                (key, fix_sha),
            ).fetchall()
            return [dict(row) for row in rows]

    def complete(self, lease: RepositoryLease) -> dict[str, Any]:
        now = time.time()
        with contextlib.closing(self.connect()) as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = self._require_lease(
                connection, lease.repo_key, lease.owner, lease.lease_token, lease.fencing_token
            )
            candidates = connection.execute(
                "SELECT status FROM commit_candidates WHERE repo_key=?", (lease.repo_key,)
            ).fetchall()
            unfinished = [item["status"] for item in candidates if item["status"] not in TERMINAL_CANDIDATE_STATES]
            if not bool(row["scan_complete"]) or unfinished:
                connection.rollback()
                raise CatalogError("扫描未冻结或仍有 candidate 未进入终态，仓库不能标记耗尽")
            connection.execute(
                """
                UPDATE repository_campaigns
                SET status='exhausted', lease_owner=NULL, lease_token=NULL,
                    lease_expires_at=NULL, completed_at=?, updated_at=?
                WHERE repo_key=?
                """,
                (now, now, lease.repo_key),
            )
            connection.commit()
        repository = self.repository(lease.repo_key)
        inventory = self.candidates(lease.repo_key)
        return {
            "schema_version": 1,
            "repo_key": lease.repo_key,
            "canonical_url": lease.canonical_url,
            "campaign_id": lease.campaign_id,
            "scan_head_sha": repository["scan_head_sha"],
            "scan_scope_sha256": repository["scan_scope_sha256"],
            "candidate_count": len(inventory),
            "candidate_terminal_counts": {
                state: sum(1 for item in inventory if item["status"] == state)
                for state in sorted(TERMINAL_CANDIDATE_STATES)
            },
            "status": "exhausted",
            "completed_at": repository["completed_at"],
            "inventory_sha256": stable_digest(inventory),
        }

    def manifest_claim_errors(
        self,
        manifest: dict[str, Any],
        *,
        lease: RepositoryLease | None = None,
        expected_owner: str | None = None,
    ) -> list[str]:
        source = manifest.get("source") if isinstance(manifest.get("source"), dict) else {}
        url = source.get("upstream_repo")
        campaign_id = source.get("repository_campaign_id")
        fix_sha = source.get("fix_commit")
        base_sha = source.get("base_commit")
        if not isinstance(url, str) or not isinstance(campaign_id, str):
            return ["source 必须绑定 upstream_repo 与 repository_campaign_id"]
        try:
            repository = self.repository(url)
        except CatalogError as exc:
            return [str(exc)]
        errors: list[str] = []
        if repository.get("campaign_id") != campaign_id:
            errors.append("repository_campaign_id 与中心仓库租约不一致")
        if repository.get("status") != "active" or repository.get("scan_complete") is not True:
            errors.append("repository campaign 尚未冻结候选清单或不处于 active 状态")
        candidate = next(
            (item for item in self.candidates(url) if item["fix_sha"] == fix_sha), None
        )
        if candidate is None or candidate.get("base_sha") != base_sha:
            errors.append("base/fix commit 不在仓库冻结 candidate 清单中")
        if lease is not None:
            try:
                current = self.verify_lease(lease)
            except CatalogError as exc:
                errors.append(str(exc))
            else:
                if expected_owner is not None and lease.owner != expected_owner:
                    errors.append("repository lease proof 不属于当前 slot")
                if (
                    lease.repo_key != repository.get("repo_key")
                    or lease.canonical_url != repository.get("canonical_url")
                    or lease.campaign_id != campaign_id
                    or current.get("campaign_id") != campaign_id
                ):
                    errors.append("manifest 与当前 slot 的 repository lease proof 不一致")
        return errors


def _git(repository: Path, arguments: list[str]) -> str:
    completed = subprocess.run(
        ["git", *arguments],
        cwd=repository,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
        check=False,
    )
    if completed.returncode != 0:
        raise CatalogError(completed.stderr.strip()[:1000] or "Git 扫描失败")
    return completed.stdout


def scan_local_git_repository(repository: Path, head: str = "HEAD") -> dict[str, Any]:
    """Enumerate a frozen mechanical shortlist in a controller-only Git mirror."""
    root = repository.resolve()
    if not root.is_dir():
        raise CatalogError("本地 Git mirror 不存在")
    scan_head = _git(root, ["rev-parse", "--verify", f"{head}^{{commit}}"]).strip()
    if not FULL_SHA.fullmatch(scan_head):
        raise CatalogError("无法冻结扫描 head")
    commits = [item for item in _git(root, ["rev-list", "--topo-order", "--no-merges", scan_head]).splitlines() if item]
    candidates: list[dict[str, Any]] = []
    for fix_sha in commits:
        parents = _git(root, ["rev-list", "--parents", "-n", "1", fix_sha]).strip().split()
        if len(parents) != 2:
            continue
        base_sha = parents[1]
        raw_changes = _git(
            root,
            ["diff-tree", "--no-commit-id", "--name-only", "-r", base_sha, fix_sha],
        ).splitlines()
        paths = sorted(set(path.replace("\\", "/") for path in raw_changes if path.strip()))
        production_go = [path for path in paths if path.endswith(".go") and not path.endswith("_test.go")]
        changed_go_tests = [path for path in paths if path.endswith("_test.go")]
        if production_go and changed_go_tests:
            candidates.append({
                "fix_sha": fix_sha,
                "base_sha": base_sha,
                "changed_paths": paths,
                "production_go_paths": production_go,
                "changed_go_test_paths": changed_go_tests,
            })
    inventory = {
        "schema_version": 1,
        "repository": str(root),
        "scan_head_sha": scan_head,
        "commit_count": len(commits),
        "candidate_count": len(candidates),
        "candidates": candidates,
    }
    inventory["scan_scope_sha256"] = stable_digest({
        "scan_head_sha": scan_head,
        "candidates": [
            {key: item[key] for key in ("fix_sha", "base_sha", "changed_paths")}
            for item in candidates
        ],
    })
    return inventory
