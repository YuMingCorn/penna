"""Stateful and bounded invariant proofs (Forge v8 prove) for ADR-0014 controller/GC, WsHub, and ApprovalBroker."""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from hypothesis import given, settings
from hypothesis import strategies as st
from hypothesis.stateful import Bundle, RuleBasedStateMachine, invariant, precondition, rule

from penna.context.session_controller import (
    ControllerInterface,
    ControllerLease,
    acquire_controller,
    controller_lease_path,
    inspect_controller,
    is_controller_pid_alive,
    release_controller,
    takeover_controller,
    verify_controller_lease,
)
from penna.context.session_gc import plan_gc, run_gc
from penna.context.session_layout import BUNDLE_WAL_NAME, SessionLayout
from penna.utils import events as ev
from penna.web.approvals import ApprovalAction, ApprovalBroker
from penna.web.hub import WsClient, WsHub

# ---------------------------------------------------------------------------
# Proof A: Session Controller Lock & Concurrent GC (RuleBasedStateMachine)
# ---------------------------------------------------------------------------

# Pick a guaranteed-dead high PID for dead-owner simulation (verified once at import).
_DEAD_PID = 2_000_000_000
while is_controller_pid_alive(_DEAD_PID):
    _DEAD_PID -= 17


class ControllerAndGcMachine(RuleBasedStateMachine):
    """Proves single-writer mutual exclusion, monotonic epoch, dead-PID reclamation, and GC safety."""

    def __init__(self) -> None:
        super().__init__()
        self._tmp = tempfile.TemporaryDirectory(prefix="penna_prove_ctrl_")
        self.projects_root = Path(self._tmp.name)
        self.proj_dir = self.projects_root / "proj-a"
        self.proj_dir.mkdir(parents=True, exist_ok=True)
        self.sid = "prove-session"
        self.now_ts = 1_800_000_000.0
        self.layout = SessionLayout.for_new_bundle(self.proj_dir, self.sid)
        self.exists = False
        self.holder: ControllerLease | None = None
        self.dead_on_disk: ControllerLease | None = None
        self.max_epoch = 0
        self.seq = 0
        self._create_bundle()

    def teardown(self) -> None:
        self._tmp.cleanup()

    def _create_bundle(self) -> None:
        assert self.layout.bundle_dir is not None
        self.layout.bundle_dir.mkdir(parents=True, exist_ok=True)
        self.layout.wal_path.write_text('{"role":"user","content":"prove"}\n', encoding="utf-8")
        # Make WAL old (30 days) so GC is always age-eligible unless protected by live lease
        old_ts = self.now_ts - 30.0 * 86400.0
        os.utime(self.layout.wal_path, (old_ts, old_ts))
        self.exists = True

    @rule(
        iface=st.sampled_from(["cli", "web"]),
        reuse_holder_id=st.booleans(),
    )
    @precondition(lambda self: self.exists)
    def acquire(self, iface: str, reuse_holder_id: bool) -> None:
        typed_iface: ControllerInterface = "cli" if iface == "cli" else "web"
        self.seq += 1
        req_id = (
            self.holder.lease_id
            if (reuse_holder_id and self.holder is not None)
            else f"lease-{self.seq}"
        )
        res = acquire_controller(self.layout, typed_iface, lease_id=req_id)

        if self.holder is not None:
            if req_id == self.holder.lease_id:
                assert res.acquired and res.lease == self.holder and not res.reclaimed_stale
            else:
                # Mutual exclusion: live holder strictly blocks any other acquirer
                assert not res.acquired
                assert res.lease is None
                assert res.holder == self.holder
        else:
            assert res.acquired and res.lease is not None
            if self.dead_on_disk is not None:
                assert res.reclaimed_stale
                assert res.lease.epoch == self.dead_on_disk.epoch + 1
            else:
                assert not res.reclaimed_stale
                assert res.lease.epoch == 1
            self.holder = res.lease
            self.dead_on_disk = None
            self.max_epoch = max(self.max_epoch, res.lease.epoch)

    @rule(iface=st.sampled_from(["cli", "web"]))
    @precondition(lambda self: self.exists)
    def takeover(self, iface: str) -> None:
        typed_iface: ControllerInterface = "cli" if iface == "cli" else "web"
        prev_on_disk = self.holder or self.dead_on_disk
        prev_id = prev_on_disk.lease_id if prev_on_disk is not None else ""
        prev_epoch = prev_on_disk.epoch if prev_on_disk is not None else 0

        new_lease = takeover_controller(self.layout, typed_iface)
        assert new_lease.epoch == prev_epoch + 1
        assert new_lease.lease_id != prev_id
        if prev_id:
            ok_prev, cur = verify_controller_lease(self.layout, prev_id)
            assert not ok_prev and cur == new_lease
        ok_new, cur2 = verify_controller_lease(self.layout, new_lease.lease_id)
        assert ok_new and cur2 == new_lease

        self.holder = new_lease
        self.dead_on_disk = None
        self.max_epoch = max(self.max_epoch, new_lease.epoch)

    @rule(wrong_id=st.booleans())
    @precondition(lambda self: self.exists)
    def release(self, wrong_id: bool) -> None:
        target_id = (
            "wrong-lease-id"
            if (wrong_id or self.holder is None)
            else self.holder.lease_id
        )
        released = release_controller(self.layout, target_id)
        if self.holder is not None and not wrong_id:
            assert released is True
            self.holder = None
        else:
            assert released is False

    @rule(iface=st.sampled_from(["cli", "web"]))
    @precondition(lambda self: self.exists and self.holder is None)
    def plant_dead_owner(self, iface: str) -> None:
        typed_iface: ControllerInterface = "cli" if iface == "cli" else "web"
        self.seq += 1
        next_epoch = (self.dead_on_disk.epoch + 1) if self.dead_on_disk is not None else max(1, self.max_epoch)
        dead = ControllerLease(
            interface=typed_iface,
            pid=_DEAD_PID,
            lease_id=f"dead-{self.seq}",
            acquired_at="2026-01-01T00:00:00Z",
            epoch=next_epoch,
            hostname="",
        )
        lease_path = controller_lease_path(self.layout)
        lease_path.write_text(json.dumps(dead.to_dict()) + "\n", encoding="utf-8")
        self.dead_on_disk = dead
        assert inspect_controller(self.layout) is None

    @rule(cutoff_days=st.sampled_from([0.0, 7.0, 60.0]))
    def run_gc_cycle(self, cutoff_days: float) -> None:
        plan = plan_gc(
            all_projects=True,
            older_than_days=cutoff_days,
            projects_root=self.projects_root,
            now=self.now_ts,
        )
        planned_ids = {c.session_id for c in plan.candidates}
        if not self.exists:
            assert self.sid not in planned_ids
            return
        if self.holder is not None:
            assert self.sid not in planned_ids
            assert f"proj-a/{self.sid}" in plan.skipped_active
        elif cutoff_days <= 30.0:
            assert self.sid in planned_ids
        else:
            assert self.sid not in planned_ids

        result = run_gc(
            all_projects=True,
            older_than_days=cutoff_days,
            dry_run=False,
            projects_root=self.projects_root,
            now=self.now_ts,
        )
        assert not result.errors
        if self.holder is not None:
            # Hard safety invariant: GC NEVER deletes an actively leased bundle
            assert self.layout.wal_path.is_file()
        elif cutoff_days <= 30.0:
            assert not self.layout.wal_path.exists()
            self.exists = False
            self.dead_on_disk = None
        else:
            assert self.layout.wal_path.is_file()

    @rule()
    @precondition(lambda self: not self.exists)
    def recreate_bundle(self) -> None:
        self._create_bundle()

    @invariant()
    def check_global_invariants(self) -> None:
        if not self.exists:
            assert self.holder is None
            return
        assert self.layout.wal_path.is_file()
        live = inspect_controller(self.layout)
        assert live == self.holder
        if live is not None:
            assert live.epoch <= self.max_epoch
            ok, on_disk = verify_controller_lease(self.layout, live.lease_id)
            assert ok and on_disk == live


TestProveControllerAndGc = ControllerAndGcMachine.TestCase
TestProveControllerAndGc.settings = settings(max_examples=40, stateful_step_count=20, deadline=None)


# ---------------------------------------------------------------------------
# Proof B: WsHub Backpressure & Reconnect Semantics (bounded stateful proof)
# ---------------------------------------------------------------------------


@dataclass
class _FakeSocket:
    paused: bool = False
    gate: asyncio.Event = field(default_factory=asyncio.Event)
    sent: list[dict[str, object]] = field(default_factory=list)
    closed_codes: list[int] = field(default_factory=list)

    def __post_init__(self) -> None:
        if not self.paused:
            self.gate.set()

    async def send_text(self, data: str) -> None:
        await self.gate.wait()
        self.sent.append(json.loads(data))

    async def close(self, code: int = 1000, reason: str | None = None) -> None:
        self.closed_codes.append(code)
        self.gate.set()


@given(
    ops=st.lists(
        st.sampled_from(
            [
                "delta",
                "delta",
                "delta",
                "load_bearing",
                "resume_slow",
                "pause_slow",
                "add_fast",
            ]
        ),
        min_size=8,
        max_size=45,
    )
)
@settings(max_examples=50, deadline=None)
def test_prove_ws_hub_backpressure_preserves_load_bearing_and_evicts_stalled(
    ops: list[str],
) -> None:
    """Bounded proof over WsHub soft/hard queues, frame ordering, eviction, and clean teardown."""

    async def _run() -> None:
        hub = WsHub()
        fast_socks: list[tuple[WsClient, _FakeSocket, int]] = []
        first_fast = _FakeSocket(paused=False)
        fast_client = hub.register("fast-0", first_fast)
        fast_socks.append((fast_client, first_fast, 0))

        # Tight soft/hard bounds so backpressure transitions are exhaustively exercised
        slow_sock = _FakeSocket(paused=True)
        slow_client = WsClient(
            client_id="slow-0",
            socket=slow_sock,
            soft_frames=3,
            hard_frames=7,
            soft_bytes=1024 * 1024,
            hard_bytes=2 * 1024 * 1024,
        )
        hub._clients[slow_client.client_id] = slow_client
        slow_client.start(hub._remove)

        load_bearing_seqs: list[int] = []
        fast_idx = 0

        for step, op in enumerate(ops):
            if op == "delta":
                hub.broadcast("text_delta", {"text": f"d{step}"}, droppable=True)
            elif op == "load_bearing":
                hub.broadcast("approval_show", {"step": step}, droppable=False)
                load_bearing_seqs.append(hub._seq)
            elif op == "pause_slow":
                slow_sock.paused = True
                slow_sock.gate.clear()
            elif op == "resume_slow":
                slow_sock.paused = False
                slow_sock.gate.set()
                await asyncio.sleep(0)
            elif op == "add_fast" and fast_idx < 2:
                fast_idx += 1
                s = _FakeSocket(paused=False)
                c = hub.register(f"fast-{fast_idx}", s)
                fast_socks.append((c, s, hub._seq))

        # Let fast sockets drain before closing
        slow_sock.gate.set()
        for _ in range(10):
            await asyncio.sleep(0)

        # Invariant 1: Every fast client received 100% of load-bearing frames emitted after registration,
        # in strictly increasing seq order, with zero dropped frames.
        for client, sock, join_seq in fast_socks:
            assert client.dropped_count == 0
            assert not client.closed
            seqs = [int(f["seq"]) for f in sock.sent if isinstance(f.get("seq"), int)]
            assert seqs == sorted(seqs)
            assert len(set(seqs)) == len(seqs)
            received_lb = {
                int(f["seq"])
                for f in sock.sent
                if f.get("type") == "approval_show" and isinstance(f.get("seq"), int)
            }
            expected_lb = {s for s in load_bearing_seqs if s > join_seq}
            assert received_lb == expected_lb

        # Invariant 2: If slow client exceeded hard cap, it was closed with code 1008 and never blocked fast clients
        if slow_client.closed:
            assert 1008 in slow_sock.closed_codes
        else:
            # If slow client stayed under hard cap, it received EVERY load-bearing frame (soft cap drops ONLY deltas)
            slow_lb = {
                int(f["seq"])
                for f in slow_sock.sent
                if f.get("type") == "approval_show" and isinstance(f.get("seq"), int)
            }
            assert slow_lb == set(load_bearing_seqs)

        # Invariant 3: close_all cleanly shuts down every client and leaves zero tracked clients / live writer tasks
        tracked_clients = [c for c, _, _ in fast_socks] + [slow_client]
        await hub.close_all()
        assert hub.client_count == 0
        for c in tracked_clients:
            assert c.closed
            if c._writer_task is not None:
                assert c._writer_task.done()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# Proof C: ApprovalBroker Active-Wait & Subagent Queuing (stateful proof)
# ---------------------------------------------------------------------------


@given(
    commands=st.lists(
        st.one_of(
            st.tuples(
                st.just("req_approval"),
                st.sampled_from(["s1", "s2"]),
                st.sampled_from(["lead", "sub-a", "sub-b"]),
                st.booleans(),  # destructive
                st.sampled_from(["Bash(git status)", "Bash(pytest)"]),
            ),
            st.tuples(
                st.just("req_question"),
                st.sampled_from(["s1", "s2"]),
            ),
            st.tuples(
                st.just("resolve_approval"),
                st.sampled_from(["s1", "s2"]),
                st.sampled_from(["allow_once", "allow_always", "deny"]),
            ),
            st.tuples(
                st.just("resolve_question"),
                st.sampled_from(["s1", "s2"]),
            ),
            st.tuples(
                st.just("cancel_one"),
                st.sampled_from(["s1", "s2"]),
            ),
            st.tuples(
                st.just("cancel_session"),
                st.sampled_from(["s1", "s2"]),
            ),
        ),
        min_size=5,
        max_size=30,
    )
)
@settings(max_examples=50, deadline=None)
def test_prove_approval_broker_subagent_queuing_and_active_wait(
    commands: list[tuple[object, ...]],
) -> None:
    """Stateful proof of ApprovalBroker pending conservation, destructive guard, sibling auto-resolve, and wait monotonicity."""

    async def _run() -> None:
        hub = WsHub()
        broker = ApprovalBroker(hub)
        sessions = ("s1", "s2")
        prev_wait: dict[str, float] = {s: 0.0 for s in sessions}
        all_tasks: list[tuple[str, bool, asyncio.Task[object]]] = []
        req_counter = 0

        for cmd in commands:
            kind = cmd[0]
            sid = str(cmd[1])

            if kind == "req_approval":
                agent_name = str(cmd[2])
                destructive = bool(cmd[3])
                suggestion = str(cmd[4])
                req_counter += 1
                tool_cmd = "rm -rf /tmp/danger" if destructive else f"echo {req_counter}"
                task: asyncio.Task[object] = asyncio.create_task(
                    broker.request_approval(
                        project_id="p1",
                        session_id=sid,
                        tool_call_id=f"tc-{req_counter}",
                        tool="Bash",
                        args={"command": tool_cmd},
                        reason="prove",
                        suggestion=[suggestion],
                        agent_name=agent_name,
                    )
                )
                all_tasks.append((sid, destructive, task))
                await asyncio.sleep(0)

            elif kind == "req_question":
                req_counter += 1
                q = ev.Question(
                    header="Choice",
                    question=f"Pick {req_counter}?",
                    options=[ev.QuestionOption(label="A", description="opt A")],
                )
                qtask: asyncio.Task[object] = asyncio.create_task(
                    broker.request_question(
                        project_id="p1",
                        session_id=sid,
                        tool_call_id=f"qtc-{req_counter}",
                        questions=[q],
                    )
                )
                all_tasks.append((sid, False, qtask))
                await asyncio.sleep(0)

            elif kind == "resolve_approval":
                action_raw = str(cmd[2])
                action: ApprovalAction = (
                    "allow_once"
                    if action_raw == "allow_once"
                    else "allow_always"
                    if action_raw == "allow_always"
                    else "deny"
                )
                pending = broker.list_approvals(sid)
                if pending:
                    req_id = str(pending[0]["requestId"])
                    is_destructive = bool(pending[0]["destructive"])
                    other_sid = "s2" if sid == "s1" else "s1"
                    other_before = broker.pending_count_for_session(other_sid)

                    ok, resolved_ids = broker.resolve_approval(req_id, action=action)
                    assert ok and req_id in resolved_ids
                    # Resolving in one session NEVER affects another session
                    assert broker.pending_count_for_session(other_sid) == other_before
                    # Destructive approvals NEVER auto-resolve siblings
                    if is_destructive:
                        assert resolved_ids == [req_id]
                    await asyncio.sleep(0)

            elif kind == "resolve_question":
                pending_q = broker.list_questions(sid)
                if pending_q:
                    req_id = str(pending_q[0]["requestId"])
                    ok = broker.resolve_question(req_id, [{"selected": ["A"]}])
                    assert ok
                    await asyncio.sleep(0)

            elif kind == "cancel_one":
                live_for_sid = [t for s, _, t in all_tasks if s == sid and not t.done()]
                if live_for_sid:
                    live_for_sid[0].cancel()
                    try:
                        await live_for_sid[0]
                    except asyncio.CancelledError:
                        pass

            elif kind == "cancel_session":
                broker.cancel_session(sid)
                await asyncio.sleep(0)
                assert broker.pending_count_for_session(sid) == 0

            # Per-step invariants across ALL sessions
            counts_map = broker.pending_counts_by_session()
            for s in sessions:
                expected_count = len(broker.list_approvals(s)) + len(broker.list_questions(s))
                assert broker.pending_count_for_session(s) == expected_count
                assert counts_map.get(s, 0) == expected_count
                w = broker.user_wait_seconds(s)
                assert w >= prev_wait[s] >= 0.0
                prev_wait[s] = w

        # Drain remaining pending requests via cancel_session and prove zero hung futures
        for s in sessions:
            broker.cancel_session(s)
        await asyncio.sleep(0)
        for s in sessions:
            assert broker.pending_count_for_session(s) == 0

        for _, destructive, task in all_tasks:
            try:
                res = await asyncio.wait_for(task, timeout=1.0)
            except asyncio.CancelledError:
                continue
            if destructive and hasattr(res, "remember"):
                assert getattr(res, "remember") is False

    asyncio.run(_run())
