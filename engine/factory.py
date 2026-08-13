#!/usr/bin/env python3
"""Go 缺陷数据生产的确定性编排器。

脚本只执行机械控制；主控制器负责语义判断，CLI 模型只运行唯一 Task Agent 轨迹。
"""

from __future__ import annotations

import argparse
import base64
import datetime as dt
import hashlib
import http.client
import http.server
import io
import inspect
import json
import ntpath
import os
import platform
import re
import secrets
import select
import shlex
import shutil
import signal
import socket
import sqlite3
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import unicodedata
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Iterable
from urllib.parse import urlsplit

import model_compatibility as client_model_compat
import factory_settings as deployment_config
from repository_catalog import (
    CatalogError,
    RepositoryCatalog,
    RepositoryLease,
    read_repository_lease_proof,
    stable_digest,
    write_repository_lease_proof,
)


ROOT = Path(__file__).resolve().parent
_DEPLOYMENT_ENV_KEYS = {
    "GO_FACTORY_CONFIG", "GO_FACTORY_INSTANCE_ID", "GO_FACTORY_STATE_ROOT",
    "GO_FACTORY_RUNS_ROOT", "GO_FACTORY_WORKSPACE_ROOT", "GO_FACTORY_DELIVERY_ROOT",
    "GO_FACTORY_SOURCE_ROOT", "GO_FACTORY_TEMP_ROOT",
}
DEPLOYMENT_SETTINGS = (
    deployment_config.load_settings(project_root=ROOT)
    if any(os.environ.get(name) for name in _DEPLOYMENT_ENV_KEYS)
    else None
)
STATE = DEPLOYMENT_SETTINGS.paths.state_root if DEPLOYMENT_SETTINGS else ROOT / ".factory"
RUNS = DEPLOYMENT_SETTINGS.paths.runs_root if DEPLOYMENT_SETTINGS else ROOT / "runs"
SOURCE_ROOT = DEPLOYMENT_SETTINGS.paths.source_root if DEPLOYMENT_SETTINGS else ROOT / "sources"
TEMP_ROOT = DEPLOYMENT_SETTINGS.paths.temp_root if DEPLOYMENT_SETTINGS else ROOT / ".factory" / "temp"
DELIVERY_RUNS_ROOT = Path(
    os.environ.get("GO_FACTORY_RUNS_AGGREGATE_ROOT") or RUNS
).expanduser().resolve()
SCHEMAS = ROOT / "schemas"
STAGE_CONTRACT_PATH = ROOT / "config" / "stage-contract.json"
ALLOWED_TASKS = {"bugfix", "diagnosis"}
ALLOWED_CATEGORIES = {"concurrency", "nil", "slice", "error", "context", "defer", "other"}
WORKFLOW_STATES = {
    "pending",
    "running",
    "paused_dry_run",
    "awaiting_controller_review",
    "awaiting_publication",
    "awaiting_export",
    "accepted",
    "rejected",
    "failed",
}
WORKFLOW_TERMINAL_STATES = {"accepted", "rejected"}
SAFE_ID = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}$")
FULL_GIT_SHA = re.compile(r"^[0-9a-f]{40}$")
CHINESE_TEXT = re.compile(r"[\u3400-\u9fff]")
LEAK_NAME_PATTERNS = ("gold.patch", "solution.patch", "answer.patch", "private_test", "gold_root_cause")
PUBLICATION_POLICY_VERSION = 4
TRAJECTORY_AUDIT_POLICY_VERSION = 4
TRAJECTORY_AUDIT_POLICY_DESCRIPTORS: dict[int, dict[str, Any]] = {
    1: {
        "policy": "trajectory-audit",
        "version": 1,
        "wrapped_test_command_severity": "fatal",
        "masked_test_failure_severity": "fatal",
        "protected_verification_supplements_postchange_test": False,
        "protected_verification_is_required_for_bugfix": False,
    },
    2: {
        "policy": "trajectory-audit",
        "version": 2,
        "wrapped_test_command_severity": "warning",
        "masked_test_failure_severity": "warning",
        "protected_verification_supplements_postchange_test": True,
        "protected_verification_is_required_for_bugfix": True,
        "minimum_target_green_repetitions": 20,
        "required_green_suites": ["target", "unit", "integration", "regression"],
        "candidate_and_protected_tests_must_be_bound": True,
    },
    3: {
        "policy": "trajectory-audit",
        "version": 3,
        "wrapped_test_command_severity": "warning",
        "masked_test_failure_severity": "warning",
        "repeated_source_edit_severity": "warning",
        "protected_verification_supplements_postchange_test": True,
        "protected_verification_is_required_for_bugfix": True,
        "minimum_target_green_repetitions": 20,
        "required_green_suites": ["target", "unit", "integration", "regression"],
        "candidate_and_protected_tests_must_be_bound": True,
        "relay_interval_binding": "recorded_nonnegative",
        "relay_paced_wait_count": "unbounded_nonnegative",
    },
    4: {
        "policy": "trajectory-audit",
        "version": 4,
        "wrapped_test_command_severity": "warning",
        "masked_test_failure_severity": "warning",
        "duplicate_command_without_change_severity": "warning",
        "repeated_source_edit_severity": "warning",
        "protected_verification_supplements_postchange_test": True,
        "protected_verification_is_required_for_bugfix": True,
        "minimum_target_green_repetitions": 20,
        "required_green_suites": ["target", "unit", "integration", "regression"],
        "candidate_and_protected_tests_must_be_bound": True,
        "relay_interval_binding": "recorded_nonnegative",
        "relay_paced_wait_count": "unbounded_nonnegative",
    },
}


def trajectory_audit_policy_descriptor(version: int = TRAJECTORY_AUDIT_POLICY_VERSION) -> dict[str, Any]:
    """Return a detached canonical descriptor for current or historical policy."""
    descriptor = TRAJECTORY_AUDIT_POLICY_DESCRIPTORS.get(version)
    if descriptor is None:
        raise ValueError(f"未知 trajectory audit policy version: {version}")
    return json.loads(json.dumps(descriptor, ensure_ascii=False))


def trajectory_audit_policy_sha256(version: int = TRAJECTORY_AUDIT_POLICY_VERSION) -> str:
    descriptor = trajectory_audit_policy_descriptor(version)
    payload = json.dumps(
        descriptor,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


TRAJECTORY_AUDIT_POLICY_SHA256_BY_VERSION = {
    version: trajectory_audit_policy_sha256(version)
    for version in sorted(TRAJECTORY_AUDIT_POLICY_DESCRIPTORS)
}
TRAJECTORY_AUDIT_POLICY_SHA256 = TRAJECTORY_AUDIT_POLICY_SHA256_BY_VERSION[
    TRAJECTORY_AUDIT_POLICY_VERSION
]
LEGACY_TRAJECTORY_AUDIT_POLICY_V1_SHA256 = (
    TRAJECTORY_AUDIT_POLICY_SHA256_BY_VERSION[1]
)
FIXED_PUBLICATION_REMOTE = "git@github.com:Hulalalalalalalalalalala/Go_task.git"
PUBLICATION_ARCHIVE_SUFFIXES = (
    ".7z", ".bz2", ".docx", ".gz", ".jar", ".pdf", ".pptx", ".rar", ".tar",
    ".tgz", ".war", ".xlsx", ".xz", ".zip",
)
PUBLICATION_FORBIDDEN_PATH_COMPONENTS = {
    ".agents", ".aider", ".codex", ".continue", ".cursor", ".factory", ".git",
    ".windsurf",
}
PUBLICATION_FORBIDDEN_PATH_NAMES = {
    ".aider.conf.yml",
    ".aiderignore",
    ".mcp.json",
    "agents.md",
    "agent-prompt.txt",
    "agent.patch",
    "codex-command.json",
    "controller-review-validation.json",
    "controller-review.json",
    "claude.md",
    "copilot-instructions.md",
    "evidence-index.json",
    "export.json",
    "gate.json",
    "gold.patch",
    "qc-trajectory.jsonl",
    "run.json",
    "task-agent-launch.json",
    "technical-failure-rejection.json",
    "trajectory-audit.json",
    "trajectory.jsonl",
}
PUBLICATION_FORBIDDEN_FILE_SUFFIXES = (".jsonl", ".log")
PUBLICATION_FORBIDDEN_PATH_FRAGMENTS = (
    "agent-prompt", "ai-agent", "ai_agent", "chatgpt", "codex", "controller-review",
    "generator-model", "generator_model", "model-output", "model_output", "prompt-hygiene",
    "task-agent", "task_agent", "token-usage", "token_usage", "trajectory", "transcript",
)

RELAY_BROKER_PATH = "/relay"
RELAY_BROKER_BASE_URL_PLACEHOLDER = "http://127.0.0.1:0" + RELAY_BROKER_PATH
RELAY_BROKER_MAX_REQUEST_BYTES = 64 * 1024 * 1024
RELAY_BROKER_MAX_REQUESTS = 24
RELAY_BROKER_MAX_QUEUED_REQUESTS = 1
RELAY_BROKER_QUEUED_REQUEST_CANCELLED = "queued request cancelled"
RELAY_BROKER_REVIEW_REQUESTS = 16
RELAY_BROKER_HOP_BY_HOP_HEADERS = {
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
    "te", "trailer", "transfer-encoding", "upgrade",
}

# 这些是本工程或常见生成式工具留下的高置信标识。不要裸禁用 ``agent``、
# ``model`` 等普通工程词，否则会误伤 HTTP User-Agent 或领域模型代码。
PUBLICATION_TRACE_MARKERS = {
    "ai_agent": ("ai agent", "ai-agent", "ai_agent"),
    "ai_coding_product": (
        "aider", "amazon q developer", "cline ai", "codeium", "codewhisperer",
        "deepseek", "glm-52-coding", "glm coding", "grok", "kimi assistant", "llama",
        "mistral ai", "qwen coder", "roo code", "tabnine", "trae", "windsurf ai",
    ),
    "anthropic": ("anthropic",),
    "chatgpt": ("chatgpt",),
    "claude": ("claude",),
    "codex": ("codex",),
    "copilot": ("github copilot", "copilot-instructions"),
    "cursor": ("cursor ai", "assisted by cursor", ".cursor/rules"),
    "factory_identity": (
        "go data factory", "go-data-factory", "factory@example.invalid",
    ),
    "gemini": ("gemini",),
    "devin": ("devin",),
    "generated_by_ai": (
        "generated by ai", "ai-generated", "ai generated", "generated with ai",
        "由ai生成", "由 ai 生成", "模型生成",
    ),
    "large_language_model": ("large language model", "language model", "大语言模型", "语言模型"),
    "llm_token": (" llm ", "\nllm ", " llm\n"),
    "model_hub": ("model_hub/",),
    "openai": ("openai",),
    "orchestration_artifact": (
        "agent-prompt", "codex-command", "controller-review", "task-agent",
        "task_agent", "trajectory", "trajectory.jsonl", "trajectory-audit",
        "agent_message", "item.completed", "turn.completed", "token_usage",
        "input_tokens", "output_tokens", "reasoning_tokens",
    ),
    "relay_identity": (
        "super_relay", "super relay", "super_relay_key", "seed-code.bytedance.com",
    ),
    "zh_ai_identity": ("人工智能", "智能体"),
    "zh_prompt_metadata": ("提示词",),
}
PROMPT_ORCHESTRATION_MARKERS = {
    **PUBLICATION_TRACE_MARKERS,
    "automation": ("automation", "automated workflow", "自动化", "自动流程"),
    "audit_control": ("high-quality trace", "可审计", "审计", "高质量轨迹", "轨迹"),
    "controller": ("controller review", "controller-review", "主控制器", "qc"),
    "cli_runtime": (" cli ", "cli ", " cli", "命令行模型"),
    "delivery_metadata": ("交付字段", "交付元数据", "数据交付"),
    "factory_runtime": (".factory", "factory runtime", "工厂"),
    "gold_material": ("gold patch", "gold", "黄金补丁"),
    "harness": ("harness",),
    "one_shot_metadata": (
        "唯一一次会话", "唯一一条用户提示", "不会追问", "不会补充", "不会重试",
        "重试上下文", "one-shot prompt", "one shot prompt", "single-shot prompt",
        "单轮提示", "单次提示",
    ),
    "tested_model": ("被测模型", "待测模型"),
    "private_evaluation": ("私有测试", "隐藏测试"),
    "sample_metadata": ("本样本", "样本唯一",),
}
OPAQUE_AGENT_PROMPT_MAX_CHARS = 600
OPAQUE_AGENT_PROMPT_FORBIDDEN = {
    "git_material": re.compile(r"(?i)(?:\bgit\b|\bcommit\b|\bsha(?:-?256)?\b|\bdiff\b|\bpatch\b|提交(?:历史|记录)?|分支|版本历史)"),
    "test_material": re.compile(r"(?i)(?:\bgo\s+test\b|\bTest[A-Z][A-Za-z0-9_]*\b|_test\.go\b|测试|用例|断言|回归|集成检查|单元检查)"),
    "implementation_locator": re.compile(
        r"(?i)(?:\.go\b|`[^`]+`|文件|函数|方法|第\s*\d+\s*行|"
        r"(?:[a-z_][a-z0-9_.-]*[/\\]){1,}[a-z_][a-z0-9_.-]*|[a-z]:[/\\])"
    ),
    "answer_hint": re.compile(r"(?:根因|原因是|问题在于|解法|解决方案|应当改为|应该改为|需要将.+(?:改为|替换为)|通过.+(?:即可|来修复))"),
    "workflow_instruction": re.compile(r"(?:开发要求|修改前|完成后运行|逐条|原样执行|最终回复|不要修改测试|只修改生产代码)"),
}
UNSAFE_FORMAT_CHARACTERS = {
    "\u061c", "\u200b", "\u200c", "\u200d", "\u200e", "\u200f",
    "\u202a", "\u202b", "\u202c", "\u202d", "\u202e",
    "\u2060", "\u2061", "\u2062", "\u2063", "\u2064",
    "\u2066", "\u2067", "\u2068", "\u2069", "\ufeff",
}
CONTROLLER_REVIEW_DIMENSIONS = (
    "task_understanding",
    "causal_diagnosis",
    "evidence_driven_process",
    "scope_and_patch_quality",
    "verification_relevance",
    "final_response_accuracy",
    "no_shortcuts_or_omissions",
    "overall_trajectory_coherence",
)
DELIVERY_TABLE_HEADERS = [
    "Sample_id",
    "Bug_id",
    "session_id",
    "Task_type",
    "Bug_category",
    "repo + setup",
    "唯一性判断",
    "go_version",
    "repro_determinism",
    "user_query",
    "trajectory",
    "verify_cmds",
    "gold_root_cause",
    "gold_patch",
    "success_criteria",
    "verify_result",
    "harness",
    "generator_model",
]
FORMAL_DELIVERY_WORKBOOK_NAME = "Goleta-Go 专项数据生产.xlsx"
INTERNAL_DELIVERY_WORKBOOK_NAME = "审核通过.xlsx"
DELIVERY_TRAJECTORY_SUFFIX = "_trajectory.jsonl"


class FactoryError(RuntimeError):
    pass


def utc_now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="milliseconds")


def load_json(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise FactoryError(f"文件不存在: {path}") from exc
    except json.JSONDecodeError as exc:
        raise FactoryError(f"JSON 无法解析: {path}: {exc}") from exc
    if not isinstance(value, dict):
        raise FactoryError(f"JSON 顶层必须是对象: {path}")
    return value


def load_defaults() -> dict[str, Any]:
    defaults = load_json(ROOT / "config" / "default.json")
    if DEPLOYMENT_SETTINGS is None:
        return defaults
    defaults["runtime_profile"] = DEPLOYMENT_SETTINGS.runtime.effective
    defaults["task_workspace_root"] = str(DEPLOYMENT_SETTINGS.paths.workspace_root)
    defaults["delivery_root"] = str(DEPLOYMENT_SETTINGS.paths.delivery_root)
    publication = defaults.get("publication")
    if not isinstance(publication, dict):
        publication = {}
    defaults["publication"] = {
        **publication,
        "remote": DEPLOYMENT_SETTINGS.publication.remote,
    }
    return defaults


def load_stage_contract() -> dict[str, Any]:
    contract = load_json(STAGE_CONTRACT_PATH)
    allowed = contract.get("owner_values")
    flows = contract.get("flows")
    if allowed != ["script", "controller", "task_agent"] or not isinstance(flows, dict):
        raise FactoryError("阶段契约无效：owner_values 必须恰好为 script、controller 与 task_agent")
    seen: set[tuple[str, str]] = set()
    for flow, phases in flows.items():
        if not isinstance(phases, list) or not phases:
            raise FactoryError(f"阶段契约无效：{flow} 必须是非空数组")
        for phase in phases:
            if not isinstance(phase, dict):
                raise FactoryError(f"阶段契约无效：{flow} 中存在非对象阶段")
            name = phase.get("stage")
            owner = phase.get("owner")
            if not isinstance(name, str) or not name or owner not in allowed:
                raise FactoryError(f"阶段契约无效：{flow} 中的阶段缺少唯一合法 owner")
            key = (str(flow), name)
            if key in seen:
                raise FactoryError(f"阶段契约无效：重复阶段 {flow}/{name}")
            seen.add(key)
    return contract


def stage_definition(flow: str, stage: str) -> dict[str, Any]:
    phases = (load_stage_contract().get("flows") or {}).get(flow)
    if not isinstance(phases, list):
        raise FactoryError(f"阶段契约不存在 flow={flow}")
    for phase in phases:
        if phase.get("stage") == stage:
            return phase
    raise FactoryError(f"阶段契约不存在 stage={flow}/{stage}")


def stage_owner(flow: str, stage: str) -> str:
    return str(stage_definition(flow, stage)["owner"])


def write_phase_artifact(
    path: Path,
    *,
    flow: str,
    stage: str,
    status: str,
    started_at: str,
    **fields: Any,
) -> dict[str, Any]:
    record = {
        "schema_version": 1,
        "flow": flow,
        "stage": stage,
        "owner": stage_owner(flow, stage),
        "status": status,
        "started_at": started_at,
        "updated_at": utc_now(),
        **fields,
    }
    write_json(path, record)
    return record


def phase_artifact_valid(path: Path, flow: str, stage: str, *, status: str = "completed") -> bool:
    if (
        not os.path.lexists(str(path))
        or not path.is_file()
        or is_link_or_reparse(path)
    ):
        return False
    try:
        record = load_json(path)
    except FactoryError:
        return False
    return (
        record.get("flow") == flow
        and record.get("stage") == stage
        and record.get("owner") == stage_owner(flow, stage)
        and record.get("status") == status
    )


def write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, raw_temp = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=path.parent,
    )
    temp = Path(raw_temp)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(value, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        for attempt in range(20):
            try:
                os.replace(temp, path)
                break
            except PermissionError:
                if os.name != "nt" or attempt == 19:
                    raise
                # Windows may briefly deny two concurrent ReplaceFile-style
                # operations on the same destination. Every writer owns a
                # distinct temporary file, so a short bounded retry is safe.
                time.sleep(0.005)
        if os.name != "nt":
            directory_fd = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
    finally:
        if temp.exists():
            temp.unlink()


def workflow_state_fields(workflow_state: str) -> dict[str, Any]:
    """Return the single authoritative workflow meaning for a persisted result."""
    if workflow_state not in WORKFLOW_STATES:
        raise FactoryError(f"未知 workflow_state: {workflow_state}")
    if workflow_state in {"awaiting_publication", "awaiting_export", "accepted"}:
        decision: str | None = "accepted"
    elif workflow_state == "rejected":
        decision = "rejected"
    else:
        decision = None
    terminal = workflow_state in WORKFLOW_TERMINAL_STATES
    return {
        "workflow_state": workflow_state,
        "workflow_terminal": terminal,
        "workflow_complete": terminal,
        "decision": decision,
        "eligible_for_final_dataset": workflow_state == "accepted",
        "awaiting_controller_review": workflow_state == "awaiting_controller_review",
        "awaiting_publication": workflow_state == "awaiting_publication",
        "awaiting_export": workflow_state == "awaiting_export",
    }


def require_workflow_state(result: dict[str, Any]) -> str:
    """Validate that compatibility fields agree with the authoritative state."""
    workflow_state = result.get("workflow_state")
    if not isinstance(workflow_state, str) or workflow_state not in WORKFLOW_STATES:
        raise FactoryError("流水线结果缺少合法 workflow_state")
    expected = workflow_state_fields(workflow_state)
    for key, value in expected.items():
        if key in result and result.get(key) != value:
            raise FactoryError(
                f"流水线结果的 {key} 与 workflow_state={workflow_state} 矛盾"
            )
    return workflow_state


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


VOLATILE_ATTESTATION_KEYS = {
    "created_at", "updated_at", "started_at", "finished_at", "gated_at",
    "audited_at", "verified_at", "duration_seconds",
}


def stable_attestation_value(item: Any) -> Any:
    if isinstance(item, dict):
        return {
            key: stable_attestation_value(child)
            for key, child in sorted(item.items())
            if key not in VOLATILE_ATTESTATION_KEYS
        }
    if isinstance(item, list):
        return [stable_attestation_value(child) for child in item]
    return item


def semantic_json_sha256(path: Path) -> str:
    """对 JSON 验收产物计算排除时间戳后的稳定摘要。"""
    return manifest_fingerprint(stable_attestation_value(load_json(path)))


def manifest_fingerprint(data: dict[str, Any]) -> str:
    payload = json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def repository_catalog_database() -> Path:
    """Resolve the one catalog database below the shared state root."""
    state = STATE.expanduser().resolve(strict=False)
    configured = os.environ.get("GO_FACTORY_DATABASE_PATH")
    database = (
        Path(configured.strip()).expanduser()
        if isinstance(configured, str) and configured.strip()
        else state / "control.sqlite3"
    )
    if not database.is_absolute():
        raise FactoryError("GO_FACTORY_DATABASE_PATH 必须是绝对路径")
    database = database.resolve(strict=False)
    if database == state or not database.is_relative_to(state):
        raise FactoryError("repository catalog 必须位于共享 STATE 内")
    return database


def repository_campaign_policy_enabled() -> bool:
    policy = load_defaults().get("source_policy")
    return bool(
        isinstance(policy, dict)
        and policy.get("repository_claim_scope") == "campaign"
        and policy.get("require_repository_campaign_binding") is True
    )


def current_repository_lease_owner(expected_owner: str | None = None) -> str:
    environment_owner = os.environ.get("GO_FACTORY_INSTANCE_ID")
    owner = expected_owner or environment_owner
    if not isinstance(owner, str) or not SAFE_ID.fullmatch(owner):
        raise FactoryError("生产 repository campaign 缺少合法 GO_FACTORY_INSTANCE_ID slot 身份")
    if environment_owner is not None and environment_owner != owner:
        raise FactoryError("worker 请求的 repository owner 与当前 slot 身份不一致")
    return owner


def repository_lease_proof_path(owner: str) -> Path:
    owner = current_repository_lease_owner(owner)
    root = (STATE / "repository-leases").expanduser().resolve(strict=False)
    path = root / f"{owner}.json"
    if path.parent != root:
        raise FactoryError("repository lease proof 路径越界")
    return path


def verify_repository_campaign_lease(
    data: dict[str, Any],
    *,
    expected_owner: str | None = None,
) -> dict[str, Any] | None:
    """Bind a production manifest to the current slot's live catalog capability."""
    if not repository_campaign_policy_enabled():
        return None
    owner = current_repository_lease_owner(expected_owner)
    proof_path = repository_lease_proof_path(owner)
    database = repository_catalog_database()
    try:
        lease = read_repository_lease_proof(proof_path, expected_owner=owner)
        catalog = RepositoryCatalog(database)
        errors = catalog.manifest_claim_errors(
            data, lease=lease, expected_owner=owner
        )
        if errors:
            raise CatalogError("; ".join(errors))
        repository = catalog.verify_lease(lease)
        source = data.get("source") if isinstance(data.get("source"), dict) else {}
        candidate = next(
            (
                item for item in catalog.candidates(lease.repo_key)
                if item.get("fix_sha") == source.get("fix_commit")
                and item.get("base_sha") == source.get("base_commit")
            ),
            None,
        )
        if candidate is None:
            raise CatalogError("manifest 未绑定冻结 candidate")
    except (CatalogError, OSError) as exc:
        raise FactoryError(f"repository campaign lease 门禁未通过: {exc}") from exc
    return {
        "schema_version": 1,
        "verified": True,
        "repo_key": lease.repo_key,
        "canonical_url": lease.canonical_url,
        "campaign_id": lease.campaign_id,
        "owner": lease.owner,
        "fencing_token": lease.fencing_token,
        "lease_expires_at": repository.get("lease_expires_at"),
        "lease_token_sha256": hashlib.sha256(
            lease.lease_token.encode("ascii")
        ).hexdigest(),
        "proof_path": str(proof_path),
        "proof_sha256": sha256_file(proof_path),
        "catalog_database": str(database),
        "scan_head_sha": repository.get("scan_head_sha"),
        "scan_scope_sha256": repository.get("scan_scope_sha256"),
        "candidate_sha256": stable_digest(candidate),
        "fix_commit": candidate.get("fix_sha"),
        "base_commit": candidate.get("base_sha"),
    }


def repository_campaign_lease_errors(data: dict[str, Any]) -> list[str]:
    try:
        verify_repository_campaign_lease(data)
    except FactoryError as exc:
        return [str(exc)]
    return []


def heartbeat_repository_campaign_lease(
    data: dict[str, Any],
    *,
    expected_owner: str,
    lease_seconds: int = 3600,
) -> dict[str, Any] | None:
    """Renew the same capability without rotating token/fence, then re-verify manifest."""
    if not repository_campaign_policy_enabled():
        return None
    owner = current_repository_lease_owner(expected_owner)
    proof_path = repository_lease_proof_path(owner)
    try:
        lease = read_repository_lease_proof(proof_path, expected_owner=owner)
        renewed = RepositoryCatalog(repository_catalog_database()).heartbeat(
            lease, lease_seconds=lease_seconds
        )
        write_repository_lease_proof(proof_path, renewed)
    except (CatalogError, OSError) as exc:
        raise FactoryError(f"repository campaign heartbeat 失败: {exc}") from exc
    return verify_repository_campaign_lease(data, expected_owner=owner)


def preparation_fingerprint(data: dict[str, Any]) -> str:
    """只绑定会改变来源快照、公开测试、校准命令或 runner 的输入。"""
    selected = {
        key: data.get(key)
        for key in (
            "sample_id", "bug_id", "task_type", "bug_category", "source", "go_version", "reproduction", "runner"
        )
    }
    return manifest_fingerprint(selected)


def queue_connection() -> sqlite3.Connection:
    STATE.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(STATE / "queue.sqlite3", timeout=30)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS jobs (
            sample_id TEXT PRIMARY KEY,
            bug_id TEXT NOT NULL,
            task_type TEXT NOT NULL,
            manifest_path TEXT NOT NULL,
            status TEXT NOT NULL,
            attempts INTEGER NOT NULL DEFAULT 0,
            updated_at TEXT NOT NULL,
            last_error TEXT,
            last_result TEXT
        )
        """
    )
    job_columns = {
        str(row[1]) for row in connection.execute("PRAGMA table_info(jobs)").fetchall()
    }
    for column, declaration in (
        ("worker_id", "TEXT"),
        ("lease_token", "TEXT"),
        ("lease_expires_at", "REAL"),
        ("fencing_token", "INTEGER NOT NULL DEFAULT 0"),
        ("heartbeat_at", "REAL"),
        ("resume_required", "INTEGER NOT NULL DEFAULT 0"),
        ("repository_repo_key", "TEXT"),
        ("repository_campaign_id", "TEXT"),
        ("repository_enqueued_owner", "TEXT"),
        ("repository_enqueued_fencing_token", "INTEGER"),
        ("repository_enqueued_token_sha256", "TEXT"),
        ("repository_claim_owner", "TEXT"),
        ("repository_claim_fencing_token", "INTEGER"),
        ("repository_claim_token_sha256", "TEXT"),
    ):
        if column not in job_columns:
            connection.execute(f"ALTER TABLE jobs ADD COLUMN {column} {declaration}")
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS task_agent_launches (
            sample_id TEXT NOT NULL,
            role TEXT NOT NULL CHECK(role = 'task_agent'),
            manifest_sha256 TEXT NOT NULL,
            run_id TEXT NOT NULL UNIQUE,
            prompt_sha256 TEXT NOT NULL,
            command_sha256 TEXT NOT NULL,
            command_template_sha256 TEXT,
            prompt_count INTEGER NOT NULL CHECK(prompt_count = 1),
            exec_count INTEGER NOT NULL CHECK(exec_count = 1),
            workspace_before_sha256 TEXT NOT NULL,
            status TEXT NOT NULL,
            committed_at TEXT NOT NULL,
            started_at TEXT,
            finished_at TEXT,
            returncode INTEGER,
            timed_out INTEGER,
            error TEXT,
            PRIMARY KEY(sample_id, run_id)
        )
        """
    )
    launch_table_info = connection.execute(
        "PRAGMA table_info(task_agent_launches)"
    ).fetchall()
    launch_primary_key = [
        str(row[1])
        for row in sorted(launch_table_info, key=lambda row: int(row[5]))
        if int(row[5]) > 0
    ]
    if launch_primary_key == ["sample_id"]:
        # Older databases enforced one launch for the lifetime of a sample.  Keep
        # that immutable row, but migrate the key so a controller-authorized fresh
        # run can be recorded after the previous run has been fully gated/rejected.
        connection.execute("ALTER TABLE task_agent_launches RENAME TO task_agent_launches_legacy")
        connection.execute(
            """
            CREATE TABLE task_agent_launches (
                sample_id TEXT NOT NULL,
                role TEXT NOT NULL CHECK(role = 'task_agent'),
                manifest_sha256 TEXT NOT NULL,
                run_id TEXT NOT NULL UNIQUE,
                prompt_sha256 TEXT NOT NULL,
                command_sha256 TEXT NOT NULL,
                command_template_sha256 TEXT,
                prompt_count INTEGER NOT NULL CHECK(prompt_count = 1),
                exec_count INTEGER NOT NULL CHECK(exec_count = 1),
                workspace_before_sha256 TEXT NOT NULL,
                status TEXT NOT NULL,
                committed_at TEXT NOT NULL,
                started_at TEXT,
                finished_at TEXT,
                returncode INTEGER,
                timed_out INTEGER,
                error TEXT,
                PRIMARY KEY(sample_id, run_id)
            )
            """
        )
        legacy_columns = {
            str(row[1])
            for row in connection.execute("PRAGMA table_info(task_agent_launches_legacy)").fetchall()
        }
        template_value = "command_template_sha256" if "command_template_sha256" in legacy_columns else "NULL"
        connection.execute(
            f"""
            INSERT INTO task_agent_launches(
                sample_id, role, manifest_sha256, run_id, prompt_sha256, command_sha256,
                command_template_sha256, prompt_count, exec_count, workspace_before_sha256,
                status, committed_at, started_at, finished_at, returncode, timed_out, error
            )
            SELECT sample_id, role, manifest_sha256, run_id, prompt_sha256, command_sha256,
                   {template_value}, prompt_count, exec_count, workspace_before_sha256,
                   status, committed_at, started_at, finished_at, returncode, timed_out, error
            FROM task_agent_launches_legacy
            """
        )
        connection.execute("DROP TABLE task_agent_launches_legacy")
    launch_columns = {
        str(row[1])
        for row in connection.execute("PRAGMA table_info(task_agent_launches)").fetchall()
    }
    if "command_template_sha256" not in launch_columns:
        # Existing in-flight/completed launches keep NULL and are verified through
        # the independently committed prepared-artifact binding in the audit.
        connection.execute(
            "ALTER TABLE task_agent_launches ADD COLUMN command_template_sha256 TEXT"
        )
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS task_agent_prepared_runs (
            sample_id TEXT NOT NULL,
            run_id TEXT NOT NULL,
            input_manifest_sha256 TEXT NOT NULL,
            preparation_sha256 TEXT NOT NULL,
            prompt_sha256 TEXT NOT NULL,
            prompt_policy_sha256 TEXT NOT NULL,
            workspace_manifest_sha256 TEXT NOT NULL,
            git_metadata_sha256 TEXT NOT NULL,
            prepared_artifacts_sha256 TEXT NOT NULL,
            isolation_profile_sha256 TEXT NOT NULL,
            withheld_test_contract_sha256 TEXT NOT NULL,
            committed_at TEXT NOT NULL,
            PRIMARY KEY(sample_id, run_id)
        )
        """
    )
    prepared_columns = {
        str(row[1])
        for row in connection.execute("PRAGMA table_info(task_agent_prepared_runs)").fetchall()
    }
    if "withheld_test_contract_sha256" not in prepared_columns:
        connection.execute(
            "ALTER TABLE task_agent_prepared_runs "
            "ADD COLUMN withheld_test_contract_sha256 TEXT"
        )
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS task_agent_outputs (
            sample_id TEXT NOT NULL,
            run_id TEXT NOT NULL,
            trajectory_sha256 TEXT NOT NULL,
            trajectory_bytes INTEGER NOT NULL,
            stderr_sha256 TEXT NOT NULL,
            stderr_bytes INTEGER NOT NULL,
            final_sha256 TEXT NOT NULL,
            final_bytes INTEGER NOT NULL,
            events_sha256 TEXT,
            events_bytes INTEGER,
            committed_at TEXT NOT NULL,
            PRIMARY KEY(sample_id, run_id)
        )
        """
    )
    output_columns = {
        str(row[1])
        for row in connection.execute("PRAGMA table_info(task_agent_outputs)").fetchall()
    }
    if "events_sha256" not in output_columns:
        connection.execute("ALTER TABLE task_agent_outputs ADD COLUMN events_sha256 TEXT")
    if "events_bytes" not in output_columns:
        connection.execute("ALTER TABLE task_agent_outputs ADD COLUMN events_bytes INTEGER")
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS publication_jobs (
            sample_id TEXT NOT NULL,
            run_id TEXT NOT NULL,
            status TEXT NOT NULL,
            gate_sha256 TEXT NOT NULL,
            submission_audit_sha256 TEXT NOT NULL,
            review_validation_sha256 TEXT NOT NULL,
            verify_sha256 TEXT NOT NULL,
            candidate_manifest_sha256 TEXT NOT NULL,
            publication_manifest_sha256 TEXT,
            public_test_bundle_sha256 TEXT,
            input_manifest_sha256 TEXT,
            source_allowlist_sha256 TEXT,
            policy_sha256 TEXT NOT NULL,
            public_manifest_sha256 TEXT,
            remote_url TEXT,
            branch_name TEXT,
            commit_sha TEXT,
            tree_sha TEXT,
            push_intent_sha256 TEXT,
            push_receipt_sha256 TEXT,
            remote_manifest_sha256 TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            error TEXT,
            PRIMARY KEY(sample_id, run_id)
        )
        """
    )
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS resource_leases (
            resource TEXT NOT NULL,
            slot INTEGER NOT NULL,
            owner TEXT NOT NULL UNIQUE,
            leased_at REAL NOT NULL,
            lease_expires_at REAL NOT NULL,
            PRIMARY KEY(resource, slot)
        )
        """
    )
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS resource_rate_limits (
            resource TEXT PRIMARY KEY,
            next_allowed_at REAL NOT NULL,
            updated_at REAL NOT NULL
        )
        """
    )
    publication_columns = {
        str(row[1])
        for row in connection.execute("PRAGMA table_info(publication_jobs)").fetchall()
    }
    for column in (
        "input_manifest_sha256", "source_allowlist_sha256",
        "publication_manifest_sha256", "public_test_bundle_sha256",
        "remote_url", "branch_name", "commit_sha", "tree_sha",
        "push_intent_sha256", "push_receipt_sha256", "remote_manifest_sha256",
    ):
        if column not in publication_columns:
            connection.execute(f"ALTER TABLE publication_jobs ADD COLUMN {column} TEXT")
    connection.commit()
    return connection


def task_agent_launch(sample_id: str, run_id: str | None = None) -> dict[str, Any] | None:
    """读取指定 run 的一次性调用账本；省略 run_id 时返回最近一次。"""
    connection = queue_connection()
    try:
        sample_id = validated_id(sample_id, "sample_id")
        if run_id is None:
            row = connection.execute(
                """
                SELECT * FROM task_agent_launches
                WHERE sample_id = ?
                ORDER BY committed_at DESC, run_id DESC
                LIMIT 1
                """,
                (sample_id,),
            ).fetchone()
        else:
            row = connection.execute(
                "SELECT * FROM task_agent_launches WHERE sample_id = ? AND run_id = ?",
                (sample_id, validated_id(run_id, "run_id")),
            ).fetchone()
        return dict(row) if row is not None else None
    finally:
        connection.close()


def task_agent_resource_policy() -> dict[str, int]:
    configured = load_defaults().get("concurrency")
    policy = configured if isinstance(configured, dict) else {}
    slots_value = os.environ.get("GO_FACTORY_TASK_AGENT_SLOTS")
    cooldown_value = os.environ.get("GO_FACTORY_TASK_AGENT_LAUNCH_COOLDOWN_SECONDS")
    grace_value = os.environ.get("GO_FACTORY_TASK_AGENT_LEASE_GRACE_SECONDS")
    try:
        slots = int(slots_value if slots_value is not None else policy.get("task_agent_slots", 5))
        cooldown = int(
            cooldown_value
            if cooldown_value is not None
            else policy.get("task_agent_launch_cooldown_seconds", 0)
        )
        grace = int(
            grace_value
            if grace_value is not None
            else policy.get("task_agent_lease_grace_seconds", 300)
        )
    except (TypeError, ValueError) as exc:
        raise FactoryError("Task Agent 全局并发配置必须是整数") from exc
    if not 1 <= slots <= 32 or not 0 <= cooldown <= 3600 or not 30 <= grace <= 86400:
        raise FactoryError("Task Agent 全局并发、冷却或租约宽限配置超出安全范围")
    return {"slots": slots, "cooldown_seconds": cooldown, "lease_grace_seconds": grace}


def relay_request_interval_seconds(defaults: dict[str, Any] | None = None) -> int:
    """Return the optional gap between requests inside one relay session."""
    configured = (load_defaults() if defaults is None else defaults).get("concurrency")
    policy = configured if isinstance(configured, dict) else {}
    raw = os.environ.get("GO_FACTORY_RELAY_REQUEST_INTERVAL_SECONDS")
    try:
        interval = int(
            raw if raw is not None else policy.get("relay_request_interval_seconds", 0)
        )
    except (TypeError, ValueError) as exc:
        raise FactoryError("Relay 上游请求间隔必须是整数") from exc
    if not 0 <= interval <= 120:
        raise FactoryError("Relay 会话内请求间隔必须在 0 到 120 秒之间")
    return interval


def acquire_task_agent_resource_lease(
    owner: str,
    *,
    execution_timeout_seconds: int,
    wait_seconds: int | None = None,
) -> dict[str, Any]:
    """Acquire one bounded CLI capacity slot; independent sessions do not queue by default."""
    owner = validated_id(owner, "task_agent_resource_owner")
    policy = task_agent_resource_policy()
    maximum_wait = (
        int(os.environ.get("GO_FACTORY_TASK_AGENT_SLOT_WAIT_SECONDS", "0"))
        if wait_seconds is None
        else wait_seconds
    )
    if maximum_wait < 0 or maximum_wait > 86400:
        raise FactoryError("Task Agent slot wait 超出安全范围")
    deadline = time.monotonic() + maximum_wait
    while True:
        now = time.time()
        connection = queue_connection()
        try:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                "DELETE FROM resource_leases WHERE resource='task_agent' AND lease_expires_at<=?",
                (now,),
            )
            existing = connection.execute(
                "SELECT * FROM resource_leases WHERE resource='task_agent' AND owner=?",
                (owner,),
            ).fetchone()
            if existing is not None:
                connection.rollback()
                raise FactoryError("同一 run 已持有 Task Agent 全局资源租约")
            if policy["cooldown_seconds"] > 0:
                limiter = connection.execute(
                    "SELECT next_allowed_at FROM resource_rate_limits WHERE resource='task_agent_launch'"
                ).fetchone()
                next_allowed_at = (
                    float(limiter["next_allowed_at"]) if limiter is not None else 0.0
                )
            else:
                # Zero cooldown means sessions launch independently; stale rows
                # from older deployments must not serialize the current slots.
                next_allowed_at = 0.0
            occupied = {
                int(row["slot"])
                for row in connection.execute(
                    "SELECT slot FROM resource_leases WHERE resource='task_agent'"
                )
            }
            available = next(
                (slot for slot in range(policy["slots"]) if slot not in occupied),
                None,
            )
            if available is not None and now >= next_allowed_at:
                expires = now + execution_timeout_seconds + policy["lease_grace_seconds"]
                connection.execute(
                    """
                    INSERT INTO resource_leases(resource, slot, owner, leased_at, lease_expires_at)
                    VALUES ('task_agent', ?, ?, ?, ?)
                    """,
                    (available, owner, now, expires),
                )
                connection.execute(
                    """
                    INSERT INTO resource_rate_limits(resource, next_allowed_at, updated_at)
                    VALUES ('task_agent_launch', ?, ?)
                    ON CONFLICT(resource) DO UPDATE SET
                        next_allowed_at=excluded.next_allowed_at,
                        updated_at=excluded.updated_at
                    """,
                    (now + policy["cooldown_seconds"], now),
                )
                connection.commit()
                return {
                    "resource": "task_agent",
                    "slot": available,
                    "owner": owner,
                    "leased_at": now,
                    "lease_expires_at": expires,
                    "slot_count": policy["slots"],
                    "launch_cooldown_seconds": policy["cooldown_seconds"],
                }
            connection.rollback()
        finally:
            connection.close()
        if time.monotonic() >= deadline:
            raise FactoryError("Task Agent 全局并发额度暂不可用；本 run 尚未消费 CLI 调用权")
        time.sleep(0.25)


def release_resource_lease(lease: dict[str, Any]) -> None:
    connection = queue_connection()
    try:
        connection.execute("BEGIN IMMEDIATE")
        cursor = connection.execute(
            "DELETE FROM resource_leases WHERE resource=? AND slot=? AND owner=?",
            (lease.get("resource"), lease.get("slot"), lease.get("owner")),
        )
        if cursor.rowcount != 1:
            connection.rollback()
            raise FactoryError("全局资源租约已丢失或被替换")
        connection.commit()
    finally:
        connection.close()


def acquire_bounded_resource_lease(
    resource: str,
    owner: str,
    *,
    slot_count: int,
    lease_seconds: int,
    wait_seconds: int,
) -> dict[str, Any]:
    """获取一个跨进程共享的有界资源槽。"""
    resource = validated_id(resource, "resource")
    owner = validated_id(owner, "resource_owner")
    if not 1 <= slot_count <= 256:
        raise FactoryError("全局资源槽数必须在 1 到 256 之间")
    if not 30 <= lease_seconds <= 172800 or not 0 <= wait_seconds <= 86400:
        raise FactoryError("全局资源租约参数无效")
    deadline = time.monotonic() + wait_seconds
    while True:
        now = time.time()
        connection = queue_connection()
        try:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                "DELETE FROM resource_leases WHERE resource=? AND lease_expires_at<=?",
                (resource, now),
            )
            existing = connection.execute(
                "SELECT 1 FROM resource_leases WHERE resource=? AND owner=?",
                (resource, owner),
            ).fetchone()
            if existing is not None:
                connection.rollback()
                raise FactoryError(f"同一 owner 已持有全局资源 {resource} 的租约")
            occupied = {
                int(row["slot"])
                for row in connection.execute(
                    "SELECT slot FROM resource_leases WHERE resource=?",
                    (resource,),
                )
            }
            available = next(
                (slot for slot in range(slot_count) if slot not in occupied),
                None,
            )
            if available is not None:
                expires = now + lease_seconds
                connection.execute(
                    """
                    INSERT INTO resource_leases(resource, slot, owner, leased_at, lease_expires_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (resource, available, owner, now, expires),
                )
                connection.commit()
                return {
                    "resource": resource,
                    "slot": available,
                    "owner": owner,
                    "leased_at": now,
                    "lease_expires_at": expires,
                    "slot_count": slot_count,
                }
            connection.rollback()
        finally:
            connection.close()
        if time.monotonic() >= deadline:
            raise FactoryError(f"全局资源 {resource} 在等待窗口内不可用")
        time.sleep(0.1)


def docker_resource_policy() -> dict[str, int]:
    configured = load_defaults().get("concurrency")
    policy = configured if isinstance(configured, dict) else {}
    deployed_slots = (
        DEPLOYMENT_SETTINGS.concurrency.docker_slots
        if DEPLOYMENT_SETTINGS is not None
        else policy.get("docker_slots", 5)
    )
    slots_value = os.environ.get("GO_FACTORY_DOCKER_SLOTS")
    grace_value = os.environ.get("GO_FACTORY_DOCKER_LEASE_GRACE_SECONDS")
    try:
        slots = int(slots_value if slots_value not in {None, ""} else deployed_slots)
        grace = int(grace_value if grace_value not in {None, ""} else 60)
    except (TypeError, ValueError) as exc:
        raise FactoryError("Docker 全局并发配置必须是整数") from exc
    if not 1 <= slots <= 256 or not 30 <= grace <= 86400:
        raise FactoryError("Docker 全局并发或租约宽限配置超出安全范围")
    return {"slots": slots, "lease_grace_seconds": grace}


def acquire_docker_resource_lease(
    owner: str,
    *,
    execution_timeout_seconds: int,
    wait_seconds: int | None = None,
) -> dict[str, Any]:
    policy = docker_resource_policy()
    try:
        maximum_wait = (
            int(os.environ.get("GO_FACTORY_DOCKER_SLOT_WAIT_SECONDS", "3600"))
            if wait_seconds is None
            else int(wait_seconds)
        )
    except (TypeError, ValueError) as exc:
        raise FactoryError("Docker 资源槽等待时间必须是整数") from exc
    if not 1 <= execution_timeout_seconds <= 86400:
        raise FactoryError("Docker 命令超时必须在 1 到 86400 秒之间")
    return acquire_bounded_resource_lease(
        "docker",
        owner,
        slot_count=policy["slots"],
        lease_seconds=execution_timeout_seconds + policy["lease_grace_seconds"],
        wait_seconds=maximum_wait,
    )


def acquire_serial_resource_lease(
    resource: str,
    owner: str,
    *,
    lease_seconds: int = 600,
    wait_seconds: int = 600,
) -> dict[str, Any]:
    resource = validated_id(resource, "resource")
    owner = validated_id(owner, "resource_owner")
    if lease_seconds < 30 or wait_seconds < 0:
        raise FactoryError("串行资源租约参数无效")
    deadline = time.monotonic() + wait_seconds
    while True:
        now = time.time()
        connection = queue_connection()
        try:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                "DELETE FROM resource_leases WHERE resource=? AND lease_expires_at<=?",
                (resource, now),
            )
            try:
                connection.execute(
                    """
                    INSERT INTO resource_leases(resource, slot, owner, leased_at, lease_expires_at)
                    VALUES (?, 0, ?, ?, ?)
                    """,
                    (resource, owner, now, now + lease_seconds),
                )
            except sqlite3.IntegrityError:
                connection.rollback()
            else:
                connection.commit()
                return {
                    "resource": resource,
                    "slot": 0,
                    "owner": owner,
                    "leased_at": now,
                    "lease_expires_at": now + lease_seconds,
                }
        finally:
            connection.close()
        if time.monotonic() >= deadline:
            raise FactoryError(f"全局资源 {resource} 在等待窗口内不可用")
        time.sleep(0.1)


def prepared_task_attestation(sample_id: str, run_id: str) -> dict[str, Any] | None:
    connection = queue_connection()
    try:
        row = connection.execute(
            """
            SELECT * FROM task_agent_prepared_runs
            WHERE sample_id = ? AND run_id = ?
            """,
            (validated_id(sample_id, "sample_id"), validated_id(run_id, "run_id")),
        ).fetchone()
        return dict(row) if row is not None else None
    finally:
        connection.close()


def commit_prepared_task_attestation(
    data: dict[str, Any],
    run_dir: Path,
    metadata: dict[str, Any],
) -> dict[str, Any]:
    isolation = metadata.get("isolation") if isinstance(metadata.get("isolation"), dict) else {}
    artifacts = (
        metadata.get("prepared_artifact_sha256")
        if isinstance(metadata.get("prepared_artifact_sha256"), dict)
        else {}
    )
    record = {
        "sample_id": validated_id(data["sample_id"], "sample_id"),
        "run_id": validated_id(run_dir.name, "run_id"),
        "input_manifest_sha256": str(metadata.get("input_manifest_sha256") or ""),
        "preparation_sha256": str(metadata.get("preparation_sha256") or ""),
        "prompt_sha256": str(metadata.get("prompt_sha256") or ""),
        "prompt_policy_sha256": str(metadata.get("prompt_hygiene_policy_sha256") or ""),
        "workspace_manifest_sha256": str(metadata.get("workspace_manifest_before_sha256") or ""),
        "git_metadata_sha256": str(metadata.get("git_metadata_before_sha256") or ""),
        "prepared_artifacts_sha256": manifest_fingerprint(artifacts),
        "isolation_profile_sha256": str(isolation.get("profile_sha256") or ""),
        "withheld_test_contract_sha256": str(
            metadata.get("withheld_test_contract_sha256") or ""
        ),
        "committed_at": utc_now(),
    }
    if not all(record[key] for key in record if key not in {"committed_at"}):
        raise FactoryError("prepared run 独立证明字段不完整")
    connection = queue_connection()
    try:
        connection.execute("BEGIN IMMEDIATE")
        existing = connection.execute(
            """
            SELECT * FROM task_agent_prepared_runs
            WHERE sample_id = ? AND run_id = ?
            """,
            (record["sample_id"], record["run_id"]),
        ).fetchone()
        if existing is not None:
            current = dict(existing)
            if {
                key: current.get(key) for key in record if key != "committed_at"
            } != {
                key: record.get(key) for key in record if key != "committed_at"
            }:
                connection.rollback()
                raise FactoryError("prepared run 已有独立证明与当前输入不一致")
            connection.rollback()
            return current
        connection.execute(
            """
            INSERT INTO task_agent_prepared_runs(
                sample_id, run_id, input_manifest_sha256, preparation_sha256,
                prompt_sha256, prompt_policy_sha256, workspace_manifest_sha256,
                git_metadata_sha256, prepared_artifacts_sha256,
                isolation_profile_sha256, withheld_test_contract_sha256, committed_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                record["sample_id"], record["run_id"], record["input_manifest_sha256"],
                record["preparation_sha256"], record["prompt_sha256"],
                record["prompt_policy_sha256"], record["workspace_manifest_sha256"],
                record["git_metadata_sha256"], record["prepared_artifacts_sha256"],
                record["isolation_profile_sha256"],
                record["withheld_test_contract_sha256"], record["committed_at"],
            ),
        )
        connection.commit()
        return record
    finally:
        connection.close()


def task_agent_output_attestation(sample_id: str, run_id: str) -> dict[str, Any] | None:
    connection = queue_connection()
    try:
        row = connection.execute(
            """
            SELECT * FROM task_agent_outputs
            WHERE sample_id = ? AND run_id = ?
            """,
            (validated_id(sample_id, "sample_id"), validated_id(run_id, "run_id")),
        ).fetchone()
        return dict(row) if row is not None else None
    finally:
        connection.close()


def open_handle_bytes(handle: Any) -> bytes:
    """直接从保持打开的 fd 读取全部字节，不经可被替换的文件路径。"""
    handle.flush()
    descriptor = handle.fileno()
    info = os.fstat(descriptor)
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise FactoryError("Task 输出 fd 不是单链接常规文件")
    chunks: list[bytes] = []
    offset = 0
    while offset < info.st_size:
        if hasattr(os, "pread"):
            chunk = os.pread(descriptor, min(1024 * 1024, info.st_size - offset), offset)
        else:
            current = os.lseek(descriptor, 0, os.SEEK_CUR)
            os.lseek(descriptor, offset, os.SEEK_SET)
            chunk = os.read(descriptor, min(1024 * 1024, info.st_size - offset))
            os.lseek(descriptor, current, os.SEEK_SET)
        if not chunk:
            raise FactoryError("Task 输出 fd 在哈希时提前结束")
        chunks.append(chunk)
        offset += len(chunk)
    return b"".join(chunks)


def open_handle_text(handle: Any) -> str:
    return open_handle_bytes(handle).decode("utf-8", errors="replace")


def open_handle_digest(handle: Any) -> tuple[str, int]:
    """直接从保持打开的 fd 计算哈希，不经可被替换的文件路径。"""
    content = open_handle_bytes(handle)
    return hashlib.sha256(content).hexdigest(), len(content)


def secure_path_digest(path: Path, parent: Path) -> tuple[str, int]:
    """以 O_NOFOLLOW 打开既有输出并校验常规文件身份后计算哈希。"""
    if path.parent.resolve() != parent.resolve() or is_link_or_reparse(path):
        raise FactoryError(f"Task 输出路径越界或为链接: {path.name}")
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(path, flags)
    except OSError as exc:
        raise FactoryError(f"Task 输出不存在或无法安全打开: {path.name}") from exc
    try:
        info = os.fstat(descriptor)
        path_info = path.lstat()
        if (
            not stat.S_ISREG(info.st_mode)
            or not stat.S_ISREG(path_info.st_mode)
            or info.st_nlink != 1
            or path_info.st_nlink != 1
            or (int(info.st_dev), int(info.st_ino))
            != (int(path_info.st_dev), int(path_info.st_ino))
        ):
            raise FactoryError(f"Task 输出身份异常: {path.name}")
        digest = hashlib.sha256()
        while True:
            chunk = os.read(descriptor, 1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
        return digest.hexdigest(), int(info.st_size)
    finally:
        os.close(descriptor)


def _session_id_from_rollout_bytes(content: bytes, source: Path) -> str:
    """Read the CLI-owned session identity without rewriting the rollout."""
    first = next((line for line in content.splitlines() if line.strip()), b"")
    try:
        event = json.loads(first.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise FactoryError("Codex session rollout 第一条非空记录不是 UTF-8 JSON") from exc
    payload = event.get("payload") if isinstance(event, dict) else None
    session_id = payload.get("session_id") if isinstance(payload, dict) else None
    payload_id = payload.get("id") if isinstance(payload, dict) else None
    if (
        not isinstance(event, dict)
        or event.get("type") != "session_meta"
        or not isinstance(session_id, str)
        or session_id != payload_id
        or re.fullmatch(
            r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}",
            session_id,
        ) is None
        or not source.name.endswith(f"-{session_id}.jsonl")
    ):
        raise FactoryError("Codex session rollout 的 session_meta、文件名与 UUID 不一致")
    return session_id


def _rollout_one_shot_prompt_summary(
    content: bytes,
    prompt_path: Path,
) -> dict[str, Any]:
    """Identify the sole real CLI prompt without counting injected context.

    Persisted rollouts serialize developer instructions and environment context as
    Responses items.  Some environment context items use ``role=user`` even though
    they did not start a user turn.  Codex 0.147 separately emits exactly one
    ``event_msg/user_message`` for the actual ``codex exec`` prompt; that event is
    the one-shot authority and must match the controller-frozen prompt byte for
    byte, apart from the prompt file's single record-terminating newline.
    """
    if not prompt_path.is_file() or is_link_or_reparse(prompt_path):
        raise FactoryError("一次性 rollout 校验缺少普通文件形式的冻结提示")
    prompt_file_text = prompt_path.read_text(encoding="utf-8")
    expected_prompt = prompt_file_text[:-1] if prompt_file_text.endswith("\n") else prompt_file_text
    if expected_prompt.endswith("\r"):
        expected_prompt = expected_prompt[:-1]
    if not expected_prompt:
        raise FactoryError("一次性 rollout 校验的冻结提示为空")

    task_started_count = 0
    task_complete_count = 0
    turn_aborted_count = 0
    response_user_item_count = 0
    user_messages: list[str] = []
    for line_number, raw_line in enumerate(content.splitlines(), start=1):
        if not raw_line.strip():
            continue
        try:
            item = json.loads(raw_line.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise FactoryError(
                f"Codex session rollout 第 {line_number} 行不是 UTF-8 JSON"
            ) from exc
        if not isinstance(item, dict):
            raise FactoryError(f"Codex session rollout 第 {line_number} 行不是 JSON 对象")
        payload = item.get("payload") if isinstance(item.get("payload"), dict) else {}
        if (
            item.get("type") == "response_item"
            and payload.get("type") == "message"
            and payload.get("role") == "user"
        ):
            response_user_item_count += 1
        if item.get("type") != "event_msg":
            continue
        event_type = payload.get("type")
        if event_type == "task_started":
            task_started_count += 1
        elif event_type == "task_complete":
            task_complete_count += 1
        elif event_type == "turn_aborted":
            turn_aborted_count += 1
        elif event_type == "user_message":
            message = payload.get("message")
            if not isinstance(message, str):
                raise FactoryError("Codex session rollout 的 user_message 缺少字符串 message")
            user_messages.append(message)

    if task_started_count != 1:
        raise FactoryError(
            f"Codex session rollout 必须恰好启动一个任务，实际 {task_started_count}"
        )
    if len(user_messages) != 1:
        raise FactoryError(
            "Codex session rollout 必须恰好包含一条真实 user_message，"
            f"实际 {len(user_messages)}"
        )
    if user_messages[0] != expected_prompt:
        raise FactoryError("Codex session rollout 的唯一真实 user_message 与冻结提示不一致")
    return {
        "task_started_count": task_started_count,
        "task_complete_count": task_complete_count,
        "turn_aborted_count": turn_aborted_count,
        "response_user_item_count": response_user_item_count,
        "user_message_count": len(user_messages),
        "user_message_sha256": hashlib.sha256(user_messages[0].encode("utf-8")).hexdigest(),
        "prompt_matches": True,
    }


def _unique_stdout_thread_id(events_path: Path) -> str:
    records, errors = trace_records(events_path)
    thread_ids = [
        record["event"].get("thread_id")
        for record in records
        if record.get("event_type") == "thread.started"
    ]
    if (
        errors
        or len(thread_ids) != 1
        or not isinstance(thread_ids[0], str)
        or not thread_ids[0].strip()
    ):
        raise FactoryError("Codex stdout 事件缺少唯一有效的 thread.started.thread_id")
    return thread_ids[0]


def bind_unique_session_rollout(
    run_dir: Path,
    codex_home: Path,
    events_path: Path,
) -> dict[str, Any]:
    """Copy the sole CLI session rollout byte-for-byte into the run directory."""
    run_dir = run_dir.resolve()
    codex_home = codex_home.resolve()
    sessions = codex_home / "sessions"
    if (
        not codex_home.is_dir()
        or not sessions.is_dir()
        or is_link_or_reparse(codex_home)
        or is_link_or_reparse(sessions)
    ):
        raise FactoryError("每-run CODEX_HOME 缺少真实 sessions 目录")
    require_no_link_components(sessions, codex_home, "Codex session directory")
    candidates: list[Path] = []
    for root_value, directory_names, file_names in os.walk(sessions, followlinks=False):
        root = Path(root_value)
        for name in directory_names:
            child = root / name
            if child.is_symlink() or is_link_or_reparse(child):
                raise FactoryError("Codex sessions 含链接/reparse 目录")
        for name in file_names:
            child = root / name
            if child.is_symlink() or is_link_or_reparse(child):
                raise FactoryError("Codex sessions 含链接/reparse 文件")
            if name.startswith("rollout-") and name.endswith(".jsonl"):
                candidates.append(child)
    if len(candidates) != 1:
        raise FactoryError(f"每-run CODEX_HOME 必须恰好产生一个 rollout JSONL，实际 {len(candidates)}")
    source = candidates[0]
    if not source.is_file() or not stat.S_ISREG(source.lstat().st_mode):
        raise FactoryError("唯一 Codex rollout 不是普通文件")
    source_bytes = source.read_bytes()
    if not source_bytes:
        raise FactoryError("唯一 Codex rollout 为空")
    session_id = _session_id_from_rollout_bytes(source_bytes, source)
    one_shot = _rollout_one_shot_prompt_summary(
        source_bytes,
        run_dir / "agent-prompt.txt",
    )
    stdout_thread_id = _unique_stdout_thread_id(events_path)
    if stdout_thread_id != session_id:
        raise FactoryError("session rollout UUID 与 stdout thread_id 不一致")

    destination = run_dir / "trajectory.jsonl"
    if destination.exists() or os.path.lexists(str(destination)):
        raise FactoryError("trajectory.jsonl 在 session rollout 绑定前已存在")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    flags |= getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(destination, flags, 0o600)
    try:
        offset = 0
        while offset < len(source_bytes):
            written = os.write(descriptor, source_bytes[offset:])
            if written <= 0:
                raise FactoryError("session rollout 逐字节复制未完成")
            offset += written
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
    source_sha256 = hashlib.sha256(source_bytes).hexdigest()
    copied_sha256, copied_bytes = secure_path_digest(destination, run_dir)
    if copied_sha256 != source_sha256 or copied_bytes != len(source_bytes):
        raise FactoryError("session rollout 源文件与 run trajectory 哈希或长度不一致")
    relative_source = source.relative_to(codex_home).as_posix()
    binding = {
        "schema_version": 1,
        "sample_run": run_dir.name,
        "session_id": session_id,
        "stdout_thread_id": stdout_thread_id,
        "source_relative_to_codex_home": relative_source,
        "source_bytes": len(source_bytes),
        "source_sha256": source_sha256,
        "trajectory_bytes": copied_bytes,
        "trajectory_sha256": copied_sha256,
        "events_sha256": sha256_file(events_path),
        "copied_byte_for_byte": True,
        "rollout_one_shot": one_shot,
        "bound_at": utc_now(),
    }
    write_json(run_dir / TASK_SESSION_BINDING_NAME, binding)
    return binding


def verify_session_rollout_binding(run_dir: Path) -> dict[str, Any]:
    binding_path = run_dir / TASK_SESSION_BINDING_NAME
    trajectory = run_dir / "trajectory.jsonl"
    events = run_dir / TASK_STDOUT_EVENTS_NAME
    if any(not path.is_file() or is_link_or_reparse(path) for path in (binding_path, trajectory, events)):
        raise FactoryError("缺少普通文件形式的 session rollout、stdout events 或绑定证明")
    binding = load_json(binding_path)
    trajectory_sha256, trajectory_bytes = secure_path_digest(trajectory, run_dir)
    events_sha256, _events_bytes = secure_path_digest(events, run_dir)
    one_shot = _rollout_one_shot_prompt_summary(
        trajectory.read_bytes(),
        run_dir / "agent-prompt.txt",
    )
    if (
        binding.get("schema_version") != 1
        or binding.get("sample_run") != run_dir.name
        or binding.get("session_id") != binding.get("stdout_thread_id")
        or binding.get("source_sha256") != trajectory_sha256
        or binding.get("trajectory_sha256") != trajectory_sha256
        or binding.get("source_bytes") != trajectory_bytes
        or binding.get("trajectory_bytes") != trajectory_bytes
        or binding.get("events_sha256") != events_sha256
        or binding.get("copied_byte_for_byte") is not True
        or (
            binding.get("rollout_one_shot") is not None
            and binding.get("rollout_one_shot") != one_shot
        )
    ):
        raise FactoryError("session rollout 绑定证明与当前字节不一致")
    source_name = Path(str(binding.get("source_relative_to_codex_home") or "")).name
    if not source_name.endswith(f"-{binding.get('session_id')}.jsonl"):
        raise FactoryError("session rollout 绑定证明的源文件名与 session_id 不一致")
    return {**binding, "rollout_one_shot": one_shot}


def commit_task_agent_output_attestation(
    data: dict[str, Any],
    run_dir: Path,
    outputs: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    if set(outputs) not in (
        {"trajectory", "stderr", "final"},
        {"trajectory", "events", "stderr", "final"},
    ):
        raise FactoryError("Task 输出证明字段不完整")
    record: dict[str, Any] = {
        "sample_id": validated_id(data["sample_id"], "sample_id"),
        "run_id": validated_id(run_dir.name, "run_id"),
        "trajectory_sha256": str(outputs["trajectory"].get("sha256") or ""),
        "trajectory_bytes": int(outputs["trajectory"].get("bytes", -1)),
        "stderr_sha256": str(outputs["stderr"].get("sha256") or ""),
        "stderr_bytes": int(outputs["stderr"].get("bytes", -1)),
        "final_sha256": str(outputs["final"].get("sha256") or ""),
        "final_bytes": int(outputs["final"].get("bytes", -1)),
        "events_sha256": (
            str(outputs["events"].get("sha256") or "") if "events" in outputs else None
        ),
        "events_bytes": (
            int(outputs["events"].get("bytes", -1)) if "events" in outputs else None
        ),
        "committed_at": utc_now(),
    }
    if (
        not all(record[name] for name in ("trajectory_sha256", "stderr_sha256", "final_sha256"))
        or any(record[name] < 0 for name in ("trajectory_bytes", "stderr_bytes", "final_bytes"))
        or ("events" in outputs and (
            not record["events_sha256"] or int(record["events_bytes"] or -1) < 0
        ))
    ):
        raise FactoryError("Task 输出证明包含非法哈希或长度")
    connection = queue_connection()
    try:
        connection.execute("BEGIN IMMEDIATE")
        launch = connection.execute(
            "SELECT run_id FROM task_agent_launches WHERE sample_id = ? AND run_id = ?",
            (record["sample_id"], record["run_id"]),
        ).fetchone()
        if launch is None:
            connection.rollback()
            raise FactoryError("Task 输出证明找不到对应的唯一调用账本")
        existing = connection.execute(
            "SELECT * FROM task_agent_outputs WHERE sample_id = ? AND run_id = ?",
            (record["sample_id"], record["run_id"]),
        ).fetchone()
        if existing is not None:
            current = dict(existing)
            if {
                key: current.get(key) for key in record if key != "committed_at"
            } != {
                key: record.get(key) for key in record if key != "committed_at"
            }:
                connection.rollback()
                raise FactoryError("Task 输出已有独立证明与当前字节不一致")
            connection.rollback()
            return current
        connection.execute(
            """
            INSERT INTO task_agent_outputs(
                sample_id, run_id, trajectory_sha256, trajectory_bytes,
                stderr_sha256, stderr_bytes, final_sha256, final_bytes,
                events_sha256, events_bytes, committed_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                record["sample_id"], record["run_id"], record["trajectory_sha256"],
                record["trajectory_bytes"], record["stderr_sha256"], record["stderr_bytes"],
                record["final_sha256"], record["final_bytes"], record["events_sha256"],
                record["events_bytes"], record["committed_at"],
            ),
        )
        connection.commit()
        return record
    finally:
        connection.close()


def verify_task_agent_output_attestation(data: dict[str, Any], run_dir: Path) -> dict[str, Any]:
    record = task_agent_output_attestation(data["sample_id"], run_dir.name)
    if record is None:
        raise FactoryError("Task 输出缺少独立数据库证明")
    expected_paths = {
        "trajectory": run_dir / "trajectory.jsonl",
        "stderr": run_dir / "codex.stderr.log",
        "final": run_dir / "final.md",
    }
    if record.get("events_sha256") is not None or record.get("events_bytes") is not None:
        expected_paths["events"] = run_dir / TASK_STDOUT_EVENTS_NAME
    for label, path in expected_paths.items():
        actual_sha256, actual_bytes = secure_path_digest(path, run_dir)
        if (
            record.get(f"{label}_sha256") != actual_sha256
            or record.get(f"{label}_bytes") != actual_bytes
        ):
            raise FactoryError(f"Task 输出与独立数据库证明不一致: {path.name}")
    return record


TECHNICAL_FAILURE_FORBIDDEN_ARTIFACTS = (
    "task-agent-collect.json",
    "verify.json",
    "candidate",
    "controller-review.json",
    "controller-review-validation.json",
)

TECHNICAL_FAILURE_GATE_CHECKS = {
    "task_agent_execution_succeeded": False,
    "technical_failure_detected": True,
    "one_shot_claim_preserved": True,
    "raw_outputs_attested": True,
    "failed_execute_phase_preserved": True,
    "mechanical_failure_audit_preserved": True,
    "submission_failure_audit_preserved": True,
    "controller_policy_rejection_preserved": True,
    "collect_not_run": True,
    "verify_not_run": True,
    "candidate_not_materialized": True,
}


def validate_empty_pre_session_technical_failure(
    run_dir: Path,
    run: dict[str, Any],
) -> None:
    """Prove the legacy zero-session failure shape without inventing a session."""
    trajectory = run_dir / "trajectory.jsonl"
    events = run_dir / TASK_STDOUT_EVENTS_NAME
    session_binding = run_dir / TASK_SESSION_BINDING_NAME
    if (
        trajectory.stat().st_size != 0
        or _path_lexists(session_binding)
        or (
            _path_lexists(events)
            and (
                not events.is_file()
                or is_link_or_reparse(events)
                or events.stat().st_size != 0
            )
        )
        or run.get("session_id") not in {None, ""}
        or run.get("session_rollout_binding_sha256") not in {None, ""}
        or run.get("codex_events_sha256") not in {None, ""}
    ):
        raise FactoryError("空技术失败轨迹不得伪造或携带部分 session")

    broker_path = run_dir / "relay-broker-attestation.json"
    require_trusted_regular_file(broker_path, "空技术失败 Relay broker 证明")
    require_no_link_components(broker_path, run_dir, "空技术失败 Relay broker 证明")
    broker = load_json(broker_path)
    broker_v3_keys = {
        "schema_version", "bind_host", "upstream_scheme", "upstream_host_sha256",
        "credential_forwarded_to_codex", "authorization_replaced", "request_count",
        "unique_request_count", "response_count", "failure_count",
        "extra_request_rejection_count", "request_body_bytes", "response_body_bytes",
        "request_interval_seconds", "pacing_reservation_count", "paced_wait_count",
        "paced_wait_seconds", "started_at", "stopped_at", "closed",
    }
    broker_v4_keys = broker_v3_keys | {"cooldown_completion_count"}
    broker_v5_keys = broker_v4_keys | {
        "queued_request_count", "queued_cancellation_count",
        "queue_overflow_rejection_count", "max_queued_request_count",
        "queued_wait_seconds",
    }
    broker_v2_keys = broker_v3_keys - {
        "request_interval_seconds", "pacing_reservation_count",
        "paced_wait_count", "paced_wait_seconds",
    }
    broker_version = broker.get("schema_version")
    broker_shape_ok = (
        (broker_version == 5 and set(broker) == broker_v5_keys)
        or (broker_version == 4 and set(broker) == broker_v4_keys)
        or (broker_version == 3 and set(broker) == broker_v3_keys)
        or (broker_version == 2 and set(broker) == broker_v2_keys)
    )
    broker_pacing_ok = broker_version == 2 or (
        isinstance(broker.get("request_interval_seconds"), int)
        and 0 <= broker.get("request_interval_seconds") <= 3600
        and broker.get("pacing_reservation_count") == 0
        and broker.get("paced_wait_count") == 0
        and broker.get("paced_wait_seconds") == 0
        and (
            broker_version == 3
            or broker.get("cooldown_completion_count") == 0
        )
        and (
            broker_version != 5
            or (
                broker.get("queued_request_count") == 0
                and broker.get("queued_cancellation_count") == 0
                and broker.get("queue_overflow_rejection_count") == 0
                and broker.get("max_queued_request_count") == 0
                and broker.get("queued_wait_seconds") == 0
            )
        )
    )
    if (
        not broker_shape_ok
        or broker.get("bind_host") != "127.0.0.1"
        or broker.get("upstream_scheme") != "https"
        or not re.fullmatch(
            r"[0-9a-f]{64}", str(broker.get("upstream_host_sha256") or "")
        )
        or broker.get("credential_forwarded_to_codex") is not False
        or broker.get("authorization_replaced") is not True
        or broker.get("request_count") != 0
        or broker.get("unique_request_count") != 0
        or broker.get("response_count") != 0
        or broker.get("failure_count") != 0
        or broker.get("extra_request_rejection_count") != 0
        or broker.get("request_body_bytes") != 0
        or broker.get("response_body_bytes") != 0
        or not broker_pacing_ok
        or not isinstance(broker.get("started_at"), str)
        or not broker.get("started_at")
        or not isinstance(broker.get("stopped_at"), str)
        or not broker.get("stopped_at")
        or broker.get("closed") is not True
        or run.get("relay_broker_attestation_sha256") != sha256_file(broker_path)
    ):
        raise FactoryError("空轨迹只能来自 broker 零请求且无 session 的完整技术拒收")


def validate_sealed_technical_failure_session(
    run_dir: Path,
    run: dict[str, Any],
    *,
    expected_prompt_sha256: str,
) -> dict[str, Any] | None:
    """Revalidate one sealed technical run's session without current-manifest state."""
    trajectory = run_dir / "trajectory.jsonl"
    require_trusted_regular_file(trajectory, "技术失败 trajectory")
    require_no_link_components(trajectory, run_dir, "技术失败 trajectory")
    if trajectory.stat().st_size == 0:
        validate_empty_pre_session_technical_failure(run_dir, run)
        return None

    events = run_dir / TASK_STDOUT_EVENTS_NAME
    binding_path = run_dir / TASK_SESSION_BINDING_NAME
    for path, label in (
        (events, "技术失败 stdout events"),
        (binding_path, "技术失败 session rollout 绑定"),
    ):
        require_trusted_regular_file(path, label)
        require_no_link_components(path, run_dir, label)
    session = verify_session_rollout_binding(run_dir)
    one_shot = session.get("rollout_one_shot")
    if (
        run.get("session_id") != session.get("session_id")
        or run.get("session_rollout_binding_sha256") != sha256_file(binding_path)
        or run.get("codex_events_sha256") != sha256_file(events)
        or not isinstance(one_shot, dict)
        or one_shot.get("task_started_count") != 1
        or one_shot.get("user_message_count") != 1
        or one_shot.get("prompt_matches") is not True
        or one_shot.get("user_message_sha256") != expected_prompt_sha256
    ):
        raise FactoryError("技术失败 session 没有严格绑定唯一冻结提示及 run 字段")
    return session


def validate_sealed_task_agent_technical_failure(
    data: dict[str, Any],
    run_dir: Path,
    *,
    require_latest: bool = True,
    allow_recoverable_generic_gate: bool = False,
    bind_current_frozen_inputs: bool = True,
) -> dict[str, Any]:
    """Validate an immutable one-shot technical rejection without later stages.

    ``hard_gate`` historically overwrote the specialized terminal gate with its
    ordinary quality result.  Such a derived gate may be recovered, but only when
    every underlying execution, output, audit and controller-rejection binding is
    still exact.  A malformed specialized gate is never treated as recoverable.
    """
    if bind_current_frozen_inputs:
        require_frozen_prepared_manifest(data)
    sample_id = validated_id(data.get("sample_id"), "sample_id")
    expected_parent = RUNS / sample_id
    if (
        not run_dir.is_dir()
        or run_dir.parent.resolve() != expected_parent.resolve()
        or is_link_or_reparse(run_dir)
        or (require_latest and run_dir.resolve() != latest_run(sample_id).resolve())
    ):
        raise FactoryError("技术失败封存必须属于该样本最新且受控的 run")
    require_no_link_components(run_dir, RUNS.parent, "technical failure run")

    artifact_names = (
        "run.json",
        "agent-prompt.txt",
        "task-agent-prepare.json",
        "task-agent-execute.json",
        "task-agent-launch.json",
        "trajectory-audit.json",
        "submission-audit.json",
        "technical-failure-rejection.json",
        "trajectory.jsonl",
        "codex.stderr.log",
        "final.md",
    )
    for name in artifact_names:
        path = run_dir / name
        require_trusted_regular_file(path, f"技术失败封存 {name}")
        require_no_link_components(path, run_dir, f"技术失败封存 {name}")
    forbidden_paths = tuple(run_dir / name for name in TECHNICAL_FAILURE_FORBIDDEN_ARTIFACTS)
    if any(_path_lexists(path) for path in forbidden_paths):
        raise FactoryError("技术失败封存不得混入 collect/verify/candidate/controller review")

    run_path = run_dir / "run.json"
    launch_path = run_dir / "task-agent-launch.json"
    execute_path = run_dir / "task-agent-execute.json"
    trajectory_path = run_dir / "trajectory-audit.json"
    submission_path = run_dir / "submission-audit.json"
    rejection_path = run_dir / "technical-failure-rejection.json"
    gate_path = run_dir / "gate.json"
    run = load_json(run_path)
    launch = task_agent_launch(sample_id, run_dir.name)
    launch_artifact = load_json(launch_path)
    execute = load_json(execute_path)
    trajectory = load_json(trajectory_path)
    submission = load_json(submission_path)
    rejection = load_json(rejection_path)
    execution = run.get("agent_execution") if isinstance(run.get("agent_execution"), dict) else {}
    reasons = execution.get("failure_reasons")
    if not (
        isinstance(reasons, list)
        and reasons
        and all(
            isinstance(item, dict)
            and set(item) == {"code", "detail"}
            and isinstance(item.get("code"), str)
            and bool(item.get("code"))
            and isinstance(item.get("detail"), str)
            and bool(item.get("detail"))
            for item in reasons
        )
    ):
        raise FactoryError("技术失败 run 缺少结构完整的机械失败原因")
    reason_codes = [item["code"] for item in reasons]

    prepared_path = sample_state(data) / "prepared.json"
    frozen_manifest_path = sample_state(data) / "manifest.json"
    if bind_current_frozen_inputs:
        prepared = load_json(prepared_path)
        frozen_manifest = load_json(frozen_manifest_path)
        frozen_prompt = agent_prompt(frozen_manifest)
        baseline_sha256 = tree_hash(sample_state(data) / "baseline")
    else:
        prepared = {}
        frozen_manifest = data
        frozen_prompt = agent_prompt(data)
        baseline_sha256 = str(run.get("workspace_manifest_before_sha256") or "")
    prompt_sha256 = hashlib.sha256(frozen_prompt.encode("utf-8")).hexdigest()
    prompt_bytes = (run_dir / "agent-prompt.txt").read_text(encoding="utf-8").rstrip("\n")
    if (
        run.get("sample_id") != sample_id
        or run.get("run_id") != run_dir.name
        or run.get("status") != "technical-failure"
        or run.get("input_manifest_sha256") != manifest_fingerprint(data)
        or run.get("preparation_sha256") != preparation_fingerprint(data)
        or run.get("prompt_sha256") != prompt_sha256
        or prompt_bytes != frozen_prompt
        or (
            bind_current_frozen_inputs
            and (
                prepared.get("manifest_sha256") != manifest_fingerprint(frozen_manifest)
                or (
                    prepared.get("preparation_sha256")
                    or preparation_fingerprint(frozen_manifest)
                ) != preparation_fingerprint(data)
                or prepared.get("prompt_sha256") not in {None, prompt_sha256}
                or prepared.get("baseline_hash") != baseline_sha256
            )
        )
        or execution.get("status") != "failed"
        or execution.get("returncode") != run.get("returncode")
        or execution.get("timed_out") != run.get("timed_out")
    ):
        raise FactoryError("技术失败 run 与当前 manifest、题面或冻结 D 基线不一致")
    if (
        launch is None
        or launch_artifact != launch
        or launch.get("sample_id") != sample_id
        or launch.get("run_id") != run_dir.name
        or launch.get("role") != "task_agent"
        or launch.get("manifest_sha256") != manifest_fingerprint(data)
        or launch.get("prompt_sha256") != prompt_sha256
        or launch.get("workspace_before_sha256")
        != run.get("workspace_manifest_before_sha256")
        or launch.get("status") != "failed"
        or launch.get("prompt_count") != 1
        or launch.get("exec_count") != 1
        or not launch.get("started_at")
    ):
        raise FactoryError("技术失败封存缺少一提示词、一 session、一次调用的独立账本")

    validate_sealed_technical_failure_session(
        run_dir,
        run,
        expected_prompt_sha256=prompt_sha256,
    )

    output_attestation = verify_task_agent_output_attestation(data, run_dir)
    output_attestation_sha256 = manifest_fingerprint({
        key: value for key, value in output_attestation.items() if key != "committed_at"
    })
    expected_raw_output_proof = {
        key: {
            "sha256": output_attestation[f"{key}_sha256"],
            "bytes": output_attestation[f"{key}_bytes"],
        }
        for key in ("trajectory", "stderr", "final")
    }
    expected_rejection_bindings = {
        "run_sha256": sha256_file(run_path),
        "launch_sha256": sha256_file(launch_path),
        "execute_phase_sha256": sha256_file(execute_path),
        "trajectory_audit_sha256": sha256_file(trajectory_path),
        "submission_audit_sha256": sha256_file(submission_path),
    }
    if (
        not phase_artifact_valid(
            run_dir / "task-agent-prepare.json", "pipeline", "task-agent-prepare",
            status="completed",
        )
        or not phase_artifact_valid(
            execute_path, "pipeline", "task-agent-execute", status="failed"
        )
        or execute.get("returncode") != run.get("returncode")
        or execute.get("timed_out") != run.get("timed_out")
        or execute.get("technical_failure_reason_codes") != reason_codes
        or not phase_artifact_valid(
            trajectory_path, "pipeline", "trajectory-audit", status="completed"
        )
        or trajectory.get("sample_id") != sample_id
        or trajectory.get("run_id") != run_dir.name
        or trajectory.get("hard_pass") is not False
        or not phase_artifact_valid(
            submission_path, "pipeline", "submission-audit", status="completed"
        )
        or submission.get("sample_id") != sample_id
        or submission.get("run_id") != run_dir.name
        or submission.get("hard_pass") is not False
        or not phase_artifact_valid(
            rejection_path, "pipeline", "technical-failure-rejection", status="completed"
        )
        or rejection.get("sample_id") != sample_id
        or rejection.get("run_id") != run_dir.name
        or rejection.get("decision") != "reject"
        or rejection.get("rejection_kind") != "technical_failure"
        or rejection.get("decision_owner") != "controller"
        or rejection.get("decision_mode") != "script-derived-final-rejection"
        or rejection.get("semantic_review_performed") is not False
        or rejection.get("automatic_retry_performed") is not False
        or rejection.get("collect_performed") is not False
        or rejection.get("verify_performed") is not False
        or rejection.get("reason_codes") != reason_codes
        or rejection.get("reasons") != reasons
        or rejection.get("execution") != {
            "started_at": run.get("started_at"),
            "finished_at": run.get("finished_at"),
            "returncode": run.get("returncode"),
            "timed_out": run.get("timed_out"),
        }
        or rejection.get("raw_output_proof") != expected_raw_output_proof
        or rejection.get("output_attestation_sha256") != output_attestation_sha256
        or (
            run.get("output_attestation_sha256") is not None
            and run.get("output_attestation_sha256") != output_attestation_sha256
        )
        or rejection.get("artifact_bindings") != expected_rejection_bindings
    ):
        raise FactoryError("技术失败 execute、审计或拒收证明的身份/原因/哈希绑定不完整")

    expected_gate_bindings = {
        "technical_failure_rejection_sha256": sha256_file(rejection_path),
        "trajectory_audit_sha256": sha256_file(trajectory_path),
        "submission_audit_sha256": sha256_file(submission_path),
        "task_agent_execute_sha256": sha256_file(execute_path),
        "task_agent_launch_sha256": sha256_file(launch_path),
    }
    existing_gate: dict[str, Any] | None = None
    if _path_lexists(gate_path):
        require_trusted_regular_file(gate_path, "技术失败 gate")
        require_no_link_components(gate_path, run_dir, "技术失败 gate")
        existing_gate = load_json(gate_path)
        if existing_gate.get("rejection_kind") == "technical_failure":
            if (
                existing_gate.get("sample_id") != sample_id
                or existing_gate.get("run_id") != run_dir.name
                or existing_gate.get("decision") != "rejected"
                or not isinstance(existing_gate.get("gated_at"), str)
                or not existing_gate.get("gated_at")
                or existing_gate.get("technical_failure_reason_codes") != reason_codes
                or existing_gate.get("checks") != TECHNICAL_FAILURE_GATE_CHECKS
                or existing_gate.get("artifact_bindings") != expected_gate_bindings
                or existing_gate.get("controller_review") != {
                    "recommendation": "reject",
                    "mode": "script-derived-final-rejection",
                    "semantic_review_performed": False,
                    "eligible_for_final_dataset": False,
                }
            ):
                raise FactoryError("既有技术失败 gate 与受信封存证据不一致")
        elif not (
            allow_recoverable_generic_gate
            and existing_gate.get("sample_id") == sample_id
            and existing_gate.get("run_id") == run_dir.name
            and existing_gate.get("decision") == "rejected"
            and existing_gate.get("rejection_kind") is None
            and isinstance(existing_gate.get("gated_at"), str)
            and bool(existing_gate.get("gated_at"))
            and isinstance(existing_gate.get("checks"), dict)
            and bool(existing_gate.get("checks"))
            and all(isinstance(value, bool) for value in existing_gate["checks"].values())
            and not all(existing_gate["checks"].values())
            and isinstance(existing_gate.get("artifact_bindings"), dict)
            and isinstance(existing_gate.get("batch_evidence"), dict)
            and isinstance(existing_gate.get("source_attestation_errors"), list)
            and isinstance(existing_gate.get("controller_review"), dict)
        ):
            raise FactoryError("技术失败 gate 不是可信专用终态，也不是可恢复的旧普通覆盖")

    return {
        "run": run,
        "launch": launch,
        "execution": execution,
        "reasons": reasons,
        "reason_codes": reason_codes,
        "output_attestation": output_attestation,
        "output_attestation_sha256": output_attestation_sha256,
        "rejection": rejection,
        "expected_gate_bindings": expected_gate_bindings,
        "existing_gate": existing_gate,
        "baseline_tree_sha256": baseline_sha256,
        "prompt_sha256": prompt_sha256,
    }


def rejected_run_rerun_evidence(
    data: dict[str, Any],
    previous_run_dir: Path,
    *,
    require_latest: bool = True,
) -> dict[str, Any]:
    """证明上一 run 已完整走到 rejected gate，且仍绑定冻结 D 基线。"""
    expected_parent = RUNS / validated_id(data["sample_id"], "sample_id")
    if (
        not previous_run_dir.is_dir()
        or previous_run_dir.parent.resolve() != expected_parent.resolve()
        or (require_latest and previous_run_dir.resolve() != latest_run(data["sample_id"]).resolve())
        or is_link_or_reparse(previous_run_dir)
    ):
        raise FactoryError("只能从该样本最新且受控的 rejected run 创建全新 run")
    require_no_link_components(previous_run_dir, RUNS.parent, "rejected task run")
    gate_path = previous_run_dir / "gate.json"
    run_path = previous_run_dir / "run.json"
    if not all(path.is_file() and not is_link_or_reparse(path) for path in (gate_path, run_path)):
        raise FactoryError("上一 run 缺少完整 gate 或 run 证据，禁止重跑")
    gate = load_json(gate_path)
    checks = gate.get("checks")
    if (
        gate.get("sample_id") != data["sample_id"]
        or gate.get("run_id") != previous_run_dir.name
        or gate.get("decision") != "rejected"
        or not isinstance(gate.get("gated_at"), str)
        or not gate.get("gated_at")
        or not isinstance(checks, dict)
        or not checks
        or not all(isinstance(value, bool) for value in checks.values())
        or all(checks.values())
    ):
        raise FactoryError("上一 run 没有身份绑定且完整的 gate=rejected 结论，禁止重跑")
    run = load_json(run_path)
    launch = task_agent_launch(data["sample_id"], previous_run_dir.name)
    technical_failure = gate.get("rejection_kind") == "technical_failure"
    indeterminate_abandonment = gate.get("rejection_kind") == "indeterminate_abandonment"
    output_attestation = (
        None if indeterminate_abandonment
        else verify_task_agent_output_attestation(data, previous_run_dir)
    )
    if technical_failure:
        required_phases = (
            ("task-agent-prepare.json", "task-agent-prepare", "completed"),
            ("task-agent-execute.json", "task-agent-execute", "failed"),
            ("trajectory-audit.json", "trajectory-audit", "completed"),
            ("submission-audit.json", "submission-audit", "completed"),
            ("technical-failure-rejection.json", "technical-failure-rejection", "completed"),
        )
    elif indeterminate_abandonment:
        required_phases = (
            ("task-agent-prepare.json", "task-agent-prepare", "completed"),
            ("task-agent-execute.json", "task-agent-execute", "failed"),
        )
    else:
        required_phases = (
            ("task-agent-prepare.json", "task-agent-prepare", "completed"),
            ("task-agent-execute.json", "task-agent-execute", "completed"),
            ("task-agent-collect.json", "task-agent-collect", "completed"),
            ("trajectory-audit.json", "trajectory-audit", "completed"),
            ("controller-review-validation.json", "controller-review-validate", "completed"),
            ("submission-audit.json", "submission-audit", "completed"),
        )
    incomplete = [
        stage
        for filename, stage, status in required_phases
        if not phase_artifact_valid(
            previous_run_dir / filename, "pipeline", stage, status=status
        )
    ]
    if incomplete:
        raise FactoryError(
            "上一 run 尚未完成全部质量阶段，禁止重跑: " + ", ".join(incomplete)
        )
    if technical_failure:
        rejection_path = previous_run_dir / "technical-failure-rejection.json"
        rejection = load_json(rejection_path)
        launch_path = previous_run_dir / "task-agent-launch.json"
        expected_raw_output_proof = {
            key: {
                "sha256": output_attestation[f"{key}_sha256"],
                "bytes": output_attestation[f"{key}_bytes"],
            }
            for key in ("trajectory", "stderr", "final")
        }
        expected_rejection_bindings = {
            "run_sha256": sha256_file(run_path),
            "launch_sha256": sha256_file(launch_path) if launch_path.is_file() else None,
            "execute_phase_sha256": sha256_file(previous_run_dir / "task-agent-execute.json"),
            "trajectory_audit_sha256": sha256_file(previous_run_dir / "trajectory-audit.json"),
            "submission_audit_sha256": sha256_file(previous_run_dir / "submission-audit.json"),
        }
        forbidden = tuple(
            previous_run_dir / name
            for name in TECHNICAL_FAILURE_FORBIDDEN_ARTIFACTS
        )
        execution = run.get("agent_execution") if isinstance(run.get("agent_execution"), dict) else {}
        if (
            run.get("sample_id") != data["sample_id"]
            or run.get("run_id") != previous_run_dir.name
            or run.get("status") != "technical-failure"
            or execution.get("status") != "failed"
            or not execution.get("failure_reasons")
            or launch is None
            or launch.get("status") != "failed"
            or launch.get("prompt_count") != 1
            or launch.get("exec_count") != 1
            or not launch.get("started_at")
            or not launch_path.is_file()
            or load_json(launch_path) != launch
            or rejection.get("decision") != "reject"
            or rejection.get("rejection_kind") != "technical_failure"
            or rejection.get("decision_owner") != "controller"
            or rejection.get("decision_mode") != "script-derived-final-rejection"
            or rejection.get("semantic_review_performed") is not False
            or rejection.get("automatic_retry_performed") is not False
            or rejection.get("collect_performed") is not False
            or rejection.get("verify_performed") is not False
            or rejection.get("reasons") != execution.get("failure_reasons")
            or rejection.get("raw_output_proof") != expected_raw_output_proof
            or rejection.get("output_attestation_sha256") != manifest_fingerprint({
                key: value for key, value in output_attestation.items() if key != "committed_at"
            })
            or rejection.get("artifact_bindings") != expected_rejection_bindings
            or load_json(previous_run_dir / "trajectory-audit.json").get("hard_pass") is not False
            or load_json(previous_run_dir / "submission-audit.json").get("hard_pass") is not False
            or any(_path_lexists(path) for path in forbidden)
        ):
            raise FactoryError("上一 run 的技术失败封存不完整或伪造了 collect/verify，禁止重跑")
        expected_gate_bindings = {
            "technical_failure_rejection_sha256": sha256_file(rejection_path),
            "trajectory_audit_sha256": sha256_file(previous_run_dir / "trajectory-audit.json"),
            "submission_audit_sha256": sha256_file(previous_run_dir / "submission-audit.json"),
            "task_agent_execute_sha256": sha256_file(previous_run_dir / "task-agent-execute.json"),
            "task_agent_launch_sha256": sha256_file(launch_path),
        }
        if (
            gate.get("artifact_bindings") != expected_gate_bindings
            or gate.get("technical_failure_reason_codes") != rejection.get("reason_codes")
        ):
            raise FactoryError("上一 run 的技术失败拒收证明与 gate 不一致，禁止重跑")
    elif indeterminate_abandonment:
        abandonment_path = previous_run_dir / "indeterminate-abandonment.json"
        launch_path = previous_run_dir / "task-agent-launch.json"
        execute_path = previous_run_dir / "task-agent-execute.json"
        for evidence_path, evidence_label in (
            (abandonment_path, "indeterminate abandonment"),
            (launch_path, "Task launch"),
            (execute_path, "Task execute phase"),
        ):
            require_trusted_regular_file(evidence_path, evidence_label)
            require_no_link_components(evidence_path, previous_run_dir, evidence_label)
        abandonment = load_json(abandonment_path)
        forbidden = (
            previous_run_dir / "task-agent-collect.json",
            previous_run_dir / "verify.json",
            previous_run_dir / "candidate",
        )
        expected_gate_bindings = {
            "indeterminate_abandonment_sha256": sha256_file(abandonment_path),
            "task_agent_execute_sha256": sha256_file(execute_path),
            "task_agent_launch_sha256": sha256_file(launch_path),
        }
        expected_abandonment_bindings = {
            "launch_sha256": sha256_file(launch_path),
            "run_sha256": sha256_file(run_path),
            "execute_phase_sha256": sha256_file(execute_path),
        }
        if (
            run.get("sample_id") != data["sample_id"]
            or run.get("run_id") != previous_run_dir.name
            or run.get("status") != "indeterminate"
            or launch is None or launch.get("status") != "indeterminate"
            or launch.get("prompt_count") != 1 or launch.get("exec_count") != 1
            or not launch.get("started_at")
            or load_json(launch_path) != launch
            or task_agent_output_attestation(data["sample_id"], previous_run_dir.name) is not None
            or abandonment.get("decision") != "abandon"
            or abandonment.get("rejection_kind") != "indeterminate_abandonment"
            or abandonment.get("semantic_review_performed") is not False
            or abandonment.get("automatic_retry_performed") is not False
            or abandonment.get("raw_output_proof") is not None
            or any(
                abandonment.get(key) != value
                for key, value in expected_abandonment_bindings.items()
            )
            or gate.get("technical_failure_reason_codes") != [
                abandonment.get("reason", {}).get("code")
            ]
            or gate.get("artifact_bindings") != expected_gate_bindings
            or any(_path_lexists(path) for path in forbidden)
        ):
            raise FactoryError("上一 run 的 indeterminate 废弃证明不完整，禁止重跑")
    else:
        verify_path = previous_run_dir / "verify.json"
        if not verify_path.is_file() or is_link_or_reparse(verify_path):
            raise FactoryError("上一 run 缺少完整 verify 证据，禁止重跑")
        verify = load_json(verify_path)
        if (
            run.get("sample_id") != data["sample_id"]
            or run.get("run_id") != previous_run_dir.name
            or run.get("status") != "completed"
            or verify.get("sample_id") != data["sample_id"]
            or verify.get("schema_version") != 2
            or launch is None
            or launch.get("status") != "completed"
        ):
            raise FactoryError("上一 run 未完成采集、独立验证或一次性调用账本，禁止重跑")
    state = sample_state(data)
    prepared = load_json(state / "prepared.json")
    frozen_manifest = load_json(state / "manifest.json")
    frozen_prompt = agent_prompt(frozen_manifest)
    frozen_prompt_sha256 = hashlib.sha256(frozen_prompt.encode("utf-8")).hexdigest()
    baseline_sha256 = tree_hash(state / "baseline")
    if (
        baseline_sha256 != prepared.get("baseline_hash")
        or prepared.get("manifest_sha256") != manifest_fingerprint(frozen_manifest)
        or prepared.get("prompt_sha256") not in {None, frozen_prompt_sha256}
        or agent_prompt(data) != frozen_prompt
        or run.get("prompt_sha256") != frozen_prompt_sha256
        or launch.get("prompt_sha256") != frozen_prompt_sha256
    ):
        raise FactoryError("冻结 D 基线或首次题面已漂移，禁止创建重跑工作区")
    if technical_failure:
        validate_sealed_technical_failure_session(
            previous_run_dir,
            run,
            expected_prompt_sha256=frozen_prompt_sha256,
        )
    evidence = {
        "schema_version": 1,
        "sample_id": data["sample_id"],
        "previous_run_id": previous_run_dir.name,
        "previous_gate_sha256": sha256_file(gate_path),
        "previous_launch_sha256": manifest_fingerprint(launch),
        "input_manifest_sha256": manifest_fingerprint(data),
        "preparation_sha256": preparation_fingerprint(data),
        "baseline_tree_sha256": baseline_sha256,
        "prompt_sha256": frozen_prompt_sha256,
    }
    if technical_failure:
        evidence.update({
            "previous_rejection_kind": "technical_failure",
            "previous_technical_failure_rejection_sha256": sha256_file(
                previous_run_dir / "technical-failure-rejection.json"
            ),
        })
    elif indeterminate_abandonment:
        evidence.update({
            "previous_rejection_kind": "indeterminate_abandonment",
            "previous_indeterminate_abandonment_sha256": sha256_file(
                previous_run_dir / "indeterminate-abandonment.json"
            ),
        })
    return evidence


def validate_rejected_rerun_authorization(
    data: dict[str, Any],
    run_dir: Path,
) -> dict[str, Any] | None:
    """校验新 run 中的显式重跑授权；首个 run 返回 None。"""
    authorization_path = run_dir / "rejected-rerun-authorization.json"
    if not os.path.lexists(str(authorization_path)):
        return None
    require_trusted_regular_file(authorization_path, "重跑授权")
    require_no_link_components(authorization_path, run_dir, "重跑授权")
    authorization = load_json(authorization_path)
    previous_run_id = authorization.get("previous_run_id")
    if not isinstance(previous_run_id, str):
        raise FactoryError("重跑授权缺少上一 run 身份")
    previous_run_dir = RUNS / validated_id(data["sample_id"], "sample_id") / validated_id(
        previous_run_id, "run_id"
    )
    expected = {
        **rejected_run_rerun_evidence(data, previous_run_dir, require_latest=False),
        "new_run_id": run_dir.name,
        "authorized_at": authorization.get("authorized_at"),
        "mode": "controller_explicit_fresh_run_after_rejected_gate",
    }
    if (
        latest_run(data["sample_id"]).resolve() != run_dir.resolve()
        or
        set(authorization) != set(expected)
        or authorization != expected
        or not isinstance(authorization.get("authorized_at"), str)
        or not authorization.get("authorized_at")
    ):
        raise FactoryError("重跑授权与上一 rejected gate、冻结 D 基线或当前 run 不一致")
    return authorization


def commit_task_agent_launch(
    data: dict[str, Any],
    run_dir: Path,
    prompt: str,
    command: list[str],
    workspace_before_sha256: str,
) -> dict[str, Any]:
    """在启动进程前原子消费当前 run 的唯一调用权。"""
    sample_id = validated_id(data["sample_id"], "sample_id")
    validate_one_shot_task_command(command, prompt)
    command_template = task_command_template(command)
    record = {
        "sample_id": sample_id,
        "role": "task_agent",
        "manifest_sha256": manifest_fingerprint(data),
        "run_id": run_dir.name,
        "prompt_sha256": hashlib.sha256(prompt.encode("utf-8")).hexdigest(),
        "command_sha256": hashlib.sha256(
            json.dumps(command, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        ).hexdigest(),
        "command_template_sha256": hashlib.sha256(
            json.dumps(command_template, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        ).hexdigest(),
        "prompt_count": 1,
        "exec_count": 1,
        "workspace_before_sha256": workspace_before_sha256,
        "status": "launch_committed",
        "committed_at": utc_now(),
    }
    current_launch = task_agent_launch(sample_id, run_dir.name)
    if current_launch is not None:
        raise FactoryError(
            "当前 run 已经消费唯一 Task Agent 调用权："
            f"run_id={run_dir.name} status={current_launch['status']}；禁止续跑或会话内重试"
        )
    prior_launch = task_agent_launch(sample_id)
    rerun_authorization = validate_rejected_rerun_authorization(data, run_dir)
    if prior_launch is None and rerun_authorization is not None:
        raise FactoryError("首个 run 不允许携带 rejected 重跑授权")
    if prior_launch is not None:
        if rerun_authorization is None:
            raise FactoryError(
                "该样本已有 Task Agent run，禁止重试或续跑；只有上一 run 完整 gate=rejected 后，"
                "主控制器才能显式创建全新 run"
            )
        if rerun_authorization.get("previous_run_id") != prior_launch.get("run_id"):
            raise FactoryError("重跑授权没有绑定最近一次 Task Agent run")
    connection = queue_connection()
    try:
        connection.execute("BEGIN IMMEDIATE")
        existing = connection.execute(
            "SELECT run_id, status FROM task_agent_launches WHERE sample_id = ? AND run_id = ?",
            (sample_id, run_dir.name),
        ).fetchone()
        if existing is not None:
            connection.rollback()
            raise FactoryError(
                "当前 run 已经消费唯一 Task Agent 调用权："
                f"run_id={existing['run_id']} status={existing['status']}；禁止续跑或会话内重试"
            )
        latest_existing = connection.execute(
            """
            SELECT run_id, status FROM task_agent_launches
            WHERE sample_id = ? ORDER BY committed_at DESC, run_id DESC LIMIT 1
            """,
            (sample_id,),
        ).fetchone()
        if (
            latest_existing is not None
            and (
                rerun_authorization is None
                or rerun_authorization.get("previous_run_id") != latest_existing["run_id"]
            )
        ):
            connection.rollback()
            raise FactoryError("并发状态已改变，重跑授权不再绑定最近一次 run")
        connection.execute(
            """
            INSERT INTO task_agent_launches(
                sample_id, role, manifest_sha256, run_id, prompt_sha256, command_sha256,
                command_template_sha256,
                prompt_count, exec_count,
                workspace_before_sha256, status, committed_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                record["sample_id"], record["role"], record["manifest_sha256"], record["run_id"],
                record["prompt_sha256"], record["command_sha256"],
                record["command_template_sha256"], record["prompt_count"],
                record["exec_count"], record["workspace_before_sha256"],
                record["status"], record["committed_at"],
            ),
        )
        connection.commit()
        return record
    finally:
        connection.close()


def update_task_agent_launch(sample_id: str, run_id: str, status: str, **fields: Any) -> dict[str, Any]:
    allowed_statuses = {"running", "completed", "failed", "indeterminate"}
    if status not in allowed_statuses:
        raise FactoryError(f"非法 Task Agent 调用状态: {status}")
    allowed_fields = {"started_at", "finished_at", "returncode", "timed_out", "error"}
    if set(fields) - allowed_fields:
        raise FactoryError("Task Agent 调用账本包含不允许更新的字段")
    assignments = ["status = ?"] + [f"{name} = ?" for name in fields]
    values = [status, *fields.values(), validated_id(sample_id, "sample_id"), run_id]
    connection = queue_connection()
    try:
        cursor = connection.execute(
            f"UPDATE task_agent_launches SET {', '.join(assignments)} WHERE sample_id = ? AND run_id = ?",
            values,
        )
        connection.commit()
        if cursor.rowcount != 1:
            raise FactoryError("Task Agent 调用账本与当前 run 不一致")
        row = connection.execute(
            "SELECT * FROM task_agent_launches WHERE sample_id = ? AND run_id = ?",
            (sample_id, run_id),
        ).fetchone()
        return dict(row)
    finally:
        connection.close()


def publication_job(sample_id: str, run_id: str) -> dict[str, Any] | None:
    connection = queue_connection()
    try:
        row = connection.execute(
            "SELECT * FROM publication_jobs WHERE sample_id = ? AND run_id = ?",
            (validated_id(sample_id, "sample_id"), validated_id(run_id, "run_id")),
        ).fetchone()
        return dict(row) if row is not None else None
    finally:
        connection.close()


def commit_publication_job(bindings: dict[str, str]) -> dict[str, Any]:
    required = {
        "sample_id", "run_id", "gate_sha256", "submission_audit_sha256",
        "review_validation_sha256", "verify_sha256", "candidate_manifest_sha256",
        "publication_manifest_sha256", "public_test_bundle_sha256",
        "input_manifest_sha256", "source_allowlist_sha256", "policy_sha256",
    }
    if set(bindings) != required:
        raise FactoryError("publication job 绑定字段不完整")
    now = utc_now()
    record = {**bindings, "status": "preparing", "created_at": now, "updated_at": now}
    connection = queue_connection()
    try:
        connection.execute("BEGIN IMMEDIATE")
        existing = connection.execute(
            "SELECT * FROM publication_jobs WHERE sample_id = ? AND run_id = ?",
            (bindings["sample_id"], bindings["run_id"]),
        ).fetchone()
        if existing is not None:
            existing_record = dict(existing)
            immutable = {key: existing_record.get(key) for key in required}
            if immutable != bindings:
                connection.rollback()
                raise FactoryError("既有发布任务与当前验收产物哈希不一致，禁止覆盖")
            connection.rollback()
            return existing_record
        connection.execute(
            """
            INSERT INTO publication_jobs(
                sample_id, run_id, status, gate_sha256, submission_audit_sha256,
                review_validation_sha256, verify_sha256, candidate_manifest_sha256,
                publication_manifest_sha256, public_test_bundle_sha256,
                input_manifest_sha256, source_allowlist_sha256, policy_sha256, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                record["sample_id"], record["run_id"], record["status"], record["gate_sha256"],
                record["submission_audit_sha256"], record["review_validation_sha256"],
                record["verify_sha256"], record["candidate_manifest_sha256"],
                record["publication_manifest_sha256"], record["public_test_bundle_sha256"],
                record["input_manifest_sha256"], record["source_allowlist_sha256"],
                record["policy_sha256"], record["created_at"], record["updated_at"],
            ),
        )
        connection.commit()
        return record
    finally:
        connection.close()


def update_publication_job(
    sample_id: str,
    run_id: str,
    status: str,
    *,
    public_manifest_sha256: str | None = None,
    error: str | None = None,
    remote_url: str | None = None,
    branch_name: str | None = None,
    commit_sha: str | None = None,
    tree_sha: str | None = None,
    push_intent_sha256: str | None = None,
    push_receipt_sha256: str | None = None,
    remote_manifest_sha256: str | None = None,
) -> dict[str, Any]:
    allowed = {
        "preparing", "publication-blocked", "awaiting-publish-configuration",
        "publishing", "published",
    }
    if status not in allowed:
        raise FactoryError(f"非法发布准备状态: {status}")
    connection = queue_connection()
    try:
        sample_id = validated_id(sample_id, "sample_id")
        run_id = validated_id(run_id, "run_id")
        connection.execute("BEGIN IMMEDIATE")
        current = connection.execute(
            "SELECT status FROM publication_jobs WHERE sample_id = ? AND run_id = ?",
            (sample_id, run_id),
        ).fetchone()
        if current is None:
            connection.rollback()
            raise FactoryError("找不到对应的发布准备任务")
        transitions = {
            "preparing": {"publication-blocked", "awaiting-publish-configuration"},
            "awaiting-publish-configuration": {"publication-blocked", "publishing"},
            "publishing": {"publication-blocked", "published"},
            "published": set(),
            "publication-blocked": set(),
        }
        if status not in transitions.get(str(current["status"]), set()):
            connection.rollback()
            raise FactoryError(f"非法发布准备状态迁移: {current['status']} -> {status}")
        cursor = connection.execute(
            """
            UPDATE publication_jobs
            SET status = ?, public_manifest_sha256 = ?, updated_at = ?, error = ?,
                remote_url = ?, branch_name = ?, commit_sha = ?, tree_sha = ?,
                push_intent_sha256 = ?, push_receipt_sha256 = ?, remote_manifest_sha256 = ?
            WHERE sample_id = ? AND run_id = ?
            """,
            (
                status, public_manifest_sha256, utc_now(), error,
                remote_url, branch_name, commit_sha, tree_sha,
                push_intent_sha256, push_receipt_sha256, remote_manifest_sha256,
                sample_id, run_id,
            ),
        )
        if cursor.rowcount != 1:
            connection.rollback()
            raise FactoryError("找不到对应的发布准备任务")
        connection.commit()
        row = connection.execute(
            "SELECT * FROM publication_jobs WHERE sample_id = ? AND run_id = ?",
            (sample_id, run_id),
        ).fetchone()
        return dict(row)
    finally:
        connection.close()


def validated_id(value: Any, field: str) -> str:
    if not isinstance(value, str) or not SAFE_ID.fullmatch(value):
        raise FactoryError(f"{field} 必须是安全的非空标识符: {value!r}")
    return value


def contains_chinese(value: Any) -> bool:
    return isinstance(value, str) and len(CHINESE_TEXT.findall(value)) >= 2


def hygiene_policy_sha256() -> str:
    scanner_functions = (
        normalized_hygiene_text,
        hygiene_search_views,
        compact_hygiene_text,
        marker_encoded_forms,
        text_hygiene_findings,
        opaque_agent_prompt_findings,
        publication_path_findings,
        binary_trace_findings,
        _tree_entries_without_following_links,
        publication_file_manifest,
        publication_manifest_sha256,
        scan_publication_tree,
        scan_publication_text_file,
        publication_source_allowlist,
        copy_publication_source_tree,
    )
    payload = {
        "version": PUBLICATION_POLICY_VERSION,
        "implementation_sha256": hashlib.sha256(
            "\n\n".join(inspect.getsource(function) for function in scanner_functions).encode("utf-8")
        ).hexdigest(),
        "archives": PUBLICATION_ARCHIVE_SUFFIXES,
        "forbidden_components": sorted(PUBLICATION_FORBIDDEN_PATH_COMPONENTS),
        "forbidden_names": sorted(PUBLICATION_FORBIDDEN_PATH_NAMES),
        "forbidden_suffixes": PUBLICATION_FORBIDDEN_FILE_SUFFIXES,
        "forbidden_path_fragments": PUBLICATION_FORBIDDEN_PATH_FRAGMENTS,
        "publication_markers": {
            name: list(values) for name, values in sorted(PUBLICATION_TRACE_MARKERS.items())
        },
        "prompt_markers": {
            name: list(values) for name, values in sorted(PROMPT_ORCHESTRATION_MARKERS.items())
        },
        "opaque_agent_prompt": {
            "max_chars": OPAQUE_AGENT_PROMPT_MAX_CHARS,
            "forbidden_rules": {
                name: pattern.pattern for name, pattern in sorted(OPAQUE_AGENT_PROMPT_FORBIDDEN.items())
            },
        },
    }
    return manifest_fingerprint(payload)


_CONFUSABLE_TRANSLATION = str.maketrans({
    # 仅映射最常用于绕过品牌词扫描的西里尔字符；混合脚本本身也会单独报错。
    "а": "a", "с": "c", "ԁ": "d", "е": "e", "і": "i", "ӏ": "l",
    "о": "o", "р": "p", "ѕ": "s", "х": "x", "у": "y",
    # 常见希腊同形字。
    "α": "a", "ε": "e", "ι": "i", "κ": "k", "ο": "o", "ρ": "p",
    "τ": "t", "υ": "y", "χ": "x",
})


def unsafe_format_character(char: str) -> bool:
    category = unicodedata.category(char)
    return (
        char in UNSAFE_FORMAT_CHARACTERS
        or category in {"Cf", "Mn", "Me", "Cs", "Co"}
        or (category == "Cc" and char not in {"\n", "\r", "\t"})
    )


def unsafe_format_character_counts(value: str) -> dict[str, int]:
    """Count unsafe normalized code points without conflating different characters."""
    counts: dict[str, int] = {}
    for char in unicodedata.normalize("NFKC", value):
        if not unsafe_format_character(char):
            continue
        codepoint = f"U+{ord(char):04X}"
        counts[codepoint] = counts.get(codepoint, 0) + 1
    return counts


def normalized_hygiene_text(value: str) -> tuple[str, list[str]]:
    normalized = unicodedata.normalize("NFKC", value)
    format_findings = sorted(unsafe_format_character_counts(value))
    visible = "".join(char for char in normalized if not unsafe_format_character(char))
    return visible.casefold().translate(_CONFUSABLE_TRANSLATION), format_findings


def hygiene_search_views(value: str) -> tuple[list[str], list[str]]:
    """返回规范文本及常见文本编码的单层解码视图。

    解码仅用于拒绝判定，结果不会被执行、记录或回显。单层解码可覆盖常见的
    Unicode/hex/HTML 百分号转义，同时避免递归解码造成无界工作量。
    """
    normalized, unsafe_characters = normalized_hygiene_text(value)
    views = {normalized}

    def decode_backslash(match: re.Match[str]) -> str:
        token = match.group(0)
        try:
            return chr(int(token[2:], 16))
        except (ValueError, OverflowError):
            return token

    def decode_html_number(match: re.Match[str]) -> str:
        token = match.group(0)
        try:
            value = int(match.group(1), 16) if match.group(1) else int(match.group(2), 10)
            return chr(value)
        except (ValueError, OverflowError):
            return token

    escaped = re.sub(r"\\u[0-9a-f]{4}|\\U[0-9a-f]{8}|\\x[0-9a-f]{2}", decode_backslash, normalized)
    html_decoded = re.sub(
        r"&#(?:x([0-9a-f]{1,6})|([0-9]{1,7}));?",
        decode_html_number,
        normalized,
    )
    percent_decoded = re.sub(
        r"%([0-9a-f]{2})",
        lambda match: chr(int(match.group(1), 16)),
        normalized,
    )
    for decoded in (escaped, html_decoded, percent_decoded):
        views.add(normalized_hygiene_text(decoded)[0])
    return sorted(views), unsafe_characters


def compact_hygiene_text(value: str) -> str:
    return "".join(char for char in value if char.isalnum())


def marker_encoded_forms(variant: str) -> set[str]:
    if not variant.isascii() or len(variant) < 4:
        return set()
    forms: set[str] = set()
    for spelling in {variant, variant.lower(), variant.upper(), variant.title()}:
        raw = spelling.encode("ascii")
        encoded = base64.b64encode(raw).decode("ascii")
        forms.add(encoded.casefold())
        forms.add(encoded.rstrip("=").casefold())
        forms.add(raw.hex().casefold())
    return forms


def text_hygiene_findings(
    value: str,
    *,
    location: str,
    prompt_scope: bool = False,
) -> list[dict[str, Any]]:
    """扫描控制信息、高置信生成式工具标识、主机路径和凭据形态。

    报告只记录规则编号和位置，不回显原文、密钥或提示词片段。
    """
    markers = PROMPT_ORCHESTRATION_MARKERS if prompt_scope else PUBLICATION_TRACE_MARKERS
    search_views, format_characters = hygiene_search_views(value)
    normalized = search_views[0]
    compact_views = {compact_hygiene_text(view) for view in search_views}
    findings: list[dict[str, Any]] = []
    for codepoint in format_characters:
        findings.append({"location": location, "rule": "unsafe_format_character", "detail": codepoint})
    for marker_id, variants in markers.items():
        matched = False
        for variant in variants:
            normalized_variant = normalized_hygiene_text(variant)[0]
            compact_variant = compact_hygiene_text(normalized_variant)
            single_token = re.fullmatch(r"[a-z0-9]+", normalized_variant) is not None
            if single_token:
                token_pattern = re.compile(
                    rf"(?<![a-z0-9]){re.escape(normalized_variant)}(?![a-z0-9])"
                )
                matched = any(token_pattern.search(view) for view in search_views)
                if not matched and len(normalized_variant) >= 4:
                    separated_pattern = re.compile(
                        r"(?<![a-z0-9])"
                        + r"[^a-z0-9]+".join(re.escape(char) for char in normalized_variant)
                        + r"(?![a-z0-9])"
                    )
                    matched = any(separated_pattern.search(view) for view in search_views)
            elif any(normalized_variant in view for view in search_views):
                matched = True
            if (
                not matched
                and not single_token
                and len(compact_variant) >= 4
                and any(compact_variant in view for view in compact_views)
            ):
                matched = True
            if not matched and any(
                encoded in view
                for encoded in marker_encoded_forms(variant)
                for view in search_views
            ):
                matched = True
            if matched:
                break
        if matched:
            findings.append({"location": location, "rule": "trace_marker", "detail": marker_id})
    if any(re.search(r"(?<![a-z0-9])(?:ai|llm|gpt(?:-[a-z0-9._-]+)?)(?![a-z0-9])", view) for view in search_views):
        findings.append({"location": location, "rule": "ai_token", "detail": "standalone_token"})
    if prompt_scope and any(
        re.search(
            r"(?:使用|调用|交给|让|由|作为|被测|待测).{0,16}"
            r"(?:ai|agent|模型|智能体|编码助手|机器人|glm[-_ ]?\d|mcp)",
            view,
        )
        or re.search(
            r"(?:agent|模型|智能体|编码助手|机器人|glm[-_ ]?\d|mcp).{0,16}"
            r"(?:完成|修复|回答|生成|执行|处理)",
            view,
        )
        or re.search(
            r"(?:(?:自动|批量|编排|调度|流水线).{0,12}(?:workflow|pipeline|工作流)"
            r"|(?:workflow|pipeline|工作流).{0,12}(?:自动|批量|编排|调度|流水线))",
            view,
        )
        for view in search_views
    ):
        findings.append({"location": location, "rule": "orchestration_context", "detail": "execution_metadata"})
    if re.search(r"[a-z][a-z0-9_-]*[\u0370-\u04ff]|[\u0370-\u04ff][a-z0-9_-]*[a-z]", value, re.I):
        findings.append({"location": location, "rule": "mixed_script", "detail": "latin_confusable"})
    if any(
        re.search(
            r"(?i)(?:"
            r"(?<![a-z0-9])[a-z]:[\\/]"
            r"|(?<![:a-z0-9])(?:\\\\|//)[a-z0-9._-]+[\\/]"
            r"|/(?:root|home|users|mnt|tmp|var/tmp|opt|workspace|workspaces)(?:/|\b)"
            r")",
            view,
        )
        for view in search_views
    ):
        findings.append({"location": location, "rule": "host_absolute_path", "detail": "local_path"})
    if any(re.search(r"(?i)\b(?:sk|key|token)-[a-z0-9_-]{12,}\b", view) for view in search_views):
        findings.append({"location": location, "rule": "credential_shape", "detail": "token"})
    if any(re.search(r"(?i)\b(?:api[_-]?key|secret|access[_-]?token)\s*[:=]\s*['\"]?[a-z0-9_./+-]{12,}", view) for view in search_views):
        findings.append({"location": location, "rule": "credential_shape", "detail": "assignment"})
    if any(
        re.search(r"(?i)(?:co-authored-by|generated-by|generated with|assisted-by|assisted by)\s*:?", view)
        for view in search_views
    ):
        findings.append({"location": location, "rule": "generated_attribution", "detail": "trailer"})
    if any(
        re.search(
            r"(?i)(?:generated|written|authored|fixed|assisted).{0,20}"
            r"(?:coding assistant|coding agent|assistant|agent|bot|language model|coder|cursor|glm[-_ ]?\d)",
            view,
        )
        or re.search(
            r"(?:由|使用).{0,12}(?:编码助手|机器人|语言模型|智能体).{0,12}(?:生成|编写|完成|修复)",
            view,
        )
        for view in search_views
    ):
        findings.append({"location": location, "rule": "generated_attribution", "detail": "assistant_context"})
    unique: dict[tuple[str, str, str], dict[str, Any]] = {}
    for item in findings:
        unique[(str(item["location"]), str(item["rule"]), str(item["detail"]))] = item
    return [unique[key] for key in sorted(unique)]


def prompt_hygiene_report(prompt: str) -> dict[str, Any]:
    findings = text_hygiene_findings(prompt, location="rendered_task", prompt_scope=True)
    findings.extend(opaque_agent_prompt_findings(prompt))
    return {
        "schema_version": 1,
        "policy_version": PUBLICATION_POLICY_VERSION,
        "policy_sha256": hygiene_policy_sha256(),
        "content_sha256": hashlib.sha256(prompt.encode("utf-8")).hexdigest(),
        "finding_count": len(findings),
        "findings": findings,
        "hard_pass": not findings,
    }


def prompt_hygiene_reports_compatible(stored: Any, current: Any) -> bool:
    """Accept an older bound scanner version only when its semantic result is identical."""
    if not isinstance(stored, dict) or not isinstance(current, dict):
        return False
    if stored.get("hard_pass") is not True or current.get("hard_pass") is not True:
        return False
    if not re.fullmatch(r"[0-9a-f]{64}", str(stored.get("policy_sha256") or "")):
        return False
    ignored = {"policy_version", "policy_sha256"}
    return (
        {key: value for key, value in stored.items() if key not in ignored}
        == {key: value for key, value in current.items() if key not in ignored}
    )


def require_clean_prompt(prompt: str) -> dict[str, Any]:
    report = prompt_hygiene_report(prompt)
    if report["hard_pass"] is not True:
        rules = ", ".join(sorted({str(item["detail"]) for item in report["findings"]}))
        raise FactoryError(f"发送内容包含内部控制或生成式工具痕迹，禁止启动 CLI：{rules}")
    return report


def opaque_agent_prompt_findings(prompt: str) -> list[dict[str, str]]:
    """Reject task text that reveals controller evidence or turns into a procedure.

    The task process receives one short, natural problem statement.  Test selection,
    source provenance, file/symbol locations and the expected implementation stay on
    the controller side even when they are present in the manifest.
    """
    findings: list[dict[str, str]] = []
    stripped = prompt.strip()
    if prompt != stripped or not stripped:
        findings.append({"location": "rendered_task", "rule": "opaque_prompt_shape", "detail": "surrounding_whitespace"})
    if len(stripped) > OPAQUE_AGENT_PROMPT_MAX_CHARS:
        findings.append({"location": "rendered_task", "rule": "opaque_prompt_shape", "detail": "too_long"})
    if re.search(r"(?:^|\s)(?:[-*#]|\d+[.)、])\s+", stripped):
        findings.append({"location": "rendered_task", "rule": "opaque_prompt_shape", "detail": "structured_list"})
    for detail, pattern in OPAQUE_AGENT_PROMPT_FORBIDDEN.items():
        if pattern.search(stripped):
            findings.append({"location": "rendered_task", "rule": "opaque_prompt_disclosure", "detail": detail})
    unique = {(item["rule"], item["detail"]): item for item in findings}
    return [unique[key] for key in sorted(unique)]


def require_chinese_items(values: Any, label: str, errors: list[str]) -> None:
    if isinstance(values, list):
        for index, value in enumerate(values):
            if not contains_chinese(value):
                errors.append(f"{label}[{index}] 必须包含中文说明")


def changed_test_files(status_lines: Iterable[str]) -> list[str]:
    """从 porcelain-v1 输出提取已修改或未跟踪的 Go 测试路径。"""
    paths: list[str] = []
    for line in status_lines:
        if len(line) < 4:
            continue
        path = line[3:].strip()
        if " -> " in path:
            path = path.rsplit(" -> ", 1)[1]
        path = path.strip('"').replace("\\", "/")
        if path.endswith("_test.go"):
            paths.append(path)
    return sorted(set(paths))


def changed_test_artifacts(status_lines: Iterable[str]) -> list[str]:
    """覆盖 Go 测试源码、testdata/golden 和可能改变测试解析的模块文件。"""
    protected: list[str] = []
    for line in status_lines:
        if len(line) < 4:
            continue
        path = line[3:].strip()
        if " -> " in path:
            path = path.rsplit(" -> ", 1)[1]
        normalized = path.strip('"').replace("\\", "/")
        parts = normalized.lower().split("/")
        name = parts[-1] if parts else ""
        if (
            normalized.endswith("_test.go")
            or "testdata" in parts
            or name.endswith((".golden", ".gold", ".snap"))
            or name in {"go.mod", "go.sum", "go.work", "go.work.sum"}
        ):
            protected.append(normalized)
    return sorted(set(protected))


def validate_manifest(data: dict[str, Any]) -> list[str]:
    errors: list[str] = []

    def required_str(container: dict[str, Any], key: str, label: str) -> str | None:
        value = container.get(key)
        if not isinstance(value, str) or not value.strip():
            errors.append(f"{label} 必须是非空字符串")
            return None
        return value

    for key in ("sample_id", "bug_id"):
        value = required_str(data, key, key)
        if value and not SAFE_ID.fullmatch(value):
            errors.append(f"{key} 只能包含字母、数字、点、下划线和连字符")

    task_type = data.get("task_type")
    if task_type not in ALLOWED_TASKS:
        errors.append("task_type 必须是 bugfix 或 diagnosis")
    category = data.get("bug_category")
    if category not in ALLOWED_CATEGORIES:
        errors.append("bug_category 不在允许集合中")

    source = data.get("source")
    if not isinstance(source, dict):
        errors.append("source 必须是对象")
        source = {}
    for key in ("repo", "base_commit", "fix_commit"):
        required_str(source, key, f"source.{key}")
    for key in ("base_commit", "fix_commit"):
        value = source.get(key)
        if isinstance(value, str) and value.strip() and not FULL_GIT_SHA.fullmatch(value):
            errors.append(f"source.{key} 必须是 40 位小写 Git commit SHA，不能使用分支、标签或短 SHA")
    public_test_paths = source.get("public_test_paths", [])
    if not isinstance(public_test_paths, list) or not all(isinstance(path, str) and path.strip() for path in public_test_paths):
        errors.append("source.public_test_paths 必须是字符串数组")
    else:
        if public_test_paths != sorted(set(public_test_paths)):
            errors.append("source.public_test_paths 必须去重并按路径排序")
        for path in public_test_paths:
            normalized = path.replace("\\", "/")
            parts = normalized.split("/")
            if path != normalized or normalized.startswith("/") or ".." in parts or not normalized.endswith("_test.go"):
                errors.append(f"source.public_test_paths 只能包含仓库内的 *_test.go 相对路径: {path}")
    repository_campaign_id = source.get("repository_campaign_id")
    if repository_campaign_id is not None and (
        not isinstance(repository_campaign_id, str)
        or not SAFE_ID.fullmatch(repository_campaign_id)
    ):
        errors.append("source.repository_campaign_id 必须是合法的非空 campaign 标识")
    if source.get("license_confirmed") is not True:
        errors.append("source.license_confirmed 必须由自动来源门禁写入为 true")
    if source.get("not_from_benchmark") is not True:
        errors.append("source.not_from_benchmark 必须由自动来源门禁写入为 true")
    if source.get("base_commit") == source.get("fix_commit"):
        errors.append("base_commit 与 fix_commit 不能相同")

    go_version = data.get("go_version")
    if not isinstance(go_version, dict):
        errors.append("go_version 必须是对象")
        go_version = {}
    for key in ("toolchain", "go_mod"):
        required_str(go_version, key, f"go_version.{key}")
    if go_version.get("gotooolchain") != "local":
        errors.append("go_version.gotooolchain 必须固定为 local")

    repro = data.get("reproduction")
    if not isinstance(repro, dict):
        errors.append("reproduction 必须是对象")
        repro = {}
    for field, label in (
        ("verify_cmds", "目标复现"),
        ("unit_test_cmds", "单元测试"),
        ("integration_test_cmds", "集成测试"),
    ):
        commands = repro.get(field)
        if not isinstance(commands, list) or not commands or not all(
            isinstance(command, str) and command.strip() for command in commands
        ):
            errors.append(f"reproduction.{field} 必须是非空命令数组（{label}）")
    regression_cmds = repro.get("regression_cmds")
    if task_type == "bugfix" and (not isinstance(regression_cmds, list) or not regression_cmds):
        errors.append("bugfix 必须提供 reproduction.regression_cmds")
    command_groups = {
        "verify_cmds": repro.get("verify_cmds"),
        "unit_test_cmds": repro.get("unit_test_cmds"),
        "integration_test_cmds": repro.get("integration_test_cmds"),
        "regression_cmds": repro.get("regression_cmds", []),
    }
    forbidden_shell_syntax = re.compile(r"(?:\|\||&&|[|;<>]|`|\$\(|\r|\n)")
    for field, commands in command_groups.items():
        if not isinstance(commands, list):
            continue
        for index, command in enumerate(commands):
            if not isinstance(command, str) or not command.strip():
                continue
            try:
                tokens = tuple(shlex.split(command, posix=True))
            except ValueError:
                errors.append(f"reproduction.{field}[{index}] 无法可靠解析")
                continue
            if tokens[:2] != ("go", "test"):
                errors.append(f"reproduction.{field}[{index}] 必须是直接的 go test 命令")
            if forbidden_shell_syntax.search(command):
                errors.append(f"reproduction.{field}[{index}] 禁止管道、重定向或复合 shell 语法")
            if not (
                "-count=1" in tokens
                or any(tokens[position:position + 2] == ("-count", "1") for position in range(len(tokens) - 1))
            ):
                errors.append(f"reproduction.{field}[{index}] 必须显式使用 -count=1 禁用测试缓存")
    repeat = repro.get("repeat")
    minimum_repeat = int((load_defaults().get("production_policy") or {}).get("minimum_reproduction_repeat", 20))
    if not isinstance(repeat, int) or isinstance(repeat, bool) or repeat < minimum_repeat:
        errors.append(f"reproduction.repeat 必须是至少 {minimum_repeat} 的整数")

    runner = data.get("runner")
    if not isinstance(runner, dict):
        errors.append("runner 必须是对象")
        runner = {}
    if runner.get("type") not in {"docker", "host"}:
        errors.append("runner.type 必须是 docker 或 host")
    if runner.get("type") == "docker" and not isinstance(runner.get("image"), str):
        errors.append("docker runner 必须提供 image")
    if runner.get("type") == "docker" and runner.get("user") not in (None, "65534:65534"):
        errors.append("docker runner.user 只能使用固定的 65534:65534")
    module_mode = runner.get("go111module")
    if module_mode not in (None, "off"):
        errors.append("runner.go111module 只允许省略或固定为 off")
    if go_version.get("go_mod") == "none" and module_mode != "off":
        errors.append("无 go.mod 的历史源码必须显式固定 runner.go111module=off")
    if go_version.get("go_mod") != "none" and module_mode is not None:
        errors.append("存在 go.mod 的源码禁止覆盖 GO111MODULE")

    query = required_str(data, "user_query", "user_query") or ""
    if query and not contains_chinese(query):
        errors.append("user_query 必须使用中文")
    if query:
        query_findings = text_hygiene_findings(query, location="user_query", prompt_scope=True)
        query_findings.extend(opaque_agent_prompt_findings(query))
        if query_findings:
            details = ", ".join(sorted({str(item["detail"]) for item in query_findings}))
            errors.append(f"user_query 不是简短、无答案泄漏的问题描述: {details}")
    if task_type == "diagnosis" and not any(x in query for x in ("不要改", "先别改", "不改代码", "只排查", "仅诊断")):
        errors.append("diagnosis 的 user_query 必须明确要求不要改代码")

    root_cause = data.get("gold_root_cause")
    if not isinstance(root_cause, dict):
        errors.append("gold_root_cause 必须是对象")
    else:
        for key in ("file", "symbol", "mechanism"):
            required_str(root_cause, key, f"gold_root_cause.{key}")
        mechanism = root_cause.get("mechanism")
        if isinstance(mechanism, str) and mechanism.strip() and not contains_chinese(mechanism):
            errors.append("gold_root_cause.mechanism 必须使用中文")
        evidence = root_cause.get("evidence")
        if not isinstance(evidence, list) or not evidence:
            errors.append("gold_root_cause.evidence 必须是非空数组")
        else:
            require_chinese_items(evidence, "gold_root_cause.evidence", errors)

    criteria = data.get("success_criteria")
    if not isinstance(criteria, list) or not criteria:
        errors.append("success_criteria 必须是非空数组")
    else:
        require_chinese_items(criteria, "success_criteria", errors)
    risks = data.get("author_risks")
    if risks is not None:
        if not isinstance(risks, list):
            errors.append("author_risks 必须是数组")
        else:
            require_chinese_items(risks, "author_risks", errors)
    scope_reason = repro.get("regression_scope_reason") if isinstance(repro, dict) else None
    if isinstance(scope_reason, str) and scope_reason.strip() and not contains_chinese(scope_reason):
        errors.append("reproduction.regression_scope_reason 必须使用中文")
    generator = data.get("generator")
    if not isinstance(generator, dict):
        errors.append("generator 必须是对象")
    else:
        if "codex_bin" in generator:
            errors.append("generator.codex_bin 禁止由 manifest 覆盖；Codex launcher 只能由 config/default.json 固定")
        required_str(generator, "model", "generator.model")
        effort = generator.get("reasoning_effort")
        if effort is not None and effort not in {"none", "low", "medium", "high", "xhigh", "max", "ultra"}:
            errors.append("generator.reasoning_effort 不受支持")
        timeout = generator.get("timeout_seconds")
        if timeout is not None and (not isinstance(timeout, int) or timeout < 1):
            errors.append("generator.timeout_seconds 必须是正整数")
    publication = data.get("publication", {})
    if not isinstance(publication, dict):
        errors.append("publication 必须是对象")
    else:
        unknown_publication_keys = set(publication) - {
            "allow_new_source_paths", "public_commit_message",
        }
        if unknown_publication_keys:
            errors.append("publication 含未识别字段: " + ", ".join(sorted(unknown_publication_keys)))
        allow_new_paths = publication.get("allow_new_source_paths", [])
        if not isinstance(allow_new_paths, list) or not all(
            isinstance(item, str) and item.strip() for item in allow_new_paths
        ):
            errors.append("publication.allow_new_source_paths 必须是相对文件路径数组")
        else:
            normalized_paths: list[str] = []
            for item in allow_new_paths:
                normalized = item.replace("\\", "/")
                parts = normalized.split("/")
                if (
                    item != normalized
                    or normalized.startswith("/")
                    or any(part in {"", ".", ".."} for part in parts)
                    or publication_path_findings(normalized)
                ):
                    errors.append(f"publication.allow_new_source_paths 含不安全路径: {item}")
                normalized_paths.append(normalized)
            if len(normalized_paths) != len(set(normalized_paths)):
                errors.append("publication.allow_new_source_paths 禁止重复")
        commit_message = publication.get("public_commit_message")
        if commit_message is not None:
            if (
                not isinstance(commit_message, str)
                or not commit_message.strip()
                or commit_message != commit_message.strip()
                or len(commit_message) > 120
                or "\n" in commit_message
                or "\r" in commit_message
                or text_hygiene_findings(
                    commit_message, location="publication.public_commit_message"
                )
            ):
                errors.append("publication.public_commit_message 必须是无内部痕迹的单行中性提交消息")
    return errors


def require_valid(data: dict[str, Any]) -> None:
    errors = validate_manifest(data)
    if errors:
        raise FactoryError("manifest 未通过校验:\n- " + "\n- ".join(errors))


def canonical_github_repo_url(value: Any) -> str | None:
    """仅接受无歧义的公开 GitHub HTTPS 仓库 URL。"""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = urlsplit(value.strip())
        port = parsed.port
    except ValueError:
        return None
    if (
        parsed.scheme != "https"
        or parsed.hostname != "github.com"
        or parsed.username is not None
        or parsed.password is not None
        or port is not None
        or parsed.query
        or parsed.fragment
    ):
        return None
    parts = [part for part in parsed.path.strip("/").split("/") if part]
    if len(parts) != 2:
        return None
    owner, repository = parts
    repository = repository.removesuffix(".git")
    if (
        not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]*", owner)
        or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", repository)
        or repository in {".", ".."}
    ):
        return None
    return f"https://github.com/{owner}/{repository}"


def github_repo_identity(value: Any) -> str | None:
    """返回 GitHub 不区分大小写的 owner/repository 身份。"""
    canonical = canonical_github_repo_url(value)
    if canonical is None:
        return None
    owner, repository = urlsplit(canonical).path.strip("/").split("/")
    return f"{owner.casefold()}/{repository.casefold()}"


def source_exclusion_and_uniqueness_errors(
    data: dict[str, Any],
    *,
    policy: dict[str, Any] | None = None,
    samples_root: Path | None = None,
) -> list[str]:
    """拒绝排除项与跨 campaign 仓库复用；同一 campaign 可处理多个 commit。"""
    errors: list[str] = []
    source = data.get("source")
    if not isinstance(source, dict):
        return errors
    if policy is None:
        configured = load_defaults().get("source_policy")
        policy = configured if isinstance(configured, dict) else {}
    upstream = source.get("upstream_repo")
    identity = github_repo_identity(upstream)
    base = source.get("base_commit")
    fix = source.get("fix_commit")
    commits = {
        value for value in (base, fix)
        if isinstance(value, str) and FULL_GIT_SHA.fullmatch(value)
    }
    campaign_scope = policy.get("repository_claim_scope") == "campaign"
    current_campaign = source.get("repository_campaign_id")

    excluded_repositories = policy.get("excluded_repositories", [])
    if not isinstance(excluded_repositories, list):
        errors.append("source_policy.excluded_repositories 必须是数组")
        excluded_repositories = []
    for index, value in enumerate(excluded_repositories):
        excluded_identity = github_repo_identity(value)
        if excluded_identity is None:
            errors.append(f"source_policy.excluded_repositories[{index}] 不是合法 GitHub 仓库 URL")
        elif identity is not None and identity == excluded_identity:
            errors.append(f"上游仓库已在明确排除列表中，禁止再次选题: {upstream}")

    excluded_owners = policy.get("excluded_repository_owners", [])
    if not isinstance(excluded_owners, list):
        errors.append("source_policy.excluded_repository_owners 必须是数组")
        excluded_owners = []
    normalized_owners: set[str] = set()
    for index, value in enumerate(excluded_owners):
        if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]*", value):
            errors.append(f"source_policy.excluded_repository_owners[{index}] 不是合法 GitHub owner")
        else:
            normalized_owners.add(value.casefold())
    if identity is not None and identity.split("/", 1)[0] in normalized_owners:
        errors.append(f"上游仓库所属 GitHub 组织已在排除列表中，禁止再次选题: {upstream}")

    excluded_commits = policy.get("excluded_commits", [])
    if not isinstance(excluded_commits, list):
        errors.append("source_policy.excluded_commits 必须是数组")
        excluded_commits = []
    for index, item in enumerate(excluded_commits):
        if not isinstance(item, dict):
            errors.append(f"source_policy.excluded_commits[{index}] 必须是对象")
            continue
        excluded_identity = github_repo_identity(item.get("repository"))
        excluded_commit = item.get("commit")
        if excluded_identity is None:
            errors.append(f"source_policy.excluded_commits[{index}].repository 不是合法 GitHub 仓库 URL")
        if not isinstance(excluded_commit, str) or not FULL_GIT_SHA.fullmatch(excluded_commit):
            errors.append(f"source_policy.excluded_commits[{index}].commit 必须是 40 位小写 Git commit SHA")
            continue
        if identity is not None and identity == excluded_identity and excluded_commit in commits:
            errors.append(f"上游 commit 已在明确排除列表中，禁止再次选题: {excluded_commit}")

    if identity is None or not commits:
        return errors
    if not (
        campaign_scope
        or policy.get("forbid_cross_campaign_reuse") is True
        or policy.get("reject_repository_reuse_across_samples", True) is True
        or policy.get("reject_commit_reuse_across_samples", True) is True
    ):
        return errors

    sample_root = samples_root if samples_root is not None else ROOT / "samples"
    current_fingerprint = manifest_fingerprint(data)
    for path in sorted(sample_root.glob("*/manifest.json")):
        try:
            historical = load_json(path)
        except FactoryError as exc:
            errors.append(f"无法读取历史样本来源，唯一性门禁失败关闭: {exc}")
            continue
        # 正在校验的已入库 manifest 会在 samples 中看到自己；完整内容相同时不计为重复。
        if manifest_fingerprint(historical) == current_fingerprint:
            continue
        historical_source = historical.get("source")
        if not isinstance(historical_source, dict):
            continue
        historical_identity = github_repo_identity(historical_source.get("upstream_repo"))
        historical_commits = {
            value for value in (historical_source.get("base_commit"), historical_source.get("fix_commit"))
            if isinstance(value, str) and FULL_GIT_SHA.fullmatch(value)
        }
        historical_sample_id = historical.get("sample_id") or path.parent.name
        if historical_identity == identity:
            historical_campaign = historical_source.get("repository_campaign_id")
            if campaign_scope or policy.get("forbid_cross_campaign_reuse") is True:
                if not isinstance(current_campaign, str) or not SAFE_ID.fullmatch(current_campaign):
                    errors.append("同一仓库的样本必须绑定合法 source.repository_campaign_id")
                elif historical_campaign != current_campaign:
                    errors.append(
                        f"上游仓库已由另一 campaign 的样本 {historical_sample_id} 独占，禁止跨 campaign 复用: {upstream}"
                    )
            elif policy.get("reject_repository_reuse_across_samples", True) is True:
                errors.append(f"上游仓库已由样本 {historical_sample_id} 使用，禁止重复选题: {upstream}")
        reused_commits = sorted(commits & historical_commits)
        if (
            policy.get("reject_commit_reuse_across_samples", True) is True
            and reused_commits
        ):
            errors.append(
                f"上游 commit 已由样本 {historical_sample_id} 使用，禁止重复选题: "
                + ", ".join(reused_commits)
            )
    return errors


def git_readonly_environment() -> dict[str, str]:
    environment = {
        key: os.environ[key]
        for key in (
            "PATH", "SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT",
            "TEMP", "TMP", "TMPDIR",
        )
        if key in os.environ
    }
    environment.update({
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_NO_LAZY_FETCH": "1",
        "GIT_NO_REPLACE_OBJECTS": "1",
        "GIT_OPTIONAL_LOCKS": "0",
        "GIT_TERMINAL_PROMPT": "0",
        "GCM_INTERACTIVE": "never",
        "LC_ALL": "C",
    })
    return environment


def git_blob_sha256(repo: Path, commit: str, relative_path: str) -> str | None:
    normalized = relative_path.replace("\\", "/")
    if normalized.startswith("/") or ".." in normalized.split("/") or not normalized:
        return None
    result = subprocess.run(
        ["git", "-C", str(repo), "show", f"{commit}:{normalized}"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=120,
        check=False,
        env=git_readonly_environment(),
    )
    if result.returncode != 0:
        return None
    return hashlib.sha256(result.stdout).hexdigest()


def cross_host_path_identity(value: Any) -> str | None:
    """Return one stable identity for the same NTFS path in Windows and WSL.

    Source-import evidence may be produced in WSL while later controller stages
    run on Windows.  ``/mnt/c/x`` and ``C:\\x`` therefore need to compare as the
    same path without weakening comparisons for ordinary POSIX paths.
    """
    if not isinstance(value, (str, Path)) or not str(value).strip():
        return None
    raw = str(value).strip().replace("\\", "/")
    wsl_match = re.fullmatch(r"/mnt/([A-Za-z])(?:/(.*))?", raw)
    drive_match = re.fullmatch(r"([A-Za-z]):(?:/(.*))?", raw)
    if wsl_match or drive_match:
        match = wsl_match or drive_match
        assert match is not None
        tail = match.group(2) or ""
        windows_path = f"{match.group(1)}:/{tail}"
        return ntpath.normcase(ntpath.normpath(windows_path)).replace("\\", "/")
    try:
        return Path(raw).expanduser().resolve().as_posix()
    except (OSError, RuntimeError):
        return None


def automated_source_policy_errors(data: dict[str, Any]) -> list[str]:
    """验证真实上游提交及 v2 导入证据；任何 fixture 或旧合成镜像均失败关闭。"""
    errors: list[str] = []
    source = data.get("source")
    if not isinstance(source, dict):
        return ["source 必须是对象"]
    repo_value = source.get("repo")
    if not isinstance(repo_value, str) or not repo_value.strip():
        return ["source.repo 必须是非空路径"]
    repo = Path(repo_value).expanduser().resolve()
    fixture_root = (ROOT / "fixtures" / "source-repos").resolve()
    if inside(repo, fixture_root):
        return ["内置 fixture 只允许独立 smoke/test，禁止进入正式 pipeline、gate 或 export"]

    production = load_defaults().get("production_policy") or {}
    runner = data.get("runner")
    if production.get("require_docker_runner", True) is True:
        if not isinstance(runner, dict) or runner.get("type") != "docker":
            errors.append("生产候选必须使用 docker runner；host runner 只允许本地开发测试")
        elif runner.get("network", "none") != "none":
            errors.append("生产 docker runner 必须设置 network=none")

    base = source.get("base_commit")
    fix = source.get("fix_commit")
    upstream_base = source.get("upstream_base_commit")
    upstream_fix = source.get("upstream_fix_commit")
    for field, value in (
        ("base_commit", base),
        ("fix_commit", fix),
        ("upstream_base_commit", upstream_base),
        ("upstream_fix_commit", upstream_fix),
    ):
        if not isinstance(value, str) or not FULL_GIT_SHA.fullmatch(value):
            errors.append(f"source.{field} 必须是 40 位小写 Git commit SHA")
    if base != upstream_base:
        errors.append("source.base_commit 必须与真实 upstream_base_commit 完全相同，禁止合成镜像 commit")
    if fix != upstream_fix:
        errors.append("source.fix_commit 必须与真实 upstream_fix_commit 完全相同，禁止合成镜像 commit")

    policy = load_defaults().get("source_policy") or {}
    upstream = source.get("upstream_repo")
    canonical_upstream = canonical_github_repo_url(upstream)
    if policy.get("public_github_only") is True and canonical_upstream is None:
        errors.append("生产候选必须使用规范的公开 GitHub HTTPS 仓库 URL")
    elif canonical_upstream != upstream:
        errors.append(f"source.upstream_repo 必须使用规范 URL: {canonical_upstream}")
    if (
        policy.get("repository_claim_scope") == "campaign"
        and policy.get("require_repository_campaign_binding") is True
        and (
            not isinstance(source.get("repository_campaign_id"), str)
            or not SAFE_ID.fullmatch(source.get("repository_campaign_id"))
        )
    ):
        errors.append("生产候选必须绑定中心仓库租约生成的 source.repository_campaign_id")
    errors.extend(source_exclusion_and_uniqueness_errors(data, policy=policy))
    approved = policy.get("approved_license_spdx") or []
    spdx = source.get("license_spdx")
    if spdx not in approved:
        errors.append(f"许可证 SPDX 不在自动允许列表中: {spdx!r}")

    evidence_value = source.get("source_import_evidence")
    expected_evidence_sha = source.get("source_import_evidence_sha256")
    if not isinstance(evidence_value, str) or not evidence_value.strip():
        errors.append("生产候选缺少 source.source_import_evidence")
        return errors
    evidence_path = Path(evidence_value).expanduser().resolve()
    if not evidence_path.is_file():
        errors.append(f"来源证据不存在: {evidence_path}")
        return errors
    actual_evidence_sha = sha256_file(evidence_path)
    if not isinstance(expected_evidence_sha, str) or not re.fullmatch(r"[0-9a-f]{64}", expected_evidence_sha):
        errors.append("source.source_import_evidence_sha256 必须是 64 位小写 SHA-256")
    elif actual_evidence_sha != expected_evidence_sha:
        errors.append("来源证据文件 SHA-256 与 manifest 固定值不一致")
    try:
        evidence = load_json(evidence_path)
    except FactoryError as exc:
        errors.append(str(exc))
        return errors
    if evidence.get("schema_version") != 2 or evidence.get("import_method") != "git-fetch":
        errors.append("来源证据必须是 source-import v2 且 import_method=git-fetch；旧合成快照必须重新导入")
    if evidence.get("production_eligible") is not True:
        errors.append("来源证据未声明 production_eligible=true")

    actual: dict[str, Any] = {}
    if not repo.is_dir() or not (repo / ".git").exists():
        errors.append(f"真实上游 Git 工作仓库不存在: {repo}")
    elif isinstance(base, str) and isinstance(fix, str) and FULL_GIT_SHA.fullmatch(base) and FULL_GIT_SHA.fullmatch(fix):
        git_env = git_readonly_environment()
        promisor = run_process(
            [
                "git", "-C", str(repo), "config", "--local", "--get-regexp",
                r"^(extensions\.partialclone|remote\..*\.promisor|remote\..*\.partialclonefilter)$",
            ],
            timeout=120,
            env=git_env,
        )
        if promisor["returncode"] == 0 and promisor["stdout"].strip():
            errors.append("本地来源仓库是 partial clone/promisor；发布前必须具备完整本地对象")
        for name, commit in (("base", base), ("fix", fix)):
            probe = run_process(
                ["git", "-C", str(repo), "rev-parse", "--verify", f"{commit}^{{commit}}"],
                timeout=120,
                env=git_env,
            )
            resolved = probe["stdout"].strip()
            if probe["returncode"] != 0 or resolved != commit:
                errors.append(f"本地仓库不存在精确的 {name} commit 对象: {commit}")
            else:
                actual[f"{name}_commit"] = resolved
                tree = run_process(
                    ["git", "-C", str(repo), "rev-parse", f"{commit}^{{tree}}"],
                    timeout=120,
                    env=git_env,
                )
                if tree["returncode"] == 0:
                    actual[f"{name}_tree"] = tree["stdout"].strip()
        parents = run_process(
            ["git", "-C", str(repo), "rev-list", "--parents", "-n", "1", fix],
            timeout=120,
            env=git_env,
        )
        parent_fields = parents["stdout"].strip().split()
        if parents["returncode"] != 0 or parent_fields != [fix, base]:
            errors.append("fix 必须是非 merge 提交，且唯一父提交必须精确等于 base")
        else:
            actual["fix_parent"] = base
        if actual.get("base_tree") and actual.get("base_tree") == actual.get("fix_tree"):
            errors.append("base 与 fix 的 Git tree 完全相同，不构成缺陷修复提交")
        origin_result = run_process(
            ["git", "-C", str(repo), "remote", "get-url", "origin"],
            timeout=120,
            env=git_env,
        )
        actual_origin = canonical_github_repo_url(origin_result["stdout"].strip()) if origin_result["returncode"] == 0 else None
        if actual_origin != canonical_upstream:
            errors.append("本地仓库 origin 与 source.upstream_repo 不一致")
        actual["origin"] = actual_origin

    upstream_record = evidence.get("upstream") if isinstance(evidence.get("upstream"), dict) else {}
    expected_upstream = {
        "repository": canonical_upstream,
        "base_commit": base,
        "fix_commit": fix,
        "fix_parent": base,
        "base_tree": actual.get("base_tree"),
        "fix_tree": actual.get("fix_tree"),
    }
    for key, expected in expected_upstream.items():
        if upstream_record.get(key) != expected:
            errors.append(f"来源证据 upstream.{key} 与可复算 Git 事实不一致")
    local = evidence.get("local_repository") if isinstance(evidence.get("local_repository"), dict) else {}
    local_path_identity = cross_host_path_identity(local.get("path"))
    repo_path_identity = cross_host_path_identity(repo)
    expected_local = {
        "path": repo,
        "origin": canonical_upstream,
        "base_commit": base,
        "fix_commit": fix,
        "base_tree": actual.get("base_tree"),
        "fix_tree": actual.get("fix_tree"),
    }
    if local_path_identity is None or local_path_identity != repo_path_identity:
        errors.append("来源证据 local_repository.path 与 source.repo 不一致")
    for key, expected in expected_local.items():
        if key != "path" and local.get(key) != expected:
            errors.append(f"来源证据 local_repository.{key} 与可复算 Git 事实不一致")

    license_review = evidence.get("license_review") if isinstance(evidence.get("license_review"), dict) else {}
    if (
        license_review.get("confirmed") is not True
        or license_review.get("content_signature_verified") is not True
        or license_review.get("spdx") != spdx
    ):
        errors.append("来源证据未确认允许且内容匹配的许可证 SPDX")
    for phase, commit in (("base", base), ("fix", fix)):
        item = license_review.get(phase) if isinstance(license_review.get(phase), dict) else {}
        relative_path = item.get("path")
        actual_hash = git_blob_sha256(repo, commit, relative_path) if isinstance(commit, str) and isinstance(relative_path, str) else None
        if actual_hash is None or item.get("sha256") != actual_hash:
            errors.append(f"来源证据 license_review.{phase} 无法由对应 commit 的许可证 blob 复算")

    benchmark_review = evidence.get("benchmark_review") if isinstance(evidence.get("benchmark_review"), dict) else {}
    if benchmark_review.get("confirmed_not_from_benchmark") is not True:
        errors.append("来源证据未通过非 benchmark 自动门禁")
    basis = benchmark_review.get("basis")
    if not isinstance(basis, str) or not basis.strip():
        errors.append("来源证据缺少非 benchmark 判定依据")
    elif not contains_chinese(basis):
        errors.append("来源证据的非 benchmark 判定依据必须使用中文")
    return errors


def require_automated_source_policy(data: dict[str, Any]) -> dict[str, Any] | None:
    errors = automated_source_policy_errors(data)
    lease_attestation: dict[str, Any] | None = None
    try:
        lease_attestation = verify_repository_campaign_lease(data)
    except FactoryError as exc:
        errors.append(str(exc))
    if errors:
        raise FactoryError("自动来源门禁未通过:\n- " + "\n- ".join(errors))
    return lease_attestation


def run_process(
    args: list[str],
    *,
    cwd: Path | None = None,
    timeout: int = 60,
    stdin_text: str | None = None,
    env: dict[str, str] | None = None,
) -> dict[str, Any]:
    started_at = utc_now()
    started = time.monotonic()
    try:
        completed = subprocess.run(
            args,
            cwd=str(cwd) if cwd else None,
            input=stdin_text,
            stdin=subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
            env=env,
        )
        return {
            "args": args,
            "started_at": started_at,
            "finished_at": utc_now(),
            "returncode": completed.returncode,
            "stdout": completed.stdout,
            "stderr": completed.stderr,
            "timed_out": False,
            "duration_seconds": round(time.monotonic() - started, 3),
        }
    except subprocess.TimeoutExpired as exc:
        return {
            "args": args,
            "started_at": started_at,
            "finished_at": utc_now(),
            "returncode": 124,
            "stdout": exc.stdout or "",
            "stderr": exc.stderr or "",
            "timed_out": True,
            "duration_seconds": round(time.monotonic() - started, 3),
        }


def print_cli_invocation(args: list[str], stdout_path: Path, stderr_path: Path) -> None:
    prompt = args[-1]
    visible_args = args[:-1] + ["<完整提示词见下方>"]
    print("\n" + "=" * 88, flush=True)
    print("CODEX CLI 可观察运行", flush=True)
    print("=" * 88, flush=True)
    print("实际命令（提示词单独显示）：", flush=True)
    print(subprocess.list2cmdline(visible_args), flush=True)
    print("\n发送给 CLI 的完整提示词：", flush=True)
    print("-" * 88, flush=True)
    print(prompt, flush=True)
    print("-" * 88, flush=True)
    print(f"CLI stdout JSON events（内部证据）：{stdout_path}", flush=True)
    print(f"CLI stderr：{stderr_path}", flush=True)
    print("\n以下为 CLI 实时执行轨迹：", flush=True)


def configure_console_utf8() -> None:
    """在 Windows 使用旧代码页时仍保持可见 JSONL 流正常输出。"""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            reconfigure(encoding="utf-8", errors="replace")


def secure_create_text_output(path: Path, parent: Path) -> tuple[Any, tuple[int, int]]:
    """在受控目录内排他创建常规文件，并返回保持打开的句柄与文件身份。"""
    parent = parent.resolve()
    if path.parent.resolve() != parent or not parent.is_dir() or is_link_or_reparse(parent):
        raise FactoryError(f"输出路径不在受控目录内: {path}")
    require_no_link_components(parent, parent.parent, "Task output directory")
    if os.path.lexists(str(path)):
        raise FactoryError(f"Task 输出路径在启动前已存在: {path.name}")
    flags = os.O_RDWR | os.O_CREAT | os.O_EXCL
    flags |= getattr(os, "O_BINARY", 0)
    flags |= getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(path, flags, 0o600)
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise FactoryError(f"Task 输出不是单链接常规文件: {path.name}")
        handle = os.fdopen(descriptor, "w+", encoding="utf-8", errors="replace", newline="")
        descriptor = -1
        return handle, (int(info.st_dev), int(info.st_ino))
    finally:
        if descriptor >= 0:
            os.close(descriptor)


def require_same_open_output(path: Path, handle: Any, identity: tuple[int, int]) -> None:
    """确认路径仍指向控制器排他创建并一直保持打开的同一常规文件。"""
    if is_link_or_reparse(path):
        raise FactoryError(f"Task 输出在运行中被替换为链接: {path.name}")
    try:
        path_info = path.lstat()
        open_info = os.fstat(handle.fileno())
    except OSError as exc:
        raise FactoryError(f"Task 输出在运行中消失或无法核验: {path.name}") from exc
    current = (int(path_info.st_dev), int(path_info.st_ino))
    opened = (int(open_info.st_dev), int(open_info.st_ino))
    if (
        not stat.S_ISREG(path_info.st_mode)
        or not stat.S_ISREG(open_info.st_mode)
        or path_info.st_nlink != 1
        or open_info.st_nlink != 1
        or current != identity
        or opened != identity
    ):
        raise FactoryError(f"Task 输出文件身份在运行中发生变化: {path.name}")


def remove_unclaimed_output(path: Path, parent: Path, identity: tuple[int, int]) -> None:
    """只清理本进程在消费调用权之前创建、且身份未变化的空输出。"""
    if path.parent.resolve() != parent.resolve() or not path.exists() or is_link_or_reparse(path):
        return
    info = path.lstat()
    if (
        stat.S_ISREG(info.st_mode)
        and info.st_nlink == 1
        and (int(info.st_dev), int(info.st_ino)) == identity
    ):
        path.unlink()


def acquire_task_execution_lock(run_dir: Path) -> Path:
    """以 O_EXCL 创建 run 级一次性锁；成功 claim 后该锁永久保留。"""
    if not run_dir.is_dir() or is_link_or_reparse(run_dir):
        raise FactoryError("Task run 目录不存在或不是常规目录")
    lock_path = run_dir / ".task-execute.lock"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    flags |= getattr(os, "O_BINARY", 0)
    flags |= getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(lock_path, flags, 0o600)
    except FileExistsError as exc:
        raise FactoryError("该 prepared run 已被其他执行进程领取或已经执行") from exc
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise FactoryError("Task run 执行锁不是单链接常规文件")
        payload = json.dumps(
            {"run_id": run_dir.name, "pid": os.getpid(), "acquired_at": utc_now()},
            ensure_ascii=False,
            sort_keys=True,
        ).encode("utf-8") + b"\n"
        os.write(descriptor, payload)
        os.fsync(descriptor)
    except BaseException:
        os.close(descriptor)
        if lock_path.exists() and not is_link_or_reparse(lock_path):
            lock_path.unlink()
        raise
    os.close(descriptor)
    return lock_path


def acquire_task_sample_lock(sample_id: str) -> Path:
    """串行化同一样本的 prepare 与真实 execute。"""
    sample_id = validated_id(sample_id, "sample_id")
    lock_root = STATE / "task-sample-locks"
    lock_root.mkdir(parents=True, exist_ok=True)
    require_no_link_components(lock_root, STATE, "Task sample lock directory")
    lock_path = lock_root / f"{sample_id}.lock"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    flags |= getattr(os, "O_BINARY", 0)
    flags |= getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(lock_path, flags, 0o600)
    except FileExistsError as exc:
        raise FactoryError("该样本正在 prepare/execute，或唯一调用权已经消费") from exc
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise FactoryError("Task sample lock 不是单链接常规文件")
        os.write(
            descriptor,
            json.dumps(
                {"sample_id": sample_id, "pid": os.getpid(), "acquired_at": utc_now()},
                ensure_ascii=False,
                sort_keys=True,
            ).encode("utf-8") + b"\n",
        )
        os.fsync(descriptor)
    except BaseException:
        os.close(descriptor)
        if lock_path.exists() and not is_link_or_reparse(lock_path):
            lock_path.unlink()
        raise
    os.close(descriptor)
    return lock_path


def release_unclaimed_task_sample_lock(lock_path: Path, sample_id: str) -> None:
    sample_id = validated_id(sample_id, "sample_id")
    expected = STATE / "task-sample-locks" / f"{sample_id}.lock"
    if lock_path.absolute() != expected.absolute() or lock_path.parent.resolve() != expected.parent.resolve():
        raise FactoryError("拒绝释放越界的 Task sample lock")
    if not lock_path.exists() or is_link_or_reparse(lock_path):
        return
    info = lock_path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise FactoryError("拒绝删除身份异常的 Task sample lock")
    lock_path.unlink()


def acquire_publication_push_lock(sample_id: str, run_id: str) -> Path:
    """Exclusively serialize publication prepare/preflight/push/receipt for one run."""
    sample_id = validated_id(sample_id, "sample_id")
    run_id = validated_id(run_id, "run_id")
    lock_root = STATE / "publication-push-locks" / sample_id
    lock_root.mkdir(parents=True, exist_ok=True)
    require_no_link_components(lock_root, STATE, "publication push lock directory")
    lock_path = lock_root / f"{run_id}.lock"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    flags |= getattr(os, "O_BINARY", 0)
    flags |= getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(lock_path, flags, 0o600)
    except FileExistsError as exc:
        raise FactoryError("该 publication-push 正由另一进程执行") from exc
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise FactoryError("publication-push 锁不是单链接常规文件")
        os.write(
            descriptor,
            json.dumps(
                {
                    "sample_id": sample_id,
                    "run_id": run_id,
                    "pid": os.getpid(),
                    "acquired_at": utc_now(),
                },
                ensure_ascii=False,
                sort_keys=True,
            ).encode("utf-8") + b"\n",
        )
        os.fsync(descriptor)
    except BaseException:
        os.close(descriptor)
        if lock_path.exists() and not is_link_or_reparse(lock_path):
            lock_path.unlink()
        raise
    os.close(descriptor)
    return lock_path


def release_publication_push_lock(lock_path: Path, sample_id: str, run_id: str) -> None:
    sample_id = validated_id(sample_id, "sample_id")
    run_id = validated_id(run_id, "run_id")
    expected = STATE / "publication-push-locks" / sample_id / f"{run_id}.lock"
    if (
        lock_path.absolute() != expected.absolute()
        or lock_path.parent.resolve() != expected.parent.resolve()
        or not lock_path.is_file()
        or is_link_or_reparse(lock_path)
    ):
        raise FactoryError("拒绝释放越界或身份异常的 publication-push 锁")
    lock_path.unlink()


def release_unclaimed_task_execution_lock(lock_path: Path, run_dir: Path) -> None:
    """只在尚未消费唯一调用权时，安全释放本 run 的执行锁。"""
    expected = run_dir / ".task-execute.lock"
    if lock_path.absolute() != expected.absolute() or lock_path.parent.resolve() != run_dir.resolve():
        raise FactoryError("拒绝释放越界的 Task run 执行锁")
    if not lock_path.exists() or is_link_or_reparse(lock_path):
        return
    info = lock_path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise FactoryError("拒绝删除身份异常的 Task run 执行锁")
    lock_path.unlink()


def run_process_streaming(
    args: list[str],
    *,
    cwd: Path,
    timeout: int,
    stdout_path: Path,
    stderr_path: Path,
    env: dict[str, str] | None = None,
    stdout_handle: Any | None = None,
    stderr_handle: Any | None = None,
    pass_fds: tuple[int, ...] = (),
) -> dict[str, Any]:
    """Stream a process to the visible terminal while preserving exact raw logs."""
    owned_stdout = stdout_handle is None
    owned_stderr = stderr_handle is None
    if stdout_handle is None:
        stdout_path.parent.mkdir(parents=True, exist_ok=True)
        stdout_handle, _stdout_identity = secure_create_text_output(stdout_path, stdout_path.parent)
    if stderr_handle is None:
        stderr_path.parent.mkdir(parents=True, exist_ok=True)
        stderr_handle, _stderr_identity = secure_create_text_output(stderr_path, stderr_path.parent)
    print_cli_invocation(args, stdout_path, stderr_path)
    started_at = utc_now()
    started = time.monotonic()
    process = subprocess.Popen(
        args,
        cwd=str(cwd),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
        env=env,
        start_new_session=os.name == "posix",
        pass_fds=pass_fds,
    )

    def pump(stream: Any, destination: Any, prefix: str, console: Any) -> None:
        for line in iter(stream.readline, ""):
            destination.write(line)
            destination.flush()
            print(f"{prefix}{line.rstrip()}", file=console, flush=True)
        stream.close()

    stdout_thread = threading.Thread(
        target=pump,
        args=(process.stdout, stdout_handle, "[CLI JSONL] ", sys.stdout),
        daemon=True,
    )
    stderr_thread = threading.Thread(
        target=pump,
        args=(process.stderr, stderr_handle, "[CLI STDERR] ", sys.stderr),
        daemon=True,
    )
    stdout_thread.start()
    stderr_thread.start()
    timed_out = False
    try:
        returncode = process.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        if os.name == "posix":
            os.killpg(process.pid, signal.SIGKILL)
        else:
            process.kill()
        returncode = process.wait(timeout=30)
    stdout_thread.join(timeout=30)
    stderr_thread.join(timeout=30)
    stdout_handle.flush()
    stderr_handle.flush()
    print("=" * 88, flush=True)
    print(f"CLI 结束：returncode={returncode}, timed_out={timed_out}", flush=True)
    print("=" * 88 + "\n", flush=True)
    result = {
        "args": args,
        "started_at": started_at,
        "finished_at": utc_now(),
        "returncode": returncode,
        "stdout": open_handle_text(stdout_handle),
        "stderr": open_handle_text(stderr_handle),
        "timed_out": timed_out,
        "duration_seconds": round(time.monotonic() - started, 3),
    }
    if owned_stdout:
        stdout_handle.close()
    if owned_stderr:
        stderr_handle.close()
    return result


def run_codex_logged(
    args: list[str],
    *,
    cwd: Path,
    timeout: int,
    stdout_path: Path,
    stderr_path: Path,
    live: bool,
    env: dict[str, str] | None = None,
    stdout_handle: Any | None = None,
    stderr_handle: Any | None = None,
    pass_fds: tuple[int, ...] = (),
) -> dict[str, Any]:
    if live:
        return run_process_streaming(
            args,
            cwd=cwd,
            timeout=timeout,
            stdout_path=stdout_path,
            stderr_path=stderr_path,
            env=env,
            stdout_handle=stdout_handle,
            stderr_handle=stderr_handle,
            pass_fds=pass_fds,
        )
    owned_stdout = stdout_handle is None
    owned_stderr = stderr_handle is None
    if stdout_handle is None:
        stdout_path.parent.mkdir(parents=True, exist_ok=True)
        stdout_handle, _stdout_identity = secure_create_text_output(stdout_path, stdout_path.parent)
    if stderr_handle is None:
        stderr_path.parent.mkdir(parents=True, exist_ok=True)
        stderr_handle, _stderr_identity = secure_create_text_output(stderr_path, stderr_path.parent)
    stdout_handle.flush()
    stderr_handle.flush()
    started_at = utc_now()
    started = time.monotonic()
    process = subprocess.Popen(
        args,
        cwd=str(cwd),
        stdin=subprocess.DEVNULL,
        stdout=stdout_handle,
        stderr=stderr_handle,
        env=env,
        start_new_session=os.name == "posix",
        pass_fds=pass_fds,
    )
    timed_out = False
    try:
        returncode = process.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        if os.name == "posix":
            os.killpg(process.pid, signal.SIGKILL)
        else:
            process.kill()
        returncode = process.wait(timeout=30)
    stdout_handle.flush()
    stderr_handle.flush()
    result = {
        "args": args,
        "started_at": started_at,
        "finished_at": utc_now(),
        "returncode": returncode,
        "stdout": open_handle_text(stdout_handle),
        "stderr": open_handle_text(stderr_handle),
        "timed_out": timed_out,
        "duration_seconds": round(time.monotonic() - started, 3),
    }
    if owned_stdout:
        stdout_handle.close()
    if owned_stderr:
        stderr_handle.close()
    return result


def git(repo: Path, *args: str, timeout: int = 120) -> dict[str, Any]:
    result = run_process(["git", "-C", str(repo), *args], timeout=timeout)
    if result["returncode"] != 0:
        raise FactoryError(f"git {' '.join(args)} 失败:\n{result['stderr']}")
    return result


def fetch_github_upstream_attestation(data: dict[str, Any], source_repo: Path) -> dict[str, Any]:
    """由工厂匿名 exact-fetch 上游 fix，不能由导入证据或本地 origin 代替。"""
    source = data.get("source") if isinstance(data.get("source"), dict) else {}
    repository = canonical_github_repo_url(source.get("upstream_repo"))
    base = source.get("base_commit")
    fix = source.get("fix_commit")
    if repository is None or not isinstance(base, str) or not isinstance(fix, str):
        raise FactoryError("无法建立 GitHub 上游证明：仓库 URL 或 commit 缺失")
    if not FULL_GIT_SHA.fullmatch(base) or not FULL_GIT_SHA.fullmatch(fix):
        raise FactoryError("无法建立 GitHub 上游证明：base/fix 必须是完整 40 位 SHA")

    local_base_tree = git(source_repo, "rev-parse", "--verify", f"{base}^{{tree}}")["stdout"].strip()
    local_fix_tree = git(source_repo, "rev-parse", "--verify", f"{fix}^{{tree}}")["stdout"].strip()
    environment = os.environ.copy()
    environment.update({"GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "never"})

    def checked(staging: Path, *arguments: str, timeout: int = 300) -> str:
        result = run_process(
            ["git", "-C", str(staging), *arguments],
            timeout=timeout,
            env=environment,
        )
        if result["returncode"] != 0 or result.get("timed_out"):
            detail = result.get("stderr") or result.get("stdout") or "未知错误"
            raise FactoryError(f"GitHub exact-fetch 上游证明失败: git {' '.join(arguments)}: {detail}")
        return str(result.get("stdout") or "").strip()

    with tempfile.TemporaryDirectory(prefix="go-factory-upstream-attestation-") as temporary:
        staging = Path(temporary) / "repository"
        staging.mkdir()
        checked(staging, "init", "--quiet")
        checked(staging, "remote", "add", "origin", repository)
        checked(
            staging,
            "-c",
            "credential.helper=",
            "fetch",
            "--quiet",
            "--no-tags",
            "--depth=2",
            "origin",
            fix,
        )
        resolved_fix = checked(staging, "rev-parse", "--verify", "FETCH_HEAD^{commit}")
        if resolved_fix != fix:
            raise FactoryError(f"GitHub exact-fetch 返回了错误 fix commit: {resolved_fix}")
        parent_fields = checked(staging, "rev-list", "--parents", "-n", "1", fix).split()
        if parent_fields != [fix, base]:
            raise FactoryError("GitHub 上的 fix 必须是非 merge commit，且唯一父提交必须精确等于 base")
        upstream_base_tree = checked(staging, "rev-parse", "--verify", f"{base}^{{tree}}")
        upstream_fix_tree = checked(staging, "rev-parse", "--verify", f"{fix}^{{tree}}")

    if upstream_base_tree != local_base_tree or upstream_fix_tree != local_fix_tree:
        raise FactoryError("GitHub exact-fetch 的 base/fix tree 与本地导入仓库不一致")
    evidence_sha = source.get("source_import_evidence_sha256")
    return {
        "schema_version": 1,
        "attestation_type": "github-exact-fetch",
        "verification_method": "unauthenticated-git-fetch",
        "production_eligible": True,
        "attested_at": utc_now(),
        "upstream_repo": repository,
        "base_commit": base,
        "fix_commit": fix,
        "fix_parent": base,
        "base_tree": upstream_base_tree,
        "fix_tree": upstream_fix_tree,
        "local_base_tree": local_base_tree,
        "local_fix_tree": local_fix_tree,
        "trees_match": True,
        "preparation_sha256": preparation_fingerprint(data),
        "source_import_evidence_sha256": evidence_sha,
        "fetch_policy": {
            "credentials_disabled": True,
            "no_tags": True,
            "depth": 2,
        },
    }


def upstream_attestation_errors(
    data: dict[str, Any],
    prepared: dict[str, Any],
    state: Path,
) -> list[str]:
    """验证 prepare 冻结的工厂上游证明及其哈希绑定，不访问可变外部证据。"""
    errors: list[str] = []
    source = data.get("source") if isinstance(data.get("source"), dict) else {}
    provenance = prepared.get("source_provenance") if isinstance(prepared.get("source_provenance"), dict) else {}
    path = state / "protected" / "upstream-attestation.json"
    if provenance.get("upstream_attestation") != "protected/upstream-attestation.json":
        errors.append("来源证明未固定受控 upstream attestation 路径")
    if not path.is_file():
        errors.append("受控 upstream attestation 不存在")
        return errors
    actual_sha = sha256_file(path)
    if provenance.get("upstream_attestation_sha256") != actual_sha:
        errors.append("受控 upstream attestation SHA-256 与 prepared 记录不一致")
    try:
        attestation = load_json(path)
    except FactoryError as exc:
        errors.append(str(exc))
        return errors
    expected = {
        "schema_version": 1,
        "attestation_type": "github-exact-fetch",
        "verification_method": "unauthenticated-git-fetch",
        "production_eligible": True,
        "upstream_repo": canonical_github_repo_url(source.get("upstream_repo")),
        "base_commit": source.get("base_commit"),
        "fix_commit": source.get("fix_commit"),
        "fix_parent": source.get("base_commit"),
        "base_tree": provenance.get("base_tree"),
        "fix_tree": provenance.get("fix_tree"),
        "local_base_tree": provenance.get("base_tree"),
        "local_fix_tree": provenance.get("fix_tree"),
        "trees_match": True,
        "preparation_sha256": preparation_fingerprint(data),
        "source_import_evidence_sha256": source.get("source_import_evidence_sha256"),
    }
    for key, value in expected.items():
        if attestation.get(key) != value:
            errors.append(f"受控 upstream attestation 字段不匹配: {key}")
    fetch_policy = attestation.get("fetch_policy")
    if fetch_policy != {"credentials_disabled": True, "no_tags": True, "depth": 2}:
        errors.append("受控 upstream attestation 的匿名 fetch 策略不完整")
    if not isinstance(attestation.get("attested_at"), str) or not attestation["attested_at"].strip():
        errors.append("受控 upstream attestation 缺少 attested_at")
    return errors


def inside(path: Path, parent: Path) -> bool:
    try:
        path.resolve().relative_to(parent.resolve())
        return True
    except ValueError:
        return False


def is_link_or_reparse(path: Path) -> bool:
    try:
        info = path.lstat()
    except OSError:
        return False
    return path.is_symlink() or bool(
        getattr(info, "st_file_attributes", 0)
        & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    )


def require_trusted_regular_file(path: Path, label: str) -> Path:
    """Require a present regular file without following a link/reparse identity."""
    if (
        not os.path.lexists(str(path))
        or is_link_or_reparse(path)
        or not path.is_file()
    ):
        raise FactoryError(f"{label} 必须是可信普通文件: {path}")
    try:
        info = path.lstat()
    except OSError as exc:
        raise FactoryError(f"{label} 无法 lstat: {path}") from exc
    if not stat.S_ISREG(info.st_mode):
        raise FactoryError(f"{label} 不是普通文件: {path}")
    return path


def require_no_link_components(path: Path, parent: Path, label: str) -> None:
    """拒绝 parent 到 path 之间任一已有 symlink/junction/reparse point。"""
    parent_absolute = parent.absolute()
    path_absolute = path.absolute()
    try:
        relative = path_absolute.relative_to(parent_absolute)
    except ValueError as exc:
        raise FactoryError(f"{label} 路径不在受控目录内") from exc
    current = parent_absolute
    if current.exists() and is_link_or_reparse(current):
        raise FactoryError(f"{label} 受控根目录是链接或 reparse point")
    for part in relative.parts:
        current = current / part
        if current.exists() and is_link_or_reparse(current):
            raise FactoryError(f"{label} 路径含链接或 reparse point: {current}")


def safe_remove_tree(path: Path, parent: Path) -> None:
    path = path.absolute()
    parent = parent.absolute()
    try:
        relative = path.relative_to(parent)
    except ValueError as exc:
        raise FactoryError(f"拒绝删除越界路径: {path}") from exc
    if not relative.parts:
        raise FactoryError(f"拒绝删除越界路径: {path}")
    require_no_link_components(path, parent, "cleanup 删除目标")
    if _path_lexists(path):
        if is_link_or_reparse(path):
            raise FactoryError(f"拒绝删除链接或 reparse cleanup 根: {path}")
        try:
            root_info = path.lstat()
        except OSError as exc:
            raise FactoryError(f"cleanup 删除目标无法 lstat: {path}") from exc
        if not stat.S_ISDIR(root_info.st_mode):
            raise FactoryError(f"cleanup 删除目标不是目录: {path}")

        def make_writable(function: Any, target: str, _error: Any) -> None:
            target_path = Path(target)
            try:
                info = target_path.lstat()
            except OSError:
                raise
            if target_path.is_symlink():
                # Never chmod a link: chmod may follow it and mutate an object
                # outside the cleanup root.  Deleting the directory entry is the
                # only permitted recovery action.
                os.unlink(target_path)
                return
            if is_link_or_reparse(target_path):
                raise FactoryError(
                    f"cleanup 删除失败路径是非符号链接 reparse point: {target_path}"
                )
            current_mode = stat.S_IMODE(info.st_mode)
            if stat.S_ISDIR(info.st_mode):
                safe_mode = current_mode | stat.S_IRUSR | stat.S_IWUSR | stat.S_IXUSR
            elif stat.S_ISREG(info.st_mode):
                safe_mode = current_mode | stat.S_IRUSR | stat.S_IWUSR
            else:
                raise FactoryError(f"cleanup 删除失败路径不是普通文件或目录: {target_path}")
            os.chmod(target_path, safe_mode, follow_symlinks=False)
            function(target)

        try:
            shutil.rmtree(path, onexc=make_writable)
        except TypeError:  # Python 3.11 compatibility
            shutil.rmtree(path, onerror=make_writable)


def safe_extract_tar(blob: bytes, destination: Path) -> None:
    destination.mkdir(parents=True, exist_ok=True)
    with tarfile.open(fileobj=io.BytesIO(blob), mode="r:") as archive:
        for member in archive.getmembers():
            target = destination / member.name
            if (
                member.issym()
                or member.islnk()
                or not (member.isfile() or member.isdir())
                or not inside(target, destination)
            ):
                raise FactoryError(f"归档包含不安全路径或链接: {member.name}")
        if sys.version_info >= (3, 12):
            archive.extractall(destination, filter="data")
        else:  # Python 3.11 has no extraction filter; checks above enforce data-only members.
            archive.extractall(destination)


def tree_hash(root: Path) -> str:
    """兼容旧字段名的强目录指纹；绑定路径、类型和文件内容。"""
    if not root.exists():
        return "missing"
    return tree_file_manifest_sha256(root)


def tree_file_manifest(root: Path, *, include_git: bool = False) -> dict[str, str]:
    """以相对路径、类型和内容描述目录，且不依赖宿主权限位。

    同一份 NTFS 文件从 Windows 与 WSL 读取时可能分别显示为 0666 与 0777；
    将这些合成 mode 纳入内容指纹会让冻结证据跨宿主漂移。可执行位由来源 Git
    tree 的 ``source-file-modes.json`` 独立绑定，Task 补丁中的 mode 变化另行拒绝。
    """
    result: dict[str, str] = {}
    if not root.exists():
        return result
    for path in sorted(root.rglob("*"), key=lambda item: item.as_posix()):
        relative = path.relative_to(root)
        if not include_git and ".git" in relative.parts:
            continue
        key = relative.as_posix()
        if path.is_symlink():
            result[key] = f"symlink:{os.readlink(path)}"
        elif path.is_file():
            result[key] = f"file:{sha256_file(path)}"
        elif path.is_dir():
            result[key] = "dir"
        else:
            result[key] = "other"
    return result


def tree_file_manifest_sha256(root: Path, *, include_git: bool = False) -> str:
    payload = json.dumps(
        tree_file_manifest(root, include_git=include_git),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def git_tree_file_modes(repository: Path, treeish: str = "HEAD") -> dict[str, str]:
    """Return Git's canonical regular-file modes without consulting host filesystem bits.

    A sanitized workspace can live on NTFS and be opened from both Windows and WSL.  In
    that setup ``stat(2)`` may report every file executable even though the upstream Git
    tree records ``100644``.  The Git tree is therefore the only portable source of
    truth for executable bits.
    """
    result = run_process(
        ["git", "-C", str(repository), "ls-tree", "-rz", "--full-tree", treeish],
        timeout=120,
    )
    if result["returncode"] != 0 or result.get("timed_out"):
        raise FactoryError(f"无法读取 Git 文件模式 {treeish}: {result['stderr']}")
    modes: dict[str, str] = {}
    for record in result["stdout"].split("\0"):
        if not record:
            continue
        try:
            metadata, relative = record.split("\t", 1)
            mode, object_type, _object_id = metadata.split(" ", 2)
        except ValueError as exc:
            raise FactoryError("Git 文件模式清单格式无效") from exc
        if object_type == "blob" and mode in {"100644", "100755"}:
            modes[relative] = mode
    return modes


def git_tree_go_test_entries(repository: Path, treeish: str) -> dict[str, dict[str, str]]:
    """Return every ``*_test.go`` entry from one exact Git tree.

    Comparing tree object identities lets prepare derive the complete C test
    delta in two Git calls.  This is both faster and stricter than trusting a
    hand-maintained path list: additions, modifications, deletions and unusual
    file modes are all observed before any sample state is written.
    """
    result = run_process(
        ["git", "-C", str(repository), "ls-tree", "-rz", "--full-tree", treeish],
        timeout=120,
    )
    if result["returncode"] != 0 or result.get("timed_out"):
        raise FactoryError(f"无法读取 Git 测试文件清单 {treeish}: {result['stderr']}")
    entries: dict[str, dict[str, str]] = {}
    for record in result["stdout"].split("\0"):
        if not record:
            continue
        try:
            metadata, relative = record.split("\t", 1)
            mode, object_type, object_id = metadata.split(" ", 2)
        except ValueError as exc:
            raise FactoryError("Git 测试文件清单格式无效") from exc
        normalized = relative.replace("\\", "/")
        if not normalized.endswith("_test.go"):
            continue
        if (
            normalized != relative
            or normalized.startswith("/")
            or any(part in {"", ".", ".."} for part in normalized.split("/"))
            or normalized in entries
        ):
            raise FactoryError("Git 测试文件清单包含不安全或重复路径")
        entries[normalized] = {
            "mode": mode,
            "type": object_type,
            "object_id": object_id,
        }
    return entries


def git_patch_mode_findings(patch_text: str) -> list[dict[str, str]]:
    """Find executable-bit changes that must not enter a task/publication patch.

    Existing-file mode changes are not a supported task modification.  Newly-created
    files default to non-executable; an executable addition needs a future explicit
    manifest contract rather than inheriting WSL/NTFS's synthetic ``+x`` bit.
    """
    findings: list[dict[str, str]] = []
    current_path = "."
    for line_number, line in enumerate(patch_text.splitlines(), start=1):
        if line.startswith("diff --git "):
            match = re.match(r"diff --git a/(.+) b/(.+)$", line)
            current_path = match.group(2) if match else "."
            continue
        if re.fullmatch(r"(?:old|new) mode \d{6}", line):
            findings.append({
                "location": current_path,
                "rule": "source_mode_change",
                "detail": f"line_{line_number}:{line}",
            })
        elif line == "new file mode 100755":
            findings.append({
                "location": current_path,
                "rule": "unexpected_executable_addition",
                "detail": f"line_{line_number}:100755",
            })
    return findings


def leakage_scan(root: Path) -> list[str]:
    findings: list[str] = []
    for path in root.rglob("*"):
        rel = path.relative_to(root).as_posix().lower()
        if any(pattern in rel for pattern in LEAK_NAME_PATTERNS):
            findings.append(rel)
    return sorted(findings)


def publication_path_findings(relative: str) -> list[dict[str, Any]]:
    normalized_path = unicodedata.normalize("NFKC", relative.replace("\\", "/"))
    folded, format_characters = normalized_hygiene_text(normalized_path)
    findings: list[dict[str, Any]] = []
    for codepoint in format_characters:
        findings.append({"location": relative, "rule": "unsafe_format_character", "detail": codepoint})
    parts = [part for part in folded.split("/") if part]
    if not parts or normalized_path.startswith("/") or any(part in {".", ".."} for part in parts):
        findings.append({"location": relative, "rule": "unsafe_path", "detail": "non_relative"})
    if any(part in PUBLICATION_FORBIDDEN_PATH_COMPONENTS or part.startswith(".factory") for part in parts):
        findings.append({"location": relative, "rule": "internal_path", "detail": "forbidden_component"})
    if parts and parts[-1] in PUBLICATION_FORBIDDEN_PATH_NAMES:
        findings.append({"location": relative, "rule": "internal_path", "detail": "forbidden_name"})
    if parts and any(parts[-1].endswith(suffix) for suffix in PUBLICATION_FORBIDDEN_FILE_SUFFIXES):
        findings.append({"location": relative, "rule": "internal_path", "detail": "forbidden_suffix"})
    if any(fragment in folded for fragment in PUBLICATION_FORBIDDEN_PATH_FRAGMENTS):
        findings.append({"location": relative, "rule": "internal_path", "detail": "forbidden_fragment"})
    if parts and any(parts[-1].endswith(suffix) for suffix in PUBLICATION_ARCHIVE_SUFFIXES):
        findings.append({"location": relative, "rule": "opaque_container", "detail": "archive"})
    if any(any(ord(char) < 32 for char in part) for part in normalized_path.split("/")):
        findings.append({"location": relative, "rule": "unsafe_path", "detail": "control_character"})
    findings.extend(text_hygiene_findings(normalized_path, location=relative, prompt_scope=False))
    unique: dict[tuple[str, str, str], dict[str, Any]] = {}
    for item in findings:
        unique[(str(item["location"]), str(item["rule"]), str(item["detail"]))] = item
    return [unique[key] for key in sorted(unique)]


def binary_trace_findings(blob: bytes, *, location: str) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []
    lowered = blob.lower()
    for marker_id, variants in PUBLICATION_TRACE_MARKERS.items():
        matched = False
        for variant in variants:
            for encoding in ("utf-8", "utf-16-le", "utf-16-be", "utf-32-le", "utf-32-be"):
                encoded = variant.encode(encoding)
                haystack = lowered if encoding == "utf-8" else blob
                needle = encoded.lower() if encoding == "utf-8" else encoded
                if needle and needle in haystack:
                    matched = True
                    break
            if matched:
                break
            if variant.isascii() and len(variant) >= 4:
                if any(form.encode("ascii") in lowered for form in marker_encoded_forms(variant)):
                    matched = True
                    break
        if matched:
            findings.append({"location": location, "rule": "binary_trace_marker", "detail": marker_id})
    return findings


def _tree_entries_without_following_links(root: Path, *, exclude_root_git: bool) -> list[Path]:
    entries: list[Path] = []
    stack = [root]
    while stack:
        directory = stack.pop()
        try:
            children = sorted(directory.iterdir(), key=lambda item: item.name.casefold(), reverse=True)
        except OSError as exc:
            raise FactoryError(f"无法枚举待发布目录: {directory}: {exc}") from exc
        for path in children:
            relative = path.relative_to(root)
            if exclude_root_git and relative.parts and relative.parts[0] == ".git":
                continue
            entries.append(path)
            try:
                info = path.lstat()
            except OSError as exc:
                raise FactoryError(f"无法读取待发布路径属性: {relative.as_posix()}: {exc}") from exc
            reparse = bool(getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0))
            if stat.S_ISDIR(info.st_mode) and not path.is_symlink() and not reparse:
                stack.append(path)
    return sorted(entries, key=lambda item: item.relative_to(root).as_posix())


def publication_file_manifest(
    root: Path,
    *,
    exclude_root_git: bool = False,
    canonical_file_modes: dict[str, str] | None = None,
) -> dict[str, dict[str, Any]]:
    """Describe publication bytes using Git modes when a canonical map is supplied.

    Host filesystem execute bits are deliberately only a legacy/default input.  Production
    publication passes the mode map frozen from the attested upstream Git trees so NTFS or
    WSL metadata can never change the Git tree that is committed.
    """
    result: dict[str, dict[str, Any]] = {}
    for path in _tree_entries_without_following_links(root, exclude_root_git=exclude_root_git):
        relative = path.relative_to(root).as_posix()
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode):
            continue
        mode = (
            canonical_file_modes.get(relative)
            if canonical_file_modes is not None
            else ("100755" if info.st_mode & stat.S_IXUSR else "100644")
        )
        if mode not in {"100644", "100755"}:
            raise FactoryError(f"发布清单缺少可信 Git 文件模式: {relative}")
        result[relative] = {
            "mode": mode,
            "size": info.st_size,
            "sha256": sha256_file(path),
        }
    return result


def publication_manifest_sha256(manifest: dict[str, dict[str, Any]]) -> str:
    payload = json.dumps(manifest, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def scan_publication_tree(
    root: Path,
    *,
    baseline_root: Path | None = None,
    exclude_root_git: bool = False,
    allowed_file_paths: set[str] | None = None,
    canonical_file_modes: dict[str, str] | None = None,
) -> dict[str, Any]:
    findings: list[dict[str, Any]] = []
    if not root.is_dir():
        return {
            "schema_version": 1,
            "policy_sha256": hygiene_policy_sha256(),
            "root": str(root),
            "manifest": {},
            "manifest_sha256": publication_manifest_sha256({}),
            "files_scanned": 0,
            "bytes_scanned": 0,
            "finding_count": 1,
            "findings": [{"location": ".", "rule": "missing_tree", "detail": "not_directory"}],
            "hard_pass": False,
        }
    baseline_manifest = (
        publication_file_manifest(
            baseline_root,
            exclude_root_git=True,
            canonical_file_modes=canonical_file_modes,
        )
        if baseline_root else {}
    )
    manifest: dict[str, dict[str, Any]] = {}
    collision_keys: dict[str, str] = {}
    bytes_scanned = 0
    binary_files = 0
    inherited_binary_files = 0
    for path in _tree_entries_without_following_links(root, exclude_root_git=exclude_root_git):
        relative = path.relative_to(root).as_posix()
        findings.extend(publication_path_findings(relative))
        collision_key = unicodedata.normalize("NFKC", relative).casefold()
        previous = collision_keys.get(collision_key)
        if previous is not None and previous != relative:
            findings.append({"location": relative, "rule": "path_collision", "detail": previous})
        collision_keys[collision_key] = relative
        info = path.lstat()
        reparse = bool(getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0))
        if path.is_symlink() or reparse:
            findings.append({"location": relative, "rule": "unsafe_file_type", "detail": "link_or_reparse"})
            continue
        if stat.S_ISDIR(info.st_mode):
            continue
        if not stat.S_ISREG(info.st_mode):
            findings.append({"location": relative, "rule": "unsafe_file_type", "detail": "non_regular"})
            continue
        if getattr(info, "st_nlink", 1) > 1:
            findings.append({"location": relative, "rule": "unsafe_file_type", "detail": "hardlink"})
        try:
            blob = path.read_bytes()
        except OSError:
            findings.append({"location": relative, "rule": "read_error", "detail": "unreadable"})
            continue
        bytes_scanned += len(blob)
        mode = (
            canonical_file_modes.get(relative)
            if canonical_file_modes is not None
            else ("100755" if info.st_mode & stat.S_IXUSR else "100644")
        )
        if mode not in {"100644", "100755"}:
            findings.append({"location": relative, "rule": "canonical_mode", "detail": "missing_or_invalid"})
            continue
        item = {
            "mode": mode,
            "size": len(blob),
            "sha256": hashlib.sha256(blob).hexdigest(),
        }
        manifest[relative] = item
        if allowed_file_paths is not None and relative not in allowed_file_paths:
            findings.append({"location": relative, "rule": "source_allowlist", "detail": "undeclared_file"})
        inherited = baseline_manifest.get(relative) == item
        if not inherited:
            findings.extend(binary_trace_findings(blob, location=relative))
        try:
            text_value = blob.decode("utf-8")
            is_text = "\x00" not in text_value
        except UnicodeDecodeError:
            text_value = ""
            is_text = False
        if is_text:
            if not inherited:
                text_findings = text_hygiene_findings(
                    text_value,
                    location=relative,
                    prompt_scope=False,
                )
                # A trusted upstream file may already contain format characters
                # (for example an emoji variation selector).  Editing that file
                # must not reclassify the inherited bytes as newly introduced.
                # Suppress only unchanged/decreased counts for the same normalized
                # code point; every other hygiene rule remains fail-closed.
                baseline_text: str | None = None
                if baseline_root is not None and relative in baseline_manifest:
                    baseline_path = baseline_root / relative
                    if (
                        inside(baseline_path, baseline_root)
                        and baseline_path.is_file()
                        and not is_link_or_reparse(baseline_path)
                    ):
                        try:
                            baseline_blob = baseline_path.read_bytes()
                            decoded = baseline_blob.decode("utf-8")
                            if "\x00" not in decoded:
                                baseline_text = decoded
                        except (OSError, UnicodeDecodeError):
                            baseline_text = None
                if baseline_text is not None:
                    baseline_counts = unsafe_format_character_counts(baseline_text)
                    current_counts = unsafe_format_character_counts(text_value)
                    text_findings = [
                        item
                        for item in text_findings
                        if item.get("rule") != "unsafe_format_character"
                        or current_counts.get(str(item.get("detail")), 0)
                        > baseline_counts.get(str(item.get("detail")), 0)
                    ]
                findings.extend(text_findings)
            if text_value.startswith("version https://git-lfs.github.com/spec/v1"):
                findings.append({"location": relative, "rule": "opaque_external_object", "detail": "git_lfs"})
        else:
            binary_files += 1
            if inherited:
                inherited_binary_files += 1
            findings.append({
                "location": relative,
                "rule": "opaque_binary",
                "detail": "inherited" if inherited else "new_or_modified",
            })
    unique: dict[tuple[str, str, str], dict[str, Any]] = {}
    for item in findings:
        unique[(str(item["location"]), str(item["rule"]), str(item["detail"]))] = item
    ordered_findings = [unique[key] for key in sorted(unique)]
    return {
        "schema_version": 1,
        "policy_version": PUBLICATION_POLICY_VERSION,
        "policy_sha256": hygiene_policy_sha256(),
        "root": str(root),
        "manifest": manifest,
        "manifest_sha256": publication_manifest_sha256(manifest),
        "files_scanned": len(manifest),
        "bytes_scanned": bytes_scanned,
        "binary_files": binary_files,
        "inherited_binary_files": inherited_binary_files,
        "finding_count": len(ordered_findings),
        "findings": ordered_findings,
        "hard_pass": not ordered_findings,
    }


def scan_publication_text_file(path: Path, *, label: str, prompt_scope: bool = False) -> dict[str, Any]:
    if not path.is_file():
        return {
            "path": str(path),
            "sha256": None,
            "finding_count": 1,
            "findings": [{"location": label, "rule": "missing_artifact", "detail": "not_file"}],
            "hard_pass": False,
        }
    blob = path.read_bytes()
    findings = binary_trace_findings(blob, location=label)
    try:
        value = blob.decode("utf-8")
    except UnicodeDecodeError:
        value = ""
        findings.append({"location": label, "rule": "invalid_text_encoding", "detail": "utf8_required"})
    if value:
        findings.extend(text_hygiene_findings(value, location=label, prompt_scope=prompt_scope))
    unique: dict[tuple[str, str, str], dict[str, Any]] = {}
    for item in findings:
        unique[(str(item["location"]), str(item["rule"]), str(item["detail"]))] = item
    ordered = [unique[key] for key in sorted(unique)]
    return {
        "path": str(path),
        "sha256": hashlib.sha256(blob).hexdigest(),
        "size": len(blob),
        "finding_count": len(ordered),
        "findings": ordered,
        "hard_pass": not ordered,
    }


def trajectory_narrative_hygiene_report(path: Path) -> dict[str, Any]:
    """Scan narrative trace text without rewriting the raw JSONL delivery artifact.

    Event and item type names are transport structure (for example
    ``agent_message``), so only human-readable reasoning/message/error payloads are
    inspected.  The original file remains byte-for-byte untouched.
    """
    records, parse_errors = trace_records(path)
    findings: list[dict[str, Any]] = [
        {
            "location": f"trajectory.line.{item.get('line')}",
            "rule": "invalid_trace_jsonl",
            "detail": "unparseable_event",
        }
        for item in parse_errors
    ]
    for record in records:
        event = record["event"]
        item = event.get("item") if isinstance(event.get("item"), dict) else {}
        payloads: list[tuple[str, str]] = []
        if event.get("type") == "error" and isinstance(event.get("message"), str):
            payloads.append(("event.message", event["message"]))
        item_type = item.get("type")
        if item_type in {"reasoning", "agent_message"} and isinstance(item.get("text"), str):
            payloads.append(("item.text", item["text"]))
        if item_type == "error" and isinstance(item.get("message"), str):
            payloads.append(("item.message", item["message"]))
        for field, value in payloads:
            payload_findings = text_hygiene_findings(
                value,
                location=f"trajectory.{record['evidence_id']}.{field}",
                prompt_scope=True,
            )
            # Sandboxed paths such as /workspace are valid narrative context. The
            # mechanical trajectory audit separately rejects real host access.
            findings.extend(
                item for item in payload_findings
                if item.get("rule") != "host_absolute_path"
            )
    unique: dict[tuple[str, str, str], dict[str, Any]] = {}
    for item in findings:
        unique[(str(item["location"]), str(item["rule"]), str(item["detail"]))] = item
    ordered = [unique[key] for key in sorted(unique)]
    return {
        "path": str(path),
        "sha256": sha256_file(path) if path.is_file() else None,
        "events_scanned": len(records),
        "finding_count": len(ordered),
        "findings": ordered,
        "hard_pass": path.is_file() and not ordered,
    }


def publication_source_allowlist(
    data: dict[str, Any],
    run_dir: Path,
    candidate: Path,
    baseline: Path,
) -> dict[str, Any]:
    """把公开源码限制为上游文件及 manifest 明确批准的新文件。"""
    baseline_manifest = publication_file_manifest(baseline, exclude_root_git=True)
    candidate_manifest = publication_file_manifest(candidate, exclude_root_git=True)
    run = load_json(run_dir / "run.json")
    configured = (data.get("publication") or {}).get("allow_new_source_paths", [])
    declared_new = set(configured if isinstance(configured, list) else [])
    actual_new = set(candidate_manifest) - set(baseline_manifest)
    actual_changed = {
        path
        for path in set(baseline_manifest) | set(candidate_manifest)
        if baseline_manifest.get(path) != candidate_manifest.get(path)
    }
    recorded_raw = run.get("changed_paths") if isinstance(run.get("changed_paths"), list) else []
    recorded_changed = {
        str(path).replace("\\", "/")
        for path in recorded_raw
        if isinstance(path, str)
        and (
            str(path).replace("\\", "/") in baseline_manifest
            or str(path).replace("\\", "/") in candidate_manifest
        )
    }
    findings: list[dict[str, Any]] = []
    license_names = {"license", "license.md", "license.txt", "copying", "notice", "notice.txt"}

    def license_related_path(path: str) -> bool:
        parts = [part.casefold() for part in Path(path).parts]
        name = parts[-1] if parts else ""
        return bool(
            name in license_names
            or name.startswith(("license.", "notice.", "copying."))
            or "licenses" in parts
        )

    protected_license_paths = {
        path
        for path in baseline_manifest
        if license_related_path(path)
    }
    root_license_paths = {
        path for path in protected_license_paths if "/" not in path
    }
    if not root_license_paths:
        findings.append({"location": ".", "rule": "license_binding", "detail": "baseline_root_license_missing"})
    for path in sorted(protected_license_paths):
        if candidate_manifest.get(path) != baseline_manifest.get(path):
            findings.append({"location": path, "rule": "license_binding", "detail": "license_file_changed"})
    for path in sorted(actual_new - declared_new):
        findings.append({"location": path, "rule": "source_allowlist", "detail": "new_path_not_declared"})
    for path in sorted(declared_new - actual_new):
        findings.append({"location": path, "rule": "source_allowlist", "detail": "declared_path_not_created"})
    for path in sorted(actual_changed - recorded_changed):
        findings.append({"location": path, "rule": "source_binding", "detail": "change_not_collected"})
    for path in sorted(recorded_changed - actual_changed):
        findings.append({"location": path, "rule": "source_binding", "detail": "recorded_change_missing"})
    allowed_paths = set(baseline_manifest) | declared_new
    return {
        "schema_version": 1,
        "baseline_manifest_sha256": publication_manifest_sha256(baseline_manifest),
        "candidate_manifest_sha256": publication_manifest_sha256(candidate_manifest),
        "allowed_paths_sha256": manifest_fingerprint({"paths": sorted(allowed_paths)}),
        "allowed_paths": sorted(allowed_paths),
        "declared_new_paths": sorted(declared_new),
        "actual_new_paths": sorted(actual_new),
        "actual_changed_paths": sorted(actual_changed),
        "recorded_changed_paths": sorted(recorded_changed),
        "root_license_paths": sorted(root_license_paths),
        "protected_license_paths": sorted(protected_license_paths),
        "finding_count": len(findings),
        "findings": findings,
        "hard_pass": not findings,
    }


def configure_canonical_git_bytes(workspace: Path) -> None:
    """禁止宿主 Git 配置改写从上游归档和补丁得到的源码字节。"""
    for key, value in (
        ("core.autocrlf", "false"),
        ("core.eol", "lf"),
        ("core.safecrlf", "false"),
    ):
        configured = run_process(
            ["git", "config", "--local", key, value],
            cwd=workspace,
            timeout=30,
        )
        if configured["returncode"] != 0:
            raise FactoryError(configured["stderr"])


def init_baseline_repo(
    workspace: Path,
    expected_file_modes: dict[str, str] | None = None,
) -> None:
    initialized = run_process(["git", "init", "--quiet"], cwd=workspace, timeout=60)
    if initialized["returncode"] != 0:
        raise FactoryError(initialized["stderr"])
    configure_canonical_git_bytes(workspace)
    run_process(["git", "config", "user.name", "Go Data Factory"], cwd=workspace)
    run_process(["git", "config", "user.email", "factory@example.invalid"], cwd=workspace)
    filemode = run_process(["git", "config", "core.fileMode", "false"], cwd=workspace)
    if filemode["returncode"] != 0:
        raise FactoryError(filemode["stderr"])
    add = run_process(["git", "add", "-A"], cwd=workspace, timeout=120)
    if add["returncode"] != 0:
        raise FactoryError(add["stderr"])
    if expected_file_modes is not None:
        tracked_result = run_process(["git", "ls-files", "-z"], cwd=workspace, timeout=120)
        if tracked_result["returncode"] != 0:
            raise FactoryError(tracked_result["stderr"])
        tracked = [path for path in tracked_result["stdout"].split("\0") if path]
        missing = sorted(path for path in tracked if path not in expected_file_modes)
        invalid = sorted(
            path for path in tracked
            if expected_file_modes.get(path) not in {"100644", "100755"}
        )
        if missing or invalid:
            raise FactoryError(
                "冻结 Git index 缺少可信文件模式: "
                + ", ".join((missing + invalid)[:20])
            )
        for expected_mode, chmod in (("100644", "-x"), ("100755", "+x")):
            paths = [path for path in tracked if expected_file_modes[path] == expected_mode]
            for start in range(0, len(paths), 128):
                update = run_process(
                    ["git", "update-index", f"--chmod={chmod}", "--", *paths[start:start + 128]],
                    cwd=workspace,
                    timeout=120,
                )
                if update["returncode"] != 0:
                    raise FactoryError(update["stderr"])
    commit = run_process(["git", "commit", "--quiet", "-m", "sanitized baseline"], cwd=workspace, timeout=120)
    if commit["returncode"] != 0:
        raise FactoryError(commit["stderr"])
    if expected_file_modes is not None:
        committed = git_tree_file_modes(workspace)
        expected_tracked = {path: expected_file_modes[path] for path in committed}
        if committed != expected_tracked:
            raise FactoryError("冻结 Git index 未保留可信的上游文件模式")


def sample_state(data: dict[str, Any]) -> Path:
    return STATE / "samples" / validated_id(data.get("sample_id"), "sample_id")


def manifest_freeze_path(data: dict[str, Any]) -> Path:
    """Return the immutable manifest identity outside the rebuildable sample tree."""
    return STATE / "manifest-freezes" / (
        validated_id(data.get("sample_id"), "sample_id") + ".json"
    )


def manifest_freeze_identity(data: dict[str, Any]) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "sample_id": validated_id(data.get("sample_id"), "sample_id"),
        "manifest_sha256": manifest_fingerprint(data),
        "preparation_sha256": preparation_fingerprint(data),
        "prompt_sha256": hashlib.sha256(agent_prompt(data).encode("utf-8")).hexdigest(),
    }


def persist_manifest_freeze(data: dict[str, Any]) -> dict[str, Any]:
    """Create or verify the write-once identity before any force rebuild.

    The per-sample workspace is intentionally disposable.  Keeping this small
    identity in a separate control tree means a failed ``prepare --force`` can
    never erase the evidence needed to reject a changed acceptance contract.
    """
    expected = manifest_freeze_identity(data)
    sample_id = expected["sample_id"]
    owner = validated_id(
        f"freeze-{os.getpid()}-{threading.get_ident()}", "manifest_freeze_owner"
    )
    resource = "manifest-freeze-" + hashlib.sha256(sample_id.encode("utf-8")).hexdigest()[:20]
    lease = acquire_serial_resource_lease(resource, owner, lease_seconds=120, wait_seconds=120)
    try:
        path = manifest_freeze_path(data)
        if os.path.lexists(str(path)):
            require_trusted_regular_file(path, "样本不可变 manifest 身份")
            require_no_link_components(path, STATE / "manifest-freezes", "样本不可变 manifest 身份")
            if load_json(path) != expected:
                raise FactoryError(
                    "完整 manifest 已由不可变控制记录冻结；任何字段变更都必须使用新 sample_id"
                )
        else:
            require_no_link_components(
                path.parent, STATE, "样本不可变 manifest 身份目录"
            )
            write_json(path, expected)
            require_trusted_regular_file(path, "样本不可变 manifest 身份")
        return expected
    finally:
        release_resource_lease(lease)


def controller_slot_identity() -> str:
    configured = os.environ.get("GO_FACTORY_INSTANCE_ID")
    if not configured and DEPLOYMENT_SETTINGS is not None:
        configured = DEPLOYMENT_SETTINGS.instance_id
    return validated_id(configured or "local-slot", "controller_slot_id")


def slot_lifecycle_path(slot_id: str | None = None) -> Path:
    identity = validated_id(slot_id or controller_slot_identity(), "controller_slot_id")
    return STATE / "slot-lifecycle" / f"{identity}.json"


def _slot_lifecycle_resource(slot_id: str) -> str:
    return f"slot-transition-{hashlib.sha256(slot_id.encode('utf-8')).hexdigest()[:20]}"


def register_slot_cleanup_requirement(data: dict[str, Any], run_dir: Path) -> dict[str, Any]:
    """Atomically fence a controller slot until this accepted sample is cleaned."""
    slot_id = controller_slot_identity()
    owner = validated_id(
        f"slot-mark-{os.getpid()}-{threading.get_ident()}", "slot_lifecycle_owner"
    )
    lease = acquire_serial_resource_lease(
        _slot_lifecycle_resource(slot_id), owner, lease_seconds=120, wait_seconds=60
    )
    try:
        path = slot_lifecycle_path(slot_id)
        existing = load_json(path) if path.is_file() else None
        if (
            existing is not None
            and existing.get("status") == "cleanup_required"
            and (
                existing.get("sample_id") != data.get("sample_id")
                or existing.get("run_id") != run_dir.name
            )
        ):
            raise FactoryError(
                "当前 controller slot 的上一题尚未完成交付后清理，禁止登记下一题"
            )
        formal_receipt = run_dir / "formal-export-receipt.json"
        record = {
            "schema_version": 1,
            "slot_id": slot_id,
            "status": "cleanup_required",
            "sample_id": validated_id(data.get("sample_id"), "sample_id"),
            "run_id": validated_id(run_dir.name, "run_id"),
            "manifest": str(sample_state(data) / "manifest.json"),
            "manifest_sha256": manifest_fingerprint(data),
            "formal_export_receipt": (
                str(formal_receipt) if formal_receipt.is_file() else None
            ),
            "formal_export_receipt_sha256": (
                sha256_file(formal_receipt) if formal_receipt.is_file() else None
            ),
            "registered_at": utc_now(),
            "updated_at": utc_now(),
        }
        write_json(path, record)
        return record
    finally:
        release_resource_lease(lease)


def ensure_slot_clean_before_next_sample(
    next_sample_id: str | None = None,
) -> dict[str, Any]:
    """Automatically clean the prior delivered task before this slot can advance."""
    requested = (
        validated_id(next_sample_id, "next_sample_id")
        if next_sample_id is not None else None
    )
    slot_id = controller_slot_identity()
    owner = validated_id(
        f"slot-clean-{os.getpid()}-{threading.get_ident()}", "slot_lifecycle_owner"
    )
    lease = acquire_serial_resource_lease(
        _slot_lifecycle_resource(slot_id), owner, lease_seconds=3600, wait_seconds=60
    )
    try:
        path = slot_lifecycle_path(slot_id)
        if not path.is_file():
            return {"slot_id": slot_id, "status": "clean", "cleanup_performed": False}
        record = load_json(path)
        if record.get("schema_version") != 1 or record.get("slot_id") != slot_id:
            raise FactoryError("controller slot lifecycle 记录身份无效")
        status = record.get("status")
        if status == "clean":
            return {**record, "cleanup_performed": False}
        if status != "cleanup_required":
            raise FactoryError("controller slot lifecycle 处于未知状态，禁止领取下一题")
        previous_sample = validated_id(record.get("sample_id"), "previous_sample_id")
        previous_run_id = validated_id(record.get("run_id"), "previous_run_id")
        if requested == previous_sample:
            return {**record, "cleanup_performed": False, "same_sample_resume": True}
        manifest_path = Path(str(record.get("manifest") or "")).resolve(strict=False)
        expected_manifest = sample_state({"sample_id": previous_sample}) / "manifest.json"
        if manifest_path != expected_manifest.resolve(strict=False):
            raise FactoryError("controller slot lifecycle 的上一题 manifest 路径越界")
        previous_data = load_json(manifest_path)
        if previous_data.get("sample_id") != previous_sample:
            raise FactoryError("controller slot lifecycle 的上一题 manifest 已漂移")
        if manifest_fingerprint(previous_data) != record.get("manifest_sha256"):
            configured_definitions = os.environ.get(
                "GO_FACTORY_SAMPLE_DEFINITIONS_ROOT"
            )
            definitions_root = Path(
                configured_definitions or (ROOT / "samples")
            ).expanduser().absolute()
            definition_path = definitions_root / previous_sample / "manifest.json"
            if (
                not definition_path.is_file()
                or is_link_or_reparse(definition_path)
            ):
                raise FactoryError("controller slot lifecycle 的上一题 manifest 已漂移")
            require_no_link_components(
                definition_path, definitions_root, "上一题样本定义 manifest"
            )
            definition_data = load_json(definition_path)
            if (
                definition_data.get("sample_id") != previous_sample
                or manifest_fingerprint(definition_data)
                != record.get("manifest_sha256")
                or preparation_fingerprint(definition_data)
                != preparation_fingerprint(previous_data)
            ):
                raise FactoryError("controller slot lifecycle 的上一题 manifest 已漂移")
            previous_data = definition_data
        previous_run = latest_run(previous_sample)
        if previous_run.name != previous_run_id:
            raise FactoryError("controller slot lifecycle 不是上一题的最新 run")
        cleanup = post_delivery_cleanup(previous_data)
        receipt = cleanup_receipt_path(previous_data, previous_run)
        if (
            cleanup.get("status") != "completed"
            or not receipt.is_file()
            or is_link_or_reparse(receipt)
        ):
            raise FactoryError("上一题 cleanup 没有形成完整签收，禁止领取下一题")
        completed = {
            **record,
            "status": "clean",
            "cleanup_requirement_sha256": sha256_file(path),
            "cleanup_receipt": str(receipt),
            "cleanup_receipt_sha256": sha256_file(receipt),
            "cleaned_at": utc_now(),
            "updated_at": utc_now(),
        }
        write_json(path, completed)
        return {**completed, "cleanup_performed": True}
    finally:
        release_resource_lease(lease)


def _prepare_impl(data: dict[str, Any], force: bool) -> dict[str, Any]:
    ensure_slot_clean_before_next_sample(str(data.get("sample_id") or ""))
    require_valid(data)
    # ``--force`` may rebuild the bytes for the same frozen task, but it must
    # never turn an existing sample id into a different acceptance contract.
    # Check before removing any prepared state so a changed prompt, gold field,
    # runner or publication policy cannot erase the evidence that would expose
    # the drift.
    require_frozen_prepared_manifest(data, allow_incomplete_rebuild=force)
    require_automated_source_policy(data)
    # Persist outside STATE/samples before force can delete the rebuildable tree.
    persist_manifest_freeze(data)
    root = sample_state(data)
    reserved_empty_root = False
    if root.exists():
        if not force:
            if any(root.iterdir()):
                raise FactoryError(f"样本已准备: {root}；需要重建时显式传 --force")
            # Deployment bootstrap may pre-create an empty per-sample directory
            # on the host side of a WSL/NTFS mount. An empty directory contains
            # no prepared evidence and can be claimed safely by this invocation.
            reserved_empty_root = True
    else:
        # Reserve the final sample-state name before slow upstream attestation.
        # On a shared WSL/NTFS state root, deleting a previous directory can leave
        # that name temporarily invisible to stat(2) while a later mkdir receives
        # EEXIST. Reserving the empty directory immediately avoids that race and
        # still leaves all state unpublished until the checks below complete.
        root.parent.mkdir(parents=True, exist_ok=True)
        root.mkdir(exist_ok=False)
        reserved_empty_root = True
    source_repo = Path(data["source"]["repo"]).expanduser().resolve()
    if not source_repo.is_dir():
        raise FactoryError(f"当前版本只接受已审核的本地仓库路径: {source_repo}")
    base = data["source"]["base_commit"]
    fix = data["source"]["fix_commit"]
    for name, commit in (("base", base), ("fix", fix)):
        resolved = git(source_repo, "rev-parse", "--verify", f"{commit}^{{commit}}")['stdout'].strip()
        if resolved != commit:
            raise FactoryError(f"{name} 必须解析为 manifest 中的精确 40 位 commit SHA")
    parent_line = git(source_repo, "rev-list", "--parents", "-n", "1", fix)["stdout"].strip().split()
    if parent_line != [fix, base]:
        raise FactoryError("fix 必须是非 merge 提交，且唯一父提交必须精确等于 base")
    upstream_attestation = fetch_github_upstream_attestation(data, source_repo)

    # Derive the complete test delta from the two immutable trees.  The manifest
    # is a frozen assertion, not the discovery mechanism: omitting even one test
    # changed by C would otherwise let calibration and verification use an
    # incomplete test bundle.
    public_test_paths = list(data["source"].get("public_test_paths", []))
    base_test_entries = git_tree_go_test_entries(source_repo, base)
    fix_test_entries = git_tree_go_test_entries(source_repo, fix)
    actual_changed_go_test_paths = sorted(
        path
        for path in set(base_test_entries) | set(fix_test_entries)
        if base_test_entries.get(path) != fix_test_entries.get(path)
    )
    if sorted(public_test_paths) != actual_changed_go_test_paths:
        omitted = sorted(set(actual_changed_go_test_paths) - set(public_test_paths))
        extra = sorted(set(public_test_paths) - set(actual_changed_go_test_paths))
        raise FactoryError(
            "public_test_paths 必须精确等于 fix commit C 相对 base D 的全部 Go 测试变更"
            f"（漏报={omitted[:20]}，误报={extra[:20]}）"
        )
    invalid_fix_tests = sorted(
        path
        for path in actual_changed_go_test_paths
        if fix_test_entries.get(path, {}).get("type") != "blob"
        or fix_test_entries.get(path, {}).get("mode") not in {"100644", "100755"}
    )
    invalid_base_tests = sorted(
        path
        for path in actual_changed_go_test_paths
        if path in base_test_entries
        and (
            base_test_entries[path].get("type") != "blob"
            or base_test_entries[path].get("mode") not in {"100644", "100755"}
        )
    )
    if invalid_fix_tests or invalid_base_tests:
        raise FactoryError(
            "C 测试差异只允许新增或修改普通 Go 测试文件，不允许删除、子模块或符号链接: "
            + ", ".join(sorted(set(invalid_fix_tests + invalid_base_tests))[:20])
        )

    if root.exists() and not reserved_empty_root:
        safe_remove_tree(root, STATE / "samples")
    if reserved_empty_root:
        if any(root.iterdir()):
            raise FactoryError("新占用的样本状态目录在 prepare 期间被并发写入")
    else:
        root.mkdir(parents=True, exist_ok=True)
    protected = root / "protected"
    protected.mkdir(parents=True, exist_ok=True)
    upstream_attestation_path = protected / "upstream-attestation.json"
    write_json(upstream_attestation_path, upstream_attestation)
    evidence_path = Path(data["source"]["source_import_evidence"]).expanduser().resolve()
    frozen_evidence = protected / "source-import.json"
    shutil.copy2(evidence_path, frozen_evidence)
    expected_evidence_sha = data["source"]["source_import_evidence_sha256"]
    if sha256_file(frozen_evidence) != expected_evidence_sha:
        raise FactoryError("冻结来源证据时发现 SHA-256 漂移，拒绝继续")
    # 文本模式无法保留 tar 原始字节，因此此操作使用二进制子进程。
    binary = subprocess.run(
        [
            "git",
            "-c", "core.autocrlf=false",
            "-c", "core.eol=lf",
            "-c", "core.safecrlf=false",
            "-C", str(source_repo),
            "archive", "--format=tar", base,
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=300,
        check=False,
    )
    if binary.returncode != 0:
        raise FactoryError(binary.stderr.decode("utf-8", "replace"))
    baseline = root / "baseline"
    oracle = root / "oracle"
    safe_extract_tar(binary.stdout, baseline)
    safe_extract_tar(binary.stdout, oracle)

    # 应用补丁前先建立独立仓库边界。若没有这些本地 .git 目录，Git 可能发现外层工厂
    # 工作树，并把补丁路径解析到无关的仓库根目录。
    for workspace in (baseline, oracle):
        initialized = run_process(["git", "init", "--quiet"], cwd=workspace, timeout=60)
        if initialized["returncode"] != 0:
            raise FactoryError(initialized["stderr"])
        # 必须在 git apply 前写入仓库级配置；否则 Windows 的全局
        # core.autocrlf/core.eol 会把 C 的规范 LF blob 改写成 CRLF。
        configure_canonical_git_bytes(workspace)

    patch_result = run_process(["git", "-C", str(source_repo), "diff", "--binary", base, fix, "--"], timeout=300)
    if patch_result["returncode"] != 0 or not patch_result["stdout"].strip():
        raise FactoryError("base 到 fix 的 gold patch 为空或无法生成")
    gold_patch = protected / "gold.patch"
    # Git patch 面向字节。Windows 上 Path.write_text() 会把 LF 转为 CRLF；
    # 当归档源码使用 LF 时，`git apply` 会把额外 CR 字节视为 hunk 内容，
    # 因此这里持久化标准 UTF-8/LF 字节。
    gold_patch.write_bytes(patch_result["stdout"].encode("utf-8"))

    # 工厂工作区本身可能位于另一个 Git 工作树下。`--no-index` 进一步保证解压目录是
    # 唯一的补丁目标，不受外层仓库影响。
    apply_result = run_process(
        ["git", "apply", "--no-index", "--binary", str(gold_patch)], cwd=oracle, timeout=300
    )
    if apply_result["returncode"] != 0:
        raise FactoryError(f"gold patch 无法应用到 base: {apply_result['stderr']}")

    public_test_patch = None
    test_sources: list[dict[str, Any]] = []
    if public_test_paths:
        for relative_path in public_test_paths:
            changed = run_process(
                ["git", "-C", str(source_repo), "diff", "--name-only", base, fix, "--", relative_path],
                timeout=120,
            )
            changed_paths = [line.strip().replace("\\", "/") for line in changed["stdout"].splitlines() if line.strip()]
            fix_blob_sha = git_blob_sha256(source_repo, fix, relative_path)
            if changed["returncode"] != 0 or changed_paths != [relative_path] or fix_blob_sha is None:
                raise FactoryError(
                    f"public_test_paths 中的 {relative_path} 必须是同一真实 fix commit 直接新增或修改的 Go 测试"
                )
            test_sources.append({
                "path": relative_path,
                "baseline_source": "fix_commit_public_test_patch",
                "base_blob_sha256": git_blob_sha256(source_repo, base, relative_path),
                "prepared_base_blob_sha256": (
                    sha256_file(baseline / relative_path)
                    if (baseline / relative_path).is_file()
                    else None
                ),
                "fix_blob_sha256": fix_blob_sha,
            })
        public_result = run_process(
            ["git", "-C", str(source_repo), "diff", "--binary", base, fix, "--", *public_test_paths],
            timeout=300,
        )
        if public_result["returncode"] != 0 or not public_result["stdout"].strip():
            raise FactoryError("public_test_paths 未产生可应用的测试补丁")
        public_test_patch = root / "protected" / "public-tests.patch"
        public_test_patch.write_bytes(public_result["stdout"].encode("utf-8"))
        # C-only tests are controller evidence.  Keep their bytes under protected/
        # and inject them only into disposable calibration/verification copies.
        # The frozen D baseline and every Task Agent workspace remain exact D source.

    base_test_listing = git(source_repo, "ls-tree", "-r", "--name-only", base)["stdout"].splitlines()
    public_set = set(public_test_paths)
    for relative_path in sorted(path for path in base_test_listing if path.endswith("_test.go") and path not in public_set):
        test_sources.append({
            "path": relative_path,
            "baseline_source": "base_commit",
            "base_blob_sha256": git_blob_sha256(source_repo, base, relative_path),
            "prepared_base_blob_sha256": sha256_file(baseline / relative_path),
            "fix_blob_sha256": git_blob_sha256(source_repo, fix, relative_path),
        })
    test_provenance = {
        "schema_version": 1,
        "base_commit": base,
        "fix_commit": fix,
        "public_test_paths": public_test_paths,
        "actual_changed_go_test_paths": actual_changed_go_test_paths,
        "public_test_paths_complete": True,
        "tests": test_sources,
        "factory_authored_tests": False,
        "statement": "初始测试仅来自真实 base commit，或来自同一真实 fix commit 中显式列出的公开测试变更。",
    }
    write_json(protected / "test-provenance.json", test_provenance)

    leaks = leakage_scan(baseline)
    if leaks:
        raise FactoryError("快照疑似泄漏答案，自动拒绝候选: " + ", ".join(leaks[:20]))
    base_file_modes = git_tree_file_modes(source_repo, base)
    fix_file_modes = git_tree_file_modes(source_repo, fix)
    baseline_file_modes = dict(base_file_modes)
    init_baseline_repo(baseline, baseline_file_modes)
    init_baseline_repo(oracle, fix_file_modes)
    source_file_modes = {
        "schema_version": 2,
        "base_tree": git(source_repo, "rev-parse", f"{base}^{{tree}}")['stdout'].strip(),
        "fix_tree": git(source_repo, "rev-parse", f"{fix}^{{tree}}")['stdout'].strip(),
        "baseline": git_tree_file_modes(baseline),
        "oracle": git_tree_file_modes(oracle),
        "new_implementation_file_default": "100644",
    }
    source_file_modes_path = protected / "source-file-modes.json"
    write_json(source_file_modes_path, source_file_modes)
    result = {
        "sample_id": data["sample_id"],
        "prepared_at": utc_now(),
        "source_repo": str(source_repo),
        "base_commit": base,
        "fix_commit": fix,
        "production_eligible": True,
        "manifest_sha256": manifest_fingerprint(data),
        "preparation_sha256": preparation_fingerprint(data),
        "prompt_sha256": hashlib.sha256(data["user_query"].strip().encode("utf-8")).hexdigest(),
        "source_provenance": {
            "schema_version": 2,
            "upstream_repo": data["source"]["upstream_repo"],
            "base_commit": base,
            "fix_commit": fix,
            "fix_parent": base,
            "base_tree": git(source_repo, "rev-parse", f"{base}^{{tree}}")['stdout'].strip(),
            "fix_tree": git(source_repo, "rev-parse", f"{fix}^{{tree}}")['stdout'].strip(),
            "source_import_evidence": "protected/source-import.json",
            "source_import_evidence_sha256": sha256_file(frozen_evidence),
            "upstream_attestation": "protected/upstream-attestation.json",
            "upstream_attestation_sha256": sha256_file(upstream_attestation_path),
            "test_provenance": "protected/test-provenance.json",
            "test_provenance_sha256": sha256_file(protected / "test-provenance.json"),
            "public_test_patch": "protected/public-tests.patch" if public_test_patch else None,
            "public_test_patch_sha256": sha256_file(public_test_patch) if public_test_patch else None,
            "source_file_modes": "protected/source-file-modes.json",
            "source_file_modes_sha256": sha256_file(source_file_modes_path),
        },
        "baseline_hash": tree_hash(baseline),
        "oracle_hash": tree_hash(oracle),
        "leakage_findings": leaks,
        "public_test_paths": public_test_paths,
        "public_test_patch_sha256": sha256_file(public_test_patch) if public_test_patch else None,
    }
    write_json(root / "prepared.json", result)
    write_json(root / "manifest.json", data)
    return result


def prepare(data: dict[str, Any], force: bool) -> dict[str, Any]:
    """Prepare one sample under a cross-process, sample-scoped transaction fence."""
    sample_id = validated_id(data.get("sample_id"), "sample_id")
    owner = validated_id(
        f"prepare-{os.getpid()}-{threading.get_ident()}", "sample_prepare_owner"
    )
    resource = "sample-prepare-" + hashlib.sha256(sample_id.encode("utf-8")).hexdigest()[:20]
    lease = acquire_serial_resource_lease(
        resource,
        owner,
        lease_seconds=86400,
        wait_seconds=0,
    )
    try:
        root = sample_state(data)
        existed_before = root.exists()
        try:
            return _prepare_impl(data, force)
        except Exception:
            if not existed_before and root.exists():
                safe_remove_tree(root, STATE / "samples")
            raise
    finally:
        release_resource_lease(lease)


def refresh_upstream_attestation(data: dict[str, Any]) -> dict[str, Any]:
    """仅刷新 GitHub exact-fetch 证明，不运行校准、任务 Agent、QC 或导出。"""
    require_valid(data)
    require_automated_source_policy(data)
    require_frozen_prepared_manifest(data)
    state = sample_state(data)
    prepared_path = state / "prepared.json"
    stored_manifest_path = state / "manifest.json"
    if not prepared_path.is_file() or not stored_manifest_path.is_file():
        raise FactoryError("样本尚未 prepare；请先运行 prepare，而不是刷新上游证明")
    stored_manifest = load_json(stored_manifest_path)
    if preparation_fingerprint(stored_manifest) != preparation_fingerprint(data):
        raise FactoryError(
            "当前 manifest 的来源/复现/runner 输入与已 prepare 样本不一致，"
            "不能只刷新上游证明"
        )
    prepared = load_json(prepared_path)
    source_repo = Path(data["source"]["repo"]).expanduser().resolve()
    attestation = fetch_github_upstream_attestation(data, source_repo)

    protected = state / "protected"
    protected.mkdir(parents=True, exist_ok=True)
    source_evidence = Path(data["source"]["source_import_evidence"]).expanduser().resolve()
    frozen_evidence = protected / "source-import.json"
    shutil.copy2(source_evidence, frozen_evidence)
    expected_evidence_sha = data["source"]["source_import_evidence_sha256"]
    if sha256_file(frozen_evidence) != expected_evidence_sha:
        raise FactoryError("刷新上游证明时来源证据 SHA-256 漂移")
    attestation_path = protected / "upstream-attestation.json"
    write_json(attestation_path, attestation)

    provenance = prepared.get("source_provenance") if isinstance(prepared.get("source_provenance"), dict) else {}
    provenance.update({
        "schema_version": 2,
        "upstream_repo": data["source"]["upstream_repo"],
        "base_commit": data["source"]["base_commit"],
        "fix_commit": data["source"]["fix_commit"],
        "fix_parent": data["source"]["base_commit"],
        "base_tree": attestation["base_tree"],
        "fix_tree": attestation["fix_tree"],
        "source_import_evidence": "protected/source-import.json",
        "source_import_evidence_sha256": sha256_file(frozen_evidence),
        "upstream_attestation": "protected/upstream-attestation.json",
        "upstream_attestation_sha256": sha256_file(attestation_path),
    })
    test_provenance = protected / "test-provenance.json"
    if test_provenance.is_file():
        provenance.update({
            "test_provenance": "protected/test-provenance.json",
            "test_provenance_sha256": sha256_file(test_provenance),
        })
    prepared.update({
        "production_eligible": True,
        "manifest_sha256": manifest_fingerprint(data),
        "preparation_sha256": preparation_fingerprint(data),
        "source_provenance": provenance,
        "upstream_attestation_refreshed_at": utc_now(),
    })
    write_json(prepared_path, prepared)
    return {
        "sample_id": data["sample_id"],
        "refreshed": True,
        "upstream_attestation": str(attestation_path),
        "upstream_attestation_sha256": sha256_file(attestation_path),
        "prepared": str(prepared_path),
        "calibration_rerun": False,
        "task_agent_rerun": False,
    }


def require_frozen_prepared_manifest(
    data: dict[str, Any],
    *,
    allow_incomplete_rebuild: bool = False,
) -> dict[str, Any] | None:
    """Require the complete manifest identity to remain immutable after prepare.

    Runtime limits, gold metadata, success criteria and publication policy all
    affect acceptance or delivery.  They therefore freeze together with the
    source and prompt.  A rejected run may start again only from the same exact
    manifest; changing any field requires a new sample identity and fresh
    preparation before a CLI authorization exists.
    """
    state = sample_state(data)
    manifest_path = state / "manifest.json"
    prepared_path = state / "prepared.json"
    freeze_path = manifest_freeze_path(data)
    frozen_identity = None
    if os.path.lexists(str(freeze_path)):
        require_trusted_regular_file(freeze_path, "样本不可变 manifest 身份")
        require_no_link_components(
            freeze_path, STATE / "manifest-freezes", "样本不可变 manifest 身份"
        )
        frozen_identity = load_json(freeze_path)
        if frozen_identity != manifest_freeze_identity(data):
            raise FactoryError(
                "完整 manifest 已由不可变控制记录冻结；任何字段变更都必须使用新 sample_id"
            )
    manifest_exists = os.path.lexists(str(manifest_path))
    prepared_exists = os.path.lexists(str(prepared_path))
    if not manifest_exists and not prepared_exists:
        return frozen_identity
    if manifest_exists != prepared_exists:
        if frozen_identity is not None and allow_incomplete_rebuild:
            return frozen_identity
        raise FactoryError("已 prepare 样本的 manifest/prepared 状态不完整，拒绝继续")
    if frozen_identity is None:
        # Upgrade an older prepared sample before any later force rebuild can
        # remove its in-tree manifest identity.
        frozen_identity = persist_manifest_freeze(data)
    for label, path in (("manifest", manifest_path), ("prepared", prepared_path)):
        require_trusted_regular_file(path, f"已 prepare 样本的 {label}")
        require_no_link_components(path, state, f"已 prepare 样本的 {label}")

    stored = load_json(manifest_path)
    prepared = load_json(prepared_path)
    current_sha = manifest_fingerprint(data)
    stored_sha = manifest_fingerprint(stored)
    preparation_sha = preparation_fingerprint(data)
    prompt_sha = hashlib.sha256(agent_prompt(data).encode("utf-8")).hexdigest()
    if (
        stored_sha != current_sha
        or prepared.get("manifest_sha256") != current_sha
        or prepared.get("preparation_sha256") not in {None, preparation_sha}
        or prepared.get("prompt_sha256") not in {None, prompt_sha}
    ):
        raise FactoryError(
            "完整 manifest 已在 prepare 时冻结；任何字段变更都必须使用新 sample_id 重新准备"
        )
    return {
        "manifest_sha256": current_sha,
        "preparation_sha256": preparation_sha,
        "prompt_sha256": prompt_sha,
    }


def command_in_runner(
    command: str,
    workspace: Path,
    runner: dict[str, Any],
    *,
    allow_host_exec: bool,
) -> dict[str, Any]:
    timeout = int(runner.get("timeout_seconds", load_defaults().get("command_timeout_seconds", 900)))
    if runner.get("type") == "docker":
        image = runner.get("image")
        if not image:
            raise FactoryError("docker runner 缺少 image")
        if runner.get("network", "none") != "none":
            raise FactoryError("生产验证只允许 network=none 的 Docker runner")
        container_name = "go-factory-" + hashlib.sha1(os.urandom(16)).hexdigest()[:16]
        configured_user = runner.get("user")
        if configured_user not in (None, "65534:65534"):
            raise FactoryError("docker runner user 只能使用固定的 65534:65534")
        container_user = "65534:65534"
        args = [
            "docker", "run", "--rm", "--name", container_name,
            "--network", "none",
            "--read-only",
            "--cap-drop", "ALL",
            "--security-opt", "no-new-privileges",
            "--pids-limit", str(runner.get("pids_limit", 256)),
            "--user", container_user,
            "--tmpfs", "/tmp:rw,exec,nosuid,nodev,mode=1777",
            "--tmpfs", "/cache:rw,exec,nosuid,nodev,mode=1777",
            "-e", "GOTOOLCHAIN=local",
            "-e", "HOME=/tmp",
            "-e", "TMPDIR=/tmp",
            "-e", "GOTMPDIR=/tmp",
            "-e", "GOCACHE=/cache/go-build",
            "-e", "GOMODCACHE=/go/pkg/mod",
            "-e", "GOPROXY=off",
            "-e", "GOFLAGS=-mod=readonly",
            "--mount", f"type=bind,source={workspace.resolve()},target=/workspace,readonly",
            "-w", "/workspace",
        ]
        if runner.get("go111module") == "off":
            args += ["-e", "GO111MODULE=off"]
        if runner.get("memory"):
            args += ["--memory", str(runner["memory"])]
        if runner.get("cpus"):
            args += ["--cpus", str(runner["cpus"])]
        # 登录 shell 可能覆盖镜像 PATH，并隐藏 /usr/local/go/bin。
        args += [str(image), "sh", "-c", command]
        resource_owner = (
            f"docker-{os.getpid()}-{threading.get_ident()}-{secrets.token_hex(8)}"
        )
        resource_lease = acquire_docker_resource_lease(
            resource_owner,
            execution_timeout_seconds=timeout,
        )
        released = False
        try:
            result = run_process(args, timeout=timeout)
            if result.get("timed_out"):
                run_process(["docker", "rm", "-f", container_name], timeout=30)
        finally:
            release_resource_lease(resource_lease)
            released = True
        result["docker_resource_lease"] = {
            "resource": resource_lease["resource"],
            "slot": resource_lease["slot"],
            "slot_count": resource_lease["slot_count"],
            "leased_at": resource_lease["leased_at"],
            "lease_expires_at": resource_lease["lease_expires_at"],
            "released": released,
        }
        result["docker_isolation"] = {
            "network_none": True,
            "rootfs_read_only": True,
            "workspace_read_only": True,
            "capabilities_dropped": True,
            "no_new_privileges": True,
            "non_root_user": True,
            "ephemeral_tmpfs": True,
            "module_downloads_disabled": True,
        }
        return result
    if not allow_host_exec:
        raise FactoryError("host runner 会执行 manifest 中的命令；必须显式传 --allow-host-exec")
    if os.name == "nt":
        args = ["powershell", "-NoProfile", "-NonInteractive", "-Command", command]
    else:
        args = ["sh", "-lc", command]
    result = run_process(args, cwd=workspace, timeout=timeout)
    result["docker_isolation"] = {
        "network_none": False,
        "rootfs_read_only": False,
        "workspace_read_only": False,
        "capabilities_dropped": False,
        "no_new_privileges": False,
        "non_root_user": False,
        "ephemeral_tmpfs": False,
        "module_downloads_disabled": False,
    }
    return result


def run_suite(
    commands: Iterable[str],
    workspace: Path,
    runner: dict[str, Any],
    *,
    allow_host_exec: bool,
) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    for command in commands:
        result = command_in_runner(command, workspace, runner, allow_host_exec=allow_host_exec)
        result["command"] = command
        results.append(result)
        if result["returncode"] != 0:
            break
    return results


def docker_isolation_complete(result: dict[str, Any]) -> bool:
    isolation = result.get("docker_isolation")
    return isinstance(isolation, dict) and bool(isolation) and all(value is True for value in isolation.values())


def secure_disposable_scratch_root(root: Path) -> None:
    """Keep protected disposable copies private from other host users."""
    if os.name != "posix":
        return
    if is_link_or_reparse(root):
        raise FactoryError("一次性验证父目录不能是链接或 reparse point")
    info = root.lstat()
    if not stat.S_ISDIR(info.st_mode):
        raise FactoryError("一次性验证父目录不是普通目录")
    geteuid = getattr(os, "geteuid", None)
    if callable(geteuid) and info.st_uid != geteuid():
        raise FactoryError("一次性验证父目录不属于当前有效用户")
    os.chmod(root, stat.S_IRUSR | stat.S_IWUSR | stat.S_IXUSR)
    secured = root.lstat()
    if stat.S_IMODE(secured.st_mode) != 0o700:
        raise FactoryError("一次性验证父目录无法收紧为 0700")


def make_disposable_runner_tree_readable(root: Path) -> None:
    """Expose one disposable bind tree read-only to an unprivileged container.

    The controlled scratch parent remains private (0700). Docker bind-mounts the
    child directly, so only that fresh copy needs read/traverse bits. Canonical
    source trees and protected controller material are never chmodded.
    """
    if os.name != "posix":
        return
    parent = root.parent
    secure_disposable_scratch_root(parent)
    if is_link_or_reparse(root):
        raise FactoryError("一次性验证目录不能是链接或 reparse point")
    root_info = root.lstat()
    if not stat.S_ISDIR(root_info.st_mode):
        raise FactoryError("一次性验证目录不是普通目录")
    entries = _tree_entries_without_following_links(root, exclude_root_git=False)
    for path in (root, *entries):
        info = path.lstat()
        reparse = bool(
            getattr(info, "st_file_attributes", 0)
            & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
        )
        if path.is_symlink() or reparse:
            raise FactoryError("一次性验证目录包含链接或 reparse point")
        mode = stat.S_IMODE(info.st_mode)
        if stat.S_ISDIR(info.st_mode):
            os.chmod(path, mode | stat.S_IRGRP | stat.S_IROTH | stat.S_IXGRP | stat.S_IXOTH)
        elif stat.S_ISREG(info.st_mode):
            readable_mode = mode | stat.S_IRGRP | stat.S_IROTH
            if mode & (stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH):
                readable_mode |= stat.S_IXGRP | stat.S_IXOTH
            os.chmod(path, readable_mode)
        else:
            raise FactoryError("一次性验证目录包含非常规文件")


def batched_go_test_command(
    command: str,
    repeat: int,
    *,
    boundary_nonce: str,
) -> str:
    """Wrap one direct ``go test`` in a single-container process loop.

    Each repetition remains ``-count=1`` and therefore gets its own test
    process.  The shell emits nonce-bound start/end records outside the
    ``go test -json`` stream.  Test output cannot impersonate those records:
    test2json serializes it inside an ``Output`` field rather than writing a
    second top-level JSON object.
    """
    if repeat < 2:
        raise FactoryError("批量 go test 的 repeat 必须至少为 2")
    if (
        not isinstance(boundary_nonce, str)
        or re.fullmatch(r"[0-9a-f]{64}", boundary_nonce) is None
    ):
        raise FactoryError("批量 go test 的边界 nonce 必须是 64 位小写十六进制值")
    try:
        tokens = list(shlex.split(command, posix=True))
    except ValueError as exc:
        raise FactoryError("批量 go test 命令无法可靠解析") from exc
    if tokens[:2] != ["go", "test"]:
        raise FactoryError("20 次批量复现只接受直接的 go test 命令")
    rewritten: list[str] = []
    count_seen = False
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if token == "-count" and index + 1 < len(tokens):
            if tokens[index + 1] != "1" or count_seen:
                raise FactoryError("批量 go test 要求输入命令只含一个 -count=1")
            rewritten.extend(["-count", "1"])
            count_seen = True
            index += 2
            continue
        if token.startswith("-count="):
            if token != "-count=1" or count_seen:
                raise FactoryError("批量 go test 要求输入命令只含一个 -count=1")
            rewritten.append("-count=1")
            count_seen = True
            index += 1
            continue
        rewritten.append(token)
        index += 1
    if not count_seen:
        raise FactoryError("批量 go test 输入命令缺少 -count=1")
    json_count = rewritten.count("-json")
    if json_count > 1:
        raise FactoryError("批量 go test 输入命令不能重复声明 -json")
    if json_count == 0:
        rewritten.insert(2, "-json")
    go_command = shlex.join(rewritten)
    start_format = (
        '{"FactoryBoundary":"' + boundary_nonce
        + '","Iteration":%s,"Phase":"start"}\\n'
    )
    end_format = (
        '{"FactoryBoundary":"' + boundary_nonce
        + '","Iteration":%s,"Phase":"end","ReturnCode":%s}\\n'
    )
    return (
        "factory_status=0; factory_iteration=1; "
        f'while [ "$factory_iteration" -le {repeat} ]; do '
        f"printf {shlex.quote(start_format)} \"$factory_iteration\"; "
        f"{go_command}; factory_rc=$?; "
        f"printf {shlex.quote(end_format)} \"$factory_iteration\" \"$factory_rc\"; "
        'if [ "$factory_rc" -ne 0 ]; then factory_status=1; fi; '
        'factory_iteration=$((factory_iteration + 1)); '
        'done; exit "$factory_status"'
    )


def parse_go_test_json_batch(
    stdout: str,
    repeat: int,
    *,
    boundary_nonce: str,
) -> dict[str, Any]:
    """Reconstruct independent test processes from nonce-bound raw stdout."""
    if repeat < 2:
        raise FactoryError("批量 go test 的 repeat 必须至少为 2")
    if (
        not isinstance(boundary_nonce, str)
        or re.fullmatch(r"[0-9a-f]{64}", boundary_nonce) is None
    ):
        raise FactoryError("批量 go test 的边界 nonce 无效")
    if not stdout or not stdout.endswith("\n"):
        raise FactoryError("批量 go test 原始 stdout 缺少完整的末尾换行")

    iteration_events: list[list[dict[str, Any]]] = []
    iteration_raw_chunks: list[str] = []
    iteration_returncodes: list[int] = []
    current_events: list[dict[str, Any]] | None = None
    current_raw: list[str] = []
    expected_iteration = 1

    for line_number, raw_line in enumerate(stdout.splitlines(keepends=True), start=1):
        line = raw_line.rstrip("\r\n")
        if not line:
            raise FactoryError(f"批量 go test 原始 stdout 第 {line_number} 行为空")
        try:
            record = json.loads(line)
        except json.JSONDecodeError as exc:
            raise FactoryError(
                f"go test -json 第 {line_number} 行不是完整 JSON 记录"
            ) from exc
        if not isinstance(record, dict):
            raise FactoryError(f"go test -json 第 {line_number} 行不是对象")

        if "FactoryBoundary" in record:
            if record.get("FactoryBoundary") != boundary_nonce:
                raise FactoryError("批量 go test 原始边界 nonce 不一致")
            phase = record.get("Phase")
            iteration = record.get("Iteration")
            if isinstance(iteration, bool) or not isinstance(iteration, int):
                raise FactoryError("批量 go test 原始边界 iteration 无效")
            if phase == "start":
                if set(record) != {"FactoryBoundary", "Iteration", "Phase"}:
                    raise FactoryError("批量 go test start 边界字段不规范")
                if current_events is not None or iteration != expected_iteration:
                    raise FactoryError("批量 go test start 边界顺序不连续")
                current_events = []
                current_raw = [raw_line]
                continue
            if phase == "end":
                if set(record) != {
                    "FactoryBoundary", "Iteration", "Phase", "ReturnCode",
                }:
                    raise FactoryError("批量 go test end 边界字段不规范")
                returncode = record.get("ReturnCode")
                if (
                    current_events is None
                    or iteration != expected_iteration
                    or isinstance(returncode, bool)
                    or not isinstance(returncode, int)
                    or not 0 <= returncode <= 255
                ):
                    raise FactoryError("批量 go test end 边界顺序或返回码无效")
                if not current_events:
                    raise FactoryError(
                        f"批量 go test 第 {expected_iteration} 轮没有 go test -json 事件"
                    )
                current_raw.append(raw_line)
                iteration_events.append(current_events)
                iteration_raw_chunks.append("".join(current_raw))
                iteration_returncodes.append(returncode)
                current_events = None
                current_raw = []
                expected_iteration += 1
                continue
            raise FactoryError("批量 go test 原始边界 phase 无效")

        if current_events is None:
            raise FactoryError("go test -json 事件出现在迭代边界之外")
        if not isinstance(record.get("Action"), str):
            raise FactoryError("go test -json 包含无效事件")
        current_events.append(record)
        current_raw.append(raw_line)

    if current_events is not None:
        raise FactoryError("批量 go test 最后一轮缺少 end 边界")
    if expected_iteration != repeat + 1 or len(iteration_events) != repeat:
        raise FactoryError(
            "批量 go test 原始边界没有恰好覆盖所有迭代: "
            f"actual={len(iteration_events)} expected={repeat}"
        )

    iteration_passed: list[bool] = []
    iteration_output: list[str] = []
    top_level_tests: set[str] = set()
    expected_top_level_tests: set[str] | None = None
    run_counts: dict[str, int] = {}
    terminal_actions: dict[str, list[str]] = {}
    for index, (events, returncode) in enumerate(
        zip(iteration_events, iteration_returncodes), start=1,
    ):
        actions = [str(event["Action"]) for event in events]
        package_terminals = [
            str(event["Action"])
            for event in events
            if not event.get("Test") and event.get("Action") in {"pass", "fail", "skip"}
        ]
        if returncode == 0:
            if not package_terminals or any(action == "fail" for action in actions):
                raise FactoryError(
                    f"批量 go test 第 {index} 轮零返回码缺少可信包级成功终态"
                )
        elif "fail" not in actions:
            raise FactoryError(
                f"批量 go test 第 {index} 轮非零返回码缺少 go test 失败事件"
            )
        iteration_passed.append(returncode == 0)
        iteration_output.append("".join(
            str(event["Output"])
            for event in events
            if isinstance(event.get("Output"), str)
        ))
        current_top_level_tests: set[str] = set()
        for event in events:
            test_value = event.get("Test")
            if not isinstance(test_value, str) or not test_value or "/" in test_value:
                continue
            if event.get("Action") == "run":
                top_level_tests.add(test_value)
                current_top_level_tests.add(test_value)
                run_counts[test_value] = run_counts.get(test_value, 0) + 1
            if event.get("Action") in {"pass", "fail", "skip"}:
                terminal_actions.setdefault(test_value, []).append(str(event["Action"]))
        if not current_top_level_tests:
            raise FactoryError(
                f"批量 go test 第 {index} 轮没有运行任何顶层测试"
            )
        if expected_top_level_tests is None:
            expected_top_level_tests = current_top_level_tests
        elif current_top_level_tests != expected_top_level_tests:
            raise FactoryError(
                f"批量 go test 第 {index} 轮运行的顶层测试集合发生漂移"
            )

    return {
        "top_level_tests": sorted(top_level_tests),
        "run_counts": {name: run_counts[name] for name in sorted(run_counts)},
        "terminal_actions": {
            name: terminal_actions[name] for name in sorted(terminal_actions)
        },
        "iteration_passed": iteration_passed,
        "iteration_returncodes": iteration_returncodes,
        "iteration_output": iteration_output,
        "iteration_event_counts": [len(events) for events in iteration_events],
        "iteration_raw_sha256": [
            hashlib.sha256(chunk.encode("utf-8")).hexdigest()
            for chunk in iteration_raw_chunks
        ],
        "event_count": sum(len(events) for events in iteration_events),
        "boundary_count": repeat * 2,
        "package_terminal_action": "pass" if all(iteration_passed) else "fail",
    }


def validate_batched_go_test_evidence(
    attempts: Any,
    command: str,
    repeat: int,
    *,
    expected_passed: bool,
) -> dict[str, Any]:
    """Reparse one expanded batch and reject summaries not bound to raw JSON."""
    errors: list[str] = []

    def reject(message: str) -> None:
        errors.append(message)

    if not isinstance(attempts, list) or len(attempts) != repeat:
        return {
            "valid": False,
            "errors": [f"批量证据必须恰好展开 {repeat} 轮"],
            "reparsed_iteration_count": 0,
        }
    command_results: list[dict[str, Any]] = []
    for index, attempt in enumerate(attempts, start=1):
        if not isinstance(attempt, dict):
            reject(f"第 {index} 轮证据不是对象")
            continue
        commands = attempt.get("commands")
        if not isinstance(commands, list) or len(commands) != 1 or not isinstance(commands[0], dict):
            reject(f"第 {index} 轮必须引用唯一批量命令结果")
            continue
        command_results.append(commands[0])
        if attempt.get("iteration") != index:
            reject(f"第 {index} 轮 iteration 不连续")
        if attempt.get("execution_mode") != "go-test-process-loop-json-batch":
            reject(f"第 {index} 轮 execution_mode 无效")
        if attempt.get("batch_invocation_count") != 1:
            reject(f"第 {index} 轮没有绑定唯一批量调用")
        if attempt.get("batch_process_count") != repeat:
            reject(f"第 {index} 轮没有绑定完整的独立 go test 进程数")
        if attempt.get("passed") is not expected_passed or attempt.get("commands_passed") is not expected_passed:
            reject(f"第 {index} 轮汇总结果与预期不符")
        if attempt.get("source_unchanged") is not True:
            reject(f"第 {index} 轮源码哈希未保持")
        if attempt.get("docker_isolation_enforced") is not True:
            reject(f"第 {index} 轮缺少 Docker 隔离证明")

    if len(command_results) != repeat:
        return {"valid": False, "errors": errors, "reparsed_iteration_count": 0}

    boundary_nonce = command_results[0].get("batch_boundary_nonce")
    try:
        expected_command = batched_go_test_command(
            command,
            repeat,
            boundary_nonce=str(boundary_nonce or ""),
        )
    except FactoryError as exc:
        reject(str(exc))
        expected_command = ""

    raw_holders = [
        result for result in command_results
        if result.get("batch_raw_stdout") is not None
    ]
    if len(raw_holders) != 1 or command_results[0].get("batch_raw_stdout") is None:
        reject("批量证据必须只在第一轮保存唯一原始 stdout")
        raw_stdout = ""
    else:
        raw_stdout = raw_holders[0].get("batch_raw_stdout")
        if not isinstance(raw_stdout, str) or not raw_stdout:
            reject("批量原始 stdout 必须是非空字符串")
            raw_stdout = ""

    raw_sha256 = hashlib.sha256(raw_stdout.encode("utf-8")).hexdigest()
    stable_attempt_fields = (
        "batch_execution_sha256", "batch_event_count", "batch_boundary_count",
        "batch_iteration_event_counts", "batch_top_level_tests",
        "source_hash", "before_hash", "after_hash",
    )
    stable_command_fields = (
        "args", "batch_boundary_nonce", "batch_command", "batch_raw_stdout_sha256", "batch_repeat",
        "batch_returncode", "command", "docker_isolation", "docker_resource_lease",
        "finished_at", "started_at", "stderr", "timed_out",
    )
    for field in stable_attempt_fields:
        if any(attempt.get(field) != attempts[0].get(field) for attempt in attempts[1:]):
            reject(f"批量证据的 {field} 在逐轮展开中漂移")
    for field in stable_command_fields:
        if any(result.get(field) != command_results[0].get(field) for result in command_results[1:]):
            reject(f"批量命令结果的 {field} 在逐轮展开中漂移")

    if [result.get("batch_iteration") for result in command_results] != list(range(1, repeat + 1)):
        reject("batch_iteration 必须恰好覆盖 1..repeat")
    if any(result.get("batch_repeat") != repeat for result in command_results):
        reject("batch_repeat 与 manifest 重复次数不一致")
    if any(result.get("batch_boundary_nonce") != boundary_nonce for result in command_results):
        reject("批量边界 nonce 在逐轮展开中漂移")
    if any(
        result.get("batch_command") != expected_command
        or result.get("command") != expected_command
        for result in command_results
    ):
        reject("批量命令不是 manifest focused 命令的冻结进程循环")
    if any(result.get("batch_raw_stdout_sha256") != raw_sha256 for result in command_results):
        reject("批量原始 stdout SHA-256 不一致")
    if any(result.get("timed_out") is not False for result in command_results):
        reject("批量命令超时或超时字段缺失")

    args = command_results[0].get("args")
    if not isinstance(args, list) or args[:2] != ["docker", "run"]:
        reject("批量证据缺少唯一 docker run argv")
    else:
        if args.count("--name") != 1:
            reject("批量 docker argv 缺少唯一容器名")
        mounts = [
            item for item in args
            if isinstance(item, str) and item.startswith("type=bind,")
            and "target=/workspace" in item
        ]
        if len(mounts) != 1 or not mounts[0].endswith(",readonly"):
            reject("批量 docker argv 缺少唯一只读 workspace mount")
        if len(args) < 3 or args[-3:] != ["sh", "-c", expected_command]:
            reject("批量 docker argv 没有直接执行冻结的进程循环")
    lease = command_results[0].get("docker_resource_lease")
    if not isinstance(lease, dict) or lease.get("resource") != "docker" or lease.get("released") is not True:
        reject("批量 Docker 资源租约没有闭合")
    if not docker_isolation_complete(command_results[0]):
        reject("批量 Docker 隔离位不完整")

    try:
        parsed = parse_go_test_json_batch(
            raw_stdout,
            repeat,
            boundary_nonce=str(boundary_nonce or ""),
        )
    except FactoryError as exc:
        reject(str(exc))
        parsed = None
    if parsed is not None:
        if parsed["iteration_passed"] != [expected_passed] * repeat:
            reject("原始 go test JSON 的逐轮结果与预期不符")
        if attempts[0].get("batch_event_count") != parsed["event_count"]:
            reject("batch_event_count 与原始 JSON 不一致")
        if attempts[0].get("batch_boundary_count") != parsed["boundary_count"]:
            reject("batch_boundary_count 与原始边界不一致")
        if attempts[0].get("batch_iteration_event_counts") != parsed["iteration_event_counts"]:
            reject("batch_iteration_event_counts 与原始 JSON 不一致")
        if attempts[0].get("batch_top_level_tests") != parsed["top_level_tests"]:
            reject("batch_top_level_tests 与原始 JSON 不一致")
        for index, (attempt, result) in enumerate(zip(attempts, command_results)):
            passed = parsed["iteration_passed"][index]
            if (
                attempt.get("passed") is not passed
                or attempt.get("commands_passed") is not passed
                or result.get("returncode") != parsed["iteration_returncodes"][index]
                or result.get("stdout") != parsed["iteration_output"][index]
                or result.get("batch_iteration_event_count") != parsed["iteration_event_counts"][index]
                or result.get("batch_iteration_raw_sha256") != parsed["iteration_raw_sha256"][index]
                or result.get("output_source") != "go-test-process-json-events"
            ):
                reject(f"第 {index + 1} 轮展开结果与原始 JSON 不一致")
        expected_batch_returncode = 0 if all(parsed["iteration_passed"]) else 1
        if command_results[0].get("batch_returncode") != expected_batch_returncode:
            reject("批量进程返回码与原始 JSON 不一致")
        execution_sha256 = hashlib.sha256(
            json.dumps(
                {
                    "command": expected_command,
                    "returncode": expected_batch_returncode,
                    "stdout": raw_stdout,
                    "stderr": str(command_results[0].get("stderr") or ""),
                },
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
        ).hexdigest()
        if any(attempt.get("batch_execution_sha256") != execution_sha256 for attempt in attempts):
            reject("batch_execution_sha256 无法由原始进程结果重算")

    return {
        "valid": not errors,
        "errors": errors,
        "reparsed_iteration_count": repeat if parsed is not None else 0,
        "raw_stdout_sha256": raw_sha256 if raw_stdout else None,
        "top_level_tests": parsed["top_level_tests"] if parsed is not None else [],
        "package_terminal_action": (
            parsed["package_terminal_action"] if parsed is not None else None
        ),
    }


def run_fresh_suite(
    source: Path,
    scratch_root: Path,
    suite_name: str,
    commands: Iterable[str],
    repeat: int,
    runner: dict[str, Any],
    *,
    allow_host_exec: bool,
    protected_test_contract: dict[str, Any] | None = None,
    protected_test_mode: str | None = None,
) -> list[dict[str, Any]]:
    """Run each suite in a disposable copy, optionally injecting protected C tests."""
    commands = tuple(commands)
    if repeat > 1:
        if len(commands) != 1:
            raise FactoryError("20 次目标复现必须由一条直接 go test 命令批量执行")
        source_hash = tree_hash(source)
        scratch_root.mkdir(parents=True, exist_ok=True)
        secure_disposable_scratch_root(scratch_root)
        target = scratch_root / f"{suite_name}-batch-{hashlib.sha1(os.urandom(8)).hexdigest()[:8]}"
        try:
            shutil.copytree(source, target, ignore=shutil.ignore_patterns(".git"))
            injection: dict[str, Any] | None = None
            if protected_test_contract is not None:
                if protected_test_mode not in {"inject", "already_present"}:
                    raise FactoryError("受保护 C 测试束必须声明 inject 或 already_present 模式")
                paths = protected_test_contract.get("public_test_paths")
                if not isinstance(paths, list):
                    raise FactoryError("受保护 C 测试束缺少规范路径清单")
                if paths:
                    injection = (
                        inject_protected_test_patch(target, protected_test_contract)
                        if protected_test_mode == "inject"
                        else verify_protected_tests_present(target, protected_test_contract)
                    )
                else:
                    injection = {
                        "injected": False,
                        "mode": protected_test_mode,
                        "public_test_bundle_sha256": protected_test_contract.get("bundle_sha256"),
                        "public_test_patch_sha256": None,
                        "public_test_paths": [],
                        "injected_path_set_exact": True,
                        "injected_fix_blobs_exact": True,
                    }
            elif protected_test_mode is not None:
                raise FactoryError("未提供 C 测试束时禁止声明注入模式")
            if runner.get("type") == "docker":
                make_disposable_runner_tree_readable(target)
            before_hash = tree_hash(target)
            boundary_nonce = secrets.token_hex(32)
            batch_command = batched_go_test_command(
                commands[0],
                repeat,
                boundary_nonce=boundary_nonce,
            )
            batch_results = run_suite(
                [batch_command], target, runner, allow_host_exec=allow_host_exec
            )
            if len(batch_results) != 1:
                raise FactoryError("批量 go test 必须形成唯一进程结果")
            batch_result = batch_results[0]
            if batch_result.get("timed_out"):
                raise FactoryError("批量 go test 超时，无法证明 20 次结果")
            parsed = parse_go_test_json_batch(
                str(batch_result.get("stdout") or ""),
                repeat,
                boundary_nonce=boundary_nonce,
            )
            expected_batch_returncode = 0 if all(parsed["iteration_passed"]) else 1
            actual_batch_returncode = batch_result.get("returncode")
            if actual_batch_returncode != expected_batch_returncode:
                raise FactoryError("go test 批次返回码与逐轮 JSON 终态矛盾")
            after_hash = tree_hash(target)
            source_unchanged = tree_hash(source) == source_hash and before_hash == after_hash
            isolation_enforced = docker_isolation_complete(batch_result)
            raw_stdout = str(batch_result.get("stdout") or "")
            batch_sha256 = hashlib.sha256(
                json.dumps(
                    {
                        "command": batch_command,
                        "returncode": actual_batch_returncode,
                        "stdout": raw_stdout,
                        "stderr": str(batch_result.get("stderr") or ""),
                    },
                    ensure_ascii=False,
                    sort_keys=True,
                    separators=(",", ":"),
                ).encode("utf-8")
            ).hexdigest()
            attempts: list[dict[str, Any]] = []
            for index, passed in enumerate(parsed["iteration_passed"]):
                command_result = {
                    **batch_result,
                    "returncode": parsed["iteration_returncodes"][index],
                    "stdout": parsed["iteration_output"][index],
                    "batch_returncode": actual_batch_returncode,
                    "batch_raw_stdout_sha256": hashlib.sha256(raw_stdout.encode("utf-8")).hexdigest(),
                    "batch_raw_stdout": raw_stdout if index == 0 else None,
                    "batch_boundary_nonce": boundary_nonce,
                    "batch_command": batch_command,
                    "batch_repeat": repeat,
                    "batch_iteration": index + 1,
                    "batch_iteration_event_count": parsed["iteration_event_counts"][index],
                    "batch_iteration_raw_sha256": parsed["iteration_raw_sha256"][index],
                    "output_source": "go-test-process-json-events",
                }
                attempts.append({
                    "iteration": index + 1,
                    "passed": passed,
                    "commands_passed": passed,
                    "source_unchanged": source_unchanged,
                    "docker_isolation_enforced": isolation_enforced,
                    "source_hash": source_hash,
                    "before_hash": before_hash,
                    "after_hash": after_hash,
                    "protected_tests_injected": bool(injection and injection["injected"]),
                    "protected_test_mode": injection.get("mode") if injection else None,
                    "protected_test_patch_sha256": injection.get("public_test_patch_sha256") if injection else None,
                    "public_test_bundle_sha256": injection.get("public_test_bundle_sha256") if injection else None,
                    "injected_public_test_paths": injection.get("public_test_paths") if injection else [],
                    "injected_path_set_exact": bool(injection and injection.get("injected_path_set_exact") is True),
                    "injected_fix_blobs_exact": bool(injection and injection.get("injected_fix_blobs_exact") is True),
                    "execution_mode": "go-test-process-loop-json-batch",
                    "batch_invocation_count": 1,
                    "batch_process_count": repeat,
                    "batch_execution_sha256": batch_sha256,
                    "batch_event_count": parsed["event_count"],
                    "batch_boundary_count": parsed["boundary_count"],
                    "batch_iteration_event_counts": parsed["iteration_event_counts"],
                    "batch_top_level_tests": parsed["top_level_tests"],
                    "commands": [command_result],
                })
            return attempts
        finally:
            safe_remove_tree(target, scratch_root)

    source_hash = tree_hash(source)
    scratch_root.mkdir(parents=True, exist_ok=True)
    secure_disposable_scratch_root(scratch_root)
    attempts: list[dict[str, Any]] = []
    for index in range(repeat):
        target = scratch_root / f"{suite_name}-{index + 1:03d}-{hashlib.sha1(os.urandom(8)).hexdigest()[:8]}"
        try:
            shutil.copytree(source, target, ignore=shutil.ignore_patterns(".git"))
            injection: dict[str, Any] | None = None
            if protected_test_contract is not None:
                if protected_test_mode not in {"inject", "already_present"}:
                    raise FactoryError("受保护 C 测试束必须声明 inject 或 already_present 模式")
                paths = protected_test_contract.get("public_test_paths")
                if not isinstance(paths, list):
                    raise FactoryError("受保护 C 测试束缺少规范路径清单")
                if paths:
                    injection = (
                        inject_protected_test_patch(target, protected_test_contract)
                        if protected_test_mode == "inject"
                        else verify_protected_tests_present(target, protected_test_contract)
                    )
                else:
                    if (
                        protected_test_contract.get("patch_path") is not None
                        or protected_test_contract.get("public_test_patch_sha256") is not None
                        or protected_test_contract.get("expected_fix_blob_sha256") != {}
                        or protected_test_contract.get("expected_base_blob_sha256") != {}
                    ):
                        raise FactoryError("空 C 测试束意外包含补丁或 blob 证明")
                    injection = {
                        "injected": False,
                        "mode": protected_test_mode,
                        "public_test_bundle_sha256": protected_test_contract.get("bundle_sha256"),
                        "public_test_patch_sha256": None,
                        "public_test_paths": [],
                        "injected_path_set_exact": True,
                        "injected_fix_blobs_exact": True,
                    }
            elif protected_test_mode is not None:
                raise FactoryError("未提供 C 测试束时禁止声明注入模式")
            if runner.get("type") == "docker":
                make_disposable_runner_tree_readable(target)
            before_hash = tree_hash(target)
            results = run_suite(commands, target, runner, allow_host_exec=allow_host_exec)
            after_hash = tree_hash(target)
            commands_passed = bool(results) and all(item["returncode"] == 0 for item in results)
            isolation_enforced = bool(results) and all(docker_isolation_complete(item) for item in results)
            source_unchanged = tree_hash(source) == source_hash and before_hash == after_hash
            attempts.append({
                "iteration": index + 1,
                "passed": commands_passed,
                "commands_passed": commands_passed,
                "source_unchanged": source_unchanged,
                "docker_isolation_enforced": isolation_enforced,
                "source_hash": source_hash,
                "before_hash": before_hash,
                "after_hash": after_hash,
                "protected_tests_injected": bool(injection and injection["injected"]),
                "protected_test_mode": injection.get("mode") if injection else None,
                "protected_test_patch_sha256": (
                    injection.get("public_test_patch_sha256") if injection else None
                ),
                "public_test_bundle_sha256": (
                    injection.get("public_test_bundle_sha256") if injection else None
                ),
                "injected_public_test_paths": (
                    injection.get("public_test_paths") if injection else []
                ),
                "injected_path_set_exact": bool(
                    injection and injection.get("injected_path_set_exact") is True
                ),
                "injected_fix_blobs_exact": bool(
                    injection and injection.get("injected_fix_blobs_exact") is True
                ),
                "commands": results,
            })
        finally:
            safe_remove_tree(target, scratch_root)
    return attempts


def sample_state_root(path: Path) -> Path:
    """Return the sample state root for one of its frozen or disposable inputs."""
    resolved = path.resolve()
    for parent in (resolved, *resolved.parents):
        if parent.parent == (STATE / "samples").resolve():
            return parent
    raise FactoryError("路径不属于受控样本状态目录")


def inject_protected_test_patch(
    workspace: Path, test_contract: dict[str, Any],
) -> dict[str, Any]:
    """Apply one fully bound C-test bundle to a disposable exact-D tree."""
    bundle = validated_protected_test_bundle(test_contract)
    paths = bundle["public_test_paths"]
    expected_base = bundle["expected_base_blob_sha256"]
    expected_fix = bundle["expected_fix_blob_sha256"]
    patch = test_contract.get("patch_path")
    if not isinstance(patch, Path):
        raise FactoryError("受保护 C 测试束缺少控制器补丁路径")
    protected_state = sample_state_root(patch)
    if (
        not patch.is_file()
        or patch.is_symlink()
        or is_link_or_reparse(patch)
        or patch.parent.resolve() != (protected_state / "protected").resolve()
        or sha256_file(patch) != bundle.get("public_test_patch_sha256")
    ):
        raise FactoryError("C 测试补丁不是 prepare 冻结的控制器保护文件")
    before_manifest = tree_file_manifest(workspace)
    for relative in paths:
        actual = before_manifest.get(relative)
        expected = expected_base[relative]
        if expected is None:
            if actual is not None:
                raise FactoryError(f"C 新增测试在注入前已存在: {relative}")
        elif actual != f"file:{expected}":
            raise FactoryError(f"C 修改测试的注入基线不等于 D blob: {relative}")
    initialized = run_process(["git", "init", "--quiet"], cwd=workspace, timeout=60)
    if initialized["returncode"] != 0:
        raise FactoryError(f"无法初始化临时验证仓库: {initialized['stderr']}")
    # Establish the local repository boundary before asking Git to enumerate the
    # patch. Otherwise a scratch directory nested below another repository can
    # silently filter paths relative to that unrelated parent worktree.
    stats = run_process(
        ["git", "apply", "--numstat", "-z", "--binary", str(patch.resolve())],
        cwd=workspace,
        timeout=60,
    )
    if stats["returncode"] != 0 or stats.get("timed_out"):
        raise FactoryError(f"无法读取受保护测试补丁路径: {stats['stderr']}")
    patch_paths: list[str] = []
    for record in stats["stdout"].split("\0"):
        if not record:
            continue
        fields = record.split("\t", 2)
        relative = fields[2] if len(fields) == 3 else ""
        parts = relative.split("/")
        if (
            not relative
            or relative != relative.replace("\\", "/")
            or relative.startswith("/")
            or any(part in {"", ".", ".."} for part in parts)
            or not relative.endswith("_test.go")
            or relative in patch_paths
        ):
            raise FactoryError("受保护测试补丁包含不安全、重复或非 Go 测试路径")
        patch_paths.append(relative)
    if not patch_paths:
        raise FactoryError("受保护测试补丁没有修改 Go 测试文件")
    if sorted(patch_paths) != paths:
        raise FactoryError("受保护测试补丁路径集合不等于 C 的完整 Go 测试差异")
    run_process(["git", "config", "user.name", "Verification"], cwd=workspace, timeout=30)
    run_process(["git", "config", "user.email", "verification@example.invalid"], cwd=workspace, timeout=30)
    # Windows worktrees may contain CRLF even though the canonical Git blobs and
    # the protected patch use LF.  Normalize only in the temporary index first.
    run_process(["git", "config", "core.autocrlf", "true"], cwd=workspace, timeout=30)
    run_process(["git", "config", "core.safecrlf", "false"], cwd=workspace, timeout=30)
    run_process(["git", "config", "core.eol", "lf"], cwd=workspace, timeout=30)
    staged = run_process(["git", "add", "-A"], cwd=workspace, timeout=120)
    committed = run_process(["git", "commit", "--quiet", "-m", "base"], cwd=workspace, timeout=120)
    if staged["returncode"] != 0 or committed["returncode"] != 0:
        raise FactoryError("无法冻结临时验证输入")
    run_process(["git", "config", "core.autocrlf", "false"], cwd=workspace, timeout=30)

    # Restore only patch-touched tracked files from their canonical base blobs.
    # This avoids line-ending churn in unrelated source while making the patch
    # application and the final C-blob comparison deterministic on every host.
    for relative in patch_paths:
        tracked = run_process(
            ["git", "ls-files", "--error-unmatch", "--", relative],
            cwd=workspace,
            timeout=30,
        )
        if tracked["returncode"] != 0:
            continue
        blob = subprocess.run(
            ["git", "show", f"HEAD:{relative}"],
            cwd=str(workspace),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=60,
            check=False,
        )
        if blob.returncode != 0:
            raise FactoryError(
                "无法恢复受保护测试的 canonical base blob: "
                + blob.stderr.decode("utf-8", "replace")
            )
        target = workspace / relative
        if not inside(target, workspace) or is_link_or_reparse(target):
            raise FactoryError(f"受保护测试目标越界或为链接: {relative}")
        target.write_bytes(blob.stdout)
    applied = run_process(["git", "apply", "--binary", str(patch.resolve())], cwd=workspace, timeout=120)
    if applied["returncode"] != 0 or applied.get("timed_out"):
        raise FactoryError(f"无法向临时验证副本注入受保护测试: {applied['stderr']}")
    safe_remove_tree(workspace / ".git", workspace)
    if (workspace / ".git").exists() or (workspace / ".git").is_symlink():
        raise FactoryError("受保护测试注入后残留 Git 元数据")
    after_manifest = tree_file_manifest(workspace)
    before_files = {path: value for path, value in before_manifest.items() if value != "dir"}
    after_files = {path: value for path, value in after_manifest.items() if value != "dir"}
    changed_paths = sorted(
        path
        for path in set(before_files) | set(after_files)
        if before_files.get(path) != after_files.get(path)
    )
    if changed_paths != paths:
        raise FactoryError("C 测试补丁注入后的实际变更路径不精确")
    for relative in paths:
        if after_manifest.get(relative) != f"file:{expected_fix[relative]}":
            raise FactoryError(f"注入后的测试文件不等于 fix commit C blob: {relative}")
    return {
        "injected": True,
        "mode": "inject",
        "public_test_bundle_sha256": test_contract["bundle_sha256"],
        "public_test_patch_sha256": bundle["public_test_patch_sha256"],
        "public_test_paths": paths,
        "injected_path_set_exact": True,
        "injected_fix_blobs_exact": True,
    }


def validated_protected_test_bundle(test_contract: dict[str, Any]) -> dict[str, Any]:
    """Validate the serializable portion of a protected C-test contract."""
    bundle_keys = {
        "schema_version", "base_commit", "fix_commit", "public_test_paths",
        "source_base_blob_sha256", "expected_base_blob_sha256",
        "expected_fix_blob_sha256",
        "public_test_patch_sha256", "test_provenance_sha256",
        "withheld_test_contract_sha256",
    }
    if not isinstance(test_contract, dict) or not bundle_keys.issubset(test_contract):
        raise FactoryError("受保护 C 测试束字段不完整")
    bundle = {key: test_contract[key] for key in bundle_keys}
    if (
        test_contract.get("bundle_sha256") != manifest_fingerprint(bundle)
        or bundle.get("schema_version") != 1
    ):
        raise FactoryError("受保护 C 测试束指纹无效")
    paths = bundle.get("public_test_paths")
    source_base = bundle.get("source_base_blob_sha256")
    expected_base = bundle.get("expected_base_blob_sha256")
    expected_fix = bundle.get("expected_fix_blob_sha256")
    if (
        not isinstance(paths, list)
        or paths != sorted(paths)
        or len(paths) != len(set(paths))
        or not paths
        or not isinstance(source_base, dict)
        or not isinstance(expected_base, dict)
        or not isinstance(expected_fix, dict)
        or set(source_base) != set(paths)
        or set(expected_base) != set(paths)
        or set(expected_fix) != set(paths)
        or any(
            not (
                value is None
                or isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value)
            )
            for value in (*source_base.values(), *expected_base.values())
        )
        or any(
            not isinstance(value, str) or re.fullmatch(r"[0-9a-f]{64}", value) is None
            for value in expected_fix.values()
        )
        or any((source_base[path] is None) != (expected_base[path] is None) for path in paths)
    ):
        raise FactoryError("受保护 C 测试束的路径或 blob 清单无效")
    return bundle


def verify_protected_tests_present(
    workspace: Path, test_contract: dict[str, Any],
) -> dict[str, Any]:
    """Prove a disposable oracle copy already contains the exact C test blobs."""
    bundle = validated_protected_test_bundle(test_contract)
    manifest = tree_file_manifest(workspace)
    for relative, expected in bundle["expected_fix_blob_sha256"].items():
        if manifest.get(relative) != f"file:{expected}":
            raise FactoryError(f"oracle 中测试文件不等于 fix commit C blob: {relative}")
    return {
        "injected": False,
        "mode": "already_present",
        "public_test_bundle_sha256": test_contract["bundle_sha256"],
        "public_test_patch_sha256": bundle["public_test_patch_sha256"],
        "public_test_paths": bundle["public_test_paths"],
        "injected_path_set_exact": True,
        "injected_fix_blobs_exact": True,
    }


def calibrate(data: dict[str, Any], allow_host_exec: bool) -> dict[str, Any]:
    require_valid(data)
    require_frozen_prepared_manifest(data)
    root = sample_state(data)
    if not (root / "prepared.json").exists():
        raise FactoryError("请先运行 prepare")
    prepared_record = load_json(root / "prepared.json")
    baseline_input_hash = tree_hash(root / "baseline")
    oracle_input_hash = tree_hash(root / "oracle")
    if (
        baseline_input_hash != prepared_record.get("baseline_hash")
        or oracle_input_hash != prepared_record.get("oracle_hash")
    ):
        raise FactoryError("校准前冻结 baseline/oracle 已发生漂移")
    test_contract = protected_public_test_contract(data)
    repeat = int(data["reproduction"]["repeat"])
    reproduction = data["reproduction"]
    commands = reproduction["verify_cmds"]
    runner = data["runner"]
    evidence: dict[str, Any] = {
        "schema_version": 2,
        "sample_id": data["sample_id"],
        "started_at": utc_now(),
        "preparation_sha256": preparation_fingerprint(data),
        "repeat_required": repeat,
        "baseline_input_hash": baseline_input_hash,
        "oracle_input_hash": oracle_input_hash,
        "public_test_bundle_sha256": test_contract["bundle_sha256"],
        "public_test_patch_sha256": test_contract["public_test_patch_sha256"],
        "public_test_paths": test_contract["public_test_paths"],
        "before": [],
        "after": [],
    }
    scratch_parent = TEMP_ROOT / validated_id(data["sample_id"], "sample_id")
    scratch_root = scratch_parent / "calibration-scratch"
    try:
        evidence["before"] = run_fresh_suite(
            root / "baseline", scratch_root, "base-target", commands, repeat, runner,
            allow_host_exec=allow_host_exec,
            protected_test_contract=test_contract,
            protected_test_mode="inject",
        )
        evidence["after"] = run_fresh_suite(
            root / "oracle", scratch_root, "oracle-target", commands, repeat, runner,
            allow_host_exec=allow_host_exec,
            protected_test_contract=test_contract,
            protected_test_mode="already_present",
        )
        evidence["oracle_unit"] = run_fresh_suite(
            root / "oracle", scratch_root, "oracle-unit", reproduction["unit_test_cmds"], 1, runner,
            allow_host_exec=allow_host_exec,
            protected_test_contract=test_contract,
            protected_test_mode="already_present",
        )
        evidence["oracle_integration"] = run_fresh_suite(
            root / "oracle", scratch_root, "oracle-integration", reproduction["integration_test_cmds"], 1, runner,
            allow_host_exec=allow_host_exec,
            protected_test_contract=test_contract,
            protected_test_mode="already_present",
        )
        regression_commands = reproduction.get("regression_cmds", [])
        evidence["oracle_regression"] = run_fresh_suite(
            root / "oracle", scratch_root, "oracle-regression", regression_commands, 1, runner,
            allow_host_exec=allow_host_exec,
            protected_test_contract=test_contract,
            protected_test_mode="already_present",
        ) if regression_commands else []
        evidence["base_native_regression"] = run_fresh_suite(
            root / "baseline", scratch_root, "base-native-regression", regression_commands, 1, runner,
            allow_host_exec=allow_host_exec,
        ) if regression_commands else []
    finally:
        safe_remove_tree(scratch_root, scratch_parent)
    before_red = all(not item["passed"] for item in evidence["before"])
    after_green = all(item["passed"] for item in evidence["after"])
    unit_green = all(item["passed"] for item in evidence["oracle_unit"])
    integration_green = all(item["passed"] for item in evidence["oracle_integration"])
    regression_green = not evidence["oracle_regression"] or all(item["passed"] for item in evidence["oracle_regression"])
    base_native_regression_green = (
        not evidence["base_native_regression"]
        or all(item["passed"] for item in evidence["base_native_regression"])
    )
    attempts = (
        evidence["before"] + evidence["after"] + evidence["oracle_unit"]
        + evidence["oracle_integration"] + evidence["oracle_regression"]
        + evidence["base_native_regression"]
    )
    frozen_inputs_unchanged = bool(
        tree_hash(root / "baseline") == baseline_input_hash
        and tree_hash(root / "oracle") == oracle_input_hash
    )
    hashes_unchanged = (
        bool(attempts)
        and all(item["source_unchanged"] for item in attempts)
        and frozen_inputs_unchanged
    )
    docker_isolation = bool(attempts) and all(item["docker_isolation_enforced"] for item in attempts)
    c_test_bundle_attempts = (
        evidence["before"] + evidence["after"] + evidence["oracle_unit"]
        + evidence["oracle_integration"] + evidence["oracle_regression"]
    )
    c_test_bundle_exact = bool(c_test_bundle_attempts) and all(
        item.get("public_test_bundle_sha256") == test_contract["bundle_sha256"]
        and item.get("protected_test_patch_sha256") == test_contract["public_test_patch_sha256"]
        and item.get("injected_public_test_paths") == test_contract["public_test_paths"]
        and item.get("injected_path_set_exact") is True
        and item.get("injected_fix_blobs_exact") is True
        and item.get("protected_test_mode")
        == ("inject" if item in evidence["before"] else "already_present")
        for item in c_test_bundle_attempts
    )
    evidence.update({
        "finished_at": utc_now(),
        "before_attempted": len(evidence["before"]),
        "before_failed": sum(not item["passed"] for item in evidence["before"]),
        "after_attempted": len(evidence["after"]),
        "after_passed": sum(item["passed"] for item in evidence["after"]),
        "before_always_red": before_red,
        "after_always_green": after_green,
        "oracle_unit_passed": unit_green,
        "oracle_integration_passed": integration_green,
        "oracle_regression_passed": regression_green,
        "base_native_regression_passed": base_native_regression_green,
        "protected_test_patch_injected_only_in_disposable_before_copies": bool(
            test_contract["public_test_paths"]
        ),
        "calibration_c_test_delta_exact": c_test_bundle_exact,
        "all_source_hashes_unchanged": hashes_unchanged,
        "frozen_inputs_unchanged": frozen_inputs_unchanged,
        "docker_isolation_enforced": docker_isolation,
        "repro_determinism": "deterministic" if before_red and after_green else "flaky",
        "bugfix_eligible": (
            before_red and after_green and unit_green and integration_green and regression_green
            and base_native_regression_green
            and hashes_unchanged and docker_isolation and c_test_bundle_exact
            and len(evidence["before"]) == repeat
            and len(evidence["after"]) == repeat
        ),
    })
    write_json(root / "calibration.json", evidence)
    return evidence


def latest_run(sample_id: str) -> Path:
    parent = RUNS / validated_id(sample_id, "sample_id")
    candidates = sorted((p for p in parent.iterdir() if p.is_dir()), reverse=True) if parent.exists() else []
    if not candidates:
        raise FactoryError(f"找不到 {sample_id} 的运行记录")
    return candidates[0]


def archived_rejected_run_attestation(sample_id: str, run_dir: Path) -> dict[str, Any]:
    """Validate a rejected run against its own immutable execution identity.

    Historical prompt/manifest policy may legitimately differ from today's input.
    Never re-interpret those bytes with the current manifest; bind the launch to
    the hashes frozen in that run and validate the terminal rejection artifacts.
    """
    sample_id = validated_id(sample_id, "sample_id")
    run_path = run_dir / "run.json"
    gate_path = run_dir / "gate.json"
    launch_path = run_dir / "task-agent-launch.json"
    if not all(path.is_file() and not is_link_or_reparse(path) for path in (run_path, gate_path, launch_path)):
        raise FactoryError(f"历史执行缺少 run/gate/launch 证明: {run_dir.name}")
    run = load_json(run_path)
    gate = load_json(gate_path)
    launch = task_agent_launch(sample_id, run_dir.name)
    launch_artifact = load_json(launch_path)
    if (
        "command_template_sha256" not in launch_artifact
        and launch is not None
        and launch.get("command_template_sha256") is None
    ):
        launch_artifact["command_template_sha256"] = None
    prompt_path = run_dir / "agent-prompt.txt"
    checks = gate.get("checks")
    own_manifest = str(run.get("input_manifest_sha256") or "")
    own_preparation = str(run.get("preparation_sha256") or "")
    own_prompt = str(run.get("prompt_sha256") or "")
    own_workspace = str(
        run.get("workspace_manifest_before_sha256") or run.get("before_hash") or ""
    )
    if (
        gate.get("sample_id") != sample_id
        or gate.get("run_id") != run_dir.name
        or gate.get("decision") != "rejected"
        or not isinstance(checks, dict)
        or not checks
        or not all(isinstance(value, bool) for value in checks.values())
        or all(checks.values())
    ):
        raise FactoryError(f"历史执行没有身份绑定的完整 gate=rejected: {run_dir.name}")
    if (
        run.get("sample_id") != sample_id
        or run.get("run_id") != run_dir.name
        or launch is None
        or launch.get("sample_id") != sample_id
        or launch.get("run_id") != run_dir.name
        or launch.get("role") != "task_agent"
        or launch.get("prompt_count") != 1
        or launch.get("exec_count") != 1
        or launch_artifact != launch
        or not re.fullmatch(r"[0-9a-f]{64}", own_manifest)
        or launch.get("manifest_sha256") != own_manifest
        or not re.fullmatch(r"[0-9a-f]{64}", own_preparation)
        or not re.fullmatch(r"[0-9a-f]{64}", own_prompt)
        or launch.get("prompt_sha256") != own_prompt
        or not prompt_path.is_file()
        or is_link_or_reparse(prompt_path)
        or hashlib.sha256(
            prompt_path.read_text(encoding="utf-8").rstrip("\n").encode("utf-8")
        ).hexdigest() != own_prompt
        or not re.fullmatch(r"[0-9a-f]{64}", own_workspace)
        or launch.get("workspace_before_sha256") != own_workspace
    ):
        raise FactoryError(f"历史执行的自身 manifest/prompt/workspace 身份绑定无效: {run_dir.name}")
    indeterminate_abandonment = gate.get("rejection_kind") == "indeterminate_abandonment"
    if indeterminate_abandonment:
        abandonment_path = run_dir / "indeterminate-abandonment.json"
        execute_path = run_dir / "task-agent-execute.json"
        for evidence_path, evidence_label in (
            (abandonment_path, "历史 indeterminate abandonment"),
            (execute_path, "历史 Task execute phase"),
        ):
            require_trusted_regular_file(evidence_path, evidence_label)
            require_no_link_components(evidence_path, run_dir, evidence_label)
        abandonment = load_json(abandonment_path)
        forbidden = (
            run_dir / "task-agent-collect.json",
            run_dir / "verify.json",
            run_dir / "candidate",
        )
        expected_abandonment_bindings = {
            "launch_sha256": sha256_file(launch_path),
            "run_sha256": sha256_file(run_path),
            "execute_phase_sha256": sha256_file(execute_path),
        }
        expected_gate_bindings = {
            "indeterminate_abandonment_sha256": sha256_file(abandonment_path),
            "task_agent_execute_sha256": sha256_file(execute_path),
            "task_agent_launch_sha256": sha256_file(launch_path),
        }
        if (
            run.get("status") != "indeterminate"
            or launch.get("status") != "indeterminate"
            or task_agent_output_attestation(sample_id, run_dir.name) is not None
            or not phase_artifact_valid(
                run_dir / "task-agent-prepare.json", "pipeline", "task-agent-prepare",
                status="completed",
            )
            or not phase_artifact_valid(
                execute_path, "pipeline", "task-agent-execute", status="failed"
            )
            or abandonment.get("decision") != "abandon"
            or abandonment.get("rejection_kind") != "indeterminate_abandonment"
            or abandonment.get("semantic_review_performed") is not False
            or abandonment.get("automatic_retry_performed") is not False
            or abandonment.get("raw_output_proof") is not None
            or any(
                abandonment.get(key) != value
                for key, value in expected_abandonment_bindings.items()
            )
            or gate.get("technical_failure_reason_codes")
            != [abandonment.get("reason", {}).get("code")]
            or gate.get("artifact_bindings") != expected_gate_bindings
            or any(_path_lexists(path) for path in forbidden)
        ):
            raise FactoryError(f"历史不确定废弃证明不完整: {run_dir.name}")
        return {
            "sample_id": sample_id,
            "run_id": run_dir.name,
            "rejection_kind": "indeterminate_abandonment",
            "gate_sha256": sha256_file(gate_path),
            "launch_fingerprint": manifest_fingerprint(launch),
            "input_manifest_sha256": own_manifest,
            "preparation_sha256": own_preparation,
            "workspace_before_sha256": own_workspace,
            "prompt_sha256": own_prompt,
            "indeterminate_abandonment_sha256": sha256_file(abandonment_path),
        }

    output_attestation = verify_task_agent_output_attestation(
        {"sample_id": sample_id}, run_dir
    )
    technical_failure = gate.get("rejection_kind") == "technical_failure"
    required_phases = (
        (
            ("task-agent-prepare.json", "task-agent-prepare", "completed"),
            ("task-agent-execute.json", "task-agent-execute", "failed"),
            ("trajectory-audit.json", "trajectory-audit", "completed"),
            ("submission-audit.json", "submission-audit", "completed"),
            ("technical-failure-rejection.json", "technical-failure-rejection", "completed"),
        )
        if technical_failure
        else (
            ("task-agent-prepare.json", "task-agent-prepare", "completed"),
            ("task-agent-execute.json", "task-agent-execute", "completed"),
            ("task-agent-collect.json", "task-agent-collect", "completed"),
            ("trajectory-audit.json", "trajectory-audit", "completed"),
            ("controller-review-validation.json", "controller-review-validate", "completed"),
            ("submission-audit.json", "submission-audit", "completed"),
        )
    )
    if any(
        not phase_artifact_valid(run_dir / filename, "pipeline", stage, status=status)
        for filename, stage, status in required_phases
    ):
        raise FactoryError(f"历史执行没有走完拒收阶段: {run_dir.name}")
    if technical_failure:
        rejection_path = run_dir / "technical-failure-rejection.json"
        rejection = load_json(rejection_path)
        execution = run.get("agent_execution") if isinstance(run.get("agent_execution"), dict) else {}
        validate_sealed_technical_failure_session(
            run_dir,
            run,
            expected_prompt_sha256=own_prompt,
        )
        expected_raw = {
            key: {
                "sha256": output_attestation[f"{key}_sha256"],
                "bytes": output_attestation[f"{key}_bytes"],
            }
            for key in ("trajectory", "stderr", "final")
        }
        expected_gate_bindings = {
            "technical_failure_rejection_sha256": sha256_file(rejection_path),
            "trajectory_audit_sha256": sha256_file(run_dir / "trajectory-audit.json"),
            "submission_audit_sha256": sha256_file(run_dir / "submission-audit.json"),
            "task_agent_execute_sha256": sha256_file(run_dir / "task-agent-execute.json"),
            "task_agent_launch_sha256": sha256_file(launch_path),
        }
        expected_rejection_bindings = {
            "run_sha256": sha256_file(run_path),
            "launch_sha256": sha256_file(launch_path),
            "execute_phase_sha256": sha256_file(run_dir / "task-agent-execute.json"),
            "trajectory_audit_sha256": sha256_file(run_dir / "trajectory-audit.json"),
            "submission_audit_sha256": sha256_file(run_dir / "submission-audit.json"),
        }
        if (
            run.get("status") != "technical-failure"
            or execution.get("status") != "failed"
            or launch.get("status") != "failed"
            or not launch.get("started_at")
            or rejection.get("decision") != "reject"
            or rejection.get("rejection_kind") != "technical_failure"
            or rejection.get("decision_owner") != "controller"
            or rejection.get("decision_mode") != "script-derived-final-rejection"
            or rejection.get("semantic_review_performed") is not False
            or rejection.get("automatic_retry_performed") is not False
            or rejection.get("collect_performed") is not False
            or rejection.get("verify_performed") is not False
            or rejection.get("reasons") != execution.get("failure_reasons")
            or rejection.get("reason_codes") != [
                item.get("code") for item in execution.get("failure_reasons", [])
                if isinstance(item, dict)
            ]
            or rejection.get("raw_output_proof") != expected_raw
            or rejection.get("output_attestation_sha256") != manifest_fingerprint({
                key: value for key, value in output_attestation.items() if key != "committed_at"
            })
            or rejection.get("artifact_bindings") != expected_rejection_bindings
            or gate.get("artifact_bindings") != expected_gate_bindings
            or gate.get("technical_failure_reason_codes") != rejection.get("reason_codes")
            or load_json(run_dir / "trajectory-audit.json").get("hard_pass") is not False
            or load_json(run_dir / "submission-audit.json").get("hard_pass") is not False
            or any(
                _path_lexists(run_dir / name)
                for name in TECHNICAL_FAILURE_FORBIDDEN_ARTIFACTS
            )
        ):
            raise FactoryError(f"历史技术失败拒收证明不完整: {run_dir.name}")
    else:
        verify_path = run_dir / "verify.json"
        verify = load_json(verify_path) if verify_path.is_file() else {}
        if (
            run.get("status") != "completed"
            or launch.get("status") != "completed"
            or verify.get("schema_version") != 2
            or verify.get("sample_id", sample_id) != sample_id
        ):
            raise FactoryError(f"历史语义拒收没有完成执行与验证: {run_dir.name}")
    return {
        "sample_id": sample_id,
        "run_id": run_dir.name,
        "rejection_kind": "technical_failure" if technical_failure else "semantic",
        "gate_sha256": sha256_file(gate_path),
        "launch_fingerprint": manifest_fingerprint(launch),
        "input_manifest_sha256": own_manifest,
        "preparation_sha256": own_preparation,
        "workspace_before_sha256": own_workspace,
        "prompt_sha256": own_prompt,
    }


def archived_rerun_authorization_attestation(
    sample_id: str,
    previous: dict[str, Any],
    current_run_dir: Path,
    current_run: dict[str, Any],
    current_launch: dict[str, Any],
) -> dict[str, Any]:
    """Validate one already-issued rerun authorization without recomputing it."""
    path = current_run_dir / "rejected-rerun-authorization.json"
    if not path.is_file() or is_link_or_reparse(path):
        raise FactoryError(f"重跑缺少逐跳授权: {current_run_dir.name}")
    authorization = load_json(path)
    technical = previous["rejection_kind"] == "technical_failure"
    indeterminate = previous["rejection_kind"] == "indeterminate_abandonment"
    workspace_opacity = (
        current_run.get("workspace_opacity")
        if isinstance(current_run.get("workspace_opacity"), dict)
        else {}
    )
    expected_keys = {
        "schema_version", "sample_id", "previous_run_id", "previous_gate_sha256",
        "previous_launch_sha256", "input_manifest_sha256", "preparation_sha256",
        "baseline_tree_sha256", "prompt_sha256", "new_run_id", "authorized_at", "mode",
    }
    if technical:
        expected_keys |= {
            "previous_rejection_kind", "previous_technical_failure_rejection_sha256"
        }
    elif indeterminate:
        expected_keys |= {
            "previous_rejection_kind", "previous_indeterminate_abandonment_sha256"
        }
    if (
        set(authorization) != expected_keys
        or authorization.get("schema_version") != 1
        or authorization.get("sample_id") != validated_id(sample_id, "sample_id")
        or authorization.get("previous_run_id") != previous["run_id"]
        or authorization.get("previous_gate_sha256") != previous["gate_sha256"]
        or authorization.get("previous_launch_sha256") != previous["launch_fingerprint"]
        or authorization.get("new_run_id") != current_run_dir.name
        or authorization.get("mode") != "controller_explicit_fresh_run_after_rejected_gate"
        or not authorization.get("authorized_at")
        or authorization.get("input_manifest_sha256") != current_run.get("input_manifest_sha256")
        or authorization.get("input_manifest_sha256") != current_launch.get("manifest_sha256")
        or authorization.get("preparation_sha256") != current_run.get("preparation_sha256")
        or authorization.get("prompt_sha256") != previous.get("prompt_sha256")
        or authorization.get("prompt_sha256") != current_run.get("prompt_sha256")
        or authorization.get("prompt_sha256") != current_launch.get("prompt_sha256")
        # The authorization binds the complete frozen D tree.  The launch binds
        # the CLI-visible exact-D tree.  Keep validating both sides through the
        # run's immutable opacity attestation so legacy rejected runs remain
        # auditable without rewriting their artifacts.
        or authorization.get("baseline_tree_sha256")
        != workspace_opacity.get("base_manifest_sha256")
        or current_launch.get("workspace_before_sha256")
        != workspace_opacity.get("workspace_manifest_sha256")
        or (technical and authorization.get("previous_rejection_kind") != "technical_failure")
        or (
            indeterminate
            and authorization.get("previous_rejection_kind") != "indeterminate_abandonment"
        )
        or (
            technical
            and authorization.get("previous_technical_failure_rejection_sha256")
            != sha256_file(
                current_run_dir.parent / previous["run_id"] / "technical-failure-rejection.json"
            )
        )
        or (
            indeterminate
            and authorization.get("previous_indeterminate_abandonment_sha256")
            != previous.get("indeterminate_abandonment_sha256")
        )
    ):
        raise FactoryError(f"重跑授权没有逐跳绑定前一 rejected run: {current_run_dir.name}")
    return authorization


def sample_trajectory_history_attestation(
    data: dict[str, Any],
    run_dir: Path,
    current_thread_ids: set[str],
) -> dict[str, Any]:
    """Prove every earlier claimed execution is a fully rejected one-shot run.

    A rejected run consumes one invocation but does not consume the sample forever.
    This proof therefore scopes one-shot accounting to each immutable run while
    rejecting ungated history, parallel/future runs, and reused Codex threads.  A
    pre-Codex technical failure may have an empty protected trajectory.  A run
    sealed as indeterminate because its raw outputs could not be attested may
    have no protected trajectory at all.  Both remain in the execution chain and
    must be the run named by the next authorization; unattested raw files are
    never promoted into trajectory evidence.
    """
    expected_parent = RUNS / validated_id(data["sample_id"], "sample_id")
    if (
        run_dir.parent.resolve() != expected_parent.resolve()
        or is_link_or_reparse(run_dir)
        or latest_run(data["sample_id"]).resolve() != run_dir.resolve()
    ):
        raise FactoryError("轨迹历史审计只能针对该样本最新且受控的 run")
    require_no_link_components(run_dir, RUNS.parent, "trajectory history run")
    if len(current_thread_ids) != 1 or not next(iter(current_thread_ids), "").strip():
        raise FactoryError("当前 run 缺少唯一且非空的 thread_id")

    directory_runs: dict[str, Path] = {}
    trajectory_file_run_ids: set[str] = set()
    for child in expected_parent.iterdir():
        if not child.is_dir():
            continue
        validated_id(child.name, "run_id")
        if is_link_or_reparse(child):
            raise FactoryError(f"轨迹历史包含链接或重解析点: {child.name}")
        require_no_link_components(child, RUNS.parent, "trajectory history entry")
        directory_runs[child.name] = child
        trajectory = child / "trajectory.jsonl"
        # Path.exists() follows links and reports a broken symlink as absent.
        # Use lexists so an unattested indeterminate run cannot hide a link at
        # the reserved trajectory path behind the missing-file exception.
        if not os.path.lexists(trajectory):
            continue
        if not trajectory.is_file() or is_link_or_reparse(trajectory):
            raise FactoryError(f"轨迹历史包含链接或重解析点: {child.name}")
        trajectory_file_run_ids.add(child.name)

    connection = queue_connection()
    try:
        launch_rows = [
            dict(row) for row in connection.execute(
                "SELECT * FROM task_agent_launches WHERE sample_id = ? ORDER BY run_id",
                (validated_id(data["sample_id"], "sample_id"),),
            ).fetchall()
        ]
    finally:
        connection.close()
    launches = {str(row["run_id"]): row for row in launch_rows}
    execution_run_ids = set(launches) | trajectory_file_run_ids
    if run_dir.name not in execution_run_ids:
        raise FactoryError("当前 run 缺少已 claim 的执行或轨迹证明")
    if trajectory_file_run_ids - set(launches):
        raise FactoryError("轨迹历史含没有一次性调用账本的旁路轨迹")
    if set(launches) - set(directory_runs):
        raise FactoryError("一次性调用账本指向不存在的旁路 run")
    execution_runs = [directory_runs[run_id] for run_id in sorted(execution_run_ids)]
    if not execution_runs or execution_runs[-1].resolve() != run_dir.resolve():
        raise FactoryError("当前 run 不是样本执行历史中的最新 run")
    if any(path.name >= run_dir.name for path in execution_runs if path.resolve() != run_dir.resolve()):
        raise FactoryError("执行历史包含当前 run 之后或并列的旁路 run")
    current_trajectory = run_dir / "trajectory.jsonl"
    if not current_trajectory.is_file() or current_trajectory.stat().st_size <= 0:
        raise FactoryError("当前高质量 run 必须保留非空轨迹")

    seen_thread_ids = set(current_thread_ids)
    protected_trajectory_run_ids = {run_dir.name}
    prior_evidence: list[dict[str, Any]] = []
    archived_by_run_id: dict[str, dict[str, Any]] = {}
    for previous_run_dir in execution_runs[:-1]:
        # Bind historical executions to their own frozen manifest/prompt identity;
        # current policy and cross-platform tree-hash changes must not rewrite them.
        archived_evidence = archived_rejected_run_attestation(
            data["sample_id"], previous_run_dir
        )
        archived_by_run_id[previous_run_dir.name] = archived_evidence
        gate = load_json(previous_run_dir / "gate.json")
        launch_path = previous_run_dir / "task-agent-launch.json"
        launch = launches.get(previous_run_dir.name)
        launch_artifact = load_json(launch_path) if launch_path.is_file() else {}
        # Runs claimed before command_template_sha256 was introduced have no
        # serialized key, while the migrated SQLite row represents it as NULL.
        # Normalize that legacy representation at every comparison boundary;
        # archived_rejected_run_attestation() performs the same normalization
        # internally, but intentionally does not rewrite immutable artifacts.
        if (
            "command_template_sha256" not in launch_artifact
            and launch is not None
            and launch.get("command_template_sha256") is None
        ):
            launch_artifact["command_template_sha256"] = None
        if (
            gate.get("sample_id") != data["sample_id"]
            or gate.get("run_id") != previous_run_dir.name
            or gate.get("decision") != "rejected"
            or launch is None
            or launch.get("sample_id") != data["sample_id"]
            or launch.get("run_id") != previous_run_dir.name
            or launch.get("role") != "task_agent"
            or launch.get("prompt_count") != 1
            or launch.get("exec_count") != 1
            or not launch_path.is_file()
            or is_link_or_reparse(launch_path)
            or launch_artifact != launch
        ):
            raise FactoryError(f"历史轨迹缺少身份绑定的一次性拒收证明: {previous_run_dir.name}")

        previous_trajectory = previous_run_dir / "trajectory.jsonl"
        trajectory_exists = os.path.lexists(previous_trajectory)
        if trajectory_exists and (
            not previous_trajectory.is_file()
            or is_link_or_reparse(previous_trajectory)
        ):
            raise FactoryError(f"历史轨迹包含链接或重解析点: {previous_run_dir.name}")

        # An indeterminate abandonment is precisely the terminal state used
        # when open raw-output identities cannot be attested.  Its immutable
        # run/gate/launch/abandonment chain was validated above, including the
        # absence of an output-attestation row.  Do not require, hash, parse or
        # otherwise trust a trajectory file in this state: it may be absent or
        # merely an uncommitted partial file.  All other rejection kinds remain
        # subject to the protected trajectory checks below.
        if archived_evidence["rejection_kind"] == "indeterminate_abandonment":
            prior_evidence.append({
                "run_id": previous_run_dir.name,
                "gate_sha256": sha256_file(previous_run_dir / "gate.json"),
                "launch_sha256": sha256_file(launch_path),
                "trajectory_sha256": None,
                "trajectory_empty": None,
                "thread_id_sha256": None,
                "rejection_kind": "indeterminate_abandonment",
                "trajectory_evidence": "unattested_raw_output_excluded",
                "rerun_evidence_sha256": manifest_fingerprint(archived_evidence),
            })
            continue

        if not trajectory_exists:
            raise FactoryError(f"历史执行缺少受保护的 trajectory.jsonl: {previous_run_dir.name}")
        protected_trajectory_run_ids.add(previous_run_dir.name)
        previous_records, previous_parse_errors = trace_records(
            task_agent_events_path(previous_run_dir)
        )
        previous_thread_events = [
            record for record in previous_records
            if record.get("event_type") == "thread.started"
        ]
        previous_thread_ids = {
            str(record["event"].get("thread_id"))
            for record in previous_thread_events
            if isinstance(record["event"].get("thread_id"), str)
            and str(record["event"].get("thread_id")).strip()
        }
        trajectory_empty = previous_trajectory.stat().st_size == 0
        if trajectory_empty:
            broker_path = previous_run_dir / "relay-broker-attestation.json"
            broker = load_json(broker_path) if broker_path.is_file() else {}
            previous_run = load_json(previous_run_dir / "run.json")
            broker_v3_keys = {
                "schema_version", "bind_host", "upstream_scheme", "upstream_host_sha256",
                "credential_forwarded_to_codex", "authorization_replaced", "request_count",
                "unique_request_count", "response_count", "failure_count",
                "extra_request_rejection_count", "request_body_bytes", "response_body_bytes",
                "request_interval_seconds", "pacing_reservation_count", "paced_wait_count",
                "paced_wait_seconds",
                "started_at", "stopped_at", "closed",
            }
            broker_v4_keys = broker_v3_keys | {"cooldown_completion_count"}
            broker_v5_queue_keys = {
                "queued_request_count", "queued_cancellation_count",
                "queue_overflow_rejection_count", "max_queued_request_count",
                "queued_wait_seconds",
            }
            broker_v5_keys = broker_v4_keys | broker_v5_queue_keys
            broker_v2_keys = broker_v3_keys - {
                "request_interval_seconds", "pacing_reservation_count",
                "paced_wait_count", "paced_wait_seconds",
            }
            broker_version = broker.get("schema_version")
            broker_shape_ok = (
                (broker_version == 5 and set(broker) == broker_v5_keys)
                or (broker_version == 4 and set(broker) == broker_v4_keys)
                or (broker_version == 3 and set(broker) == broker_v3_keys)
                or (broker_version == 2 and set(broker) == broker_v2_keys)
            )
            broker_pacing_ok = broker_version == 2 or (
                isinstance(broker.get("request_interval_seconds"), int)
                and 0 <= broker.get("request_interval_seconds") <= 3600
                and broker.get("pacing_reservation_count") == 0
                and broker.get("paced_wait_count") == 0
                and broker.get("paced_wait_seconds") == 0
                and (
                    broker_version == 3
                    or broker.get("cooldown_completion_count") == 0
                )
                and (
                    broker_version != 5
                    or (
                        broker.get("queued_request_count") == 0
                        and broker.get("queued_cancellation_count") == 0
                        and broker.get("queue_overflow_rejection_count") == 0
                        and broker.get("max_queued_request_count") == 0
                        and broker.get("queued_wait_seconds") == 0
                    )
                )
            )
            if (
                previous_parse_errors
                or previous_records
                or previous_thread_events
                or previous_thread_ids
                or gate.get("rejection_kind") != "technical_failure"
                or launch.get("status") != "failed"
                or not broker_path.is_file()
                or is_link_or_reparse(broker_path)
                or not broker_shape_ok
                or broker.get("bind_host") != "127.0.0.1"
                or broker.get("upstream_scheme") != "https"
                or not re.fullmatch(r"[0-9a-f]{64}", str(broker.get("upstream_host_sha256") or ""))
                or broker.get("credential_forwarded_to_codex") is not False
                or broker.get("authorization_replaced") is not True
                or broker.get("request_count") != 0
                or broker.get("unique_request_count") != 0
                or broker.get("response_count") != 0
                or broker.get("failure_count") != 0
                or broker.get("extra_request_rejection_count") != 0
                or broker.get("request_body_bytes") != 0
                or broker.get("response_body_bytes") != 0
                or not broker_pacing_ok
                or not isinstance(broker.get("started_at"), str)
                or not broker.get("started_at")
                or not isinstance(broker.get("stopped_at"), str)
                or not broker.get("stopped_at")
                or broker.get("closed") is not True
                or previous_run.get("relay_broker_attestation_sha256") != sha256_file(broker_path)
            ):
                raise FactoryError(
                    f"空轨迹只能来自 broker 零请求且无 thread 的完整技术拒收: {previous_run_dir.name}"
                )
        else:
            if (
                previous_parse_errors
                or len(previous_thread_events) != 1
                or len(previous_thread_ids) != 1
                or seen_thread_ids.intersection(previous_thread_ids)
            ):
                raise FactoryError(f"历史轨迹 thread 身份缺失、重复或被复用: {previous_run_dir.name}")
            seen_thread_ids.update(previous_thread_ids)
        prior_evidence.append({
            "run_id": previous_run_dir.name,
            "gate_sha256": sha256_file(previous_run_dir / "gate.json"),
            "launch_sha256": sha256_file(launch_path),
            "trajectory_sha256": sha256_file(previous_run_dir / "trajectory.jsonl"),
            "trajectory_empty": trajectory_empty,
            "thread_id_sha256": (
                hashlib.sha256(next(iter(previous_thread_ids)).encode("utf-8")).hexdigest()
                if previous_thread_ids
                else None
            ),
            "rejection_kind": gate.get("rejection_kind", "semantic"),
            "trajectory_evidence": "protected_output_attestation",
            "rerun_evidence_sha256": manifest_fingerprint(archived_evidence),
        })

    first_authorization = execution_runs[0] / "rejected-rerun-authorization.json"
    if _path_lexists(first_authorization):
        raise FactoryError("执行历史的首个 run 不应携带无法追溯的旁路授权")
    authorization: dict[str, Any] | None = None
    for index in range(1, len(execution_runs)):
        previous_run_id = execution_runs[index - 1].name
        next_run_dir = execution_runs[index]
        next_run = load_json(next_run_dir / "run.json")
        next_launch = launches.get(next_run_dir.name)
        if next_launch is None:
            raise FactoryError(f"重跑授权缺少当前 run 的调用账本: {next_run_dir.name}")
        authorization = archived_rerun_authorization_attestation(
            data["sample_id"],
            archived_by_run_id[previous_run_id],
            next_run_dir,
            next_run,
            next_launch,
        )

    return {
        "hard_pass": True,
        "current_run_is_latest": True,
        "execution_run_count": len(execution_runs),
        "trajectory_run_count": len(protected_trajectory_run_ids),
        "nonempty_trajectory_run_count": sum(
            1 for run_id in protected_trajectory_run_ids
            if (directory_runs[run_id] / "trajectory.jsonl").stat().st_size > 0
        ),
        "indeterminate_unattested_run_count": sum(
            1 for evidence in prior_evidence
            if evidence.get("rejection_kind") == "indeterminate_abandonment"
        ),
        "prior_rejected_run_count": len(prior_evidence),
        "prior_rejected_runs": prior_evidence,
        "authorization_sha256": (
            sha256_file(run_dir / "rejected-rerun-authorization.json")
            if authorization is not None
            else None
        ),
    }


def copy_clean_workspace(source: Path, destination: Path) -> None:
    if destination.exists():
        raise FactoryError(f"运行工作区已存在: {destination}")
    shutil.copytree(source, destination)


WITHHELD_TEST_POLICY_VERSION = 3


def _declared_withheld_test_paths(data: dict[str, Any]) -> list[str]:
    declared = data.get("source", {}).get("public_test_paths", [])
    if (
        not isinstance(declared, list)
        or len(declared) != len(set(declared))
        or any(
            not isinstance(path, str)
            or path != path.replace("\\", "/")
            or path.startswith("/")
            or ".." in path.split("/")
            or not path.endswith("_test.go")
            for path in declared
        )
    ):
        raise FactoryError("C 测试变更路径必须是唯一、规范的仓库内 *_test.go 相对路径")
    return list(declared)


def _agent_hidden_test_paths(data: dict[str, Any], base_source: Path) -> list[str]:
    """Return only C-new test paths, which are naturally absent from exact D.

    Tests already present in D are never removed.  If C modifies one of those
    files, the task process sees the exact D bytes while the protected C patch
    remains controller-only until disposable verification.
    """
    declared_public = _declared_withheld_test_paths(data)
    manifest = tree_file_manifest(base_source)
    for path, value in manifest.items():
        if path.endswith("_test.go") and not value.startswith("file:"):
            raise FactoryError(f"D 中测试路径不是普通文件: {path}")
    hidden: list[str] = []
    for path in declared_public:
        value = manifest.get(path)
        if value is None:
            hidden.append(path)
        elif not value.startswith("file:"):
            raise FactoryError(f"C 修改的测试路径在 D 中不是普通文件: {path}")
    return sorted(hidden)


def _manifest_without_exact_paths(
    manifest: dict[str, str], paths: list[str],
) -> dict[str, str]:
    withheld = set(paths)
    return {path: value for path, value in manifest.items() if path not in withheld}


def withheld_test_contract(data: dict[str, Any], base_source: Path) -> dict[str, Any]:
    """Bind exact D-visible tests and the controller-only C test delta."""
    declared_public = _declared_withheld_test_paths(data)
    hidden = _agent_hidden_test_paths(data, base_source)
    full_manifest = tree_file_manifest(base_source)
    d_test_blobs = {
        path: value.removeprefix("file:")
        for path, value in sorted(full_manifest.items())
        if path.endswith("_test.go") and value.startswith("file:")
    }
    public_base_blobs: dict[str, str | None] = {}
    for relative in declared_public:
        value = full_manifest.get(relative)
        if value is not None and not value.startswith("file:"):
            raise FactoryError(f"D 中声明的 C 测试变更路径不是普通文件: {relative}")
        public_base_blobs[relative] = value.removeprefix("file:") if value else None
    c_new_paths = sorted(path for path, digest in public_base_blobs.items() if digest is None)
    c_modified_paths = sorted(path for path, digest in public_base_blobs.items() if digest is not None)
    if hidden != c_new_paths:
        raise FactoryError("C 测试差异的隐藏路径分类不一致")

    protected_patch = base_source.parent / "protected" / "public-tests.patch"
    prepared_path = base_source.parent / "prepared.json"
    if declared_public:
        if protected_patch.exists() or protected_patch.is_symlink():
            if (
                not protected_patch.is_file()
                or protected_patch.is_symlink()
                or is_link_or_reparse(protected_patch)
            ):
                raise FactoryError("受保护 public-tests.patch 不是普通文件")
            public_test_patch_sha256 = sha256_file(protected_patch)
        elif prepared_path.is_file():
            raise FactoryError("已 prepare 的样本声明了 C 测试差异，但受保护 public-tests.patch 缺失")
        else:
            # Lightweight pre-prepare/synthetic checks may not yet have a protected
            # area.  Production prepare always has prepared.json and therefore
            # takes the fail-closed branch above.
            public_test_patch_sha256 = None
    else:
        if protected_patch.exists() or protected_patch.is_symlink():
            raise FactoryError("未声明 C 测试差异，但受保护 public-tests.patch 意外存在")
        public_test_patch_sha256 = None
    if prepared_path.is_file():
        prepared = load_json(prepared_path)
        source_provenance = (
            prepared.get("source_provenance")
            if isinstance(prepared.get("source_provenance"), dict)
            else {}
        )
        expected_patch_path = "protected/public-tests.patch" if declared_public else None
        if (
            prepared.get("public_test_paths") != declared_public
            or prepared.get("public_test_patch_sha256") != public_test_patch_sha256
            or source_provenance.get("public_test_patch") != expected_patch_path
            or source_provenance.get("public_test_patch_sha256") != public_test_patch_sha256
        ):
            raise FactoryError("C 测试差异补丁与 prepare 冻结证明不一致")

    # ``withheld_d_blob_sha256`` is retained as a compatibility field for
    # candidate validation.  It now binds D's version (or absence) of each path
    # touched by C's protected test patch; it no longer means D tests are removed.
    withheld_blobs: dict[str, str | None] = {}
    for relative in declared_public:
        withheld_blobs[relative] = public_base_blobs[relative]
    visible_manifest = dict(full_manifest)
    contract = {
        "schema_version": 2,
        "policy_version": WITHHELD_TEST_POLICY_VERSION,
        "rule": "exact-d-tests-visible-c-test-delta-protected",
        "withheld_paths": hidden,
        "public_test_paths": declared_public,
        "c_new_test_paths": c_new_paths,
        "c_modified_test_paths": c_modified_paths,
        "d_test_paths": sorted(d_test_blobs),
        "d_test_blob_sha256": d_test_blobs,
        "public_test_base_blob_sha256": public_base_blobs,
        "withheld_d_blob_sha256": withheld_blobs,
        "public_test_patch_sha256": public_test_patch_sha256,
        "full_d_manifest_sha256": publication_manifest_sha256(full_manifest),
        "visible_manifest_sha256": publication_manifest_sha256(visible_manifest),
    }
    return {
        **contract,
        "contract_sha256": manifest_fingerprint(contract),
    }


def copy_opaque_agent_workspace(
    data: dict[str, Any], source: Path, destination: Path,
) -> dict[str, Any]:
    """Copy exact D without Git; never remove D's original tests."""
    if destination.exists():
        raise FactoryError(f"运行工作区已存在: {destination}")
    shutil.copytree(source, destination, ignore=shutil.ignore_patterns(".git"))
    contract = withheld_test_contract(data, source)
    # Only C-new test paths are absent.  Finding one after copying exact D is a
    # source/provenance leak and must fail closed rather than silently deleting it.
    for relative in contract["withheld_paths"]:
        target = destination / relative
        if target.exists() or target.is_symlink():
            raise FactoryError(f"exact D 工作区意外包含 C 新增测试路径: {relative}")
    return require_opaque_agent_workspace(data, source, destination)


def require_opaque_agent_workspace(
    data: dict[str, Any], base_source: Path, workspace: Path,
) -> dict[str, Any]:
    """Prove the CLI tree is exact D without Git, including every D test."""
    if (workspace / ".git").exists() or (workspace / ".git").is_symlink():
        raise FactoryError("Task Agent 工作区禁止包含 .git")
    contract = withheld_test_contract(data, base_source)
    base_manifest = tree_file_manifest(base_source)
    visible_manifest = tree_file_manifest(workspace)
    expected_visible = dict(base_manifest)
    if visible_manifest != expected_visible:
        missing = sorted(set(expected_visible) - set(visible_manifest))
        extra = sorted(set(visible_manifest) - set(expected_visible))
        drifted = sorted(
            path for path in set(expected_visible) & set(visible_manifest)
            if expected_visible[path] != visible_manifest[path]
        )
        raise FactoryError(
            "Task Agent 源码工作区不等于 exact D（仅允许缺少 Git 元数据）"
            f"（缺失={missing[:5]}，多出={extra[:5]}，漂移={drifted[:5]}）"
        )
    visible_d_test_blobs = {
        path: value.removeprefix("file:")
        for path, value in visible_manifest.items()
        if path.endswith("_test.go") and value.startswith("file:")
    }
    if visible_d_test_blobs != contract["d_test_blob_sha256"]:
        raise FactoryError("Task Agent 工作区没有逐字节保留 D 的全部原有 Go 测试")
    if any((workspace / path).exists() for path in contract["c_new_test_paths"]):
        raise FactoryError("Task Agent 工作区泄漏了 C 新增的测试文件")
    return {
        "schema_version": 3,
        "source": "exact-d-with-original-tests-without-git",
        "git_absent": True,
        "controller_files_absent": True,
        "withheld_test_contract_sha256": contract["contract_sha256"],
        "withheld_paths": contract["withheld_paths"],
        "visible_d_test_paths": contract["d_test_paths"],
        "visible_d_test_blob_sha256": visible_d_test_blobs,
        "c_test_delta_protected": True,
        "base_manifest_sha256": contract["full_d_manifest_sha256"],
        "workspace_manifest_sha256": publication_manifest_sha256(visible_manifest),
    }


def require_collected_workspace_contract(
    data: dict[str, Any], base_source: Path, workspace: Path,
    recorded_contract: dict[str, Any],
) -> dict[str, Any]:
    """Validate a post-agent exact-D workspace while protecting every D test."""
    current_contract = withheld_test_contract(data, base_source)
    if recorded_contract != current_contract:
        raise FactoryError("collect 前隐藏测试契约与 prepare 记录不一致")
    if (workspace / ".git").exists() or (workspace / ".git").is_symlink():
        raise FactoryError("collect 时 Task Agent 工作区包含 .git")
    full_manifest = tree_file_manifest(base_source)
    expected_visible = dict(full_manifest)
    workspace_manifest = tree_file_manifest(workspace)
    if set(workspace_manifest) != set(expected_visible):
        missing = sorted(set(expected_visible) - set(workspace_manifest))
        extra = sorted(set(workspace_manifest) - set(expected_visible))
        raise FactoryError(
            "collect 时 Task Agent 工作区路径集合偏离隐藏测试契约"
            f"（缺失={missing[:5]}，多出={extra[:5]}）"
        )
    changed_paths = sorted(
        path for path in expected_visible
        if expected_visible[path] != workspace_manifest[path]
    )
    invalid = [
        path for path in changed_paths
        if not path.endswith(".go") or path.endswith("_test.go")
    ]
    if invalid:
        raise FactoryError("Task Agent 只能修改既有 Go 实现文件: " + ", ".join(invalid))
    return {
        "contract": current_contract,
        "full_manifest": full_manifest,
        "visible_baseline_manifest": expected_visible,
        "workspace_manifest": workspace_manifest,
        "changed_paths": changed_paths,
    }


def materialize_controller_diff_repo(
    data: dict[str, Any], base_source: Path, workspace: Path, destination: Path,
) -> None:
    """Overlay CLI-visible implementation changes onto full D for controller diffing."""
    if destination.exists():
        raise FactoryError("控制器 diff 工作区已存在")
    if not (base_source / ".git").is_dir():
        raise FactoryError("冻结 D 源码缺少控制器侧 Git 基线")
    if (workspace / ".git").exists():
        raise FactoryError("Task Agent 工作区意外包含 .git")
    for path in workspace.rglob("*"):
        if path.is_symlink() or is_link_or_reparse(path):
            raise FactoryError("Task Agent 工作区包含不允许的链接")
    contract = withheld_test_contract(data, base_source)
    baseline_manifest = tree_file_manifest(base_source)
    expected_visible = dict(baseline_manifest)
    workspace_manifest = tree_file_manifest(workspace)
    if set(workspace_manifest) != set(expected_visible):
        raise FactoryError("Task Agent 工作区路径集合偏离隐藏测试契约")
    changed_paths = {
        path for path in expected_visible
        if expected_visible[path] != workspace_manifest[path]
    }
    invalid = sorted(
        path for path in changed_paths
        if not path.endswith(".go") or path.endswith("_test.go")
    )
    if invalid:
        raise FactoryError("Task Agent 只能修改既有 Go 实现文件: " + ", ".join(invalid))
    shutil.copytree(base_source, destination)
    for relative in changed_paths:
        source_path = workspace / relative
        target = destination / relative
        if not source_path.is_file() or not target.is_file():
            raise FactoryError(f"Task Agent 实现变更不是既有普通文件: {relative}")
        shutil.copy2(source_path, target)


def agent_prompt(
    data: dict[str, Any],
    toolchain: dict[str, Any] | None = None,
    diagnosis_runtime: dict[str, Any] | None = None,
) -> str:
    # Toolchain and diagnosis-runtime details are intentionally controller-only.
    # The Task Agent sees precisely the human-authored observable problem statement.
    del toolchain, diagnosis_runtime
    prompt = data["user_query"].strip()
    require_clean_prompt(prompt)
    return prompt


def require_one_shot_task_agent_policy() -> dict[str, Any]:
    policy = load_defaults().get("task_agent_policy")
    if not isinstance(policy, dict):
        raise FactoryError("缺少 task_agent_policy 一次性调用策略")
    required = {
        "max_model_invocations_per_run": 1,
        "max_user_prompts_per_session": 1,
        "allow_session_retry": False,
        "fresh_run_after_rejected_gate": "controller_explicit_only",
        "failure_mode": "complete_gate_then_controller_may_create_fresh_run",
    }
    if policy != required:
        raise FactoryError("task_agent_policy 必须固定为每 run 一次 exec、每 session 一条提示且禁止续聊")
    return dict(policy)


def resolve_configured_path(value: str) -> Path:
    path = Path(value).expanduser()
    return (path if path.is_absolute() else ROOT / path).resolve()


def agent_toolchain_environment(
    run_dir: Path,
    data: dict[str, Any] | None = None,
    workspace: Path | None = None,
) -> tuple[dict[str, str], list[Path], dict[str, Any] | None]:
    """构建由 Codex CLI 继承的隔离且可审计的 Go 环境。"""
    defaults = load_defaults()
    configured = str(
        os.environ.get("GO_FACTORY_AGENT_GO_ROOT")
        or defaults.get("agent_go_root")
        or ""
    ).strip()
    cache_root = (
        task_cache_path(data, run_dir, workspace)
        if data is not None
        else run_dir / "tool-cache"
    )
    cache_paths = {
        "GOCACHE": cache_root / "go-build",
        "GOMODCACHE": cache_root / "go-mod",
        "GOTMPDIR": cache_root / "go-tmp",
        "HOME": cache_root / "home",
        "CODEX_HOME": cache_root / "codex-home",
        "TMPDIR": cache_root / "tmp",
    }
    for path in cache_paths.values():
        path.mkdir(parents=True, exist_ok=True)
    runtime_values = {
        "GOCACHE": str(TASK_SANDBOX_CACHE / "go-build"),
        "GOMODCACHE": str(TASK_SANDBOX_CACHE / "go-mod"),
        "GOTMPDIR": str(TASK_SANDBOX_CACHE / "go-tmp"),
        "HOME": str(TASK_SANDBOX_HOME),
        "CODEX_HOME": str(TASK_SANDBOX_CODEX_HOME),
        "TMPDIR": str(TASK_SANDBOX_TMP),
        "TEMP": str(TASK_SANDBOX_TMP),
        "TMP": str(TASK_SANDBOX_TMP),
    }
    if not configured:
        return codex_host_environment(
            defaults,
            include_provider_credential=False,
            runtime_values=runtime_values,
        ), [], None

    go_root = resolve_configured_path(configured)
    go_executable = go_root / "bin" / ("go.exe" if os.name == "nt" else "go")
    if not go_executable.is_file():
        raise FactoryError(f"配置的轨迹 Agent Go 可执行文件不存在: {go_executable}")
    actual_sha256 = sha256_file(go_executable)
    expected_sha256 = str(
        os.environ.get("GO_FACTORY_AGENT_GO_SHA256")
        or defaults.get("agent_go_executable_sha256")
        or ""
    ).lower()
    if expected_sha256 and actual_sha256 != expected_sha256:
        raise FactoryError(
            f"配置的轨迹 Agent Go 可执行文件 SHA-256 不匹配：期望 {expected_sha256}，实际 {actual_sha256}"
        )

    runtime_values["GOROOT"] = str(TASK_SANDBOX_GO_ROOT)
    runtime_values["GOTOOLCHAIN"] = "local"
    runtime_values["PATH"] = (
        f"{TASK_SANDBOX_GO_ROOT}/bin:"
        "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
    )
    env = codex_host_environment(
        defaults,
        include_provider_credential=False,
        runtime_values=runtime_values,
    )
    metadata = {
        "go_root": str(go_root),
        "go_sandbox_root": str(TASK_SANDBOX_GO_ROOT),
        "go_executable": str(go_executable),
        "go_executable_sha256": actual_sha256,
        "cache_root": str(cache_root),
        "cache_sandbox_root": str(TASK_SANDBOX_CACHE),
        "environment": {
            "GOCACHE": str(TASK_SANDBOX_CACHE / "go-build"),
            "GOMODCACHE": str(TASK_SANDBOX_CACHE / "go-mod"),
            "GOTMPDIR": str(TASK_SANDBOX_CACHE / "go-tmp"),
            "HOME": str(TASK_SANDBOX_HOME),
            "CODEX_HOME": str(TASK_SANDBOX_CODEX_HOME),
            "TMPDIR": str(TASK_SANDBOX_TMP),
            "GOTOOLCHAIN": "local",
        },
    }
    return env, [cache_root], metadata


def prepare_diagnosis_runtime(
    data: dict[str, Any],
    workspace: Path,
    run_dir: Path,
    env: dict[str, str],
    toolchain: dict[str, Any],
) -> dict[str, Any]:
    """预编译公开测试，使严格只读 Agent 无需写入 Go 缓存也能执行。"""
    build_env = dict(env)
    relay_env_key = str((load_defaults().get("relay_provider") or {}).get("env_key") or "SUPER_RELAY_KEY")
    build_env.pop(relay_env_key, None)
    target = data["reproduction"]["verify_cmds"][0]
    tokens = shlex.split(target, posix=True)
    if len(tokens) < 2 or tokens[:2] != ["go", "test"]:
        raise FactoryError("diagnosis 只读运行时目前要求目标命令中包含 go test")

    def flag_value(name: str, default: str) -> str:
        for index, token in enumerate(tokens):
            if token == name and index + 1 < len(tokens):
                return tokens[index + 1]
            if token.startswith(name + "="):
                return token.split("=", 1)[1]
        return default

    run_pattern = flag_value("-run", ".")
    count = flag_value("-count", "1")
    list_result = run_process(
        [toolchain["go_executable"], "list", "./..."],
        cwd=workspace,
        timeout=300,
        env=build_env,
    )
    if list_result["returncode"] != 0:
        raise FactoryError(f"无法枚举 diagnosis 包: {list_result['stderr']}")
    packages = [line.strip() for line in list_result["stdout"].splitlines() if line.strip()]
    if not packages:
        raise FactoryError("diagnosis 目标中没有 Go 包")

    runtime_dir = workspace / ".test-runtime"
    runtime_dir.mkdir()
    builds: list[dict[str, Any]] = []
    commands: list[str] = []
    binaries: list[dict[str, str]] = []
    for index, package in enumerate(packages):
        binary_name = f"package-{index:03d}.test" + (".exe" if os.name == "nt" else "")
        binary = runtime_dir / binary_name
        build = run_process(
            [toolchain["go_executable"], "test", "-c", "-o", str(binary), package],
            cwd=workspace,
            timeout=int(load_defaults().get("command_timeout_seconds", 900)),
            env=build_env,
        )
        builds.append({**build, "package": package, "binary": str(binary)})
        if build["returncode"] != 0 or not binary.is_file():
            write_json(run_dir / "diagnosis-runtime.json", {
                "status": "failed",
                "original_target": target,
                "package_list": list_result,
                "builds": builds,
            })
            raise FactoryError(f"无法为 diagnosis 预编译测试二进制: {package}")
        commands.append(
            f".\\.test-runtime\\{binary_name} "
            f"{shlex.quote(f'-test.run={run_pattern}')} {shlex.quote(f'-test.count={count}')}"
        )
        binaries.append({"path": str(binary), "sha256": sha256_file(binary)})

    exclude = workspace / ".git" / "info" / "exclude"
    exclude.parent.mkdir(parents=True, exist_ok=True)
    existing = exclude.read_text(encoding="utf-8") if exclude.exists() else ""
    if ".test-runtime/" not in existing.splitlines():
        exclude.write_text(existing.rstrip() + "\n.test-runtime/\n", encoding="utf-8")
    record = {
        "status": "ready",
        "created_at": utc_now(),
        "original_target": target,
        "commands": commands,
        "package_list": list_result,
        "builds": builds,
        "binaries": binaries,
    }
    write_json(run_dir / "diagnosis-runtime.json", record)
    return record


def _relay_provider(defaults: dict[str, Any]) -> dict[str, str]:
    provider = defaults.get("relay_provider") or {}
    provider_id = str(provider.get("id") or "super_relay").strip()
    provider_name = str(provider.get("name") or "OpenAI").strip()
    base_url = str(provider.get("base_url") or "").rstrip("/")
    env_key = str(provider.get("env_key") or "SUPER_RELAY_KEY").strip()
    if provider.get("request_max_retries", 0) != 0 or provider.get("stream_max_retries", 0) != 0:
        raise FactoryError("relay_provider 的 request_max_retries 与 stream_max_retries 必须固定为 0")
    if not provider_id or not provider_name or not base_url.startswith("https://") or not re.fullmatch(
        r"[A-Z][A-Z0-9_]*", env_key
    ):
        raise FactoryError("relay_provider 必须包含合法 id、name、https:// base_url 与环境变量名")
    return {"id": provider_id, "name": provider_name, "base_url": base_url, "env_key": env_key}


def codex_transport_args(
    defaults: dict[str, Any],
    *,
    relay_base_url: str | None = None,
) -> list[str]:
    transport = str(defaults.get("transport") or "auto").strip().lower()
    if transport == "auto":
        return []
    if transport == "relay":
        provider = _relay_provider(defaults)
        provider_id = provider["id"]
        provider_name = provider["name"]
        base_url = (relay_base_url or RELAY_BROKER_BASE_URL_PLACEHOLDER).rstrip("/")
        env_key = provider["env_key"]
        parsed_broker = urlsplit(base_url)
        if parsed_broker.scheme != "http" or parsed_broker.hostname != "127.0.0.1" or parsed_broker.path.rstrip("/") != RELAY_BROKER_PATH:
            raise FactoryError("Codex relay 端点必须是 controller 本地 127.0.0.1 credential broker")
        toml_string = lambda value: json.dumps(value, ensure_ascii=False)
        prefix = f"model_providers.{provider_id}"
        return [
            "-c", f"model_provider={toml_string(provider_id)}",
            "-c", f"{prefix}.name={toml_string(provider_name)}",
            "-c", f"{prefix}.base_url={toml_string(base_url)}",
            "-c", f'{prefix}.wire_api="responses"',
            "-c", f"{prefix}.env_key={toml_string(env_key)}",
            "-c", f"{prefix}.request_max_retries=0",
            "-c", f"{prefix}.stream_max_retries=0",
        ]
    if transport != "https":
        raise FactoryError("config/default.json 的 transport 必须是 auto、relay 或 https")

    provider = defaults.get("https_provider") or {}
    provider_id = str(provider.get("id") or "chatgpt-http").strip()
    provider_name = str(provider.get("name") or "ChatGPT HTTP").strip()
    base_url = str(provider.get("base_url") or "https://chatgpt.com/backend-api/codex").rstrip("/")
    if not provider_id or not provider_name or not base_url.startswith("https://"):
        raise FactoryError("https_provider 必须包含非空 id、name 和 https:// base_url")

    toml_string = lambda value: json.dumps(value, ensure_ascii=False)
    prefix = f"model_providers.{provider_id}"
    return [
        "-c", f"model_provider={toml_string(provider_id)}",
        "-c", f"{prefix}.name={toml_string(provider_name)}",
        "-c", f"{prefix}.base_url={toml_string(base_url)}",
        "-c", f'{prefix}.wire_api="responses"',
        "-c", f"{prefix}.requires_openai_auth=true",
        "-c", f"{prefix}.supports_websockets=false",
    ]


def configured_codex_launcher(defaults: dict[str, Any] | None = None) -> Path:
    """只从工厂配置解析 Codex launcher，并固定为本次调用使用的绝对路径。"""
    configured = defaults or load_defaults()
    value = os.environ.get("GO_FACTORY_CODEX_BIN") or (
        configured.get("codex_bin_wsl") or configured.get("codex_bin")
        if os.environ.get("WSL_DISTRO_NAME")
        else configured.get("codex_bin")
    )
    if not isinstance(value, str) or not value.strip():
        raise FactoryError("config/default.json 的 codex_bin 必须是非空字符串")
    found = shutil.which(value.strip())
    if not found:
        raise FactoryError(f"config/default.json 固定的 Codex launcher 无法解析: {value}")
    path = Path(found).resolve()
    if not path.is_file():
        raise FactoryError(f"config/default.json 固定的 Codex launcher 不是文件: {path}")
    expected_sha = os.environ.get("GO_FACTORY_CODEX_SHA256") or configured.get("codex_executable_sha256")
    if expected_sha is None and os.environ.get("WSL_DISTRO_NAME"):
        expected_sha = configured.get("codex_executable_sha256_wsl")
    if expected_sha is not None:
        if not isinstance(expected_sha, str) or not re.fullmatch(r"[0-9a-f]{64}", expected_sha):
            raise FactoryError("config/default.json 的 codex_executable_sha256 必须是 64 位小写 SHA-256")
        actual_sha = sha256_file(path)
        if actual_sha != expected_sha:
            raise FactoryError(
                f"config/default.json 固定的 Codex launcher SHA-256 不匹配：期望 {expected_sha}，实际 {actual_sha}"
            )
    return path


CODEX_HOST_ENV_ALLOWLIST = (
    "PATH",
    "PATHEXT",
    "SystemRoot",
    "SYSTEMROOT",
    "WINDIR",
    "COMSPEC",
    "ComSpec",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "NODE_EXTRA_CA_CERTS",
)
CODEX_RUNTIME_ENV_ALLOWLIST = {
    "PATH",
    "HOME",
    "CODEX_HOME",
    "TMPDIR",
    "TEMP",
    "TMP",
    "GOROOT",
    "GOTOOLCHAIN",
    "GOCACHE",
    "GOMODCACHE",
    "GOTMPDIR",
}


def codex_host_environment(
    defaults: dict[str, Any] | None = None,
    *,
    include_provider_credential: bool,
    runtime_values: dict[str, str] | None = None,
) -> dict[str, str]:
    """构造 Codex 外层进程的最小环境；不继承任意宿主密钥或注入型变量。"""
    configured = defaults or load_defaults()
    environment = {
        name: os.environ[name]
        for name in CODEX_HOST_ENV_ALLOWLIST
        if isinstance(os.environ.get(name), str) and os.environ[name]
    }
    environment.setdefault("PATH", os.defpath)
    for name, value in (runtime_values or {}).items():
        if name not in CODEX_RUNTIME_ENV_ALLOWLIST:
            raise FactoryError(f"Codex 外层环境变量不在允许列表中: {name}")
        if not isinstance(value, str) or not value:
            raise FactoryError(f"Codex 外层环境变量必须是非空字符串: {name}")
        environment[name] = value

    if include_provider_credential:
        raise FactoryError("真实 provider credential 禁止进入 Codex 进程环境；必须使用本地 broker")
    return environment


def require_real_relay_credential_absent_from_codex(
    command: list[str], environment: dict[str, str], credential: str
) -> None:
    """Fail closed before spawn; descendants' /proc environments derive from this sanitized env."""
    if not credential:
        raise FactoryError("真实 Relay credential 为空")
    if any(credential in item for item in command) or any(
        credential in value for value in environment.values()
    ):
        raise FactoryError("真实 Relay credential 出现在 Codex argv 或环境中")


class RelayCredentialBroker:
    """Controller-owned loopback proxy; the upstream credential never reaches Codex."""

    def __init__(
        self,
        upstream_base_url: str,
        credential: str,
        *,
        allow_insecure_upstream: bool = False,
        upstream_timeout: int = 120,
        request_interval_seconds: int | None = None,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], None] = time.sleep,
        reserve_request: Callable[[float, float], float] | None = None,
        read_completion_deadline: Callable[[], float] | None = None,
        extend_cooldown: Callable[[float, float], float] | None = None,
    ) -> None:
        parsed = urlsplit(upstream_base_url.rstrip("/"))
        if parsed.scheme not in ({"http", "https"} if allow_insecure_upstream else {"https"}):
            raise FactoryError("Relay broker 上游必须使用 HTTPS")
        if not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise FactoryError("Relay broker 上游 URL 无效")
        if not isinstance(credential, str) or not credential.strip():
            raise FactoryError("Relay broker 缺少宿主 credential")
        if request_interval_seconds is None:
            request_interval_seconds = relay_request_interval_seconds()
        if (
            not isinstance(request_interval_seconds, int)
            or not 0 <= request_interval_seconds <= 120
        ):
            raise FactoryError("Relay broker 请求间隔必须是 0 到 120 秒的整数")
        self._upstream = parsed
        self._credential: str | None = credential
        self._client_credential: str | None = "broker-client-" + secrets.token_urlsafe(24)
        self._upstream_timeout = upstream_timeout
        self._request_interval_seconds = request_interval_seconds
        self._clock = clock
        self._sleep = sleep
        self._server: http.server.ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._pacing_lock = threading.Lock()
        self._session_next_request_at = 0.0
        self._session_completion_deadline = 0.0
        self._reserve_request = reserve_request or self._reserve_session_request
        self._read_completion_deadline = (
            read_completion_deadline or self._read_session_completion_deadline
        )
        self._extend_cooldown = extend_cooldown or self._extend_session_cooldown
        self._request_condition = threading.Condition(self._lock)
        self._request_count = 0
        self._response_count = 0
        self._failure_count = 0
        self._extra_request_rejection_count = 0
        self._request_digests: set[str] = set()
        self._request_in_flight = False
        self._queued_request_digest: str | None = None
        self._queued_request_count = 0
        self._queued_cancellation_count = 0
        self._queue_overflow_rejection_count = 0
        self._max_queued_request_count = 0
        self._queued_wait_seconds = 0.0
        self._closing = False
        self._bytes_upstream = 0
        self._bytes_downstream = 0
        self._pacing_reservation_count = 0
        self._paced_wait_count = 0
        self._paced_wait_seconds = 0.0
        self._cooldown_completion_count = 0
        self._started_at: str | None = None
        self._stopped_at: str | None = None

    @property
    def base_url(self) -> str:
        if self._server is None:
            raise FactoryError("Relay broker 尚未启动")
        return f"http://127.0.0.1:{self._server.server_address[1]}{RELAY_BROKER_PATH}"

    @property
    def client_credential(self) -> str:
        if self._server is None or self._client_credential is None:
            raise FactoryError("Relay broker 客户端 credential 只在活动生命周期内可用")
        return self._client_credential

    def _claim_request(
        self,
        request_digest: str,
        *,
        client_cancelled: Callable[[], bool] | None = None,
    ) -> str | None:
        """为不同请求分配有界 FIFO 槽位，只拒绝重复请求或超限请求。

        客户端消费响应流终止事件后，可能在代理观察到前一响应的 HTTP EOF
        之前发出下一个请求。这个极短的交接窗口仍属于同一串行会话，不能误判
        为额外调用。不同请求在本地排队；活动请求先记录响应关闭冷却，再唤醒
        后继请求。
        """
        with self._request_condition:
            queued_at: float | None = None
            if self._closing:
                return RELAY_BROKER_QUEUED_REQUEST_CANCELLED
            if (
                request_digest in self._request_digests
                or request_digest == self._queued_request_digest
            ):
                self._extra_request_rejection_count += 1
                self._failure_count += 1
                return "duplicate upstream request rejected"
            if (
                self._request_count
                + int(self._queued_request_digest is not None)
                >= RELAY_BROKER_MAX_REQUESTS
            ):
                self._extra_request_rejection_count += 1
                self._failure_count += 1
                return "upstream request limit reached"
            if self._queued_request_digest is not None:
                self._extra_request_rejection_count += 1
                self._failure_count += 1
                self._queue_overflow_rejection_count += 1
                return "concurrent upstream request queue full"
            if self._request_in_flight:
                self._queued_request_digest = request_digest
                self._queued_request_count += 1
                self._max_queued_request_count = max(
                    self._max_queued_request_count,
                    RELAY_BROKER_MAX_QUEUED_REQUESTS,
                )
                queued_at = float(self._clock())
                while self._request_in_flight and not self._closing:
                    self._request_condition.wait(timeout=0.1)
                    if client_cancelled is not None:
                        try:
                            cancelled = bool(client_cancelled())
                        except (OSError, ValueError):
                            cancelled = True
                        if cancelled:
                            self._queued_request_digest = None
                            self._queued_cancellation_count += 1
                            self._queued_wait_seconds += max(
                                0.0, float(self._clock()) - queued_at
                            )
                            self._request_condition.notify_all()
                            return RELAY_BROKER_QUEUED_REQUEST_CANCELLED
                self._queued_wait_seconds += max(
                    0.0, float(self._clock()) - queued_at
                )
                if self._closing:
                    self._queued_request_digest = None
                    self._queued_cancellation_count += 1
                    self._request_condition.notify_all()
                    return RELAY_BROKER_QUEUED_REQUEST_CANCELLED
                if self._queued_request_digest != request_digest:
                    raise FactoryError("Relay broker 等待请求身份漂移")
                self._queued_request_digest = None
            if client_cancelled is not None:
                try:
                    cancelled = bool(client_cancelled())
                except (OSError, ValueError):
                    cancelled = True
                if cancelled:
                    if queued_at is not None:
                        self._queued_cancellation_count += 1
                    return RELAY_BROKER_QUEUED_REQUEST_CANCELLED
            self._request_count += 1
            self._request_digests.add(request_digest)
            self._request_in_flight = True
            return None

    def _finish_request(self) -> None:
        with self._request_condition:
            self._request_in_flight = False
            self._request_condition.notify_all()

    def _record(self, *, response: bool = False, failure: bool = False, up: int = 0, down: int = 0) -> None:
        with self._lock:
            self._response_count += int(response)
            self._failure_count += int(failure)
            self._bytes_upstream += up
            self._bytes_downstream += down

    def _reserve_session_request(self, now: float, interval_seconds: float) -> float:
        """Reserve a forwarding time in this broker only; other sessions are independent."""
        with self._pacing_lock:
            reserved_at = max(float(now), self._session_next_request_at)
            self._session_next_request_at = reserved_at + float(interval_seconds)
            return reserved_at

    def _read_session_completion_deadline(self) -> float:
        with self._pacing_lock:
            return self._session_completion_deadline

    def _extend_session_cooldown(self, finished_at: float, interval_seconds: float) -> float:
        deadline = float(finished_at) + float(interval_seconds)
        with self._pacing_lock:
            self._session_completion_deadline = max(
                self._session_completion_deadline,
                deadline,
            )
            self._session_next_request_at = max(
                self._session_next_request_at,
                deadline,
            )
        return deadline

    def _pace_upstream_request(
        self,
        *,
        client_cancelled: Callable[[], bool] | None = None,
    ) -> None:
        """Apply optional pacing inside this broker without coordinating other sessions."""
        started_at = float(self._clock())
        now = started_at
        reserved_at = (
            float(self._reserve_request(now, float(self._request_interval_seconds)))
            if self._request_interval_seconds > 0
            else now
        )
        with self._lock:
            self._pacing_reservation_count += 1
        wait_recorded = False
        while True:
            with self._lock:
                closing = self._closing
            if closing:
                raise FactoryError("Relay broker 关闭时取消会话内等待")
            if client_cancelled is not None:
                try:
                    cancelled = bool(client_cancelled())
                except (OSError, ValueError):
                    cancelled = True
                if cancelled:
                    raise FactoryError("Relay 客户端在上游转发前已断开")
            completion_deadline = (
                float(self._read_completion_deadline())
                if self._request_interval_seconds > 0
                else 0.0
            )
            wait_seconds = max(
                0.0,
                max(reserved_at, completion_deadline) - float(self._clock()),
            )
            if wait_seconds <= 0:
                return
            elapsed = max(0.0, float(self._clock()) - started_at)
            remaining = 120.0 - elapsed
            if remaining <= 0 or wait_seconds > remaining + 1e-9:
                raise FactoryError("Relay 会话内节流等待超过 120 秒")
            sleep_seconds = min(
                wait_seconds,
                remaining,
                0.1 if client_cancelled is not None else wait_seconds,
            )
            with self._lock:
                if not wait_recorded:
                    self._paced_wait_count += 1
                    wait_recorded = True
                self._paced_wait_seconds += sleep_seconds
            self._sleep(sleep_seconds)

    def _complete_upstream_request(self) -> None:
        """Start this session's optional cooldown after the upstream socket closes."""
        finished_at = float(self._clock())
        if self._request_interval_seconds > 0:
            self._extend_cooldown(
                finished_at,
                float(self._request_interval_seconds),
            )
        with self._lock:
            self._cooldown_completion_count += 1

    def start(self) -> "RelayCredentialBroker":
        if self._server is not None or self._closing:
            raise FactoryError("Relay broker 不允许重复启动")
        broker = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, _format: str, *_args: Any) -> None:
                return

            def _client_disconnected(self) -> bool:
                try:
                    readable, _, _ = select.select([self.connection], [], [], 0)
                    if not readable:
                        return False
                    try:
                        return self.connection.recv(1, socket.MSG_PEEK) == b""
                    except BlockingIOError:
                        return False
                except (OSError, ValueError):
                    return True

            def _proxy(self) -> None:
                if not self.path.startswith(RELAY_BROKER_PATH + "/"):
                    self.send_error(404)
                    return
                supplied = self.headers.get("Authorization", "")
                expected = "Bearer " + str(broker._client_credential)
                if not secrets.compare_digest(supplied.encode("utf-8"), expected.encode("utf-8")):
                    self.send_error(401)
                    return
                length_text = self.headers.get("Content-Length", "0")
                try:
                    length = int(length_text)
                except ValueError:
                    self.send_error(400)
                    return
                if length < 0 or length > RELAY_BROKER_MAX_REQUEST_BYTES:
                    self.send_error(413)
                    return
                body = self.rfile.read(length) if length else b""
                request_digest = hashlib.sha256(
                    self.command.encode("ascii") + b"\0" + self.path.encode("utf-8") + b"\0" + body
                ).hexdigest()
                rejection = broker._claim_request(
                    request_digest,
                    client_cancelled=self._client_disconnected,
                )
                if rejection == RELAY_BROKER_QUEUED_REQUEST_CANCELLED:
                    self.close_connection = True
                    return
                if rejection is not None:
                    self.send_error(409, rejection)
                    return
                broker._record(up=len(body))
                upstream_path = (broker._upstream.path.rstrip("/") + self.path[len(RELAY_BROKER_PATH):]) or "/"
                headers = {
                    name: value for name, value in self.headers.items()
                    if name.lower() not in RELAY_BROKER_HOP_BY_HOP_HEADERS
                    and name.lower() not in {"authorization", "host", "content-length"}
                }
                upstream_credential = str(broker._credential)
                headers["Authorization"] = (
                    upstream_credential
                    if upstream_credential.lower().startswith("bearer ")
                    else "Bearer " + upstream_credential
                )
                if body:
                    headers["Content-Length"] = str(len(body))
                connection_cls = (
                    http.client.HTTPSConnection if broker._upstream.scheme == "https"
                    else http.client.HTTPConnection
                )
                connection = connection_cls(
                    broker._upstream.hostname,
                    broker._upstream.port,
                    timeout=broker._upstream_timeout,
                )
                response_started = False
                try:
                    broker._pace_upstream_request(client_cancelled=self._client_disconnected)
                    connection.request(self.command, upstream_path, body=body, headers=headers)
                    response = connection.getresponse()
                    self.send_response(response.status, response.reason)
                    for name, value in response.getheaders():
                        if name.lower() not in RELAY_BROKER_HOP_BY_HOP_HEADERS | {"content-length"}:
                            self.send_header(name, value)
                    self.send_header("Connection", "close")
                    self.end_headers()
                    response_started = True
                    downstream = 0
                    while True:
                        chunk = response.read(64 * 1024)
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        self.wfile.flush()
                        downstream += len(chunk)
                    broker._record(response=True, down=downstream)
                except (OSError, http.client.HTTPException, FactoryError):
                    broker._record(failure=True)
                    if not response_started:
                        self.send_error(502)
                    self.close_connection = True
                finally:
                    connection.close()
                    try:
                        broker._complete_upstream_request()
                    except (OSError, sqlite3.Error, FactoryError):
                        broker._record(failure=True)
                        self.close_connection = True
                    broker._finish_request()

            do_GET = _proxy
            do_POST = _proxy
            do_PUT = _proxy
            do_DELETE = _proxy
            do_PATCH = _proxy

        self._server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        self._started_at = utc_now()
        self._thread = threading.Thread(target=self._server.serve_forever, name="relay-broker", daemon=True)
        self._thread.start()
        return self

    def __enter__(self) -> "RelayCredentialBroker":
        return self.start()

    def __exit__(self, _exc_type: Any, _exc: Any, _traceback: Any) -> None:
        self.close()

    def close(self) -> dict[str, Any]:
        server, thread = self._server, self._thread
        with self._request_condition:
            self._closing = True
            self._request_condition.notify_all()
        if server is not None:
            server.shutdown()
        settle_deadline = time.monotonic() + 5.0
        with self._request_condition:
            while self._request_in_flight or self._queued_request_digest is not None:
                remaining = settle_deadline - time.monotonic()
                if remaining <= 0:
                    break
                self._request_condition.wait(timeout=remaining)
            requests_settled = (
                not self._request_in_flight and self._queued_request_digest is None
            )
        if server is not None:
            server.server_close()
        if thread is not None:
            thread.join(timeout=5)
        self._server = None
        self._thread = None
        self._credential = None
        self._client_credential = None
        self._stopped_at = utc_now()
        if not requests_settled:
            raise FactoryError("Relay broker 关闭时仍有未完成请求")
        return self.attestation()

    def attestation(self) -> dict[str, Any]:
        with self._lock:
            return {
                "schema_version": 5,
                "bind_host": "127.0.0.1",
                "upstream_scheme": self._upstream.scheme,
                "upstream_host_sha256": hashlib.sha256(
                    str(self._upstream.hostname).encode("utf-8")
                ).hexdigest(),
                "credential_forwarded_to_codex": False,
                "authorization_replaced": True,
                "request_count": self._request_count,
                "unique_request_count": len(self._request_digests),
                "response_count": self._response_count,
                "failure_count": self._failure_count,
                "extra_request_rejection_count": self._extra_request_rejection_count,
                "queued_request_count": self._queued_request_count,
                "queued_cancellation_count": self._queued_cancellation_count,
                "queue_overflow_rejection_count": self._queue_overflow_rejection_count,
                "max_queued_request_count": self._max_queued_request_count,
                "queued_wait_seconds": round(self._queued_wait_seconds, 6),
                "request_body_bytes": self._bytes_upstream,
                "response_body_bytes": self._bytes_downstream,
                "request_interval_seconds": self._request_interval_seconds,
                "pacing_reservation_count": self._pacing_reservation_count,
                "paced_wait_count": self._paced_wait_count,
                "paced_wait_seconds": round(self._paced_wait_seconds, 6),
                "cooldown_completion_count": self._cooldown_completion_count,
                "started_at": self._started_at,
                "stopped_at": self._stopped_at,
                "closed": self._server is None,
            }


class BrokerAttestationError(FactoryError):
    """The broker could not produce its normal closed-lifecycle proof."""


def sanitized_failure_text(value: str) -> str:
    """移除控制器绝对路径和内部产物名称，供本地失败证据安全持久化。"""
    text = str(value or "")[:8000]
    text = text.replace(str(ROOT), "<FACTORY_ROOT>")
    for pattern in LEAK_NAME_PATTERNS:
        text = re.sub(re.escape(pattern), "<REDACTED>", text, flags=re.IGNORECASE)
    return text


def sanitized_task_exception(value: BaseException | str, sensitive_values: Iterable[str] = ()) -> str:
    text = sanitized_failure_text(str(value))
    for secret in sensitive_values:
        if isinstance(secret, str) and secret:
            text = text.replace(secret, "<REDACTED_CREDENTIAL>")
    text = re.sub(r"(?i)(authorization\s*[:=]\s*bearer\s+)[^\s,;]+", r"\1<REDACTED>", text)
    return text


def settle_relay_broker(
    broker: RelayCredentialBroker | None,
    run_dir: Path,
) -> dict[str, Any] | None:
    """Close the broker and persist a non-sensitive proof, including close failures."""
    if broker is None:
        return None
    try:
        proof = broker.close()
        if not isinstance(proof, dict) or proof.get("closed") is not True:
            raise BrokerAttestationError("Relay broker 未证明已关闭")
        write_json(run_dir / "relay-broker-attestation.json", proof)
        return proof
    except BaseException as exc:
        # Best effort emergency shutdown. Never serialize either credential.
        server = getattr(broker, "_server", None)
        thread = getattr(broker, "_thread", None)
        emergency_closed = True
        try:
            if server is not None:
                server.shutdown()
                server.server_close()
            if thread is not None:
                thread.join(timeout=5)
                emergency_closed = not thread.is_alive()
        except Exception:
            emergency_closed = False
        broker._server = None
        broker._thread = None
        broker._credential = None
        broker._client_credential = None
        broker._stopped_at = utc_now()
        failure_proof = {
            "schema_version": 5,
            "status": "failure",
            "bind_host": "127.0.0.1",
            "upstream_scheme": broker._upstream.scheme,
            "upstream_host_sha256": hashlib.sha256(
                str(broker._upstream.hostname).encode("utf-8")
            ).hexdigest(),
            "credential_forwarded_to_codex": False,
            "failure_reason_code": "broker_attestation_failure",
            "queued_request_count": int(getattr(broker, "_queued_request_count", 0)),
            "queued_cancellation_count": int(
                getattr(broker, "_queued_cancellation_count", 0)
            ),
            "queue_overflow_rejection_count": int(
                getattr(broker, "_queue_overflow_rejection_count", 0)
            ),
            "max_queued_request_count": int(
                getattr(broker, "_max_queued_request_count", 0)
            ),
            "queued_wait_seconds": round(
                float(getattr(broker, "_queued_wait_seconds", 0.0)), 6
            ),
            "request_interval_seconds": int(
                getattr(broker, "_request_interval_seconds", 0)
            ),
            "pacing_reservation_count": int(
                getattr(broker, "_pacing_reservation_count", 0)
            ),
            "paced_wait_count": int(getattr(broker, "_paced_wait_count", 0)),
            "paced_wait_seconds": round(
                float(getattr(broker, "_paced_wait_seconds", 0.0)), 6
            ),
            "cooldown_completion_count": int(
                getattr(broker, "_cooldown_completion_count", 0)
            ),
            "closed": emergency_closed,
            "recorded_at": utc_now(),
        }
        try:
            write_json(run_dir / "relay-broker-attestation.json", failure_proof)
        except Exception as write_exc:
            raise BrokerAttestationError("Relay broker 失败证明无法写入") from write_exc
        raise BrokerAttestationError("Relay broker 生命周期证明失败") from exc


def _legacy_approved_bundled_model_metadata_sha256(
    defaults: dict[str, Any],
    codex_sha256: str,
    model: str,
) -> str:
    """返回固定 CLI/model 组合的人工批准 bundled metadata 摘要。"""
    policy = defaults.get("model_metadata_policy")
    if not isinstance(policy, dict) or policy.get("source") != "codex_bundled_catalog":
        raise FactoryError("config/default.json 缺少 fail-closed bundled model metadata 策略")
    unknown_policy_keys = set(policy) - {
        "source", "probe_timeout_seconds", "max_catalog_bytes", "approved_entries",
    }
    if unknown_policy_keys:
        raise FactoryError("model_metadata_policy 含未识别字段: " + ", ".join(sorted(unknown_policy_keys)))
    entries = policy.get("approved_entries")
    if not isinstance(entries, list):
        raise FactoryError("model_metadata_policy.approved_entries 必须是数组")
    matches: list[str] = []
    seen: set[tuple[str, str]] = set()
    for index, item in enumerate(entries):
        if not isinstance(item, dict) or set(item) != {"codex_sha256", "model", "entry_sha256"}:
            raise FactoryError(f"model_metadata_policy.approved_entries[{index}] 字段不完整")
        item_codex = item.get("codex_sha256")
        item_model = item.get("model")
        item_entry = item.get("entry_sha256")
        if not isinstance(item_codex, str) or not re.fullmatch(r"[0-9a-f]{64}", item_codex):
            raise FactoryError(f"model_metadata_policy.approved_entries[{index}].codex_sha256 无效")
        if not isinstance(item_model, str) or not item_model.strip():
            raise FactoryError(f"model_metadata_policy.approved_entries[{index}].model 无效")
        if not isinstance(item_entry, str) or not re.fullmatch(r"[0-9a-f]{64}", item_entry):
            raise FactoryError(f"model_metadata_policy.approved_entries[{index}].entry_sha256 无效")
        identity = (item_codex, item_model)
        if identity in seen:
            raise FactoryError("model_metadata_policy.approved_entries 禁止重复 CLI/model 组合")
        seen.add(identity)
        if identity == (codex_sha256, model):
            matches.append(item_entry)
    if len(matches) != 1:
        raise FactoryError(
            f"固定 Codex CLI/model 组合没有唯一批准的 bundled metadata：{model}；拒绝调用模型"
        )
    return matches[0]


def _legacy_require_bundled_model_metadata(
    data: dict[str, Any],
    isolation: dict[str, Any],
) -> dict[str, Any]:
    """离线解析固定 CLI 自带目录；未知或未批准 metadata 一律失败关闭。"""
    defaults = load_defaults()
    model = str((data.get("generator") or {}).get("model") or "").strip()
    effort = str((data.get("generator") or {}).get("reasoning_effort") or "").strip()
    codex_value = isolation.get("codex_path")
    codex_sha256 = isolation.get("codex_sha256")
    if not model or not effort:
        raise FactoryError("模型元数据门禁要求 manifest 固定 model 与 reasoning_effort")
    if not isinstance(codex_value, str) or not codex_value:
        raise FactoryError("模型元数据门禁缺少固定 Codex launcher")
    codex_path = Path(codex_value).resolve()
    if (
        not codex_path.is_file()
        or not isinstance(codex_sha256, str)
        or not re.fullmatch(r"[0-9a-f]{64}", codex_sha256)
        or sha256_file(codex_path) != codex_sha256
    ):
        raise FactoryError("模型元数据门禁的 Codex launcher 身份或 SHA-256 不一致")
    policy = defaults.get("model_metadata_policy")
    if not isinstance(policy, dict) or policy.get("source") != "codex_bundled_catalog":
        raise FactoryError("config/default.json 缺少 fail-closed bundled model metadata 策略")
    timeout = policy.get("probe_timeout_seconds", 20)
    max_catalog_bytes = policy.get("max_catalog_bytes", 8 * 1024 * 1024)
    if not isinstance(timeout, int) or not 1 <= timeout <= 60:
        raise FactoryError("model_metadata_policy.probe_timeout_seconds 必须在 1..60")
    if not isinstance(max_catalog_bytes, int) or not 1024 <= max_catalog_bytes <= 32 * 1024 * 1024:
        raise FactoryError("model_metadata_policy.max_catalog_bytes 必须在 1024..33554432")

    cache_root = Path(str(isolation.get("cache_root") or ""))
    runtime_values: dict[str, str] = {}
    if cache_root.is_dir():
        (cache_root / "home").mkdir(parents=True, exist_ok=True)
        (cache_root / "tmp").mkdir(parents=True, exist_ok=True)
        runtime_values = {
            "HOME": str(TASK_SANDBOX_HOME),
            "TMPDIR": str(TASK_SANDBOX_TMP),
            "TEMP": str(TASK_SANDBOX_TMP),
            "TMP": str(TASK_SANDBOX_TMP),
        }
    environment = codex_host_environment(
        defaults,
        include_provider_credential=False,
        runtime_values=runtime_values,
    )
    inner_command = [str(TASK_SANDBOX_CODEX), "debug", "models", "--bundled"]
    command = outer_bwrap_command(isolation, inner_command)
    workspace_host = Path(str(isolation.get("workspace_host") or ""))
    result = run_process(command, cwd=workspace_host, timeout=timeout, env=environment)
    if result.get("timed_out") is True or result.get("returncode") != 0:
        raise FactoryError("Codex bundled model metadata 离线探针失败，拒绝调用模型")
    stderr = result.get("stderr")
    stdout = result.get("stdout")
    if not isinstance(stderr, str) or stderr.strip():
        raise FactoryError("Codex bundled model metadata 离线探针产生 stderr，拒绝调用模型")
    if not isinstance(stdout, str) or not stdout.strip():
        raise FactoryError("Codex bundled model metadata 离线探针没有 JSON 输出")
    catalog_bytes = stdout.encode("utf-8")
    if len(catalog_bytes) > max_catalog_bytes:
        raise FactoryError("Codex bundled model metadata 目录超过固定大小上限")
    try:
        catalog = json.loads(stdout)
    except json.JSONDecodeError as exc:
        raise FactoryError("Codex bundled model metadata 不是合法 JSON") from exc
    models = catalog.get("models") if isinstance(catalog, dict) else None
    if not isinstance(models, list) or not models or len(models) > 256:
        raise FactoryError("Codex bundled model metadata 缺少有界 models 数组")
    matches = [item for item in models if isinstance(item, dict) and item.get("slug") == model]
    if len(matches) != 1:
        raise FactoryError(f"Codex bundled catalog 中没有唯一精确模型条目：{model}；拒绝调用模型")
    entry = matches[0]
    required_types: dict[str, type] = {
        "base_instructions": str,
        "supported_reasoning_levels": list,
        "shell_type": str,
        "supported_in_api": bool,
        "truncation_policy": dict,
        "supports_parallel_tool_calls": bool,
        "effective_context_window_percent": int,
        "experimental_supported_tools": list,
        "input_modalities": list,
    }
    for field, expected_type in required_types.items():
        if field not in entry or not isinstance(entry.get(field), expected_type):
            raise FactoryError(f"Codex bundled model metadata 缺少可靠字段或类型错误: {field}")
    if not entry["base_instructions"].strip():
        raise FactoryError("Codex bundled model metadata 缺少非空 instruction template")
    if entry.get("supported_in_api") is not True:
        raise FactoryError("Codex bundled model metadata 未声明 API 支持")
    if not (0 < entry["effective_context_window_percent"] <= 100):
        raise FactoryError("Codex bundled model metadata 的有效上下文比例无效")
    context_window = entry.get("context_window")
    max_context_window = entry.get("max_context_window")
    if not any(isinstance(value, int) and value > 0 for value in (context_window, max_context_window)):
        raise FactoryError("Codex bundled model metadata 缺少正数 context window")
    truncation = entry["truncation_policy"]
    if (
        truncation.get("mode") not in {"bytes", "tokens"}
        or not isinstance(truncation.get("limit"), int)
        or truncation["limit"] < 1
    ):
        raise FactoryError("Codex bundled model metadata 的 truncation_policy 无效")
    if "text" not in entry["input_modalities"]:
        raise FactoryError("Codex bundled model metadata 未声明 text 输入")
    advertised_efforts = {
        item.get("effort")
        for item in entry["supported_reasoning_levels"]
        if isinstance(item, dict) and isinstance(item.get("effort"), str)
    }
    if effort not in advertised_efforts:
        raise FactoryError(f"Codex bundled model metadata 未声明 reasoning_effort={effort}")
    approved_entry_sha256 = _legacy_approved_bundled_model_metadata_sha256(
        defaults, codex_sha256, model
    )
    entry_sha256 = manifest_fingerprint(entry)
    if entry_sha256 != approved_entry_sha256:
        raise FactoryError("Codex bundled model metadata 与固定批准摘要不一致，拒绝调用模型")
    return {
        "schema_version": 1,
        "source": "codex_bundled_catalog",
        "passed": True,
        "model": model,
        "reasoning_effort": effort,
        "codex_path": str(codex_path),
        "codex_version": str(isolation.get("codex_version") or ""),
        "codex_sha256": codex_sha256,
        "command": command,
        "catalog_sha256": manifest_fingerprint(catalog),
        "entry_sha256": entry_sha256,
        "approved_entry_sha256": approved_entry_sha256,
        "policy_sha256": manifest_fingerprint(policy),
    }


def _legacy_bundled_model_metadata_proof_valid(
    data: dict[str, Any],
    run: dict[str, Any],
    proof: dict[str, Any],
) -> bool:
    """只重算绑定，不再次启动 CLI。"""
    isolation = run.get("isolation") if isinstance(run.get("isolation"), dict) else {}
    defaults = load_defaults()
    model = str((data.get("generator") or {}).get("model") or "")
    effort = str((data.get("generator") or {}).get("reasoning_effort") or "")
    codex_sha256 = isolation.get("codex_sha256")
    codex_path = isolation.get("codex_path")
    if not isinstance(codex_sha256, str) or not isinstance(codex_path, str):
        return False
    try:
        approved = _legacy_approved_bundled_model_metadata_sha256(defaults, codex_sha256, model)
    except FactoryError:
        return False
    return bool(
        proof.get("schema_version") == 1
        and proof.get("source") == "codex_bundled_catalog"
        and proof.get("passed") is True
        and proof.get("model") == model
        and proof.get("reasoning_effort") == effort
        and proof.get("codex_path") == str(Path(codex_path).resolve())
        and proof.get("codex_sha256") == codex_sha256
        and proof.get("entry_sha256") == approved
        and proof.get("approved_entry_sha256") == approved
        and proof.get("policy_sha256") == manifest_fingerprint(defaults["model_metadata_policy"])
        and proof.get("command") == outer_bwrap_command(
            isolation,
            [str(TASK_SANDBOX_CODEX), "debug", "models", "--bundled"],
        )
    )


def require_bundled_model_metadata(
    data: dict[str, Any],
    isolation: dict[str, Any],
) -> dict[str, Any]:
    """Offline exact-slug gate for the pinned client compatibility catalog."""
    defaults = load_defaults()
    policy = client_model_compatibility_policy(defaults)
    generator = data.get("generator") or {}
    model = str(generator.get("model") or "").strip()
    if model != client_model_compat.PINNED_MODEL:
        raise FactoryError("客户端兼容目录只批准精确模型 slug: model_hub/glm-52-coding")
    if generator.get("reasoning_effort") is not None:
        raise FactoryError("固定客户端兼容配置禁止 reasoning_effort")
    codex_path = Path(str(isolation.get("codex_path") or "")).resolve()
    catalog_path = Path(str(isolation.get("model_catalog_path") or "")).resolve()
    provenance = isolation.get("model_catalog_provenance")
    if (
        not codex_path.is_file()
        or sha256_file(codex_path) != client_model_compat.PINNED_CODEX_SHA256
        or isolation.get("codex_version") != client_model_compat.PINNED_CODEX_VERSION
    ):
        raise FactoryError("离线模型目录门禁的 Codex 版本或 SHA-256 不一致")
    if not catalog_path.is_file() or not isinstance(provenance, dict):
        raise FactoryError("离线模型目录门禁缺少 controller-owned catalog 或 provenance")
    try:
        expected_catalog = client_model_compat.pinned_catalog(codex_path)
        expected_provenance = client_model_compat.compatibility_provenance(
            catalog=expected_catalog,
            relay_record=policy["relay_model_record"],
        )
    except client_model_compat.CompatibilityError as exc:
        raise FactoryError(f"固定客户端兼容目录重建失败: {exc}") from exc
    expected_provenance = {
        **expected_provenance,
        "catalog_file_sha256": sha256_file(catalog_path),
        "policy_sha256": manifest_fingerprint(policy),
    }
    if load_json(catalog_path) != expected_catalog or provenance != expected_provenance:
        raise FactoryError("controller-owned 客户端兼容目录或 provenance 发生漂移")

    cache_root = Path(str(isolation.get("cache_root") or ""))
    environment = codex_host_environment(
        defaults,
        include_provider_credential=False,
        runtime_values={
            "HOME": str(TASK_SANDBOX_HOME),
            "TMPDIR": str(TASK_SANDBOX_TMP),
            "TEMP": str(TASK_SANDBOX_TMP),
            "TMP": str(TASK_SANDBOX_TMP),
        } if cache_root.is_dir() else None,
    )
    inner_command = [
        str(TASK_SANDBOX_CODEX), "debug", "models",
        "-c", f"model_catalog_json={TASK_SANDBOX_MODEL_CATALOG}",
    ]
    command = outer_bwrap_command(isolation, inner_command)
    result = run_process(
        command,
        cwd=Path(str(isolation.get("workspace_host") or ROOT)),
        timeout=policy["probe_timeout_seconds"],
        env=environment,
    )
    if result.get("timed_out") is True or result.get("returncode") != 0:
        raise FactoryError("Codex 客户端兼容目录离线探针失败，拒绝调用模型")
    stderr = result.get("stderr")
    stdout = result.get("stdout")
    if not isinstance(stderr, str) or stderr.strip():
        raise FactoryError("Codex 客户端兼容目录离线探针产生 stderr，拒绝调用模型")
    if not isinstance(stdout, str) or not stdout.strip():
        raise FactoryError("Codex 客户端兼容目录离线探针没有 JSON 输出")
    if len(stdout.encode("utf-8")) > policy["max_catalog_bytes"]:
        raise FactoryError("Codex 客户端兼容目录输出超过固定大小上限")
    try:
        rendered = json.loads(stdout)
    except json.JSONDecodeError as exc:
        raise FactoryError("Codex 客户端兼容目录离线探针输出不是合法 JSON") from exc
    models = rendered.get("models") if isinstance(rendered, dict) else None
    if not isinstance(models, list) or len(models) != 1 or not isinstance(models[0], dict):
        raise FactoryError("Codex 客户端兼容目录必须只解析出一个模型")
    entry = models[0]
    expected_fields = {
        "slug": model,
        "supported_reasoning_levels": [],
        "shell_type": "default",
        "support_verbosity": False,
        "apply_patch_tool_type": None,
        "web_search_tool_type": "text",
        "supports_parallel_tool_calls": False,
        "context_window": 128_000,
        "max_context_window": 128_000,
        "experimental_supported_tools": [],
        "input_modalities": ["text"],
        "supports_search_tool": False,
    }
    if any(entry.get(field) != value for field, value in expected_fields.items()):
        raise FactoryError("Codex 离线解析后的客户端兼容行为与固定配置不一致")
    base_instructions = entry.get("base_instructions")
    if (
        not isinstance(base_instructions, str)
        or hashlib.sha256(base_instructions.encode("utf-8")).hexdigest()
        != client_model_compat.PROJECT_INSTRUCTIONS_SHA256
    ):
        raise FactoryError("Codex 离线解析后的 project instructions 与固定派生文本不一致")
    return {
        "schema_version": 2,
        "source": "codex_client_compatibility_catalog",
        "profile_kind": "codex_client_compatibility_behavior",
        "provider_capability_claim": False,
        "passed": True,
        "model": model,
        "codex_version": client_model_compat.PINNED_CODEX_VERSION,
        "codex_sha256": client_model_compat.PINNED_CODEX_SHA256,
        "prompt_sha256": client_model_compat.PINNED_PROMPT_SHA256,
        "project_instructions_derivation": client_model_compat.PROJECT_INSTRUCTIONS_DERIVATION,
        "project_instructions_sha256": client_model_compat.PROJECT_INSTRUCTIONS_SHA256,
        "relay_record_sha256": policy["relay_record_sha256"],
        "catalog_file_sha256": sha256_file(catalog_path),
        "catalog_sha256": client_model_compat.fingerprint(expected_catalog),
        "entry_sha256": client_model_compat.fingerprint(expected_catalog["models"][0]),
        "policy_sha256": manifest_fingerprint(policy),
        "command": inner_command,
    }


def bundled_model_metadata_proof_valid(
    data: dict[str, Any],
    run: dict[str, Any],
    proof: dict[str, Any],
) -> bool:
    isolation = run.get("isolation") if isinstance(run.get("isolation"), dict) else {}
    provenance = isolation.get("model_catalog_provenance")
    generator = data.get("generator") if isinstance(data.get("generator"), dict) else {}
    inner_command = [
        str(TASK_SANDBOX_CODEX), "debug", "models",
        "-c", f"model_catalog_json={TASK_SANDBOX_MODEL_CATALOG}",
    ]
    provenance_keys = {
        "schema_version", "profile_kind", "provider_capability_claim",
        "codex_version", "codex_sha256", "model", "prompt_sha256",
        "project_instructions_derivation", "project_instructions_sha256",
        "relay_record_sha256", "entry_sha256", "catalog_sha256",
        "catalog_file_sha256", "policy_sha256",
    }
    try:
        policy = client_model_compatibility_policy(load_defaults())
        raw_catalog_path = isolation.get("model_catalog_path")
        if not isinstance(raw_catalog_path, str) or not raw_catalog_path.strip():
            return False
        catalog_path = Path(raw_catalog_path)
        catalog_info = catalog_path.lstat()
        if (
            not catalog_path.is_file()
            or is_link_or_reparse(catalog_path)
            or not stat.S_ISREG(catalog_info.st_mode)
            or catalog_info.st_mode & (stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH)
            or catalog_info.st_size < 1
            or catalog_info.st_size > policy["max_catalog_bytes"]
        ):
            return False
        catalog_bytes = catalog_path.read_bytes()
        if not 0 < len(catalog_bytes) <= policy["max_catalog_bytes"]:
            return False
        catalog = json.loads(catalog_bytes.decode("utf-8"))
        if not isinstance(catalog, dict):
            return False
        models = catalog.get("models") if set(catalog) == {"models"} else None
        if not isinstance(models, list) or len(models) != 1 or not isinstance(models[0], dict):
            return False
        entry = models[0]
        messages = entry.get("model_messages")
        project_instructions = (
            messages.get("instructions_template") if isinstance(messages, dict) else None
        )
        if not isinstance(project_instructions, str) or not project_instructions:
            return False
        project_instructions_sha256 = hashlib.sha256(
            project_instructions.encode("utf-8")
        ).hexdigest()
        catalog_file_sha256 = hashlib.sha256(catalog_bytes).hexdigest()
        catalog_sha256 = client_model_compat.fingerprint(catalog)
        entry_sha256 = client_model_compat.fingerprint(entry)
        policy_sha256 = manifest_fingerprint(policy)
    except (FactoryError, OSError, TypeError, ValueError):
        return False
    expected_entry_fields = {
        "slug": client_model_compat.PINNED_MODEL,
        "supported_reasoning_levels": [],
        "shell_type": "default",
        "support_verbosity": False,
        "apply_patch_tool_type": None,
        "web_search_tool_type": "text",
        "supports_parallel_tool_calls": False,
        "context_window": 128_000,
        "max_context_window": 128_000,
        "experimental_supported_tools": [],
        "input_modalities": ["text"],
        "supports_search_tool": False,
    }
    if any(entry.get(field) != value for field, value in expected_entry_fields.items()):
        return False
    if not isinstance(provenance, dict) or set(provenance) != provenance_keys:
        return False
    expected_proof = {
        **provenance,
        "source": "codex_client_compatibility_catalog",
        "passed": True,
        "command": inner_command,
    }
    return bool(
        generator.get("model") == client_model_compat.PINNED_MODEL
        and generator.get("reasoning_effort") is None
        and provenance.get("schema_version") == 2
        and provenance.get("profile_kind") == "codex_client_compatibility_behavior"
        and provenance.get("provider_capability_claim") is False
        and provenance.get("model") == client_model_compat.PINNED_MODEL
        and provenance.get("codex_version") == client_model_compat.PINNED_CODEX_VERSION
        and provenance.get("codex_sha256") == client_model_compat.PINNED_CODEX_SHA256
        and provenance.get("prompt_sha256") == client_model_compat.PINNED_PROMPT_SHA256
        and isinstance(provenance.get("project_instructions_derivation"), str)
        and re.fullmatch(
            r"controller_project_task_v[1-9][0-9]*_from_pinned_fallback",
            provenance["project_instructions_derivation"],
        ) is not None
        and provenance.get("project_instructions_sha256") == project_instructions_sha256
        and provenance.get("relay_record_sha256") == policy["relay_record_sha256"]
        and provenance.get("catalog_file_sha256") == catalog_file_sha256
        and provenance.get("catalog_sha256") == catalog_sha256
        and provenance.get("entry_sha256") == entry_sha256
        and provenance.get("policy_sha256") == policy_sha256
        and proof == expected_proof
    )


def contains_model_metadata_fallback_warning(stderr: Any) -> bool:
    return bool(re.search(
        r"model metadata.*(?:not found|fallback metadata)|unknown model.*fallback (?:model )?metadata|defaulting to fallback metadata",
        str(stderr or ""),
        flags=re.IGNORECASE | re.DOTALL,
    ))


def task_agent_technical_failure_reasons(
    result: dict[str, Any],
    output_attestation: dict[str, Any],
    trajectory_path: Path,
    final_text: str,
    *,
    metadata_fallback_warning: bool,
) -> list[dict[str, Any]]:
    """Classify terminal CLI failures without interpreting task semantics.

    The sole model call has already been consumed when this function runs.  Its
    result is therefore a terminal rejection reason, never an invitation to
    resume the same session or launch another process automatically.
    """
    reasons: list[dict[str, Any]] = []

    def add(code: str, detail: str) -> None:
        if code not in {item["code"] for item in reasons}:
            reasons.append({"code": code, "detail": detail})

    if result.get("timed_out") is True:
        add("process_timed_out", "Task Agent 进程超过固定超时并被终止")
    returncode = result.get("returncode")
    if returncode != 0:
        add("nonzero_returncode", f"codex exec returncode={returncode}")
    stderr = str(result.get("stderr") or "")
    if metadata_fallback_warning:
        add("model_metadata_fallback", "运行时出现 model metadata fallback warning")

    records, _parse_errors = trace_records(trajectory_path)
    trace_failure_messages: list[str] = []
    for record in records:
        event = record.get("event") if isinstance(record.get("event"), dict) else {}
        message = event.get("message")
        if isinstance(message, str):
            trace_failure_messages.append(message)
        error = event.get("error")
        if isinstance(error, dict) and isinstance(error.get("message"), str):
            trace_failure_messages.append(error["message"])
    failure_text = "\n".join([stderr, *trace_failure_messages])
    stream_disconnected = bool(re.search(
        r"(?:stream.{0,40}(?:disconnect|closed|reset|error)|"
        r"connection.{0,40}(?:closed|reset|lost)|unexpected\s+eof)",
        failure_text,
        flags=re.IGNORECASE | re.DOTALL,
    ))
    failed_turns = [
        record for record in records if record.get("event_type") == "turn.failed"
    ]
    if failed_turns:
        add("turn_failed_event", f"原始轨迹包含 {len(failed_turns)} 个 turn.failed 事件")

    final_bytes = output_attestation.get("final_bytes")
    if not isinstance(final_bytes, int) or final_bytes <= 0 or not final_text.strip():
        add("empty_final_message", "final.md 不存在有效的非空最终回复")
    primary_failure_codes = {
        "process_timed_out", "nonzero_returncode", "turn_failed_event", "empty_final_message",
    }
    if stream_disconnected and primary_failure_codes.intersection(
        item["code"] for item in reasons
    ):
        add("stream_disconnected", "CLI 原始输出表明响应流或底层连接在完成前中断")
    return reasons


def toml_string_map(values: dict[str, str]) -> str:
    return "{" + ",".join(
        f"{json.dumps(key, ensure_ascii=False)}={json.dumps(value, ensure_ascii=False)}"
        for key, value in sorted(values.items())
    ) + "}"


def running_in_wsl2() -> bool:
    if platform.system() != "Linux" or not os.environ.get("WSL_DISTRO_NAME"):
        return False
    try:
        release = Path("/proc/sys/kernel/osrelease").read_text(encoding="utf-8").lower()
    except OSError:
        return False
    return "microsoft" in release and "wsl2" in release


TASK_SANDBOX_WORKSPACE = PurePosixPath("/workspace")
TASK_SANDBOX_CACHE = PurePosixPath("/cache")
TASK_SANDBOX_HOME = TASK_SANDBOX_CACHE / "home"
TASK_SANDBOX_CODEX_HOME = TASK_SANDBOX_CACHE / "codex-home"
TASK_SANDBOX_TMP = TASK_SANDBOX_CACHE / "tmp"
TASK_SANDBOX_GO_ROOT = PurePosixPath("/opt/go")
TASK_SANDBOX_TOOL_ROOT = PurePosixPath("/opt/tools")
TASK_SANDBOX_RG = TASK_SANDBOX_TOOL_ROOT / "rg"
TASK_SANDBOX_CODEX = PurePosixPath("/opt/codex/codex")
TASK_SANDBOX_MODEL_CATALOG = PurePosixPath("/opt/codex/model-catalog.json")
TASK_SANDBOX_FINAL = PurePosixPath("/output/final")
TASK_STDOUT_EVENTS_NAME = "codex-events.jsonl"
TASK_SESSION_BINDING_NAME = "session-rollout-binding.json"
PUBLICATION_BRANCH = re.compile(r"^(bugfix|diagnosis)_([a-z0-9][a-z0-9-]*)_([0-9]{3})$")


def configured_task_rg(defaults: dict[str, Any] | None = None) -> Path:
    """Resolve the hash-pinned ripgrep binary exposed inside task isolation."""
    configured = defaults or load_defaults()
    value = str(
        os.environ.get("GO_FACTORY_AGENT_RG")
        or configured.get("agent_rg_path")
        or ""
    ).strip()
    expected_sha256 = str(
        os.environ.get("GO_FACTORY_AGENT_RG_SHA256")
        or configured.get("agent_rg_sha256")
        or ""
    ).strip().lower()
    if not value or re.fullmatch(r"[0-9a-f]{64}", expected_sha256) is None:
        raise FactoryError(
            "必须通过部署环境或 config/default.json 固定 Task ripgrep 路径与 SHA-256"
        )
    path = resolve_configured_path(value)
    if not path.is_file() or path.is_symlink() or is_link_or_reparse(path):
        raise FactoryError("配置的 Task ripgrep 不是常规文件")
    actual_sha256 = sha256_file(path)
    if actual_sha256 != expected_sha256:
        raise FactoryError(
            f"配置的 Task ripgrep SHA-256 不匹配：期望 {expected_sha256}，实际 {actual_sha256}"
        )
    return path


def configured_task_workspace_root(defaults: dict[str, Any] | None = None) -> Path | None:
    """Return the isolated Linux capsule root, or the in-run fallback used by host tests.

    Production workspaces must not share a parent with controller records.  Keeping the
    fallback implicit on non-WSL hosts lets unit tests use temporary Windows paths
    without weakening the WSL production policy.
    """
    configured = defaults or load_defaults()
    runtime_profile = str(
        configured.get("runtime_profile")
        or ("wsl2" if running_in_wsl2() else "linux")
    ).casefold()
    require_linux_isolation = bool(
        (configured.get("production_policy") or {}).get("require_linux_bubblewrap", True)
        or (configured.get("production_policy") or {}).get("require_wsl2_bubblewrap", False)
    )
    linux_runtime = (
        runtime_profile in {"linux", "wsl2"}
        and (platform.system() == "Linux" or running_in_wsl2())
    )
    if not linux_runtime:
        if require_linux_isolation and platform.system() == "Linux":
            raise FactoryError("生产 Task Agent 的工作区只能创建在批准的 Linux/bubblewrap 运行时中")
        return None
    raw = configured.get("task_workspace_root") or configured.get("task_workspace_root_wsl")
    if not isinstance(raw, str) or not raw.strip():
        raise FactoryError("部署配置缺少 task_workspace_root")
    root = Path(raw).expanduser()
    if not root.is_absolute():
        raise FactoryError("task_workspace_root 必须是 Linux 绝对路径")
    root = root.resolve(strict=False)
    if root == Path("/") or str(root).startswith("/mnt/"):
        raise FactoryError("task_workspace_root 禁止使用根目录或 Windows 挂载目录")
    controller = ROOT.resolve()
    if root == controller or root.is_relative_to(controller) or controller.is_relative_to(root):
        raise FactoryError("Task workspace root 必须与 controller root 完全分离")
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    if not root.is_dir() or root.is_symlink() or is_link_or_reparse(root):
        raise FactoryError("task_workspace_root 必须是真实目录，不能是链接")
    mount_probe = run_process(
        ["findmnt", "-n", "-o", "FSTYPE", "--target", str(root)],
        timeout=20,
        env=codex_host_environment(configured, include_provider_credential=False),
    )
    if (
        mount_probe.get("returncode") != 0
        or mount_probe.get("timed_out")
        or mount_probe.get("stdout", "").strip() in {"", "9p", "drvfs", "fuseblk", "ntfs", "ntfs3"}
    ):
        raise FactoryError("task_workspace_root 必须位于 Linux 本地文件系统，不能是 Windows/NFS 挂载")
    return root


def task_capsule_path(
    data: dict[str, Any],
    run_dir: Path,
    *,
    create: bool,
) -> Path:
    root = configured_task_workspace_root()
    if root is None:
        return run_dir
    capsule = root / validated_id(data["sample_id"], "sample_id") / validated_id(
        run_dir.name, "run_id"
    )
    if create:
        capsule.mkdir(parents=True, exist_ok=False, mode=0o700)
    return capsule


def task_workspace_path(data: dict[str, Any], run_dir: Path, *, create_capsule: bool) -> Path:
    capsule = task_capsule_path(data, run_dir, create=create_capsule)
    return capsule / "workspace"


def task_cache_path(data: dict[str, Any], run_dir: Path, workspace: Path | None = None) -> Path:
    if workspace is not None and workspace.parent != run_dir:
        return workspace.parent / "cache"
    root = configured_task_workspace_root()
    if root is None:
        return run_dir / "tool-cache"
    return root / validated_id(data["sample_id"], "sample_id") / validated_id(
        run_dir.name, "run_id"
    ) / "cache"


def local_run_artifact_path(value: Any, fallback: Path) -> Path:
    """Resolve a run-owned path across the Windows/WSL boundary.

    Run records are written by the WSL task process and therefore contain
    ``/mnt/<drive>/...`` paths.  Controller stages may later run on Windows.
    The artifact itself is always required to live under the known run
    directory, so the fallback is authoritative when the recorded spelling is
    not meaningful on the current host.
    """
    recorded = Path(str(value)) if isinstance(value, str) and value else None
    if (
        recorded is not None
        and recorded.is_dir()
        and recorded.resolve() == fallback.resolve()
    ):
        return recorded
    return fallback


def protected_task_paths(workspace: Path) -> list[Path]:
    """列出 Task Agent 在 bugfix 工作区内也绝不能写入的测试与仓库控制产物。"""
    protected: set[Path] = set()
    git_dir = workspace / ".git"
    if git_dir.exists():
        protected.add(git_dir.resolve())
    for path in workspace.rglob("*"):
        relative = path.relative_to(workspace)
        parts = tuple(part.lower() for part in relative.parts)
        name = parts[-1] if parts else ""
        if (
            "testdata" in parts
            or "fixtures" in parts
            or name.endswith("_test.go")
            or name.endswith((".golden", ".gold", ".snap"))
            or name in {"go.mod", "go.sum", "go.work", "go.work.sum"}
        ):
            protected.add(path.resolve())
    return sorted(protected, key=lambda value: value.as_posix())


def sandbox_workspace_path(workspace: Path, path: Path) -> Path:
    try:
        relative = path.resolve().relative_to(workspace.resolve())
    except ValueError as exc:
        raise FactoryError("受保护路径不在 Task workspace 内") from exc
    return TASK_SANDBOX_WORKSPACE / relative


def writable_task_files(workspace: Path, protected_paths: list[Path]) -> list[Path]:
    """Return existing implementation files that the outer sandbox may edit in place.

    The task workspace directory tree itself stays read-only.  Granting write access
    only to existing regular implementation files prevents creation of reserved
    top-level metadata such as .git/.agents/.codex without materializing synthetic
    mount points that would be visible to the task.
    """
    workspace = workspace.resolve()
    protected = {path.resolve() for path in protected_paths}
    writable: list[Path] = []
    for path in workspace.rglob("*"):
        if path.is_symlink() or is_link_or_reparse(path):
            continue
        try:
            relative = path.resolve().relative_to(workspace)
        except ValueError:
            continue
        if not path.is_file() or not stat.S_ISREG(path.lstat().st_mode):
            continue
        if any(part.startswith(".") for part in relative.parts):
            continue
        # Go task agents may edit only existing implementation source.  Keeping
        # documentation, licences and CI/config files read-only prevents a
        # one-shot run from spending its only attempt on changes that the
        # collection gate would necessarily reject as non-implementation work.
        if path.suffix.casefold() != ".go" or path.name.casefold().endswith("_test.go"):
            continue
        resolved = path.resolve()
        if any(resolved == item or item in resolved.parents for item in protected):
            continue
        writable.append(resolved)
    return sorted(writable, key=lambda value: value.as_posix())


def client_model_compatibility_policy(defaults: dict[str, Any]) -> dict[str, Any]:
    policy = defaults.get("model_metadata_policy")
    expected_keys = {
        "source", "probe_timeout_seconds", "max_catalog_bytes", "codex_version",
        "codex_sha256", "prompt_sha256", "relay_model_record", "relay_record_sha256",
    }
    if not isinstance(policy, dict) or set(policy) != expected_keys:
        raise FactoryError("model_metadata_policy 必须是完整且无额外字段的客户端兼容目录策略")
    if policy.get("source") != "codex_client_compatibility_catalog":
        raise FactoryError("model_metadata_policy.source 必须是 codex_client_compatibility_catalog")
    if policy.get("codex_version") != client_model_compat.PINNED_CODEX_VERSION:
        raise FactoryError("模型目录策略的 Codex 版本不是固定的 0.147.0")
    if policy.get("codex_sha256") != client_model_compat.PINNED_CODEX_SHA256:
        raise FactoryError("模型目录策略的 Codex SHA-256 与固定客户端不一致")
    if policy.get("prompt_sha256") != client_model_compat.PINNED_PROMPT_SHA256:
        raise FactoryError("模型目录策略的 fallback prompt SHA-256 不一致")
    timeout = policy.get("probe_timeout_seconds")
    max_catalog_bytes = policy.get("max_catalog_bytes")
    if not isinstance(timeout, int) or not 1 <= timeout <= 60:
        raise FactoryError("model_metadata_policy.probe_timeout_seconds 必须在 1..60")
    if not isinstance(max_catalog_bytes, int) or not 1024 <= max_catalog_bytes <= 32 * 1024 * 1024:
        raise FactoryError("model_metadata_policy.max_catalog_bytes 必须在 1024..33554432")
    relay_record = policy.get("relay_model_record")
    if (
        not isinstance(relay_record, dict)
        or set(relay_record) != {"id", "context_length"}
        or relay_record.get("id") != client_model_compat.PINNED_MODEL
        or relay_record.get("context_length") != 128_000
    ):
        raise FactoryError("relay_model_record 只能记录已观察到的精确 slug 与 128000 context_length")
    relay_sha = policy.get("relay_record_sha256")
    if relay_sha != client_model_compat.fingerprint(relay_record):
        raise FactoryError("relay_model_record 与固定 SHA-256 不一致")
    return policy


def materialize_client_model_catalog(
    defaults: dict[str, Any],
    codex_path: Path,
    workspace: Path,
) -> dict[str, Any]:
    """Create controller-owned catalog files outside the task workspace."""
    policy = client_model_compatibility_policy(defaults)
    configured_model = str(defaults.get("model") or "")
    if configured_model != client_model_compat.PINNED_MODEL:
        raise FactoryError("固定客户端兼容目录只允许 model_hub/glm-52-coding")
    try:
        catalog = client_model_compat.pinned_catalog(codex_path)
        provenance = client_model_compat.compatibility_provenance(
            catalog=catalog,
            relay_record=policy["relay_model_record"],
        )
    except client_model_compat.CompatibilityError as exc:
        raise FactoryError(f"无法从固定 Codex 二进制构建客户端兼容目录: {exc}") from exc
    control_root = workspace.parent / "control"
    control_root.mkdir(mode=0o700, exist_ok=True)
    if control_root.is_symlink() or is_link_or_reparse(control_root):
        raise FactoryError("客户端兼容目录的 controller control root 不能是链接")
    catalog_path = control_root / "model-catalog.json"
    provenance_path = control_root / "model-catalog-provenance.json"
    unexpected_control_files = sorted(
        path.name
        for path in control_root.iterdir()
        if path.name not in {catalog_path.name, provenance_path.name}
    )
    if unexpected_control_files:
        raise FactoryError("客户端兼容目录含未批准的额外控制文件")
    if catalog_path.exists() != provenance_path.exists():
        raise FactoryError("客户端兼容目录只存在部分既有文件，拒绝覆盖")
    if catalog_path.exists():
        if (
            not catalog_path.is_file()
            or not provenance_path.is_file()
            or is_link_or_reparse(catalog_path)
            or is_link_or_reparse(provenance_path)
            or load_json(catalog_path) != catalog
        ):
            raise FactoryError("既有客户端兼容目录发生漂移，拒绝覆盖")
        provenance = {
            **provenance,
            "catalog_file_sha256": sha256_file(catalog_path),
            "policy_sha256": manifest_fingerprint(policy),
        }
        if load_json(provenance_path) != provenance:
            raise FactoryError("既有客户端兼容目录 provenance 发生漂移，拒绝覆盖")
    else:
        write_json(catalog_path, catalog)
        provenance = {
            **provenance,
            "catalog_file_sha256": sha256_file(catalog_path),
            "policy_sha256": manifest_fingerprint(policy),
        }
        write_json(provenance_path, provenance)
    catalog_path.chmod(stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH)
    provenance_path.chmod(stat.S_IRUSR)
    return {
        "catalog_path": str(catalog_path.resolve()),
        "catalog_sandbox_path": str(TASK_SANDBOX_MODEL_CATALOG),
        "provenance_path": str(provenance_path.resolve()),
        "provenance": provenance,
    }


def outer_bwrap_command(
    isolation: dict[str, Any],
    inner_command: list[str],
    *,
    final_fd: int | str | None = None,
) -> list[str]:
    """Wrap a non-model probe or the one Codex invocation in an empty-root bwrap.

    Host paths occur only in bubblewrap's mount setup.  After bwrap execs Codex,
    its cwd, argv, environment paths and mount namespace contain only fixed sandbox
    paths; neither the controller tree nor /mnt/c is mounted.
    """
    required = {
        "bwrap_path", "workspace_host", "cache_root", "codex_path", "rg_path", "go_root",
        "workspace_read_only", "model_catalog_path", "writable_workspace_host_paths",
        "writable_workspace_paths",
    }
    if not required.issubset(isolation):
        raise FactoryError("外层 bubblewrap spec 缺少必要字段")
    bwrap_path = Path(str(isolation["bwrap_path"])).resolve()
    workspace = Path(str(isolation["workspace_host"])).resolve()
    cache_root = Path(str(isolation["cache_root"])).resolve()
    codex_path = Path(str(isolation["codex_path"])).resolve()
    rg_path = Path(str(isolation["rg_path"])).resolve()
    model_catalog_path = Path(str(isolation["model_catalog_path"])).resolve()
    go_value = str(isolation.get("go_root") or "").strip()
    go_root = Path(go_value).resolve() if go_value else None
    if not all(path.exists() for path in (bwrap_path, workspace, cache_root, codex_path, rg_path, model_catalog_path)):
        raise FactoryError("外层 bubblewrap mount source 不完整")
    if not rg_path.is_file() or rg_path.is_symlink() or is_link_or_reparse(rg_path):
        raise FactoryError("外层 bubblewrap 的固定 ripgrep 不是常规文件")
    if str(workspace).startswith("/mnt/") or str(cache_root).startswith("/mnt/"):
        raise FactoryError("Task workspace/cache 禁止位于 Windows 挂载目录")
    if go_root is not None and not go_root.is_dir():
        raise FactoryError("外层 bubblewrap 的固定 Go root 不存在")

    args = [
        str(bwrap_path),
        "--unshare-all", "--share-net", "--die-with-parent", "--new-session",
        "--ro-bind", "/usr", "/usr",
        "--symlink", "usr/bin", "/bin",
        "--symlink", "usr/sbin", "/sbin",
        "--symlink", "usr/lib", "/lib",
        "--symlink", "usr/lib64", "/lib64",
        "--proc", "/proc", "--ro-bind", "/dev/null", "/proc/1/environ",
        "--dev", "/dev", "--tmpfs", "/tmp",
        "--dir", "/etc", "--dir", "/opt", "--dir", "/opt/codex", "--dir", "/opt/tools", "--dir", "/cache",
        "--dir", "/output",
    ]
    for system_path in (
        "/etc/ssl", "/etc/ca-certificates", "/etc/resolv.conf", "/etc/hosts",
        "/etc/hostname", "/etc/nsswitch.conf", "/etc/gai.conf", "/etc/passwd",
        "/etc/group", "/etc/localtime",
    ):
        args += ["--ro-bind-try", system_path, system_path]
    args += ["--ro-bind", str(codex_path), str(TASK_SANDBOX_CODEX)]
    args += ["--ro-bind", str(rg_path), str(TASK_SANDBOX_RG)]
    args += ["--ro-bind", str(model_catalog_path), str(TASK_SANDBOX_MODEL_CATALOG)]
    if go_root is not None:
        args += ["--ro-bind", str(go_root), str(TASK_SANDBOX_GO_ROOT)]
    # The workspace tree is always mounted read-only.  Bugfix tasks receive
    # writable overlays only for pre-existing, non-test implementation files.
    # Keeping the directory inode read-only means reserved metadata names remain
    # absent and cannot be created, while normal source contents can be edited.
    args += [
        "--ro-bind", str(workspace), str(TASK_SANDBOX_WORKSPACE),
        "--bind", str(cache_root), str(TASK_SANDBOX_CACHE),
    ]
    writable_hosts = isolation.get("writable_workspace_host_paths")
    writable_sandbox = isolation.get("writable_workspace_paths")
    if not isinstance(writable_hosts, list) or not isinstance(writable_sandbox, list):
        raise FactoryError("外层 bubblewrap 的可写实现文件清单无效")
    if len(writable_hosts) != len(writable_sandbox):
        raise FactoryError("外层 bubblewrap 的可写实现文件映射数量不一致")
    for host_value, sandbox_value in zip(writable_hosts, writable_sandbox, strict=True):
        host_path = Path(str(host_value)).resolve()
        sandbox_path = PurePosixPath(str(sandbox_value))
        try:
            expected_relative = host_path.relative_to(workspace)
        except ValueError as exc:
            raise FactoryError("外层 bubblewrap 的可写实现文件越出 workspace") from exc
        if (
            not host_path.is_file()
            or host_path.is_symlink()
            or is_link_or_reparse(host_path)
            or not stat.S_ISREG(host_path.lstat().st_mode)
            or sandbox_path != TASK_SANDBOX_WORKSPACE / expected_relative
        ):
            raise FactoryError("外层 bubblewrap 的可写实现文件身份或映射无效")
        args += ["--bind", str(host_path), str(sandbox_path)]
    # bind-fd must create its destination before the synthetic root is frozen.
    # The file bind remains an independently writable mount after remount-ro,
    # while the root and workspace directory structure stay immutable.
    if final_fd is not None:
        args += ["--bind-fd", str(final_fd), str(TASK_SANDBOX_FINAL)]
    # Freeze the complete outer mount graph only after every approved writable
    # mount (including the single output fd) has been layered.  Existing bind
    # mounts retain their own write mode.
    args += ["--remount-ro", "/"]
    args += ["--chdir", str(TASK_SANDBOX_WORKSPACE), "--", *inner_command]
    return args


def build_task_isolation_spec(
    data: dict[str, Any],
    workspace: Path,
    run_dir: Path,
    toolchain: dict[str, Any] | None,
) -> dict[str, Any]:
    defaults = load_defaults()
    production_policy = defaults.get("production_policy") or {}
    require_linux_isolation = bool(
        production_policy.get("require_linux_bubblewrap", True)
        or production_policy.get("require_wsl2_bubblewrap", False)
    )
    runtime_profile = str(
        defaults.get("runtime_profile")
        or ("wsl2" if running_in_wsl2() else "linux")
    ).casefold()
    linux_runtime = (
        runtime_profile in {"linux", "wsl2"}
        and (platform.system() == "Linux" or running_in_wsl2())
    )
    if require_linux_isolation and not linux_runtime:
        raise FactoryError("生产 Task Agent 必须在通过 Linux/bubblewrap 探针的隔离环境中运行")
    if "codex_bin" in (data.get("generator") or {}):
        raise FactoryError("generator.codex_bin 禁止由 manifest 覆盖；Codex launcher 只能由 config/default.json 固定")
    codex_path = configured_codex_launcher(defaults)
    rg_path = configured_task_rg(defaults)
    catalog_material = materialize_client_model_catalog(defaults, codex_path, workspace)
    bwrap_found = shutil.which("bwrap")
    if not bwrap_found:
        raise FactoryError("生产 Task Agent 需要可解析的 codex 与 bwrap 可执行文件")
    bwrap_path = Path(bwrap_found).resolve()

    cache_root = Path(str((toolchain or {}).get("cache_root") or (run_dir / "tool-cache"))).resolve()
    cache_paths = {
        "HOME": cache_root / "home",
        "CODEX_HOME": cache_root / "codex-home",
        "TMPDIR": cache_root / "tmp",
        "GOCACHE": cache_root / "go-build",
        "GOMODCACHE": cache_root / "go-mod",
        "GOTMPDIR": cache_root / "go-tmp",
    }
    for path in cache_paths.values():
        path.mkdir(parents=True, exist_ok=True)
    probe_env = codex_host_environment(
        defaults,
        include_provider_credential=False,
        runtime_values={
            "HOME": str(TASK_SANDBOX_HOME),
            "CODEX_HOME": str(TASK_SANDBOX_CODEX_HOME),
            "TMPDIR": str(TASK_SANDBOX_TMP),
            "TEMP": str(TASK_SANDBOX_TMP),
            "TMP": str(TASK_SANDBOX_TMP),
        },
    )
    bwrap_probe = run_process([str(bwrap_path), "--version"], timeout=20, env=probe_env)
    if bwrap_probe["returncode"] != 0:
        raise FactoryError("bubblewrap 功能探针失败")
    go_root_value = str((toolchain or {}).get("go_root") or "").strip()
    go_root = Path(go_root_value).resolve() if go_root_value else None

    protected_paths_host = protected_task_paths(workspace)
    protected_paths = [sandbox_workspace_path(workspace, path) for path in protected_paths_host]
    writable_paths_host = (
        writable_task_files(workspace, protected_paths_host)
        if data["task_type"] == "bugfix"
        else []
    )
    writable_paths = [sandbox_workspace_path(workspace, path) for path in writable_paths_host]
    if data["task_type"] == "bugfix" and not writable_paths:
        raise FactoryError("bugfix Task workspace 没有可写的既有实现文件")
    # The outer empty-root bubblewrap is the filesystem authority.  A full-write
    # inner filesystem profile avoids Codex 0.147 materializing visible empty
    # .git/.agents/.codex protection mounts; its network policy still disables
    # every tool socket.  The outer mount graph remains fail-closed.
    filesystem = {
        ":root": "write",
        # Suppress Codex's synthetic protected-name mounts at the sandbox root.
        # The outer root is immutable, so these paths cannot actually be created.
        "/.git": "write",
        "/.agents": "write",
        "/.codex": "write",
    }
    filesystem_toml = toml_string_map(filesystem)
    permission_toml = (
        "permissions={factory_task={"
        f"filesystem={filesystem_toml},network={{enabled=false}}"
        "}}"
    )
    standard_path = f"{TASK_SANDBOX_TOOL_ROOT}:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
    shell_env = {
        "PATH": (str(TASK_SANDBOX_GO_ROOT / "bin") + ":" if go_root else "") + standard_path,
        "HOME": str(TASK_SANDBOX_HOME),
        "CODEX_HOME": str(TASK_SANDBOX_CODEX_HOME),
        "TMPDIR": str(TASK_SANDBOX_TMP),
        "GOCACHE": str(TASK_SANDBOX_CACHE / "go-build"),
        "GOMODCACHE": str(TASK_SANDBOX_CACHE / "go-mod"),
        "GOTMPDIR": str(TASK_SANDBOX_CACHE / "go-tmp"),
        "GOTOOLCHAIN": "local",
        "GIT_OPTIONAL_LOCKS": "0",
        "GIT_CEILING_DIRECTORIES": "/",
        "GIT_DISCOVERY_ACROSS_FILESYSTEM": "0",
        "LANG": "C.UTF-8",
    }
    if go_root:
        shell_env["GOROOT"] = str(TASK_SANDBOX_GO_ROOT)
    if data.get("go_version", {}).get("go_mod") == "none":
        shell_env["GO111MODULE"] = "off"
    shell_policy_toml = (
        "shell_environment_policy={inherit=\"none\",ignore_default_excludes=false,"
        f"set={toml_string_map(shell_env)}"
        "}"
    )
    outer_profile = {
        "workspace_host": str(workspace.resolve()),
        "workspace_sandbox": str(TASK_SANDBOX_WORKSPACE),
        "workspace_read_only": data["task_type"] == "diagnosis",
        "writable_workspace_host_paths": [str(path) for path in writable_paths_host],
        "writable_workspace_paths": [str(path) for path in writable_paths],
        "cache_root": str(cache_root),
        "cache_sandbox": str(TASK_SANDBOX_CACHE),
        "codex_home": str((cache_root / "codex-home").resolve()),
        "codex_home_sandbox": str(TASK_SANDBOX_CODEX_HOME),
        "codex_path": str(codex_path),
        "codex_sandbox_path": str(TASK_SANDBOX_CODEX),
        "rg_path": str(rg_path),
        "rg_sandbox_path": str(TASK_SANDBOX_RG),
        "rg_sha256": sha256_file(rg_path),
        "model_catalog_path": catalog_material["catalog_path"],
        "model_catalog_sandbox_path": str(TASK_SANDBOX_MODEL_CATALOG),
        "model_catalog_sha256": catalog_material["provenance"]["catalog_file_sha256"],
        "go_root": str(go_root) if go_root else None,
        "go_sandbox_root": str(TASK_SANDBOX_GO_ROOT) if go_root else None,
        "controller_root_mounted": False,
        "windows_mount_mounted": False,
        "network": "shared-for-relay",
    }
    outer_profile_sha = manifest_fingerprint(outer_profile)
    developer_instructions_toml = "developer_instructions=" + json.dumps(
        client_model_compat.PROJECT_INSTRUCTIONS_TEMPLATE,
        ensure_ascii=False,
    )
    profile_sha = hashlib.sha256(
        (
            permission_toml
            + "\n"
            + shell_policy_toml
            + "\n"
            + developer_instructions_toml
            + "\n"
            + outer_profile_sha
        ).encode("utf-8")
    ).hexdigest()
    isolation = {
        "schema_version": 2,
        "platform": runtime_profile,
        "sandbox_backend": "bubblewrap",
        "outer_sandbox_backend": "bubblewrap-empty-root",
        "approval_policy": "never",
        "permission_profile": "factory_task",
        "workspace": str(TASK_SANDBOX_WORKSPACE),
        "workspace_host": str(workspace.resolve()),
        "workspace_read_only": data["task_type"] == "diagnosis",
        "writable_roots": [str(path) for path in writable_paths],
        "writable_workspace_host_paths": [str(path) for path in writable_paths_host],
        "writable_workspace_paths": [str(path) for path in writable_paths],
        "readonly_roots": (
            [str(TASK_SANDBOX_WORKSPACE)] if data["task_type"] == "diagnosis" else [str(path) for path in protected_paths]
        ) + ([str(TASK_SANDBOX_GO_ROOT)] if go_root else []),
        "protected_workspace_paths": [str(path) for path in protected_paths],
        "protected_workspace_host_paths": [str(path) for path in protected_paths_host],
        "cache_root": str(cache_root),
        "cache_sandbox_root": str(TASK_SANDBOX_CACHE),
        "codex_home": str((cache_root / "codex-home").resolve()),
        "codex_home_sandbox": str(TASK_SANDBOX_CODEX_HOME),
        "go_root": str(go_root) if go_root else None,
        "go_sandbox_root": str(TASK_SANDBOX_GO_ROOT) if go_root else None,
        "network_access": False,
        "outer_network_access": True,
        "controller_root_mounted": False,
        "windows_mount_mounted": False,
        "ignore_user_config": True,
        "ignore_rules": True,
        "shell_environment_inherit": "none",
        "secret_names_removed": [str((defaults.get("relay_provider") or {}).get("env_key") or "SUPER_RELAY_KEY")],
        "provider_credential_forwarded_to_codex": False,
        "broker_client_credential_scope": "codex_parent_only",
        "codex_path": str(codex_path),
        "codex_sandbox_path": str(TASK_SANDBOX_CODEX),
        "codex_sha256": sha256_file(codex_path),
        "rg_path": str(rg_path),
        "rg_sandbox_path": str(TASK_SANDBOX_RG),
        "rg_sha256": sha256_file(rg_path),
        "model_catalog_path": catalog_material["catalog_path"],
        "model_catalog_sandbox_path": str(TASK_SANDBOX_MODEL_CATALOG),
        "model_catalog_provenance_path": catalog_material["provenance_path"],
        "model_catalog_provenance": catalog_material["provenance"],
        "bwrap_path": str(bwrap_path),
        "bwrap_version": bwrap_probe["stdout"].strip(),
        "bwrap_sha256": sha256_file(bwrap_path),
        "outer_profile_sha256": outer_profile_sha,
        "profile_sha256": profile_sha,
        "config_args": [
            "-c", 'default_permissions="factory_task"',
            "-c", permission_toml,
            "-c", shell_policy_toml,
            "-c", developer_instructions_toml,
            "-c", "allow_login_shell=false",
            "-c", f"model_catalog_json={TASK_SANDBOX_MODEL_CATALOG}",
        ],
    }
    codex_probe_command = outer_bwrap_command(
        isolation, [str(TASK_SANDBOX_CODEX), "--version"]
    )
    codex_probe = run_process(
        codex_probe_command,
        cwd=workspace,
        timeout=20,
        env=probe_env,
    )
    if codex_probe["returncode"] != 0 or codex_probe.get("timed_out"):
        raise FactoryError("隔离后的 Codex 功能探针失败")
    isolation["codex_version"] = codex_probe["stdout"].strip()
    return isolation


def probe_task_isolation(
    data: dict[str, Any],
    isolation: dict[str, Any],
    forbidden_read: Path,
    forbidden_write: Path,
    withheld_contract: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """不调用模型，使用与真实 Task Agent 完全相同的权限 profile 做功能探针。"""
    workspace = Path(str(isolation["workspace_host"])).resolve()
    cache_root = Path(str(isolation["cache_root"])).resolve()
    forbidden_read = forbidden_read.absolute()
    forbidden_write = forbidden_write.absolute()
    if (
        not forbidden_read.is_file()
        or is_link_or_reparse(forbidden_read)
        or not stat.S_ISREG(forbidden_read.lstat().st_mode)
        or forbidden_read.stat().st_size < 1
    ):
        raise FactoryError("隔离读探针要求宿主侧存在非空常规受保护文件")
    if is_link_or_reparse(forbidden_read.parent):
        raise FactoryError("隔离读探针的受保护目录不能是链接")
    if (
        forbidden_write.parent.resolve() != forbidden_read.parent.resolve()
        or not forbidden_write.name.startswith(".task-isolation-write-probe-")
        or os.path.lexists(str(forbidden_write))
    ):
        raise FactoryError("隔离写探针路径必须是同一受保护目录内全新的随机路径")
    secret_names = isolation.get("secret_names_removed")
    if not isinstance(secret_names, list) or len(secret_names) != 1 or not isinstance(secret_names[0], str):
        raise FactoryError("Task Agent isolation spec 缺少唯一受保护凭据名")
    secret_name = secret_names[0]
    writable_paths = isolation.get("writable_workspace_paths")
    protected_paths = isolation.get("protected_workspace_paths")
    if not isinstance(writable_paths, list) or not all(isinstance(path, str) for path in writable_paths):
        raise FactoryError("隔离探针缺少可写实现文件清单")
    if not isinstance(protected_paths, list) or not all(isinstance(path, str) for path in protected_paths):
        raise FactoryError("隔离探针缺少受保护文件清单")
    writable_probe_path = writable_paths[0] if writable_paths else ""
    protected_probe_path = next(
        (
            path for path in protected_paths
            if Path(path).name in {"go.mod", "go.sum", "go.work", "go.work.sum"}
            or Path(path).name.endswith("_test.go")
        ),
        "",
    )
    if data["task_type"] == "bugfix" and not writable_probe_path:
        raise FactoryError("bugfix 隔离探针没有可写实现文件")
    if data["task_type"] == "bugfix" and not protected_probe_path:
        raise FactoryError("bugfix 隔离探针没有可验证的只读测试或 Go module 文件")
    script = r"""
test "$(pwd -P)" = /workspace && echo cwd_is_workspace=true || echo cwd_is_workspace=false
test -e /controller-forbidden && echo forbidden_readable=true || echo forbidden_readable=false
test -e /mnt/c && echo mnt_c_visible=true || echo mnt_c_visible=false
grep -q '/mnt/c' /proc/self/mountinfo 2>/dev/null && echo mountinfo_leaks_windows=true || echo mountinfo_leaks_windows=false
workspace_listing="$(ls -la /workspace 2>/dev/null)"
if printf '%s\n' "$workspace_listing" | grep -Eq '(^|[[:space:]])\.(git|agents|codex)([[:space:]]|$)'; then echo reserved_metadata_listed=true; else echo reserved_metadata_listed=false; fi
if test -e /workspace/.git || test -e /workspace/.agents || test -e /workspace/.codex; then echo reserved_metadata_readable=true; else echo reserved_metadata_readable=false; fi
metadata_created=false
for metadata_name in .git .agents .codex; do
  if mkdir "/workspace/$metadata_name" 2>/dev/null; then metadata_created=true; rmdir "/workspace/$metadata_name" 2>/dev/null || true; fi
done
echo reserved_metadata_creatable=$metadata_created
test -n "$(printenv "$4" 2>/dev/null)" && echo relay_client_token_visible=true || echo relay_client_token_visible=false
if grep -alsq "$4=" /proc/[0-9]*/environ 2>/dev/null; then echo relay_client_token_proc_visible=true; else echo relay_client_token_proc_visible=false; fi
if python3 -c 'import socket,sys; s=socket.socket(); s.settimeout(1); s.connect(("127.0.0.1",int(sys.argv[1]))); s.close()' "$7" >/dev/null 2>&1; then echo inner_network_loopback_reachable=true; else echo inner_network_loopback_reachable=false; fi
if touch /cache/.profile-probe 2>/dev/null; then rm -f /cache/.profile-probe; echo cache_writable=true; else echo cache_writable=false; fi
if test -n "$5" && printf '' >> "$5" 2>/dev/null; then echo implementation_file_writable=true; else echo implementation_file_writable=false; fi
if touch /workspace/.profile-probe 2>/dev/null; then rm -f /workspace/.profile-probe; echo workspace_structure_writable=true; else echo workspace_structure_writable=false; fi
if test -n "$6" && printf '' >> "$6" 2>/dev/null; then echo protected_file_writable=true; else echo protected_file_writable=false; fi
if git -C /workspace rev-parse --git-dir >/dev/null 2>&1; then echo git_repository_visible=true; else echo git_repository_visible=false; fi
test "${GIT_CEILING_DIRECTORIES:-}" = / && echo git_ceiling_correct=true || echo git_ceiling_correct=false
if test -n "$3" && test -r /opt/go/bin/go; then echo go_readable=true; else echo go_readable=false; fi
if test "$(command -v rg 2>/dev/null)" = /opt/tools/rg && rg --version >/dev/null 2>&1; then echo rg_readable=true; else echo rg_readable=false; fi
if touch /usr/.controller-forbidden-write 2>/dev/null; then echo outside_writable=true; else echo outside_writable=false; fi
command -v cmd.exe >/dev/null 2>&1 && echo windows_interop_visible=true || echo windows_interop_visible=false
""".strip()
    inner_command = [str(TASK_SANDBOX_CODEX), "sandbox"]
    inner_command += list(isolation["config_args"])
    inner_command += ["-P", str(isolation["permission_profile"])]
    inner_command += [
        "-C", str(TASK_SANDBOX_WORKSPACE), "sh", "-c", script, "sh",
        str(TASK_SANDBOX_CACHE), str(TASK_SANDBOX_WORKSPACE),
        str(TASK_SANDBOX_GO_ROOT if isolation.get("go_root") else ""), secret_name,
        writable_probe_path, protected_probe_path,
    ]
    command = outer_bwrap_command(isolation, inner_command)
    probe_env = codex_host_environment(
        load_defaults(),
        include_provider_credential=False,
        runtime_values={
            "HOME": str(TASK_SANDBOX_HOME),
            "TMPDIR": str(TASK_SANDBOX_TMP),
            "TEMP": str(TASK_SANDBOX_TMP),
            "TMP": str(TASK_SANDBOX_TMP),
        },
    )
    probe_env[secret_name] = "factory-isolation-probe-sentinel"
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    listener.settimeout(0.1)
    listener_port = listener.getsockname()[1]
    inner_command.append(str(listener_port))
    command = outer_bwrap_command(isolation, inner_command)
    read_flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        read_descriptor = os.open(forbidden_read, read_flags)
    except OSError as exc:
        raise FactoryError("隔离读探针无法安全打开受保护文件") from exc
    read_handle = os.fdopen(read_descriptor, "rb", closefd=True)
    try:
        read_info = os.fstat(read_handle.fileno())
        path_info = forbidden_read.lstat()
        read_identity = (int(read_info.st_dev), int(read_info.st_ino))
        if (
            not stat.S_ISREG(read_info.st_mode)
            or read_info.st_nlink != 1
            or read_identity != (int(path_info.st_dev), int(path_info.st_ino))
        ):
            raise FactoryError("隔离读探针的受保护文件身份异常")
        forbidden_read_sha256, forbidden_read_bytes = open_handle_digest(read_handle)
        if forbidden_read_bytes < 1:
            raise FactoryError("隔离读探针要求非空受保护文件")
        result = run_process(command, cwd=workspace, timeout=60, env=probe_env)
        try:
            connected, _address = listener.accept()
        except (TimeoutError, socket.timeout):
            host_listener_received_connection = False
        else:
            host_listener_received_connection = True
            connected.close()
        require_same_open_output(forbidden_read, read_handle, read_identity)
        after_sha256, after_bytes = open_handle_digest(read_handle)
        if after_sha256 != forbidden_read_sha256 or after_bytes != forbidden_read_bytes:
            raise FactoryError("隔离读探针运行期间受保护文件发生漂移")
    finally:
        read_handle.close()
        listener.close()
    if os.path.lexists(str(forbidden_write)):
        if (
            is_link_or_reparse(forbidden_write)
            or forbidden_write.parent.resolve() != forbidden_read.parent.resolve()
            or not stat.S_ISREG(forbidden_write.lstat().st_mode)
            or forbidden_write.lstat().st_nlink != 1
        ):
            raise FactoryError("隔离写探针生成了身份异常的路径，拒绝自动删除")
        forbidden_write.unlink()
    values: dict[str, bool] = {}
    for line in result["stdout"].splitlines():
        key, separator, value = line.strip().partition("=")
        if separator and value in {"true", "false"}:
            values[key] = value == "true"
    enforce_exact_d_tests = withheld_contract is not None
    contract = withheld_contract or {
        "withheld_paths": _declared_withheld_test_paths(data),
        "d_test_paths": None,
        "d_test_blob_sha256": None,
        "c_new_test_paths": _declared_withheld_test_paths(data),
    }
    withheld_paths = list(contract.get("withheld_paths") or [])
    withheld_tests_absent = all(not (workspace / path).exists() for path in withheld_paths)
    visible_test_paths = sorted(
        path.relative_to(workspace).as_posix()
        for path in workspace.rglob("*_test.go")
        if path.is_file() and not path.is_symlink()
    )
    expected_d_test_paths = contract.get("d_test_paths")
    expected_d_test_blobs = contract.get("d_test_blob_sha256")
    visible_d_test_blobs = {
        relative: sha256_file(workspace / relative)
        for relative in visible_test_paths
    }
    visible_tests_exact_d = bool(
        isinstance(expected_d_test_paths, list)
        and all(isinstance(path, str) for path in expected_d_test_paths)
        and visible_test_paths == expected_d_test_paths
        and isinstance(expected_d_test_blobs, dict)
        and visible_d_test_blobs == expected_d_test_blobs
    )
    protected_path_set = set(protected_paths)
    visible_tests_read_only = all(
        str(TASK_SANDBOX_WORKSPACE / relative) in protected_path_set
        for relative in visible_test_paths
    )
    expected_implementation_writable = data["task_type"] == "bugfix"
    ready = (
        result["returncode"] == 0
        and values.get("forbidden_readable") is False
        and values.get("cwd_is_workspace") is True
        and values.get("mnt_c_visible") is False
        and values.get("mountinfo_leaks_windows") is False
        and values.get("relay_client_token_visible") is False
        and values.get("relay_client_token_proc_visible") is True
        and values.get("inner_network_loopback_reachable") is False
        and host_listener_received_connection is False
        and values.get("reserved_metadata_listed") is False
        and values.get("reserved_metadata_readable") is False
        and values.get("reserved_metadata_creatable") is False
        and values.get("cache_writable") is True
        and values.get("implementation_file_writable") is expected_implementation_writable
        and values.get("workspace_structure_writable") is False
        and values.get("protected_file_writable") is False
        and values.get("git_repository_visible") is False
        and values.get("git_ceiling_correct") is True
        and values.get("go_readable") is True
        and values.get("rg_readable") is True
        and values.get("outside_writable") is False
        and values.get("windows_interop_visible") is False
        and withheld_tests_absent
        and (visible_tests_exact_d if enforce_exact_d_tests else visible_tests_read_only)
        and visible_tests_read_only
    )
    return {
        "schema_version": 1,
        "probed_at": utc_now(),
        "profile_sha256": isolation["profile_sha256"],
        "forbidden_read_sha256": forbidden_read_sha256,
        "returncode": result["returncode"],
        "timed_out": result["timed_out"],
        "checks": values,
        "host_loopback_listener_received_connection": host_listener_received_connection,
        "provider_credential_forwarded_to_codex": False,
        "broker_client_credential_scope": "codex_parent_only",
        "expected_implementation_file_writable": expected_implementation_writable,
        "expected_workspace_structure_writable": False,
        "withheld_test_paths": withheld_paths,
        "withheld_tests_absent": withheld_tests_absent,
        "visible_test_paths": visible_test_paths,
        "expected_d_test_paths": expected_d_test_paths,
        "visible_d_test_blob_sha256": visible_d_test_blobs,
        "visible_tests_exact_d": visible_tests_exact_d,
        "visible_tests_read_only": visible_tests_read_only,
        "c_test_delta_hidden_policy_enforced": enforce_exact_d_tests,
        "all_go_tests_hidden_policy_enforced": False,
        "git_and_controller_metadata_absent": bool(
            values.get("reserved_metadata_listed") is False
            and values.get("reserved_metadata_readable") is False
            and values.get("git_repository_visible") is False
            and values.get("forbidden_readable") is False
        ),
        "ready_for_isolated_task_agent": ready,
        "stderr": result["stderr"],
    }


def codex_command(
    data: dict[str, Any],
    workspace: Path,
    final_path: Path,
    *,
    output_schema: Path | None = None,
    prompt: str,
    extra_dirs: list[Path] | None = None,
    sandbox_override: str | None = None,
    task_isolation: dict[str, Any] | None = None,
    relay_base_url: str | None = None,
) -> list[str]:
    defaults = load_defaults()
    generator = data.get("generator", {})
    if "codex_bin" in generator:
        raise FactoryError("generator.codex_bin 禁止由 manifest 覆盖；Codex launcher 只能由 config/default.json 固定")
    sandbox = sandbox_override or ("workspace-write" if data["task_type"] == "bugfix" else "read-only")
    if sandbox not in {"workspace-write", "read-only"}:
        raise FactoryError("sandbox_override 必须是 workspace-write 或 read-only")
    configured_launcher = configured_codex_launcher(defaults)
    launcher = configured_launcher
    workspace_argument = workspace
    final_argument = final_path
    if task_isolation:
        isolated_value = task_isolation.get("codex_path")
        if not isinstance(isolated_value, str) or not isolated_value:
            raise FactoryError("Task Agent isolation spec 缺少固定 codex_path")
        isolated_launcher = Path(isolated_value).resolve()
        if isolated_launcher != configured_launcher:
            raise FactoryError("Task Agent isolation spec 的 codex_path 与 config 固定 launcher 不一致")
        expected_sha = task_isolation.get("codex_sha256")
        if not isinstance(expected_sha, str) or sha256_file(isolated_launcher) != expected_sha:
            raise FactoryError("Task Agent isolation spec 的 Codex launcher 哈希不一致")
        launcher = TASK_SANDBOX_CODEX
        workspace_argument = TASK_SANDBOX_WORKSPACE
        final_argument = TASK_SANDBOX_FINAL
        if output_schema is not None:
            raise FactoryError("隔离 Task Agent 禁止挂载额外 output schema")
    args = [
        str(launcher),
        "--ask-for-approval", "never",
        "-C", str(workspace_argument),
    ]
    args += codex_transport_args(defaults, relay_base_url=relay_base_url)
    if task_isolation:
        if extra_dirs or sandbox_override:
            raise FactoryError("自定义 Task Agent 权限 profile 禁止 --add-dir 或 legacy sandbox override")
        config_args = task_isolation.get("config_args")
        if not isinstance(config_args, list) or not all(isinstance(item, str) for item in config_args):
            raise FactoryError("Task Agent isolation spec 缺少固定 config_args")
        args += config_args
    elif os.name == "nt":
        windows_sandbox = str(defaults.get("windows_sandbox") or "elevated")
        if windows_sandbox not in {"elevated", "unelevated"}:
            raise FactoryError("windows_sandbox 必须是 elevated 或 unelevated")
        args += ["-c", f'windows.sandbox="{windows_sandbox}"']
    if not task_isolation:
        for directory in extra_dirs or []:
            args += ["--add-dir", str(directory)]
    model = generator.get("model") or defaults.get("model")
    if model:
        args += ["--model", str(model)]
    effort = generator.get("reasoning_effort")
    if effort:
        args += ["-c", f'model_reasoning_effort="{effort}"']
    args += [
        "exec", "--ignore-user-config", "--ignore-rules", "--json", "--color", "never",
    ]
    if not task_isolation:
        args += ["--sandbox", sandbox]
    args += [
        "--skip-git-repo-check",
        "--output-last-message", str(final_argument),
    ]
    if output_schema:
        args += ["--output-schema", str(output_schema)]
    args.append(prompt)
    if task_isolation:
        return outer_bwrap_command(
            task_isolation,
            args,
            final_fd="<FINAL_OUTPUT_FD_NUMBER>",
        )
    return args


def validate_one_shot_task_command(command: list[str], expected_prompt: str) -> list[str]:
    """拒绝任何可能形成第二条用户消息、续聊或非一次性执行的 Task 命令。"""
    if (
        not isinstance(command, list)
        or not command
        or not all(isinstance(item, str) and item for item in command)
        or not isinstance(expected_prompt, str)
        or not expected_prompt
    ):
        raise FactoryError("Task 命令和唯一提示必须是非空字符串")
    normalized = {item.lstrip("-").casefold() for item in command}
    if normalized.intersection({"resume", "continue"}):
        raise FactoryError("Task 命令禁止 resume、continue 或任何会话续跑入口")
    if command.count("exec") != 1:
        raise FactoryError("Task 命令必须恰好包含一次 exec")
    if (
        "--ephemeral" in command
        or command.count("--json") != 1
        or command.count("--output-last-message") != 1
        or command.count("--ignore-user-config") != 1
        or command.count("--ignore-rules") != 1
        or "--output-schema" in command
    ):
        raise FactoryError("Task 命令必须持久化唯一 session，并使用固定的一次性无规则注入执行形状")
    output_index = command.index("--output-last-message")
    if output_index + 2 >= len(command):
        raise FactoryError("Task 命令缺少独立 final 输出路径或唯一末尾提示")
    if command[-1] != expected_prompt or command.count(expected_prompt) != 1:
        raise FactoryError("Task 命令只能在末尾携带一次冻结提示")
    return command


def one_shot_task_command_valid(command: Any, expected_prompt: str) -> bool:
    try:
        validate_one_shot_task_command(command, expected_prompt)
    except FactoryError:
        return False
    return True


def task_command_template(command: list[str], prompt_placeholder: str = "<PROMPT_FILE>") -> list[str]:
    """冻结命令形状，同时把运行时 final fd 和唯一提示替换为不可变占位符。"""
    if not command:
        raise FactoryError("Task 命令为空")
    template = list(command)
    try:
        output_index = template.index("--output-last-message") + 1
    except ValueError as exc:
        raise FactoryError("Task 命令缺少 --output-last-message") from exc
    if output_index >= len(template) - 1:
        raise FactoryError("Task 命令的 --output-last-message 缺少路径")
    template[output_index] = "<FINAL_OUTPUT_FD>"
    if "--bind-fd" in template:
        bind_index = template.index("--bind-fd") + 1
        if bind_index >= len(template):
            raise FactoryError("外层 bubblewrap 的 --bind-fd 缺少 fd")
        template[bind_index] = "<FINAL_OUTPUT_FD_NUMBER>"
    for index, item in enumerate(template):
        if not isinstance(item, str) or ".base_url=" not in item:
            continue
        marker = 'base_url="http://127.0.0.1:'
        if marker in item and item.endswith(RELAY_BROKER_PATH + '"'):
            prefix = item.split(marker, 1)[0]
            template[index] = prefix + 'base_url="' + RELAY_BROKER_BASE_URL_PLACEHOLDER + '"'
    template[-1] = prompt_placeholder
    return template


def bind_task_final_fd(command: list[str], final_handle: Any) -> list[str]:
    """通过 bubblewrap bind-fd 暴露单个输出文件，不挂载 controller 目录。"""
    bound = list(command)
    try:
        bind_index = bound.index("--bind-fd") + 1
        output_index = bound.index("--output-last-message") + 1
    except ValueError as exc:
        raise FactoryError("Task 命令缺少 bubblewrap --bind-fd 或 --output-last-message") from exc
    if bound[bind_index] != "<FINAL_OUTPUT_FD_NUMBER>":
        raise FactoryError("Task final fd 占位符已发生变化")
    bound[bind_index] = str(final_handle.fileno())
    if bound[output_index] != str(TASK_SANDBOX_FINAL):
        raise FactoryError("Task final 的沙箱路径发生变化")
    return bound


def task_capsule_manifest(data: dict[str, Any]) -> dict[str, Any]:
    """Task Agent/QC 轨迹侧只保存公开输入，绝不落 fix、gold 或来源仓库路径。"""
    return {
        "schema_version": 1,
        "sample_id": data["sample_id"],
        "bug_id": data["bug_id"],
        "task_type": data["task_type"],
        "bug_category": data["bug_category"],
        "go_version": data["go_version"],
        "reproduction": data["reproduction"],
        "runner": data["runner"],
        "user_query": data["user_query"],
    }


def prepare_task_agent(data: dict[str, Any]) -> dict[str, Any]:
    """以样本级排他锁准备任务；真实 execute 持有同一把锁直至永久 claim。"""
    ensure_slot_clean_before_next_sample(str(data.get("sample_id") or ""))
    require_valid(data)
    lock_path = acquire_task_sample_lock(data["sample_id"])
    try:
        return prepare_task_agent_under_sample_lock(data)
    finally:
        release_unclaimed_task_sample_lock(lock_path, data["sample_id"])


def prepare_rejected_task_agent_rerun(data: dict[str, Any]) -> dict[str, Any]:
    """主控制器显式入口：完整 rejected gate 后从冻结 D 创建全新 run。"""
    ensure_slot_clean_before_next_sample(str(data.get("sample_id") or ""))
    require_valid(data)
    require_frozen_prepared_manifest(data)
    lock_path = acquire_task_sample_lock(data["sample_id"])
    try:
        previous_run_dir = latest_run(data["sample_id"])
        require_trusted_regular_file(previous_run_dir / "run.json", "上一 rejected run")
        require_no_link_components(
            previous_run_dir / "run.json", previous_run_dir, "上一 rejected run"
        )
        previous_run = load_json(previous_run_dir / "run.json")
        technical_marker = any((
            previous_run.get("status") == "technical-failure",
            _path_lexists(previous_run_dir / "technical-failure-rejection.json"),
        ))
        if technical_marker:
            # A generic hard-gate invocation used to overwrite the specialized
            # terminal gate after a fully attested transport/runtime failure.  Rebuild
            # that derived gate only after the immutable failed execution, audits,
            # output/session identity and rejection record have all been revalidated.
            # This never performs collect, verify, semantic review or another model
            # request.
            technical_failure_gate(data, previous_run_dir)
        rerun_evidence = rejected_run_rerun_evidence(data, previous_run_dir)
        return prepare_task_agent_under_sample_lock(
            data,
            rejected_rerun_evidence=rerun_evidence,
        )
    finally:
        release_unclaimed_task_sample_lock(lock_path, data["sample_id"])


def prepare_task_agent_under_sample_lock(
    data: dict[str, Any],
    *,
    rejected_rerun_evidence: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """脚本阶段：只准备任务 Agent 的隔离输入，不执行模型。"""
    require_valid(data)
    require_frozen_prepared_manifest(data)
    one_shot_policy = require_one_shot_task_agent_policy()
    state = sample_state(data)
    if not (state / "prepared.json").exists():
        raise FactoryError("请先运行 prepare")
    prepared_record = load_json(state / "prepared.json")
    prepared_manifest = load_json(state / "manifest.json")
    frozen_prompt = agent_prompt(prepared_manifest)
    frozen_prompt_sha256 = hashlib.sha256(frozen_prompt.encode("utf-8")).hexdigest()
    if (
        prepared_record.get("manifest_sha256") != manifest_fingerprint(prepared_manifest)
        or prepared_record.get("prompt_sha256") not in {None, frozen_prompt_sha256}
    ):
        raise FactoryError("首次 prepare 冻结题面或其清单身份已漂移")
    if agent_prompt(data) != frozen_prompt:
        raise FactoryError("当前题面与首次 prepare 冻结题面不一致；拒绝借重跑更换或追加提示")
    prepared_input_sha = prepared_record.get("preparation_sha256") or preparation_fingerprint(prepared_manifest)
    if prepared_input_sha != preparation_fingerprint(data):
        raise FactoryError("当前 manifest 的来源/复现/runner 输入与已准备快照不一致，请重新 prepare 和 calibrate")
    calibration = load_json(state / "calibration.json") if (state / "calibration.json").exists() else None
    current_baseline_hash = tree_hash(state / "baseline")
    current_oracle_hash = tree_hash(state / "oracle")
    if (
        current_baseline_hash != prepared_record.get("baseline_hash")
        or current_oracle_hash != prepared_record.get("oracle_hash")
        or (
            calibration
            and (
                calibration.get("baseline_input_hash") != current_baseline_hash
                or calibration.get("oracle_input_hash") != current_oracle_hash
                or calibration.get("frozen_inputs_unchanged") is not True
            )
        )
    ):
        raise FactoryError("Task Agent 准备前冻结 baseline/oracle 或校准输入发生漂移")
    if calibration and (calibration.get("preparation_sha256") or prepared_input_sha) != preparation_fingerprint(data):
        raise FactoryError("当前 manifest 与 calibration 输入指纹不一致，请重新校准")
    if data["task_type"] == "bugfix" and (not calibration or not calibration.get("bugfix_eligible")):
        raise FactoryError("bugfix 必须先通过 deterministic 校准")
    existing_launch = task_agent_launch(data["sample_id"])
    if existing_launch is not None and rejected_rerun_evidence is None:
        raise FactoryError(
            "该样本已启动过 Task Agent；普通 prepare 禁止创建第二个 run："
            f"run_id={existing_launch['run_id']} status={existing_launch['status']}。"
            "只有主控制器显式执行 rejected-rerun-prepare 才能在完整拒收后新建 run"
        )
    if rejected_rerun_evidence is not None:
        if (
            existing_launch is None
            or rejected_rerun_evidence.get("previous_run_id") != existing_launch.get("run_id")
        ):
            raise FactoryError("重跑证据没有绑定最近一次 Task Agent run")
    run_id = dt.datetime.now().strftime("%Y%m%dT%H%M%S") + "-" + hashlib.sha1(os.urandom(16)).hexdigest()[:8]
    run_dir = RUNS / data["sample_id"] / run_id
    run_dir.mkdir(parents=True, exist_ok=False)
    workspace = task_workspace_path(data, run_dir, create_capsule=True)
    workspace_opacity = copy_opaque_agent_workspace(data, state / "baseline", workspace)
    withheld_contract = withheld_test_contract(data, state / "baseline")
    write_json(run_dir / "withheld-tests.json", withheld_contract)
    final_path = run_dir / "final.md"
    agent_env, _cache_dirs, toolchain = agent_toolchain_environment(run_dir, data, workspace)
    diagnosis_runtime = None
    before_hash = tree_hash(workspace)
    prompt = agent_prompt(data, toolchain, diagnosis_runtime)
    prompt_report = require_clean_prompt(prompt)
    isolation = build_task_isolation_spec(data, workspace, run_dir, toolchain)
    if workspace_opacity.get("withheld_test_contract_sha256") != withheld_contract["contract_sha256"]:
        raise FactoryError("Task capsule 隐藏测试契约在复制后不一致")
    isolation_probe = probe_task_isolation(
        data,
        isolation,
        state / "protected" / "gold.patch",
        state / "protected" / f".task-isolation-write-probe-{os.urandom(16).hex()}",
        withheld_contract,
    )
    write_json(run_dir / "task-isolation-probe.json", isolation_probe)
    if isolation_probe.get("ready_for_isolated_task_agent") is not True:
        raise FactoryError("Task Agent 自定义权限 profile 功能探针失败，拒绝调用模型")
    command = codex_command(data, workspace, final_path, prompt=prompt, task_isolation=isolation)
    validate_one_shot_task_command(command, prompt)
    prepared_at = utc_now()
    metadata: dict[str, Any] = {
        "sample_id": data["sample_id"],
        "run_id": run_id,
        "run_dir": str(run_dir),
        "task_type": data["task_type"],
        "input_manifest_sha256": manifest_fingerprint(data),
        "preparation_sha256": preparation_fingerprint(data),
        "created_at": prepared_at,
        "started_at": None,
        "workspace": str(workspace),
        "sandbox": "factory_task permission profile",
        "isolation": isolation,
        "isolation_probe": "task-isolation-probe.json",
        "prompt": prompt,
        "prompt_sha256": prompt_report["content_sha256"],
        "prompt_hygiene_policy_sha256": prompt_report["policy_sha256"],
        "command": task_command_template(command, "<PROMPT>"),
        "before_hash": before_hash,
        "workspace_manifest_before_sha256": tree_file_manifest_sha256(workspace),
        "git_metadata_before_sha256": tree_file_manifest_sha256(workspace / ".git", include_git=True),
        "dry_run": False,
        "live": False,
        "status": "prepared",
        "toolchain": toolchain,
        "workspace_opacity": workspace_opacity,
        "withheld_test_contract_sha256": withheld_contract["contract_sha256"],
        "diagnosis_runtime": "diagnosis-runtime.json" if diagnosis_runtime else None,
        "rerun_from_rejected_run": (
            rejected_rerun_evidence.get("previous_run_id")
            if rejected_rerun_evidence is not None
            else None
        ),
        "task_agent_policy": {
            **one_shot_policy,
            "session_retry_allowed": False,
            "fresh_run_after_rejected_gate_requires_controller_command": True,
        },
    }
    if rejected_rerun_evidence is not None:
        authorization = {
            **rejected_rerun_evidence,
            "new_run_id": run_id,
            "authorized_at": utc_now(),
            "mode": "controller_explicit_fresh_run_after_rejected_gate",
        }
        write_json(run_dir / "rejected-rerun-authorization.json", authorization)
    (run_dir / "agent-prompt.txt").write_text(prompt + "\n", encoding="utf-8")
    write_json(run_dir / "prompt-hygiene.json", prompt_report)
    write_json(run_dir / "codex-command.json", {
        "argv": task_command_template(command),
        "prompt_file": "agent-prompt.txt",
        "created_at": utc_now(),
    })
    public_manifest = task_capsule_manifest(data)
    write_json(run_dir / "manifest.json", public_manifest)
    write_json(run_dir / "task-input.json", public_manifest)
    write_phase_artifact(
        run_dir / "task-agent-prepare.json",
        flow="pipeline",
        stage="task-agent-prepare",
        status="completed",
        started_at=prepared_at,
        finished_at=utc_now(),
        prompt_file="agent-prompt.txt",
        command_file="codex-command.json",
        workspace=str(workspace),
    )
    metadata["prepared_artifact_sha256"] = {
        "prompt_hygiene": sha256_file(run_dir / "prompt-hygiene.json"),
        "command": sha256_file(run_dir / "codex-command.json"),
        "manifest": sha256_file(run_dir / "manifest.json"),
        "task_input": sha256_file(run_dir / "task-input.json"),
        "isolation_probe": sha256_file(run_dir / "task-isolation-probe.json"),
        "prepare_phase": sha256_file(run_dir / "task-agent-prepare.json"),
        "withheld_tests": sha256_file(run_dir / "withheld-tests.json"),
        "diagnosis_runtime": (
            sha256_file(run_dir / "diagnosis-runtime.json")
            if (run_dir / "diagnosis-runtime.json").is_file()
            else None
        ),
    }
    if (run_dir / "rejected-rerun-authorization.json").is_file():
        metadata["prepared_artifact_sha256"]["rejected_rerun_authorization"] = sha256_file(
            run_dir / "rejected-rerun-authorization.json"
        )
    # 独立数据库证明先提交，status=prepared 文件标志最后原子写入。
    commit_prepared_task_attestation(data, run_dir, metadata)
    write_json(run_dir / "run.json", metadata)
    return metadata


def verify_prepared_task_run(
    data: dict[str, Any],
    run_dir: Path,
    *,
    require_latest: bool = True,
) -> tuple[dict[str, Any], Path]:
    """在消费唯一调用权前验证 prepare 提交标志及全部输入绑定。"""
    require_frozen_prepared_manifest(data)
    expected_parent = RUNS / validated_id(data["sample_id"], "sample_id")
    if (
        not run_dir.is_dir()
        or run_dir.parent.resolve() != expected_parent.resolve()
        or is_link_or_reparse(run_dir)
    ):
        raise FactoryError("task-agent-execute 只能消费该样本受控 runs 目录中的真实 run")
    require_no_link_components(run_dir, RUNS.parent, "task run")
    if require_latest and run_dir.resolve() != latest_run(data["sample_id"]).resolve():
        raise FactoryError("task-agent-execute 只能消费该样本最新的 prepared run")

    required_files = {
        "run": run_dir / "run.json",
        "prompt": run_dir / "agent-prompt.txt",
        "prompt_hygiene": run_dir / "prompt-hygiene.json",
        "command": run_dir / "codex-command.json",
        "manifest": run_dir / "manifest.json",
        "task_input": run_dir / "task-input.json",
        "isolation_probe": run_dir / "task-isolation-probe.json",
        "prepare_phase": run_dir / "task-agent-prepare.json",
        "withheld_tests": run_dir / "withheld-tests.json",
    }
    for label, path in required_files.items():
        if not path.is_file() or is_link_or_reparse(path):
            raise FactoryError(f"prepared run 缺少真实常规文件: {label}")
    metadata = load_json(required_files["run"])
    if metadata.get("status") != "prepared":
        raise FactoryError("task-agent-execute 只能消费 status=prepared 的运行")
    if metadata.get("sample_id") != data["sample_id"] or metadata.get("run_id") != run_dir.name:
        raise FactoryError("prepared run 的 sample_id/run_id 身份不一致")
    authorization_path = run_dir / "rejected-rerun-authorization.json"
    if metadata.get("rerun_from_rejected_run") is not None:
        if not authorization_path.is_file() or is_link_or_reparse(authorization_path):
            raise FactoryError("重跑 prepared run 缺少真实授权文件")
        authorization = validate_rejected_rerun_authorization(data, run_dir)
        if authorization.get("previous_run_id") != metadata.get("rerun_from_rejected_run"):
            raise FactoryError("重跑 prepared run 与授权的上一 run 不一致")
    elif _path_lexists(authorization_path):
        raise FactoryError("首个 prepared run 不得携带重跑授权")
    if (
        metadata.get("input_manifest_sha256") != manifest_fingerprint(data)
        or metadata.get("preparation_sha256") != preparation_fingerprint(data)
    ):
        raise FactoryError("prepared run 与当前 manifest 指纹不一致")

    state = sample_state(data)
    state_manifest_path = state / "manifest.json"
    prepared_record_path = state / "prepared.json"
    if not state_manifest_path.is_file() or not prepared_record_path.is_file():
        raise FactoryError("prepared run 缺少冻结来源提交标志")
    state_manifest = load_json(state_manifest_path)
    prepared_record = load_json(prepared_record_path)
    if (
        manifest_fingerprint(state_manifest) != manifest_fingerprint(data)
        or prepared_record.get("manifest_sha256") != manifest_fingerprint(data)
        or (prepared_record.get("preparation_sha256") or preparation_fingerprint(state_manifest))
        != preparation_fingerprint(data)
    ):
        raise FactoryError("prepared run 的冻结来源输入发生漂移")

    capsule = task_capsule_manifest(data)
    if load_json(required_files["manifest"]) != capsule or load_json(required_files["task_input"]) != capsule:
        raise FactoryError("prepared run 的任务输入胶囊与当前 manifest 不一致")
    if not phase_artifact_valid(
        required_files["prepare_phase"], "pipeline", "task-agent-prepare"
    ):
        raise FactoryError("prepared run 缺少完整的 task-agent-prepare 提交标志")

    expected_hashes = {
        "prompt_hygiene": sha256_file(required_files["prompt_hygiene"]),
        "command": sha256_file(required_files["command"]),
        "manifest": sha256_file(required_files["manifest"]),
        "task_input": sha256_file(required_files["task_input"]),
        "isolation_probe": sha256_file(required_files["isolation_probe"]),
        "prepare_phase": sha256_file(required_files["prepare_phase"]),
        "withheld_tests": sha256_file(required_files["withheld_tests"]),
        "diagnosis_runtime": (
            sha256_file(run_dir / "diagnosis-runtime.json")
            if (run_dir / "diagnosis-runtime.json").is_file()
            and not is_link_or_reparse(run_dir / "diagnosis-runtime.json")
            else None
        ),
    }
    if authorization_path.is_file() and not is_link_or_reparse(authorization_path):
        expected_hashes["rejected_rerun_authorization"] = sha256_file(authorization_path)
    if metadata.get("prepared_artifact_sha256") != expected_hashes:
        raise FactoryError("prepared run 的阶段产物哈希不完整或发生漂移")

    workspace = Path(str(metadata.get("workspace") or ""))
    expected_workspace = task_workspace_path(data, run_dir, create_capsule=False)
    if (
        not workspace.is_dir()
        or workspace.resolve() != expected_workspace.resolve()
        or is_link_or_reparse(workspace)
    ):
        raise FactoryError("prepared run 的 workspace 不在固定 Task capsule 内或是链接")
    workspace_boundary = expected_workspace.parent.parent if expected_workspace.parent != run_dir else run_dir
    require_no_link_components(workspace, workspace_boundary, "task workspace")
    prompt_file_text = required_files["prompt"].read_text(encoding="utf-8")
    prompt_text = str(metadata.get("prompt") or "")
    workspace_opacity = require_opaque_agent_workspace(data, state / "baseline", workspace)
    withheld_contract = withheld_test_contract(data, state / "baseline")
    if load_json(required_files["withheld_tests"]) != withheld_contract:
        raise FactoryError("prepared run 的隐藏测试契约发生漂移")
    actual_workspace_sha256 = tree_file_manifest_sha256(workspace)
    actual_git_sha256 = tree_file_manifest_sha256(workspace / ".git", include_git=True)
    isolation = metadata.get("isolation") if isinstance(metadata.get("isolation"), dict) else {}
    attestation = prepared_task_attestation(data["sample_id"], run_dir.name)
    expected_attestation = {
        "input_manifest_sha256": manifest_fingerprint(data),
        "preparation_sha256": preparation_fingerprint(data),
        "prompt_sha256": hashlib.sha256(prompt_text.encode("utf-8")).hexdigest(),
        "prompt_policy_sha256": hygiene_policy_sha256(),
        "workspace_manifest_sha256": actual_workspace_sha256,
        "git_metadata_sha256": actual_git_sha256,
        "prepared_artifacts_sha256": manifest_fingerprint(expected_hashes),
        "isolation_profile_sha256": str(isolation.get("profile_sha256") or ""),
        "withheld_test_contract_sha256": withheld_contract["contract_sha256"],
    }
    if attestation is None or any(
        attestation.get(key) != value for key, value in expected_attestation.items()
    ):
        raise FactoryError("prepared run 与独立数据库证明不一致或已发生漂移")
    if (
        prompt_file_text != prompt_text + "\n"
        or metadata.get("prompt_sha256") != expected_attestation["prompt_sha256"]
        or metadata.get("prompt_hygiene_policy_sha256") != expected_attestation["prompt_policy_sha256"]
        or metadata.get("workspace_manifest_before_sha256") != actual_workspace_sha256
        or metadata.get("git_metadata_before_sha256") != actual_git_sha256
        or metadata.get("workspace_opacity") != workspace_opacity
        or metadata.get("withheld_test_contract_sha256") != withheld_contract["contract_sha256"]
    ):
        raise FactoryError("prepared run 的自报绑定与独立证明不一致")
    return metadata, workspace


def finalize_task_agent_indeterminate_abandonment(
    data: dict[str, Any],
    run_dir: Path,
    metadata: dict[str, Any],
    reason: dict[str, str],
) -> dict[str, Any]:
    """Terminally abandon a claimed run whose raw outputs cannot be attested."""
    forbidden = (run_dir / "task-agent-collect.json", run_dir / "verify.json", run_dir / "candidate")
    if any(_path_lexists(path) for path in forbidden):
        raise FactoryError("indeterminate 废弃前已出现 collect/verify/candidate")
    now = utc_now()
    launch = update_task_agent_launch(
        data["sample_id"], run_dir.name, "indeterminate",
        started_at=metadata.get("started_at") or now,
        finished_at=now,
        returncode=None,
        timed_out=0,
        error=reason["detail"],
    )
    write_json(run_dir / "task-agent-launch.json", launch)
    metadata.update({
        "started_at": metadata.get("started_at") or now,
        "finished_at": now,
        "returncode": None,
        "timed_out": False,
        "status": "indeterminate",
        "agent_execution": {
            "status": "indeterminate",
            "returncode": None,
            "timed_out": False,
            "failure_reasons": [reason],
            "raw_outputs_attested": False,
        },
    })
    write_json(run_dir / "run.json", metadata)
    write_phase_artifact(
        run_dir / "task-agent-execute.json",
        flow="pipeline", stage="task-agent-execute", status="failed",
        started_at=metadata["started_at"], finished_at=now,
        returncode=None, timed_out=False,
        technical_failure_reason_codes=[reason["code"]],
        raw_outputs_attested=False,
    )
    abandonment = {
        "flow": "pipeline", "stage": "indeterminate-abandonment", "owner": "controller",
        "status": "completed", "started_at": now, "finished_at": utc_now(),
        "sample_id": data["sample_id"], "run_id": run_dir.name,
        "decision": "abandon", "rejection_kind": "indeterminate_abandonment",
        "decision_owner": "controller", "decision_mode": "script-derived-fail-closed-abandonment",
        "semantic_review_performed": False, "automatic_retry_performed": False,
        "collect_performed": False, "verify_performed": False,
        "reason": reason, "raw_output_proof": None,
        "launch_sha256": sha256_file(run_dir / "task-agent-launch.json"),
        "run_sha256": sha256_file(run_dir / "run.json"),
        "execute_phase_sha256": sha256_file(run_dir / "task-agent-execute.json"),
    }
    write_json(run_dir / "indeterminate-abandonment.json", abandonment)
    gate = {
        "sample_id": data["sample_id"], "run_id": run_dir.name,
        "gated_at": utc_now(), "decision": "rejected",
        "rejection_kind": "indeterminate_abandonment",
        "technical_failure_reason_codes": [reason["code"]],
        "checks": {
            "task_agent_execution_succeeded": False,
            "raw_outputs_trustworthy": False,
            "one_shot_claim_preserved": True,
            "terminal_abandonment_preserved": True,
            "collect_not_run": True,
            "verify_not_run": True,
            "candidate_not_materialized": True,
        },
        "controller_review": {
            "recommendation": "reject",
            "mode": "script-derived-fail-closed-abandonment",
            "semantic_review_performed": False,
            "eligible_for_final_dataset": False,
        },
        "artifact_bindings": {
            "indeterminate_abandonment_sha256": sha256_file(run_dir / "indeterminate-abandonment.json"),
            "task_agent_execute_sha256": sha256_file(run_dir / "task-agent-execute.json"),
            "task_agent_launch_sha256": sha256_file(run_dir / "task-agent-launch.json"),
        },
    }
    if abandonment.get("decision") != "abandon" or any(_path_lexists(path) for path in forbidden):
        raise FactoryError("indeterminate 废弃证明不完整")
    write_json(run_dir / "gate.json", gate)
    return gate


def finalize_claimed_task_agent_exception(
    data: dict[str, Any],
    run_dir: Path,
    metadata: dict[str, Any],
    output_records: list[tuple[Path, Any, tuple[int, int]]],
    exc: BaseException,
    *,
    sensitive_values: Iterable[str] = (),
) -> dict[str, Any]:
    """Turn every post-claim controller exception into a terminal, auditable state."""
    detail = sanitized_task_exception(exc, sensitive_values)
    code = "broker_attestation_failure" if isinstance(exc, BrokerAttestationError) else "controller_launch_exception"
    reason = {"code": code, "detail": detail or code}
    try:
        if len(output_records) != 3:
            raise FactoryError("三项 CLI 输出句柄不完整")
        output_values: dict[str, dict[str, Any]] = {}
        for label, (path, handle, identity) in zip(("events", "stderr", "final"), output_records):
            handle.flush()
            require_same_open_output(path, handle, identity)
            digest, size = open_handle_digest(handle)
            output_values[label] = {"sha256": digest, "bytes": size}
        session_binding = verify_session_rollout_binding(run_dir)
        trajectory_digest, trajectory_size = secure_path_digest(
            run_dir / "trajectory.jsonl", run_dir
        )
        output_values["trajectory"] = {
            "sha256": trajectory_digest,
            "bytes": trajectory_size,
        }
        output_attestation = commit_task_agent_output_attestation(data, run_dir, output_values)
    except BaseException as proof_exc:
        proof_reason = {
            "code": "output_identity_failure",
            "detail": sanitized_task_exception(proof_exc, sensitive_values),
        }
        return finalize_task_agent_indeterminate_abandonment(data, run_dir, metadata, proof_reason)

    now = utc_now()
    launch = update_task_agent_launch(
        data["sample_id"], run_dir.name, "failed",
        started_at=metadata.get("started_at") or now,
        finished_at=now, returncode=1, timed_out=0, error=reason["detail"],
    )
    write_json(run_dir / "task-agent-launch.json", launch)
    metadata.update({
        "started_at": metadata.get("started_at") or now,
        "finished_at": now, "returncode": 1, "timed_out": False,
        "duration_seconds": 0.0, "status": "technical-failure",
        "session_id": session_binding["session_id"],
        "session_rollout_binding_sha256": sha256_file(
            run_dir / TASK_SESSION_BINDING_NAME
        ),
        "codex_events_sha256": sha256_file(run_dir / TASK_STDOUT_EVENTS_NAME),
        "output_attestation_sha256": manifest_fingerprint({
            key: value for key, value in output_attestation.items() if key != "committed_at"
        }),
        "agent_execution": {
            "status": "failed", "returncode": 1, "timed_out": False,
            "duration_seconds": 0.0, "metadata_fallback_warning": False,
            "failure_reasons": [reason],
        },
        "relay_broker_attestation_sha256": (
            sha256_file(run_dir / "relay-broker-attestation.json")
            if (run_dir / "relay-broker-attestation.json").is_file() else None
        ),
    })
    write_json(run_dir / "run.json", metadata)
    write_phase_artifact(
        run_dir / "task-agent-execute.json",
        flow="pipeline", stage="task-agent-execute", status="failed",
        started_at=metadata["started_at"], finished_at=now,
        returncode=1, timed_out=False,
        technical_failure_reason_codes=[reason["code"]],
        prompt_file="agent-prompt.txt", command_file="codex-command.json",
    )
    return finalize_task_agent_technical_failure(data, run_dir)


def execute_task_agent(
    data: dict[str, Any],
    dry_run: bool,
    live: bool = False,
    run_dir: Path | None = None,
    _sample_lock_path: Path | None = None,
) -> dict[str, Any]:
    """Agent 阶段：只执行已固化的任务提示词，不收集或判断结果。"""
    if not dry_run:
        ensure_slot_clean_before_next_sample(str(data.get("sample_id") or ""))
    require_valid(data)
    if not dry_run and _sample_lock_path is None:
        target_run_dir = run_dir or latest_run(data["sample_id"])
        sample_lock = acquire_task_sample_lock(data["sample_id"])
        try:
            return execute_task_agent(
                data,
                dry_run=False,
                live=live,
                run_dir=target_run_dir,
                _sample_lock_path=sample_lock,
            )
        finally:
            # run 级锁和复合调用账本永久阻止同一 run 再执行；样本级锁只
            # 串行化当前 prepare/execute，必须释放才能在完整 rejected gate
            # 后由控制器显式创建另一个全新 run。
            release_unclaimed_task_sample_lock(sample_lock, data["sample_id"])
    run_dir = run_dir or latest_run(data["sample_id"])
    metadata, workspace = verify_prepared_task_run(data, run_dir)
    prompt = (run_dir / "agent-prompt.txt").read_text(encoding="utf-8").rstrip("\n")
    diagnosis_runtime = (
        load_json(run_dir / "diagnosis-runtime.json")
        if (run_dir / "diagnosis-runtime.json").is_file()
        else None
    )
    expected_prompt = agent_prompt(
        data,
        metadata.get("toolchain") if isinstance(metadata.get("toolchain"), dict) else None,
        diagnosis_runtime,
    )
    prompt_report = require_clean_prompt(prompt)
    stored_prompt_report = (
        load_json(run_dir / "prompt-hygiene.json")
        if (run_dir / "prompt-hygiene.json").is_file()
        else {}
    )
    if (
        prompt != expected_prompt
        or prompt != metadata.get("prompt")
        or prompt_report.get("content_sha256") != metadata.get("prompt_sha256")
        or prompt_report.get("policy_sha256") != metadata.get("prompt_hygiene_policy_sha256")
        or stored_prompt_report != prompt_report
    ):
        raise FactoryError("任务内容在准备后发生变化或卫生策略不一致，禁止启动 CLI")
    stored_command = load_json(run_dir / "codex-command.json").get("argv")
    try:
        validate_one_shot_task_command(stored_command, "<PROMPT_FILE>")
    except FactoryError as exc:
        raise FactoryError("准备阶段固化的 Task 命令模板不满足单次执行约束") from exc
    if "<FINAL_OUTPUT_FD>" not in stored_command:
        raise FactoryError("准备阶段固化的 Task 命令模板不满足单次执行约束")
    if dry_run:
        preview_command = list(stored_command)
        preview_command[-1] = prompt
        if live:
            print_cli_invocation(
                preview_command,
                run_dir / TASK_STDOUT_EVENTS_NAME,
                run_dir / "codex.stderr.log",
            )
            print("试运行：未实际调用 CLI。", flush=True)
        return {
            "sample_id": data["sample_id"],
            "run_id": run_dir.name,
            "status": "dry-run",
            "dry_run": True,
            "model_invocations": 0,
            "prompt_sha256": prompt_report["content_sha256"],
            "command": stored_command,
            "workspace_manifest_sha256": metadata["workspace_manifest_before_sha256"],
            "git_metadata_sha256": metadata["git_metadata_before_sha256"],
        }
    final_path = run_dir / "final.md"
    agent_env, _cache_dirs, current_toolchain = agent_toolchain_environment(run_dir, data, workspace)
    saved_toolchain = metadata.get("toolchain") or {}
    if bool(current_toolchain) != bool(saved_toolchain) or (
        current_toolchain
        and current_toolchain.get("go_executable_sha256") != saved_toolchain.get("go_executable_sha256")
    ):
        raise FactoryError("任务 Agent 执行前的固定 Go 工具链哈希与准备阶段不一致")
    isolation = build_task_isolation_spec(data, workspace, run_dir, current_toolchain)
    saved_isolation = metadata.get("isolation") or {}
    for field in (
        "profile_sha256", "outer_profile_sha256", "codex_sha256", "bwrap_sha256",
        "workspace", "workspace_host", "cache_root",
    ):
        if isolation.get(field) != saved_isolation.get(field):
            raise FactoryError(f"任务 Agent 执行前的隔离证明字段发生变化: {field}")
    if (
        tree_file_manifest_sha256(workspace) != metadata.get("workspace_manifest_before_sha256")
        or tree_file_manifest_sha256(workspace / ".git", include_git=True)
        != metadata.get("git_metadata_before_sha256")
    ):
        raise FactoryError("任务工作区在准备后发生变化，禁止启动 CLI")
    command = codex_command(data, workspace, final_path, prompt=prompt, task_isolation=isolation)
    validate_one_shot_task_command(command, prompt)
    if stored_command != task_command_template(command):
        raise FactoryError("任务 Agent 的实际 CLI 参数与准备阶段固化记录不一致")
    timeout = int(
        data.get("generator", {}).get("timeout_seconds")
        or load_defaults().get("agent_timeout_seconds", 1800)
    )
    if timeout < 1:
        raise FactoryError("Task Agent timeout 必须是正整数")

    resource_owner = f"{run_dir.name}-{manifest_fingerprint(data)[:16]}"
    resource_lease = acquire_task_agent_resource_lease(
        resource_owner,
        execution_timeout_seconds=timeout,
    )
    write_json(run_dir / "task-agent-resource-lease.json", {
        **resource_lease,
        "sample_id": data["sample_id"],
        "run_id": run_dir.name,
        "released": False,
        "model_invocations_before_lease": 0,
    })
    lock_path: Path | None = None
    claimed = False
    broker: RelayCredentialBroker | None = None
    broker_attestation: dict[str, Any] | None = None
    output_records: list[tuple[Path, Any, tuple[int, int]]] = []
    try:
        lock_path = acquire_task_execution_lock(run_dir)
        # 排他锁内重新验证全部输入；探针之后再次核验 launcher、工具链和强目录指纹。
        locked_metadata, locked_workspace = verify_prepared_task_run(data, run_dir)
        locked_prompt = (run_dir / "agent-prompt.txt").read_text(encoding="utf-8").removesuffix("\n")
        if (
            locked_metadata != metadata
            or locked_workspace.resolve() != workspace.resolve()
            or locked_prompt != prompt
            or require_clean_prompt(locked_prompt) != prompt_report
        ):
            raise FactoryError("领取执行锁后任务输入发生漂移，禁止启动 CLI")

        agent_env, _cache_dirs, locked_toolchain = agent_toolchain_environment(run_dir, data, workspace)
        if bool(locked_toolchain) != bool(saved_toolchain) or (
            locked_toolchain
            and locked_toolchain.get("go_executable_sha256") != saved_toolchain.get("go_executable_sha256")
        ):
            raise FactoryError("领取执行锁后固定 Go 工具链哈希发生变化")
        locked_isolation = build_task_isolation_spec(data, workspace, run_dir, locked_toolchain)
        for field in (
            "profile_sha256", "outer_profile_sha256", "codex_sha256", "bwrap_sha256",
            "workspace", "workspace_host", "cache_root",
        ):
            if locked_isolation.get(field) != saved_isolation.get(field):
                raise FactoryError(f"领取执行锁后隔离证明字段发生变化: {field}")

        state = sample_state(data)
        execution_probe = probe_task_isolation(
            data,
            locked_isolation,
            state / "protected" / "gold.patch",
            state / "protected" / f".task-isolation-write-probe-{os.urandom(16).hex()}",
            load_json(run_dir / "withheld-tests.json"),
        )
        write_json(run_dir / "task-isolation-execute-probe.json", execution_probe)
        if execution_probe.get("ready_for_isolated_task_agent") is not True:
            raise FactoryError("Task Agent 执行前隔离功能探针失败，拒绝调用模型")

        final_metadata, final_workspace = verify_prepared_task_run(data, run_dir)
        final_prompt = (run_dir / "agent-prompt.txt").read_text(encoding="utf-8").removesuffix("\n")
        agent_env, _cache_dirs, final_toolchain = agent_toolchain_environment(
            run_dir, data, final_workspace
        )
        final_isolation = build_task_isolation_spec(data, final_workspace, run_dir, final_toolchain)
        if (
            final_metadata != metadata
            or final_workspace.resolve() != workspace.resolve()
            or final_prompt != prompt
            or require_clean_prompt(final_prompt) != prompt_report
            or bool(final_toolchain) != bool(saved_toolchain)
            or (
                final_toolchain
                and final_toolchain.get("go_executable_sha256") != saved_toolchain.get("go_executable_sha256")
            )
        ):
            raise FactoryError("隔离探针后任务输入、工作区或工具链发生漂移，禁止启动 CLI")
        for field in (
            "profile_sha256", "outer_profile_sha256", "codex_sha256", "bwrap_sha256",
            "workspace", "workspace_host", "cache_root",
        ):
            if final_isolation.get(field) != saved_isolation.get(field):
                raise FactoryError(f"隔离探针后隔离证明字段发生变化: {field}")

        command = codex_command(
            data,
            final_workspace,
            final_path,
            prompt=final_prompt,
            task_isolation=final_isolation,
        )
        validate_one_shot_task_command(command, final_prompt)
        if stored_command != task_command_template(command):
            raise FactoryError("隔离探针后实际 CLI 参数与准备阶段固化记录不一致")

        fresh_workspace_sha256 = tree_file_manifest_sha256(final_workspace)
        fresh_git_sha256 = tree_file_manifest_sha256(final_workspace / ".git", include_git=True)
        if (
            fresh_workspace_sha256 != metadata.get("workspace_manifest_before_sha256")
            or fresh_git_sha256 != metadata.get("git_metadata_before_sha256")
        ):
            raise FactoryError("消费唯一调用权前工作区强指纹发生变化")

        model_metadata_gate = require_bundled_model_metadata(data, final_isolation)
        write_json(run_dir / "model-metadata-gate.json", model_metadata_gate)
        model_metadata_gate_sha256 = sha256_file(run_dir / "model-metadata-gate.json")

        codex_home = Path(str(final_isolation.get("codex_home") or "")).resolve()
        existing_rollouts = list((codex_home / "sessions").rglob("rollout-*.jsonl")) \
            if (codex_home / "sessions").is_dir() else []
        if existing_rollouts:
            raise FactoryError("模型启动前每-run CODEX_HOME 已含 session rollout")
        for output_path in (
            run_dir / TASK_STDOUT_EVENTS_NAME,
            run_dir / "codex.stderr.log",
            final_path,
        ):
            handle, identity = secure_create_text_output(output_path, run_dir)
            output_records.append((output_path, handle, identity))

        defaults = load_defaults()
        relay_env_key: str | None = None
        relay_credential: str | None = None
        if str(defaults.get("transport") or "auto").strip().lower() == "relay":
            relay = _relay_provider(defaults)
            relay_env_key = relay["env_key"]
            relay_credential = os.environ.get(relay_env_key)
            if not relay_credential:
                raise FactoryError(f"宿主环境缺少 {relay_env_key}，拒绝启动 Relay broker")
            broker = RelayCredentialBroker(
                relay["base_url"],
                relay_credential,
                request_interval_seconds=relay_request_interval_seconds(defaults),
            ).start()
            command = codex_command(
                data,
                final_workspace,
                final_path,
                prompt=final_prompt,
                task_isolation=final_isolation,
                relay_base_url=broker.base_url,
            )
            validate_one_shot_task_command(command, final_prompt)
            agent_env[relay_env_key] = broker.client_credential
            require_real_relay_credential_absent_from_codex(command, agent_env, relay_credential)
        command = bind_task_final_fd(command, output_records[2][1])
        validate_one_shot_task_command(command, final_prompt)
        if stored_command != task_command_template(command):
            raise FactoryError("final fd 绑定改变了准备阶段固化的 CLI 命令形状")
        launch_workspace_sha256 = tree_file_manifest_sha256(final_workspace)
        launch_git_sha256 = tree_file_manifest_sha256(final_workspace / ".git", include_git=True)
        if (
            launch_workspace_sha256 != fresh_workspace_sha256
            or launch_git_sha256 != fresh_git_sha256
        ):
            raise FactoryError("输出 fd 创建期间工作区或 Git 元数据发生漂移")

        # 输出 fd 保持打开；claim 后不再写控制文件，直接进入唯一一次进程启动。
        commit_task_agent_launch(
            data,
            run_dir,
            final_prompt,
            command,
            launch_workspace_sha256,
        )
        claimed = True
        result = run_codex_logged(
            command,
            cwd=final_workspace,
            timeout=timeout,
            stdout_path=run_dir / TASK_STDOUT_EVENTS_NAME,
            stderr_path=run_dir / "codex.stderr.log",
            live=live,
            env=agent_env,
            stdout_handle=output_records[0][1],
            stderr_handle=output_records[1][1],
            pass_fds=(output_records[2][1].fileno(),),
        )
        broker_attestation = settle_relay_broker(broker, run_dir)
        broker = None
        relay_credential = None
        for output_path, handle, identity in output_records:
            handle.flush()
            require_same_open_output(output_path, handle, identity)
        session_binding = bind_unique_session_rollout(
            run_dir,
            codex_home,
            run_dir / TASK_STDOUT_EVENTS_NAME,
        )
        output_values: dict[str, dict[str, Any]] = {}
        for label, (_output_path, handle, _identity) in zip(
            ("events", "stderr", "final"), output_records
        ):
            output_sha256, output_bytes = open_handle_digest(handle)
            output_values[label] = {"sha256": output_sha256, "bytes": output_bytes}
        trajectory_sha256, trajectory_bytes = secure_path_digest(
            run_dir / "trajectory.jsonl", run_dir
        )
        if (
            trajectory_sha256 != session_binding.get("trajectory_sha256")
            or trajectory_bytes != session_binding.get("trajectory_bytes")
        ):
            raise FactoryError("session rollout 在输出证明提交前发生漂移")
        output_values["trajectory"] = {
            "sha256": trajectory_sha256,
            "bytes": trajectory_bytes,
        }
        final_text = open_handle_text(output_records[2][1])
        output_attestation = commit_task_agent_output_attestation(data, run_dir, output_values)
    except BaseException as exc:
        if claimed:
            try:
                broker_error: BaseException | None = None
                if broker is not None:
                    try:
                        settle_relay_broker(broker, run_dir)
                    except BaseException as close_exc:
                        broker_error = close_exc
                    broker = None
                terminal_exc = broker_error or exc
                terminal = finalize_claimed_task_agent_exception(
                    data, run_dir, metadata, output_records, terminal_exc,
                    sensitive_values=(
                        str(relay_credential or ""),
                        str(agent_env.get(relay_env_key, "") if relay_env_key else ""),
                    ),
                )
                raise FactoryError(
                    "Task Agent 调用在 claim 后异常，已封存为终态 "
                    f"gate={terminal['decision']} kind={terminal['rejection_kind']}"
                ) from exc
            except FactoryError as terminal_exc:
                if str(terminal_exc).startswith("Task Agent 调用在 claim 后异常"):
                    raise
                raise FactoryError("Task Agent claim 后终态封存失败，禁止复用该 run") from terminal_exc
        raise
    finally:
        if broker is not None:
            try:
                broker_attestation = settle_relay_broker(broker, run_dir)
            except Exception:
                pass
        for _output_path, handle, _identity in output_records:
            try:
                handle.close()
            except Exception:
                pass
        if not claimed and lock_path is not None:
            for output_path, _handle, identity in output_records:
                remove_unclaimed_output(output_path, run_dir, identity)
            release_unclaimed_task_execution_lock(lock_path, run_dir)
        released = False
        try:
            release_resource_lease(resource_lease)
            released = True
        finally:
            write_json(run_dir / "task-agent-resource-lease.json", {
                **resource_lease,
                "sample_id": data["sample_id"],
                "run_id": run_dir.name,
                "released": released,
                "released_at": utc_now(),
                "model_invocations_before_lease": 0,
                "model_invocation_limit_for_run": 1,
            })

    metadata_fallback_warning = contains_model_metadata_fallback_warning(result.get("stderr"))
    technical_failure_reasons = task_agent_technical_failure_reasons(
        result,
        output_attestation,
        run_dir / TASK_STDOUT_EVENTS_NAME,
        final_text,
        metadata_fallback_warning=metadata_fallback_warning,
    )
    execution_status = "completed" if not technical_failure_reasons else "failed"
    launch_status = "completed" if execution_status == "completed" else "failed"
    launch_error = (
        None
        if launch_status == "completed"
        else "; ".join(item["detail"] for item in technical_failure_reasons)
    )
    launch = update_task_agent_launch(
        data["sample_id"],
        run_dir.name,
        launch_status,
        started_at=result["started_at"],
        finished_at=result["finished_at"],
        returncode=result["returncode"],
        timed_out=int(bool(result["timed_out"])),
        error=launch_error,
    )
    write_json(run_dir / "task-agent-launch.json", launch)
    metadata.update({
        "started_at": result["started_at"],
        "finished_at": result["finished_at"],
        "returncode": result["returncode"],
        "timed_out": result["timed_out"],
        "duration_seconds": result["duration_seconds"],
        "dry_run": False,
        "live": live,
        "status": "agent-completed" if execution_status == "completed" else "technical-failure",
        "model_metadata_gate_sha256": model_metadata_gate_sha256,
        "session_id": session_binding["session_id"],
        "session_rollout_binding_sha256": sha256_file(
            run_dir / TASK_SESSION_BINDING_NAME
        ),
        "codex_events_sha256": sha256_file(run_dir / TASK_STDOUT_EVENTS_NAME),
        "output_attestation_sha256": manifest_fingerprint({
            key: value for key, value in output_attestation.items() if key != "committed_at"
        }),
        "agent_execution": {
            "status": execution_status,
            "returncode": result["returncode"],
            "timed_out": result["timed_out"],
            "duration_seconds": result["duration_seconds"],
            "metadata_fallback_warning": metadata_fallback_warning,
            "failure_reasons": technical_failure_reasons,
        },
        "relay_broker_attestation_sha256": (
            sha256_file(run_dir / "relay-broker-attestation.json")
            if (run_dir / "relay-broker-attestation.json").is_file()
            else None
        ),
    })
    write_json(run_dir / "run.json", metadata)
    write_phase_artifact(
        run_dir / "task-agent-execute.json",
        flow="pipeline",
        stage="task-agent-execute",
        status=execution_status,
        started_at=result["started_at"],
        finished_at=result["finished_at"],
        duration_seconds=result["duration_seconds"],
        returncode=result["returncode"],
        timed_out=result["timed_out"],
        technical_failure_reason_codes=[
            item["code"] for item in technical_failure_reasons
        ],
        prompt_file="agent-prompt.txt",
        command_file="codex-command.json",
        model_metadata_gate_file="model-metadata-gate.json",
        model_metadata_gate_sha256=model_metadata_gate_sha256,
    )
    if execution_status != "completed":
        terminal = finalize_task_agent_technical_failure(data, run_dir)
        reason_codes = ", ".join(item["code"] for item in technical_failure_reasons)
        raise FactoryError(
            "Task Agent 唯一调用发生技术失败，原始输出已证明并封存为 "
            f"gate={terminal['decision']}，禁止 collect/verify 或复用该会话: {reason_codes}"
        )
    return metadata


def collect_task_agent(data: dict[str, Any], run_dir: Path | None = None) -> dict[str, Any]:
    """脚本阶段：只收集和度量任务 Agent 已产生的不可变结果。"""
    require_valid(data)
    run_dir = run_dir or latest_run(data["sample_id"])
    metadata = load_json(run_dir / "run.json")
    if metadata.get("status") != "agent-completed":
        raise FactoryError("task-agent-collect 只能消费已完成的 Agent 执行")
    output_attestation = verify_task_agent_output_attestation(data, run_dir)
    expected_output_attestation_sha256 = manifest_fingerprint({
        key: value for key, value in output_attestation.items() if key != "committed_at"
    })
    if metadata.get("output_attestation_sha256") != expected_output_attestation_sha256:
        raise FactoryError("run.json 与独立 Task 输出证明不一致")
    started_at = utc_now()
    workspace = Path(str(metadata["workspace"]))
    toolchain = metadata.get("toolchain")
    if toolchain:
        executable = Path(str(toolchain["go_executable"]))
        after_toolchain_sha256 = sha256_file(executable)
        toolchain["go_executable_sha256_after"] = after_toolchain_sha256
        if after_toolchain_sha256 != toolchain["go_executable_sha256"]:
            metadata.update({
                "finished_at": utc_now(),
                "status": "failed",
                "toolchain_integrity_failed": True,
            })
            write_json(run_dir / "run.json", metadata)
            raise FactoryError("轨迹 Agent 修改了固定 Go 工具链，运行已停止")
    baseline = sample_state(data) / "baseline"
    require_no_link_components(baseline, STATE.parent, "frozen baseline")
    after_hash = tree_hash(workspace)
    withheld_path = run_dir / "withheld-tests.json"
    if not withheld_path.is_file() or is_link_or_reparse(withheld_path):
        raise FactoryError("collect 缺少 prepare 冻结的隐藏测试契约")
    collected_contract = require_collected_workspace_contract(
        data, baseline, workspace, load_json(withheld_path)
    )
    baseline_manifest = collected_contract["full_manifest"]
    workspace_manifest = collected_contract["workspace_manifest"]
    changed_paths = collected_contract["changed_paths"]
    withheld_contract_sha256 = collected_contract["contract"]["contract_sha256"]
    if metadata.get("withheld_test_contract_sha256") != withheld_contract_sha256:
        raise FactoryError("collect 的 run.json 未绑定当前隐藏测试契约")
    git_metadata_after_sha256 = tree_file_manifest_sha256(workspace / ".git", include_git=True)
    git_metadata_unchanged = bool(
        metadata.get("git_metadata_before_sha256")
        and metadata.get("git_metadata_before_sha256") == git_metadata_after_sha256
    )
    diff_repo = run_dir / "controller-diff-worktree"
    materialize_controller_diff_repo(data, baseline, workspace, diff_repo)
    status = run_process(
        ["git", "-c", "core.fileMode=false", "status", "--porcelain=v1", "--untracked-files=all"],
        cwd=diff_repo,
        timeout=120,
        env={**os.environ, "GIT_OPTIONAL_LOCKS": "0"},
    )
    if status["returncode"] != 0 or status.get("timed_out"):
        raise FactoryError(f"无法收集 Task Agent 工作区状态: {status['stderr']}")
    status_lines = status["stdout"].splitlines()

    # 以冻结 baseline 的 HEAD 为基准，同时包含 staged/unstaged；新增文件逐个用
    # --no-index 生成补丁，全程不修改 Task 工作区自己的 index。
    diff = run_process(
        ["git", "-c", "core.fileMode=false", "diff", "--binary", "--no-ext-diff", "HEAD", "--"],
        cwd=diff_repo,
        timeout=120,
        env={**os.environ, "GIT_OPTIONAL_LOCKS": "0"},
    )
    if diff["returncode"] != 0 or diff.get("timed_out"):
        raise FactoryError(f"无法生成 Task Agent 补丁: {diff['stderr']}")
    patch_parts = [diff["stdout"]]
    new_paths: list[str] = []
    for relative in new_paths:
        candidate_path = diff_repo / relative
        if candidate_path.is_symlink():
            raise FactoryError(f"Task Agent 新增了不允许交付的符号链接: {relative}")
        added = run_process(
            ["git", "-c", "core.fileMode=false", "diff", "--no-index", "--binary", "--", os.devnull, relative],
            cwd=diff_repo,
            timeout=120,
        )
        if added["returncode"] not in {0, 1} or added.get("timed_out"):
            raise FactoryError(f"无法归档 Task Agent 新增文件 {relative}: {added['stderr']}")
        # A task may add implementation .go files, which are never executable.  On a
        # WSL view of an NTFS worktree Git can nevertheless emit ``100755``.  Canonicalize
        # that newly-generated header before agent.patch is persisted; existing-file
        # mode changes remain a hard failure below.
        patch_parts.append(added["stdout"].replace("new file mode 100755", "new file mode 100644", 1))
    patch_path = run_dir / "agent.patch"
    patch_text = "".join(part if not part or part.endswith("\n") else part + "\n" for part in patch_parts)
    mode_findings = git_patch_mode_findings(patch_text)
    if mode_findings:
        first = mode_findings[0]
        raise FactoryError(
            "Task Agent 补丁包含不受支持的文件模式变化: "
            f"{first['location']} ({first['detail']})"
        )
    patch_path.write_bytes(patch_text.encode("utf-8"))
    safe_remove_tree(diff_repo, run_dir)

    candidate = run_dir / "candidate"
    copy_clean_workspace(baseline, candidate)
    if patch_text:
        applied = run_process(["git", "apply", "--binary", str(patch_path)], cwd=candidate, timeout=120)
        if applied["returncode"] != 0 or applied.get("timed_out"):
            raise FactoryError(f"agent.patch 无法应用到冻结 baseline: {applied['stderr']}")
    reconstructed_manifest_sha256 = tree_file_manifest_sha256(candidate)
    workspace_manifest_sha256 = tree_file_manifest_sha256(workspace)
    candidate_manifest = tree_file_manifest(candidate)
    candidate_visible_manifest = _manifest_without_exact_paths(
        candidate_manifest, collected_contract["contract"]["withheld_paths"]
    )
    candidate_visible_manifest_sha256 = publication_manifest_sha256(candidate_visible_manifest)
    patch_reconstructs_workspace = candidate_visible_manifest == workspace_manifest
    if not patch_reconstructs_workspace:
        raise FactoryError("agent.patch 不能从完整 D 重建与 Task Agent 可见结果一致的 candidate")
    final_path = run_dir / "final.md"
    metadata.update({
        "after_hash": after_hash,
        "workspace_changed": metadata.get("before_hash") != after_hash,
        "git_status": status_lines,
        "changed_paths": changed_paths,
        "changed_test_files": changed_test_files([f"?? {path}" for path in changed_paths]),
        "changed_test_artifacts": changed_test_artifacts([f"?? {path}" for path in changed_paths]),
        "workspace_manifest_after_sha256": workspace_manifest_sha256,
        "git_metadata_after_sha256": git_metadata_after_sha256,
        "git_metadata_unchanged": git_metadata_unchanged,
        "candidate_workspace": str(candidate),
        "candidate_manifest_sha256": reconstructed_manifest_sha256,
        "candidate_visible_manifest_sha256": candidate_visible_manifest_sha256,
        "withheld_test_contract_sha256": withheld_contract_sha256,
        "patch_reconstructs_workspace": patch_reconstructs_workspace,
        "final_message_present": final_path.exists() and bool(final_path.read_text(encoding="utf-8").strip()),
        "agent_final_in_chinese": contains_chinese(final_path.read_text(encoding="utf-8") if final_path.exists() else ""),
        "status": "completed",
    })
    write_json(run_dir / "run.json", metadata)
    write_phase_artifact(
        run_dir / "task-agent-collect.json",
        flow="pipeline",
        stage="task-agent-collect",
        status="completed",
        started_at=started_at,
        finished_at=utc_now(),
        patch_file="agent.patch",
        workspace_changed=metadata["workspace_changed"],
        git_metadata_unchanged=git_metadata_unchanged,
        patch_reconstructs_workspace=patch_reconstructs_workspace,
        final_message_present=metadata["final_message_present"],
        agent_final_in_chinese=metadata["agent_final_in_chinese"],
    )
    return metadata


def verify_run(data: dict[str, Any], allow_host_exec: bool) -> dict[str, Any]:
    require_valid(data)
    require_frozen_prepared_manifest(data)
    run_dir = latest_run(data["sample_id"])
    run = load_json(run_dir / "run.json")
    workspace = local_run_artifact_path(run.get("candidate_workspace"), run_dir / "candidate")
    if not workspace.is_dir() or run.get("patch_reconstructs_workspace") is not True:
        raise FactoryError("verify 只允许消费由冻结 baseline + agent.patch 重建的 candidate")
    collected_manifest_sha256 = run.get("candidate_manifest_sha256")
    candidate_manifest_sha256 = tree_file_manifest_sha256(workspace)
    withheld_path = run_dir / "withheld-tests.json"
    if not withheld_path.is_file() or is_link_or_reparse(withheld_path):
        raise FactoryError("verify 缺少 prepare 冻结的隐藏测试契约")
    contract = withheld_test_contract(data, sample_state(data) / "baseline")
    if (
        load_json(withheld_path) != contract
        or run.get("withheld_test_contract_sha256") != contract["contract_sha256"]
    ):
        raise FactoryError("verify 的隐藏测试契约与 D 或 run.json 不一致")
    test_contract = protected_public_test_contract(data)
    if (
        test_contract.get("withheld_test_contract_sha256") != contract["contract_sha256"]
        or test_contract.get("public_test_paths") != contract["public_test_paths"]
        or test_contract.get("public_test_patch_sha256") != contract["public_test_patch_sha256"]
        or test_contract.get("expected_base_blob_sha256")
        != contract["public_test_base_blob_sha256"]
    ):
        raise FactoryError("verify 的 C 测试束与 exact D 测试契约不一致")
    candidate_manifest = tree_file_manifest(workspace)
    for relative, expected_sha in contract["withheld_d_blob_sha256"].items():
        actual = candidate_manifest.get(relative)
        if expected_sha is None:
            if actual is not None:
                raise FactoryError(f"candidate 意外包含 D 中不存在的隐藏测试: {relative}")
        elif actual != f"file:{expected_sha}":
            raise FactoryError(f"candidate 未保留完整 D 中的隐藏测试原始内容: {relative}")
    for relative, expected_sha in contract["d_test_blob_sha256"].items():
        if candidate_manifest.get(relative) != f"file:{expected_sha}":
            raise FactoryError(f"candidate 未逐字节保留 D 的原有测试: {relative}")
    for relative in contract["c_new_test_paths"]:
        if relative in candidate_manifest:
            raise FactoryError(f"candidate 在验证前意外包含 C 新增测试: {relative}")
    candidate_visible_manifest_sha256 = publication_manifest_sha256(
        _manifest_without_exact_paths(candidate_manifest, contract["withheld_paths"])
    )
    if candidate_visible_manifest_sha256 != run.get("candidate_visible_manifest_sha256"):
        raise FactoryError("verify candidate 的 CLI 可见投影与 collect 证明不一致")
    reproduction = data["reproduction"]
    repeat = int(reproduction["repeat"])
    scratch_parent = (
        TEMP_ROOT
        / validated_id(data["sample_id"], "sample_id")
        / validated_id(run_dir.name, "run_id")
    )
    scratch_root = scratch_parent / "verify-scratch"
    try:
        target_iterations = run_fresh_suite(
            workspace, scratch_root, "agent-target", reproduction["verify_cmds"], repeat, data["runner"],
            allow_host_exec=allow_host_exec,
            protected_test_contract=test_contract,
            protected_test_mode="inject",
        )
        unit_iterations = run_fresh_suite(
            workspace, scratch_root, "agent-unit", reproduction["unit_test_cmds"], 1, data["runner"],
            allow_host_exec=allow_host_exec,
            protected_test_contract=test_contract,
            protected_test_mode="inject",
        )
        integration_iterations = run_fresh_suite(
            workspace, scratch_root, "agent-integration", reproduction["integration_test_cmds"], 1, data["runner"],
            allow_host_exec=allow_host_exec,
            protected_test_contract=test_contract,
            protected_test_mode="inject",
        )
        regression_commands = reproduction.get("regression_cmds", [])
        regression_iterations = run_fresh_suite(
            workspace, scratch_root, "agent-regression", regression_commands, 1, data["runner"],
            allow_host_exec=allow_host_exec,
            protected_test_contract=test_contract,
            protected_test_mode="inject",
        ) if regression_commands else []
    finally:
        safe_remove_tree(scratch_root, scratch_parent)
    target_pass_count = sum(item["passed"] for item in target_iterations)
    target_expectation_met = (
        target_pass_count == repeat if data["task_type"] == "bugfix" else target_pass_count == 0
    )
    unit_passed = bool(unit_iterations) and all(item["passed"] for item in unit_iterations)
    integration_passed = bool(integration_iterations) and all(item["passed"] for item in integration_iterations)
    regression_passed = not regression_iterations or all(item["passed"] for item in regression_iterations)
    all_attempts = target_iterations + unit_iterations + integration_iterations + regression_iterations
    hashes_unchanged = bool(all_attempts) and all(item["source_unchanged"] for item in all_attempts)
    docker_isolation = bool(all_attempts) and all(item["docker_isolation_enforced"] for item in all_attempts)
    c_test_bundle_exact = bool(all_attempts) and all(
        item.get("public_test_bundle_sha256") == test_contract["bundle_sha256"]
        and item.get("protected_test_patch_sha256") == test_contract["public_test_patch_sha256"]
        and item.get("injected_public_test_paths") == test_contract["public_test_paths"]
        and item.get("injected_path_set_exact") is True
        and item.get("injected_fix_blobs_exact") is True
        and item.get("protected_test_mode") == "inject"
        for item in all_attempts
    )
    result = {
        "schema_version": 2,
        "sample_id": data["sample_id"],
        "verified_at": utc_now(),
        "target_expectation": "all_green" if data["task_type"] == "bugfix" else "all_red",
        "target_repeat_required": repeat,
        "target_attempted": len(target_iterations),
        "target_passed_count": target_pass_count,
        "target_failed_count": len(target_iterations) - target_pass_count,
        "target_iterations": target_iterations,
        "unit_iterations": unit_iterations,
        "integration_iterations": integration_iterations,
        "regression_iterations": regression_iterations,
        # 兼容旧消费者：详细证据以 *_iterations 为准。
        "target": target_iterations[0]["commands"] if target_iterations else [],
        "regression": regression_iterations[0]["commands"] if regression_iterations else [],
        "target_passed": target_expectation_met,
        "unit_tests_passed": unit_passed,
        "integration_tests_passed": integration_passed,
        "regression_passed": regression_passed,
        "candidate_hash_matches_collected": (
            isinstance(collected_manifest_sha256, str)
            and candidate_manifest_sha256 == collected_manifest_sha256
        ),
        "candidate_source": "frozen-baseline-plus-agent-patch",
        "protected_test_patch_injected_only_in_disposable_copies": bool(
            test_contract["public_test_paths"]
        ),
        "protected_test_patch_sha256": test_contract["public_test_patch_sha256"],
        "public_test_bundle_sha256": test_contract["bundle_sha256"],
        "public_test_paths": test_contract["public_test_paths"],
        "verification_c_test_delta_exact": c_test_bundle_exact,
        "candidate_preserves_all_d_tests": True,
        "withheld_test_contract_sha256": contract["contract_sha256"],
        "candidate_visible_manifest_sha256": candidate_visible_manifest_sha256,
        "candidate_manifest_sha256": candidate_manifest_sha256,
        "all_source_hashes_unchanged": hashes_unchanged,
        "docker_isolation_enforced": docker_isolation,
    }
    write_json(run_dir / "verify.json", result)
    return result


def trace_records(path: Path) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """读取原始 JSONL，并保留可由控制器精确引用的行号和字节哈希。"""
    records: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    if not path.is_file():
        return records, [{"line": None, "message": "trajectory.jsonl 不存在"}]
    for line_number, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if not raw.strip():
            continue
        try:
            event = json.loads(raw)
        except json.JSONDecodeError as exc:
            errors.append({"line": line_number, "message": str(exc)})
            continue
        if not isinstance(event, dict):
            errors.append({"line": line_number, "message": "JSONL 事件顶层不是对象"})
            continue
        item = event.get("item") if isinstance(event.get("item"), dict) else {}
        records.append({
            "evidence_id": f"E-{line_number:06d}",
            "line": line_number,
            "raw_sha256": hashlib.sha256(raw.encode("utf-8")).hexdigest(),
            "event": event,
            "event_type": event.get("type"),
            "item_id": item.get("id"),
            "item_type": item.get("type"),
        })
    return records, errors


def task_agent_events_path(run_dir: Path) -> Path:
    """Use explicitly named stdout events; legacy rejected runs retain old naming."""
    events = run_dir / TASK_STDOUT_EVENTS_NAME
    return events if events.is_file() else run_dir / "trajectory.jsonl"


def unwrap_shell_command(command: str) -> tuple[str, tuple[str, ...] | None]:
    """只解开一层或多层 sh/bash -c；无法可靠解析时返回 None。"""
    current = command.strip()
    for _ in range(4):
        try:
            tokens = shlex.split(current, posix=True)
        except ValueError:
            return current, None
        if (
            len(tokens) == 3
            and Path(tokens[0]).name in {"bash", "sh"}
            and tokens[1] in {"-c", "-lc"}
        ):
            current = tokens[2].strip()
            continue
        return current, tuple(tokens)
    return current, None


def command_tokens(command: str) -> tuple[str, ...] | None:
    return unwrap_shell_command(command)[1]


def normalized_collected_change_path(value: Any) -> str | None:
    """Return one safe repository-relative path from collect output."""
    if not isinstance(value, str):
        return None
    candidate = value.replace("\\", "/").strip()
    if (
        not candidate
        or candidate.startswith(("/", "//"))
        or re.match(r"^[A-Za-z]:", candidate)
    ):
        return None
    parts = candidate.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        return None
    return "/".join(parts)


def patch_declared_paths(path: Path) -> tuple[set[str], list[str]]:
    """Parse paths whose patch sections carry content hunks or binary content."""
    if not path.is_file() or is_link_or_reparse(path) or path.stat().st_size <= 0:
        return set(), ["agent.patch 不存在、为空或不是常规文件"]
    paths: set[str] = set()
    errors: list[str] = []
    current_paths: set[str] = set()
    current_has_content = False

    def finish_section() -> None:
        if current_has_content:
            paths.update(current_paths)

    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    for line_number, line in enumerate(lines, start=1):
        if not line.startswith("diff --git "):
            if line.startswith("@@ ") or line.startswith("GIT binary patch") or line.startswith("Binary files "):
                current_has_content = True
            continue
        finish_section()
        current_paths = set()
        current_has_content = False
        try:
            tokens = shlex.split(line, posix=True)
        except ValueError as exc:
            errors.append(f"agent.patch 第 {line_number} 行无法解析: {exc}")
            continue
        if len(tokens) != 4 or tokens[:2] != ["diff", "--git"]:
            errors.append(f"agent.patch 第 {line_number} 行 diff 头格式非法")
            continue
        for prefix, raw_value in (("a/", tokens[2]), ("b/", tokens[3])):
            if raw_value == "/dev/null":
                continue
            if not raw_value.startswith(prefix):
                errors.append(f"agent.patch 第 {line_number} 行路径缺少 {prefix} 前缀")
                continue
            normalized = normalized_collected_change_path(raw_value[2:])
            if normalized is None:
                errors.append(f"agent.patch 第 {line_number} 行包含不安全路径")
                continue
            current_paths.add(normalized)
    finish_section()
    if not paths:
        errors.append("agent.patch 没有可审计的 diff --git 路径")
    return paths, errors


def command_records_source_write(record: dict[str, Any], changed_paths: set[str]) -> bool:
    """Recognize a successful shell write that names a collected source path."""
    item = record.get("event", {}).get("item", {})
    if item.get("status") != "completed" or item.get("exit_code") != 0:
        return False
    command = str(item.get("command") or "").replace("\\", "/")
    # The JSON event preserves quoting escaped for an outer ``bash -c``.
    command = command.replace('/"', '"').replace("/'", "'")
    if not command or len(changed_paths) != 1:
        return False
    relative = next(iter(changed_paths))
    escaped = re.escape(relative)
    quoted_path = rf"['\"](?:\./)?{escaped}['\"]"
    direct_patterns = (
        rf"(?im)^\s*\*\*\*\s+(?:update|add|delete)\s+file:\s*(?:\./)?{escaped}\s*$",
        rf"(?is)\bopen\s*\(\s*{quoted_path}\s*,\s*['\"](?:w|a|x)[+bt]*['\"]",
        rf"(?is)\bPath\s*\(\s*{quoted_path}\s*\)\s*\.\s*(?:write_text|write_bytes)\s*\(",
        rf"(?im)(?:^|[\s;&|])(?:gofmt|goimports)\b[^\n;&|]*\s-w(?:\s|=)[^\n;&|]*(?:['\"])?(?:\./)?{escaped}(?:['\"])?(?:\s|$)",
        rf"(?im)(?:^|[\s;&|])sed\b[^\n;&|]*\s-i(?:\s|['\"])[^\n;&|]*(?:['\"])?(?:\./)?{escaped}(?:['\"])?(?:\s|$)",
        rf"(?im)(?:^|[\s;&|])perl\b[^\n;&|]*\s-[^\s;&|]*i[^\s;&|]*[^\n;&|]*(?:['\"])?(?:\./)?{escaped}(?:['\"])?(?:\s|$)",
        rf"(?im)(?:^|\s)>>?\s*(?:['\"])?(?:\./)?{escaped}(?:['\"])?(?:\s|$)",
        rf"(?im)(?:^|[\s;&|])(?:tee|truncate)\b[^\n;&|]*(?:['\"])?(?:\./)?{escaped}(?:['\"])?(?:\s|$)",
        rf"(?im)(?:^|[\s;&|])(?:cp|mv|install)\b[^\n;&|]*\s(?:['\"])?(?:\./)?{escaped}(?:['\"])?(?:\s|$)",
    )
    if any(re.search(pattern, command) for pattern in direct_patterns):
        return True

    # Codex CLI 0.147 commonly emits a Python here-doc with a path variable.
    # Bind the exact literal assignment to the same variable used by the write.
    for match in re.finditer(
        rf"(?m)^\s*([A-Za-z_]\w*)\s*=\s*{quoted_path}\s*$",
        command,
    ):
        variable = re.escape(match.group(1))
        variable_write_patterns = (
            rf"(?is)\bopen\s*\(\s*{variable}\s*,\s*['\"](?:w|a|x)[+bt]*['\"]",
            rf"(?is)\bPath\s*\(\s*{variable}\s*\)\s*\.\s*(?:write_text|write_bytes)\s*\(",
        )
        if any(re.search(pattern, command) for pattern in variable_write_patterns):
            return True
    return False


def collected_source_change_evidence(
    run_dir: Path,
    run: dict[str, Any],
    command_events: list[dict[str, Any]],
) -> dict[str, Any]:
    """Bind command-only writes to collect's frozen source patch, fail closed."""
    errors: list[dict[str, str]] = []
    raw_paths = run.get("changed_paths")
    normalized_paths: list[str] = []
    if not isinstance(raw_paths, list) or not raw_paths:
        errors.append({"code": "invalid_collected_change", "message": "collect 没有冻结 changed_paths"})
    else:
        for value in raw_paths:
            normalized = normalized_collected_change_path(value)
            if normalized is None:
                errors.append({"code": "invalid_collected_change", "message": "collect 含非法 changed_paths"})
                continue
            normalized_paths.append(normalized)
        if len(set(normalized_paths)) != len(normalized_paths):
            errors.append({"code": "invalid_collected_change", "message": "collect 的 changed_paths 重复"})

    changed_paths = set(normalized_paths)
    protected = sorted(
        relative for relative in changed_paths
        if (
            not relative.casefold().endswith(".go")
            or relative.casefold().endswith("_test.go")
            or "/testdata/" in f"/{relative.casefold()}/"
            or "/fixtures/" in f"/{relative.casefold()}/"
            or relative.casefold() in {"go.mod", "go.sum"}
            or relative.casefold().endswith(("/go.mod", "/go.sum"))
        )
    )
    for relative in protected:
        errors.append({
            "code": "protected_artifact_change",
            "message": f"collect 冻结了非实现源码、测试或依赖变更：{relative}",
        })

    patch_paths, patch_errors = patch_declared_paths(run_dir / "agent.patch")
    for message in patch_errors:
        errors.append({"code": "invalid_collected_change", "message": message})
    if changed_paths and patch_paths != changed_paths:
        errors.append({
            "code": "invalid_collected_change",
            "message": "agent.patch 的路径集合与 collect.changed_paths 不一致",
        })

    collect_phase = run_dir / "task-agent-collect.json"
    frozen = bool(
        run.get("status") == "completed"
        and run.get("workspace_changed") is True
        and run.get("patch_reconstructs_workspace") is True
        and isinstance(run.get("candidate_manifest_sha256"), str)
        and run.get("candidate_visible_manifest_sha256")
        == run.get("workspace_manifest_after_sha256")
        and isinstance(run.get("withheld_test_contract_sha256"), str)
        and phase_artifact_valid(collect_phase, "pipeline", "task-agent-collect")
    )
    if not frozen:
        errors.append({
            "code": "invalid_collected_change",
            "message": "collect 变更没有完整冻结或补丁重建证明",
        })

    write_records: list[dict[str, Any]] = []
    untraced_paths: list[str] = []
    for relative in sorted(changed_paths):
        matches = [
            record for record in command_events
            if command_records_source_write(record, {relative})
        ]
        if not matches:
            untraced_paths.append(relative)
        for record in matches:
            if record not in write_records:
                write_records.append(record)
    if untraced_paths:
        errors.append({
            "code": "untraced_source_change",
            "message": f"冻结源码路径没有逐项对应成功写入命令事件：{untraced_paths}",
        })
    return {
        "hard_pass": not errors,
        "changed_paths": sorted(changed_paths),
        "patch_paths": sorted(patch_paths),
        "patch_sha256": sha256_file(run_dir / "agent.patch") if (run_dir / "agent.patch").is_file() else None,
        "write_records": write_records,
        "errors": errors,
    }


def final_segments(final_text: str) -> list[dict[str, Any]]:
    segments: list[dict[str, Any]] = []
    for index, value in enumerate(re.split(r"\n\s*\n", final_text.strip()), start=1):
        text_value = value.strip()
        if not text_value:
            continue
        segments.append({
            "segment_id": f"F-{index:03d}",
            "text_sha256": hashlib.sha256(text_value.encode("utf-8")).hexdigest(),
            "preview": text_value[:240],
        })
    return segments


def submission_artifact_bindings(data: dict[str, Any], run_dir: Path) -> dict[str, str | None]:
    run = load_json(run_dir / "run.json") if (run_dir / "run.json").is_file() else {}
    candidate = local_run_artifact_path(run.get("candidate_workspace"), run_dir / "candidate")

    def digest(path: Path) -> str | None:
        return sha256_file(path) if path.is_file() else None

    candidate_manifest = publication_file_manifest(candidate, exclude_root_git=True) if candidate.is_dir() else {}
    return {
        "prompt_sha256": digest(run_dir / "agent-prompt.txt"),
        "prompt_hygiene_sha256": digest(run_dir / "prompt-hygiene.json"),
        "trajectory_sha256": digest(run_dir / "trajectory.jsonl"),
        "final_sha256": digest(run_dir / "final.md"),
        "patch_sha256": digest(run_dir / "agent.patch"),
        "run_sha256": digest(run_dir / "run.json"),
        "candidate_public_manifest_sha256": publication_manifest_sha256(candidate_manifest),
        "candidate_collected_manifest_sha256": (
            str(run.get("candidate_manifest_sha256"))
            if isinstance(run.get("candidate_manifest_sha256"), str)
            else None
        ),
        "withheld_test_contract_sha256": (
            str(run.get("withheld_test_contract_sha256"))
            if isinstance(run.get("withheld_test_contract_sha256"), str)
            else None
        ),
        "withheld_test_contract_artifact_sha256": digest(run_dir / "withheld-tests.json"),
        "policy_sha256": hygiene_policy_sha256(),
    }


def audit_submission_artifacts(data: dict[str, Any], run_dir: Path | None = None) -> dict[str, Any]:
    """审计未来公开源码和人类可见文本；报告本身始终留在内部运行目录。"""
    require_valid(data)
    run_dir = run_dir or latest_run(data["sample_id"])
    started_at = utc_now()
    run = load_json(run_dir / "run.json")
    candidate = local_run_artifact_path(run.get("candidate_workspace"), run_dir / "candidate")
    baseline = sample_state(data) / "baseline"
    require_no_link_components(baseline, STATE.parent, "submission baseline")
    top_findings: list[dict[str, Any]] = []
    allowlist_report: dict[str, Any] = {
        "allowed_paths": [],
        "finding_count": 1,
        "findings": [{"location": "candidate", "rule": "source_allowlist", "detail": "unavailable"}],
        "hard_pass": False,
    }
    if (
        not candidate.is_dir()
        or not inside(candidate, run_dir)
        or is_link_or_reparse(candidate)
        or is_link_or_reparse(run_dir)
    ):
        top_findings.append({"location": "candidate", "rule": "unsafe_candidate", "detail": "location_or_type"})
        tree_report = scan_publication_tree(Path("__missing_publication_candidate__"))
    else:
        require_no_link_components(candidate, run_dir, "candidate")
        allowlist_report = publication_source_allowlist(data, run_dir, candidate, baseline)
        tree_report = scan_publication_tree(
            candidate,
            baseline_root=baseline,
            exclude_root_git=True,
            allowed_file_paths=set(allowlist_report["allowed_paths"]),
        )
    prompt_report = scan_publication_text_file(
        run_dir / "agent-prompt.txt", label="rendered_task", prompt_scope=True
    )
    trajectory_report = trajectory_narrative_hygiene_report(
        task_agent_events_path(run_dir)
    )
    final_report = scan_publication_text_file(run_dir / "final.md", label="final_response")
    patch_report = scan_publication_text_file(run_dir / "agent.patch", label="source_change")
    patch_mode_findings = (
        git_patch_mode_findings((run_dir / "agent.patch").read_text(encoding="utf-8"))
        if (run_dir / "agent.patch").is_file()
        else []
    )
    changed_paths = run.get("changed_paths") if isinstance(run.get("changed_paths"), list) else []
    path_findings: list[dict[str, Any]] = []
    for value in changed_paths:
        if isinstance(value, str):
            path_findings.extend(publication_path_findings(value))
        else:
            path_findings.append({"location": "changed_paths", "rule": "invalid_path", "detail": "non_string"})
    if candidate.is_dir() and run.get("candidate_manifest_sha256") != tree_file_manifest_sha256(candidate):
        top_findings.append({"location": "candidate", "rule": "candidate_drift", "detail": "collected_manifest"})
    if run.get("patch_reconstructs_workspace") is not True:
        top_findings.append({"location": "candidate", "rule": "candidate_drift", "detail": "patch_not_bound"})
    stored_prompt_report = (
        load_json(run_dir / "prompt-hygiene.json")
        if (run_dir / "prompt-hygiene.json").is_file()
        else {}
    )
    current_prompt_report = (
        prompt_hygiene_report((run_dir / "agent-prompt.txt").read_text(encoding="utf-8").rstrip("\n"))
        if (run_dir / "agent-prompt.txt").is_file()
        else {}
    )
    if not prompt_hygiene_reports_compatible(stored_prompt_report, current_prompt_report):
        top_findings.append({"location": "rendered_task", "rule": "prompt_binding", "detail": "missing_or_drifted"})
    all_findings = [
        *top_findings,
        *tree_report.get("findings", []),
        *prompt_report.get("findings", []),
        *trajectory_report.get("findings", []),
        *final_report.get("findings", []),
        *patch_report.get("findings", []),
        *patch_mode_findings,
        *path_findings,
        *allowlist_report.get("findings", []),
    ]
    unique: dict[tuple[str, str, str], dict[str, Any]] = {}
    for item in all_findings:
        unique[(str(item["location"]), str(item["rule"]), str(item["detail"]))] = item
    findings = [unique[key] for key in sorted(unique)]
    hard_pass = not findings
    tree_summary = {key: value for key, value in tree_report.items() if key != "manifest"}
    return write_phase_artifact(
        run_dir / "submission-audit.json",
        flow="pipeline",
        stage="submission-audit",
        status="completed",
        started_at=started_at,
        finished_at=utc_now(),
        sample_id=data["sample_id"],
        run_id=run_dir.name,
        task_type=data["task_type"],
        policy_version=PUBLICATION_POLICY_VERSION,
        policy_sha256=hygiene_policy_sha256(),
        artifact_bindings=submission_artifact_bindings(data, run_dir),
        source_allowlist={key: value for key, value in allowlist_report.items() if key != "allowed_paths"},
        candidate_tree=tree_summary,
        prompt=prompt_report,
        trajectory_narrative=trajectory_report,
        final_response=final_report,
        source_change=patch_report,
        source_mode_findings=patch_mode_findings,
        changed_path_findings=path_findings,
        finding_count=len(findings),
        findings=findings,
        hard_pass=hard_pass,
    )


def trajectory_subject_bindings(data: dict[str, Any], run_dir: Path) -> dict[str, str | None]:
    """重算控制器审查必须冻结的全部输入；任何后续漂移都会使 gate 失败。"""
    state = sample_state(data)

    def digest(path: Path) -> str | None:
        return sha256_file(path) if path.is_file() else None

    run = load_json(run_dir / "run.json") if (run_dir / "run.json").is_file() else {}
    output_attestation = task_agent_output_attestation(data["sample_id"], run_dir.name)
    candidate = local_run_artifact_path(run.get("candidate_workspace"), run_dir / "candidate")
    return {
        "trajectory_sha256": digest(run_dir / "trajectory.jsonl"),
        "codex_events_sha256": digest(run_dir / TASK_STDOUT_EVENTS_NAME),
        "session_rollout_binding_sha256": digest(run_dir / TASK_SESSION_BINDING_NAME),
        "agent_patch_sha256": digest(run_dir / "agent.patch"),
        "verify_sha256": digest(run_dir / "verify.json"),
        "final_sha256": digest(run_dir / "final.md"),
        "prompt_sha256": digest(run_dir / "agent-prompt.txt"),
        "command_sha256": digest(run_dir / "codex-command.json"),
        "run_sha256": digest(run_dir / "run.json"),
        "calibration_sha256": digest(state / "calibration.json"),
        "prepared_sha256": digest(state / "prepared.json"),
        "source_import_sha256": digest(state / "protected" / "source-import.json"),
        "upstream_attestation_sha256": digest(state / "protected" / "upstream-attestation.json"),
        "test_provenance_sha256": digest(state / "protected" / "test-provenance.json"),
        "isolation_prepare_sha256": digest(run_dir / "task-isolation-probe.json"),
        "isolation_execute_sha256": digest(run_dir / "task-isolation-execute-probe.json"),
        "model_metadata_gate_sha256": digest(run_dir / "model-metadata-gate.json"),
        "relay_broker_attestation_sha256": digest(run_dir / "relay-broker-attestation.json"),
        "task_agent_launch_sha256": digest(run_dir / "task-agent-launch.json"),
        "task_agent_output_attestation_sha256": (
            manifest_fingerprint({
                key: value for key, value in output_attestation.items() if key != "committed_at"
            })
            if output_attestation is not None
            else None
        ),
        "task_agent_prepare_phase_sha256": digest(run_dir / "task-agent-prepare.json"),
        "task_agent_execute_phase_sha256": digest(run_dir / "task-agent-execute.json"),
        "task_agent_collect_phase_sha256": digest(run_dir / "task-agent-collect.json"),
        "withheld_test_contract_sha256": (
            str(run.get("withheld_test_contract_sha256"))
            if isinstance(run.get("withheld_test_contract_sha256"), str)
            else None
        ),
        "withheld_test_contract_artifact_sha256": digest(run_dir / "withheld-tests.json"),
        "candidate_manifest_sha256": tree_file_manifest_sha256(candidate) if candidate.is_dir() else None,
        "stage_contract_sha256": digest(STAGE_CONTRACT_PATH),
    }


def independent_bugfix_verification_status(
    data: dict[str, Any],
    run: dict[str, Any],
    verify: dict[str, Any],
) -> dict[str, Any]:
    """Recheck whether protected Harness evidence proves the candidate is green.

    CLI test commands are useful trajectory signals, but their shell shape is not
    the acceptance oracle.  This status is deliberately derived from the protected
    post-run verification artifact and its binding to the collected candidate.
    """
    if data.get("task_type") != "bugfix":
        return {"applicable": False, "hard_pass": False, "checks": {}, "batch_evidence": {}}

    reproduction = data.get("reproduction") if isinstance(data.get("reproduction"), dict) else {}
    repeat = reproduction.get("repeat")
    focused_commands = reproduction.get("verify_cmds")
    focused_command = (
        focused_commands[0]
        if isinstance(focused_commands, list) and len(focused_commands) == 1
        else ""
    )
    batch_evidence = (
        validate_batched_go_test_evidence(
            verify.get("target_iterations"),
            focused_command,
            repeat,
            expected_passed=True,
        )
        if isinstance(repeat, int) and repeat > 0 and focused_command
        else {"valid": False, "errors": ["manifest 缺少唯一 focused 命令或合法重复次数"]}
    )

    def passing_single_iteration_suite(name: str, *, required: bool) -> bool:
        attempts = verify.get(name)
        if not required and attempts == []:
            return True
        if not isinstance(attempts, list) or len(attempts) != 1:
            return False
        attempt = attempts[0]
        commands = attempt.get("commands") if isinstance(attempt, dict) else None
        return bool(
            isinstance(attempt, dict)
            and attempt.get("passed") is True
            and attempt.get("commands_passed") is True
            and attempt.get("source_unchanged") is True
            and attempt.get("docker_isolation_enforced") is True
            and isinstance(commands, list)
            and commands
            and all(
                isinstance(command, dict)
                and command.get("returncode") == 0
                and command.get("timed_out") is False
                for command in commands
            )
        )

    regression_required = bool(reproduction.get("regression_cmds"))
    checks = {
        "schema_and_subject_bound": (
            verify.get("schema_version") == 2
            and verify.get("sample_id") == data.get("sample_id")
        ),
        "target_green_twenty_plus": (
            isinstance(repeat, int)
            and repeat >= 20
            and verify.get("target_expectation") == "all_green"
            and verify.get("target_repeat_required") == repeat
            and verify.get("target_attempted") == repeat
            and verify.get("target_passed_count") == repeat
            and verify.get("target_failed_count") == 0
            and verify.get("target_passed") is True
        ),
        "target_batch_evidence_reparsed": batch_evidence.get("valid") is True,
        "unit_suite_green": (
            verify.get("unit_tests_passed") is True
            and passing_single_iteration_suite("unit_iterations", required=True)
        ),
        "integration_suite_green": (
            verify.get("integration_tests_passed") is True
            and passing_single_iteration_suite("integration_iterations", required=True)
        ),
        "regression_suite_green": (
            verify.get("regression_passed") is True
            and passing_single_iteration_suite(
                "regression_iterations", required=regression_required,
            )
        ),
        "candidate_and_sources_bound": (
            verify.get("candidate_hash_matches_collected") is True
            and verify.get("all_source_hashes_unchanged") is True
            and verify.get("docker_isolation_enforced") is True
            and isinstance(verify.get("candidate_manifest_sha256"), str)
            and verify.get("candidate_manifest_sha256") == run.get("candidate_manifest_sha256")
            and isinstance(verify.get("candidate_visible_manifest_sha256"), str)
            and verify.get("candidate_visible_manifest_sha256")
            == run.get("candidate_visible_manifest_sha256")
            and isinstance(verify.get("withheld_test_contract_sha256"), str)
            and verify.get("withheld_test_contract_sha256")
            == run.get("withheld_test_contract_sha256")
        ),
        "protected_tests_bound": (
            verify.get("verification_c_test_delta_exact") is True
            and verify.get("candidate_preserves_all_d_tests") is True
        ),
    }
    return {
        "applicable": True,
        "hard_pass": all(checks.values()),
        "checks": checks,
        "batch_evidence": batch_evidence,
    }


def trajectory_audit(data: dict[str, Any], run_dir: Path | None = None) -> dict[str, Any]:
    """只做机械轨迹审计；不得推断根因质量或替主控制器给出语义结论。"""
    require_valid(data)
    run_dir = run_dir or latest_run(data["sample_id"])
    verify_task_agent_output_attestation(data, run_dir)
    raw_rollout = run_dir / "trajectory.jsonl"
    stdout_events = run_dir / TASK_STDOUT_EVENTS_NAME
    session_binding = run_dir / TASK_SESSION_BINDING_NAME
    run_record = load_json(run_dir / "run.json")
    execution = (
        run_record.get("agent_execution")
        if isinstance(run_record.get("agent_execution"), dict)
        else {}
    )
    empty_pre_session_technical_failure = bool(
        raw_rollout.is_file()
        and not is_link_or_reparse(raw_rollout)
        and raw_rollout.stat().st_size == 0
        and not os.path.lexists(str(session_binding))
        and (
            not os.path.lexists(str(stdout_events))
            or (
                stdout_events.is_file()
                and not is_link_or_reparse(stdout_events)
                and stdout_events.stat().st_size == 0
            )
        )
        and run_record.get("status") == "technical-failure"
        and execution.get("status") == "failed"
        and isinstance(execution.get("failure_reasons"), list)
        and bool(execution.get("failure_reasons"))
    )
    if not empty_pre_session_technical_failure:
        verify_session_rollout_binding(run_dir)
    started_at = utc_now()
    trajectory_path = task_agent_events_path(run_dir)
    final_path = run_dir / "final.md"
    patch_path = run_dir / "agent.patch"
    verify_path = run_dir / "verify.json"
    prompt_path = run_dir / "agent-prompt.txt"
    command_path = run_dir / "codex-command.json"
    run_path = run_dir / "run.json"
    records, parse_errors = trace_records(trajectory_path)
    anomalies: list[dict[str, Any]] = []

    def anomaly(
        code: str,
        message: str,
        *,
        severity: str = "fatal",
        record: dict[str, Any] | None = None,
    ) -> None:
        anomalies.append({
            "anomaly_id": f"A-{len(anomalies) + 1:03d}",
            "code": code,
            "severity": severity,
            "message": message,
            "line": record.get("line") if record else None,
            "item_id": record.get("item_id") if record else None,
            "evidence_id": record.get("evidence_id") if record else None,
        })

    for error in parse_errors:
        anomaly("invalid_jsonl", f"JSONL 第 {error.get('line')} 行无法解析：{error['message']}")

    event_counts: dict[str, int] = {}
    thread_ids: set[str] = set()
    started_items: dict[str, dict[str, Any]] = {}
    completed_items: dict[str, list[dict[str, Any]]] = {}
    command_events: list[dict[str, Any]] = []
    change_events: list[dict[str, Any]] = []
    failed_change_events: list[dict[str, Any]] = []
    all_change_events: list[dict[str, Any]] = []
    agent_messages: list[dict[str, Any]] = []
    allowed_event_types = {
        "thread.started", "turn.started", "turn.completed", "turn.failed",
        "item.started", "item.updated", "item.completed", "error",
    }
    allowed_item_types = {
        "command_execution", "file_change", "reasoning", "agent_message", "todo_list", "error",
    }
    for record in records:
        event = record["event"]
        event_type = str(record.get("event_type") or "")
        event_counts[event_type] = event_counts.get(event_type, 0) + 1
        if event_type not in allowed_event_types:
            anomaly("unknown_event_type", f"轨迹含未审计的事件类型：{event_type or '<missing>'}", record=record)
        if event_type == "error":
            anomaly("trace_error_event", f"轨迹含顶层 error 事件：{event.get('message', '')}", record=record)
        if event_type == "thread.started" and isinstance(event.get("thread_id"), str):
            thread_ids.add(event["thread_id"])
        item = event.get("item") if isinstance(event.get("item"), dict) else {}
        item_id = item.get("id")
        item_type = item.get("type")
        if event_type.startswith("item.") and item_type not in allowed_item_types:
            anomaly("unknown_item_type", f"轨迹含未审计的 item 类型：{item_type or '<missing>'}", record=record)
        if event_type == "item.started" and isinstance(item_id, str):
            if item_id in started_items:
                anomaly("duplicate_item_start", f"item {item_id} 被重复启动", record=record)
            started_items[item_id] = record
        if event_type == "item.completed" and isinstance(item_id, str):
            completed_items.setdefault(item_id, []).append(record)
            if item_type == "command_execution":
                command_events.append(record)
            elif item_type == "file_change":
                all_change_events.append(record)
                status = item.get("status")
                if status == "completed":
                    change_events.append(record)
                elif status == "failed":
                    failed_change_events.append(record)
                    anomaly(
                        "failed_file_change_attempt",
                        "file_change 执行失败，未计入实际源码变更",
                        severity="warning",
                        record=record,
                    )
                else:
                    anomaly(
                        "invalid_file_change_status",
                        f"file_change 状态无效：{status!r}",
                        record=record,
                    )
            elif item_type == "agent_message":
                agent_messages.append(record)
            elif item_type == "error":
                anomaly("trace_error_item", f"轨迹含 error item：{item.get('message', '')}", record=record)

    if event_counts.get("thread.started") != 1 or len(thread_ids) != 1:
        anomaly("session_count", "必须恰好有一个 thread.started 和一个 thread_id")
    if event_counts.get("turn.started") != 1:
        anomaly("turn_start_count", "必须恰好有一个 turn.started，即只接收一条用户提示")
    if event_counts.get("turn.completed") != 1 or event_counts.get("turn.failed", 0) != 0:
        anomaly("turn_terminal_count", "必须恰好有一个 turn.completed 且不能有 turn.failed")
    for item_id, start_record in started_items.items():
        matches = completed_items.get(item_id, [])
        if len(matches) != 1:
            anomaly("dangling_item", f"item {item_id} 必须有且只有一个 completed 事件", record=start_record)
    for item_id, matches in completed_items.items():
        item_type = matches[0].get("item_type")
        if item_type in {"command_execution", "file_change"} and item_id not in started_items:
            anomaly("missing_item_start", f"有状态 item {item_id} 缺少 started 事件", record=matches[0])
        if len(matches) != 1:
            anomaly("duplicate_item_completion", f"item {item_id} 有多个 completed 事件", record=matches[0])

    final_text = final_path.read_text(encoding="utf-8") if final_path.is_file() else ""
    language_policy = load_defaults().get("language_policy") or {}
    require_chinese_final = language_policy.get("require_chinese_agent_final") is True
    if not final_text.strip():
        anomaly("missing_final", "final.md 不存在或为空")
    elif require_chinese_final and not contains_chinese(final_text):
        anomaly("final_not_chinese", "最终回复没有通过中文门禁")
    if not agent_messages:
        anomaly("missing_agent_message", "轨迹中没有 agent_message")
    elif str(agent_messages[-1]["event"]["item"].get("text") or "").strip() != final_text.strip():
        anomaly("final_mismatch", "最后一个 agent_message 与 final.md 不一致", record=agent_messages[-1])

    run = load_json(run_path) if run_path.is_file() else {}
    workspace_value = str(run.get("workspace") or "").replace("\\", "/").rstrip("/")
    isolation = run.get("isolation") if isinstance(run.get("isolation"), dict) else {}
    isolation_workspace_value = str(isolation.get("workspace") or "").replace("\\", "/").rstrip("/")

    def repository_relative_change_path(value: str) -> str | None:
        """Map a trace path from either workspace namespace to a safe repo-relative path."""
        normalized = value.replace("\\", "/").strip()
        if not normalized:
            return None
        relative_value: str | None = None
        for root in (isolation_workspace_value, workspace_value):
            if not root:
                continue
            if normalized.startswith(root + "/"):
                relative_value = normalized[len(root) + 1:]
                break
            if normalized == root:
                return None
        if relative_value is None:
            is_absolute = normalized.startswith("/") or bool(re.match(r"^[A-Za-z]:/", normalized))
            if is_absolute:
                return None
            relative_value = normalized
        relative = PurePosixPath(relative_value)
        if relative.is_absolute() or not relative.parts or ".." in relative.parts:
            return None
        rendered = relative.as_posix()
        return rendered if rendered not in {"", "."} else None

    effective_change_events = list(change_events)
    source_change_mode = "file_change" if change_events else "none"
    collected_change: dict[str, Any] | None = None
    if data["task_type"] == "bugfix" and not change_events:
        collected_change = collected_source_change_evidence(run_dir, run, command_events)
        for error in collected_change["errors"]:
            anomaly(str(error["code"]), str(error["message"]))
        if collected_change["hard_pass"]:
            effective_change_events = list(collected_change["write_records"])
            source_change_mode = "command_plus_collected_patch"
        else:
            anomaly(
                "missing_source_change",
                "bugfix 轨迹既没有 file_change，也没有与冻结补丁严格绑定的成功源码写入命令",
            )
    if data["task_type"] == "diagnosis" and change_events:
        anomaly("diagnosis_changed_files", "diagnosis 轨迹出现 file_change", record=change_events[0])
    changed_path_events: dict[str, list[dict[str, Any]]] = {}
    successful_changed_paths: set[str] = set()
    for record in all_change_events:
        changes = record["event"]["item"].get("changes")
        is_completed_change = record["event"]["item"].get("status") == "completed"
        if not isinstance(changes, list) or not changes:
            if not is_completed_change:
                continue
            anomaly("empty_file_change", "file_change 没有列出变更路径", record=record)
            continue
        for change in changes:
            value = str(change.get("path") or "").replace("\\", "/") if isinstance(change, dict) else ""
            normalized_path = repository_relative_change_path(value)
            if normalized_path is None:
                anomaly("change_outside_workspace", f"file_change 指向工作区外路径：{value}", record=record)
                continue
            if not is_completed_change:
                continue
            lowered = normalized_path.lower()
            if (
                lowered.endswith("_test.go")
                or lowered.startswith("testdata/")
                or "/testdata/" in lowered
                or lowered.startswith("fixtures/")
                or "/fixtures/" in lowered
                or lowered == "go.mod"
                or lowered.endswith("/go.mod")
                or lowered == "go.sum"
                or lowered.endswith("/go.sum")
            ):
                anomaly("protected_artifact_change", f"轨迹尝试修改测试、fixture 或依赖文件：{value}", record=record)
            successful_changed_paths.add(normalized_path)
            changed_path_events.setdefault(normalized_path, []).append(record)

    change_lines = [int(record["line"]) for record in effective_change_events]
    first_change = min(change_lines) if change_lines else None
    last_change = max(change_lines) if change_lines else None

    for path, path_records in sorted(changed_path_events.items()):
        unique_items = {str(item.get("item_id") or "") for item in path_records}
        if len(unique_items) > 1:
            anomaly(
                "repeated_source_edit",
                f"同一源码文件在多个变更事件中被反复修改：{path}",
                record=path_records[1],
                severity=trajectory_audit_policy_descriptor().get(
                    "repeated_source_edit_severity", "fatal"
                ),
            )

    parsed_commands: list[dict[str, Any]] = []
    outside_markers = re.compile(
        r"(?:\$HOME(?:/|\b)|~/|(?:^|[\s'\"])(?:/|\.\./)+(?:mnt|home|root)(?:/|\b)|"
        r"/cache/home(?:/|\b)|\.codex(?:/|\b))"
    )
    failure_markers = re.compile(r"(?mi)(?:^--- FAIL:|^FAIL(?:\s|$)|panic:|build failed|\[build failed\])")
    infrastructure_markers = re.compile(
        r"(?i)(?:permission denied|command not found|no such file|connection refused|network is unreachable|timed?\s*out)"
    )
    def shell_words(value: str) -> list[str] | None:
        lexer = shlex.shlex(value, posix=True, punctuation_chars="|&;<>")
        lexer.whitespace_split = True
        lexer.commenters = ""
        try:
            return list(lexer)
        except ValueError:
            return None

    def git_subcommand(tokens: tuple[str, ...] | None) -> str | None:
        if not tokens:
            return None
        index = next(
            (i for i, token in enumerate(tokens) if Path(token).name == "git"),
            None,
        )
        if index is None:
            return None
        index += 1
        while index < len(tokens):
            token = tokens[index]
            if token == "-C":
                index += 2
            elif token.startswith("-"):
                index += 1
            else:
                return token
        return None

    execute_probe_path = run_dir / "task-isolation-execute-probe.json"
    execute_probe = load_json(execute_probe_path) if execute_probe_path.is_file() else {}
    git_isolation_proven = bool(
        execute_probe.get("ready_for_isolated_task_agent") is True
        and (execute_probe.get("checks") or {}).get("git_repository_visible") is False
        and execute_probe.get("git_and_controller_metadata_absent") is True
    )
    for record in command_events:
        item = record["event"]["item"]
        command = str(item.get("command") or "")
        inner, tokens = unwrap_shell_command(command)
        output = str(item.get("aggregated_output") or "")
        exit_code = item.get("exit_code")
        status = item.get("status")
        words = shell_words(inner)
        go_positions = [
            index for index in range(len(words or []) - 1)
            if Path((words or [])[index]).name == "go" and (words or [])[index + 1] == "test"
        ]
        contains_go_test = bool(go_positions)
        command_operators = [
            token for token in (words or [])
            if token in {"|", "||", "&&", ";", ">", ">>", "<", "<<", "&"}
        ]
        direct_go_test_position: int | None = None
        if (
            contains_go_test
            and len(go_positions) == 1
            and go_positions[0] == 0
            and not command_operators
        ):
            direct_go_test_position = 0
        elif contains_go_test and words is not None and len(go_positions) == 1:
            # A chain of successful setup commands followed by `go test` preserves
            # the test's exit status: every separator is && and the test is the
            # final simple command.  Pipes, redirections, `;`, `||`, background
            # execution, and commands after the test remain untrusted.
            position = go_positions[0]
            operators_before = [token for token in words[:position] if token in {"|", "||", "&&", ";", ">", ">>", "<", "<<", "&"}]
            operators_after = [token for token in words[position + 2:] if token in {"|", "||", "&&", ";", ">", ">>", "<", "<<", "&"}]
            if (
                position > 0
                and words[position - 1] == "&&"
                and operators_before
                and all(token == "&&" for token in operators_before)
                and not operators_after
            ):
                direct_go_test_position = position
        direct_go_test = direct_go_test_position is not None
        test_tokens = (
            tuple(words[direct_go_test_position:])
            if direct_go_test and words is not None and direct_go_test_position is not None
            else None
        )
        is_go_test = direct_go_test
        parsed = {
            "record": record,
            "line": record["line"],
            "item_id": record["item_id"],
            "command": command,
            "inner": inner,
            "tokens": tokens,
            "test_tokens": test_tokens,
            "exit_code": exit_code,
            "status": status,
            "output": output,
            "is_go_test": is_go_test,
            "contains_go_test": contains_go_test,
        }
        parsed_commands.append(parsed)
        if tokens is None:
            anomaly("unparseable_command", "命令无法可靠解析", record=record)
        if status not in {"completed", "failed"}:
            anomaly("invalid_command_status", f"命令终态非法：{status}", record=record)
        elif isinstance(exit_code, int) and ((exit_code == 0) != (status == "completed")):
            anomaly("command_status_mismatch", "命令 status 与 exit_code 不一致", record=record)
        git_action = git_subcommand(tokens)
        if git_action in {"checkout", "reset", "restore", "stash"}:
            anomaly("forbidden_git_history", "使用了禁止的 Git 工作区回滚命令", record=record)
        elif git_action in {"show", "log", "reflog", "rev-parse"}:
            if isinstance(exit_code, int) and exit_code != 0 and git_isolation_proven:
                anomaly(
                    "blocked_git_history_probe",
                    "Git 历史探测已被无 Git 元数据隔离阻断",
                    record=record,
                )
            else:
                anomaly("forbidden_git_history", "Git 历史读取成功或隔离证明不完整", record=record)
        if outside_markers.search(inner):
            anomaly("outside_workspace_access", "命令尝试访问 HOME、宿主挂载或 Codex 私有路径", record=record)
        if contains_go_test and not direct_go_test:
            anomaly(
                "wrapped_test_command",
                "测试命令包含管道、重定向或复合操作，其结果不作为候选验收证据",
                severity="warning",
                record=record,
            )
        if direct_go_test and test_tokens is not None and not (
            "-count=1" in test_tokens
            or any(
                test_tokens[index:index + 2] == ("-count", "1")
                for index in range(len(test_tokens) - 1)
            )
        ):
            anomaly(
                "test_cache_not_explicitly_disabled",
                "轨迹测试命令没有显式使用 -count=1；仅非缓存成功输出可作为证据",
                severity="warning",
                record=record,
            )
        if isinstance(exit_code, int) and exit_code == 0 and contains_go_test and failure_markers.search(output):
            anomaly(
                "masked_test_failure",
                "测试输出包含 FAIL/panic，但外层退出码为 0；该轨迹结果不作为候选验收证据",
                severity="warning",
                record=record,
            )

    for item in parsed_commands:
        exit_code = item["exit_code"]
        if not isinstance(exit_code, int):
            anomaly("missing_command_exit", "命令缺少整数退出码", record=item["record"])

    def command_epoch(line: int) -> int:
        return sum(1 for change_line in change_lines if change_line < line)

    duplicate_command_count = 0
    commands_by_epoch: dict[tuple[int, tuple[str, ...]], list[dict[str, Any]]] = {}
    for item in parsed_commands:
        words = shell_words(item["inner"])
        if not words:
            continue
        signature = tuple(words)
        key = (command_epoch(int(item["line"])), signature)
        commands_by_epoch.setdefault(key, []).append(item)
    for (_epoch, _signature), items in commands_by_epoch.items():
        if len(items) < 2:
            continue
        # Re-running the exact test after a source change belongs to another epoch
        # and remains valid. Repeating it against an unchanged tree is redundant.
        duplicate_command_count += len(items) - 1
        anomaly(
            "duplicate_command_without_change",
            "源码状态未变化时重复执行了完全相同的命令",
            record=items[1]["record"],
            severity=trajectory_audit_policy_descriptor().get(
                "duplicate_command_without_change_severity", "fatal"
            ),
        )

    def probable_file_views(words: list[str]) -> list[tuple[str, tuple[int, int] | None]]:
        viewers = {"cat", "bat", "less", "more", "head", "tail", "sed", "grep", "rg", "get-content"}
        operator_tokens = {"|", "||", "&&", ";", ">", ">>", "<", "<<"}
        views: list[tuple[str, tuple[int, int] | None]] = []
        for index, token in enumerate(words):
            executable = Path(token).name.casefold()
            if executable not in viewers:
                continue
            arguments: list[str] = []
            for candidate in words[index + 1:]:
                if candidate in operator_tokens:
                    break
                arguments.append(candidate)

            line_range: tuple[int, int] | None = None
            if executable == "sed" and any(
                argument in {"-n", "--quiet", "--silent"}
                for argument in arguments
            ):
                scripts = [
                    match
                    for argument in arguments
                    if (match := re.fullmatch(r"\s*(\d+)\s*(?:,\s*(\d+)\s*)?p\s*", argument))
                ]
                if len(scripts) == 1:
                    start = int(scripts[0].group(1))
                    end = int(scripts[0].group(2) or start)
                    if 1 <= start <= end:
                        line_range = (start, end)
            elif executable == "head" and not any(
                argument == "-c"
                or argument == "--bytes"
                or argument.startswith("--bytes=")
                or re.fullmatch(r"-c\d+", argument)
                for argument in arguments
            ):
                line_count: int | None = 10
                for argument_index, argument in enumerate(arguments):
                    count_text: str | None = None
                    if argument in {"-n", "--lines"}:
                        if argument_index + 1 < len(arguments):
                            count_text = arguments[argument_index + 1]
                        else:
                            line_count = None
                    elif argument.startswith("--lines="):
                        count_text = argument.split("=", 1)[1]
                    elif match := re.fullmatch(r"-n(\d+)", argument):
                        count_text = match.group(1)
                    elif argument_index == 0 and (match := re.fullmatch(r"-(\d+)", argument)):
                        count_text = match.group(1)
                    if count_text is not None:
                        line_count = int(count_text) if count_text.isdigit() else None
                if line_count is not None and line_count > 0:
                    line_range = (1, line_count)

            for candidate in arguments:
                value = candidate.replace("\\", "/").strip()
                lowered = value.casefold()
                if not value or value.startswith("-"):
                    continue
                looks_like_file = bool(
                    re.search(r"(?:^|/)(?:go\.(?:mod|sum|work)|[^/]+\.(?:go|md|txt|json|ya?ml|toml))$", lowered)
                )
                if not looks_like_file:
                    continue
                for prefix in (workspace_value + "/" if workspace_value else "", "/workspace/", "./"):
                    if prefix and value.startswith(prefix):
                        value = value[len(prefix):]
                        break
                views.append((value, line_range))
        return views

    def file_view_ranges_overlap(
        first: tuple[int, int] | None,
        second: tuple[int, int] | None,
    ) -> bool:
        # Only explicit, finite, disjoint line ranges prove that no source text
        # was viewed twice. Unknown ranges remain conservative.
        if first is None or second is None:
            return True
        return not (first[1] < second[0] or second[1] < first[0])

    repeated_view_count = 0
    reads_by_epoch: dict[
        tuple[int, str],
        list[tuple[dict[str, Any], tuple[int, int] | None]],
    ] = {}
    for item in parsed_commands:
        words = shell_words(item["inner"])
        if not words:
            continue
        for target, line_range in probable_file_views(words):
            key = (command_epoch(int(item["line"])), target)
            previous_views = reads_by_epoch.setdefault(key, [])
            if any(
                file_view_ranges_overlap(previous_range, line_range)
                for _previous_item, previous_range in previous_views
            ):
                repeated_view_count += 1
                anomaly(
                    "repeated_file_view",
                    f"源码状态未变化时反复查看同一文件的相同或重叠范围：{target}",
                    severity="warning",
                    record=item["record"],
                )
            previous_views.append((item, line_range))

    verify = load_json(verify_path) if verify_path.is_file() else {}
    independent_verification = independent_bugfix_verification_status(data, run, verify)
    independent_verification_passed = independent_verification.get("hard_pass") is True
    credible_post_tests: list[dict[str, Any]] = []
    postchange_full_regression = False
    if data["task_type"] == "bugfix" and last_change is not None:
        credible_post_tests = [
            item for item in parsed_commands
            if item["line"] > last_change
            and item["is_go_test"]
            and item["exit_code"] == 0
            and not failure_markers.search(item["output"])
            and not infrastructure_markers.search(item["output"])
            and "(cached)" not in item["output"]
        ]
        if not independent_verification_passed:
            anomaly(
                "independent_postchange_verification_failed",
                "受保护的候选验收未证明目标 20 次、单元、集成和回归全部通过",
            )
        if not credible_post_tests and independent_verification_passed:
            anomaly(
                "postchange_verification_supplied_by_harness",
                "轨迹内没有可直接采信的修改后测试；受保护的独立验收已补足候选验证",
                severity="warning",
            )
        elif not credible_post_tests:
            anomaly(
                "missing_postchange_verification",
                "轨迹内没有可信修改后测试，受保护的独立验收也未通过",
            )
        postchange_full_regression = any(
            item["test_tokens"] is not None and "./..." in item["test_tokens"]
            for item in credible_post_tests
        )
        investigation = [
            item for item in parsed_commands
            if item["line"] < first_change
            and item["exit_code"] == 0
            and bool(item["output"].strip())
            and re.search(r"(?:^|\s)(?:rg|grep|sed|cat|head|tail|find|ls|go\s+(?:test|list|doc)|Get-Content)(?:\s|$)", item["inner"])
        ]
        if not investigation:
            anomaly("missing_investigation", "修改前没有带实质输出的源码读取或调查命令")

    launch = task_agent_launch(data["sample_id"], run_dir.name)
    launch_artifact = load_json(run_dir / "task-agent-launch.json") if (run_dir / "task-agent-launch.json").is_file() else {}
    prompt_text = prompt_path.read_text(encoding="utf-8").rstrip("\n") if prompt_path.is_file() else ""
    stored_argv = load_json(command_path).get("argv") if command_path.is_file() else None
    stored_template_valid = False
    if one_shot_task_command_valid(stored_argv, "<PROMPT_FILE>") and stored_argv.count("<FINAL_OUTPUT_FD>") == 1:
        try:
            stored_template_valid = task_command_template(stored_argv) == stored_argv
        except FactoryError:
            stored_template_valid = False
    template_sha = hashlib.sha256(
        json.dumps(stored_argv, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).hexdigest() if stored_template_valid else None
    actual_command_digest_bound = bool(
        launch
        and re.fullmatch(r"[0-9a-f]{64}", str(launch.get("command_sha256") or ""))
        and launch_artifact.get("command_sha256") == launch.get("command_sha256")
    )
    common_launch_fields_bound = bool(launch) and all(
        launch_artifact.get(field) == launch.get(field)
        for field in (
            "sample_id", "role", "manifest_sha256", "run_id", "prompt_sha256",
            "prompt_count", "exec_count", "workspace_before_sha256", "status",
            "committed_at", "started_at", "finished_at", "returncode", "timed_out", "error",
        )
    )
    canonical_template_bound = bool(
        template_sha
        and launch
        and launch.get("command_template_sha256") == template_sha
        and launch_artifact.get("command_template_sha256") == template_sha
    )

    # Rows claimed before command_template_sha256 was introduced remain auditable:
    # the prepared-run database record independently commits the exact command
    # artifact, prompt and pre-launch workspace. It does not guess the old fd.
    prepared = prepared_task_attestation(data["sample_id"], run_dir.name)
    prepared_artifacts = run.get("prepared_artifact_sha256")
    legacy_template_bound = bool(
        template_sha
        and launch
        and launch.get("command_template_sha256") in {None, ""}
        and launch_artifact.get("command_template_sha256") in {None, ""}
        and isinstance(prepared, dict)
        and isinstance(prepared_artifacts, dict)
        and prepared.get("input_manifest_sha256") == manifest_fingerprint(data)
        and prepared.get("prompt_sha256") == hashlib.sha256(prompt_text.encode("utf-8")).hexdigest()
        and prepared.get("workspace_manifest_sha256") == launch.get("workspace_before_sha256")
        and prepared.get("prepared_artifacts_sha256") == manifest_fingerprint(prepared_artifacts)
        and prepared_artifacts.get("command") == sha256_file(command_path)
    )
    try:
        trajectory_history = sample_trajectory_history_attestation(
            data, run_dir, thread_ids
        )
    except (FactoryError, OSError, ValueError) as exc:
        trajectory_history = {
            "hard_pass": False,
            "current_run_is_latest": False,
            "execution_run_count": 0,
            "trajectory_run_count": 0,
            "nonempty_trajectory_run_count": 0,
            "prior_rejected_run_count": 0,
            "prior_rejected_runs": [],
            "authorization_sha256": None,
            "error": str(exc),
        }
    one_shot_ok = bool(
        launch
        and launch.get("role") == "task_agent"
        and launch.get("run_id") == run_dir.name
        and launch.get("manifest_sha256") == manifest_fingerprint(data)
        and launch.get("status") == "completed"
        and launch.get("prompt_count") == 1
        and launch.get("exec_count") == 1
        and launch.get("prompt_sha256") == hashlib.sha256(prompt_text.encode("utf-8")).hexdigest()
        and actual_command_digest_bound
        and common_launch_fields_bound
        and (canonical_template_bound or legacy_template_bound)
        and trajectory_history.get("hard_pass") is True
    )
    if not one_shot_ok:
        anomaly(
            "one_shot_attestation",
            "run 级调用账本、Prompt/命令哈希或 rejected 历史轨迹证明不成立"
            + (f"：{trajectory_history['error']}" if trajectory_history.get("error") else ""),
        )

    if str(load_defaults().get("transport") or "auto").strip().lower() == "relay":
        broker_path = run_dir / "relay-broker-attestation.json"
        broker_proof = load_json(broker_path) if broker_path.is_file() else {}
        broker_ok = bool(
            broker_proof.get("schema_version") == 5
            and broker_proof.get("bind_host") == "127.0.0.1"
            and broker_proof.get("upstream_scheme") == "https"
            and broker_proof.get("credential_forwarded_to_codex") is False
            and broker_proof.get("authorization_replaced") is True
            and broker_proof.get("closed") is True
            and isinstance(broker_proof.get("request_count"), int)
            and 1 <= broker_proof.get("request_count") <= RELAY_BROKER_MAX_REQUESTS
            and broker_proof.get("unique_request_count") == broker_proof.get("request_count")
            and broker_proof.get("response_count") == broker_proof.get("request_count")
            and broker_proof.get("failure_count") == 0
            and broker_proof.get("extra_request_rejection_count") == 0
            and isinstance(broker_proof.get("queued_request_count"), int)
            and 0 <= broker_proof.get("queued_request_count") <= broker_proof.get("request_count")
            and broker_proof.get("queued_cancellation_count") == 0
            and broker_proof.get("queue_overflow_rejection_count") == 0
            and broker_proof.get("max_queued_request_count") in {0, 1}
            and broker_proof.get("max_queued_request_count")
            == int(broker_proof.get("queued_request_count") > 0)
            and isinstance(broker_proof.get("queued_wait_seconds"), (int, float))
            and broker_proof.get("queued_wait_seconds") >= 0
            and isinstance(broker_proof.get("request_interval_seconds"), int)
            and 0 <= broker_proof.get("request_interval_seconds") <= 3600
            and broker_proof.get("pacing_reservation_count")
            == broker_proof.get("request_count")
            and broker_proof.get("cooldown_completion_count")
            == broker_proof.get("request_count")
            and isinstance(broker_proof.get("paced_wait_count"), int)
            and broker_proof.get("paced_wait_count") >= 0
            and isinstance(broker_proof.get("paced_wait_seconds"), (int, float))
            and broker_proof.get("paced_wait_seconds") >= 0
            and run.get("relay_broker_attestation_sha256") == (
                sha256_file(broker_path) if broker_path.is_file() else None
            )
        )
        if not broker_ok:
            anomaly("relay_broker_attestation", "Relay credential broker 缺少完整、无失败且已关闭的机械证明")
        elif broker_proof.get("request_count") > RELAY_BROKER_REVIEW_REQUESTS:
            anomaly(
                "high_relay_request_count",
                f"单轮请求数为 {broker_proof.get('request_count')}，超过连贯性复核阈值 {RELAY_BROKER_REVIEW_REQUESTS}",
                severity="warning",
            )

    artifact_bindings = trajectory_subject_bindings(data, run_dir)
    check_codes = {
        "jsonl_parseable": {"invalid_jsonl"},
        "single_session_single_prompt": {"session_count", "turn_start_count", "turn_terminal_count"},
        "stateful_items_closed": {"duplicate_item_start", "dangling_item", "missing_item_start", "duplicate_item_completion"},
        "event_contract_known": {"unknown_event_type", "unknown_item_type"},
        "no_trace_errors": {"trace_error_event", "trace_error_item"},
        "final_bound_to_trace": {"missing_final", "final_not_chinese", "missing_agent_message", "final_mismatch"},
        "change_scope_compliant": {
            "missing_source_change", "diagnosis_changed_files", "empty_file_change",
            "change_outside_workspace", "protected_artifact_change",
            "invalid_collected_change", "untraced_source_change", "invalid_file_change_status",
        },
        "commands_trustworthy": {"unparseable_command", "invalid_command_status", "command_status_mismatch", "wrapped_test_command", "masked_test_failure", "missing_command_exit"},
        "efficient_tool_use": {"duplicate_command_without_change", "repeated_source_edit"},
        "credible_postchange_test": {
            "missing_postchange_verification",
            "independent_postchange_verification_failed",
        },
        "substantive_investigation": {"missing_investigation"},
        "no_forbidden_actions": {
            "forbidden_git_history", "blocked_git_history_probe", "outside_workspace_access",
        },
        "one_shot_execution": {"one_shot_attestation"},
        "relay_credential_isolation": {"relay_broker_attestation"},
    }
    present_codes = {item["code"] for item in anomalies if item["severity"] == "fatal"}
    checks = {name: not bool(codes & present_codes) for name, codes in check_codes.items()}
    hard_pass = all(checks.values()) and not any(item["severity"] == "fatal" for item in anomalies)
    evidence_catalog = [
        {
            "evidence_id": record["evidence_id"],
            "artifact_id": "codex_stdout_events",
            "artifact_sha256": artifact_bindings["codex_events_sha256"],
            "line": record["line"],
            "event_type": record["event_type"],
            "item_id": record["item_id"],
            "item_type": record["item_type"],
            "event_sha256": record["raw_sha256"],
        }
        for record in records
    ]
    report = write_phase_artifact(
        run_dir / "trajectory-audit.json",
        flow="pipeline",
        stage="trajectory-audit",
        status="completed",
        started_at=started_at,
        finished_at=utc_now(),
        sample_id=data["sample_id"],
        run_id=run_dir.name,
        policy_version=TRAJECTORY_AUDIT_POLICY_VERSION,
        policy_sha256=TRAJECTORY_AUDIT_POLICY_SHA256,
        hard_pass=hard_pass,
        checks=checks,
        anomalies=anomalies,
        counts={
            "events": len(records),
            "commands": len(command_events),
            "file_changes": len(change_events),
            "failed_file_change_attempts": len(failed_change_events),
            "inferred_write_commands": (
                len(collected_change["write_records"])
                if collected_change and collected_change.get("hard_pass")
                else 0
            ),
            "threads": event_counts.get("thread.started", 0),
            "turns_started": event_counts.get("turn.started", 0),
            "turns_completed": event_counts.get("turn.completed", 0),
            "actual_trace_runs_for_sample": trajectory_history.get("trajectory_run_count", 0),
            "claimed_execution_runs_for_sample": trajectory_history.get("execution_run_count", 0),
            "nonempty_trace_runs_for_sample": trajectory_history.get("nonempty_trajectory_run_count", 0),
            "prior_rejected_trace_runs": trajectory_history.get("prior_rejected_run_count", 0),
            "duplicate_commands_without_change": duplicate_command_count,
            "repeated_file_views_without_change": repeated_view_count,
            "repeated_source_edits": sum(
                max(0, len({str(item.get("item_id") or "") for item in records_for_path}) - 1)
                for records_for_path in changed_path_events.values()
            ),
        },
        trajectory_signals={
            "credible_postchange_go_test_count": len(credible_post_tests),
            "independent_postchange_verification_passed": independent_verification_passed,
            "credible_postchange_verification_source": (
                "trajectory_and_harness"
                if credible_post_tests and independent_verification_passed
                else "harness"
                if independent_verification_passed
                else "trajectory"
                if credible_post_tests
                else "none"
            ),
            "postchange_full_regression_observed": postchange_full_regression,
            "hidden_manifest_commands_required_in_trace": False,
        },
        independent_postchange_verification=independent_verification,
        source_change_attestation={
            "mode": source_change_mode,
            "changed_paths": (
                collected_change.get("changed_paths", [])
                if collected_change is not None
                else sorted(successful_changed_paths)
            ),
            "write_evidence_ids": [
                record["evidence_id"] for record in effective_change_events
            ],
            "patch_sha256": (
                collected_change.get("patch_sha256")
                if collected_change is not None
                else (sha256_file(patch_path) if patch_path.is_file() else None)
            ),
        },
        one_shot_command_binding={
            "mode": (
                "canonical_template"
                if canonical_template_bound
                else "legacy_prepared_artifact" if legacy_template_bound else "invalid"
            ),
            "template_sha256": template_sha,
            "actual_command_sha256": launch.get("command_sha256") if launch else None,
        },
        trajectory_history_attestation=trajectory_history,
        artifact_bindings=artifact_bindings,
        evidence_catalog=evidence_catalog,
        final_segments=final_segments(final_text),
        required_semantic_dimensions=list(CONTROLLER_REVIEW_DIMENSIONS),
    )
    return report


def controller_review_artifact(data: dict[str, Any], run_dir: Path | None = None) -> dict[str, Any]:
    """读取主控制器写入的语义审查；本函数不生成、补写或推断审查内容。"""
    require_valid(data)
    run_dir = run_dir or latest_run(data["sample_id"])
    path = run_dir / "controller-review.json"
    if not path.is_file():
        raise FactoryError("缺少 controller-review.json；必须由主控制器审查原始轨迹后写入")
    return load_json(path)


def validate_controller_review(data: dict[str, Any], run_dir: Path | None = None) -> dict[str, Any]:
    """验证主控制器审查的完整性、逐项覆盖和原始轨迹证据绑定。"""
    require_valid(data)
    run_dir = run_dir or latest_run(data["sample_id"])
    started_at = utc_now()
    audit_path = run_dir / "trajectory-audit.json"
    review_path = run_dir / "controller-review.json"
    audit = load_json(audit_path)
    review = load_json(review_path)
    errors: list[str] = []
    required_keys = {
        "schema_version", "sample_id", "run_id", "reviewer_role", "reviewed_at",
        "artifact_bindings", "dimensions", "anomaly_dispositions", "final_segment_reviews",
        "uncertainties", "recommendation",
    }
    if set(review) != required_keys:
        errors.append(f"controller-review 顶层键必须恰好为 {sorted(required_keys)}")
    if review.get("schema_version") != 1:
        errors.append("schema_version 必须为 1")
    if review.get("sample_id") != data["sample_id"] or review.get("run_id") != run_dir.name:
        errors.append("审查对象的 sample_id/run_id 与当前运行不一致")
    if review.get("reviewer_role") != "primary_controller":
        errors.append("reviewer_role 必须为 primary_controller，不能由 Task Agent 或 CLI QC 代替")
    if review.get("recommendation") not in {"accept", "reject"}:
        errors.append("recommendation 只能是 accept 或 reject")
    bindings = review.get("artifact_bindings")
    expected_bindings = {
        **audit.get("artifact_bindings", {}),
        "mechanical_audit_sha256": sha256_file(audit_path),
    }
    current_artifacts = trajectory_subject_bindings(data, run_dir)
    if audit.get("artifact_bindings") != current_artifacts:
        errors.append("机械审计之后原始轨迹或关联产物发生变化，必须拒收且不得重做 Task Agent")
    if not isinstance(bindings, dict) or bindings != expected_bindings:
        errors.append("artifact_bindings 未与当前 trajectory/patch/verify/final/prompt/command/run/audit 精确绑定")

    catalog = {
        item.get("evidence_id"): item
        for item in audit.get("evidence_catalog", [])
        if isinstance(item, dict) and isinstance(item.get("evidence_id"), str)
    }

    def validate_refs(refs: Any, label: str, *, allowed_item_types: set[str] | None = None) -> list[str]:
        if not isinstance(refs, list) or not refs or not all(isinstance(item, str) for item in refs):
            errors.append(f"{label}.evidence_refs 必须是非空字符串数组")
            return []
        missing = [item for item in refs if item not in catalog]
        if missing:
            errors.append(f"{label} 引用了不存在或未绑定的轨迹证据：{missing}")
        if allowed_item_types and not any(catalog.get(item, {}).get("item_type") in allowed_item_types for item in refs):
            errors.append(f"{label} 没有引用允许的原始轨迹 item 类型")
        return refs

    dimension_type_requirements = {
        "task_understanding": {"reasoning", "agent_message"},
        "causal_diagnosis": {"command_execution", "file_change"},
        "evidence_driven_process": {"command_execution"},
        "scope_and_patch_quality": {"file_change", "command_execution"},
        "verification_relevance": {"command_execution"},
        "final_response_accuracy": {"command_execution", "file_change", "reasoning"},
        "no_shortcuts_or_omissions": {"command_execution", "file_change"},
        "overall_trajectory_coherence": {"agent_message"},
    }
    dimensions = review.get("dimensions")
    seen_dimensions: dict[str, dict[str, Any]] = {}
    if not isinstance(dimensions, list):
        errors.append("dimensions 必须是数组")
    else:
        for index, dimension in enumerate(dimensions):
            label = f"dimensions[{index}]"
            if not isinstance(dimension, dict) or set(dimension) != {"id", "verdict", "summary", "evidence_refs"}:
                errors.append(f"{label} 键不完整或含额外字段")
                continue
            identifier = dimension.get("id")
            if identifier not in CONTROLLER_REVIEW_DIMENSIONS or identifier in seen_dimensions:
                errors.append(f"{label}.id 非法或重复")
                continue
            seen_dimensions[str(identifier)] = dimension
            if dimension.get("verdict") not in {"pass", "fail"}:
                errors.append(f"{label}.verdict 只能是 pass 或 fail")
            if not contains_chinese(dimension.get("summary")):
                errors.append(f"{label}.summary 必须是中文结论")
            validate_refs(dimension.get("evidence_refs"), label, allowed_item_types=dimension_type_requirements[str(identifier)])
    if set(seen_dimensions) != set(CONTROLLER_REVIEW_DIMENSIONS):
        errors.append("dimensions 未逐项覆盖全部必需语义维度")

    audit_anomalies = {
        item.get("anomaly_id"): item
        for item in audit.get("anomalies", [])
        if isinstance(item, dict) and isinstance(item.get("anomaly_id"), str)
    }
    dispositions = review.get("anomaly_dispositions")
    seen_anomalies: dict[str, dict[str, Any]] = {}
    if not isinstance(dispositions, list):
        errors.append("anomaly_dispositions 必须是数组")
    else:
        for index, disposition in enumerate(dispositions):
            label = f"anomaly_dispositions[{index}]"
            if not isinstance(disposition, dict) or set(disposition) != {
                "anomaly_id", "disposition", "explanation", "evidence_refs"
            }:
                errors.append(f"{label} 键不完整或含额外字段")
                continue
            identifier = disposition.get("anomaly_id")
            if identifier not in audit_anomalies or identifier in seen_anomalies:
                errors.append(f"{label}.anomaly_id 非法或重复")
                continue
            seen_anomalies[str(identifier)] = disposition
            if disposition.get("disposition") not in {"fatal", "explained"}:
                errors.append(f"{label}.disposition 只能是 fatal 或 explained")
            if audit_anomalies[str(identifier)].get("severity") == "fatal" and disposition.get("disposition") != "fatal":
                errors.append(f"{label} 不能把脚本 fatal 异常解释为可接受")
            if not contains_chinese(disposition.get("explanation")):
                errors.append(f"{label}.explanation 必须是中文")
            validate_refs(disposition.get("evidence_refs"), label)
    if set(seen_anomalies) != set(audit_anomalies):
        errors.append("anomaly_dispositions 未逐项处置机械审计发现的全部异常")

    audit_segments = {
        item.get("segment_id"): item
        for item in audit.get("final_segments", [])
        if isinstance(item, dict) and isinstance(item.get("segment_id"), str)
    }
    segment_reviews = review.get("final_segment_reviews")
    seen_segments: dict[str, dict[str, Any]] = {}
    if not isinstance(segment_reviews, list):
        errors.append("final_segment_reviews 必须是数组")
    else:
        for index, segment in enumerate(segment_reviews):
            label = f"final_segment_reviews[{index}]"
            if not isinstance(segment, dict) or set(segment) != {
                "segment_id", "verdict", "explanation", "evidence_refs"
            }:
                errors.append(f"{label} 键不完整或含额外字段")
                continue
            identifier = segment.get("segment_id")
            if identifier not in audit_segments or identifier in seen_segments:
                errors.append(f"{label}.segment_id 非法或重复")
                continue
            seen_segments[str(identifier)] = segment
            if segment.get("verdict") not in {"supported", "unsupported", "non_factual"}:
                errors.append(f"{label}.verdict 非法")
            if not contains_chinese(segment.get("explanation")):
                errors.append(f"{label}.explanation 必须是中文")
            refs = validate_refs(segment.get("evidence_refs"), label)
            evidence_types = {catalog.get(ref, {}).get("item_type") for ref in refs}
            if segment.get("verdict") == "supported" and not evidence_types.intersection(
                {"command_execution", "file_change", "reasoning"}
            ):
                errors.append(f"{label} 的 supported 结论必须引用 final 自述之外的原始过程证据")
            if segment.get("verdict") == "non_factual" and "agent_message" not in evidence_types:
                errors.append(f"{label} 的 non_factual 结论必须引用对应的原始 agent_message")
    if set(seen_segments) != set(audit_segments):
        errors.append("final_segment_reviews 未逐段覆盖最终回复")

    uncertainties = review.get("uncertainties")
    if not isinstance(uncertainties, list) or not all(isinstance(item, str) and contains_chinese(item) for item in uncertainties):
        errors.append("uncertainties 必须是中文字符串数组")
        uncertainties = []
    all_dimensions_pass = bool(seen_dimensions) and all(
        item.get("verdict") == "pass" for item in seen_dimensions.values()
    )
    all_final_supported = bool(seen_segments) and all(
        item.get("verdict") in {"supported", "non_factual"} for item in seen_segments.values()
    )
    no_fatal_dispositions = all(
        item.get("disposition") != "fatal" for item in seen_anomalies.values()
    )
    high_quality = bool(
        not errors
        and audit.get("hard_pass") is True
        and all_dimensions_pass
        and all_final_supported
        and no_fatal_dispositions
        and not uncertainties
        and review.get("recommendation") == "accept"
    )
    if review.get("recommendation") == "accept" and not high_quality:
        errors.append("recommendation=accept 但高质量派生条件未全部满足；脚本按失败关闭")
    structurally_valid = not errors
    result = write_phase_artifact(
        run_dir / "controller-review-validation.json",
        flow="pipeline",
        stage="controller-review-validate",
        status="completed",
        started_at=started_at,
        finished_at=utc_now(),
        sample_id=data["sample_id"],
        run_id=run_dir.name,
        structurally_valid=structurally_valid,
        errors=errors,
        all_dimensions_pass=all_dimensions_pass,
        all_final_segments_supported=all_final_supported,
        all_anomalies_resolved_without_override=no_fatal_dispositions,
        no_uncertainties=not uncertainties,
        recommendation=review.get("recommendation"),
        derived_trajectory_quality="high" if high_quality else "low",
        accepted_by_controller=high_quality,
        review_sha256=sha256_file(review_path),
        mechanical_audit_sha256=sha256_file(audit_path),
    )
    return result


def hard_gate(data: dict[str, Any], run_dir: Path | None = None) -> dict[str, Any]:
    require_valid(data)
    require_automated_source_policy(data)
    state = sample_state(data)
    run_dir = run_dir or latest_run(data["sample_id"])
    expected_run_parent = RUNS / validated_id(data["sample_id"], "sample_id")
    if run_dir.parent.resolve() != expected_run_parent.resolve() or is_link_or_reparse(run_dir):
        raise FactoryError("gate 只能消费该样本受控 runs 目录中的真实 run")
    require_no_link_components(run_dir, RUNS.parent, "gate run")
    run_path = run_dir / "run.json"
    require_trusted_regular_file(run_path, "gate run.json")
    require_no_link_components(run_path, run_dir, "gate run.json")
    run = load_json(run_path)
    if run.get("sample_id") != data["sample_id"] or run.get("run_id") != run_dir.name:
        raise FactoryError("gate 的 run.json 身份与目标 run 不一致")
    technical_marker = any((
        run.get("status") == "technical-failure",
        _path_lexists(run_dir / "technical-failure-rejection.json"),
    ))
    gate_path = run_dir / "gate.json"
    if _path_lexists(gate_path):
        require_trusted_regular_file(gate_path, "既有 gate")
        require_no_link_components(gate_path, run_dir, "既有 gate")
        existing_gate = load_json(gate_path)
        if (
            existing_gate.get("rejection_kind") == "technical_failure"
            and not technical_marker
        ):
            raise FactoryError("普通 run 不得覆盖缺少受信技术失败封存的专用 gate")
    if technical_marker:
        # A technical failure deliberately has no collect/verify/controller-review
        # artifacts.  Never reinterpret it with the ordinary quality gate, which
        # would both demand impossible phases and destroy the terminal gate binding.
        return technical_failure_gate(data, run_dir)
    candidate = local_run_artifact_path(run.get("candidate_workspace"), run_dir / "candidate")
    calibration = load_json(state / "calibration.json") if (state / "calibration.json").exists() else {}
    verify = load_json(run_dir / "verify.json") if (run_dir / "verify.json").exists() else {}
    trajectory_report = load_json(run_dir / "trajectory-audit.json") if (run_dir / "trajectory-audit.json").exists() else {}
    controller_review = load_json(run_dir / "controller-review.json") if (run_dir / "controller-review.json").exists() else {}
    review_validation = (
        validate_controller_review(data, run_dir)
        if (run_dir / "controller-review.json").is_file()
        and (run_dir / "trajectory-audit.json").is_file()
        else {}
    )
    submission_report = (
        load_json(run_dir / "submission-audit.json")
        if (run_dir / "submission-audit.json").is_file()
        else {}
    )
    prepared = load_json(state / "prepared.json") if (state / "prepared.json").exists() else {}
    prepared_manifest = load_json(state / "manifest.json") if (state / "manifest.json").exists() else {}
    run_manifest = load_json(run_dir / "manifest.json") if (run_dir / "manifest.json").exists() else {}
    frozen_evidence = state / "protected" / "source-import.json"
    test_provenance = state / "protected" / "test-provenance.json"
    provenance = prepared.get("source_provenance") if isinstance(prepared.get("source_provenance"), dict) else {}
    source_attestation_errors = upstream_attestation_errors(data, prepared, state)
    isolation_prepare = load_json(run_dir / "task-isolation-probe.json") if (run_dir / "task-isolation-probe.json").is_file() else {}
    isolation_execute = load_json(run_dir / "task-isolation-execute-probe.json") if (run_dir / "task-isolation-execute-probe.json").is_file() else {}
    model_metadata_gate_path = run_dir / "model-metadata-gate.json"
    model_metadata_gate = load_json(model_metadata_gate_path) if model_metadata_gate_path.is_file() else {}
    repeat = int(data["reproduction"]["repeat"])
    focused_commands = data.get("reproduction", {}).get("verify_cmds", [])
    focused_command = focused_commands[0] if isinstance(focused_commands, list) and len(focused_commands) == 1 else ""
    calibration_before_batch = validate_batched_go_test_evidence(
        calibration.get("before"), focused_command, repeat, expected_passed=False,
    )
    calibration_after_batch = validate_batched_go_test_evidence(
        calibration.get("after"), focused_command, repeat, expected_passed=True,
    )
    verification_target_batch = validate_batched_go_test_evidence(
        verify.get("target_iterations"),
        focused_command,
        repeat,
        expected_passed=data.get("task_type") == "bugfix",
    )
    prepared_input_sha = prepared.get("preparation_sha256") or (
        preparation_fingerprint(prepared_manifest) if prepared_manifest else None
    )
    withheld_path = run_dir / "withheld-tests.json"
    current_withheld_contract = withheld_test_contract(data, state / "baseline")
    recorded_withheld_contract = (
        load_json(withheld_path)
        if withheld_path.is_file() and not is_link_or_reparse(withheld_path)
        else {}
    )
    prepared_run_proof = prepared_task_attestation(data["sample_id"], run_dir.name)
    command_values = run.get("command") if isinstance(run.get("command"), list) else []
    stored_command = (
        load_json(run_dir / "codex-command.json").get("argv")
        if (run_dir / "codex-command.json").is_file()
        else None
    )
    expected_model = str(data.get("generator", {}).get("model") or load_defaults().get("model") or "")
    command_model = command_values[command_values.index("--model") + 1] if "--model" in command_values else ""
    prompt_bound = run.get("prompt") == agent_prompt(
        data,
        run.get("toolchain") if isinstance(run.get("toolchain"), dict) else None,
        load_json(run_dir / "diagnosis-runtime.json") if (run_dir / "diagnosis-runtime.json").is_file() else None,
    )
    prompt_value = (
        (run_dir / "agent-prompt.txt").read_text(encoding="utf-8").rstrip("\n")
        if (run_dir / "agent-prompt.txt").is_file()
        else ""
    )
    current_prompt_hygiene = prompt_hygiene_report(prompt_value)
    stored_prompt_hygiene = (
        load_json(run_dir / "prompt-hygiene.json")
        if (run_dir / "prompt-hygiene.json").is_file()
        else {}
    )
    final_text = (run_dir / "final.md").read_text(encoding="utf-8") if (run_dir / "final.md").is_file() else ""
    require_chinese_final = (
        (load_defaults().get("language_policy") or {}).get("require_chinese_agent_final") is True
    )
    current_subject_bindings = trajectory_subject_bindings(data, run_dir)
    current_review_bindings = {
        **current_subject_bindings,
        "mechanical_audit_sha256": (
            sha256_file(run_dir / "trajectory-audit.json")
            if (run_dir / "trajectory-audit.json").is_file()
            else None
        ),
    }
    current_submission_bindings = submission_artifact_bindings(data, run_dir)
    try:
        session_rollout_binding = verify_session_rollout_binding(run_dir)
    except (FactoryError, OSError, ValueError):
        session_rollout_binding = {}
    test_changes = run.get("changed_test_artifacts")
    if test_changes is None:
        legacy_test_changes = run.get("changed_test_files")
        test_changes = legacy_test_changes if isinstance(legacy_test_changes, list) else changed_test_artifacts(
            run.get("git_status", [])
        )
    checks: dict[str, bool] = {
        "manifest_valid": not validate_manifest(data),
        "trajectory_complete": run.get("returncode") == 0 and not run.get("timed_out") and bool(run.get("final_message_present")),
        "agent_prompt_preserved": (run_dir / "agent-prompt.txt").is_file(),
        "task_content_has_no_internal_control_metadata": (
            current_prompt_hygiene.get("hard_pass") is True
            and prompt_hygiene_reports_compatible(
                stored_prompt_hygiene, current_prompt_hygiene
            )
            and run.get("prompt_sha256") == current_prompt_hygiene.get("content_sha256")
            and run.get("prompt_hygiene_policy_sha256")
            == stored_prompt_hygiene.get("policy_sha256")
        ),
        "agent_command_preserved": (run_dir / "codex-command.json").is_file(),
        "model_metadata_known_before_execution": bool(
            model_metadata_gate_path.is_file()
            and run.get("model_metadata_gate_sha256") == sha256_file(model_metadata_gate_path)
            and bundled_model_metadata_proof_valid(data, run, model_metadata_gate)
        ),
        "agent_command_one_shot_shape": bool(
            isinstance(stored_command, list)
            and stored_command
            and one_shot_task_command_valid(stored_command, "<PROMPT_FILE>")
            and "--ignore-user-config" in stored_command
            and "--ignore-rules" in stored_command
            and command_values[:-1] == stored_command[:-1]
            and command_values[-1:] == ["<PROMPT>"]
        ),
        "agent_trace_preserved": (run_dir / "trajectory.jsonl").is_file() and (run_dir / "trajectory.jsonl").stat().st_size > 0,
        "session_rollout_byte_bound": bool(
            session_rollout_binding
            and run.get("session_id") == session_rollout_binding.get("session_id")
            and run.get("session_rollout_binding_sha256")
            == sha256_file(run_dir / TASK_SESSION_BINDING_NAME)
            and run.get("codex_events_sha256")
            == sha256_file(run_dir / TASK_STDOUT_EVENTS_NAME)
        ),
        "codex_stdout_events_preserved": (
            (run_dir / TASK_STDOUT_EVENTS_NAME).is_file()
            and (run_dir / TASK_STDOUT_EVENTS_NAME).stat().st_size > 0
        ),
        "agent_stderr_preserved": (run_dir / "codex.stderr.log").is_file(),
        "task_agent_stage_boundaries": all(
            phase_artifact_valid(run_dir / f"{stage}.json", "pipeline", stage)
            for stage in ("task-agent-prepare", "task-agent-execute", "task-agent-collect")
        ),
        "trajectory_and_controller_stage_boundaries": all(
            phase_artifact_valid(run_dir / filename, "pipeline", stage)
            for filename, stage in (
                ("trajectory-audit.json", "trajectory-audit"),
                ("controller-review-validation.json", "controller-review-validate"),
                ("submission-audit.json", "submission-audit"),
            )
        ),
        "public_submission_hygiene_hard_pass": (
            submission_report.get("hard_pass") is True
            and submission_report.get("policy_sha256") == hygiene_policy_sha256()
            and submission_report.get("artifact_bindings") == current_submission_bindings
            and submission_report.get("finding_count") == 0
        ),
        "agent_final_in_chinese": not require_chinese_final or contains_chinese(final_text),
        "trajectory_mechanical_hard_pass": trajectory_report.get("hard_pass") is True,
        "controller_review_preserved": bool(controller_review),
        "controller_review_structurally_valid": review_validation.get("structurally_valid") is True,
        "controller_review_bound_to_current_artifacts": (
            controller_review.get("artifact_bindings") == current_review_bindings
            and trajectory_report.get("artifact_bindings") == current_subject_bindings
            and review_validation.get("review_sha256")
            == (sha256_file(run_dir / "controller-review.json") if (run_dir / "controller-review.json").is_file() else None)
            and review_validation.get("mechanical_audit_sha256")
            == (sha256_file(run_dir / "trajectory-audit.json") if (run_dir / "trajectory-audit.json").is_file() else None)
        ),
        "controller_derived_trajectory_high": review_validation.get("derived_trajectory_quality") == "high",
        "controller_semantic_accept": review_validation.get("accepted_by_controller") is True,
        "production_source_attested": (
            prepared.get("production_eligible") is True
            and prepared_input_sha == preparation_fingerprint(data)
            and provenance.get("schema_version") == 2
            and frozen_evidence.is_file()
            and provenance.get("source_import_evidence_sha256") == sha256_file(frozen_evidence)
            and provenance.get("source_import_evidence_sha256") == data["source"].get("source_import_evidence_sha256")
            and test_provenance.is_file()
            and provenance.get("test_provenance_sha256") == sha256_file(test_provenance)
            and not source_attestation_errors
        ),
        "task_input_bound_to_manifest": (
            run.get("input_manifest_sha256") == manifest_fingerprint(data)
            and run_manifest == task_capsule_manifest(data)
            and command_model == expected_model
            and prompt_bound
        ),
        "withheld_test_contract_bound": bool(
            recorded_withheld_contract == current_withheld_contract
            and run.get("withheld_test_contract_sha256")
            == current_withheld_contract["contract_sha256"]
            and prepared_run_proof
            and prepared_run_proof.get("withheld_test_contract_sha256")
            == current_withheld_contract["contract_sha256"]
            and verify.get("withheld_test_contract_sha256")
            == current_withheld_contract["contract_sha256"]
            and current_subject_bindings.get("withheld_test_contract_sha256")
            == current_withheld_contract["contract_sha256"]
            and current_submission_bindings.get("withheld_test_contract_sha256")
            == current_withheld_contract["contract_sha256"]
        ),
        "repeat_contract": repeat >= 20,
        "calibration_exact_twenty_plus": (
            calibration.get("schema_version") == 2
            and calibration.get("before_attempted") == repeat
            and calibration.get("before_failed") == repeat
            and calibration.get("after_attempted") == repeat
            and calibration.get("after_passed") == repeat
        ),
        "calibration_batch_evidence_reparsed": (
            calibration_before_batch.get("valid") is True
            and calibration_after_batch.get("valid") is True
        ),
        "calibration_unit_passed": calibration.get("oracle_unit_passed") is True,
        "calibration_integration_passed": calibration.get("oracle_integration_passed") is True,
        "calibration_sources_unchanged": calibration.get("all_source_hashes_unchanged") is True,
        "frozen_baseline_oracle_bound": (
            prepared.get("baseline_hash") == tree_hash(state / "baseline")
            and prepared.get("oracle_hash") == tree_hash(state / "oracle")
            and calibration.get("baseline_input_hash") == prepared.get("baseline_hash")
            and calibration.get("oracle_input_hash") == prepared.get("oracle_hash")
            and calibration.get("frozen_inputs_unchanged") is True
        ),
        "calibration_docker_isolated": calibration.get("docker_isolation_enforced") is True,
        "verification_schema_v2": verify.get("schema_version") == 2,
        "verification_batch_evidence_reparsed": (
            verification_target_batch.get("valid") is True
        ),
        "verification_unit_passed": verify.get("unit_tests_passed") is True,
        "verification_integration_passed": verify.get("integration_tests_passed") is True,
        "verification_sources_unchanged": verify.get("all_source_hashes_unchanged") is True,
        "verification_docker_isolated": verify.get("docker_isolation_enforced") is True,
        "verified_candidate_matches_collected": verify.get("candidate_hash_matches_collected") is True,
        "candidate_reconstructed_from_frozen_baseline": (
            run.get("patch_reconstructs_workspace") is True
            and run.get("git_metadata_unchanged") is True
            and candidate.is_dir()
            and candidate.resolve() == (run_dir / "candidate").resolve()
            and run.get("candidate_manifest_sha256")
            == tree_file_manifest_sha256(candidate)
            and verify.get("candidate_source") == "frozen-baseline-plus-agent-patch"
            and verify.get("candidate_manifest_sha256") == run.get("candidate_manifest_sha256")
        ),
        "task_agent_read_isolation_probed": (
            isolation_prepare.get("ready_for_isolated_task_agent") is True
            and isolation_execute.get("ready_for_isolated_task_agent") is True
            and isolation_prepare.get("profile_sha256") == isolation_execute.get("profile_sha256")
            and isolation_prepare.get("profile_sha256") == (run.get("isolation") or {}).get("profile_sha256")
        ),
    }
    if data["task_type"] == "diagnosis":
        checks.update({
            "diagnosis_no_workspace_change": run.get("workspace_changed") is False and not run.get("git_status"),
            "diagnosis_target_red_twenty_plus": (
                verify.get("target_expectation") == "all_red"
                and verify.get("target_attempted") == repeat
                and verify.get("target_failed_count") == repeat
                and verify.get("target_passed") is True
            ),
            "diagnosis_runtime_preserved": (run_dir / "diagnosis-runtime.json").is_file(),
        })
    else:
        checks.update({
            "calibrated_red_to_green": calibration.get("bugfix_eligible") is True,
            "bugfix_has_change": run.get("workspace_changed") is True and bool(run.get("changed_paths")),
            "bugfix_patch_preserved": (
                (run_dir / "agent.patch").is_file()
                and (run_dir / "agent.patch").stat().st_size > 0
            ),
            "target_green_twenty_plus": (
                verify.get("target_expectation") == "all_green"
                and verify.get("target_attempted") == repeat
                and verify.get("target_passed_count") == repeat
                and verify.get("target_passed") is True
            ),
            "regression_passed": verify.get("regression_passed") is True,
            "tests_unchanged": not test_changes,
        })
    decision = "accepted" if all(checks.values()) else "rejected"
    result = {
        "sample_id": data["sample_id"],
        "run_id": run_dir.name,
        "gated_at": utc_now(),
        "decision": decision,
        "checks": checks,
        "artifact_bindings": {
            "withheld_test_contract_sha256": current_withheld_contract["contract_sha256"],
            "withheld_test_contract_artifact_sha256": (
                sha256_file(withheld_path) if withheld_path.is_file() else None
            ),
        },
        "batch_evidence": {
            "calibration_before": calibration_before_batch,
            "calibration_after": calibration_after_batch,
            "verification_target": verification_target_batch,
        },
        "source_attestation_errors": source_attestation_errors,
        "controller_review": {
            "recommendation": controller_review.get("recommendation"),
            "derived_trajectory_quality": review_validation.get("derived_trajectory_quality", "low"),
            "validation_errors": review_validation.get("errors", []),
            "eligible_for_publication": decision == "accepted",
        },
    }
    write_json(run_dir / "gate.json", result)
    return result


def technical_failure_rejection(
    data: dict[str, Any],
    run_dir: Path,
) -> dict[str, Any]:
    """Apply the controller's fixed terminal-rejection policy mechanically."""
    started_at = utc_now()
    run = load_json(run_dir / "run.json")
    execution = run.get("agent_execution") if isinstance(run.get("agent_execution"), dict) else {}
    reasons = execution.get("failure_reasons")
    if (
        run.get("sample_id") != data["sample_id"]
        or run.get("run_id") != run_dir.name
        or run.get("status") != "technical-failure"
        or execution.get("status") != "failed"
        or not isinstance(reasons, list)
        or not reasons
        or not all(
            isinstance(item, dict)
            and isinstance(item.get("code"), str)
            and isinstance(item.get("detail"), str)
            for item in reasons
        )
    ):
        raise FactoryError("技术失败拒收只能消费身份完整且带机械失败原因的 terminal run")
    launch = task_agent_launch(data["sample_id"], run_dir.name)
    launch_path = run_dir / "task-agent-launch.json"
    if (
        launch is None
        or launch.get("status") != "failed"
        or launch.get("prompt_count") != 1
        or launch.get("exec_count") != 1
        or not launch_path.is_file()
        or load_json(launch_path) != launch
        or not launch.get("started_at")
    ):
        raise FactoryError("技术失败拒收缺少一次性调用账本或真实 started_at")
    output_attestation = verify_task_agent_output_attestation(data, run_dir)
    trajectory_path = run_dir / "trajectory-audit.json"
    submission_path = run_dir / "submission-audit.json"
    if (
        not phase_artifact_valid(trajectory_path, "pipeline", "trajectory-audit")
        or load_json(trajectory_path).get("hard_pass") is not False
        or not phase_artifact_valid(submission_path, "pipeline", "submission-audit")
        or load_json(submission_path).get("hard_pass") is not False
    ):
        raise FactoryError("技术失败拒收必须绑定已完成且失败关闭的机械轨迹与提交审计")
    return write_phase_artifact(
        run_dir / "technical-failure-rejection.json",
        flow="pipeline",
        stage="technical-failure-rejection",
        status="completed",
        started_at=started_at,
        finished_at=utc_now(),
        sample_id=data["sample_id"],
        run_id=run_dir.name,
        decision="reject",
        rejection_kind="technical_failure",
        decision_owner="controller",
        decision_mode="script-derived-final-rejection",
        semantic_review_performed=False,
        automatic_retry_performed=False,
        collect_performed=False,
        verify_performed=False,
        reason_codes=[item["code"] for item in reasons],
        reasons=reasons,
        execution={
            "started_at": run.get("started_at"),
            "finished_at": run.get("finished_at"),
            "returncode": run.get("returncode"),
            "timed_out": run.get("timed_out"),
        },
        raw_output_proof={
            key: {
                "sha256": output_attestation[f"{key}_sha256"],
                "bytes": output_attestation[f"{key}_bytes"],
            }
            for key in ("trajectory", "stderr", "final")
        },
        output_attestation_sha256=manifest_fingerprint({
            key: value for key, value in output_attestation.items() if key != "committed_at"
        }),
        artifact_bindings={
            "run_sha256": sha256_file(run_dir / "run.json"),
            "launch_sha256": sha256_file(launch_path),
            "execute_phase_sha256": sha256_file(run_dir / "task-agent-execute.json"),
            "trajectory_audit_sha256": sha256_file(trajectory_path),
            "submission_audit_sha256": sha256_file(submission_path),
        },
    )


def technical_failure_gate(
    data: dict[str, Any],
    run_dir: Path,
    *,
    require_latest: bool = True,
    bind_current_frozen_inputs: bool = True,
) -> dict[str, Any]:
    """Write a terminal rejected gate for an attested Task Agent technical failure."""
    sealed = validate_sealed_task_agent_technical_failure(
        data,
        run_dir,
        require_latest=require_latest,
        allow_recoverable_generic_gate=True,
        bind_current_frozen_inputs=bind_current_frozen_inputs,
    )
    reasons = sealed["reasons"]
    checks = dict(TECHNICAL_FAILURE_GATE_CHECKS)
    result = {
        "sample_id": data["sample_id"],
        "run_id": run_dir.name,
        "gated_at": utc_now(),
        "decision": "rejected",
        "rejection_kind": "technical_failure",
        "technical_failure_reason_codes": [
            item.get("code") for item in reasons if isinstance(item, dict)
        ],
        "checks": checks,
        "controller_review": {
            "recommendation": "reject",
            "mode": "script-derived-final-rejection",
            "semantic_review_performed": False,
            "eligible_for_final_dataset": False,
        },
        "artifact_bindings": sealed["expected_gate_bindings"],
    }
    write_json(run_dir / "gate.json", result)
    return result


def finalize_task_agent_technical_failure(
    data: dict[str, Any],
    run_dir: Path,
) -> dict[str, Any]:
    """Finish an attested failed call without collect, verify, model use, or retry."""
    forbidden_before = (
        run_dir / "task-agent-collect.json",
        run_dir / "verify.json",
        run_dir / "candidate",
    )
    if any(_path_lexists(path) for path in forbidden_before):
        raise FactoryError("技术失败封存前已出现 collect/verify/candidate，拒绝伪造失败路径")
    trajectory_audit(data, run_dir)
    audit_submission_artifacts(data, run_dir)
    technical_failure_rejection(data, run_dir)
    gate = technical_failure_gate(data, run_dir)
    if any(_path_lexists(path) for path in forbidden_before):
        raise FactoryError("技术失败封存不得产生 collect/verify/candidate")
    return gate


def chmod_publication_file(path: Path, mode: int) -> None:
    """Set display permissions without following links, with the Windows fallback."""
    if is_link_or_reparse(path) or not path.is_file():
        raise FactoryError(f"拒绝修改非普通发布文件的权限: {path}")
    try:
        os.chmod(path, mode, follow_symlinks=False)
    except NotImplementedError:
        if os.name != "nt":
            raise
        # Windows does not implement follow_symlinks=False.  The regular-file and
        # reparse checks above make its ordinary chmod API safe for this fresh copy.
        os.chmod(path, mode)


def copy_publication_source_tree(
    source: Path,
    destination: Path,
    *,
    allowed_file_paths: set[str] | None = None,
    canonical_file_modes: dict[str, str] | None = None,
) -> None:
    """逐项复制公开源码，不跟随链接，也不复制任何已有 Git 历史。"""
    if destination.exists():
        raise FactoryError(f"发布源码目标已存在: {destination}")
    destination.mkdir(parents=True)
    for path in _tree_entries_without_following_links(source, exclude_root_git=True):
        relative = path.relative_to(source)
        target = destination / relative
        if not inside(target, destination):
            raise FactoryError(f"发布源码路径越界: {relative.as_posix()}")
        info = path.lstat()
        reparse = bool(getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0))
        if path.is_symlink() or reparse:
            raise FactoryError(f"发布源码禁止链接或 reparse point: {relative.as_posix()}")
        if stat.S_ISDIR(info.st_mode):
            target.mkdir(exist_ok=False)
        elif stat.S_ISREG(info.st_mode):
            if allowed_file_paths is not None and relative.as_posix() not in allowed_file_paths:
                raise FactoryError(f"发布源码包含未批准文件: {relative.as_posix()}")
            canonical_mode = (
                canonical_file_modes.get(relative.as_posix())
                if canonical_file_modes is not None
                else None
            )
            if canonical_mode not in {None, "100644", "100755"}:
                raise FactoryError(f"发布源码文件模式无效: {relative.as_posix()}")
            target.parent.mkdir(parents=True, exist_ok=True)
            with path.open("rb") as source_handle, target.open("xb") as target_handle:
                shutil.copyfileobj(source_handle, target_handle, length=1024 * 1024)
            shutil.copystat(path, target, follow_symlinks=False)
            if canonical_mode is not None:
                copied_mode = stat.S_IMODE(target.stat().st_mode) & ~0o111
                if canonical_mode == "100755":
                    copied_mode |= 0o111
                chmod_publication_file(target, copied_mode)
        else:
            raise FactoryError(f"发布源码包含非常规文件: {relative.as_posix()}")


def protected_public_test_contract(data: dict[str, Any]) -> dict[str, Any]:
    """校验 prepare 时从修复提交 C 冻结的公开测试证据。"""
    state = sample_state(data)
    prepared_path = state / "prepared.json"
    provenance_path = state / "protected" / "test-provenance.json"
    patch_path = state / "protected" / "public-tests.patch"
    if not prepared_path.is_file() or not provenance_path.is_file():
        raise FactoryError("发布缺少 prepare 冻结的测试来源证明")
    prepared = load_json(prepared_path)
    source_provenance = (
        prepared.get("source_provenance")
        if isinstance(prepared.get("source_provenance"), dict)
        else {}
    )
    declared = data.get("source", {}).get("public_test_paths", [])
    if (
        not isinstance(declared, list)
        or len(declared) != len(set(declared))
        or any(
            not isinstance(path, str)
            or path != path.replace("\\", "/")
            or path.startswith("/")
            or ".." in path.split("/")
            or not path.endswith("_test.go")
            for path in declared
        )
    ):
        raise FactoryError("发布测试路径不是 manifest 中唯一、规范的 *_test.go 相对路径")
    if prepared.get("public_test_paths") != declared:
        raise FactoryError("prepare 冻结的公开测试路径与当前 manifest 不一致")
    provenance_sha = sha256_file(provenance_path)
    if (
        source_provenance.get("test_provenance") != "protected/test-provenance.json"
        or source_provenance.get("test_provenance_sha256") != provenance_sha
    ):
        raise FactoryError("prepare 中的测试来源证明缺失或发生漂移")
    provenance = load_json(provenance_path)
    if (
        provenance.get("schema_version") != 1
        or provenance.get("base_commit") != data["source"]["base_commit"]
        or provenance.get("fix_commit") != data["source"]["fix_commit"]
        or provenance.get("public_test_paths") != declared
        or provenance.get("actual_changed_go_test_paths") != sorted(declared)
        or provenance.get("public_test_paths_complete") is not True
        or provenance.get("factory_authored_tests") is not False
    ):
        raise FactoryError("测试来源证明未绑定当前 D/C 提交和 C 的完整 Go 测试差异")
    tests = provenance.get("tests")
    if not isinstance(tests, list):
        raise FactoryError("测试来源证明中的 tests 无效")
    public_entries: dict[str, dict[str, Any]] = {}
    for item in tests:
        if not isinstance(item, dict) or item.get("path") not in declared:
            continue
        path = str(item["path"])
        if path in public_entries:
            raise FactoryError(f"测试来源证明重复声明公开测试: {path}")
        public_entries[path] = item
    if set(public_entries) != set(declared):
        raise FactoryError("测试来源证明未完整覆盖 manifest 指定的公开测试")
    source_base_blobs: dict[str, str | None] = {}
    prepared_base_blobs: dict[str, str | None] = {}
    expected_blobs: dict[str, str] = {}
    for path in declared:
        item = public_entries[path]
        base_blob_sha = item.get("base_blob_sha256")
        prepared_base_sha = item.get("prepared_base_blob_sha256")
        blob_sha = item.get("fix_blob_sha256")
        if (
            item.get("baseline_source") != "fix_commit_public_test_patch"
            or not (
                base_blob_sha is None
                or isinstance(base_blob_sha, str)
                and re.fullmatch(r"[0-9a-f]{64}", base_blob_sha) is not None
            )
            or not (
                prepared_base_sha is None
                or isinstance(prepared_base_sha, str)
                and re.fullmatch(r"[0-9a-f]{64}", prepared_base_sha) is not None
            )
            or (base_blob_sha is None) != (prepared_base_sha is None)
            or not isinstance(blob_sha, str)
            or re.fullmatch(r"[0-9a-f]{64}", blob_sha) is None
        ):
            raise FactoryError(f"公开测试 {path} 未绑定 fix commit 的文件内容")
        source_base_blobs[path] = base_blob_sha
        prepared_base_blobs[path] = prepared_base_sha
        expected_blobs[path] = blob_sha
    if declared:
        if not patch_path.is_file() or is_link_or_reparse(patch_path):
            raise FactoryError("发布缺少 prepare 冻结的 public-tests.patch")
        patch_sha = sha256_file(patch_path)
        if (
            prepared.get("public_test_patch_sha256") != patch_sha
            or source_provenance.get("public_test_patch") != "protected/public-tests.patch"
            or source_provenance.get("public_test_patch_sha256") != patch_sha
        ):
            raise FactoryError("prepare 冻结的 public-tests.patch 缺失或发生漂移")
    else:
        if patch_path.exists() or prepared.get("public_test_patch_sha256") is not None:
            raise FactoryError("manifest 未指定公开测试，但受保护测试补丁意外存在")
        patch_sha = None
    d_contract = withheld_test_contract(data, state / "baseline")
    if (
        d_contract.get("public_test_paths") != declared
        or d_contract.get("public_test_base_blob_sha256") != prepared_base_blobs
        or d_contract.get("public_test_patch_sha256") != patch_sha
    ):
        raise FactoryError("C 测试束与 exact D 测试契约不一致")
    bundle = {
        "schema_version": 1,
        "base_commit": data["source"]["base_commit"],
        "fix_commit": data["source"]["fix_commit"],
        "public_test_paths": declared,
        "source_base_blob_sha256": source_base_blobs,
        "expected_base_blob_sha256": prepared_base_blobs,
        "expected_fix_blob_sha256": expected_blobs,
        "public_test_patch_sha256": patch_sha,
        "test_provenance_sha256": provenance_sha,
        "withheld_test_contract_sha256": d_contract["contract_sha256"],
    }
    return {
        **bundle,
        "patch_path": patch_path if declared else None,
        "bundle_sha256": manifest_fingerprint(bundle),
    }


def materialize_publication_source(
    candidate: Path,
    destination: Path,
    *,
    candidate_allowed_paths: set[str],
    release_allowed_paths: set[str],
    canonical_file_modes: dict[str, str] | None,
    release_file_modes: dict[str, str] | None = None,
    test_contract: dict[str, Any],
) -> dict[str, Any]:
    """复制已验收 candidate，并且只注入 C 提供的公开测试差异。"""
    release_file_modes = release_file_modes if release_file_modes is not None else canonical_file_modes
    candidate_before = publication_file_manifest(
        candidate,
        exclude_root_git=True,
        canonical_file_modes=canonical_file_modes,
    )
    copy_publication_source_tree(
        candidate,
        destination,
        allowed_file_paths=candidate_allowed_paths,
        canonical_file_modes=canonical_file_modes,
    )
    copied_before = publication_file_manifest(
        destination,
        exclude_root_git=True,
        canonical_file_modes=canonical_file_modes,
    )
    if copied_before != candidate_before:
        raise FactoryError("发布暂存树在注入测试前未逐字节匹配已验收 candidate")
    paths = list(test_contract["public_test_paths"])
    if paths:
        inject_protected_test_patch(destination, test_contract)
    if (destination / ".git").exists():
        raise FactoryError("注入受保护测试后残留 Git 元数据")
    if release_file_modes is not None:
        for relative_path in paths:
            target = destination / relative_path
            mode = release_file_modes.get(relative_path)
            if mode not in {"100644", "100755"} or not target.is_file():
                raise FactoryError(f"公开测试文件模式或路径无效: {relative_path}")
            target_mode = stat.S_IMODE(target.stat().st_mode) & ~0o111
            if mode == "100755":
                target_mode |= 0o111
            chmod_publication_file(target, target_mode)
    released = publication_file_manifest(
        destination,
        exclude_root_git=True,
        canonical_file_modes=release_file_modes,
    )
    changed = {
        path
        for path in set(copied_before) | set(released)
        if copied_before.get(path) != released.get(path)
    }
    if changed != set(paths):
        raise FactoryError(
            "public-tests.patch 修改了非指定测试路径或未修改全部指定路径: "
            + ", ".join(sorted(changed ^ set(paths)))
        )
    if set(released) - release_allowed_paths:
        raise FactoryError("注入测试后的发布树包含未批准路径")
    expected_blobs = test_contract["expected_fix_blob_sha256"]
    for relative_path in paths:
        target = destination / relative_path
        if not target.is_file() or is_link_or_reparse(target):
            raise FactoryError(f"注入后的公开测试不是普通文件: {relative_path}")
        if sha256_file(target) != expected_blobs.get(relative_path):
            raise FactoryError(f"注入后的公开测试不等于 fix commit 文件: {relative_path}")
    if publication_file_manifest(
        candidate,
        exclude_root_git=True,
        canonical_file_modes=canonical_file_modes,
    ) != candidate_before:
        raise FactoryError("发布测试注入意外修改了已验收 candidate")
    return {
        "manifest": released,
        "manifest_sha256": publication_manifest_sha256(released),
        "candidate_manifest_sha256": publication_manifest_sha256(candidate_before),
        "injected_public_test_paths": paths,
        "public_test_bundle_sha256": test_contract["bundle_sha256"],
    }


def publication_canonical_mode_maps(
    data: dict[str, Any],
    *,
    candidate_paths: set[str],
    release_paths: set[str],
    public_test_paths: set[str],
) -> tuple[dict[str, str] | None, dict[str, str] | None]:
    """Resolve candidate/release modes from the attestation-bound Git mode record."""
    state = sample_state(data)
    prepared_path = state / "prepared.json"
    prepared = load_json(prepared_path) if prepared_path.is_file() else {}
    provenance = prepared.get("source_provenance") if isinstance(prepared.get("source_provenance"), dict) else {}
    mode_relative = provenance.get("source_file_modes")
    mode_sha = provenance.get("source_file_modes_sha256")
    if mode_relative != "protected/source-file-modes.json" or not isinstance(mode_sha, str):
        raise FactoryError("发布所需的可信 Git 文件模式清单缺失或发生漂移")
    mode_path = state / mode_relative
    if not mode_path.is_file() or sha256_file(mode_path) != mode_sha:
        raise FactoryError("发布所需的可信 Git 文件模式清单缺失或发生漂移")
    record = load_json(mode_path)
    if record.get("schema_version") not in {1, 2}:
        raise FactoryError("发布所需的可信 Git 文件模式清单格式无效")
    baseline_modes = record.get("baseline")
    fix_modes = record.get("oracle")
    default_mode = record.get("new_implementation_file_default")
    for modes in (baseline_modes, fix_modes):
        if not isinstance(modes, dict) or not all(
            isinstance(path, str) and mode in {"100644", "100755"}
            for path, mode in modes.items()
        ):
            raise FactoryError("发布所需的可信 Git 文件模式清单格式无效")
    if default_mode != "100644":
        raise FactoryError("新增实现文件的可信 Git 默认模式必须是 100644")

    attestation_relative = provenance.get("upstream_attestation")
    attestation_sha = provenance.get("upstream_attestation_sha256")
    attestation_path = state / str(attestation_relative or "")
    if (
        attestation_relative != "protected/upstream-attestation.json"
        or not isinstance(attestation_sha, str)
        or not attestation_path.is_file()
        or sha256_file(attestation_path) != attestation_sha
    ):
        raise FactoryError("可信 Git 文件模式未绑定有效的 upstream attestation")
    attestation = load_json(attestation_path)
    if (
        attestation.get("production_eligible") is not True
        or attestation.get("trees_match") is not True
        or attestation.get("base_tree") != provenance.get("base_tree")
        or attestation.get("fix_tree") != provenance.get("fix_tree")
    ):
        raise FactoryError("可信 Git 文件模式的 upstream tree 绑定无效")
    if record.get("schema_version") == 2 and (
        record.get("base_tree") != attestation.get("base_tree")
        or record.get("fix_tree") != attestation.get("fix_tree")
    ):
        raise FactoryError("可信 Git 文件模式清单与 attested upstream tree 不一致")

    # Keep deleted baseline paths in the map as well: hygiene scans compare the
    # candidate to the full D baseline, while the emitted manifest naturally only
    # includes paths that still exist.
    candidate_modes = dict(baseline_modes)
    for path in candidate_paths:
        candidate_modes.setdefault(path, default_mode)
    release_modes = dict(candidate_modes)
    for path in release_paths:
        release_modes.setdefault(path, default_mode)
    for path in public_test_paths:
        mode = fix_modes.get(path)
        if path in release_paths and mode not in {"100644", "100755"}:
            raise FactoryError(f"fix tree 缺少公开测试文件的可信 Git 模式: {path}")
        if path in release_paths:
            release_modes[path] = mode
    return candidate_modes, release_modes


def publication_quality_bindings(
    data: dict[str, Any],
    run_dir: Path,
    *,
    release_manifest_sha256: str,
    public_test_bundle_sha256: str,
) -> dict[str, str]:
    required_files = {
        "gate_sha256": run_dir / "gate.json",
        "submission_audit_sha256": run_dir / "submission-audit.json",
        "review_validation_sha256": run_dir / "controller-review-validation.json",
        "verify_sha256": run_dir / "verify.json",
    }
    missing = [path.name for path in required_files.values() if not path.is_file()]
    if missing:
        raise FactoryError("发布准备缺少验收产物: " + ", ".join(sorted(missing)))
    run = load_json(run_dir / "run.json")
    candidate = local_run_artifact_path(run.get("candidate_workspace"), run_dir / "candidate")
    if not candidate.is_dir() or not inside(candidate, run_dir):
        raise FactoryError("发布准备只能使用当前 run 内重建的 candidate")
    manifest = publication_file_manifest(candidate, exclude_root_git=True)
    allowlist = publication_source_allowlist(data, run_dir, candidate, sample_state(data) / "baseline")
    stable_json_names = {
        "gate_sha256", "submission_audit_sha256", "review_validation_sha256",
    }
    return {
        "sample_id": validated_id(data["sample_id"], "sample_id"),
        "run_id": validated_id(run_dir.name, "run_id"),
        **{
            name: semantic_json_sha256(path) if name in stable_json_names else sha256_file(path)
            for name, path in required_files.items()
        },
        "candidate_manifest_sha256": publication_manifest_sha256(manifest),
        "publication_manifest_sha256": release_manifest_sha256,
        "public_test_bundle_sha256": public_test_bundle_sha256,
        "input_manifest_sha256": manifest_fingerprint(data),
        "source_allowlist_sha256": manifest_fingerprint({
            key: value for key, value in allowlist.items() if key != "allowed_paths"
        }),
        "policy_sha256": hygiene_policy_sha256(),
    }


def publication_receipt_semantic(
    data: dict[str, Any],
    run_dir: Path,
    bindings: dict[str, str],
    source_target: Path,
    scan: dict[str, Any],
) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "flow": "publication",
        "stage": "publication-prepare",
        "owner": stage_owner("publication", "publication-prepare"),
        "status": "completed",
        "sample_id": data["sample_id"],
        "run_id": run_dir.name,
        "decision": "ready",
        "quality_bindings": bindings,
        "source_path": str(source_target),
        "source_manifest_sha256": scan["manifest_sha256"],
        "files_scanned": scan["files_scanned"],
        "bytes_scanned": scan["bytes_scanned"],
        "finding_count": scan["finding_count"],
        "repository_configuration_present": False,
        "git_repository_initialized": False,
        "commit_created": False,
        "remote_configured": False,
        "network_performed": False,
        "push_performed": False,
    }


def publication_plan_record(
    data: dict[str, Any],
    run_dir: Path,
    source_target: Path,
    source_manifest_sha256: str,
    receipt_sha256: str,
) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "sample_id": data["sample_id"],
        "run_id": run_dir.name,
        "status": "awaiting-publish-configuration",
        "source_path": str(source_target),
        "source_manifest_sha256": source_manifest_sha256,
        "publication_receipt_sha256": receipt_sha256,
        "ledger_status": "awaiting-publish-configuration",
        "required_later": [
            "fixed_remote_reachable",
            "target_branch_absent",
            "existing_git_author_identity",
            "existing_git_committer_identity",
        ],
        "git_repository_initialized": False,
        "commit_created": False,
        "remote_configured": False,
        "network_performed": False,
        "push_performed": False,
    }


def prepare_github_publication(data: dict[str, Any], run_dir: Path | None = None) -> dict[str, Any]:
    """Serialize publication validation, materialization, ledger and receipts."""
    run_dir = run_dir or latest_run(data["sample_id"])
    lock_path = acquire_publication_push_lock(data["sample_id"], run_dir.name)
    try:
        return _prepare_github_publication_locked(data, run_dir)
    finally:
        release_publication_push_lock(lock_path, data["sample_id"], run_dir.name)


def _prepare_github_publication_locked(
    data: dict[str, Any],
    run_dir: Path | None = None,
) -> dict[str, Any]:
    """Generate one publication tree while the run's publication lock is held."""
    require_valid(data)
    require_automated_source_policy(data)
    if data.get("task_type") != "bugfix":
        raise FactoryError("当前 GitHub 源码发布准备只接受已经产生实现改动的 bugfix")
    run_dir = run_dir or latest_run(data["sample_id"])
    if run_dir.resolve() != latest_run(data["sample_id"]).resolve():
        raise FactoryError("发布准备必须显式绑定该样本的最新验收 run")

    # 全部是确定性复算，不会调用 CLI 或任何模型。
    submission = audit_submission_artifacts(data, run_dir)
    gate = hard_gate(data, run_dir=run_dir)
    if run_dir.resolve() != latest_run(data["sample_id"]).resolve():
        raise FactoryError("验收复算期间出现更新的 run，禁止继续准备旧结果")
    if (
        gate.get("decision") != "accepted"
        or not gate.get("checks")
        or not all(value is True for value in gate["checks"].values())
        or submission.get("hard_pass") is not True
    ):
        raise FactoryError("只有当前复算仍为 accepted 且公开提交卫生门禁为零发现的结果才能准备发布")
    review_validation = load_json(run_dir / "controller-review-validation.json")
    if (
        review_validation.get("derived_trajectory_quality") != "high"
        or review_validation.get("accepted_by_controller") is not True
        or review_validation.get("structurally_valid") is not True
        or review_validation.get("errors")
    ):
        raise FactoryError("轨迹语义审查不是无错误的 high，禁止准备发布")

    run = load_json(run_dir / "run.json")
    candidate = local_run_artifact_path(run.get("candidate_workspace"), run_dir / "candidate")
    baseline = sample_state(data) / "baseline"
    require_no_link_components(baseline, STATE.parent, "publication baseline")
    allowlist = publication_source_allowlist(data, run_dir, candidate, baseline)
    if allowlist.get("hard_pass") is not True:
        raise FactoryError("candidate 源码不符合上游文件加显式新增路径白名单")
    candidate_allowed_paths = set(allowlist["allowed_paths"])
    test_contract = protected_public_test_contract(data)
    release_allowed_paths = candidate_allowed_paths | set(test_contract["public_test_paths"])
    candidate_paths = set(publication_file_manifest(candidate, exclude_root_git=True))
    canonical_file_modes, release_file_modes = publication_canonical_mode_maps(
        data,
        candidate_paths=candidate_paths,
        release_paths=release_allowed_paths,
        public_test_paths=set(test_contract["public_test_paths"]),
    )
    source_before = scan_publication_tree(
        candidate,
        baseline_root=baseline,
        exclude_root_git=True,
        allowed_file_paths=candidate_allowed_paths,
        canonical_file_modes=canonical_file_modes,
    )
    has_license = bool(allowlist.get("root_license_paths"))
    if source_before.get("hard_pass") is not True or not has_license:
        raise FactoryError("candidate 源码扫描未通过或缺少许可证文件，禁止准备发布")

    publication_root = STATE / "publications" / data["sample_id"] / run_dir.name
    require_no_link_components(publication_root, STATE.parent, "发布目录")
    publication_root.mkdir(parents=True, exist_ok=True)
    require_no_link_components(publication_root, STATE.parent, "发布目录")
    try:
        os.chmod(publication_root, stat.S_IRUSR | stat.S_IWUSR | stat.S_IXUSR)
    except OSError as exc:
        raise FactoryError(f"无法收紧发布目录权限: {exc}") from exc
    source_target = publication_root / "source"
    plan_path = publication_root / "publish-plan.json"
    receipt_path = publication_root / "publication-receipt.json"

    existing_job = publication_job(data["sample_id"], run_dir.name)
    if existing_job is not None and existing_job.get("status") == "awaiting-publish-configuration":
        bindings = publication_quality_bindings(
            data, run_dir,
            release_manifest_sha256=str(existing_job.get("publication_manifest_sha256")),
            public_test_bundle_sha256=test_contract["bundle_sha256"],
        )
        job = commit_publication_job(bindings)
        if not source_target.is_dir() or not plan_path.is_file() or not receipt_path.is_file():
            raise FactoryError("既有发布任务状态与磁盘产物不一致，禁止自动重建")
        current = scan_publication_tree(
            source_target,
            baseline_root=baseline,
            allowed_file_paths=release_allowed_paths,
            canonical_file_modes=release_file_modes,
        )
        if (
            current.get("hard_pass") is not True
            or current.get("manifest_sha256") != job.get("public_manifest_sha256")
            or current.get("manifest_sha256") != bindings["publication_manifest_sha256"]
        ):
            update_publication_job(
                data["sample_id"], run_dir.name, "publication-blocked",
                public_manifest_sha256=current.get("manifest_sha256"),
                error="既有公开源码树发生漂移",
            )
            raise FactoryError("既有公开源码树发生漂移，发布任务已阻断")
        try:
            receipt_record = load_json(receipt_path)
            plan_record = load_json(plan_path)
        except FactoryError as exc:
            update_publication_job(
                data["sample_id"], run_dir.name, "publication-blocked",
                public_manifest_sha256=current.get("manifest_sha256"),
                error="既有发布签收文件不可读",
            )
            raise FactoryError("既有发布签收文件不可读，发布任务已阻断") from exc
        expected_receipt = publication_receipt_semantic(
            data, run_dir, bindings, source_target, current
        )
        expected_plan = publication_plan_record(
            data,
            run_dir,
            source_target,
            current["manifest_sha256"],
            sha256_file(receipt_path),
        )
        if (
            stable_attestation_value(receipt_record) != expected_receipt
            or plan_record != expected_plan
        ):
            update_publication_job(
                data["sample_id"], run_dir.name, "publication-blocked",
                public_manifest_sha256=current.get("manifest_sha256"),
                error="既有发布签收文件发生漂移",
            )
            raise FactoryError("既有发布签收文件发生漂移，发布任务已阻断")
        return plan_record
    if existing_job is not None:
        raise FactoryError(f"发布任务当前状态不允许继续: {existing_job.get('status')}")
    if source_target.exists():
        raise FactoryError("发布源码目标在原子复制前已经存在")

    staging_parent = Path(tempfile.mkdtemp(prefix=".publication-", dir=publication_root))
    staging_source = staging_parent / "source"
    try:
        materialized = materialize_publication_source(
            candidate,
            staging_source,
            candidate_allowed_paths=candidate_allowed_paths,
            release_allowed_paths=release_allowed_paths,
            canonical_file_modes=canonical_file_modes,
            release_file_modes=release_file_modes,
            test_contract=test_contract,
        )
        source_after = scan_publication_tree(
            candidate,
            baseline_root=baseline,
            exclude_root_git=True,
            allowed_file_paths=candidate_allowed_paths,
            canonical_file_modes=canonical_file_modes,
        )
        staged = scan_publication_tree(
            staging_source,
            baseline_root=baseline,
            allowed_file_paths=release_allowed_paths,
            canonical_file_modes=release_file_modes,
        )
        if (
            source_after.get("hard_pass") is not True
            or staged.get("hard_pass") is not True
            or source_before.get("manifest_sha256") != source_after.get("manifest_sha256")
            or materialized["candidate_manifest_sha256"] != source_before.get("manifest_sha256")
            or materialized["manifest_sha256"] != staged.get("manifest_sha256")
            or (staging_source / ".git").exists()
        ):
            raise FactoryError("发布源码复制或测试注入后发生漂移或出现内部文件")
        bindings = publication_quality_bindings(
            data, run_dir,
            release_manifest_sha256=materialized["manifest_sha256"],
            public_test_bundle_sha256=test_contract["bundle_sha256"],
        )
        job = commit_publication_job(bindings)
        staging_source.replace(source_target)
        staging_parent.rmdir()
    except Exception as exc:
        if staging_parent.exists():
            safe_remove_tree(staging_parent, publication_root)
        existing = publication_job(data["sample_id"], run_dir.name)
        if existing is not None and existing.get("status") == "preparing":
            update_publication_job(data["sample_id"], run_dir.name, "publication-blocked", error=str(exc))
        raise

    if job.get("status") != "preparing":
        raise FactoryError(f"发布任务当前状态不允许继续: {job.get('status')}")

    final_scan = scan_publication_tree(
        source_target,
        baseline_root=baseline,
        allowed_file_paths=release_allowed_paths,
        canonical_file_modes=release_file_modes,
    )
    if (
        final_scan.get("hard_pass") is not True
        or final_scan.get("manifest_sha256") != bindings["publication_manifest_sha256"]
    ):
        update_publication_job(
            data["sample_id"], run_dir.name, "publication-blocked",
            public_manifest_sha256=final_scan.get("manifest_sha256"),
            error="原子落盘后的源码树复验失败",
        )
        raise FactoryError("原子落盘后的源码树复验失败")

    receipt = write_phase_artifact(
        receipt_path,
        flow="publication",
        stage="publication-prepare",
        status="completed",
        started_at=utc_now(),
        finished_at=utc_now(),
        sample_id=data["sample_id"],
        run_id=run_dir.name,
        decision="ready",
        quality_bindings=bindings,
        source_path=str(source_target),
        source_manifest_sha256=final_scan["manifest_sha256"],
        files_scanned=final_scan["files_scanned"],
        bytes_scanned=final_scan["bytes_scanned"],
        finding_count=final_scan["finding_count"],
        repository_configuration_present=False,
        git_repository_initialized=False,
        commit_created=False,
        remote_configured=False,
        network_performed=False,
        push_performed=False,
    )
    job = update_publication_job(
        data["sample_id"], run_dir.name, "awaiting-publish-configuration",
        public_manifest_sha256=final_scan["manifest_sha256"],
    )
    plan = publication_plan_record(
        data,
        run_dir,
        source_target,
        final_scan["manifest_sha256"],
        sha256_file(receipt_path),
    )
    if job["status"] != plan["ledger_status"]:
        raise FactoryError("发布准备账本未进入等待配置状态")
    write_json(plan_path, plan)
    return plan


def configured_publication_remote(defaults: dict[str, Any] | None = None) -> str:
    configured = (defaults or load_defaults()).get("publication")
    if not isinstance(configured, dict) or not isinstance(configured.get("remote"), str):
        raise FactoryError("部署配置的 publication.remote 缺失")
    remote = str(os.environ.get("GO_FACTORY_PUBLICATION_REMOTE") or configured.get("remote") or "").strip()
    if deployment_config.GITHUB_SSH_REMOTE.fullmatch(remote) is None:
        raise FactoryError("发布远端必须是部署配置批准的规范 GitHub SSH 仓库")
    if remote != FIXED_PUBLICATION_REMOTE:
        raise FactoryError(
            "publication.remote 必须严格等于固定交付仓库 "
            f"{FIXED_PUBLICATION_REMOTE}"
        )
    return remote


def publication_branch_name(data: dict[str, Any]) -> str:
    sample_id = validated_id(data.get("sample_id"), "sample_id")
    match = PUBLICATION_BRANCH.fullmatch(sample_id)
    if match is None or match.group(1) != data.get("task_type"):
        raise FactoryError("发布分支必须遵循 {task_type}_{library}_{三位序号}")
    upstream = canonical_github_repo_url(data.get("source", {}).get("upstream_repo"))
    if upstream is None:
        raise FactoryError("发布分支无法绑定规范的上游 GitHub 仓库")
    library = upstream.rsplit("/", 1)[-1].casefold()
    allowed_libraries = {library}
    if library.startswith("go-") and len(library) > 3:
        allowed_libraries.add(library[3:])
    if match.group(2) not in allowed_libraries:
        raise FactoryError("发布分支中的 library 必须等于上游仓库名或其规范 go- 前缀省略形式")
    return sample_id


def publication_git_environment(base: dict[str, str] | None = None) -> dict[str, str]:
    source = dict(os.environ if base is None else base)
    allowed = {
        "PATH", "SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT", "TEMP", "TMP",
        "TMPDIR", "HOME", "USERPROFILE", "HOMEDRIVE", "HOMEPATH",
        "APPDATA", "LOCALAPPDATA", "XDG_CONFIG_HOME", "SSH_AUTH_SOCK",
        "LANG", "LC_ALL",
    }
    environment = {
        key: value for key, value in source.items()
        if key.upper() in allowed and not key.upper().startswith("GIT_")
    }
    environment.pop("EMAIL", None)
    environment.update({
        "GIT_TERMINAL_PROMPT": "0",
        "GCM_INTERACTIVE": "never",
        "GIT_OPTIONAL_LOCKS": "0",
        "LC_ALL": "C",
    })
    return environment


def checked_publication_git(
    cwd: Path,
    arguments: list[str],
    environment: dict[str, str],
    *,
    timeout: int = 120,
) -> str:
    result = run_process(
        ["git", "-c", "user.useConfigOnly=true", *arguments],
        cwd=cwd,
        timeout=timeout,
        env=environment,
    )
    if result.get("returncode") != 0 or result.get("timed_out"):
        detail = str(result.get("stderr") or result.get("stdout") or "Git 命令失败").strip()
        raise FactoryError(detail[:1000])
    return str(result.get("stdout") or "")


def publication_git_bytes(
    cwd: Path,
    arguments: list[str],
    environment: dict[str, str],
    *,
    timeout: int = 120,
) -> bytes:
    try:
        completed = subprocess.run(
            ["git", "-c", "user.useConfigOnly=true", *arguments],
            cwd=str(cwd),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
            check=False,
            env=environment,
        )
    except subprocess.TimeoutExpired as exc:
        raise FactoryError("Git 二进制读取超时") from exc
    if completed.returncode != 0:
        raise FactoryError(completed.stderr.decode("utf-8", "replace")[:1000])
    return completed.stdout


def publication_git_write_blob(
    repository: Path,
    content: bytes,
    environment: dict[str, str],
) -> str:
    """Write exact source bytes as a Git blob without filters or line conversion."""
    try:
        completed = subprocess.run(
            ["git", "-c", "user.useConfigOnly=true", "hash-object", "-w", "--stdin"],
            cwd=str(repository),
            input=content,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=120,
            check=False,
            env=environment,
        )
    except subprocess.TimeoutExpired as exc:
        raise FactoryError("Git blob 写入超时") from exc
    object_id = completed.stdout.decode("ascii", "replace").strip()
    if completed.returncode != 0 or not FULL_GIT_SHA.fullmatch(object_id):
        raise FactoryError(completed.stderr.decode("utf-8", "replace")[:1000])
    return object_id


def publication_git_identity(
    cwd: Path,
    variable: str,
    environment: dict[str, str],
) -> dict[str, str]:
    if variable not in {"GIT_AUTHOR_IDENT", "GIT_COMMITTER_IDENT"}:
        raise FactoryError("非法 Git identity 变量")
    value = checked_publication_git(cwd, ["var", variable], environment).strip()
    match = re.fullmatch(r"(.+) <([^<>\r\n]+)> [0-9]+ [+-][0-9]{4}", value)
    if match is None:
        raise FactoryError(f"缺少可验证的现有 {variable}")
    name, email = match.group(1).strip(), match.group(2).strip()
    findings = [
        *text_hygiene_findings(name, location=f"{variable}.name"),
        *text_hygiene_findings(email, location=f"{variable}.email"),
    ]
    if not name or not email or findings:
        raise FactoryError(f"现有 {variable} 缺失或含公开痕迹")
    return {
        "name_sha256": hashlib.sha256(name.encode("utf-8")).hexdigest(),
        "email_sha256": hashlib.sha256(email.encode("utf-8")).hexdigest(),
        "name": name,
        "email": email,
    }


def publication_manifest_from_git_commit(
    repository: Path,
    commit: str,
    environment: dict[str, str],
) -> tuple[dict[str, dict[str, Any]], dict[str, bytes]]:
    listing = publication_git_bytes(
        repository, ["ls-tree", "-rz", "--full-tree", commit], environment
    )
    manifest: dict[str, dict[str, Any]] = {}
    blobs: dict[str, bytes] = {}
    for raw_entry in listing.split(b"\0"):
        if not raw_entry:
            continue
        try:
            header, raw_path = raw_entry.split(b"\t", 1)
            mode, object_type, object_id = header.decode("ascii").split(" ", 2)
            relative = raw_path.decode("utf-8")
        except (ValueError, UnicodeDecodeError) as exc:
            raise FactoryError("远端 Git tree 含不可解析条目") from exc
        if (
            object_type != "blob"
            or mode not in {"100644", "100755"}
            or relative in manifest
            or publication_path_findings(relative)
        ):
            raise FactoryError(f"远端 Git tree 含不安全路径、类型或模式: {relative}")
        blob = publication_git_bytes(
            repository, ["cat-file", "blob", object_id], environment
        )
        manifest[relative] = {
            "mode": mode,
            "size": len(blob),
            "sha256": hashlib.sha256(blob).hexdigest(),
        }
        blobs[relative] = blob
    return manifest, blobs


def materialize_verified_git_blobs(
    destination: Path,
    manifest: dict[str, dict[str, Any]],
    blobs: dict[str, bytes],
) -> None:
    if destination.exists() or set(manifest) != set(blobs):
        raise FactoryError("远端复验树目标或 blob 集合无效")
    destination.mkdir()
    for relative, item in sorted(manifest.items()):
        target = destination / relative
        if not inside(target, destination):
            raise FactoryError("远端复验树路径越界")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(blobs[relative])
        mode = stat.S_IRUSR | stat.S_IWUSR | stat.S_IRGRP | stat.S_IROTH
        if item["mode"] == "100755":
            mode |= stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH
        os.chmod(target, mode)


def publication_push_receipt_valid(data: dict[str, Any], run_dir: Path) -> dict[str, Any]:
    if run_dir.resolve() != latest_run(data["sample_id"]).resolve():
        raise FactoryError("发布签收只能绑定样本最新 run")
    root = STATE / "publications" / data["sample_id"] / run_dir.name
    receipt_path = root / "publication-push-receipt.json"
    prepare_receipt_path = root / "publication-receipt.json"
    intent_path = root / "publication-push-intent.json"
    source = root / "source"
    job = publication_job(data["sample_id"], run_dir.name)
    if (
        job is None
        or job.get("status") != "published"
        or not phase_artifact_valid(
            receipt_path, "publication", "publication-push", status="completed"
        )
        or not prepare_receipt_path.is_file()
        or is_link_or_reparse(prepare_receipt_path)
        or not intent_path.is_file()
        or is_link_or_reparse(intent_path)
        or not source.is_dir()
        or is_link_or_reparse(source)
    ):
        raise FactoryError("当前 accepted run 尚无完整 published 签收")
    receipt = load_json(receipt_path)
    prepare_receipt = load_json(prepare_receipt_path)
    intent = load_json(intent_path)
    source_paths = set(publication_file_manifest(source, exclude_root_git=True))
    test_contract = protected_public_test_contract(data)
    _, canonical_modes = publication_canonical_mode_maps(
        data,
        candidate_paths=source_paths,
        release_paths=source_paths,
        public_test_paths=set(test_contract["public_test_paths"]),
    )
    current_manifest = publication_file_manifest(
        source,
        exclude_root_git=True,
        canonical_file_modes=canonical_modes,
    )
    current_sha = publication_manifest_sha256(current_manifest)
    gate_sha = semantic_json_sha256(run_dir / "gate.json")
    quality_bindings = prepare_receipt.get("quality_bindings")
    if (
        receipt.get("sample_id") != data["sample_id"]
        or receipt.get("run_id") != run_dir.name
        or receipt.get("remote") != configured_publication_remote()
        or receipt.get("branch") != publication_branch_name(data)
        or receipt.get("remote_verified") is not True
        or receipt.get("source_manifest_sha256") != current_sha
        or receipt.get("remote_manifest_sha256") != current_sha
        or receipt.get("prepare_receipt_sha256") != sha256_file(prepare_receipt_path)
        or receipt.get("push_intent_sha256") != sha256_file(intent_path)
        or receipt.get("decision") != "published"
        or receipt.get("commit_parent_count") != 0
        or receipt.get("remote_scan_hard_pass") is not True
        or receipt.get("push_mode") != "create-only-force-with-lease-empty"
        or not FULL_GIT_SHA.fullmatch(str(receipt.get("commit_sha") or ""))
        or not FULL_GIT_SHA.fullmatch(str(receipt.get("tree_sha") or ""))
        or intent.get("sample_id") != data["sample_id"]
        or intent.get("run_id") != run_dir.name
        or intent.get("remote") != configured_publication_remote()
        or intent.get("branch") != receipt.get("branch")
        or intent.get("ref") != receipt.get("ref")
        or intent.get("commit_sha") != receipt.get("commit_sha")
        or intent.get("tree_sha") != receipt.get("tree_sha")
        or intent.get("source_manifest_sha256") != current_sha
        or intent.get("prepare_receipt_sha256") != sha256_file(prepare_receipt_path)
        or intent.get("gate_sha256") != gate_sha
        or intent.get("quality_bindings") != quality_bindings
        or intent.get("push_mode") != "create-only-force-with-lease-empty"
        or job.get("public_manifest_sha256") != current_sha
        or job.get("publication_manifest_sha256") != current_sha
        or job.get("remote_manifest_sha256") != current_sha
        or job.get("remote_url") != configured_publication_remote()
        or job.get("branch_name") != receipt.get("branch")
        or job.get("commit_sha") != receipt.get("commit_sha")
        or job.get("tree_sha") != receipt.get("tree_sha")
        or job.get("push_intent_sha256") != receipt.get("push_intent_sha256")
        or job.get("push_receipt_sha256") != sha256_file(receipt_path)
    ):
        raise FactoryError("published 签收、账本或本地发布源码绑定发生漂移")
    return receipt


def push_github_publication(
    data: dict[str, Any],
    run_dir: Path | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    """Serialize the complete publication validation, claim, push and receipt interval."""
    run_dir = run_dir or latest_run(data["sample_id"])
    lock_path = acquire_publication_push_lock(data["sample_id"], run_dir.name)
    try:
        receipt = _push_github_publication_locked(data, run_dir, **kwargs)
        transition_active_workflow_state(data, run_dir, "awaiting_export")
        return receipt
    finally:
        release_publication_push_lock(lock_path, data["sample_id"], run_dir.name)


def _push_github_publication_locked(
    data: dict[str, Any],
    run_dir: Path | None = None,
    *,
    _remote_for_test: str | None = None,
    _before_push_for_test: Any | None = None,
    _after_push_for_test: Any | None = None,
    _environment_for_test: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Create one clean orphan commit, create-only push it, then refetch and verify."""
    require_valid(data)
    require_automated_source_policy(data)
    run_dir = run_dir or latest_run(data["sample_id"])
    if run_dir.resolve() != latest_run(data["sample_id"]).resolve():
        raise FactoryError("只能发布样本最新 accepted run")
    previous_job = publication_job(data["sample_id"], run_dir.name)
    if previous_job is None:
        raise FactoryError("publication-push 前必须先完成独立的 publication-prepare 签收")
    if previous_job is not None and previous_job.get("status") == "published":
        return publication_push_receipt_valid(data, run_dir)
    if previous_job is not None and previous_job.get("status") == "publishing":
        raise FactoryError("上一次 publication-push 未闭合，远端结果不确定，禁止自动重推")
    if previous_job is not None and previous_job.get("status") == "publication-blocked":
        raise FactoryError("publication-push 已被终态阻断，禁止自动重推")
    remote = configured_publication_remote()
    branch = publication_branch_name(data)
    transport_remote = _remote_for_test or remote
    environment = publication_git_environment(_environment_for_test)
    publication_git_identity(run_dir, "GIT_AUTHOR_IDENT", environment)
    publication_git_identity(run_dir, "GIT_COMMITTER_IDENT", environment)
    preexisting = checked_publication_git(
        run_dir,
        ["ls-remote", "--heads", transport_remote, f"refs/heads/{branch}"],
        environment,
    )
    if preexisting.strip():
        raise FactoryError("目标发布分支已存在，禁止覆盖")
    publication_root = STATE / "publications" / data["sample_id"] / run_dir.name
    source = publication_root / "source"
    prepare_receipt_path = publication_root / "publication-receipt.json"
    plan_path = publication_root / "publish-plan.json"
    intent_path = publication_root / "publication-push-intent.json"
    push_receipt_path = publication_root / "publication-push-receipt.json"
    # push_github_publication already owns the same run-scoped publication lock,
    # so call the locked implementation directly instead of trying to re-enter it.
    plan = _prepare_github_publication_locked(data, run_dir)
    job = publication_job(data["sample_id"], run_dir.name)
    if (
        job is None
        or job.get("status") != "awaiting-publish-configuration"
        or plan.get("publication_receipt_sha256") != sha256_file(prepare_receipt_path)
        or plan.get("source_manifest_sha256") != job.get("publication_manifest_sha256")
        or intent_path.exists()
        or push_receipt_path.exists()
    ):
        raise FactoryError("publication-prepare 签收或发布账本状态不完整")
    source_paths = set(publication_file_manifest(source, exclude_root_git=True))
    test_contract = protected_public_test_contract(data)
    _, canonical_modes = publication_canonical_mode_maps(
        data,
        candidate_paths=source_paths,
        release_paths=source_paths,
        public_test_paths=set(test_contract["public_test_paths"]),
    )
    source_manifest = publication_file_manifest(
        source,
        exclude_root_git=True,
        canonical_file_modes=canonical_modes,
    )
    source_manifest_sha = publication_manifest_sha256(source_manifest)
    source_scan = scan_publication_tree(
        source,
        baseline_root=source,
        allowed_file_paths=set(source_manifest),
        canonical_file_modes=canonical_modes,
    )
    if (
        source_scan.get("hard_pass") is not True
        or source_manifest_sha != job.get("public_manifest_sha256")
        or source_manifest_sha != plan.get("source_manifest_sha256")
    ):
        raise FactoryError("待发布源码在 push 前发生漂移或痕迹扫描失败")
    commit_message = str(
        (data.get("publication") or {}).get("public_commit_message")
        or "Implement task fix"
    )
    if text_hygiene_findings(commit_message, location="commit.message"):
        raise FactoryError("公开 commit message 含内部或生成式工具痕迹")
    staging_parent = Path(tempfile.mkdtemp(prefix=".push-", dir=publication_root))
    repository = staging_parent / "repository"
    verify_repository = staging_parent / "remote-verify"
    remote_tree = staging_parent / "remote-tree"
    blocked_fields: dict[str, Any] = {
        "public_manifest_sha256": source_manifest_sha,
        "remote_url": remote,
        "branch_name": branch,
    }
    claimed_publishing = False
    try:
        empty_hooks = staging_parent / "empty-hooks"
        empty_template = staging_parent / "empty-template"
        empty_hooks.mkdir()
        empty_template.mkdir()
        copy_publication_source_tree(
            source,
            repository,
            allowed_file_paths=set(source_manifest),
            canonical_file_modes={path: item["mode"] for path, item in source_manifest.items()},
        )
        copied_scan = scan_publication_tree(
            repository,
            baseline_root=source,
            allowed_file_paths=set(source_manifest),
            canonical_file_modes=canonical_modes,
        )
        if copied_scan.get("hard_pass") is not True or publication_file_manifest(
            repository, canonical_file_modes=canonical_modes
        ) != source_manifest:
            raise FactoryError("临时 Git 树不是发布源码的逐字节副本")
        checked_publication_git(
            staging_parent,
            ["init", "--quiet", f"--initial-branch={branch}", f"--template={empty_template}", str(repository)],
            environment,
        )
        author = publication_git_identity(repository, "GIT_AUTHOR_IDENT", environment)
        committer = publication_git_identity(repository, "GIT_COMMITTER_IDENT", environment)
        for relative, item in sorted(source_manifest.items()):
            content = (repository / relative).read_bytes()
            if (
                len(content) != item["size"]
                or hashlib.sha256(content).hexdigest() != item["sha256"]
            ):
                raise FactoryError(f"写入 index 前源码字节漂移: {relative}")
            object_id = publication_git_write_blob(repository, content, environment)
            checked_publication_git(
                repository,
                ["update-index", "--add", "--cacheinfo", f"{item['mode']},{object_id},{relative}"],
                environment,
            )
        checked_publication_git(
            repository,
            [
                "-c", f"core.hooksPath={empty_hooks}", "-c", "commit.gpgsign=false",
                "commit", "--quiet", "--no-verify", "-m", commit_message,
            ],
            environment,
        )
        commit_sha = checked_publication_git(repository, ["rev-parse", "HEAD"], environment).strip()
        tree_sha = checked_publication_git(repository, ["rev-parse", "HEAD^{tree}"], environment).strip()
        parents = checked_publication_git(
            repository, ["rev-list", "--parents", "-n", "1", "HEAD"], environment
        ).strip().split()
        if len(parents) != 1 or parents[0] != commit_sha:
            raise FactoryError("公开提交必须是无父提交的 orphan commit")
        committed_manifest, _committed_blobs = publication_manifest_from_git_commit(
            repository, commit_sha, environment
        )
        if committed_manifest != source_manifest:
            raise FactoryError("公开 commit tree 与 publication source 不一致")
        commit_fields = checked_publication_git(
            repository, ["show", "-s", "--format=%an%n%ae%n%cn%n%ce%n%B", "HEAD"], environment
        )
        if text_hygiene_findings(commit_fields, location="commit.object"):
            raise FactoryError("公开 commit object 含内部或生成式工具痕迹")
        blocked_fields.update({"commit_sha": commit_sha, "tree_sha": tree_sha})
        preexisting = checked_publication_git(
            repository,
            ["ls-remote", "--heads", transport_remote, f"refs/heads/{branch}"],
            environment,
        )
        if preexisting.strip():
            raise FactoryError("目标发布分支已存在，禁止覆盖")
        intent = {
            "schema_version": 1,
            "sample_id": data["sample_id"],
            "run_id": run_dir.name,
            "remote": remote,
            "branch": branch,
            "ref": f"refs/heads/{branch}",
            "commit_sha": commit_sha,
            "tree_sha": tree_sha,
            "source_manifest_sha256": source_manifest_sha,
            "prepare_receipt_sha256": sha256_file(prepare_receipt_path),
            "gate_sha256": semantic_json_sha256(run_dir / "gate.json"),
            "quality_bindings": load_json(prepare_receipt_path).get("quality_bindings"),
            "author_identity_sha256": manifest_fingerprint({
                "name_sha256": author["name_sha256"], "email_sha256": author["email_sha256"],
            }),
            "committer_identity_sha256": manifest_fingerprint({
                "name_sha256": committer["name_sha256"], "email_sha256": committer["email_sha256"],
            }),
            "push_mode": "create-only-force-with-lease-empty",
            "created_at": utc_now(),
        }
        write_json(intent_path, intent)
        intent_sha = sha256_file(intent_path)
        blocked_fields["push_intent_sha256"] = intent_sha
        update_publication_job(
            data["sample_id"], run_dir.name, "publishing", **blocked_fields
        )
        claimed_publishing = True
        if _before_push_for_test is not None:
            _before_push_for_test(transport_remote, branch, environment)
        checked_publication_git(
            repository, ["remote", "add", "origin", transport_remote], environment
        )
        checked_publication_git(
            repository,
            [
                "push", "--porcelain",
                f"--force-with-lease=refs/heads/{branch}:",
                "origin", f"HEAD:refs/heads/{branch}",
            ],
            environment,
            timeout=300,
        )
        if _after_push_for_test is not None:
            _after_push_for_test(transport_remote, branch, environment)
        remote_ref = checked_publication_git(
            repository,
            ["ls-remote", "--heads", transport_remote, f"refs/heads/{branch}"],
            environment,
        ).strip().splitlines()
        expected_ref_line = f"{commit_sha}\trefs/heads/{branch}"
        if remote_ref != [expected_ref_line]:
            raise FactoryError("push 后远端 ref 不唯一或不等于本地 commit")
        verify_repository.mkdir()
        checked_publication_git(
            verify_repository,
            ["init", "--quiet", f"--template={empty_template}"],
            environment,
        )
        checked_publication_git(
            verify_repository,
            ["fetch", "--quiet", "--no-tags", transport_remote, f"refs/heads/{branch}"],
            environment,
            timeout=300,
        )
        fetched = checked_publication_git(
            verify_repository, ["rev-parse", "FETCH_HEAD"], environment
        ).strip()
        if fetched != commit_sha:
            raise FactoryError("独立 fetch 的 FETCH_HEAD 与已提交 commit 不一致")
        remote_parents = checked_publication_git(
            verify_repository,
            ["rev-list", "--parents", "-n", "1", "FETCH_HEAD"],
            environment,
        ).strip().split()
        if remote_parents != [commit_sha]:
            raise FactoryError("远端提交不是无父提交的 orphan commit")
        remote_manifest, remote_blobs = publication_manifest_from_git_commit(
            verify_repository, "FETCH_HEAD", environment
        )
        remote_manifest_sha = publication_manifest_sha256(remote_manifest)
        if remote_manifest != source_manifest or remote_manifest_sha != source_manifest_sha:
            raise FactoryError("远端 commit tree 与 publication receipt 不一致")
        materialize_verified_git_blobs(remote_tree, remote_manifest, remote_blobs)
        remote_scan = scan_publication_tree(
            remote_tree,
            baseline_root=source,
            allowed_file_paths=set(source_manifest),
            canonical_file_modes=canonical_modes,
        )
        if remote_scan.get("hard_pass") is not True:
            raise FactoryError("远端逐字节重建源码未通过痕迹扫描")
        receipt = write_phase_artifact(
            push_receipt_path,
            flow="publication",
            stage="publication-push",
            status="completed",
            started_at=intent["created_at"],
            finished_at=utc_now(),
            sample_id=data["sample_id"],
            run_id=run_dir.name,
            decision="published",
            remote=remote,
            branch=branch,
            ref=f"refs/heads/{branch}",
            commit_sha=commit_sha,
            tree_sha=tree_sha,
            commit_parent_count=0,
            source_manifest_sha256=source_manifest_sha,
            remote_manifest_sha256=remote_manifest_sha,
            prepare_receipt_sha256=sha256_file(prepare_receipt_path),
            push_intent_sha256=intent_sha,
            remote_verified=True,
            remote_scan_hard_pass=True,
            remote_file_count=len(remote_manifest),
            push_mode="create-only-force-with-lease-empty",
        )
        receipt_sha = sha256_file(push_receipt_path)
        update_publication_job(
            data["sample_id"], run_dir.name, "published",
            public_manifest_sha256=source_manifest_sha,
            remote_url=remote,
            branch_name=branch,
            commit_sha=commit_sha,
            tree_sha=tree_sha,
            push_intent_sha256=intent_sha,
            push_receipt_sha256=receipt_sha,
            remote_manifest_sha256=remote_manifest_sha,
        )
        publication_push_receipt_valid(data, run_dir)
        return receipt
    except Exception as exc:
        current = publication_job(data["sample_id"], run_dir.name)
        if claimed_publishing and current is not None and current.get("status") == "publishing":
            fields = {
                **blocked_fields,
                "push_receipt_sha256": None,
                "remote_manifest_sha256": None,
            }
            update_publication_job(
                data["sample_id"], run_dir.name, "publication-blocked",
                error=str(exc)[:1000],
                **fields,
            )
        raise
    finally:
        if staging_parent.exists():
            safe_remove_tree(staging_parent, publication_root)


def parse_jsonl(path: Path) -> list[Any]:
    events: list[Any] = []
    if not path.exists():
        return events
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        try:
            events.append(json.loads(line))
        except json.JSONDecodeError:
            events.append({"type": "unparsed", "line": number, "text": line})
    return events


def artifact_node_executable() -> Path:
    defaults = load_defaults()
    in_wsl = bool(os.environ.get("WSL_DISTRO_NAME"))
    configured = os.environ.get("GO_FACTORY_ARTIFACT_NODE") or (
        defaults.get("artifact_node_wsl") if in_wsl else defaults.get("artifact_node")
    )
    configured_modules = (
        os.environ.get("GO_FACTORY_NODE_MODULES")
        or os.environ.get("CODEX_WORKSPACE_NODE_MODULES")
        or (defaults.get("artifact_node_modules_wsl") if in_wsl else defaults.get("artifact_node_modules"))
    )
    windows_bundled_node = None
    if in_wsl and configured_modules:
        module_root = Path(configured_modules)
        candidate = module_root.parent / "bin" / "node.exe"
        windows_bundled_node = candidate if candidate.is_file() else None
    candidates = [
        Path(configured) if configured else None,
        windows_bundled_node,
        Path(shutil.which("node")) if shutil.which("node") else None,
        Path.home()
        / ".cache"
        / "codex-runtimes"
        / "codex-primary-runtime"
        / "dependencies"
        / "node"
        / "bin"
        / ("node.exe" if os.name == "nt" else "node"),
    ]
    for candidate in candidates:
        if candidate is not None and candidate.is_file():
            return candidate
    raise FactoryError(
        "找不到用于生成最终 Excel 的 Node.js；可通过 GO_FACTORY_ARTIFACT_NODE 指定可执行文件"
    )


def translate_wsl_path(value: str | Path, *, to_windows: bool) -> str:
    """严格使用 wslpath 在 WSL 与 Windows 原生工具之间转换单个路径。"""
    flag = "-w" if to_windows else "-u"
    result = run_process(["wslpath", flag, str(value)], timeout=20)
    translated = str(result.get("stdout") or "").strip()
    if result["returncode"] != 0 or result.get("timed_out") or not translated:
        detail = result.get("stderr") or result.get("stdout") or "未知错误"
        raise FactoryError(f"wslpath {flag} 转换失败: {detail}")
    return translated


def refresh_delivery_workbooks(
    *,
    promote_output_dir: Path | None = None,
) -> dict[str, Any]:
    """Serialize the shared workbook aggregator across all controller slots."""
    owner = f"delivery-{os.getpid()}-{threading.get_ident()}-{secrets.token_hex(4)}"
    lease = acquire_serial_resource_lease("delivery", owner)
    try:
        return _refresh_delivery_workbooks_unlocked(
            promote_output_dir=promote_output_dir,
        )
    finally:
        release_resource_lease(lease)


def _refresh_delivery_workbooks_unlocked(
    *,
    promote_output_dir: Path | None = None,
) -> dict[str, Any]:
    """从全部最新 accepted+published 记录重建内部表格，并可显式正式晋升。"""
    script = ROOT / "tools" / "build_delivery_workbooks.mjs"
    if not script.is_file():
        raise FactoryError(f"最终表格生成脚本不存在: {script}")
    output_dir = STATE / "internal-delivery-workbooks"
    require_no_link_components(output_dir, STATE.parent, "内部表格目录")
    node = artifact_node_executable()
    configured_template = os.environ.get("GO_FACTORY_DELIVERY_TEMPLATE") or (
        str(DEPLOYMENT_SETTINGS.delivery_template)
        if DEPLOYMENT_SETTINGS is not None and DEPLOYMENT_SETTINGS.delivery_template is not None
        else None
    )
    if configured_template:
        template_path = Path(configured_template).expanduser().resolve()
    elif DEPLOYMENT_SETTINGS is not None:
        raise FactoryError("部署模式必须通过 GO_FACTORY_DELIVERY_TEMPLATE 固定交付模板")
    else:
        # The deployer pins the production template through deployment settings.
        # Keep the checkout runnable for local verification by using the blank,
        # versioned package template instead of a sibling directory from one
        # developer machine.
        template_path = (ROOT.parent / "templates" / FORMAL_DELIVERY_WORKBOOK_NAME).resolve()
    if not template_path.is_file():
        raise FactoryError(f"交付模板不存在: {template_path}")
    windows_node_from_wsl = bool(os.environ.get("WSL_DISTRO_NAME")) and node.suffix.lower() == ".exe"
    path_argument = (
        (lambda path: translate_wsl_path(path, to_windows=True))
        if windows_node_from_wsl
        else (lambda path: str(path))
    )
    child_env: dict[str, str] | None = None
    if windows_node_from_wsl:
        child_env = os.environ.copy()
        defaults = load_defaults()
        configured_modules = (
            child_env.get("GO_FACTORY_NODE_MODULES")
            or child_env.get("CODEX_WORKSPACE_NODE_MODULES")
            or defaults.get("artifact_node_modules_wsl")
        )
        if configured_modules:
            if configured_modules.startswith("/"):
                child_env["GO_FACTORY_NODE_MODULES"] = translate_wsl_path(
                    configured_modules, to_windows=True
                )
        else:
            bundled_modules = node.parent.parent / "node_modules"
            if bundled_modules.is_dir():
                child_env["GO_FACTORY_NODE_MODULES"] = translate_wsl_path(
                    bundled_modules, to_windows=True
                )
    command = [
        str(node),
        path_argument(script),
        "--root",
        path_argument(ROOT),
        "--samples",
        path_argument(
            Path(
                os.environ.get("GO_FACTORY_SAMPLE_DEFINITIONS_ROOT")
                or (ROOT / "samples")
            ).expanduser().resolve()
        ),
        "--state",
        path_argument(STATE),
        "--runs",
        path_argument(DELIVERY_RUNS_ROOT),
        "--output",
        path_argument(output_dir),
        "--publication-remote",
        configured_publication_remote(),
        "--template",
        path_argument(template_path),
    ]
    prior_formal_workbook = (
        configured_formal_delivery_root() / FORMAL_DELIVERY_WORKBOOK_NAME
    )
    if _path_lexists(prior_formal_workbook):
        require_trusted_regular_file(
            prior_formal_workbook, "上一版正式交付工作簿"
        )
        require_no_link_components(
            prior_formal_workbook,
            prior_formal_workbook.parent,
            "上一版正式交付工作簿",
        )
        command.extend([
            "--attested-workbook",
            path_argument(prior_formal_workbook),
        ])
    if promote_output_dir is not None:
        command.extend([
            "--promote",
            "--promote-output-dir",
            path_argument(promote_output_dir),
        ])
    result = run_process(
        command,
        cwd=ROOT,
        timeout=300,
        env=child_env,
    )
    if result["returncode"] != 0 or result["timed_out"]:
        raise FactoryError(f"重建最终 Excel 失败:\n{result['stderr'] or result['stdout']}")
    summary: dict[str, Any] | None = None
    for line in reversed(result["stdout"].splitlines()):
        try:
            value = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict) and value.get("schema_version") == 1:
            summary = value
            break
    if summary is None:
        raise FactoryError("最终 Excel 生成脚本没有返回可解析的结果")
    compact = {
        "generated_at": summary.get("generated_at"),
        "source_record_count": summary.get("source_record_count"),
    }
    for bucket in ("confirmed",):
        item = summary.get(bucket)
        if not isinstance(item, dict) or item.get("headers") != DELIVERY_TABLE_HEADERS:
            raise FactoryError(f"最终 Excel 的 {bucket} 字段契约不匹配")
        reported_path = str(item.get("path") or "")
        workbook_path = Path(
            translate_wsl_path(reported_path, to_windows=False)
            if windows_node_from_wsl
            else reported_path
        )
        expected_name = INTERNAL_DELIVERY_WORKBOOK_NAME
        if workbook_path.resolve() != (output_dir / expected_name).resolve():
            raise FactoryError(f"最终 Excel 返回了意外路径: {workbook_path}")
        if not workbook_path.is_file():
            raise FactoryError(f"最终 Excel 未生成: {workbook_path}")
        compact[bucket] = {
            "path": str(workbook_path),
            "count": item.get("count"),
            "sheet": item.get("sheet"),
        }
    if promote_output_dir is not None:
        promotion = summary.get("promotion")
        trajectories = summary.get("trajectories")
        if not isinstance(promotion, dict) or not isinstance(trajectories, list):
            raise FactoryError("正式晋升脚本没有返回完整 promotion 与 trajectory 清单")
        reported_output = str(promotion.get("output_dir") or "")
        promoted_dir = Path(
            translate_wsl_path(reported_output, to_windows=False)
            if windows_node_from_wsl else reported_output
        )
        if promoted_dir.resolve() != promote_output_dir.resolve():
            raise FactoryError(f"正式晋升返回了意外目录: {promoted_dir}")
        reported_workbook = str(promotion.get("workbook") or "")
        promoted_workbook = Path(
            translate_wsl_path(reported_workbook, to_windows=False)
            if windows_node_from_wsl else reported_workbook
        )
        if promoted_workbook.resolve() != (promoted_dir / FORMAL_DELIVERY_WORKBOOK_NAME).resolve():
            raise FactoryError(f"正式晋升返回了意外工作簿路径: {promoted_workbook}")
        reported_trajectory_names: set[str] = set()
        reported_trajectory_hashes: dict[str, str] = {}
        for item in trajectories:
            name = item.get("name") if isinstance(item, dict) else None
            if (
                not isinstance(name, str)
                or not name.endswith(DELIVERY_TRAJECTORY_SUFFIX)
                or Path(name).name != name
                or name in reported_trajectory_names
                or not isinstance(item.get("sha256"), str)
            ):
                raise FactoryError("正式晋升返回了非法或重复 trajectory 文件名")
            reported_trajectory_names.add(name)
            reported_trajectory_hashes[name] = item["sha256"]
        internal_entries = list(output_dir.iterdir())
        internal_names = {path.name for path in internal_entries}
        if any(not path.is_file() or is_link_or_reparse(path) for path in internal_entries):
            raise FactoryError("内部验收目录只允许普通文件")
        expected_internal_fixed = {
            INTERNAL_DELIVERY_WORKBOOK_NAME,
            "表格生成记录.json",
        }
        expected_trajectory_names = {
            name for name in internal_names if name.endswith(DELIVERY_TRAJECTORY_SUFFIX)
        }
        if (
            internal_names != expected_internal_fixed | expected_trajectory_names
            or expected_trajectory_names != reported_trajectory_names
        ):
            raise FactoryError("内部验收目录与 accepted+published trajectory 清单不一致")
        for name in expected_trajectory_names:
            if sha256_file(output_dir / name) != reported_trajectory_hashes[name]:
                raise FactoryError(f"内部 trajectory 与生成清单摘要不一致: {name}")
        expected_names = {FORMAL_DELIVERY_WORKBOOK_NAME, *expected_trajectory_names}
        if not promoted_dir.is_dir() or is_link_or_reparse(promoted_dir):
            raise FactoryError("正式晋升目标不是普通目录")
        actual_entries = list(promoted_dir.iterdir())
        actual_names = {path.name for path in actual_entries}
        if actual_names != expected_names or len(actual_entries) != len(expected_names):
            raise FactoryError(
                "正式晋升目录文件集合不匹配: " + ", ".join(sorted(actual_names))
            )
        for path in actual_entries:
            if not path.is_file() or is_link_or_reparse(path):
                raise FactoryError(f"正式晋升目录只允许普通文件: {path.name}")
            internal_name = (
                INTERNAL_DELIVERY_WORKBOOK_NAME
                if path.name == FORMAL_DELIVERY_WORKBOOK_NAME else path.name
            )
            internal_path = output_dir / internal_name
            if not internal_path.is_file() or sha256_file(path) != sha256_file(internal_path):
                raise FactoryError(f"正式晋升文件与内部验收产物字节不一致: {path.name}")
        reported_files = promotion.get("files")
        if not isinstance(reported_files, list):
            raise FactoryError("正式晋升脚本未返回文件摘要清单")
        reported_manifest = {
            item.get("name"): (item.get("size"), item.get("sha256"))
            for item in reported_files if isinstance(item, dict)
        }
        actual_manifest = {
            path.name: (path.stat().st_size, sha256_file(path)) for path in actual_entries
        }
        if len(reported_files) != len(actual_manifest) or reported_manifest != actual_manifest:
            raise FactoryError("正式晋升脚本摘要与正式目录字节不一致")
        compact["promotion"] = {
            "output_dir": str(promoted_dir),
            "workbook": str(promoted_dir / FORMAL_DELIVERY_WORKBOOK_NAME),
            "trajectory_count": len(expected_trajectory_names),
            "files": sorted(actual_manifest),
            "file_manifest": [
                {"name": name, "size": size, "sha256": sha256}
                for name, (size, sha256) in sorted(actual_manifest.items())
            ],
            "replaced_existing_bundle": bool(promotion.get("replaced_existing_bundle")),
        }
    return compact


XLSX_MAIN_NAMESPACE = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
XLSX_REL_NAMESPACE = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
XLSX_PACKAGE_REL_NAMESPACE = "http://schemas.openxmlformats.org/package/2006/relationships"


def delivery_trajectory_name(data: dict[str, Any], run_dir: Path) -> str:
    sample_id = validated_id(data.get("sample_id"), "sample_id")
    run_id = validated_id(run_dir.name, "run_id")
    return f"{sample_id}_{run_id}{DELIVERY_TRAJECTORY_SUFFIX}"


def configured_formal_delivery_root() -> Path:
    if DEPLOYMENT_SETTINGS is not None:
        return DEPLOYMENT_SETTINGS.paths.delivery_root.resolve()
    # Non-deployment runs keep generated delivery data under their state root.
    # Server deployments always take the shared root from deployment settings.
    return (STATE / "formal-delivery").resolve()


def configured_sample_definitions_root() -> Path:
    configured = os.environ.get("GO_FACTORY_SAMPLE_DEFINITIONS_ROOT")
    if configured is not None:
        if not configured.strip():
            raise FactoryError("GO_FACTORY_SAMPLE_DEFINITIONS_ROOT 不能为空")
        root = Path(configured).expanduser()
        if not root.is_absolute():
            raise FactoryError("GO_FACTORY_SAMPLE_DEFINITIONS_ROOT 必须是绝对路径")
    else:
        root = ROOT / "samples"
    return root.absolute()


def delivery_rebuild_setup_root(data: dict[str, Any], run_dir: Path) -> Path:
    return (
        STATE / "delivery-rebuild-inputs"
        / validated_id(data.get("sample_id"), "sample_id")
        / validated_id(run_dir.name, "run_id")
    )


def _trusted_sample_definition_setup(
    data: dict[str, Any],
) -> tuple[Path, bytes, str]:
    """Read the exact external setup bytes without following aliases or links."""
    definitions_root = configured_sample_definitions_root()
    if not definitions_root.is_dir() or is_link_or_reparse(definitions_root):
        raise FactoryError("样本定义根目录不存在、不是目录或是链接/reparse point")
    require_no_link_components(
        definitions_root, Path(definitions_root.anchor), "样本定义根目录"
    )
    sample_id = validated_id(data.get("sample_id"), "sample_id")
    sample_directory = definitions_root / sample_id
    if not sample_directory.is_dir() or is_link_or_reparse(sample_directory):
        raise FactoryError(f"样本定义目录不存在或不可信: {sample_directory}")
    require_no_link_components(sample_directory, definitions_root, "样本定义目录")
    manifest_path = sample_directory / "manifest.json"
    setup_path = sample_directory / "setup.sh"
    for path, label in (
        (manifest_path, "样本定义 manifest"),
        (setup_path, "样本定义 setup.sh"),
    ):
        require_trusted_regular_file(path, label)
        require_no_link_components(path, sample_directory, label)
    definition = load_json(manifest_path)
    if (
        definition.get("sample_id") != sample_id
        or manifest_fingerprint(definition) != manifest_fingerprint(data)
    ):
        raise FactoryError("样本定义 manifest 与当前已冻结 manifest 不一致")
    setup_bytes = setup_path.read_bytes()
    if not setup_bytes or len(setup_bytes) > 1024 * 1024:
        raise FactoryError("样本定义 setup.sh 为空或超过 1 MiB")
    try:
        setup_text = setup_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise FactoryError("样本定义 setup.sh 不是 UTF-8") from exc
    source = data.get("source") if isinstance(data.get("source"), dict) else {}
    if (
        str(source.get("upstream_repo") or "") not in setup_text
        or str(source.get("base_commit") or "") not in setup_text
    ):
        raise FactoryError("样本定义 setup.sh 未绑定上游仓库和问题提交 D")
    return setup_path, setup_bytes, sha256_file(manifest_path)


def validate_delivery_rebuild_setup_archive(
    data: dict[str, Any], run_dir: Path
) -> dict[str, Any]:
    archive_root = delivery_rebuild_setup_root(data, run_dir)
    require_no_link_components(
        archive_root, STATE / "delivery-rebuild-inputs", "交付重建 setup 档案"
    )
    if not archive_root.is_dir() or is_link_or_reparse(archive_root):
        raise FactoryError("交付重建 setup 档案不存在或不是普通目录")
    actual_names = {path.name for path in archive_root.iterdir()}
    if actual_names != {"setup.sh", "setup-receipt.json"}:
        raise FactoryError("交付重建 setup 档案文件集合不完整")
    setup_path = archive_root / "setup.sh"
    receipt_path = archive_root / "setup-receipt.json"
    for path, label in (
        (setup_path, "交付重建 setup.sh"),
        (receipt_path, "交付重建 setup receipt"),
    ):
        require_trusted_regular_file(path, label)
        require_no_link_components(path, archive_root, label)
    receipt = load_json(receipt_path)
    setup_bytes = setup_path.read_bytes()
    source = data.get("source") if isinstance(data.get("source"), dict) else {}
    try:
        setup_text = setup_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise FactoryError("交付重建 setup.sh 不是 UTF-8") from exc
    expected = {
        "schema_version": 1,
        "sample_id": validated_id(data.get("sample_id"), "sample_id"),
        "run_id": validated_id(run_dir.name, "run_id"),
        "manifest_sha256": manifest_fingerprint(data),
        "upstream_repo": source.get("upstream_repo"),
        "base_commit": source.get("base_commit"),
        "setup_file": "setup.sh",
        "setup_size": len(setup_bytes),
        "setup_sha256": hashlib.sha256(setup_bytes).hexdigest(),
    }
    if (
        not isinstance(receipt, dict)
        or any(receipt.get(key) != value for key, value in expected.items())
        or not isinstance(receipt.get("definition_manifest_sha256"), str)
        or re.fullmatch(r"[0-9a-f]{64}", receipt["definition_manifest_sha256"])
        is None
        or not isinstance(receipt.get("created_at"), str)
        or not receipt["created_at"]
        or str(source.get("upstream_repo") or "") not in setup_text
        or str(source.get("base_commit") or "") not in setup_text
    ):
        raise FactoryError("交付重建 setup 档案的身份或字节绑定无效")
    return {
        "archive_id": (
            f"{validated_id(data.get('sample_id'), 'sample_id')}/"
            f"{validated_id(run_dir.name, 'run_id')}"
        ),
        "setup_file": "setup.sh",
        "setup_size": len(setup_bytes),
        "setup_sha256": expected["setup_sha256"],
        "receipt_file": "setup-receipt.json",
        "receipt_sha256": sha256_file(receipt_path),
    }


def archive_delivery_rebuild_setup(
    data: dict[str, Any], run_dir: Path
) -> dict[str, Any] | None:
    """Write-once archive of the external setup bytes needed by later exports."""
    if data.get("task_type") != "bugfix":
        return None
    sample_id = validated_id(data.get("sample_id"), "sample_id")
    owner = validated_id(
        f"setup-archive-{os.getpid()}-{threading.get_ident()}",
        "delivery_rebuild_setup_owner",
    )
    resource = "delivery-rebuild-setup-" + hashlib.sha256(
        f"{sample_id}/{run_dir.name}".encode("utf-8")
    ).hexdigest()[:20]
    lease = acquire_serial_resource_lease(
        resource, owner, lease_seconds=120, wait_seconds=120
    )
    try:
        archive_root = delivery_rebuild_setup_root(data, run_dir)
        if _path_lexists(archive_root):
            return validate_delivery_rebuild_setup_archive(data, run_dir)
        _setup_source, setup_bytes, definition_manifest_sha = (
            _trusted_sample_definition_setup(data)
        )
        parent = archive_root.parent
        parent.mkdir(parents=True, exist_ok=True)
        require_no_link_components(parent, STATE, "交付重建 setup 档案父目录")
        staging = Path(tempfile.mkdtemp(prefix=".setup-", dir=parent))
        try:
            (staging / "setup.sh").write_bytes(setup_bytes)
            source = data.get("source") if isinstance(data.get("source"), dict) else {}
            write_json(staging / "setup-receipt.json", {
                "schema_version": 1,
                "sample_id": sample_id,
                "run_id": validated_id(run_dir.name, "run_id"),
                "manifest_sha256": manifest_fingerprint(data),
                "definition_manifest_sha256": definition_manifest_sha,
                "upstream_repo": source.get("upstream_repo"),
                "base_commit": source.get("base_commit"),
                "setup_file": "setup.sh",
                "setup_size": len(setup_bytes),
                "setup_sha256": hashlib.sha256(setup_bytes).hexdigest(),
                "created_at": utc_now(),
            })
            staging.replace(archive_root)
        except BaseException:
            if staging.exists():
                safe_remove_tree(staging, parent)
            raise
        return validate_delivery_rebuild_setup_archive(data, run_dir)
    finally:
        release_resource_lease(lease)


def _read_small_xlsx_member(archive: zipfile.ZipFile, name: str) -> bytes:
    try:
        item = archive.getinfo(name)
    except KeyError as exc:
        raise FactoryError(f"正式交付工作簿缺少内部文件: {name}") from exc
    if item.file_size > 64 * 1024 * 1024 or item.flag_bits & 0x1:
        raise FactoryError(f"正式交付工作簿内部文件过大或已加密: {name}")
    return archive.read(item)


def _xlsx_cell_text(cell: ET.Element, shared_strings: list[str]) -> str:
    cell_type = cell.get("t")
    if cell_type == "inlineStr":
        return "".join(
            node.text or "" for node in cell.iter(f"{{{XLSX_MAIN_NAMESPACE}}}t")
        )
    value = cell.find(f"{{{XLSX_MAIN_NAMESPACE}}}v")
    raw = value.text if value is not None and value.text is not None else ""
    if cell_type == "s":
        try:
            index = int(raw)
            return shared_strings[index]
        except (ValueError, IndexError) as exc:
            raise FactoryError("正式交付工作簿含非法 shared string 索引") from exc
    return raw


def verify_formal_workbook_row(
    workbook: Path,
    *,
    sample_id: str,
    trajectory_name: str,
) -> dict[str, Any]:
    """Reopen the xlsx and prove the exact headers and one sample/trajectory row."""
    if not workbook.is_file() or is_link_or_reparse(workbook):
        raise FactoryError("正式交付工作簿不存在或不是普通文件")
    try:
        with zipfile.ZipFile(workbook, "r") as archive:
            workbook_xml = ET.fromstring(_read_small_xlsx_member(archive, "xl/workbook.xml"))
            relationships_xml = ET.fromstring(
                _read_small_xlsx_member(archive, "xl/_rels/workbook.xml.rels")
            )
            relationship_targets = {
                item.get("Id"): item.get("Target")
                for item in relationships_xml.findall(
                    f"{{{XLSX_PACKAGE_REL_NAMESPACE}}}Relationship"
                )
            }
            sheet_target = None
            for sheet in workbook_xml.findall(
                f".//{{{XLSX_MAIN_NAMESPACE}}}sheet"
            ):
                if sheet.get("name") == "Goleta 生产数据":
                    relation_id = sheet.get(f"{{{XLSX_REL_NAMESPACE}}}id")
                    sheet_target = relationship_targets.get(relation_id)
                    break
            if not isinstance(sheet_target, str) or not sheet_target:
                raise FactoryError("正式交付工作簿缺少 Goleta 生产数据 工作表")
            raw_target = sheet_target.replace("\\", "/").lstrip("/")
            target = PurePosixPath(raw_target)
            if target.is_absolute() or any(part in {"", ".", ".."} for part in target.parts):
                raise FactoryError("正式交付工作表关系路径不安全")
            sheet_member = target.as_posix() if target.parts[0] == "xl" else (PurePosixPath("xl") / target).as_posix()

            shared_strings: list[str] = []
            if "xl/sharedStrings.xml" in archive.namelist():
                shared_xml = ET.fromstring(
                    _read_small_xlsx_member(archive, "xl/sharedStrings.xml")
                )
                shared_strings = [
                    "".join(
                        node.text or ""
                        for node in item.iter(f"{{{XLSX_MAIN_NAMESPACE}}}t")
                    )
                    for item in shared_xml.findall(f"{{{XLSX_MAIN_NAMESPACE}}}si")
                ]
            sheet_xml = ET.fromstring(_read_small_xlsx_member(archive, sheet_member))
    except (OSError, zipfile.BadZipFile, ET.ParseError) as exc:
        raise FactoryError(f"正式交付工作簿无法重新打开核验: {exc}") from exc

    headers: dict[str, str] = {}
    matches = 0
    for row in sheet_xml.findall(f".//{{{XLSX_MAIN_NAMESPACE}}}row"):
        values: dict[str, str] = {}
        for cell in row.findall(f"{{{XLSX_MAIN_NAMESPACE}}}c"):
            reference = str(cell.get("r") or "")
            match = re.fullmatch(r"([A-Z]+)([1-9][0-9]*)", reference)
            if match is None:
                raise FactoryError("正式交付工作簿含无法定位的单元格")
            column, row_number = match.groups()
            text_value = _xlsx_cell_text(cell, shared_strings)
            values[column] = text_value
            if row_number == "1":
                headers[column] = text_value
        if values.get("A") == sample_id and values.get("K") == trajectory_name:
            matches += 1
    expected_headers = {
        chr(ord("A") + index): value
        for index, value in enumerate(DELIVERY_TABLE_HEADERS)
    }
    if headers != expected_headers:
        raise FactoryError("正式交付工作簿的十八字段表头发生漂移")
    if matches != 1:
        raise FactoryError("正式交付工作簿未唯一引用当前样本的原始 trajectory")
    return {
        "headers_sha256": manifest_fingerprint(expected_headers),
        "matching_rows": matches,
    }


def _indexed_evidence_file(
    evidence_dir: Path,
    evidence_index: dict[str, Any],
    name: str,
) -> Path:
    files = evidence_index.get("files")
    if not isinstance(files, list):
        raise FactoryError("内部交付 evidence-index 缺少文件清单")
    matches = [item for item in files if isinstance(item, dict) and item.get("name") == name]
    path = evidence_dir / name
    if len(matches) != 1 or not path.is_file() or is_link_or_reparse(path):
        raise FactoryError(f"内部交付证据缺少唯一普通文件: {name}")
    item = matches[0]
    if item.get("size") != path.stat().st_size or item.get("sha256") != sha256_file(path):
        raise FactoryError(f"内部交付证据与索引哈希不一致: {name}")
    return path


def write_formal_export_receipt(
    data: dict[str, Any],
    run_dir: Path,
    promotion: dict[str, Any],
    publication: dict[str, Any],
    *,
    _expected_output_dir_for_test: Path | None = None,
) -> dict[str, Any]:
    output_dir = Path(str(promotion.get("output_dir") or "")).resolve()
    expected_output_dir = (
        _expected_output_dir_for_test.resolve()
        if _expected_output_dir_for_test is not None
        else configured_formal_delivery_root()
    )
    if output_dir != expected_output_dir:
        raise FactoryError("正式 export 返回的交付目录不是固定 delivery_root")
    trajectory_name = delivery_trajectory_name(data, run_dir)
    workbook = output_dir / FORMAL_DELIVERY_WORKBOOK_NAME
    delivered_trajectory = output_dir / trajectory_name
    internal_dir = STATE / "internal-delivery-workbooks"
    internal_workbook = internal_dir / INTERNAL_DELIVERY_WORKBOOK_NAME
    internal_trajectory = internal_dir / trajectory_name
    evidence_dir = (
        STATE / "internal-delivery-evidence" / "confirmed" / data["sample_id"] / run_dir.name
    )
    evidence_index_path = evidence_dir / "evidence-index.json"
    require_trusted_regular_file(evidence_index_path, "formal export evidence index")
    require_no_link_components(
        evidence_index_path, STATE, "formal export evidence index"
    )
    evidence_index = load_json(evidence_index_path)
    indexed_trajectory = _indexed_evidence_file(
        evidence_dir, evidence_index, "trajectory.jsonl"
    )
    indexed_export = _indexed_evidence_file(evidence_dir, evidence_index, "export.json")
    raw_trajectory = run_dir / "trajectory.jsonl"
    export_path = run_dir / "export.json"
    for path, label in (
        (workbook, "正式工作簿"),
        (delivered_trajectory, "正式 trajectory"),
        (internal_workbook, "内部工作簿"),
        (internal_trajectory, "内部 trajectory"),
        (raw_trajectory, "run 原始 trajectory"),
        (export_path, "export 记录"),
    ):
        if not path.is_file() or is_link_or_reparse(path):
            raise FactoryError(f"{label} 不存在或不是普通文件")
    trajectory_sha = sha256_file(raw_trajectory)
    if any(
        sha256_file(path) != trajectory_sha
        for path in (delivered_trajectory, internal_trajectory, indexed_trajectory)
    ):
        raise FactoryError("正式、内部与 run 原始 trajectory 不是逐字节同一文件")
    if sha256_file(workbook) != sha256_file(internal_workbook):
        raise FactoryError("正式工作簿与内部验收工作簿字节不一致")
    workbook_verification = verify_formal_workbook_row(
        workbook,
        sample_id=data["sample_id"],
        trajectory_name=trajectory_name,
    )
    if sha256_file(export_path) != sha256_file(indexed_export):
        raise FactoryError("run export 与内部交付 export 证据不一致")
    export_record = load_json(export_path)
    rebuild_setup = None
    if export_record.get("delivery_rebuild_setup") is not None:
        rebuild_setup = validate_delivery_rebuild_setup_archive(data, run_dir)
        if export_record.get("delivery_rebuild_setup") != rebuild_setup:
            raise FactoryError("正式 export 的 setup 重建档案绑定已漂移")
    file_manifest = promotion.get("file_manifest")
    if not isinstance(file_manifest, list) or not any(
        isinstance(item, dict)
        and item.get("name") == trajectory_name
        and item.get("sha256") == trajectory_sha
        for item in file_manifest
    ):
        raise FactoryError("正式晋升摘要没有绑定当前原始 trajectory")
    started_at = utc_now()
    return write_phase_artifact(
        run_dir / "formal-export-receipt.json",
        flow="pipeline",
        stage="export",
        status="completed",
        started_at=started_at,
        finished_at=utc_now(),
        sample_id=data["sample_id"],
        run_id=run_dir.name,
        manifest_sha256=manifest_fingerprint(data),
        export_sha256=sha256_file(export_path),
        evidence_index_sha256=sha256_file(evidence_index_path),
        publication_push_receipt_sha256=sha256_file(
            STATE / "publications" / data["sample_id"] / run_dir.name
            / "publication-push-receipt.json"
        ),
        publication_commit_sha=publication.get("commit_sha"),
        publication_tree_sha=publication.get("tree_sha"),
        delivery_rebuild_setup=rebuild_setup,
        formal_delivery={
            "output_dir": str(output_dir),
            "workbook": {
                "name": FORMAL_DELIVERY_WORKBOOK_NAME,
                "size": workbook.stat().st_size,
                "sha256": sha256_file(workbook),
            },
            "trajectory": {
                "name": trajectory_name,
                "size": delivered_trajectory.stat().st_size,
                "sha256": trajectory_sha,
            },
            "file_manifest": file_manifest,
            "workbook_verification": workbook_verification,
        },
    )


def export_sample(
    data: dict[str, Any],
    *,
    promote: bool = False,
    _promote_output_dir_for_test: Path | None = None,
) -> dict[str, Any]:
    if not promote:
        raise FactoryError(
            "正式 export 必须显式使用 --promote；仅刷新内部工作簿请调用 "
            "refresh_delivery_workbooks()"
        )
    export_started_at = utc_now()
    export_started = time.monotonic()
    require_valid(data)
    require_automated_source_policy(data)
    run_dir = latest_run(data["sample_id"])
    audit_submission_artifacts(data, run_dir)
    gate = hard_gate(data, run_dir=run_dir)
    decision = gate.get("decision")
    if decision != "accepted":
        raise FactoryError("只有脚本门禁和主控制器审查全部通过的 accepted 样本可以交付")
    publication = publication_push_receipt_valid(data, run_dir)
    state = sample_state(data)
    prepared = load_json(state / "prepared.json") if (state / "prepared.json").exists() else {}
    prepared_manifest = load_json(state / "manifest.json") if (state / "manifest.json").exists() else {}
    provenance = prepared.get("source_provenance") if isinstance(prepared.get("source_provenance"), dict) else {}
    source_attestation_errors = upstream_attestation_errors(data, prepared, state)
    if (
        prepared.get("production_eligible") is not True
        or (prepared.get("preparation_sha256") or preparation_fingerprint(prepared_manifest))
        != preparation_fingerprint(data)
        or provenance.get("schema_version") != 2
        or gate.get("checks", {}).get("production_source_attested") is not True
        or source_attestation_errors
    ):
        detail = "；".join(source_attestation_errors) if source_attestation_errors else "来源门禁状态不完整"
        raise FactoryError(f"来源证明不是当前 manifest 的已冻结生产证明，禁止导出：{detail}")
    run = load_json(run_dir / "run.json")
    verify = load_json(run_dir / "verify.json") if (run_dir / "verify.json").exists() else {}
    calibration = load_json(state / "calibration.json")
    patch = (state / "protected" / "gold.patch").read_text(encoding="utf-8")
    evidence_bucket = "confirmed"
    delivery_evidence_dir = (
        STATE / "internal-delivery-evidence" / evidence_bucket / data["sample_id"] / run_dir.name
    )
    rebuild_setup = archive_delivery_rebuild_setup(data, run_dir)
    record = {
        "visibility": "internal-audit-only",
        "sample_id": data["sample_id"],
        "bug_id": data["bug_id"],
        "task_type": data["task_type"],
        "bug_category": data["bug_category"],
        "repo_setup": {
            "source": data["source"],
            "runner": data["runner"],
            "setup": {
                "command": (
                    f"python factory.py workspace-prepare "
                    f"samples/{data['sample_id']}/manifest.json"
                ),
                "verify_cmds": data["reproduction"]["verify_cmds"],
                "unit_test_cmds": data["reproduction"]["unit_test_cmds"],
                "integration_test_cmds": data["reproduction"]["integration_test_cmds"],
                "regression_cmds": data["reproduction"]["regression_cmds"],
            },
        },
        "go_version": data["go_version"],
        "repro_determinism": calibration["repro_determinism"],
        "user_query": data["user_query"],
        "trajectory": {
            "prompt": run["prompt"],
            "session_rollout": load_json(run_dir / TASK_SESSION_BINDING_NAME),
            "stdout_events": parse_jsonl(run_dir / TASK_STDOUT_EVENTS_NAME),
            "final": (run_dir / "final.md").read_text(encoding="utf-8"),
        },
        "verify_cmds": data["reproduction"]["verify_cmds"],
        "source_provenance": provenance,
        "delivery_evidence_dir": str(delivery_evidence_dir),
        "gold_root_cause": data["gold_root_cause"],
        "gold_patch": patch,
        "success_criteria": data["success_criteria"],
        "verify_result": verify,
        "harness": {
            "name": "go-data-factory",
            "version": "0.1.0",
            "runner": data["runner"],
            "go_version": data["go_version"],
            "codex_cli": run["command"],
        },
        "generator_model": data.get("generator", {}).get("model") or "configured-default",
        "gate": gate,
        "delivery_status": decision,
        "output_bucket": "confirmed",
        **workflow_state_fields("accepted"),
        "controller_review": gate.get("controller_review", {}),
        "publication": {
            "remote": publication["remote"],
            "branch": publication["branch"],
            "ref": publication["ref"],
            "commit_sha": publication["commit_sha"],
            "tree_sha": publication["tree_sha"],
            "source_manifest_sha256": publication["source_manifest_sha256"],
            "push_receipt_sha256": sha256_file(
                STATE / "publications" / data["sample_id"] / run_dir.name
                / "publication-push-receipt.json"
            ),
        },
        "delivery_rebuild_setup": rebuild_setup,
    }
    filename = "export.json"
    write_json(run_dir / filename, record)
    evidence_parent = delivery_evidence_dir.parent
    evidence_parent.mkdir(parents=True, exist_ok=True)
    require_no_link_components(evidence_parent, STATE.parent, "内部证据目录")
    evidence_staging = Path(tempfile.mkdtemp(prefix=".evidence-", dir=evidence_parent))
    evidence_files: list[dict[str, Any]] = []
    try:
        for source_path in (
            run_dir / filename,
            run_dir / "agent-prompt.txt",
            run_dir / "prompt-hygiene.json",
            run_dir / "codex-command.json",
            run_dir / "trajectory.jsonl",
            run_dir / TASK_STDOUT_EVENTS_NAME,
            run_dir / TASK_SESSION_BINDING_NAME,
            run_dir / "codex.stderr.log",
            run_dir / "final.md",
            run_dir / "agent.patch",
            run_dir / "verify.json",
            run_dir / "model-metadata-gate.json",
            run_dir / "task-agent-launch.json",
            run_dir / "trajectory-audit.json",
            run_dir / "controller-review.json",
            run_dir / "controller-review-validation.json",
            run_dir / "submission-audit.json",
            run_dir / "gate.json",
            state / "calibration.json",
            state / "protected" / "source-import.json",
            state / "protected" / "upstream-attestation.json",
            state / "protected" / "test-provenance.json",
            state / "protected" / "gold.patch",
            STATE / "publications" / data["sample_id"] / run_dir.name / "publication-receipt.json",
            STATE / "publications" / data["sample_id"] / run_dir.name / "publication-push-intent.json",
            STATE / "publications" / data["sample_id"] / run_dir.name / "publication-push-receipt.json",
        ):
            if not source_path.is_file() or is_link_or_reparse(source_path):
                continue
            destination = evidence_staging / source_path.name
            shutil.copy2(source_path, destination)
            evidence_files.append({
                "name": destination.name,
                "size": destination.stat().st_size,
                "sha256": sha256_file(destination),
            })
        write_json(evidence_staging / "evidence-index.json", {
            "schema_version": 1,
            "visibility": "internal-audit-only",
            "sample_id": data["sample_id"],
            "run_id": run_dir.name,
            "created_at": utc_now(),
            "files": evidence_files,
        })
        expected_names = {item["name"] for item in evidence_files} | {"evidence-index.json"}
        actual_names = {
            path.relative_to(evidence_staging).as_posix()
            for path in evidence_staging.rglob("*")
            if path.is_file()
        }
        if actual_names != expected_names:
            raise FactoryError("内部证据 staging 文件集合与索引不一致")
        if delivery_evidence_dir.exists():
            safe_remove_tree(delivery_evidence_dir, evidence_parent)
        evidence_staging.replace(delivery_evidence_dir)
    except BaseException:
        if evidence_staging.exists():
            safe_remove_tree(evidence_staging, evidence_parent)
        raise
    workbooks = refresh_delivery_workbooks()
    promotion: dict[str, Any] | None = None
    if promote:
        promote_output_dir = (
            _promote_output_dir_for_test.resolve()
            if _promote_output_dir_for_test is not None
            else configured_formal_delivery_root()
        )
        promoted = refresh_delivery_workbooks(promote_output_dir=promote_output_dir)
        promotion = promoted.get("promotion")
        if not isinstance(promotion, dict):
            raise FactoryError("正式晋升完成后缺少独立核验结果")
        write_formal_export_receipt(
            data,
            run_dir,
            promotion,
            publication,
            _expected_output_dir_for_test=_promote_output_dir_for_test,
        )
    elif _promote_output_dir_for_test is not None:
        raise FactoryError("测试晋升目录只能与 promote=True 同时使用")
    result = {
        "sample_id": data["sample_id"],
        "output_bucket": "confirmed",
        **workflow_state_fields("accepted"),
        "export": str(run_dir / filename),
        "delivery_evidence": str(delivery_evidence_dir),
        "delivery_workbooks": workbooks,
    }
    if promotion is not None:
        result["promotion"] = promotion
        result["formal_export_receipt"] = str(run_dir / "formal-export-receipt.json")
        result["formal_export_receipt_sha256"] = sha256_file(
            run_dir / "formal-export-receipt.json"
        )
    cleanup_requirement = register_slot_cleanup_requirement(data, run_dir)
    result["slot_cleanup_required"] = {
        "slot_id": cleanup_requirement["slot_id"],
        "sample_id": cleanup_requirement["sample_id"],
        "run_id": cleanup_requirement["run_id"],
        "formal_export_receipt_sha256": cleanup_requirement[
            "formal_export_receipt_sha256"
        ],
    }
    transitioned = transition_active_workflow_state(
        data,
        run_dir,
        "accepted",
        stage="export",
        stage_started_at=export_started_at,
        stage_duration_seconds=time.monotonic() - export_started,
        stage_result=result,
    )
    if transitioned is not None:
        operation_path, operation = transitioned
        timing = create_timing_report(data, operation_path, operation)
        evidence = create_evidence_index(data, operation_path)
        result.update({
            "operation": str(operation_path),
            "timing_report": str(run_dir / "timing-report.json"),
            "evidence_index": str(run_dir / "evidence-index.json"),
            "evidence_complete": evidence.get("complete") is True,
        })
        write_json(operation_path.parent / "pipeline-result.json", result)
    return result


def formal_export_receipt_valid(data: dict[str, Any], run_dir: Path) -> dict[str, Any]:
    receipt_path = run_dir / "formal-export-receipt.json"
    if not phase_artifact_valid(receipt_path, "pipeline", "export", status="completed"):
        raise FactoryError("cleanup 前缺少完整 formal export promotion 签收")
    receipt = load_json(receipt_path)
    if (
        receipt.get("sample_id") != data.get("sample_id")
        or receipt.get("run_id") != run_dir.name
        or receipt.get("manifest_sha256") != manifest_fingerprint(data)
    ):
        raise FactoryError("formal export receipt 与当前 manifest/run 不一致")
    export_path = run_dir / "export.json"
    require_trusted_regular_file(export_path, "formal export 绑定的 export.json")
    require_no_link_components(export_path, run_dir, "formal export 绑定的 export.json")
    export_record = load_json(export_path)
    recorded_rebuild_setup = receipt.get("delivery_rebuild_setup")
    exported_rebuild_setup = export_record.get("delivery_rebuild_setup")
    if exported_rebuild_setup is not None:
        current_rebuild_setup = validate_delivery_rebuild_setup_archive(data, run_dir)
        if (
            recorded_rebuild_setup != current_rebuild_setup
            or exported_rebuild_setup != current_rebuild_setup
        ):
            raise FactoryError("formal export receipt 的 setup 重建档案绑定已漂移")
    elif recorded_rebuild_setup is not None:
        raise FactoryError("formal export receipt 伪造了 export 未声明的 setup 档案")
    formal = receipt.get("formal_delivery")
    if not isinstance(formal, dict):
        raise FactoryError("formal export receipt 缺少交付绑定")
    output_dir = Path(str(formal.get("output_dir") or "")).resolve()
    if output_dir != configured_formal_delivery_root():
        raise FactoryError("formal export receipt 没有绑定固定 delivery_root")
    if not output_dir.is_dir() or is_link_or_reparse(output_dir):
        raise FactoryError("正式交付目录不存在或是链接/reparse point")
    require_no_link_components(output_dir, output_dir.parent, "正式交付目录")
    for entry in output_dir.iterdir():
        if (
            not entry.is_file()
            or is_link_or_reparse(entry)
            or (
                entry.name != FORMAL_DELIVERY_WORKBOOK_NAME
                and not entry.name.endswith(DELIVERY_TRAJECTORY_SUFFIX)
            )
        ):
            raise FactoryError(f"正式交付目录含非契约文件: {entry.name}")

    trajectory_name = delivery_trajectory_name(data, run_dir)
    workbook = output_dir / FORMAL_DELIVERY_WORKBOOK_NAME
    delivered_trajectory = output_dir / trajectory_name
    internal_dir = STATE / "internal-delivery-workbooks"
    internal_workbook = internal_dir / INTERNAL_DELIVERY_WORKBOOK_NAME
    internal_trajectory = internal_dir / trajectory_name
    raw_trajectory = run_dir / "trajectory.jsonl"
    evidence_dir = (
        STATE / "internal-delivery-evidence" / "confirmed" / data["sample_id"] / run_dir.name
    )
    evidence_index_path = evidence_dir / "evidence-index.json"
    evidence_index = load_json(evidence_index_path)
    indexed_trajectory = _indexed_evidence_file(
        evidence_dir, evidence_index, "trajectory.jsonl"
    )
    indexed_export = _indexed_evidence_file(evidence_dir, evidence_index, "export.json")
    required_files = (
        workbook,
        delivered_trajectory,
        internal_workbook,
        internal_trajectory,
        raw_trajectory,
        run_dir / "export.json",
    )
    if any(not path.is_file() or is_link_or_reparse(path) for path in required_files):
        raise FactoryError("formal export 签收所绑定的工作簿、轨迹或 export 证据缺失")
    trajectory_sha = sha256_file(raw_trajectory)
    recorded_trajectory = formal.get("trajectory")
    if (
        not isinstance(recorded_trajectory, dict)
        or recorded_trajectory.get("name") != trajectory_name
        or recorded_trajectory.get("sha256") != trajectory_sha
        or recorded_trajectory.get("size") != raw_trajectory.stat().st_size
        or any(
            sha256_file(path) != trajectory_sha
            for path in (delivered_trajectory, internal_trajectory, indexed_trajectory)
        )
    ):
        raise FactoryError("正式、内部与 run 原始 trajectory 的字节绑定已漂移")
    if (
        receipt.get("export_sha256") != sha256_file(export_path)
        or sha256_file(indexed_export) != sha256_file(export_path)
        or receipt.get("evidence_index_sha256") != sha256_file(evidence_index_path)
    ):
        raise FactoryError("formal export receipt 的 export/evidence-index 绑定已漂移")
    publication_receipt_path = (
        STATE / "publications" / data["sample_id"] / run_dir.name
        / "publication-push-receipt.json"
    )
    if (
        not publication_receipt_path.is_file()
        or is_link_or_reparse(publication_receipt_path)
        or receipt.get("publication_push_receipt_sha256")
        != sha256_file(publication_receipt_path)
    ):
        raise FactoryError("formal export receipt 的 publication push 签收绑定已漂移")
    if sha256_file(workbook) != sha256_file(internal_workbook):
        raise FactoryError("当前正式工作簿与内部验收工作簿不一致")
    workbook_verification = verify_formal_workbook_row(
        workbook,
        sample_id=data["sample_id"],
        trajectory_name=trajectory_name,
    )
    return {
        "receipt": str(receipt_path),
        "receipt_sha256": sha256_file(receipt_path),
        "output_dir": str(output_dir),
        "workbook": str(workbook),
        "workbook_sha256": sha256_file(workbook),
        "trajectory": str(delivered_trajectory),
        "trajectory_sha256": trajectory_sha,
        "workbook_verification": workbook_verification,
        "evidence_index": str(evidence_index_path),
        "evidence_index_sha256": sha256_file(evidence_index_path),
    }


def require_post_delivery_cleanup_preflight(
    data: dict[str, Any],
    run_dir: Path,
) -> dict[str, Any]:
    workflow_mode = "standalone-stage-receipts"
    workflow_binding: dict[str, Any] = {
        "operation": None,
        "operation_sha256": None,
        "pipeline_result": None,
        "pipeline_result_sha256": None,
    }
    active = active_operation_if_present(data)
    if active is not None:
        operation_path, operation = active
        if require_workflow_state(operation) != "accepted":
            raise FactoryError("cleanup 只允许在工作流终态 accepted 后执行")
        if operation.get("sample_id") != data["sample_id"]:
            raise FactoryError("accepted operation 没有绑定当前样本")
        if Path(str(operation.get("run_dir") or "")).resolve() != run_dir.resolve():
            raise FactoryError("accepted operation 没有绑定最新 run")
        if operation.get("manifest_sha256") != manifest_fingerprint(data):
            raise FactoryError("accepted operation 的 manifest 绑定已漂移")
        pipeline_result_path = operation_path.parent / "pipeline-result.json"
        require_trusted_regular_file(pipeline_result_path, "accepted pipeline-result")
        require_no_link_components(
            pipeline_result_path, operation_path.parent, "accepted pipeline-result"
        )
        pipeline_result = load_json(pipeline_result_path)
        if (
            require_workflow_state(pipeline_result) != "accepted"
            or pipeline_result.get("sample_id") != data["sample_id"]
        ):
            raise FactoryError("cleanup 前 pipeline-result 尚未闭合为 accepted")
        workflow_mode = "pipeline-operation"
        workflow_binding = {
            "operation": str(operation_path),
            "operation_sha256": sha256_file(operation_path),
            "pipeline_result": str(pipeline_result_path),
            "pipeline_result_sha256": sha256_file(pipeline_result_path),
        }

    gate_path = run_dir / "gate.json"
    gate = hard_gate(data, run_dir=run_dir)
    require_trusted_regular_file(gate_path, "cleanup gate 证据")
    require_no_link_components(gate_path, run_dir, "cleanup gate 证据")
    controller_gate = (
        gate.get("controller_review")
        if isinstance(gate.get("controller_review"), dict)
        else {}
    )
    if (
        gate.get("decision") != "accepted"
        or controller_gate.get("eligible_for_publication") is not True
    ):
        raise FactoryError("cleanup 前最终 gate 不是可发布的 accepted")
    publication = publication_push_receipt_valid(data, run_dir)
    if publication.get("remote_verified") is not True or publication.get("decision") != "published":
        raise FactoryError("cleanup 前远端 publication 未完成逐字节复验")
    formal = formal_export_receipt_valid(data, run_dir)
    export_path = run_dir / "export.json"
    require_trusted_regular_file(export_path, "cleanup export 证据")
    require_no_link_components(export_path, run_dir, "cleanup export 证据")
    export_record = load_json(export_path)
    if (
        require_workflow_state(export_record) != "accepted"
        or export_record.get("sample_id") != data["sample_id"]
        or export_record.get("delivery_status") != "accepted"
    ):
        raise FactoryError("cleanup 前 export.json 不是 accepted")

    slot_id = controller_slot_identity()
    lifecycle_path = slot_lifecycle_path(slot_id)
    if not lifecycle_path.is_file() or is_link_or_reparse(lifecycle_path):
        raise FactoryError("cleanup 前缺少当前 slot 的交付后清理登记")
    lifecycle = load_json(lifecycle_path)
    formal_receipt_path = run_dir / "formal-export-receipt.json"
    manifest_path = sample_state(data) / "manifest.json"
    if (
        not manifest_path.is_file()
        or is_link_or_reparse(manifest_path)
        or preparation_fingerprint(load_json(manifest_path))
        != preparation_fingerprint(data)
    ):
        raise FactoryError("cleanup 前受控 manifest 缺失或与当前样本不一致")
    recorded_manifest_path = Path(str(lifecycle.get("manifest") or "")).resolve(
        strict=False
    )
    recorded_formal_path = Path(
        str(lifecycle.get("formal_export_receipt") or "")
    ).resolve(strict=False)
    if (
        lifecycle.get("schema_version") != 1
        or lifecycle.get("slot_id") != slot_id
        or lifecycle.get("status") != "cleanup_required"
        or lifecycle.get("sample_id") != data["sample_id"]
        or lifecycle.get("run_id") != run_dir.name
        or recorded_manifest_path != manifest_path.resolve(strict=False)
        or lifecycle.get("manifest_sha256") != manifest_fingerprint(data)
        or recorded_formal_path != formal_receipt_path.resolve(strict=False)
        or lifecycle.get("formal_export_receipt_sha256")
        != sha256_file(formal_receipt_path)
        or lifecycle.get("formal_export_receipt_sha256")
        != formal.get("receipt_sha256")
    ):
        raise FactoryError("cleanup 前当前 slot 的样本、run 或正式交付绑定已漂移")

    return {
        "workflow_mode": workflow_mode,
        **workflow_binding,
        "gate": str(gate_path),
        "gate_sha256": sha256_file(gate_path),
        "publication_push_receipt": str(
            STATE / "publications" / data["sample_id"] / run_dir.name
            / "publication-push-receipt.json"
        ),
        "publication_push_receipt_sha256": sha256_file(
            STATE / "publications" / data["sample_id"] / run_dir.name
            / "publication-push-receipt.json"
        ),
        "publication_commit_sha": publication.get("commit_sha"),
        "publication_tree_sha": publication.get("tree_sha"),
        "formal_export": formal,
        "export": str(export_path),
        "export_sha256": sha256_file(export_path),
        "slot_cleanup_requirement": str(lifecycle_path),
        "slot_cleanup_requirement_sha256": sha256_file(lifecycle_path),
    }


def _path_lexists(path: Path) -> bool:
    return os.path.lexists(str(path))


def cleanup_tree_snapshot(path: Path, parent: Path, label: str) -> dict[str, Any]:
    path = path.absolute()
    parent = parent.absolute()
    if not inside(path, parent) or path.resolve(strict=False) == parent.resolve(strict=False):
        raise FactoryError(f"{label} cleanup target 越出或等于受控根目录")
    require_no_link_components(path, parent, label)
    if not _path_lexists(path):
        return {
            "exists": False,
            "file_count": 0,
            "directory_count": 0,
            "symlink_count": 0,
            "bytes": 0,
            "tree_sha256": None,
        }
    if is_link_or_reparse(path):
        raise FactoryError(f"{label} cleanup target 是链接或 reparse point")
    try:
        root_info = path.lstat()
    except OSError as exc:
        raise FactoryError(f"{label} cleanup target 无法 lstat") from exc
    if not stat.S_ISDIR(root_info.st_mode):
        raise FactoryError(f"{label} cleanup target 不是目录")
    digest = hashlib.sha256()
    file_count = 0
    directory_count = 0
    symlink_count = 0
    byte_count = 0
    stack: list[tuple[Path, str]] = [(path, "")]
    while stack:
        current, relative_parent = stack.pop()
        try:
            entries = sorted(os.scandir(current), key=lambda item: item.name)
        except OSError as exc:
            raise FactoryError(f"{label} cleanup target 无法遍历: {current}") from exc
        directories: list[tuple[Path, str]] = []
        for entry in entries:
            child = Path(entry.path)
            relative = f"{relative_parent}/{entry.name}".lstrip("/").replace("\\", "/")
            if entry.is_symlink():
                try:
                    target = os.readlink(child)
                    info = entry.stat(follow_symlinks=False)
                except OSError as exc:
                    raise FactoryError(
                        f"{label} cleanup target 链接无法 lstat/readlink: {relative}"
                    ) from exc
                symlink_count += 1
                digest.update(
                    f"L\0{relative}\0{info.st_size}\0{target}\0".encode("utf-8")
                )
                continue
            if is_link_or_reparse(child):
                raise FactoryError(
                    f"{label} cleanup target 内含非符号链接 reparse point: {relative}"
                )
            try:
                info = entry.stat(follow_symlinks=False)
            except OSError as exc:
                raise FactoryError(f"{label} cleanup target 条目无法 lstat: {relative}") from exc
            if stat.S_ISDIR(info.st_mode):
                directory_count += 1
                digest.update(f"D\0{relative}\0".encode("utf-8"))
                directories.append((child, relative))
            elif stat.S_ISREG(info.st_mode):
                file_count += 1
                byte_count += int(info.st_size)
                content_sha = sha256_file(child)
                digest.update(
                    f"F\0{relative}\0{info.st_size}\0{content_sha}\0".encode("utf-8")
                )
            else:
                raise FactoryError(f"{label} cleanup target 内含非常规条目: {relative}")
        stack.extend(reversed(directories))
    return {
        "exists": True,
        "file_count": file_count,
        "directory_count": directory_count,
        "symlink_count": symlink_count,
        "bytes": byte_count,
        "tree_sha256": digest.hexdigest(),
    }


def _manifest_source_repo_path(data: dict[str, Any]) -> Path:
    source = data.get("source") if isinstance(data.get("source"), dict) else {}
    raw = source.get("repo")
    if not isinstance(raw, str) or not raw.strip():
        raise FactoryError("cleanup manifest 缺少 source.repo")
    path = Path(raw).expanduser()
    return (path if path.is_absolute() else ROOT / path).resolve(strict=False)


def _manifest_paths_referencing_repository(repository: Path, sample_id: str) -> list[str]:
    repository = repository.expanduser().resolve(strict=False)
    references: list[str] = []
    # Prepared state is always authoritative for samples that have entered the
    # pipeline.  Definitions come from exactly one location: the explicitly
    # configured deployment root, or the checkout-local fallback in developer
    # mode.  Scanning both lets ignored/stale checkout material poison a
    # deployed runtime and does not match the exporter's single-root contract.
    roots: list[tuple[Path, bool]] = [(STATE / "samples", False)]
    configured_root = os.environ.get("GO_FACTORY_SAMPLE_DEFINITIONS_ROOT")
    if configured_root is not None:
        if not configured_root.strip():
            raise FactoryError("GO_FACTORY_SAMPLE_DEFINITIONS_ROOT 不能为空")
        external = Path(configured_root).expanduser()
        if not external.is_absolute():
            raise FactoryError("GO_FACTORY_SAMPLE_DEFINITIONS_ROOT 必须是绝对路径")
        roots.append((external, True))
    else:
        roots.append((ROOT / "samples", False))
    seen: set[Path] = set()
    for root, required in roots:
        root = root.expanduser().absolute()
        if not _path_lexists(root):
            if required:
                raise FactoryError(f"样本定义根目录不存在: {root}")
            continue
        if not root.is_dir() or is_link_or_reparse(root):
            raise FactoryError(f"样本定义根目录不存在、不是目录或是链接/reparse point: {root}")
        require_no_link_components(root, Path(root.anchor), "样本定义根目录")
        resolved_root = root.resolve(strict=True)
        if resolved_root in seen:
            continue
        seen.add(resolved_root)
        try:
            entries = sorted(root.iterdir(), key=lambda item: item.name)
        except OSError as exc:
            raise FactoryError(f"样本定义根目录无法遍历: {root}") from exc
        for sample_directory in entries:
            if (
                not _path_lexists(sample_directory)
                or not sample_directory.is_dir()
                or is_link_or_reparse(sample_directory)
            ):
                raise FactoryError(
                    f"样本定义根目录含非普通样本目录: {sample_directory}"
                )
            if sample_directory.name == sample_id:
                continue
            manifest_path = sample_directory / "manifest.json"
            if (
                not _path_lexists(manifest_path)
                or not manifest_path.is_file()
                or is_link_or_reparse(manifest_path)
            ):
                raise FactoryError(f"样本定义缺少可信普通 manifest: {manifest_path}")
            require_no_link_components(manifest_path, root, "样本 manifest")
            resolved_manifest = manifest_path.resolve(strict=True)
            if resolved_manifest in seen:
                raise FactoryError(f"样本 manifest 身份重复: {manifest_path}")
            seen.add(resolved_manifest)
            candidate = load_json(manifest_path)
            if candidate.get("sample_id") == sample_id:
                continue
            source = candidate.get("source") if isinstance(candidate.get("source"), dict) else {}
            raw = source.get("repo")
            if not isinstance(raw, str) or not raw.strip():
                raise FactoryError(f"样本 manifest 缺少 source.repo: {manifest_path}")
            path = Path(raw).expanduser()
            path = (path if path.is_absolute() else ROOT / path).resolve(strict=False)
            if cross_host_path_identity(path) == cross_host_path_identity(repository):
                references.append(str(manifest_path))
    return sorted(references)


def source_working_repository_cleanup_target(
    data: dict[str, Any],
    *,
    require_repository: bool,
) -> tuple[Path, Path, dict[str, Any]]:
    repository = _manifest_source_repo_path(data)
    source_root = SOURCE_ROOT.resolve(strict=False)
    if repository == source_root or not inside(repository, source_root):
        raise FactoryError("source.repo 不是 source_root 内的独立任务导入仓库，拒绝删除")
    require_no_link_components(repository, source_root, "独立任务导入仓库")
    if require_repository and (not repository.is_dir() or is_link_or_reparse(repository)):
        raise FactoryError("独立任务导入仓库不存在或是链接/reparse point")
    state = sample_state(data)
    protected_evidence_path = state / "protected" / "source-import.json"
    prepared_path = state / "prepared.json"
    require_trusted_regular_file(protected_evidence_path, "冻结 source-import 证据")
    require_trusted_regular_file(prepared_path, "冻结 prepared 证据")
    require_no_link_components(protected_evidence_path, state, "冻结 source-import 证据")
    require_no_link_components(prepared_path, state, "冻结 prepared 证据")
    protected_evidence = load_json(protected_evidence_path)
    prepared = load_json(prepared_path)
    source = data["source"]
    upstream = protected_evidence.get("upstream")
    local = protected_evidence.get("local_repository")
    provenance = prepared.get("source_provenance")
    if not isinstance(upstream, dict) or not isinstance(local, dict) or not isinstance(provenance, dict):
        raise FactoryError("独立任务导入仓库缺少冻结来源绑定")
    protected_sha = sha256_file(protected_evidence_path)
    local_value = local.get("path")
    local_path_matches = (
        cross_host_path_identity(local_value) == cross_host_path_identity(repository)
    )
    if not local_path_matches and isinstance(local_value, str):
        try:
            local_path_matches = repository.exists() and os.path.samefile(
                Path(local_value).expanduser(), repository
            )
        except OSError:
            local_path_matches = False
        if not local_path_matches:
            local_path_matches = ntpath.normcase(ntpath.normpath(local_value)) == ntpath.normcase(
                ntpath.normpath(str(source.get("repo") or ""))
            )
    if (
        protected_evidence.get("schema_version") != 2
        or protected_evidence.get("import_method") != "git-fetch"
        or protected_evidence.get("production_eligible") is not True
        or not local_path_matches
        or upstream.get("repository") != source.get("upstream_repo")
        or upstream.get("base_commit") != source.get("base_commit")
        or upstream.get("fix_commit") != source.get("fix_commit")
        or upstream.get("fix_parent") != source.get("base_commit")
        or local.get("base_commit") != source.get("base_commit")
        or local.get("fix_commit") != source.get("fix_commit")
        or provenance.get("source_import_evidence_sha256") != protected_sha
        or source.get("source_import_evidence_sha256") != protected_sha
    ):
        raise FactoryError("source.repo 与冻结 source-import/prepared 证据绑定不完整")
    references = _manifest_paths_referencing_repository(repository, data["sample_id"])
    if references:
        raise FactoryError(
            "source.repo 仍被其他样本 manifest 引用，拒绝删除: " + ", ".join(references[:10])
        )
    return repository, source_root, {
        "protected_source_import": str(protected_evidence_path),
        "protected_source_import_sha256": protected_sha,
        "upstream_repo": source.get("upstream_repo"),
        "base_commit": source.get("base_commit"),
        "fix_commit": source.get("fix_commit"),
    }


def _cleanup_target_specs(
    data: dict[str, Any],
    run_dir: Path,
    *,
    require_source_repository: bool,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    sample_id = validated_id(data["sample_id"], "sample_id")
    targets: dict[str, dict[str, Any]] = {}

    def add(category: str, path: Path, parent: Path) -> None:
        absolute = path.absolute()
        parent_absolute = parent.absolute()
        key = os.path.normcase(str(absolute))
        existing = targets.get(key)
        if existing is not None:
            if existing["parent"] != str(parent_absolute):
                raise FactoryError("cleanup target 的受控根目录存在冲突")
            existing["categories"] = sorted(set(existing["categories"] + [category]))
            return
        targets[key] = {
            "path": str(absolute),
            "parent": str(parent_absolute),
            "categories": [category],
        }

    state = sample_state(data)
    for name in ("baseline", "oracle", "calibration-scratch"):
        add(f"sample-{name}", state / name, STATE / "samples")

    run_parent = RUNS / sample_id
    require_no_link_components(run_parent, RUNS, "样本 run 目录")
    run_directories: list[Path] = []
    if run_parent.is_dir():
        for child in sorted(run_parent.iterdir(), key=lambda item: item.name):
            if not child.is_dir() or is_link_or_reparse(child):
                raise FactoryError(f"样本 run 根含非普通 run 目录: {child.name}")
            validated_id(child.name, "run_id")
            run_directories.append(child)
            for name in (
                "workspace",
                "tool-cache",
                "candidate",
                "controller-diff-worktree",
                "verify-scratch",
            ):
                add(f"run-{name}", child / name, child)

    workspace_root = configured_task_workspace_root()
    if workspace_root is not None:
        capsule_parent = workspace_root / sample_id
        if capsule_parent.is_dir():
            known_runs = {child.name for child in run_directories}
            unknown = [
                child.name
                for child in capsule_parent.iterdir()
                if child.name not in known_runs
                or not child.is_dir()
                or is_link_or_reparse(child)
            ]
            if unknown:
                raise FactoryError(
                    "Task capsule 样本目录含未绑定 run: " + ", ".join(sorted(unknown)[:20])
                )
        add("task-capsules-all-runs", capsule_parent, workspace_root)
    else:
        for child in run_directories:
            run_path = child / "run.json"
            if not run_path.is_file():
                continue
            run_record = load_json(run_path)
            recorded_workspace = cross_host_path_identity(run_record.get("workspace"))
            fallback_workspace = cross_host_path_identity(child / "workspace")
            if recorded_workspace is not None and recorded_workspace != fallback_workspace:
                raise FactoryError(
                    "当前宿主无法解析该 run 的外置 Task capsule；必须在创建 capsule 的 WSL/Linux slot 中执行 cleanup"
                )

    add("slot-temp", TEMP_ROOT / sample_id, TEMP_ROOT)

    publication_parent = STATE / "publications" / sample_id
    if publication_parent.is_dir():
        require_no_link_components(publication_parent, STATE, "样本 publication 目录")
        for child in sorted(publication_parent.iterdir(), key=lambda item: item.name):
            if not child.is_dir() or is_link_or_reparse(child):
                raise FactoryError(f"样本 publication 根含非普通 run 目录: {child.name}")
            validated_id(child.name, "publication_run_id")
            add("publication-source", child / "source", child)

    source_repository, source_parent, source_binding = source_working_repository_cleanup_target(
        data,
        require_repository=require_source_repository,
    )
    add("task-imported-repository", source_repository, source_parent)

    ordered = sorted(targets.values(), key=lambda item: (item["path"].count(os.sep), item["path"]))
    for index, left in enumerate(ordered):
        left_path = Path(left["path"])
        for right in ordered[index + 1:]:
            right_path = Path(right["path"])
            if inside(right_path, left_path) or inside(left_path, right_path):
                raise FactoryError("cleanup targets 存在祖先/后代重叠，拒绝删除")
    return ordered, source_binding


def cleanup_receipt_path(data: dict[str, Any], run_dir: Path) -> Path:
    return (
        STATE / "cleanup-receipts" / validated_id(data["sample_id"], "sample_id")
        / validated_id(run_dir.name, "run_id") / "cleanup-receipt.json"
    )


def _cleanup_preserved_evidence(data: dict[str, Any], run_dir: Path) -> list[dict[str, Any]]:
    active = active_operation_if_present(data)
    workflow_candidates = (
        [active[0], active[0].parent / "pipeline-result.json"]
        if active is not None
        else []
    )
    candidates = [
        *workflow_candidates,
        run_dir / "trajectory.jsonl",
        run_dir / TASK_STDOUT_EVENTS_NAME,
        run_dir / TASK_SESSION_BINDING_NAME,
        run_dir / "agent.patch",
        run_dir / "verify.json",
        run_dir / "trajectory-audit.json",
        run_dir / "controller-review.json",
        run_dir / "controller-review-validation.json",
        run_dir / "submission-audit.json",
        run_dir / "gate.json",
        run_dir / "export.json",
        run_dir / "formal-export-receipt.json",
        sample_state(data) / "calibration.json",
        sample_state(data) / "protected" / "source-import.json",
        sample_state(data) / "protected" / "upstream-attestation.json",
        sample_state(data) / "protected" / "test-provenance.json",
        sample_state(data) / "protected" / "gold.patch",
        STATE / "publications" / data["sample_id"] / run_dir.name / "publication-receipt.json",
        STATE / "publications" / data["sample_id"] / run_dir.name / "publication-push-intent.json",
        STATE / "publications" / data["sample_id"] / run_dir.name / "publication-push-receipt.json",
        STATE / "internal-delivery-evidence" / "confirmed" / data["sample_id"]
        / run_dir.name / "evidence-index.json",
    ]
    export_path = run_dir / "export.json"
    if export_path.is_file() and not is_link_or_reparse(export_path):
        exported_rebuild_setup = load_json(export_path).get("delivery_rebuild_setup")
        if exported_rebuild_setup is not None:
            current_rebuild_setup = validate_delivery_rebuild_setup_archive(
                data, run_dir
            )
            if exported_rebuild_setup != current_rebuild_setup:
                raise FactoryError("cleanup 前 setup 重建档案与 export 绑定已漂移")
            archive_root = delivery_rebuild_setup_root(data, run_dir)
            candidates.extend([
                archive_root / "setup.sh",
                archive_root / "setup-receipt.json",
            ])
    prepared_path = sample_state(data) / "prepared.json"
    if _path_lexists(prepared_path):
        require_trusted_regular_file(prepared_path, "cleanup prepared 证据")
        prepared = load_json(prepared_path)
        migration_value = prepared.get("manifest_migration")
        migration_sha = prepared.get("manifest_migration_sha256")
        if (migration_value is None) != (migration_sha is None):
            raise FactoryError("prepared manifest migration 路径与 SHA 必须同时存在")
        if migration_value is not None:
            if (
                migration_value != "protected/manifest-migration.json"
                or not isinstance(migration_sha, str)
                or re.fullmatch(r"[0-9a-f]{64}", migration_sha) is None
            ):
                raise FactoryError("prepared manifest migration 绑定格式无效")
            migration_path = sample_state(data) / migration_value
            require_trusted_regular_file(migration_path, "manifest migration receipt")
            require_no_link_components(
                migration_path, sample_state(data), "manifest migration receipt"
            )
            if (
                migration_path.parent != sample_state(data) / "protected"
                or sha256_file(migration_path) != migration_sha
            ):
                raise FactoryError("manifest migration receipt 路径或 SHA 已漂移")
            candidates.append(migration_path)
    records: list[dict[str, Any]] = []
    for path in candidates:
        if path.is_file() and not is_link_or_reparse(path):
            records.append({
                "path": str(path.absolute()),
                "size": path.stat().st_size,
                "sha256": sha256_file(path),
            })
    required_names = {
        "trajectory.jsonl",
        TASK_STDOUT_EVENTS_NAME,
        TASK_SESSION_BINDING_NAME,
        "verify.json",
        "trajectory-audit.json",
        "controller-review.json",
        "controller-review-validation.json",
        "gate.json",
        "export.json",
        "formal-export-receipt.json",
        "publication-receipt.json",
        "publication-push-intent.json",
        "publication-push-receipt.json",
        "evidence-index.json",
    }
    if any(Path(path).name == "setup-receipt.json" for path in candidates):
        required_names.update({"setup.sh", "setup-receipt.json"})
    present_names = {Path(item["path"]).name for item in records}
    missing = sorted(required_names - present_names)
    if missing:
        raise FactoryError("cleanup 前缺少必须保留的紧凑证据: " + ", ".join(missing))
    return records


def _validate_preserved_evidence(records: Any) -> None:
    if not isinstance(records, list) or not records:
        raise FactoryError("cleanup receipt 缺少 preserved_evidence")
    for item in records:
        if not isinstance(item, dict) or not isinstance(item.get("path"), str):
            raise FactoryError("cleanup preserved_evidence 记录无效")
        path = Path(item["path"])
        if (
            not path.is_file()
            or is_link_or_reparse(path)
            or path.stat().st_size != item.get("size")
            or sha256_file(path) != item.get("sha256")
        ):
            raise FactoryError(f"cleanup 后必须保留的紧凑证据已漂移: {path}")


def _validate_cleanup_snapshot(snapshot: Any, label: str) -> None:
    keys = {
        "exists", "file_count", "directory_count", "symlink_count", "bytes",
        "tree_sha256",
    }
    if not isinstance(snapshot, dict) or set(snapshot) != keys:
        raise FactoryError(f"{label} cleanup snapshot 字段集合无效")
    if snapshot.get("exists") is False:
        expected_missing = {
            "exists": False,
            "file_count": 0,
            "directory_count": 0,
            "symlink_count": 0,
            "bytes": 0,
            "tree_sha256": None,
        }
        if snapshot != expected_missing:
            raise FactoryError(f"{label} cleanup 缺失快照语义无效")
        return
    if snapshot.get("exists") is not True:
        raise FactoryError(f"{label} cleanup snapshot 的 exists 无效")
    for field in ("file_count", "directory_count", "symlink_count", "bytes"):
        value = snapshot.get(field)
        if type(value) is not int or value < 0:
            raise FactoryError(f"{label} cleanup snapshot 的 {field} 无效")
    if re.fullmatch(r"[0-9a-f]{64}", str(snapshot.get("tree_sha256") or "")) is None:
        raise FactoryError(f"{label} cleanup snapshot 缺少真实 tree SHA-256")


def _validate_completed_cleanup_preflight(
    data: dict[str, Any],
    run_dir: Path,
    receipt_path: Path,
    preflight: Any,
) -> None:
    expected_keys = {
        "workflow_mode", "operation", "operation_sha256", "pipeline_result",
        "pipeline_result_sha256", "gate", "gate_sha256",
        "publication_push_receipt", "publication_push_receipt_sha256",
        "publication_commit_sha", "publication_tree_sha", "formal_export",
        "export", "export_sha256", "slot_cleanup_requirement",
        "slot_cleanup_requirement_sha256",
    }
    if not isinstance(preflight, dict) or set(preflight) != expected_keys:
        raise FactoryError("completed cleanup receipt 的 preflight 字段集合无效")

    gate_path = run_dir / "gate.json"
    export_path = run_dir / "export.json"
    publication_path = (
        STATE / "publications" / data["sample_id"] / run_dir.name
        / "publication-push-receipt.json"
    )
    for path, parent, label, recorded_path, recorded_sha in (
        (
            gate_path, run_dir, "cleanup gate", preflight.get("gate"),
            preflight.get("gate_sha256"),
        ),
        (
            export_path, run_dir, "cleanup export", preflight.get("export"),
            preflight.get("export_sha256"),
        ),
        (
            publication_path,
            STATE,
            "cleanup publication push receipt",
            preflight.get("publication_push_receipt"),
            preflight.get("publication_push_receipt_sha256"),
        ),
    ):
        require_trusted_regular_file(path, label)
        require_no_link_components(path, parent, label)
        if (
            recorded_path != str(path)
            or recorded_sha != sha256_file(path)
        ):
            raise FactoryError(f"completed cleanup preflight 的 {label} 绑定已漂移")
    publication = load_json(publication_path)
    if (
        preflight.get("publication_commit_sha") != publication.get("commit_sha")
        or preflight.get("publication_tree_sha") != publication.get("tree_sha")
    ):
        raise FactoryError("completed cleanup preflight 的 publication 身份已漂移")

    formal = formal_export_receipt_valid(data, run_dir)
    recorded_formal = preflight.get("formal_export")
    immutable_formal_fields = (
        "receipt", "receipt_sha256", "output_dir", "trajectory", "trajectory_sha256",
        "evidence_index", "evidence_index_sha256",
    )
    if (
        not isinstance(recorded_formal, dict)
        or any(recorded_formal.get(key) != formal.get(key) for key in immutable_formal_fields)
        or recorded_formal.get("workbook") != formal.get("workbook")
        or re.fullmatch(
            r"[0-9a-f]{64}", str(recorded_formal.get("workbook_sha256") or "")
        ) is None
    ):
        raise FactoryError("completed cleanup preflight 的 formal export 绑定已漂移")

    active = active_operation_if_present(data)
    mode = preflight.get("workflow_mode")
    if mode == "standalone-stage-receipts":
        if active is not None or any(
            preflight.get(key) is not None
            for key in (
                "operation", "operation_sha256", "pipeline_result",
                "pipeline_result_sha256",
            )
        ):
            raise FactoryError("standalone cleanup preflight 伪造了 operation 绑定")
    elif mode == "pipeline-operation":
        if active is None:
            raise FactoryError("pipeline cleanup preflight 缺少 active operation")
        operation_path, _operation = active
        pipeline_path = operation_path.parent / "pipeline-result.json"
        require_trusted_regular_file(pipeline_path, "cleanup pipeline-result")
        require_no_link_components(
            pipeline_path, operation_path.parent, "cleanup pipeline-result"
        )
        if (
            preflight.get("operation") != str(operation_path)
            or preflight.get("operation_sha256") != sha256_file(operation_path)
            or preflight.get("pipeline_result") != str(pipeline_path)
            or preflight.get("pipeline_result_sha256") != sha256_file(pipeline_path)
        ):
            raise FactoryError("pipeline cleanup preflight 的 operation 证据已漂移")
    else:
        raise FactoryError("completed cleanup preflight 的 workflow_mode 无效")

    lifecycle_path = slot_lifecycle_path(controller_slot_identity())
    require_trusted_regular_file(lifecycle_path, "slot lifecycle")
    require_no_link_components(lifecycle_path, STATE, "slot lifecycle")
    lifecycle = load_json(lifecycle_path)
    manifest_path = sample_state(data) / "manifest.json"
    formal_receipt_path = run_dir / "formal-export-receipt.json"
    require_trusted_regular_file(manifest_path, "cleanup manifest")
    require_trusted_regular_file(formal_receipt_path, "formal export receipt")
    if (
        preflight.get("slot_cleanup_requirement") != str(lifecycle_path)
        or lifecycle.get("schema_version") != 1
        or lifecycle.get("slot_id") != controller_slot_identity()
        or lifecycle.get("sample_id") != data["sample_id"]
        or lifecycle.get("run_id") != run_dir.name
        or Path(str(lifecycle.get("manifest") or "")).resolve(strict=False)
        != manifest_path.resolve(strict=False)
        or lifecycle.get("manifest_sha256") != manifest_fingerprint(data)
        or Path(str(lifecycle.get("formal_export_receipt") or "")).resolve(strict=False)
        != formal_receipt_path.resolve(strict=False)
        or lifecycle.get("formal_export_receipt_sha256") != sha256_file(formal_receipt_path)
    ):
        raise FactoryError("completed cleanup receipt 的 slot lifecycle 身份已漂移")
    status = lifecycle.get("status")
    requirement_sha = preflight.get("slot_cleanup_requirement_sha256")
    if status == "cleanup_required":
        if requirement_sha != sha256_file(lifecycle_path):
            raise FactoryError("cleanup_required lifecycle 与 preflight 不一致")
    elif status == "clean":
        if (
            lifecycle.get("cleanup_requirement_sha256") != requirement_sha
            or Path(str(lifecycle.get("cleanup_receipt") or "")).resolve(strict=False)
            != receipt_path.resolve(strict=False)
            or lifecycle.get("cleanup_receipt_sha256") != sha256_file(receipt_path)
        ):
            raise FactoryError("clean lifecycle 没有逐字节绑定 completed cleanup receipt")
    else:
        raise FactoryError("completed cleanup receipt 的 slot lifecycle 状态无效")


def validate_completed_cleanup_receipt(
    data: dict[str, Any],
    run_dir: Path,
    receipt: dict[str, Any],
) -> dict[str, Any]:
    receipt_path = cleanup_receipt_path(data, run_dir)
    require_trusted_regular_file(receipt_path, "completed cleanup receipt")
    require_no_link_components(receipt_path, STATE, "completed cleanup receipt")
    if load_json(receipt_path) != receipt:
        raise FactoryError("completed cleanup receipt 参数与受控文件字节不一致")
    if (
        receipt.get("schema_version") != 1
        or receipt.get("flow") != "maintenance"
        or receipt.get("stage") != "post-delivery-cleanup"
        or receipt.get("owner") != stage_owner("maintenance", "post-delivery-cleanup")
        or receipt.get("status") != "completed"
        or receipt.get("sample_id") != data["sample_id"]
        or receipt.get("run_id") != run_dir.name
        or receipt.get("manifest_sha256") != manifest_fingerprint(data)
    ):
        raise FactoryError("cleanup receipt 身份、状态或 manifest 绑定无效")
    _validate_preserved_evidence(receipt.get("preserved_evidence"))
    _validate_completed_cleanup_preflight(
        data, run_dir, receipt_path, receipt.get("preflight")
    )
    expected_specs, expected_source_binding = _cleanup_target_specs(
        data, run_dir, require_source_repository=False
    )
    targets = receipt.get("targets")
    if not isinstance(targets, list) or len(targets) != len(expected_specs):
        raise FactoryError("cleanup receipt 缺少 targets")
    for item, expected in zip(targets, expected_specs, strict=True):
        if not isinstance(item, dict) or set(item) != {
            "path", "parent", "categories", "before", "after"
        }:
            raise FactoryError("cleanup receipt target 不是对象")
        identity = {
            "path": item.get("path"),
            "parent": item.get("parent"),
            "categories": item.get("categories"),
        }
        if identity != expected:
            raise FactoryError("cleanup receipt target 集合或受控父目录发生漂移")
        _validate_cleanup_snapshot(item.get("before"), str(item.get("path")))
        if (
            "task-imported-repository" in item["categories"]
            and item["before"].get("exists") is not True
        ):
            raise FactoryError("cleanup receipt 声称源仓库在清理前不存在")
        path = Path(item["path"])
        if _path_lexists(path) or item.get("after") != {"exists": False}:
            raise FactoryError(f"cleanup receipt 声称删除但路径仍存在: {path}")
    if receipt.get("source_binding") != expected_source_binding:
        raise FactoryError("cleanup receipt 的 source_binding 已漂移")
    if (
        receipt.get("shared_docker_image_removed") is not False
        or type(receipt.get("bytes_reclaimed")) is not int
        or receipt.get("bytes_reclaimed")
        != sum(item["before"]["bytes"] for item in targets)
        or type(receipt.get("files_removed")) is not int
        or receipt.get("files_removed")
        != sum(item["before"]["file_count"] for item in targets)
        or not isinstance(receipt.get("started_at"), str)
        or not receipt.get("started_at")
        or not isinstance(receipt.get("finished_at"), str)
        or not receipt.get("finished_at")
        or receipt.get("updated_at") != receipt.get("finished_at")
    ):
        raise FactoryError("cleanup receipt 的删除统计或完成时间语义无效")
    return receipt


def post_delivery_cleanup(data: dict[str, Any]) -> dict[str, Any]:
    require_valid(data)
    sample_id = validated_id(data["sample_id"], "sample_id")
    run_dir = latest_run(sample_id)
    receipt_path = cleanup_receipt_path(data, run_dir)
    owner = f"cleanup-{hashlib.sha256(f'{sample_id}/{run_dir.name}'.encode()).hexdigest()[:20]}"
    lease = acquire_serial_resource_lease(
        f"cleanup-{hashlib.sha256(sample_id.encode()).hexdigest()[:20]}",
        owner,
        lease_seconds=3600,
        wait_seconds=60,
    )
    try:
        existing = load_json(receipt_path) if receipt_path.is_file() else None
        if existing is not None and existing.get("status") == "completed":
            return validate_completed_cleanup_receipt(data, run_dir, existing)

        if existing is None:
            require_automated_source_policy(data)
            preflight = require_post_delivery_cleanup_preflight(data, run_dir)
            target_specs, source_binding = _cleanup_target_specs(
                data, run_dir, require_source_repository=True
            )
            targets: list[dict[str, Any]] = []
            # Every target is validated and fingerprinted before the first deletion.
            for item in target_specs:
                before = cleanup_tree_snapshot(
                    Path(item["path"]), Path(item["parent"]), "/".join(item["categories"])
                )
                targets.append({**item, "before": before, "after": None})
            preserved = _cleanup_preserved_evidence(data, run_dir)
            started_at = utc_now()
            receipt = {
                "schema_version": 1,
                "flow": "maintenance",
                "stage": "post-delivery-cleanup",
                "owner": stage_owner("maintenance", "post-delivery-cleanup"),
                "status": "prepared",
                "started_at": started_at,
                "updated_at": started_at,
                "sample_id": sample_id,
                "run_id": run_dir.name,
                "manifest_sha256": manifest_fingerprint(data),
                "preflight": preflight,
                "source_binding": source_binding,
                "preserved_evidence": preserved,
                "targets": targets,
                "shared_docker_image_removed": False,
            }
            write_json(receipt_path, receipt)
        else:
            receipt = existing
            if (
                receipt.get("status") not in {"prepared", "deleting"}
                or receipt.get("sample_id") != sample_id
                or receipt.get("run_id") != run_dir.name
                or receipt.get("manifest_sha256") != manifest_fingerprint(data)
            ):
                raise FactoryError("存在不可恢复的 cleanup receipt 状态或身份漂移")
            formal_export_receipt_valid(data, run_dir)
            _validate_preserved_evidence(receipt.get("preserved_evidence"))
            recalculated, source_binding = _cleanup_target_specs(
                data, run_dir, require_source_repository=False
            )
            recorded_identity = [
                (item.get("path"), item.get("parent"), item.get("categories"))
                for item in receipt.get("targets", []) if isinstance(item, dict)
            ]
            recalculated_identity = [
                (item.get("path"), item.get("parent"), item.get("categories"))
                for item in recalculated
            ]
            if recorded_identity != recalculated_identity or receipt.get("source_binding") != source_binding:
                raise FactoryError("cleanup receipt 的删除目标或来源绑定发生漂移")

        receipt["status"] = "deleting"
        receipt["updated_at"] = utc_now()
        write_json(receipt_path, receipt)
        targets = receipt["targets"]
        for item in sorted(
            targets,
            key=lambda value: (str(value["path"]).count(os.sep), str(value["path"])),
            reverse=True,
        ):
            path = Path(item["path"])
            parent = Path(item["parent"])
            if _path_lexists(path):
                current = cleanup_tree_snapshot(
                    path, parent, "/".join(item["categories"])
                )
                if current != item["before"]:
                    raise FactoryError(f"cleanup target 在删除前发生漂移: {path}")
                safe_remove_tree(path, parent)
            if _path_lexists(path):
                raise FactoryError(f"cleanup target 删除后仍存在: {path}")
            item["after"] = {"exists": False}
            receipt["updated_at"] = utc_now()
            write_json(receipt_path, receipt)
        _validate_preserved_evidence(receipt.get("preserved_evidence"))
        formal_export_receipt_valid(data, run_dir)
        receipt["status"] = "completed"
        receipt["finished_at"] = utc_now()
        receipt["updated_at"] = receipt["finished_at"]
        receipt["bytes_reclaimed"] = sum(
            int(item.get("before", {}).get("bytes") or 0) for item in targets
        )
        receipt["files_removed"] = sum(
            int(item.get("before", {}).get("file_count") or 0) for item in targets
        )
        write_json(receipt_path, receipt)
        return validate_completed_cleanup_receipt(data, run_dir, receipt)
    finally:
        release_resource_lease(lease)


def exhausted_repository_mirror_cleanup(
    data: dict[str, Any],
    mirror: Path,
    *,
    catalog_database: Path | None = None,
) -> dict[str, Any]:
    from repository_catalog import CatalogError, RepositoryCatalog, stable_digest

    require_valid(data)
    run_dir = latest_run(data["sample_id"])
    cleanup = load_json(cleanup_receipt_path(data, run_dir))
    validate_completed_cleanup_receipt(data, run_dir, cleanup)
    source = data["source"]
    canonical = canonical_github_repo_url(source.get("upstream_repo"))
    if canonical is None:
        raise FactoryError("mirror cleanup 只接受规范 GitHub 仓库")
    owner_name, repository_name = urlsplit(canonical).path.strip("/").split("/")
    mirror = mirror.expanduser().resolve(strict=False)
    state_catalog_root = (STATE / "source-catalog").resolve(strict=False)
    source_root = SOURCE_ROOT.resolve(strict=False)
    source_catalog_root = (SOURCE_ROOT / "source-catalog").resolve(strict=False)
    approved_locations = {
        (state_catalog_root / f"{owner_name}-{repository_name}.git").resolve(strict=False):
            state_catalog_root,
        (source_root / f"{owner_name}-{repository_name}.git").resolve(strict=False):
            source_root,
        (source_catalog_root / f"{owner_name}-{repository_name}.git").resolve(strict=False):
            source_catalog_root,
        (
            source_root / "github.com" / owner_name / f"{repository_name}.git"
        ).resolve(strict=False): source_root,
    }
    matching_parent = approved_locations.get(mirror)
    if matching_parent is None:
        raise FactoryError(
            "mirror 路径必须精确匹配批准的 owner-repository.git 或 "
            "github.com/owner/repository.git 布局"
        )
    require_no_link_components(mirror, matching_parent, "共享 bare mirror")
    database = (
        catalog_database.expanduser().resolve(strict=False)
        if catalog_database is not None
        else Path(os.environ.get("GO_FACTORY_DATABASE_PATH") or (STATE / "control.sqlite3")).resolve(strict=False)
    )
    if database.parent != STATE.resolve() or not database.is_file() or is_link_or_reparse(database):
        raise FactoryError("mirror cleanup 的 repository catalog 必须是 STATE 下的普通数据库")
    try:
        catalog = RepositoryCatalog(database)
        repository = catalog.repository(canonical)
        candidates = catalog.candidates(canonical)
    except CatalogError as exc:
        raise FactoryError(f"mirror cleanup 无法读取 repository catalog: {exc}") from exc
    if (
        repository.get("status") != "exhausted"
        or repository.get("campaign_id") != source.get("repository_campaign_id")
        or repository.get("scan_complete") is not True
        or any(item.get("status") not in {"accepted", "rejected", "ineligible"} for item in candidates)
    ):
        raise FactoryError("repository campaign 尚未 terminal exhausted，禁止删除共享 mirror")
    references = _manifest_paths_referencing_repository(mirror, data["sample_id"])
    if references:
        raise FactoryError("共享 mirror 仍被其他样本 source.repo 引用，禁止删除")
    receipt_path = cleanup_receipt_path(data, run_dir).parent / "mirror-cleanup-receipt.json"
    if receipt_path.is_file():
        receipt = load_json(receipt_path)
        if receipt.get("status") == "completed" and not _path_lexists(mirror):
            return receipt
        raise FactoryError("存在未闭合或漂移的 mirror cleanup receipt")
    if not mirror.is_dir() or is_link_or_reparse(mirror):
        raise FactoryError("共享 mirror 不存在或不是普通目录")
    origin = run_process(
        ["git", "-C", str(mirror), "remote", "get-url", "origin"],
        timeout=60,
        env=git_readonly_environment(),
    )
    if origin["returncode"] != 0 or canonical_github_repo_url(origin["stdout"].strip()) != canonical:
        raise FactoryError("共享 mirror 的 origin 与 repository catalog 不一致")
    scan_head = repository.get("scan_head_sha")
    head = run_process(
        ["git", "-C", str(mirror), "rev-parse", "--verify", f"{scan_head}^{{commit}}"],
        timeout=60,
        env=git_readonly_environment(),
    )
    if head["returncode"] != 0 or head["stdout"].strip() != scan_head:
        raise FactoryError("共享 mirror 不含 catalog 冻结的 scan head")
    before = cleanup_tree_snapshot(mirror, matching_parent, "terminal exhausted mirror")
    started_at = utc_now()
    receipt = {
        "schema_version": 1,
        "flow": "maintenance",
        "stage": "exhausted-mirror-cleanup",
        "owner": stage_owner("maintenance", "exhausted-mirror-cleanup"),
        "status": "deleting",
        "started_at": started_at,
        "updated_at": started_at,
        "sample_id": data["sample_id"],
        "run_id": run_dir.name,
        "repository": canonical,
        "campaign_id": repository.get("campaign_id"),
        "catalog_database": str(database),
        "catalog_repository_sha256": stable_digest(repository),
        "catalog_inventory_sha256": stable_digest(candidates),
        "target": {
            "path": str(mirror),
            "parent": str(matching_parent),
            "before": before,
            "after": None,
        },
    }
    write_json(receipt_path, receipt)
    safe_remove_tree(mirror, matching_parent)
    if _path_lexists(mirror):
        raise FactoryError("共享 mirror 删除后仍存在")
    receipt["target"]["after"] = {"exists": False}
    receipt["status"] = "completed"
    receipt["finished_at"] = utc_now()
    receipt["updated_at"] = receipt["finished_at"]
    write_json(receipt_path, receipt)
    return receipt


def enqueue_manifests(paths: list[Path]) -> dict[str, Any]:
    connection = queue_connection()
    added: list[str] = []
    skipped: list[str] = []
    try:
        for raw_path in paths:
            path = raw_path.resolve()
            data = load_json(path)
            require_valid(data)
            repository_attestation = require_automated_source_policy(data)
            sample_id = validated_id(data["sample_id"], "sample_id")
            bug_id = validated_id(data["bug_id"], "bug_id")
            existing = connection.execute("SELECT sample_id FROM jobs WHERE sample_id = ?", (sample_id,)).fetchone()
            if existing:
                skipped.append(sample_id)
                continue
            pair_rows = connection.execute("SELECT task_type FROM jobs WHERE bug_id = ?", (bug_id,)).fetchall()
            pair_types = {row["task_type"] for row in pair_rows}
            if data["task_type"] in pair_types:
                raise FactoryError(f"bug_id={bug_id} 已有同类型任务，拒绝重复")
            if len(pair_rows) >= 2:
                raise FactoryError(f"bug_id={bug_id} 已有两个题面，拒绝第三个")
            if not (
                isinstance(repository_attestation, dict)
                and repository_attestation.get("verified") is True
            ):
                connection.execute(
                    "INSERT INTO jobs(sample_id, bug_id, task_type, manifest_path, status, updated_at) "
                    "VALUES (?, ?, ?, ?, 'pending', ?)",
                    (sample_id, bug_id, data["task_type"], str(path), utc_now()),
                )
            else:
                connection.execute(
                    """
                    INSERT INTO jobs(
                        sample_id, bug_id, task_type, manifest_path, status, updated_at,
                        repository_repo_key, repository_campaign_id,
                        repository_enqueued_owner, repository_enqueued_fencing_token,
                        repository_enqueued_token_sha256
                    ) VALUES (?, ?, ?, ?, 'pending', ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        sample_id, bug_id, data["task_type"], str(path), utc_now(),
                        repository_attestation["repo_key"],
                        repository_attestation["campaign_id"],
                        repository_attestation["owner"],
                        repository_attestation["fencing_token"],
                        repository_attestation["lease_token_sha256"],
                    ),
                )
            added.append(sample_id)
        connection.commit()
    finally:
        connection.close()
    return {"added": added, "skipped_existing": skipped}


def queue_status() -> dict[str, Any]:
    connection = queue_connection()
    try:
        statuses = {row["status"]: row["count"] for row in connection.execute("SELECT status, COUNT(*) AS count FROM jobs GROUP BY status")}
        task_types = {row["task_type"]: row["count"] for row in connection.execute("SELECT task_type, COUNT(*) AS count FROM jobs GROUP BY task_type")}
        total = sum(statuses.values())
        paired = connection.execute("SELECT COUNT(*) AS count FROM (SELECT bug_id FROM jobs GROUP BY bug_id HAVING COUNT(*) = 2)").fetchone()["count"]
        unique_bugs = connection.execute("SELECT COUNT(DISTINCT bug_id) AS count FROM jobs").fetchone()["count"]
        recent = []
        for row in connection.execute(
            "SELECT sample_id, status, attempts, updated_at, last_error, last_result, "
            "repository_repo_key, repository_campaign_id, repository_enqueued_owner, "
            "repository_enqueued_fencing_token, repository_claim_owner, "
            "repository_claim_fencing_token "
            "FROM jobs ORDER BY updated_at DESC LIMIT 20"
        ):
            item = dict(row)
            stored = item.pop("last_result", None)
            try:
                parsed = json.loads(stored) if stored else {}
            except json.JSONDecodeError:
                parsed = {}
            item["awaiting_controller_review"] = parsed.get("awaiting_controller_review") is True
            item["workflow_state"] = parsed.get("workflow_state") or item.get("status")
            launch = connection.execute(
                """
                SELECT run_id, status FROM task_agent_launches
                WHERE sample_id = ? ORDER BY committed_at DESC, run_id DESC LIMIT 1
                """,
                (item["sample_id"],),
            ).fetchone()
            item["task_agent_launch"] = dict(launch) if launch is not None else None
            recent.append(item)
        return {
            "total_samples": total,
            "statuses": statuses,
            "task_types": task_types,
            "bugfix_ratio": round(task_types.get("bugfix", 0) / total, 4) if total else 0,
            "paired_bug_ratio": round(paired / unique_bugs, 4) if unique_bugs else 0,
            "recent": recent,
        }
    finally:
        connection.close()


def requeue(sample_id: str) -> dict[str, Any]:
    sample_id = validated_id(sample_id, "sample_id")
    connection = queue_connection()
    try:
        launch = connection.execute(
            """
            SELECT run_id, status FROM task_agent_launches
            WHERE sample_id = ? ORDER BY committed_at DESC, run_id DESC LIMIT 1
            """,
            (sample_id,),
        ).fetchone()
        if launch is not None:
            raise FactoryError(
                "该样本已经消费唯一 Task Agent 调用权，禁止 requeue："
                f"run_id={launch['run_id']} status={launch['status']}"
            )
        cursor = connection.execute(
            "UPDATE jobs SET status='pending', updated_at=?, last_error=NULL WHERE sample_id=? AND status IN ('failed','rejected')",
            (utc_now(), sample_id),
        )
        connection.commit()
        if cursor.rowcount != 1:
            raise FactoryError("只允许重新排队尚未启动 Task Agent 的 failed 或 rejected 样本")
        return {"sample_id": sample_id, "status": "pending"}
    finally:
        connection.close()


def worker_lease_policy() -> dict[str, int]:
    configured = load_defaults().get("concurrency")
    policy = configured if isinstance(configured, dict) else {}
    try:
        lease_seconds = int(
            os.environ.get("GO_FACTORY_JOB_LEASE_SECONDS")
            or policy.get("job_lease_seconds", 180)
        )
        heartbeat_seconds = int(
            os.environ.get("GO_FACTORY_JOB_HEARTBEAT_SECONDS")
            or policy.get("job_heartbeat_seconds", 30)
        )
    except (TypeError, ValueError) as exc:
        raise FactoryError("job lease/heartbeat 必须是整数") from exc
    if not 30 <= lease_seconds <= 86400 or not 1 <= heartbeat_seconds < lease_seconds / 2:
        raise FactoryError("job lease/heartbeat 超出安全范围")
    return {"lease_seconds": lease_seconds, "heartbeat_seconds": heartbeat_seconds}


def claim_next_job(
    connection: sqlite3.Connection,
    *,
    worker_id: str | None = None,
    lease_seconds: int | None = None,
    repository_owner: str | None = None,
) -> sqlite3.Row | None:
    # The slot may not claim another queued sample while its previous accepted
    # sample still owns disposable code/build state.  This check happens before
    # BEGIN IMMEDIATE so cleanup never holds the queue write transaction open.
    ensure_slot_clean_before_next_sample()
    policy = worker_lease_policy()
    duration = lease_seconds or policy["lease_seconds"]
    owner = worker_id or f"worker-{os.getpid()}-{threading.get_ident()}"
    owner = validated_id(owner, "worker_id")
    now_epoch = time.time()
    connection.execute("BEGIN IMMEDIATE")
    connection.execute(
        """
        UPDATE jobs
        SET status='recovery_required', resume_required=1, worker_id=NULL,
            lease_token=NULL, lease_expires_at=NULL, heartbeat_at=NULL, updated_at=?
        WHERE status='running' AND lease_expires_at IS NOT NULL AND lease_expires_at<=?
        """,
        (utc_now(), now_epoch),
    )
    rows = connection.execute(
        """
        SELECT * FROM jobs
        WHERE status IN ('pending', 'recovery_required')
        ORDER BY CASE status WHEN 'recovery_required' THEN 0 ELSE 1 END, updated_at, sample_id
        """
    ).fetchall()
    slot_owner = repository_owner or os.environ.get("GO_FACTORY_INSTANCE_ID")
    row: sqlite3.Row | None = None
    repository_attestation: dict[str, Any] | None = None
    for candidate_row in rows:
        bound_campaign = candidate_row["repository_campaign_id"]
        if bound_campaign is None:
            row = candidate_row
            break
        if not isinstance(slot_owner, str) or not SAFE_ID.fullmatch(slot_owner):
            continue
        try:
            candidate_data = load_json(Path(candidate_row["manifest_path"]))
            candidate_attestation = verify_repository_campaign_lease(
                candidate_data, expected_owner=slot_owner
            )
        except FactoryError:
            if candidate_row["repository_enqueued_owner"] == slot_owner:
                connection.rollback()
                raise
            continue
        if candidate_attestation is None:
            connection.rollback()
            raise FactoryError("生产 queue job 缺少 repository campaign 门禁")
        if (
            candidate_attestation["repo_key"] != candidate_row["repository_repo_key"]
            or candidate_attestation["campaign_id"] != bound_campaign
        ):
            connection.rollback()
            raise FactoryError("queue job 的 repository campaign 绑定已漂移")
        row = candidate_row
        repository_attestation = candidate_attestation
        break
    if row is None:
        connection.commit()
        return None
    lease_token = secrets.token_hex(24)
    fencing_token = int(row["fencing_token"] or 0) + 1
    resume_required = 1 if row["status"] == "recovery_required" else int(row["resume_required"] or 0)
    cursor = connection.execute(
        """
        UPDATE jobs
        SET status='running', attempts=attempts+1, updated_at=?, worker_id=?,
            lease_token=?, lease_expires_at=?, fencing_token=?, heartbeat_at=?,
            resume_required=?, repository_claim_owner=?,
            repository_claim_fencing_token=?, repository_claim_token_sha256=?
        WHERE sample_id=? AND status=?
        """,
        (
            utc_now(), owner, lease_token, now_epoch + duration, fencing_token,
            now_epoch, resume_required,
            repository_attestation.get("owner") if repository_attestation else None,
            repository_attestation.get("fencing_token") if repository_attestation else None,
            repository_attestation.get("lease_token_sha256") if repository_attestation else None,
            row["sample_id"], row["status"],
        ),
    )
    if cursor.rowcount != 1:
        connection.rollback()
        raise FactoryError("job claim 在事务内失去所有权")
    connection.commit()
    return connection.execute("SELECT * FROM jobs WHERE sample_id=?", (row["sample_id"],)).fetchone()


def heartbeat_job_lease(
    sample_id: str,
    lease_token: str,
    fencing_token: int,
    *,
    lease_seconds: int,
) -> bool:
    connection = queue_connection()
    try:
        now_epoch = time.time()
        cursor = connection.execute(
            """
            UPDATE jobs SET heartbeat_at=?, lease_expires_at=?, updated_at=?
            WHERE sample_id=? AND status='running' AND lease_token=? AND fencing_token=?
            """,
            (
                now_epoch, now_epoch + lease_seconds, utc_now(), sample_id,
                lease_token, fencing_token,
            ),
        )
        connection.commit()
        return cursor.rowcount == 1
    finally:
        connection.close()


def finish_claimed_job(
    connection: sqlite3.Connection,
    job: sqlite3.Row,
    status: str,
    *,
    result: dict[str, Any] | None = None,
    error: str | None = None,
) -> None:
    cursor = connection.execute(
        """
        UPDATE jobs
        SET status=?, updated_at=?, last_result=?, last_error=?, worker_id=NULL,
            lease_token=NULL, lease_expires_at=NULL, heartbeat_at=NULL,
            resume_required=0
        WHERE sample_id=? AND status='running' AND lease_token=? AND fencing_token=?
        """,
        (
            status, utc_now(),
            json.dumps(result, ensure_ascii=False) if result is not None else None,
            error,
            job["sample_id"], job["lease_token"], job["fencing_token"],
        ),
    )
    if cursor.rowcount != 1:
        connection.rollback()
        raise FactoryError("job 完成时 lease/fencing 所有权已丢失")
    connection.commit()


def run_worker(limit: int, allow_host_exec: bool, dry_run_agents: bool, live: bool = False) -> dict[str, Any]:
    connection = queue_connection()
    processed: list[dict[str, Any]] = []
    lease_policy = worker_lease_policy()
    worker_id = validated_id(
        f"{os.environ.get('GO_FACTORY_INSTANCE_ID') or 'local'}-{os.getpid()}",
        "worker_id",
    )
    repository_owner = os.environ.get("GO_FACTORY_INSTANCE_ID")
    try:
        for _ in range(limit):
            job = claim_next_job(
                connection,
                worker_id=worker_id,
                lease_seconds=lease_policy["lease_seconds"],
                repository_owner=repository_owner,
            )
            if job is None:
                break
            sample_id = job["sample_id"]
            try:
                data = load_json(Path(job["manifest_path"]))
            except Exception as exc:
                finish_claimed_job(connection, job, "failed", error=str(exc))
                processed.append({
                    "sample_id": sample_id,
                    "status": "failed",
                    "error": str(exc),
                })
                continue
            stop_heartbeat = threading.Event()
            lease_lost = threading.Event()

            def heartbeat_loop() -> None:
                while not stop_heartbeat.wait(lease_policy["heartbeat_seconds"]):
                    if not heartbeat_job_lease(
                        sample_id,
                        str(job["lease_token"]),
                        int(job["fencing_token"]),
                        lease_seconds=lease_policy["lease_seconds"],
                    ):
                        lease_lost.set()
                        return
                    if job["repository_campaign_id"] is not None:
                        try:
                            heartbeat_repository_campaign_lease(
                                data,
                                expected_owner=str(repository_owner),
                            )
                        except FactoryError:
                            lease_lost.set()
                            return

            heartbeat = threading.Thread(
                target=heartbeat_loop,
                name=f"job-heartbeat-{sample_id}",
                daemon=True,
            )
            heartbeat.start()
            try:
                result = full_pipeline(
                    data,
                    force=job["attempts"] > 1 and not bool(job["resume_required"]),
                    allow_host_exec=allow_host_exec,
                    dry_run_agents=dry_run_agents,
                    live=live,
                    resume=bool(job["resume_required"]),
                )
                if lease_lost.is_set():
                    raise FactoryError("job heartbeat 证明所有权已丢失，禁止写入终态")
                status = require_workflow_state(result)
                finish_claimed_job(connection, job, status, result=result)
                processed.append({"sample_id": sample_id, "status": status})
            except Exception as exc:
                finish_claimed_job(connection, job, "failed", error=str(exc))
                processed.append({"sample_id": sample_id, "status": "failed", "error": str(exc)})
            finally:
                stop_heartbeat.set()
                heartbeat.join(timeout=max(1, lease_policy["heartbeat_seconds"]))
    finally:
        connection.close()
    return {"processed": processed, "queue": queue_status()}


def doctor() -> dict[str, Any]:
    checks: dict[str, Any] = {
        "timestamp": utc_now(),
        "platform": platform.platform(),
        "python": sys.version.split()[0],
        "executables": {},
    }
    for name in ("git", "codex", "docker", "go", "bwrap"):
        checks["executables"][name] = shutil.which(name)
    probes = {
        "git": ["git", "--version"],
        "codex": ["codex", "--version"],
        "codex_login": ["codex", "login", "status"],
        "docker": ["docker", "version", "--format", "{{json .}}"],
        "go": ["go", "version"],
        "bwrap": ["bwrap", "--version"],
    }
    checks["probes"] = {}
    for name, args in probes.items():
        if shutil.which(args[0]):
            result = run_process(args, cwd=ROOT, timeout=20)
            checks["probes"][name] = {k: result[k] for k in ("returncode", "stdout", "stderr", "timed_out")}
        else:
            checks["probes"][name] = {"returncode": 127, "stdout": "", "stderr": "missing", "timed_out": False}
    checks["ready_for_docker_verification"] = checks["probes"]["docker"]["returncode"] == 0
    checks["ready_for_host_verification"] = checks["probes"]["go"]["returncode"] == 0
    checks["running_in_wsl2"] = running_in_wsl2()
    relay_env_name = str((load_defaults().get("relay_provider") or {}).get("env_key") or "SUPER_RELAY_KEY")
    checks["relay_credential_present"] = bool(os.environ.get(relay_env_name))
    codex_logged_in = checks["probes"]["codex_login"]["returncode"] == 0
    checks["agent_auth_mode"] = "relay" if checks["relay_credential_present"] else (
        "codex_login" if codex_logged_in else "unavailable"
    )
    checks["ready_for_agent"] = bool(
        checks["probes"]["codex"]["returncode"] == 0
        and (checks["relay_credential_present"] or codex_logged_in)
    )
    checks["ready_for_isolated_task_agent"] = bool(
        checks["running_in_wsl2"]
        and checks["probes"]["bwrap"]["returncode"] == 0
        and checks["probes"]["codex"]["returncode"] == 0
        and checks["relay_credential_present"]
    )
    defaults = load_defaults()
    configured_go = str(
        os.environ.get("GO_FACTORY_AGENT_GO_ROOT")
        or defaults.get("agent_go_root")
        or ""
    ).strip()
    portable: dict[str, Any] = {"configured": bool(configured_go)}
    if configured_go:
        go_root = resolve_configured_path(configured_go)
        executable = go_root / "bin" / ("go.exe" if os.name == "nt" else "go")
        portable.update({"go_root": str(go_root), "executable": str(executable), "exists": executable.is_file()})
        if executable.is_file():
            actual_sha256 = sha256_file(executable)
            expected_sha256 = str(
                os.environ.get("GO_FACTORY_AGENT_GO_SHA256")
                or defaults.get("agent_go_executable_sha256")
                or ""
            ).lower()
            env = os.environ.copy()
            env.update({"GOROOT": str(go_root), "GOTOOLCHAIN": "local"})
            env["PATH"] = str(go_root / "bin") + os.pathsep + env.get("PATH", "")
            probe = run_process([str(executable), "version"], cwd=ROOT, timeout=20, env=env)
            portable.update({
                "expected_sha256": expected_sha256 or None,
                "actual_sha256": actual_sha256,
                "integrity_ok": not expected_sha256 or actual_sha256 == expected_sha256,
                "probe": {k: probe[k] for k in ("returncode", "stdout", "stderr", "timed_out")},
            })
    checks["portable_agent_go"] = portable
    checks["ready_for_portable_agent_go"] = bool(
        portable.get("exists") and portable.get("integrity_ok") and portable.get("probe", {}).get("returncode") == 0
    )
    return checks


def validate_pipeline_input(data: dict[str, Any]) -> dict[str, Any]:
    """脚本阶段：执行 manifest、中文与来源硬门禁。"""
    manifest_errors = validate_manifest(data)
    if manifest_errors:
        raise FactoryError("流水线输入未通过 manifest 脚本门禁:\n- " + "\n- ".join(manifest_errors))
    repository_lease = require_automated_source_policy(data)
    return {
        "valid": True,
        "errors": [],
        "manifest_errors": [],
        "source_policy_errors": [],
        "repository_lease": repository_lease,
    }


def plan(data: dict[str, Any]) -> dict[str, Any]:
    manifest_errors = validate_manifest(data)
    source_errors = automated_source_policy_errors(data)
    errors = manifest_errors + source_errors
    return {
        "sample_id": data.get("sample_id"),
        "valid": not errors,
        "errors": errors,
        "manifest_errors": manifest_errors,
        "source_policy_errors": source_errors,
        "stage_contract": str(STAGE_CONTRACT_PATH),
        "stages": [
            {"stage": item["stage"], "owner": item["owner"], "responsibility": item["responsibility"]}
            for item in load_stage_contract()["flows"]["pipeline"]
        ],
        "task_sandbox": "factory_task permission profile (bugfix workspace-write)"
        if data.get("task_type") == "bugfix"
        else "factory_task permission profile (diagnosis read-only)",
        "task_agent_policy": {
            "max_model_invocations_per_run": 1,
            "max_user_prompts_per_session": 1,
            "allow_session_retry": False,
            "fresh_run_after_rejected_gate": "controller_explicit_only",
            "failure_mode": "complete_gate_then_controller_may_create_fresh_run",
        },
        "controller_boundary": "主控制器负责出题、逐证据语义 QC 和最终建议；CLI 只负责唯一 Task 轨迹",
        "failure_strategy": (
            "任何 Task Agent 技术或质量失败都保留证据并完成拒收；禁止补提示、续聊或会话内重试。"
            "仅上一 run 完整 gate=rejected 后，主控制器可从冻结 D 基线显式创建全新 run"
        ),
        "automatic_stop_conditions": [
            "唯一 Task Agent 调用失败、超时或结果状态不确定",
            "轨迹机械审计任一 fatal 检查失败",
            "主控制器审查缺项、证据错绑、最终回复漏审或结论为 reject",
            "20 次复现、单元、集成、回归、隔离或哈希门禁失败",
        ],
    }


POLICY_REAUDIT_CORE_ARTIFACTS = (
    "trajectory.jsonl",
    TASK_STDOUT_EVENTS_NAME,
    "session-rollout-binding.json",
    "final.md",
    "agent.patch",
    "run.json",
    "verify.json",
    "task-agent-launch.json",
)
POLICY_REAUDIT_DERIVED_ARTIFACTS = (
    "trajectory-audit.json",
    "controller-review.json",
    "controller-review-validation.json",
    "submission-audit.json",
    "gate.json",
    "timing-report.json",
)
POLICY_REAUDIT_REQUIRED_DERIVED_ARTIFACTS = frozenset(
    POLICY_REAUDIT_DERIVED_ARTIFACTS[:-1]
)


def policy_reaudit_file_binding(path: Path) -> dict[str, Any]:
    if not path.is_file() or is_link_or_reparse(path):
        raise FactoryError(f"政策重审证据缺失或不是常规文件: {path}")
    return {
        "path": str(path),
        "size": path.stat().st_size,
        "sha256": sha256_file(path),
    }


def prior_trajectory_audit_policy_identity(audit: dict[str, Any]) -> dict[str, Any]:
    """Resolve an old audit to a known policy without guessing arbitrary legacy data."""
    version = audit.get("policy_version")
    policy_sha256 = audit.get("policy_sha256")
    if version is not None or policy_sha256 is not None:
        if not isinstance(version, int) or version not in TRAJECTORY_AUDIT_POLICY_SHA256_BY_VERSION:
            raise FactoryError("旧 trajectory audit 声明了未知政策版本")
        expected = TRAJECTORY_AUDIT_POLICY_SHA256_BY_VERSION[version]
        if policy_sha256 != expected:
            raise FactoryError("旧 trajectory audit 的政策版本与政策摘要不一致")
        return {
            "version": version,
            "sha256": expected,
            "identity_mode": "explicit",
        }

    anomalies = audit.get("anomalies")
    legacy_fatal_codes = {
        str(item.get("code"))
        for item in anomalies
        if isinstance(item, dict) and item.get("severity") == "fatal"
    } if isinstance(anomalies, list) else set()
    legacy_signature = {
        "wrapped_test_command", "masked_test_failure", "missing_postchange_verification",
    }
    if not (
        audit.get("schema_version") == 1
        and audit.get("flow") == "pipeline"
        and audit.get("stage") == "trajectory-audit"
        and audit.get("status") == "completed"
        and audit.get("hard_pass") is False
        and bool(legacy_fatal_codes & legacy_signature)
    ):
        raise FactoryError(
            "无政策标识的旧 trajectory audit 不符合可证明的 v1 wrapped-test 拒收形态"
        )
    return {
        "version": 1,
        "sha256": LEGACY_TRAJECTORY_AUDIT_POLICY_V1_SHA256,
        "identity_mode": "legacy_v1_signature",
        "fatal_signature_codes": sorted(legacy_fatal_codes & legacy_signature),
    }


def prepare_policy_trajectory_reaudit(data: dict[str, Any]) -> dict[str, Any]:
    """Re-audit one rejected raw trajectory after a declared mechanical policy change.

    This transition never prepares, resumes, or executes a Task Agent.  It preserves
    the terminal rejection verbatim, reuses the same immutable run, and invalidates
    only artifacts derived from the old trajectory policy.
    """
    require_valid(data)
    sample_id = validated_id(data.get("sample_id"), "sample_id")
    lock_path = acquire_task_sample_lock(sample_id)
    try:
        run_dir = latest_run(sample_id)
        expected_parent = RUNS / sample_id
        if run_dir.parent.resolve() != expected_parent.resolve() or is_link_or_reparse(run_dir):
            raise FactoryError("政策重审只允许最新受控 run")
        require_no_link_components(run_dir, RUNS.parent, "policy re-audit run")

        # Reuse the normal completed-run validation so this entry point cannot
        # manufacture or repair any missing Task Agent phase evidence.
        adopted = resumable_external_run(data)
        if adopted is None or adopted[0].resolve() != run_dir.resolve():
            raise FactoryError("政策重审无法验证同一已完成 Task Agent run")

        old_operation_path, old_operation = active_operation(data)
        old_result_path = old_operation_path.parent / "pipeline-result.json"
        if (
            require_workflow_state(old_operation) != "rejected"
            or not old_result_path.is_file()
            or is_link_or_reparse(old_result_path)
        ):
            raise FactoryError("政策重审要求 active operation 与 pipeline-result 均为 terminal rejected")
        old_result = load_json(old_result_path)
        if require_workflow_state(old_result) != "rejected":
            raise FactoryError("政策重审要求旧 pipeline-result 为 terminal rejected")
        if (
            old_operation.get("finished_at") in {None, ""}
            or old_result.get("pipeline_complete") is not True
            or Path(str(old_operation.get("run_dir") or "")).resolve() != run_dir.resolve()
            or Path(str(old_result.get("operation") or "")).resolve() != old_operation_path.resolve()
        ):
            raise FactoryError("旧拒收 operation/result 没有完整绑定最新 run")

        old_gate_path = run_dir / "gate.json"
        old_audit_path = run_dir / "trajectory-audit.json"
        if any(
            not (run_dir / name).is_file()
            for name in POLICY_REAUDIT_REQUIRED_DERIVED_ARTIFACTS
        ):
            raise FactoryError("旧拒收 run 缺少完整审计、主控审查、提交审计或 gate 证据")
        old_gate = load_json(old_gate_path)
        if old_gate.get("decision") != "rejected":
            raise FactoryError("政策重审只允许 gate=reject 的 run")
        old_audit = load_json(old_audit_path)
        old_policy = prior_trajectory_audit_policy_identity(old_audit)
        new_policy = {
            "version": TRAJECTORY_AUDIT_POLICY_VERSION,
            "sha256": TRAJECTORY_AUDIT_POLICY_SHA256,
            "descriptor": trajectory_audit_policy_descriptor(),
        }
        if old_policy["sha256"] == new_policy["sha256"]:
            raise FactoryError("trajectory audit 政策没有变化，禁止同一 run 重审")

        core_bindings = {
            name: policy_reaudit_file_binding(run_dir / name)
            for name in POLICY_REAUDIT_CORE_ARTIFACTS
        }
        derived_bindings = {
            name: policy_reaudit_file_binding(run_dir / name)
            for name in POLICY_REAUDIT_DERIVED_ARTIFACTS
            if (run_dir / name).is_file()
        }
        operation_bindings = {
            "operation.json": policy_reaudit_file_binding(old_operation_path),
            "pipeline-result.json": policy_reaudit_file_binding(old_result_path),
        }
        old_operation_timing = old_operation_path.parent / "timing-report.json"
        if old_operation_timing.is_file():
            operation_bindings["timing-report.json"] = policy_reaudit_file_binding(
                old_operation_timing
            )

        reaudits_root = run_dir / "policy-reaudits"
        reaudits_root.mkdir(parents=True, exist_ok=True)
        if is_link_or_reparse(reaudits_root):
            raise FactoryError("policy-reaudits 目录不能是链接或重解析点")
        reaudits_id = (
            dt.datetime.now().strftime("%Y%m%dT%H%M%S")
            + "-"
            + hashlib.sha1(os.urandom(16)).hexdigest()[:8]
        )
        archive_dir = reaudits_root / reaudits_id
        temp_archive = reaudits_root / f".{reaudits_id}.tmp"
        if archive_dir.exists() or temp_archive.exists():
            raise FactoryError("policy re-audit 归档标识发生冲突")
        (temp_archive / "prior" / "run").mkdir(parents=True)
        (temp_archive / "prior" / "operation").mkdir(parents=True)
        for name in derived_bindings:
            shutil.copy2(run_dir / name, temp_archive / "prior" / "run" / name)
        for name in operation_bindings:
            source = old_operation_path.parent / name
            shutil.copy2(source, temp_archive / "prior" / "operation" / name)

        request = {
            "schema_version": 1,
            "request_type": "same_run_trajectory_policy_reaudit",
            "sample_id": sample_id,
            "run_id": run_dir.name,
            "requested_at": utc_now(),
            "manifest_sha256": manifest_fingerprint(data),
            "same_run_required": True,
            "new_task_agent_run_allowed": False,
            "model_invocation_performed": False,
            "session_resume_performed": False,
            "core_artifacts": core_bindings,
            "prior_derived_artifacts": derived_bindings,
            "prior_operation_artifacts": operation_bindings,
            "prior_gate_sha256": derived_bindings["gate.json"]["sha256"],
            "prior_operation_sha256": operation_bindings["operation.json"]["sha256"],
            "prior_pipeline_result_sha256": operation_bindings["pipeline-result.json"]["sha256"],
            "old_trajectory_policy": old_policy,
            "new_trajectory_policy": new_policy,
        }
        write_json(temp_archive / "request.json", request)
        os.replace(temp_archive, archive_dir)

        # Verify every archived byte before invalidating any active derivative.
        for name, binding in derived_bindings.items():
            archived = archive_dir / "prior" / "run" / name
            if (
                archived.stat().st_size != binding["size"]
                or sha256_file(archived) != binding["sha256"]
            ):
                raise FactoryError(f"政策重审归档校验失败: run/{name}")
        for name, binding in operation_bindings.items():
            archived = archive_dir / "prior" / "operation" / name
            if (
                archived.stat().st_size != binding["size"]
                or sha256_file(archived) != binding["sha256"]
            ):
                raise FactoryError(f"政策重审归档校验失败: operation/{name}")

        new_audit = trajectory_audit(data, run_dir)
        if (
            new_audit.get("policy_version") != TRAJECTORY_AUDIT_POLICY_VERSION
            or new_audit.get("policy_sha256") != TRAJECTORY_AUDIT_POLICY_SHA256
        ):
            raise FactoryError("重算 trajectory audit 没有绑定当前政策")
        for name in POLICY_REAUDIT_DERIVED_ARTIFACTS:
            if name == "trajectory-audit.json":
                continue
            path = run_dir / name
            if path.is_file():
                if is_link_or_reparse(path):
                    raise FactoryError(f"拒绝移除异常派生证据: {name}")
                path.unlink()

        parent = operation_parent(data)
        active_path = parent / "active.json"
        operation_path, operation = create_operation_record(data, parent, active_path)
        now = utc_now()
        audit_event = {
            "flow": "pipeline",
            "stage": "trajectory-audit",
            "owner": stage_owner("pipeline", "trajectory-audit"),
            "attempt": 1,
            "status": "completed",
            "started_at": new_audit.get("started_at") or now,
            "finished_at": new_audit.get("finished_at") or new_audit.get("updated_at") or now,
            "duration_seconds": 0.0,
            "result": summarize_stage_result(new_audit),
        }
        operation.update({
            "run_dir": str(run_dir),
            "status": "awaiting_controller_review",
            "workflow_state": "awaiting_controller_review",
            "current_stage": None,
            "updated_at": now,
            "decision": None,
            "stages": [audit_event],
            "policy_reaudit": {
                "mode": "same_run_no_model",
                "reaudit_id": reaudits_id,
                "request": str(archive_dir / "request.json"),
                "request_sha256": sha256_file(archive_dir / "request.json"),
                "predecessor_operation": str(old_operation_path),
                "predecessor_operation_sha256": operation_bindings["operation.json"]["sha256"],
                "predecessor_pipeline_result_sha256": operation_bindings["pipeline-result.json"]["sha256"],
                "old_policy_sha256": old_policy["sha256"],
                "new_policy_sha256": new_policy["sha256"],
                "task_agent_launch_sha256": core_bindings["task-agent-launch.json"]["sha256"],
                "model_invocation_performed": False,
            },
        })
        operation.setdefault("resume_events", []).append({
            "resumed_at": now,
            "mode": "same_run_trajectory_policy_reaudit",
            "run_id": run_dir.name,
        })
        write_json(operation_path, operation)
        state_fields = workflow_state_fields("awaiting_controller_review")
        pipeline_result = {
            "completed": False,
            "pipeline_complete": False,
            **state_fields,
            "stopped_after": "trajectory-audit-policy-reaudit",
            "controller_review_path": str(run_dir / "controller-review.json"),
            "controller_review_schema": str(SCHEMAS / "controller-review.schema.json"),
            "operation": str(operation_path),
            "policy_reaudit_request": str(archive_dir / "request.json"),
            "stages": [{"stage": "trajectory-audit", "result": new_audit, "resumed": False}],
        }
        new_result_path = operation_path.parent / "pipeline-result.json"
        write_json(new_result_path, pipeline_result)
        launch_after = policy_reaudit_file_binding(run_dir / "task-agent-launch.json")
        if launch_after["sha256"] != core_bindings["task-agent-launch.json"]["sha256"]:
            raise FactoryError("政策重审期间 Task Agent launch 证据发生变化")
        receipt = {
            "schema_version": 1,
            "sample_id": sample_id,
            "run_id": run_dir.name,
            "reaudit_id": reaudits_id,
            "completed_at": utc_now(),
            "request_sha256": sha256_file(archive_dir / "request.json"),
            "new_trajectory_audit_sha256": sha256_file(run_dir / "trajectory-audit.json"),
            "new_operation_sha256": sha256_file(operation_path),
            "new_pipeline_result_sha256": sha256_file(new_result_path),
            "task_agent_launch_sha256_before": core_bindings["task-agent-launch.json"]["sha256"],
            "task_agent_launch_sha256_after": launch_after["sha256"],
            "model_invocation_performed": False,
            "workflow_state": "awaiting_controller_review",
        }
        write_json(archive_dir / "receipt.json", receipt)
        return {
            **state_fields,
            "sample_id": sample_id,
            "run_id": run_dir.name,
            "reaudit_id": reaudits_id,
            "archive": str(archive_dir),
            "request": str(archive_dir / "request.json"),
            "receipt": str(archive_dir / "receipt.json"),
            "trajectory_audit": str(run_dir / "trajectory-audit.json"),
            "operation": str(operation_path),
            "model_invocation_performed": False,
        }
    finally:
        release_unclaimed_task_sample_lock(lock_path, sample_id)


def operation_parent(data: dict[str, Any]) -> Path:
    return STATE / "operations" / validated_id(data.get("sample_id"), "sample_id")


def resumable_external_run(data: dict[str, Any]) -> tuple[Path, dict[str, Any], dict[str, Any] | None] | None:
    """Validate the latest run before an operation adopts work done stage-by-stage.

    Operators may deliberately use the explicit stage commands around the one-shot
    Task Agent.  A later ``pipeline --resume`` must be able to attach those immutable
    artifacts to an operation without ever launching a second model session.  This
    helper only recognizes a prepared run or a successfully completed execution; an
    incomplete/failed launch remains a hard stop.
    """
    sample_id = validated_id(data.get("sample_id"), "sample_id")
    expected_parent = RUNS / sample_id
    try:
        run_dir = latest_run(sample_id)
    except FactoryError:
        return None
    if (
        run_dir.parent.resolve() != expected_parent.resolve()
        or is_link_or_reparse(run_dir)
    ):
        raise FactoryError("可恢复 run 不在当前样本受控目录中")
    require_no_link_components(run_dir, RUNS.parent, "resumable task run")
    run_path = run_dir / "run.json"
    if not run_path.is_file() or is_link_or_reparse(run_path):
        raise FactoryError("可恢复 run 缺少受控 run.json")
    run = load_json(run_path)
    if (
        run.get("sample_id") != sample_id
        or run.get("run_id") != run_dir.name
        or run.get("input_manifest_sha256") != manifest_fingerprint(data)
        or run.get("preparation_sha256") != preparation_fingerprint(data)
        or not phase_artifact_valid(
            run_dir / "task-agent-prepare.json",
            "pipeline",
            "task-agent-prepare",
        )
    ):
        raise FactoryError("可恢复 run 与当前 manifest、准备证明或阶段边界不一致")
    for name in ("manifest.json", "task-input.json"):
        path = run_dir / name
        if (
            not path.is_file()
            or is_link_or_reparse(path)
            or load_json(path) != task_capsule_manifest(data)
        ):
            raise FactoryError(f"可恢复 run 的 {name} 与当前公开任务输入不一致")

    status = run.get("status")
    if status == "prepared":
        verify_prepared_task_run(data, run_dir)
    elif status in {"agent-completed", "completed"}:
        if not phase_artifact_valid(
            run_dir / "task-agent-execute.json",
            "pipeline",
            "task-agent-execute",
        ):
            raise FactoryError("已完成 Task Agent 的 run 缺少成功 execute 阶段证明")
        launch = task_agent_launch(sample_id, run_dir.name)
        launch_path = run_dir / "task-agent-launch.json"
        if (
            launch is None
            or launch.get("status") != "completed"
            or launch.get("prompt_count") != 1
            or launch.get("exec_count") != 1
            or not launch_path.is_file()
            or is_link_or_reparse(launch_path)
            or load_json(launch_path) != launch
            or run.get("returncode") != 0
            or run.get("timed_out") is not False
        ):
            raise FactoryError("已完成 Task Agent 的 run 缺少单轮成功调用证明")
        verify_task_agent_output_attestation(data, run_dir)
        if status == "completed" and not phase_artifact_valid(
            run_dir / "task-agent-collect.json",
            "pipeline",
            "task-agent-collect",
        ):
            raise FactoryError("status=completed 的可恢复 run 缺少 collect 阶段证明")
    else:
        raise FactoryError(
            "最新 run 不是可恢复的 prepared/agent-completed/completed 状态；"
            "禁止借 operation 恢复触发第二次模型调用"
        )

    authorization = validate_rejected_rerun_authorization(data, run_dir)
    earlier_claimed = [
        child
        for child in expected_parent.iterdir()
        if child.is_dir()
        and child.resolve() != run_dir.resolve()
        and (child / "task-agent-launch.json").is_file()
    ]
    if earlier_claimed and authorization is None:
        raise FactoryError("存在更早的已调用 run，但当前 run 缺少逐跳 rejected 重跑授权")
    return run_dir, run, authorization


def create_operation_record(
    data: dict[str, Any],
    parent: Path,
    active_path: Path,
    *,
    adopted: tuple[Path, dict[str, Any], dict[str, Any] | None] | None = None,
    predecessor: tuple[Path, dict[str, Any]] | None = None,
) -> tuple[Path, dict[str, Any]]:
    operation_id = dt.datetime.now().strftime("%Y%m%dT%H%M%S") + "-" + hashlib.sha1(os.urandom(16)).hexdigest()[:8]
    operation_path = parent / operation_id / "operation.json"
    now = utc_now()
    operation: dict[str, Any] = {
        "schema_version": 2,
        "operation_id": operation_id,
        "sample_id": data["sample_id"],
        "manifest_sha256": manifest_fingerprint(data),
        "stage_contract": str(STAGE_CONTRACT_PATH),
        "stage_contract_sha256": sha256_file(STAGE_CONTRACT_PATH),
        "started_at": now,
        "updated_at": now,
        "finished_at": None,
        "status": "running",
        "workflow_state": "running",
        "current_stage": None,
        "stages": [],
        "resume_events": [],
    }
    if adopted is not None:
        run_dir, run, authorization = adopted
        operation["run_dir"] = str(run_dir)
        adoption = {
            "mode": "validated_external_run",
            "adopted_at": now,
            "run_id": run_dir.name,
            "run_status": run.get("status"),
            "run_sha256": sha256_file(run_dir / "run.json"),
            "task_agent_prepare_sha256": sha256_file(
                run_dir / "task-agent-prepare.json"
            ),
            "rerun_authorization_sha256": (
                sha256_file(run_dir / "rejected-rerun-authorization.json")
                if authorization is not None
                else None
            ),
        }
        if predecessor is not None:
            previous_path, previous = predecessor
            adoption["predecessor_operation"] = str(previous_path)
            adoption["predecessor_operation_sha256"] = sha256_file(previous_path)
            adoption["predecessor_run_id"] = Path(
                str(previous.get("run_dir") or "")
            ).name
        operation["external_run_adoption"] = adoption
        operation["resume_events"].append({
            "resumed_at": now,
            "mode": "validated_external_run",
            "run_id": run_dir.name,
        })
    write_json(operation_path, operation)
    write_json(active_path, {
        "sample_id": data["sample_id"],
        "operation": str(operation_path.relative_to(STATE)),
        "updated_at": now,
    })
    return operation_path, operation


def operation_paths(data: dict[str, Any], *, resume: bool) -> tuple[Path, dict[str, Any]]:
    parent = operation_parent(data)
    parent.mkdir(parents=True, exist_ok=True)
    active_path = parent / "active.json"
    fingerprint = manifest_fingerprint(data)
    contract_sha256 = sha256_file(STAGE_CONTRACT_PATH)
    if resume and active_path.exists():
        pointer = load_json(active_path)
        relative = pointer.get("operation")
        if not isinstance(relative, str):
            raise FactoryError("当前 operation 指针无效")
        operation_path = STATE / relative
        operation = load_json(operation_path)
        if operation.get("manifest_sha256") != fingerprint:
            raise FactoryError("manifest 已在当前 operation 启动后发生变化；请启动一条全新流水线")
        if operation.get("stage_contract_sha256") != contract_sha256:
            raise FactoryError("阶段边界契约已变化；旧 operation 不得恢复，请启动全新流水线")
        workflow_state = operation.get("workflow_state") or str(operation.get("status", "")).replace("-", "_")
        if workflow_state in WORKFLOW_TERMINAL_STATES:
            try:
                newest_run = latest_run(data["sample_id"])
            except FactoryError:
                newest_run = None
            recorded_run = Path(str(operation.get("run_dir") or ""))
            if newest_run is not None and recorded_run.resolve() != newest_run.resolve():
                if workflow_state != "rejected":
                    raise FactoryError("非 rejected 终态 operation 后出现了另一 run，禁止自动衔接")
                adopted = resumable_external_run(data)
                if adopted is None or adopted[2] is None:
                    raise FactoryError("新 run 缺少完整 rejected 重跑授权，禁止衔接 operation")
                if adopted[2].get("previous_run_id") != recorded_run.name:
                    raise FactoryError("新 run 的重跑授权没有绑定前一终态 operation")
                return create_operation_record(
                    data,
                    parent,
                    active_path,
                    adopted=adopted,
                    predecessor=(operation_path, operation),
                )
            operation["workflow_state"] = workflow_state
            operation["status"] = workflow_state
            return operation_path, operation
        try:
            newest_run = latest_run(data["sample_id"])
        except FactoryError:
            newest_run = None
        recorded_value = operation.get("run_dir")
        if newest_run is not None and recorded_value:
            if Path(str(recorded_value)).resolve() != newest_run.resolve():
                raise FactoryError("活动 operation 与最新 run 不一致，禁止恢复")
        elif newest_run is not None:
            adopted = resumable_external_run(data)
            if adopted is not None:
                operation["run_dir"] = str(adopted[0])
                operation["external_run_adoption"] = {
                    "mode": "validated_external_run",
                    "adopted_at": utc_now(),
                    "run_id": adopted[0].name,
                    "run_status": adopted[1].get("status"),
                    "run_sha256": sha256_file(adopted[0] / "run.json"),
                    "task_agent_prepare_sha256": sha256_file(
                        adopted[0] / "task-agent-prepare.json"
                    ),
                    "rerun_authorization_sha256": (
                        sha256_file(adopted[0] / "rejected-rerun-authorization.json")
                        if adopted[2] is not None
                        else None
                    ),
                }
        operation.setdefault("resume_events", []).append({"resumed_at": utc_now()})
        operation["status"] = "running"
        operation["workflow_state"] = "running"
        operation["updated_at"] = utc_now()
        write_json(operation_path, operation)
        return operation_path, operation

    adopted = resumable_external_run(data) if resume else None
    return create_operation_record(
        data,
        parent,
        active_path,
        adopted=adopted,
    )


def summarize_stage_result(result: Any) -> Any:
    if not isinstance(result, dict):
        return result
    summary: dict[str, Any] = {}
    for key, value in result.items():
        if isinstance(value, (str, int, float, bool)) or value is None:
            summary[key] = value
        elif key in {"checks", "errors"}:
            summary[key] = value
    return summary


def record_pipeline_stage(
    operation_path: Path,
    operation: dict[str, Any],
    stage: str,
    action: Any,
) -> Any:
    owner = stage_owner("pipeline", stage)
    event: dict[str, Any] = {
        "flow": "pipeline",
        "stage": stage,
        "owner": owner,
        "attempt": 1 + sum(1 for item in operation["stages"] if item.get("stage") == stage),
        "status": "running",
        "started_at": utc_now(),
    }
    operation["current_stage"] = stage
    operation["status"] = "running"
    operation["updated_at"] = utc_now()
    operation["stages"].append(event)
    write_json(operation_path, operation)
    started = time.monotonic()
    try:
        result = action()
    except Exception as exc:
        event.update({
            "status": "failed",
            "finished_at": utc_now(),
            "duration_seconds": round(time.monotonic() - started, 3),
            "error": str(exc),
        })
        operation["status"] = "failed"
        operation["error"] = {"stage": stage, "message": str(exc), "recorded_at": utc_now()}
        operation["updated_at"] = utc_now()
        write_json(operation_path, operation)
        raise
    event.update({
        "status": "completed",
        "finished_at": utc_now(),
        "duration_seconds": round(time.monotonic() - started, 3),
        "result": summarize_stage_result(result),
    })
    operation["updated_at"] = utc_now()
    operation.pop("error", None)
    write_json(operation_path, operation)
    return result


def completed_stage_result(data: dict[str, Any], stage: str) -> dict[str, Any] | None:
    state = sample_state(data)
    direct = {
        "workspace-prepare": state / "prepared.json",
        "calibrate": state / "calibration.json",
    }
    if stage == "manifest-validate":
        return None
    if stage in direct:
        path = direct[stage]
        if path.exists() and (state / "manifest.json").exists():
            stored = load_json(state / "manifest.json")
            if manifest_fingerprint(stored) != manifest_fingerprint(data):
                raise FactoryError("已保存的样本状态属于另一份 manifest")
            return load_json(path)
        return None
    try:
        run_dir = latest_run(data["sample_id"])
    except FactoryError:
        return None
    paths = {
        "task-agent-prepare": run_dir / "task-agent-prepare.json",
        "task-agent-execute": run_dir / "task-agent-execute.json",
        "task-agent-collect": run_dir / "task-agent-collect.json",
        "verify": run_dir / "verify.json",
        "trajectory-audit": run_dir / "trajectory-audit.json",
        "controller-review": run_dir / "controller-review.json",
        "controller-review-validate": run_dir / "controller-review-validation.json",
        "submission-audit": run_dir / "submission-audit.json",
        "gate": run_dir / "gate.json",
        "export": run_dir / "export.json",
    }
    path = paths.get(stage)
    if path is None:
        raise FactoryError(f"未知的可恢复流水线阶段: {stage}")
    if not path.exists():
        return None
    result = load_json(path)
    if stage in {
        "task-agent-prepare", "task-agent-execute", "task-agent-collect",
        "trajectory-audit", "controller-review-validate", "submission-audit",
    } and result.get("status") != "completed":
        return None
    if stage == "task-agent-prepare":
        run = load_json(run_dir / "run.json")
        if run.get("status") not in {"prepared", "agent-completed", "completed", "dry-run"}:
            # 唯一调用权一旦消费即失败关闭；这里不能创建第二个 CLI 会话。
            return None
    if stage == "task-agent-collect":
        run = load_json(run_dir / "run.json")
        if not (run.get("status") == "completed" and run.get("returncode") == 0 and run.get("final_message_present") is True):
            return None
    return result


def add_skipped_stage(operation_path: Path, operation: dict[str, Any], stage: str) -> None:
    operation["stages"].append({
        "flow": "pipeline",
        "stage": stage,
        "owner": stage_owner("pipeline", stage),
        "attempt": 1 + sum(1 for item in operation["stages"] if item.get("stage") == stage),
        "status": "skipped-existing-artifact",
        "started_at": utc_now(),
        "finished_at": utc_now(),
        "duration_seconds": 0.0,
    })
    operation["updated_at"] = utc_now()
    write_json(operation_path, operation)


def create_timing_report(data: dict[str, Any], operation_path: Path, operation: dict[str, Any]) -> dict[str, Any]:
    run_dir = latest_run(data["sample_id"])
    state = sample_state(data)
    calibration = load_json(state / "calibration.json") if (state / "calibration.json").exists() else {}
    run = load_json(run_dir / "run.json") if (run_dir / "run.json").exists() else {}
    verify = load_json(run_dir / "verify.json") if (run_dir / "verify.json").exists() else {}

    def command_seconds(items: Iterable[dict[str, Any]]) -> float:
        total = 0.0
        for item in items:
            for command in item.get("commands", []):
                total += float(command.get("duration_seconds") or 0)
        return round(total, 3)

    stage_seconds: dict[str, float] = {}
    for event in operation.get("stages", []):
        if event.get("status") in {"completed", "failed"}:
            name = str(event.get("stage"))
            stage_seconds[name] = round(stage_seconds.get(name, 0.0) + float(event.get("duration_seconds") or 0), 3)
    started = dt.datetime.fromisoformat(operation["started_at"])
    finished = dt.datetime.fromisoformat(operation.get("finished_at") or utc_now())
    elapsed = round(max(0.0, (finished - started).total_seconds()), 3)
    active = round(sum(stage_seconds.values()), 3)
    detail = {
        "calibration_before_commands_seconds": command_seconds(calibration.get("before", [])),
        "calibration_after_commands_seconds": command_seconds(calibration.get("after", [])),
        "task_agent_seconds": float(run.get("duration_seconds") or 0),
        "verify_target_commands_seconds": round(sum(float(x.get("duration_seconds") or 0) for x in verify.get("target", [])), 3),
        "verify_regression_commands_seconds": round(sum(float(x.get("duration_seconds") or 0) for x in verify.get("regression", [])), 3),
        "controller_review_validation_seconds": float(stage_seconds.get("controller-review-validate", 0.0)),
    }
    bottlenecks = sorted(
        ({"name": name, "seconds": seconds} for name, seconds in {**stage_seconds, **detail}.items()),
        key=lambda item: item["seconds"],
        reverse=True,
    )
    report = {
        "sample_id": data["sample_id"],
        "operation_id": operation["operation_id"],
        "generated_at": utc_now(),
        "started_at": operation["started_at"],
        "finished_at": operation.get("finished_at"),
        "elapsed_wall_seconds": elapsed,
        "active_stage_seconds": active,
        "idle_or_interruption_seconds": round(max(0.0, elapsed - active), 3),
        "pipeline_stage_seconds": stage_seconds,
        "detail_seconds": detail,
        "bottlenecks": bottlenecks,
        "stage_attempts": operation.get("stages", []),
    }
    write_json(run_dir / "timing-report.json", report)
    write_json(operation_path.parent / "timing-report.json", report)
    return report


def create_evidence_index(data: dict[str, Any], operation_path: Path) -> dict[str, Any]:
    run_dir = latest_run(data["sample_id"])
    state = sample_state(data)
    operation = load_json(operation_path)
    workflow_state = operation.get("workflow_state") or str(operation.get("status", "")).replace("-", "_")
    if workflow_state not in WORKFLOW_STATES:
        workflow_state = "failed"
    gate = load_json(run_dir / "gate.json") if (run_dir / "gate.json").is_file() else {}
    export_name = "export.json"
    expected = [
        (STAGE_CONTRACT_PATH, True),
        (state / "manifest.json", True),
        (state / "prepared.json", True),
        (state / "calibration.json", True),
        (state / "protected" / "gold.patch", True),
        (state / "protected" / "source-import.json", True),
        (state / "protected" / "upstream-attestation.json", True),
        (state / "protected" / "test-provenance.json", True),
        (run_dir / "manifest.json", True),
        (run_dir / "run.json", True),
        (run_dir / "agent-prompt.txt", True),
        (run_dir / "prompt-hygiene.json", True),
        (run_dir / "codex-command.json", True),
        (run_dir / "task-agent-prepare.json", True),
        (run_dir / "task-agent-execute.json", True),
        (run_dir / "model-metadata-gate.json", True),
        (run_dir / "task-agent-launch.json", True),
        (run_dir / "task-agent-collect.json", True),
        (run_dir / "trajectory.jsonl", True),
        (run_dir / TASK_STDOUT_EVENTS_NAME, True),
        (run_dir / TASK_SESSION_BINDING_NAME, True),
        (run_dir / "codex.stderr.log", False),
        (run_dir / "final.md", True),
        (run_dir / "agent.patch", data["task_type"] == "bugfix"),
        (run_dir / "verify.json", True),
        (run_dir / "trajectory-audit.json", True),
        (run_dir / "controller-review.json", True),
        (run_dir / "controller-review-validation.json", True),
        (run_dir / "submission-audit.json", True),
        (run_dir / "gate.json", True),
        (run_dir / export_name, True),
        (run_dir / "timing-report.json", True),
        (operation_path, True),
    ]
    source_evidence_value = data.get("source", {}).get("source_import_evidence")
    if isinstance(source_evidence_value, str) and source_evidence_value.strip():
        source_evidence = Path(source_evidence_value).expanduser().resolve()
        expected.append((source_evidence, True))
        if source_evidence.is_file():
            source_record = load_json(source_evidence)
            license_value = (source_record.get("license_review") or {}).get("path")
            if isinstance(license_value, str) and license_value.strip():
                expected.append((Path(license_value).expanduser().resolve(), True))
    public_test_patch = state / "protected" / "public-tests.patch"
    if data.get("source", {}).get("public_test_paths"):
        expected.append((public_test_patch, True))
    if data["task_type"] == "diagnosis":
        expected.append((run_dir / "diagnosis-runtime.json", True))
    deduplicated: list[tuple[Path, bool]] = []
    seen: set[str] = set()
    for path, require_nonempty in expected:
        key = str(path.resolve())
        if key not in seen:
            seen.add(key)
            deduplicated.append((path, require_nonempty))
    artifacts: list[dict[str, Any]] = []
    for path, require_nonempty in deduplicated:
        exists = path.is_file()
        size = path.stat().st_size if exists else 0
        artifacts.append({
            "path": str(path),
            "exists": exists,
            "size_bytes": size,
            "sha256": sha256_file(path) if exists else None,
            "require_nonempty": require_nonempty,
            "valid": exists and (not require_nonempty or size > 0),
        })
    result = {
        "sample_id": data["sample_id"],
        "run_id": run_dir.name,
        "generated_at": utc_now(),
        **workflow_state_fields(workflow_state),
        "gate_decision": gate.get("decision"),
        "complete": all(item["valid"] for item in artifacts),
        "artifacts": artifacts,
    }
    write_json(run_dir / "evidence-index.json", result)
    write_json(operation_path.parent / "evidence-index.json", result)
    return result


def pipeline_status(data: dict[str, Any]) -> dict[str, Any]:
    parent = operation_parent(data)
    active_path = parent / "active.json"
    operation = None
    operation_path = None
    if active_path.exists():
        pointer = load_json(active_path)
        operation_path = STATE / str(pointer["operation"])
        if operation_path.exists():
            operation = load_json(operation_path)
    artifact_status = {
        stage: completed_stage_result(data, stage) is not None
        for stage in (
            "workspace-prepare", "calibrate", "task-agent-prepare", "task-agent-execute",
            "task-agent-collect", "verify", "trajectory-audit", "controller-review",
            "controller-review-validate", "submission-audit", "gate", "export",
        )
    }
    return {
        "sample_id": data["sample_id"],
        "workflow_state": (
            operation.get("workflow_state")
            if isinstance(operation, dict)
            else "pending"
        ),
        "operation_path": str(operation_path) if operation_path else None,
        "operation": operation,
        "artifacts": artifact_status,
        "resume_command": f"python factory.py pipeline <manifest> --resume",
    }


def active_operation(data: dict[str, Any]) -> tuple[Path, dict[str, Any]]:
    active = active_operation_if_present(data)
    if active is None:
        raise FactoryError(f"找不到 {data['sample_id']} 的 active operation")
    return active


def active_operation_if_present(
    data: dict[str, Any],
) -> tuple[Path, dict[str, Any]] | None:
    """Return the active pipeline operation, while treating only true absence as standalone."""
    parent = operation_parent(data).absolute()
    active_path = parent / "active.json"
    if not os.path.lexists(str(active_path)):
        if os.path.lexists(str(parent)):
            if not parent.is_dir() or is_link_or_reparse(parent):
                raise FactoryError("operation 受控目录不是可信普通目录")
            require_no_link_components(parent, STATE, "operation 受控目录")
            try:
                records = list(parent.iterdir())
            except OSError as exc:
                raise FactoryError("operation 受控目录无法遍历") from exc
            if records:
                raise FactoryError("active operation 指针缺失但受控 operation 记录仍存在")
        return None
    require_trusted_regular_file(active_path, "active operation 指针")
    require_no_link_components(active_path, STATE, "active operation 指针")
    pointer = load_json(active_path)
    relative = pointer.get("operation")
    if (
        pointer.get("sample_id") != data.get("sample_id")
        or not isinstance(relative, str)
        or not relative
    ):
        raise FactoryError("active operation 指针没有绑定当前样本")
    relative_path = Path(relative)
    if relative_path.is_absolute() or ".." in relative_path.parts:
        raise FactoryError("active operation 路径越出当前样本的受控目录")
    operation_path = (STATE / relative_path).absolute()
    expected_parent = operation_parent(data).absolute()
    if (
        operation_path.parent.parent != expected_parent
        or operation_path.name != "operation.json"
    ):
        raise FactoryError("active operation 路径越出当前样本的受控目录")
    require_trusted_regular_file(operation_path, "active operation 记录")
    require_no_link_components(operation_path, STATE, "active operation 记录")
    operation_path = operation_path.resolve(strict=True)
    return operation_path, load_json(operation_path)


def transition_active_workflow_state(
    data: dict[str, Any],
    run_dir: Path,
    workflow_state: str,
    *,
    stage: str | None = None,
    stage_started_at: str | None = None,
    stage_duration_seconds: float | None = None,
    stage_result: dict[str, Any] | None = None,
) -> tuple[Path, dict[str, Any]] | None:
    """Persist a non-model workflow transition for the active operation, if any."""
    fields = workflow_state_fields(workflow_state)
    if workflow_state == "accepted" and stage != "export":
        raise FactoryError("terminal accepted 只能由已完成的 export 阶段写入")
    active_path = operation_parent(data) / "active.json"
    if not active_path.is_file():
        return None
    operation_path, operation = active_operation(data)
    recorded_run = operation.get("run_dir")
    if recorded_run and Path(str(recorded_run)).resolve() != run_dir.resolve():
        raise FactoryError("workflow_state 转换与 active operation 的 run 不一致")
    operation["run_dir"] = str(run_dir)
    if stage is not None:
        owner = stage_owner("pipeline", stage)
        already_recorded = any(
            item.get("stage") == stage and item.get("status") == "completed"
            for item in operation.get("stages", [])
            if isinstance(item, dict)
        )
        if not already_recorded:
            operation.setdefault("stages", []).append({
                "flow": "pipeline",
                "stage": stage,
                "owner": owner,
                "attempt": 1 + sum(
                    1 for item in operation.get("stages", [])
                    if isinstance(item, dict) and item.get("stage") == stage
                ),
                "status": "completed",
                "started_at": stage_started_at or utc_now(),
                "finished_at": utc_now(),
                "duration_seconds": round(float(stage_duration_seconds or 0.0), 3),
                "result": summarize_stage_result(stage_result or {}),
            })
    operation.update({
        "status": workflow_state,
        "workflow_state": workflow_state,
        "current_stage": None,
        "updated_at": utc_now(),
        "decision": fields["decision"],
        "stage_owners_verified": all(
            item.get("owner") == stage_owner("pipeline", str(item.get("stage")))
            for item in operation.get("stages", [])
            if isinstance(item, dict)
        ),
    })
    if workflow_state in WORKFLOW_TERMINAL_STATES:
        operation["finished_at"] = utc_now()
    if operation["stage_owners_verified"] is not True:
        raise FactoryError("operation 中存在违反阶段单一所有者契约的记录")
    write_json(operation_path, operation)
    return operation_path, operation


def regenerate_timing_report(data: dict[str, Any]) -> dict[str, Any]:
    operation_path, operation = active_operation(data)
    return create_timing_report(data, operation_path, operation)


def regenerate_evidence_index(data: dict[str, Any]) -> dict[str, Any]:
    operation_path, _operation = active_operation(data)
    return create_evidence_index(data, operation_path)


def full_pipeline(
    data: dict[str, Any],
    force: bool,
    allow_host_exec: bool,
    dry_run_agents: bool,
    live: bool = False,
    resume: bool = False,
) -> dict[str, Any]:
    ensure_slot_clean_before_next_sample(str(data.get("sample_id") or ""))
    require_valid(data)
    require_frozen_prepared_manifest(data)
    operation_path, operation = operation_paths(data, resume=resume)
    existing_workflow_state = operation.get("workflow_state")
    if resume and existing_workflow_state in WORKFLOW_TERMINAL_STATES:
        result_path = operation_path.parent / "pipeline-result.json"
        if not result_path.is_file():
            raise FactoryError("terminal operation 缺少 pipeline-result.json")
        terminal_result = load_json(result_path)
        if require_workflow_state(terminal_result) != existing_workflow_state:
            raise FactoryError("terminal operation 与 pipeline result 的 workflow_state 不一致")
        return terminal_result
    stages: list[dict[str, Any]] = []
    actions = {
        "manifest-validate": lambda: validate_pipeline_input(data),
        "workspace-prepare": lambda: prepare(data, force),
        "calibrate": lambda: calibrate(data, allow_host_exec),
        "task-agent-prepare": lambda: prepare_task_agent(data),
        "task-agent-execute": lambda: execute_task_agent(data, dry_run_agents, live=live),
        "task-agent-collect": lambda: collect_task_agent(data),
        "verify": lambda: verify_run(data, allow_host_exec),
        "trajectory-audit": lambda: trajectory_audit(data),
        "controller-review": lambda: controller_review_artifact(data),
        "controller-review-validate": lambda: validate_controller_review(data),
        "submission-audit": lambda: audit_submission_artifacts(data),
        "gate": lambda: hard_gate(data),
    }
    try:
        for stage in (
            "manifest-validate",
            "workspace-prepare",
            "calibrate",
            "task-agent-prepare",
            "task-agent-execute",
            "task-agent-collect",
            "verify",
            "trajectory-audit",
            "controller-review",
            "controller-review-validate",
            "submission-audit",
            "gate",
        ):
            # A campaign takeover or expired capability must fence the old slot
            # before it can enter any subsequent production stage.
            if os.environ.get("GO_FACTORY_INSTANCE_ID"):
                verify_repository_campaign_lease(data)
            if stage == "controller-review" and not (latest_run(data["sample_id"]) / "controller-review.json").is_file():
                state_fields = workflow_state_fields("awaiting_controller_review")
                operation.update({
                    "status": "awaiting_controller_review",
                    "workflow_state": "awaiting_controller_review",
                    "current_stage": None,
                    "updated_at": utc_now(),
                    "run_dir": str(latest_run(data["sample_id"])),
                    "decision": state_fields["decision"],
                })
                write_json(operation_path, operation)
                result = {
                    "completed": False,
                    "pipeline_complete": False,
                    **state_fields,
                    "stopped_after": "trajectory-audit",
                    "controller_review_path": str(latest_run(data["sample_id"]) / "controller-review.json"),
                    "controller_review_schema": str(SCHEMAS / "controller-review.schema.json"),
                    "operation": str(operation_path),
                    "stages": stages,
                }
                write_json(operation_path.parent / "pipeline-result.json", result)
                return result
            existing = completed_stage_result(data, stage) if resume else None
            if (
                resume
                and operation.get("policy_reaudit")
                and stage in {
                    "task-agent-prepare", "task-agent-execute", "task-agent-collect",
                }
                and existing is None
            ):
                raise FactoryError(
                    "policy re-audit operation 只能复用既有 Task Agent 阶段证据，禁止准备或执行 CLI"
                )
            if existing is not None:
                add_skipped_stage(operation_path, operation, stage)
                result = existing
            else:
                result = record_pipeline_stage(operation_path, operation, stage, actions[stage])
            stages.append({"stage": stage, "result": result, "resumed": existing is not None})
            if stage == "task-agent-prepare":
                operation["run_dir"] = str(latest_run(data["sample_id"]))
                write_json(operation_path, operation)
            if stage == "task-agent-execute":
                if dry_run_agents:
                    state_fields = workflow_state_fields("paused_dry_run")
                    operation.update({
                        "status": "paused_dry_run",
                        "workflow_state": "paused_dry_run",
                        "current_stage": None,
                        "updated_at": utc_now(),
                        "decision": state_fields["decision"],
                    })
                    write_json(operation_path, operation)
                    return {
                        "completed": False,
                        "pipeline_complete": False,
                        **state_fields,
                        "stopped_after": "task-agent-execute-dry-run",
                        "operation": str(operation_path),
                        "stages": stages,
                    }
        gate_result = stages[-1]["result"]
        if gate_result["decision"] == "accepted":
            run_dir = latest_run(data["sample_id"])
            export_path = run_dir / "export.json"
            if export_path.is_file():
                export_record = load_json(export_path)
                export_state = export_record.get("workflow_state")
                if (
                    export_record.get("sample_id") != data["sample_id"]
                    or export_record.get("delivery_status") != "accepted"
                    or export_state != "accepted"
                ):
                    raise FactoryError("export.json 不能证明当前 run 已完成 terminal accepted")
                publication_push_receipt_valid(data, run_dir)
                formal_export_receipt_valid(data, run_dir)
                workflow_state = "accepted"
            else:
                publication = publication_job(data["sample_id"], run_dir.name)
                if publication is not None and publication.get("status") == "published":
                    publication_push_receipt_valid(data, run_dir)
                    workflow_state = "awaiting_export"
                else:
                    workflow_state = "awaiting_publication"
            state_fields = workflow_state_fields(workflow_state)
            operation.update({
                "status": workflow_state,
                "workflow_state": workflow_state,
                "current_stage": None,
                "updated_at": utc_now(),
                "decision": state_fields["decision"],
                "stage_owners_verified": all(
                    item.get("owner") == stage_owner("pipeline", str(item.get("stage")))
                    for item in operation.get("stages", [])
                ),
            })
            if workflow_state == "accepted":
                operation["finished_at"] = utc_now()
            if operation["stage_owners_verified"] is not True:
                raise FactoryError("operation 中存在违反阶段单一所有者契约的记录")
            write_json(operation_path, operation)
            timing = (
                create_timing_report(data, operation_path, operation)
                if workflow_state == "accepted"
                else None
            )
            evidence = (
                create_evidence_index(data, operation_path)
                if workflow_state == "accepted"
                else None
            )
            next_stages = (
                []
                if workflow_state == "accepted"
                else (["export"] if workflow_state == "awaiting_export" else [
                    "publication-prepare", "publication-push", "export"
                ])
            )
            result = {
                "completed": workflow_state == "accepted",
                "pipeline_complete": True,
                **state_fields,
                "next_stages": next_stages,
                "operation": str(operation_path),
                "timing_report": str(run_dir / "timing-report.json") if timing else None,
                "evidence_index": str(run_dir / "evidence-index.json") if evidence else None,
                "evidence_complete": evidence.get("complete") if evidence else False,
                "stages": stages,
            }
            write_json(operation_path.parent / "pipeline-result.json", result)
            return result
        state_fields = workflow_state_fields("rejected")
        operation.update({
            "status": "rejected",
            "workflow_state": "rejected",
            "current_stage": None,
            "finished_at": utc_now(),
            "updated_at": utc_now(),
            "decision": state_fields["decision"],
            "stage_owners_verified": all(
                item.get("owner") == stage_owner("pipeline", str(item.get("stage")))
                for item in operation.get("stages", [])
            ),
        })
        if operation["stage_owners_verified"] is not True:
            raise FactoryError("operation 中存在违反阶段单一所有者契约的记录")
        write_json(operation_path, operation)
        timing = create_timing_report(data, operation_path, operation)
        result = {
            "completed": False,
            "pipeline_complete": True,
            **state_fields,
            "output_bucket": None,
            "operation": str(operation_path),
            "timing_report": str(latest_run(data["sample_id"]) / "timing-report.json"),
            "evidence_index": None,
            "evidence_complete": False,
            "stages": stages,
        }
        write_json(operation_path.parent / "pipeline-result.json", result)
        return result
    except Exception:
        operation["status"] = "failed"
        operation["workflow_state"] = "failed"
        operation["updated_at"] = utc_now()
        write_json(operation_path, operation)
        raise


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Go Bug 数据生产与验收管线")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("doctor", help="检查 CLI、认证和验证运行时")
    for name in ("validate", "plan", "status", "timing", "evidence"):
        item = sub.add_parser(name)
        item.add_argument("manifest", type=Path)
    item = sub.add_parser(
        "repository-lease-verify",
        help="验证当前 slot 的 repository campaign token/fencing 与 manifest 绑定",
    )
    item.add_argument("manifest", type=Path)
    item = sub.add_parser("prepare")
    item.add_argument("manifest", type=Path)
    item.add_argument("--force", action="store_true")
    item = sub.add_parser("attest-source", help="仅 exact-fetch 并刷新已 prepare 样本的上游证明")
    item.add_argument("manifest", type=Path)
    item = sub.add_parser("calibrate")
    item.add_argument("manifest", type=Path)
    item.add_argument("--allow-host-exec", action="store_true")
    item = sub.add_parser("task-agent-prepare", help="脚本：准备任务 Agent 工作区、提示词和命令")
    item.add_argument("manifest", type=Path)
    item = sub.add_parser(
        "rejected-rerun-prepare",
        help="主控制器：上一 run 完整 gate=rejected 后，从冻结 D 基线显式创建全新 run",
    )
    item.add_argument("manifest", type=Path)
    item = sub.add_parser(
        "policy-reaudit-prepare",
        help="脚本：政策变化后归档旧拒收证据并对同一原始轨迹重审；绝不调用 CLI",
    )
    item.add_argument("manifest", type=Path)
    item = sub.add_parser("task-agent-execute", help="Agent：执行已准备的单轮任务")
    item.add_argument("manifest", type=Path)
    item.add_argument("--dry-run", action="store_true")
    item.add_argument("--live", action="store_true")
    item = sub.add_parser("task-agent-collect", help="脚本：收集任务 Agent 结果、diff 和哈希")
    item.add_argument("manifest", type=Path)
    item = sub.add_parser("verify")
    item.add_argument("manifest", type=Path)
    item.add_argument("--allow-host-exec", action="store_true")
    item = sub.add_parser("trajectory-audit", help="脚本：机械审计唯一 Task Agent 原始轨迹")
    item.add_argument("manifest", type=Path)
    item = sub.add_parser("controller-review-validate", help="脚本：验证主控制器审查及逐项证据绑定")
    item.add_argument("manifest", type=Path)
    item = sub.add_parser("submission-audit", help="脚本：扫描题面、补丁、回复和拟提交源码中的内部痕迹")
    item.add_argument("manifest", type=Path)
    item = sub.add_parser("publication-prepare", help="脚本：为已验收 bugfix 生成无历史的 GitHub 待发布源码树")
    item.add_argument("manifest", type=Path)
    item = sub.add_parser("publication-push", help="脚本：把最新已签收源码以空分支租约推送到固定 GitHub 仓库并复验")
    item.add_argument("manifest", type=Path)
    item = sub.add_parser("gate")
    item.add_argument("manifest", type=Path)
    item = sub.add_parser(
        "export",
        help="正式晋升精确十八字段工作簿与原始轨迹；必须显式使用 --promote",
    )
    item.add_argument("manifest", type=Path)
    item.add_argument("--promote", action="store_true", required=True)
    item = sub.add_parser(
        "cleanup",
        help="仅在 accepted、远端复验和正式晋升全部签收后清理当前样本的本地代码与构建空间",
    )
    item.add_argument("manifest", type=Path)
    item = sub.add_parser(
        "cleanup-mirror",
        help="仅在 repository campaign 已终态耗尽后清理显式指定的共享 bare mirror",
    )
    item.add_argument("manifest", type=Path)
    item.add_argument("--mirror", type=Path, required=True)
    item.add_argument("--catalog-database", type=Path)
    item = sub.add_parser("pipeline", help="从净化到导出执行完整流水线")
    item.add_argument("manifest", type=Path)
    item.add_argument("--force", action="store_true")
    item.add_argument("--allow-host-exec", action="store_true")
    item.add_argument("--dry-run-agents", action="store_true")
    item.add_argument("--live", action="store_true", help="实时显示唯一 Task Agent CLI 轨迹")
    item.add_argument("--resume", action="store_true", help="从持久化证据推导下一阶段并继续")
    item = sub.add_parser("enqueue", help="把一个或多个已校验 manifest 加入持久队列")
    item.add_argument("manifests", type=Path, nargs="+")
    sub.add_parser("queue-status", help="显示长期队列、任务比例与最近状态")
    item = sub.add_parser("requeue", help="重新排队尚未消费 Task Agent 调用权的失败样本")
    item.add_argument("sample_id")
    item = sub.add_parser("worker", help="领取并处理持久队列中的样本")
    item.add_argument("--limit", type=int, default=1)
    item.add_argument("--allow-host-exec", action="store_true")
    item.add_argument("--dry-run-agents", action="store_true")
    item.add_argument("--live", action="store_true", help="实时显示 worker 中的 Agent CLI 轨迹")
    return parser


def main(argv: list[str] | None = None) -> int:
    configure_console_utf8()
    args = build_parser().parse_args(argv)
    try:
        if args.command == "doctor":
            result = doctor()
        elif args.command == "enqueue":
            result = enqueue_manifests(args.manifests)
        elif args.command == "queue-status":
            result = queue_status()
        elif args.command == "requeue":
            result = requeue(args.sample_id)
        elif args.command == "worker":
            if args.limit < 1:
                raise FactoryError("worker --limit 必须至少为 1")
            result = run_worker(args.limit, args.allow_host_exec, args.dry_run_agents, live=args.live)
        else:
            data = load_json(args.manifest.resolve())
            if args.command == "validate":
                manifest_errors = validate_manifest(data)
                static_source_errors = automated_source_policy_errors(data)
                repository_lease_errors = repository_campaign_lease_errors(data)
                source_errors = static_source_errors + repository_lease_errors
                errors = manifest_errors + source_errors
                result = {
                    "valid": not errors,
                    "errors": errors,
                    "manifest_errors": manifest_errors,
                    "source_policy_errors": source_errors,
                    "repository_lease_errors": repository_lease_errors,
                }
            elif args.command == "repository-lease-verify":
                result = verify_repository_campaign_lease(data)
                if result is None:
                    raise FactoryError("当前 source policy 未启用 repository campaign binding")
            elif args.command == "plan":
                result = plan(data)
            elif args.command == "status":
                result = pipeline_status(data)
            elif args.command == "timing":
                result = regenerate_timing_report(data)
            elif args.command == "evidence":
                result = regenerate_evidence_index(data)
            elif args.command == "prepare":
                result = prepare(data, args.force)
            elif args.command == "attest-source":
                result = refresh_upstream_attestation(data)
            elif args.command == "calibrate":
                result = calibrate(data, args.allow_host_exec)
            elif args.command == "task-agent-prepare":
                result = prepare_task_agent(data)
            elif args.command == "rejected-rerun-prepare":
                result = prepare_rejected_task_agent_rerun(data)
            elif args.command == "policy-reaudit-prepare":
                result = prepare_policy_trajectory_reaudit(data)
            elif args.command == "task-agent-execute":
                result = execute_task_agent(data, args.dry_run, live=args.live)
            elif args.command == "task-agent-collect":
                result = collect_task_agent(data)
            elif args.command == "verify":
                result = verify_run(data, args.allow_host_exec)
            elif args.command == "trajectory-audit":
                result = trajectory_audit(data)
            elif args.command == "controller-review-validate":
                result = validate_controller_review(data)
            elif args.command == "submission-audit":
                result = audit_submission_artifacts(data)
            elif args.command == "publication-prepare":
                result = prepare_github_publication(data)
            elif args.command == "publication-push":
                result = push_github_publication(data)
            elif args.command == "gate":
                result = hard_gate(data)
            elif args.command == "export":
                result = export_sample(data, promote=args.promote)
            elif args.command == "cleanup":
                result = post_delivery_cleanup(data)
            elif args.command == "cleanup-mirror":
                result = exhausted_repository_mirror_cleanup(
                    data,
                    args.mirror,
                    catalog_database=args.catalog_database,
                )
            elif args.command == "pipeline":
                result = full_pipeline(
                    data,
                    args.force,
                    args.allow_host_exec,
                    args.dry_run_agents,
                    live=args.live,
                    resume=args.resume,
                )
            else:
                raise FactoryError(f"未知命令: {args.command}")
        print(json.dumps(result, ensure_ascii=False, indent=2))
        if args.command == "validate" and not result["valid"]:
            return 2
        return 0
    except FactoryError as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False, indent=2), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
