from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from production_v2.instance import InstanceError, load_instance


class InstanceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name) / "instance"
        self.root.mkdir()
        for name in ("assignment", "state", "source", "work", "cache", "temp", "delivery"):
            (self.root / name).mkdir()
        (self.root / "cli-profile" / ".codex" / "sessions").mkdir(parents=True)
        (self.root / "cli-profile" / ".codex" / "config.toml").write_text(
            "include_apps_instructions = false\n"
            "include_collaboration_mode_instructions = false\n"
            "[skills]\ninclude_instructions = false\n"
            "[skills.bundled]\nenabled = false\n"
            "[orchestrator.skills]\nenabled = false\n"
            "[orchestrator.mcp]\nenabled = false\n"
            '[model_providers.super_relay]\nname="OpenAI"\n',
            encoding="utf-8",
        )
        assignment = self.root / "assignment" / "assigned.json"
        assignment.write_text("{}\n", encoding="utf-8")
        (self.root / "config").mkdir()
        (self.root / "config" / "template.xlsx").write_bytes(b"xlsx")
        (self.root / "app" / "tools").mkdir(parents=True)
        (self.root / "app" / "tools" / "builder.mjs").write_text("", encoding="utf-8")
        self.value = {
            "schema_version": 2,
            "instance_id": "instance-01",
            "platform": "windows-native",
            "paths": {name + "_root": name for name in (
                "assignment", "state", "source", "work", "cache", "temp", "delivery"
            )},
            "files": {
                "assignments": "assignment/assigned.json",
                "assignments_sha256": hashlib.sha256(assignment.read_bytes()).hexdigest(),
                "delivery_template": "config/template.xlsx",
                "delivery_builder": "app/tools/builder.mjs",
            },
            "publication": {"remote": "git@example.invalid:owner/repo.git"},
            "credentials": {"cli_environment_variable": "SUPER_RELAY_KEY"},
            "runtime": {
                "node_executable": "node.exe",
                "artifact_tool_node_modules": "C:/runtime/node_modules",
            },
        }

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def write(self) -> None:
        (self.root / "instance.json").write_text(
            json.dumps(self.value), encoding="utf-8"
        )

    def test_complete_independent_instance_loads(self) -> None:
        self.write()
        config = load_instance(self.root)
        self.assertEqual("instance-01", config.instance_id)
        self.assertEqual(7, len(set(config.paths.__dict__.values())))
        self.assertEqual((self.root / "cli-profile" / ".codex").resolve(), config.codex_home)

    def test_assignment_sha_and_required_template_are_frozen(self) -> None:
        self.value["files"]["assignments_sha256"] = "0"  # type: ignore[index]
        self.write()
        with self.assertRaisesRegex(InstanceError, "assignments_sha256"):
            load_instance(self.root)
        self.value["files"]["assignments_sha256"] = "0" * 64  # type: ignore[index]
        (self.root / "config" / "template.xlsx").unlink()
        self.write()
        with self.assertRaisesRegex(InstanceError, "delivery_template"):
            load_instance(self.root)

    def test_runtime_directories_cannot_alias(self) -> None:
        self.value["paths"]["work_root"] = "source"  # type: ignore[index]
        self.write()
        with self.assertRaisesRegex(InstanceError, "必须不同"):
            load_instance(self.root)

    def test_cli_profile_rejects_skills_or_missing_minimal_config(self) -> None:
        self.write()
        config = self.root / "cli-profile" / ".codex" / "config.toml"
        config.unlink()
        with self.assertRaisesRegex(InstanceError, "config.toml"):
            load_instance(self.root)
        config.write_text(
            "include_apps_instructions = false\n"
            "include_collaboration_mode_instructions = false\n"
            "[skills]\ninclude_instructions = false\n"
            "[skills.bundled]\nenabled = false\n"
            "[orchestrator.skills]\nenabled = false\n"
            "[orchestrator.mcp]\nenabled = false\n",
            encoding="utf-8",
        )
        (self.root / "cli-profile" / ".codex" / "skills").mkdir()
        with self.assertRaisesRegex(InstanceError, "不得包含 Skills"):
            load_instance(self.root)


if __name__ == "__main__":
    unittest.main()
