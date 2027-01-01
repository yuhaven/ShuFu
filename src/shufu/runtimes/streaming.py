"""Incremental NDJSON and SSE streaming over the standard library.

This module talks to local model servers with ``http.client`` and yields each
token delta as soon as a line arrives on the socket.  It never buffers a full
generation and then slices the completed text.
"""

from __future__ import annotations

import http.client
import json
import socket
import ssl
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse


DELTA = "delta"
DONE = "done"
ERROR = "error"


@dataclass(frozen=True)
class StreamChunk:
    """One structured streaming unit: a token delta, completion, or error."""

    type: str
    delta: str = ""
    error: str | None = None
    model: str | None = None
    raw: dict[str, Any] | None = None

    @property
    def done(self) -> bool:
        return self.type == DONE


# Public alias used by the v2 streaming contract.
StreamEvent = StreamChunk


class StreamTransportError(Exception):
    """Raised when a streaming HTTP call cannot be completed.

    Callers that present errors to humans should catch this and convert it into
    a structured diagnostic instead of leaking socket tracebacks.
    """

    def __init__(self, message: str, *, cause: BaseException | None = None):
        super().__init__(message)
        self.cause = cause


def _ollama_delta_text(payload: Mapping[str, Any]) -> str:
    message = payload.get("message")
    if isinstance(message, dict):
        content = message.get("content")
        if content:
            return str(content)
    response = payload.get("response")
    if response:
        return str(response)
    return ""


def _openai_delta_text(payload: Mapping[str, Any]) -> str:
    choices = payload.get("choices")
    if isinstance(choices, list) and choices:
        first = choices[0]
        if isinstance(first, dict):
            delta = first.get("delta")
            if isinstance(delta, dict) and delta.get("content"):
                return str(delta["content"])
            message = first.get("message")
            if isinstance(message, dict) and message.get("content"):
                return str(message["content"])
            if first.get("text"):
                return str(first["text"])
    if payload.get("content"):
        return str(payload["content"])
    token = payload.get("token")
    if isinstance(token, dict) and token.get("text"):
        return str(token["text"])
    return ""


def parse_ndjson_line(line: str) -> StreamChunk | None:
    """Parse one Ollama NDJSON line into a chunk, or ``None`` to skip it."""

    text = line.strip()
    if not text:
        return None
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        return StreamChunk(type=ERROR, error="模型返回了无法解析的 NDJSON 数据")
    if not isinstance(payload, dict):
        return StreamChunk(type=ERROR, error="模型返回了非对象 NDJSON 数据")
    if payload.get("error"):
        return StreamChunk(type=ERROR, error=str(payload["error"]), raw=payload)
    delta = _ollama_delta_text(payload)
    model = str(payload["model"]) if payload.get("model") else None
    if delta:
        return StreamChunk(type=DELTA, delta=delta, model=model, raw=payload)
    if payload.get("done") is True:
        return StreamChunk(type=DONE, model=model, raw=payload)
    return None


def parse_sse_data(data: str) -> StreamChunk | None:
    """Parse one SSE ``data:`` payload into a chunk, or ``None`` to skip it."""

    text = data.strip()
    if not text:
        return None
    if text == "[DONE]":
        return StreamChunk(type=DONE)
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        return StreamChunk(type=ERROR, error="模型返回了无法解析的 SSE 数据")
    if not isinstance(payload, dict):
        return StreamChunk(type=ERROR, error="模型返回了非对象 SSE 数据")
    if payload.get("error"):
        error = payload["error"]
        if isinstance(error, dict):
            error = error.get("message") or error
        return StreamChunk(type=ERROR, error=str(error), raw=payload)
    delta = _openai_delta_text(payload)
    model = str(payload["model"]) if payload.get("model") else None
    if delta:
        return StreamChunk(type=DELTA, delta=delta, model=model, raw=payload)
    if payload.get("done") is True or payload.get("stop") is True:
        return StreamChunk(type=DONE, model=model, raw=payload)
    return None


def iter_ndjson_events(lines: Iterable[str]) -> Iterator[StreamChunk]:
    """Yield NDJSON chunks as soon as each complete line is available."""

    saw_done = False
    pending_done: StreamChunk | None = None
    for line in lines:
        chunk = parse_ndjson_line(line)
        if chunk is None:
            continue
        if chunk.type == DELTA:
            yield chunk
            raw = chunk.raw or {}
            if raw.get("done") is True:
                saw_done = True
                yield StreamChunk(type=DONE, model=chunk.model, raw=chunk.raw)
                return
            continue
        if chunk.type == ERROR:
            yield chunk
            return
        if chunk.type == DONE:
            pending_done = chunk
            saw_done = True
            break
    if pending_done is not None:
        yield pending_done
        return
    if not saw_done:
        yield StreamChunk(type=DONE)


def iter_sse_events(lines: Iterable[str]) -> Iterator[StreamChunk]:
    """Yield SSE chunks as soon as each event is complete.

    Keepalive comments (lines starting with ``:``), empty keepalives, ``[DONE]``,
    and a clean connection close are all treated as normal stream control flow.
    """

    data_lines: list[str] = []
    saw_done = False

    def flush_event() -> StreamChunk | None:
        if not data_lines:
            return None
        payload = "\n".join(data_lines)
        data_lines.clear()
        return parse_sse_data(payload)

    for raw_line in lines:
        line = raw_line.rstrip("\r\n")
        if line.startswith(":"):
            continue
        if line == "":
            chunk = flush_event()
            if chunk is None:
                continue
            if chunk.type == DELTA:
                yield chunk
                continue
            if chunk.type == ERROR:
                yield chunk
                return
            if chunk.type == DONE:
                saw_done = True
                yield chunk
                return
            continue
        if line.startswith("data:"):
            data_lines.append(line[5:].lstrip())
            continue
        # Ignore other SSE fields such as event:, id:, or retry:.
    chunk = flush_event()
    if chunk is not None:
        if chunk.type == DELTA:
            yield chunk
        elif chunk.type == ERROR:
            yield chunk
            return
        elif chunk.type == DONE:
            saw_done = True
            yield chunk
            return
    if not saw_done:
        yield StreamChunk(type=DONE)


def _normalize_base(url: str) -> str:
    return url.rstrip("/")


def openai_chat_url(base_url: str) -> str:
    """Return the chat-completions URL for an OpenAI-compatible base URL."""

    base = _normalize_base(base_url)
    if base.endswith("/v1"):
        return f"{base}/chat/completions"
    return f"{base}/v1/chat/completions"


def _connection_for(parsed, timeout: float) -> http.client.HTTPConnection:
    host = parsed.hostname or "127.0.0.1"
    if parsed.scheme == "https":
        port = parsed.port or 443
        context = ssl.create_default_context()
        return http.client.HTTPSConnection(host, port, timeout=timeout, context=context)
    port = parsed.port or 80
    return http.client.HTTPConnection(host, port, timeout=timeout)


def _request_path(parsed) -> str:
    path = parsed.path or "/"
    if parsed.query:
        return f"{path}?{parsed.query}"
    return path


def iter_response_lines(response: http.client.HTTPResponse) -> Iterator[str]:
    """Yield decoded lines from an HTTP response as the socket delivers them."""

    while True:
        raw = response.readline()
        if not raw:
            break
        yield raw.decode("utf-8", errors="replace")


def open_stream(
    method: str,
    url: str,
    *,
    body: bytes | None = None,
    headers: Mapping[str, str] | None = None,
    connect_timeout: float = 0.08,
    read_timeout: float = 120.0,
) -> tuple[http.client.HTTPConnection, http.client.HTTPResponse]:
    """Open an HTTP stream with a tight connect timeout and a longer read timeout."""

    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"}:
        raise StreamTransportError(f"不支持的模型服务地址协议：{parsed.scheme or '空'}")
    conn = _connection_for(parsed, connect_timeout)
    try:
        conn.connect()
        if conn.sock is not None:
            conn.sock.settimeout(read_timeout)
        request_headers = {"Accept": "*/*", "Connection": "close"}
        if headers:
            request_headers.update(headers)
        conn.request(method, _request_path(parsed), body=body, headers=request_headers)
        response = conn.getresponse()
    except (OSError, socket.timeout, http.client.HTTPException) as exc:
        conn.close()
        raise StreamTransportError("无法连接到模型服务", cause=exc) from exc
    return conn, response


def _json_body(payload: Mapping[str, Any]) -> bytes:
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")


def _message_dicts(messages: Sequence[Mapping[str, str] | Any]) -> list[dict[str, str]]:
    converted: list[dict[str, str]] = []
    for item in messages:
        if isinstance(item, Mapping):
            converted.append({"role": str(item.get("role", "user")), "content": str(item.get("content", ""))})
        else:
            converted.append({"role": str(getattr(item, "role", "user")), "content": str(getattr(item, "content", ""))})
    return converted


def _iter_http_chunks(
    url: str,
    payload: Mapping[str, Any],
    parser,
    *,
    headers: Mapping[str, str] | None = None,
    connect_timeout: float = 0.08,
    read_timeout: float = 120.0,
) -> Iterator[StreamChunk]:
    body = _json_body(payload)
    request_headers = {"Content-Type": "application/json"}
    if headers:
        request_headers.update(headers)
    conn: http.client.HTTPConnection | None = None
    try:
        conn, response = open_stream(
            "POST",
            url,
            body=body,
            headers=request_headers,
            connect_timeout=connect_timeout,
            read_timeout=read_timeout,
        )
        if response.status >= 400:
            # Drain a bounded error body so the connection can close cleanly.
            detail = response.read(2048).decode("utf-8", errors="replace").strip()
            message = f"模型服务返回 HTTP {response.status}"
            if detail:
                message = f"{message}：{detail[:300]}"
            yield StreamChunk(type=ERROR, error=message)
            return
        yield from parser(iter_response_lines(response))
    except StreamTransportError as exc:
        yield StreamChunk(type=ERROR, error=str(exc))
    except (OSError, socket.timeout, http.client.HTTPException):
        yield StreamChunk(type=ERROR, error="读取模型流时连接中断")
    finally:
        if conn is not None:
            conn.close()


def stream_ollama_chat(
    base_url: str,
    model: str,
    messages: Sequence[Mapping[str, str] | Any],
    *,
    connect_timeout: float = 0.08,
    read_timeout: float = 120.0,
) -> Iterator[StreamChunk]:
    """Stream Ollama ``/api/chat`` NDJSON deltas as they arrive."""

    url = f"{_normalize_base(base_url)}/api/chat"
    payload = {"model": model, "messages": _message_dicts(messages), "stream": True}
    yield from _iter_http_chunks(
        url,
        payload,
        iter_ndjson_events,
        connect_timeout=connect_timeout,
        read_timeout=read_timeout,
    )


def stream_ollama_generate(
    base_url: str,
    model: str,
    prompt: str,
    *,
    connect_timeout: float = 0.08,
    read_timeout: float = 120.0,
) -> Iterator[StreamChunk]:
    """Stream Ollama ``/api/generate`` NDJSON deltas as they arrive."""

    url = f"{_normalize_base(base_url)}/api/generate"
    payload = {"model": model, "prompt": prompt, "stream": True}
    yield from _iter_http_chunks(
        url,
        payload,
        iter_ndjson_events,
        connect_timeout=connect_timeout,
        read_timeout=read_timeout,
    )


def stream_openai_chat(
    base_url: str,
    model: str,
    messages: Sequence[Mapping[str, str] | Any],
    *,
    api_key: str | None = None,
    connect_timeout: float = 0.08,
    read_timeout: float = 120.0,
) -> Iterator[StreamChunk]:
    """Stream OpenAI-compatible ``/v1/chat/completions`` SSE deltas as they arrive."""

    headers: dict[str, str] = {"Accept": "text/event-stream"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    payload = {"model": model, "messages": _message_dicts(messages), "stream": True}
    yield from _iter_http_chunks(
        openai_chat_url(base_url),
        payload,
        iter_sse_events,
        headers=headers,
        connect_timeout=connect_timeout,
        read_timeout=read_timeout,
    )


def collect_text(chunks: Iterable[StreamChunk]) -> str:
    """Join delta chunks into a final string, stopping on the first error."""

    parts: list[str] = []
    for chunk in chunks:
        if chunk.type == ERROR:
            raise StreamTransportError(chunk.error or "模型流返回错误")
        if chunk.type == DELTA and chunk.delta:
            parts.append(chunk.delta)
        if chunk.type == DONE:
            break
    return "".join(parts)
