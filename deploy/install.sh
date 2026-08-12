#!/usr/bin/env bash
set -euo pipefail

umask 077

DEFAULT_HARNESS_REMOTE="git@github.com:Hulalalalalalalalalalala/go_harness.git"

usage() {
  cat <<'EOF'
Usage:
  deploy/install.sh \
    --install-root PATH \
    --runtime-root PATH \
    --delivery-root PATH \
    --publication-remote GIT_SSH_URL \
    --delivery-template FILE \
    [--harness-remote GIT_URL] \
    [--instance-id ID] \
    [--slots N] \
    [--codex-bin FILE] \
    [--go-root DIR] \
    [--rg-bin FILE] \
    [--node-bin FILE] \
    [--node-modules DIR]

Installs the Harness checkout and, when invoked from a separate bootstrap
checkout, fast-forwards an existing target checkout. It creates an external
runtime, renders five slot launchers by default, and runs the offline deployment
checks.
The relay credential is never read or written by this installer.
EOF
}

die() {
  printf 'install.sh: %s\n' "$*" >&2
  exit 2
}

require_value() {
  if (($# < 2)) || [[ -z $2 ]]; then
    die "$1 requires a value"
  fi
}

resolve_path() {
  realpath -m -- "$1"
}

resolve_existing_file() {
  local label=$1
  local value=$2
  local resolved
  [[ -f $value ]] || die "$label must resolve to a regular file: $value"
  resolved=$(realpath -e -- "$value")
  [[ -f $resolved ]] || die "$label must resolve to a regular file: $resolved"
  [[ -x $resolved ]] || die "$label is not executable: $resolved"
  printf '%s\n' "$resolved"
}

resolve_command() {
  local label=$1
  local requested=$2
  local found
  if [[ -n $requested ]]; then
    resolve_existing_file "$label" "$requested"
    return
  fi
  found=$(command -v -- "$label" 2>/dev/null || true)
  [[ -n $found ]] || die "missing required command: $label"
  resolve_existing_file "$label" "$found"
}

path_contains() {
  local parent=${1%/}
  local child=${2%/}
  [[ $child == "$parent" || $child == "$parent/"* ]]
}

nearest_existing_path() {
  local candidate=$1
  while [[ ! -e $candidate ]]; do
    [[ $candidate != / ]] || die "cannot find an existing parent for: $1"
    candidate=$(dirname -- "$candidate")
  done
  if [[ ! -d $candidate ]]; then
    candidate=$(dirname -- "$candidate")
  fi
  realpath -e -- "$candidate"
}

sqlite_filesystem_type() {
  local target=$1
  local existing
  local filesystem_type
  existing=$(nearest_existing_path "$target")
  filesystem_type=$(findmnt --first-only --noheadings --output FSTYPE --target "$existing" 2>/dev/null) \
    || die "cannot determine filesystem type for SQLite state: $target"
  filesystem_type=${filesystem_type//[[:space:]]/}
  filesystem_type=${filesystem_type,,}
  [[ -n $filesystem_type ]] || die "empty filesystem type for SQLite state: $target"
  case $filesystem_type in
    ext2|ext3|ext4|xfs|btrfs|zfs|f2fs|jfs|reiserfs|nilfs2|bcachefs|ubifs) ;;
    *) die "SQLite state requires a local Linux filesystem; $target is on unsupported $filesystem_type" ;;
  esac
  printf '%s\n' "$filesystem_type"
}

install_root=
runtime_root=
delivery_root=
publication_remote=
delivery_template=
harness_remote=$DEFAULT_HARNESS_REMOTE
instance_id=go-harness-01
slots=5
codex_requested=
go_root_requested=
rg_requested=
node_requested=
node_modules_requested=

while (($#)); do
  case $1 in
    --install-root|--runtime-root|--delivery-root|--publication-remote|--delivery-template|--harness-remote|--instance-id|--slots|--codex-bin|--go-root|--rg-bin|--node-bin|--node-modules)
      require_value "$@"
      option=$1
      value=$2
      shift 2
      case $option in
        --install-root) install_root=$value ;;
        --runtime-root) runtime_root=$value ;;
        --delivery-root) delivery_root=$value ;;
        --publication-remote) publication_remote=$value ;;
        --delivery-template) delivery_template=$value ;;
        --harness-remote) harness_remote=$value ;;
        --instance-id) instance_id=$value ;;
        --slots) slots=$value ;;
        --codex-bin) codex_requested=$value ;;
        --go-root) go_root_requested=$value ;;
        --rg-bin) rg_requested=$value ;;
        --node-bin) node_requested=$value ;;
        --node-modules) node_modules_requested=$value ;;
      esac
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *) die "unknown argument: $1" ;;
  esac
done

[[ -n $install_root ]] || die "--install-root is required"
[[ -n $runtime_root ]] || die "--runtime-root is required"
[[ -n $delivery_root ]] || die "--delivery-root is required"
[[ -n $publication_remote ]] || die "--publication-remote is required"
[[ -n $delivery_template ]] || die "--delivery-template is required"
[[ $instance_id =~ ^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$ ]] || die "invalid --instance-id"
[[ $slots =~ ^[1-9][0-9]?$ ]] || die "--slots must be between 1 and 99"
[[ $publication_remote =~ ^git@github\.com:[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+\.git$ ]] || die "--publication-remote must be a GitHub SSH URL ending in .git"

for command_name in git python3 docker bwrap findmnt realpath flock; do
  command -v -- "$command_name" >/dev/null 2>&1 || die "missing required command: $command_name"
done

python_bin=$(resolve_command python3 "")

script_dir=$(CDPATH= cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
checkout_root=$(realpath -e -- "$script_dir/..")

[[ ! -L $install_root ]] || die "--install-root must not be a symbolic link"
[[ ! -L $runtime_root ]] || die "--runtime-root must not be a symbolic link"
[[ ! -L $delivery_root ]] || die "--delivery-root must not be a symbolic link"
install_root=$(resolve_path "$install_root")
runtime_root=$(resolve_path "$runtime_root")
delivery_root=$(resolve_path "$delivery_root")
[[ -f $delivery_template ]] || die "--delivery-template does not exist: $delivery_template"
delivery_template=$(realpath -e -- "$delivery_template")

[[ $install_root != / && $runtime_root != / && $delivery_root != / ]] || die "filesystem root cannot be used"
if [[ -n ${HOME:-} ]]; then
  [[ $install_root != "$HOME" && $runtime_root != "$HOME" && $delivery_root != "$HOME" ]] || die "a user home directory cannot be used directly"
fi
if path_contains "$install_root" "$runtime_root" || path_contains "$runtime_root" "$install_root"; then
  die "install and runtime roots must be completely separate"
fi
if path_contains "$install_root" "$delivery_root" || path_contains "$delivery_root" "$install_root"; then
  die "install and delivery roots must be completely separate"
fi
if path_contains "$delivery_root" "$runtime_root" || path_contains "$runtime_root" "$delivery_root"; then
  die "runtime and delivery roots must be completely separate"
fi

# SQLite WAL and the file leases above it are only supported on a local Linux
# filesystem.  Check the nearest existing ancestor before creating anything;
# the exact state directory is checked again after it exists.
sqlite_filesystem_type "$runtime_root" >/dev/null

if [[ $install_root != "$checkout_root" ]]; then
  if [[ -d $install_root/.git ]]; then
    [[ -z $(git -C "$install_root" status --porcelain --untracked-files=normal) ]] || die "target Harness checkout has local changes"
    target_remote=$(git -C "$install_root" remote get-url origin)
    [[ $target_remote == "$harness_remote" ]] || die "target origin does not match --harness-remote"
    branch=$(git -C "$install_root" symbolic-ref --quiet --short HEAD) || die "target Harness checkout is detached"
    git -C "$install_root" fetch --prune origin
    git -C "$install_root" merge --ff-only "origin/$branch"
  else
    if [[ -e $install_root && -n $(find "$install_root" -mindepth 1 -maxdepth 1 -print -quit 2>/dev/null) ]]; then
      die "--install-root exists and is not an empty directory or Harness checkout"
    fi
    mkdir -p -- "$(dirname -- "$install_root")"
    git clone -- "$harness_remote" "$install_root"
  fi
fi

engine_root=$install_root/engine
[[ -x $engine_root/ops/deploy.sh && -f $engine_root/factory.py ]] || die "installed checkout is missing engine deployment files"

codex_bin=$(resolve_command codex "$codex_requested")
rg_bin=$(resolve_command rg "$rg_requested")
node_bin=$(resolve_command node "$node_requested")

if [[ -n $go_root_requested ]]; then
  [[ -d $go_root_requested ]] || die "--go-root must resolve to a directory"
  go_root=$(realpath -e -- "$go_root_requested")
else
  go_command=$(resolve_command go "")
  go_root=$($go_command env GOROOT)
  [[ -d $go_root ]] || die "go env GOROOT returned an invalid directory"
  go_root=$(realpath -e -- "$go_root")
fi
go_bin=$(resolve_existing_file go "$go_root/bin/go")

"$codex_bin" --version >/dev/null 2>&1 || die "Codex CLI version probe failed"
"$go_bin" version >/dev/null 2>&1 || die "Go version probe failed"
"$rg_bin" --version >/dev/null 2>&1 || die "ripgrep version probe failed"
"$node_bin" --version >/dev/null 2>&1 || die "Node.js version probe failed"
bwrap --version >/dev/null 2>&1 || die "bubblewrap version probe failed"
docker version >/dev/null 2>&1 || die "Docker daemon is unavailable to the installing user"

"$python_bin" - "$engine_root/config/default.json" "$codex_bin" <<'PY' \
  || die "Codex CLI does not match the pinned model-compatibility catalog"
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys

config_path = Path(sys.argv[1])
codex_path = Path(sys.argv[2])
try:
    config = json.loads(config_path.read_text(encoding="utf-8"))
    policy = config["model_metadata_policy"]
    expected_sha = policy["codex_sha256"]
    expected_version = policy["codex_version"]
except (OSError, KeyError, TypeError, json.JSONDecodeError) as exc:
    raise SystemExit(f"invalid model compatibility policy: {exc}") from exc
if not isinstance(expected_sha, str) or not re.fullmatch(r"[0-9a-f]{64}", expected_sha):
    raise SystemExit("model_metadata_policy.codex_sha256 is invalid")
if not isinstance(expected_version, str) or not expected_version.strip():
    raise SystemExit("model_metadata_policy.codex_version is invalid")
actual_sha = hashlib.sha256(codex_path.read_bytes()).hexdigest()
actual_version = subprocess.check_output(
    [str(codex_path), "--version"], text=True, stderr=subprocess.STDOUT
).strip()
if actual_sha != expected_sha or actual_version != expected_version:
    raise SystemExit(
        "Codex CLI compatibility mismatch: "
        f"expected {expected_version} {expected_sha}, got {actual_version} {actual_sha}"
    )
PY

node_modules=
if [[ -n $node_modules_requested ]]; then
  [[ -d $node_modules_requested ]] || die "--node-modules must resolve to a directory"
  node_modules=$(realpath -e -- "$node_modules_requested")
  [[ -f $node_modules/@oai/artifact-tool/package.json ]] || die "--node-modules does not contain @oai/artifact-tool"
fi

runtime_marker=$runtime_root/.go-harness-runtime.json
[[ ! -L $runtime_marker ]] || die "runtime marker must not be a symbolic link"
if [[ -e $runtime_root && ! -d $runtime_root ]]; then
  die "--runtime-root exists but is not a directory"
fi
if [[ -d $runtime_root && ! -f $runtime_marker && -n $(find "$runtime_root" -mindepth 1 -maxdepth 1 -print -quit) ]]; then
  die "non-empty runtime root is not managed by this installer"
fi
mkdir -p -- "$runtime_root/config" "$runtime_root/bin" "$runtime_root/control" "$runtime_root/state/samples"
chmod 700 "$runtime_root" "$runtime_root/config" "$runtime_root/bin" "$runtime_root/control" "$runtime_root/state" "$runtime_root/state/samples"
runtime_filesystem_type=$(sqlite_filesystem_type "$runtime_root")
state_filesystem_type=$(sqlite_filesystem_type "$runtime_root/control")

"$python_bin" - "$runtime_marker" "$install_root" "$runtime_root" "$delivery_root" "$delivery_template" "$publication_remote" "$instance_id" "$slots" "$codex_bin" "$go_root" "$go_bin" "$rg_bin" "$node_bin" "$node_modules" "$runtime_filesystem_type" "$state_filesystem_type" <<'PY'
import hashlib
import json
import os
from pathlib import Path
import shlex
import sys
import tempfile

(
    marker_name, install_name, runtime_name, delivery_name, template_name,
    publication_remote, instance_id, slots_text, codex_name, go_root_name,
    go_bin_name, rg_name, node_name, node_modules_name, runtime_filesystem_type,
    state_filesystem_type,
) = sys.argv[1:]

marker_path = Path(marker_name)
install_root = Path(install_name)
runtime_root = Path(runtime_name)
delivery_root = Path(delivery_name)
template = Path(template_name)
slots = int(slots_text)

def digest(path: Path) -> str:
    value = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            value.update(block)
    return value.hexdigest()

def atomic_text(path: Path, content: str, mode: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary_name, path)
    except BaseException:
        try:
            os.unlink(temporary_name)
        except FileNotFoundError:
            pass
        raise

def atomic_bytes(path: Path, content: bytes, mode: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "wb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary_name, path)
    except BaseException:
        try:
            os.unlink(temporary_name)
        except FileNotFoundError:
            pass
        raise

managed_template = runtime_root / "config" / "Goleta-Go 专项数据生产.xlsx"
template_bytes = template.read_bytes()
if not template_bytes:
    raise SystemExit("delivery template is empty")
template_sha256 = hashlib.sha256(template_bytes).hexdigest()

config = {
    "schema_version": 1,
    "deployment": {"instance_id": instance_id, "runtime_profile": "auto"},
    "paths": {
        "state_root": str(runtime_root / "control"),
        "runs_root": str(runtime_root / "runs"),
        "workspace_root": str(runtime_root / "task-capsules"),
        "delivery_root": str(delivery_root),
        "source_root": str(runtime_root / "sources"),
        "temp_root": str(runtime_root / "temp"),
    },
    "concurrency": {
        "controller_slots": slots,
        "task_agent_slots": slots,
        "docker_slots": slots,
        "task_agent_launch_cooldown_seconds": 0,
        "relay_request_interval_seconds": 0,
        "job_lease_seconds": 180,
        "job_heartbeat_seconds": 30,
    },
    "publication": {
        "remote": publication_remote,
        "branch_template": "{task_type}_{library}_{sequence:03d}",
    },
    "delivery": {"template": str(managed_template)},
}
config_path = runtime_root / "config" / "deployment.json"
config_text = json.dumps(config, ensure_ascii=False, indent=2) + "\n"
config_sha256 = hashlib.sha256(config_text.encode("utf-8")).hexdigest()

tools = {
    "GO_HARNESS_INSTALL_ROOT": str(install_root),
    "GO_HARNESS_RUNTIME_ROOT": str(runtime_root),
    "GO_HARNESS_INSTANCE_ID": instance_id,
    "GO_HARNESS_SLOTS": str(slots),
    "GO_HARNESS_PYTHON_BIN": str(Path(sys.executable).resolve()),
    "GO_HARNESS_REPOSITORY_LEASE_SECONDS": "3600",
    "GO_HARNESS_REPOSITORY_HEARTBEAT_SECONDS": "300",
    "GO_HARNESS_TOOL_PATH": ":".join(dict.fromkeys([
        str(Path(codex_name).parent), str(Path(go_bin_name).parent),
        str(Path(rg_name).parent), str(Path(node_name).parent),
    ])),
    "GO_FACTORY_CONFIG": str(config_path),
    "GO_FACTORY_CODEX_BIN": codex_name,
    "GO_FACTORY_CODEX_SHA256": digest(Path(codex_name)),
    "GO_FACTORY_AGENT_GO_ROOT": go_root_name,
    "GO_FACTORY_AGENT_GO_SHA256": digest(Path(go_bin_name)),
    "GO_FACTORY_AGENT_RG": rg_name,
    "GO_FACTORY_AGENT_RG_SHA256": digest(Path(rg_name)),
    "GO_FACTORY_ARTIFACT_NODE": node_name,
    "GO_FACTORY_SAMPLE_DEFINITIONS_ROOT": str(runtime_root / "state" / "samples"),
}
if node_modules_name:
    tools["GO_FACTORY_NODE_MODULES"] = node_modules_name
tools_path = runtime_root / "config" / "tools.env"
tools_text = "".join(f"export {key}={shlex.quote(value)}\n" for key, value in sorted(tools.items()))
tools_sha256 = hashlib.sha256(tools_text.encode("utf-8")).hexdigest()

marker = {
    "schema_version": 2,
    "managed_by": "go_harness/deploy/install.sh",
    "install_root": str(install_root),
    "runtime_root": str(runtime_root),
    "runtime_filesystem_type": runtime_filesystem_type,
    "state_filesystem_type": state_filesystem_type,
    "delivery_template": str(managed_template),
    "delivery_template_sha256": template_sha256,
    "deployment_config": str(config_path),
    "deployment_config_sha256": config_sha256,
    "tools_environment": str(tools_path),
    "tools_environment_sha256": tools_sha256,
}

bound_files = (
    (managed_template, template_sha256, "delivery template"),
    (config_path, config_sha256, "deployment config"),
    (tools_path, tools_sha256, "tools environment"),
)
if marker_path.exists():
    if marker_path.is_symlink() or not marker_path.is_file():
        raise SystemExit("runtime marker is not a regular file")
    try:
        current = json.loads(marker_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise SystemExit(f"runtime marker is invalid: {exc}") from exc
    if current != marker:
        raise SystemExit(
            "runtime marker binding drift detected; use the identical template/config/tools "
            "or choose a new empty runtime root"
        )
    for path, expected_sha256, label in bound_files:
        if path.is_symlink() or not path.is_file():
            raise SystemExit(f"bound {label} is missing or not a regular file: {path}")
        if digest(path) != expected_sha256:
            raise SystemExit(f"bound {label} SHA-256 drift detected: {path}")
else:
    atomic_bytes(managed_template, template_bytes, 0o600)
    atomic_text(config_path, config_text, 0o600)
    atomic_text(tools_path, tools_text, 0o600)
    # Publish the marker last.  A marker therefore only ever describes a
    # complete, byte-bound managed configuration.
    atomic_text(marker_path, json.dumps(marker, ensure_ascii=False, indent=2) + "\n", 0o600)

runner = install_root / "deploy" / "run-slot.sh"
for slot in range(1, slots + 1):
    wrapper = runtime_root / "bin" / f"run-slot-{slot:02d}"
    command = (
        "#!/bin/sh\n"
        f"exec {shlex.quote(str(runner))} --runtime-root "
        f"{shlex.quote(str(runtime_root))} --slot {slot} -- \"$@\"\n"
    )
    atomic_text(wrapper, command, 0o700)
PY

tools_env=$runtime_root/config/tools.env
# tools.env is generated by this installer, contains no credential, and is mode 0600.
set -a
# shellcheck disable=SC1090
source "$tools_env"
set +a
PATH="$GO_HARNESS_TOOL_PATH:$PATH"
export PATH

"$engine_root/ops/deploy.sh" preflight --config "$runtime_root/config/deployment.json"
"$engine_root/ops/deploy.sh" init --config "$runtime_root/config/deployment.json"
"$engine_root/ops/deploy.sh" status --config "$runtime_root/config/deployment.json"

if [[ -z $node_modules ]]; then
  printf '%s\n' 'warning: @oai/artifact-tool was not configured; workbook export is disabled for this runtime. Configure --node-modules on the first install, or reinstall with a new empty --runtime-root.' >&2
fi
printf 'Harness installed at %s\nRuntime initialized at %s\nSlot launchers: %s/bin/run-slot-01 .. run-slot-%02d\n' \
  "$install_root" "$runtime_root" "$runtime_root" "$slots"
