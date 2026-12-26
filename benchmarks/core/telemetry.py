"""Penna stream-json and trace telemetry parser plus USD cost estimation."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from penna.model.pricing import estimate_cost_usd as _pricing_estimate_cost_usd

_MAX_TOOL_ERROR_SAMPLES = 5
_MAX_TOOL_ERROR_CHARS = 160
_EDIT_TOOL_NAMES = frozenset({
    "edit",
    "multiedit",
    "multi_edit",
    "notebookedit",
    "notebook_edit",
    "edit_file",
    "apply_patch",
    "patch",
    "patch_file",
    "str_replace",
    "str_replace_editor",
})
_LOOP_STOP_REASONS = frozenset({"max_turns", "token_budget", "loop_guard", "circuit_open"})

__all__ = [
    "PennaTelemetry",
    "Turn0Breakdown",
    "estimate_cost_usd",
    "parse_penna_stream_events",
    "parse_penna_stream_jsonl",
]


@dataclass(frozen=True)
class Turn0Breakdown:
    """Breakdown of Turn-1 prompt tokens by major prompt component."""

    system_tokens: int
    tool_schema_tokens: int
    memory_tokens: int
    user_tokens: int
    total_turn1_prompt_tokens: int
    estimated: bool


@dataclass(frozen=True)
class PennaTelemetry:
    """Normalized execution telemetry extracted from Penna stream-json or trace events."""

    turns: int
    prompt_tokens: int
    cached_tokens: int
    completion_tokens: int
    kv_cache_hit_pct: float
    turn1_prompt_tokens: int
    turn1_cached_tokens: int
    tool_calls: int
    tool_errors: int
    tool_error_samples: tuple[str, ...]
    stop_reason: str
    loop_aborted: bool
    compaction_count: int
    memories_selected: int
    subagent_spawns: int
    worktrees_created: int
    final_text: str
    edit_attempts: int
    edit_failures: int
    per_tool_calls: dict[str, int]
    per_tool_errors: dict[str, int]
    turn0_breakdown: Turn0Breakdown | None


def _as_int(value: object, default: int = 0) -> int:
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, str):
        try:
            return int(value.strip())
        except ValueError:
            return default
    return default


def _compute_kv_cache_hit_pct(prompt_tokens: int, cached_tokens: int) -> float:
    if cached_tokens <= 0:
        return 0.0
    denom = prompt_tokens if prompt_tokens >= cached_tokens else (prompt_tokens + cached_tokens)
    if denom <= 0:
        return 0.0
    return round(100.0 * cached_tokens / denom, 2)


def _format_tool_error_sample(name: str, detail: object) -> str:
    tool_label = str(name or "tool").strip() or "tool"
    text = " ".join(str(detail or "").split())
    if len(text) > _MAX_TOOL_ERROR_CHARS:
        text = text[: _MAX_TOOL_ERROR_CHARS - 3] + "..."
    return f"{tool_label}: {text}" if text else f"{tool_label}: error"


def _is_loop_abort_text(text: str) -> bool:
    low = text.lower()
    return (
        "[circuit_open]" in text
        or "loop guard" in low
        or "迴圈守衛" in text
        or ("loop" in low and "abort" in low)
    )


def _is_edit_tool(name: str) -> bool:
    low = name.strip().lower()
    if not low:
        return False
    return low in _EDIT_TOOL_NAMES or "edit" in low or "patch" in low


def _extract_turn0_breakdown(
    ev: Mapping[str, object],
    *,
    fallback_turn1_prompt_tokens: int,
) -> Turn0Breakdown | None:
    etype = str(ev.get("type") or "")
    nested = ev.get("turn0_breakdown")
    source: Mapping[str, object] | None = None
    if isinstance(nested, Mapping):
        source = nested
    elif etype in ("turn0_breakdown", "prompt_breakdown", "prompt_budget"):
        source = ev

    if source is not None:
        sys_tok = _as_int(source.get("system_tokens"))
        tool_tok = _as_int(source.get("tool_schema_tokens"))
        mem_tok = _as_int(source.get("memory_tokens"))
        user_tok = _as_int(source.get("user_tokens"))
        total = _as_int(source.get("total_turn1_prompt_tokens"))
        if total <= 0:
            total = fallback_turn1_prompt_tokens or (sys_tok + tool_tok + mem_tok + user_tok)
        raw_est = source.get("estimated")
        estimated = bool(raw_est) if isinstance(raw_est, bool) else False
        return Turn0Breakdown(
            system_tokens=sys_tok,
            tool_schema_tokens=tool_tok,
            memory_tokens=mem_tok,
            user_tokens=user_tok,
            total_turn1_prompt_tokens=total,
            estimated=estimated,
        )

    if etype in ("request", "system", "prompt_context"):
        has_chars = any(
            k in ev for k in ("system_chars", "tool_schema_chars", "memory_chars", "user_chars")
        )
        if has_chars:
            sys_tok = _as_int(ev.get("system_chars")) // 4
            tool_tok = _as_int(ev.get("tool_schema_chars")) // 4
            mem_tok = _as_int(ev.get("memory_chars")) // 4
            user_tok = _as_int(ev.get("user_chars")) // 4
            total = fallback_turn1_prompt_tokens or (sys_tok + tool_tok + mem_tok + user_tok)
            return Turn0Breakdown(
                system_tokens=sys_tok,
                tool_schema_tokens=tool_tok,
                memory_tokens=mem_tok,
                user_tokens=user_tok,
                total_turn1_prompt_tokens=total,
                estimated=True,
            )
    return None


def parse_penna_stream_events(
    events: Sequence[Mapping[str, object]],
    tool_trace: list[dict[str, object]] | None = None,
) -> PennaTelemetry:
    """Parse normalized telemetry from Penna stream-json or trace event mappings."""
    final_text = ""
    text_chunks: list[str] = []
    stop_reason = ""
    turns = 0
    tool_calls = 0
    tool_errors = 0
    tool_error_samples: list[str] = []
    loop_aborted = False
    compaction_count = 0
    memories_selected = 0
    subagent_spawns = 0
    worktrees_created = 0
    edit_attempts = 0
    edit_failures = 0
    per_tool_calls: dict[str, int] = {}
    per_tool_errors: dict[str, int] = {}

    seen_call_ids: set[str] = set()
    seen_result_ids: set[str] = set()
    call_id_to_name: dict[str, str] = {}
    trace_index_by_call_id: dict[str, int] = {}

    direct_usage: list[tuple[int, int, int]] = []
    model_call_usage: list[tuple[int, int, int]] = []
    done_usage: list[tuple[int, int, int]] = []
    breakdown_event: Mapping[str, object] | None = None

    for ev in events:
        etype = str(ev.get("type") or "")

        if breakdown_event is None and (
            isinstance(ev.get("turn0_breakdown"), Mapping)
            or etype in ("turn0_breakdown", "prompt_breakdown", "prompt_budget")
            or (
                etype in ("request", "system", "prompt_context")
                and any(
                    k in ev
                    for k in ("system_chars", "tool_schema_chars", "memory_chars", "user_chars")
                )
            )
        ):
            breakdown_event = ev

        if etype == "text_delta":
            text_chunks.append(str(ev.get("text") or ""))
        elif etype == "stream_restart":
            text_chunks.clear()
        elif etype in ("usage", "turn_usage"):
            direct_usage.append((
                _as_int(ev.get("prompt_tokens")),
                _as_int(ev.get("cached_tokens")),
                _as_int(ev.get("completion_tokens")),
            ))
        elif etype == "model_call":
            raw_usage = ev.get("usage")
            if isinstance(raw_usage, Mapping):
                model_call_usage.append((
                    _as_int(raw_usage.get("prompt_tokens")),
                    _as_int(raw_usage.get("cached_tokens")),
                    _as_int(raw_usage.get("completion_tokens")),
                ))
        elif etype == "compaction_done":
            compaction_count += 1
        elif etype == "memory_selected":
            mems = ev.get("memories")
            memories_selected += len(mems) if isinstance(mems, list) else 1
        elif etype == "subagent_spawned":
            subagent_spawns += 1
        elif etype == "worktree_created":
            worktrees_created += 1
        elif etype in ("tool_call", "tool_start", "tool_call_start"):
            call_id = str(ev.get("id") or ev.get("tool_call_id") or "")
            name = str(ev.get("name") or ev.get("tool") or "").strip()
            raw_args = ev.get("args")
            args_dict: dict[str, object] = (
                {str(k): v for k, v in raw_args.items()} if isinstance(raw_args, Mapping) else {}
            )

            if call_id and call_id in seen_call_ids:
                if name and call_id not in call_id_to_name:
                    call_id_to_name[call_id] = name
                if tool_trace is not None and call_id in trace_index_by_call_id and args_dict:
                    tool_trace[trace_index_by_call_id[call_id]]["args"] = args_dict
                continue

            if call_id:
                seen_call_ids.add(call_id)
                if name:
                    call_id_to_name[call_id] = name

            tool_calls += 1
            if name:
                per_tool_calls[name] = per_tool_calls.get(name, 0) + 1
                if _is_edit_tool(name):
                    edit_attempts += 1

            if tool_trace is not None:
                trace_entry: dict[str, object] = {
                    "event": "tool_call",
                    "id": call_id,
                    "name": name,
                    "args": args_dict,
                }
                if call_id:
                    trace_index_by_call_id[call_id] = len(tool_trace)
                tool_trace.append(trace_entry)
        elif etype in ("tool_result", "tool_end"):
            call_id = str(ev.get("tool_call_id") or ev.get("id") or "")
            if call_id and call_id in seen_result_ids:
                continue
            if call_id:
                seen_result_ids.add(call_id)

            name = str(ev.get("name") or ev.get("tool") or call_id_to_name.get(call_id, "")).strip()
            is_err = bool(ev.get("is_error")) or (ev.get("ok") is False)
            if is_err:
                tool_errors += 1
                if name:
                    per_tool_errors[name] = per_tool_errors.get(name, 0) + 1
                    if _is_edit_tool(name):
                        edit_failures += 1
                if len(tool_error_samples) < _MAX_TOOL_ERROR_SAMPLES:
                    detail = ev.get("content") or ev.get("error") or ev.get("message")
                    if not detail and ev.get("exit_code") is not None:
                        detail = f"exit_code={ev.get('exit_code')}"
                    tool_error_samples.append(_format_tool_error_sample(name, detail))

            if tool_trace is not None:
                tool_trace.append({
                    "event": "tool_result",
                    "id": call_id,
                    "name": name,
                    "is_error": is_err,
                    "exit_code": ev.get("exit_code"),
                })
        elif etype == "turn_end":
            raw_turn = ev.get("turn")
            if isinstance(raw_turn, int) and not isinstance(raw_turn, bool):
                turns = max(turns, raw_turn + 1)
            else:
                turns += 1
            raw_sr = ev.get("stop_reason")
            if isinstance(raw_sr, str) and raw_sr:
                stop_reason = raw_sr
        elif etype == "repetition_warning":
            loop_aborted = True
        elif etype == "loop_guard":
            action = str(ev.get("action") or "").strip().lower()
            aborted_flag = ev.get("aborted")
            if aborted_flag is True or (
                aborted_flag is None and action in ("", "abort", "circuit_open", "stop", "break")
            ):
                loop_aborted = True
        elif etype == "notice":
            if _is_loop_abort_text(str(ev.get("text") or "")):
                loop_aborted = True
        elif etype == "error":
            if _is_loop_abort_text(str(ev.get("message") or "")):
                loop_aborted = True
        elif etype == "done":
            done_text = str(ev.get("final_text") or "")
            if done_text:
                final_text = done_text
            done_sr = str(ev.get("stop_reason") or "")
            if done_sr:
                stop_reason = done_sr
            done_turns = _as_int(ev.get("turns"))
            if done_turns > turns:
                turns = done_turns
            if stop_reason in _LOOP_STOP_REASONS:
                loop_aborted = True
            elif stop_reason == "error":
                raw_term = ev.get("terminal")
                term = raw_term if isinstance(raw_term, Mapping) else {}
                if _is_loop_abort_text(str(term.get("message") or "")):
                    loop_aborted = True
            raw_usage = ev.get("usage")
            if isinstance(raw_usage, Mapping):
                done_usage.append((
                    _as_int(raw_usage.get("prompt_tokens")),
                    _as_int(raw_usage.get("cached_tokens")),
                    _as_int(raw_usage.get("completion_tokens")),
                ))

    if not final_text and text_chunks:
        final_text = "".join(text_chunks)

    usage_rows = direct_usage or model_call_usage or done_usage
    prompt_tokens = 0
    cached_tokens = 0
    completion_tokens = 0
    turn1_prompt_tokens = 0
    turn1_cached_tokens = 0
    for idx, (p, c, o) in enumerate(usage_rows):
        if idx == 0:
            turn1_prompt_tokens = p
            turn1_cached_tokens = c
        prompt_tokens += p
        cached_tokens += c
        completion_tokens += o

    turn0 = (
        _extract_turn0_breakdown(
            breakdown_event,
            fallback_turn1_prompt_tokens=turn1_prompt_tokens,
        )
        if breakdown_event is not None
        else None
    )

    return PennaTelemetry(
        turns=turns,
        prompt_tokens=prompt_tokens,
        cached_tokens=cached_tokens,
        completion_tokens=completion_tokens,
        kv_cache_hit_pct=_compute_kv_cache_hit_pct(prompt_tokens, cached_tokens),
        turn1_prompt_tokens=turn1_prompt_tokens,
        turn1_cached_tokens=turn1_cached_tokens,
        tool_calls=tool_calls,
        tool_errors=tool_errors,
        tool_error_samples=tuple(tool_error_samples),
        stop_reason=stop_reason,
        loop_aborted=loop_aborted,
        compaction_count=compaction_count,
        memories_selected=memories_selected,
        subagent_spawns=subagent_spawns,
        worktrees_created=worktrees_created,
        final_text=final_text,
        edit_attempts=edit_attempts,
        edit_failures=edit_failures,
        per_tool_calls=per_tool_calls,
        per_tool_errors=per_tool_errors,
        turn0_breakdown=turn0,
    )


def parse_penna_stream_jsonl(path: Path) -> PennaTelemetry:
    """Read a Penna JSONL stream file from disk and return normalized PennaTelemetry."""
    raw_text = path.read_text(encoding="utf-8", errors="replace")
    events: list[Mapping[str, object]] = []
    for line in raw_text.splitlines():
        stripped = line.strip()
        if not stripped or not stripped.startswith("{"):
            continue
        try:
            parsed = json.loads(stripped)
        except ValueError:
            continue
        if isinstance(parsed, dict):
            events.append(parsed)
    return parse_penna_stream_events(events)


def estimate_cost_usd(
    model: str,
    *,
    prompt_tokens: int,
    cached_tokens: int = 0,
    completion_tokens: int = 0,
) -> float | None:
    """Estimate USD cost using penna.model.pricing, returning None when unpriced."""
    raw_cost = _pricing_estimate_cost_usd(
        model,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        cached_tokens=cached_tokens,
    )
    if not isinstance(raw_cost, (int, float)) or isinstance(raw_cost, bool):
        return None
    return round(float(raw_cost), 6)
