from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from production_v2.container import (
    ContainerError,
    generate_dockerfile,
    install_dockerfile,
    verify_docker_tree,
)


class ContainerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.source = self.root / "source"
        self.source.mkdir()
        (self.source / "go.mod").write_text(
            "module example.invalid/repro\n\ngo 1.24.3\n", encoding="utf-8"
        )

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def test_generate_dockerfile_locks_go_and_target(self) -> None:
        module = self.source / "internal" / "reader"
        module.mkdir(parents=True)
        (module / "go.mod").write_text(
            "module example.invalid/repro/reader\n\ngo 1.23.2\n", encoding="utf-8"
        )
        result = generate_dockerfile(
            self.source,
            working_directory="internal/reader",
            target_command="go test . -run '^TestReadError$' -count=2",
        ).decode("utf-8")
        self.assertEqual(
            "FROM golang:1.23.2\n"
            "WORKDIR /workspace\n"
            "COPY . .\n"
            "WORKDIR /workspace/internal/reader\n"
            "RUN go mod download\n"
            'CMD ["sh", "-lc", "go test . -run \'^TestReadError$\' -count=2"]\n',
            result,
        )

    def test_generate_rejects_unsafe_workdir_and_non_test_entry(self) -> None:
        with self.assertRaisesRegex(ContainerError, "POSIX"):
            generate_dockerfile(
                self.source,
                working_directory="../outside",
                target_command="go test ./... -count=2",
            )
        with self.assertRaisesRegex(ContainerError, "go test"):
            generate_dockerfile(
                self.source,
                working_directory=".",
                target_command="go run ./cmd/repro",
            )

    def test_install_writes_identical_dockerfiles(self) -> None:
        second = self.root / "second"
        second.mkdir()
        (second / "go.mod").write_text(
            "module example.invalid/repro\n\ngo 1.24.3\n", encoding="utf-8"
        )
        binding = install_dockerfile(
            (self.source, second),
            working_directory=".",
            target_command="go test ./... -count=2",
        )
        self.assertEqual(
            (self.source / "Dockerfile").read_bytes(),
            (second / "Dockerfile").read_bytes(),
        )
        self.assertEqual("golang:1.24.3", binding["go_image"])
        self.assertEqual("Dockerfile", binding["path"])

    def test_verify_accepts_expected_bug_failure_and_removes_image(self) -> None:
        (self.source / "Dockerfile").write_text(
            "FROM golang:1.24.3\nCMD [\"go\", \"test\", \"./...\"]\n",
            encoding="utf-8",
        )
        docker = self.root / "docker.exe"
        docker.write_bytes(b"stub")
        calls: list[list[str]] = []

        def completed(arguments: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
            calls.append(arguments)
            code = 1 if arguments[1] == "run" else 0
            return subprocess.CompletedProcess(arguments, code, "stdout", "stderr")

        with mock.patch("production_v2.container.subprocess.run", side_effect=completed):
            receipt = verify_docker_tree(
                self.source,
                sample_id="bugfix_sample_001",
                phase="buggy",
                expect_pass=False,
                docker_executable=docker,
            )
        self.assertTrue(receipt["accepted"])
        self.assertEqual("fail", receipt["expectation"])
        self.assertEqual("build", calls[0][1])
        self.assertEqual("run", calls[1][1])
        self.assertEqual(["image", "rm", "--force"], calls[2][1:4])

    def test_verify_rejects_wrong_runtime_result(self) -> None:
        (self.source / "Dockerfile").write_text(
            "FROM golang:1.24.3\nCMD [\"go\", \"test\", \"./...\"]\n",
            encoding="utf-8",
        )
        docker = self.root / "docker.exe"
        docker.write_bytes(b"stub")

        def completed(arguments: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(arguments, 0, "", "")

        with mock.patch("production_v2.container.subprocess.run", side_effect=completed):
            with self.assertRaisesRegex(ContainerError, "预期"):
                verify_docker_tree(
                    self.source,
                    sample_id="bugfix_sample_001",
                    phase="buggy",
                    expect_pass=False,
                    docker_executable=docker,
                )


if __name__ == "__main__":
    unittest.main()
