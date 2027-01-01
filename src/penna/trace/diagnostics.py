"""Offline diagnostics loader and public facade for Execution Trace v2."""

from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path

from penna.trace._redaction import (
    env_known_secrets,
    redact_text,
    redact_value,
    safe_trace_path,
)
from penna.trace._redaction import valid_sha as require_valid_sha
from penna.trace.cache_attribution import (
    analyze_cache_run,
    diff_trace_runs,
    index_events_by_seq,
    intervening_events,
)
from penna.trace.html_report import render_html_document
from penna.trace.models import (
    AgentSummary,
    CacheAttributionReport,
    CacheBustCause,
    CacheTurnEntry,
    FieldDiff,
    ModelCallRecord,
    ResourceAnomaly,
    TimelineEvent,
    ToolResultRecord,
    TraceDiffReport,
    TraceRun,
    is_loop_guard_text,
    preview_text,
    ratio,
    safe_float,
    safe_int,
)

_COMPACTION_TYPES = frozenset({
    "compaction_started",
    "compaction_done",
    "compaction_cleared",
    "clear_skipped_cost_aware",
    "sidecar_started",
    "sidecar_ready",
    "sidecar_failed",
    "sidecar_waiting",
})


def valid_sha(raw: object) -> str | None:
    try:
        return require_valid_sha(raw)
    except ValueError:
        return None


def load_trace_json(root: Path, rel: str, *, _root_resolved: bool = False) -> object:
    return json.loads(
        safe_trace_path(root, rel, _root_resolved=_root_resolved).read_text(encoding="utf-8", errors="surrogatepass")
    )


def read_manifest_and_events(root: Path) -> tuple[dict[str, object], list[dict[str, object]], int]:
    """Read manifest.json and events.jsonl, tolerating missing manifests and truncated trailing lines."""
    root_resolved = root.resolve()
    events_path = safe_trace_path(root_resolved, "events.jsonl", _root_resolved=True)
    if not events_path.is_file():
        raise FileNotFoundError(f"events.jsonl not found in {root}")
    manifest: dict[str, object] = {}
    manifest_path = root_resolved / "manifest.json"
    if manifest_path.is_file():
        try:
            loaded = load_trace_json(root_resolved, "manifest.json", _root_resolved=True)
            if isinstance(loaded, dict):
                manifest = loaded
        except (OSError, ValueError, RecursionError):
            manifest = {}
    rows: list[dict[str, object]] = []
    skipped = 0
    raw = events_path.read_bytes()
    for line in raw.split(b"\n"):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except (ValueError, RecursionError):
            skipped += 1
            continue
        if isinstance(row, dict):
            rows.append(row)
        else:
            skipped += 1
    return manifest, rows, skipped


def resolve_run_dir(path: Path | str) -> Path:
    p = Path(path)
    if (p / "events.jsonl").is_file():
        return p.resolve()
    raise FileNotFoundError(f"trace run directory missing events.jsonl: {path}")


def _model_call_from_row(row: dict[str, object], *, redact: bool, secrets: tuple[str, ...]) -> ModelCallRecord:
    raw_usage = row.get("usage")
    usage: dict[str, object] = raw_usage if isinstance(raw_usage, dict) else {}
    raw_shas_val = row.get("message_shas")
    raw_shas: list[object] = raw_shas_val if isinstance(raw_shas_val, list) else []
    msg_shas = tuple(str(s) for s in raw_shas if isinstance(s, str))
    return ModelCallRecord(
        seq=safe_int(row.get("seq")),
        ts=safe_float(row.get("ts")),
        agent=str(row.get("agent") or "lead"),
        role=str(row.get("role") or "turn"),
        model=str(row.get("model") or ""),
        base_url=redact_text(str(row.get("base_url") or ""), redact=redact, known_secrets=secrets),
        engine=str(row.get("engine") or ""),
        node=str(row.get("node") or ""),
        prompt_sha=str(row.get("prompt_sha") or ""),
        tools_sha=str(row.get("tools_sha") or ""),
        message_shas=msg_shas,
        response_sha=str(row.get("response_sha") or ""),
        prompt_tokens=safe_int(usage.get("prompt_tokens")),
        completion_tokens=safe_int(usage.get("completion_tokens")),
        cached_tokens=safe_int(usage.get("cached_tokens")),
        finish=str(row.get("finish") or ""),
        tool_calls=safe_int(row.get("tool_calls")),
        duration_s=round(safe_float(row.get("duration_s")), 3),
        error=redact_text(str(row.get("error") or ""), redact=redact, known_secrets=secrets),
        restarts=safe_int(row.get("restarts")),
        parent_agent=str(row.get("parent_agent") or ""),
        parent_tool_call_id=str(row.get("parent_tool_call_id") or ""),
    )


def _tool_result_from_row(row: dict[str, object], *, redact: bool, secrets: tuple[str, ...]) -> ToolResultRecord:
    raw_content = str(row.get("content") or "")
    exit_code_raw = row.get("exit_code")
    exit_code = safe_int(exit_code_raw) if exit_code_raw is not None and not isinstance(exit_code_raw, bool) else None
    return ToolResultRecord(
        seq=safe_int(row.get("seq")),
        ts=safe_float(row.get("ts")),
        agent=str(row.get("agent") or "lead"),
        tool_call_id=str(row.get("tool_call_id") or ""),
        name=str(row.get("name") or ""),
        is_error=bool(row.get("is_error", False)),
        exit_code=exit_code,
        duration_s=round(safe_float(row.get("duration_s")), 3),
        output_path=redact_text(str(row.get("output_path") or ""), redact=redact, known_secrets=secrets),
        content_preview=preview_text(raw_content, redact=redact, secrets=secrets),
        is_loop_guard=is_loop_guard_text(raw_content),
    )


def _make_timeline_event(
    row: dict[str, object],
    category: str,
    summary: str,
    details: dict[str, object],
    *,
    redact: bool,
    secrets: tuple[str, ...],
) -> TimelineEvent:
    clean_details = redact_value(details, redact=redact, known_secrets=secrets)
    return TimelineEvent(
        seq=safe_int(row.get("seq")),
        ts=safe_float(row.get("ts")),
        agent=str(row.get("agent") or "lead"),
        event_type=str(row.get("type") or ""),
        category=category,
        summary=redact_text(summary, redact=redact, known_secrets=secrets),
        parent_agent=str(row.get("parent_agent") or ""),
        parent_tool_call_id=str(row.get("parent_tool_call_id") or ""),
        details=clean_details,
    )


def _strip_meta(row: dict[str, object]) -> dict[str, object]:
    return {k: v for k, v in row.items() if k not in ("seq", "ts", "type", "agent")}


def _compaction_spec(row: dict[str, object], etype: str) -> tuple[str, str, dict[str, object]]:
    if etype == "compaction_cleared":
        raw_ids = row.get("tool_call_ids")
        ids = list(raw_ids) if isinstance(raw_ids, (list, tuple)) else []
        return ("compaction", f"cleared {len(ids)} tool results", {"tool_call_ids": ids})
    kind = str(row.get("kind") or "")
    tb, ta = safe_int(row.get("tokens_before")), safe_int(row.get("tokens_after"))
    if etype == "compaction_done":
        return (
            "compaction",
            f"{kind} {tb} -> {ta} tokens",
            {"kind": kind, "tokens_before": tb, "tokens_after": ta, "detail": str(row.get("detail") or "")},
        )
    if etype == "compaction_started":
        reason = str(row.get("reason") or "")
        return (
            "compaction",
            f"{kind} started ({reason}, {tb} tokens)",
            {"kind": kind, "reason": reason, "tokens_before": tb},
        )
    return ("compaction", etype, _strip_meta(row))


def _loop_guard_spec(
    row: dict[str, object],
    etype: str,
    *,
    redact: bool,
    secrets: tuple[str, ...],
) -> tuple[str, str, dict[str, object]] | None:
    if etype == "repetition_warning":
        return ("loop_guard", f"repetition warning ({row.get('channel') or ''}): {row.get('reason') or ''}", _strip_meta(row))
    if etype == "notice" and is_loop_guard_text(row.get("text")):
        return ("loop_guard", preview_text(row.get("text"), redact=redact, secrets=secrets), {"text": str(row.get("text") or "")})
    if etype == "tool_result" and is_loop_guard_text(row.get("content")):
        name = str(row.get("name") or "tool")
        return (
            "loop_guard",
            f"{name}: {preview_text(row.get('content'), redact=redact, secrets=secrets)}",
            {"name": str(row.get("name") or ""), "tool_call_id": str(row.get("tool_call_id") or "")},
        )
    if etype.startswith("loop_guard"):
        return ("loop_guard", etype, _strip_meta(row))
    return None


def _event_spec(
    row: dict[str, object],
    *,
    redact: bool,
    secrets: tuple[str, ...],
) -> tuple[str, str, dict[str, object]] | None:
    etype = str(row.get("type") or "")
    if etype in _COMPACTION_TYPES:
        return _compaction_spec(row, etype)
    if etype == "workspace_rewound":
        cp = row.get("checkpoint_id")
        label = str(row.get("label") or "")
        turn = safe_int(row.get("turn"))
        return (
            "rewind",
            f"checkpoint #{cp} turn={turn} {label}".strip(),
            {"checkpoint_id": cp, "label": label, "tree_sha": str(row.get("tree_sha") or ""), "turn": turn},
        )
    if etype == "memory_selected":
        raw_mems = row.get("memories")
        mems: list[object] = raw_mems if isinstance(raw_mems, list) else []
        method = str(row.get("method") or "")
        cands = safe_int(row.get("candidates"))
        picked = [f"{m.get('scope', '')}/{m.get('slug', m.get('name', ''))}" for m in mems if isinstance(m, dict)]
        return (
            "memory",
            f"{method}: picked {len(picked)}/{cands} ({', '.join(picked)})",
            {"method": method, "candidates": cands, "picked": picked},
        )
    if etype == "skill_loaded":
        name, via, source = str(row.get("name") or ""), str(row.get("via") or ""), str(row.get("source") or "")
        return ("skill", f"{name} via {via} ({source})", {"name": name, "via": via, "source": source, "path": str(row.get("path") or "")})
    if etype == "setting_changed":
        key, old, new, src = str(row.get("key") or ""), row.get("old"), row.get("new"), str(row.get("source") or "")
        return ("setting", f"{key}: {old!r} -> {new!r} ({src})", {"scope": str(row.get("scope") or ""), "key": key, "old": old, "new": new, "source": src})
    if etype == "permission_decision":
        tool = str(row.get("tool") or row.get("name") or "")
        return ("permission", f"{tool} -> {row.get('verdict') or ''} ({row.get('source') or ''})", _strip_meta(row))
    return _loop_guard_spec(row, etype, redact=redact, secrets=secrets)


def _classify_special_event(
    row: dict[str, object],
    *,
    redact: bool,
    secrets: tuple[str, ...],
) -> TimelineEvent | None:
    spec = _event_spec(row, redact=redact, secrets=secrets)
    if spec is None:
        return None
    category, summary, details = spec
    return _make_timeline_event(row, category, summary, details, redact=redact, secrets=secrets)


def _resource_anomaly_from_row(row: dict[str, object]) -> ResourceAnomaly | None:
    if row.get("type") != "obs" or row.get("category") != "resource":
        return None
    raw_anomalies = row.get("anomalies")
    anomalies = tuple(str(a) for a in raw_anomalies) if isinstance(raw_anomalies, list) else ()
    if not row.get("anomaly") and not anomalies:
        return None
    rss = row.get("rss_bytes")
    handles = row.get("handles")
    return ResourceAnomaly(
        seq=safe_int(row.get("seq")),
        ts=safe_float(row.get("ts")),
        anomalies=anomalies,
        rss_bytes=safe_int(rss) if rss is not None else None,
        rss_delta_bytes=safe_int(row.get("rss_delta_bytes")),
        handles=safe_int(handles) if handles is not None else None,
        active_children=safe_int(row.get("active_children")),
        active_tasks=safe_int(row.get("active_tasks")),
    )


def _record_agent_link(
    links: dict[str, tuple[str, str]],
    agent: str,
    parent_agent: str,
    parent_tcid: str,
) -> None:
    if not agent:
        return
    prev_p, prev_tc = links.get(agent, ("", ""))
    links[agent] = (prev_p or parent_agent, prev_tc or parent_tcid)


def _build_agent_summaries(
    agent_order: list[str],
    links: dict[str, tuple[str, str]],
    model_calls: list[ModelCallRecord],
    tool_results: list[ToolResultRecord],
    dones: dict[str, dict[str, object]],
) -> tuple[AgentSummary, ...]:
    summaries: list[AgentSummary] = []
    for agent in agent_order:
        calls = [m for m in model_calls if m.agent == agent]
        turn_calls = [m for m in calls if m.role == "turn"]
        tools = [t for t in tool_results if t.agent == agent]
        pt = sum(m.prompt_tokens for m in calls)
        ct = sum(m.completion_tokens for m in calls)
        cached = sum(m.cached_tokens for m in calls)
        done = dones.get(agent, {})
        stop_reason = str(done.get("stop_reason") or (turn_calls[-1].finish if turn_calls else ""))
        turns = safe_int(done.get("turns")) or len(turn_calls)
        dur = round(safe_float(done.get("duration_s")) or sum(m.duration_s for m in calls), 3)
        parent_agent, parent_tcid = links.get(agent, ("", ""))
        models = tuple(dict.fromkeys(m.model for m in calls if m.model))
        engines = tuple(dict.fromkeys(m.engine for m in calls if m.engine))
        summaries.append(AgentSummary(
            agent=agent,
            parent_agent=parent_agent,
            parent_tool_call_id=parent_tcid,
            turns=turns,
            model_calls=len(calls),
            tool_calls=len(tools),
            tool_errors=sum(1 for t in tools if t.is_error),
            prompt_tokens=pt,
            completion_tokens=ct,
            cached_tokens=cached,
            cache_hit_rate=ratio(cached, pt),
            duration_s=dur,
            stop_reason=stop_reason,
            models=models,
            engines=engines,
        ))
    return tuple(summaries)


@dataclass(slots=True)
class _TraceAccumulator:
    agent_order: list[str] = field(default_factory=list)
    links: dict[str, tuple[str, str]] = field(default_factory=dict)
    model_calls: list[ModelCallRecord] = field(default_factory=list)
    tool_results: list[ToolResultRecord] = field(default_factory=list)
    buckets: dict[str, list[TimelineEvent]] = field(default_factory=lambda: {
        "loop_guard": [],
        "compaction": [],
        "rewind": [],
        "memory": [],
        "skill": [],
        "setting": [],
        "permission": [],
    })
    resource_anomalies: list[ResourceAnomaly] = field(default_factory=list)
    dones: dict[str, dict[str, object]] = field(default_factory=dict)
    guards: dict[str, object] = field(default_factory=dict)
    engine: dict[str, object] = field(default_factory=dict)

    def seen_agent(self, name: str) -> None:
        if name and name not in self.agent_order:
            self.agent_order.append(name)


def _ingest_event_row(
    acc: _TraceAccumulator,
    row: dict[str, object],
    *,
    redact: bool,
    secrets: tuple[str, ...],
) -> None:
    etype = str(row.get("type") or "")
    agent = str(row.get("agent") or "")
    if agent:
        acc.seen_agent(agent)
        _record_agent_link(acc.links, agent, str(row.get("parent_agent") or ""), str(row.get("parent_tool_call_id") or ""))

    if etype == "subagent_spawned":
        child = str(row.get("name") or "")
        if child:
            acc.seen_agent(child)
            _record_agent_link(acc.links, child, agent or "lead", str(row.get("tool_call_id") or ""))
    elif etype == "request":
        raw_guards = row.get("guards")
        if isinstance(raw_guards, dict) and (not acc.guards or agent == "lead"):
            acc.guards = redact_value(dict(raw_guards), redact=redact, known_secrets=secrets)
        raw_engine = row.get("engine")
        if isinstance(raw_engine, dict) and (not acc.engine or agent == "lead"):
            acc.engine = redact_value(dict(raw_engine), redact=redact, known_secrets=secrets)
    elif etype == "model_call":
        acc.model_calls.append(_model_call_from_row(row, redact=redact, secrets=secrets))
    elif etype == "tool_result":
        acc.tool_results.append(_tool_result_from_row(row, redact=redact, secrets=secrets))
    elif etype == "done":
        acc.dones[agent or "lead"] = row

    special = _classify_special_event(row, redact=redact, secrets=secrets)
    if special is not None and special.category in acc.buckets:
        acc.buckets[special.category].append(special)
    anomaly = _resource_anomaly_from_row(row)
    if anomaly is not None:
        acc.resource_anomalies.append(anomaly)


def load_trace_run(
    run_dir: Path | str,
    *,
    redact: bool = True,
    known_secrets: Iterable[str] | None = None,
    slow_limit: int = 10,
) -> TraceRun:
    """Load and summarize an Execution Trace directory (v1 or v2 backward-compatibly)."""
    root = resolve_run_dir(run_dir)
    secrets = tuple(known_secrets) if known_secrets is not None else (env_known_secrets() if redact else ())
    manifest, rows, skipped = read_manifest_and_events(root)
    clean_manifest = redact_value(manifest, redact=redact, known_secrets=secrets)

    acc = _TraceAccumulator()
    for row in rows:
        _ingest_event_row(acc, row, redact=redact, secrets=secrets)

    if not acc.agent_order:
        acc.agent_order.append("lead")
    summaries = _build_agent_summaries(acc.agent_order, acc.links, acc.model_calls, acc.tool_results, acc.dones)
    slow_tools = tuple(sorted(acc.tool_results, key=lambda t: t.duration_s, reverse=True)[: max(1, slow_limit)])
    failing_tools = tuple(t for t in acc.tool_results if t.is_error)

    total_pt = sum(m.prompt_tokens for m in acc.model_calls)
    total_ct = sum(m.completion_tokens for m in acc.model_calls)
    total_cached = sum(m.cached_tokens for m in acc.model_calls)
    lead_summary = next((s for s in summaries if s.agent == "lead"), summaries[0] if summaries else None)
    total_duration = round(lead_summary.duration_s if lead_summary else sum(m.duration_s for m in acc.model_calls), 3)
    engine = dict(acc.engine)
    if not engine and acc.model_calls:
        first_eng = next((m.engine for m in acc.model_calls if m.engine), "")
        if first_eng:
            engine = {"name": first_eng}

    clean_events = tuple(redact_value(row, redact=redact, known_secrets=secrets) for row in rows)
    return TraceRun(
        root=str(root),
        run_id=str(clean_manifest.get("run_id") or root.name),
        schema=safe_int(clean_manifest.get("schema")),
        manifest=clean_manifest,
        events=clean_events,
        agents=tuple(acc.agent_order),
        agent_summaries=summaries,
        model_calls=tuple(acc.model_calls),
        tool_results=tuple(acc.tool_results),
        slow_tools=slow_tools,
        failing_tools=failing_tools,
        loop_guard_events=tuple(acc.buckets["loop_guard"]),
        compaction_events=tuple(acc.buckets["compaction"]),
        rewind_events=tuple(acc.buckets["rewind"]),
        memory_events=tuple(acc.buckets["memory"]),
        skill_events=tuple(acc.buckets["skill"]),
        setting_events=tuple(acc.buckets["setting"]),
        permission_events=tuple(acc.buckets["permission"]),
        resource_anomalies=tuple(acc.resource_anomalies),
        guards=acc.guards,
        engine=engine,
        total_prompt_tokens=total_pt,
        total_completion_tokens=total_ct,
        total_cached_tokens=total_cached,
        cache_hit_rate=ratio(total_cached, total_pt),
        lead_stop_reason=lead_summary.stop_reason if lead_summary else "",
        lead_turns=lead_summary.turns if lead_summary else 0,
        total_duration_s=total_duration,
        parse_warnings=skipped,
    )


def _tool_names_for_sha(root: Path, tools_sha: str, cache: dict[str, set[str] | None]) -> set[str] | None:
    sha = valid_sha(tools_sha)
    if not sha:
        return None
    if sha in cache:
        return cache[sha]
    try:
        loaded = load_trace_json(root, f"tools/{sha}.json", _root_resolved=True)
    except (OSError, ValueError, RecursionError):
        cache[sha] = None
        return None
    if not isinstance(loaded, list):
        cache[sha] = None
        return None
    names: set[str] = set()
    for item in loaded:
        if not isinstance(item, dict):
            continue
        raw_fn = item.get("function")
        fn: dict[str, object] = raw_fn if isinstance(raw_fn, dict) else {}
        name = fn.get("name") or item.get("name")
        if isinstance(name, str) and name:
            names.add(name)
    cache[sha] = names
    return names


def analyze_cache(
    run_dir: Path | str,
    *,
    redact: bool = True,
    known_secrets: Iterable[str] | None = None,
) -> CacheAttributionReport:
    """Diff consecutive turn model_call hashes against cached_tokens and attribute prefix breaks."""
    root = resolve_run_dir(run_dir)
    secrets = tuple(known_secrets) if known_secrets is not None else (env_known_secrets() if redact else ())
    run = load_trace_run(root, redact=redact, known_secrets=secrets)
    tool_name_cache: dict[str, set[str] | None] = {}
    return analyze_cache_run(
        run,
        tool_names_for_sha=lambda sha: _tool_names_for_sha(root, sha, tool_name_cache),
    )


def diff_traces(
    run_a_dir: Path | str,
    run_b_dir: Path | str,
    *,
    redact: bool = True,
    known_secrets: Iterable[str] | None = None,
) -> TraceDiffReport:
    """Compare guards, engine dialect, turns, tool errors, cache hit rates, and stop reasons across two runs."""
    secrets = tuple(known_secrets) if known_secrets is not None else (env_known_secrets() if redact else ())
    a = load_trace_run(run_a_dir, redact=redact, known_secrets=secrets)
    b = load_trace_run(run_b_dir, redact=redact, known_secrets=secrets)
    return diff_trace_runs(a, b)


def render_html_report(
    run: TraceRun,
    cache: CacheAttributionReport | None = None,
    *,
    redact: bool = True,
    known_secrets: Iterable[str] = (),
) -> str:
    """Render a zero-dependency, self-contained, escaped, secret-redacted static HTML report."""
    secrets = tuple(known_secrets) if known_secrets else (env_known_secrets() if redact else ())
    clean_run = load_trace_run(run.root, redact=redact, known_secrets=secrets) if redact else run
    if cache is not None:
        cache_report = cache
    else:
        root = Path(clean_run.root).resolve()
        tool_name_cache: dict[str, set[str] | None] = {}
        cache_report = analyze_cache_run(
            clean_run,
            tool_names_for_sha=lambda sha: _tool_names_for_sha(root, sha, tool_name_cache),
        )
    return render_html_document(clean_run, cache_report, redact=redact, secrets=secrets)


__all__ = [
    "AgentSummary",
    "CacheAttributionReport",
    "CacheBustCause",
    "CacheTurnEntry",
    "FieldDiff",
    "ModelCallRecord",
    "ResourceAnomaly",
    "TimelineEvent",
    "ToolResultRecord",
    "TraceDiffReport",
    "TraceRun",
    "analyze_cache",
    "analyze_cache_run",
    "diff_trace_runs",
    "diff_traces",
    "index_events_by_seq",
    "intervening_events",
    "is_loop_guard_text",
    "load_trace_json",
    "load_trace_run",
    "read_manifest_and_events",
    "render_html_document",
    "render_html_report",
    "resolve_run_dir",
    "safe_float",
    "safe_int",
    "valid_sha",
]
