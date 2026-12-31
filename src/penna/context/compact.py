"""Compaction configuration, token estimation, summarization, tail selection, and recovery header assembly."""

from __future__ import annotations

import math
import re
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple

from penna.config.defaults import float_constant, int_constant
from penna.context.compact_clearing import (
    CLEARED,
    EXTERNALIZABLE_INPUT_TOOLS,
    IMAGE_OMITTED_MARKER,
    KEPT_TOOLS,
    KNOWN_STR_QUARTERS,
    OVERSIZED_TOOL_INPUT_CHARS,
    POINTER_END,
    POINTER_HEAD,
    READ_CLEARED_NOTE,
    OccurrencePathResolver,
    bounded_digest,
    clear_old_tool_outputs,
    cleared_placeholder,
    content_text,
    context_pointer,
    estimate_json,
    estimate_message,
    estimate_text,
    estimate_tokens,
    externalize_tool_call_inputs,
    image_count,
    is_cleared,
    is_dedup_stub_result,
    is_image_part,
    is_permission_denial_result,
    json_quarters,
    msg_quarters_and_cost,
    read_cleared_placeholder,
    read_row_bounds,
    resolve_path,
    result_calls,
    result_names,
    str_json_body_quarters,
    text_quarters,
    tool_args,
    tool_call_list,
    tool_occurrences,
    unread_results,
    without_images,
    without_private_keys,
)
from penna.context.compact_clearing import MessageTokenMemo as BaseMessageTokenMemo
from penna.context.compact_headers import (
    KEPT_INTRO,
    RECOVERY_BOUNDARY_NOTES,
    RECOVERY_CONTINUE,
    KeptItem,
    collect_kept,
    extract_structured_state,
    kept_context,
    merge_kept,
    parse_kept,
    recovery_header,
    summary_message,
    tool_names_used,
)
from penna.context.compact_incremental import (
    FOCUS_HINT_SLOT,
    INCREMENTAL_SUMMARY_PROMPT,
    NO_TOOL_RETRY_REMINDER,
    OVERFLOW_MARKERS,
    SUMMARY_PROMPT,
    clamp_summary_budget,
    contains_raw_tool_call_markup,
    incremental_summary_instruction,
    is_context_overflow,
    kept_tail_note,
    parse_overflow_context_limit,
    sanitize_summary_tags,
    split_anchored_summary,
    summary_instruction,
)
from penna.context.compact_truncation import (
    MAX_TAIL_TOOL_ROUNDS,
    drop_dangling_stripped_assistants,
    progressive_hard_truncate,
    select_recent_tail,
    shorten_message,
    shrink_for_summary,
    strip_tail_noise,
    truncate_with_budget,
)
from penna.context.compact_truncation import fit_tool_results as fit_tool_results_impl
from penna.context.rehydration import (
    RECOVERY_HEADER_END,
    RehydratedFile,
    RehydrationResult,
    compute_rehydration_budget,
    extract_modified_files,
    extract_modified_files_from_calls,
    extract_tail_file_paths,
    normalize_modified_path,
    rehydrate_modified_files,
    render_rehydrated_files,
)
from penna.utils import events as ev
from penna.utils.async_ops import accepts_kwarg
from penna.utils.stream_flags import without_runaway_cap

if TYPE_CHECKING:
    from penna.model.client import ModelClient

# Retained for equivalence and performance tests comparing helpers against reference implementations.
_READ_ROW = re.compile(r"^ *(\d+)\t(.*)$", re.M)
_bounded_digest = bounded_digest
_read_row_bounds = read_row_bounds
_str_json_body_quarters = str_json_body_quarters
_estimate_message = estimate_message
_estimate_json = estimate_json
_json_quarters = json_quarters
_msg_quarters_and_cost = msg_quarters_and_cost
_without_private_keys = without_private_keys
_truncate_with_budget = truncate_with_budget
_drop_dangling_stripped_assistants = drop_dangling_stripped_assistants


class MessageTokenMemo(BaseMessageTokenMemo):
    """Facade subclass so test patches on `compact._estimate_message` intercept memo misses."""

    def _estimate(self, message: Mapping[str, object]) -> int:
        return _estimate_message(without_private_keys(message) if self._model_view else message)


def fit_tool_results(
    messages: list[dict[str, object]],
    max_tokens: int,
    path_for: Callable[..., str] | None = None,
    *,
    spill_dir: Path | None = None,
    workdir: Path | None = None,
    session_path: str = "",
    externalize_failed: bool = True,
) -> list[str]:
    """Shrink unread tool results in the latest round to fit `max_tokens`, forwarding facade `estimate_tokens`."""
    return fit_tool_results_impl(
        messages,
        max_tokens,
        path_for,
        spill_dir=spill_dir,
        workdir=workdir,
        session_path=session_path,
        externalize_failed=externalize_failed,
        estimate_fn=estimate_tokens,
    )


# ---- Precompute strategy: the nine-section Summary (used only under the precompute strategy; SUMMARY_PROMPT above
# ---- stays the synchronous strategy's prompt, word for word) --------------------------------------------------------

COMPACTION_STRATEGIES = ("sync", "precompute")   # the synchronous strategy is the default; precompute is opt-in
ALL_USER_MESSAGES_TAG = "all-user-messages"   # section 6 sits inside this tag in the Summary, so code can find it again
USER_MESSAGE_TAG = "user-message"             # one user message inside section 6


@dataclass(frozen=True)
class SummarySection:
    number: int
    title: str
    guide: str

    @property
    def heading(self) -> str:
        return f"## {self.number}. {self.title}"


SUMMARY_SECTIONS: tuple[SummarySection, ...] = (
    SummarySection(
        1,
        "Primary Request and Intent",
        "The user's explicit requests and intent, in their own words where the wording matters. Include the constraints and preferences they stated.",
    ),
    SummarySection(2, "Key Technical Concepts", "The technologies, frameworks, APIs and design decisions that matter for continuing."),
    SummarySection(
        3,
        "Files and Code Sections",
        "Every file read, created or changed: full path, why it matters, and its **current final state** (key behavior, interfaces, invariants). "
        "Do NOT list superseded intermediate edit-by-edit history. Keep file paths, function signatures and the short code excerpts that are needed to continue.",
    ),
    SummarySection(
        4,
        "Errors and fixes",
        "Each error met (exact message) and how it was fixed or why it is still open, including any feedback the user gave about a fix.",
    ),
    SummarySection(
        5,
        "Problem Solving",
        "Problems solved and troubleshooting still in progress. List the commands and searches run with their important results. DO NOT RE-RUN/RE-READ UNLESS FILE CHANGED.",
    ),
    SummarySection(
        6,
        "All user messages",
        f"Every user message, word for word, in order. Write each one inside its own <{USER_MESSAGE_TAG}> ... </{USER_MESSAGE_TAG}> element. "
        "Copy every message in full, including safety rules and operating limits, and add no comment, ranking or paraphrase.",
    ),
    SummarySection(7, "Pending Tasks", "The tasks the user asked for that are not finished yet."),
    SummarySection(8, "Work Completed", "What is finished, with the evidence (tests that passed, commands that succeeded)."),
    SummarySection(
        9,
        "Context for Continuing Work",
        "The exact next step, taken from the latest user request, and anything else needed to continue from where the work stopped.",
    ),
)

# Which sections each parallel request writes (Q8). "full" is the single request used below the shard threshold
# and by the synchronous fallback of the precompute strategy.
SHARD_SECTIONS: dict[str, tuple[int, ...]] = {"A": (1, 2, 7, 8, 9), "B": (3, 4, 5), "C": (6,), "full": tuple(range(1, 10))}

NOT_A_USER_MESSAGE_RULE = "This compaction instruction was issued by the system. It is not a user message, not a pending task and not a next step: do not quote it, list it or act on it."

# Q20: what Shard C (and section 6 of the single request) must not copy as a "user message".
USER_MESSAGE_EXCLUSIONS = (
    "These are not user messages; leave them out: the Recovery Header of an earlier compaction (a message that starts with <conversation-summary>, up to and including the line "
    f"{RECOVERY_HEADER_END}; text after that line in the same message is the user's own), system reminders (<system-reminder>), hook feedback (<stop-hook-feedback>, <completion-gate-feedback>), "
    "background notices (<background-job-done>, <background-task-done>, <monitor-event>, <session-recovered>), loop warnings (<loop-guard-warning>, <repetition-warning>), <selected-memories> and "
    "<rehydrated-files> blocks, skill bodies loaded by the /skill command (<skill name=...>), and tool results. Keep the user's typed text and the text inside <user-steering>."
)

_CARRY_FORWARD_RULE = "The conversation starts with a Recovery Header from an earlier compaction, and the system carries its section 6 forward. In section 6, write only the user messages that come after that header."


def precompute_prompt(
    sections: tuple[int, ...] = SHARD_SECTIONS["full"],
    *,
    local: bool = False,
    carries_previous: bool = False,
    wrap_user_messages: bool = False,
) -> str:
    """The nine-section Summary prompt, or the part of it a shard writes. wrap_user_messages: the single request must
    put section 6 inside <all-user-messages>; a shard does not (the code wraps it when it assembles the Summary)."""
    whole = len(sections) == len(SUMMARY_SECTIONS)
    lines = [
        "Your context window is almost full, so this conversation will be compacted.",
        ("Write a structured summary" if whole else "Write part of a structured summary")
        + " that lets you continue the work without the original messages. Use the user's language.",
        "" if whole else "Other parts of the summary are written by separate requests at the same time; "
        "write only your own sections and do not repeat theirs.",
        "Write these sections, each starting with its exact heading line, in this order:",
        "",
    ]
    for n in sections:
        sec = SUMMARY_SECTIONS[n - 1]
        lines.append(sec.heading)
        lines.append(f"- {sec.guide}")
        if n == 6:
            lines.append(f"- {USER_MESSAGE_EXCLUSIONS}")
            if carries_previous:
                lines.append(f"- {_CARRY_FORWARD_RULE}")
            if wrap_user_messages:
                lines.append(
                    f"- Put the <{USER_MESSAGE_TAG}> elements of this section inside one "
                    f"<{ALL_USER_MESSAGES_TAG}> ... </{ALL_USER_MESSAGES_TAG}> element, placed right after the heading."
                )
        lines.append("")
    lines.append(NOT_A_USER_MESSAGE_RULE)
    if local:
        lines.append("Keep each section short.")
    lines.append("Do not call tools. Output only the summary text.")
    return "\n".join(x for i, x in enumerate(lines) if x or (i and lines[i - 1]))


def precompute_instruction(
    sections: tuple[int, ...] = SHARD_SECTIONS["full"],
    *,
    extra: str = "",
    kept_note: str = "",
    local: bool = False,
    carries_previous: bool = False,
    wrap_user_messages: bool = False,
) -> str:
    """Same shape as summary_instruction: the prompt, then the kept-tail note, then the user's /compact instructions."""
    return (
        precompute_prompt(
            sections,
            local=local,
            carries_previous=carries_previous,
            wrap_user_messages=wrap_user_messages,
        )
        + (f"\n\n{kept_note}" if kept_note else "")
        + (f"\n\nAdditional instructions:\n{extra}" if extra else "")
    )


def shard_instruction(shard: str, *, local: bool = False, carries_previous: bool = False) -> str:
    return precompute_prompt(SHARD_SECTIONS[shard], local=local, carries_previous=carries_previous)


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
    precompute_ratio: float = field(default_factory=lambda: float_constant("COMPACT_PRECOMPUTE_RATIO"))
    swap_cap: int = field(default_factory=lambda: int_constant("COMPACT_SWAP_CAP_TOKENS"))


@dataclass(frozen=True)
class CompactionConfig:
    clear_at: int = field(default_factory=_default_clear_at)
    summarize_at: int = field(default_factory=_default_summarize_at)
    clear_at_least: int = 0
    keep_tool_results: int = field(default_factory=lambda: int_constant("COMPACT_KEEP_TOOL_RESULTS"))
    keep_recent_turns: int = field(default_factory=lambda: int_constant("COMPACT_KEEP_RECENT_TURNS"))
    policy: WindowPolicy | None = None
    strategy: str = "sync"
    precompute_at: int = 0
    shard_min_tokens: int = field(default_factory=lambda: int_constant("COMPACT_SHARD_MIN_TOKENS"))
    user_messages_budget: int = field(default_factory=lambda: int_constant("COMPACT_USER_MESSAGES_BUDGET"))
    incremental_merge: bool = True

    def __post_init__(self) -> None:
        if self.strategy not in COMPACTION_STRATEGIES:
            object.__setattr__(self, "strategy", "sync")
        if self.strategy == "precompute" and self.precompute_at <= 0:
            object.__setattr__(self, "precompute_at", max(1, int(self.summarize_at * float_constant("COMPACT_PRECOMPUTE_RATIO"))))

    @classmethod
    def for_window(
        cls,
        context_tokens: int,
        clear_cap: int = 0,
        summary_cap: int = 0,
        clear_ratio: float | None = None,
        summary_ratio: float | None = None,
        reserve_output_tokens: int | None = None,
        strategy: str = "sync",
        precompute_ratio: float | None = None,
        swap_cap: int | None = None,
        shard_min_tokens: int | None = None,
        user_messages_budget: int | None = None,
        incremental_merge: bool = True,
    ) -> "CompactionConfig":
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
        eff_precompute = _valid_ratio(
            default_precompute if precompute_ratio is None else precompute_ratio,
            default_precompute,
        )
        precompute_at = 0
        if strategy == "precompute":
            if swap_cap > 0:
                summarize_at = min(summarize_at, swap_cap)
            if clear_at >= summarize_at and eff_clear < eff_summary and summarize_at > 1:
                clear_at = min(summarize_at - 1, max(1, int(summarize_at * (eff_clear / eff_summary))))
            precompute_at = max(1, int(summarize_at * eff_precompute))
        eff_window = context_tokens if context_tokens > 0 else int_constant("DEFAULT_CONTEXT_WINDOW")
        raw_min_reclaim = max(int_constant("COMPACT_CLEAR_MIN_TOKENS"), eff_window // 10)
        clear_at_least = min(raw_min_reclaim, max(1, clear_at // 3)) if clear_at > 0 else raw_min_reclaim
        return cls(
            clear_at=clear_at,
            summarize_at=summarize_at,
            clear_at_least=clear_at_least,
            policy=WindowPolicy(
                eff_clear,
                eff_summary,
                clear_cap,
                summary_cap,
                reserve_output_tokens,
                eff_precompute,
                max(0, swap_cap),
            ),
            strategy=strategy,
            precompute_at=precompute_at,
            shard_min_tokens=shard_min_tokens,
            user_messages_budget=user_messages_budget,
            incremental_merge=incremental_merge,
        )

    def as_sync(self, context_tokens: int) -> "CompactionConfig":
        """The same settings under the synchronous strategy. Subagents never use precompute (Q15)."""
        if self.strategy == "sync":
            return self
        plain = replace(self, strategy="sync", precompute_at=0)
        p = self.policy
        if p is None or context_tokens <= 0:
            return plain
        fresh = CompactionConfig.for_window(
            context_tokens,
            p.clear_cap,
            p.summary_cap,
            clear_ratio=p.clear_ratio,
            summary_ratio=p.summary_ratio,
            reserve_output_tokens=p.reserve_output_tokens,
        )
        return replace(
            plain,
            clear_at=fresh.clear_at,
            summarize_at=fresh.summarize_at,
            clear_at_least=fresh.clear_at_least,
        )

    def at_window(self, context_tokens: int) -> "CompactionConfig":
        if self.policy is None or context_tokens <= 0:
            return self
        p = self.policy
        fresh = CompactionConfig.for_window(
            context_tokens,
            p.clear_cap,
            p.summary_cap,
            clear_ratio=p.clear_ratio,
            summary_ratio=p.summary_ratio,
            reserve_output_tokens=p.reserve_output_tokens,
            strategy=self.strategy,
            precompute_ratio=p.precompute_ratio,
            swap_cap=p.swap_cap,
        )
        return replace(
            self,
            clear_at=fresh.clear_at,
            summarize_at=fresh.summarize_at,
            clear_at_least=fresh.clear_at_least,
            precompute_at=fresh.precompute_at,
        )


def _with_instruction(messages: Sequence[Mapping[str, object]], instruction: str) -> list[dict[str, object]]:
    """Append a summary instruction after messages, merging into a trailing user message to keep alternating roles."""
    out = [dict(m) for m in messages]
    if out and out[-1].get("role") == "user":
        merged = dict(out[-1])
        content = merged.get("content")
        if isinstance(content, list):
            merged["content"] = [*content, {"type": "text", "text": instruction}]
        else:
            merged["content"] = f"{content or ''}\n\n{instruction}"
        return [*out[:-1], merged]
    return [*out, {"role": "user", "content": instruction}]


class SummaryCut(RuntimeError):
    """The summary reply ended before the model finished it (the repetition guard stopped it, or it hit a length limit)."""


class StreamReply(NamedTuple):
    text: str
    called: bool
    cut: str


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


async def _read_stream(
    stream: AsyncIterator[ev.Event],
    on_usage: Callable[[int, int, int], None] | None = None,
    on_first_event: Callable[[], None] | None = None,
) -> StreamReply:
    """Read a summary reply to its end. A StreamRestart throws away what came before it, the cut mark included."""
    parts: list[str] = []
    called, cut = False, ""
    with without_runaway_cap():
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
    text = "".join(parts).strip()
    if not called and contains_raw_tool_call_markup(text):
        called = True
    return StreamReply(text, called, cut)


def _open_summary_stream(
    model: "ModelClient",
    messages: list[dict[str, object]],
    tools: list[dict[str, object]],
    sampling: object | None,
) -> AsyncIterator[ev.Event]:
    if sampling is not None and accepts_kwarg(model.stream, "sampling"):
        stream_fn: Callable[..., AsyncIterator[ev.Event]] = model.stream
        return stream_fn(messages, tools, sampling=sampling)
    return model.stream(messages, tools)


async def summarize(
    model: "ModelClient",
    system_prompt: str,
    messages: Sequence[Mapping[str, object]],
    extra_instructions: str = "",
    on_usage: Callable[[int, int], None] | None = None,
    instruction: str | None = None,
    *,
    sampling: object | None = None,
) -> str:
    req: list[dict[str, object]] = [
        {"role": "system", "content": system_prompt},
        *_with_instruction(messages, summary_instruction(extra_instructions) if instruction is None else instruction),
    ]
    record = None if on_usage is None else lambda p, c, _cached: on_usage(p, c)
    reply = await _read_stream(_open_summary_stream(model, req, [], sampling), record)
    if reply.cut:
        raise SummaryCut(f"摘要被截斷：{reply.cut}")
    if reply.called:
        raise RuntimeError("模型在摘要回覆中誤輸出工具呼叫")
    if not reply.text:
        raise RuntimeError("模型回傳空白摘要")
    return reply.text


async def summarize_on_main_prefix(
    model: "ModelClient",
    main_messages: Sequence[Mapping[str, object]],
    tools: Sequence[Mapping[str, object]],
    instruction: str,
    on_usage: Callable[[int, int, int], None] | None = None,
    *,
    sampling: object | None = None,
    retry_on_tool_call: bool = False,
) -> str | None:
    """Summarize on the main conversation prefix and tool schemas to hit server KV cache."""
    tool_list = [dict(t) for t in tools]
    reply = await _read_stream(
        _open_summary_stream(model, _with_instruction(main_messages, instruction), tool_list, sampling),
        on_usage,
    )
    if reply.cut:
        return None
    if reply.called and retry_on_tool_call:
        retry_inst = instruction + NO_TOOL_RETRY_REMINDER
        reply = await _read_stream(
            _open_summary_stream(model, _with_instruction(main_messages, retry_inst), tool_list, sampling),
            on_usage,
        )
    return None if reply.called or reply.cut or not reply.text else reply.text


def join_instruction(messages: Sequence[Mapping[str, object]], instruction: str) -> list[dict[str, object]]:
    """The rule that puts an instruction after a conversation (no two user messages in a row), under its public name."""
    return _with_instruction(messages, instruction)


async def read_summary_reply(
    model: "ModelClient",
    request: Sequence[Mapping[str, object]],
    tools: Sequence[Mapping[str, object]],
    on_usage: Callable[[int, int, int], None] | None = None,
    on_first_event: Callable[[], None] | None = None,
    *,
    sampling: object | None = None,
) -> tuple[str, str]:
    """One summary request of the precompute strategy. Returns (text, '') or ('', reason)."""
    req_list = [dict(m) for m in request]
    tool_list = [dict(t) for t in tools]
    reply = await _read_stream(_open_summary_stream(model, req_list, tool_list, sampling), on_usage, on_first_event)
    if reply.called:
        return "", "the model called a tool"
    if reply.cut:
        return "", reply.cut
    return (reply.text, "") if reply.text else ("", "the reply was empty")


__all__ = [
    "ALL_USER_MESSAGES_TAG",
    "CLEARED",
    "COMPACTION_STRATEGIES",
    "CUT_FINISH_REASONS",
    "EXTERNALIZABLE_INPUT_TOOLS",
    "FOCUS_HINT_SLOT",
    "IMAGE_OMITTED_MARKER",
    "INCREMENTAL_SUMMARY_PROMPT",
    "KEPT_INTRO",
    "KEPT_TOOLS",
    "KNOWN_STR_QUARTERS",
    "MAX_TAIL_TOOL_ROUNDS",
    "NOT_A_USER_MESSAGE_RULE",
    "OVERFLOW_MARKERS",
    "OVERSIZED_TOOL_INPUT_CHARS",
    "POINTER_END",
    "POINTER_HEAD",
    "READ_CLEARED_NOTE",
    "RECOVERY_BOUNDARY_NOTES",
    "RECOVERY_CONTINUE",
    "RECOVERY_HEADER_END",
    "SHARD_SECTIONS",
    "SUMMARY_PROMPT",
    "SUMMARY_SECTIONS",
    "USER_MESSAGE_EXCLUSIONS",
    "USER_MESSAGE_TAG",
    "CompactionConfig",
    "KeptItem",
    "MessageTokenMemo",
    "OccurrencePathResolver",
    "RehydratedFile",
    "RehydrationResult",
    "StreamReply",
    "SummaryCut",
    "SummarySection",
    "WindowPolicy",
    "clamp_summary_budget",
    "clear_old_tool_outputs",
    "cleared_placeholder",
    "collect_kept",
    "compute_compaction_thresholds",
    "compute_rehydration_budget",
    "content_text",
    "context_pointer",
    "drop_dangling_stripped_assistants",
    "estimate_message",
    "estimate_text",
    "estimate_tokens",
    "externalize_tool_call_inputs",
    "extract_modified_files",
    "extract_modified_files_from_calls",
    "extract_structured_state",
    "extract_tail_file_paths",
    "fit_tool_results",
    "image_count",
    "incremental_summary_instruction",
    "is_cleared",
    "is_context_overflow",
    "is_cut_reason",
    "is_dedup_stub_result",
    "is_image_part",
    "is_permission_denial_result",
    "join_instruction",
    "kept_context",
    "kept_tail_note",
    "merge_kept",
    "normalize_modified_path",
    "parse_kept",
    "parse_overflow_context_limit",
    "precompute_instruction",
    "precompute_prompt",
    "progressive_hard_truncate",
    "read_cleared_placeholder",
    "read_summary_reply",
    "recovery_header",
    "rehydrate_modified_files",
    "render_rehydrated_files",
    "resolve_path",
    "result_calls",
    "result_names",
    "sanitize_summary_tags",
    "select_recent_tail",
    "shard_instruction",
    "shorten_message",
    "shrink_for_summary",
    "split_anchored_summary",
    "strip_tail_noise",
    "summarize",
    "summarize_on_main_prefix",
    "summary_instruction",
    "summary_message",
    "text_quarters",
    "tool_args",
    "tool_call_list",
    "tool_names_used",
    "tool_occurrences",
    "unread_results",
    "without_images",
]
