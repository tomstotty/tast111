"""Frozen per-instance task definitions for the Windows-native worker."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

from .inventory import canonical_repo
from .runner import RunnerError, validate_direct_go_test


class AssignmentError(RuntimeError):
    """An assignment is mutable, incomplete, or inconsistent with its owner."""


SHA40 = re.compile(r"^[0-9a-f]{40}$")
SHA256 = re.compile(r"^[0-9a-f]{64}$")
SAMPLE_ID = re.compile(r"^(bugfix|diagnosis)_([a-z0-9][a-z0-9-]*)_([0-9]{3})$")
SAFE_RELATIVE = re.compile(r"^[^\x00\r\n]+$")
SPDX_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.+-]{0,63}$")
PROMPT_FORBIDDEN = re.compile(
    r"(?i)(?:\bgit\b|\bcommit\b|\bcodex\b|\bagent\b|\bharness\b|"
    r"\bautomation\b|\bgold(?:en)?[_ -]?patch\b|go\s+test|"
    r"提交历史|提交哈希|隐藏测试|测试文件|自动化|人工智能|大模型|智能体)"
)


def file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _relative(value: Any, field: str) -> str:
    text = str(value or "").replace("\\", "/").strip()
    parts = [part for part in text.split("/") if part not in {"", "."}]
    if (
        not text
        or not SAFE_RELATIVE.fullmatch(text)
        or Path(text).is_absolute()
        or any(part == ".." for part in parts)
        or re.match(r"^[A-Za-z]:", text)
    ):
        raise AssignmentError(f"{field} 必须是题目目录内相对路径")
    return "/".join(parts) if parts else "."


def _string(value: Any, field: str, *, minimum: int = 1, maximum: int = 30_000) -> str:
    if not isinstance(value, str):
        raise AssignmentError(f"{field} 必须是字符串")
    text = value.strip()
    if len(text) < minimum or len(text) > maximum or "\x00" in text:
        raise AssignmentError(f"{field} 长度必须在 {minimum}..{maximum}")
    return text


def _string_list(value: Any, field: str, *, allow_empty: bool = False) -> tuple[str, ...]:
    if not isinstance(value, list) or (not allow_empty and not value):
        raise AssignmentError(f"{field} 必须是{'可空' if allow_empty else '非空'}数组")
    result = tuple(_relative(item, field) for item in value)
    if len(set(item.casefold() for item in result)) != len(result):
        raise AssignmentError(f"{field} 含重复路径")
    return result


def _commands(value: Any, field: str, *, allow_empty: bool) -> tuple[str, ...]:
    if not isinstance(value, list) or (not allow_empty and not value):
        raise AssignmentError(f"{field} 必须是{'可空' if allow_empty else '非空'}命令数组")
    commands: list[str] = []
    for item in value:
        command = _string(item, field, maximum=2_000)
        try:
            validate_direct_go_test(command)
        except RunnerError as exc:
            raise AssignmentError(f"{field} 不是直接的 -count=2 go test: {exc}") from exc
        commands.append(command)
    if len(set(commands)) != len(commands):
        raise AssignmentError(f"{field} 内部含重复命令")
    return tuple(commands)


@dataclass(frozen=True)
class VerificationPlan:
    working_directory: str
    target: tuple[str, ...]
    unit: tuple[str, ...]
    integration: tuple[str, ...]
    regression: tuple[str, ...]

    @property
    def unique_commands(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys((*self.target, *self.unit, *self.integration, *self.regression)))


@dataclass(frozen=True)
class TaskDefinition:
    task_id: str
    sample_id: str
    sequence: int
    repository: str
    base_commit: str
    fix_commit: str
    task_type: str
    bug_category: str
    title: str
    prompt: str
    gold_root_cause: str
    success_criteria: str
    expected_source_paths: tuple[str, ...]
    expected_hidden_test_paths: tuple[str, ...]
    verification: VerificationPlan
    windows_compatibility_sha256: str
    test_delta_sha256: str
    prompt_sha256: str
    commands_sha256: str
    license_spdx: str | None = None
    license_evidence_sha256: str | None = None
    authoring_policy_sha256: str | None = None

    @property
    def repo_slug(self) -> str:
        return SAMPLE_ID.fullmatch(self.sample_id).group(2)  # type: ignore[union-attr]

    @property
    def branch(self) -> str:
        return self.sample_id

    @property
    def public_reproduction_test_paths(self) -> tuple[str, ...]:
        """Public name for the legacy frozen-assignment field."""

        return self.expected_hidden_test_paths

    @property
    def reproduction_test_delta_sha256(self) -> str:
        """Public name for the legacy frozen-assignment field."""

        return self.test_delta_sha256


@dataclass(frozen=True)
class InstanceAssignment:
    controller: str
    catalog_sha256: str
    assignment_sha256: str
    tasks: tuple[TaskDefinition, ...]


def _task(slot: Mapping[str, Any], controller: str) -> TaskDefinition:
    task_id = _string(slot.get("task_id"), "task_id", maximum=128)
    if slot.get("status") != "assigned" or slot.get("assigned_controller") != controller:
        raise AssignmentError(f"题目 {task_id} 未静态分配给当前实例")
    repository = canonical_repo(_string(slot.get("repository"), "repository", maximum=300))
    base = _string(slot.get("base_commit"), "base_commit", minimum=40, maximum=40)
    fix = _string(slot.get("fix_commit"), "fix_commit", minimum=40, maximum=40)
    if not SHA40.fullmatch(base) or not SHA40.fullmatch(fix) or base == fix:
        raise AssignmentError(f"题目 {task_id} 的 C/D 身份非法")
    if slot.get("parent_count") != 1 or slot.get("repeat") != 2:
        raise AssignmentError(f"题目 {task_id} 必须 C 唯一父 D 且 repeat=2")
    task_type = _string(slot.get("task_type"), "task_type", maximum=20)
    if task_type not in {"bugfix", "diagnosis"}:
        raise AssignmentError("task_type 必须是 bugfix 或 diagnosis")
    evidence = slot.get("evidence")
    definition = evidence.get("task_definition") if isinstance(evidence, dict) else None
    windows = evidence.get("windows_compatibility") if isinstance(evidence, dict) else None
    authoring = evidence.get("authoring_policy") if isinstance(evidence, dict) else None
    source = evidence.get("source_attestation") if isinstance(evidence, dict) else None
    if (
        not isinstance(definition, dict)
        or not isinstance(windows, dict)
        or not isinstance(source, dict)
    ):
        raise AssignmentError(f"题目 {task_id} 缺少冻结 task_definition/Windows 证据")
    windows_sha = _string(
        windows.get("evidence_sha256"), "windows evidence sha", minimum=64, maximum=64
    )
    if not SHA256.fullmatch(windows_sha) or windows.get("eligible") is not True:
        raise AssignmentError(f"题目 {task_id} 的 Windows 证据未接受")
    license_spdx: str | None = None
    license_evidence_sha: str | None = None
    authoring_policy_sha: str | None = None
    if authoring is not None:
        if not isinstance(authoring, dict):
            raise AssignmentError(f"题目 {task_id} 的离线出题策略证据不是对象")
        candidate = authoring.get("candidate")
        license_spdx = _string(
            authoring.get("license_spdx"), "authoring_policy.license_spdx", maximum=64
        )
        license_evidence_sha = _string(
            authoring.get("license_evidence_sha256"),
            "authoring_policy.license_evidence_sha256",
            minimum=64,
            maximum=64,
        )
        authoring_policy_sha = _string(
            authoring.get("policy_sha256"),
            "authoring_policy.policy_sha256",
            minimum=64,
            maximum=64,
        )
        if (
            authoring.get("schema_version") != 1
            or authoring.get("kind") != "windows_offline_authoring_decision"
            or authoring.get("target_os") != "windows"
            or authoring.get("decision") != "accepted"
            or authoring.get("eligible") is not True
            or authoring.get("finding_codes") != []
            or not isinstance(candidate, dict)
            or canonical_repo(str(candidate.get("repository") or "")) != repository
            or candidate.get("base_commit") != base
            or candidate.get("fix_commit") != fix
            or not SPDX_ID.fullmatch(license_spdx)
            or not SHA256.fullmatch(license_evidence_sha)
            or not SHA256.fullmatch(authoring_policy_sha)
        ):
            raise AssignmentError(
                f"题目 {task_id} 的许可证或离线出题策略证据未接受、未绑定或已损坏"
            )
    sample_id = _string(definition.get("sample_id"), "sample_id", maximum=128)
    sample_match = SAMPLE_ID.fullmatch(sample_id)
    if not sample_match or sample_match.group(1) != task_type:
        raise AssignmentError(f"题目 {task_id} 的 sample_id/Task_type 不一致")
    sequence = int(sample_match.group(3))
    prompt = _string(definition.get("prompt"), "prompt", minimum=180, maximum=1_500)
    if PROMPT_FORBIDDEN.search(prompt) or SHA40.search(prompt.casefold()):
        raise AssignmentError("题面泄露提交、测试、内部流程或生成工具信息")
    root_cause = _string(
        definition.get("gold_root_cause"), "gold_root_cause", minimum=20, maximum=800
    )
    if "\n" in root_cause or "\r" in root_cause:
        raise AssignmentError("gold_root_cause 必须是一个自然语言段落")
    success = _string(
        definition.get("success_criteria"), "success_criteria", minimum=4, maximum=200
    )
    verification = definition.get("verification")
    if not isinstance(verification, dict):
        raise AssignmentError("task_definition.verification 必须是对象")
    plan = VerificationPlan(
        working_directory=_relative(verification.get("working_directory", "."), "working_directory"),
        target=_commands(verification.get("target"), "verification.target", allow_empty=False),
        unit=_commands(verification.get("unit", []), "verification.unit", allow_empty=True),
        integration=_commands(
            verification.get("integration", []), "verification.integration", allow_empty=True
        ),
        regression=_commands(
            verification.get("regression"), "verification.regression", allow_empty=False
        ),
    )
    legacy_delta = source.get("test_delta_sha256")
    public_delta = source.get("reproduction_test_delta_sha256")
    if legacy_delta is not None and public_delta is not None and legacy_delta != public_delta:
        raise AssignmentError("公开复现测试摘要的新旧字段冲突")
    test_delta_sha = _string(
        public_delta if public_delta is not None else legacy_delta,
        "source_attestation.reproduction_test_delta_sha256",
        minimum=64,
        maximum=64,
    )
    if not SHA256.fullmatch(test_delta_sha):
        raise AssignmentError("source_attestation.reproduction_test_delta_sha256 非法")
    prompt_sha = hashlib.sha256(prompt.encode("utf-8")).hexdigest()
    commands_payload = json.dumps(
        {
            "working_directory": plan.working_directory,
            "target": list(plan.target),
            "unit": list(plan.unit),
            "integration": list(plan.integration),
            "regression": list(plan.regression),
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    commands_sha = hashlib.sha256(commands_payload).hexdigest()
    return TaskDefinition(
        task_id=task_id,
        sample_id=sample_id,
        sequence=sequence,
        repository=repository,
        base_commit=base,
        fix_commit=fix,
        task_type=task_type,
        bug_category=_string(slot.get("bug_category"), "bug_category", maximum=40),
        title=_string(slot.get("title"), "title", maximum=300),
        prompt=prompt,
        gold_root_cause=root_cause,
        success_criteria=success,
        expected_source_paths=_string_list(
            definition.get("expected_source_paths"), "expected_source_paths"
        ),
        expected_hidden_test_paths=_string_list(
            definition.get("public_reproduction_test_paths")
            if definition.get("public_reproduction_test_paths") is not None
            else definition.get("expected_hidden_test_paths"),
            "public_reproduction_test_paths",
        ),
        verification=plan,
        windows_compatibility_sha256=windows_sha,
        test_delta_sha256=test_delta_sha,
        prompt_sha256=prompt_sha,
        commands_sha256=commands_sha,
        license_spdx=license_spdx,
        license_evidence_sha256=license_evidence_sha,
        authoring_policy_sha256=authoring_policy_sha,
    )


def load_assignment(
    path: Path | str,
    *,
    expected_controller: str,
    expected_sha256: str | None = None,
) -> InstanceAssignment:
    source = Path(path)
    if not source.is_file() or source.is_symlink():
        raise AssignmentError("assignment 必须是普通 JSON 文件")
    raw = source.read_bytes()
    actual_sha = hashlib.sha256(raw).hexdigest()
    if expected_sha256 is not None and actual_sha != expected_sha256:
        raise AssignmentError("assignment SHA 与 instance.json 冻结值不一致")
    try:
        value = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise AssignmentError("assignment 不是 UTF-8 JSON") from exc
    if not isinstance(value, dict) or value.get("schema_version") != 1:
        raise AssignmentError("assignment schema_version 必须是 1")
    controller = _string(value.get("controller"), "controller", maximum=64)
    if controller != expected_controller:
        raise AssignmentError("assignment controller 与实例不一致")
    catalog_sha = _string(
        value.get("catalog_sha256"), "catalog_sha256", minimum=64, maximum=64
    )
    tasks_value = value.get("tasks")
    if not SHA256.fullmatch(catalog_sha) or not isinstance(tasks_value, list) or not tasks_value:
        raise AssignmentError("assignment 缺少 catalog SHA 或真实任务")
    if value.get("task_count") != len(tasks_value):
        raise AssignmentError("assignment task_count 与 tasks 数量不一致")
    tasks = tuple(_task(item, controller) for item in tasks_value if isinstance(item, dict))
    if len(tasks) != len(tasks_value):
        raise AssignmentError("assignment.tasks 每项必须是对象")
    if len({item.task_id for item in tasks}) != len(tasks):
        raise AssignmentError("assignment task_id 重复")
    if len({item.sample_id for item in tasks}) != len(tasks):
        raise AssignmentError("assignment sample_id 重复")
    all_commits = [commit for item in tasks for commit in (item.base_commit, item.fix_commit)]
    if len(set(all_commits)) != len(all_commits):
        raise AssignmentError("assignment 内 C/D 提交不得跨角色或跨题复用")
    repositories = sorted({item.repository for item in tasks})
    if value.get("repositories") != repositories:
        raise AssignmentError("assignment.repositories 与 tasks 不一致")
    return InstanceAssignment(controller, catalog_sha, actual_sha, tasks)


__all__ = [
    "AssignmentError", "InstanceAssignment", "TaskDefinition", "VerificationPlan",
    "file_sha256", "load_assignment",
]
