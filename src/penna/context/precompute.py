"""Precompute strategy: write the Summary in the background before the window is full, apply it later with a Swap.

The pieces here are mostly pure functions so they are easy to test:
- Sidecar: one background attempt (a state machine: pending -> ready | failed | discarded; every move goes through
  Sidecar._move).
- SidecarCircuitBreaker: per-prefix-span + cross-span session failure breaker (2 span failures -> 5-turn cooldown;
  3+ cross-span session failures -> exponential backoff 5..40 turns).
- snapshot_boundary, prefix_hash, prefix_span_key: where the Summary stops and checks that covered messages held.
- dynamic_sidecar_timeout_s: per-attempt timeout budget clamp(base + input_tokens / rate * 2.5, 60, 240).
- run_shards: incremental Anchor + Masked Delta Sidecar (capped at 36k input tokens), with single-call Cache-Safe
  Forking reserved for small first-pass deltas below threshold.
- carry-forward of section 6 ("All user messages") from the previous Recovery Header to the next one.
"""

from __future__ import annotations

import asyncio
import enum
import hashlib
import json
import logging
import os
import re
import time
from collections.abc import AsyncIterator, Callable, Coroutine, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from penna.config.defaults import int_constant
from penna.context.compact import (
    ALL_USER_MESSAGES_TAG,
    RECOVERY_HEADER_END,
    SUMMARY_SECTIONS,
    USER_MESSAGE_TAG,
    CompactionConfig,
    clamp_summary_budget,
    clear_old_tool_outputs,
    estimate_text,
    estimate_tokens,
    externalize_tool_call_inputs,
    is_context_overflow,
    is_cut_reason,
    join_instruction,
    precompute_instruction,
    read_summary_reply,
    shrink_for_summary,
    text_quarters,
)
from penna.context.compact_clearing import tool_call_list, without_images
from penna.context.compact_incremental import (
    SIDECAR_COLD_SYSTEM_PROMPT,
    incremental_summary_instruction,
    split_anchored_summary,
)
from penna.utils.async_ops import accepts_kwarg
from penna.utils.attachments import extract_text_from_content
from penna.utils.events import Event
from penna.utils.redact import redact
from penna.utils.temp_files import sibling_temp


class SummaryModel(Protocol):
    """What the summary requests need from a model client (the same shape as penna.model.client.ModelClient)."""
    name: str

    def stream(self, messages: list[dict[str, object]], tools: list[dict[str, object]]) -> AsyncIterator[Event]: ...


UsageFn = Callable[[int, int, int], None]
TimeoutForTokensFn = Callable[[int], float]
SHORTENED_NOTE = "[shortened; the full message is in the Transcript]"
USER_MESSAGES_REBUILT_NOTE = "摘要沒有照格式列出使用者訊息，已改由程式把先前與這段期間的使用者訊息照原文補進去"
MIN_SNAPSHOT_MESSAGES = 2   # fewer messages than this before the Snapshot: nothing worth summarizing
SIDECAR_INCREMENTAL_INPUT_CAP_TOKENS = 36_000
SIDECAR_TIMEOUT_BASE_S = 30.0
SIDECAR_TIMEOUT_RATE_TPS = 500.0
SIDECAR_TIMEOUT_MIN_S = 60.0
SIDECAR_TIMEOUT_MAX_S = 240.0
SIDECAR_BREAKER_FAILURE_THRESHOLD = 2
SIDECAR_BREAKER_COOLDOWN_TURNS = 5


def dynamic_sidecar_timeout_s(
    input_tokens: int,
    *,
    base_s: float = SIDECAR_TIMEOUT_BASE_S,
    rate_tps: float = SIDECAR_TIMEOUT_RATE_TPS,
    min_s: float = SIDECAR_TIMEOUT_MIN_S,
    max_s: float = SIDECAR_TIMEOUT_MAX_S,
) -> float:
    """Per-attempt Sidecar timeout budget: clamp(base + input_tokens / rate * 2.5, 60, 240)."""
    eff_tokens = max(0, input_tokens)
    eff_rate = rate_tps if rate_tps > 0 else SIDECAR_TIMEOUT_RATE_TPS
    raw = base_s + (eff_tokens / eff_rate) * 2.5
    return max(min_s, min(max_s, raw))


@dataclass
class SidecarCircuitBreaker:
    """Per-prefix-span and cross-span session circuit breaker for background Sidecar attempts.

    Two consecutive failures trip a 5-turn cooldown for the current prefix span. Three or more
    consecutive failures across the session (even across prefix-span changes) trip exponential
    session backoff (5 -> 10 -> 20 -> 40 turns) until a healthy Sidecar completion resets it.
    """

    failure_threshold: int = SIDECAR_BREAKER_FAILURE_THRESHOLD
    cooldown_turns: int = SIDECAR_BREAKER_COOLDOWN_TURNS
    prefix_span_key: str = ""
    consecutive_failures: int = 0
    cooldown_remaining: int = 0
    last_error: str = ""
    session_failure_threshold: int = 3
    session_backoff_base: int = SIDECAR_BREAKER_COOLDOWN_TURNS
    session_backoff_max: int = 40
    session_consecutive_failures: int = 0
    session_cooldown_remaining: int = 0

    @property
    def is_open(self) -> bool:
        return self.cooldown_remaining > 0 or self.session_cooldown_remaining > 0

    @property
    def active_cooldown_remaining(self) -> int:
        return max(self.cooldown_remaining, self.session_cooldown_remaining)

    def _reset_span(self, prefix_span_key: str = "") -> None:
        self.prefix_span_key = prefix_span_key
        self.consecutive_failures = 0
        self.cooldown_remaining = 0

    def allow(self, prefix_span_key: str) -> bool:
        """Return True if a background Sidecar may start for `prefix_span_key`."""
        if prefix_span_key != self.prefix_span_key:
            self._reset_span(prefix_span_key)
        return not self.is_open

    def record_failure(self, prefix_span_key: str, error: str = "") -> bool:
        """Record a Sidecar failure for `prefix_span_key`. Returns True when the breaker trips."""
        if prefix_span_key != self.prefix_span_key:
            self._reset_span(prefix_span_key)
        self.last_error = error
        self.consecutive_failures += 1
        self.session_consecutive_failures += 1
        tripped = False
        if self.consecutive_failures >= self.failure_threshold:
            self.cooldown_remaining = self.cooldown_turns
            tripped = True
        if self.session_consecutive_failures >= self.session_failure_threshold:
            exp = self.session_consecutive_failures - self.session_failure_threshold
            self.session_cooldown_remaining = min(
                self.session_backoff_max,
                self.session_backoff_base * (1 << min(exp, 4)),
            )
            tripped = True
        return tripped

    def record_success(self, prefix_span_key: str = "") -> None:
        """Reset both span and session failure/cooldown state after a healthy Sidecar completion."""
        self.reset(prefix_span_key or self.prefix_span_key, include_session=True)

    def advance_turn(self, prefix_span_key: str | None = None) -> None:
        """Tick down one turn of span and session cooldowns."""
        if prefix_span_key is not None and prefix_span_key != self.prefix_span_key:
            self._reset_span(prefix_span_key)
        if self.cooldown_remaining > 0:
            self.cooldown_remaining -= 1
            if self.cooldown_remaining == 0:
                self.consecutive_failures = 0
        if self.session_cooldown_remaining > 0:
            self.session_cooldown_remaining -= 1

    def reset(self, prefix_span_key: str = "", *, include_session: bool | None = None) -> None:
        clear_session = (prefix_span_key == "") if include_session is None else include_session
        self._reset_span(prefix_span_key)
        if clear_session:
            self.session_consecutive_failures = 0
            self.session_cooldown_remaining = 0
            self.last_error = ""


# ---- the Sidecar: one state machine, every transition in one place ---------------------------------------------------

class SidecarState(enum.Enum):
    PENDING = "pending"
    READY = "ready"
    FAILED = "failed"
    DISCARDED = "discarded"


_MOVES: dict[SidecarState, frozenset[SidecarState]] = {
    SidecarState.PENDING: frozenset({SidecarState.READY, SidecarState.FAILED, SidecarState.DISCARDED}),
    SidecarState.READY: frozenset({SidecarState.DISCARDED}),
    SidecarState.FAILED: frozenset({SidecarState.DISCARDED}),
    SidecarState.DISCARDED: frozenset(),
}


@dataclass(eq=False)
class Sidecar:
    """One background attempt to write a Summary of the conversation as it stood at its Snapshot."""
    snapshot: int
    prefix_hash: str
    system_hash: str
    started_at: float = field(default_factory=time.time)
    state: SidecarState = SidecarState.PENDING
    finished_at: float | None = None
    summary: str = ""
    user_messages_rebuilt: bool = False   # the reply left out the all-user-messages tag, so the code wrote section 6
    error: str = ""            # why it failed
    reason: str = ""           # why it was discarded
    task: asyncio.Task[None] | None = field(default=None, repr=False)
    announced: SidecarState | None = None   # the last state the lead reported to the UI
    on_change: Callable[..., object] | None = field(default=None, repr=False)
    model: str = ""
    activity_id: str = ""
    prefix_epoch: int | None = None
    prefix_refs: tuple[object, ...] = field(default=(), repr=False)

    def _move(self, to: SidecarState, *, summary: str = "", error: str = "", reason: str = "",
              defer_disk: bool = False) -> bool:
        """The only place the state changes. An illegal move (for example a finished task reporting after a discard)
        does nothing and returns False, so callers never need to check the state first."""
        if to not in _MOVES[self.state]:
            return False
        self.state, self.finished_at = to, time.time()
        self.summary, self.error, self.reason = summary or self.summary, error or self.error, reason or self.reason
        if (to is SidecarState.DISCARDED and self.task is not None and not self.task.done()
                and self.task is not asyncio.current_task()):
            self.task.cancel()
        if self.on_change is not None:
            try:
                if defer_disk and accepts_kwarg(self.on_change, "defer_disk"):
                    self.on_change(self, defer_disk=True)
                else:
                    self.on_change(self)
            except Exception:  # noqa: BLE001 - isolate on_change callback errors from sidecar state transitions
                logging.getLogger(__name__).exception("sidecar on_change failed")
        return True

    def ready(self, summary: str) -> bool:
        return self._move(SidecarState.READY, summary=summary)

    def fail(self, error: str) -> bool:
        return self._move(SidecarState.FAILED, error=error)

    def discard(self, reason: str, *, defer_disk: bool = False) -> bool:
        return self._move(SidecarState.DISCARDED, reason=reason, defer_disk=defer_disk)

    @property
    def pending(self) -> bool:
        return self.state is SidecarState.PENDING

    def usable_for(self, prefix_hash: str, system_hash: str) -> bool:
        """A ready Summary may be swapped in only when nothing it covers has changed since it was written."""
        return (self.state is SidecarState.READY and self.prefix_hash == prefix_hash
                and self.system_hash == system_hash)

    def is_stale_for(self, messages: Sequence[Mapping[str, object]], *, prefix_epoch: int | None = None) -> bool:
        """True once the covered prefix has shrunk or diverged so this Sidecar can never be swapped in."""
        if len(messages) < self.snapshot:
            return True
        if self.prefix_epoch is not None and prefix_epoch is not None and prefix_epoch == self.prefix_epoch:
            return False
        if (self.prefix_refs and len(self.prefix_refs) == self.snapshot
                and all(a is b for a, b in zip(self.prefix_refs, messages))):
            if prefix_epoch is not None:
                self.prefix_epoch = prefix_epoch
            return False
        if prefix_hash(messages, self.snapshot) != self.prefix_hash:
            return True
        if prefix_epoch is not None:
            self.prefix_epoch = prefix_epoch
        self.prefix_refs = tuple(messages[:self.snapshot])
        return False

    def start(self, work: Callable[[], Coroutine[object, object, str]]) -> None:
        """Run work() in the background; the task moves the state when it ends. The coroutine is made inside the task,
        so a Sidecar that is discarded before its first step leaves no coroutine that was never awaited."""
        if self.task is not None or self.state is not SidecarState.PENDING:
            return
        self.task = asyncio.ensure_future(self._run(work))
        self.task.add_done_callback(self._ended)

    async def _run(self, work: Callable[[], Coroutine[object, object, str]]) -> None:
        try:
            text = await work()
        except Exception as exc:  # noqa: BLE001 - record background task failure on sidecar instead of unhandled task exception
            self.fail(f"{type(exc).__name__}: {exc}")
        else:
            self.ready(text)

    def _ended(self, task: asyncio.Task[None]) -> None:
        if task.cancelled():
            self.discard("cancelled")   # no-op when a discard already moved the state


def write_sidecar_json(trace_root: Path | str, sidecar: Sidecar) -> Path | None:
    """A debug copy of the Sidecar in the trace directory. Nothing ever reads it back (Q17); /resume starts fresh."""
    try:
        folder = Path(trace_root) / "sidecar"
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"sidecar-{int(sidecar.started_at * 1000)}.json"
        payload = json.dumps({
            "state": sidecar.state.value, "snapshot": sidecar.snapshot, "prefix_hash": sidecar.prefix_hash,
            "system_hash": sidecar.system_hash, "started_at": sidecar.started_at, "finished_at": sidecar.finished_at,
            "error": redact(sidecar.error), "reason": sidecar.reason, "summary": redact(sidecar.summary),
        }, ensure_ascii=False, indent=2).encode("utf-8", errors="replace")
        tmp = sibling_temp(folder, ".tmp")
        replaced = False
        try:
            tmp.write_bytes(payload)
            os.replace(tmp, path)
            replaced = True
        finally:
            if not replaced:
                tmp.unlink(missing_ok=True)
        return path
    except OSError:
        return None


# ---- Snapshot and hashes ---------------------------------------------------------------------------------------------

def snapshot_boundary(messages: Sequence[Mapping[str, object]]) -> int:
    """How many leading messages the Summary covers. The newest round stays out of it and becomes the Kept Tail:
    - the last assistant message with tool calls, with its results the model has not read yet;
    - a pending request (the user messages after the last assistant answer).
    The boundary never falls between an assistant tool_calls message and its results. 0 = nothing to summarize yet."""
    last = max((i for i, m in enumerate(messages) if m.get("role") == "assistant"), default=None)
    if last is None:
        return 0
    boundary = last if messages[last].get("tool_calls") or any(
        m.get("role") == "tool" for m in messages[last + 1:]) else last + 1
    boundary = min(boundary, _first_unanswered_round(messages[:boundary]))
    return boundary if boundary >= MIN_SNAPSHOT_MESSAGES else 0


def _first_unanswered_round(messages: Sequence[Mapping[str, object]]) -> int:
    """Index of the first assistant message in `messages` whose tool calls have no result inside `messages`
    (len(messages) when every call is answered)."""
    open_at: dict[str, list[int]] = {}
    for i, m in enumerate(messages):
        if m.get("role") == "assistant":
            for tc in tool_call_list(m.get("tool_calls")):
                open_at.setdefault(str(tc.get("id") or ""), []).append(i)
        elif m.get("role") == "tool":
            key = str(m.get("tool_call_id") or "")
            rounds = open_at.get(key)
            if rounds:
                rounds.pop()
                if not rounds:
                    del open_at[key]
    return min((rounds[0] for rounds in open_at.values()), default=len(messages))


def prefix_hash(messages: Sequence[Mapping[str, object]], end: int) -> str:
    """Hash of the model's view of messages[:end] (private keys, which start with "_", are not part of it)."""
    view = [{k: v for k, v in m.items() if not k.startswith("_")} for m in messages[:end]]
    blob = json.dumps(view, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def text_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def prefix_span_key(messages: Sequence[Mapping[str, object]], system_hash: str) -> str:
    """Stable key identifying the current compaction prefix span (anchor message + system prompt).

    Stays constant as new turns append to the conversation so consecutive Sidecar failures
    accumulate and trip the cooldown, and changes automatically after compaction, swap, or rewind.
    """
    anchor = prefix_hash(messages[:1], 1) if messages else ""
    return text_hash(f"{system_hash}:{anchor}")


# ---- the shard requests ----------------------------------------------------------------------------------------------

def shard_request(main_messages: Sequence[Mapping[str, object]], snapshot: int, instruction: str, *,
                  explicit_cache: bool = False) -> list[dict[str, object]]:
    """The main request (system message first) cut at the Snapshot, plus one instruction at the end.

    Every shard request starts with the same bytes; only the last instruction differs. Without explicit cache
    breakpoints (local servers, Gemini, Codex) the instruction is joined to the last user message by the usual rule, so
    no two user messages follow each other. With them (Anthropic) the instruction is its own message, and the last
    shared message carries a private `_cache_here` mark: the provider puts a breakpoint on its last block, so the cache
    entry ends there and the other shards can read it instead of ending inside the first shard's own instruction."""
    prefix = [dict(m) for m in main_messages[:snapshot + 1]]
    if explicit_cache and len(prefix) > 1:
        prefix[-1]["_cache_here"] = True
        return [*prefix, {"role": "user", "content": instruction}]
    return join_instruction(prefix, instruction)


# ---- section parsing and assembly ------------------------------------------------------------------------------------

_SECTION_RX: dict[int, re.Pattern[str]] = {
    n: re.compile(rf"^##[ \t]*{n}\.[ \t]+\S", re.M) for n in range(1, 10)
}


def split_sections(text: str, wanted: tuple[int, ...]) -> dict[int, str] | None:
    """Cut a shard's reply at its `## N. Title` headings. Every wanted heading must appear, in order; otherwise None
    (the shard is treated like an empty reply: it gets one retry, then the Sidecar fails)."""
    at: list[int] = []
    cursor = 0
    for n in wanted:
        rx = _SECTION_RX.get(n)
        if rx is None:
            rx = re.compile(rf"^##[ \t]*{n}\.[ \t]+\S", re.M)
        hit = rx.search(text, cursor)
        if hit is None:
            return None
        at.append(hit.start())
        cursor = hit.end()
    ends = [*at[1:], len(text)]
    return {n: text[start:end].strip() for n, start, end in zip(wanted, at, ends)}


def _esc_tag(text: str, tag: str) -> str:
    return re.sub(rf"<(\\*)/({re.escape(tag)})>", lambda m: f"<\\{m.group(1)}/{m.group(2)}>", text)


def _unesc_tag(text: str, tag: str) -> str:
    return re.sub(rf"<\\(\\*)/({re.escape(tag)})>", lambda m: f"<{m.group(1)}/{m.group(2)}>", text)


def wrap_user_messages(body: str) -> str:
    return f"<{ALL_USER_MESSAGES_TAG}>\n{_esc_tag(body, ALL_USER_MESSAGES_TAG)}\n</{ALL_USER_MESSAGES_TAG}>"


def assemble_summary(sections: dict[int, str]) -> str:
    """Join the shards' sections in order 1-9. Section 6 goes inside its own tag so code can find it again."""
    out: list[str] = []
    for sec in SUMMARY_SECTIONS:
        text = sections[sec.number]
        if sec.number == 6:
            head, _, body = text.partition("\n")
            text = f"{head}\n{wrap_user_messages(body.strip())}"
        out.append(text)
    return "\n\n".join(out)


_ALL_USER_MESSAGES_RX = re.compile(rf"<{ALL_USER_MESSAGES_TAG}>\n?(.*?)\n?</{ALL_USER_MESSAGES_TAG}>", re.S)
_USER_MESSAGE_RX = re.compile(rf"<{USER_MESSAGE_TAG}>\n?(.*?)\n?</{USER_MESSAGE_TAG}>", re.S)


def parse_user_messages(messages: Sequence[Mapping[str, object]]) -> str | None:
    """Section 6 of the Recovery Header the conversation starts with, word for word; None when it does not start
    with one that carries section 6 (a conversation never compacted, or compacted by the synchronous strategy)."""
    first: Mapping[str, object] = messages[0] if messages else {}
    if first.get("role") != "user":
        return None
    content = extract_text_from_content(first.get("content"))
    if not content.startswith("<conversation-summary>"):
        return None
    hit = _ALL_USER_MESSAGES_RX.search(content)
    return _unesc_tag(hit.group(1), ALL_USER_MESSAGES_TAG) if hit else None


def _items(block: str) -> list[str]:
    found = _USER_MESSAGE_RX.findall(block)
    return found if found else ([block.strip()] if block.strip() else [])


def _shorten(item: str) -> str:
    """One message cut to its first line (at most 200 characters) and a pointer to the Transcript."""
    if SHORTENED_NOTE in item:
        return item
    stripped = item.strip()
    first_raw = next((ln.strip() for ln in item.splitlines() if ln.strip()), "")
    if stripped == first_raw and len(first_raw) <= 200:
        return item
    max_head = 200
    if stripped == first_raw:
        max_head = min(200, len(stripped) - len(SHORTENED_NOTE) - 1)
        if max_head <= 0:
            return item
    first_line = first_raw[:max_head]
    return f"{first_line} {SHORTENED_NOTE}"


def join_user_messages(old: str, new: str, budget: int) -> str:
    """Old and new section-6 text joined (old first). Over `budget` tokens, the oldest messages are cut to their first
    line with a pointer to the Transcript, one by one, until it fits or only the newest message is left whole."""
    items = [*_items(old), *_items(new)]
    wrapped = [f"<{USER_MESSAGE_TAG}>\n{i}\n</{USER_MESSAGE_TAG}>" for i in items]
    quarters = [text_quarters(w) for w in wrapped]
    # text_quarters is strictly additive per character; each "\n" separator adds 1 quarter.
    total_quarters = sum(quarters) + max(0, len(wrapped) - 1)
    for n in range(len(items) - 1):
        if total_quarters // 4 <= budget:
            break
        shortened = _shorten(items[n])
        if shortened != items[n]:
            items[n] = shortened
            new_w = f"<{USER_MESSAGE_TAG}>\n{shortened}\n</{USER_MESSAGE_TAG}>"
            new_q = text_quarters(new_w)
            total_quarters += new_q - quarters[n]
            wrapped[n] = new_w
            quarters[n] = new_q
    return "\n".join(wrapped)


# What the system puts into a user message besides the user's own words (see USER_MESSAGE_EXCLUSIONS in compact.py).
# <user-steering> is the user's own text and stays.
_INJECTED_RX = re.compile(
    r"<(session-recovered|background-job-done|background-task-done|monitor-event|selected-memories|rehydrated-files|"
    r"system-reminder|stop-hook-feedback|completion-gate-feedback|loop-guard-warning|loop-guard-strategy|"
    r"repetition-warning|convergence-mode|skill)"
    r"\b[^>]*>.*?</\1>", re.S)
_SECTION_SIX_RX = re.compile(r"^##[ \t]*6\.[ \t]+\S.*$", re.M)
_NEXT_SECTION_RX = re.compile(r"^##[ \t]*\d+\.[ \t]+\S", re.M)
_AFTER_SIX_RX = re.compile(r"^##[ \t]*[789]\.[ \t]+\S", re.M)


def _typed_text(message: Mapping[str, object]) -> str:
    """What the user typed in one message: the injected blocks cut out; for a Recovery Header, only the text after
    its end marker (a swap merges the header into the first kept user message); images are left out."""
    if message.get("role") != "user":
        return ""
    content = message.get("content")
    text = content if isinstance(content, str) else "\n".join(
        str(p.get("text") or "") for p in content if isinstance(p, dict) and p.get("type") == "text"
    ) if isinstance(content, list) else ""
    if text.startswith("<conversation-summary>"):
        _, found, text = text.partition(RECOVERY_HEADER_END)
        if not found:
            return ""
    return re.sub(r"\n{3,}", "\n\n", _INJECTED_RX.sub("", text)).strip()


def _put_section_six(summary: str, block: str) -> str:
    """The reply with its section 6 replaced by `block` (heading kept); no section 6 in the reply: it goes in front of
    the first later section, or at the end."""
    heading = _SECTION_SIX_RX.search(summary)
    if heading is not None:
        rest = _NEXT_SECTION_RX.search(summary, heading.end())
        return f"{summary[:heading.end()]}\n{block}" + (f"\n\n{summary[rest.start():]}" if rest else "")
    title = SUMMARY_SECTIONS[5].heading
    later = _AFTER_SIX_RX.search(summary)
    if later is not None:
        return f"{summary[:later.start()]}{title}\n{block}\n\n{summary[later.start():]}"
    return f"{summary.rstrip()}\n\n{title}\n{block}"


def carry_forward(summary: str, previous: str | None, budget: int,
                  covered: Sequence[Mapping[str, object]] = ()) -> tuple[str, bool]:
    """Put the previous header's section 6 in front of the new messages inside the Summary's all-user-messages tag.
    Returns (summary, rebuilt). No tag in the reply (the single request left it out): the code writes section 6
    itself, from `previous` and the user's own messages in `covered` (the messages the Summary covers, a Recovery
    Header first when there is one), word for word and within `budget`; rebuilt is then True."""
    hit = _ALL_USER_MESSAGES_RX.search(summary)
    if hit is None:
        since = "\n".join(f"<{USER_MESSAGE_TAG}>\n{_esc_tag(t, USER_MESSAGE_TAG)}\n</{USER_MESSAGE_TAG}>"
                          for t in map(_typed_text, covered) if t)
        return _put_section_six(summary, wrap_user_messages(join_user_messages(previous or "", since, budget))), True
    if previous is None:
        return summary, False
    new = _unesc_tag(hit.group(1), ALL_USER_MESSAGES_TAG)
    joined = wrap_user_messages(join_user_messages(previous, new, budget))
    return summary[:hit.start()] + joined + summary[hit.end():], False


# ---- running the requests --------------------------------------------------------------------------------------------

class ShardFailed(RuntimeError):
    pass


class WindowTooSmallError(ShardFailed):
    """Raised when even an indivisible summary unit exceeds the target model's effective context window."""


def _atomic_message_units(messages: list[dict[str, object]]) -> list[list[dict[str, object]]]:
    """Group each assistant tool_calls message with its following tool results into an indivisible unit."""
    units: list[list[dict[str, object]]] = []
    i = 0
    n = len(messages)
    while i < n:
        msg = messages[i]
        if msg.get("role") == "assistant" and msg.get("tool_calls"):
            end = i + 1
            while end < n and messages[end].get("role") == "tool":
                end += 1
            units.append(messages[i:end])
            i = end
        elif msg.get("role") == "tool" and units:
            units[-1].append(msg)
            i += 1
        else:
            units.append([msg])
            i += 1
    return units


def adapt_summary_messages(messages: Sequence[Mapping[str, object]], max_tokens: int) -> list[dict[str, object]] | None:
    """Adapt conversation messages to fit a target summary window; return None if an indivisible unit still overflows."""
    if max_tokens <= 0:
        return None
    if not messages:
        return []
    prepared, _ = externalize_tool_call_inputs(messages, failed_only=True)
    if estimate_tokens(prepared) <= max_tokens:
        return prepared
    shrunk = shrink_for_summary(prepared, max_tokens)
    if estimate_tokens(shrunk) <= max_tokens:
        return shrunk
    units = _atomic_message_units(shrunk)
    if len(units) > 1:
        kept_units_rev: list[list[dict[str, object]]] = []
        note_budget = 60
        used = 0
        for unit in reversed(units):
            cost = estimate_tokens(unit)
            if used + cost + note_budget > max_tokens:
                break
            kept_units_rev.append(unit)
            used += cost
        while kept_units_rev and kept_units_rev[-1][0].get("role") == "tool":
            kept_units_rev.pop()
        if kept_units_rev:
            kept_units_rev.reverse()
            kept = [msg for unit in kept_units_rev for msg in unit]
            omitted = len(shrunk) - len(kept)
            note: dict[str, object] = {
                "role": "user",
                "content": f"[較早的 {omitted} 則訊息因目標視窗較小省略，僅保留近期片段供摘要]",
            }
            candidate = [note, *kept] if omitted > 0 else kept
            if estimate_tokens(candidate) <= max_tokens:
                return candidate
            if estimate_tokens(kept) <= max_tokens:
                return kept
    return None


def _mask_delta_messages(
    delta_messages: Sequence[Mapping[str, object]],
    *,
    keep_tool_results: int,
    path_for: Callable[..., str] | None = None,
) -> list[dict[str, object]]:
    """Copy and mask oversized/old tool payloads in a Sidecar delta without mutating caller messages."""
    masked = [dict(m) for m in delta_messages]
    if not masked:
        return []
    masked, _ = externalize_tool_call_inputs(masked, failed_only=True)
    clear_old_tool_outputs(masked, keep_tool_results, path_for, protect=())
    return masked


def _flatten_delta_to_transcript(messages: Sequence[Mapping[str, object]]) -> str:
    """Serialize delta messages into a plain-text transcript with no role='tool' or tool_calls fields."""
    blocks: list[str] = []
    for msg in messages:
        role = msg.get("role")
        text = extract_text_from_content(without_images(msg.get("content"))).strip()
        if role == "user":
            if text:
                blocks.append(f"[User]\n{text}")
        elif role == "assistant":
            if text:
                blocks.append(f"[Assistant]\n{text}")
            for tc in tool_call_list(msg.get("tool_calls")):
                raw_fn = tc.get("function")
                fn: Mapping[str, object] = raw_fn if isinstance(raw_fn, Mapping) else tc
                name = str(fn.get("name") or "").strip() or "unknown"
                raw_args = fn.get("arguments")
                if raw_args is None:
                    args_text = ""
                elif isinstance(raw_args, str):
                    args_text = raw_args
                else:
                    args_text = json.dumps(raw_args, ensure_ascii=False, sort_keys=True, default=str)
                blocks.append(f"[Tool Call: {name}({args_text})]")
        elif role == "tool":
            if text:
                blocks.append(f"[Tool Output]\n{text}")
    return "\n\n".join(blocks)


def _build_incremental_sidecar_request(
    main_messages: Sequence[Mapping[str, object]],
    snapshot: int,
    cfg: CompactionConfig,
    *,
    fits: bool,
    window: int,
    cold_budget: int,
    local: bool,
    carries_previous: bool,
    extra: str,
    input_cap_tokens: int,
    path_for: Callable[..., str] | None = None,
) -> tuple[list[dict[str, object]], int]:
    """Build a cold Anchor + Masked Delta Sidecar request capped at `input_cap_tokens`.

    Returns (request_messages, estimated_input_tokens). Raises WindowTooSmallError when
    the target model window cannot hold even an indivisible unit.
    """
    conv = main_messages[1:snapshot + 1]
    prior_summary, delta_messages = split_anchored_summary(conv)
    masked_delta = _mask_delta_messages(
        delta_messages,
        keep_tool_results=cfg.keep_tool_results,
        path_for=path_for,
    )
    if prior_summary is not None:
        instruction = incremental_summary_instruction(prior_summary, extra_instructions=extra)
    else:
        instruction = precompute_instruction(
            extra=extra,
            local=local,
            carries_previous=carries_previous,
            wrap_user_messages=True,
        )
    eff_user_budget = clamp_summary_budget(cfg.user_messages_budget, window)
    output_reserve = clamp_summary_budget(
        int_constant("COMPACT_SUMMARY_OUTPUT_BUDGET") + eff_user_budget,
        window,
    )
    overhead = estimate_tokens([{"role": "system", "content": SIDECAR_COLD_SYSTEM_PROMPT}]) + estimate_text(instruction)
    cap_total = max(256, input_cap_tokens)
    cap_delta = max(256, cap_total - overhead)
    target_budget = cap_delta if cold_budget <= 0 else min(cap_delta, max(256, cold_budget))
    if window > 0 and not fits:
        available = window - overhead - output_reserve
        target_budget = min(target_budget, available) if available > 0 else 0
        adapted = adapt_summary_messages(masked_delta, target_budget)
        if adapted is None:
            raise WindowTooSmallError(f"summary input exceeds target model window ({window} tokens)")
        body = adapted
    else:
        if window > 0:
            available = window - overhead - output_reserve
            if available <= 0:
                hard_available = window - overhead
                target_budget = min(target_budget, max(1, hard_available))
            else:
                target_budget = min(target_budget, available)
        body = shrink_for_summary(masked_delta, target_budget)
    transcript = _flatten_delta_to_transcript(body)
    user_content = (
        f"<conversation-transcript>\n{transcript}\n</conversation-transcript>\n\n{instruction}"
        if transcript
        else instruction
    )
    total_tokens = estimate_tokens([
        {"role": "system", "content": SIDECAR_COLD_SYSTEM_PROMPT},
        {"role": "user", "content": user_content},
    ])
    return [
        {"role": "system", "content": SIDECAR_COLD_SYSTEM_PROMPT},
        {"role": "user", "content": user_content},
    ], total_tokens


def _is_non_retryable_client_error(exc: BaseException) -> bool:
    if is_context_overflow(exc):
        return True
    status = getattr(exc, "status_code", None)
    if status is None:
        response = getattr(exc, "response", None)
        status = getattr(response, "status_code", None)
    return isinstance(status, int) and not isinstance(status, bool) and status in (400, 401, 403, 404)


def _is_non_retryable_summary_reason(why: str) -> bool:
    """Return True when retrying the exact same summary request would repeat a deterministic failure."""
    return is_cut_reason(why) or why == "the model called a tool"


async def _single(
    model: SummaryModel,
    request: list[dict[str, object]],
    tools: list[dict[str, object]],
    on_usage: UsageFn | None,
    *,
    sampling: object | None = None,
    timeout_for_tokens: TimeoutForTokensFn | None = None,
    tools_tokens: int | None = None,
) -> str:
    """Run one summary request with up to two attempts for transient errors; fail fast on deterministic stops/timeouts."""
    why = ""
    eff_tools_tokens = (
        tools_tokens
        if tools_tokens is not None
        else (estimate_text(json.dumps(tools, ensure_ascii=False)) if tools else 0)
    )
    req_tokens = estimate_tokens(request) + eff_tools_tokens
    eff_timeout = (
        timeout_for_tokens(req_tokens)
        if timeout_for_tokens is not None
        else dynamic_sidecar_timeout_s(req_tokens)
    )
    for _attempt in range(2):
        try:
            text, why = await asyncio.wait_for(
                read_summary_reply(model, request, tools, on_usage, sampling=sampling),
                timeout=eff_timeout,
            )
        except asyncio.CancelledError:
            raise
        except TimeoutError as exc:
            raise TimeoutError(f"sidecar summary timed out after {eff_timeout:g}s") from exc
        except Exception as exc:  # noqa: BLE001 - retry transient provider exceptions across heterogeneous model clients
            why = f"{type(exc).__name__}: {exc}"
            if _is_non_retryable_client_error(exc):
                raise ShardFailed(why) from exc
            continue
        if not why:
            return text
        if _is_non_retryable_summary_reason(why):
            break
    raise ShardFailed(why)


async def run_shards(
    model: SummaryModel,
    main_messages: Sequence[Mapping[str, object]],
    tools: Sequence[Mapping[str, object]],
    snapshot: int,
    cfg: CompactionConfig,
    on_usage: UsageFn | None = None,
    *,
    shares_server: bool,
    window: int,
    cold_budget: int,
    explicit_cache: bool = False,
    local: bool = False,
    carries_previous: bool = False,
    extra: str = "",
    window_matches_lead: bool = True,
    sampling: object | None = None,
    timeout_for_tokens: TimeoutForTokensFn | None = None,
    path_for: Callable[..., str] | None = None,
    input_cap_tokens: int = SIDECAR_INCREMENTAL_INPUT_CAP_TOKENS,
) -> str:
    """Write the background Sidecar Summary for main_messages[1:snapshot + 1] (main_messages[0] is system).

    - Small first-pass delta (no prior <conversation-summary>, same server/window, prefix + schemas within
      `input_cap_tokens` and fitting the window): single-call Cache-Safe Forking on the main prefix.
    - Otherwise (subsequent anchored passes, prefix above `input_cap_tokens`, or separate worker): cold
      Anchor + Masked Delta request with `tools=[]`, capped at `input_cap_tokens` (default 36k tokens).
      Raises WindowTooSmallError if an indivisible unit exceeds the target worker window.
    Each retry attempt runs under its own dynamic per-attempt timeout budget.
    """
    conv = main_messages[1:snapshot + 1]
    prior_summary, _delta = split_anchored_summary(conv)
    tool_list = [dict(t) for t in tools]
    tools_tokens = estimate_text(json.dumps(tool_list, ensure_ascii=False)) if tool_list else 0
    prefix_tokens = estimate_tokens(main_messages[:snapshot + 1]) + tools_tokens
    fits = window > 0 and shares_server and window_matches_lead
    if prior_summary is None and fits and prefix_tokens <= input_cap_tokens:
        eff_user_budget = clamp_summary_budget(cfg.user_messages_budget, window)
        output_reserve = clamp_summary_budget(
            int_constant("COMPACT_SUMMARY_OUTPUT_BUDGET") + eff_user_budget,
            window,
        )
        instruction = precompute_instruction(
            extra=extra,
            local=local,
            carries_previous=carries_previous,
            wrap_user_messages=True,
        )
        if prefix_tokens + estimate_text(instruction) + output_reserve <= window:
            request = shard_request(main_messages, snapshot, instruction, explicit_cache=explicit_cache)
            return await _single(
                model,
                request,
                tool_list,
                on_usage,
                sampling=sampling,
                timeout_for_tokens=timeout_for_tokens,
                tools_tokens=tools_tokens,
            )
    request, _req_tokens = _build_incremental_sidecar_request(
        main_messages,
        snapshot,
        cfg,
        fits=fits,
        window=window,
        cold_budget=cold_budget,
        local=local,
        carries_previous=carries_previous,
        extra=extra,
        input_cap_tokens=input_cap_tokens,
        path_for=path_for,
    )
    return await _single(
        model,
        request,
        [],
        on_usage,
        sampling=sampling,
        timeout_for_tokens=timeout_for_tokens,
        tools_tokens=0,
    )
