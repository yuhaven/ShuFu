from __future__ import annotations

import io
import os
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from shufu.cli import main


INSTALL_SOURCE = "https://github.com/yuhaven/ShuFu"
ABS_PATH_RE = re.compile(
    r"(?:(?<![A-Za-z0-9])/(?:home|Users|tmp|var|opt|usr|agent|root)/|[A-Za-z]:\\)"
)
TOKEN_RE = re.compile(r"(?i)(?:\btoken\b|bearer\s+\S+|shufu_token)")


def run_cli(argv: list[str], env: dict[str, str] | None = None) -> tuple[int, str, str]:
    stdout = io.StringIO()
    stderr = io.StringIO()
    old = os.environ.copy()
    try:
        if env:
            os.environ.update(env)
        with redirect_stdout(stdout), redirect_stderr(stderr):
            try:
                code = main(argv)
            except SystemExit as exc:
                raw = exc.code
                code = raw if isinstance(raw, int) else 1
    finally:
        os.environ.clear()
        os.environ.update(old)
    return int(code), stdout.getvalue(), stderr.getvalue()


def paste_command() -> list[str]:
    installed = shutil.which("shufu")
    if installed:
        return [installed, "paste"]
    return [sys.executable, "-m", "shufu", "paste"]


def run_paste_subprocess(env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    merged = os.environ.copy()
    if env:
        merged.update(env)
    merged["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")
    return subprocess.run(
        paste_command(),
        env=merged,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )


class V2PasteTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.home = Path(self.temp.name)
        self.secret = "paste-secret-token-do-not-print"
        self.env = {
            "SHUFU_HOME": str(self.home),
            "SHUFU_TOKEN": self.secret,
        }

    def tearDown(self) -> None:
        self.temp.cleanup()

    def assert_safe_paste(self, stdout: str, stderr: str) -> None:
        combined = stdout + stderr
        self.assertNotIn("Traceback (most recent call last)", combined)
        self.assertNotIn(self.secret, combined)
        self.assertNotIn(str(self.home), combined)
        self.assertNotIn(str(self.home.resolve()), combined)
        self.assertIsNone(TOKEN_RE.search(combined), combined)
        self.assertIsNone(ABS_PATH_RE.search(combined), combined)
        self.assertIn(INSTALL_SOURCE, stdout)
        self.assertIn("/shufu", stdout)
        self.assertIn("安装", stdout)
        self.assertIn("shufu init", stdout)
        self.assertIn("查找已在线的 ShuFu 节点", stdout)
        self.assertIn("硬件和手机", stdout)
        self.assertIn("配对", stdout)
        self.assertIn("确认", stdout)
        self.assertIn("所有已连接设备的能力", stdout)
        self.assertNotIn("台灯", combined)
        self.assertNotIn("开灯", combined)

    def test_paste_prints_grok_bot_bootstrap_text(self) -> None:
        code, stdout, stderr = run_cli(["--home", str(self.home), "paste"], env=self.env)
        self.assertEqual(code, 0, stderr)
        self.assertEqual(stderr, "")
        self.assert_safe_paste(stdout, stderr)
        self.assertIn("请接入 ShuFu。", stdout)
        self.assertIn("shufu doctor", stdout)
        self.assertIn("shufu", stdout)

    def test_paste_does_not_start_daemon_or_create_home(self) -> None:
        missing = self.home / "unused-home"
        code, stdout, stderr = run_cli(["--home", str(missing), "paste"], env=self.env)
        self.assertEqual(code, 0, stderr)
        self.assertFalse(missing.exists())
        self.assert_safe_paste(stdout, stderr)

    def test_paste_rejects_extra_arguments_without_traceback(self) -> None:
        code, stdout, stderr = run_cli(
            ["--home", str(self.home), "paste", "now"],
            env=self.env,
        )
        combined = stdout + stderr
        self.assertEqual(code, 2)
        self.assertIn("下一步：", stderr)
        self.assertNotIn("Traceback (most recent call last)", combined)
        self.assertNotIn(self.secret, combined)

    def test_existing_help_and_legacy_doctor_still_work(self) -> None:
        help_code, help_out, help_err = run_cli(["--help"], env=self.env)
        self.assertEqual(help_code, 0, help_err)
        self.assertIn("shufu init", help_out)
        self.assertIn("shufu paste", help_out)
        doctor_code, doctor_out, doctor_err = run_cli(
            ["--home", str(self.home), "doctor"],
            env=self.env,
        )
        self.assertEqual(doctor_code, 0, doctor_err)
        self.assertIn('"status": "ready"', doctor_out)

    def test_subprocess_paste_exits_zero(self) -> None:
        result = run_paste_subprocess(self.env)
        combined = result.stdout + result.stderr
        self.assertEqual(result.returncode, 0, combined)
        self.assert_safe_paste(result.stdout, result.stderr)

    def test_warm_paste_p50_stays_within_150_ms(self) -> None:
        for _ in range(3):
            warmed = run_paste_subprocess(self.env)
            self.assertEqual(warmed.returncode, 0, warmed.stdout + warmed.stderr)
        samples_ms: list[float] = []
        for _ in range(11):
            started = time.perf_counter()
            result = run_paste_subprocess(self.env)
            samples_ms.append((time.perf_counter() - started) * 1000.0)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn(INSTALL_SOURCE, result.stdout)
            self.assertIn("/shufu", result.stdout)
        p50 = statistics.median(samples_ms)
        self.assertLessEqual(
            p50,
            150.0,
            f"warm shufu paste p50 {p50:.2f} ms exceeds 150 ms; samples={samples_ms}",
        )


if __name__ == "__main__":
    unittest.main()
