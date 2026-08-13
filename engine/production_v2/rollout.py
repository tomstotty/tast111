"""Parse a raw Codex session rollout into compact, auditable trajectory facts.

The raw JSONL remains the delivery artifact.  This module never rewrites or
filters it; it only derives objective facts used by the pragmatic review.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from .trajectory import summarize_normalized_events


class RolloutError(RuntimeError):
    """The raw session cannot be bound to one complete solver turn."""


SHA40 = re.compile(r"^[0-9a-f]{40}$")
RETURN_CODE_PATTERNS = (
    re.compile(r"Process exited with code\s+(-?\d+)", re.IGNORECASE),
    re.compile(r"Exit code:\s*(-?\d+)", re.IGNORECASE),
    re.compile(r'"returncode"\s*:\s*(-?\d+)'),
)
PATCH_PATH = re.compile(r"^\*\*\* (?:Update|Add|Delete) File:\s*(.+?)\s*$", re.MULTILINE)


def _sha256(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def _read_records(content: bytes) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for line_number, raw in enumerate(content.splitlines(), start=1):
        if not raw.strip():
            continue
        try:
            value = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise RolloutError(f"trajectory 第 {line_number} 行不是 UTF-8 JSON") from exc
        if not isinstance(value, dict):
            raise RolloutError(f"trajectory 第 {line_number} 行不是 JSON 对象")
        records.append(value)
    if not records:
        raise RolloutError("trajectory 为空")
    return records


def _payload(record: Mapping[str, Any]) -> Mapping[str, Any]:
    value = record.get("payload")
    return value if isinstance(value, dict) else {}


def _session_id(records: Sequence[Mapping[str, Any]]) -> str:
    metas = [item for item in records if item.get("type") == "session_meta"]
    if len(metas) != 1:
        raise RolloutError(f"trajectory 必须恰好含一个 session_meta，实际 {len(metas)}")
    payload = _payload(metas[0])
    values = [
        value for value in (payload.get("session_id"), payload.get("id"))
        if isinstance(value, str) and value.strip()
    ]
    if not values or len(set(values)) != 1:
        raise RolloutError("session_meta 身份缺失或不一致")
    return values[0]


def _turn_identity(records: Sequence[Mapping[str, Any]]) -> str:
    starts = [
        _payload(item).get("turn_id")
        for item in records
        if item.get("type") == "event_msg" and _payload(item).get("type") == "task_started"
    ]
    completes = [
        _payload(item).get("turn_id")
        for item in records
        if item.get("type") == "event_msg" and _payload(item).get("type") == "task_complete"
    ]
    if len(starts) != 1 or len(completes) != 1:
        raise RolloutError(
            f"trajectory 必须恰好一轮完整任务，started={len(starts)}, complete={len(completes)}"
        )
    if not isinstance(starts[0], str) or starts[0] != completes[0]:
        raise RolloutError("唯一任务轮次的开始和完成身份不一致")
    return starts[0]


def _task_prompt(records: Sequence[Mapping[str, Any]]) -> str:
    messages = [
        _payload(item).get("message")
        for item in records
        if item.get("type") == "event_msg" and _payload(item).get("type") == "user_message"
    ]
    if len(messages) != 1 or not isinstance(messages[0], str) or not messages[0].strip():
        raise RolloutError(f"trajectory 必须恰好含一条任务题面，实际 {len(messages)}")
    return messages[0]


def _argument_object(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    if not isinstance(value, str):
        return {}
    try:
        parsed = json.loads(value)
    except json.JSONDecodeError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _output_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        return json.dumps(value, ensure_ascii=False, sort_keys=True)
    return ""


def _return_code(output: str) -> int | None:
    for pattern in RETURN_CODE_PATTERNS:
        match = pattern.search(output)
        if match:
            return int(match.group(1))
    return None


def _command_family(command: str) -> str:
    lowered = command.casefold()
    if re.search(r"(?:^|\s)go(?:\.exe)?\s+test(?:\s|$)", lowered):
        return "go_test"
    if re.search(r"(?:^|\s)(?:rg|select-string|findstr)(?:\.exe)?(?:\s|$)", lowered):
        return "search"
    if re.search(r"(?:^|\s)(?:get-content|type)(?:\.exe)?(?:\s|$)", lowered):
        return "read"
    if re.search(r"(?:^|\s)git(?:\.exe)?\s+(?:diff|status)(?:\s|$)", lowered):
        return "inspect"
    return "command"


def _final_text(records: Sequence[Mapping[str, Any]]) -> str:
    candidates: list[str] = []
    for record in records:
        payload = _payload(record)
        if record.get("type") == "event_msg" and payload.get("type") == "agent_message":
            value = payload.get("message")
            if isinstance(value, str) and value.strip():
                candidates.append(value)
        if record.get("type") != "response_item" or payload.get("type") != "message":
            continue
        if payload.get("role") != "assistant" or not isinstance(payload.get("content"), list):
            continue
        text = "".join(
            str(part.get("text") or "")
            for part in payload["content"]
            if isinstance(part, dict) and part.get("type") == "output_text"
        )
        if text.strip():
            candidates.append(text)
    return candidates[-1] if candidates else ""


def _normalized_events(
    records: Sequence[Mapping[str, Any]],
    *,
    protected_paths: Iterable[str],
) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    outputs: dict[str, tuple[int | None, str]] = {}
    protected = {item.replace("\\", "/").casefold() for item in protected_paths}
    for record in records:
        payload = _payload(record)
        if record.get("type") != "response_item" or payload.get("type") != "function_call_output":
            continue
        call_id = payload.get("call_id")
        if isinstance(call_id, str):
            text = _output_text(payload.get("output"))
            outputs[call_id] = (_return_code(text), text)

    for record in records:
        payload = _payload(record)
        if record.get("type") != "response_item" or payload.get("type") != "function_call":
            continue
        name = str(payload.get("name") or "")
        arguments = _argument_object(payload.get("arguments"))
        call_id = payload.get("call_id")
        returncode = outputs.get(call_id, (None, ""))[0] if isinstance(call_id, str) else None
        if name in {"exec_command", "shell_command"}:
            command = str(arguments.get("cmd") or arguments.get("command") or "")
            family = _command_family(command)
            purpose = "verify" if family == "go_test" else (
                "inspect" if family in {"search", "read", "inspect"} else "diagnose"
            )
            events.append({
                "kind": "command",
                "command": command,
                "command_family": family,
                "purpose": purpose,
                "returncode": returncode,
            })
            if "apply_patch" in command:
                for relative in PATCH_PATH.findall(command):
                    normalized = relative.replace("\\", "/")
                    events.append({
                        "kind": "file_change",
                        "path": normalized,
                        "scope": (
                            "test"
                            if normalized.casefold() in protected
                            or normalized.casefold().endswith("_test.go")
                            else "implementation"
                        ),
                        "succeeded": returncode in {0, None},
                    })
        elif name == "apply_patch":
            patch = str(arguments.get("patch") or arguments.get("input") or payload.get("arguments") or "")
            for relative in PATCH_PATH.findall(patch):
                normalized = relative.replace("\\", "/")
                events.append({
                    "kind": "file_change",
                    "path": normalized,
                    "scope": (
                        "test"
                        if normalized.casefold() in protected
                        or normalized.casefold().endswith("_test.go")
                        else "implementation"
                    ),
                    "succeeded": returncode in {0, None},
                })

    final = _final_text(records)
    if final:
        events.append({"kind": "final", "text": final})
    return events


def attest_raw_rollout(
    trajectory_path: Path | str,
    *,
    task_type: str,
    expected_prompt: str,
    expected_session_id: str,
    changed_paths: Sequence[str],
    protected_paths: Iterable[str],
    reference_commit_shas: Sequence[str] = (),
) -> dict[str, Any]:
    """Bind raw bytes to one turn and derive facts without judging quality."""

    path = Path(trajectory_path)
    if not path.is_file() or path.is_symlink():
        raise RolloutError("trajectory 必须是普通文件")
    content = path.read_bytes()
    records = _read_records(content)
    session_id = _session_id(records)
    if session_id != expected_session_id:
        raise RolloutError("trajectory session_id 与 solver result 不一致")
    turn_id = _turn_identity(records)
    prompt = _task_prompt(records)
    if prompt != expected_prompt:
        raise RolloutError("trajectory 唯一题面与冻结题面不一致")
    commit_occurrences: list[str] = []
    decoded = content.decode("utf-8", errors="ignore")
    for sha in reference_commit_shas:
        if not SHA40.fullmatch(sha):
            raise RolloutError("参考提交 SHA 必须是完整小写 SHA")
        if sha in decoded:
            commit_occurrences.append(sha)
    normalized = _normalized_events(
        records,
        protected_paths=protected_paths,
    )
    facts = summarize_normalized_events(normalized, task_type=task_type)
    return {
        "schema_version": 1,
        "session_id": session_id,
        "turn_id": turn_id,
        "prompt_sha256": _sha256(prompt.encode("utf-8")),
        "trajectory_bytes": len(content),
        "trajectory_sha256": _sha256(content),
        "raw_preserved": True,
        "candidate_changed_paths": sorted(
            {str(item).replace("\\", "/") for item in changed_paths}
        ),
        "reference_commit_occurrences": commit_occurrences,
        "normalized_event_count": len(normalized),
        "normalized_events": normalized,
        "facts": facts,
    }


__all__ = ["RolloutError", "attest_raw_rollout"]
