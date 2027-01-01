from __future__ import annotations

import json
import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path

from shufu.v2 import (
    ApprovalStatus,
    IllegalTransitionError,
    InvalidApprovalError,
    MemoryLayer,
    RiskLevel,
    StateStore,
    canonical_json,
)


class V2TypeTests(unittest.TestCase):
    def test_risk_and_approval_enums_use_stable_literals(self) -> None:
        self.assertEqual(RiskLevel.L0.value, "L0")
        self.assertEqual(RiskLevel.L1.value, "L1")
        self.assertEqual(RiskLevel.L2.value, "L2")
        self.assertEqual(
            [status.value for status in ApprovalStatus],
            ["PENDING", "APPROVED", "EXECUTED", "REJECTED", "EXPIRED"],
        )

    def test_canonical_json_sorts_keys_and_round_trips_nested_objects(self) -> None:
        encoded = canonical_json({"b": 2, "a": {"z": 1, "y": [3, 2]}})
        self.assertEqual(encoded, '{"a":{"y":[3,2],"z":1},"b":2}')
        self.assertEqual(json.loads(encoded), {"a": {"y": [3, 2], "z": 1}, "b": 2})


class V2StateStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self._temp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._temp.name) / "state.sqlite3"
        self.store = StateStore(self.db_path)

    def tearDown(self) -> None:
        self.store.close()
        self._temp.cleanup()

    def test_opens_single_file_database_in_wal_mode(self) -> None:
        connection = sqlite3.connect(self.db_path)
        try:
            journal = connection.execute("PRAGMA journal_mode").fetchone()[0]
            foreign_keys = connection.execute("PRAGMA foreign_keys").fetchone()[0]
        finally:
            connection.close()
        self.assertEqual(str(journal).lower(), "wal")
        # A fresh connection does not inherit foreign_keys; the store must enable it.
        store_fk = self.store._connection.execute("PRAGMA foreign_keys").fetchone()[0]
        self.assertEqual(int(store_fk), 1)
        self.assertEqual(int(foreign_keys), 0)

    def test_layered_memory_roundtrip_and_search(self) -> None:
        session = self.store.ensure_session("desk", title="Desk")
        self.assertEqual(session.id, "desk")
        self.assertEqual(session.title, "Desk")

        raw = self.store.add_raw_message("desk", role="user", content="remember the lamp pin")
        summary = self.store.add_summary(
            "desk",
            content="User asked about the lamp pin",
            source_ids=[raw.id],
        )
        preference = self.store.set_preference("desk", key="tone", value="concise")

        self.assertEqual(raw.layer, MemoryLayer.RAW_MESSAGE)
        self.assertEqual(summary.layer, MemoryLayer.SUMMARY)
        self.assertEqual(preference.layer, MemoryLayer.PREFERENCE)
        self.assertEqual(preference.key, "tone")
        self.assertEqual(preference.content, "concise")

        layers = {record.layer for record in self.store.list_memory("desk")}
        self.assertEqual(
            layers,
            {MemoryLayer.RAW_MESSAGE, MemoryLayer.SUMMARY, MemoryLayer.PREFERENCE},
        )
        hits = self.store.search_memory("lamp pin", session_id="desk")
        self.assertTrue(any(record.id == raw.id for record in hits))
        self.assertEqual(self.store.get_memory(summary.id).source_ids, (raw.id,))

        updated = self.store.set_preference("desk", key="tone", value="warm")
        self.assertEqual(updated.content, "warm")
        prefs = self.store.list_memory("desk", layer=MemoryLayer.PREFERENCE)
        self.assertEqual(len(prefs), 1)
        self.assertEqual(prefs[0].content, "warm")

    def test_create_or_get_ticket_is_idempotent_on_key(self) -> None:
        first = self.store.create_or_get_ticket(
            "idem-1",
            tool_name="write_pin",
            arguments={"pin": 2},
            risk_level=RiskLevel.L2,
            session_id="desk",
        )
        second = self.store.create_or_get_ticket(
            "idem-1",
            tool_name="write_pin",
            arguments={"pin": 99},
            risk_level=RiskLevel.L2,
            session_id="desk",
        )
        self.assertEqual(first.id, second.id)
        self.assertEqual(first.status, ApprovalStatus.PENDING)
        self.assertEqual(second.arguments, {"pin": 2})
        self.assertEqual(len(self.store.list_tickets()), 1)

    def test_atomic_pending_approved_executed_path(self) -> None:
        ticket = self.store.create_or_get_ticket(
            "flow-1",
            tool_name="write_pin",
            arguments={"pin": 2},
            risk_level=RiskLevel.L2,
        )
        approved = self.store.approve_ticket(ticket.id, approved=True)
        self.assertEqual(approved.status, ApprovalStatus.APPROVED)
        executed = self.store.mark_executed(ticket.id)
        self.assertEqual(executed.status, ApprovalStatus.EXECUTED)
        replay_approve = self.store.approve_ticket(ticket.id, approved=True)
        replay_execute = self.store.mark_executed(ticket.id)
        self.assertEqual(replay_approve.status, ApprovalStatus.EXECUTED)
        self.assertEqual(replay_execute.status, ApprovalStatus.EXECUTED)

    def test_illegal_transitions_are_rejected(self) -> None:
        ticket = self.store.create_or_get_ticket(
            "illegal-1",
            tool_name="write_pin",
            arguments={"pin": 2},
            risk_level=RiskLevel.L2,
        )
        with self.assertRaises(IllegalTransitionError):
            self.store.mark_executed(ticket.id)

        rejected = self.store.create_or_get_ticket(
            "illegal-2",
            tool_name="write_pin",
            arguments={"pin": 3},
            risk_level=RiskLevel.L2,
        )
        self.store.reject_ticket(rejected.id)
        with self.assertRaises(IllegalTransitionError):
            self.store.approve_ticket(rejected.id, approved=True)

        expired = self.store.create_or_get_ticket(
            "illegal-3",
            tool_name="write_pin",
            arguments={"pin": 4},
            risk_level=RiskLevel.L2,
        )
        self.store.expire_ticket(expired.id)
        with self.assertRaises(IllegalTransitionError):
            self.store.approve_ticket(expired.id, approved=True)

        approved = self.store.create_or_get_ticket(
            "illegal-4",
            tool_name="write_pin",
            arguments={"pin": 5},
            risk_level=RiskLevel.L2,
        )
        self.store.approve_ticket(approved.id, approved=True)
        with self.assertRaises(IllegalTransitionError):
            self.store.reject_ticket(approved.id)

    def test_literal_true_is_required_to_approve(self) -> None:
        ticket = self.store.create_or_get_ticket(
            "bool-1",
            tool_name="write_pin",
            arguments={"pin": 2},
            risk_level=RiskLevel.L2,
        )
        for decision in ("true", "True", 1, "yes", [True]):
            with self.assertRaises(InvalidApprovalError):
                self.store.approve_ticket(ticket.id, approved=decision)  # type: ignore[arg-type]
            current = self.store.get_ticket(ticket.id)
            self.assertEqual(current.status, ApprovalStatus.PENDING)

        denied = self.store.approve_ticket(ticket.id, approved=False)
        self.assertEqual(denied.status, ApprovalStatus.REJECTED)

    def test_nested_argument_snapshot_is_immune_to_caller_mutation(self) -> None:
        arguments = {"pin": {"number": 2}, "tags": ["a"]}
        ticket = self.store.create_or_get_ticket(
            "toctou-1",
            tool_name="write_pin",
            arguments=arguments,
            risk_level=RiskLevel.L2,
        )
        arguments["pin"]["number"] = 99
        arguments["tags"].append("mutated")
        loaded = self.store.get_ticket(ticket.id)
        self.assertEqual(loaded.arguments, {"pin": {"number": 2}, "tags": ["a"]})
        loaded.arguments["pin"]["number"] = 7
        reloaded = self.store.get_ticket(ticket.id)
        self.assertEqual(reloaded.arguments, {"pin": {"number": 2}, "tags": ["a"]})

    def test_capability_lease_grant_ttl_expiry_and_revocation(self) -> None:
        clock = {"now": 1_000.0}

        def now() -> float:
            return clock["now"]

        self.store.close()
        self.store = StateStore(self.db_path, clock=now)

        lease = self.store.grant_lease("gpio.write", ttl_seconds=10, session_id="desk")
        self.assertEqual(lease.risk_level, RiskLevel.L1)
        self.assertTrue(self.store.has_active_lease("gpio.write", session_id="desk"))

        clock["now"] = 1_011.0
        self.assertFalse(self.store.has_active_lease("gpio.write", session_id="desk"))
        purged = self.store.purge_expired_leases()
        self.assertGreaterEqual(purged, 1)

        clock["now"] = 2_000.0
        live = self.store.grant_lease("gpio.write", ttl_seconds=30, session_id="desk")
        self.assertTrue(self.store.has_active_lease("gpio.write", session_id="desk"))
        self.store.revoke_lease(live.id)
        self.assertFalse(self.store.has_active_lease("gpio.write", session_id="desk"))

    def test_audit_log_redacts_sensitive_fields(self) -> None:
        ticket = self.store.create_or_get_ticket(
            "audit-1",
            tool_name="save_secret",
            arguments={
                "name": "note.md",
                "content": "private generated text",
                "api_key": "sk-live",
                "nested": {"password": "hunter2", "pin": 2},
            },
            risk_level=RiskLevel.L2,
        )
        self.store.approve_ticket(ticket.id, approved=True)
        events = self.store.list_audit_events()
        self.assertGreaterEqual(len(events), 2)
        blob = json.dumps([event.details for event in events], ensure_ascii=False)
        self.assertNotIn("private generated text", blob)
        self.assertNotIn("sk-live", blob)
        self.assertNotIn("hunter2", blob)
        self.assertIn("[REDACTED]", blob)
        created = next(event for event in events if event.kind == "ticket_created")
        self.assertEqual(created.details["arguments"]["name"], "note.md")
        self.assertEqual(created.details["arguments"]["nested"]["pin"], 2)

    def test_concurrent_approvals_execute_at_most_once(self) -> None:
        ticket = self.store.create_or_get_ticket(
            "race-1",
            tool_name="write_pin",
            arguments={"pin": 2},
            risk_level=RiskLevel.L2,
        )
        errors: list[BaseException] = []
        successes = []

        def worker() -> None:
            try:
                successes.append(self.store.approve_ticket(ticket.id, approved=True).status)
            except BaseException as exc:  # noqa: BLE001 - collect unexpected failures
                errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        self.assertEqual(errors, [])
        self.assertTrue(successes)
        self.assertTrue(all(status == ApprovalStatus.APPROVED for status in successes))
        self.assertEqual(self.store.get_ticket(ticket.id).status, ApprovalStatus.APPROVED)
        granted = [event for event in self.store.list_audit_events() if event.kind == "ticket_approved"]
        self.assertEqual(len(granted), 1)

    def test_reopen_preserves_durable_ticket_and_audit(self) -> None:
        ticket = self.store.create_or_get_ticket(
            "durable-1",
            tool_name="write_pin",
            arguments={"pin": 2},
            risk_level=RiskLevel.L2,
        )
        self.store.approve_ticket(ticket.id, approved=True)
        self.store.close()
        self.store = StateStore(self.db_path)
        restored = self.store.create_or_get_ticket(
            "durable-1",
            tool_name="write_pin",
            arguments={"pin": 2},
            risk_level=RiskLevel.L2,
        )
        self.assertEqual(restored.id, ticket.id)
        self.assertEqual(restored.status, ApprovalStatus.APPROVED)
        self.assertGreaterEqual(len(self.store.list_audit_events()), 2)


if __name__ == "__main__":
    unittest.main()
