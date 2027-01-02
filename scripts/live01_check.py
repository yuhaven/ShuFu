#!/usr/bin/env python3
"""LIVE-01 live check: operate a real device and confirm from observed state."""

from __future__ import annotations

import json
import statistics
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from shufu.operator.computer import LinuxComputerOperator
from shufu.operator.hardware import CHardwareOperator, compile_hardware_operator_stdio
from shufu.operator.loop import apply_operation
from shufu.operator.types import Operation


def measure(label: str, fn, repeats: int = 7) -> dict[str, float]:
    samples = []
    last = None
    for _ in range(repeats):
        started = time.perf_counter()
        last = fn()
        samples.append((time.perf_counter() - started) * 1000.0)
    return {
        "label": label,
        "p50_ms": statistics.median(samples),
        "min_ms": min(samples),
        "max_ms": max(samples),
        "n": repeats,
        "last": last,
    }


def main() -> int:
    report: dict[str, object] = {"computer": {}, "hardware": {}}

    computer = LinuxComputerOperator()
    before = computer.observe()
    original = str(before.fact("settings", {}).get("event_sounds"))
    if original not in {"true", "false"}:
        print("computer observe did not return event_sounds", file=sys.stderr)
        print(json.dumps(before.facts, ensure_ascii=False, indent=2))
        return 1
    target = "true" if original != "true" else "false"

    observe_stats = measure("computer.observe", computer.observe)
    try:
        step = apply_operation(
            computer,
            Operation("set_setting", {"name": "event_sounds", "value": target}),
            lambda state: state.fact("settings", {}).get("event_sounds") == target,
        )
        report["computer"] = {
            "before": dict(before.facts),
            "after": dict(step.after.facts),
            "ok": step.confirmation.ok,
            "changed": step.confirmation.changed,
            "observe_before_ms": step.observe_before_ms,
            "execute_ms": step.execute_ms,
            "observe_after_ms": step.observe_after_ms,
            "observe_p50_ms": observe_stats["p50_ms"],
        }
        print("COMPUTER_BEFORE", json.dumps(before.facts, ensure_ascii=False, sort_keys=True))
        print("COMPUTER_AFTER", json.dumps(step.after.facts, ensure_ascii=False, sort_keys=True))
        print(
            "COMPUTER_CONFIRM",
            step.confirmation.ok,
            step.confirmation.changed,
            f"observe_before_ms={step.observe_before_ms:.2f}",
            f"execute_ms={step.execute_ms:.2f}",
            f"observe_after_ms={step.observe_after_ms:.2f}",
        )
        if not step.confirmation.ok:
            return 1
    finally:
        computer.execute(Operation("set_setting", {"name": "event_sounds", "value": original}))

    with tempfile.TemporaryDirectory() as tmp:
        binary = Path(tmp) / "operator_stdio"
        compile_hardware_operator_stdio(binary, ROOT)
        hardware = CHardwareOperator(binary)
        try:
            hw_before = hardware.observe()
            step = apply_operation(
                hardware,
                Operation("set_output", {"name": "lamp", "on": True}),
                lambda state: state.fact("lamp") is True,
            )
            report["hardware"] = {
                "before": dict(hw_before.facts),
                "after": dict(step.after.facts),
                "ok": step.confirmation.ok,
                "changed": step.confirmation.changed,
                "observe_before_ms": step.observe_before_ms,
                "execute_ms": step.execute_ms,
                "observe_after_ms": step.observe_after_ms,
            }
            print("HARDWARE_BEFORE", json.dumps(hw_before.facts, ensure_ascii=False, sort_keys=True))
            print("HARDWARE_AFTER", json.dumps(step.after.facts, ensure_ascii=False, sort_keys=True))
            print(
                "HARDWARE_CONFIRM",
                step.confirmation.ok,
                step.confirmation.changed,
                f"observe_before_ms={step.observe_before_ms:.2f}",
                f"execute_ms={step.execute_ms:.2f}",
                f"observe_after_ms={step.observe_after_ms:.2f}",
            )
            if not step.confirmation.ok:
                return 1
        finally:
            hardware.close()

    print("LIVE01_REPORT", json.dumps(report, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
