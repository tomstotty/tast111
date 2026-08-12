#!/usr/bin/env python3
"""从公开 GitHub 仓库导入一个真实修复提交及其唯一父提交。"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import tempfile
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from urllib.parse import urlsplit


FULL_COMMIT = re.compile(r"^[0-9a-f]{40}$")
GITHUB_PATH = re.compile(
    r"^/(?P<owner>[A-Za-z0-9][A-Za-z0-9-]*)/"
    r"(?P<repo>[A-Za-z0-9][A-Za-z0-9._-]*?)(?:\.git)?$"
)


def sha256_bytes(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def contains_chinese(text: str) -> bool:
    return any("\u3400" <= char <= "\u9fff" for char in text)


def canonical_github_repository(value: str) -> str:
    """只接受无歧义的公开 GitHub HTTPS 仓库 URL，并移除可选的 .git 后缀。"""
    if not isinstance(value, str) or not value:
        raise RuntimeError("--upstream-repo 必须是非空 GitHub HTTPS URL")
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError as exc:
        raise RuntimeError("--upstream-repo 不是合法 URL") from exc
    if (
        parsed.scheme != "https"
        or parsed.hostname != "github.com"
        or parsed.username is not None
        or parsed.password is not None
        or port is not None
        or parsed.query
        or parsed.fragment
    ):
        raise RuntimeError("--upstream-repo 必须是规范的公开 GitHub HTTPS 仓库 URL")
    match = GITHUB_PATH.fullmatch(parsed.path)
    if match is None:
        raise RuntimeError("--upstream-repo 路径必须严格为 owner/repo")
    owner = match.group("owner")
    repository = match.group("repo")
    if repository in {".", ".."}:
        raise RuntimeError("--upstream-repo 仓库名无效")
    return f"https://github.com/{owner}/{repository}"


def require_full_commit(value: str, option: str) -> str:
    if not isinstance(value, str) or FULL_COMMIT.fullmatch(value) is None:
        raise RuntimeError(f"{option} 必须是 40 位小写十六进制 Git commit SHA")
    return value


def normalized_license_path(value: str) -> str:
    if not isinstance(value, str) or not value or "\\" in value:
        raise RuntimeError("--license-path 必须是仓库内的 POSIX 相对路径")
    path = PurePosixPath(value)
    if path.is_absolute() or any(part in {"", ".", ".."} for part in path.parts):
        raise RuntimeError("--license-path 必须是仓库内的 POSIX 相对路径")
    folded_parts = [part.casefold() for part in path.parts]
    name = folded_parts[-1]
    if not (
        name in {"license", "license.md", "license.txt", "copying", "notice", "notice.txt"}
        or name.startswith(("license.", "copying.", "notice."))
        or "licenses" in folded_parts[:-1]
    ):
        raise RuntimeError("--license-path 必须指向 LICENSE/COPYING/NOTICE 或 LICENSES 目录中的许可证文件")
    return path.as_posix()


LICENSE_SIGNATURES = {
    "MIT": ("permission is hereby granted, free of charge", "the software is provided \"as is\""),
    "Apache-2.0": ("apache license", "version 2.0, january 2004"),
    "BSD-2-Clause": ("redistribution and use in source and binary forms", "this software is provided"),
    "BSD-3-Clause": ("redistribution and use in source and binary forms", "this software is provided"),
    "ISC": ("permission to use, copy, modify, and/or distribute this software", "the software is provided \"as is\""),
    "MPL-2.0": ("mozilla public license", "version 2.0"),
}


def verify_license_content(spdx: str, content: bytes) -> None:
    required = LICENSE_SIGNATURES.get(spdx)
    if required is None:
        raise RuntimeError(f"--license-spdx 不在可验证列表中: {spdx}")
    try:
        normalized = content.decode("utf-8").casefold()
    except UnicodeDecodeError as exc:
        raise RuntimeError("许可证文件必须是 UTF-8 文本") from exc
    if not all(fragment in normalized for fragment in required):
        raise RuntimeError(f"许可证内容与声明的 SPDX {spdx} 不匹配")


def run_git(repo: Path, *args: str) -> str:
    environment = os.environ.copy()
    environment.update({"GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "never"})
    result = subprocess.run(
        ["git", "-C", str(repo), *args],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=environment,
        timeout=300,
        check=False,
    )
    if result.returncode != 0:
        detail = result.stderr.strip() or result.stdout.strip()
        raise RuntimeError(f"git {' '.join(args)} 失败: {detail}")
    return result.stdout.strip()


def run_git_bytes(repo: Path, *args: str) -> bytes:
    environment = os.environ.copy()
    environment.update({"GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "never"})
    result = subprocess.run(
        ["git", "-C", str(repo), *args],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=environment,
        timeout=300,
        check=False,
    )
    if result.returncode != 0:
        detail = result.stderr.decode("utf-8", "replace").strip()
        raise RuntimeError(f"git {' '.join(args)} 失败: {detail}")
    return result.stdout


def import_repository(
    *,
    target: Path,
    evidence: Path,
    upstream_repo: str,
    upstream_fix: str,
    upstream_base: str | None,
    license_spdx: str,
    license_path: str,
    benchmark_basis: str,
    _fetch_remote_for_test: str | None = None,
) -> dict[str, object]:
    """导入并核验来源；测试可注入本地 fetch remote，但正式 CLI 不暴露该入口。"""
    repository = canonical_github_repository(upstream_repo)
    fix_commit = require_full_commit(upstream_fix, "--upstream-fix")
    expected_base = (
        require_full_commit(upstream_base, "--upstream-base")
        if upstream_base is not None
        else None
    )
    reviewed_license_path = normalized_license_path(license_path)
    if not isinstance(license_spdx, str) or not license_spdx.strip():
        raise RuntimeError("--license-spdx 必须是非空字符串")
    if not isinstance(benchmark_basis, str) or not contains_chinese(benchmark_basis):
        raise RuntimeError("--benchmark-basis 必须使用中文说明")

    target = target.resolve()
    evidence = evidence.resolve()
    if target.exists() or target.is_symlink():
        raise RuntimeError(f"目标目录已存在: {target}")
    if evidence.exists() or evidence.is_symlink():
        raise RuntimeError(f"来源证据已存在: {evidence}")
    if evidence == target or target in evidence.parents:
        raise RuntimeError("来源证据必须位于导入的 Git 仓库之外")
    target.parent.mkdir(parents=True, exist_ok=True)

    fetch_remote = _fetch_remote_for_test or repository
    is_test_double = _fetch_remote_for_test is not None
    with tempfile.TemporaryDirectory(
        prefix="go-factory-github-import-",
        dir=target.parent,
    ) as temporary:
        staging = Path(temporary) / "repository"
        staging.mkdir()
        run_git(staging, "init", "--quiet")
        run_git(staging, "config", "core.autocrlf", "false")
        run_git(staging, "remote", "add", "origin", fetch_remote)
        run_git(
            staging,
            "-c",
            "credential.helper=",
            "fetch",
            "--quiet",
            "--no-tags",
            "--depth=2",
            "origin",
            fix_commit,
        )

        resolved_fix = run_git(staging, "rev-parse", "--verify", "FETCH_HEAD^{commit}")
        if resolved_fix != fix_commit:
            raise RuntimeError(
                f"GitHub 返回的 fix commit 与请求不一致: 请求 {fix_commit}，实际 {resolved_fix}"
            )

        parent_fields = run_git(
            staging,
            "rev-list",
            "--parents",
            "-n",
            "1",
            fix_commit,
        ).split()
        if len(parent_fields) != 2 or parent_fields[0] != fix_commit:
            raise RuntimeError("upstream fix 必须是恰好只有一个父提交的非 merge commit")
        base_commit = parent_fields[1]
        require_full_commit(base_commit, "fix 的父提交")
        if expected_base is not None and expected_base != base_commit:
            raise RuntimeError(
                f"--upstream-base 与 fix 的唯一父提交不一致: 期望 {expected_base}，实际 {base_commit}"
            )

        resolved_base = run_git(staging, "rev-parse", "--verify", f"{base_commit}^{{commit}}")
        if resolved_base != base_commit:
            raise RuntimeError("fix 的父提交无法解析为精确 Git commit")
        base_tree = run_git(staging, "rev-parse", "--verify", f"{base_commit}^{{tree}}")
        fix_tree = run_git(staging, "rev-parse", "--verify", f"{fix_commit}^{{tree}}")
        if base_tree == fix_tree:
            raise RuntimeError("base 与 fix 的 Git tree 完全相同，不能构成修复候选")

        base_license = run_git_bytes(staging, "show", f"{base_commit}:{reviewed_license_path}")
        fix_license = run_git_bytes(staging, "show", f"{fix_commit}:{reviewed_license_path}")
        verify_license_content(license_spdx.strip(), base_license)
        verify_license_content(license_spdx.strip(), fix_license)

        run_git(staging, "update-ref", "refs/go-data-factory/base", base_commit)
        run_git(staging, "update-ref", "refs/go-data-factory/fix", fix_commit)
        run_git(staging, "checkout", "--quiet", "--detach", fix_commit)
        # 测试仅替换 fetch 地址；落盘仓库仍只声明经过校验的规范 GitHub origin。
        run_git(staging, "remote", "set-url", "origin", repository)
        origin = canonical_github_repository(run_git(staging, "remote", "get-url", "origin"))
        if origin != repository:
            raise RuntimeError("本地仓库 origin 与上游 GitHub 仓库不一致")

        record: dict[str, object] = {
            "schema_version": 2,
            "import_method": "git-fetch-test-double" if is_test_double else "git-fetch",
            "production_eligible": not is_test_double,
            "imported_at": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
            "upstream": {
                "repository": repository,
                "base_commit": base_commit,
                "fix_commit": fix_commit,
                "fix_parent": base_commit,
                "base_tree": base_tree,
                "fix_tree": fix_tree,
            },
            "local_repository": {
                "path": str(target),
                "origin": origin,
                "base_commit": base_commit,
                "fix_commit": fix_commit,
                "base_tree": base_tree,
                "fix_tree": fix_tree,
            },
            "license_review": {
                "spdx": license_spdx.strip(),
                "confirmed": True,
                "content_signature_verified": True,
                "base": {
                    "path": reviewed_license_path,
                    "sha256": sha256_bytes(base_license),
                },
                "fix": {
                    "path": reviewed_license_path,
                    "sha256": sha256_bytes(fix_license),
                },
            },
            "benchmark_review": {
                "confirmed_not_from_benchmark": True,
                "basis": benchmark_basis,
            },
        }
        staging.replace(target)

    evidence.parent.mkdir(parents=True, exist_ok=True)
    evidence.write_text(
        json.dumps(record, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return record


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="从公开 GitHub 仓库导入真实修复 commit 及其唯一父提交"
    )
    parser.add_argument("--target", type=Path, required=True, help="本地 Git 仓库目标目录")
    parser.add_argument("--evidence", type=Path, required=True, help="来源证据 JSON 输出路径")
    parser.add_argument("--upstream-repo", required=True, help="规范 GitHub 仓库 HTTPS URL")
    parser.add_argument("--upstream-fix", required=True, help="上游修复提交的完整 40 位 SHA")
    parser.add_argument(
        "--upstream-base",
        help="可选：预期基线提交的完整 40 位 SHA；必须等于 fix 的唯一父提交",
    )
    parser.add_argument("--license-spdx", required=True, help="已核验的许可证 SPDX 标识")
    parser.add_argument(
        "--license-path",
        default="LICENSE",
        help="两个提交中许可证文件的仓库内相对路径，默认 LICENSE",
    )
    parser.add_argument("--benchmark-basis", required=True, help="中文说明：为何该来源不是 benchmark")
    return parser


def main() -> int:
    args = build_parser().parse_args()
    record = import_repository(
        target=args.target,
        evidence=args.evidence,
        upstream_repo=args.upstream_repo,
        upstream_fix=args.upstream_fix,
        upstream_base=args.upstream_base,
        license_spdx=args.license_spdx,
        license_path=args.license_path,
        benchmark_basis=args.benchmark_basis,
    )
    print(json.dumps(record, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
