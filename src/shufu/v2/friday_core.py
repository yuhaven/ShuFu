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
MAX_TOOL_ROUNDS = 3
_TOOL_CALL_START = "<tool_call>"
_TOOL_CALL_END = "</tool_call>"
_TOOL_CALL_RE = re.compile(
    r"<tool_call>\s*(\{.*?\})\s*</tool_call>",
    re.DOTALL,
)
_CLAIMED_WITHOUT_RESULT = (
    "execution already claimed; the skill will not be retried"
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


class VisibleDeltaFilter:
    """Hold back ``<tool_call>`` markup so clients only see user-facing text."""

    def __init__(self) -> None:
        self._buf = ""
        self._in_tool = False

    def feed(self, text: str) -> str:
        self._buf += text
        visible: list[str] = []
        while self._buf:
            if self._in_tool:
                end = self._buf.find(_TOOL_CALL_END)
                if end < 0:
                    keep = _partial_suffix(self._buf, _TOOL_CALL_END)
                    self._buf = self._buf[-keep:] if keep else ""
                    break
                self._buf = self._buf[end + len(_TOOL_CALL_END) :]
                self._in_tool = False
                continue
            start = self._buf.find(_TOOL_CALL_START)
            if start >= 0:
                visible.append(self._buf[:start])
                self._buf = self._buf[start + len(_TOOL_CALL_START) :]
                self._in_tool = True
                continue
            hold = _partial_suffix(self._buf, _TOOL_CALL_START)
            visible.append(self._buf[:-hold] if hold else self._buf)
            self._buf = self._buf[-hold:] if hold else ""
            break
        return "".join(visible)

    def flush(self) -> str:
        if self._in_tool:
            self._buf = ""
            self._in_tool = False
            return ""
        leftover = self._buf
        self._buf = ""
        return leftover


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
        nodes: Any = None,
    ) -> None:
        self.store = store
        self.models = models or ModelRouter()
        self.extensions = extensions or ExtensionManager()
        self.memory_window = max(1, int(memory_window))
        self.l1_lease_seconds = float(l1_lease_seconds)
        self.nodes = nodes
        self._lock = threading.RLock()
        self._results: dict[str, dict[str, Any]] = {}
        self._closed = False
        self.extensions.discover()

    def attach_nodes(self, nodes: Any) -> None:
        """Attach the LAN duplex service used by pairing and command push."""

        self.nodes = nodes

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
        """Return the local core plus any paired LAN nodes."""

        nodes: list[dict[str, Any]] = [
            {
                "id": "local",
                "role": "core",
                "status": "online",
                "transport": "http",
            }
        ]
        if self.nodes is not None:
            nodes.extend(self.nodes.list_nodes())
        return {"nodes": nodes}

    def pairing_code(self) -> dict[str, Any]:
        """Return the active 6-digit offline pairing code, issuing one if needed."""

        if self.nodes is None:
            raise ValueError("node duplex service is not running")
        return self.nodes.pairing.ensure_code()

    def push_node_command(
        self,
        node_id: str,
        op: str,
        arguments: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Queue a command for a paired LAN node and push it when online."""

        if self.nodes is None:
            raise ValueError("node duplex service is not running")
        return self.nodes.push_command(node_id, op, arguments)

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

        request: ToolRequest | None = None
        if tool is not None:
            request = _coerce_tool_request(tool)
        else:
            raw, failed = yield from self._stream_model(session, model=model)
            if failed:
                return
            request = _parse_tool_request(raw)
            visible = _strip_tool_markup(raw)
            if request is None:
                if visible:
                    self.store.add_raw_message(session, role="assistant", content=visible)
                yield ChatEvent("done", {"ok": True, "session_id": session})
                return

        yield from self._run_tool(session, request, model=model, follow_up=True)

    def decide_approval(self, ticket_id: str, approved: object) -> dict[str, Any]:
        """Approve or reject a ticket.  A claimed ticket never runs twice."""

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
                return self._claimed_result(ticket)
            if ticket.status is not ApprovalStatus.APPROVED:
                raise IllegalTransitionError(
                    f"ticket {ticket.id} is {ticket.status.value} and cannot execute"
                )
            claimed = self.store.mark_executed(ticket.id)
            try:
                result = self._invoke_skill(ticket.tool_name, "call", ticket.arguments)
            except Exception as exc:  # Claim is durable; do not retry the side effect.
                result = {
                    "ok": False,
                    "error": {"code": "invoke_failed", "message": str(exc)},
                }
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
                "id": claimed.id,
                "status": claimed.status.value,
                "executed": True,
                "tool_name": claimed.tool_name,
                "result": result,
            }

    def _claimed_result(self, ticket: ApprovalTicket) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "id": ticket.id,
            "status": ticket.status.value,
            "executed": False,
            "tool_name": ticket.tool_name,
            "retry": False,
        }
        cached = self._results.get(ticket.id)
        if cached is not None:
            payload["result"] = cached
            return payload
        recovered = self._result_from_memory(ticket)
        if recovered is not None:
            payload["result"] = recovered
            return payload
        payload["detail"] = _CLAIMED_WITHOUT_RESULT
        return payload

    def _result_from_memory(self, ticket: ApprovalTicket) -> dict[str, Any] | None:
        if not ticket.session_id:
            return None
        for record in reversed(self.store.list_memory(ticket.session_id, layer="raw_message", limit=1000)):
            if record.role != "tool":
                continue
            try:
                payload = json.loads(record.content)
            except json.JSONDecodeError:
                continue
            if isinstance(payload, dict) and payload.get("ticket_id") == ticket.id:
                result = payload.get("result")
                return result if isinstance(result, dict) else None
        return None

    def _history(self, session_id: str) -> list[dict[str, str]]:
        records = self.store.list_memory(session_id, layer="raw_message", limit=self.memory_window)
        messages: list[dict[str, str]] = []
        for record in records:
            role = record.role or "user"
            if role not in {"system", "user", "assistant", "tool"}:
                role = "user"
            messages.append({"role": role, "content": record.content})
        return messages

    def _stream_model(
        self,
        session_id: str,
        *,
        model: str | None,
    ) -> Iterator[ChatEvent]:
        collected: list[str] = []
        visible_filter = VisibleDeltaFilter()
        failed = False
        for chunk in self.models.stream_chat(self._history(session_id), model=model):
            if chunk.type == DELTA and chunk.delta:
                collected.append(chunk.delta)
                visible = visible_filter.feed(chunk.delta)
                if visible:
                    yield ChatEvent("delta", {"text": visible})
                continue
            if chunk.type == ERROR:
                yield ChatEvent(
                    "done",
                    {"ok": False, "error": chunk.error or "model stream failed"},
                )
                failed = True
                break
            if chunk.type == DONE:
                continue
        leftover = visible_filter.flush()
        if leftover:
            yield ChatEvent("delta", {"text": leftover})
        return "".join(collected), failed

    def _run_tool(
        self,
        session_id: str,
        request: ToolRequest,
        *,
        model: str | None,
        follow_up: bool,
        rounds: int = 0,
    ) -> Iterator[ChatEvent]:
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
            if follow_up and rounds < MAX_TOOL_ROUNDS:
                yield from self._follow_up(session_id, model=model, rounds=rounds + 1)
                return
            yield ChatEvent("done", {"ok": bool(result.get("ok", True)), "session_id": session_id})
            return

        ticket = self._pending_or_create_ticket(session_id, request, manifest, risk)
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

    def _follow_up(
        self,
        session_id: str,
        *,
        model: str | None,
        rounds: int,
    ) -> Iterator[ChatEvent]:
        raw, failed = yield from self._stream_model(session_id, model=model)
        if failed:
            return
        request = _parse_tool_request(raw)
        visible = _strip_tool_markup(raw)
        if request is None:
            if visible:
                self.store.add_raw_message(session_id, role="assistant", content=visible)
            yield ChatEvent("done", {"ok": True, "session_id": session_id})
            return
        yield from self._run_tool(
            session_id,
            request,
            model=model,
            follow_up=True,
            rounds=rounds,
        )

    def _pending_or_create_ticket(
        self,
        session_id: str,
        request: ToolRequest,
        manifest: SkillManifest,
        risk: RiskLevel,
    ) -> ApprovalTicket:
        with self._lock:
            existing = self._find_pending_ticket(session_id, request)
            if existing is not None:
                return existing
            return self.store.create_or_get_ticket(
                _new_ticket_key(session_id, request),
                tool_name=request.name,
                arguments=request.arguments,
                risk_level=risk,
                session_id=session_id,
                description=manifest.description or f"{risk.value} skill {request.name}",
            )

    def _find_pending_ticket(self, session_id: str, request: ToolRequest) -> ApprovalTicket | None:
        wanted_args = canonical_json(request.arguments)
        for ticket in self.store.list_tickets(status=ApprovalStatus.PENDING):
            fresh = self.store.get_ticket(ticket.id)
            if fresh.status is not ApprovalStatus.PENDING:
                continue
            if fresh.session_id != session_id or fresh.tool_name != request.name:
                continue
            if canonical_json(fresh.arguments) != wanted_args:
                continue
            return fresh
        return None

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


def _new_ticket_key(session_id: str, request: ToolRequest) -> str:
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


def _strip_tool_markup(text: str) -> str:
    return _TOOL_CALL_RE.sub("", text).strip()


def _partial_suffix(text: str, token: str) -> int:
    max_hold = min(len(text), len(token) - 1)
    for size in range(max_hold, 0, -1):
        if token.startswith(text[-size:]):
            return size
    return 0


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
