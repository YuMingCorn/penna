"""Background subagent task runner, lifecycle state transitions, priority notices, and join barriers."""

from __future__ import annotations

import asyncio
import itertools
import time
from collections import deque
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from enum import IntEnum
from typing import Literal

from penna.config.defaults import int_constant
from penna.utils.async_ops import settle

TaskState = Literal["pending", "running", "idle", "completed", "failed", "killed", "cancelled"]
TERMINAL_STATES = frozenset({"completed", "failed", "killed", "cancelled"})
TRANSITIONS: dict[str, frozenset[str]] = {
    "pending": frozenset({"running", "killed", "cancelled"}),
    "running": frozenset({"idle", "completed", "failed", "killed", "cancelled"}),
    "idle": frozenset({"running", "completed", "failed", "killed", "cancelled"}),
    "completed": frozenset(),
    "failed": frozenset(),
    "killed": frozenset(),
    "cancelled": frozenset(),
}

CoroFactory = Callable[[], Awaitable[object]]


class NoticePriority(IntEnum):
    """Priority tiers for the lead Priority Mailbox (lower integer is higher priority)."""

    P0_CANCEL = 0
    P1_USER = 1
    P2_QUESTION = 2
    P3_COMPLETION = 3


NoticeKind = Literal["question", "completion", "barrier_resolved", "escalation"]


@dataclass(frozen=True, slots=True)
class RunnerNotice:
    """Priority-ordered mailbox notice queued for a task owner."""

    priority: NoticePriority
    kind: NoticeKind
    owner: str
    task_id: str = ""
    agent_name: str = ""
    summary: str = ""
    barrier_id: str = ""
    seq: int = 0


@dataclass(slots=True)
class JoinBarrier:
    """Non-blocking synchronization barrier over a set of background subagents."""

    barrier_id: str
    owner: str
    targets: tuple[str, ...]
    settled: dict[str, str]
    resolved: bool = False
    cancelled: bool = False
    _canonical_map: dict[str, str] = field(default_factory=dict, repr=False)
    _on_resolved: Callable[[JoinBarrier, str], None] | None = field(default=None, repr=False)


class InvalidTaskTransitionError(ValueError):
    """Raised when a background task state transition violates the runner state machine."""


def check_transition(old: str, new: str) -> None:
    """old → new 不合法時丟 InvalidTaskTransitionError（包含不認得的狀態）。"""
    if new not in TRANSITIONS.get(old, frozenset()):
        raise InvalidTaskTransitionError(f"illegal task transition {old!r} -> {new!r}")


@dataclass
class TaskRecord:
    id: str
    name: str
    description: str = ""
    state: TaskState = "pending"
    created_at: float = field(default_factory=time.time)
    started_at: float | None = None
    finished_at: float | None = None
    result: object = None
    error: str = ""
    depth: int = 0
    permission_mode: str = ""
    owner: str = "lead"
    agent_name: str = ""
    worktree_id: str = ""
    worktree_branch: str = ""
    idle_reason: str = ""
    tombstone_reason: str = ""
    wake_count: int = 0
    hop_count: int = 0

    @property
    def done(self) -> bool:
        return self.state in TERMINAL_STATES

    @property
    def is_idle(self) -> bool:
        return self.state == "idle"


DELIVERED_TASKS_KEPT = 32


class TaskLimitError(RuntimeError):
    ...


class BackgroundTaskRunner:
    def __init__(self) -> None:
        self._ids = itertools.count(1)
        self._notice_seq = itertools.count(1)
        self._barrier_ids = itertools.count(1)
        self._records: dict[str, TaskRecord] = {}
        self._factories: dict[str, CoroFactory] = {}
        self._tasks: dict[str, asyncio.Task[object]] = {}
        self._finished: dict[str, asyncio.Event] = {}
        self._notices: dict[str, list[str]] = {}
        self._priority_notices: dict[str, list[RunnerNotice]] = {}
        self._cancelled_tombstones: dict[str, str] = {}
        self._barriers: dict[str, JoinBarrier] = {}
        self._session_log_by_task_id: dict[str, Callable[..., None]] = {}
        self._delivered: deque[str] = deque()

    def live_count(self) -> int:
        return sum(1 for r in self._records.values() if r.state in ("pending", "running"))

    def get(self, task_id: str) -> TaskRecord | None:
        return self._records.get(task_id)

    def find(self, key: str, *, owner: str | None = None) -> TaskRecord | None:
        """Look up a background subagent record by `task_N` id or subagent name (`sub1`)."""
        if rec := self._records.get(key):
            return rec
        if owner is not None:
            for rec in reversed(list(self._records.values())):
                if rec.agent_name == key and rec.owner == owner:
                    return rec
        for rec in reversed(list(self._records.values())):
            if rec.agent_name == key:
                return rec
        return None

    def list_records(self) -> list[TaskRecord]:
        return list(self._records.values())

    def has_room(self, limit: int) -> bool:
        return self.live_count() < limit

    def is_cancelled(self, key: str) -> bool:
        """Return True if ``key`` (task_id or agent_name) holds an irreversible cancel/kill tombstone."""
        if not key:
            return False
        if key in self._cancelled_tombstones:
            return True
        rec = self.find(key)
        if rec is None:
            return False
        if rec.state in ("cancelled", "killed"):
            return True
        if rec.id in self._cancelled_tombstones:
            return True
        return bool(rec.agent_name and rec.agent_name in self._cancelled_tombstones)

    def _has_other_live_agent(self, rec: TaskRecord) -> bool:
        if not rec.agent_name:
            return False
        return any(
            other.id != rec.id and other.agent_name == rec.agent_name and not other.done
            for other in self._records.values()
        )

    def mark_cancelled(self, key: str, *, reason: str = "cancelled") -> bool:
        """Record an irreversible cancellation tombstone, cancel live task, drop notices, and update barriers."""
        if not key:
            return False
        newly_marked = key not in self._cancelled_tombstones
        self._cancelled_tombstones[key] = reason
        rec = self.find(key)
        keys_to_drop: set[str] = {key}
        if rec is not None:
            keys_to_drop.add(rec.id)
            if rec.id not in self._cancelled_tombstones:
                newly_marked = True
            self._cancelled_tombstones[rec.id] = reason
            tombstone_name = bool(rec.agent_name) and (
                key == rec.agent_name or not self._has_other_live_agent(rec)
            )
            if tombstone_name:
                keys_to_drop.add(rec.agent_name)
                if rec.agent_name not in self._cancelled_tombstones:
                    newly_marked = True
                self._cancelled_tombstones[rec.agent_name] = reason
            rec.tombstone_reason = rec.tombstone_reason or reason
            self._factories.pop(rec.id, None)
            if not rec.done:
                rec.error = rec.error or reason
                self._transition(rec, "cancelled")
                newly_marked = True
            task = self._tasks.pop(rec.id, None)
            if task is not None and not task.done():
                task.cancel()
            finished = self._finished.get(rec.id)
            if finished is not None:
                finished.set()
            wal = self._session_log_by_task_id.pop(rec.id, None)
            if wal is not None:
                wal("bg_task_finished", task_id=rec.id, state=rec.state)
            self._settle_target_in_barriers(rec, f"cancelled ({reason})")
            if key == rec.agent_name:
                self._settle_key_in_barriers(key, f"cancelled ({reason})")
        else:
            self._settle_key_in_barriers(key, f"cancelled ({reason})")

        self._purge_notices_for_keys(keys_to_drop)
        return newly_marked

    def _purge_notices_for_keys(self, keys_to_drop: set[str]) -> None:
        for owner, items in list(self._priority_notices.items()):
            kept = [
                n for n in items
                if n.task_id not in keys_to_drop and n.agent_name not in keys_to_drop
            ]
            if kept:
                self._priority_notices[owner] = kept
            else:
                self._priority_notices.pop(owner, None)
        for owner, ids in list(self._notices.items()):
            kept_ids = [i for i in ids if i not in keys_to_drop]
            if kept_ids:
                self._notices[owner] = kept_ids
            else:
                self._notices.pop(owner, None)

    def _purge_notices_for_task(self, task_id: str) -> None:
        keys_to_drop: set[str] = {task_id}
        rec = self._records.get(task_id)
        if rec is not None and rec.agent_name:
            keys_to_drop.add(rec.agent_name)
        self._purge_notices_for_keys(keys_to_drop)

    def _enqueue_notice(
        self,
        *,
        priority: NoticePriority,
        kind: NoticeKind,
        owner: str,
        task_id: str = "",
        agent_name: str = "",
        summary: str = "",
        barrier_id: str = "",
    ) -> RunnerNotice:
        notice = RunnerNotice(
            priority=priority,
            kind=kind,
            owner=owner,
            task_id=task_id,
            agent_name=agent_name,
            summary=summary,
            barrier_id=barrier_id,
            seq=next(self._notice_seq),
        )
        self._priority_notices.setdefault(owner, []).append(notice)
        return notice

    def enqueue_question(self, owner: str, task_id: str, agent_name: str, question: str) -> RunnerNotice:
        """Enqueue a P2 subagent question notice (never suppressed by Join Barriers)."""
        return self._enqueue_notice(
            priority=NoticePriority.P2_QUESTION,
            kind="question",
            owner=owner,
            task_id=task_id,
            agent_name=agent_name,
            summary=question,
        )

    def enqueue_escalation(self, owner: str, task_id: str, agent_name: str, message: str) -> RunnerNotice:
        """Enqueue a P2 escalation notice (e.g. hop/wake ceiling reached)."""
        return self._enqueue_notice(
            priority=NoticePriority.P2_QUESTION,
            kind="escalation",
            owner=owner,
            task_id=task_id,
            agent_name=agent_name,
            summary=message,
        )

    def enqueue_completion(self, owner: str, task_id: str, agent_name: str, summary: str) -> RunnerNotice:
        """Enqueue a P3 completion notice."""
        return self._enqueue_notice(
            priority=NoticePriority.P3_COMPLETION,
            kind="completion",
            owner=owner,
            task_id=task_id,
            agent_name=agent_name,
            summary=summary,
        )

    def has_notices(self, owner: str, *, min_priority: NoticePriority | None = None) -> bool:
        p_items = self._priority_notices.get(owner)
        if min_priority is not None:
            return any(n.priority <= min_priority for n in (p_items or ()))
        return bool(p_items or self._notices.get(owner))

    def highest_notice_priority(self, owner: str) -> NoticePriority | None:
        p_items = self._priority_notices.get(owner)
        if p_items:
            best = min(n.priority for n in p_items)
            if self._notices.get(owner):
                return min(best, NoticePriority.P3_COMPLETION)
            return best
        if self._notices.get(owner):
            return NoticePriority.P3_COMPLETION
        return None

    def drain_priority_notices(self, owner: str) -> list[RunnerNotice]:
        """Drain all queued notices for ``owner`` ordered by ``(priority, seq)``."""
        items = self._priority_notices.pop(owner, [])
        items.sort(key=lambda n: (int(n.priority), n.seq))
        mirrored_ids = {n.task_id for n in items if n.kind == "completion" and n.task_id}
        if mirrored_ids and (legacy := self._notices.get(owner)):
            kept = [tid for tid in legacy if tid not in mirrored_ids]
            if kept:
                self._notices[owner] = kept
            else:
                self._notices.pop(owner, None)
            self._delivered.extend(tid for tid in legacy if tid in mirrored_ids)
            self._forget_old_delivered()
        return items

    def drain(self, owner: str) -> list[TaskRecord]:
        ids = self._notices.pop(owner, [])
        if ids and (p_items := self._priority_notices.get(owner)):
            id_set = set(ids)
            kept = [n for n in p_items if not (n.kind == "completion" and n.task_id in id_set)]
            if kept:
                self._priority_notices[owner] = kept
            else:
                self._priority_notices.pop(owner, None)
        delivered = [self._records[i] for i in ids if i in self._records]
        self._delivered.extend(ids)
        self._forget_old_delivered()
        return delivered

    def _forget_old_delivered(self) -> None:
        while len(self._delivered) > DELIVERED_TASKS_KEPT:
            task_id = self._delivered.popleft()
            rec = self._records.get(task_id)
            if rec is not None and rec.is_idle:
                continue
            self._records.pop(task_id, None)
            self._finished.pop(task_id, None)

    def _is_barrier_covered(self, rec: TaskRecord) -> bool:
        keys = {rec.id}
        if rec.agent_name:
            keys.add(rec.agent_name)
        for barrier in self._barriers.values():
            if barrier.owner != rec.owner or barrier.cancelled or barrier.resolved:
                continue
            if keys.intersection(barrier._canonical_map.values()) or keys.intersection(barrier.targets):
                return True
        return False

    @staticmethod
    def _synthesize_barrier_summary(barrier: JoinBarrier) -> str:
        lines = [f"Join barrier {barrier.barrier_id} resolved ({len(barrier.targets)} target(s)):"]
        for target in barrier.targets:
            status = barrier.settled.get(target, "settled")
            lines.append(f"- {target}: {status}")
        return "\n".join(lines)

    def _maybe_resolve_barrier(self, barrier: JoinBarrier) -> None:
        if barrier.resolved or barrier.cancelled:
            return
        if len(barrier.settled) < len(barrier.targets):
            return
        barrier.resolved = True
        summary = self._synthesize_barrier_summary(barrier)
        self._enqueue_notice(
            priority=NoticePriority.P3_COMPLETION,
            kind="barrier_resolved",
            owner=barrier.owner,
            summary=summary,
            barrier_id=barrier.barrier_id,
        )
        cb = barrier._on_resolved
        if cb is not None:
            cb(barrier, summary)

    def _settle_target_in_barriers(self, rec: TaskRecord, outcome: str) -> bool:
        """Mark ``rec`` settled in matching open barriers. Returns True if any barrier covered it."""
        covered = False
        keys = {rec.id}
        if rec.agent_name:
            keys.add(rec.agent_name)
        for barrier in list(self._barriers.values()):
            if barrier.cancelled or barrier.resolved:
                continue
            matched = [
                label for label in barrier.targets
                if (
                    barrier._canonical_map.get(label) == rec.id
                    or (
                        barrier.owner == rec.owner
                        and barrier._canonical_map.get(label, label) == label
                        and label in keys
                    )
                )
            ]
            if not matched:
                continue
            if barrier.owner == rec.owner:
                covered = True
            for label in matched:
                barrier.settled.setdefault(label, outcome)
            self._maybe_resolve_barrier(barrier)
        return covered

    def _settle_key_in_barriers(self, key: str, outcome: str) -> bool:
        covered = False
        for barrier in list(self._barriers.values()):
            if barrier.cancelled or barrier.resolved:
                continue
            if key in barrier.targets or key in barrier._canonical_map.values():
                covered = True
                for label in barrier.targets:
                    if label == key or barrier._canonical_map.get(label) == key:
                        barrier.settled.setdefault(label, outcome)
                self._maybe_resolve_barrier(barrier)
        return covered

    def _target_initial_status(self, target: str, *, owner: str | None = None) -> tuple[str, str | None]:
        rec = self.find(target, owner=owner)
        if rec is None:
            if self.is_cancelled(target):
                return target, f"cancelled ({self._cancelled_tombstones.get(target, 'cancelled')})"
            return target, None
        if rec.state in TERMINAL_STATES:
            failed_attr = bool(getattr(rec.result, "failed", False))
            if rec.state == "completed" and not failed_attr:
                return rec.id, "completed"
            return rec.id, f"{rec.state}" + (f" ({rec.error[:80]})" if rec.error else "")
        if rec.state == "idle" and rec.idle_reason == "turn_complete":
            failed_attr = bool(getattr(rec.result, "failed", False))
            return rec.id, "failed" if failed_attr else "done (idle)"
        return rec.id, None

    def register_barrier(
        self,
        owner: str,
        targets: Sequence[str],
        *,
        on_resolved: Callable[[JoinBarrier, str], None] | None = None,
    ) -> JoinBarrier:
        """Register a non-blocking Join Barrier suppressing per-target P3 completions until all settle."""
        deduped = tuple(dict.fromkeys(t for t in targets if t))
        barrier_id = f"barrier_{next(self._barrier_ids)}"
        settled: dict[str, str] = {}
        canonical: dict[str, str] = {}
        for label in deduped:
            canon_id, initial = self._target_initial_status(label, owner=owner)
            canonical[label] = canon_id
            if initial is not None:
                settled[label] = initial
        barrier = JoinBarrier(
            barrier_id=barrier_id,
            owner=owner,
            targets=deduped,
            settled=settled,
            _canonical_map=canonical,
            _on_resolved=on_resolved,
        )
        self._barriers[barrier_id] = barrier
        self._maybe_resolve_barrier(barrier)
        return barrier

    def active_barriers(self, owner: str) -> tuple[JoinBarrier, ...]:
        """Return currently open (unresolved, uncancelled) Join Barriers owned by ``owner``."""
        return tuple(
            b for b in self._barriers.values()
            if b.owner == owner and not b.resolved and not b.cancelled
        )

    def cancel_barriers(self, owner: str | None = None) -> list[JoinBarrier]:
        """Cancel all open Join Barriers (optionally restricted to ``owner``)."""
        cancelled: list[JoinBarrier] = []
        for barrier in list(self._barriers.values()):
            if barrier.resolved or barrier.cancelled:
                continue
            if owner is not None and barrier.owner != owner:
                continue
            barrier.cancelled = True
            cancelled.append(barrier)
        return cancelled

    def cancel_all(self, owner: str | None = None, *, reason: str = "cancelled") -> list[asyncio.Task[object]]:
        """Tombstone and cancel matching non-terminal tasks, open barriers, and pending notices."""
        cancelled_tasks: list[asyncio.Task[object]] = []
        for rec in list(self._records.values()):
            if owner is not None and rec.owner != owner:
                continue
            task = self._tasks.get(rec.id)
            if task is not None:
                cancelled_tasks.append(task)
            if not rec.done:
                self.mark_cancelled(rec.id, reason=reason)
        self.cancel_barriers(owner)
        if owner is not None:
            self._priority_notices.pop(owner, None)
            self._notices.pop(owner, None)
        else:
            self._priority_notices.clear()
            self._notices.clear()
        return cancelled_tasks

    def transition_to_idle(
        self,
        task_id: str,
        *,
        reason: str = "turn_complete",
        result: object = None,
        emit_notice: bool = True,
    ) -> TaskRecord:
        """Transition a running task into non-terminal ``idle``, keeping its record alive."""
        if self.is_cancelled(task_id):
            raise RuntimeError(f"cannot transition cancelled task {task_id!r} to idle")
        rec = self._require(task_id)
        if rec.state == "idle":
            if result is not None and rec.result is None:
                rec.result = result
            if reason and not rec.idle_reason:
                rec.idle_reason = reason
            return rec
        rec.idle_reason = reason
        if result is not None:
            rec.result = result
        self._transition(rec, "idle")
        self._tasks.pop(task_id, None)
        finished = self._finished.get(task_id)
        if finished is not None:
            finished.set()
        if reason == "turn_complete":
            failed_attr = bool(getattr(rec.result, "failed", False))
            outcome = "failed" if failed_attr else "done (idle)"
            covered = self._settle_target_in_barriers(rec, outcome)
            if not covered and emit_notice:
                summary = str(rec.result) if rec.result is not None else rec.name
                self._notices.setdefault(rec.owner, []).append(rec.id)
                self.enqueue_completion(rec.owner, rec.id, rec.agent_name or rec.name, summary)
        return rec

    def wake_from_idle(self, task_id: str, coro_factory: CoroFactory) -> TaskRecord:
        """Cold-wake an idle task if not tombstoned, incrementing ``wake_count``."""
        if self.is_cancelled(task_id):
            raise RuntimeError(f"cannot wake cancelled task {task_id!r}")
        rec = self._require(task_id)
        if rec.state != "idle":
            raise InvalidTaskTransitionError(f"cannot wake task {task_id} from state {rec.state!r}")
        self._transition(rec, "running")
        rec.idle_reason = ""
        rec.wake_count += 1
        start_wake_count = rec.wake_count
        self._finished[rec.id] = asyncio.Event()
        task = asyncio.ensure_future(self._run(rec, coro_factory, start_wake_count))

        def _done(t: asyncio.Task[object], r: TaskRecord = rec, wc: int = start_wake_count) -> None:
            self._on_task_done(t, r, wc)

        task.add_done_callback(_done)
        self._tasks[rec.id] = task
        return rec

    def reassign(self, old_owner: str, new_owner: str) -> list[str]:
        if old_owner == new_owner:
            return []
        undelivered = set(self._notices.pop(old_owner, []))
        moved = [
            r.id for r in self._records.values()
            if r.owner == old_owner and (not r.done or r.id in undelivered)
        ]
        for task_id in moved:
            self._records[task_id].owner = new_owner
        if undelivered:
            self._notices.setdefault(new_owner, []).extend(i for i in moved if i in undelivered)
        p_items = self._priority_notices.pop(old_owner, [])
        if p_items:
            moved_set = set(moved)
            keep_old: list[RunnerNotice] = []
            for n in p_items:
                if n.task_id in moved_set or not n.task_id:
                    self._priority_notices.setdefault(new_owner, []).append(
                        RunnerNotice(
                            priority=n.priority, kind=n.kind, owner=new_owner,
                            task_id=n.task_id, agent_name=n.agent_name,
                            summary=n.summary, barrier_id=n.barrier_id, seq=n.seq,
                        )
                    )
                else:
                    keep_old.append(n)
            if keep_old:
                self._priority_notices[old_owner] = keep_old
        for barrier in self._barriers.values():
            if barrier.owner == old_owner and not barrier.resolved and not barrier.cancelled:
                barrier.owner = new_owner
        return moved

    def submit_nowait(
        self,
        name: str,
        coro_factory: CoroFactory,
        *,
        description: str = "",
        depth: int = 0,
        permission_mode: str = "",
        owner: str = "lead",
        start: bool = True,
        limit: int | None = None,
        wal: Callable[..., None] | None = None,
        agent_name: str = "",
        worktree_id: str = "",
        worktree_branch: str = "",
    ) -> TaskRecord:
        """同步建立任務（pending）；start=True 時立即排程開始。還沒結束的任務已有 limit 個時丟 TaskLimitError。"""
        limit = int_constant("MAX_BACKGROUND_TASKS") if limit is None else limit
        if not self.has_room(limit):
            raise TaskLimitError(
                f"{self.live_count()} background tasks are already running (limit {limit}); "
                "wait for one to finish or stop one first"
            )
        rec = TaskRecord(
            id=f"task_{next(self._ids)}", name=name, description=description, depth=depth,
            permission_mode=permission_mode, owner=owner, agent_name=agent_name,
            worktree_id=worktree_id, worktree_branch=worktree_branch,
        )
        self._records[rec.id] = rec
        self._factories[rec.id] = coro_factory
        self._finished[rec.id] = asyncio.Event()
        if wal is not None:
            self._session_log_by_task_id[rec.id] = wal
            wal("bg_task_started", task_id=rec.id, task_kind="subagent", name=name)
        if start:
            self.start(rec.id)
        return rec

    async def submit(
        self,
        name: str,
        coro_factory: CoroFactory,
        *,
        description: str = "",
        depth: int = 0,
        permission_mode: str = "",
        owner: str = "lead",
        start: bool = True,
        limit: int | None = None,
        wal: Callable[..., None] | None = None,
        agent_name: str = "",
        worktree_id: str = "",
        worktree_branch: str = "",
    ) -> TaskRecord:
        return self.submit_nowait(
            name, coro_factory, description=description, depth=depth,
            permission_mode=permission_mode, owner=owner, start=start, limit=limit, wal=wal,
            agent_name=agent_name, worktree_id=worktree_id, worktree_branch=worktree_branch,
        )

    def start(self, task_id: str) -> TaskRecord:
        rec = self._require(task_id)
        self._transition(rec, "running")
        factory = self._factories.pop(rec.id)
        start_wake_count = rec.wake_count
        task = asyncio.ensure_future(self._run(rec, factory, start_wake_count))

        def _done(t: asyncio.Task[object], r: TaskRecord = rec, wc: int = start_wake_count) -> None:
            self._on_task_done(t, r, wc)

        task.add_done_callback(_done)
        self._tasks[rec.id] = task
        return rec

    def kill(self, task_id: str) -> bool:
        rec = self._records.get(task_id)
        if rec is None or rec.done:
            return False
        was_idle = rec.state == "idle"
        rec.error = rec.error or "killed"
        rec.tombstone_reason = rec.tombstone_reason or "killed"
        self._cancelled_tombstones.setdefault(rec.id, "killed")
        if rec.agent_name and not self._has_other_live_agent(rec):
            self._cancelled_tombstones.setdefault(rec.agent_name, "killed")
        self._transition(rec, "killed")
        self._factories.pop(task_id, None)
        self._purge_notices_for_task(rec.id)
        task = self._tasks.get(task_id)
        if task is not None and not task.done():
            task.cancel()
        else:
            self._settle(rec, force_from_idle=was_idle)
        return True

    async def shutdown(self) -> None:
        for rec in list(self._records.values()):
            if not rec.done:
                self.kill(rec.id)
        try:
            async with asyncio.timeout(1.5):
                await settle(list(self._tasks.values()))
        except TimeoutError:
            pass

    def _require(self, task_id: str) -> TaskRecord:
        rec = self._records.get(task_id)
        if rec is None:
            raise KeyError(f"unknown background task {task_id!r}")
        return rec

    @staticmethod
    def _transition(rec: TaskRecord, new: TaskState) -> None:
        check_transition(rec.state, new)
        rec.state = new
        now = time.time()
        if new == "running":
            rec.started_at = now
        if new in TERMINAL_STATES:
            rec.finished_at = now

    def _settle(self, rec: TaskRecord, *, force_from_idle: bool = False) -> None:
        if rec.state == "idle":
            return
        finished = self._finished.get(rec.id)
        if finished is None or (finished.is_set() and not force_from_idle):
            return
        finished.set()
        self._tasks.pop(rec.id, None)
        if rec.state != "cancelled":
            failed_attr = bool(getattr(rec.result, "failed", False))
            if rec.state == "killed":
                outcome = f"killed ({rec.error[:80]})" if rec.error else "killed"
            else:
                outcome = "failed" if (rec.state != "completed" or failed_attr) else "completed"
            covered = self._settle_target_in_barriers(rec, outcome)
            if not covered and rec.state != "killed":
                self._notices.setdefault(rec.owner, []).append(rec.id)
                summary = str(rec.result) if rec.state == "completed" and rec.result is not None else rec.error
                self.enqueue_completion(rec.owner, rec.id, rec.agent_name or rec.name, summary)
        wal = self._session_log_by_task_id.pop(rec.id, None)
        if wal is not None:
            wal("bg_task_finished", task_id=rec.id, state=rec.state)

    def _on_task_done(self, task: asyncio.Task[object], rec: TaskRecord, start_wake_count: int) -> None:
        """協程還沒開始就被取消時 _run 的 finally 不會執行，這裡補上收尾。"""
        if self._tasks.get(rec.id) is not task or rec.wake_count != start_wake_count:
            return
        if rec.state == "running":
            rec.error = rec.error or "cancelled"
            self._transition(rec, "killed")
        self._settle(rec)

    async def _run(self, rec: TaskRecord, factory: CoroFactory, start_wake_count: int) -> None:
        my_task = asyncio.current_task()
        try:
            try:
                result = await factory()
            except asyncio.CancelledError:
                if self._tasks.get(rec.id) is my_task and rec.wake_count == start_wake_count and rec.state == "running":
                    rec.error = rec.error or "cancelled"
                    self._transition(rec, "killed")
                raise
            except Exception as e:
                if self._tasks.get(rec.id) is my_task and rec.wake_count == start_wake_count and rec.state == "running":
                    rec.error = f"{type(e).__name__}: {e}"
                    self._transition(rec, "failed")
            else:
                if self._tasks.get(rec.id) is my_task and rec.wake_count == start_wake_count and rec.state == "running":
                    rec.result = result
                    self._transition(rec, "completed")
        finally:
            if self._tasks.get(rec.id) is my_task and rec.wake_count == start_wake_count:
                self._settle(rec)
