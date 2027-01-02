"""Hardware operator. Output state is read back from the device after every write."""

from __future__ import annotations

import json
import os
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Mapping

from shufu.operator.types import DeviceState, Operation, OperatorError


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


class CHardwareOperator:
    """Drive the portable C hardware operator and confirm from its observed outputs."""

    kind = "hardware"

    def __init__(self, binary: str | Path, device_id: str = "local-hardware") -> None:
        self.binary = str(binary)
        self.device_id = device_id
        self._proc = subprocess.Popen(
            [self.binary],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
        )

    def close(self) -> None:
        if self._proc.poll() is None:
            try:
                self._request({"op": "quit"})
            except OperatorError:
                self._proc.kill()
        self._proc.wait(timeout=2)
        for stream in (self._proc.stdin, self._proc.stdout, self._proc.stderr):
            if stream is not None:
                stream.close()

    def observe(self) -> DeviceState:
        payload = self._request({"op": "observe"})
        facts = payload.get("facts")
        if not isinstance(facts, dict):
            raise OperatorError("hardware observe did not return facts")
        return DeviceState(
            device_id=self.device_id,
            kind="hardware",
            observed_at=_utc_now(),
            capabilities=("observe", "set_output"),
            facts=facts,
        )

    def execute(self, operation: Operation) -> None:
        if operation.name == "interrupt":
            return
        if operation.name != "set_output":
            raise OperatorError(f"hardware operator cannot execute {operation.name}")
        self._set_output(operation.arguments)

    def _set_output(self, args: Mapping[str, object]) -> None:
        name = str(args.get("name") or "").strip()
        if not name:
            raise OperatorError("set_output needs a name")
        if "on" not in args:
            raise OperatorError("set_output needs on")
        payload = self._request(
            {"op": "set_output", "name": name, "on": bool(args["on"])}
        )
        if payload.get("ok") is not True:
            raise OperatorError(str(payload.get("error") or "hardware set_output failed"))

    def _request(self, payload: Mapping[str, object]) -> dict[str, object]:
        if self._proc.stdin is None or self._proc.stdout is None:
            raise OperatorError("hardware operator process is closed")
        line = json.dumps(dict(payload), separators=(",", ":"))
        try:
            self._proc.stdin.write(line + "\n")
            self._proc.stdin.flush()
            raw = self._proc.stdout.readline()
        except OSError as exc:
            raise OperatorError(f"hardware operator I/O failed: {exc}") from exc
        if not raw:
            err = ""
            if self._proc.stderr is not None:
                err = self._proc.stderr.read()
            raise OperatorError(err.strip() or "hardware operator produced no state")
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise OperatorError("hardware operator returned invalid JSON") from exc
        if not isinstance(parsed, dict):
            raise OperatorError("hardware operator returned a non-object")
        return parsed


def compile_hardware_operator_stdio(output: Path, root: Path | None = None) -> Path:
    repo = root or Path(__file__).resolve().parents[3]
    source = repo / "esp32" / "tests" / "operator_stdio.c"
    include = repo / "esp32" / "components" / "shufu" / "include"
    operator_c = repo / "esp32" / "components" / "shufu" / "src" / "shufu_operator.c"
    compiler = os.environ.get("CC", "cc")
    result = subprocess.run(
        [
            compiler,
            "-O2",
            "-Wall",
            "-Wextra",
            "-I",
            str(include),
            "-o",
            str(output),
            str(source),
            str(operator_c),
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        raise OperatorError(result.stderr.strip() or "failed to compile hardware operator")
    return output
