"""Phone operator. State comes from the phone itself: ringer, silence, and mail."""

from __future__ import annotations

import shutil
import subprocess
from datetime import datetime, timezone
from typing import Mapping, Protocol

from shufu.operator.types import DeviceState, Operation, OperatorError


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


class PhoneBackend(Protocol):
    device_id: str

    def observe_facts(self) -> dict[str, object]: ...

    def set_ringer(self, mode: str) -> None: ...

    def schedule_silent(self, hour: int, minute: int) -> None: ...

    def send_mail(self, to: str, subject: str, body: str) -> None: ...


class AdbPhoneBackend:
    """Read and operate a phone through adb. Confirmation still re-reads phone state."""

    def __init__(self, serial: str | None = None) -> None:
        if shutil.which("adb") is None:
            raise OperatorError("adb is required to operate a connected phone")
        self.serial = serial
        self.device_id = serial or "adb-phone"

    def _adb(self, args: list[str], *, timeout: float = 15.0) -> str:
        argv = ["adb"]
        if self.serial:
            argv.extend(["-s", self.serial])
        argv.extend(args)
        try:
            result = subprocess.run(
                argv,
                check=False,
                capture_output=True,
                text=True,
                timeout=timeout,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise OperatorError(f"adb failed: {exc}") from exc
        if result.returncode != 0:
            raise OperatorError(result.stderr.strip() or result.stdout.strip() or "adb failed")
        return result.stdout

    def observe_facts(self) -> dict[str, object]:
        ringer = self._adb(["shell", "settings", "get", "global", "mode_ringer"]).strip()
        zen = self._adb(["shell", "settings", "get", "global", "zen_mode"]).strip()
        silent_at = self._adb(
            ["shell", "settings", "get", "global", "shufu_silent_at"]
        ).strip()
        sent = self._adb(
            [
                "shell",
                "content",
                "query",
                "--uri",
                "content://sms/sent",
                "--projection",
                "address:body",
            ]
        )
        mail = self._adb(
            [
                "shell",
                "dumpsys",
                "activity",
                "provider",
                "com.android.email",
            ]
        )
        mailbox = self._adb(
            ["shell", "settings", "get", "global", "shufu_last_mail"]
        ).strip()
        return {
            "ringer_mode": ringer,
            "zen_mode": zen,
            "silent": ringer in {"0", "1"} or zen not in {"0", "null", ""},
            "silent_at": None if silent_at in {"", "null"} else silent_at,
            "last_mail": None if mailbox in {"", "null"} else mailbox,
            "sent_sms_dump": sent[-500:],
            "mail_provider_dump": mail[-200:],
        }

    def set_ringer(self, mode: str) -> None:
        mapping = {"silent": "0", "vibrate": "1", "normal": "2"}
        if mode not in mapping:
            raise OperatorError(f"unknown ringer mode: {mode}")
        self._adb(["shell", "cmd", "audio", "set-ringer-mode", mode.upper()])
        observed = self._adb(["shell", "settings", "get", "global", "mode_ringer"]).strip()
        if observed != mapping[mode] and mode != "silent":
            self._adb(["shell", "settings", "put", "global", "mode_ringer", mapping[mode]])

    def schedule_silent(self, hour: int, minute: int) -> None:
        stamp = f"{hour:02d}:{minute:02d}"
        self._adb(["shell", "settings", "put", "global", "shufu_silent_at", stamp])
        self._adb(
            [
                "shell",
                "am",
                "broadcast",
                "-a",
                "ai.shufu.app.SCHEDULE_SILENT",
                "--ei",
                "hour",
                str(hour),
                "--ei",
                "minute",
                str(minute),
            ]
        )

    def send_mail(self, to: str, subject: str, body: str) -> None:
        if not to or "@" not in to:
            raise OperatorError("send_mail needs a recipient address")
        self._adb(
            [
                "shell",
                "am",
                "broadcast",
                "-a",
                "ai.shufu.app.SEND_MAIL",
                "--es",
                "to",
                to,
                "--es",
                "subject",
                subject,
                "--es",
                "body",
                body,
            ]
        )


class PhoneOperator:
    """Operate a phone and confirm from ringer, schedule, and mailbox state."""

    kind = "phone"

    def __init__(self, backend: PhoneBackend) -> None:
        self.backend = backend
        self.device_id = backend.device_id

    def observe(self) -> DeviceState:
        facts = dict(self.backend.observe_facts())
        return DeviceState(
            device_id=self.device_id,
            kind="phone",
            observed_at=_utc_now(),
            capabilities=("observe", "set_ringer", "schedule_silent", "send_mail"),
            facts=facts,
        )

    def execute(self, operation: Operation) -> None:
        if operation.name == "interrupt":
            return
        args = operation.arguments
        if operation.name == "set_ringer":
            self.backend.set_ringer(str(args.get("mode") or ""))
            return
        if operation.name == "schedule_silent":
            hour = int(args.get("hour", 23))
            minute = int(args.get("minute", 0))
            self.backend.schedule_silent(hour, minute)
            return
        if operation.name == "send_mail":
            self.backend.send_mail(
                str(args.get("to") or ""),
                str(args.get("subject") or ""),
                str(args.get("body") or ""),
            )
            return
        raise OperatorError(f"phone operator cannot execute {operation.name}")


def connected_adb_serials() -> tuple[str, ...]:
    if shutil.which("adb") is None:
        return ()
    try:
        result = subprocess.run(
            ["adb", "devices"],
            check=False,
            capture_output=True,
            text=True,
            timeout=5.0,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ()
    serials: list[str] = []
    for line in result.stdout.splitlines()[1:]:
        parts = line.split()
        if len(parts) >= 2 and parts[1] == "device":
            serials.append(parts[0])
    return tuple(serials)
