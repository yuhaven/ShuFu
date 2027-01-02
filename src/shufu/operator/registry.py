"""Find operators for computers, phones, and operating-system hardware."""

from __future__ import annotations

from shufu.operator.computer import LinuxComputerOperator
from shufu.operator.hardware import CHardwareOperator
from shufu.operator.loop import DeviceOperator
from shufu.operator.phone import AdbPhoneBackend, PhoneOperator, connected_adb_serials


def local_operators(
    *,
    hardware_binary: str | None = None,
) -> list[DeviceOperator]:
    operators: list[DeviceOperator] = [LinuxComputerOperator()]
    for serial in connected_adb_serials():
        operators.append(PhoneOperator(AdbPhoneBackend(serial)))
    if hardware_binary:
        operators.append(CHardwareOperator(hardware_binary))
    return operators
