"""Behavioral tests for ADR 0014 Phase 06: log rotation, stale temp sweep, /sessions delete, and penna gc."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from io import StringIO
from pathlib import Path
from types import SimpleNamespace

import pytest
from rich.console import Console
from starlette.testclient import TestClient

from penna.cli.commands.session_cmd import cmd_sessions
from penna.cli.gc_cli import run_gc_cli
from penna.context.session import (
    Session,
    SessionLayout,
    acquire_controller,
    sessions_dir,
)
from penna.context.session_gc import (
    run_gc,
    sweep_stale_temp_artifacts,
)
from penna.trace.observability import (
    DEFAULT_OBS_MAX_BYTES,
    DEFAULT_OBS_MAX_FILES,
    ObservabilityLog,
)
from penna.utils.project_paths import sanitize_path_key
from penna.web.server import create_app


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


def _make_bundle_session(
    proj_dir: Path,
    sid: str,
    *,
    payload: str = "hello",
    mtime_days: float = 0.0,
    now: float | None = None,
    with_trace: bool = False,
) -> tuple[SessionLayout, Path | None]:
    ref_now = time.time() if now is None else now
    layout = SessionLayout.for_new_bundle(proj_dir, sid)
    layout.bundle_dir.mkdir(parents=True, exist_ok=True)
    rec = json.dumps({"kind": "message", "message": {"role": "user", "content": payload}}) + "\n"
    layout.wal_path.write_text(rec, encoding="utf-8")
    _set_age_days(layout.wal_path, mtime_days, ref_now)
    trace_dir: Path | None = None
    if with_trace:
        trace_dir = proj_dir / "traces" / sid
        trace_dir.mkdir(parents=True, exist_ok=True)
        ev_file = trace_dir / "events.jsonl"
        ev_file.write_text('{"seq": 1, "type": "obs"}\n', encoding="utf-8")
        _set_age_days(ev_file, mtime_days, ref_now)
        _set_age_days(trace_dir, mtime_days, ref_now)
    return layout, trace_dir


def _make_legacy_session(
    proj_dir: Path,
    sid: str,
    *,
    payload: str = "legacy",
    mtime_days: float = 0.0,
    now: float | None = None,
) -> SessionLayout:
    ref_now = time.time() if now is None else now
    proj_dir.mkdir(parents=True, exist_ok=True)
    wal = proj_dir / f"{sid}.jsonl"
    rec = json.dumps({"kind": "message", "message": {"role": "user", "content": payload}}) + "\n"
    wal.write_text(rec, encoding="utf-8")
    sub = proj_dir / f"{sid}.worker.jsonl"
    sub.write_text(rec, encoding="utf-8")
    _set_age_days(wal, mtime_days, ref_now)
    _set_age_days(sub, mtime_days, ref_now)
    return SessionLayout.from_wal_path(wal)


def _make_stub_app(console: Console, session: Session, workdir: Path) -> SimpleNamespace:
    scope = SimpleNamespace(session=session, workdir=workdir)
    agent = SimpleNamespace(scope=scope)
    return SimpleNamespace(
        console=console,
        agent=agent,
        cfg=SimpleNamespace(),
        renderer=SimpleNamespace(),
    )


def _write_console() -> tuple[Console, StringIO]:
    buf = StringIO()
    return Console(file=buf, force_terminal=False, highlight=False, width=120), buf


def test_observability_log_rotation_defaults_and_cap(tmp_path: Path) -> None:
    log_path = tmp_path / "obs.jsonl"
    default_obs = ObservabilityLog(path=log_path)
    assert DEFAULT_OBS_MAX_BYTES == 10 * 1024 * 1024
    assert DEFAULT_OBS_MAX_FILES == 5
    assert default_obs.max_bytes == DEFAULT_OBS_MAX_BYTES
    assert default_obs.max_files == DEFAULT_OBS_MAX_FILES

    with pytest.raises(ValueError, match="max_bytes"):
        ObservabilityLog(path=log_path, max_bytes=0)
    with pytest.raises(ValueError, match="max_files"):
        ObservabilityLog(path=log_path, max_files=0)

    obs = ObservabilityLog(path=log_path, max_bytes=256, max_files=5)
    for idx in range(35):
        obs.lifecycle(f"stage-{idx:02d}", detail="x" * 60)
    obs.close()

    files = sorted(p.name for p in tmp_path.iterdir() if p.name.startswith("obs.jsonl"))
    assert len(files) == 5
    assert files == ["obs.jsonl", "obs.jsonl.1", "obs.jsonl.2", "obs.jsonl.3", "obs.jsonl.4"]
    assert not (tmp_path / "obs.jsonl.5").exists()

    active_records = [json.loads(ln) for ln in log_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert active_records[-1]["stage"] == "stage-34"
    assert obs.write_errors == []


def test_observability_log_single_file_and_sink_unchanged(tmp_path: Path) -> None:
    single_path = tmp_path / "single.jsonl"
    single = ObservabilityLog(path=single_path, max_bytes=200, max_files=1)
    for idx in range(10):
        single.lifecycle(f"s-{idx}", detail="y" * 80)
    single_files = sorted(p.name for p in tmp_path.iterdir() if p.name.startswith("single.jsonl"))
    assert single_files == ["single.jsonl"]
    recs = [json.loads(ln) for ln in single_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert recs[-1]["stage"] == "s-9"

    received: list[dict[str, object]] = []
    sink_path = tmp_path / "never_created.jsonl"
    sink_obs = ObservabilityLog(sink=received.append, path=sink_path, max_bytes=100, max_files=2)
    sink_obs.lifecycle("via-sink", detail="z" * 120)
    sink_obs.close()
    assert len(received) == 1
    assert received[0]["stage"] == "via-sink"
    assert not sink_path.exists()


def test_observability_log_rotation_contention_preserves_write(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    log_path = tmp_path / "contended.jsonl"
    obs = ObservabilityLog(path=log_path, max_bytes=120, max_files=3)
    obs.lifecycle("first", detail="a" * 80)

    def _fail_replace(_src: object, _dst: object) -> None:
        raise PermissionError("simulated file lock contention")

    monkeypatch.setattr("penna.trace.observability.os.replace", _fail_replace)
    obs.lifecycle("second", detail="b" * 80)

    lines = [json.loads(ln) for ln in log_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    stages = [r["stage"] for r in lines]
    assert "second" in stages
    assert any("PermissionError" in err for err in obs.write_errors)


def test_observability_log_rotation_thread_safe(tmp_path: Path) -> None:
    log_path = tmp_path / "threaded.jsonl"
    obs = ObservabilityLog(path=log_path, max_bytes=512, max_files=4)

    def _worker(tid: int) -> None:
        for idx in range(12):
            obs.lifecycle(f"t{tid}-{idx}", detail="w" * 40)

    threads = [threading.Thread(target=_worker, args=(i,)) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10.0)

    files = sorted(p for p in tmp_path.iterdir() if p.name.startswith("threaded.jsonl"))
    assert 1 <= len(files) <= 4
    for f in files:
        for line in f.read_text(encoding="utf-8").splitlines():
            if line.strip():
                parsed = json.loads(line)
                assert parsed["type"] == "obs"


def test_sweep_stale_temp_artifacts_preserves_fresh_and_user_data(tmp_path: Path) -> None:
    now = 1_750_000_000.0
    temp_dir = tmp_path / "temp"
    projects_root = tmp_path / "projects"
    attachments_root = tmp_path / "attachments"
    temp_dir.mkdir()
    projects_root.mkdir()
    attachments_root.mkdir()

    # Legacy %TEMP%/penna-artifacts/*
    artifacts = temp_dir / "penna-artifacts"
    old_art_dir = artifacts / "old-run"
    old_art_dir.mkdir(parents=True)
    old_art_file = old_art_dir / "spill.txt"
    old_art_file.write_text("old artifact", encoding="utf-8")
    _set_age_days(old_art_file, 10, now)
    _set_age_days(old_art_dir, 10, now)

    fresh_art_dir = artifacts / "fresh-run"
    fresh_art_dir.mkdir(parents=True)
    fresh_art_file = fresh_art_dir / "spill.txt"
    fresh_art_file.write_text("fresh artifact", encoding="utf-8")
    _set_age_days(fresh_art_file, 2, now)
    _set_age_days(fresh_art_dir, 2, now)

    # Legacy %TEMP%/penna-out-*.txt
    old_out = temp_dir / "penna-out-old.txt"
    old_out.write_text("old output", encoding="utf-8")
    _set_age_days(old_out, 8, now)
    fresh_out = temp_dir / "penna-out-fresh.txt"
    fresh_out.write_text("fresh output", encoding="utf-8")
    _set_age_days(fresh_out, 1, now)

    # Abandoned .deleting-* tombstones under projects_root, project dir, traces dir, and attachments_root
    proj_dir = projects_root / "demo-proj"
    proj_dir.mkdir()
    top_tomb = projects_root / ".deleting-top-old"
    top_tomb.mkdir()
    (top_tomb / "x.txt").write_text("tomb", encoding="utf-8")
    _set_age_days(top_tomb, 9, now)

    old_tomb = proj_dir / ".deleting-sess-old"
    old_tomb.mkdir()
    (old_tomb / "session.jsonl").write_text("old tomb", encoding="utf-8")
    _set_age_days(old_tomb, 9, now)

    fresh_tomb = proj_dir / ".deleting-sess-fresh"
    fresh_tomb.mkdir()
    (fresh_tomb / "session.jsonl").write_text("fresh tomb", encoding="utf-8")
    _set_age_days(fresh_tomb, 1, now)

    trace_tomb = proj_dir / "traces" / ".deleting-trace-old"
    trace_tomb.mkdir(parents=True)
    (trace_tomb / "events.jsonl").write_text("trace tomb", encoding="utf-8")
    _set_age_days(trace_tomb, 12, now)

    old_att_tomb = attachments_root / ".deleting-att-old"
    old_att_tomb.mkdir()
    (old_att_tomb / "blob.bin").write_bytes(b"12345")
    _set_age_days(old_att_tomb, 10, now)

    fresh_att_tomb = attachments_root / ".deleting-att-fresh"
    fresh_att_tomb.mkdir()
    (fresh_att_tomb / "blob.bin").write_bytes(b"67890")
    _set_age_days(fresh_att_tomb, 3, now)

    # Real old user session bundle, legacy WAL, and live trace dir must NEVER be touched
    old_bundle, old_trace = _make_bundle_session(proj_dir, "keep-bundle", mtime_days=30, now=now, with_trace=True)
    old_legacy = _make_legacy_session(proj_dir, "keep-legacy", mtime_days=30, now=now)

    report = sweep_stale_temp_artifacts(
        max_age_days=7.0,
        temp_dir=temp_dir,
        projects_root=projects_root,
        attachments_root=attachments_root,
        now=now,
    )

    assert report.errors == ()
    assert report.reclaimed_bytes > 0
    assert not old_art_dir.exists()
    assert not old_out.exists()
    assert not top_tomb.exists()
    assert not old_tomb.exists()
    assert not trace_tomb.exists()
    assert not old_att_tomb.exists()

    assert fresh_art_dir.exists()
    assert fresh_out.exists()
    assert fresh_tomb.exists()
    assert fresh_att_tomb.exists()
    assert old_bundle.wal_path.is_file()
    assert old_legacy.wal_path.is_file()
    assert old_trace is not None and old_trace.is_dir()


def test_plan_and_run_gc_filtering_active_skip_traces_and_all_projects(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home, workdir = _setup_home(tmp_path, monkeypatch)
    other_workdir = tmp_path / "other_workspace"
    other_workdir.mkdir()
    now = time.time()

    proj_dir = sessions_dir(workdir)
    other_dir = sessions_dir(other_workdir)

    exp_bundle, exp_trace = _make_bundle_session(
        proj_dir,
        "expired-bundle",
        payload="x" * 200,
        mtime_days=40,
        now=now,
        with_trace=True,
    )
    exp_legacy = _make_legacy_session(proj_dir, "expired-legacy", payload="y" * 100, mtime_days=40, now=now)
    fresh_bundle, _ = _make_bundle_session(proj_dir, "fresh-bundle", mtime_days=2, now=now)
    active_bundle, _ = _make_bundle_session(proj_dir, "active-bundle", mtime_days=45, now=now)
    acquire_controller(active_bundle, "cli")

    other_exp, other_trace = _make_bundle_session(
        other_dir,
        "other-expired",
        payload="z" * 150,
        mtime_days=40,
        now=now,
        with_trace=True,
    )
    assert home.is_dir()

    # 1. Dry run makes zero FS changes
    dry = run_gc(workdir=workdir, older_than_days=30, include_traces=False, dry_run=True, now=now)
    assert dry.dry_run is True
    assert {c.session_id for c in dry.candidates} == {"expired-bundle", "expired-legacy"}
    assert dry.skipped_active == ("active-bundle",)
    assert dry.deleted_paths == ()
    assert exp_bundle.wal_path.is_file()
    assert exp_legacy.wal_path.is_file()

    # 2. Live GC without traces deletes only expired unlocked sessions
    res = run_gc(workdir=workdir, older_than_days=30, include_traces=False, dry_run=False, now=now)
    assert res.errors == ()
    assert res.reclaimed_bytes > 0
    assert not exp_bundle.bundle_dir.exists()
    assert not exp_legacy.wal_path.exists()
    assert fresh_bundle.wal_path.is_file()
    assert active_bundle.wal_path.is_file()
    assert "active-bundle" in res.skipped_active
    assert exp_trace is not None and exp_trace.is_dir()
    assert other_exp.wal_path.is_file()

    # 3. All projects + --traces deletes other project session and its trace dir
    other_key = sanitize_path_key(str(other_workdir.resolve()))
    all_res = run_gc(older_than_days=30, include_traces=True, all_projects=True, dry_run=False, now=now)
    assert all_res.errors == ()
    assert not other_exp.bundle_dir.exists()
    assert other_trace is not None and not other_trace.exists()
    assert any(other_key in str(p) for p in all_res.deleted_paths)
    assert fresh_bundle.wal_path.is_file()
    assert active_bundle.wal_path.is_file()


def test_gc_cli_dry_run_non_interactive_refusal_and_yes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _home, workdir = _setup_home(tmp_path, monkeypatch)
    proj_dir = sessions_dir(workdir)
    now = time.time()
    exp_bundle, exp_trace = _make_bundle_session(
        proj_dir,
        "cli-old",
        payload="cli-data" * 20,
        mtime_days=45,
        now=now,
        with_trace=True,
    )
    active_bundle, _ = _make_bundle_session(proj_dir, "cli-active", mtime_days=45, now=now)
    acquire_controller(active_bundle, "cli")

    # Invalid negative --older-than
    out, err = StringIO(), StringIO()
    assert run_gc_cli(["--older-than", "-5", "--workdir", str(workdir)], stream=out, err_stream=err) == 2

    # Dry run prints candidate count and bytes without mutating disk
    out, err = StringIO(), StringIO()
    rc = run_gc_cli(
        ["--dry-run", "--older-than", "30", "--workdir", str(workdir)],
        stream=out,
        err_stream=err,
    )
    assert rc == 0
    assert "1 candidate(s)" in out.getvalue()
    assert "cli-old" in out.getvalue()
    assert "cli-active" in out.getvalue()
    assert exp_bundle.wal_path.is_file()

    # Non-interactive delete without --yes refuses cleanly
    class _NonTtyStdin:
        def isatty(self) -> bool:
            return False

    monkeypatch.setattr(sys, "stdin", _NonTtyStdin())
    out, err = StringIO(), StringIO()
    rc = run_gc_cli(["--older-than", "30", "--workdir", str(workdir)], stream=out, err_stream=err)
    assert rc == 2
    assert "--yes" in err.getvalue()
    assert exp_bundle.wal_path.is_file()

    # Delete with --yes --traces deletes expired bundle and its trace while skipping active
    out, err = StringIO(), StringIO()
    rc = run_gc_cli(
        ["--older-than", "30", "--traces", "--yes", "--workdir", str(workdir)],
        stream=out,
        err_stream=err,
    )
    assert rc == 0
    assert not exp_bundle.bundle_dir.exists()
    assert exp_trace is not None and not exp_trace.exists()
    assert active_bundle.wal_path.is_file()


def test_slash_sessions_delete_guards_and_traces(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _home, workdir = _setup_home(tmp_path, monkeypatch)
    proj_dir = sessions_dir(workdir)
    current = Session.create(workdir)
    current.append({"role": "user", "content": "current"})
    current.close()

    keep_trace_layout, keep_trace_dir = _make_bundle_session(proj_dir, "sess-keep-trace", with_trace=True)
    drop_trace_layout, drop_trace_dir = _make_bundle_session(proj_dir, "sess-drop-trace", with_trace=True)
    locked_layout, _ = _make_bundle_session(proj_dir, "sess-locked")
    acquire_controller(locked_layout, "web")

    console, buf = _write_console()
    app = _make_stub_app(console, current, workdir)

    # Reject current active session
    res_self = cmd_sessions(app, f"delete {current.id}")
    assert res_self is not None and res_self.error is True
    assert current.path.is_file()

    # Reject live controller-locked session
    res_locked = cmd_sessions(app, "delete sess-locked")
    assert res_locked is not None and res_locked.error is True
    assert locked_layout.wal_path.is_file()
    assert "web" in buf.getvalue()

    # Delete without --with-traces preserves trace dir
    res_ok = cmd_sessions(app, "delete sess-keep-trace")
    assert res_ok is not None and res_ok.error is False
    assert not keep_trace_layout.bundle_dir.exists()
    assert keep_trace_dir is not None and keep_trace_dir.is_dir()

    # Delete with --with-traces removes trace dir too
    res_wt = cmd_sessions(app, "delete sess-drop-trace --with-traces")
    assert res_wt is not None and res_wt.error is False
    assert not drop_trace_layout.bundle_dir.exists()
    assert drop_trace_dir is not None and not drop_trace_dir.exists()


def test_web_delete_session_with_traces_and_controller_conflict(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home, repo = _setup_home(tmp_path, monkeypatch)
    proj_dir = sessions_dir(repo)
    app = create_app(initial_workdir=repo, config_dir=home)

    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        pid = client.get("/api/projects").json()["projects"][0]["id"]

        keep_layout, keep_trace = _make_bundle_session(proj_dir, "web-del-keep", with_trace=True)
        resp_keep = client.delete(f"/api/projects/{pid}/sessions/web-del-keep")
        assert resp_keep.status_code == 200
        assert resp_keep.json()["withTraces"] is False
        assert not keep_layout.bundle_dir.exists()
        assert keep_trace is not None and keep_trace.is_dir()

        drop_layout, drop_trace = _make_bundle_session(proj_dir, "web-del-drop", with_trace=True)
        resp_drop = client.delete(f"/api/projects/{pid}/sessions/web-del-drop?with_traces=true")
        assert resp_drop.status_code == 200
        assert resp_drop.json()["withTraces"] is True
        assert not drop_layout.bundle_dir.exists()
        assert drop_trace is not None and not drop_trace.exists()

        locked_layout, _ = _make_bundle_session(proj_dir, "web-del-locked")
        acquire_controller(locked_layout, "cli")
        resp_locked = client.delete(f"/api/projects/{pid}/sessions/web-del-locked")
        assert resp_locked.status_code == 409
        assert resp_locked.json()["readOnly"] is True
        assert locked_layout.wal_path.is_file()


def test_gc_help_cold_start_stays_lazy() -> None:
    script = (
        "import sys\n"
        "from penna.cli import main\n"
        "try:\n"
        "    main(['gc', '--help'])\n"
        "except SystemExit as exc:\n"
        "    assert exc.code == 0, exc.code\n"
        "else:\n"
        "    raise AssertionError('expected SystemExit(0)')\n"
        "forbidden = ('penna.cli.gc_cli', 'penna.context.session_gc', 'penna.runtime', 'penna.model', 'httpx', 'rich')\n"
        "loaded = [m for m in sys.modules if any(m == f or m.startswith(f + '.') for f in forbidden)]\n"
        "assert not loaded, f'eager imports detected: {loaded}'\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env={**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"},
        check=False,
        timeout=30,
    )
    assert proc.returncode == 0, f"stdout={proc.stdout!r} stderr={proc.stderr!r}"
    assert "penna gc" in proc.stdout
