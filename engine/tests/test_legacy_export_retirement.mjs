import assert from "node:assert/strict";
import crypto from "node:crypto";
import fs from "node:fs/promises";
import os from "node:os";
import path from "node:path";
import test from "node:test";

import {
  createLegacyExportRetirement,
  LEGACY_EXPORT_RETIREMENT_REASON,
  retirementReceiptPath,
  validateLegacyExportRetirement,
} from "../tools/legacy_export_retirement.mjs";
import { loadLatestRecords } from "../tools/build_delivery_workbooks.mjs";

async function writeJson(target, value) {
  await fs.writeFile(target, `${JSON.stringify(value, null, 2)}\n`, "utf8");
}

async function descriptor(target) {
  const bytes = await fs.readFile(target);
  return {
    size: bytes.length,
    sha256: crypto.createHash("sha256").update(bytes).digest("hex"),
  };
}

async function fixture() {
  const root = await fs.mkdtemp(path.join(os.tmpdir(), "legacy-export-retirement-"));
  const stateRoot = path.join(root, "state");
  const runsRoot = path.join(root, "runs");
  const sampleId = "bugfix_fixture_001";
  const runId = "20260101T000000-fixture001";
  const runDir = path.join(runsRoot, "slot-01", sampleId, runId);
  await fs.mkdir(runDir, { recursive: true });

  await writeJson(path.join(runDir, "export.json"), {
    sample_id: sampleId,
    delivery_status: "accepted",
    workflow_state: "accepted",
    workflow_terminal: true,
    workflow_complete: true,
    eligible_for_final_dataset: true,
    output_bucket: "confirmed",
    decision: "accepted",
  });
  await writeJson(path.join(runDir, "gate.json"), {
    sample_id: sampleId,
    run_id: runId,
    decision: "accepted",
    checks: { legacy_checks_passed: true },
  });
  await writeJson(path.join(runDir, "run.json"), {
    sample_id: sampleId,
    run_id: runId,
    status: "completed",
    returncode: 0,
    timed_out: false,
    final_message_present: true,
  });
  await fs.writeFile(
    path.join(runDir, "trajectory.jsonl"),
    [
      JSON.stringify({ type: "thread.started", thread_id: "11111111-2222-4333-8444-555555555555" }),
      JSON.stringify({ type: "turn.started" }),
      "",
    ].join("\n"),
    "utf8",
  );
  await writeJson(path.join(runDir, "codex-command.json"), {
    argv: ["codex", "exec", "--ephemeral", "--json"],
  });

  const runDescriptor = await descriptor(path.join(runDir, "run.json"));
  const trajectoryDescriptor = await descriptor(path.join(runDir, "trajectory.jsonl"));
  const exportDescriptor = await descriptor(path.join(runDir, "export.json"));
  const gateDescriptor = await descriptor(path.join(runDir, "gate.json"));
  await writeJson(path.join(runDir, "trajectory-audit.json"), {
    sample_id: sampleId,
    run_id: runId,
    artifact_bindings: {
      run_sha256: runDescriptor.sha256,
      trajectory_sha256: trajectoryDescriptor.sha256,
    },
  });
  await writeJson(path.join(runDir, "formal-export-receipt.json"), {
    sample_id: sampleId,
    run_id: runId,
    schema_version: 1,
    flow: "pipeline",
    stage: "export",
    owner: "script",
    status: "completed",
    export_sha256: exportDescriptor.sha256,
    formal_delivery: {
      trajectory: {
        size: trajectoryDescriptor.size,
        sha256: trajectoryDescriptor.sha256,
      },
    },
  });
  const artifact = (name, item) => ({
    path: `/controller/runs/slot-01/${sampleId}/${runId}/${name}`,
    exists: true,
    valid: true,
    size_bytes: item.size,
    sha256: item.sha256,
  });
  await writeJson(path.join(runDir, "evidence-index.json"), {
    sample_id: sampleId,
    run_id: runId,
    complete: true,
    workflow_state: "accepted",
    workflow_terminal: true,
    eligible_for_final_dataset: true,
    decision: "accepted",
    artifacts: [
      artifact("export.json", exportDescriptor),
      artifact("gate.json", gateDescriptor),
      artifact("run.json", runDescriptor),
      artifact("trajectory.jsonl", trajectoryDescriptor),
    ],
  });
  return {
    root,
    stateRoot,
    runsRoot,
    runDir,
    sampleId,
    runId,
    options: { stateRoot, runsRoot, runDir },
  };
}

test("creates an external exact retirement receipt without changing the legacy run", async (t) => {
  const item = await fixture();
  t.after(() => fs.rm(item.root, { recursive: true, force: true }));
  const tracked = ["export.json", "gate.json", "run.json", "trajectory.jsonl"];
  const before = Object.fromEntries(await Promise.all(tracked.map(async (name) => [
    name, (await descriptor(path.join(item.runDir, name))).sha256,
  ])));

  const created = await createLegacyExportRetirement(item.options);
  assert.equal(created.valid, true);
  assert.equal(created.reason, LEGACY_EXPORT_RETIREMENT_REASON);
  assert.equal(
    created.receipt_path,
    retirementReceiptPath(item.stateRoot, item.sampleId, item.runId),
  );
  assert.equal((await validateLegacyExportRetirement(item.options)).receipt_sha256, created.receipt_sha256);
  const after = Object.fromEntries(await Promise.all(tracked.map(async (name) => [
    name, (await descriptor(path.join(item.runDir, name))).sha256,
  ])));
  assert.deepEqual(after, before);
});

test("rejects any tracked legacy artifact drift", async (t) => {
  const item = await fixture();
  t.after(() => fs.rm(item.root, { recursive: true, force: true }));
  await createLegacyExportRetirement(item.options);
  await fs.appendFile(path.join(item.runDir, "export.json"), " ", "utf8");
  await assert.rejects(
    validateLegacyExportRetirement(item.options),
    /绑定已漂移|未精确覆盖/,
  );
});

test("rejects receipt reason tampering instead of falling back", async (t) => {
  const item = await fixture();
  t.after(() => fs.rm(item.root, { recursive: true, force: true }));
  await createLegacyExportRetirement(item.options);
  const receiptPath = retirementReceiptPath(item.stateRoot, item.sampleId, item.runId);
  const receipt = JSON.parse(await fs.readFile(receiptPath, "utf8"));
  receipt.reason = "skip_any_invalid_export";
  await writeJson(receiptPath, receipt);
  await assert.rejects(validateLegacyExportRetirement(item.options), /版本、类型、原因或时间无效/);
});

test("rejects non-ephemeral runs and runs that have a rollout binding", async (t) => {
  const nonEphemeral = await fixture();
  const hasBinding = await fixture();
  t.after(() => fs.rm(nonEphemeral.root, { recursive: true, force: true }));
  t.after(() => fs.rm(hasBinding.root, { recursive: true, force: true }));

  await writeJson(path.join(nonEphemeral.runDir, "codex-command.json"), {
    argv: ["codex", "exec", "--json"],
  });
  await assert.rejects(
    createLegacyExportRetirement(nonEphemeral.options),
    /没有唯一 --ephemeral/,
  );

  await writeJson(path.join(hasBinding.runDir, "session-rollout-binding.json"), { schema_version: 1 });
  await assert.rejects(
    createLegacyExportRetirement(hasBinding.options),
    /session-rollout-binding\.json 必须缺失/,
  );
});

test("workbook loader skips only an exactly validated retirement", async (t) => {
  const item = await fixture();
  t.after(() => fs.rm(item.root, { recursive: true, force: true }));
  await createLegacyExportRetirement(item.options);

  const loaded = await loadLatestRecords(item.stateRoot, item.runsRoot, "git@github.com:owner/repo.git");
  assert.equal(loaded.records.length, 0);
  assert.equal(loaded.excluded.length, 0);
  assert.equal(loaded.retired.length, 1);
  assert.equal(loaded.retired[0].sample_id, item.sampleId);

  const receiptPath = retirementReceiptPath(item.stateRoot, item.sampleId, item.runId);
  const receipt = JSON.parse(await fs.readFile(receiptPath, "utf8"));
  receipt.reason = "tampered";
  await writeJson(receiptPath, receipt);
  const tampered = await loadLatestRecords(
    item.stateRoot, item.runsRoot, "git@github.com:owner/repo.git",
  );
  assert.equal(tampered.records.length, 0);
  assert.equal(tampered.retired.length, 0);
  assert.equal(tampered.excluded.length, 1);
  assert.match(tampered.excluded[0].reason, /legacy retirement receipt 无效/);
});

test("workbook loader does not skip a legacy-shaped export without a receipt", async (t) => {
  const item = await fixture();
  t.after(() => fs.rm(item.root, { recursive: true, force: true }));
  const loaded = await loadLatestRecords(item.stateRoot, item.runsRoot, "git@github.com:owner/repo.git");
  assert.equal(loaded.records.length, 0);
  assert.equal(loaded.retired.length, 0);
  assert.equal(loaded.excluded.length, 1);
});
