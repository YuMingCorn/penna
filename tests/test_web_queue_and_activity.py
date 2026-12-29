"""Behavioral tests for Web PermissionClassifier wiring, Turn Queue, Background Jobs, and Tasks."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from pathlib import Path
from typing import Any

import pytest
from starlette.testclient import TestClient

from penna.model.classifier import PermissionClassifier
from penna.permission.engine import (
    CLASSIFIER_DISABLED_JUDGES_REASON,
    CLASSIFIER_UNAVAILABLE_ROUTE_REASON,
)
from penna.utils import events as ev
from penna.web.manager import SessionManager
from penna.web.server import create_app
from penna.web.turns import broadcast_runtime_event


class _GateModel:
    """Fake model whose first call pauses on a threading-safe gate and records prompts."""

    name = "gate-fake"
    base_url = "http://127.0.0.1:8080/v1"

    def __init__(self, gate: asyncio.Event | None = None) -> None:
        self.gate = gate
        self.seen_prompts: list[str] = []
        self.started_first = asyncio.Event()
        self.calls = 0

    async def stream(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]):
        _ = tools
        self.calls += 1
        user_msgs = [m.get("content", "") for m in messages if m.get("role") == "user"]
        prompt_text = str(user_msgs[-1]) if user_msgs else ""
        self.seen_prompts.append(prompt_text)
        if self.calls == 1 and self.gate is not None:
            self.started_first.set()
            await self.gate.wait()
        yield ev.TextDelta(text=f"reply:{prompt_text}")


def _write_config(config_dir: Path, *, llm_judges_enabled: bool = True, with_model: bool = True) -> None:
    config_dir.mkdir(parents=True, exist_ok=True)
    payload: dict[str, Any] = {
        "config": {"llm_judges_enabled": llm_judges_enabled, "classifier_timeout": 12.5},
    }
    if with_model:
        payload["models"] = {
            "nodes": {
                "local-fake": {
                    "provider": "openai",
                    "base_url": "http://127.0.0.1:19999/v1",
                    "model": "fake-qwen",
                }
            },
            "routing": {"lead": "local-fake", "classifier": "local-fake"},
        }
    (config_dir / "settings.json").write_text(json.dumps(payload), encoding="utf-8")


def _setup_app(tmp_path: Path, *, llm_judges_enabled: bool = True, with_model: bool = True) -> tuple[Path, Path]:
    repo = tmp_path / "repo"
    repo.mkdir(parents=True, exist_ok=True)
    (repo / "README.md").write_text("# Demo\n", encoding="utf-8")
    cfg_dir = tmp_path / "cfg"
    _write_config(cfg_dir, llm_judges_enabled=llm_judges_enabled, with_model=with_model)
    return repo, cfg_dir


def test_web_classifier_wiring_enabled_and_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. Enabled with configured model node -> PermissionClassifier wired.
    repo1, cfg1 = _setup_app(tmp_path / "enabled", llm_judges_enabled=True, with_model=True)
    monkeypatch.setenv("PENNA_HOME", str(cfg1))
    monkeypatch.setenv("AGENT_CLASSIFIER_TIMEOUT", "12.5")
    app1 = create_app(initial_workdir=repo1, config_dir=cfg1)
    with TestClient(app1, base_url="http://127.0.0.1:8765") as client:
        mgr: SessionManager = app1.state.manager
        pid = client.get("/api/projects").json()["projects"][0]["id"]
        sid = client.post(f"/api/projects/{pid}/sessions").json()["sessionId"]
        managed = mgr.get_or_load_session(pid, sid)
        perms = managed.agent.services.permissions
        assert perms is not None
        assert isinstance(perms.classifier, PermissionClassifier)
        assert perms.classifier.timeout == 12.5
        assert perms.classifier_disabled_reason == ""

    # 2. llm_judges_enabled=False -> fail-closed with explicit reason.
    repo2, cfg2 = _setup_app(tmp_path / "disabled", llm_judges_enabled=False, with_model=True)
    monkeypatch.setenv("PENNA_HOME", str(cfg2))
    app2 = create_app(initial_workdir=repo2, config_dir=cfg2)
    with TestClient(app2, base_url="http://127.0.0.1:8765") as client:
        mgr2: SessionManager = app2.state.manager
        pid2 = client.get("/api/projects").json()["projects"][0]["id"]
        sid2 = client.post(f"/api/projects/{pid2}/sessions").json()["sessionId"]
        managed2 = mgr2.get_or_load_session(pid2, sid2)
        perms2 = managed2.agent.services.permissions
        assert perms2 is not None
        assert perms2.classifier is None
        assert perms2.classifier_disabled_reason == CLASSIFIER_DISABLED_JUDGES_REASON

    # 3. Enabled but no model configured -> fail-closed with explicit reason.
    repo3, cfg3 = _setup_app(tmp_path / "nomodel", llm_judges_enabled=True, with_model=False)
    monkeypatch.setenv("PENNA_HOME", str(cfg3))
    app3 = create_app(initial_workdir=repo3, config_dir=cfg3)
    with TestClient(app3, base_url="http://127.0.0.1:8765") as client:
        mgr3: SessionManager = app3.state.manager
        pid3 = client.get("/api/projects").json()["projects"][0]["id"]
        sid3 = client.post(f"/api/projects/{pid3}/sessions").json()["sessionId"]
        managed3 = mgr3.get_or_load_session(pid3, sid3)
        perms3 = managed3.agent.services.permissions
        assert perms3 is not None
        assert perms3.classifier is None
        assert perms3.classifier_disabled_reason == CLASSIFIER_UNAVAILABLE_ROUTE_REASON


def test_web_turn_queue_fifo_autodrain_and_stop_clears(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, cfg_dir = _setup_app(tmp_path / "queue", llm_judges_enabled=False, with_model=True)
    monkeypatch.setenv("PENNA_HOME", str(cfg_dir))
    app = create_app(initial_workdir=repo, config_dir=cfg_dir)

    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        mgr: SessionManager = app.state.manager
        pid = client.get("/api/projects").json()["projects"][0]["id"]
        sid = client.post(f"/api/projects/{pid}/sessions").json()["sessionId"]
        managed = mgr.get_or_load_session(pid, sid)

        gate = asyncio.Event()
        fake = _GateModel(gate=gate)
        managed.agent.scope.model = fake

        # Open WS to observe queue_updated events.
        with client.websocket_connect(
            "/ws",
            headers={"Host": "127.0.0.1:8765", "Origin": "http://127.0.0.1:8765"},
        ) as ws:
            snap = ws.receive_json()
            assert snap["type"] == "running_snapshot"

            # First turn starts immediately.
            r1 = client.post(
                f"/api/projects/{pid}/sessions/{sid}/messages",
                json={"text": "turn-one", "optimisticId": "opt-1"},
            )
            assert r1.status_code == 202
            assert r1.json()["accepted"] is True

            # Wait briefly until managed.running is True and first call is parked at gate.
            deadline = time.time() + 5.0
            while not (managed.running and fake.calls >= 1):
                assert time.time() < deadline, "first turn never started"
                time.sleep(0.02)

            # Second and third turns sent while running are queued FIFO.
            r2 = client.post(
                f"/api/projects/{pid}/sessions/{sid}/messages",
                json={"text": "turn-two", "optimisticId": "opt-2"},
            )
            assert r2.status_code == 202
            body2 = r2.json()
            assert body2["status"] == "queued"
            assert body2["queuedTurn"]["prompt"] == "turn-two"
            q2_id = body2["queuedTurn"]["id"]
            assert len(body2["queuedTurns"]) == 1

            r3 = client.post(
                f"/api/projects/{pid}/sessions/{sid}/messages",
                json={"text": "turn-three", "optimisticId": "opt-3"},
            )
            assert r3.status_code == 202
            body3 = r3.json()
            assert body3["status"] == "queued"
            q3_id = body3["queuedTurn"]["id"]
            assert [q["prompt"] for q in body3["queuedTurns"]] == ["turn-two", "turn-three"]

            # GET session detail & GET /queue include queued turns.
            detail = client.get(f"/api/projects/{pid}/sessions/{sid}").json()
            assert [q["prompt"] for q in detail["queuedTurns"]] == ["turn-two", "turn-three"]
            qlist = client.get(f"/api/projects/{pid}/sessions/{sid}/queue").json()
            assert [q["id"] for q in qlist["queuedTurns"]] == [q2_id, q3_id]

            # Remove unknown id returns 404; remove turn-three leaves turn-two queued.
            assert client.delete(f"/api/projects/{pid}/sessions/{sid}/queue/does-not-exist").status_code == 404
            del_r = client.delete(f"/api/projects/{pid}/sessions/{sid}/queue/{q3_id}")
            assert del_r.status_code == 200
            assert [q["id"] for q in del_r.json()["queuedTurns"]] == [q2_id]

            # Release gate -> turn-one completes -> turn-two auto-drains and completes.
            assert managed.active_task is not None
            managed.active_task.get_loop().call_soon_threadsafe(gate.set)

            deadline = time.time() + 8.0
            while len(fake.seen_prompts) < 2 or managed.running:
                assert time.time() < deadline, f"expected auto-drain of turn-two; seen={fake.seen_prompts}"
                time.sleep(0.02)

            assert fake.seen_prompts[0].endswith("turn-one")
            assert fake.seen_prompts[1].endswith("turn-two")
            assert client.get(f"/api/projects/{pid}/sessions/{sid}/queue").json()["queuedTurns"] == []

            # Verify WS saw queue_updated.
            seen_queue_events = False
            for _ in range(40):
                try:
                    msg = ws.receive_json()
                except Exception:
                    break
                if msg.get("type") == "queue_updated":
                    seen_queue_events = True
                    break
            assert seen_queue_events

        # Explicit stop clears queued turns and does NOT auto-launch them.
        gate2 = asyncio.Event()
        fake2 = _GateModel(gate=gate2)
        managed.agent.scope.model = fake2
        rs1 = client.post(
            f"/api/projects/{pid}/sessions/{sid}/messages",
            json={"text": "hold-me", "optimisticId": "opt-s1"},
        )
        assert rs1.status_code == 202
        deadline = time.time() + 5.0
        while not (managed.running and fake2.calls >= 1):
            assert time.time() < deadline
            time.sleep(0.02)
        rs2 = client.post(
            f"/api/projects/{pid}/sessions/{sid}/messages",
            json={"text": "never-run", "optimisticId": "opt-s2"},
        )
        assert rs2.status_code == 202
        assert rs2.json()["status"] == "queued"

        stop_res = client.post(f"/api/projects/{pid}/sessions/{sid}/stop")
        assert stop_res.status_code == 200
        assert stop_res.json()["stopped"] is True
        deadline = time.time() + 5.0
        while managed.running:
            assert time.time() < deadline
            time.sleep(0.02)
        assert client.get(f"/api/projects/{pid}/sessions/{sid}/queue").json()["queuedTurns"] == []
        assert "never-run" not in fake2.seen_prompts

        # DELETE /queue clears all queued items cleanly when populated directly.
        fake3 = _GateModel(gate=asyncio.Event())
        managed.agent.scope.model = fake3
        assert client.post(
            f"/api/projects/{pid}/sessions/{sid}/messages",
            json={"text": "base-hold", "optimisticId": "opt-c1"},
        ).status_code == 202
        deadline = time.time() + 5.0
        while not (managed.running and fake3.calls >= 1):
            assert time.time() < deadline
            time.sleep(0.02)
        assert client.post(
            f"/api/projects/{pid}/sessions/{sid}/messages",
            json={"text": "clear-a", "optimisticId": "opt-c2"},
        ).status_code == 202
        cleared = client.delete(f"/api/projects/{pid}/sessions/{sid}/queue")
        assert cleared.status_code == 200
        assert cleared.json()["cleared"] == 1
        assert cleared.json()["queuedTurns"] == []
        client.post(f"/api/projects/{pid}/sessions/{sid}/stop")


def test_web_jobs_tasks_rest_and_ws_events(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, cfg_dir = _setup_app(tmp_path / "activity", llm_judges_enabled=False, with_model=True)
    monkeypatch.setenv("PENNA_HOME", str(cfg_dir))
    app = create_app(initial_workdir=repo, config_dir=cfg_dir)

    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        mgr: SessionManager = app.state.manager
        pid = client.get("/api/projects").json()["projects"][0]["id"]
        sid = client.post(f"/api/projects/{pid}/sessions").json()["sessionId"]
        managed = mgr.get_or_load_session(pid, sid)

        # 1. Background jobs list & stop
        jobs_mgr = managed.agent.services.jobs
        assert jobs_mgr is not None
        py_cmd = f'"{sys.executable}" -c "import sys,time; print(\'job-alive\', flush=True); time.sleep(30)"'

        async def _spawn_job() -> str:
            job = await jobs_mgr.start(py_cmd, repo, "lead", dict(os.environ))
            return job.id

        job_id = asyncio.run(_spawn_job())
        try:
            deadline = time.time() + 5.0
            found_tail = ""
            while time.time() < deadline:
                jobs_resp = client.get(f"/api/projects/{pid}/sessions/{sid}/jobs")
                assert jobs_resp.status_code == 200
                jobs = jobs_resp.json()["jobs"]
                match = next((j for j in jobs if j["id"] == job_id), None)
                assert match is not None
                assert match["command"] == py_cmd
                assert match["pid"] is not None
                assert match["startedAt"] is not None
                found_tail = match["tail"]
                if "job-alive" in found_tail:
                    break
                time.sleep(0.05)

            assert client.post(f"/api/projects/{pid}/sessions/{sid}/jobs/missing/stop").status_code == 404
            stop_resp = client.post(f"/api/projects/{pid}/sessions/{sid}/jobs/{job_id}/stop")
            assert stop_resp.status_code == 200
            assert stop_resp.json()["stopped"] is True
        finally:
            if job_id in jobs_mgr.jobs and not jobs_mgr.jobs[job_id].done:
                jobs_mgr.kill(job_id)

        # 2. Tasks list & WS tasks_updated broadcast
        store = managed.agent.services.tasks
        assert store is not None
        task = store.create("Ship queue panel", "Verify live task broadcast")

        tasks_resp = client.get(f"/api/projects/{pid}/sessions/{sid}/tasks")
        assert tasks_resp.status_code == 200
        tasks_payload = tasks_resp.json()["tasks"]
        assert any(
            t["id"] == task.id
            and t["subject"] == "Ship queue panel"
            and t["status"] == task.status
            and "blockedBy" in t
            and "updatedAt" in t
            for t in tasks_payload
        )

        with client.websocket_connect(
            "/ws",
            headers={"Host": "127.0.0.1:8765", "Origin": "http://127.0.0.1:8765"},
        ) as ws:
            snap = ws.receive_json()
            assert snap["type"] == "running_snapshot"
            broadcast_runtime_event(
                mgr.hub,
                managed,
                ev.TaskChanged(task_id=task.id, subject=task.subject, status=task.status),
            )
            frame = ws.receive_json()
            assert frame["type"] == "tasks_updated"
            assert frame["projectId"] == pid
            assert frame["sessionId"] == sid
            assert frame["taskId"] == task.id
            assert any(t["id"] == task.id for t in frame["tasks"])


def test_web_lead_turn_end_and_stop_preserve_background_subagent_approvals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, cfg_dir = _setup_app(tmp_path / "bg_approval", llm_judges_enabled=False, with_model=True)
    monkeypatch.setenv("PENNA_HOME", str(cfg_dir))
    app = create_app(initial_workdir=repo, config_dir=cfg_dir)

    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        mgr: SessionManager = app.state.manager
        pid = client.get("/api/projects").json()["projects"][0]["id"]
        sid = client.post(f"/api/projects/{pid}/sessions").json()["sessionId"]
        managed = mgr.get_or_load_session(pid, sid)

        # Register a live background subagent approval inside the ASGI event loop.
        bg_future_holder: dict[str, asyncio.Task[object]] = {}

        async def _spawn_bg_approval() -> None:
            bg_future_holder["task"] = asyncio.create_task(
                mgr.approvals.request_approval(
                    project_id=pid,
                    session_id=sid,
                    tool_call_id="bg-tc-1",
                    tool="Bash",
                    args={"command": "echo hi"},
                    reason="bg subagent",
                    suggestion=["Bash(echo *)"],
                    agent_name="worker-1",
                )
            )
            await asyncio.sleep(0.01)

        # Start first turn so managed.active_task lets us grab the server event loop,
        # OR start a gated turn first to schedule bg approval on the same loop as the server.
        gate = asyncio.Event()
        fake_gated = _GateModel(gate=gate)
        managed.agent.scope.model = fake_gated
        r1 = client.post(
            f"/api/projects/{pid}/sessions/{sid}/messages",
            json={"text": "lead-one", "optimisticId": "opt-bg-1"},
        )
        assert r1.status_code == 202
        deadline = time.time() + 5.0
        while not (managed.running and fake_gated.calls >= 1):
            assert time.time() < deadline
            time.sleep(0.02)

        assert managed.active_task is not None
        server_loop = managed.active_task.get_loop()
        asyncio.run_coroutine_threadsafe(_spawn_bg_approval(), server_loop).result(timeout=5.0)
        bg_list = mgr.approvals.list_approvals(sid)
        assert len(bg_list) == 1
        assert bg_list[0]["agentName"] == "worker-1"
        req_id = str(bg_list[0]["requestId"])

        # Lead turn 1 finishes normally -> background subagent approval survives!
        server_loop.call_soon_threadsafe(gate.set)
        deadline = time.time() + 5.0
        while managed.running:
            assert time.time() < deadline
            time.sleep(0.02)
        surviving = mgr.approvals.list_approvals(sid)
        assert [str(item["requestId"]) for item in surviving] == [req_id]

        # Lead turn 2 is explicitly stopped via /stop -> background subagent approval still survives!
        gate2 = asyncio.Event()
        fake_gated2 = _GateModel(gate=gate2)
        managed.agent.scope.model = fake_gated2
        r2 = client.post(
            f"/api/projects/{pid}/sessions/{sid}/messages",
            json={"text": "lead-two", "optimisticId": "opt-bg-2"},
        )
        assert r2.status_code == 202
        deadline = time.time() + 5.0
        while not (managed.running and fake_gated2.calls >= 1):
            assert time.time() < deadline
            time.sleep(0.02)

        stop_res = client.post(f"/api/projects/{pid}/sessions/{sid}/stop")
        assert stop_res.status_code == 200
        assert stop_res.json()["stopped"] is True
        surviving_after_stop = mgr.approvals.list_approvals(sid)
        assert [str(item["requestId"]) for item in surviving_after_stop] == [req_id]

        # Resolve the surviving background approval cleanly.
        ok, resolved_ids = mgr.approvals.resolve_approval(req_id, action="allow_once")
        assert ok is True
        assert resolved_ids == [req_id]
        bg_result = asyncio.run_coroutine_threadsafe(
            asyncio.wait_for(bg_future_holder["task"], timeout=2.0), server_loop
        ).result(timeout=5.0)
        assert getattr(bg_result, "allow", False) is True

