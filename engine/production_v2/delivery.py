"""Windows-native v2 formal delivery transaction.

The workbook writer is deliberately kept in the bundled
``@oai/artifact-tool`` runtime.  This module owns the evidence checks, the
byte-for-byte session copy, idempotency, and the small file transaction that
publishes one workbook row plus its trajectory.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import uuid
from pathlib import Path
from typing import Any, Mapping, Sequence


HEADERS: tuple[str, ...] = (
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
)

WORKBOOK_NAME = "Goleta-Go 专项数据生产.xlsx"
SHEET_NAME = "Goleta 生产数据"
MAX_CELL_CHARS = 30_000
SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
SAMPLE_ID = re.compile(r"^(bugfix|diagnosis)_([a-z0-9][a-z0-9-]*)_([0-9]{3})$")
BUG_ID = re.compile(r"^[0-9a-f]{8}$")
SHA256 = re.compile(r"^[0-9a-f]{64}$")
GOLD_PATCH = re.compile(
    r"^https://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/commit/[0-9a-f]{40}$"
)
FORBIDDEN_NARRATIVE = re.compile(
    r"(?:\bAI\s*Agent\b|\bautomation\b|\bautomated\b|\bharness\b|AI\s*智能体|自动化)",
    re.IGNORECASE,
)
GO_TEST = re.compile(r"(?<![A-Za-z0-9_.-])go\s+test\b", re.IGNORECASE)
COUNT_FLAG = re.compile(r"(?<!\S)-count(?:=|\s+)(\d+)(?!\S)")


class DeliveryError(RuntimeError):
    """The requested formal delivery is not evidence-bound or atomic."""


def _canonical_json(value: Any) -> bytes:
    return json.dumps(
        value,
        ensure_ascii=False,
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


def _is_link_or_reparse(path: Path) -> bool:
    info = path.lstat()
    attributes = getattr(info, "st_file_attributes", 0)
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    return stat.S_ISLNK(info.st_mode) or bool(attributes & reparse_flag)


def _require_regular_file(path: Path, label: str) -> Path:
    resolved = path.resolve(strict=True)
    if not resolved.is_file() or _is_link_or_reparse(path):
        raise DeliveryError(f"{label}必须是普通文件: {path}")
    return resolved


def _require_within(path: Path, root: Path, label: str) -> Path:
    resolved = path.resolve(strict=True)
    try:
        resolved.relative_to(root)
    except ValueError as exc:
        raise DeliveryError(f"{label}必须位于当前实例目录内: {resolved}") from exc
    return resolved


def _load_object(path: Path, label: str) -> dict[str, Any]:
    source = _require_regular_file(path, label)
    try:
        value = json.loads(source.read_text(encoding="utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise DeliveryError(f"{label}不是 UTF-8 JSON 对象: {path}") from exc
    if not isinstance(value, dict):
        raise DeliveryError(f"{label}必须是 JSON 对象")
    return value


def _trajectory_session_id(raw: bytes) -> str:
    for raw_line in raw.splitlines():
        if not raw_line.strip():
            continue
        try:
            event = json.loads(raw_line.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise DeliveryError("trajectory 首条非空记录不是 UTF-8 JSON") from exc
        if not isinstance(event, dict) or event.get("type") != "session_meta":
            raise DeliveryError("trajectory 首条非空记录必须是 session_meta")
        payload = event.get("payload")
        if not isinstance(payload, dict):
            raise DeliveryError("trajectory session_meta.payload 无效")
        identities = {
            value.strip()
            for key in ("id", "session_id")
            if isinstance((value := payload.get(key)), str) and value.strip()
        }
        if len(identities) != 1:
            raise DeliveryError("trajectory session_meta 必须唯一绑定 session_id")
        return identities.pop()
    raise DeliveryError("trajectory 没有 session_meta")


def _validate_go_test_count(command: str, label: str) -> None:
    if not GO_TEST.search(command):
        raise DeliveryError(f"{label}不是 go test 命令")
    counts = COUNT_FLAG.findall(command)
    if counts != ["2"]:
        raise DeliveryError(f"{label}必须恰好声明一次 -count=2")


def _stdout_text(raw: bytes, digest: str, limit: int) -> str:
    """Return a bounded summary derived only from the captured stdout bytes."""

    decoded = raw.decode("utf-8", errors="replace")
    nonempty = [line for line in decoded.splitlines() if line.strip()]
    extracted: list[str] = []
    parsed_json = bool(nonempty)
    for line in nonempty:
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            parsed_json = False
            break
        if not isinstance(event, dict):
            parsed_json = False
            break
        output = event.get("Output")
        if isinstance(output, str):
            extracted.append(output)
    text = "".join(extracted).strip() if parsed_json and extracted else decoded.strip()
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    if not text:
        raise DeliveryError("验证 stdout 为空，无法填写真实 verify_result")
    if len(text) <= limit:
        return text
    keep = max(1, (limit - 96) // 2)
    marker = f"\n...[stdout sha256={digest} 中间内容省略]...\n"
    return text[:keep] + marker + text[-keep:]


def _validated_execution(
    value: Any,
    *,
    phase: str,
    index: int,
    instance_root: Path,
    summary_limit: int,
) -> tuple[dict[str, Any], str]:
    if not isinstance(value, dict):
        raise DeliveryError(f"evidence.{phase}[{index}] 必须是对象")
    required = {
        "label",
        "cwd",
        "command",
        "returncode",
        "timed_out",
        "repeat_requested",
        "repeat_actual",
        "stdout_path",
        "stdout_sha256",
    }
    if set(value) != required:
        missing = sorted(required - set(value))
        extra = sorted(set(value) - required)
        raise DeliveryError(
            f"evidence.{phase}[{index}] 字段不精确; missing={missing}, extra={extra}"
        )
    label = value["label"]
    cwd = value["cwd"]
    command = value["command"]
    if not all(isinstance(item, str) and item.strip() for item in (label, cwd, command)):
        raise DeliveryError(f"evidence.{phase}[{index}] label/cwd/command 必须非空")
    _validate_go_test_count(command, f"evidence.{phase}[{index}].command")
    if value["repeat_requested"] != 2 or value["repeat_actual"] != 2:
        raise DeliveryError(f"evidence.{phase}[{index}] 必须是真实 2/2 次验证")
    if not isinstance(value["returncode"], int) or isinstance(value["returncode"], bool):
        raise DeliveryError(f"evidence.{phase}[{index}].returncode 必须是整数")
    if value["timed_out"] is not False:
        raise DeliveryError(f"evidence.{phase}[{index}] 超时结果不能交付")
    stdout_path = _require_within(
        Path(value["stdout_path"]), instance_root, f"evidence.{phase}[{index}].stdout"
    )
    _require_regular_file(stdout_path, f"evidence.{phase}[{index}].stdout")
    declared_sha = value["stdout_sha256"]
    if not isinstance(declared_sha, str) or not SHA256.fullmatch(declared_sha):
        raise DeliveryError(f"evidence.{phase}[{index}].stdout_sha256 无效")
    raw = stdout_path.read_bytes()
    actual_sha = _sha256_bytes(raw)
    if actual_sha != declared_sha:
        raise DeliveryError(f"evidence.{phase}[{index}] stdout 摘要已漂移")
    normalized = {
        "label": label.strip(),
        "cwd": cwd.strip(),
        "command": command.strip(),
        "returncode": value["returncode"],
        "timed_out": False,
        "repeat_requested": 2,
        "repeat_actual": 2,
        "stdout_path": str(stdout_path),
        "stdout_sha256": actual_sha,
    }
    summary = _stdout_text(raw, actual_sha, summary_limit)
    return normalized, summary


def verify_result_from_evidence(
    evidence: Mapping[str, Any], *, instance_root: Path
) -> tuple[str, dict[str, Any]]:
    """Validate real 2-run evidence and derive the exact workbook cell text."""

    instance_root = instance_root.resolve(strict=True)
    if set(evidence) != {"schema_version", "before", "after"}:
        raise DeliveryError("verification evidence 必须仅含 schema_version/before/after")
    if evidence.get("schema_version") != 1:
        raise DeliveryError("verification evidence schema_version 必须为 1")
    before = evidence.get("before")
    after = evidence.get("after")
    if not isinstance(before, list) or not before:
        raise DeliveryError("verification evidence.before 不能为空")
    if not isinstance(after, list) or not after:
        raise DeliveryError("verification evidence.after 不能为空")
    per_record_limit = max(1000, 13_500 // max(len(before), len(after)))
    normalized_before: list[dict[str, Any]] = []
    normalized_after: list[dict[str, Any]] = []
    before_text: list[str] = []
    after_text: list[str] = []
    for index, item in enumerate(before):
        record, summary = _validated_execution(
            item,
            phase="before",
            index=index,
            instance_root=instance_root,
            summary_limit=per_record_limit,
        )
        if record["returncode"] == 0:
            raise DeliveryError("修复前目标验证必须真实失败")
        normalized_before.append(record)
        before_text.append(summary)
    for index, item in enumerate(after):
        record, summary = _validated_execution(
            item,
            phase="after",
            index=index,
            instance_root=instance_root,
            summary_limit=per_record_limit,
        )
        if record["returncode"] != 0:
            raise DeliveryError("修复后目标、单元、集成和回归验证必须全部通过")
        normalized_after.append(record)
        after_text.append(summary)
    result = "Before:\n" + "\n".join(before_text) + "\nAfter:\n" + "\n".join(after_text)
    if len(result) > MAX_CELL_CHARS:
        raise DeliveryError("verify_result 超过 Excel 单元格安全长度")
    normalized = {
        "schema_version": 1,
        "before": normalized_before,
        "after": normalized_after,
    }
    return result, normalized


def _validate_verify_commands(value: str, evidence: Mapping[str, Any]) -> None:
    matches = list(GO_TEST.finditer(value))
    if not matches:
        raise DeliveryError("verify_cmds 必须包含 go test")
    starts = [match.start() for match in matches] + [len(value)]
    for index in range(len(matches)):
        fragment = value[starts[index] : starts[index + 1]]
        counts = COUNT_FLAG.findall(fragment)
        if counts != ["2"]:
            raise DeliveryError("verify_cmds 中每条 go test 必须恰好声明一次 -count=2")
    for record in evidence["after"]:
        if record["command"] not in value:
            raise DeliveryError("verify_cmds 未完整包含修复后实际验证命令")
        if record["cwd"] not in value:
            raise DeliveryError("verify_cmds 未声明实际验证工作目录")
    lowered = value.casefold()
    if "docker build" not in lowered or "docker run" not in lowered:
        raise DeliveryError("verify_cmds 必须包含 Dockerfile 的 build 和 run 命令")


def validate_row(
    row: Mapping[str, Any],
    *,
    trajectory_name: str,
    verify_result: str,
    evidence: Mapping[str, Any],
) -> dict[str, str]:
    if set(row) != set(HEADERS) or len(row) != len(HEADERS):
        missing = sorted(set(HEADERS) - set(row))
        extra = sorted(set(row) - set(HEADERS))
        raise DeliveryError(f"交付行必须恰好 18 字段; missing={missing}, extra={extra}")
    ordered: dict[str, str] = {}
    for header in HEADERS:
        value = row[header]
        if not isinstance(value, str) or not value.strip():
            raise DeliveryError(f"交付字段 {header} 必须是非空字符串")
        if "\x00" in value or len(value) > MAX_CELL_CHARS:
            raise DeliveryError(f"交付字段 {header} 内容无效或过长")
        ordered[header] = value
    sample_id = ordered["Sample_id"]
    match = SAMPLE_ID.fullmatch(sample_id)
    if not match or match.group(1) != ordered["Task_type"]:
        raise DeliveryError("Sample_id 必须为 {task_type}_{repo}_{三位序号}且与 Task_type 一致")
    if not BUG_ID.fullmatch(ordered["Bug_id"]):
        raise DeliveryError("Bug_id 必须是 base commit 的前 8 位小写十六进制摘要")
    if ordered["Bug_category"] not in {
        "concurrency",
        "nil",
        "slice",
        "error",
        "context",
        "defer",
        "other",
    }:
        raise DeliveryError("Bug_category 不在现有枚举中")
    if "windows/" not in ordered["go_version"].lower():
        raise DeliveryError("go_version 必须是实际 Windows Go 版本")
    if ordered["repro_determinism"] not in {"deterministic", "flaky"}:
        raise DeliveryError("repro_determinism 必须使用现有枚举")
    if not GOLD_PATCH.fullmatch(ordered["gold_patch"]):
        raise DeliveryError("gold_patch 必须是上游修复 commit C 的完整 GitHub URL")
    if ordered["trajectory"] != trajectory_name:
        raise DeliveryError("trajectory 字段必须是当前原始会话文件名")
    dockerfile_name = f"{sample_id}_Dockerfile"
    setup = ordered["repo + setup"].casefold()
    if dockerfile_name.casefold() not in setup:
        raise DeliveryError("repo + setup 必须声明正式 Dockerfile 附件名")
    if "docker build" not in setup or "docker run" not in setup:
        raise DeliveryError("repo + setup 必须包含 Docker 构建和复现命令")
    if ordered["verify_result"] != verify_result:
        raise DeliveryError("verify_result 必须与原始 stdout 证据生成的摘要完全一致")
    _validate_verify_commands(ordered["verify_cmds"], evidence)
    for header in HEADERS:
        if header in {"harness", "generator_model", "trajectory", "session_id"}:
            continue
        if FORBIDDEN_NARRATIVE.search(ordered[header]):
            raise DeliveryError(f"交付字段 {header} 含禁止的生产流程描述")
    if not re.fullmatch(r"codex-cli(?:[\s/@:-]+\S+)+", ordered["harness"], re.IGNORECASE):
        raise DeliveryError("harness 只填 codex-cli 版本")
    if FORBIDDEN_NARRATIVE.search(ordered["harness"]):
        raise DeliveryError("harness 不得包含额外流程描述")
    return ordered


def _write_json_exclusive(path: Path, value: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        with temporary.open("xb") as handle:
            handle.write(json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True).encode("utf-8"))
            handle.write(b"\n")
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.link(temporary, path)
        except FileExistsError as exc:
            raise DeliveryError(f"交付收据已存在: {path}") from exc
    finally:
        temporary.unlink(missing_ok=True)


def _load_existing_receipt(path: Path) -> dict[str, Any] | None:
    if not path.exists():
        return None
    receipt = _load_object(path, "delivery receipt")
    return receipt


def _node_command(
    node_executable: str,
    builder_path: Path,
    base_workbook: Path,
    row_path: Path,
    output_workbook: Path,
) -> list[str]:
    return [
        node_executable,
        str(builder_path),
        "--template",
        str(base_workbook),
        "--row",
        str(row_path),
        "--output",
        str(output_workbook),
    ]


def export_delivery(
    *,
    instance_root: Path,
    row_json: Path,
    evidence_json: Path,
    trajectory_source: Path,
    dockerfile_source: Path,
    template_path: Path,
    run_id: str,
    builder_path: Path | None = None,
    node_executable: str = "node",
    artifact_tool_node_modules: Path | None = None,
) -> dict[str, Any]:
    """Append one evidence-bound row, raw trajectory and Dockerfile attachment.

    The formal directory contains the cumulative workbook, one Dockerfile
    attachment per sample, and the raw JSONL files.  The receipt lives below
    the instance's state root, keeping control metadata out of the bundle.
    """

    instance = instance_root.resolve(strict=True)
    if not instance.is_dir() or _is_link_or_reparse(instance_root):
        raise DeliveryError("实例根必须是真实目录")
    if not SAFE_ID.fullmatch(run_id):
        raise DeliveryError("run_id 只能包含字母、数字、点、下划线和连字符")
    row_source = _require_within(row_json, instance, "row JSON")
    evidence_source = _require_within(evidence_json, instance, "evidence JSON")
    trajectory = _require_within(trajectory_source, instance, "trajectory")
    dockerfile = _require_within(dockerfile_source, instance, "Dockerfile")
    template = _require_within(template_path, instance, "delivery template")
    _require_regular_file(trajectory, "trajectory")
    _require_regular_file(dockerfile, "Dockerfile")
    _require_regular_file(template, "delivery template")
    if trajectory.stat().st_size == 0:
        raise DeliveryError("原始 CLI session JSONL 不能为空")
    trajectory_bytes = trajectory.read_bytes()
    dockerfile_bytes = dockerfile.read_bytes()
    if not dockerfile_bytes.startswith(b"FROM golang:"):
        raise DeliveryError("Dockerfile 附件必须使用锁定的官方 Go 基础镜像")
    row = _load_object(row_source, "row JSON")
    evidence = _load_object(evidence_source, "verification evidence")
    verify_result, normalized_evidence = verify_result_from_evidence(
        evidence, instance_root=instance
    )
    sample_value = row.get("Sample_id")
    if not isinstance(sample_value, str) or not SAMPLE_ID.fullmatch(sample_value):
        raise DeliveryError("row JSON 中 Sample_id 无效")
    trajectory_name = f"{sample_value}_{run_id}_trajectory.jsonl"
    dockerfile_name = f"{sample_value}_Dockerfile"
    if len(trajectory_name) > 255:
        raise DeliveryError("trajectory 文件名过长")
    ordered_row = validate_row(
        row,
        trajectory_name=trajectory_name,
        verify_result=verify_result,
        evidence=normalized_evidence,
    )
    if _trajectory_session_id(trajectory_bytes) != ordered_row["session_id"]:
        raise DeliveryError("session_id 字段与原始 CLI session JSONL 不一致")
    row_sha256 = _sha256_bytes(_canonical_json(ordered_row))
    trajectory_sha256 = _sha256_file(trajectory)
    dockerfile_sha256 = _sha256_file(dockerfile)

    delivery_root = instance / "delivery"
    state_root = instance / "state" / "delivery-receipts" / sample_value / run_id
    if delivery_root.exists() and (
        not delivery_root.is_dir() or _is_link_or_reparse(delivery_root)
    ):
        raise DeliveryError("正式 delivery 根必须是真实目录")
    delivery_root.mkdir(parents=True, exist_ok=True)
    if state_root.exists() and (
        not state_root.is_dir() or _is_link_or_reparse(state_root)
    ):
        raise DeliveryError("交付收据目录必须是真实目录")
    state_root.mkdir(parents=True, exist_ok=True)
    receipt_path = state_root / "delivery-receipt.json"
    existing_receipt = _load_existing_receipt(receipt_path)
    if existing_receipt is not None and not (
        existing_receipt.get("sample_id") == sample_value
        and existing_receipt.get("run_id") == run_id
        and existing_receipt.get("row_sha256") == row_sha256
        and existing_receipt.get("trajectory_sha256") == trajectory_sha256
        and existing_receipt.get("dockerfile_sha256") == dockerfile_sha256
    ):
        raise DeliveryError("已有 delivery receipt 与本次输入不一致")

    default_builder = Path(__file__).resolve().parents[1] / "tools" / "build_delivery_workbooks_v2.mjs"
    builder = _require_regular_file(builder_path or default_builder, "v2 workbook builder")
    formal_workbook = delivery_root / WORKBOOK_NAME
    base_workbook = formal_workbook if formal_workbook.is_file() else template
    _require_regular_file(base_workbook, "workbook base")
    workbook_before_sha256 = _sha256_file(base_workbook)
    template_sha256 = _sha256_file(template)

    environment = os.environ.copy()
    if artifact_tool_node_modules is not None:
        modules = artifact_tool_node_modules.resolve(strict=True)
        if not modules.is_dir() or _is_link_or_reparse(artifact_tool_node_modules):
            raise DeliveryError("artifact-tool runtime 必须是真实目录")
        environment["GO_FACTORY_NODE_MODULES"] = str(modules)

    stage = delivery_root / f".staging-{sample_value}-{run_id}-{uuid.uuid4().hex}"
    stage.mkdir()
    staged_base = stage / ".workbook-base.xlsx"
    staged_row = stage / "row.json"
    staged_workbook = stage / WORKBOOK_NAME
    staged_trajectory = stage / trajectory_name
    staged_dockerfile = stage / dockerfile_name
    backup_workbook = stage / ".workbook-before.xlsx"
    shutil.copyfile(base_workbook, staged_base)
    row_bytes = json.dumps(ordered_row, ensure_ascii=False, indent=2).encode("utf-8") + b"\n"
    staged_row.write_bytes(row_bytes)
    shutil.copyfile(trajectory, staged_trajectory)
    shutil.copyfile(dockerfile, staged_dockerfile)
    if staged_trajectory.read_bytes() != trajectory_bytes:
        shutil.rmtree(stage, ignore_errors=True)
        raise DeliveryError("trajectory 未能逐字节复制到 staging")
    if formal_workbook.is_file():
        shutil.copyfile(formal_workbook, backup_workbook)

    command = _node_command(
        node_executable, builder, staged_base, staged_row, staged_workbook
    )
    published_trajectory = False
    published_dockerfile = False
    workbook_replaced = False
    formal_trajectory = delivery_root / trajectory_name
    formal_dockerfile = delivery_root / dockerfile_name
    try:
        completed = subprocess.run(
            command,
            cwd=instance,
            env=environment,
            text=True,
            encoding="utf-8",
            errors="replace",
            capture_output=True,
            timeout=180,
            check=False,
        )
        if completed.returncode != 0:
            raise DeliveryError(
                "v2 workbook builder 失败: " + (completed.stderr.strip() or "unknown error")
            )
        try:
            builder_result = json.loads(completed.stdout)
        except json.JSONDecodeError as exc:
            raise DeliveryError("v2 workbook builder 未返回单一 JSON 结果") from exc
        if not isinstance(builder_result, dict) or builder_result.get("ok") is not True:
            raise DeliveryError("v2 workbook builder 结果无效")
        if builder_result.get("input_sha256") != workbook_before_sha256:
            raise DeliveryError("v2 workbook builder 未绑定当前工作簿")
        if builder_result.get("row_sha256") != row_sha256:
            raise DeliveryError("v2 workbook builder 未绑定当前 18 字段")
        if not staged_workbook.is_file():
            raise DeliveryError("v2 workbook builder 未产出工作簿")
        workbook_after_sha256 = _sha256_file(staged_workbook)
        if builder_result.get("output_sha256") != workbook_after_sha256:
            raise DeliveryError("v2 workbook builder 输出摘要不一致")
        if formal_workbook.is_file() and _sha256_file(formal_workbook) != workbook_before_sha256:
            raise DeliveryError("正式工作簿在 staging 期间发生变化")

        if existing_receipt is not None:
            if builder_result.get("idempotent") is not True:
                raise DeliveryError("已签收 sample 在当前工作簿中不再是同摘要行")
            if workbook_after_sha256 != workbook_before_sha256:
                raise DeliveryError("幂等 workbook builder 不得改变工作簿字节")
            if (
                not formal_trajectory.is_file()
                or _sha256_file(formal_trajectory) != trajectory_sha256
            ):
                raise DeliveryError("已签收 sample 的 trajectory 已缺失或漂移")
            if (
                not formal_dockerfile.is_file()
                or _sha256_file(formal_dockerfile) != dockerfile_sha256
            ):
                raise DeliveryError("已签收 sample 的 Dockerfile 附件已缺失或漂移")
            return {
                **existing_receipt,
                "idempotent": True,
                "receipt_path": str(receipt_path),
            }

        if formal_trajectory.exists():
            if not formal_trajectory.is_file() or _sha256_file(formal_trajectory) != trajectory_sha256:
                raise DeliveryError("同名正式 trajectory 已存在且字节不一致")
        else:
            os.replace(staged_trajectory, formal_trajectory)
            published_trajectory = True
        if formal_dockerfile.exists():
            if not formal_dockerfile.is_file() or _sha256_file(formal_dockerfile) != dockerfile_sha256:
                raise DeliveryError("同名正式 Dockerfile 已存在且字节不一致")
        else:
            os.replace(staged_dockerfile, formal_dockerfile)
            published_dockerfile = True
        os.replace(staged_workbook, formal_workbook)
        workbook_replaced = True
        if _sha256_file(formal_workbook) != workbook_after_sha256:
            raise DeliveryError("正式工作簿原子替换后摘要不一致")
        if _sha256_file(formal_trajectory) != trajectory_sha256:
            raise DeliveryError("正式 trajectory 与原始 CLI session 字节不一致")
        if _sha256_file(formal_dockerfile) != dockerfile_sha256:
            raise DeliveryError("正式 Dockerfile 与发布树字节不一致")

        receipt: dict[str, Any] = {
            "schema_version": 1,
            "sample_id": sample_value,
            "run_id": run_id,
            "workbook_name": WORKBOOK_NAME,
            "trajectory_name": trajectory_name,
            "dockerfile_name": dockerfile_name,
            "template_sha256": template_sha256,
            "workbook_before_sha256": workbook_before_sha256,
            "workbook_after_sha256": workbook_after_sha256,
            "row_sha256": row_sha256,
            "trajectory_sha256": trajectory_sha256,
            "dockerfile_sha256": dockerfile_sha256,
            "verification_evidence_sha256": _sha256_bytes(
                _canonical_json(normalized_evidence)
            ),
            "builder": {
                "sheet": builder_result.get("sheet"),
                "row_number": builder_result.get("row_number"),
                "table_count": builder_result.get("table_count"),
                "idempotent": bool(builder_result.get("idempotent")),
            },
        }
        _write_json_exclusive(receipt_path, receipt)
        return {**receipt, "idempotent": False, "receipt_path": str(receipt_path)}
    except Exception:
        if workbook_replaced:
            if backup_workbook.is_file():
                os.replace(backup_workbook, formal_workbook)
            else:
                formal_workbook.unlink(missing_ok=True)
        if published_trajectory:
            formal_trajectory.unlink(missing_ok=True)
        if published_dockerfile:
            formal_dockerfile.unlink(missing_ok=True)
        raise
    finally:
        shutil.rmtree(stage, ignore_errors=True)
