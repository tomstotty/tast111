#!/usr/bin/env python3
"""可移植、无秘密的 Go 数据工厂部署配置。

这个模块刻意不导入 ``factory.py``，也不启动任何外部进程。它只负责：

* 从 JSON 与环境变量合并部署参数；
* 区分原生 Linux、WSL2 与仅用于配置检查的开发宿主；
* 拒绝控制器、状态、运行记录和 Task 工作区之间的危险路径重叠；
* 为部署脚本提供不含凭据的目录初始化、预检和状态信息。

现有流水线尚未消费这些设置；该模块是后续解开 ``factory.py`` 路径硬编码的
独立兼容层，不能被当作已经完成运行时迁移的声明。
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import platform
import re
import shlex
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping


PROJECT_ROOT = Path(__file__).resolve().parent
DEFAULT_PUBLICATION_REMOTE = "git@github.com:Hulalalalalalalalalalala/Go_task.git"
DEFAULT_BRANCH_TEMPLATE = "{task_type}_{library}_{sequence:03d}"
INSTANCE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
GITHUB_SSH_REMOTE = re.compile(
    r"^git@github\.com:[A-Za-z0-9][A-Za-z0-9-]*/"
    r"[A-Za-z0-9][A-Za-z0-9._-]*\.git$"
)
SUPPORTED_RUNTIME_PROFILES = {"linux", "wsl2"}
REQUESTED_RUNTIME_PROFILES = {"auto", *SUPPORTED_RUNTIME_PROFILES}


class SettingsError(RuntimeError):
    """部署配置不完整、不安全或互相矛盾。"""


@dataclass(frozen=True)
class RuntimeProfile:
    requested: str
    detected: str
    effective: str
    supported: bool


@dataclass(frozen=True)
class PathSettings:
    state_root: Path
    runs_root: Path
    workspace_root: Path
    delivery_root: Path
    source_root: Path
    temp_root: Path

    def items(self) -> tuple[tuple[str, Path], ...]:
        return (
            ("state_root", self.state_root),
            ("runs_root", self.runs_root),
            ("workspace_root", self.workspace_root),
            ("delivery_root", self.delivery_root),
            ("source_root", self.source_root),
            ("temp_root", self.temp_root),
        )


@dataclass(frozen=True)
class ConcurrencySettings:
    controller_slots: int = 5
    task_agent_slots: int = 5
    docker_slots: int = 5
    task_agent_launch_cooldown_seconds: int = 0
    relay_request_interval_seconds: int = 0
    job_lease_seconds: int = 180
    job_heartbeat_seconds: int = 30


@dataclass(frozen=True)
class PublicationSettings:
    remote: str = DEFAULT_PUBLICATION_REMOTE
    branch_template: str = DEFAULT_BRANCH_TEMPLATE


@dataclass(frozen=True)
class FactorySettings:
    schema_version: int
    project_root: Path
    config_path: Path | None
    instance_id: str
    runtime: RuntimeProfile
    paths: PathSettings
    concurrency: ConcurrencySettings
    publication: PublicationSettings
    delivery_template: Path | None = None

    def public_dict(self) -> dict[str, Any]:
        """返回可写入部署记录的非秘密配置。"""
        return {
            "schema_version": self.schema_version,
            "config_path": str(self.config_path) if self.config_path else None,
            "project_root": str(self.project_root),
            "deployment": {
                "instance_id": self.instance_id,
                "runtime_profile_requested": self.runtime.requested,
                "runtime_profile_detected": self.runtime.detected,
                "runtime_profile_effective": self.runtime.effective,
                "runtime_supported": self.runtime.supported,
            },
            "paths": {name: str(path) for name, path in self.paths.items()},
            "concurrency": {
                "controller_slots": self.concurrency.controller_slots,
                "task_agent_slots": self.concurrency.task_agent_slots,
                "docker_slots": self.concurrency.docker_slots,
                "task_agent_launch_cooldown_seconds": self.concurrency.task_agent_launch_cooldown_seconds,
                "relay_request_interval_seconds": self.concurrency.relay_request_interval_seconds,
                "job_lease_seconds": self.concurrency.job_lease_seconds,
                "job_heartbeat_seconds": self.concurrency.job_heartbeat_seconds,
            },
            "publication": {
                "remote": self.publication.remote,
                "branch_template": self.publication.branch_template,
            },
        }

    def fingerprint(self) -> str:
        payload = json.dumps(
            self.public_dict(), ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode("utf-8")
        return hashlib.sha256(payload).hexdigest()

    def environment(self) -> dict[str, str]:
        """只渲染允许公开到 service 环境文件的非秘密变量。"""
        values = {
            "GO_FACTORY_INSTANCE_ID": self.instance_id,
            "GO_FACTORY_RUNTIME_PROFILE": self.runtime.requested,
            "GO_FACTORY_STATE_ROOT": str(self.paths.state_root),
            "GO_FACTORY_RUNS_ROOT": str(self.paths.runs_root),
            "GO_FACTORY_RUNS_AGGREGATE_ROOT": str(self.paths.runs_root),
            "GO_FACTORY_WORKSPACE_ROOT": str(self.paths.workspace_root),
            "GO_FACTORY_DELIVERY_ROOT": str(self.paths.delivery_root),
            "GO_FACTORY_SOURCE_ROOT": str(self.paths.source_root),
            "GO_FACTORY_TEMP_ROOT": str(self.paths.temp_root),
            "GO_FACTORY_CONTROLLER_SLOTS": str(self.concurrency.controller_slots),
            "GO_FACTORY_TASK_AGENT_SLOTS": str(self.concurrency.task_agent_slots),
            "GO_FACTORY_DOCKER_SLOTS": str(self.concurrency.docker_slots),
            "GO_FACTORY_TASK_AGENT_LAUNCH_COOLDOWN_SECONDS": str(
                self.concurrency.task_agent_launch_cooldown_seconds
            ),
            "GO_FACTORY_RELAY_REQUEST_INTERVAL_SECONDS": str(
                self.concurrency.relay_request_interval_seconds
            ),
            "GO_FACTORY_JOB_LEASE_SECONDS": str(self.concurrency.job_lease_seconds),
            "GO_FACTORY_JOB_HEARTBEAT_SECONDS": str(self.concurrency.job_heartbeat_seconds),
            "GO_FACTORY_PUBLICATION_REMOTE": self.publication.remote,
        }
        if self.delivery_template is not None:
            values["GO_FACTORY_DELIVERY_TEMPLATE"] = str(self.delivery_template)
        if self.config_path is not None:
            values["GO_FACTORY_CONFIG"] = str(self.config_path)
        return values

    def shell_environment(self) -> str:
        return "\n".join(
            f"export {name}={shlex.quote(value)}"
            for name, value in sorted(self.environment().items())
        ) + "\n"

    def slot_environment(self, slot: int) -> dict[str, str]:
        if slot < 1 or slot > self.concurrency.controller_slots:
            raise SettingsError(
                f"slot 必须在 1 到 {self.concurrency.controller_slots} 之间"
            )
        slot_name = f"{self.instance_id}-slot-{slot:02d}"
        values = self.environment()
        values.update({
            "GO_FACTORY_INSTANCE_ID": slot_name,
            # State, repository catalog and delivery stay shared so uniqueness,
            # rate limits and aggregation have one authority. Mutable task roots
            # are physically separated per controller slot.
            "GO_FACTORY_RUNS_ROOT": str(self.paths.runs_root / slot_name),
            "GO_FACTORY_WORKSPACE_ROOT": str(self.paths.workspace_root / slot_name),
            "GO_FACTORY_TEMP_ROOT": str(self.paths.temp_root / slot_name),
        })
        return values

    def slot_shell_environment(self, slot: int) -> str:
        return "\n".join(
            f"export {name}={shlex.quote(value)}"
            for name, value in sorted(self.slot_environment(slot).items())
        ) + "\n"


def _utc_now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="milliseconds")


def _read_osrelease() -> str:
    try:
        return Path("/proc/sys/kernel/osrelease").read_text(encoding="utf-8").strip()
    except OSError:
        return platform.release()


def detect_runtime_profile(
    environ: Mapping[str, str] | None = None,
    *,
    platform_name: str | None = None,
    osrelease: str | None = None,
) -> str:
    """检测当前宿主；Windows/macOS 只允许离线渲染和测试。"""
    environment = os.environ if environ is None else environ
    system = (platform_name or platform.system()).casefold()
    release = (osrelease if osrelease is not None else _read_osrelease()).casefold()
    if system == "linux":
        if environment.get("WSL_DISTRO_NAME") or "microsoft" in release or "wsl2" in release:
            return "wsl2"
        return "linux"
    if system == "windows":
        return "windows-dev"
    if system == "darwin":
        return "macos-dev"
    return "unsupported"


def _object(value: Any, field: str) -> dict[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise SettingsError(f"{field} 必须是 JSON 对象")
    return value


def _reject_unknown(value: Mapping[str, Any], allowed: set[str], field: str) -> None:
    unknown = sorted(set(value) - allowed)
    if unknown:
        raise SettingsError(f"{field} 含未识别字段: {', '.join(unknown)}")


def _positive_int(value: Any, field: str, default: int) -> int:
    if value is None or value == "":
        return default
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise SettingsError(f"{field} 必须是正整数") from exc
    if parsed < 1 or parsed > 256:
        raise SettingsError(f"{field} 必须在 1 到 256 之间")
    return parsed


def _bounded_positive_int(value: Any, field: str, default: int, maximum: int) -> int:
    if value is None or value == "":
        return default
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise SettingsError(f"{field} 必须是正整数") from exc
    if parsed < 1 or parsed > maximum:
        raise SettingsError(f"{field} 必须在 1 到 {maximum} 之间")
    return parsed


def _bounded_nonnegative_int(value: Any, field: str, default: int, maximum: int) -> int:
    if value is None or value == "":
        return default
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise SettingsError(f"{field} 必须是非负整数") from exc
    if parsed < 0 or parsed > maximum:
        raise SettingsError(f"{field} 必须在 0 到 {maximum} 之间")
    return parsed


def _absolute_path(value: Any, field: str) -> Path:
    if not isinstance(value, str) or not value.strip():
        raise SettingsError(f"{field} 必须是非空绝对路径")
    path = Path(value.strip()).expanduser()
    if not path.is_absolute():
        raise SettingsError(f"{field} 必须是绝对路径: {value}")
    return path.resolve(strict=False)


def _first_environment_value(environment: Mapping[str, str], *names: str) -> str | None:
    for name in names:
        value = environment.get(name)
        if isinstance(value, str) and value.strip():
            return value
    return None


def _default_path_values(environment: Mapping[str, str]) -> dict[str, str]:
    home_value = _first_environment_value(environment, "HOME", "USERPROFILE")
    if home_value is not None:
        home = Path(home_value).expanduser()
    else:
        try:
            home = Path.home()
        except RuntimeError:
            # systemd 的最小环境可能不提供 HOME；完整部署配置会覆盖下面的
            # 默认值，但配置解析本身仍不应因此崩溃。
            home = Path(tempfile.gettempdir()) / "go-data-factory-home"
    state_base = Path(environment.get("XDG_STATE_HOME") or home / ".local" / "state")
    data_base = Path(environment.get("XDG_DATA_HOME") or home / ".local" / "share")
    cache_base = Path(environment.get("XDG_CACHE_HOME") or home / ".cache")
    temp_base = Path(tempfile.gettempdir())
    return {
        "state_root": str(state_base / "go-data-factory" / "control"),
        "runs_root": str(state_base / "go-data-factory" / "runs"),
        "workspace_root": str(data_base / "go-data-factory" / "workspaces"),
        "delivery_root": str(state_base / "go-data-factory" / "delivery"),
        "source_root": str(cache_base / "go-data-factory" / "repositories"),
        "temp_root": str(temp_base / "go-data-factory"),
    }


def _contains_or_equals(parent: Path, child: Path) -> bool:
    return child == parent or parent in child.parents


def validate_path_isolation(paths: PathSettings, project_root: Path = PROJECT_ROOT) -> None:
    """拒绝过宽、代码树内或相互嵌套的部署根目录。"""
    resolved_project = project_root.resolve(strict=False)
    entries = list(paths.items())
    try:
        home = Path.home().resolve(strict=False)
    except RuntimeError:
        home = None
    for name, path in entries:
        anchor = Path(path.anchor)
        if not path.is_absolute() or path == anchor:
            raise SettingsError(f"{name} 禁止使用文件系统根目录")
        if home is not None and path == home:
            raise SettingsError(f"{name} 禁止直接使用用户主目录")
        if _contains_or_equals(resolved_project, path) or _contains_or_equals(path, resolved_project):
            raise SettingsError(f"{name} 必须与 Harness 代码目录完全分离")
    for index, (left_name, left) in enumerate(entries):
        for right_name, right in entries[index + 1 :]:
            if _contains_or_equals(left, right) or _contains_or_equals(right, left):
                raise SettingsError(
                    f"部署路径禁止相等或嵌套: {left_name}={left} / {right_name}={right}"
                )


def _load_config(path: Path | None) -> dict[str, Any]:
    if path is None:
        return {}
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise SettingsError(f"部署配置不存在: {path}") from exc
    except json.JSONDecodeError as exc:
        raise SettingsError(f"部署配置不是合法 JSON: {path}: {exc}") from exc
    if not isinstance(value, dict):
        raise SettingsError("部署配置顶层必须是 JSON 对象")
    return value


def load_settings(
    config_path: str | Path | None = None,
    *,
    environ: Mapping[str, str] | None = None,
    project_root: Path = PROJECT_ROOT,
) -> FactorySettings:
    """加载部署设置；显式参数 > ``GO_FACTORY_CONFIG`` > 内置安全默认值。"""
    environment = dict(os.environ if environ is None else environ)
    raw_config_path = config_path or environment.get("GO_FACTORY_CONFIG")
    resolved_config = (
        Path(raw_config_path).expanduser().resolve(strict=False) if raw_config_path else None
    )
    raw = _load_config(resolved_config)
    _reject_unknown(
        raw,
        {"schema_version", "deployment", "paths", "concurrency", "publication", "delivery"},
        "部署配置",
    )
    schema_version = raw.get("schema_version", 1)
    if schema_version != 1:
        raise SettingsError("deployment schema_version 必须等于 1")

    deployment = _object(raw.get("deployment"), "deployment")
    paths_raw = _object(raw.get("paths"), "paths")
    concurrency_raw = _object(raw.get("concurrency"), "concurrency")
    publication_raw = _object(raw.get("publication"), "publication")
    delivery_raw = _object(raw.get("delivery"), "delivery")
    _reject_unknown(deployment, {"instance_id", "runtime_profile"}, "deployment")
    _reject_unknown(
        paths_raw,
        {"state_root", "runs_root", "workspace_root", "delivery_root", "source_root", "temp_root"},
        "paths",
    )
    _reject_unknown(
        concurrency_raw,
        {
            "controller_slots", "task_agent_slots", "docker_slots",
            "task_agent_launch_cooldown_seconds", "relay_request_interval_seconds",
            "job_lease_seconds",
            "job_heartbeat_seconds",
        },
        "concurrency",
    )
    _reject_unknown(publication_raw, {"remote", "branch_template"}, "publication")
    _reject_unknown(delivery_raw, {"template"}, "delivery")

    instance_id = str(
        _first_environment_value(environment, "GO_FACTORY_INSTANCE_ID", "INSTANCE_ID")
        or deployment.get("instance_id")
        or "local"
    ).strip()
    if INSTANCE_ID.fullmatch(instance_id) is None:
        raise SettingsError("deployment.instance_id 只能使用安全的字母、数字、点、横线和下划线")

    detected = detect_runtime_profile(environment)
    requested = str(
        _first_environment_value(environment, "GO_FACTORY_RUNTIME_PROFILE", "RUNTIME_PROFILE")
        or deployment.get("runtime_profile")
        or "auto"
    ).strip().casefold()
    if requested not in REQUESTED_RUNTIME_PROFILES:
        raise SettingsError("deployment.runtime_profile 只能是 auto、linux 或 wsl2")
    effective = detected if requested == "auto" else requested
    runtime = RuntimeProfile(
        requested=requested,
        detected=detected,
        effective=effective,
        supported=effective in SUPPORTED_RUNTIME_PROFILES and effective == detected,
    )

    values = _default_path_values(environment)
    values.update({key: value for key, value in paths_raw.items() if value is not None})
    for key, env_names in {
        "state_root": ("GO_FACTORY_STATE_ROOT", "STATE_ROOT"),
        "runs_root": ("GO_FACTORY_RUNS_ROOT", "RUNS_ROOT"),
        "workspace_root": ("GO_FACTORY_WORKSPACE_ROOT", "WORKSPACE_ROOT"),
        "delivery_root": ("GO_FACTORY_DELIVERY_ROOT", "DELIVERY_ROOT"),
        "source_root": ("GO_FACTORY_SOURCE_ROOT", "SOURCE_ROOT"),
        "temp_root": ("GO_FACTORY_TEMP_ROOT", "TEMP_ROOT"),
    }.items():
        overridden = _first_environment_value(environment, *env_names)
        if overridden is not None:
            values[key] = overridden
    paths = PathSettings(
        **{name: _absolute_path(value, f"paths.{name}") for name, value in values.items()}
    )
    validate_path_isolation(paths, project_root)

    controller_slots = _positive_int(
        environment.get("GO_FACTORY_CONTROLLER_SLOTS", concurrency_raw.get("controller_slots")),
        "concurrency.controller_slots",
        5,
    )
    task_agent_slots = _positive_int(
        environment.get("GO_FACTORY_TASK_AGENT_SLOTS", concurrency_raw.get("task_agent_slots")),
        "concurrency.task_agent_slots",
        5,
    )
    docker_slots = _positive_int(
        environment.get("GO_FACTORY_DOCKER_SLOTS", concurrency_raw.get("docker_slots")),
        "concurrency.docker_slots",
        5,
    )
    task_agent_launch_cooldown_seconds = _bounded_nonnegative_int(
        environment.get(
            "GO_FACTORY_TASK_AGENT_LAUNCH_COOLDOWN_SECONDS",
            concurrency_raw.get("task_agent_launch_cooldown_seconds"),
        ),
        "concurrency.task_agent_launch_cooldown_seconds",
        0,
        3600,
    )
    relay_request_interval_seconds = _bounded_nonnegative_int(
        environment.get(
            "GO_FACTORY_RELAY_REQUEST_INTERVAL_SECONDS",
            concurrency_raw.get("relay_request_interval_seconds"),
        ),
        "concurrency.relay_request_interval_seconds",
        0,
        120,
    )
    job_lease_seconds = _positive_int(
        environment.get("GO_FACTORY_JOB_LEASE_SECONDS", concurrency_raw.get("job_lease_seconds")),
        "concurrency.job_lease_seconds",
        180,
    )
    job_heartbeat_seconds = _positive_int(
        environment.get(
            "GO_FACTORY_JOB_HEARTBEAT_SECONDS",
            concurrency_raw.get("job_heartbeat_seconds"),
        ),
        "concurrency.job_heartbeat_seconds",
        30,
    )
    if task_agent_slots > controller_slots:
        raise SettingsError("task_agent_slots 不能大于 controller_slots")
    if job_heartbeat_seconds >= job_lease_seconds / 2:
        raise SettingsError("job_heartbeat_seconds 必须小于 job_lease_seconds 的一半")
    concurrency = ConcurrencySettings(
        controller_slots,
        task_agent_slots,
        docker_slots,
        task_agent_launch_cooldown_seconds,
        relay_request_interval_seconds,
        job_lease_seconds,
        job_heartbeat_seconds,
    )

    remote = str(
        environment.get("GO_FACTORY_PUBLICATION_REMOTE")
        or publication_raw.get("remote")
        or DEFAULT_PUBLICATION_REMOTE
    ).strip()
    if GITHUB_SSH_REMOTE.fullmatch(remote) is None:
        raise SettingsError("publication.remote 必须是规范的 GitHub SSH 仓库地址")
    branch_template = str(
        publication_raw.get("branch_template") or DEFAULT_BRANCH_TEMPLATE
    ).strip()
    if branch_template != DEFAULT_BRANCH_TEMPLATE:
        raise SettingsError(
            "publication.branch_template 必须固定为 {task_type}_{library}_{sequence:03d}"
        )

    delivery_template_value = (
        environment.get("GO_FACTORY_DELIVERY_TEMPLATE") or delivery_raw.get("template")
    )
    delivery_template = (
        _absolute_path(delivery_template_value, "delivery.template")
        if delivery_template_value
        else None
    )

    return FactorySettings(
        schema_version=1,
        project_root=project_root.resolve(strict=False),
        config_path=resolved_config,
        instance_id=instance_id,
        runtime=runtime,
        paths=paths,
        concurrency=concurrency,
        publication=PublicationSettings(remote, branch_template),
        delivery_template=delivery_template,
    )


def _nearest_existing_parent(path: Path) -> Path | None:
    current = path
    while current != Path(current.anchor):
        if current.exists():
            return current
        current = current.parent
    return current if current.exists() else None


def deployment_marker_path(settings: FactorySettings) -> Path:
    return settings.paths.state_root / "deployments" / f"{settings.instance_id}.json"


def initialize_directories(settings: FactorySettings) -> dict[str, Any]:
    """只创建配置声明的根目录与非秘密部署标记。"""
    validate_path_isolation(settings.paths, settings.project_root)
    created: list[str] = []
    for name, path in settings.paths.items():
        if path.exists() and (not path.is_dir() or path.is_symlink()):
            raise SettingsError(f"{name} 已存在但不是普通目录: {path}")
        if not path.exists():
            path.mkdir(parents=True, mode=0o700)
            created.append(name)
        if os.name != "nt":
            path.chmod(0o700)
    marker_path = deployment_marker_path(settings)
    marker_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    slot_environment_files: list[str] = []
    for slot in range(1, settings.concurrency.controller_slots + 1):
        values = settings.slot_environment(slot)
        for key in ("GO_FACTORY_RUNS_ROOT", "GO_FACTORY_WORKSPACE_ROOT", "GO_FACTORY_TEMP_ROOT"):
            slot_root = Path(values[key])
            slot_root.mkdir(parents=True, exist_ok=True, mode=0o700)
            if os.name != "nt":
                slot_root.chmod(0o700)
        slot_path = marker_path.parent / f"{values['GO_FACTORY_INSTANCE_ID']}.env"
        slot_temp = slot_path.with_suffix(slot_path.suffix + ".tmp")
        slot_temp.write_text(settings.slot_shell_environment(slot), encoding="utf-8")
        slot_temp.replace(slot_path)
        if os.name != "nt":
            slot_path.chmod(0o600)
        slot_environment_files.append(str(slot_path))
    marker = {
        "schema_version": 1,
        "instance_id": settings.instance_id,
        "initialized_at": _utc_now(),
        "settings_sha256": settings.fingerprint(),
        "runtime_profile": settings.runtime.effective,
        "runtime_supported_on_this_host": settings.runtime.supported,
        "controller_slots": settings.concurrency.controller_slots,
        "task_agent_slots": settings.concurrency.task_agent_slots,
        "docker_slots": settings.concurrency.docker_slots,
        "relay_request_interval_seconds": settings.concurrency.relay_request_interval_seconds,
        "created_roots": created,
        "slot_environment_files": slot_environment_files,
        "model_invocations": 0,
    }
    temporary = marker_path.with_suffix(marker_path.suffix + ".tmp")
    temporary.write_text(json.dumps(marker, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(marker_path)
    return {
        "ok": True,
        "marker": str(marker_path),
        "slot_environment_files": slot_environment_files,
        "deployment": marker,
    }


def preflight_report(
    settings: FactorySettings,
    *,
    executable_finder: Callable[[str], str | None] = shutil.which,
) -> dict[str, Any]:
    """执行无子进程、无网络、无模型调用的部署能力检查。"""
    tools = {
        name: executable_finder(name)
        for name in ("python3", "git", "docker", "bwrap", "codex", "node")
    }
    roots: dict[str, Any] = {}
    for name, path in settings.paths.items():
        ancestor = _nearest_existing_parent(path)
        roots[name] = {
            "path": str(path),
            "exists": path.is_dir() and not path.is_symlink(),
            "creatable": bool(
                ancestor
                and ancestor.is_dir()
                and not ancestor.is_symlink()
                and os.access(ancestor, os.W_OK | os.X_OK)
            ),
        }
    tools_ready = all(tools.values())
    roots_ready = all(item["exists"] or item["creatable"] for item in roots.values())
    return {
        "ok": settings.runtime.supported and tools_ready and roots_ready,
        "checked_at": _utc_now(),
        "instance_id": settings.instance_id,
        "settings_sha256": settings.fingerprint(),
        "runtime": {
            "requested": settings.runtime.requested,
            "detected": settings.runtime.detected,
            "effective": settings.runtime.effective,
            "supported": settings.runtime.supported,
        },
        "tools": tools,
        "roots": roots,
        "concurrency": {
            "controller_slots": settings.concurrency.controller_slots,
            "task_agent_slots": settings.concurrency.task_agent_slots,
            "docker_slots": settings.concurrency.docker_slots,
            "relay_request_interval_seconds": settings.concurrency.relay_request_interval_seconds,
        },
        "model_invocations": 0,
    }


def deployment_status(settings: FactorySettings) -> dict[str, Any]:
    marker_path = deployment_marker_path(settings)
    marker: dict[str, Any] | None = None
    marker_error: str | None = None
    if marker_path.is_file() and not marker_path.is_symlink():
        try:
            parsed = json.loads(marker_path.read_text(encoding="utf-8"))
            marker = parsed if isinstance(parsed, dict) else None
        except (OSError, json.JSONDecodeError) as exc:
            marker_error = str(exc)
    roots = {
        name: {
            "path": str(path),
            "ready": path.is_dir() and not path.is_symlink(),
        }
        for name, path in settings.paths.items()
    }
    marker_matches = bool(
        marker
        and marker.get("instance_id") == settings.instance_id
        and marker.get("settings_sha256") == settings.fingerprint()
        and marker.get("model_invocations") == 0
    )
    return {
        "ok": marker_matches and all(item["ready"] for item in roots.values()),
        "instance_id": settings.instance_id,
        "settings_sha256": settings.fingerprint(),
        "marker": str(marker_path),
        "marker_present": marker is not None,
        "marker_matches": marker_matches,
        "marker_error": marker_error,
        "roots": roots,
        "desired_controller_slots": settings.concurrency.controller_slots,
        "desired_task_agent_slots": settings.concurrency.task_agent_slots,
        "processes_started_by_deploy_skeleton": 0,
        "model_invocations": 0,
    }
