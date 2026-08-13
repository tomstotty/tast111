"""Two-state lifecycle for one independently deployed Windows instance.

``running`` freezes the deployed application while task workspaces continue to
change normally.  ``maintenance`` begins only after a controller-written run
summary has been stored.  The next run freezes the new application bytes.
"""

from __future__ import annotations

import errno
import hashlib
import json
import os
import re
import stat
import uuid
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Iterator, Mapping

from .workflow import utc_now


class LifecycleError(RuntimeError):
    """The instance lifecycle is missing, inconsistent, or used out of order."""


SHA256 = re.compile(r"^[0-9a-f]{64}$")
SAFE_INSTANCE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
MODES = frozenset({"maintenance", "running"})


def _is_link_or_reparse(path: Path) -> bool:
    info = path.lstat()
    attributes = getattr(info, "st_file_attributes", 0)
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    return stat.S_ISLNK(info.st_mode) or bool(attributes & reparse_flag)


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def harness_manifest(instance_root: Path | str) -> dict[str, Any]:
    """Hash the installed controller, policies, Skills, launcher and template."""

    root = Path(os.path.abspath(instance_root))
    if not root.is_dir() or _is_link_or_reparse(root):
        raise LifecycleError("InstanceRoot 必须是普通目录")
    entries: list[dict[str, Any]] = []
    candidates: list[Path] = [root / "instance.json"]
    if not candidates[0].is_file() or _is_link_or_reparse(candidates[0]):
        raise LifecycleError("实例缺少普通 instance.json")
    for directory_name in ("app", "bin", "config"):
        directory = root / directory_name
        if not directory.is_dir() or _is_link_or_reparse(directory):
            raise LifecycleError(f"实例缺少普通 {directory_name} 目录")
        candidates.extend(directory.rglob("*"))
    for path in sorted(candidates, key=lambda item: item.as_posix().casefold()):
        relative = path.relative_to(root)
        if "__pycache__" in relative.parts or path.suffix.lower() in {".pyc", ".pyo"}:
            continue
        if _is_link_or_reparse(path):
            raise LifecycleError(f"app 不能包含链接或重解析点: {relative.as_posix()}")
        if path.is_dir():
            continue
        if not path.is_file():
            raise LifecycleError(f"app 包含不支持的文件类型: {relative.as_posix()}")
        entries.append({
            "path": relative.as_posix(),
            "size": path.stat().st_size,
            "sha256": _file_sha256(path),
        })
    if not entries:
        raise LifecycleError("实例 Harness 发布内容不能为空")
    encoded = json.dumps(
        entries, ensure_ascii=False, separators=(",", ":"), sort_keys=True
    ).encode("utf-8")
    return {
        "schema_version": 1,
        "file_count": len(entries),
        "sha256": hashlib.sha256(encoded).hexdigest(),
        "files": entries,
    }


def _atomic_json(path: Path, value: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        with temporary.open("x", encoding="utf-8", newline="\n") as handle:
            json.dump(dict(value), handle, ensure_ascii=False, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _publish_json(path: Path, value: Mapping[str, Any]) -> None:
    """Create one immutable JSON receipt, accepting byte-equivalent replay."""

    encoded = (
        json.dumps(dict(value), ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    ).encode("utf-8")
    if path.exists():
        if not path.is_file() or path.is_symlink() or path.read_bytes() != encoded:
            raise LifecycleError(f"运行总结已存在且内容不同: {path}")
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        with temporary.open("xb") as handle:
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.link(temporary, path)
        except FileExistsError:
            if path.read_bytes() != encoded:
                raise LifecycleError(f"运行总结并发写入内容不同: {path}")
    finally:
        temporary.unlink(missing_ok=True)


def _load_json(path: Path, description: str) -> dict[str, Any]:
    if not path.is_file() or path.is_symlink():
        raise LifecycleError(f"{description} 缺失或不是普通文件")
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise LifecycleError(f"{description} 不是合法 UTF-8 JSON") from exc
    if not isinstance(value, dict):
        raise LifecycleError(f"{description} 必须是 JSON 对象")
    return value


@contextmanager
def _lifecycle_lock(path: Path) -> Iterator[None]:
    """Serialize the two rare mode transitions without a database or wait queue."""

    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    locked = False
    try:
        if os.fstat(descriptor).st_size == 0:
            os.write(descriptor, b"0")
            os.fsync(descriptor)
        os.lseek(descriptor, 0, os.SEEK_SET)
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(descriptor, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            locked = True
        except OSError as exc:
            if exc.errno in {
                errno.EACCES,
                errno.EAGAIN,
                getattr(errno, "EDEADLK", errno.EACCES),
            }:
                raise LifecycleError("实例状态正在切换，请稍后重新读取状态") from exc
            raise
        yield
    finally:
        if locked:
            os.lseek(descriptor, 0, os.SEEK_SET)
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(descriptor, msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(descriptor, fcntl.LOCK_UN)
        os.close(descriptor)


@dataclass(frozen=True)
class LifecycleRecord:
    instance_id: str
    mode: str
    cycle_index: int
    cycle_id: str | None
    assignment_sha256: str
    application_sha256: str | None
    started_at: str | None
    summary_path: str | None
    summary_sha256: str | None
    updated_at: str

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


class InstanceLifecycle:
    """Persist and enforce ``maintenance`` / ``running`` for one instance."""

    def __init__(
        self,
        instance_root: Path | str,
        *,
        instance_id: str,
        assignment_sha256: str,
    ) -> None:
        if not SHA256.fullmatch(assignment_sha256):
            raise LifecycleError("assignment_sha256 必须是 64 位小写十六进制")
        self.root = Path(os.path.abspath(instance_root))
        self.instance_id = instance_id
        self.assignment_sha256 = assignment_sha256
        self.lifecycle_root = self.root / "state" / "lifecycle"
        self.state_path = self.lifecycle_root / "instance-mode.json"
        self.lock_path = self.lifecycle_root / ".mode.lock"

    def initialize(self) -> LifecycleRecord:
        """Create the initial maintenance state during installation."""

        with _lifecycle_lock(self.lock_path):
            if self.state_path.exists():
                return self.status(verify_application=False)
            record = LifecycleRecord(
                instance_id=self.instance_id,
                mode="maintenance",
                cycle_index=0,
                cycle_id=None,
                assignment_sha256=self.assignment_sha256,
                application_sha256=None,
                started_at=None,
                summary_path=None,
                summary_sha256=None,
                updated_at=utc_now(),
            )
            _atomic_json(self.state_path, {"schema_version": 1, **record.as_dict()})
            return record
    def status(self, *, verify_application: bool = True) -> LifecycleRecord:
        value = _load_json(self.state_path, "实例生命周期状态")
        if value.get("schema_version") != 1:
            raise LifecycleError("实例生命周期 schema_version 必须是 1")
        try:
            record = LifecycleRecord(**{
                field: value.get(field)
                for field in LifecycleRecord.__dataclass_fields__
            })
        except TypeError as exc:
            raise LifecycleError("实例生命周期字段不完整") from exc
        if (
            record.instance_id != self.instance_id
            or record.assignment_sha256 != self.assignment_sha256
            or record.mode not in MODES
            or not isinstance(record.cycle_index, int)
            or record.cycle_index < 0
        ):
            raise LifecycleError("实例生命周期身份或模式不一致")
        if record.mode == "running":
            if (
                not record.cycle_id
                or not SHA256.fullmatch(str(record.application_sha256 or ""))
                or not record.started_at
            ):
                raise LifecycleError("运行态缺少冻结版本或周期身份")
            if verify_application:
                actual = harness_manifest(self.root)["sha256"]
                if actual != record.application_sha256:
                    raise LifecycleError("运行态 Harness 已变化，请先停止运行并总结本轮问题")
        elif record.cycle_index > 0:
            if (
                not record.summary_path
                or not SHA256.fullmatch(str(record.summary_sha256 or ""))
            ):
                raise LifecycleError("维护态缺少上一轮运行总结")
            summary = self.root / record.summary_path
            try:
                summary.resolve().relative_to(self.root.resolve())
            except ValueError as exc:
                raise LifecycleError("运行总结路径越出实例") from exc
            if (
                not summary.is_file()
                or summary.is_symlink()
                or _file_sha256(summary) != record.summary_sha256
            ):
                raise LifecycleError("上一轮运行总结缺失或哈希漂移")
        return record

    def require_running(self) -> LifecycleRecord:
        record = self.status(verify_application=True)
        if record.mode != "running":
            raise LifecycleError("实例当前处于维护态；完成维护并开始运行后再推进题目")
        return record

    def inspect(self) -> dict[str, Any]:
        """Read mode plus current release integrity without blocking recovery actions."""

        record = self.status(verify_application=False)
        current_sha: str | None = None
        error: str | None = None
        try:
            current_sha = str(harness_manifest(self.root)["sha256"])
        except (LifecycleError, OSError) as exc:
            error = str(exc)
        expected_sha = record.application_sha256 if record.mode == "running" else None
        integrity = (
            current_sha == expected_sha
            if expected_sha is not None and current_sha is not None
            else record.mode == "maintenance" and error is None
        )
        return {
            **record.as_dict(),
            "current_application_sha256": current_sha,
            "application_integrity": integrity,
            "application_error": error,
        }

    def begin_run(self) -> LifecycleRecord:
        """Freeze the current application and enter a new running cycle."""

        with _lifecycle_lock(self.lock_path):
            current = self.status(verify_application=False)
            if current.mode != "maintenance":
                raise LifecycleError("实例已经处于运行态")
            # status() verifies the preceding summary before a later cycle begins.
            if current.cycle_index > 0:
                self.status(verify_application=False)
            manifest = harness_manifest(self.root)
            cycle_index = current.cycle_index + 1
            now = utc_now()
            record = LifecycleRecord(
                instance_id=self.instance_id,
                mode="running",
                cycle_index=cycle_index,
                cycle_id=f"run-{cycle_index:04d}-{uuid.uuid4().hex[:12]}",
                assignment_sha256=self.assignment_sha256,
                application_sha256=str(manifest["sha256"]),
                started_at=now,
                summary_path=None,
                summary_sha256=None,
                updated_at=now,
            )
            _atomic_json(self.state_path, {"schema_version": 1, **record.as_dict()})
            return record


    def finish_run(
        self,
        summary: Mapping[str, Any],
        *,
        worker_status: Mapping[str, Any],
    ) -> LifecycleRecord:
        """Store the controller's evidence-bound summary, then enter maintenance."""

        with _lifecycle_lock(self.lock_path):
            current = self.status(verify_application=False)
            if current.mode != "running":
                raise LifecycleError("实例当前不在运行态")
            current_application_sha: str | None = None
            application_error: str | None = None
            try:
                current_application_sha = str(harness_manifest(self.root)["sha256"])
            except (LifecycleError, OSError) as exc:
                application_error = str(exc)
            if worker_status.get("active_workflow_id") is not None:
                raise LifecycleError("当前题目尚未到达终态，不能结束运行周期")
            overview = summary.get("overview")
            observations = summary.get("observations")
            recommended = summary.get("recommended_changes")
            if not isinstance(overview, str) or not overview.strip():
                raise LifecycleError("运行总结必须包含非空 overview")
            if not isinstance(observations, list) or not all(
                isinstance(item, (str, dict)) for item in observations
            ):
                raise LifecycleError("运行总结 observations 必须是字符串或对象数组")
            if not isinstance(recommended, list) or not all(
                isinstance(item, (str, dict)) for item in recommended
            ):
                raise LifecycleError("运行总结 recommended_changes 必须是字符串或对象数组")
            summary_value = {
                "schema_version": 1,
                "kind": "run_summary",
                "instance_id": self.instance_id,
                "cycle_id": current.cycle_id,
                "cycle_index": current.cycle_index,
                "application_sha256": current.application_sha256,
                "current_application_sha256": current_application_sha,
                "application_changed": (
                    application_error is not None
                    or current_application_sha != current.application_sha256
                ),
                "application_error": application_error,
                "assignment_sha256": current.assignment_sha256,
                "started_at": current.started_at,
                "overview": overview.strip(),
                "observations": observations,
                "recommended_changes": recommended,
                "evidence": summary.get("evidence", []),
                "worker_status": dict(worker_status),
            }
            relative = Path("state") / "lifecycle" / "cycles" / str(current.cycle_id) / "run-summary.json"
            summary_path = self.root / relative
            _publish_json(summary_path, summary_value)
            summary_sha = _file_sha256(summary_path)
            now = utc_now()
            record = LifecycleRecord(
                instance_id=self.instance_id,
                mode="maintenance",
                cycle_index=current.cycle_index,
                cycle_id=current.cycle_id,
                assignment_sha256=current.assignment_sha256,
                application_sha256=current.application_sha256,
                started_at=current.started_at,
                summary_path=relative.as_posix(),
                summary_sha256=summary_sha,
                updated_at=now,
            )
            _atomic_json(self.state_path, {"schema_version": 1, **record.as_dict()})
            return record


def load_instance_lifecycle(instance_root: Path | str) -> InstanceLifecycle:
    """Load only the identity needed by the lifecycle management plane.

    Management commands must remain available when an assignment, pipeline, or
    publication dependency is unavailable.  Their trust boundary is therefore
    the ordinary instance root plus the immutable identity fields in
    ``instance.json``; task and delivery fields are deliberately not loaded.
    """

    root = Path(os.path.abspath(instance_root))
    if not root.is_dir() or _is_link_or_reparse(root):
        raise LifecycleError("InstanceRoot 必须是普通目录")
    config_path = root / "instance.json"
    if (
        not config_path.is_file()
        or config_path.is_symlink()
        or _is_link_or_reparse(config_path)
    ):
        raise LifecycleError("实例缺少普通 instance.json")
    value = _load_json(config_path, "instance.json")
    if value.get("schema_version") != 2:
        raise LifecycleError("instance.json schema_version 必须是 2")
    if value.get("platform") != "windows-native":
        raise LifecycleError("实例必须是 windows-native")
    instance_id = str(value.get("instance_id") or "")
    if not SAFE_INSTANCE_ID.fullmatch(instance_id):
        raise LifecycleError("instance_id 非法")
    files = value.get("files")
    if not isinstance(files, dict):
        raise LifecycleError("files 必须是对象")
    assignment_sha256 = str(files.get("assignments_sha256") or "")
    if not SHA256.fullmatch(assignment_sha256):
        raise LifecycleError("files.assignments_sha256 缺失或非法")
    return InstanceLifecycle(
        root,
        instance_id=instance_id,
        assignment_sha256=assignment_sha256,
    )


__all__ = [
    "InstanceLifecycle",
    "LifecycleError",
    "LifecycleRecord",
    "harness_manifest",
    "load_instance_lifecycle",
]
