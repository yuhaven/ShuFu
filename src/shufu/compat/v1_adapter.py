"""Pluggable v0.1–v0.4 HTTP and Schema 1/2/3 compatibility adapter.

This module is the only place that should speak the transitional
``/shufu/v1``–``/shufu/v3`` wire protocol.  A v2 host such as ``shufud`` can
mount :class:`CompatRouter` on any ``http.server`` and later retire the
legacy surface by deleting ``shufu.compat`` without changing core invoke or
memory logic.
"""

from __future__ import annotations

import base64
import json
import uuid
from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass, field, is_dataclass
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler
from typing import Any
from urllib.parse import parse_qs, urlparse

from shufu.types import InvokeRequest

_MAX_BODY_BYTES = 16 * 1024 * 1024
_JSON_CONTENT_TYPE = "application/json; charset=utf-8"
_NDJSON_CONTENT_TYPE = "application/x-ndjson; charset=utf-8"
_COMPAT_PREFIXES = ("/shufu/v1/", "/shufu/v2/", "/shufu/v3/")


@dataclass
class CompatResponse:
    """Transport-neutral result returned by :meth:`CompatRouter.dispatch`."""

    status: int
    headers: dict[str, str]
    body: bytes
    payload: Any = None
    stream: Iterable[bytes] | None = field(default=None, repr=False)

    def json(self) -> Any:
        """Decode a JSON body, using the already-parsed payload when present."""

        if self.payload is not None:
            return self.payload
        if not self.body:
            return None
        return json.loads(self.body.decode("utf-8"))


class CompatRouter:
    """Route legacy ShuFu HTTP calls onto a node-like invoke/memory backend.

    ``node`` must expose ``invoke(request)``, ``runtime.name``, and a
    ``memory`` object with the current ``MemoryStore`` export/import and
    artifact methods.  The adapter never opens sockets itself; hosts call
    :meth:`dispatch` or mount :meth:`make_handler`.
    """

    def __init__(self, node: Any, token: str | None = None):
        self.node = node
        self.token = token

    def owns_path(self, path: str) -> bool:
        """Return whether ``path`` belongs to the transitional v1–v3 surface."""

        parsed = urlparse(path)
        return parsed.path.startswith(_COMPAT_PREFIXES)

    def export_bundle(
        self,
        session_id: str | None = None,
        *,
        target_schema: int = 1,
        after: int = 0,
        artifact_mode: str = "auto",
        **kwargs: Any,
    ) -> dict[str, Any]:
        """Export a Schema 1, 2, or 3 bundle through the wrapped memory store."""

        if target_schema not in {1, 2, 3}:
            raise ValueError("Unsupported target memory schema")
        return self.node.memory.export_bundle(
            session_id,
            after=after,
            target_schema=target_schema,
            artifact_mode=artifact_mode,
            **kwargs,
        )

    def import_bundle(self, bundle: dict[str, Any], **kwargs: Any) -> dict[str, int]:
        """Import a Schema 1, 2, or 3 bundle through the wrapped memory store."""

        return self.node.memory.import_bundle(bundle, **kwargs)

    def dispatch(
        self,
        method: str,
        path: str,
        body: Any = None,
        headers: Mapping[str, str] | None = None,
    ) -> CompatResponse:
        """Handle one legacy request and return a complete HTTP-ready response."""

        verb = method.upper()
        parsed = urlparse(path)
        request_headers = headers or {}
        if not self._authorized(request_headers):
            return self._json_response(HTTPStatus.UNAUTHORIZED, {"error": "AUTH_REQUIRED"})
        try:
            if verb == "GET":
                return self._dispatch_get(parsed.path, parse_qs(parsed.query), request_headers)
            if verb == "POST":
                payload = self._decode_body(body)
                return self._dispatch_post(parsed.path, payload)
        except (ValueError, TypeError, KeyError, json.JSONDecodeError) as exc:
            return self._json_response(
                HTTPStatus.BAD_REQUEST,
                {"error": "INVALID_REQUEST", "detail": str(exc)},
            )
        return self._json_response(HTTPStatus.NOT_FOUND, {"error": "NOT_FOUND"})

    def make_handler(self) -> type[BaseHTTPRequestHandler]:
        """Return a ``BaseHTTPRequestHandler`` subclass bound to this router.

        The host server must assign ``server.compat_router = router``.  A
        handler created by this factory also closes over the router so a
        temporary ``ThreadingHTTPServer`` can mount it without extra wiring.
        """

        router = self

        class CompatHTTPRequestHandler(BaseHTTPRequestHandler):
            """Write ``CompatRouter.dispatch`` results onto an HTTP connection."""

            def log_message(self, format: str, *args: object) -> None:
                return

            def do_GET(self) -> None:
                self._serve()

            def do_POST(self) -> None:
                self._serve()

            def _serve(self) -> None:
                active = getattr(self.server, "compat_router", router)
                length = int(self.headers.get("Content-Length", "0") or 0)
                raw_body = self.rfile.read(length) if length else None
                response = active.dispatch(self.command, self.path, raw_body, self.headers)
                self.send_response(response.status)
                for key, value in response.headers.items():
                    self.send_header(key, value)
                self.end_headers()
                if response.stream is not None:
                    for chunk in response.stream:
                        self.wfile.write(chunk)
                        self.wfile.flush()
                    return
                if response.body:
                    self.wfile.write(response.body)

        CompatHTTPRequestHandler.__name__ = "CompatHTTPRequestHandler"
        CompatHTTPRequestHandler.__qualname__ = "CompatHTTPRequestHandler"
        return CompatHTTPRequestHandler

    def _authorized(self, headers: Mapping[str, str]) -> bool:
        if not self.token:
            return True
        return _header(headers, "Authorization") == f"Bearer {self.token}"

    def _decode_body(self, body: Any) -> dict[str, Any]:
        if body is None or body == b"" or body == "":
            return {}
        if isinstance(body, dict):
            return body
        if isinstance(body, (bytes, bytearray)):
            if len(body) > _MAX_BODY_BYTES:
                raise ValueError("request body exceeds 16 MiB")
            decoded = json.loads(bytes(body).decode("utf-8"))
        elif isinstance(body, str):
            if len(body.encode("utf-8")) > _MAX_BODY_BYTES:
                raise ValueError("request body exceeds 16 MiB")
            decoded = json.loads(body)
        else:
            raise ValueError("request body must be a JSON object")
        if not isinstance(decoded, dict):
            raise ValueError("request body must be a JSON object")
        return decoded

    def _dispatch_get(
        self,
        path: str,
        query: dict[str, list[str]],
        headers: Mapping[str, str],
    ) -> CompatResponse:
        if path == "/shufu/v1/capabilities":
            return self._json_response(HTTPStatus.OK, self._capabilities())
        if path == "/shufu/v1/memory/export":
            session_id = query.get("session_id", [None])[0]
            return self._json_response(
                HTTPStatus.OK,
                self.export_bundle(session_id, target_schema=1),
            )
        if path == "/shufu/v2/sync/pull":
            session_id = query.get("session_id", [None])[0]
            after = int(query.get("after", ["0"])[0])
            return self._json_response(
                HTTPStatus.OK,
                self.export_bundle(
                    session_id, after=after, target_schema=2, artifact_mode="inline"
                ),
            )
        if path == "/shufu/v3/sync/pull":
            session_id = query.get("session_id", [None])[0]
            after = int(query.get("after", ["0"])[0])
            artifact_mode = query.get("artifact_mode", ["auto"])[0]
            return self._json_response(
                HTTPStatus.OK,
                self.export_bundle(
                    session_id,
                    after=after,
                    target_schema=3,
                    artifact_mode=artifact_mode,
                ),
            )
        v3_artifact_prefix = "/shufu/v3/artifacts/"
        if path.startswith(v3_artifact_prefix) and path.endswith("/content"):
            identifier = path[len(v3_artifact_prefix) : -len("/content")]
            return self._raw_artifact(identifier, headers)
        prefix = "/shufu/v1/artifacts/"
        if path.startswith(prefix):
            identifier = path[len(prefix) :]
            try:
                artifact = dict(self.node.memory.artifact(identifier))
            except KeyError:
                return self._json_response(
                    HTTPStatus.NOT_FOUND, {"error": "ARTIFACT_NOT_FOUND"}
                )
            content = artifact.pop("content")
            return self._json_response(
                HTTPStatus.OK,
                {**artifact, "content_base64": base64.b64encode(content).decode("ascii")},
            )
        return self._json_response(HTTPStatus.NOT_FOUND, {"error": "NOT_FOUND"})

    def _dispatch_post(self, path: str, payload: dict[str, Any]) -> CompatResponse:
        if path == "/shufu/v3/invoke/stream":
            return self._stream_invoke(payload)
        if path == "/shufu/v1/invoke":
            result = self.node.invoke(self._invoke_request(payload))
            return self._json_response(HTTPStatus.OK, self._invoke_payload(result))
        if path == "/shufu/v1/memory/import":
            return self._json_response(HTTPStatus.OK, self.import_bundle(payload))
        if path == "/shufu/v2/sync/push":
            result = self.import_bundle(payload)
            return self._json_response(
                HTTPStatus.OK,
                {**result, "cursor": self._current_cursor()},
            )
        if path == "/shufu/v3/sync/exchange":
            return self._json_response(HTTPStatus.OK, self._sync_exchange(payload))
        if path == "/shufu/v1/artifacts":
            content = base64.b64decode(payload["content_base64"], validate=True)
            record = self.node.memory.add_artifact_bytes(
                str(payload.get("session_id", "default")),
                str(payload["name"]),
                content,
                str(payload.get("mime_type", "application/octet-stream")),
            )
            return self._json_response(HTTPStatus.CREATED, record)
        return self._json_response(HTTPStatus.NOT_FOUND, {"error": "NOT_FOUND"})

    def _capabilities(self) -> dict[str, Any]:
        runtime = getattr(self.node, "runtime", None)
        runtime_name = getattr(runtime, "name", "runtime")
        return {
            # The v1 capabilities route keeps its historical primary
            # value; new clients negotiate through protocol_versions.
            "protocol_version": "0.2",
            "latest_protocol_version": "0.4",
            "protocol_versions": ["0.1", "0.2", "0.3", "0.4"],
            "node_id": self.node.memory.node_id,
            "runtime": runtime_name,
            "memory": {
                "sessions": True,
                "artifacts": True,
                "bundle_schemas": [1, 2, 3],
                "incremental_sync": True,
                "dual_cursor_sync": True,
                "artifact_transfer": ["inline", "chunks", "external"],
            },
            "discovery": {"method": "udp-broadcast", "port": 7879},
            "invoke": {"streaming": "ndjson"},
            "agent": {
                "tool_registry": True,
                "agent_lite": True,
                "bounded_loop": True,
                "side_effect_approval": "per_call",
                "artifact_context": "explicit_selection",
                "summary_memory": "separate_store",
                "http_transport": False,
                "autonomous_loop": False,
            },
        }

    def _invoke_request(self, payload: dict[str, Any]) -> InvokeRequest:
        request = InvokeRequest(
            model=str(payload.get("model", "assistant")),
            session_id=str(payload.get("session_id", "default")),
            input=str(payload.get("input", "")),
            memory_window=int(payload.get("memory_window", 20)),
        )
        if not request.input.strip() or not request.session_id.strip():
            raise ValueError("input and session_id must not be empty")
        return request

    def _invoke_payload(self, result: Any) -> dict[str, Any]:
        if isinstance(result, dict):
            return result
        if is_dataclass(result) and not isinstance(result, type):
            return asdict(result)
        return {
            "model": result.model,
            "session_id": result.session_id,
            "output": result.output,
            "created_at": result.created_at,
        }

    def _stream_invoke(self, payload: dict[str, Any]) -> CompatResponse:
        request = InvokeRequest(
            model=str(payload.get("model", "assistant")),
            session_id=str(payload.get("session_id", "default")),
            input=str(payload.get("input", "")),
            memory_window=int(payload.get("memory_window", 20)),
        )
        if not request.input.strip() or not request.session_id.strip():
            raise ValueError("input and session_id must not be empty")
        chunk_size = int(payload.get("stream_chunk_size", 64))
        if chunk_size < 1 or chunk_size > 4096:
            raise ValueError("stream_chunk_size must be between 1 and 4096")
        request_id = str(uuid.uuid4())
        events: list[dict[str, Any]] = [
            {
                "type": "start",
                "request_id": request_id,
                "sequence": 0,
                "protocol_version": "0.3",
                "model": request.model,
                "session_id": request.session_id,
            }
        ]
        try:
            result = self._invoke_payload(self.node.invoke(request))
            output = str(result["output"])
            created_at = str(result["created_at"])
            sequence = 1
            for offset in range(0, len(output), chunk_size):
                events.append(
                    {
                        "type": "delta",
                        "request_id": request_id,
                        "sequence": sequence,
                        "delta": output[offset : offset + chunk_size],
                    }
                )
                sequence += 1
            events.append(
                {
                    "type": "done",
                    "request_id": request_id,
                    "sequence": sequence,
                    "created_at": created_at,
                    "output_chars": len(output),
                }
            )
        except Exception as exc:  # A stream already has HTTP 200; failure is an event.
            events.append(
                {
                    "type": "error",
                    "request_id": request_id,
                    "sequence": 1,
                    "error": "INVOKE_FAILED",
                    "detail": str(exc),
                }
            )
        lines = [json.dumps(event, ensure_ascii=False).encode("utf-8") + b"\n" for event in events]
        body = b"".join(lines)
        return CompatResponse(
            status=int(HTTPStatus.OK),
            headers={
                "Content-Type": _NDJSON_CONTENT_TYPE,
                "Cache-Control": "no-store",
                "X-Accel-Buffering": "no",
                "Content-Length": str(len(body)),
            },
            body=body,
            payload=events,
            stream=lines,
        )

    def _sync_exchange(self, payload: dict[str, Any]) -> dict[str, Any]:
        source_node_id = str(payload["source_node_id"])
        push_after = int(payload.get("push_after", 0))
        pull_after = int(payload.get("pull_after", 0))
        session_id = payload.get("session_id")
        artifact_mode = str(payload.get("artifact_mode", "auto"))
        push_bundle = payload["push_bundle"]
        if push_bundle.get("schema_version") != 3:
            raise ValueError("v0.3 exchange requires a Schema 3 push bundle")
        if str(push_bundle.get("source_node_id")) != source_node_id:
            raise ValueError("source_node_id does not match push bundle")
        if int(push_bundle.get("after", 0)) != push_after:
            raise ValueError("push_after does not match push bundle")
        pulled = self.node.memory.export_bundle(
            str(session_id) if session_id else None,
            after=pull_after,
            target_schema=3,
            artifact_mode=artifact_mode,
            exclude_source_node_id=source_node_id,
        )
        imported = self.import_bundle(push_bundle)
        return {
            "protocol_version": "0.3",
            "remote_node_id": self.node.memory.node_id,
            "acknowledged_push_cursor": int(push_bundle.get("cursor", push_after)),
            "imported": imported,
            "pull_bundle": pulled,
        }

    def _current_cursor(self) -> int:
        memory = self.node.memory
        if hasattr(memory, "current_cursor"):
            return int(memory.current_cursor())
        return int(memory._current_cursor())

    def _raw_artifact(self, artifact_id: str, headers: Mapping[str, str]) -> CompatResponse:
        try:
            artifact = self.node.memory.artifact(artifact_id)
        except KeyError:
            return self._json_response(HTTPStatus.NOT_FOUND, {"error": "ARTIFACT_NOT_FOUND"})
        content = artifact["content"]
        start, end = 0, len(content) - 1
        status = HTTPStatus.OK
        extra_headers: dict[str, str] = {}
        requested_range = _header(headers, "Range")
        if requested_range:
            if not requested_range.startswith("bytes=") or "," in requested_range:
                return self._json_response(HTTPStatus.BAD_REQUEST, {"error": "INVALID_RANGE"})
            bounds = requested_range[6:].split("-", 1)
            try:
                start = int(bounds[0])
                end = int(bounds[1]) if bounds[1] else end
            except ValueError:
                return self._json_response(HTTPStatus.BAD_REQUEST, {"error": "INVALID_RANGE"})
            if start < 0 or end < start or start >= len(content):
                return CompatResponse(
                    status=int(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE),
                    headers={
                        "Content-Range": f"bytes */{len(content)}",
                        "Content-Length": "0",
                    },
                    body=b"",
                )
            end = min(end, len(content) - 1)
            status = HTTPStatus.PARTIAL_CONTENT
            extra_headers["Content-Range"] = f"bytes {start}-{end}/{len(content)}"
        body = content[start : end + 1]
        response_headers = {
            "Content-Type": artifact["mime_type"],
            "Content-Length": str(len(body)),
            "ETag": f'"sha256:{artifact["sha256"]}"',
            "Accept-Ranges": "bytes",
            **extra_headers,
        }
        return CompatResponse(status=int(status), headers=response_headers, body=body)

    def _json_response(self, status: int, payload: object) -> CompatResponse:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        return CompatResponse(
            status=int(status),
            headers={
                "Content-Type": _JSON_CONTENT_TYPE,
                "Content-Length": str(len(body)),
            },
            body=body,
            payload=payload,
        )


def _header(headers: Mapping[str, str], name: str) -> str | None:
    """Read one header from a dict or ``http.client.HTTPMessage``."""

    if hasattr(headers, "get"):
        direct = headers.get(name)
        if direct:
            return str(direct)
        lowered = headers.get(name.lower())
        if lowered:
            return str(lowered)
    target = name.lower()
    items = headers.items() if hasattr(headers, "items") else []
    for key, value in items:
        if str(key).lower() == target:
            return str(value)
    return None
