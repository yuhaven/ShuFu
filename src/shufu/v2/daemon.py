"""Lazy-start single-core ``shufud`` process.

The daemon listens on loopback by default, records a PID/port lock, and can
sleep after a configurable idle period.  CLI callers start it through
:func:`ensure_daemon_running`.
"""

from __future__ import annotations

import argparse
import json
import os
import socket
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.error import URLError
from urllib.request import Request, urlopen

from shufu.v2.extensions import ExtensionManager
from shufu.v2.friday_core import FridayCore, default_skills_dir, default_store_path
from shufu.v2.http_api import build_compat_router, make_server
from shufu.v2.models import ModelRouter
from shufu.v2.node_duplex import DEFAULT_NODE_HOST, DEFAULT_NODE_PORT, NodeDuplexService
from shufu.v2.store import StateStore

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 7878
DEFAULT_IDLE_SECONDS = 300.0
_START_TIMEOUT_SECONDS = 5.0
_HEALTH_TIMEOUT_SECONDS = 0.2
_SPAWNED: list[subprocess.Popen[bytes]] = []


def default_home() -> Path:
    override = os.getenv("SHUFU_HOME")
    return Path(override) if override else Path.home() / ".shufu"


@dataclass(frozen=True)
class DaemonEndpoint:
    host: str
    port: int
    pid: int | None = None

    @property
    def base_url(self) -> str:
        return f"http://{self.host}:{self.port}"


class FileLock:
    """Exclusive lock file that serializes concurrent lazy-start attempts."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._fh: Any = None

    def __enter__(self) -> FileLock:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._fh = open(self.path, "a+b")
        _lock_file(self._fh)
        return self

    def __exit__(self, *exc: object) -> None:
        if self._fh is None:
            return
        try:
            _unlock_file(self._fh)
        finally:
            self._fh.close()
            self._fh = None


def pid_path(home: Path) -> Path:
    return home / "shufud.pid"


def lock_path(home: Path) -> Path:
    return home / "shufud.lock"


def port_path(home: Path) -> Path:
    return home / "shufud.port"


def read_pid_record(home: Path) -> dict[str, Any] | None:
    path = pid_path(home)
    if not path.is_file():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return payload if isinstance(payload, dict) else None


def process_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    stat_path = Path(f"/proc/{pid}/stat")
    if stat_path.is_file():
        try:
            text = stat_path.read_text(encoding="utf-8")
        except OSError:
            return False
        rparen = text.rfind(")")
        state = text[rparen + 2 :].split()[0] if rparen >= 0 else ""
        return state not in {"Z", "X"}
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def health_ok(host: str, port: int, timeout: float = _HEALTH_TIMEOUT_SECONDS) -> bool:
    request = Request(f"http://{host}:{port}/v2/health", method="GET")
    try:
        with urlopen(request, timeout=timeout) as response:
            if response.status != 200:
                return False
            payload = json.loads(response.read().decode("utf-8"))
    except (OSError, URLError, TimeoutError, json.JSONDecodeError, ValueError):
        return False
    return isinstance(payload, dict) and payload.get("status") == "ok"


def daemon_running(home: Path, host: str, port: int) -> DaemonEndpoint | None:
    record = read_pid_record(home)
    if record is None:
        if health_ok(host, port):
            return DaemonEndpoint(host=host, port=port)
        return None
    pid = int(record.get("pid") or 0)
    recorded_host = str(record.get("host") or host)
    recorded_port = int(record.get("port") or port)
    if process_alive(pid) and health_ok(recorded_host, recorded_port):
        return DaemonEndpoint(host=recorded_host, port=recorded_port, pid=pid)
    return None


def ensure_daemon_running(
    *,
    home: str | Path | None = None,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    idle_seconds: float | None = None,
    token: str | None = None,
) -> DaemonEndpoint:
    """Start ``shufud`` if needed and return the reachable endpoint.

    Concurrent callers serialize on ``shufud.lock`` so two lazy starts cannot
    bind the same port or leave two PID files.
    """

    root = Path(home) if home is not None else default_home()
    root.mkdir(parents=True, exist_ok=True)
    idle = DEFAULT_IDLE_SECONDS if idle_seconds is None else float(idle_seconds)
    _reap_spawned()
    with FileLock(lock_path(root)):
        current = daemon_running(root, host, port)
        if current is not None:
            return current
        _spawn_daemon(root, host=host, port=port, idle_seconds=idle, token=token)
        deadline = time.monotonic() + _START_TIMEOUT_SECONDS
        while time.monotonic() < deadline:
            current = daemon_running(root, host, port)
            if current is not None:
                return current
            time.sleep(0.02)
        raise RuntimeError(f"shufud failed to become ready on {host}:{port}")


def run_daemon(
    *,
    home: str | Path | None = None,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    idle_seconds: float = DEFAULT_IDLE_SECONDS,
    token: str | None = None,
    node_host: str | None = None,
    node_port: int | None = None,
) -> None:
    """Bind the HTTP server and serve until idle sleep or interrupt."""

    root = Path(home) if home is not None else default_home()
    root.mkdir(parents=True, exist_ok=True)
    store = StateStore(default_store_path(root))
    core = FridayCore(
        store,
        models=ModelRouter(),
        extensions=ExtensionManager(default_skills_dir(root)),
    )
    compat = build_compat_router(root, token=token)
    activity = _Activity(idle_seconds)
    duplex = NodeDuplexService(
        root,
        host=node_host or os.getenv("SHUFU_NODE_HOST") or DEFAULT_NODE_HOST,
        port=int(
            node_port
            if node_port is not None
            else (os.getenv("SHUFU_NODE_PORT") or DEFAULT_NODE_PORT)
        ),
        on_activity=activity.touch,
    )
    duplex.start()
    core.attach_nodes(duplex)
    server = make_server(
        host,
        int(port),
        core,
        compat,
        token=token,
        on_activity=activity.touch,
        begin_request=activity.begin,
        end_request=activity.end,
    )
    bound_host, bound_port = server.server_address[:2]
    _write_runtime_files(root, pid=os.getpid(), host=str(bound_host), port=int(bound_port))
    watcher = threading.Thread(
        target=_idle_watch,
        args=(server, activity),
        name="shufud-idle",
        daemon=True,
    )
    watcher.start()
    try:
        server.serve_forever(poll_interval=0.1)
    except KeyboardInterrupt:
        pass
    finally:
        activity.stop()
        server.server_close()
        duplex.stop()
        core.close()
        store.close()
        close = getattr(compat.node.memory, "close", None)
        if callable(close):
            close()
        _clear_runtime_files(root)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="shufud", description="ShuFu v2 single-core daemon")
    parser.add_argument("--home", default=None)
    parser.add_argument("--host", default=DEFAULT_HOST)
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--idle-seconds", type=float, default=None)
    parser.add_argument("--token", default=os.getenv("SHUFU_TOKEN"))
    args = parser.parse_args(argv)
    idle = (
        float(args.idle_seconds)
        if args.idle_seconds is not None
        else float(os.getenv("SHUFU_IDLE_SECONDS") or DEFAULT_IDLE_SECONDS)
    )
    run_daemon(
        home=args.home or default_home(),
        host=args.host,
        port=args.port,
        idle_seconds=idle,
        token=args.token,
    )
    return 0


class _Activity:
    def __init__(self, idle_seconds: float) -> None:
        self.idle_seconds = float(idle_seconds)
        self._lock = threading.Lock()
        self._last = time.monotonic()
        self._active = 0
        self._stopped = False

    def touch(self) -> None:
        with self._lock:
            self._last = time.monotonic()

    def begin(self) -> None:
        with self._lock:
            self._active += 1
            self._last = time.monotonic()

    def end(self) -> None:
        with self._lock:
            self._active = max(0, self._active - 1)
            self._last = time.monotonic()

    def stop(self) -> None:
        with self._lock:
            self._stopped = True

    def should_sleep(self) -> bool:
        if self.idle_seconds <= 0:
            return False
        with self._lock:
            if self._stopped or self._active > 0:
                return False
            return (time.monotonic() - self._last) >= self.idle_seconds


def _idle_watch(server: Any, activity: _Activity) -> None:
    interval = 0.05 if activity.idle_seconds and activity.idle_seconds < 1 else 0.2
    while True:
        time.sleep(interval)
        if activity._stopped:
            return
        if activity.should_sleep():
            server.shutdown()
            return


def _spawn_daemon(
    home: Path,
    *,
    host: str,
    port: int,
    idle_seconds: float,
    token: str | None,
) -> None:
    log_path = home / "shufud.log"
    env = os.environ.copy()
    env["SHUFU_HOME"] = str(home)
    command = [
        sys.executable,
        "-m",
        "shufu.v2.daemon",
        "--home",
        str(home),
        "--host",
        host,
        "--port",
        str(port),
        "--idle-seconds",
        str(idle_seconds),
    ]
    if token:
        command.extend(["--token", token])
    log_file = open(log_path, "ab")
    popen_kwargs: dict[str, object] = {
        "env": env,
        "stdin": subprocess.DEVNULL,
        "stdout": log_file,
        "stderr": subprocess.STDOUT,
        "close_fds": True,
    }
    if os.name == "posix":
        popen_kwargs["start_new_session"] = True
    try:
        proc = subprocess.Popen(command, **popen_kwargs)  # type: ignore[arg-type]
        _SPAWNED.append(proc)
    finally:
        log_file.close()


def _write_runtime_files(home: Path, *, pid: int, host: str, port: int) -> None:
    payload = {"pid": pid, "host": host, "port": port}
    encoded = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    _atomic_write(pid_path(home), encoded)
    _atomic_write(port_path(home), f"{host}:{port}\n".encode("utf-8"))


def _clear_runtime_files(home: Path) -> None:
    for path in (pid_path(home), port_path(home)):
        try:
            path.unlink()
        except FileNotFoundError:
            pass


def _atomic_write(path: Path, data: bytes) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(data)
    tmp.replace(path)


def _lock_file(handle: Any) -> None:
    if os.name == "posix":
        import fcntl

        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        return
    import msvcrt

    handle.seek(0)
    if handle.read(1) == b"":
        handle.write(b"0")
        handle.flush()
    handle.seek(0)
    msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)


def _unlock_file(handle: Any) -> None:
    if os.name == "posix":
        import fcntl

        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        return
    import msvcrt

    handle.seek(0)
    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)


def _reap_spawned() -> None:
    living: list[subprocess.Popen[bytes]] = []
    for proc in _SPAWNED:
        if proc.poll() is None:
            living.append(proc)
    _SPAWNED[:] = living


def port_is_free(host: str, port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind((host, port))
        except OSError:
            return False
    return True


if __name__ == "__main__":
    raise SystemExit(main())
