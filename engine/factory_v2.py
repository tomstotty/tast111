#!/usr/bin/env python3
"""Windows 原生 Go 任务工厂控制面。"""

from __future__ import annotations

import argparse
import dataclasses
import datetime as dt
import json
import os
import sys
import uuid
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent
DEFAULT_POLICY = ROOT / "config" / "production-v2.json"


def emit(value: Any) -> None:
    print(json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True))


def slot_dict(value: Any) -> dict[str, Any]:
    return dataclasses.asdict(value)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Go 数据工厂 v2 轻量控制面")
    parser.add_argument("--policy", type=Path, default=DEFAULT_POLICY)
    sub = parser.add_subparsers(dest="group", required=True)

    policy = sub.add_parser("policy")
    policy_sub = policy.add_subparsers(dest="command", required=True)
    policy_sub.add_parser("show")
    policy_sub.add_parser("repeat")

    inventory = sub.add_parser("inventory")
    inventory.add_argument("--root", type=Path, required=True)
    inventory_sub = inventory.add_subparsers(dest="command", required=True)
    initialize = inventory_sub.add_parser("init")
    initialize.add_argument("--capacity", type=int)
    inventory_sub.add_parser("status")
    inventory_sub.add_parser("freeze")
    register = inventory_sub.add_parser("register")
    register.add_argument("--repo", required=True)
    register.add_argument("--base", required=True)
    register.add_argument("--fix", required=True)
    register.add_argument("--parent-count", type=int, default=1)
    register.add_argument("--title", required=True)
    register.add_argument("--task-type", choices=["bugfix", "diagnosis"], required=True)
    register.add_argument("--bug-category", required=True)
    register.add_argument("--evidence", type=Path, required=True)
    import_items = inventory_sub.add_parser("import-jsonl")
    import_items.add_argument("path", type=Path)
    assign = inventory_sub.add_parser("assign")
    assign.add_argument("task_id")
    assign.add_argument("--controller", required=True)
    assign_repo = inventory_sub.add_parser("assign-repo")
    assign_repo.add_argument("--repo", required=True)
    assign_repo.add_argument("--controller", required=True)
    assigned = inventory_sub.add_parser("assigned")
    assigned.add_argument("--controller", required=True)

    instance = sub.add_parser("instance")
    instance.add_argument("--root", type=Path, required=True)
    instance_sub = instance.add_subparsers(dest="command", required=True)
    instance_sub.add_parser("initialize")
    instance_sub.add_parser("mode")
    instance_sub.add_parser("begin-run")
    finish_run = instance_sub.add_parser("finish-run")
    finish_run.add_argument("--summary", type=Path, required=True)
    instance_sub.add_parser("status")
    instance_sub.add_parser("attention")
    instance_sub.add_parser("wake")
    loop = instance_sub.add_parser("worker-loop")
    loop.add_argument("--poll-seconds", type=float, default=300.0)
    instance_sub.add_parser("stop")
    decide = instance_sub.add_parser("decide")
    decide.add_argument("decision", choices=["accept", "reject"])
    decide.add_argument("--review", type=Path, required=True)
    authorize = instance_sub.add_parser("authorize-new-attempt")
    authorize.add_argument("workflow_id")
    authorize.add_argument("--authorization", type=Path, required=True)
    return parser


def import_jsonl(inventory: Any, path: Path) -> dict[str, Any]:
    from production_v2.inventory import InventoryError

    registered: list[dict[str, Any]] = []
    for line_number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        try:
            item = json.loads(line)
        except json.JSONDecodeError as exc:
            raise InventoryError(f"{path}:{line_number} 不是合法 JSON") from exc
        if not isinstance(item, dict):
            raise InventoryError(f"{path}:{line_number} 必须是对象")
        slot = inventory.register_candidate(
            repository=str(item.get("repository") or ""),
            base_commit=str(item.get("base_commit") or ""),
            fix_commit=str(item.get("fix_commit") or ""),
            parent_count=item.get("parent_count"),
            title=str(item.get("title") or ""),
            task_type=str(item.get("task_type") or ""),
            bug_category=str(item.get("bug_category") or ""),
            repeat=item.get("repeat"),
            evidence=item.get("evidence") if isinstance(item.get("evidence"), dict) else {},
        )
        registered.append(slot_dict(slot))
    return {"source": str(path), "registered_count": len(registered), "tasks": registered}


def _atomic_json(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        with temporary.open("x", encoding="utf-8", newline="\n") as handle:
            json.dump(value, handle, ensure_ascii=False, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _runtime_worker(instance_root: Path, *, read_only: bool = False):
    # Runtime imports stay lazy so the offline 1000-task planner can be used
    # without loading the Windows CLI/publication/workbook stack.
    from production_v2.instance import load_instance
    from production_v2.lifecycle import InstanceLifecycle
    from production_v2.pipeline import ProductionPipeline
    from production_v2.worker import InstanceWorker

    config = load_instance(instance_root)
    lifecycle = InstanceLifecycle(
        config.root,
        instance_id=config.instance_id,
        assignment_sha256=config.assignment_sha256,
    )

    def pipeline_factory(task, workflow_dir):
        return ProductionPipeline(config, task, workflow_dir)

    worker = InstanceWorker(
        assignment_path=config.assignment_file,
        expected_controller=config.instance_id,
        expected_assignment_sha256=config.assignment_sha256,
        instance_root=config.root,
        workflow_root=config.paths.state_root / "workflows",
        handler_factory=pipeline_factory,
        runtime_guard=lifecycle.require_running,
        read_only=read_only,
    )
    return config, lifecycle, worker, pipeline_factory


def _tick_value(result: Any) -> dict[str, Any]:
    return dataclasses.asdict(result)


def _validated_run_summary(path: Path) -> dict[str, Any]:
    summary = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(summary, dict):
        raise ValueError("summary 必须是 JSON 对象")
    if not isinstance(summary.get("overview"), str) or not summary["overview"].strip():
        raise ValueError("运行总结必须包含非空 overview")
    if not isinstance(summary.get("observations"), list):
        raise ValueError("运行总结 observations 必须是数组")
    if not isinstance(summary.get("recommended_changes"), list):
        raise ValueError("运行总结 recommended_changes 必须是数组")
    return summary


def _management_workflow_root(instance_root: Path) -> Path:
    value = json.loads((instance_root / "instance.json").read_text(encoding="utf-8"))
    paths = value.get("paths") if isinstance(value, dict) else None
    relative = paths.get("state_root") if isinstance(paths, dict) else None
    if not isinstance(relative, str) or not relative.strip() or Path(relative).is_absolute():
        raise ValueError("paths.state_root 必须是实例内相对目录")
    relative_path = Path(relative)
    if any(part in {"", ".", ".."} for part in relative_path.parts):
        raise ValueError("paths.state_root 越出实例目录")
    return instance_root / relative_path / "workflows"


def _management_active_workflows(
    workflow_root: Path, instance_id: str
) -> list[str]:
    from production_v2.workflow import TERMINAL

    if not workflow_root.exists():
        return []
    if not workflow_root.is_dir() or workflow_root.is_symlink():
        raise ValueError("workflow 状态根不是普通目录")
    active: list[str] = []
    for state_path in sorted(workflow_root.glob("wf-*/state.json")):
        if not state_path.is_file() or state_path.is_symlink():
            raise ValueError(f"workflow 状态不是普通文件: {state_path}")
        state = json.loads(state_path.read_text(encoding="utf-8"))
        if not isinstance(state, dict):
            raise ValueError(f"workflow 状态不是 JSON 对象: {state_path}")
        if state.get("controller") != instance_id:
            raise ValueError(f"workflow 所有权不属于当前实例: {state_path.parent.name}")
        workflow_id = str(state.get("workflow_id") or "")
        if workflow_id != state_path.parent.name:
            raise ValueError(f"workflow 身份不一致: {state_path.parent.name}")
        if state.get("status") not in TERMINAL:
            active.append(workflow_id)
    return active


def _finish_run(args: argparse.Namespace, lifecycle: Any) -> dict[str, Any]:
    from production_v2.worker import _instance_lock
    from production_v2.workflow import WorkflowStore

    summary = _validated_run_summary(args.summary)
    lock_path = lifecycle.root / ".worker.lock"
    with _instance_lock(lock_path):
        integrity = lifecycle.inspect()
        runtime_error: Exception | None = None
        worker = None
        try:
            _, _, worker, _ = _runtime_worker(args.root)
            status = worker.status().as_dict()
        except Exception as exc:
            runtime_error = exc
            workflow_root = _management_workflow_root(lifecycle.root)
            active = _management_active_workflows(
                workflow_root, lifecycle.instance_id
            )
            status = {
                "active_workflow_id": active[0] if len(active) == 1 else None,
                "recovery_mode": True,
                "worker_error": {
                    "error": str(exc),
                    "error_type": type(exc).__name__,
                },
            }
            if len(active) > 1:
                raise ValueError("实例存在多个活动 workflow，不能自动结束运行周期")

        active_workflow_id = status.get("active_workflow_id")
        if active_workflow_id is not None:
            if runtime_error is None and integrity.get("application_integrity") is not False:
                raise ValueError("当前题目尚未到达终态，请先完成 drain")
            evidence = {
                "cycle_id": integrity.get("cycle_id"),
                "expected_application_sha256": integrity.get(
                    "application_sha256"
                ),
                "current_application_sha256": integrity.get(
                    "current_application_sha256"
                ),
                "application_error": integrity.get("application_error"),
                "worker_error": (
                    {
                        "error": str(runtime_error),
                        "error_type": type(runtime_error).__name__,
                    }
                    if runtime_error is not None
                    else None
                ),
            }
            if worker is not None:
                status = worker.seal_active_for_maintenance(
                    reason="运行版本或任务栈异常，当前题已在维护边界封存",
                    evidence=evidence,
                ).as_dict()
            else:
                workflow_root = _management_workflow_root(lifecycle.root)
                WorkflowStore(workflow_root, create=False).seal_for_maintenance(
                    str(active_workflow_id),
                    lifecycle.instance_id,
                    reason="运行版本或任务栈异常，当前题已在维护边界封存",
                    evidence=evidence,
                )
                (lifecycle.root / "attention.json").unlink(missing_ok=True)
                remaining = _management_active_workflows(
                    workflow_root, lifecycle.instance_id
                )
                if remaining:
                    raise ValueError("维护封存后仍存在活动 workflow")
                status["active_workflow_id"] = None
                status["sealed_workflow_id"] = active_workflow_id
        return {
            "ok": True,
            "mode": lifecycle.finish_run(summary, worker_status=status).as_dict(),
            "status": status,
        }


def run_instance(args: argparse.Namespace) -> dict[str, Any]:
    from production_v2.lifecycle import load_instance_lifecycle

    # The management plane only trusts instance.json identity plus lifecycle
    # state.  It remains observable and stoppable even when the task stack is
    # temporarily unavailable.
    management_lifecycle = load_instance_lifecycle(args.root)
    if args.command == "mode":
        return {"ok": True, "mode": management_lifecycle.inspect()}
    if args.command == "status":
        mode = management_lifecycle.inspect()
        try:
            _, _, status_worker, _ = _runtime_worker(args.root, read_only=True)
            status = status_worker.status().as_dict()
        except Exception as exc:
            return {
                "ok": True,
                "mode": mode,
                "status": None,
                "worker_error": {
                    "error": str(exc),
                    "error_type": type(exc).__name__,
                },
            }
        return {
            "ok": True,
            "mode": mode,
            "status": status,
            "worker_error": None,
        }
    if args.command == "stop":
        now = dt.datetime.now(dt.timezone.utc).isoformat(timespec="milliseconds")
        stop_file = management_lifecycle.root / "stop.requested.json"
        _atomic_json(stop_file, {
            "schema_version": 1,
            "instance_id": management_lifecycle.instance_id,
            "requested_at": now,
        })
        _atomic_json(management_lifecycle.root / "wake.requested.json", {
            "schema_version": 1,
            "instance_root": str(management_lifecycle.root),
            "requested_at": now,
            "request_id": uuid.uuid4().hex,
        })
        return {
            "ok": True,
            "drain_requested": True,
            "instance_id": management_lifecycle.instance_id,
        }
    if args.command == "finish-run":
        return _finish_run(args, management_lifecycle)

    from production_v2.assignment import load_assignment
    from production_v2.worker import WorkerBusyError, _instance_lock

    config, lifecycle, worker, pipeline_factory = _runtime_worker(args.root)
    stop_file = config.root / "stop.requested.json"
    if args.command == "initialize":
        return {"ok": True, "mode": lifecycle.initialize().as_dict()}
    if args.command == "attention":
        return {"ok": True, "attention": worker.attention()}
    if args.command == "begin-run":
        with _instance_lock(worker.lock_path):
            drain_value = (
                json.loads(stop_file.read_text(encoding="utf-8"))
                if stop_file.is_file()
                else None
            )
            stop_file.unlink(missing_ok=True)
            try:
                mode = lifecycle.begin_run().as_dict()
            except Exception:
                if isinstance(drain_value, dict):
                    _atomic_json(stop_file, drain_value)
                raise
            return {"ok": True, "mode": mode}
    lifecycle.require_running()
    if args.command == "worker-loop":
        worker.wake_path.unlink(missing_ok=True)
        result = worker.run_loop(args.poll_seconds, stop_file)
        return {"ok": True, "loop": dataclasses.asdict(result)}
    if args.command == "wake":
        if stop_file.is_file():
            status = worker.status()
            if status.active_workflow_id is None:
                return {"ok": True, "drained": True, "status": status.as_dict()}
        try:
            result = worker.tick()
            return {"ok": True, "queued": False, "tick": _tick_value(result)}
        except WorkerBusyError:
            worker.wake()
            return {"ok": True, "queued": True, "status": worker.status().as_dict()}
    if args.command == "authorize-new-attempt":
        if stop_file.is_file():
            raise ValueError("实例正在 drain，不能创建新的 attempt")
        authorization = json.loads(args.authorization.read_text(encoding="utf-8"))
        if not isinstance(authorization, dict) or not authorization:
            raise ValueError("authorization 必须是非空 JSON 对象")
        record = worker.store.controller_authorize_new_attempt(
            args.workflow_id,
            config.instance_id,
            authorization=authorization,
        )
        worker.wake()
        return {"ok": True, "workflow": dataclasses.asdict(record)}

    attention = worker.attention()
    if attention is None:
        raise ValueError("当前实例没有待处理的语义审查单")
    review = json.loads(args.review.read_text(encoding="utf-8"))
    if not isinstance(review, dict) or review.get("decision") != args.decision:
        raise ValueError("review.decision 必须与命令行 accept/reject 一致")
    workflow_id = str(attention["workflow"]["workflow_id"])
    task_id = str(attention["task"]["task_id"])
    assignment = load_assignment(
        config.assignment_file,
        expected_controller=config.instance_id,
        expected_sha256=config.assignment_sha256,
    )
    task = next((item for item in assignment.tasks if item.task_id == task_id), None)
    if task is None:
        raise ValueError("attention 题目不在当前冻结 assignment")
    record = worker.store.get(workflow_id)
    pipeline = pipeline_factory(task, worker.workflow_root / workflow_id)
    validated_review = pipeline.validate_controller_review(record, review)
    decided = worker.store.controller_decide(
        workflow_id,
        config.instance_id,
        accept=args.decision == "accept",
        review=validated_review,
    )
    if stop_file.is_file() and decided.status == "rejected":
        continuation = {
            "queued": False,
            "drained": True,
            "status": worker.status().as_dict(),
        }
        return {
            "ok": True,
            "decision": args.decision,
            "workflow": dataclasses.asdict(decided),
            "continuation": continuation,
        }
    try:
        progressed = worker.tick()
        continuation = {"queued": False, "tick": _tick_value(progressed)}
    except WorkerBusyError:
        worker.wake()
        continuation = {"queued": True, "status": worker.status().as_dict()}
    return {
        "ok": True,
        "decision": args.decision,
        "workflow": dataclasses.asdict(decided),
        "continuation": continuation,
    }


def main() -> int:
    args = build_parser().parse_args()
    try:
        if args.group == "instance":
            emit(run_instance(args))
            return 0
        from production_v2.inventory import TaskInventory
        from production_v2.policy import PolicyError, load_policy

        policy = load_policy(args.policy)
        if args.group == "policy":
            if args.command == "show":
                emit(dataclasses.asdict(policy))
            else:
                emit(policy.repeat_decision().as_dict())
            return 0
        if args.group == "inventory":
            inventory = TaskInventory(args.root)
            if args.command == "init":
                requested_capacity = args.capacity or policy.task_capacity
                if requested_capacity != policy.task_capacity:
                    raise PolicyError(
                        f"正式题库 capacity 必须是 {policy.task_capacity}"
                    )
                emit(inventory.initialize(requested_capacity))
            elif args.command == "status":
                emit(inventory.summary())
            elif args.command == "freeze":
                policy.validate_inventory_freeze(inventory.summary())
                emit(inventory.freeze())
            elif args.command == "register":
                emit(slot_dict(inventory.register_candidate(
                    repository=args.repo,
                    base_commit=args.base, fix_commit=args.fix,
                    parent_count=args.parent_count, title=args.title,
                    task_type=args.task_type, bug_category=args.bug_category,
                    repeat=policy.repeat,
                    evidence=json.loads(args.evidence.read_text(encoding="utf-8")),
                )))
            elif args.command == "import-jsonl":
                emit(import_jsonl(inventory, args.path))
            elif args.command == "assign":
                emit(slot_dict(inventory.assign(args.task_id, args.controller)))
            elif args.command == "assign-repo":
                emit([slot_dict(item) for item in inventory.assign_repository(
                    args.repo, args.controller
                )])
            elif args.command == "assigned":
                emit([slot_dict(item) for item in inventory.assigned_to(args.controller)])
            return 0
        raise ValueError(f"未知命令组: {args.group}")
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        emit({"ok": False, "error": str(exc)})
        return 2
    except Exception as exc:
        # CLI boundary: production modules fail closed with their precise message;
        # never print a traceback that could include prompts, paths or credentials.
        emit({"ok": False, "error": str(exc), "error_type": type(exc).__name__})
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
