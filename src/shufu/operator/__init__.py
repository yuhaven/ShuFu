"""Device operators that read state, act, and confirm from observed state."""

from shufu.operator.computer import LinuxComputerOperator
from shufu.operator.hardware import CHardwareOperator
from shufu.operator.loop import DeviceOperator, apply_operation, confirm_change, run_until
from shufu.operator.phone import PhoneOperator
from shufu.operator.registry import local_operators
from shufu.operator.types import (
    Confirmation,
    DeviceState,
    ExecutedOperation,
    Operation,
    OperatorError,
    TaskRecord,
)

__all__ = [
    "CHardwareOperator",
    "Confirmation",
    "DeviceOperator",
    "DeviceState",
    "ExecutedOperation",
    "LinuxComputerOperator",
    "Operation",
    "OperatorError",
    "PhoneOperator",
    "TaskRecord",
    "apply_operation",
    "confirm_change",
    "local_operators",
    "run_until",
]
