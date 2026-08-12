#!/usr/bin/env bash
set -euo pipefail

umask 077

usage() {
  cat <<'EOF'
Usage: deploy/run-slot.sh --runtime-root PATH --slot N -- FACTORY_ARGUMENTS...
       deploy/run-slot.sh --runtime-root PATH --slot N -- repository-claim [--repository URL]
       deploy/run-slot.sh --runtime-root PATH --slot N -- repository-campaign ARGUMENTS...

Factory task commands require SUPER_RELAY_KEY in the caller environment. This
launcher does not read ~/.bashrc and never stores or prints the credential.
Repository catalog commands do not require the Relay credential.
EOF
}

die() {
  printf 'run-slot.sh: %s\n' "$*" >&2
  exit 2
}

sqlite_filesystem_type() {
  local target=$1
  local filesystem_type
  filesystem_type=$(findmnt --first-only --noheadings --output FSTYPE --target "$target" 2>/dev/null) \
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

runtime_root=
slot=
while (($#)); do
  case $1 in
    --runtime-root)
      (($# >= 2)) || die "--runtime-root requires a value"
      runtime_root=$2
      shift 2
      ;;
    --slot)
      (($# >= 2)) || die "--slot requires a value"
      slot=$2
      shift 2
      ;;
    --)
      shift
      break
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *) die "unknown argument: $1" ;;
  esac
done

[[ -n $runtime_root ]] || die "--runtime-root is required"
[[ $slot =~ ^[1-9][0-9]?$ ]] || die "--slot must be between 1 and 99"
for command_name in realpath findmnt flock python3 mktemp; do
  command -v -- "$command_name" >/dev/null 2>&1 || die "missing required command: $command_name"
done
[[ -d $runtime_root && ! -L $runtime_root ]] || die "runtime root is not a real directory"
runtime_root=$(realpath -e -- "$runtime_root")

runtime_marker=$runtime_root/.go-harness-runtime.json
[[ -f $runtime_marker && ! -L $runtime_marker ]] || die "missing managed runtime marker"
state_root=$(python3 - "$runtime_marker" "$runtime_root" <<'PY'
import hashlib
import json
from pathlib import Path
import sys

marker_path = Path(sys.argv[1])
runtime_root = Path(sys.argv[2])

def digest(path: Path) -> str:
    value = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            value.update(block)
    return value.hexdigest()

try:
    marker = json.loads(marker_path.read_text(encoding="utf-8"))
    if marker.get("schema_version") != 2:
        raise ValueError("unsupported runtime marker schema")
    if marker.get("managed_by") != "go_harness/deploy/install.sh":
        raise ValueError("runtime marker owner mismatch")
    if marker.get("runtime_root") != str(runtime_root):
        raise ValueError("runtime marker path mismatch")
    bindings = (
        ("delivery_template", "delivery_template_sha256", runtime_root / "config" / "Goleta-Go 专项数据生产.xlsx"),
        ("deployment_config", "deployment_config_sha256", runtime_root / "config" / "deployment.json"),
        ("tools_environment", "tools_environment_sha256", runtime_root / "config" / "tools.env"),
    )
    for path_key, digest_key, expected_path in bindings:
        path = Path(marker.get(path_key, ""))
        if path != expected_path or path.is_symlink() or not path.is_file():
            raise ValueError(f"bound {path_key} path is invalid")
        if digest(path) != marker.get(digest_key):
            raise ValueError(f"bound {path_key} SHA-256 drift detected")
    config_path = Path(marker["deployment_config"])
    config = json.loads(config_path.read_text(encoding="utf-8"))
    state_root = Path(config["paths"]["state_root"])
    if not state_root.is_absolute():
        raise ValueError("configured state root is not absolute")
    print(state_root)
except (OSError, KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
    print(f"run-slot.sh: invalid managed runtime binding: {exc}", file=sys.stderr)
    raise SystemExit(2)
PY
) || exit $?

[[ -d $state_root && ! -L $state_root ]] || die "configured SQLite state root is not a real directory"
sqlite_filesystem_type "$runtime_root" >/dev/null
sqlite_filesystem_type "$state_root" >/dev/null

tools_env=$runtime_root/config/tools.env
[[ -f $tools_env && ! -L $tools_env ]] || die "missing managed tools.env"
set -a
# shellcheck disable=SC1090
source "$tools_env"
set +a

[[ ${GO_HARNESS_RUNTIME_ROOT:-} == "$runtime_root" ]] || die "tools.env belongs to another runtime"
[[ ${GO_HARNESS_SLOTS:-} =~ ^[1-9][0-9]?$ ]] || die "tools.env has an invalid slot count"
((slot <= GO_HARNESS_SLOTS)) || die "slot exceeds configured slot count"
[[ ${GO_HARNESS_REPOSITORY_LEASE_SECONDS:-} =~ ^[1-9][0-9]*$ ]] \
  || die "tools.env has an invalid repository lease duration"
[[ ${GO_HARNESS_REPOSITORY_HEARTBEAT_SECONDS:-} =~ ^[1-9][0-9]*$ ]] \
  || die "tools.env has an invalid repository heartbeat interval"
((GO_HARNESS_REPOSITORY_HEARTBEAT_SECONDS < GO_HARNESS_REPOSITORY_LEASE_SECONDS / 2)) \
  || die "repository heartbeat interval must be less than half the lease duration"

slot_name=$(printf '%s-slot-%02d' "$GO_HARNESS_INSTANCE_ID" "$slot")
slot_env=$runtime_root/control/deployments/$slot_name.env
[[ -f $slot_env && ! -L $slot_env ]] || die "missing initialized slot environment: $slot_env"
# shellcheck disable=SC1090
source "$slot_env"

lock_path=$runtime_root/control/deployments/$slot_name.lock
[[ ! -L $lock_path ]] || die "slot lock must not be a symbolic link"
exec 9>"$lock_path"
chmod 600 "$lock_path"
flock -n 9 || die "slot $slot is already running"

engine_root=$GO_HARNESS_INSTALL_ROOT/engine
[[ -f $engine_root/factory.py && ! -L $engine_root/factory.py ]] || die "installed engine is missing"
[[ -x $GO_HARNESS_PYTHON_BIN ]] || die "configured Python is not executable"
PATH="$GO_HARNESS_TOOL_PATH:$PATH"
export PATH
cd -- "$engine_root"
if [[ ${1:-} == repository-claim ]]; then
  shift
  lease_root=$runtime_root/control/repository-leases
  mkdir -p -- "$lease_root"
  chmod 700 "$lease_root"
  lease_file=$lease_root/$slot_name.json
  [[ ! -L $lease_file ]] || die "repository lease file must not be a symbolic link"
  exec "$GO_HARNESS_PYTHON_BIN" tools/repository_campaign.py claim \
    --owner "$slot_name" \
    --lease-seconds "$GO_HARNESS_REPOSITORY_LEASE_SECONDS" \
    --output "$lease_file" \
    "$@"
fi

requires_relay=1
repository_subcommand=
if [[ ${1:-} == repository-campaign ]]; then
  shift
  requires_relay=0
  repository_subcommand=${1:-}
  command=("$GO_HARNESS_PYTHON_BIN" tools/repository_campaign.py "$@")
else
  command=("$GO_HARNESS_PYTHON_BIN" factory.py "$@")
fi

if ((requires_relay)); then
  [[ -n ${SUPER_RELAY_KEY:-} ]] || die "SUPER_RELAY_KEY is not set in the caller environment"
fi

lease_file=$runtime_root/control/repository-leases/$slot_name.json
if [[ ! -f $lease_file || -L $lease_file || $repository_subcommand == heartbeat ]]; then
  exec "${command[@]}"
fi

# Keep the repository claim alive for any long-running command launched by this
# slot.  The heartbeat is a child of the lock-owning supervisor, so it does not
# need (and cannot accidentally contend for) a second slot lock.
heartbeat_once() {
  "$GO_HARNESS_PYTHON_BIN" tools/repository_campaign.py heartbeat "$lease_file" \
    --lease-seconds "$GO_HARNESS_REPOSITORY_LEASE_SECONDS" >/dev/null
}

heartbeat_once || die "repository lease is absent, expired, or no longer owned by this slot"
[[ -d ${GO_FACTORY_TEMP_ROOT:-} && ! -L ${GO_FACTORY_TEMP_ROOT:-} ]] \
  || die "slot temp root is not a real directory"
heartbeat_failure=$(mktemp "$GO_FACTORY_TEMP_ROOT/repository-heartbeat.XXXXXX")
heartbeat_pid=
child_pid=

cleanup_supervisor() {
  if [[ -n $heartbeat_pid ]] && kill -0 "$heartbeat_pid" 2>/dev/null; then
    kill "$heartbeat_pid" 2>/dev/null || true
    wait "$heartbeat_pid" 2>/dev/null || true
  fi
  rm -f -- "$heartbeat_failure"
}

forward_signal() {
  local signal=$1
  if [[ -n $child_pid ]] && kill -0 "$child_pid" 2>/dev/null; then
    kill -s "$signal" "$child_pid" 2>/dev/null || true
  fi
}

trap cleanup_supervisor EXIT
trap 'forward_signal TERM' TERM
trap 'forward_signal INT' INT

"${command[@]}" &
child_pid=$!
(
  while sleep "$GO_HARNESS_REPOSITORY_HEARTBEAT_SECONDS"; do
    kill -0 "$child_pid" 2>/dev/null || exit 0
    if ! heartbeat_once 2>"$heartbeat_failure"; then
      printf '%s\n' 'repository lease heartbeat failed' >"$heartbeat_failure"
      kill -TERM "$child_pid" 2>/dev/null || true
      exit 1
    fi
  done
) &
heartbeat_pid=$!

set +e
wait "$child_pid"
command_status=$?
set -e
if [[ -s $heartbeat_failure ]]; then
  printf '%s\n' 'run-slot.sh: repository lease heartbeat failed; command was terminated' >&2
  command_status=70
fi
exit "$command_status"
