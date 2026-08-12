#!/usr/bin/env node

import crypto from "node:crypto";
import fs from "node:fs/promises";
import path from "node:path";
import process from "node:process";
import { pathToFileURL } from "node:url";

export const LEGACY_EXPORT_RETIREMENT_REASON = "legacy_ephemeral_no_rollout";
export const LEGACY_EXPORT_RETIREMENT_SCHEMA_VERSION = 1;

const SAFE_ID = /^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$/;
const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[1-8][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i;
const TRACKED_ARTIFACTS = [
  "export.json",
  "gate.json",
  "run.json",
  "trajectory.jsonl",
  "codex-command.json",
  "trajectory-audit.json",
  "formal-export-receipt.json",
  "evidence-index.json",
];
const ABSENT_ARTIFACTS = ["codex-events.jsonl", "session-rollout-binding.json"];

async function exists(target) {
  try {
    await fs.access(target);
    return true;
  } catch {
    return false;
  }
}

async function pathEntryExists(target) {
  try {
    await fs.lstat(target);
    return true;
  } catch (error) {
    if (error?.code === "ENOENT") return false;
    throw error;
  }
}

function canonicalJson(value) {
  if (Array.isArray(value)) return `[${value.map(canonicalJson).join(",")}]`;
  if (value && typeof value === "object") {
    return `{${Object.keys(value).sort().map((key) =>
      `${JSON.stringify(key)}:${canonicalJson(value[key])}`).join(",")}}`;
  }
  return JSON.stringify(value);
}

async function sha256(target) {
  return crypto.createHash("sha256").update(await fs.readFile(target)).digest("hex");
}

async function loadRegularJson(target, label) {
  if (!(await exists(target))) throw new Error(`${label} 不存在`);
  const stats = await fs.lstat(target);
  if (!stats.isFile() || stats.isSymbolicLink()) throw new Error(`${label} 必须是普通文件`);
  let value;
  try {
    value = JSON.parse(await fs.readFile(target, "utf8"));
  } catch (error) {
    throw new Error(`${label} 不是有效 JSON: ${error?.message ?? String(error)}`);
  }
  if (!value || typeof value !== "object" || Array.isArray(value)) {
    throw new Error(`${label} 顶层必须是对象`);
  }
  return value;
}

function normalizedRelative(root, target) {
  const relative = path.relative(path.resolve(root), path.resolve(target));
  if (!relative || relative === "." || relative.startsWith(`..${path.sep}`) || relative === ".." || path.isAbsolute(relative)) {
    throw new Error("legacy run 必须严格位于 runs root 内");
  }
  return relative.split(path.sep).join("/");
}

function requireSafeIdentity(runDir) {
  const runId = path.basename(runDir);
  const sampleId = path.basename(path.dirname(runDir));
  if (!SAFE_ID.test(sampleId) || !SAFE_ID.test(runId)) {
    throw new Error("legacy sample_id/run_id 不安全");
  }
  return { sampleId, runId };
}

async function artifactDescriptor(runDir, name) {
  const target = path.join(runDir, name);
  if (!(await exists(target))) throw new Error(`legacy run 缺少 ${name}`);
  const stats = await fs.lstat(target);
  if (!stats.isFile() || stats.isSymbolicLink() || stats.size <= 0) {
    throw new Error(`legacy run 的 ${name} 必须是非空普通文件`);
  }
  return { relative_path: name, size_bytes: stats.size, sha256: await sha256(target) };
}

function requireExactIdentity(record, label, sampleId, runId) {
  if (record.sample_id !== sampleId || record.run_id !== runId) {
    throw new Error(`${label} 与 legacy sample/run 不一致`);
  }
}

function evidenceBinding(evidence, runDir, name, descriptor) {
  const suffix = `/${path.basename(path.dirname(runDir))}/${path.basename(runDir)}/${name}`;
  const matches = (evidence.artifacts ?? []).filter((item) => {
    const normalized = String(item?.path ?? "").replaceAll("\\", "/");
    return normalized.endsWith(suffix);
  });
  if (matches.length !== 1) throw new Error(`evidence-index.json 未唯一绑定 ${name}`);
  const item = matches[0];
  if (
    item.exists !== true
    || item.valid !== true
    || item.size_bytes !== descriptor.size_bytes
    || item.sha256 !== descriptor.sha256
  ) {
    throw new Error(`evidence-index.json 的 ${name} 绑定已漂移`);
  }
  return { size_bytes: item.size_bytes, sha256: item.sha256 };
}

async function legacyFingerprint(runsRoot, runDir) {
  const resolvedRun = path.resolve(runDir);
  const runStats = await fs.lstat(resolvedRun);
  if (!runStats.isDirectory() || runStats.isSymbolicLink()) {
    throw new Error("legacy run 必须是非链接目录");
  }
  const { sampleId, runId } = requireSafeIdentity(resolvedRun);
  const runRelativePath = normalizedRelative(runsRoot, resolvedRun);
  for (const name of ABSENT_ARTIFACTS) {
    if (await pathEntryExists(path.join(resolvedRun, name))) {
      throw new Error(`不符合 ${LEGACY_EXPORT_RETIREMENT_REASON}: ${name} 必须缺失`);
    }
  }

  const artifacts = {};
  for (const name of TRACKED_ARTIFACTS) {
    artifacts[name] = await artifactDescriptor(resolvedRun, name);
  }

  const exportRecord = await loadRegularJson(path.join(resolvedRun, "export.json"), "export.json");
  const gate = await loadRegularJson(path.join(resolvedRun, "gate.json"), "gate.json");
  const run = await loadRegularJson(path.join(resolvedRun, "run.json"), "run.json");
  const command = await loadRegularJson(path.join(resolvedRun, "codex-command.json"), "codex-command.json");
  const audit = await loadRegularJson(path.join(resolvedRun, "trajectory-audit.json"), "trajectory-audit.json");
  const formal = await loadRegularJson(
    path.join(resolvedRun, "formal-export-receipt.json"), "formal-export-receipt.json",
  );
  const evidence = await loadRegularJson(path.join(resolvedRun, "evidence-index.json"), "evidence-index.json");

  if (exportRecord.sample_id !== sampleId || Object.hasOwn(exportRecord, "run_id")) {
    throw new Error("export.json 不符合缺少 run_id 的精确 legacy 形态");
  }
  requireExactIdentity(gate, "gate.json", sampleId, runId);
  requireExactIdentity(run, "run.json", sampleId, runId);
  requireExactIdentity(audit, "trajectory-audit.json", sampleId, runId);
  requireExactIdentity(formal, "formal-export-receipt.json", sampleId, runId);
  requireExactIdentity(evidence, "evidence-index.json", sampleId, runId);
  if (
    exportRecord.delivery_status !== "accepted"
    || exportRecord.workflow_state !== "accepted"
    || exportRecord.workflow_terminal !== true
    || exportRecord.workflow_complete !== true
    || exportRecord.eligible_for_final_dataset !== true
    || exportRecord.output_bucket !== "confirmed"
    || exportRecord.decision !== "accepted"
    || gate.decision !== "accepted"
    || run.status !== "completed"
    || run.returncode !== 0
    || run.timed_out !== false
    || run.final_message_present !== true
    || !gate.checks
    || typeof gate.checks !== "object"
    || Array.isArray(gate.checks)
    || Object.keys(gate.checks).length === 0
    || Object.values(gate.checks).some((value) => value !== true)
    || formal.schema_version !== 1
    || formal.flow !== "pipeline"
    || formal.status !== "completed"
    || formal.stage !== "export"
    || formal.owner !== "script"
    || evidence.complete !== true
    || evidence.workflow_state !== "accepted"
    || evidence.workflow_terminal !== true
    || evidence.eligible_for_final_dataset !== true
    || evidence.decision !== "accepted"
  ) {
    throw new Error("legacy run 不是已完成的 accepted export");
  }

  const argv = command.argv;
  if (
    !Array.isArray(argv)
    || argv.filter((item) => item === "--ephemeral").length !== 1
    || argv.filter((item) => item === "--json").length !== 1
    || argv.filter((item) => item === "exec").length !== 1
    || argv.indexOf("exec") > argv.indexOf("--ephemeral")
    || argv.indexOf("--ephemeral") > argv.indexOf("--json")
  ) {
    throw new Error(`不符合 ${LEGACY_EXPORT_RETIREMENT_REASON}: 命令没有唯一 --ephemeral`);
  }

  const trajectoryText = await fs.readFile(path.join(resolvedRun, "trajectory.jsonl"), "utf8");
  const lines = trajectoryText.split(/\r?\n/).filter((line) => line.trim().length > 0);
  if (lines.length === 0) throw new Error("legacy trajectory 为空");
  const events = lines.map((line, index) => {
    try {
      return JSON.parse(line);
    } catch (error) {
      throw new Error(`legacy trajectory 第 ${index + 1} 行不是 JSON: ${error?.message ?? String(error)}`);
    }
  });
  const first = events[0];
  if (
    !first
    || typeof first !== "object"
    || Array.isArray(first)
    || canonicalJson(Object.keys(first).sort()) !== canonicalJson(["thread_id", "type"])
    || first.type !== "thread.started"
    || !UUID.test(String(first.thread_id ?? ""))
    || events.some((event) => event?.type === "session_meta")
  ) {
    throw new Error(`不符合 ${LEGACY_EXPORT_RETIREMENT_REASON}: trajectory 不是旧 stdout 事件流`);
  }
  if (Object.hasOwn(run, "session_id") || Object.hasOwn(exportRecord, "session_id")) {
    throw new Error(`不符合 ${LEGACY_EXPORT_RETIREMENT_REASON}: legacy 记录意外含 session_id`);
  }

  const auditBindings = audit.artifact_bindings;
  if (
    !auditBindings
    || auditBindings.run_sha256 !== artifacts["run.json"].sha256
    || auditBindings.trajectory_sha256 !== artifacts["trajectory.jsonl"].sha256
  ) {
    throw new Error("trajectory-audit.json 的 legacy run/trajectory 绑定已漂移");
  }
  const formalTrajectory = formal.formal_delivery?.trajectory;
  if (
    formal.export_sha256 !== artifacts["export.json"].sha256
    || formalTrajectory?.sha256 !== artifacts["trajectory.jsonl"].sha256
    || formalTrajectory?.size !== artifacts["trajectory.jsonl"].size_bytes
  ) {
    throw new Error("formal-export-receipt.json 的 legacy export/trajectory 绑定已漂移");
  }

  const evidenceBindings = {};
  for (const name of ["export.json", "gate.json", "run.json", "trajectory.jsonl"]) {
    evidenceBindings[name] = evidenceBinding(evidence, resolvedRun, name, artifacts[name]);
  }

  return {
    sample_id: sampleId,
    run_id: runId,
    run_relative_path: runRelativePath,
    legacy_fingerprint: {
      missing_artifacts: [...ABSENT_ARTIFACTS],
      codex_command_mode: "exec --ephemeral --json",
      trajectory_format: "codex_exec_json_stdout",
      trajectory_first_event: { type: first.type, thread_id: first.thread_id },
      session_meta_absent: true,
      export_run_id_absent: true,
    },
    artifacts,
    embedded_bindings: {
      trajectory_audit: {
        run_sha256: auditBindings.run_sha256,
        trajectory_sha256: auditBindings.trajectory_sha256,
      },
      formal_export_receipt: {
        export_sha256: formal.export_sha256,
        trajectory_sha256: formalTrajectory.sha256,
      },
      evidence_index: evidenceBindings,
    },
  };
}

export function retirementReceiptPath(stateRoot, sampleId, runId) {
  if (!SAFE_ID.test(sampleId) || !SAFE_ID.test(runId)) throw new Error("legacy sample_id/run_id 不安全");
  return path.join(path.resolve(stateRoot), "legacy-export-retirements", sampleId, runId, "receipt.json");
}

export async function retirementReceiptExists(stateRoot, sampleId, runId) {
  return pathEntryExists(retirementReceiptPath(stateRoot, sampleId, runId));
}

function validateTimestamp(value) {
  return typeof value === "string" && Number.isFinite(Date.parse(value)) && value.endsWith("Z");
}

export async function validateLegacyExportRetirement({ stateRoot, runsRoot, runDir }) {
  const { sampleId, runId } = requireSafeIdentity(path.resolve(runDir));
  const receiptPath = retirementReceiptPath(stateRoot, sampleId, runId);
  const receipt = await loadRegularJson(receiptPath, "legacy retirement receipt");
  const expected = await legacyFingerprint(runsRoot, runDir);
  const expectedKeys = [
    "schema_version", "kind", "reason", "sample_id", "run_id", "run_relative_path",
    "created_at", "legacy_fingerprint", "artifacts", "embedded_bindings",
  ].sort();
  if (canonicalJson(Object.keys(receipt).sort()) !== canonicalJson(expectedKeys)) {
    throw new Error("legacy retirement receipt 含缺失或额外字段");
  }
  if (
    receipt.schema_version !== LEGACY_EXPORT_RETIREMENT_SCHEMA_VERSION
    || receipt.kind !== "legacy-export-retirement"
    || receipt.reason !== LEGACY_EXPORT_RETIREMENT_REASON
    || !validateTimestamp(receipt.created_at)
  ) {
    throw new Error("legacy retirement receipt 的版本、类型、原因或时间无效");
  }
  const comparable = { ...receipt };
  delete comparable.created_at;
  const expectedReceipt = {
    schema_version: LEGACY_EXPORT_RETIREMENT_SCHEMA_VERSION,
    kind: "legacy-export-retirement",
    reason: LEGACY_EXPORT_RETIREMENT_REASON,
    ...expected,
  };
  if (canonicalJson(comparable) !== canonicalJson(expectedReceipt)) {
    throw new Error("legacy retirement receipt 未精确覆盖当前 legacy run 字节与嵌入哈希");
  }
  return {
    valid: true,
    receipt_path: receiptPath,
    receipt_sha256: await sha256(receiptPath),
    sample_id: sampleId,
    run_id: runId,
    reason: LEGACY_EXPORT_RETIREMENT_REASON,
    run_relative_path: expected.run_relative_path,
  };
}

export async function createLegacyExportRetirement({ stateRoot, runsRoot, runDir }) {
  const expected = await legacyFingerprint(runsRoot, runDir);
  const receiptPath = retirementReceiptPath(stateRoot, expected.sample_id, expected.run_id);
  if (await pathEntryExists(receiptPath)) {
    return validateLegacyExportRetirement({ stateRoot, runsRoot, runDir });
  }
  const receipt = {
    schema_version: LEGACY_EXPORT_RETIREMENT_SCHEMA_VERSION,
    kind: "legacy-export-retirement",
    reason: LEGACY_EXPORT_RETIREMENT_REASON,
    ...expected,
    created_at: new Date().toISOString(),
  };
  await fs.mkdir(path.dirname(receiptPath), { recursive: true });
  await fs.writeFile(receiptPath, `${JSON.stringify(receipt, null, 2)}\n`, { encoding: "utf8", flag: "wx" });
  return validateLegacyExportRetirement({ stateRoot, runsRoot, runDir });
}

function parseArgs(argv) {
  const [command, ...rest] = argv;
  if (!new Set(["create", "validate"]).has(command)) {
    throw new Error("用法: legacy_export_retirement.mjs <create|validate> --state-root PATH --runs-root PATH --run-dir PATH");
  }
  const values = {};
  for (let index = 0; index < rest.length; index += 2) {
    const key = rest[index];
    const value = rest[index + 1];
    if (!key?.startsWith("--") || !value || value.startsWith("--")) throw new Error(`参数无效: ${key ?? ""}`);
    values[key.slice(2)] = value;
  }
  for (const name of ["state-root", "runs-root", "run-dir"]) {
    if (!values[name]) throw new Error(`缺少 --${name}`);
  }
  if (Object.keys(values).some((name) => !["state-root", "runs-root", "run-dir"].includes(name))) {
    throw new Error("存在未知参数");
  }
  return {
    command,
    options: { stateRoot: values["state-root"], runsRoot: values["runs-root"], runDir: values["run-dir"] },
  };
}

async function main() {
  const { command, options } = parseArgs(process.argv.slice(2));
  const result = command === "create"
    ? await createLegacyExportRetirement(options)
    : await validateLegacyExportRetirement(options);
  process.stdout.write(`${JSON.stringify(result, null, 2)}\n`);
}

const invokedDirectly = process.argv[1]
  && pathToFileURL(path.resolve(process.argv[1])).href === import.meta.url;
if (invokedDirectly) {
  main().catch((error) => {
    process.stderr.write(`${error?.message ?? String(error)}\n`);
    process.exitCode = 2;
  });
}
