"""Windows-native verification matrix for one frozen Go task.

The module deliberately does not invoke WSL, Docker, a shell, or a database.  It
validates the solver worktree with Git, overlays the frozen hidden validation
files into a disposable copy, and delegates every real ``go test -count=2``
execution to one :class:`FilesystemCopyRunner` instance.  Commands shared by
multiple verification categories run once per tree and are mapped back to all
of their categories in the receipt.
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
from collections import OrderedDict
from pathlib import Path, PurePosixPath
from typing import Any, Iterable, Mapping, Sequence

from .assignment import TaskDefinition, VerificationPlan
from .runner import FilesystemCopyRunner, RunnerError, validate_direct_go_test


class VerificationError(RuntimeError):
    """The verification matrix could not produce truthful accepted evidence."""


_PROTECTED_COMPONENTS = {"testdata", "fixture", "fixtures", "vendor"}
_PROTECTED_MODULE_FILES = {"go.mod", "go.sum"}
_CONTROL_CHARACTERS = re.compile(r"[\x00-\x1f\x7f]")


def _canonical_sha256(value: Any) -> str:
    payload = json.dumps(
        value,
        ensure_ascii=False,
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _is_link_or_reparse(path: Path) -> bool:
    info = path.lstat()
    attributes = getattr(info, "st_file_attributes", 0)
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    return stat.S_ISLNK(info.st_mode) or bool(attributes & reparse_flag)


def _real_directory(path: Path | str, label: str) -> Path:
    value = Path(path)
    if not value.is_dir() or _is_link_or_reparse(value):
        raise VerificationError(f"{label} 必须是真实目录，不能是链接或重解析点")
    return value.resolve(strict=True)


def _paths_overlap(left: Path, right: Path) -> bool:
    return left == right or left in right.parents or right in left.parents


def _normal_relative(value: str, label: str = "path") -> str:
    if not isinstance(value, str) or not value or "\\" in value:
        raise VerificationError(f"{label} 必须是非空 POSIX 相对路径")
    if _CONTROL_CHARACTERS.search(value):
        raise VerificationError(f"{label} 含控制字符")
    path = PurePosixPath(value)
    if path.is_absolute() or any(part in {"", ".", ".."} for part in path.parts):
        raise VerificationError(f"{label} 必须位于候选工作区内")
    if re.match(r"^[A-Za-z]:", value):
        raise VerificationError(f"{label} 不能是 Windows 绝对路径")
    return path.as_posix()


def _assert_regular_tree(root: Path, *, ignore_git: bool) -> None:
    for path in root.rglob("*"):
        relative = path.relative_to(root).as_posix()
        if ignore_git and (relative == ".git" or relative.startswith(".git/")):
            continue
        if _is_link_or_reparse(path):
            raise VerificationError(f"工作区含链接或重解析点: {relative}")
        if not path.is_dir() and not path.is_file():
            raise VerificationError(f"工作区含非常规文件: {relative}")


def _git_executable(value: Path | str | None) -> str:
    if value is not None:
        path = Path(value)
        if not path.is_file():
            raise VerificationError("git_executable 不存在")
        return str(path.resolve(strict=True))
    found = shutil.which("git.exe") or shutil.which("git")
    if not found:
        raise VerificationError("Windows PATH 中未找到 Git")
    return found


def _git_environment() -> dict[str, str]:
    environment = {
        key: value
        for key, value in os.environ.items()
        if key in {"PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP"}
    }
    environment.update({
        "GIT_OPTIONAL_LOCKS": "0",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "NUL" if os.name == "nt" else "/dev/null",
    })
    return environment


def _run_git_process(
    argv: Sequence[str],
    *,
    cwd: Path,
    input_payload: bytes | None = None,
    accepted_returncodes: set[int] | None = None,
    label: str,
) -> subprocess.CompletedProcess[bytes]:
    try:
        completed = subprocess.run(
            list(argv),
            cwd=cwd,
            env=_git_environment(),
            input=input_payload,
            stdin=subprocess.DEVNULL if input_payload is None else None,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=60,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise VerificationError(f"{label}无法完成: {exc}") from exc
    accepted = {0} if accepted_returncodes is None else accepted_returncodes
    if completed.returncode not in accepted:
        detail = completed.stderr.decode("utf-8", errors="replace").strip()
        raise VerificationError(f"{label}失败: {detail[:500]}")
    return completed


def _run_git(git: str, candidate: Path, arguments: Sequence[str]) -> bytes:
    completed = _run_git_process(
        [git, "-c", "core.quotepath=false", "-C", str(candidate), *arguments],
        cwd=candidate,
        label="候选 Git 检查",
    )
    return completed.stdout


def _decode_nul_paths(payload: bytes, label: str) -> tuple[str, ...]:
    try:
        decoded = payload.decode("utf-8", errors="strict")
    except UnicodeDecodeError as exc:
        raise VerificationError(f"{label} 不是 UTF-8 路径流") from exc
    result: list[str] = []
    for item in decoded.split("\0"):
        if item:
            result.append(_normal_relative(item, label))
    return tuple(result)


def _git_changed_paths(
    candidate: Path, *, git_executable: Path | str | None
) -> tuple[str, ...]:
    git_dir = candidate / ".git"
    if not git_dir.is_dir() or _is_link_or_reparse(git_dir):
        raise VerificationError("候选目录必须保留真实的中性 Git 基线目录")
    git = _git_executable(git_executable)
    top = _run_git(git, candidate, ["rev-parse", "--show-toplevel"])
    try:
        top_level = Path(top.decode("utf-8", errors="strict").strip()).resolve(strict=True)
    except (UnicodeDecodeError, OSError) as exc:
        raise VerificationError("无法确认候选 Git 工作区边界") from exc
    if top_level != candidate:
        raise VerificationError("候选目录不是 Git 工作区根，拒绝工作区外改动")
    tracked = _decode_nul_paths(
        _run_git(
            git,
            candidate,
            ["diff", "--name-only", "--no-renames", "-z", "HEAD", "--"],
        ),
        "git diff path",
    )
    untracked = _decode_nul_paths(
        _run_git(
            git,
            candidate,
            ["ls-files", "--others", "--exclude-standard", "-z", "--"],
        ),
        "git ls-files path",
    )
    # Windows paths are case-insensitive.  Preserve Git's first spelling while
    # rejecting ambiguous spellings which cannot be represented safely there.
    paths: OrderedDict[str, str] = OrderedDict()
    for relative in (*tracked, *untracked):
        key = relative.casefold()
        if key in paths and paths[key] != relative:
            raise VerificationError("候选变更含 Windows 大小写冲突路径")
        paths.setdefault(key, relative)
    return tuple(paths.values())


def _git_head_files(
    candidate: Path,
    paths: Sequence[str],
    *,
    git_executable: Path | str | None,
) -> dict[str, bytes | None]:
    """Read the neutral D versions of hidden paths from the candidate HEAD."""

    git = _git_executable(git_executable)
    expected = {path.casefold(): path for path in paths}
    output = _run_git(
        git,
        candidate,
        [
            "--literal-pathspecs",
            "ls-tree",
            "-rz",
            "--full-tree",
            "HEAD",
            "--",
            *paths,
        ],
    )
    result: dict[str, bytes | None] = {path: None for path in paths}
    seen: set[str] = set()
    for record in output.split(b"\0"):
        if not record:
            continue
        try:
            header, raw_path = record.split(b"\t", 1)
            mode, object_type, object_id = header.decode("ascii").split(" ", 2)
            relative = _normal_relative(
                raw_path.decode("utf-8", errors="strict"), "git ls-tree path"
            )
        except (UnicodeDecodeError, ValueError) as exc:
            raise VerificationError("候选 HEAD 隐藏路径记录无法解析") from exc
        key = relative.casefold()
        if key not in expected or key in seen:
            raise VerificationError("候选 HEAD 返回了意外或重复的隐藏路径")
        if mode not in {"100644", "100755"} or object_type != "blob" or not re.fullmatch(
            r"[0-9a-f]{40,64}", object_id
        ):
            raise VerificationError(f"D 中隐藏验证路径不是普通文件: {relative}")
        seen.add(key)
        result[expected[key]] = _run_git(
            git, candidate, ["cat-file", "blob", object_id]
        )
    return result


def _protected_reason(relative: str, hidden_keys: set[str]) -> str | None:
    path = PurePosixPath(relative)
    lower_parts = tuple(part.casefold() for part in path.parts)
    name = lower_parts[-1]
    if relative.casefold() in hidden_keys:
        return "隐藏验证路径"
    if name.endswith("_test.go"):
        return "测试源码"
    if name in _PROTECTED_MODULE_FILES:
        return "Go 模块依赖文件"
    if any(part in _PROTECTED_COMPONENTS for part in lower_parts):
        return "testdata/fixture/vendor 路径"
    if PurePosixPath(name).stem in {"fixture", "fixtures"}:
        return "fixture 文件"
    return None


def inspect_candidate_changes(
    candidate_root: Path | str,
    hidden_paths: Iterable[str],
    *,
    git_executable: Path | str | None = None,
) -> dict[str, Any]:
    """Return fail-closed evidence for solver implementation changes."""

    candidate = _real_directory(candidate_root, "candidate_root")
    _assert_regular_tree(candidate, ignore_git=True)
    normalized_hidden = tuple(
        _normal_relative(path, "hidden path") for path in hidden_paths
    )
    hidden_keys = {path.casefold() for path in normalized_hidden}
    if len(hidden_keys) != len(normalized_hidden):
        raise VerificationError("隐藏验证路径含 Windows 大小写重复")
    changed = _git_changed_paths(candidate, git_executable=git_executable)
    if not changed:
        raise VerificationError("候选工作区没有任何实现变更")
    hidden_baselines = _git_head_files(
        candidate,
        normalized_hidden,
        git_executable=git_executable,
    )
    existing_hidden_keys = {
        path.casefold()
        for path, content in hidden_baselines.items()
        if content is not None
    }
    forbidden: list[dict[str, str]] = []
    forbidden_keys: set[tuple[str, str]] = set()

    def forbid(path: str, reason: str) -> None:
        key = (path.casefold(), reason)
        if key not in forbidden_keys:
            forbidden.append({"path": path, "reason": reason})
            forbidden_keys.add(key)

    for path in changed:
        # A C-only delta may target a test file that already existed in D.  The
        # solver may make ordinary, non-overlapping edits to that D file; the
        # frozen delta is applied later in an isolated copy.  Newly added hidden
        # paths remain fully protected.
        if path.casefold() in existing_hidden_keys:
            continue
        reason = _protected_reason(path, hidden_keys)
        if reason is not None:
            forbid(path, reason)

    for path, baseline in hidden_baselines.items():
        target = candidate.joinpath(*PurePosixPath(path).parts)
        if baseline is None and target.exists():
            forbid(path, "新增隐藏验证路径")
        elif baseline is not None and not target.is_file():
            forbid(path, "删除了 D 中已有的隐藏验证文件")

    if forbidden:
        detail = ", ".join(f"{item['path']}({item['reason']})" for item in forbidden)
        raise VerificationError(f"候选修改了受保护内容: {detail}")
    implementation = [
        path
        for path in changed
        if path.casefold().endswith(".go")
        and _protected_reason(path, set()) is None
    ]
    if not implementation:
        raise VerificationError("候选没有 Go 实现文件变更")
    return {
        "changed_paths": list(changed),
        "implementation_paths": implementation,
        "existing_hidden_changes": [
            path for path in changed if path.casefold() in existing_hidden_keys
        ],
        "hidden_path_baselines": [
            {
                "path": path,
                "status": "existing" if content is not None else "added",
            }
            for path, content in hidden_baselines.items()
        ],
        "protected_changes": [],
        "git_diff_and_ls_files_checked": True,
        "workspace_root_verified": True,
    }


def _command_classification(plan: VerificationPlan) -> OrderedDict[str, list[str]]:
    mapping: OrderedDict[str, list[str]] = OrderedDict()
    for category in ("target", "unit", "integration", "regression"):
        for command in getattr(plan, category):
            try:
                validate_direct_go_test(command)
            except RunnerError as exc:
                raise VerificationError(f"{category} 命令不是直接的 -count=2 go test: {exc}") from exc
            categories = mapping.setdefault(command, [])
            if category not in categories:
                categories.append(category)
    if not plan.target or not plan.regression:
        raise VerificationError("target 与 regression 验证命令不能为空")
    return mapping


def _copy_candidate_with_hidden_overlay(
    candidate: Path,
    overlay: Path,
    hidden_paths: Sequence[str],
    destination: Path,
    *,
    git_executable: Path | str | None,
) -> list[dict[str, Any]]:
    hidden_baselines = _git_head_files(
        candidate,
        hidden_paths,
        git_executable=git_executable,
    )
    shutil.copytree(
        candidate,
        destination,
        ignore=shutil.ignore_patterns(".git"),
        symlinks=False,
    )
    details: list[dict[str, Any]] = []
    for relative in hidden_paths:
        parts = PurePosixPath(relative).parts
        source = overlay.joinpath(*parts)
        target = destination.joinpath(*parts)
        if not source.is_file() or _is_link_or_reparse(source):
            raise VerificationError(f"隐藏验证来源不是普通文件: {relative}")
        fixed_content = source.read_bytes()
        baseline = hidden_baselines[relative]
        if baseline is None:
            if target.exists():
                raise VerificationError(f"候选伪造了 C 新增的隐藏验证文件: {relative}")
            base_status = "added"
        else:
            if not target.is_file() or _is_link_or_reparse(target):
                raise VerificationError(f"候选删除了 D 中已有的隐藏验证文件: {relative}")
            if baseline == fixed_content:
                raise VerificationError(f"冻结的隐藏验证文件在 C 与 D 间没有变化: {relative}")
            base_status = "existing"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(fixed_content)
        if target.read_bytes() != fixed_content:
            raise VerificationError(f"冻结隐藏验证文件未被原样注入: {relative}")
        details.append({
            "path": relative,
            "operation": "replace_with_frozen_fix_file",
            "base_status": base_status,
            "candidate_test_changes_discarded": baseline is not None,
        })
    _assert_regular_tree(destination, ignore_git=False)
    return details


def _record_result(
    result: Mapping[str, Any],
    *,
    command: str,
    categories: Sequence[str],
    expected: str,
) -> dict[str, Any]:
    attempts = result.get("attempts")
    if not isinstance(attempts, list) or len(attempts) != 1:
        raise VerificationError("运行器没有返回唯一真实进程证据")
    attempt = attempts[0]
    if not isinstance(attempt, Mapping):
        raise VerificationError("运行器进程证据格式无效")
    returncode = attempt.get("returncode")
    timed_out = attempt.get("timed_out")
    repeat_actual = result.get("repeat_actual")
    expected_returncode = returncode != 0 if expected == "fail" else returncode == 0
    if (
        result.get("expectation_met") is not True
        or result.get("process_invocations") != 1
        or repeat_actual != 2
        or timed_out is not False
        or not isinstance(returncode, int)
        or not expected_returncode
        or result.get("source_unchanged") is not True
        or result.get("protected_paths_unchanged") is not True
    ):
        raise VerificationError(
            f"{expected} 验证未形成真实 2/2 证据: {command}"
        )
    stdout = attempt.get("stdout")
    stderr = attempt.get("stderr")
    if not isinstance(stdout, str) or not isinstance(stderr, str):
        raise VerificationError("运行器没有返回原始 stdout/stderr")
    return {
        "command": command,
        "categories": list(categories),
        "working_directory": result.get("working_directory"),
        "expectation": expected,
        "returncode": returncode,
        "timed_out": False,
        "repeat_actual": 2,
        "duration_seconds": attempt.get("duration_seconds"),
        "stdout": stdout,
        "stderr": stderr,
    }


def _run_commands(
    *,
    phase: str,
    source: Path,
    commands: Iterable[str],
    classifications: Mapping[str, Sequence[str]],
    expected: str,
    task: TaskDefinition,
    runner: FilesystemCopyRunner,
) -> dict[str, Any]:
    records: list[dict[str, Any]] = []
    for command in commands:
        result = runner.run_repeated(
            source=source,
            command=command,
            repeat=2,
            expect_pass=expected == "pass",
            protected_paths=(),
            working_directory=task.verification.working_directory,
        )
        records.append(
            _record_result(
                result,
                command=command,
                categories=classifications[command],
                expected=expected,
            )
        )
    outcome = "2/2 red" if expected == "fail" else "2/2 green"
    return {
        "summary": f"{len(records)} unique command(s), {outcome}",
        "outcome": outcome,
        "unique_command_count": len(records),
        "commands": records,
        "accepted": True,
        "phase": phase,
    }


def run_calibration(
    task: TaskDefinition,
    *,
    baseline_root: Path | str,
    gold_root: Path | str,
    runner: FilesystemCopyRunner,
) -> dict[str, Any]:
    classifications = _command_classification(task.verification)
    baseline = _real_directory(baseline_root, "baseline_root")
    gold = _real_directory(gold_root, "gold_root")
    if _paths_overlap(baseline, gold):
        raise VerificationError("baseline/gold 必须是互不重叠的独立目录")
    target_commands = tuple(dict.fromkeys(task.verification.target))
    all_commands = tuple(classifications)
    before = _run_commands(
        phase="before",
        source=baseline,
        commands=target_commands,
        classifications=classifications,
        expected="fail",
        task=task,
        runner=runner,
    )
    gold_result = _run_commands(
        phase="gold",
        source=gold,
        commands=all_commands,
        classifications=classifications,
        expected="pass",
        task=task,
        runner=runner,
    )
    receipt: dict[str, Any] = {
        "schema_version": 1,
        "kind": "windows-calibration",
        "task_id": task.task_id,
        "sample_id": task.sample_id,
        "repeat_required": 2,
        "working_directory": task.verification.working_directory,
        "command_classification": [
            {"command": command, "categories": categories}
            for command, categories in classifications.items()
        ],
        "before": before,
        "gold": gold_result,
        "accepted": True,
    }
    receipt["receipt_sha256"] = _canonical_sha256(receipt)
    return receipt


def _validate_calibration(
    task: TaskDefinition,
    calibration: Mapping[str, Any],
    classifications: Mapping[str, Sequence[str]],
) -> None:
    supplied = dict(calibration)
    claimed_sha = supplied.pop("receipt_sha256", None)
    expected_mapping = [
        {"command": command, "categories": list(categories)}
        for command, categories in classifications.items()
    ]
    if (
        calibration.get("kind") != "windows-calibration"
        or calibration.get("task_id") != task.task_id
        or calibration.get("sample_id") != task.sample_id
        or calibration.get("repeat_required") != 2
        or calibration.get("working_directory") != task.verification.working_directory
        or calibration.get("command_classification") != expected_mapping
        or calibration.get("accepted") is not True
        or not isinstance(claimed_sha, str)
        or claimed_sha != _canonical_sha256(supplied)
    ):
        raise VerificationError("校准收据身份、命令或哈希不一致")
    for phase, expected in (("before", "2/2 red"), ("gold", "2/2 green")):
        value = calibration.get(phase)
        if not isinstance(value, Mapping) or value.get("accepted") is not True or value.get("outcome") != expected:
            raise VerificationError(f"校准收据缺少真实 {phase} 结果")


def run_candidate_verification(
    task: TaskDefinition,
    *,
    candidate_root: Path | str,
    runner: FilesystemCopyRunner,
    calibration: Mapping[str, Any],
    hidden_overlay_root: Path | str,
    git_executable: Path | str | None = None,
    verification_root: Path | str | None = None,
) -> dict[str, Any]:
    classifications = _command_classification(task.verification)
    _validate_calibration(task, calibration, classifications)
    candidate = _real_directory(candidate_root, "candidate_root")
    overlay = _real_directory(
        hidden_overlay_root,
        "hidden_overlay_root",
    )
    _assert_regular_tree(overlay, ignore_git=False)
    hidden_paths = tuple(
        _normal_relative(path, "expected_hidden_test_path")
        for path in task.expected_hidden_test_paths
    )
    if not hidden_paths:
        raise VerificationError("任务缺少冻结隐藏验证路径")

    changes = inspect_candidate_changes(
        candidate,
        hidden_paths,
        git_executable=git_executable,
    )
    matrix_root = Path(verification_root) if verification_root is not None else runner.scratch_root / "matrix"
    matrix_root.mkdir(parents=True, exist_ok=True)
    matrix_root = _real_directory(matrix_root, "verification_root")
    if _paths_overlap(matrix_root, candidate) or _paths_overlap(matrix_root, overlay):
        raise VerificationError("verification_root 不能与候选或隐藏验证树重叠")

    with tempfile.TemporaryDirectory(prefix="candidate-overlay-", dir=matrix_root) as temporary:
        candidate_validation = Path(temporary) / "workspace"
        overlay_details = _copy_candidate_with_hidden_overlay(
            candidate,
            overlay,
            hidden_paths,
            candidate_validation,
            git_executable=git_executable,
        )
        all_commands = tuple(classifications)
        model = _run_commands(
            phase="model",
            source=candidate_validation,
            commands=all_commands,
            classifications=classifications,
            expected="pass",
            task=task,
            runner=runner,
        )

    receipt: dict[str, Any] = {
        "schema_version": 1,
        "kind": "windows-verification-matrix",
        "task_id": task.task_id,
        "sample_id": task.sample_id,
        "repeat_required": 2,
        "working_directory": task.verification.working_directory,
        "command_classification": [
            {"command": command, "categories": categories}
            for command, categories in classifications.items()
        ],
        "candidate_changes": changes,
        "hidden_overlay": overlay_details,
        "calibration_receipt_sha256": calibration["receipt_sha256"],
        "before": calibration["before"],
        "model": model,
        "gold": calibration["gold"],
        "isolation": {
            "platform": "windows",
            "mode": "filesystem-copy",
            "docker": False,
            "wsl": False,
            "os_sandbox": False,
            "persistent_cache_root": str(runner.cache_root.resolve()),
        },
        "accepted": True,
    }
    receipt["receipt_sha256"] = _canonical_sha256(receipt)
    return receipt


def run_verification_matrix(
    task: TaskDefinition,
    *,
    baseline_root: Path | str,
    candidate_root: Path | str,
    gold_root: Path | str,
    runner: FilesystemCopyRunner,
    hidden_overlay_root: Path | str | None = None,
    git_executable: Path | str | None = None,
    verification_root: Path | str | None = None,
) -> dict[str, Any]:
    """Run calibration once, then reuse it for candidate verification."""

    calibration = run_calibration(
        task, baseline_root=baseline_root, gold_root=gold_root, runner=runner
    )
    return run_candidate_verification(
        task,
        candidate_root=candidate_root,
        runner=runner,
        calibration=calibration,
        hidden_overlay_root=(
            baseline_root if hidden_overlay_root is None else hidden_overlay_root
        ),
        git_executable=git_executable,
        verification_root=verification_root,
    )


verify_task = run_verification_matrix


__all__ = [
    "VerificationError",
    "inspect_candidate_changes",
    "run_calibration",
    "run_candidate_verification",
    "run_verification_matrix",
    "verify_task",
]
