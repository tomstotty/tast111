"""Windows v2 的单题确定性生产流水线。

本模块把来源物化、两次校准、唯一一次 CLI、候选验证、原始轨迹身份绑定、
洁净发布、十八字段交付和题目清理接到文件状态机。它不选择题目，也不作轨迹
语义判断；唯一语义边界是 ``validate_controller_review``。
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import uuid
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Mapping

from .assignment import TaskDefinition
from .container import verify_docker_tree
from .delivery import export_delivery, verify_result_from_evidence
from .instance import InstanceConfig
from .publication import PublicationRequest, PublicationReceipt, publish_clean_branch
from .rollout import attest_raw_rollout
from .runner import FilesystemCopyRunner
from .solver import WindowsCodexSolver
from .source import FrozenSourceCandidate, SourceArtifacts, materialize_source
from .verification import run_calibration, run_candidate_verification
from .worker import PipelineStatus
from .workflow import WorkflowRecord


class PipelineError(RuntimeError):
    """当前题目的确定性阶段不能形成可信收据。"""


SHA256 = re.compile(r"^[0-9a-f]{64}$")
SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
BUG_CATEGORIES = {"concurrency", "nil", "slice", "error", "context", "defer", "other"}


def _canonical(value: Any) -> bytes:
    return json.dumps(
        value,
        ensure_ascii=False,
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


def _sha256_bytes(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _tree_manifest(
    root: Path,
    *,
    label: str,
    ignore_git: bool,
) -> dict[str, str]:
    if not root.is_dir() or _is_link_or_reparse(root):
        raise PipelineError(f"{label} 缺失或不是普通目录")
    manifest: dict[str, str] = {}
    spellings: dict[str, str] = {}
    for path in sorted(root.rglob("*"), key=lambda item: item.as_posix().casefold()):
        relative = path.relative_to(root)
        if ignore_git and relative.parts and relative.parts[0].casefold() == ".git":
            continue
        normalized = relative.as_posix()
        if _is_link_or_reparse(path):
            raise PipelineError(f"{label} 含链接或重解析点: {normalized}")
        if path.is_dir():
            continue
        if not path.is_file():
            raise PipelineError(f"{label} 含非常规文件: {normalized}")
        key = normalized.casefold()
        if key in spellings and spellings[key] != normalized:
            raise PipelineError(f"{label} 含 Windows 大小写冲突路径")
        spellings[key] = normalized
        manifest[normalized] = _sha256_file(path)
    return manifest


def _tree_binding(manifest: Mapping[str, str]) -> dict[str, Any]:
    return {
        "file_count": len(manifest),
        "manifest_sha256": _sha256_bytes(_canonical(dict(manifest))),
    }


def _is_link_or_reparse(path: Path) -> bool:
    info = path.lstat()
    attributes = getattr(info, "st_file_attributes", 0)
    flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    return stat.S_ISLNK(info.st_mode) or bool(attributes & flag)


def _atomic_bytes(path: Path, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        with temporary.open("xb") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _atomic_json(path: Path, value: Mapping[str, Any]) -> None:
    _atomic_bytes(
        path,
        json.dumps(
            dict(value), ensure_ascii=False, indent=2, sort_keys=True
        ).encode("utf-8")
        + b"\n",
    )


def _load_json(path: Path, label: str) -> dict[str, Any]:
    if not path.is_file() or path.is_symlink() or _is_link_or_reparse(path):
        raise PipelineError(f"{label} 缺失或不是普通文件")
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise PipelineError(f"{label} 不是合法 UTF-8 JSON: {exc}") from exc
    if not isinstance(value, dict):
        raise PipelineError(f"{label} 顶层必须是对象")
    return value


def _relative_to(root: Path, path: Path, label: str) -> str:
    resolved = path.resolve(strict=False)
    try:
        return resolved.relative_to(root).as_posix()
    except ValueError as exc:
        raise PipelineError(f"{label} 越出当前实例") from exc


def _inside(root: Path, relative: str, label: str, *, require: bool = True) -> Path:
    candidate = (root / Path(relative)).resolve(strict=require)
    try:
        candidate.relative_to(root)
    except ValueError as exc:
        raise PipelineError(f"{label} 越出当前实例") from exc
    return candidate


def _default_go_version() -> str:
    executable = shutil.which("go.exe") or shutil.which("go")
    if not executable:
        raise PipelineError("Windows PATH 中没有 go.exe")
    completed = subprocess.run(
        [executable, "version"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        check=False,
        shell=False,
    )
    value = completed.stdout.strip()
    if completed.returncode != 0 or "windows/" not in value.casefold():
        raise PipelineError("无法读取真实 Windows Go 版本")
    return value.removeprefix("go version ").strip()


def _git_patch(candidate: Path) -> bytes:
    executable = shutil.which("git.exe") or shutil.which("git")
    if not executable:
        raise PipelineError("Windows PATH 中没有 git.exe")
    completed = subprocess.run(
        [executable, "-C", str(candidate), "diff", "--binary", "--no-ext-diff", "HEAD", "--"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=60,
        check=False,
        shell=False,
    )
    if completed.returncode != 0 or not completed.stdout:
        raise PipelineError("无法保存候选相对中性基线的真实 patch")
    return completed.stdout


def _remove_owned_tree(boundary: Path, target: Path) -> dict[str, Any]:
    boundary = boundary.resolve(strict=True)
    resolved = target.resolve(strict=False)
    try:
        resolved.relative_to(boundary)
    except ValueError as exc:
        raise PipelineError("清理目标越出当前实例目录") from exc
    if resolved == boundary:
        raise PipelineError("禁止清理实例目录根")
    if not target.exists():
        return {"path": str(target), "removed": False, "already_absent": True}
    if _is_link_or_reparse(target):
        raise PipelineError("清理目标不能是链接或重解析点")
    shutil.rmtree(target)
    if target.exists():
        raise PipelineError("题目清理后目标仍存在")
    return {"path": str(target), "removed": True, "already_absent": False}


class ProductionPipeline:
    """一条 ``TaskDefinition`` 在一个 workflow attempt 中的业务处理器。"""

    def __init__(
        self,
        config: InstanceConfig,
        task: TaskDefinition,
        workflow_dir: Path,
        *,
        runner: FilesystemCopyRunner | None = None,
        solver: WindowsCodexSolver | None = None,
        source_materializer: Callable[..., SourceArtifacts] = materialize_source,
        calibration_runner: Callable[..., dict[str, Any]] = run_calibration,
        candidate_verifier: Callable[..., dict[str, Any]] = run_candidate_verification,
        rollout_attestor: Callable[..., dict[str, Any]] = attest_raw_rollout,
        publisher: Callable[[PublicationRequest], PublicationReceipt] = publish_clean_branch,
        delivery_exporter: Callable[..., dict[str, Any]] = export_delivery,
        container_verifier: Callable[..., dict[str, Any]] = verify_docker_tree,
        go_version_reader: Callable[[], str] = _default_go_version,
        patch_reader: Callable[[Path], bytes] = _git_patch,
        allow_local_repository: bool = False,
    ) -> None:
        self.config = config
        self.task = task
        self.workflow_dir = Path(workflow_dir).resolve()
        self.instance_root = config.root.resolve(strict=True)
        try:
            self.workflow_dir.relative_to(self.instance_root)
        except ValueError as exc:
            raise PipelineError("workflow_dir 必须位于当前实例") from exc
        if not SAFE_ID.fullmatch(self.workflow_dir.name):
            raise PipelineError("workflow_id 不安全")
        self.workflow_id = self.workflow_dir.name
        self.artifacts = self.workflow_dir / "artifacts"
        self.source_attempt = config.paths.source_root / task.task_id / self.workflow_id
        self.work_attempt = config.paths.work_root / task.task_id / self.workflow_id
        self.cache_attempt = config.paths.cache_root / task.task_id / self.workflow_id
        self.repository_cache_root = config.paths.cache_root / "repositories"
        self.temp_attempt = config.paths.temp_root / task.task_id / self.workflow_id
        self.artifacts.mkdir(parents=True, exist_ok=True)
        for path in (self.artifacts, self.source_attempt, self.work_attempt, self.cache_attempt, self.temp_attempt):
            _relative_to(self.instance_root, path, "流水线目录")
            if path.exists() and _is_link_or_reparse(path):
                raise PipelineError("流水线目录不能是链接或重解析点")
        _relative_to(self.instance_root, self.repository_cache_root, "仓库缓存目录")
        self.runner = runner or FilesystemCopyRunner(
            self.temp_attempt / "test-copies", cache_root=self.cache_attempt
        )
        self.solver = solver or WindowsCodexSolver(
            codex_home=config.codex_home,
            credential_environment_variable=config.cli_credential_environment_variable
        )
        self.source_materializer = source_materializer
        self.calibration_runner = calibration_runner
        self.candidate_verifier = candidate_verifier
        self.rollout_attestor = rollout_attestor
        self.publisher = publisher
        self.delivery_exporter = delivery_exporter
        self.container_verifier = container_verifier
        self.go_version_reader = go_version_reader
        self.patch_reader = patch_reader
        self.allow_local_repository = allow_local_repository

    def handle_stage(self, record: WorkflowRecord, stage: str) -> dict[str, Any]:
        self._record(record)
        handlers = {
            "preparing": self._preparing,
            "calibrating": self._calibrating,
            "solver_execute": self._solver_execute,
            "checking": self._checking,
            "publishing": self._publishing,
            "exporting": self._exporting,
            "cleaning": self._cleaning,
        }
        handler = handlers.get(stage)
        if handler is None:
            raise PipelineError(f"流水线不处理阶段: {stage}")
        return handler(record)

    def status(self, record: WorkflowRecord) -> PipelineStatus:
        self._record(record)
        bundle = self.artifacts / "review-bundle.json"
        if not bundle.is_file():
            return PipelineStatus()
        return PipelineStatus(bundle, _sha256_file(bundle))

    def validate_controller_review(
        self, record: WorkflowRecord, review: Mapping[str, Any]
    ) -> dict[str, Any]:
        self._record(record)
        if record.status != "awaiting_controller_review":
            raise PipelineError("当前工作流不在语义审查点")
        bundle = self._review_bundle()
        bundle_path = self.artifacts / "review-bundle.json"
        bundle_sha = _sha256_file(bundle_path)
        decision = review.get("decision")
        summary = review.get("summary")
        findings = review.get("semantic_findings", [])
        tool_score = review.get("tool_call_efficiency_score")
        reasoning_score = review.get("reasoning_efficiency_score")
        if decision not in {"accept", "reject"}:
            raise PipelineError("语义审查 decision 必须是 accept 或 reject")
        if not isinstance(summary, str) or not summary.strip() or len(summary) > 3000:
            raise PipelineError("语义审查必须给出简洁非空 summary")
        if review.get("review_bundle_sha256") != bundle_sha:
            raise PipelineError("语义审查未绑定当前 review bundle")
        if not isinstance(findings, list) or any(not isinstance(item, str) for item in findings):
            raise PipelineError("semantic_findings 必须是字符串数组")
        for label, score in (
            ("tool_call_efficiency_score", tool_score),
            ("reasoning_efficiency_score", reasoning_score),
        ):
            if isinstance(score, bool) or not isinstance(score, int) or not 1 <= score <= 5:
                raise PipelineError(f"{label} 必须是 1 到 5 的整数")
        # 分数完全由控制器阅读原始轨迹后给出；脚本只防止决定与人工量表自相矛盾。
        if decision == "accept" and (tool_score < 4 or reasoning_score < 4):
            raise PipelineError("accept 要求工具调用效率与思考效率均至少 4 分")
        return {
            "schema_version": 1,
            "task_id": self.task.task_id,
            "sample_id": self.task.sample_id,
            "workflow_id": self.workflow_id,
            "decision": decision,
            "summary": summary.strip(),
            "semantic_findings": findings,
            "tool_call_efficiency_score": tool_score,
            "reasoning_efficiency_score": reasoning_score,
            "review_bundle_sha256": bundle_sha,
        }

    def _record(self, record: WorkflowRecord) -> None:
        if (
            record.workflow_id != self.workflow_id
            or record.task_id != self.task.task_id
            or record.controller != self.config.instance_id
        ):
            raise PipelineError("工作流、题目与实例身份不一致")

    def _artifact_path(self, name: str) -> Path:
        return self.artifacts / f"{name}.json"

    def _write_artifact(self, name: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        path = self._artifact_path(name)
        envelope: dict[str, Any] = {
            "schema_version": 1,
            "kind": f"windows-v2-{name}",
            "instance_id": self.config.instance_id,
            "workflow_id": self.workflow_id,
            "task_id": self.task.task_id,
            "sample_id": self.task.sample_id,
            "payload": dict(payload),
        }
        envelope["payload_sha256"] = _sha256_bytes(_canonical(envelope["payload"]))
        if path.is_file():
            existing = self._load_artifact(name)
            if existing != envelope:
                raise PipelineError(f"{name} 已有产物与重建结果不一致")
            return existing
        _atomic_json(path, envelope)
        return self._load_artifact(name)

    def _load_artifact(self, name: str) -> dict[str, Any]:
        value = _load_json(self._artifact_path(name), name)
        payload = value.get("payload")
        if (
            value.get("schema_version") != 1
            or value.get("kind") != f"windows-v2-{name}"
            or value.get("instance_id") != self.config.instance_id
            or value.get("workflow_id") != self.workflow_id
            or value.get("task_id") != self.task.task_id
            or value.get("sample_id") != self.task.sample_id
            or not isinstance(payload, dict)
            or value.get("payload_sha256") != _sha256_bytes(_canonical(payload))
        ):
            raise PipelineError(f"{name} 产物身份或哈希不一致")
        return value

    def _preparing(self, _record: WorkflowRecord) -> dict[str, Any]:
        existing = self._artifact_path("preparing")
        if existing.is_file():
            return self._compact("preparing")
        for path in (self.source_attempt, self.work_attempt, self.cache_attempt, self.temp_attempt):
            path.mkdir(parents=True, exist_ok=True)
            if _is_link_or_reparse(path):
                raise PipelineError("题目运行目录不能是链接或重解析点")
        prompt = self.work_attempt / "prompt.txt"
        prompt_bytes = self.task.prompt.encode("utf-8")
        if _sha256_bytes(prompt_bytes) != self.task.prompt_sha256:
            raise PipelineError("assignment 冻结 prompt_sha256 不一致")
        _atomic_bytes(prompt, prompt_bytes)
        candidate = FrozenSourceCandidate(
            repo_url=self.task.repository,
            base_commit=self.task.base_commit,
            fix_commit=self.task.fix_commit,
            c_only_test_paths=self.task.public_reproduction_test_paths,
            test_delta_sha256=self.task.reproduction_test_delta_sha256,
            prompt_sha256=self.task.prompt_sha256,
            commands_sha256=self.task.commands_sha256,
            reproduction_working_directory=self.task.verification.working_directory,
            reproduction_target_command=self.task.verification.target[0],
        )
        target = self.source_attempt / "materialized-source"
        if target.exists():
            manifest = target / "artifact-manifest.json"
            source = SourceArtifacts(
                root=target,
                solver=target / "solver",
                baseline=target / "baseline",
                gold=target / "gold",
                manifest=manifest,
                manifest_sha256=_sha256_file(manifest),
            )
        else:
            source = self.source_materializer(
                candidate,
                self.source_attempt,
                output_name="materialized-source",
                allow_local_repository=self.allow_local_repository,
                repository_cache_root=self.repository_cache_root,
                instance_boundary=self.instance_root,
            )
        manifest_value = _load_json(source.manifest, "source manifest")
        manifest_candidate = manifest_value.get("candidate", {})
        if (
            source.manifest_sha256 != _sha256_file(source.manifest)
            or manifest_candidate.get("base_commit") != self.task.base_commit
            or manifest_candidate.get("fix_commit") != self.task.fix_commit
            or manifest_candidate.get("prompt_sha256") != self.task.prompt_sha256
            or manifest_candidate.get("commands_sha256") != self.task.commands_sha256
        ):
            raise PipelineError("来源物化产物未绑定当前冻结题目")
        overlay = self.work_attempt / "public-reproduction-tests"
        if overlay.exists():
            shutil.rmtree(overlay)
        overlay.mkdir()
        overlay_files: dict[str, str] = {}
        for relative in self.task.public_reproduction_test_paths:
            source_file = source.gold.joinpath(*PurePosixPath(relative).parts)
            if not source_file.is_file() or _is_link_or_reparse(source_file):
                raise PipelineError("Windows v2 不接收 C 删除公开复现测试文件的候选")
            destination = overlay.joinpath(*PurePosixPath(relative).parts)
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source_file, destination)
            overlay_files[relative] = _sha256_file(destination)
        self._write_artifact("preparing", {
            "source_manifest": _relative_to(self.instance_root, source.manifest, "source manifest"),
            "source_manifest_sha256": source.manifest_sha256,
            "solver_root": _relative_to(self.instance_root, source.solver, "solver"),
            "baseline_root": _relative_to(self.instance_root, source.baseline, "baseline"),
            "gold_root": _relative_to(self.instance_root, source.gold, "gold"),
            "public_test_root": _relative_to(self.instance_root, overlay, "public tests"),
            "public_test_files": overlay_files,
            "dockerfile": manifest_value.get("dockerfile"),
            "prompt_path": _relative_to(self.instance_root, prompt, "prompt"),
            "prompt_sha256": self.task.prompt_sha256,
        })
        return self._compact("preparing")

    def _calibrating(self, _record: WorkflowRecord) -> dict[str, Any]:
        if self._artifact_path("calibrating").is_file():
            return self._compact("calibrating")
        prepared = self._load_artifact("preparing")["payload"]
        calibration = self.calibration_runner(
            self.task,
            baseline_root=_inside(self.instance_root, prepared["baseline_root"], "baseline"),
            gold_root=_inside(self.instance_root, prepared["gold_root"], "gold"),
            runner=self.runner,
        )
        if calibration.get("accepted") is not True or calibration.get("repeat_required") != 2:
            raise PipelineError("两次基线/金标校准未接受")
        docker = {
            "buggy": self.container_verifier(
                _inside(self.instance_root, prepared["baseline_root"], "baseline"),
                sample_id=self.task.sample_id,
                phase="buggy",
                expect_pass=False,
            ),
            "gold": self.container_verifier(
                _inside(self.instance_root, prepared["gold_root"], "gold"),
                sample_id=self.task.sample_id,
                phase="gold",
                expect_pass=True,
            ),
        }
        if any(value.get("accepted") is not True for value in docker.values()):
            raise PipelineError("Docker D 红/C 绿校准未接受")
        self._write_artifact("calibrating", {"calibration": calibration, "docker": docker})
        return self._compact("calibrating")

    def _solver_execute(self, _record: WorkflowRecord) -> dict[str, Any]:
        if self._artifact_path("solver-execute").is_file():
            existing = self._load_artifact("solver-execute")["payload"]
            if existing.get("result", {}).get("status") != "completed":
                raise PipelineError("唯一 CLI 已封存为技术失败")
            return self._compact("solver-execute")
        prepared = self._load_artifact("preparing")["payload"]
        run_dir = self.work_attempt / "solver-run"
        result = self.solver.execute_once(
            workspace=_inside(self.instance_root, prepared["solver_root"], "solver"),
            prompt_path=_inside(self.instance_root, prepared["prompt_path"], "prompt"),
            run_dir=run_dir,
            forbidden_commit_shas=(self.task.base_commit, self.task.fix_commit),
        )
        self._write_artifact("solver-execute", {
            "run_dir": _relative_to(self.instance_root, run_dir, "solver run"),
            "result": result,
        })
        if result.get("status") != "completed" or result.get("invocation_count") != 1:
            raise PipelineError("唯一 CLI 调用技术失败，当前 attempt 不得重发")
        return self._compact("solver-execute")

    def _checking(self, _record: WorkflowRecord) -> dict[str, Any]:
        if self._artifact_path("checking").is_file():
            return self._compact("checking")
        prepared = self._load_artifact("preparing")["payload"]
        calibration = self._load_artifact("calibrating")["payload"]["calibration"]
        solver_payload = self._load_artifact("solver-execute")["payload"]
        solver_result = solver_payload["result"]
        if solver_result.get("status") != "completed" or not solver_result.get("session_id"):
            raise PipelineError("CLI 结果未完成或缺 session_id")
        candidate = _inside(self.instance_root, prepared["solver_root"], "candidate")
        hidden_overlay = _inside(
            self.instance_root, prepared["public_test_root"], "public tests"
        )
        verification = self.candidate_verifier(
            self.task,
            candidate_root=candidate,
            runner=self.runner,
            calibration=calibration,
            hidden_overlay_root=hidden_overlay,
            verification_root=self.temp_attempt / "verification",
        )
        if verification.get("accepted") is not True or verification.get("repeat_required") != 2:
            raise PipelineError("候选两次验证未通过")
        docker_candidate = self.container_verifier(
            candidate,
            sample_id=self.task.sample_id,
            phase="candidate",
            expect_pass=True,
        )
        if docker_candidate.get("accepted") is not True:
            raise PipelineError("候选 Docker 绿灯验证未接受")
        run_dir = _inside(self.instance_root, solver_payload["run_dir"], "solver run")
        trajectory_capture = solver_result.get("artifacts", {}).get("trajectory")
        if not isinstance(trajectory_capture, dict):
            raise PipelineError("CLI 结果缺少原始 trajectory 采集收据")
        trajectory_name = trajectory_capture.get("name")
        if not isinstance(trajectory_name, str):
            raise PipelineError("CLI 结果缺少原始 trajectory")
        trajectory = run_dir / trajectory_name
        if (
            trajectory_capture.get("copied_byte_for_byte") is not True
            or trajectory_capture.get("sha256") != _sha256_file(trajectory)
            or trajectory_capture.get("bytes") != trajectory.stat().st_size
        ):
            raise PipelineError("当前 trajectory 与 CLI 首次采集收据不一致")
        changed_paths = verification.get("candidate_changes", {}).get("changed_paths")
        if not isinstance(changed_paths, list) or not changed_paths:
            raise PipelineError("候选验证缺少实际变更路径")
        rollout = self.rollout_attestor(
            trajectory,
            task_type=self.task.task_type,
            expected_prompt=self.task.prompt,
            expected_session_id=solver_result["session_id"],
            changed_paths=changed_paths,
            protected_paths=self.task.public_reproduction_test_paths,
            reference_commit_shas=(self.task.base_commit, self.task.fix_commit),
        )
        patch_path = self.artifacts / "candidate.patch"
        _atomic_bytes(patch_path, self.patch_reader(candidate))
        candidate_tree = _tree_binding(
            _tree_manifest(
                candidate,
                label="候选实现树",
                ignore_git=True,
            )
        )
        hidden_overlay_manifest = _tree_manifest(
            hidden_overlay,
            label="冻结公开复现测试树",
            ignore_git=False,
        )
        frozen_overlay_files = prepared.get("public_test_files")
        if (
            not isinstance(frozen_overlay_files, dict)
            or any(
                not isinstance(path, str)
                or not isinstance(digest, str)
                or not SHA256.fullmatch(digest)
                for path, digest in frozen_overlay_files.items()
            )
            or hidden_overlay_manifest != frozen_overlay_files
        ):
            raise PipelineError("checking 时冻结公开复现测试树已偏离 preparing 收据")
        hidden_overlay_tree = _tree_binding(hidden_overlay_manifest)
        public_bug_tree = _tree_binding(_tree_manifest(
            _inside(self.instance_root, prepared["baseline_root"], "public bug tree"),
            label="公开故障树",
            ignore_git=True,
        ))
        self._write_artifact("checking", {
            "verification": verification,
            "docker_candidate": docker_candidate,
            "rollout_attestation": rollout,
            "trajectory_path": _relative_to(self.instance_root, trajectory, "trajectory"),
            "trajectory_sha256": _sha256_file(trajectory),
            "candidate_patch": _relative_to(self.instance_root, patch_path, "candidate patch"),
            "candidate_patch_sha256": _sha256_file(patch_path),
            "candidate_tree": candidate_tree,
            "public_test_tree": hidden_overlay_tree,
            "public_bug_tree": public_bug_tree,
        })
        bundle = {
            "schema_version": 1,
            "instance_id": self.config.instance_id,
            "workflow_id": self.workflow_id,
            "task_id": self.task.task_id,
            "sample_id": self.task.sample_id,
            "task_type": self.task.task_type,
            "prompt_sha256": self.task.prompt_sha256,
            "candidate_patch": {
                "path": _relative_to(self.instance_root, patch_path, "candidate patch"),
                "sha256": _sha256_file(patch_path),
            },
            "trajectory": {
                "path": _relative_to(self.instance_root, trajectory, "trajectory"),
                "sha256": _sha256_file(trajectory),
                "session_id": solver_result["session_id"],
            },
            "verification": verification,
            "rollout_attestation": rollout,
            "candidate_tree": candidate_tree,
            "public_test_tree": hidden_overlay_tree,
            "public_bug_tree": public_bug_tree,
        }
        bundle["bundle_content_sha256"] = _sha256_bytes(_canonical(bundle))
        _atomic_json(self.artifacts / "review-bundle.json", bundle)
        return self._compact("checking")

    def _review_bundle(self) -> dict[str, Any]:
        bundle = _load_json(self.artifacts / "review-bundle.json", "review bundle")
        supplied = dict(bundle)
        claimed = supplied.pop("bundle_content_sha256", None)
        if (
            bundle.get("instance_id") != self.config.instance_id
            or bundle.get("workflow_id") != self.workflow_id
            or bundle.get("task_id") != self.task.task_id
            or claimed != _sha256_bytes(_canonical(supplied))
        ):
            raise PipelineError("review bundle 身份或内容哈希不一致")
        return bundle

    def _accepted_review(self) -> dict[str, Any]:
        path = self.workflow_dir / "stages" / "04-controller_review.completed.json"
        receipt = _load_json(path, "controller review receipt")
        review = receipt.get("result")
        bundle_sha = _sha256_file(self.artifacts / "review-bundle.json")
        if (
            receipt.get("decision") != "accept"
            or not isinstance(review, dict)
            or review.get("decision") != "accept"
            or review.get("task_id") != self.task.task_id
            or review.get("workflow_id") != self.workflow_id
            or review.get("review_bundle_sha256") != bundle_sha
        ):
            raise PipelineError("发布前语义审查未接受或未绑定当前证据")
        self._require_current_trajectory_binding()
        return review

    def _require_current_trajectory_binding(self) -> Path:
        """Recheck the captured raw session immediately before publication."""

        checking = self._load_artifact("checking")["payload"]
        solver = self._load_artifact("solver-execute")["payload"].get("result")
        if not isinstance(solver, dict):
            raise PipelineError("CLI 首次采集收据缺失")
        capture = solver.get("artifacts", {}).get("trajectory")
        attestation = checking.get("rollout_attestation")
        bundle_trajectory = self._review_bundle().get("trajectory")
        if not isinstance(capture, dict) or not isinstance(attestation, dict):
            raise PipelineError("trajectory 首次采集或 checking 绑定缺失")
        if not isinstance(bundle_trajectory, dict):
            raise PipelineError("review bundle 缺少 trajectory 绑定")
        relative = checking.get("trajectory_path")
        if not isinstance(relative, str):
            raise PipelineError("checking 缺少 trajectory 路径")
        trajectory = _inside(self.instance_root, relative, "trajectory")
        if (
            not trajectory.is_file()
            or trajectory.is_symlink()
            or _is_link_or_reparse(trajectory)
        ):
            raise PipelineError("trajectory 缺失或不是普通文件")
        actual_sha = _sha256_file(trajectory)
        actual_bytes = trajectory.stat().st_size
        expected_shas = {
            capture.get("sha256"),
            checking.get("trajectory_sha256"),
            attestation.get("trajectory_sha256"),
            bundle_trajectory.get("sha256"),
        }
        expected_bytes = {capture.get("bytes"), attestation.get("trajectory_bytes")}
        if (
            capture.get("copied_byte_for_byte") is not True
            or expected_shas != {actual_sha}
            or expected_bytes != {actual_bytes}
        ):
            raise PipelineError("发布前 trajectory 与首次采集、checking 或 review bundle 不一致")
        return trajectory

    def _require_current_publication_input_bindings(self) -> tuple[Path, Path]:
        """Recompute the reviewed public bug tree and reproduction tests."""

        prepared = self._load_artifact("preparing")["payload"]
        checking = self._load_artifact("checking")["payload"]
        bundle = self._review_bundle()
        candidate = _inside(self.instance_root, prepared["solver_root"], "candidate")
        public_bug = _inside(self.instance_root, prepared["baseline_root"], "public bug tree")
        hidden_overlay = _inside(
            self.instance_root, prepared["public_test_root"], "public tests"
        )

        candidate_binding = _tree_binding(
            _tree_manifest(
                candidate,
                label="候选实现树",
                ignore_git=True,
            )
        )
        if (
            checking.get("candidate_tree") != candidate_binding
            or bundle.get("candidate_tree") != candidate_binding
        ):
            raise PipelineError(
                "发布前候选实现树与 checking 或 review bundle 绑定不一致"
            )

        public_bug_binding = _tree_binding(_tree_manifest(
            public_bug, label="公开故障树", ignore_git=True
        ))
        if (
            checking.get("public_bug_tree") != public_bug_binding
            or bundle.get("public_bug_tree") != public_bug_binding
        ):
            raise PipelineError("发布前公开故障树与 checking 或 review bundle 绑定不一致")

        overlay_manifest = _tree_manifest(
            hidden_overlay,
            label="冻结公开复现测试树",
            ignore_git=False,
        )
        overlay_binding = _tree_binding(overlay_manifest)
        frozen_overlay_files = prepared.get("public_test_files")
        if (
            not isinstance(frozen_overlay_files, dict)
            or overlay_manifest != frozen_overlay_files
            or checking.get("public_test_tree") != overlay_binding
            or bundle.get("public_test_tree") != overlay_binding
        ):
            raise PipelineError(
                "发布前冻结公开复现测试树与 preparing、checking 或 review bundle 绑定不一致"
            )
        return public_bug, hidden_overlay

    def _publishing(self, _record: WorkflowRecord) -> dict[str, Any]:
        self._accepted_review()
        public_bug, public_tests = self._require_current_publication_input_bindings()
        receipt = self.publisher(PublicationRequest(
            candidate_root=public_bug,
            hidden_overlay_root=public_tests,
            hidden_paths=self.task.public_reproduction_test_paths,
            remote_url=self.config.publication_remote,
            task_type=self.task.task_type,
            repo_slug=self.task.repo_slug,
            sequence=self.task.sequence,
            receipt_path=self.artifacts / "publication-receipt.json",
            scratch_root=self.temp_attempt / "publication",
        ))
        value = receipt.as_dict() if isinstance(receipt, PublicationReceipt) else dict(receipt)
        if value.get("remote_verified") is not True or value.get("branch") != self.task.sample_id:
            raise PipelineError("远端发布没有形成当前样本的已验证新分支")
        self._write_artifact("publishing", {"publication": value})
        return self._compact("publishing")

    def _verification_evidence(self) -> dict[str, Any]:
        calibration = self._load_artifact("calibrating")["payload"]["calibration"]
        verification = self._load_artifact("checking")["payload"]["verification"]
        output_root = self.artifacts / "verification-output"
        output_root.mkdir(exist_ok=True)

        def records(phase: str, source: list[Mapping[str, Any]]) -> list[dict[str, Any]]:
            result: list[dict[str, Any]] = []
            for index, item in enumerate(source, start=1):
                stdout = str(item.get("stdout") or "").encode("utf-8")
                path = output_root / f"{phase}-{index:02d}.stdout"
                if not path.is_file():
                    _atomic_bytes(path, stdout)
                elif path.read_bytes() != stdout:
                    raise PipelineError("验证原始输出文件发生漂移")
                categories = item.get("categories")
                label = "+".join(categories) if isinstance(categories, list) else phase
                result.append({
                    "label": label,
                    "cwd": str(item.get("working_directory") or "."),
                    "command": str(item.get("command") or ""),
                    "returncode": item.get("returncode"),
                    "timed_out": item.get("timed_out"),
                    "repeat_requested": 2,
                    "repeat_actual": item.get("repeat_actual"),
                    "stdout_path": str(path.resolve()),
                    "stdout_sha256": _sha256_file(path),
                })
            return result

        evidence = {
            "schema_version": 1,
            "before": records("before", calibration["before"]["commands"]),
            "after": records("after", verification["model"]["commands"]),
        }
        # Reuse delivery's public contract here, so an invalid row is stopped
        # before the workbook transaction begins.
        verify_result_from_evidence(evidence, instance_root=self.instance_root)
        return evidence

    def _exporting(self, _record: WorkflowRecord) -> dict[str, Any]:
        review = self._accepted_review()
        prepared = self._load_artifact("preparing")["payload"]
        publication = self._load_artifact("publishing")["payload"]["publication"]
        checking = self._load_artifact("checking")["payload"]
        solver = self._load_artifact("solver-execute")["payload"]["result"]
        evidence = self._verification_evidence()
        verify_result, _normalized = verify_result_from_evidence(
            evidence, instance_root=self.instance_root
        )
        checkout = f"C:\\GoTask\\{self.task.sample_id}"
        dockerfile_name = f"{self.task.sample_id}_Dockerfile"
        command_lines = [
            f"git clone --branch {self.task.sample_id} --single-branch {self.config.publication_remote} {checkout}",
            f"Set-Location {checkout}",
            f"docker build --pull=false --tag {self.task.sample_id} .",
            f"docker run --rm {self.task.sample_id}",
            f"working_directory={self.task.verification.working_directory}",
        ]
        for category, commands in (
            ("target", self.task.verification.target),
            ("unit", self.task.verification.unit),
            ("integration", self.task.verification.integration),
            ("regression", self.task.verification.regression),
        ):
            command_lines.extend(f"{category}: {command}" for command in commands)
        repository = self.task.repository.removesuffix(".git")
        run_id = self.workflow_id
        trajectory_name = f"{self.task.sample_id}_{run_id}_trajectory.jsonl"
        row = {
            "Sample_id": self.task.sample_id,
            "Bug_id": self.task.base_commit[:8],
            "session_id": str(solver["session_id"]),
            "Task_type": self.task.task_type,
            "Bug_category": (
                self.task.bug_category
                if self.task.bug_category in BUG_CATEGORIES
                else "other"
            ),
            "repo + setup": (
                f"{self.config.publication_remote}; branch={self.task.sample_id}; "
                f"commit={publication['remote_sha']}; Dockerfile attachment={dockerfile_name}; "
                f"git clone --branch {self.task.sample_id} --single-branch "
                f"{self.config.publication_remote} {checkout}; "
                f"docker build --pull=false --tag {self.task.sample_id} {checkout}; "
                f"docker run --rm {self.task.sample_id}"
            ),
            "唯一性判断": "C、D、样本编号与仓库分配在冻结题库中唯一",
            "go_version": self.go_version_reader(),
            "repro_determinism": "deterministic",
            "user_query": self.task.prompt,
            "trajectory": trajectory_name,
            "verify_cmds": "\n".join(command_lines),
            "gold_root_cause": self.task.gold_root_cause,
            "gold_patch": f"{repository}/commit/{self.task.fix_commit}",
            "success_criteria": self.task.success_criteria,
            "verify_result": verify_result,
            "harness": "codex-cli windows-v2",
            "generator_model": "model_hub/glm-52-coding",
        }
        row_path = self.artifacts / "delivery-row.json"
        evidence_path = self.artifacts / "delivery-evidence.json"
        _atomic_json(row_path, row)
        _atomic_json(evidence_path, evidence)
        trajectory = _inside(
            self.instance_root, checking["trajectory_path"], "trajectory"
        )
        receipt = self.delivery_exporter(
            instance_root=self.instance_root,
            row_json=row_path,
            evidence_json=evidence_path,
            trajectory_source=trajectory,
            dockerfile_source=_inside(
                self.instance_root, prepared["baseline_root"], "public bug tree"
            ) / "Dockerfile",
            template_path=self.config.delivery_template,
            run_id=run_id,
            builder_path=self.config.delivery_builder,
            node_executable=self.config.node_executable,
            artifact_tool_node_modules=Path(self.config.artifact_tool_node_modules),
        )
        if (
            receipt.get("sample_id") != self.task.sample_id
            or receipt.get("run_id") != run_id
            or receipt.get("trajectory_sha256") != checking["trajectory_sha256"]
            or receipt.get("dockerfile_name") != dockerfile_name
            or receipt.get("dockerfile_sha256")
            != prepared.get("dockerfile", {}).get("sha256")
        ):
            raise PipelineError("正式交付收据未绑定当前样本、Dockerfile 或轨迹")
        self._write_artifact("exporting", {
            "delivery": receipt,
            "publication_remote_sha": publication["remote_sha"],
            "review_bundle_sha256": review["review_bundle_sha256"],
        })
        return self._compact("exporting")

    def _cleaning(self, _record: WorkflowRecord) -> dict[str, Any]:
        if self._artifact_path("cleaning").is_file():
            return self._compact("cleaning")
        publication = self._load_artifact("publishing")["payload"]["publication"]
        delivery = self._load_artifact("exporting")["payload"]["delivery"]
        if publication.get("remote_verified") is not True or not delivery.get("receipt_path"):
            raise PipelineError("远端发布和正式交付未完成，禁止清理")
        targets = [
            _remove_owned_tree(self.config.paths.source_root, self.source_attempt),
            _remove_owned_tree(self.config.paths.work_root, self.work_attempt),
            _remove_owned_tree(self.config.paths.cache_root, self.cache_attempt),
            _remove_owned_tree(self.config.paths.temp_root, self.temp_attempt),
        ]
        self._write_artifact("cleaning", {
            "targets": targets,
            "delivery_receipt_path": str(delivery["receipt_path"]),
            "delivery_receipt_sha256": _sha256_file(Path(delivery["receipt_path"])),
            "publication_remote_sha": publication["remote_sha"],
            "formal_delivery_preserved": True,
        })
        return self._compact("cleaning")

    def _compact(self, name: str) -> dict[str, Any]:
        path = self._artifact_path(name)
        artifact = self._load_artifact(name)
        return {
            "schema_version": 1,
            "task_id": self.task.task_id,
            "sample_id": self.task.sample_id,
            "workflow_id": self.workflow_id,
            "artifact": _relative_to(self.instance_root, path, name),
            "artifact_sha256": _sha256_file(path),
            "payload_sha256": artifact["payload_sha256"],
        }


__all__ = ["PipelineError", "ProductionPipeline"]
