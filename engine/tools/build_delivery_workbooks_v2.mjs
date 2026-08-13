#!/usr/bin/env node

import crypto from "node:crypto";
import fs from "node:fs/promises";
import path from "node:path";
import process from "node:process";
import { pathToFileURL } from "node:url";

export const HEADERS = [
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

export const SHEET_NAME = "Goleta 生产数据";
const MAX_CELL_CHARS = 30_000;
const SAMPLE_ID = /^(bugfix|diagnosis)_([a-z0-9][a-z0-9-]*)_([0-9]{3})$/;
const BUG_ID = /^[0-9a-f]{8}$/;
const GOLD_PATCH = /^https:\/\/github\.com\/[A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+\/commit\/[0-9a-f]{40}$/u;
const SAFE_TRAJECTORY = /^(bugfix|diagnosis)_[a-z0-9][a-z0-9-]*_[0-9]{3}_[A-Za-z0-9][A-Za-z0-9._-]{0,127}_trajectory\.jsonl$/;
const FORBIDDEN_NARRATIVE = /(?:\bAI\s*Agent\b|\bautomation\b|\bautomated\b|\bharness\b|AI\s*智能体|自动化)/iu;
const GO_TEST = /(^|[^A-Za-z0-9_.-])go\s+test\b/giu;
const COUNT_FLAG = /(^|\s)-count(?:=|\s+)(\d+)(?=\s|$)/gu;

function parseArgs(argv) {
  const parsed = {};
  for (let index = 0; index < argv.length; index += 1) {
    const key = argv[index];
    if (!key.startsWith("--")) throw new Error(`无法识别的参数: ${key}`);
    const value = argv[index + 1];
    if (!value || value.startsWith("--")) throw new Error(`参数 ${key} 缺少值`);
    const name = key.slice(2);
    if (Object.hasOwn(parsed, name)) throw new Error(`参数 ${key} 重复`);
    parsed[name] = value;
    index += 1;
  }
  const allowed = new Set(["template", "row", "output", "preview"]);
  for (const key of Object.keys(parsed)) {
    if (!allowed.has(key)) throw new Error(`无法识别的参数: --${key}`);
  }
  for (const required of ["template", "row", "output"]) {
    if (!parsed[required]) throw new Error(`缺少必需参数 --${required}`);
  }
  return parsed;
}

async function exists(target) {
  try {
    await fs.access(target);
    return true;
  } catch {
    return false;
  }
}

async function regularFile(target, label) {
  const stats = await fs.lstat(target);
  if (!stats.isFile() || stats.isSymbolicLink()) {
    throw new Error(`${label}必须是普通文件: ${target}`);
  }
  return path.resolve(target);
}

function canonicalJson(value) {
  if (Array.isArray(value)) return `[${value.map(canonicalJson).join(",")}]`;
  if (value && typeof value === "object") {
    return `{${Object.keys(value).sort().map((key) => `${JSON.stringify(key)}:${canonicalJson(value[key])}`).join(",")}}`;
  }
  return JSON.stringify(value);
}

function sha256Bytes(value) {
  return crypto.createHash("sha256").update(value).digest("hex");
}

async function fileSha256(target) {
  return sha256Bytes(await fs.readFile(target));
}

async function loadArtifactTool() {
  const nodeModules = process.env.GO_FACTORY_NODE_MODULES
    ?? process.env.CODEX_WORKSPACE_NODE_MODULES;
  if (!nodeModules) {
    throw new Error(
      "未配置 GO_FACTORY_NODE_MODULES 或 CODEX_WORKSPACE_NODE_MODULES，无法加载 @oai/artifact-tool",
    );
  }
  const packageRoot = path.join(nodeModules, "@oai", "artifact-tool");
  const packageJson = path.join(packageRoot, "package.json");
  if (!(await exists(packageJson))) {
    throw new Error(`找不到 @oai/artifact-tool: ${packageJson}`);
  }
  const metadata = JSON.parse(await fs.readFile(packageJson, "utf8"));
  const exported = metadata?.exports?.["."];
  if (typeof exported !== "string") throw new Error("@oai/artifact-tool 缺少主导出");
  return import(pathToFileURL(path.join(packageRoot, exported)).href);
}

function validateGoTestCounts(value) {
  const matches = [...value.matchAll(GO_TEST)];
  if (matches.length === 0) throw new Error("verify_cmds 必须包含 go test");
  for (let index = 0; index < matches.length; index += 1) {
    const start = matches[index].index + matches[index][1].length;
    const end = index + 1 < matches.length
      ? matches[index + 1].index + matches[index + 1][1].length
      : value.length;
    const counts = [...value.slice(start, end).matchAll(COUNT_FLAG)].map((item) => item[2]);
    if (counts.length !== 1 || counts[0] !== "2") {
      throw new Error("verify_cmds 中每条 go test 必须恰好声明一次 -count=2");
    }
  }
}

export function validateRowObject(row) {
  if (!row || typeof row !== "object" || Array.isArray(row)) {
    throw new Error("row JSON 必须是对象");
  }
  const keys = Object.keys(row);
  if (keys.length !== HEADERS.length || [...keys].sort().join("\0") !== [...HEADERS].sort().join("\0")) {
    const missing = HEADERS.filter((header) => !Object.hasOwn(row, header));
    const extra = keys.filter((key) => !HEADERS.includes(key));
    throw new Error(`row JSON 必须恰好 18 字段; missing=${missing}; extra=${extra}`);
  }
  for (const header of HEADERS) {
    const value = row[header];
    if (typeof value !== "string" || value.trim().length === 0 || value.includes("\0")) {
      throw new Error(`row JSON 字段 ${header} 必须是非空字符串`);
    }
    if (value.length > MAX_CELL_CHARS) throw new Error(`row JSON 字段 ${header} 过长`);
  }
  const sample = row.Sample_id.match(SAMPLE_ID);
  if (!sample || sample[1] !== row.Task_type) {
    throw new Error("Sample_id 命名与 Task_type 不一致");
  }
  if (!BUG_ID.test(row.Bug_id)) throw new Error("Bug_id 必须是 8 位小写十六进制摘要");
  if (!row.go_version.toLowerCase().includes("windows/")) {
    throw new Error("go_version 必须是实际 Windows Go 版本");
  }
  if (!["deterministic", "flaky"].includes(row.repro_determinism)) {
    throw new Error("repro_determinism 必须使用现有枚举");
  }
  if (!GOLD_PATCH.test(row.gold_patch)) {
    throw new Error("gold_patch 必须是上游修复 commit C 的完整 GitHub URL");
  }
  if (!SAFE_TRAJECTORY.test(row.trajectory) || !row.trajectory.startsWith(`${row.Sample_id}_`)) {
    throw new Error("trajectory 必须是当前 sample/run 的安全 JSONL 文件名");
  }
  validateGoTestCounts(row.verify_cmds);
  for (const header of HEADERS) {
    if (["harness", "generator_model", "trajectory", "session_id"].includes(header)) continue;
    if (FORBIDDEN_NARRATIVE.test(row[header])) {
      throw new Error(`row JSON 字段 ${header} 含禁止的生产流程描述`);
    }
  }
  if (!/^codex-cli(?:[\s/@:-]+\S+)+$/iu.test(row.harness) || FORBIDDEN_NARRATIVE.test(row.harness)) {
    throw new Error("harness 只能填 codex-cli 版本");
  }
  return HEADERS.map((header) => row[header]);
}

function populated(value) {
  return value !== null && value !== undefined && value !== "";
}

function rowEquals(left, right) {
  return canonicalJson(left) === canonicalJson(right);
}

function tableDescriptor(table) {
  return {
    name: table.name,
    style: table.style ?? null,
    headers: table.getHeaderRowRange()?.values?.[0] ?? [],
  };
}

function tableDescriptors(sheet) {
  return sheet.tables.items.map(tableDescriptor).sort((left, right) => left.name.localeCompare(right.name));
}

function matchingDeliveryTables(sheet) {
  return sheet.tables.items.filter((table) => rowEquals(table.getHeaderRowRange()?.values?.[0] ?? [], HEADERS));
}

function assertTablePreservation(before, after) {
  if (before.length !== after.length) throw new Error("Excel Table 数量发生变化");
  for (let index = 0; index < before.length; index += 1) {
    const prior = before[index];
    const current = after[index];
    if (prior.name !== current.name || prior.style !== current.style || !rowEquals(prior.headers, current.headers)) {
      throw new Error(`Excel Table 结构或样式发生变化: ${prior.name}`);
    }
  }
}

async function scanFormulaErrors(workbook, lastRow) {
  const inspected = await workbook.inspect({
    kind: "formula",
    sheetId: SHEET_NAME,
    range: `A1:R${Math.max(lastRow, 2)}`,
    options: { maxResults: 100 },
    maxChars: 4_000,
  });
  const formulaText = inspected.ndjson ?? String(inspected);
  const errors = ["#REF!", "#DIV/0!", "#VALUE!", "#NAME?", "#N/A"]
    .filter((token) => formulaText.includes(token));
  if (errors.length > 0) throw new Error(`工作簿中存在公式错误: ${errors.join(", ")}`);
}

export async function appendDeliveryRow({ artifact, templatePath, rowPath, outputPath, previewPath = null }) {
  const template = await regularFile(templatePath, "template");
  const rowFile = await regularFile(rowPath, "row JSON");
  const output = path.resolve(outputPath);
  if (output === template) throw new Error("输出不得覆盖输入模板");
  const outputParent = path.dirname(output);
  await fs.mkdir(outputParent, { recursive: true });
  const rowObject = JSON.parse(await fs.readFile(rowFile, "utf8"));
  const row = validateRowObject(rowObject);
  const inputSha256 = await fileSha256(template);
  const rowSha256 = sha256Bytes(Buffer.from(canonicalJson(rowObject), "utf8"));
  const { FileBlob, SpreadsheetFile } = artifact;
  const workbook = await SpreadsheetFile.importXlsx(await FileBlob.load(template));
  const sheet = workbook.worksheets.getItem(SHEET_NAME);
  const headers = sheet.getRange("A1:R1").values?.[0] ?? [];
  if (!rowEquals(headers, HEADERS)) throw new Error("模板 18 列表头或顺序已漂移");
  const beforeTables = tableDescriptors(sheet);
  const deliveryTables = matchingDeliveryTables(sheet);
  if (deliveryTables.length > 1) throw new Error("模板中有多个覆盖 18 列的 Excel Table");
  const existing = sheet.getUsedRange(true)?.values ?? [];
  const sampleMatches = [];
  const trajectoryMatches = [];
  let lastPopulatedRow = 1;
  for (let index = 1; index < existing.length; index += 1) {
    const values = existing[index] ?? [];
    if (values.some(populated)) lastPopulatedRow = index + 1;
    if (values[0] === rowObject.Sample_id) sampleMatches.push({ rowNumber: index + 1, values });
    if (values[10] === rowObject.trajectory) trajectoryMatches.push({ rowNumber: index + 1, values });
  }
  if (sampleMatches.length > 1) throw new Error(`Sample_id 已重复: ${rowObject.Sample_id}`);
  if (trajectoryMatches.length > 1) throw new Error(`trajectory 已重复: ${rowObject.trajectory}`);
  if (sampleMatches.length === 1 || trajectoryMatches.length === 1) {
    if (
      sampleMatches.length !== 1
      || trajectoryMatches.length !== 1
      || sampleMatches[0].rowNumber !== trajectoryMatches[0].rowNumber
      || !rowEquals(sampleMatches[0].values.slice(0, 18), row)
    ) {
      throw new Error("已有 sample/trajectory 与本次 18 字段摘要不一致");
    }
    await fs.copyFile(template, output);
    return {
      ok: true,
      idempotent: true,
      input_sha256: inputSha256,
      output_sha256: inputSha256,
      row_sha256: rowSha256,
      sheet: SHEET_NAME,
      row_number: sampleMatches[0].rowNumber,
      table_count: beforeTables.length,
      table_descriptors: beforeTables,
    };
  }

  let appendedRowNumber;
  if (deliveryTables.length === 1) {
    const table = deliveryTables[0];
    table.rows.add(null, [row]);
    const values = sheet.getUsedRange(true)?.values ?? [];
    const found = values.findIndex((candidate, index) => index > 0 && candidate?.[0] === rowObject.Sample_id);
    appendedRowNumber = found + 1;
  } else {
    appendedRowNumber = lastPopulatedRow + 1;
    sheet.getRange("A2:R2").copyTo(sheet.getRange(`A${appendedRowNumber}:R${appendedRowNumber}`), "all");
    sheet.getRange(`A${appendedRowNumber}:R${appendedRowNumber}`).values = [row];
  }
  if (!Number.isInteger(appendedRowNumber) || appendedRowNumber < 2) {
    throw new Error("无法确定追加行位置");
  }

  const exported = await SpreadsheetFile.exportXlsx(workbook);
  await exported.save(output);
  const reopened = await SpreadsheetFile.importXlsx(await FileBlob.load(output));
  const reopenedSheet = reopened.worksheets.getItem(SHEET_NAME);
  const reopenedHeaders = reopenedSheet.getRange("A1:R1").values?.[0] ?? [];
  if (!rowEquals(reopenedHeaders, HEADERS)) throw new Error("导出后 18 列表头已漂移");
  const reopenedRows = reopenedSheet.getUsedRange(true)?.values ?? [];
  const finalMatches = reopenedRows.filter((values, index) => index > 0 && values?.[0] === rowObject.Sample_id);
  if (finalMatches.length !== 1 || !rowEquals(finalMatches[0].slice(0, 18), row)) {
    throw new Error("导出后未找到唯一且完整的 18 字段交付行");
  }
  const afterTables = tableDescriptors(reopenedSheet);
  assertTablePreservation(beforeTables, afterTables);
  await scanFormulaErrors(reopened, reopenedRows.length);
  await reopened.inspect({
    kind: "table,region,formula",
    sheetId: SHEET_NAME,
    range: `A1:R${Math.max(reopenedRows.length, 2)}`,
    tableMaxRows: Math.min(reopenedRows.length, 8),
    tableMaxCols: 18,
    tableMaxCellChars: 160,
    maxChars: 8_000,
    options: { maxResults: 100 },
  });
  if (previewPath) {
    const preview = await reopened.render({
      sheetName: SHEET_NAME,
      range: `A1:R${Math.max(reopenedRows.length, 2)}`,
      scale: 1,
      format: "png",
    });
    await fs.mkdir(path.dirname(path.resolve(previewPath)), { recursive: true });
    await fs.writeFile(path.resolve(previewPath), new Uint8Array(await preview.arrayBuffer()));
  }
  await fs.rm(`${output}.inspect.ndjson`, { force: true });
  return {
    ok: true,
    idempotent: false,
    input_sha256: inputSha256,
    output_sha256: await fileSha256(output),
    row_sha256: rowSha256,
    sheet: SHEET_NAME,
    row_number: appendedRowNumber,
    table_count: afterTables.length,
    table_descriptors: afterTables,
  };
}

async function main() {
  const args = parseArgs(process.argv.slice(2));
  const artifact = await loadArtifactTool();
  const originalConsoleLog = console.log;
  console.log = (...values) => process.stderr.write(`${values.join(" ")}\n`);
  let result;
  try {
    result = await appendDeliveryRow({
      artifact,
      templatePath: args.template,
      rowPath: args.row,
      outputPath: args.output,
      previewPath: args.preview ?? null,
    });
  } finally {
    console.log = originalConsoleLog;
  }
  process.stdout.write(`${JSON.stringify(result)}\n`);
}

const isEntrypoint = process.argv[1]
  && pathToFileURL(path.resolve(process.argv[1])).href === import.meta.url;
if (isEntrypoint) {
  main().catch((error) => {
    process.stderr.write(`${error?.stack ?? String(error)}\n`);
    process.exitCode = 1;
  });
}
