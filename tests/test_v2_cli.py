from __future__ import annotations

import io
import json
import os
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from shufu.cli import main
from shufu.v2.daemon import pid_path, process_alive, read_pid_record


SKILL_WORKER = textwrap.dedent(
    r"""
    import json
    import sys
    from pathlib import Path

    COUNTER = Path(__file__).with_name("executions.txt")

    def reply(req_id, result=None, error=None):
        payload = {"jsonrpc": "2.0", "id": req_id}
        if error is not None:
            payload["error"] = error
        else:
            payload["result"] = result
        sys.stdout.write(json.dumps(payload, separators=(",", ":")) + "\n")
        sys.stdout.flush()

    for raw in sys.stdin:
        line = raw.strip()
        if not line:
            continue
        req = json.loads(line)
        req_id = req.get("id")
        method = req.get("method")
        params = req.get("params") or {}
        count = int(COUNTER.read_text(encoding="utf-8") or "0") if COUNTER.exists() else 0
        count += 1
        COUNTER.write_text(str(count), encoding="utf-8")
        reply(req_id, {"ok": True, "method": method, "params": params, "count": count})
    """
).lstrip()

UUID_RE = __import__("re").compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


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


def run_subprocess(args: list[str], env: dict[str, str], timeout: float = 30.0) -> subprocess.CompletedProcess[str]:
    merged = os.environ.copy()
    merged.update(env)
    merged["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")
    return subprocess.run(
        [sys.executable, "-m", "shufu", *args],
        env=merged,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


class OllamaHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"

    def log_message(self, format: str, *args: object) -> None:
        return

    def _read_json(self) -> dict:
        length = int(self.headers.get("Content-Length", "0") or 0)
        if length <= 0:
            return {}
        payload = json.loads(self.rfile.read(length).decode("utf-8"))
        return payload if isinstance(payload, dict) else {}

    def do_GET(self) -> None:  # noqa: N802
        if self.path.startswith("/api/tags"):
            body = json.dumps(
                {
                    "models": [
                        {
                            "name": "qwen2.5:7b-instruct-q4_K_M",
                            "details": {"parameter_size": "7.6B", "quantization_level": "Q4_K_M"},
                        }
                    ]
                }
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self.send_response(404)
        self.end_headers()

    def do_POST(self) -> None:  # noqa: N802
        payload = self._read_json()
        messages = payload.get("messages") if isinstance(payload.get("messages"), list) else []
        last = ""
        if messages and isinstance(messages[-1], dict):
            last = str(messages[-1].get("content") or "")
        if "开灯" in last or "台灯" in last:
            text = '<tool_call>{"name":"desk_lamp","arguments":{"on":true}}</tool_call>'
            tokens = [text]
        elif "记住" in last:
            tokens = ["好的，", "我记下了：", "晚上11点静默。"]
        else:
            tokens = ["现在", "室温", "大约", "26", "度。"]
        self.send_response(200)
        self.send_header("Content-Type", "application/x-ndjson")
        self.end_headers()
        for token in tokens:
            frame = {
                "model": "qwen2.5:7b-instruct-q4_K_M",
                "message": {"role": "assistant", "content": token},
                "done": False,
            }
            self.wfile.write((json.dumps(frame, ensure_ascii=False) + "\n").encode("utf-8"))
            self.wfile.flush()
            time.sleep(0.01)
        done = {"model": "qwen2.5:7b-instruct-q4_K_M", "done": True}
        self.wfile.write((json.dumps(done) + "\n").encode("utf-8"))
        self.wfile.flush()


class MockOllama:
    def __init__(self) -> None:
        self.port = _free_port()
        self.server = ThreadingHTTPServer(("127.0.0.1", self.port), OllamaHandler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def start(self) -> str:
        self.thread.start()
        return f"http://127.0.0.1:{self.port}"

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()


def write_l2_skill(home: Path) -> Path:
    skill_dir = home / "skills" / "desk_lamp"
    skill_dir.mkdir(parents=True, exist_ok=True)
    worker = skill_dir / "worker.py"
    worker.write_text(SKILL_WORKER, encoding="utf-8")
    worker.chmod(worker.stat().st_mode | stat.S_IEXEC)
    manifest = {
        "name": "desk_lamp",
        "risk": "L2",
        "command": sys.executable,
        "args": [str(worker)],
        "description": "打开台灯",
    }
    (skill_dir / "skill.json").write_text(json.dumps(manifest), encoding="utf-8")
    return skill_dir / "executions.txt"


def stop_daemon(home: Path) -> None:
    record = read_pid_record(home)
    if not record:
        return
    pid = int(record.get("pid") or 0)
    if pid and process_alive(pid):
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            return
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline and process_alive(pid):
            time.sleep(0.05)
        if process_alive(pid):
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass


class V2CliTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.home = Path(self.temp.name)
        self.http_port = _free_port()
        self.node_port = _free_port()
        self.ollama = MockOllama()
        self.ollama_url = self.ollama.start()
        self.env = {
            "SHUFU_HOME": str(self.home),
            "SHUFU_PORT": str(self.http_port),
            "SHUFU_NODE_PORT": str(self.node_port),
            "SHUFU_OLLAMA_URL": self.ollama_url,
            "SHUFU_IDLE_SECONDS": "60",
        }

    def tearDown(self) -> None:
        stop_daemon(self.home)
        self.ollama.stop()
        self.temp.cleanup()

    def cli(self, argv: list[str]) -> tuple[int, str, str]:
        return run_cli(["--home", str(self.home), *argv], env=self.env)

    def assert_clean(self, stdout: str, stderr: str) -> None:
        combined = stdout + stderr
        self.assertNotIn("Traceback (most recent call last)", combined)
        self.assertIsNone(UUID_RE.search(combined), combined)

    def test_init_prepares_home_without_serve_or_uuid(self) -> None:
        code, stdout, stderr = self.cli(["init"])
        self.assertEqual(code, 0, stderr)
        self.assertIn("星期五已准备好", stdout)
        self.assertIn("不必先运行 shufu serve", stdout)
        self.assertTrue((self.home / "skills").is_dir())
        self.assert_clean(stdout, stderr)

    def test_natural_language_streams_chinese_reply(self) -> None:
        self.cli(["init"])
        code, stdout, stderr = self.cli(["现在室温多少"])
        self.assertEqual(code, 0, stderr + stdout)
        self.assertIn("室温", stdout)
        self.assertIn("26", stdout)
        self.assert_clean(stdout, stderr)

    def test_memory_lists_and_forgets_numbered_items(self) -> None:
        self.cli(["init"])
        chat_code, chat_out, chat_err = self.cli(["记住晚上11点静默"])
        self.assertEqual(chat_code, 0, chat_err + chat_out)
        code, stdout, stderr = self.cli(["memory"])
        self.assertEqual(code, 0, stderr)
        self.assertIn("记住晚上11点静默", stdout)
        self.assertIn("1.", stdout)
        self.assert_clean(stdout, stderr)
        forget_code, forget_out, forget_err = self.cli(["memory", "forget", "1"])
        self.assertEqual(forget_code, 0, forget_err)
        self.assertIn("已忘掉第 1 条", forget_out)
        after_code, after_out, after_err = self.cli(["memory"])
        self.assertEqual(after_code, 0, after_err)
        self.assertNotIn("1. [你] 记住晚上11点静默", after_out)

    def test_pair_and_nodes_are_human_readable(self) -> None:
        self.cli(["init"])
        pair_code, pair_out, pair_err = self.cli(["pair"])
        self.assertEqual(pair_code, 0, pair_err)
        self.assertRegex(pair_out, r"配对码：\d{6}")
        self.assertIn("60 秒", pair_out)
        self.assert_clean(pair_out, pair_err)
        nodes_code, nodes_out, nodes_err = self.cli(["nodes"])
        self.assertEqual(nodes_code, 0, nodes_err)
        self.assertIn("本机核心", nodes_out)
        self.assertIn("在线", nodes_out)
        self.assert_clean(nodes_out, nodes_err)

    def test_l2_approval_uses_apr_label(self) -> None:
        self.cli(["init"])
        counter = write_l2_skill(self.home)
        code, stdout, stderr = self.cli(["请打开台灯"])
        self.assertEqual(code, 0, stderr + stdout)
        self.assertIn("APR-1", stdout)
        self.assertIn("shufu approve APR-1", stdout)
        self.assert_clean(stdout, stderr)
        self.assertFalse(counter.exists())
        approve_code, approve_out, approve_err = self.cli(["approve", "APR-1"])
        self.assertEqual(approve_code, 0, approve_err + approve_out)
        self.assertIn("已批准 APR-1", approve_out)
        self.assert_clean(approve_out, approve_err)
        self.assertEqual(counter.read_text(encoding="utf-8"), "1")

    def test_reject_does_not_execute_l2(self) -> None:
        self.cli(["init"])
        counter = write_l2_skill(self.home)
        code, stdout, stderr = self.cli(["请打开台灯"])
        self.assertEqual(code, 0, stderr + stdout)
        reject_code, reject_out, reject_err = self.cli(["reject", "APR-1"])
        self.assertEqual(reject_code, 0, reject_err)
        self.assertIn("已拒绝 APR-1", reject_out)
        self.assertFalse(counter.exists())
        self.assert_clean(reject_out, reject_err)

    def test_legacy_commands_still_work(self) -> None:
        doctor_code, doctor_out, doctor_err = self.cli(["doctor"])
        payload = json.loads(doctor_out)
        self.assertEqual(doctor_code, 0)
        self.assertEqual(payload["status"], "ready")
        self.assertEqual(doctor_err, "")
        run_code, run_out, run_err = self.cli(["run", "hello"])
        self.assertEqual(run_code, 0, run_err)
        self.assertTrue(run_out.strip())
        listed = self.cli(["memory", "list"])
        self.assertEqual(listed[0], 0, listed[2])
        json.loads(listed[1])

    def test_invalid_arguments_are_chinese_without_traceback(self) -> None:
        code, stdout, stderr = self.cli(["approve"])
        self.assertEqual(code, 2)
        self.assertIn("缺少审批编号", stderr)
        self.assertIn("下一步：", stderr)
        self.assert_clean(stdout, stderr)
        forget_code, forget_out, forget_err = self.cli(["memory", "forget"])
        self.assertEqual(forget_code, 2)
        self.assertIn("第几条", forget_err)
        self.assert_clean(forget_out, forget_err)

    def test_oserror_home_file_has_no_traceback(self) -> None:
        blocked = self.home / "not-a-directory"
        blocked.write_text("occupied", encoding="utf-8")
        code, stdout, stderr = run_cli(["--home", str(blocked), "init"], env=self.env)
        self.assertNotEqual(code, 0)
        self.assertIn("下一步：", stderr)
        self.assert_clean(stdout, stderr)

    def test_connection_failure_has_no_traceback(self) -> None:
        occupied = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        occupied.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        occupied.bind(("127.0.0.1", self.http_port))
        occupied.listen(1)
        try:
            code, stdout, stderr = self.cli(["nodes"])
        finally:
            occupied.close()
        self.assertNotEqual(code, 0)
        self.assertIn("下一步：", stderr)
        self.assert_clean(stdout, stderr)

    def test_missing_model_prints_chinese_diagnostic(self) -> None:
        env = dict(self.env)
        env["SHUFU_OLLAMA_URL"] = "http://127.0.0.1:1"
        env["SHUFU_LLAMA_SERVER_URL"] = "http://127.0.0.1:1"
        self.ollama.stop()
        code, stdout, stderr = run_cli(["--home", str(self.home), "现在室温多少"], env=env)
        combined = stdout + stderr
        self.assertNotEqual(code, 0)
        self.assertIn("未检测到可用的本地模型后端", combined)
        self.assertNotIn("Traceback (most recent call last)", combined)

    def test_subprocess_tutorial_flow(self) -> None:
        env = dict(self.env)
        steps = [
            ["init"],
            ["记住晚上11点静默"],
            ["memory"],
            ["memory", "forget", "1"],
        ]
        write_l2_skill(self.home)
        for args in steps:
            result = run_subprocess(["--home", str(self.home), *args], env)
            combined = result.stdout + result.stderr
            self.assertEqual(result.returncode, 0, combined)
            self.assertNotIn("Traceback (most recent call last)", combined)
            self.assertIsNone(UUID_RE.search(combined), combined)
        lamp = run_subprocess(["--home", str(self.home), "请打开台灯"], env)
        self.assertEqual(lamp.returncode, 0, lamp.stdout + lamp.stderr)
        self.assertIn("APR-1", lamp.stdout)
        approve = run_subprocess(["--home", str(self.home), "approve", "APR-1"], env)
        self.assertEqual(approve.returncode, 0, approve.stdout + approve.stderr)
        nodes = run_subprocess(["--home", str(self.home), "nodes"], env)
        self.assertEqual(nodes.returncode, 0, nodes.stdout + nodes.stderr)
        self.assertIn("本机核心", nodes.stdout)
        doctor = run_subprocess(["--home", str(self.home), "doctor"], env)
        self.assertEqual(doctor.returncode, 0, doctor.stderr)
        self.assertEqual(json.loads(doctor.stdout)["status"], "ready")
        self.assertTrue(pid_path(self.home).exists())


if __name__ == "__main__":
    unittest.main()
