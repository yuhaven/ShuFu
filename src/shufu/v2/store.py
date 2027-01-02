from __future__ import annotations

import json
import sqlite3
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .types import (
    ApprovalStatus,
    ApprovalTicket,
    AuditEvent,
    CapabilityLease,
    IllegalTransitionError,
    InvalidApprovalError,
    MemoryLayer,
    MemoryRecord,
    RiskLevel,
    SessionRecord,
    canonical_arguments,
    canonical_json,
    canonical_snapshot,
)


SENSITIVE_MARKERS = (
    "token",
    "password",
    "secret",
    "api_key",
    "authorization",
    "content",
    "output",
    "prompt",
    "input",
)

_ALLOWED_TRANSITIONS: dict[ApprovalStatus, frozenset[ApprovalStatus]] = {
    ApprovalStatus.PENDING: frozenset(
        {ApprovalStatus.APPROVED, ApprovalStatus.REJECTED, ApprovalStatus.EXPIRED}
    ),
    ApprovalStatus.APPROVED: frozenset({ApprovalStatus.EXECUTED}),
    ApprovalStatus.EXECUTED: frozenset(),
    ApprovalStatus.REJECTED: frozenset(),
    ApprovalStatus.EXPIRED: frozenset(),
}


def utc_now() -> str:
    """Return a portable UTC timestamp in ISO-8601 form."""

    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def redact_audit_value(value: Any) -> Any:
    """Return a JSON-safe copy with conventionally sensitive fields removed."""

    if isinstance(value, dict):
        redacted: dict[str, Any] = {}
        for key, item in value.items():
            normalized = str(key).lower()
            redacted[str(key)] = (
                "[REDACTED]"
                if any(marker in normalized for marker in SENSITIVE_MARKERS)
                else redact_audit_value(item)
            )
        return redacted
    if isinstance(value, (list, tuple)):
        return [redact_audit_value(item) for item in value]
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return str(value)


class StateStore:
    """Single-file SQLite WAL store for sessions, memory, approvals, and leases."""

    def __init__(
        self,
        path: str | Path,
        *,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.path = Path(path).expanduser().resolve()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._clock = clock or time.time
        self._lock = threading.RLock()
        self._closed = False
        self._connection = sqlite3.connect(
            str(self.path),
            timeout=30.0,
            check_same_thread=False,
            isolation_level=None,
        )
        self._connection.row_factory = sqlite3.Row
        self._configure()
        self._init_schema()

    def _configure(self) -> None:
        self._connection.execute("PRAGMA journal_mode=WAL")
        self._connection.execute("PRAGMA synchronous=NORMAL")
        self._connection.execute("PRAGMA foreign_keys=ON")
        self._connection.execute("PRAGMA busy_timeout=5000")

    def _init_schema(self) -> None:
        self._connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS sessions (
                id TEXT PRIMARY KEY,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                title TEXT
            );
            CREATE TABLE IF NOT EXISTS memory (
                id TEXT PRIMARY KEY,
                session_id TEXT NOT NULL,
                layer TEXT NOT NULL CHECK(layer IN ('raw_message', 'summary', 'preference')),
                role TEXT,
                key TEXT,
                content TEXT NOT NULL,
                source_ids_json TEXT NOT NULL DEFAULT '[]',
                metadata_json TEXT NOT NULL DEFAULT '{}',
                created_at TEXT NOT NULL,
                FOREIGN KEY(session_id) REFERENCES sessions(id)
            );
            CREATE INDEX IF NOT EXISTS idx_memory_session_layer
                ON memory(session_id, layer, created_at);
            CREATE UNIQUE INDEX IF NOT EXISTS idx_memory_preference_key
                ON memory(session_id, key) WHERE layer = 'preference';
            CREATE TABLE IF NOT EXISTS tickets (
                id TEXT PRIMARY KEY,
                idempotency_key TEXT NOT NULL UNIQUE,
                session_id TEXT,
                tool_name TEXT NOT NULL,
                arguments_json TEXT NOT NULL,
                risk_level TEXT NOT NULL,
                status TEXT NOT NULL,
                description TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                expires_at REAL,
                FOREIGN KEY(session_id) REFERENCES sessions(id)
            );
            CREATE TABLE IF NOT EXISTS leases (
                id TEXT PRIMARY KEY,
                capability TEXT NOT NULL,
                risk_level TEXT NOT NULL,
                session_id TEXT,
                granted_at REAL NOT NULL,
                expires_at REAL NOT NULL,
                revoked_at REAL
            );
            CREATE INDEX IF NOT EXISTS idx_leases_capability
                ON leases(capability, session_id, expires_at);
            CREATE TABLE IF NOT EXISTS audit_events (
                id TEXT PRIMARY KEY,
                created_at TEXT NOT NULL,
                kind TEXT NOT NULL,
                session_id TEXT,
                ticket_id TEXT,
                lease_id TEXT,
                details_json TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_audit_created
                ON audit_events(created_at, id);
            """
        )

    def close(self) -> None:
        """Checkpoint WAL into the main database file and close the connection."""

        with self._lock:
            if self._closed:
                return
            try:
                self._connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            finally:
                self._connection.close()
                self._closed = True

    def __enter__(self) -> StateStore:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _ensure_open(self) -> None:
        if self._closed:
            raise RuntimeError("StateStore is closed")

    @contextmanager
    def _immediate(self) -> Iterator[sqlite3.Connection]:
        self._ensure_open()
        with self._lock:
            self._ensure_open()
            self._connection.execute("BEGIN IMMEDIATE")
            try:
                yield self._connection
            except Exception:
                self._connection.execute("ROLLBACK")
                raise
            else:
                self._connection.execute("COMMIT")

    def _now(self) -> float:
        return float(self._clock())

    def _touch_session(self, db: sqlite3.Connection, session_id: str, title: str | None = None) -> SessionRecord:
        now = utc_now()
        db.execute(
            """
            INSERT INTO sessions(id, created_at, updated_at, title)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                updated_at = excluded.updated_at,
                title = COALESCE(excluded.title, sessions.title)
            """,
            (session_id, now, now, title),
        )
        row = db.execute(
            "SELECT id, created_at, updated_at, title FROM sessions WHERE id = ?",
            (session_id,),
        ).fetchone()
        assert row is not None
        return SessionRecord(
            id=str(row["id"]),
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
            title=row["title"],
        )

    def ensure_session(self, session_id: str, title: str | None = None) -> SessionRecord:
        """Create a session once and refresh its modification timestamp."""

        if not str(session_id).strip():
            raise ValueError("session_id must not be empty")
        with self._immediate() as db:
            return self._touch_session(db, str(session_id), title)

    def get_session(self, session_id: str) -> SessionRecord | None:
        """Return one session or ``None`` when it does not exist."""

        with self._lock:
            self._ensure_open()
            row = self._connection.execute(
                "SELECT id, created_at, updated_at, title FROM sessions WHERE id = ?",
                (session_id,),
            ).fetchone()
        if row is None:
            return None
        return SessionRecord(
            id=str(row["id"]),
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
            title=row["title"],
        )

    def list_sessions(self) -> list[SessionRecord]:
        """List sessions from most recently updated to least recent."""

        with self._lock:
            self._ensure_open()
            rows = self._connection.execute(
                "SELECT id, created_at, updated_at, title FROM sessions ORDER BY updated_at DESC"
            ).fetchall()
        return [
            SessionRecord(
                id=str(row["id"]),
                created_at=str(row["created_at"]),
                updated_at=str(row["updated_at"]),
                title=row["title"],
            )
            for row in rows
        ]

    def _memory_from_row(self, row: sqlite3.Row) -> MemoryRecord:
        source_ids = tuple(json.loads(row["source_ids_json"] or "[]"))
        metadata = json.loads(row["metadata_json"] or "{}")
        return MemoryRecord(
            id=str(row["id"]),
            session_id=str(row["session_id"]),
            layer=MemoryLayer(str(row["layer"])),
            content=str(row["content"]),
            created_at=str(row["created_at"]),
            role=row["role"],
            key=row["key"],
            source_ids=source_ids,
            metadata=metadata if isinstance(metadata, dict) else {},
        )

    def _insert_memory(
        self,
        db: sqlite3.Connection,
        *,
        session_id: str,
        layer: MemoryLayer,
        content: str,
        role: str | None = None,
        key: str | None = None,
        source_ids: list[str] | tuple[str, ...] | None = None,
        metadata: dict[str, Any] | None = None,
        memory_id: str | None = None,
    ) -> MemoryRecord:
        self._touch_session(db, session_id)
        identifier = memory_id or str(uuid.uuid4())
        created_at = utc_now()
        db.execute(
            """
            INSERT INTO memory(
                id, session_id, layer, role, key, content,
                source_ids_json, metadata_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                identifier,
                session_id,
                layer.value,
                role,
                key,
                content,
                canonical_json(list(source_ids or ())),
                canonical_json(canonical_snapshot(metadata or {})),
                created_at,
            ),
        )
        row = db.execute("SELECT * FROM memory WHERE id = ?", (identifier,)).fetchone()
        assert row is not None
        return self._memory_from_row(row)

    def add_raw_message(
        self,
        session_id: str,
        *,
        role: str,
        content: str,
        memory_id: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> MemoryRecord:
        """Append an immutable raw conversation message."""

        if role not in {"system", "user", "assistant", "tool"}:
            raise ValueError(f"Unsupported message role: {role}")
        with self._immediate() as db:
            return self._insert_memory(
                db,
                session_id=session_id,
                layer=MemoryLayer.RAW_MESSAGE,
                content=content,
                role=role,
                metadata=metadata,
                memory_id=memory_id,
            )

    def add_summary(
        self,
        session_id: str,
        *,
        content: str,
        source_ids: list[str] | tuple[str, ...] | None = None,
        memory_id: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> MemoryRecord:
        """Store a derived summary that can cite exact raw-message IDs."""

        with self._immediate() as db:
            return self._insert_memory(
                db,
                session_id=session_id,
                layer=MemoryLayer.SUMMARY,
                content=content,
                source_ids=source_ids,
                metadata=metadata,
                memory_id=memory_id,
            )

    def set_preference(
        self,
        session_id: str,
        *,
        key: str,
        value: str,
        metadata: dict[str, Any] | None = None,
    ) -> MemoryRecord:
        """Create or replace one long-term preference for a session."""

        if not str(key).strip():
            raise ValueError("preference key must not be empty")
        with self._immediate() as db:
            self._touch_session(db, session_id)
            existing = db.execute(
                """
                SELECT id FROM memory
                WHERE session_id = ? AND layer = 'preference' AND key = ?
                """,
                (session_id, key),
            ).fetchone()
            created_at = utc_now()
            payload = (
                value,
                canonical_json(canonical_snapshot(metadata or {})),
                created_at,
            )
            if existing is None:
                identifier = str(uuid.uuid4())
                db.execute(
                    """
                    INSERT INTO memory(
                        id, session_id, layer, role, key, content,
                        source_ids_json, metadata_json, created_at
                    ) VALUES (?, ?, 'preference', NULL, ?, ?, '[]', ?, ?)
                    """,
                    (identifier, session_id, key, *payload),
                )
            else:
                identifier = str(existing["id"])
                db.execute(
                    """
                    UPDATE memory
                    SET content = ?, metadata_json = ?, created_at = ?
                    WHERE id = ?
                    """,
                    (*payload, identifier),
                )
            row = db.execute("SELECT * FROM memory WHERE id = ?", (identifier,)).fetchone()
            assert row is not None
            return self._memory_from_row(row)

    def get_memory(self, memory_id: str) -> MemoryRecord:
        """Load one memory record by ID."""

        with self._lock:
            self._ensure_open()
            row = self._connection.execute(
                "SELECT * FROM memory WHERE id = ?", (memory_id,)
            ).fetchone()
        if row is None:
            raise KeyError(memory_id)
        return self._memory_from_row(row)

    def delete_memory(self, memory_id: str) -> MemoryRecord:
        """Delete one memory record and return the snapshot that was removed."""

        record = self.get_memory(memory_id)
        with self._immediate() as db:
            db.execute("DELETE FROM memory WHERE id = ?", (memory_id,))
        return record

    def list_memory(
        self,
        session_id: str,
        *,
        layer: MemoryLayer | str | None = None,
        limit: int = 100,
    ) -> list[MemoryRecord]:
        """Return session memory in chronological order, optionally filtered by layer."""

        if limit <= 0:
            return []
        query = "SELECT * FROM memory WHERE session_id = ?"
        params: list[Any] = [session_id]
        if layer is not None:
            query += " AND layer = ?"
            params.append(MemoryLayer(layer).value)
        query += " ORDER BY created_at ASC, rowid ASC LIMIT ?"
        params.append(limit)
        with self._lock:
            self._ensure_open()
            rows = self._connection.execute(query, tuple(params)).fetchall()
        return [self._memory_from_row(row) for row in rows]

    def search_memory(
        self,
        query: str,
        *,
        session_id: str | None = None,
        layer: MemoryLayer | str | None = None,
        limit: int = 50,
    ) -> list[MemoryRecord]:
        """Search memory content with a literal substring match."""

        needle = str(query)
        if not needle or limit <= 0:
            return []
        sql = "SELECT * FROM memory WHERE content LIKE ? ESCAPE '\\'"
        escaped = needle.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        params: list[Any] = [f"%{escaped}%"]
        if session_id is not None:
            sql += " AND session_id = ?"
            params.append(session_id)
        if layer is not None:
            sql += " AND layer = ?"
            params.append(MemoryLayer(layer).value)
        sql += " ORDER BY created_at DESC, rowid DESC LIMIT ?"
        params.append(limit)
        with self._lock:
            self._ensure_open()
            rows = self._connection.execute(sql, tuple(params)).fetchall()
        return [self._memory_from_row(row) for row in rows]

    def _ticket_from_row(self, row: sqlite3.Row) -> ApprovalTicket:
        arguments = json.loads(row["arguments_json"])
        if not isinstance(arguments, dict):
            arguments = {}
        expires_at = row["expires_at"]
        return ApprovalTicket(
            id=str(row["id"]),
            idempotency_key=str(row["idempotency_key"]),
            tool_name=str(row["tool_name"]),
            arguments=arguments,
            risk_level=RiskLevel(str(row["risk_level"])),
            status=ApprovalStatus(str(row["status"])),
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
            session_id=row["session_id"],
            description=str(row["description"] or ""),
            expires_at=None if expires_at is None else float(expires_at),
        )

    def _append_audit(
        self,
        db: sqlite3.Connection,
        *,
        kind: str,
        details: dict[str, Any],
        session_id: str | None = None,
        ticket_id: str | None = None,
        lease_id: str | None = None,
    ) -> None:
        db.execute(
            """
            INSERT INTO audit_events(
                id, created_at, kind, session_id, ticket_id, lease_id, details_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                str(uuid.uuid4()),
                utc_now(),
                kind,
                session_id,
                ticket_id,
                lease_id,
                canonical_json(redact_audit_value(canonical_snapshot(details))),
            ),
        )

    def _load_ticket(self, db: sqlite3.Connection, ticket_id: str) -> sqlite3.Row:
        row = db.execute("SELECT * FROM tickets WHERE id = ?", (ticket_id,)).fetchone()
        if row is None:
            raise KeyError(ticket_id)
        return row

    def _maybe_expire_pending(self, db: sqlite3.Connection, row: sqlite3.Row) -> sqlite3.Row:
        if str(row["status"]) != ApprovalStatus.PENDING.value:
            return row
        expires_at = row["expires_at"]
        if expires_at is None or float(expires_at) > self._now():
            return row
        now = utc_now()
        updated = db.execute(
            """
            UPDATE tickets SET status = ?, updated_at = ?
            WHERE id = ? AND status = ?
            """,
            (
                ApprovalStatus.EXPIRED.value,
                now,
                row["id"],
                ApprovalStatus.PENDING.value,
            ),
        )
        if updated.rowcount:
            self._append_audit(
                db,
                kind="ticket_expired",
                details={"reason": "ttl_elapsed"},
                session_id=row["session_id"],
                ticket_id=str(row["id"]),
            )
        return self._load_ticket(db, str(row["id"]))

    def create_or_get_ticket(
        self,
        idempotency_key: str,
        *,
        tool_name: str,
        arguments: dict[str, Any],
        risk_level: RiskLevel | str,
        session_id: str | None = None,
        description: str = "",
        ttl_seconds: float | None = None,
    ) -> ApprovalTicket:
        """Create a pending ticket, or return the existing ticket for this key."""

        key = str(idempotency_key).strip()
        if not key:
            raise ValueError("idempotency_key must not be empty")
        if not str(tool_name).strip():
            raise ValueError("tool_name must not be empty")
        snapshot = canonical_arguments(arguments)
        arguments_json = canonical_json(snapshot)
        level = RiskLevel(risk_level)
        expires_at = None if ttl_seconds is None else self._now() + float(ttl_seconds)
        with self._immediate() as db:
            existing = db.execute(
                "SELECT * FROM tickets WHERE idempotency_key = ?", (key,)
            ).fetchone()
            if existing is not None:
                existing = self._maybe_expire_pending(db, existing)
                return self._ticket_from_row(existing)
            if session_id:
                self._touch_session(db, session_id)
            ticket_id = str(uuid.uuid4())
            now = utc_now()
            try:
                db.execute(
                    """
                    INSERT INTO tickets(
                        id, idempotency_key, session_id, tool_name, arguments_json,
                        risk_level, status, description, created_at, updated_at, expires_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        ticket_id,
                        key,
                        session_id,
                        tool_name,
                        arguments_json,
                        level.value,
                        ApprovalStatus.PENDING.value,
                        description,
                        now,
                        now,
                        expires_at,
                    ),
                )
            except sqlite3.IntegrityError:
                raced = db.execute(
                    "SELECT * FROM tickets WHERE idempotency_key = ?", (key,)
                ).fetchone()
                if raced is None:
                    raise
                raced = self._maybe_expire_pending(db, raced)
                return self._ticket_from_row(raced)
            self._append_audit(
                db,
                kind="ticket_created",
                details={
                    "idempotency_key": key,
                    "tool_name": tool_name,
                    "arguments": snapshot,
                    "risk_level": level.value,
                    "status": ApprovalStatus.PENDING.value,
                },
                session_id=session_id,
                ticket_id=ticket_id,
            )
            return self._ticket_from_row(self._load_ticket(db, ticket_id))

    def get_ticket(self, ticket_id: str) -> ApprovalTicket:
        """Return one ticket, auto-expiring it when its TTL has elapsed."""

        with self._immediate() as db:
            row = self._maybe_expire_pending(db, self._load_ticket(db, ticket_id))
            ticket = self._ticket_from_row(row)
        # Decode a fresh copy so callers cannot mutate the stored snapshot.
        return ApprovalTicket(
            id=ticket.id,
            idempotency_key=ticket.idempotency_key,
            tool_name=ticket.tool_name,
            arguments=canonical_snapshot(ticket.arguments),
            risk_level=ticket.risk_level,
            status=ticket.status,
            created_at=ticket.created_at,
            updated_at=ticket.updated_at,
            session_id=ticket.session_id,
            description=ticket.description,
            expires_at=ticket.expires_at,
        )

    def list_tickets(self, *, status: ApprovalStatus | str | None = None) -> list[ApprovalTicket]:
        """List tickets in creation order, optionally filtered by status."""

        sql = "SELECT * FROM tickets"
        params: tuple[Any, ...] = ()
        if status is not None:
            sql += " WHERE status = ?"
            params = (ApprovalStatus(status).value,)
        sql += " ORDER BY created_at ASC, rowid ASC"
        with self._lock:
            self._ensure_open()
            rows = self._connection.execute(sql, params).fetchall()
        return [self._ticket_from_row(row) for row in rows]

    def _transition(
        self,
        ticket_id: str,
        *,
        expected: ApprovalStatus,
        target: ApprovalStatus,
        audit_kind: str,
        details: dict[str, Any] | None = None,
        idempotent_statuses: frozenset[ApprovalStatus] | None = None,
    ) -> ApprovalTicket:
        allowed = _ALLOWED_TRANSITIONS[expected]
        if target not in allowed:
            raise IllegalTransitionError(
                f"illegal approval transition {expected.value} -> {target.value}"
            )
        with self._immediate() as db:
            row = self._maybe_expire_pending(db, self._load_ticket(db, ticket_id))
            current = ApprovalStatus(str(row["status"]))
            if idempotent_statuses and current in idempotent_statuses:
                return self._ticket_from_row(row)
            if current != expected:
                raise IllegalTransitionError(
                    f"illegal approval transition {current.value} -> {target.value}"
                )
            now = utc_now()
            updated = db.execute(
                """
                UPDATE tickets SET status = ?, updated_at = ?
                WHERE id = ? AND status = ?
                """,
                (target.value, now, ticket_id, expected.value),
            )
            if updated.rowcount != 1:
                latest = self._load_ticket(db, ticket_id)
                latest_status = ApprovalStatus(str(latest["status"]))
                if idempotent_statuses and latest_status in idempotent_statuses:
                    return self._ticket_from_row(latest)
                raise IllegalTransitionError(
                    f"illegal approval transition {latest_status.value} -> {target.value}"
                )
            payload = {"from": expected.value, "to": target.value}
            if details:
                payload.update(details)
            self._append_audit(
                db,
                kind=audit_kind,
                details=payload,
                session_id=row["session_id"],
                ticket_id=ticket_id,
            )
            return self._ticket_from_row(self._load_ticket(db, ticket_id))

    def approve_ticket(self, ticket_id: str, approved: object = True) -> ApprovalTicket:
        """Approve or reject a pending ticket using a literal boolean decision.

        Only ``approved is True`` moves ``PENDING`` to ``APPROVED``. Truthy
        strings, integers, and other objects never approve a side effect.
        ``approved is False`` rejects the ticket. Retries after a successful
        approval or execution return the current durable ticket.
        """

        if approved is True:
            return self._transition(
                ticket_id,
                expected=ApprovalStatus.PENDING,
                target=ApprovalStatus.APPROVED,
                audit_kind="ticket_approved",
                idempotent_statuses=frozenset(
                    {ApprovalStatus.APPROVED, ApprovalStatus.EXECUTED}
                ),
            )
        if approved is False:
            return self.reject_ticket(ticket_id)
        raise InvalidApprovalError("approval decision must be the boolean True or False")

    def reject_ticket(self, ticket_id: str) -> ApprovalTicket:
        """Reject a pending ticket. Repeating the same rejection is idempotent."""

        return self._transition(
            ticket_id,
            expected=ApprovalStatus.PENDING,
            target=ApprovalStatus.REJECTED,
            audit_kind="ticket_rejected",
            idempotent_statuses=frozenset({ApprovalStatus.REJECTED}),
        )

    def expire_ticket(self, ticket_id: str) -> ApprovalTicket:
        """Expire a pending ticket. Repeating the same expiry is idempotent."""

        return self._transition(
            ticket_id,
            expected=ApprovalStatus.PENDING,
            target=ApprovalStatus.EXPIRED,
            audit_kind="ticket_expired",
            details={"reason": "explicit"},
            idempotent_statuses=frozenset({ApprovalStatus.EXPIRED}),
        )

    def mark_executed(self, ticket_id: str) -> ApprovalTicket:
        """Mark an approved ticket executed. Replays after execution are idempotent."""

        return self._transition(
            ticket_id,
            expected=ApprovalStatus.APPROVED,
            target=ApprovalStatus.EXECUTED,
            audit_kind="ticket_executed",
            idempotent_statuses=frozenset({ApprovalStatus.EXECUTED}),
        )

    def _lease_from_row(self, row: sqlite3.Row) -> CapabilityLease:
        revoked = row["revoked_at"]
        return CapabilityLease(
            id=str(row["id"]),
            capability=str(row["capability"]),
            risk_level=RiskLevel(str(row["risk_level"])),
            granted_at=float(row["granted_at"]),
            expires_at=float(row["expires_at"]),
            session_id=row["session_id"],
            revoked_at=None if revoked is None else float(revoked),
        )

    def grant_lease(
        self,
        capability: str,
        *,
        ttl_seconds: float,
        session_id: str | None = None,
        risk_level: RiskLevel | str = RiskLevel.L1,
    ) -> CapabilityLease:
        """Grant a timed L1 capability lease."""

        name = str(capability).strip()
        if not name:
            raise ValueError("capability must not be empty")
        ttl = float(ttl_seconds)
        if ttl <= 0:
            raise ValueError("ttl_seconds must be positive")
        level = RiskLevel(risk_level)
        if level is not RiskLevel.L1:
            raise ValueError("capability leases are limited to L1")
        now = self._now()
        lease_id = str(uuid.uuid4())
        with self._immediate() as db:
            if session_id:
                self._touch_session(db, session_id)
            db.execute(
                """
                INSERT INTO leases(
                    id, capability, risk_level, session_id, granted_at, expires_at, revoked_at
                ) VALUES (?, ?, ?, ?, ?, ?, NULL)
                """,
                (lease_id, name, level.value, session_id, now, now + ttl),
            )
            self._append_audit(
                db,
                kind="lease_granted",
                details={
                    "capability": name,
                    "ttl_seconds": ttl,
                    "risk_level": level.value,
                },
                session_id=session_id,
                lease_id=lease_id,
            )
            row = db.execute("SELECT * FROM leases WHERE id = ?", (lease_id,)).fetchone()
            assert row is not None
            return self._lease_from_row(row)

    def has_active_lease(self, capability: str, session_id: str | None = None) -> bool:
        """Return True when a non-revoked, unexpired lease covers the capability."""

        now = self._now()
        sql = """
            SELECT 1 FROM leases
            WHERE capability = ?
              AND revoked_at IS NULL
              AND expires_at > ?
        """
        params: list[Any] = [capability, now]
        if session_id is not None:
            sql += " AND (session_id = ? OR session_id IS NULL)"
            params.append(session_id)
        sql += " LIMIT 1"
        with self._lock:
            self._ensure_open()
            row = self._connection.execute(sql, tuple(params)).fetchone()
        return row is not None

    def revoke_lease(self, lease_id: str) -> CapabilityLease:
        """Revoke a lease immediately. Revoking an already revoked lease is idempotent."""

        with self._immediate() as db:
            row = db.execute("SELECT * FROM leases WHERE id = ?", (lease_id,)).fetchone()
            if row is None:
                raise KeyError(lease_id)
            if row["revoked_at"] is None:
                now = self._now()
                db.execute(
                    "UPDATE leases SET revoked_at = ? WHERE id = ? AND revoked_at IS NULL",
                    (now, lease_id),
                )
                self._append_audit(
                    db,
                    kind="lease_revoked",
                    details={"capability": row["capability"]},
                    session_id=row["session_id"],
                    lease_id=lease_id,
                )
                row = db.execute("SELECT * FROM leases WHERE id = ?", (lease_id,)).fetchone()
                assert row is not None
            return self._lease_from_row(row)

    def purge_expired_leases(self) -> int:
        """Delete revoked or expired leases and return the number of removed rows."""

        now = self._now()
        with self._immediate() as db:
            deleted = db.execute(
                """
                DELETE FROM leases
                WHERE revoked_at IS NOT NULL OR expires_at <= ?
                """,
                (now,),
            )
            count = int(deleted.rowcount)
            if count:
                self._append_audit(
                    db,
                    kind="leases_purged",
                    details={"removed": count},
                )
            return count

    def list_audit_events(self, *, limit: int = 1000) -> list[AuditEvent]:
        """Return redacted audit events in append order."""

        if limit <= 0:
            return []
        with self._lock:
            self._ensure_open()
            rows = self._connection.execute(
                """
                SELECT id, created_at, kind, session_id, ticket_id, lease_id, details_json
                FROM audit_events
                ORDER BY created_at ASC, rowid ASC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        events: list[AuditEvent] = []
        for row in rows:
            details = json.loads(row["details_json"])
            events.append(
                AuditEvent(
                    id=str(row["id"]),
                    created_at=str(row["created_at"]),
                    kind=str(row["kind"]),
                    details=details if isinstance(details, dict) else {},
                    session_id=row["session_id"],
                    ticket_id=row["ticket_id"],
                    lease_id=row["lease_id"],
                )
            )
        return events
