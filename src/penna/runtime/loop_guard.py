"""Runtime doom-loop and compaction-thrashing circuit breaker."""

from __future__ import annotations

import hashlib
import json
import os
from collections import deque
from dataclasses import dataclass
from typing import Any

from ..config.defaults import int_constant

_SEARCH_TOOLS = frozenset({"Grep", "Glob"})


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()


def _norm_path(path: str) -> str:
    cleaned = path.strip().replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return os.path.normcase(cleaned.rstrip("/"))


def _summarize_output(text: str, limit: int) -> str:
    cleaned = " ".join(text.split())
    if len(cleaned) <= limit:
        return cleaned
    return f"{cleaned[:limit]}...[truncated]"


@dataclass(frozen=True)
class ToolCallFingerprint:
    tool_name: str
    normalized_args: str
    args_hash: str
    result_hash: str
    step: int
    summary: str
    target_path: str


@dataclass(frozen=True)
class LoopIntercept:
    tool_name: str
    repeat_count: int
    steps: tuple[int, ...]
    cached_summary: str
    message: str


@dataclass(frozen=True)
class LoopBreak:
    tool_name: str
    consecutive_intercepts: int
    should_stop: bool
    notice: str
    strategy_note: str


@dataclass(frozen=True)
class CompactionBreak:
    consecutive_compactions: int
    should_stop: bool
    notice: str
    convergence_note: str


class LoopGuard:
    """Tracks recent tool-call fingerprints and compaction progress to break unproductive loops."""

    def __init__(
        self,
        *,
        window_size: int | None = None,
        max_identical_calls: int | None = None,
        max_compactions_without_progress: int | None = None,
        cache_summary_chars: int | None = None,
        max_loop_intercepts: int | None = None,
        max_compactions_without_mutation: int | None = None,
        bash_no_progress: int | None = None,
    ) -> None:
        self.window_size = max(1, int(int_constant("LOOP_GUARD_WINDOW_SIZE") if window_size is None else window_size))
        self._limits = {"max_identical_calls": max_identical_calls,
                        "max_compactions_without_progress": max_compactions_without_progress,
                        "cache_summary_chars": cache_summary_chars, "max_loop_intercepts": max_loop_intercepts,
                        "max_compactions_without_mutation": max_compactions_without_mutation,
                        "bash_no_progress": bash_no_progress}
        self._window: deque[ToolCallFingerprint] = deque(maxlen=self.window_size)
        self._seen_fingerprints: set[tuple[str, str, str]] = set()
        self._step: int = 0
        self._progress_since_compaction: bool = False
        self._novel_calls_since_compaction: int = 0
        self._consecutive_compactions_without_progress: int = 0
        self._compactions_without_mutation: int = 0
        self._consecutive_intercepts: int = 0
        self._bash_since_edit: int = 0
        self._nudge_pending: str | None = None

    def _limit(self, key: str, constant_name: str, floor: int) -> int:
        """Explicit constructor value if one was given, else the live Operational Constant."""
        explicit = self._limits[key]
        return max(floor, int(int_constant(constant_name) if explicit is None else explicit))

    @property
    def max_identical_calls(self) -> int:
        return self._limit("max_identical_calls", "MAX_IDENTICAL_TOOL_CALLS", 1)

    @property
    def max_compactions_without_progress(self) -> int:
        return self._limit("max_compactions_without_progress", "MAX_CONSECUTIVE_COMPACTIONS_WITHOUT_PROGRESS", 1)

    @property
    def cache_summary_chars(self) -> int:
        return self._limit("cache_summary_chars", "LOOP_GUARD_CACHE_SUMMARY_CHARS", 50)

    @property
    def max_loop_intercepts(self) -> int:
        return self._limit("max_loop_intercepts", "MAX_LOOP_INTERCEPTS", 1)

    @property
    def max_compactions_without_mutation(self) -> int:
        return self._limit("max_compactions_without_mutation", "MAX_COMPACTIONS_WITHOUT_MUTATION", 1)

    @staticmethod
    def normalize_args(args: dict[str, Any]) -> str:
        return json.dumps(args, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)

    def check_before_call(self, tool_name: str, args: dict[str, Any]) -> LoopIntercept | None:
        """Intercept identical repeat calls whose cached results in the active window are unchanged.

        Pure: streaming early launch calls this speculatively, so it must not change any state.
        """
        norm = self.normalize_args(args)
        args_hash = _sha256(norm)
        matches = [fp for fp in self._window if fp.tool_name == tool_name and fp.args_hash == args_hash]
        if len(matches) < self.max_identical_calls:
            return None
        latest_result = matches[-1].result_hash
        same_result = [fp for fp in matches if fp.result_hash == latest_result]
        if len(same_result) < self.max_identical_calls:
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
        )

    def record_intercept(self, intercept: LoopIntercept) -> LoopBreak:
        """Count a blocked repeat; past max_loop_intercepts in a row the turn loop must stop."""
        self._consecutive_intercepts += 1
        count = self._consecutive_intercepts
        name = intercept.tool_name
        if count > self.max_loop_intercepts:
            notice = (
                f"工具 {name} 連續 {count} 次重複相同呼叫且沒有任何進展（loop guard），"
                "已停止執行以避免空轉；請指示下一步或調整做法。"
            )
            return LoopBreak(tool_name=name, consecutive_intercepts=count, should_stop=True,
                             notice=notice, strategy_note="")
        notice = f"已攔截 {name} 的重複呼叫（連續第 {count} 次），要求模型換方法。"
        strategy_note = (
            "<loop-guard-strategy>\n"
            f"Switch strategy now: you have repeated {name} with identical arguments and output. "
            "Use the cached result, try a different tool or different arguments, or report the blocker. "
            f"Another identical repeat {'will stop the run' if count == self.max_loop_intercepts else 'moves toward a hard stop'}.\n"
            "</loop-guard-strategy>"
        )
        return LoopBreak(tool_name=name, consecutive_intercepts=count, should_stop=False,
                         notice=notice, strategy_note=strategy_note)

    def record_call(
        self,
        tool_name: str,
        args: dict[str, Any],
        output_text: str,
        *,
        is_error: bool = False,
        mutates: bool = False,
    ) -> None:
        """Record a completed tool call and invalidate stale read caches on mutations.

        Failed calls belong to CallBreaker's failure circuit: they never enter the repeat window and never
        count as progress. A mutating call counts as progress only when its (args, output) pair is new.
        """
        self._step += 1
        self._track_bash_streak(tool_name, is_error=is_error, mutates=mutates)
        if is_error:
            return
        norm = self.normalize_args(args)
        args_hash = _sha256(norm)
        result_hash = _sha256(output_text)
        target_path = str(args.get("file_path") or args.get("path") or "").strip()
        summary = _summarize_output(output_text, self.cache_summary_chars)

        seen_key = (tool_name, args_hash, result_hash)
        is_novel = seen_key not in self._seen_fingerprints
        self._seen_fingerprints.add(seen_key)
        # A mutation is progress unless the identical (args, output) call is still in the active window:
        # re-applying an edit after other changes counts, repeating the same mutating command in place does not.
        in_window_repeat = any(
            fp.tool_name == tool_name and fp.args_hash == args_hash and fp.result_hash == result_hash
            for fp in self._window
        )
        mutation_progress = mutates and not in_window_repeat
        if is_novel or mutation_progress:
            self._consecutive_intercepts = 0
        if mutation_progress:
            self._progress_since_compaction = True
            self._consecutive_compactions_without_progress = 0
            self._compactions_without_mutation = 0
            self._invalidate_on_mutation(tool_name, target_path)
        elif is_novel and not mutates:
            self._novel_calls_since_compaction += 1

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

    def _track_bash_streak(self, tool_name: str, *, is_error: bool, mutates: bool) -> None:
        """Count Bash calls since the last successful file edit; at the limit queue one nudge (never blocks a call).

        Near-identical commands (a tweaked flag, a new sleep) slip past the identical-repeat check, so this counts calls,
        not fingerprints. Only a successful mutating non-Bash tool (Edit, Write, ...) resets the streak.
        """
        if tool_name == "Bash":
            self._bash_since_edit += 1
            limit = int(int_constant("BASH_NO_PROGRESS_STREAK") if self._limits.get("bash_no_progress") is None
                        else self._limits["bash_no_progress"])
            if self._bash_since_edit == limit:
                self._nudge_pending = (
                    "<loop-guard-nudge>\n"
                    f"You have run {limit} Bash commands in a row without a successful file edit. The approach may not be "
                    "working: stop varying the same command. Change approach (read the code or the error again, try a "
                    "different tool), or ask the user for help.\n</loop-guard-nudge>")
        elif mutates and not is_error:
            self._bash_since_edit = 0
            self._nudge_pending = None

    def take_nudge(self) -> str | None:
        """The pending no-progress nudge, once; None when there is none."""
        nudge, self._nudge_pending = self._nudge_pending, None
        return nudge

    def _invalidate_on_mutation(self, tool_name: str, target_path: str) -> None:
        """Drop fingerprints whose cached output the mutation may have made stale.

        A file edit invalidates calls on that file, unscoped Reads, searches and Bash (tests now see new code).
        A mutation without a known target (Bash, other state-changing tools) may have changed anything,
        so every earlier fingerprint is stale.
        """
        if target_path and tool_name != "Bash":
            norm_target = _norm_path(target_path)
            kept = [
                fp for fp in self._window
                if not (
                    (fp.target_path and _norm_path(fp.target_path) == norm_target)
                    or (fp.tool_name == "Read" and not fp.target_path)
                    or fp.tool_name in _SEARCH_TOOLS
                    or fp.tool_name == "Bash"
                )
            ]
        else:
            kept = []
        self._window = deque(kept, maxlen=self.window_size)

    def record_compaction(self, kind: str, tokens_before: int, tokens_after: int) -> CompactionBreak | None:
        """Track whether productive work happened between compactions; trip on compaction thrashing.

        Two counters: compactions without any progress (mutation or novel read), and compactions without a
        genuine state mutation (catches a model that keeps reading new offsets but never changes anything).
        A compaction that did not shrink the context never resets either counter.
        """
        _ = kind
        ineffective = tokens_before > 0 and tokens_after >= tokens_before
        has_mutation = self._progress_since_compaction
        has_novel_read = self._novel_calls_since_compaction > 0
        self._progress_since_compaction = False
        self._novel_calls_since_compaction = 0
        if has_mutation and not ineffective:
            self._compactions_without_mutation = 0
        else:
            self._compactions_without_mutation += 1
        if (has_mutation or has_novel_read) and not ineffective:
            self._consecutive_compactions_without_progress = 0
        else:
            self._consecutive_compactions_without_progress += 1
        over_no_progress = self._consecutive_compactions_without_progress - self.max_compactions_without_progress
        over_no_mutation = self._compactions_without_mutation - self.max_compactions_without_mutation
        excess = max(over_no_progress, over_no_mutation)
        if excess <= 0:
            return None
        count = (self._consecutive_compactions_without_progress if over_no_progress >= over_no_mutation
                 else self._compactions_without_mutation)
        should_stop = excess > 1
        what = "無實質進展" if over_no_progress >= over_no_mutation else "沒有任何檔案或狀態變更"
        if should_stop:
            notice = (
                f"偵測到連續 {count} 次壓縮皆{what}（compaction thrashing），已停止以避免空轉；"
                "請指示下一步或縮小任務範圍。"
            )
        else:
            notice = f"偵測到連續 {count} 次壓縮皆{what}，已注入收斂提示要求模型直接收尾。"
        convergence_note = (
            "<loop-guard-warning>\n"
            "Compaction has triggered repeatedly without new file edits or novel tool progress. "
            "Stop re-reading files or repeating commands. Summarize what you already know, "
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
        """Give a fresh repeat window and progress budget when the user injects steering input."""
        self._window.clear()
        self._seen_fingerprints.clear()
        self._consecutive_intercepts = 0
        self._consecutive_compactions_without_progress = 0
        self._compactions_without_mutation = 0
        self._bash_since_edit = 0
        self._novel_calls_since_compaction = 0
        self._progress_since_compaction = True
