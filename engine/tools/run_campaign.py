#!/usr/bin/env python3
"""持久化批次运行器：每个样本只允许一次 Task Agent 调用。"""

from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import hashlib
import json
import sys
import time
from pathlib import Path
from typing import Any, TextIO

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import factory  # noqa: E402


ROOT = Path(__file__).resolve().parents[1]
CAMPAIGNS = ROOT / "campaigns"


class Tee:
    def __init__(self, console: TextIO, log: TextIO):
        self.console = console
        self.log = log

    def write(self, value: str) -> int:
        self.console.write(value)
        self.console.flush()
        self.log.write(value)
        self.log.flush()
        return len(value)

    def flush(self) -> None:
        self.console.flush()
        self.log.flush()


def campaign_id() -> str:
    stamp = dt.datetime.now().strftime("%Y%m%dT%H%M%S")
    suffix = hashlib.sha1(str(time.time_ns()).encode("ascii")).hexdigest()[:8]
    return f"{stamp}-{suffix}"


def configure_console() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            reconfigure(encoding="utf-8", errors="replace")


def entry_workflow_state(entry: dict[str, Any]) -> str:
    value = entry.get("workflow_state") or str(entry.get("status") or "pending").replace("-", "_")
    if value not in factory.WORKFLOW_STATES:
        raise factory.FactoryError(f"批次条目缺少合法 workflow_state: {value}")
    return str(value)


def campaign_progress(entries: list[dict[str, Any]]) -> dict[str, Any]:
    groups = {
        workflow_state: [
            entry["sample_id"] for entry in entries
            if entry_workflow_state(entry) == workflow_state
        ]
        for workflow_state in (
            "awaiting_controller_review",
            "awaiting_publication",
            "awaiting_export",
            "accepted",
            "rejected",
        )
    }
    nonterminal = [
        entry["sample_id"] for entry in entries
        if entry_workflow_state(entry) not in factory.WORKFLOW_TERMINAL_STATES
    ]
    if groups["awaiting_controller_review"]:
        status = "awaiting_controller_review"
    elif groups["awaiting_publication"]:
        status = "awaiting_publication"
    elif groups["awaiting_export"]:
        status = "awaiting_export"
    elif nonterminal:
        status = "running"
    else:
        status = "completed"
    return {
        **groups,
        "nonterminal": nonterminal,
        "status": status,
        "workflow_complete": not nonterminal,
    }


def load_campaign(path: Path) -> tuple[Path, dict[str, Any]]:
    resolved = path.resolve()
    return resolved, factory.load_json(resolved)


def new_campaign(manifests: list[Path]) -> tuple[Path, dict[str, Any]]:
    if len(manifests) < 2:
        raise factory.FactoryError("批次运行至少需要两个 manifest")
    entries: list[dict[str, Any]] = []
    for raw in manifests:
        path = raw.resolve()
        data = factory.load_json(path)
        factory.require_valid(data)
        factory.require_automated_source_policy(data)
        entries.append({
            "sample_id": data["sample_id"],
            "manifest": str(path),
            "manifest_sha256": factory.manifest_fingerprint(data),
            "status": "pending",
            "workflow_state": "pending",
            "attempts": [],
        })
    identifier = campaign_id()
    state_path = CAMPAIGNS / identifier / "campaign.json"
    state = {
        "schema_version": 3,
        "campaign_id": identifier,
        "started_at": factory.utc_now(),
        "updated_at": factory.utc_now(),
        "finished_at": None,
        "status": "running",
        "current_sample": None,
        "entries": entries,
    }
    factory.write_json(state_path, state)
    return state_path, state


def write_delivery_indexes(state_path: Path, state: dict[str, Any]) -> dict[str, Any]:
    """只生成内部验收索引；该目录绝不是公开源码提交源。"""
    root = state_path.parent / "internal-delivery-indexes"
    items: list[dict[str, Any]] = []
    for entry in state.get("entries", []):
        if entry_workflow_state(entry) != "accepted":
            continue
        evidence_path = Path(str(entry.get("evidence_index") or ""))
        items.append({
            "sample_id": entry["sample_id"],
            "manifest": entry["manifest"],
            "export": str(evidence_path.parent / "export.json"),
            "evidence_index": str(evidence_path),
            "timing_report": entry.get("timing_report"),
            "workflow_terminal": True,
            "eligible_for_final_dataset": True,
        })
    output = root / "confirmed.json"
    factory.write_json(output, {
        "schema_version": 2,
        "campaign_id": state["campaign_id"],
        "generated_at": factory.utc_now(),
        "bucket": "confirmed",
        "eligible_for_final_dataset": True,
        "count": len(items),
        "samples": items,
    })
    return {"confirmed": {"path": str(output), "count": len(items)}}


def _timing_reports(entry: dict[str, Any]) -> list[dict[str, Any]]:
    paths: list[Path] = []
    direct = entry.get("timing_report")
    if direct and Path(str(direct)).is_file():
        paths.append(Path(str(direct)))
    for attempt in entry.get("attempts", []):
        value = attempt.get("timing_report")
        path = Path(str(value)) if value else None
        if path and path.is_file() and path not in paths:
            paths.append(path)
    return [factory.load_json(path) for path in paths]


def summarize_campaign(state_path: Path, state: dict[str, Any]) -> dict[str, Any]:
    samples: list[dict[str, Any]] = []
    aggregate_stages: dict[str, float] = {}
    for entry in state["entries"]:
        reports = _timing_reports(entry)
        stages: dict[str, float] = {}
        for report in reports:
            for name, seconds in report.get("pipeline_stage_seconds", {}).items():
                stages[name] = stages.get(name, 0.0) + float(seconds)
                aggregate_stages[name] = aggregate_stages.get(name, 0.0) + float(seconds)
        samples.append({
            "sample_id": entry["sample_id"],
            "status": entry_workflow_state(entry),
            "workflow_state": entry_workflow_state(entry),
            "elapsed_wall_seconds": round(
                sum(float(report.get("elapsed_wall_seconds") or 0) for report in reports), 3
            ),
            "active_stage_seconds": round(
                sum(float(report.get("active_stage_seconds") or 0) for report in reports), 3
            ),
            "pipeline_stage_seconds": {name: round(value, 3) for name, value in stages.items()},
            "task_agent_launch_count": 1 if factory.task_agent_launch(entry["sample_id"]) else 0,
        })
    started = dt.datetime.fromisoformat(state["started_at"])
    finished = dt.datetime.fromisoformat(state.get("finished_at") or factory.utc_now())
    comparison = {
        "campaign_id": state["campaign_id"],
        "generated_at": factory.utc_now(),
        "sample_count": len(samples),
        "campaign_elapsed_wall_seconds": round(max(0.0, (finished - started).total_seconds()), 3),
        "total_elapsed_wall_seconds": round(sum(item["elapsed_wall_seconds"] for item in samples), 3),
        "total_active_stage_seconds": round(sum(item["active_stage_seconds"] for item in samples), 3),
        "aggregate_pipeline_stage_seconds": {
            name: round(value, 3) for name, value in aggregate_stages.items()
        },
        "samples": samples,
    }
    factory.write_json(state_path.parent / "timing-comparison.json", comparison)

    stage_order = (
        "manifest-validate", "workspace-prepare", "calibrate", "task-agent-prepare",
        "task-agent-execute", "task-agent-collect", "verify", "trajectory-audit",
        "controller-review", "controller-review-validate", "submission-audit", "gate", "export",
    )
    lines = [
        f"# 批次 {state['campaign_id']} 耗时报告",
        "",
        f"- 批次墙钟时间：{comparison['campaign_elapsed_wall_seconds']:.3f} 秒",
        f"- 样本 operation 墙钟合计：{comparison['total_elapsed_wall_seconds']:.3f} 秒",
        f"- 有效阶段执行合计：{comparison['total_active_stage_seconds']:.3f} 秒",
        "",
        "## 样本",
        "",
        "| 样本 | 状态 | Task Agent 调用数 | operation 墙钟 | 有效阶段 |",
        "|---|---:|---:|---:|---:|",
    ]
    for sample in samples:
        lines.append(
            f"| {sample['sample_id']} | {sample['status']} | {sample['task_agent_launch_count']} | "
            f"{sample['elapsed_wall_seconds']:.3f}s | {sample['active_stage_seconds']:.3f}s |"
        )
    lines += ["", "## 各阶段累计", "", "| 阶段 | 耗时 |", "|---|---:|"]
    for stage in stage_order:
        lines.append(f"| {stage} | {aggregate_stages.get(stage, 0.0):.3f}s |")
    lines += [
        "",
        "说明：每个样本的 Task Agent 调用权至多消费一次；失败、超时、拒收和状态不确定均不会重跑。",
        "",
    ]
    (state_path.parent / "timing-summary.md").write_text("\n".join(lines), encoding="utf-8")
    return comparison


def run_campaign(
    state_path: Path,
    state: dict[str, Any],
    *,
    resume: bool,
    force: bool,
    allow_host_exec: bool,
    live: bool,
) -> dict[str, Any]:
    stdout_path = state_path.parent / "campaign.stdout.log"
    stderr_path = state_path.parent / "campaign.stderr.log"
    with stdout_path.open("a", encoding="utf-8", newline="") as stdout_log, stderr_path.open(
        "a", encoding="utf-8", newline=""
    ) as stderr_log, contextlib.redirect_stdout(Tee(sys.stdout, stdout_log)), contextlib.redirect_stderr(
        Tee(sys.stderr, stderr_log)
    ):
        preflight_started = time.monotonic()
        preflight = factory.doctor()
        required = {
            "codex": preflight.get("ready_for_agent") is True,
            "docker": preflight.get("ready_for_docker_verification") is True,
            "portable_agent_go": preflight.get("ready_for_portable_agent_go") is True,
        }
        preflight_record = {
            "attempt": len(state.get("preflight_attempts", [])) + 1,
            "started_at": factory.utc_now(),
            "finished_at": factory.utc_now(),
            "duration_seconds": round(time.monotonic() - preflight_started, 3),
            "doctor": preflight,
            "required": required,
        }
        preflight_path = state_path.parent / f"preflight-{preflight_record['attempt']:02d}.json"
        factory.write_json(preflight_path, preflight_record)
        state.setdefault("preflight_attempts", []).append({
            "attempt": preflight_record["attempt"],
            "path": str(preflight_path),
            "duration_seconds": preflight_record["duration_seconds"],
            "required": required,
        })
        state["updated_at"] = factory.utc_now()
        factory.write_json(state_path, state)
        if not all(required.values()):
            state.update({"status": "failed", "current_sample": None, "updated_at": factory.utc_now()})
            factory.write_json(state_path, state)
            raise factory.FactoryError(f"批次预检失败: {required}")

        for entry in state["entries"]:
            if entry_workflow_state(entry) in factory.WORKFLOW_TERMINAL_STATES:
                continue
            manifest_path = Path(entry["manifest"])
            data = factory.load_json(manifest_path)
            if factory.manifest_fingerprint(data) != entry["manifest_sha256"]:
                raise factory.FactoryError(f"检测到 manifest 漂移: {manifest_path}")
            attempt = {
                "number": len(entry["attempts"]) + 1,
                "started_at": factory.utc_now(),
                "status": "running",
                "workflow_state": "running",
            }
            entry["attempts"].append(attempt)
            entry["status"] = "running"
            entry["workflow_state"] = "running"
            state.update({"current_sample": entry["sample_id"], "status": "running", "updated_at": factory.utc_now()})
            factory.write_json(state_path, state)
            started = time.monotonic()
            try:
                result = factory.full_pipeline(
                    data,
                    force=force and not resume,
                    allow_host_exec=allow_host_exec,
                    dry_run_agents=False,
                    live=live,
                    resume=resume,
                )
                workflow_state = factory.require_workflow_state(result)
                attempt.update({
                    "status": workflow_state,
                    "workflow_state": workflow_state,
                    "finished_at": factory.utc_now(),
                    "duration_seconds": round(time.monotonic() - started, 3),
                    "operation": result.get("operation"),
                    "timing_report": result.get("timing_report"),
                })
                entry.update({
                    "status": workflow_state,
                    "workflow_state": workflow_state,
                    "operation": result.get("operation"),
                    "timing_report": result.get("timing_report"),
                    "evidence_index": result.get("evidence_index"),
                    "evidence_complete": result.get("evidence_complete"),
                    "eligible_for_final_dataset": workflow_state == "accepted",
                })
                state["updated_at"] = factory.utc_now()
                factory.write_json(state_path, state)
                if workflow_state == "accepted" and entry.get("evidence_complete") is not True:
                    raise factory.FactoryError(f"accepted 样本证据不完整: {entry['sample_id']}")
            except Exception as exc:
                attempt.update({
                    "status": "failed",
                    "workflow_state": "failed",
                    "finished_at": factory.utc_now(),
                    "duration_seconds": round(time.monotonic() - started, 3),
                    "error": str(exc),
                })
                entry.update({"status": "failed", "workflow_state": "failed", "error": str(exc)})
                state.update({
                    "status": "failed",
                    "current_sample": entry["sample_id"],
                    "updated_at": factory.utc_now(),
                    "error": {"sample_id": entry["sample_id"], "message": str(exc)},
                })
                factory.write_json(state_path, state)
                raise

        progress = campaign_progress(state["entries"])
        awaiting_controller_review = progress["awaiting_controller_review"]
        awaiting_publication = progress["awaiting_publication"]
        awaiting_export = progress["awaiting_export"]
        accepted = progress["accepted"]
        rejected = progress["rejected"]
        campaign_status = progress["status"]
        workflow_complete = progress["workflow_complete"]
        state.update({
            "status": campaign_status,
            "current_sample": None,
            "finished_at": factory.utc_now() if workflow_complete else None,
            "updated_at": factory.utc_now(),
        })
        state.pop("error", None)
        factory.write_json(state_path, state)
        comparison = summarize_campaign(state_path, state)
        deliverables = write_delivery_indexes(state_path, state)
        result = {
            "completed": workflow_complete,
            "workflow_complete": workflow_complete,
            "awaiting_controller_review": bool(awaiting_controller_review),
            "awaiting_publication": bool(awaiting_publication),
            "awaiting_export": bool(awaiting_export),
            "status": campaign_status,
            "campaign": str(state_path),
            "timing_comparison": str(state_path.parent / "timing-comparison.json"),
            "timing_summary": str(state_path.parent / "timing-summary.md"),
            "samples": [entry["sample_id"] for entry in state["entries"]],
            "accepted_samples": accepted,
            "rejected_samples": rejected,
            "awaiting_controller_review_samples": awaiting_controller_review,
            "awaiting_publication_samples": awaiting_publication,
            "awaiting_export_samples": awaiting_export,
            "deliverables": deliverables,
            "total_elapsed_wall_seconds": comparison["total_elapsed_wall_seconds"],
        }
        factory.write_json(state_path.parent / "campaign-result.json", result)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return result


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="运行或恢复持久化 Go 数据工厂批次")
    parser.add_argument("manifests", type=Path, nargs="*")
    parser.add_argument("--resume", type=Path, help="已有的 campaigns/<id>/campaign.json")
    parser.add_argument("--force", action="store_true", help="仅在 Task Agent 调用前重建样本准备状态")
    parser.add_argument("--allow-host-exec", action="store_true")
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--report-only", action="store_true", help="不运行样本，只重新生成耗时报告")
    return parser


def main() -> int:
    configure_console()
    args = build_parser().parse_args()
    try:
        if args.report_only:
            if not args.resume or args.manifests:
                raise factory.FactoryError("--report-only 要求 --resume <campaign.json>，且不能再传 manifest")
            state_path, state = load_campaign(args.resume)
            print(json.dumps(summarize_campaign(state_path, state), ensure_ascii=False, indent=2))
            return 0
        if args.resume:
            if args.manifests:
                raise factory.FactoryError("使用 --resume 时不要同时传入 manifest")
            state_path, state = load_campaign(args.resume)
            resume = True
        else:
            state_path, state = new_campaign(args.manifests)
            resume = False
        run_campaign(
            state_path,
            state,
            resume=resume,
            force=args.force,
            allow_host_exec=args.allow_host_exec,
            live=args.live,
        )
        return 0
    except factory.FactoryError as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False, indent=2), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
