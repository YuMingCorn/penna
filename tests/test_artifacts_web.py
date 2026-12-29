"""Integration tests for Web Studio session-scoped Artifact REST, preview, WS events, and controller lock."""

from __future__ import annotations

import asyncio
import base64
import json
import time
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from penna.context.artifacts import ArtifactStore, resolve_session_artifacts_dir
from penna.context.session import Session
from penna.utils import events as ev
from penna.web.manager import SessionManager
from penna.web.server import create_app
from penna.web.session_wiring import MAX_AUTO_WAKES, WebIdleWake
from penna.web.turns import broadcast_runtime_event
from tests.e2e.harness import API_KEY, MODEL, ScriptedModelServer, say, use

# Valid 1x1 transparent PNG image bytes.
_PNG_1X1 = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNkYAAAAAYAAjCB0C8AAAAASUVORK5CYII="
)

_EXPECTED_CSP_PARTS = (
    "default-src 'none'",
    "img-src 'self' data: blob:",
    "style-src 'unsafe-inline'",
    "script-src 'unsafe-inline'",
    "connect-src 'none'",
    "form-action 'none'",
    "frame-ancestors 'self'",
)


def _setup_workspace(tmp_path: Path) -> tuple[Path, Path]:
    repo = tmp_path / "repo"
    repo.mkdir(parents=True, exist_ok=True)
    (repo / "README.md").write_text("# Demo\n", encoding="utf-8")
    (repo / ".env").write_text("SECRET=1\n", encoding="utf-8")
    cfg = tmp_path / "cfg"
    cfg.mkdir(parents=True, exist_ok=True)
    return repo, cfg


def _receive_event(ws: object, target_type: str, *, max_frames: int = 20) -> dict[str, object]:
    """Read WebSocket frames until a frame with ``type == target_type`` is received."""
    assert hasattr(ws, "receive_text")
    for _ in range(max_frames):
        raw = ws.receive_text()
        parsed: object = json.loads(raw)
        if isinstance(parsed, dict) and parsed.get("type") == target_type:
            return {str(k): v for k, v in parsed.items()}
    raise AssertionError(f"Did not receive WebSocket event {target_type!r} within {max_frames} frames")


def test_artifacts_list_detail_history_and_errors(tmp_path: Path) -> None:
    repo, cfg = _setup_workspace(tmp_path)
    app = create_app(initial_workdir=repo, config_dir=cfg)

    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        mgr: SessionManager = app.state.manager
        pid = str(client.get("/api/projects").json()["projects"][0]["id"])
        sid = str(client.post(f"/api/projects/{pid}/sessions").json()["sessionId"])
        managed = mgr.get_or_load_session(pid, sid)
        store = ArtifactStore(resolve_session_artifacts_dir(managed.agent.scope.session))

        # Write two versions of a markdown plan artifact.
        store.write(
            "plan",
            title="Implementation Plan",
            content="# Plan v1\nInitial draft.\n",
            kind="plan",
            fmt="markdown",
            summary="First draft",
            request_review=True,
        )
        store.write(
            "plan",
            title="Implementation Plan",
            content="# Plan v2\nUpdated draft.\n",
            kind="plan",
            fmt="markdown",
            summary="Second draft",
            request_review=True,
        )
        # Write a binary PNG artifact.
        store.write(
            "hero-img",
            title="Hero Image",
            content=_PNG_1X1,
            kind="visual",
            fmt="png",
            summary="Tiny PNG",
        )

        # List endpoint returns camelCase ArtifactSummary objects.
        listed = client.get(f"/api/projects/{pid}/sessions/{sid}/artifacts")
        assert listed.status_code == 200
        body = listed.json()
        assert body["readOnly"] is False
        assert body["pendingReviewCount"] == 1
        by_id = {item["id"]: item for item in body["artifacts"]}
        assert set(by_id.keys()) == {"plan", "hero-img"}
        plan_item = by_id["plan"]
        assert plan_item["ext"] == ".md"
        assert plan_item["filename"] == "plan.md"
        assert plan_item["version"] == 2
        assert plan_item["historyVersions"] == [1, 2]
        assert plan_item["reviewState"] == "pending_review"
        assert plan_item["sizeBytes"] > 0
        assert len(plan_item["sha256"]) == 64
        assert "createdAt" in plan_item and "updatedAt" in plan_item

        # session_detail_payload includes artifacts and pendingArtifactReviews.
        detail_session = client.get(f"/api/projects/{pid}/sessions/{sid}").json()
        assert detail_session["pendingArtifactReviews"] == 1
        assert len(detail_session["artifacts"]) == 2

        # Latest version read.
        latest = client.get(f"/api/projects/{pid}/sessions/{sid}/artifacts/plan")
        assert latest.status_code == 200
        l_json = latest.json()
        assert l_json["version"] == 2
        assert l_json["isBinary"] is False
        assert "Updated draft." in l_json["content"]
        assert l_json["previewUrl"] == f"/api/projects/{pid}/sessions/{sid}/artifacts/plan/preview?version=2"

        # Historical version read (?version=1).
        hist = client.get(f"/api/projects/{pid}/sessions/{sid}/artifacts/plan?version=1")
        assert hist.status_code == 200
        h_json = hist.json()
        assert h_json["version"] == 1
        assert "Initial draft." in h_json["content"]
        assert h_json["previewUrl"].endswith("?version=1")

        # Binary artifact detail returns content=None and isBinary=True.
        bin_resp = client.get(f"/api/projects/{pid}/sessions/{sid}/artifacts/hero-img")
        assert bin_resp.status_code == 200
        bin_json = bin_resp.json()
        assert bin_json["isBinary"] is True
        assert bin_json["content"] is None
        assert bin_json["artifact"]["filename"] == "hero-img.png"

        # 404 on missing artifact and missing version; 400 on invalid query or invalid id.
        assert client.get(f"/api/projects/{pid}/sessions/{sid}/artifacts/missing").status_code == 404
        assert client.get(f"/api/projects/{pid}/sessions/{sid}/artifacts/plan?version=99").status_code == 404
        assert client.get(f"/api/projects/{pid}/sessions/{sid}/artifacts/plan?version=abc").status_code == 400
        assert client.get(f"/api/projects/{pid}/sessions/{sid}/artifacts/plan?version=0").status_code == 400
        assert client.get(f"/api/projects/{pid}/sessions/{sid}/artifacts/INVALID_ID").status_code == 400


def test_artifacts_preview_headers_and_mime_types(tmp_path: Path) -> None:
    repo, cfg = _setup_workspace(tmp_path)
    app = create_app(initial_workdir=repo, config_dir=cfg)

    html_bytes = b"<!doctype html><html><body><h1>Hi</h1></body></html>"
    svg_bytes = b'<svg xmlns="http://www.w3.org/2000/svg" width="10" height="10"></svg>'

    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        mgr: SessionManager = app.state.manager
        pid = str(client.get("/api/projects").json()["projects"][0]["id"])
        sid = str(client.post(f"/api/projects/{pid}/sessions").json()["sessionId"])
        managed = mgr.get_or_load_session(pid, sid)
        store = ArtifactStore(resolve_session_artifacts_dir(managed.agent.scope.session))

        store.write("page", title="HTML Page", content=html_bytes.decode("utf-8"), kind="design", fmt="html")
        store.write("arch", title="Diagram", content=svg_bytes.decode("utf-8"), kind="diagram", fmt="svg")
        store.write("shot", title="Screenshot", content=_PNG_1X1, kind="visual", fmt="png")

        cases = [
            ("page", html_bytes, "text/html; charset=utf-8"),
            ("arch", svg_bytes, "image/svg+xml"),
            ("shot", _PNG_1X1, "image/png"),
        ]
        for art_id, expected_bytes, expected_mime in cases:
            resp = client.get(f"/api/projects/{pid}/sessions/{sid}/artifacts/{art_id}/preview")
            assert resp.status_code == 200
            assert resp.content == expected_bytes
            assert resp.headers["content-type"] == expected_mime
            csp = resp.headers.get("content-security-policy", "")
            for part in _EXPECTED_CSP_PARTS:
                assert part in csp
            assert resp.headers.get("x-content-type-options") == "nosniff"
            assert resp.headers.get("referrer-policy") == "no-referrer"
            assert resp.headers.get("cache-control") == "no-store"


def test_artifacts_review_feedback_export_and_delete(tmp_path: Path) -> None:
    repo, cfg = _setup_workspace(tmp_path)
    app = create_app(initial_workdir=repo, config_dir=cfg)

    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        mgr: SessionManager = app.state.manager
        pid = str(client.get("/api/projects").json()["projects"][0]["id"])
        sid = str(client.post(f"/api/projects/{pid}/sessions").json()["sessionId"])
        managed = mgr.get_or_load_session(pid, sid)
        store = ArtifactStore(resolve_session_artifacts_dir(managed.agent.scope.session))
        store.write(
            "spec",
            title="API Spec",
            content="# API Spec\nDetails.\n",
            kind="spec",
            fmt="markdown",
            request_review=True,
        )

        with client.websocket_connect(
            "/ws",
            headers={"Host": "127.0.0.1:8765", "Origin": "http://127.0.0.1:8765"},
        ) as ws:
            # Consume initial running_snapshot.
            _receive_event(ws, "running_snapshot")

            # Approve review.
            approve = client.post(
                f"/api/projects/{pid}/sessions/{sid}/artifacts/spec/review",
                json={"state": "approved", "note": "Looks good"},
            )
            assert approve.status_code == 200
            a_json = approve.json()
            assert a_json["artifact"]["reviewState"] == "approved"
            assert a_json["artifact"]["reviewNote"] == "Looks good"
            assert a_json["pendingReviewCount"] == 0
            assert a_json["feedbackQueued"] is False
            ev_approved = _receive_event(ws, "artifact_updated")
            assert ev_approved["action"] == "review_changed"
            assert ev_approved["artifactId"] == "spec"
            assert ev_approved["reviewState"] == "approved"
            assert ev_approved["pendingReviewCount"] == 0

            # Request changes with enqueueFeedback=False does not queue a turn.
            no_q = client.post(
                f"/api/projects/{pid}/sessions/{sid}/artifacts/spec/review",
                json={"state": "changes_requested", "note": "Draft note", "enqueueFeedback": False},
            )
            assert no_q.status_code == 200
            assert no_q.json()["feedbackQueued"] is False
            assert len(managed.queued_turns) == 0
            _receive_event(ws, "artifact_updated")

            # Request changes with enqueueFeedback=True while session is active queues feedback turn.
            managed.running = True
            try:
                req_chg = client.post(
                    f"/api/projects/{pid}/sessions/{sid}/artifacts/spec/review",
                    json={"state": "changes_requested", "note": "Please expand auth section"},
                )
            finally:
                managed.running = False
            assert req_chg.status_code == 200
            assert req_chg.json()["feedbackQueued"] is True
            assert len(managed.queued_turns) == 1
            queued_prompt = managed.queued_turns[0].prompt
            assert "[Artifact feedback: spec v1" in queued_prompt
            assert "Please expand auth section" in queued_prompt
            ev_chg = _receive_event(ws, "artifact_updated")
            assert ev_chg["action"] == "review_changed"
            assert ev_chg["reviewState"] == "changes_requested"
            assert ev_chg["reviewNote"] == "Please expand auth section"

            # Export happy path creates nested directories inside workspace.
            exported = client.post(
                f"/api/projects/{pid}/sessions/{sid}/artifacts/spec/export",
                json={"path": "docs/specs/api-spec.md"},
            )
            assert exported.status_code == 200
            assert exported.json()["exportPath"] == "docs/specs/api-spec.md"
            exported_file = repo / "docs" / "specs" / "api-spec.md"
            assert exported_file.read_text(encoding="utf-8") == "# API Spec\nDetails.\n"
            ev_exp = _receive_event(ws, "artifact_updated")
            assert ev_exp["action"] == "exported"
            assert ev_exp["exportPath"] == "docs/specs/api-spec.md"

            # Export refuses overwrite by default, succeeds with overwrite=True.
            conflict = client.post(
                f"/api/projects/{pid}/sessions/{sid}/artifacts/spec/export",
                json={"path": "docs/specs/api-spec.md"},
            )
            assert conflict.status_code == 409
            overwritten = client.post(
                f"/api/projects/{pid}/sessions/{sid}/artifacts/spec/export",
                json={"path": "docs/specs/api-spec.md", "overwrite": True},
            )
            assert overwritten.status_code == 200
            ev_overwrite = _receive_event(ws, "artifact_updated")
            assert ev_overwrite["action"] == "exported"

            # Export blocks traversal and sensitive paths with HTTP 400.
            for bad_path in ("../escape.md", ".env", ".git/config"):
                bad = client.post(
                    f"/api/projects/{pid}/sessions/{sid}/artifacts/spec/export",
                    json={"path": bad_path, "overwrite": True},
                )
                assert bad.status_code == 400, f"Expected 400 for {bad_path!r}, got {bad.status_code}"
            assert not (tmp_path / "escape.md").exists()
            assert (repo / ".env").read_text(encoding="utf-8") == "SECRET=1\n"

            # Delete removes file + manifest entry and broadcasts artifact_updated.
            deleted = client.delete(f"/api/projects/{pid}/sessions/{sid}/artifacts/spec")
            assert deleted.status_code == 200
            assert deleted.json() == {"deletedId": "spec", "pendingReviewCount": 0}
            assert store.get_record("spec") is None
            assert not (store.root / "spec.md").exists()
            ev_del = _receive_event(ws, "artifact_updated")
            assert ev_del["action"] == "deleted"
            assert ev_del["artifactId"] == "spec"
            assert ev_del["artifact"] is None


def test_artifacts_read_only_controller_lock_enforcement(tmp_path: Path) -> None:
    repo, cfg = _setup_workspace(tmp_path)
    # Create a real persisted session with an artifact owned by a separate CLI controller.
    external = Session.create(repo)
    external.append({"role": "user", "content": "init"})
    external.flush()
    sid = external.id
    external.takeover_controller("cli")
    art_store = ArtifactStore(resolve_session_artifacts_dir(external))
    art_store.write(
        "locked-doc",
        title="Locked Doc",
        content="# Locked\nDo not modify.\n",
        kind="report",
        fmt="markdown",
        request_review=True,
    )
    external.flush()

    app = create_app(initial_workdir=repo, config_dir=cfg)
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        pid = str(client.get("/api/projects").json()["projects"][0]["id"])

        # All read routes succeed with readOnly=True.
        listed = client.get(f"/api/projects/{pid}/sessions/{sid}/artifacts")
        assert listed.status_code == 200
        assert listed.json()["readOnly"] is True
        assert len(listed.json()["artifacts"]) == 1

        detail = client.get(f"/api/projects/{pid}/sessions/{sid}/artifacts/locked-doc")
        assert detail.status_code == 200
        assert detail.json()["readOnly"] is True

        preview = client.get(f"/api/projects/{pid}/sessions/{sid}/artifacts/locked-doc/preview")
        assert preview.status_code == 200
        assert preview.content == b"# Locked\nDo not modify.\n"

        # All mutating routes MUST return HTTP 409 with readOnly=True and leave disk untouched.
        rev = client.post(
            f"/api/projects/{pid}/sessions/{sid}/artifacts/locked-doc/review",
            json={"state": "approved"},
        )
        assert rev.status_code == 409
        assert rev.json()["readOnly"] is True
        assert rev.json()["controller"]["interface"] == "cli"

        exp = client.post(
            f"/api/projects/{pid}/sessions/{sid}/artifacts/locked-doc/export",
            json={"path": "out/locked.md"},
        )
        assert exp.status_code == 409
        assert exp.json()["readOnly"] is True
        assert not (repo / "out" / "locked.md").exists()

        dele = client.delete(f"/api/projects/{pid}/sessions/{sid}/artifacts/locked-doc")
        assert dele.status_code == 409
        assert dele.json()["readOnly"] is True

        # Verify on-disk artifact state remained untouched.
        rec = art_store.get_record("locked-doc")
        assert rec is not None
        assert rec.review_state == "pending_review"


def test_broadcast_artifact_written_and_slash_catalog(tmp_path: Path) -> None:
    repo, cfg = _setup_workspace(tmp_path)
    app = create_app(initial_workdir=repo, config_dir=cfg)

    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        mgr: SessionManager = app.state.manager
        pid = str(client.get("/api/projects").json()["projects"][0]["id"])
        sid = str(client.post(f"/api/projects/{pid}/sessions").json()["sessionId"])
        managed = mgr.get_or_load_session(pid, sid)

        # Slash catalog includes /artifact with /artifacts alias as a client command.
        slash = client.get(f"/api/projects/{pid}/slash?sessionId={sid}").json()
        cmds = {c["name"]: c for c in slash["commands"]}
        assert "/artifact" in cmds
        assert cmds["/artifact"]["execution"] == "client"
        assert "/artifacts" in cmds["/artifact"]["aliases"]
        assert cmds["/artifact"]["description"] == "開啟或切換工作階段產出物抽屜"

        with client.websocket_connect(
            "/ws",
            headers={"Host": "127.0.0.1:8765", "Origin": "http://127.0.0.1:8765"},
        ) as ws:
            _receive_event(ws, "running_snapshot")
            store = ArtifactStore(resolve_session_artifacts_dir(managed.agent.scope.session))
            res = store.write(
                "plan",
                title="Exit Plan",
                content="# Approved Plan\n",
                kind="plan",
                fmt="markdown",
                review_state="approved",
            )
            broadcast_runtime_event(
                mgr.hub,
                managed,
                ev.ArtifactWritten(
                    artifact_id=res.record.id,
                    title=res.record.title,
                    kind=res.record.kind,
                    format=res.record.format,
                    version=res.record.version,
                    summary=res.record.summary,
                    size_bytes=res.record.size_bytes,
                    review_state=res.record.review_state,
                    created=res.created,
                    path=str(res.path),
                ),
            )
            frame = _receive_event(ws, "artifact_written")
            assert frame["projectId"] == pid
            assert frame["sessionId"] == sid
            assert frame["created"] is True
            assert frame["pendingReviewCount"] == 0
            assert frame["artifact"]["id"] == "plan"
            assert frame["artifact"]["filename"] == "plan.md"
            assert frame["artifact"]["reviewState"] == "approved"

            # Fallback projection when event is emitted without a persisted manifest record.
            broadcast_runtime_event(
                mgr.hub,
                managed,
                ev.ArtifactWritten(
                    artifact_id="synthetic",
                    title="Synthetic Note",
                    kind="note",
                    format="markdown",
                    version=1,
                    size_bytes=12,
                    review_state="pending_review",
                    created=True,
                ),
            )
            fb_frame = _receive_event(ws, "artifact_written")
            assert fb_frame["artifact"]["id"] == "synthetic"
            assert fb_frame["artifact"]["filename"] == "synthetic.md"
            assert fb_frame["artifact"]["reviewState"] == "pending_review"


def test_web_idle_wake_delivers_background_subagent_completion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, cfg = _setup_workspace(tmp_path)
    monkeypatch.setenv("PENNA_HOME", str(cfg))
    # Turn 1 (lead): spawns background subagent.
    # Subagent: completes with marker string.
    # Turn 2 (lead): finishes Turn 1 immediately after spawning (may interleave with subagent).
    # Turn 3 (lead auto-wake): receives <background-task-done> without any manual user message!
    script = [
        use(
            "Agent",
            {
                "description": "Quick background check",
                "prompt": "Report status quickly",
                "run_in_background": True,
            },
        ),
        say("BG_SUBAGENT_RESULT_OK"),
        say("Turn 1 spawned background task."),
        say("Auto-wake received subagent result."),
    ]
    with ScriptedModelServer(script, strict=False) as server:
        settings_payload = {
            "config": {"llm_judges_enabled": False, "auto_memory": False},
            "models": {
                "nodes": {
                    "local-scripted": {
                        "provider": "openai",
                        "base_url": server.base_url,
                        "model": MODEL,
                        "api_key": API_KEY,
                    }
                },
                "routing": {"lead": "local-scripted", "subagent": "local-scripted"},
            },
        }
        (cfg / "settings.json").write_text(json.dumps(settings_payload), encoding="utf-8")
        app = create_app(initial_workdir=repo, config_dir=cfg)
        with TestClient(app, base_url="http://127.0.0.1:8765") as client:
            mgr: SessionManager = app.state.manager
            pid = str(client.get("/api/projects").json()["projects"][0]["id"])
            sid = str(client.post(f"/api/projects/{pid}/sessions").json()["sessionId"])
            managed = mgr.get_or_load_session(pid, sid)

            resp = client.post(
                f"/api/projects/{pid}/sessions/{sid}/messages",
                json={"text": "Start background subagent", "optimisticId": "wake-opt-1"},
            )
            assert resp.status_code == 202, resp.text

            # Wait for auto-wake turn to deliver <background-task-done> to lead without sending any second user message.
            deadline = time.time() + 10.0
            delivered = False
            while time.time() < deadline:
                for req in server.requests:
                    if any(
                        m.get("role") == "user" and "<background-task-done" in str(m.get("content", ""))
                        for m in req.messages
                    ):
                        delivered = True
                        break
                if delivered and not managed.running:
                    break
                time.sleep(0.05)

            assert delivered, (
                f"Expected Web Studio to auto-wake and deliver <background-task-done>; "
                f"got {len(server.requests)} requests"
            )
            assert not managed.agent.services.background_tasks.has_notices(managed.agent.scope.task_owner)


def test_web_idle_wake_respects_cap_reset_and_read_only() -> None:
    async def _exercise() -> None:
        wakes = 0
        notices: list[str] = []
        pending = True
        writable = True

        def _on_wake() -> None:
            nonlocal wakes
            wakes += 1

        wake = WebIdleWake(
            has_notices=lambda: pending,
            can_wake=lambda: writable,
            on_wake=_on_wake,
            on_cap_reached=notices.append,
            debounce_s=0.01,
            settle_wait_s=0.0,
        )

        # Read-only / blocked session must never auto-wake.
        writable = False
        wake.schedule()
        await asyncio.sleep(0.04)
        assert wakes == 0
        assert notices == []

        # Writable session wakes up to MAX_AUTO_WAKES times, then emits one cap notice and stops.
        writable = True
        for _ in range(MAX_AUTO_WAKES + 2):
            wake.schedule()
            await asyncio.sleep(0.04)
        assert wakes == MAX_AUTO_WAKES
        assert len(notices) == 1

        # Real user turn resets streak and cap flag.
        wake.reset()
        wake.schedule()
        await asyncio.sleep(0.04)
        assert wakes == MAX_AUTO_WAKES + 1

        # Pending timer is cleanly cancelled on stop/teardown.
        wake.schedule()
        wake.cancel()
        await asyncio.sleep(0.04)
        assert wakes == MAX_AUTO_WAKES + 1

    asyncio.run(_exercise())
