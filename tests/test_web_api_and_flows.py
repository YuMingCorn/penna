"""End-to-end Starlette TestClient integration tests for Penna Web REST & WebSocket APIs."""

from __future__ import annotations

import subprocess
from pathlib import Path

from starlette.testclient import TestClient

from penna.web.server import create_app


def _init_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@penna.local"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Penna Test"], cwd=repo, check=True, capture_output=True)
    (repo / "README.md").write_text("# Demo Repo\n", encoding="utf-8")
    (repo / "demo.html").write_text("<html><body><h1>Hello Preview</h1></body></html>", encoding="utf-8")
    (repo / ".env").write_text("SECRET_TOKEN=supersecret\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md", "demo.html"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)


def test_web_full_rest_and_ws_lifecycle(tmp_path: Path) -> None:
    repo = tmp_path / "demo_repo"
    config_dir = tmp_path / "penna_cfg"
    config_dir.mkdir()
    _init_git_repo(repo)

    app = create_app(initial_workdir=repo, config_dir=config_dir)

    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        # 1. Health & SPA root
        health = client.get("/api/health")
        assert health.status_code == 200
        assert health.json()["ok"] is True

        root = client.get("/")
        assert root.status_code == 200
        assert "Penna" in root.text

        # 2. Projects list + add second project
        projs = client.get("/api/projects").json()["projects"]
        assert len(projs) == 1
        pid = projs[0]["id"]
        assert projs[0]["isGit"] is True

        repo2 = tmp_path / "second_proj"
        repo2.mkdir()
        added = client.post("/api/projects", json={"path": str(repo2), "name": "Second"})
        assert added.status_code == 201
        pid2 = added.json()["project"]["id"]
        assert client.delete(f"/api/projects/{pid2}").status_code == 200

        # 3. Sessions CRUD & patch
        created = client.post(f"/api/projects/{pid}/sessions")
        assert created.status_code == 201
        sid = created.json()["sessionId"]

        detail = client.get(f"/api/projects/{pid}/sessions/{sid}")
        assert detail.status_code == 200
        assert detail.json()["mode"] in ("default", "acceptEdits", "auto", "plan")

        patched = client.patch(f"/api/projects/{pid}/sessions/{sid}", json={"mode": "plan"})
        assert patched.status_code == 200
        assert patched.json()["mode"] == "plan"

        # 4. File explorer CRUD + CAS conflict + Git Diff + Sandboxed Preview + .env block
        listing = client.get(f"/api/projects/{pid}/files/tree").json()
        names = [e["name"] for e in listing["entries"]]
        assert "README.md" in names

        readme = client.get(f"/api/projects/{pid}/files/read?path=README.md").json()
        sha = readme["sha256"]

        # Stale SHA triggers 409 Conflict
        conflict = client.put(
            f"/api/projects/{pid}/files/write",
            json={"path": "README.md", "content": "# Updated\n", "expectedSha256": "0" * 64},
        )
        assert conflict.status_code == 409

        # Valid SHA succeeds and shows in Git Diff
        written = client.put(
            f"/api/projects/{pid}/files/write",
            json={"path": "README.md", "content": "# Updated Repo\n", "expectedSha256": sha},
        )
        assert written.status_code == 200

        diff = client.get(f"/api/projects/{pid}/git/diff").json()
        assert diff["isGit"] is True
        assert "Updated Repo" in diff["diff"]

        # Create, rename, delete file
        assert client.post(f"/api/projects/{pid}/files/create", json={"path": "notes.txt", "kind": "file"}).status_code in (200, 201)
        assert client.post(f"/api/projects/{pid}/files/rename", json={"from": "notes.txt", "to": "notes2.txt"}).status_code == 200
        assert client.delete(f"/api/projects/{pid}/files/delete?path=notes2.txt").status_code == 200

        # Sandboxed HTML preview sets strict CSP; .env is strictly 403
        preview_ok = client.get(f"/api/projects/{pid}/preview/demo.html")
        assert preview_ok.status_code == 200
        csp = preview_ok.headers.get("content-security-policy", "")
        assert "connect-src 'none'" in csp
        assert preview_ok.headers.get("x-content-type-options") == "nosniff"

        preview_env = client.get(f"/api/projects/{pid}/preview/.env")
        assert preview_env.status_code == 403

        # 5. Settings, Models CRUD, Constants CRUD, Memory CRUD, Plugins, Rewind, Subagents
        settings_res = client.get(f"/api/settings?projectId={pid}")
        assert settings_res.status_code == 200
        assert "config" in settings_res.json()
        assert "constants" in settings_res.json()

        # Upsert & delete project-scoped model node (blocked while untrusted, active once trusted)
        up = client.post(
            "/api/models/nodes",
            json={
                "name": "test-local",
                "provider": "openai",
                "baseUrl": "http://127.0.0.1:9999/v1",
                "model": "qwen-test",
                "scope": "project",
                "projectId": pid,
            },
        )
        assert up.status_code == 200
        # Untrusted workspace must block project-scoped baseUrl override
        settings_restricted = client.get(f"/api/settings?projectId={pid}").json()
        assert not any(n["name"] == "test-local" for n in settings_restricted["nodes"])

        # After trusting the workspace, the project-scoped node becomes active
        trust_ok = client.post(f"/api/projects/{pid}/trust", json={"decision": "remember"})
        assert trust_ok.status_code == 200
        assert trust_ok.json()["trust"]["status"] == "trusted"
        settings_after = client.get(f"/api/settings?projectId={pid}").json()
        assert any(n["name"] == "test-local" for n in settings_after["nodes"])

        rm_node = client.delete(f"/api/models/nodes/test-local?scope=project&projectId={pid}")
        assert rm_node.status_code == 200

        # Memory CRUD + verify + rehash
        mem = client.get(f"/api/projects/{pid}/memory")
        assert mem.status_code == 200
        w_mem = client.put(
            f"/api/projects/{pid}/memory/entry",
            json={
                "rel": "topic_a.md",
                "content": "---\nname: topic_a\ndescription: demo\ntype: project\n---\nHello memory\n",
            },
        )
        assert w_mem.status_code == 200
        assert client.post(f"/api/projects/{pid}/memory/rehash").status_code == 200
        v_mem = client.post(f"/api/projects/{pid}/memory/verify").json()
        assert v_mem["ok"] is True
        assert client.delete(f"/api/projects/{pid}/memory/entry?rel=topic_a.md").status_code == 200

        # Plugins, Rewind, Subagents endpoints
        assert client.get(f"/api/projects/{pid}/plugins").status_code == 200
        rw = client.get(f"/api/projects/{pid}/sessions/{sid}/rewind")
        assert rw.status_code == 200
        assert rw.json()["isGit"] is True
        sa = client.get(f"/api/projects/{pid}/sessions/{sid}/subagents")
        assert sa.status_code == 200

        # 6. WebSocket running_snapshot + ping/pong
        with client.websocket_connect(
            "/ws",
            headers={"Host": "127.0.0.1:8765", "Origin": "http://127.0.0.1:8765"},
        ) as ws:
            snap = ws.receive_json()
            assert snap["type"] == "running_snapshot"
            assert isinstance(snap["runningSessions"], list)
            ws.send_json({"type": "ping"})
            pong = ws.receive_json()
            assert pong["type"] == "pong"

        # 7. Delete session
        assert client.delete(f"/api/projects/{pid}/sessions/{sid}").status_code == 200


def test_web_browse_dirs_and_workspace_trust_lifecycle(tmp_path: Path) -> None:
    workspace = tmp_path / "risky_repo"
    config_dir = tmp_path / "penna_cfg"
    config_dir.mkdir()
    _init_git_repo(workspace)

    # Add a sibling subdir to verify browse-dirs entries + isGit/hasPenna flags
    plain_dir = tmp_path / "plain_dir"
    plain_dir.mkdir()
    penna_dir = workspace / ".penna"
    penna_dir.mkdir()
    (penna_dir / "settings.json").write_text(
        '{"permissions": {"allow": ["Bash(pytest *)"]}}',
        encoding="utf-8",
    )

    app = create_app(initial_workdir=workspace, config_dir=config_dir)

    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        # 1. Directory browser lists parent folder with Git + .penna flags
        default_browse = client.get("/api/system/browse-dirs")
        assert default_browse.status_code == 200
        assert isinstance(default_browse.json()["quickAccess"], list)

        parent_browse = client.get(
            "/api/system/browse-dirs", params={"path": str(tmp_path)}
        )
        assert parent_browse.status_code == 200
        entries_by_name = {e["name"]: e for e in parent_browse.json()["entries"]}
        assert entries_by_name["risky_repo"]["isGit"] is True
        assert entries_by_name["risky_repo"]["hasPenna"] is True
        assert entries_by_name["plain_dir"]["isGit"] is False
        assert entries_by_name["plain_dir"]["hasPenna"] is False

        # 2. Risky project starts in restricted mode
        projects = client.get("/api/projects").json()["projects"]
        pid = projects[0]["id"]
        trust = projects[0]["trust"]
        assert trust["status"] == "restricted"
        assert trust["restricted"] is True
        assert trust["hasRisks"] is True
        assert len(trust["risks"]) >= 1

        # GET /trust matches
        trust_get = client.get(f"/api/projects/{pid}/trust")
        assert trust_get.status_code == 200
        assert trust_get.json()["trust"]["status"] == "restricted"

        # 3. Session trust allows current session without writing trust.json
        sess_res = client.post(
            f"/api/projects/{pid}/trust", json={"decision": "session"}
        )
        assert sess_res.status_code == 200
        assert sess_res.json()["trust"]["status"] == "session"
        assert sess_res.json()["trust"]["restricted"] is False
        assert not (config_dir / "trust.json").exists()

        # 4. Re-restrict
        restrict_res = client.post(
            f"/api/projects/{pid}/trust", json={"decision": "restrict"}
        )
        assert restrict_res.status_code == 200
        assert restrict_res.json()["trust"]["status"] == "restricted"
        assert restrict_res.json()["trust"]["restricted"] is True

        # 5. Remember persists to trust.json (shared with Penna TUI)
        remember_res = client.post(
            f"/api/projects/{pid}/trust", json={"decision": "remember"}
        )
        assert remember_res.status_code == 200
        assert remember_res.json()["trust"]["status"] == "trusted"
        assert remember_res.json()["trust"]["restricted"] is False
        assert (config_dir / "trust.json").exists()

        # 6. Revoke returns workspace to restricted mode
        revoke_res = client.post(
            f"/api/projects/{pid}/trust", json={"decision": "revoke"}
        )
        assert revoke_res.status_code == 200
        assert revoke_res.json()["trust"]["status"] == "restricted"
        assert revoke_res.json()["trust"]["restricted"] is True


def test_manage_route_malformed_json_returns_400(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    config_dir = tmp_path / "cfg"
    config_dir.mkdir()
    app = create_app(initial_workdir=repo, config_dir=config_dir)
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        res = client.put(
            "/api/settings/config",
            content=b"{not valid json",
            headers={"content-type": "application/json"},
        )
        assert res.status_code == 400
        assert res.json() == {"error": "Invalid JSON request body."}

