from __future__ import annotations

import json
import os
import socket
import stat
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from shufu.runtimes.streaming import DELTA, DONE, StreamChunk
from shufu.v2.daemon import (
    DEFAULT_HOST,
    DEFAULT_PORT,
    ensure_daemon_running,
    pid_path,
    port_is_free,
    process_alive,
    read_pid_record,
)
from shufu.v2.extensions import ExtensionManager
from shufu.v2.friday_core import ChatEvent, FridayCore
from shufu.v2.http_api import build_compat_router, encode_sse, make_server
from shufu.v2.store import StateStore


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


class ScriptedRouter:
    def __init__(
        self,
        deltas: list[str] | None = None,
        error: str | None = None,
        turns: list[list[str]] | None = None,
    ) -> None:
        self.turns = turns if turns is not None else [list(deltas or [])]
        self.error = error
        self.calls: list[list[dict]] = []

    def stream_chat(self, messages, model=None):
        self.calls.append([dict(item) for item in messages])
        if self.error:
            yield StreamChunk(type="error", error=self.error)
            return
        index = min(len(self.calls) - 1, len(self.turns) - 1)
        for delta in self.turns[index]:
            yield StreamChunk(type=DELTA, delta=delta)
        yield StreamChunk(type=DONE)


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind((DEFAULT_HOST, 0))
        return int(sock.getsockname()[1])


def _write_skill(skills_dir: Path, name: str, risk: str) -> Path:
    skill_dir = skills_dir / name
    skill_dir.mkdir(parents=True, exist_ok=True)
    worker = skill_dir / "worker.py"
    worker.write_text(SKILL_WORKER, encoding="utf-8")
    worker.chmod(worker.stat().st_mode | stat.S_IEXEC)
    manifest = {
        "name": name,
        "risk": risk,
        "command": sys.executable,
        "args": [str(worker)],
        "description": f"{risk} test skill",
    }
    (skill_dir / "skill.json").write_text(json.dumps(manifest), encoding="utf-8")
    return skill_dir / "executions.txt"


def _request(method: str, url: str, payload: dict | None = None, timeout: float = 5.0):
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    headers = {"Content-Type": "application/json"} if payload is not None else {}
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(request, timeout=timeout) as response:
        body = response.read()
        return response.status, response.headers, body


def _parse_sse(raw: bytes) -> list[tuple[str, dict]]:
    events: list[tuple[str, dict]] = []
    current_event = "message"
    data_lines: list[str] = []
    for line in raw.decode("utf-8").splitlines():
        if line.startswith("event:"):
            current_event = line[6:].strip()
        elif line.startswith("data:"):
            data_lines.append(line[5:].strip())
        elif line == "":
            if data_lines:
                events.append((current_event, json.loads("\n".join(data_lines))))
            current_event = "message"
            data_lines = []
    if data_lines:
        events.append((current_event, json.loads("\n".join(data_lines))))
    return events


class InProcessServer:
    def __init__(self, home: Path, router: ScriptedRouter | None = None) -> None:
        self.home = home
        self.store = StateStore(home / "v2" / "state.sqlite")
        self.core = FridayCore(
            self.store,
            models=router or ScriptedRouter(["hello", " world"]),
            extensions=ExtensionManager(home / "skills"),
        )
        self.compat = build_compat_router(home)
        self.server = make_server(DEFAULT_HOST, 0, self.core, self.compat)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        host, port = self.server.server_address[:2]
        self.base = f"http://{host}:{port}"

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.core.close()
        self.store.close()
        close = getattr(self.compat.node.memory, "close", None)
        if callable(close):
            close()
        self.thread.join(timeout=2)


class V2DaemonUnitTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.home = Path(self.temp.name)
        (self.home / "skills").mkdir()

    def tearDown(self) -> None:
        self.temp.cleanup()

    def test_default_listen_address_is_loopback_7878(self) -> None:
        self.assertEqual(DEFAULT_HOST, "127.0.0.1")
        self.assertEqual(DEFAULT_PORT, 7878)

    def test_sse_frame_format(self) -> None:
        frame = encode_sse(ChatEvent("delta", {"text": "你好"}))
        self.assertEqual(frame, 'event: delta\ndata: {"text":"你好"}\n\n'.encode("utf-8"))
        self.assertTrue(frame.endswith(b"\n\n"))

    def test_health_nodes_and_compat_mount(self) -> None:
        server = InProcessServer(self.home)
        try:
            status, _, body = _request("GET", server.base + "/v2/health")
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(body)["status"], "ok")

            status, _, body = _request("GET", server.base + "/v2/nodes")
            self.assertEqual(status, 200)
            nodes = json.loads(body)["nodes"]
            self.assertEqual(nodes[0]["id"], "local")

            status, _, body = _request("GET", server.base + "/shufu/v1/capabilities")
            self.assertEqual(status, 200)
            caps = json.loads(body)
            self.assertEqual(caps["protocol_version"], "0.2")
            self.assertTrue(caps["agent"]["http_transport"])
        finally:
            server.close()

    def test_chat_streams_delta_then_done(self) -> None:
        server = InProcessServer(self.home, ScriptedRouter(["Hel", "lo"]))
        try:
            status, headers, body = _request(
                "POST",
                server.base + "/v2/chat",
                {"session_id": "s1", "input": "hi"},
            )
            self.assertEqual(status, 200)
            self.assertIn("text/event-stream", headers.get("Content-Type", ""))
            events = _parse_sse(body)
            self.assertEqual([name for name, _ in events], ["delta", "delta", "done"])
            self.assertEqual(events[0][1]["text"], "Hel")
            self.assertEqual(events[1][1]["text"], "lo")
            self.assertTrue(events[2][1]["ok"])
        finally:
            server.close()

    def test_l0_tool_executes_during_chat(self) -> None:
        counter = _write_skill(self.home / "skills", "clock.now", "L0")
        server = InProcessServer(self.home)
        try:
            _, _, body = _request(
                "POST",
                server.base + "/v2/chat",
                {
                    "input": "what time is it",
                    "tool": {"name": "clock.now", "arguments": {"tz": "utc"}},
                },
            )
            events = _parse_sse(body)
            names = [name for name, _ in events]
            self.assertEqual(names[0], "tool")
            self.assertEqual(names[-1], "done")
            self.assertIn("delta", names)
            self.assertTrue(events[0][1]["ok"])
            self.assertEqual(counter.read_text(encoding="utf-8"), "1")
            follow_up = "".join(item[1].get("text", "") for item in events if item[0] == "delta")
            self.assertEqual(follow_up, "hello world")
            self.assertNotIn("<tool_call>", follow_up)
        finally:
            server.close()

    def test_l1_tool_runs_with_active_lease_and_waits_without_one(self) -> None:
        counter = _write_skill(self.home / "skills", "lamp.dim", "L1")
        server = InProcessServer(self.home)
        try:
            _, _, body = _request(
                "POST",
                server.base + "/v2/chat",
                {"session_id": "lease", "input": "dim", "tool": {"name": "lamp.dim", "arguments": {}}},
            )
            events = _parse_sse(body)
            self.assertEqual(events[0][0], "approval_pending")
            self.assertFalse(counter.exists())

            server.core.store.grant_lease("lamp.dim", ttl_seconds=60, session_id="lease")
            _, _, body = _request(
                "POST",
                server.base + "/v2/chat",
                {"session_id": "lease", "input": "dim", "tool": {"name": "lamp.dim", "arguments": {}}},
            )
            events = _parse_sse(body)
            self.assertEqual(events[0][0], "tool")
            self.assertEqual(events[-1][0], "done")
            self.assertEqual(counter.read_text(encoding="utf-8"), "1")
        finally:
            server.close()

    def test_l2_chat_emits_approval_pending_without_blocking(self) -> None:
        counter = _write_skill(self.home / "skills", "desk.lamp", "L2")
        server = InProcessServer(self.home)
        try:
            started = time.perf_counter()
            _, _, body = _request(
                "POST",
                server.base + "/v2/chat",
                {
                    "session_id": "l2",
                    "input": "turn on the lamp",
                    "tool": {"name": "desk.lamp", "arguments": {"on": True}},
                },
            )
            elapsed = time.perf_counter() - started
            events = _parse_sse(body)
            self.assertEqual([name for name, _ in events], ["approval_pending", "done"])
            self.assertEqual(events[0][1]["risk_level"], "L2")
            self.assertEqual(events[1][1]["approval_pending"], events[0][1]["id"])
            self.assertLess(elapsed, 2.0)
            self.assertFalse(counter.exists())
        finally:
            server.close()

    def test_duplicate_l2_approval_executes_once(self) -> None:
        counter = _write_skill(self.home / "skills", "desk.lamp", "L2")
        server = InProcessServer(self.home)
        try:
            _, _, body = _request(
                "POST",
                server.base + "/v2/chat",
                {
                    "input": "lamp",
                    "tool": {"name": "desk.lamp", "arguments": {"on": True}},
                },
            )
            ticket_id = _parse_sse(body)[0][1]["id"]
            status, _, first = _request(
                "POST",
                server.base + f"/v2/approvals/{ticket_id}",
                {"approved": True},
            )
            self.assertEqual(status, 200)
            first_payload = json.loads(first)
            self.assertTrue(first_payload["executed"])
            status, _, second = _request(
                "POST",
                server.base + f"/v2/approvals/{ticket_id}",
                {"approved": True},
            )
            second_payload = json.loads(second)
            self.assertFalse(second_payload["executed"])
            self.assertEqual(second_payload["status"], "EXECUTED")
            self.assertEqual(counter.read_text(encoding="utf-8"), "1")
        finally:
            server.close()

    def test_model_tool_call_markup_triggers_l2_pending(self) -> None:
        _write_skill(self.home / "skills", "desk.lamp", "L2")
        markup = '<tool_call>{"name":"desk.lamp","arguments":{"on":true}}</tool_call>'
        server = InProcessServer(self.home, ScriptedRouter([markup]))
        try:
            _, _, body = _request(
                "POST",
                server.base + "/v2/chat",
                {"input": "please"},
            )
            events = _parse_sse(body)
            visible = "".join(item[1].get("text", "") for item in events if item[0] == "delta")
            self.assertNotIn("<tool_call>", visible)
            self.assertEqual([name for name, _ in events if name != "delta"], ["approval_pending", "done"])
        finally:
            server.close()

    def test_repeated_pending_l2_reuses_ticket_until_terminal(self) -> None:
        _write_skill(self.home / "skills", "desk.lamp", "L2")
        server = InProcessServer(self.home)
        payload = {
            "session_id": "reuse",
            "input": "lamp",
            "tool": {"name": "desk.lamp", "arguments": {"on": True}},
        }
        try:
            _, _, first = _request("POST", server.base + "/v2/chat", payload)
            _, _, second = _request("POST", server.base + "/v2/chat", payload)
            first_id = _parse_sse(first)[0][1]["id"]
            second_id = _parse_sse(second)[0][1]["id"]
            self.assertEqual(first_id, second_id)

            _request(
                "POST",
                server.base + f"/v2/approvals/{first_id}",
                {"approved": True},
            )
            _, _, third = _request("POST", server.base + "/v2/chat", payload)
            third_id = _parse_sse(third)[0][1]["id"]
            self.assertNotEqual(third_id, first_id)
            self.assertEqual(_parse_sse(third)[0][1]["status"], "PENDING")
        finally:
            server.close()

    def test_crash_window_does_not_retry_claimed_skill(self) -> None:
        counter = _write_skill(self.home / "skills", "desk.lamp", "L2")
        server = InProcessServer(self.home)
        try:
            _, _, body = _request(
                "POST",
                server.base + "/v2/chat",
                {
                    "session_id": "crash",
                    "input": "lamp",
                    "tool": {"name": "desk.lamp", "arguments": {"on": True}},
                },
            )
            ticket_id = _parse_sse(body)[0][1]["id"]
            server.core.store.approve_ticket(ticket_id, True)
            server.core.store.mark_executed(ticket_id)
            status, _, raw = _request(
                "POST",
                server.base + f"/v2/approvals/{ticket_id}",
                {"approved": True},
            )
            payload = json.loads(raw)
            self.assertEqual(status, 200)
            self.assertFalse(payload["executed"])
            self.assertFalse(payload["retry"])
            self.assertEqual(payload["status"], "EXECUTED")
            self.assertIn("will not be retried", payload["detail"])
            self.assertFalse(counter.exists())
        finally:
            server.close()

    def test_l0_model_tool_call_hides_markup_and_streams_follow_up(self) -> None:
        counter = _write_skill(self.home / "skills", "clock.now", "L0")
        markup = '<tool_call>{"name":"clock.now","arguments":{"tz":"utc"}}</tool_call>'
        router = ScriptedRouter(turns=[[markup], ["It is ", "noon."]])
        server = InProcessServer(self.home, router)
        try:
            _, _, body = _request(
                "POST",
                server.base + "/v2/chat",
                {"session_id": "l0-follow", "input": "time?"},
            )
            events = _parse_sse(body)
            visible = "".join(item[1].get("text", "") for item in events if item[0] == "delta")
            self.assertNotIn("<tool_call>", visible)
            self.assertEqual(visible, "It is noon.")
            self.assertEqual(events[0][0], "tool")
            self.assertEqual(counter.read_text(encoding="utf-8"), "1")
            self.assertGreaterEqual(len(router.calls), 2)
            tool_messages = [item for item in router.calls[1] if item.get("role") == "tool"]
            self.assertTrue(tool_messages)
        finally:
            server.close()

    def test_next_chat_turn_sees_approved_tool_result(self) -> None:
        _write_skill(self.home / "skills", "desk.lamp", "L2")
        router = ScriptedRouter(turns=[["ack"]])
        server = InProcessServer(self.home, router)
        try:
            _, _, body = _request(
                "POST",
                server.base + "/v2/chat",
                {
                    "session_id": "after-approve",
                    "input": "lamp",
                    "tool": {"name": "desk.lamp", "arguments": {"on": True}},
                },
            )
            ticket_id = _parse_sse(body)[0][1]["id"]
            _request(
                "POST",
                server.base + f"/v2/approvals/{ticket_id}",
                {"approved": True},
            )
            _, _, follow = _request(
                "POST",
                server.base + "/v2/chat",
                {"session_id": "after-approve", "input": "did it work?"},
            )
            events = _parse_sse(follow)
            self.assertEqual(events[0][1]["text"], "ack")
            roles = [item.get("role") for item in router.calls[-1]]
            self.assertIn("tool", roles)
            tool_blob = next(item["content"] for item in router.calls[-1] if item.get("role") == "tool")
            self.assertIn(ticket_id, tool_blob)
        finally:
            server.close()


class V2DaemonProcessTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.home = Path(self.temp.name)
        (self.home / "skills").mkdir()
        self.port = _free_port()
        self._pids: list[int] = []

    def tearDown(self) -> None:
        record = read_pid_record(self.home)
        pid = int(record["pid"]) if record and record.get("pid") else 0
        if pid and process_alive(pid):
            os.kill(pid, 15)
            deadline = time.time() + 2
            while time.time() < deadline and process_alive(pid):
                time.sleep(0.05)
            if process_alive(pid):
                os.kill(pid, 9)
        if pid:
            try:
                os.waitpid(pid, 0)
            except ChildProcessError:
                pass
        self.temp.cleanup()

    def test_lazy_start_lock_serializes_concurrent_callers(self) -> None:
        results: list[object] = []
        errors: list[BaseException] = []

        def starter() -> None:
            try:
                results.append(
                    ensure_daemon_running(
                        home=self.home,
                        host=DEFAULT_HOST,
                        port=self.port,
                        idle_seconds=30,
                    )
                )
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=starter) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=8)
        self.assertEqual(errors, [])
        self.assertEqual(len(results), 4)
        pids = {item.pid for item in results}  # type: ignore[attr-defined]
        self.assertEqual(len(pids), 1)
        record = read_pid_record(self.home)
        self.assertIsNotNone(record)
        self.assertEqual(int(record["pid"]), next(iter(pids)))
        status, _, body = _request("GET", f"http://{DEFAULT_HOST}:{self.port}/v2/health")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["status"], "ok")

    def test_idle_sleep_exits_and_removes_pid_file(self) -> None:
        endpoint = ensure_daemon_running(
            home=self.home,
            host=DEFAULT_HOST,
            port=self.port,
            idle_seconds=1,
        )
        self.assertTrue(pid_path(self.home).is_file())
        self.assertTrue(process_alive(int(endpoint.pid or 0)))
        pid = int(endpoint.pid or 0)
        deadline = time.time() + 4
        while time.time() < deadline and (pid_path(self.home).exists() or process_alive(pid)):
            try:
                os.waitpid(pid, os.WNOHANG)
            except ChildProcessError:
                pass
            time.sleep(0.05)
        self.assertFalse(pid_path(self.home).exists())
        self.assertFalse(process_alive(pid))
        self.assertTrue(port_is_free(DEFAULT_HOST, self.port))


if __name__ == "__main__":
    unittest.main()
