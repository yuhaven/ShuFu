"""Linux computer operator. State comes from this computer's own OS settings."""

from __future__ import annotations

import os
import platform
import shutil
import socket
import subprocess
from datetime import datetime, timezone
from typing import Mapping

from shufu.operator.types import DeviceState, Operation, OperatorError

_SETTING_CHANNELS = {
    "event_sounds": ("xsettings", "/Net/EnableEventSounds"),
    "theme": ("xsettings", "/Net/ThemeName"),
}


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _run(argv: list[str], *, timeout: float = 5.0) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            argv,
            check=False,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise OperatorError(f"{argv[0]} failed: {exc}") from exc


def read_xfconf(channel: str, path: str) -> str | None:
    if shutil.which("xfconf-query") is None:
        return None
    result = _run(["xfconf-query", "-c", channel, "-p", path])
    if result.returncode != 0:
        return None
    return result.stdout.strip()


def write_xfconf(channel: str, path: str, value: str) -> None:
    if shutil.which("xfconf-query") is None:
        raise OperatorError("xfconf-query is required to change this computer setting")
    result = _run(["xfconf-query", "-c", channel, "-p", path, "-s", value])
    if result.returncode != 0:
        created = _run(
            ["xfconf-query", "-c", channel, "-p", path, "-n", "-t", "string", "-s", value]
        )
        if created.returncode != 0:
            detail = (result.stderr or created.stderr).strip() or "xfconf-query failed"
            raise OperatorError(detail)


class LinuxComputerOperator:
    """Operate this Linux computer and confirm results from OS state."""

    kind = "computer"

    def __init__(self, device_id: str = "local-computer") -> None:
        self.device_id = device_id

    def observe(self) -> DeviceState:
        settings: dict[str, str] = {}
        for name, (channel, path) in _SETTING_CHANNELS.items():
            value = read_xfconf(channel, path)
            if value is not None:
                settings[name] = value
        capabilities = ["observe"]
        if settings:
            capabilities.append("set_setting")
        facts = {
            "hostname": socket.gethostname(),
            "os": platform.platform(),
            "display": os.environ.get("DISPLAY", ""),
            "settings": settings,
        }
        return DeviceState(
            device_id=self.device_id,
            kind="computer",
            observed_at=_utc_now(),
            capabilities=tuple(capabilities),
            facts=facts,
        )

    def execute(self, operation: Operation) -> None:
        if operation.name == "interrupt":
            return
        if operation.name != "set_setting":
            raise OperatorError(f"computer operator cannot execute {operation.name}")
        self._set_setting(operation.arguments)

    def _set_setting(self, args: Mapping[str, object]) -> None:
        name = str(args.get("name") or "").strip()
        if name not in _SETTING_CHANNELS:
            raise OperatorError(f"unknown computer setting: {name}")
        if "value" not in args:
            raise OperatorError("set_setting needs a value")
        channel, path = _SETTING_CHANNELS[name]
        write_xfconf(channel, path, str(args["value"]))
        observed = read_xfconf(channel, path)
        if observed != str(args["value"]):
            raise OperatorError(
                f"computer setting {name} is {observed!r} after write, expected {args['value']!r}"
            )
