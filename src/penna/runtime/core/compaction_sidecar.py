"""Background Sidecar compaction helpers: slot checks, news draining, lifecycle start, and Swap assembly."""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Protocol, TypeVar

from penna.config.defaults import int_constant
from penna.config.primitives import is_placeholder_api_key
from penna.context.compact import (
    CompactionConfig,
    clamp_summary_budget,
    compute_compaction_thresholds,
    estimate_text,
    estimate_tokens,
    incremental_summary_instruction,
    precompute_instruction,
    split_anchored_summary,
)
from penna.context.compact_clearing import tool_call_list
from penna.context.compact_incremental import SIDECAR_COLD_SYSTEM_PROMPT
from penna.context.precompute import (
    SIDECAR_INCREMENTAL_INPUT_CAP_TOKENS,
    Sidecar,
    SidecarCircuitBreaker,
    SidecarState,
    adapt_summary_messages,
    carry_forward,
    dynamic_sidecar_timeout_s,
    parse_user_messages,
    prefix_hash,
    prefix_span_key,
    run_shards,
    snapshot_boundary,
    text_hash,
)
from penna.model.dialect import dialect_kv_isolated
from penna.model.pool import NoModelConfiguredError, evaluate_slot_memory_policy
from penna.model.sampling import Sampling
from penna.utils import events as ev
from penna.utils.redact import MIN_LITERAL_SECRET_CHARS, redact

if TYPE_CHECKING:
    from penna.model.client import ModelClient
    from penna.model.endpoint import SlotReservation
    from penna.model.pool import ModelPool
    from penna.runtime.agent.agent import Agent


class SidecarDispatchLike(Protocol):
    """Minimal view of a resolved summary dispatch needed to launch a Sidecar."""

    @property
    def model(self) -> ModelClient: ...

    @property
    def reservation(self) -> SlotReservation | None: ...

    @property
    def shares_for_prefix(self) -> bool: ...

    @property
    def worker_window(self) -> int: ...

    @property
    def shared_with_lead_ep(self) -> bool: ...


def effective_window_cap(base_window: int, override: int) -> int:
    """Clamp `base_window` down to a positive `override`, or return whichever side is positive."""
    if base_window > 0 and override > 0:
        return min(base_window, override)
    return override if override > 0 else base_window


def apply_window_override(
    cfg: CompactionConfig,
    base_win: int,
    override: int | None,
) -> tuple[CompactionConfig, int]:
    """Return `(effective_cfg, effective_window)` when an ephemeral overflow calibration override is active."""
    if override is None or override <= 0:
        return cfg, 0
    eff_window = effective_window_cap(base_win, override)
    if cfg.policy is not None:
        return cfg.at_window(eff_window), eff_window
    clear_at, summarize_at = compute_compaction_thresholds(eff_window)
    return replace(cfg, clear_at=min(cfg.clear_at, clear_at), summarize_at=min(cfg.summarize_at, summarize_at)), eff_window


def compute_summary_budget_limit(
    cfg: CompactionConfig,
    system: str,
    instruction: str,
    *,
    overflow: bool,
    nine: bool,
    eff_win: int,
) -> int:
    """Compute the input-token cap for a summary call, scaled proportionally for small context windows."""
    sys_tokens = estimate_tokens([{"role": "system", "content": system}])
    inst_tokens = estimate_text(instruction)
    eff_user_budget = clamp_summary_budget(cfg.user_messages_budget, eff_win)
    output_reserve = clamp_summary_budget(
        int_constant("COMPACT_SUMMARY_OUTPUT_BUDGET") + (eff_user_budget if nine else 0),
        eff_win,
    )
    summary_budget = (cfg.summarize_at // 2 if overflow else cfg.summarize_at) - sys_tokens
    summary_limit = (
        min(max(256, summary_budget), max(256, cfg.summarize_at // 2))
        if overflow
        else max(min(2_000, max(256, cfg.summarize_at // 4)), summary_budget)
    )
    if eff_win <= 0:
        return summary_limit
    hard_room = max(1, eff_win - sys_tokens - inst_tokens)
    reserved_room = eff_win - sys_tokens - inst_tokens - output_reserve
    return min(summary_limit, reserved_room if reserved_room >= 256 else hard_room)


def read_deny_filter(agent: Agent) -> Callable[[Path], bool] | None:
    """Return the agent's read-deny path predicate when permissions support it."""
    perms = getattr(agent.services, "permissions", None)
    factory = getattr(perms, "read_deny_filter", None)
    if not callable(factory):
        return None
    raw = factory(agent.check_scope())
    if not callable(raw):
        return None
    return lambda path: bool(raw(path))


def known_secrets(agent: Agent) -> tuple[str, ...]:
    """Collect deduplicated credential strings from child env and active model API keys."""
    secrets: list[str] = []
    child_env = getattr(agent.services, "child_env", None)
    if child_env is not None:
        for cred in getattr(child_env, "credentials", ()) or ():
            if isinstance(cred, str) and len(cred) >= MIN_LITERAL_SECRET_CHARS:
                secrets.append(cred)
    for holder in (getattr(agent, "lead_model", None), getattr(agent.scope, "model", None)):
        key = getattr(holder, "api_key", None)
        if isinstance(key, str) and not is_placeholder_api_key(key) and len(key.strip()) >= MIN_LITERAL_SECRET_CHARS:
            secrets.append(key.strip())
    return tuple(dict.fromkeys(secrets))


def worker_prompt_budget(
    cfg: CompactionConfig,
    system: str,
    instruction: str,
    *,
    worker_window: int,
    nine: bool,
) -> tuple[int, int, int]:
    """Return `(eff_user_budget, overhead, available)` tokens for a summary worker window."""
    eff_user_budget = clamp_summary_budget(cfg.user_messages_budget, worker_window)
    output_reserve = clamp_summary_budget(
        int_constant("COMPACT_SUMMARY_OUTPUT_BUDGET") + (eff_user_budget if nine else 0),
        worker_window,
    )
    overhead = estimate_tokens([{"role": "system", "content": system}]) + estimate_text(instruction)
    return eff_user_budget, overhead, worker_window - overhead - output_reserve


_MsgList = TypeVar("_MsgList")


def shrink_messages_for_worker(
    messages: _MsgList,
    *,
    worker_window: int,
    overhead: int,
    available: int,
    shrink_fn: Callable[[_MsgList, int], _MsgList],
    fallback_fn: Callable[[_MsgList], _MsgList],
) -> _MsgList:
    """Shrink summary input messages to fit a pinned small worker when lead fallback is unavailable."""
    if available > 0:
        return shrink_fn(messages, available)
    hard_available = worker_window - overhead
    if hard_available > 0:
        return shrink_fn(messages, hard_available)
    return fallback_fn(messages)


def resolve_summary_timeout_s(
    model: object,
    *,
    configured: float,
    default_timeout: float,
    input_tokens: int | None = None,
) -> float:
    """Resolve effective summary/sidecar per-attempt timeout from config, input size, and model timeout."""
    budget = (
        dynamic_sidecar_timeout_s(input_tokens)
        if input_tokens is not None and configured == default_timeout
        else configured
    )
    node_timeout = getattr(model, "timeout_s", None)
    if isinstance(node_timeout, (int, float)) and not isinstance(node_timeout, bool) and node_timeout > 0:
        return max(budget, float(node_timeout))
    return budget


def has_bg_slot(endpoint: object, *, has_own_reservation: bool) -> bool:
    """Return True when `endpoint` can run background Sidecar work alongside lead turns."""
    free_fn = getattr(endpoint, "free_slots_for_bg", None)
    if not callable(free_fn):
        return True
    if int(free_fn(shared_with_lead=True)) > 0:
        return True
    if has_own_reservation:
        sem = getattr(endpoint, "semaphore", None)
        sub_sem = getattr(endpoint, "subagent_semaphore", None)
        if sem is not None and sub_sem is not None:
            limit = int(sem.limit)
            occupied = max(int(sem.active), int(sub_sem.active))
            reserved = int(getattr(endpoint, "reserved", 0))
            local_free = limit - occupied - max(0, reserved - 1) - 1
            if local_free <= 0:
                return False
            cache = getattr(endpoint, "slots_cache", None)
            server_free = getattr(cache, "server_free", None)
            fetched_at = getattr(cache, "fetched_at", None)
            if (
                server_free is not None
                and fetched_at is not None
                and (time.monotonic() - float(fetched_at)) < 2.0
            ):
                reserved_since = int(getattr(cache, "reserved_since_snapshot", 0))
                return (int(server_free) - 1 - max(0, reserved_since - 1)) > 0
            return True
    return False


SINGLE_SLOT_NO_LLM_COMPACT_DETAIL = (
    "單槽模式（total_slots=1）直接維持主對話，禁止啟動 LLM 壓縮／摘要（需多 Slot 或獨立摘要節點）"
)


def clear_reclamation_floor(cfg: CompactionConfig, window: int) -> int:
    """Return the minimum reclaimed token floor required before Stage-1 tool output clearing triggers."""
    if cfg.clear_at_least > 0:
        return cfg.clear_at_least
    base_floor = int_constant("COMPACT_CLEAR_MIN_TOKENS")
    if window > 0:
        return min(max(base_floor, window // 10), max(1, cfg.clear_at // 3))
    return min(base_floor, max(1, cfg.clear_at // 3))


def _progress_signature(messages: Sequence[Mapping[str, object]], start_idx: int) -> frozenset[str]:
    """Extract `(tool_name, args_digest)` signatures for assistant tool calls in `messages[start_idx:]`."""
    sigs: set[str] = set()
    for msg in messages[max(0, start_idx):]:
        if msg.get("role") != "assistant":
            continue
        for tc in tool_call_list(msg.get("tool_calls")):
            raw_fn = tc.get("function")
            fn: Mapping[str, object] = raw_fn if isinstance(raw_fn, Mapping) else tc
            name = str(fn.get("name") or "").strip()
            if not name:
                continue
            raw_args = fn.get("arguments", "")
            if isinstance(raw_args, str):
                args_text = raw_args
            else:
                try:
                    args_text = json.dumps(raw_args, sort_keys=True, ensure_ascii=False)
                except TypeError:
                    args_text = str(raw_args)
            digest = hashlib.sha256(args_text.encode("utf-8", "surrogatepass")).hexdigest()[:16]
            sigs.add(f"{name}:{digest}")
    return frozenset(sigs)


def update_refill_thrash(
    tokens: object,
    *,
    forced: bool,
    originals: Sequence[Mapping[str, object]],
    shortened: Sequence[Mapping[str, object]],
    system: str,
    before: int,
    max_streak: int,
    after: int | None = None,
    window: int = 0,
) -> None:
    """Track consecutive ineffective or zero-progress post-summary refills and set compaction_thrash_stop."""
    last_count = int(getattr(tokens, "last_summary_msg_count", 0))
    streak = int(getattr(tokens, "refill_thrash_streak", 0))
    raw_prev: object = getattr(tokens, "last_summary_progress", ())
    prev_sigs: frozenset[str] = (
        frozenset(str(x) for x in raw_prev)
        if isinstance(raw_prev, (frozenset, set, tuple, list))
        else frozenset()
    )
    if not forced:
        ineffective = False
        if after is not None and before > 0:
            reduction_ratio = (before - after) / before
            if reduction_ratio < 0.20 or (window > 0 and after >= int(window * 0.80)):
                ineffective = True

        zero_progress = False
        if last_count > 0:
            new_sigs = _progress_signature(originals, last_count)
            if new_sigs:
                zero_progress = new_sigs.issubset(prev_sigs)
            elif after is None:
                zero_progress = (len(originals) - last_count) <= 4
            else:
                zero_progress = len(originals) <= last_count
            current_sigs = new_sigs
        else:
            current_sigs = _progress_signature(originals, 0)

        if ineffective or zero_progress:
            streak += 1
        else:
            streak = 0
        setattr(tokens, "refill_thrash_streak", streak)
        setattr(tokens, "last_summary_msg_count", len(shortened))
        if current_sigs:
            setattr(tokens, "last_summary_progress", current_sigs)
        if streak >= max_streak:
            sys_tok = estimate_tokens([{"role": "system", "content": system}])
            tool_tok = estimate_tokens([dict(m) for m in originals if m.get("role") == "tool"])
            msg_tok = max(0, before - sys_tok - tool_tok)
            biggest = max(
                (("system_prompt", sys_tok), ("tool_results", tool_tok), ("messages", msg_tok)),
                key=lambda kv: kv[1],
            )
            if ineffective and zero_progress:
                cause = "壓縮縮減幅度不足且無新進展（insufficient reduction & progress stalled）"
            elif ineffective:
                cause = "壓縮縮減幅度不足（insufficient reduction）"
            else:
                cause = "連續無新進展（progress stalled）"
            setattr(
                tokens,
                "compaction_thrash_stop",
                f"連續 {streak} 次摘要壓縮觸發空轉保護（{cause}），"
                f"最大佔用來源為 {biggest[0]}（約 {biggest[1]} tokens）；已停止以避免空轉。",
            )
    else:
        setattr(tokens, "refill_thrash_streak", 0)
        setattr(tokens, "last_summary_msg_count", len(shortened))
        current_sigs = _progress_signature(originals, last_count if 0 < last_count < len(originals) else 0)
        if current_sigs:
            setattr(tokens, "last_summary_progress", current_sigs)


def is_single_slot_llm_compaction_blocked(agent: Agent) -> bool:
    """Return True when the active model configuration has only 1 total slot and must never run LLM compaction."""
    pool: ModelPool | None = agent.services.model_pool
    if pool is not None:
        return evaluate_slot_memory_policy(pool).disabled_llm_compaction
    lead_ep = getattr(agent.lead_model, "endpoint", None)
    sem = getattr(lead_ep, "semaphore", None)
    limit = getattr(sem, "limit", None)
    return isinstance(limit, int) and not isinstance(limit, bool) and 0 < limit <= 1


def handle_single_slot_summary_stage(
    agent: Agent,
    *,
    reason: str,
    before: int,
    shown_before: int,
    summarize_at: int,
    cooldown_fn: Callable[[int, int], int],
    set_next_compact_at: Callable[[int], None],
    fallback_truncate_fn: Callable[[], tuple[list[dict[str, object]] | None, str]],
    rebase_fn: Callable[[], int],
) -> list[ev.Event]:
    """Handle LLMSummarizer on a 1-slot endpoint with zero LLM calls (preserve lead, or local-truncate on overflow)."""
    session, usage = agent.scope.session, agent.scope.usage
    if reason == "overflow":
        out: list[ev.Event] = [ev.CompactionStarted(kind="summary", reason=reason, tokens_before=before)]
        usage.compaction()
        fallback_msgs, fallback_note = fallback_truncate_fn()
        if fallback_msgs is not None:
            session.replace(fallback_msgs)
            after = rebase_fn()
            set_next_compact_at(min(cooldown_fn(after, summarize_at), summarize_at))
            usage.set_context_tokens(after)
            out.append(
                ev.CompactionDone(
                    kind="summary",
                    tokens_before=before,
                    tokens_after=after,
                    detail=f"{SINGLE_SLOT_NO_LLM_COMPACT_DETAIL}；{fallback_note}",
                )
            )
            return out
        set_next_compact_at(min(cooldown_fn(before, summarize_at), summarize_at))
        usage.set_context_tokens(shown_before)
        out.append(
            ev.CompactionDone(
                kind="summary",
                tokens_before=before,
                tokens_after=before,
                detail=SINGLE_SLOT_NO_LLM_COMPACT_DETAIL,
            )
        )
        return out
    set_next_compact_at(min(cooldown_fn(before, summarize_at), summarize_at))
    usage.set_context_tokens(shown_before)
    if reason == "manual":
        return [
            ev.CompactionStarted(kind="summary", reason=reason, tokens_before=before),
            ev.CompactionDone(
                kind="summary",
                tokens_before=before,
                tokens_after=before,
                detail=SINGLE_SLOT_NO_LLM_COMPACT_DETAIL,
            ),
        ]
    return []


def shared_with_lead_ep(pool: ModelPool | None, reservation: SlotReservation | None) -> bool:
    """Return True when `reservation` targets the same Endpoint serving the lead model."""
    if pool is None or reservation is None:
        return False
    lead_ep = pool.lead_endpoint() if hasattr(pool, "lead_endpoint") else None
    return lead_ep is not None and reservation.endpoint is lead_ep


def can_run_concurrent_sidecar(agent: Agent, dispatched: SidecarDispatchLike) -> bool:
    """Skip concurrent background Sidecar on single-slot, shared-KV local, or saturated lead-shared endpoints."""
    pool: ModelPool | None = agent.services.model_pool
    if pool is not None:
        if not dispatched.shared_with_lead_ep:
            return True
        lead_ep = (
            dispatched.reservation.endpoint
            if dispatched.reservation is not None
            else (pool.lead_endpoint() if hasattr(pool, "lead_endpoint") else None)
        )
        lead_model: object = agent.lead_model
        if hasattr(pool, "models") and hasattr(pool, "lead_node_name"):
            lead_name = pool.lead_node_name()
            if lead_name in pool.models:
                lead_model = pool.models[lead_name]
        if not dialect_kv_isolated(lead_model, lead_ep):
            return False
        if lead_ep is None:
            return True
        return has_bg_slot(lead_ep, has_own_reservation=(dispatched.reservation is not None))
    lead_ep = getattr(agent.lead_model, "endpoint", None)
    if not dialect_kv_isolated(agent.lead_model, lead_ep):
        return False
    if lead_ep is None:
        return True
    return has_bg_slot(lead_ep, has_own_reservation=False)


def sidecar_news(agent: Agent) -> list[ev.Event]:
    """Tell the UI once about a Sidecar that finished in the background since the last call."""
    sc = agent.sidecar
    if sc is None or sc.announced is sc.state or sc.state not in (SidecarState.READY, SidecarState.FAILED):
        return []
    sc.announced = sc.state
    if sc.state is SidecarState.READY:
        return [
            ev.SidecarReady(
                snapshot=sc.snapshot,
                seconds=round((sc.finished_at or sc.started_at) - sc.started_at, 3),
            )
        ]
    return [ev.SidecarFailed(error=sc.error)]


def drain_sidecar_news(
    agent: Agent,
    breaker: SidecarCircuitBreaker,
    sys_hash: str,
    view: list[dict[str, object]] | None,
) -> tuple[list[ev.Event], list[dict[str, object]] | None]:
    """Emit pending Sidecar completion events and update the per-span circuit breaker."""
    session = agent.scope.session
    out: list[ev.Event] = []
    for e in sidecar_news(agent):
        out.append(e)
        if isinstance(e, ev.SidecarReady):
            if view is None:
                view = session.model_messages()
            breaker.record_success(prefix_span_key(view, sys_hash))
        elif isinstance(e, ev.SidecarFailed):
            if view is None:
                view = session.model_messages()
            span_key = prefix_span_key(view, sys_hash)
            if breaker.record_failure(span_key, e.error):
                cooldown = breaker.active_cooldown_remaining
                failures = max(breaker.consecutive_failures, breaker.session_consecutive_failures)
                session.log(
                    "sidecar_breaker_open",
                    agent=agent.scope.name,
                    cooldown_turns=cooldown,
                    consecutive_failures=failures,
                    error=redact(e.error),
                )
                out.append(
                    ev.Notice(
                        text=(
                            f"背景摘要連續失敗 {failures} 次，"
                            f"暫停 {cooldown} 回合並改由同步增量壓縮備援。"
                        )
                    )
                )
    return out, view


def header_then_tail(
    header: dict[str, object],
    tail: list[dict[str, object]],
) -> list[dict[str, object]]:
    """Prepend a summary header to a kept tail, merging into the first user message when roles collide."""
    if tail and tail[0].get("role") != "user":
        return [header, *tail]
    if not tail:
        return [header]
    first = dict(tail[0])
    raw_header = header.get("content")
    text = str(raw_header).rstrip() if isinstance(raw_header, str) else ""
    content = first.get("content")
    first["content"] = (
        [{"type": "text", "text": text}, *content]
        if isinstance(content, list)
        else f"{text}\n\n{content or ''}"
    )
    return [first, *tail[1:]]


async def start_sidecar(
    agent: Agent,
    cfg: CompactionConfig,
    system: str,
    before: int,
    *,
    dispatch_fn: Callable[[], Awaitable[SidecarDispatchLike | None]],
    timeout_fn: Callable[[object, int], float],
    output_path_fn: Callable[[Agent], Callable[..., str] | None],
    sampling_fn: Callable[[object], Sampling | None],
    is_local_fn: Callable[[Agent], bool],
) -> list[ev.Event]:
    """Start writing the Summary in the background. The Agent owns the task: it outlives this request (Q16)."""
    session, name = agent.scope.session, agent.scope.name
    view = session.model_messages()
    snapshot = snapshot_boundary(view)
    if snapshot <= 0:
        return []
    main, schemas = agent.main_request()
    try:
        dispatched = await dispatch_fn()
    except NoModelConfiguredError:
        return []
    if dispatched is None:
        return []
    reservation = dispatched.reservation
    started = False
    try:
        compact_model = dispatched.model
        if not can_run_concurrent_sidecar(agent, dispatched):
            return []
        shares = dispatched.shares_for_prefix
        worker_window = dispatched.worker_window
        eff_user_budget = clamp_summary_budget(cfg.user_messages_budget, worker_window)
        previous = parse_user_messages(view[:snapshot])
        if not shares and worker_window > 0:
            prior_summary, delta_messages = split_anchored_summary(main[1 : snapshot + 1])
            instruction = (
                incremental_summary_instruction(prior_summary)
                if prior_summary is not None
                else precompute_instruction(
                    local=is_local_fn(agent),
                    carries_previous=previous is not None,
                    wrap_user_messages=True,
                )
            )
            output_reserve = clamp_summary_budget(
                int_constant("COMPACT_SUMMARY_OUTPUT_BUDGET") + eff_user_budget,
                worker_window,
            )
            overhead = estimate_tokens([{"role": "system", "content": SIDECAR_COLD_SYSTEM_PROMPT}]) + estimate_text(instruction)
            available = min(
                max(256, SIDECAR_INCREMENTAL_INPUT_CAP_TOKENS - overhead),
                worker_window - overhead - output_reserve,
            )
            if adapt_summary_messages(delta_messages, available) is None:
                return []
        sys_hash = text_hash(agent.system_prompt_without_mode())
        sidecar = Sidecar(
            snapshot,
            prefix_hash(view, snapshot),
            sys_hash,
            on_change=agent.sidecar_changed,
            model=str(getattr(compact_model, "name", "") or ""),
            prefix_epoch=session.prefix_epoch,
            prefix_refs=tuple(view[:snapshot]),
        )

        def on_usage(prompt_tokens: int, completion_tokens: int, cached_tokens: int) -> None:
            agent.record_model_call(prompt_tokens, completion_tokens, cached_tokens, update_context=False)

        def timeout_for_tokens(input_tokens: int) -> float:
            return timeout_fn(compact_model, input_tokens)

        path_for = output_path_fn(agent)

        async def write() -> str:
            async def _call() -> str:
                text = await run_shards(
                    compact_model,
                    main,
                    schemas,
                    snapshot,
                    cfg,
                    on_usage,
                    shares_server=shares,
                    window=worker_window,
                    cold_budget=cfg.summarize_at - estimate_text(system),
                    explicit_cache=getattr(compact_model, "provider", "") == "anthropic",
                    local=is_local_fn(agent),
                    carries_previous=previous is not None,
                    window_matches_lead=shares,
                    sampling=sampling_fn(compact_model),
                    timeout_for_tokens=timeout_for_tokens,
                    path_for=path_for,
                )
                text, rebuilt = carry_forward(text, previous, eff_user_budget, view[:snapshot])
                if rebuilt:
                    sidecar.user_messages_rebuilt = True
                    session.log("carry_forward_rebuilt", agent=name, snapshot=snapshot)
                return text

            try:
                if reservation is not None:
                    async with reservation.hold(
                        shared_with_lead=dispatched.shared_with_lead_ep,
                        background=True,
                    ):
                        return await _call()
                return await _call()
            finally:
                if reservation is not None:
                    reservation.release()

        agent.sidecar = sidecar
        agent.sidecar_changed(sidecar)
        sidecar.start(write)
        started = True
        if reservation is not None and sidecar.task is not None:
            sidecar.task.add_done_callback(lambda _t: reservation.release())
        return [ev.SidecarStarted(snapshot=snapshot, tokens_before=before)]
    finally:
        if not started and reservation is not None:
            reservation.release()


class SidecarPassLike(Protocol):
    """Minimal view of a compaction Pass needed by the Sidecar stage."""

    before: int
    cfg: CompactionConfig
    system: str
    reason: str
    forced: bool
    escalate: bool
    extra: str
    done: bool


def _discard_if_stale(agent: Agent, view: list[dict[str, object]] | None) -> tuple[Sidecar | None, list[dict[str, object]] | None]:
    session = agent.scope.session
    sidecar = agent.sidecar
    if sidecar is not None and sidecar.state in (SidecarState.PENDING, SidecarState.READY):
        if view is None:
            view = session.model_messages()
        if sidecar.is_stale_for(view, prefix_epoch=session.prefix_epoch):
            agent.discard_sidecar("conversation changed")
            return None, view
    return sidecar, view


async def run_sidecar_stage(
    p: SidecarPassLike,
    agent: Agent,
    breaker: SidecarCircuitBreaker,
    *,
    start_fn: Callable[[Agent, CompactionConfig, str, int], Awaitable[list[ev.Event]]],
    swap_fn: Callable[[Sidecar], AsyncIterator[ev.Event]],
) -> AsyncIterator[ev.Event]:
    """Run Layer 2 (precompute Sidecar): drain news, start background work, or swap in a ready Summary."""
    cfg, before = p.cfg, p.before
    session = agent.scope.session
    sys_hash = text_hash(agent.system_prompt_without_mode())
    news, view = drain_sidecar_news(agent, breaker, sys_hash, None)
    for e in news:
        yield e
    sidecar, view = _discard_if_stale(agent, view)
    if not p.forced and not p.escalate:
        if before < cfg.precompute_at:
            p.done = True
            return
        if before < cfg.summarize_at:
            if agent.sidecar is None or agent.sidecar.state in (SidecarState.DISCARDED, SidecarState.FAILED):
                if view is None:
                    view = session.model_messages()
                span_key = prefix_span_key(view, sys_hash)
                if not breaker.allow(span_key):
                    breaker.advance_turn(span_key)
                    p.done = True
                    return
                for e in await start_fn(agent, cfg, p.system, before):
                    yield e
            p.done = True
            return
    reason = p.reason
    sidecar = agent.sidecar
    if sidecar is not None and reason == "manual" and p.extra:
        agent.discard_sidecar("/compact with extra instructions")
        sidecar = None
    if sidecar is not None and sidecar.pending:
        if not p.forced and sidecar.task is not None:
            yield ev.SidecarWaiting(tokens_before=before)
            await asyncio.wait([sidecar.task])
            news, view = drain_sidecar_news(agent, breaker, sys_hash, None)
            for e in news:
                yield e
            sidecar = sidecar if agent.sidecar is sidecar else None
        else:
            agent.discard_sidecar(f"{reason} compaction does not wait for it")
            sidecar = None
    if sidecar is not None and sidecar.state is SidecarState.READY:
        if view is None:
            view = session.model_messages()
        current_hash = (
            sidecar.prefix_hash
            if not sidecar.is_stale_for(view, prefix_epoch=session.prefix_epoch)
            else ""
        )
        if sidecar.usable_for(current_hash, sys_hash):
            async for e in swap_fn(sidecar):
                yield e
            p.done = True
            return
    agent.discard_sidecar("failed, stale or changed" if sidecar is not None else "none ready")
