"""Tiered, peelable Loop Guard (Rule -> State -> LLM) for runtime doom-loop control (ADR 0002)."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
from collections import Counter, deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any, Literal

from penna.config.defaults import float_constant, int_constant
from penna.tools.files import READ_DEDUP_PREFIX

_SEARCH_TOOLS = frozenset({"Grep", "Glob"})
_READ_LIKE_TOOLS = frozenset({"Read", "Grep", "Glob"})
_DEDUP_PREFIX = READ_DEDUP_PREFIX
_DEDUP_LINES_RE = re.compile(r"\blines\s+(\d+)-(\d+)\b")
_NUMBERED_LINE_RE = re.compile(r"^\s*(\d+)\t")
_FENCED_JSON_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL | re.IGNORECASE)

_LLM_JUDGE_SYSTEM_PROMPT = (
    "You are a concise loop detector for an autonomous coding agent. "
    "Decide whether the recent tool steps show the agent is stuck in a semantic or repetitive loop "
    "without meaningful progress toward the user's goal. "
    'Respond with STRICT JSON ONLY: '
    '{"stuck": true|false, "confidence": 0.0-1.0, "reason": "short explanation", "suggested_pivot": "concrete next action"}'
)


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()


def _norm_path(path: str) -> str:
    cleaned = path.strip().replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return os.path.normcase(cleaned.rstrip("/"))


def _norm_pattern(pattern: object) -> str:
    return " ".join(str(pattern or "").strip().split())


def _summarize_output(text: str, limit: int) -> str:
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


def _brief_args(args: Mapping[str, Any], limit: int = 80) -> str:
    parts: list[str] = []
    for k in sorted(args):
        val = args[k]
        sval = str(val)
        if len(sval) > 36:
            sval = sval[:33] + "..."
        parts.append(f"{k}={sval}")
    text = ", ".join(parts)
    return text if len(text) <= limit else text[: limit - 3] + "..."


def _extract_read_interval(args: Mapping[str, Any], output_text: str) -> tuple[int, int]:
    """Derive the inclusive 1-based line interval covered by a Read call."""
    offset = max(1, int(args.get("offset") or 1))
    limit = max(1, int(args.get("limit") or 2000))
    if output_text.startswith(_DEDUP_PREFIX):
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


def _interval_overlap_ratio(interval: tuple[int, int], existing: Sequence[tuple[int, int]]) -> float:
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


def _merge_interval(existing: Sequence[tuple[int, int]], interval: tuple[int, int]) -> list[tuple[int, int]]:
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
    def from_guards(cls, guards: Mapping[str, Any] | None) -> LoopGuardConfig:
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
    tool_name: str
    normalized_args: str
    args_hash: str
    result_hash: str
    step: int
    summary: str
    target_path: str


@dataclass(frozen=True, slots=True)
class StepDigest:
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
    tool_name: str
    repeat_count: int
    steps: tuple[int, ...]
    cached_summary: str
    message: str
    kind: str = "identical_repeat"
    tier: str = "rule"


@dataclass(frozen=True, slots=True)
class LoopBreak:
    tool_name: str
    consecutive_intercepts: int
    should_stop: bool
    notice: str
    strategy_note: str


@dataclass(frozen=True, slots=True)
class PermissionDenialAction:
    action: Literal["none", "escalate_ask", "stop"]
    notice: str = ""


@dataclass(frozen=True, slots=True)
class CompactionBreak:
    consecutive_compactions: int
    should_stop: bool
    notice: str
    convergence_note: str


def build_llm_judge_prompt(
    goal: str,
    recent_steps: Sequence[StepDigest | Mapping[str, Any]],
) -> list[dict[str, str]]:
    """Build a compact (~500 token) system+user message pair for the Tier 3 semantic loop judge."""
    clean_goal = _summarize_output(goal or "(unspecified goal)", 280)
    tail = list(recent_steps)[-10:]
    rows = ["step | tool(args) | status | digest | progress"]
    for idx, item in enumerate(tail, start=1):
        if isinstance(item, StepDigest):
            step = item.step
            call_str = f"{item.tool_name}({item.args_brief})"
            status = item.status
            digest = _summarize_output(item.digest, 90) or "(empty)"
            progress = "novel" if item.novel else ("redundant" if item.redundant else "unchanged")
        else:
            step = int(item.get("step", idx))
            tool_name = str(item.get("tool_name") or item.get("tool") or "unknown")
            args_brief = str(item.get("args_brief") or item.get("args") or "")
            if len(args_brief) > 80:
                args_brief = args_brief[:77] + "..."
            call_str = f"{tool_name}({args_brief})"
            status = str(item.get("status") or "ok")
            digest = _summarize_output(str(item.get("digest") or ""), 90) or "(empty)"
            if "progress" in item:
                progress = str(item["progress"])
            elif item.get("novel"):
                progress = "novel"
            elif item.get("redundant"):
                progress = "redundant"
            else:
                progress = "unchanged"
        rows.append(f"{step} | {call_str} | {status} | {digest} | {progress}")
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


@dataclass(frozen=True)
class _ErrorRecord:
    tool_name: str
    args_hash: str
    error_hash: str
    step: int
    summary: str


class LoopGuard:
    """Tiered, peelable Stuck Detector combining Rule (Tier 1), State (Tier 2), and LLM (Tier 3) layers."""

    def __init__(
        self,
        config: LoopGuardConfig | None = None,
        *,
        window_size: int | None = None,
        max_identical_calls: int | None = None,
        max_compactions_without_progress: int | None = None,
        cache_summary_chars: int | None = None,
        max_loop_intercepts: int | None = None,
        rules: bool | None = None,
        state: bool | None = None,
        llm: bool | None = None,
    ) -> None:
        base = config if config is not None else LoopGuardConfig()
        overrides: dict[str, Any] = {}
        if rules is not None:
            overrides["rules"] = bool(rules)
        if state is not None:
            overrides["state"] = bool(state)
        if llm is not None:
            overrides["llm"] = bool(llm)
        if window_size is not None:
            overrides["window_size"] = window_size
        if max_identical_calls is not None:
            overrides["max_identical_calls"] = max_identical_calls
        if max_compactions_without_progress is not None:
            overrides["max_compactions_without_progress"] = max_compactions_without_progress
        if cache_summary_chars is not None:
            overrides["cache_summary_chars"] = cache_summary_chars
        if max_loop_intercepts is not None:
            overrides["max_loop_intercepts"] = max_loop_intercepts
        self.config: LoopGuardConfig = replace(base, **overrides) if overrides else base

        self.window_size = max(
            1,
            int(int_constant("LOOP_GUARD_WINDOW_SIZE") if self.config.window_size is None else self.config.window_size),
        )
        self._window: deque[ToolCallFingerprint] = deque(maxlen=self.window_size)
        self._error_window: deque[_ErrorRecord] = deque(maxlen=self.window_size)
        self._seen_fingerprints: set[tuple[str, str, str]] = set()
        # (tool_name, args_hash) -> (initial_result_hash, initial_summary, norm_target_path)
        self._canonical_read_cache: dict[tuple[str, str], tuple[str, str, str]] = {}
        self._last_norm: tuple[str, dict[str, Any], str, str] | None = None

        # Tier 2 state ledger
        self._read_intervals: dict[str, list[tuple[int, int]]] = {}
        self._search_seen: dict[tuple[str, str, str], str] = {}
        self._state_window: deque[StepDigest] = deque(maxlen=self.state_window_size)

        # Tier 3 & cross-turn progress tracking
        self._recent_steps: deque[StepDigest] = deque(maxlen=16)
        self._step: int = 0
        self._progress_since_compaction: bool = False
        self._novel_calls_since_compaction: int = 0
        self._consecutive_compactions_without_progress: int = 0
        self._consecutive_intercepts: int = 0
        self._consecutive_novel_calls: int = 0
        self._turn_had_progress: bool = False
        self._turns_without_progress: int = 0
        self._turns_since_llm_judge: int = 0
        self._has_run_llm_judge: bool = False

        self.consecutive_classifier_denials: int = 0
        self.consecutive_format_errors: int = 0

    def update_toggles(self, guards: Mapping[str, Any] | None) -> None:
        """Refresh the 3 peelable layer toggles from live runtime config."""
        if not guards:
            return
        self.config = replace(
            self.config,
            rules=bool(guards.get("loop_guard_rules", self.config.rules)),
            state=bool(guards.get("loop_guard_state", self.config.state)),
            llm=bool(guards.get("loop_guard_llm", self.config.llm)),
        )

    def _int_limit(self, explicit: int | None, constant_name: str, floor: int) -> int:
        return max(floor, int(int_constant(constant_name) if explicit is None else explicit))

    def _float_limit(self, explicit: float | None, constant_name: str, floor: float) -> float:
        return max(floor, float(float_constant(constant_name) if explicit is None else explicit))

    @property
    def max_identical_calls(self) -> int:
        return self._int_limit(self.config.max_identical_calls, "MAX_IDENTICAL_TOOL_CALLS", 1)

    @property
    def max_compactions_without_progress(self) -> int:
        return self._int_limit(
            self.config.max_compactions_without_progress,
            "MAX_CONSECUTIVE_COMPACTIONS_WITHOUT_PROGRESS",
            1,
        )

    @property
    def cache_summary_chars(self) -> int:
        return self._int_limit(self.config.cache_summary_chars, "LOOP_GUARD_CACHE_SUMMARY_CHARS", 50)

    @property
    def max_loop_intercepts(self) -> int:
        return self._int_limit(self.config.max_loop_intercepts, "MAX_LOOP_INTERCEPTS", 1)

    @property
    def max_cycle_period(self) -> int:
        return self._int_limit(self.config.max_cycle_period, "LOOP_GUARD_MAX_CYCLE_PERIOD", 2)

    @property
    def read_overlap_ratio(self) -> float:
        return self._float_limit(self.config.read_overlap_ratio, "LOOP_GUARD_READ_OVERLAP_RATIO", 0.1)

    @property
    def state_window_size(self) -> int:
        return self._int_limit(self.config.state_window, "LOOP_GUARD_STATE_WINDOW", 3)

    @property
    def state_repeat_threshold(self) -> int:
        return self._int_limit(self.config.state_repeat_threshold, "LOOP_GUARD_STATE_REPEAT_THRESHOLD", 2)

    @property
    def state_density_window(self) -> int:
        return self._int_limit(self.config.state_density_window, "LOOP_GUARD_STATE_DENSITY_WINDOW", 2)

    @property
    def state_density_ratio(self) -> float:
        return self._float_limit(self.config.state_density_ratio, "LOOP_GUARD_STATE_DENSITY_RATIO", 0.1)

    @property
    def llm_min_confidence(self) -> float:
        return self._float_limit(self.config.llm_min_confidence, "LOOP_GUARD_LLM_MIN_CONFIDENCE", 0.0)

    @property
    def llm_timeout_s(self) -> float:
        return self._float_limit(self.config.llm_timeout_s, "LOOP_GUARD_LLM_TIMEOUT_S", 1.0)

    @property
    def turns_without_progress(self) -> int:
        return self._turns_without_progress

    @property
    def recent_steps(self) -> tuple[StepDigest, ...]:
        return tuple(self._recent_steps)

    @property
    def read_intervals(self) -> dict[str, list[tuple[int, int]]]:
        return {k: list(v) for k, v in self._read_intervals.items()}

    @staticmethod
    def normalize_args(args: dict[str, Any], tool_name: str = "") -> str:
        canonical = dict(args)
        if tool_name == "Read":
            if "file_path" in canonical and isinstance(canonical["file_path"], str):
                canonical["file_path"] = _norm_path(canonical["file_path"])
            canonical["offset"] = int(canonical.get("offset") or 1)
            canonical["limit"] = int(canonical.get("limit") or 2000)
        elif tool_name in _SEARCH_TOOLS and isinstance(canonical.get("path"), str):
            canonical["path"] = _norm_path(canonical["path"])
        return json.dumps(canonical, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)

    def _norm_and_hash(self, tool_name: str, args: dict[str, Any]) -> tuple[str, str]:
        cached = self._last_norm
        if cached is not None and cached[0] == tool_name and cached[1] == args:
            return cached[2], cached[3]
        norm = self.normalize_args(args, tool_name)
        args_hash = _sha256(norm)
        if all(type(v) in (str, int, float, bool, type(None)) for v in args.values()):
            self._last_norm = (tool_name, dict(args), norm, args_hash)
        return norm, args_hash

    # ---- Tier 1: Deterministic rule checks -------------------------------------------------------

    def check_before_call(self, tool_name: str, args: dict[str, Any]) -> LoopIntercept | None:
        """Pure speculative Tier 1 check for identical repeats, repeated errors, and k=2..6 cycles."""
        if not self.config.rules:
            return None
        norm, args_hash = self._norm_and_hash(tool_name, args)

        # 1. Exact repeat in sliding window (using canonicalized Read dedup hashes)
        matches = [fp for fp in self._window if fp.tool_name == tool_name and fp.args_hash == args_hash]
        if len(matches) >= self.max_identical_calls:
            latest_result = matches[-1].result_hash
            same_result = [fp for fp in matches if fp.result_hash == latest_result]
            if len(same_result) >= self.max_identical_calls:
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

        # 2. Repeated identical error streak
        err_matches = [er for er in self._error_window if er.tool_name == tool_name and er.args_hash == args_hash]
        if len(err_matches) >= self.max_identical_calls:
            latest_err = err_matches[-1].error_hash
            same_err = [er for er in err_matches if er.error_hash == latest_err]
            if len(same_err) >= self.max_identical_calls:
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

        # 3. Generalized suffix cycle detection across periods k = 2..max_cycle_period (default 6)
        return self._check_suffix_cycle(tool_name, args_hash)

    def _check_suffix_cycle(self, tool_name: str, args_hash: str) -> LoopIntercept | None:
        """Detect exact suffix cycles of period k=2..6: tail[-2k:-k] == tail[-k:] and incoming == tail[-k]."""
        window = list(self._window)
        n = len(window)
        max_k = min(self.max_cycle_period, n // 2)
        for k in range(2, max_k + 1):
            tail = window[-2 * k :]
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

    def record_permission_denial(
        self,
        tool_name: str,
        source: str,
        *,
        is_interactive_lead: bool,
    ) -> PermissionDenialAction:
        """Count consecutive classifier/hook denials regardless of arguments; escalate or stop at 3."""
        if not self.config.rules or source not in ("classifier", "hook"):
            return PermissionDenialAction("none")
        self.consecutive_classifier_denials += 1
        count = self.consecutive_classifier_denials
        self._recent_steps.append(
            StepDigest(
                step=self._step + 1,
                tool_name=tool_name,
                args_brief=f"denied:{source}",
                status="denied",
                digest=f"permission denied by {source} ({count} consecutive)",
                novel=False,
                redundant=True,
                mutates=False,
                target_path="",
                search_key=None,
                result_hash="",
            )
        )
        if count < 3:
            return PermissionDenialAction("none")
        if is_interactive_lead and source == "classifier":
            self.consecutive_classifier_denials = 0
            notice = (
                f"分類器連續拒絕了 {count} 次工具呼叫（最新：{tool_name}），"
                "改由使用者手動決定是否允許或拒絕。"
            )
            return PermissionDenialAction("escalate_ask", notice=notice)
        who = "before_tool hook" if source == "hook" else "分類器"
        notice = (
            f"{who} 連續拒絕了 {count} 次工具呼叫（最後一次：{tool_name}），"
            "已停止執行以避免空轉；請調整權限設定、hook 或指示下一步。"
        )
        return PermissionDenialAction("stop", notice=notice)

    def record_allowed(self) -> None:
        """Reset consecutive classifier/hook denial streak once any tool call is allowed."""
        self.consecutive_classifier_denials = 0

    def record_format_error(self, tool_name: str, reason: str) -> LoopBreak | None:
        """Count consecutive argument parse/schema/validate_args errors regardless of payload."""
        if not self.config.rules:
            return None
        self.consecutive_format_errors += 1
        count = self.consecutive_format_errors
        self._recent_steps.append(
            StepDigest(
                step=self._step + 1,
                tool_name=tool_name,
                args_brief="format_error",
                status="format_error",
                digest=_summarize_output(reason, 120),
                novel=False,
                redundant=True,
                mutates=False,
                target_path="",
                search_key=None,
                result_hash="",
            )
        )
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
            return LoopBreak(
                tool_name=tool_name,
                consecutive_intercepts=count,
                should_stop=False,
                notice=notice,
                strategy_note=strategy_note,
            )
        notice = (
            f"工具呼叫連續 {count} 次發生參數解析／驗證失敗（最後一次：{tool_name}），"
            "已停止執行以避免空轉；請調整指示或參數後再試。"
        )
        return LoopBreak(
            tool_name=tool_name,
            consecutive_intercepts=count,
            should_stop=True,
            notice=notice,
            strategy_note="",
        )

    def reset_format_errors(self) -> None:
        """Reset consecutive format/validation error streak once a call passes parse + schema + validate_args."""
        self.consecutive_format_errors = 0

    # ---- Tier 2: State-layer read/search saturation ----------------------------------------------

    def check_state_saturation(self) -> LoopIntercept | None:
        """Evaluate Tier 2 range-aware interleaved read/search saturation in the sliding window."""
        if not self.config.state or not self._state_window:
            return None
        recent = list(self._state_window)[-self.state_window_size :]
        threshold = self.state_repeat_threshold

        # 1. Non-adjacent redundant reads for the same file_path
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
                    tool_name="Read",
                    repeat_count=len(hits),
                    steps=steps,
                    cached_summary=hits[-1].digest,
                    message=message,
                    kind="state_read_saturation",
                    tier="state",
                )

        # 2. Repeated Grep/Glob on the same (tool, target_path, normalized_pattern)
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
                    tool_name=tool_name,
                    repeat_count=len(hits),
                    steps=steps,
                    cached_summary=hits[-1].digest,
                    message=message,
                    kind="state_search_saturation",
                    tier="state",
                )

        # 3. Read-only saturation density across the last D calls
        density_win = self.state_density_window
        if len(recent) >= density_win:
            tail = recent[-density_win:]
            if all(d.tool_name in _READ_LIKE_TOOLS for d in tail):
                redundant_steps = [d for d in tail if d.redundant]
                ratio = len(redundant_steps) / len(tail)
                if ratio >= self.state_density_ratio:
                    counts = Counter(d.tool_name for d in redundant_steps)
                    dominant = counts.most_common(1)[0][0] if counts else tail[-1].tool_name
                    steps = tuple(d.step for d in redundant_steps)
                    message = (
                        f"Last {len(tail)} calls were all read-only and {len(redundant_steps)}/{len(tail)} "
                        f"({ratio:.0%}) were redundant reads or unchanged repeated searches."
                    )
                    return LoopIntercept(
                        tool_name=dominant,
                        repeat_count=len(redundant_steps),
                        steps=steps,
                        cached_summary=tail[-1].digest,
                        message=message,
                        kind="state_readonly_density",
                        tier="state",
                    )
        return None

    def consume_state_steer(self) -> LoopBreak | None:
        """Check Tier 2 saturation and consume the burst window so the model gets a chance to pivot."""
        intercept = self.check_state_saturation()
        if intercept is None:
            return None
        # Watermark the saturation window while keeping _read_intervals and _search_seen intact
        # so any subsequent overlapping read or repeated search still registers as redundant.
        self._state_window.clear()
        return self.record_intercept(intercept)

    # ---- Intercept & verdict escalation ----------------------------------------------------------

    def record_intercept(self, intercept: LoopIntercept) -> LoopBreak:
        """Count an intercepted/steered loop strike; past max_loop_intercepts escalate to doom_loop."""
        self._consecutive_intercepts += 1
        self._consecutive_novel_calls = 0
        count = self._consecutive_intercepts
        name = intercept.tool_name
        self._recent_steps.append(
            StepDigest(
                step=self._step + 1,
                tool_name=name,
                args_brief=intercept.kind,
                status="intercepted",
                digest=_summarize_output(intercept.message, 120),
                novel=False,
                redundant=True,
                mutates=False,
                target_path="",
                search_key=None,
                result_hash="",
            )
        )
        if count > self.max_loop_intercepts:
            notice = (
                f"工具 {name} 連續 {count} 次觸發迴圈守衛且沒有任何進展（loop guard / {intercept.tier}），"
                "已停止執行以避免空轉；請指示下一步或調整做法。"
            )
            return LoopBreak(
                tool_name=name,
                consecutive_intercepts=count,
                should_stop=True,
                notice=notice,
                strategy_note="",
            )
        if intercept.tier == "state":
            notice = f"偵測到交錯重讀／重複搜尋飽和（狀態層第 {count} 次引導），要求模型換方法或直接彙整。"
            strategy_note = (
                f'<loop-steer source="state_guard" kind="{intercept.kind}">\n'
                f"{intercept.message}\n"
                "Stop re-reading the same ranges or repeating the same searches. "
                "Synthesize the evidence you already have, inspect a new file/line range, edit code, or report the blocker.\n"
                f"Another saturation burst {'will stop the run' if count == self.max_loop_intercepts else 'moves toward a hard stop'}.\n"
                "</loop-steer>"
            )
            return LoopBreak(
                tool_name=name,
                consecutive_intercepts=count,
                should_stop=False,
                notice=notice,
                strategy_note=strategy_note,
            )
        notice = f"已攔截 {name} 的重複呼叫（連續第 {count} 次），要求模型換方法。"
        strategy_note = (
            "<loop-guard-strategy>\n"
            f"Switch strategy now: you have repeated {name} with identical arguments and output. "
            "Use the cached result, try a different tool or different arguments, or report the blocker. "
            f"Another identical repeat {'will stop the run' if count == self.max_loop_intercepts else 'moves toward a hard stop'}.\n"
            "</loop-guard-strategy>"
        )
        return LoopBreak(
            tool_name=name,
            consecutive_intercepts=count,
            should_stop=False,
            notice=notice,
            strategy_note=strategy_note,
        )

    def record_circuit_open(self, tool_name: str, failures: int) -> LoopBreak:
        """Escalate repeated [circuit_open] hits so failing calls never spin for dozens of turns."""
        self._consecutive_intercepts += 1
        self._consecutive_novel_calls = 0
        count = self._consecutive_intercepts
        self._recent_steps.append(
            StepDigest(
                step=self._step + 1,
                tool_name=tool_name,
                args_brief="circuit_open",
                status="intercepted",
                digest=f"circuit_open after {failures} consecutive failures",
                novel=False,
                redundant=True,
                mutates=False,
                target_path="",
                search_key=None,
                result_hash="",
            )
        )
        if count > self.max_loop_intercepts:
            notice = (
                f"工具 {tool_name} 同一失敗呼叫連續觸發斷路器 {count} 次（累計失敗 {failures} 次），"
                "已停止執行以避免空轉；請指示下一步或調整做法。"
            )
            return LoopBreak(
                tool_name=tool_name,
                consecutive_intercepts=count,
                should_stop=True,
                notice=notice,
                strategy_note="",
            )
        notice = f"工具 {tool_name} 的相同失敗呼叫已觸發斷路器（第 {count} 次攔截）。"
        strategy_note = (
            "<loop-guard-strategy>\n"
            f"The identical {tool_name} call failed {failures} times and was blocked by the failure circuit. "
            "Do NOT repeat the same command or arguments. Inspect the error, change your approach, or report the blocker. "
            f"Repeating it again {'will halt the run' if count == self.max_loop_intercepts else 'moves toward halting the run'}.\n"
            "</loop-guard-strategy>"
        )
        return LoopBreak(
            tool_name=tool_name,
            consecutive_intercepts=count,
            should_stop=False,
            notice=notice,
            strategy_note=strategy_note,
        )

    # ---- Tier 3: Semantic LLM judge helpers ------------------------------------------------------

    def on_turn_completed(self) -> int:
        """Update cross-turn stagnation counters after a tool turn finishes."""
        if self._turn_had_progress:
            self._turns_without_progress = 0
            self._turns_since_llm_judge = 0
            self._has_run_llm_judge = False
        else:
            self._turns_without_progress += 1
            self._turns_since_llm_judge += 1
        self._turn_had_progress = False
        return self._turns_without_progress

    def should_run_llm_judge(self, *, single_slot: bool) -> bool:
        """Check whether Tier 3 should fire on the current turn."""
        if not self.config.llm:
            return False
        lower_layers_enabled = bool(self.config.rules or self.config.state)
        since_last = self._turns_since_llm_judge if self._has_run_llm_judge else None
        return should_run_llm_judge(
            self._turns_without_progress,
            single_slot=single_slot,
            lower_layers_enabled=lower_layers_enabled,
            turns_since_last_judge=since_last,
            multi_slot_interval=self.config.llm_multi_slot_interval,
            single_slot_interval=self.config.llm_single_slot_interval,
        )

    def build_llm_judge_prompt(self, goal: str) -> list[dict[str, str]]:
        return build_llm_judge_prompt(goal, list(self._recent_steps))

    def record_llm_judge_run(self) -> None:
        self._has_run_llm_judge = True
        self._turns_since_llm_judge = 0

    def record_llm_verdict(self, verdict: LoopJudgeVerdict) -> LoopBreak | None:
        """Apply a validated Tier 3 verdict, returning a steer or hard-stop LoopBreak when stuck."""
        if not verdict.stuck or verdict.confidence < self.llm_min_confidence:
            return None
        self._consecutive_intercepts += 1
        self._consecutive_novel_calls = 0
        count = self._consecutive_intercepts
        reason = verdict.reason or "Recent steps are not advancing toward the goal."
        pivot = verdict.suggested_pivot or "Summarize what you have learned and try a materially different approach."
        if count > self.max_loop_intercepts:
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
            f"{'Another stuck verdict will stop the run.' if count == self.max_loop_intercepts else 'Change strategy now to make concrete progress.'}\n"
            "</loop-steer>"
        )
        return LoopBreak(
            tool_name="LoopGuard",
            consecutive_intercepts=count,
            should_stop=False,
            notice=notice,
            strategy_note=strategy_note,
        )

    # ---- Recording tool outcomes -----------------------------------------------------------------

    def _record_error_call(
        self,
        tool_name: str,
        args: dict[str, Any],
        output_text: str,
        *,
        args_hash: str,
        summary: str,
        norm_target: str,
        mutates: bool,
    ) -> None:
        error_hash = _sha256(output_text)
        self._consecutive_novel_calls = 0
        self._error_window.append(
            _ErrorRecord(
                tool_name=tool_name,
                args_hash=args_hash,
                error_hash=error_hash,
                step=self._step,
                summary=summary,
            )
        )
        self._recent_steps.append(
            StepDigest(
                step=self._step,
                tool_name=tool_name,
                args_brief=_brief_args(args),
                status="error",
                digest=summary,
                novel=False,
                redundant=True,
                mutates=mutates,
                target_path=norm_target,
                search_key=None,
                result_hash=error_hash,
            )
        )

    def _resolve_call_hash_and_dedup(
        self,
        tool_name: str,
        norm: str,
        args_hash: str,
        output_text: str,
        summary: str,
        norm_target: str,
    ) -> tuple[str, str, bool]:
        # Canonical Read dedup stub hash stability: reuse initial body hash instead of hashing the stub
        is_dedup_stub = tool_name == "Read" and output_text.startswith(_DEDUP_PREFIX)
        cache_key = (tool_name, args_hash)
        if is_dedup_stub:
            cached = self._canonical_read_cache.get(cache_key)
            if cached is not None:
                return cached[0], cached[1], True
            return _sha256(f"dedup:{norm}"), summary, True
        result_hash = _sha256(output_text)
        if tool_name == "Read":
            self._canonical_read_cache[cache_key] = (result_hash, summary, norm_target)
        return result_hash, summary, False

    def _classify_redundancy(
        self,
        tool_name: str,
        args: dict[str, Any],
        output_text: str,
        *,
        norm_target: str,
        result_hash: str,
        is_dedup_stub: bool,
    ) -> tuple[tuple[str, str, str] | None, bool, bool | None]:
        # Tier 2 range-aware Read ledger & search key classification
        if tool_name == "Read" and norm_target:
            interval = _extract_read_interval(args, output_text)
            existing = self._read_intervals.get(norm_target, [])
            if is_dedup_stub:
                return None, True, False
            overlap = _interval_overlap_ratio(interval, existing)
            is_redundant = overlap >= self.read_overlap_ratio
            self._read_intervals[norm_target] = _merge_interval(existing, interval)
            return None, is_redundant, not is_redundant
        if tool_name in _SEARCH_TOOLS:
            search_key = (tool_name, norm_target, _norm_pattern(args.get("pattern")))
            prev_hash = self._search_seen.get(search_key)
            is_redundant = prev_hash is not None and prev_hash == result_hash
            self._search_seen[search_key] = result_hash
            return search_key, is_redundant, None
        return None, is_dedup_stub, None

    def _is_call_novel(
        self,
        tool_name: str,
        args_hash: str,
        result_hash: str,
        *,
        is_dedup_stub: bool,
        is_redundant: bool,
        read_is_novel: bool | None,
    ) -> bool:
        seen_key = (tool_name, args_hash, result_hash)
        if read_is_novel is not None and self.config.state:
            is_novel = read_is_novel
        elif self.config.state and is_redundant:
            is_novel = False
        else:
            is_novel = (not is_dedup_stub) and (seen_key not in self._seen_fingerprints)
        if not is_dedup_stub:
            self._seen_fingerprints.add(seen_key)
        return is_novel

    def _update_progress_counters(
        self,
        tool_name: str,
        target_path: str,
        *,
        mutation_progress: bool,
        is_novel: bool,
        mutates: bool,
    ) -> None:
        if mutation_progress:
            self._consecutive_intercepts = 0
            self._consecutive_novel_calls = 0
            self._turn_had_progress = True
            self._progress_since_compaction = True
            self._consecutive_compactions_without_progress = 0
            self._invalidate_on_mutation(tool_name, target_path)
        elif is_novel and not mutates:
            self._turn_had_progress = True
            self._novel_calls_since_compaction += 1
            if self.config.state:
                self._consecutive_novel_calls += 1
                if self._consecutive_novel_calls >= 2:
                    self._consecutive_intercepts = max(0, self._consecutive_intercepts - 1)
                    self._consecutive_novel_calls = 0
            else:
                self._consecutive_intercepts = 0
        else:
            self._consecutive_novel_calls = 0

    def record_call(
        self,
        tool_name: str,
        args: dict[str, Any],
        output_text: str,
        *,
        is_error: bool = False,
        mutates: bool = False,
    ) -> None:
        """Record a completed tool call across Rule, State, and LLM history ledgers."""
        self.consecutive_classifier_denials = 0
        self.consecutive_format_errors = 0
        self._step += 1
        norm, args_hash = self._norm_and_hash(tool_name, args)
        target_path = str(args.get("file_path") or args.get("path") or "").strip()
        norm_target = _norm_path(target_path) if target_path else ""
        summary = _summarize_output(output_text, self.cache_summary_chars)

        if is_error:
            self._record_error_call(
                tool_name, args, output_text,
                args_hash=args_hash, summary=summary, norm_target=norm_target, mutates=mutates,
            )
            return

        result_hash, summary, is_dedup_stub = self._resolve_call_hash_and_dedup(
            tool_name, norm, args_hash, output_text, summary, norm_target
        )
        search_key, is_redundant, read_is_novel = self._classify_redundancy(
            tool_name, args, output_text,
            norm_target=norm_target, result_hash=result_hash, is_dedup_stub=is_dedup_stub,
        )
        is_novel = self._is_call_novel(
            tool_name, args_hash, result_hash,
            is_dedup_stub=is_dedup_stub, is_redundant=is_redundant, read_is_novel=read_is_novel,
        )
        in_window_repeat = any(
            fp.tool_name == tool_name and fp.args_hash == args_hash and fp.result_hash == result_hash
            for fp in self._window
        )
        if not is_redundant and in_window_repeat and tool_name in _READ_LIKE_TOOLS:
            is_redundant = True

        mutation_progress = mutates and not in_window_repeat
        self._update_progress_counters(
            tool_name, target_path,
            mutation_progress=mutation_progress, is_novel=is_novel, mutates=mutates,
        )
        self._window.append(ToolCallFingerprint(
            tool_name=tool_name, normalized_args=norm, args_hash=args_hash,
            result_hash=result_hash, step=self._step, summary=summary, target_path=target_path,
        ))
        digest = StepDigest(
            step=self._step, tool_name=tool_name, args_brief=_brief_args(args), status="ok",
            digest=summary, novel=bool(is_novel or mutation_progress), redundant=is_redundant,
            mutates=mutates, target_path=norm_target, search_key=search_key, result_hash=result_hash,
        )
        self._recent_steps.append(digest)
        if not mutation_progress:
            self._append_state_digest(digest)

    def record_outcome(
        self,
        tool_name: str,
        args: dict[str, Any],
        output_text: str,
        *,
        is_error: bool = False,
        mutates: bool = False,
    ) -> None:
        """Alias for `record_call` matching ADR 0002 terminology."""
        self.record_call(tool_name, args, output_text, is_error=is_error, mutates=mutates)

    def record_error(self, tool_name: str, args: dict[str, Any], error_text: str) -> None:
        """Record a failed tool call for Tier 1 error-streak and Tier 3 stagnation tracking."""
        self.record_call(tool_name, args, error_text, is_error=True, mutates=False)

    def _append_state_digest(self, digest: StepDigest) -> None:
        max_len = self.state_window_size
        if self._state_window.maxlen != max_len:
            self._state_window = deque(self._state_window, maxlen=max_len)
        self._state_window.append(digest)

    # ---- Invalidation & compaction ---------------------------------------------------------------

    def invalidate_on_compaction(self, kind: str) -> None:
        """Drop compacted-away read/search fingerprints and intervals so post-compaction re-reads succeed."""
        self._read_intervals.clear()
        self._canonical_read_cache.clear()
        self._search_seen.clear()
        self._state_window.clear()
        if kind == "summary":
            self._window.clear()
            self._seen_fingerprints.clear()
            self._error_window.clear()
            return
        kept = [fp for fp in self._window if fp.tool_name not in _READ_LIKE_TOOLS]
        self._window = deque(kept, maxlen=self.window_size)
        self._seen_fingerprints = {
            item for item in self._seen_fingerprints if item[0] not in _READ_LIKE_TOOLS
        }

    def _invalidate_on_mutation(self, tool_name: str, target_path: str) -> None:
        self._error_window.clear()
        self._search_seen.clear()
        self._state_window.clear()
        if target_path and tool_name != "Bash":
            norm_target = _norm_path(target_path)
            self._read_intervals.pop(norm_target, None)
            self._canonical_read_cache = {
                k: v for k, v in self._canonical_read_cache.items() if v[2] != norm_target
            }
            kept = [
                fp for fp in self._window
                if not (
                    (fp.tool_name in _READ_LIKE_TOOLS and (
                        not fp.target_path or _norm_path(fp.target_path) == norm_target
                    ))
                    or fp.tool_name in _SEARCH_TOOLS
                    or fp.tool_name == "Bash"
                )
            ]
        elif tool_name == "Bash":
            self._read_intervals.clear()
            self._canonical_read_cache.clear()
            kept = [fp for fp in self._window if fp.tool_name not in _READ_LIKE_TOOLS]
        else:
            self._read_intervals.clear()
            self._canonical_read_cache.clear()
            kept = []
        self._window = deque(kept, maxlen=self.window_size)

    def record_compaction(self, kind: str, tokens_before: int, tokens_after: int) -> CompactionBreak | None:
        """Invalidate compacted read state and detect zero-progress summary thrashing (without mutation bias)."""
        self.invalidate_on_compaction(kind)
        if kind == "clear":
            return None
        ineffective = tokens_before > 0 and tokens_after >= tokens_before
        has_progress = self._progress_since_compaction or self._novel_calls_since_compaction > 0
        self._progress_since_compaction = False
        self._novel_calls_since_compaction = 0
        if has_progress and not ineffective:
            self._consecutive_compactions_without_progress = 0
            return None
        self._consecutive_compactions_without_progress += 1
        excess = self._consecutive_compactions_without_progress - self.max_compactions_without_progress
        if excess <= 0:
            return None
        count = self._consecutive_compactions_without_progress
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
        return CompactionBreak(
            consecutive_compactions=count,
            should_stop=should_stop,
            notice=notice,
            convergence_note=convergence_note,
        )

    def reset_progress_on_steering(self) -> None:
        """Reset stuck state when the user injects steering input or approves continuing past doom_loop."""
        self._window.clear()
        self._error_window.clear()
        self._seen_fingerprints.clear()
        self._canonical_read_cache.clear()
        self._read_intervals.clear()
        self._search_seen.clear()
        self._state_window.clear()
        self._recent_steps.clear()
        self._consecutive_intercepts = 0
        self._consecutive_novel_calls = 0
        self._consecutive_compactions_without_progress = 0
        self._novel_calls_since_compaction = 0
        self._progress_since_compaction = True
        self._turn_had_progress = False
        self._turns_without_progress = 0
        self._turns_since_llm_judge = 0
        self._has_run_llm_judge = False
        self.consecutive_classifier_denials = 0
        self.consecutive_format_errors = 0
