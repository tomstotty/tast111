"""Deterministic Dockerfile generation and reproduction verification."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import uuid
from pathlib import Path, PurePosixPath
from typing import Any, Sequence


class ContainerError(RuntimeError):
    """The public Docker reproduction environment is invalid."""


GO_DIRECTIVE = re.compile(r"(?m)^go[ \t]+([0-9]+\.[0-9]+(?:\.[0-9]+)?)[ \t]*$")
SAFE_SAMPLE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


def _is_link_or_reparse(path: Path) -> bool:
    info = path.lstat()
    attributes = getattr(info, "st_file_attributes", 0)
    flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    return stat.S_ISLNK(info.st_mode) or bool(attributes & flag)


def _real_tree(path: Path | str, label: str) -> Path:
    root = Path(path)
    if not root.is_dir() or _is_link_or_reparse(root):
        raise ContainerError(f"{label} 必须是真实目录")
    return root.resolve(strict=True)


def _working_directory(value: str) -> str:
    if not isinstance(value, str) or not value:
        raise ContainerError("Docker 工作目录不能为空")
    path = PurePosixPath(value)
    if path.is_absolute() or any(part in {"", ".", ".."} for part in path.parts):
        if value == ".":
            return "."
        raise ContainerError("Docker 工作目录必须是安全 POSIX 相对路径")
    return path.as_posix()


def generate_dockerfile(
    source_root: Path | str,
    *,
    working_directory: str,
    target_command: str,
) -> bytes:
    """Generate the public root Dockerfile from frozen task inputs."""

    root = _real_tree(source_root, "source_root")
    relative = _working_directory(working_directory)
    relative_parts = () if relative == "." else PurePosixPath(relative).parts
    go_mod = root.joinpath(*relative_parts, "go.mod")
    if not go_mod.is_file() or _is_link_or_reparse(go_mod):
        raise ContainerError("公开 Docker 任务必须包含普通 go.mod")
    try:
        go_mod_text = go_mod.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise ContainerError("go.mod 必须是 UTF-8 文本") from exc
    match = GO_DIRECTIVE.search(go_mod_text)
    if match is None:
        raise ContainerError("go.mod 缺少可锁定的 go 指令")
    command = target_command.strip()
    if not command or "\x00" in command or "\r" in command or "\n" in command:
        raise ContainerError("Docker target 命令必须是单行非空命令")
    if not re.match(r"^go[ \t]+test(?:[ \t]|$)", command, re.IGNORECASE):
        raise ContainerError("Docker 默认入口必须直接执行 go test")
    container_cwd = "/workspace" if relative == "." else f"/workspace/{relative}"
    payload = (
        f"FROM golang:{match.group(1)}\n"
        "WORKDIR /workspace\n"
        "COPY . .\n"
        f"WORKDIR {container_cwd}\n"
        "RUN go mod download\n"
        f"CMD {json.dumps(['sh', '-lc', command], ensure_ascii=False)}\n"
    ).encode("utf-8")
    return payload


def install_dockerfile(
    roots: Sequence[Path | str],
    *,
    working_directory: str,
    target_command: str,
) -> dict[str, Any]:
    """Install one byte-identical Dockerfile into all frozen source trees."""

    resolved = tuple(_real_tree(root, "Dockerfile tree") for root in roots)
    if not resolved:
        raise ContainerError("Dockerfile 至少需要一个目标树")
    content = generate_dockerfile(
        resolved[0],
        working_directory=working_directory,
        target_command=target_command,
    )
    for root in resolved:
        target = root / "Dockerfile"
        if target.exists() and (not target.is_file() or _is_link_or_reparse(target)):
            raise ContainerError("现有 Dockerfile 不是普通文件")
        target.write_bytes(content)
        if target.read_bytes() != content:
            raise ContainerError("Dockerfile 写入后字节不一致")
    return {
        "schema_version": 1,
        "path": "Dockerfile",
        "sha256": hashlib.sha256(content).hexdigest(),
        "bytes": len(content),
        "go_image": content.splitlines()[0].decode("ascii").removeprefix("FROM "),
        "working_directory": _working_directory(working_directory),
        "target_command": target_command.strip(),
    }


def verify_docker_tree(
    source_root: Path | str,
    *,
    sample_id: str,
    phase: str,
    expect_pass: bool,
    docker_executable: Path | str | None = None,
    timeout_seconds: int = 1200,
) -> dict[str, Any]:
    """Build a frozen tree and verify its Dockerfile default command result."""

    root = _real_tree(source_root, "Docker 验证树")
    dockerfile = root / "Dockerfile"
    if not dockerfile.is_file() or _is_link_or_reparse(dockerfile):
        raise ContainerError("Docker 验证树缺少普通 Dockerfile")
    if not SAFE_SAMPLE.fullmatch(sample_id) or not SAFE_SAMPLE.fullmatch(phase):
        raise ContainerError("Docker 样本或阶段标识不安全")
    executable = str(docker_executable) if docker_executable is not None else (
        shutil.which("docker.exe") or shutil.which("docker")
    )
    if not executable or not Path(executable).is_file():
        raise ContainerError("PATH 中没有可执行 Docker CLI")
    tag = (
        "go-harness-repro-"
        + re.sub(r"[^a-z0-9_.-]+", "-", sample_id.casefold()).strip("-._")
        + "-"
        + phase.casefold()
        + "-"
        + uuid.uuid4().hex[:12]
    )

    def run(arguments: list[str]) -> subprocess.CompletedProcess[str]:
        try:
            return subprocess.run(
                [executable, *arguments],
                cwd=root,
                env=os.environ.copy(),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout_seconds,
                check=False,
                shell=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise ContainerError(f"Docker {arguments[0]} 无法完成: {exc}") from exc

    build = run(["build", "--pull=false", "--tag", tag, "."])
    if build.returncode != 0:
        raise ContainerError("Dockerfile 构建失败")
    try:
        execution = run(["run", "--rm", tag])
        observed_pass = execution.returncode == 0
        if observed_pass != expect_pass:
            expectation = "通过" if expect_pass else "复现失败"
            raise ContainerError(f"Docker 默认测试没有按预期{expectation}")
        return {
            "schema_version": 1,
            "phase": phase,
            "expectation": "pass" if expect_pass else "fail",
            "build": {
                "command": "docker build --pull=false --tag <ephemeral> .",
                "returncode": build.returncode,
                "stdout": build.stdout,
                "stderr": build.stderr,
            },
            "run": {
                "command": "docker run --rm <ephemeral>",
                "returncode": execution.returncode,
                "stdout": execution.stdout,
                "stderr": execution.stderr,
            },
            "dockerfile_sha256": hashlib.sha256(dockerfile.read_bytes()).hexdigest(),
            "accepted": True,
        }
    finally:
        # The exact random tag belongs to this call and is never shared.
        run(["image", "rm", "--force", tag])


__all__ = [
    "ContainerError",
    "generate_dockerfile",
    "install_dockerfile",
    "verify_docker_tree",
]
