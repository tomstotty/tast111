import assert from "node:assert/strict";
import crypto from "node:crypto";
import fs from "node:fs/promises";
import os from "node:os";
import path from "node:path";
import process from "node:process";
import { spawnSync } from "node:child_process";
import test from "node:test";
import { fileURLToPath, pathToFileURL } from "node:url";

import {
  HEADERS,
  SHEET_NAME,
  validateRowObject,
} from "../tools/build_delivery_workbooks_v2.mjs";

const repoRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const builder = path.join(repoRoot, "tools", "build_delivery_workbooks_v2.mjs");
const nodeModules = process.env.GO_FACTORY_NODE_MODULES
  ?? process.env.CODEX_WORKSPACE_NODE_MODULES
  ?? path.join(
    os.homedir(),
    ".cache",
    "codex-runtimes",
    "codex-primary-runtime",
    "dependencies",
    "node",
    "node_modules",
  );

function digest(value) {
  return crypto.createHash("sha256").update(value).digest("hex");
}

async function fileDigest(target) {
  return digest(await fs.readFile(target));
}

async function artifactTool() {
  const metadata = JSON.parse(
    await fs.readFile(path.join(nodeModules, "@oai", "artifact-tool", "package.json"), "utf8"),
  );
  return import(
    pathToFileURL(path.join(nodeModules, "@oai", "artifact-tool", metadata.exports["."])).href
  );
}

function sampleRow(overrides = {}) {
  return {
    Sample_id: "bugfix_sample_001",
    Bug_id: "0123abcd",
    session_id: "019ff000-0000-7000-8000-000000000001",
    Task_type: "bugfix",
    Bug_category: "error",
    "repo + setup": "https://github.com/example/sample/commit/0123abcd0123abcd0123abcd0123abcd0123abcd; Windows: git clone https://github.com/example/sample.git <target>",
    "唯一性判断": "base commit and repository are unique",
    go_version: "go1.25.1 windows/amd64",
    repro_determinism: "deterministic",
    user_query: "输入读取失败时应保留底层错误，并且不得返回部分结果。",
    trajectory: "bugfix_sample_001_run-001_trajectory.jsonl",
    verify_cmds: "cwd=C:\\work\\sample\ntarget: go test . -race -count=2 -run '^TestReadError$'\nregression: go test ./... -race -count=2",
    gold_root_cause: "reader.go 的 ReadAll 吞掉了迭代器返回的错误，导致失败输入被当作完整结果。",
    gold_patch: "https://github.com/example/sample/commit/abcdefabcdefabcdefabcdefabcdefabcdefabcd",
    success_criteria: "目标用例和全量回归均通过",
    verify_result: "Before:\n--- FAIL: TestReadError (0.00s)\nFAIL\nAfter:\nok example/sample 0.01s",
    harness: "codex-cli 1.2.3",
    generator_model: "model_hub/glm-52-coding",
    ...overrides,
  };
}

async function writeTemplate(target, { withTable = false } = {}) {
  const { SpreadsheetFile, Workbook } = await artifactTool();
  const workbook = Workbook.create();
  const sheet = workbook.worksheets.add(SHEET_NAME);
  sheet.getRange("A1:R1").values = [HEADERS];
  sheet.getRange("A1:R1").format = {
    fill: "#1F4E78",
    font: { bold: true, color: "#FFFFFF" },
  };
  sheet.getRange("A2:R2").format = {
    fill: "#DDEBF7",
    font: { color: "#222222" },
    wrapText: true,
  };
  if (withTable) {
    const table = sheet.tables.add("A1:R2", true, "DeliveryTable");
    table.style = "TableStyleMedium2";
    table.showBandedColumns = false;
  }
  const output = await SpreadsheetFile.exportXlsx(workbook);
  await output.save(target);
}

function runBuilder(template, rowPath, output, preview = null) {
  const args = [builder, "--template", template, "--row", rowPath, "--output", output];
  if (preview) args.push("--preview", preview);
  return spawnSync(process.execPath, args, {
    cwd: repoRoot,
    encoding: "utf8",
    env: { ...process.env, GO_FACTORY_NODE_MODULES: nodeModules },
  });
}

async function computedStyle(workbook, cell) {
  const inspected = await workbook.inspect({
    kind: "computedStyle",
    sheetId: SHEET_NAME,
    range: cell,
    maxChars: 4_000,
  });
  for (const line of (inspected.ndjson ?? "").split(/\r?\n/)) {
    if (!line.trim()) continue;
    const parsed = JSON.parse(line);
    if (parsed.kind === "computedStyle") return parsed.style;
  }
  return null;
}

test("row contract is exactly 18 fields and every go test uses count two", () => {
  assert.equal(validateRowObject(sampleRow()).length, 18);
  assert.throws(
    () => validateRowObject({ ...sampleRow(), extra: "not allowed" }),
    /恰好 18 字段/,
  );
  assert.throws(
    () => validateRowObject(sampleRow({ verify_cmds: "cwd=.\ngo test ./... -count=20" })),
    /-count=2/,
  );
  assert.throws(
    () => validateRowObject(sampleRow({ user_query: "Please use an AI Agent to solve this." })),
    /禁止的生产流程描述/,
  );
});

test("blank styled template appends one row, reopens, renders, and is byte-idempotent", async (context) => {
  try {
    await fs.access(path.join(nodeModules, "@oai", "artifact-tool", "package.json"));
  } catch {
    context.skip("bundled artifact runtime unavailable");
    return;
  }
  const root = await fs.mkdtemp(path.join(os.tmpdir(), "go-delivery-v2-"));
  try {
    const template = path.join(root, "template.xlsx");
    const output = path.join(root, "output.xlsx");
    const second = path.join(root, "second.xlsx");
    const preview = path.join(root, "preview.png");
    const rowPath = path.join(root, "row.json");
    await writeTemplate(template);
    await fs.writeFile(rowPath, `${JSON.stringify(sampleRow(), null, 2)}\n`, "utf8");

    const first = runBuilder(template, rowPath, output, preview);
    assert.equal(first.status, 0, first.stderr);
    const result = JSON.parse(first.stdout);
    assert.equal(result.ok, true);
    assert.equal(result.idempotent, false);
    assert.equal(result.row_number, 2);
    assert.equal(result.input_sha256, await fileDigest(template));
    assert.equal(result.output_sha256, await fileDigest(output));
    assert.ok((await fs.stat(preview)).size > 0);

    const { FileBlob, SpreadsheetFile } = await artifactTool();
    const after = await SpreadsheetFile.importXlsx(await FileBlob.load(output));
    assert.deepEqual(after.worksheets.getItem(SHEET_NAME).getRange("A1:R1").values[0], HEADERS);
    assert.deepEqual(after.worksheets.getItem(SHEET_NAME).getRange("A2:R2").values[0], HEADERS.map((key) => sampleRow()[key]));
    const appendedStyle = await computedStyle(after, "A2");
    assert.equal(appendedStyle.fill.color.value, "DDEBF7");
    assert.equal(appendedStyle.font.fill.color.value, "222222");
    assert.equal(appendedStyle.wrapText, true);

    const repeated = runBuilder(output, rowPath, second);
    assert.equal(repeated.status, 0, repeated.stderr);
    assert.equal(JSON.parse(repeated.stdout).idempotent, true);
    assert.equal(await fileDigest(second), await fileDigest(output));
  } finally {
    await fs.rm(root, { recursive: true, force: true });
  }
});

test("an existing 18-column Excel Table keeps its name/style and gains one data row", async (context) => {
  try {
    await fs.access(path.join(nodeModules, "@oai", "artifact-tool", "package.json"));
  } catch {
    context.skip("bundled artifact runtime unavailable");
    return;
  }
  const root = await fs.mkdtemp(path.join(os.tmpdir(), "go-delivery-v2-table-"));
  try {
    const template = path.join(root, "template.xlsx");
    const output = path.join(root, "output.xlsx");
    const rowPath = path.join(root, "row.json");
    await writeTemplate(template, { withTable: true });
    await fs.writeFile(rowPath, `${JSON.stringify(sampleRow(), null, 2)}\n`, "utf8");
    const completed = runBuilder(template, rowPath, output);
    assert.equal(completed.status, 0, completed.stderr);
    const result = JSON.parse(completed.stdout);
    assert.equal(result.table_count, 1);
    assert.equal(result.table_descriptors[0].name, "DeliveryTable");
    assert.equal(result.table_descriptors[0].style, "TableStyleMedium2");

    const { FileBlob, SpreadsheetFile } = await artifactTool();
    const workbook = await SpreadsheetFile.importXlsx(await FileBlob.load(output));
    const sheet = workbook.worksheets.getItem(SHEET_NAME);
    assert.equal(sheet.tables.items.length, 1);
    assert.equal(sheet.tables.items[0].name, "DeliveryTable");
    assert.equal(sheet.tables.items[0].style, "TableStyleMedium2");
    const matches = (sheet.getUsedRange(true)?.values ?? [])
      .filter((row) => row?.[0] === sampleRow().Sample_id);
    assert.equal(matches.length, 1);
  } finally {
    await fs.rm(root, { recursive: true, force: true });
  }
});

test("same sample with different row is rejected without creating output", async (context) => {
  try {
    await fs.access(path.join(nodeModules, "@oai", "artifact-tool", "package.json"));
  } catch {
    context.skip("bundled artifact runtime unavailable");
    return;
  }
  const root = await fs.mkdtemp(path.join(os.tmpdir(), "go-delivery-v2-duplicate-"));
  try {
    const template = path.join(root, "template.xlsx");
    const first = path.join(root, "first.xlsx");
    const rejected = path.join(root, "rejected.xlsx");
    const rowPath = path.join(root, "row.json");
    await writeTemplate(template);
    await fs.writeFile(rowPath, `${JSON.stringify(sampleRow(), null, 2)}\n`, "utf8");
    assert.equal(runBuilder(template, rowPath, first).status, 0);
    await fs.writeFile(
      rowPath,
      `${JSON.stringify(sampleRow({ success_criteria: "另一个条件" }), null, 2)}\n`,
      "utf8",
    );
    const completed = runBuilder(first, rowPath, rejected);
    assert.notEqual(completed.status, 0);
    assert.match(completed.stderr, /与本次 18 字段摘要不一致/);
    await assert.rejects(fs.access(rejected));
  } finally {
    await fs.rm(root, { recursive: true, force: true });
  }
});
