from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from shufu.cli import main


def run_cli(argv: list[str]) -> tuple[int, str, str]:
    """Invoke the CLI and capture exit status plus stdout/stderr."""

    stdout = io.StringIO()
    stderr = io.StringIO()
    with redirect_stdout(stdout), redirect_stderr(stderr):
        try:
            code = main(argv)
        except SystemExit as exc:
            raw = exc.code
            code = raw if isinstance(raw, int) else 1
    return int(code), stdout.getvalue(), stderr.getvalue()


class CliHealthTests(unittest.TestCase):
    def test_doctor_reports_ready_json_for_a_usable_home(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            code, stdout, stderr = run_cli(["--home", temp, "doctor"])
            payload = json.loads(stdout)

            self.assertEqual(code, 0)
            self.assertEqual(stderr, "")
            self.assertEqual(payload["status"], "ready")
            self.assertEqual(payload["shufu"], "0.4.0")
            self.assertEqual(payload["home"], str(Path(temp).resolve()))
            self.assertIn("python", payload)
            self.assertIn("system", payload)
            self.assertIn("machine", payload)
            self.assertIn("echo ready", payload["local_runtime"])

    def test_doctor_honors_shufu_home_when_flag_is_omitted(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            with patch.dict(os.environ, {"SHUFU_HOME": temp}, clear=False):
                code, stdout, _stderr = run_cli(["doctor"])
            payload = json.loads(stdout)

            self.assertEqual(code, 0)
            self.assertEqual(payload["home"], str(Path(temp).resolve()))
            self.assertEqual(payload["status"], "ready")

    def test_doctor_rejects_home_that_cannot_be_a_directory(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            blocked = Path(temp) / "not-a-directory"
            blocked.write_text("occupied", encoding="utf-8")
            code, stdout, _stderr = run_cli(["--home", str(blocked), "doctor"])
            payload = json.loads(stdout)

            self.assertEqual(code, 1)
            self.assertEqual(payload["status"], "error")
            self.assertEqual(payload["home"], str(blocked.resolve()))

            nested = blocked / "nested"
            nested_code, nested_stdout, _nested_stderr = run_cli(
                ["--home", str(nested), "doctor"]
            )
            nested_payload = json.loads(nested_stdout)
            self.assertEqual(nested_code, 1)
            self.assertEqual(nested_payload["status"], "error")

    def test_run_reports_unusable_home_as_usage_error(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            blocked = Path(temp) / "not-a-directory"
            blocked.write_text("occupied", encoding="utf-8")
            code, _stdout, stderr = run_cli(
                ["--home", str(blocked), "run", "hello"]
            )

            self.assertEqual(code, 2)
            self.assertIn("error:", stderr)
            self.assertNotIn("Traceback", stderr)

    def test_runtime_configuration_errors_are_usage_errors(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            llama_code, _stdout, llama_stderr = run_cli(
                ["--home", temp, "run", "hello", "--runtime", "llama"]
            )
            openai_code, _stdout, openai_stderr = run_cli(
                ["--home", temp, "run", "hello", "--runtime", "openai"]
            )
            lan_code, _stdout, lan_stderr = run_cli(
                ["--home", temp, "serve", "--host", "0.0.0.0"]
            )

            self.assertEqual(llama_code, 2)
            self.assertIn("--model-path is required", llama_stderr)
            self.assertEqual(openai_code, 2)
            self.assertIn("--base-url is required", openai_stderr)
            self.assertEqual(lan_code, 2)
            self.assertIn("--allow-lan", lan_stderr)

    def test_unreachable_openai_runtime_is_a_usage_error(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            code, _stdout, stderr = run_cli(
                [
                    "--home",
                    temp,
                    "run",
                    "hello",
                    "--runtime",
                    "openai",
                    "--base-url",
                    "http://127.0.0.1:1",
                ]
            )

            self.assertEqual(code, 2)
            self.assertIn("error:", stderr)
            self.assertNotIn("Traceback", stderr)

    def test_unreachable_node_invoke_is_a_usage_error(self) -> None:
        code, _stdout, stderr = run_cli(
            ["invoke", "hello", "--url", "http://127.0.0.1:1"]
        )

        self.assertEqual(code, 2)
        self.assertIn("error:", stderr)
        self.assertNotIn("Traceback", stderr)


if __name__ == "__main__":
    unittest.main()
