"""Observe, execute, observe again, then confirm from device state."""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping
from typing import Any, Protocol

from shufu.operator.types import (
    Confirmation,
    DeviceState,
    ExecutedOperation,
    Operation,
    OperatorError,
    TaskRecord,
)


class DeviceOperator(Protocol):
    device_id: str
    kind: str

    def observe(self) -> DeviceState: ...

    def execute(self, operation: Operation) -> None: ...


Predicate = Callable[[DeviceState], bool]


def confirm_change(
    before: DeviceState,
    after: DeviceState,
    matched: bool,
    *,
    require_change: bool,
) -> Confirmation:
    changed = before.fingerprint() != after.fingerprint()
    if require_change and not changed:
        return Confirmation(
            ok=False,
            changed=False,
            matched=matched,
            detail="device state did not change after the operation",
            before=before,
            after=after,
        )
    if not matched:
        return Confirmation(
            ok=False,
            changed=changed,
            matched=False,
            detail="device state after the operation does not match the expected result",
            before=before,
            after=after,
        )
    return Confirmation(
        ok=True,
        changed=changed,
        matched=True,
        detail="device state shows the operation result",
        before=before,
        after=after,
    )


def apply_operation(
    operator: DeviceOperator,
    operation: Operation,
    predicate: Predicate,
    *,
    require_change: bool = True,
) -> ExecutedOperation:
    t0 = time.perf_counter()
    before = operator.observe()
    observe_before_ms = (time.perf_counter() - t0) * 1000.0

    t1 = time.perf_counter()
    operator.execute(operation)
    execute_ms = (time.perf_counter() - t1) * 1000.0

    t2 = time.perf_counter()
    after = operator.observe()
    observe_after_ms = (time.perf_counter() - t2) * 1000.0

    confirmation = confirm_change(
        before,
        after,
        predicate(after),
        require_change=require_change,
    )
    return ExecutedOperation(
        operation=operation,
        before=before,
        after=after,
        confirmation=confirmation,
        observe_before_ms=observe_before_ms,
        execute_ms=execute_ms,
        observe_after_ms=observe_after_ms,
    )


def run_until(
    operator: DeviceOperator,
    utterance: str,
    decide: Callable[[DeviceState, tuple[ExecutedOperation, ...]], Operation | None],
    done: Predicate,
    *,
    max_steps: int = 12,
) -> TaskRecord:
    steps: list[ExecutedOperation] = []
    state = operator.observe()
    if done(state):
        confirmation = Confirmation(
            ok=True,
            changed=False,
            matched=True,
            detail="device already shows the requested result",
            before=state,
            after=state,
        )
        return TaskRecord(utterance, operator.device_id, tuple(steps), confirmation)

    for _ in range(max_steps):
        operation = decide(state, tuple(steps))
        if operation is None:
            break
        if operation.name == "interrupt":
            operator.execute(operation)
            after = operator.observe()
            confirmation = Confirmation(
                ok=False,
                changed=state.fingerprint() != after.fingerprint(),
                matched=False,
                detail="operation stopped after interrupt",
                before=state,
                after=after,
            )
            return TaskRecord(utterance, operator.device_id, tuple(steps), confirmation)
        step = apply_operation(operator, operation, done, require_change=False)
        steps.append(step)
        state = step.after
        if done(state):
            confirmation = Confirmation(
                ok=True,
                changed=steps[0].before.fingerprint() != state.fingerprint(),
                matched=True,
                detail="device state shows the requested result",
                before=steps[0].before,
                after=state,
            )
            return TaskRecord(utterance, operator.device_id, tuple(steps), confirmation)

    last_before = steps[0].before if steps else state
    confirmation = Confirmation(
        ok=False,
        changed=last_before.fingerprint() != state.fingerprint(),
        matched=done(state),
        detail="device state never reached the requested result",
        before=last_before,
        after=state,
    )
    return TaskRecord(utterance, operator.device_id, tuple(steps), confirmation)


def parse_operation(payload: Mapping[str, Any]) -> Operation:
    name = payload.get("name")
    if not isinstance(name, str) or not name.strip():
        raise OperatorError("operation name must be a non-empty string")
    arguments = payload.get("arguments") or {}
    if not isinstance(arguments, Mapping):
        raise OperatorError("operation arguments must be an object")
    return Operation(name=name.strip(), arguments=dict(arguments))
