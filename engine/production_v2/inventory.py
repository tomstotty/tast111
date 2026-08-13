"""预定义题库与静态会话分配。

v2 不使用数据库，也不在运行时抢共享队列。``catalog.json`` 只由离线单写者规划程序
更新；用户完成静态分配后，每套代码副本只带走自己的 assignment，实际工作流状态
写在该副本的题目目录中。
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import re
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any


class InventoryError(RuntimeError):
    """题库文件、唯一性或静态分配不满足约定。"""


SHA40 = re.compile(r"^[0-9a-f]{40}$")
SHA256 = re.compile(r"^[0-9a-f]{64}$")
SAFE_CONTROLLER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
SPDX_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.+-]{0,63}$")
TASK_STATES = {"empty", "researched", "assigned"}
DEFAULT_AUTHORING_POLICY = (
    Path(__file__).resolve().parents[1]
    / "config"
    / "windows-offline-authoring-policy.json"
)


def utc_now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="milliseconds")


def canonical_repo(value: str) -> str:
    repo = value.strip().removesuffix(".git").rstrip("/")
    match = re.fullmatch(r"https://github\.com/([^/]+)/([^/]+)", repo, re.IGNORECASE)
    if not match:
        raise InventoryError("repository 必须是规范 GitHub HTTPS URL")
    return f"https://github.com/{match.group(1).casefold()}/{match.group(2).casefold()}"


def _controller(value: str) -> str:
    controller = value.strip()
    if not SAFE_CONTROLLER.fullmatch(controller):
        raise InventoryError("controller 只能包含字母、数字、点、下划线和连字符")
    return controller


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


def _load_manifest(path: Path) -> dict[str, Any]:
    if not path.is_file() or path.is_symlink():
        raise InventoryError(f"缺少普通 manifest 文件: {path}")
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise InventoryError(f"无法读取 manifest: {exc}") from exc
    if not isinstance(value, dict) or value.get("schema_version") != 1:
        raise InventoryError("catalog-manifest.json 结构不合法")
    return value


@dataclass(frozen=True)
class TaskSlot:
    task_id: str
    sequence: int
    status: str
    repository: str | None
    base_commit: str | None
    fix_commit: str | None
    assigned_controller: str | None
    task_type: str | None
    bug_category: str | None
    repeat: int | None


@dataclass(frozen=True)
class OfflineAuthoringPolicy:
    """离线选题使用的仓库历史与许可证边界。"""

    sha256: str
    excluded_repository_owners: frozenset[str]
    excluded_repositories: frozenset[str]
    excluded_commits: frozenset[tuple[str, str]]
    approved_license_spdx: frozenset[str]


def load_authoring_policy(
    path: Path | str = DEFAULT_AUTHORING_POLICY,
) -> OfflineAuthoringPolicy:
    source = Path(path)
    if not source.is_file() or source.is_symlink():
        raise InventoryError(f"离线出题策略必须是普通 JSON 文件: {source}")
    raw = source.read_bytes()
    try:
        value = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise InventoryError(f"离线出题策略不是 UTF-8 JSON: {source}") from exc
    allowed = {
        "schema_version", "kind", "target_os", "excluded_repository_owners",
        "excluded_repositories", "excluded_commits", "approved_license_spdx",
    }
    if (
        not isinstance(value, dict)
        or value.get("schema_version") != 1
        or value.get("kind") != "windows_offline_authoring_policy"
        or value.get("target_os") != "windows"
        or set(value) != allowed
    ):
        raise InventoryError("离线出题策略结构不合法")
    owners_value = value["excluded_repository_owners"]
    repositories_value = value["excluded_repositories"]
    commits_value = value["excluded_commits"]
    licenses_value = value["approved_license_spdx"]
    if not all(isinstance(item, list) for item in (
        owners_value, repositories_value, commits_value, licenses_value,
    )):
        raise InventoryError("离线出题策略清单必须是数组")
    owners = tuple(str(item).strip().casefold() for item in owners_value)
    if any(not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,38})", item) for item in owners):
        raise InventoryError("离线出题策略含非法 GitHub owner")
    repositories = tuple(canonical_repo(str(item)) for item in repositories_value)
    commits: list[tuple[str, str]] = []
    for item in commits_value:
        if not isinstance(item, dict) or set(item) != {"repository", "commit"}:
            raise InventoryError("离线出题策略 excluded_commits 结构不合法")
        repository = canonical_repo(str(item.get("repository") or ""))
        commit = str(item.get("commit") or "")
        if not SHA40.fullmatch(commit):
            raise InventoryError("离线出题策略含非法 commit SHA")
        commits.append((repository, commit))
    licenses = tuple(str(item).strip() for item in licenses_value)
    if not licenses or any(not SPDX_ID.fullmatch(item) for item in licenses):
        raise InventoryError("离线出题策略含非法 SPDX 标识")
    for name, items in (
        ("owner", owners), ("repository", repositories),
        ("commit", commits), ("license", licenses),
    ):
        if len(set(items)) != len(items):
            raise InventoryError(f"离线出题策略含重复 {name}")
    return OfflineAuthoringPolicy(
        sha256=hashlib.sha256(raw).hexdigest(),
        excluded_repository_owners=frozenset(owners),
        excluded_repositories=frozenset(repositories),
        excluded_commits=frozenset(commits),
        approved_license_spdx=frozenset(licenses),
    )


def evaluate_authoring_candidate(
    *,
    repository: str,
    base_commit: str,
    fix_commit: str,
    license_spdx: str,
    license_evidence_sha256: str,
    policy: OfflineAuthoringPolicy,
) -> dict[str, Any]:
    """按冻结策略生成可随候选一起保存的确定性离线决定。"""

    repo = canonical_repo(repository)
    if not SHA40.fullmatch(base_commit) or not SHA40.fullmatch(fix_commit):
        raise InventoryError("离线出题决定必须绑定完整 C/D SHA")
    if not SPDX_ID.fullmatch(license_spdx):
        raise InventoryError("离线出题决定缺少有效 SPDX 标识")
    if not SHA256.fullmatch(license_evidence_sha256):
        raise InventoryError("许可证证据 SHA256 非法")
    owner = repo.removeprefix("https://github.com/").split("/", 1)[0]
    findings: list[str] = []
    if owner in policy.excluded_repository_owners:
        findings.append("repository_owner_already_used")
    if repo in policy.excluded_repositories:
        findings.append("repository_already_used")
    if (repo, base_commit) in policy.excluded_commits:
        findings.append("base_commit_already_used")
    if (repo, fix_commit) in policy.excluded_commits:
        findings.append("fix_commit_already_used")
    if license_spdx not in policy.approved_license_spdx:
        findings.append("license_not_approved")
    eligible = not findings
    return {
        "schema_version": 1,
        "kind": "windows_offline_authoring_decision",
        "target_os": "windows",
        "decision": "accepted" if eligible else "rejected",
        "eligible": eligible,
        "candidate": {
            "repository": repo,
            "base_commit": base_commit,
            "fix_commit": fix_commit,
        },
        "license_spdx": license_spdx,
        "license_evidence_sha256": license_evidence_sha256,
        "finding_codes": findings,
        "policy_sha256": policy.sha256,
    }


class TaskInventory:
    """单文件题库规划器。

    ``catalog.json`` 只在预定义和人工分配阶段更新。生产 worker 不从这里抢任务，
    因而四个会话运行时没有共享数据库或排队点。
    """

    def __init__(
        self,
        root: Path | str,
        *,
        authoring_policy_path: Path | str = DEFAULT_AUTHORING_POLICY,
    ):
        self.root = Path(root)
        self.catalog_path = self.root / "catalog.json"
        self.manifest_path = self.root / "catalog-manifest.json"
        self.assignments_root = self.root / "assignments"
        self.authoring_policy = load_authoring_policy(authoring_policy_path)

    def initialize(self, capacity: int = 1000) -> dict[str, Any]:
        if capacity < 1 or capacity > 100_000:
            raise InventoryError("capacity 必须在 1..100000")
        self.root.mkdir(parents=True, exist_ok=True)
        if self.catalog_path.exists():
            catalog = self._load()
            if catalog["capacity"] != capacity:
                raise InventoryError(
                    f"题库已按 capacity={catalog['capacity']} 初始化，禁止静默改成 {capacity}"
                )
            return {
                "catalog": str(self.catalog_path),
                "capacity": capacity,
                "created": False,
            }
        now = utc_now()
        slots = [
            {
                "task_id": f"go-task-{sequence:04d}",
                "sequence": sequence,
                "status": "empty",
                "repository": None,
                "base_commit": None,
                "fix_commit": None,
                "parent_count": None,
                "assigned_controller": None,
                "task_type": None,
                "bug_category": None,
                "repeat": None,
                "title": None,
                "evidence": {},
                "created_at": now,
                "updated_at": now,
            }
            for sequence in range(1, capacity + 1)
        ]
        _atomic_json(self.catalog_path, {
            "schema_version": 1,
            "capacity": capacity,
            "revision": 1,
            "frozen": False,
            "platform": "windows",
            "updated_at": now,
            "slots": slots,
        })
        return {"catalog": str(self.catalog_path), "capacity": capacity, "created": True}

    def register_candidate(
        self,
        *,
        repository: str,
        base_commit: str,
        fix_commit: str,
        parent_count: int,
        title: str,
        task_type: str,
        bug_category: str,
        repeat: int,
        evidence: dict[str, Any] | None = None,
    ) -> TaskSlot:
        repo = canonical_repo(repository)
        if not SHA40.fullmatch(base_commit) or not SHA40.fullmatch(fix_commit):
            raise InventoryError("base_commit 与 fix_commit 必须是 40 位小写 SHA")
        if base_commit == fix_commit:
            raise InventoryError("base_commit 与 fix_commit 不能相同")
        if parent_count != 1:
            raise InventoryError("真实修复提交必须有唯一父提交")
        if not title.strip():
            raise InventoryError("候选标题不能为空")
        if task_type not in {"bugfix", "diagnosis"}:
            raise InventoryError("task_type 必须是 bugfix 或 diagnosis")
        if not bug_category.strip():
            raise InventoryError("bug_category 不能为空")
        if repeat != 2:
            raise InventoryError("客户口径要求每项测试 repeat=2")
        self._validate_windows_decision(evidence, repo, base_commit, fix_commit)
        self._validate_authoring_decision(evidence, repo, base_commit, fix_commit)
        catalog = self._load()
        self._require_mutable(catalog)
        duplicate = next(
            (
                slot for slot in catalog["slots"]
                if slot["repository"] == repo
                and (
                    slot["fix_commit"] == fix_commit
                    or slot["base_commit"] == base_commit
                    or slot["fix_commit"] == base_commit
                    or slot["base_commit"] == fix_commit
                )
            ),
            None,
        )
        if duplicate is not None:
            raise InventoryError(f"候选 C 或 D 已登记为 {duplicate['task_id']}")
        slot = next((item for item in catalog["slots"] if item["status"] == "empty"), None)
        if slot is None:
            raise InventoryError("预定义题位已满")
        slot.update({
            "status": "researched",
            "repository": repo,
            "base_commit": base_commit,
            "fix_commit": fix_commit,
            "parent_count": parent_count,
            "assigned_controller": None,
            "task_type": task_type,
            "bug_category": bug_category.strip(),
            "repeat": repeat,
            "title": title.strip(),
            "evidence": evidence or {},
            "updated_at": utc_now(),
        })
        self._save(catalog)
        return self._slot(slot)

    def assign(self, task_id: str, controller: str) -> TaskSlot:
        owner = _controller(controller)
        catalog = self._load()
        self._require_mutable(catalog)
        slot = self._find(catalog, task_id)
        if slot["status"] not in {"researched", "assigned"}:
            raise InventoryError(f"题位状态 {slot['status']} 不能分配")
        existing = slot["assigned_controller"]
        if existing not in {None, owner}:
            raise InventoryError(f"题位已分配给 {existing}")
        repo_owners = {
            item["assigned_controller"]
            for item in catalog["slots"]
            if item["repository"] == slot["repository"]
            and item["assigned_controller"] is not None
        }
        if repo_owners - {owner}:
            raise InventoryError("同一代码库已分配给另一个控制会话")
        slot["assigned_controller"] = owner
        slot["status"] = "assigned"
        slot["updated_at"] = utc_now()
        self._save(catalog)
        return self._slot(slot)

    def assign_repository(self, repository: str, controller: str) -> list[TaskSlot]:
        repo = canonical_repo(repository)
        owner = _controller(controller)
        catalog = self._load()
        self._require_mutable(catalog)
        matching = [slot for slot in catalog["slots"] if slot["repository"] == repo]
        if not matching:
            raise InventoryError("代码库尚无预定义候选")
        owners = {
            slot["assigned_controller"]
            for slot in matching if slot["assigned_controller"] is not None
        }
        if owners - {owner}:
            raise InventoryError("同一代码库已分配给另一个控制会话")
        now = utc_now()
        for slot in matching:
            if slot["status"] not in {"researched", "assigned"}:
                raise InventoryError(f"题位 {slot['task_id']} 不能重新分配")
            slot["assigned_controller"] = owner
            slot["status"] = "assigned"
            slot["updated_at"] = now
        self._save(catalog)
        return [self._slot(slot) for slot in matching]

    def freeze(self) -> dict[str, Any]:
        """验证全部真实题与分配后，冻结题库并导出四套实例可读的分片。"""

        catalog = self._load()
        if catalog["frozen"] and self.manifest_path.is_file():
            manifest = _load_manifest(self.manifest_path)
            catalog_sha = hashlib.sha256(self.catalog_path.read_bytes()).hexdigest()
            if manifest.get("catalog_sha256") != catalog_sha:
                raise InventoryError("冻结后 catalog.json 与 manifest SHA 不一致")
            assignments = manifest.get("assignments")
            if not isinstance(assignments, dict):
                raise InventoryError("冻结 manifest 缺少 assignments")
            for controller, identity in assignments.items():
                if not isinstance(identity, dict):
                    raise InventoryError("冻结 assignment 身份结构不合法")
                path = self.assignments_root / f"{controller}.json"
                if (
                    not path.is_file()
                    or path.is_symlink()
                    or hashlib.sha256(path.read_bytes()).hexdigest() != identity.get("sha256")
                ):
                    raise InventoryError(f"冻结 assignment 已漂移: {controller}")
            return manifest
        if not catalog["frozen"]:
            incomplete = [
                slot["task_id"]
                for slot in catalog["slots"]
                if slot["status"] != "assigned" or slot["assigned_controller"] is None
            ]
            if incomplete:
                raise InventoryError(
                    f"仍有 {len(incomplete)} 个题位未填入真实候选并静态分配"
                )
            catalog["frozen"] = True
            self._save(catalog)
        catalog_bytes = self.catalog_path.read_bytes()
        controllers = sorted({slot["assigned_controller"] for slot in catalog["slots"]})
        self.assignments_root.mkdir(parents=True, exist_ok=True)
        assignments: dict[str, dict[str, Any]] = {}
        for controller in controllers:
            slots = [slot for slot in catalog["slots"] if slot["assigned_controller"] == controller]
            payload = {
                "schema_version": 1,
                "platform": "windows",
                "controller": controller,
                "catalog_sha256": hashlib.sha256(catalog_bytes).hexdigest(),
                "task_count": len(slots),
                "repositories": sorted({slot["repository"] for slot in slots}),
                "tasks": slots,
            }
            path = self.assignments_root / f"{controller}.json"
            _atomic_json(path, payload)
            assignments[controller] = {
                "path": str(path),
                "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                "task_count": len(slots),
            }
        manifest = {
            "schema_version": 1,
            "platform": "windows",
            "storage": "json-files",
            "capacity": catalog["capacity"],
            "catalog_sha256": hashlib.sha256(catalog_bytes).hexdigest(),
            "controller_count": len(controllers),
            "assignments": assignments,
            "frozen_at": utc_now(),
        }
        _atomic_json(self.manifest_path, manifest)
        return manifest

    def summary(self) -> dict[str, Any]:
        catalog = self._load()
        counts = {
            state: sum(slot["status"] == state for slot in catalog["slots"])
            for state in sorted(TASK_STATES)
        }
        repositories = {
            slot["repository"] for slot in catalog["slots"] if slot["repository"] is not None
        }
        controllers = {
            slot["assigned_controller"]
            for slot in catalog["slots"] if slot["assigned_controller"] is not None
        }
        return {
            "storage": "json-files",
            "catalog": str(self.catalog_path),
            "capacity": catalog["capacity"],
            "revision": catalog["revision"],
            "frozen": catalog["frozen"],
            "repositories": len(repositories),
            "controllers": sorted(controllers),
            "counts": counts,
        }

    def assigned_to(self, controller: str) -> list[TaskSlot]:
        owner = _controller(controller)
        catalog = self._load()
        return [
            self._slot(slot) for slot in catalog["slots"]
            if slot["assigned_controller"] == owner
        ]

    def _load(self) -> dict[str, Any]:
        if not self.catalog_path.is_file() or self.catalog_path.is_symlink():
            raise InventoryError(f"题库尚未初始化或不是普通文件: {self.catalog_path}")
        try:
            value = json.loads(self.catalog_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise InventoryError(f"无法读取题库: {exc}") from exc
        if (
            not isinstance(value, dict)
            or value.get("schema_version") != 1
            or not isinstance(value.get("capacity"), int)
            or not isinstance(value.get("revision"), int)
            or not isinstance(value.get("frozen"), bool)
            or value.get("platform") != "windows"
            or not isinstance(value.get("slots"), list)
            or len(value["slots"]) != value["capacity"]
        ):
            raise InventoryError("catalog.json 结构不合法")
        self._validate_slots(value["slots"], value["capacity"])
        return value

    def _save(self, catalog: dict[str, Any]) -> None:
        catalog["revision"] += 1
        catalog["updated_at"] = utc_now()
        _atomic_json(self.catalog_path, catalog)

    @staticmethod
    def _require_mutable(catalog: dict[str, Any]) -> None:
        if catalog["frozen"]:
            raise InventoryError("题库已冻结，禁止继续登记或改分配")

    def _validate_slots(self, slots: list[Any], capacity: int) -> None:
        task_ids: set[str] = set()
        sequences: set[int] = set()
        all_commits: set[tuple[str, str]] = set()
        repo_owners: dict[str, str] = {}
        for expected, slot in enumerate(slots, start=1):
            if not isinstance(slot, dict):
                raise InventoryError("题位必须是对象")
            task_id = slot.get("task_id")
            sequence = slot.get("sequence")
            status = slot.get("status")
            if task_id != f"go-task-{expected:04d}" or sequence != expected:
                raise InventoryError("题位编号或顺序不连续")
            if task_id in task_ids or sequence in sequences or status not in TASK_STATES:
                raise InventoryError("题位标识重复或状态非法")
            task_ids.add(task_id)
            sequences.add(sequence)
            if status == "empty":
                if any(slot.get(field) is not None for field in (
                    "repository", "base_commit", "fix_commit", "assigned_controller",
                    "task_type", "bug_category", "repeat",
                )):
                    raise InventoryError("空题位不得携带候选或分配")
                continue
            repository = canonical_repo(str(slot.get("repository") or ""))
            base = slot.get("base_commit")
            fix = slot.get("fix_commit")
            if not SHA40.fullmatch(str(base or "")) or not SHA40.fullmatch(str(fix or "")):
                raise InventoryError("非空题位必须绑定完整 C/D SHA")
            if slot.get("task_type") not in {"bugfix", "diagnosis"}:
                raise InventoryError("非空题位 task_type 非法")
            if not isinstance(slot.get("bug_category"), str) or not slot["bug_category"].strip():
                raise InventoryError("非空题位 bug_category 非法")
            if slot.get("repeat") != 2:
                raise InventoryError("非空题位 repeat 必须为 2")
            self._validate_windows_decision(
                slot.get("evidence"), repository, str(base), str(fix)
            )
            self._validate_authoring_decision(
                slot.get("evidence"), repository, str(base), str(fix)
            )
            base_key = (repository, str(base))
            fix_key = (repository, str(fix))
            if base_key in all_commits or fix_key in all_commits:
                raise InventoryError("同一仓库的 C/D commit 不得重复、跨角色或跨题复用")
            all_commits.update((base_key, fix_key))
            owner = slot.get("assigned_controller")
            if owner is not None:
                owner = _controller(str(owner))
                existing = repo_owners.setdefault(repository, owner)
                if existing != owner:
                    raise InventoryError("同一仓库不能拆分给不同部署实例")
        if len(task_ids) != capacity:
            raise InventoryError("题位数量与 capacity 不一致")

    @staticmethod
    def _find(catalog: dict[str, Any], task_id: str) -> dict[str, Any]:
        slot = next((item for item in catalog["slots"] if item["task_id"] == task_id), None)
        if slot is None:
            raise InventoryError(f"未知题位: {task_id}")
        return slot

    @staticmethod
    def _slot(value: dict[str, Any]) -> TaskSlot:
        return TaskSlot(
            task_id=value["task_id"],
            sequence=value["sequence"],
            status=value["status"],
            repository=value["repository"],
            base_commit=value["base_commit"],
            fix_commit=value["fix_commit"],
            assigned_controller=value["assigned_controller"],
            task_type=value.get("task_type"),
            bug_category=value.get("bug_category"),
            repeat=value.get("repeat"),
        )

    @staticmethod
    def _validate_windows_decision(
        evidence: dict[str, Any] | None,
        repository: str,
        base_commit: str,
        fix_commit: str,
    ) -> None:
        if not isinstance(evidence, dict):
            raise InventoryError("候选必须带 Windows 原生兼容性证据")
        decision = evidence.get("windows_compatibility")
        candidate = decision.get("candidate") if isinstance(decision, dict) else None
        if (
            not isinstance(decision, dict)
            or decision.get("kind") != "windows_candidate_decision"
            or decision.get("target_os") != "windows"
            or decision.get("decision") != "accepted"
            or decision.get("eligible") is not True
            or not re.fullmatch(r"[0-9a-f]{64}", str(decision.get("evidence_sha256") or ""))
            or not re.fullmatch(r"[0-9a-f]{64}", str(decision.get("policy_sha256") or ""))
            or not isinstance(candidate, dict)
            or canonical_repo(str(candidate.get("repository") or "")) != repository
            or candidate.get("base_commit") != base_commit
            or candidate.get("fix_commit") != fix_commit
        ):
            raise InventoryError("候选 Windows 兼容性决定缺失、未接受或身份不一致")

    def _validate_authoring_decision(
        self,
        evidence: dict[str, Any] | None,
        repository: str,
        base_commit: str,
        fix_commit: str,
    ) -> None:
        decision = evidence.get("authoring_policy") if isinstance(evidence, dict) else None
        if not isinstance(decision, dict):
            raise InventoryError("候选缺少离线出题策略与许可证证据")
        try:
            expected = evaluate_authoring_candidate(
                repository=repository,
                base_commit=base_commit,
                fix_commit=fix_commit,
                license_spdx=str(decision.get("license_spdx") or ""),
                license_evidence_sha256=str(
                    decision.get("license_evidence_sha256") or ""
                ),
                policy=self.authoring_policy,
            )
        except InventoryError as exc:
            raise InventoryError(f"候选离线出题策略证据非法: {exc}") from exc
        if decision != expected or expected["eligible"] is not True:
            raise InventoryError("候选不满足冻结的仓库历史或许可证策略")


__all__ = [
    "DEFAULT_AUTHORING_POLICY", "InventoryError", "OfflineAuthoringPolicy",
    "TaskInventory", "TaskSlot", "canonical_repo", "evaluate_authoring_candidate",
    "load_authoring_policy",
]
