"""Unified canonical Stuck Detector for runtime doom-loop and ping-pong control (ADR 0015)."""

from __future__ import annotations

import hashlib
import json
import os
from collections import deque
from dataclasses import dataclass
from typing import Any

from ..config.defaults import int_constant

_SEARCH_TOOLS = frozenset({"Grep", "Glob"})
_READ_LIKE_TOOLS = frozenset({"Read", "Grep", "Glob"})
_DEDUP_PREFIX = "[already in context:"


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
    kind: str = "identical_repeat"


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
    """Unified canonical Stuck Detector tracking identical repeats, ping-pong cycles, and failure circuits."""

    def __init__(
        self,
        *,
        window_size: int | None = None,
        max_identical_calls: int | None = None,
        max_compactions_without_progress: int | None = None,
        cache_summary_chars: int | None = None,
        max_loop_intercepts: int | None = None,
    ) -> None:
        self.window_size = max(1, int(int_constant("LOOP_GUARD_WINDOW_SIZE") if window_size is None else window_size))
        self._limits = {
            "max_identical_calls": max_identical_calls,
            "max_compactions_without_progress": max_compactions_without_progress,
            "cache_summary_chars": cache_summary_chars,
            "max_loop_intercepts": max_loop_intercepts,
        }
        self._window: deque[ToolCallFingerprint] = deque(maxlen=self.window_size)
        self._seen_fingerprints: set[tuple[str, str, str]] = set()
        self._step: int = 0
        self._progress_since_compaction: bool = False
        self._novel_calls_since_compaction: int = 0
        self._consecutive_compactions_without_progress: int = 0
        self._consecutive_intercepts: int = 0

    def _limit(self, key: str, constant_name: str, floor: int) -> int:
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

    def check_before_call(self, tool_name: str, args: dict[str, Any]) -> LoopIntercept | None:
        """Pure speculative check for identical repeats or 2-step ping-pong alternations."""
        norm = self.normalize_args(args, tool_name)
        args_hash = _sha256(norm)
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
                )
        return self._check_ping_pong(tool_name, args_hash)

    def _check_ping_pong(self, tool_name: str, args_hash: str) -> LoopIntercept | None:
        """Detect exact 2-call alternating cycles (A, B, A, B -> A) with identical outputs."""
        if len(self._window) < 4:
            return None
        a1, b1, a2, b2 = self._window[-4], self._window[-3], self._window[-2], self._window[-1]
        same_a = (a1.tool_name, a1.args_hash, a1.result_hash) == (a2.tool_name, a2.args_hash, a2.result_hash)
        same_b = (b1.tool_name, b1.args_hash, b1.result_hash) == (b2.tool_name, b2.args_hash, b2.result_hash)
        distinct = (a1.tool_name, a1.args_hash) != (b1.tool_name, b1.args_hash)
        matches_next = (tool_name, args_hash) == (a1.tool_name, a1.args_hash)
        if not (same_a and same_b and distinct and matches_next):
            return None
        steps = (a1.step, b1.step, a2.step, b2.step)
        steps_text = ", ".join(str(s) for s in steps)
        message = (
            f"Error: [loop_guard] Blocked ping-pong loop alternating {a1.tool_name} and {b1.tool_name} "
            f"(steps [{steps_text}] produced identical outputs).\n"
            "Do NOT keep alternating between the same two calls. Change strategy or report the blocker."
        )
        return LoopIntercept(
            tool_name=tool_name,
            repeat_count=2,
            steps=steps,
            cached_summary=a2.summary,
            message=message,
            kind="ping_pong",
        )

    def record_intercept(self, intercept: LoopIntercept) -> LoopBreak:
        """Count a blocked repeat; past max_loop_intercepts in a row escalate to doom_loop."""
        self._consecutive_intercepts += 1
        count = self._consecutive_intercepts
        name = intercept.tool_name
        if count > self.max_loop_intercepts:
            notice = (
                f"工具 {name} 連續 {count} 次重複相同呼叫且沒有任何進展（loop guard），"
                "已停止執行以避免空轉；請指示下一步或調整做法。"
            )
            return LoopBreak(
                tool_name=name,
                consecutive_intercepts=count,
                should_stop=True,
                notice=notice,
                strategy_note="",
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
        count = self._consecutive_intercepts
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

    def record_call(
        self,
        tool_name: str,
        args: dict[str, Any],
        output_text: str,
        *,
        is_error: bool = False,
        mutates: bool = False,
    ) -> None:
        """Record a completed tool call and invalidate stale read caches on mutations."""
        self._step += 1
        if is_error:
            return
        is_dedup_stub = tool_name == "Read" and output_text.startswith(_DEDUP_PREFIX)
        norm = self.normalize_args(args, tool_name)
        args_hash = _sha256(norm)
        result_hash = _sha256(output_text)
        target_path = str(args.get("file_path") or args.get("path") or "").strip()
        summary = _summarize_output(output_text, self.cache_summary_chars)

        seen_key = (tool_name, args_hash, result_hash)
        is_novel = (not is_dedup_stub) and (seen_key not in self._seen_fingerprints)
        if not is_dedup_stub:
            self._seen_fingerprints.add(seen_key)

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

    def invalidate_on_compaction(self, kind: str) -> None:
        """Drop compacted-away read/search fingerprints so post-compaction re-reads are never blocked."""
        if kind == "summary":
            self._window.clear()
            self._seen_fingerprints.clear()
            return
        kept = [fp for fp in self._window if fp.tool_name not in _READ_LIKE_TOOLS]
        self._window = deque(kept, maxlen=self.window_size)
        self._seen_fingerprints = {
            item for item in self._seen_fingerprints if item[0] not in _READ_LIKE_TOOLS
        }

    def _invalidate_on_mutation(self, tool_name: str, target_path: str) -> None:
        if target_path and tool_name != "Bash":
            norm_target = _norm_path(target_path)
            # Keep prior mutating calls (Edit/Write) in window so edit/revert ping-pong cycles are detected;
            # evict only read/search/Bash entries whose observed file state changed.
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
            # Keep prior Bash calls in window so alternating Bash(A)/Bash(B) ping-pong is still detected;
            # only evict read-like entries whose file contents may have changed.
            kept = [fp for fp in self._window if fp.tool_name not in _READ_LIKE_TOOLS]
        else:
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
        self._seen_fingerprints.clear()
        self._consecutive_intercepts = 0
        self._consecutive_compactions_without_progress = 0
        self._novel_calls_since_compaction = 0
        self._progress_since_compaction = True


StuckDetector = LoopGuard
