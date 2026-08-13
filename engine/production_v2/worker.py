"""Windows v2 单实例持续 worker。

worker 只负责确定性的调度和唤醒：按冻结 assignment 的顺序选择题目、驱动
``WorkflowStore``、在语义审查点发布证据通知，并在决定落盘后继续。各业务阶段由
调用方提供的 ``PipelineProtocol`` 实现；本模块不读取其他实例，也不包含源码、CLI、
测试、发布或交付逻辑。
"""

from __future__ import annotations

import errno
import hashlib
import json
import os
import re
import threading
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping, Protocol, runtime_checkable

from .assignment import InstanceAssignment, TaskDefinition, load_assignment
from .workflow import TERMINAL, WorkflowRecord, WorkflowStore, utc_now


class WorkerError(RuntimeError):
    """实例 worker 的配置、证据或状态不满足约定。"""


class WorkerBusyError(WorkerError):
    """同一实例已有一个持有进程锁的 writer。"""


SHA256 = re.compile(r"^[0-9a-f]{64}$")


@dataclass(frozen=True)
class PipelineStatus:
    """流水线在当前工作流上的只读状态。

    到达 ``awaiting_controller_review`` 时两个字段都必须存在。路径可以是相对实例
    根目录的路径，也可以是仍位于实例根目录内的绝对路径。
    """

    review_bundle_path: Path | str | None = None
    review_bundle_sha256: str | None = None


@runtime_checkable
class PipelineProtocol(Protocol):
    """业务流水线接入 worker 所需的最小接口。

    ``handle_stage`` 必须遵守 ``WorkflowStore`` 对阶段处理器的幂等和收据要求；
    ``status`` 必须只读，不能推进阶段或调用解题 CLI。
    """

    def handle_stage(self, record: WorkflowRecord, stage: str) -> dict[str, Any]:
        """执行一个由 ``WorkflowStore`` 领取的阶段并返回确定性证据。"""

    def status(self, record: WorkflowRecord) -> PipelineStatus:
        """返回当前流水线状态；审查点必须提供 review bundle 身份。"""


HandlerFactory = Callable[[TaskDefinition, Path], PipelineProtocol]
RuntimeGuard = Callable[[], Any]


@dataclass(frozen=True)
class WorkerStatus:
    controller: str
    assignment_sha256: str
    lifecycle: str
    target: int
    task_count: int
    accepted: int
    delivered: int
    rejected: int
    ineligible: int
    technical_failed: int
    failed: int
    pending: int
    active_task_id: str | None
    active_workflow_id: str | None
    active_revision: int | None
    attention_ready: bool

    def as_dict(self) -> dict[str, Any]:
        return {
            "controller": self.controller,
            "assignment_sha256": self.assignment_sha256,
            "lifecycle": self.lifecycle,
            "target": self.target,
            "task_count": self.task_count,
            "accepted": self.accepted,
            "delivered": self.delivered,
            "rejected": self.rejected,
            "ineligible": self.ineligible,
            "technical_failed": self.technical_failed,
            "failed": self.failed,
            "pending": self.pending,
            "active_task_id": self.active_task_id,
            "active_workflow_id": self.active_workflow_id,
            "active_revision": self.active_revision,
            "attention_ready": self.attention_ready,
        }


@dataclass(frozen=True)
class TickResult:
    action: str
    task_id: str | None
    workflow_id: str | None
    workflow_status: str | None
    changed: bool
    status: WorkerStatus


@dataclass(frozen=True)
class LoopResult:
    reason: str
    status: WorkerStatus


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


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


def _load_json(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise WorkerError(f"无法读取 worker 文件 {path}: {exc}") from exc
    if not isinstance(value, dict):
        raise WorkerError(f"worker 文件必须是 JSON 对象: {path}")
    return value


@contextmanager
def _instance_lock(path: Path) -> Iterator[None]:
    """持有一个实例级非阻塞进程锁，防止两个 worker 同时推进同一分片。"""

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
                raise WorkerBusyError("当前实例已有唯一 worker 在运行") from exc
            raise
        os.ftruncate(descriptor, 0)
        os.lseek(descriptor, 0, os.SEEK_SET)
        os.write(
            descriptor,
            json.dumps({"pid": os.getpid(), "locked_at": utc_now()}).encode("utf-8"),
        )
        os.fsync(descriptor)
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


class InstanceWorker:
    """只推进一个 Windows v2 实例的冻结题目分片。"""

    def __init__(
        self,
        *,
        assignment_path: Path | str,
        expected_controller: str,
        expected_assignment_sha256: str,
        instance_root: Path | str,
        handler_factory: HandlerFactory,
        workflow_root: Path | str | None = None,
        runtime_guard: RuntimeGuard | None = None,
        drain_path: Path | str | None = None,
        read_only: bool = False,
    ) -> None:
        if not SHA256.fullmatch(expected_assignment_sha256):
            raise WorkerError("expected_assignment_sha256 必须是 64 位小写十六进制")
        self.assignment_path = Path(assignment_path)
        self.expected_controller = expected_controller
        self.expected_assignment_sha256 = expected_assignment_sha256
        self.instance_root = Path(instance_root).resolve()
        self.read_only = read_only
        if read_only:
            if not self.instance_root.is_dir():
                raise WorkerError("只读状态查询要求实例目录已经存在")
        else:
            self.instance_root.mkdir(parents=True, exist_ok=True)
        self.workflow_root = (
            Path(workflow_root).resolve()
            if workflow_root is not None
            else self.instance_root / "state" / "workflows"
        )
        try:
            self.workflow_root.relative_to(self.instance_root)
        except ValueError as exc:
            raise WorkerError("workflow_root 必须位于当前实例目录内") from exc
        if not read_only:
            self.workflow_root.mkdir(parents=True, exist_ok=True)
        self.store = WorkflowStore(self.workflow_root, create=not read_only)
        self.handler_factory = handler_factory
        self.runtime_guard = runtime_guard
        self.lock_path = self.instance_root / ".worker.lock"
        self.attention_path = self.instance_root / "attention.json"
        self.wake_path = self.instance_root / "wake.requested.json"
        self.drain_path = self._inside_instance(
            drain_path or self.instance_root / "stop.requested.json",
            "drain_path",
        )
        self._signal = threading.Event()
        self._stop_requested = threading.Event()
        self._pipelines: dict[str, PipelineProtocol] = {}
        # 构造时即校验归属和冻结 SHA，避免 worker 启动后才发现分片漂移。
        self._assignment()

    def _assignment(self) -> InstanceAssignment:
        return load_assignment(
            self.assignment_path,
            expected_controller=self.expected_controller,
            expected_sha256=self.expected_assignment_sha256,
        )

    def wake(self) -> None:
        """唤醒本实例的持久 worker；不直接推进工作流。

        文件信号允许另一个 Windows 进程（例如当前 Codex heartbeat）唤醒持有
        ``run_loop`` 的唯一 worker；进程内 Event 只负责消除同进程延迟。
        """

        _atomic_json(self.wake_path, {
            "schema_version": 1,
            "instance_root": str(self.instance_root),
            "requested_at": utc_now(),
            "request_id": uuid.uuid4().hex,
        })
        self._signal.set()

    def request_stop(self) -> None:
        """请求当前进程内的 ``run_loop`` 在安全边界退出。"""

        self._stop_requested.set()
        self._signal.set()

    def seal_active_for_maintenance(
        self, *, reason: str, evidence: dict[str, Any]
    ) -> WorkerStatus:
        """封存当前活动题；调用方必须已经持有实例锁。"""

        if self.read_only:
            raise WorkerError("只读 worker 不能封存活动题")
        assignment = self._assignment()
        status = self._status_unlocked(assignment)
        if status.active_workflow_id is None:
            return status
        self.store.seal_for_maintenance(
            status.active_workflow_id,
            assignment.controller,
            reason=reason,
            evidence=evidence,
        )
        self._remove_stale_attention()
        return self._status_unlocked(assignment)

    def status(self) -> WorkerStatus:
        """只读汇总本实例状态；不会 reconcile 或执行阶段。"""

        return self._status_unlocked(self._assignment())

    def attention(self) -> dict[str, Any] | None:
        """只读返回当前审查唤醒证据；绝不推进或作出审查决定。"""

        if not self.attention_path.is_file():
            return None
        value = _load_json(self.attention_path)
        workflow = value.get("workflow")
        bundle = value.get("review_bundle")
        if (
            value.get("schema_version") != 1
            or value.get("controller") != self.expected_controller
            or not isinstance(workflow, dict)
            or not isinstance(bundle, dict)
        ):
            raise WorkerError("实例 attention 结构或所有权不合法")
        record = self.store.get(str(workflow.get("workflow_id") or ""))
        if (
            record.status != "awaiting_controller_review"
            or record.task_id != value.get("task", {}).get("task_id")
            or record.revision != workflow.get("revision")
        ):
            return None
        bundle_path = self._inside_instance(bundle.get("path"), "review bundle")
        expected_sha = str(bundle.get("sha256") or "")
        if (
            not bundle_path.is_file()
            or bundle_path.is_symlink()
            or not SHA256.fullmatch(expected_sha)
            or _file_sha256(bundle_path) != expected_sha
        ):
            raise WorkerError("attention 引用的 review bundle 缺失或哈希漂移")
        return value

    def tick(self) -> TickResult:
        """推进至多一个题目；单次调用绝不会触碰第二道题。"""

        if self.read_only:
            raise WorkerError("只读 worker 不能推进题目")

        with _instance_lock(self.lock_path):
            if self.runtime_guard is not None:
                self.runtime_guard()
            return self._tick_locked()

    def run_loop(
        self,
        poll_seconds: float,
        stop_file: Path | str,
    ) -> LoopResult:
        """持续推进本实例，并在状态不变时可中断地等待。

        循环持有实例锁，因此同一部署不可能再启动第二个 writer。状态有变化时立即处理
        下一 tick；等待审查等无变化状态使用实例私有 ``Event.wait``，可由 ``wake`` 或
        ``request_stop`` 中断。
        """

        if poll_seconds <= 0:
            raise WorkerError("poll_seconds 必须大于 0")
        if self.read_only:
            raise WorkerError("只读 worker 不能启动循环")
        # stop 文件同样属于实例私有控制面，禁止四套部署共用一个中央停止点。
        stop = self._inside_instance(stop_file, "stop_file")
        if stop != self.drain_path:
            raise WorkerError("stop_file 必须与当前实例的 drain_path 一致")
        with _instance_lock(self.lock_path):
            if self.runtime_guard is not None:
                self.runtime_guard()
            previous = self._status_unlocked(self._assignment())
            while True:
                if self._stop_requested.is_set():
                    return LoopResult("stopped", previous)
                if stop.is_file() and previous.active_workflow_id is None:
                    return LoopResult("drained", previous)
                if previous.lifecycle == "assignment_exhausted":
                    return LoopResult(previous.lifecycle, previous)
                if self.runtime_guard is not None:
                    self.runtime_guard()
                result = self._tick_locked()
                current = result.status
                if stop.is_file() and current.active_workflow_id is None:
                    return LoopResult("drained", current)
                if stop.is_file() and result.action == "attention_required":
                    return LoopResult("attention_required", current)
                if result.workflow_status in {"technical_failed", "failed"}:
                    # 上游或脚本故障后先结束本轮，避免一次供应商故障连续消费
                    # 多道题的唯一调用权；下一次独立 heartbeat 可继续下一题。
                    return LoopResult(result.workflow_status, current)
                if current.lifecycle == "assignment_exhausted":
                    return LoopResult(current.lifecycle, current)
                if current == previous:
                    deadline = poll_seconds
                    while deadline > 0:
                        interval = min(1.0, deadline)
                        self._signal.wait(interval)
                        self._signal.clear()
                        if self.wake_path.is_file():
                            self.wake_path.unlink(missing_ok=True)
                            break
                        if self._stop_requested.is_set():
                            break
                        deadline -= interval
                previous = current

    def _tick_locked(self) -> TickResult:
        assignment = self._assignment()
        before = self._status_unlocked(assignment)
        if before.lifecycle == "assignment_exhausted":
            return TickResult(
                before.lifecycle, None, None, None, False, before
            )
        draining = self.drain_path.is_file()
        if draining and before.active_workflow_id is None:
            return TickResult("drained", None, None, None, False, before)

        self._remove_stale_attention()
        chosen_task: TaskDefinition | None = None
        chosen_record: WorkflowRecord | None = None
        action = "idle"

        for task in assignment.tasks:
            record = self._latest_record(task)
            if record is not None and record.status in TERMINAL:
                continue
            if draining and (
                record is None or record.workflow_id != before.active_workflow_id
            ):
                continue
            chosen_task = task
            if record is None:
                record = self.store.create(task.task_id, assignment.controller)
                action = "workflow_created"
            record = self.store.reconcile(record.workflow_id, assignment.controller)
            chosen_record = record
            if record.status == "awaiting_controller_review":
                self._ensure_worker_attention(task, record)
                action = "attention_required"
                break
            if record.status in TERMINAL:
                action = record.status
                break

            pipeline = self._pipeline(task, record)
            try:
                record = self.store.advance(
                    record.workflow_id,
                    assignment.controller,
                    pipeline.handle_stage,
                    stage_guard=self.runtime_guard,
                )
            except Exception:
                # 若异常来自运行版本漂移，保持已经落盘的阶段收据并立即向上报告；
                # 业务阶段失败仍按 WorkflowStore 的终态收据自然收口。
                if self.runtime_guard is not None:
                    self.runtime_guard()
                # 业务阶段异常由 WorkflowStore 先写终态收据再抛出。终态可安全计数，
                # 结构损坏等未封存异常则继续向上抛，不能被 worker 吞掉。
                record = self.store.get(record.workflow_id)
                if record.status not in TERMINAL:
                    raise
            chosen_record = record
            if record.status == "awaiting_controller_review":
                self._ensure_worker_attention(task, record)
                action = "attention_required"
            else:
                action = record.status
            # 一个 tick 无论结果如何都只处理这一个题目。
            break

        after = self._status_unlocked(assignment)
        return TickResult(
            action=action,
            task_id=chosen_task.task_id if chosen_task else None,
            workflow_id=chosen_record.workflow_id if chosen_record else None,
            workflow_status=chosen_record.status if chosen_record else None,
            changed=after != before,
            status=after,
        )

    def _status_unlocked(self, assignment: InstanceAssignment) -> WorkerStatus:
        counts = {name: 0 for name in TERMINAL}
        pending = 0
        active_task_id: str | None = None
        active_workflow_id: str | None = None
        active_revision: int | None = None
        awaiting = False

        for task in assignment.tasks:
            record = self._latest_record(task)
            if record is None:
                pending += 1
                if active_task_id is None:
                    active_task_id = task.task_id
                continue
            if record.status in TERMINAL:
                counts[record.status] += 1
                continue
            pending += 1
            if active_task_id is None:
                active_task_id = task.task_id
                active_workflow_id = record.workflow_id
                active_revision = record.revision
            if record.status == "awaiting_controller_review":
                awaiting = True

        delivered = counts["delivered"]
        terminal_count = sum(counts.values())
        if terminal_count == len(assignment.tasks):
            lifecycle = "assignment_exhausted"
        elif awaiting:
            lifecycle = "awaiting_controller_review"
        elif terminal_count or active_workflow_id is not None:
            lifecycle = "running"
        else:
            lifecycle = "ready"
        return WorkerStatus(
            controller=assignment.controller,
            assignment_sha256=assignment.assignment_sha256,
            lifecycle=lifecycle,
            target=len(assignment.tasks),
            task_count=len(assignment.tasks),
            accepted=delivered,
            delivered=delivered,
            rejected=counts["rejected"],
            ineligible=counts["ineligible"],
            technical_failed=counts["technical_failed"],
            failed=counts["failed"],
            pending=pending,
            active_task_id=active_task_id,
            active_workflow_id=active_workflow_id,
            active_revision=active_revision,
            attention_ready=awaiting and self.attention_path.is_file(),
        )

    def _latest_record(self, task: TaskDefinition) -> WorkflowRecord | None:
        base = f"wf-{task.task_id}"
        candidates: list[tuple[int, Path]] = []
        base_path = self.workflow_root / base
        if base_path.is_dir():
            candidates.append((1, base_path))
        attempt_pattern = re.compile(re.escape(base) + r"-attempt-([0-9]{3})")
        for path in self.workflow_root.glob(f"{base}-attempt-*"):
            match = attempt_pattern.fullmatch(path.name)
            if path.is_dir() and match:
                candidates.append((int(match.group(1)), path))
        if not candidates:
            return None
        _attempt, path = max(candidates, key=lambda item: item[0])
        record = self.store.get(path.name)
        if record.task_id != task.task_id or record.controller != self.expected_controller:
            raise WorkerError(f"工作流 {record.workflow_id} 与 assignment 所有权不一致")
        return record

    def _pipeline(
        self, task: TaskDefinition, record: WorkflowRecord
    ) -> PipelineProtocol:
        existing = self._pipelines.get(record.workflow_id)
        if existing is not None:
            return existing
        pipeline = self.handler_factory(
            task, self.workflow_root / record.workflow_id
        )
        if not isinstance(pipeline, PipelineProtocol):
            raise WorkerError("handler_factory 必须返回 PipelineProtocol")
        self._pipelines[record.workflow_id] = pipeline
        return pipeline

    def _ensure_worker_attention(
        self, task: TaskDefinition, record: WorkflowRecord
    ) -> None:
        pipeline_status = self._pipeline(task, record).status(record)
        if not isinstance(pipeline_status, PipelineStatus):
            raise WorkerError("pipeline.status 必须返回 PipelineStatus")
        bundle_path = self._inside_instance(
            pipeline_status.review_bundle_path, "review bundle"
        )
        expected_sha = str(pipeline_status.review_bundle_sha256 or "")
        if (
            not bundle_path.is_file()
            or bundle_path.is_symlink()
            or not SHA256.fullmatch(expected_sha)
            or _file_sha256(bundle_path) != expected_sha
        ):
            raise WorkerError("pipeline review bundle 缺失、不是普通文件或哈希不一致")
        value = {
            "schema_version": 1,
            "controller": self.expected_controller,
            "reason": "trajectory_semantic_review",
            "task": {
                "task_id": task.task_id,
                "sample_id": task.sample_id,
                "sequence": task.sequence,
                "repository": task.repository,
            },
            "workflow": {
                "workflow_id": record.workflow_id,
                "status": record.status,
                "revision": record.revision,
            },
            "review_bundle": {
                "path": bundle_path.relative_to(self.instance_root).as_posix(),
                "sha256": expected_sha,
            },
        }
        if self.attention_path.is_file():
            existing = _load_json(self.attention_path)
            stable = {key: value[key] for key in value if key != "created_at"}
            existing_stable = {
                key: existing.get(key) for key in stable
            }
            if existing_stable == stable:
                return
        _atomic_json(self.attention_path, {**value, "created_at": utc_now()})

    def _remove_stale_attention(self) -> None:
        if not self.attention_path.is_file():
            return
        value = _load_json(self.attention_path)
        workflow = value.get("workflow")
        workflow_id = workflow.get("workflow_id") if isinstance(workflow, dict) else None
        if not isinstance(workflow_id, str) or not workflow_id:
            raise WorkerError("实例 attention 缺少 workflow_id")
        record = self.store.get(workflow_id)
        if record.status != "awaiting_controller_review":
            self.attention_path.unlink(missing_ok=True)

    def _inside_instance(self, value: Path | str | None, field: str) -> Path:
        if value is None or str(value).strip() == "":
            raise WorkerError(f"{field} 路径缺失")
        candidate = Path(value)
        if not candidate.is_absolute():
            candidate = self.instance_root / candidate
        resolved = candidate.resolve()
        try:
            resolved.relative_to(self.instance_root)
        except ValueError as exc:
            raise WorkerError(f"{field} 必须位于当前实例目录内") from exc
        return resolved


__all__ = [
    "HandlerFactory",
    "InstanceWorker",
    "LoopResult",
    "PipelineProtocol",
    "PipelineStatus",
    "RuntimeGuard",
    "TickResult",
    "WorkerBusyError",
    "WorkerError",
    "WorkerStatus",
]
