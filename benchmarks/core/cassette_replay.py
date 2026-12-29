"""Offline HTTP/SSE cassette replay server with dynamic LCP KV-cache simulation.

Replays LLM interactions recorded by ``MeteringProxy`` (JSONL cassettes) against
a live Penna or peer harness subprocess without touching any GPU or remote API.
On every turn, the server simulates real engine KV-cache prefix matching under
selectable profiles (``strata``, ``single_slot``, ``vllm``) and injects live
simulated ``prompt_tokens`` and ``cached_tokens`` into the replayed response so
harness prefix drift, ``tools[]`` mutations, and rogue auxiliary LLM calls are
caught deterministically offline.
"""

from __future__ import annotations

import json
import re
import threading
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from benchmarks.core.metering_proxy import extract_cassette_fingerprint

__all__ = [
    "VALID_KV_PROFILES",
    "VALID_REPLAY_MODES",
    "CassetteEntry",
    "CassetteReplayConfig",
    "CassetteReplayServer",
    "ReplayStats",
    "load_cassette_entries",
]

VALID_KV_PROFILES: tuple[str, ...] = ("strata", "single_slot", "vllm")
VALID_REPLAY_MODES: tuple[str, ...] = ("strict", "sequential")

_TOKEN_RE = re.compile(r"\w+|[^\w\s]|\s+")
_TEMPLATE_HEADER: tuple[str, ...] = ("<|im_start|>", "system", "\n", "template_v1", "<|im_sep|>")


@dataclass(frozen=True)
class CassetteEntry:
    """Single recorded HTTP/SSE model interaction loaded from a JSONL cassette."""

    seq: int
    tag: str
    method: str
    path: str
    status: int
    content_type: str
    is_stream: bool
    task_key: str
    turn_index: int
    prompt_sha: str
    tools_sha: str
    message_count: int
    model: str
    recorded_prompt_tokens: int
    recorded_cached_tokens: int
    recorded_completion_tokens: int
    response_chunks: tuple[str, ...]


@dataclass(frozen=True)
class CassetteReplayConfig:
    """Configuration for an offline CassetteReplayServer instance."""

    cassette_path: Path
    kv_profile: str = "strata"
    mode: str = "strict"
    model_override: str = ""
    n_ctx: int = 65_536
    tag: str = ""

    def __post_init__(self) -> None:
        if self.kv_profile not in VALID_KV_PROFILES:
            raise ValueError(
                f"kv_profile must be one of {VALID_KV_PROFILES}, got {self.kv_profile!r}"
            )
        if self.mode not in VALID_REPLAY_MODES:
            raise ValueError(
                f"mode must be one of {VALID_REPLAY_MODES}, got {self.mode!r}"
            )
        if self.n_ctx <= 0:
            raise ValueError(f"n_ctx must be > 0, got {self.n_ctx}")


@dataclass(frozen=True)
class ReplayStats:
    """Live telemetry accumulated by CassetteReplayServer across requests."""

    requests: int
    matched: int
    mismatches: int
    prompt_drifts: int
    tools_drifts: int
    simulated_prompt_tokens: int
    simulated_cached_tokens: int
    evictions: int


def _safe_int(val: object, default: int = 0) -> int:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return default
    return int(val)


def load_cassette_entries(path: Path) -> list[CassetteEntry]:
    """Load schema-1 cassette entries from a single JSONL file or directory of JSONL files."""
    resolved = path.resolve()
    files: list[Path] = []
    if resolved.is_file():
        files = [resolved]
    elif resolved.is_dir():
        files = sorted(p for p in resolved.glob("*.jsonl") if p.is_file())
    else:
        raise FileNotFoundError(f"Cassette path not found: {path}")

    entries: list[CassetteEntry] = []
    for fpath in files:
        for line_no, raw_line in enumerate(
            fpath.read_text(encoding="utf-8").splitlines(), start=1
        ):
            line = raw_line.strip()
            if not line:
                continue
            try:
                parsed: object = json.loads(line)
            except ValueError as exc:
                raise ValueError(f"Invalid JSON in cassette {fpath}:{line_no}: {exc}") from exc
            if not isinstance(parsed, Mapping):
                raise ValueError(f"Cassette row must be a JSON object ({fpath}:{line_no})")
            if parsed.get("schema") != 1:
                raise ValueError(
                    f"Unsupported cassette schema {parsed.get('schema')!r} ({fpath}:{line_no})"
                )
            raw_chunks = parsed.get("response_chunks")
            chunks = (
                tuple(str(c) for c in raw_chunks)
                if isinstance(raw_chunks, list)
                else ()
            )
            usage_raw = parsed.get("usage")
            usage = usage_raw if isinstance(usage_raw, Mapping) else {}
            entries.append(
                CassetteEntry(
                    seq=_safe_int(parsed.get("seq")),
                    tag=str(parsed.get("tag") or ""),
                    method=str(parsed.get("method") or "POST"),
                    path=str(parsed.get("path") or "/v1/chat/completions"),
                    status=_safe_int(parsed.get("status"), 200),
                    content_type=str(parsed.get("content_type") or ""),
                    is_stream=bool(parsed.get("is_stream")),
                    task_key=str(parsed.get("task_key") or ""),
                    turn_index=max(1, _safe_int(parsed.get("turn_index"), 1)),
                    prompt_sha=str(parsed.get("prompt_sha") or ""),
                    tools_sha=str(parsed.get("tools_sha") or ""),
                    message_count=_safe_int(parsed.get("message_count")),
                    model=str(parsed.get("model") or ""),
                    recorded_prompt_tokens=_safe_int(usage.get("prompt_tokens")),
                    recorded_cached_tokens=_safe_int(usage.get("cached_tokens")),
                    recorded_completion_tokens=_safe_int(usage.get("completion_tokens")),
                    response_chunks=chunks,
                )
            )

    if not entries:
        raise ValueError(f"No cassette entries found in: {path}")
    return entries


def _common_prefix_len(a: Sequence[str], b: Sequence[str]) -> int:
    limit = min(len(a), len(b))
    idx = 0
    while idx < limit and a[idx] == b[idx]:
        idx += 1
    return idx


def _normalize_message_for_kv(msg: Mapping[str, object]) -> dict[str, object]:
    """Canonicalize a chat message so assistant turns match across SSE delta and next-turn echo."""
    role = str(msg.get("role") or "")
    out: dict[str, object] = {"role": role}
    content = msg.get("content")
    if content is not None and content != "":
        out["content"] = content
    if role == "tool":
        if msg.get("tool_call_id") is not None:
            out["tool_call_id"] = str(msg.get("tool_call_id"))
        if msg.get("name") is not None:
            out["name"] = str(msg.get("name"))
    raw_tcs = msg.get("tool_calls")
    if isinstance(raw_tcs, list) and raw_tcs:
        norm_tcs: list[dict[str, object]] = []
        for tc in raw_tcs:
            if not isinstance(tc, Mapping):
                continue
            fn_raw = tc.get("function")
            fn = fn_raw if isinstance(fn_raw, Mapping) else {}
            norm_tcs.append(
                {
                    "id": str(tc.get("id") or ""),
                    "name": str(fn.get("name") or ""),
                    "arguments": str(fn.get("arguments") or ""),
                }
            )
        if norm_tcs:
            out["tool_calls"] = norm_tcs
    return out


def _tokenize_message(msg: Mapping[str, object]) -> list[str]:
    norm = _normalize_message_for_kv(msg)
    return ["<|msg|>", *_TOKEN_RE.findall(json.dumps(norm, sort_keys=True, ensure_ascii=False))]


def _tokenize_request(tools: Sequence[object], messages: Sequence[object]) -> list[str]:
    tokens: list[str] = list(_TEMPLATE_HEADER)
    tokens.append("<|tools|>")
    tokens.extend(
        _TOKEN_RE.findall(json.dumps(list(tools), sort_keys=True, ensure_ascii=False))
    )
    for msg in messages:
        if isinstance(msg, Mapping):
            tokens.extend(_tokenize_message(msg))
    return tokens


def _parse_sse_events(chunks: Sequence[str]) -> list[dict[str, object]]:
    """Extract parsed JSON data objects from recorded SSE chunks, omitting [DONE]."""
    raw = "".join(chunks)
    events: list[dict[str, object]] = []
    for line in raw.splitlines():
        stripped = line.strip()
        if not stripped.startswith("data:"):
            continue
        payload = stripped[5:].strip()
        if not payload or payload == "[DONE]":
            continue
        try:
            obj: object = json.loads(payload)
        except ValueError:
            continue
        if isinstance(obj, dict):
            events.append(obj)
    return events


def _reconstruct_assistant_message_from_sse(events: Sequence[Mapping[str, object]]) -> dict[str, object]:
    """Rebuild canonical assistant message from recorded OpenAI SSE delta chunks."""
    content_parts: list[str] = []
    tool_calls_by_idx: dict[int, dict[str, str]] = {}

    for ev in events:
        choices = ev.get("choices")
        if not isinstance(choices, list):
            continue
        for ch in choices:
            if not isinstance(ch, Mapping):
                continue
            delta = ch.get("delta")
            if not isinstance(delta, Mapping):
                continue
            text = delta.get("content")
            if isinstance(text, str) and text:
                content_parts.append(text)
            raw_tcs = delta.get("tool_calls")
            if isinstance(raw_tcs, list):
                for tc in raw_tcs:
                    if not isinstance(tc, Mapping):
                        continue
                    idx = _safe_int(tc.get("index"), 0)
                    slot = tool_calls_by_idx.setdefault(
                        idx, {"id": "", "name": "", "arguments": ""}
                    )
                    if isinstance(tc.get("id"), str) and tc["id"]:
                        slot["id"] = str(tc["id"])
                    fn = tc.get("function")
                    if isinstance(fn, Mapping):
                        if isinstance(fn.get("name"), str) and fn["name"]:
                            slot["name"] += str(fn["name"])
                        if isinstance(fn.get("arguments"), str) and fn["arguments"]:
                            slot["arguments"] += str(fn["arguments"])

    msg: dict[str, object] = {"role": "assistant"}
    joined_content = "".join(content_parts)
    if joined_content:
        msg["content"] = joined_content
    if tool_calls_by_idx:
        msg["tool_calls"] = [
            {
                "id": tool_calls_by_idx[idx]["id"],
                "type": "function",
                "function": {
                    "name": tool_calls_by_idx[idx]["name"],
                    "arguments": tool_calls_by_idx[idx]["arguments"],
                },
            }
            for idx in sorted(tool_calls_by_idx)
        ]
    return msg


def _reconstruct_assistant_message_from_json(payload: Mapping[str, object]) -> dict[str, object]:
    """Extract assistant message from a non-streaming Chat Completions JSON response."""
    choices = payload.get("choices")
    if isinstance(choices, list) and choices:
        first = choices[0]
        if isinstance(first, Mapping):
            msg = first.get("message")
            if isinstance(msg, Mapping):
                return dict(msg)
    return {"role": "assistant"}


class _ProfileKvSimulator:
    """Thread-safe LCP KV-cache simulator modeling strata, single_slot, and vllm profiles."""

    def __init__(self, *, kv_profile: str) -> None:
        self.kv_profile = kv_profile
        self.kv_slots = 8 if kv_profile == "vllm" else 1
        self._lock = threading.Lock()
        self._slot_tokens: list[list[str]] = [[] for _ in range(self.kv_slots)]
        self._slot_task_keys: list[str] = ["" for _ in range(self.kv_slots)]
        self._slot_last_used: list[int] = [0] * self.kv_slots
        self._tick = 0
        self.evictions = 0

    def lookup_and_update(
        self,
        *,
        task_key: str,
        in_tokens: list[str],
        assistant_tokens: list[str],
    ) -> tuple[int, int, int]:
        """Compute LCP cached tokens and store full post-turn sequence in the chosen KV slot."""
        with self._lock:
            prefixes = [_common_prefix_len(slot, in_tokens) for slot in self._slot_tokens]
            chosen = max(
                range(self.kv_slots),
                key=lambda idx: (prefixes[idx], -self._slot_last_used[idx], -idx),
            )
            cached = min(prefixes[chosen], len(in_tokens))
            prev_task_key = self._slot_task_keys[chosen]
            if prev_task_key and prev_task_key != task_key:
                self.evictions += 1

            self._tick += 1
            self._slot_tokens[chosen] = [*in_tokens, *assistant_tokens]
            self._slot_task_keys[chosen] = task_key
            self._slot_last_used[chosen] = self._tick

            prompt_tokens = max(1, len(in_tokens))
            completion_tokens = max(1, len(assistant_tokens))
            return prompt_tokens, min(cached, prompt_tokens), completion_tokens


class CassetteReplayServer:
    """In-process HTTP/SSE replay server backed by recorded MeteringProxy cassettes."""

    def __init__(self, config: CassetteReplayConfig) -> None:
        self._config = config
        self._entries = load_cassette_entries(config.cassette_path)
        self._kv_sim = _ProfileKvSimulator(kv_profile=config.kv_profile)
        self._lock = threading.Lock()
        self._active_tag = config.tag
        self._turn_counters: dict[tuple[str, str], int] = {}
        self._seq_cursor = 0
        self._requests = 0
        self._matched = 0
        self._mismatches = 0
        self._prompt_drifts = 0
        self._tools_drifts = 0
        self._sim_prompt_tokens = 0
        self._sim_cached_tokens = 0
        self._httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.base_url = ""

        # Index recorded entries by (tag, task_key, turn_index) and fallback (task_key, turn_index).
        # When turn_index == 1 reappears (e.g. --resume appending a new run after an interrupted
        # attempt), clear all prior turns for that task so stale attempts and ghost tail turns vanish.
        tagged_runs: dict[tuple[str, str], dict[int, CassetteEntry]] = {}
        untagged_runs: dict[str, dict[int, CassetteEntry]] = {}
        for entry in self._entries:
            tagged_task = (entry.tag, entry.task_key)
            if entry.turn_index == 1 or tagged_task not in tagged_runs:
                tagged_runs[tagged_task] = {}
            tagged_runs[tagged_task][entry.turn_index] = entry

            if entry.turn_index == 1 or entry.task_key not in untagged_runs:
                untagged_runs[entry.task_key] = {}
            untagged_runs[entry.task_key][entry.turn_index] = entry

        self._tagged_task_keys: frozenset[tuple[str, str]] = frozenset(tagged_runs)
        self._by_tagged_key: dict[tuple[str, str, int], CassetteEntry] = {
            (tag, tk, turn_idx): ent
            for (tag, tk), turns in tagged_runs.items()
            for turn_idx, ent in turns.items()
        }
        self._by_key: dict[tuple[str, int], CassetteEntry] = {
            (tk, turn_idx): ent
            for tk, turns in untagged_runs.items()
            for turn_idx, ent in turns.items()
        }
        winning_entry_ids = {
            id(ent) for turns in tagged_runs.values() for ent in turns.values()
        }
        self._seq_entries: list[CassetteEntry] = [
            ent for ent in self._entries if id(ent) in winning_entry_ids
        ]

        first_model = next(
            (e.model for e in self._seq_entries if e.model),
            "cassette-replay-model",
        )
        self.model = config.model_override or first_model

    @property
    def config(self) -> CassetteReplayConfig:
        """Return immutable replay configuration."""
        return self._config

    def set_tag(self, tag: str) -> None:
        """Scope lookups to entries recorded under a specific harness tag."""
        with self._lock:
            self._active_tag = str(tag)

    def stats(self) -> ReplayStats:
        """Return a thread-safe snapshot of replay match, drift, and KV metrics."""
        with self._lock:
            return ReplayStats(
                requests=self._requests,
                matched=self._matched,
                mismatches=self._mismatches,
                prompt_drifts=self._prompt_drifts,
                tools_drifts=self._tools_drifts,
                simulated_prompt_tokens=self._sim_prompt_tokens,
                simulated_cached_tokens=self._sim_cached_tokens,
                evictions=self._kv_sim.evictions,
            )

    def _match_entry(
        self,
        *,
        task_key: str,
        prompt_sha: str,
        tools_sha: str,
    ) -> tuple[CassetteEntry | None, str]:
        with self._lock:
            self._requests += 1
            active_tag = self._active_tag
            turn_index = self._turn_counters.get((active_tag, task_key), 0) + 1
            self._turn_counters[(active_tag, task_key)] = turn_index

            entry: CassetteEntry | None = None
            if active_tag:
                if (active_tag, task_key) in self._tagged_task_keys:
                    entry = self._by_tagged_key.get((active_tag, task_key, turn_index))
                else:
                    entry = self._by_key.get((task_key, turn_index))
            else:
                entry = self._by_key.get((task_key, turn_index))

            if entry is None and self._config.mode == "sequential":
                while self._seq_cursor < len(self._seq_entries):
                    cand = self._seq_entries[self._seq_cursor]
                    self._seq_cursor += 1
                    if not active_tag or not cand.tag or cand.tag == active_tag:
                        entry = cand
                        break

            if entry is None:
                self._mismatches += 1
                return (
                    None,
                    f"No recorded cassette entry for tag={active_tag!r} "
                    f"task_key={task_key[:12]} turn={turn_index} "
                    f"(mode={self._config.mode}; unexpected extra or auxiliary LLM call)",
                )

            self._matched += 1
            if entry.prompt_sha and prompt_sha != entry.prompt_sha:
                self._prompt_drifts += 1
            if entry.tools_sha and tools_sha != entry.tools_sha:
                self._tools_drifts += 1
            return entry, ""

    def _record_kv_usage(self, prompt_tokens: int, cached_tokens: int) -> None:
        with self._lock:
            self._sim_prompt_tokens += prompt_tokens
            self._sim_cached_tokens += cached_tokens

    def _owned_by(self) -> str:
        if self._config.kv_profile == "strata":
            return "strata"
        if self._config.kv_profile == "vllm":
            return "vllm"
        return "llamacpp"

    def _props_total_slots(self) -> int | None:
        if self._config.kv_profile == "strata":
            return 4
        if self._config.kv_profile == "single_slot":
            return 1
        return None

    def _make_handler(self) -> type[BaseHTTPRequestHandler]:
        owner = self

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                pass

            def _send_json(self, status: int, payload: Mapping[str, object]) -> None:
                data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self) -> None:
                path = self.path.split("?", 1)[0].rstrip("/")
                if path in ("/v1/models", "/models"):
                    self._send_json(
                        200,
                        {
                            "object": "list",
                            "data": [
                                {
                                    "id": owner.model,
                                    "object": "model",
                                    "owned_by": owner._owned_by(),
                                    "max_model_len": owner.config.n_ctx,
                                }
                            ],
                        },
                    )
                    return
                if path == "/props":
                    slots = owner._props_total_slots()
                    if slots is None:
                        self._send_json(404, {"error": {"message": "not found"}})
                        return
                    self._send_json(
                        200,
                        {
                            "total_slots": slots,
                            "default_generation_settings": {"n_ctx": owner.config.n_ctx},
                        },
                    )
                    return
                self._send_json(404, {"error": {"message": "not found"}})

            def do_POST(self) -> None:
                raw_len = self.headers.get("Content-Length")
                try:
                    length = int(raw_len.strip()) if raw_len else 0
                except ValueError:
                    length = 0
                raw = self.rfile.read(length) if length > 0 else b""
                try:
                    parsed: object = json.loads(raw.decode("utf-8")) if raw else {}
                except ValueError:
                    parsed = {}
                body: Mapping[str, object] = parsed if isinstance(parsed, Mapping) else {}

                clean_path = self.path.split("?", 1)[0].rstrip("/")
                if not any(
                    clean_path.endswith(suffix)
                    for suffix in ("/chat/completions", "/responses", "/messages")
                ):
                    self._send_json(404, {"error": {"message": "not found"}})
                    return

                fp = extract_cassette_fingerprint(body)
                task_key = str(fp["task_key"])
                prompt_sha = str(fp["prompt_sha"])
                tools_sha = str(fp["tools_sha"])

                raw_tools = body.get("tools")
                tools = raw_tools if isinstance(raw_tools, list) else []
                raw_messages = body.get("messages")
                messages = raw_messages if isinstance(raw_messages, list) else []
                in_tokens = _tokenize_request(tools, messages)

                entry, err_msg = owner._match_entry(
                    task_key=task_key,
                    prompt_sha=prompt_sha,
                    tools_sha=tools_sha,
                )
                if entry is None:
                    # Even on mismatch, advance KV simulator so rogue calls register eviction
                    owner._kv_sim.lookup_and_update(
                        task_key=task_key,
                        in_tokens=in_tokens,
                        assistant_tokens=["<|mismatch|>"],
                    )
                    self._send_json(
                        409,
                        {
                            "error": {
                                "type": "cassette_mismatch",
                                "message": err_msg,
                            }
                        },
                    )
                    return

                if entry.is_stream:
                    sse_events = _parse_sse_events(entry.response_chunks)
                    asst_msg = _reconstruct_assistant_message_from_sse(sse_events)
                    asst_tokens = _tokenize_message(asst_msg)
                    p_tok, c_tok, comp_tok = owner._kv_sim.lookup_and_update(
                        task_key=task_key,
                        in_tokens=in_tokens,
                        assistant_tokens=asst_tokens,
                    )
                    owner._record_kv_usage(p_tok, c_tok)
                    usage_obj: dict[str, object] = {
                        "prompt_tokens": p_tok,
                        "completion_tokens": comp_tok,
                        "total_tokens": p_tok + comp_tok,
                        "prompt_tokens_details": {"cached_tokens": c_tok},
                    }
                    self.send_response(entry.status)
                    self.send_header(
                        "Content-Type",
                        entry.content_type or "text/event-stream; charset=utf-8",
                    )
                    self.send_header("Cache-Control", "no-cache")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    base_meta: dict[str, object] = {
                        "id": f"chatcmpl-cassette-{entry.seq}",
                        "object": "chat.completion.chunk",
                        "created": 1700000000,
                        "model": owner.model,
                    }
                    try:
                        for ev in sse_events:
                            ev_out = dict(ev)
                            ev_out["model"] = owner.model
                            choices = ev_out.get("choices")
                            if "usage" in ev_out and (not isinstance(choices, list) or not choices):
                                continue
                            if "usage" in ev_out:
                                ev_out.pop("usage", None)
                            self.wfile.write(
                                f"data: {json.dumps(ev_out, ensure_ascii=False)}\n\n".encode("utf-8")
                            )
                            self.wfile.flush()
                        usage_chunk = {**base_meta, "choices": [], "usage": usage_obj}
                        self.wfile.write(
                            f"data: {json.dumps(usage_chunk, ensure_ascii=False)}\n\n".encode("utf-8")
                        )
                        self.wfile.write(b"data: [DONE]\n\n")
                        self.wfile.flush()
                    except (BrokenPipeError, ConnectionError):
                        pass
                    return

                # Non-streaming JSON response
                joined = "".join(entry.response_chunks)
                try:
                    resp_obj: object = json.loads(joined) if joined else {}
                except ValueError:
                    resp_obj = {}
                resp_dict: dict[str, object] = (
                    dict(resp_obj) if isinstance(resp_obj, Mapping) else {}
                )
                asst_msg = _reconstruct_assistant_message_from_json(resp_dict)
                asst_tokens = _tokenize_message(asst_msg)
                p_tok, c_tok, comp_tok = owner._kv_sim.lookup_and_update(
                    task_key=task_key,
                    in_tokens=in_tokens,
                    assistant_tokens=asst_tokens,
                )
                owner._record_kv_usage(p_tok, c_tok)
                resp_dict["model"] = owner.model
                resp_dict["usage"] = {
                    "prompt_tokens": p_tok,
                    "completion_tokens": comp_tok,
                    "total_tokens": p_tok + comp_tok,
                    "prompt_tokens_details": {"cached_tokens": c_tok},
                }
                self._send_json(entry.status, resp_dict)

        return _Handler

    def start(self) -> str:
        """Start the replay server on localhost ephemeral port and return its ``/v1`` base URL."""
        with self._lock:
            if self._httpd is not None:
                return self.base_url
            httpd = ThreadingHTTPServer(("127.0.0.1", 0), self._make_handler())
            httpd.daemon_threads = True
            self._httpd = httpd
            self.base_url = f"http://127.0.0.1:{httpd.server_address[1]}/v1"
            thread = threading.Thread(
                target=httpd.serve_forever,
                kwargs={"poll_interval": 0.1},
                name="cassette-replay",
                daemon=True,
            )
            self._thread = thread
            thread.start()
            return self.base_url

    def stop(self) -> None:
        """Shut down the replay server idempotently."""
        with self._lock:
            httpd = self._httpd
            thread = self._thread
            self._httpd = None
            self._thread = None
        if httpd is not None:
            httpd.shutdown()
            httpd.server_close()
        if thread is not None and thread.is_alive():
            thread.join(timeout=5.0)

    def __enter__(self) -> CassetteReplayServer:
        self.start()
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.stop()
