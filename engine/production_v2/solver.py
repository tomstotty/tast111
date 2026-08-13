"""Windows 原生、一次性 Codex CLI 执行器。

模块只负责把一份已经冻结的题面交给 Codex CLI 一次，并绑定 CLI 写入实例专属
``CODEX_HOME/sessions`` 的原始会话文件。它不调用 shell、WSL、Docker 或数据库，
也不包含任何重试入口；共享用户 profile、Skills 和 sessions 会 fail closed。
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
import subprocess
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence


FIXED_CODEX_ARGUMENTS = (
    "exec",
    "--json",
    "--strict-config",
    "--ignore-rules",
    "--skip-git-repo-check",
    "--sandbox",
    "danger-full-access",
    "--config",
    "model_provider=super_relay",
    "--config",
    "skills.include_instructions=false",
    "--config",
    "include_apps_instructions=false",
    "--config",
    "include_collaboration_mode_instructions=false",
    "--config",
    "skills.bundled.enabled=false",
    "--config",
    "orchestrator.skills.enabled=false",
    "--config",
    "orchestrator.mcp.enabled=false",
    "--disable",
    "plugins",
    "--disable",
    "apps",
    "--disable",
    "remote_plugin",
    "--disable",
    "skill_search",
    "--disable",
    "skill_mcp_dependency_install",
    "--model",
    "model_hub/glm-52-coding",
)

MODEL_SLUG = "model_hub/glm-52-coding"
DEFAULT_MODEL_CATALOG_PATH = (
    Path(__file__).resolve().parents[1] / "config" / "codex-model-catalog.json"
)
APPLY_PATCH_PROBE_FILENAME = "codex-apply-patch-probe.txt"
APPLY_PATCH_PROBE_BEFORE = b"before\n"
APPLY_PATCH_PROBE_AFTER = b"after\n"
APPLY_PATCH_PROBE_PATCH = """*** Begin Patch
*** Update File: codex-apply-patch-probe.txt
@@
-before
+after
*** End Patch"""

STDOUT_ARTIFACT = "codex-events.jsonl"
STDERR_ARTIFACT = "codex.stderr.log"
TRAJECTORY_ARTIFACT = "trajectory.jsonl"
REQUEST_ARTIFACT = "solver-invocation-request.json"
CLAIM_ARTIFACT = "solver-invocation-claim.json"
RESULT_ARTIFACT = "solver-result.json"

FORBIDDEN_WORKSPACE_COMPONENTS = frozenset(
    {
        ".agents",
        ".aider",
        ".codex",
        ".continue",
        ".cursor",
        ".factory",
        ".windsurf",
    }
)
BASELINE_COMMIT_MESSAGE = "Baseline source"
FORBIDDEN_WORKSPACE_FILES = frozenset(
    {
        "agent-prompt.txt",
        "codex-command.json",
        "controller-review-validation.json",
        "controller-review.json",
        "gold.patch",
        "qc-trajectory.jsonl",
        "solver-invocation-claim.json",
        "solver-invocation-request.json",
        "solver-result.json",
        "task-agent-launch.json",
        "technical-failure-rejection.json",
        "trajectory-audit.json",
        "trajectory.jsonl",
    }
)


class SolverError(RuntimeError):
    """执行前置条件或一次性调用契约不成立。"""


@dataclass(frozen=True)
class CodexLauncher:
    """不经 shell 启动 Codex 所需的 argv 前缀。"""

    kind: str
    argv_prefix: tuple[str, ...]
    discovered_from: str

    def __post_init__(self) -> None:
        if self.kind not in {"native-exe", "npm-node"}:
            raise SolverError(f"未知 Codex launcher 类型: {self.kind}")
        expected = 1 if self.kind == "native-exe" else 2
        if len(self.argv_prefix) != expected or not all(self.argv_prefix):
            raise SolverError("Codex launcher argv_prefix 结构不合法")


@dataclass(frozen=True)
class FrozenPrompt:
    path: Path
    text: str
    source_bytes: int
    source_sha256: str
    argument_bytes: int
    argument_sha256: str


@dataclass(frozen=True)
class FrozenModelCatalog:
    """已校验且将以冻结路径传给 Codex 的模型目录。"""

    path: Path
    text: str
    source_bytes: int
    source_sha256: str
    config_argument: str


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _sha256_bytes(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def _is_link_or_reparse(path: Path) -> bool:
    info = path.lstat()
    attributes = getattr(info, "st_file_attributes", 0)
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    return stat.S_ISLNK(info.st_mode) or bool(attributes & reparse_flag)


def _require_regular_file(path: Path, label: str) -> Path:
    resolved = path.resolve()
    if (
        not resolved.is_file()
        or _is_link_or_reparse(path)
        or not stat.S_ISREG(resolved.stat().st_mode)
    ):
        raise SolverError(f"{label} 必须是普通文件: {path}")
    return resolved


def resolve_codex_launcher(*, path_env: str | None = None) -> CodexLauncher:
    """优先使用完整 npm 安装，避开 WindowsApps 中不可执行的别名。

    npm shim 仅用于定位安装目录；实际仍以 argv 直接执行 ``node.exe`` 与
    ``codex.js``，不会让 ``cmd.exe`` 解释题面。PATH 中没有有效 npm 安装时
    才回退到原生 ``codex.exe``。
    """

    search_path = os.environ.get("PATH", "") if path_env is None else path_env
    shim = shutil.which("codex.cmd", path=search_path)
    if shim:
        try:
            shim_path = _require_regular_file(Path(shim), "codex.cmd")
            if shim_path.suffix.lower() != ".cmd":
                raise SolverError("codex.cmd 解析结果不是 .cmd")
            node = _require_regular_file(
                shim_path.parent / "node.exe", "npm 同目录 node.exe"
            )
            script = _require_regular_file(
                shim_path.parent
                / "node_modules"
                / "@openai"
                / "codex"
                / "bin"
                / "codex.js",
                "npm Codex JavaScript 入口",
            )
        except SolverError:
            # 一个残缺 shim 不是可用 npm 安装；仍允许使用 PATH 中真实原生版本。
            pass
        else:
            return CodexLauncher(
                "npm-node",
                (str(node), str(script)),
                str(shim_path),
            )

    executable = shutil.which("codex.exe", path=search_path)
    if executable:
        resolved = _require_regular_file(Path(executable), "codex.exe")
        if resolved.suffix.lower() != ".exe":
            raise SolverError("codex.exe 解析结果不是 .exe")
        return CodexLauncher("native-exe", (str(resolved),), str(resolved))
    raise SolverError("PATH 中未找到有效 npm Codex 安装或 codex.exe")


def _toml_string(value: str) -> str:
    """JSON 字符串字面量也是 Codex 配置覆盖所接受的 TOML 基本字符串。"""

    return json.dumps(value, ensure_ascii=False)


def freeze_model_catalog(
    catalog_path: Path | str = DEFAULT_MODEL_CATALOG_PATH,
) -> FrozenModelCatalog:
    """冻结并验证当前正式模型所需的 Windows 工具元数据。"""

    path = _require_regular_file(Path(catalog_path), "Codex model catalog")
    raw = path.read_bytes()
    try:
        text = raw.decode("utf-8")
        value = json.loads(text)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise SolverError("Codex model catalog 必须是 UTF-8 JSON") from exc
    if not isinstance(value, dict) or not isinstance(value.get("models"), list):
        raise SolverError("Codex model catalog 必须包含 models 数组")
    matches = [
        item
        for item in value["models"]
        if isinstance(item, dict) and item.get("slug") == MODEL_SLUG
    ]
    if len(matches) != 1:
        raise SolverError(f"Codex model catalog 必须恰好定义一次 {MODEL_SLUG}")
    model = matches[0]
    if model.get("shell_type") != "shell_command":
        raise SolverError("正式模型的 shell_type 必须是 shell_command")
    if model.get("apply_patch_tool_type") != "freeform":
        raise SolverError("正式模型的 apply_patch_tool_type 必须是 freeform")
    base_instructions = model.get("base_instructions")
    if (
        not isinstance(base_instructions, str)
        or "windows" not in base_instructions.casefold()
        or "powershell" not in base_instructions.casefold()
        or "apply_patch" not in base_instructions
    ):
        raise SolverError(
            "正式模型必须提供包含 Windows、PowerShell 与 apply_patch 的基础说明"
        )
    return FrozenModelCatalog(
        path=path,
        text=text,
        source_bytes=len(raw),
        source_sha256=_sha256_bytes(raw),
        config_argument=f"model_catalog_json={_toml_string(str(path))}",
    )


def freeze_prompt(prompt_path: Path | str) -> FrozenPrompt:
    path = _require_regular_file(Path(prompt_path), "冻结题面")
    raw = path.read_bytes()
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise SolverError("冻结题面必须是 UTF-8") from exc
    if not text.strip():
        raise SolverError("冻结题面不能为空")
    if "\x00" in text:
        raise SolverError("冻结题面不能包含 NUL")
    argument = text.encode("utf-8")
    return FrozenPrompt(
        path=path,
        text=text,
        source_bytes=len(raw),
        source_sha256=_sha256_bytes(raw),
        argument_bytes=len(argument),
        argument_sha256=_sha256_bytes(argument),
    )


def build_codex_argv(
    launcher: CodexLauncher,
    prompt: FrozenPrompt | str,
    model_catalog: FrozenModelCatalog | None = None,
) -> list[str]:
    text = prompt.text if isinstance(prompt, FrozenPrompt) else prompt
    if not isinstance(text, str) or not text.strip() or "\x00" in text:
        raise SolverError("Codex 题面参数必须是非空字符串且不能含 NUL")
    catalog = model_catalog or freeze_model_catalog()
    return [
        *launcher.argv_prefix,
        *FIXED_CODEX_ARGUMENTS,
        "--config",
        catalog.config_argument,
        text,
    ]


def _run_git(root: Path, *arguments: str) -> str:
    completed = subprocess.run(
        ["git", "-C", str(root), *arguments],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        shell=False,
    )
    if completed.returncode != 0:
        raise SolverError(
            f"求解工作区的单基线 Git 校验失败: {' '.join(arguments)}: "
            f"{completed.stderr.strip()}"
        )
    return completed.stdout


def _sanitized_git_state(root: Path, *, require_clean: bool) -> dict[str, str]:
    git_dir = root / ".git"
    if not git_dir.is_dir() or _is_link_or_reparse(git_dir):
        raise SolverError("求解工作区必须带一个普通的单基线 .git 目录")
    count = _run_git(root, "rev-list", "--count", "HEAD").strip()
    subject = _run_git(root, "log", "-1", "--format=%s").strip()
    head = _run_git(root, "rev-parse", "HEAD").strip()
    remotes = _run_git(root, "remote").strip()
    tags = _run_git(root, "tag", "--list").strip()
    status = _run_git(root, "status", "--porcelain=v1", "--untracked-files=all")
    if count != "1" or subject != BASELINE_COMMIT_MESSAGE:
        raise SolverError("求解工作区只能有一个中性 Baseline source 提交")
    if remotes or tags:
        raise SolverError("求解工作区不得保留 remote 或 tag")
    if require_clean and status.strip():
        raise SolverError("求解工作区在 CLI 启动前必须是干净单基线")
    return {"head": head, "status": status}


def validate_solver_workspace(
    workspace: Path | str,
    *,
    require_clean: bool = True,
    forbidden_commit_shas: Sequence[str] = (),
) -> Path:
    """确认工作区只暴露可用于 ``git diff`` 的中性单基线历史。"""

    root = Path(workspace).resolve()
    if not root.is_dir() or _is_link_or_reparse(root):
        raise SolverError(f"求解工作区必须是真实目录: {root}")

    for sha in forbidden_commit_shas:
        if len(sha) != 40 or any(character not in "0123456789abcdef" for character in sha):
            raise SolverError("禁止提交身份必须是完整小写 SHA")

    for current_value, directory_names, file_names in os.walk(root, followlinks=False):
        current = Path(current_value)
        if current == root / ".git" or root / ".git" in current.parents:
            # Git 自身目录必须真实存在，但不把内部对象名误当作项目内容扫描。
            for name in [*directory_names, *file_names]:
                child = current / name
                if _is_link_or_reparse(child):
                    raise SolverError("求解工作区 .git 内含链接或重解析点")
            continue
        for name in [*directory_names, *file_names]:
            child = current / name
            relative = child.relative_to(root).as_posix()
            lowered = name.casefold()
            if lowered in FORBIDDEN_WORKSPACE_COMPONENTS:
                raise SolverError(f"求解工作区含禁止的内部目录或元数据: {relative}")
            if name in file_names and lowered in FORBIDDEN_WORKSPACE_FILES:
                raise SolverError(f"求解工作区含禁止的内部文件: {relative}")
            if _is_link_or_reparse(child):
                raise SolverError(f"求解工作区含链接或重解析点: {relative}")
            if name in file_names and forbidden_commit_shas:
                content = child.read_bytes()
                if any(sha.encode("ascii") in content for sha in forbidden_commit_shas):
                    raise SolverError(f"求解工作区暴露上游 C/D 提交身份: {relative}")
    _sanitized_git_state(root, require_clean=require_clean)
    return root


def _exclusive_write(path: Path, content: bytes) -> None:
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    flags |= getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(path, flags, 0o600)
    except OSError as exc:
        raise SolverError(f"无法独占创建执行产物: {path}") from exc
    try:
        offset = 0
        while offset < len(content):
            try:
                written = os.write(descriptor, content[offset:])
            except OSError as exc:
                raise SolverError(f"写入执行产物失败: {path}") from exc
            if written <= 0:
                raise SolverError(f"写入未完成: {path}")
            offset += written
        try:
            os.fsync(descriptor)
        except OSError as exc:
            raise SolverError(f"同步执行产物失败: {path}") from exc
    finally:
        os.close(descriptor)


def _json_bytes(value: Mapping[str, Any]) -> bytes:
    return (
        json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2) + "\n"
    ).encode("utf-8")


def _read_jsonl(content: bytes, label: str) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for line_number, raw_line in enumerate(content.splitlines(), start=1):
        if not raw_line.strip():
            continue
        try:
            value = json.loads(raw_line.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise SolverError(f"{label} 第 {line_number} 行不是 UTF-8 JSON") from exc
        if not isinstance(value, dict):
            raise SolverError(f"{label} 第 {line_number} 行不是 JSON 对象")
        records.append(value)
    return records


def _stdout_identity(content: bytes) -> tuple[str, list[str]]:
    records = _read_jsonl(content, "Codex stdout")
    thread_ids = [
        item.get("thread_id")
        for item in records
        if item.get("type") == "thread.started"
    ]
    if (
        len(thread_ids) != 1
        or not isinstance(thread_ids[0], str)
        or not thread_ids[0].strip()
    ):
        raise SolverError("Codex stdout 必须恰好包含一个有效 thread.started")

    messages: list[str] = []
    for item in records:
        payload = item.get("payload") if isinstance(item.get("payload"), dict) else {}
        if item.get("type") == "user_message":
            message = item.get("message")
        elif item.get("type") == "event_msg" and payload.get("type") == "user_message":
            message = payload.get("message")
        else:
            continue
        if not isinstance(message, str):
            raise SolverError("Codex stdout 的用户题面事件缺少字符串 message")
        messages.append(message)
    if len(messages) > 1:
        raise SolverError("Codex stdout 含多条用户题面事件")
    turn_started = sum(item.get("type") == "turn.started" for item in records)
    turn_completed = sum(item.get("type") == "turn.completed" for item in records)
    turn_failed = sum(item.get("type") == "turn.failed" for item in records)
    if turn_started != 1 or turn_completed != 1 or turn_failed != 0:
        raise SolverError(
            "Codex stdout 必须恰好一轮成功 turn: "
            f"started={turn_started}, completed={turn_completed}, failed={turn_failed}"
        )
    return thread_ids[0], messages


def _session_meta_id(records: Sequence[Mapping[str, Any]]) -> str:
    if not records:
        raise SolverError("Codex session rollout 为空")
    first = records[0]
    payload = first.get("payload") if isinstance(first.get("payload"), dict) else {}
    session_id = payload.get("session_id")
    legacy_id = payload.get("id")
    values = [value for value in (session_id, legacy_id) if isinstance(value, str) and value]
    if first.get("type") != "session_meta" or not values or len(set(values)) != 1:
        raise SolverError("Codex session rollout 的 session_meta 身份无效")
    return values[0]


def _rollout_identity(content: bytes, expected_session_id: str) -> list[str]:
    records = _read_jsonl(content, "Codex session rollout")
    if _session_meta_id(records) != expected_session_id:
        raise SolverError("Codex session rollout 与 stdout thread_id 不一致")
    messages: list[str] = []
    for item in records:
        payload = item.get("payload") if isinstance(item.get("payload"), dict) else {}
        if item.get("type") != "event_msg" or payload.get("type") != "user_message":
            continue
        message = payload.get("message")
        if not isinstance(message, str):
            raise SolverError("Codex session rollout 的 user_message 缺少字符串 message")
        messages.append(message)
    if len(messages) != 1:
        raise SolverError(
            f"Codex session rollout 必须恰好含一条用户题面事件，实际 {len(messages)}"
        )
    starts = [
        payload.get("turn_id")
        for item in records
        for payload in [item.get("payload") if isinstance(item.get("payload"), dict) else {}]
        if item.get("type") == "event_msg" and payload.get("type") == "task_started"
    ]
    completes = [
        payload.get("turn_id")
        for item in records
        for payload in [item.get("payload") if isinstance(item.get("payload"), dict) else {}]
        if item.get("type") == "event_msg" and payload.get("type") == "task_complete"
    ]
    if len(starts) != 1 or len(completes) != 1 or starts[0] != completes[0]:
        raise SolverError(
            "Codex session rollout 必须恰好一轮完整任务且身份一致"
        )
    return messages


def _find_session_rollout(sessions_root: Path, session_id: str) -> Path:
    root = sessions_root.resolve()
    if not root.is_dir() or _is_link_or_reparse(root):
        raise SolverError(f"Codex sessions 目录不存在或不是普通目录: {root}")
    matches: list[Path] = []
    target = session_id.casefold()
    for current_value, directory_names, file_names in os.walk(root, followlinks=False):
        current = Path(current_value)
        directory_names[:] = [
            name
            for name in directory_names
            if not _is_link_or_reparse(current / name)
        ]
        for name in file_names:
            if not name.lower().endswith(".jsonl") or target not in name.casefold():
                continue
            candidate = current / name
            if _is_link_or_reparse(candidate) or not candidate.is_file():
                continue
            try:
                records = _read_jsonl(candidate.read_bytes(), "Codex session 候选")
                candidate_id = _session_meta_id(records)
            except SolverError:
                continue
            if candidate_id == session_id:
                matches.append(candidate.resolve())
    if len(matches) != 1:
        raise SolverError(
            f"必须按 thread_id 定位唯一 Codex session rollout，实际 {len(matches)}"
        )
    return matches[0]


def _default_sessions_root(environment: Mapping[str, str]) -> Path:
    codex_home = environment.get("CODEX_HOME")
    if not codex_home:
        raise SolverError("缺少独立 CODEX_HOME，无法定位 Codex sessions")
    return Path(codex_home) / "sessions"


def _contains_path(raw: bytes, path: Path) -> bool:
    text = raw.decode("utf-8", errors="replace").casefold()
    value = str(path.resolve()).casefold()
    return value in text or value.replace("\\", "/") in text


def _validate_profile_isolation(
    trajectory: bytes,
    *,
    codex_home: Path,
    forbidden_codex_homes: Sequence[Path],
) -> None:
    """Reject a rollout assembled from the controller's profile or Skills."""

    if b"<skills_instructions>" in trajectory.lower():
        raise SolverError("Codex trajectory 注入了 Skills；CLI profile 未实现严格隔离")
    for forbidden in forbidden_codex_homes:
        if forbidden != codex_home and _contains_path(trajectory, forbidden):
            raise SolverError("Codex trajectory 泄漏了控制器 CODEX_HOME 路径")


def _subprocess_bytes(value: bytes | str | None) -> bytes:
    if value is None:
        return b""
    if isinstance(value, bytes):
        return value
    # 正常的 binary subprocess 永远返回 bytes；这里只为兼容异常对象或测试替身。
    return value.encode("utf-8")


def _normalize_pathext(value: str | None) -> str:
    entries: list[str] = []
    seen: set[str] = set()
    for raw in (value or "").split(";"):
        item = raw.strip()
        if not item:
            continue
        if not item.startswith("."):
            item = f".{item}"
        normalized = item.upper()
        if normalized not in seen:
            entries.append(normalized)
            seen.add(normalized)
    for required in (".EXE", ".BAT", ".CMD"):
        if required not in seen:
            entries.append(required)
            seen.add(required)
    return ";".join(entries)


def _sanitize_windows_path(value: str | None) -> str:
    """移除父 Codex 会话遗留的临时 helper，保留稳定工具目录。"""

    entries: list[str] = []
    seen: set[str] = set()
    for raw in (value or "").split(os.pathsep):
        item = raw.strip()
        if not item:
            continue
        normalized = item.replace("/", "\\").casefold().rstrip("\\")
        if "\\.codex\\tmp\\arg0\\codex-arg0" in normalized:
            continue
        if normalized not in seen:
            entries.append(item)
            seen.add(normalized)
    return os.pathsep.join(entries)


def _invoke_apply_patch_probe(
    argv: Sequence[str],
    *,
    cwd: Path,
    environment: Mapping[str, str],
    timeout_seconds: int,
) -> subprocess.CompletedProcess[bytes]:
    """本地 helper 探针；隐藏模式不创建 session，也不发起模型请求。"""

    return subprocess.run(
        list(argv),
        cwd=str(cwd),
        env=dict(environment),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=timeout_seconds,
        check=False,
        shell=False,
    )


def probe_apply_patch(
    launcher: CodexLauncher,
    *,
    environment: Mapping[str, str],
    timeout_seconds: int = 20,
) -> dict[str, Any]:
    """用 Codex 内置隐藏入口在临时文件上验证一次精确 patch。"""

    if timeout_seconds < 1:
        raise SolverError("apply_patch 探针超时必须是正整数")
    configured_temp = environment.get("TEMP") or environment.get("TMP")
    temp_parent = (
        str(Path(configured_temp).resolve())
        if configured_temp and Path(configured_temp).is_dir()
        else None
    )
    patch_bytes = APPLY_PATCH_PROBE_PATCH.encode("utf-8")
    argv = [
        *launcher.argv_prefix,
        "--codex-run-as-apply-patch",
        APPLY_PATCH_PROBE_PATCH,
    ]
    try:
        with tempfile.TemporaryDirectory(
            prefix="codex-apply-patch-probe-", dir=temp_parent
        ) as temporary:
            root = Path(temporary)
            target = root / APPLY_PATCH_PROBE_FILENAME
            target.write_bytes(APPLY_PATCH_PROBE_BEFORE)
            try:
                completed = _invoke_apply_patch_probe(
                    argv,
                    cwd=root,
                    environment=environment,
                    timeout_seconds=timeout_seconds,
                )
            except subprocess.TimeoutExpired as exc:
                raise SolverError("Codex apply_patch 本地探针超时") from exc
            except OSError as exc:
                raise SolverError(
                    f"Codex apply_patch 本地探针无法启动: {type(exc).__name__}: {exc}"
                ) from exc
            stdout = _subprocess_bytes(completed.stdout)
            stderr = _subprocess_bytes(completed.stderr)
            actual = target.read_bytes() if target.is_file() else b""
            if completed.returncode != 0 or actual != APPLY_PATCH_PROBE_AFTER:
                detail = stderr.decode("utf-8", errors="replace").strip()
                if not detail:
                    detail = stdout.decode("utf-8", errors="replace").strip()
                suffix = f": {detail}" if detail else ""
                raise SolverError(
                    "Codex apply_patch 本地探针未完成精确修改"
                    f" (returncode={completed.returncode}){suffix}"
                )
    except OSError as exc:
        raise SolverError(f"Codex apply_patch 临时探针目录不可用: {exc}") from exc

    return {
        "schema_version": 1,
        "status": "passed",
        "checked_at": _utc_now(),
        "launcher_kind": launcher.kind,
        "patch_sha256": _sha256_bytes(patch_bytes),
        "before_sha256": _sha256_bytes(APPLY_PATCH_PROBE_BEFORE),
        "after_sha256": _sha256_bytes(APPLY_PATCH_PROBE_AFTER),
        "returncode": 0,
    }


def _invoke_codex(
    argv: Sequence[str],
    *,
    cwd: Path,
    environment: Mapping[str, str],
    timeout_seconds: int,
) -> subprocess.CompletedProcess[bytes]:
    """Single production spawn point, separated so tests never mock Git checks."""

    return subprocess.run(
        list(argv),
        cwd=str(cwd),
        env=dict(environment),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=timeout_seconds,
        check=False,
        shell=False,
    )


class WindowsCodexSolver:
    """在一个工作区中消费一次、且仅一次 Codex CLI 调用。"""

    def __init__(
        self,
        *,
        codex_home: Path | str,
        launcher: CodexLauncher | None = None,
        model_catalog_path: Path | str = DEFAULT_MODEL_CATALOG_PATH,
        sessions_root: Path | str | None = None,
        timeout_seconds: int = 1800,
        environment: Mapping[str, str] | None = None,
        credential_environment_variable: str = "SUPER_RELAY_KEY",
    ) -> None:
        if timeout_seconds < 1:
            raise SolverError("timeout_seconds 必须是正整数")
        source_environment = dict(os.environ if environment is None else environment)
        isolated_home = Path(codex_home).resolve()
        if not isolated_home.is_dir() or _is_link_or_reparse(isolated_home):
            raise SolverError("Codex CLI 的独立 CODEX_HOME 必须是普通目录")
        profile_root = isolated_home.parent
        if isolated_home.name.casefold() != ".codex":
            raise SolverError("独立 CODEX_HOME 必须是实例 cli-profile 下的 .codex 目录")
        config_path = isolated_home / "config.toml"
        if not config_path.is_file():
            raise SolverError("独立 CODEX_HOME 缺少最小 config.toml")
        try:
            config_text = config_path.read_text(encoding="utf-8")
        except OSError as exc:
            raise SolverError("独立 CODEX_HOME 的 config.toml 不可读") from exc
        required_config = {
            "include_apps_instructions = false",
            "include_collaboration_mode_instructions = false",
            "[skills]",
            "include_instructions = false",
            "[skills.bundled]",
            "[orchestrator.skills]",
            "[orchestrator.mcp]",
            "enabled = false",
        }
        if not required_config.issubset(set(config_text.splitlines())):
            raise SolverError("独立 CODEX_HOME 未关闭 Skills/Apps/协作上下文注入")
        forbidden_codex_homes: list[Path] = []
        inherited_codex_home = source_environment.get("CODEX_HOME")
        if inherited_codex_home:
            candidate = Path(inherited_codex_home).resolve()
            if candidate != isolated_home:
                forbidden_codex_homes.append(candidate)
        inherited_profile = source_environment.get("USERPROFILE")
        if inherited_profile:
            candidate = (Path(inherited_profile).resolve() / ".codex").resolve()
            if candidate != isolated_home:
                forbidden_codex_homes.append(candidate)
        controller_codex_home = source_environment.get(
            "GO_FACTORY_CONTROLLER_CODEX_HOME"
        )
        if controller_codex_home:
            candidate = Path(controller_codex_home).resolve()
            if candidate != isolated_home:
                forbidden_codex_homes.append(candidate)
        allowed_names = {
            "PATH", "PATHEXT", "SYSTEMROOT", "WINDIR",
            "HOMEDRIVE", "HOMEPATH", "HOME", "TEMP", "TMP", "TMPDIR",
            "APPDATA", "LOCALAPPDATA", "LANG", "LC_ALL", "TZ",
            "GOCACHE", "GOMODCACHE", "GOPATH", "GOTOOLCHAIN",
            credential_environment_variable,
        }
        canonical_names = {name.casefold(): name for name in allowed_names}
        self.environment = {}
        for key, value in source_environment.items():
            canonical = canonical_names.get(key.casefold())
            if canonical is not None:
                self.environment[canonical] = value
        self.environment["PATH"] = _sanitize_windows_path(
            self.environment.get("PATH")
        )
        self.environment["PATHEXT"] = _normalize_pathext(
            self.environment.get("PATHEXT")
        )
        appdata = profile_root / "AppData" / "Roaming"
        localappdata = profile_root / "AppData" / "Local"
        for directory in (appdata, localappdata, isolated_home / "sessions"):
            directory.mkdir(parents=True, exist_ok=True)
        self.environment.update({
            "CODEX_HOME": str(isolated_home),
            "USERPROFILE": str(profile_root),
            "HOME": str(profile_root),
            "APPDATA": str(appdata),
            "LOCALAPPDATA": str(localappdata),
        })
        drive, tail = os.path.splitdrive(str(profile_root))
        if drive:
            self.environment["HOMEDRIVE"] = drive
            self.environment["HOMEPATH"] = tail or "\\"
        self.launcher = launcher
        self.model_catalog_path = Path(model_catalog_path)
        expected_sessions = (isolated_home / "sessions").resolve()
        configured_sessions = (
            Path(sessions_root).resolve() if sessions_root is not None else expected_sessions
        )
        if configured_sessions != expected_sessions:
            raise SolverError("sessions_root 必须严格位于独立 CODEX_HOME/sessions")
        self.codex_home = isolated_home
        self.forbidden_codex_homes = tuple(dict.fromkeys(forbidden_codex_homes))
        self.sessions_root = configured_sessions
        self.timeout_seconds = timeout_seconds

    def execute_once(
        self,
        *,
        workspace: Path | str,
        prompt_path: Path | str,
        run_dir: Path | str,
        forbidden_commit_shas: Sequence[str] = (),
    ) -> dict[str, Any]:
        workspace_path = validate_solver_workspace(
            workspace,
            require_clean=True,
            forbidden_commit_shas=forbidden_commit_shas,
        )
        baseline_head = _sanitized_git_state(workspace_path, require_clean=True)["head"]
        prompt = freeze_prompt(prompt_path)
        launcher = self.launcher or resolve_codex_launcher(
            path_env=self.environment.get("PATH", "")
        )
        model_catalog = freeze_model_catalog(self.model_catalog_path)
        argv = build_codex_argv(launcher, prompt, model_catalog)

        artifact_root = Path(run_dir).resolve()
        if artifact_root == workspace_path or workspace_path in artifact_root.parents:
            raise SolverError("run artifacts 目录不能位于求解工作区内")
        paths = {
            "stdout": artifact_root / STDOUT_ARTIFACT,
            "stderr": artifact_root / STDERR_ARTIFACT,
            "trajectory": artifact_root / TRAJECTORY_ARTIFACT,
            "request": artifact_root / REQUEST_ARTIFACT,
            "claim": artifact_root / CLAIM_ARTIFACT,
            "result": artifact_root / RESULT_ARTIFACT,
        }
        for path in paths.values():
            if path.exists() or os.path.lexists(str(path)):
                raise SolverError(f"一次性 run 已含执行产物，禁止再次调用: {path.name}")

        # helper 探针不带 ``exec``、provider、model 或题面，因此不创建 session、
        # 不访问模型。只有它精确改好临时文件后，才允许形成正式 request/claim。
        apply_patch_preflight = probe_apply_patch(
            launcher,
            environment=self.environment,
        )
        try:
            current_catalog_sha256 = _sha256_bytes(model_catalog.path.read_bytes())
        except OSError as exc:
            raise SolverError("Codex model catalog 在探针后不可读") from exc
        if current_catalog_sha256 != model_catalog.source_sha256:
            raise SolverError("Codex model catalog 在探针期间发生变化")

        artifact_root.mkdir(parents=True, exist_ok=True)

        requested_at = _utc_now()
        request = {
            "schema_version": 1,
            "requested_at": requested_at,
            "launcher_kind": launcher.kind,
            "launcher_argv_count": len(launcher.argv_prefix),
            "argv": argv,
            "fixed_arguments": list(FIXED_CODEX_ARGUMENTS),
            "prompt_argument_count": 1,
            "prompt_argument_index": len(argv) - 1,
            "model_catalog": {
                "source": str(model_catalog.path),
                "source_bytes": model_catalog.source_bytes,
                "source_sha256": model_catalog.source_sha256,
                "slug": MODEL_SLUG,
                "config_argument_index": len(argv) - 2,
                "config_argument_sha256": _sha256_bytes(
                    model_catalog.config_argument.encode("utf-8")
                ),
            },
            "apply_patch_preflight": apply_patch_preflight,
            "prompt_source": str(prompt.path),
            "prompt_source_bytes": prompt.source_bytes,
            "prompt_source_sha256": prompt.source_sha256,
            "prompt_argument_bytes": prompt.argument_bytes,
            "prompt_argument_sha256": prompt.argument_sha256,
            "cwd": str(workspace_path),
            "shell": False,
            "stdin": "closed",
            "retry_count": 0,
            "profile_isolation": {
                "codex_home": str(self.codex_home),
                "sessions_root": str(self.sessions_root),
                "shared_profile_forbidden": True,
                "skills_injection_forbidden": True,
            },
        }
        request_bytes = _json_bytes(request)
        _exclusive_write(paths["request"], request_bytes)
        claim = {
            "schema_version": 1,
            "consumed": True,
            "invocation_limit": 1,
            "consumed_at": _utc_now(),
            "request_sha256": _sha256_bytes(request_bytes),
        }
        _exclusive_write(paths["claim"], _json_bytes(claim))

        started_at = _utc_now()
        returncode: int | None = None
        timed_out = False
        stdout = b""
        stderr = b""
        process_error: str | None = None
        try:
            completed = _invoke_codex(
                argv,
                cwd=workspace_path,
                environment=self.environment,
                timeout_seconds=self.timeout_seconds,
            )
            returncode = completed.returncode
            stdout = _subprocess_bytes(completed.stdout)
            stderr = _subprocess_bytes(completed.stderr)
        except subprocess.TimeoutExpired as exc:
            timed_out = True
            stdout = _subprocess_bytes(exc.stdout)
            stderr = _subprocess_bytes(exc.stderr)
            process_error = f"Codex CLI 超时: {self.timeout_seconds}s"
        except OSError as exc:
            process_error = f"Codex CLI 启动失败: {type(exc).__name__}: {exc}"
        finished_at = _utc_now()

        # 无论进程是否成功，都先封存它真正产生的原始字节。
        _exclusive_write(paths["stdout"], stdout)
        _exclusive_write(paths["stderr"], stderr)

        errors: list[str] = []
        if process_error:
            errors.append(process_error)
        if returncode not in {0, None}:
            errors.append(f"Codex CLI 非零退出: {returncode}")

        session_id: str | None = None
        source_rollout: Path | None = None
        trajectory_bytes: bytes | None = None
        stdout_prompt_count = 0
        rollout_prompt_count = 0
        prompt_evidence_source: str | None = None
        try:
            session_id, stdout_messages = _stdout_identity(stdout)
            stdout_prompt_count = len(stdout_messages)
            if stdout_messages and stdout_messages[0] != prompt.text:
                raise SolverError("Codex stdout 的唯一用户题面与冻结题面不一致")

            sessions_root = self.sessions_root or _default_sessions_root(self.environment)
            source_rollout = _find_session_rollout(sessions_root, session_id)
            trajectory_bytes = source_rollout.read_bytes()
            _validate_profile_isolation(
                trajectory_bytes,
                codex_home=self.codex_home,
                forbidden_codex_homes=self.forbidden_codex_homes,
            )
            rollout_messages = _rollout_identity(trajectory_bytes, session_id)
            rollout_prompt_count = len(rollout_messages)
            if rollout_messages[0] != prompt.text:
                raise SolverError("Codex session 的唯一用户题面与冻结题面不一致")

            if stdout_messages:
                prompt_evidence_source = "stdout-and-session-rollout"
            else:
                # 当前 Codex --json 通常不回显用户题面。此时用调用前独立落盘的
                # request（恰好一个 argv 题面）与 CLI 原始 rollout 共同证明。
                prompt_evidence_source = "invocation-request-and-session-rollout"
            _exclusive_write(paths["trajectory"], trajectory_bytes)
            if paths["trajectory"].read_bytes() != trajectory_bytes:
                raise SolverError("trajectory.jsonl 未能逐字节复制 Codex session")
        except (SolverError, OSError) as exc:
            errors.append(str(exc))

        try:
            validate_solver_workspace(
                workspace_path,
                require_clean=False,
                forbidden_commit_shas=forbidden_commit_shas,
            )
            if _sanitized_git_state(workspace_path, require_clean=False)["head"] != baseline_head:
                errors.append("Codex 调用期间改写了中性 baseline commit")
        except SolverError as exc:
            errors.append(f"执行后工作区检查失败: {exc}")
        try:
            if _sha256_bytes(prompt.path.read_bytes()) != prompt.source_sha256:
                errors.append("冻结题面在 Codex 调用期间发生变化")
        except OSError as exc:
            errors.append(f"冻结题面在 Codex 调用后不可读: {exc}")

        success = returncode == 0 and not timed_out and not errors
        result: dict[str, Any] = {
            "schema_version": 1,
            "status": "completed" if success else "technical_failed",
            "invocation_count": 1,
            "retry_count": 0,
            "started_at": started_at,
            "finished_at": finished_at,
            "returncode": returncode,
            "timed_out": timed_out,
            "session_id": session_id,
            "prompt_evidence": {
                "expected_user_prompt_count": 1,
                "stdout_user_prompt_count": stdout_prompt_count,
                "rollout_user_prompt_count": rollout_prompt_count,
                "source": prompt_evidence_source,
                "prompt_argument_sha256": prompt.argument_sha256,
                "invocation_request_sha256": _sha256_bytes(request_bytes),
            },
            "artifacts": {
                "stdout": {
                    "name": paths["stdout"].name,
                    "bytes": len(stdout),
                    "sha256": _sha256_bytes(stdout),
                },
                "stderr": {
                    "name": paths["stderr"].name,
                    "bytes": len(stderr),
                    "sha256": _sha256_bytes(stderr),
                },
                "trajectory": (
                    {
                        "name": paths["trajectory"].name,
                        "bytes": len(trajectory_bytes),
                        "sha256": _sha256_bytes(trajectory_bytes),
                        "source": str(source_rollout),
                        "copied_byte_for_byte": True,
                    }
                    if trajectory_bytes is not None and paths["trajectory"].is_file()
                    else None
                ),
            },
            "errors": errors,
        }
        _exclusive_write(paths["result"], _json_bytes(result))
        return result


def execute_codex_once(
    *,
    codex_home: Path | str,
    workspace: Path | str,
    prompt_path: Path | str,
    run_dir: Path | str,
    launcher: CodexLauncher | None = None,
    model_catalog_path: Path | str = DEFAULT_MODEL_CATALOG_PATH,
    sessions_root: Path | str | None = None,
    timeout_seconds: int = 1800,
    environment: Mapping[str, str] | None = None,
    credential_environment_variable: str = "SUPER_RELAY_KEY",
    forbidden_commit_shas: Sequence[str] = (),
) -> dict[str, Any]:
    """函数式入口；每次调用仍由 ``run_dir`` 的永久 claim 限制为一次。"""

    return WindowsCodexSolver(
        codex_home=codex_home,
        launcher=launcher,
        model_catalog_path=model_catalog_path,
        sessions_root=sessions_root,
        timeout_seconds=timeout_seconds,
        environment=environment,
        credential_environment_variable=credential_environment_variable,
    ).execute_once(
        workspace=workspace,
        prompt_path=prompt_path,
        run_dir=run_dir,
        forbidden_commit_shas=forbidden_commit_shas,
    )


__all__ = [
    "APPLY_PATCH_PROBE_AFTER",
    "APPLY_PATCH_PROBE_BEFORE",
    "APPLY_PATCH_PROBE_FILENAME",
    "APPLY_PATCH_PROBE_PATCH",
    "CLAIM_ARTIFACT",
    "DEFAULT_MODEL_CATALOG_PATH",
    "FIXED_CODEX_ARGUMENTS",
    "MODEL_SLUG",
    "REQUEST_ARTIFACT",
    "RESULT_ARTIFACT",
    "STDERR_ARTIFACT",
    "STDOUT_ARTIFACT",
    "TRAJECTORY_ARTIFACT",
    "CodexLauncher",
    "BASELINE_COMMIT_MESSAGE",
    "FrozenModelCatalog",
    "FrozenPrompt",
    "SolverError",
    "WindowsCodexSolver",
    "build_codex_argv",
    "execute_codex_once",
    "freeze_model_catalog",
    "freeze_prompt",
    "probe_apply_patch",
    "resolve_codex_launcher",
    "validate_solver_workspace",
]
