"""Domain types for a device operator.

Every computer, phone, and operating-system hardware device reads its own
state, executes an operation, then reads state again. Success is a change
in that observed state. A command that was only sent is not success.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Literal, Mapping


DeviceKind = Literal["computer", "phone", "hardware"]


class OperatorError(RuntimeError):
    """The operator could not read state or execute an operation."""


@dataclass(frozen=True)
class DeviceState:
    device_id: str
    kind: DeviceKind
    observed_at: str
    capabilities: tuple[str, ...]
    facts: Mapping[str, Any] = field(default_factory=dict)

    def fingerprint(self) -> str:
        payload = {
            "kind": self.kind,
            "capabilities": list(self.capabilities),
            "facts": self.facts,
        }
        return json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)

    def fact(self, key: str, default: Any = None) -> Any:
        return self.facts.get(key, default)


@dataclass(frozen=True)
class Operation:
    name: str
    arguments: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class Confirmation:
    ok: bool
    changed: bool
    matched: bool
    detail: str
    before: DeviceState
    after: DeviceState


@dataclass(frozen=True)
class ExecutedOperation:
    operation: Operation
    before: DeviceState
    after: DeviceState
    confirmation: Confirmation
    observe_before_ms: float
    execute_ms: float
    observe_after_ms: float


@dataclass(frozen=True)
class TaskRecord:
    utterance: str
    device_id: str
    steps: tuple[ExecutedOperation, ...]
    result: Confirmation
