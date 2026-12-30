"""Context compaction at run time: when to clear old tool outputs, summarize, or swap in a precomputed Summary.

The pure pieces (thresholds, clearing, prompts, header assembly) live in penna.context.compact and
penna.context.precompute; this module drives them for one Agent."""

from __future__ import annotations

import asyncio
import json
import re
import tempfile
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, Protocol

from penna.config.defaults import CONSTANTS, float_constant, int_constant
from penna.context.artifacts import session_artifact_catalog
from penna.context.compact import (
    CompactionConfig,
    MessageTokenMemo,
    OccurrencePathResolver,
    RehydrationResult,
    SummaryCut,
    clamp_summary_budget,
    clear_old_tool_outputs,
    collect_kept,
    compute_rehydration_budget,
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
    Sidecar,
    SidecarCircuitBreaker,
    SidecarState,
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
from penna.model.structured import OutputSchema, call_stream
from penna.runtime.core.compaction_fork import (
    defer_pre_compact_memory_wal,
    evaluate_clear_cost,
    fork_summary_sampling,
    is_lead_kv_isolated,
)
from penna.runtime.core.compaction_sidecar import (
    apply_window_override,
    clear_reclamation_floor,
    compute_summary_budget_limit,
    effective_window_cap,
    handle_single_slot_summary_stage,
    header_then_tail,
    is_single_slot_llm_compaction_blocked,
    known_secrets,
    read_deny_filter,
    resolve_summary_timeout_s,
    run_sidecar_stage,
    shared_with_lead_ep,
    shrink_messages_for_worker,
    sidecar_news,
    start_sidecar,
    update_refill_thrash,
    worker_prompt_budget,
)
from penna.runtime.core.executor import workdir_relative_path
from penna.runtime.core.hook_origin import HookOrigin
from penna.trace.recorder import spill_ephemeral_output, traced
from penna.utils import events as ev
from penna.utils.attachments import extract_text_from_content
from penna.utils.redact import redact

if TYPE_CHECKING:
    from penna.model.client import ModelClient
    from penna.model.endpoint import SlotReservation
    from penna.model.pool import ModelPool
    from penna.runtime.agent.agent import Agent


class _StreamableModelLike(Protocol):
    def stream(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> AsyncIterator[ev.Event]: ...


class _NamedTracedModel:
    """Adapts a traced stream wrapper to `ModelClient`/`SummaryModel` without losing model metadata or `output_schema`."""

    def __init__(self, inner: _StreamableModelLike, base: ModelClient) -> None:
        self._inner = inner
        self.name = base.name
        self.window = getattr(base, "window", None)
        self.base_url = str(getattr(base, "base_url", "") or "")
        self.timeout_s = getattr(base, "timeout_s", None)
        self.sampling = getattr(base, "sampling", None)

    def stream(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        *,
        output_schema: OutputSchema | None = None,
        sampling: Sampling | None = None,
    ) -> AsyncIterator[ev.Event]:
        return call_stream(self._inner, messages, tools, output_schema=output_schema, sampling=sampling)


def _summary_sampling(model: object) -> Sampling | None:
    """Return effort='none' for summary calls unless the model already has an explicit effort."""
    current = getattr(getattr(model, "sampling", None), "effort", None)
    return Sampling(effort="none") if current is None else None


def adapt_traced_model(wrapped: _StreamableModelLike, base: ModelClient) -> ModelClient:
    """Return `base` directly when untraced, or a `ModelClient`-compatible metadata wrapper around `wrapped`."""
    if wrapped is base:
        return base
    return _NamedTracedModel(wrapped, base)


def _task_state(agent: Agent) -> str:
    tasks = agent.services.tasks
    try:
        return tasks.render_compact(25) if tasks is not None and tasks.open_count() else ""
    except OSError:
        return ""


MAX_CONSECUTIVE_SUMMARY_FAILURES = 3
MAX_IMMEDIATE_REFILL_THRASH = 3


class Tokens:
    def __init__(self, *, memo: MessageTokenMemo | None = None) -> None:
        self.reported = 0
        self.count_at_report = 0
        self.next_compact_at = 0   # 壓縮後的冷卻門檻：token 沒長到這裡之前，門檻壓縮不再觸發（reset 不清它）
        self.low_yield_clears = 0  # 連續低效益清除的次數（reset 不清它）
        self.summary_failures = 0
        self.auto_compact_disabled = False
        self.refill_thrash_streak = 0
        self.last_summary_msg_count = 0
        self.last_summary_progress: frozenset[str] = frozenset()
        self.compaction_thrash_stop: str | None = None
        self.sidecar_breaker = SidecarCircuitBreaker()
        self._messages = memo if memo is not None else MessageTokenMemo()
        self._system_text = ""
        self._system_estimate = 0
        self._schemas_ref: list[dict[str, object]] | None = None
        self._schemas_estimate = 0

    def begin_request(self) -> None:
        """Reset per-request counters and breakers while preserving message/system/schema token caches."""
        self.reported = 0
        self.count_at_report = 0
        self.next_compact_at = 0
        self.low_yield_clears = 0
        self.summary_failures = 0
        self.auto_compact_disabled = False
        self.refill_thrash_streak = 0
        self.last_summary_msg_count = 0
        self.last_summary_progress = frozenset()
        self.compaction_thrash_stop = None

    def report(self, prompt_tokens: int, message_count: int) -> None:
        self.reported, self.count_at_report = prompt_tokens, message_count

    def reset(self) -> None:
        self.reported = self.count_at_report = 0
        self._messages.clear()

    def current(self, system: str, messages: list[dict[str, Any]]) -> int:
        est = self._estimate_system(system) + self._messages.total(messages)
        if self.reported:
            est = max(est, self.reported + self._messages.total(messages, self.count_at_report))
        return est

    def upper_bound(self, system: str, messages: list[dict[str, Any]]) -> int:
        """偏高的 token 數：伺服器回報過的部分照用，只有字元估計的部分加 25%。
        字元估計跟伺服器實際算的差多少看內容：在 qwen 上整體約少 2%，依內容類型從高 8%（JSON）到少 10%（數字多的文字）。"""
        if self.reported:
            padded = self.reported + self._messages.total(messages, self.count_at_report) * 5 // 4
        else:
            padded = (self._estimate_system(system) + self._messages.total(messages)) * 5 // 4
        return max(padded, self.current(system, messages))

    def schema_tokens(self, schemas: Sequence[Mapping[str, object]]) -> int:
        if self._schemas_ref is None or self._schemas_ref != schemas:
            self._schemas_ref = [dict(s) for s in schemas]
            self._schemas_estimate = estimate_text(json.dumps(schemas, ensure_ascii=False))
        return self._schemas_estimate

    def total_with_schemas(self, messages: list[dict[str, object]], schemas: Sequence[Mapping[str, object]]) -> int:
        first_content = messages[0].get("content") if messages else None
        if (messages and len(messages[0]) == 2 and messages[0].get("role") == "system"
                and isinstance(first_content, str)):
            msg_tokens = self._estimate_system(first_content) + self._messages.total(messages, 1)
        else:
            msg_tokens = self._messages.total(messages)
        return msg_tokens + self.schema_tokens(schemas)

    def _estimate_system(self, system: str) -> int:
        if not self._system_estimate or system != self._system_text:
            self._system_text = system
            self._system_estimate = estimate_tokens([{"role": "system", "content": system}])
        return self._system_estimate


def agent_tokens(agent: Agent) -> Tokens:
    """Return the Agent's reusable Tokens instance, resetting per-request state while keeping token caches."""
    tokens = agent._tokens
    if tokens is None:
        tokens = agent._tokens = Tokens()
    else:
        tokens.begin_request()
    return tokens


def _cooldown(after: int, threshold: int) -> int:
    return after + max(int_constant("COMPACT_COOLDOWN_FLOOR_TOKENS"), threshold // int_constant("COMPACT_COOLDOWN_DIVISOR"))


def _output_path_for(agent: Agent) -> Callable[..., str] | None:
    session = agent.scope.session
    trace = session.trace
    ephemeral: dict[tuple[str, str], list[str]] = session.ephemeral_outputs
    if trace is None and not ephemeral:
        return None
    name, workdir = agent.scope.name, agent.scope.workdir

    def path_for(call_id: str, occurrence: int = -1) -> str:
        if not call_id:
            return ""
        entries = trace.output_paths(name, call_id) if trace is not None else list(ephemeral.get((name, call_id), ()))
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


def _lazy_spill_for(agent: Agent) -> Callable[[str, str, str], str]:
    session = agent.scope.session
    agent_name = agent.scope.name

    def spill(call_id: str, tool_name: str, text: str) -> str:
        spilled = spill_ephemeral_output(
            session,
            call_id,
            tool_name,
            text,
            agent=agent_name,
            record_lookup=False,
        )
        return spilled.as_posix() if spilled is not None else ""

    return spill


_SAFE_SPILL_SID = re.compile(r"[^A-Za-z0-9_.-]+")


def _input_spill_dir(agent: Agent) -> Path | None:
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


def _sanitize_tail(agent: Agent, tail: list[dict[str, object]]) -> list[dict[str, object]]:
    """Externalize failed/malformed oversized tool_calls and strip redundant dedup/denial noise from a kept tail."""
    if not tail:
        return []
    sanitized, _ = externalize_tool_call_inputs(
        tail,
        failed_only=True,
        spill_dir=_input_spill_dir(agent),
        workdir=agent.scope.workdir,
        session_path=_session_path_str(agent),
    )
    return strip_tail_noise(sanitized)


def _session_path_str(agent: Agent) -> str:
    session = agent.scope.session
    if not session.persist or not getattr(session, "path", None):
        return ""
    return workdir_relative_path(Path(session.path), agent.scope.workdir)


def _record_sources(agent: Agent) -> str:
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


def _contains_text(messages: list[dict[str, Any]], text: str) -> bool:
    if not text:
        return True
    for m in messages:
        content = extract_text_from_content(m.get("content")) if m.get("role") == "user" else ""
        if f"\n\n{content}\n\n".find(f"\n\n{text}\n\n") != -1:
            return True
    return False


def _compact_model(agent: Agent) -> ModelClient:
    """The model that writes Summaries: the pool's compact role with failover, traced under the session."""
    pool: ModelPool | None = agent.services.model_pool
    if pool is not None:
        model = pool.failover(pool.for_role("compact"), role="compact")
    elif agent.scope.model is not None:
        model = agent.scope.model
    else:
        raise NoModelConfiguredError(role="compact")
    return adapt_traced_model(traced(model, agent.scope.session, "compact", agent.scope.name), model)


def _model_window_tokens(model: object, fallback: int = 0) -> int:
    fact = getattr(model, "window", None)
    tokens = getattr(fact, "tokens", 0)
    if isinstance(tokens, int) and tokens > 0:
        return tokens
    return fallback


def _effective_summary_timeout_s(model: object, *, input_tokens: int | None = None) -> float:
    """Resolve effective summary/sidecar per-attempt timeout."""
    return resolve_summary_timeout_s(
        model,
        configured=float_constant("COMPACT_SUMMARY_TIMEOUT_S"),
        default_timeout=float(CONSTANTS["COMPACT_SUMMARY_TIMEOUT_S"].default),
        input_tokens=input_tokens,
    )


@dataclass(frozen=True)
class _SummaryDispatch:
    model: ModelClient
    reservation: SlotReservation | None
    shares_for_prefix: bool
    worker_window: int
    overflowed: bool
    shared_with_lead_ep: bool


async def _dispatch_summary(
    agent: Agent,
    *,
    deferrable: bool,
    background: bool,
    min_context_tokens: int = 0,
    explicit: str = "",
    effective_window: int = 0,
) -> _SummaryDispatch | None:
    """Resolve a summary worker via unified slot-aware dispatch (ADR 0004), with safe fallback for minimal stubs."""
    pool = agent.services.model_pool
    lead = agent.lead_model
    lead_window = effective_window_cap(agent.window_tokens(), effective_window)
    if pool is not None and hasattr(pool, "dispatch_auxiliary"):
        decision = await pool.dispatch_auxiliary(
            "summary",
            explicit=explicit,
            deferrable=deferrable,
            min_context_tokens=min_context_tokens,
            background=background,
        )
        if decision is None:
            return None
        reservation = decision.reservation
        dispatched_ok = False
        try:
            raw_model = decision.model
            worker_window = _model_window_tokens(raw_model, fallback=lead_window)
            shares_srv = pool.shares_server(raw_model, lead) if lead is not None else False
            if effective_window > 0 and shares_srv:
                worker_window = min(worker_window, effective_window) if worker_window > 0 else effective_window
            window_matches = (worker_window == lead_window) or (worker_window <= 0) or (lead_window <= 0)
            failover_model = pool.failover(raw_model, role="compact")
            traced_model = adapt_traced_model(
                traced(failover_model, agent.scope.session, "compact", agent.scope.name), failover_model
            )
            shared_ep = shared_with_lead_ep(pool, reservation)
            dispatched_ok = True
        finally:
            if not dispatched_ok and reservation is not None:
                reservation.release()
        return _SummaryDispatch(
            model=traced_model,
            reservation=reservation,
            shares_for_prefix=(shares_srv and window_matches),
            worker_window=worker_window,
            overflowed=decision.overflowed,
            shared_with_lead_ep=shared_ep,
        )
    model = _compact_model(agent)
    return _SummaryDispatch(
        model=model,
        reservation=None,
        shares_for_prefix=_shares_server(agent),
        worker_window=lead_window,
        overflowed=False,
        shared_with_lead_ep=False,
    )


def _rebased(agent: Agent, tokens: Tokens, *, refresh_prompt: bool = True) -> int:
    """The messages changed under the prefix cache: optionally refresh the system prompt (full compaction/swap),
    forget the token counts, and measure the conversation again."""
    if refresh_prompt:
        agent.refresh_system_prompt()
    tokens.reset()
    return tokens.current(agent.system_prompt(), agent.scope.session.model_messages())


async def _compute_rehydration(
    agent: Agent,
    originals: list[dict[str, Any]],
    tail: list[dict[str, Any]],
    cfg: CompactionConfig,
    *,
    overflow: bool,
    window_override: int = 0,
) -> RehydrationResult:
    if getattr(agent, "is_remote", False):
        return RehydrationResult(files=(), total_tokens=0, skipped=())
    before_msgs = estimate_tokens(agent.scope.session.messages)
    eff_window = window_override if window_override > 0 else agent.window_tokens()
    budget = compute_rehydration_budget(
        window=eff_window,
        summarize_at=cfg.summarize_at,
        before_msgs=before_msgs,
        overflow=overflow,
    )
    if budget <= 0:
        return RehydrationResult(files=(), total_tokens=0, skipped=())
    workdir = agent.scope.workdir
    modified = extract_modified_files(originals, workdir=workdir)
    if not modified:
        return RehydrationResult(files=(), total_tokens=0, skipped=())
    return await asyncio.to_thread(
        rehydrate_modified_files, modified, workdir,
        budget_tokens=budget, exclude_paths=extract_tail_file_paths(tail, workdir=workdir),
        deny_filter=read_deny_filter(agent), known_secrets=known_secrets(agent),
    )


def _recovery_header(agent: Agent, summary: str, originals: list[dict[str, Any]], tail: list[dict[str, Any]], cut: int,
                     prompt: str, cfg: CompactionConfig, *, overflow: bool, nine: bool,
                     rehydrated: str = "") -> dict[str, object]:
    """The first message of a compacted conversation: the Summary and what lets the model go on without the old
    messages. cut = how many of `originals` the Summary covers; `tail` is what stays after them."""
    # 目前的請求原文一定要留著：尾段裡沒有它（例如尾段從背景通知或 stop hook 回饋開始）就寫進摘要標頭
    request = "" if _contains_text(tail, prompt) else prompt
    sources = _record_sources(agent)
    # 每個 Skill 的最新全文與每一筆 AskUser 的問答原文：接上前一次標頭帶的。尾段裡原文還完整看得到的不重複帶
    # （尾段是清除、截短之後的副本：那邊已被換成佔位字或截短的，原文照帶）；目前的請求已逐字在標頭裡的 /<名稱> 內文也不重複。
    # 預算是摘要預算的四分之一（溢位時摘要預算減半），放不下就丟並留一行指向完整原文
    in_tail = {item.slot: item.text for item in collect_kept(tail)}
    carried = [item for item in merge_kept(parse_kept(originals), collect_kept(originals))
               if in_tail.get(item.slot) != item.text
               and not (request and item.kind == "skill" and not item.call_id and item.text in request)]
    kept = kept_context(carried, (cfg.summarize_at // 2 if overflow else cfg.summarize_at) // 4,
                        _output_path_for(agent), sources)
    task_text = _task_state(agent)
    artifacts_text = session_artifact_catalog(agent.scope.session)
    # 請求原文還在尾段時不再寫進標頭（request 為空），目標欄只指向最近的訊息；任務清單只在 <current-tasks> 輸出一次
    structured = extract_structured_state(originals, active_goal=request,
                                          fallback_goal_from_messages=bool(request),
                                          workdir=agent.scope.workdir)
    if nine:
        return recovery_header(summary, request, task_text, sources, kept, structured_state=structured,
                               tools_used=tool_names_used(originals[:cut]), rehydrated=rehydrated,
                               artifacts=artifacts_text)
    return summary_message(summary, request, task_text, sources, kept, structured_state=structured,
                           rehydrated=rehydrated, artifacts=artifacts_text)


def _check_base_inflation(
    agent: Agent,
    summary: str,
    originals: list[dict[str, Any]],
    tail: list[dict[str, Any]],
    cut: int,
    prompt: str,
    cfg: CompactionConfig,
    *,
    before: int,
    overflow: bool,
    nine: bool,
) -> bool:
    """Return True when the summary header alone inflates >= original conversation tokens."""
    before_msgs = estimate_tokens(agent.scope.session.messages)
    sanitized_tail = _sanitize_tail(agent, tail)
    base_header = _recovery_header(
        agent, summary, originals, sanitized_tail, cut, prompt, cfg,
        overflow=overflow, nine=nine, rehydrated="",
    )
    header_tokens = estimate_tokens([base_header])
    if before_msgs > 0 and header_tokens >= before_msgs:
        return True
    if not overflow and before > 0:
        sys_tokens = estimate_tokens([{"role": "system", "content": agent.system_prompt()}])
        if sys_tokens + header_tokens >= before:
            return True
    return False


def _fallback_truncate_with_pointers(
    agent: Agent,
    originals: list[dict[str, Any]],
    cfg: CompactionConfig,
    *,
    before: int,
    overflow: bool,
) -> tuple[list[dict[str, Any]] | None, str]:
    """Fall back to progressive truncation with Context Pointers when a sync summary inflates."""
    before_msgs = estimate_tokens(originals)
    if before_msgs <= 0:
        return None, ""
    min_ratio = float_constant("COMPACT_MIN_REDUCTION_RATIO")
    target = max(1, int(before_msgs * (1.0 - min_ratio)))
    truncated, shortened_count = progressive_hard_truncate(
        [dict(m) for m in originals],
        target,
        path_for=_output_path_for(agent),
        session_path=_session_path_str(agent),
        spill_dir=_input_spill_dir(agent),
        workdir=agent.scope.workdir,
    )
    if shortened_count <= 0:
        return None, ""
    trunc_msgs = estimate_tokens(truncated)
    if trunc_msgs >= before_msgs:
        return None, ""
    if not overflow and before > 0:
        sys_tokens = estimate_tokens([{"role": "system", "content": agent.system_prompt()}])
        if sys_tokens + trunc_msgs >= before:
            return None, ""
    return truncated, f"摘要膨脹，已中止換手並改用截短與 Context Pointer 備援（截短 {shortened_count} 則訊息）"


def _build_shortened_compacted(
    agent: Agent,
    summary: str,
    originals: list[dict[str, Any]],
    tail: list[dict[str, Any]],
    cut: int,
    prompt: str,
    cfg: CompactionConfig,
    *,
    overflow: bool,
    nine: bool,
    rehydration: RehydrationResult,
) -> tuple[list[dict[str, Any]] | None, str]:
    """Assemble compacted messages with rehydration, gracefully trimming rehydrated files before ever truncating tail."""
    tail = _sanitize_tail(agent, tail)
    before_msgs = estimate_tokens(agent.scope.session.messages)
    min_ratio = float_constant("COMPACT_MIN_REDUCTION_RATIO")
    target = max(1, int(before_msgs * (1.0 - min_ratio))) if before_msgs > 0 else 0

    if rehydration.files and before_msgs > 0:
        for keep_n in range(len(rehydration.files), 0, -1):
            trimmed = RehydrationResult(
                files=rehydration.files[:keep_n],
                total_tokens=sum(f.tokens for f in rehydration.files[:keep_n]),
                skipped=rehydration.skipped,
            )
            header = _recovery_header(
                agent, summary, originals, tail, cut, prompt, cfg,
                overflow=overflow, nine=nine, rehydrated=render_rehydrated_files(trimmed),
            )
            candidate = header_then_tail(header, tail)
            cand_tokens = estimate_tokens(candidate)
            if cand_tokens <= target and cand_tokens < before_msgs:
                return candidate, ""

    base_header = _recovery_header(
        agent, summary, originals, tail, cut, prompt, cfg,
        overflow=overflow, nine=nine, rehydrated="",
    )
    return _shorter(agent, header_then_tail(base_header, tail))


def _shorter(agent: Agent, new: list[dict[str, Any]]) -> tuple[list[dict[str, Any]] | None, str]:
    """The compacted conversation must be shorter than the one it replaces, by at least COMPACT_MIN_REDUCTION_RATIO;
    when it is not, shorten its longest messages. Returns (messages, note about what was shortened), or (None, note)
    when the result is still not shorter."""
    before_msgs = estimate_tokens(agent.scope.session.messages)
    min_ratio = float_constant("COMPACT_MIN_REDUCTION_RATIO")
    note = ""
    if before_msgs > 0 and (before_msgs - estimate_tokens(new)) / before_msgs < min_ratio:
        new, shortened = progressive_hard_truncate(
            new,
            max(1, int(before_msgs * (1.0 - min_ratio))),
            path_for=_output_path_for(agent),
            session_path=_session_path_str(agent),
            spill_dir=_input_spill_dir(agent),
            workdir=agent.scope.workdir,
        )
        if shortened > 0:
            note = f"已漸進截短 {shortened} 則過長訊息"
    return (new if estimate_tokens(new) < before_msgs else None), note


_NOT_SHORTER = {"summary": "摘要不會讓對話變短，保留原本的訊息", "swap": "換手不會讓對話變短，保留原本的訊息"}


def _unchanged(agent: Agent, tokens: Tokens, cfg: CompactionConfig, before: int, shown_before: int,
               kind: Literal["summary", "swap"]) -> ev.CompactionDone:
    """The compaction would not make the conversation shorter, so nothing changes. No growth, no retry: the next
    attempt waits until the conversation has grown. The summary request's prompt tokens do not count as the context."""
    tokens.next_compact_at = min(_cooldown(before, cfg.summarize_at), cfg.summarize_at)
    agent.scope.usage.set_context_tokens(shown_before)
    return ev.CompactionDone(kind=kind, tokens_before=before, tokens_after=before, detail=_NOT_SHORTER[kind])


def _shares_server(agent: Agent) -> bool:
    """The compact model runs on the main model's server, so a request that repeats the main prefix hits its cache."""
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


async def _summary_on_main_prefix(agent: Agent, model: ModelClient, system: str, used: int, extra: str,
                                  first_kept: dict[str, Any] | None, kept: int, nine: bool = False,
                                  *, shares_for_prefix: bool | None = None, window: int | None = None,
                                  retry_on_tool_call: bool = False) -> str | None:
    """沿用主對話的請求（系統提示、訊息、工具清單）以保留前綴快取；不相容或無效時回傳 None。"""
    eff_window = agent.window_tokens() if window is None else window
    eff_shares = _shares_server(agent) if shares_for_prefix is None else shares_for_prefix
    if eff_window <= 0 or not eff_shares:
        return None
    messages, schemas = agent.main_request()
    messages[0] = {"role": "system", "content": system}
    instruction = _summary_request_text(agent, messages[1:], extra, first_kept, kept, nine=nine, tools_listed=True)
    eff_user_budget = clamp_summary_budget(agent.effective_compaction().user_messages_budget, eff_window)
    reserve = clamp_summary_budget(int_constant("COMPACT_SUMMARY_OUTPUT_BUDGET") + (eff_user_budget if nine else 0), eff_window)
    needed = used + estimate_text(json.dumps(schemas, ensure_ascii=False)) + estimate_text(instruction) + reserve
    if needed > eff_window:
        return None
    try:
        with bind_auxiliary_retry():
            return await summarize_on_main_prefix(
                model, messages, schemas, instruction, on_usage=agent.record_model_call,
                sampling=fork_summary_sampling(agent, model), retry_on_tool_call=retry_on_tool_call,
            )
    except asyncio.CancelledError:
        raise
    except MODEL_CALL_ERRORS as exc:
        if is_endpoint_failure(exc):
            raise
        return None


def _is_local_model(agent: Agent) -> bool:
    return agent.config.guards.get("model_profile") == "local"


def _summary_request_text(agent: Agent, messages: list[dict[str, Any]], extra: str, first_kept: dict[str, Any] | None,
                          kept: int, *, nine: bool, tools_listed: bool) -> str:
    """The instruction that ends every summary request, main-prefix or cold: the prompt, the note about the newest
    messages that stay after the Summary, then the user's /compact instructions."""
    note = kept_tail_note(first_kept, kept, tools_listed=tools_listed)
    if nine:
        return _nine_instruction(agent, messages, extra, note)
    if tools_listed and agent.effective_compaction().incremental_merge and split_anchored_summary(messages)[0]:
        inc_note = (
            "Preserve all verified facts, exact paths, symbols, error codes, and constraints from the earlier "
            "<conversation-summary> verbatim unless explicitly superseded, merge only the newer messages after it, "
            "and never fabricate absent, truncated, or cleared details."
        )
        note = "\n".join(x for x in (note, inc_note) if x)
    return summary_instruction(extra, note)


def _nine_instruction(agent: Agent, messages: list[dict[str, Any]], extra: str, kept_note: str = "") -> str:
    """The one-request nine-section instruction (the precompute strategy's synchronous fallback)."""
    return precompute_instruction(extra=extra, kept_note=kept_note, local=_is_local_model(agent),
                                  carries_previous=parse_user_messages(messages) is not None, wrap_user_messages=True)


_sidecar_news = sidecar_news


async def _start_sidecar(agent: Agent, cfg: CompactionConfig, system: str, before: int) -> list[ev.Event]:
    """Start writing the Summary in the background. The Agent owns the task: it outlives this request (Q16)."""
    return await start_sidecar(
        agent,
        cfg,
        system,
        before,
        dispatch_fn=lambda: _dispatch_summary(agent, deferrable=True, background=True),
        timeout_fn=lambda model, input_tokens: _effective_summary_timeout_s(model, input_tokens=input_tokens),
        output_path_fn=_output_path_for,
        sampling_fn=_summary_sampling,
        is_local_fn=_is_local_model,
    )


async def _swap(agent: Agent, tokens: Tokens, prompt: str, cfg: CompactionConfig, sidecar: Sidecar, before: int,
                reason: str) -> AsyncIterator[ev.Event]:
    """Replace every message before the Snapshot with the Sidecar's Summary; the Kept Tail follows.
    User messages stay word for word; long tool output may be shortened when the Swap shrinks the conversation by
    less than 12%."""
    session, usage = agent.scope.session, agent.scope.usage
    shown_before = usage.last_prompt_tokens
    yield ev.CompactionStarted(kind="swap", reason=reason, tokens_before=before)
    usage.compaction()
    overflow = reason == "overflow"
    originals = session.model_messages()
    tail = _sanitize_tail(agent, [dict(m) for m in session.messages[sidecar.snapshot:]])
    rehydration = await _compute_rehydration(agent, originals, tail, cfg, overflow=overflow)
    shortened, detail = _build_shortened_compacted(
        agent, sidecar.summary, originals, tail, sidecar.snapshot, prompt, cfg,
        overflow=overflow, nine=True, rehydration=rehydration,
    )
    if shortened is None:
        agent.discard_sidecar("the swap would not shorten the conversation")
        yield _unchanged(agent, tokens, cfg, before, shown_before, "swap")
        return
    session.replace(shortened)
    if sidecar.user_messages_rebuilt:
        detail = f"{detail}；{USER_MESSAGES_REBUILT_NOTE}" if detail else USER_MESSAGES_REBUILT_NOTE
    after = _rebased(agent, tokens)
    agent.discard_sidecar("swapped")   # used up: the next Sidecar starts from the new conversation (Q13)
    tokens.next_compact_at = 0
    usage.set_context_tokens(after)
    yield ev.CompactionDone(kind="swap", tokens_before=before, tokens_after=after, detail=detail)
    if after >= cfg.precompute_at:   # still above the Swap Point: summarize at once; above the Precompute Point: next Sidecar
        async for e in _compact_pass(agent, tokens, prompt):   # the same compaction: the hooks do not fire again
            yield e


@dataclass
class Pass:
    """One compaction pass as plain data: the facts the stages decide from, and the two flags a stage sets for the next
    stage. compact_context builds it; a test can build one by hand."""
    before: int              # tokens in the conversation now (a stage that shrinks it writes the new size here)
    cfg: CompactionConfig
    system: str              # the system prompt the main conversation last used: the summary request keeps it
    reason: str              # "threshold", "manual" or "overflow"
    forced: bool             # manual and overflow passes skip the threshold checks
    cooldown: int            # Tokens.next_compact_at: a threshold pass stays quiet below it
    shown_before: int        # the context size the UI shows now; a summary that changes nothing puts it back
    extra: str = ""          # the /compact instructions
    escalate: bool = False   # an earlier stage did not bring the size down: the next stage runs whatever its point is
    done: bool = False       # a stage settled the pass: no later stage runs
    effective_window: int = 0  # ephemeral calibrated window override (0 = use agent.window_tokens())


@dataclass(frozen=True)
class Env:
    """The live objects a stage works on. Pass is plain data; this is not."""
    agent: Agent
    tokens: Tokens
    prompt: str              # the user's current request: the Recovery Header keeps it when the Kept Tail does not


class Stage(Protocol):
    """One layer of compaction. due() decides from plain data whether the stage runs in this pass; run() does the work
    and yields the Compaction events (CompactionStarted before it, CompactionDone after it)."""

    def due(self, p: Pass) -> bool: ...

    def run(self, p: Pass, env: Env) -> AsyncIterator[ev.Event]: ...


@dataclass(frozen=True)
class CompactionPipeline:
    """Stages in order. A stage that is not due is skipped; a stage that sets p.done ends the pass."""
    stages: tuple[Stage, ...]

    async def run(self, p: Pass, env: Env) -> AsyncIterator[ev.Event]:
        for stage in self.stages:
            if not stage.due(p):
                continue
            async for e in stage.run(p, env):
                yield e
            if p.done:
                return


def _record_summary_failure(
    agent: Agent,
    tokens: Tokens,
    cfg: CompactionConfig,
    *,
    p: Pass,
    before: int,
    shown_before: int,
    detail: str,
) -> list[ev.Event]:
    """Count a non-manual summary failure toward the 3-failure health breaker and leave the conversation unchanged."""
    events: list[ev.Event] = []
    tokens.low_yield_clears = 0
    if not p.forced:
        tokens.summary_failures += 1
        if tokens.summary_failures >= MAX_CONSECUTIVE_SUMMARY_FAILURES:
            tokens.auto_compact_disabled = True
            events.append(ev.Notice(
                text=f"自動摘要壓縮連續失敗 {tokens.summary_failures} 次，本次請求已暫停自動壓縮；"
                     "可修復摘要模型或手動執行 /compact。"
            ))
    done = _unchanged(agent, tokens, cfg, before, shown_before, "summary")
    done.detail = detail
    events.append(done)
    return events


class ToolOutputClearer:
    """Layer 1: replace old tool outputs and oversized old/failed tool inputs with pointers.
    If clearing would reclaim fewer than the minimum floor (busting KV cache for tiny savings) or still leave
    context >= 75% of window / summarize_at, skip clearing and escalate immediately to summarization."""

    def due(self, p: Pass) -> bool:
        return not p.forced and max(p.cfg.clear_at, p.cooldown) <= p.before < p.cfg.summarize_at

    async def run(self, p: Pass, env: Env) -> AsyncIterator[ev.Event]:
        agent, tokens, cfg = env.agent, env.tokens, p.cfg
        session, usage, name = agent.scope.session, agent.scope.usage, agent.scope.name
        before = p.before
        reason = p.reason
        is_precompute = cfg.strategy == "precompute"
        if is_precompute:
            sc = agent.sidecar
            if (sc is not None and sc.state in (SidecarState.PENDING, SidecarState.READY)
                    and not sc.is_stale_for(session.model_messages(), prefix_epoch=session.prefix_epoch)):
                # Never clear tool outputs underneath a valid in-flight or ready Sidecar.
                return
        window = p.effective_window if p.effective_window > 0 else agent.window_tokens()
        min_reclaim = clear_reclamation_floor(cfg, window)
        high_watermark = min(cfg.summarize_at, int(window * 0.75)) if window > 0 else cfg.summarize_at
        candidate = list(session.messages)
        cleared = clear_old_tool_outputs(
            candidate,
            cfg.keep_tool_results,
            _output_path_for(agent),
            spill_dir=_input_spill_dir(agent),
            workdir=agent.scope.workdir,
            session_path=_session_path_str(agent),
            lazy_spill=_lazy_spill_for(agent),
        )
        single_slot = is_single_slot_llm_compaction_blocked(agent)
        if not cleared:
            if is_precompute:
                if before < (cfg.summarize_at if single_slot else cfg.precompute_at):
                    p.done = True
                return
            if window > 0 and before >= high_watermark:
                p.escalate = True
                return
            p.done = True
            return
        kv_isolated = is_lead_kv_isolated(agent)
        cost = evaluate_clear_cost(session.messages, candidate, min_reclaim=min_reclaim, kv_isolated=kv_isolated, reason=reason)
        reclaimed = cost.reclaimed_tokens
        est_post_clear = max(0, before - reclaimed)
        if not cost.allow:
            if cost.reason == "cost_aware_skip" and session.trace is not None:
                session.trace.record(
                    "clear_skipped_cost_aware", agent=name, first_changed_idx=cost.first_changed_idx,
                    prefix_tokens_before=cost.prefix_tokens_before, invalidated_tokens=cost.invalidated_tokens,
                    reclaimed_tokens=cost.reclaimed_tokens, total_tokens=cost.total_tokens,
                )
            if is_precompute:
                if before < (cfg.summarize_at if single_slot else cfg.precompute_at):
                    p.done = True
            elif single_slot:
                p.escalate = before >= high_watermark
                p.done = not p.escalate
            else:
                p.escalate = True
            return
        if not is_precompute and est_post_clear >= high_watermark:
            p.escalate = not single_slot or before >= high_watermark
            p.done = not p.escalate
            return
        modified_non_tool = any(
            candidate[i] is not session.messages[i] and candidate[i].get("role") != "tool"
            for i in range(len(candidate))
        )
        updates = [{"index": i, "tool_call_id": str(candidate[i].get("tool_call_id") or ""),
                    "content": candidate[i]["content"]}
                   for i in range(len(candidate))
                   if candidate[i] is not session.messages[i] and candidate[i].get("role") == "tool"]
        yield ev.CompactionStarted(kind="clear", reason=reason, tokens_before=before)   # before_compact hook: nothing is cleared yet
        if modified_non_tool:
            session.replace(candidate)
        else:
            session.clear_outputs(updates)
        if (agent.sidecar is not None
                and agent.sidecar.is_stale_for(session.model_messages(), prefix_epoch=session.prefix_epoch)):
            agent.discard_sidecar("tool outputs cleared")
        if session.trace is not None:
            session.trace.record("compaction_cleared", agent=name, tool_call_ids=cleared)
        # 舊的工具輸出被改寫，但系統提示前綴保持凍結以維持快取命中；只有完整摘要 / Swap 才換新的系統提示
        after = _rebased(agent, tokens, refresh_prompt=False)
        tokens.next_compact_at = min(_cooldown(after, cfg.clear_at), cfg.summarize_at)
        usage.set_context_tokens(after)
        yield ev.CompactionDone(kind="clear", tokens_before=before, tokens_after=after,
                                detail=f"清除 {len(cleared)} 筆工具輸出")
        tokens.low_yield_clears = 0
        if is_precompute:
            if after < (cfg.summarize_at if single_slot else cfg.precompute_at):
                p.done = True
                return
            p.before = after
            return
        if after < high_watermark:
            p.done = True
            return
        p.before = after
        p.escalate = True


@dataclass(frozen=True)
class SidecarSummarizer:
    """Layer 2 under the precompute strategy. Below the Precompute Point nothing happens; between the points a Sidecar
    is started; at the Swap Point (or on escalation/manual without extra) a ready, unchanged Summary is swapped in.
    In every other case it leaves the pass open and the next stage writes the Summary now."""

    def due(self, p: Pass) -> bool:
        return True   # every pass: a Sidecar that finished in the background is announced even when nothing else happens

    async def run(self, p: Pass, env: Env) -> AsyncIterator[ev.Event]:
        if is_single_slot_llm_compaction_blocked(env.agent):
            return
        async for e in run_sidecar_stage(
            p,
            env.agent,
            env.tokens.sidecar_breaker,
            start_fn=_start_sidecar,
            swap_fn=lambda sc: _swap(env.agent, env.tokens, env.prompt, p.cfg, sc, p.before, p.reason),
        ):
            yield e


@dataclass(frozen=True)
class _SummaryInputs:
    originals: list[dict[str, Any]]
    tail: list[dict[str, Any]]
    cut_idx: int
    to_summarize: list[dict[str, Any]]
    first_kept: dict[str, Any] | None
    kept: int
    cold_instruction: str


def _prepare_summary_inputs(
    agent: Agent,
    originals: list[dict[str, Any]],
    msgs: list[dict[str, Any]],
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
) -> _SummaryInputs | None:
    """Build the kept tail, shrunk summary slice, and cold instruction. Returns None when even an empty summary
    cannot shorten the conversation."""
    if overflow:   # 原本的內容放不進上下文：過長的訊息先截成頭尾，尾段才放得進較小的預算
        msgs = [shorten_message(m) for m in msgs]
    tail: list[dict[str, Any]] = []
    cut_idx = len(originals)
    cut_len = 0
    to_summarize = msgs
    if cfg.keep_recent_turns > 0:
        # 溢位時尾段也要留（摘要失敗時它是唯一的近況），大視窗維持原有 2000/4000 下限，小視窗（如 4096）上限依 summarize_at 比例縮放
        tail_budget = (
            min(max(2_000, cfg.summarize_at // 8), max(256, cfg.summarize_at // 3))
            if overflow
            else min(max(4_000, cfg.summarize_at // 4), max(512, cfg.summarize_at // 2))
        )
        if not overflow:   # 最新一批還沒讀的結果放不進尾段預算：換成頭尾預覽留給主模型，別整批只進摘要請求
            fit_tool_results(msgs, tail_budget, _output_path_for(agent),
                             spill_dir=spill_dir, workdir=agent.scope.workdir, session_path=session_path)
        raw_tail = select_recent_tail(msgs, cfg.keep_recent_turns, max_tokens=tail_budget)
        if raw_tail and len(raw_tail) < len(msgs):
            cut_len = len(raw_tail)
            cut_idx = len(originals) - cut_len
            to_summarize = msgs[:-cut_len]
        tail = _sanitize_tail(agent, raw_tail)
    # 尾段之後留給主模型逐字看的訊息：兩種摘要請求都要告訴摘要模型，它只摘要在這之前的內容
    cut = bool(tail) and cut_len > 0 and cut_len < len(msgs)
    first_kept, kept = (tail[0], len(tail)) if cut else (None, 0)
    cold_instruction = _summary_request_text(agent, originals, extra, first_kept, kept,
                                             nine=nine, tools_listed=False)
    # 要摘要的內容本身可能就放不進上下文（溢位時一定如此）：先截短再送，小視窗依比例縮小上限
    eff_win = effective_window if effective_window > 0 else agent.window_tokens()
    summary_limit = compute_summary_budget_limit(
        cfg, system, cold_instruction, overflow=overflow, nine=nine, eff_win=eff_win
    )
    if cfg.incremental_merge:
        # Derive incremental input from uncleared originals so older tool outputs keep real head+tail content
        # instead of being erased into [cleared] placeholders before the delta summarizer sees them.
        inc_source = [dict(m) for m in originals[:cut_idx]]
        inc_prior, inc_delta = split_anchored_summary(inc_source)
        if inc_prior and inc_delta:
            remaining = summary_limit - estimate_text(inc_prior)
            if remaining > 0:
                shrunk_delta = shrink_for_summary(inc_delta, remaining, session_path=session_path)
                to_summarize = [inc_source[0], *shrunk_delta]
            else:
                to_summarize = shrink_for_summary(to_summarize, summary_limit, session_path=session_path)
        else:
            to_summarize = shrink_for_summary(to_summarize, summary_limit, session_path=session_path)
    else:
        to_summarize = shrink_for_summary(to_summarize, summary_limit, session_path=session_path)
    # 連空白的摘要都換不出較短的對話（尾段已涵蓋幾乎全部，例如剛壓縮完）：摘要請求只是白花，直接當作沒變短
    floor = header_then_tail(_recovery_header(agent, "", originals, tail, cut_idx, prompt, cfg,
                                              overflow=overflow, nine=nine, rehydrated=""), tail)
    if _shorter(agent, floor)[0] is None:
        return None
    return _SummaryInputs(
        originals=originals,
        tail=tail,
        cut_idx=cut_idx,
        to_summarize=to_summarize,
        first_kept=first_kept,
        kept=kept,
        cold_instruction=cold_instruction,
    )


async def _invoke_summary(
    agent: Agent,
    tokens: Tokens,
    dispatched: _SummaryDispatch,
    system: str,
    extra: str,
    inputs: _SummaryInputs,
    to_summarize: list[dict[str, Any]],
    *,
    overflow: bool,
    nine: bool,
    instruction: str | None = None,
    fork_only: bool = False,
) -> str | None:
    text = None
    if not overflow and dispatched.shares_for_prefix:
        upper = tokens.upper_bound(system, agent.scope.session.model_messages())
        text = await _summary_on_main_prefix(
            agent, dispatched.model, system, upper, extra, inputs.first_kept, inputs.kept,
            nine=nine, shares_for_prefix=dispatched.shares_for_prefix,
            window=dispatched.worker_window, retry_on_tool_call=fork_only,
        )
    if text is None and fork_only:
        return None
    if text is None:
        with bind_auxiliary_retry():
            text = await summarize(
                dispatched.model, system, to_summarize, extra,
                on_usage=agent.record_model_call,
                instruction=inputs.cold_instruction if instruction is None else instruction,
                sampling=_summary_sampling(dispatched.model),
            )
    return text


async def _execute_summary_call(
    agent: Agent,
    tokens: Tokens,
    dispatched: _SummaryDispatch,
    inputs: _SummaryInputs,
    system: str,
    extra: str,
    cfg: CompactionConfig,
    *,
    overflow: bool,
    nine: bool,
    effective_window: int = 0,
    fork_only: bool = False,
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
                # Indivisible unit still exceeds tier2's window: reject overflow and queue on tier1.
                if reservation is not None:
                    reservation.release()
                    reservation = None
                fallback = await _dispatch_summary(
                    agent, deferrable=False, background=False, explicit="tier1",
                    effective_window=effective_window,
                )
                if fallback is None:
                    raise RuntimeError("tier1 compaction dispatch returned None")
                dispatched = fallback
                reservation = fallback.reservation
                worker_window = dispatched.worker_window
                eff_user_budget = clamp_summary_budget(cfg.user_messages_budget, worker_window)
            else:
                # Pinned small worker cannot fit the prompt: fall back to lead if larger, else shrink to fit.
                lead_window = effective_window_cap(agent.window_tokens(), effective_window)
                lead = agent.lead_model
                if lead is not None and lead_window > worker_window:
                    pool = agent.services.model_pool
                    fb_model = pool.failover(lead, role="lead") if pool is not None else lead
                    if reservation is not None:
                        reservation.release()
                        reservation = None
                    dispatched = _SummaryDispatch(
                        model=adapt_traced_model(traced(fb_model, session, "compact", name), fb_model),
                        reservation=None, shares_for_prefix=False, worker_window=lead_window,
                        overflowed=False, shared_with_lead_ep=False,
                    )
                    worker_window = lead_window
                    eff_user_budget = clamp_summary_budget(cfg.user_messages_budget, worker_window)
                else:
                    to_summarize = shrink_messages_for_worker(
                        to_summarize, worker_window=worker_window, overhead=overhead, available=available,
                        shrink_fn=shrink_for_summary, fallback_fn=lambda ms: [shorten_message(m, 120) for m in ms[-1:]],
                    )
        timeout_s = _effective_summary_timeout_s(dispatched.model)
        try:
            if reservation is not None:
                async with reservation.hold(shared_with_lead=dispatched.shared_with_lead_ep, background=False):
                    text = await asyncio.wait_for(
                        _invoke_summary(
                            agent, tokens, dispatched, system, extra, inputs, to_summarize,
                            overflow=overflow, nine=nine, instruction=instruction, fork_only=fork_only,
                        ),
                        timeout=timeout_s,
                    )
            else:
                text = await asyncio.wait_for(
                    _invoke_summary(
                        agent, tokens, dispatched, system, extra, inputs, to_summarize,
                        overflow=overflow, nine=nine, instruction=instruction, fork_only=fork_only,
                    ),
                    timeout=timeout_s,
                )
            if text is None:
                return None, "單槽 Cache-Safe Fork 摘要未套用（視窗餘量不足或回覆無效），維持原對話"
            if nine:   # section 6 of the previous Recovery Header comes first, word for word (Q14)
                previous = parse_user_messages(inputs.originals)
                text, rebuilt = carry_forward(text, previous, eff_user_budget, inputs.originals[:inputs.cut_idx])
                if rebuilt:   # the reply left out the tag: the code wrote section 6
                    detail = USER_MESSAGES_REBUILT_NOTE
                    session.log("carry_forward_rebuilt", agent=name, snapshot=inputs.cut_idx)
            return text, detail
        except asyncio.CancelledError:
            tokens.low_yield_clears = 0
            raise
        except TimeoutError:
            session.log("summary_failed", agent=name, error=redact(f"TimeoutError: summary timed out after {timeout_s:g}s"))
            if not overflow:
                return None, f"摘要逾時（{timeout_s:g}s）；對話保持原樣，下次門檻或再執行 /compact 會重試"
            text = "(摘要失敗，較早的對話已捨棄；最近幾輪保留在下面。完整紀錄在下面列出的檔案，需要時可以讀取)"
            if nine:
                text, _ = carry_forward(text, parse_user_messages(inputs.originals), eff_user_budget,
                                        inputs.originals[:inputs.cut_idx])
            return text, f"摘要逾時（{timeout_s:g}s），已捨棄較早的對話（保留最近 {len(inputs.tail)} 則訊息）"
        except MODEL_CALL_ERRORS as e:
            session.log("summary_failed", agent=name, error=redact(f"{type(e).__name__}: {e}"))
            err_name = e if isinstance(e, SummaryCut) else type(e).__name__
            if not overflow:   # a manual or threshold compaction must not throw the conversation away: the context still fits
                return None, f"摘要失敗：{err_name}；對話保持原樣，下次門檻或再執行 /compact 會重試"
            text = "(摘要失敗，較早的對話已捨棄；最近幾輪保留在下面。完整紀錄在下面列出的檔案，需要時可以讀取)"
            if nine:   # no summary, but the user's messages do not go with it: the code writes section 6 alone
                text, _ = carry_forward(text, parse_user_messages(inputs.originals), eff_user_budget,
                                        inputs.originals[:inputs.cut_idx])
            return text, f"摘要失敗，已捨棄較早的對話（保留最近 {len(inputs.tail)} 則訊息）：{err_name}"
    finally:
        if reservation is not None:
            reservation.release()


@dataclass(frozen=True)
class LLMSummarizer:
    """Layer 2: ask the compact model for a Summary and replace the old messages with it. nine=True is the precompute
    strategy's fallback: the nine-section prompt and the Recovery Header."""
    nine: bool = False

    def due(self, p: Pass) -> bool:
        return p.forced or p.escalate or p.before >= max(p.cfg.clear_at, p.cfg.summarize_at, p.cooldown)

    async def run(self, p: Pass, env: Env) -> AsyncIterator[ev.Event]:
        agent, tokens, cfg = env.agent, env.tokens, p.cfg
        session, usage, name = agent.scope.session, agent.scope.usage, agent.scope.name
        system, extra, prompt, reason = p.system, p.extra, env.prompt, p.reason
        before, shown_before = p.before, p.shown_before
        single_slot = is_single_slot_llm_compaction_blocked(agent)
        if single_slot and reason == "overflow":
            for ev_item in handle_single_slot_summary_stage(
                agent, reason=reason, before=before, shown_before=shown_before, summarize_at=cfg.summarize_at,
                cooldown_fn=_cooldown, set_next_compact_at=lambda nxt: setattr(tokens, "next_compact_at", nxt),
                fallback_truncate_fn=lambda: _fallback_truncate_with_pointers(agent, session.model_messages(), cfg, before=before, overflow=True),
                rebase_fn=lambda: _rebased(agent, tokens, refresh_prompt=False),
            ):
                yield ev_item
            return
        fork_only = single_slot and reason != "manual"
        yield ev.CompactionStarted(kind="summary", reason=reason, tokens_before=before)
        usage.compaction()
        originals = session.model_messages()
        msgs = [dict(m) for m in originals]
        spill_dir, session_path, overflow = _input_spill_dir(agent), _session_path_str(agent), reason == "overflow"
        clear_old_tool_outputs(
            msgs, 0 if overflow else cfg.keep_tool_results, _output_path_for(agent), protect=(),
            spill_dir=spill_dir, workdir=agent.scope.workdir, session_path=session_path, lazy_spill=_lazy_spill_for(agent),
        )
        try:
            dispatched = await _dispatch_summary(agent, deferrable=False, background=False, effective_window=p.effective_window)
            if dispatched is None:
                raise RuntimeError("non-deferrable compaction dispatch returned None")
        except NoModelConfiguredError as e:
            session.log("summary_failed", agent=name, error=redact(f"{type(e).__name__}: {e}"))
            tokens.low_yield_clears = 0
            done = _unchanged(agent, tokens, cfg, before, shown_before, "summary")
            done.detail = str(e)
            yield done
            return
        inputs: _SummaryInputs | None = None
        try:
            inputs = _prepare_summary_inputs(
                agent, originals, msgs, prompt, system, extra, cfg, overflow=overflow, nine=self.nine,
                spill_dir=spill_dir, session_path=session_path, effective_window=p.effective_window,
            )
            if inputs is None:
                for evt in _record_summary_failure(agent, tokens, cfg, p=p, before=before, shown_before=shown_before, detail=_NOT_SHORTER["summary"]):
                    yield evt
                return
        finally:
            if inputs is None and dispatched.reservation is not None:
                dispatched.reservation.release()
        text, detail = await _execute_summary_call(
            agent, tokens, dispatched, inputs, system, extra, cfg, overflow=overflow, nine=self.nine,
            effective_window=p.effective_window, fork_only=fork_only,
        )
        if text is None:
            if fork_only:
                done = _unchanged(agent, tokens, cfg, before, shown_before, "summary")
                done.detail = detail
                yield done
                return
            for ev_item in _record_summary_failure(agent, tokens, cfg, p=p, before=before, shown_before=shown_before, detail=detail):
                yield ev_item
            return
        inflated = _check_base_inflation(
            agent, text, originals, inputs.tail, inputs.cut_idx, prompt, cfg, before=before, overflow=overflow, nine=self.nine,
        )
        shortened: list[dict[str, Any]] | None = None
        if not inflated:
            cached_rehydration = await _compute_rehydration(
                agent, originals, inputs.tail, cfg, overflow=overflow, window_override=p.effective_window,
            )
            shortened, trunc_note = _build_shortened_compacted(
                agent, text, originals, inputs.tail, inputs.cut_idx, prompt, cfg,
                overflow=overflow, nine=self.nine, rehydration=cached_rehydration,
            )
            if trunc_note:
                detail = f"{detail}；{trunc_note}" if detail else trunc_note
        if not inflated and shortened is not None:
            agent.refresh_system_prompt()
            if not overflow and estimate_tokens([{"role": "system", "content": agent.system_prompt()}]) + estimate_tokens(shortened) >= before:
                inflated = True
        if inflated or shortened is None:
            fallback_msgs, fallback_note = _fallback_truncate_with_pointers(agent, originals, cfg, before=before, overflow=overflow)
            if fallback_msgs is not None:
                tokens.low_yield_clears = 0
                notices: list[ev.Event] = []
                if not p.forced:
                    tokens.summary_failures += 1
                    if tokens.summary_failures >= MAX_CONSECUTIVE_SUMMARY_FAILURES:
                        tokens.auto_compact_disabled = True
                        notices.append(ev.Notice(text=f"自動摘要壓縮連續失敗 {tokens.summary_failures} 次，本次請求已暫停自動壓縮；可修復摘要模型或手動執行 /compact。"))
                session.replace(fallback_msgs)
                agent.refresh_system_prompt()
                tokens.reset()
                after = tokens.current(agent.system_prompt(), session.model_messages())
                tokens.next_compact_at = min(_cooldown(after, cfg.summarize_at), cfg.summarize_at)
                usage.set_context_tokens(after)
                for n in notices:
                    yield n
                yield ev.CompactionDone(kind="summary", tokens_before=before, tokens_after=after, detail=fallback_note)
                return
            for ev_item in _record_summary_failure(agent, tokens, cfg, p=p, before=before, shown_before=shown_before, detail=_NOT_SHORTER["summary"]):
                yield ev_item
            return
        session.replace(shortened)
        tokens.low_yield_clears = 0
        tokens.summary_failures = 0
        tokens.auto_compact_disabled = False
        tokens.reset()
        after = tokens.current(agent.system_prompt(), session.model_messages())
        tokens.next_compact_at = min(_cooldown(after, cfg.summarize_at), cfg.summarize_at)
        usage.set_context_tokens(after)
        update_refill_thrash(
            tokens, forced=p.forced, originals=originals, shortened=shortened,
            system=system, before=before, max_streak=MAX_IMMEDIATE_REFILL_THRASH,
            after=after,
            window=(p.effective_window if p.effective_window > 0 else agent.window_tokens()),
        )
        yield ev.CompactionDone(kind="summary", tokens_before=before, tokens_after=after, detail=detail)


# One pipeline per Compaction Strategy (COMPACTION_STRATEGIES). A subagent always runs "sync": effective_compaction()
# turns the lead's precompute configuration into a sync one for it (Q15).
STRATEGIES: dict[str, CompactionPipeline] = {
    "sync": CompactionPipeline((ToolOutputClearer(), LLMSummarizer())),
    "precompute": CompactionPipeline((ToolOutputClearer(), SidecarSummarizer(), LLMSummarizer(nine=True))),
}


async def compact_context(agent: Agent, tokens: Tokens, prompt: str,
                          force_reason: str | None = None, extra: str = "", *,
                          effective_window_override: int | None = None) -> AsyncIterator[ev.Event]:
    """依門檻（或 force_reason="overflow" 時強制）壓縮。產生 Compaction 事件。

    before_compact／after_compact hook 在這裡跑，每次壓縮各一次（只有主 agent；trigger：手動 /compact 是 manual，其餘是 auto）：
    一次壓縮可能先清除再升級成摘要，或換手後接著摘要，整段只算一次。before 在第一個階段開始、還沒動手時跑；
    after 在整段做完後跑，帶最前面的 tokens_before 與最後的 tokens_after。門檻沒到、什麼都沒做的那一趟不觸發。
    「沒變短」與摘要失敗但對話保持原樣也算做完（tokens_after 等於 tokens_before）；被取消的壓縮沒有 after。"""
    if not agent.scope.is_lead:
        async for e in _compact_pass(
            agent, tokens, prompt, force_reason, extra,
            effective_window_override=effective_window_override,
        ):
            yield e
        return
    hooks = agent.services.hooks
    origin = HookOrigin(agent.scope.session, agent.scope.name, agent.scope.depth)
    trigger = "manual" if force_reason == "manual" else "auto"
    first_before: int | None = None
    last_after: int | None = None
    async for e in _compact_pass(
        agent, tokens, prompt, force_reason, extra,
        effective_window_override=effective_window_override,
    ):
        yield e
        if isinstance(e, ev.CompactionStarted) and first_before is None:
            first_before = e.tokens_before
            if agent.config.memory_extraction and not agent.config.memory_read_only:
                if is_single_slot_llm_compaction_blocked(agent):
                    await defer_pre_compact_memory_wal(agent)
                else:
                    try:
                        with bind_auxiliary_retry():
                            await asyncio.wait_for(
                                agent.run_memory_extraction("pre_compact"),
                                timeout=float_constant("PRE_COMPACT_EXTRACTION_TIMEOUT_S"),
                            )
                    except asyncio.TimeoutError:
                        pass
            for ran in await hooks.before_compact(origin, trigger=trigger):
                yield ran
        elif isinstance(e, ev.CompactionDone):
            last_after = e.tokens_after
    if first_before is not None and last_after is not None:
        agent.services.memory_extractor.reset(len(agent.scope.session.messages))
        for ran in await hooks.after_compact(origin, trigger=trigger, tokens_before=first_before,
                                             tokens_after=last_after):
            yield ran


async def _compact_pass(agent: Agent, tokens: Tokens, prompt: str,
                        force_reason: str | None = None, extra: str = "", *,
                        effective_window_override: int | None = None) -> AsyncIterator[ev.Event]:
    if force_reason is None and tokens.auto_compact_disabled:
        return
    if not agent.scope.session.messages and agent.sidecar is not None:
        agent.discard_sidecar("empty conversation")
    if force_reason == "manual":
        tokens.summary_failures = 0
        tokens.auto_compact_disabled = False
        tokens.refill_thrash_streak = 0
        tokens.last_summary_progress = frozenset()
        tokens.compaction_thrash_stop = None
        tokens.sidecar_breaker.reset()
        if extra and agent.sidecar is not None:
            agent.discard_sidecar("/compact with extra instructions")
    cfg, eff_window = apply_window_override(
        agent.effective_compaction(), agent.window_tokens(), effective_window_override
    )
    system = agent.system_prompt()
    p = Pass(before=tokens.current(system, agent.scope.session.model_messages()), cfg=cfg, system=system,
             reason=force_reason or "threshold", forced=bool(force_reason), cooldown=tokens.next_compact_at,
             shown_before=agent.scope.usage.last_prompt_tokens, extra=extra, effective_window=eff_window)
    async for e in STRATEGIES[cfg.strategy].run(p, Env(agent, tokens, prompt)):
        yield e


async def compact_now(agent: Agent, extra: str = "") -> AsyncIterator[ev.Event]:
    session = agent.scope.session
    async for e in compact_context(agent, agent_tokens(agent), "",
                            force_reason="manual", extra=extra):
        e.agent = agent.scope.name
        session.record(e)
        yield e
