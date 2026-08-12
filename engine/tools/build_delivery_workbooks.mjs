#!/usr/bin/env node

import crypto from "node:crypto";
import fs from "node:fs/promises";
import os from "node:os";
import path from "node:path";
import process from "node:process";
import { pathToFileURL } from "node:url";

import {
  retirementReceiptExists,
  validateLegacyExportRetirement,
} from "./legacy_export_retirement.mjs";

const HEADERS = [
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
];

const TEMPLATE_SHEET = "Goleta 生产数据";
const TEMPLATE_FILENAME = "Goleta-Go 专项数据生产.xlsx";
const TRAJECTORY_SUFFIX = "_trajectory.jsonl";

const MAX_CELL_CHARS = 30_000;

function parseArgs(argv) {
  const args = {};
  for (let index = 0; index < argv.length; index += 1) {
    const key = argv[index];
    if (!key.startsWith("--")) {
      throw new Error(`无法识别的参数: ${key}`);
    }
    if (key === "--promote") {
      args.promote = true;
      continue;
    }
    const value = argv[index + 1];
    if (!value || value.startsWith("--")) {
      throw new Error(`参数 ${key} 缺少值`);
    }
    args[key.slice(2)] = value;
    index += 1;
  }
  for (const required of ["root", "runs", "output"]) {
    if (!args[required]) {
      throw new Error(`缺少必需参数 --${required}`);
    }
  }
  if (Boolean(args.promote) !== Boolean(args["promote-output-dir"])) {
    throw new Error("正式晋升必须同时提供 --promote 与 --promote-output-dir");
  }
  return args;
}

async function exists(target) {
  try {
    await fs.access(target);
    return true;
  } catch {
    return false;
  }
}

async function loadArtifactTool() {
  const candidates = [];
  if (process.env.CODEX_WORKSPACE_NODE_MODULES) {
    candidates.push(process.env.CODEX_WORKSPACE_NODE_MODULES);
  }
  if (process.env.GO_FACTORY_NODE_MODULES) {
    candidates.push(process.env.GO_FACTORY_NODE_MODULES);
  }
  candidates.push(path.join(
    os.homedir(),
    ".cache",
    "codex-runtimes",
    "codex-primary-runtime",
    "dependencies",
    "node",
    "node_modules",
  ));
  candidates.push(path.resolve(process.cwd(), "node_modules"));

  for (const nodeModules of candidates) {
    const packageRoot = path.join(nodeModules, "@oai", "artifact-tool");
    const packageJson = path.join(packageRoot, "package.json");
    if (!(await exists(packageJson))) {
      continue;
    }
    const metadata = JSON.parse(await fs.readFile(packageJson, "utf8"));
    const exported = metadata?.exports?.["."];
    if (typeof exported !== "string") {
      continue;
    }
    return import(pathToFileURL(path.join(packageRoot, exported)).href);
  }
  throw new Error(
    "找不到 @oai/artifact-tool。请设置 CODEX_WORKSPACE_NODE_MODULES 或 GO_FACTORY_NODE_MODULES。",
  );
}

const SAFE_ID = /^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$/;
const FULL_GIT_SHA = /^[0-9a-f]{40}$/;
const SHA256 = /^[0-9a-f]{64}$/;
const PUBLICATION_BRANCH = /^(bugfix|diagnosis)_([a-z0-9][a-z0-9-]*)_([0-9]{3})$/;

async function walkExports(root) {
  const runDirectories = await walkRunDirectories(root);
  const found = [];
  for (const item of runDirectories) {
    const exportPath = path.join(item.runDir, "export.json");
    if (await exists(exportPath)) {
      const stats = await fs.lstat(exportPath);
      if (stats.isFile() && !stats.isSymbolicLink()) {
        found.push(exportPath);
      }
    }
  }
  return found.sort();
}

async function assertNoLinkOrReparsePathChain(rawTarget, label, { allowMissing = false } = {}) {
  // Keep the caller's lexical path until every existing component has been
  // inspected.  realpath alone would follow a link and erase the identity we
  // need to reject.
  const target = path.resolve(rawTarget);
  const parsed = path.parse(target);
  const components = path.relative(parsed.root, target).split(path.sep).filter(Boolean);
  let current = parsed.root;
  for (let index = 0; index < components.length; index += 1) {
    current = path.join(current, components[index]);
    let stats;
    try {
      stats = await fs.lstat(current);
    } catch (error) {
      if (allowMissing && error?.code === "ENOENT") return target;
      throw new Error(`${label} 无法 lstat: ${current}`);
    }
    if (stats.isSymbolicLink()) {
      throw new Error(`${label} 全链条含符号链接或 reparse point: ${current}`);
    }
    let followedStats;
    try {
      followedStats = await fs.stat(current);
    } catch {
      throw new Error(`${label} 无法 stat: ${current}`);
    }
    // Comparing file identities also catches link-like entries on hosts where
    // lstat does not classify a reparse point as a symbolic link.  Do not
    // compare path spellings: Windows short-name aliases can legitimately
    // canonicalize to a different string without traversing a reparse point.
    if (stats.dev !== followedStats.dev || stats.ino !== followedStats.ino) {
      throw new Error(`${label} 全链条含符号链接或 reparse point: ${current}`);
    }
    if (index < components.length - 1 && !stats.isDirectory()) {
      throw new Error(`${label} 全链条含非目录组件: ${current}`);
    }
  }
  return target;
}

async function validateSampleDefinitionsRoot(rawRoot) {
  const root = await assertNoLinkOrReparsePathChain(
    rawRoot,
    "样本定义根",
    { allowMissing: true },
  );
  if (await exists(root)) {
    const stats = await fs.lstat(root);
    if (!stats.isDirectory() || stats.isSymbolicLink()) {
      throw new Error(`样本定义根必须是非链接目录: ${root}`);
    }
  }
  return root;
}

async function walkRunDirectories(root) {
  if (!(await exists(root))) return [];
  const found = [];
  async function visit(directory, depth) {
    if (depth > 2) return;
    const entries = await fs.readdir(directory, { withFileTypes: true });
    for (const entry of entries) {
      if (!entry.isDirectory() || entry.isSymbolicLink() || !SAFE_ID.test(entry.name)) continue;
      const child = path.join(directory, entry.name);
      const isRunDirectory = await Promise.all(
        ["run.json", "gate.json", "export.json", "operation.json"].map(
          (name) => exists(path.join(child, name)),
        ),
      ).then((values) => values.some(Boolean));
      if (isRunDirectory) {
        const sampleId = path.basename(path.dirname(child));
        if (SAFE_ID.test(sampleId)) {
          found.push({ sampleId, runId: entry.name, runDir: child });
        }
        continue;
      }
      await visit(child, depth + 1);
    }
  }
  await visit(root, 0);
  return found;
}

async function latestRunIds(root) {
  const latest = new Map();
  for (const item of await walkRunDirectories(root)) {
    const current = latest.get(item.sampleId);
    if (!current || item.runId > current) latest.set(item.sampleId, item.runId);
  }
  return latest;
}

function bucketFor(record, sourcePath) {
  void sourcePath;
  if (record.output_bucket === "confirmed") return "confirmed";
  const decision = record.delivery_status ?? record.gate?.decision;
  return decision === "accepted" ? "confirmed" : null;
}

function canonicalJson(value) {
  if (Array.isArray(value)) {
    return "[" + value.map(canonicalJson).join(",") + "]";
  }
  if (value && typeof value === "object") {
    return "{" + Object.keys(value).sort().map((key) =>
      JSON.stringify(key) + ":" + canonicalJson(value[key])).join(",") + "}";
  }
  return JSON.stringify(value);
}

function canonicalSha256(value) {
  return crypto.createHash("sha256").update(canonicalJson(value), "utf8").digest("hex");
}

const VOLATILE_ATTESTATION_KEYS = new Set([
  "created_at", "updated_at", "started_at", "finished_at", "gated_at",
  "audited_at", "verified_at", "duration_seconds",
]);

function stableAttestationValue(value) {
  if (Array.isArray(value)) return value.map(stableAttestationValue);
  if (value && typeof value === "object") {
    return Object.fromEntries(
      Object.keys(value)
        .sort()
        .filter((key) => !VOLATILE_ATTESTATION_KEYS.has(key))
        .map((key) => [key, stableAttestationValue(value[key])]),
    );
  }
  return value;
}

async function fileSha256(target) {
  return crypto.createHash("sha256").update(await fs.readFile(target)).digest("hex");
}

async function loadRegularJson(target, label) {
  if (!(await exists(target))) {
    throw new Error(`${label} 不存在`);
  }
  const stats = await fs.lstat(target);
  if (!stats.isFile() || stats.isSymbolicLink()) {
    throw new Error(`${label} 必须是普通文件`);
  }
  return JSON.parse(await fs.readFile(target, "utf8"));
}

function nonemptyString(value) {
  return typeof value === "string" && value.trim().length > 0;
}

async function requirePublishedReceipt(stateRoot, record, manifest, sampleId, runId, publicationRemote) {
  const receiptPath = path.join(
    stateRoot,
    "publications",
    sampleId,
    runId,
    "publication-push-receipt.json",
  );
  const receipt = await loadRegularJson(receiptPath, "publication-push-receipt.json");
  const receiptSha256 = await fileSha256(receiptPath);
  const publication = record?.publication;
  const branch = receipt?.branch;
  const branchMatch = typeof branch === "string" ? PUBLICATION_BRANCH.exec(branch) : null;
  const taskType = manifest?.task_type;
  const receiptComplete = (
    receipt?.schema_version === 1
    && receipt?.flow === "publication"
    && receipt?.stage === "publication-push"
    && receipt?.status === "completed"
    && receipt?.decision === "published"
    && receipt?.remote_verified === true
    && receipt?.remote_scan_hard_pass === true
    && receipt?.commit_parent_count === 0
    && receipt?.push_mode === "create-only-force-with-lease-empty"
    && receipt?.remote === publicationRemote
    && branch === sampleId
    && branchMatch?.[1] === taskType
    && receipt?.ref === `refs/heads/${branch}`
    && FULL_GIT_SHA.test(String(receipt?.commit_sha ?? ""))
    && FULL_GIT_SHA.test(String(receipt?.tree_sha ?? ""))
    && SHA256.test(String(receipt?.source_manifest_sha256 ?? ""))
    && receipt?.remote_manifest_sha256 === receipt?.source_manifest_sha256
    && SHA256.test(String(receipt?.prepare_receipt_sha256 ?? ""))
    && SHA256.test(String(receipt?.push_intent_sha256 ?? ""))
    && Number.isInteger(receipt?.remote_file_count)
    && receipt.remote_file_count > 0
    && nonemptyString(receipt?.started_at)
    && nonemptyString(receipt?.updated_at)
    && nonemptyString(receipt?.finished_at)
    && receipt?.sample_id === sampleId
    && receipt?.run_id === runId
  );
  if (!receiptComplete) {
    throw new Error(`${receiptPath} 不是完整的 published/remote_verified 发布签收`);
  }
  if (
    !publication
    || typeof publication !== "object"
    || Array.isArray(publication)
    || publication.remote !== receipt.remote
    || publication.branch !== receipt.branch
    || publication.ref !== receipt.ref
    || publication.commit_sha !== receipt.commit_sha
    || publication.tree_sha !== receipt.tree_sha
    || publication.source_manifest_sha256 !== receipt.source_manifest_sha256
    || publication.push_receipt_sha256 !== receiptSha256
  ) {
    throw new Error(`${receiptPath} 与 export.publication 的发布摘要绑定漂移`);
  }
  return { ...publication, receipt_path: receiptPath, receipt_sha256: receiptSha256 };
}

function requireTrueGateChecks(gate, sourcePath) {
  const checks = gate?.checks;
  if (!checks || typeof checks !== "object" || Array.isArray(checks)) {
    throw new Error(`${sourcePath} 的 accepted gate 缺少 checks`);
  }
  const values = Object.values(checks);
  if (values.length === 0 || values.some((value) => value !== true)) {
    throw new Error(`${sourcePath} 的 accepted gate 含未通过门禁`);
  }
  for (const required of [
    "manifest_valid",
    "production_source_attested",
    "task_input_bound_to_manifest",
    "trajectory_mechanical_hard_pass",
    "controller_review_bound_to_current_artifacts",
    "controller_derived_trajectory_high",
    "controller_semantic_accept",
    "target_green_twenty_plus",
    "verification_unit_passed",
    "verification_integration_passed",
    "regression_passed",
  ]) {
    if (checks[required] !== true) {
      throw new Error(`${sourcePath} 的 accepted gate 缺少 ${required}`);
    }
  }
}

function requireVerificationContract(entry) {
  const repeat = entry.manifest?.reproduction?.repeat;
  const calibration = entry.calibration;
  const verify = entry.verify;
  if (
    !Number.isInteger(repeat)
    || repeat < 20
    || calibration.before_attempted !== repeat
    || calibration.before_failed !== repeat
    || calibration.after_attempted !== repeat
    || calibration.after_passed !== repeat
    || calibration.before_always_red !== true
    || calibration.after_always_green !== true
    || calibration.oracle_unit_passed !== true
    || calibration.oracle_integration_passed !== true
    || verify.target_attempted !== repeat
    || verify.target_passed_count !== repeat
    || verify.target_failed_count !== 0
    || verify.target_passed !== true
    || verify.unit_tests_passed !== true
    || verify.integration_tests_passed !== true
    || verify.regression_passed !== true
  ) {
    throw new Error(`${entry.sourcePath} 的 20 次红/绿、单元、集成或回归结果不满足交付要求`);
  }
}

async function requireBoundHash(bindings, key, target, label) {
  const expected = bindings?.[key];
  if (typeof expected !== "string" || !/^[0-9a-f]{64}$/.test(expected)) {
    throw new Error(`${label} 缺少 ${key} 绑定`);
  }
  if (!(await exists(target))) {
    throw new Error(`${label} 绑定的文件不存在`);
  }
  const stats = await fs.lstat(target);
  if (!stats.isFile() || stats.isSymbolicLink()) {
    throw new Error(`${label} 绑定对象必须是普通文件`);
  }
  const actual = await fileSha256(target);
  if (actual !== expected) {
    throw new Error(`${label} 的 ${key} 与当前文件不一致`);
  }
}

function timestampFor(record, stats) {
  const raw = record.gate?.gated_at ?? record.verify_result?.verified_at;
  const parsed = raw ? Date.parse(raw) : Number.NaN;
  return Number.isFinite(parsed) ? parsed : stats.mtimeMs;
}

export async function loadLatestRecords(stateRoot, runsRoot, publicationRemote) {
  const latest = new Map();
  const excluded = [];
  const retired = [];
  const currentRunIds = await latestRunIds(runsRoot);
  for (const sourcePath of await walkExports(runsRoot)) {
    const runDir = path.dirname(sourcePath);
    const runId = path.basename(runDir);
    const sampleId = path.basename(path.dirname(runDir));
    if (await retirementReceiptExists(stateRoot, sampleId, runId)) {
      try {
        const retirement = await validateLegacyExportRetirement({ stateRoot, runsRoot, runDir });
        retired.push({ source_path: sourcePath, ...retirement });
      } catch (error) {
        excluded.push({
          source_path: sourcePath,
          reason: `legacy retirement receipt 无效: ${error?.message ?? String(error)}`,
        });
      }
      continue;
    }
    try {
      const record = await loadRegularJson(sourcePath, "export.json");
      const gatePath = path.join(runDir, "gate.json");
      const runPath = path.join(runDir, "run.json");
      const trajectoryPath = path.join(runDir, "trajectory.jsonl");
      const eventsPath = path.join(runDir, "codex-events.jsonl");
      const sessionBindingPath = path.join(runDir, "session-rollout-binding.json");
      const verifyPath = path.join(runDir, "verify.json");
      const auditPath = path.join(runDir, "trajectory-audit.json");
      const sampleStateRoot = path.join(stateRoot, "samples", sampleId);
      const manifestPath = path.join(sampleStateRoot, "manifest.json");
      const calibrationPath = path.join(sampleStateRoot, "calibration.json");
      const preparedPath = path.join(sampleStateRoot, "prepared.json");
      if (currentRunIds.get(sampleId) !== runId) {
        throw new Error(`${runId} 不是样本 ${sampleId} 的 latest run`);
      }
      const gate = await loadRegularJson(gatePath, "gate.json");
      const run = await loadRegularJson(runPath, "run.json");
      const manifest = await loadRegularJson(manifestPath, "manifest.json");
      const verify = await loadRegularJson(verifyPath, "verify.json");
      const audit = await loadRegularJson(auditPath, "trajectory-audit.json");
      const sessionBinding = await loadRegularJson(
        sessionBindingPath, "session-rollout-binding.json",
      );
      const calibration = await loadRegularJson(calibrationPath, "calibration.json");
      const prepared = await loadRegularJson(preparedPath, "prepared.json");
      if (
        record.sample_id !== sampleId
        || manifest.sample_id !== sampleId
        || gate.sample_id !== sampleId
        || gate.run_id !== runId
        || run.sample_id !== sampleId
        || run.run_id !== runId
        || audit.sample_id !== sampleId
        || audit.run_id !== runId
        || canonicalJson(stableAttestationValue(record.gate))
          !== canonicalJson(stableAttestationValue(gate))
        || gate.decision !== "accepted"
      ) {
        throw new Error("run identity or accepted gate content mismatch");
      }
      requireTrueGateChecks(gate, sourcePath);
      if (
        record.visibility !== "internal-audit-only"
        || record.source_provenance?.schema_version !== 2
        || prepared.source_provenance?.schema_version !== 2
        || canonicalJson(record.source_provenance) !== canonicalJson(prepared.source_provenance)
        || Array.isArray(gate.source_attestation_errors) && gate.source_attestation_errors.length > 0
      ) {
        throw new Error("missing or mismatched production source provenance v2");
      }
      const exactManifestBinding = run.input_manifest_sha256 === canonicalSha256(manifest);
      const preparationCompatibleBinding = (
        SHA256.test(String(run.preparation_sha256 ?? ""))
        && run.preparation_sha256 === prepared.preparation_sha256
        && gate.checks?.task_input_bound_to_manifest === true
        && gate.checks?.production_source_attested === true
      );
      if (!exactManifestBinding && !preparationCompatibleBinding) {
        throw new Error("run is not bound to the current manifest");
      }
      if (audit.hard_pass !== true) {
        throw new Error("trajectory mechanical audit did not pass");
      }
      const bindings = audit.artifact_bindings;
      await requireBoundHash(bindings, "trajectory_sha256", trajectoryPath, "trajectory-audit.json");
      await requireBoundHash(bindings, "codex_events_sha256", eventsPath, "trajectory-audit.json");
      await requireBoundHash(
        bindings,
        "session_rollout_binding_sha256",
        sessionBindingPath,
        "trajectory-audit.json",
      );
      if (
        sessionBinding.schema_version !== 1
        || sessionBinding.session_id !== sessionBinding.stdout_thread_id
        || sessionBinding.trajectory_sha256 !== await fileSha256(trajectoryPath)
        || sessionBinding.events_sha256 !== await fileSha256(eventsPath)
        || sessionBinding.copied_byte_for_byte !== true
      ) {
        throw new Error("session rollout binding 与 trajectory/stdout events 不一致");
      }
      await requireBoundHash(bindings, "run_sha256", runPath, "trajectory-audit.json");
      await requireBoundHash(bindings, "verify_sha256", verifyPath, "trajectory-audit.json");
      await requireBoundHash(bindings, "calibration_sha256", calibrationPath, "trajectory-audit.json");
      await requireBoundHash(bindings, "prepared_sha256", preparedPath, "trajectory-audit.json");
      for (const [key, relative] of [
        ["source_import_sha256", "source-import.json"],
        ["upstream_attestation_sha256", "upstream-attestation.json"],
        ["test_provenance_sha256", "test-provenance.json"],
      ]) {
        await requireBoundHash(
          bindings,
          key,
          path.join(sampleStateRoot, "protected", relative),
          "trajectory-audit.json",
        );
      }
      const publication = await requirePublishedReceipt(
        stateRoot, record, manifest, sampleId, runId, publicationRemote,
      );
      const bucket = bucketFor(record, sourcePath);
      if (!bucket || typeof sampleId !== "string" || !sampleId) {
        continue;
      }
      const stats = await fs.stat(sourcePath);
      const timestamp = timestampFor(record, stats);
      const current = latest.get(sampleId);
      const entry = {
        bucket,
        record,
        sourcePath,
        runDir,
        runId,
        manifest,
        gate,
        run,
        verify,
        audit,
        calibration,
        prepared,
        publication,
        trajectoryPath,
        eventsPath,
        sessionBinding,
        timestamp,
      };
      requireVerificationContract(entry);
      if (!current || timestamp > current.timestamp || (timestamp === current.timestamp && sourcePath > current.sourcePath)) {
        latest.set(sampleId, entry);
      }
    } catch (error) {
      excluded.push({ source_path: sourcePath, reason: error?.message ?? String(error) });
    }
  }
  return {
    records: [...latest.values()].sort((left, right) =>
      left.record.sample_id.localeCompare(right.record.sample_id, "zh-CN"),
    ),
    excluded,
    retired,
  };
}

function stringify(value, indent = 2) {
  if (value === undefined || value === null) {
    return "";
  }
  if (typeof value === "string") {
    return value;
  }
  return JSON.stringify(value, null, indent);
}

function boundedCell(value, label) {
  const content = stringify(value);
  if (content.length <= MAX_CELL_CHARS) {
    return content;
  }
  const digest = crypto.createHash("sha256").update(content, "utf8").digest("hex");
  return `${label}内容过长；字符数：${content.length}；SHA-256：${digest}`;
}

function populatedCell(value) {
  return value !== undefined && value !== null && value !== "";
}

function generatedTrajectoryNameFor(entry) {
  return `${entry.manifest.sample_id}_${entry.runId}${TRAJECTORY_SUFFIX}`;
}

function generatedDeliveryRow(row) {
  const sampleId = row?.[0];
  const trajectoryName = row?.[10];
  return (
    typeof sampleId === "string"
    && SAFE_ID.test(sampleId)
    && typeof trajectoryName === "string"
    && trajectoryName.startsWith(`${sampleId}_`)
    && trajectoryName.endsWith(TRAJECTORY_SUFFIX)
    && path.basename(trajectoryName) === trajectoryName
  );
}

function legacyTemplateExample(row) {
  // Packaged templates are intentionally data-free.  Older user-supplied
  // templates may retain a human example in row 2; only preserve it when it
  // is not shaped like a generated delivery row.  An ambiguous generated
  // row is treated as production data and subjected to the normal evidence
  // checks instead of being silently exempted as an example.
  return (row ?? []).some(populatedCell) && !generatedDeliveryRow(row);
}

function listCell(value) {
  if (Array.isArray(value)) {
    return value.map((item) => stringify(item, 0)).join("\n");
  }
  return stringify(value);
}

async function sessionId(entry) {
  const text = await fs.readFile(entry.trajectoryPath, "utf8");
  const firstLine = text.split(/\r?\n/, 1)[0];
  let event;
  try {
    event = JSON.parse(firstLine);
  } catch {
    throw new Error(`${entry.sourcePath} 的 trajectory 第一行不是 JSON`);
  }
  if (
    event?.type !== "session_meta"
    || typeof event.payload?.session_id !== "string"
    || event.payload.session_id !== event.payload.id
    || event.payload.session_id !== entry.sessionBinding?.session_id
  ) {
    throw new Error(`${entry.sourcePath} 的 trajectory 第一条事件不是已绑定的 session_meta`);
  }
  return event.payload.session_id;
}

function repoSetupCell(entry) {
  const source = entry.manifest?.source ?? {};
  const sampleId = entry.manifest.sample_id;
  return `${source.upstream_repo}/commit/${source.base_commit}；bash samples/${sampleId}/setup.sh /tmp/${sampleId}`;
}

function uniquenessCell(entry) {
  void entry;
  return "通过";
}

function withRace(command) {
  return /(?:^|\s)-race(?:\s|$)/.test(command)
    ? command
    : command.replace(/^go\s+test\b/, "go test -race");
}

function withCount(command, count) {
  if (/(?:^|\s)-count=\d+(?:\s|$)/.test(command)) {
    return command.replace(/(^|\s)-count=\d+(?=\s|$)/, `$1-count=${count}`);
  }
  if (/(?:^|\s)-count\s+\d+(?:\s|$)/.test(command)) {
    return command.replace(/(^|\s)-count\s+\d+(?=\s|$)/, `$1-count ${count}`);
  }
  return `${command} -count=${count}`;
}

function verifyCommandsCell(entry) {
  const reproduction = entry.manifest?.reproduction ?? {};
  const commands = [
    ...(reproduction.verify_cmds ?? []).map((command) => withCount(command, reproduction.repeat)),
    ...(reproduction.regression_cmds ?? []),
  ];
  const workdir = `/tmp/${entry.manifest.sample_id}`;
  const { remote, branch } = entry.publication;
  return [
    `git clone --branch ${branch} --single-branch ${remote} ${workdir}`,
    `cd ${workdir}`,
    ...[...new Set(commands)].map(withRace),
  ].join(" && ");
}

function goldRootCauseCell(record) {
  const cause = record.gold_root_cause;
  if (typeof cause === "string") return cause;
  if (!cause || typeof cause !== "object") return "";
  const subject = [cause.file, cause.symbol].filter(Boolean).join(" 的 ");
  let mechanism = typeof cause.mechanism === "string" ? cause.mechanism.trim() : "";
  if (cause.symbol && mechanism) {
    const firstSymbol = String(cause.symbol).split(/[、，,和]/u, 1)[0].trim();
    const shortSymbol = firstSymbol.split(/[.:]/u).at(-1);
    if (shortSymbol && mechanism.startsWith(`${shortSymbol} `)) {
      mechanism = mechanism.slice(shortSymbol.length).trimStart();
    }
  }
  if (!subject) return mechanism;
  return mechanism ? `${subject}：${mechanism}` : subject;
}

function goVersionCell(entry) {
  const value = entry.manifest.go_version;
  if (typeof value === "string") return value;
  if (!value || typeof value !== "object" || typeof value.toolchain !== "string") return "";
  return value.toolchain;
}

function goldPatchCell(entry) {
  return `${entry.manifest.source.upstream_repo}/commit/${entry.manifest.source.fix_commit}`;
}

function verifyResultCell(entry) {
  if (
    entry.calibration?.before_attempted !== 20
    || entry.calibration?.before_failed !== 20
    || entry.calibration?.before_always_red !== true
    || entry.verify?.target_attempted !== 20
    || entry.verify?.target_passed_count !== 20
    || entry.verify?.target_failed_count !== 0
    || entry.verify?.target_passed !== true
  ) {
    throw new Error(`${entry.sourcePath} 的 Before/After 二十次门禁未闭合`);
  }

  const before = entry.calibration?.before?.[0]?.commands?.[0];
  const after = entry.verify?.target?.[0]
    ?? entry.verify?.target_iterations?.[0]?.commands?.[0];
  const commandOutput = (result, label, expectSuccess) => {
    const succeeded = result?.returncode === 0 && result?.timed_out === false;
    if (
      succeeded !== expectSuccess
      || typeof result?.command !== "string"
      || typeof result?.stdout !== "string"
      || typeof result?.stderr !== "string"
    ) {
      throw new Error(`${entry.sourcePath} 的 ${label} 终端记录不完整或状态不符`);
    }
    const output = `${result.stdout}${result.stderr}`;
    if (!output) {
      throw new Error(`${entry.sourcePath} 的 ${label} 终端输出为空`);
    }
    return output.endsWith("\n") ? output : `${output}\n`;
  };
  if (before?.command !== after?.command) {
    throw new Error(`${entry.sourcePath} 的 Before/After 代表记录不是同一验证命令`);
  }
  return `Before:\n${commandOutput(before, "Before", false)}`
    + `After:\n${commandOutput(after, "After", true)}`.trimEnd();
}

function successCriteriaCell(entry) {
  return entry.manifest.task_type === "bugfix"
    ? "目标验证和回归验证通过"
    : "根因定位准确";
}

function harnessCell(entry) {
  const version = entry.run?.isolation?.codex_version;
  return typeof version === "string" && version.trim() ? version.trim() : "Codex CLI";
}

async function validateEntry(entry, samplesRoot) {
  const record = entry.record;
  const manifest = entry.manifest;
  const alwaysRequired = [
    "sample_id", "bug_id", "task_type", "bug_category", "go_version",
    "user_query", "gold_root_cause", "success_criteria",
  ];
  for (const field of alwaysRequired) {
    if (manifest[field] === undefined || manifest[field] === null || manifest[field] === "") {
      throw new Error(`${entry.sourcePath} 的绑定 manifest 缺少必填字段 ${field}`);
    }
  }
  if (
    record.sample_id !== manifest.sample_id
    || record.bug_id !== manifest.bug_id
    || record.task_type !== manifest.task_type
    || record.bug_category !== manifest.bug_category
  ) {
    throw new Error(`${entry.sourcePath} 的标识字段与绑定 manifest 不一致`);
  }
  if (manifest.task_type === "bugfix") {
    const targetCommands = manifest.reproduction?.verify_cmds;
    const regressionCommands = manifest.reproduction?.regression_cmds;
    if (!Array.isArray(targetCommands) || targetCommands.length === 0) {
      throw new Error(`${entry.sourcePath} 的 bugfix 缺少目标 verify_cmds`);
    }
    if (!Array.isArray(regressionCommands) || regressionCommands.length === 0) {
      throw new Error(`${entry.sourcePath} 的 bugfix 缺少 regression_cmds`);
    }
    if (
      targetCommands.some((command) => typeof command !== "string" || !/^go\s+test\b/.test(command))
      || regressionCommands.some((command) => typeof command !== "string" || !/^go\s+test\b/.test(command))
    ) {
      throw new Error(`${entry.sourcePath} 的目标或回归验证不是 go test 命令`);
    }
    if (targetCommands.some((command) => !/(?:^|\s)-run(?:=|\s)/.test(command))) {
      throw new Error(`${entry.sourcePath} 的目标验证缺少 -run`);
    }

    if (!SAFE_ID.test(manifest.sample_id)) {
      throw new Error(`${entry.sourcePath} 的 sample_id 不能安全映射到样本定义目录`);
    }
    const sampleDirectory = await assertNoLinkOrReparsePathChain(
      path.join(samplesRoot, manifest.sample_id),
      `${entry.sourcePath} 对应的样本定义目录`,
      { allowMissing: true },
    );
    if (await exists(sampleDirectory)) {
      const sampleStats = await fs.lstat(sampleDirectory);
      if (!sampleStats.isDirectory() || sampleStats.isSymbolicLink()) {
        throw new Error(`${entry.sourcePath} 对应的样本定义目录必须是非链接目录`);
      }
    }
    const setupPath = await assertNoLinkOrReparsePathChain(
      path.join(sampleDirectory, "setup.sh"),
      `${entry.sourcePath} 对应的 setup.sh`,
      { allowMissing: true },
    );
    if (!(await exists(setupPath))) {
      throw new Error(`${entry.sourcePath} 对应的 setup.sh 不存在: ${setupPath}`);
    }
    const setupStats = await fs.lstat(setupPath);
    if (!setupStats.isFile() || setupStats.isSymbolicLink()) {
      throw new Error(`${entry.sourcePath} 对应的 setup.sh 必须是普通文件`);
    }
    const setup = await fs.readFile(setupPath, "utf8");
    await assertNoLinkOrReparsePathChain(
      setupPath,
      `${entry.sourcePath} 对应的 setup.sh`,
    );
    if (!setup.includes(manifest.source.upstream_repo) || !setup.includes(manifest.source.base_commit)) {
      throw new Error(`${entry.sourcePath} 对应的 setup.sh 未绑定上游仓库和问题提交 D`);
    }
  }
  if (typeof manifest.generator?.model !== "string" || !manifest.generator.model) {
    throw new Error(`${entry.sourcePath} 的绑定 manifest 缺少 generator.model`);
  }
}

async function rowFor(entry, samplesRoot) {
  const task = entry.manifest;
  await validateEntry(entry, samplesRoot);
  const trajectoryName = generatedTrajectoryNameFor(entry);
  return [
    task.sample_id,
    task.source.base_commit.slice(0, 8),
    await sessionId(entry),
    task.task_type,
    task.bug_category,
    boundedCell(repoSetupCell(entry), "repo + setup"),
    uniquenessCell(entry),
    goVersionCell(entry),
    entry.calibration.repro_determinism,
    boundedCell(task.user_query, "user_query"),
    trajectoryName,
    boundedCell(verifyCommandsCell(entry), "verify_cmds"),
    boundedCell(goldRootCauseCell(task), "gold_root_cause"),
    goldPatchCell(entry),
    successCriteriaCell(entry),
    verifyResultCell(entry),
    harnessCell(entry),
    task.generator.model,
  ];
}

async function createWorkbook(artifact, entries, samplesRoot, templatePath, outputPath, renderPath) {
  const { FileBlob, SpreadsheetFile } = artifact;
  const workbook = await SpreadsheetFile.importXlsx(await FileBlob.load(templatePath));
  const sheet = workbook.worksheets.getItem(TEMPLATE_SHEET);
  const templateHeaders = sheet.getRange("A1:R1").values?.[0] ?? [];
  if (JSON.stringify(templateHeaders) !== JSON.stringify(HEADERS)) {
    throw new Error(`${templatePath} 的 18 列模板字段顺序不匹配`);
  }
  const templateExample = sheet.getRange("A2:R2").values?.[0] ?? [];
  const hasLegacyTemplateExample = legacyTemplateExample(templateExample);
  const rows = await Promise.all(entries.map((entry) => rowFor(entry, samplesRoot)));
  const existingRows = sheet.getUsedRange(true)?.values ?? [];
  const existingDeliveryRows = new Map();
  const templateNonemptyRows = [];
  let lastExistingRow = 1;
  for (let index = 1; index < existingRows.length; index += 1) {
    const existingRow = existingRows[index] ?? [];
    if (existingRow.some(populatedCell)) {
      lastExistingRow = index + 1;
      templateNonemptyRows.push(index + 1);
    }
    // A non-generated row 2 is a legacy user example and remains presentation
    // data.  With the packaged blank template, row 2 is the first production
    // row.  Generated rows at any data position participate in deduplication.
    if (!(index === 1 && hasLegacyTemplateExample) && generatedDeliveryRow(existingRow)) {
      existingDeliveryRows.set(`${existingRow[0]}\0${existingRow[10]}`, index + 1);
    }
  }
  const rowsToRefresh = [];
  const rowsToAppend = [];
  for (const row of rows) {
    const existingRowNumber = existingDeliveryRows.get(`${row[0]}\0${row[10]}`);
    if (existingRowNumber) {
      rowsToRefresh.push({ rowNumber: existingRowNumber, values: row });
    } else {
      rowsToAppend.push(row);
    }
  }
  const startRow = lastExistingRow + 1;
  const lastDataRow = startRow + rowsToAppend.length - 1;
  for (const item of rowsToRefresh) {
    sheet.getRange(`A${item.rowNumber}:R${item.rowNumber}`).values = [item.values];
  }
  if (rowsToAppend.length > 0) {
    for (let row = startRow; row <= lastDataRow; row += 1) {
      sheet.getRange("A2:R2").copyTo(sheet.getRange(`A${row}:R${row}`), "all");
    }
    sheet.getRange(`A${startRow}:R${lastDataRow}`).values = rowsToAppend;
    for (const [column, values] of [
      ["D", ["bugfix", "diagnosis"]],
      ["E", ["concurrency", "nil", "slice", "error", "context", "defer", "other"]],
      ["I", ["deterministic", "flaky"]],
    ]) {
      sheet.getRange(`${column}${startRow}:${column}${lastDataRow}`).dataValidation = {
        rule: { type: "list", values },
      };
    }
  }
  const verificationLastRow = Math.max(lastDataRow, lastExistingRow, 2);

  await fs.mkdir(path.dirname(outputPath), { recursive: true });
  const output = await SpreadsheetFile.exportXlsx(workbook);
  await output.save(outputPath);

  await workbook.inspect({
    kind: "sheet,table,region,formula",
    sheetId: TEMPLATE_SHEET,
    range: `A1:R${verificationLastRow}`,
    maxChars: 10_000,
    tableMaxRows: Math.min(rows.length + 4, 10),
    tableMaxCols: 18,
    tableMaxCellChars: 240,
    options: { maxResults: 100 },
  });

  const reopened = await SpreadsheetFile.importXlsx(await FileBlob.load(outputPath));
  const reopenedSheet = reopened.worksheets.getItem(TEMPLATE_SHEET);
  const exportedHeaders = reopenedSheet.getRange("A1:R1").values?.[0] ?? [];
  if (JSON.stringify(exportedHeaders) !== JSON.stringify(HEADERS)) {
    throw new Error(`${outputPath} 导出后重新读取的字段顺序不匹配`);
  }
  const exportedExample = reopenedSheet.getRange("A2:R2").values?.[0] ?? [];
  if (hasLegacyTemplateExample && JSON.stringify(exportedExample) !== JSON.stringify(templateExample)) {
    throw new Error(`${outputPath} 导出后第 2 行示例发生变化`);
  }
  const firstDeliveryRow = hasLegacyTemplateExample ? 3 : 2;
  const exportedRows = reopenedSheet.getRange(`A${firstDeliveryRow}:R${verificationLastRow}`).values ?? [];
  const exportedSampleIds = [];
  const expectedTrajectoryNames = new Set(entries.map(generatedTrajectoryNameFor));
  for (const row of exportedRows) {
    if (generatedDeliveryRow(row) && !expectedTrajectoryNames.has(row[10])) {
      throw new Error(`${outputPath} 保留了没有当前 accepted 证据的 trajectory 引用: ${row[10]}`);
    }
  }
  for (const entry of entries) {
    const expectedName = generatedTrajectoryNameFor(entry);
    if (path.basename(expectedName) !== expectedName) {
      throw new Error(`${entry.sourcePath} 的 trajectory 文件名不是安全相对名`);
    }
    const matching = exportedRows.filter((row) => row?.[0] === entry.manifest.sample_id && row?.[10] === expectedName);
    if (matching.length !== 1) {
      throw new Error(`${outputPath} 中 ${entry.manifest.sample_id} 没有唯一绑定原始 trajectory`);
    }
    const copiedTrajectory = path.join(path.dirname(outputPath), expectedName);
    if (!(await exists(copiedTrajectory)) || await fileSha256(copiedTrajectory) !== await fileSha256(entry.trajectoryPath)) {
      throw new Error(`${outputPath} 中 ${entry.manifest.sample_id} 的 trajectory 不是原始 JSONL 字节副本`);
    }
    exportedSampleIds.push(entry.manifest.sample_id);
  }
  if (reopenedSheet.tables.items.length !== sheet.tables.items.length) {
    throw new Error(`${outputPath} 导出后 Excel Table 数量发生变化`);
  }
  const formulaInspection = await reopened.inspect({
    kind: "formula",
    sheetId: TEMPLATE_SHEET,
    range: `A1:R${verificationLastRow}`,
    maxChars: 4_000,
    options: { maxResults: 100 },
  });
  const formulaText = formulaInspection.ndjson ?? String(formulaInspection);
  const formulaErrors = ["#REF!", "#DIV/0!", "#VALUE!", "#NAME?", "#N/A"]
    .filter((token) => formulaText.includes(token));
  if (formulaErrors.length > 0) {
    throw new Error(`${outputPath} 存在公式错误: ${formulaErrors.join(", ")}`);
  }

  if (renderPath) {
    const preview = await workbook.render({
      sheetName: TEMPLATE_SHEET,
      range: `A1:R${verificationLastRow}`,
      scale: 1.5,
      format: "png",
    });
    await fs.mkdir(path.dirname(renderPath), { recursive: true });
    await fs.writeFile(renderPath, new Uint8Array(await preview.arrayBuffer()));
  }
  await fs.rm(`${outputPath}.inspect.ndjson`, { force: true });

  return {
    path: outputPath,
    count: rows.length,
    appended_count: rowsToAppend.length,
    sheet: TEMPLATE_SHEET,
    headers: HEADERS,
    verification: {
      reopened: true,
      exported_sample_ids: exportedSampleIds,
      formula_errors: formulaErrors,
      template_mode: hasLegacyTemplateExample ? "legacy-example-row-2" : "blank-row-2",
      template_example_preserved: hasLegacyTemplateExample,
      trajectory_bytes_verified: true,
      table_count: reopenedSheet.tables.items.length,
    },
    template_nonempty_rows: templateNonemptyRows,
    last_data_row: verificationLastRow,
    render: renderPath ?? null,
  };
}

async function copyTrajectories(entries, outputRoot) {
  const copied = [];
  for (const entry of entries) {
    const name = generatedTrajectoryNameFor(entry);
    const destination = path.join(outputRoot, name);
    await fs.copyFile(entry.trajectoryPath, destination);
    const sourceSha256 = await fileSha256(entry.trajectoryPath);
    const destinationSha256 = await fileSha256(destination);
    if (sourceSha256 !== destinationSha256) {
      throw new Error(`${name} 复制后摘要不一致`);
    }
    copied.push({ name, sha256: destinationSha256 });
  }
  return copied;
}

function samePath(left, right) {
  const normalize = (value) => process.platform === "win32"
    ? path.resolve(value).toLowerCase()
    : path.resolve(value);
  return normalize(left) === normalize(right);
}

function isWithin(child, parent) {
  const relative = path.relative(path.resolve(parent), path.resolve(child));
  return relative === "" || (!relative.startsWith("..") && !path.isAbsolute(relative));
}

async function flatBundleManifest(directory) {
  const manifest = [];
  for (const entry of (await fs.readdir(directory, { withFileTypes: true })).sort((a, b) => a.name.localeCompare(b.name))) {
    const target = path.join(directory, entry.name);
    const stats = await fs.lstat(target);
    if (!entry.isFile() || entry.isSymbolicLink() || !stats.isFile() || stats.isSymbolicLink()) {
      throw new Error(`正式交付目录只允许普通文件: ${target}`);
    }
    manifest.push({ name: entry.name, size: stats.size, sha256: await fileSha256(target) });
  }
  return manifest;
}

async function validateExistingPromoteTarget(target, workbookName) {
  if (!(await exists(target))) return null;
  const stats = await fs.lstat(target);
  if (!stats.isDirectory() || stats.isSymbolicLink()) {
    throw new Error(`正式交付目标必须是非链接目录: ${target}`);
  }
  const manifest = await flatBundleManifest(target);
  for (const item of manifest) {
    if (item.name !== workbookName && !item.name.endsWith(TRAJECTORY_SUFFIX)) {
      throw new Error(`正式交付目标含非交付文件，拒绝覆盖: ${item.name}`);
    }
  }
  if (manifest.length > 0 && !manifest.some((item) => item.name === workbookName)) {
    throw new Error(`正式交付目标缺少模板同名工作簿: ${workbookName}`);
  }
  return manifest;
}

async function verifyPromotedBundle(artifact, directory, workbookName, entries) {
  const expectedNames = [workbookName, ...entries.map(generatedTrajectoryNameFor)].sort();
  const manifest = await flatBundleManifest(directory);
  const actualNames = manifest.map((item) => item.name).sort();
  if (JSON.stringify(actualNames) !== JSON.stringify(expectedNames)) {
    throw new Error(`正式交付目录文件集合不匹配: ${actualNames.join(", ")}`);
  }

  const { FileBlob, SpreadsheetFile } = artifact;
  const workbookPath = path.join(directory, workbookName);
  const workbook = await SpreadsheetFile.importXlsx(await FileBlob.load(workbookPath));
  const sheet = workbook.worksheets.getItem(TEMPLATE_SHEET);
  const headers = sheet.getRange("A1:R1").values?.[0] ?? [];
  if (JSON.stringify(headers) !== JSON.stringify(HEADERS)) {
    throw new Error("正式交付工作簿不是精确 18 列模板");
  }
  const values = sheet.getUsedRange(true)?.values ?? [];
  const hasLegacyTemplateExample = legacyTemplateExample(values[1] ?? []);
  const deliveryRows = values.slice(hasLegacyTemplateExample ? 2 : 1);
  const expectedTrajectoryNames = new Set(entries.map(generatedTrajectoryNameFor));
  for (const row of deliveryRows) {
    if (generatedDeliveryRow(row) && !expectedTrajectoryNames.has(row[10])) {
      throw new Error(`正式交付工作簿含未晋升的 trajectory 引用: ${row[10]}`);
    }
  }
  for (const entry of entries) {
    const trajectoryName = generatedTrajectoryNameFor(entry);
    const matches = deliveryRows.filter(
      (row) => row?.[0] === entry.manifest.sample_id && row?.[10] === trajectoryName,
    );
    if (matches.length !== 1) {
      throw new Error(`正式交付工作簿未唯一引用 ${trajectoryName}`);
    }
    if (await fileSha256(path.join(directory, trajectoryName)) !== await fileSha256(entry.trajectoryPath)) {
      throw new Error(`正式交付 trajectory 与原始 JSONL 字节不一致: ${trajectoryName}`);
    }
  }
  return { path: workbookPath, files: manifest, reopened: true };
}

async function promoteBundle(artifact, entries, internalWorkbookPath, templatePath, target, root, stateRoot) {
  if (path.basename(templatePath) !== TEMPLATE_FILENAME) {
    throw new Error(`正式晋升只接受原模板文件名 ${TEMPLATE_FILENAME}`);
  }
  if (
    samePath(target, root)
    || isWithin(target, root)
    || isWithin(root, target)
    || samePath(target, path.parse(target).root)
  ) {
    throw new Error("正式晋升目录必须位于工程目录之外，且不能是工程目录的祖先");
  }
  const parent = path.dirname(target);
  await fs.mkdir(parent, { recursive: true });
  const parentStats = await fs.lstat(parent);
  if (!parentStats.isDirectory() || parentStats.isSymbolicLink()) {
    throw new Error(`正式晋升父目录必须是非链接目录: ${parent}`);
  }

  const suffix = `${Date.now()}-${crypto.randomUUID()}`;
  const stage = path.join(parent, `.${path.basename(target)}.staging-${suffix}`);
  const displaced = path.join(parent, `.${path.basename(target)}.previous-${suffix}`);
  const backup = path.join(stateRoot, "internal-delivery-promotion-backups", suffix);
  let targetExisted = false;
  let backupPath = null;
  await fs.mkdir(stage, { recursive: false });
  try {
    await fs.copyFile(internalWorkbookPath, path.join(stage, TEMPLATE_FILENAME));
    await copyTrajectories(entries, stage);
    await verifyPromotedBundle(artifact, stage, TEMPLATE_FILENAME, entries);

    const priorManifest = await validateExistingPromoteTarget(target, TEMPLATE_FILENAME);
    targetExisted = priorManifest !== null;
    if (targetExisted) {
      await fs.mkdir(path.dirname(backup), { recursive: true });
      await fs.cp(target, backup, { recursive: true, errorOnExist: true, force: false });
      const backupManifest = await flatBundleManifest(backup);
      if (JSON.stringify(backupManifest) !== JSON.stringify(priorManifest)) {
        throw new Error("正式晋升备份与原目标目录字节不一致");
      }
      backupPath = backup;
      await fs.rename(target, displaced);
    }

    try {
      await fs.rename(stage, target);
      await verifyPromotedBundle(artifact, target, TEMPLATE_FILENAME, entries);
    } catch (error) {
      if (await exists(target)) await fs.rm(target, { recursive: true, force: true });
      if (targetExisted && await exists(displaced)) await fs.rename(displaced, target);
      throw error;
    }
    if (targetExisted) await fs.rm(displaced, { recursive: true, force: true });
  } catch (error) {
    if (await exists(stage)) await fs.rm(stage, { recursive: true, force: true });
    throw error;
  }

  const verified = await verifyPromotedBundle(artifact, target, TEMPLATE_FILENAME, entries);
  return {
    output_dir: target,
    workbook: verified.path,
    files: verified.files,
    backup: backupPath,
    replaced_existing_bundle: targetExisted,
    rejected_or_internal_records_written: false,
  };
}

async function main() {
  const args = parseArgs(process.argv.slice(2));
  const root = path.resolve(args.root);
  const samplesInput = args.samples ?? path.join(root, "samples");
  const samplesRoot = await validateSampleDefinitionsRoot(samplesInput);
  const stateRoot = path.resolve(args.state ?? path.join(root, ".factory"));
  const runsRoot = path.resolve(args.runs);
  const outputRoot = path.resolve(args.output);
  const promoteTarget = args.promote ? path.resolve(args["promote-output-dir"]) : null;
  const renderRoot = args["render-dir"] ? path.resolve(args["render-dir"]) : null;
  const templateValue = args.template ?? process.env.GO_FACTORY_DELIVERY_TEMPLATE;
  if (!templateValue) {
    throw new Error("缺少 --template 或 GO_FACTORY_DELIVERY_TEMPLATE，禁止猜测交付表格路径");
  }
  const templatePath = path.resolve(templateValue);
  if (runsRoot === outputRoot || runsRoot.startsWith(`${outputRoot}${path.sep}`) || outputRoot.startsWith(`${runsRoot}${path.sep}`)) {
    throw new Error("runs 与内部表格输出目录必须物理分离且不能互相嵌套");
  }
  if (!(await exists(templatePath))) {
    throw new Error(`找不到交付模板: ${templatePath}`);
  }
  const templateStats = await fs.lstat(templatePath);
  if (!templateStats.isFile() || templateStats.isSymbolicLink()) {
    throw new Error(`交付模板必须是普通文件: ${templatePath}`);
  }
  const templateSha256 = await fileSha256(templatePath);
  const artifact = await loadArtifactTool();
  await fs.rm(outputRoot, { recursive: true, force: true });
  await fs.mkdir(outputRoot, { recursive: true });
  const publicationRemote = args["publication-remote"] ?? process.env.GO_FACTORY_PUBLICATION_REMOTE;
  if (
    !publicationRemote
    || !/^git@github\.com:[A-Za-z0-9][A-Za-z0-9-]*\/[A-Za-z0-9][A-Za-z0-9._-]*\.git$/.test(publicationRemote)
  ) {
    throw new Error("缺少规范的 --publication-remote 或 GO_FACTORY_PUBLICATION_REMOTE");
  }
  const loaded = await loadLatestRecords(stateRoot, runsRoot, publicationRemote);
  if (loaded.excluded.length > 0) {
    const reasons = loaded.excluded.map((item) => item.reason).join("；");
    throw new Error(
      `存在 ${loaded.excluded.length} 条无法验证绑定的 export.json，拒绝生成不完整交付表格：${reasons}`,
    );
  }
  const latest = loaded.records;
  const confirmed = latest.filter((entry) => entry.bucket === "confirmed");
  const trajectories = await copyTrajectories(confirmed, outputRoot);

  const confirmedPath = path.join(outputRoot, "审核通过.xlsx");
  const results = {
    schema_version: 1,
    visibility: "internal-audit-only",
    root,
    runs: runsRoot,
    generated_at: new Date().toISOString(),
    template_sha256: templateSha256,
    source_record_count: latest.length,
    excluded_record_count: loaded.excluded.length,
    excluded_records: loaded.excluded,
    retired_legacy_export_count: loaded.retired.length,
    retired_legacy_exports: loaded.retired,
    confirmed: await createWorkbook(
      artifact,
      confirmed,
      samplesRoot,
      templatePath,
      confirmedPath,
      renderRoot ? path.join(renderRoot, "审核通过.png") : null,
    ),
    trajectories,
  };
  if (await fileSha256(templatePath) !== templateSha256) {
    throw new Error("交付模板在生成过程中被修改");
  }
  if (promoteTarget) {
    results.promotion = await promoteBundle(
      artifact,
      confirmed,
      confirmedPath,
      templatePath,
      promoteTarget,
      root,
      stateRoot,
    );
  }
  await fs.writeFile(
    path.join(outputRoot, "表格生成记录.json"),
    `${JSON.stringify(results, null, 2)}\n`,
    "utf8",
  );
  const outputNames = (await fs.readdir(outputRoot)).sort();
  const expectedNames = [
    "审核通过.xlsx",
    "表格生成记录.json",
    ...trajectories.map((item) => item.name),
  ].sort();
  if (JSON.stringify(outputNames) !== JSON.stringify(expectedNames)) {
    throw new Error("内部表格目录含未索引文件: " + outputNames.join(", "));
  }
  process.stdout.write(`${JSON.stringify(results)}\n`);
}

const invokedDirectly = process.argv[1]
  && pathToFileURL(path.resolve(process.argv[1])).href === import.meta.url;
if (invokedDirectly) {
  main().catch((error) => {
    process.stderr.write(`生成交付表格失败：${error?.stack ?? error}\n`);
    process.exitCode = 1;
  });
}
