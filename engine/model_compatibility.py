"""Pinned, offline Codex client compatibility metadata.

This module describes deterministic Codex CLI behavior.  It deliberately does
not infer provider capabilities beyond the separately recorded relay model id
and context length.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any


PINNED_CODEX_VERSION = "codex-cli 0.147.0"
PINNED_CODEX_SHA256 = "cb0a15567e9a60a5820d54b0f6ae86d504dc3805c1eab21a47f70e3eb7b73a40"
PINNED_MODEL = "model_hub/glm-52-coding"
PINNED_PROMPT_PREFIX = b"You are a coding agent running in the Codex CLI, a terminal-based coding assistant"
PINNED_PROMPT_BYTES = 20_903
PINNED_PROMPT_SHA256 = "ac8ae107a0d72fe3476b430afb161ea4e67da2e446d778aefc44828160559807"
PINNED_PROMPT_BINARY_OCCURRENCES = 2
PROJECT_INSTRUCTIONS_DERIVATION = "controller_project_task_v8_from_pinned_fallback"
PROJECT_INSTRUCTIONS_TEMPLATE = """Work only in the current Go project and complete the requested change precisely.

- Absolute command rule: never use `tail`, a pipe, output redirection, `2>&1`, or a compound shell command for any test. The shell already captures complete output; never shorten it. Every test invocation must be one standalone command beginning with `go test`. For a temporary reproduction, use `go test -C /tmp/... ... -count=1`. Do not send any message before the final response; call tools directly.
- The current directory is already the project root. Start with one targeted `rg` command that prints all relevant implementation context. Use repository-relative paths and read each needed project file at most once before editing. Do not inventory the project or repeat unchanged content.
- The project directory structure and tests are intentionally read-only, while existing non-test Go implementation files are writable in place. Do not probe permissions, users, mounts, environment, filesystem roots or dot-directories. Do not access `/home`, `/root`, `/mnt` or `/cache`; use `/tmp` only for a disposable reproduction.
- Establish one direct failing reproduction derived from the reported behavior without changing project tests. Create its temporary setup in a separate command, then invoke `go test -C /tmp/... ... -count=1` as its own complete tool command and preserve the real nonzero exit status.
- Once the visible code explains the failure, stop investigating. Make exactly one source edit by invoking the built-in virtual patch as one standalone `apply_patch` heredoc in the current directory with repository-relative paths. Do not probe for that command, create a patch file, or fall back to Python, sed, perl or another editor.
- After the edit, rerun the exact same standalone reproduction command and then invoke `go test ./... -count=1` as another standalone tool command. Do not reread project files or make another edit. After both direct validations succeed, provide one concise Chinese final response.
"""
PROJECT_INSTRUCTIONS_SHA256 = "d6ec0236dd3dc5b5a948f62c70e3ef140cc880596dc0f5003ad7b06171f901f4"


class CompatibilityError(RuntimeError):
    pass


def canonical_json_bytes(value: Any) -> bytes:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


def fingerprint(value: Any) -> str:
    return hashlib.sha256(canonical_json_bytes(value)).hexdigest()


def extract_pinned_base_instructions(codex_path: Path) -> str:
    """Extract the exact v0.147 fallback prompt from the hash-pinned binary."""
    binary = codex_path.read_bytes()
    if hashlib.sha256(binary).hexdigest() != PINNED_CODEX_SHA256:
        raise CompatibilityError("Codex executable does not match the pinned SHA-256")
    offsets: list[int] = []
    start = 0
    while True:
        offset = binary.find(PINNED_PROMPT_PREFIX, start)
        if offset < 0:
            break
        offsets.append(offset)
        start = offset + 1
    if len(offsets) != PINNED_PROMPT_BINARY_OCCURRENCES:
        raise CompatibilityError("Pinned fallback prompt occurrence count changed")
    copies = [binary[offset:offset + PINNED_PROMPT_BYTES] for offset in offsets]
    if any(hashlib.sha256(item).hexdigest() != PINNED_PROMPT_SHA256 for item in copies):
        raise CompatibilityError("Pinned fallback prompt bytes do not match their SHA-256")
    if any(item != copies[0] for item in copies[1:]):
        raise CompatibilityError("Pinned fallback prompt copies are not identical")
    try:
        return copies[0].decode("utf-8")
    except UnicodeDecodeError as exc:
        raise CompatibilityError("Pinned fallback prompt is not UTF-8") from exc


def derive_pinned_project_instructions(base_instructions: str) -> str:
    """Return controller-owned task instructions derived from the pinned fallback.

    The source prompt and the derived text have independent hashes so the local
    task policy cannot be mistaken for provider-supplied model metadata.
    """
    if hashlib.sha256(base_instructions.encode("utf-8")).hexdigest() != PINNED_PROMPT_SHA256:
        raise CompatibilityError("Base instructions do not match the pinned prompt")
    if (
        hashlib.sha256(PROJECT_INSTRUCTIONS_TEMPLATE.encode("utf-8")).hexdigest()
        != PROJECT_INSTRUCTIONS_SHA256
    ):
        raise CompatibilityError("Derived project instructions do not match their SHA-256")
    return PROJECT_INSTRUCTIONS_TEMPLATE


def pinned_model_entry(base_instructions: str) -> dict[str, Any]:
    """Build the compatibility entry from v0.147 fallback client defaults.

    The relay observation narrows both context fields to 128000 and input is
    conservatively limited to text.  All optional tools remain disabled.
    """
    project_instructions = derive_pinned_project_instructions(base_instructions)
    return {
        "slug": PINNED_MODEL,
        "display_name": PINNED_MODEL,
        "description": None,
        "default_reasoning_level": None,
        "supported_reasoning_levels": [],
        "shell_type": "default",
        "visibility": "none",
        "supported_in_api": True,
        "priority": 99,
        "additional_speed_tiers": [],
        "service_tiers": [],
        "default_service_tier": None,
        "availability_nux": None,
        "upgrade": None,
        "model_messages": {
            "instructions_template": project_instructions,
            "instructions_variables": None,
            "approvals": None,
            "collaboration_modes": None,
            "auto_review": None,
            "permissions": None,
            "token_budget": None,
        },
        "include_skills_usage_instructions": False,
        "include_plugin_usage_instructions": False,
        "include_apps_usage_instructions": False,
        "supports_reasoning_summary_parameter": True,
        "default_reasoning_summary": "auto",
        "support_verbosity": False,
        "default_verbosity": None,
        "apply_patch_tool_type": None,
        "web_search_tool_type": "text",
        "truncation_policy": {"mode": "bytes", "limit": 50_000},
        "supports_parallel_tool_calls": False,
        "supports_image_detail_original": False,
        "context_window": 128_000,
        "max_context_window": 128_000,
        "auto_compact_token_limit": None,
        "comp_hash": None,
        "effective_context_window_percent": 95,
        "experimental_supported_tools": [],
        "input_modalities": ["text"],
        "supports_search_tool": False,
        "use_responses_lite": False,
        "auto_review_model_override": None,
        "model_specialty": None,
        "tool_mode": None,
        "multi_agent_version": None,
    }


def pinned_catalog(codex_path: Path) -> dict[str, Any]:
    return {"models": [pinned_model_entry(extract_pinned_base_instructions(codex_path))]}


def compatibility_provenance(
    *,
    catalog: dict[str, Any],
    relay_record: dict[str, Any],
) -> dict[str, Any]:
    models = catalog.get("models")
    if not isinstance(models, list) or len(models) != 1 or not isinstance(models[0], dict):
        raise CompatibilityError("Compatibility catalog must contain exactly one model")
    return {
        "schema_version": 2,
        "profile_kind": "codex_client_compatibility_behavior",
        "provider_capability_claim": False,
        "codex_version": PINNED_CODEX_VERSION,
        "codex_sha256": PINNED_CODEX_SHA256,
        "model": PINNED_MODEL,
        "prompt_sha256": PINNED_PROMPT_SHA256,
        "project_instructions_derivation": PROJECT_INSTRUCTIONS_DERIVATION,
        "project_instructions_sha256": PROJECT_INSTRUCTIONS_SHA256,
        "relay_record_sha256": fingerprint(relay_record),
        "entry_sha256": fingerprint(models[0]),
        "catalog_sha256": fingerprint(catalog),
    }
