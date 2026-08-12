#!/usr/bin/env python3
"""Deterministic repository campaign CLI; never invokes the task model."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path


sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from repository_catalog import (  # noqa: E402
    CatalogError,
    RepositoryCatalog,
    RepositoryLease,
    canonical_repository_url,
    read_repository_lease_proof,
    repository_key,
    scan_local_git_repository,
    stable_digest,
    write_repository_lease_proof,
)


DEFAULT_CONFIG = Path(__file__).resolve().parents[1] / "config" / "default.json"


def database_default() -> Path:
    """Resolve the one shared catalog database without falling back into the code tree."""
    raw_state_root = os.environ.get("GO_FACTORY_STATE_ROOT")
    if not isinstance(raw_state_root, str) or not raw_state_root.strip():
        raise CatalogError("缺少共享 GO_FACTORY_STATE_ROOT，禁止把仓库状态落到 Harness 代码树")
    state_root = Path(raw_state_root.strip()).expanduser()
    if not state_root.is_absolute():
        raise CatalogError("GO_FACTORY_STATE_ROOT 必须是绝对路径")
    state_root = state_root.resolve(strict=False)
    harness_root = Path(__file__).resolve().parents[1]
    if (
        state_root == harness_root
        or state_root.is_relative_to(harness_root)
        or harness_root.is_relative_to(state_root)
    ):
        raise CatalogError("GO_FACTORY_STATE_ROOT 必须与 Harness 代码树完全分离")

    configured = os.environ.get("GO_FACTORY_DATABASE_PATH")
    database = (
        Path(configured.strip()).expanduser()
        if isinstance(configured, str) and configured.strip()
        else state_root / "control.sqlite3"
    )
    if not database.is_absolute():
        raise CatalogError("GO_FACTORY_DATABASE_PATH 必须是绝对路径")
    database = database.resolve(strict=False)
    if database == state_root or not database.is_relative_to(state_root):
        raise CatalogError("仓库 campaign 数据库必须位于共享 GO_FACTORY_STATE_ROOT 内")
    return database


def lease_from_file(
    path: Path, *, expected_owner: str | None = None
) -> RepositoryLease:
    return read_repository_lease_proof(path, expected_owner=expected_owner)


def production_lease_path(owner: str) -> Path:
    state_root = Path(os.environ["GO_FACTORY_STATE_ROOT"]).expanduser().resolve()
    return state_root / "repository-leases" / f"{owner}.json"


def write_json(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def configured_repository_exclusion_reason(repository: str) -> str | None:
    """Return the persistent source-policy exclusion before a campaign is queued."""
    canonical = canonical_repository_url(repository)
    try:
        defaults = json.loads(DEFAULT_CONFIG.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise CatalogError(f"无法读取仓库排除策略: {exc}") from exc
    policy = defaults.get("source_policy")
    if not isinstance(policy, dict):
        raise CatalogError("config/default.json 缺少 source_policy")

    excluded_repositories = policy.get("excluded_repositories")
    excluded_owners = policy.get("excluded_repository_owners")
    if not isinstance(excluded_repositories, list) or not all(
        isinstance(value, str) for value in excluded_repositories
    ):
        raise CatalogError("source_policy.excluded_repositories 必须是字符串数组")
    if not isinstance(excluded_owners, list) or not all(
        isinstance(value, str) and value.strip() for value in excluded_owners
    ):
        raise CatalogError("source_policy.excluded_repository_owners 必须是非空字符串数组")

    key = repository_key(canonical)
    for excluded in excluded_repositories:
        try:
            excluded_key = repository_key(excluded)
        except CatalogError as exc:
            raise CatalogError(f"排除策略含非法仓库 URL: {excluded!r}") from exc
        if key == excluded_key:
            return "source_policy 明确排除的历史仓库"

    owner = key.split("/", 1)[0]
    if owner in {value.casefold() for value in excluded_owners}:
        return "source_policy 明确排除的 GitHub owner"
    return None


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(description="管理仓库独占 campaign 与候选提交清单")
    root.add_argument(
        "--database",
        type=Path,
        help="显式的本地开发数据库；生产默认使用 GO_FACTORY_STATE_ROOT/control.sqlite3",
    )
    commands = root.add_subparsers(dest="command", required=True)

    item = commands.add_parser("register")
    item.add_argument("repository")
    item.add_argument("--excluded-reason")

    item = commands.add_parser("claim")
    item.add_argument("--owner", required=True)
    item.add_argument("--repository")
    item.add_argument("--lease-seconds", type=int, default=900)
    item.add_argument("--output", type=Path, required=True)

    item = commands.add_parser("heartbeat")
    item.add_argument("lease", type=Path)
    item.add_argument("--lease-seconds", type=int, default=900)

    item = commands.add_parser("verify-lease")
    item.add_argument("lease", type=Path)
    item.add_argument("--owner")
    item.add_argument("--manifest", type=Path)

    item = commands.add_parser("scan-local")
    item.add_argument("repository", type=Path)
    item.add_argument("--head", default="HEAD")
    item.add_argument("--output", type=Path, required=True)

    item = commands.add_parser("freeze-scan")
    item.add_argument("lease", type=Path)
    item.add_argument("inventory", type=Path)

    item = commands.add_parser("candidate")
    item.add_argument("lease", type=Path)
    item.add_argument("fix_sha")
    item.add_argument("status")
    item.add_argument("--reason")
    item.add_argument("--sample-id")

    item = commands.add_parser("recover-technical-calibration")
    item.add_argument("lease", type=Path)
    item.add_argument("fix_sha")
    item.add_argument("--reason", required=True)

    item = commands.add_parser("complete")
    item.add_argument("lease", type=Path)
    item.add_argument("--output", type=Path, required=True)

    item = commands.add_parser("status")
    item.add_argument("repository")
    return root


def main() -> int:
    args = parser().parse_args()
    try:
        catalog = RepositoryCatalog(args.database or database_default())
        if args.command == "register":
            exclusion = args.excluded_reason or configured_repository_exclusion_reason(
                args.repository
            )
            result = catalog.register(args.repository, excluded_reason=exclusion)
        elif args.command == "claim":
            runtime_owner = os.environ.get("GO_FACTORY_INSTANCE_ID")
            if runtime_owner is not None and args.owner != runtime_owner:
                raise CatalogError("claim owner 与当前 slot 身份不一致")
            if args.database is None and args.output.resolve(strict=False) != production_lease_path(args.owner):
                raise CatalogError("生产 lease proof 必须写入当前 slot 专属路径")
            lease = catalog.claim(
                args.owner,
                key_or_url=args.repository,
                lease_seconds=args.lease_seconds,
            )
            changed = write_repository_lease_proof(args.output, lease)
            result = {
                "repo_key": lease.repo_key,
                "canonical_url": lease.canonical_url,
                "campaign_id": lease.campaign_id,
                "owner": lease.owner,
                "fencing_token": lease.fencing_token,
                "lease_expires_at": lease.lease_expires_at,
                "lease_token_sha256": stable_digest(lease.lease_token),
                "proof": str(args.output.resolve()),
                "proof_changed": changed,
            }
        elif args.command == "heartbeat":
            runtime_owner = os.environ.get("GO_FACTORY_INSTANCE_ID")
            lease = catalog.heartbeat(
                lease_from_file(args.lease, expected_owner=runtime_owner),
                lease_seconds=args.lease_seconds,
            )
            write_repository_lease_proof(args.lease, lease)
            result = {
                "repo_key": lease.repo_key,
                "campaign_id": lease.campaign_id,
                "owner": lease.owner,
                "fencing_token": lease.fencing_token,
                "lease_expires_at": lease.lease_expires_at,
                "lease_token_sha256": stable_digest(lease.lease_token),
                "verified": True,
            }
        elif args.command == "verify-lease":
            lease = read_repository_lease_proof(
                args.lease,
                expected_owner=args.owner or os.environ.get("GO_FACTORY_INSTANCE_ID"),
            )
            repository = catalog.verify_lease(lease)
            errors: list[str] = []
            if args.manifest is not None:
                manifest = json.loads(args.manifest.read_text(encoding="utf-8"))
                errors = catalog.manifest_claim_errors(
                    manifest, lease=lease, expected_owner=args.owner
                )
            if errors:
                raise CatalogError("; ".join(errors))
            result = {
                "verified": True,
                "repo_key": lease.repo_key,
                "canonical_url": lease.canonical_url,
                "campaign_id": lease.campaign_id,
                "owner": lease.owner,
                "fencing_token": lease.fencing_token,
                "lease_expires_at": repository["lease_expires_at"],
                "lease_token_sha256": stable_digest(lease.lease_token),
                "scan_scope_sha256": repository["scan_scope_sha256"],
                "manifest_bound": args.manifest is not None,
            }
        elif args.command == "scan-local":
            result = scan_local_git_repository(args.repository, args.head)
            write_json(args.output, result)
        elif args.command == "freeze-scan":
            inventory = json.loads(args.inventory.read_text(encoding="utf-8"))
            result = catalog.freeze_scan(
                lease_from_file(
                    args.lease,
                    expected_owner=os.environ.get("GO_FACTORY_INSTANCE_ID"),
                ),
                inventory["scan_head_sha"],
                inventory["candidates"],
            )
        elif args.command == "candidate":
            result = catalog.set_candidate_status(
                lease_from_file(
                    args.lease,
                    expected_owner=os.environ.get("GO_FACTORY_INSTANCE_ID"),
                ),
                args.fix_sha,
                args.status,
                reason=args.reason,
                sample_id=args.sample_id,
            )
        elif args.command == "recover-technical-calibration":
            result = catalog.recover_technical_calibration(
                lease_from_file(
                    args.lease,
                    expected_owner=os.environ.get("GO_FACTORY_INSTANCE_ID"),
                ),
                args.fix_sha,
                reason=args.reason,
            )
        elif args.command == "complete":
            result = catalog.complete(lease_from_file(
                args.lease,
                expected_owner=os.environ.get("GO_FACTORY_INSTANCE_ID"),
            ))
            write_json(args.output, result)
        elif args.command == "status":
            repository = catalog.repository(args.repository)
            result = {"repository": repository, "candidates": catalog.candidates(args.repository)}
        else:
            raise CatalogError("未知 command")
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except (CatalogError, OSError, ValueError, KeyError, json.JSONDecodeError) as exc:
        print(str(exc), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
