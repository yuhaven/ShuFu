"""Out-of-process skill isolation over persistent Stdio JSON-RPC workers.

Skills run as language-agnostic child processes. The host speaks
newline-delimited JSON-RPC on stdin/stdout, keeps workers warm, and
contains hangs or crashes without taking down the parent process.
"""

from __future__ import annotations

import json
import os
import queue
import re
import select
import signal
import subprocess
import sys
import threading
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Sequence

DEFAULT_SKILLS_DIR = Path.home() / ".shufu" / "skills"
DEFAULT_TIMEOUT_SECONDS = 5.0
TOOL_NAME_PATTERN = re.compile(r"^[a-z][a-z0-9_.-]{0,63}$")
RISK_TIERS = frozenset({"L0", "L1", "L2"})
_STDERR_TAIL_LIMIT = 32
_READ_CHUNK = 65536
_SPAWN_FAILURE_LIMIT = 5
_BACKOFF_BASE_SECONDS = 0.05
_BACKOFF_CAP_SECONDS = 1.0
_CIRCUIT_COOLDOWN_SECONDS = 1.0
_REAP_WAIT_SECONDS = 0.5


class SkillManifestError(ValueError):
    """Structured rejection of a malformed skill manifest."""

    def __init__(self, code: str, message: str, path: str | Path | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.path = str(path) if path is not None else None

    def to_dict(self) -> dict[str, Any]:
        return {"code": self.code, "message": self.message, "path": self.path}


@dataclass(frozen=True)
class SkillManifest:
    """Validated skill boundary description loaded from skill.json."""

    name: str
    risk: str
    command: str
    args: tuple[str, ...] = ()
    timeout_seconds: float | None = None
    description: str = ""
    source_path: Path | None = None


def load_skill_manifest(path: str | Path) -> SkillManifest:
    """Load and strictly validate one skill.json file."""

    manifest_path = Path(path)
    try:
        raw_text = manifest_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise SkillManifestError(
            "unreadable_manifest",
            f"Unable to read skill manifest: {exc}",
            manifest_path,
        ) from exc

    try:
        payload = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise SkillManifestError(
            "invalid_json",
            f"Skill manifest is not valid JSON: {exc.msg}",
            manifest_path,
        ) from exc

    if not isinstance(payload, dict):
        raise SkillManifestError(
            "invalid_manifest",
            "Skill manifest must be a JSON object",
            manifest_path,
        )

    name = payload.get("name")
    if not isinstance(name, str) or TOOL_NAME_PATTERN.fullmatch(name) is None:
        raise SkillManifestError(
            "invalid_name",
            "Skill name must match ^[a-z][a-z0-9_.-]{0,63}$",
            manifest_path,
        )

    risk = payload.get("risk")
    if risk not in RISK_TIERS:
        raise SkillManifestError(
            "invalid_risk",
            "Skill risk must be an explicit tier: L0, L1, or L2",
            manifest_path,
        )

    command = payload.get("command")
    if not isinstance(command, str) or not command.strip():
        raise SkillManifestError(
            "invalid_command",
            "Skill command must be a non-empty executable string",
            manifest_path,
        )

    raw_args = payload.get("args", [])
    if raw_args is None:
        raw_args = []
    if not isinstance(raw_args, list) or any(not isinstance(item, str) for item in raw_args):
        raise SkillManifestError(
            "invalid_args",
            "Skill args must be a list of strings",
            manifest_path,
        )

    timeout_seconds = payload.get("timeout_seconds")
    if timeout_seconds is not None:
        if isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, (int, float)):
            raise SkillManifestError(
                "invalid_timeout",
                "Skill timeout_seconds must be a positive number",
                manifest_path,
            )
        timeout_seconds = float(timeout_seconds)
        if timeout_seconds <= 0:
            raise SkillManifestError(
                "invalid_timeout",
                "Skill timeout_seconds must be a positive number",
                manifest_path,
            )

    description = payload.get("description", "")
    if description is None:
        description = ""
    if not isinstance(description, str):
        raise SkillManifestError(
            "invalid_description",
            "Skill description must be a string",
            manifest_path,
        )

    return SkillManifest(
        name=name,
        risk=risk,
        command=command,
        args=tuple(raw_args),
        timeout_seconds=timeout_seconds,
        description=description,
        source_path=manifest_path,
    )


def discover_skills(skills_dir: str | Path | None = None) -> list[SkillManifest]:
    """Discover skills from ``<skills_dir>/*/skill.json``.

    The default directory is ``~/.shufu/skills``. A missing directory yields
    an empty list. Any present but malformed manifest is rejected.
    """

    root = Path(skills_dir) if skills_dir is not None else DEFAULT_SKILLS_DIR
    if not root.is_dir():
        return []

    manifests: list[SkillManifest] = []
    seen: dict[str, Path] = {}
    for manifest_path in sorted(root.glob("*/skill.json")):
        manifest = load_skill_manifest(manifest_path)
        previous = seen.get(manifest.name)
        if previous is not None:
            raise SkillManifestError(
                "duplicate_name",
                f"Duplicate skill name {manifest.name!r} in {previous} and {manifest_path}",
                manifest_path,
            )
        seen[manifest.name] = manifest_path
        manifests.append(manifest)
    return manifests


def _error_result(code: Any, message: str, **extra: Any) -> dict[str, Any]:
    error: dict[str, Any] = {"code": code, "message": message}
    error.update(extra)
    return {"ok": False, "error": error}


class StdioRpcWorker:
    """Persistent out-of-process JSON-RPC worker with timeout and crash isolation."""

    def __init__(
        self,
        command: str,
        args: Sequence[str] = (),
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        cwd: str | Path | None = None,
        env: Mapping[str, str] | None = None,
    ) -> None:
        if not isinstance(command, str) or not command.strip():
            raise ValueError("command must be a non-empty executable string")
        if timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be positive")
        self.command = command
        self.args = tuple(args)
        self.timeout_seconds = float(timeout_seconds)
        self.cwd = str(cwd) if cwd is not None else None
        self.env = dict(env) if env is not None else None
        self._proc: subprocess.Popen[bytes] | None = None
        self._stdout_buf = bytearray()
        self._stderr_tail: deque[bytes] = deque(maxlen=_STDERR_TAIL_LIMIT)
        self._stderr_thread: threading.Thread | None = None
        self._next_id = 0
        self._closed = False
        self._lock = threading.Lock()
        self._spawn_failures = 0
        self._circuit_open_until = 0.0
        self._win_queue: Any = None
        self._win_thread: threading.Thread | None = None

    @property
    def pid(self) -> int | None:
        proc = self._proc
        if proc is None or proc.poll() is not None:
            return None
        return proc.pid

    def call(
        self,
        method: str,
        params: Mapping[str, Any] | None = None,
        timeout_seconds: float | None = None,
    ) -> dict[str, Any]:
        """Send one JSON-RPC request and return a structured host result."""

        timeout = self.timeout_seconds if timeout_seconds is None else float(timeout_seconds)
        if timeout <= 0:
            return _error_result("invalid_timeout", "timeout_seconds must be positive")

        with self._lock:
            if self._closed:
                return _error_result("closed", "worker is closed")
            started = self._ensure_started()
            if started is not None:
                return started
            self._next_id += 1
            request_id = self._next_id
            request = {
                "jsonrpc": "2.0",
                "id": request_id,
                "method": method,
                "params": dict(params) if params is not None else {},
            }
            try:
                self._write_request(request)
                raw = self._read_line(timeout)
            except TimeoutError:
                self._kill_and_reap()
                return _error_result(
                    "timeout",
                    f"worker timed out after {timeout}s",
                    timeout_seconds=timeout,
                )
            except (EOFError, BrokenPipeError, ConnectionResetError, OSError) as exc:
                self._kill_and_reap()
                detail = str(exc).strip() or "worker exited unexpectedly"
                return _error_result("worker_crash", detail)

            try:
                payload = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                self._kill_and_reap()
                return _error_result("invalid_response", "worker returned invalid JSON")

            if not isinstance(payload, dict):
                return _error_result("invalid_response", "worker response must be a JSON object")

            if payload.get("error") is not None:
                error = payload["error"]
                if not isinstance(error, dict):
                    error = {"code": "worker_error", "message": str(error)}
                return {"ok": False, "error": error, "id": payload.get("id", request_id)}

            return {
                "ok": True,
                "result": payload.get("result"),
                "id": payload.get("id", request_id),
            }

    def close(self) -> None:
        """Terminate and reap the child process. Safe to call more than once."""

        with self._lock:
            self._closed = True
            self._kill_and_reap()

    def __enter__(self) -> StdioRpcWorker:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def _ensure_started(self) -> dict[str, Any] | None:
        proc = self._proc
        if proc is not None and proc.poll() is None:
            return None
        if proc is not None:
            self._kill_and_reap()

        now = time.monotonic()
        if now < self._circuit_open_until:
            retry_in = max(0.0, self._circuit_open_until - now)
            return _error_result(
                "circuit_open",
                "worker respawn circuit is open after repeated spawn failures",
                retry_after_seconds=retry_in,
            )

        if self._spawn_failures:
            delay = min(
                _BACKOFF_CAP_SECONDS,
                _BACKOFF_BASE_SECONDS * (2 ** (self._spawn_failures - 1)),
            )
            time.sleep(delay)

        try:
            self._spawn()
        except OSError as exc:
            self._spawn_failures += 1
            if self._spawn_failures >= _SPAWN_FAILURE_LIMIT:
                self._circuit_open_until = time.monotonic() + _CIRCUIT_COOLDOWN_SECONDS
            return _error_result("spawn_failed", f"unable to spawn worker: {exc}")

        self._spawn_failures = 0
        self._circuit_open_until = 0.0
        return None

    def _spawn(self) -> None:
        argv = [self.command, *self.args]
        popen_kwargs: dict[str, Any] = {
            "stdin": subprocess.PIPE,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "bufsize": 0,
            "cwd": self.cwd,
            "env": self.env,
        }
        if os.name == "posix":
            popen_kwargs["start_new_session"] = True
            popen_kwargs["close_fds"] = True
        elif sys.platform == "win32":
            popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP  # type: ignore[attr-defined]

        proc = subprocess.Popen(argv, **popen_kwargs)
        self._proc = proc
        self._stdout_buf.clear()
        self._stderr_tail.clear()
        if proc.stderr is not None:
            thread = threading.Thread(
                target=self._drain_stderr,
                args=(proc.stderr,),
                name="shufu-skill-stderr",
                daemon=True,
            )
            self._stderr_thread = thread
            thread.start()
        if os.name != "posix" and proc.stdout is not None:
            self._win_queue = queue.Queue()
            reader = threading.Thread(
                target=self._drain_stdout_windows,
                args=(proc.stdout, self._win_queue),
                name="shufu-skill-stdout",
                daemon=True,
            )
            self._win_thread = reader
            reader.start()

    def _drain_stderr(self, stream: Any) -> None:
        try:
            while True:
                chunk = stream.read(4096)
                if not chunk:
                    break
                self._stderr_tail.append(chunk)
        except (OSError, ValueError):
            return

    def _drain_stdout_windows(self, stream: Any, out_queue: Any) -> None:
        try:
            while True:
                chunk = stream.read(4096)
                out_queue.put(chunk)
                if not chunk:
                    break
        except (OSError, ValueError):
            out_queue.put(b"")

    def _write_request(self, request: Mapping[str, Any]) -> None:
        proc = self._proc
        if proc is None or proc.stdin is None:
            raise BrokenPipeError("worker stdin is closed")
        payload = json.dumps(request, separators=(",", ":"), ensure_ascii=True).encode("ascii") + b"\n"
        fd = proc.stdin.fileno()
        view = memoryview(payload)
        while view:
            written = os.write(fd, view)
            if written <= 0:
                raise BrokenPipeError("worker stdin write failed")
            view = view[written:]

    def _read_line(self, timeout: float) -> bytes:
        deadline = time.monotonic() + timeout
        while True:
            newline = self._stdout_buf.find(b"\n")
            if newline >= 0:
                line = bytes(self._stdout_buf[:newline])
                del self._stdout_buf[: newline + 1]
                if line.endswith(b"\r"):
                    line = line[:-1]
                return line
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError
            chunk = self._read_stdout(remaining)
            if not chunk:
                raise EOFError("worker stdout closed")
            self._stdout_buf.extend(chunk)

    def _read_stdout(self, timeout: float) -> bytes:
        proc = self._proc
        if proc is None or proc.stdout is None:
            raise EOFError("worker stdout is closed")
        if os.name == "posix":
            fd = proc.stdout.fileno()
            ready, _, _ = select.select([fd], [], [], timeout)
            if not ready:
                raise TimeoutError
            return os.read(fd, _READ_CHUNK)

        try:
            chunk = self._win_queue.get(timeout=timeout)
        except queue.Empty as exc:
            raise TimeoutError from exc
        return chunk or b""

    def _kill_and_reap(self) -> None:
        proc = self._proc
        self._proc = None
        self._stdout_buf.clear()
        if proc is None:
            self._join_helpers()
            return
        try:
            if proc.poll() is None:
                self._terminate_process(proc)
            try:
                proc.wait(timeout=_REAP_WAIT_SECONDS)
            except subprocess.TimeoutExpired:
                self._terminate_process(proc)
                try:
                    proc.wait(timeout=_REAP_WAIT_SECONDS)
                except subprocess.TimeoutExpired:
                    pass
        finally:
            self._close_pipes(proc)
            self._join_helpers()

    def _terminate_process(self, proc: subprocess.Popen[bytes]) -> None:
        if os.name == "posix":
            try:
                os.killpg(proc.pid, signal.SIGKILL)
                return
            except (ProcessLookupError, PermissionError, OSError):
                pass
        try:
            proc.kill()
        except OSError:
            return

    def _close_pipes(self, proc: subprocess.Popen[bytes]) -> None:
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            if stream is None:
                continue
            try:
                stream.close()
            except OSError:
                pass

    def _join_helpers(self) -> None:
        thread = self._stderr_thread
        self._stderr_thread = None
        if thread is not None and thread.is_alive():
            thread.join(timeout=0.2)
        win_thread = self._win_thread
        self._win_thread = None
        self._win_queue = None
        if win_thread is not None and win_thread.is_alive():
            win_thread.join(timeout=0.2)


# Public alias used by the v2 extension isolation boundary.
ExtensionWorker = StdioRpcWorker


class ExtensionManager:
    """Discover skills and invoke them through isolated persistent workers."""

    def __init__(
        self,
        skills_dir: str | Path | None = None,
        default_timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    ) -> None:
        if default_timeout_seconds <= 0:
            raise ValueError("default_timeout_seconds must be positive")
        self.skills_dir = Path(skills_dir) if skills_dir is not None else DEFAULT_SKILLS_DIR
        self.default_timeout_seconds = float(default_timeout_seconds)
        self._manifests: dict[str, SkillManifest] = {}
        self._workers: dict[str, StdioRpcWorker] = {}
        self._closed = False
        self._lock = threading.Lock()

    def discover(self) -> list[SkillManifest]:
        manifests = discover_skills(self.skills_dir)
        with self._lock:
            self._manifests = {item.name: item for item in manifests}
        return manifests

    def call(
        self,
        skill_name: str,
        method: str,
        params: Mapping[str, Any] | None = None,
        timeout_seconds: float | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            if self._closed:
                return _error_result("closed", "extension manager is closed")
            manifests_empty = not self._manifests
        if manifests_empty:
            self.discover()

        with self._lock:
            if self._closed:
                return _error_result("closed", "extension manager is closed")
            manifest = self._manifests.get(skill_name)
            if manifest is None:
                return _error_result("unknown_skill", f"unknown skill: {skill_name}")
            worker = self._workers.get(skill_name)
            if worker is None:
                timeout = manifest.timeout_seconds or self.default_timeout_seconds
                cwd = manifest.source_path.parent if manifest.source_path is not None else None
                worker = StdioRpcWorker(
                    command=manifest.command,
                    args=manifest.args,
                    timeout_seconds=timeout,
                    cwd=cwd,
                )
                self._workers[skill_name] = worker
        return worker.call(method, params, timeout_seconds=timeout_seconds)

    def close(self) -> None:
        with self._lock:
            self._closed = True
            workers = list(self._workers.values())
            self._workers.clear()
        for worker in workers:
            worker.close()

    def __enter__(self) -> ExtensionManager:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()
