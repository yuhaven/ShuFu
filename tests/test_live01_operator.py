from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from shufu.operator.computer import LinuxComputerOperator, read_xfconf
from shufu.operator.hardware import CHardwareOperator, compile_hardware_operator_stdio
from shufu.operator.loop import apply_operation, confirm_change
from shufu.operator.phone import PhoneOperator
from shufu.operator.types import DeviceState, Operation, OperatorError


ROOT = Path(__file__).resolve().parents[1]


class SentOnlyOperator:
    device_id = "sent-only"
    kind = "computer"

    def observe(self) -> DeviceState:
        return DeviceState(
            device_id=self.device_id,
            kind="computer",
            observed_at="t",
            capabilities=("observe", "set_setting"),
            facts={"settings": {"event_sounds": "false"}},
        )

    def execute(self, operation: Operation) -> None:
        return None


class RecordingPhoneBackend:
    device_id = "test-phone"

    def __init__(self) -> None:
        self.facts = {
            "ringer_mode": 2,
            "silent": False,
            "silent_at": None,
            "last_mail": None,
            "last_mail_status": None,
        }

    def observe_facts(self) -> dict[str, object]:
        return dict(self.facts)

    def set_ringer(self, mode: str) -> None:
        self.facts["ringer_mode"] = {"silent": 0, "vibrate": 1, "normal": 2}[mode]
        self.facts["silent"] = mode in {"silent", "vibrate"}

    def schedule_silent(self, hour: int, minute: int) -> None:
        self.facts["silent_at"] = f"{hour:02d}:{minute:02d}"

    def send_mail(self, to: str, subject: str, body: str) -> None:
        self.facts["last_mail"] = to
        self.facts["last_mail_status"] = "composer_opened"


class Live01OperatorTests(unittest.TestCase):
    def test_sent_command_without_state_change_is_not_success(self) -> None:
        step = apply_operation(
            SentOnlyOperator(),
            Operation("set_setting", {"name": "event_sounds", "value": "true"}),
            lambda state: state.fact("settings", {}).get("event_sounds") == "true",
        )
        self.assertFalse(step.confirmation.ok)
        self.assertFalse(step.confirmation.changed)
        self.assertIn("did not change", step.confirmation.detail)

    def test_confirm_requires_observed_match(self) -> None:
        before = DeviceState("d", "hardware", "t0", ("observe",), {"lamp": False})
        after = DeviceState("d", "hardware", "t1", ("observe",), {"lamp": False})
        confirmation = confirm_change(before, after, matched=False, require_change=True)
        self.assertFalse(confirmation.ok)

    @unittest.skipUnless(
        read_xfconf("xsettings", "/Net/EnableEventSounds") is not None,
        "this computer does not expose xfconf event sound state",
    )
    def test_computer_setting_change_is_visible_in_observed_state(self) -> None:
        operator = LinuxComputerOperator()
        before = operator.observe()
        original = str(before.fact("settings", {}).get("event_sounds"))
        target = "true" if original != "true" else "false"
        try:
            step = apply_operation(
                operator,
                Operation("set_setting", {"name": "event_sounds", "value": target}),
                lambda state: state.fact("settings", {}).get("event_sounds") == target,
            )
            self.assertTrue(step.confirmation.ok, step.confirmation.detail)
            self.assertTrue(step.confirmation.changed)
            self.assertEqual(step.after.fact("settings", {}).get("event_sounds"), target)
            self.assertNotEqual(
                step.before.fact("settings", {}).get("event_sounds"),
                step.after.fact("settings", {}).get("event_sounds"),
            )
        finally:
            operator.execute(Operation("set_setting", {"name": "event_sounds", "value": original}))
            restored = operator.observe()
            self.assertEqual(restored.fact("settings", {}).get("event_sounds"), original)

    def test_hardware_output_is_read_back_after_write(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            binary = Path(tmp) / "operator_stdio"
            compile_hardware_operator_stdio(binary, ROOT)
            operator = CHardwareOperator(binary)
            try:
                step = apply_operation(
                    operator,
                    Operation("set_output", {"name": "lamp", "on": True}),
                    lambda state: state.fact("lamp") is True,
                )
                self.assertTrue(step.confirmation.ok, step.confirmation.detail)
                self.assertIs(step.before.fact("lamp"), False)
                self.assertIs(step.after.fact("lamp"), True)
            finally:
                operator.close()

    def test_phone_silence_schedule_is_read_back_from_phone_state(self) -> None:
        operator = PhoneOperator(RecordingPhoneBackend())
        step = apply_operation(
            operator,
            Operation("schedule_silent", {"hour": 23, "minute": 0}),
            lambda state: state.fact("silent_at") == "23:00",
        )
        self.assertTrue(step.confirmation.ok, step.confirmation.detail)
        self.assertEqual(step.after.fact("silent_at"), "23:00")

    def test_phone_mail_composer_is_not_a_sent_mailbox(self) -> None:
        operator = PhoneOperator(RecordingPhoneBackend())
        step = apply_operation(
            operator,
            Operation("send_mail", {"to": "a@example.com", "subject": "hi", "body": "hello"}),
            lambda state: state.fact("last_mail_status") == "sent",
        )
        self.assertFalse(step.confirmation.ok)
        self.assertEqual(step.after.fact("last_mail_status"), "composer_opened")

    def test_unknown_computer_operation_is_rejected(self) -> None:
        operator = LinuxComputerOperator()
        with self.assertRaises(OperatorError):
            operator.execute(Operation("click", {"x": 1, "y": 1}))


class Live01HardwarePortableTests(unittest.TestCase):
    def test_c_operator_observe_execute_observe(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            binary = Path(tmp) / "operator_portable_test"
            include = ROOT / "esp32" / "components" / "shufu" / "include"
            result = subprocess.run(
                [
                    os.environ.get("CC", "cc"),
                    "-O2",
                    "-Wall",
                    "-Wextra",
                    "-I",
                    str(include),
                    "-o",
                    str(binary),
                    str(ROOT / "esp32" / "tests" / "operator_portable_test.c"),
                    str(ROOT / "esp32" / "components" / "shufu" / "src" / "shufu_operator.c"),
                ],
                check=False,
                capture_output=True,
                text=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            ran = subprocess.run([str(binary)], check=False, capture_output=True, text=True)
            self.assertEqual(ran.returncode, 0, ran.stderr)
