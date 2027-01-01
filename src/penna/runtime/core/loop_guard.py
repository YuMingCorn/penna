"""Tiered, peelable Loop Guard (Rule -> State -> LLM) for runtime doom-loop control (ADR 0002)."""

from __future__ import annotations

from collections import deque
from collections.abc import Mapping, Sequence
from dataclasses import replace

from penna.config.defaults import float_constant, int_constant
from penna.runtime.core.loop_guard_policy import (
    DEDUP_PREFIX,
    READ_LIKE_TOOLS,
    SEARCH_TOOLS,
    CompactionBreak,
    ErrorRecord,
    LoopBreak,
    LoopGuardConfig,
    LoopIntercept,
    LoopJudgeVerdict,
    PermissionDenialAction,
    StepDigest,
    ToolCallFingerprint,
    brief_args,
    build_circuit_open_break,
    build_compaction_break,
    build_format_error_break,
    build_intercept_break,
    build_llm_judge_prompt,
    build_llm_verdict_break,
    build_permission_denial_action,
    check_identical_repeat,
    check_repeated_error,
    check_suffix_cycle,
    evaluate_state_saturation,
    extract_read_interval,
    interval_overlap_ratio,
    merge_interval,
    norm_path,
    norm_pattern,
    normalize_tool_args,
    parse_llm_judge_verdict,
    sha256_text,
    should_run_llm_judge,
    summarize_output,
)

# Module-local aliases retained for bounded interval proof tests.
_interval_overlap_ratio = interval_overlap_ratio
_merge_interval = merge_interval

__all__ = [
    "CompactionBreak",
    "LoopBreak",
    "LoopGuard",
    "LoopGuardConfig",
    "LoopIntercept",
    "LoopJudgeVerdict",
    "PermissionDenialAction",
    "StepDigest",
    "ToolCallFingerprint",
    "build_llm_judge_prompt",
    "parse_llm_judge_verdict",
    "should_run_llm_judge",
]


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
        self.config: LoopGuardConfig = replace(
            base,
            rules=base.rules if rules is None else bool(rules),
            state=base.state if state is None else bool(state),
            llm=base.llm if llm is None else bool(llm),
            window_size=base.window_size if window_size is None else window_size,
            max_identical_calls=base.max_identical_calls if max_identical_calls is None else max_identical_calls,
            max_compactions_without_progress=(
                base.max_compactions_without_progress
                if max_compactions_without_progress is None
                else max_compactions_without_progress
            ),
            cache_summary_chars=base.cache_summary_chars if cache_summary_chars is None else cache_summary_chars,
            max_loop_intercepts=base.max_loop_intercepts if max_loop_intercepts is None else max_loop_intercepts,
        )

        self.window_size = max(
            1,
            int(int_constant("LOOP_GUARD_WINDOW_SIZE") if self.config.window_size is None else self.config.window_size),
        )
        self._window: deque[ToolCallFingerprint] = deque(maxlen=self.window_size)
        self._error_window: deque[ErrorRecord] = deque(maxlen=self.window_size)
        self._seen_fingerprints: set[tuple[str, str, str]] = set()
        # (tool_name, args_hash) -> (initial_result_hash, initial_summary, norm_target_path)
        self._canonical_read_cache: dict[tuple[str, str], tuple[str, str, str]] = {}
        self._last_norm: tuple[str, dict[str, object], str, str] | None = None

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

        self.consecutive_hook_denials: int = 0
        self.consecutive_format_errors: int = 0

    def update_toggles(self, guards: Mapping[str, object] | None) -> None:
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
    def normalize_args(args: Mapping[str, object], tool_name: str = "") -> str:
        return normalize_tool_args(args, tool_name)

    def _norm_and_hash(self, tool_name: str, args: Mapping[str, object]) -> tuple[str, str]:
        cached = self._last_norm
        if cached is not None and cached[0] == tool_name and cached[1] == args:
            return cached[2], cached[3]
        norm = self.normalize_args(args, tool_name)
        args_hash = sha256_text(norm)
        if all(type(v) in (str, int, float, bool, type(None)) for v in args.values()):
            self._last_norm = (tool_name, dict(args), norm, args_hash)
        return norm, args_hash

    # ---- Tier 1: Deterministic rule checks -------------------------------------------------------

    def check_before_call(self, tool_name: str, args: Mapping[str, object]) -> LoopIntercept | None:
        """Pure speculative Tier 1 check for identical repeats, repeated errors, and k=2..6 cycles."""
        if not self.config.rules:
            return None
        _norm, args_hash = self._norm_and_hash(tool_name, args)
        max_calls = self.max_identical_calls
        return (
            check_identical_repeat(self._window, tool_name, args_hash, max_calls)
            or check_repeated_error(self._error_window, tool_name, args_hash, max_calls)
            or check_suffix_cycle(self._window, tool_name, args_hash, self.max_cycle_period)
        )

    def _append_guard_digest(self, tool_name: str, args_brief: str, status: str, digest: str) -> None:
        self._recent_steps.append(
            StepDigest(
                step=self._step + 1, tool_name=tool_name, args_brief=args_brief, status=status,
                digest=digest, novel=False, redundant=True, mutates=False, target_path="",
                search_key=None, result_hash="",
            )
        )

    def record_permission_denial(
        self,
        tool_name: str,
        source: str,
        *,
        is_interactive_lead: bool,
    ) -> PermissionDenialAction:
        """Count consecutive hook denials regardless of arguments; stop at 3."""
        del is_interactive_lead
        if not self.config.rules or source != "hook":
            return PermissionDenialAction("none")
        self.consecutive_hook_denials += 1
        count = self.consecutive_hook_denials
        self._append_guard_digest(tool_name, f"denied:{source}", "denied", f"permission denied by {source} ({count} consecutive)")
        return build_permission_denial_action(tool_name, count)

    def record_allowed(self) -> None:
        """Reset consecutive hook denial streak once any tool call is allowed."""
        self.consecutive_hook_denials = 0

    def record_format_error(self, tool_name: str, reason: str) -> LoopBreak | None:
        """Count consecutive argument parse/schema/validate_args errors regardless of payload."""
        if not self.config.rules:
            return None
        self.consecutive_format_errors += 1
        count = self.consecutive_format_errors
        self._append_guard_digest(tool_name, "format_error", "format_error", summarize_output(reason, 120))
        return build_format_error_break(tool_name, count)

    def reset_format_errors(self) -> None:
        """Reset consecutive format/validation error streak once a call passes parse + schema + validate_args."""
        self.consecutive_format_errors = 0

    # ---- Tier 2: State-layer read/search saturation ----------------------------------------------

    def check_state_saturation(self) -> LoopIntercept | None:
        """Evaluate Tier 2 range-aware interleaved read/search saturation in the sliding window."""
        if not self.config.state or not self._state_window:
            return None
        recent = list(self._state_window)[-self.state_window_size :]
        return evaluate_state_saturation(
            recent,
            repeat_threshold=self.state_repeat_threshold,
            density_window=self.state_density_window,
            density_ratio=self.state_density_ratio,
        )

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
        self._append_guard_digest(intercept.tool_name, intercept.kind, "intercepted", summarize_output(intercept.message, 120))
        return build_intercept_break(intercept, count, self.max_loop_intercepts)

    def record_circuit_open(self, tool_name: str, failures: int) -> LoopBreak:
        """Escalate repeated [circuit_open] hits so failing calls never spin for dozens of turns."""
        self._consecutive_intercepts += 1
        self._consecutive_novel_calls = 0
        count = self._consecutive_intercepts
        self._append_guard_digest(tool_name, "circuit_open", "intercepted", f"circuit_open after {failures} consecutive failures")
        return build_circuit_open_break(tool_name, failures, count, self.max_loop_intercepts)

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

    def build_llm_judge_prompt(self, goal: str) -> list[dict[str, object]]:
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
        return build_llm_verdict_break(verdict, self._consecutive_intercepts, self.max_loop_intercepts)

    # ---- Recording tool outcomes -----------------------------------------------------------------

    def _record_error_call(
        self,
        tool_name: str,
        args: Mapping[str, object],
        output_text: str,
        *,
        args_hash: str,
        summary: str,
        norm_target: str,
        mutates: bool,
    ) -> None:
        error_hash = sha256_text(output_text)
        self._consecutive_novel_calls = 0
        self._error_window.append(
            ErrorRecord(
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
                args_brief=brief_args(args),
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
        is_dedup_stub = tool_name == "Read" and output_text.startswith(DEDUP_PREFIX)
        cache_key = (tool_name, args_hash)
        if is_dedup_stub:
            cached = self._canonical_read_cache.get(cache_key)
            if cached is not None:
                return cached[0], cached[1], True
            return sha256_text(f"dedup:{norm}"), summary, True
        result_hash = sha256_text(output_text)
        if tool_name == "Read":
            self._canonical_read_cache[cache_key] = (result_hash, summary, norm_target)
        return result_hash, summary, False

    def _classify_redundancy(
        self,
        tool_name: str,
        args: Mapping[str, object],
        output_text: str,
        *,
        norm_target: str,
        result_hash: str,
        is_dedup_stub: bool,
    ) -> tuple[tuple[str, str, str] | None, bool, bool | None]:
        # Tier 2 range-aware Read ledger & search key classification
        if tool_name == "Read" and norm_target:
            interval = extract_read_interval(args, output_text)
            existing = self._read_intervals.get(norm_target, [])
            if is_dedup_stub:
                return None, True, False
            overlap = interval_overlap_ratio(interval, existing)
            is_redundant = overlap >= self.read_overlap_ratio
            self._read_intervals[norm_target] = merge_interval(existing, interval)
            return None, is_redundant, not is_redundant
        if tool_name in SEARCH_TOOLS:
            search_key = (tool_name, norm_target, norm_pattern(args.get("pattern")))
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
        args: Mapping[str, object],
        output_text: str,
        *,
        is_error: bool = False,
        mutates: bool = False,
    ) -> None:
        """Record a completed tool call across Rule, State, and LLM history ledgers."""
        self.consecutive_hook_denials = 0
        self.consecutive_format_errors = 0
        self._step += 1
        norm, args_hash = self._norm_and_hash(tool_name, args)
        target_path = str(args.get("file_path") or args.get("path") or "").strip()
        norm_target = norm_path(target_path) if target_path else ""
        summary = summarize_output(output_text, self.cache_summary_chars)

        if is_error:
            self._record_error_call(
                tool_name,
                args,
                output_text,
                args_hash=args_hash,
                summary=summary,
                norm_target=norm_target,
                mutates=mutates,
            )
            return

        result_hash, summary, is_dedup_stub = self._resolve_call_hash_and_dedup(
            tool_name, norm, args_hash, output_text, summary, norm_target
        )
        search_key, is_redundant, read_is_novel = self._classify_redundancy(
            tool_name,
            args,
            output_text,
            norm_target=norm_target,
            result_hash=result_hash,
            is_dedup_stub=is_dedup_stub,
        )
        is_novel = self._is_call_novel(
            tool_name,
            args_hash,
            result_hash,
            is_dedup_stub=is_dedup_stub,
            is_redundant=is_redundant,
            read_is_novel=read_is_novel,
        )
        in_window_repeat = any(
            fp.tool_name == tool_name and fp.args_hash == args_hash and fp.result_hash == result_hash
            for fp in self._window
        )
        if not is_redundant and in_window_repeat and tool_name in READ_LIKE_TOOLS:
            is_redundant = True

        mutation_progress = mutates and not in_window_repeat
        self._update_progress_counters(
            tool_name,
            target_path,
            mutation_progress=mutation_progress,
            is_novel=is_novel,
            mutates=mutates,
        )
        self._window.append(
            ToolCallFingerprint(
                tool_name=tool_name,
                normalized_args=norm,
                args_hash=args_hash,
                result_hash=result_hash,
                step=self._step,
                summary=summary,
                target_path=target_path,
            )
        )
        digest = StepDigest(
            step=self._step,
            tool_name=tool_name,
            args_brief=brief_args(args),
            status="ok",
            digest=summary,
            novel=bool(is_novel or mutation_progress),
            redundant=is_redundant,
            mutates=mutates,
            target_path=norm_target,
            search_key=search_key,
            result_hash=result_hash,
        )
        self._recent_steps.append(digest)
        if not mutation_progress:
            self._append_state_digest(digest)

    def record_outcome(
        self,
        tool_name: str,
        args: Mapping[str, object],
        output_text: str,
        *,
        is_error: bool = False,
        mutates: bool = False,
    ) -> None:
        """Alias for `record_call` matching ADR 0002 terminology."""
        self.record_call(tool_name, args, output_text, is_error=is_error, mutates=mutates)

    def record_error(self, tool_name: str, args: Mapping[str, object], error_text: str) -> None:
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
        kept = [fp for fp in self._window if fp.tool_name not in READ_LIKE_TOOLS]
        self._window = deque(kept, maxlen=self.window_size)
        self._seen_fingerprints = {
            item for item in self._seen_fingerprints if item[0] not in READ_LIKE_TOOLS
        }

    def _invalidate_on_mutation(self, tool_name: str, target_path: str) -> None:
        self._error_window.clear()
        self._search_seen.clear()
        self._state_window.clear()
        if target_path and tool_name != "Bash":
            norm_target = norm_path(target_path)
            self._read_intervals.pop(norm_target, None)
            self._canonical_read_cache = {
                k: v for k, v in self._canonical_read_cache.items() if v[2] != norm_target
            }
            kept = [
                fp
                for fp in self._window
                if not (
                    (fp.tool_name in READ_LIKE_TOOLS and (not fp.target_path or norm_path(fp.target_path) == norm_target))
                    or fp.tool_name in SEARCH_TOOLS
                    or fp.tool_name == "Bash"
                )
            ]
        elif tool_name == "Bash":
            self._read_intervals.clear()
            self._canonical_read_cache.clear()
            kept = [fp for fp in self._window if fp.tool_name not in READ_LIKE_TOOLS]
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
        return build_compaction_break(self._consecutive_compactions_without_progress, excess)

    def reset_progress_on_steering(self, *, preserve_cross_wake: bool = False) -> None:
        """Reset stuck state when the user injects steering input or approves continuing past doom_loop.

        When ``preserve_cross_wake`` is True (subagent wake/steer), keep cumulative loop-guard
        history so cross-wake doom-loop ceilings remain effective.
        """
        if preserve_cross_wake:
            return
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
        self.consecutive_hook_denials = 0
        self.consecutive_format_errors = 0

    def export_state(self) -> dict[str, object]:
        """Serialize mutable loop-guard state into plain structures for cross-wake persistence."""

        def _dump_d(d: StepDigest) -> tuple[object, ...]:
            sk = list(d.search_key) if d.search_key is not None else None
            return (d.step, d.tool_name, d.args_brief, d.status, d.digest, d.novel, d.redundant, d.mutates, d.target_path, sk, d.result_hash)

        return {
            "window": [(f.tool_name, f.normalized_args, f.args_hash, f.result_hash, f.step, f.summary, f.target_path) for f in self._window],
            "error_window": [(e.tool_name, e.args_hash, e.error_hash, e.step, e.summary) for e in self._error_window],
            "seen_fingerprints": [list(x) for x in sorted(self._seen_fingerprints)],
            "canonical_read_cache": [[k[0], k[1], *v] for k, v in sorted(self._canonical_read_cache.items())],
            "read_intervals": {k: [[lo, hi] for lo, hi in v] for k, v in self._read_intervals.items()},
            "search_seen": [[*k, v] for k, v in sorted(self._search_seen.items())],
            "state_window": [_dump_d(d) for d in self._state_window],
            "recent_steps": [_dump_d(d) for d in self._recent_steps],
            "ints": {
                "step": self._step, "novel": self._novel_calls_since_compaction,
                "comp_noprogress": self._consecutive_compactions_without_progress,
                "intercepts": self._consecutive_intercepts, "consec_novel": self._consecutive_novel_calls,
                "turns_noprogress": self._turns_without_progress, "turns_judge": self._turns_since_llm_judge,
                "hook_denials": self.consecutive_hook_denials, "format_errors": self.consecutive_format_errors,
            },
            "bools": {
                "prog_comp": self._progress_since_compaction, "turn_prog": self._turn_had_progress,
                "ran_judge": self._has_run_llm_judge,
            },
        }

    def import_state(self, state: Mapping[str, object]) -> None:
        """Restore mutable loop-guard state produced by :meth:`export_state`."""

        def _seq(val: object) -> list[object]:
            return list(val) if isinstance(val, Sequence) and not isinstance(val, (str, bytes)) else []

        def _i(v: object) -> int:
            return v if isinstance(v, int) and not isinstance(v, bool) else 0

        def _s(v: object) -> str:
            return v if isinstance(v, str) else ""

        def _sk(v: object) -> tuple[str, str, str] | None:
            p = _seq(v)
            return (_s(p[0]), _s(p[1]), _s(p[2])) if len(p) == 3 else None

        def _digests(raw: object) -> list[StepDigest]:
            return [
                StepDigest(_i(x[0]), _s(x[1]), _s(x[2]), _s(x[3]), _s(x[4]), bool(x[5]), bool(x[6]), bool(x[7]), _s(x[8]), _sk(x[9]), _s(x[10]))
                for item in _seq(raw) if len(x := _seq(item)) == 11
            ]

        self._window.clear()
        self._window.extend(
            ToolCallFingerprint(_s(x[0]), _s(x[1]), _s(x[2]), _s(x[3]), _i(x[4]), _s(x[5]), _s(x[6]))
            for item in _seq(state.get("window")) if len(x := _seq(item)) == 7
        )
        self._error_window.clear()
        self._error_window.extend(
            ErrorRecord(_s(x[0]), _s(x[1]), _s(x[2]), _i(x[3]), _s(x[4]))
            for item in _seq(state.get("error_window")) if len(x := _seq(item)) == 5
        )
        self._seen_fingerprints = {(_s(x[0]), _s(x[1]), _s(x[2])) for item in _seq(state.get("seen_fingerprints")) if len(x := _seq(item)) == 3}
        self._canonical_read_cache = {(_s(x[0]), _s(x[1])): (_s(x[2]), _s(x[3]), _s(x[4])) for item in _seq(state.get("canonical_read_cache")) if len(x := _seq(item)) == 5}
        raw_ri = state.get("read_intervals")
        self._read_intervals = (
            {k: [(_i(p[0]), _i(p[1])) for it in _seq(v) if len(p := _seq(it)) == 2] for k, v in raw_ri.items() if isinstance(k, str)}
            if isinstance(raw_ri, Mapping) else {}
        )
        self._search_seen = {(_s(x[0]), _s(x[1]), _s(x[2])): _s(x[3]) for item in _seq(state.get("search_seen")) if len(x := _seq(item)) == 4}
        self._state_window.clear()
        self._state_window.extend(_digests(state.get("state_window")))
        self._recent_steps.clear()
        self._recent_steps.extend(_digests(state.get("recent_steps")))
        raw_ints = state.get("ints")
        raw_bools = state.get("bools")
        ints: Mapping[str, object] = raw_ints if isinstance(raw_ints, Mapping) else {}
        bools: Mapping[str, object] = raw_bools if isinstance(raw_bools, Mapping) else {}
        self._step = _i(ints.get("step"))
        self._novel_calls_since_compaction = _i(ints.get("novel"))
        self._consecutive_compactions_without_progress = _i(ints.get("comp_noprogress"))
        self._consecutive_intercepts = _i(ints.get("intercepts"))
        self._consecutive_novel_calls = _i(ints.get("consec_novel"))
        self._turns_without_progress = _i(ints.get("turns_noprogress"))
        self._turns_since_llm_judge = _i(ints.get("turns_judge"))
        self.consecutive_hook_denials = _i(ints.get("hook_denials"))
        self.consecutive_format_errors = _i(ints.get("format_errors"))
        self._progress_since_compaction = bool(bools.get("prog_comp", False))
        self._turn_had_progress = bool(bools.get("turn_prog", False))
        self._has_run_llm_judge = bool(bools.get("ran_judge", False))
