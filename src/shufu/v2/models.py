"""Offline-first model backend detection for ShuFu v2.

``ModelRouter`` probes local runtimes in a fixed priority order and never lets
raw connection failures escape as Python tracebacks.  Detection is intentionally
cheap: unreachable ports fail with a tight TCP timeout so an offline machine
stays responsive.
"""

from __future__ import annotations

import http.client
import json
import os
import re
import socket
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from shufu.runtimes.streaming import (
    ERROR,
    StreamChunk,
    StreamEvent,
    StreamTransportError,
    collect_text,
    stream_ollama_chat,
    stream_openai_chat,
)


DEFAULT_OLLAMA_URL = "http://127.0.0.1:11434"
DEFAULT_LLAMA_SERVER_URL = "http://127.0.0.1:8080"
DEFAULT_CONNECT_TIMEOUT = 0.05
DEFAULT_READ_TIMEOUT = 120.0

_PARAM_SIZE_RE = re.compile(r"(?<![\d.])(\d+(?:\.\d+)?)\s*b\b", re.IGNORECASE)


@dataclass(frozen=True)
class BackendAttempt:
    """One detection probe and its human-readable outcome."""

    backend: str
    target: str
    available: bool
    detail: str


@dataclass(frozen=True)
class ModelDiagnostic:
    """Structured Chinese diagnostic returned when no backend can be used."""

    ok: bool
    title: str
    message: str
    next_steps: tuple[str, ...]
    attempts: tuple[BackendAttempt, ...] = ()

    def render(self) -> str:
        lines = [self.title, self.message]
        if self.attempts:
            lines.append("已尝试：")
            for index, attempt in enumerate(self.attempts, start=1):
                status = "可用" if attempt.available else "不可用"
                lines.append(f"{index}. {attempt.backend}（{attempt.target}）：{status}，{attempt.detail}")
        if self.next_steps:
            lines.append("下一步：")
            lines.extend(f"- {step}" for step in self.next_steps)
        return "\n".join(lines)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "title": self.title,
            "message": self.message,
            "next_steps": list(self.next_steps),
            "attempts": [
                {
                    "backend": item.backend,
                    "target": item.target,
                    "available": item.available,
                    "detail": item.detail,
                }
                for item in self.attempts
            ],
            "text": self.render(),
        }

    def __str__(self) -> str:
        return self.render()


@dataclass(frozen=True)
class DetectionResult:
    """Outcome of one offline-first backend detection pass."""

    ok: bool
    backend: str | None = None
    base_url: str | None = None
    model: str | None = None
    gguf_path: str | None = None
    diagnostic: ModelDiagnostic | None = None
    attempts: tuple[BackendAttempt, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "ok": self.ok,
            "backend": self.backend,
            "base_url": self.base_url,
            "model": self.model,
            "gguf_path": self.gguf_path,
            "attempts": [
                {
                    "backend": item.backend,
                    "target": item.target,
                    "available": item.available,
                    "detail": item.detail,
                }
                for item in self.attempts
            ],
        }
        if self.diagnostic is not None:
            payload["diagnostic"] = self.diagnostic.to_dict()
        return payload


class ModelRouterError(Exception):
    """Human-facing router failure that carries a structured diagnostic."""

    def __init__(self, diagnostic: ModelDiagnostic):
        super().__init__(diagnostic.render())
        self.diagnostic = diagnostic


@dataclass
class ModelRouterConfig:
    """Detection endpoints and timeouts.  Local URLs stay on loopback by default."""

    ollama_url: str = DEFAULT_OLLAMA_URL
    llama_server_url: str = DEFAULT_LLAMA_SERVER_URL
    gguf_path: str | None = None
    openai_base_url: str | None = None
    openai_api_key: str | None = None
    openai_model: str | None = None
    preferred_model: str | None = None
    connect_timeout: float = DEFAULT_CONNECT_TIMEOUT
    read_timeout: float = DEFAULT_READ_TIMEOUT
    extra_gguf_dirs: tuple[str, ...] = field(default_factory=tuple)

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> "ModelRouterConfig":
        env = os.environ if environ is None else environ
        ollama_url = env.get("SHUFU_OLLAMA_URL") or _ollama_url_from_host(env.get("OLLAMA_HOST"))
        openai_base = env.get("SHUFU_OPENAI_BASE_URL") or env.get("OPENAI_BASE_URL") or None
        gguf = env.get("SHUFU_GGUF_PATH") or env.get("SHUFU_MODEL_PATH") or None
        extra_dirs = tuple(
            item for item in (env.get("SHUFU_GGUF_DIR"), env.get("OLLAMA_MODELS")) if item
        )
        return cls(
            ollama_url=ollama_url or DEFAULT_OLLAMA_URL,
            llama_server_url=env.get("SHUFU_LLAMA_SERVER_URL") or DEFAULT_LLAMA_SERVER_URL,
            gguf_path=gguf,
            openai_base_url=openai_base,
            openai_api_key=env.get("SHUFU_OPENAI_API_KEY") or env.get("OPENAI_API_KEY") or None,
            openai_model=env.get("SHUFU_OPENAI_MODEL") or env.get("OPENAI_MODEL") or None,
            preferred_model=env.get("SHUFU_MODEL") or None,
            extra_gguf_dirs=extra_dirs,
        )


def _ollama_url_from_host(value: str | None) -> str | None:
    if not value:
        return None
    text = value.strip()
    if not text:
        return None
    if "://" in text:
        return text.rstrip("/")
    return f"http://{text.rstrip('/')}"


def _split_host_port(url: str, default_port: int) -> tuple[str, int, str]:
    parsed = urlparse(url if "://" in url else f"http://{url}")
    host = parsed.hostname or "127.0.0.1"
    if parsed.port:
        port = parsed.port
    elif parsed.scheme == "https":
        port = 443
    else:
        port = default_port
    scheme = parsed.scheme or "http"
    return host, port, scheme


def tcp_reachable(host: str, port: int, timeout: float) -> bool:
    """Return whether a TCP connect succeeds before ``timeout`` seconds."""

    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _http_json(
    method: str,
    url: str,
    *,
    timeout: float,
    headers: Mapping[str, str] | None = None,
    body: bytes | None = None,
) -> tuple[int, Any]:
    parsed = urlparse(url)
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    path = parsed.path or "/"
    if parsed.query:
        path = f"{path}?{parsed.query}"
    if parsed.scheme == "https":
        conn: http.client.HTTPConnection = http.client.HTTPSConnection(host, port, timeout=timeout)
    else:
        conn = http.client.HTTPConnection(host, port, timeout=timeout)
    try:
        request_headers = {"Accept": "application/json", "Connection": "close"}
        if headers:
            request_headers.update(headers)
        conn.request(method, path, body=body, headers=request_headers)
        response = conn.getresponse()
        raw = response.read(1024 * 1024)
        payload: Any
        if not raw:
            payload = None
        else:
            try:
                payload = json.loads(raw.decode("utf-8"))
            except json.JSONDecodeError:
                payload = raw.decode("utf-8", errors="replace")
        return response.status, payload
    finally:
        conn.close()


def _parameter_billions(text: str) -> float | None:
    match = _PARAM_SIZE_RE.search(text.replace("_", " "))
    if not match:
        return None
    try:
        return float(match.group(1))
    except ValueError:
        return None


def vram_friendly_score(name: str, details: Mapping[str, Any] | None = None) -> float:
    """Score a model name for 8GB-VRAM friendliness.  Higher is better."""

    blob = name.lower()
    if details:
        blob = " ".join(
            [
                blob,
                str(details.get("parameter_size") or "").lower(),
                str(details.get("quantization_level") or "").lower(),
                str(details.get("family") or "").lower(),
            ]
        )
    score = 0.0
    size = _parameter_billions(blob)
    if size is not None:
        if size <= 8:
            score += 40.0 + (8.0 - size)
        else:
            score -= (size - 8.0) * 12.0
    if any(token in blob for token in ("q4_k", "q4_0", "q4_1", "q4")):
        score += 24.0
    elif "q5" in blob:
        score += 16.0
    elif "q3" in blob or "q2" in blob:
        score += 10.0
    elif "q8" in blob:
        score += 6.0
    elif "q6" in blob:
        score += 8.0
    if any(token in blob for token in ("fp16", "f16", "fp32", "f32")):
        score -= 18.0
    if any(token in blob for token in ("70b", "65b", "34b", "32b", "30b", "14b", "13b")):
        score -= 30.0
    return score


def select_default_model(
    models: Sequence[Mapping[str, Any] | str],
    preferred: str | None = None,
) -> str | None:
    """Pick a default model, preferring an explicit name then 8GB-friendly quants."""

    normalized: list[tuple[str, Mapping[str, Any] | None]] = []
    for item in models:
        if isinstance(item, str):
            normalized.append((item, None))
            continue
        name = str(item.get("name") or item.get("model") or item.get("id") or "").strip()
        if not name:
            continue
        details = item.get("details") if isinstance(item.get("details"), dict) else item
        normalized.append((name, details if isinstance(details, Mapping) else None))
    if not normalized:
        return None
    if preferred:
        for name, _details in normalized:
            if name == preferred or name.split(":")[0] == preferred:
                return name
    ranked = sorted(
        normalized,
        key=lambda pair: (vram_friendly_score(pair[0], pair[1]), pair[0]),
        reverse=True,
    )
    return ranked[0][0]


def discover_gguf_path(configured: str | None, extra_dirs: Sequence[str] = ()) -> Path | None:
    """Return a configured or discovered local GGUF file, if one exists."""

    candidates: list[Path] = []
    if configured:
        path = Path(configured).expanduser()
        if path.is_file() and path.suffix.lower() == ".gguf":
            return path.resolve()
        if path.is_dir():
            candidates.append(path)
    for directory in extra_dirs:
        candidates.append(Path(directory).expanduser())
    found: list[Path] = []
    for directory in candidates:
        if not directory.is_dir():
            continue
        try:
            found.extend(item for item in directory.iterdir() if item.is_file() and item.suffix.lower() == ".gguf")
        except OSError:
            continue
    if not found:
        return None
    found.sort(key=lambda item: (vram_friendly_score(item.name), -item.stat().st_size, item.name), reverse=True)
    return found[0].resolve()


def _unavailable_diagnostic(attempts: Sequence[BackendAttempt]) -> ModelDiagnostic:
    diagnostic = ModelDiagnostic(
        ok=False,
        title="未检测到可用的本地模型后端",
        message=(
            "当前无法连接 Ollama、llama-server，也没有可用的 GGUF 文件或已配置的 "
            "OpenAI 兼容接口。ShuFu 不会改用未授权的远程服务，也不会输出底层网络异常堆栈。"
        ),
        next_steps=(
            "启动 Ollama：运行 `ollama serve`，并拉取适合 8GB 显存的量化模型，例如 `ollama pull qwen2.5:7b`。",
            "或启动 llama-server 并加载 GGUF：`llama-server -m /path/to/model.gguf --port 8080`。",
            "或设置 `SHUFU_GGUF_PATH` 指向本地 `.gguf` 文件。",
            "如需远程回退，显式配置 `SHUFU_OPENAI_BASE_URL`（以及可选的 `OPENAI_API_KEY`）。",
        ),
        attempts=tuple(attempts),
    )
    return diagnostic


class ModelRouter:
    """Detect and invoke local model backends without third-party HTTP clients."""

    priority = ("ollama", "llama-server", "gguf", "openai-compat")

    def __init__(self, config: ModelRouterConfig | None = None):
        self.config = config or ModelRouterConfig.from_env()

    def detect(self) -> DetectionResult:
        """Probe backends in the locked priority order and return a structured result."""

        attempts: list[BackendAttempt] = []
        ollama = self._detect_ollama(attempts)
        if ollama is not None:
            return ollama
        llama = self._detect_llama_server(attempts)
        if llama is not None:
            return llama
        gguf = self._detect_gguf(attempts)
        if gguf is not None:
            return gguf
        openai = self._detect_openai(attempts)
        if openai is not None:
            return openai
        diagnostic = _unavailable_diagnostic(attempts)
        return DetectionResult(ok=False, diagnostic=diagnostic, attempts=tuple(attempts))

    def require(self) -> DetectionResult:
        """Return a successful detection or raise :class:`ModelRouterError`."""

        result = self.detect()
        if result.ok:
            return result
        diagnostic = result.diagnostic or _unavailable_diagnostic(result.attempts)
        raise ModelRouterError(diagnostic)

    def stream_chat(
        self,
        messages: Sequence[Mapping[str, str] | Any],
        *,
        model: str | None = None,
    ) -> Iterator[StreamEvent]:
        """Stream token deltas from the highest-priority available backend."""

        result = self.detect()
        if not result.ok:
            diagnostic = result.diagnostic or _unavailable_diagnostic(result.attempts)
            yield StreamChunk(type=ERROR, error=diagnostic.render())
            return
        chosen_model = model or result.model or self.config.preferred_model or "assistant"
        try:
            if result.backend == "ollama" and result.base_url:
                yield from stream_ollama_chat(
                    result.base_url,
                    chosen_model,
                    messages,
                    connect_timeout=self.config.connect_timeout,
                    read_timeout=self.config.read_timeout,
                )
                return
            if result.backend == "llama-server" and result.base_url:
                yield from stream_openai_chat(
                    result.base_url,
                    chosen_model,
                    messages,
                    connect_timeout=self.config.connect_timeout,
                    read_timeout=self.config.read_timeout,
                )
                return
            if result.backend == "openai-compat" and result.base_url:
                yield from stream_openai_chat(
                    result.base_url,
                    chosen_model,
                    messages,
                    api_key=self.config.openai_api_key,
                    connect_timeout=max(self.config.connect_timeout, 0.3),
                    read_timeout=self.config.read_timeout,
                )
                return
            if result.backend == "gguf":
                yield StreamChunk(
                    type=ERROR,
                    error=(
                        "已发现本地 GGUF 文件，但当前没有正在运行的 llama-server。"
                        "请执行 `llama-server -m "
                        f"{result.gguf_path} --port 8080` 后再试。"
                    ),
                )
                return
            yield StreamChunk(type=ERROR, error="未能选择可流式调用的模型后端")
        except StreamTransportError as exc:
            yield StreamChunk(type=ERROR, error=str(exc))

    def generate(
        self,
        messages: Sequence[Mapping[str, str] | Any],
        *,
        model: str | None = None,
    ) -> str:
        """Collect a streamed completion into one string."""

        chunks = list(self.stream_chat(messages, model=model))
        errors = [chunk.error for chunk in chunks if chunk.type == ERROR and chunk.error]
        if errors:
            diagnostic = ModelDiagnostic(
                ok=False,
                title="模型调用失败",
                message=errors[0],
                next_steps=_unavailable_diagnostic(()).next_steps,
            )
            raise ModelRouterError(diagnostic)
        return collect_text(chunk for chunk in chunks if chunk.type != ERROR)

    def _detect_ollama(self, attempts: list[BackendAttempt]) -> DetectionResult | None:
        url = self.config.ollama_url.rstrip("/")
        host, port, _scheme = _split_host_port(url, 11434)
        target = f"{host}:{port}"
        if not tcp_reachable(host, port, self.config.connect_timeout):
            attempts.append(BackendAttempt("Ollama", target, False, "本机端口无响应或连接被拒绝"))
            return None
        try:
            status, payload = _http_json("GET", f"{url}/api/tags", timeout=max(self.config.connect_timeout, 0.2))
        except (OSError, socket.timeout, http.client.HTTPException, StreamTransportError):
            attempts.append(BackendAttempt("Ollama", target, False, "端口已打开，但模型列表读取失败"))
            return None
        if status >= 400 or not isinstance(payload, dict):
            attempts.append(BackendAttempt("Ollama", target, False, f"模型列表接口返回异常状态 {status}"))
            return None
        models = payload.get("models") if isinstance(payload.get("models"), list) else []
        selected = select_default_model(models, self.config.preferred_model)
        if not selected:
            attempts.append(BackendAttempt("Ollama", target, False, "服务已启动，但还没有可用模型"))
            return None
        attempts.append(BackendAttempt("Ollama", target, True, f"已选择模型 {selected}"))
        return DetectionResult(
            ok=True,
            backend="ollama",
            base_url=url,
            model=selected,
            attempts=tuple(attempts),
        )

    def _detect_llama_server(self, attempts: list[BackendAttempt]) -> DetectionResult | None:
        url = self.config.llama_server_url.rstrip("/")
        host, port, _scheme = _split_host_port(url, 8080)
        target = f"{host}:{port}"
        if not tcp_reachable(host, port, self.config.connect_timeout):
            attempts.append(BackendAttempt("llama-server", target, False, "本机端口无响应或连接被拒绝"))
            return None
        model_name = self.config.preferred_model or "local-gguf"
        healthy = False
        try:
            status, payload = _http_json("GET", f"{url}/health", timeout=max(self.config.connect_timeout, 0.2))
            if status < 400:
                healthy = True
                if isinstance(payload, dict) and payload.get("status") not in {None, "ok", "healthy"}:
                    healthy = str(payload.get("status")).lower() in {"ok", "healthy", "ready"}
        except (OSError, socket.timeout, http.client.HTTPException):
            healthy = False
        if not healthy:
            try:
                status, payload = _http_json("GET", f"{url}/v1/models", timeout=max(self.config.connect_timeout, 0.2))
                if status < 400:
                    healthy = True
                    if isinstance(payload, dict) and isinstance(payload.get("data"), list):
                        selected = select_default_model(payload["data"], self.config.preferred_model)
                        if selected:
                            model_name = selected
            except (OSError, socket.timeout, http.client.HTTPException):
                healthy = False
        if not healthy:
            attempts.append(BackendAttempt("llama-server", target, False, "端口已打开，但健康检查失败"))
            return None
        attempts.append(BackendAttempt("llama-server", target, True, f"已选择模型 {model_name}"))
        return DetectionResult(
            ok=True,
            backend="llama-server",
            base_url=url,
            model=model_name,
            attempts=tuple(attempts),
        )

    def _detect_gguf(self, attempts: list[BackendAttempt]) -> DetectionResult | None:
        path = discover_gguf_path(self.config.gguf_path, self.config.extra_gguf_dirs)
        target = self.config.gguf_path or "未配置 GGUF 路径"
        if path is None:
            attempts.append(BackendAttempt("GGUF", str(target), False, "未找到可用的本地 .gguf 文件"))
            return None
        attempts.append(BackendAttempt("GGUF", str(path), True, "已发现本地 GGUF 文件"))
        return DetectionResult(
            ok=True,
            backend="gguf",
            model=path.stem,
            gguf_path=str(path),
            attempts=tuple(attempts),
        )

    def _detect_openai(self, attempts: list[BackendAttempt]) -> DetectionResult | None:
        url = (self.config.openai_base_url or "").rstrip("/")
        if not url:
            attempts.append(BackendAttempt("OpenAI 兼容接口", "未配置", False, "未设置远程回退地址"))
            return None
        host, port, _scheme = _split_host_port(url, 443 if url.startswith("https://") else 80)
        target = url
        timeout = max(self.config.connect_timeout, 0.3)
        if not tcp_reachable(host, port, timeout):
            attempts.append(BackendAttempt("OpenAI 兼容接口", target, False, "远程地址无响应或连接被拒绝"))
            return None
        headers = {}
        if self.config.openai_api_key:
            headers["Authorization"] = f"Bearer {self.config.openai_api_key}"
        models_url = f"{url}/models" if url.endswith("/v1") else f"{url}/v1/models"
        model_name = self.config.openai_model or self.config.preferred_model or "gpt-4o-mini"
        try:
            status, payload = _http_json("GET", models_url, timeout=timeout, headers=headers)
            if status < 400 and isinstance(payload, dict) and isinstance(payload.get("data"), list):
                selected = select_default_model(payload["data"], self.config.openai_model or self.config.preferred_model)
                if selected:
                    model_name = selected
        except (OSError, socket.timeout, http.client.HTTPException):
            # A configured compatible endpoint may omit /v1/models; keep the URL.
            pass
        attempts.append(BackendAttempt("OpenAI 兼容接口", target, True, f"已选择模型 {model_name}"))
        return DetectionResult(
            ok=True,
            backend="openai-compat",
            base_url=url,
            model=model_name,
            attempts=tuple(attempts),
        )
