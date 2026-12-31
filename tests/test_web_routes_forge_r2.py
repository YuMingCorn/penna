"""Regression tests for Round 2 Slice B: web manager fanout, modular routes, off-loop files, and recovery dismiss."""

from __future__ import annotations

import ast
import asyncio
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import cast

import pytest
from starlette.testclient import TestClient

from penna.context.session import ControllerLease, Recovery, SessionControllerError
from penna.web import (
    inbox_ops,
    route_helpers,
    routes_artifacts,
    routes_core,
    routes_files,
    routes_manage,
    routes_memory,
    routes_plugins,
    routes_settings,
    session_builder,
)
from penna.web import manager as manager_mod
from penna.web import server as server_mod
from penna.web import turns as turns_mod
from penna.web.projection import serialize_controller
from penna.web.server import create_app

_LOCAL_HEADERS = {"Origin": "http://127.0.0.1:8000"}


def _extract_route_signatures(routes: list[object]) -> set[tuple[str, frozenset[str]]]:
    out: set[tuple[str, frozenset[str]]] = set()
    for route in routes:
        path = getattr(route, "path", None)
        methods = getattr(route, "methods", None)
        if isinstance(path, str) and methods is not None:
            out.add((path, frozenset(m for m in methods if m != "HEAD")))
    return out


def test_manage_routes_exact_parity_and_module_exports(tmp_path: Path) -> None:
    """build_manage_routes exposes all 33 expected routes and preserves compat re-exports."""
    project_dir = tmp_path / "proj"
    project_dir.mkdir()
    app = create_app(initial_workdir=project_dir, config_dir=tmp_path / "cfg")
    mgr = app.state.manager

    expected_manage: set[tuple[str, frozenset[str]]] = {
        # Settings, constants & models (9)
        ("/api/settings", frozenset({"GET"})),
        ("/api/settings/config", frozenset({"PUT"})),
        ("/api/settings/config/{key}", frozenset({"DELETE"})),
        ("/api/settings/constants/{name}", frozenset({"PUT"})),
        ("/api/settings/constants/{name}", frozenset({"DELETE"})),
        ("/api/models/nodes", frozenset({"POST", "PUT"})),
        ("/api/models/nodes/{name}", frozenset({"DELETE"})),
        ("/api/models/routes", frozenset({"PUT"})),
        ("/api/models/probe", frozenset({"POST"})),
        # Memory (7)
        ("/api/projects/{project_id}/memory", frozenset({"GET"})),
        ("/api/projects/{project_id}/memory/entry", frozenset({"GET"})),
        ("/api/projects/{project_id}/memory/entry", frozenset({"PUT"})),
        ("/api/projects/{project_id}/memory/entry", frozenset({"DELETE"})),
        ("/api/projects/{project_id}/memory/verify", frozenset({"POST"})),
        ("/api/projects/{project_id}/memory/rehash", frozenset({"POST"})),
        ("/api/projects/{project_id}/memory/consolidate", frozenset({"POST"})),
        # Plugins & marketplaces (9)
        ("/api/projects/{project_id}/plugins", frozenset({"GET"})),
        ("/api/plugins/{prefix}/toggle", frozenset({"POST"})),
        ("/api/plugins/{prefix}/approve-exec", frozenset({"POST"})),
        ("/api/plugins/install", frozenset({"POST"})),
        ("/api/plugins/update", frozenset({"POST"})),
        ("/api/plugins/{prefix}", frozenset({"DELETE"})),
        ("/api/plugins/marketplaces", frozenset({"POST"})),
        ("/api/plugins/marketplaces/{name}", frozenset({"DELETE"})),
        ("/api/plugins/marketplaces/refresh", frozenset({"POST"})),
        # Session ops (8)
        ("/api/projects/{project_id}/sessions/{session_id}/rewind", frozenset({"GET"})),
        ("/api/projects/{project_id}/sessions/{session_id}/rewind", frozenset({"POST"})),
        ("/api/projects/{project_id}/sessions/{session_id}/subagents", frozenset({"GET"})),
        ("/api/projects/{project_id}/sessions/{session_id}/subagents/{agent_id}", frozenset({"GET"})),
        ("/api/projects/{project_id}/sessions/{session_id}/subagents/{agent_id}/stop", frozenset({"POST"})),
        ("/api/projects/{project_id}/sessions/{session_id}/jobs", frozenset({"GET"})),
        ("/api/projects/{project_id}/sessions/{session_id}/jobs/{job_id}/stop", frozenset({"POST"})),
        ("/api/projects/{project_id}/sessions/{session_id}/tasks", frozenset({"GET"})),
    }

    actual_manage = _extract_route_signatures(list(routes_manage.build_manage_routes(mgr)))
    assert actual_manage == expected_manage
    assert len(routes_manage.build_manage_routes(mgr)) == 33

    # Compat re-exports
    assert routes_core.read_json_body is route_helpers.read_json_body
    assert routes_core.require_manager is route_helpers.require_manager
    assert routes_manage._project_memory_store is routes_memory.project_memory_store
    assert manager_mod.ManagedSession is session_builder.ManagedSession
    assert manager_mod.ManagedSession is turns_mod.ManagedSession
    assert manager_mod.RASTER_IMAGE_MEDIA_TYPES is session_builder.RASTER_IMAGE_MEDIA_TYPES
    assert callable(manager_mod.project_messages_for_web)
    assert callable(manager_mod.cap_payload_text)

    # Ensure sub-route modules are wired cleanly
    assert len(routes_settings.settings_routes(mgr)) == 9
    assert len(routes_memory.memory_routes(mgr)) == 7
    assert len(routes_plugins.plugin_routes(mgr)) == 9


def test_session_builder_never_imports_manager() -> None:
    """session_builder.py must not import penna.web.manager (zero import cycles)."""
    src = Path(session_builder.__file__).read_text(encoding="utf-8")
    tree = ast.parse(src)
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)
    assert "penna.web.manager" not in imported


def test_controller_conflict_response_unified_schema_and_helpers() -> None:
    """controller_conflict_response produces uniform 409 JSON and is shared across route modules."""
    lease = ControllerLease(
        interface="cli",
        pid=4242,
        lease_id="lease-abc",
        acquired_at="2026-01-01T00:00:00Z",
        epoch=3,
        hostname="devbox",
    )
    exc = SessionControllerError("Session is controlled by cli (PID 4242).", holder=lease)
    resp = route_helpers.controller_conflict_response(exc)
    assert resp.status_code == 409
    body = json.loads(resp.body)
    assert body == {
        "error": "Session is controlled by cli (PID 4242).",
        "readOnly": True,
        "controller": serialize_controller(lease),
    }

    assert routes_core.controller_conflict_response is route_helpers.controller_conflict_response
    assert routes_artifacts.controller_conflict_response is route_helpers.controller_conflict_response
    assert routes_manage.controller_conflict_response is route_helpers.controller_conflict_response

    # parse_str_list shared between routes_core and server
    assert route_helpers.parse_str_list(None, field="ids") == []
    assert route_helpers.parse_str_list([" a ", "", "b"], field="ids") == ["a", "b"]
    with pytest.raises(ValueError, match="ids must be a list of strings"):
        route_helpers.parse_str_list("not-a-list", field="ids")
    assert routes_core.parse_str_list is route_helpers.parse_str_list
    assert server_mod.parse_str_list is route_helpers.parse_str_list

    # serialize_task_item shared between turns and routes_manage
    @dataclass
    class _FakeTask:
        id: str = "t1"
        subject: str = "Do thing"
        status: str = "pending"
        owner: str = "lead"
        blockedBy: list[str] = field(default_factory=lambda: ["t0"])
        updated_at: str = ""
        updatedAt: float = 123.5

    assert route_helpers.serialize_task_item(_FakeTask()) == {
        "id": "t1",
        "subject": "Do thing",
        "status": "pending",
        "owner": "lead",
        "blockedBy": ["t0"],
        "updatedAt": "123.5",
    }
    assert turns_mod.serialize_task_item is route_helpers.serialize_task_item
    assert routes_manage.serialize_task_item is route_helpers.serialize_task_item


def test_apply_workspace_trust_idempotent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Repeated apply_workspace_trust with the same decision skips pool reload and session teardown."""
    project_dir = tmp_path / "proj"
    project_dir.mkdir()
    # Add a project risk marker (.penna/settings.json permissions) so restricted vs trusted transitions are observable
    penna_dir = project_dir / ".penna"
    penna_dir.mkdir()
    (penna_dir / "settings.json").write_text(
        json.dumps({"permissions": {"allow": ["Bash(echo ok)"], "defaultMode": "auto"}}),
        encoding="utf-8",
    )
    app = create_app(initial_workdir=project_dir, config_dir=tmp_path / "cfg")
    mgr = app.state.manager
    pid = mgr.registry.list_projects()[0].id

    created = mgr.create_session(pid)
    sid = created.session_id
    managed_first = mgr.get_or_load_session(pid, sid)

    reload_calls: list[str] = []
    orig_reload = mgr.reload_shared_pool

    async def _spy_reload(workdir: Path | None = None) -> object:
        reload_calls.append("reload")
        return await orig_reload(workdir)

    monkeypatch.setattr(mgr, "reload_shared_pool", _spy_reload)

    async def _run() -> None:
        # Step 1: session trust -> transitions from restricted to session, reloads pool (1)
        res1 = await mgr.apply_workspace_trust(pid, "session")
        assert res1["status"] == "session"
        assert len(reload_calls) == 1
        managed_sess = mgr.get_or_load_session(pid, sid)
        assert managed_sess is not managed_first

        # Repeat session -> idempotent no-op!
        res2 = await mgr.apply_workspace_trust(pid, "session")
        assert res2 == res1
        assert len(reload_calls) == 1
        assert mgr.get_loaded_session(pid, sid) is managed_sess

        # Step 2: restrict -> transitions from session to restricted, reloads pool (2)
        res3 = await mgr.apply_workspace_trust(pid, "restrict")
        assert res3["status"] == "restricted"
        assert len(reload_calls) == 2
        managed_restricted = mgr.get_or_load_session(pid, sid)
        assert managed_restricted is not managed_sess

        # Repeat restrict -> idempotent no-op!
        res4 = await mgr.apply_workspace_trust(pid, "restrict")
        assert res4 == res3
        assert len(reload_calls) == 2
        assert mgr.get_loaded_session(pid, sid) is managed_restricted

        # Step 3: remember -> transitions to trusted, reloads pool (3)
        res5 = await mgr.apply_workspace_trust(pid, "remember")
        assert res5["status"] == "trusted"
        assert len(reload_calls) == 3
        managed_remembered = mgr.get_or_load_session(pid, sid)
        assert managed_remembered is not managed_restricted

        # Repeat remember -> idempotent no-op!
        res6 = await mgr.apply_workspace_trust(pid, "remember")
        assert res6 == res5
        assert len(reload_calls) == 3
        assert mgr.get_loaded_session(pid, sid) is managed_remembered

        # Step 4: revoke -> transitions back to restricted, reloads pool (4)
        res7 = await mgr.apply_workspace_trust(pid, "revoke")
        assert res7["status"] == "restricted"
        assert len(reload_calls) == 4
        managed_revoked = mgr.get_or_load_session(pid, sid)
        assert managed_revoked is not managed_remembered

        # Repeat revoke -> idempotent no-op!
        res8 = await mgr.apply_workspace_trust(pid, "revoke")
        assert res8 == res7
        assert len(reload_calls) == 4
        assert mgr.get_loaded_session(pid, sid) is managed_revoked

        with pytest.raises(ValueError, match="Unsupported trust decision"):
            await mgr.apply_workspace_trust(pid, "bogus")
        with pytest.raises(KeyError):
            await mgr.apply_workspace_trust("missing-project", "remember")

    asyncio.run(_run())


def test_file_routes_offload_to_thread_and_preserve_statuses(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """create/rename/delete/preview dispatch blocking FS work via asyncio.to_thread and keep status codes."""
    project_dir = tmp_path / "proj"
    project_dir.mkdir()
    app = create_app(initial_workdir=project_dir, config_dir=tmp_path / "cfg")
    pid = app.state.registry.list_projects()[0].id

    to_thread_targets: list[str] = []
    real_to_thread = asyncio.to_thread

    async def _spy_to_thread(func: object, *args: object, **kwargs: object) -> object:
        name = getattr(func, "__name__", repr(func))
        to_thread_targets.append(str(name))
        return await real_to_thread(func, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(routes_files.asyncio, "to_thread", _spy_to_thread)

    with TestClient(app, base_url="http://127.0.0.1:8000", headers=_LOCAL_HEADERS) as client:
        # Create unicode file (201) + duplicate (409) + traversal (403) + unknown project (404)
        r_create = client.post(
            f"/api/projects/{pid}/files/create",
            json={"path": "notes/你好.html", "kind": "file"},
        )
        assert r_create.status_code == 201
        assert r_create.json() == {"ok": True, "path": "notes/你好.html", "kind": "file"}
        assert "_create_entry_sync" in to_thread_targets

        r_dup = client.post(
            f"/api/projects/{pid}/files/create",
            json={"path": "notes/你好.html", "kind": "file"},
        )
        assert r_dup.status_code == 409

        r_trav = client.post(
            f"/api/projects/{pid}/files/create",
            json={"path": "../escape.txt", "kind": "file"},
        )
        assert r_trav.status_code == 403

        r_missing_proj = client.post(
            "/api/projects/no-such-proj/files/create",
            json={"path": "a.txt", "kind": "file"},
        )
        assert r_missing_proj.status_code == 404

        # Write HTML content and verify sandboxed preview (200 + CSP), .env (403), missing (404), >4MB (413)
        (project_dir / "notes" / "你好.html").write_text("<h1>Hello</h1>", encoding="utf-8")
        (project_dir / ".env").write_text("SECRET=1", encoding="utf-8")
        (project_dir / "huge.html").write_bytes(b"x" * (4 * 1024 * 1024 + 10))

        r_prev = client.get(f"/api/projects/{pid}/preview/notes/%E4%BD%A0%E5%A5%BD.html")
        assert r_prev.status_code == 200
        assert r_prev.text == "<h1>Hello</h1>"
        assert "connect-src 'none'" in r_prev.headers.get("content-security-policy", "")
        assert r_prev.headers.get("x-content-type-options") == "nosniff"
        assert "_read_preview_sync" in to_thread_targets

        assert client.get(f"/api/projects/{pid}/preview/.env").status_code == 403
        assert client.get(f"/api/projects/{pid}/preview/missing.html").status_code == 404
        assert client.get(f"/api/projects/{pid}/preview/huge.html").status_code == 413

        # Rename (200), missing source (404), conflict (409)
        r_ren = client.post(
            f"/api/projects/{pid}/files/rename",
            json={"from": "notes/你好.html", "to": "notes/renamed.html"},
        )
        assert r_ren.status_code == 200
        assert r_ren.json() == {"ok": True, "from": "notes/你好.html", "to": "notes/renamed.html"}
        assert "_rename_entry_sync" in to_thread_targets

        assert (
            client.post(
                f"/api/projects/{pid}/files/rename",
                json={"from": "notes/nope.html", "to": "notes/other.html"},
            ).status_code
            == 404
        )
        assert (
            client.post(
                f"/api/projects/{pid}/files/rename",
                json={"from": "notes/renamed.html", "to": "huge.html"},
            ).status_code
            == 409
        )

        # Delete (200) and delete missing (404)
        r_del = client.delete(f"/api/projects/{pid}/files/delete", params={"path": "notes/renamed.html"})
        assert r_del.status_code == 200
        assert r_del.json() == {"ok": True, "path": "notes/renamed.html"}
        assert "_delete_entry_sync" in to_thread_targets
        assert (
            client.delete(f"/api/projects/{pid}/files/delete", params={"path": "notes/renamed.html"}).status_code
            == 404
        )


def test_recovery_dismiss_clears_crash_notices_when_inbox_empty_and_persists_reload(
    tmp_path: Path,
) -> None:
    """POST .../recovery/dismiss clears crash notices even with empty inbox, broadcasts WS, and persists reload."""
    project_dir = tmp_path / "proj"
    project_dir.mkdir()
    app = create_app(initial_workdir=project_dir, config_dir=tmp_path / "cfg")
    mgr = app.state.manager
    pid = mgr.registry.list_projects()[0].id

    created = mgr.create_session(pid)
    sid = created.session_id
    managed = mgr.get_or_load_session(pid, sid)

    # Simulate an abrupt mid-turn crash in WAL (unanswered assistant tool call -> unfinished recovery notice, empty inbox)
    session = managed.agent.scope.session
    session.append({"role": "user", "content": "run check"})
    session.append(
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "tc-crash-1",
                    "type": "function",
                    "function": {"name": "bash", "arguments": '{"command":"echo hi"}'},
                }
            ],
        }
    )
    session.flush()
    session.close()

    # Evict from cache and reload from disk so Recovery(unfinished=...) is produced with empty inbox
    mgr._sessions.pop((pid, sid), None)
    reloaded = mgr.get_or_load_session(pid, sid)
    assert reloaded.agent.scope.session.recovery.recovered_inbox == ()
    assert len(inbox_ops.recovery_notices_for_web(reloaded)) >= 1

    # Capture WS broadcasts
    frames: list[tuple[str, dict[str, object]]] = []
    orig_broadcast = mgr.hub.broadcast

    def _capture(msg_type: str, payload: dict[str, object], *, droppable: bool = False) -> None:
        frames.append((msg_type, dict(payload)))
        orig_broadcast(msg_type, payload, droppable=droppable)

    mgr.hub.broadcast = _capture  # type: ignore[method-assign]

    with TestClient(app, base_url="http://127.0.0.1:8000", headers=_LOCAL_HEADERS) as client:
        detail_before = client.get(f"/api/projects/{pid}/sessions/{sid}")
        assert detail_before.status_code == 200
        assert len(detail_before.json()["recoveryNotices"]) >= 1
        assert detail_before.json()["recoveredInbox"] == []

        # Dismiss recovery via HTTP endpoint
        resp = client.post(f"/api/projects/{pid}/sessions/{sid}/recovery/dismiss")
        assert resp.status_code == 200
        body = resp.json()
        assert body["ok"] is True
        assert body["sessionId"] == sid
        assert body["dismissed"] >= 1
        assert set(body.keys()) == {"ok", "dismissed", "sessionId"}

        # Immediately cleared in-memory & via GET
        assert inbox_ops.recovery_notices_for_web(reloaded) == []
        detail_after = client.get(f"/api/projects/{pid}/sessions/{sid}")
        assert detail_after.status_code == 200
        assert detail_after.json()["recoveryNotices"] == []
        assert detail_after.json()["recoveredInbox"] == []

        # WS broadcast emitted recovery_dismissed with empty recoveryNotices and recoveredInbox
        dismiss_frames = [p for kind, p in frames if kind == "recovery_dismissed"]
        assert len(dismiss_frames) >= 1
        assert dismiss_frames[-1]["projectId"] == pid
        assert dismiss_frames[-1]["sessionId"] == sid
        assert dismiss_frames[-1]["recoveryNotices"] == []
        assert dismiss_frames[-1]["recoveredInbox"] == []

        # Reload from disk (fresh Session.load) -> recovery notices MUST remain empty!
        reloaded.agent.scope.session.close()
        mgr._sessions.pop((pid, sid), None)
        detail_reloaded = client.get(f"/api/projects/{pid}/sessions/{sid}")
        assert detail_reloaded.status_code == 200
        assert detail_reloaded.json()["recoveryNotices"] == []
        assert detail_reloaded.json()["recoveredInbox"] == []

        # Second dismiss is idempotent
        resp2 = client.post(f"/api/projects/{pid}/sessions/{sid}/recovery/dismiss")
        assert resp2.status_code == 200
        assert resp2.json() == {"ok": True, "dismissed": 0, "sessionId": sid}


def test_dismiss_recovered_items_clears_stub_session_recovery_in_memory() -> None:
    """dismiss_recovered_items calls dismiss_recovered_inbox even when inbox is empty and clears stub recovery."""
    calls: list[str] = []

    class _StubSession:
        def __init__(self) -> None:
            self.recovery = Recovery(cut_off=True, warnings=("Interrupted tool call",))

        def dismiss_recovered_inbox(self, *, reason: str = "recovery_dismissed") -> list[object]:
            calls.append(reason)
            # Deliberately does NOT clear self.recovery to verify inbox_ops defensive fallback
            return []

    class _StubScope:
        def __init__(self, session: _StubSession) -> None:
            self.session = session

    class _StubAgent:
        def __init__(self, session: _StubSession) -> None:
            self.scope = _StubScope(session)

    class _StubManaged:
        def __init__(self, session: _StubSession) -> None:
            self.agent = _StubAgent(session)
            self.dismissed_recovered_seqs: set[int] = set()

    stub_session = _StubSession()
    stub_managed = cast(turns_mod.ManagedSession, _StubManaged(stub_session))

    assert len(inbox_ops.recovery_notices_for_web(stub_managed)) >= 2
    dismissed = inbox_ops.dismiss_recovered_items(stub_managed)
    assert dismissed >= 2
    assert calls == ["recovery_dismissed"]
    assert inbox_ops.recovery_notices_for_web(stub_managed) == []
    assert inbox_ops.dismiss_recovered_items(stub_managed) == 0
    assert calls == ["recovery_dismissed"]


def test_ws_send_frame_handles_session_controller_error(tmp_path: Path) -> None:
    """_handle_ws_send_frame turns SessionControllerError into a turn_error WS frame without crashing."""
    project_dir = tmp_path / "proj"
    project_dir.mkdir()
    app = create_app(initial_workdir=project_dir, config_dir=tmp_path / "cfg")
    mgr = app.state.manager

    def _raise_controller(*_args: object, **_kwargs: object) -> dict[str, object]:
        raise SessionControllerError("Locked by cli (PID 9999).")

    mgr.start_turn = _raise_controller  # type: ignore[method-assign]

    sent: list[dict[str, object]] = []

    class _FakeWs:
        async def send_text(self, text: str) -> None:
            sent.append(json.loads(text))

    asyncio.run(
        server_mod._handle_ws_send_frame(
            mgr,
            {
                "type": "send",
                "projectId": "p1",
                "sessionId": "s1",
                "text": "hello",
                "optimisticId": "opt-1",
            },
            _FakeWs(),  # type: ignore[arg-type]
        )
    )
    assert len(sent) == 1
    assert sent[0]["type"] == "turn_error"
    assert sent[0]["optimisticId"] == "opt-1"
    assert "Locked by cli" in str(sent[0]["message"])


def test_routes_settings_decomposed_node_validation(tmp_path: Path) -> None:
    """Decomposed node validation helpers enforce identity, limits, sampling, and auth checks."""
    project_dir = tmp_path / "proj"
    project_dir.mkdir()
    app = create_app(initial_workdir=project_dir, config_dir=tmp_path / "cfg")

    with TestClient(app, base_url="http://127.0.0.1:8000", headers=_LOCAL_HEADERS) as client:
        # Missing baseUrl for openai provider -> 400
        r_bad = client.put(
            "/api/models/nodes",
            json={"name": "bad-node", "provider": "openai", "model": "gpt-test"},
        )
        assert r_bad.status_code == 400

        # Invalid contextTokens -> 400
        r_bad_ctx = client.put(
            "/api/models/nodes",
            json={
                "name": "bad-ctx",
                "provider": "openai",
                "baseUrl": "http://127.0.0.1:11434/v1",
                "model": "gpt-test",
                "apiKey": "sk-test",
                "contextTokens": -10,
            },
        )
        assert r_bad_ctx.status_code == 400

        # Valid node -> 200
        r_ok = client.put(
            "/api/models/nodes",
            json={
                "name": "good-node",
                "provider": "openai",
                "baseUrl": "http://127.0.0.1:11434/v1",
                "model": "gpt-test",
                "apiKey": "sk-test",
                "contextTokens": 128000,
                "maxConcurrency": 2,
                "timeoutS": 60,
                "temperature": 0.2,
            },
        )
        assert r_ok.status_code == 200
        body = r_ok.json()
        assert body["ok"] is True
        assert body["node"]["name"] == "good-node"
