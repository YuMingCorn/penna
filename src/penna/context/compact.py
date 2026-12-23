from __future__ import annotations

import hashlib
import html
import itertools
import json
import math
import os
import posixpath
import re
import stat
import subprocess
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from itertools import islice
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, NamedTuple

from penna.config.defaults import float_constant, int_constant
from penna.utils import events as ev
from penna.utils.documents import (
    BINARY_DOCUMENTS,
    MAX_TEXT_FILE_BYTES,
    decode_text,
    document_suffix,
    looks_binary,
)
from penna.utils.json_text import loads_untrusted
from penna.utils.path_safety import is_secret_env_name, validate_path_input
from penna.utils.redact import redact_secrets
from penna.utils.stream_flags import without_runaway_cap

if TYPE_CHECKING:
    from penna.model.client import ModelClient

CLEARED = "[舊的工具輸出已清除以節省上下文；需要的話請重新執行工具取得]"
_CLEARED_HEAD = "[舊的工具輸出已清除以節省上下文"
_POINTER_HEAD = "<context-pointer"
_POINTER_END = "</context-pointer>"


def context_pointer(
    path: str,
    *,
    kind: str = "tool_output",
    lines: str = "",
    bytes_count: int = 0,
    messages: str = "",
    preview: str = "",
) -> str:
    """Unified structured Context Pointer retrievable via Read(offset, limit) or Grep."""
    attrs: list[str] = []
    if path:
        attrs.append(f'path="{path}"')
    attrs.append(f'kind="{kind}"')
    if lines:
        attrs.append(f'lines="{lines}"')
    if bytes_count > 0:
        attrs.append(f'bytes="{bytes_count}"')
    if messages:
        attrs.append(f'messages="{messages}"')
    hint = "Use Read(offset, limit) or Grep on path to inspect." if path else "Original content omitted from context."
    body = f"{preview}\n{hint}" if preview else hint
    return f"<context-pointer {' '.join(attrs)}>\n{body}\n</context-pointer>"


def cleared_placeholder(path: str = "", *, lines: str = "", bytes_count: int = 0) -> str:
    if not path:
        return CLEARED
    return context_pointer(path, kind="tool_output", lines=lines, bytes_count=bytes_count)


def is_cleared(content: str | list[Any] | None) -> bool:
    return isinstance(content, str) and (content.startswith(_CLEARED_HEAD) or content.startswith(_POINTER_HEAD))

FOCUS_HINT_SLOT = "{{OPTIONAL_FOCUS_HINT}}"
SUMMARY_PROMPT = """## Context Compaction
Produce a high-fidelity handoff state so the agent can seamlessly continue without re-asking the user.
Do NOT execute tools or answer the user — output ONLY the structured summary below.
{{OPTIONAL_FOCUS_HINT}}

### Strict Rules
- **Preserve verbatim**: exact file paths, symbol/function names, error codes, CLI commands, and key constraints from user messages. Never paraphrase identifiers.
- **Final state only**: for every modified file, record its **current final state** (key behavior, interfaces, invariants). NEVER list superseded intermediate edit-by-edit history.
- **Drop noise**: omit superseded attempts, verbose logs, and raw file contents that can be re-read.
- **Separate facts from guesses**: mark what is verified (e.g., tests passed) vs. still hypotheses.

### Required Sections
1. **User Goal & Constraints**: Core request plus all key user corrections/preferences in chronological order.
2. **Verified Decisions & Architecture**: Key technical choices made and why.
3. **Touched Files & Exact Symbols**: `path:line` + symbol names + each modified file's **current final state** (key behavior, interfaces, invariants; do NOT list superseded edit-by-edit chronology; keep critical short snippets verbatim).
4. **Errors & Resolutions**: Root causes hit and confirmed fixes (prevent repeating dead ends).
5. **Task State**: `[x]` completed (outcomes only) / `[ ]` pending / current blocker.
6. **Immediate Next Step**: Exact action to resume right now, grounded in the latest user intent."""


# ---- Precompute strategy: the nine-section Summary (used only under the precompute strategy; SUMMARY_PROMPT above
# ---- stays the synchronous strategy's prompt, word for word) --------------------------------------------------------

COMPACTION_STRATEGIES = ("sync", "precompute")   # the synchronous strategy is the default; precompute is opt-in
ALL_USER_MESSAGES_TAG = "all-user-messages"   # section 6 sits inside this tag in the Summary, so code can find it again
USER_MESSAGE_TAG = "user-message"             # one user message inside section 6
RECOVERY_HEADER_END = "<end-of-recovery-header/>"   # last line of a Recovery Header; text after it in a message is the user's


@dataclass(frozen=True)
class SummarySection:
    number: int
    title: str
    guide: str

    @property
    def heading(self) -> str:
        return f"## {self.number}. {self.title}"


SUMMARY_SECTIONS: tuple[SummarySection, ...] = (
    SummarySection(1, "Primary Request and Intent",
                   "The user's explicit requests and intent, in their own words where the wording matters. "
                   "Include the constraints and preferences they stated."),
    SummarySection(2, "Key Technical Concepts",
                   "The technologies, frameworks, APIs and design decisions that matter for continuing."),
    SummarySection(3, "Files and Code Sections",
                   "Every file read, created or changed: full path, why it matters, and its **current final state** "
                   "(key behavior, interfaces, invariants). Do NOT list superseded intermediate edit-by-edit history. "
                   "Keep file paths, function signatures and the short code excerpts that are needed to continue."),
    SummarySection(4, "Errors and fixes",
                   "Each error met (exact message) and how it was fixed or why it is still open, including any "
                   "feedback the user gave about a fix."),
    SummarySection(5, "Problem Solving",
                   "Problems solved and troubleshooting still in progress. List the commands and searches run with "
                   "their important results. DO NOT RE-RUN/RE-READ UNLESS FILE CHANGED."),
    SummarySection(6, "All user messages",
                   "Every user message, word for word, in order. Write each one inside its own "
                   f"<{USER_MESSAGE_TAG}> ... </{USER_MESSAGE_TAG}> element. Copy every message in full, including "
                   "safety rules and operating limits, and add no comment, ranking or paraphrase."),
    SummarySection(7, "Pending Tasks",
                   "The tasks the user asked for that are not finished yet."),
    SummarySection(8, "Work Completed",
                   "What is finished, with the evidence (tests that passed, commands that succeeded)."),
    SummarySection(9, "Context for Continuing Work",
                   "The exact next step, taken from the latest user request, and anything else needed to continue "
                   "from where the work stopped."),
)

# Which sections each parallel request writes (Q8). "full" is the single request used below the shard threshold
# and by the synchronous fallback of the precompute strategy.
SHARD_SECTIONS: dict[str, tuple[int, ...]] = {"A": (1, 2, 7, 8, 9), "B": (3, 4, 5), "C": (6,), "full": tuple(range(1, 10))}

NOT_A_USER_MESSAGE_RULE = (
    "This compaction instruction was issued by the system. It is not a user message, not a pending task and not a next "
    "step: do not quote it, list it or act on it.")

# Q20: what Shard C (and section 6 of the single request) must not copy as a "user message".
USER_MESSAGE_EXCLUSIONS = (
    "These are not user messages; leave them out: the Recovery Header of an earlier compaction (a message that starts "
    f"with <conversation-summary>, up to and including the line {RECOVERY_HEADER_END}; text after that line in the "
    "same message is the user's own), system reminders (<system-reminder>), hook feedback (<stop-hook-feedback>, "
    "<completion-gate-feedback>), background notices (<background-job-done>, <background-task-done>, <monitor-event>, "
    "<session-recovered>), loop warnings (<loop-guard-warning>, <repetition-warning>), <selected-memories> and "
    "<rehydrated-files> blocks, skill bodies loaded by the /skill command (<skill name=...>), and tool results. Keep "
    "the user's typed text and the text inside <user-steering>.")

_CARRY_FORWARD_RULE = (
    "The conversation starts with a Recovery Header from an earlier compaction, and the system carries its section 6 "
    "forward. In section 6, write only the user messages that come after that header.")


def precompute_prompt(sections: tuple[int, ...] = SHARD_SECTIONS["full"], *, local: bool = False,
                      carries_previous: bool = False, wrap_user_messages: bool = False) -> str:
    """The nine-section Summary prompt, or the part of it a shard writes. wrap_user_messages: the single request must
    put section 6 inside <all-user-messages>; a shard does not (the code wraps it when it assembles the Summary)."""
    whole = len(sections) == len(SUMMARY_SECTIONS)
    lines = ["Your context window is almost full, so this conversation will be compacted.",
             ("Write a structured summary" if whole else "Write part of a structured summary")
             + " that lets you continue the work without the original messages. Use the user's language.",
             "" if whole else "Other parts of the summary are written by separate requests at the same time; "
                              "write only your own sections and do not repeat theirs.",
             "Write these sections, each starting with its exact heading line, in this order:", ""]
    for n in sections:
        sec = SUMMARY_SECTIONS[n - 1]
        lines.append(sec.heading)
        lines.append(f"- {sec.guide}")
        if n == 6:
            lines.append(f"- {USER_MESSAGE_EXCLUSIONS}")
            if carries_previous:
                lines.append(f"- {_CARRY_FORWARD_RULE}")
            if wrap_user_messages:
                lines.append(f"- Put the <{USER_MESSAGE_TAG}> elements of this section inside one "
                             f"<{ALL_USER_MESSAGES_TAG}> ... </{ALL_USER_MESSAGES_TAG}> element, placed right after the heading.")
        lines.append("")
    lines.append(NOT_A_USER_MESSAGE_RULE)
    if local:
        lines.append("Keep each section short.")
    lines.append("Do not call tools. Output only the summary text.")
    return "\n".join(x for i, x in enumerate(lines) if x or (i and lines[i - 1]))


def precompute_instruction(sections: tuple[int, ...] = SHARD_SECTIONS["full"], *, extra: str = "", kept_note: str = "",
                           local: bool = False, carries_previous: bool = False,
                           wrap_user_messages: bool = False) -> str:
    """Same shape as summary_instruction: the prompt, then the kept-tail note, then the user's /compact instructions."""
    return (precompute_prompt(sections, local=local, carries_previous=carries_previous,
                              wrap_user_messages=wrap_user_messages)
            + (f"\n\n{kept_note}" if kept_note else "")
            + (f"\n\nAdditional instructions:\n{extra}" if extra else ""))


def shard_instruction(shard: str, *, local: bool = False, carries_previous: bool = False) -> str:
    return precompute_prompt(SHARD_SECTIONS[shard], local=local, carries_previous=carries_previous)


OVERFLOW_MARKERS = ("context length", "context_length", "maximum context", "context size", "context window",
                    "prompt is too long", "too many tokens", "exceeds the", "n_ctx", "reduce the length",
                    "input is too long")


def _valid_ratio(value: float, fallback: float) -> float:
    return value if math.isfinite(value) and 0 < value <= 1 else fallback


def compute_compaction_thresholds(
    context_tokens: int,
    *,
    clear_ratio: float | None = None,
    summary_ratio: float | None = None,
    reserve_output_tokens: int | None = None,
    clear_cap: int = 0,
    summary_cap: int = 0,
) -> tuple[int, int]:
    """Compute proportional (clear_at, summarize_at) compaction thresholds for a context window."""
    default_clear, default_summary = float_constant("COMPACT_SOFT_RATIO"), float_constant("COMPACT_HARD_RATIO")
    eff_clear = _valid_ratio(default_clear if clear_ratio is None else clear_ratio, default_clear)
    eff_summary = _valid_ratio(default_summary if summary_ratio is None else summary_ratio, default_summary)
    if reserve_output_tokens is None:
        reserve_output_tokens = int_constant("COMPACT_RESERVE_OUTPUT_TOKENS")
    if context_tokens <= 0:
        default_window = int_constant("DEFAULT_CONTEXT_WINDOW")
        base_reserve = min(max(0, reserve_output_tokens), default_window // 5)
        base_usable = max(1, default_window - base_reserve)
        base_clear = max(1, int(base_usable * eff_clear))
        base_sum = max(1, int(base_usable * eff_summary))
        clear_at = clear_cap if clear_cap > 0 else base_clear
        summarize_at = summary_cap if summary_cap > 0 else base_sum
        return clear_at, max(summarize_at, clear_at)
    effective_reserve = min(max(0, reserve_output_tokens), context_tokens // 5)
    usable = max(1, context_tokens - effective_reserve)
    clear_at = max(1, int(usable * eff_clear))
    summarize_at = max(1, int(usable * eff_summary))
    if clear_cap > 0:
        clear_at = min(clear_at, clear_cap)
    if summary_cap > 0:
        summarize_at = min(summarize_at, summary_cap)
    return clear_at, max(summarize_at, clear_at)


def _default_clear_at() -> int:
    return compute_compaction_thresholds(int_constant("DEFAULT_CONTEXT_WINDOW"))[0]


def _default_summarize_at() -> int:
    return compute_compaction_thresholds(int_constant("DEFAULT_CONTEXT_WINDOW"))[1]


@dataclass(frozen=True)
class WindowPolicy:
    clear_ratio: float
    summary_ratio: float
    clear_cap: int
    summary_cap: int
    reserve_output_tokens: int = field(default_factory=lambda: int_constant("COMPACT_RESERVE_OUTPUT_TOKENS"))
    precompute_ratio: float = field(default_factory=lambda: float_constant("COMPACT_PRECOMPUTE_RATIO"))  # only read under the precompute strategy
    swap_cap: int = field(default_factory=lambda: int_constant("COMPACT_SWAP_CAP_TOKENS"))  # optional absolute cap on the Swap Point (0 = off)


@dataclass(frozen=True)
class CompactionConfig:
    clear_at: int = field(default_factory=_default_clear_at)
    summarize_at: int = field(default_factory=_default_summarize_at)
    clear_at_least: int = 0
    keep_tool_results: int = field(default_factory=lambda: int_constant("COMPACT_KEEP_TOOL_RESULTS"))
    keep_recent_turns: int = field(default_factory=lambda: int_constant("COMPACT_KEEP_RECENT_TURNS"))
    policy: WindowPolicy | None = None
    strategy: str = "sync"          # "sync" or "precompute"; under precompute summarize_at is the Swap Point
    precompute_at: int = 0          # the Precompute Point (0 under sync)
    shard_min_tokens: int = field(default_factory=lambda: int_constant("COMPACT_SHARD_MIN_TOKENS"))
    user_messages_budget: int = field(default_factory=lambda: int_constant("COMPACT_USER_MESSAGES_BUDGET"))

    def __post_init__(self) -> None:
        if self.strategy not in COMPACTION_STRATEGIES:
            object.__setattr__(self, "strategy", "sync")
        if self.strategy == "precompute" and self.precompute_at <= 0:
            object.__setattr__(self, "precompute_at", max(1, int(self.summarize_at * float_constant("COMPACT_PRECOMPUTE_RATIO"))))

    @classmethod
    def for_window(cls, context_tokens: int, clear_cap: int = 0, summary_cap: int = 0,
                   clear_ratio: float | None = None,
                   summary_ratio: float | None = None,
                   reserve_output_tokens: int | None = None, strategy: str = "sync",
                   precompute_ratio: float | None = None, swap_cap: int | None = None,
                   shard_min_tokens: int | None = None,
                   user_messages_budget: int | None = None) -> "CompactionConfig":
        default_clear, default_summary = float_constant("COMPACT_SOFT_RATIO"), float_constant("COMPACT_HARD_RATIO")
        eff_clear = _valid_ratio(default_clear if clear_ratio is None else clear_ratio, default_clear)
        eff_summary = _valid_ratio(default_summary if summary_ratio is None else summary_ratio, default_summary)
        if reserve_output_tokens is None:
            reserve_output_tokens = int_constant("COMPACT_RESERVE_OUTPUT_TOKENS")
        if swap_cap is None:
            swap_cap = int_constant("COMPACT_SWAP_CAP_TOKENS")
        if shard_min_tokens is None:
            shard_min_tokens = int_constant("COMPACT_SHARD_MIN_TOKENS")
        if user_messages_budget is None:
            user_messages_budget = int_constant("COMPACT_USER_MESSAGES_BUDGET")
        clear_at, summarize_at = compute_compaction_thresholds(
            context_tokens,
            clear_ratio=eff_clear,
            summary_ratio=eff_summary,
            reserve_output_tokens=reserve_output_tokens,
            clear_cap=clear_cap,
            summary_cap=summary_cap,
        )
        strategy = strategy if strategy in COMPACTION_STRATEGIES else "sync"
        default_precompute = float_constant("COMPACT_PRECOMPUTE_RATIO")
        eff_precompute = _valid_ratio(default_precompute if precompute_ratio is None else precompute_ratio,
                                      default_precompute)
        precompute_at = 0
        if strategy == "precompute":
            if swap_cap > 0:
                summarize_at = min(summarize_at, swap_cap)
            if clear_at >= summarize_at and eff_clear < eff_summary and summarize_at > 1:
                clear_at = min(summarize_at - 1, max(1, int(summarize_at * (eff_clear / eff_summary))))
            precompute_at = max(1, int(summarize_at * eff_precompute))
        eff_window = context_tokens if context_tokens > 0 else int_constant("DEFAULT_CONTEXT_WINDOW")
        raw_min_reclaim = max(4_000, eff_window // 10)
        clear_at_least = min(raw_min_reclaim, max(1, clear_at // 3)) if clear_at > 0 else raw_min_reclaim
        return cls(clear_at=clear_at, summarize_at=summarize_at, clear_at_least=clear_at_least,
                   policy=WindowPolicy(eff_clear, eff_summary, clear_cap, summary_cap, reserve_output_tokens,
                                       eff_precompute, max(0, swap_cap)),
                   strategy=strategy, precompute_at=precompute_at, shard_min_tokens=shard_min_tokens,
                   user_messages_budget=user_messages_budget)

    def as_sync(self, context_tokens: int) -> "CompactionConfig":
        """The same settings under the synchronous strategy. Subagents never use precompute (Q15), so they get the clear
        and summary points a sync configuration has, not the lead's Swap Point with the clear layer off. Without a
        policy (a hand-built config) or a known window there is nothing to recompute from: the points stay as given."""
        if self.strategy == "sync":
            return self
        plain = replace(self, strategy="sync", precompute_at=0)
        p = self.policy
        if p is None or context_tokens <= 0:
            return plain
        fresh = CompactionConfig.for_window(context_tokens, p.clear_cap, p.summary_cap, clear_ratio=p.clear_ratio,
                                            summary_ratio=p.summary_ratio, reserve_output_tokens=p.reserve_output_tokens)
        return replace(plain, clear_at=fresh.clear_at, summarize_at=fresh.summarize_at,
                       clear_at_least=fresh.clear_at_least)

    def at_window(self, context_tokens: int) -> "CompactionConfig":
        if self.policy is None or context_tokens <= 0:
            return self
        p = self.policy
        fresh = CompactionConfig.for_window(context_tokens, p.clear_cap, p.summary_cap, clear_ratio=p.clear_ratio,
                                            summary_ratio=p.summary_ratio,
                                            reserve_output_tokens=p.reserve_output_tokens, strategy=self.strategy,
                                            precompute_ratio=p.precompute_ratio, swap_cap=p.swap_cap)
        return replace(self, clear_at=fresh.clear_at, summarize_at=fresh.summarize_at,
                       clear_at_least=fresh.clear_at_least, precompute_at=fresh.precompute_at)


_DIGITS = b"0123456789"
_NON_DIGITS = bytes(i for i in range(256) if i not in _DIGITS)
_JSON_ESCAPED_BYTES = b'"\\\b\f\n\r\t'
_DIGITS_AND_JSON_ESCAPED = _DIGITS + _JSON_ESCAPED_BYTES
_NON_SPECIAL_BYTES = bytes(i for i in range(256) if i not in _DIGITS_AND_JSON_ESCAPED)
_ESTIMATE_CHUNK = 16_384
_KNOWN_STR_QUARTERS: dict[str, int] = {
    "": 0,
    "role": 4,
    "content": 7,
    "user": 4,
    "assistant": 9,
    "tool": 4,
    "system": 6,
    "function": 8,
    "tool_calls": 10,
    "id": 2,
    "type": 4,
    "name": 4,
    "arguments": 9,
    "tool_call_id": 12,
}


def text_quarters(text: str) -> int:
    """Return exact quarter-tokens for `text` (additive across concatenated strings)."""
    n = len(text)
    if n == 0:
        return 0
    if text.isascii():
        return n + 3 * len(text.encode("ascii").translate(None, _NON_DIGITS))
    if n <= _ESTIMATE_CHUNK:
        ascii_bytes = text.encode("ascii", "ignore")
        ascii_len = len(ascii_bytes)
        digits = len(ascii_bytes.translate(None, _NON_DIGITS))
        return ascii_len + 3 * digits + 4 * (n - ascii_len)
    ascii_len = 0
    digits = 0
    for i in range(0, n, _ESTIMATE_CHUNK):
        ascii_bytes = text[i : i + _ESTIMATE_CHUNK].encode("ascii", "ignore")
        ascii_len += len(ascii_bytes)
        digits += len(ascii_bytes.translate(None, _NON_DIGITS))
    return ascii_len + 3 * digits + 4 * (n - ascii_len)


def _str_json_body_quarters(text: str) -> int:
    """Exact quarter-tokens for the body of json.dumps(text, ensure_ascii=False) after \\u00xx -> '?'."""
    known = _KNOWN_STR_QUARTERS.get(text)
    if known is not None:
        return known
    n = len(text)
    if text.isascii():
        special = text.encode("ascii").translate(None, _NON_SPECIAL_BYTES)
        if special:
            slen = len(special)
            digits = len(special.translate(None, _NON_DIGITS))
            return n + 3 * digits + (slen - digits)
        return n
    if n <= _ESTIMATE_CHUNK:
        ascii_bytes = text.encode("ascii", "ignore")
        ascii_len = len(ascii_bytes)
        special = ascii_bytes.translate(None, _NON_SPECIAL_BYTES)
        if special:
            slen = len(special)
            digits = len(special.translate(None, _NON_DIGITS))
            return n + 3 * (digits + (n - ascii_len)) + (slen - digits)
        return n + 3 * (n - ascii_len)
    ascii_len = 0
    digits = 0
    escaped = 0
    for i in range(0, n, _ESTIMATE_CHUNK):
        ascii_bytes = text[i : i + _ESTIMATE_CHUNK].encode("ascii", "ignore")
        ascii_len += len(ascii_bytes)
        special = ascii_bytes.translate(None, _NON_SPECIAL_BYTES)
        if special:
            slen = len(special)
            sd = len(special.translate(None, _NON_DIGITS))
            digits += sd
            escaped += slen - sd
    return n + 3 * (digits + (n - ascii_len)) + escaped


def estimate_text(text: str) -> int:
    """ASCII 數字每個 1 token、其他 ASCII 每 4 字元 1 token、非 ASCII 每字元 1 token。
    數字在 BPE 裡幾乎一個數字一個 token（本機 trace 量測：數字密集文字低估約 1.9 倍），沒有 tokenizer 會把一個數字切成多於 1 token。"""
    return text_quarters(text) // 4


def estimate_tokens(messages: list[dict[str, Any]]) -> int:
    return sum(_estimate_message(m) for m in messages)


IMAGE_OMITTED_MARKER = "[image omitted from earlier turn]"


def _is_image_part(part: Any) -> bool:
    return isinstance(part, dict) and part.get("type") == "image_url"


def image_count(content: Any) -> int:
    return sum(1 for p in content if _is_image_part(p)) if isinstance(content, list) else 0


def without_images(content: Any) -> Any:
    """含圖片的 list content 換成純文字：文字段落照順序接起來，每張圖留一行 IMAGE_OMITTED_MARKER。
    沒有圖片的內容原樣回傳。結果是 str，session WAL 的 clear_outputs 才能重播。"""
    n = image_count(content)
    return _with_image_markers(_list_text(content), n) if n else content


def _list_text(content: list[Any]) -> str:
    return "\n".join(t for t in (str(p.get("text") or "") for p in content
                                 if isinstance(p, dict) and p.get("type") == "text") if t)


def _with_image_markers(text: str, images: int) -> str:
    return "\n".join(([text] if text else []) + [IMAGE_OMITTED_MARKER] * images)


_JSON_CONTROL_ESCAPE_RX = re.compile(r"(?<!\\)((?:\\\\)*)\\u00[0-9a-fA-F]{2}")


def _json_quarters_fallback(payload: Any) -> int:
    dumped = json.dumps(payload, ensure_ascii=False)
    if "\\u00" in dumped:
        dumped = _JSON_CONTROL_ESCAPE_RX.sub(r"\1?", dumped)
    return text_quarters(dumped)


def _json_quarters(payload: Any) -> int:
    """Exact quarter-tokens of json.dumps(payload, ensure_ascii=False) after \\u00xx -> '?' without materializing JSON."""
    t = type(payload)
    if t is str:
        known = _KNOWN_STR_QUARTERS.get(payload)
        return 2 + (known if known is not None else _str_json_body_quarters(payload))
    if t is dict:
        n = len(payload)
        if n == 0:
            return 2
        total = 4 * n
        for k, v in payload.items():
            if type(k) is not str:
                return _json_quarters_fallback(payload)
            known = _KNOWN_STR_QUARTERS.get(k)
            total += 2 + (known if known is not None else _str_json_body_quarters(k)) + _json_quarters(v)
        return total
    if t is list or t is tuple:
        n = len(payload)
        if n == 0:
            return 2
        total = 2 * n
        for item in payload:
            total += _json_quarters(item)
        return total
    if payload is None:
        return 4
    if t is bool:
        return 4 if payload else 5
    if t is int:
        s = str(payload)
        return 4 * len(s) - 3 if payload < 0 else 4 * len(s)
    return _json_quarters_fallback(payload)


def _estimate_json(payload: Any) -> int:
    return _json_quarters(payload) // 4


def _estimate_message(message: dict[str, Any]) -> int:
    content = message.get("content")
    n = image_count(content)
    if n and isinstance(content, list):
        rest = [p for p in content if not _is_image_part(p)]
        return _estimate_json({**message, "content": rest}) + 4 + n * int_constant("COMPACT_IMAGE_TOKEN_ESTIMATE")
    return _estimate_json(message) + 4


def _msg_quarters_and_cost(message: dict[str, object]) -> tuple[int | None, int]:
    content = message.get("content")
    n = image_count(content)
    if n and isinstance(content, list):
        rest = [p for p in content if not _is_image_part(p)]
        return None, _estimate_json({**message, "content": rest}) + 4 + n * int_constant("COMPACT_IMAGE_TOKEN_ESTIMATE")
    q = _json_quarters(message)
    if type(message) is dict and type(content) is str:
        for k in message:
            if type(k) is not str:
                return None, q // 4 + 4
        return q, q // 4 + 4
    return None, q // 4 + 4


def _without_private_keys(message: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in message.items() if not k.startswith("_")}


class MessageTokenMemo:
    def __init__(self, *, model_view: bool = False) -> None:
        self._model_view = model_view
        self._entries: dict[int, tuple[dict[str, Any], int, Any, int]] = {}

    def clear(self) -> None:
        self._entries.clear()

    def total(self, messages: list[dict[str, Any]], start: int = 0) -> int:
        entries = self._entries
        total = 0
        for m in islice(messages, start, None):
            entry = entries.get(id(m))
            if entry is None or entry[0] is not m or entry[1] != len(m) or entry[2] is not m.get("content"):
                entry = entries[id(m)] = (m, len(m), m.get("content"), self._estimate(m))
            total += entry[3]
        if len(entries) > 2 * len(messages) + 64:
            self._forget_all_but(messages)
        return total

    def _estimate(self, message: dict[str, Any]) -> int:
        return _estimate_message(_without_private_keys(message) if self._model_view else message)

    def _forget_all_but(self, messages: list[dict[str, Any]]) -> None:
        live = {id(m) for m in messages}
        self._entries = {key: entry for key, entry in self._entries.items() if key in live}


KEPT_TOOLS = ("Skill", "AskUser")


def _result_names(messages: list[dict[str, Any]]) -> dict[int, str]:
    """每則工具結果訊息（索引）-> 發出它的工具名稱：往前找最近一則帶同一個 id 的 assistant tool_calls。
    工具結果自己不帶名稱；本機模型常重用 call id（每輪都是 call_0），所以要依序解析，不能用一張全域的 id 對照表。"""
    bound: dict[str, str] = {}
    out: dict[int, str] = {}
    for i, m in enumerate(messages):
        if m.get("role") == "assistant":
            for tc in m.get("tool_calls") or []:
                bound[str(tc.get("id") or "")] = str((tc.get("function") or {}).get("name") or "")
        elif m.get("role") == "tool":
            out[i] = bound.get(str(m.get("tool_call_id") or ""), "")
    return out


_READ_ROW = re.compile(r"^ *(\d+)\t(.*)$", re.M)
_READ_ROW_LINE = re.compile(r"^ *(\d+)\t")
_NON_WS_RUN = re.compile(r"\S+")
READ_CLEARED_NOTE = ("已讀過並清除以節省上下文；請直接依既有資訊繼續，僅在確實需要特定片段時用 Grep 或小範圍 Read(offset/limit) 查詢，"
                     "勿重複整檔重讀")


def _bounded_digest(text: str, limit: int = 100) -> str:
    """Return the exact same string as ' '.join(text.split())[:limit] without splitting huge inputs."""
    if limit <= 0 or not text:
        return ""
    if len(text) <= limit * 4:
        return " ".join(text.split())[:limit]
    parts: list[str] = []
    used = 0
    for m in _NON_WS_RUN.finditer(text):
        tok = m.group()
        if used:
            parts.append(" ")
            used += 1
            if used >= limit:
                break
        room = limit - used
        if len(tok) >= room:
            parts.append(tok[:room])
            break
        parts.append(tok)
        used += len(tok)
    return "".join(parts)


def _read_row_bounds(content: str, *, need_first_text: bool = False) -> tuple[str, str, str] | None:
    """Return (first_lineno, last_lineno, first_nonempty_text) matching _READ_ROW without findall()."""
    first_num = ""
    first_text = ""
    first_pos = 0
    n = len(content)
    pos = 0
    while pos < n:
        nl = content.find("\n", pos)
        line = content[pos:] if nl == -1 else content[pos:nl]
        m = _READ_ROW_LINE.match(line)
        if m is not None:
            if not first_num:
                first_num = m.group(1)
                first_pos = pos
            if not need_first_text:
                break
            rest = line[m.end():]
            if rest.strip():
                first_text = rest
                break
        if nl == -1:
            break
        pos = nl + 1
    if not first_num:
        return None
    last_num = first_num
    end = n
    while end > first_pos:
        nl = content.rfind("\n", first_pos, end)
        start = first_pos if nl == -1 else nl + 1
        m = _READ_ROW_LINE.match(content[start:end])
        if m is not None:
            last_num = m.group(1)
            break
        if nl == -1:
            break
        end = nl
    return first_num, last_num, first_text


def _result_calls(messages: list[dict[str, Any]], *, include_all_args: bool = False) -> dict[int, tuple[str, dict[str, Any]]]:
    """同 _result_names，但連參數一起：工具結果訊息索引 -> (工具名稱, 呼叫參數)。"""
    bound: dict[str, tuple[str, Any]] = {}
    out: dict[int, tuple[str, dict[str, Any]]] = {}
    for i, m in enumerate(messages):
        if m.get("role") == "assistant":
            for tc in m.get("tool_calls") or []:
                fn = tc.get("function") or {}
                bound[str(tc.get("id") or "")] = (str(fn.get("name") or ""), fn.get("arguments"))
        elif m.get("role") == "tool":
            name, raw = bound.get(str(m.get("tool_call_id") or ""), ("", None))
            out[i] = (name, _tool_args(raw) if (include_all_args or name == "Read") else {})
    return out


def read_cleared_placeholder(
    args: dict[str, Any],
    content: str,
    brief: bool = False,
) -> str:
    """清掉的 Read 輸出：回傳指向原始檔案的結構化 <context-pointer>（不指向 traces/），保留行號範圍與精簡摘錄。"""
    limit = int_constant("COMPACT_READ_DIGEST_CHARS")
    bounds = _read_row_bounds(content, need_first_text=not brief)
    file_path = str(args.get("file_path") or "?")
    if bounds is not None:
        first_num, last_num, first_raw = bounds
        span_nums = f"{first_num}-{last_num}"
        span = f"lines {span_nums}"
        first = _bounded_digest(first_raw, limit) if (not brief and first_raw) else ""
    else:
        span_nums = ""
        span = f"offset={args.get('offset') or 1} limit={args.get('limit') or 'default'}"
        first = _bounded_digest(content, limit) if not brief else ""
    digest = f"{file_path} {span}"
    if not brief:
        room = limit - len(digest) - 3
        if room > 10 and first:
            digest += f"：{first[:room]}"
    if file_path and file_path != "?":
        byte_len = len(content.encode("utf-8", errors="replace"))
        return context_pointer(
            file_path,
            kind="file_read",
            lines=span_nums,
            bytes_count=byte_len,
            preview="" if brief else digest[:limit],
        )
    if brief:
        return f"{_CLEARED_HEAD}；已讀過 {digest[:limit]}]"
    return f"{_CLEARED_HEAD}；{digest[:limit]}；{READ_CLEARED_NOTE}]"


def _unread_results(messages: list[dict[str, Any]]) -> list[int]:
    """模型要求過、還沒讀到的那一批：最後一則 assistant 之後的所有工具結果。沒有 assistant 就沒有要求過的結果。"""
    last = max((i for i, m in enumerate(messages) if m.get("role") == "assistant"), default=len(messages))
    return [i for i in range(last + 1, len(messages)) if messages[i].get("role") == "tool"]


def _tool_occurrences(messages: list[dict[str, Any]]) -> dict[int, int]:
    """Map each tool message index to the 0-based occurrence count of its tool_call_id."""
    counts: dict[str, int] = {}
    out: dict[int, int] = {}
    for i, m in enumerate(messages):
        if m.get("role") == "tool":
            cid = str(m.get("tool_call_id") or "")
            occ = counts.get(cid, 0)
            counts[cid] = occ + 1
            out[i] = occ
    return out


def _resolve_path(path_for: Callable[..., str] | None, call_id: str, occurrence: int) -> str:
    if path_for is None or not call_id:
        return ""
    if getattr(path_for, "_supports_occurrence", False):
        return path_for(call_id, occurrence)
    return path_for(call_id)


OVERSIZED_TOOL_INPUT_CHARS = 4_096
EXTERNALIZABLE_INPUT_TOOLS = frozenset({"Write", "Edit", "MultiEdit", "Bash"})
MAX_TAIL_TOOL_ROUNDS = 6
_SAFE_SPILL_NAME = re.compile(r"[^A-Za-z0-9_.-]+")
_TOOL_ERROR_PREFIXES = (
    "error:",
    "error(",
    "error ",
    "permission denied",
    "invalid arguments",
    "json parse error",
    "parse error",
    "jsondecodeerror",
    "failed:",
)
_DEDUP_STUB_PREFIX = "[already in context:"
_SUMMARY_CONTROL_TAG_RX = re.compile(r"</?\s*(?:conversation-summary|end-of-recovery-header)\s*/?>", re.IGNORECASE)


def sanitize_summary_tags(text: str) -> str:
    """Strip model-emitted summary/recovery boundary tags so wrapping never produces nested or duplicate tags."""
    if not text:
        return text
    cleaned = _SUMMARY_CONTROL_TAG_RX.sub("", text)
    return re.sub(r"\n{3,}", "\n\n", cleaned).strip()


def _is_tool_error_result(content: Any) -> bool:
    text = content_text(content).lstrip()
    if not text:
        return False
    low = text.lower()
    return low.startswith(_TOOL_ERROR_PREFIXES)


def _is_permission_denial_result(content: Any) -> bool:
    low = content_text(content).lstrip().lower()
    return low.startswith("permission denied") or low.startswith("error: [denied_repeat]")


def _is_dedup_stub_result(content: Any) -> bool:
    return content_text(content).lstrip().startswith(_DEDUP_STUB_PREFIX)


def _is_valid_json_object(raw: str) -> bool:
    try:
        parsed = loads_untrusted(raw)
    except ValueError:
        return False
    return isinstance(parsed, dict)


def _pair_tool_calls(messages: Sequence[dict[str, Any]]) -> dict[tuple[int, int], int]:
    """Map (assistant_msg_index, tool_call_index) -> matching tool_result_index sequentially."""
    pairs: dict[tuple[int, int], int] = {}
    open_calls: dict[str, list[tuple[int, int]]] = {}
    for i, m in enumerate(messages):
        role = m.get("role")
        if role == "assistant":
            for j, tc in enumerate(m.get("tool_calls") or ()):
                cid = str(tc.get("id") or "")
                open_calls.setdefault(cid, []).append((i, j))
        elif role == "tool":
            cid = str(m.get("tool_call_id") or "")
            queue = open_calls.get(cid)
            if queue:
                pairs[queue.pop(0)] = i
    return pairs


def _display_spill_path(path: Path, workdir: Path | None) -> str:
    if workdir is not None:
        try:
            rel = path.resolve().relative_to(workdir.resolve())
            return rel.as_posix()
        except (OSError, ValueError):
            pass
    return path.as_posix()


def _spill_tool_input(
    raw_args: str,
    *,
    call_id: str,
    tool_name: str,
    spill_dir: Path | None,
    workdir: Path | None,
) -> str:
    if spill_dir is None:
        return ""
    digest = hashlib.sha256(raw_args.encode("utf-8", errors="replace")).hexdigest()[:12]
    safe_tool = _SAFE_SPILL_NAME.sub("_", tool_name or "tool")[:32]
    safe_id = _SAFE_SPILL_NAME.sub("_", call_id or "call")[:32]
    target = spill_dir / f"tool_input-{safe_tool}-{safe_id}-{digest}.txt"
    try:
        spill_dir.mkdir(parents=True, exist_ok=True)
        if not target.exists():
            target.write_text(raw_args, encoding="utf-8", errors="replace")
    except OSError:
        return ""
    return _display_spill_path(target, workdir)


def _build_externalized_input_stub(
    raw_args: str,
    *,
    tool_name: str,
    reason: str,
    spill_path: str,
    session_path: str,
) -> str:
    byte_len = len(raw_args.encode("utf-8", errors="replace"))
    preview = " ".join(raw_args[:240].split())[:200]
    ptr_path = spill_path or session_path
    ptr = context_pointer(
        ptr_path,
        kind="tool_input",
        bytes_count=byte_len,
        preview=f"{tool_name} args preview: {preview}" if preview else f"{tool_name} oversized args",
    )
    stub: dict[str, Any] = {
        "_externalized": True,
        "tool": tool_name,
        "reason": reason,
        "original_chars": len(raw_args),
        "original_bytes": byte_len,
        "context_pointer": ptr,
    }
    parsed = _tool_args(raw_args)
    target_file = str(parsed.get("file_path") or parsed.get("path") or "").strip()
    if target_file:
        stub["file_path"] = target_file
    return json.dumps(stub, ensure_ascii=False)


def externalize_tool_call_inputs(
    messages: Sequence[dict[str, Any]],
    *,
    max_chars: int = OVERSIZED_TOOL_INPUT_CHARS,
    keep_recent_tool_results: int = 0,
    old_input_tools: Collection[str] = EXTERNALIZABLE_INPUT_TOOLS,
    spill_dir: Path | None = None,
    workdir: Path | None = None,
    session_path: str = "",
    failed_only: bool = False,
) -> tuple[list[dict[str, Any]], int]:
    """Rewrite oversized failed/malformed or old Write/Edit/Bash assistant tool_calls arguments into valid JSON stubs
    with a <context-pointer>, preserving exact assistant.tool_calls <-> tool pairing."""
    out = list(messages)
    if not out:
        return out, 0
    pairs = _pair_tool_calls(out)
    tool_idx = [i for i, m in enumerate(out) if m.get("role") == "tool"]
    kept = max(keep_recent_tool_results, len(_unread_results(out))) if keep_recent_tool_results > 0 else 0
    protected_tools = set(tool_idx[-kept:]) if kept > 0 else set()
    changed = 0

    for i, msg in enumerate(out):
        if msg.get("role") != "assistant":
            continue
        raw_calls = msg.get("tool_calls")
        if not raw_calls:
            continue
        new_calls: list[dict[str, Any]] | None = None
        for j, tc in enumerate(raw_calls):
            fn = tc.get("function") or {}
            raw_args = fn.get("arguments")
            if not isinstance(raw_args, str) or len(raw_args) <= max_chars:
                if new_calls is not None:
                    new_calls.append(tc)
                continue
            existing = _tool_args(raw_args)
            if existing.get("_externalized") is True:
                if new_calls is not None:
                    new_calls.append(tc)
                continue
            tool_name = str(fn.get("name") or "")
            call_id = str(tc.get("id") or "")
            res_idx = pairs.get((i, j))
            res_content = out[res_idx].get("content") if res_idx is not None else None
            is_failed = (res_content is not None and _is_tool_error_result(res_content)) or not _is_valid_json_object(raw_args)
            is_old_write = (
                not failed_only
                and tool_name in old_input_tools
                and res_idx is not None
                and res_idx not in protected_tools
            )
            if not (is_failed or is_old_write):
                if new_calls is not None:
                    new_calls.append(tc)
                continue
            reason = "failed_oversized_input" if is_failed else "cleared_old_input"
            spilled = _spill_tool_input(
                raw_args,
                call_id=call_id,
                tool_name=tool_name,
                spill_dir=spill_dir,
                workdir=workdir,
            )
            stub = _build_externalized_input_stub(
                raw_args,
                tool_name=tool_name,
                reason=reason,
                spill_path=spilled,
                session_path=session_path,
            )
            if len(stub) < len(raw_args) and estimate_text(stub) < estimate_text(raw_args):
                if new_calls is None:
                    new_calls = list(raw_calls[:j])
                new_calls.append({**tc, "function": {**fn, "arguments": stub}})
                changed += 1
            elif new_calls is not None:
                new_calls.append(tc)
        if new_calls is not None:
            out[i] = {**msg, "tool_calls": new_calls}
    return out, changed


def clear_old_tool_outputs(messages: list[dict[str, Any]], keep: int,
                           path_for: Callable[..., str] | None = None,
                           protect: tuple[str, ...] = KEPT_TOOLS,
                           *,
                           spill_dir: Path | None = None,
                           workdir: Path | None = None,
                           session_path: str = "",
                           externalize_inputs: bool = True) -> list[str]:
    tool_idx = [i for i, m in enumerate(messages) if m.get("role") == "tool"]
    occ_by_idx = _tool_occurrences(messages)
    # 保留「最後 keep 筆」與「還沒讀的一批」兩者較大的那段；keep=0（溢位）是內容本來就放不進去，全清
    kept = max(keep, len(_unread_results(messages))) if keep > 0 else 0
    old = tool_idx[:-kept] if kept > 0 else tool_idx
    calls = _result_calls(messages)
    cleared: list[str] = []
    for i in old:
        content = messages[i].get("content") or ""
        call_id = str(messages[i].get("tool_call_id") or "")
        occ = occ_by_idx.get(i, 0)
        name, args = calls.get(i, ("", {}))
        images = image_count(content)
        if images and isinstance(content, list):   # 舊結果裡的圖片一律拿掉（每張約 1k token）；文字也太長時再換成佔位字
            if name in protect:
                continue
            text = _list_text(content)
            if len(text) > int_constant("COMPACT_MIN_CLEAR_CONTENT_CHARS"):
                placeholder = (read_cleared_placeholder(args, text, brief=True) if name == "Read"
                               else cleared_placeholder(_resolve_path(path_for, call_id, occ)))
                text = placeholder if len(placeholder) < len(text) else text
            messages[i] = {**messages[i], "content": _with_image_markers(text, images)}
            cleared.append(call_id)
            continue
        if not isinstance(content, str) or is_cleared(content) or len(content) <= int_constant("COMPACT_MIN_CLEAR_CONTENT_CHARS"):
            continue
        if name in protect:
            continue
        if name == "Read":
            placeholder = read_cleared_placeholder(args, content)
            if estimate_text(placeholder) >= estimate_text(content):   # 中文說明比短的 ASCII 輸出還貴：用短版
                placeholder = read_cleared_placeholder(args, content, brief=True)
        else:
            path = _resolve_path(path_for, call_id, occ)
            line_count = content.count("\n") + 1
            placeholder = cleared_placeholder(path, lines=f"1-{line_count}", bytes_count=len(content.encode("utf-8", "replace")))
        if len(placeholder) < len(content) and estimate_text(placeholder) < estimate_text(content):
            messages[i] = {**messages[i], "content": placeholder}
            cleared.append(call_id)
    if externalize_inputs:
        ext_msgs, ext_count = externalize_tool_call_inputs(
            messages,
            keep_recent_tool_results=keep,
            spill_dir=spill_dir,
            workdir=workdir,
            session_path=session_path,
        )
        if ext_count > 0:
            for idx, (old_m, new_m) in enumerate(zip(messages, ext_msgs)):
                if new_m is not old_m:
                    messages[idx] = new_m
                    for old_tc, new_tc in zip(old_m.get("tool_calls") or (), new_m.get("tool_calls") or ()):
                        if new_tc is not old_tc:
                            cleared.append(str(new_tc.get("id") or ""))
    return cleared


def is_context_overflow(exc: BaseException) -> bool:
    if getattr(exc, "status_code", None) == 413:
        return True
    msg = str(exc).lower()
    return any(k in msg for k in OVERFLOW_MARKERS) and ("token" in msg or "context" in msg or "length" in msg)


_NO_TOOL_NOTE = "This request lists the same tools as the conversation only so the server can reuse its cache; call no tool."


def summary_instruction(extra_instructions: str = "", kept_note: str = "") -> str:
    """SUMMARY_PROMPT with its focus slot filled: the kept-tail note, then the user's /compact instructions.
    With neither, the slot line goes away."""
    hint = "\n".join(x for x in (kept_note, f"Focus: {extra_instructions}" if extra_instructions else "") if x)
    return SUMMARY_PROMPT.replace(FOCUS_HINT_SLOT + "\n", f"{hint}\n" if hint else "")


def _with_instruction(messages: list[dict[str, Any]], instruction: str) -> list[dict[str, Any]]:
    """把摘要指示接在對話後面。最後一則是 user 訊息時併進去，避免連續兩則 user 讓嚴格的 chat template（Llama/Mistral/Qwen）報錯。"""
    if messages and messages[-1].get("role") == "user":
        merged = dict(messages[-1])
        content = merged.get("content")
        if isinstance(content, list):
            merged["content"] = [*content, {"type": "text", "text": instruction}]
        else:
            merged["content"] = f"{content or ''}\n\n{instruction}"
        return [*messages[:-1], merged]
    return [*messages, {"role": "user", "content": instruction}]


def _message_head(message: dict[str, Any], limit: int = 80) -> str:
    content = message.get("content")
    if isinstance(content, list):
        content = " ".join(str(p.get("text") or "") for p in content if isinstance(p, dict))
    head = " ".join(str(content or "").split())
    if not head and message.get("tool_calls"):
        fn = message["tool_calls"][0].get("function") or {}
        head = f"{fn.get('name', '')} {fn.get('arguments', '')}".strip()
    return head[:limit]


def kept_tail_note(first_kept: dict[str, Any] | None, count: int, *, tools_listed: bool = True) -> str:
    """摘要請求裡，告訴模型最新的幾則訊息會逐字留在摘要之後，不必摘要；引出第一則的開頭讓模型找得到起點。
    tools_listed：請求沿用主對話的前綴、列著工具清單（只為了吃快取）時，加一句不要呼叫工具；冷請求不帶工具，不加。"""
    kept = ""
    if first_kept is not None and count > 0:
        kept = (f"The newest {count} messages stay in the conversation word for word after your summary, starting at the "
                f"{first_kept.get('role', 'user')} message that begins {json.dumps(_message_head(first_kept), ensure_ascii=False)}. "
                "Summarize only what comes before that message. ")
    return kept + (_NO_TOOL_NOTE if tools_listed else "")


class SummaryCut(RuntimeError):
    """The summary reply ended before the model finished it (the repetition guard stopped it, or it hit a length limit)."""


class StreamReply(NamedTuple):
    text: str
    called: bool   # the model asked for a tool
    cut: str       # why the stream ended before the model finished ("" when it did not)


# Finish reasons of a stream that stopped before the model was done: the repetition guard (penna.model.client.
# REPETITION_ABORT; this module cannot import it without a module cycle, a test keeps the two equal) and a length limit
# (OpenAI-compatible "length", Anthropic and Gemini "max_tokens").
CUT_FINISH_REASONS = ("repetition_abort", "length", "max_tokens")


def _cut_reason(finish: str) -> str:
    """Why a stream that ended with this finish reason does not hold a finished reply ("" when it does)."""
    if finish == CUT_FINISH_REASONS[0]:
        return "the reply was cut: the repetition guard stopped it (repetition_abort)"
    if finish in CUT_FINISH_REASONS:
        return f"the reply was cut at the output length limit ({finish})"
    return ""


def is_cut_reason(why: str) -> bool:
    """True when `why` (from read_summary_reply) says the reply was cut: the same request would be cut again."""
    return why.startswith("the reply was cut")


async def _read_stream(stream: Any, on_usage: Callable[[int, int, int], None] | None = None,
                       on_first_event: Callable[[], None] | None = None) -> StreamReply:
    """Read a summary reply to its end. A StreamRestart throws away what came before it, the cut mark included."""
    parts: list[str] = []
    called, cut = False, ""
    with without_runaway_cap():   # a long summary is cut only by max_tokens, not by the repetition guard's char cap
        async for e in stream:
            if on_first_event is not None:
                on_first_event()
            if isinstance(e, ev.TextDelta):
                parts.append(e.text)
            elif isinstance(e, ev.StreamRestart):
                parts.clear()
                called, cut = False, ""
            elif isinstance(e, ev.ToolCallStart):
                called = True
            elif isinstance(e, ev.StreamDone):
                cut = _cut_reason(e.finish_reason)
            elif isinstance(e, ev.Usage) and on_usage is not None:
                on_usage(e.prompt_tokens, e.completion_tokens, e.cached_tokens)
    return StreamReply("".join(parts).strip(), called, cut)


async def summarize(model: "ModelClient", system_prompt: str, messages: list[dict[str, Any]], extra_instructions: str = "",
                    on_usage: Callable[[int, int], None] | None = None, instruction: str | None = None) -> str:
    req = [{"role": "system", "content": system_prompt},
           *_with_instruction(messages, summary_instruction(extra_instructions) if instruction is None else instruction)]
    record = None if on_usage is None else lambda p, c, _cached: on_usage(p, c)
    reply = await _read_stream(model.stream(req, []), record)
    if reply.cut:
        raise SummaryCut(f"摘要被截斷：{reply.cut}")
    if not reply.text:
        raise RuntimeError("模型回傳空白摘要")
    return reply.text


async def summarize_on_main_prefix(model: "ModelClient", main_messages: list[dict[str, Any]], tools: list[dict[str, Any]],
                                   instruction: str, on_usage: Callable[[int, int, int], None] | None = None) -> str | None:
    """摘要請求 = 主對話下一次會送的請求（含系統提示）加一段摘要指示，工具清單也一樣：伺服器的前綴快取整段都吃得到。
    最後一則是還沒送過的 user 訊息時把指示併進去（不產生連續兩則 user）。模型還是回了工具呼叫、空白，或回覆被截斷
    （重複迴圈保護中止、長度上限）就回傳 None，由呼叫端退回冷請求。"""
    reply = await _read_stream(model.stream(_with_instruction(main_messages, instruction), tools), on_usage)
    return None if reply.called or reply.cut or not reply.text else reply.text


def join_instruction(messages: list[dict[str, Any]], instruction: str) -> list[dict[str, Any]]:
    """The rule that puts an instruction after a conversation (no two user messages in a row), under its public name."""
    return _with_instruction(messages, instruction)


async def read_summary_reply(model: "ModelClient", request: list[dict[str, Any]], tools: list[dict[str, Any]],
                             on_usage: Callable[[int, int, int], None] | None = None,
                             on_first_event: Callable[[], None] | None = None) -> tuple[str, str]:
    """One summary request of the precompute strategy. Returns (text, "") or ("", why the reply does not count):
    the model called a tool, wrote nothing, or the reply was cut (the repetition guard stopped it, or a length limit)."""
    reply = await _read_stream(model.stream(request, tools), on_usage, on_first_event)
    if reply.called:
        return "", "the model called a tool"
    if reply.cut:
        return "", reply.cut
    return (reply.text, "") if reply.text else ("", "the reply was empty")


def _turn_starts(messages: list[dict[str, Any]]) -> list[int]:
    return [i for i, m in enumerate(messages) if i > 0 and m.get("role") in ("user", "assistant")]


def _suffix_tokens(messages: list[dict[str, Any]]) -> list[int]:
    suffix = [0] * (len(messages) + 1)
    for i in range(len(messages) - 1, -1, -1):
        suffix[i] = suffix[i + 1] + _estimate_message(messages[i])
    return suffix


def _tool_round_count(messages: Sequence[dict[str, Any]], start: int) -> int:
    return sum(1 for m in islice(messages, start, None)
               if m.get("role") == "assistant" and m.get("tool_calls"))


def select_recent_tail(
    messages: list[dict[str, Any]],
    keep_turns: int,
    max_tokens: int = 0,
    *,
    max_tail_rounds: int = MAX_TAIL_TOOL_ROUNDS,
) -> list[dict[str, Any]]:
    if keep_turns <= 0 or not messages:
        return []
    suffix = _suffix_tokens(messages) if max_tokens > 0 else None

    def fits(start: int) -> bool:
        if suffix is not None and suffix[start] > max_tokens:
            return False
        if max_tail_rounds > 0 and _tool_round_count(messages, start) > max_tail_rounds:
            return False
        return True

    user_starts = [i for i in _turn_starts(messages) if messages[i].get("role") == "user"]
    turn_starts = [i for i in _turn_starts(messages)
                   if messages[i].get("role") == "user" or messages[i].get("tool_calls")]
    if max_tokens > 0:
        fallback_starts = turn_starts
    elif max_tail_rounds > 0 and user_starts:
        fallback_starts = turn_starts[-max(keep_turns, max_tail_rounds):]
    else:
        fallback_starts = turn_starts[-keep_turns:]
    candidates = list(dict.fromkeys(user_starts[-keep_turns:] + fallback_starts))
    # 還沒讀的那一輪（最後一則 assistant 與它的結果）一定要在尾段裡：後面接的插話或背景通知不能讓尾段從它之後開始；
    # 這一輪自己就放不進預算時寧可超出預算，也不丟掉（一般壓縮已先用 fit_tool_results 縮過；溢位時沒有，那時只靠截短與清除）。
    last_assistant = max((i for i, m in enumerate(messages) if m.get("role") == "assistant"), default=None)
    unread_round = last_assistant if _unread_results(messages) else None
    if unread_round is not None:
        candidates = [i for i in candidates if i <= unread_round]
    start = next((i for i in candidates if fits(i)), unread_round)
    return [] if start is None else [dict(m) for m in messages[start:]]


def _denial_signature(tc: dict[str, Any], result_content: Any) -> tuple[str, str, str]:
    fn = tc.get("function") or {}
    name = str(fn.get("name") or "")
    raw_args = str(fn.get("arguments") or "")
    parsed = _tool_args(raw_args)
    canon_args = json.dumps(parsed, sort_keys=True, separators=(",", ":"), ensure_ascii=False) if parsed else raw_args.strip()
    first_line = (content_text(result_content).strip().splitlines() or [""])[0][:160].lower()
    return name, canon_args, first_line


def _drop_dangling_stripped_assistants(blocks: list[tuple[list[dict[str, Any]], bool]]) -> list[dict[str, Any]]:
    """Drop stripped-to-plain assistant messages that would end the tail or create adjacent assistant messages."""
    while True:
        removed = False
        for idx in range(len(blocks) - 1, -1, -1):
            _, is_stripped = blocks[idx]
            if not is_stripped:
                continue
            prev_role = blocks[idx - 1][0][-1].get("role") if idx > 0 else None
            next_role = blocks[idx + 1][0][0].get("role") if idx + 1 < len(blocks) else None
            if next_role is None or prev_role == "assistant" or next_role == "assistant":
                del blocks[idx]
                removed = True
                break
        if not removed:
            break
    return [m for block, _ in blocks for m in block]


def strip_tail_noise(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Strip redundant [already in context:...] dedup-stub pairs and repeated identical permission-denial pairs
    from a kept compaction tail while preserving strict assistant.tool_calls <-> tool pairing and never introducing
    adjacent user messages, adjacent assistant messages, or a dangling assistant message at the end."""
    if not messages:
        return []
    seen_denials: set[tuple[str, str, str]] = set()
    kept_blocks: list[tuple[list[dict[str, Any]], bool]] = []
    i = 0
    n = len(messages)
    while i < n:
        msg = messages[i]
        raw_calls = msg.get("tool_calls") if msg.get("role") == "assistant" else None
        if not raw_calls:
            kept_blocks.append(([dict(msg)], False))
            i += 1
            continue
        call_ids = [str(tc.get("id") or "") for tc in raw_calls]
        end = i + 1 + len(call_ids)
        following = messages[i + 1 : end]
        if (
            len(following) != len(call_ids)
            or any(m.get("role") != "tool" for m in following)
            or [str(m.get("tool_call_id") or "") for m in following] != call_ids
        ):
            kept_blocks.append(([dict(msg)], False))
            i += 1
            continue

        kept_calls: list[dict[str, Any]] = []
        kept_tools: list[dict[str, Any]] = []
        for tc, tool_msg in zip(raw_calls, following):
            res = tool_msg.get("content")
            if _is_dedup_stub_result(res):
                continue
            if _is_permission_denial_result(res):
                sig = _denial_signature(tc, res)
                if sig in seen_denials:
                    continue
                seen_denials.add(sig)
            kept_calls.append(dict(tc))
            kept_tools.append(dict(tool_msg))

        if kept_calls:
            kept_blocks.append(([{**msg, "tool_calls": kept_calls}, *kept_tools], False))
        else:
            has_text = bool(content_text(msg.get("content")).strip())
            if has_text:
                plain = {k: v for k, v in msg.items() if k != "tool_calls"}
                kept_blocks.append(([plain], True))
            else:
                prev_is_user = bool(kept_blocks) and kept_blocks[-1][0][-1].get("role") == "user"
                next_is_user = end < n and messages[end].get("role") == "user"
                if prev_is_user and next_is_user:
                    kept_blocks.append(([dict(msg), *(dict(t) for t in following)], False))
        i = end

    return _drop_dangling_stripped_assistants(kept_blocks)



def _shorten_text(text: str, head: int | None = None, tail: int | None = None) -> str:
    head = int_constant("COMPACT_SHRINK_HEAD_CHARS") if head is None else head
    tail = int_constant("COMPACT_SHRINK_TAIL_CHARS") if tail is None else tail
    if len(text) <= head + tail + 100:
        return text
    cut = len(text) - head - tail
    return f"{text[:head]}\n…[省略 {cut} 字]…\n{text[-tail:]}"


def _preview(text: str, head: int, path: str) -> str:
    short = _shorten_text(text, head, head // 2)
    if short == text or not path:
        return short
    ptr = context_pointer(path, kind="tool_output", bytes_count=len(text.encode("utf-8", "replace")))
    return f"{short}\n{ptr}"


def _shrink_unread_results(
    messages: list[dict[str, object]],
    ordered_unread: list[int],
    start: int,
    max_tokens: int,
    original: dict[int, str],
    paths: dict[int, str],
    names: dict[int, str],
    shortened: list[str],
) -> int:
    shrink_head = int_constant("COMPACT_SHRINK_HEAD_CHARS")
    tail_total = estimate_tokens(messages[start:])
    for head in (shrink_head, shrink_head // 4, shrink_head // 20, 0):
        for i in ordered_unread:
            if tail_total <= max_tokens:
                return tail_total
            if head == 0 and names.get(i) == "Read":   # 剛讀到的檔案至少留一段摘錄：換成空白佔位字只會逼模型立刻重讀
                continue
            text = cleared_placeholder(paths[i]) if head == 0 else _preview(original[i], head, paths[i])
            current = messages[i]["content"]
            if not isinstance(current, str) or len(text) < len(current):   # 還帶圖片的結果：換成文字就是縮短
                old_est = _estimate_message(messages[i]) if i >= start else 0
                updated = {**messages[i], "content": text}
                messages[i] = updated
                if i >= start:
                    tail_total += _estimate_message(updated) - old_est
                call_id = str(messages[i].get("tool_call_id") or "")
                if call_id not in shortened:
                    shortened.append(call_id)
    return tail_total


def fit_tool_results(messages: list[dict[str, Any]], max_tokens: int,
                     path_for: Callable[..., str] | None = None,
                     *,
                     spill_dir: Path | None = None,
                     workdir: Path | None = None,
                     session_path: str = "") -> list[str]:
    """最新一輪（最後一則 assistant、它發出的工具結果，與其後的訊息）放進 max_tokens：太大時把還沒讀的那批結果
    由大到小換成頭尾預覽加完整輸出的路徑，直到放得進；一輪預覽還不夠就逐級縮短，最後才換成只剩路徑的佔位字。
    同時先將任何過大且失敗／格式毀損的 assistant.tool_calls 參數外部化為合法 JSON 佔位。回傳被縮短的 call id。"""
    shortened: list[str] = []
    ext_msgs, ext_count = externalize_tool_call_inputs(
        messages,
        failed_only=True,
        spill_dir=spill_dir,
        workdir=workdir,
        session_path=session_path,
    )
    if ext_count > 0:
        for idx, (old_m, new_m) in enumerate(zip(messages, ext_msgs)):
            if new_m is not old_m:
                messages[idx] = new_m
                for old_tc, new_tc in zip(old_m.get("tool_calls") or (), new_m.get("tool_calls") or ()):
                    if new_tc is not old_tc:
                        cid = str(new_tc.get("id") or "")
                        if cid and cid not in shortened:
                            shortened.append(cid)

    unread = [i for i in _unread_results(messages)
              if isinstance(messages[i].get("content"), str) or image_count(messages[i].get("content"))]
    if not unread:
        return shortened
    occ_by_idx = _tool_occurrences(messages)
    start = max(i for i, m in enumerate(messages) if m.get("role") == "assistant")
    original = {i: str(without_images(messages[i]["content"])) for i in unread}
    weight = {i: len(original[i]) + image_count(messages[i]["content"]) * int_constant("COMPACT_IMAGE_TOKEN_ESTIMATE") * 4 for i in unread}
    paths = {i: _resolve_path(path_for, str(messages[i].get("tool_call_id") or ""), occ_by_idx.get(i, 0)) for i in unread}
    names = _result_names(messages)
    ordered_unread = sorted(unread, key=lambda n: weight[n], reverse=True)
    tail_total = _shrink_unread_results(messages, ordered_unread, start, max_tokens, original, paths, names, shortened)
    if tail_total > max_tokens:
        tail_ext, tail_ext_count = externalize_tool_call_inputs(
            messages[start:],
            keep_recent_tool_results=0,
            spill_dir=spill_dir,
            workdir=workdir,
            session_path=session_path,
        )
        if tail_ext_count > 0:
            for offset, (old_m, new_m) in enumerate(zip(messages[start:], tail_ext)):
                if new_m is not old_m:
                    messages[start + offset] = new_m
                    for old_tc, new_tc in zip(old_m.get("tool_calls") or (), new_m.get("tool_calls") or ()):
                        if new_tc is not old_tc:
                            cid = str(new_tc.get("id") or "")
                            if cid and cid not in shortened:
                                shortened.append(cid)
    return shortened


def shorten_message(message: dict[str, Any], head: int | None = None) -> dict[str, Any]:
    """過長的文字只留頭（head 字）尾（head/2 字）。工具呼叫的參數改成一段仍是合法 JSON 的說明
    （本機模型的 chat template 會解析它）。"""
    head = int_constant("COMPACT_SHRINK_HEAD_CHARS") if head is None else head
    tail = head // 2
    content = message.get("content")
    new_content = content
    if image_count(content):   # 圖片換成一行說明；文字段落接成字串後照常截短
        new_content = without_images(content)
    if isinstance(new_content, str):
        new_content = _shorten_text(new_content, head, tail)
    elif isinstance(new_content, list):
        changed_parts = False
        rebuilt_parts = []
        for part in new_content:
            if isinstance(part, dict) and part.get("type") == "text" and isinstance(part.get("text"), str):
                shortened = _shorten_text(part["text"], head, tail)
                if shortened is not part["text"]:
                    changed_parts = True
                    rebuilt_parts.append({**part, "text": shortened})
                    continue
            rebuilt_parts.append(part)
        if changed_parts:
            new_content = rebuilt_parts

    raw_calls = message.get("tool_calls")
    new_calls = raw_calls
    if raw_calls:
        changed_calls = False
        rebuilt_calls = []
        for c in raw_calls:
            fn = c.get("function") or {}
            args = str(fn.get("arguments") or "")
            if len(args) > head:
                changed_calls = True
                rebuilt_calls.append({
                    **c,
                    "function": {**fn, "arguments": json.dumps({"truncated_arguments": args[:head]}, ensure_ascii=False)},
                })
            else:
                rebuilt_calls.append(c)
        if changed_calls:
            new_calls = rebuilt_calls

    if new_content is content and new_calls is raw_calls:
        return message
    m = dict(message)
    if new_content is not content:
        m["content"] = new_content
    if new_calls is not raw_calls:
        m["tool_calls"] = new_calls
    return m


def shrink_for_summary(messages: list[dict[str, Any]], max_tokens: int, *, session_path: str = "") -> list[dict[str, Any]]:
    if max_tokens <= 0 or estimate_tokens(messages) <= max_tokens:
        return messages
    out = [shorten_message(m) for m in messages]
    suffix = _suffix_tokens(out)
    if suffix[0] <= max_tokens:
        return out
    starts = _turn_starts(out)
    note_cost = 60
    start = next((i for i in starts if suffix[i] + note_cost <= max_tokens), starts[-1] if starts else 0)
    if session_path:
        note = context_pointer(session_path, kind="conversation_history", messages=f"1-{start}",
                               preview=f"Omitted {start} earlier message(s) during summary compaction.")
    else:
        note = f"[較早的 {start} 則訊息太長，摘要時省略；完整內容在對話存檔]"
    rest = out[start:]
    rest_tokens = suffix[start]
    shrink_head = int_constant("COMPACT_SHRINK_HEAD_CHARS")
    for head in (shrink_head // 4, shrink_head // 20):
        if rest_tokens + note_cost <= max_tokens:
            break
        rest = [shorten_message(m, head) for m in messages[start:]]
        rest_tokens = estimate_tokens(rest)
    if rest and rest[0].get("role") == "user":   # 不產生兩則連續的 user 訊息（嚴格的 chat template 會報錯）
        first_content = rest[0].get("content")
        if isinstance(first_content, list):
            merged_content: Any = [{"type": "text", "text": note}, *first_content]
        else:
            merged_content = f"{note}\n\n{first_content or ''}"
        return [{**rest[0], "content": merged_content}, *rest[1:]]
    return [{"role": "user", "content": note}, *rest]


@dataclass(frozen=True)
class KeptItem:
    kind: Literal["skill", "ask"]
    key: str
    text: str
    question: str = ""
    options: tuple[str, ...] = ()
    call_id: str = ""

    @property
    def slot(self) -> str:
        if self.kind == "skill":
            return f"skill:{self.key}"
        digest = hashlib.sha1(f"{self.question}\0{self.text}".encode("utf-8"), usedforsecurity=False).hexdigest()
        return f"ask:{self.call_id}:{digest[:12]}"


_BLOCK_TAGS = "kept-skill|kept-answer|kept-context|question|answer|options"
_ESC = re.compile(rf"<(\\*)/({_BLOCK_TAGS})>")
_UNESC = re.compile(rf"<\\(\\*)/({_BLOCK_TAGS})>")
_SKILL_RX = re.compile(r'<kept-skill name="([^"]*)"(?: tool_call_id="([^"]*)")?>\n(.*?)\n</kept-skill>', re.S)
_ASK_RX = re.compile(r'<kept-answer tool_call_id="([^"]*)">\n<question>\n(.*?)\n</question>\n'
                     r'(?:<options>(.*?)</options>\n)?<answer>\n(.*?)\n</answer>\n</kept-answer>', re.S)
_COMMAND_SKILL_RX = re.compile(r'<skill name="([^"]*)">\n(.*?)\n</skill>', re.S)
_COMMAND_MARK = "載入了 skill「"


def _esc(text: str) -> str:
    return _ESC.sub(lambda m: f"<\\{m.group(1)}/{m.group(2)}>", text)


def _unesc(text: str) -> str:
    return _UNESC.sub(lambda m: f"<{m.group(1)}/{m.group(2)}>", text)


def _tool_args(raw: str | dict[str, Any] | None) -> dict[str, Any]:
    try:
        data = loads_untrusted(raw) if isinstance(raw, str) else raw
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def collect_kept(messages: list[dict[str, Any]]) -> list[KeptItem]:
    calls: dict[str, tuple[str, dict[str, Any]]] = {}
    items: dict[str, KeptItem] = {}

    def put(item: KeptItem) -> None:
        items.pop(item.slot, None)
        items[item.slot] = item

    for m in messages:
        role, content = m.get("role"), m.get("content")
        if role == "assistant":
            for tc in m.get("tool_calls") or []:
                fn = tc.get("function") or {}
                calls[str(tc.get("id") or "")] = (str(fn.get("name") or ""), _tool_args(fn.get("arguments")))
        elif role == "tool" and isinstance(content, str):
            call_id = str(m.get("tool_call_id") or "")
            name, args = calls.get(call_id, ("", {}))
            if name == "Skill" and not content.startswith("Error:"):
                put(KeptItem("skill", str(args.get("name") or "").strip() or call_id, content, call_id=call_id))
            elif name == "AskUser":
                qs = [q for q in _as_list(args.get("questions")) if isinstance(q, dict)]
                put(KeptItem("ask", call_id, content, question="\n".join(str(q.get("question") or "") for q in qs),
                             options=tuple(str(o.get("label") or "") for q in qs for o in _as_list(q.get("options"))
                                           if isinstance(o, dict)),
                             call_id=call_id))
        elif role == "user" and isinstance(content, str) and _COMMAND_MARK in content:
            for skill_name, body in _COMMAND_SKILL_RX.findall(content):
                put(KeptItem("skill", skill_name, body))
    return list(items.values())


def _as_list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _kept_options(raw: str) -> tuple[str, ...]:
    """The options of a kept answer. The text comes out of a header message, which can carry a block a summary or the
    user wrote, so anything that is not a JSON list is dropped (the answer itself is kept)."""
    try:
        data = loads_untrusted(raw)
    except ValueError:
        return ()
    return tuple(str(o) for o in data) if isinstance(data, list) else ()


def parse_kept(messages: list[dict[str, Any]]) -> list[KeptItem]:
    items: list[KeptItem] = []
    for m in messages:
        content = m.get("content")
        if m.get("role") != "user" or not isinstance(content, str) or not content.startswith("<conversation-summary>"):
            continue
        start, end = content.find("<kept-context>"), content.find("</kept-context>")
        if start == -1 or end == -1:
            continue
        block = content[start:end]
        found: list[tuple[int, KeptItem]] = []
        for hit in _SKILL_RX.finditer(block):
            found.append((hit.start(), KeptItem("skill", html.unescape(hit.group(1)), _unesc(hit.group(3)),
                                                call_id=html.unescape(hit.group(2) or ""))))
        for hit in _ASK_RX.finditer(block):
            options = _kept_options(_unesc(hit.group(3))) if hit.group(3) else ()
            found.append((hit.start(), KeptItem("ask", html.unescape(hit.group(1)), _unesc(hit.group(4)),
                                                question=_unesc(hit.group(2)), options=options,
                                                call_id=html.unescape(hit.group(1)))))
        items += [item for _, item in sorted(found, key=lambda t: t[0])]
    return items


def merge_kept(*groups: list[KeptItem]) -> list[KeptItem]:
    merged: dict[str, KeptItem] = {}
    for group in groups:
        for item in group:
            merged.pop(item.slot, None)
            merged[item.slot] = item
    return list(merged.values())


def _render_kept(item: KeptItem) -> str:
    if item.kind == "skill":
        call = f' tool_call_id="{html.escape(item.call_id, quote=True)}"' if item.call_id else ""
        return f'<kept-skill name="{html.escape(item.key, quote=True)}"{call}>\n{_esc(item.text)}\n</kept-skill>'
    options = f"<options>{_esc(json.dumps(list(item.options), ensure_ascii=False))}</options>\n" if item.options else ""
    return (f'<kept-answer tool_call_id="{html.escape(item.call_id, quote=True)}">\n'
            f"<question>\n{_esc(item.question)}\n</question>\n{options}<answer>\n{_esc(item.text)}\n</answer>\n"
            "</kept-answer>")


def _label(item: KeptItem) -> str:
    if item.kind == "skill":
        return f'skill "{item.key}"'
    return "the user's answer to \"" + (" ".join(item.question.split())[:60] or item.call_id) + "\""


KEPT_INTRO = ("The skill instructions that were loaded and the user's own answers to your questions are carried over "
              "word for word from the compacted conversation. Keep following them.")


def kept_context(items: list[KeptItem], budget: int, path_for: Callable[[str], str] | None = None,
                 sources: str = "") -> str:
    if not items:
        return ""
    blocks = [_render_kept(i) for i in items]
    costs = [estimate_text(b) for b in blocks]
    keep = [n for n, cost in enumerate(costs) if cost <= budget]
    total = sum(costs[n] for n in keep)
    while keep and total > budget:
        total -= costs[keep.pop(0)]
    parts = ["<kept-context>", *([KEPT_INTRO, *(blocks[n] for n in keep)] if keep else [])]
    dropped = [item for n, item in enumerate(items) if n not in keep]
    if dropped:
        paths = [path_for(i.call_id) if path_for is not None and i.call_id else "" for i in dropped]
        shown = [f"{_label(i)} (full text: {p})" if p else _label(i) for i, p in zip(dropped, paths)]
        where = " The rest are in the original record named below." if sources and not all(paths) else ""
        parts.append(f"[{len(dropped)} item(s) did not fit the budget and were left out: "
                     f"{'; '.join(shown)}.{where}]")
    parts.append("</kept-context>")
    return "\n".join(parts)


_ERROR_KEYWORDS = ("error", "traceback", "exception", "failed")
_TRUNCATION_BUDGETS = ((600, 300), (200, 120), (80, 60), (0, 0))
_MUTATING_FILE_TOOLS = frozenset({"Write", "Edit", "MultiEdit", "DocumentWrite"})
_STRUCTURED_STATE_RX = re.compile(r"<structured-state>\n?(.*?)\n?</structured-state>", re.S)
_KEY_FILE_SUFFIXES = frozenset({".pem", ".key", ".p12", ".pfx"})
_SSH_KEY_PREFIXES = ("id_rsa", "id_ed25519", "id_ecdsa", "id_dsa")
_REHYDRATED_ESC = re.compile(r"<(\\*)/(rehydrated-files|rehydrated-file)>")
_OUTLINE_LINE_RX = re.compile(
    r"^(?:"
    r"[ \t]{0,4}(?:async\s+)?def\s+\w+"
    r"|[ \t]{0,4}class\s+\w+"
    r"|(?:export\s+)?(?:default\s+)?(?:async\s+)?function\s+\w+"
    r"|(?:export\s+)?(?:const|let|var|type|interface|enum)\s+\w+"
    r"|(?:pub(?:\([^)]*\))?\s+)?(?:async\s+)?(?:fn|struct|enum|trait|impl|mod)\s+\w+"
    r"|func\s+(?:\([^)]+\)\s+)?\w+"
    r"|#{1,4}\s+\S"
    r")"
)
_REHYDRATE_MAX_OUTLINE_LINES = 30
_REHYDRATE_MAX_DIFF_CHARS = 400
_REHYDRATE_GIT_TIMEOUT_S = 2.0


def _norm_segment(name: str) -> str:
    return name.split(":", 1)[0].rstrip(" .").lower()


def normalize_modified_path(raw: str, workdir: Path | None = None) -> str:
    """Normalize a tool file_path for deduplication (POSIX slashes, no leading './')."""
    s = str(raw or "").strip()
    if not s or s.lower() == "none":
        return ""
    if workdir is not None:
        raw_p = Path(s)
        if raw_p.is_absolute():
            for base in (workdir, workdir.resolve()):
                try:
                    s = Path(os.path.normpath(s)).relative_to(Path(os.path.normpath(str(base)))).as_posix()
                    break
                except ValueError:
                    continue
    s = s.replace("\\", "/")
    norm = posixpath.normpath(s)
    if norm == ".":
        return ""
    return norm


def _parse_prior_modified_files(messages: Sequence[Mapping[str, object]], workdir: Path | None = None) -> list[str]:
    """Extract modified_files lists from prior compaction <structured-state> headers (most-recent-first)."""
    prior: list[str] = []
    for m in messages:
        if m.get("role") != "user":
            continue
        text = content_text(m.get("content")).lstrip()
        if not text.startswith(("<conversation-summary>", "<structured-state>")):
            continue
        if RECOVERY_HEADER_END in text:
            text, _, _ = text.partition(RECOVERY_HEADER_END)
        hit = _STRUCTURED_STATE_RX.search(text)
        if hit is None:
            continue
        in_mod = False
        for line in hit.group(1).splitlines():
            stripped = line.strip()
            if stripped == "modified_files:":
                in_mod = True
                continue
            if in_mod:
                if stripped.endswith(":") and not stripped.startswith("-"):
                    break
                if stripped.startswith("- "):
                    entry = stripped[2:].strip()
                    if entry and entry.lower() != "none":
                        norm = normalize_modified_path(entry, workdir)
                        if norm:
                            prior.append(norm)
    return prior


def _extract_modified_files_from_calls(
    messages: Sequence[Mapping[str, object]],
    calls: Mapping[int, tuple[str, Mapping[str, object]]],
    *,
    extra: Iterable[str] = (),
    workdir: Path | None = None,
) -> list[str]:
    ordered: dict[str, None] = {}

    def touch(raw: str) -> None:
        norm = normalize_modified_path(raw, workdir)
        if norm:
            ordered.pop(norm, None)
            ordered[norm] = None

    for item in reversed(list(extra)):
        touch(item)

    for i, m in enumerate(messages):
        role = m.get("role")
        if role == "user":
            for prior_path in reversed(_parse_prior_modified_files([m], workdir)):
                touch(prior_path)
            continue
        if role != "tool":
            continue
        content = content_text(m.get("content"))
        if content.startswith("Error"):
            continue
        name, args = calls.get(i, ("", {}))
        if name in _MUTATING_FILE_TOOLS:
            target = str(args.get("file_path") or args.get("path") or "").strip()
            if target:
                touch(target)

    return list(reversed(ordered))


def extract_modified_files(
    messages: Sequence[dict[str, Any]],
    *,
    extra: Iterable[str] = (),
    workdir: Path | None = None,
) -> list[str]:
    """Return deduplicated normalized modified file paths ordered most-recently-modified first.

    Carries forward modified_files from prior <structured-state> compaction headers.
    """
    msg_list = list(messages)
    calls = _result_calls(msg_list, include_all_args=True)
    return _extract_modified_files_from_calls(msg_list, calls, extra=extra, workdir=workdir)


def extract_tail_file_paths(tail: Sequence[dict[str, Any]], *, workdir: Path | None = None) -> set[str]:
    """Paths already read verbatim or modified inside recent_tail (used to dedup post-compaction rehydration)."""
    if not tail:
        return set()
    msg_list = list(tail)
    calls = _result_calls(msg_list, include_all_args=True)
    answered_ids: set[str] = set()
    paths: set[str] = set()
    for i, m in enumerate(msg_list):
        if m.get("role") != "tool":
            continue
        answered_ids.add(str(m.get("tool_call_id") or ""))
        content = content_text(m.get("content"))
        if content.startswith("Error"):
            continue
        name, args = calls.get(i, ("", {}))
        if name in _MUTATING_FILE_TOOLS:
            target = str(args.get("file_path") or args.get("path") or "").strip()
            norm = normalize_modified_path(target, workdir)
            if norm:
                paths.add(norm)
        elif name == "Read" and not is_cleared(content) and "[TRUNCATED:" not in content:
            target = str(args.get("file_path") or args.get("path") or "").strip()
            norm = normalize_modified_path(target, workdir)
            if norm:
                paths.add(norm)
    for m in msg_list:
        if m.get("role") != "assistant":
            continue
        for tc in m.get("tool_calls") or []:
            cid = str(tc.get("id") or "")
            if cid in answered_ids:
                continue
            fn = tc.get("function") or {}
            if str(fn.get("name") or "") in _MUTATING_FILE_TOOLS:
                args = _tool_args(fn.get("arguments"))
                target = str(args.get("file_path") or args.get("path") or "").strip()
                norm = normalize_modified_path(target, workdir)
                if norm:
                    paths.add(norm)
    return paths


@dataclass(frozen=True)
class RehydratedFile:
    path: str
    mode: Literal["full", "diff", "outline_pointer"]
    line_count: int
    content: str
    tokens: int


@dataclass(frozen=True)
class RehydrationResult:
    files: tuple[RehydratedFile, ...]
    total_tokens: int
    skipped: tuple[str, ...]


def compute_rehydration_budget(*, window: int, summarize_at: int, before_msgs: int, overflow: bool) -> int:
    """Adaptive token budget for post-compaction file rehydration (0 on overflow or unknown window)."""
    if overflow or window <= 0:
        return 0
    return max(0, min(int(window * 0.10), int(summarize_at * 0.10), int(before_msgs * 0.15)))


def _is_sensitive_filename(name: str) -> bool:
    if is_secret_env_name(name):
        return True
    norm = _norm_segment(name)
    if not norm:
        return False
    suffix = Path(norm).suffix
    if suffix in _KEY_FILE_SUFFIXES:
        return True
    if norm.startswith(_SSH_KEY_PREFIXES):
        return True
    if "credentials" in norm or "secret" in norm:
        return True
    return False


def _is_sensitive_rehydration_path(candidate: Path, resolved: Path, rel_path: Path) -> bool:
    if _is_sensitive_filename(candidate.name) or _is_sensitive_filename(resolved.name):
        return True
    rel_parts = [_norm_segment(p) for p in rel_path.parts]
    if ".git" in rel_parts:
        return True
    if any(a == ".penna" and b == "settings.local.json" for a, b in itertools.pairwise(rel_parts)):
        return True
    cand_parts = [_norm_segment(p) for p in candidate.parts]
    if any(a == ".penna" and b == "settings.local.json" for a, b in itertools.pairwise(cand_parts)):
        return True
    return False


def _cap_oversized_lines(lines: list[str], max_line_chars: int) -> str:
    cap = max(80, max_line_chars)
    out: list[str] = []
    for line in lines:
        if len(line) > cap:
            out.append(f"{line[:max(cap - 80, 40)]} ... [line cut: it has {len(line)} chars; the rest is not shown]")
        else:
            out.append(line)
    return "\n".join(out)


def _extract_outline(lines: list[str], *, max_lines: int = _REHYDRATE_MAX_OUTLINE_LINES) -> list[str]:
    out: list[str] = []
    for lineno, line in enumerate(lines, 1):
        if _OUTLINE_LINE_RX.match(line):
            out.append(f"L{lineno}: {line.rstrip()[:120]}")
            if len(out) >= max_lines:
                break
    return out


def _in_git_repo(root: Path) -> bool:
    for d in (root, *root.parents):
        dotgit = d / ".git"
        try:
            if dotgit.exists():
                return True
        except OSError:
            continue
    return False


def _git_diff_stat(root: Path, rel_posix: str, known_secrets: Iterable[str] = ()) -> str:
    if not _in_git_repo(root):
        return ""
    for args in (
        ["git", "-C", str(root), "diff", "--stat", "HEAD", "--", rel_posix],
        ["git", "-C", str(root), "diff", "--stat", "--", rel_posix],
    ):
        try:
            proc = subprocess.run(
                args,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=_REHYDRATE_GIT_TIMEOUT_S,
            )
        except (OSError, subprocess.SubprocessError, ValueError):
            return ""
        if proc.returncode == 0:
            stat_text = proc.stdout.strip()
            if not stat_text:
                return ""
            stat_lines = stat_text.splitlines()[:5]
            bounded = "\n".join(stat_lines)[:_REHYDRATE_MAX_DIFF_CHARS]
            return redact_secrets(bounded, known_secrets)
    return ""


def _esc_rehydrated(text: str) -> str:
    return _REHYDRATED_ESC.sub(lambda m: f"<\\{m.group(1)}/{m.group(2)}>", text)


def _render_rehydrated_file(item: RehydratedFile) -> str:
    safe_path = html.escape(item.path, quote=True)
    body = _esc_rehydrated(item.content)
    return (
        f'<rehydrated-file path="{safe_path}" mode="{item.mode}" lines="{item.line_count}">\n'
        f"{body}\n"
        "</rehydrated-file>"
    )


def render_rehydrated_files(result: RehydrationResult) -> str:
    if not result.files:
        return ""
    intro = (
        "Current on-disk state of recently modified files (rehydrated after compaction; "
        "this is the ground truth, superseding any earlier edit history):"
    )
    blocks = [_render_rehydrated_file(f) for f in result.files]
    return "<rehydrated-files>\n" + intro + "\n" + "\n".join(blocks) + "\n</rehydrated-files>"


def rehydrate_modified_files(
    modified_paths: Sequence[str],
    workdir: Path,
    *,
    budget_tokens: int,
    max_files: int = 5,
    exclude_paths: Collection[str] = (),
    deny_filter: Callable[[Path], bool] | None = None,
    known_secrets: Iterable[str] = (),
) -> RehydrationResult:
    """Read live on-disk final state of top-N recently modified files under strict security and token budgets."""
    if budget_tokens <= 0 or max_files <= 0 or not modified_paths:
        return RehydrationResult(files=(), total_tokens=0, skipped=())
    try:
        root = Path(workdir).resolve(strict=True)
    except OSError:
        return RehydrationResult(files=(), total_tokens=0, skipped=tuple(str(p) for p in modified_paths))

    secrets = tuple(known_secrets)
    excluded_norms: set[str] = set()
    excluded_resolved: set[str] = set()
    for ep in exclude_paths:
        norm = normalize_modified_path(str(ep), root)
        if norm:
            excluded_norms.add(os.path.normcase(norm))
        try:
            cand = Path(ep) if Path(ep).is_absolute() else (root / ep)
            excluded_resolved.add(os.path.normcase(str(cand.resolve(strict=True))))
        except OSError:
            pass

    wrapper_overhead = 35
    if budget_tokens <= wrapper_overhead:
        return RehydrationResult(files=(), total_tokens=0, skipped=tuple(str(p) for p in modified_paths))

    per_file_cap = min(2000, max(400, budget_tokens // 2))
    used_tokens = wrapper_overhead
    files: list[RehydratedFile] = []
    skipped: list[str] = []
    seen_norms: set[str] = set()
    seen_resolved: set[str] = set()
    is_git: bool | None = None

    for raw in modified_paths:
        raw_str = str(raw or "").strip()
        if not raw_str:
            continue
        norm_key = normalize_modified_path(raw_str, root)
        display = norm_key or raw_str
        norm_cmp = os.path.normcase(display)
        if norm_cmp in seen_norms:
            continue
        seen_norms.add(norm_cmp)

        if len(files) >= max_files:
            skipped.append(display)
            continue

        if validate_path_input(raw_str) is not None:
            skipped.append(display)
            continue

        raw_p = Path(raw_str)
        candidate = raw_p if raw_p.is_absolute() else (root / raw_p)
        try:
            resolved = candidate.resolve(strict=True)
        except OSError:
            skipped.append(display)
            continue

        try:
            rel_path = resolved.relative_to(root)
        except ValueError:
            skipped.append(display)
            continue

        rel_posix = rel_path.as_posix()
        resolved_cmp = os.path.normcase(str(resolved))
        if resolved_cmp in seen_resolved:
            continue
        seen_resolved.add(resolved_cmp)

        if os.path.normcase(rel_posix) in excluded_norms or resolved_cmp in excluded_resolved:
            skipped.append(rel_posix)
            continue

        try:
            st = resolved.stat()
        except OSError:
            skipped.append(rel_posix)
            continue
        if not stat.S_ISREG(st.st_mode):
            skipped.append(rel_posix)
            continue

        if _is_sensitive_rehydration_path(candidate, resolved, rel_path):
            skipped.append(rel_posix)
            continue

        if deny_filter is not None and (deny_filter(resolved) or deny_filter(candidate)):
            skipped.append(rel_posix)
            continue

        if st.st_size > MAX_TEXT_FILE_BYTES or document_suffix(resolved) in BINARY_DOCUMENTS:
            skipped.append(rel_posix)
            continue

        try:
            with resolved.open("rb") as fh:
                head_bytes = fh.read(8192)
                if looks_binary(head_bytes):
                    skipped.append(rel_posix)
                    continue
                raw_bytes = head_bytes + fh.read()
        except OSError:
            skipped.append(rel_posix)
            continue

        remaining = budget_tokens - used_tokens
        if remaining <= 24:
            skipped.append(rel_posix)
            continue
        file_budget = min(per_file_cap, remaining)

        decoded, _ = decode_text(raw_bytes)
        text = redact_secrets(decoded.replace("\r\n", "\n").replace("\r", "\n"), secrets)
        lines = text.splitlines()
        line_count = len(lines)
        max_line_chars = min(1200, max(240, file_budget * 2))
        capped_full = _cap_oversized_lines(lines, max_line_chars)

        full_item = RehydratedFile(path=rel_posix, mode="full", line_count=line_count, content=capped_full, tokens=0)
        full_cost = estimate_text(_render_rehydrated_file(full_item))
        if full_cost <= file_budget:
            files.append(replace(full_item, tokens=full_cost))
            used_tokens += full_cost
            continue

        outline = _extract_outline(lines)
        if is_git is None:
            is_git = _in_git_repo(root)
        diff_stat = _git_diff_stat(root, rel_posix, secrets) if is_git else ""
        pointer = context_pointer(
            rel_posix,
            kind="file_read",
            lines=f"1-{line_count}" if line_count > 0 else "0",
            bytes_count=st.st_size,
        )

        def _compose_outline(
            outline_slice: list[str],
            include_diff: bool,
            *,
            _line_count: int = line_count,
            _file_size: int = st.st_size,
            _diff_stat: str = diff_stat,
            _pointer: str = pointer,
        ) -> str:
            parts = [f"Lines: {_line_count} ({_file_size} bytes)"]
            if outline_slice:
                parts.append("Outline:\n" + "\n".join(outline_slice))
            if include_diff and _diff_stat:
                parts.append("Git diff stat:\n" + _diff_stat)
            parts.append(_pointer)
            return "\n".join(parts)

        chosen_content = ""
        chosen_cost = 0
        for include_diff in (True, False):
            hi = len(outline)
            for count in (hi, min(hi, 15), min(hi, 8), min(hi, 3), 0):
                body = _compose_outline(outline[:count], include_diff)
                probe = RehydratedFile(path=rel_posix, mode="outline_pointer", line_count=line_count, content=body, tokens=0)
                cost = estimate_text(_render_rehydrated_file(probe))
                if cost <= file_budget:
                    chosen_content = body
                    chosen_cost = cost
                    break
            if chosen_content:
                break

        if not chosen_content:
            skipped.append(rel_posix)
            continue

        files.append(RehydratedFile(
            path=rel_posix,
            mode="outline_pointer",
            line_count=line_count,
            content=chosen_content,
            tokens=chosen_cost,
        ))
        used_tokens += chosen_cost

    total_tokens = sum(f.tokens for f in files)
    return RehydrationResult(files=tuple(files), total_tokens=total_tokens, skipped=tuple(skipped))


def content_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(str(p.get("text") or "") for p in content if isinstance(p, dict))
    return ""


def _error_excerpt(text: str, limit: int = 3, line_chars: int = 160) -> str:
    low_all = text.lower()
    if not any(k in low_all for k in _ERROR_KEYWORDS):
        return ""
    hits: list[str] = []
    for line in text.split("\n"):
        low = line.lower()
        if any(k in low for k in _ERROR_KEYWORDS):
            cleaned = _bounded_digest(line, line_chars)
            if cleaned:
                hits.append(cleaned)
            if len(hits) >= limit:
                break
    return f"[error summary: {' | '.join(hits)}]" if hits else ""


def _read_span(args: dict[str, Any], content: str) -> str:
    bounds = _read_row_bounds(content, need_first_text=False)
    if bounds is not None:
        return f"lines {bounds[0]}-{bounds[1]}"
    if args.get("offset") is not None or args.get("limit") is not None:
        return f"offset={args.get('offset') or 1}, limit={args.get('limit') or 'default'}"
    return "read"


def extract_structured_state(
    messages: list[dict[str, Any]],
    *,
    active_goal: str = "",
    modified_files: Iterable[str] = (),
    tasks: str = "",
    fallback_goal_from_messages: bool = True,
    workdir: Path | None = None,
) -> str:
    """Extract deterministic anti-amnesia structured state from conversation messages.

    Without active_goal, the goal falls back to the first user message; pass
    fallback_goal_from_messages=False when that request is still verbatim in the kept tail.
    """
    goal = " ".join(active_goal.split())[:300]
    if not goal and not fallback_goal_from_messages:
        goal = "(in recent messages)"
    if not goal:
        for m in messages:
            if m.get("role") == "user":
                excerpt = " ".join(content_text(m.get("content")).split())[:300]
                if excerpt:
                    goal = excerpt
                    break
    goal = goal or "none"

    calls = _result_calls(messages, include_all_args=True)
    read_entries: dict[tuple[str, str], str] = {}
    other_entries: list[str] = []

    for i, m in enumerate(messages):
        if m.get("role") != "tool":
            continue
        content = content_text(m.get("content"))
        name, args = calls.get(i, ("", {}))
        if not name:
            continue
        is_err = content.startswith("Error")
        if name == "Read":
            path = str(args.get("file_path") or args.get("path") or "?").strip()
            span = _read_span(args, content)
            read_entries[(path, span)] = f"Read {path} ({span})"
        else:
            status = "error" if is_err else "ok"
            digest = _bounded_digest(content, 100)
            if name == "Bash":
                cmd = _bounded_digest(str(args.get("command") or ""), 100)
                desc = f"Bash({cmd})"
            elif name in ("Grep", "Glob"):
                pat = str(args.get("pattern") or "")
                tgt = str(args.get("path") or ".")
                desc = f"{name}(pattern={pat!r}, path={tgt!r})"
            else:
                arg_text = json.dumps(args, ensure_ascii=False, sort_keys=True) if args else "{}"
                desc = f"{name}({arg_text[:80]})"
            entry = f"{desc} -> {status}: {digest}" if digest else f"{desc} -> {status}"
            other_entries.append(entry)

    evidence = list(dict.fromkeys([*read_entries.values(), *other_entries]))[-30:]
    mod_ordered = _extract_modified_files_from_calls(messages, calls, extra=modified_files, workdir=workdir)
    evidence_block = "\n".join(f"- {item}" for item in evidence) if evidence else "- none"
    mod_block = "\n".join(f"- {path}" for path in mod_ordered) if mod_ordered else "- none"
    tasks_block = tasks.strip() or "none"
    return (
        "<structured-state>\n"
        f"active_goal: {goal}\n"
        "completed_actions_and_evidence (DO NOT RE-RUN/RE-READ UNLESS FILE CHANGED):\n"
        f"{evidence_block}\n"
        "modified_files:\n"
        f"{mod_block}\n"
        "active_tasks_and_blockers:\n"
        f"{tasks_block}\n"
        "</structured-state>"
    )


def _split_error_summary(text: str) -> tuple[str, str]:
    if not text.startswith("[error summary: "):
        return "", text
    nl = text.find("\n")
    if nl == -1:
        return (text, "") if text.endswith("]") else ("", text)
    head = text[:nl]
    if not head.endswith("]"):
        return "", text
    return head, text[nl + 1 :]


def _split_trailing_pointer(text: str) -> tuple[str, str]:
    if not text.endswith(_POINTER_END):
        return text, ""
    start = text.rfind(_POINTER_HEAD)
    if start == -1 or (start > 0 and text[start - 1] != "\n"):
        return text, ""
    block = text[start:]
    if block.count(_POINTER_HEAD) != 1 or block.count(_POINTER_END) != 1:
        return text, ""
    open_end = block.find(">")
    if open_end == -1 or open_end >= len(block) - len(_POINTER_END):
        return text, ""
    return (text[: start - 1] if start > 0 else ""), block


def _prepare_truncation_parts(orig: str) -> tuple[str, str, str]:
    existing_err, without_err = _split_error_summary(orig)
    core, existing_pointer = _split_trailing_pointer(without_err)
    err = existing_err or _error_excerpt(core)
    return err, core, existing_pointer


def _format_truncated(
    orig: str,
    err: str,
    core: str,
    existing_pointer: str,
    head: int,
    tail: int,
    placeholder: str,
    *,
    pointer: str = "",
) -> str:
    if head == 0 and tail == 0:
        return f"{err}\n{placeholder}" if err else placeholder
    if len(core) <= head + tail + 60:
        return orig
    cut = len(core) - head - tail
    body = f"{core[:head]}\n…[省略 {cut} 字]…\n{core[-tail:]}"
    active_pointer = pointer or existing_pointer
    if active_pointer:
        body = f"{body}\n{active_pointer}"
    return f"{err}\n{body}" if err and err not in body else body


def _truncate_with_budget(orig: str, head: int, tail: int, placeholder: str, *, pointer: str = "") -> str:
    err, core, existing_pointer = _prepare_truncation_parts(orig)
    return _format_truncated(orig, err, core, existing_pointer, head, tail, placeholder, pointer=pointer)


def _truncate_tool_phase(
    out: list[dict[str, object]],
    target_tokens: int,
    total: int,
    msg_quarters: list[int | None],
    msg_costs: list[int],
    cur_body_q: dict[int, int],
    cur_est: dict[int, int],
    truncated: set[int],
    path_for: Callable[..., str] | None,
) -> int:
    occ_by_idx = _tool_occurrences(out)
    tool_indices = [
        i for i, m in enumerate(out)
        if m.get("role") == "tool"
        and (
            (isinstance((raw_c := m.get("content")), str) and not is_cleared(raw_c))
            or image_count(raw_c) > 0
        )
    ]
    tool_orig = {i: str(without_images(out[i]["content"])) for i in tool_indices}
    tool_paths = {
        i: _resolve_path(path_for, str(out[i].get("tool_call_id") or ""), occ_by_idx.get(i, 0))
        for i in tool_indices
    }
    tool_parts: dict[int, tuple[str, str, str]] = {}
    tool_ptrs: dict[int, str] = {}

    for head, tail in _TRUNCATION_BUDGETS:
        need_placeholder = head == 0 and tail == 0
        for i in tool_indices:
            if total <= target_tokens:
                return total
            orig = tool_orig[i]
            parts = tool_parts.get(i)
            if parts is None:
                parts = tool_parts[i] = _prepare_truncation_parts(orig)
                path = tool_paths[i]
                tool_ptrs[i] = (
                    context_pointer(path, kind="tool_output", bytes_count=len(orig.encode("utf-8", "replace")))
                    if path else ""
                )
            err, core, existing_pointer = parts
            placeholder = cleared_placeholder(tool_paths[i]) if need_placeholder else ""
            candidate = _format_truncated(
                orig,
                err,
                core,
                existing_pointer,
                head,
                tail,
                placeholder,
                pointer=tool_ptrs[i],
            )
            raw = out[i].get("content")
            if not isinstance(raw, str):
                updated = {**out[i], "content": orig}
                new_q, new_cost = _msg_quarters_and_cost(updated)
                total += new_cost - msg_costs[i]
                msg_quarters[i] = new_q
                msg_costs[i] = new_cost
                out[i] = updated
                cur_est.pop(i, None)
                cur_body_q.pop(i, None)
                truncated.add(i)
                continue
            if len(candidate) < len(raw):
                total = _try_apply_truncation(
                    out, i, raw, candidate, total, msg_quarters, msg_costs, cur_body_q, cur_est, truncated,
                )
    return total


def _try_apply_truncation(
    out: list[dict[str, object]],
    idx: int,
    raw: str,
    candidate: str,
    total: int,
    msg_quarters: list[int | None],
    msg_costs: list[int],
    cur_body_q: dict[int, int],
    cur_est: dict[int, int],
    truncated: set[int],
) -> int:
    prev_est = cur_est.get(idx)
    if prev_est is None:
        prev_est = estimate_text(raw)
        cur_est[idx] = prev_est
    cand_est = estimate_text(candidate)
    if cand_est >= prev_est:
        return total
    updated = {**out[idx], "content": candidate}
    old_q = msg_quarters[idx]
    if old_q is not None:
        old_bq = cur_body_q.get(idx)
        if old_bq is None:
            old_bq = _str_json_body_quarters(raw)
        new_bq = _str_json_body_quarters(candidate)
        cur_body_q[idx] = new_bq
        new_q = old_q - old_bq + new_bq
        msg_quarters[idx] = new_q
        new_cost = new_q // 4 + 4
    else:
        new_cost = _estimate_message(updated)
    total += new_cost - msg_costs[idx]
    msg_costs[idx] = new_cost
    out[idx] = updated
    cur_est[idx] = cand_est
    truncated.add(idx)
    return total


def progressive_hard_truncate(
    messages: list[dict[str, Any]],
    target_tokens: int,
    *,
    path_for: Callable[..., str] | None = None,
    session_path: str = "",
    spill_dir: Path | None = None,
    workdir: Path | None = None,
) -> tuple[list[dict[str, Any]], int]:
    """Progressively shrink oversized tool inputs, oldest tool payloads, then non-header messages until <= target_tokens."""
    out = [dict(m) for m in messages]
    msg_quarters: list[int | None] = []
    msg_costs: list[int] = []
    for m in out:
        q, cost = _msg_quarters_and_cost(m)
        msg_quarters.append(q)
        msg_costs.append(cost)
    total = sum(msg_costs)
    if total <= target_tokens:
        return out, 0

    cur_body_q: dict[int, int] = {}
    cur_est: dict[int, int] = {}
    truncated: set[int] = set()
    ext_out, ext_count = externalize_tool_call_inputs(
        out,
        keep_recent_tool_results=0,
        spill_dir=spill_dir,
        workdir=workdir,
        session_path=session_path,
    )
    if ext_count > 0:
        for idx, (old_m, new_m) in enumerate(zip(out, ext_out)):
            if new_m is not old_m:
                new_q, new_cost = _msg_quarters_and_cost(new_m)
                total += new_cost - msg_costs[idx]
                msg_quarters[idx] = new_q
                msg_costs[idx] = new_cost
                out[idx] = new_m
                truncated.add(idx)
    if total <= target_tokens:
        return out, len(truncated)

    total = _truncate_tool_phase(
        out, target_tokens, total, msg_quarters, msg_costs, cur_body_q, cur_est, truncated, path_for,
    )
    if total <= target_tokens:
        return out, len(truncated)

    first_content = out[0].get("content") if out else None
    protect_zero = isinstance(first_content, str) and (
        "<conversation-summary>" in first_content or "<structured-state>" in first_content
    )
    msg_indices = [
        i for i, m in enumerate(out)
        if not (i == 0 and protect_zero)
        and m.get("role") in ("assistant", "user")
        and isinstance(m.get("content"), str)
    ]
    msg_orig = {i: str(out[i]["content"]) for i in msg_indices}
    msg_parts: dict[int, tuple[str, str, str]] = {}
    msg_ptr = context_pointer(session_path, kind="conversation_history") if session_path else ""
    for head, tail in _TRUNCATION_BUDGETS[:-1]:
        for i in msg_indices:
            if total <= target_tokens:
                return out, len(truncated)
            orig = msg_orig[i]
            parts = msg_parts.get(i)
            if parts is None:
                parts = msg_parts[i] = _prepare_truncation_parts(orig)
            err, core, existing_pointer = parts
            candidate = _format_truncated(orig, err, core, existing_pointer, head, tail, "", pointer=msg_ptr)
            current = str(out[i].get("content") or "")
            if len(candidate) < len(current):
                total = _try_apply_truncation(
                    out, i, current, candidate, total, msg_quarters, msg_costs, cur_body_q, cur_est, truncated,
                )
    return out, len(truncated)


def summary_message(summary: str, current_request: str, tasks: str = "", sources: str = "",
                    kept: str = "", structured_state: str = "", rehydrated: str = "") -> dict[str, Any]:
    clean_summary = sanitize_summary_tags(summary)
    structured_block = f"{structured_state}\n\n" if structured_state else ""
    rehydrated_block = f"{rehydrated}\n\n" if rehydrated else ""
    kept_block = f"{kept}\n\n" if kept else ""
    task_block = f"<current-tasks>\n{tasks}\n</current-tasks>\n\n" if tasks else ""
    source_note = f" {sources}" if sources else ""
    request = f"\nCurrent user request (verbatim):\n<current-request>\n{current_request}\n</current-request>" \
        if current_request else ""
    return {"role": "user", "content":
            f"<conversation-summary>\n{clean_summary}\n</conversation-summary>\n\n{structured_block}{rehydrated_block}"
            f"{kept_block}{task_block}"
            "The earlier conversation was compacted into the summary above to save context."
            f"{source_note} Continue the current task from where it left off.{request}"}


# ---- the Recovery Header (precompute strategy; summary_message above stays the synchronous strategy's header) ---------

RECOVERY_BOUNDARY_NOTES = (
    "Earlier messages that were cut or shortened: do not guess what they said; read the original record if you need it.",
    "Large tool results that were left out: you may run read-only tools again to get them; never run again a tool that "
    "changes state.",
    "The messages after this header happened after the summary was written; they are the newest part of the "
    "conversation, word for word.",
)
RECOVERY_CONTINUE = ("Continue the last task directly. Do not restate the summary, do not greet, and do not ask the user "
                     "what to do next.")


def tool_names_used(messages: list[dict[str, Any]]) -> list[str]:
    """Names of the tools the assistant called in these messages, each once, in the order first used."""
    names = (str((tc.get("function") or {}).get("name") or "")
             for m in messages if m.get("role") == "assistant" for tc in m.get("tool_calls") or [])
    return [n for n in dict.fromkeys(names) if n]


def recovery_header(summary: str, current_request: str, tasks: str = "", sources: str = "", kept: str = "",
                    structured_state: str = "", tools_used: Iterable[str] = (), rehydrated: str = "") -> dict[str, Any]:
    """The first message of a conversation compacted by the precompute strategy. <conversation-summary> stays the first
    tag (parse_kept and progressive_hard_truncate look for it). Order: the tools used before the summary, the Summary,
    where the full record is, the boundary notes; then the state blocks computed at swap time, the current request,
    the instruction to continue, and the end marker (text after it in the same message is the user's own)."""
    clean_summary = sanitize_summary_tags(summary)
    names = ", ".join(tools_used)
    tools_block = f"<tools-used-before-summary>\n{names}\n</tools-used-before-summary>\n\n" if names else ""
    record = f"\n\n{sources}" if sources else ""
    notes = "\n".join(f"- {n}" for n in RECOVERY_BOUNDARY_NOTES)
    blocks = "".join(f"{b}\n\n" for b in (structured_state, rehydrated, kept) if b)
    task_block = f"<current-tasks>\n{tasks}\n</current-tasks>\n\n" if tasks else ""
    request = (f"Current user request (verbatim):\n<current-request>\n{current_request}\n</current-request>\n\n"
               if current_request else "")
    return {"role": "user", "content":
            f"<conversation-summary>\n{tools_block}{clean_summary}{record}\n\n{notes}\n</conversation-summary>\n\n"
            f"{blocks}{task_block}The earlier conversation was compacted into the summary above to save context.\n"
            f"{request}{RECOVERY_CONTINUE}\n{RECOVERY_HEADER_END}"}
