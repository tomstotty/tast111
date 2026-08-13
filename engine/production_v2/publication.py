"""Windows 原生 v2 的洁净、创建式 Git 发布。

发布阶段不运行测试，也不信任输入工作区中的 Git 历史。它从已验收的故障普通文件树重建一个
只有单次人工提交的新仓库，核对公开复现测试覆盖层，再以
``force-with-lease=<ref>:`` 保证远端分支只能创建、不能覆盖。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
import uuid
from dataclasses import asdict, dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Iterable, Mapping, Sequence


class PublicationError(RuntimeError):
    """发布输入、公开卫生检查或远端复验不满足要求。"""


AUTHOR_NAME = "Go Task Maintainer"
AUTHOR_EMAIL = "go-task-maintainer@users.noreply.github.com"
COMMIT_MESSAGE = "Reproduce repository bug"
COMMIT_DATE = "2000-01-01T00:00:00+00:00"

_BRANCH_COMPONENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.-]{0,63}$")
_TASK_TYPE = re.compile(r"^[a-z][a-z0-9-]{0,31}$")
_GIT_SHA = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
_CONTENT_SHA = re.compile(r"^[0-9a-f]{64}$")
_FORBIDDEN_PATH_PARTS = {
    ".agents",
    ".codex",
    ".factory",
    ".factory-cache",
    "automation",
    "automation-artifacts",
    "factory-controller",
    "go-harness",
    "go_harness",
    "production_v2",
}
_FORBIDDEN_PATH_FRAGMENTS = (
    "controller-review",
    "controller_review",
    "factoryboundary",
    "formal-export-receipt",
    "internal-manifest",
    "trajectory.jsonl",
)
_FORBIDDEN_ASCII = re.compile(
    rb"(?:\bai[ _-]*agent\b|\btask[ _-]*agent\b|\bcodex\b|\bopenai\b|"
    rb"\bgo[_-]harness\b|\bfactory[ _-]*controller\b|\bharness[ _-]*metadata\b|"
    rb"\bautomation[ _-]*(?:metadata|workflow|controller|pipeline)\b|"
    rb"\binternal[ _-]*only\b)",
    re.IGNORECASE,
)
_FORBIDDEN_UTF8 = tuple(
    value.encode("utf-8")
    for value in ("自动化流程", "自动化控制", "内部轨迹", "模型轨迹")
)


@dataclass(frozen=True)
class PublicationRequest:
    """一次发布所需的全部冻结输入。"""

    candidate_root: Path | str
    hidden_overlay_root: Path | str
    hidden_paths: Sequence[str]
    remote_url: str
    task_type: str
    repo_slug: str
    sequence: int
    receipt_path: Path | str
    scratch_root: Path | str


@dataclass(frozen=True)
class PublicationReceipt:
    schema_version: int
    identity_sha256: str
    remote_identity_sha256: str
    branch: str
    remote_sha: str
    candidate_manifest_sha256: str
    hidden_overlay_manifest_sha256: str
    published_tree_manifest_sha256: str
    remote_tree_manifest_sha256: str
    hidden_test_sha256: Mapping[str, str]
    file_count: int
    author_name: str
    author_email: str
    commit_message: str
    history_commit_count: int
    remote_verified: bool

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class _GitResult:
    stdout: str
    stderr: str
    returncode: int


def _sha256_bytes(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _manifest_sha256(manifest: Mapping[str, str]) -> str:
    payload = json.dumps(
        dict(sorted(manifest.items())),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return _sha256_bytes(payload)


def _is_link_or_reparse(path: Path) -> bool:
    info = path.lstat()
    attributes = getattr(info, "st_file_attributes", 0)
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    return stat.S_ISLNK(info.st_mode) or bool(attributes & reparse_flag)


def _real_directory(path: Path | str, label: str) -> Path:
    candidate = Path(path)
    if not candidate.is_dir():
        raise PublicationError(f"{label} 必须是已存在目录")
    if _is_link_or_reparse(candidate):
        raise PublicationError(f"{label} 不能是链接、junction 或重解析点")
    return candidate.resolve(strict=True)


def _owned_directory(path: Path | str, label: str) -> Path:
    candidate = Path(path)
    candidate.mkdir(parents=True, exist_ok=True)
    if not candidate.is_dir() or _is_link_or_reparse(candidate):
        raise PublicationError(f"{label} 不能是链接、junction 或重解析点")
    return candidate.resolve(strict=True)


def _assert_regular_tree(root: Path, *, ignore_git: bool) -> None:
    for path in root.rglob("*"):
        relative = path.relative_to(root)
        if ignore_git and relative.parts and relative.parts[0].casefold() == ".git":
            # .git 仍需检查根节点，避免用链接把复制排除规则变成越界入口。
            if len(relative.parts) == 1 and _is_link_or_reparse(path):
                raise PublicationError("候选 .git 不能是链接、junction 或重解析点")
            continue
        info = path.lstat()
        attributes = getattr(info, "st_file_attributes", 0)
        reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
        if stat.S_ISLNK(info.st_mode) or bool(attributes & reparse_flag):
            raise PublicationError(
                f"源码树包含链接、junction 或重解析点: {relative.as_posix()}"
            )
        if not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)):
            raise PublicationError(f"源码树包含非常规文件: {relative.as_posix()}")


def _normalize_relative(value: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise PublicationError("公开复现测试路径不能为空")
    if "\\" in value:
        value = value.replace("\\", "/")
    path = PurePosixPath(value)
    if path.is_absolute() or not path.parts:
        raise PublicationError(f"公开复现测试路径必须是相对路径: {value}")
    if any(part in {"", ".", ".."} for part in path.parts):
        raise PublicationError(f"公开复现测试路径禁止越界: {value}")
    if any(":" in part or "\x00" in part for part in path.parts):
        raise PublicationError(f"公开复现测试路径包含非法字符: {value}")
    if any(part.casefold() == ".git" for part in path.parts):
        raise PublicationError("公开复现测试不能写入 .git")
    return path.as_posix()


def _file_manifest(root: Path, *, ignore_git: bool = True) -> dict[str, str]:
    result: dict[str, str] = {}
    for path in sorted(root.rglob("*"), key=lambda item: item.as_posix().casefold()):
        relative = path.relative_to(root)
        if ignore_git and relative.parts and relative.parts[0].casefold() == ".git":
            continue
        if path.is_file():
            result[relative.as_posix()] = _sha256_file(path)
    return result


def _validate_hidden_overlay(
    overlay_root: Path, hidden_paths: Sequence[str]
) -> tuple[tuple[str, ...], dict[str, str]]:
    normalized = tuple(_normalize_relative(value) for value in hidden_paths)
    if not normalized:
        raise PublicationError("发布必须显式提供公开复现测试清单")
    folded = [value.casefold() for value in normalized]
    if len(set(folded)) != len(folded):
        raise PublicationError("公开复现测试清单存在重复或大小写冲突路径")

    actual = _file_manifest(overlay_root, ignore_git=False)
    actual_folded = [key.casefold() for key in actual]
    if len(set(actual_folded)) != len(actual_folded):
        raise PublicationError("公开复现测试覆盖层包含 Windows 大小写冲突路径")
    if set(actual) != set(normalized):
        missing = sorted(set(normalized) - set(actual))
        extra = sorted(set(actual) - set(normalized))
        raise PublicationError(
            f"公开复现测试覆盖层与清单不一致，missing={missing}, extra={extra}"
        )
    manifest = {relative: actual[relative] for relative in normalized}
    return normalized, manifest


def _copy_candidate(candidate_root: Path, destination: Path) -> None:
    shutil.copytree(
        candidate_root,
        destination,
        symlinks=True,
        ignore=lambda _directory, names: [
            name for name in names if name.casefold() == ".git"
        ],
    )


def _apply_overlay(
    published_root: Path, overlay_root: Path, hidden_paths: Iterable[str]
) -> None:
    for relative in hidden_paths:
        source = overlay_root.joinpath(*PurePosixPath(relative).parts)
        if not source.is_file() or _is_link_or_reparse(source):
            raise PublicationError(f"公开复现测试不是普通文件: {relative}")
        destination = published_root.joinpath(*PurePosixPath(relative).parts)
        destination.parent.mkdir(parents=True, exist_ok=True)
        if destination.exists() and _is_link_or_reparse(destination):
            raise PublicationError(f"公开复现测试目标是链接或重解析点: {relative}")
        shutil.copy2(source, destination)


def _contains_forbidden_text(path: Path) -> bool:
    tail = b""
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            content = tail + block
            if _FORBIDDEN_ASCII.search(content) is not None or any(
                marker in content for marker in _FORBIDDEN_UTF8
            ):
                return True
            # 最长标记远小于 256 字节；保留尾部以覆盖分块边界。
            tail = content[-256:]
    return False


def _public_hygiene(root: Path) -> None:
    manifest = _file_manifest(root)
    if not manifest:
        raise PublicationError("发布树不能为空")
    for relative in manifest:
        lowered = relative.casefold()
        parts = PurePosixPath(lowered).parts
        if any(part in _FORBIDDEN_PATH_PARTS for part in parts) or any(
            fragment in lowered for fragment in _FORBIDDEN_PATH_FRAGMENTS
        ):
            raise PublicationError(f"公开树包含内部文件痕迹: {relative}")
        path = root.joinpath(*PurePosixPath(relative).parts)
        if _contains_forbidden_text(path):
            raise PublicationError(f"公开树包含内部文本痕迹: {relative}")


def _git_environment() -> dict[str, str]:
    environment = dict(os.environ)
    for key in tuple(environment):
        if key in {
            "GIT_ALTERNATE_OBJECT_DIRECTORIES",
            "GIT_COMMON_DIR",
            "GIT_DIR",
            "GIT_INDEX_FILE",
            "GIT_OBJECT_DIRECTORY",
            "GIT_WORK_TREE",
        } or key == "GIT_CONFIG_COUNT" or key.startswith(
            ("GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_")
        ):
            environment.pop(key, None)
    environment.update(
        {
            "GIT_AUTHOR_NAME": AUTHOR_NAME,
            "GIT_AUTHOR_EMAIL": AUTHOR_EMAIL,
            "GIT_COMMITTER_NAME": AUTHOR_NAME,
            "GIT_COMMITTER_EMAIL": AUTHOR_EMAIL,
            "GIT_AUTHOR_DATE": COMMIT_DATE,
            "GIT_COMMITTER_DATE": COMMIT_DATE,
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
        }
    )
    return environment


def _run_git(
    arguments: Sequence[str],
    *,
    cwd: Path | None = None,
    check: bool = True,
) -> _GitResult:
    if not arguments or any(not isinstance(value, str) for value in arguments):
        raise PublicationError("Git 参数必须是非空字符串列表")
    try:
        completed = subprocess.run(
            ["git", *arguments],
            cwd=str(cwd) if cwd is not None else None,
            env=_git_environment(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=180,
            check=False,
            shell=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise PublicationError("Git 操作无法完成") from exc
    result = _GitResult(
        stdout=completed.stdout,
        stderr=completed.stderr,
        returncode=completed.returncode,
    )
    if check and result.returncode != 0:
        # 不回显命令和远端地址，避免凭据型 URL 进入日志或收据。
        raise PublicationError(
            f"Git {arguments[0]} 失败并已关闭发布，returncode={result.returncode}"
        )
    return result


def _remote_ref(remote_url: str, branch: str) -> str | None:
    reference = f"refs/heads/{branch}"
    result = _run_git(["ls-remote", "--heads", remote_url, reference])
    lines = [line.strip() for line in result.stdout.splitlines() if line.strip()]
    if not lines:
        return None
    parsed: list[str] = []
    for line in lines:
        fields = line.split()
        if len(fields) != 2 or fields[1] != reference or not _GIT_SHA.fullmatch(fields[0]):
            raise PublicationError("远端分支回读格式不合法")
        parsed.append(fields[0])
    if len(parsed) != 1:
        raise PublicationError("远端分支回读不是唯一结果")
    return parsed[0]


def _branch_name(task_type: str, repo_slug: str, sequence: int) -> str:
    if not isinstance(task_type, str) or not _TASK_TYPE.fullmatch(task_type):
        raise PublicationError("task_type 只能是小写字母、数字和连字符")
    if not isinstance(repo_slug, str) or not _BRANCH_COMPONENT.fullmatch(repo_slug):
        raise PublicationError("repo_slug 只能是字母、数字、点和连字符")
    if isinstance(sequence, bool) or not isinstance(sequence, int) or not 1 <= sequence <= 999:
        raise PublicationError("sequence 必须是 1..999 的整数")
    return f"{task_type}_{repo_slug}_{sequence:03d}"


def _remote_identity(remote_url: str) -> tuple[str, str, Path | None]:
    if not isinstance(remote_url, str) or not remote_url.strip():
        raise PublicationError("remote_url 不能为空")
    value = remote_url.strip()
    if any(ord(character) < 32 for character in value):
        raise PublicationError("remote_url 包含控制字符")
    local = Path(value)
    local_path: Path | None = None
    if local.exists():
        if _is_link_or_reparse(local):
            raise PublicationError("本地 Git 远端不能是链接、junction 或重解析点")
        local_path = local.resolve(strict=True)
        value = str(local_path)
    return value, _sha256_bytes(value.encode("utf-8")), local_path


def _paths_overlap(left: Path, right: Path) -> bool:
    return left == right or left in right.parents or right in left.parents


def _identity(
    *,
    branch: str,
    remote_identity_sha256: str,
    candidate_manifest_sha256: str,
    overlay_manifest_sha256: str,
    published_manifest_sha256: str,
    hidden_manifest: Mapping[str, str],
) -> str:
    value = {
        "schema_version": 1,
        "branch": branch,
        "remote_identity_sha256": remote_identity_sha256,
        "candidate_manifest_sha256": candidate_manifest_sha256,
        "hidden_overlay_manifest_sha256": overlay_manifest_sha256,
        "published_tree_manifest_sha256": published_manifest_sha256,
        "hidden_test_sha256": dict(sorted(hidden_manifest.items())),
        "author_name": AUTHOR_NAME,
        "author_email": AUTHOR_EMAIL,
        "commit_message": COMMIT_MESSAGE,
        "commit_date": COMMIT_DATE,
    }
    payload = json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    return _sha256_bytes(payload)


def _load_receipt(path: Path) -> dict[str, Any]:
    if not path.is_file() or _is_link_or_reparse(path):
        raise PublicationError("publication receipt 必须是普通 JSON 文件")
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise PublicationError("publication receipt 无法读取") from exc
    if not isinstance(value, dict):
        raise PublicationError("publication receipt 顶层必须是对象")
    return value


def _write_receipt_atomic(path: Path, receipt: PublicationReceipt) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if _is_link_or_reparse(path.parent):
        raise PublicationError("receipt 目录不能是链接、junction 或重解析点")
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    payload = receipt.as_dict()
    try:
        with temporary.open("x", encoding="utf-8", newline="\n") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        try:
            # 同目录临时文件先完整 fsync，再用硬链接原子发布；与 os.replace
            # 不同，这在并发写入时绝不会覆盖已存在的不可变收据。
            os.link(temporary, path)
        except FileExistsError as exc:
            raise PublicationError("publication receipt 已存在，禁止覆盖") from exc
        except OSError as exc:
            raise PublicationError("publication receipt 无法原子发布") from exc
    finally:
        temporary.unlink(missing_ok=True)


def _receipt_from_dict(value: Mapping[str, Any]) -> PublicationReceipt:
    expected = {
        "schema_version",
        "identity_sha256",
        "remote_identity_sha256",
        "branch",
        "remote_sha",
        "candidate_manifest_sha256",
        "hidden_overlay_manifest_sha256",
        "published_tree_manifest_sha256",
        "remote_tree_manifest_sha256",
        "hidden_test_sha256",
        "file_count",
        "author_name",
        "author_email",
        "commit_message",
        "history_commit_count",
        "remote_verified",
    }
    if set(value) != expected:
        raise PublicationError("publication receipt 字段不合法")
    try:
        receipt = PublicationReceipt(**dict(value))
    except TypeError as exc:
        raise PublicationError("publication receipt 结构不合法") from exc
    sha_fields = (
        receipt.identity_sha256,
        receipt.remote_identity_sha256,
        receipt.remote_sha,
        receipt.candidate_manifest_sha256,
        receipt.hidden_overlay_manifest_sha256,
        receipt.published_tree_manifest_sha256,
        receipt.remote_tree_manifest_sha256,
    )
    if (
        receipt.schema_version != 1
        or any(
            not isinstance(item, str)
            or not _CONTENT_SHA.fullmatch(item)
            for item in sha_fields[:2]
        )
        or not isinstance(receipt.remote_sha, str)
        or not _GIT_SHA.fullmatch(receipt.remote_sha)
        or any(
            not isinstance(item, str)
            or not _CONTENT_SHA.fullmatch(item)
            for item in sha_fields[3:]
        )
        or not isinstance(receipt.hidden_test_sha256, dict)
        or not receipt.hidden_test_sha256
        or any(
            not isinstance(key, str)
            or not isinstance(digest, str)
            or not _CONTENT_SHA.fullmatch(digest)
            for key, digest in receipt.hidden_test_sha256.items()
        )
        or isinstance(receipt.file_count, bool)
        or not isinstance(receipt.file_count, int)
        or receipt.file_count < len(receipt.hidden_test_sha256)
        or receipt.author_name != AUTHOR_NAME
        or receipt.author_email != AUTHOR_EMAIL
        or receipt.commit_message != COMMIT_MESSAGE
        or receipt.history_commit_count != 1
        or receipt.remote_verified is not True
        or receipt.published_tree_manifest_sha256
        != receipt.remote_tree_manifest_sha256
    ):
        raise PublicationError("publication receipt 内容不满足洁净发布约定")
    return receipt


def _initialize_clean_repository(root: Path, branch: str) -> str:
    _run_git(["init", "--quiet"], cwd=root)
    _run_git(["config", "user.name", AUTHOR_NAME], cwd=root)
    _run_git(["config", "user.email", AUTHOR_EMAIL], cwd=root)
    _run_git(["config", "commit.gpgsign", "false"], cwd=root)
    _run_git(["config", "core.autocrlf", "false"], cwd=root)
    _run_git(["checkout", "--quiet", "--orphan", branch], cwd=root)
    # 发布树已经通过卫生检查；force 只用于确保被上游 .gitignore 忽略的隐藏
    # 测试仍进入最终分支，不会把 .git（仓库元数据）加入索引。
    _run_git(["add", "--force", "--all"], cwd=root)
    _run_git(
        ["commit", "--quiet", "--no-verify", "--no-gpg-sign", "-m", COMMIT_MESSAGE],
        cwd=root,
    )
    sha = _run_git(["rev-parse", "HEAD"], cwd=root).stdout.strip()
    if not _GIT_SHA.fullmatch(sha):
        raise PublicationError("本地洁净提交 SHA 不合法")
    return sha


def _clone_and_verify(
    *,
    source_url: str,
    branch: str,
    expected_sha: str,
    expected_manifest: Mapping[str, str],
    expected_hidden: Mapping[str, str],
    checkout_root: Path,
) -> tuple[str, int]:
    _run_git(
        [
            "-c",
            "core.autocrlf=false",
            "clone",
            "--quiet",
            "--no-hardlinks",
            "--single-branch",
            "--branch",
            branch,
            source_url,
            str(checkout_root),
        ]
    )
    _assert_regular_tree(checkout_root, ignore_git=True)
    _public_hygiene(checkout_root)
    remote_manifest = _file_manifest(checkout_root)
    if remote_manifest != dict(expected_manifest):
        raise PublicationError("远端临时 clone 的文件树与发布树不一致")
    for relative, digest in expected_hidden.items():
        if remote_manifest.get(relative) != digest:
            raise PublicationError(f"远端缺少或改写公开复现测试: {relative}")

    metadata = _run_git(
        [
            "show",
            "-s",
            "--format=%H%x00%an%x00%ae%x00%cn%x00%ce%x00%s",
            "HEAD",
        ],
        cwd=checkout_root,
    ).stdout.rstrip("\r\n").split("\x00")
    if metadata != [
        expected_sha,
        AUTHOR_NAME,
        AUTHOR_EMAIL,
        AUTHOR_NAME,
        AUTHOR_EMAIL,
        COMMIT_MESSAGE,
    ]:
        raise PublicationError("远端提交作者、提交者、消息或 SHA 不符合固定洁净身份")
    count_text = _run_git(["rev-list", "--count", "HEAD"], cwd=checkout_root).stdout.strip()
    parents = _run_git(
        ["rev-list", "--parents", "-n", "1", "HEAD"], cwd=checkout_root
    ).stdout.strip().split()
    if count_text != "1" or parents != [expected_sha]:
        raise PublicationError("远端发布历史不是单提交洁净仓库")
    return _manifest_sha256(remote_manifest), 1


def _verify_remote(
    *,
    remote_url: str,
    branch: str,
    expected_sha: str,
    expected_manifest: Mapping[str, str],
    expected_hidden: Mapping[str, str],
    checkout_root: Path,
) -> tuple[str, int]:
    observed_sha = _remote_ref(remote_url, branch)
    if observed_sha != expected_sha:
        raise PublicationError("远端分支 SHA 与本地发布提交不一致")
    return _clone_and_verify(
        source_url=remote_url,
        branch=branch,
        expected_sha=expected_sha,
        expected_manifest=expected_manifest,
        expected_hidden=expected_hidden,
        checkout_root=checkout_root,
    )


def publish_clean_branch(request: PublicationRequest) -> PublicationReceipt:
    """重建、创建式推送并回读一个洁净分支。

    已存在的 receipt 只有在请求身份完全相同且远端再次复验通过时才作为幂等成功
    返回。没有 receipt 时只要远端分支已存在就拒绝；预检查后的并发创建由 Git 的
    空 lease 再次保护，push 失败即关闭，不会覆盖或重试。
    """

    branch = _branch_name(request.task_type, request.repo_slug, request.sequence)
    candidate_root = _real_directory(request.candidate_root, "candidate_root")
    overlay_root = _real_directory(request.hidden_overlay_root, "hidden_overlay_root")
    _assert_regular_tree(candidate_root, ignore_git=True)
    _assert_regular_tree(overlay_root, ignore_git=False)
    if _paths_overlap(candidate_root, overlay_root):
        raise PublicationError("故障树与公开复现测试覆盖层必须分离")
    normalized_hidden, overlay_manifest = _validate_hidden_overlay(
        overlay_root, request.hidden_paths
    )
    scratch_target = Path(request.scratch_root).resolve(strict=False)
    if _paths_overlap(scratch_target, candidate_root):
        raise PublicationError("scratch_root 必须与候选树完全分离")
    if _paths_overlap(scratch_target, overlay_root):
        raise PublicationError("scratch_root 必须与公开复现测试树完全分离")
    scratch_root = _owned_directory(scratch_target, "scratch_root")
    remote_url, remote_identity_sha256, local_remote = _remote_identity(request.remote_url)
    if local_remote is not None and (
        _paths_overlap(local_remote, candidate_root)
        or _paths_overlap(local_remote, overlay_root)
        or _paths_overlap(local_remote, scratch_root)
    ):
        raise PublicationError("本地 Git 远端必须与故障树、公开复现测试和临时树分离")
    receipt_path = Path(request.receipt_path)
    receipt_parent = receipt_path.parent.resolve(strict=False)
    if (
        receipt_parent == candidate_root
        or candidate_root in receipt_parent.parents
        or receipt_parent == overlay_root
        or overlay_root in receipt_parent.parents
    ):
        raise PublicationError("receipt 不能写入故障树或公开复现测试树")
    if local_remote is not None and (
        receipt_parent == local_remote or local_remote in receipt_parent.parents
    ):
        raise PublicationError("receipt 不能写入本地 Git 远端")
    receipt_parent.mkdir(parents=True, exist_ok=True)
    receipt_path = receipt_parent / receipt_path.name
    if _is_link_or_reparse(receipt_path.parent):
        raise PublicationError("receipt 目录不能是链接、junction 或重解析点")

    with tempfile.TemporaryDirectory(prefix="publication-v2-", dir=scratch_root) as temp:
        temporary_root = Path(temp)
        published_root = temporary_root / "published"
        _copy_candidate(candidate_root, published_root)
        candidate_manifest = _file_manifest(published_root)
        candidate_folded = [relative.casefold() for relative in candidate_manifest]
        if len(set(candidate_folded)) != len(candidate_folded):
            raise PublicationError("候选树包含 Windows 大小写冲突路径")
        candidate_spelling = {
            relative.casefold(): relative for relative in candidate_manifest
        }
        for relative in normalized_hidden:
            existing_spelling = candidate_spelling.get(relative.casefold())
            if existing_spelling is not None and existing_spelling != relative:
                raise PublicationError(
                    f"公开复现测试路径大小写与故障树不一致: {relative}"
                )
        _apply_overlay(published_root, overlay_root, normalized_hidden)
        _assert_regular_tree(published_root, ignore_git=True)
        _public_hygiene(published_root)
        published_manifest = _file_manifest(published_root)
        published_manifest_sha256 = _manifest_sha256(published_manifest)
        identity_sha256 = _identity(
            branch=branch,
            remote_identity_sha256=remote_identity_sha256,
            candidate_manifest_sha256=_manifest_sha256(candidate_manifest),
            overlay_manifest_sha256=_manifest_sha256(overlay_manifest),
            published_manifest_sha256=published_manifest_sha256,
            hidden_manifest=overlay_manifest,
        )

        if receipt_path.exists():
            existing = _receipt_from_dict(_load_receipt(receipt_path))
            if existing.identity_sha256 != identity_sha256:
                raise PublicationError("已存在 receipt 与本次发布身份不一致")
            if (
                existing.branch != branch
                or existing.remote_identity_sha256 != remote_identity_sha256
                or existing.candidate_manifest_sha256
                != _manifest_sha256(candidate_manifest)
                or existing.hidden_overlay_manifest_sha256
                != _manifest_sha256(overlay_manifest)
                or existing.published_tree_manifest_sha256
                != published_manifest_sha256
                or dict(existing.hidden_test_sha256) != dict(sorted(overlay_manifest.items()))
                or existing.file_count != len(published_manifest)
            ):
                raise PublicationError("已存在 receipt 的远端或分支身份不一致")
            remote_manifest_sha256, history_count = _verify_remote(
                remote_url=remote_url,
                branch=branch,
                expected_sha=existing.remote_sha,
                expected_manifest=published_manifest,
                expected_hidden=overlay_manifest,
                checkout_root=temporary_root / "remote-idempotency-checkout",
            )
            if (
                not existing.remote_verified
                or existing.remote_tree_manifest_sha256 != remote_manifest_sha256
                or existing.history_commit_count != history_count
                or existing.published_tree_manifest_sha256 != published_manifest_sha256
            ):
                raise PublicationError("已存在 receipt 与真实远端证据不一致")
            return existing

        if _remote_ref(remote_url, branch) is not None:
            raise PublicationError("远端目标分支已存在，create-only 发布拒绝覆盖")

        local_sha = _initialize_clean_repository(published_root, branch)
        # 在接触远端前先从新提交做一次独立 checkout，防止 .gitattributes、
        # clean/smudge 或索引差异让推送后的树才暴露不一致。
        _clone_and_verify(
            source_url=str(published_root),
            branch=branch,
            expected_sha=local_sha,
            expected_manifest=published_manifest,
            expected_hidden=overlay_manifest,
            checkout_root=temporary_root / "local-commit-checkout",
        )
        reference = f"refs/heads/{branch}"
        push_result = _run_git(
            [
                "push",
                "--porcelain",
                f"--force-with-lease={reference}:",
                remote_url,
                f"HEAD:{reference}",
            ],
            cwd=published_root,
        )
        push_status = [
            line for line in push_result.stdout.splitlines() if "\t" in line
        ]
        if not any(line.startswith("*\t") for line in push_status):
            # 同一提交已经被竞态创建时，Git 可能把 push 视作 no-op 并返回 0；
            # porcelain 的状态不是“新分支”就不能声称本进程完成了 create-only。
            raise PublicationError("Git push 未确认创建新分支，发布已关闭")
        remote_manifest_sha256, history_count = _verify_remote(
            remote_url=remote_url,
            branch=branch,
            expected_sha=local_sha,
            expected_manifest=published_manifest,
            expected_hidden=overlay_manifest,
            checkout_root=temporary_root / "remote-checkout",
        )
        receipt = PublicationReceipt(
            schema_version=1,
            identity_sha256=identity_sha256,
            remote_identity_sha256=remote_identity_sha256,
            branch=branch,
            remote_sha=local_sha,
            candidate_manifest_sha256=_manifest_sha256(candidate_manifest),
            hidden_overlay_manifest_sha256=_manifest_sha256(overlay_manifest),
            published_tree_manifest_sha256=published_manifest_sha256,
            remote_tree_manifest_sha256=remote_manifest_sha256,
            hidden_test_sha256=dict(sorted(overlay_manifest.items())),
            file_count=len(published_manifest),
            author_name=AUTHOR_NAME,
            author_email=AUTHOR_EMAIL,
            commit_message=COMMIT_MESSAGE,
            history_commit_count=history_count,
            remote_verified=True,
        )
        _write_receipt_atomic(receipt_path, receipt)
        return receipt
