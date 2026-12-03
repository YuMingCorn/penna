"""執行紀錄：哪些記憶被挑進上下文（memory_selected）、哪些 Skill 被載入（skill_loaded）。

只看公開行為：跑 query() / dispatch() / amain()，再從對話存檔與 trace 的 events.jsonl 讀回事件。
"""

from __future__ import annotations

import io
import json
from pathlib import Path

import pytest
from rich.console import Console

from agent_harness.cli.app import run_once
from agent_harness.cli.commands import dispatch
from agent_harness.cli.render import Renderer
from agent_harness.context.project import ProjectContext
from agent_harness.context.session import Session
from agent_harness.model.pool import ModelPool
from agent_harness.permission.engine import PermissionEngine
from agent_harness.runtime import events as ev
from agent_harness.runtime.loop import AgentContext, query
from agent_harness.runtime.trace import traces_dir

from .fake import FakeModel, call, text
from .test_commands import make_app
from .test_cov_cli_commands import isolated_env
from .test_skill_command import BODY, _single_shot, _skill

DEPLOY = ("deploy", "how to deploy the api server to staging", "deploy, staging", "run make deploy-staging")
BILLING = ("billing", "invoice and refund rules", "billing", "refunds need approval")


def _memory(work: Path, slug: str, description: str, tags: str, body: str, always_load: bool = False) -> Path:
    d = work / ".agent" / "memory"
    d.mkdir(parents=True, exist_ok=True)
    meta = f"always_load: true\n" if always_load else ""
    path = d / f"{slug}.md"
    path.write_text(f"---\nname: {slug}\ndescription: {description}\ntags: [{tags}]\n{meta}---\n\n{body}\n",
                    encoding="utf-8")
    return path


def _dirs(tmp_path: Path) -> tuple[Path, Path]:
    work, home = tmp_path / "work", tmp_path / "home"
    work.mkdir()
    home.mkdir()
    return work, home


def _agent(work: Path, home: Path, model: FakeModel, *, pool: bool = False) -> tuple[AgentContext, Session]:
    ctx = AgentContext(workdir=work, model=model, permissions=PermissionEngine(work, mode="default"),
                       model_pool=ModelPool.single(model) if pool else None)
    ctx.use_project(ProjectContext.load(work, home))
    return ctx, Session.create(work)


async def _run(ctx: AgentContext, session: Session, prompt: str) -> list[ev.Event]:
    return [e async for e in query(prompt, ctx=ctx, session=session)]


def _session_events(session: Session, type_: str) -> list[dict]:
    rows = [json.loads(x) for x in session.path.read_text(encoding="utf-8").splitlines()]
    return [r["event"] for r in rows if r.get("kind") == "event" and r["event"]["type"] == type_]


def _trace_rows(workdir: Path, session_id: str) -> list[dict]:
    path = traces_dir(workdir / ".agent") / session_id.split(".")[0] / "events.jsonl"
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines()]


def _types(rows: list[dict]) -> list[str]:
    return [r["type"] for r in rows]


def _same_file(recorded: str, expected: Path) -> bool:
    return Path(recorded).resolve() == expected.resolve()


# ---- memory_selected ----------------------------------------------------------------

@pytest.mark.asyncio
async def test_selected_memories_are_recorded_in_session_file_and_trace(tmp_path):
    work, home = _dirs(tmp_path)
    deploy_md = _memory(work, *DEPLOY)
    _memory(work, *BILLING)
    ctx, s = _agent(work, home, FakeModel(text("ok")))

    events = await _run(ctx, s, "how do I deploy the api server?")

    [selected] = [e for e in events if isinstance(e, ev.MemorySelected)]
    assert [m["slug"] for m in selected.memories] == ["deploy"]
    assert (selected.candidates, selected.method) == (2, "keyword")           # 沒有模型池：只用關鍵字評分
    for row in (*_session_events(s, "memory_selected"), *[r for r in _trace_rows(work, s.id)
                                                          if r["type"] == "memory_selected"]):
        [mem] = row["memories"]
        assert {k: mem[k] for k in ("scope", "slug", "name")} == {"scope": "project", "slug": "deploy",
                                                                 "name": "deploy"}
        assert _same_file(mem["path"], deploy_md)
        assert (row["candidates"], row["method"], row["agent"]) == (2, "keyword", "lead")
    assert len(_session_events(s, "memory_selected")) == 1
    types = _types(_trace_rows(work, s.id))
    assert types.count("memory_selected") == 1
    # 挑選發生在請求開始之後、第一次呼叫模型之前：事後能對上「模型看到了哪些記憶」
    assert types.index("request") < types.index("memory_selected") < types.index("model_call")


@pytest.mark.asyncio
@pytest.mark.parametrize("reply, prompt, method, slugs", [
    ('["billing"]', "zebra crossing", "model", ["billing"]),                     # 模型挑的，關鍵字完全對不上
    ('["deploy"]', "zebra crossing", "model", ["deploy"]),
    ("no idea, sorry", "how do I deploy the api server?", "keyword", ["deploy"]),   # 模型回覆無效：退回關鍵字也算 keyword
])
async def test_method_says_whether_the_model_or_keywords_picked(tmp_path, reply, prompt, method, slugs):
    work, home = _dirs(tmp_path)
    _memory(work, *DEPLOY)
    _memory(work, *BILLING)
    ctx, s = _agent(work, home, FakeModel(text(reply), text("ok")), pool=True)

    events = await _run(ctx, s, prompt)

    [selected] = [e for e in events if isinstance(e, ev.MemorySelected)]
    assert [m["slug"] for m in selected.memories] == slugs and selected.method == method
    [row] = _session_events(s, "memory_selected")
    assert row["method"] == method and [m["slug"] for m in row["memories"]] == slugs


@pytest.mark.asyncio
async def test_model_failure_counts_as_keyword(tmp_path):
    class Down:
        name = "down"

        async def stream(self, messages, tools):
            raise RuntimeError("model down")
            yield  # pragma: no cover

    work, home = _dirs(tmp_path)
    _memory(work, *DEPLOY)
    model = FakeModel(text("ok"))
    ctx, s = _agent(work, home, model)
    ctx.model_pool = ModelPool.single(Down())

    events = await _run(ctx, s, "how do I deploy the api server?")

    [selected] = [e for e in events if isinstance(e, ev.MemorySelected)]
    assert [m["slug"] for m in selected.memories] == ["deploy"] and selected.method == "keyword"


@pytest.mark.asyncio
async def test_only_always_load_memories_are_recorded_as_always_load(tmp_path):
    work, home = _dirs(tmp_path)
    _memory(work, "house-rules", "rules for every task", "rules", "always answer in 繁體中文", always_load=True)
    ctx, s = _agent(work, home, FakeModel(text("ok")))

    events = await _run(ctx, s, "zebra crossing")

    [selected] = [e for e in events if isinstance(e, ev.MemorySelected)]
    assert [m["slug"] for m in selected.memories] == ["house-rules"]
    assert (selected.candidates, selected.method) == (1, "always_load")


@pytest.mark.asyncio
@pytest.mark.parametrize("memories", [[DEPLOY, BILLING], []], ids=["no match", "no memories"])
async def test_no_memory_selected_event_when_nothing_was_picked(tmp_path, memories):
    work, home = _dirs(tmp_path)
    for slug, description, tags, body in memories:
        _memory(work, slug, description, tags, body)
    ctx, s = _agent(work, home, FakeModel(text("ok")))

    events = await _run(ctx, s, "zebra crossing")

    assert not [e for e in events if isinstance(e, ev.MemorySelected)]
    assert _session_events(s, "memory_selected") == []
    assert "memory_selected" not in _types(_trace_rows(work, s.id))


# ---- skill_loaded -------------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("layer, source", [("work", "project"), ("home", "personal")])
async def test_skill_tool_records_the_skill_that_was_loaded(tmp_path, layer, source):
    work, home = _dirs(tmp_path)
    md = _skill({"work": work, "home": home}[layer], "release", "發版流程", BODY)
    ctx, s = _agent(work, home, FakeModel(call("Skill", {"name": "release"}), text("done")))

    events = await _run(ctx, s, "ship it")

    [loaded] = [e for e in events if isinstance(e, ev.SkillLoaded)]
    assert (loaded.name, loaded.source, loaded.via, loaded.agent) == ("release", source, "tool", "lead")
    assert _same_file(loaded.path, md)
    [row] = _session_events(s, "skill_loaded")
    assert (row["name"], row["source"], row["via"]) == ("release", source, "tool") and _same_file(row["path"], md)
    trace = _trace_rows(work, s.id)
    [traced] = [r for r in trace if r["type"] == "skill_loaded"]
    assert (traced["name"], traced["source"], traced["via"]) == ("release", source, "tool")
    assert _same_file(traced["path"], md)
    assert _types(trace).index("skill_loaded") < _types(trace).index("tool_result")   # 載入發生在這次工具呼叫之內


@pytest.mark.asyncio
async def test_unknown_skill_records_nothing(tmp_path):
    work, home = _dirs(tmp_path)
    _skill(work, "release", "發版流程", BODY)
    ctx, s = _agent(work, home, FakeModel(call("Skill", {"name": "nope"}), text("done")))

    events = await _run(ctx, s, "ship it")

    [result] = [e for e in events if isinstance(e, ev.ToolResult)]
    assert result.is_error
    assert not [e for e in events if isinstance(e, ev.SkillLoaded)]
    assert _session_events(s, "skill_loaded") == []
    assert "skill_loaded" not in _types(_trace_rows(work, s.id))


@pytest.mark.asyncio
async def test_slash_command_records_the_skill_before_the_request(tmp_path):
    work, home = _dirs(tmp_path)
    md = _skill(work, "release", "發版流程", BODY)
    app, _ = make_app(work, FakeModel(text("好")))
    app.ctx.use_project(ProjectContext.load(work, home))
    app.session = Session.create(work)

    res = await dispatch("/release 1.2.0", app)
    assert res.run_prompt
    await run_once(res.run_prompt, app.ctx, app.session, app.renderer, None)

    [row] = _session_events(app.session, "skill_loaded")
    assert (row["name"], row["source"], row["via"]) == ("release", "project", "slash")
    assert _same_file(row["path"], md)
    trace = _trace_rows(work, app.session.id)
    [traced] = [r for r in trace if r["type"] == "skill_loaded"]
    assert traced["via"] == "slash" and traced["name"] == "release"
    assert _types(trace).index("skill_loaded") < _types(trace).index("request")        # 事件在請求開始前寫入


@pytest.mark.asyncio
async def test_single_shot_slash_prompt_records_the_skill(isolated_env):
    work = isolated_env
    md = _skill(work, "release", "發版流程", BODY)

    code, session = await _single_shot(work, "/release 1.2.0")

    assert code == 0
    [row] = _session_events(session, "skill_loaded")
    assert (row["name"], row["via"]) == ("release", "slash") and _same_file(row["path"], md)
    assert [r["via"] for r in _trace_rows(work, session.id) if r["type"] == "skill_loaded"] == ["slash"]


# ---- 其他消費者 ---------------------------------------------------------------------

def test_renderer_ignores_the_run_record_events():
    buf = io.StringIO()
    renderer = Renderer(Console(file=buf, force_terminal=False, width=100))
    renderer.handle(ev.MemorySelected(memories=[{"scope": "project", "slug": "a", "name": "a", "path": "a.md"}],
                                      candidates=3, method="model"))
    renderer.handle(ev.SkillLoaded(name="release", source="project", path="SKILL.md", via="tool"))
    assert buf.getvalue() == ""
