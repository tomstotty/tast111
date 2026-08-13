import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import factory


class ExportPromotionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name) / "controller"
        self.state = self.root / ".factory"
        self.runs = self.root / "runs"
        self.runs.mkdir(parents=True)
        self.promote = Path(self.temp.name) / "Go_task" / "产出"
        self.template = Path(self.temp.name) / factory.FORMAL_DELIVERY_WORKBOOK_NAME
        self.template.write_bytes(b"test-template")
        self.node = Path(self.temp.name) / "node.exe"
        self.node.write_bytes(b"")
        self.original_state = factory.STATE
        self.original_runs = factory.RUNS
        factory.STATE = self.state
        factory.RUNS = self.runs

    def tearDown(self) -> None:
        factory.STATE = self.original_state
        factory.RUNS = self.original_runs
        self.temp.cleanup()

    def _builder_result(self, command, **_kwargs):
        output = self.state / "internal-delivery-workbooks"
        output.mkdir(parents=True, exist_ok=True)
        (output / factory.INTERNAL_DELIVERY_WORKBOOK_NAME).write_bytes(b"verified-workbook")
        trajectory_name = "bugfix_repo_001_run-001_trajectory.jsonl"
        (output / trajectory_name).write_bytes(b'{"type":"thread.started"}\n')
        (output / "表格生成记录.json").write_text("{}\n", encoding="utf-8")

        promoted = "--promote" in command
        if promoted:
            self.promote.mkdir(parents=True, exist_ok=True)
            (self.promote / factory.FORMAL_DELIVERY_WORKBOOK_NAME).write_bytes(b"verified-workbook")
            (self.promote / trajectory_name).write_bytes(b'{"type":"thread.started"}\n')
        files = []
        if promoted:
            files = [
                {
                    "name": path.name,
                    "size": path.stat().st_size,
                    "sha256": factory.sha256_file(path),
                }
                for path in sorted(self.promote.iterdir())
            ]
        summary = {
            "schema_version": 1,
            "generated_at": "2026-08-12T00:00:00Z",
            "source_record_count": 1,
            "confirmed": {
                "path": str(output / factory.INTERNAL_DELIVERY_WORKBOOK_NAME),
                "count": 1,
                "sheet": "Goleta 生产数据",
                "headers": factory.DELIVERY_TABLE_HEADERS,
            },
            "trajectories": [
                {"name": trajectory_name, "sha256": factory.sha256_file(output / trajectory_name)}
            ],
        }
        if promoted:
            summary["promotion"] = {
                "output_dir": str(self.promote),
                "workbook": str(self.promote / factory.FORMAL_DELIVERY_WORKBOOK_NAME),
                "files": files,
                "replaced_existing_bundle": False,
            }
        return {
            "returncode": 0,
            "timed_out": False,
            "stdout": json.dumps(summary, ensure_ascii=False) + "\n",
            "stderr": "",
        }

    def test_refresh_requires_explicit_promote_and_verifies_exact_formal_bundle(self) -> None:
        calls = []

        def invoke(command, **kwargs):
            calls.append(command)
            return self._builder_result(command, **kwargs)

        with mock.patch.object(factory, "artifact_node_executable", return_value=self.node), mock.patch.object(
            factory, "run_process", side_effect=invoke
        ), mock.patch.dict(
            os.environ,
            {
                "GO_FACTORY_DELIVERY_TEMPLATE": str(self.template),
                "GO_FACTORY_SAMPLE_DEFINITIONS_ROOT": str(self.root / "task-definitions"),
            },
            clear=False,
        ):
            os.environ.pop("WSL_DISTRO_NAME", None)
            internal = factory.refresh_delivery_workbooks()
            self.assertNotIn("promotion", internal)
            self.assertFalse(self.promote.exists())
            promoted = factory.refresh_delivery_workbooks(promote_output_dir=self.promote)

        self.assertNotIn("--promote", calls[0])
        self.assertIn("--promote", calls[1])
        samples_index = calls[1].index("--samples")
        self.assertEqual(
            str((self.root / "task-definitions").resolve()),
            calls[1][samples_index + 1],
        )
        index = calls[1].index("--promote-output-dir")
        self.assertEqual(str(self.promote), calls[1][index + 1])
        self.assertEqual(
            sorted(path.name for path in self.promote.iterdir()),
            promoted["promotion"]["files"],
        )
        self.assertEqual(1, promoted["promotion"]["trajectory_count"])

    def test_checkout_default_uses_packaged_blank_template_and_state_delivery(self) -> None:
        calls = []
        prior_formal = (
            self.state / "formal-delivery" / factory.FORMAL_DELIVERY_WORKBOOK_NAME
        )
        prior_formal.parent.mkdir(parents=True)
        prior_formal.write_bytes(b"attested-prior-workbook")

        def invoke(command, **kwargs):
            calls.append(command)
            return self._builder_result(command, **kwargs)

        with mock.patch.object(factory, "artifact_node_executable", return_value=self.node), mock.patch.object(
            factory, "run_process", side_effect=invoke
        ), mock.patch.object(factory, "DEPLOYMENT_SETTINGS", None), mock.patch.dict(
            os.environ, {}, clear=False
        ):
            os.environ.pop("GO_FACTORY_DELIVERY_TEMPLATE", None)
            os.environ.pop("GO_FACTORY_SAMPLE_DEFINITIONS_ROOT", None)
            os.environ.pop("WSL_DISTRO_NAME", None)
            factory.refresh_delivery_workbooks()
            self.assertEqual(
                (self.state / "formal-delivery").resolve(),
                factory.configured_formal_delivery_root(),
            )

        template_index = calls[0].index("--template")
        self.assertEqual(
            str((factory.ROOT.parent / "templates" / factory.FORMAL_DELIVERY_WORKBOOK_NAME).resolve()),
            calls[0][template_index + 1],
        )
        attested_index = calls[0].index("--attested-workbook")
        self.assertEqual(str(prior_formal.resolve()), calls[0][attested_index + 1])
    def test_wsl_windows_node_converts_promote_path_both_directions(self) -> None:
        observed = []

        def translated(value, *, to_windows):
            text = str(value)
            return f"WIN::{text}" if to_windows else text.removeprefix("WIN::")

        def invoke(command, **kwargs):
            observed.append(command)
            result = self._builder_result(command, **kwargs)
            summary = json.loads(result["stdout"])
            summary["confirmed"]["path"] = "WIN::" + summary["confirmed"]["path"]
            summary["promotion"]["output_dir"] = "WIN::" + summary["promotion"]["output_dir"]
            summary["promotion"]["workbook"] = "WIN::" + summary["promotion"]["workbook"]
            result["stdout"] = json.dumps(summary, ensure_ascii=False) + "\n"
            return result

        with mock.patch.object(factory, "artifact_node_executable", return_value=self.node), mock.patch.object(
            factory, "translate_wsl_path", side_effect=translated
        ), mock.patch.object(factory, "run_process", side_effect=invoke), mock.patch.dict(
            os.environ,
            {
                "WSL_DISTRO_NAME": "Ubuntu",
                "GO_FACTORY_DELIVERY_TEMPLATE": str(self.template),
            },
        ):
            result = factory.refresh_delivery_workbooks(promote_output_dir=self.promote)

        promote_arg = observed[0][observed[0].index("--promote-output-dir") + 1]
        self.assertEqual("WIN::" + str(self.promote), promote_arg)
        self.assertEqual(str(self.promote), result["promotion"]["output_dir"])

    def test_export_parser_rejects_missing_promote_flag(self) -> None:
        parser = factory.build_parser()
        manifest = Path(self.temp.name) / "manifest.json"
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            parser.parse_args(["export", str(manifest)])
        explicit = parser.parse_args(["export", str(manifest), "--promote"])
        self.assertTrue(explicit.promote)

    def test_export_function_rejects_unpromoted_call_before_any_side_effect(self) -> None:
        with (
            mock.patch.object(factory, "require_valid") as validate,
            mock.patch.object(factory, "refresh_delivery_workbooks") as refresh,
            mock.patch.object(factory, "register_slot_cleanup_requirement") as cleanup_fence,
            mock.patch.object(factory, "transition_active_workflow_state") as transition,
        ):
            with self.assertRaisesRegex(factory.FactoryError, "必须显式使用 --promote"):
                factory.export_sample({"sample_id": "bugfix_repo_001"})

        validate.assert_not_called()
        refresh.assert_not_called()
        cleanup_fence.assert_not_called()
        transition.assert_not_called()


if __name__ == "__main__":
    unittest.main()
