"""Windows 原生 v2 的来源校验与三树物化。

模块只负责确定性文件准备，不运行测试，也不调用求解 CLI。它从冻结的真实
候选生成三份互不共享的目录树：

* ``solver``：D 加冻结的公开复现测试，并重建为中性单提交 Git 仓库；
* ``baseline``：与 solver 相同的 D 加公开复现测试，用于红灯校准；
* ``gold``：C 的完整源码树，包含同一测试，用于绿灯校准。

这里的目录分离是形式隔离，不是 OS 安全边界。所有模块自身产生的文件都位于
调用方给出的实例根目录，路径中的符号链接、junction 和其他重解析点一律拒绝。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import unicodedata
import uuid
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Iterable, Sequence

from .container import install_dockerfile


SHA40 = re.compile(r"^[0-9a-f]{40}$")
SHA256 = re.compile(r"^[0-9a-f]{64}$")
SAFE_OUTPUT_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
GITHUB_HTTPS = re.compile(
    r"https://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+(?:\.git)?/?",
    re.IGNORECASE,
)
WINDOWS_RESERVED = {
    "con", "prn", "aux", "nul",
    *(f"com{index}" for index in range(1, 10)),
    *(f"lpt{index}" for index in range(1, 10)),
}
BASELINE_MESSAGE = "Baseline source"


class SourceError(RuntimeError):
    """候选来源、路径边界或物化产物不满足约定。"""


@dataclass(frozen=True)
class FrozenSourceCandidate:
    """已经由控制面冻结、可按哈希复核的来源输入。"""

    repo_url: str
    base_commit: str
    fix_commit: str
    c_only_test_paths: tuple[str, ...]
    test_delta_sha256: str
    prompt_sha256: str
    commands_sha256: str
    reproduction_working_directory: str = "."
    reproduction_target_command: str = "go test ./... -count=2"


@dataclass(frozen=True)
class SourceArtifacts:
    root: Path
    solver: Path
    baseline: Path
    gold: Path
    manifest: Path
    manifest_sha256: str


@dataclass(frozen=True)
class _TreeBlob:
    path: str
    object_id: str


def _canonical_bytes(value: Any) -> bytes:
    try:
        return json.dumps(
            value,
            ensure_ascii=False,
            allow_nan=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise SourceError(f"产物无法规范化为 JSON: {exc}") from exc


def _sha256_bytes(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _file_contains_any(path: Path, needles: tuple[bytes, ...]) -> bool:
    overlap = max(map(len, needles)) - 1
    tail = b""
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            payload = tail + chunk
            if any(needle in payload for needle in needles):
                return True
            tail = payload[-overlap:] if overlap else b""
    return False


def _path_is_link_or_reparse(path: Path) -> bool:
    info = path.lstat()
    attributes = getattr(info, "st_file_attributes", 0)
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    return stat.S_ISLNK(info.st_mode) or bool(attributes & reparse_flag)


def _assert_instance_root(root: Path) -> Path:
    absolute = Path(os.path.abspath(root))
    if not absolute.is_dir():
        raise SourceError("instance_root 必须是已经存在的实例目录")
    # 不只检查末级目录，避免实例目录位于 junction 或符号链接祖先之下。
    for candidate in (absolute, *absolute.parents):
        if candidate.exists() and _path_is_link_or_reparse(candidate):
            raise SourceError(f"实例路径不得经过链接或重解析点: {candidate}")
    # Windows 可能把临时目录的 8.3 短路径规范化为长路径；祖先已逐级拒绝
    # reparse，因此这里采用规范化后的真实路径作为唯一写入边界。
    return absolute.resolve(strict=True)


def _inside(root: Path, path: Path) -> Path:
    absolute = Path(os.path.abspath(path))
    try:
        absolute.relative_to(root)
    except ValueError as exc:
        raise SourceError(f"写入路径越出实例根: {path}") from exc
    return absolute


def _validate_repo_url(value: str, *, allow_local_repository: bool) -> str:
    repository = value.strip()
    if GITHUB_HTTPS.fullmatch(repository):
        return repository
    if allow_local_repository:
        local = Path(repository)
        if local.is_dir() and not _path_is_link_or_reparse(local):
            return str(local.resolve(strict=True))
    raise SourceError("生产候选 repo_url 必须是 GitHub HTTPS URL")


def _repository_cache_name(repository: str) -> str:
    """Return one stable, Windows-safe bare mirror name for a repository."""

    tail = repository.rstrip("/\\").rsplit("/", 1)[-1].rsplit("\\", 1)[-1]
    if tail.casefold().endswith(".git"):
        tail = tail[:-4]
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", tail).strip(".-_") or "repository"
    digest = _sha256_bytes(repository.encode("utf-8"))[:16]
    return f"{slug[:32]}-{digest}.git"


def _cached_bare_mirror(
    git: Path,
    repository: str,
    cache_root: Path,
    *,
    boundary: Path,
    environment: dict[str, str],
) -> tuple[Path, bool]:
    """Create or refresh the instance-local bare mirror without a wait loop."""

    # Inspect the lexical path before resolving it.  Resolving first would hide
    # a Windows junction that points to another ordinary directory inside the
    # same instance, silently redirecting the persistent repository cache.
    lexical_cache = Path(os.path.abspath(cache_root))
    for candidate in (lexical_cache, *lexical_cache.parents):
        if candidate.exists() and _path_is_link_or_reparse(candidate):
            raise SourceError(f"仓库缓存路径不得经过链接或重解析点: {candidate}")
        if candidate.resolve(strict=False) == boundary:
            break
    # ``TemporaryDirectory`` and some Windows APIs expose an 8.3 alias while
    # ``_assert_instance_root`` resolves the same path to its long form.
    cache = _inside(boundary, lexical_cache.resolve(strict=False))
    cache.mkdir(parents=True, exist_ok=True)
    mirror = _inside(boundary, cache / _repository_cache_name(repository))
    if mirror.exists():
        if not mirror.is_dir() or _path_is_link_or_reparse(mirror):
            raise SourceError("仓库缓存必须是普通 bare Git 目录")
        origin = _run_git(
            git,
            ["-C", str(mirror), "remote", "get-url", "origin"],
            cwd=cache,
            environment=environment,
        ).decode("utf-8", errors="strict").strip()
        if origin != repository:
            raise SourceError("仓库缓存 origin 与当前题目不一致")
        return mirror, True

    staging = _inside(
        boundary,
        cache / f".{mirror.name}.{uuid.uuid4().hex}.tmp",
    )
    try:
        _run_git(
            git,
            [
                "clone", "--mirror", "--no-tags", "--config",
                "core.autocrlf=false", repository, str(staging),
            ],
            cwd=cache,
            environment=environment,
        )
        bare = _run_git(
            git,
            ["-C", str(staging), "rev-parse", "--is-bare-repository"],
            cwd=cache,
            environment=environment,
        ).decode("ascii", errors="strict").strip()
        if bare != "true":
            raise SourceError("仓库缓存不是 bare Git 仓库")
        os.replace(staging, mirror)
    except Exception:
        if staging.exists():
            _remove_tree(cache, staging)
        raise
    return mirror, False


def _validate_relative_path(value: str) -> str:
    if not isinstance(value, str) or not value or "\\" in value or "\x00" in value:
        raise SourceError("公开复现测试路径必须是非空 POSIX 相对路径")
    pure = PurePosixPath(value)
    if pure.is_absolute() or pure.as_posix() != value or any(
        part in {"", ".", ".."} for part in pure.parts
    ):
        raise SourceError(f"公开复现测试路径不安全: {value}")
    for component in pure.parts:
        if component.casefold() == ".git":
            raise SourceError("公开复现测试路径不得进入 .git")
        if component.endswith((" ", ".")) or any(
            character in '<>:"|?*' or ord(character) < 32
            for character in component
        ):
            raise SourceError(f"路径不能在 Windows 上安全物化: {value}")
        stem = component.partition(".")[0].casefold()
        if stem in WINDOWS_RESERVED:
            raise SourceError(f"路径使用 Windows 保留名称: {value}")
    return value


def _windows_key(value: str) -> str:
    return unicodedata.normalize("NFC", value).casefold()


def _is_hidden_validation_path(value: str) -> bool:
    pure = PurePosixPath(value)
    return pure.name.casefold().endswith("_test.go") or any(
        part.casefold() == "testdata" for part in pure.parts
    )


def _validate_candidate(
    candidate: FrozenSourceCandidate, *, allow_local_repository: bool
) -> tuple[str, tuple[str, ...]]:
    repository = _validate_repo_url(
        candidate.repo_url, allow_local_repository=allow_local_repository
    )
    if not SHA40.fullmatch(candidate.base_commit) or not SHA40.fullmatch(
        candidate.fix_commit
    ):
        raise SourceError("C 与 D 必须是 40 位小写提交 SHA")
    if candidate.base_commit == candidate.fix_commit:
        raise SourceError("C 与 D 不能相同")
    for name, value in (
        ("test_delta_sha256", candidate.test_delta_sha256),
        ("prompt_sha256", candidate.prompt_sha256),
        ("commands_sha256", candidate.commands_sha256),
    ):
        if not SHA256.fullmatch(value):
            raise SourceError(f"{name} 必须是 64 位小写 SHA256")
    if not isinstance(candidate.c_only_test_paths, tuple) or not candidate.c_only_test_paths:
        raise SourceError("c_only_test_paths 必须是非空冻结元组")
    paths = tuple(_validate_relative_path(path) for path in candidate.c_only_test_paths)
    if len({_windows_key(path) for path in paths}) != len(paths):
        raise SourceError("公开复现测试路径存在重复或 Windows 大小写冲突")
    if paths != tuple(sorted(paths, key=_windows_key)):
        raise SourceError("c_only_test_paths 必须按 Windows 规范键排序后冻结")
    if any(not _is_hidden_validation_path(path) for path in paths):
        raise SourceError("公开复现测试增量只能包含 *_test.go 或 testdata 下的文件")
    if not any(path.casefold().endswith("_test.go") for path in paths):
        raise SourceError("公开复现测试增量至少要包含一个 Go 测试文件")
    return repository, paths


def _git_environment(runtime: Path) -> dict[str, str]:
    home = runtime / "home"
    temporary = runtime / "tmp"
    home.mkdir(parents=True)
    temporary.mkdir(parents=True)
    environment = {
        key: value
        for key, value in os.environ.items()
        if key in {"PATH", "SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT"}
    }
    environment.update({
        "HOME": str(home),
        "USERPROFILE": str(home),
        "XDG_CONFIG_HOME": str(home / "config"),
        "TMP": str(temporary),
        "TEMP": str(temporary),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "NUL" if os.name == "nt" else "/dev/null",
        "GIT_TERMINAL_PROMPT": "0",
        "GCM_INTERACTIVE": "Never",
        "GIT_LFS_SKIP_SMUDGE": "1",
        "GIT_OPTIONAL_LOCKS": "0",
    })
    return environment


def _run_git(
    executable: Path,
    arguments: Sequence[str],
    *,
    cwd: Path,
    environment: dict[str, str],
) -> bytes:
    argv = [str(executable), *map(str, arguments)]
    try:
        completed = subprocess.run(
            argv,
            cwd=cwd,
            env=environment,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            shell=False,
            timeout=600,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise SourceError(f"git.exe 执行失败: {exc}") from exc
    if completed.returncode != 0:
        detail = completed.stderr.decode("utf-8", errors="replace").strip()
        raise SourceError(f"git.exe 返回 {completed.returncode}: {detail[-1000:]}")
    return completed.stdout


def _find_git(value: Path | str | None) -> Path:
    if value is None:
        found = shutil.which("git.exe")
        if not found:
            raise SourceError("Windows PATH 中未找到 git.exe")
        executable = Path(found)
    else:
        executable = Path(value)
    if not executable.is_file() or executable.name.casefold() != "git.exe":
        raise SourceError("git_executable 必须指向真实 git.exe")
    return executable.resolve(strict=True)


def _decode_git_paths(output: bytes) -> tuple[str, ...]:
    result: list[str] = []
    for raw in output.split(b"\0"):
        if not raw:
            continue
        try:
            result.append(_validate_relative_path(raw.decode("utf-8")))
        except UnicodeDecodeError as exc:
            raise SourceError("仓库包含不能在 Windows 上可靠表示的文件名") from exc
    if len({_windows_key(path) for path in result}) != len(result):
        raise SourceError("仓库文件名在 Windows 上发生大小写或 Unicode 冲突")
    return tuple(result)


def _tree_files(
    git: Path,
    mirror: Path,
    commit: str,
    *,
    environment: dict[str, str],
) -> tuple[_TreeBlob, ...]:
    output = _run_git(
        git,
        ["-C", str(mirror), "ls-tree", "-rz", "-r", "--full-tree", commit],
        cwd=mirror.parent,
        environment=environment,
    )
    entries: list[_TreeBlob] = []
    for record in output.split(b"\0"):
        if not record:
            continue
        try:
            header, raw_path = record.split(b"\t", 1)
            mode, object_type, object_id = header.decode("ascii").split(" ", 2)
            path = _validate_relative_path(raw_path.decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as exc:
            raise SourceError("git ls-tree 返回了不安全或无法解析的记录") from exc
        if mode not in {"100644", "100755"} or object_type != "blob":
            raise SourceError(f"源码树包含链接、子模块或非常规条目: {path}")
        if not re.fullmatch(r"[0-9a-f]{40,64}", object_id):
            raise SourceError("git ls-tree 返回了非法对象 ID")
        entries.append(_TreeBlob(path=path, object_id=object_id))
    if len({_windows_key(entry.path) for entry in entries}) != len(entries):
        raise SourceError("源码树文件名在 Windows 上发生冲突")
    return tuple(entries)


def _extract_git_tree(
    git: Path,
    mirror: Path,
    entries: Iterable[_TreeBlob],
    destination: Path,
    *,
    environment: dict[str, str],
) -> None:
    """直接读取 Git blob，避免 ``git archive`` 的 export-ignore 语义。"""

    destination.mkdir()
    argv = [str(git), "-C", str(mirror), "cat-file", "--batch"]
    process = subprocess.Popen(
        argv,
        cwd=mirror.parent,
        env=environment,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        shell=False,
    )
    if process.stdin is None or process.stdout is None or process.stderr is None:
        process.kill()
        raise SourceError("无法建立 git cat-file 管道")
    try:
        for entry in entries:
            process.stdin.write(entry.object_id.encode("ascii") + b"\n")
            process.stdin.flush()
            header = process.stdout.readline()
            parts = header.rstrip(b"\n").split()
            if len(parts) != 3 or parts[0] != entry.object_id.encode("ascii") or parts[1] != b"blob":
                raise SourceError(f"无法读取 Git blob: {entry.path}")
            try:
                size = int(parts[2])
            except ValueError as exc:
                raise SourceError(f"Git blob 长度非法: {entry.path}") from exc
            payload = process.stdout.read(size)
            terminator = process.stdout.read(1)
            if len(payload) != size or terminator != b"\n":
                raise SourceError(f"Git blob 内容被截断: {entry.path}")
            target = _inside(
                destination,
                destination.joinpath(*PurePosixPath(entry.path).parts),
            )
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open("xb") as handle:
                handle.write(payload)
        process.stdin.close()
        try:
            returncode = process.wait(timeout=600)
        except subprocess.TimeoutExpired as exc:
            process.kill()
            process.wait()
            raise SourceError("git cat-file 超时") from exc
        if returncode:
            detail = process.stderr.read().decode("utf-8", errors="replace").strip()
            raise SourceError(f"git cat-file 返回 {returncode}: {detail[-1000:]}")
    except Exception:
        if process.poll() is None:
            process.kill()
            process.wait()
        raise
    finally:
        for stream in (process.stdin, process.stdout, process.stderr):
            if not stream.closed:
                stream.close()
    _assert_no_links(destination)


def _assert_no_links(root: Path) -> None:
    if not root.is_dir() or _path_is_link_or_reparse(root):
        raise SourceError(f"目录必须是真实目录: {root}")
    for current, directories, files in os.walk(root, topdown=True, followlinks=False):
        current_path = Path(current)
        for name in [*directories, *files]:
            path = current_path / name
            if _path_is_link_or_reparse(path):
                raise SourceError(f"产物包含链接或重解析点: {path.relative_to(root)}")


def _file_manifest(root: Path, *, exclude_git: bool = False) -> dict[str, str]:
    _assert_no_links(root)
    result: dict[str, str] = {}
    for current, directories, files in os.walk(root, topdown=True, followlinks=False):
        current_path = Path(current)
        if exclude_git:
            directories[:] = [name for name in directories if name.casefold() != ".git"]
        for name in files:
            path = current_path / name
            relative = path.relative_to(root).as_posix()
            result[relative] = _file_sha256(path)
    return dict(sorted(result.items(), key=lambda item: _windows_key(item[0])))


def _atomic_json(path: Path, value: dict[str, Any]) -> None:
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        payload = json.dumps(
            value, ensure_ascii=False, allow_nan=False, indent=2, sort_keys=True
        ) + "\n"
        with temporary.open("x", encoding="utf-8", newline="\n") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _remove_tree(boundary: Path, path: Path) -> None:
    """删除模块自己创建的精确目录，并处理 Windows Git 只读对象文件。"""

    target = _inside(boundary, path)
    if target == boundary:
        raise SourceError("拒绝删除实例根或当前物化根")
    if not target.exists():
        return
    if _path_is_link_or_reparse(target):
        raise SourceError(f"拒绝递归删除链接或重解析点: {target}")

    def make_writable(function: Any, filename: str, _error: Any) -> None:
        os.chmod(filename, stat.S_IREAD | stat.S_IWRITE | stat.S_IEXEC)
        function(filename)

    shutil.rmtree(target, onerror=make_writable)


def _copy_reproduction_tests(
    baseline: Path,
    gold: Path,
    paths: tuple[str, ...],
    d_files: dict[str, str],
    c_files: dict[str, str],
) -> list[dict[str, Any]]:
    details: list[dict[str, Any]] = []
    for relative in paths:
        before = d_files.get(relative)
        after = c_files.get(relative)
        if before == after:
            raise SourceError(f"冻结的公开复现测试在 C 与 D 间没有变化: {relative}")
        target = baseline.joinpath(*PurePosixPath(relative).parts)
        if after is None:
            if not target.is_file():
                raise SourceError(f"D 中缺少待删除的公开复现测试: {relative}")
            target.unlink()
            status = "deleted"
        else:
            source = gold.joinpath(*PurePosixPath(relative).parts)
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.exists() and not target.is_file():
                raise SourceError(f"公开复现测试与 D 的目录结构冲突: {relative}")
            shutil.copyfile(source, target)
            status = "added" if before is None else "modified"
        details.append({
            "path": relative,
            "status": status,
            "base_sha256": before,
            "fix_sha256": after,
        })
    _assert_no_links(baseline)
    return details


def _sanitize_solver_repository(
    solver: Path,
    git: Path,
    *,
    runtime: Path,
    environment: dict[str, str],
    forbidden_shas: tuple[str, str],
) -> dict[str, Any]:
    template = runtime / "empty-git-template"
    template.mkdir()
    _run_git(
        git,
        ["init", "--initial-branch=work", f"--template={template}", str(solver)],
        cwd=solver.parent,
        environment=environment,
    )
    for key, value in (
        ("core.autocrlf", "false"),
        ("core.filemode", "false"),
        ("user.name", "Repository Maintainer"),
        ("user.email", "maintainer@localhost"),
    ):
        _run_git(
            git,
            ["-C", str(solver), "config", "--local", key, value],
            cwd=solver.parent,
            environment=environment,
        )
    _run_git(
        git,
        ["-C", str(solver), "add", "--all", "--force"],
        cwd=solver.parent,
        environment=environment,
    )
    commit_environment = dict(environment)
    commit_environment.update({
        "GIT_AUTHOR_DATE": "2000-01-01T00:00:00Z",
        "GIT_COMMITTER_DATE": "2000-01-01T00:00:00Z",
    })
    _run_git(
        git,
        [
            "-C", str(solver), "-c", "commit.gpgSign=false", "commit",
            "--no-gpg-sign", "--no-verify", "-m", BASELINE_MESSAGE,
        ],
        cwd=solver.parent,
        environment=commit_environment,
    )
    count = _run_git(
        git,
        ["-C", str(solver), "rev-list", "--all", "--count"],
        cwd=solver.parent,
        environment=environment,
    ).decode("ascii").strip()
    log = _run_git(
        git,
        ["-C", str(solver), "log", "--all", "--format=%H%x00%s"],
        cwd=solver.parent,
        environment=environment,
    )
    remotes = _run_git(
        git,
        ["-C", str(solver), "remote"],
        cwd=solver.parent,
        environment=environment,
    )
    tags = _run_git(
        git,
        ["-C", str(solver), "tag", "--list"],
        cwd=solver.parent,
        environment=environment,
    )
    status = _run_git(
        git,
        ["-C", str(solver), "status", "--porcelain=v1", "--untracked-files=all"],
        cwd=solver.parent,
        environment=environment,
    )
    if count != "1" or remotes.strip() or tags.strip() or status.strip():
        raise SourceError("求解 Git 基线不是单提交、无远端、无标签且 clean")
    entries = log.rstrip(b"\n").split(b"\0", 1)
    if len(entries) != 2 or entries[1] != BASELINE_MESSAGE.encode("utf-8"):
        raise SourceError("求解 Git 基线提交信息不符合中性约定")
    needles = tuple(sha.encode("ascii") for sha in forbidden_shas)
    for path in solver.rglob("*"):
        if path.is_file() and not _path_is_link_or_reparse(path):
            if _file_contains_any(path, needles):
                raise SourceError("求解目录泄露了上游 C/D 提交 SHA")
    baseline_commit = entries[0].decode("ascii")
    if not SHA40.fullmatch(baseline_commit):
        raise SourceError("无法确认求解基线提交")
    return {
        "commit": baseline_commit,
        "commit_count": 1,
        "message": BASELINE_MESSAGE,
        "branch": "work",
        "clean": True,
        "remotes": [],
        "tags": [],
        "upstream_history_present": False,
    }


def materialize_source(
    candidate: FrozenSourceCandidate,
    instance_root: Path | str,
    *,
    git_executable: Path | str | None = None,
    output_name: str = "materialized-source",
    allow_local_repository: bool = False,
    repository_cache_root: Path | str | None = None,
    instance_boundary: Path | str | None = None,
) -> SourceArtifacts:
    """校验 C/D 与冻结公开复现测试，并原子发布三份目录树。"""

    root = _assert_instance_root(Path(instance_root))
    boundary = (
        _assert_instance_root(Path(instance_boundary))
        if instance_boundary is not None
        else root
    )
    _inside(boundary, root)
    if not SAFE_OUTPUT_NAME.fullmatch(output_name) or output_name in {".", ".."}:
        raise SourceError("output_name 只能是安全的单级目录名")
    target = _inside(root, root / output_name)
    if target.exists():
        raise SourceError(f"来源产物目录已存在，禁止覆盖: {target}")
    repository, hidden_paths = _validate_candidate(
        candidate, allow_local_repository=allow_local_repository
    )
    git = _find_git(git_executable)
    staging = _inside(root, root / f".{output_name}.{uuid.uuid4().hex}.tmp")
    staging.mkdir()
    try:
        runtime = staging / "runtime"
        runtime.mkdir()
        environment = _git_environment(runtime)
        mirror_is_cached = repository_cache_root is not None
        if mirror_is_cached:
            mirror, mirror_cache_hit = _cached_bare_mirror(
                git,
                repository,
                Path(repository_cache_root),
                boundary=boundary,
                environment=environment,
            )
            if mirror_cache_hit:
                _run_git(
                    git,
                    [
                        "-C", str(mirror), "fetch", "--force", "--prune",
                        "--no-tags", "origin", candidate.base_commit,
                        candidate.fix_commit,
                    ],
                    cwd=staging,
                    environment=environment,
                )
        else:
            mirror_cache_hit = False
            mirror = staging / "source-mirror"
            _run_git(
                git,
                [
                    "clone", "--no-checkout", "--no-tags", "--config",
                    "core.autocrlf=false", repository, str(mirror),
                ],
                cwd=staging,
                environment=environment,
            )
        for commit in (candidate.base_commit, candidate.fix_commit):
            resolved = _run_git(
                git,
                ["-C", str(mirror), "rev-parse", "--verify", f"{commit}^{{commit}}"],
                cwd=staging,
                environment=environment,
            ).decode("ascii").strip()
            if resolved != commit:
                raise SourceError(f"仓库中无法精确解析冻结提交: {commit}")
        parents = _run_git(
            git,
            ["-C", str(mirror), "rev-list", "--parents", "-n", "1", candidate.fix_commit],
            cwd=staging,
            environment=environment,
        ).decode("ascii").strip().split()
        if parents != [candidate.fix_commit, candidate.base_commit]:
            raise SourceError("修复提交 C 必须恰有一个父提交且该父提交必须是 D")

        d_tree_paths = _tree_files(
            git, mirror, candidate.base_commit, environment=environment
        )
        c_tree_paths = _tree_files(
            git, mirror, candidate.fix_commit, environment=environment
        )
        changed_paths = set(_decode_git_paths(_run_git(
            git,
            [
                "-C", str(mirror), "diff", "--name-only", "-z", "--no-renames",
                candidate.base_commit, candidate.fix_commit,
            ],
            cwd=staging,
            environment=environment,
        )))
        changed_validation = {
            path for path in changed_paths if _is_hidden_validation_path(path)
        }
        if not changed_validation or not changed_validation.issubset(set(hidden_paths)):
            raise SourceError("冻结清单必须覆盖 C 相对 D 的全部公开复现测试与 testdata 变化")
        if any(path not in changed_paths for path in hidden_paths):
            raise SourceError("冻结公开复现测试清单包含 C/D 间未变化的文件")
        delta = _run_git(
            git,
            [
                "-C", str(mirror), "diff", "--binary", "--full-index",
                "--no-ext-diff", "--no-renames", candidate.base_commit,
                candidate.fix_commit, "--", *hidden_paths,
            ],
            cwd=staging,
            environment=environment,
        )
        if not delta or _sha256_bytes(delta) != candidate.test_delta_sha256:
            raise SourceError("公开复现测试增量与冻结 SHA256 不一致")

        solver = staging / "solver"
        baseline = staging / "baseline"
        gold = staging / "gold"
        _extract_git_tree(
            git, mirror, d_tree_paths, solver, environment=environment
        )
        _extract_git_tree(
            git, mirror, d_tree_paths, baseline, environment=environment
        )
        _extract_git_tree(
            git, mirror, c_tree_paths, gold, environment=environment
        )
        if not mirror_is_cached:
            _remove_tree(staging, mirror)

        d_files = _file_manifest(solver)
        c_files = _file_manifest(gold)
        reproduction_details = _copy_reproduction_tests(
            baseline, gold, hidden_paths, d_files, c_files
        )
        # Task Agent and the public repository both see the exact same frozen
        # reproduction tests.  Product changes from C remain confined to gold.
        _copy_reproduction_tests(solver, gold, hidden_paths, d_files, c_files)
        dockerfile = install_dockerfile(
            (solver, baseline, gold),
            working_directory=candidate.reproduction_working_directory,
            target_command=candidate.reproduction_target_command,
        )
        solver_git = _sanitize_solver_repository(
            solver,
            git,
            runtime=runtime,
            environment=environment,
            forbidden_shas=(candidate.base_commit, candidate.fix_commit),
        )
        solver_files = _file_manifest(solver, exclude_git=True)
        expected_solver_files = dict(d_files)
        for relative in hidden_paths:
            fixed = c_files.get(relative)
            if fixed is None:
                expected_solver_files.pop(relative, None)
            else:
                expected_solver_files[relative] = fixed
        expected_solver_files["Dockerfile"] = dockerfile["sha256"]
        expected_solver_files = dict(
            sorted(expected_solver_files.items(), key=lambda item: _windows_key(item[0]))
        )
        if solver_files != expected_solver_files:
            raise SourceError("重建 Git 基线时改变了 D + 公开复现测试 + Dockerfile 工作树")
        baseline_files = _file_manifest(baseline)
        gold_files = _file_manifest(gold)
        _remove_tree(staging, runtime)

        candidate_record = {
            "repo_url": repository,
            "base_commit": candidate.base_commit,
            "fix_commit": candidate.fix_commit,
            "c_only_test_paths": list(hidden_paths),
            "test_delta_sha256": candidate.test_delta_sha256,
            "prompt_sha256": candidate.prompt_sha256,
            "commands_sha256": candidate.commands_sha256,
            "reproduction_working_directory": candidate.reproduction_working_directory,
            "reproduction_target_command": candidate.reproduction_target_command,
        }
        manifest_value = {
            "schema_version": 1,
            "kind": "windows_source_materialization",
            "candidate": candidate_record,
            "candidate_sha256": _sha256_bytes(_canonical_bytes(candidate_record)),
            "parent_verification": {
                "fix": candidate.fix_commit,
                "parent": candidate.base_commit,
                "parent_count": 1,
                "verified": True,
            },
            "repository_cache": {
                "mode": "instance-bare-mirror" if mirror_is_cached else "per-task-clone",
                "cache_hit": mirror_cache_hit,
            },
            "public_reproduction_tests": {
                "delta_sha256": candidate.test_delta_sha256,
                "files": reproduction_details,
                "visible_to_task_agent": True,
                "published_with_buggy_source": True,
            },
            "dockerfile": dockerfile,
            "isolation": {
                "mode": "filesystem-copy",
                "platform": "windows",
                "docker": False,
                "wsl": False,
                "os_sandbox": False,
                "security_boundary": False,
                "filesystem_copy_only": True,
            },
            "trees": {
                "solver": {
                    "relative_path": "solver",
                    "files": solver_files,
                    "worktree_sha256": _sha256_bytes(_canonical_bytes(solver_files)),
                    "git": solver_git,
                    "contains_public_reproduction_tests": True,
                },
                "baseline": {
                    "relative_path": "baseline",
                    "files": baseline_files,
                    "worktree_sha256": _sha256_bytes(_canonical_bytes(baseline_files)),
                    "contains_public_reproduction_tests": True,
                },
                "gold": {
                    "relative_path": "gold",
                    "files": gold_files,
                    "worktree_sha256": _sha256_bytes(_canonical_bytes(gold_files)),
                    "commit": candidate.fix_commit,
                },
            },
        }
        manifest = staging / "artifact-manifest.json"
        _atomic_json(manifest, manifest_value)
        _assert_no_links(staging)
        os.replace(staging, target)
        final_manifest = target / "artifact-manifest.json"
        return SourceArtifacts(
            root=target,
            solver=target / "solver",
            baseline=target / "baseline",
            gold=target / "gold",
            manifest=final_manifest,
            manifest_sha256=_file_sha256(final_manifest),
        )
    except Exception:
        if staging.exists():
            _remove_tree(root, staging)
        raise
