"""Validated, self-contained Windows v2 instance configuration."""

from __future__ import annotations

import json
import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping


class InstanceError(RuntimeError):
    """The instance root is incomplete, linked, or internally inconsistent."""


SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
SHA256 = re.compile(r"^[0-9a-f]{64}$")


def _is_link_or_reparse(path: Path) -> bool:
    info = path.lstat()
    attributes = getattr(info, "st_file_attributes", 0)
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    return stat.S_ISLNK(info.st_mode) or bool(attributes & reparse_flag)


def _require_root(path: Path | str) -> Path:
    root = Path(os.path.abspath(path))
    if not root.is_dir() or _is_link_or_reparse(root):
        raise InstanceError("InstanceRoot 必须是普通目录")
    return root.resolve(strict=True)


def _inside(root: Path, relative: Any, field: str, *, kind: str) -> Path:
    if not isinstance(relative, str) or not relative.strip() or Path(relative).is_absolute():
        raise InstanceError(f"{field} 必须是实例内相对路径")
    candidate = Path(os.path.abspath(root / relative))
    try:
        candidate.relative_to(root)
    except ValueError as exc:
        raise InstanceError(f"{field} 越出 InstanceRoot") from exc
    if kind == "directory":
        if not candidate.is_dir() or _is_link_or_reparse(candidate):
            raise InstanceError(f"{field} 目录不存在或是链接/重解析点")
    elif kind == "file":
        if not candidate.is_file() or candidate.is_symlink() or _is_link_or_reparse(candidate):
            raise InstanceError(f"{field} 文件不存在或不是普通文件")
    elif kind == "optional-file":
        if candidate.exists() and (
            not candidate.is_file() or candidate.is_symlink() or _is_link_or_reparse(candidate)
        ):
            raise InstanceError(f"{field} 不是普通文件")
    return candidate.resolve(strict=kind in {"directory", "file"})


def _mapping(value: Any, field: str) -> Mapping[str, Any]:
    if not isinstance(value, dict):
        raise InstanceError(f"{field} 必须是对象")
    return value


@dataclass(frozen=True)
class InstancePaths:
    assignment_root: Path
    state_root: Path
    source_root: Path
    work_root: Path
    cache_root: Path
    temp_root: Path
    delivery_root: Path


@dataclass(frozen=True)
class InstanceConfig:
    root: Path
    instance_id: str
    paths: InstancePaths
    assignment_file: Path
    assignment_sha256: str
    delivery_template: Path
    delivery_builder: Path
    publication_remote: str
    cli_credential_environment_variable: str
    node_executable: str
    artifact_tool_node_modules: str
    cli_profile_root: Path
    codex_home: Path


def load_instance(path: Path | str) -> InstanceConfig:
    root = _require_root(path)
    config_path = root / "instance.json"
    if not config_path.is_file() or config_path.is_symlink():
        raise InstanceError("实例缺少普通 instance.json")
    try:
        value = json.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise InstanceError("instance.json 不是 UTF-8 JSON") from exc
    if not isinstance(value, dict) or value.get("schema_version") != 2:
        raise InstanceError("instance.json schema_version 必须是 2")
    if value.get("platform") != "windows-native":
        raise InstanceError("实例必须是 windows-native")
    instance_id = str(value.get("instance_id") or "")
    if not SAFE_ID.fullmatch(instance_id):
        raise InstanceError("instance_id 非法")
    paths_value = _mapping(value.get("paths"), "paths")
    resolved = {
        name: _inside(root, paths_value.get(name), f"paths.{name}", kind="directory")
        for name in (
            "assignment_root", "state_root", "source_root", "work_root", "cache_root",
            "temp_root", "delivery_root",
        )
    }
    values = list(resolved.values())
    if len(set(values)) != len(values):
        raise InstanceError("七个运行目录必须不同")
    for left, first in enumerate(values):
        for second in values[left + 1:]:
            if first in second.parents or second in first.parents:
                raise InstanceError("七个运行目录不得互相嵌套")
    files = _mapping(value.get("files"), "files")
    assignment_file = _inside(root, files.get("assignments"), "files.assignments", kind="file")
    assignment_sha = str(files.get("assignments_sha256") or "")
    if not SHA256.fullmatch(assignment_sha):
        raise InstanceError("files.assignments_sha256 缺失或非法")
    template = _inside(
        root, files.get("delivery_template"), "files.delivery_template", kind="file"
    )
    builder = _inside(
        root, files.get("delivery_builder"), "files.delivery_builder", kind="file"
    )
    publication = _mapping(value.get("publication"), "publication")
    remote = str(publication.get("remote") or "").strip()
    if not remote or "\r" in remote or "\n" in remote:
        raise InstanceError("publication.remote 必须是单行非空地址")
    credentials = _mapping(value.get("credentials"), "credentials")
    credential = str(credentials.get("cli_environment_variable") or "")
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", credential):
        raise InstanceError("CLI 凭据环境变量名非法")
    runtime = _mapping(value.get("runtime"), "runtime")
    node_executable = str(runtime.get("node_executable") or "node").strip()
    node_modules = str(runtime.get("artifact_tool_node_modules") or "").strip()
    if not node_executable or not node_modules:
        raise InstanceError("runtime 必须冻结 node_executable 与 artifact_tool_node_modules")
    cli_profile_root = _inside(root, "cli-profile", "cli_profile_root", kind="directory")
    codex_home = _inside(root, "cli-profile/.codex", "codex_home", kind="directory")
    config_toml = codex_home / "config.toml"
    if not config_toml.is_file() or config_toml.is_symlink() or _is_link_or_reparse(config_toml):
        raise InstanceError("独立 Codex profile 缺少普通 config.toml")
    try:
        codex_config_text = config_toml.read_text(encoding="utf-8")
    except OSError as exc:
        raise InstanceError("独立 Codex profile 的 config.toml 不可读") from exc
    required_isolation = {
        "include_apps_instructions = false",
        "include_collaboration_mode_instructions = false",
        "[skills]",
        "include_instructions = false",
        "[skills.bundled]",
        "[orchestrator.skills]",
        "[orchestrator.mcp]",
        "enabled = false",
    }
    if not required_isolation.issubset(set(codex_config_text.splitlines())):
        raise InstanceError("独立 Codex profile 未关闭 Skills/Apps/协作上下文注入")
    for forbidden in (codex_home / "skills", cli_profile_root / ".agents"):
        if forbidden.exists():
            raise InstanceError("Task Agent 的独立 profile 不得包含 Skills")
    return InstanceConfig(
        root=root,
        instance_id=instance_id,
        paths=InstancePaths(**resolved),
        assignment_file=assignment_file,
        assignment_sha256=assignment_sha,
        delivery_template=template,
        delivery_builder=builder,
        publication_remote=remote,
        cli_credential_environment_variable=credential,
        node_executable=node_executable,
        artifact_tool_node_modules=node_modules,
        cli_profile_root=cli_profile_root,
        codex_home=codex_home,
    )


__all__ = ["InstanceConfig", "InstanceError", "InstancePaths", "load_instance"]
