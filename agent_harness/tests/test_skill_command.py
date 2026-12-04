"""/<skill 名稱> 直接載入 skill：內文以使用者訊息進入對話，清工具輸出那層壓縮清不到它。
home、workdir 都用 tmp_path，不碰真正的家目錄。"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from agent_harness.cli.app import amain, run_once
from agent_harness.cli.commands import dispatch
from agent_harness.context.compact import CLEARED, CompactionConfig
from agent_harness.context.project import ProjectContext
from agent_harness.context.session import Session, sessions_dir

from .fake import FakeModel, call, text
from .interrupt_helpers import assert_valid_history, gated_tool
from .test_commands import make_app, out
from .test_cov_cli_commands import _sse, _start_stub, isolated_env  # noqa: F811

pytestmark = pytest.mark.asyncio

BODY = "BODY-MARK：每次發版都要在 RELEASES.md 寫一行"


def _skill(layer_root: Path, folder: str, desc: str, body: str, name: str | None = None) -> Path:
    d = layer_root / ".agent" / "skills" / folder
    d.mkdir(parents=True, exist_ok=True)
    md = d / "SKILL.md"
    md.write_text(f"---\nname: {name or folder}\ndescription: {desc}\n---\n\n{body}", encoding="utf-8")
    return md


@pytest.fixture
def dirs(tmp_path):
    home, work = (tmp_path / "home").resolve(), (tmp_path / "work").resolve()
    home.mkdir()
    work.mkdir()
    return home, work


def _app_for(home: Path, work: Path, model: FakeModel | None = None):
    app, console = make_app(work, model)
    app.ctx.use_project(ProjectContext.load(work, home))
    return app, console


def _usage_lines(root: Path) -> list[dict]:
    p = root / ".agent" / "skill-usage.jsonl"
    if not p.is_file():
        return []
    return [json.loads(ln) for ln in p.read_text(encoding="utf-8").splitlines() if ln.strip()]


def _user_texts(messages: list[dict]) -> list[str]:
    return [m.get("content") or "" for m in messages if m.get("role") == "user"]


async def test_slash_name_runs_a_request_whose_user_message_holds_the_skill(dirs):
    home, work = dirs
    md = _skill(work, "release", "發版流程", BODY)
    model = FakeModel(text("好"))
    app, console = _app_for(home, work, model)
    res = await dispatch("/release 1.2.0", app)
    assert "未知指令" not in out(console)
    assert res.run_prompt and not res.exit
    done = await run_once(res.run_prompt, app.ctx, app.session, app.renderer, None)
    assert done is not None and done.stop_reason == "end_turn"
    sent = model.requests[0][-1]
    assert sent["role"] == "user"
    assert BODY in sent["content"] and "1.2.0" in sent["content"]
    # 與 Skill 工具同樣附上所在目錄，skill 裡的相對路徑才解讀得對
    assert f"Base directory for this skill: {md.parent}" in sent["content"]


async def test_slash_loaded_body_survives_tool_output_clearing(dirs):
    home, work = dirs
    _skill(work, "release", "發版流程", BODY)
    model = FakeModel(call("Big", {}, "c1"), call("Big", {}, "c2"), call("Big", {}, "c3"), text("完成"))
    app, _ = _app_for(home, work, model)
    app.ctx.tools.add(gated_tool("Big", result="x" * 500, read_only=True))
    app.ctx.compaction = CompactionConfig(clear_at=10, summarize_at=10**9, keep_tool_results=1)
    res = await dispatch("/release", app)
    await run_once(res.run_prompt, app.ctx, app.session, app.renderer, None)
    last = model.requests[-1]
    assert any(m.get("role") == "tool" and m.get("content") == CLEARED for m in last), "清除層沒有跑到"
    assert any(BODY in t for t in _user_texts(last))
    assert_valid_history(app.session.messages)


async def test_body_loaded_by_the_skill_tool_also_survives_tool_output_clearing(dirs):
    """模型自己用 Skill 工具載入時，內文是工具輸出；清除層不清 Skill 與 AskUser 的結果（其他工具輸出照清）。"""
    home, work = dirs
    _skill(work, "release", "發版流程", BODY)
    model = FakeModel(call("Skill", {"name": "release"}, "s1"), call("Big", {}, "c1"), call("Big", {}, "c2"),
                      text("完成"))
    app, _ = _app_for(home, work, model)
    app.ctx.tools.add(gated_tool("Big", result="x" * 500, read_only=True))
    app.ctx.compaction = CompactionConfig(clear_at=10, summarize_at=10**9, keep_tool_results=1)
    await run_once("做發版", app.ctx, app.session, app.renderer, None)
    last = model.requests[-1]
    assert any(m.get("role") == "tool" and m.get("content") == CLEARED for m in last), "清除層沒有跑到"
    assert any(m.get("role") == "tool" and BODY in (m.get("content") or "") for m in last)
    assert_valid_history(app.session.messages)


async def test_builtin_command_wins_over_a_skill_with_the_same_name(dirs):
    home, work = dirs
    _skill(work, "help", "和內建指令同名", BODY)
    app, console = _app_for(home, work)
    res = await dispatch("/help", app)
    assert not res.run_prompt
    assert "/exit" in out(console)
    assert _usage_lines(work) == []


async def test_unknown_name_is_still_an_unknown_command(dirs):
    home, work = dirs
    _skill(work, "release", "發版流程", BODY)
    app, console = _app_for(home, work)
    res = await dispatch("/nope 參數", app)
    assert not res.run_prompt
    assert "未知指令" in out(console)
    assert _usage_lines(work) == []


async def test_slash_load_is_recorded_in_its_own_layer(dirs):
    home, work = dirs
    _skill(home, "mine", "個人的", "a")
    _skill(work, "ours", "專案的", "b")
    app, _ = _app_for(home, work)
    await dispatch("/mine", app)
    await dispatch("/ours", app)
    assert [(u["name"], u["via"]) for u in _usage_lines(home)] == [("mine", "slash")]
    assert [(u["name"], u["via"]) for u in _usage_lines(work)] == [("ours", "slash")]


async def test_project_skill_still_overrides_personal_for_the_slash_command(dirs):
    home, work = dirs
    _skill(home, "release", "個人版", "PERSONAL-BODY")
    _skill(work, "release", "專案版", "PROJECT-BODY")
    app, _ = _app_for(home, work)
    res = await dispatch("/release", app)
    assert "PROJECT-BODY" in res.run_prompt and "PERSONAL-BODY" not in res.run_prompt


async def test_name_is_matched_without_case_when_only_one_skill_fits(dirs):
    home, work = dirs
    _skill(work, "dbm", "資料庫遷移", "DB-BODY", name="DB-Migrate")
    app, _ = _app_for(home, work)
    res = await dispatch("/db-migrate", app)
    assert "DB-BODY" in res.run_prompt


@pytest.mark.parametrize("line", ["/release\t1.2.0", "/release\n1.2.0 第二行", "/release  1.2.0"])
async def test_any_whitespace_after_the_name_loads_the_skill(dirs, line):
    home, work = dirs
    _skill(work, "release", "發版流程", BODY)
    app, console = _app_for(home, work)
    res = await dispatch(line, app)
    assert "未知指令" not in out(console)
    assert res.run_prompt and BODY in res.run_prompt and "1.2.0" in res.run_prompt


async def _single_shot(work: Path, prompt: str) -> tuple[int, Session]:
    routes = {("GET", "/v1/models"): (200, {"data": [{"id": "m"}]}),
              ("POST", "/v1/chat/completions"): (200, _sse("好"))}
    server, url, _hits = await _start_stub(routes)
    try:
        code = await amain(["-p", prompt, "--workdir", str(work), "--base-url", url, "--model", "m", "--trust"])
    finally:
        server.close()
        await server.wait_closed()
    files = sorted(sessions_dir(work).glob("*.jsonl"))
    assert len(files) == 1
    return code, Session.load(work, files[0].stem)


async def test_single_shot_prompt_starting_with_a_skill_name_loads_the_skill(isolated_env):
    work = isolated_env
    _skill(work, "release", "發版流程", BODY)
    code, session = await _single_shot(work, "/release 1.2.0")
    assert code == 0
    first = _user_texts(session.messages)[0]
    assert BODY in first and "1.2.0" in first
    assert_valid_history(session.messages)
    assert [(u["name"], u["via"]) for u in _usage_lines(work)] == [("release", "slash")]


async def test_single_shot_in_restricted_mode_still_loads_the_project_skill(isolated_env, monkeypatch):
    """沒信任、專案帶 command hook：受限模式只略過 hook、MCP 與端點設定；skill 只是文字，照常載入，giga 照常回答。"""
    work = isolated_env
    monkeypatch.delenv("AGENT_TRUST", raising=False)
    _skill(work, "release", "發版流程", BODY)
    (work / ".agent" / "settings.json").write_text(json.dumps({"hooks": {"SessionStart": [
        {"hooks": [{"type": "command", "command": "echo hi"}]}]}}), encoding="utf-8")
    routes = {("GET", "/v1/models"): (200, {"data": [{"id": "m"}]}),
              ("POST", "/v1/chat/completions"): (200, _sse("好"))}
    server, url, hits = await _start_stub(routes)
    try:
        code = await amain(["-p", "/release 1.2.0", "--workdir", str(work), "--base-url", url, "--model", "m"])
    finally:
        server.close()
        await server.wait_closed()
    assert code == 0
    assert any("chat/completions" in str(h) for h in hits)
    assert [(u["name"], u["via"]) for u in _usage_lines(work)] == [("release", "slash")]


async def test_single_shot_keeps_other_slash_text_unchanged(isolated_env):
    work = isolated_env
    _skill(work, "help", "和內建指令同名", BODY)
    code, session = await _single_shot(work, "/nope 原樣交給模型")
    assert code == 0 and _user_texts(session.messages)[0] == "/nope 原樣交給模型"
    for f in sessions_dir(work).glob("*.jsonl"):
        f.unlink()
    code, session = await _single_shot(work, "/help")
    assert code == 0 and _user_texts(session.messages)[0] == "/help"
    assert _usage_lines(work) == []
