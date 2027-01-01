"""Pure zero-I/O prompt-cache attribution and A/B trace diffing over loaded Execution Trace runs."""

from __future__ import annotations

import bisect
from collections import Counter
from collections.abc import Callable, Sequence

from penna.trace.models import (
    CacheAttributionReport,
    CacheBustCause,
    CacheTurnEntry,
    FieldDiff,
    ModelCallRecord,
    TraceDiffReport,
    TraceRun,
    ratio,
    safe_int,
)

_CACHE_DROP_RATIO = 0.5
_EXPECTED_CACHE_TRANSITIONS = frozenset({
    "initial",
    "none",
    "aborted_no_usage",
    "compaction",
    "workspace_rewound",
    "deferred_tool_loaded",
    "skill_loaded",
    "tool_search",
})

SeqIndex = tuple[list[int], Sequence[dict[str, object]], list[int] | None]
ToolNameLookup = Callable[[str], set[str] | None]


def _common_prefix_len(prev: tuple[str, ...], curr: tuple[str, ...]) -> int:
    limit = min(len(prev), len(curr))
    idx = 0
    while idx < limit and prev[idx] == curr[idx]:
        idx += 1
    return idx


def index_events_by_seq(events: tuple[dict[str, object], ...]) -> SeqIndex:
    """Build a binary-search index over event sequence numbers while preserving original tie order."""
    seqs: list[int] = []
    is_sorted = True
    prev = 0
    for i, row in enumerate(events):
        seq = safe_int(row.get("seq"))
        if i and seq < prev:
            is_sorted = False
        prev = seq
        seqs.append(seq)
    if is_sorted:
        return seqs, events, None
    order = sorted(range(len(events)), key=seqs.__getitem__)
    return [seqs[i] for i in order], [events[i] for i in order], order


def _matches_intervening(row: dict[str, object], agent: str) -> bool:
    row_agent = str(row.get("agent") or "")
    etype = str(row.get("type") or "")
    return row_agent in ("", agent) or etype in ("setting_changed", "workspace_rewound")


def intervening_events(
    events: tuple[dict[str, object], ...],
    agent: str,
    prev_seq: int,
    curr_seq: int,
    *,
    seq_index: SeqIndex | None = None,
) -> list[dict[str, object]]:
    """Return events strictly between `prev_seq` and `curr_seq` relevant to `agent`."""
    if curr_seq <= prev_seq + 1:
        return []
    if seq_index is None:
        return [
            row
            for row in events
            if prev_seq < safe_int(row.get("seq")) < curr_seq and _matches_intervening(row, agent)
        ]
    seqs, rows, orig_order = seq_index
    lo = bisect.bisect_right(seqs, prev_seq)
    hi = bisect.bisect_left(seqs, curr_seq)
    if orig_order is None:
        return [rows[idx] for idx in range(lo, hi) if _matches_intervening(rows[idx], agent)]
    matched_idx = [idx for idx in range(lo, hi) if _matches_intervening(rows[idx], agent)]
    matched_idx.sort(key=orig_order.__getitem__)
    return [rows[i] for i in matched_idx]


def _find_event(
    rows: list[dict[str, object]],
    predicate_types: frozenset[str],
    *,
    tool_name: str = "",
) -> dict[str, object] | None:
    for row in rows:
        etype = str(row.get("type") or "")
        if etype in predicate_types:
            if tool_name and str(row.get("name") or row.get("tool") or "") != tool_name:
                continue
            return row
    return None


def _attribute_prompt_change(intervening: list[dict[str, object]]) -> CacheBustCause:
    for etype, label in (
        ("setting_changed", "setting_changed"),
        ("memory_selected", "memory_selected"),
        ("skill_loaded", "skill_loaded"),
    ):
        found = _find_event(intervening, frozenset({etype}))
        if found is not None:
            detail = f"prompt_sha changed after {label}"
            if etype == "setting_changed":
                detail = f"prompt_sha changed after setting_changed ({found.get('key', '')})"
            elif etype == "skill_loaded":
                detail = f"prompt_sha changed after skill_loaded ({found.get('name', '')})"
            return CacheBustCause(
                kind="prompt_mutation",
                detail=detail,
                event_seq=safe_int(found.get("seq")),
                event_type=etype,
            )
    return CacheBustCause(kind="prompt_mutation", detail="system prompt hash changed between turns")


def _attribute_tools_change(
    prev_sha: str,
    curr_sha: str,
    intervening: list[dict[str, object]],
    tool_names_for_sha: ToolNameLookup | None,
) -> CacheBustCause:
    prev_names = tool_names_for_sha(prev_sha) if tool_names_for_sha is not None else None
    curr_names = tool_names_for_sha(curr_sha) if tool_names_for_sha is not None else None
    added = tuple(sorted(curr_names - prev_names)) if prev_names is not None and curr_names is not None else ()
    removed = tuple(sorted(prev_names - curr_names)) if prev_names is not None and curr_names is not None else ()
    delta_parts: list[str] = []
    if added:
        delta_parts.append(f"+{','.join(added[:5])}")
    if removed:
        delta_parts.append(f"-{','.join(removed[:5])}")
    delta_note = f" ({' '.join(delta_parts)})" if delta_parts else ""

    ts_ev = _find_event(intervening, frozenset({"tool_call", "tool_result"}), tool_name="ToolSearch")
    if ts_ev is not None:
        return CacheBustCause(
            kind="tool_search",
            detail=f"tools_sha changed after ToolSearch{delta_note}",
            event_seq=safe_int(ts_ev.get("seq")),
            event_type=str(ts_ev.get("type") or ""),
            added_tools=added,
            removed_tools=removed,
        )
    set_ev = _find_event(intervening, frozenset({"setting_changed"}))
    if set_ev is not None:
        return CacheBustCause(
            kind="setting_changed",
            detail=f"tools_sha changed after setting_changed ({set_ev.get('key', '')}){delta_note}",
            event_seq=safe_int(set_ev.get("seq")),
            event_type="setting_changed",
            added_tools=added,
            removed_tools=removed,
        )
    return CacheBustCause(
        kind="tools_changed",
        detail=f"tools schema hash changed{delta_note}",
        added_tools=added,
        removed_tools=removed,
    )


def _attribute_prefix_break(
    intervening: list[dict[str, object]],
    common_len: int,
    prev_len: int,
) -> CacheBustCause:
    span = f"message prefix diverged at index {common_len}/{prev_len}"
    comp = _find_event(intervening, frozenset({"compaction_done", "compaction_cleared"}))
    if comp is not None:
        return CacheBustCause(
            kind="compaction",
            detail=f"{span} after {comp.get('type')}",
            event_seq=safe_int(comp.get("seq")),
            event_type=str(comp.get("type") or ""),
        )
    rew = _find_event(intervening, frozenset({"workspace_rewound"}))
    if rew is not None:
        return CacheBustCause(
            kind="workspace_rewound",
            detail=f"{span} after workspace_rewound (checkpoint #{rew.get('checkpoint_id', '')})",
            event_seq=safe_int(rew.get("seq")),
            event_type="workspace_rewound",
        )
    set_ev = _find_event(intervening, frozenset({"setting_changed"}))
    if set_ev is not None:
        return CacheBustCause(
            kind="setting_changed",
            detail=f"{span} after setting_changed ({set_ev.get('key', '')})",
            event_seq=safe_int(set_ev.get("seq")),
            event_type="setting_changed",
        )
    return CacheBustCause(kind="message_divergence", detail=span)


def _matching_endpoint_calls(
    candidates: Sequence[ModelCallRecord],
    prev: ModelCallRecord,
    curr: ModelCallRecord,
    *,
    exclude_agent: str | None = None,
) -> list[ModelCallRecord]:
    curr_url = curr.base_url.rstrip("/")
    if not curr_url:
        return []
    prev_start = prev.ts - max(0.0, prev.duration_s)
    curr_end = curr.ts
    matched: list[ModelCallRecord] = []
    for candidate in candidates:
        if exclude_agent is not None and candidate.agent == exclude_agent:
            continue
        if candidate.base_url.rstrip("/") != curr_url:
            continue
        cand_end = candidate.ts
        cand_start = candidate.ts - max(0.0, candidate.duration_s)
        if (prev.seq < candidate.seq < curr.seq) or (cand_end >= prev_start and cand_start <= curr_end):
            matched.append(candidate)
    return matched


def _format_intervening_labels(intervening: Sequence[dict[str, object]]) -> tuple[str, ...]:
    return tuple(
        f"seq {safe_int(r.get('seq'))}: {r.get('type')}"
        for r in intervening
        if r.get("type") not in ("obs", "tool_output")
    )[:12]


def _detect_slot_eviction_or_drop(
    prev: ModelCallRecord,
    curr: ModelCallRecord,
    aux_calls: Sequence[ModelCallRecord],
    turn_calls: Sequence[ModelCallRecord],
) -> CacheBustCause | None:
    matched_aux = _matching_endpoint_calls(aux_calls, prev, curr)
    matched_other_turns = _matching_endpoint_calls(turn_calls, prev, curr, exclude_agent=curr.agent)
    dropped_from_cached = prev.cached_tokens > 0 and curr.cached_tokens < prev.cached_tokens * _CACHE_DROP_RATIO
    dropped_from_residual = (
        bool(matched_aux or matched_other_turns)
        and prev.prompt_tokens > 0
        and curr.prompt_tokens > 0
        and curr.cached_tokens < prev.prompt_tokens * _CACHE_DROP_RATIO
        and prev.cached_tokens <= max(128, int(prev.prompt_tokens * 0.10))
    )
    if not (dropped_from_cached or dropped_from_residual):
        return None
    if matched_aux:
        roles = ",".join(dict.fromkeys(a.role for a in matched_aux))
        first_aux = matched_aux[0]
        detail = f"interleaved/overlapping {roles} call on shared endpoint ({prev.cached_tokens} -> {curr.cached_tokens})"
        return CacheBustCause(kind="aux_slot_eviction", detail=detail, event_seq=first_aux.seq, event_type=first_aux.role)
    if matched_other_turns:
        agents = ",".join(dict.fromkeys(t.agent for t in matched_other_turns))
        first_other = matched_other_turns[0]
        detail = f"interleaved/overlapping subagent ({agents}) turn on shared endpoint ({prev.cached_tokens} -> {curr.cached_tokens})"
        return CacheBustCause(
            kind="subagent_slot_eviction",
            detail=detail,
            event_seq=first_other.seq,
            event_type=first_other.agent,
        )
    return CacheBustCause(
        kind="unexpected_cache_drop",
        detail=f"hashes unchanged but cached_tokens dropped {prev.cached_tokens} -> {curr.cached_tokens}",
    )


def _analyze_turn_causes(
    prev: ModelCallRecord,
    curr: ModelCallRecord,
    intervening: list[dict[str, object]],
    common_len: int,
    *,
    tool_names_for_sha: ToolNameLookup | None = None,
    aux_calls: Sequence[ModelCallRecord] = (),
    turn_calls: Sequence[ModelCallRecord] = (),
) -> tuple[bool, bool, bool, list[CacheBustCause]]:
    prompt_changed = bool(prev.prompt_sha and curr.prompt_sha and prev.prompt_sha != curr.prompt_sha)
    tools_changed = bool(prev.tools_sha and curr.tools_sha and prev.tools_sha != curr.tools_sha)
    prefix_broken = common_len < len(prev.message_shas)
    causes: list[CacheBustCause] = []
    if prompt_changed:
        causes.append(_attribute_prompt_change(intervening))
    if tools_changed:
        causes.append(_attribute_tools_change(prev.tools_sha, curr.tools_sha, intervening, tool_names_for_sha))
    if prefix_broken:
        causes.append(_attribute_prefix_break(intervening, common_len, len(prev.message_shas)))
    if prev.model and curr.model and (prev.model != curr.model or prev.base_url != curr.base_url):
        causes.append(CacheBustCause(kind="model_changed", detail=f"model switched {prev.model} -> {curr.model}"))
    if not causes:
        eviction_cause = _detect_slot_eviction_or_drop(prev, curr, aux_calls, turn_calls)
        if eviction_cause is not None:
            causes.append(eviction_cause)
    return prompt_changed, tools_changed, prefix_broken, causes


def _evaluate_cache_turn(
    call: ModelCallRecord,
    prev: ModelCallRecord | None,
    turn_idx: int,
    events: tuple[dict[str, object], ...],
    seq_index: SeqIndex,
    cause_counter: Counter[str],
    *,
    tool_names_for_sha: ToolNameLookup | None,
    aux_calls: Sequence[ModelCallRecord],
    turn_calls: Sequence[ModelCallRecord],
) -> tuple[CacheTurnEntry, bool]:
    """Evaluate one turn call against its prior healthy turn; returns `(entry, update_prev)`."""
    if prev is None:
        return (
            CacheTurnEntry(
                seq=call.seq,
                agent=call.agent,
                turn_index=turn_idx,
                model=call.model,
                prompt_tokens=call.prompt_tokens,
                cached_tokens=call.cached_tokens,
                cache_hit_rate=ratio(call.cached_tokens, call.prompt_tokens),
                prompt_sha=call.prompt_sha,
                tools_sha=call.tools_sha,
                message_count=len(call.message_shas),
                common_prefix_len=0,
                prev_message_count=0,
                prompt_changed=False,
                tools_changed=False,
                prefix_broken=False,
                causes=(CacheBustCause(kind="initial", detail="first turn for agent"),),
                intervening_events=(),
                prev_total_tokens=0,
                retained_prefix_tokens=0,
                prefix_retention_rate=0.0,
            ),
            True,
        )

    common_len = _common_prefix_len(prev.message_shas, call.message_shas)
    prev_msg_count = len(prev.message_shas)
    intervening = intervening_events(events, call.agent, prev.seq, call.seq, seq_index=seq_index)
    intervening_labels = _format_intervening_labels(intervening)

    if call.prompt_tokens == 0 and call.cached_tokens == 0:
        cause_counter["aborted_no_usage"] += 1
        return (
            CacheTurnEntry(
                seq=call.seq,
                agent=call.agent,
                turn_index=turn_idx,
                model=call.model,
                prompt_tokens=call.prompt_tokens,
                cached_tokens=call.cached_tokens,
                cache_hit_rate=ratio(call.cached_tokens, call.prompt_tokens),
                prompt_sha=call.prompt_sha,
                tools_sha=call.tools_sha,
                message_count=len(call.message_shas),
                common_prefix_len=common_len,
                prev_message_count=prev_msg_count,
                prompt_changed=False,
                tools_changed=False,
                prefix_broken=False,
                causes=(CacheBustCause(kind="aborted_no_usage", detail="stream aborted before backend emitted usage"),),
                intervening_events=intervening_labels,
                prev_total_tokens=0,
                retained_prefix_tokens=0,
                prefix_retention_rate=0.0,
            ),
            False,
        )

    prompt_changed, tools_changed, prefix_broken, causes_list = _analyze_turn_causes(
        prev,
        call,
        intervening,
        common_len,
        tool_names_for_sha=tool_names_for_sha,
        aux_calls=aux_calls,
        turn_calls=turn_calls,
    )
    for cause in causes_list:
        cause_counter[cause.kind] += 1
    final_causes = tuple(causes_list) if causes_list else (CacheBustCause(kind="none", detail="prefix preserved"),)
    prev_total = max(0, prev.prompt_tokens + prev.completion_tokens)
    retained = min(max(0, call.cached_tokens), prev_total) if prev_total > 0 else 0
    return (
        CacheTurnEntry(
            seq=call.seq,
            agent=call.agent,
            turn_index=turn_idx,
            model=call.model,
            prompt_tokens=call.prompt_tokens,
            cached_tokens=call.cached_tokens,
            cache_hit_rate=ratio(call.cached_tokens, call.prompt_tokens),
            prompt_sha=call.prompt_sha,
            tools_sha=call.tools_sha,
            message_count=len(call.message_shas),
            common_prefix_len=common_len,
            prev_message_count=prev_msg_count,
            prompt_changed=prompt_changed,
            tools_changed=tools_changed,
            prefix_broken=prefix_broken,
            causes=final_causes,
            intervening_events=intervening_labels,
            prev_total_tokens=prev_total,
            retained_prefix_tokens=retained,
            prefix_retention_rate=ratio(retained, prev_total),
        ),
        True,
    )


def _summarize_cache_entries(
    run_id: str,
    root: str,
    entries: list[CacheTurnEntry],
    cause_counter: Counter[str],
) -> CacheAttributionReport:
    total_pt = sum(e.prompt_tokens for e in entries)
    total_cached = sum(e.cached_tokens for e in entries)
    steady_entries = [e for e in entries if e.turn_index > 1 and e.prompt_tokens > 0]
    steady_pt = sum(e.prompt_tokens for e in steady_entries)
    steady_cached = sum(e.cached_tokens for e in steady_entries)
    steady_prev_tot = sum(e.prev_total_tokens for e in steady_entries)
    steady_retained = sum(e.retained_prefix_tokens for e in steady_entries)
    busted = sum(1 for e in entries if e.causes and e.causes[0].kind not in ("initial", "none", "aborted_no_usage"))
    unexpected_busts = sum(
        1
        for e in entries
        if e.turn_index > 1 and any(c.kind not in _EXPECTED_CACHE_TRANSITIONS for c in e.causes)
    )
    compaction_cold_prefills = 0
    compaction_reprefilled_tokens = 0
    for entry in entries:
        if entry.turn_index > 1 and any(c.kind == "compaction" for c in entry.causes):
            reprefilled = max(0, entry.prompt_tokens - entry.cached_tokens)
            if reprefilled > 0:
                compaction_cold_prefills += 1
                compaction_reprefilled_tokens += reprefilled
    return CacheAttributionReport(
        run_id=run_id,
        root=root,
        total_prompt_tokens=total_pt,
        total_cached_tokens=total_cached,
        overall_hit_rate=ratio(total_cached, total_pt),
        total_turns=len(entries),
        busted_turns=busted,
        entries=tuple(entries),
        cause_counts=dict(sorted(cause_counter.items())),
        steady_state_hit_rate=ratio(steady_cached, steady_pt),
        unexpected_busts=unexpected_busts,
        steady_state_prompt_tokens=steady_pt,
        steady_state_cached_tokens=steady_cached,
        steady_state_prev_total_tokens=steady_prev_tot,
        steady_state_retained_tokens=steady_retained,
        steady_state_prefix_retention_rate=ratio(steady_retained, steady_prev_tot),
        compaction_cold_prefills=compaction_cold_prefills,
        compaction_reprefilled_tokens=compaction_reprefilled_tokens,
    )


def analyze_cache_run(
    run: TraceRun,
    *,
    tool_names_for_sha: ToolNameLookup | None = None,
) -> CacheAttributionReport:
    """Attribute prompt-cache prefix breaks across turns of an already-loaded TraceRun without disk I/O."""
    seq_index = index_events_by_seq(run.events)
    aux_calls = tuple(m for m in run.model_calls if m.role != "turn")
    turn_calls = tuple(m for m in run.model_calls if m.role == "turn")
    prev_by_agent: dict[str, ModelCallRecord] = {}
    turn_idx_by_agent: dict[str, int] = {}
    entries: list[CacheTurnEntry] = []
    cause_counter: Counter[str] = Counter()

    for call in run.model_calls:
        if call.role != "turn" or (not call.prompt_sha and not call.tools_sha and not call.message_shas):
            continue
        agent = call.agent
        turn_idx = turn_idx_by_agent.get(agent, 0) + 1
        turn_idx_by_agent[agent] = turn_idx
        entry, update_prev = _evaluate_cache_turn(
            call,
            prev_by_agent.get(agent),
            turn_idx,
            run.events,
            seq_index,
            cause_counter,
            tool_names_for_sha=tool_names_for_sha,
            aux_calls=aux_calls,
            turn_calls=turn_calls,
        )
        if update_prev:
            prev_by_agent[agent] = call
        entries.append(entry)

    return _summarize_cache_entries(run.run_id, run.root, entries, cause_counter)


def diff_trace_runs(a: TraceRun, b: TraceRun) -> TraceDiffReport:
    """Compare guards, engine dialect, turns, tool errors, cache hit rates, and stop reasons across two runs."""
    guard_keys = sorted(set(a.guards) | set(b.guards))
    guard_diffs = tuple(
        FieldDiff(field=k, run_a=a.guards.get(k), run_b=b.guards.get(k))
        for k in guard_keys
        if a.guards.get(k) != b.guards.get(k)
    )

    eng_a, eng_b = a.engine, b.engine
    engine_diff: dict[str, object] = {"changed": eng_a != eng_b, "run_a": dict(eng_a), "run_b": dict(eng_b)}

    models_a = sorted({m.model for m in a.model_calls if m.model})
    models_b = sorted({m.model for m in b.model_calls if m.model})
    model_diffs: dict[str, object] = {"changed": models_a != models_b, "run_a": models_a, "run_b": models_b}

    def num_diff(name: str, va: int | float, vb: int | float, precision: int = 4) -> FieldDiff:
        delta = round(vb - va, precision) if isinstance(va, float) or isinstance(vb, float) else (vb - va)
        return FieldDiff(field=name, run_a=va, run_b=vb, delta=delta)

    a_total_turns = sum(s.turns for s in a.agent_summaries)
    b_total_turns = sum(s.turns for s in b.agent_summaries)
    metric_diffs = (
        num_diff("lead_turns", a.lead_turns, b.lead_turns),
        num_diff("total_turns", a_total_turns, b_total_turns),
        num_diff("tool_calls", len(a.tool_results), len(b.tool_results)),
        num_diff("tool_errors", len(a.failing_tools), len(b.failing_tools)),
        num_diff(
            "tool_error_rate",
            ratio(len(a.failing_tools), len(a.tool_results)),
            ratio(len(b.failing_tools), len(b.tool_results)),
        ),
        num_diff("prompt_tokens", a.total_prompt_tokens, b.total_prompt_tokens),
        num_diff("completion_tokens", a.total_completion_tokens, b.total_completion_tokens),
        num_diff("cached_tokens", a.total_cached_tokens, b.total_cached_tokens),
        num_diff("cache_hit_rate", a.cache_hit_rate, b.cache_hit_rate),
        num_diff("duration_s", a.total_duration_s, b.total_duration_s, precision=3),
        num_diff("loop_guard_events", len(a.loop_guard_events), len(b.loop_guard_events)),
        num_diff("compaction_events", len(a.compaction_events), len(b.compaction_events)),
        num_diff("resource_anomalies", len(a.resource_anomalies), len(b.resource_anomalies)),
    )

    stop_diff = FieldDiff(
        field="lead_stop_reason",
        run_a=a.lead_stop_reason,
        run_b=b.lead_stop_reason,
        delta="same" if a.lead_stop_reason == b.lead_stop_reason else "changed",
    )

    return TraceDiffReport(
        run_a_id=a.run_id,
        run_b_id=b.run_id,
        run_a_root=a.root,
        run_b_root=b.root,
        guard_diffs=guard_diffs,
        engine_diff=engine_diff,
        metric_diffs=metric_diffs,
        stop_reason_diff=stop_diff,
        model_diffs=model_diffs,
    )


__all__ = [
    "SeqIndex",
    "ToolNameLookup",
    "analyze_cache_run",
    "diff_trace_runs",
    "index_events_by_seq",
    "intervening_events",
]
