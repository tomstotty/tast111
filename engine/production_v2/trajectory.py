"""Derive a neutral fact summary from normalized trajectory events.

This module deliberately does not score trajectory quality and never produces
an accept/reject, pass/fail, severity, or finding.  The controller reads the
raw trajectory together with these compact facts and makes the sole semantic
quality decision.
"""

from __future__ import annotations

from collections import Counter
from typing import Any, Iterable


def summarize_normalized_events(
    events: Iterable[dict[str, Any]], *, task_type: str
) -> dict[str, Any]:
    """Return objective counts and indexes without interpreting their quality."""

    items = list(events)
    kinds = Counter(str(item.get("kind") or "unknown") for item in items)
    command_indexes = [
        index for index, item in enumerate(items) if item.get("kind") == "command"
    ]
    failed_command_indexes = [
        index
        for index in command_indexes
        if isinstance(items[index].get("returncode"), int)
        and items[index].get("returncode") != 0
    ]
    unknown_command_result_indexes = [
        index
        for index in command_indexes
        if not isinstance(items[index].get("returncode"), int)
    ]
    go_test_indexes = [
        index
        for index in command_indexes
        if items[index].get("command_family") == "go_test"
    ]
    successful_go_test_indexes = [
        index for index in go_test_indexes if items[index].get("returncode") == 0
    ]
    change_indexes = [
        index
        for index, item in enumerate(items)
        if item.get("kind") in {"file_change", "candidate_diff_change"}
        and item.get("succeeded", True) is True
    ]
    change_scope_counts = Counter(
        str(items[index].get("scope") or "unknown") for index in change_indexes
    )
    repeated_read_indexes = [
        index
        for index, item in enumerate(items)
        if item.get("kind") == "file_read" and item.get("repeated") is True
    ]
    nonempty_final_indexes = [
        index
        for index, item in enumerate(items)
        if item.get("kind") == "final" and bool(str(item.get("text") or "").strip())
    ]

    return {
        "schema_version": 2,
        "kind": "trajectory_fact_summary",
        "task_type": task_type,
        "event_count": len(items),
        "event_kind_counts": dict(sorted(kinds.items())),
        "counts": {
            "commands": len(command_indexes),
            "failed_commands": len(failed_command_indexes),
            "commands_without_observed_result": len(unknown_command_result_indexes),
            "go_tests": len(go_test_indexes),
            "successful_go_tests": len(successful_go_test_indexes),
            "changes": len(change_indexes),
            "nonempty_finals": len(nonempty_final_indexes),
            "repeated_reads": len(repeated_read_indexes),
        },
        "change_scope_counts": dict(sorted(change_scope_counts.items())),
        "event_indexes": {
            "commands": command_indexes,
            "failed_commands": failed_command_indexes,
            "commands_without_observed_result": unknown_command_result_indexes,
            "go_tests": go_test_indexes,
            "successful_go_tests": successful_go_test_indexes,
            "changes": change_indexes,
            "nonempty_finals": nonempty_final_indexes,
            "repeated_reads": repeated_read_indexes,
        },
    }


__all__ = ["summarize_normalized_events"]
