"""无数据库、单写者、可恢复的 v2 文件状态机。

每个题目有独立目录；事件和阶段收据使用不可变 JSON 文件，``state.json`` 只是可
重建快照。脚本自动推进到语义审查点，控制器只做一次 accept/reject 判断。
"""

from __future__ import annotations

import datetime as dt
import errno
import hashlib
import json
import os
import re
import shutil
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterator


class WorkflowError(RuntimeError):
    """工作流文件、所有权或迁移不满足约定。"""


# 细碎的 collect/verify/机械检查合并为 checking，降低恢复点和门禁数量。
STAGES: tuple[tuple[str, str], ...] = (
    ("preparing", "script"),
    ("calibrating", "script"),
    ("solver_execute", "solver_cli"),
    ("checking", "script"),
    ("controller_review", "controller"),
    ("publishing", "script"),
    ("exporting", "script"),
    ("cleaning", "script"),
)
STAGE_INDEX = {name: index for index, (name, _owner) in enumerate(STAGES)}
TERMINAL = {"delivered", "rejected", "failed", "technical_failed", "ineligible"}
SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


def utc_now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="milliseconds")


def _safe(value: str, field: str) -> str:
    cleaned = value.strip()
    if not SAFE_ID.fullmatch(cleaned):
        raise WorkflowError(f"{field} 只能包含字母、数字、点、下划线和连字符")
    return cleaned


def _write_json_exclusive(path: Path, value: dict[str, Any]) -> None:
    """完整落盘后再以硬链接原子发布不可变 JSON。

    直接用 ``open("x")`` 写最终路径会在进程崩溃时留下半截文件。临时文件与目标
    位于同一目录；``os.link`` 的创建和“目标已存在”判断都是原子的，而且不会覆
    盖既有收据。
    """

    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        with temporary.open("x", encoding="utf-8", newline="\n") as handle:
            json.dump(value, handle, ensure_ascii=False, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.link(temporary, path)
        except FileExistsError as exc:
            raise WorkflowError(f"不可变收据已存在: {path}") from exc
        _fsync_directory(path.parent)
    finally:
        temporary.unlink(missing_ok=True)


def _write_json_atomic(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        with temporary.open("x", encoding="utf-8", newline="\n") as handle:
            json.dump(value, handle, ensure_ascii=False, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        _fsync_directory(path.parent)
    finally:
        temporary.unlink(missing_ok=True)


def _fsync_directory(directory: Path) -> None:
    """尽力持久化目录项；Windows 不提供可移植的目录 fsync。"""

    if os.name == "nt":
        return
    descriptor: int | None = None
    try:
        descriptor = os.open(directory, os.O_RDONLY)
        os.fsync(descriptor)
    except OSError:
        # JSON 文件本身已经 fsync；部分文件系统不允许打开或 fsync 目录。
        pass
    finally:
        if descriptor is not None:
            os.close(descriptor)


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _load_json(path: Path) -> dict[str, Any]:
    if not path.is_file() or path.is_symlink():
        raise WorkflowError(f"缺少普通 JSON 文件: {path}")
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise WorkflowError(f"无法读取 {path}: {exc}") from exc
    if not isinstance(value, dict):
        raise WorkflowError(f"JSON 顶层必须是对象: {path}")
    return value


@contextmanager
def _task_lock(path: Path) -> Iterator[None]:
    """持有式单题短锁；冲突立即失败，进程退出后由内核自动释放。"""

    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    locked = False
    try:
        # Windows 的 msvcrt 区域锁要求目标区至少有一个字节。
        if os.fstat(descriptor).st_size == 0:
            os.write(descriptor, b"\0")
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
            if exc.errno in {errno.EACCES, errno.EAGAIN, errno.EDEADLK}:
                raise WorkflowError(
                    f"题目正由其唯一控制进程更新: {path.parent.name}"
                ) from exc
            raise
        os.ftruncate(descriptor, 0)
        os.lseek(descriptor, 0, os.SEEK_SET)
        os.write(
            descriptor,
            json.dumps({"pid": os.getpid(), "created_at": utc_now()}).encode("utf-8"),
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


@dataclass(frozen=True)
class WorkflowRecord:
    workflow_id: str
    task_id: str
    controller: str
    status: str
    current_stage: str | None
    cli_invocations: int
    revision: int
    next_action: str


StageHandler = Callable[[WorkflowRecord, str], dict[str, Any]]


class WorkflowStore:
    """每题独立目录的文件工作流。

    目录结构：``state.json``、``events/*.json``、``stages/*.json``、永久的
    ``cli-invocation-claim.json``。没有数据库、租约、心跳或中央调度器。
    """

    def __init__(self, root: Path | str, *, create: bool = True):
        self.root = Path(root)
        if create:
            self.root.mkdir(parents=True, exist_ok=True)

    def create(self, task_id: str, controller: str) -> WorkflowRecord:
        task = _safe(task_id, "task_id")
        owner = _safe(controller, "controller")
        workflow_id = f"wf-{task}"
        directory = self._directory(workflow_id)
        if directory.exists():
            raise WorkflowError(f"工作流已存在: {workflow_id}")
        self._publish_attempt_directory(
            directory=directory,
            workflow_id=workflow_id,
            root_workflow_id=workflow_id,
            attempt=1,
            task_id=task,
            controller=owner,
            retry_binding=None,
        )
        return self.get(workflow_id)

    def get(self, workflow_id: str) -> WorkflowRecord:
        directory = self._directory(_safe(workflow_id, "workflow_id"))
        return self._record(self._state(directory))

    def reconcile(self, workflow_id: str, controller: str) -> WorkflowRecord:
        """按不可变收据修复崩溃后可能滞后的 ``state.json``。

        脚本阶段没有终态收据时可以重新执行，因为这些阶段的处理器必须幂等；CLI
        一旦出现 claim/started 而没有终态收据，结果就是未知，原 attempt 永久进入
        ``technical_failed``，绝不在同一目录再次发送。
        """

        identity = _safe(workflow_id, "workflow_id")
        owner = _safe(controller, "controller")
        directory = self._directory(identity)
        consume_attention = False
        with _task_lock(directory / ".lock"):
            state = self._owned(directory, owner)
            changed = False
            review_path = directory / "stages" / "04-controller_review.completed.json"

            if review_path.is_file():
                receipt = _load_json(review_path)
                if receipt.get("stage") != "controller_review":
                    raise WorkflowError("控制器审查收据阶段不合法")
                if state["status"] in {"awaiting_controller_review", "running"} and (
                    state["current_stage"] == "controller_review"
                ):
                    self._apply_review_receipt(directory, state, receipt)
                    changed = True
                consume_attention = (directory / "attention.json").is_file()
            elif state["status"] not in TERMINAL and (
                state["current_stage"] == "controller_review"
            ):
                self._ensure_attention(directory, state, owner)
                if (
                    state["status"] != "awaiting_controller_review"
                    or state["next_action"] != "controller_review"
                ):
                    state.update({
                        "status": "awaiting_controller_review",
                        "next_action": "controller_review",
                    })
                    self._append_event(
                        directory,
                        state,
                        "controller_wakeup_reconciled",
                        {"stage": "controller_review"},
                    )
                    changed = True
            elif state["status"] not in TERMINAL:
                stage = state.get("current_stage")
                if stage not in STAGE_INDEX:
                    raise WorkflowError("工作流缺少合法 current_stage")
                index = STAGE_INDEX[stage]
                stage_owner = STAGES[index][1]
                prefix = f"{index:02d}-{stage}"
                started_path = directory / "stages" / f"{prefix}.started.json"
                completed_path = directory / "stages" / f"{prefix}.completed.json"
                failed_path = directory / "stages" / f"{prefix}.failed.json"
                present = [
                    path for path in (completed_path, failed_path) if path.is_file()
                ]
                if len(present) > 1:
                    raise WorkflowError(f"阶段同时存在完成和失败收据: {stage}")
                if completed_path.is_file():
                    if not started_path.is_file():
                        raise WorkflowError(f"阶段完成收据缺少开始收据: {stage}")
                    receipt = _load_json(completed_path)
                    self._validate_stage_receipt(receipt, stage, "completed")
                    if stage_owner == "solver_cli":
                        self._validate_cli_claim(directory, state, stage)
                    self._move_after_completed_stage(state, index)
                    self._append_event(
                        directory,
                        state,
                        "stage_completion_reconciled",
                        {"stage": stage},
                    )
                    changed = True
                elif failed_path.is_file():
                    if not started_path.is_file():
                        raise WorkflowError(f"阶段失败收据缺少开始收据: {stage}")
                    receipt = _load_json(failed_path)
                    self._validate_stage_receipt(receipt, stage, "failed")
                    self._move_after_failed_stage(
                        state,
                        stage,
                        stage_owner,
                        str(receipt.get("error") or "阶段失败"),
                    )
                    self._append_event(
                        directory,
                        state,
                        "stage_failure_reconciled",
                        {"stage": stage, "error": state["error"]},
                    )
                    changed = True
                elif stage_owner == "solver_cli" and (
                    started_path.is_file()
                    or (directory / "cli-invocation-claim.json").is_file()
                    or state.get("cli_invocations", 0) != 0
                    or state.get("next_action") == "stage_running"
                ):
                    error = "CLI 调用已领取或开始，但崩溃后没有可信终态收据；结果未知"
                    if (directory / "cli-invocation-claim.json").is_file():
                        self._validate_cli_claim(directory, state, stage)
                    if not failed_path.exists():
                        _write_json_exclusive(failed_path, {
                            "schema_version": 1,
                            "stage": stage,
                            "owner": stage_owner,
                            "status": "failed",
                            "finished_at": utc_now(),
                            "error": error,
                            "failure_kind": "unknown_after_crash",
                        })
                    state["cli_invocations"] = max(
                        1, int(state.get("cli_invocations", 0))
                    )
                    self._move_after_failed_stage(
                        state, stage, stage_owner, error
                    )
                    self._append_event(
                        directory,
                        state,
                        "cli_unknown_after_crash",
                        {"stage": stage, "error": error},
                    )
                    changed = True
                elif stage_owner == "script":
                    desired_status = "running" if started_path.is_file() else state["status"]
                    if (
                        state["next_action"] != "run_script"
                        or state["status"] != desired_status
                    ):
                        state.update({
                            "status": desired_status,
                            "next_action": "run_script",
                            "error": None,
                        })
                        self._append_event(
                            directory,
                            state,
                            "script_stage_recovery_ready",
                            {"stage": stage, "started_receipt": started_path.is_file()},
                        )
                        changed = True

            if changed:
                self._save_state(directory, state)
            if consume_attention:
                self._consume_attention(directory, review_path)
        return self.get(identity)

    def authorize_new_attempt(
        self,
        workflow_id: str,
        controller: str,
        *,
        authorization: dict[str, Any],
    ) -> WorkflowRecord:
        """由控制器显式授权一个绑定旧技术失败的新 attempt。"""

        if not isinstance(authorization, dict) or not authorization:
            raise WorkflowError("新 attempt 必须附带非空控制器授权")
        identity = _safe(workflow_id, "workflow_id")
        owner = _safe(controller, "controller")
        self.reconcile(identity, owner)
        previous_directory = self._directory(identity)
        with _task_lock(previous_directory / ".lock"):
            previous = self._owned(previous_directory, owner)
            if previous["status"] != "technical_failed":
                raise WorkflowError("只有 technical_failed 工作流可以授权新 attempt")
            stage = previous.get("current_stage")
            if stage != "solver_execute":
                raise WorkflowError("技术失败未绑定 solver_execute 阶段")
            # A deployed release may reorder stages after the failed attempt was
            # sealed.  The immutable receipt keeps the index used by that
            # attempt, so resolve it from the frozen state instead of deriving
            # a new index from the current release.
            index = previous.get("stage_index")
            if isinstance(index, bool) or not isinstance(index, int) or not 0 <= index < 100:
                raise WorkflowError("技术失败工作流缺少有效的历史阶段序号")
            failure_path = (
                previous_directory
                / "stages"
                / f"{index:02d}-{stage}.failed.json"
            )
            failure = _load_json(failure_path)
            self._validate_stage_receipt(failure, stage, "failed")
            failure_sha = _sha256_file(failure_path)
            root_workflow_id = str(
                previous.get("root_workflow_id") or previous["workflow_id"]
            )
            attempt = int(previous.get("attempt", 1)) + 1
            next_workflow_id = f"{root_workflow_id}-attempt-{attempt:03d}"
            authorization_path = previous_directory / "retry-authorization.json"
            authorization_value = {
                "schema_version": 1,
                "previous_workflow_id": identity,
                "previous_attempt": int(previous.get("attempt", 1)),
                "previous_failure_receipt": failure_path.relative_to(
                    previous_directory
                ).as_posix(),
                "previous_failure_sha256": failure_sha,
                "new_workflow_id": next_workflow_id,
                "new_attempt": attempt,
                "controller": owner,
                "authorized_at": utc_now(),
                "authorization": authorization,
            }
            if authorization_path.is_file():
                existing = _load_json(authorization_path)
                stable_keys = {
                    key: authorization_value[key]
                    for key in (
                        "previous_workflow_id",
                        "previous_failure_sha256",
                        "new_workflow_id",
                        "controller",
                        "authorization",
                    )
                }
                if any(existing.get(key) != value for key, value in stable_keys.items()):
                    raise WorkflowError("既有新 attempt 授权与本次请求不一致")
                authorization_value = existing
            else:
                _write_json_exclusive(authorization_path, authorization_value)
            authorization_sha = _sha256_file(authorization_path)
            next_directory = self._directory(next_workflow_id)
            retry_binding = {
                "previous_workflow_id": identity,
                "previous_failure_sha256": failure_sha,
                "authorization_sha256": authorization_sha,
            }
            if next_directory.exists():
                next_state = self._state(next_directory)
                if next_state.get("retry_binding") != retry_binding:
                    raise WorkflowError("新 attempt 目录与授权收据绑定不一致")
            else:
                self._publish_attempt_directory(
                    directory=next_directory,
                    workflow_id=next_workflow_id,
                    root_workflow_id=root_workflow_id,
                    attempt=attempt,
                    task_id=str(previous["task_id"]),
                    controller=owner,
                    retry_binding=retry_binding,
                )
            if previous.get("authorized_retry_workflow_id") != next_workflow_id:
                previous["authorized_retry_workflow_id"] = next_workflow_id
                previous["next_action"] = "none"
                self._append_event(
                    previous_directory,
                    previous,
                    "new_attempt_authorized",
                    {
                        "new_workflow_id": next_workflow_id,
                        "authorization_sha256": authorization_sha,
                        "previous_failure_sha256": failure_sha,
                    },
                )
                self._save_state(previous_directory, previous)
        return self.get(next_workflow_id)

    # 语义更明确的别名，便于控制器调用；两者执行完全相同的收据协议。
    controller_authorize_new_attempt = authorize_new_attempt

    def seal_for_maintenance(
        self,
        workflow_id: str,
        controller: str,
        *,
        reason: str,
        evidence: dict[str, Any],
    ) -> WorkflowRecord:
        """在运行版本漂移后封存活动题目，不再执行任何业务阶段。"""

        identity = _safe(workflow_id, "workflow_id")
        owner = _safe(controller, "controller")
        if not isinstance(reason, str) or not reason.strip():
            raise WorkflowError("维护封存必须说明原因")
        if not isinstance(evidence, dict) or not evidence:
            raise WorkflowError("维护封存必须绑定版本漂移证据")
        directory = self._directory(identity)
        receipt_path = directory / "maintenance-seal.json"
        with _task_lock(directory / ".lock"):
            state = self._owned(directory, owner)
            receipt = {
                "schema_version": 1,
                "kind": "maintenance_seal",
                "workflow_id": identity,
                "task_id": state["task_id"],
                "controller": owner,
                "previous_status": state["status"],
                "current_stage": state.get("current_stage"),
                "previous_revision": state["revision"],
                "reason": reason.strip(),
                "evidence": evidence,
                "sealed_at": utc_now(),
            }
            if receipt_path.is_file():
                existing = _load_json(receipt_path)
                for key in (
                    "schema_version",
                    "kind",
                    "workflow_id",
                    "task_id",
                    "controller",
                    "reason",
                    "evidence",
                ):
                    if existing.get(key) != receipt.get(key):
                        raise WorkflowError("既有维护封存收据与本次请求不一致")
            else:
                if state["status"] in TERMINAL:
                    raise WorkflowError("终态工作流不能补写维护封存")
                _write_json_exclusive(receipt_path, receipt)
            if state["status"] == "failed":
                return self._record(state)
            if state["status"] in TERMINAL:
                raise WorkflowError("维护封存收据与工作流终态不一致")
            state.update({
                "status": "failed",
                "next_action": "none",
                "error": reason.strip(),
            })
            self._append_event(
                directory,
                state,
                "sealed_for_maintenance",
                {
                    "current_stage": state.get("current_stage"),
                    "maintenance_seal_sha256": _sha256_file(receipt_path),
                },
            )
            self._save_state(directory, state)
        return self.get(identity)

    def events(self, workflow_id: str) -> list[dict[str, Any]]:
        directory = self._directory(_safe(workflow_id, "workflow_id"))
        return [_load_json(path) for path in sorted((directory / "events").glob("*.json"))]

    def advance(
        self,
        workflow_id: str,
        controller: str,
        handler: StageHandler,
        *,
        max_stages: int = 16,
        stage_guard: Callable[[], Any] | None = None,
    ) -> WorkflowRecord:
        owner = _safe(controller, "controller")
        if max_stages < 1:
            raise WorkflowError("max_stages 必须为正整数")
        for _ in range(max_stages):
            record = self.reconcile(workflow_id, owner)
            if record.controller != owner:
                raise WorkflowError("当前控制会话不拥有该工作流")
            if record.status in TERMINAL or record.status == "awaiting_controller_review":
                return record
            stage = record.current_stage
            if stage is None or stage not in STAGE_INDEX:
                raise WorkflowError("工作流缺少合法 current_stage")
            stage_owner = STAGES[STAGE_INDEX[stage]][1]
            if stage_owner == "controller":
                self._request_review(workflow_id, owner)
                return self.get(workflow_id)
            if stage_guard is not None:
                stage_guard()
            self._run_stage(workflow_id, owner, stage, stage_owner, handler)
            if stage_guard is not None:
                stage_guard()
        raise WorkflowError("单次推进达到 max_stages 上限；请检查阶段处理器")

    def controller_decide(
        self,
        workflow_id: str,
        controller: str,
        *,
        accept: bool,
        review: dict[str, Any],
    ) -> WorkflowRecord:
        if not isinstance(review, dict) or not review:
            raise WorkflowError("控制器决定必须附带非空语义审查")
        owner = _safe(controller, "controller")
        identity = _safe(workflow_id, "workflow_id")
        self.reconcile(identity, owner)
        directory = self._directory(identity)
        with _task_lock(directory / ".lock"):
            state = self._owned(directory, owner)
            if (
                state["status"] != "awaiting_controller_review"
                or state["current_stage"] != "controller_review"
            ):
                raise WorkflowError("工作流当前不在控制器审查点")
            result_path = directory / "stages" / "04-controller_review.completed.json"
            _write_json_exclusive(result_path, {
                "schema_version": 1,
                "stage": "controller_review",
                "owner": "controller",
                "status": "completed",
                "finished_at": utc_now(),
                "decision": "accept" if accept else "reject",
                "result": review,
            })
            receipt = _load_json(result_path)
            self._apply_review_receipt(directory, state, receipt)
            self._save_state(directory, state)
            self._consume_attention(directory, result_path)
        return self.get(workflow_id)

    def _request_review(self, workflow_id: str, controller: str) -> None:
        directory = self._directory(workflow_id)
        with _task_lock(directory / ".lock"):
            state = self._owned(directory, controller)
            if state["current_stage"] != "controller_review":
                raise WorkflowError("当前阶段不是 controller_review")
            state.update({
                "status": "awaiting_controller_review",
                "next_action": "controller_review",
            })
            self._ensure_attention(directory, state, controller)
            self._append_event(
                directory, state, "controller_wakeup", {"stage": "controller_review"}
            )
            self._save_state(directory, state)

    def _run_stage(
        self,
        workflow_id: str,
        controller: str,
        stage: str,
        owner: str,
        handler: StageHandler,
    ) -> None:
        directory = self._directory(workflow_id)
        index = STAGE_INDEX[stage]
        prefix = f"{index:02d}-{stage}"
        started_path = directory / "stages" / f"{prefix}.started.json"
        completed_path = directory / "stages" / f"{prefix}.completed.json"
        failed_path = directory / "stages" / f"{prefix}.failed.json"
        with _task_lock(directory / ".lock"):
            state = self._owned(directory, controller)
            if state["current_stage"] != stage or state["status"] in TERMINAL:
                raise WorkflowError("阶段在领取执行权前已变化")
            if completed_path.exists() or failed_path.exists():
                raise WorkflowError("阶段已有终态收据；请先 reconcile")
            recovering_script = owner == "script" and started_path.is_file()
            if started_path.exists() and not recovering_script:
                raise WorkflowError("非幂等阶段已有开始收据；禁止隐式重试")
            if owner == "solver_cli":
                if state["cli_invocations"] != 0:
                    raise WorkflowError("CLI 调用权已经消费")
                _write_json_exclusive(directory / "cli-invocation-claim.json", {
                    "schema_version": 1,
                    "workflow_id": workflow_id,
                    "task_id": state["task_id"],
                    "controller": controller,
                    "stage": stage,
                    "claimed_at": utc_now(),
                })
                state["cli_invocations"] = 1
            if not recovering_script:
                _write_json_exclusive(started_path, {
                    "schema_version": 1,
                    "stage": stage,
                    "owner": owner,
                    "status": "running",
                    "started_at": utc_now(),
                })
            state.update({"status": "running", "next_action": "stage_running"})
            self._append_event(
                directory,
                state,
                "script_stage_restarted" if recovering_script else "stage_started",
                {"stage": stage},
            )
            self._save_state(directory, state)
        record = self.get(workflow_id)
        try:
            result = handler(record, stage)
            if not isinstance(result, dict):
                raise WorkflowError("阶段处理器必须返回字典证据")
        except Exception as exc:
            with _task_lock(directory / ".lock"):
                state = self._owned(directory, controller)
                _write_json_exclusive(failed_path, {
                    "schema_version": 1,
                    "stage": stage,
                    "owner": owner,
                    "status": "failed",
                    "finished_at": utc_now(),
                    "error": str(exc),
                })
                technical = owner == "solver_cli"
                self._move_after_failed_stage(state, stage, owner, str(exc))
                self._append_event(
                    directory,
                    state,
                    "technical_failure" if technical else "stage_failed",
                    {"stage": stage, "error": str(exc)},
                )
                self._save_state(directory, state)
            raise
        with _task_lock(directory / ".lock"):
            state = self._owned(directory, controller)
            _write_json_exclusive(completed_path, {
                "schema_version": 1,
                "stage": stage,
                "owner": owner,
                "status": "completed",
                "finished_at": utc_now(),
                "result": result,
            })
            self._move_after_completed_stage(state, index)
            if state["status"] == "delivered":
                self._append_event(directory, state, "delivered", {"stage": stage})
            else:
                self._append_event(directory, state, "stage_completed", {"stage": stage})
            self._save_state(directory, state)

    @staticmethod
    def _validate_stage_receipt(
        receipt: dict[str, Any], stage: str, status: str
    ) -> None:
        if (
            receipt.get("schema_version") != 1
            or receipt.get("stage") != stage
            or receipt.get("status") != status
        ):
            raise WorkflowError(f"阶段收据内容不合法: {stage}/{status}")

    @staticmethod
    def _move_after_completed_stage(state: dict[str, Any], index: int) -> None:
        next_index = index + 1
        state["error"] = None
        if next_index >= len(STAGES):
            state.update({
                "status": "delivered",
                "current_stage": None,
                "stage_index": next_index,
                "next_action": "none",
            })
            return
        next_stage = STAGES[next_index][0]
        state.update({
            "status": "running",
            "current_stage": next_stage,
            "stage_index": next_index,
            "next_action": (
                "controller_review" if next_stage == "controller_review" else "run_script"
            ),
        })

    @staticmethod
    def _move_after_failed_stage(
        state: dict[str, Any], stage: str, owner: str, error: str
    ) -> None:
        technical = owner == "solver_cli"
        state.update({
            "status": "technical_failed" if technical else "failed",
            "current_stage": stage,
            "stage_index": STAGE_INDEX[stage],
            "next_action": "authorize_new_attempt" if technical else "inspect_failure",
            "error": error,
        })

    @staticmethod
    def _validate_cli_claim(
        directory: Path, state: dict[str, Any], stage: str
    ) -> None:
        claim = _load_json(directory / "cli-invocation-claim.json")
        if (
            claim.get("schema_version") != 1
            or claim.get("workflow_id") != state["workflow_id"]
            or claim.get("task_id") != state["task_id"]
            or claim.get("controller") != state["controller"]
            or claim.get("stage") != stage
        ):
            raise WorkflowError("CLI 调用权收据与工作流不一致")
        state["cli_invocations"] = 1

    def _ensure_attention(
        self, directory: Path, state: dict[str, Any], controller: str
    ) -> None:
        path = directory / "attention.json"
        expected = {
            "schema_version": 1,
            "workflow_id": state["workflow_id"],
            "task_id": state["task_id"],
            "controller": controller,
            "reason": "trajectory_semantic_review",
        }
        if path.is_file():
            existing = _load_json(path)
            if any(existing.get(key) != value for key, value in expected.items()):
                raise WorkflowError("attention 与当前控制器审查点不一致")
            return
        _write_json_exclusive(path, {**expected, "created_at": utc_now()})

    def _consume_attention(self, directory: Path, decision_path: Path) -> None:
        active = directory / "attention.json"
        if not active.is_file():
            return
        consumed = directory / "attention.consumed.json"
        value = {
            "schema_version": 1,
            "workflow_id": _load_json(active).get("workflow_id"),
            "attention_sha256": _sha256_file(active),
            "decision_receipt": decision_path.relative_to(directory).as_posix(),
            "decision_sha256": _sha256_file(decision_path),
            "consumed_at": utc_now(),
        }
        if consumed.is_file():
            existing = _load_json(consumed)
            for key in (
                "workflow_id",
                "attention_sha256",
                "decision_receipt",
                "decision_sha256",
            ):
                if existing.get(key) != value[key]:
                    raise WorkflowError("attention 消费收据与审查决定不一致")
        else:
            _write_json_exclusive(consumed, value)
        # 决定及消费收据均已持久化后，才移除活动通知。
        active.unlink()
        _fsync_directory(directory)

    def _apply_review_receipt(
        self,
        directory: Path,
        state: dict[str, Any],
        receipt: dict[str, Any],
    ) -> None:
        if (
            receipt.get("schema_version") != 1
            or receipt.get("stage") != "controller_review"
            or receipt.get("status") != "completed"
            or receipt.get("decision") not in {"accept", "reject"}
            or not isinstance(receipt.get("result"), dict)
        ):
            raise WorkflowError("控制器审查决定收据不合法")
        review = receipt["result"]
        if receipt["decision"] == "reject":
            state.update({
                "status": "rejected",
                "current_stage": None,
                "next_action": "none",
            })
            self._append_event(directory, state, "rejected", review)
            return
        next_index = STAGE_INDEX["controller_review"] + 1
        state.update({
            "status": "running",
            "stage_index": next_index,
            "current_stage": STAGES[next_index][0],
            "next_action": "run_script",
            "error": None,
        })
        self._append_event(directory, state, "controller_accepted", review)

    def _publish_attempt_directory(
        self,
        *,
        directory: Path,
        workflow_id: str,
        root_workflow_id: str,
        attempt: int,
        task_id: str,
        controller: str,
        retry_binding: dict[str, str] | None,
    ) -> None:
        temporary = self.root / f".{workflow_id}.{uuid.uuid4().hex}.tmp"
        try:
            temporary.mkdir(parents=False, exist_ok=False)
            (temporary / "events").mkdir()
            (temporary / "stages").mkdir()
            now = utc_now()
            state: dict[str, Any] = {
                "schema_version": 1,
                "workflow_id": workflow_id,
                "root_workflow_id": root_workflow_id,
                "attempt": attempt,
                "task_id": task_id,
                "controller": controller,
                "status": "ready",
                "current_stage": STAGES[0][0],
                "stage_index": 0,
                "cli_invocations": 0,
                "revision": 1,
                "next_action": "run_script",
                "created_at": now,
                "updated_at": now,
                "error": None,
            }
            if retry_binding is not None:
                state["retry_binding"] = retry_binding
            _write_json_exclusive(temporary / "state.json", state)
            if retry_binding is None:
                self._append_event(
                    temporary, state, "created", {"task_id": task_id}
                )
            else:
                self._append_event(
                    temporary,
                    state,
                    "attempt_created",
                    {"attempt": attempt, "retry_binding": retry_binding},
                )
            if directory.exists():
                raise WorkflowError(f"新 attempt 目录已存在: {workflow_id}")
            try:
                os.rename(temporary, directory)
            except OSError as exc:
                if directory.exists():
                    raise WorkflowError(f"工作流已存在: {workflow_id}") from exc
                raise
            _fsync_directory(self.root)
        finally:
            if temporary.exists():
                shutil.rmtree(temporary)

    def _directory(self, workflow_id: str) -> Path:
        return self.root / workflow_id

    def _state(self, directory: Path) -> dict[str, Any]:
        value = _load_json(directory / "state.json")
        required = {
            "workflow_id", "task_id", "controller", "status", "current_stage",
            "cli_invocations", "revision", "next_action",
        }
        if value.get("schema_version") != 1 or not required <= set(value):
            raise WorkflowError("state.json 结构不合法")
        return value

    def _owned(self, directory: Path, controller: str) -> dict[str, Any]:
        state = self._state(directory)
        if state["controller"] != controller:
            raise WorkflowError("当前控制会话不拥有该工作流")
        return state

    def _save_state(self, directory: Path, state: dict[str, Any]) -> None:
        state["revision"] += 1
        state["updated_at"] = utc_now()
        _write_json_atomic(directory / "state.json", state)

    def _append_event(
        self,
        directory: Path,
        state: dict[str, Any],
        event: str,
        payload: dict[str, Any],
    ) -> None:
        events = directory / "events"
        sequence = len(list(events.glob("*.json"))) + 1
        _write_json_exclusive(events / f"{sequence:06d}-{event}.json", {
            "schema_version": 1,
            "sequence": sequence,
            "workflow_id": state["workflow_id"],
            "task_id": state["task_id"],
            "event": event,
            "payload": payload,
            "created_at": utc_now(),
        })

    @staticmethod
    def _record(state: dict[str, Any]) -> WorkflowRecord:
        return WorkflowRecord(
            workflow_id=state["workflow_id"],
            task_id=state["task_id"],
            controller=state["controller"],
            status=state["status"],
            current_stage=state["current_stage"],
            cli_invocations=state["cli_invocations"],
            revision=state["revision"],
            next_action=state["next_action"],
        )
