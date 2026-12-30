"""Bounded disk WAL deferral, transcript helpers, and shared-KV endpoint guards for memory extraction."""

from __future__ import annotations

import json
import os
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from penna.config.defaults import float_constant
from penna.context.memory.store import (
    PENDING_EXTRACT_WAL_NAME,
    ConsolidationState,
    FileMemoryStore,
    MemoryConflictError,
    MemorySafetyError,
    PathTraversalError,
    file_sha256,
    is_safe_memory_root,
    iter_topic_files,
    memory_target,
    save_consolidation_state,
    validate_memory_path,
    write_memory_checked,
)
from penna.model.client import unwrap_model_endpoint
from penna.model.dialect import dialect_kv_isolated
from penna.model.pool import ModelPool, NoModelConfiguredError
from penna.utils.file_lock import file_lock
from penna.utils.json_text import loads_untrusted
from penna.utils.temp_files import write_atomic

if TYPE_CHECKING:
    from penna.model.client import ModelClient
    from penna.model.endpoint import SlotReservation

MAX_TRANSCRIPT_CHARS = 12_000
PENDING_EXTRACT_WAL_MAX_ENTRIES = 20
PENDING_EXTRACT_WAL_MAX_BYTES = 64 * 1024
EXTERNAL_TAINT_TOOLS = frozenset({"WebFetch", "WebSearch", "Browser", "ListMcpResources", "ReadMcpResource"})
DEFER_ON_PRE_COMPACT_REASONS = frozenset({
    "deferred_shared_kv",
    "single_slot_limited",
    "no_route",
    "all_busy",
    "timeout",
    "no_free_slot",
    "no_model",
    "context_too_small",
})


def message_text(msg: Mapping[str, object]) -> str:
    """Extract stripped plain text content from a chat message dict."""
    content = msg.get("content")
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts = [str(p.get("text") or "") for p in content if isinstance(p, dict) and p.get("type") == "text"]
        return "\n".join(x for x in parts if x).strip()
    return ""


def count_user_turns(messages: Sequence[Mapping[str, object]]) -> int:
    """Count non-empty user messages in a sequence."""
    return sum(1 for m in messages if str(m.get("role") or "") == "user" and bool(message_text(m)))


def is_external_tool_name(name: str) -> bool:
    """Return True for external web/browser/MCP tools whose outputs carry prompt-injection risk."""
    return name in EXTERNAL_TAINT_TOOLS or name.startswith("mcp__")


def has_external_context_taint(messages: Sequence[Mapping[str, object]]) -> bool:
    """Return True if any message in the slice invoked or received output from external untrusted tools."""
    for msg in messages:
        role = str(msg.get("role") or "")
        if role == "tool":
            if is_external_tool_name(str(msg.get("name") or "")):
                return True
        elif role == "assistant":
            calls = msg.get("tool_calls")
            if isinstance(calls, list):
                for call in calls:
                    if not isinstance(call, dict):
                        continue
                    fn = call.get("function")
                    name = str(fn.get("name") if isinstance(fn, dict) else call.get("name") or "")
                    if is_external_tool_name(name):
                        return True
    return False


def flatten_transcript(messages: Sequence[Mapping[str, object]], max_chars: int = MAX_TRANSCRIPT_CHARS) -> str:
    """Render user/assistant entries keeping the most recent tail within max_chars in chronological order."""
    entries: list[str] = []
    for msg in messages:
        role = str(msg.get("role") or "")
        if role not in ("user", "assistant"):
            continue
        text = message_text(msg)
        if not text:
            continue
        entries.append(f"[{role}]\n{text[:2000]}")
    if not entries:
        return ""
    kept_rev: list[str] = []
    total = 0
    for entry in reversed(entries):
        cost = len(entry) + (2 if kept_rev else 0)
        if total + cost > max_chars:
            if not kept_rev:
                kept_rev.append(entry[-max_chars:])
            else:
                remaining = max_chars - total - 2
                if remaining > 64:
                    kept_rev.append(entry[-remaining:])
            break
        kept_rev.append(entry)
        total += cost
    kept_rev.reverse()
    return "\n\n".join(kept_rev)


def lead_wrote_memory(
    messages: Sequence[Mapping[str, object]],
    store: FileMemoryStore,
    *,
    workdir: Path | None = None,
) -> bool:
    """Return True if the lead model called Write or Edit targeting a file inside `store.root`."""
    base = workdir if workdir is not None else store.root
    for msg in messages:
        if str(msg.get("role") or "") != "assistant":
            continue
        calls = msg.get("tool_calls")
        if not isinstance(calls, list):
            continue
        for call in calls:
            if not isinstance(call, dict):
                continue
            fn = call.get("function")
            if isinstance(fn, dict):
                name = str(fn.get("name") or "")
                raw_args: object = fn.get("arguments")
            else:
                name = str(call.get("name") or "")
                raw_args = call.get("arguments")
            if name not in ("Write", "Edit"):
                continue
            parsed_args: dict[str, object] | None = None
            if isinstance(raw_args, dict):
                parsed_args = raw_args
            elif isinstance(raw_args, str) and raw_args.strip():
                try:
                    loaded = loads_untrusted(raw_args)
                except ValueError:
                    loaded = None
                if isinstance(loaded, dict):
                    parsed_args = loaded
            if parsed_args is None:
                continue
            fp = parsed_args.get("file_path")
            if not isinstance(fp, str) or not fp.strip():
                continue
            try:
                if memory_target(fp, base, store.root) is not None:
                    return True
            except PathTraversalError:
                continue
    return False


def shares_unsafe_lead_kv(
    pool: ModelPool | None,
    candidate_model: ModelClient | None,
    reservation: SlotReservation | None = None,
) -> bool:
    """Return True when `candidate_model` runs on Lead's non-isolated local KV endpoint."""
    if pool is None or candidate_model is None:
        return False
    lead_model: ModelClient | None = None
    if hasattr(pool, "lead_node_name") and hasattr(pool, "models"):
        lead_name = str(pool.lead_node_name() or "")
        if lead_name:
            lead_model = pool.models.get(lead_name)
    if lead_model is None and hasattr(pool, "for_role"):
        try:
            lead_model = pool.for_role("lead")
        except (NoModelConfiguredError, KeyError, AttributeError, RuntimeError):
            lead_model = None
    lead_ep = (pool.lead_endpoint() if hasattr(pool, "lead_endpoint") else None) or unwrap_model_endpoint(lead_model)
    cand_ep = (reservation.endpoint if reservation is not None else None) or unwrap_model_endpoint(candidate_model)
    shares = (lead_ep is not None and cand_ep is lead_ep) or (
        lead_model is not None and hasattr(pool, "shares_server") and pool.shares_server(candidate_model, lead_model)
    )
    if not shares:
        return False
    return not dialect_kv_isolated(lead_model, lead_ep)


def _compact_wal_messages(slice_messages: Sequence[Mapping[str, object]]) -> list[dict[str, str]]:
    items: list[dict[str, str]] = []
    for msg in slice_messages:
        role = str(msg.get("role") or "")
        if role not in ("user", "assistant"):
            continue
        text = message_text(msg)
        if not text:
            continue
        items.append({"role": role, "content": text[:2000]})
    if not items:
        return []
    kept_rev: list[dict[str, str]] = []
    total = 0
    for entry in reversed(items):
        cost = len(entry["content"]) + 16
        if total + cost > MAX_TRANSCRIPT_CHARS:
            if not kept_rev:
                kept_rev.append({"role": entry["role"], "content": entry["content"][-MAX_TRANSCRIPT_CHARS:]})
            break
        kept_rev.append(entry)
        total += cost
    kept_rev.reverse()
    return kept_rev


def _encode_wal_line(messages: Sequence[Mapping[str, str]], *, ts: float | None = None) -> bytes:
    stamp = time.time() if ts is None else ts
    msgs = [dict(m) for m in messages]
    payload = json.dumps({"ts": stamp, "messages": msgs}, ensure_ascii=False).encode("utf-8") + b"\n"
    while len(payload) > PENDING_EXTRACT_WAL_MAX_BYTES and len(msgs) > 1:
        msgs.pop(0)
        payload = json.dumps({"ts": stamp, "messages": msgs}, ensure_ascii=False).encode("utf-8") + b"\n"
    if len(payload) > PENDING_EXTRACT_WAL_MAX_BYTES and msgs:
        excess = len(payload) - PENDING_EXTRACT_WAL_MAX_BYTES + 128
        txt = msgs[0]["content"]
        msgs[0]["content"] = txt[max(0, len(txt) - max(256, len(txt) - excess)):]
        payload = json.dumps({"ts": stamp, "messages": msgs}, ensure_ascii=False).encode("utf-8") + b"\n"
    return payload


def defer_pre_compact_wal(
    store: FileMemoryStore,
    slice_messages: Sequence[Mapping[str, object]],
    *,
    skip_external_taint: bool = True,
    workdir: Path | None = None,
) -> bool:
    """Persist an unextracted pre_compact transcript slice to bounded disk WAL `.pending_extract.jsonl`."""
    if store.scope != "project" or not is_safe_memory_root(store, workdir=workdir):
        return False
    if skip_external_taint and has_external_context_taint(slice_messages):
        return False
    compact_msgs = _compact_wal_messages(slice_messages)
    if not compact_msgs:
        return False
    try:
        wal_path = validate_memory_path(store.root / PENDING_EXTRACT_WAL_NAME, store.root)
    except PathTraversalError:
        return False
    existing_lines: list[bytes] = []
    try:
        if wal_path.is_file():
            for raw_ln in wal_path.read_text(encoding="utf-8", errors="replace").splitlines():
                ln = raw_ln.strip()
                if not ln:
                    continue
                try:
                    parsed = loads_untrusted(ln)
                except ValueError:
                    continue
                if isinstance(parsed, dict) and isinstance(parsed.get("messages"), list):
                    existing_lines.append((ln + "\n").encode("utf-8"))
    except OSError:
        existing_lines = []
    lines = [*existing_lines, _encode_wal_line(compact_msgs)]
    while len(lines) > PENDING_EXTRACT_WAL_MAX_ENTRIES:
        lines.pop(0)
    total_bytes = sum(len(x) for x in lines)
    while len(lines) > 1 and total_bytes > PENDING_EXTRACT_WAL_MAX_BYTES:
        total_bytes -= len(lines.pop(0))
    try:
        store.root.mkdir(parents=True, exist_ok=True)
        write_atomic(wal_path, b"".join(lines))
    except OSError:
        return False
    return True


def has_deferred_wal(store: FileMemoryStore, *, workdir: Path | None = None) -> bool:
    """Return True when the safe project memory store has a non-empty `.pending_extract.jsonl`."""
    if store.scope != "project" or not is_safe_memory_root(store, workdir=workdir):
        return False
    try:
        wal_path = validate_memory_path(store.root / PENDING_EXTRACT_WAL_NAME, store.root)
        return wal_path.is_file() and wal_path.stat().st_size > 0
    except (PathTraversalError, OSError):
        return False


def load_deferred_wal(
    store: FileMemoryStore,
    *,
    workdir: Path | None = None,
) -> tuple[Path | None, list[list[dict[str, object]]]]:
    """Read valid pending transcript slices from `<store.root>/.pending_extract.jsonl`."""
    if store.scope != "project" or not is_safe_memory_root(store, workdir=workdir):
        return None, []
    try:
        wal_path = validate_memory_path(store.root / PENDING_EXTRACT_WAL_NAME, store.root)
        if not wal_path.is_file():
            return wal_path, []
        raw_lines = wal_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except (PathTraversalError, OSError):
        return None, []
    entries: list[list[dict[str, object]]] = []
    for raw_ln in raw_lines:
        ln = raw_ln.strip()
        if not ln:
            continue
        try:
            parsed = loads_untrusted(ln)
        except ValueError:
            continue
        if not isinstance(parsed, dict):
            continue
        raw_msgs = parsed.get("messages")
        if not isinstance(raw_msgs, list):
            continue
        cleaned: list[dict[str, object]] = [
            {str(k): v for k, v in m.items()} for m in raw_msgs if isinstance(m, dict)
        ]
        if cleaned:
            entries.append(cleaned)
    return wal_path, entries


def write_deferred_wal(wal_path: Path, entries: Sequence[Sequence[Mapping[str, object]]]) -> None:
    """Rewrite remaining WAL entries atomically or remove `.pending_extract.jsonl` when empty."""
    if not entries:
        try:
            wal_path.unlink(missing_ok=True)
        except OSError:
            write_atomic(wal_path, b"")
        return
    lines: list[bytes] = []
    for entry in entries:
        msgs = _compact_wal_messages(entry)
        if msgs:
            lines.append(_encode_wal_line(msgs))
    if not lines:
        try:
            wal_path.unlink(missing_ok=True)
        except OSError:
            write_atomic(wal_path, b"")
        return
    write_atomic(wal_path, b"".join(lines))


def consolidation_lease_seconds(timeout_s: float | None = None) -> float:
    """Compute cross-process consolidation lease duration."""
    base = float(timeout_s) if timeout_s is not None else float_constant("MEMORY_EXTRACTION_TIMEOUT_S")
    return max(600.0, base * 2.0)


def _lease_path(store: FileMemoryStore, lock_path: Path) -> Path:
    return validate_memory_path(lock_path.with_name(f"{lock_path.name}.lease"), store.root)


def _read_lock_lease(lease_path: Path) -> dict[str, object]:
    try:
        if not lease_path.is_file():
            return {}
        raw = lease_path.read_text(encoding="utf-8", errors="replace").strip()
        if not raw:
            return {}
        loaded = loads_untrusted(raw)
        return loaded if isinstance(loaded, dict) else {}
    except (OSError, ValueError):
        return {}


def _clear_lock_lease(lease_path: Path) -> None:
    try:
        lease_path.unlink(missing_ok=True)
    except OSError:
        write_atomic(lease_path, b"{}")


def try_claim_consolidation(
    store: FileMemoryStore,
    lock_path: Path,
    lease_s: float,
    should_run: Callable[[], bool],
) -> tuple[str, str]:
    """Briefly acquire the OS lock to check thresholds and write an expiring lease."""
    try:
        lease_path = _lease_path(store, lock_path)
        with file_lock(lock_path, -1.0):
            if not should_run():
                return "", "below_threshold"
            existing = _read_lock_lease(lease_path)
            expires_at = existing.get("expires_at")
            if isinstance(expires_at, (int, float)) and not isinstance(expires_at, bool):
                if float(expires_at) > time.time():
                    return "", "locked"
            token = uuid.uuid4().hex
            payload = {"pid": os.getpid(), "token": token, "expires_at": time.time() + lease_s}
            write_atomic(lease_path, json.dumps(payload, ensure_ascii=False).encode("utf-8"))
            return token, ""
    except TimeoutError:
        return "", "locked"
    except (PathTraversalError, OSError):
        return "", "lock_error"


def release_consolidation_claim(
    store: FileMemoryStore,
    lock_path: Path,
    token: str,
    save_state_ts: float | None,
) -> None:
    """Briefly acquire the OS lock to clear our lease token and optionally persist state."""
    try:
        lease_path = _lease_path(store, lock_path)
        with file_lock(lock_path, 5.0):
            existing = _read_lock_lease(lease_path)
            if existing.get("token") == token:
                _clear_lock_lease(lease_path)
            if save_state_ts is not None:
                save_consolidation_state(
                    store,
                    ConsolidationState(last_consolidated_at=save_state_ts, sessions_since_last=0),
                )
    except (PathTraversalError, TimeoutError, OSError):
        pass


def resolve_memory_timeout_s(model: object, explicit_timeout_s: float | None = None) -> float:
    """Resolve effective memory LLM call timeout: explicit override, else max(MEMORY_EXTRACTION_TIMEOUT_S, model.timeout_s)."""
    if explicit_timeout_s is not None:
        return float(explicit_timeout_s)
    base = float_constant("MEMORY_EXTRACTION_TIMEOUT_S")
    node_timeout = getattr(model, "timeout_s", None)
    if isinstance(node_timeout, (int, float)) and not isinstance(node_timeout, bool) and node_timeout > 0:
        return max(base, float(node_timeout))
    return base


def snapshot_topic_files(store: FileMemoryStore) -> tuple[dict[str, str], dict[str, str]]:
    """Read SHA-256 digests and contents of existing project topics off the event loop."""
    pre_hashes: dict[str, str] = {}
    existing_texts: dict[str, str] = {}
    for rel, md in iter_topic_files(store):
        key = rel.lower()
        try:
            pre_hashes[key] = file_sha256(md)
            existing_texts[key] = md.read_text(encoding="utf-8-sig", errors="replace")
        except OSError:
            continue
    return pre_hashes, existing_texts


def write_candidate_sync(
    store: FileMemoryStore,
    filename: str,
    content: str,
    *,
    expected: str | None,
    reject_existing: bool,
    today: str | None = None,
) -> Literal["written", "conflict", "unsafe", "error"]:
    """Write a memory candidate with optimistic CAS and safety validation."""
    if reject_existing and (store.root / filename).is_file():
        return "conflict"
    try:
        write_memory_checked(
            store, filename, content, expected_sha256=expected, reject_injection=True, today=today, patch_index=True,
        )
    except MemoryConflictError:
        return "conflict"
    except MemorySafetyError:
        return "unsafe"
    except (PathTraversalError, ValueError, OSError):
        return "error"
    return "written"
