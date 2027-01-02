from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from pathlib import Path

from shufu.v2.daemon import DEFAULT_HOST, process_alive, read_pid_record
from shufu.v2.node_duplex import (
    CONTROL_FRAME_BUDGET,
    DEFAULT_NODE_PORT,
    MAX_FRAME_BYTES,
    FrameError,
    NodeDuplexService,
    encode_frame,
    parse_frame,
)
from shufu.v2.pairing import PAIRING_TTL_SECONDS, PairingAuthority, PairingError, generate_pairing_code


NODE_ID = "esp32-sim"
BUFFER_SIZE = 1024


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind((DEFAULT_HOST, 0))
        return int(sock.getsockname()[1])


def _http_json(method: str, url: str, payload: dict | None = None, timeout: float = 5.0) -> dict:
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    headers = {"Content-Type": "application/json"} if payload is not None else {}
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


class SimulatedEsp32:
    """LAN node client with a 1024-byte fixed receive buffer."""

    def __init__(self, host: str, port: int) -> None:
        self.host = host
        self.port = int(port)
        self.sock: socket.socket | None = None
        self.buffer = bytearray(BUFFER_SIZE)
        self._pending = bytearray()
        self.token: str | None = None
        self.last_seq = 0
        self.commands: list[dict] = []
        self.overflows = 0
        self.errors: list[str] = []

    def connect(self) -> None:
        sock = socket.create_connection((self.host, self.port), timeout=3)
        sock.settimeout(3)
        self.sock = sock
        self._pending = bytearray()

    def close(self) -> None:
        if self.sock is None:
            return
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            self.sock.close()
        except OSError:
            pass
        self.sock = None

    def send(self, payload: dict) -> None:
        assert self.sock is not None
        frame = encode_frame(payload)
        if len(frame) > BUFFER_SIZE:
            self.overflows += 1
            raise AssertionError("client attempted to send a frame over 1024 bytes")
        self.sock.sendall(frame)

    def read_frame(self) -> dict | None:
        assert self.sock is not None
        while True:
            newline = self._pending.find(b"\n")
            if newline >= 0:
                raw = bytes(self._pending[: newline + 1])
                del self._pending[: newline + 1]
                if len(raw) > BUFFER_SIZE:
                    self.overflows += 1
                    raise AssertionError("received frame exceeded 1024-byte buffer")
                self.buffer[: len(raw)] = raw
                return parse_frame(raw)
            if len(self._pending) >= BUFFER_SIZE:
                self.overflows += 1
                raise AssertionError("receive buffer overflow")
            chunk = self.sock.recv(BUFFER_SIZE)
            if not chunk:
                return None
            room = BUFFER_SIZE - len(self._pending)
            if len(chunk) > room and b"\n" not in self._pending and b"\n" not in chunk[:room]:
                self.overflows += 1
                raise AssertionError("receive buffer overflow")
            self._pending.extend(chunk)

    def pair(self, code: str, caps: list[str] | None = None) -> dict:
        self.connect()
        self.send(
            {
                "t": "pair",
                "code": code,
                "id": NODE_ID,
                "caps": caps or ["gpio.set"],
            }
        )
        reply = self._expect("ok")
        self.token = str(reply["token"])
        self._drain_control()
        return reply

    def reconnect(self) -> dict:
        self.connect()
        self.send(
            {
                "t": "hello",
                "token": self.token,
                "id": NODE_ID,
                "last_seq": self.last_seq,
                "caps": ["gpio.set"],
            }
        )
        reply = self._expect("ok")
        return reply

    def pump(self, *, until_seq: int | None = None, limit: int | None = None, timeout: float = 5.0) -> None:
        deadline = time.time() + timeout
        seen = 0
        while time.time() < deadline:
            if until_seq is not None and self.last_seq >= until_seq:
                return
            if limit is not None and seen >= limit:
                return
            assert self.sock is not None
            self.sock.settimeout(max(0.05, deadline - time.time()))
            try:
                frame = self.read_frame()
            except socket.timeout:
                continue
            if frame is None:
                return
            self._handle(frame)
            if frame.get("t") == "cmd":
                seen += 1
        if until_seq is not None and self.last_seq < until_seq:
            raise TimeoutError(f"timed out waiting for seq {until_seq}, last_seq={self.last_seq}")

    def _expect(self, kind: str) -> dict:
        deadline = time.time() + 3
        while time.time() < deadline:
            frame = self.read_frame()
            if frame is None:
                break
            if frame.get("t") == kind:
                return frame
            self._handle(frame)
        raise AssertionError(f"did not receive {kind} frame")

    def _drain_control(self, window: float = 0.2) -> None:
        assert self.sock is not None
        deadline = time.time() + window
        while time.time() < deadline:
            self.sock.settimeout(max(0.01, deadline - time.time()))
            try:
                frame = self.read_frame()
            except socket.timeout:
                return
            if frame is None:
                return
            self._handle(frame)

    def _handle(self, frame: dict) -> None:
        kind = frame.get("t")
        if kind == "ping":
            self.send({"t": "pong", "n": frame.get("n")})
            return
        if kind == "err":
            self.errors.append(str(frame.get("e")))
            return
        if kind != "cmd":
            return
        seq = int(frame.get("seq") or 0)
        if seq <= self.last_seq:
            return
        if seq != self.last_seq + 1 and self.last_seq != 0:
            # Allow the first command after a reconnect to continue the cursor.
            if seq < self.last_seq + 1:
                return
        self.commands.append(frame)
        self.last_seq = seq
        self.send({"t": "ack", "seq": seq})


class PairingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.now = 1_000.0
        self.authority = PairingAuthority(
            Path(self.temp.name) / "pairing.sqlite",
            clock=lambda: self.now,
        )

    def tearDown(self) -> None:
        self.authority.close()
        self.temp.cleanup()

    def test_generate_six_digit_code(self) -> None:
        codes = {generate_pairing_code() for _ in range(20)}
        issued = self.authority.issue_code()
        self.assertEqual(len(issued["code"]), 6)
        self.assertTrue(issued["code"].isdigit())
        self.assertEqual(issued["ttl_seconds"], PAIRING_TTL_SECONDS)
        for code in codes:
            self.assertEqual(len(code), 6)
            self.assertTrue(code.isdigit())

    def test_code_expires_after_sixty_seconds(self) -> None:
        issued = self.authority.issue_code()
        self.now += 59.0
        self.authority.consume_code(issued["code"])
        issued = self.authority.issue_code()
        self.now += 60.0
        with self.assertRaises(PairingError):
            self.authority.consume_code(issued["code"])
        self.assertIsNone(self.authority.current_code())

    def test_code_is_one_time(self) -> None:
        issued = self.authority.issue_code()
        self.authority.consume_code(issued["code"])
        with self.assertRaises(PairingError):
            self.authority.consume_code(issued["code"])
        token = self.authority.issue_token(NODE_ID)
        self.assertTrue(self.authority.verify_token(NODE_ID, token))
        self.assertFalse(self.authority.verify_token(NODE_ID, "deadbeef"))


class FrameAndDuplexTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.home = Path(self.temp.name)
        self.port = _free_port()
        self.service = NodeDuplexService(self.home, host=DEFAULT_HOST, port=self.port)
        self.service.start()

    def tearDown(self) -> None:
        self.service.stop()
        self.temp.cleanup()

    def test_default_node_port_is_7879(self) -> None:
        self.assertEqual(DEFAULT_NODE_PORT, 7879)

    def test_standard_control_frame_budget(self) -> None:
        frame = encode_frame({"t": "cmd", "seq": 1, "op": "gpio.set", "pin": 2, "v": 1})
        self.assertLessEqual(len(frame), CONTROL_FRAME_BUDGET)
        self.assertLessEqual(len(frame), MAX_FRAME_BYTES)
        parsed = parse_frame(frame)
        self.assertEqual(parsed["op"], "gpio.set")

    def test_frames_over_1024_bytes_are_rejected(self) -> None:
        with self.assertRaises(FrameError):
            encode_frame({"t": "cmd", "blob": "x" * 1100})
        with self.assertRaises(FrameError):
            parse_frame(b'{"t":"cmd","blob":"' + b"x" * 1100 + b'"}\n')
        client = socket.create_connection((DEFAULT_HOST, self.port), timeout=2)
        try:
            client.sendall(b"x" * 1025)
            client.settimeout(2)
            data = client.recv(1024)
            self.assertIn(b"err", data)
        finally:
            client.close()

    def test_unauthenticated_node_is_rejected(self) -> None:
        client = socket.create_connection((DEFAULT_HOST, self.port), timeout=2)
        try:
            client.sendall(encode_frame({"t": "hello", "id": NODE_ID, "token": "nope"}))
            client.settimeout(2)
            reply = parse_frame(client.recv(1024))
            self.assertEqual(reply["t"], "err")
            self.assertEqual(reply["e"], "auth")
        finally:
            client.close()
        stranger = socket.create_connection((DEFAULT_HOST, self.port), timeout=2)
        try:
            stranger.sendall(encode_frame({"t": "cmd", "seq": 1, "op": "gpio.set"}))
            stranger.settimeout(2)
            reply = parse_frame(stranger.recv(1024))
            self.assertEqual(reply["t"], "err")
        finally:
            stranger.close()

    def test_pair_report_caps_and_push_commands(self) -> None:
        code = self.service.pairing.ensure_code()["code"]
        node = SimulatedEsp32(DEFAULT_HOST, self.port)
        try:
            node.pair(code)
            self.service.push_command(NODE_ID, "gpio.set", {"pin": 2, "value": 1})
            node.pump(until_seq=1)
            self.assertEqual(len(node.commands), 1)
            self.assertEqual(node.commands[0]["op"], "gpio.set")
            listed = {item["id"]: item for item in self.service.list_nodes()}
            self.assertEqual(listed[NODE_ID]["status"], "online")
            self.assertIn("gpio.set", listed[NODE_ID]["caps"])
        finally:
            node.close()

    def test_seq_dedup_and_reconnect_resume(self) -> None:
        code = self.service.pairing.ensure_code()["code"]
        node = SimulatedEsp32(DEFAULT_HOST, self.port)
        try:
            node.pair(code)
            for index in range(10):
                self.service.push_command(NODE_ID, "gpio.set", {"pin": 2, "value": index % 2})
            node.pump(until_seq=4)
            node.close()
            time.sleep(0.05)
            for index in range(10, 15):
                self.service.push_command(NODE_ID, "gpio.set", {"pin": 2, "value": index % 2})
            node.reconnect()
            node.pump(until_seq=15)
            seqs = [int(item["seq"]) for item in node.commands]
            self.assertEqual(seqs, list(range(1, 16)))
            self.assertEqual(len(seqs), len(set(seqs)))
        finally:
            node.close()

    def test_offline_queue_survives_restart(self) -> None:
        code = self.service.pairing.ensure_code()["code"]
        node = SimulatedEsp32(DEFAULT_HOST, self.port)
        node.pair(code)
        token = node.token
        node.close()
        time.sleep(0.05)
        self.service.push_command(NODE_ID, "gpio.set", {"pin": 4, "value": 1})
        self.service.push_command(NODE_ID, "gpio.set", {"pin": 4, "value": 0})
        queued = self.service.queued_commands(NODE_ID)
        self.assertEqual([item["seq"] for item in queued], [1, 2])
        self.service.stop()

        restarted = NodeDuplexService(self.home, host=DEFAULT_HOST, port=self.port)
        restarted.start()
        self.service = restarted
        resumed = SimulatedEsp32(DEFAULT_HOST, self.port)
        resumed.token = token
        try:
            resumed.reconnect()
            resumed.pump(until_seq=2)
            self.assertEqual([item["seq"] for item in resumed.commands], [1, 2])
            self.assertEqual(restarted.queued_commands(NODE_ID, after_seq=0)[0]["seq"], 1)
        finally:
            resumed.close()


class LiveShufudDuplexTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.home = Path(self.temp.name)
        (self.home / "skills").mkdir()
        self.http_port = _free_port()
        self.node_port = _free_port()
        env = os.environ.copy()
        env["SHUFU_HOME"] = str(self.home)
        env["SHUFU_NODE_PORT"] = str(self.node_port)
        env["SHUFU_NODE_HOST"] = DEFAULT_HOST
        self.proc = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "shufu.v2.daemon",
                "--home",
                str(self.home),
                "--host",
                DEFAULT_HOST,
                "--port",
                str(self.http_port),
                "--idle-seconds",
                "0",
            ],
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        self.base = f"http://{DEFAULT_HOST}:{self.http_port}"
        deadline = time.time() + 5
        while time.time() < deadline:
            try:
                health = _http_json("GET", self.base + "/v2/health")
                if health.get("status") == "ok":
                    return
            except Exception:
                time.sleep(0.05)
        self.fail("shufud did not become ready")

    def tearDown(self) -> None:
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=2)
        record = read_pid_record(self.home)
        if record and record.get("pid") and process_alive(int(record["pid"])):
            os.kill(int(record["pid"]), 9)
        self.temp.cleanup()

    def test_live_pair_push_cut_reconnect_and_nodes(self) -> None:
        pairing = _http_json("GET", self.base + "/v2/pairing")
        self.assertEqual(len(pairing["code"]), 6)
        node = SimulatedEsp32(DEFAULT_HOST, self.node_port)
        try:
            node.pair(pairing["code"], caps=["gpio.set"])
            for index in range(50):
                _http_json(
                    "POST",
                    self.base + f"/v2/nodes/{NODE_ID}/commands",
                    {"op": "gpio.set", "args": {"pin": 2, "value": index % 2}},
                )
                if index == 24:
                    node.pump(until_seq=25)
                    self.assertEqual(node.last_seq, 25)
                    node.close()
            node.reconnect()
            node.pump(until_seq=50, timeout=8)
            seqs = [int(item["seq"]) for item in node.commands]
            self.assertEqual(seqs, list(range(1, 51)))
            self.assertEqual(len(set(seqs)), 50)
            self.assertEqual(node.overflows, 0)
            nodes = _http_json("GET", self.base + "/v2/nodes")["nodes"]
            remote = next(item for item in nodes if item["id"] == NODE_ID)
            self.assertEqual(remote["status"], "online")
            deadline = time.time() + 3
            while remote.get("rtt_ms") is None and time.time() < deadline:
                node._drain_control(window=0.3)
                remote = next(
                    item
                    for item in _http_json("GET", self.base + "/v2/nodes")["nodes"]
                    if item["id"] == NODE_ID
                )
            self.assertIsNotNone(remote.get("rtt_ms"))
            self.assertGreaterEqual(float(remote["rtt_ms"]), 0.0)
        finally:
            node.close()


class PerfTests(unittest.TestCase):
    def test_parse_throughput_and_local_push_latency(self) -> None:
        frames = [
            encode_frame({"t": "cmd", "seq": index, "op": "gpio.set", "pin": 2, "v": index % 2})
            for index in range(1, 10001)
        ]
        started = time.perf_counter()
        for frame in frames:
            parse_frame(frame)
        elapsed = time.perf_counter() - started
        rate = 10000 / elapsed
        self.assertGreaterEqual(rate, 50000)

        temp = tempfile.TemporaryDirectory()
        port = _free_port()
        service = NodeDuplexService(temp.name, host=DEFAULT_HOST, port=port)
        service.start()
        node = SimulatedEsp32(DEFAULT_HOST, port)
        try:
            node.pair(service.pairing.ensure_code()["code"])
            samples: list[float] = []
            for index in range(40):
                begin = time.perf_counter()
                service.push_command(NODE_ID, "gpio.set", {"pin": 2, "value": index % 2})
                node.pump(until_seq=index + 1)
                samples.append((time.perf_counter() - begin) * 1000.0)
            samples.sort()
            p50 = samples[len(samples) // 2]
            self.assertLessEqual(p50, 1.0)
        finally:
            node.close()
            service.stop()
            temp.cleanup()


if __name__ == "__main__":
    unittest.main()
