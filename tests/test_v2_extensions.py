from __future__ import annotations

import json
import os
import stat
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path

from shufu.v2.extensions import (
    DEFAULT_SKILLS_DIR,
    ExtensionManager,
    ExtensionWorker,
    SkillManifest,
    SkillManifestError,
    StdioRpcWorker,
    discover_skills,
    load_skill_manifest,
)


PYTHON_WORKER = textwrap.dedent(
    r"""
    import json
    import os
    import sys
    import time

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
        if method == "ping":
            reply(req_id, {"ok": True, "pong": True, "n": params.get("n")})
        elif method == "echo":
            reply(req_id, {"ok": True, "echo": params})
        elif method == "fail":
            reply(req_id, error={"code": -32001, "message": "skill failed", "data": {"reason": "boom"}})
        elif method == "crash":
            os._exit(139)
        elif method == "hang":
            time.sleep(float(params.get("seconds", 30)))
            reply(req_id, {"ok": True, "late": True})
        else:
            reply(req_id, error={"code": -32601, "message": f"unknown method: {method}"})
    """
).lstrip()

SHELL_WORKER = textwrap.dedent(
    r"""
    #!/bin/sh
    while IFS= read -r line; do
      id=$(printf '%s' "$line" | sed -n 's/.*"id":[[:space:]]*\([0-9][0-9]*\).*/\1/p')
      case "$line" in
        *'"method":"hang"'*|*'"method": "hang"'*)
          sleep 30
          ;;
        *'"method":"crash"'*|*'"method": "crash"'*)
          exit 139
          ;;
        *)
          printf '{"jsonrpc":"2.0","id":%s,"result":{"ok":true,"pong":true,"runtime":"sh"}}\n' "$id"
          ;;
      esac
    done
    """
).lstrip()


def _write_executable(path: Path, content: str) -> Path:
    path.write_text(content, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    return path


def _write_manifest(skill_dir: Path, payload: dict) -> Path:
    skill_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = skill_dir / "skill.json"
    manifest_path.write_text(json.dumps(payload), encoding="utf-8")
    return manifest_path


def _child_stats(pid: int) -> list[tuple[int, str]]:
    children: list[tuple[int, str]] = []
    proc = Path("/proc")
    if not proc.exists():
        return children
    for entry in proc.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            stat_text = (entry / "stat").read_text(encoding="utf-8")
        except (FileNotFoundError, ProcessLookupError, PermissionError):
            continue
        # comm may contain spaces; parse after the last ')'
        rparen = stat_text.rfind(")")
        fields = stat_text[rparen + 2 :].split()
        state = fields[0]
        ppid = int(fields[1])
        if ppid == pid:
            children.append((int(entry.name), state))
    return children


def _assert_no_zombies(test: unittest.TestCase) -> None:
    zombies = [child for child, state in _child_stats(os.getpid()) if state == "Z"]
    test.assertEqual(zombies, [], f"zombie children remain: {zombies}")


class SkillManifestTests(unittest.TestCase):
    def test_default_skills_dir_is_under_home(self) -> None:
        self.assertEqual(DEFAULT_SKILLS_DIR, Path.home() / ".shufu" / "skills")

    def test_load_valid_manifest_with_timeout_override(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            path = _write_manifest(
                Path(temp) / "echo",
                {
                    "name": "echo.tool",
                    "description": "Echo parameters",
                    "risk": "L0",
                    "command": sys.executable,
                    "args": ["-u", "worker.py"],
                    "timeout_seconds": 1.5,
                },
            )
            manifest = load_skill_manifest(path)
            self.assertIsInstance(manifest, SkillManifest)
            self.assertEqual(manifest.name, "echo.tool")
            self.assertEqual(manifest.risk, "L0")
            self.assertEqual(manifest.command, sys.executable)
            self.assertEqual(manifest.args, ("-u", "worker.py"))
            self.assertEqual(manifest.timeout_seconds, 1.5)
            self.assertEqual(manifest.description, "Echo parameters")

    def test_accepts_ascii_tool_names_and_all_risk_tiers(self) -> None:
        names = ["a", "echo", "skill.tool-name_1", "a" + ("b" * 63)]
        risks = ["L0", "L1", "L2"]
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            for index, (name, risk) in enumerate(zip(names, risks * 2)):
                path = _write_manifest(
                    root / f"skill{index}",
                    {
                        "name": name,
                        "risk": risk,
                        "command": "/bin/true",
                        "args": [],
                    },
                )
                manifest = load_skill_manifest(path)
                self.assertEqual(manifest.name, name)
                self.assertEqual(manifest.risk, risk)

    def test_rejects_invalid_tool_names_with_structured_error(self) -> None:
        invalid = ["", "Echo", "1tool", "tool name", "工具", "a" * 65, "-leading"]
        with tempfile.TemporaryDirectory() as temp:
            for index, name in enumerate(invalid):
                path = _write_manifest(
                    Path(temp) / f"bad{index}",
                    {"name": name, "risk": "L0", "command": "/bin/true"},
                )
                with self.assertRaises(SkillManifestError) as raised:
                    load_skill_manifest(path)
                error = raised.exception
                self.assertEqual(error.code, "invalid_name")
                self.assertTrue(error.message)
                self.assertEqual(Path(error.path), path)
                payload = error.to_dict()
                self.assertEqual(payload["code"], "invalid_name")
                self.assertEqual(payload["path"], str(path))

    def test_rejects_missing_or_unknown_risk_tier(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            missing = _write_manifest(
                Path(temp) / "missing",
                {"name": "echo", "command": "/bin/true"},
            )
            unknown = _write_manifest(
                Path(temp) / "unknown",
                {"name": "echo", "risk": "L3", "command": "/bin/true"},
            )
            with self.assertRaises(SkillManifestError) as missing_err:
                load_skill_manifest(missing)
            self.assertEqual(missing_err.exception.code, "invalid_risk")
            with self.assertRaises(SkillManifestError) as unknown_err:
                load_skill_manifest(unknown)
            self.assertEqual(unknown_err.exception.code, "invalid_risk")

    def test_rejects_missing_command_and_malformed_json(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            no_command = _write_manifest(
                Path(temp) / "nocmd",
                {"name": "echo", "risk": "L1"},
            )
            bad_json = Path(temp) / "broken"
            bad_json.mkdir()
            (bad_json / "skill.json").write_text("{not json", encoding="utf-8")
            with self.assertRaises(SkillManifestError) as cmd_err:
                load_skill_manifest(no_command)
            self.assertEqual(cmd_err.exception.code, "invalid_command")
            with self.assertRaises(SkillManifestError) as json_err:
                load_skill_manifest(bad_json / "skill.json")
            self.assertEqual(json_err.exception.code, "invalid_json")

    def test_discover_skills_from_configurable_directory(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            _write_manifest(
                root / "alpha",
                {"name": "alpha", "risk": "L0", "command": sys.executable, "args": ["-c", "pass"]},
            )
            _write_manifest(
                root / "beta",
                {"name": "beta.tool", "risk": "L2", "command": "/bin/sh", "args": ["worker.sh"]},
            )
            (root / "ignored").mkdir()
            found = discover_skills(root)
            names = sorted(item.name for item in found)
            self.assertEqual(names, ["alpha", "beta.tool"])


class StdioRpcWorkerTests(unittest.TestCase):
    def setUp(self) -> None:
        self._temp = tempfile.TemporaryDirectory()
        self.root = Path(self._temp.name)
        self.python_worker = _write_executable(self.root / "python_worker.py", PYTHON_WORKER)
        self.shell_worker = _write_executable(self.root / "shell_worker.sh", SHELL_WORKER)

    def tearDown(self) -> None:
        self._temp.cleanup()
        _assert_no_zombies(self)

    def _python_worker(self, timeout_seconds: float = 2.0) -> StdioRpcWorker:
        return StdioRpcWorker(
            command=sys.executable,
            args=("-u", str(self.python_worker)),
            timeout_seconds=timeout_seconds,
        )

    def test_extension_worker_is_stdio_rpc_worker(self) -> None:
        self.assertTrue(issubclass(ExtensionWorker, StdioRpcWorker) or ExtensionWorker is StdioRpcWorker)

    def test_python_worker_roundtrip_and_stays_warm(self) -> None:
        with self._python_worker() as worker:
            first = worker.call("echo", {"hello": "world"})
            pid = worker.pid
            second = worker.call("ping", {"n": 2})
            self.assertTrue(first["ok"])
            self.assertEqual(first["result"]["echo"], {"hello": "world"})
            self.assertTrue(second["ok"])
            self.assertEqual(second["result"]["n"], 2)
            self.assertEqual(worker.pid, pid)
            self.assertIsNotNone(pid)

    def test_shell_worker_roundtrip(self) -> None:
        with StdioRpcWorker(command="/bin/sh", args=(str(self.shell_worker),), timeout_seconds=2.0) as worker:
            result = worker.call("ping", {})
            self.assertTrue(result["ok"])
            self.assertEqual(result["result"]["runtime"], "sh")

    def test_structured_error_passthrough(self) -> None:
        with self._python_worker() as worker:
            result = worker.call("fail", {})
            self.assertFalse(result["ok"])
            self.assertEqual(result["error"]["code"], -32001)
            self.assertEqual(result["error"]["message"], "skill failed")
            self.assertEqual(result["error"]["data"], {"reason": "boom"})
            follow = worker.call("ping", {})
            self.assertTrue(follow["ok"])

    def test_timeout_kills_and_reaps_then_next_call_respawns(self) -> None:
        host_pid = os.getpid()
        with self._python_worker(timeout_seconds=0.15) as worker:
            worker.call("ping", {})
            hung_pid = worker.pid
            started = time.perf_counter()
            timed_out = worker.call("hang", {"seconds": 30})
            elapsed = time.perf_counter() - started
            self.assertFalse(timed_out["ok"])
            self.assertEqual(timed_out["error"]["code"], "timeout")
            self.assertLess(elapsed, 1.0)
            self.assertEqual(os.getpid(), host_pid)
            if hung_pid is not None:
                with self.assertRaises(ProcessLookupError):
                    os.kill(hung_pid, 0)
            _assert_no_zombies(self)
            recovered = worker.call("ping", {})
            self.assertTrue(recovered["ok"])
            self.assertNotEqual(worker.pid, hung_pid)

    def test_hard_crash_keeps_host_alive_and_respawns(self) -> None:
        host_pid = os.getpid()
        with self._python_worker() as worker:
            worker.call("ping", {})
            crashed_pid = worker.pid
            crashed = worker.call("crash", {})
            self.assertFalse(crashed["ok"])
            self.assertEqual(crashed["error"]["code"], "worker_crash")
            self.assertEqual(os.getpid(), host_pid)
            if crashed_pid is not None:
                with self.assertRaises(ProcessLookupError):
                    os.kill(crashed_pid, 0)
            _assert_no_zombies(self)
            recovered = worker.call("ping", {})
            self.assertTrue(recovered["ok"])
            self.assertNotEqual(worker.pid, crashed_pid)

    def test_close_terminates_and_reaps_worker(self) -> None:
        worker = self._python_worker()
        worker.call("ping", {})
        pid = worker.pid
        worker.close()
        worker.close()
        self.assertIsNone(worker.pid)
        if pid is not None:
            with self.assertRaises(ProcessLookupError):
                os.kill(pid, 0)
        _assert_no_zombies(self)


class ExtensionManagerTests(unittest.TestCase):
    def test_manager_discovers_and_invokes_skill(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            worker_path = _write_executable(root / "python_worker.py", PYTHON_WORKER)
            _write_manifest(
                root / "echo",
                {
                    "name": "echo",
                    "risk": "L0",
                    "command": sys.executable,
                    "args": ["-u", str(worker_path)],
                    "timeout_seconds": 2.0,
                },
            )
            with ExtensionManager(skills_dir=root) as manager:
                manifests = manager.discover()
                self.assertEqual([item.name for item in manifests], ["echo"])
                result = manager.call("echo", "ping", {"n": 7})
                self.assertTrue(result["ok"])
                self.assertEqual(result["result"]["n"], 7)
                missing = manager.call("missing", "ping", {})
                self.assertFalse(missing["ok"])
                self.assertEqual(missing["error"]["code"], "unknown_skill")

    def test_manager_rejects_malformed_manifest_during_discover(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            _write_manifest(
                root / "bad",
                {"name": "BAD", "risk": "L0", "command": sys.executable},
            )
            manager = ExtensionManager(skills_dir=root)
            with self.assertRaises(SkillManifestError) as raised:
                manager.discover()
            self.assertEqual(raised.exception.code, "invalid_name")
            manager.close()


if __name__ == "__main__":
    unittest.main()
