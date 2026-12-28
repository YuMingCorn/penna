"""Tests for Zero-Project Fallback when launching Penna Web from Home or filesystem root."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
import uvicorn
from starlette.testclient import TestClient

from penna.web.cli_entry import run_web_cli
from penna.web.projects import ProjectRegistry, is_forbidden_project_root
from penna.web.server import create_app


def _filesystem_root(path: Path) -> Path:
    return Path(path.anchor).resolve()


def _forbidden_dirs(tmp_path: Path) -> list[Path]:
    return [Path.home().resolve(), _filesystem_root(tmp_path)]


def test_is_forbidden_project_root_identifies_home_and_root(tmp_path: Path) -> None:
    assert is_forbidden_project_root(Path.home())
    assert is_forbidden_project_root(_filesystem_root(tmp_path))
    repo = tmp_path / "repo"
    repo.mkdir()
    assert not is_forbidden_project_root(repo)


def test_project_registry_degrades_gracefully_on_forbidden_initial_workdir(tmp_path: Path) -> None:
    for launch_dir in _forbidden_dirs(tmp_path):
        cfg = tmp_path / f"cfg_{'home' if launch_dir == Path.home().resolve() else 'root'}"
        cfg.mkdir()
        registry = ProjectRegistry(launch_dir, config_dir=cfg)
        assert registry.list_projects() == []
        with pytest.raises(ValueError, match="Cannot register root or home directory"):
            registry.ensure_project(launch_dir)


def test_project_registry_preserves_existing_projects_on_forbidden_initial_workdir(tmp_path: Path) -> None:
    cfg = tmp_path / "cfg"
    repo = tmp_path / "my_project"
    cfg.mkdir()
    repo.mkdir()
    seeded = ProjectRegistry(repo, config_dir=cfg)
    assert len(seeded.list_projects()) == 1
    seeded_id = seeded.list_projects()[0].id

    for launch_dir in _forbidden_dirs(tmp_path):
        reloaded = ProjectRegistry(launch_dir, config_dir=cfg)
        projects = reloaded.list_projects()
        assert [p.id for p in projects] == [seeded_id]
        assert projects[0].path == str(repo.resolve())


@pytest.mark.parametrize("kind", ["home", "root"])
def test_create_app_zero_project_empty_registry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
) -> None:
    launch_dir = Path.home().resolve() if kind == "home" else _filesystem_root(tmp_path)
    cfg = tmp_path / f"penna_cfg_{kind}"
    cfg.mkdir()
    monkeypatch.setenv("PENNA_HOME", str(cfg))

    app = create_app(initial_workdir=launch_dir, config_dir=cfg)
    manager = app.state.manager
    assert manager.initial_workdir is None
    assert manager.registry.list_projects() == []

    # Shared pool lazy init and reload work cleanly in user-only mode
    pool = manager.get_shared_pool()
    assert pool is not None
    reloaded_pool = asyncio.run(manager.reload_shared_pool())
    assert reloaded_pool is pool
    assert manager.registry.list_projects() == []

    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        health = client.get("/api/health")
        assert health.status_code == 200
        assert health.json()["projectsCount"] == 0

        projects = client.get("/api/projects")
        assert projects.status_code == 200
        assert projects.json()["projects"] == []

        # Direct API add_project still rejects home/root
        add_bad = client.post("/api/projects", json={"path": str(launch_dir)})
        assert add_bad.status_code == 400
        assert "root or home" in add_bad.json()["error"].lower()

        # Quick Access must not leak forbidden launch_dir as "目前工作區"
        browse = client.get("/api/system/browse-dirs")
        assert browse.status_code == 200
        quick_labels = [item["label"] for item in browse.json()["quickAccess"]]
        assert "目前工作區" not in quick_labels

        # Settings view returns empty workdir and user-scoped controls
        settings_res = client.get("/api/settings")
        assert settings_res.status_code == 200
        settings_body = settings_res.json()
        assert settings_body["workdir"] == ""
        assert "config" in settings_body
        assert "constants" in settings_body

        # Project/local scopes rejected cleanly without an active project
        bad_cfg = client.put(
            "/api/settings/config",
            json={"key": "language", "value": "en", "scope": "project"},
        )
        assert bad_cfg.status_code == 400
        bad_cfg_del = client.delete("/api/settings/config/language?scope=local")
        assert bad_cfg_del.status_code == 400
        bad_node = client.post(
            "/api/models/nodes",
            json={
                "name": "proj-node",
                "provider": "openai",
                "baseUrl": "http://127.0.0.1:9999/v1",
                "model": "test",
                "scope": "project",
            },
        )
        assert bad_node.status_code == 400
        bad_node_del = client.delete("/api/models/nodes/proj-node?scope=project")
        assert bad_node_del.status_code == 400
        bad_route = client.put(
            "/api/models/routes",
            json={"role": "lead", "nodeName": "proj-node", "scope": "local"},
        )
        assert bad_route.status_code == 400

        # User-scoped settings & model node CRUD work cleanly without a project
        ok_cfg = client.put(
            "/api/settings/config",
            json={"key": "language", "value": "en", "scope": "user"},
        )
        assert ok_cfg.status_code == 200
        saved_settings = json.loads((cfg / "settings.json").read_text(encoding="utf-8"))
        assert saved_settings["config"]["language"] == "en"

        ok_cfg_del = client.delete("/api/settings/config/language?scope=user")
        assert ok_cfg_del.status_code == 200

        ok_node = client.post(
            "/api/models/nodes",
            json={
                "name": "user-zero-node",
                "provider": "openai",
                "baseUrl": "http://127.0.0.1:9999/v1",
                "model": "qwen-zero",
                "scope": "user",
            },
        )
        assert ok_node.status_code == 200
        assert ok_node.json()["node"]["scope"] == "user"

        ok_route = client.put(
            "/api/models/routes",
            json={"role": "lead", "nodeName": "user-zero-node", "scope": "user"},
        )
        assert ok_route.status_code == 200

        ok_rename = client.post(
            "/api/models/nodes",
            json={
                "oldName": "user-zero-node",
                "name": "user-zero-node-v2",
                "provider": "openai",
                "baseUrl": "http://127.0.0.1:9999/v1",
                "model": "qwen-zero",
                "scope": "user",
            },
        )
        assert ok_rename.status_code == 200
        assert ok_rename.json()["node"]["name"] == "user-zero-node-v2"

        ok_del_node = client.delete("/api/models/nodes/user-zero-node-v2")
        assert ok_del_node.status_code == 200
        assert ok_del_node.json()["deletedFrom"] == "user"

        # Project-scoped memory/plugins routes return 404 for unknown project
        assert client.get("/api/projects/missing/memory").status_code == 404
        assert client.get("/api/projects/missing/plugins").status_code == 404


@pytest.mark.parametrize("kind", ["home", "root"])
def test_create_app_forbidden_launch_loads_existing_projects(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
) -> None:
    launch_dir = Path.home().resolve() if kind == "home" else _filesystem_root(tmp_path)
    cfg = tmp_path / f"penna_cfg_existing_{kind}"
    repo = tmp_path / f"existing_repo_{kind}"
    cfg.mkdir()
    repo.mkdir()
    monkeypatch.setenv("PENNA_HOME", str(cfg))

    ProjectRegistry(repo, config_dir=cfg)
    app = create_app(initial_workdir=launch_dir, config_dir=cfg)
    manager = app.state.manager
    assert manager.initial_workdir is None

    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        health = client.get("/api/health")
        assert health.status_code == 200
        assert health.json()["projectsCount"] == 1

        projects = client.get("/api/projects").json()["projects"]
        assert len(projects) == 1
        assert projects[0]["path"] == str(repo.resolve())

        # Quick Access still omits forbidden launch dir
        browse = client.get("/api/system/browse-dirs")
        assert browse.status_code == 200
        assert "目前工作區" not in [item["label"] for item in browse.json()["quickAccess"]]

        # Fallback settings/pool resolves to existing registered project, not home/root
        settings_res = client.get("/api/settings")
        assert settings_res.status_code == 200
        assert settings_res.json()["workdir"] == str(repo.resolve())

        # Still rejects adding home/root explicitly
        assert client.post("/api/projects", json={"path": str(launch_dir)}).status_code == 400


def test_run_web_cli_banner_for_zero_project_existing_and_normal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cfg = tmp_path / "cli_cfg"
    cfg.mkdir()
    monkeypatch.setenv("PENNA_HOME", str(cfg))
    monkeypatch.setattr(uvicorn.Server, "run", lambda _self: None)

    home = Path.home().resolve()
    root = _filesystem_root(tmp_path)

    # 1. Empty registry from home -> zero-project banner
    rc = run_web_cli(["--workdir", str(home), "--no-browser", "--port", "8791"])
    assert rc == 0
    out_home_empty = capsys.readouterr().out
    assert "zero-project mode" in out_home_empty
    assert "pick a project folder in the browser" in out_home_empty

    # 2. Empty registry from root -> zero-project banner
    rc = run_web_cli(["--workdir", str(root), "--no-browser", "--port", "8792"])
    assert rc == 0
    out_root_empty = capsys.readouterr().out
    assert "zero-project mode" in out_root_empty

    # 3. Existing saved project from home -> degraded notice with saved count
    repo = tmp_path / "saved_proj"
    repo.mkdir()
    ProjectRegistry(repo, config_dir=cfg)
    rc = run_web_cli(["--workdir", str(home), "--no-browser", "--port", "8793"])
    assert rc == 0
    out_home_saved = capsys.readouterr().out
    assert "not registered" in out_home_saved
    assert "1 saved project(s)" in out_home_saved

    # 4. Normal project launch -> standard banner
    rc = run_web_cli(["--workdir", str(repo), "--no-browser", "--port", "8794"])
    assert rc == 0
    out_normal = capsys.readouterr().out
    assert f"(project: {repo.resolve()})" in out_normal


def test_run_web_cli_uses_websockets_sansio_without_deprecation_warning(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import warnings

    cfg = tmp_path / "ws_cfg"
    cfg.mkdir()
    repo = tmp_path / "ws_proj"
    repo.mkdir()
    monkeypatch.setenv("PENNA_HOME", str(cfg))

    captured: list[uvicorn.Config] = []

    def _capture(self: uvicorn.Server) -> None:
        captured.append(self.config)

    monkeypatch.setattr(uvicorn.Server, "run", _capture)

    rc = run_web_cli(["--workdir", str(repo), "--no-browser", "--port", "8795"])
    assert rc == 0
    assert len(captured) == 1
    config = captured[0]
    assert config.ws == "websockets-sansio"
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        config.load()
    dep_warnings = [w for w in caught if issubclass(w.category, DeprecationWarning)]
    assert dep_warnings == []
