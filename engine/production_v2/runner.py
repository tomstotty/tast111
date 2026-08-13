"""不依赖 Docker 或 OS 沙箱的可移植验证运行器。

这里的“隔离”只表示独立目录副本、收敛环境和前后哈希。证据会明确写出
``os_sandbox=false`` 与 ``docker=false``，不会把形式隔离冒充安全沙箱。
"""

from __future__ import annotations

import hashlib
import json
import os
import shlex
import shutil
import stat
import subprocess
import tempfile
import time
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable


class RunnerError(RuntimeError):
    """形式隔离或命令运行失败。"""


def _is_link_or_reparse(path: Path) -> bool:
    info = path.lstat()
    attributes = getattr(info, "st_file_attributes", 0)
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    return stat.S_ISLNK(info.st_mode) or bool(attributes & reparse_flag)


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def tree_manifest(root: Path) -> dict[str, str]:
    if not root.is_dir() or _is_link_or_reparse(root):
        raise RunnerError(f"源码根必须是真实目录: {root}")
    result: dict[str, str] = {}
    for path in sorted(root.rglob("*"), key=lambda value: value.as_posix()):
        relative = path.relative_to(root).as_posix()
        if relative == ".git" or relative.startswith(".git/"):
            continue
        info = path.lstat()
        attributes = getattr(info, "st_file_attributes", 0)
        reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
        if stat.S_ISLNK(info.st_mode) or bool(attributes & reparse_flag):
            raise RunnerError(f"Windows 形式隔离拒绝链接或重解析点: {relative}")
        elif stat.S_ISDIR(info.st_mode):
            result[relative] = "dir"
        elif stat.S_ISREG(info.st_mode):
            result[relative] = "file:" + file_sha256(path)
        else:
            raise RunnerError(f"源码包含非常规文件: {relative}")
    return result


def manifest_sha256(manifest: dict[str, str]) -> str:
    payload = json.dumps(
        manifest, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def validate_direct_go_test(command: str) -> list[str]:
    try:
        tokens = shlex.split(command, posix=True)
    except ValueError as exc:
        raise RunnerError("go test 命令无法可靠解析") from exc
    if tokens[:2] != ["go", "test"]:
        raise RunnerError("验证只接受直接 go test 命令")
    forbidden = {"|", "||", "&&", ";", ">", ">>", "<", "&"}
    if any(token in forbidden for token in tokens):
        raise RunnerError("go test 命令禁止管道、重定向或复合 shell 语法")
    count_values: list[str] = []
    for index, token in enumerate(tokens):
        if token.startswith("-count="):
            count_values.append(token.partition("=")[2])
        elif token == "-count" and index + 1 < len(tokens):
            count_values.append(tokens[index + 1])
    if count_values != ["2"]:
        raise RunnerError("go test 命令必须恰好声明一次 -count=2")
    json_flags = [token for token in tokens if token == "-json" or token.startswith("-json=")]
    if any(token != "-json" for token in json_flags) or len(json_flags) > 1:
        raise RunnerError("-json 只能省略或声明一次")
    return tokens


def _execution_tokens(tokens: list[str]) -> list[str]:
    """保持冻结的 ``-count=2`` 不变，仅补充机器可验证的 ``-json``。"""

    result = list(tokens)
    if "-json" not in result:
        result.insert(2, "-json")
    return result


def _go_test_evidence(
    stdout: str,
    *,
    repeat: int,
    returncode: int,
    timed_out: bool,
    require_test_events: bool,
) -> dict[str, Any]:
    """从 go test 的 JSON 流中提取重复次数和终态证据。

    包级终态证明 ``go test`` 确实完整退出；顶层测试的重复 ``run`` 与
    ``pass/fail/skip`` 事件用于核对 ``-count`` 是否真实生效。没有 JSON
    终态时不声明任何已完成次数。
    """

    json_event_count = 0
    invalid_json_line_count = 0
    terminal_packages: dict[str, str] = {}
    test_runs: Counter[str] = Counter()
    test_outcomes: dict[str, Counter[str]] = defaultdict(Counter)

    for raw_line in stdout.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except (json.JSONDecodeError, TypeError):
            invalid_json_line_count += 1
            continue
        if not isinstance(event, dict):
            invalid_json_line_count += 1
            continue
        json_event_count += 1
        action = event.get("Action")
        package = event.get("Package")
        test = event.get("Test")
        if (
            isinstance(package, str)
            and package
            and test is None
            and action in {"pass", "fail"}
        ):
            terminal_packages[package] = action
        if not (isinstance(package, str) and package and isinstance(test, str) and test):
            continue
        # Go test 函数名本身不能含斜杠；含斜杠的是子测试。顶层事件最适合
        # 判断整个测试函数在 -count 下被执行了几次。
        if "/" in test:
            continue
        key = f"{package}::{test}"
        if action == "run":
            test_runs[key] += 1
        elif action in {"pass", "fail", "skip"}:
            test_outcomes[key][action] += 1

    run_histogram = Counter(test_runs.values())
    mismatched_tests = sorted(
        key for key, count in test_runs.items() if count != repeat
    )
    exact_test_count = bool(test_runs) and not mismatched_tests
    package_actions = Counter(terminal_packages.values())
    status_consistent = bool(terminal_packages) and (
        (returncode == 0 and package_actions.get("fail", 0) == 0)
        or (returncode != 0 and package_actions.get("fail", 0) > 0)
    )
    package_completed = (
        bool(terminal_packages)
        and not timed_out
        and status_consistent
        and invalid_json_line_count == 0
    )

    # 没有顶层测试事件通常表示目标包没有测试文件。此时只能诚实地使用
    # -count 参数与包级完成事件作为较弱证据，不能伪造逐测试结果。
    repeat_verified = package_completed and (
        exact_test_count or (not test_runs and not require_test_events)
    )
    if exact_test_count:
        verification_method = "top-level-test-events-and-package-completion"
    elif package_completed and not test_runs and not require_test_events:
        verification_method = "count-flag-and-package-completion-no-test-events"
    else:
        verification_method = "unverified"

    all_passed = bool(test_runs) and all(
        test_outcomes[key].get("pass", 0)
        + test_outcomes[key].get("skip", 0)
        == repeat
        and test_outcomes[key].get("fail", 0) == 0
        for key in test_runs
    )
    fully_failing_tests = sorted(
        key
        for key, outcomes in test_outcomes.items()
        if outcomes.get("fail", 0) == repeat
    )
    fully_passing_tests = sorted(
        key
        for key, outcomes in test_outcomes.items()
        if outcomes.get("pass", 0) == repeat
        and outcomes.get("fail", 0) == 0
        and outcomes.get("skip", 0) == 0
    )
    if not test_runs:
        all_passed = package_completed and returncode == 0

    counter_payload = json.dumps(
        {
            key: {
                "run": test_runs.get(key, 0),
                **dict(sorted(test_outcomes.get(key, {}).items())),
            }
            for key in sorted(set(test_runs) | set(test_outcomes))
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return {
        "verified": repeat_verified,
        "method": verification_method,
        "requested_count": repeat,
        "verified_count": repeat if repeat_verified else 0,
        "json_event_count": json_event_count,
        "invalid_json_line_count": invalid_json_line_count,
        "package_completion_count": len(terminal_packages),
        "package_actions": dict(sorted(package_actions.items())),
        "top_level_test_count": len(test_runs),
        "top_level_run_count_histogram": {
            str(count): occurrences
            for count, occurrences in sorted(run_histogram.items())
        },
        "mismatched_top_level_tests": mismatched_tests[:20],
        "test_event_counts_sha256": hashlib.sha256(counter_payload).hexdigest(),
        "all_observed_tests_passed_each_repeat": all_passed,
        "tests_passed_each_repeat": fully_passing_tests,
        "tests_failed_each_repeat": fully_failing_tests,
    }


@dataclass(frozen=True)
class ProcessResult:
    iteration: int
    returncode: int
    timed_out: bool
    duration_seconds: float
    stdout: str
    stderr: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "iteration": self.iteration,
            "returncode": self.returncode,
            "timed_out": self.timed_out,
            "duration_seconds": self.duration_seconds,
            "stdout": self.stdout,
            "stderr": self.stderr,
        }


class FilesystemCopyRunner:
    """在 Windows 独立副本中启动一次真实进程，不提供安全沙箱保证。"""

    def __init__(
        self,
        scratch_root: Path | str,
        *,
        cache_root: Path | str | None = None,
        timeout_seconds: int = 900,
    ):
        self.scratch_root = Path(scratch_root)
        self.cache_root = Path(cache_root) if cache_root is not None else self.scratch_root / "cache"
        self.timeout_seconds = timeout_seconds
        if timeout_seconds < 1:
            raise RunnerError("timeout_seconds 必须是正整数")
        if os.name != "nt":
            raise RunnerError("v2 验证运行器只允许在 Windows 原生环境执行")

    @staticmethod
    def _environment(cache_root: Path) -> dict[str, str]:
        allowed = {
            key: value
            for key, value in os.environ.items()
            if key in {"PATH", "SYSTEMROOT", "WINDIR", "LANG", "LC_ALL", "TZ"}
        }
        home = cache_root / "home"
        temp = cache_root / "tmp"
        go_build = cache_root / "go-build"
        go_mod = cache_root / "go-mod"
        for path in (home, temp, go_build, go_mod):
            path.mkdir(parents=True, exist_ok=True)
        allowed.update({
            "HOME": str(home),
            "TMPDIR": str(temp),
            "TEMP": str(temp),
            "TMP": str(temp),
            "GOCACHE": str(go_build),
            "GOMODCACHE": str(go_mod),
            "GOTOOLCHAIN": "local",
            "GIT_OPTIONAL_LOCKS": "0",
        })
        return allowed

    def run_repeated(
        self,
        *,
        source: Path | str,
        command: str,
        repeat: int,
        expect_pass: bool,
        protected_paths: Iterable[str] = (),
        working_directory: str = ".",
    ) -> dict[str, Any]:
        if repeat != 2:
            raise RunnerError("客户口径要求所有测试 repeat 固定为 2")
        template_tokens = validate_direct_go_test(command)
        tokens = _execution_tokens(template_tokens)
        require_test_events = any(
            token == "-run" or token.startswith("-run=")
            for token in template_tokens
        )
        source_path = Path(source).resolve()
        scratch_path = self.scratch_root.resolve()
        cache_path = self.cache_root.resolve()
        if scratch_path == source_path or source_path in scratch_path.parents:
            raise RunnerError("scratch_root 不能位于源码目录内")
        if cache_path == source_path or source_path in cache_path.parents:
            raise RunnerError("cache_root 不能位于源码目录内")
        work_value = working_directory.replace("\\", "/").strip() or "."
        work_parts = [part for part in work_value.split("/") if part not in {"", "."}]
        if Path(work_value).is_absolute() or any(part == ".." for part in work_parts):
            raise RunnerError("working_directory 必须是源码内相对目录")
        source_before = tree_manifest(source_path)
        self.scratch_root.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="go-factory-v2-", dir=self.scratch_root) as temporary:
            temporary_root = Path(temporary)
            workspace = temporary_root / "workspace"
            shutil.copytree(
                source_path,
                workspace,
                ignore=shutil.ignore_patterns(".git", ".factory-cache"),
                symlinks=True,
            )
            workspace_before = tree_manifest(workspace)
            protected_before: dict[str, str] = {}
            for relative in protected_paths:
                target = workspace / relative
                if not target.is_file() or _is_link_or_reparse(target):
                    raise RunnerError(f"受保护路径不是常规文件: {relative}")
                protected_before[relative] = file_sha256(target)
            # 缓存和 HOME 位于副本外；测试正常产生缓存时不会污染工作区哈希。
            command_cwd = workspace.joinpath(*work_parts)
            if not command_cwd.is_dir() or _is_link_or_reparse(command_cwd):
                raise RunnerError("working_directory 不存在或是链接/重解析点")
            environment = self._environment(cache_path)
            started = time.monotonic()
            try:
                completed = subprocess.run(
                    tokens,
                    cwd=command_cwd,
                    env=environment,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=self.timeout_seconds,
                    check=False,
                )
                process_result = ProcessResult(
                    iteration=1,
                    returncode=completed.returncode,
                    timed_out=False,
                    duration_seconds=round(time.monotonic() - started, 3),
                    stdout=completed.stdout,
                    stderr=completed.stderr,
                )
            except subprocess.TimeoutExpired as exc:
                process_result = ProcessResult(
                    iteration=1,
                    returncode=124,
                    timed_out=True,
                    duration_seconds=round(time.monotonic() - started, 3),
                    stdout=str(exc.stdout or ""),
                    stderr=str(exc.stderr or ""),
                )
            source_after = tree_manifest(source_path)
            workspace_after = tree_manifest(workspace)
            protected_after = {
                relative: file_sha256(workspace / relative)
                for relative in protected_before
                if (workspace / relative).is_file()
                and not _is_link_or_reparse(workspace / relative)
            }
            evidence = _go_test_evidence(
                process_result.stdout,
                repeat=repeat,
                returncode=process_result.returncode,
                timed_out=process_result.timed_out,
                require_test_events=require_test_events,
            )
            process_passed = process_result.returncode == 0 and not process_result.timed_out
            if expect_pass:
                outcome_verified = (
                    process_passed
                    and evidence["all_observed_tests_passed_each_repeat"]
                    and (
                        not require_test_events
                        or bool(evidence["tests_passed_each_repeat"])
                    )
                )
            else:
                outcome_verified = (
                    not process_passed
                    and not process_result.timed_out
                    and bool(evidence["tests_failed_each_repeat"])
                )
            expectation_met = bool(evidence["verified"] and outcome_verified)
            return {
                "schema_version": 2,
                "isolation": {
                    "mode": "filesystem-copy",
                    "docker": False,
                    "os_sandbox": False,
                    "security_boundary": False,
                    "network_restricted": False,
                    "separate_workspace": True,
                    "environment_reduced": True,
                    "platform": "windows",
                    "wsl_used": False,
                    "statement": "目录副本是形式隔离，不是安全隔离或沙箱",
                },
                "command_template": command,
                "working_directory": work_value,
                "executed_command": shlex.join(tokens),
                "executed_argv": tokens,
                "process_invocations": 1,
                "repeat_actual": evidence["verified_count"],
                "expectation": "pass" if expect_pass else "fail",
                "expectation_met": expectation_met,
                "repeat_evidence": evidence,
                "attempts": [process_result.as_dict()],
                "source_manifest_before_sha256": manifest_sha256(source_before),
                "source_manifest_after_sha256": manifest_sha256(source_after),
                "source_unchanged": source_before == source_after,
                "workspace_manifest_before_sha256": manifest_sha256(workspace_before),
                "workspace_manifest_after_sha256": manifest_sha256(workspace_after),
                "workspace_changed_by_test": workspace_before != workspace_after,
                "protected_paths_unchanged": protected_before == protected_after,
                "protected_path_sha256": protected_after,
            }
