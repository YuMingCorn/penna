"""Hypothesis property-based tests for uncovered runtime, tool, and TUI bug classes (Stage 1 /forge props).

Maps historical bug-fix commits on HEAD (319a4ab) to generalized stateful and stateless properties:
1. c73ba39                         CallBreaker (src/penna/runtime/executor.py)
2. 460979f, 48d9757, fb8cc5a       RepetitionDetector (src/penna/model/repetition.py)
3. a4a0654, 6f4e21d, 319a4ab       PennaHistory (src/penna/cli/history.py)
4. 345d1a7, 6d879e7                Monitor streaming chunking & detach (src/penna/tools/bash.py)
5. a8337cf                         TaskStore DAG blocker invariants (src/penna/task/store.py)
6. 39a9dfa                         AgentRegistry lifecycle & retention cap (src/penna/runtime/agent_registry.py)
7. c7b5442, 0292305                CheckpointManager forward rewind + undo round-trip (src/penna/permission/checkpoint.py)
"""

from __future__ import annotations

import asyncio
import atexit
import codecs
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from hypothesis import HealthCheck, assume, given, settings
from hypothesis import strategies as st
from hypothesis.stateful import Bundle, RuleBasedStateMachine, initialize, invariant, precondition, rule

from penna.cli.history import DEFAULT_HISTORY_SIZE, HISTORY_FILE, TRIM_SLACK, PennaHistory, is_secret
from penna.model.repetition import CHANNELS, Channel, RepetitionConfig, RepetitionDetector
from penna.permission.checkpoint import (
    NOT_FOUND,
    NOT_GIT,
    Checkpoint,
    CheckpointManager,
)
from penna.runtime import events as ev
from penna.runtime.agent_registry import (
    DONE,
    DONE_VISIBLE_S,
    FAILED,
    KEEP_FINISHED,
    LOG_LIMIT,
    MAIN,
    RUNNING,
    STOPPED,
    AgentRegistry,
)
from penna.runtime.executor import CallBreaker, CallKey
from penna.runtime.usage import UsageTracker
from penna.task.store import STATUSES, TERMINAL_STATUSES, TaskError, TaskStore
from penna.tools.bash import MONITOR_LINE_CHARS, Job, JobManager, Monitor
from penna.utils.stream_flags import without_runaway_cap

PROPS = settings(
    max_examples=40,
    deadline=None,
    derandomize=True,
    database=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow],
)

STATEFUL_PROPS = settings(
    max_examples=40,
    stateful_step_count=30,
    deadline=None,
    derandomize=True,
    database=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow],
)


# ===========================================================================
# 1. c73ba39: CallBreaker state machine (src/penna/runtime/executor.py)
# ===========================================================================

_CB_KEYS: tuple[CallKey, ...] = (
    CallBreaker.key("Bash", {"command": "pytest"}, ""),
    CallBreaker.key("Bash", {"command": "git status"}, ""),
    CallBreaker.key("Write", {"file_path": "a.py", "content": "x"}, ""),
    CallBreaker.key("Read", {"file_path": "README.md"}, ""),
)
_CB_MODES: tuple[str, ...] = ("default", "dontAsk", "plan", "acceptEdits")
_CB_OUTPUTS: tuple[str, ...] = ("ok", "same", "changed", "")


class CallBreakerStateMachine(RuleBasedStateMachine):
    """Reference-model verification of CallBreaker across errors, successes, user denials, and policy denials."""

    def __init__(self) -> None:
        super().__init__()
        self.breaker = CallBreaker(limit=3)
        self.limit = 3
        self.repeat_loop_limit = 0
        self.streaks: dict[CallKey, int] = {}
        self.denied: dict[CallKey, str] = {}
        self.policy_denials: dict[CallKey, tuple[str, int]] = {}
        self.last_ok_key: CallKey | None = None
        self.last_ok_output: str | None = None
        self.same_ok_streak = 0

    @initialize(limit=st.integers(1, 5), repeat_loop_limit=st.integers(0, 6))
    def init_breaker(self, limit: int, repeat_loop_limit: int) -> None:
        self.limit = limit
        self.repeat_loop_limit = repeat_loop_limit
        self.breaker = CallBreaker(limit=limit, repeat_loop_limit=repeat_loop_limit)
        self.streaks = {}
        self.denied = {}
        self.policy_denials = {}
        self.last_ok_key = None
        self.last_ok_output = None
        self.same_ok_streak = 0

    @rule(key=st.sampled_from(_CB_KEYS), changed_state=st.booleans())
    def record_failure(self, key: CallKey, changed_state: bool) -> None:
        self.breaker.record(key, failed=True, changed_state=changed_state, output_text="err")
        self.streaks[key] = self.streaks.get(key, 0) + 1
        self.last_ok_key = None
        self.last_ok_output = None
        self.same_ok_streak = 0
        if self.streaks[key] >= self.limit:
            assert "[circuit_open]" in self.breaker.refusal(key)

    @rule(
        key=st.sampled_from(_CB_KEYS),
        changed_state=st.booleans(),
        output=st.sampled_from(_CB_OUTPUTS),
    )
    def record_success(self, key: CallKey, changed_state: bool, output: str) -> None:
        self.breaker.record(key, failed=False, changed_state=changed_state, output_text=output)
        if changed_state:
            self.streaks.clear()
            self.policy_denials.clear()
        else:
            self.streaks.pop(key, None)
        if key == self.last_ok_key and output == self.last_ok_output:
            self.same_ok_streak += 1
        else:
            self.last_ok_key = key
            self.last_ok_output = output
            self.same_ok_streak = 1

    @rule(key=st.sampled_from(_CB_KEYS), mode=st.sampled_from(_CB_MODES))
    def note_user_denial(self, key: CallKey, mode: str) -> None:
        self.breaker.note_denied(key, mode)
        self.denied[key] = mode
        assert self.breaker.repeats_denied(key, mode)
        refusal = self.breaker.denied_refusal(key)
        assert "[denied_repeat]" in refusal and f"tool={key[0]}" in refusal

    @rule(key=st.sampled_from(_CB_KEYS), mode=st.sampled_from(_CB_MODES))
    def note_policy_denial(self, key: CallKey, mode: str) -> None:
        got = self.breaker.note_policy_denial(key, mode)
        seen_mode, prev_count = self.policy_denials.get(key, (mode, 0))
        expected = prev_count + 1 if seen_mode == mode else 1
        self.policy_denials[key] = (mode, expected)
        assert got == expected
        stops_at = self.breaker.policy_denial_stops_at()
        assert stops_at == max(2, self.limit)
        if got >= stops_at:
            refusal = self.breaker.policy_denial_refusal(key, got)
            assert "[denied_repeat]" in refusal
            assert f"tool={key[0]}" in refusal
            assert str(got) in refusal

    @rule()
    def forget_denials(self) -> None:
        self.breaker.forget_denials()
        self.denied.clear()
        self.policy_denials.clear()
        self.last_ok_key = None
        self.last_ok_output = None
        self.same_ok_streak = 0

    @invariant()
    def check_predicates_match_model(self) -> None:
        eff_loop = self.repeat_loop_limit if self.repeat_loop_limit > 0 else max(4, self.limit + 1)
        assert self.breaker.policy_denial_stops_at() == max(2, self.limit) >= 2
        for k in _CB_KEYS:
            assert self.breaker.is_open(k) == (self.streaks.get(k, 0) >= self.limit)
            assert self.breaker.is_looping(k) == (k == self.last_ok_key and self.same_ok_streak >= eff_loop)
            for m in _CB_MODES:
                assert self.breaker.repeats_denied(k, m) == (self.denied.get(k) == m)


CallBreakerStateMachine.TestCase.settings = STATEFUL_PROPS
TestCallBreakerStateMachine = CallBreakerStateMachine.TestCase


# ===========================================================================
# 2. 460979f, 48d9757, fb8cc5a: RepetitionDetector (src/penna/model/repetition.py)
# ===========================================================================

_SAFE_UTF8_ALPHA = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789 _-:.,/中文測試αβγ🚀"


def _split_by_cuts(text: str, cuts: list[int]) -> list[str]:
    if not text:
        return []
    n = len(text)
    points = sorted({max(1, min(n - 1, c % n)) for c in cuts if n > 1})
    chunks: list[str] = []
    prev = 0
    for pt in points:
        chunks.append(text[prev:pt])
        prev = pt
    chunks.append(text[prev:])
    return [c for c in chunks if c]


def _feed_all(detector: RepetitionDetector, channel: Channel, chunks: list[str]) -> Any:
    for chunk in chunks:
        alert = detector.feed(channel, chunk)
        if alert is not None:
            return alert
    return None


@PROPS
@given(
    channel=st.sampled_from(CHANNELS),
    repeat_line=st.text(
        alphabet=_SAFE_UTF8_ALPHA,
        min_size=10,
        max_size=40,
    ).filter(lambda s: len(s.strip()) >= 8 and any(c.isalnum() for c in s.strip())),
    prefix_count=st.integers(0, 4),
    max_line_repeats=st.integers(2, 6),
    cuts=st.lists(st.integers(0, 500), min_size=1, max_size=25),
)
def test_prop_repetition_detector_line_loop_chunk_split_invariance(
    channel: Channel,
    repeat_line: str,
    prefix_count: int,
    max_line_repeats: int,
    cuts: list[int],
) -> None:
    sep = "\\n" if channel == "tool_args" else "\n"
    prefix_lines = [f"unique-header-{i}-中文-{i * 17}" for i in range(prefix_count)]
    assume(all(p.strip() != repeat_line.strip() for p in prefix_lines))

    # Below threshold: neither whole nor split raises a line_loop alert.
    below_text = sep.join(prefix_lines + [repeat_line] * (max_line_repeats - 1)) + sep
    cfg = RepetitionConfig(
        max_line_repeats=max_line_repeats,
        max_repeats=max(8, max_line_repeats + 3),
        max_channel_chars=100_000,
    )
    assert _feed_all(RepetitionDetector(cfg), channel, [below_text]) is None
    assert _feed_all(RepetitionDetector(cfg), channel, _split_by_cuts(below_text, cuts)) is None

    # At threshold: both whole and arbitrarily split UTF-8 chunks raise the exact same line_loop alert.
    full_text = sep.join(prefix_lines + [repeat_line] * max_line_repeats) + sep
    whole_alert = _feed_all(RepetitionDetector(cfg), channel, [full_text])
    split_alert = _feed_all(RepetitionDetector(cfg), channel, _split_by_cuts(full_text, cuts))
    assert whole_alert is not None
    assert split_alert is not None
    assert whole_alert.channel == split_alert.channel == channel
    assert whole_alert.reason == split_alert.reason == "line_loop"
    assert whole_alert.pattern == split_alert.pattern == repeat_line.strip()
    assert whole_alert.repeat_count == split_alert.repeat_count == max_line_repeats


@PROPS
@given(
    channel=st.sampled_from(CHANNELS),
    unit_core=st.text(
        alphabet="abcdefghijklmnopqrstuvwxyz0123456789中文αβγ ",
        min_size=24,
        max_size=48,
    ).filter(lambda s: len({c for c in s if not c.isspace()}) >= 6),
    max_repeats=st.integers(3, 5),
    cuts=st.lists(st.integers(0, 600), min_size=1, max_size=25),
)
def test_prop_repetition_detector_phrase_loop_chunk_split_invariance(
    channel: Channel,
    unit_core: str,
    max_repeats: int,
    cuts: list[int],
) -> None:
    unit = f"<{unit_core}>"
    prefix = "Intro-unique-0123456789-αβγ-開始: "
    cfg = RepetitionConfig(
        min_pattern_chars=24,
        window_chars=120,
        max_repeats=max_repeats,
        max_line_repeats=max_repeats + 4,
        max_channel_chars=100_000,
    )
    full_text = prefix + unit * max_repeats
    whole_alert = _feed_all(RepetitionDetector(cfg), channel, [full_text])
    split_alert = _feed_all(RepetitionDetector(cfg), channel, _split_by_cuts(full_text, cuts))
    assert whole_alert is not None
    assert split_alert is not None
    assert whole_alert.channel == split_alert.channel == channel
    assert whole_alert.reason == split_alert.reason == "phrase_loop"


@PROPS
@given(
    channel=st.sampled_from(["thinking", "text"]),
    cap=st.integers(60, 180),
    extra_lines=st.integers(8, 20),
    cuts=st.lists(st.integers(0, 800), min_size=1, max_size=20),
)
def test_prop_repetition_detector_runaway_exemption_summary_and_zero_cap(
    channel: Channel,
    cap: int,
    extra_lines: int,
    cuts: list[int],
) -> None:
    body = "".join(f"Section {i:03d}: distinct summary fact #{i * 31 + 7} 中文內容.\n" for i in range(extra_lines))
    assume(len(body) > cap)
    chunks = _split_by_cuts(body, cuts)

    # 1. With positive cap and no exemption, runaway triggers on thinking/text.
    normal_cfg = RepetitionConfig(max_channel_chars=cap)
    normal_alert = _feed_all(RepetitionDetector(normal_cfg), channel, chunks)
    assert normal_alert is not None
    assert normal_alert.channel == channel
    assert normal_alert.reason.startswith("runaway:")

    # 2. With max_channel_chars=0, runaway is disabled for non-repeating text.
    zero_cfg = RepetitionConfig(max_channel_chars=0)
    assert _feed_all(RepetitionDetector(zero_cfg), channel, chunks) is None

    # 3. Inside without_runaway_cap() (summary stream), runaway is exempt even with positive cap,
    #    while real repetition loops are still caught.
    with without_runaway_cap():
        summary_det = RepetitionDetector(normal_cfg)
    assert _feed_all(summary_det, channel, chunks) is None

    loop_line = "repeated-summary-loop-line-0123456789\n"
    loop_alert = _feed_all(summary_det, channel, [loop_line] * normal_cfg.max_line_repeats)
    assert loop_alert is not None and loop_alert.reason == "line_loop"

    # 4. Exiting without_runaway_cap() restores the runaway cap for subsequent detectors.
    after_alert = _feed_all(RepetitionDetector(normal_cfg), channel, chunks)
    assert after_alert is not None and after_alert.reason.startswith("runaway:")

    # 5. tool_args is always exempt from the runaway char cap.
    assert _feed_all(RepetitionDetector(normal_cfg), "tool_args", chunks) is None


@PROPS
@given(
    channel=st.sampled_from(CHANNELS),
    line_count=st.integers(1, 25),
    cuts=st.lists(st.integers(0, 1000), min_size=1, max_size=30),
    words=st.lists(
        st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789中文αβγ_-", min_size=3, max_size=14),
        min_size=1,
        max_size=25,
    ),
)
def test_prop_repetition_detector_benign_non_repeating_utf8_no_false_positives(
    channel: Channel,
    line_count: int,
    cuts: list[int],
    words: list[str],
) -> None:
    sep = "\\n" if channel == "tool_args" else "\n"
    lines = [f"step-{i:04d}-{words[i % len(words)]}-{i * 97 + 13}" for i in range(line_count)]
    text = sep.join(lines) + sep
    det = RepetitionDetector(RepetitionConfig())
    assert _feed_all(det, channel, _split_by_cuts(text, cuts)) is None


# ===========================================================================
# 3. a4a0654, 6f4e21d, 319a4ab: PennaHistory (src/penna/cli/history.py)
# ===========================================================================

_SECRET_ALNUM = st.text(
    alphabet="ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789",
    min_size=18,
    max_size=28,
)


@st.composite
def _history_secret_text(draw: st.DrawFn) -> tuple[str, str]:
    """Return (command_or_prompt_with_secret, secret_payload_that_must_not_persist)."""
    tok = draw(_SECRET_ALNUM)
    kind = draw(
        st.sampled_from([
            "config_scope_apikey",
            "settings_scope_set_secret",
            "model_add_apikey",
            "bearer",
            "sk",
            "ghp",
            "gsk",
            "xai",
        ])
    )
    scope = draw(st.sampled_from(["--scope user", "--scope=project", "--scope local"]))
    if kind == "config_scope_apikey":
        return f"/config {scope} api-key {tok}", tok
    if kind == "settings_scope_set_secret":
        key_name = draw(st.sampled_from(["api_key", "auth_token", "webhook_secret"]))
        return f"/settings set {scope} {key_name} {tok}", tok
    if kind == "model_add_apikey":
        return f"/model add cloud https://api.example.com gpt-5 --api-key {tok}", tok
    if kind == "bearer":
        return f"curl -H 'Authorization: Bearer {tok}' https://api.example.com", tok
    if kind == "sk":
        return f"use key sk-{tok} here", tok
    if kind == "ghp":
        return f"token ghp_{tok} end", tok
    if kind == "gsk":
        return f"groq gsk_{tok} end", tok
    return f"xai xai-{tok} end", tok


def _load_newest_first(history: PennaHistory) -> list[str]:
    async def _collect() -> list[str]:
        return [item async for item in history.load()]

    return asyncio.run(_collect())


class PennaHistoryStateMachine(RuleBasedStateMachine):
    """Stateful verification of PennaHistory cap, dedup, secret filtering, Unicode separators, and JSONL reload."""

    def __init__(self) -> None:
        super().__init__()
        self._tmpdir = tempfile.TemporaryDirectory(prefix="penna-hist-prop-")
        self.path = Path(self._tmpdir.name) / HISTORY_FILE
        self.size = 6
        self.history = PennaHistory(self.path, size=self.size)
        self.model_newest: list[str] = []
        self.secrets_seen: list[str] = []

    def teardown(self) -> None:
        self._tmpdir.cleanup()

    @initialize(size=st.sampled_from([5, 10, DEFAULT_HISTORY_SIZE]))
    def init_history(self, size: int) -> None:
        self.path.unlink(missing_ok=True)
        self.size = size
        self.history = PennaHistory(self.path, size=size)
        self.model_newest = []
        self.secrets_seen = []

    @rule(
        text=st.text(
            alphabet="abcxyz012345 /中文\u2028\u0085\n",
            min_size=1,
            max_size=30,
        ).filter(lambda s: bool(s.strip()) and not is_secret(s))
    )
    def record_benign(self, text: str) -> None:
        recorded = self.history.record(text)
        if self.model_newest and self.model_newest[0] == text:
            assert not recorded
        else:
            assert recorded
            self.model_newest.insert(0, text)
            del self.model_newest[self.size:]

    @rule()
    @precondition(lambda self: bool(self.model_newest))
    def record_consecutive_duplicate(self) -> None:
        dup = self.model_newest[0]
        assert not self.history.record(dup)

    @rule(blank=st.text(alphabet=" \t\r\n", max_size=8))
    def record_blank(self, blank: str) -> None:
        assert not self.history.record(blank)

    @rule(secret=_history_secret_text())
    def record_secret(self, secret: tuple[str, str]) -> None:
        text, payload = secret
        assert is_secret(text)
        assert not self.history.record(text)
        self.secrets_seen.append(payload)

    @rule(count=st.integers(1, 28))
    def record_burst_for_trim(self, count: int) -> None:
        base = len(self.model_newest)
        for i in range(count):
            entry = f"burst-{base}-{i}\u2028sep\u0085end"
            recorded = self.history.record(entry)
            if self.model_newest and self.model_newest[0] == entry:
                assert not recorded
            else:
                assert recorded
                self.model_newest.insert(0, entry)
                del self.model_newest[self.size:]

    @rule()
    def reload_fresh_instance(self) -> None:
        fresh = PennaHistory(self.path, size=self.size)
        assert _load_newest_first(fresh) == self.model_newest
        assert fresh.count == len(self.model_newest)
        assert fresh.get_strings() == list(reversed(self.model_newest))
        self.history = fresh

    @invariant()
    def check_cap_order_and_secret_absence(self) -> None:
        assert self.history.limit == self.size
        assert self.history.count == len(self.model_newest) <= self.size
        assert _load_newest_first(self.history) == self.model_newest
        if self.path.is_file():
            raw_text = self.path.read_text(encoding="utf-8", errors="replace")
            for payload in self.secrets_seen:
                assert payload not in raw_text


PennaHistoryStateMachine.TestCase.settings = STATEFUL_PROPS
TestPennaHistoryStateMachine = PennaHistoryStateMachine.TestCase


@PROPS
@given(
    total_unique=st.integers(DEFAULT_HISTORY_SIZE + TRIM_SLACK + 1, DEFAULT_HISTORY_SIZE + TRIM_SLACK + 35),
    secret_case=_history_secret_text(),
)
def test_prop_penna_history_default_100_cap_trim_and_unicode_separators(
    total_unique: int,
    secret_case: tuple[str, str],
) -> None:
    secret_text, secret_payload = secret_case
    with tempfile.TemporaryDirectory(prefix="penna-hist-100-") as tmp:
        path = Path(tmp) / HISTORY_FILE
        hist = PennaHistory(path)
        assert hist.limit == DEFAULT_HISTORY_SIZE == 100

        expected: list[str] = []
        for i in range(total_unique):
            sep = "\u2028" if i % 3 == 0 else ("\u0085" if i % 3 == 1 else "\n")
            entry = f"prompt-{i:04d}{sep}tail-{i}"
            assert hist.record(entry)
            assert not hist.record(entry)  # consecutive dedup
            if i == total_unique // 2:
                assert not hist.record(secret_text)
            expected.insert(0, entry)
            del expected[DEFAULT_HISTORY_SIZE:]

        assert hist.count == DEFAULT_HISTORY_SIZE
        reloaded = PennaHistory(path)
        assert reloaded.count == DEFAULT_HISTORY_SIZE
        assert _load_newest_first(reloaded) == expected
        assert secret_payload not in path.read_text(encoding="utf-8")


# ===========================================================================
# 4. 345d1a7, 6d879e7: Monitor streaming chunking & detach (src/penna/tools/bash.py)
# ===========================================================================


@dataclass
class _FakeProc:
    returncode: int | None = None


@dataclass
class _FakeTree:
    killed: bool = False

    def kill(self) -> None:
        self.killed = True


def _make_job(
    jm: JobManager,
    job_id: str,
    *,
    monitor: Monitor | None = None,
    agent: str = "lead",
) -> tuple[Job, _FakeTree]:
    tree = _FakeTree()
    job = Job(
        id=job_id,
        command="fake-cmd",
        agent=agent,
        proc=_FakeProc(),  # type: ignore[arg-type]
        tree=tree,  # type: ignore[arg-type]
        monitor=monitor,
    )
    jm.jobs[job.id] = job
    return job, tree


@PROPS
@given(
    length=st.integers(4 * MONITOR_LINE_CHARS + 1, 4 * MONITOR_LINE_CHARS + 8500),
    cuts=st.lists(st.integers(0, 15000), min_size=1, max_size=20),
    ch=st.sampled_from(["a", "Z", "中", "🚀"]),
)
def test_prop_monitor_long_line_without_newline_emits_bounded_chunks(
    length: int,
    cuts: list[int],
    ch: str,
) -> None:
    """Commit 345d1a7: lines >4000 chars without newlines emit immediately instead of buffering unboundedly."""
    async def run_case() -> None:
        jm = JobManager()
        mon = Monitor(description="long-stream", timeout_s=60.0)
        job, _ = _make_job(jm, "bg_long", monitor=mon)
        payload = ch * length
        chunks = _split_by_cuts(payload, cuts)

        for chunk in chunks:
            jm._monitor_text(job, chunk)
            assert job.monitor is not None
            assert len(job.monitor.partial) <= 4 * MONITOR_LINE_CHARS

        # Must have emitted at least one event BEFORE EOF once >4000 chars arrived without newline.
        assert mon.events >= 1
        assert len(mon.pending) >= 1
        for emitted in mon.pending:
            assert 1 <= len(emitted) <= MONITOR_LINE_CHARS

        jm._monitor_end(job, "")
        notices = jm.drain("lead")
        assert len(notices) >= 1
        for notice in notices:
            for line in notice.tail.splitlines():
                assert 1 <= len(line) <= MONITOR_LINE_CHARS

    asyncio.run(run_case())


@PROPS
@given(
    lines=st.lists(
        st.text(
            alphabet="abcdefghijklmnopqrstuvwxyz0123456789 中文測試αβγ🚀_-:.",
            min_size=1,
            max_size=80,
        ).filter(lambda s: bool(s.strip())),
        min_size=1,
        max_size=12,
    ),
    byte_cuts=st.lists(st.integers(0, 2000), min_size=1, max_size=30),
    crlf=st.booleans(),
)
def test_prop_monitor_split_utf8_byte_chunks_preserve_all_lines_without_loss(
    lines: list[str],
    byte_cuts: list[int],
    crlf: bool,
) -> None:
    """Split UTF-8 multi-byte characters across arbitrary chunk boundaries never corrupt or drop monitor lines."""
    async def run_case() -> None:
        jm = JobManager()
        mon = Monitor(description="utf8-stream", timeout_s=60.0)
        job, _ = _make_job(jm, "bg_utf8", monitor=mon)

        eol = "\r\n" if crlf else "\n"
        raw_bytes = (eol.join(lines) + eol).encode("utf-8")
        n = len(raw_bytes)
        pts = sorted({max(1, min(n - 1, c % n)) for c in byte_cuts if n > 1})
        byte_chunks: list[bytes] = []
        prev = 0
        for pt in pts:
            byte_chunks.append(raw_bytes[prev:pt])
            prev = pt
        byte_chunks.append(raw_bytes[prev:])

        dec = codecs.getincrementaldecoder("utf-8")(errors="replace")
        for bchunk in byte_chunks:
            text = dec.decode(bchunk)
            if text:
                jm._monitor_text(job, text)
        jm._monitor_end(job, dec.decode(b"", final=True))

        notices = jm.drain("lead")
        emitted = [ln for notice in notices for ln in notice.tail.split("\n") if ln]
        assert emitted == lines
        assert all("\ufffd" not in ln for ln in emitted)

    asyncio.run(run_case())


@PROPS
@given(
    pre_lines=st.lists(
        st.text(alphabet="abcdef012345中文", min_size=2, max_size=20),
        min_size=1,
        max_size=5,
    ),
    post_lines=st.lists(
        st.text(alphabet="xyz789中文", min_size=2, max_size=20),
        min_size=1,
        max_size=5,
    ),
)
def test_prop_monitor_detach_stops_events_without_killing_job(
    pre_lines: list[str],
    post_lines: list[str],
) -> None:
    """Commit 6d879e7: detaching an attached monitor stops events without killing the underlying background job."""
    async def run_case() -> None:
        jm = JobManager()
        job, tree = _make_job(jm, "bg_detach", monitor=None)
        jm.attach_monitor(job.id, "watch logs", timeout_s=60.0, agent="lead")
        assert job.monitor is not None and job.monitor.attached

        jm._monitor_text(job, "\n".join(pre_lines) + "\n")
        ok, _msg = jm.detach_monitor(job.id)
        assert ok is True
        assert not tree.killed
        assert not job.done
        assert job.monitor is None

        snap = jm.job_snapshot(job.id)
        assert snap is not None
        assert snap.running is True
        assert snap.is_monitor is False
        assert snap.attached is False

        # Subsequent stdout produces no monitor events or notices.
        jm._monitor_text(job, "\n".join(post_lines) + "\n")
        assert jm.drain("lead") == []

        # Standalone (non-attached) monitor refuses detach without killing the job.
        standalone_mon = Monitor(description="standalone", timeout_s=60.0, attached=False)
        standalone_job, standalone_tree = _make_job(jm, "bg_solo", monitor=standalone_mon)
        ok_solo, _ = jm.detach_monitor(standalone_job.id)
        assert ok_solo is False
        assert not standalone_tree.killed
        assert standalone_job.monitor is standalone_mon
        jm._detach_monitor(standalone_job, emit_notice=False)

    asyncio.run(run_case())


# ===========================================================================
# 5. a8337cf: TaskStore DAG blocker invariants (src/penna/task/store.py)
# ===========================================================================


def _has_cycle(graph: dict[str, list[str]]) -> bool:
    color: dict[str, int] = {}

    def dfs(node: str) -> bool:
        color[node] = 1
        for nxt in graph.get(node, []):
            state = color.get(nxt, 0)
            if state == 1 or (state == 0 and dfs(nxt)):
                return True
        color[node] = 2
        return False

    return any(color.get(n, 0) == 0 and dfs(n) for n in graph)


class TaskStoreDAGStateMachine(RuleBasedStateMachine):
    """Stateful DAG, blocker, and completion invariant checks for TaskStore (commit a8337cf)."""

    task_ids = Bundle("task_ids")

    def __init__(self) -> None:
        super().__init__()
        self._tmpdir = tempfile.TemporaryDirectory(prefix="penna-task-dag-")
        self.store = TaskStore(Path(self._tmpdir.name) / "tasks")
        self.counter = 0

    def teardown(self) -> None:
        self._tmpdir.cleanup()

    @rule(target=task_ids, use_existing_blocker=st.booleans())
    def create_task(self, use_existing_blocker: bool) -> str:
        self.counter += 1
        existing = self.store.list()
        blockers = [existing[-1].id] if (use_existing_blocker and existing) else []
        task = self.store.create(f"task-{self.counter}", blocked_by=blockers)
        return task.id

    @rule(target_id=task_ids, blocker_id=task_ids)
    def add_blocker(self, target_id: str, blocker_id: str) -> None:
        tasks = {t.id: t for t in self.store.list()}
        if target_id not in tasks or blocker_id not in tasks:
            return
        t = tasks[target_id]
        would_cycle = target_id == blocker_id or _has_cycle({
            **{k: list(v.blockedBy) for k, v in tasks.items()},
            target_id: list(dict.fromkeys([*t.blockedBy, blocker_id])),
        })
        open_blocker = tasks[blocker_id].status not in TERMINAL_STATUSES
        if would_cycle or (t.status == "in_progress" and open_blocker):
            with pytest.raises(TaskError):
                self.store.update(target_id, add_blocked_by=[blocker_id])
        else:
            self.store.update(target_id, add_blocked_by=[blocker_id])

    @rule(target_id=task_ids, blocker_id=task_ids)
    def remove_blocker(self, target_id: str, blocker_id: str) -> None:
        tasks = {t.id: t for t in self.store.list()}
        if target_id not in tasks:
            return
        self.store.update(target_id, remove_blocked_by=[blocker_id])

    @rule(target_id=task_ids, new_status=st.sampled_from(STATUSES))
    def update_status(self, target_id: str, new_status: str) -> None:
        tasks = {t.id: t for t in self.store.list()}
        if target_id not in tasks:
            return
        t = tasks[target_id]
        open_blockers = [b for b in t.blockedBy if b not in tasks or tasks[b].status not in TERMINAL_STATUSES]
        active_dependents = [o.id for o in tasks.values() if target_id in o.blockedBy and o.status == "in_progress"]
        must_fail = (
            (t.status == "cancelled" and new_status not in ("pending", "cancelled"))
            or (t.status in TERMINAL_STATUSES and new_status != t.status and bool(active_dependents))
            or (new_status == "completed" and t.status != "completed" and bool(open_blockers))
            or (new_status == "in_progress" and t.status != "in_progress" and bool(open_blockers))
        )
        if must_fail:
            with pytest.raises(TaskError):
                self.store.update(target_id, status=new_status)
            assert self.store.get(target_id).status == t.status
        else:
            updated, _ = self.store.update(target_id, status=new_status)
            assert updated.status == new_status

    @rule(target_id=task_ids)
    def delete_task(self, target_id: str) -> None:
        tasks = {t.id: t for t in self.store.list()}
        if target_id not in tasks:
            return
        self.store.delete(target_id)
        remaining = self.store.list()
        assert all(t.id != target_id for t in remaining)
        assert all(target_id not in t.blockedBy for t in remaining)

    @invariant()
    def check_dag_and_blocker_invariants(self) -> None:
        tasks = {t.id: t for t in self.store.list()}
        graph = {tid: list(t.blockedBy) for tid, t in tasks.items()}
        assert not _has_cycle(graph)
        for tid, t in tasks.items():
            assert tid not in t.blockedBy
            for b in t.blockedBy:
                assert b in tasks
            if t.status == "in_progress":
                assert all(tasks[b].status in TERMINAL_STATUSES for b in t.blockedBy)


TaskStoreDAGStateMachine.TestCase.settings = STATEFUL_PROPS
TestTaskStoreDAGStateMachine = TaskStoreDAGStateMachine.TestCase


@PROPS
@given(
    resolutions=st.lists(st.sampled_from(["cancelled", "deleted", "completed"]), min_size=1, max_size=5),
)
def test_prop_task_store_open_blocker_refuses_completion_and_cancel_or_delete_unblocks(
    resolutions: list[str],
) -> None:
    """Commit a8337cf: open blocker refuses completion; cancelling or deleting every blocker unblocks dependent."""
    with tempfile.TemporaryDirectory(prefix="penna-task-unblock-") as tmp:
        store = TaskStore(Path(tmp) / "tasks")
        blocker_ids = [store.create(f"blocker-{i}").id for i in range(len(resolutions))]
        dependent = store.create("dependent", blocked_by=blocker_ids)

        for idx, action in enumerate(resolutions):
            # While at least one blocker is still open, dependent cannot start or complete.
            with pytest.raises(TaskError):
                store.update(dependent.id, status="completed")
            with pytest.raises(TaskError):
                store.update(dependent.id, status="in_progress")
            assert "(blocked by " in store.get(dependent.id).line(store=store)

            bid = blocker_ids[idx]
            if action == "deleted":
                store.delete(bid)
            else:
                store.update(bid, status=action)

        # Once all blockers are cancelled, deleted, or completed, dependent is unblocked.
        dep_now = store.get(dependent.id)
        assert "(blocked by " not in dep_now.line(store=store)
        started, _ = store.update(dependent.id, status="in_progress")
        assert started.status == "in_progress"
        done, _ = store.update(dependent.id, status="completed")
        assert done.status == "completed"


# ===========================================================================
# 6. 39a9dfa: AgentRegistry state machine (src/penna/runtime/agent_registry.py)
# ===========================================================================


class AgentRegistryStateMachine(RuleBasedStateMachine):
    """Stateful checks for AgentRegistry finished cap (20), running preservation, and stop-before-start."""

    def __init__(self) -> None:
        super().__init__()
        self.registry = AgentRegistry()
        self.seq = 0
        self.main_attached = False
        self.running: set[str] = set()
        self.stopped_before_start: set[str] = set()
        self.failed: set[str] = set()
        self.all_names: list[str] = []
        self._ended_flags: dict[str, list[str | None]] = {}
        self._background_names: set[str] = set()

    @rule()
    def attach_main(self) -> None:
        self.registry.attach_main(UsageTracker(), model="primary")
        self.main_attached = True

    @rule(background=st.booleans())
    def start_agent(self, background: bool) -> None:
        self.seq += 1
        name = f"sub{self.seq}"
        flag: list[str | None] = [None]
        self._ended_flags[name] = flag

        def _stop(f: list[str | None] = flag) -> bool:
            if f[0] is not None:
                return False
            f[0] = STOPPED
            return True

        entry = self.registry.start(name, background=background, usage=UsageTracker(), stop=_stop)
        if background:
            entry.ended = lambda f=flag: f[0]
            self._background_names.add(name)
        self.running.add(name)
        self.all_names.append(name)

    @rule(idx=st.integers(0, 50), kind=st.sampled_from(["call", "result", "turn"]))
    @precondition(lambda self: bool(self.all_names))
    def observe_event(self, idx: int, kind: str) -> None:
        name = self.all_names[idx % len(self.all_names)]
        if kind == "call":
            self.registry.observe(name, ev.ToolCall(id="c1", name="Read", args={"path": "a.py"}))
        elif kind == "result":
            self.registry.observe(name, ev.ToolResult(tool_call_id="c1", name="Read", content="ok"))
        else:
            self.registry.observe(name, ev.TurnStart(turn=1))
        assert len(self.registry.transcript(name)) <= LOG_LIMIT

    @rule(idx=st.integers(0, 50), status=st.sampled_from([DONE, STOPPED, FAILED]))
    @precondition(lambda self: bool(self.running))
    def finish_agent(self, idx: int, status: str) -> None:
        candidates = sorted(self.running)
        name = candidates[idx % len(candidates)]
        self.registry.finish(name, status)
        self.running.discard(name)
        self.stopped_before_start.discard(name)
        if status == FAILED:
            self.failed.add(name)

    @rule(batch=st.integers(5, 12), status=st.sampled_from([DONE, STOPPED]))
    def finish_burst(self, batch: int, status: str) -> None:
        """Exercise eviction past KEEP_FINISHED (20) while other agents remain running."""
        for _ in range(batch):
            self.seq += 1
            name = f"burst{self.seq}"
            self.registry.start(name, usage=UsageTracker())
            self.registry.finish(name, status)
            self.all_names.append(name)

    @rule(idx=st.integers(0, 50))
    @precondition(lambda self: bool(self.running))
    def stop_background_before_start(self, idx: int) -> None:
        """Simulate commit 39a9dfa: stop() sets backing killed state without finish() ever running."""
        candidates = sorted(self.running)
        name = candidates[idx % len(candidates)]
        # Ensure ended callback is wired (as subagent.py does for background agents).
        if name not in self._ended_flags:
            return
        stopped = self.registry.stop(name)
        if stopped and name in self._background_names:
            self.running.discard(name)
            self.stopped_before_start.add(name)

    @rule(idx=st.integers(0, 50), try_main=st.booleans())
    def clear_agent(self, idx: int, try_main: bool) -> None:
        if try_main:
            self.registry.clear(MAIN)
            return
        if not self.all_names:
            return
        name = self.all_names[idx % len(self.all_names)]
        self.registry.clear(name)
        if name not in self.running and name not in self.stopped_before_start:
            self.failed.discard(name)

    @invariant()
    def check_retention_running_and_stop_before_start(self) -> None:
        now = time.monotonic()
        rows = self.registry.snapshot(now)
        by_name = {r.name: r for r in rows}

        # 1. Finished (DONE/STOPPED) count never exceeds KEEP_FINISHED (20).
        finished_rows = [r for r in rows if r.status in (DONE, STOPPED)]
        assert len(finished_rows) <= KEEP_FINISHED == 20

        # 2. Main, when attached, is always first and never cleared.
        if self.main_attached:
            assert rows and rows[0].name == MAIN

        # 3. Running agents are never evicted or cleared.
        for name in self.running:
            assert name in by_name
            assert by_name[name].status == RUNNING

        # 4. Stop-before-start agents NEVER stick in RUNNING once snapshot(now) runs.
        for name in list(self.stopped_before_start):
            if name in by_name:
                assert by_name[name].status != RUNNING
                assert by_name[name].stoppable is False
        self.stopped_before_start.clear()

        # 5. Failed agents remain visible even past DONE_VISIBLE_S, while DONE/STOPPED hide.
        future_rows = self.registry.snapshot(now + DONE_VISIBLE_S + 5.0)
        assert all(r.status not in (DONE, STOPPED) for r in future_rows)
        future_names = {r.name for r in future_rows}
        for name in self.running | self.failed:
            assert name in future_names


AgentRegistryStateMachine.TestCase.settings = STATEFUL_PROPS
TestAgentRegistryStateMachine = AgentRegistryStateMachine.TestCase


# ===========================================================================
# 7. c7b5442, 0292305: CheckpointManager (src/penna/permission/checkpoint.py)
# ===========================================================================

_CP_ROOT = Path(tempfile.mkdtemp(prefix="penna-cp-v3-")).resolve()
atexit.register(shutil.rmtree, _CP_ROOT, ignore_errors=True)
_CP_SHARED_REPO: Path | None = None

_CP_USER_FILES = ["a.txt", "src/mod.py", "docs/readme.md", ".penna/settings.json", "nested/file.txt"]
_CP_TRACE_FILES = [
    ".penna/traces/run1/events.jsonl",
    ".penna/traces/run1/outputs/1-Bash.txt",
    "sub/.penna/traces/run2/events.jsonl",
]
_CP_CONTENT = st.text(alphabet="abcxyz012345 中文\n", min_size=1, max_size=30)


def _get_shared_repo() -> Path:
    global _CP_SHARED_REPO
    if _CP_SHARED_REPO is None:
        repo = _CP_ROOT / "shared_repo"
        repo.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "init", "-q"], cwd=repo, check=True, capture_output=True)
        _CP_SHARED_REPO = repo
    for child in list(_CP_SHARED_REPO.iterdir()):
        if child.name == ".git":
            continue
        if child.is_dir():
            shutil.rmtree(child)
        else:
            child.unlink()
    return _CP_SHARED_REPO


def _write_files(root: Path, files: dict[str, str]) -> None:
    for rel, content in files.items():
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")


def _read_tree(root: Path) -> dict[str, str]:
    return {
        p.relative_to(root).as_posix(): p.read_text(encoding="utf-8")
        for p in root.rglob("*")
        if p.is_file() and ".git" not in p.relative_to(root).parts
    }


def _is_trace_path(rel: str) -> bool:
    parts = rel.split("/")
    return any(parts[i] == ".penna" and i + 1 < len(parts) and parts[i + 1] == "traces" for i in range(len(parts)))


@pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")
@PROPS
@given(
    initial_user=st.dictionaries(st.sampled_from(_CP_USER_FILES), _CP_CONTENT, min_size=1, max_size=4),
    initial_traces=st.dictionaries(st.sampled_from(_CP_TRACE_FILES), _CP_CONTENT, max_size=3),
    user_edits=st.dictionaries(
        st.sampled_from(_CP_USER_FILES + ["created.txt", "nested/new.py"]),
        st.one_of(_CP_CONTENT, st.none()),
        min_size=1,
        max_size=4,
    ),
    trace_edits_before=st.dictionaries(
        st.sampled_from(_CP_TRACE_FILES + [".penna/traces/run3/events.jsonl"]),
        _CP_CONTENT,
        max_size=2,
    ),
    trace_edits_after=st.dictionaries(
        st.sampled_from(_CP_TRACE_FILES + [".penna/traces/run4/events.jsonl"]),
        _CP_CONTENT,
        max_size=2,
    ),
)
def test_prop_checkpoint_forward_rewind_and_undo_restore_roundtrip_preserves_traces(
    initial_user: dict[str, str],
    initial_traces: dict[str, str],
    user_edits: dict[str, str | None],
    trace_edits_before: dict[str, str],
    trace_edits_after: dict[str, str],
) -> None:
    """Commits c7b5442 & 0292305: forward rewind + undo restore round-trip preserves .penna/traces and skips undo on latest."""
    repo = _get_shared_repo()
    _write_files(repo, {**initial_user, **initial_traces})
    mgr = CheckpointManager(repo)

    cp1 = mgr.snapshot("turn-1", turn=1, msg_index=0)
    assert cp1 is not None and cp1.msg_index == 0 and not cp1.undo

    # Mutate user files and trace files.
    for rel, content in user_edits.items():
        if content is None:
            (repo / rel).unlink(missing_ok=True)
        else:
            _write_files(repo, {rel: content})
    _write_files(repo, trace_edits_before)

    pre_rewind = _read_tree(repo)
    pre_rewind_user = {k: v for k, v in pre_rewind.items() if not _is_trace_path(k)}
    pre_rewind_traces = {k: v for k, v in pre_rewind.items() if _is_trace_path(k)}

    # 1. Forward rewind to latest with undo snapshot.
    res = mgr.restore(None, undo_label="rewind 前的狀態", undo_turn=2)
    assert res.problem == ""
    assert res.checkpoint == cp1
    assert res.undo is not None and res.undo.undo is True

    after_rewind = _read_tree(repo)
    assert {k: v for k, v in after_rewind.items() if not _is_trace_path(k)} == initial_user
    assert {k: v for k, v in after_rewind.items() if _is_trace_path(k)} == pre_rewind_traces

    # 2. Repeated restore(None) skips undo checkpoints and targets cp1 again.
    _write_files(repo, trace_edits_after)
    latest_traces = {k: v for k, v in _read_tree(repo).items() if _is_trace_path(k)}
    res_again = mgr.restore(None)
    assert res_again.problem == ""
    assert res_again.checkpoint == cp1

    # 3. Restoring the undo checkpoint recovers the exact pre-rewind user tree while keeping latest traces.
    res_undo = mgr.restore(res.undo.id)
    assert res_undo.problem == ""
    assert res_undo.checkpoint == res.undo
    after_undo = _read_tree(repo)
    assert {k: v for k, v in after_undo.items() if not _is_trace_path(k)} == pre_rewind_user
    assert {k: v for k, v in after_undo.items() if _is_trace_path(k)} == latest_traces


@PROPS
@given(
    cp_id=st.integers(1, 500),
    tree_sha=st.text(alphabet="0123456789abcdef", min_size=40, max_size=40),
    label=st.text(alphabet="abc123 中文_-", max_size=24),
    turn=st.integers(0, 100),
    undo=st.booleans(),
    msg_index=st.one_of(st.none(), st.integers(0, 500)),
)
def test_prop_checkpoint_record_from_record_and_adopt_roundtrip(
    cp_id: int,
    tree_sha: str,
    label: str,
    turn: int,
    undo: bool,
    msg_index: int | None,
) -> None:
    """Commit 0292305: Checkpoint.record/from_record/adopt preserve metadata and reject invalid records."""
    cp = Checkpoint(
        id=cp_id,
        tree_sha=tree_sha,
        label=label,
        turn=turn,
        files=("a.txt",),
        file_count=1,
        undo=undo,
        msg_index=msg_index,
    )
    rec = cp.record()
    assert ("msg_index" in rec) == (msg_index is not None)
    assert Checkpoint.from_record(rec) == cp

    # Invalid bool msg_index or non-hex tree_sha must be rejected cleanly.
    assert Checkpoint.from_record({**rec, "msg_index": True}) is None
    assert Checkpoint.from_record({**rec, "tree_sha": "not-hex-zzz"}) is None

    with tempfile.TemporaryDirectory(prefix="penna-cp-nongit-") as tmp:
        mgr = CheckpointManager(Path(tmp))
        mgr.adopt([rec, {"id": 999, "tree_sha": "bad!"}])
        assert mgr.list() == [cp]
        assert mgr.restore(cp_id).problem == NOT_GIT

    if shutil.which("git") is not None:
        repo = _get_shared_repo()
        empty_mgr = CheckpointManager(repo)
        assert empty_mgr.restore(9999).problem == NOT_FOUND
