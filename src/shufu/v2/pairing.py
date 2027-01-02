"""Offline 6-digit pairing codes and durable node tokens.

A pairing code is valid for 60 seconds and can be consumed once.  Successful
pairing issues a node token that later reconnects present instead of the code.
Tokens are stored as SHA-256 hashes in a local SQLite file.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
import sqlite3
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

PAIRING_TTL_SECONDS = 60.0
PAIRING_CODE_DIGITS = 6


class PairingError(ValueError):
    """Raised when a pairing code or node token is rejected."""


def generate_pairing_code() -> str:
    """Return a cryptographically random 6-digit pairing code."""

    return f"{secrets.randbelow(10 ** PAIRING_CODE_DIGITS):0{PAIRING_CODE_DIGITS}d}"


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


class PairingAuthority:
    """Issue one-time pairing codes and persist hashed node tokens."""

    def __init__(
        self,
        path: str | Path,
        *,
        clock: Callable[[], float] | None = None,
        ttl_seconds: float = PAIRING_TTL_SECONDS,
    ) -> None:
        self.path = Path(path).expanduser().resolve()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._clock = clock or time.time
        self.ttl_seconds = float(ttl_seconds)
        self._lock = threading.RLock()
        self._code: str | None = None
        self._expires_at = 0.0
        self._consumed = False
        self._connection = sqlite3.connect(
            str(self.path),
            timeout=30.0,
            check_same_thread=False,
            isolation_level=None,
        )
        self._connection.row_factory = sqlite3.Row
        self._connection.execute("PRAGMA journal_mode=WAL")
        self._connection.execute("PRAGMA synchronous=NORMAL")
        self._connection.execute(
            """
            CREATE TABLE IF NOT EXISTS node_tokens (
                node_id TEXT PRIMARY KEY,
                token_hash TEXT NOT NULL,
                created_at REAL NOT NULL
            )
            """
        )

    def close(self) -> None:
        with self._lock:
            self._connection.close()

    def issue_code(self) -> dict[str, Any]:
        """Create a fresh one-time code and invalidate any previous unused code."""

        with self._lock:
            self._code = generate_pairing_code()
            self._expires_at = self._clock() + self.ttl_seconds
            self._consumed = False
            remaining = max(0.0, self._expires_at - self._clock())
            return {
                "code": self._code,
                "expires_at": self._expires_at,
                "expires_in": remaining,
                "ttl_seconds": self.ttl_seconds,
            }

    def current_code(self) -> dict[str, Any] | None:
        """Return the active unused code, or ``None`` if missing or expired."""

        with self._lock:
            if not self._code or self._consumed:
                return None
            remaining = self._expires_at - self._clock()
            if remaining <= 0:
                return None
            return {
                "code": self._code,
                "expires_at": self._expires_at,
                "expires_in": remaining,
                "ttl_seconds": self.ttl_seconds,
            }

    def ensure_code(self) -> dict[str, Any]:
        current = self.current_code()
        return current if current is not None else self.issue_code()

    def consume_code(self, code: object) -> None:
        """Accept a matching unexpired code once, then invalidate it."""

        text = str(code or "").strip()
        with self._lock:
            if (
                not self._code
                or self._consumed
                or self._clock() >= self._expires_at
                or len(text) != PAIRING_CODE_DIGITS
                or not text.isdigit()
                or not hmac.compare_digest(text, self._code)
            ):
                raise PairingError("pairing code is invalid or expired")
            self._consumed = True
            self._code = None

    def issue_token(self, node_id: str) -> str:
        node = str(node_id).strip()
        if not node:
            raise PairingError("node id must not be empty")
        token = secrets.token_hex(16)
        with self._lock:
            self._connection.execute(
                """
                INSERT INTO node_tokens(node_id, token_hash, created_at)
                VALUES (?, ?, ?)
                ON CONFLICT(node_id) DO UPDATE SET
                    token_hash = excluded.token_hash,
                    created_at = excluded.created_at
                """,
                (node, hash_token(token), self._clock()),
            )
        return token

    def verify_token(self, node_id: str, token: object) -> bool:
        node = str(node_id).strip()
        presented = str(token or "")
        if not node or not presented:
            return False
        with self._lock:
            row = self._connection.execute(
                "SELECT token_hash FROM node_tokens WHERE node_id = ?",
                (node,),
            ).fetchone()
        if row is None:
            return False
        return hmac.compare_digest(str(row["token_hash"]), hash_token(presented))

    def known_nodes(self) -> list[str]:
        with self._lock:
            rows = self._connection.execute(
                "SELECT node_id FROM node_tokens ORDER BY node_id"
            ).fetchall()
        return [str(row["node_id"]) for row in rows]
