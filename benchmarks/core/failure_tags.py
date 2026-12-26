"""Deterministic failure taxonomy classifier for failed benchmark task records."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Literal

FailureCategory = Literal[
    "edit_patch_failure",
    "doom_loop",
    "compaction_amnesia",
    "permission_sandbox_denial",
    "tool_schema_error",
    "timeout_budget",
    "premature_termination",
    "wrong_reasoning",
]

ALL_FAILURE_CATEGORIES: tuple[FailureCategory, ...] = (
    "edit_patch_failure",
    "doom_loop",
    "compaction_amnesia",
    "permission_sandbox_denial",
    "tool_schema_error",
    "timeout_budget",
    "premature_termination",
    "wrong_reasoning",
)

_TIMEOUT_STOP_REASONS = frozenset({
    "timeout",
    "token_budget",
    "budget_exceeded",
    "max_tokens",
    "cost_budget",
})
_LOOP_STOP_REASONS = frozenset({"loop_guard", "circuit_open", "repetition", "doom_loop"})
_PERMISSION_STOP_REASONS = frozenset({"permission_denied", "sandbox_denied"})
_PREMATURE_STOP_REASONS = frozenset({
    "interrupted",
    "cancelled",
    "canceled",
    "aborted",
    "early_stop",
    "empty",
    "error",
})
_EDIT_TOOLS = frozenset({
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
_PERMISSION_MARKERS = (
    "permission denied",
    "not permitted",
    "access denied",
    "sandbox",
    "blocked by policy",
    "denied by permission",
    "policy denied",
    "read-only file system",
    "trust gate",
    "forbidden path",
    "outside workspace",
    "eperm",
    "eacces",
)
_SCHEMA_MARKERS = (
    "invalid arguments",
    "invalid tool",
    "schema",
    "validation error",
    "missing required",
    "unexpected keyword",
    "unknown tool",
    "tool not found",
    "not a valid tool",
    "malformed json",
    "json decode",
    "invalid parameter",
    "missing parameter",
)
_EDIT_MARKERS = (
    "old_string not found",
    "not unique",
    "ambiguous match",
    "patch failed",
    "hunk failed",
    "failed to apply patch",
    "search block not found",
    "could not find match",
    "edit failed",
    "no match found",
)
_LOOP_MARKERS = (
    "[circuit_open]",
    "circuit_open",
    "loop guard",
    "doom loop",
    "repetition_warning",
    "迴圈守衛",
)
_PREMATURE_GRADE_MARKERS = (
    "nonzero_exit",
    "harness_error",
    "no output",
    "empty output",
    "missing file",
    "not created",
    "did not produce",
)

__all__ = [
    "ALL_FAILURE_CATEGORIES",
    "FailureCategory",
    "FailureClassification",
    "classify_failure",
    "summarize_failure_taxonomy",
]


@dataclass(frozen=True)
class FailureClassification:
    """Structured root-cause classification for a single failed benchmark record."""

    category: FailureCategory
    confidence: Literal["high", "medium", "low"]
    evidence: str


def _single_line(text: str, max_chars: int = 200) -> str:
    cleaned = " ".join(text.split())
    if len(cleaned) > max_chars:
        return cleaned[: max_chars - 3] + "..."
    return cleaned


def _as_int(value: object, default: int = 0) -> int:
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    return default


def _as_int_or_none(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    return None


def _is_edit_tool_name(name: str) -> bool:
    low = name.strip().lower()
    return bool(low) and (low in _EDIT_TOOLS or "edit" in low or "patch" in low)


def _match_first(texts: Sequence[str], markers: tuple[str, ...]) -> str | None:
    for text in texts:
        low = text.lower()
        for marker in markers:
            if marker in low:
                return text
    return None


def _detect_repeated_trace_calls(tool_trace: Sequence[Mapping[str, object]]) -> str | None:
    streak = 0
    last_sig: str | None = None
    last_name = ""
    for entry in tool_trace:
        if entry.get("event") not in ("tool_call", "tool_start", None):
            continue
        name = str(entry.get("name") or "").strip()
        if not name:
            continue
        raw_args = entry.get("args")
        try:
            args_sig = json.dumps(raw_args, sort_keys=True, default=str)
        except TypeError:
            args_sig = str(raw_args)
        sig = f"{name}:{args_sig}"
        if sig == last_sig:
            streak += 1
            if streak >= 4:
                return f"repeated identical tool call {last_name!r} x{streak}"
        else:
            last_sig = sig
            last_name = name
            streak = 1
    return None


@dataclass(frozen=True)
class _FailureSignals:
    timed_out: bool
    loop_aborted: bool
    stop_reason: str
    rc: int | None
    grade_reason: str
    grade_reason_low: str
    compaction_count: int
    turns: int
    tool_calls: int
    total_edit_failures: int
    final_text: str
    all_error_texts: tuple[str, ...]
    all_texts: tuple[str, ...]
    tool_trace: Sequence[Mapping[str, object]]


def _extract_failure_signals(
    record: Mapping[str, object],
    tool_trace: Sequence[Mapping[str, object]],
    edit_failures: int,
) -> _FailureSignals:
    grade_reason = str(record.get("grade_reason") or "").strip()
    raw_samples = record.get("tool_error_samples")
    samples = (
        [str(item) for item in raw_samples if str(item).strip()]
        if isinstance(raw_samples, (list, tuple))
        else []
    )

    trace_error_texts: list[str] = []
    trace_edit_failures = 0
    for entry in tool_trace:
        if entry.get("event") in ("tool_result", "tool_end") and (
            bool(entry.get("is_error")) or entry.get("ok") is False
        ):
            tname = str(entry.get("name") or "").strip()
            detail = entry.get("content") or entry.get("error") or entry.get("message") or ""
            label = f"{tname}: {detail}".strip(": ") if tname else str(detail)
            if label:
                trace_error_texts.append(label)
            if _is_edit_tool_name(tname):
                trace_edit_failures += 1

    all_error_texts = tuple([*samples, *trace_error_texts])
    all_texts = tuple([*all_error_texts, *([grade_reason] if grade_reason else [])])
    record_edit_failures = _as_int(record.get("edit_failures"))
    return _FailureSignals(
        timed_out=bool(record.get("timed_out")),
        loop_aborted=bool(record.get("loop_aborted")),
        stop_reason=str(record.get("stop_reason") or "").strip().lower(),
        rc=_as_int_or_none(record.get("rc")),
        grade_reason=grade_reason,
        grade_reason_low=grade_reason.lower(),
        compaction_count=_as_int(record.get("compaction_count")),
        turns=_as_int(record.get("turns")),
        tool_calls=_as_int(record.get("tool_calls")),
        total_edit_failures=max(edit_failures, record_edit_failures, trace_edit_failures),
        final_text=str(record.get("final_text") or "").strip(),
        all_error_texts=all_error_texts,
        all_texts=all_texts,
        tool_trace=tool_trace,
    )


def _match_timeout_budget(sig: _FailureSignals) -> FailureClassification | None:
    if sig.timed_out:
        ev = f"timed_out=True ({sig.grade_reason})" if sig.grade_reason else "timed_out=True"
        return FailureClassification("timeout_budget", "high", _single_line(ev))
    if sig.stop_reason in _TIMEOUT_STOP_REASONS:
        return FailureClassification(
            "timeout_budget",
            "high",
            _single_line(f"stop_reason={sig.stop_reason}"),
        )
    if "timeout" in sig.grade_reason_low or "budget" in sig.grade_reason_low:
        return FailureClassification(
            "timeout_budget",
            "high",
            _single_line(f"grade_reason: {sig.grade_reason}"),
        )
    return None


def _match_doom_loop(sig: _FailureSignals) -> FailureClassification | None:
    if sig.loop_aborted:
        ev = f"loop_aborted=True (stop_reason={sig.stop_reason or 'unknown'})"
        return FailureClassification("doom_loop", "high", _single_line(ev))
    if sig.stop_reason in _LOOP_STOP_REASONS:
        return FailureClassification(
            "doom_loop",
            "high",
            _single_line(f"stop_reason={sig.stop_reason}"),
        )
    loop_hit = _match_first(sig.all_texts, _LOOP_MARKERS)
    if loop_hit is not None:
        return FailureClassification(
            "doom_loop",
            "high",
            _single_line(f"loop marker: {loop_hit}"),
        )
    repeated_sig = _detect_repeated_trace_calls(sig.tool_trace)
    if repeated_sig is not None:
        return FailureClassification("doom_loop", "medium", _single_line(repeated_sig))
    return None


def _match_turn_budget_exhausted(sig: _FailureSignals) -> FailureClassification | None:
    if sig.stop_reason == "max_turns":
        return FailureClassification(
            "timeout_budget",
            "medium",
            _single_line(f"stop_reason=max_turns (turns={sig.turns})"),
        )
    return None


def _match_permission_denial(sig: _FailureSignals) -> FailureClassification | None:
    if sig.stop_reason in _PERMISSION_STOP_REASONS:
        return FailureClassification(
            "permission_sandbox_denial",
            "high",
            _single_line(f"stop_reason={sig.stop_reason}"),
        )
    perm_hit = _match_first(sig.all_error_texts, _PERMISSION_MARKERS)
    if perm_hit is not None:
        return FailureClassification(
            "permission_sandbox_denial",
            "high",
            _single_line(f"tool error: {perm_hit}"),
        )
    perm_grade = _match_first([sig.grade_reason], _PERMISSION_MARKERS) if sig.grade_reason else None
    if perm_grade is not None:
        return FailureClassification(
            "permission_sandbox_denial",
            "medium",
            _single_line(f"grade_reason: {perm_grade}"),
        )
    return None


def _match_tool_schema_error(sig: _FailureSignals) -> FailureClassification | None:
    schema_hit = _match_first(sig.all_error_texts, _SCHEMA_MARKERS)
    if schema_hit is not None:
        return FailureClassification(
            "tool_schema_error",
            "high",
            _single_line(f"tool error: {schema_hit}"),
        )
    schema_grade = _match_first([sig.grade_reason], _SCHEMA_MARKERS) if sig.grade_reason else None
    if schema_grade is not None:
        return FailureClassification(
            "tool_schema_error",
            "medium",
            _single_line(f"grade_reason: {schema_grade}"),
        )
    return None


def _match_edit_patch_failure(sig: _FailureSignals) -> FailureClassification | None:
    if sig.total_edit_failures > 0:
        edit_sample = next(
            (s for s in sig.all_error_texts if _is_edit_tool_name(s.split(":", 1)[0])),
            "",
        )
        ev = (
            f"edit_failures={sig.total_edit_failures} ({edit_sample})"
            if edit_sample
            else f"edit_failures={sig.total_edit_failures}"
        )
        return FailureClassification("edit_patch_failure", "high", _single_line(ev))
    edit_hit = _match_first(sig.all_error_texts, _EDIT_MARKERS)
    if edit_hit is not None:
        return FailureClassification(
            "edit_patch_failure",
            "high",
            _single_line(f"edit error: {edit_hit}"),
        )
    for sample in sig.all_error_texts:
        prefix = sample.split(":", 1)[0].strip()
        if _is_edit_tool_name(prefix):
            return FailureClassification(
                "edit_patch_failure",
                "high",
                _single_line(f"edit tool error: {sample}"),
            )
    return None


def _match_compaction_amnesia(sig: _FailureSignals) -> FailureClassification | None:
    if sig.compaction_count > 0:
        conf: Literal["high", "medium"] = "high" if sig.compaction_count >= 2 else "medium"
        return FailureClassification(
            "compaction_amnesia",
            conf,
            _single_line(f"compaction_count={sig.compaction_count} before failure"),
        )
    if "compaction" in sig.grade_reason_low or "amnesia" in sig.grade_reason_low:
        return FailureClassification(
            "compaction_amnesia",
            "medium",
            _single_line(f"grade_reason: {sig.grade_reason}"),
        )
    return None


def _match_premature_termination(sig: _FailureSignals) -> FailureClassification | None:
    if sig.rc is not None and sig.rc != 0:
        return FailureClassification(
            "premature_termination",
            "high",
            _single_line(
                f"nonzero exit rc={sig.rc}" + (f" ({sig.grade_reason})" if sig.grade_reason else "")
            ),
        )
    if sig.stop_reason in _PREMATURE_STOP_REASONS:
        return FailureClassification(
            "premature_termination",
            "high",
            _single_line(f"abnormal stop_reason={sig.stop_reason}"),
        )
    if sig.turns == 0:
        return FailureClassification(
            "premature_termination",
            "high",
            _single_line("terminated with turns=0"),
        )
    if sig.tool_calls == 0 and sig.turns <= 1 and (
        not sig.final_text or any(m in sig.grade_reason_low for m in _PREMATURE_GRADE_MARKERS)
    ):
        ev = (
            f"turns={sig.turns}, tool_calls=0 ({sig.grade_reason})"
            if sig.grade_reason
            else f"turns={sig.turns}, tool_calls=0, empty final_text"
        )
        return FailureClassification("premature_termination", "medium", _single_line(ev))
    return None


def _fallback_wrong_reasoning(sig: _FailureSignals) -> FailureClassification:
    if sig.grade_reason:
        return FailureClassification(
            "wrong_reasoning",
            "medium",
            _single_line(f"grade_reason: {sig.grade_reason}"),
        )
    return FailureClassification(
        "wrong_reasoning",
        "low",
        "failed grading without mechanical error signals",
    )


_CLASSIFIER_PIPELINE = (
    _match_timeout_budget,
    _match_doom_loop,
    _match_turn_budget_exhausted,
    _match_permission_denial,
    _match_tool_schema_error,
    _match_edit_patch_failure,
    _match_compaction_amnesia,
    _match_premature_termination,
)


def classify_failure(
    record: Mapping[str, object],
    *,
    tool_trace: Sequence[Mapping[str, object]] = (),
    edit_failures: int = 0,
) -> FailureClassification | None:
    """Classify a failed benchmark record into one of eight canonical failure categories."""
    if bool(record.get("passed")):
        return None
    signals = _extract_failure_signals(record, tool_trace, edit_failures)
    for matcher in _CLASSIFIER_PIPELINE:
        result = matcher(signals)
        if result is not None:
            return result
    return _fallback_wrong_reasoning(signals)


def summarize_failure_taxonomy(records: Sequence[Mapping[str, object]]) -> dict[str, int]:
    """Count classified failure categories across a sequence of benchmark records."""
    counts: dict[str, int] = {category: 0 for category in ALL_FAILURE_CATEGORIES}
    for record in records:
        raw_trace = record.get("tool_trace")
        trace: Sequence[Mapping[str, object]] = (
            raw_trace if isinstance(raw_trace, list) else ()
        )
        classification = classify_failure(record, tool_trace=trace)
        if classification is not None:
            counts[classification.category] += 1
    return counts
