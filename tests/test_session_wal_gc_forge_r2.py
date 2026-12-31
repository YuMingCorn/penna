"""Forge Round 2 property, idempotency, performance, and recovery tests for the Session WAL & GC family."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from collections.abc import Iterator, Sequence
from pathlib import Path

import pytest
from hypothesis import given
from hypothesis import settings as hyp_settings
from hypothesis import strategies as st

from penna.context import session as session_mod
from penna.context import session_controller as controller_mod
from penna.context import session_gc as gc_mod
from penna.context.session import (
    DURABLE_KINDS,
    LIFECYCLE_KINDS,
    Recovery,
    Session,
    SessionControllerError,
    SessionLayout,
    acquire_controller,
    ensure_lead_controller_writable,
    release_controller,
    sessions_dir,
)
from penna.context.session_gc import plan_gc, run_gc
from penna.context.session_recovery import (
    is_session_lock_held,
    session_file_lock,
    unanswered_tool_calls,
)


def _setup_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    home = tmp_path / "penna_home"
    workdir = tmp_path / "workspace"
    home.mkdir(parents=True, exist_ok=True)
    workdir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("PENNA_HOME", str(home))
    return home, workdir


def _set_age_days(path: Path, days: float, now: float) -> None:
    ts = now - days * 86400.0
    os.utime(path, (ts, ts))


def _wal_lines(path: Path) -> list[dict[str, object]]:
    if not path.is_file():
        return []
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


@st.composite
def _tool_conversation(draw: st.DrawFn) -> list[dict[str, object]]:
    """Generate arbitrary valid/partial user, assistant(tool_calls), and tool message sequences."""
    turns = draw(st.integers(min_value=1, max_value=8))
    msgs: list[dict[str, object]] = []
    call_seq = 0
    open_ids: list[str] = []
    for t in range(turns):
        kind = draw(st.sampled_from(["user", "assistant_text", "assistant_tools", "tool_reply"]))
        if kind == "user":
            msgs.append({"role": "user", "content": f"u-{t}"})
        elif kind == "assistant_text":
            msgs.append({"role": "assistant", "content": f"a-{t}"})
        elif kind == "assistant_tools":
            n_calls = draw(st.integers(min_value=1, max_value=3))
            tcs: list[dict[str, object]] = []
            for _ in range(n_calls):
                call_seq += 1
                cid = f"call_{call_seq}"
                open_ids.append(cid)
                tcs.append({
                    "id": cid,
                    "type": "function",
                    "function": {"name": f"tool_{call_seq % 3}", "arguments": "{}"},
                })
            msgs.append({"role": "assistant", "content": "", "tool_calls": tcs})
        elif kind == "tool_reply" and open_ids:
            idx = draw(st.integers(min_value=0, max_value=len(open_ids) - 1))
            cid = open_ids.pop(idx)
            msgs.append({"role": "tool", "tool_call_id": cid, "content": f"ok-{cid}"})
    return msgs


@hyp_settings(max_examples=40, deadline=None)
@given(messages=_tool_conversation())
def test_hypothesis_session_repair_is_strictly_idempotent(
    tmp_path_factory: pytest.TempPathFactory,
    messages: list[dict[str, object]],
) -> None:
    root = tmp_path_factory.mktemp("repair_prop")
    sess = Session.create(root, persist=True)
    try:
        for msg in messages:
            sess.append(msg)
        expected_unanswered = unanswered_tool_calls(sess.messages)

        first = sess.repair()
        assert [(u.tool_call_id, u.name) for u in first] == expected_unanswered
        assert unanswered_tool_calls(sess.messages) == []

        msgs_after_first = list(sess.messages)
        wal_count_after_first = len(_wal_lines(sess.path))

        second = sess.repair()
        assert second == []
        assert sess.messages == msgs_after_first
        assert len(_wal_lines(sess.path)) == wal_count_after_first
    finally:
        sid = sess.id
        wal_exists = sess.path.is_file()
        sess.close()

    if wal_exists:
        reloaded = Session.load(root, sid)
        try:
            assert unanswered_tool_calls(reloaded.messages) == []
        finally:
            reloaded.close()


@hyp_settings(max_examples=30, deadline=None)
@given(messages=_tool_conversation(), cut_ratio=st.floats(min_value=0.0, max_value=1.0))
def test_hypothesis_session_rewind_double_call_is_idempotent(
    tmp_path_factory: pytest.TempPathFactory,
    messages: list[dict[str, object]],
    cut_ratio: float,
) -> None:
    root = tmp_path_factory.mktemp("rewind_prop")
    sess = Session.create(root, persist=True)
    try:
        for msg in messages:
            sess.append(msg)
        cut_idx = min(len(sess.messages), int(cut_ratio * (len(sess.messages) + 1)))

        sess.rewind(cut_idx)
        assert unanswered_tool_calls(sess.messages) == []
        msgs_after_first = list(sess.messages)
        epoch_after_first = sess.rewind_epoch
        wal_count_after_first = len(_wal_lines(sess.path))

        # Rewinding again to the exact resulting end length must be a strict no-op.
        second_prompt = sess.rewind(len(sess.messages))
        assert second_prompt == ""
        assert sess.messages == msgs_after_first
        assert sess.rewind_epoch == epoch_after_first
        assert len(_wal_lines(sess.path)) == wal_count_after_first
    finally:
        sess.close()


def test_run_gc_is_idempotent_and_legacy_plan_is_linear_in_scandir(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _home, workdir = _setup_home(tmp_path, monkeypatch)
    proj_dir = sessions_dir(workdir)
    proj_dir.mkdir(parents=True, exist_ok=True)
    now = time.time()

    n_sessions = 25
    for idx in range(n_sessions):
        sid = f"legacy-{idx:03d}"
        wal = proj_dir / f"{sid}.jsonl"
        sub = proj_dir / f"{sid}.worker.jsonl"
        lock = proj_dir / f"{sid}.lock"
        payload = json.dumps({"kind": "message", "message": {"role": "user", "content": f"msg-{idx}"}}) + "\n"
        wal.write_text(payload, encoding="utf-8")
        sub.write_text(payload, encoding="utf-8")
        lock.write_text("", encoding="utf-8")
        _set_age_days(wal, 45, now)
        _set_age_days(sub, 40, now)
        _set_age_days(lock, 45, now)

    scandir_calls = 0
    iterdir_calls = 0
    real_scandir = os.scandir
    real_iterdir = Path.iterdir

    def _counting_scandir(path: str | bytes | os.PathLike[str] = ".") -> object:
        nonlocal scandir_calls
        if isinstance(path, (str, os.PathLike)) and Path(path) == proj_dir:
            scandir_calls += 1
        return real_scandir(path)

    def _counting_iterdir(self: Path) -> Iterator[Path]:
        nonlocal iterdir_calls
        if self == proj_dir:
            iterdir_calls += 1
        return real_iterdir(self)

    monkeypatch.setattr(os, "scandir", _counting_scandir)
    monkeypatch.setattr(Path, "iterdir", _counting_iterdir)

    plan = plan_gc(workdir=workdir, older_than_days=30, now=now)
    assert len(plan.candidates) == n_sessions
    # O(1) directory scans per project regardless of N=25 legacy sessions (was 2*N = 50 iterdir calls!).
    assert iterdir_calls == 0
    assert scandir_calls <= 2

    # Size must equal wal + lock + worker without double-counting wal/lock.
    sample = plan.candidates[0]
    expected_size = (
        sample.layout.wal_path.stat().st_size
        + sample.layout.lock_path.stat().st_size
        + (proj_dir / f"{sample.session_id}.worker.jsonl").stat().st_size
    )
    assert sample.size_bytes == expected_size

    first = run_gc(workdir=workdir, older_than_days=30, now=now)
    assert first.errors == ()
    assert len(first.deleted_paths) == n_sessions
    assert first.reclaimed_bytes > 0

    second = run_gc(workdir=workdir, older_than_days=30, now=now)
    assert second.errors == ()
    assert second.candidates == ()
    assert second.deleted_paths == ()
    assert second.reclaimed_bytes == 0


def test_safe_delete_trace_dir_treats_concurrent_missing_dir_as_idempotent(tmp_path: Path) -> None:
    missing = tmp_path / "traces" / "already-gone"
    missing.parent.mkdir(parents=True, exist_ok=True)
    # Must not raise FileNotFoundError when concurrently deleted before os.replace.
    gc_mod._safe_delete_trace_dir(missing, "already-gone-trace")


def test_controller_acquire_release_idempotency_win32_cache_and_displaced_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _home, workdir = _setup_home(tmp_path, monkeypatch)
    sess = Session.create(workdir, persist=True)
    try:
        sess.append({"role": "user", "content": "init"})
        first = acquire_controller(sess.layout, "cli", lease_id="lease-abc")
        assert first.acquired is True
        assert first.lease is not None
        assert first.lease.epoch == 1

        # Re-acquiring with the same lease_id is strictly idempotent (no epoch bump).
        second = acquire_controller(sess.layout, "cli", lease_id="lease-abc")
        assert second.acquired is True
        assert second.lease == first.lease
        assert second.reclaimed_stale is False

        # Releasing twice returns True then False.
        assert release_controller(sess.layout, "lease-abc") is True
        assert release_controller(sess.layout, "lease-abc") is False

        # Verify shared _controller_displaced_error formatting across standalone and mixin paths.
        other = acquire_controller(sess.layout, "web")
        assert other.acquired and other.lease is not None
        with pytest.raises(SessionControllerError) as standalone_exc:
            ensure_lead_controller_writable(sess.layout, "stale-lease")
        sub_layout = SessionLayout.for_bundle_subagent(sess.layout, "worker1")
        sub_sess = Session(
            sub_layout.wal_path,
            persist=True,
            workdir=workdir,
            layout=sub_layout,
            lead_wal_path=sess.path,
            lead_controller_lease_id="stale-lease",
        )
        try:
            with pytest.raises(SessionControllerError) as mixin_exc:
                sub_sess.ensure_lead_controller_writable()
        finally:
            sub_sess.close()
        assert str(standalone_exc.value) == str(mixin_exc.value)
        assert standalone_exc.value.holder == other.lease
        assert mixin_exc.value.holder == other.lease
        release_controller(sess.layout, other.lease.lease_id)

        if sys.platform == "win32":
            controller_mod._win32_kernel32_fns.cache_clear()
            assert controller_mod.is_controller_pid_alive(os.getpid()) is True
            assert controller_mod.is_controller_pid_alive(os.getpid()) is True
            info = controller_mod._win32_kernel32_fns.cache_info()
            assert info.misses == 1
            assert info.hits >= 1
    finally:
        sess.close()


def test_lock_key_fast_path_and_unified_wal_batch_writer(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _home, workdir = _setup_home(tmp_path, monkeypatch)
    sess = Session.create(workdir, persist=True)
    try:
        sess.append({"role": "user", "content": "seed"})

        from_wal_calls = 0
        real_from_wal = SessionLayout.from_wal_path

        def _counting_from_wal(
            cls: type[SessionLayout],
            wal_path: Path,
            *,
            traces_root: Path | None = None,
        ) -> SessionLayout:
            nonlocal from_wal_calls
            from_wal_calls += 1
            return real_from_wal(wal_path, traces_root=traces_root)

        monkeypatch.setattr(SessionLayout, "from_wal_path", classmethod(_counting_from_wal))
        with session_file_lock(sess.path, lock_path=sess._lock_path, lock_key=sess._lock_key):
            assert is_session_lock_held(sess.path, lock_key=sess._lock_key) is True
        assert is_session_lock_held(sess.path, lock_key=sess._lock_key) is False
        assert from_wal_calls == 0

        # Verify _write_batch_locked passes lock_held=True and _write_record_locked delegates to it.
        observed_lock_held: list[bool] = []
        real_append_batch = session_mod._append_batch_raw

        def _spy_append_batch(
            path: Path,
            recs: Sequence[dict[str, object]],
            *,
            fsync: bool = True,
            lock_held: bool = False,
        ) -> None:
            observed_lock_held.append(lock_held)
            real_append_batch(path, recs, fsync=fsync, lock_held=lock_held)

        monkeypatch.setattr(session_mod, "_append_batch_raw", _spy_append_batch)
        with session_file_lock(sess.path, lock_path=sess._lock_path, lock_key=sess._lock_key), sess._io_lock:
            assert sess._write_record_locked({"kind": "message", "message": {"role": "user", "content": "one"}})
            assert sess._write_batch_locked([{"kind": "message", "message": {"role": "user", "content": "two"}}])
        assert observed_lock_held == [True, True]
    finally:
        sess.close()


def test_recovery_dismissed_persists_across_reloads_and_detects_later_crash(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _home, workdir = _setup_home(tmp_path, monkeypatch)
    assert "recovery_dismissed" in DURABLE_KINDS
    assert "recovery_dismissed" in LIFECYCLE_KINDS

    # Step 1: Simulate a crashed session with cut-off turn, lead orphan, child WAL orphan, and queued inbox item.
    sess = Session.create(workdir, persist=True)
    sid = sess.id
    sess.append({"role": "user", "content": "start work before crash"})
    sess._commit({
        "kind": "bg_task_started",
        "proc": "dead-proc-1",
        "task_id": "bg_lead_1",
        "task_kind": "bash",
        "name": "pytest -q",
    })
    child_layout = SessionLayout.for_bundle_subagent(sess.layout, "researcher")
    child_layout.wal_path.parent.mkdir(parents=True, exist_ok=True)
    child_layout.wal_path.write_text(
        json.dumps({
            "kind": "subagent_started",
            "proc": "dead-proc-1",
            "name": "researcher",
            "background": False,
        })
        + "\n",
        encoding="utf-8",
    )
    sess.enqueue_inbox("queued before crash")
    sess.close()

    # Step 2: Reload -> crash, orphans, and recovered inbox are all surfaced.
    loaded = Session.load(workdir, sid)
    try:
        assert loaded.recovery.crashed is True
        assert loaded.recovery.cut_off is True
        assert {o.id for o in loaded.recovery.orphans} == {"bg_lead_1", "researcher"}
        assert len(loaded.recovery.recovered_inbox) == 1
        assert any("上次執行沒有正常結束" in n for n in loaded.recovery.notices())

        # Step 3: Dismiss -> cancels inbox, commits recovery_dismissed, clears in-memory recovery immediately.
        dismissed = loaded.dismiss_recovered_inbox(reason="recovery_dismissed")
        assert len(dismissed) == 1
        assert loaded.recovery == Recovery()
        assert loaded.recovery.crashed is False
        assert loaded.recovery.orphans == ()
        assert loaded.recovery.recovered_inbox == ()
        assert loaded.recovery.notices() == []

        # Second dismiss must be a strict idempotent no-op (no redundant WAL lines).
        wal_before_repeat = len(_wal_lines(loaded.path))
        assert loaded.dismiss_recovered_inbox(reason="recovery_dismissed") == []
        assert len(_wal_lines(loaded.path)) == wal_before_repeat
    finally:
        loaded.close()

    # Step 4: Reload again -> recovery stays completely clean (zero crash notices, zero orphans).
    reloaded = Session.load(workdir, sid)
    try:
        assert reloaded.recovery == Recovery()
        assert reloaded.recovery.crashed is False
        assert reloaded.recovery.cut_off is False
        assert reloaded.recovery.orphans == ()
        assert reloaded.recovery.recovered_inbox == ()
        assert reloaded.recovery.notices() == []

        # Dismiss on clean reloaded session is also an idempotent no-op.
        wal_before_clean_dismiss = len(_wal_lines(reloaded.path))
        assert reloaded.dismiss_recovered_inbox() == []
        assert len(_wal_lines(reloaded.path)) == wal_before_clean_dismiss

        # Step 5: Simulate a NEW crash AFTER recovery_dismissed.
        reloaded.append({"role": "user", "content": "second turn that crashes"})
        reloaded._commit({
            "kind": "bg_task_started",
            "proc": "dead-proc-2",
            "task_id": "bg_after_dismiss",
            "task_kind": "bash",
            "name": "cargo build",
        })
    finally:
        reloaded.close()

    # Step 6: Reload after second crash -> new crash and new orphan ARE detected!
    after_second_crash = Session.load(workdir, sid)
    try:
        assert after_second_crash.recovery.crashed is True
        assert after_second_crash.recovery.cut_off is True
        assert [o.id for o in after_second_crash.recovery.orphans] == ["bg_after_dismiss"]
        assert any("上次執行沒有正常結束" in n for n in after_second_crash.recovery.notices())
    finally:
        after_second_crash.close()


def test_dismiss_recovered_inbox_clears_crash_only_session_without_inbox_items(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _home, workdir = _setup_home(tmp_path, monkeypatch)
    sess = Session.create(workdir, persist=True)
    sid = sess.id
    sess.append({"role": "user", "content": "crashed without inbox"})
    sess._commit({
        "kind": "bg_task_started",
        "proc": "dead-proc-solo",
        "task_id": "bg_solo",
        "task_kind": "bash",
        "name": "sleep 60",
    })
    sess.close()

    loaded = Session.load(workdir, sid)
    try:
        assert loaded.recovery.recovered_inbox == ()
        assert loaded.recovery.crashed is True
        assert len(loaded.recovery.orphans) == 1
        assert loaded.recovery.notices()

        # Even with empty _recovered_seqs, dismiss clears crash/orphan recovery persistently.
        assert loaded.dismiss_recovered_inbox(reason="recovery_dismissed") == []
        assert loaded.recovery == Recovery()
        assert loaded.recovery.notices() == []
    finally:
        loaded.close()

    reloaded = Session.load(workdir, sid)
    try:
        assert reloaded.recovery == Recovery()
        assert reloaded.recovery.crashed is False
        assert reloaded.recovery.orphans == ()
        assert reloaded.recovery.notices() == []
    finally:
        reloaded.close()


def test_recovery_dismissed_preserves_repair_and_live_current_process_tasks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _home, workdir = _setup_home(tmp_path, monkeypatch)
    sess = Session.create(workdir, persist=True)
    sid = sess.id
    # Write an unanswered tool call followed by a manual recovery_dismissed record.
    sess.append({
        "role": "assistant",
        "content": "",
        "tool_calls": [
            {"id": "tc_keep_repair", "type": "function", "function": {"name": "Read", "arguments": "{}"}}
        ],
    })
    sess._commit({
        "kind": "bg_task_started",
        "proc": "dead-proc-old",
        "task_id": "bg_old",
        "task_kind": "bash",
        "name": "old",
    })
    sess._commit({"kind": "recovery_dismissed", "proc": "other-proc", "reason": "recovery_dismissed"})
    sess.close()

    loaded = Session.load(workdir, sid)
    try:
        # TLA+ invariant: unanswered tool calls MUST still be repaired even after recovery_dismissed.
        assert unanswered_tool_calls(loaded.messages) == []
        assert [u.tool_call_id for u in loaded.recovery.unfinished] == ["tc_keep_repair"]
        assert loaded.recovery.orphans == ()

        # Live task started by the current process must NOT be cleared when dismissing prior recovery.
        loaded.log("bg_task_started", task_id="bg_current", task_kind="bash", name="live-now")
        loaded.dismiss_recovered_inbox(reason="recovery_dismissed")
        assert (session_mod.PROCESS_ID, "bg_current") in loaded._live
    finally:
        loaded.close()


def test_session_module_cold_import_avoids_asyncio_and_ssl() -> None:
    script = (
        "import sys\n"
        "import penna.context.session\n"
        "forbidden = ('asyncio', 'ssl')\n"
        "loaded = [m for m in forbidden if m in sys.modules]\n"
        "assert not loaded, f'eager heavy imports detected: {loaded}'\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        timeout=30,
    )
    assert proc.returncode == 0, f"stdout={proc.stdout!r} stderr={proc.stderr!r}"
