"""Thread-safe HTTP/SSE metering reverse proxy for fair peer harness benchmarks.

Provides an isolated, instance-owned reverse proxy using Python's stdlib
`ThreadingHTTPServer` and `http.client`. Supports localhost-to-Docker Host
header rewriting, pinned sampling parameter enforcement, incremental SSE
streaming with TTFT measurement, OpenAI/Anthropic token usage extraction,
retry detection, and JSONL ledger logging.
"""

from __future__ import annotations

import argparse
import codecs
import hashlib
import http.client
import json
import re
import sys
import threading
import time
import urllib.parse
from collections.abc import Mapping
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

__all__ = [
    "MeteringProxy",
    "ProxyCallRecord",
    "ProxyConfig",
    "ProxySummary",
    "extract_cassette_fingerprint",
    "main",
]

_HOP_BY_HOP_REQUEST_HEADERS: frozenset[str] = frozenset({
    "host",
    "connection",
    "proxy-connection",
    "keep-alive",
    "transfer-encoding",
    "content-length",
    "te",
    "trailers",
    "upgrade",
})

_HOP_BY_HOP_RESPONSE_HEADERS: frozenset[str] = frozenset({
    "connection",
    "proxy-connection",
    "keep-alive",
    "transfer-encoding",
    "content-length",
    "te",
    "trailers",
    "upgrade",
})

_PINNED_SAMPLING_KEYS: frozenset[str] = frozenset({
    "temperature",
    "top_p",
    "max_tokens",
    "seed",
})

_SAMPLING_PATH_SUFFIXES: tuple[str, ...] = (
    "/chat/completions",
    "/responses",
    "/messages",
)

_RETRY_HEADER_NAMES: tuple[str, ...] = (
    "x-stainless-retry-count",
    "x-retry-count",
    "x-retry-attempt",
    "retry-attempt",
)

_DISCOVERY_PROBE_PATHS: frozenset[str] = frozenset({
    "/get_model_info",
    "/api/tags",
    "/api/v1/models",
    "/props",
    "/v1/models",
    "/models",
})

_EMPTY_BODY_SHA256 = hashlib.sha256(b"").hexdigest()

_DEFAULT_UPSTREAM_TIMEOUT_S = 600.0
_STREAM_CHUNK_SIZE = 4096

_VOLATILE_USER_BLOCK_RE = re.compile(
    r"<(?P<tag>system-reminder|memory-context|selected-memories)\b[^>]*>.*?</(?P=tag)>",
    re.DOTALL | re.IGNORECASE,
)
_EXCESS_BLANK_LINES_RE = re.compile(r"\n{3,}")

_OS_TEMP_ROOT_RE = re.compile(
    r"(?:"
    r"(?://\?/)?[A-Za-z]:/Users/[^\r\n\"'`<>|:/]+/AppData/Local/Temp"
    r"|(?://\?/)?[A-Za-z]:/(?:Windows/)?[Tt]emp"
    r"|/private/var/folders/[^/\s\"'`<>|]+/[^/\s\"'`<>|]+/T"
    r"|/var/folders/[^/\s\"'`<>|]+/[^/\s\"'`<>|]+/T"
    r"|/private/tmp"
    r"|/var/tmp"
    r"|/tmp"
    r")(?=/|$|[\s\"'`<>|,;:.])"
)

_BENCH_RUNNER_TOKEN_PATTERN = (
    r"(?:(?:penna|raw|minimal|mcode|peer)_bench|mcode_provider_tpl)"
    r"_[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)*"
)

_BENCH_SANDBOX_PATH_RE = re.compile(
    r"(?:<TMPDIR>/|(?:(?://\?/)?[A-Za-z]:)?/[^\s\"'`<>|:=,]*?/)?"
    + _BENCH_RUNNER_TOKEN_PATTERN
)

_SYSTEM_EPHEMERAL_SANDBOX_RE = re.compile(
    r"(?:(?:\\\\\?\\)?[A-Za-z]:[\\/][^\s\"'`<>|]*?[\\/]|/[^\s\"'`<>|:=,]*?/)?"
    + _BENCH_RUNNER_TOKEN_PATTERN
)


def _normalize_cassette_text(text: str) -> str:
    """Normalize volatile reminder/memory blocks, OS path formats, and temp sandboxes for task_key."""
    normalized_newlines = text.replace("\r\n", "\n").replace("\r", "\n")
    stripped = _VOLATILE_USER_BLOCK_RE.sub("", normalized_newlines)
    stripped = _EXCESS_BLANK_LINES_RE.sub("\n\n", stripped).strip()
    if not stripped and normalized_newlines.strip():
        candidate = normalized_newlines.strip()
    else:
        candidate = stripped
    slash_norm = candidate.replace("\\", "/")
    tmp_norm = _OS_TEMP_ROOT_RE.sub("<TMPDIR>", slash_norm)
    return _BENCH_SANDBOX_PATH_RE.sub("<BENCH_SANDBOX>", tmp_norm)


def _normalize_system_prompt_text(text: str) -> str:
    """Normalize only ephemeral runner sandbox paths so full system-prompt drift stays observable."""
    normalized_newlines = text.replace("\r\n", "\n").replace("\r", "\n")
    return _SYSTEM_EPHEMERAL_SANDBOX_RE.sub("<BENCH_SANDBOX>", normalized_newlines)


def _extract_raw_message_text(msg: Mapping[str, object]) -> str:
    content = msg.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, Mapping) and isinstance(item.get("text"), str):
                parts.append(str(item["text"]))
            else:
                parts.append(json.dumps(item, sort_keys=True, ensure_ascii=False))
        return "\n".join(parts)
    return json.dumps(content, sort_keys=True, ensure_ascii=False)


def _message_text_for_hash(msg: Mapping[str, object], *, strip_volatile: bool = True) -> str:
    raw_text = _extract_raw_message_text(msg)
    if strip_volatile:
        return _normalize_cassette_text(raw_text)
    return _normalize_system_prompt_text(raw_text)


def extract_cassette_fingerprint(body: Mapping[str, object]) -> dict[str, object]:
    """Compute deterministic task_key, prompt_sha, and tools_sha from an LLM request payload."""
    raw_messages = body.get("messages")
    messages: list[Mapping[str, object]] = (
        [m for m in raw_messages if isinstance(m, Mapping)]
        if isinstance(raw_messages, list)
        else []
    )
    first_user_text = ""
    for msg in messages:
        if msg.get("role") == "user":
            first_user_text = _message_text_for_hash(msg, strip_volatile=True)
            break
    if not first_user_text and messages:
        first_user_text = _message_text_for_hash(messages[0], strip_volatile=False)
    task_key = hashlib.sha256(first_user_text.encode("utf-8")).hexdigest()

    sys_parts = [
        _message_text_for_hash(msg, strip_volatile=False)
        for msg in messages
        if msg.get("role") in ("system", "developer")
    ]
    prompt_sha = hashlib.sha256("\n".join(sys_parts).encode("utf-8")).hexdigest()

    raw_tools = body.get("tools")
    tools_json = json.dumps(
        raw_tools if isinstance(raw_tools, list) else [],
        sort_keys=True,
        ensure_ascii=False,
    )
    tools_sha = hashlib.sha256(tools_json.encode("utf-8")).hexdigest()
    model = str(body.get("model") or "")
    return {
        "task_key": task_key,
        "prompt_sha": prompt_sha,
        "tools_sha": tools_sha,
        "message_count": len(messages),
        "model": model,
    }


def _is_cassette_recordable_path(method: str, path: str) -> bool:
    if method.upper() != "POST":
        return False
    clean_path = urllib.parse.urlsplit(path).path.rstrip("/")
    return any(clean_path.endswith(suffix) for suffix in _SAMPLING_PATH_SUFFIXES)


def _is_discovery_probe_404(method: str, path: str, status: int) -> bool:
    if method.upper() != "GET" or status != 404:
        return False
    clean_path = urllib.parse.urlsplit(path).path.rstrip("/") or "/"
    return clean_path in _DISCOVERY_PROBE_PATHS


@dataclass(frozen=True)
class ProxyConfig:
    """Configuration for a MeteringProxy instance."""

    listen_host: str = "127.0.0.1"
    listen_port: int = 0
    upstream_host: str = "127.0.0.1"
    upstream_port: int = 8080
    upstream_scheme: str = "http"
    enforce_sampling: Mapping[str, object] | None = None
    log_jsonl_path: Path | None = None
    cassette_record_path: Path | None = None
    tag: str = ""

    def __post_init__(self) -> None:
        if self.upstream_scheme not in ("http", "https"):
            raise ValueError(
                f"upstream_scheme must be 'http' or 'https', got {self.upstream_scheme!r}"
            )
        if self.listen_port < 0 or self.listen_port > 65535:
            raise ValueError(f"listen_port must be in 0..65535, got {self.listen_port}")
        if self.upstream_port <= 0 or self.upstream_port > 65535:
            raise ValueError(f"upstream_port must be in 1..65535, got {self.upstream_port}")


@dataclass(frozen=True)
class ProxyCallRecord:
    """Metered telemetry record for one forwarded HTTP/SSE request."""

    seq: int
    tag: str
    method: str
    path: str
    status: int
    prompt_tokens: int
    cached_tokens: int
    completion_tokens: int
    reasoning_tokens: int
    ttft_ms: float | None
    elapsed_ms: float
    is_stream: bool
    is_retry: bool
    error: str

    def to_dict(self) -> dict[str, object]:
        """Serialize record to a JSON-compatible dictionary."""
        return {
            "seq": self.seq,
            "tag": self.tag,
            "method": self.method,
            "path": self.path,
            "status": self.status,
            "prompt_tokens": self.prompt_tokens,
            "cached_tokens": self.cached_tokens,
            "completion_tokens": self.completion_tokens,
            "reasoning_tokens": self.reasoning_tokens,
            "ttft_ms": self.ttft_ms,
            "elapsed_ms": self.elapsed_ms,
            "is_stream": self.is_stream,
            "is_retry": self.is_retry,
            "error": self.error,
        }


@dataclass(frozen=True)
class ProxySummary:
    """Aggregated metering totals across recorded proxy requests."""

    requests: int
    retries: int
    errors: int
    prompt_tokens: int
    cached_tokens: int
    completion_tokens: int
    reasoning_tokens: int
    mean_ttft_ms: float | None
    total_elapsed_ms: float


@dataclass
class _UsageAccumulator:
    """Mutable per-request token usage accumulator for OpenAI and Anthropic formats."""

    prompt_tokens: int = 0
    cached_tokens: int = 0
    completion_tokens: int = 0
    reasoning_tokens: int = 0

    def ingest_payload(self, payload: object) -> None:
        """Merge token usage fields from a parsed JSON object."""
        if not isinstance(payload, dict):
            return
        self._ingest_usage_mapping(payload.get("usage"))

        message = payload.get("message")
        if isinstance(message, dict):
            self._ingest_usage_mapping(message.get("usage"))

        response = payload.get("response")
        if isinstance(response, dict):
            self._ingest_usage_mapping(response.get("usage"))

        timings = payload.get("timings")
        if isinstance(timings, dict) and self.cached_tokens == 0:
            cache_n = _as_non_neg_int(timings.get("cache_n"))
            if cache_n is not None and cache_n > 0:
                self.cached_tokens = cache_n

    def _ingest_usage_mapping(self, raw_usage: object) -> None:
        if not isinstance(raw_usage, dict):
            return

        prompt = _as_non_neg_int(raw_usage.get("prompt_tokens"))
        if prompt is None:
            prompt = _as_non_neg_int(raw_usage.get("input_tokens"))
        if prompt is not None and (prompt > 0 or self.prompt_tokens == 0):
            self.prompt_tokens = prompt

        cached: int | None = None
        prompt_details = raw_usage.get("prompt_tokens_details")
        if isinstance(prompt_details, dict):
            cached = _as_non_neg_int(prompt_details.get("cached_tokens"))
        if cached is None:
            input_details = raw_usage.get("input_tokens_details")
            if isinstance(input_details, dict):
                cached = _as_non_neg_int(input_details.get("cached_tokens"))
        if cached is None:
            cached = _as_non_neg_int(raw_usage.get("cache_read_input_tokens"))
        if cached is not None and (cached > 0 or self.cached_tokens == 0):
            self.cached_tokens = cached

        completion = _as_non_neg_int(raw_usage.get("completion_tokens"))
        if completion is None:
            completion = _as_non_neg_int(raw_usage.get("output_tokens"))
        if completion is not None and (completion > 0 or self.completion_tokens == 0):
            self.completion_tokens = completion

        reasoning: int | None = None
        comp_details = raw_usage.get("completion_tokens_details")
        if isinstance(comp_details, dict):
            reasoning = _as_non_neg_int(comp_details.get("reasoning_tokens"))
        if reasoning is None:
            out_details = raw_usage.get("output_tokens_details")
            if isinstance(out_details, dict):
                reasoning = _as_non_neg_int(out_details.get("reasoning_tokens"))
        if reasoning is None:
            reasoning = _as_non_neg_int(raw_usage.get("reasoning_tokens"))
        if reasoning is not None and (reasoning > 0 or self.reasoning_tokens == 0):
            self.reasoning_tokens = reasoning


def _as_non_neg_int(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, float) and value >= 0 and value.is_integer():
        return int(value)
    return None


def _is_sampling_target_path(raw_path: str) -> bool:
    parsed = urllib.parse.urlsplit(raw_path)
    clean_path = parsed.path.rstrip("/")
    return any(clean_path.endswith(suffix) for suffix in _SAMPLING_PATH_SUFFIXES)


def _apply_enforced_sampling(
    method: str,
    path: str,
    body: bytes,
    enforce_sampling: Mapping[str, object] | None,
) -> bytes:
    if not enforce_sampling or method.upper() != "POST" or not body:
        return body
    if not _is_sampling_target_path(path):
        return body

    pinned = {
        key: val
        for key, val in enforce_sampling.items()
        if key in _PINNED_SAMPLING_KEYS and val is not None
    }
    if not pinned:
        return body

    try:
        parsed = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return body
    if not isinstance(parsed, dict):
        return body

    updated = dict(parsed)
    updated.update(pinned)
    return json.dumps(updated, ensure_ascii=False).encode("utf-8")


def _has_retry_header(headers: Mapping[str, str]) -> bool:
    lowered = {k.lower(): v.strip() for k, v in headers.items()}
    for name in _RETRY_HEADER_NAMES:
        val = lowered.get(name)
        if not val:
            continue
        try:
            if int(val) > 0:
                return True
        except ValueError:
            if val.lower() not in ("0", "false", "no"):
                return True
    return False


def _read_chunked_body(rfile: object) -> bytes:
    """Decode an HTTP/1.1 Transfer-Encoding: chunked request body."""
    readline = getattr(rfile, "readline")
    read = getattr(rfile, "read")
    chunks: list[bytes] = []
    while True:
        size_line: bytes = readline()
        if not size_line:
            break
        size_token = size_line.split(b";", 1)[0].strip()
        if not size_token:
            continue
        chunk_size = int(size_token, 16)
        if chunk_size == 0:
            while True:
                trailer: bytes = readline()
                if not trailer or trailer in (b"\r\n", b"\n"):
                    break
            break
        chunks.append(read(chunk_size))
        read(2)
    return b"".join(chunks)


def _read_stream_chunk(resp: http.client.HTTPResponse, size: int) -> bytes:
    """Read available bytes incrementally without buffering full chunk size."""
    read1 = getattr(resp, "read1", None)
    if callable(read1):
        data = read1(size)
        if isinstance(data, bytes):
            return data
    return resp.read(size)


class _SseUsageSniffer:
    """Incremental UTF-8 SSE parser that extracts token usage from `data:` frames."""

    def __init__(self, accumulator: _UsageAccumulator) -> None:
        self._accumulator = accumulator
        self._decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        self._buffer = ""

    def feed(self, chunk: bytes) -> None:
        text = self._decoder.decode(chunk, final=False)
        if not text:
            return
        self._buffer += text
        self._drain_lines()

    def finish(self) -> None:
        tail = self._decoder.decode(b"", final=True)
        if tail:
            self._buffer += tail
        self._drain_lines(flush_remainder=True)

    def _drain_lines(self, *, flush_remainder: bool = False) -> None:
        while "\n" in self._buffer:
            line, self._buffer = self._buffer.split("\n", 1)
            self._handle_line(line.rstrip("\r"))
        if flush_remainder and self._buffer:
            self._handle_line(self._buffer.rstrip("\r"))
            self._buffer = ""

    def _handle_line(self, line: str) -> None:
        if not line.startswith("data:"):
            return
        raw_data = line[5:].strip()
        if not raw_data or raw_data == "[DONE]":
            return
        try:
            parsed = json.loads(raw_data)
        except ValueError:
            return
        self._accumulator.ingest_payload(parsed)


class _MeteringHTTPServer(ThreadingHTTPServer):
    """ThreadingHTTPServer bound to one MeteringProxy instance (no global state)."""

    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        server_address: tuple[str, int],
        proxy: MeteringProxy,
    ) -> None:
        self.proxy = proxy
        super().__init__(server_address, _MeteringRequestHandler)


class _MeteringRequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: object) -> None:
        return

    def _get_proxy(self) -> MeteringProxy:
        server = self.server
        if not isinstance(server, _MeteringHTTPServer):
            raise RuntimeError("Request handler attached to unexpected server type")
        return server.proxy

    def _read_request_body(self) -> bytes:
        te = (self.headers.get("Transfer-Encoding") or "").lower()
        if "chunked" in te:
            return _read_chunked_body(self.rfile)
        raw_len = self.headers.get("Content-Length")
        if not raw_len:
            return b""
        try:
            length = int(raw_len.strip())
        except ValueError:
            return b""
        if length <= 0:
            return b""
        return self.rfile.read(length)

    def _forward(self) -> None:
        proxy = self._get_proxy()
        cfg = proxy.config
        t0 = time.perf_counter()

        raw_body = self._read_request_body()
        incoming_headers = {k: v for k, v in self.headers.items()}
        body_hash = hashlib.sha256(
            f"{self.command}:{self.path}:".encode("utf-8") + raw_body
        ).hexdigest()
        has_retry_hdr = _has_retry_header(incoming_headers)

        forward_body = _apply_enforced_sampling(
            self.command,
            self.path,
            raw_body,
            cfg.enforce_sampling,
        )

        forward_headers: dict[str, str] = {}
        for k, v in incoming_headers.items():
            if k.lower() in _HOP_BY_HOP_REQUEST_HEADERS:
                continue
            forward_headers[k] = v
        forward_headers["Host"] = f"{cfg.upstream_host}:{cfg.upstream_port}"
        forward_headers["Connection"] = "close"
        if forward_body:
            forward_headers["Content-Length"] = str(len(forward_body))

        conn: http.client.HTTPConnection
        if cfg.upstream_scheme == "https":
            conn = http.client.HTTPSConnection(
                cfg.upstream_host,
                cfg.upstream_port,
                timeout=_DEFAULT_UPSTREAM_TIMEOUT_S,
            )
        else:
            conn = http.client.HTTPConnection(
                cfg.upstream_host,
                cfg.upstream_port,
                timeout=_DEFAULT_UPSTREAM_TIMEOUT_S,
            )

        status = 0
        is_stream = False
        ttft_ms: float | None = None
        error_msg = ""
        usage = _UsageAccumulator()
        recorded = False
        want_cassette = (
            cfg.cassette_record_path is not None
            and _is_cassette_recordable_path(self.command, self.path)
        )
        cassette_chunks: list[str] = []
        cassette_content_type = ""

        def _commit_record() -> None:
            nonlocal recorded
            if recorded:
                return
            recorded = True
            elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
            rec = proxy._record_call(
                method=self.command,
                path=self.path,
                status=status,
                usage=usage,
                ttft_ms=ttft_ms,
                elapsed_ms=elapsed_ms,
                is_stream=is_stream,
                body_hash=body_hash,
                has_retry_header=has_retry_hdr,
                error=error_msg,
            )
            if want_cassette and not error_msg and 200 <= status < 300 and cassette_chunks:
                proxy._record_cassette_entry(
                    seq=rec.seq,
                    method=self.command,
                    path=self.path,
                    status=status,
                    content_type=cassette_content_type,
                    is_stream=is_stream,
                    request_body=forward_body,
                    response_chunks=cassette_chunks,
                    usage=usage,
                )

        proxy._begin_request()
        try:
            conn.request(
                self.command,
                self.path,
                body=forward_body if forward_body else None,
                headers=forward_headers,
            )
            resp = conn.getresponse()
            status = resp.status
            raw_content_type = resp.getheader("Content-Type") or ""
            cassette_content_type = raw_content_type
            content_type = raw_content_type.lower()
            is_stream = "text/event-stream" in content_type

            if is_stream:
                self.send_response(resp.status, resp.reason)
                for k, v in resp.getheaders():
                    if k.lower() in _HOP_BY_HOP_RESPONSE_HEADERS:
                        continue
                    self.send_header(k, v)
                self.send_header("Connection", "close")
                self.end_headers()

                sniffer = _SseUsageSniffer(usage)
                stream_decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
                while True:
                    chunk = _read_stream_chunk(resp, _STREAM_CHUNK_SIZE)
                    if not chunk:
                        break
                    if ttft_ms is None:
                        ttft_ms = round((time.perf_counter() - t0) * 1000.0, 3)
                    sniffer.feed(chunk)
                    if want_cassette:
                        decoded_chunk = stream_decoder.decode(chunk, final=False)
                        if decoded_chunk:
                            cassette_chunks.append(decoded_chunk)
                    self.wfile.write(chunk)
                    self.wfile.flush()
                sniffer.finish()
                if want_cassette:
                    tail = stream_decoder.decode(b"", final=True)
                    if tail:
                        cassette_chunks.append(tail)
            else:
                resp_body = resp.read()
                if resp_body and (
                    "json" in content_type or resp_body.lstrip().startswith(b"{")
                ):
                    try:
                        parsed_resp = json.loads(resp_body.decode("utf-8", errors="replace"))
                        usage.ingest_payload(parsed_resp)
                    except ValueError:
                        pass
                if want_cassette and resp_body:
                    cassette_chunks.append(resp_body.decode("utf-8", errors="replace"))

                _commit_record()

                self.send_response(resp.status, resp.reason)
                for k, v in resp.getheaders():
                    if k.lower() in _HOP_BY_HOP_RESPONSE_HEADERS:
                        continue
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(resp_body)))
                self.send_header("Connection", "close")
                self.end_headers()
                if self.command.upper() != "HEAD" and resp_body:
                    self.wfile.write(resp_body)
                    self.wfile.flush()
        except (OSError, http.client.HTTPException) as exc:
            error_msg = str(exc)
            if status == 0:
                status = 502
                _commit_record()
                msg = f"Proxy error: {exc}\n".encode("utf-8")
                try:
                    self.send_response(502, "Bad Gateway")
                    self.send_header("Content-Type", "text/plain; charset=utf-8")
                    self.send_header("Content-Length", str(len(msg)))
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.wfile.write(msg)
                    self.wfile.flush()
                except OSError:
                    pass
        finally:
            conn.close()
            _commit_record()
            proxy._end_request()

    do_GET = _forward
    do_POST = _forward
    do_PUT = _forward
    do_PATCH = _forward
    do_DELETE = _forward
    do_OPTIONS = _forward
    do_HEAD = _forward


class MeteringProxy:
    """Instance-scoped HTTP/SSE metering reverse proxy."""

    def __init__(self, config: ProxyConfig | None = None) -> None:
        self._config = config if config is not None else ProxyConfig()
        self._lock = threading.Lock()
        self._in_flight_cond = threading.Condition(self._lock)
        self._in_flight = 0
        self._records: list[ProxyCallRecord] = []
        self._seq = 0
        self._last_body_hash: str | None = None
        self._last_failed = False
        self._active_tag = self._config.tag
        self._cassette_turn_counts: dict[tuple[str, str], int] = {}
        self._server: _MeteringHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._bound_port = 0

    def set_tag(self, tag: str) -> None:
        """Update the active tag applied to subsequent ledger and cassette entries."""
        with self._lock:
            self._active_tag = str(tag)

    def _begin_request(self) -> None:
        with self._in_flight_cond:
            self._in_flight += 1

    def _end_request(self) -> None:
        with self._in_flight_cond:
            self._in_flight = max(0, self._in_flight - 1)
            if self._in_flight == 0:
                self._in_flight_cond.notify_all()

    @property
    def config(self) -> ProxyConfig:
        """Return immutable proxy configuration."""
        return self._config

    @property
    def port(self) -> int:
        """Return bound listen port (or configured port before start)."""
        with self._lock:
            return self._bound_port if self._bound_port > 0 else self._config.listen_port

    @property
    def base_url(self) -> str:
        """Return OpenAI-style base URL ending in `/v1`."""
        return f"http://{self._config.listen_host}:{self.port}/v1"

    def __enter__(self) -> MeteringProxy:
        self.start()
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.stop()

    def start(self) -> str:
        """Start the reverse proxy in a background daemon thread and return `http://<host>:<port>`."""
        with self._lock:
            if self._server is not None:
                return f"http://{self._config.listen_host}:{self._bound_port}"

            if self._config.log_jsonl_path is not None:
                self._config.log_jsonl_path.parent.mkdir(parents=True, exist_ok=True)
            if self._config.cassette_record_path is not None:
                cpath = self._config.cassette_record_path
                if cpath.suffix.lower() == ".jsonl":
                    cpath.parent.mkdir(parents=True, exist_ok=True)
                else:
                    cpath.mkdir(parents=True, exist_ok=True)

            server = _MeteringHTTPServer(
                (self._config.listen_host, self._config.listen_port),
                self,
            )
            addr = server.server_address
            self._bound_port = int(addr[1])
            self._server = server

            thread = threading.Thread(
                target=server.serve_forever,
                kwargs={"poll_interval": 0.1},
                name=f"metering-proxy-{self._bound_port}",
                daemon=True,
            )
            self._thread = thread
            thread.start()
            return f"http://{self._config.listen_host}:{self._bound_port}"

    def stop(self) -> None:
        """Shut down the proxy server and join its background thread idempotently."""
        with self._lock:
            server = self._server
            thread = self._thread
            self._server = None
            self._thread = None

        if server is not None:
            server.shutdown()
            server.server_close()
        if thread is not None and thread.is_alive():
            thread.join(timeout=5.0)
        with self._in_flight_cond:
            self._in_flight_cond.wait_for(lambda: self._in_flight == 0, timeout=5.0)

    def records(self) -> list[ProxyCallRecord]:
        """Return a snapshot list of all recorded calls."""
        with self._lock:
            return list(self._records)

    def reset_ledger(self) -> None:
        """Clear in-memory call records and retry tracking state."""
        with self._lock:
            self._records.clear()
            self._seq = 0
            self._last_body_hash = None
            self._last_failed = False

    def summary(self, tag: str | None = None) -> ProxySummary:
        """Aggregate totals across recorded calls, optionally filtered by tag."""
        with self._lock:
            items = (
                list(self._records)
                if tag is None
                else [rec for rec in self._records if rec.tag == tag]
            )

        ttfts = [rec.ttft_ms for rec in items if rec.ttft_ms is not None]
        mean_ttft = round(sum(ttfts) / len(ttfts), 3) if ttfts else None
        errors = sum(
            1
            for rec in items
            if (
                rec.error
                or rec.status == 0
                or (
                    rec.status >= 400
                    and not _is_discovery_probe_404(rec.method, rec.path, rec.status)
                )
            )
        )
        return ProxySummary(
            requests=len(items),
            retries=sum(1 for rec in items if rec.is_retry),
            errors=errors,
            prompt_tokens=sum(rec.prompt_tokens for rec in items),
            cached_tokens=sum(rec.cached_tokens for rec in items),
            completion_tokens=sum(rec.completion_tokens for rec in items),
            reasoning_tokens=sum(rec.reasoning_tokens for rec in items),
            mean_ttft_ms=mean_ttft,
            total_elapsed_ms=round(sum(rec.elapsed_ms for rec in items), 3),
        )

    def _record_call(
        self,
        *,
        method: str,
        path: str,
        status: int,
        usage: _UsageAccumulator,
        ttft_ms: float | None,
        elapsed_ms: float,
        is_stream: bool,
        body_hash: str,
        has_retry_header: bool,
        error: str,
    ) -> ProxyCallRecord:
        failed = bool(error) or (
            (status < 200 or status >= 300)
            and not _is_discovery_probe_404(method, path, status)
        )
        can_match_body_retry = method.upper() == "POST" and body_hash != _EMPTY_BODY_SHA256
        with self._lock:
            self._seq += 1
            is_retry = has_retry_header or (
                can_match_body_retry
                and self._last_failed
                and self._last_body_hash == body_hash
            )
            if can_match_body_retry:
                self._last_body_hash = body_hash
                self._last_failed = failed

            record = ProxyCallRecord(
                seq=self._seq,
                tag=self._active_tag,
                method=method,
                path=path,
                status=status,
                prompt_tokens=usage.prompt_tokens,
                cached_tokens=usage.cached_tokens,
                completion_tokens=usage.completion_tokens,
                reasoning_tokens=usage.reasoning_tokens,
                ttft_ms=ttft_ms,
                elapsed_ms=elapsed_ms,
                is_stream=is_stream,
                is_retry=is_retry,
                error=error,
            )
            self._records.append(record)

            if self._config.log_jsonl_path is not None:
                self._config.log_jsonl_path.parent.mkdir(parents=True, exist_ok=True)
                line = json.dumps(record.to_dict(), ensure_ascii=False) + "\n"
                with self._config.log_jsonl_path.open("a", encoding="utf-8") as fh:
                    fh.write(line)
            return record

    def _record_cassette_entry(
        self,
        *,
        seq: int,
        method: str,
        path: str,
        status: int,
        content_type: str,
        is_stream: bool,
        request_body: bytes,
        response_chunks: list[str],
        usage: _UsageAccumulator,
    ) -> None:
        base_target = self._config.cassette_record_path
        if base_target is None:
            return
        parsed_req: object = {}
        if request_body:
            try:
                parsed_req = json.loads(request_body.decode("utf-8", errors="replace"))
            except ValueError:
                parsed_req = {}
        req_map: Mapping[str, object] = parsed_req if isinstance(parsed_req, Mapping) else {}
        fp = extract_cassette_fingerprint(req_map)
        task_key = str(fp["task_key"])

        with self._lock:
            active_tag = self._active_tag
            turn_key = (active_tag, task_key)
            turn_index = self._cassette_turn_counts.get(turn_key, 0) + 1
            self._cassette_turn_counts[turn_key] = turn_index

            if base_target.suffix.lower() == ".jsonl":
                dest = base_target
            else:
                safe_tag = re.sub(r"[^A-Za-z0-9._-]+", "_", active_tag).strip("._-") or "default"
                dest = base_target / f"{safe_tag}.cassette.jsonl"

            dest.parent.mkdir(parents=True, exist_ok=True)
            entry: dict[str, object] = {
                "schema": 1,
                "seq": seq,
                "tag": active_tag,
                "method": method,
                "path": path,
                "status": status,
                "content_type": content_type,
                "is_stream": is_stream,
                "task_key": task_key,
                "turn_index": turn_index,
                "prompt_sha": fp["prompt_sha"],
                "tools_sha": fp["tools_sha"],
                "message_count": fp["message_count"],
                "model": fp["model"],
                "usage": {
                    "prompt_tokens": usage.prompt_tokens,
                    "cached_tokens": usage.cached_tokens,
                    "completion_tokens": usage.completion_tokens,
                    "reasoning_tokens": usage.reasoning_tokens,
                },
                "response_chunks": list(response_chunks),
            }
            with dest.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(entry, ensure_ascii=False) + "\n")


def main(argv: list[str] | None = None) -> int:
    """Run a standalone MeteringProxy server for Docker or peer harness routing."""
    parser = argparse.ArgumentParser(
        description="Metering HTTP/SSE reverse proxy for local model endpoints"
    )
    parser.add_argument("--listen-host", default="0.0.0.0")
    parser.add_argument("--listen-port", type=int, default=18080)
    parser.add_argument("--upstream-host", default="127.0.0.1")
    parser.add_argument("--upstream-port", type=int, default=8080)
    parser.add_argument("--upstream-scheme", choices=("http", "https"), default="http")
    parser.add_argument("--log-jsonl", default="")
    parser.add_argument("--record-cassette", default="")
    parser.add_argument("--tag", default="")
    parser.add_argument("--temperature", type=float, default=None)
    parser.add_argument("--top-p", type=float, default=None)
    parser.add_argument("--max-tokens", type=int, default=None)
    parser.add_argument("--seed", type=int, default=None)
    args = parser.parse_args(argv)

    sampling: dict[str, object] = {}
    if args.temperature is not None:
        sampling["temperature"] = args.temperature
    if args.top_p is not None:
        sampling["top_p"] = args.top_p
    if args.max_tokens is not None:
        sampling["max_tokens"] = args.max_tokens
    if args.seed is not None:
        sampling["seed"] = args.seed

    cfg = ProxyConfig(
        listen_host=str(args.listen_host),
        listen_port=int(args.listen_port),
        upstream_host=str(args.upstream_host),
        upstream_port=int(args.upstream_port),
        upstream_scheme=str(args.upstream_scheme),
        enforce_sampling=sampling or None,
        log_jsonl_path=Path(args.log_jsonl) if args.log_jsonl else None,
        cassette_record_path=Path(args.record_cassette) if args.record_cassette else None,
        tag=str(args.tag),
    )

    proxy = MeteringProxy(cfg)
    listen_url = proxy.start()
    print(
        f"[metering_proxy] listening on {listen_url} -> "
        f"{cfg.upstream_scheme}://{cfg.upstream_host}:{cfg.upstream_port}",
        flush=True,
    )
    try:
        while True:
            time.sleep(0.5)
    except KeyboardInterrupt:
        return 0
    finally:
        proxy.stop()


if __name__ == "__main__":
    sys.exit(main())
