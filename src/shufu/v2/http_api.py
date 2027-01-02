"""HTTP/SSE transport for the v2 Friday daemon.

The handler serves ``/v2/*`` and mounts :class:`~shufu.compat.CompatRouter` so
legacy ``/shufu/v1``–``/shufu/v3`` clients keep working on the same process.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from shufu.compat import CompatRouter
from shufu.memory import MemoryStore
from shufu.node import ShuFuNode
from shufu.runtimes.echo import EchoRuntime
from shufu.v2.friday_core import ChatEvent, FridayCore
from shufu.v2.types import IllegalTransitionError, InvalidApprovalError, StoreError

_MAX_BODY_BYTES = 16 * 1024 * 1024
_JSON_CONTENT_TYPE = "application/json; charset=utf-8"
_SSE_CONTENT_TYPE = "text/event-stream; charset=utf-8"


def encode_sse(event: ChatEvent | str, data: dict[str, Any] | None = None) -> bytes:
    """Encode one SSE frame with ``event`` and JSON ``data`` lines."""

    if isinstance(event, ChatEvent):
        name = event.type
        payload = event.data
    else:
        name = str(event)
        payload = data or {}
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return f"event: {name}\ndata: {body}\n\n".encode("utf-8")


def build_compat_router(home: str | Path, token: str | None = None) -> CompatRouter:
    """Create a CompatRouter backed by the existing v0.4 MemoryStore layout."""

    memory = MemoryStore(Path(home))
    node = ShuFuNode(EchoRuntime(), memory)
    return CompatRouter(node, token=token)


class FridayHTTPServer(ThreadingHTTPServer):
    """Thread-per-request server sharing one FridayCore and CompatRouter."""

    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        address: tuple[str, int],
        core: FridayCore,
        compat: CompatRouter,
        *,
        token: str | None = None,
        on_activity: Callable[[], None] | None = None,
        begin_request: Callable[[], None] | None = None,
        end_request: Callable[[], None] | None = None,
    ) -> None:
        super().__init__(address, FridayRequestHandler)
        self.core = core
        self.compat = compat
        self.compat_router = compat
        self.token = token
        self.on_activity = on_activity
        self.begin_request = begin_request
        self.end_request = end_request


class FridayRequestHandler(BaseHTTPRequestHandler):
    """Route v2 JSON/SSE calls and forward legacy paths to CompatRouter."""

    server: FridayHTTPServer

    def log_message(self, format: str, *args: object) -> None:
        return

    def do_GET(self) -> None:
        self._dispatch()

    def do_POST(self) -> None:
        self._dispatch()

    def _dispatch(self) -> None:
        begin = self.server.begin_request
        end = self.server.end_request
        if begin is not None:
            begin()
        try:
            self._serve()
        finally:
            if end is not None:
                end()

    def _serve(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        if path == "/v2/health" and self.command == "GET":
            self._json(HTTPStatus.OK, self.server.core.health())
            return
        if not self._authorized():
            self._json(HTTPStatus.UNAUTHORIZED, {"error": "AUTH_REQUIRED"})
            return
        if self.server.on_activity is not None:
            self.server.on_activity()
        try:
            if path == "/v2/nodes" and self.command == "GET":
                self._json(HTTPStatus.OK, self.server.core.list_nodes())
                return
            if path == "/v2/pairing" and self.command == "GET":
                self._json(HTTPStatus.OK, self.server.core.pairing_code())
                return
            if path.startswith("/v2/nodes/") and path.endswith("/commands") and self.command == "POST":
                node_id = path[len("/v2/nodes/") : -len("/commands")].strip("/")
                self._push_node_command(node_id, self._body())
                return
            if path == "/v2/chat" and self.command == "POST":
                self._stream_chat(self._body())
                return
            if path.startswith("/v2/approvals/") and self.command == "POST":
                ticket_id = path[len("/v2/approvals/") :].strip("/")
                self._decide_approval(ticket_id, self._body())
                return
            if self.server.compat.owns_path(self.path):
                self._serve_compat()
                return
        except (ValueError, TypeError, KeyError, json.JSONDecodeError) as exc:
            self._json(HTTPStatus.BAD_REQUEST, {"error": "INVALID_REQUEST", "detail": str(exc)})
            return
        except InvalidApprovalError as exc:
            self._json(HTTPStatus.BAD_REQUEST, {"error": "INVALID_APPROVAL", "detail": str(exc)})
            return
        except IllegalTransitionError as exc:
            self._json(HTTPStatus.CONFLICT, {"error": "ILLEGAL_TRANSITION", "detail": str(exc)})
            return
        except StoreError as exc:
            self._json(HTTPStatus.BAD_REQUEST, {"error": "STORE_ERROR", "detail": str(exc)})
            return
        self._json(HTTPStatus.NOT_FOUND, {"error": "NOT_FOUND"})

    def _authorized(self) -> bool:
        if not self.server.token:
            return True
        return self.headers.get("Authorization") == f"Bearer {self.server.token}"

    def _body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0") or 0)
        if length > _MAX_BODY_BYTES:
            raise ValueError("request body exceeds 16 MiB")
        if length <= 0:
            return {}
        payload = json.loads(self.rfile.read(length).decode("utf-8"))
        if not isinstance(payload, dict):
            raise ValueError("request body must be a JSON object")
        return payload

    def _json(self, status: int, payload: object) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(int(status))
        self.send_header("Content-Type", _JSON_CONTENT_TYPE)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _stream_chat(self, payload: dict[str, Any]) -> None:
        session_id = str(payload.get("session_id") or "default")
        user_text = str(payload.get("input") or payload.get("message") or "")
        if not user_text and isinstance(payload.get("messages"), list) and payload["messages"]:
            last = payload["messages"][-1]
            if isinstance(last, dict):
                user_text = str(last.get("content") or "")
        tool = payload.get("tool")
        if tool is not None and not isinstance(tool, dict):
            raise ValueError("tool must be an object")
        model = payload.get("model")
        events = self.server.core.chat(
            session_id=session_id,
            user_text=user_text,
            model=str(model) if model else None,
            tool=tool,
        )
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", _SSE_CONTENT_TYPE)
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("Connection", "close")
        self.end_headers()
        for event in events:
            self.wfile.write(encode_sse(event))
            self.wfile.flush()

    def _decide_approval(self, ticket_id: str, payload: dict[str, Any]) -> None:
        if not ticket_id:
            raise ValueError("approval id must not be empty")
        if "approved" not in payload:
            raise ValueError("approved must be present")
        result = self.server.core.decide_approval(ticket_id, payload.get("approved"))
        self._json(HTTPStatus.OK, result)

    def _push_node_command(self, node_id: str, payload: dict[str, Any]) -> None:
        if not node_id:
            raise ValueError("node id must not be empty")
        op = str(payload.get("op") or payload.get("command") or "").strip()
        arguments = payload.get("args", payload.get("arguments", {}))
        if arguments is None:
            arguments = {}
        if not isinstance(arguments, dict):
            raise ValueError("command arguments must be an object")
        result = self.server.core.push_node_command(node_id, op, arguments)
        self._json(HTTPStatus.OK, result)

    def _serve_compat(self) -> None:
        length = int(self.headers.get("Content-Length", "0") or 0)
        raw_body = self.rfile.read(length) if length else None
        response = self.server.compat.dispatch(self.command, self.path, raw_body, self.headers)
        status = response.status
        headers = dict(response.headers)
        body = response.body
        parsed = urlparse(self.path)
        if (
            self.command == "GET"
            and parsed.path == "/shufu/v1/capabilities"
            and status == 200
        ):
            payload = response.json()
            if isinstance(payload, dict):
                agent = payload.get("agent")
                if isinstance(agent, dict):
                    agent = dict(agent)
                    agent["http_transport"] = True
                    payload = dict(payload)
                    payload["agent"] = agent
                body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                headers["Content-Type"] = _JSON_CONTENT_TYPE
                headers["Content-Length"] = str(len(body))
        self.send_response(status)
        for key, value in headers.items():
            self.send_header(key, value)
        self.end_headers()
        if response.stream is not None and body is response.body:
            for chunk in response.stream:
                self.wfile.write(chunk)
                self.wfile.flush()
            return
        if body:
            self.wfile.write(body)


def make_server(
    host: str,
    port: int,
    core: FridayCore,
    compat: CompatRouter,
    **kwargs: Any,
) -> FridayHTTPServer:
    return FridayHTTPServer((host, port), core, compat, **kwargs)
