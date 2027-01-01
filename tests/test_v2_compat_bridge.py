from __future__ import annotations

import hashlib
import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from time import perf_counter

from shufu.compat import CompatRouter
from shufu.memory import MemoryStore
from shufu.node import ShuFuNode
from shufu.runtimes.echo import EchoRuntime
from shufu.types import InvokeRequest


def _bundle_data_hash(bundle: dict) -> str:
    """Hash portable session/message/artifact identity, ignoring export metadata."""

    artifacts = []
    for artifact in bundle.get("artifacts", []):
        artifacts.append(
            {
                "id": artifact["id"],
                "session_id": artifact["session_id"],
                "name": artifact["name"],
                "mime_type": artifact["mime_type"],
                "sha256": artifact["sha256"],
                "size": artifact["size"],
            }
        )
    payload = {
        "sessions": [
            {"id": item["id"], "title": item.get("title")}
            for item in sorted(bundle.get("sessions", []), key=lambda row: row["id"])
        ],
        "messages": [
            {
                "id": item["id"],
                "session_id": item["session_id"],
                "role": item["role"],
                "content": item["content"],
            }
            for item in sorted(bundle.get("messages", []), key=lambda row: row["id"])
        ],
        "artifacts": sorted(artifacts, key=lambda row: row["id"]),
    }
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _p50(samples: list[float]) -> float:
    ordered = sorted(samples)
    return ordered[len(ordered) // 2]


class CompatBridgeDispatchTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.memory = MemoryStore(self.temp.name)
        self.node = ShuFuNode(EchoRuntime(), self.memory)
        self.router = CompatRouter(self.node, token="compat-secret")
        self.auth = {"Authorization": "Bearer compat-secret"}

    def tearDown(self) -> None:
        self.temp.cleanup()

    def test_package_exports_compat_router(self) -> None:
        from shufu import compat

        self.assertIs(compat.CompatRouter, CompatRouter)
        self.assertTrue(callable(self.router.dispatch))
        self.assertTrue(self.router.owns_path("/shufu/v1/invoke"))
        self.assertFalse(self.router.owns_path("/health"))

    def test_capabilities_keep_legacy_primary_and_v04_negotiation(self) -> None:
        response = self.router.dispatch("GET", "/shufu/v1/capabilities", None, self.auth)
        self.assertEqual(response.status, 200)
        payload = response.json()
        self.assertEqual(payload["protocol_version"], "0.2")
        self.assertEqual(payload["latest_protocol_version"], "0.4")
        self.assertEqual(payload["protocol_versions"], ["0.1", "0.2", "0.3", "0.4"])
        self.assertEqual(payload["memory"]["bundle_schemas"], [1, 2, 3])
        self.assertTrue(payload["memory"]["incremental_sync"])
        self.assertTrue(payload["memory"]["dual_cursor_sync"])
        self.assertEqual(payload["invoke"]["streaming"], "ndjson")
        self.assertFalse(payload["agent"]["http_transport"])
        self.assertEqual(payload["node_id"], self.memory.node_id)
        self.assertEqual(payload["runtime"], "echo")

    def test_v1_invoke_matches_node_contract(self) -> None:
        response = self.router.dispatch(
            "POST",
            "/shufu/v1/invoke",
            {
                "model": "assistant",
                "session_id": "compat-invoke",
                "input": "legacy hello",
                "memory_window": 20,
            },
            self.auth,
        )
        self.assertEqual(response.status, 200)
        payload = response.json()
        self.assertEqual(payload["model"], "assistant")
        self.assertEqual(payload["session_id"], "compat-invoke")
        self.assertIn("legacy hello", payload["output"])
        self.assertTrue(payload["created_at"])
        self.assertEqual(self.memory.history("compat-invoke")[0].content, "legacy hello")

    def test_v1_memory_export_stays_schema_one(self) -> None:
        self.node.invoke(InvokeRequest("assistant", "legacy", "remember me"))
        response = self.router.dispatch(
            "GET", "/shufu/v1/memory/export?session_id=legacy", None, self.auth
        )
        bundle = response.json()
        self.assertEqual(response.status, 200)
        self.assertEqual(bundle["schema_version"], 1)
        self.assertNotIn("cursor", bundle)
        self.assertEqual(bundle["sessions"][0]["id"], "legacy")
        self.assertEqual(len(bundle["messages"]), 2)

    def test_schema_helpers_round_trip_one_two_and_three(self) -> None:
        self.memory.add_message("portable", "user", "schema portable")
        artifact = self.memory.add_artifact_bytes("portable", "note.txt", b"compat-bytes")
        for schema in (1, 2, 3):
            exported = self.router.export_bundle("portable", target_schema=schema)
            self.assertEqual(exported["schema_version"], schema)
            if schema == 1:
                self.assertNotIn("cursor", exported)
            else:
                self.assertIn("cursor", exported)
            with tempfile.TemporaryDirectory() as destination:
                imported_store = MemoryStore(destination)
                counts = CompatRouter(
                    ShuFuNode(EchoRuntime(), imported_store)
                ).import_bundle(exported)
                self.assertEqual(counts["messages"], 1)
                self.assertEqual(counts["artifacts"], 1)
                restored = imported_store.artifact(artifact["id"])
                self.assertEqual(restored["content"], b"compat-bytes")
                self.assertEqual(restored["sha256"], artifact["sha256"])
                reexported = imported_store.export_bundle("portable", target_schema=schema)
                self.assertEqual(_bundle_data_hash(exported), _bundle_data_hash(reexported))

    def test_v1_memory_import_accepts_schema_one(self) -> None:
        self.memory.add_message("src", "user", "import me")
        bundle = self.router.export_bundle("src", target_schema=1)
        with tempfile.TemporaryDirectory() as destination:
            target = MemoryStore(destination)
            router = CompatRouter(ShuFuNode(EchoRuntime(), target), token="compat-secret")
            response = router.dispatch("POST", "/shufu/v1/memory/import", bundle, self.auth)
            self.assertEqual(response.status, 200)
            self.assertEqual(response.json()["messages"], 1)
            self.assertEqual(target.history("src")[0].content, "import me")

    def test_v2_sync_pull_and_push_use_schema_two(self) -> None:
        self.node.invoke(InvokeRequest("assistant", "sync", "desktop message"))
        self.memory.add_artifact_bytes("sync", "note.txt", b"schema-two")
        pulled = self.router.dispatch(
            "GET", "/shufu/v2/sync/pull?after=0&session_id=sync", None, self.auth
        )
        self.assertEqual(pulled.status, 200)
        bundle = pulled.json()
        self.assertEqual(bundle["schema_version"], 2)
        self.assertEqual(len(bundle["messages"]), 2)
        self.assertIn("content_base64", bundle["artifacts"][0])
        self.assertNotIn("content_chunks", bundle["artifacts"][0])

        with tempfile.TemporaryDirectory() as destination:
            target = MemoryStore(destination)
            router = CompatRouter(ShuFuNode(EchoRuntime(), target), token="compat-secret")
            pushed = router.dispatch("POST", "/shufu/v2/sync/push", bundle, self.auth)
            self.assertEqual(pushed.status, 200)
            payload = pushed.json()
            self.assertEqual(payload["messages"], 2)
            self.assertIn("cursor", payload)
            self.assertEqual(target.history("sync")[0].content, "desktop message")

    def test_v3_stream_emits_contiguous_ndjson_events(self) -> None:
        response = self.router.dispatch(
            "POST",
            "/shufu/v3/invoke/stream",
            {
                "model": "assistant",
                "session_id": "edge",
                "input": "点亮设备",
                "stream_chunk_size": 3,
            },
            self.auth,
        )
        self.assertEqual(response.status, 200)
        self.assertEqual(response.headers["Content-Type"], "application/x-ndjson; charset=utf-8")
        events = [json.loads(line) for line in response.body.decode("utf-8").splitlines() if line]
        self.assertEqual(events[0]["type"], "start")
        self.assertEqual(events[0]["protocol_version"], "0.3")
        self.assertEqual(events[-1]["type"], "done")
        self.assertEqual([event["sequence"] for event in events], list(range(len(events))))
        streamed = "".join(event["delta"] for event in events if event["type"] == "delta")
        self.assertIn("点亮设备", streamed)
        self.assertEqual(events[-1]["output_chars"], len(streamed))

    def test_v3_sync_pull_and_exchange(self) -> None:
        self.memory.add_message("remote-session", "user", "from remote")
        pulled = self.router.dispatch(
            "GET", "/shufu/v3/sync/pull?after=0&artifact_mode=inline", None, self.auth
        )
        self.assertEqual(pulled.status, 200)
        self.assertEqual(pulled.json()["schema_version"], 3)

        with tempfile.TemporaryDirectory() as local_dir:
            local = MemoryStore(local_dir)
            local.add_message("local-session", "user", "from local")
            push = local.export_bundle(after=0, target_schema=3, artifact_mode="inline")
            exchanged = self.router.dispatch(
                "POST",
                "/shufu/v3/sync/exchange",
                {
                    "source_node_id": push["source_node_id"],
                    "push_after": 0,
                    "pull_after": 0,
                    "session_id": None,
                    "artifact_mode": "inline",
                    "push_bundle": push,
                },
                self.auth,
            )
            self.assertEqual(exchanged.status, 200)
            payload = exchanged.json()
            self.assertEqual(payload["protocol_version"], "0.3")
            self.assertEqual(payload["acknowledged_push_cursor"], push["cursor"])
            local.import_bundle(payload["pull_bundle"])
            self.assertEqual(self.memory.history("local-session")[0].content, "from local")
            self.assertEqual(local.history("remote-session")[0].content, "from remote")

    def test_token_is_required_when_configured(self) -> None:
        response = self.router.dispatch("GET", "/shufu/v1/capabilities", None, {})
        self.assertEqual(response.status, 401)
        self.assertEqual(response.json()["error"], "AUTH_REQUIRED")

    def test_invalid_invoke_returns_legacy_error_object(self) -> None:
        response = self.router.dispatch(
            "POST",
            "/shufu/v1/invoke",
            {"input": "  ", "session_id": "x"},
            self.auth,
        )
        self.assertEqual(response.status, 400)
        self.assertEqual(response.json()["error"], "INVALID_REQUEST")

    def test_unknown_path_is_not_found(self) -> None:
        response = self.router.dispatch("GET", "/shufu/v9/missing", None, self.auth)
        self.assertEqual(response.status, 404)
        self.assertEqual(response.json()["error"], "NOT_FOUND")


class CompatBridgeLiveHTTPTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.memory = MemoryStore(self.temp.name)
        self.node = ShuFuNode(EchoRuntime(), self.memory)
        self.router = CompatRouter(self.node, token="live-secret")
        handler = self.router.make_handler()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.server.compat_router = self.router
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        self.temp.cleanup()

    def _request(self, method: str, path: str, payload: dict | None = None) -> tuple[int, bytes, str]:
        data = None if payload is None else json.dumps(payload).encode("utf-8")
        request = urllib.request.Request(
            f"{self.url}{path}",
            data=data,
            method=method,
            headers={
                "Authorization": "Bearer live-secret",
                "Content-Type": "application/json",
            },
        )
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status, response.read(), response.headers.get("Content-Type", "")

    def test_live_legacy_endpoints_and_schema_round_trip(self) -> None:
        status, body, content_type = self._request("GET", "/shufu/v1/capabilities")
        self.assertEqual(status, 200)
        self.assertIn("application/json", content_type)
        capabilities = json.loads(body.decode("utf-8"))
        self.assertIn("0.1", capabilities["protocol_versions"])
        self.assertIn(1, capabilities["memory"]["bundle_schemas"])
        self.assertIn(3, capabilities["memory"]["bundle_schemas"])

        status, body, _ = self._request(
            "POST",
            "/shufu/v1/invoke",
            {"model": "assistant", "session_id": "live", "input": "live hello"},
        )
        self.assertEqual(status, 200)
        invoked = json.loads(body.decode("utf-8"))
        self.assertEqual(invoked["session_id"], "live")
        self.assertIn("live hello", invoked["output"])

        status, body, content_type = self._request(
            "POST",
            "/shufu/v3/invoke/stream",
            {
                "model": "assistant",
                "session_id": "live-stream",
                "input": "stream hello",
                "stream_chunk_size": 4,
            },
        )
        self.assertEqual(status, 200)
        self.assertIn("ndjson", content_type)
        events = [json.loads(line) for line in body.decode("utf-8").splitlines() if line]
        self.assertEqual(events[0]["type"], "start")
        self.assertEqual(events[-1]["type"], "done")

        artifact = self.memory.add_artifact_bytes("live", "blob.bin", b"roundtrip-bytes")
        for schema in (1, 3):
            status, body, _ = self._request(
                "GET",
                f"/shufu/v1/memory/export?session_id=live"
                if schema == 1
                else "/shufu/v3/sync/pull?after=0&session_id=live&artifact_mode=inline",
            )
            self.assertEqual(status, 200)
            exported = json.loads(body.decode("utf-8"))
            self.assertEqual(exported["schema_version"], schema)
            with tempfile.TemporaryDirectory() as destination:
                imported = MemoryStore(destination)
                CompatRouter(ShuFuNode(EchoRuntime(), imported)).import_bundle(exported)
                self.assertEqual(imported.artifact(artifact["id"])["sha256"], artifact["sha256"])
                reexported = imported.export_bundle("live", target_schema=schema)
                self.assertEqual(_bundle_data_hash(exported), _bundle_data_hash(reexported))

        request = urllib.request.Request(f"{self.url}/shufu/v1/capabilities", method="GET")
        with self.assertRaises(urllib.error.HTTPError) as caught:
            urllib.request.urlopen(request, timeout=5)
        self.assertEqual(caught.exception.code, 401)


class CompatBridgePerfTests(unittest.TestCase):
    def test_dispatch_p50_overhead_stays_within_half_millisecond(self) -> None:
        with tempfile.TemporaryDirectory() as direct_dir, tempfile.TemporaryDirectory() as dispatch_dir:
            direct_node = ShuFuNode(EchoRuntime(), MemoryStore(direct_dir))
            dispatch_node = ShuFuNode(EchoRuntime(), MemoryStore(dispatch_dir))
            router = CompatRouter(dispatch_node)
            headers: dict[str, str] = {}

            for index in range(20):
                direct_node.invoke(InvokeRequest("assistant", f"warm-d-{index}", "warmup"))
                router.dispatch(
                    "POST",
                    "/shufu/v1/invoke",
                    {
                        "model": "assistant",
                        "session_id": f"warm-c-{index}",
                        "input": "warmup",
                    },
                    headers,
                )

            direct_samples: list[float] = []
            dispatch_samples: list[float] = []
            for index in range(100):
                started = perf_counter()
                direct_node.invoke(InvokeRequest("assistant", f"direct-{index}", "echo"))
                direct_samples.append(perf_counter() - started)

                started = perf_counter()
                response = router.dispatch(
                    "POST",
                    "/shufu/v1/invoke",
                    {
                        "model": "assistant",
                        "session_id": f"compat-{index}",
                        "input": "echo",
                    },
                    headers,
                )
                dispatch_samples.append(perf_counter() - started)
                self.assertEqual(response.status, 200)

            overhead_ms = (_p50(dispatch_samples) - _p50(direct_samples)) * 1000
            self.assertLessEqual(
                overhead_ms,
                0.5,
                msg=(
                    f"CompatRouter p50 overhead {overhead_ms:.4f} ms exceeds 0.5 ms "
                    f"(direct={_p50(direct_samples)*1000:.4f} ms, "
                    f"dispatch={_p50(dispatch_samples)*1000:.4f} ms)"
                ),
            )


if __name__ == "__main__":
    unittest.main()
