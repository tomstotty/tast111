#!/usr/bin/env python3
"""重算证据哈希并审计批次；不调用模型，也不修改原始运行记录。"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import factory  # noqa: E402


AUDITED_WORKFLOW_STATES = {
    "awaiting_controller_review",
    "awaiting_publication",
    "awaiting_export",
    "accepted",
    "rejected",
}


def entry_workflow_state(entry: dict[str, Any]) -> str:
    """Read the authoritative state while accepting legacy hyphenated records."""
    raw = entry.get("workflow_state")
    if raw is None:
        raw = str(entry.get("status") or "").replace("-", "_")
    value = str(raw)
    if value not in factory.WORKFLOW_STATES:
        raise factory.FactoryError(f"批次条目缺少合法 workflow_state: {value}")
    return value


def verified_campaign_stage(samples: list[dict[str, Any]]) -> str | None:
    """Return the earliest verified barrier, or completed for terminal entries."""
    if not samples or not all(item.get("workflow_state_verified") is True for item in samples):
        return None
    states = {str(item["workflow_state"]) for item in samples}
    if not states <= AUDITED_WORKFLOW_STATES:
        return None
    for stage in (
        "awaiting_controller_review",
        "awaiting_publication",
        "awaiting_export",
    ):
        if stage in states:
            return stage
    if states <= factory.WORKFLOW_TERMINAL_STATES:
        return "completed"
    return None


def audit_index(path: Path) -> dict[str, Any]:
    index = factory.load_json(path)
    artifacts: list[dict[str, Any]] = []
    for stored in index.get("artifacts", []):
        artifact = Path(stored["path"])
        exists = artifact.is_file()
        size = artifact.stat().st_size if exists else 0
        sha256 = factory.sha256_file(artifact) if exists else None
        artifacts.append({
            "path": str(artifact),
            "exists": exists,
            "size_matches": exists and size == stored.get("size_bytes"),
            "sha256_matches": exists and sha256 == stored.get("sha256"),
            "stored_valid": stored.get("valid") is True,
        })
    return {
        "index": str(path),
        "stored_complete": index.get("complete") is True,
        "artifacts": artifacts,
        "verified": bool(artifacts) and all(
            item["exists"] and item["size_matches"] and item["sha256_matches"] and item["stored_valid"]
            for item in artifacts
        ),
    }


def latest_existing_run(sample_id: str) -> Path | None:
    parent = factory.RUNS / sample_id
    candidates = sorted((path for path in parent.iterdir() if path.is_dir()), reverse=True) if parent.exists() else []
    return candidates[0] if candidates else None


def read_if_present(path: Path | None) -> dict[str, Any]:
    return factory.load_json(path) if path and path.is_file() else {}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("campaign", type=Path)
    args = parser.parse_args()
    campaign_path = args.campaign.resolve()
    state = factory.load_json(campaign_path)
    samples: list[dict[str, Any]] = []

    for entry in state.get("entries", []):
        workflow_state = entry_workflow_state(entry)
        run_dir = latest_existing_run(entry["sample_id"])
        run = read_if_present(run_dir / "run.json" if run_dir else None)
        gate = read_if_present(run_dir / "gate.json" if run_dir else None)
        mechanical = read_if_present(run_dir / "trajectory-audit.json" if run_dir else None)
        controller = read_if_present(run_dir / "controller-review-validation.json" if run_dir else None)
        submission = read_if_present(run_dir / "submission-audit.json" if run_dir else None)
        launch = (
            factory.task_agent_launch(entry["sample_id"], run_dir.name)
            if run_dir
            else None
        )
        export = read_if_present(run_dir / "export.json" if run_dir else None)
        publication = factory.publication_job(entry["sample_id"], run_dir.name) if run_dir else None
        evidence_path = Path(str(entry.get("evidence_index") or ""))
        evidence = audit_index(evidence_path) if evidence_path.is_file() else {
            "index": str(evidence_path), "stored_complete": False, "artifacts": [], "verified": False
        }
        one_shot_verified = bool(
            launch
            and launch.get("role") == "task_agent"
            and launch.get("prompt_count") == 1
            and launch.get("exec_count") == 1
            and (not run_dir or launch.get("run_id") == run_dir.name)
        )
        completed_run_verified = bool(
            run_dir
            and run.get("status") == "completed"
            and launch
            and launch.get("status") == "completed"
            and one_shot_verified
        )
        quality_verified = bool(
            completed_run_verified
            and gate.get("decision") == "accepted"
            and mechanical.get("hard_pass") is True
            and controller.get("derived_trajectory_quality") == "high"
            and controller.get("accepted_by_controller") is True
            and submission.get("hard_pass") is True
            and submission.get("finding_count") == 0
        )
        published_receipt_verified = False
        if run_dir and workflow_state in {"awaiting_export", "accepted"}:
            try:
                manifest = factory.load_json(Path(entry["manifest"]))
                receipt = factory.publication_push_receipt_valid(manifest, run_dir)
                published_receipt_verified = receipt.get("decision") == "published"
            except (KeyError, OSError, ValueError, factory.FactoryError):
                published_receipt_verified = False
        accepted_verified = bool(
            workflow_state == "accepted"
            and entry.get("evidence_complete") is True
            and evidence["stored_complete"]
            and evidence["verified"]
            and quality_verified
            and published_receipt_verified
            and export.get("sample_id") == entry["sample_id"]
            and export.get("workflow_state") == "accepted"
            and export.get("delivery_status") == "accepted"
            and export.get("eligible_for_final_dataset") is True
        )
        rejected_verified = bool(
            workflow_state == "rejected"
            and run_dir
            and (gate.get("decision") == "rejected" or run.get("status") in {"failed", "indeterminate"})
        )
        awaiting_controller_review_verified = bool(
            workflow_state == "awaiting_controller_review"
            and completed_run_verified
            and mechanical.get("hard_pass") is True
            and not (run_dir / "controller-review.json").is_file()
            and not controller
            and not gate
        )
        awaiting_publication_verified = bool(
            workflow_state == "awaiting_publication"
            and quality_verified
            and not export
            and (
                publication is None
                or publication.get("status") in {"preparing", "awaiting-publish-configuration"}
            )
        )
        awaiting_export_verified = bool(
            workflow_state == "awaiting_export"
            and quality_verified
            and publication is not None
            and publication.get("status") == "published"
            and published_receipt_verified
            and not export
        )
        workflow_state_verified = bool({
            "accepted": accepted_verified,
            "rejected": rejected_verified,
            "awaiting_controller_review": awaiting_controller_review_verified,
            "awaiting_publication": awaiting_publication_verified,
            "awaiting_export": awaiting_export_verified,
        }.get(workflow_state, False))
        samples.append({
            "sample_id": entry["sample_id"],
            "status": entry.get("status"),
            "workflow_state": workflow_state,
            "workflow_state_verified": workflow_state_verified,
            "accepted_verified": accepted_verified,
            "rejected_verified": rejected_verified,
            "awaiting_controller_review_verified": awaiting_controller_review_verified,
            "awaiting_publication_verified": awaiting_publication_verified,
            "awaiting_export_verified": awaiting_export_verified,
            "one_shot_verified": one_shot_verified,
            "launch_status": launch.get("status") if launch else None,
            "gate_decision": gate.get("decision"),
            "mechanical_hard_pass": mechanical.get("hard_pass"),
            "submission_hard_pass": submission.get("hard_pass"),
            "submission_findings": submission.get("finding_count"),
            "derived_trajectory_quality": controller.get("derived_trajectory_quality"),
            "publication_status": publication.get("status") if publication else None,
            "published_receipt_verified": published_receipt_verified,
            "run_dir": str(run_dir) if run_dir else None,
            "evidence": evidence,
        })

    confirmed_path = campaign_path.parent / "internal-delivery-indexes" / "confirmed.json"
    confirmed = read_if_present(confirmed_path)
    expected_confirmed = sorted(
        entry["sample_id"]
        for entry in state.get("entries", [])
        if entry_workflow_state(entry) == "accepted"
    )
    delivery_index_verified = bool(
        confirmed.get("bucket") == "confirmed"
        and confirmed.get("eligible_for_final_dataset") is True
        and sorted(item.get("sample_id") for item in confirmed.get("samples", [])) == expected_confirmed
    )
    verified_stage = verified_campaign_stage(samples)
    campaign_status = str(state.get("status") or "").replace("-", "_")
    campaign_state_verified = campaign_status == verified_stage
    terminal = bool(
        verified_stage == "completed"
        and campaign_state_verified
        and delivery_index_verified
    )
    awaiting_controller_review = bool(
        verified_stage == "awaiting_controller_review" and campaign_state_verified
    )
    awaiting_publication = bool(
        verified_stage == "awaiting_publication" and campaign_state_verified
    )
    awaiting_export = bool(
        verified_stage == "awaiting_export" and campaign_state_verified
    )
    result = {
        "audited_at": factory.utc_now(),
        "campaign": str(campaign_path),
        "campaign_status": state.get("status"),
        "verified_campaign_stage": verified_stage,
        "campaign_state_verified": campaign_state_verified,
        "complete": terminal,
        "awaiting_controller_review": awaiting_controller_review,
        "awaiting_publication": awaiting_publication,
        "awaiting_export": awaiting_export,
        "delivery_index_verified": delivery_index_verified,
        "samples": samples,
    }
    output = campaign_path.parent / "artifact-audit.json"
    factory.write_json(output, result)
    print(f"产物审计：{output}")
    print(f"批次终态完整：{result['complete']}")
    print(f"等待控制器语义审查：{result['awaiting_controller_review']}")
    print(f"等待发布：{result['awaiting_publication']}")
    print(f"等待导出：{result['awaiting_export']}")
    return 0 if any((
        result["complete"],
        result["awaiting_controller_review"],
        result["awaiting_publication"],
        result["awaiting_export"],
    )) else 2


if __name__ == "__main__":
    raise SystemExit(main())
