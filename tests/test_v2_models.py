from __future__ import annotations

import json
import socket
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from shufu.runtimes.streaming import (
    DELTA,
    DONE,
    ERROR,
    StreamChunk,
    StreamEvent,
    iter_ndjson_events,
    iter_sse_events,
    stream_ollama_chat,
    stream_openai_chat,
)
from shufu.v2.models import (
    ModelRouter,
    ModelRouterConfig,
    ModelRouterError,
    select_default_model,
    vram_friendly_score,
)


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _closed_port() -> int:
    port = _free_port()
    # Binding then releasing leaves a port that immediately refuses connections.
    return port


class _MockHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"

    def log_message(self, format: str, *args: object) -> None:
        return

    def _read_json(self) -> dict:
        length = int(self.headers.get("Content-Length", "0") or 0)
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        if not raw:
            return {}
        payload = json.loads(raw.decode("utf-8"))
        return payload if isinstance(payload, dict) else {}

    def _send_json(self, payload: object, status: int = 200) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class OllamaMockHandler(_MockHandler):
    tokens = ("你", "好", "，", "鼠", "符", "流", "式", "输", "出", "。")
    interval = 0.03
    models = [
        {
            "name": "llama3.1:70b",
            "details": {"parameter_size": "70B", "quantization_level": "Q4_K_M"},
        },
        {
            "name": "qwen2.5:7b-instruct-q4_K_M",
            "details": {"parameter_size": "7.6B", "quantization_level": "Q4_K_M"},
        },
    ]

    def do_GET(self) -> None:  # noqa: N802
        if self.path.startswith("/api/tags"):
            self._send_json({"models": self.models})
            return
        self._send_json({"error": "not found"}, status=404)

    def do_POST(self) -> None:  # noqa: N802
        self._read_json()
        if self.path.startswith("/api/chat") or self.path.startswith("/api/generate"):
            self.send_response(200)
            self.send_header("Content-Type", "application/x-ndjson")
            self.end_headers()
            for token in self.tokens:
                if self.path.startswith("/api/chat"):
                    payload = {
                        "model": "qwen2.5:7b-instruct-q4_K_M",
                        "message": {"role": "assistant", "content": token},
                        "done": False,
                    }
                else:
                    payload = {
                        "model": "qwen2.5:7b-instruct-q4_K_M",
                        "response": token,
                        "done": False,
                    }
                self.wfile.write((json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))
                self.wfile.flush()
                time.sleep(self.interval)
            done = {"model": "qwen2.5:7b-instruct-q4_K_M", "done": True}
            self.wfile.write((json.dumps(done) + "\n").encode("utf-8"))
            self.wfile.flush()
            return
        self._send_json({"error": "not found"}, status=404)


class OpenAIMockHandler(_MockHandler):
    tokens = ("备", "用", "后", "端", "正", "在", "流", "式", "返", "回")
    interval = 0.03
    model_id = "local-gguf"

    def do_GET(self) -> None:  # noqa: N802
        if self.path.startswith("/health"):
            self._send_json({"status": "ok"})
            return
        if self.path.startswith("/v1/models"):
            self._send_json({"data": [{"id": self.model_id}]})
            return
        self._send_json({"error": "not found"}, status=404)

    def do_POST(self) -> None:  # noqa: N802
        self._read_json()
        if not self.path.startswith("/v1/chat/completions"):
            self._send_json({"error": "not found"}, status=404)
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        self.wfile.write(b": keepalive\n\n")
        self.wfile.flush()
        for token in self.tokens:
            payload = {
                "id": "chatcmpl-mock",
                "model": self.model_id,
                "choices": [{"index": 0, "delta": {"content": token}}],
            }
            self.wfile.write(f"data: {json.dumps(payload, ensure_ascii=False)}\n\n".encode("utf-8"))
            self.wfile.flush()
            time.sleep(self.interval)
        self.wfile.write(b"data: [DONE]\n\n")
        self.wfile.flush()


class MockServer:
    def __init__(self, handler: type[BaseHTTPRequestHandler]):
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        host, port = self.server.server_address[:2]
        self.url = f"http://{host}:{port}"

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)


class StreamingParserTests(unittest.TestCase):
    def test_stream_chunk_and_event_alias(self) -> None:
        chunk = StreamChunk(type=DELTA, delta="你")
        self.assertIs(StreamEvent, StreamChunk)
        self.assertEqual(chunk.type, "delta")
        self.assertFalse(chunk.done)
        self.assertTrue(StreamChunk(type=DONE).done)

    def test_ndjson_parser_yields_each_token_before_later_lines_are_consumed(self) -> None:
        consumed: list[int] = []
        lines = [
            json.dumps({"message": {"content": "A"}, "done": False}),
            json.dumps({"message": {"content": "B"}, "done": False}),
            json.dumps({"done": True}),
        ]

        def generator():
            for index, line in enumerate(lines):
                consumed.append(index)
                yield line

        events = []
        for event in iter_ndjson_events(generator()):
            events.append((list(consumed), event))
            if event.type == DELTA and event.delta == "A":
                self.assertEqual(consumed, [0])
        deltas = [event.delta for _seen, event in events if event.type == DELTA]
        self.assertEqual(deltas, ["A", "B"])
        self.assertEqual(events[-1][1].type, DONE)

    def test_ollama_generate_ndjson_uses_response_field(self) -> None:
        lines = [
            json.dumps({"response": "Hello", "done": False}),
            json.dumps({"response": "!", "done": False}),
            json.dumps({"done": True, "response": ""}),
        ]
        events = list(iter_ndjson_events(lines))
        self.assertEqual([event.delta for event in events if event.type == DELTA], ["Hello", "!"])
        self.assertEqual(events[-1].type, DONE)

    def test_sse_parser_handles_keepalive_done_and_incremental_deltas(self) -> None:
        consumed: list[int] = []
        lines = [
            ": ping\n",
            "\n",
            'data: {"choices":[{"delta":{"content":"Hel"}}]}\n',
            "\n",
            'data: {"choices":[{"delta":{"content":"lo"}}]}\n',
            "\n",
            "data: [DONE]\n",
            "\n",
        ]

        def generator():
            for index, line in enumerate(lines):
                consumed.append(index)
                yield line

        first_delta_seen_at = None
        deltas: list[str] = []
        done = False
        for event in iter_sse_events(generator()):
            if event.type == DELTA:
                deltas.append(event.delta)
                if first_delta_seen_at is None:
                    first_delta_seen_at = list(consumed)
            if event.type == DONE:
                done = True
        self.assertEqual(deltas, ["Hel", "lo"])
        self.assertTrue(done)
        self.assertIsNotNone(first_delta_seen_at)
        self.assertLess(len(first_delta_seen_at or []), len(lines))

    def test_sse_clean_connection_close_emits_done(self) -> None:
        lines = [
            'data: {"choices":[{"delta":{"content":"尾"}}]}\n',
            "\n",
        ]
        events = list(iter_sse_events(lines))
        self.assertEqual(events[0].delta, "尾")
        self.assertEqual(events[-1].type, DONE)


class ModelRouterUnitTests(unittest.TestCase):
    def test_selects_8gb_friendly_quantized_model(self) -> None:
        models = [
            {"name": "llama3.1:70b", "details": {"parameter_size": "70B", "quantization_level": "Q4_K_M"}},
            {"name": "mixtral:8x7b-fp16", "details": {"parameter_size": "46.7B", "quantization_level": "F16"}},
            {"name": "qwen2.5:7b-q4_K_M", "details": {"parameter_size": "7.6B", "quantization_level": "Q4_K_M"}},
        ]
        self.assertGreater(
            vram_friendly_score("qwen2.5:7b-q4_K_M", models[2]["details"]),
            vram_friendly_score("llama3.1:70b", models[0]["details"]),
        )
        self.assertEqual(select_default_model(models), "qwen2.5:7b-q4_K_M")

    def test_priority_is_ollama_then_llama_server_then_openai(self) -> None:
        ollama = MockServer(OllamaMockHandler)
        llama = MockServer(OpenAIMockHandler)
        openai = MockServer(OpenAIMockHandler)
        try:
            both_local = ModelRouter(
                ModelRouterConfig(
                    ollama_url=ollama.url,
                    llama_server_url=llama.url,
                    openai_base_url=openai.url,
                    connect_timeout=0.05,
                )
            )
            first = both_local.detect()
            self.assertTrue(first.ok)
            self.assertEqual(first.backend, "ollama")
            self.assertEqual(first.model, "qwen2.5:7b-instruct-q4_K_M")

            ollama.stop()
            second = both_local.detect()
            self.assertTrue(second.ok)
            self.assertEqual(second.backend, "llama-server")

            llama.stop()
            third = both_local.detect()
            self.assertTrue(third.ok)
            self.assertEqual(third.backend, "openai-compat")
        finally:
            for server in (ollama, llama, openai):
                try:
                    server.stop()
                except Exception:
                    pass

    def test_openai_fallback_is_ignored_until_configured(self) -> None:
        openai = MockServer(OpenAIMockHandler)
        try:
            router = ModelRouter(
                ModelRouterConfig(
                    ollama_url=f"http://127.0.0.1:{_closed_port()}",
                    llama_server_url=f"http://127.0.0.1:{_closed_port()}",
                    openai_base_url=None,
                    connect_timeout=0.05,
                )
            )
            result = router.detect()
            self.assertFalse(result.ok)
            self.assertIsNone(result.backend)
        finally:
            openai.stop()

    def test_gguf_is_selected_when_servers_are_down(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            gguf = Path(temp) / "qwen2.5-7b-q4_k_m.gguf"
            gguf.write_bytes(b"gguf")
            router = ModelRouter(
                ModelRouterConfig(
                    ollama_url=f"http://127.0.0.1:{_closed_port()}",
                    llama_server_url=f"http://127.0.0.1:{_closed_port()}",
                    gguf_path=str(gguf),
                    connect_timeout=0.05,
                )
            )
            result = router.detect()
            self.assertTrue(result.ok)
            self.assertEqual(result.backend, "gguf")
            self.assertEqual(Path(result.gguf_path or ""), gguf.resolve())

    def test_all_backends_offline_returns_chinese_diagnostic_without_traceback(self) -> None:
        router = ModelRouter(
            ModelRouterConfig(
                ollama_url=f"http://127.0.0.1:{_closed_port()}",
                llama_server_url=f"http://127.0.0.1:{_closed_port()}",
                openai_base_url=None,
                connect_timeout=0.05,
            )
        )
        result = router.detect()
        self.assertFalse(result.ok)
        self.assertIsNotNone(result.diagnostic)
        text = result.diagnostic.render() if result.diagnostic else ""
        self.assertIn("未检测到可用的本地模型后端", text)
        self.assertIn("下一步", text)
        self.assertIn("Ollama", text)
        self.assertIn("llama-server", text)
        self.assertIn("SHUFU_OPENAI_BASE_URL", text)
        for marker in ("Traceback", "ConnectionRefusedError", "URLError", "Connection refused"):
            self.assertNotIn(marker, text)
        with self.assertRaises(ModelRouterError) as raised:
            router.require()
        self.assertNotIn("Traceback", str(raised.exception))
        streamed = list(router.stream_chat([{"role": "user", "content": "你好"}]))
        self.assertEqual(streamed[0].type, ERROR)
        self.assertIn("未检测到可用的本地模型后端", streamed[0].error or "")
        self.assertNotIn("Traceback", streamed[0].error or "")

    def test_refused_ports_fail_over_quickly(self) -> None:
        router = ModelRouter(
            ModelRouterConfig(
                ollama_url=f"http://127.0.0.1:{_closed_port()}",
                llama_server_url=f"http://127.0.0.1:{_closed_port()}",
                connect_timeout=0.05,
            )
        )
        started = time.perf_counter()
        result = router.detect()
        elapsed = time.perf_counter() - started
        self.assertFalse(result.ok)
        self.assertLess(elapsed, 0.300)


class LiveStreamingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.ollama = MockServer(OllamaMockHandler)
        self.secondary = MockServer(OpenAIMockHandler)

    def tearDown(self) -> None:
        for server in (self.ollama, self.secondary):
            try:
                server.stop()
            except Exception:
                pass

    def _router(self) -> ModelRouter:
        return ModelRouter(
            ModelRouterConfig(
                ollama_url=self.ollama.url,
                llama_server_url=self.secondary.url,
                connect_timeout=0.05,
                read_timeout=5.0,
            )
        )

    def test_both_online_picks_ollama(self) -> None:
        result = self._router().detect()
        self.assertTrue(result.ok)
        self.assertEqual(result.backend, "ollama")

    def test_stop_ollama_falls_back_and_first_token_arrives_before_completion(self) -> None:
        self.ollama.stop()
        router = self._router()
        detected = router.detect()
        self.assertEqual(detected.backend, "llama-server")

        started = time.perf_counter()
        first_token_at: float | None = None
        deltas: list[str] = []
        for event in router.stream_chat([{"role": "user", "content": "开始"}]):
            if event.type == ERROR:
                self.fail(event.error or "stream error")
            if event.type == DELTA and event.delta:
                deltas.append(event.delta)
                if first_token_at is None:
                    first_token_at = time.perf_counter()
        finished = time.perf_counter()
        self.assertIsNotNone(first_token_at)
        self.assertEqual("".join(deltas), "".join(OpenAIMockHandler.tokens))
        total = finished - started
        first = (first_token_at or finished) - started
        self.assertGreater(total, 0.2)
        self.assertLess(first, 0.4 * total)

    def test_live_ollama_ndjson_http_stream_is_incremental(self) -> None:
        started = time.perf_counter()
        first_token_at: float | None = None
        deltas: list[str] = []
        for event in stream_ollama_chat(
            self.ollama.url,
            "qwen2.5:7b-instruct-q4_K_M",
            [{"role": "user", "content": "你好"}],
            connect_timeout=0.05,
            read_timeout=5.0,
        ):
            if event.type == DELTA and event.delta:
                deltas.append(event.delta)
                if first_token_at is None:
                    first_token_at = time.perf_counter()
        finished = time.perf_counter()
        self.assertEqual("".join(deltas), "".join(OllamaMockHandler.tokens))
        self.assertIsNotNone(first_token_at)
        total = finished - started
        first = (first_token_at or finished) - started
        self.assertLess(first, 0.4 * total)

    def test_live_openai_sse_http_stream_is_incremental(self) -> None:
        started = time.perf_counter()
        first_token_at: float | None = None
        deltas: list[str] = []
        for event in stream_openai_chat(
            self.secondary.url,
            "local-gguf",
            [{"role": "user", "content": "你好"}],
            connect_timeout=0.05,
            read_timeout=5.0,
        ):
            if event.type == DELTA and event.delta:
                deltas.append(event.delta)
                if first_token_at is None:
                    first_token_at = time.perf_counter()
        finished = time.perf_counter()
        self.assertEqual("".join(deltas), "".join(OpenAIMockHandler.tokens))
        self.assertIsNotNone(first_token_at)
        total = finished - started
        first = (first_token_at or finished) - started
        self.assertLess(first, 0.4 * total)

    def test_all_live_backends_offline_chinese_diagnostic(self) -> None:
        self.ollama.stop()
        self.secondary.stop()
        router = ModelRouter(
            ModelRouterConfig(
                ollama_url=self.ollama.url,
                llama_server_url=self.secondary.url,
                connect_timeout=0.05,
            )
        )
        result = router.detect()
        self.assertFalse(result.ok)
        text = result.diagnostic.render() if result.diagnostic else ""
        self.assertTrue(text)
        self.assertIn("未检测到可用的本地模型后端", text)
        self.assertNotIn("Traceback", text)
        self.assertNotIn("ConnectionRefusedError", text)


class PerfProbeTests(unittest.TestCase):
    def test_offline_detection_and_thousand_token_parse_cpu_time(self) -> None:
        router = ModelRouter(
            ModelRouterConfig(
                ollama_url=f"http://127.0.0.1:{_closed_port()}",
                llama_server_url=f"http://127.0.0.1:{_closed_port()}",
                connect_timeout=0.05,
            )
        )
        detect_started = time.perf_counter()
        result = router.detect()
        detect_elapsed = time.perf_counter() - detect_started
        self.assertFalse(result.ok)
        self.assertLessEqual(
            detect_elapsed,
            0.300,
            f"offline detection took {detect_elapsed * 1000:.2f} ms",
        )

        ndjson_lines = [
            json.dumps({"message": {"content": "字"}, "done": False}, ensure_ascii=False)
            for _ in range(1000)
        ]
        ndjson_lines.append(json.dumps({"done": True}))
        sse_lines: list[str] = []
        for _ in range(1000):
            sse_lines.append('data: {"choices":[{"delta":{"content":"字"}}]}')
            sse_lines.append("")
        sse_lines.append("data: [DONE]")
        sse_lines.append("")

        parse_started = time.perf_counter()
        ndjson_events = list(iter_ndjson_events(ndjson_lines))
        sse_events = list(iter_sse_events(sse_lines))
        parse_elapsed = time.perf_counter() - parse_started
        self.assertEqual(sum(1 for event in ndjson_events if event.type == DELTA), 1000)
        self.assertEqual(sum(1 for event in sse_events if event.type == DELTA), 1000)
        self.assertLessEqual(
            parse_elapsed,
            0.050,
            f"1000-token NDJSON+SSE parse took {parse_elapsed * 1000:.2f} ms",
        )
        # Surface measured numbers in verbose unittest output.
        print(
            f"\nPERF offline_detection_ms={detect_elapsed * 1000:.2f} "
            f"parse_1000_ndjson_sse_ms={parse_elapsed * 1000:.2f}"
        )


if __name__ == "__main__":
    unittest.main()
