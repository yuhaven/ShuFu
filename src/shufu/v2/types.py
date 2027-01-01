from __future__ import annotations

import json
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Mapping


class RiskLevel(str, Enum):
    """Host-visible risk class for a tool call or capability lease."""

    L0 = "L0"
    L1 = "L1"
    L2 = "L2"


class ApprovalStatus(str, Enum):
    """Durable approval finite-state machine states."""

    PENDING = "PENDING"
    APPROVED = "APPROVED"
    EXECUTED = "EXECUTED"
    REJECTED = "REJECTED"
    EXPIRED = "EXPIRED"


class MemoryLayer(str, Enum):
    """Layered memory stored beside a session."""

    RAW_MESSAGE = "raw_message"
    SUMMARY = "summary"
    PREFERENCE = "preference"


class StoreError(Exception):
    """Base error for v2 persistence and approval failures."""


class IllegalTransitionError(StoreError):
    """Raised when an approval ticket is asked to take a forbidden FSM edge."""


class InvalidApprovalError(StoreError):
    """Raised when an approval decision is not the literal boolean True or False."""


def canonical_json(value: Any) -> str:
    """Serialize finite JSON data with sorted keys and no insignificant whitespace.

    Round-tripping through this encoding produces a deep-copied snapshot that is
    independent of later mutations to the caller's original object graph.
    """

    try:
        return json.dumps(
            value,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )
    except (TypeError, ValueError) as exc:
        raise ValueError("value must be finite JSON data") from exc


def canonical_snapshot(value: Any) -> Any:
    """Return a deep JSON copy of ``value`` using :func:`canonical_json`."""

    return json.loads(canonical_json(value))


def canonical_arguments(arguments: Any) -> dict[str, Any]:
    """Validate tool arguments and return an immutable-by-copy JSON object."""

    if not isinstance(arguments, Mapping):
        raise TypeError("tool arguments must be an object")
    snapshot = canonical_snapshot(dict(arguments))
    if not isinstance(snapshot, dict):
        raise TypeError("tool arguments must be an object")
    return snapshot


@dataclass(frozen=True)
class SessionRecord:
    """One durable conversation session."""

    id: str
    created_at: str
    updated_at: str
    title: str | None = None


@dataclass(frozen=True)
class MemoryRecord:
    """One layered memory item: raw message, summary, or long-term preference."""

    id: str
    session_id: str
    layer: MemoryLayer
    content: str
    created_at: str
    role: str | None = None
    key: str | None = None
    source_ids: tuple[str, ...] = ()
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ApprovalTicket:
    """Durable approval request with a canonical argument snapshot."""

    id: str
    idempotency_key: str
    tool_name: str
    arguments: dict[str, Any]
    risk_level: RiskLevel
    status: ApprovalStatus
    created_at: str
    updated_at: str
    session_id: str | None = None
    description: str = ""
    expires_at: float | None = None


@dataclass(frozen=True)
class CapabilityLease:
    """Timed L1 capability grant that can be checked, revoked, or purged."""

    id: str
    capability: str
    risk_level: RiskLevel
    granted_at: float
    expires_at: float
    session_id: str | None = None
    revoked_at: float | None = None


@dataclass(frozen=True)
class AuditEvent:
    """Redacted, append-only record of store-side security events."""

    id: str
    created_at: str
    kind: str
    details: dict[str, Any]
    session_id: str | None = None
    ticket_id: str | None = None
    lease_id: str | None = None
