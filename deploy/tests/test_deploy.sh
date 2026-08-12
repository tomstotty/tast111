#!/usr/bin/env bash
set -euo pipefail

fail() {
  printf 'test_deploy.sh: %s\n' "$*" >&2
  exit 1
}

assert_contains() {
  local file=$1
  local expected=$2
  grep -F -- "$expected" "$file" >/dev/null || fail "missing '$expected' in $file"
}

test_root=$(mktemp -d "${TMPDIR:-/tmp}/go-harness-deploy-test.XXXXXX")
case $(realpath -e -- "$test_root") in
  /tmp/go-harness-deploy-test.*) ;;
  *) fail "unexpected temporary test root: $test_root" ;;
esac
trap 'rm -rf -- "$test_root"' EXIT

harness=$test_root/harness
runtime=$test_root/runtime
delivery=$test_root/delivery
template=$test_root/template.xlsx
fakebin=$test_root/fakebin
go_root=$test_root/go
mkdir -p -- "$harness/deploy" "$harness/engine/config" "$harness/engine/ops" "$harness/engine/tools" "$fakebin" "$go_root/bin"
cp -- "$(dirname -- "${BASH_SOURCE[0]}")/../install.sh" "$harness/deploy/install.sh"
cp -- "$(dirname -- "${BASH_SOURCE[0]}")/../run-slot.sh" "$harness/deploy/run-slot.sh"
chmod 700 "$harness/deploy/install.sh" "$harness/deploy/run-slot.sh"
printf 'fixed workbook template\n' >"$template"

cat >"$harness/engine/ops/deploy.sh" <<'SH'
#!/usr/bin/env bash
set -euo pipefail
action=$1
shift
[[ ${1:-} == --config && -n ${2:-} ]]
config=$2
if [[ $action == init ]]; then
  python3 - "$config" <<'PY'
import json
from pathlib import Path
import shlex
import sys

config = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
paths = config["paths"]
for value in paths.values():
    Path(value).mkdir(parents=True, exist_ok=True)
instance = config["deployment"]["instance_id"]
deployments = Path(paths["state_root"]) / "deployments"
deployments.mkdir(parents=True, exist_ok=True)
for slot in range(1, config["concurrency"]["controller_slots"] + 1):
    slot_name = f"{instance}-slot-{slot:02d}"
    slot_paths = {
        "GO_FACTORY_INSTANCE_ID": slot_name,
        "GO_FACTORY_STATE_ROOT": paths["state_root"],
        "GO_FACTORY_RUNS_ROOT": str(Path(paths["runs_root"]) / slot_name),
        "GO_FACTORY_WORKSPACE_ROOT": str(Path(paths["workspace_root"]) / slot_name),
        "GO_FACTORY_TEMP_ROOT": str(Path(paths["temp_root"]) / slot_name),
    }
    for key in ("GO_FACTORY_RUNS_ROOT", "GO_FACTORY_WORKSPACE_ROOT", "GO_FACTORY_TEMP_ROOT"):
        Path(slot_paths[key]).mkdir(parents=True, exist_ok=True)
    text = "".join(f"export {key}={shlex.quote(value)}\n" for key, value in slot_paths.items())
    (deployments / f"{slot_name}.env").write_text(text, encoding="utf-8")
PY
fi
SH
chmod 700 "$harness/engine/ops/deploy.sh"

cat >"$harness/engine/factory.py" <<'PY'
import os
from pathlib import Path
import sys
import time

if len(sys.argv) > 1 and sys.argv[1] == "hold":
    temp = Path(os.environ["GO_FACTORY_TEMP_ROOT"])
    (temp / "factory-started").write_text("started\n", encoding="utf-8")
    time.sleep(0.8)
PY

cat >"$harness/engine/tools/repository_campaign.py" <<'PY'
import json
import os
from pathlib import Path
import sys
import time

args = sys.argv[1:]
command = args[0]
temp = Path(os.environ["GO_FACTORY_TEMP_ROOT"])
if command == "claim":
    output = Path(args[args.index("--output") + 1])
    owner = args[args.index("--owner") + 1]
    lease = {
        "repo_key": "owner/repository",
        "canonical_url": "https://github.com/owner/repository",
        "campaign_id": "campaign-1",
        "owner": owner,
        "lease_token": "test-token",
        "fencing_token": 1,
        "lease_expires_at": time.time() + 3600,
    }
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(lease), encoding="utf-8")
    print(json.dumps(lease))
elif command == "heartbeat":
    lease_file = Path(args[1])
    json.loads(lease_file.read_text(encoding="utf-8"))
    heartbeat_log = temp / "heartbeat.log"
    existing = heartbeat_log.read_text(encoding="utf-8").count("\n") if heartbeat_log.exists() else 0
    fail_after = os.environ.get("FAIL_HEARTBEAT_AFTER")
    if fail_after is not None and existing >= int(fail_after):
        raise SystemExit(2)
    with heartbeat_log.open("a", encoding="utf-8") as stream:
        stream.write("heartbeat\n")
    print("{}")
else:
    print("{}")
PY

for tool in codex rg node docker bwrap; do
  cat >"$fakebin/$tool" <<'SH'
#!/usr/bin/env sh
printf '%s\n' 'fake tool'
SH
  chmod 700 "$fakebin/$tool"
done

python3 - "$fakebin/codex" "$harness/engine/config/default.json" <<'PY'
import hashlib
import json
from pathlib import Path
import sys

codex = Path(sys.argv[1])
config = {
    "model_metadata_policy": {
        "codex_version": "fake tool",
        "codex_sha256": hashlib.sha256(codex.read_bytes()).hexdigest(),
    }
}
Path(sys.argv[2]).write_text(json.dumps(config) + "\n", encoding="utf-8")
PY

cat >"$fakebin/findmnt" <<'SH'
#!/usr/bin/env sh
printf '%s\n' "${FAKE_FSTYPE:-ext4}"
SH
chmod 700 "$fakebin/findmnt"

cat >"$fakebin/sleep" <<'SH'
#!/usr/bin/env sh
exec /bin/sleep 0.05
SH
chmod 700 "$fakebin/sleep"

cat >"$go_root/bin/go" <<'SH'
#!/usr/bin/env sh
printf '%s\n' 'fake go'
SH
chmod 700 "$go_root/bin/go"

install_args=(
  "$harness/deploy/install.sh"
  --install-root "$harness"
  --runtime-root "$runtime"
  --delivery-root "$delivery"
  --publication-remote git@github.com:owner/tasks.git
  --delivery-template "$template"
  --instance-id deploy-test
  --slots 2
  --codex-bin "$fakebin/codex"
  --go-root "$go_root"
  --rg-bin "$fakebin/rg"
  --node-bin "$fakebin/node"
)

PATH="$fakebin:$PATH" FAKE_FSTYPE=ext4 "${install_args[@]}" >/dev/null
[[ -f $runtime/.go-harness-runtime.json ]] || fail "runtime marker was not created"
[[ -d $runtime/state/samples ]] || fail "runtime sample definitions root was not created"
[[ $(stat -c '%a' -- "$runtime/state/samples") == 700 ]] \
  || fail "runtime sample definitions root is not private"
assert_contains "$runtime/config/tools.env" \
  "GO_FACTORY_SAMPLE_DEFINITIONS_ROOT=$runtime/state/samples"
python3 - "$runtime/.go-harness-runtime.json" <<'PY'
import json
from pathlib import Path
import sys

marker = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
assert marker["schema_version"] == 2
assert marker["runtime_filesystem_type"] == "ext4"
assert marker["state_filesystem_type"] == "ext4"
for key in (
    "delivery_template_sha256",
    "deployment_config_sha256",
    "tools_environment_sha256",
):
    assert len(marker[key]) == 64
PY

python3 - "$runtime/config/deployment.json" <<'PY'
import json
from pathlib import Path
import sys

config = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
assert config["concurrency"]["task_agent_launch_cooldown_seconds"] == 0
assert config["concurrency"]["relay_request_interval_seconds"] == 0
PY

# An exact repeat is idempotent.
PATH="$fakebin:$PATH" FAKE_FSTYPE=ext4 "${install_args[@]}" >/dev/null

# All known non-local/remote filesystem families are rejected before SQLite use.
for filesystem_type in 9p drvfs ntfs3 nfs4 cifs fuseblk overlay exfat tmpfs; do
  error_file=$test_root/filesystem-$filesystem_type.err
  if PATH="$fakebin:$PATH" FAKE_FSTYPE=$filesystem_type "${install_args[@]}" \
      >/dev/null 2>"$error_file"; then
    fail "unsupported filesystem was accepted: $filesystem_type"
  fi
  assert_contains "$error_file" "unsupported $filesystem_type"
done

managed_template=$runtime/config/'Goleta-Go 专项数据生产.xlsx'
managed_sha_before=$(sha256sum -- "$managed_template" | awk '{print $1}')
printf 'drift\n' >>"$template"
if PATH="$fakebin:$PATH" FAKE_FSTYPE=ext4 "${install_args[@]}" \
    >/dev/null 2>"$test_root/template-drift.err"; then
  fail "template drift was silently accepted"
fi
assert_contains "$test_root/template-drift.err" "binding drift detected"
managed_sha_after=$(sha256sum -- "$managed_template" | awk '{print $1}')
[[ $managed_sha_before == "$managed_sha_after" ]] || fail "managed template was overwritten"

# Repository ownership can be claimed without loading a Relay credential.
env -u SUPER_RELAY_KEY PATH="$fakebin:$PATH" FAKE_FSTYPE=ext4 \
  "$runtime/bin/run-slot-01" repository-claim --repository https://github.com/owner/repository \
  >/dev/null
lease_file=$runtime/control/repository-leases/deploy-test-slot-01.json
[[ -s $lease_file ]] || fail "repository claim did not write the slot lease"

# Slot 01 remains exclusively locked while its supervisor renews the lease;
# slot 02 is independent and can run at the same time.
SUPER_RELAY_KEY=test-only PATH="$fakebin:$PATH" FAKE_FSTYPE=ext4 \
  "$runtime/bin/run-slot-01" hold >/dev/null 2>"$test_root/slot-01.err" &
slot_pid=$!
started=$runtime/temp/deploy-test-slot-01/factory-started
for _ in $(seq 1 100); do
  [[ -f $started ]] && break
  /bin/sleep 0.01
done
[[ -f $started ]] || fail "long-running slot did not start"

if SUPER_RELAY_KEY=test-only PATH="$fakebin:$PATH" FAKE_FSTYPE=ext4 \
    "$runtime/bin/run-slot-01" doctor >/dev/null 2>"$test_root/slot-lock.err"; then
  fail "a second process entered the same slot"
fi
assert_contains "$test_root/slot-lock.err" "already running"
SUPER_RELAY_KEY=test-only PATH="$fakebin:$PATH" FAKE_FSTYPE=ext4 \
  "$runtime/bin/run-slot-02" doctor >/dev/null
wait "$slot_pid"

heartbeat_log=$runtime/temp/deploy-test-slot-01/heartbeat.log
[[ -f $heartbeat_log ]] || fail "repository heartbeat was not started"
heartbeat_count=$(wc -l <"$heartbeat_log")
((heartbeat_count >= 2)) || fail "repository lease was not renewed in the background"

# Losing repository ownership terminates the supervised command and is not
# reported as a successful task.
# Let any already-started short heartbeat subprocess finish before measuring the
# next failure threshold.  Keep the monotonic log so a late prior heartbeat
# cannot make the new command fail during its initial ownership check.
/bin/sleep 0.1
heartbeat_count=$(wc -l <"$heartbeat_log")
fail_heartbeat_after=$((heartbeat_count + 2))
rm -f -- "$started"
if FAIL_HEARTBEAT_AFTER=$fail_heartbeat_after SUPER_RELAY_KEY=test-only PATH="$fakebin:$PATH" FAKE_FSTYPE=ext4 \
    "$runtime/bin/run-slot-01" hold >/dev/null 2>"$test_root/heartbeat-failure.err"; then
  fail "a command survived repository heartbeat failure"
fi
assert_contains "$test_root/heartbeat-failure.err" "command was terminated"

# A managed file cannot be changed behind the runtime marker.
printf '\n' >>"$runtime/config/deployment.json"
if env -u SUPER_RELAY_KEY PATH="$fakebin:$PATH" FAKE_FSTYPE=ext4 \
    "$runtime/bin/run-slot-02" repository-campaign status https://github.com/owner/repository \
    >/dev/null 2>"$test_root/config-drift.err"; then
  fail "a drifted deployment config was accepted"
fi
assert_contains "$test_root/config-drift.err" "deployment_config SHA-256 drift detected"

printf '%s\n' 'deploy tests: PASS'
