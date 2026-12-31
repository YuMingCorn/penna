"""Offline diagnostics, prompt-cache attribution, A/B diffing, and static HTML projection for Execution Trace v2."""

from __future__ import annotations

import bisect
import html
import json
import math
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path

from penna.trace._redaction import (
    env_known_secrets,
    redact_text,
    redact_value,
    safe_trace_path,
)
from penna.trace._redaction import valid_sha as require_valid_sha
from penna.utils.redact import redact_secrets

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
_LOOP_GUARD_MARKERS = (
    "[loop_guard]",
    "[loop breaker:",
    "<loop-guard-strategy>",
    "<loop-steer",
    "[circuit_open]",
    "loop guard",
    "迴圈守衛",
    "迴圈",
    "重複呼叫",
    "斷路器",
    "重讀／重複搜尋飽和",
    "語意迴圈裁判",
)
_LOOP_GUARD_MARKERS_LOW = tuple(marker.lower() for marker in _LOOP_GUARD_MARKERS)
_PREVIEW_CHARS = 180
_CACHE_DROP_RATIO = 0.5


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


def safe_int(raw: object) -> int:
    if isinstance(raw, bool):
        return 0
    if isinstance(raw, int):
        return raw
    if isinstance(raw, float):
        return int(raw) if math.isfinite(raw) else 0
    if isinstance(raw, str):
        try:
            return int(raw)
        except ValueError:
            return 0
    return 0


def safe_float(raw: object) -> float:
    if isinstance(raw, bool):
        return 0.0
    if isinstance(raw, (int, float)):
        val = float(raw)
        return val if math.isfinite(val) else 0.0
    if isinstance(raw, str):
        try:
            val = float(raw)
            return val if math.isfinite(val) else 0.0
        except ValueError:
            return 0.0
    return 0.0


def _ratio(num: int, den: int) -> float:
    if den <= 0:
        return 0.0
    return round(num / den, 4)


def _preview(text: object, *, redact: bool, secrets: tuple[str, ...], limit: int = _PREVIEW_CHARS) -> str:
    cleaned = " ".join(str(text or "").split())
    if redact:
        cleaned = redact_secrets(cleaned, secrets)
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: max(1, limit - 3)] + "..."


def is_loop_guard_text(text: object) -> bool:
    if not isinstance(text, str) or not text:
        return False
    low = text.lower()
    return any(marker in low for marker in _LOOP_GUARD_MARKERS_LOW)


def resolve_run_dir(path: Path | str) -> Path:
    p = Path(path)
    if (p / "events.jsonl").is_file():
        return p.resolve()
    raise FileNotFoundError(f"trace run directory missing events.jsonl: {path}")


@dataclass(frozen=True, slots=True)
class ModelCallRecord:
    seq: int
    ts: float
    agent: str
    role: str
    model: str
    base_url: str
    engine: str
    node: str
    prompt_sha: str
    tools_sha: str
    message_shas: tuple[str, ...]
    response_sha: str
    prompt_tokens: int
    completion_tokens: int
    cached_tokens: int
    finish: str
    tool_calls: int
    duration_s: float
    error: str
    restarts: int = 0
    parent_agent: str = ""
    parent_tool_call_id: str = ""

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class ToolResultRecord:
    seq: int
    ts: float
    agent: str
    tool_call_id: str
    name: str
    is_error: bool
    exit_code: int | None
    duration_s: float
    output_path: str
    content_preview: str
    is_loop_guard: bool = False

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class TimelineEvent:
    seq: int
    ts: float
    agent: str
    event_type: str
    category: str
    summary: str
    parent_agent: str = ""
    parent_tool_call_id: str = ""
    details: dict[str, object] = field(default_factory=dict)

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class ResourceAnomaly:
    seq: int
    ts: float
    anomalies: tuple[str, ...]
    rss_bytes: int | None
    rss_delta_bytes: int
    handles: int | None
    active_children: int
    active_tasks: int

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class AgentSummary:
    agent: str
    parent_agent: str
    parent_tool_call_id: str
    turns: int
    model_calls: int
    tool_calls: int
    tool_errors: int
    prompt_tokens: int
    completion_tokens: int
    cached_tokens: int
    cache_hit_rate: float
    duration_s: float
    stop_reason: str
    models: tuple[str, ...]
    engines: tuple[str, ...]

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class TraceRun:
    root: str
    run_id: str
    schema: int
    manifest: dict[str, object]
    events: tuple[dict[str, object], ...]
    agents: tuple[str, ...]
    agent_summaries: tuple[AgentSummary, ...]
    model_calls: tuple[ModelCallRecord, ...]
    tool_results: tuple[ToolResultRecord, ...]
    slow_tools: tuple[ToolResultRecord, ...]
    failing_tools: tuple[ToolResultRecord, ...]
    loop_guard_events: tuple[TimelineEvent, ...]
    compaction_events: tuple[TimelineEvent, ...]
    rewind_events: tuple[TimelineEvent, ...]
    memory_events: tuple[TimelineEvent, ...]
    skill_events: tuple[TimelineEvent, ...]
    setting_events: tuple[TimelineEvent, ...]
    permission_events: tuple[TimelineEvent, ...]
    resource_anomalies: tuple[ResourceAnomaly, ...]
    guards: dict[str, object]
    engine: dict[str, object]
    total_prompt_tokens: int
    total_completion_tokens: int
    total_cached_tokens: int
    cache_hit_rate: float
    lead_stop_reason: str
    lead_turns: int
    total_duration_s: float
    parse_warnings: int = 0

    def to_dict(self, *, include_events: bool = False) -> dict[str, object]:
        data: dict[str, object] = {
            "root": self.root,
            "run_id": self.run_id,
            "schema": self.schema,
            "manifest": self.manifest,
            "agents": list(self.agents),
            "agent_summaries": [s.to_dict() for s in self.agent_summaries],
            "model_calls": [m.to_dict() for m in self.model_calls],
            "tool_results": [t.to_dict() for t in self.tool_results],
            "slow_tools": [t.to_dict() for t in self.slow_tools],
            "failing_tools": [t.to_dict() for t in self.failing_tools],
            "loop_guard_events": [e.to_dict() for e in self.loop_guard_events],
            "compaction_events": [e.to_dict() for e in self.compaction_events],
            "rewind_events": [e.to_dict() for e in self.rewind_events],
            "memory_events": [e.to_dict() for e in self.memory_events],
            "skill_events": [e.to_dict() for e in self.skill_events],
            "setting_events": [e.to_dict() for e in self.setting_events],
            "permission_events": [e.to_dict() for e in self.permission_events],
            "resource_anomalies": [r.to_dict() for r in self.resource_anomalies],
            "guards": dict(self.guards),
            "engine": dict(self.engine),
            "total_prompt_tokens": self.total_prompt_tokens,
            "total_completion_tokens": self.total_completion_tokens,
            "total_cached_tokens": self.total_cached_tokens,
            "cache_hit_rate": self.cache_hit_rate,
            "lead_stop_reason": self.lead_stop_reason,
            "lead_turns": self.lead_turns,
            "total_duration_s": self.total_duration_s,
            "parse_warnings": self.parse_warnings,
        }
        if include_events:
            data["events"] = list(self.events)
        return data


@dataclass(frozen=True, slots=True)
class CacheBustCause:
    kind: str
    detail: str
    event_seq: int | None = None
    event_type: str = ""
    added_tools: tuple[str, ...] = ()
    removed_tools: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class CacheTurnEntry:
    seq: int
    agent: str
    turn_index: int
    model: str
    prompt_tokens: int
    cached_tokens: int
    cache_hit_rate: float
    prompt_sha: str
    tools_sha: str
    message_count: int
    common_prefix_len: int
    prev_message_count: int
    prompt_changed: bool
    tools_changed: bool
    prefix_broken: bool
    causes: tuple[CacheBustCause, ...]
    intervening_events: tuple[str, ...]
    prev_total_tokens: int = 0
    retained_prefix_tokens: int = 0
    prefix_retention_rate: float = 0.0

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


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


@dataclass(frozen=True, slots=True)
class CacheAttributionReport:
    run_id: str
    root: str
    total_prompt_tokens: int
    total_cached_tokens: int
    overall_hit_rate: float
    total_turns: int
    busted_turns: int
    entries: tuple[CacheTurnEntry, ...]
    cause_counts: dict[str, int]
    steady_state_hit_rate: float = 0.0
    unexpected_busts: int = 0
    steady_state_prompt_tokens: int = 0
    steady_state_cached_tokens: int = 0
    steady_state_prev_total_tokens: int = 0
    steady_state_retained_tokens: int = 0
    steady_state_prefix_retention_rate: float = 0.0
    compaction_cold_prefills: int = 0
    compaction_reprefilled_tokens: int = 0

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class FieldDiff:
    field: str
    run_a: object
    run_b: object
    delta: object = None

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class TraceDiffReport:
    run_a_id: str
    run_b_id: str
    run_a_root: str
    run_b_root: str
    guard_diffs: tuple[FieldDiff, ...]
    engine_diff: dict[str, object]
    metric_diffs: tuple[FieldDiff, ...]
    stop_reason_diff: FieldDiff
    model_diffs: dict[str, object]

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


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
        content_preview=_preview(raw_content, redact=redact, secrets=secrets),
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
        return ("rewind", f"checkpoint #{cp} turn={turn} {label}".strip(), {
            "checkpoint_id": cp, "label": label, "tree_sha": str(row.get("tree_sha") or ""), "turn": turn,
        })
    if etype == "memory_selected":
        raw_mems = row.get("memories")
        mems: list[object] = raw_mems if isinstance(raw_mems, list) else []
        method = str(row.get("method") or "")
        cands = safe_int(row.get("candidates"))
        picked = [f"{m.get('scope', '')}/{m.get('slug', m.get('name', ''))}" for m in mems if isinstance(m, dict)]
        return ("memory", f"{method}: picked {len(picked)}/{cands} ({', '.join(picked)})", {
            "method": method, "candidates": cands, "picked": picked,
        })
    if etype == "skill_loaded":
        name, via, source = str(row.get("name") or ""), str(row.get("via") or ""), str(row.get("source") or "")
        return ("skill", f"{name} via {via} ({source})", {
            "name": name, "via": via, "source": source, "path": str(row.get("path") or ""),
        })
    if etype == "setting_changed":
        key, old, new, src = str(row.get("key") or ""), row.get("old"), row.get("new"), str(row.get("source") or "")
        return ("setting", f"{key}: {old!r} -> {new!r} ({src})", {
            "scope": str(row.get("scope") or ""), "key": key, "old": old, "new": new, "source": src,
        })
    if etype == "permission_decision":
        tool = str(row.get("tool") or row.get("name") or "")
        return ("permission", f"{tool} -> {row.get('verdict') or ''} ({row.get('source') or ''})", _strip_meta(row))
    return _loop_guard_spec(row, etype, redact=redact, secrets=secrets)


def _compaction_spec(row: dict[str, object], etype: str) -> tuple[str, str, dict[str, object]]:
    if etype == "compaction_cleared":
        raw_ids = row.get("tool_call_ids")
        ids = list(raw_ids) if isinstance(raw_ids, (list, tuple)) else []
        return ("compaction", f"cleared {len(ids)} tool results", {"tool_call_ids": ids})
    kind = str(row.get("kind") or "")
    tb, ta = safe_int(row.get("tokens_before")), safe_int(row.get("tokens_after"))
    if etype == "compaction_done":
        return ("compaction", f"{kind} {tb} -> {ta} tokens", {
            "kind": kind, "tokens_before": tb, "tokens_after": ta, "detail": str(row.get("detail") or ""),
        })
    if etype == "compaction_started":
        reason = str(row.get("reason") or "")
        return ("compaction", f"{kind} started ({reason}, {tb} tokens)", {
            "kind": kind, "reason": reason, "tokens_before": tb,
        })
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
        return ("loop_guard", _preview(row.get("text"), redact=redact, secrets=secrets), {"text": str(row.get("text") or "")})
    if etype == "tool_result" and is_loop_guard_text(row.get("content")):
        name = str(row.get("name") or "tool")
        return ("loop_guard", f"{name}: {_preview(row.get('content'), redact=redact, secrets=secrets)}", {
            "name": str(row.get("name") or ""), "tool_call_id": str(row.get("tool_call_id") or ""),
        })
    if etype.startswith("loop_guard"):
        return ("loop_guard", etype, _strip_meta(row))
    return None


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
    new_p = prev_p or parent_agent
    new_tc = prev_tc or parent_tcid
    links[agent] = (new_p, new_tc)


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
            cache_hit_rate=_ratio(cached, pt),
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
        cache_hit_rate=_ratio(total_cached, total_pt),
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


def _common_prefix_len(prev: tuple[str, ...], curr: tuple[str, ...]) -> int:
    limit = min(len(prev), len(curr))
    idx = 0
    while idx < limit and prev[idx] == curr[idx]:
        idx += 1
    return idx


def _index_events_by_seq(
    events: tuple[dict[str, object], ...],
) -> tuple[list[int], Sequence[dict[str, object]], list[int] | None]:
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


def _intervening_events(
    events: tuple[dict[str, object], ...],
    agent: str,
    prev_seq: int,
    curr_seq: int,
    *,
    seq_index: tuple[list[int], Sequence[dict[str, object]], list[int] | None] | None = None,
) -> list[dict[str, object]]:
    if curr_seq <= prev_seq + 1:
        return []
    matched: list[dict[str, object]] = []
    if seq_index is None:
        for row in events:
            seq = safe_int(row.get("seq"))
            if seq <= prev_seq or seq >= curr_seq:
                continue
            row_agent = str(row.get("agent") or "")
            etype = str(row.get("type") or "")
            if row_agent in ("", agent) or etype in ("setting_changed", "workspace_rewound"):
                matched.append(row)
        return matched
    seqs, rows, orig_order = seq_index
    lo = bisect.bisect_right(seqs, prev_seq)
    hi = bisect.bisect_left(seqs, curr_seq)
    if orig_order is None:
        for idx in range(lo, hi):
            row = rows[idx]
            row_agent = str(row.get("agent") or "")
            etype = str(row.get("type") or "")
            if row_agent in ("", agent) or etype in ("setting_changed", "workspace_rewound"):
                matched.append(row)
        return matched
    matched_idx: list[int] = []
    for idx in range(lo, hi):
        row = rows[idx]
        row_agent = str(row.get("agent") or "")
        etype = str(row.get("type") or "")
        if row_agent in ("", agent) or etype in ("setting_changed", "workspace_rewound"):
            matched_idx.append(idx)
    matched_idx.sort(key=orig_order.__getitem__)
    return [rows[i] for i in matched_idx]


def _find_event(rows: list[dict[str, object]], predicate_types: frozenset[str], *, tool_name: str = "") -> dict[str, object] | None:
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
    root: Path,
    prev_sha: str,
    curr_sha: str,
    intervening: list[dict[str, object]],
    tool_name_cache: dict[str, set[str] | None],
) -> CacheBustCause:
    prev_names = _tool_names_for_sha(root, prev_sha, tool_name_cache)
    curr_names = _tool_names_for_sha(root, curr_sha, tool_name_cache)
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


def _matching_aux_calls(
    aux_calls: Sequence[ModelCallRecord],
    prev: ModelCallRecord,
    curr: ModelCallRecord,
) -> list[ModelCallRecord]:
    return _matching_endpoint_calls(aux_calls, prev, curr)


def _matching_other_agent_turns(
    turn_calls: Sequence[ModelCallRecord],
    prev: ModelCallRecord,
    curr: ModelCallRecord,
) -> list[ModelCallRecord]:
    return _matching_endpoint_calls(turn_calls, prev, curr, exclude_agent=curr.agent)


def _format_intervening_labels(intervening: Sequence[dict[str, object]]) -> tuple[str, ...]:
    return tuple(
        f"seq {safe_int(r.get('seq'))}: {r.get('type')}"
        for r in intervening
        if r.get("type") not in ("obs", "tool_output")
    )[:12]


def _analyze_turn_causes(
    root: Path,
    prev: ModelCallRecord,
    curr: ModelCallRecord,
    intervening: list[dict[str, object]],
    common_len: int,
    tool_name_cache: dict[str, set[str] | None],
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
        causes.append(_attribute_tools_change(root, prev.tools_sha, curr.tools_sha, intervening, tool_name_cache))
    if prefix_broken:
        causes.append(_attribute_prefix_break(intervening, common_len, len(prev.message_shas)))
    if prev.model and curr.model and (prev.model != curr.model or prev.base_url != curr.base_url):
        causes.append(CacheBustCause(kind="model_changed", detail=f"model switched {prev.model} -> {curr.model}"))
    if not causes:
        matched_aux = _matching_aux_calls(aux_calls, prev, curr)
        matched_other_turns = _matching_other_agent_turns(turn_calls, prev, curr)
        dropped_from_cached = prev.cached_tokens > 0 and curr.cached_tokens < prev.cached_tokens * _CACHE_DROP_RATIO
        dropped_from_residual = (
            bool(matched_aux or matched_other_turns)
            and prev.prompt_tokens > 0
            and curr.prompt_tokens > 0
            and curr.cached_tokens < prev.prompt_tokens * _CACHE_DROP_RATIO
            and prev.cached_tokens <= max(128, int(prev.prompt_tokens * 0.10))
        )
        if dropped_from_cached or dropped_from_residual:
            if matched_aux:
                roles = ",".join(dict.fromkeys(a.role for a in matched_aux))
                first_aux = matched_aux[0]
                detail = f"interleaved/overlapping {roles} call on shared endpoint ({prev.cached_tokens} -> {curr.cached_tokens})"
                causes.append(CacheBustCause(kind="aux_slot_eviction", detail=detail, event_seq=first_aux.seq, event_type=first_aux.role))
            elif matched_other_turns:
                agents = ",".join(dict.fromkeys(t.agent for t in matched_other_turns))
                first_other = matched_other_turns[0]
                detail = f"interleaved/overlapping subagent ({agents}) turn on shared endpoint ({prev.cached_tokens} -> {curr.cached_tokens})"
                causes.append(CacheBustCause(kind="subagent_slot_eviction", detail=detail, event_seq=first_other.seq, event_type=first_other.agent))
            else:
                causes.append(CacheBustCause(
                    kind="unexpected_cache_drop",
                    detail=f"hashes unchanged but cached_tokens dropped {prev.cached_tokens} -> {curr.cached_tokens}",
                ))
    return prompt_changed, tools_changed, prefix_broken, causes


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
    seq_index = _index_events_by_seq(run.events)
    aux_calls = tuple(m for m in run.model_calls if m.role != "turn")
    turn_calls = tuple(m for m in run.model_calls if m.role == "turn")
    tool_name_cache: dict[str, set[str] | None] = {}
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
        prev = prev_by_agent.get(agent)

        if prev is None:
            prev_by_agent[agent] = call
            common_len = 0
            prev_msg_count = 0
            prompt_changed = tools_changed = prefix_broken = False
            final_causes: tuple[CacheBustCause, ...] = (CacheBustCause(kind="initial", detail="first turn for agent"),)
            intervening_labels: tuple[str, ...] = ()
            prev_total = 0
            retained = 0
        elif call.prompt_tokens == 0 and call.cached_tokens == 0:
            # Keep prev_by_agent[agent] on the last usage-emitting turn so the next healthy turn compares against it.
            common_len = _common_prefix_len(prev.message_shas, call.message_shas)
            prev_msg_count = len(prev.message_shas)
            intervening = _intervening_events(run.events, agent, prev.seq, call.seq, seq_index=seq_index)
            prompt_changed = tools_changed = prefix_broken = False
            cause_counter["aborted_no_usage"] += 1
            final_causes = (CacheBustCause(kind="aborted_no_usage", detail="stream aborted before backend emitted usage"),)
            intervening_labels = _format_intervening_labels(intervening)
            prev_total = 0
            retained = 0
        else:
            prev_by_agent[agent] = call
            common_len = _common_prefix_len(prev.message_shas, call.message_shas)
            prev_msg_count = len(prev.message_shas)
            intervening = _intervening_events(run.events, agent, prev.seq, call.seq, seq_index=seq_index)
            prompt_changed, tools_changed, prefix_broken, causes_list = _analyze_turn_causes(
                root, prev, call, intervening, common_len, tool_name_cache,
                aux_calls=aux_calls, turn_calls=turn_calls,
            )
            for c in causes_list:
                cause_counter[c.kind] += 1
            final_causes = tuple(causes_list) if causes_list else (CacheBustCause(kind="none", detail="prefix preserved"),)
            intervening_labels = _format_intervening_labels(intervening)
            prev_total = max(0, prev.prompt_tokens + prev.completion_tokens)
            retained = min(max(0, call.cached_tokens), prev_total) if prev_total > 0 else 0

        entries.append(CacheTurnEntry(
            seq=call.seq, agent=agent, turn_index=turn_idx, model=call.model,
            prompt_tokens=call.prompt_tokens, cached_tokens=call.cached_tokens,
            cache_hit_rate=_ratio(call.cached_tokens, call.prompt_tokens),
            prompt_sha=call.prompt_sha, tools_sha=call.tools_sha,
            message_count=len(call.message_shas), common_prefix_len=common_len,
            prev_message_count=prev_msg_count, prompt_changed=prompt_changed,
            tools_changed=tools_changed, prefix_broken=prefix_broken,
            causes=final_causes, intervening_events=intervening_labels,
            prev_total_tokens=prev_total, retained_prefix_tokens=retained,
            prefix_retention_rate=_ratio(retained, prev_total),
        ))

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
    for e in entries:
        if e.turn_index > 1 and any(c.kind == "compaction" for c in e.causes):
            reprefilled = max(0, e.prompt_tokens - e.cached_tokens)
            if reprefilled > 0:
                compaction_cold_prefills += 1
                compaction_reprefilled_tokens += reprefilled
    return CacheAttributionReport(
        run_id=run.run_id,
        root=run.root,
        total_prompt_tokens=total_pt,
        total_cached_tokens=total_cached,
        overall_hit_rate=_ratio(total_cached, total_pt),
        total_turns=len(entries),
        busted_turns=busted,
        entries=tuple(entries),
        cause_counts=dict(sorted(cause_counter.items())),
        steady_state_hit_rate=_ratio(steady_cached, steady_pt),
        unexpected_busts=unexpected_busts,
        steady_state_prompt_tokens=steady_pt,
        steady_state_cached_tokens=steady_cached,
        steady_state_prev_total_tokens=steady_prev_tot,
        steady_state_retained_tokens=steady_retained,
        steady_state_prefix_retention_rate=_ratio(steady_retained, steady_prev_tot),
        compaction_cold_prefills=compaction_cold_prefills,
        compaction_reprefilled_tokens=compaction_reprefilled_tokens,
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
        num_diff("tool_error_rate", _ratio(len(a.failing_tools), len(a.tool_results)), _ratio(len(b.failing_tools), len(b.tool_results))),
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


def _esc(value: object) -> str:
    return html.escape(str(value if value is not None else ""), quote=True)


def _html_table(headers: list[str], rows: list[list[str]], empty_msg: str = "None") -> str:
    if not rows:
        return f'<p class="muted">{_esc(empty_msg)}</p>'
    thead = "".join(f"<th>{_esc(h)}</th>" for h in headers)
    tbody = "".join("<tr>" + "".join(f"<td>{cell}</td>" for cell in r) + "</tr>" for r in rows)
    return f"<table><thead><tr>{thead}</tr></thead><tbody>{tbody}</tbody></table>"


def _html_events_section(title: str, events: tuple[TimelineEvent, ...]) -> str:
    rows = [[_esc(e.seq), _esc(e.agent), f"<code>{_esc(e.event_type)}</code>", _esc(e.summary)] for e in events]
    return f"<section><h2>{_esc(title)} ({len(events)})</h2>{_html_table(['Seq', 'Agent', 'Type', 'Summary'], rows)}</section>"


def _html_timeline_rows(run: TraceRun, *, redact: bool, secrets: tuple[str, ...]) -> str:
    parts: list[str] = []
    for row in run.events:
        etype = str(row.get("type") or "")
        if etype in ("obs", "tool_output", "request_file"):
            continue
        seq = safe_int(row.get("seq"))
        agent = str(row.get("agent") or "lead")
        detail = _preview(
            row.get("name") or row.get("stop_reason") or row.get("text") or row.get("key") or row.get("model") or "",
            redact=redact,
            secrets=secrets,
            limit=120,
        )
        css_cls = "err" if row.get("is_error") or row.get("error") else ("guard" if is_loop_guard_text(row.get("content") or row.get("text")) else "")
        parts.append(
            f'<tr data-agent="{_esc(agent)}" class="{css_cls}">'
            f"<td>{_esc(seq)}</td><td><span class=\"badge\">{_esc(agent)}</span></td>"
            f"<td><code>{_esc(etype)}</code></td><td>{_esc(detail)}</td></tr>"
        )
    return "".join(parts)


def _html_cache_bars(cache: CacheAttributionReport) -> str:
    if not cache.entries:
        return '<p class="muted">No turn model_call records found.</p>'
    rows: list[list[str]] = []
    for e in cache.entries:
        pct = round(e.cache_hit_rate * 100, 1)
        cause_text = ", ".join(c.kind for c in e.causes)
        bar = f'<div class="bar"><span style="width:{min(100.0, max(0.0, pct))}%"></span></div> {_esc(pct)}%'
        rows.append([_esc(e.seq), _esc(e.agent), _esc(e.turn_index), f"{_esc(e.cached_tokens)} / {_esc(e.prompt_tokens)}", bar, f"<code>{_esc(cause_text)}</code>"])
    steady_pct = round(cache.steady_state_hit_rate * 100, 1)
    summary = (
        f'<p class="muted">Steady-state hit rate (Turn 2+): {_esc(steady_pct)}% '
        f"&middot; Unexpected busts: {_esc(cache.unexpected_busts)}</p>"
    )
    return summary + _html_table(["Seq", "Agent", "Turn", "Cached / Prompt", "Hit Rate", "Cause"], rows)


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
    cache_report = cache if cache is not None else analyze_cache(clean_run.root, redact=redact, known_secrets=secrets)

    agent_rows = [
        [
            f'<span class="badge">{_esc(s.agent)}</span>',
            _esc(s.parent_agent or "-"),
            _esc(s.turns),
            _esc(s.tool_calls),
            _esc(s.tool_errors),
            f"{_esc(round(s.cache_hit_rate * 100, 1))}%",
            f"{_esc(s.duration_s)}s",
            f"<code>{_esc(s.stop_reason or '-')}</code>",
        ]
        for s in clean_run.agent_summaries
    ]
    slow_rows = [[_esc(t.seq), _esc(t.agent), f"<code>{_esc(t.name)}</code>", f"{_esc(t.duration_s)}s", _esc(t.exit_code), _esc(t.is_error)] for t in clean_run.slow_tools]
    fail_rows = [[_esc(t.seq), _esc(t.agent), f"<code>{_esc(t.name)}</code>", _esc(t.exit_code), _esc(t.content_preview)] for t in clean_run.failing_tools]
    anom_rows = [[_esc(a.seq), f"<code>{_esc(', '.join(a.anomalies))}</code>", _esc(a.rss_bytes), _esc(a.rss_delta_bytes), _esc(a.handles), _esc(a.active_children)] for a in clean_run.resource_anomalies]
    agent_buttons = "".join(f'<button type="button" data-agent="{_esc(a)}">{_esc(a)}</button>' for a in clean_run.agents)
    timeline_html = _html_timeline_rows(clean_run, redact=redact, secrets=secrets)
    engine_label = _esc(clean_run.engine.get("name") or "-")
    hit_pct = round(clean_run.cache_hit_rate * 100, 1)

    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Penna Trace Report — {_esc(clean_run.run_id)}</title>
<style>
  :root {{ --bg:#0f172a; --card:#1e293b; --ink:#e2e8f0; --muted:#94a3b8; --accent:#38bdf8; --err:#f87171; --warn:#fbbf24; --border:#334155; }}
  body {{ margin:0; padding:24px; font-family:ui-sans-serif,system-ui,-apple-system,sans-serif; background:var(--bg); color:var(--ink); }}
  h1 {{ margin:0 0 6px; font-size:22px; }}
  h2 {{ margin:0 0 10px; font-size:15px; color:var(--accent); }}
  .sub {{ color:var(--muted); font-size:13px; margin-bottom:20px; }}
  .cards {{ display:grid; grid-template-columns:repeat(auto-fit,minmax(160px,1fr)); gap:12px; margin-bottom:20px; }}
  .card {{ background:var(--card); border:1px solid var(--border); border-radius:8px; padding:12px; }}
  .card .k {{ font-size:11px; color:var(--muted); text-transform:uppercase; }}
  .card .v {{ font-size:20px; font-weight:600; margin-top:4px; }}
  section {{ background:var(--card); border:1px solid var(--border); border-radius:8px; padding:16px; margin-bottom:16px; overflow-x:auto; }}
  table {{ width:100%; border-collapse:collapse; font-size:13px; }}
  th, td {{ text-align:left; padding:6px 8px; border-bottom:1px solid var(--border); vertical-align:top; }}
  th {{ color:var(--muted); font-weight:600; }}
  code {{ background:#0b1220; padding:1px 5px; border-radius:4px; font-size:12px; }}
  .badge {{ display:inline-block; background:#0c4a6e; color:#bae6fd; padding:1px 7px; border-radius:999px; font-size:12px; }}
  .muted {{ color:var(--muted); font-size:13px; margin:4px 0; }}
  .bar {{ display:inline-block; width:90px; height:8px; background:#0b1220; border-radius:4px; overflow:hidden; vertical-align:middle; margin-right:6px; }}
  .bar span {{ display:block; height:100%; background:var(--accent); }}
  tr.err td {{ color:var(--err); }}
  tr.guard td {{ color:var(--warn); }}
  .filters button {{ background:#0b1220; color:var(--ink); border:1px solid var(--border); border-radius:6px; padding:4px 10px; margin:0 6px 10px 0; cursor:pointer; font-size:12px; }}
  .filters button:hover {{ border-color:var(--accent); }}
</style>
</head>
<body>
  <h1>Penna Trace Report: {_esc(clean_run.run_id)}</h1>
  <div class="sub">Schema v{_esc(clean_run.schema)} &middot; Engine: {engine_label} &middot; Stop reason: <code>{_esc(clean_run.lead_stop_reason or '-')}</code> &middot; Redacted: {_esc(redact)}</div>
  <div class="cards">
    <div class="card"><div class="k">Agents</div><div class="v">{_esc(len(clean_run.agents))}</div></div>
    <div class="card"><div class="k">Lead Turns</div><div class="v">{_esc(clean_run.lead_turns)}</div></div>
    <div class="card"><div class="k">Tool Errors</div><div class="v">{_esc(len(clean_run.failing_tools))} / {_esc(len(clean_run.tool_results))}</div></div>
    <div class="card"><div class="k">Cache Hit Rate</div><div class="v">{_esc(hit_pct)}%</div></div>
    <div class="card"><div class="k">Prompt Tokens</div><div class="v">{_esc(clean_run.total_prompt_tokens)}</div></div>
    <div class="card"><div class="k">Duration</div><div class="v">{_esc(clean_run.total_duration_s)}s</div></div>
  </div>
  <section>
    <h2>Agents</h2>
    {_html_table(['Agent', 'Parent', 'Turns', 'Tools', 'Errors', 'Cache Hit', 'Duration', 'Stop Reason'], agent_rows)}
  </section>
  <section>
    <h2>Prompt Cache Attribution</h2>
    {_html_cache_bars(cache_report)}
  </section>
  <section>
    <h2>Slow Tools</h2>
    {_html_table(['Seq', 'Agent', 'Tool', 'Duration', 'Exit', 'Error'], slow_rows)}
  </section>
  <section>
    <h2>Failing Tools</h2>
    {_html_table(['Seq', 'Agent', 'Tool', 'Exit', 'Preview'], fail_rows)}
  </section>
  {_html_events_section('Tiered Loop Guard Events', clean_run.loop_guard_events)}
  {_html_events_section('Compaction Events', clean_run.compaction_events)}
  {_html_events_section('Rewind Events', clean_run.rewind_events)}
  {_html_events_section('Memory Events', clean_run.memory_events)}
  {_html_events_section('Skill Events', clean_run.skill_events)}
  {_html_events_section('Setting Changes', clean_run.setting_events)}
  <section>
    <h2>Resource Anomalies ({len(clean_run.resource_anomalies)})</h2>
    {_html_table(['Seq', 'Anomalies', 'RSS Bytes', 'RSS Delta', 'Handles', 'Children'], anom_rows)}
  </section>
  <section>
    <h2>Timeline</h2>
    <div class="filters">
      <button type="button" data-agent="all">All</button>
      {agent_buttons}
    </div>
    <table>
      <thead><tr><th>Seq</th><th>Agent</th><th>Type</th><th>Detail</th></tr></thead>
      <tbody id="timeline-body">{timeline_html}</tbody>
    </table>
  </section>
<script>
function filterAgent(agent) {{
  var rows = document.querySelectorAll('#timeline-body tr');
  for (var i = 0; i < rows.length; i++) {{
    var show = agent === 'all' || rows[i].getAttribute('data-agent') === agent;
    rows[i].style.display = show ? '' : 'none';
  }}
}}
var filterButtons = document.querySelectorAll('.filters button[data-agent]');
for (var j = 0; j < filterButtons.length; j++) {{
  filterButtons[j].addEventListener('click', function () {{
    filterAgent(this.getAttribute('data-agent'));
  }});
}}
</script>
</body>
</html>
"""
