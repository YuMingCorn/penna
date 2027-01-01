"""Pure policy detectors, normalization helpers, and data models for Tiered Loop Guard."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Literal

from penna.config.defaults import int_constant
from penna.tools.files import READ_DEDUP_PREFIX

SEARCH_TOOLS = frozenset({"Grep", "Glob"})
READ_LIKE_TOOLS = frozenset({"Read", "Grep", "Glob"})
DEDUP_PREFIX = READ_DEDUP_PREFIX
_DEDUP_LINES_RE = re.compile(r"\blines\s+(\d+)-(\d+)\b")
_NUMBERED_LINE_RE = re.compile(r"^\s*(\d+)\t")
_FENCED_JSON_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL | re.IGNORECASE)

_LLM_JUDGE_SYSTEM_PROMPT = (
    "You are a concise loop detector for an autonomous coding agent. "
    "Decide whether the recent tool steps show the agent is stuck in a semantic or repetitive loop "
    "without meaningful progress toward the user's goal. "
    "Respond with STRICT JSON ONLY: "
    '{"stuck": true|false, "confidence": 0.0-1.0, "reason": "short explanation", "suggested_pivot": "concrete next action"}'
)


@dataclass(frozen=True, slots=True)
class LoopGuardConfig:
    """Independent peelable toggles and optional numeric overrides for Tiered Loop Guard."""

    rules: bool = True
    state: bool = True
    llm: bool = True
    window_size: int | None = None
    max_identical_calls: int | None = None
    max_compactions_without_progress: int | None = None
    cache_summary_chars: int | None = None
    max_loop_intercepts: int | None = None
    max_cycle_period: int | None = None
    read_overlap_ratio: float | None = None
    state_window: int | None = None
    state_repeat_threshold: int | None = None
    state_density_window: int | None = None
    state_density_ratio: float | None = None
    llm_multi_slot_interval: int | None = None
    llm_single_slot_interval: int | None = None
    llm_min_confidence: float | None = None
    llm_timeout_s: float | None = None

    @classmethod
    def from_guards(cls, guards: Mapping[str, object] | None) -> LoopGuardConfig:
        if not guards:
            return cls()
        return cls(
            rules=bool(guards.get("loop_guard_rules", True)),
            state=bool(guards.get("loop_guard_state", True)),
            llm=bool(guards.get("loop_guard_llm", True)),
        )


@dataclass(frozen=True, slots=True)
class LoopJudgeVerdict:
    """Validated structured verdict returned by the Tier 3 semantic loop judge."""

    stuck: bool
    confidence: float
    reason: str
    suggested_pivot: str


@dataclass(frozen=True, slots=True)
class ToolCallFingerprint:
    """Canonicalized record of a completed tool call in the Tier 1 sliding window."""

    tool_name: str
    normalized_args: str
    args_hash: str
    result_hash: str
    step: int
    summary: str
    target_path: str


@dataclass(frozen=True, slots=True)
class StepDigest:
    """Compact summary of a tool or guard step for Tier 2 saturation and Tier 3 LLM judging."""

    step: int
    tool_name: str
    args_brief: str
    status: str
    digest: str
    novel: bool
    redundant: bool
    mutates: bool
    target_path: str
    search_key: tuple[str, str, str] | None
    result_hash: str


@dataclass(frozen=True, slots=True)
class LoopIntercept:
    """Speculative Tier 1 or Tier 2 detection before or between tool calls."""

    tool_name: str
    repeat_count: int
    steps: tuple[int, ...]
    cached_summary: str
    message: str
    kind: str = "identical_repeat"
    tier: str = "rule"


@dataclass(frozen=True, slots=True)
class LoopBreak:
    """Escalation decision emitted when loop guard intercepts, format errors, or verdicts fire."""

    tool_name: str
    consecutive_intercepts: int
    should_stop: bool
    notice: str
    strategy_note: str


@dataclass(frozen=True, slots=True)
class PermissionDenialAction:
    """Action returned after consecutive permission hook denials."""

    action: Literal["none", "escalate_ask", "stop"]
    notice: str = ""


@dataclass(frozen=True, slots=True)
class CompactionBreak:
    """Escalation decision emitted when compactions repeat without progress."""

    consecutive_compactions: int
    should_stop: bool
    notice: str
    convergence_note: str


@dataclass(frozen=True, slots=True)
class ErrorRecord:
    """Failed tool-call fingerprint tracked for Tier 1 repeated-error detection."""

    tool_name: str
    args_hash: str
    error_hash: str
    step: int
    summary: str


def sha256_text(text: str) -> str:
    """Return the hex SHA-256 digest of a UTF-8 string."""
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()


def norm_path(path: str) -> str:
    """Normalize a file or directory path for cross-call comparison."""
    cleaned = path.strip().replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return os.path.normcase(cleaned.rstrip("/"))


def norm_pattern(pattern: object) -> str:
    """Normalize whitespace in a search pattern."""
    return " ".join(str(pattern or "").strip().split())


def summarize_output(text: str, limit: int) -> str:
    """Compact tool output or error text to at most `limit` characters."""
    if limit <= 0:
        return "...[truncated]" if text.strip() else ""
    window = limit * 4 + 256
    if len(text) > window:
        prefix = " ".join(text[:window].split())
        if len(prefix) > limit:
            return f"{prefix[:limit]}...[truncated]"
    cleaned = " ".join(text.split())
    if len(cleaned) <= limit:
        return cleaned
    return f"{cleaned[:limit]}...[truncated]"


def int_arg(value: object, default: int) -> int:
    """Coerce an optional numeric or string argument to int, falling back to `default`."""
    if not value:
        return default
    if isinstance(value, (int, float, str)):
        return int(value)
    return default


def brief_args(args: Mapping[str, object], limit: int = 80) -> str:
    """Format sorted tool arguments into a compact single-line summary."""
    parts: list[str] = []
    for k in sorted(args):
        val = args[k]
        sval = str(val)
        if len(sval) > 36:
            sval = sval[:33] + "..."
        parts.append(f"{k}={sval}")
    text = ", ".join(parts)
    return text if len(text) <= limit else text[: limit - 3] + "..."


def extract_read_interval(args: Mapping[str, object], output_text: str) -> tuple[int, int]:
    """Derive the inclusive 1-based line interval covered by a Read call."""
    offset = max(1, int_arg(args.get("offset"), 1))
    limit = max(1, int_arg(args.get("limit"), 2000))
    if output_text.startswith(DEDUP_PREFIX):
        if m := _DEDUP_LINES_RE.search(output_text):
            start, end = int(m.group(1)), int(m.group(2))
            if end >= start >= 1:
                return (start, end)
        return (offset, offset + limit - 1)
    first_ln: int | None = None
    last_ln: int | None = None
    for line in output_text.splitlines():
        if m := _NUMBERED_LINE_RE.match(line):
            num = int(m.group(1))
            if first_ln is None:
                first_ln = num
            last_ln = num
    if first_ln is not None and last_ln is not None and last_ln >= first_ln:
        return (first_ln, last_ln)
    stripped = output_text.strip()
    if stripped.startswith("(empty file)") or stripped.startswith("(offset "):
        return (offset, offset)
    return (offset, offset + limit - 1)


def interval_overlap_ratio(interval: tuple[int, int], existing: Sequence[tuple[int, int]]) -> float:
    """Fraction of `interval` already covered by sorted, disjoint `existing` intervals."""
    start, end = interval
    if end < start or not existing:
        return 0.0
    length = end - start + 1
    covered = 0
    for a, b in existing:
        if b < start:
            continue
        if a > end:
            break
        covered += min(end, b) - max(start, a) + 1
    return covered / length


def merge_interval(existing: Sequence[tuple[int, int]], interval: tuple[int, int]) -> list[tuple[int, int]]:
    """Insert `interval` into sorted disjoint intervals, merging overlapping or adjacent ranges."""
    start, end = interval
    if end < start:
        return list(existing)
    merged: list[tuple[int, int]] = []
    inserted = False
    for a, b in existing:
        if b + 1 < start:
            merged.append((a, b))
        elif end + 1 < a:
            if not inserted:
                merged.append((start, end))
                inserted = True
            merged.append((a, b))
        else:
            start = min(start, a)
            end = max(end, b)
    if not inserted:
        merged.append((start, end))
    return merged


def normalize_tool_args(args: Mapping[str, object], tool_name: str = "") -> str:
    """Canonicalize tool arguments into a deterministic JSON string."""
    canonical: dict[str, object] = dict(args)
    if tool_name == "Read":
        file_path = canonical.get("file_path")
        if isinstance(file_path, str):
            canonical["file_path"] = norm_path(file_path)
        canonical["offset"] = int_arg(canonical.get("offset"), 1)
        canonical["limit"] = int_arg(canonical.get("limit"), 2000)
    elif tool_name in SEARCH_TOOLS:
        search_path = canonical.get("path")
        if isinstance(search_path, str):
            canonical["path"] = norm_path(search_path)
    return json.dumps(canonical, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)


def check_identical_repeat(
    window: Sequence[ToolCallFingerprint],
    tool_name: str,
    args_hash: str,
    max_identical_calls: int,
) -> LoopIntercept | None:
    """Detect repeated identical calls with identical outputs in `window`."""
    matches = [fp for fp in window if fp.tool_name == tool_name and fp.args_hash == args_hash]
    if len(matches) < max_identical_calls:
        return None
    latest_result = matches[-1].result_hash
    same_result = [fp for fp in matches if fp.result_hash == latest_result]
    if len(same_result) < max_identical_calls:
        return None
    steps = tuple(fp.step for fp in same_result)
    steps_text = ", ".join(str(s) for s in steps)
    cached_summary = same_result[-1].summary
    message = (
        f"Error: [loop_guard] Blocked identical repeat of {tool_name} "
        f"(already executed {len(same_result)} times at steps [{steps_text}] with identical arguments and output). "
        f"Cached output summary: {cached_summary or '(empty)'}\n"
        "Do NOT repeat this identical call. Use the cached summary above, change arguments/approach, or conclude."
    )
    return LoopIntercept(
        tool_name=tool_name,
        repeat_count=len(same_result),
        steps=steps,
        cached_summary=cached_summary,
        message=message,
        kind="identical_repeat",
        tier="rule",
    )


def check_repeated_error(
    error_window: Sequence[ErrorRecord],
    tool_name: str,
    args_hash: str,
    max_identical_calls: int,
) -> LoopIntercept | None:
    """Detect repeated failing calls with identical error output in `error_window`."""
    err_matches = [er for er in error_window if er.tool_name == tool_name and er.args_hash == args_hash]
    if len(err_matches) < max_identical_calls:
        return None
    latest_err = err_matches[-1].error_hash
    same_err = [er for er in err_matches if er.error_hash == latest_err]
    if len(same_err) < max_identical_calls:
        return None
    steps = tuple(er.step for er in same_err)
    steps_text = ", ".join(str(s) for s in steps)
    cached_summary = same_err[-1].summary
    message = (
        f"Error: [loop_guard] Blocked repeated failing call {tool_name} "
        f"(failed {len(same_err)} times at steps [{steps_text}] with identical error). "
        f"Last error: {cached_summary or '(empty)'}\n"
        "Do NOT repeat the same failing call. Fix the root cause, change arguments, or report the blocker."
    )
    return LoopIntercept(
        tool_name=tool_name,
        repeat_count=len(same_err),
        steps=steps,
        cached_summary=cached_summary,
        message=message,
        kind="repeated_error",
        tier="rule",
    )


def check_suffix_cycle(
    window: Sequence[ToolCallFingerprint],
    tool_name: str,
    args_hash: str,
    max_cycle_period: int,
) -> LoopIntercept | None:
    """Detect exact suffix cycles of period k=2..max_cycle_period: tail[-2k:-k] == tail[-k:] and incoming == tail[-k]."""
    items = list(window)
    n = len(items)
    max_k = min(max_cycle_period, n // 2)
    for k in range(2, max_k + 1):
        tail = items[-2 * k :]
        first = tail[:k]
        second = tail[k:]
        if not all(
            (a.tool_name, a.args_hash, a.result_hash) == (b.tool_name, b.args_hash, b.result_hash)
            for a, b in zip(first, second)
        ):
            continue
        if len({(fp.tool_name, fp.args_hash) for fp in first}) <= 1:
            continue
        if (tool_name, args_hash) != (second[0].tool_name, second[0].args_hash):
            continue
        steps = tuple(fp.step for fp in tail)
        steps_text = ", ".join(str(s) for s in steps)
        if k == 2:
            message = (
                f"Error: [loop_guard] Blocked ping-pong loop alternating {first[0].tool_name} and {first[1].tool_name} "
                f"(steps [{steps_text}] produced identical outputs).\n"
                "Do NOT keep alternating between the same two calls. Change strategy or report the blocker."
            )
            kind = "ping_pong"
        else:
            chain = " -> ".join(fp.tool_name for fp in first)
            message = (
                f"Error: [loop_guard] Blocked period-{k} cycle ({chain}) "
                f"(steps [{steps_text}] repeated with identical outputs).\n"
                "Do NOT repeat this cycle. Change strategy, synthesize what you know, or report the blocker."
            )
            kind = f"cycle_{k}"
        return LoopIntercept(
            tool_name=tool_name,
            repeat_count=2,
            steps=steps,
            cached_summary=second[0].summary,
            message=message,
            kind=kind,
            tier="rule",
        )
    return None


def build_intercept_break(
    intercept: LoopIntercept,
    count: int,
    max_loop_intercepts: int,
) -> LoopBreak:
    """Build a warning or hard-stop LoopBreak for a Tier 1 or Tier 2 intercept."""
    name = intercept.tool_name
    if count > max_loop_intercepts:
        notice = (
            f"工具 {name} 連續 {count} 次觸發迴圈守衛且沒有任何進展（loop guard / {intercept.tier}），"
            "已停止執行以避免空轉；請指示下一步或調整做法。"
        )
        return LoopBreak(tool_name=name, consecutive_intercepts=count, should_stop=True, notice=notice, strategy_note="")
    if intercept.tier == "state":
        notice = f"偵測到交錯重讀／重複搜尋飽和（狀態層第 {count} 次引導），要求模型換方法或直接彙整。"
        strategy_note = (
            f'<loop-steer source="state_guard" kind="{intercept.kind}">\n'
            f"{intercept.message}\n"
            "Stop re-reading the same ranges or repeating the same searches. "
            "Synthesize the evidence you already have, inspect a new file/line range, edit code, or report the blocker.\n"
            f"Another saturation burst {'will stop the run' if count == max_loop_intercepts else 'moves toward a hard stop'}.\n"
            "</loop-steer>"
        )
        return LoopBreak(tool_name=name, consecutive_intercepts=count, should_stop=False, notice=notice, strategy_note=strategy_note)
    notice = f"已攔截 {name} 的重複呼叫（連續第 {count} 次），要求模型換方法。"
    strategy_note = (
        "<loop-guard-strategy>\n"
        f"Switch strategy now: you have repeated {name} with identical arguments and output. "
        "Use the cached result, try a different tool or different arguments, or report the blocker. "
        f"Another identical repeat {'will stop the run' if count == max_loop_intercepts else 'moves toward a hard stop'}.\n"
        "</loop-guard-strategy>"
    )
    return LoopBreak(tool_name=name, consecutive_intercepts=count, should_stop=False, notice=notice, strategy_note=strategy_note)


def build_circuit_open_break(
    tool_name: str,
    failures: int,
    count: int,
    max_loop_intercepts: int,
) -> LoopBreak:
    """Build a steer or hard-stop LoopBreak for repeated [circuit_open] hits."""
    if count > max_loop_intercepts:
        notice = (
            f"工具 {tool_name} 同一失敗呼叫連續觸發斷路器 {count} 次（累計失敗 {failures} 次），"
            "已停止執行以避免空轉；請指示下一步或調整做法。"
        )
        return LoopBreak(tool_name=tool_name, consecutive_intercepts=count, should_stop=True, notice=notice, strategy_note="")
    notice = f"工具 {tool_name} 的相同失敗呼叫已觸發斷路器（第 {count} 次攔截）。"
    strategy_note = (
        "<loop-guard-strategy>\n"
        f"The identical {tool_name} call failed {failures} times and was blocked by the failure circuit. "
        "Do NOT repeat the same command or arguments. Inspect the error, change your approach, or report the blocker. "
        f"Repeating it again {'will halt the run' if count == max_loop_intercepts else 'moves toward halting the run'}.\n"
        "</loop-guard-strategy>"
    )
    return LoopBreak(tool_name=tool_name, consecutive_intercepts=count, should_stop=False, notice=notice, strategy_note=strategy_note)


def build_format_error_break(tool_name: str, count: int) -> LoopBreak | None:
    """Build a steer or hard-stop LoopBreak for consecutive format/validation errors."""
    if count < 2:
        return None
    if count == 2:
        notice = f"工具 {tool_name} 連續 {count} 次參數解析／驗證失敗，已提醒模型簡化並修正格式。"
        strategy_note = (
            "<loop-guard-strategy>\n"
            f"Your tool arguments failed parsing or validation {count} times in a row (latest: {tool_name}). "
            "Simplify the JSON payload, verify required parameter names/types, and ensure argument values are valid. "
            "Another consecutive format/validation error will stop the run.\n"
            "</loop-guard-strategy>"
        )
        return LoopBreak(tool_name=tool_name, consecutive_intercepts=count, should_stop=False, notice=notice, strategy_note=strategy_note)
    notice = (
        f"工具呼叫連續 {count} 次發生參數解析／驗證失敗（最後一次：{tool_name}），"
        "已停止執行以避免空轉；請調整指示或參數後再試。"
    )
    return LoopBreak(tool_name=tool_name, consecutive_intercepts=count, should_stop=True, notice=notice, strategy_note="")


def build_permission_denial_action(tool_name: str, count: int) -> PermissionDenialAction:
    """Build the action after `count` consecutive hook permission denials."""
    if count < 3:
        return PermissionDenialAction("none")
    notice = (
        f"before_tool hook 連續拒絕了 {count} 次工具呼叫（最後一次：{tool_name}），"
        "已停止執行以避免空轉；請調整權限設定、hook 或指示下一步。"
    )
    return PermissionDenialAction("stop", notice=notice)


def build_compaction_break(count: int, excess: int) -> CompactionBreak:
    """Build the convergence warning or hard-stop CompactionBreak for stalled compactions."""
    should_stop = excess > 1
    if should_stop:
        notice = (
            f"偵測到連續 {count} 次摘要壓縮皆無實質進展（compaction thrashing），已停止以避免空轉；"
            "請指示下一步或縮小任務範圍。"
        )
    else:
        notice = f"偵測到連續 {count} 次摘要壓縮皆無實質進展，已注入收斂提示要求模型直接收尾。"
    convergence_note = (
        "<loop-guard-warning>\n"
        "Compaction has triggered repeatedly without novel tool progress. "
        "Stop repeating commands or re-reading unchanged files. Summarize what you already know, "
        "complete any remaining step directly, or explain the blocker to the user.\n"
        "</loop-guard-warning>"
    )
    return CompactionBreak(consecutive_compactions=count, should_stop=should_stop, notice=notice, convergence_note=convergence_note)


def check_read_saturation(recent: Sequence[StepDigest], threshold: int) -> LoopIntercept | None:
    """Detect non-adjacent redundant reads on the same file path inside `recent`."""
    read_hits: dict[str, list[StepDigest]] = {}
    for d in recent:
        if d.tool_name == "Read" and d.redundant and d.target_path:
            read_hits.setdefault(d.target_path, []).append(d)
    for path, hits in read_hits.items():
        if len(hits) >= threshold:
            steps = tuple(d.step for d in hits)
            steps_text = ", ".join(str(s) for s in steps)
            message = (
                f"Redundant reads of {path} occurred {len(hits)} times (steps [{steps_text}]) "
                "covering already-read line ranges without workspace changes."
            )
            return LoopIntercept(
                tool_name="Read", repeat_count=len(hits), steps=steps,
                cached_summary=hits[-1].digest, message=message, kind="state_read_saturation", tier="state",
            )
    return None


def check_search_saturation(recent: Sequence[StepDigest], threshold: int) -> LoopIntercept | None:
    """Detect repeated Grep/Glob searches with the same key inside `recent`."""
    search_hits: dict[tuple[str, str, str], list[StepDigest]] = {}
    for d in recent:
        if d.search_key is not None:
            search_hits.setdefault(d.search_key, []).append(d)
    for key, hits in search_hits.items():
        if len(hits) >= threshold:
            tool_name, path, pattern = key
            steps = tuple(d.step for d in hits)
            steps_text = ", ".join(str(s) for s in steps)
            where = f" in {path}" if path else ""
            message = (
                f"Repeated {tool_name} search for {pattern!r}{where} occurred {len(hits)} times "
                f"(steps [{steps_text}]) without workspace changes."
            )
            return LoopIntercept(
                tool_name=tool_name, repeat_count=len(hits), steps=steps,
                cached_summary=hits[-1].digest, message=message, kind="state_search_saturation", tier="state",
            )
    return None


def check_readonly_density(
    recent: Sequence[StepDigest],
    density_window: int,
    density_ratio: float,
) -> LoopIntercept | None:
    """Detect high redundant-call density across trailing read-only calls."""
    if len(recent) < density_window:
        return None
    tail = recent[-density_window:]
    if not all(d.tool_name in READ_LIKE_TOOLS for d in tail):
        return None
    redundant_steps = [d for d in tail if d.redundant]
    ratio = len(redundant_steps) / len(tail)
    if ratio < density_ratio:
        return None
    counts = Counter(d.tool_name for d in redundant_steps)
    dominant = counts.most_common(1)[0][0] if counts else tail[-1].tool_name
    steps = tuple(d.step for d in redundant_steps)
    message = (
        f"Last {len(tail)} calls were all read-only and {len(redundant_steps)}/{len(tail)} "
        f"({ratio:.0%}) were redundant reads or unchanged repeated searches."
    )
    return LoopIntercept(
        tool_name=dominant, repeat_count=len(redundant_steps), steps=steps,
        cached_summary=tail[-1].digest, message=message, kind="state_readonly_density", tier="state",
    )


def evaluate_state_saturation(
    recent: Sequence[StepDigest],
    *,
    repeat_threshold: int,
    density_window: int,
    density_ratio: float,
) -> LoopIntercept | None:
    """Run Tier 2 read, search, and read-only density saturation detectors in order."""
    return (
        check_read_saturation(recent, repeat_threshold)
        or check_search_saturation(recent, repeat_threshold)
        or check_readonly_density(recent, density_window, density_ratio)
    )


def _format_judge_step_row(idx: int, item: StepDigest | Mapping[str, object]) -> str:
    if isinstance(item, StepDigest):
        step = item.step
        call_str = f"{item.tool_name}({item.args_brief})"
        status = item.status
        digest = summarize_output(item.digest, 90) or "(empty)"
        progress = "novel" if item.novel else ("redundant" if item.redundant else "unchanged")
        return f"{step} | {call_str} | {status} | {digest} | {progress}"
    raw_step = item.get("step", idx)
    step = int(raw_step) if isinstance(raw_step, (int, float, str)) else idx
    tool_name = str(item.get("tool_name") or item.get("tool") or "unknown")
    args_brief = str(item.get("args_brief") or item.get("args") or "")
    if len(args_brief) > 80:
        args_brief = args_brief[:77] + "..."
    call_str = f"{tool_name}({args_brief})"
    status = str(item.get("status") or "ok")
    digest = summarize_output(str(item.get("digest") or ""), 90) or "(empty)"
    if "progress" in item:
        progress = str(item["progress"])
    elif item.get("novel"):
        progress = "novel"
    elif item.get("redundant"):
        progress = "redundant"
    else:
        progress = "unchanged"
    return f"{step} | {call_str} | {status} | {digest} | {progress}"


def build_llm_judge_prompt(
    goal: str,
    recent_steps: Sequence[StepDigest | Mapping[str, object]],
) -> list[dict[str, object]]:
    """Build a compact (~500 token) system+user message pair for the Tier 3 semantic loop judge."""
    clean_goal = summarize_output(goal or "(unspecified goal)", 280)
    tail = list(recent_steps)[-10:]
    rows = ["step | tool(args) | status | digest | progress"]
    rows.extend(_format_judge_step_row(idx, item) for idx, item in enumerate(tail, start=1))
    user_content = f"Goal: {clean_goal}\n\nRecent steps:\n" + "\n".join(rows)
    return [
        {"role": "system", "content": _LLM_JUDGE_SYSTEM_PROMPT},
        {"role": "user", "content": user_content},
    ]


def parse_llm_judge_verdict(text: object) -> LoopJudgeVerdict | None:
    """Strictly parse a Tier 3 JSON verdict; return None on malformed or invalid output (fail-open)."""
    if not isinstance(text, str):
        return None
    raw = text.strip()
    if not raw:
        return None
    candidate = raw
    if not candidate.startswith("{"):
        m = _FENCED_JSON_RE.search(raw)
        if m is not None:
            candidate = m.group(1).strip()
        else:
            return None
    try:
        data = json.loads(candidate)
    except (json.JSONDecodeError, ValueError, RecursionError):
        return None
    if not isinstance(data, dict):
        return None
    stuck = data.get("stuck")
    confidence = data.get("confidence")
    if not isinstance(stuck, bool):
        return None
    if isinstance(confidence, bool) or not isinstance(confidence, (int, float)):
        return None
    conf_f = float(confidence)
    if not math.isfinite(conf_f) or not (0.0 <= conf_f <= 1.0):
        return None
    reason_raw = data.get("reason", "")
    pivot_raw = data.get("suggested_pivot", "")
    if not isinstance(reason_raw, str) or not isinstance(pivot_raw, str):
        return None
    return LoopJudgeVerdict(
        stuck=stuck,
        confidence=conf_f,
        reason=reason_raw.strip(),
        suggested_pivot=pivot_raw.strip(),
    )


def should_run_llm_judge(
    turns_without_progress: int,
    *,
    single_slot: bool,
    lower_layers_enabled: bool,
    turns_since_last_judge: int | None = None,
    multi_slot_interval: int | None = None,
    single_slot_interval: int | None = None,
) -> bool:
    """Return True when stagnation meets the slot-aware cadence and cooldown for Tier 3."""
    if turns_without_progress <= 0:
        return False
    single_base = max(
        1,
        int(int_constant("LOOP_GUARD_LLM_SINGLE_SLOT_INTERVAL") if single_slot_interval is None else single_slot_interval),
    )
    multi_base = max(
        1,
        int(int_constant("LOOP_GUARD_LLM_MULTI_SLOT_INTERVAL") if multi_slot_interval is None else multi_slot_interval),
    )
    if single_slot:
        threshold = min(single_base, 10) if not lower_layers_enabled else single_base
    else:
        threshold = min(multi_base, 10) if not lower_layers_enabled else multi_base
    if turns_without_progress < threshold:
        return False
    if turns_since_last_judge is not None and turns_since_last_judge < threshold:
        return False
    return True


def build_llm_verdict_break(
    verdict: LoopJudgeVerdict,
    count: int,
    max_loop_intercepts: int,
) -> LoopBreak:
    """Build a steer or hard-stop LoopBreak for a confirmed Tier 3 stuck verdict."""
    reason = verdict.reason or "Recent steps are not advancing toward the goal."
    pivot = verdict.suggested_pivot or "Summarize what you have learned and try a materially different approach."
    if count > max_loop_intercepts:
        notice = (
            f"語意迴圈裁判判定連續無實質進展（信心 {verdict.confidence:.2f}，第 {count} 次攔截）：{reason}；"
            "已停止執行以避免空轉，請指示下一步。"
        )
        return LoopBreak(
            tool_name="LoopGuard",
            consecutive_intercepts=count,
            should_stop=True,
            notice=notice,
            strategy_note="",
        )
    notice = f"語意迴圈裁判偵測到停滯（信心 {verdict.confidence:.2f}，第 {count} 次引導），已注入轉向建議。"
    strategy_note = (
        f'<loop-steer source="llm_judge" confidence="{verdict.confidence:.2f}">\n'
        f"Reason: {reason}\n"
        f"Suggested pivot: {pivot}\n"
        f"{'Another stuck verdict will stop the run.' if count == max_loop_intercepts else 'Change strategy now to make concrete progress.'}\n"
        "</loop-steer>"
    )
    return LoopBreak(
        tool_name="LoopGuard",
        consecutive_intercepts=count,
        should_stop=False,
        notice=notice,
        strategy_note=strategy_note,
    )
