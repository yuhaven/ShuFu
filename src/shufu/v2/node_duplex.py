"""TCP NDJSON duplex channel for LAN nodes.

Each frame is one JSON object plus a newline and must fit in 1024 bytes so an
ESP32 fixed line buffer can parse it.  The PC can push sequenced commands; a
node that reconnects with ``last_seq`` resumes the durable queue without loss
or duplicate delivery.
"""

from __future__ import annotations

import json
import socket
import sqlite3
import threading
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from shufu.v2.pairing import PairingAuthority, PairingError

DEFAULT_NODE_HOST = "0.0.0.0"
DEFAULT_NODE_PORT = 7879
MAX_FRAME_BYTES = 1024
CONTROL_FRAME_BUDGET = 256
_PING_INTERVAL_SECONDS = 2.0
_ACCEPT_TIMEOUT_SECONDS = 0.2
_SOCKET_TIMEOUT_SECONDS = 0.5


class FrameError(ValueError):
    """Raised when an NDJSON frame is oversized or malformed."""


def encode_frame(payload: Mapping[str, Any]) -> bytes:
    """Encode one compact NDJSON frame and reject anything over 1024 bytes."""

    raw = json.dumps(dict(payload), ensure_ascii=False, separators=(",", ":")).encode("utf-8") + b"\n"
    if len(raw) > MAX_FRAME_BYTES:
        raise FrameError("frame exceeds 1024 bytes")
    return raw


def parse_frame(raw: bytes | str) -> dict[str, Any]:
    """Parse one NDJSON frame.  ``raw`` may include the trailing newline."""

    if isinstance(raw, str):
        data = raw.encode("utf-8")
    else:
        data = raw
    if data.endswith(b"\n"):
        line = data[:-1]
        framed = data
    else:
        line = data
        framed = data + b"\n"
    if len(framed) > MAX_FRAME_BYTES:
        raise FrameError("frame exceeds 1024 bytes")
    if not line:
        raise FrameError("frame must not be empty")
    try:
        payload = json.loads(line.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise FrameError("frame must be a JSON object") from exc
    if not isinstance(payload, dict):
        raise FrameError("frame must be a JSON object")
    return payload


class FrameReader:
    """Read NDJSON frames from a socket using a 1024-byte hard cap."""

    def __init__(self, sock: socket.socket) -> None:
        self.sock = sock
        self._buf = bytearray()

    def read_frame(self) -> bytes | None:
        while True:
            newline = self._buf.find(b"\n")
            if newline >= 0:
                frame = bytes(self._buf[: newline + 1])
                del self._buf[: newline + 1]
                if len(frame) > MAX_FRAME_BYTES:
                    raise FrameError("frame exceeds 1024 bytes")
                return frame
            if len(self._buf) >= MAX_FRAME_BYTES:
                raise FrameError("frame exceeds 1024 bytes")
            try:
                chunk = self.sock.recv(MAX_FRAME_BYTES)
            except socket.timeout:
                continue
            except OSError:
                return None
            if not chunk:
                return None
            self._buf.extend(chunk)
            if len(self._buf) > MAX_FRAME_BYTES and b"\n" not in self._buf:
                raise FrameError("frame exceeds 1024 bytes")


class NodeDuplexService:
    """Accept LAN node connections, pair them, and push sequenced commands."""

    def __init__(
        self,
        home: str | Path,
        *,
        host: str = DEFAULT_NODE_HOST,
        port: int = DEFAULT_NODE_PORT,
        pairing: PairingAuthority | None = None,
        clock: Callable[[], float] | None = None,
        on_activity: Callable[[], None] | None = None,
    ) -> None:
        self.home = Path(home).expanduser().resolve()
        self.home.mkdir(parents=True, exist_ok=True)
        self.host = host
        self.port = int(port)
        self._clock = clock or time.time
        self._on_activity = on_activity
        store_dir = self.home / "v2"
        store_dir.mkdir(parents=True, exist_ok=True)
        self.pairing = pairing or PairingAuthority(store_dir / "pairing.sqlite", clock=self._clock)
        self._owns_pairing = pairing is None
        self._db = sqlite3.connect(
            str(store_dir / "nodes.sqlite"),
            timeout=30.0,
            check_same_thread=False,
            isolation_level=None,
        )
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA synchronous=NORMAL")
        self._init_schema()
        self._lock = threading.RLock()
        self._sessions: dict[str, _NodeSession] = {}
        self._server: socket.socket | None = None
        self._thread: threading.Thread | None = None
        self._ping_thread: threading.Thread | None = None
        self._stopped = threading.Event()
        self.bound_host = host
        self.bound_port = int(port)

    def _init_schema(self) -> None:
        self._db.executescript(
            """
            CREATE TABLE IF NOT EXISTS nodes (
                node_id TEXT PRIMARY KEY,
                caps_json TEXT NOT NULL DEFAULT '[]',
                last_seq INTEGER NOT NULL DEFAULT 0,
                acked_seq INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS commands (
                node_id TEXT NOT NULL,
                seq INTEGER NOT NULL,
                payload_json TEXT NOT NULL,
                acked INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (node_id, seq)
            );
            """
        )

    def start(self) -> None:
        if self._thread is not None:
            return
        server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        server.bind((self.host, self.port))
        server.listen(16)
        server.settimeout(_ACCEPT_TIMEOUT_SECONDS)
        self._server = server
        bound = server.getsockname()
        self.bound_host = str(bound[0])
        self.bound_port = int(bound[1])
        self._stopped.clear()
        self.pairing.ensure_code()
        self._thread = threading.Thread(target=self._serve, name="shufu-node-duplex", daemon=True)
        self._ping_thread = threading.Thread(target=self._ping_loop, name="shufu-node-ping", daemon=True)
        self._thread.start()
        self._ping_thread.start()

    def stop(self) -> None:
        self._stopped.set()
        server = self._server
        self._server = None
        if server is not None:
            try:
                server.close()
            except OSError:
                pass
        with self._lock:
            sessions = list(self._sessions.values())
            self._sessions.clear()
        for session in sessions:
            session.close()
        if self._thread is not None:
            self._thread.join(timeout=2)
            self._thread = None
        if self._ping_thread is not None:
            self._ping_thread.join(timeout=2)
            self._ping_thread = None
        self._db.close()
        if self._owns_pairing:
            self.pairing.close()

    def list_nodes(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._db.execute(
                "SELECT node_id, caps_json, last_seq, acked_seq FROM nodes ORDER BY node_id"
            ).fetchall()
            sessions = dict(self._sessions)
        nodes: list[dict[str, Any]] = []
        for row in rows:
            node_id = str(row["node_id"])
            session = sessions.get(node_id)
            online = session is not None and session.alive
            nodes.append(
                {
                    "id": node_id,
                    "role": "node",
                    "status": "online" if online else "offline",
                    "transport": "ndjson",
                    "rtt_ms": None if session is None else session.rtt_ms,
                    "caps": json.loads(row["caps_json"]),
                    "last_seq": int(row["last_seq"]),
                    "acked_seq": int(row["acked_seq"]),
                }
            )
        return nodes

    def push_command(
        self,
        node_id: str,
        op: str,
        arguments: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Queue one command and send it immediately when the node is online."""

        node = str(node_id).strip()
        operation = str(op).strip()
        if not node:
            raise ValueError("node id must not be empty")
        if not operation:
            raise ValueError("command op must not be empty")
        args = dict(arguments or {})
        with self._lock:
            self._ensure_node_locked(node)
            row = self._db.execute(
                "SELECT last_seq FROM nodes WHERE node_id = ?",
                (node,),
            ).fetchone()
            seq = int(row["last_seq"]) + 1
            payload = _command_payload(seq, operation, args)
            encode_frame(payload)
            self._db.execute(
                "UPDATE nodes SET last_seq = ? WHERE node_id = ?",
                (seq, node),
            )
            self._db.execute(
                "INSERT INTO commands(node_id, seq, payload_json, acked) VALUES (?, ?, ?, 0)",
                (node, seq, json.dumps(payload, separators=(",", ":"))),
            )
            session = self._sessions.get(node)
        if session is not None and session.alive:
            session.send_payload(payload)
        if self._on_activity is not None:
            self._on_activity()
        return {"node_id": node, "seq": seq, "op": operation, "queued": True}

    def queued_commands(self, node_id: str, *, after_seq: int = 0) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._db.execute(
                """
                SELECT payload_json FROM commands
                WHERE node_id = ? AND seq > ?
                ORDER BY seq
                """,
                (str(node_id), int(after_seq)),
            ).fetchall()
        return [json.loads(row["payload_json"]) for row in rows]

    def _serve(self) -> None:
        while not self._stopped.is_set():
            server = self._server
            if server is None:
                return
            try:
                client, _addr = server.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            worker = threading.Thread(
                target=self._handle_client,
                args=(client,),
                name="shufu-node-client",
                daemon=True,
            )
            worker.start()

    def _ping_loop(self) -> None:
        while not self._stopped.wait(_PING_INTERVAL_SECONDS):
            with self._lock:
                sessions = list(self._sessions.values())
            for session in sessions:
                if session.alive:
                    session.send_ping()

    def _handle_client(self, client: socket.socket) -> None:
        client.settimeout(_SOCKET_TIMEOUT_SECONDS)
        reader = FrameReader(client)
        session: _NodeSession | None = None
        try:
            raw = reader.read_frame()
            if raw is None:
                return
            hello = parse_frame(raw)
            session = self._authenticate(client, hello)
            if session is None:
                return
            self._replay(session, int(hello.get("last_seq") or 0))
            session.send_ping()
            while not self._stopped.is_set() and session.alive:
                raw = reader.read_frame()
                if raw is None:
                    break
                self._dispatch(session, parse_frame(raw))
        except FrameError:
            _send_error(client, "frame")
        except (OSError, PairingError, ValueError):
            pass
        finally:
            if session is not None:
                self._drop_session(session)
            try:
                client.close()
            except OSError:
                pass

    def _authenticate(self, client: socket.socket, hello: dict[str, Any]) -> _NodeSession | None:
        kind = str(hello.get("t") or "")
        node_id = str(hello.get("id") or hello.get("node_id") or "").strip()
        caps = hello.get("caps") if isinstance(hello.get("caps"), list) else []
        if kind == "pair":
            try:
                self.pairing.consume_code(hello.get("code"))
            except PairingError:
                _send_error(client, "pair")
                return None
            if not node_id:
                _send_error(client, "id")
                return None
            token = self.pairing.issue_token(node_id)
            self._upsert_node(node_id, caps)
            session = self._attach_session(node_id, client)
            session.send_payload({"t": "ok", "id": node_id, "token": token})
            return session
        if kind == "hello":
            token = hello.get("token")
            if not node_id or not self.pairing.verify_token(node_id, token):
                _send_error(client, "auth")
                return None
            self._upsert_node(node_id, caps)
            session = self._attach_session(node_id, client)
            session.send_payload({"t": "ok", "id": node_id, "seq": int(hello.get("last_seq") or 0)})
            return session
        _send_error(client, "auth")
        return None

    def _dispatch(self, session: _NodeSession, payload: dict[str, Any]) -> None:
        kind = str(payload.get("t") or "")
        if kind == "ack":
            self._ack(session.node_id, int(payload.get("seq") or 0))
            return
        if kind == "pong":
            session.mark_pong(payload.get("n"))
            return
        if kind == "caps":
            caps = payload.get("caps") if isinstance(payload.get("caps"), list) else []
            self._upsert_node(session.node_id, caps)
            return
        if kind == "ping":
            session.send_payload({"t": "pong", "n": payload.get("n")})
            return
        session.send_payload({"t": "err", "e": "unsupported"})

    def _replay(self, session: _NodeSession, last_seq: int) -> None:
        commands = self.queued_commands(session.node_id, after_seq=max(0, int(last_seq)))
        for payload in commands:
            seq = int(payload.get("seq") or 0)
            if seq <= session.sent_seq:
                continue
            session.send_payload(payload)

    def _ack(self, node_id: str, seq: int) -> None:
        if seq <= 0:
            return
        with self._lock:
            self._db.execute(
                "UPDATE commands SET acked = 1 WHERE node_id = ? AND seq <= ?",
                (node_id, seq),
            )
            self._db.execute(
                """
                UPDATE nodes SET acked_seq = CASE
                    WHEN acked_seq < ? THEN ? ELSE acked_seq END
                WHERE node_id = ?
                """,
                (seq, seq, node_id),
            )

    def _upsert_node(self, node_id: str, caps: list[Any]) -> None:
        encoded = json.dumps(list(caps), separators=(",", ":"))
        with self._lock:
            self._ensure_node_locked(node_id)
            if caps:
                self._db.execute(
                    "UPDATE nodes SET caps_json = ? WHERE node_id = ?",
                    (encoded, node_id),
                )

    def _ensure_node_locked(self, node_id: str) -> None:
        self._db.execute(
            "INSERT OR IGNORE INTO nodes(node_id, caps_json, last_seq, acked_seq) VALUES (?, '[]', 0, 0)",
            (node_id,),
        )

    def _attach_session(self, node_id: str, client: socket.socket) -> _NodeSession:
        session = _NodeSession(node_id, client)
        with self._lock:
            previous = self._sessions.get(node_id)
            self._sessions[node_id] = session
        if previous is not None and previous is not session:
            previous.close()
        if self._on_activity is not None:
            self._on_activity()
        return session

    def _drop_session(self, session: _NodeSession) -> None:
        session.close()
        with self._lock:
            current = self._sessions.get(session.node_id)
            if current is session:
                self._sessions.pop(session.node_id, None)


class _NodeSession:
    def __init__(self, node_id: str, sock: socket.socket) -> None:
        self.node_id = node_id
        self.sock = sock
        self.alive = True
        self.rtt_ms: float | None = None
        self.sent_seq = 0
        self._lock = threading.Lock()
        self._ping_n = 0
        self._ping_sent_at: dict[int, float] = {}

    def send_payload(self, payload: Mapping[str, Any]) -> None:
        frame = encode_frame(payload)
        with self._lock:
            if not self.alive:
                return
            try:
                self.sock.sendall(frame)
            except OSError:
                self.alive = False
                return
            seq = payload.get("seq")
            if payload.get("t") == "cmd" and isinstance(seq, int) and seq > self.sent_seq:
                self.sent_seq = seq

    def send_ping(self) -> None:
        with self._lock:
            self._ping_n += 1
            nonce = self._ping_n
            self._ping_sent_at[nonce] = time.perf_counter()
        self.send_payload({"t": "ping", "n": nonce})

    def mark_pong(self, nonce: object) -> None:
        try:
            key = int(nonce)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            return
        started = self._ping_sent_at.pop(key, None)
        if started is None:
            return
        self.rtt_ms = max(0.0, (time.perf_counter() - started) * 1000.0)

    def close(self) -> None:
        self.alive = False
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            self.sock.close()
        except OSError:
            pass


def _command_payload(seq: int, op: str, args: Mapping[str, Any]) -> dict[str, Any]:
    payload: dict[str, Any] = {"t": "cmd", "seq": int(seq), "op": op}
    if op == "gpio.set" and "pin" in args and ("v" in args or "value" in args):
        payload["pin"] = args["pin"]
        payload["v"] = args.get("v", args.get("value"))
        extra = {key: value for key, value in args.items() if key not in {"pin", "v", "value"}}
        if extra:
            payload["args"] = extra
        return payload
    if args:
        payload["args"] = dict(args)
    return payload


def _send_error(sock: socket.socket, code: str) -> None:
    try:
        sock.sendall(encode_frame({"t": "err", "e": code}))
    except OSError:
        pass
