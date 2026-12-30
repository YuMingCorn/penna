"""Anchored incremental compaction prompts, summary tag sanitization, and header delta splitting."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence

from penna.context.rehydration import RECOVERY_HEADER_END
from penna.utils.attachments import extract_text_from_content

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

INCREMENTAL_SUMMARY_PROMPT = (
    """## Context Compaction (Incremental)
Merge the newly dropped conversation delta into the anchored prior summary below.
Do NOT execute tools or answer the user — output ONLY the updated structured summary below.
{{OPTIONAL_FOCUS_HINT}}

### Anchored Prior Summary (preserve verified facts)
<prior-summary>
{{PRIOR_SUMMARY}}
</prior-summary>

### Strict Rules
- **Preserve verified facts verbatim**: keep all exact file paths, symbol/function names, error codes, CLI commands, constraints, and confirmed decisions from `<prior-summary>` unless explicitly superseded or updated by the new delta.
- **Merge only new delta**: integrate new progress, file state changes, errors, resolutions, and task updates from the conversation messages below. Do NOT re-summarize or drop earlier verified details just because they do not reappear in the delta.
- **Never fabricate absent details**: NEVER invent or guess test names, counts, file paths, or command outputs that are absent, truncated, or marked cleared.
- **Final state only**: record each modified file's **current final state** (key behavior, interfaces, invariants). NEVER list superseded edit-by-edit history.
- **Drop noise**: omit superseded attempts, verbose logs, and raw file contents that can be re-read.
- **Separate facts from guesses**: mark what is verified vs. still hypotheses.

### Required Sections"""
    + SUMMARY_PROMPT.split("### Required Sections", 1)[1]
)

_PRIOR_SUMMARY_SLOT = "{{PRIOR_SUMMARY}}"
_SUMMARY_CONTROL_TAG_RX = re.compile(r"</?\s*(?:conversation-summary|end-of-recovery-header)\s*/?>", re.IGNORECASE)
_SYNC_HEADER_FOOTER_MARKER = "Continue the current task from where it left off."
_SYNC_HEADER_BOILERPLATE_STARTS = (
    "<structured-state>",
    "<rehydrated-files>",
    "<kept-context>",
    "<current-tasks>",
    "The earlier conversation was compacted into the summary above to save context.",
)


_NO_TOOL_NOTE = "This request lists the same tools as the conversation only so the server can reuse its cache; call no tool."
SIDECAR_COLD_SYSTEM_PROMPT = (
    "You are a read-only conversation summarizer producing structured handoff notes from the provided transcript. "
    "You have zero tools available: never emit tool calls, function calls, or XML tool markup. "
    "Output only the requested structured summary."
)


def summary_instruction(extra_instructions: str = "", kept_note: str = "") -> str:
    """SUMMARY_PROMPT with its focus slot filled: the kept-tail note, then the user's /compact instructions.
    With neither, the slot line goes away."""
    hint = "\n".join(x for x in (kept_note, f"Focus: {extra_instructions}" if extra_instructions else "") if x)
    return SUMMARY_PROMPT.replace(FOCUS_HINT_SLOT + "\n", f"{hint}\n" if hint else "")


def _message_head(message: Mapping[str, object], limit: int = 80) -> str:
    content = message.get("content")
    if isinstance(content, list):
        content = " ".join(str(p.get("text") or "") for p in content if isinstance(p, dict))
    head = " ".join(str(content or "").split())
    tool_calls = message.get("tool_calls")
    if not head and isinstance(tool_calls, list) and tool_calls and isinstance(tool_calls[0], Mapping):
        fn = tool_calls[0].get("function")
        if isinstance(fn, Mapping):
            head = f"{fn.get('name', '')} {fn.get('arguments', '')}".strip()
    return head[:limit]


def kept_tail_note(first_kept: Mapping[str, object] | None, count: int, *, tools_listed: bool = True) -> str:
    """Tell the summary model which newest messages stay verbatim after its summary and need not be summarized."""
    kept = ""
    if first_kept is not None and count > 0:
        kept = (f"The newest {count} messages stay in the conversation word for word after your summary, starting at the "
                f"{first_kept.get('role', 'user')} message that begins {json.dumps(_message_head(first_kept), ensure_ascii=False)}. "
                "Summarize only what comes before that message. ")
    return kept + (_NO_TOOL_NOTE if tools_listed else "")


def sanitize_summary_tags(text: str) -> str:
    """Strip model-emitted summary/recovery boundary tags so wrapping never produces nested or duplicate tags."""
    if not text:
        return text
    cleaned = _SUMMARY_CONTROL_TAG_RX.sub("", text)
    return re.sub(r"\n{3,}", "\n\n", cleaned).strip()


def incremental_summary_instruction(prior_summary: str, extra_instructions: str = "", kept_note: str = "") -> str:
    """INCREMENTAL_SUMMARY_PROMPT embedding an anchored prior summary and optional focus/kept-tail notes."""
    hint = "\n".join(x for x in (kept_note, f"Focus: {extra_instructions}" if extra_instructions else "") if x)
    clean_prior = sanitize_summary_tags(prior_summary).strip()
    return (
        INCREMENTAL_SUMMARY_PROMPT
        .replace(FOCUS_HINT_SLOT + "\n", f"{hint}\n" if hint else "")
        .replace(_PRIOR_SUMMARY_SLOT, clean_prior)
    )


def _extract_post_header_user_text(after_close: str) -> str:
    tail = after_close.strip()
    if not tail:
        return ""
    if (end_idx := tail.find(RECOVERY_HEADER_END)) != -1:
        return tail[end_idx + len(RECOVERY_HEADER_END):].strip()
    if (marker_idx := tail.find(_SYNC_HEADER_FOOTER_MARKER)) != -1:
        rest = tail[marker_idx + len(_SYNC_HEADER_FOOTER_MARKER):].lstrip()
        if rest.startswith("Current user request (verbatim):") and (close_req := rest.find("</current-request>")) != -1:
            rest = rest[close_req + len("</current-request>"):]
        return rest.strip()
    return "" if tail.startswith(_SYNC_HEADER_BOILERPLATE_STARTS) else tail


def split_anchored_summary(messages: Sequence[Mapping[str, object]]) -> tuple[str | None, list[dict[str, object]]]:
    """Split a leading <conversation-summary> message from newly dropped delta messages."""
    if not messages:
        return None, []
    first = messages[0]
    text = extract_text_from_content(first.get("content")).lstrip() if first.get("role") == "user" else ""
    open_tag, close_tag = "<conversation-summary>", "</conversation-summary>"
    if not text.startswith(open_tag) or (close_idx := text.find(close_tag, len(open_tag))) == -1:
        return None, [dict(m) for m in messages]
    prior = text[len(open_tag):close_idx].strip()
    if not prior:
        return None, [dict(m) for m in messages]
    remainder = _extract_post_header_user_text(text[close_idx + len(close_tag):])
    delta: list[dict[str, object]] = [{"role": "user", "content": remainder}] if remainder else []
    delta.extend(dict(m) for m in messages[1:])
    return prior, delta


OVERFLOW_MARKERS = (
    "context length", "context_length", "maximum context", "context size", "context window",
    "prompt is too long", "too many tokens", "exceeds the", "exceeds context", "model limit",
    "n_ctx", "max_model_len", "reduce the length", "input is too long", "prompt exceeds",
)

_OVERFLOW_LIMIT_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"available\s+context\s+size\s*[:=(]?\s*(\d[\d,]*)", re.I),
    re.compile(r"maximum\s+context\s+(?:length|size|window)\s*(?:is|of|:|=|\()\s*(\d[\d,]*)", re.I),
    re.compile(r"context[_\s](?:length|size|window)\s*(?:is|of|:|=|\()\s*(\d[\d,]*)", re.I),
    re.compile(r"(?:model|context)\s+limit\s*(?:is|of|:|=|\()\s*(\d[\d,]*)", re.I),
    re.compile(r"\bn_ctx\s*(?:is|:|=|\()\s*(\d[\d,]*)", re.I),
    re.compile(r"\bmax_(?:model_len|context_length|context_tokens)\s*(?:is|:|=|\()\s*(\d[\d,]*)", re.I),
)


def clamp_summary_budget(configured: int, window: int) -> int:
    """Scale a summary output or user-message budget proportionally on small context windows."""
    if window <= 0:
        return configured
    return min(configured, max(256, window // 4))


def is_context_overflow(exc: BaseException) -> bool:
    """Return True when an exception represents a server-side context-window overflow."""
    if getattr(exc, "status_code", None) == 413:
        return True
    msg = str(exc).lower()
    if "n_ctx" in msg or "max_model_len" in msg:
        return True
    return any(k in msg for k in OVERFLOW_MARKERS) and (
        "token" in msg or "context" in msg or "length" in msg or "limit" in msg
    )


def parse_overflow_context_limit(exc: BaseException) -> int | None:
    """Extract a server-reported context limit (in tokens, >= 512) from an overflow error message."""
    msg = str(exc)
    if not msg:
        return None
    for rx in _OVERFLOW_LIMIT_PATTERNS:
        hit = rx.search(msg)
        if hit is None:
            continue
        try:
            limit = int(hit.group(1).replace(",", ""))
        except ValueError:
            continue
        if limit >= 512:
            return limit
    return None


_INLINE_CODE_SPAN_RX = re.compile(r"(?<!`)`(?!`)[^`\n]*`(?!`)")
_RAW_TOOL_CALL_PAIR_RX = re.compile(r"<tool_call\b[^>]*>.*?</tool_call\s*>", re.S | re.I)
_RAW_TOOL_CALL_FUNC_RX = re.compile(r"<tool_call\b[^>]*>\s*<function\s*=", re.I)
_RAW_FUNCTION_TAG_RX = re.compile(r"<function\s*=\s*[A-Za-z_][A-Za-z0-9_.-]*\s*>", re.I)
NO_TOOL_RETRY_REMINDER = (
    "\n\nIMPORTANT: Do NOT call any tools and do NOT emit raw <tool_call>, "
    "<function=...>, or [TOOL_CALLS] markup. Output ONLY the plain-text summary."
)


def contains_raw_tool_call_markup(text: str) -> bool:
    """Return True when plain assistant text leaks unquoted raw tool-call markup."""
    if not text:
        return False
    cleaned = _INLINE_CODE_SPAN_RX.sub("", text)
    stripped = cleaned.lstrip()
    if stripped.startswith(("<tool_call", "<|tool_call", "[TOOL_CALLS]")):
        return True
    if "<|tool_call|>" in cleaned or "[TOOL_CALLS]" in cleaned:
        return True
    return bool(
        _RAW_TOOL_CALL_PAIR_RX.search(cleaned)
        or _RAW_TOOL_CALL_FUNC_RX.search(cleaned)
        or _RAW_FUNCTION_TAG_RX.search(cleaned)
    )


__all__ = [
    "FOCUS_HINT_SLOT",
    "INCREMENTAL_SUMMARY_PROMPT",
    "NO_TOOL_RETRY_REMINDER",
    "OVERFLOW_MARKERS",
    "SIDECAR_COLD_SYSTEM_PROMPT",
    "SUMMARY_PROMPT",
    "clamp_summary_budget",
    "contains_raw_tool_call_markup",
    "incremental_summary_instruction",
    "is_context_overflow",
    "kept_tail_note",
    "parse_overflow_context_limit",
    "sanitize_summary_tags",
    "split_anchored_summary",
    "summary_instruction",
]
