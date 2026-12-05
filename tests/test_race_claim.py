"""Scenario 10: real child processes that share one TaskStore directory.

These tests run at the TaskStore level, not through two full penna CLI processes. TaskStore is the
only shared component. Cross-process gates are files, never sleeps. Every child is killed by pid.
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

from penna.task.store import TaskError, TaskStore

CHILD = Path(__file__).with_name("race_child.py")


def wait_for_file(path: Path, timeout: float = 15.0, procs=()) -> bool:
    deadline = time.monotonic() + timeout
    while not path.exists():
        if time.monotonic() > deadline or any(p.poll() is not None for p in procs):
            return path.exists()
        time.sleep(0.005)
    return True


def wait_for_any(paths, timeout: float = 15.0, procs=()) -> bool:
    deadline = time.monotonic() + timeout
    while not any(p.exists() for p in paths):
        if time.monotonic() > deadline or any(p.poll() is not None for p in procs):
            return any(p.exists() for p in paths)
        time.sleep(0.005)
    return True


def kill_and_wait_gone(proc: subprocess.Popen, pid_file: Path) -> int:
    """Kill a child and wait until the pid it wrote itself is gone (on Windows Popen holds a launcher)."""
    from penna.task.store import _process_gone

    real_pid = int(pid_file.read_text(encoding="utf-8"))
    proc.kill()
    proc.wait(10)
    deadline = time.monotonic() + 10
    while not _process_gone(real_pid):
        assert time.monotonic() < deadline, f"child {real_pid} still alive"
        time.sleep(0.01)
    return real_pid


class Children:
    def __init__(self, tmp_path: Path):
        self.tmp = tmp_path
        self.procs: list[subprocess.Popen] = []

    def start(self, *args: str) -> subprocess.Popen:
        p = subprocess.Popen([sys.executable, str(CHILD), *args], stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT, text=True)
        self.procs.append(p)
        return p

    def kill_all(self) -> None:
        for p in self.procs:
            if p.poll() is None:
                p.kill()
        for p in self.procs:
            try:
                p.wait(10)
            except subprocess.TimeoutExpired:
                pass
            if p.stdout:
                p.stdout.close()

    def output(self, p: subprocess.Popen) -> str:
        return p.stdout.read() if p.poll() is not None and p.stdout else ""


def read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def test_two_processes_released_together_claim_same_task_one_winner(tmp_path):
    """10a. Both children poll for one gate file, then claim the same five tasks. One winner per task."""
    store = TaskStore.for_workdir(tmp_path)
    ids = [store.create(f"t{i}").id for i in range(5)]
    gate = tmp_path / "gate"
    kids = Children(tmp_path)
    try:
        specs = []
        for name in ("a", "b"):
            ready, out = tmp_path / f"{name}.ready", tmp_path / f"{name}.out"
            p = kids.start("claim", str(store.root), "--agent", name, "--tasks", ",".join(ids),
                           "--ready", str(ready), "--gate", str(gate), "--out", str(out), "--linger")
            specs.append((name, p, ready, out))
        for _, p, ready, _ in specs:
            assert wait_for_file(ready, procs=[p]), kids.output(p)
        gate.write_text("go", encoding="utf-8")
        for _, p, _, out in specs:
            assert wait_for_file(out, procs=[p]), kids.output(p)
        res = {name: read_json(out) for name, _, _, out in specs}
        for tid in ids:
            winners = [n for n in res if res[n][tid] == "ok"]
            assert len(winners) == 1, (tid, res)
            assert store.get(tid).owner == winners[0]
            assert store.get(tid).status == "in_progress"
    finally:
        kids.kill_all()


def test_killed_lock_holder_then_two_processes_reclaim_stale_lock_one_winner(tmp_path):
    """10b. The lock holder is killed, so the .lock file stays. Two processes then reclaim it.

    The interleaving is forced, so the result is deterministic and not statistical. If the store breaks
    stale lock files, child A sees the stale lock and pauses just before it removes it. Child B reclaims
    the lock and pauses inside its critical section, just before it writes the claim. Then A is released.
    That store must not let A break B's fresh lock. A store that releases the lock when its holder dies
    never reaches those pauses, so every gate also opens when the child has finished. Both designs must
    end with exactly one successful claim.
    """
    store = TaskStore.for_workdir(tmp_path)
    t = store.create("contested")
    kids = Children(tmp_path)
    try:
        held = tmp_path / "held"
        holder = kids.start("hold-lock", str(store.root), "--ready", str(held))
        assert wait_for_file(held, procs=[holder]), kids.output(holder)
        kill_and_wait_gone(holder, held)
        lock = store.root / ".lock"
        assert lock.exists(), "a killed holder leaves its lock file behind"
        old = time.time() - 120
        os.utime(lock, (old, old))

        a_saw, a_go, a_out = tmp_path / "a.saw", tmp_path / "a.go", tmp_path / "a.out"
        b_in, b_go, b_out = tmp_path / "b.in", tmp_path / "b.go", tmp_path / "b.out"
        a = kids.start("claim", str(store.root), "--agent", "a", "--tasks", t.id, "--out", str(a_out),
                       "--pause-unlink-signal", str(a_saw), "--pause-unlink-wait", str(a_go), "--linger")
        assert wait_for_any([a_saw, a_out], procs=[a]), kids.output(a)
        b = kids.start("claim", str(store.root), "--agent", "b", "--tasks", t.id, "--out", str(b_out),
                       "--pause-write-signal", str(b_in), "--pause-write-wait", str(b_go), "--linger")
        assert wait_for_any([b_in, b_out], procs=[b]), kids.output(b)
        a_go.write_text("go", encoding="utf-8")
        wait_for_file(a_out, timeout=2.0, procs=[a])
        b_go.write_text("go", encoding="utf-8")
        for name, p, out in (("a", a, a_out), ("b", b, b_out)):
            assert wait_for_file(out, procs=[p]), (name, kids.output(p))
        results = {"a": read_json(a_out)[t.id], "b": read_json(b_out)[t.id]}
        winners = [n for n, r in results.items() if r == "ok"]
        assert len(winners) == 1, results
        final = store.get(t.id)
        assert final.owner == winners[0] and final.status == "in_progress", (results, final)
    finally:
        kids.kill_all()


def test_live_process_inside_critical_section_blocks_second_claim(tmp_path):
    """10d. Guard. While a live process is paused inside the critical section, nobody else completes a claim."""
    store = TaskStore.for_workdir(tmp_path)
    t = store.create("contested")
    kids = Children(tmp_path)
    try:
        p_in, p_go, p_out = tmp_path / "p.in", tmp_path / "p.go", tmp_path / "p.out"
        q_ready, q_out = tmp_path / "q.ready", tmp_path / "q.out"
        first = kids.start("claim", str(store.root), "--agent", "p", "--tasks", t.id, "--out", str(p_out),
                           "--pause-write-signal", str(p_in), "--pause-write-wait", str(p_go), "--linger")
        assert wait_for_file(p_in, procs=[first]), kids.output(first)
        second = kids.start("claim", str(store.root), "--agent", "q", "--tasks", t.id, "--out", str(q_out),
                            "--ready", str(q_ready), "--linger")
        assert wait_for_file(q_ready, procs=[second]), kids.output(second)
        # 只有「在一段時間內沒有發生」這個否定結論需要等待；上限 1 秒遠小於鎖的 10 秒逾時。
        assert not wait_for_file(q_out, timeout=1.0, procs=[second]), "second claim finished inside the lock"
        p_go.write_text("go", encoding="utf-8")
        for name, p, out in (("p", first, p_out), ("q", second, q_out)):
            assert wait_for_file(out, procs=[p]), (name, kids.output(p))
        results = {"p": read_json(p_out)[t.id], "q": read_json(q_out)[t.id]}
        winners = [n for n, r in results.items() if r == "ok"]
        assert len(winners) == 1, results
        final = store.get(t.id)
        assert final.owner == winners[0] and final.status == "in_progress", (results, final)
    finally:
        kids.kill_all()


def test_threads_of_one_process_exclude_each_other(tmp_path):
    """Worker threads share one pid, so the lock must exclude them too."""
    import threading

    store = TaskStore.for_workdir(tmp_path)
    inside, overlap = [0], []

    def worker() -> None:
        for _ in range(5):
            with store._locked():
                inside[0] += 1
                if inside[0] > 1:
                    overlap.append(inside[0])
                time.sleep(0.005)
                inside[0] -= 1

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for th in threads:
        th.start()
    for th in threads:
        th.join(30)
    assert not any(th.is_alive() for th in threads)
    assert not overlap and inside[0] == 0


def test_task_claimed_by_killed_process_can_be_claimed_again(tmp_path):
    """10c. The operator requires that a task held by a dead process can be claimed by another process."""
    store = TaskStore.for_workdir(tmp_path)
    t = store.create("orphaned")
    kids = Children(tmp_path)
    try:
        ready = tmp_path / "holder.ready"
        holder = kids.start("claim-and-sleep", str(store.root), "--agent", "dead-agent",
                            "--tasks", t.id, "--ready", str(ready))
        assert wait_for_file(ready, procs=[holder]), kids.output(holder)
        assert store.get(t.id).owner == "dead-agent"
        kill_and_wait_gone(holder, ready)

        out = tmp_path / "second.out"
        second = kids.start("claim", str(store.root), "--agent", "second", "--tasks", t.id, "--out", str(out))
        assert wait_for_file(out, procs=[second]), kids.output(second)
        assert read_json(out)[t.id] == "ok", read_json(out)
        assert store.get(t.id).owner == "second"
    finally:
        kids.kill_all()


def _rewrite_task(store: TaskStore, task_id: str, drop=(), **fields) -> None:
    path = store.root / f"{task_id}.json"
    data = read_json(path)
    for key in drop:
        data.pop(key, None)
    data.update(fields)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


_FINISHED: list[subprocess.Popen] = []


def _finished_process_pid() -> int:
    # 保留 Popen 物件，Windows 上程序控制代碼不放掉，pid 就不會被別的程序重用。
    p = subprocess.Popen([sys.executable, "-c", "pass"])
    p.wait(30)
    _FINISHED.append(p)
    return p.pid


def test_claim_records_claimer_pid_and_host_and_hides_them(tmp_path):
    store = TaskStore.for_workdir(tmp_path)
    t = store.create("mine")
    claimed, _ = store.update(t.id, agent="alice", status="in_progress")
    assert (claimed.ownerPid, claimed.ownerHost) == (os.getpid(), socket.gethostname())
    stored = store.get(t.id)
    assert (stored.ownerPid, stored.ownerHost) == (os.getpid(), socket.gethostname())
    assert store.render() == "✱ #1 mine  [alice]"
    assert stored.line(store) == "✱ #1 mine  [alice]"


def test_process_liveness_check_does_not_touch_live_processes():
    from penna.task.store import _process_gone

    assert _process_gone(os.getpid()) is False
    assert _process_gone(_finished_process_pid()) is True
    assert _process_gone(0) is False


def test_claim_by_dead_process_on_this_host_is_taken_over_and_restamped(tmp_path):
    store = TaskStore.for_workdir(tmp_path)
    t = store.create("orphaned")
    store.update(t.id, agent="ghost", status="in_progress")
    _rewrite_task(store, t.id, ownerPid=_finished_process_pid(), ownerHost=socket.gethostname())
    taken, _ = store.update(t.id, agent="heir", status="in_progress")
    assert (taken.owner, taken.status) == ("heir", "in_progress")
    assert (taken.ownerPid, taken.ownerHost) == (os.getpid(), socket.gethostname())
    with pytest.raises(TaskError, match="heir"):
        store.update(t.id, agent="third", status="in_progress")


def test_claim_without_recorded_pid_is_still_refused(tmp_path):
    store = TaskStore.for_workdir(tmp_path)
    t = store.create("old data")
    store.update(t.id, agent="ghost", status="in_progress")
    _rewrite_task(store, t.id, drop=("ownerPid", "ownerHost"))
    assert store.get(t.id).ownerPid == 0
    with pytest.raises(TaskError, match="ghost"):
        store.update(t.id, agent="heir", status="in_progress")
    assert store.get(t.id).owner == "ghost"


def test_claim_recorded_on_another_host_is_still_refused(tmp_path):
    store = TaskStore.for_workdir(tmp_path)
    t = store.create("elsewhere")
    store.update(t.id, agent="ghost", status="in_progress")
    _rewrite_task(store, t.id, ownerPid=_finished_process_pid(), ownerHost="some-other-host")
    with pytest.raises(TaskError, match="ghost"):
        store.update(t.id, agent="heir", status="in_progress")
    assert store.get(t.id).owner == "ghost"


def test_claim_by_live_other_process_is_still_refused(tmp_path):
    store = TaskStore.for_workdir(tmp_path)
    t = store.create("held")
    kids = Children(tmp_path)
    try:
        ready = tmp_path / "holder.ready"
        holder = kids.start("claim-and-sleep", str(store.root), "--agent", "live-agent",
                            "--tasks", t.id, "--ready", str(ready))
        assert wait_for_file(ready, procs=[holder]), kids.output(holder)
        held = store.get(t.id)
        assert (held.ownerPid, held.ownerHost) == (int(ready.read_text(encoding="utf-8")), socket.gethostname())
        with pytest.raises(TaskError, match="live-agent"):
            store.update(t.id, agent="heir", status="in_progress")
        assert store.get(t.id).owner == "live-agent"
        assert holder.poll() is None
    finally:
        kids.kill_all()


def test_the_refusal_names_the_release_path_and_that_path_works(tmp_path):
    store = TaskStore.for_workdir(tmp_path)
    t = store.create("stuck")
    store.update(t.id, agent="ghost", status="in_progress")
    _rewrite_task(store, t.id, ownerPid=_finished_process_pid(), ownerHost="some-other-host")
    with pytest.raises(TaskError) as refused:
        store.update(t.id, agent="heir", status="in_progress")
    assert "pending" in str(refused.value) and "owner" in str(refused.value)
    store.update(t.id, agent="heir", status="pending")
    store.update(t.id, agent="heir", status="in_progress", owner="heir")
    assert store.get(t.id).owner == "heir"
