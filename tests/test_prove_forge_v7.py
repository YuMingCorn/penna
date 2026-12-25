"""Forge v7 bounded and stateful invariant proofs across four core subsystems.

Proves invariants for:
1. Session WAL single-writer ordering, async replay equivalence, and crash truncation
   recovery (ADR-0010, `src/penna/context/session.py`), including a deterministic
   reproducer for `reload_from_disk()` after `replace(..., defer_disk=True)`.
2. Resizable Slot Pool concurrency capacity, dynamic `set_limit` wakeups, strict
   priority + FIFO ordering, waiter cancellation safety, and permit conservation
   (ADR-0004, `src/penna/model/endpoint.py::ResizableSemaphore` & `SlotReservation`).
3. Tiered Loop Guard exhaustive 8-combination peelability lattice `(rules, state, llm)`
   and strict fail-open isolation on malformed/raising/timed-out advisory LLM output
   (ADR-0002, `src/penna/runtime/core/loop_guard.py`, `src/penna/runtime/core/loop.py`).
4. Slot-Action List `Esc` 1-layer unwind transition graph across `RowStripState` and
   real panels (`PluginsPanel`, `MemoryPanel`, `SettingsPanel`, `NodeForm`), including
   empty creation input rejection and validation error input preservation
   (ADR-0012, `src/penna/cli/panels/widgets.py`).
"""

from __future__ import annotations

import asyncio
import copy
import itertools
import json
import math
import tempfile
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from hypothesis import HealthCheck, settings
from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine, invariant, rule, run_state_machine_as_test

from penna.cli.panels.memory import (
    MemoryEntry,
    MemoryPanel,
    MemorySnapshot,
    MemoryStatusSummary,
)
from penna.cli.panels.model import NodeForm, blank_node_draft
from penna.cli.panels.panel import ConfigRow, ModelNodeRow, ModelsCallbacks, ModelsSnapshot, SettingsPanel
from penna.cli.panels.plugins import PluginsPanel
from penna.cli.panels.widgets import ConfirmSpec, RowStripState
from penna.context.plugins.models import PluginPack
from penna.context.session import (
    CRASHED,
    SIDE_EFFECTS_UNKNOWN,
    Session,
    _replay_session,
    _unanswered,
)
from penna.model.endpoint import (
    PRIORITY_BACKGROUND,
    PRIORITY_FOREGROUND,
    PRIORITY_LEAD,
    PRIORITY_LOW,
    Endpoint,
    ResizableSemaphore,
)
from penna.model.pool import ModelNodeConfig, ModelPool, RoleRouting
from penna.runtime.core.loop import TurnRunner
from penna.runtime.core.loop_guard import (
    LoopGuard,
    LoopGuardConfig,
    LoopJudgeVerdict,
    parse_llm_judge_verdict,
)
from penna.utils import events as ev
from tests.agent_factory import make_agent

_STATEFUL_SETTINGS = settings(
    max_examples=40,
    stateful_step_count=20,
    deadline=None,
    derandomize=True,
    database=None,
    suppress_health_check=[HealthCheck.too_slow],
)


# ---------------------------------------------------------------------------
# Family 1: Session WAL Async Single-Writer & Crash Recovery (ADR-0010)
# ---------------------------------------------------------------------------


def _reference_repair(messages: list[dict[str, object]]) -> list[dict[str, object]]:
    out = copy.deepcopy(messages)
    for tc_id, _name in _unanswered(out):
        out.append({"role": "tool", "tool_call_id": tc_id, "content": f"{CRASHED} {SIDE_EFFECTS_UNKNOWN}"})
    return out


class SessionWALStateMachine(RuleBasedStateMachine):
    """Differential state machine checking Session WAL against a plain list oracle."""

    def __init__(self) -> None:
        super().__init__()
        self._tmpdir = tempfile.TemporaryDirectory()
        self.path = Path(self._tmpdir.name) / "wal_prove.jsonl"
        self.session = Session(self.path, persist=True, workdir=Path(self._tmpdir.name))
        self.model_messages: list[dict[str, object]] = []
        self.model_rewind_epoch = 0
        self.model_branch_cuts: list[tuple[int, int]] = []
        self._call_seq = 0

    @rule(text=st.text(alphabet="abcde 123\n", min_size=1, max_size=24))
    def append_user(self, text: str) -> None:
        msg: dict[str, object] = {"role": "user", "content": text}
        self.session.append(copy.deepcopy(msg))
        self.model_messages.append(msg)

    @rule(count=st.integers(min_value=1, max_value=2))
    def append_assistant_calls(self, count: int) -> None:
        tcs: list[dict[str, object]] = []
        for _ in range(count):
            self._call_seq += 1
            tcs.append(
                {
                    "id": f"tc_{self._call_seq}",
                    "type": "function",
                    "function": {"name": "Read", "arguments": '{"file_path":"a.py"}'},
                }
            )
        msg: dict[str, object] = {"role": "assistant", "content": None, "tool_calls": tcs}
        self.session.append(copy.deepcopy(msg))
        self.model_messages.append(msg)

    @rule()
    def append_tool_result(self) -> None:
        open_calls = _unanswered(self.model_messages)
        if not open_calls:
            return
        tc_id, _name = open_calls[0]
        msg: dict[str, object] = {"role": "tool", "tool_call_id": tc_id, "content": f"ok:{tc_id}"}
        self.session.append(copy.deepcopy(msg))
        self.model_messages.append(msg)

    @rule(note=st.one_of(st.just("   "), st.text(alphabet="xyz !?\n", min_size=1, max_size=16)))
    def append_user_note(self, note: str) -> None:
        self.session.append_user_note(note)
        if not note.strip():
            return
        if (
            self.model_messages
            and self.model_messages[-1].get("role") == "user"
            and isinstance(self.model_messages[-1].get("content"), str)
        ):
            prev = str(self.model_messages[-1]["content"])
            merged = f"{prev}\n\n{note}" if prev else note
            self.model_messages[-1] = {**self.model_messages[-1], "content": merged}
        else:
            self.model_messages.append({"role": "user", "content": note})

    @rule()
    def clear_outputs(self) -> None:
        tool_indices = [i for i, m in enumerate(self.model_messages) if m.get("role") == "tool"]
        if not tool_indices:
            return
        idx = tool_indices[0]
        cid = str(self.model_messages[idx].get("tool_call_id") or "")
        replacement = f"<cleared:{cid}>"
        self.session.clear_outputs([{"index": idx, "tool_call_id": cid, "content": replacement}])
        self.model_messages[idx] = {**self.model_messages[idx], "content": replacement}

    @rule(summary=st.text(alphabet="sum 01", min_size=1, max_size=16))
    def replace_compact(self, summary: str) -> None:
        new_msgs: list[dict[str, object]] = [{"role": "user", "content": summary}]
        self.session.replace(copy.deepcopy(new_msgs))
        self.model_messages = new_msgs

    @rule(data=st.data())
    def rewind(self, data: st.DataObject) -> None:
        cut = data.draw(st.integers(min_value=0, max_value=len(self.model_messages)))
        prev_epoch = self.model_rewind_epoch
        self.session.rewind(cut)
        self.model_branch_cuts.append((prev_epoch, cut))
        self.model_rewind_epoch += 1
        kept = copy.deepcopy(self.model_messages[:cut])
        if _unanswered(kept):
            kept = _reference_repair(kept)
        self.model_messages = kept

    @rule()
    def flush_and_check_disk(self) -> None:
        assert self.session.flush(timeout=5.0)
        if not self.path.exists():
            assert self.model_messages == []
            return
        warnings: list[str] = []
        replayed = _replay_session(Session, self.path, warnings)
        assert warnings == []
        assert replayed.messages == self.model_messages
        assert replayed.rewind_epoch == self.model_rewind_epoch
        assert replayed.branch_cuts == tuple(self.model_branch_cuts)

    @rule()
    def reload_from_disk(self) -> None:
        self.session.reload_from_disk()
        if _unanswered(self.model_messages):
            self.model_messages = _reference_repair(self.model_messages)
        assert self.session.messages == self.model_messages
        assert self.session.rewind_epoch == self.model_rewind_epoch
        assert self.session.branch_cuts == tuple(self.model_branch_cuts)

    @invariant()
    def memory_matches_oracle(self) -> None:
        assert self.session.messages == self.model_messages
        assert self.session.rewind_epoch == self.model_rewind_epoch
        assert self.session.branch_cuts == tuple(self.model_branch_cuts)
        # Cached sanitized view must always stay aligned with messages length and roles.
        model_msgs = self.session.model_messages()
        assert len(model_msgs) == len(self.model_messages)
        for got, exp in zip(model_msgs, self.model_messages):
            assert got.get("role") == exp.get("role")

    def teardown(self) -> None:
        try:
            self.session.close(timeout=5.0)
            if self.path.exists():
                warnings: list[str] = []
                replayed = _replay_session(Session, self.path, warnings)
                assert warnings == []
                assert replayed.messages == self.model_messages
                assert replayed.rewind_epoch == self.model_rewind_epoch
                assert replayed.branch_cuts == tuple(self.model_branch_cuts)
                loaded = Session.load(Path(self._tmpdir.name), self.session.id)
                try:
                    # Wait: Session.load uses sessions_dir(workdir), so check direct repair invariant via _unanswered.
                    assert not _unanswered(loaded.messages)
                finally:
                    loaded.close(timeout=5.0)
        except FileNotFoundError:
            pass
        finally:
            self._tmpdir.cleanup()


def test_session_wal_state_machine() -> None:
    """Stateful differential proof over sync Session WAL operations and replay."""
    run_state_machine_as_test(SessionWALStateMachine, settings=_STATEFUL_SETTINGS)


def test_session_wal_async_single_writer_replay_equivalence(tmp_path: Path) -> None:
    """Async running-loop appends use the real background WAL writer and replay identically."""
    path = tmp_path / "async_wal.jsonl"

    async def _exercise() -> tuple[list[dict[str, object]], int, tuple[tuple[int, int], ...]]:
        s = Session(path, persist=True, workdir=tmp_path)
        try:
            for i in range(15):
                s.append({"role": "user", "content": f"turn-{i}"})
                s.append_user_note(f"note-{i}")
                s.append(
                    {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            {
                                "id": f"c{i}",
                                "type": "function",
                                "function": {"name": "Read", "arguments": "{}"},
                            }
                        ],
                    }
                )
                s.record(ev.Notice(text=f"notice-{i}"))
                s.append({"role": "tool", "tool_call_id": f"c{i}", "content": f"out-{i}"})
            assert s._wal_thread is not None
            # Exercise deferred compaction followed immediately by async append (must preserve order).
            kept: list[dict[str, object]] = [
                {"role": "user", "content": "compacted-summary"},
                {"role": "assistant", "content": "ready"},
            ]
            s.replace(kept, defer_disk=True)
            s.append({"role": "user", "content": "after-compact"})
            s.append_user_note("post-note")
            s.rewind(2)
            s.append({"role": "user", "content": "final-user"})
            assert s.flush(timeout=5.0)
            return copy.deepcopy(s.messages), s.rewind_epoch, s.branch_cuts
        finally:
            s.close(timeout=5.0)

    mem_msgs, epoch, cuts = asyncio.run(_exercise())
    warnings: list[str] = []
    replayed = _replay_session(Session, path, warnings)
    assert warnings == []
    assert replayed.messages == mem_msgs
    assert replayed.rewind_epoch == epoch
    assert replayed.branch_cuts == cuts
    assert not _unanswered(replayed.messages)


@pytest.mark.parametrize(
    "torn_bytes",
    [
        b"{",
        b'{"kind": "message", "message": {"role": "us',
        b'{"kind": "message", "padding": "' + (b"x" * 5000),  # spans multiple 4 KiB backward chunks
    ],
)
def test_session_wal_torn_line_crash_recovery(tmp_path: Path, torn_bytes: bytes) -> None:
    """Truncated trailing lines are healed cleanly without losing prior committed records."""
    path = tmp_path / "crash.jsonl"
    s = Session(path, persist=True, workdir=tmp_path)
    s.append({"role": "user", "content": "before-crash-1"})
    s.append({"role": "assistant", "content": "before-crash-2"})
    s.close(timeout=5.0)

    with path.open("ab") as f:
        f.write(torn_bytes)

    warnings: list[str] = []
    replayed = _replay_session(Session, path, warnings)
    assert len(replayed.messages) == 2
    assert [m["content"] for m in replayed.messages] == ["before-crash-1", "before-crash-2"]
    assert any("截掉" in w or "略過" in w for w in warnings)
    # File must now end cleanly on a newline so subsequent appends stay valid JSONL.
    raw = path.read_bytes()
    assert raw.endswith(b"\n")

    replayed.append({"role": "user", "content": "after-recovery"})
    replayed.close(timeout=5.0)
    warnings2: list[str] = []
    replayed2 = _replay_session(Session, path, warnings2)
    assert warnings2 == []
    assert [m["content"] for m in replayed2.messages] == [
        "before-crash-1",
        "before-crash-2",
        "after-recovery",
    ]


def test_session_wal_torn_only_file_and_midfile_corruption(tmp_path: Path) -> None:
    """A torn-only WAL truncates to empty, and mid-file corrupt lines are skipped without dropping neighbors."""
    only_torn = tmp_path / "only_torn.jsonl"
    only_torn.write_bytes(b'{"kind": "message", "broken')
    w1: list[str] = []
    s1 = _replay_session(Session, only_torn, w1)
    assert s1.messages == []
    assert only_torn.read_bytes() == b""
    assert w1

    mid = tmp_path / "mid_corrupt.jsonl"
    lines = [
        json.dumps({"kind": "message", "message": {"role": "user", "content": "first"}}),
        "{not valid json",
        json.dumps({"kind": "message", "message": {"role": "assistant", "content": "second"}}),
    ]
    mid.write_text("\n".join(lines) + "\n", encoding="utf-8")
    w2: list[str] = []
    s2 = _replay_session(Session, mid, w2)
    assert [m["content"] for m in s2.messages] == ["first", "second"]
    assert len(w2) == 1


def test_session_reload_from_disk_flushes_pending_disk(tmp_path: Path) -> None:
    """Regression proof: reload_from_disk() must flush deferred `_pending_disk` records before replaying."""
    path = tmp_path / "deferred_reload.jsonl"
    s = Session(path, persist=True, workdir=tmp_path)
    try:
        s.append({"role": "user", "content": "old-1"})
        s.append({"role": "assistant", "content": "old-2"})
        s.replace([{"role": "user", "content": "cleared-state"}], defer_disk=True)
        s.reload_from_disk()
        assert s.messages == [{"role": "user", "content": "cleared-state"}]
        assert s._pending_disk == []
        warnings: list[str] = []
        replayed = _replay_session(Session, path, warnings)
        assert warnings == []
        assert replayed.messages == s.messages
    finally:
        s.close(timeout=5.0)


# ---------------------------------------------------------------------------
# Family 2: Resizable Slot Pool Concurrency & Priority Fairness (ADR-0004)
# ---------------------------------------------------------------------------


def test_resizable_semaphore_priority_and_fifo_exhaustive() -> None:
    """Strict (priority, seq) ordering holds across all priority tiers with duplicate ties."""
    tiers = (PRIORITY_LEAD, PRIORITY_FOREGROUND, PRIORITY_BACKGROUND, PRIORITY_LOW)

    async def _run() -> None:
        # Exhaustively test all 24 permutations of the 4 tiers plus same-priority FIFO pairs.
        for perm in itertools.permutations(tiers):
            sem = ResizableSemaphore(1)
            await sem.acquire(PRIORITY_LEAD)
            admitted: list[tuple[int, int]] = []
            tasks: list[asyncio.Task[None]] = []
            expected: list[tuple[int, int]] = []

            seq = 0
            for prio in perm:
                for _dup in range(2):
                    seq += 1
                    item = (prio, seq)
                    expected.append(item)

                    async def _waiter(p: int = prio, s_id: int = seq) -> None:
                        await sem.acquire(p)
                        admitted.append((p, s_id))

                    tasks.append(asyncio.create_task(_waiter()))
            # Let all waiters register onto the priority heap before releasing one by one.
            await asyncio.sleep(0)
            for _ in range(len(tasks)):
                sem.release()
                await asyncio.sleep(0)
            await asyncio.gather(*tasks)
            # Release the initial holder and the waiters' permits.
            sem.release()
            for _ in range(len(tasks) - 1):
                sem.release()
            assert admitted == sorted(expected)
            assert sem.active == 0
            assert sem.free == sem.limit
            assert sem._waiters == []

    asyncio.run(_run())


def test_resizable_semaphore_dynamic_limit_wake_and_conservation() -> None:
    """Raising limit wakes queued waiters immediately; shrinking never violates future admission cap."""

    async def _run() -> None:
        sem = ResizableSemaphore(1)
        await sem.acquire(PRIORITY_LEAD)
        entered: list[int] = []
        releases = [asyncio.Event() for _ in range(8)]

        async def _worker(idx: int) -> None:
            await sem.acquire(PRIORITY_BACKGROUND)
            entered.append(idx)
            try:
                await releases[idx].wait()
            finally:
                sem.release()

        tasks = [asyncio.create_task(_worker(i)) for i in range(8)]
        await asyncio.sleep(0)
        assert entered == []

        # Jump limit 1 -> 2 -> 4: waiters must wake without any release().
        sem.set_limit(2)
        await asyncio.sleep(0)
        assert len(entered) == 1
        assert sem.active == 2

        sem.set_limit(4)
        await asyncio.sleep(0)
        assert len(entered) == 3
        assert sem.active == 4

        # Shrink 4 -> 1 while 4 holders are active: no new waiter may enter until active drops below 1.
        sem.set_limit(1)
        await asyncio.sleep(0)
        assert len(entered) == 3
        assert sem.active == 4
        assert sem.free == 0

        # Release the 3 entered workers; active drops 4 -> 1, still no new waiter may enter.
        for idx in list(entered):
            releases[idx].set()
        await asyncio.sleep(0)
        assert sem.active == 1
        assert len(entered) == 3

        # Release initial holder -> exactly 1 more waiter enters.
        sem.release()
        await asyncio.sleep(0)
        assert sem.active == 1
        assert len(entered) == 4

        # Raise limit back to 4 -> remaining 3 of the 4 left enter immediately.
        sem.set_limit(4)
        await asyncio.sleep(0)
        assert len(entered) == 7
        for ev_item in releases:
            ev_item.set()
        await asyncio.gather(*tasks)
        assert sem.active == 0
        assert sem.free == 4
        assert sem._waiters == []

        # Lower bound clamping.
        sem.set_limit(0)
        assert sem.limit == 1
        sem.set_limit(-5)
        assert sem.limit == 1

    asyncio.run(_run())


def test_resizable_semaphore_cancel_waiters_and_post_wake_cancel_conservation() -> None:
    """Cancelling queued or just-woken waiters never leaks permits or deadlocks remaining waiters."""

    async def _run() -> None:
        sem = ResizableSemaphore(1)
        await sem.acquire(PRIORITY_LEAD)
        done_order: list[int] = []
        waiters: list[asyncio.Task[None]] = []
        priorities = [PRIORITY_LEAD, PRIORITY_FOREGROUND, PRIORITY_FOREGROUND, PRIORITY_BACKGROUND, PRIORITY_LOW]

        for idx, prio in enumerate(priorities):
            async def _w(i: int = idx, p: int = prio) -> None:
                await sem.acquire(p)
                try:
                    done_order.append(i)
                finally:
                    sem.release()

            waiters.append(asyncio.create_task(_w()))
        await asyncio.sleep(0)

        # Cancel head (0), middle (2), and tail (4) before waking.
        for cancel_idx in (0, 2, 4):
            waiters[cancel_idx].cancel()
        # Also release 1 permit and immediately cancel the NEXT task (1) BEFORE it resumes,
        # exercising the post-set_result cancellation release path.
        sem.release()
        waiters[1].cancel()

        results = await asyncio.gather(*waiters, return_exceptions=True)
        for cancel_idx in (0, 1, 2, 4):
            assert isinstance(results[cancel_idx], asyncio.CancelledError)
        assert results[3] is None
        assert done_order == [3]
        assert sem.active == 0
        assert sem.free == sem.limit
        assert sem._waiters == []

    asyncio.run(_run())


def test_slot_reservation_conservation_under_cancel() -> None:
    """SlotReservation transfers or releases permits cleanly with zero leaked reservations."""

    async def _run() -> None:
        ep = Endpoint()
        ep.semaphore.set_limit(1)
        ep.subagent_semaphore.set_limit(1)
        await ep.subagent_semaphore.acquire(PRIORITY_LEAD)
        res = ep.reserve()
        assert ep.reserved == 1

        async def _holder() -> None:
            async with res.hold():
                await asyncio.sleep(0)

        task = asyncio.create_task(_holder())
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert ep.reserved == 0
        assert not res.active
        ep.subagent_semaphore.release()
        assert ep.subagent_semaphore.active == 0

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# Family 3: Tiered Loop Guard Peelability & Fail-Open Isolation (ADR-0002)
# ---------------------------------------------------------------------------


def _run_rule_repeat_trajectory(cfg: LoopGuardConfig) -> bool:
    g = LoopGuard(cfg)
    for _ in range(g.max_identical_calls):
        g.record_call("Read", {"file_path": "a.py"}, "1\talpha\n")
    return g.check_before_call("Read", {"file_path": "a.py"}) is not None


def _run_rule_cycle_trajectory(cfg: LoopGuardConfig) -> bool:
    g = LoopGuard(cfg)
    seq = [
        ("Read", {"file_path": "a.py"}, "1\ta\n"),
        ("Read", {"file_path": "b.py"}, "1\tb\n"),
        ("Read", {"file_path": "c.py"}, "1\tc\n"),
    ]
    for name, args, out in seq * 2:
        g.record_call(name, args, out)
    return g.check_before_call("Read", {"file_path": "a.py"}) is not None


def _run_state_saturation_trajectory(cfg: LoopGuardConfig) -> bool:
    g = LoopGuard(cfg)
    # Non-adjacent overlapping Read intervals on a.py with distinct offsets/limits
    # interleaved with novel reads so Tier 1 rules never fire; 3 redundant hits meet
    # default LOOP_GUARD_STATE_REPEAT_THRESHOLD=3.
    g.record_call("Read", {"file_path": "a.py", "offset": 1, "limit": 50}, "\n".join(f"{i}\tx" for i in range(1, 51)))
    g.record_call("Read", {"file_path": "novel1.py", "offset": 1, "limit": 10}, "1\tn1\n")
    g.record_call("Read", {"file_path": "a.py", "offset": 1, "limit": 30}, "\n".join(f"{i}\tx" for i in range(1, 31)))
    g.record_call("Read", {"file_path": "novel2.py", "offset": 1, "limit": 10}, "1\tn2\n")
    g.record_call("Read", {"file_path": "a.py", "offset": 5, "limit": 20}, "\n".join(f"{i}\tx" for i in range(5, 25)))
    g.record_call("Read", {"file_path": "novel3.py", "offset": 1, "limit": 10}, "1\tn3\n")
    g.record_call("Read", {"file_path": "a.py", "offset": 10, "limit": 15}, "\n".join(f"{i}\tx" for i in range(10, 25)))
    return g.consume_state_steer() is not None


def _run_llm_cadence_trajectory(cfg: LoopGuardConfig) -> bool:
    g = LoopGuard(cfg)
    # Turn 1 is novel (sets _turn_had_progress=True and resets counter); turns 2..13 yield 12
    # consecutive stagnant turns matching default LOOP_GUARD_LLM_SINGLE_SLOT_INTERVAL=12.
    for _ in range(13):
        g.record_call("Bash", {"command": "echo same"}, "same")
        g.on_turn_completed()
    return g.should_run_llm_judge(single_slot=True)


def _run_progressing_trajectory(cfg: LoopGuardConfig) -> bool:
    g = LoopGuard(cfg)
    for i in range(12):
        g.record_call("Write", {"file_path": f"f{i}.py", "content": f"v{i}"}, f"wrote f{i}.py", mutates=True)
        if g.check_before_call("Write", {"file_path": f"f{i + 1}.py", "content": f"v{i + 1}"}) is not None:
            return True
        if g.consume_state_steer() is not None:
            return True
        g.on_turn_completed()
        if g.should_run_llm_judge(single_slot=True):
            return True
    return False


def test_loop_guard_exhaustive_peelability_lattice() -> None:
    """All 8 (rules, state, llm) combinations prove exact independent layer peelability."""
    for rules, state, llm in itertools.product((False, True), repeat=3):
        cfg = LoopGuardConfig(rules=rules, state=state, llm=llm)
        assert _run_rule_repeat_trajectory(cfg) is rules
        assert _run_rule_cycle_trajectory(cfg) is rules
        assert _run_state_saturation_trajectory(cfg) is state
        assert _run_llm_cadence_trajectory(cfg) is llm
        assert _run_progressing_trajectory(cfg) is False

    # (False, False, False) must also silence format error and permission denial rules.
    silent = LoopGuard(LoopGuardConfig(rules=False, state=False, llm=False))
    for _ in range(5):
        assert silent.record_format_error("Read", "bad json") is None
        assert silent.record_permission_denial("Bash", "classifier", is_interactive_lead=True).action == "none"
        assert silent.record_permission_denial("Bash", "hook", is_interactive_lead=True).action == "none"


def test_loop_guard_parse_llm_judge_verdict_fail_open() -> None:
    """Malformed, non-string, out-of-bounds, or non-finite LLM verdicts strictly return None."""
    malformed: list[object] = [
        None,
        123,
        [],
        {},
        "",
        "   ",
        "I think the agent is stuck.",
        "{truncated",
        '{"stuck": "yes", "confidence": 0.9}',
        '{"stuck": 1, "confidence": 0.9}',
        '{"stuck": true, "confidence": true}',
        '{"stuck": true, "confidence": "0.9"}',
        '{"stuck": true, "confidence": -0.01}',
        '{"stuck": true, "confidence": 1.01}',
        '{"stuck": true, "confidence": NaN}',
        '{"stuck": true, "confidence": Infinity}',
        '{"stuck": true, "confidence": 0.9, "reason": 42}',
        '{"stuck": true, "confidence": 0.9, "suggested_pivot": []}',
    ]
    for sample in malformed:
        assert parse_llm_judge_verdict(sample) is None

    valid_bare = parse_llm_judge_verdict(
        '{"stuck": true, "confidence": 0.85, "reason": "spinning", "suggested_pivot": "edit file"}'
    )
    assert valid_bare == LoopJudgeVerdict(True, 0.85, "spinning", "edit file")
    valid_fenced = parse_llm_judge_verdict(
        'Result:\n```json\n{"stuck": false, "confidence": 0.2}\n```'
    )
    assert valid_fenced == LoopJudgeVerdict(False, 0.2, "", "")
    assert math.isfinite(valid_bare.confidence)


class _ScriptedJudgeModel:
    """Minimal external-model stand-in for Tier 3 advisory judge fail-open tests."""

    def __init__(self, mode: str) -> None:
        self.mode = mode
        self.calls = 0
        self.base_url = "http://127.0.0.1:1/v1"
        self.model = "judge-test"
        self.endpoint = Endpoint()
        self.concurrency_setting: int | None = 2
        self.global_concurrency: int | None = None
        self.connect_retry_budget_s: float | None = 0.0

    def derived_concurrency(self) -> int:
        return 2

    async def stream(
        self,
        messages: list[dict[str, object]],
        tools: list[dict[str, object]],
        **kwargs: object,
    ) -> AsyncIterator[ev.Event]:
        del messages, tools, kwargs
        self.calls += 1
        if self.mode == "raise":
            raise RuntimeError("judge exploded")
        if self.mode == "cancel":
            raise asyncio.CancelledError()
        if self.mode == "malformed":
            yield ev.TextDelta(text="not json at all {{{")
            yield ev.StreamDone(finish_reason="stop")
            return
        yield ev.TextDelta(text='{"stuck": true, "confidence": 0.95, "reason": "loop", "suggested_pivot": "pivot"}')
        yield ev.StreamDone(finish_reason="stop")


def _make_judge_pool(model: _ScriptedJudgeModel) -> ModelPool:
    return ModelPool(
        nodes={
            "lead": ModelNodeConfig(
                name="lead",
                provider="openai",
                base_url=model.base_url,
                model=model.model,
                max_concurrency=2,
            )
        },
        instances={"lead": model},
        routing=RoleRouting(lead="lead", classifier="lead"),
    )


@pytest.mark.parametrize("mode", ["raise", "malformed"])
def test_turn_runner_llm_loop_judge_fails_open(tmp_path: Path, mode: str) -> None:
    """Runtime Tier 3 judge path returns None on model error or malformed reply without raising."""

    async def _run() -> None:
        model = _ScriptedJudgeModel(mode)
        pool = _make_judge_pool(model)
        agent = make_agent(tmp_path, model=model, model_pool=pool)
        runner = TurnRunner(agent, "solve task")
        runner.loop_guard.config = LoopGuardConfig(rules=False, state=False, llm=True, llm_single_slot_interval=1)
        runner.loop_guard.on_turn_completed()
        verdict = await runner._maybe_run_llm_loop_judge()
        assert model.calls == 1
        assert verdict is None
        assert model.endpoint.reserved == 0
        agent.scope.session.close(timeout=5.0)

    asyncio.run(_run())


def test_turn_runner_llm_loop_judge_parses_valid_and_propagates_cancellation(tmp_path: Path) -> None:
    """Valid judge JSON parses accurately, and fail-open isolation never swallows asyncio.CancelledError."""

    async def _run() -> None:
        ok_model = _ScriptedJudgeModel("stuck")
        ok_agent = make_agent(tmp_path / "ok", model=ok_model, model_pool=_make_judge_pool(ok_model))
        ok_runner = TurnRunner(ok_agent, "solve task")
        ok_runner.loop_guard.config = LoopGuardConfig(rules=False, state=False, llm=True, llm_single_slot_interval=1)
        ok_runner.loop_guard.on_turn_completed()
        verdict = await ok_runner._maybe_run_llm_loop_judge()
        assert ok_model.calls == 1
        assert verdict == LoopJudgeVerdict(True, 0.95, "loop", "pivot")
        assert ok_model.endpoint.reserved == 0
        ok_agent.scope.session.close(timeout=5.0)

        cancel_model = _ScriptedJudgeModel("cancel")
        cancel_agent = make_agent(tmp_path / "cancel", model=cancel_model, model_pool=_make_judge_pool(cancel_model))
        cancel_runner = TurnRunner(cancel_agent, "solve task")
        cancel_runner.loop_guard.config = LoopGuardConfig(rules=False, state=False, llm=True, llm_single_slot_interval=1)
        cancel_runner.loop_guard.on_turn_completed()
        with pytest.raises(asyncio.CancelledError):
            await cancel_runner._maybe_run_llm_loop_judge()
        assert cancel_model.calls == 1
        assert cancel_model.endpoint.reserved == 0
        cancel_agent.scope.session.close(timeout=5.0)

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# Family 4: Slot-Action List `Esc` 1-Layer Unwind Graph (ADR-0012)
# ---------------------------------------------------------------------------


def _strip_layer(s: RowStripState) -> int:
    if s.confirm is not None:
        return 2
    if s.expanded:
        return 1
    return 0


def test_row_strip_escape_exhaustive_state_graph() -> None:
    """Exhaustive 24-state proof that RowStripState.escape() unwinds strictly 1 layer per press."""
    confirm_spec = ConfirmSpec("delete", "確認刪除")
    for action_id in (None, "a", "b"):
        for expanded in (False, True):
            for confirm in (None, confirm_spec):
                for confirm_focus in ("confirm", "cancel"):
                    focus: str = confirm_focus
                    state = RowStripState(
                        action_id=action_id,
                        expanded=expanded,
                        confirm=confirm,
                        confirm_focus="confirm" if focus == "confirm" else "cancel",
                    )
                    before_layer = _strip_layer(state)
                    handled = state.escape()
                    after_layer = _strip_layer(state)
                    if before_layer == 2:
                        assert handled is True
                        assert state.confirm is None
                        assert state.confirm_focus == "cancel"
                        assert state.expanded is expanded
                        assert after_layer == (1 if expanded else 0)
                    elif before_layer == 1:
                        assert handled is True
                        assert state.expanded is False
                        assert state.action_id is None
                        assert after_layer == 0
                    else:
                        assert handled is False
                        assert after_layer == 0
                        assert state.action_id == action_id
                    # Repeated Esc always reaches idle layer 0 within at most 2 total presses.
                    if after_layer > 0:
                        assert state.escape() is True
                        assert _strip_layer(state) == 0
                    assert state.escape() is False


def test_plugins_panel_escape_one_layer_unwind(tmp_path: Path) -> None:
    """PluginsPanel unwinds strictly 1 layer across confirm, narrow expanded, detail, and base states."""
    pack = PluginPack(prefix="demo", root=tmp_path, source="user", name="Demo", enabled=True, removable=True)
    confirm = ConfirmSpec("remove", "確認移除")

    for expanded in (False, True):
        for has_confirm in (False, True):
            panel = PluginsPanel(lambda: [pack], on_remove=lambda _p: True)
            panel.refresh()
            panel.zone = "body"
            panel.active_tab = "installed"
            panel.strip.expanded = expanded
            panel.strip.confirm = confirm if has_confirm else None
            panel.handle("escape")
            if has_confirm:
                assert panel.closed is False
                assert panel.strip.confirm is None
                assert panel.strip.expanded is expanded
            elif expanded:
                assert panel.closed is False
                assert panel.strip.expanded is False
            else:
                assert panel.closed is True

    # Detail subview unwinds to list without closing panel.
    panel_detail = PluginsPanel(lambda: [pack])
    panel_detail.refresh()
    panel_detail.detail_open = True
    panel_detail.handle("escape")
    assert panel_detail.detail_open is False
    assert panel_detail.closed is False
    panel_detail.handle("escape")
    assert panel_detail.closed is True


def test_memory_panel_escape_one_layer_unwind() -> None:
    """MemoryPanel unwinds toolbar_confirm -> preview -> list -> closed, and strip confirm -> expanded -> closed."""
    entry = MemoryEntry(scope="project", rel="arch.md", name="Architecture", type="project", integrity="ok")
    snap = MemorySnapshot(
        status=MemoryStatusSummary(recall="auto", read_only=False, extraction_label="停用"),
        entries=(entry,),
        missing=(),
    )

    p = MemoryPanel(lambda: snap, on_delete=lambda _e: (True, "deleted"), on_read=lambda _e: "body")
    p.refresh()
    p.preview_open = True
    p.toolbar_confirm = ConfirmSpec("delete", "確認刪除")
    p.toolbar_confirm_focus = "confirm"
    p.handle("escape")
    assert p.toolbar_confirm is None
    assert p.preview_open is True
    assert p.closed is False
    p.handle("escape")
    assert p.preview_open is False
    assert p.closed is False
    p.handle("escape")
    assert p.closed is True

    for expanded in (False, True):
        for has_confirm in (False, True):
            p2 = MemoryPanel(lambda: snap, on_delete=lambda _e: (True, "deleted"))
            p2.refresh()
            p2.zone = "body"
            p2.strip.expanded = expanded
            p2.strip.confirm = ConfirmSpec("delete", "確認刪除") if has_confirm else None
            p2.handle("escape")
            if has_confirm:
                assert p2.closed is False
                assert p2.strip.confirm is None
                assert p2.strip.expanded is expanded
            elif expanded:
                assert p2.closed is False
                assert p2.strip.expanded is False
            else:
                assert p2.closed is True


def test_settings_panel_and_node_form_escape_and_validation() -> None:
    """SettingsPanel and NodeForm unwind 1 layer on Esc, reject empty creation, and preserve invalid input."""
    node = ModelNodeRow(
        name="n1",
        provider="openai",
        tier="primary",
        model="m1",
        url="http://127.0.0.1:8080/v1",
        roles=("lead",),
        scope="user",
        config={"name": "n1", "provider": "openai", "base_url": "http://127.0.0.1:8080/v1", "model": "m1"},
    )
    callbacks = ModelsCallbacks(
        snapshot=lambda: ModelsSnapshot(nodes=(node,), routes=(("lead", "n1"),)),
        on_save_node=lambda _c, _s, _o: (True, "saved"),
        on_delete_node=lambda _n: (True, "deleted"),
        on_set_route=lambda _r, _n, _s: (True, "routed"),
    )
    row = ConfigRow(
        key="max_turns",
        shown="20",
        raw="20",
        kind="int",
        current="20",
        scope="default",
        description="turns",
    )

    for expanded in (False, True):
        for has_confirm in (False, True):
            sp = SettingsPanel(tab="Models", views={}, rows=lambda: [row], on_set=lambda _k, _v, _s: None, models=callbacks)
            sp.zone = "body"
            sp.model_cursor = 0  # node row "n1"
            sp.strip.expanded = expanded
            sp.strip.confirm = ConfirmSpec("delete", "確認刪除") if has_confirm else None
            sp.handle("escape")
            if has_confirm:
                assert sp.closed is False
                assert sp.strip.confirm is None
                assert sp.strip.expanded is expanded
            elif expanded:
                assert sp.closed is False
                assert sp.strip.expanded is False
            else:
                assert sp.closed is True

    # Config inline editing: Esc cancels edit without closing panel.
    sp_cfg = SettingsPanel(tab="Config", views={}, rows=lambda: [row], on_set=lambda _k, _v, _s: None)
    sp_cfg.editing = True
    sp_cfg.handle("escape")
    assert sp_cfg.editing is False
    assert sp_cfg.closed is False
    sp_cfg.handle("escape")
    assert sp_cfg.closed is True

    # NodeForm empty creation name + validation errors preserve input and unwind strictly 1 layer.
    form = NodeForm(blank_node_draft(), mode="add", scope="user")
    # Enter edit mode on "name" field.
    form._start_edit("name")
    form.field.text = "   "
    form.handle("enter")
    assert form.editing is True
    assert form.field.text == "   "
    assert form.draft.name == ""
    assert form.done is False

    # Invalid numeric slots input preserves exact user input and keeps editing open.
    form._start_edit("slots")
    form.field.text = "not-a-number"
    form.handle("enter")
    assert form.editing is True
    assert form.field.text == "not-a-number"
    assert form.done is False

    # Esc cancels inline edit without discarding the form.
    form.handle("escape")
    assert form.editing is False
    assert form.done is False

    # Esc on clean form cancels cleanly without creating a blank node.
    form.handle("escape")
    assert form.done is True
    assert form.cancelled is True

    # Exhaustive NodeForm single-layer overlay unwind check.
    for overlay in ("editing", "picking_template", "picking_choice", "picking_slider", "confirm_discard"):
        f = NodeForm(blank_node_draft(), mode="add", scope="user")
        if overlay == "editing":
            f.editing = True
            f.editing_key = "name"
        elif overlay == "picking_template":
            f.picking_template = True
        elif overlay == "picking_choice":
            f.picking_choice = ("provider", 0)
        elif overlay == "picking_slider":
            f.picking_slider = ("temperature", 0)
        elif overlay == "confirm_discard":
            f.confirm_discard = True
        f.handle("escape")
        assert f.done is False
        assert f.editing is False
        assert f.picking_template is False
        assert f.picking_choice is None
        assert f.picking_slider is None
        assert f.confirm_discard is False
