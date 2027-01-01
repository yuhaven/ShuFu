"""Single-core Friday runtime: chat, tools, and durable approvals.

``FridayCore`` is the in-process brain behind ``shufud``.  It streams model
tokens through :class:`~shufu.v2.models.ModelRouter`, invokes skills through
:class:`~shufu.v2.extensions.ExtensionManager`, and records L2 side effects in
the PR-01 approval FSM so a ticket can execute at most once.
"""

from __future__ import annotations

import json
import re
import threading
import uuid
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from shufu.runtimes.streaming import DELTA, DONE, ERROR, StreamChunk
from shufu.v2.extensions import ExtensionManager, SkillManifest
from shufu.v2.models import ModelRouter
from shufu.v2.store import StateStore
from shufu.v2.types import (
    ApprovalStatus,
    ApprovalTicket,
    IllegalTransitionError,
    InvalidApprovalError,
    RiskLevel,
    canonical_json,
)

DEFAULT_MEMORY_WINDOW = 20
DEFAULT_L1_LEASE_SECONDS = 300.0
_TOOL_CALL_RE = re.compile(
    r"<tool_call>\s*(\{.*?\})\s*</tool_call>",
    re.DOTALL,
)


@dataclass(frozen=True)
class ChatEvent:
    """One SSE-ready chat event: delta, tool, approval_pending, or done."""

    type: str
    data: dict[str, Any]


@dataclass(frozen=True)
class ToolRequest:
    """A host-visible request to run one already-registered skill."""

    name: str
    arguments: dict[str, Any]
    method: str = "call"


class FridayCore:
    """Coordinate model streaming, skill isolation, and approval tickets."""

    def __init__(
        self,
        store: StateStore,
        models: ModelRouter | None = None,
        extensions: ExtensionManager | None = None,
        *,
        memory_window: int = DEFAULT_MEMORY_WINDOW,
        l1_lease_seconds: float = DEFAULT_L1_LEASE_SECONDS,
    ) -> None:
        self.store = store
        self.models = models or ModelRouter()
        self.extensions = extensions or ExtensionManager()
        self.memory_window = max(1, int(memory_window))
        self.l1_lease_seconds = float(l1_lease_seconds)
        self._lock = threading.RLock()
        self._results: dict[str, dict[str, Any]] = {}
        self._closed = False
        self.extensions.discover()

    def close(self) -> None:
        """Stop skill workers.  The caller still owns the StateStore."""

        with self._lock:
            if self._closed:
                return
            self._closed = True
        self.extensions.close()

    def health(self) -> dict[str, Any]:
        return {
            "status": "ok",
            "service": "shufud",
            "protocol": "v2",
        }

    def list_nodes(self) -> dict[str, Any]:
        """Return the current node view.  Duplex membership arrives in PR-06."""

        return {
            "nodes": [
                {
                    "id": "local",
                    "role": "core",
                    "status": "online",
                    "transport": "http",
                }
            ]
        }

    def chat(
        self,
        *,
        session_id: str,
        user_text: str,
        model: str | None = None,
        tool: Mapping[str, Any] | None = None,
    ) -> Iterator[ChatEvent]:
        """Stream one chat turn and stop at the first L2 approval boundary."""

        session = str(session_id).strip() or "default"
        text = str(user_text)
        if not text.strip() and tool is None:
            raise ValueError("input must not be empty")
        self.store.ensure_session(session)
        if text.strip():
            self.store.add_raw_message(session, role="user", content=text)

        collected: list[str] = []
        if tool is None:
            messages = self._history(session)
            for chunk in self.models.stream_chat(messages, model=model):
                event = self._event_from_chunk(chunk)
                if event is None:
                    continue
                if event.type == "delta":
                    collected.append(str(event.data.get("text") or ""))
                yield event
                if event.type == "done" and event.data.get("ok") is False:
                    return
            assistant = "".join(collected)
            parsed = _parse_tool_request(assistant)
            if parsed is not None:
                tool = {
                    "name": parsed.name,
                    "arguments": parsed.arguments,
                    "method": parsed.method,
                }
            elif assistant:
                self.store.add_raw_message(session, role="assistant", content=assistant)
                yield ChatEvent("done", {"ok": True, "session_id": session})
                return
            else:
                yield ChatEvent("done", {"ok": True, "session_id": session})
                return

        request = _coerce_tool_request(tool)
        yield from self._run_tool(session, request)

    def decide_approval(self, ticket_id: str, approved: object) -> dict[str, Any]:
        """Approve or reject a ticket.  A repeated approval executes once."""

        if approved is not True and approved is not False:
            raise InvalidApprovalError("approval decision must be the boolean True or False")
        with self._lock:
            ticket = self.store.approve_ticket(ticket_id, approved)
            if approved is False:
                return {
                    "id": ticket.id,
                    "status": ticket.status.value,
                    "executed": False,
                    "tool_name": ticket.tool_name,
                }
            if ticket.status is ApprovalStatus.EXECUTED:
                cached = self._results.get(ticket.id)
                payload = {
                    "id": ticket.id,
                    "status": ticket.status.value,
                    "executed": False,
                    "tool_name": ticket.tool_name,
                }
                if cached is not None:
                    payload["result"] = cached
                return payload
            if ticket.status is not ApprovalStatus.APPROVED:
                raise IllegalTransitionError(
                    f"ticket {ticket.id} is {ticket.status.value} and cannot execute"
                )
            result = self._invoke_skill(ticket.tool_name, "call", ticket.arguments)
            executed = self.store.mark_executed(ticket.id)
            self._results[ticket.id] = result
            if ticket.session_id:
                self.store.add_raw_message(
                    ticket.session_id,
                    role="tool",
                    content=canonical_json(
                        {"tool": ticket.tool_name, "result": result, "ticket_id": ticket.id}
                    ),
                )
            return {
                "id": executed.id,
                "status": executed.status.value,
                "executed": True,
                "tool_name": executed.tool_name,
                "result": result,
            }

    def _history(self, session_id: str) -> list[dict[str, str]]:
        records = self.store.list_memory(session_id, layer="raw_message", limit=self.memory_window)
        messages: list[dict[str, str]] = []
        for record in records:
            role = record.role or "user"
            if role not in {"system", "user", "assistant", "tool"}:
                role = "user"
            messages.append({"role": role, "content": record.content})
        return messages

    def _event_from_chunk(self, chunk: StreamChunk) -> ChatEvent | None:
        if chunk.type == DELTA and chunk.delta:
            return ChatEvent("delta", {"text": chunk.delta})
        if chunk.type == ERROR:
            return ChatEvent(
                "done",
                {"ok": False, "error": chunk.error or "model stream failed"},
            )
        if chunk.type == DONE:
            return None
        return None

    def _run_tool(self, session_id: str, request: ToolRequest) -> Iterator[ChatEvent]:
        manifest = self._manifest(request.name)
        if manifest is None:
            yield ChatEvent(
                "tool",
                {
                    "name": request.name,
                    "ok": False,
                    "error": {"code": "unknown_skill", "message": f"unknown skill: {request.name}"},
                },
            )
            yield ChatEvent("done", {"ok": False, "session_id": session_id})
            return

        risk = RiskLevel(manifest.risk)
        if risk is RiskLevel.L0 or (
            risk is RiskLevel.L1 and self.store.has_active_lease(request.name, session_id)
        ):
            result = self._invoke_skill(request.name, request.method, request.arguments)
            yield ChatEvent("tool", {"name": request.name, "risk": risk.value, **result})
            self.store.add_raw_message(
                session_id,
                role="tool",
                content=canonical_json({"tool": request.name, "result": result}),
            )
            yield ChatEvent("done", {"ok": bool(result.get("ok", True)), "session_id": session_id})
            return

        ticket = self.store.create_or_get_ticket(
            _ticket_key(session_id, request),
            tool_name=request.name,
            arguments=request.arguments,
            risk_level=risk,
            session_id=session_id,
            description=manifest.description or f"{risk.value} skill {request.name}",
        )
        yield ChatEvent(
            "approval_pending",
            {
                "id": ticket.id,
                "tool_name": ticket.tool_name,
                "arguments": ticket.arguments,
                "risk_level": ticket.risk_level.value,
                "status": ticket.status.value,
                "description": ticket.description,
            },
        )
        yield ChatEvent(
            "done",
            {
                "ok": True,
                "session_id": session_id,
                "approval_pending": ticket.id,
            },
        )

    def _manifest(self, name: str) -> SkillManifest | None:
        manifests = {item.name: item for item in self.extensions.discover()}
        return manifests.get(name)

    def _invoke_skill(
        self,
        name: str,
        method: str,
        arguments: Mapping[str, Any],
    ) -> dict[str, Any]:
        return self.extensions.call(name, method or "call", dict(arguments))


def default_store_path(home: str | Path) -> Path:
    return Path(home) / "v2" / "state.sqlite"


def default_skills_dir(home: str | Path) -> Path:
    return Path(home) / "skills"


def _ticket_key(session_id: str, request: ToolRequest) -> str:
    return f"{session_id}:{request.name}:{canonical_json(request.arguments)}:{uuid.uuid4()}"


def _coerce_tool_request(tool: Mapping[str, Any] | None) -> ToolRequest:
    if not isinstance(tool, Mapping):
        raise ValueError("tool must be an object")
    name = str(tool.get("name") or tool.get("tool") or "").strip()
    if not name:
        raise ValueError("tool name must not be empty")
    raw_args = tool.get("arguments", tool.get("params", {}))
    if raw_args is None:
        raw_args = {}
    if not isinstance(raw_args, Mapping):
        raise ValueError("tool arguments must be an object")
    method = str(tool.get("method") or "call").strip() or "call"
    return ToolRequest(name=name, arguments=dict(raw_args), method=method)


def _parse_tool_request(text: str) -> ToolRequest | None:
    blob = text.strip()
    if not blob:
        return None
    match = _TOOL_CALL_RE.search(blob)
    candidate = match.group(1) if match else blob
    try:
        payload = json.loads(candidate)
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, dict):
        return None
    if "name" not in payload and "tool" not in payload:
        return None
    try:
        return _coerce_tool_request(payload)
    except ValueError:
        return None


def ticket_public_dict(ticket: ApprovalTicket) -> dict[str, Any]:
    return {
        "id": ticket.id,
        "tool_name": ticket.tool_name,
        "arguments": ticket.arguments,
        "risk_level": ticket.risk_level.value,
        "status": ticket.status.value,
        "session_id": ticket.session_id,
        "description": ticket.description,
    }
