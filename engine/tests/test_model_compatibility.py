import copy
import hashlib
import json
import re
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import factory
import model_compatibility as compat


class ModelCompatibilityTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.workspace = self.root / "capsule" / "workspace"
        self.workspace.mkdir(parents=True)
        self.codex = self.root / "codex"
        self.prompt = compat.PINNED_PROMPT_PREFIX + b"\nsynthetic pinned prompt\n"
        self.binary = b"prefix" + self.prompt + b"middle" + self.prompt + b"suffix"
        self.codex.write_bytes(self.binary)
        self.codex_sha = hashlib.sha256(self.binary).hexdigest()
        self.prompt_sha = hashlib.sha256(self.prompt).hexdigest()
        self.relay_record = {"id": compat.PINNED_MODEL, "context_length": 128000}

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def patched_identity(self):
        return mock.patch.multiple(
            compat,
            PINNED_CODEX_SHA256=self.codex_sha,
            PINNED_PROMPT_BYTES=len(self.prompt),
            PINNED_PROMPT_SHA256=self.prompt_sha,
        )

    def defaults(self) -> dict:
        return {
            "codex_bin": str(self.codex),
            "codex_executable_sha256": self.codex_sha,
            "transport": "relay",
            "model": compat.PINNED_MODEL,
            "relay_provider": {
                "id": "super_relay",
                "name": "OpenAI",
                "base_url": "https://relay.invalid/v1",
                "env_key": "SUPER_RELAY_KEY",
            },
            "model_metadata_policy": {
                "source": "codex_client_compatibility_catalog",
                "probe_timeout_seconds": 20,
                "max_catalog_bytes": 8 * 1024 * 1024,
                "codex_version": compat.PINNED_CODEX_VERSION,
                "codex_sha256": self.codex_sha,
                "prompt_sha256": self.prompt_sha,
                "relay_model_record": self.relay_record,
                "relay_record_sha256": compat.fingerprint(self.relay_record),
            },
        }

    def historical_v7_evidence(
        self,
        name: str,
    ) -> tuple[dict, dict, dict, Path]:
        catalog = compat.pinned_catalog(self.codex)
        historical_instructions = (
            "Work only in the current Go project. Inspect the relevant implementation "
            "and tests, make the smallest correct change, and run the focused tests."
        )
        catalog["models"][0]["model_messages"]["instructions_template"] = (
            historical_instructions
        )
        control_root = self.root / name
        control_root.mkdir()
        catalog_path = control_root / "model-catalog.json"
        factory.write_json(catalog_path, catalog)
        provenance = compat.compatibility_provenance(
            catalog=catalog,
            relay_record=self.relay_record,
        )
        provenance.update({
            "project_instructions_derivation": (
                "controller_project_task_v7_from_pinned_fallback"
            ),
            "project_instructions_sha256": hashlib.sha256(
                historical_instructions.encode("utf-8")
            ).hexdigest(),
            "catalog_file_sha256": factory.sha256_file(catalog_path),
            "policy_sha256": factory.manifest_fingerprint(
                self.defaults()["model_metadata_policy"]
            ),
        })
        catalog_path.chmod(0o444)
        command = [
            str(factory.TASK_SANDBOX_CODEX), "debug", "models",
            "-c", f"model_catalog_json={factory.TASK_SANDBOX_MODEL_CATALOG}",
        ]
        proof = {
            **provenance,
            "source": "codex_client_compatibility_catalog",
            "passed": True,
            "command": command,
        }
        data = {"generator": {"model": compat.PINNED_MODEL}}
        run = {
            "isolation": {
                "codex_version": compat.PINNED_CODEX_VERSION,
                "codex_sha256": self.codex_sha,
                "model_catalog_path": str(catalog_path.resolve()),
                "model_catalog_sandbox_path": str(factory.TASK_SANDBOX_MODEL_CATALOG),
                "model_catalog_provenance": provenance,
            },
        }
        return data, run, proof, catalog_path

    def test_catalog_is_exact_conservative_client_behavior(self):
        with self.patched_identity():
            catalog = compat.pinned_catalog(self.codex)

        entry = catalog["models"][0]
        self.assertEqual(compat.PINNED_MODEL, entry["slug"])
        self.assertEqual([], entry["supported_reasoning_levels"])
        self.assertEqual("default", entry["shell_type"])
        self.assertEqual(["text"], entry["input_modalities"])
        self.assertEqual(128000, entry["context_window"])
        self.assertEqual(128000, entry["max_context_window"])
        self.assertFalse(entry["supports_parallel_tool_calls"])
        self.assertIsNone(entry["apply_patch_tool_type"])
        self.assertFalse(entry["supports_search_tool"])
        self.assertFalse(entry["support_verbosity"])
        self.assertEqual({"mode": "bytes", "limit": 50_000}, entry["truncation_policy"])
        instructions = entry["model_messages"]["instructions_template"]
        self.assertEqual(compat.PROJECT_INSTRUCTIONS_TEMPLATE, instructions)
        self.assertEqual(
            compat.PROJECT_INSTRUCTIONS_SHA256,
            hashlib.sha256(instructions.encode("utf-8")).hexdigest(),
        )

    def test_project_instructions_are_clean_focused_and_fail_closed(self):
        with self.patched_identity():
            instructions = compat.derive_pinned_project_instructions(self.prompt.decode())

        self.assertIsNone(
            re.search(r"\b(?:ai|agent|automation|harness|codex)\b", instructions, re.IGNORECASE)
        )
        self.assertIn("Work only in the current Go project", instructions)
        self.assertIn("Start with one targeted `rg` command that prints all relevant implementation context", instructions)
        self.assertIn("read each needed project file at most once", instructions)
        self.assertIn("Do not inventory the project or repeat unchanged content", instructions)
        self.assertIn("directory structure and tests are intentionally read-only", instructions)
        self.assertIn("one direct failing reproduction", instructions)
        self.assertIn("Absolute command rule", instructions)
        self.assertIn("never use `tail`, a pipe, output redirection, `2>&1`", instructions)
        self.assertIn("Every test invocation must be one standalone command beginning with `go test`", instructions)
        self.assertIn("Do not send any message before the final response", instructions)
        self.assertIn("Create its temporary setup in a separate command", instructions)
        self.assertIn("exactly one source edit", instructions)
        self.assertIn("one standalone `apply_patch` heredoc", instructions)
        self.assertIn("invoke `go test ./... -count=1` as another standalone tool command", instructions)
        self.assertIn("Do not send any message before the final response; call tools directly", instructions)
        self.assertNotRegex(instructions, r"(?i)\b(?:git|commit|history|branch|tag)\b")
        self.assertEqual(
            "controller_project_task_v8_from_pinned_fallback",
            compat.PROJECT_INSTRUCTIONS_DERIVATION,
        )

        with self.assertRaisesRegex(compat.CompatibilityError, "pinned prompt"):
            compat.derive_pinned_project_instructions(self.prompt.decode() + "drift")

    def test_provenance_separates_fallback_source_from_project_instructions(self):
        with self.patched_identity():
            catalog = compat.pinned_catalog(self.codex)
            provenance = compat.compatibility_provenance(
                catalog=catalog,
                relay_record=self.relay_record,
            )

        self.assertEqual(2, provenance["schema_version"])
        self.assertFalse(provenance["provider_capability_claim"])
        self.assertEqual(self.prompt_sha, provenance["prompt_sha256"])
        self.assertEqual(
            compat.PROJECT_INSTRUCTIONS_DERIVATION,
            provenance["project_instructions_derivation"],
        )
        self.assertEqual(
            compat.PROJECT_INSTRUCTIONS_SHA256,
            provenance["project_instructions_sha256"],
        )
        self.assertNotEqual(
            provenance["prompt_sha256"],
            provenance["project_instructions_sha256"],
        )

    def test_relay_transport_has_zero_client_retries(self):
        args = factory.codex_transport_args(self.defaults())
        rendered = "\n".join(args)
        self.assertIn("model_providers.super_relay.request_max_retries=0", rendered)
        self.assertIn("model_providers.super_relay.stream_max_retries=0", rendered)

    def test_catalog_materialization_is_idempotent_and_rejects_drift(self):
        defaults = self.defaults()
        with self.patched_identity():
            first = factory.materialize_client_model_catalog(defaults, self.codex, self.workspace)
            second = factory.materialize_client_model_catalog(defaults, self.codex, self.workspace)
            self.assertEqual(first, second)
            catalog_path = Path(first["catalog_path"])
            catalog_path.chmod(0o600)
            catalog_path.write_text('{"models":[]}', encoding="utf-8")
            with self.assertRaisesRegex(factory.FactoryError, "发生漂移"):
                factory.materialize_client_model_catalog(defaults, self.codex, self.workspace)

    def test_offline_gate_uses_exact_catalog_slug_without_credential(self):
        defaults = self.defaults()
        with self.patched_identity():
            material = factory.materialize_client_model_catalog(defaults, self.codex, self.workspace)
            catalog = factory.load_json(Path(material["catalog_path"]))
            rendered_entry = {**catalog["models"][0]}
            rendered_entry["base_instructions"] = rendered_entry["model_messages"]["instructions_template"]
            isolation = {
                "codex_path": str(self.codex),
                "codex_version": compat.PINNED_CODEX_VERSION,
                "model_catalog_path": material["catalog_path"],
                "model_catalog_provenance": material["provenance"],
                "cache_root": str(self.root / "cache"),
                "workspace_host": str(self.workspace),
            }
            Path(isolation["cache_root"]).mkdir()
            probe = {
                "returncode": 0,
                "stdout": json.dumps({"models": [rendered_entry]}, ensure_ascii=False),
                "stderr": "",
                "timed_out": False,
            }
            with (
                mock.patch.object(factory, "load_defaults", return_value=defaults),
                mock.patch.object(factory, "outer_bwrap_command", return_value=["offline-debug"]) as wrapper,
                mock.patch.object(factory, "run_process", return_value=probe) as runner,
                mock.patch.dict(factory.os.environ, {"SUPER_RELAY_KEY": "must-not-leak"}, clear=False),
            ):
                proof = factory.require_bundled_model_metadata(
                    {"generator": {"model": compat.PINNED_MODEL}}, isolation
                )
                self.assertTrue(factory.bundled_model_metadata_proof_valid(
                    {"generator": {"model": compat.PINNED_MODEL}},
                    {"isolation": isolation},
                    proof,
                ))

        self.assertTrue(proof["passed"])
        self.assertFalse(proof["provider_capability_claim"])
        inner = wrapper.call_args.args[1]
        self.assertEqual("debug", inner[1])
        self.assertEqual("models", inner[2])
        self.assertIn("model_catalog_json=/opt/codex/model-catalog.json", inner)
        self.assertNotIn("exec", inner)
        self.assertNotIn("SUPER_RELAY_KEY", runner.call_args.kwargs["env"])

    def test_offline_gate_rejects_reasoning_effort_before_probe(self):
        with self.patched_identity(), mock.patch.object(factory, "load_defaults", return_value=self.defaults()):
            with self.assertRaisesRegex(factory.FactoryError, "禁止 reasoning_effort"):
                factory.require_bundled_model_metadata(
                    {"generator": {"model": compat.PINNED_MODEL, "reasoning_effort": "high"}},
                    {},
                )

    def test_execution_time_validation_accepts_historical_v7_catalog(self):
        defaults = self.defaults()
        with (
            self.patched_identity(),
            mock.patch.object(factory, "load_defaults", return_value=defaults),
        ):
            data, run, proof, catalog_path = self.historical_v7_evidence("v7-valid")
            proof_before = copy.deepcopy(proof)
            catalog_before = catalog_path.read_bytes()

            self.assertNotEqual(
                compat.PROJECT_INSTRUCTIONS_DERIVATION,
                proof["project_instructions_derivation"],
            )
            self.assertTrue(factory.bundled_model_metadata_proof_valid(data, run, proof))
            self.assertEqual(proof_before, proof)
            self.assertEqual(catalog_before, catalog_path.read_bytes())

    def test_execution_time_validation_rejects_v7_evidence_tampering(self):
        defaults = self.defaults()
        with (
            self.patched_identity(),
            mock.patch.object(factory, "load_defaults", return_value=defaults),
        ):
            data, run, proof, catalog_path = self.historical_v7_evidence("v7-tampered")

            tampered_proof = copy.deepcopy(proof)
            tampered_proof["project_instructions_sha256"] = "0" * 64
            self.assertFalse(
                factory.bundled_model_metadata_proof_valid(data, run, tampered_proof)
            )

            tampered_run = copy.deepcopy(run)
            tampered_run["isolation"]["model_catalog_provenance"]["entry_sha256"] = (
                "0" * 64
            )
            self.assertFalse(
                factory.bundled_model_metadata_proof_valid(data, tampered_run, proof)
            )

            catalog_path.chmod(0o600)
            catalog = factory.load_json(catalog_path)
            catalog["models"][0]["model_messages"]["instructions_template"] += " tampered"
            factory.write_json(catalog_path, catalog)
            catalog_path.chmod(0o444)
            self.assertFalse(factory.bundled_model_metadata_proof_valid(data, run, proof))


if __name__ == "__main__":
    unittest.main()
