"""Tests for cross-surface WAL permission_mode replay and Workspace Trust downgrade notices."""

from __future__ import annotations

import asyncio
import json
from io import StringIO
from pathlib import Path

import pytest
from rich.console import Console
from starlette.testclient import TestClient

from penna.cli.commands.registry import App, restore_session_permission_mode, set_mode
from penna.cli.render import Renderer
from penna.context.config import Config
from penna.context.session import Session
from penna.context.session_mode import (
    compute_trust_downgrade,
    replayed_permission_mode,
    resolve_replayed_permission_mode,
)
from penna.context.settings import RiskItem, load_settings
from penna.model.pool import ModelPool
from penna.runtime.agent.agent import Agent, RunConfig, RuntimeServices
from penna.utils import events as ev
from penna.web.approvals import ApprovalBroker
from penna.web.hub import WsHub
from penna.web.manager import SessionManager
from penna.web.server import create_app


def _write_project_settings(workdir: Path, payload: dict[str, object]) -> Path:
    cfg_dir = workdir / ".penna"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    path = cfg_dir / "settings.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _make_cli_app(
    workdir: Path,
    session: Session,
    *,
    restricted: bool = False,
    mode: str = "default",
) -> tuple[App, StringIO]:
    buf = StringIO()
    console = Console(file=buf, force_terminal=False, no_color=True, highlight=False)
    agent = Agent.create(
        workdir,
        None,
        session,
        config=RunConfig(mode=mode),
        services=RuntimeServices.minimal(workdir),
    )
    cfg = Config(
        base_url="http://127.0.0.1:18090/v1",
        api_key="local",
        model="m1",
        temperature=0.0,
        mode=mode,
        workdir=workdir,
        context_tokens=32_768,
        max_turns=5,
        max_concurrent_model_calls=None,
        restrict_project=restricted,
    )
    app = App(console=console, agent=agent, renderer=Renderer(console, workdir=workdir), cfg=cfg)
    return app, buf


def test_replayed_permission_mode_handles_missing_corrupt_and_latest_event(tmp_path: Path) -> None:
    assert replayed_permission_mode(None) is None
    missing = tmp_path / "missing.jsonl"
    assert replayed_permission_mode(missing) is None

    wal = tmp_path / "session.jsonl"
    lines = [
        "{not valid json",
        json.dumps({"kind": "event", "event": {"type": "setting_changed", "scope": "user", "key": "permission_mode", "new": "auto"}}),
        json.dumps({"kind": "event", "event": {"type": "setting_changed", "scope": "session", "key": "language", "new": "en"}}),
        json.dumps({"kind": "event", "event": {"type": "setting_changed", "scope": "session", "key": "permission_mode", "new": "acceptEdits"}}),
        json.dumps({"kind": "event", "event": {"type": "setting_changed", "scope": "session", "key": "permission_mode", "new": "invalid_mode"}}),
        json.dumps({"kind": "event", "event": {"type": "setting_changed", "scope": "session", "key": "permission_mode", "new": "bypass"}}),
    ]
    wal.write_text("\n".join(lines) + "\n", encoding="utf-8")
    assert replayed_permission_mode(wal) == "bypassPermissions"


def test_resolve_replayed_permission_mode_clamping_and_override() -> None:
    assert resolve_replayed_permission_mode("default", replayed_mode="acceptEdits", restricted=False) == ("acceptEdits", None)
    assert resolve_replayed_permission_mode("default", replayed_mode="auto", restricted=False) == ("auto", None)

    # Untrusted workspaces clamp unprompted modes to default while preserving read-only plan.
    assert resolve_replayed_permission_mode("default", replayed_mode="acceptEdits", restricted=True) == ("default", "acceptEdits")
    assert resolve_replayed_permission_mode("default", replayed_mode="auto", restricted=True) == ("default", "auto")
    assert resolve_replayed_permission_mode("default", replayed_mode="bypassPermissions", restricted=True) == ("default", "bypassPermissions")
    assert resolve_replayed_permission_mode("default", replayed_mode="plan", restricted=True) == ("plan", None)
    assert resolve_replayed_permission_mode("default", replayed_mode="dontAsk", restricted=True) == ("dontAsk", None)

    # Explicit CLI --mode always wins on startup over WAL replay.
    assert resolve_replayed_permission_mode("acceptEdits", replayed_mode="plan", restricted=False, explicit_override=True) == ("acceptEdits", None)
    assert resolve_replayed_permission_mode("plan", replayed_mode="auto", restricted=True, explicit_override=True) == ("plan", None)


def test_compute_trust_downgrade_matrix(tmp_path: Path) -> None:
    workdir = tmp_path / "proj"
    home = tmp_path / "home"
    home.mkdir()
    _write_project_settings(
        workdir,
        {
            "permissions": {
                "allow": ["Read(src/**)", "Bash(pytest *)"],
                "defaultMode": "acceptEdits",
            }
        },
    )

    restricted_settings = load_settings(workdir, home=home, restrict_project=True)
    info = restricted_settings.trust_downgrade(restricted=True)
    assert info.downgraded is True
    assert info.stripped_project_rules == 2
    assert info.clamped_default_mode == "acceptEdits"
    assert info.clamped_session_mode is None
    assert "permissions.allow" in info.reason
    assert "acceptEdits" in info.reason
    assert "/trust" in info.tui_notice()
    payload = info.to_payload()
    assert payload["downgraded"] is True
    assert payload["strippedProjectRules"] == 2
    assert payload["clampedDefaultMode"] == "acceptEdits"

    # Trusted workspace never reports downgrade even with identical skipped list input.
    trusted_info = compute_trust_downgrade(restricted_settings.skipped, restricted=False, clamped_session_mode="auto")
    assert trusted_info.downgraded is False
    assert trusted_info.tui_notice() == ""

    # Untrusted workspace without allow rules or unprompted defaultMode (e.g. only hooks) does not fire downgrade.
    hook_only = (RiskItem("hook", "preToolUse: echo hi", str(workdir / ".penna" / "settings.json")),)
    no_downgrade = compute_trust_downgrade(hook_only, restricted=True)
    assert no_downgrade.downgraded is False

    # Replayed session mode clamp alone triggers downgrade notice.
    session_clamp = compute_trust_downgrade((), restricted=True, clamped_session_mode="auto")
    assert session_clamp.downgraded is True
    assert session_clamp.clamped_session_mode == "auto"
    assert "auto" in session_clamp.reason


def test_tui_set_mode_persists_and_resume_replays_and_clamps(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    penna_home = tmp_path / "penna_home"
    penna_home.mkdir()
    monkeypatch.setenv("PENNA_HOME", str(penna_home))
    workdir = tmp_path / "repo"
    workdir.mkdir()

    session = Session.create(workdir)
    app, _ = _make_cli_app(workdir, session, restricted=False, mode="default")

    set_mode(app, "acceptEdits", "/mode")
    session.flush()
    assert replayed_permission_mode(session.path) == "acceptEdits"

    # Settings.resolve_startup_mode honors explicit CLI --mode over WAL replay.
    loaded_settings = load_settings(workdir, home=penna_home, restrict_project=False)
    assert loaded_settings.resolve_startup_mode(
        "plan",
        session.path,
        restricted=False,
        replay=True,
        explicit_override=True,
    ) == ("plan", None)
    assert loaded_settings.resolve_startup_mode(
        "default",
        session.path,
        restricted=False,
        replay=True,
        explicit_override=False,
    ) == ("acceptEdits", None)

    # Trusted resume restores acceptEdits.
    reloaded = Session.load(workdir, session.id)
    app_trusted, _ = _make_cli_app(workdir, reloaded, restricted=False, mode="default")
    clamped = restore_session_permission_mode(app_trusted, reloaded)
    assert clamped is None
    assert app_trusted.agent.config.mode == "acceptEdits"

    # Untrusted resume clamps acceptEdits back to default and prints downgrade notice.
    app_untrusted, out_untrusted = _make_cli_app(workdir, reloaded, restricted=True, mode="default")
    clamped_untrusted = restore_session_permission_mode(app_untrusted, reloaded)
    assert clamped_untrusted == "acceptEdits"
    assert app_untrusted.agent.config.mode == "default"
    assert "/trust" in out_untrusted.getvalue()

    # Read-only plan mode is preserved even when workspace is untrusted.
    set_mode(app, "plan", "/plan")
    session.flush()
    reloaded_plan = Session.load(workdir, session.id)
    app_plan, _ = _make_cli_app(workdir, reloaded_plan, restricted=True, mode="default")
    assert restore_session_permission_mode(app_plan, reloaded_plan) is None
    assert app_plan.agent.config.mode == "plan"


def test_web_update_session_settings_replays_across_eviction_and_clamps_when_untrusted(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    penna_home = tmp_path / "penna_home"
    penna_home.mkdir()
    monkeypatch.setenv("PENNA_HOME", str(penna_home))
    workdir = tmp_path / "repo"
    workdir.mkdir()

    hub = WsHub()
    approvals = ApprovalBroker(hub)
    mgr = SessionManager(
        workdir,
        hub=hub,
        approvals=approvals,
        config_dir=penna_home,
        model_pool_override=ModelPool(),
    )
    entry = mgr.registry.ensure_project(workdir)
    created = mgr.create_session(entry.id)
    sid = created.session_id

    # Switch to acceptEdits and verify WAL event was persisted synchronously/flushed.
    res = mgr.update_session_settings(entry.id, sid, mode="acceptEdits")
    assert res["mode"] == "acceptEdits"
    assert replayed_permission_mode(created.agent.scope.session.path) == "acceptEdits"

    # Simulate 30-minute idle eviction via _teardown_session, then reload.
    asyncio.run(mgr._teardown_session((entry.id, sid), created))
    assert mgr.get_loaded_session(entry.id, sid) is None

    reloaded = mgr.get_or_load_session(entry.id, sid)
    assert reloaded.agent.config.mode == "acceptEdits"
    assert reloaded.trust_downgrade is None

    # Introduce risky project settings (untrusted now) -> evict and reload -> clamped to default with banner payload.
    _write_project_settings(
        workdir,
        {
            "permissions": {
                "allow": ["Bash(echo ok)"],
                "defaultMode": "auto",
            }
        },
    )
    asyncio.run(mgr._teardown_session((entry.id, sid), reloaded))
    clamped = mgr.get_or_load_session(entry.id, sid)
    assert clamped.agent.config.mode == "default"
    assert clamped.trust_downgrade is not None
    assert clamped.trust_downgrade["downgraded"] is True
    assert clamped.trust_downgrade["strippedProjectRules"] == 1
    assert clamped.trust_downgrade["clampedDefaultMode"] == "auto"
    assert clamped.trust_downgrade["clampedSessionMode"] == "acceptEdits"

    # Read-only plan mode recorded on an untrusted workspace still replays as plan.
    clamped.agent.scope.session.record(
        ev.SettingChanged(scope="session", key="permission_mode", old="default", new="plan", source="web")
    )
    clamped.agent.scope.session.flush()
    asyncio.run(mgr._teardown_session((entry.id, sid), clamped))
    plan_reloaded = mgr.get_or_load_session(entry.id, sid)
    assert plan_reloaded.agent.config.mode == "plan"
    assert plan_reloaded.trust_downgrade is not None
    assert plan_reloaded.trust_downgrade["clampedSessionMode"] is None
    asyncio.run(mgr.aclose())


def test_web_api_exposes_trust_downgrade_and_clears_after_trust(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    penna_home = tmp_path / "penna_home"
    penna_home.mkdir()
    monkeypatch.setenv("PENNA_HOME", str(penna_home))
    workdir = tmp_path / "untrusted_repo"
    workdir.mkdir()
    _write_project_settings(
        workdir,
        {
            "permissions": {
                "allow": ["Read(**)"],
                "defaultMode": "acceptEdits",
            }
        },
    )

    app = create_app(initial_workdir=workdir, config_dir=penna_home, model_pool=ModelPool())
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        projects_res = client.get("/api/projects")
        assert projects_res.status_code == 200
        project = projects_res.json()["projects"][0]
        pid = project["id"]
        trust = project["trust"]
        assert trust["restricted"] is True
        downgrade = trust["trustDowngrade"]
        assert downgrade is not None
        assert downgrade["downgraded"] is True
        assert downgrade["strippedProjectRules"] == 1
        assert downgrade["clampedDefaultMode"] == "acceptEdits"

        sess_res = client.post(f"/api/projects/{pid}/sessions")
        assert sess_res.status_code == 201
        sid = sess_res.json()["sessionId"]
        detail_downgrade = sess_res.json()["trustDowngrade"]
        assert detail_downgrade is not None
        assert detail_downgrade["downgraded"] is True

        # Switch mode via PATCH and confirm WAL persistence.
        patch_res = client.patch(f"/api/projects/{pid}/sessions/{sid}", json={"mode": "acceptEdits"})
        assert patch_res.status_code == 200
        assert patch_res.json()["mode"] == "acceptEdits"

        # Trust workspace -> downgrade payload clears cleanly.
        trust_res = client.post(f"/api/projects/{pid}/trust", json={"decision": "remember"})
        assert trust_res.status_code == 200
        assert trust_res.json()["trust"]["restricted"] is False
        assert trust_res.json()["trust"]["trustDowngrade"] is None

        reloaded_detail = client.get(f"/api/projects/{pid}/sessions/{sid}")
        assert reloaded_detail.status_code == 200
        assert reloaded_detail.json()["trustDowngrade"] is None
        assert reloaded_detail.json()["mode"] == "acceptEdits"
