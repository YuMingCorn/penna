"""Summary preparation, header assembly, rehydration trimming, and summary model invocation for runtime compaction."""

from __future__ import annotations

import asyncio
import json
import re
import tempfile
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

from penna.config.defaults import float_constant, int_constant
from penna.context.artifacts import session_artifact_catalog
from penna.context.compact import (
    CompactionConfig,
    MessageTokenMemo,
    OccurrencePathResolver,
    RehydrationResult,
    SummaryCut,
    clamp_summary_budget,
    collect_kept,
    compute_rehydration_budget,
    estimate_message,
    estimate_text,
    estimate_tokens,
    externalize_tool_call_inputs,
    extract_modified_files,
    extract_structured_state,
    extract_tail_file_paths,
    fit_tool_results,
    incremental_summary_instruction,
    kept_context,
    kept_tail_note,
    merge_kept,
    parse_kept,
    precompute_instruction,
    progressive_hard_truncate,
    recovery_header,
    rehydrate_modified_files,
    render_rehydrated_files,
    select_recent_tail,
    shorten_message,
    shrink_for_summary,
    split_anchored_summary,
    strip_tail_noise,
    summarize,
    summarize_on_main_prefix,
    summary_instruction,
    summary_message,
    tool_names_used,
)
from penna.context.precompute import (
    USER_MESSAGES_REBUILT_NOTE,
    adapt_summary_messages,
    carry_forward,
    parse_user_messages,
)
from penna.model.client import (
    MODEL_CALL_ERRORS,
    bind_auxiliary_retry,
    is_endpoint_failure,
)
from penna.model.pool import NoModelConfiguredError
from penna.model.sampling import Sampling
from penna.runtime.core.compaction_fork import fork_summary_sampling
from penna.runtime.core.compaction_sidecar import (
    compute_summary_budget_limit,
    effective_window_cap,
    header_then_tail,
    known_secrets,
    read_deny_filter,
    shrink_messages_for_worker,
    worker_prompt_budget,
)
from penna.runtime.core.executor import workdir_relative_path
from penna.utils.attachments import extract_text_from_content
from penna.utils.redact import redact

if TYPE_CHECKING:
    from penna.model.client import ModelClient
    from penna.model.endpoint import SlotReservation
    from penna.model.pool import ModelPool
    from penna.runtime.agent.agent import Agent


_SAFE_SPILL_SID = re.compile(r"[^A-Za-z0-9_.-]+")


class SummaryTokensLike(Protocol):
    """Minimal Tokens contract required by summary invocation and error handling."""

    low_yield_clears: int

    def upper_bound(self, system: str, messages: Sequence[Mapping[str, object]]) -> int: ...


@dataclass(frozen=True)
class SummaryDispatch:
    """Resolved summary worker model, slot reservation, and prefix-sharing metadata."""

    model: ModelClient
    reservation: SlotReservation | None
    shares_for_prefix: bool
    worker_window: int
    overflowed: bool
    shared_with_lead_ep: bool


@dataclass(frozen=True)
class SummaryInputs:
    """Prepared inputs for one summary request, carrying precomputed token state across stages."""

    originals: list[dict[str, object]]
    tail: list[dict[str, object]]
    cut_idx: int
    to_summarize: list[dict[str, object]]
    first_kept: dict[str, object] | None
    kept: int
    cold_instruction: str
    before_msgs: int = 0
    memo: MessageTokenMemo = field(default_factory=MessageTokenMemo)


@dataclass(frozen=True)
class _HeaderParts:
    """Static recovery-header sections computed once and reused across rehydration candidates."""

    request: str
    sources: str
    kept: str
    tasks: str
    artifacts: str
    structured: str
    tools_used: tuple[str, ...]


def summary_sampling(model: object) -> Sampling | None:
    """Return effort='none' for summary calls unless the model already has an explicit effort."""
    current = getattr(getattr(model, "sampling", None), "effort", None)
    return Sampling(effort="none") if current is None else None


def task_state(agent: Agent) -> str:
    """Render the open task summary for the recovery header, or empty string on I/O failure."""
    tasks = agent.services.tasks
    try:
        return tasks.render_compact(25) if tasks is not None and tasks.open_count() else ""
    except OSError:
        return ""


def output_path_for(agent: Agent) -> Callable[..., str] | None:
    """Build an occurrence-aware resolver mapping tool call IDs to workspace-relative output paths."""
    session = agent.scope.session
    trace = session.trace
    ephemeral: dict[tuple[str, str], list[str]] = session.ephemeral_outputs
    if trace is None and not ephemeral:
        return None
    name, workdir = agent.scope.name, agent.scope.workdir

    def path_for(call_id: str, occurrence: int = -1) -> str:
        if not call_id:
            return ""
        entries = (
            trace.output_paths(name, call_id)
            if trace is not None
            else list(ephemeral.get((name, call_id), ()))
        )
        if not entries:
            entries = list(ephemeral.get((name, call_id), ()))
        if not entries:
            return ""
        if occurrence >= 0:
            full = entries[occurrence] if occurrence < len(entries) else ""
        else:
            full = entries[-1]
        return workdir_relative_path(Path(full), workdir) if full else ""

    return OccurrencePathResolver(path_for)


def input_spill_dir(agent: Agent) -> Path | None:
    """Return the session-scoped directory for externalized oversized tool inputs."""
    session = agent.scope.session
    if bool(getattr(session, "persist", False)):
        layout = getattr(session, "layout", None)
        spills_dir = getattr(layout, "spills_dir", None)
        if isinstance(spills_dir, Path):
            if session.ephemeral_root is None:
                session.ephemeral_root = spills_dir
            return spills_dir / "tool_inputs"
    root = session.ephemeral_root
    if not isinstance(root, Path):
        sid = _SAFE_SPILL_SID.sub("_", str(session.id or "ephemeral"))[:48]
        root = Path(tempfile.gettempdir()) / "penna-artifacts" / sid
        session.ephemeral_root = root
    return root / "tool_inputs"


def session_path_str(agent: Agent) -> str:
    """Return the workspace-relative session archive path when persistence is enabled."""
    session = agent.scope.session
    if not session.persist or not getattr(session, "path", None):
        return ""
    return workdir_relative_path(Path(session.path), agent.scope.workdir)


def record_sources(agent: Agent) -> str:
    """Describe available pre-compaction archives and trace directories for the recovery header."""
    session, workdir = agent.scope.session, agent.scope.workdir
    parts: list[str] = []
    if session.persist:
        parts.append(
            "Use ReadSessionArchive when you need to inspect or search "
            "original pre-compaction conversation turns."
        )
    if session.trace is not None:
        parts.append(
            f"Full tool outputs and model requests are in the trace directory "
            f"{workdir_relative_path(Path(session.trace.root), workdir)}."
        )
    return " ".join(parts)


def contains_text(messages: Sequence[Mapping[str, object]], text: str) -> bool:
    """Return True when `text` appears as a verbatim paragraph block inside any user message."""
    if not text:
        return True
    needle = f"\n\n{text}\n\n"
    for m in messages:
        content = extract_text_from_content(m.get("content")) if m.get("role") == "user" else ""
        if f"\n\n{content}\n\n".find(needle) != -1:
            return True
    return False


def sanitize_tail(agent: Agent, tail: list[dict[str, object]]) -> list[dict[str, object]]:
    """Externalize failed/malformed oversized tool_calls and strip redundant dedup/denial noise from a kept tail."""
    if not tail:
        return []
    sanitized, _ = externalize_tool_call_inputs(
        tail,
        failed_only=True,
        spill_dir=input_spill_dir(agent),
        workdir=agent.scope.workdir,
        session_path=session_path_str(agent),
    )
    return strip_tail_noise(sanitized)


def is_local_model(agent: Agent) -> bool:
    """Return True when the agent guard profile targets a local model."""
    return agent.config.guards.get("model_profile") == "local"


def shares_server(agent: Agent) -> bool:
    """Return True when the compact model runs on the lead model's server and can reuse its prefix cache."""
    pool: ModelPool | None = agent.services.model_pool
    if pool is None:
        return True
    lead = agent.lead_model
    if lead is None:
        return False
    try:
        return pool.shares_server(pool.for_role("compact"), lead)
    except NoModelConfiguredError:
        return False


def _prepare_header_parts(
    agent: Agent,
    originals: Sequence[Mapping[str, object]],
    tail: Sequence[Mapping[str, object]],
    cut: int,
    prompt: str,
    cfg: CompactionConfig,
    *,
    overflow: bool,
    nine: bool,
) -> _HeaderParts:
    request = "" if contains_text(tail, prompt) else prompt
    sources = record_sources(agent)
    in_tail = {item.slot: item.text for item in collect_kept(tail)}
    carried = [
        item
        for item in merge_kept(parse_kept(originals), collect_kept(originals))
        if in_tail.get(item.slot) != item.text
        and not (request and item.kind == "skill" and not item.call_id and item.text in request)
    ]
    kept = kept_context(
        carried,
        (cfg.summarize_at // 2 if overflow else cfg.summarize_at) // 4,
        output_path_for(agent),
        sources,
    )
    tasks = task_state(agent)
    artifacts = session_artifact_catalog(agent.scope.session)
    structured = extract_structured_state(
        originals,
        active_goal=request,
        fallback_goal_from_messages=bool(request),
        workdir=agent.scope.workdir,
    )
    tools = tuple(tool_names_used(originals[:cut])) if nine else ()
    return _HeaderParts(
        request=request,
        sources=sources,
        kept=kept,
        tasks=tasks,
        artifacts=artifacts,
        structured=structured,
        tools_used=tools,
    )


def _render_header(
    parts: _HeaderParts,
    summary: str,
    *,
    nine: bool,
    rehydrated: str,
) -> dict[str, object]:
    if nine:
        return recovery_header(
            summary,
            parts.request,
            parts.tasks,
            parts.sources,
            parts.kept,
            structured_state=parts.structured,
            tools_used=parts.tools_used,
            rehydrated=rehydrated,
            artifacts=parts.artifacts,
        )
    return summary_message(
        summary,
        parts.request,
        parts.tasks,
        parts.sources,
        parts.kept,
        structured_state=parts.structured,
        rehydrated=rehydrated,
        artifacts=parts.artifacts,
    )


def build_recovery_header(
    agent: Agent,
    summary: str,
    originals: Sequence[Mapping[str, object]],
    tail: Sequence[Mapping[str, object]],
    cut: int,
    prompt: str,
    cfg: CompactionConfig,
    *,
    overflow: bool,
    nine: bool,
    rehydrated: str = "",
) -> dict[str, object]:
    """Build the first message of a compacted conversation: summary, structured state, kept context, and tasks."""
    parts = _prepare_header_parts(agent, originals, tail, cut, prompt, cfg, overflow=overflow, nine=nine)
    return _render_header(parts, summary, nine=nine, rehydrated=rehydrated)


async def compute_rehydration(
    agent: Agent,
    originals: Sequence[Mapping[str, object]],
    tail: Sequence[Mapping[str, object]],
    cfg: CompactionConfig,
    *,
    overflow: bool,
    window_override: int = 0,
    before_msgs: int | None = None,
) -> RehydrationResult:
    """Re-read recently modified workspace files within the post-compaction rehydration token budget."""
    if getattr(agent, "is_remote", False):
        return RehydrationResult(files=(), total_tokens=0, skipped=())
    orig_tokens = before_msgs if before_msgs is not None else estimate_tokens(agent.scope.session.messages)
    eff_window = window_override if window_override > 0 else agent.window_tokens()
    budget = compute_rehydration_budget(
        window=eff_window,
        summarize_at=cfg.summarize_at,
        before_msgs=orig_tokens,
        overflow=overflow,
    )
    if budget <= 0:
        return RehydrationResult(files=(), total_tokens=0, skipped=())
    workdir = agent.scope.workdir
    modified = extract_modified_files(originals, workdir=workdir)
    if not modified:
        return RehydrationResult(files=(), total_tokens=0, skipped=())
    return await asyncio.to_thread(
        rehydrate_modified_files,
        modified,
        workdir,
        budget_tokens=budget,
        exclude_paths=extract_tail_file_paths(tail, workdir=workdir),
        deny_filter=read_deny_filter(agent),
        known_secrets=known_secrets(agent),
    )


def check_base_inflation(
    agent: Agent,
    summary: str,
    originals: Sequence[Mapping[str, object]],
    tail: list[dict[str, object]],
    cut: int,
    prompt: str,
    cfg: CompactionConfig,
    *,
    before: int,
    overflow: bool,
    nine: bool,
    tail_sanitized: bool = False,
    before_msgs: int | None = None,
    memo: MessageTokenMemo | None = None,
) -> bool:
    """Return True when the summary header alone inflates >= original conversation tokens."""
    orig_tokens = (
        before_msgs
        if before_msgs is not None
        else (memo.total(agent.scope.session.messages) if memo is not None else estimate_tokens(agent.scope.session.messages))
    )
    clean_tail = tail if tail_sanitized else sanitize_tail(agent, tail)
    base_header = build_recovery_header(
        agent,
        summary,
        originals,
        clean_tail,
        cut,
        prompt,
        cfg,
        overflow=overflow,
        nine=nine,
        rehydrated="",
    )
    header_tokens = estimate_message(base_header)
    if orig_tokens > 0 and header_tokens >= orig_tokens:
        return True
    if not overflow and before > 0:
        sys_tokens = estimate_message({"role": "system", "content": agent.system_prompt()})
        if sys_tokens + header_tokens >= before:
            return True
    return False


def fallback_truncate_with_pointers(
    agent: Agent,
    originals: Sequence[Mapping[str, object]],
    cfg: CompactionConfig,
    *,
    before: int,
    overflow: bool,
    memo: MessageTokenMemo | None = None,
) -> tuple[list[dict[str, object]] | None, str]:
    """Fall back to progressive truncation with Context Pointers when a sync summary inflates."""
    _ = cfg
    active_memo = memo if memo is not None else MessageTokenMemo()
    before_msgs = active_memo.total(originals)
    if before_msgs <= 0:
        return None, ""
    min_ratio = float_constant("COMPACT_MIN_REDUCTION_RATIO")
    target = max(1, int(before_msgs * (1.0 - min_ratio)))
    truncated, shortened_count = progressive_hard_truncate(
        [dict(m) for m in originals],
        target,
        path_for=output_path_for(agent),
        session_path=session_path_str(agent),
        spill_dir=input_spill_dir(agent),
        workdir=agent.scope.workdir,
    )
    if shortened_count <= 0:
        return None, ""
    trunc_msgs = active_memo.total(truncated)
    if trunc_msgs >= before_msgs:
        return None, ""
    if not overflow and before > 0:
        sys_tokens = estimate_message({"role": "system", "content": agent.system_prompt()})
        if sys_tokens + trunc_msgs >= before:
            return None, ""
    return truncated, f"摘要膨脹，已中止換手並改用截短與 Context Pointer 備援（截短 {shortened_count} 則訊息）"


def shorter_messages(
    agent: Agent,
    new: list[dict[str, object]],
    *,
    before_msgs: int | None = None,
    memo: MessageTokenMemo | None = None,
) -> tuple[list[dict[str, object]] | None, str]:
    """Ensure compacted messages shrink by at least COMPACT_MIN_REDUCTION_RATIO, progressively truncating if needed."""
    active_memo = memo if memo is not None else MessageTokenMemo()
    orig_tokens = before_msgs if before_msgs is not None else active_memo.total(agent.scope.session.messages)
    min_ratio = float_constant("COMPACT_MIN_REDUCTION_RATIO")
    note = ""
    new_tokens = active_memo.total(new)
    if orig_tokens > 0 and (orig_tokens - new_tokens) / orig_tokens < min_ratio:
        new, shortened = progressive_hard_truncate(
            new,
            max(1, int(orig_tokens * (1.0 - min_ratio))),
            path_for=output_path_for(agent),
            session_path=session_path_str(agent),
            spill_dir=input_spill_dir(agent),
            workdir=agent.scope.workdir,
        )
        if shortened > 0:
            note = f"已漸進截短 {shortened} 則過長訊息"
        new_tokens = active_memo.total(new)
    return (new if new_tokens < orig_tokens else None), note


def build_shortened_compacted(
    agent: Agent,
    summary: str,
    originals: Sequence[Mapping[str, object]],
    tail: list[dict[str, object]],
    cut: int,
    prompt: str,
    cfg: CompactionConfig,
    *,
    overflow: bool,
    nine: bool,
    rehydration: RehydrationResult,
    tail_sanitized: bool = False,
    before_msgs: int | None = None,
    memo: MessageTokenMemo | None = None,
) -> tuple[list[dict[str, object]] | None, str]:
    """Assemble compacted messages with rehydration, precomputing static header sections and tail token cost once."""
    clean_tail = tail if tail_sanitized else sanitize_tail(agent, tail)
    active_memo = memo if memo is not None else MessageTokenMemo()
    orig_tokens = before_msgs if before_msgs is not None else active_memo.total(agent.scope.session.messages)
    min_ratio = float_constant("COMPACT_MIN_REDUCTION_RATIO")
    target = max(1, int(orig_tokens * (1.0 - min_ratio))) if orig_tokens > 0 else 0

    parts = _prepare_header_parts(agent, originals, clean_tail, cut, prompt, cfg, overflow=overflow, nine=nine)

    if rehydration.files and orig_tokens > 0:
        merges_first = bool(clean_tail) and clean_tail[0].get("role") == "user"
        tail_rest_tokens = active_memo.total(clean_tail, 1) if merges_first else active_memo.total(clean_tail)
        for keep_n in range(len(rehydration.files), 0, -1):
            kept_files = rehydration.files[:keep_n]
            trimmed = RehydrationResult(
                files=kept_files,
                total_tokens=sum(f.tokens for f in kept_files),
                skipped=rehydration.skipped,
            )
            header = _render_header(parts, summary, nine=nine, rehydrated=render_rehydrated_files(trimmed))
            candidate = header_then_tail(header, clean_tail)
            cand_tokens = estimate_message(candidate[0]) + tail_rest_tokens
            if cand_tokens <= target and cand_tokens < orig_tokens:
                return candidate, ""

    base_header = _render_header(parts, summary, nine=nine, rehydrated="")
    return shorter_messages(
        agent,
        header_then_tail(base_header, clean_tail),
        before_msgs=orig_tokens,
        memo=active_memo,
    )


def nine_instruction(
    agent: Agent,
    messages: Sequence[Mapping[str, object]],
    extra: str,
    kept_note: str = "",
) -> str:
    """Build the one-request nine-section instruction for the precompute strategy's synchronous fallback."""
    msg_list = [dict(m) for m in messages]
    return precompute_instruction(
        extra=extra,
        kept_note=kept_note,
        local=is_local_model(agent),
        carries_previous=parse_user_messages(msg_list) is not None,
        wrap_user_messages=True,
    )


def summary_request_text(
    agent: Agent,
    messages: Sequence[Mapping[str, object]],
    extra: str,
    first_kept: Mapping[str, object] | None,
    kept: int,
    *,
    nine: bool,
    tools_listed: bool,
) -> str:
    """Build the instruction ending every summary request, main-prefix or cold."""
    note = kept_tail_note(first_kept, kept, tools_listed=tools_listed)
    if nine:
        return nine_instruction(agent, messages, extra, note)
    if tools_listed and agent.effective_compaction().incremental_merge and split_anchored_summary(messages)[0]:
        inc_note = (
            "Preserve all verified facts, exact paths, symbols, error codes, and constraints from the earlier "
            "<conversation-summary> verbatim unless explicitly superseded, merge only the newer messages after it, "
            "and never fabricate absent, truncated, or cleared details."
        )
        note = "\n".join(x for x in (note, inc_note) if x)
    return summary_instruction(extra, note)


async def summary_on_main_prefix(
    agent: Agent,
    model: ModelClient,
    system: str,
    used: int,
    extra: str,
    first_kept: Mapping[str, object] | None,
    kept: int,
    nine: bool = False,
    *,
    shares_for_prefix: bool | None = None,
    window: int | None = None,
    retry_on_tool_call: bool = False,
) -> str | None:
    """Reuse the main conversation's system prompt, messages, and tools to preserve prefix cache."""
    eff_window = agent.window_tokens() if window is None else window
    eff_shares = shares_server(agent) if shares_for_prefix is None else shares_for_prefix
    if eff_window <= 0 or not eff_shares:
        return None
    messages, schemas = agent.main_request()
    messages[0] = {"role": "system", "content": system}
    instruction = summary_request_text(
        agent, messages[1:], extra, first_kept, kept, nine=nine, tools_listed=True
    )
    eff_user_budget = clamp_summary_budget(agent.effective_compaction().user_messages_budget, eff_window)
    reserve = clamp_summary_budget(
        int_constant("COMPACT_SUMMARY_OUTPUT_BUDGET") + (eff_user_budget if nine else 0),
        eff_window,
    )
    needed = used + estimate_text(json.dumps(schemas, ensure_ascii=False)) + estimate_text(instruction) + reserve
    if needed > eff_window:
        return None
    try:
        with bind_auxiliary_retry():
            return await summarize_on_main_prefix(
                model,
                messages,
                schemas,
                instruction,
                on_usage=agent.record_model_call,
                sampling=fork_summary_sampling(agent, model),
                retry_on_tool_call=retry_on_tool_call,
            )
    except asyncio.CancelledError:
        raise
    except MODEL_CALL_ERRORS as exc:
        if is_endpoint_failure(exc):
            raise
        return None


def prepare_summary_inputs(
    agent: Agent,
    originals: list[dict[str, object]],
    msgs: list[dict[str, object]],
    prompt: str,
    system: str,
    extra: str,
    cfg: CompactionConfig,
    *,
    overflow: bool,
    nine: bool,
    spill_dir: Path | None,
    session_path: str,
    effective_window: int = 0,
    inputs_externalized: bool = False,
) -> SummaryInputs | None:
    """Build the kept tail, shrunk summary slice, and cold instruction with one shared MessageTokenMemo."""
    memo = MessageTokenMemo()
    before_msgs = memo.total(agent.scope.session.messages)
    if overflow:
        msgs = [shorten_message(m) for m in msgs]
    tail: list[dict[str, object]] = []
    cut_idx = len(originals)
    cut_len = 0
    to_summarize = msgs
    if cfg.keep_recent_turns > 0:
        tail_budget = (
            min(max(2_000, cfg.summarize_at // 8), max(256, cfg.summarize_at // 3))
            if overflow
            else min(max(4_000, cfg.summarize_at // 4), max(512, cfg.summarize_at // 2))
        )
        if not overflow:
            fit_tool_results(
                msgs,
                tail_budget,
                output_path_for(agent),
                spill_dir=spill_dir,
                workdir=agent.scope.workdir,
                session_path=session_path,
                externalize_failed=not inputs_externalized,
            )
        raw_tail = select_recent_tail(msgs, cfg.keep_recent_turns, max_tokens=tail_budget, memo=memo)
        if raw_tail and len(raw_tail) < len(msgs):
            cut_len = len(raw_tail)
            cut_idx = len(originals) - cut_len
            to_summarize = msgs[:-cut_len]
        tail = strip_tail_noise(raw_tail) if inputs_externalized else sanitize_tail(agent, raw_tail)
    cut = bool(tail) and cut_len > 0 and cut_len < len(msgs)
    first_kept, kept = (tail[0], len(tail)) if cut else (None, 0)
    cold_instruction = summary_request_text(
        agent, originals, extra, first_kept, kept, nine=nine, tools_listed=False
    )
    eff_win = effective_window if effective_window > 0 else agent.window_tokens()
    summary_limit = compute_summary_budget_limit(
        cfg, system, cold_instruction, overflow=overflow, nine=nine, eff_win=eff_win
    )
    if cfg.incremental_merge:
        inc_source = [dict(m) for m in originals[:cut_idx]]
        inc_prior, inc_delta = split_anchored_summary(inc_source)
        if inc_prior and inc_delta:
            remaining = summary_limit - estimate_text(inc_prior)
            if remaining > 0:
                shrunk_delta = shrink_for_summary(inc_delta, remaining, session_path=session_path, memo=memo)
                to_summarize = [inc_source[0], *shrunk_delta]
            else:
                to_summarize = shrink_for_summary(to_summarize, summary_limit, session_path=session_path, memo=memo)
        else:
            to_summarize = shrink_for_summary(to_summarize, summary_limit, session_path=session_path, memo=memo)
    else:
        to_summarize = shrink_for_summary(to_summarize, summary_limit, session_path=session_path, memo=memo)
    floor = header_then_tail(
        build_recovery_header(
            agent, "", originals, tail, cut_idx, prompt, cfg, overflow=overflow, nine=nine, rehydrated=""
        ),
        tail,
    )
    if shorter_messages(agent, floor, before_msgs=before_msgs, memo=memo)[0] is None:
        return None
    return SummaryInputs(
        originals=originals,
        tail=tail,
        cut_idx=cut_idx,
        to_summarize=to_summarize,
        first_kept=first_kept,
        kept=kept,
        cold_instruction=cold_instruction,
        before_msgs=before_msgs,
        memo=memo,
    )


async def invoke_summary(
    agent: Agent,
    tokens: SummaryTokensLike,
    dispatched: SummaryDispatch,
    system: str,
    extra: str,
    inputs: SummaryInputs,
    to_summarize: list[dict[str, object]],
    *,
    overflow: bool,
    nine: bool,
    instruction: str | None = None,
    fork_only: bool = False,
) -> str | None:
    """Invoke the summary model, preferring main-prefix fork reuse before falling back to a cold call."""
    text = None
    if not overflow and dispatched.shares_for_prefix:
        upper = tokens.upper_bound(system, agent.scope.session.model_messages())
        text = await summary_on_main_prefix(
            agent,
            dispatched.model,
            system,
            upper,
            extra,
            inputs.first_kept,
            inputs.kept,
            nine=nine,
            shares_for_prefix=dispatched.shares_for_prefix,
            window=dispatched.worker_window,
            retry_on_tool_call=fork_only,
        )
    if text is None and fork_only:
        return None
    if text is None:
        with bind_auxiliary_retry():
            text = await summarize(
                dispatched.model,
                system,
                to_summarize,
                extra,
                on_usage=agent.record_model_call,
                instruction=inputs.cold_instruction if instruction is None else instruction,
                sampling=summary_sampling(dispatched.model),
            )
    return text


async def execute_summary_call(
    agent: Agent,
    tokens: SummaryTokensLike,
    dispatched: SummaryDispatch,
    inputs: SummaryInputs,
    system: str,
    extra: str,
    cfg: CompactionConfig,
    *,
    overflow: bool,
    nine: bool,
    effective_window: int = 0,
    fork_only: bool = False,
    timeout_fn: Callable[[object], float],
    dispatch_tier1_fn: Callable[[], Awaitable[SummaryDispatch | None]],
    trace_model_fn: Callable[[ModelClient], ModelClient],
) -> tuple[str | None, str]:
    """Run the summary model call with tier1 overflow fallback, carry-forward, and reservation cleanup."""
    if fork_only and not dispatched.shares_for_prefix:
        if dispatched.reservation is not None:
            dispatched.reservation.release()
        return None, "單槽模式僅允許前綴相容的 Cache-Safe Fork 摘要，已跳過冷摘要"
    session, name = agent.scope.session, agent.scope.name
    reservation = dispatched.reservation
    to_summarize = inputs.to_summarize
    instruction = inputs.cold_instruction
    if cfg.incremental_merge:
        prior_summary, delta_messages = split_anchored_summary(inputs.to_summarize)
        if prior_summary and delta_messages:
            to_summarize = delta_messages
            kept_note = kept_tail_note(inputs.first_kept, inputs.kept, tools_listed=False)
            instruction = incremental_summary_instruction(prior_summary, extra, kept_note)
    detail = ""
    try:
        worker_window = dispatched.worker_window
        eff_user_budget, overhead, available = worker_prompt_budget(
            cfg, system, instruction, worker_window=worker_window, nine=nine
        )
        if (dispatched.overflowed or not dispatched.shares_for_prefix) and worker_window > 0:
            adapted = adapt_summary_messages(to_summarize, available)
            if adapted is not None:
                to_summarize = adapted
            elif dispatched.overflowed:
                if reservation is not None:
                    reservation.release()
                    reservation = None
                fallback = await dispatch_tier1_fn()
                if fallback is None:
                    raise RuntimeError("tier1 compaction dispatch returned None")
                dispatched = fallback
                reservation = fallback.reservation
                worker_window = dispatched.worker_window
                eff_user_budget = clamp_summary_budget(cfg.user_messages_budget, worker_window)
            else:
                lead_window = effective_window_cap(agent.window_tokens(), effective_window)
                lead = agent.lead_model
                if lead is not None and lead_window > worker_window:
                    pool = agent.services.model_pool
                    fb_model = pool.failover(lead, role="lead") if pool is not None else lead
                    if reservation is not None:
                        reservation.release()
                        reservation = None
                    dispatched = SummaryDispatch(
                        model=trace_model_fn(fb_model),
                        reservation=None,
                        shares_for_prefix=False,
                        worker_window=lead_window,
                        overflowed=False,
                        shared_with_lead_ep=False,
                    )
                    worker_window = lead_window
                    eff_user_budget = clamp_summary_budget(cfg.user_messages_budget, worker_window)
                else:
                    to_summarize = shrink_messages_for_worker(
                        to_summarize,
                        worker_window=worker_window,
                        overhead=overhead,
                        available=available,
                        shrink_fn=shrink_for_summary,
                        fallback_fn=lambda ms: [shorten_message(m, 120) for m in ms[-1:]],
                    )
        timeout_s = timeout_fn(dispatched.model)
        try:
            if reservation is not None:
                async with reservation.hold(shared_with_lead=dispatched.shared_with_lead_ep, background=False):
                    text = await asyncio.wait_for(
                        invoke_summary(
                            agent,
                            tokens,
                            dispatched,
                            system,
                            extra,
                            inputs,
                            to_summarize,
                            overflow=overflow,
                            nine=nine,
                            instruction=instruction,
                            fork_only=fork_only,
                        ),
                        timeout=timeout_s,
                    )
            else:
                text = await asyncio.wait_for(
                    invoke_summary(
                        agent,
                        tokens,
                        dispatched,
                        system,
                        extra,
                        inputs,
                        to_summarize,
                        overflow=overflow,
                        nine=nine,
                        instruction=instruction,
                        fork_only=fork_only,
                    ),
                    timeout=timeout_s,
                )
            if text is None:
                return None, "單槽 Cache-Safe Fork 摘要未套用（視窗餘量不足或回覆無效），維持原對話"
            if nine:
                previous = parse_user_messages(inputs.originals)
                text, rebuilt = carry_forward(text, previous, eff_user_budget, inputs.originals[: inputs.cut_idx])
                if rebuilt:
                    detail = USER_MESSAGES_REBUILT_NOTE
                    session.log("carry_forward_rebuilt", agent=name, snapshot=inputs.cut_idx)
            return text, detail
        except asyncio.CancelledError:
            tokens.low_yield_clears = 0
            raise
        except TimeoutError:
            session.log(
                "summary_failed",
                agent=name,
                error=redact(f"TimeoutError: summary timed out after {timeout_s:g}s"),
            )
            if not overflow:
                return None, f"摘要逾時（{timeout_s:g}s）；對話保持原樣，下次門檻或再執行 /compact 會重試"
            text = "(摘要失敗，較早的對話已捨棄；最近幾輪保留在下面。完整紀錄在下面列出的檔案，需要時可以讀取)"
            if nine:
                text, _ = carry_forward(
                    text,
                    parse_user_messages(inputs.originals),
                    eff_user_budget,
                    inputs.originals[: inputs.cut_idx],
                )
            return text, f"摘要逾時（{timeout_s:g}s），已捨棄較早的對話（保留最近 {len(inputs.tail)} 則訊息）"
        except MODEL_CALL_ERRORS as e:
            session.log("summary_failed", agent=name, error=redact(f"{type(e).__name__}: {e}"))
            err_name = e if isinstance(e, SummaryCut) else type(e).__name__
            if not overflow:
                return None, f"摘要失敗：{err_name}；對話保持原樣，下次門檻或再執行 /compact 會重試"
            text = "(摘要失敗，較早的對話已捨棄；最近幾輪保留在下面。完整紀錄在下面列出的檔案，需要時可以讀取)"
            if nine:
                text, _ = carry_forward(
                    text,
                    parse_user_messages(inputs.originals),
                    eff_user_budget,
                    inputs.originals[: inputs.cut_idx],
                )
            return text, f"摘要失敗，已捨棄較早的對話（保留最近 {len(inputs.tail)} 則訊息）：{err_name}"
    finally:
        if reservation is not None:
            reservation.release()


__all__ = [
    "SummaryDispatch",
    "SummaryInputs",
    "SummaryTokensLike",
    "build_recovery_header",
    "build_shortened_compacted",
    "check_base_inflation",
    "compute_rehydration",
    "contains_text",
    "execute_summary_call",
    "fallback_truncate_with_pointers",
    "input_spill_dir",
    "invoke_summary",
    "is_local_model",
    "nine_instruction",
    "output_path_for",
    "prepare_summary_inputs",
    "record_sources",
    "sanitize_tail",
    "session_path_str",
    "shares_server",
    "shorter_messages",
    "summary_on_main_prefix",
    "summary_request_text",
    "summary_sampling",
    "task_state",
]
