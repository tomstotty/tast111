"""Windows-native candidate pre-screening without WSL, Docker, or a database.

The module consumes inspection evidence produced elsewhere.  It never clones a
repository and never runs a command.  ``evaluate_windows_candidate`` is the
pure decision boundary; the small CLI only reads JSON and can freeze the exact
evidence and decision into an immutable JSON file.

Evidence contract (all compatibility fields are explicit so omissions fail
closed)::

    {
      "schema_version": 1,
      "candidate": {
        "repository": "https://github.com/owner/repo",
        "base_commit": "<40 hex>",
        "fix_commit": "<40 hex>"
      },
      "inspection": {
        "task_files": [
          {
            "path": "package/file.go",
            "build_constraints": [],
            "imports": [],
            "symbols": []
          }
        ],
        "required_tools": ["go"],
        "required_commands": [["go", "test", "./...", "-count=2"]],
        "requires_cgo": false,
        "cgo_external_dependencies": [],
        "linux_only_syscalls": [],
        "unknowns": []
      },
      "windows_test": {
        "platform": "windows",
        "command": ["go", "test", "./...", "-count=2"],
        "returncode": 0,
        "timed_out": false
      }
    }

``task_files`` means files required by the candidate's defect and verification
path, not every platform-specific file in a cross-platform repository.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Sequence


ROOT = Path(__file__).resolve().parents[1]
DEFAULT_POLICY = ROOT / "config" / "windows-candidate-policy.json"
SHA40 = re.compile(r"^[0-9a-f]{40}$")
TAG_TOKEN = re.compile(r"&&|\|\||!|\(|\)|[A-Za-z0-9_.-]+")
SAFE_TAG_EXPRESSION = re.compile(r"^[A-Za-z0-9_.!&|()\s-]+$")


class WindowsEvidenceError(ValueError):
    """The policy, evidence file, or frozen artifact is malformed."""


@dataclass(frozen=True)
class WindowsCandidatePolicy:
    schema_version: int
    target_os: str
    target_tags: frozenset[str]
    fail_closed: bool
    forbidden_file_suffixes: tuple[str, ...]
    forbidden_required_tools: frozenset[str]
    linux_imports: frozenset[str]
    linux_syscall_prefixes: tuple[str, ...]
    forbid_required_cgo: bool
    test_command_prefix: tuple[str, ...]
    test_required_count: int
    test_returncode: int
    reject_test_timeout: bool
    sha256: str


def _canonical_bytes(value: Any) -> bytes:
    try:
        text = json.dumps(
            value,
            ensure_ascii=False,
            allow_nan=False,
            sort_keys=True,
            separators=(",", ":"),
        )
    except (TypeError, ValueError) as exc:
        raise WindowsEvidenceError(f"证据不能规范化为 JSON: {exc}") from exc
    return text.encode("utf-8")


def _sha256(value: Any) -> str:
    return hashlib.sha256(_canonical_bytes(value)).hexdigest()


def _string_list(value: Any, field: str, *, nonempty: bool = False) -> list[str]:
    if not isinstance(value, list) or not all(
        isinstance(item, str) and item.strip() for item in value
    ):
        raise WindowsEvidenceError(f"{field} 必须是字符串数组")
    result = [item.strip() for item in value]
    if nonempty and not result:
        raise WindowsEvidenceError(f"{field} 不能为空")
    return result


def load_windows_policy(path: Path | str = DEFAULT_POLICY) -> WindowsCandidatePolicy:
    source = Path(path)
    try:
        raw = json.loads(source.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise WindowsEvidenceError(f"无法读取 Windows 候选策略 {source}: {exc}") from exc
    if not isinstance(raw, dict):
        raise WindowsEvidenceError("Windows 候选策略顶层必须是对象")
    if raw.get("schema_version") != 1 or raw.get("target_os") != "windows":
        raise WindowsEvidenceError("策略必须是 schema_version=1 的 Windows 策略")
    if raw.get("fail_closed") is not True:
        raise WindowsEvidenceError("Windows 候选策略必须 fail_closed=true")
    forbidden = raw.get("forbidden")
    test = raw.get("windows_test")
    if not isinstance(forbidden, dict) or not isinstance(test, dict):
        raise WindowsEvidenceError("forbidden 与 windows_test 必须是对象")
    tags = frozenset(
        item.casefold() for item in _string_list(raw.get("target_tags"), "target_tags", nonempty=True)
    )
    if "windows" not in tags:
        raise WindowsEvidenceError("target_tags 必须包含 windows")
    required_cgo = forbidden.get("required_cgo")
    reject_timeout = test.get("reject_timeout")
    returncode = test.get("required_returncode")
    required_count = test.get("required_count")
    if not isinstance(required_cgo, bool) or not isinstance(reject_timeout, bool):
        raise WindowsEvidenceError("required_cgo 与 reject_timeout 必须是布尔值")
    if isinstance(returncode, bool) or not isinstance(returncode, int):
        raise WindowsEvidenceError("windows_test.required_returncode 必须是整数")
    if isinstance(required_count, bool) or required_count != 2:
        raise WindowsEvidenceError("windows_test.required_count 必须固定为 2")
    command_prefix = tuple(
        item.casefold()
        for item in _string_list(test.get("command_prefix"), "windows_test.command_prefix", nonempty=True)
    )
    return WindowsCandidatePolicy(
        schema_version=1,
        target_os="windows",
        target_tags=tags,
        fail_closed=True,
        forbidden_file_suffixes=tuple(
            item.casefold()
            for item in _string_list(forbidden.get("file_suffixes"), "forbidden.file_suffixes")
        ),
        forbidden_required_tools=frozenset(
            item.casefold()
            for item in _string_list(forbidden.get("required_tools"), "forbidden.required_tools")
        ),
        linux_imports=frozenset(
            item.casefold()
            for item in _string_list(forbidden.get("linux_imports"), "forbidden.linux_imports")
        ),
        linux_syscall_prefixes=tuple(
            item.casefold()
            for item in _string_list(
                forbidden.get("linux_syscall_prefixes"),
                "forbidden.linux_syscall_prefixes",
            )
        ),
        forbid_required_cgo=required_cgo,
        test_command_prefix=command_prefix,
        test_required_count=required_count,
        test_returncode=returncode,
        reject_test_timeout=reject_timeout,
        sha256=_sha256(raw),
    )


def _finding(code: str, message: str, evidence: Any = None) -> dict[str, Any]:
    item: dict[str, Any] = {"code": code, "severity": "reject", "message": message}
    if evidence not in (None, [], {}):
        item["evidence"] = evidence
    return item


class _BuildExpression:
    """Tiny parser for Go's !, &&, || build-expression operators."""

    def __init__(self, expression: str, true_tags: frozenset[str]):
        if not expression or not SAFE_TAG_EXPRESSION.fullmatch(expression):
            raise WindowsEvidenceError(f"无法解析 build constraint: {expression!r}")
        self.tokens = TAG_TOKEN.findall(expression)
        compact = re.sub(r"\s+", "", expression)
        if "".join(self.tokens) != compact:
            raise WindowsEvidenceError(f"无法解析 build constraint: {expression!r}")
        self.position = 0
        self.true_tags = true_tags

    def parse(self) -> bool:
        value = self._or()
        if self.position != len(self.tokens):
            raise WindowsEvidenceError("build constraint 含多余标记")
        return value

    def _or(self) -> bool:
        value = self._and()
        while self._take("||"):
            right = self._and()
            value = value or right
        return value

    def _and(self) -> bool:
        value = self._unary()
        while self._take("&&"):
            right = self._unary()
            value = value and right
        return value

    def _unary(self) -> bool:
        if self._take("!"):
            return not self._unary()
        if self._take("("):
            value = self._or()
            if not self._take(")"):
                raise WindowsEvidenceError("build constraint 缺少右括号")
            return value
        if self.position >= len(self.tokens):
            raise WindowsEvidenceError("build constraint 不完整")
        token = self.tokens[self.position]
        if token in {"&&", "||", ")"}:
            raise WindowsEvidenceError("build constraint 操作数不合法")
        self.position += 1
        return token.casefold() in self.true_tags

    def _take(self, token: str) -> bool:
        if self.position < len(self.tokens) and self.tokens[self.position] == token:
            self.position += 1
            return True
        return False


def _normalize_build_constraint(value: str) -> str:
    expression = value.strip()
    if expression.startswith("//go:build"):
        return expression.removeprefix("//go:build").strip()
    if expression.startswith("// +build"):
        legacy = expression.removeprefix("// +build").strip()
        alternatives = []
        for option in legacy.split():
            terms = [term for term in option.split(",") if term]
            alternatives.append("(" + " && ".join(terms) + ")")
        return " || ".join(alternatives)
    return expression


def _command_tokens(command: Any) -> list[str] | None:
    if isinstance(command, list) and command and all(
        isinstance(item, str) and item.strip() for item in command
    ):
        return [item.strip().strip('"').casefold() for item in command]
    if isinstance(command, str) and command.strip():
        return [item.strip('"').casefold() for item in command.split()]
    return None


def _tool_name(value: str) -> str:
    name = Path(value.replace("\\", "/")).name.casefold()
    return name[:-4] if name.endswith(".exe") else name


def _required_field(container: dict[str, Any], name: str, findings: list[dict[str, Any]]) -> Any:
    if name not in container:
        findings.append(_finding("evidence_incomplete", f"inspection.{name} 缺失"))
        return None
    return container[name]


def evaluate_windows_candidate(
    evidence: dict[str, Any],
    policy: WindowsCandidatePolicy,
) -> dict[str, Any]:
    """Return a deterministic, JSON-serializable Windows eligibility decision."""

    if not isinstance(evidence, dict):
        raise WindowsEvidenceError("候选证据顶层必须是对象")
    findings: list[dict[str, Any]] = []
    if evidence.get("schema_version") != 1:
        findings.append(_finding("evidence_incomplete", "证据 schema_version 必须为 1"))

    candidate = evidence.get("candidate")
    candidate_summary: dict[str, Any] = {}
    if not isinstance(candidate, dict):
        findings.append(_finding("evidence_incomplete", "candidate 必须是对象"))
    else:
        repository = candidate.get("repository")
        base = candidate.get("base_commit")
        fix = candidate.get("fix_commit")
        candidate_summary = {
            "repository": repository,
            "base_commit": base,
            "fix_commit": fix,
        }
        if not isinstance(repository, str) or not re.fullmatch(
            r"https://github\.com/[^/\s]+/[^/\s]+(?:\.git)?", repository.strip(), re.IGNORECASE
        ):
            findings.append(_finding("evidence_incomplete", "candidate.repository 不是 GitHub HTTPS URL"))
        if not isinstance(base, str) or not SHA40.fullmatch(base):
            findings.append(_finding("evidence_incomplete", "candidate.base_commit 必须是 40 位小写 SHA"))
        if not isinstance(fix, str) or not SHA40.fullmatch(fix):
            findings.append(_finding("evidence_incomplete", "candidate.fix_commit 必须是 40 位小写 SHA"))
        if isinstance(base, str) and base == fix:
            findings.append(_finding("evidence_incomplete", "base_commit 与 fix_commit 不能相同"))

    inspection = evidence.get("inspection")
    if not isinstance(inspection, dict):
        findings.append(_finding("evidence_incomplete", "inspection 必须是对象"))
        inspection = {}

    task_files = _required_field(inspection, "task_files", findings)
    if not isinstance(task_files, list) or not task_files:
        findings.append(_finding("evidence_incomplete", "inspection.task_files 必须是非空数组"))
    else:
        for index, item in enumerate(task_files):
            if not isinstance(item, dict) or not isinstance(item.get("path"), str):
                findings.append(_finding("evidence_incomplete", f"task_files[{index}] 缺少 path"))
                continue
            path = item["path"].strip().replace("\\", "/")
            if not path or path.startswith("/") or ".." in Path(path).parts:
                findings.append(_finding("evidence_incomplete", f"task_files[{index}].path 不安全"))
                continue
            lower_path = path.casefold()
            suffix = next(
                (value for value in policy.forbidden_file_suffixes if lower_path.endswith(value)),
                None,
            )
            if suffix:
                findings.append(_finding(
                    "linux_only_build_scope",
                    "任务所需文件使用 Linux-only 文件后缀",
                    {"path": path, "suffix": suffix},
                ))
            for field in ("build_constraints", "imports", "symbols"):
                if field not in item or not isinstance(item[field], list) or not all(
                    isinstance(value, str) for value in item[field]
                ):
                    findings.append(_finding(
                        "evidence_incomplete", f"task_files[{index}].{field} 必须是字符串数组"
                    ))
            constraints = item.get("build_constraints")
            if isinstance(constraints, list) and all(isinstance(value, str) for value in constraints):
                for raw_constraint in constraints:
                    try:
                        expression = _normalize_build_constraint(raw_constraint)
                        windows_enabled = _BuildExpression(expression, policy.target_tags).parse()
                    except WindowsEvidenceError as exc:
                        findings.append(_finding(
                            "unknown_build_constraint", str(exc),
                            {"path": path, "constraint": raw_constraint},
                        ))
                    else:
                        if not windows_enabled:
                            findings.append(_finding(
                                "linux_only_build_scope",
                                "任务所需 build constraint 在目标 Windows 标签下不可用",
                                {"path": path, "constraint": raw_constraint},
                            ))
            imports = item.get("imports")
            if isinstance(imports, list):
                blocked_imports = sorted({
                    value for value in imports
                    if isinstance(value, str) and value.casefold() in policy.linux_imports
                })
                if blocked_imports:
                    findings.append(_finding(
                        "linux_only_syscall",
                        "任务路径导入 Linux/Unix 专用 syscall 包",
                        {"path": path, "imports": blocked_imports},
                    ))
            symbols = item.get("symbols")
            if isinstance(symbols, list):
                blocked_symbols = sorted({
                    value for value in symbols
                    if isinstance(value, str) and any(
                        value.casefold().startswith(prefix)
                        for prefix in policy.linux_syscall_prefixes
                    )
                })
                if blocked_symbols:
                    findings.append(_finding(
                        "linux_only_syscall", "任务路径依赖 Linux-only syscall",
                        {"path": path, "symbols": blocked_symbols},
                    ))

    explicit_syscalls = _required_field(inspection, "linux_only_syscalls", findings)
    if not isinstance(explicit_syscalls, list) or not all(
        isinstance(item, str) for item in explicit_syscalls
    ):
        findings.append(_finding("evidence_incomplete", "linux_only_syscalls 必须是字符串数组"))
    elif explicit_syscalls:
        findings.append(_finding(
            "linux_only_syscall", "仓库检查发现 Linux-only syscall",
            sorted(explicit_syscalls),
        ))

    tools = _required_field(inspection, "required_tools", findings)
    normalized_tools: set[str] = set()
    if not isinstance(tools, list) or not tools or not all(isinstance(item, str) for item in tools):
        findings.append(_finding("evidence_incomplete", "required_tools 必须是非空字符串数组"))
    else:
        normalized_tools = {_tool_name(item) for item in tools}

    commands = _required_field(inspection, "required_commands", findings)
    command_tokens: list[list[str]] = []
    if not isinstance(commands, list) or not commands:
        findings.append(_finding("evidence_incomplete", "required_commands 必须是非空数组"))
    else:
        for index, command in enumerate(commands):
            tokens = _command_tokens(command)
            if tokens is None:
                findings.append(_finding(
                    "evidence_incomplete", f"required_commands[{index}] 不是合法命令证据"
                ))
            else:
                command_tokens.append(tokens)
                normalized_tools.add(_tool_name(tokens[0]))
    blocked_tools = sorted(normalized_tools & policy.forbidden_required_tools)
    if blocked_tools:
        findings.append(_finding(
            "non_windows_runtime_dependency",
            "候选必须依赖 Bash、Docker 或同类非 Windows 原生运行工具",
            blocked_tools,
        ))

    requires_cgo = _required_field(inspection, "requires_cgo", findings)
    dependencies = _required_field(inspection, "cgo_external_dependencies", findings)
    if not isinstance(requires_cgo, bool):
        findings.append(_finding("evidence_incomplete", "requires_cgo 必须是布尔值"))
    if not isinstance(dependencies, list) or not all(isinstance(item, str) for item in dependencies):
        findings.append(_finding(
            "evidence_incomplete", "cgo_external_dependencies 必须是字符串数组"
        ))
    if requires_cgo is True and policy.forbid_required_cgo:
        findings.append(_finding(
            "required_cgo_dependency", "候选要求 CGO，不能作为轻量 Windows 原生题目",
            sorted(dependencies) if isinstance(dependencies, list) else None,
        ))
    elif isinstance(dependencies, list) and dependencies:
        findings.append(_finding(
            "required_cgo_dependency", "候选声明了 CGO 外部依赖", sorted(dependencies)
        ))

    unknowns = _required_field(inspection, "unknowns", findings)
    if not isinstance(unknowns, list) or not all(isinstance(item, str) for item in unknowns):
        findings.append(_finding("evidence_incomplete", "unknowns 必须是字符串数组"))
    elif unknowns:
        findings.append(_finding(
            "unknown_compatibility_risk", "Windows 兼容性仍有未确认风险", sorted(unknowns)
        ))

    test = evidence.get("windows_test")
    if not isinstance(test, dict):
        findings.append(_finding("windows_test_missing", "缺少 Windows 原生 go test 证据"))
    else:
        platform = test.get("platform")
        tokens = _command_tokens(test.get("command"))
        returncode = test.get("returncode")
        timed_out = test.get("timed_out")
        if not isinstance(platform, str) or platform.casefold() != policy.target_os:
            findings.append(_finding(
                "windows_test_not_native", "go test 证据不是在 Windows 上产生的", platform
            ))
        if tokens is None or tuple(tokens[:len(policy.test_command_prefix)]) != policy.test_command_prefix:
            findings.append(_finding(
                "windows_go_test_invalid", "验证命令必须直接以 go test 开始", test.get("command")
            ))
        elif (
            f"-count={policy.test_required_count}" not in tokens
            and not any(
                tokens[index] == "-count"
                and index + 1 < len(tokens)
                and tokens[index + 1] == str(policy.test_required_count)
                for index in range(len(tokens))
            )
        ):
            findings.append(_finding(
                "windows_go_test_invalid",
                "Windows 候选预筛必须真实运行 -count=2",
                test.get("command"),
            ))
        if isinstance(returncode, bool) or not isinstance(returncode, int):
            findings.append(_finding(
                "windows_go_test_invalid", "windows_test.returncode 必须是整数"
            ))
        elif returncode != policy.test_returncode:
            findings.append(_finding(
                "windows_go_test_failed", "Windows 原生 go test 未通过", returncode
            ))
        if not isinstance(timed_out, bool):
            findings.append(_finding(
                "windows_go_test_invalid", "windows_test.timed_out 必须是布尔值"
            ))
        elif timed_out and policy.reject_test_timeout:
            findings.append(_finding("windows_go_test_failed", "Windows 原生 go test 超时"))

    decision = "accepted" if not findings else "rejected"
    return {
        "schema_version": 1,
        "kind": "windows_candidate_decision",
        "target_os": policy.target_os,
        "decision": decision,
        "eligible": decision == "accepted",
        "candidate": candidate_summary,
        "finding_count": len(findings),
        "findings": findings,
        "evidence_sha256": _sha256(evidence),
        "policy_sha256": policy.sha256,
    }


def freeze_windows_compatibility(
    evidence: dict[str, Any],
    decision: dict[str, Any],
    destination: Path | str,
) -> dict[str, Any]:
    """Write an immutable evidence record; an existing different file is fatal."""

    if decision.get("evidence_sha256") != _sha256(evidence):
        raise WindowsEvidenceError("decision 与输入证据的 SHA256 不一致")
    frozen = {
        "schema_version": 1,
        "kind": "windows_compatibility_evidence",
        "frozen_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="milliseconds"),
        "evidence": evidence,
        "decision": decision,
    }
    payload = json.dumps(
        frozen, ensure_ascii=False, allow_nan=False, indent=2, sort_keys=True
    ).encode("utf-8") + b"\n"
    path = Path(destination)
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        existing = path.read_bytes()
        try:
            existing_record = json.loads(existing)
        except json.JSONDecodeError as exc:
            raise WindowsEvidenceError(f"冻结证据已存在但不是合法 JSON: {path}") from exc
        if (
            not isinstance(existing_record, dict)
            or existing_record.get("kind") != "windows_compatibility_evidence"
            or existing_record.get("evidence") != evidence
            or existing_record.get("decision") != decision
        ):
            raise WindowsEvidenceError(f"冻结证据已存在且内容不同: {path}")
        return {
            "path": str(path), "created": False,
            "sha256": hashlib.sha256(existing).hexdigest(),
        }
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
    except BaseException:
        path.unlink(missing_ok=True)
        raise
    return {
        "path": str(path), "created": True,
        "sha256": hashlib.sha256(payload).hexdigest(),
    }


def _read_json(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise WindowsEvidenceError(f"无法读取 JSON {path}: {exc}") from exc
    if not isinstance(value, dict):
        raise WindowsEvidenceError(f"JSON 顶层必须是对象: {path}")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Windows 原生 Go 候选预筛")
    parser.add_argument("--policy", type=Path, default=DEFAULT_POLICY)
    parser.add_argument("--evidence", type=Path, required=True)
    parser.add_argument("--freeze", type=Path)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        policy = load_windows_policy(args.policy)
        evidence = _read_json(args.evidence)
        decision = evaluate_windows_candidate(evidence, policy)
        result: dict[str, Any] = {"ok": decision["eligible"], "decision": decision}
        if args.freeze is not None:
            result["frozen"] = freeze_windows_compatibility(
                evidence, decision, args.freeze
            )
        print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))
        return 0 if decision["eligible"] else 2
    except WindowsEvidenceError as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
