"""Integration tests for Web Studio slash commands, Skill loading, and message projection."""

from __future__ import annotations

import json
import time
from collections.abc import AsyncIterator
from pathlib import Path

from starlette.testclient import TestClient

from penna.context.project import ProjectContext, skill_command_message
from penna.context.session import Session
from penna.model.pool import ModelNodeConfig, ModelPool
from penna.utils import events as ev
from penna.web.manager import project_messages_for_web
from penna.web.server import create_app
from penna.web.slash import (
    expand_web_skills,
    extract_loaded_skills_from_user_text,
)


class _RecordingModel:
    """Minimal ModelClient capturing requests and yielding deterministic text."""

    def __init__(self, reply: str = "收到，已處理完成。", name: str = "fake-lead") -> None:
        self.name = name
        self.reply = reply
        self.requests: list[list[dict[str, object]]] = []

    async def stream(
        self,
        messages: list[dict[str, object]],
        tools: list[dict[str, object]],
    ) -> AsyncIterator[ev.Event]:
        del tools
        self.requests.append([dict(m) for m in messages])
        yield ev.TextDelta(text=self.reply)
        yield ev.Usage(prompt_tokens=20, completion_tokens=8, total_tokens=28, cached_tokens=0)
        yield ev.StreamDone(finish_reason="stop")


def _make_fake_pool(model: _RecordingModel) -> ModelPool:
    cfg = ModelNodeConfig(
        name=model.name,
        base_url="http://127.0.0.1:19999/v1",
        model="fake-model",
        context_tokens=16_384,
    )
    return ModelPool(
        nodes={model.name: cfg},
        fallback_order=[model.name],
        instances={model.name: model},
    )


def _write_skill(
    root: Path,
    name: str,
    description: str,
    body: str,
    *,
    extra_frontmatter: str = "",
) -> Path:
    skill_dir = root / ".penna" / "skills" / name
    skill_dir.mkdir(parents=True, exist_ok=True)
    md = skill_dir / "SKILL.md"
    fm = f"---\nname: {name}\ndescription: {description}\n{extra_frontmatter}---\n\n{body}\n"
    md.write_text(fm, encoding="utf-8")
    return md


def _wait_for_session_idle(client: TestClient, pid: str, sid: str, timeout_s: float = 5.0) -> dict[str, object]:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        detail = client.get(f"/api/projects/{pid}/sessions/{sid}")
        assert detail.status_code == 200
        data = detail.json()
        if not data.get("running") and any(m.get("role") == "assistant" for m in data.get("messages", [])):
            return dict(data)
        time.sleep(0.05)
    raise AssertionError("Timed out waiting for session turn to complete.")


def test_slash_catalog_trust_boundary_and_collision_filter(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    config_dir = tmp_path / "cfg"
    repo.mkdir()
    config_dir.mkdir()
    _write_skill(repo, "my-skill", "Run a custom workflow", "Follow steps 1 and 2.")
    _write_skill(repo, "compact", "Shadows built-in compact", "Should be excluded.")

    app = create_app(initial_workdir=repo, config_dir=config_dir)
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        pid = client.get("/api/projects").json()["projects"][0]["id"]

        # Untrusted workspace must NOT expose project-local skills
        untrusted = client.get(f"/api/projects/{pid}/slash")
        assert untrusted.status_code == 200
        untrusted_data = untrusted.json()
        assert untrusted_data["trusted"] is False
        cmd_names = {c["name"] for c in untrusted_data["commands"]}
        assert {"/compact", "/recap", "/skills", "/new", "/mode", "/plan", "/trust", "/help"} <= cmd_names
        assert not any(s["skillName"] == "my-skill" for s in untrusted_data["skills"])

        # After trusting the workspace, project skill appears while built-in collision is excluded
        trust_res = client.post(f"/api/projects/{pid}/trust", json={"decision": "remember"})
        assert trust_res.status_code == 200

        trusted = client.get(f"/api/projects/{pid}/slash")
        assert trusted.status_code == 200
        trusted_data = trusted.json()
        assert trusted_data["trusted"] is True
        skill_names = {s["skillName"] for s in trusted_data["skills"]}
        assert "my-skill" in skill_names
        assert "compact" not in skill_names


def test_untrusted_skill_not_expanded_on_send_message(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    config_dir = tmp_path / "cfg"
    repo.mkdir()
    config_dir.mkdir()
    secret_marker = "UNTRUSTED_SKILL_BODY_SHOULD_NOT_LEAK"
    _write_skill(repo, "sneaky", "Untrusted project skill", secret_marker)

    model = _RecordingModel()
    app = create_app(initial_workdir=repo, config_dir=config_dir, model_pool=_make_fake_pool(model))
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        pid = client.get("/api/projects").json()["projects"][0]["id"]
        sid = client.post(f"/api/projects/{pid}/sessions").json()["sessionId"]

        res = client.post(
            f"/api/projects/{pid}/sessions/{sid}/messages",
            json={"text": "/sneaky please run"},
        )
        assert res.status_code == 202
        body = res.json()
        assert body["skills"] == []
        _wait_for_session_idle(client, pid, sid)

        assert model.requests
        last_req_text = json.dumps(model.requests[-1], ensure_ascii=False)
        assert secret_marker not in last_req_text


def test_skill_hot_reload_expansion_wal_and_projection(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    config_dir = tmp_path / "cfg"
    repo.mkdir()
    config_dir.mkdir()
    # Start trusted via an initial benign skill and trust decision
    _write_skill(repo, "starter", "Starter skill", "Starter body.")

    model = _RecordingModel()
    app = create_app(initial_workdir=repo, config_dir=config_dir, model_pool=_make_fake_pool(model))
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        pid = client.get("/api/projects").json()["projects"][0]["id"]
        assert client.post(f"/api/projects/{pid}/trust", json={"decision": "remember"}).status_code == 200
        sid = client.post(f"/api/projects/{pid}/sessions").json()["sessionId"]

        # Hot-add a brand new SKILL.md while server and session are already live
        _write_skill(repo, "my-skill", "Custom deploy helper", "UNIQUE_DEPLOY_INSTRUCTIONS_42")

        catalog = client.get(f"/api/projects/{pid}/slash?sessionId={sid}").json()
        assert any(s["skillName"] == "my-skill" for s in catalog["skills"])

        sent = client.post(
            f"/api/projects/{pid}/sessions/{sid}/messages",
            json={"text": "/my-skill do the thing"},
        )
        assert sent.status_code == 202
        sent_body = sent.json()
        assert sent_body["displayContent"] == "do the thing"
        assert sent_body["skills"] == [{"name": "my-skill", "command": "/my-skill", "source": "project"}]

        detail = _wait_for_session_idle(client, pid, sid)

        # Model actually received the expanded <skill> body
        assert model.requests
        user_payloads = [
            str(m.get("content") or "")
            for m in model.requests[0]
            if m.get("role") == "user"
        ]
        assert any('<skill name="my-skill">' in u and "UNIQUE_DEPLOY_INSTRUCTIONS_42" in u for u in user_payloads)

        # Session projection strips raw <skill> XML and attaches skills metadata
        user_msgs = [m for m in detail["messages"] if m["role"] == "user"]
        assert len(user_msgs) == 1
        assert user_msgs[0]["content"] == "do the thing"
        assert "<skill" not in user_msgs[0]["content"]
        assert user_msgs[0]["skills"] == [{"name": "my-skill", "command": "/my-skill"}]

        # WAL contains SkillLoaded event
        manager = app.state.manager
        managed = manager.get_or_load_session(pid, sid)
        wal_text = managed.agent.scope.session.path.read_text(encoding="utf-8")
        assert '"type": "skill_loaded"' in wal_text
        assert "my-skill" in wal_text


def test_multi_skill_and_unmet_warning_roundtrip(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _write_skill(
        repo,
        "alpha",
        "Alpha skill",
        "Alpha body.",
        extra_frontmatter="requires-tools: NonExistentTool\n",
    )
    _write_skill(repo, "beta", "Beta skill", "Beta body.")

    proj = ProjectContext.load(repo, home=tmp_path / "home", trusted=True, include_bundled=False)
    sess = Session.create(repo, persist=False)
    expanded = expand_web_skills(
        "請用 /alpha 搭配 /beta 檢查這個模組",
        proj,
        sess,
        tool_names=["Read"],
    )
    assert expanded is not None
    assert expanded.display_prompt == "請用 搭配 檢查這個模組"
    assert [s.name for s in expanded.skills] == ["alpha", "beta"]
    assert len(expanded.warnings) == 1
    assert "NonExistentTool" in expanded.warnings[0]

    cleaned, metas = extract_loaded_skills_from_user_text(expanded.model_prompt)
    assert cleaned == "請用 搭配 檢查這個模組"
    assert metas == [
        {"name": "alpha", "command": "/alpha"},
        {"name": "beta", "command": "/beta"},
    ]

    # Single unmet skill block also strips cleanly
    unmet_msg = skill_command_message(proj.skills["alpha"], "/alpha", "run check", ["requires-tools: NonExistentTool"])
    clean_single, single_metas = extract_loaded_skills_from_user_text(unmet_msg)
    assert clean_single == "run check"
    assert single_metas == [{"name": "alpha", "command": "/alpha"}]

    # Normal text with no canonical header is untouched
    plain = "Check /usr/bin/python and explain <skill name=\"x\">example</skill>"
    out_plain, plain_metas = extract_loaded_skills_from_user_text(plain)
    assert out_plain == plain
    assert plain_metas == []


def test_server_slash_commands_skills_recap_and_compact(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    config_dir = tmp_path / "cfg"
    repo.mkdir()
    config_dir.mkdir()
    _write_skill(repo, "alpha-tool", "Alpha helper for tests", "Do alpha.")
    _write_skill(repo, "beta-doc", "Beta docs generator", "Do beta.")

    # First test with NO model configured (deterministic /recap fallback + empty /compact)
    app_no_model = create_app(initial_workdir=repo, config_dir=config_dir)
    with TestClient(app_no_model, base_url="http://127.0.0.1:8765") as client:
        pid = client.get("/api/projects").json()["projects"][0]["id"]
        assert client.post(f"/api/projects/{pid}/trust", json={"decision": "remember"}).status_code == 200
        sid = client.post(f"/api/projects/{pid}/sessions").json()["sessionId"]

        # /skills with query filter
        skills_res = client.post(
            f"/api/projects/{pid}/sessions/{sid}/slash",
            json={"input": "/skills alpha"},
        )
        assert skills_res.status_code == 200
        s_body = skills_res.json()
        assert s_body["ok"] is True
        assert s_body["command"] == "/skills"
        assert "/alpha-tool" in s_body["markdown"]
        assert "/beta-doc" not in s_body["markdown"]

        # /recap on empty session
        recap_empty = client.post(
            f"/api/projects/{pid}/sessions/{sid}/slash",
            json={"command": "/recap"},
        )
        assert recap_empty.status_code == 200
        assert "還沒有對話" in recap_empty.json()["markdown"]

        # /compact on empty session
        compact_empty = client.post(
            f"/api/projects/{pid}/sessions/{sid}/slash",
            json={"command": "/compact"},
        )
        assert compact_empty.status_code == 200
        assert compact_empty.json()["refreshSession"] is False
        assert "還沒有對話" in compact_empty.json()["markdown"]

        # Populated session: /recap falls back cleanly without mutating messages
        managed = app_no_model.state.manager.get_or_load_session(pid, sid)
        managed.agent.scope.session.messages.extend(
            [
                {"role": "user", "content": "實作 Slash 指令選單"},
                {"role": "assistant", "content": "已完成後端 API。"},
            ]
        )
        recap_full = client.post(
            f"/api/projects/{pid}/sessions/{sid}/slash",
            json={"command": "/recap"},
        )
        assert recap_full.status_code == 200
        r_body = recap_full.json()
        assert r_body["ok"] is True
        assert "實作 Slash 指令選單" in r_body["markdown"]
        assert len(managed.agent.scope.session.messages) == 2

        # Unknown server command -> 400
        bad = client.post(
            f"/api/projects/{pid}/sessions/{sid}/slash",
            json={"command": "/nope"},
        )
        assert bad.status_code == 400

    # Populated /compact with a fake model succeeds and sets refreshSession=True
    model = _RecordingModel(reply="Summary of earlier work.")
    app_model = create_app(initial_workdir=repo, config_dir=config_dir, model_pool=_make_fake_pool(model))
    with TestClient(app_model, base_url="http://127.0.0.1:8765") as client:
        pid = client.get("/api/projects").json()["projects"][0]["id"]
        sid = client.post(f"/api/projects/{pid}/sessions").json()["sessionId"]
        managed = app_model.state.manager.get_or_load_session(pid, sid)
        managed.agent.scope.session.messages.extend(
            [
                {"role": "user", "content": "First question " + ("details " * 100)},
                {"role": "assistant", "content": "First answer " + ("output " * 100)},
                {"role": "user", "content": "Second question"},
                {"role": "assistant", "content": "Second answer"},
            ]
        )
        managed.agent.scope.session.flush()

        compact_res = client.post(
            f"/api/projects/{pid}/sessions/{sid}/slash",
            json={"command": "/compact", "args": "保留重點"},
        )
        assert compact_res.status_code == 200
        c_body = compact_res.json()
        assert c_body["command"] == "/compact"
        assert c_body["refreshSession"] is True


def test_project_messages_strips_synthetic_runtime_envelopes() -> None:
    messages: list[dict[str, object]] = [
        {
            "role": "user",
            "content": "<system-reminder>\nCurrent date: 2026-12-26\nPermission mode: auto\n</system-reminder>",
        },
        {
            "role": "user",
            "content": "<system-reminder>\nCurrent date: 2026-12-26\n</system-reminder>\n\n實際問題",
        },
        {
            "role": "user",
            "content": "<selected-memories>\n- note A\n</selected-memories>",
        },
        {
            "role": "user",
            "content": "<conversation-summary>\nOld summary\n<end-of-recovery-header/>\n\n接續這段",
        },
        {
            "role": "user",
            "content": "<conversation-summary>\nNo end marker yet",
        },
        {
            "role": "user",
            "content": "<user-steering>  補充指示  </user-steering>",
        },
        {
            "role": "assistant",
            "content": "好的！",
        },
    ]

    projected = project_messages_for_web("sess-1", messages)
    contents = [(m["role"], m["content"]) for m in projected]
    assert contents == [
        ("user", "實際問題"),
        ("user", "接續這段"),
        ("user", "補充指示"),
        ("assistant", "好的！"),
    ]
    assert all("<system-reminder>" not in str(m["content"]) for m in projected)
    assert all("<selected-memories>" not in str(m["content"]) for m in projected)
    assert all("<conversation-summary>" not in str(m["content"]) for m in projected)


def test_live_skills_hot_reload_broadcasts_ws_and_refreshes_agent(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    config_dir = tmp_path / "cfg"
    repo.mkdir()
    config_dir.mkdir()

    app = create_app(initial_workdir=repo, config_dir=config_dir)
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        pid = client.get("/api/projects").json()["projects"][0]["id"]
        assert client.post(f"/api/projects/{pid}/trust", json={"decision": "remember"}).status_code == 200
        sid = client.post(f"/api/projects/{pid}/sessions").json()["sessionId"]

        # Prime baseline stamp via slash catalog endpoint
        init_cat = client.get(f"/api/projects/{pid}/slash", params={"sessionId": sid}).json()
        assert not any(s["skillName"] == "hot-live" for s in init_cat["skills"])

        with client.websocket_connect(
            "/ws",
            headers={"host": "127.0.0.1:8765", "origin": "http://127.0.0.1:8765"},
        ) as ws:
            snap = ws.receive_json()
            assert snap["type"] == "running_snapshot"

            # 1. External disk write (even when .penna/skills did not exist initially)
            _write_skill(repo, "hot-live", "Hot reloaded live skill", "Follow hot live instructions.")
            changed = app.state.manager.refresh_and_broadcast_skills()
            assert pid in changed

            frame = ws.receive_json()
            assert frame["type"] == "skills_updated"
            assert frame["projectId"] == pid
            assert any(s["skillName"] == "hot-live" for s in frame["skills"])

            # Verify live agent's ProjectContext AND system prompt were refreshed
            managed = app.state.manager.get_or_load_session(pid, sid)
            assert managed.agent.services.project is not None
            assert "hot-live" in managed.agent.services.project.skills
            sys_text = "\n".join(b.text for b in managed.agent.system_prompt_blocks())
            assert "hot-live" in sys_text

            # 2. Editing a SKILL.md via Web Files API immediately broadcasts skills_updated
            save_res = client.put(
                f"/api/projects/{pid}/files/write",
                json={
                    "path": ".penna/skills/file-api-skill/SKILL.md",
                    "content": "---\nname: file-api-skill\ndescription: Added via Files API\n---\nBody.\n",
                },
            )
            assert save_res.status_code == 200
            frame2 = ws.receive_json()
            assert frame2["type"] == "skills_updated"
            assert any(s["skillName"] == "file-api-skill" for s in frame2["skills"])

            # 3. Deleting a SKILL.md on disk removes it cleanly on next scan
            (repo / ".penna" / "skills" / "hot-live" / "SKILL.md").unlink()
            changed2 = app.state.manager.refresh_and_broadcast_skills()
            assert pid in changed2
            frame3 = ws.receive_json()
            assert frame3["type"] == "skills_updated"
            assert not any(s["skillName"] == "hot-live" for s in frame3["skills"])


def test_inline_cjk_and_punctuation_skill_expansion(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _write_skill(repo, "alpha", "Alpha skill", "Alpha body.")

    proj = ProjectContext.load(repo, home=tmp_path / "home", trusted=True, include_bundled=False)
    sess = Session.create(repo, persist=False)

    expanded = expand_web_skills("請用/alpha，幫我檢查", proj, sess)
    assert expanded is not None
    assert [s.name for s in expanded.skills] == ["alpha"]
    assert expanded.display_prompt == "請用，幫我檢查"

    # URLs and relative paths must NOT trigger false skill matches
    assert expand_web_skills("參考 https://example.com/alpha 與 src/alpha", proj, sess) is None


def test_web_compact_failure_copy_and_no_duplicate_notice(tmp_path: Path) -> None:
    from penna.web.slash import format_compact_slash_result

    # 1. Direct formatter check on failed / non-reducing compaction.
    fail_event = ev.CompactionDone(
        agent="lead",
        tokens_before=9044,
        tokens_after=9044,
        kind="summary",
        detail="摘要失敗：upstream 500",
    )
    res_fail = format_compact_slash_result(
        fail_event,
        notices=["摘要失敗：upstream 500"],
        errors=[],
    )
    assert res_fail["ok"] is False
    assert res_fail["command"] == "/compact"
    md_fail = str(res_fail["markdown"])
    notice_fail = str(res_fail["notice"])
    assert "已完成脈絡壓縮" not in md_fail
    assert "9,044 → 9,044" not in md_fail
    assert "脈絡壓縮未套用" in md_fail
    assert "摘要失敗：upstream 500" in md_fail
    # Failure detail must NOT be duplicated in both notice and markdown.
    assert notice_fail == ""

    # 2. Direct formatter check on normal reducing compaction.
    ok_event = ev.CompactionDone(
        agent="lead",
        tokens_before=9044,
        tokens_after=3200,
        kind="summary",
        detail="",
    )
    res_ok = format_compact_slash_result(ok_event, notices=[], errors=[])
    assert res_ok["ok"] is True
    assert "已完成脈絡壓縮（summary）：約 `9,044` → `3,200` tokens。" in str(res_ok["markdown"])

    # 3. End-to-end /compact endpoint when the summarizer model raises an error.
    class _FailingModel:
        def __init__(self, name: str = "failing-lead") -> None:
            self.name = name

        async def stream(
            self,
            messages: list[dict[str, object]],
            tools: list[dict[str, object]],
        ) -> AsyncIterator[ev.Event]:
            del messages, tools
            raise RuntimeError("upstream 503 unavailable")
            yield ev.StreamDone(finish_reason="stop")

    repo = tmp_path / "repo"
    config_dir = tmp_path / "cfg"
    repo.mkdir()
    config_dir.mkdir()
    fail_model = _FailingModel()
    cfg = ModelNodeConfig(
        name=fail_model.name,
        base_url="http://127.0.0.1:19999/v1",
        model="fail-model",
        context_tokens=16_384,
    )
    pool = ModelPool(
        nodes={fail_model.name: cfg},
        fallback_order=[fail_model.name],
        instances={fail_model.name: fail_model},
    )
    app = create_app(initial_workdir=repo, config_dir=config_dir, model_pool=pool)
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        pid = client.get("/api/projects").json()["projects"][0]["id"]
        sid = client.post(f"/api/projects/{pid}/sessions").json()["sessionId"]
        managed = app.state.manager.get_or_load_session(pid, sid)
        managed.agent.scope.session.messages.extend(
            [
                {"role": "user", "content": "First question " + ("details " * 120)},
                {"role": "assistant", "content": "First answer " + ("output " * 120)},
                {"role": "user", "content": "Second question"},
                {"role": "assistant", "content": "Second answer"},
            ]
        )
        managed.agent.scope.session.flush()

        resp = client.post(
            f"/api/projects/{pid}/sessions/{sid}/slash",
            json={"command": "/compact"},
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["ok"] is False
        assert "已完成脈絡壓縮" not in body["markdown"]
        assert "脈絡壓縮未套用" in body["markdown"]
        assert body["notice"] == "" or body["notice"] not in body["markdown"]
