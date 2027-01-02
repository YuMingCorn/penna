"""Behavioral tests for ADR 0014 Phase 05: Session Controller Lock and Web turn locking."""

from __future__ import annotations

import asyncio
import json
import os
import signal
import subprocess
import sys
import time
from io import StringIO
from pathlib import Path
from types import SimpleNamespace

import pytest
from rich.console import Console
from starlette.testclient import TestClient

from penna.cli.commands.registry import App
from penna.cli.commands.session_cmd import _switch_session, cmd_clear, cmd_takeover
from penna.cli.interactive import run_prompt_turn
from penna.context.session import (
    CONTROLLER_LEASE_FILENAME,
    ControllerLease,
    Session,
    SessionControllerError,
    SessionLayout,
    acquire_controller,
    controller_lease_path,
    delete_session_data,
    inspect_controller,
    is_controller_pid_alive,
    release_controller,
    session_turn_lock,
    sessions_dir,
)
from penna.web.approvals import ApprovalBroker
from penna.web.hub import WsHub
from penna.web.manager import SessionManager
from penna.web.server import create_app


def _setup_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    home = tmp_path / "penna_home"
    workdir = tmp_path / "workspace"
    home.mkdir(parents=True, exist_ok=True)
    workdir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("PENNA_HOME", str(home))
    return home, workdir


def _write_console() -> tuple[Console, StringIO]:
    buf = StringIO()
    return Console(file=buf, force_terminal=False, highlight=False, width=120), buf


def _make_stub_app(console: Console, session: Session, workdir: Path) -> App:
    events_handled: list[object] = []

    class _Renderer:
        def __init__(self) -> None:
            self.spills_dir: Path | None = None

        def handle(self, event: object) -> None:
            events_handled.append(event)

        def reset_cards(self) -> None:
            pass

        def begin_request(self) -> None:
            pass

        def end_stream(self) -> None:
            pass

        def end_request(self) -> None:
            pass

    async def _noop_events(_reason: str, **_kw: object) -> list[object]:
        return []

    class _Extractor:
        def reset(self, _n: int) -> None:
            pass

    class _Usage:
        def reset(self) -> None:
            pass

    class _Registry:
        def clear_failed_system_activities(self) -> None:
            pass

    class _Pool:
        is_configured = True

    class _Scope:
        def __init__(self, sess: Session) -> None:
            self.session = sess
            self.workdir = workdir
            self.injected_memories: set[str] = set()
            self.usage = _Usage()
            self.model = None

    class _Services:
        memory_extractor = _Extractor()
        agent_registry = _Registry()
        model_pool = _Pool()
        sandbox_status = None
        remote = None

    class _Agent:
        def __init__(self, sess: Session) -> None:
            self.scope = _Scope(sess)
            self.services = _Services()
            self.config = SimpleNamespace(mode="default")
            self.lead_model = SimpleNamespace(name="test-model", base_url="")

        async def end_session(self, reason: str, **_kw: object) -> list[object]:
            return await _noop_events(reason)

        async def begin_session(self, reason: str) -> list[object]:
            return await _noop_events(reason)

        def adopt_session(self, new: Session) -> None:
            self.scope.session = new

        def discard_sidecar(self, _reason: str, **_kw: object) -> None:
            return None

        def refresh_system_prompt(self) -> None:
            pass

    agent = _Agent(session)
    cfg = SimpleNamespace(model="test-model", base_url="", restrict_project=False)
    return App(console=console, agent=agent, renderer=_Renderer(), cfg=cfg)  # type: ignore[arg-type]


def test_bundle_and_legacy_controller_paths_and_liveness(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _home, workdir = _setup_home(tmp_path, monkeypatch)
    s = Session.create(workdir)
    s.append({"role": "user", "content": "init"})
    s.flush()
    assert s.layout.bundle_dir is not None
    expected_bundle_path = s.layout.bundle_dir / CONTROLLER_LEASE_FILENAME
    assert controller_lease_path(s.path) == expected_bundle_path
    assert controller_lease_path(s.layout) == expected_bundle_path

    # Legacy flat layout path uses <sid>.controller.json beside the WAL.
    root = sessions_dir(workdir)
    legacy_wal = root / "20260101-000000-abcdef.jsonl"
    legacy_wal.write_text("", encoding="utf-8")
    legacy_layout = SessionLayout.from_wal_path(legacy_wal)
    assert controller_lease_path(legacy_layout) == root / "20260101-000000-abcdef.controller.json"

    # Liveness checks.
    assert is_controller_pid_alive(os.getpid()) is True
    assert is_controller_pid_alive(0) is False
    assert is_controller_pid_alive(-42) is False
    assert is_controller_pid_alive(999_999, hostname="other-remote-host.invalid") is True

    # Legacy acquire + delete protection + cleanup on delete.
    res = acquire_controller(legacy_layout, "cli")
    assert res.acquired is True and res.lease is not None
    assert controller_lease_path(legacy_layout).is_file()
    with pytest.raises(SessionControllerError) as exc_info:
        delete_session_data(root, "20260101-000000-abcdef")
    assert exc_info.value.holder is not None
    assert exc_info.value.holder.lease_id == res.lease.lease_id

    assert release_controller(legacy_layout, res.lease.lease_id) is True
    assert not controller_lease_path(legacy_layout).exists()
    res2 = acquire_controller(legacy_layout, "cli")
    assert res2.acquired is True and res2.lease is not None
    assert release_controller(legacy_layout, "wrong-lease-id") is False
    assert release_controller(legacy_layout, res2.lease.lease_id) is True
    assert delete_session_data(root, "20260101-000000-abcdef") is True
    s.close()


def test_two_handles_cli_and_web_readonly_fallback_and_http_409(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home, workdir = _setup_home(tmp_path, monkeypatch)
    cli_sess = Session.create(workdir)
    cli_sess.append({"role": "user", "content": "from cli"})
    cli_sess.flush()
    acq = cli_sess.acquire_controller("cli")
    assert acq.acquired is True and acq.lease is not None
    sid = cli_sess.id

    # A second CLI Session.load() opens read-only without mutating WAL.
    wal_before = cli_sess.path.read_bytes()
    viewer = Session.load(workdir, sid)
    assert viewer.controller_read_only is True
    assert viewer.persist is False
    assert viewer.controller_holder is not None
    assert viewer.controller_holder.lease_id == acq.lease.lease_id
    assert cli_sess.path.read_bytes() == wal_before

    # Attempting to acquire while live CLI holds it fails cleanly.
    v_acq = viewer.acquire_controller("cli")
    assert v_acq.acquired is False
    assert v_acq.holder is not None
    assert v_acq.holder.lease_id == acq.lease.lease_id

    # CLI run_prompt_turn refuses writing on read-only viewer and prints clear notice.
    console, buf = _write_console()
    app_stub = _make_stub_app(console, viewer, workdir)
    interrupted = asyncio.run(
        run_prompt_turn(
            "should be blocked",
            app=app_stub,
            console=console,
            agent=app_stub.agent,
            renderer=app_stub.renderer,  # type: ignore[arg-type]
            router=SimpleNamespace(),  # type: ignore[arg-type]
            screen=None,
            interrupter=SimpleNamespace(),  # type: ignore[arg-type]
            can_use_tool=None,
        )
    )
    assert interrupted is False
    assert f"[read-only: controlled by {acq.lease.display_label()}]" in buf.getvalue()
    assert "/takeover" in buf.getvalue()

    # Web surface opens the same session in read-only mode and returns 409 on mutating calls.
    web_app = create_app(initial_workdir=workdir, config_dir=home)
    with TestClient(web_app, base_url="http://127.0.0.1:8765") as client:
        projs = client.get("/api/projects").json()["projects"]
        pid = projs[0]["id"]

        detail = client.get(f"/api/projects/{pid}/sessions/{sid}")
        assert detail.status_code == 200
        body = detail.json()
        assert body["readOnly"] is True
        assert body["controller"]["interface"] == "cli"
        assert body["controller"]["pid"] == os.getpid()

        send = client.post(f"/api/projects/{pid}/sessions/{sid}/messages", json={"text": "blocked"})
        assert send.status_code == 409
        assert send.json()["readOnly"] is True
        assert send.json()["controller"]["pid"] == os.getpid()

        patch = client.patch(f"/api/projects/{pid}/sessions/{sid}", json={"mode": "plan"})
        assert patch.status_code == 409
        assert patch.json()["readOnly"] is True

        rewind = client.post(
            f"/api/projects/{pid}/sessions/{sid}/rewind",
            json={"scope": "conversation", "msgIndex": 0},
        )
        assert rewind.status_code == 409
        assert rewind.json()["readOnly"] is True

        # Deleting a session controlled by a live CLI handle returns 409 and preserves the bundle.
        deleted = client.delete(f"/api/projects/{pid}/sessions/{sid}")
        assert deleted.status_code == 409
        assert deleted.json()["readOnly"] is True
        assert cli_sess.path.is_file()

    viewer.close()
    cli_sess.close()
    assert inspect_controller(cli_sess.path) is None


def test_explicit_takeover_web_and_cli_bumps_epoch_reloads_and_displaces_old_holder(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home, workdir = _setup_home(tmp_path, monkeypatch)
    cli_sess = Session.create(workdir)
    cli_sess.append({"role": "user", "content": "turn 1"})
    cli_sess.flush()
    cli_lease = cli_sess.acquire_controller("cli").lease
    assert cli_lease is not None
    sid = cli_sess.id

    web_app = create_app(initial_workdir=workdir, config_dir=home)
    with TestClient(web_app, base_url="http://127.0.0.1:8765") as client:
        pid = client.get("/api/projects").json()["projects"][0]["id"]
        initial = client.get(f"/api/projects/{pid}/sessions/{sid}").json()
        assert initial["readOnly"] is True

        # Write another CLI message before Web takes over so takeover must reload it.
        cli_sess.append({"role": "assistant", "content": "reply 1"})
        cli_sess.flush()

        # Takeover via POST /api/sessions/{session_id}/takeover (no projectId needed).
        res = client.post(f"/api/sessions/{sid}/takeover")
        assert res.status_code == 200
        taken = res.json()
        assert taken["readOnly"] is False
        assert taken["controller"]["interface"] == "web"
        assert taken["controller"]["epoch"] == cli_lease.epoch + 1
        assert taken["controller"]["leaseId"] != cli_lease.lease_id
        contents = [m.get("content") for m in taken["messages"]]
        assert "reply 1" in contents

        # Previous CLI handle detects displacement and flips read-only.
        valid, cur_holder = cli_sess.verify_controller()
        assert valid is False
        assert cur_holder is not None
        assert cur_holder.lease_id == taken["controller"]["leaseId"]
        assert cli_sess.controller_read_only is True

        # /clear is refused while displaced.
        console, buf = _write_console()
        app_stub = _make_stub_app(console, cli_sess, workdir)
        clear_res = asyncio.run(cmd_clear(app_stub, ""))
        assert clear_res is not None and clear_res.error is True
        assert "[read-only: controlled by" in buf.getvalue()

        # CLI /takeover reclaims control and bumps epoch again.
        takeover_res = cmd_takeover(app_stub, "")
        assert takeover_res.error is False
        assert cli_sess.controller_read_only is False
        assert cli_sess.controller_lease is not None
        assert cli_sess.controller_lease.epoch == taken["controller"]["epoch"] + 1
        assert cli_sess.controller_lease.lease_id != taken["controller"]["leaseId"]

        # Web detects displacement on next mutating attempt and returns 409.
        patch = client.patch(f"/api/projects/{pid}/sessions/{sid}", json={"mode": "plan"})
        assert patch.status_code == 409
        assert patch.json()["readOnly"] is True
        assert patch.json()["controller"]["leaseId"] == cli_sess.controller_lease.lease_id

        # Project-scoped takeover endpoint also works.
        res2 = client.post(f"/api/projects/{pid}/sessions/{sid}/takeover")
        assert res2.status_code == 200
        assert res2.json()["readOnly"] is False
        assert res2.json()["controller"]["epoch"] == cli_sess.controller_lease.epoch + 1

    # Server shutdown released the Web controller lease cleanly.
    assert inspect_controller(cli_sess.path) is None
    cli_sess.close()


def test_killed_subprocess_leaves_stale_lease_reclaimed_automatically(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home, workdir = _setup_home(tmp_path, monkeypatch)
    s = Session.create(workdir)
    s.append({"role": "user", "content": "alive"})
    s.flush()
    sid = s.id
    s.close()

    ready_file = tmp_path / "holder_ready.json"
    env = dict(os.environ, PENNA_HOME=str(home), PYTHONUTF8="1", PYTHONIOENCODING="utf-8")
    child_code = (
        "import json, sys, time; "
        "from pathlib import Path; "
        "from penna.context.session import acquire_controller; "
        "res = acquire_controller(Path(sys.argv[1]), 'cli'); "
        "assert res.acquired and res.lease is not None; "
        "dst = Path(sys.argv[2]); "
        "tmp = dst.with_suffix('.tmp'); "
        "tmp.write_text(json.dumps(res.lease.to_dict()), encoding='utf-8'); "
        "tmp.replace(dst); "
        "time.sleep(60)"
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", child_code, str(s.path), str(ready_file)],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    stale_lease: ControllerLease | None = None
    try:
        deadline = time.monotonic() + 15.0
        while not ready_file.is_file() and time.monotonic() < deadline:
            assert proc.poll() is None, f"child exited early: {proc.stderr.read() if proc.stderr else ''}"
            time.sleep(0.05)
        assert ready_file.is_file(), "child never wrote ready marker"
        stale_meta = json.loads(ready_file.read_text(encoding="utf-8"))
        stale_lease = ControllerLease.from_dict(stale_meta)
        assert stale_lease is not None

        # While alive, acquisition fails cleanly naming the child holder PID.
        blocked = acquire_controller(s.path, "web")
        assert blocked.acquired is False
        assert blocked.holder is not None
        assert blocked.holder.pid == stale_lease.pid
    finally:
        if sys.platform == "win32":
            subprocess.run(
                ["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                capture_output=True,
                check=False,
            )
            if stale_lease is not None and stale_lease.pid != proc.pid:
                subprocess.run(
                    ["taskkill", "/F", "/PID", str(stale_lease.pid)],
                    capture_output=True,
                    check=False,
                )
        else:
            proc.kill()
            if stale_lease is not None and stale_lease.pid != proc.pid:
                try:
                    os.kill(stale_lease.pid, signal.SIGKILL)
                except OSError:
                    pass
        proc.wait(timeout=10)

    # Wait briefly for OS process table to mark the killed holder PID dead.
    assert stale_lease is not None
    dead_deadline = time.monotonic() + 5.0
    while is_controller_pid_alive(stale_lease.pid) and time.monotonic() < dead_deadline:
        time.sleep(0.05)

    # After abrupt kill, controller.json still exists on disk with the dead PID.
    lease_file = controller_lease_path(s.path)
    assert lease_file.is_file()
    assert inspect_controller(s.path) is None

    # Next opener automatically reclaims the stale lease and bumps epoch.
    reclaimed = acquire_controller(s.path, "web")
    assert reclaimed.acquired is True
    assert reclaimed.reclaimed_stale is True
    assert reclaimed.lease is not None
    assert reclaimed.lease.pid == os.getpid()
    assert reclaimed.lease.epoch == 2
    assert release_controller(s.path, reclaimed.lease.lease_id) is True

    # delete_session_data succeeds once released.
    assert delete_session_data(sessions_dir(workdir), sid) is True


def test_web_teardown_and_aclose_release_controller_lease(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home, workdir = _setup_home(tmp_path, monkeypatch)
    hub = WsHub()
    broker = ApprovalBroker(hub)
    mgr = SessionManager(workdir, config_dir=home, hub=hub, approvals=broker)
    pid = mgr.registry.list_projects()[0].id

    created = mgr.create_session(pid)
    sid = created.session_id
    managed = mgr.get_or_load_session(pid, sid)
    managed.agent.scope.session.append({"role": "user", "content": "persist me"})
    managed.agent.scope.session.flush()
    assert managed.read_only is False
    assert managed.controller_lease is not None
    sess_path = managed.agent.scope.session.path
    assert inspect_controller(sess_path) is not None

    # Idle eviction / explicit teardown releases lease cleanly.
    asyncio.run(mgr._teardown_session((pid, sid), managed))
    assert managed.controller_lease is None
    assert inspect_controller(sess_path) is None

    # Re-opening re-acquires; aclose() releases lease cleanly.
    managed2 = mgr.get_or_load_session(pid, sid)
    assert managed2.read_only is False
    assert managed2.controller_lease is not None
    assert inspect_controller(sess_path) is not None
    asyncio.run(mgr.aclose())
    assert inspect_controller(sess_path) is None

    # Web delete_session on a session it owns releases lease before deleting.
    mgr2 = SessionManager(workdir, config_dir=home, hub=hub, approvals=broker)
    pid2 = mgr2.registry.list_projects()[0].id
    created2 = mgr2.create_session(pid2)
    sid2 = created2.session_id
    m_del = mgr2.get_or_load_session(pid2, sid2)
    del_path = m_del.agent.scope.session.path
    assert inspect_controller(del_path) is not None
    assert asyncio.run(mgr2.delete_session(pid2, sid2)) is True
    assert not del_path.exists()
    asyncio.run(mgr2.aclose())


def test_cli_switch_session_releases_old_lease(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _home, workdir = _setup_home(tmp_path, monkeypatch)
    s1 = Session.create(workdir)
    s1.append({"role": "user", "content": "one"})
    s1.flush()
    assert s1.acquire_controller("cli").acquired is True

    s2 = Session.create(workdir)
    s2.append({"role": "user", "content": "two"})
    s2.flush()

    console, _buf = _write_console()
    app = _make_stub_app(console, s1, workdir)
    asyncio.run(_switch_session(app, s2))

    assert inspect_controller(s1.path) is None
    assert s1.controller_lease is None
    assert s2.controller_lease is not None
    assert s2.controller_read_only is False
    s2.close()
    assert inspect_controller(s2.path) is None


def test_concurrent_turn_writes_across_two_processes_are_serialized(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home, workdir = _setup_home(tmp_path, monkeypatch)
    s = Session.create(workdir)
    s.append({"role": "user", "content": "seed"})
    s.close()

    barrier_dir = tmp_path / "barrier"
    barrier_dir.mkdir()
    env = dict(os.environ, PENNA_HOME=str(home), PYTHONUTF8="1", PYTHONIOENCODING="utf-8")
    turns_per_proc = 20

    worker_code = (
        "import sys, time; "
        "from pathlib import Path; "
        "from penna.context.session import Session, session_turn_lock; "
        "label, workdir, sid, n_turns, bdir = sys.argv[1], Path(sys.argv[2]), sys.argv[3], int(sys.argv[4]), Path(sys.argv[5]); "
        "sess = Session.load(workdir, sid); "
        "(bdir / label).write_text('ready', encoding='utf-8'); "
        "other = 'web' if label == 'cli' else 'cli'; "
        "deadline = time.monotonic() + 15.0; "
        "\n"
        "while not (bdir / other).is_file() and time.monotonic() < deadline:\n"
        "    time.sleep(0.02)\n"
        "for i in range(n_turns):\n"
        "    with session_turn_lock(sess.path, timeout_s=30.0):\n"
        "        sess.reload_from_disk()\n"
        "        sess.append({'role': 'user', 'content': f'{label}:{i}:' + ('x' * 512)})\n"
        "        sess.flush()\n"
        "sess.close()\n"
    )
    p_cli = subprocess.Popen(
        [sys.executable, "-c", worker_code, "cli", str(workdir), s.id, str(turns_per_proc), str(barrier_dir)],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    p_web = subprocess.Popen(
        [sys.executable, "-c", worker_code, "web", str(workdir), s.id, str(turns_per_proc), str(barrier_dir)],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    out_cli, err_cli = p_cli.communicate(timeout=45)
    out_web, err_web = p_web.communicate(timeout=45)
    assert p_cli.returncode == 0, f"cli failed: {out_cli}\n{err_cli}"
    assert p_web.returncode == 0, f"web failed: {out_web}\n{err_web}"

    raw_lines = s.path.read_text(encoding="utf-8").splitlines()
    assert raw_lines
    seen_contents: set[str] = set()
    for idx, line in enumerate(raw_lines, 1):
        rec = json.loads(line)
        assert isinstance(rec, dict), f"line {idx} is not a dict"
        if rec.get("kind") == "message":
            msg = rec.get("message")
            assert isinstance(msg, dict)
            seen_contents.add(str(msg.get("content", "")))

    assert "seed" in seen_contents
    for label in ("cli", "web"):
        for i in range(turns_per_proc):
            expected = f"{label}:{i}:" + ("x" * 512)
            assert expected in seen_contents, f"missing turn {label}:{i}"
