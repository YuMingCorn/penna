"""Stateful Hypothesis machines and algebraic property tests for Session Inbox, BackgroundTaskRunner, AgentRegistry, and InputRouter."""

from __future__ import annotations

import asyncio
import json
import re
import shutil
import tempfile
from collections.abc import Awaitable, Callable
from pathlib import Path

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from hypothesis.stateful import (
    RuleBasedStateMachine,
    invariant,
    rule,
    run_state_machine_as_test,
)

from penna.cli.input_layer import InputRouter
from penna.context.session import Session, _load_session_unlocked
from penna.context.session_inbox import (
    InboxBackpressureError,
    InboxItem,
    SessionInboxState,
    match_steer_seqs,
)
from penna.runtime.subagent.policy import _CONTROL_TAG_RE, escape_subagent_control_tags
from penna.runtime.subagent.registry import (
    DONE,
    FAILED,
    IDLE,
    QUEUED,
    RUNNING,
    STOPPED,
    AgentRegistry,
)
from penna.task.runner import (
    TERMINAL_STATES,
    BackgroundTaskRunner,
    NoticePriority,
)
from penna.utils.attachments import FileAttachment, PromptInput

_STATEFUL_SETTINGS = settings(
    max_examples=40,
    stateful_step_count=25,
    derandomize=True,
    deadline=None,
    database=None,
    suppress_health_check=[HealthCheck.too_slow, HealthCheck.filter_too_much],
)

_PROPERTY_SETTINGS = settings(
    max_examples=80,
    derandomize=True,
    deadline=None,
    database=None,
)

_TAG_SEQ_RE = re.compile(r"\[#(\d+)\]")
_CONTROL_TAG_NAMES = (
    "system-reminder",
    "task-reminder",
    "after-tool-hook",
    "user-steering",
    "background-task-done",
    "assigned-task",
    "lead-message",
    "subagent-question",
    "barrier-resolved",
    "subagent-escalation",
    "user-prompt-submit-hook",
    "user-shell-command",
)


class SessionInboxWALMachine(RuleBasedStateMachine):
    """Stateful verifier for Session Inbox WAL transitions, HoL FIFO, quarantine, and crash replay."""

    def __init__(self) -> None:
        super().__init__()
        self.tmpdir = Path(tempfile.mkdtemp(prefix="penna_prop_inbox_"))
        self.workdir = self.tmpdir / "ws"
        self.workdir.mkdir()
        self.wal_path = self.tmpdir / "sess-1" / "session.jsonl"
        self.session = Session(self.wal_path, persist=True, workdir=self.workdir)
        self.max_items = 16
        self.prev_committed = 0
        self.prev_last_seq = 0
        self.terminal_seqs: dict[int, str] = {}
        self.seen_tombstone: tuple[str, str] | None = None
        self.quarantined_seqs: set[int] = set()
        self.step_count = 0

    def teardown(self) -> None:
        try:
            self.session.close()
        finally:
            shutil.rmtree(self.tmpdir, ignore_errors=True)

    @rule(
        text=st.text(alphabet="abcde 123\n", min_size=1, max_size=20),
        opt_id=st.sampled_from(["", "opt-1", "opt-2", "opt-3"]),
    )
    def enqueue_plain(self, text: str, opt_id: str) -> None:
        self.step_count += 1
        was_tombstoned = self.session.is_tombstoned
        pre_active = self.session._inbox.active_count()
        pre_opt = self.session._inbox.find_by_optimistic_id(opt_id) if opt_id else None
        try:
            item = self.session.enqueue_inbox(
                text,
                optimistic_id=opt_id,
                max_items=self.max_items,
            )
        except InboxBackpressureError:
            assert not was_tombstoned
            assert pre_opt is None
            assert pre_active >= self.max_items
            return
        except RuntimeError:
            assert was_tombstoned
            return
        assert not was_tombstoned
        if pre_opt is not None:
            assert item.seq == pre_opt.seq

    @rule(
        text=st.text(alphabet="xyz ", min_size=0, max_size=15),
        kind=st.sampled_from(["text", "workspace_ref"]),
        opt_id=st.sampled_from(["", "att-1", "att-2"]),
    )
    def enqueue_attachment(self, text: str, kind: str, opt_id: str) -> None:
        self.step_count += 1
        was_tombstoned = self.session.is_tombstoned
        if kind == "text":
            att = FileAttachment(
                name="note.txt",
                path="",
                media_type="text/plain",
                byte_size=5,
                kind="text",
                inline_text="hello",
            )
            ws_paths: tuple[str, ...] = ()
        else:
            att = FileAttachment(
                name="file.py",
                path="src/file.py",
                media_type="text/x-python",
                byte_size=10,
                kind="workspace_ref",
            )
            ws_paths = ("src/file.py",)
        try:
            item = self.session.enqueue_inbox(
                text,
                attachments=(att,),
                workspace_paths=ws_paths,
                optimistic_id=opt_id,
                max_items=self.max_items,
            )
        except InboxBackpressureError:
            assert not was_tombstoned
            return
        except RuntimeError:
            assert was_tombstoned
            return
        assert not was_tombstoned
        if not opt_id:
            assert not item.is_plain_text

    @rule(
        max_items=st.sampled_from([None, 1, 2, 4]),
        stop_before_delta=st.sampled_from([None, 0, 1, 2]),
    )
    def claim_head_steer(self, max_items: int | None, stop_before_delta: int | None) -> None:
        self.step_count += 1
        pending_before = self.session.pending_inbox(include_recovered=False)
        claimed_before = self.session._inbox.claimed_items()
        stop_before = (
            pending_before[0].seq + stop_before_delta
            if stop_before_delta is not None and pending_before
            else None
        )
        claimed = self.session.claim_inbox_head_steer(
            max_items=max_items,
            stop_before_seq=stop_before,
        )
        for item in claimed:
            assert item.is_plain_text
            assert item.seq not in self.quarantined_seqs
            if stop_before is not None:
                assert item.seq < stop_before
        if claimed:
            seqs = [c.seq for c in claimed]
            assert seqs == sorted(seqs)
            assert seqs == [p.seq for p in pending_before[: len(claimed)]]
            min_claimed_seq = seqs[0]
            earlier_claimed_att = [
                c
                for c in claimed_before
                if c.seq < min_claimed_seq
                and not c.is_plain_text
                and c.seq not in self.quarantined_seqs
            ]
            assert not earlier_claimed_att

    @rule()
    def claim_next_followup(self) -> None:
        self.step_count += 1
        pending_before = self.session.pending_inbox(include_recovered=False)
        item = self.session.claim_inbox_next_followup()
        if not pending_before:
            assert item is None
        else:
            assert item is not None
            assert item.seq == pending_before[0].seq
            assert item.seq not in self.quarantined_seqs

    @rule(seqs=st.lists(st.integers(min_value=0, max_value=25), min_size=0, max_size=5))
    def ack_seqs(self, seqs: list[int]) -> None:
        self.step_count += 1
        self.session.ack_inbox(seqs)
        assert self.session.ack_inbox(seqs) == 0

    @rule(seqs=st.lists(st.integers(min_value=0, max_value=25), min_size=0, max_size=5))
    def release_seqs(self, seqs: list[int]) -> None:
        self.step_count += 1
        self.session.release_inbox(seqs)
        assert self.session.release_inbox(seqs) == ()

    @rule(
        use_none=st.booleans(),
        seqs=st.lists(st.integers(min_value=0, max_value=25), min_size=0, max_size=5),
        include_recovered=st.booleans(),
    )
    def cancel_inbox(self, use_none: bool, seqs: list[int], include_recovered: bool) -> None:
        self.step_count += 1
        target = None if use_none else seqs
        res1 = self.session.cancel_inbox(target, include_recovered=include_recovered)
        if use_none and not include_recovered:
            for item in res1:
                assert item.seq not in self.quarantined_seqs
        for item in res1:
            self.quarantined_seqs.discard(item.seq)
        assert self.session.cancel_inbox(target, include_recovered=include_recovered) == []

    @rule()
    def dismiss_recovered(self) -> None:
        self.step_count += 1
        self.session.dismiss_recovered_inbox()
        self.quarantined_seqs.clear()
        assert self.session.dismiss_recovered_inbox() == []

    @rule()
    def append_and_rewind(self) -> None:
        self.step_count += 1
        self.session.append({"role": "user", "content": f"turn-{self.step_count}"})
        if len(self.session.messages) >= 2:
            cut = len(self.session.messages) - 1
            self.session.rewind(cut)
            self.quarantined_seqs.clear()
            epoch_after_first = self.session.rewind_epoch
            assert self.session.rewind(cut) == ""
            assert self.session.rewind_epoch == epoch_after_first

    @rule(state=st.sampled_from(["cancelled", "stopped"]))
    def record_tombstone(self, state: str) -> None:
        self.step_count += 1
        self.session.record_tombstone(state=state, reason="test")
        if self.seen_tombstone is None:
            self.seen_tombstone = (state, "test")
        other_state = "stopped" if state == "cancelled" else "cancelled"
        self.session.record_tombstone(state=other_state, reason="other")
        assert self.session.tombstone is not None
        assert self.session.tombstone.state == self.seen_tombstone[0]

    @rule()
    def crash_and_reload(self) -> None:
        self.step_count += 1
        if not self.wal_path.exists():
            return
        self.session.flush_pending_disk()
        self.session.close()
        raw_lines = self.wal_path.read_text(encoding="utf-8").splitlines()
        for prefix_len in range(len(raw_lines) + 1):
            projected = SessionInboxState()
            for line in raw_lines[:prefix_len]:
                if not line.strip():
                    continue
                rec = json.loads(line)
                projected.apply_record(str(rec.get("kind") or ""), rec)
            assert projected.committed_offset <= projected.last_seq
            for seq in range(1, projected.committed_offset + 1):
                assert projected.items[seq].state in ("acked", "cancelled")

        warnings: list[str] = []
        reloaded = _load_session_unlocked(Session, self.workdir, self.wal_path, None, warnings)
        assert reloaded._inbox.last_seq == self.session._inbox.last_seq
        assert reloaded._inbox.committed_offset == self.session._inbox.committed_offset
        assert reloaded._inbox.items == self.session._inbox.items
        assert (reloaded.tombstone is not None) == (self.session.tombstone is not None)
        self.session = reloaded
        self.quarantined_seqs = {it.seq for it in reloaded.recovery.recovered_inbox}

    @invariant()
    def inbox_invariants(self) -> None:
        ib = self.session._inbox
        assert ib.committed_offset >= self.prev_committed
        assert ib.last_seq >= self.prev_last_seq
        assert ib.committed_offset <= ib.last_seq
        self.prev_committed = ib.committed_offset
        self.prev_last_seq = ib.last_seq

        for seq in range(1, ib.committed_offset + 1):
            item = ib.items.get(seq)
            assert item is not None and item.state in ("acked", "cancelled")
        nxt = ib.items.get(ib.committed_offset + 1)
        if nxt is not None:
            assert nxt.state not in ("acked", "cancelled")

        for seq, prev_state in self.terminal_seqs.items():
            cur = ib.items.get(seq)
            assert cur is not None and cur.state == prev_state
        for seq, item in ib.items.items():
            if item.state in ("acked", "cancelled"):
                self.terminal_seqs.setdefault(seq, item.state)

        if self.seen_tombstone is not None:
            assert ib.tombstone is not None
            assert ib.tombstone.state == self.seen_tombstone[0]

        non_rec_pending = {it.seq for it in ib.pending_items(include_recovered=False)}
        assert non_rec_pending.isdisjoint(self.quarantined_seqs)

        expected_active = sum(
            1
            for it in ib.items.values()
            if it.state in ("pending", "claimed") and it.seq not in self.quarantined_seqs
        )
        assert ib.active_count() == expected_active


class BackgroundTaskRunnerMachine(RuleBasedStateMachine):
    """Stateful verifier for BackgroundTaskRunner lifecycle, JoinBarrier resolution, and PriorityMailbox."""

    def __init__(self) -> None:
        super().__init__()
        self.loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self.loop)
        self.runner = BackgroundTaskRunner()
        self.task_ids: list[str] = []
        self.task_gates: dict[str, asyncio.Event] = {}
        self.task_outcomes: dict[str, str] = {}
        self.expected_wakes: dict[str, int] = {}
        self.terminal_snapshot: dict[str, tuple[str, str]] = {}
        self.step_count = 0

    def teardown(self) -> None:
        async def _cleanup() -> None:
            await self.runner.shutdown()
            current = asyncio.current_task()
            pending = [t for t in asyncio.all_tasks() if t is not current and not t.done()]
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)

        try:
            self.loop.run_until_complete(_cleanup())
        finally:
            self.loop.close()

    def _make_factory(
        self, tid_box: list[str]
    ) -> tuple[asyncio.Event, Callable[[], Awaitable[object]]]:
        gate = asyncio.Event()

        async def _coro() -> object:
            await gate.wait()
            tid = tid_box[0]
            if self.task_outcomes.get(tid) == "fail":
                raise RuntimeError("boom")
            return f"ok:{tid}"

        return gate, _coro

    def _tick(self) -> None:
        self.loop.run_until_complete(asyncio.sleep(0))
        self.loop.run_until_complete(asyncio.sleep(0))

    @rule(
        agent_name=st.sampled_from(["sub1", "sub2", "sub3", "sub4", ""]),
        owner=st.sampled_from(["lead", "owner2"]),
        start=st.booleans(),
    )
    def submit_task(self, agent_name: str, owner: str, start: bool) -> None:
        self.step_count += 1
        tid_box: list[str] = [""]
        gate, factory = self._make_factory(tid_box)
        try:
            rec = self.runner.submit_nowait(
                f"job-{self.step_count}",
                factory,
                owner=owner,
                start=start,
                limit=10,
                agent_name=agent_name,
            )
        except RuntimeError:
            return
        tid_box[0] = rec.id
        self.task_ids.append(rec.id)
        self.task_gates[rec.id] = gate
        self.expected_wakes[rec.id] = 0
        self._tick()

    @rule(idx=st.integers(min_value=0, max_value=15))
    def start_pending(self, idx: int) -> None:
        self.step_count += 1
        if not self.task_ids:
            return
        tid = self.task_ids[idx % len(self.task_ids)]
        rec = self.runner.get(tid)
        if rec is None or rec.state != "pending":
            return
        self.runner.start(tid)
        self._tick()

    @rule(idx=st.integers(min_value=0, max_value=15), outcome=st.sampled_from(["ok", "fail"]))
    def finish_running_coro(self, idx: int, outcome: str) -> None:
        self.step_count += 1
        if not self.task_ids:
            return
        tid = self.task_ids[idx % len(self.task_ids)]
        rec = self.runner.get(tid)
        if rec is None or rec.state != "running":
            return
        self.task_outcomes[tid] = outcome
        gate = self.task_gates.get(tid)
        if gate is not None:
            gate.set()
        self._tick()

    @rule(
        idx=st.integers(min_value=0, max_value=15),
        reason=st.sampled_from(["turn_complete", "question"]),
        emit_notice=st.booleans(),
    )
    def transition_to_idle(self, idx: int, reason: str, emit_notice: bool) -> None:
        self.step_count += 1
        if not self.task_ids:
            return
        tid = self.task_ids[idx % len(self.task_ids)]
        rec = self.runner.get(tid)
        if rec is None:
            return
        was_cancelled = self.runner.is_cancelled(tid)
        was_state = rec.state
        pre_notices = len(self.runner._priority_notices.get(rec.owner, []))
        try:
            self.runner.transition_to_idle(
                tid,
                reason=reason,
                result=f"res-{tid}",
                emit_notice=emit_notice,
            )
        except RuntimeError:
            assert was_cancelled
            return
        except ValueError:
            assert was_state not in ("running", "idle")
            return
        assert not was_cancelled
        if was_state == "idle" and reason == "turn_complete" and emit_notice:
            assert len(self.runner._priority_notices.get(rec.owner, [])) == pre_notices
        self._tick()

    @rule(idx=st.integers(min_value=0, max_value=15))
    def wake_from_idle(self, idx: int) -> None:
        self.step_count += 1
        if not self.task_ids:
            return
        tid = self.task_ids[idx % len(self.task_ids)]
        rec = self.runner.get(tid)
        if rec is None:
            return
        was_cancelled = self.runner.is_cancelled(tid)
        was_state = rec.state
        tid_box = [tid]
        gate, factory = self._make_factory(tid_box)
        try:
            woken = self.runner.wake_from_idle(tid, factory)
        except RuntimeError:
            assert was_cancelled
            return
        except ValueError:
            assert was_state != "idle"
            return
        assert not was_cancelled
        assert was_state == "idle"
        self.task_gates[tid] = gate
        self.expected_wakes[tid] = self.expected_wakes.get(tid, 0) + 1
        assert woken.wake_count == self.expected_wakes[tid]
        self._tick()

    @rule(idx=st.integers(min_value=0, max_value=15))
    def kill_task(self, idx: int) -> None:
        self.step_count += 1
        if not self.task_ids:
            return
        tid = self.task_ids[idx % len(self.task_ids)]
        rec = self.runner.get(tid)
        if rec is None:
            return
        was_done = rec.done
        killed = self.runner.kill(tid)
        assert killed is (not was_done)
        self._tick()

    @rule(use_agent_name=st.booleans(), idx=st.integers(min_value=0, max_value=15))
    def mark_cancelled(self, use_agent_name: bool, idx: int) -> None:
        self.step_count += 1
        if not self.task_ids:
            return
        tid = self.task_ids[idx % len(self.task_ids)]
        rec = self.runner.get(tid)
        key = (rec.agent_name or tid) if (use_agent_name and rec is not None) else tid
        self.runner.mark_cancelled(key, reason="cancelled")
        self._tick()

    @rule(owner=st.sampled_from([None, "lead", "owner2"]))
    def cancel_all(self, owner: str | None) -> None:
        self.step_count += 1
        self.runner.cancel_all(owner, reason="cancel_all")
        self._tick()

    @rule(
        owner=st.sampled_from(["lead", "owner2"]),
        indices=st.lists(st.integers(min_value=0, max_value=15), min_size=1, max_size=4),
        use_name=st.booleans(),
    )
    def register_barrier(self, owner: str, indices: list[int], use_name: bool) -> None:
        self.step_count += 1
        if not self.task_ids:
            return
        targets: list[str] = []
        for idx in indices:
            tid = self.task_ids[idx % len(self.task_ids)]
            rec = self.runner.get(tid)
            if rec is not None and rec.owner == owner:
                targets.append((rec.agent_name or tid) if use_name else tid)
        if targets:
            self.runner.register_barrier(owner, targets)
            self._tick()

    @rule(owner=st.sampled_from([None, "lead", "owner2"]))
    def cancel_barriers(self, owner: str | None) -> None:
        self.step_count += 1
        self.runner.cancel_barriers(owner)

    @rule(
        old_owner=st.sampled_from(["lead", "owner2"]),
        new_owner=st.sampled_from(["lead", "owner2"]),
    )
    def reassign_owner(self, old_owner: str, new_owner: str) -> None:
        self.step_count += 1
        self.runner.reassign(old_owner, new_owner)

    @rule(
        owner=st.sampled_from(["lead", "owner2"]),
        idx=st.integers(min_value=0, max_value=15),
        kind=st.sampled_from(["question", "escalation"]),
    )
    def enqueue_p2(self, owner: str, idx: int, kind: str) -> None:
        self.step_count += 1
        tid = self.task_ids[idx % len(self.task_ids)] if self.task_ids else "task_x"
        if kind == "question":
            self.runner.enqueue_question(owner, tid, f"agent-{tid}", "Need input?")
        else:
            self.runner.enqueue_escalation(owner, tid, f"agent-{tid}", "Cap hit")
        prio = self.runner.highest_notice_priority(owner)
        assert prio is not None and prio <= NoticePriority.P2_QUESTION

    @rule(owner=st.sampled_from(["lead", "owner2"]))
    def drain_priority_notices(self, owner: str) -> None:
        self.step_count += 1
        items = self.runner.drain_priority_notices(owner)
        keys = [(int(n.priority), n.seq) for n in items]
        assert keys == sorted(keys)

    @invariant()
    def runner_invariants(self) -> None:
        for tid in self.task_ids:
            rec = self.runner.get(tid)
            if rec is None:
                continue
            assert rec.wake_count == self.expected_wakes[tid]
            if tid in self.terminal_snapshot:
                old_state, old_err = self.terminal_snapshot[tid]
                assert rec.state == old_state
                if old_state == "completed":
                    assert rec.error == old_err
            elif rec.done:
                self.terminal_snapshot[tid] = (rec.state, rec.error)

        for barrier in self.runner._barriers.values():
            if barrier.resolved or barrier.cancelled:
                continue
            all_settled = True
            for label in barrier.targets:
                canon = barrier._canonical_map.get(label, label)
                rec = self.runner.get(canon) or self.runner.find(label, owner=barrier.owner)
                if rec is None:
                    if not self.runner.is_cancelled(label):
                        all_settled = False
                        break
                elif rec.state in TERMINAL_STATES:
                    continue
                elif rec.state == "idle" and rec.idle_reason == "turn_complete":
                    continue
                else:
                    all_settled = False
                    break
            assert not all_settled


class AgentRegistryTombstoneMachine(RuleBasedStateMachine):
    """Stateful verifier for AgentRegistry tombstone irreversibility and idle non-eviction."""

    def __init__(self) -> None:
        super().__init__()
        self.reg = AgentRegistry()
        self.names: list[str] = []
        self.tombstoned: set[str] = set()
        self.step_count = 0

    @rule(idx=st.integers(min_value=1, max_value=30))
    def start_agent(self, idx: int) -> None:
        self.step_count += 1
        name = f"sub{idx}"
        if name not in self.names:
            self.names.append(name)
        if name in self.tombstoned:
            try:
                self.reg.start(name, title=name, background=True)
            except RuntimeError:
                return
            raise AssertionError(f"start() revived tombstoned subagent {name!r}")
        self.reg.start(name, title=name, background=True)

    @rule(idx=st.integers(min_value=0, max_value=29))
    def clear_agent(self, idx: int) -> None:
        self.step_count += 1
        if not self.names:
            return
        name = self.names[idx % len(self.names)]
        self.reg.clear(name)

    @rule()
    def finish_burst_for_eviction(self) -> None:
        self.step_count += 1
        for k in range(25):
            name = f"burst-{self.step_count}-{k}"
            self.reg.start(name, title=name, background=True, long_lived=False)
            self.reg.finish(name, DONE, reason="ok")

    @rule(
        idx=st.integers(min_value=0, max_value=29),
        status=st.sampled_from([RUNNING, QUEUED]),
    )
    def set_status(self, idx: int, status: str) -> None:
        self.step_count += 1
        if not self.names:
            return
        name = self.names[idx % len(self.names)]
        self.reg.set_status(name, status, activity="working")

    @rule(
        idx=st.integers(min_value=0, max_value=29),
        reason=st.sampled_from(["turn_complete", "question"]),
    )
    def set_idle(self, idx: int, reason: str) -> None:
        self.step_count += 1
        if not self.names:
            return
        name = self.names[idx % len(self.names)]
        self.reg.set_idle(name, reason=reason)

    @rule(
        idx=st.integers(min_value=0, max_value=29),
        status=st.sampled_from([DONE, FAILED, STOPPED]),
    )
    def finish_agent(self, idx: int, status: str) -> None:
        self.step_count += 1
        if not self.names:
            return
        name = self.names[idx % len(self.names)]
        self.reg.finish(name, status, reason="done")

    @rule(idx=st.integers(min_value=0, max_value=29))
    def tombstone_agent(self, idx: int) -> None:
        self.step_count += 1
        if not self.names:
            return
        name = self.names[idx % len(self.names)]
        if name in self.reg._entries:
            self.reg.mark_tombstoned(name, reason="stopped")
            self.tombstoned.add(name)

    @invariant()
    def registry_invariants(self) -> None:
        snap = self.reg.snapshot(now=9_999_999.0)
        by_name = {row.name: row for row in snap}
        for name in self.tombstoned:
            if name in by_name:
                assert by_name[name].status not in (RUNNING, QUEUED, IDLE)
            assert self.reg.is_tombstoned(name)
        for name, entry in self.reg._entries.items():
            if entry.status == IDLE:
                assert name in by_name


class InputRouterSessionMachine(RuleBasedStateMachine):
    """Stateful verifier for Session-backed InputRouter HoL FIFO, multi-batch return_steers, and conservation."""

    def __init__(self) -> None:
        super().__init__()
        self.tmpdir = Path(tempfile.mkdtemp(prefix="penna_prop_router_"))
        self.workdir = self.tmpdir / "ws"
        self.workdir.mkdir()
        self.session = Session(
            self.tmpdir / "s1" / "session.jsonl",
            persist=False,
            workdir=self.workdir,
        )
        self.router = InputRouter(
            console=None,
            force_fallback=True,
            workdir=self.workdir,
            session=self.session,
        )
        self.btw_received: list[str] = []
        self.router.on_btw = self.btw_received.append
        self.loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self.loop)
        self.counter = 0
        self.submitted_order: dict[str, int] = {}
        self.in_flight_batches: list[list[str]] = []
        self.consumed_seqs: list[int] = []
        self.step_count = 0

    def teardown(self) -> None:
        try:
            self.session.close()
        finally:
            self.loop.close()
            shutil.rmtree(self.tmpdir, ignore_errors=True)

    @staticmethod
    def _extract_tag_seq(text: str) -> int | None:
        match = _TAG_SEQ_RE.search(text)
        return int(match.group(1)) if match else None

    @rule()
    def deliver_plain(self) -> None:
        self.step_count += 1
        self.counter += 1
        tag = f"plain-[#{self.counter:04d}]"
        self.submitted_order[tag] = self.counter
        self.router._deliver(tag)

    @rule()
    def deliver_attachment(self) -> None:
        self.step_count += 1
        self.counter += 1
        tag = f"att-[#{self.counter:04d}]"
        self.submitted_order[tag] = self.counter
        att = FileAttachment(
            name=f"f{self.counter}.txt",
            path="",
            media_type="text/plain",
            byte_size=3,
            kind="text",
            inline_text="abc",
        )
        self.router._deliver(PromptInput(text=tag, attachments=(att,)))

    @rule(prefix=st.sampled_from(["/status", "!echo"]))
    def deliver_command(self, prefix: str) -> None:
        self.step_count += 1
        self.counter += 1
        tag = f"{prefix} [#{self.counter:04d}]"
        self.submitted_order[tag] = self.counter
        self.router._deliver(tag)

    @rule(active_steering=st.booleans())
    def deliver_btw(self, active_steering: bool) -> None:
        self.step_count += 1
        if active_steering:
            self.router._steering_depth += 1
            try:
                self.router._deliver(f"/btw q-{self.step_count}")
            finally:
                self.router._steering_depth -= 1
            assert self.btw_received[-1] == f"q-{self.step_count}"
        else:
            self.counter += 1
            tag = f"/btw q-[#{self.counter:04d}]"
            self.submitted_order[tag] = self.counter
            self.router._deliver(tag)

    @rule()
    def drain_steer(self) -> None:
        self.step_count += 1
        batch = self.router.drain_steer()
        if not batch:
            return
        for text in batch:
            assert text.startswith("plain-")
        seqs = [self.submitted_order[t] for t in batch]
        assert seqs == sorted(seqs)
        for _lbl, wtext in self.router.waiting_ordered():
            seq = self._extract_tag_seq(wtext)
            if seq is not None:
                assert seq > seqs[-1]
        self.in_flight_batches.append(batch)

    @rule()
    def ack_first_batch(self) -> None:
        self.step_count += 1
        if not self.in_flight_batches:
            return
        batch = self.in_flight_batches.pop(0)
        self.router.ack_steers(batch)
        for text in batch:
            self.consumed_seqs.append(self.submitted_order[text])

    @rule()
    def return_first_batch(self) -> None:
        self.step_count += 1
        if not self.in_flight_batches:
            return
        batch = self.in_flight_batches.pop(0)
        self.router.return_steers(batch)

    @rule()
    def take_next_held(self) -> None:
        self.step_count += 1
        if self.in_flight_batches:
            return
        item = self.router.take_next_held()
        if item is None:
            return
        txt = item if isinstance(item, str) else item.text
        seq = self.submitted_order[txt]
        for _lbl, wtext in self.router.waiting_ordered():
            wseq = self._extract_tag_seq(wtext)
            if wseq is not None:
                assert seq < wseq
        self.consumed_seqs.append(seq)

    @rule()
    def next_prompt_if_ready(self) -> None:
        self.step_count += 1
        if self.in_flight_batches or self.router._held or self.router.prompts.empty():
            return
        item = self.loop.run_until_complete(self.router.next_prompt())
        txt = item if isinstance(item, str) else item.text
        self.consumed_seqs.append(self.submitted_order[txt])

    @rule()
    def take_back(self) -> None:
        self.step_count += 1
        self.router.take_back()

    @rule()
    def interrupt_drain(self) -> None:
        self.step_count += 1
        self.in_flight_batches.clear()
        self.router.drain_pending_items_on_interrupt(reason="interrupted")
        assert not self.session.pending_inbox()
        assert not self.session._inbox.claimed_items()

    @invariant()
    def router_invariants(self) -> None:
        assert self.consumed_seqs == sorted(self.consumed_seqs)
        if not self.in_flight_batches and not self.router._held and self.router.prompts.empty():
            assert not self.session.pending_inbox()
            assert not self.session._inbox.claimed_items()


def test_session_inbox_wal_state_machine() -> None:
    run_state_machine_as_test(SessionInboxWALMachine, settings=_STATEFUL_SETTINGS)


def test_background_task_runner_state_machine() -> None:
    run_state_machine_as_test(BackgroundTaskRunnerMachine, settings=_STATEFUL_SETTINGS)


def test_agent_registry_tombstone_state_machine() -> None:
    run_state_machine_as_test(AgentRegistryTombstoneMachine, settings=_STATEFUL_SETTINGS)


def test_input_router_session_state_machine() -> None:
    run_state_machine_as_test(InputRouterSessionMachine, settings=_STATEFUL_SETTINGS)


_tag_fragment_strategy = st.one_of(
    st.text(alphabet="abcde 123<>/-_=\"'\n", min_size=0, max_size=24),
    st.builds(
        lambda slash, tag, attrs: f"<{slash}{tag}{attrs}>",
        slash=st.sampled_from(["", "/"]),
        tag=st.sampled_from(_CONTROL_TAG_NAMES).map(lambda t: t),
        attrs=st.sampled_from(["", " id='1'", ' from="sub1" task_id="t1"']),
    ),
    st.builds(
        lambda tag: f"<{tag.upper()}>body</{tag.title()}>",
        tag=st.sampled_from(_CONTROL_TAG_NAMES),
    ),
)


@given(fragments=st.lists(_tag_fragment_strategy, min_size=0, max_size=12))
@_PROPERTY_SETTINGS
def test_escape_subagent_control_tags_idempotent_and_safe(fragments: list[str]) -> None:
    raw = "".join(fragments)
    escaped = escape_subagent_control_tags(raw)
    assert escape_subagent_control_tags(escaped) == escaped
    assert _CONTROL_TAG_RE.search(escaped) is None
    if "<" not in raw:
        assert escaped == raw


@given(
    items_data=st.lists(
        st.tuples(
            st.sampled_from(["", " ", "  ", "\t", "\n"]),
            st.text(alphabet="abc 12", min_size=1, max_size=10).filter(lambda s: bool(s.strip())),
            st.sampled_from(["", " ", "  ", "\t"]),
        ),
        min_size=0,
        max_size=12,
    ),
    pad_left=st.sampled_from(["", " ", "\t"]),
    pad_right=st.sampled_from(["", " ", "\n"]),
)
@_PROPERTY_SETTINGS
def test_match_steer_seqs_whitespace_and_bijection(
    items_data: list[tuple[str, str, str]],
    pad_left: str,
    pad_right: str,
) -> None:
    claimed = [
        InboxItem(
            seq=idx + 1,
            item_id=f"it-{idx + 1}",
            text=f"{lp}{core}{rp}",
            state="claimed",
        )
        for idx, (lp, core, rp) in enumerate(items_data)
    ]
    lines = [f"{pad_left}{item.text.strip()}{pad_right}" for item in claimed]
    matched = match_steer_seqs(claimed, lines)
    assert matched == [item.seq for item in claimed]
    assert len(set(matched)) == len(matched)

    subset = [f"{pad_left}{item.text}{pad_right}" for item in claimed[::2]] + ["__nonexistent__"]
    subset_matched = match_steer_seqs(claimed, subset)
    assert len(subset_matched) == len(claimed[::2])
    assert len(set(subset_matched)) == len(subset_matched)
    assert set(subset_matched).issubset({item.seq for item in claimed})


@given(
    user_texts=st.lists(
        st.text(alphabet="abcde 123", min_size=1, max_size=16),
        min_size=0,
        max_size=8,
    ),
    cut_ratio=st.floats(min_value=0.0, max_value=1.0),
)
@_PROPERTY_SETTINGS
def test_session_rewind_double_call_idempotent(
    user_texts: list[str],
    cut_ratio: float,
) -> None:
    tmpdir = Path(tempfile.mkdtemp(prefix="penna_prop_rewind_"))
    try:
        wal_path = tmpdir / "sess" / "session.jsonl"
        sess = Session(wal_path, persist=True, workdir=tmpdir)
        try:
            for idx, txt in enumerate(user_texts):
                sess.append({"role": "user", "content": txt})
                sess.append({"role": "assistant", "content": f"reply-{idx}"})
            cut = int(round(cut_ratio * len(sess.messages)))
            sess.rewind(cut)
            snap_messages = list(sess.messages)
            snap_epoch = sess.rewind_epoch
            snap_cuts = sess.branch_cuts

            second_prompt = sess.rewind(cut)
            assert second_prompt == ""
            assert sess.messages == snap_messages
            assert sess.rewind_epoch == snap_epoch
            assert sess.branch_cuts == snap_cuts
            sess.flush_pending_disk()
        finally:
            sess.close()

        if wal_path.exists():
            warnings: list[str] = []
            reloaded = _load_session_unlocked(Session, tmpdir, wal_path, None, warnings)
            try:
                assert warnings == []
                assert reloaded.messages == snap_messages
                assert reloaded.rewind_epoch == snap_epoch
                assert reloaded.branch_cuts == snap_cuts
            finally:
                reloaded.close()
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)
