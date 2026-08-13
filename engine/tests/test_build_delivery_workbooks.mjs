import assert from "node:assert/strict";
import crypto from "node:crypto";
import fs from "node:fs/promises";
import os from "node:os";
import path from "node:path";
import process from "node:process";
import { spawnSync } from "node:child_process";
import test from "node:test";
import { fileURLToPath, pathToFileURL } from "node:url";

const repoRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const builder = path.join(repoRoot, "tools", "build_delivery_workbooks.mjs");
const templateName = "Goleta-Go 专项数据生产.xlsx";
const HEADERS_FOR_FIXTURE = [
  "Sample_id", "Bug_id", "session_id", "Task_type", "Bug_category", "repo + setup",
  "唯一性判断", "go_version", "repro_determinism", "user_query", "trajectory",
  "verify_cmds", "gold_root_cause", "gold_patch", "success_criteria", "verify_result",
  "harness", "generator_model",
];
const publicationRemote = "git@github.com:Hulalalalalalalalalalala/Go_task.git";
const nodeModules = process.env.GO_FACTORY_NODE_MODULES
  ?? path.join(os.homedir(), ".cache", "codex-runtimes", "codex-primary-runtime", "dependencies", "node", "node_modules");
const template = process.env.GO_FACTORY_DELIVERY_TEMPLATE
  ?? path.resolve(repoRoot, "..", "templates", templateName);

function canonicalJson(value) {
  if (Array.isArray(value)) return `[${value.map(canonicalJson).join(",")}]`;
  if (value && typeof value === "object") {
    return `{${Object.keys(value).sort().map((key) => `${JSON.stringify(key)}:${canonicalJson(value[key])}`).join(",")}}`;
  }
  return JSON.stringify(value);
}

function digest(value) {
  return crypto.createHash("sha256").update(value).digest("hex");
}

function batchCommandForFixture(focusedCommand, repeat, nonce) {
  const goCommand = focusedCommand.replace(/^go test\s+/, "go test -json ");
  const startFormat = `{"FactoryBoundary":"${nonce}","Iteration":%s,"Phase":"start"}\\n`;
  const endFormat = `{"FactoryBoundary":"${nonce}","Iteration":%s,"Phase":"end","ReturnCode":%s}\\n`;
  return "factory_status=0; factory_iteration=1; "
    + `while [ "$factory_iteration" -le ${repeat} ]; do `
    + `printf '${startFormat}' "$factory_iteration"; `
    + `${goCommand}; factory_rc=$?; `
    + `printf '${endFormat}' "$factory_iteration" "$factory_rc"; `
    + "if [ \"$factory_rc\" -ne 0 ]; then factory_status=1; fi; "
    + "factory_iteration=$((factory_iteration + 1)); "
    + "done; exit \"$factory_status\"";
}

function batchRepresentativeForFixture(result, focusedCommand, repeat, nonce) {
  const batchCommand = batchCommandForFixture(focusedCommand, repeat, nonce);
  return {
    ...result,
    command: batchCommand,
    batch_command: batchCommand,
    batch_boundary_nonce: nonce,
    batch_repeat: repeat,
    args: ["docker", "run", "--rm", "golang:1.22.12", "sh", "-c", batchCommand],
  };
}

async function fileDigest(target) {
  return digest(await fs.readFile(target));
}

async function writeJson(target, value) {
  await fs.mkdir(path.dirname(target), { recursive: true });
  await fs.writeFile(target, `${JSON.stringify(value, null, 2)}\n`, "utf8");
}

async function loadArtifactTool() {
  const metadata = JSON.parse(await fs.readFile(path.join(nodeModules, "@oai", "artifact-tool", "package.json"), "utf8"));
  return import(pathToFileURL(path.join(nodeModules, "@oai", "artifact-tool", metadata.exports["."])).href);
}

async function loadJsZip() {
  const imported = await import(pathToFileURL(path.join(nodeModules, "jszip", "lib", "index.js")).href);
  return imported.default ?? imported;
}

async function xlsxStructure(target) {
  const JSZip = await loadJsZip();
  const zip = await JSZip.loadAsync(await fs.readFile(target));
  const names = Object.keys(zip.files);
  const worksheetNames = names.filter((name) => /^xl\/worksheets\/sheet\d+\.xml$/.test(name));
  const worksheets = await Promise.all(worksheetNames.map((name) => zip.file(name).async("string")));
  return {
    tableParts: names.filter((name) => /^xl\/tables\/[^/]+\.xml$/.test(name)).sort(),
    autoFilterCount: worksheets.reduce(
      (count, xml) => count + (xml.match(/<(?:[A-Za-z_][\w.-]*:)?autoFilter(?:\s|>)/g) ?? []).length,
      0,
    ),
  };
}

async function computedStyleAt(workbook, cell) {
  const inspected = await workbook.inspect({
    kind: "computedStyle",
    sheetId: "Goleta 生产数据",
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

test("formal promotion requires both explicit promotion arguments", () => {
  for (const extra of [
    ["--promote"],
    ["--promote-output-dir", path.join(os.tmpdir(), "must-not-be-created")],
  ]) {
    const result = spawnSync(process.execPath, [
      builder,
      "--root", repoRoot,
      "--runs", path.join(repoRoot, "runs"),
      "--output", path.join(repoRoot, ".factory", "internal-delivery-workbooks"),
      ...extra,
    ], { cwd: repoRoot, encoding: "utf8" });
    assert.notEqual(result.status, 0);
    assert.match(result.stderr, /必须同时提供 --promote 与 --promote-output-dir/);
  }
});

test("published accepted record fills the first data row of the blank 18-column template", async (context) => {
  try {
    await fs.access(template);
    await fs.access(path.join(nodeModules, "@oai", "artifact-tool", "package.json"));
  } catch {
    context.skip("delivery template or bundled artifact runtime is unavailable");
    return;
  }

  const root = await fs.mkdtemp(path.join(os.tmpdir(), "go-delivery-workbook-"));
  const promote = await fs.mkdtemp(path.join(os.tmpdir(), "go-delivery-promoted-"));
  const legacyPromote = await fs.mkdtemp(path.join(os.tmpdir(), "go-delivery-legacy-promoted-"));
  try {
    const sampleId = "bugfix_cron_001";
    const runId = "20260812T120000-a1b2c3d4";
    const runDir = path.join(root, "runs", sampleId, runId);
    const state = path.join(root, ".factory", "samples", sampleId);
    const protectedRoot = path.join(state, "protected");
    const output = path.join(root, ".factory", "internal-delivery-workbooks");
    const render = path.join(root, "render");
    const templateCopy = path.join(promote, templateName);
    await fs.mkdir(runDir, { recursive: true });
    await fs.mkdir(protectedRoot, { recursive: true });
    const setupRoot = path.join(root, "samples", sampleId);
    await fs.mkdir(setupRoot, { recursive: true });
    await fs.writeFile(
      path.join(setupRoot, "setup.sh"),
      "#!/usr/bin/env bash\n"
        + "git clone https://github.com/robfig/cron \"$1\"\n"
        + "git -C \"$1\" checkout a851620020ce7990c509860980ad15c38ec2060b\n",
      "utf8",
    );
    const userTemplateBefore = await fileDigest(template);
    const artifact = await loadArtifactTool();
    const { FileBlob, SpreadsheetFile } = artifact;
    const sourceWorkbook = await SpreadsheetFile.importXlsx(await FileBlob.load(template));
    const sourceSheet = sourceWorkbook.worksheets.getItem("Goleta 生产数据");
    const sourceRows = sourceSheet.getUsedRange(true)?.values ?? [];
    if (sourceRows.length > 1) {
      sourceSheet.getRange(`A2:R${sourceRows.length}`).clear({ applyTo: "contents" });
    }
    const cleanTemplate = await SpreadsheetFile.exportXlsx(sourceWorkbook);
    await cleanTemplate.save(templateCopy);
    const templateBefore = await fileDigest(templateCopy);
    const originalWorkbook = await SpreadsheetFile.importXlsx(await FileBlob.load(templateCopy));
    const originalSheet = originalWorkbook.worksheets.getItem("Goleta 生产数据");
    const originalRows = originalSheet.getRange("A1:R21").values;
    const originalNonemptyRows = originalRows
      .map((row, index) => ({ row: index + 1, populated: row.some((value) => value !== null && value !== undefined && value !== "") }))
      .filter((item) => item.populated)
      .map((item) => item.row);
    assert.deepEqual(originalNonemptyRows, [1]);
    assert.equal(originalSheet.tables.items.length, 0);
    const originalStructure = await xlsxStructure(templateCopy);
    assert.deepEqual(originalStructure, { tableParts: [], autoFilterCount: 0 });
    const originalBlankRow = originalSheet.getRange("A2:R2").values[0];
    assert.equal(originalBlankRow.every((value) => value === null || value === undefined || value === ""), true);
    const originalStyles = {};
    for (const cell of ["A2", "D2", "J2", "R2"]) {
      originalStyles[cell] = await computedStyleAt(originalWorkbook, cell);
    }
    await fs.rm(`${templateCopy}.inspect.ndjson`, { force: true });

    const provenance = {
      schema_version: 2,
      upstream_repo: "https://github.com/robfig/cron",
      base_commit: "a851620020ce7990c509860980ad15c38ec2060b",
      fix_commit: "0f01e6b177f4bd77ee0d887fe74ac66da30a6e00",
    };
    const manifest = {
      sample_id: sampleId,
      bug_id: "0f01e6b1",
      task_type: "bugfix",
      bug_category: "other",
      source: {
        upstream_repo: provenance.upstream_repo,
        base_commit: provenance.base_commit,
        fix_commit: provenance.fix_commit,
      },
      go_version: { toolchain: "1.22.12", go_mod: "1.12", gotooolchain: "local" },
      reproduction: {
        repeat: 20,
        verify_cmds: ["go test . -run '^TestActivation$' -count=1"],
        unit_test_cmds: ["go test . -run '^TestRange$' -count=1"],
        integration_test_cmds: ["go test . -run '^TestNext$' -count=1"],
        regression_cmds: ["go test ./... -count=1"],
      },
      user_query: "修复日期步长通配符与星期组合时的调度语义。",
      gold_root_cause: { file: "parser.go", symbol: "getRange", mechanism: "getRange 步长通配符被误标为纯通配符。" },
      success_criteria: ["目标测试、单元测试、集成测试和全量回归均通过。"],
      runner: { type: "docker", image: "golang:1.22.12", network: "none" },
      generator: { model: "model_hub/glm-52-coding" },
    };
    const run = {
      sample_id: sampleId,
      run_id: runId,
      input_manifest_sha256: digest(canonicalJson(manifest)),
      isolation: { codex_version: "codex-cli 0.147.0" },
    };
    const calibration = {
      before_attempted: 20,
      before_failed: 20,
      before_always_red: true,
      before: [{
        iteration: 1,
        commands_passed: false,
        commands: [{
          command: "go test . -run '^TestActivation$' -count=1",
          returncode: 1,
          stdout: "--- FAIL: TestActivation (0.00s)\n    parser_test.go:42: unexpected schedule\nFAIL\nFAIL\tgithub.com/robfig/cron/v3\t0.011s\nFAIL\n",
          stderr: "",
          timed_out: false,
        }],
      }],
      after_attempted: 20,
      after_passed: 20,
      after_always_green: true,
      oracle_unit_passed: true,
      oracle_integration_passed: true,
      repro_determinism: "deterministic",
    };
    const verify = {
      target_attempted: 20,
      target_passed_count: 20,
      target_failed_count: 0,
      target_passed: true,
      unit_tests_passed: true,
      integration_tests_passed: true,
      regression_passed: true,
      target: [{
        command: "go test . -run '^TestActivation$' -count=1",
        returncode: 0,
        stdout: "ok  \tgithub.com/robfig/cron/v3\t0.012s\n",
        stderr: "",
        timed_out: false,
      }],
      regression: [{
        command: "go test ./... -count=1",
        returncode: 0,
        stdout: "ok  \tgithub.com/robfig/cron/v3\t0.034s\n",
        stderr: "",
        timed_out: false,
      }],
    };
    const prepared = { source_provenance: provenance };
    const sessionId = "019ff410-fb7f-7830-8742-562873ea0081";
    const trajectory = `${JSON.stringify({ type: "session_meta", payload: { session_id: sessionId, id: sessionId } })}\n${JSON.stringify({ type: "event_msg", payload: { type: "task_started" } })}\n`;
    const events = `${JSON.stringify({ type: "thread.started", thread_id: sessionId })}\n${JSON.stringify({ type: "turn.completed" })}\n`;
    await writeJson(path.join(state, "manifest.json"), manifest);
    await writeJson(path.join(runDir, "run.json"), run);
    await writeJson(path.join(runDir, "verify.json"), verify);
    await writeJson(path.join(state, "calibration.json"), calibration);
    await writeJson(path.join(state, "prepared.json"), prepared);
    await fs.writeFile(path.join(runDir, "trajectory.jsonl"), trajectory, "utf8");
    await fs.writeFile(path.join(runDir, "codex-events.jsonl"), events, "utf8");
    const trajectoryStats = await fs.stat(path.join(runDir, "trajectory.jsonl"));
    await writeJson(path.join(runDir, "session-rollout-binding.json"), {
      schema_version: 1,
      sample_run: runId,
      session_id: sessionId,
      stdout_thread_id: sessionId,
      source_relative_to_codex_home: `sessions/2026/08/12/rollout-fixture-${sessionId}.jsonl`,
      source_bytes: trajectoryStats.size,
      source_sha256: await fileDigest(path.join(runDir, "trajectory.jsonl")),
      trajectory_bytes: trajectoryStats.size,
      trajectory_sha256: await fileDigest(path.join(runDir, "trajectory.jsonl")),
      events_sha256: await fileDigest(path.join(runDir, "codex-events.jsonl")),
      copied_byte_for_byte: true,
    });
    for (const filename of ["source-import.json", "upstream-attestation.json", "test-provenance.json"]) {
      await writeJson(path.join(protectedRoot, filename), { fixture: filename });
    }
    const bindings = {
      trajectory_sha256: await fileDigest(path.join(runDir, "trajectory.jsonl")),
      codex_events_sha256: await fileDigest(path.join(runDir, "codex-events.jsonl")),
      session_rollout_binding_sha256: await fileDigest(path.join(runDir, "session-rollout-binding.json")),
      run_sha256: await fileDigest(path.join(runDir, "run.json")),
      verify_sha256: await fileDigest(path.join(runDir, "verify.json")),
      calibration_sha256: await fileDigest(path.join(state, "calibration.json")),
      prepared_sha256: await fileDigest(path.join(state, "prepared.json")),
      source_import_sha256: await fileDigest(path.join(protectedRoot, "source-import.json")),
      upstream_attestation_sha256: await fileDigest(path.join(protectedRoot, "upstream-attestation.json")),
      test_provenance_sha256: await fileDigest(path.join(protectedRoot, "test-provenance.json")),
    };
    await writeJson(path.join(runDir, "trajectory-audit.json"), {
      sample_id: sampleId,
      run_id: runId,
      hard_pass: true,
      artifact_bindings: bindings,
    });
    const checks = Object.fromEntries([
      "manifest_valid", "production_source_attested", "task_input_bound_to_manifest",
      "trajectory_mechanical_hard_pass", "controller_review_bound_to_current_artifacts",
      "controller_derived_trajectory_high", "controller_semantic_accept",
      "target_green_twenty_plus", "verification_unit_passed",
      "verification_integration_passed", "regression_passed",
    ].map((key) => [key, true]));
    const gate = { sample_id: sampleId, run_id: runId, decision: "accepted", checks, source_attestation_errors: [] };
    await writeJson(path.join(runDir, "gate.json"), gate);
    const exportPath = path.join(runDir, "export.json");
    const exportRecord = {
      visibility: "internal-audit-only",
      sample_id: sampleId,
      bug_id: manifest.bug_id,
      task_type: manifest.task_type,
      bug_category: manifest.bug_category,
      go_version: manifest.go_version,
      repro_determinism: "deterministic",
      user_query: "修复日期步长通配符与星期组合时的调度语义。",
      trajectory: { events: [] },
      verify_cmds: manifest.reproduction.verify_cmds,
      source_provenance: provenance,
      gold_root_cause: { file: "parser.go", symbol: "getRange", mechanism: "getRange 步长通配符被误标为纯通配符。" },
      gold_patch: "fixture",
      success_criteria: ["目标测试、单元测试、集成测试和全量回归均通过。"],
      verify_result: verify,
      harness: { name: "go-data-factory" },
      generator_model: manifest.generator.model,
      gate,
      delivery_status: "accepted",
      output_bucket: "confirmed",
    };
    await writeJson(exportPath, exportRecord);

    const runInternalBuilder = (extra = []) => spawnSync(process.execPath, [
      builder,
      "--root", root,
      "--runs", path.join(root, "runs"),
      "--output", output,
      "--template", templateCopy,
      "--publication-remote", publicationRemote,
      ...extra,
    ], {
      cwd: repoRoot,
      env: { ...process.env, GO_FACTORY_NODE_MODULES: nodeModules },
      encoding: "utf8",
      maxBuffer: 10 * 1024 * 1024,
    });

    await context.test("missing publication push receipt is rejected", () => {
      const missingReceipt = runInternalBuilder();
      assert.notEqual(missingReceipt.status, 0);
      assert.match(missingReceipt.stderr, /publication-push-receipt\.json 不存在/);
    });

    const commitSha = "1".repeat(40);
    const treeSha = "2".repeat(40);
    const sourceManifestSha256 = "3".repeat(64);
    const receiptPath = path.join(
      root,
      ".factory",
      "publications",
      sampleId,
      runId,
      "publication-push-receipt.json",
    );
    const publicationReceipt = {
      schema_version: 1,
      flow: "publication",
      stage: "publication-push",
      owner: "script",
      status: "completed",
      started_at: "2026-08-12T04:00:00.000Z",
      updated_at: "2026-08-12T04:00:02.000Z",
      finished_at: "2026-08-12T04:00:02.000Z",
      sample_id: sampleId,
      run_id: runId,
      decision: "published",
      remote: publicationRemote,
      branch: sampleId,
      ref: `refs/heads/${sampleId}`,
      commit_sha: commitSha,
      tree_sha: treeSha,
      commit_parent_count: 0,
      source_manifest_sha256: sourceManifestSha256,
      remote_manifest_sha256: sourceManifestSha256,
      prepare_receipt_sha256: "4".repeat(64),
      push_intent_sha256: "5".repeat(64),
      remote_verified: true,
      remote_scan_hard_pass: true,
      remote_file_count: 16,
      push_mode: "create-only-force-with-lease-empty",
    };
    await writeJson(receiptPath, publicationReceipt);
    const publishedSummary = {
      remote: publicationRemote,
      branch: sampleId,
      ref: `refs/heads/${sampleId}`,
      commit_sha: commitSha,
      tree_sha: treeSha,
      source_manifest_sha256: sourceManifestSha256,
      push_receipt_sha256: await fileDigest(receiptPath),
    };
    exportRecord.publication = { ...publishedSummary, commit_sha: "f".repeat(40) };
    await writeJson(exportPath, exportRecord);
    await context.test("drifted receipt and export publication binding is rejected", () => {
      const driftedReceipt = runInternalBuilder();
      assert.notEqual(driftedReceipt.status, 0);
      assert.match(driftedReceipt.stderr, /export\.publication 的发布摘要绑定漂移/);
    });

    exportRecord.publication = publishedSummary;
    await writeJson(exportPath, exportRecord);

    const directBefore = structuredClone(calibration.before[0].commands[0]);
    const directAfter = structuredClone(verify.target[0]);
    const persistRepresentativeEvidence = async () => {
      await writeJson(path.join(state, "calibration.json"), calibration);
      await writeJson(path.join(runDir, "verify.json"), verify);
      const currentAudit = JSON.parse(await fs.readFile(path.join(runDir, "trajectory-audit.json"), "utf8"));
      currentAudit.artifact_bindings.calibration_sha256 = await fileDigest(path.join(state, "calibration.json"));
      currentAudit.artifact_bindings.verify_sha256 = await fileDigest(path.join(runDir, "verify.json"));
      await writeJson(path.join(runDir, "trajectory-audit.json"), currentAudit);
    };
    const focusedCommand = manifest.reproduction.verify_cmds[0];
    const beforeNonce = "a".repeat(64);
    const afterNonce = "b".repeat(64);

    await context.test("different valid batch nonces keep the same focused command identity", async () => {
      calibration.before[0].commands[0] = batchRepresentativeForFixture(
        directBefore, focusedCommand, manifest.reproduction.repeat, beforeNonce,
      );
      verify.target[0] = batchRepresentativeForFixture(
        directAfter, focusedCommand, manifest.reproduction.repeat, afterNonce,
      );
      await persistRepresentativeEvidence();
      const result = runInternalBuilder();
      assert.equal(result.status, 0, result.stderr || result.stdout);
    });

    await context.test("strictly validated direct and batch records share focused command identity", async () => {
      calibration.before[0].commands[0] = directBefore;
      verify.target[0] = batchRepresentativeForFixture(
        directAfter, focusedCommand, manifest.reproduction.repeat, afterNonce,
      );
      await persistRepresentativeEvidence();
      const result = runInternalBuilder();
      assert.equal(result.status, 0, result.stderr || result.stdout);
    });

    await context.test("different underlying focused command is rejected despite valid batch shape", async () => {
      calibration.before[0].commands[0] = batchRepresentativeForFixture(
        directBefore, focusedCommand, manifest.reproduction.repeat, beforeNonce,
      );
      verify.target[0] = batchRepresentativeForFixture(
        directAfter,
        "go test . -run '^TestDifferentTarget$' -count=1",
        manifest.reproduction.repeat,
        afterNonce,
      );
      await persistRepresentativeEvidence();
      const result = runInternalBuilder();
      assert.notEqual(result.status, 0);
      assert.match(result.stderr, /批量包装未绑定 manifest focused 命令/);
    });

    await context.test("forged boundary nonce is rejected", async () => {
      verify.target[0] = batchRepresentativeForFixture(
        directAfter, focusedCommand, manifest.reproduction.repeat, afterNonce,
      );
      verify.target[0].batch_boundary_nonce = "c".repeat(64);
      await persistRepresentativeEvidence();
      const result = runInternalBuilder();
      assert.notEqual(result.status, 0);
      assert.match(result.stderr, /批量包装未绑定 manifest focused 命令和边界 nonce/);
    });

    calibration.before[0].commands[0] = directBefore;
    verify.target[0] = directAfter;
    await persistRepresentativeEvidence();

    const externalSamples = path.join(root, "external-sample-definitions");
    await fs.rename(path.join(root, "samples"), externalSamples);
    try {
      await context.test("explicit external sample definitions root is used for setup validation", () => {
        const externalSetup = runInternalBuilder(["--samples", externalSamples]);
        assert.equal(externalSetup.status, 0, externalSetup.stderr || externalSetup.stdout);
      });
    } finally {
      await fs.rename(externalSamples, path.join(root, "samples"));
    }

    const explicitMissingSamples = path.join(root, "missing-sample-definitions");
    await context.test("explicit missing sample root cannot fall back to project samples", () => {
      const missingExternalRoot = runInternalBuilder(["--samples", explicitMissingSamples]);
      assert.notEqual(missingExternalRoot.status, 0);
      assert.match(missingExternalRoot.stderr, /对应的 setup\.sh 不存在/);
      assert.match(missingExternalRoot.stderr, /missing-sample-definitions/);
    });

    const directoryLinkType = process.platform === "win32" ? "junction" : "dir";
    await context.test("explicit sample root link is rejected before setup validation", async (child) => {
      const linkedSamples = path.join(root, "linked-sample-definitions");
      try {
        await fs.symlink(path.join(root, "samples"), linkedSamples, directoryLinkType);
      } catch (error) {
        if (["EPERM", "EACCES", "ENOTSUP"].includes(error?.code)) {
          child.skip(`cannot create directory link on this host: ${error.code}`);
          return;
        }
        throw error;
      }
      try {
        const result = runInternalBuilder(["--samples", linkedSamples]);
        assert.notEqual(result.status, 0);
        assert.match(result.stderr, /样本定义根.*(?:符号链接|reparse point)/);
      } finally {
        await fs.rm(linkedSamples, { force: true });
      }
    });

    await context.test("link in the explicit sample root ancestor chain is rejected", async (child) => {
      const linkedParent = path.join(root, "linked-sample-parent");
      try {
        await fs.symlink(root, linkedParent, directoryLinkType);
      } catch (error) {
        if (["EPERM", "EACCES", "ENOTSUP"].includes(error?.code)) {
          child.skip(`cannot create directory link on this host: ${error.code}`);
          return;
        }
        throw error;
      }
      try {
        const result = runInternalBuilder(["--samples", path.join(linkedParent, "samples")]);
        assert.notEqual(result.status, 0);
        assert.match(result.stderr, /样本定义根.*(?:符号链接|reparse point)/);
      } finally {
        await fs.rm(linkedParent, { force: true });
      }
    });

    await context.test("sample id directory link is rejected", async (child) => {
      const realSampleDirectory = path.join(root, "samples", `${sampleId}.real`);
      await fs.rename(setupRoot, realSampleDirectory);
      let linked = false;
      try {
        try {
          await fs.symlink(realSampleDirectory, setupRoot, directoryLinkType);
          linked = true;
        } catch (error) {
          if (["EPERM", "EACCES", "ENOTSUP"].includes(error?.code)) {
            child.skip(`cannot create directory link on this host: ${error.code}`);
            return;
          }
          throw error;
        }
        const result = runInternalBuilder();
        assert.notEqual(result.status, 0);
        assert.match(result.stderr, /样本定义目录.*(?:符号链接|reparse point)/);
      } finally {
        if (linked) await fs.rm(setupRoot, { force: true });
        await fs.rename(realSampleDirectory, setupRoot);
      }
    });

    await context.test("setup script link is rejected", async (child) => {
      const setupPath = path.join(setupRoot, "setup.sh");
      const realSetupPath = path.join(setupRoot, "setup.sh.real");
      const junctionTarget = path.join(setupRoot, "setup-junction-target");
      await fs.rename(setupPath, realSetupPath);
      let linked = false;
      try {
        try {
          await fs.symlink(realSetupPath, setupPath, "file");
          linked = true;
        } catch (error) {
          if (!["EPERM", "EACCES", "ENOTSUP"].includes(error?.code)) throw error;
          try {
            await fs.mkdir(junctionTarget);
            await fs.symlink(junctionTarget, setupPath, directoryLinkType);
            linked = true;
          } catch (junctionError) {
            if (!["EPERM", "EACCES", "ENOTSUP"].includes(junctionError?.code)) {
              throw junctionError;
            }
            child.skip(`cannot create a setup path link on this host: ${junctionError.code}`);
            return;
          }
        }
        const result = runInternalBuilder();
        assert.notEqual(result.status, 0);
        assert.match(result.stderr, /setup\.sh.*(?:符号链接|reparse point)/);
      } finally {
        if (linked) await fs.rm(setupPath, { force: true });
        await fs.rm(junctionTarget, { recursive: true, force: true });
        await fs.rename(realSetupPath, setupPath);
      }
    });

    const setupPath = path.join(setupRoot, "setup.sh");
    const hiddenSetupPath = path.join(setupRoot, "setup.sh.hidden");
    await fs.rename(setupPath, hiddenSetupPath);
    try {
      await context.test("missing sample setup script is rejected", () => {
        const missingSetup = runInternalBuilder();
        assert.notEqual(missingSetup.status, 0);
        assert.match(missingSetup.stderr, /对应的 setup\.sh 不存在/);
      });
    } finally {
      await fs.rename(hiddenSetupPath, setupPath);
    }

    const rejectedRun = path.join(root, "runs", "rejected_fixture_001", "run-rejected");
    await fs.mkdir(rejectedRun, { recursive: true });
    await fs.writeFile(
      path.join(rejectedRun, "trajectory.jsonl"),
      `${JSON.stringify({ type: "thread.started", thread_id: "rejected-must-not-ship" })}\n`,
      "utf8",
    );
    await writeJson(path.join(rejectedRun, "gate.json"), {
      sample_id: "rejected_fixture_001",
      run_id: "run-rejected",
      decision: "rejected",
    });

    const result = runInternalBuilder([
      "--render-dir", render,
      "--promote",
      "--promote-output-dir", promote,
    ]);
    assert.equal(result.status, 0, result.stderr || result.stdout);
    const summary = JSON.parse(result.stdout.trim().split(/\r?\n/).at(-1));
    assert.equal(summary.promotion.output_dir, promote);
    assert.equal(summary.promotion.replaced_existing_bundle, true);
    assert.equal(summary.promotion.rejected_or_internal_records_written, false);

    const trajectoryName = `${sampleId}_${runId}_trajectory.jsonl`;
    assert.deepEqual((await fs.readdir(output)).sort(), [
      "审核通过.xlsx",
      "表格生成记录.json",
      trajectoryName,
    ].sort());
    assert.deepEqual((await fs.readdir(promote)).sort(), [templateName, trajectoryName].sort());
    assert.equal((await fs.readdir(promote)).some((name) => name.includes("rejected")), false);
    assert.equal(await fileDigest(path.join(promote, trajectoryName)), bindings.trajectory_sha256);
    assert.deepEqual(await fs.readFile(path.join(promote, trajectoryName)), await fs.readFile(path.join(runDir, "trajectory.jsonl")));

    const workbook = await SpreadsheetFile.importXlsx(await FileBlob.load(path.join(promote, templateName)));
    const sheet = workbook.worksheets.getItem("Goleta 生产数据");
    const values = sheet.getRange("A1:R2").values;
    assert.deepEqual(values[0], [
      "Sample_id", "Bug_id", "session_id", "Task_type", "Bug_category", "repo + setup",
      "唯一性判断", "go_version", "repro_determinism", "user_query", "trajectory", "verify_cmds",
      "gold_root_cause", "gold_patch", "success_criteria", "verify_result", "harness", "generator_model",
    ]);
    assert.equal(values.every((row) => row.length === 18), true);
    assert.equal(values[1][0], sampleId);
    assert.equal(values[1][1], provenance.base_commit.slice(0, 8));
    assert.equal(values[1][2], "019ff410-fb7f-7830-8742-562873ea0081");
    assert.equal(
      values[1][5],
      `${provenance.upstream_repo}/commit/${provenance.base_commit}；bash samples/${sampleId}/setup.sh /tmp/${sampleId}`,
    );
    assert.equal(values[1][6], "通过");
    assert.equal(values[1][7], "1.22.12");
    assert.equal(values[1][9], manifest.user_query);
    assert.equal(values[1][10], trajectoryName);
    assert.equal(path.basename(values[1][10]), values[1][10]);
    assert.equal(
      values[1][11],
      `git clone --branch ${sampleId} --single-branch ${publicationRemote} /tmp/${sampleId}`
        + ` && cd /tmp/${sampleId}`
        + ` && go test -race . -run '^TestActivation$' -count=20`
        + ` && go test -race ./... -count=1`,
    );
    assert.equal(
      values[1][12],
      "parser.go 的 getRange：步长通配符被误标为纯通配符。",
    );
    assert.equal(values[1][13], `${provenance.upstream_repo}/commit/${provenance.fix_commit}`);
    assert.equal(values[1][14], "目标验证和回归验证通过");
    assert.equal(
      values[1][15],
      "Before:\n--- FAIL: TestActivation (0.00s)\n    parser_test.go:42: unexpected schedule\nFAIL\nFAIL\tgithub.com/robfig/cron/v3\t0.011s\nFAIL\nAfter:\nok  \tgithub.com/robfig/cron/v3\t0.012s",
    );
    assert.equal(values[1][16], "codex-cli 0.147.0");
    assert.equal(values[1][17], "model_hub/glm-52-coding");
    assert.equal(sheet.getRange("D2").dataValidation?.rule?.type, "list");
    assert.equal(sheet.getRange("E2").dataValidation?.rule?.type, "list");
    assert.deepEqual(sheet.getRange("E2").dataValidation?.rule?.values, [
      "concurrency", "nil", "slice", "error", "context", "defer", "other",
    ]);
    assert.equal(sheet.getRange("I2").dataValidation?.rule?.type, "list");
    assert.equal(await fileDigest(path.join(output, values[1][10])), bindings.trajectory_sha256);
    assert.equal(sheet.tables.items.length, 0);
    assert.deepEqual(await xlsxStructure(path.join(promote, templateName)), originalStructure);
    for (const column of ["A", "D", "J", "R"]) {
      const expectedStyle = originalStyles[`${column}2`];
      if (expectedStyle !== null) {
        assert.deepEqual(await computedStyleAt(workbook, `${column}2`), expectedStyle);
      }
    }
    assert.equal(sheet.getRange("A2").format.rowHeight, originalSheet.getRange("A2").format.rowHeight);
    assert.equal(summary.confirmed.verification.template_mode, "blank-row-2");
    assert.equal(summary.confirmed.verification.template_example_preserved, false);

    assert.ok(summary.promotion.backup);
    assert.equal(await fileDigest(path.join(summary.promotion.backup, templateName)), templateBefore);
    assert.equal(await fileDigest(template), userTemplateBefore);
    await fs.access(path.join(render, "审核通过.png"));

    const writeRebuildAttestations = async (
      rebuildSetup = null,
      rebuildFiles = null,
      receiptManifestSha = digest(canonicalJson(manifest)),
    ) => {
      const exportRecordPath = path.join(runDir, "export.json");
      const evidenceDirectory = path.join(
        root, ".factory", "internal-delivery-evidence", "confirmed", sampleId, runId,
      );
      await fs.mkdir(evidenceDirectory, { recursive: true });
      await fs.copyFile(exportRecordPath, path.join(evidenceDirectory, "export.json"));
      const indexedExport = {
        name: "export.json",
        size: (await fs.stat(exportRecordPath)).size,
        sha256: await fileDigest(exportRecordPath),
      };
      const evidenceIndexPath = path.join(evidenceDirectory, "evidence-index.json");
      await writeJson(evidenceIndexPath, {
        schema_version: 1,
        visibility: "internal-audit-only",
        sample_id: sampleId,
        run_id: runId,
        created_at: "2026-08-12T12:01:00.000Z",
        files: [indexedExport],
      });
      const formalWorkbook = path.join(promote, templateName);
      const workbookRecord = {
        name: templateName,
        size: (await fs.stat(formalWorkbook)).size,
        sha256: await fileDigest(formalWorkbook),
      };
      const headerObject = Object.fromEntries(
        HEADERS_FOR_FIXTURE.map((value, index) => [String.fromCharCode(65 + index), value]),
      );
      const formalReceiptPath = path.join(runDir, "formal-export-receipt.json");
      await writeJson(formalReceiptPath, {
        schema_version: 1,
        flow: "pipeline",
        stage: "export",
        owner: "script",
        status: "completed",
        started_at: "2026-08-12T12:02:00.000Z",
        updated_at: "2026-08-12T12:02:01.000Z",
        finished_at: "2026-08-12T12:02:01.000Z",
        sample_id: sampleId,
        run_id: runId,
        manifest_sha256: receiptManifestSha,
        export_sha256: await fileDigest(exportRecordPath),
        evidence_index_sha256: await fileDigest(evidenceIndexPath),
        publication_push_receipt_sha256: await fileDigest(receiptPath),
        delivery_rebuild_setup: rebuildSetup,
        formal_delivery: {
          output_dir: promote,
          workbook: workbookRecord,
          trajectory: {
            name: trajectoryName,
            size: (await fs.stat(path.join(promote, trajectoryName))).size,
            sha256: await fileDigest(path.join(promote, trajectoryName)),
          },
          file_manifest: [workbookRecord],
          workbook_verification: {
            headers_sha256: digest(canonicalJson(headerObject)),
            matching_rows: 1,
          },
        },
      });
      const preservedPaths = [exportRecordPath, formalReceiptPath, evidenceIndexPath];
      if (rebuildSetup) preservedPaths.push(
        rebuildFiles?.setup,
        rebuildFiles?.receipt,
      );
      const preservedEvidence = [];
      for (const target of preservedPaths) {
        preservedEvidence.push({
          path: target,
          size: (await fs.stat(target)).size,
          sha256: await fileDigest(target),
        });
      }
      const cleanupReceiptPath = path.join(
        root, ".factory", "cleanup-receipts", sampleId, runId, "cleanup-receipt.json",
      );
      await writeJson(cleanupReceiptPath, {
        schema_version: 1,
        flow: "maintenance",
        stage: "post-delivery-cleanup",
        owner: "script",
        status: "completed",
        started_at: "2026-08-12T12:03:00.000Z",
        updated_at: "2026-08-12T12:03:01.000Z",
        finished_at: "2026-08-12T12:03:01.000Z",
        sample_id: sampleId,
        run_id: runId,
        manifest_sha256: receiptManifestSha,
        preflight: {
          gate_sha256: await fileDigest(path.join(runDir, "gate.json")),
          publication_push_receipt_sha256: await fileDigest(receiptPath),
          export_sha256: await fileDigest(exportRecordPath),
          formal_export: { receipt_sha256: await fileDigest(formalReceiptPath) },
        },
        preserved_evidence: preservedEvidence,
        targets: [{ path: "deleted", after: { exists: false } }],
        bytes_reclaimed: 1,
        files_removed: 1,
      });
      return { cleanupReceiptPath, formalReceiptPath, evidenceIndexPath };
    };

    await context.test("archived setup survives post-delivery cleanup and is fail-closed", async () => {
      const archiveRoot = path.join(
        root, ".factory", "delivery-rebuild-inputs", sampleId, runId,
      );
      await fs.mkdir(archiveRoot, { recursive: true });
      const archivedSetup = path.join(archiveRoot, "setup.sh");
      const archivedReceipt = path.join(archiveRoot, "setup-receipt.json");
      await fs.copyFile(setupPath, archivedSetup);
      await writeJson(archivedReceipt, {
        schema_version: 1,
        sample_id: sampleId,
        run_id: runId,
        manifest_sha256: digest(canonicalJson(manifest)),
        definition_manifest_sha256: digest(canonicalJson(manifest)),
        upstream_repo: provenance.upstream_repo,
        base_commit: provenance.base_commit,
        setup_file: "setup.sh",
        setup_size: (await fs.stat(archivedSetup)).size,
        setup_sha256: await fileDigest(archivedSetup),
        created_at: "2026-08-12T12:00:00.000Z",
      });
      const rebuildSetup = {
        // Portable archive identity must survive WSL Python -> Windows Node.
        archive_id: `${sampleId}/${runId}`,
        setup_file: "setup.sh",
        setup_size: (await fs.stat(archivedSetup)).size,
        setup_sha256: await fileDigest(archivedSetup),
        receipt_file: "setup-receipt.json",
        receipt_sha256: await fileDigest(archivedReceipt),
      };
      exportRecord.delivery_rebuild_setup = rebuildSetup;
      await writeJson(exportPath, exportRecord);
      await writeRebuildAttestations(rebuildSetup, {
        setup: archivedSetup,
        receipt: archivedReceipt,
      });
      const liveSetupBytes = await fs.readFile(setupPath);
      await fs.rm(setupPath);
      try {
        const archivedResult = runInternalBuilder();
        assert.equal(archivedResult.status, 0, archivedResult.stderr || archivedResult.stdout);
        await fs.appendFile(archivedSetup, "# drift\n", "utf8");
        const drifted = runInternalBuilder();
        assert.notEqual(drifted.status, 0);
        assert.match(drifted.stderr, /setup.*(?:绑定无效|档案)/);
      } finally {
        await fs.writeFile(setupPath, liveSetupBytes);
      }
      delete exportRecord.delivery_rebuild_setup;
      await writeJson(exportPath, exportRecord);
      await fs.rm(archiveRoot, { recursive: true, force: true });
    });

    await context.test("legacy cleaned sample rebuilds only from attested prior workbook row", async () => {
      const originalRun = structuredClone(run);
      const originalPrepared = structuredClone(prepared);
      const originalBindings = structuredClone(bindings);
      const frozenManifestSha = "9".repeat(64);
      const preparationSha = "8".repeat(64);
      run.input_manifest_sha256 = frozenManifestSha;
      run.preparation_sha256 = preparationSha;
      prepared.preparation_sha256 = preparationSha;
      await writeJson(path.join(runDir, "run.json"), run);
      await writeJson(path.join(state, "prepared.json"), prepared);
      bindings.run_sha256 = await fileDigest(path.join(runDir, "run.json"));
      bindings.prepared_sha256 = await fileDigest(path.join(state, "prepared.json"));
      await writeJson(path.join(runDir, "trajectory-audit.json"), {
        sample_id: sampleId,
        run_id: runId,
        hard_pass: true,
        artifact_bindings: bindings,
      });
      const attestations = await writeRebuildAttestations(
        null, null, frozenManifestSha,
      );
      const liveSetupBytes = await fs.readFile(setupPath);
      await fs.rm(setupPath);
      try {
        const legacyCleaned = runInternalBuilder([
          "--attested-workbook", path.join(promote, templateName),
        ]);
        assert.equal(legacyCleaned.status, 0, legacyCleaned.stderr || legacyCleaned.stdout);
        await fs.rm(attestations.cleanupReceiptPath);
        const withoutCleanup = runInternalBuilder([
          "--attested-workbook", path.join(promote, templateName),
        ]);
        assert.notEqual(withoutCleanup.status, 0);
        assert.match(withoutCleanup.stderr, /setup\.sh 不存在.*cleanup receipt/);
      } finally {
        await fs.writeFile(setupPath, liveSetupBytes);
        await writeJson(path.join(runDir, "run.json"), originalRun);
        await writeJson(path.join(state, "prepared.json"), originalPrepared);
        await writeJson(path.join(runDir, "trajectory-audit.json"), {
          sample_id: sampleId,
          run_id: runId,
          hard_pass: true,
          artifact_bindings: originalBindings,
        });
      }
    });

    const rerun = spawnSync(process.execPath, [
      builder,
      "--root", root,
      "--runs", path.join(root, "runs"),
      "--output", output,
      "--template", path.join(promote, templateName),
      "--publication-remote", publicationRemote,
      "--promote",
      "--promote-output-dir", promote,
    ], {
      cwd: repoRoot,
      env: { ...process.env, GO_FACTORY_NODE_MODULES: nodeModules },
      encoding: "utf8",
      maxBuffer: 10 * 1024 * 1024,
    });
    assert.equal(rerun.status, 0, rerun.stderr || rerun.stdout);
    const rerunSummary = JSON.parse(rerun.stdout.trim().split(/\r?\n/).at(-1));
    assert.equal(rerunSummary.confirmed.appended_count, 0);
    assert.deepEqual((await fs.readdir(promote)).sort(), [templateName, trajectoryName].sort());
    const rerunWorkbook = await SpreadsheetFile.importXlsx(await FileBlob.load(path.join(promote, templateName)));
    const rerunValues = rerunWorkbook.worksheets.getItem("Goleta 生产数据").getRange("A1:R3").values;
    assert.equal(rerunValues.filter((row) => row?.[0] === sampleId).length, 1);

    const legacyTemplateDir = path.join(root, "legacy-template");
    const legacyTemplate = path.join(legacyTemplateDir, templateName);
    await fs.mkdir(legacyTemplateDir, { recursive: true });
    const legacyWorkbook = await SpreadsheetFile.importXlsx(
      await FileBlob.load(path.join(summary.promotion.backup, templateName)),
    );
    const legacySheet = legacyWorkbook.worksheets.getItem("Goleta 生产数据");
    const legacyExample = Array(18).fill("");
    legacyExample[0] = "bugfix_example_001";
    legacyExample[3] = "bugfix";
    legacyExample[10] = "trajectory.jsonl";
    legacySheet.getRange("A2:R2").values = [legacyExample];
    await (await SpreadsheetFile.exportXlsx(legacyWorkbook)).save(legacyTemplate);

    const legacyOutput = path.join(root, "legacy-output");
    const legacyResult = spawnSync(process.execPath, [
      builder,
      "--root", root,
      "--runs", path.join(root, "runs"),
      "--output", legacyOutput,
      "--template", legacyTemplate,
      "--publication-remote", publicationRemote,
      "--promote",
      "--promote-output-dir", legacyPromote,
    ], {
      cwd: repoRoot,
      env: { ...process.env, GO_FACTORY_NODE_MODULES: nodeModules },
      encoding: "utf8",
      maxBuffer: 10 * 1024 * 1024,
    });
    assert.equal(legacyResult.status, 0, legacyResult.stderr || legacyResult.stdout);
    const legacySummary = JSON.parse(legacyResult.stdout.trim().split(/\r?\n/).at(-1));
    assert.equal(legacySummary.confirmed.verification.template_mode, "legacy-example-row-2");
    assert.equal(legacySummary.confirmed.verification.template_example_preserved, true);
    const legacyPromotedWorkbook = await SpreadsheetFile.importXlsx(
      await FileBlob.load(path.join(legacyPromote, templateName)),
    );
    const legacyValues = legacyPromotedWorkbook.worksheets
      .getItem("Goleta 生产数据")
      .getRange("A1:R3").values;
    assert.equal(legacyValues[1][0], legacyExample[0]);
    assert.equal(legacyValues[1][3], legacyExample[3]);
    assert.equal(legacyValues[1][10], legacyExample[10]);
    assert.equal(
      legacyValues[1].every((value, index) => [0, 3, 10].includes(index) || value === null || value === ""),
      true,
    );
    assert.equal(legacyValues[2][0], sampleId);
    assert.equal(legacyValues[2][10], trajectoryName);

    const newerRejectedRun = path.join(root, "runs", sampleId, "20260812T130000-deadbeef");
    await fs.mkdir(newerRejectedRun, { recursive: true });
    await writeJson(path.join(newerRejectedRun, "gate.json"), {
      sample_id: sampleId,
      run_id: path.basename(newerRejectedRun),
      decision: "rejected",
    });
    await context.test("older accepted export is rejected after a newer run exists", () => {
      const staleAcceptedExport = runInternalBuilder();
      assert.notEqual(staleAcceptedExport.status, 0);
      assert.match(staleAcceptedExport.stderr, /不是样本 bugfix_cron_001 的 latest run/);
    });
  } finally {
    if (process.env.GO_FACTORY_KEEP_WORKBOOK_TEST_OUTPUT === "1") {
      process.stdout.write(`workbook-test-output=${root}\n`);
      process.stdout.write(`workbook-promote-output=${promote}\n`);
    } else {
      await fs.rm(root, { recursive: true, force: true });
      await fs.rm(promote, { recursive: true, force: true });
      await fs.rm(legacyPromote, { recursive: true, force: true });
    }
  }
});
