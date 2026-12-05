"""Child process for the cross-process TaskStore tests in test_race_claim.py.

Run as a script: python race_child.py <mode> <store root> [options]. The parent kills it by pid.
Cross-process gates are plain files: a child announces a moment by creating a file (the file holds the
child's own pid, which on Windows differs from the launcher pid that Popen reports) and waits for a
release by polling for another file. A claiming child that lingers stays alive after it reports, because
the store treats a task claimed by an exited process as orphaned.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path


def wait_for(path: Path, timeout: float = 20.0) -> None:
    deadline = time.monotonic() + timeout
    while not path.exists():
        if time.monotonic() > deadline:
            raise SystemExit(f"gate timeout: {path}")
        time.sleep(0.002)


def touch(path: str | None) -> None:
    if path:
        tmp = Path(path + ".tmp")
        tmp.write_text(str(os.getpid()), encoding="utf-8")
        tmp.replace(path)


def install_pauses(args) -> None:
    from penna.task import store as store_mod

    if args.pause_unlink_signal:
        real_unlink = Path.unlink
        state = {"paused": False}

        def unlink(self, *a, **k):
            # In a process that never held the lock, the first .lock unlink is the stale-lock branch.
            if self.name == ".lock" and not state["paused"]:
                state["paused"] = True
                touch(args.pause_unlink_signal)
                wait_for(Path(args.pause_unlink_wait))
            return real_unlink(self, *a, **k)

        Path.unlink = unlink

    if args.pause_write_signal:
        real_write = store_mod.TaskStore._write

        def write(self, task):
            touch(args.pause_write_signal)
            wait_for(Path(args.pause_write_wait))
            return real_write(self, task)

        store_mod.TaskStore._write = write


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("mode", choices=["claim", "hold-lock", "claim-and-sleep"])
    ap.add_argument("root")
    ap.add_argument("--agent", default="child")
    ap.add_argument("--tasks", default="1")
    ap.add_argument("--ready")
    ap.add_argument("--gate")
    ap.add_argument("--out")
    ap.add_argument("--linger", action="store_true")
    ap.add_argument("--pause-unlink-signal")
    ap.add_argument("--pause-unlink-wait")
    ap.add_argument("--pause-write-signal")
    ap.add_argument("--pause-write-wait")
    args = ap.parse_args()

    from penna.task.store import TaskError, TaskStore

    store = TaskStore(Path(args.root))
    install_pauses(args)

    if args.mode == "hold-lock":
        with store._locked():
            touch(args.ready)
            time.sleep(600)
        return

    ids = args.tasks.split(",")
    if args.mode == "claim-and-sleep":
        store.update(ids[0], agent=args.agent, status="in_progress")
        touch(args.ready)
        time.sleep(600)
        return

    touch(args.ready)
    if args.gate:
        wait_for(Path(args.gate))
    results = {}
    for tid in ids:
        try:
            store.update(tid, agent=args.agent, status="in_progress")
            results[tid] = "ok"
        except TaskError as e:
            results[tid] = f"error: {e}"
    if args.out:
        tmp = Path(args.out + ".tmp")
        tmp.write_text(json.dumps(results), encoding="utf-8")
        tmp.replace(args.out)
    if args.linger:
        time.sleep(600)


if __name__ == "__main__":
    sys.exit(main())
