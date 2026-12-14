"""具名子 agent：定義檔的載入與優先順序、Agent 工具的 subagent_type 路由、subagent_start／subagent_stop hook。"""

from __future__ import annotations

import pytest

from penna.runtime.agent_defs import load_agent_defs


def write_agent(root, name, *, desc="does a job", body="You are a careful reviewer.", extra="", fname=None):
    folder = root / "agents"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{fname or name}.md"
    path.write_text(f"---\nname: {name}\ndescription: {desc}\n{extra}---\n{body}\n", encoding="utf-8")
    return path


@pytest.fixture
def dirs(tmp_path):
    work, home = tmp_path / "work", tmp_path / "home"
    (work / ".penna").mkdir(parents=True)
    (home / ".penna").mkdir(parents=True)
    return work, home, work / ".penna", home / ".penna"


# ---- 載入 --------------------------------------------------------------------------

def test_user_and_project_agents_load_and_the_project_one_wins_on_the_same_name(dirs):
    work, home, proj, user = dirs
    write_agent(user, "reviewer", desc="user reviewer", body="user body")
    write_agent(user, "scout", desc="user scout")
    write_agent(proj, "reviewer", desc="project reviewer", body="project body")
    defs = load_agent_defs(work, home)
    assert defs.names() == ["Explore", "General", "Plan", "reviewer", "scout", "Worker"] and not defs.errors
    assert (defs.agents["reviewer"].source, defs.agents["reviewer"].prompt) == ("project", "project body")
    assert defs.agents["scout"].source == "user"
    assert defs.get("REVIEWER") is defs.agents["reviewer"] and defs.get("nope") is None
    assert defs.get("general-purpose") is defs.agents["General"]


def test_every_claude_code_field_is_read_and_tool_lists_accept_commas_yaml_lists_and_parentheses(dirs):
    work, home, proj, _ = dirs
    write_agent(proj, "a", extra="tools: Read, Grep, Bash(git status, git diff)\ndisallowedTools: Write\n"
                                  "model: fast\npermissionMode: plan\nmaxTurns: 7\n")
    write_agent(proj, "b", extra="tools:\n  - Read\n  - Glob\n")
    defs = load_agent_defs(work, home)
    a, b = defs.agents["a"], defs.agents["b"]
    assert not defs.errors
    assert a.tools == ("Read", "Grep", "Bash") and a.disallowed_tools == ("Write",)
    assert (a.model, a.permission_mode, a.max_turns) == ("fast", "plan", 7)
    assert b.tools == ("Read", "Glob") and (b.model, b.permission_mode, b.max_turns) == ("", "", None)


def test_unknown_fields_are_ignored_with_a_warning_but_the_agent_still_loads(dirs):
    work, home, proj, _ = dirs
    path = write_agent(proj, "a", extra="mcpServers:\n  x:\n    command: y\nhooks:\n  Stop: []\nskills: foo\n")
    defs = load_agent_defs(work, home)
    assert "a" in defs.agents
    [warning] = defs.errors
    assert str(path) in warning and all(f in warning for f in ("mcpServers", "hooks", "skills"))


def test_missing_name_or_description_bad_names_and_bad_values_are_reported(dirs):
    work, home, proj, _ = dirs
    folder = proj / "agents"
    folder.mkdir()
    (folder / "noname.md").write_text("---\ndescription: d\n---\nbody\n", encoding="utf-8")
    (folder / "nodesc.md").write_text("---\nname: nodesc\n---\nbody\n", encoding="utf-8")
    (folder / "nofront.md").write_text("just text\n", encoding="utf-8")
    write_agent(proj, "general-purpose", desc="reserved")
    write_agent(proj, "General", desc="reserved upper", fname="reserved_general")
    write_agent(proj, "explore", desc="reserved lower", fname="reserved_explore")
    write_agent(proj, "PLAN", desc="reserved caps", fname="reserved_plan")
    write_agent(proj, "wOrKeR", desc="reserved mixed", fname="reserved_worker")
    write_agent(proj, "bad name!", desc="spaces", fname="badname")
    write_agent(proj, "ok", extra="permissionMode: godmode\nmaxTurns: lots\n")
    defs = load_agent_defs(work, home)
    assert defs.names() == ["Explore", "General", "ok", "Plan", "Worker"]       # 其他的檔案整個略過，內建不受覆寫
    assert all(defs.agents[n].source == "builtin" for n in ("Explore", "General", "Plan", "Worker"))
    assert (defs.agents["ok"].permission_mode, defs.agents["ok"].max_turns) == ("", None)
    text = "\n".join(defs.errors)
    for needle in ("noname.md", "nodesc.md", "nofront.md", "保留名稱", "重新命名",
                   "general-purpose", "reserved_general.md", "reserved_explore.md",
                   "reserved_plan.md", "reserved_worker.md", "badname.md", "permissionMode", "maxTurns"):
        assert needle in text, needle


def test_project_agents_are_skipped_in_an_untrusted_folder_but_user_agents_still_load(dirs):
    work, home, proj, user = dirs
    write_agent(user, "mine")
    write_agent(proj, "theirs")
    defs = load_agent_defs(work, home, trusted=False)
    assert defs.names() == ["Explore", "General", "mine", "Plan", "Worker"]
    assert len(defs.errors) == 1 and "尚未受信任" in defs.errors[0]
    assert load_agent_defs(work, home, trusted=True).names() == ["Explore", "General", "mine", "Plan", "theirs", "Worker"]


def test_a_workdir_that_is_the_home_folder_reads_the_agents_once(tmp_path):
    write_agent(tmp_path / ".penna", "solo")
    defs = load_agent_defs(tmp_path, tmp_path)
    assert defs.names() == ["Explore", "General", "Plan", "solo", "Worker"] and not defs.errors
    assert defs.agents["solo"].source == "user"


def test_no_agents_folder_means_no_agents_and_no_errors(dirs):
    work, home, _, _ = dirs
    defs = load_agent_defs(work, home)
    assert defs.names() == ["Explore", "General", "Plan", "Worker"] and not defs.errors
    assert all(defs.agents[n].source == "builtin" for n in defs.names())
    assert "general-purpose" not in defs.names() and "general-purpose" not in defs.listing()


# ---- Agent 工具：subagent_type ------------------------------------------------------

from penna.context.session import Session
from penna.model.pool import ModelNodeConfig, ModelPool, RoleRouting
from penna.runtime import events as ev
from penna.runtime.agent_defs import AgentDefs
from penna.runtime.loop import query
from penna.runtime.subagent import _child_mode, agent_tool
from penna.tools.base import ToolContext

from .agent_factory import make_agent
from .fake import FakeModel, call, text


def tool_names(tools):
    return {t["function"]["name"] for t in tools}


def agent_setup(tmp_path, model, defs, *, mode="default", model_pool=None, ask_user=None):
    ctx = make_agent(tmp_path, model, mode=mode, model_pool=model_pool, session=Session.create(tmp_path, persist=False),
                     ask_user=ask_user)
    ctx.enable_subagents(defs=defs)
    return ctx


async def run_all(ctx, prompt="go"):
    return [e async for e in query(prompt, ctx)]


def tool_result(ctx) -> str:
    """The Agent tool's result as the lead saw it (the child's own tool messages are in the same session)."""
    msgs = [str(m["content"]) for m in ctx.scope.session.model_messages() if m.get("role") == "tool"]
    return next((m for m in reversed(msgs) if m.lstrip().startswith("[subagent")), "")


@pytest.mark.asyncio
async def test_subagent_type_gives_the_child_the_definition_prompt_and_only_the_allowed_tools(tmp_path, dirs):
    work, home, proj, _ = dirs
    write_agent(proj, "reviewer", desc="reviews diffs", body="Review like a hawk.",
                extra="tools: Read, Grep, Glob\ndisallowedTools: Grep\n")
    defs = load_agent_defs(work, home)
    model = FakeModel(call("Agent", {"description": "rev", "prompt": "look", "subagent_type": "reviewer", "background": False}),
                      text("found nothing"), text("lead done"))
    ctx = agent_setup(tmp_path, model, defs)
    events = await run_all(ctx)
    lead_tools, child_tools = model.tools[0], model.tools[1]
    assert "Agent" in tool_names(lead_tools) and {"Write", "Bash", "Edit"} <= tool_names(lead_tools)
    assert tool_names(child_tools) == {"Read", "Glob"}               # 允許清單 − disallowedTools；Agent 也不在
    system = model.requests[1][0]["content"]
    assert '<agent-definition name="reviewer">' in system and "Review like a hawk." in system
    assert "subagent launched by another agent" in system            # penna 的子 agent 契約照舊保留
    assert "found nothing" in tool_result(ctx) and events[-1].stop_reason == "end_turn"


def test_the_agent_tool_lists_named_agents_and_is_unchanged_without_any(dirs):
    work, home, proj, _ = dirs
    empty = agent_tool(defs=AgentDefs())
    assert "subagent_type" not in empty.parameters["properties"] and "Named agents" not in empty.description
    default_tool = agent_tool()
    assert default_tool.parameters["properties"]["subagent_type"]["enum"] == ["Explore", "General", "Plan", "Worker"]
    assert "general-purpose" not in default_tool.parameters["properties"]["subagent_type"]["enum"]
    assert "Named agents" in default_tool.description and default_tool.description.startswith(empty.description)
    write_agent(proj, "reviewer", desc="reviews diffs")
    write_agent(proj, "scout", desc="finds things\n")
    named = agent_tool(defs=load_agent_defs(work, home))
    prop = named.parameters["properties"]["subagent_type"]
    assert prop["enum"] == ["Explore", "General", "Plan", "reviewer", "scout", "Worker"]
    assert "general-purpose" not in prop["enum"]
    assert "- reviewer: reviews diffs" in named.description and "- scout: finds things" in named.description
    assert named.description.startswith(empty.description)


@pytest.mark.asyncio
async def test_without_subagent_type_the_child_is_the_general_subagent_with_all_tools(tmp_path, dirs):
    work, home, proj, _ = dirs
    write_agent(proj, "reviewer", extra="tools: Read\n")
    model = FakeModel(
        call("Agent", {"description": "d", "prompt": "p", "background": False}),
        text("ok"),
        call("Agent", {"description": "alias", "prompt": "p2", "subagent_type": "general-purpose", "background": False}, "c2"),
        text("ok2"),
        text("done"),
    )
    ctx = agent_setup(tmp_path, model, load_agent_defs(work, home))
    events = await run_all(ctx)
    assert [e.title for e in events if isinstance(e, ev.SubagentSpawned)] == ["General", "General"]
    assert {"Read", "Write", "Bash"} <= tool_names(model.tools[1])
    assert "agent-definition" not in model.requests[1][0]["content"]
    assert {"Read", "Write", "Bash"} <= tool_names(model.tools[3])
    assert "agent-definition" not in model.requests[3][0]["content"]


@pytest.mark.asyncio
async def test_an_unknown_subagent_type_is_a_tool_error_listing_the_names_and_costs_no_subagent_slot(tmp_path, dirs):
    work, home, proj, _ = dirs
    write_agent(proj, "reviewer")
    write_agent(proj, "scout", extra="tools: NoSuchTool, AlsoMissing\n")
    ctx = agent_setup(tmp_path, FakeModel(), load_agent_defs(work, home))
    tctx = ToolContext(workdir=tmp_path, agent_name="lead", jobs=ctx.services.jobs, agent=ctx)
    tool = ctx.scope.tools.get("Agent")
    bad = await tool.run({"description": "x", "prompt": "y", "subagent_type": "ghost"}, tctx)
    assert bad.is_error and "unknown subagent_type 'ghost'" in bad.content and "reviewer, scout" in bad.content
    none = await tool.run({"description": "x", "prompt": "y", "subagent_type": "scout"}, tctx)
    assert none.is_error and "none of the tools listed by agent 'scout' exist" in none.content
    assert ctx.scope.run.subagents_started == 0
    empty = await agent_tool(defs=AgentDefs()).run({"description": "x", "prompt": "y", "subagent_type": "ghost"}, tctx)
    assert empty.is_error and "no named agents are defined" in empty.content
    default_bad = await agent_tool().run({"description": "x", "prompt": "y", "subagent_type": "ghost"}, tctx)
    assert default_bad.is_error and "Explore, General, Plan, Worker" in default_bad.content


@pytest.mark.asyncio
async def test_unknown_tool_names_in_a_definition_are_reported_in_the_note_and_ask_user_leaves_with_its_exclusion(
        tmp_path, dirs):
    work, home, proj, _ = dirs
    write_agent(proj, "reader", extra="tools: Read, Mystery\n")

    async def ask(q):
        return None
    model = FakeModel(call("Agent", {"description": "d", "prompt": "p", "subagent_type": "reader", "background": False}),
                      text("ok"), text("done"))
    ctx = agent_setup(tmp_path, model, load_agent_defs(work, home), ask_user=ask)
    await run_all(ctx)
    assert "Mystery" in tool_result(ctx) and "do not exist" in tool_result(ctx)
    assert "AskUser" not in tool_names(model.tools[1])
    assert "AskUser is not available" in model.requests[1][0]["content"]       # 提示也不說能問


def test_permission_mode_from_the_file_and_from_the_call_the_stricter_wins_and_never_loosens_the_parent(dirs):
    work, home, proj, _ = dirs
    write_agent(proj, "p", extra="permissionMode: plan\n")
    write_agent(proj, "d", extra="permissionMode: dontAsk\n")
    write_agent(proj, "loose", extra="permissionMode: bypassPermissions\n")
    defs = load_agent_defs(work, home)
    p, d, loose = defs.agents["p"], defs.agents["d"], defs.agents["loose"]
    assert _child_mode("default", {}, p)[0] == "plan"                       # 只有檔案給
    assert _child_mode("default", {"permission_mode": "dontAsk"}, p)[0] == "plan"      # 檔案較嚴
    assert _child_mode("default", {"permission_mode": "plan"}, d)[0] == "plan"         # 呼叫較嚴
    assert _child_mode("default", {}, d)[0] == "dontAsk"
    assert _child_mode("default", {}, None)[0] == "default"                 # 沒有定義：行為不變
    assert _child_mode("default", {}, loose)[0] == "default"                # 檔案想放寬：收斂成父 agent 的模式
    mode, note = _child_mode("bypassPermissions", {}, p)
    assert mode == "bypassPermissions" and "ignored" in note               # PARENT_MODE_WINS 的模式照舊
    assert _child_mode("default", {"permission_mode": "godmode"}, p)[0] is None


@pytest.mark.asyncio
async def test_a_plan_mode_in_the_definition_makes_the_child_read_only(tmp_path, dirs):
    work, home, proj, _ = dirs
    write_agent(proj, "planner", extra="permissionMode: plan\n")
    model = FakeModel(call("Agent", {"description": "d", "prompt": "寫檔", "subagent_type": "planner", "background": False}),
                      call("Write", {"file_path": "x.txt", "content": "x"}, "s1"), text("被擋"), text("ok"))
    ctx = agent_setup(tmp_path, model, load_agent_defs(work, home))
    await run_all(ctx)
    assert not (tmp_path / "x.txt").exists()


def two_node_pool(main, edge):
    nodes = {"main": ModelNodeConfig("main", "http://127.0.0.1:8080/v1", model="big"),
             "edge": ModelNodeConfig("edge", "http://127.0.0.1:8081/v1", model="small", tier="fast")}
    return ModelPool(nodes, RoleRouting(lead="main"), instances={"main": main, "edge": edge})


@pytest.mark.asyncio
@pytest.mark.parametrize("model_field, node_arg, runs_on, note", [
    ("edge", None, "edge", ""),                        # 節點名稱
    ("fast", None, "edge", ""),                        # 舊版階層別名（對應 tier2）
    ("tier2", None, "edge", ""),                       # 新版階層名稱
    ("edge", "main", "main", ""),                      # 呼叫明確給的 node 優先
    ("inherit", None, "main", ""),                     # inherit ＝ 預設的子 agent 模型
    ("sonnet", None, "main", "not a model node or tier"),   # 對不上：用預設模型，並說明
    ("", None, "main", ""),
])
async def test_the_definition_model_picks_the_node_unless_the_call_names_one(tmp_path, dirs, model_field, node_arg,
                                                                              runs_on, note):
    work, home, proj, _ = dirs
    write_agent(proj, "w", extra=f"model: {model_field}\n" if model_field else "")
    args = {"description": "d", "prompt": "p", "subagent_type": "w", "background": False,
            **({"node": node_arg} if node_arg else {})}
    main, edge = FakeModel(call("Agent", args), text("lead done")), FakeModel()
    models = {"main": main, "edge": edge}
    models[runs_on].turns.insert(0 if runs_on == "edge" else 1, text("child report"))
    ctx = agent_setup(tmp_path, main, load_agent_defs(work, home), model_pool=two_node_pool(main, edge))
    await run_all(ctx)
    assert len(edge.requests) == (1 if runs_on == "edge" else 0)
    assert len(main.requests) == (2 if runs_on == "edge" else 3)
    assert note in tool_result(ctx)


@pytest.mark.asyncio
async def test_max_turns_in_the_definition_caps_the_child(tmp_path, dirs):
    work, home, proj, _ = dirs
    (tmp_path / "a.txt").write_text("a", encoding="utf-8")
    write_agent(proj, "short", extra="maxTurns: 2\n")
    read = call("Read", {"file_path": str(tmp_path / "a.txt")})
    model = FakeModel(call("Agent", {"description": "d", "prompt": "p", "subagent_type": "short", "background": False}),
                      read, call("Read", {"file_path": str(tmp_path / "a.txt")}, "c2"),
                      call("Read", {"file_path": str(tmp_path / "a.txt")}, "c3"), text("lead done"))
    ctx = agent_setup(tmp_path, model, load_agent_defs(work, home))
    await run_all(ctx)
    assert "finished: max_turns, 2 turns" in tool_result(ctx)


# ---- subagent_start／subagent_stop hook ---------------------------------------------

import asyncio

from .runner_helpers import wait_task


class Routed:
    """依系統提示是否帶子 agent 契約，把請求交給父 agent 或子 agent 的腳本；子 agent 的腳本可以先等 gate。"""
    name = "routed"

    def __init__(self, lead, sub, gate=None):
        self.lead, self.sub, self.gate = lead, sub, gate

    async def stream(self, messages, tools):
        is_sub = "subagent launched by another agent" in str(messages[0]["content"])
        if is_sub and self.gate is not None:
            await self.gate.wait()
        async for e in (self.sub if is_sub else self.lead).stream(messages, tools):
            yield e


def record_hooks(ctx, **matchers):
    seen: list[tuple[str, dict]] = []
    for event in ("subagent_start", "subagent_stop"):
        ctx.services.hooks.add(event, lambda payload, event=event: seen.append((event, payload)),
                               matcher=matchers.get(event, ""), name=f"rec-{event}")
    return seen


@pytest.mark.asyncio
async def test_start_fires_before_the_child_runs_and_stop_after_with_the_named_agent_type(tmp_path, dirs):
    work, home, proj, _ = dirs
    write_agent(proj, "reviewer", desc="reviews diffs")
    model = FakeModel(call("Agent", {"description": "check it", "prompt": "look at x", "subagent_type": "reviewer", "background": False}),
                      text("found nothing"), text("lead done"))
    ctx = agent_setup(tmp_path, model, load_agent_defs(work, home))
    seen: list[tuple[str, dict, int]] = []
    for event in ("subagent_start", "subagent_stop"):
        ctx.services.hooks.add(event, lambda p, event=event: seen.append((event, p, len(model.requests))))
    events = await run_all(ctx)
    assert [(e, n) for e, _, n in seen] == [("subagent_start", 1), ("subagent_stop", 2)]     # 開始時子 agent 還沒送過請求
    start, stop = seen[0][1], seen[1][1]
    assert (start["agent_type"], start["description"], start["prompt"]) == ("reviewer", "check it", "look at x")
    assert (stop["agent_type"], stop["stop_reason"], stop["final_text"]) == ("reviewer", "end_turn", "found nothing")
    assert start["agent_name"] == "lead" and stop["depth"] == 0          # origin 是父 agent
    ran = [e for e in events if isinstance(e, ev.HookRan) and e.event.startswith("subagent_")]
    assert [e.event for e in ran] == ["subagent_start", "subagent_stop"]  # HookRan 事件照其他 hook 的方式送出


@pytest.mark.asyncio
async def test_the_hook_matcher_matches_agent_type_and_an_unnamed_subagent_is_general(tmp_path, dirs):
    work, home, proj, _ = dirs
    write_agent(proj, "reviewer")
    model = FakeModel(
        call("Agent", {"description": "a", "prompt": "p", "background": False}, "c1"),
        text("child 1"),
        call("Agent", {"description": "b", "prompt": "q", "subagent_type": "reviewer", "background": False}, "c2"),
        text("child 2"),
        text("lead done"),
    )
    ctx = agent_setup(tmp_path, model, load_agent_defs(work, home))
    only_reviewer, only_general, legacy_general, others = [], [], [], []
    hooks = ctx.services.hooks
    hooks.add("subagent_start", lambda p: only_reviewer.append(p["agent_type"]), matcher="review.*")
    hooks.add("subagent_start", lambda p: only_general.append(p["agent_type"]), matcher="General")
    hooks.add("subagent_start", lambda p: legacy_general.append(p["agent_type"]), matcher="general-purpose")
    hooks.add("subagent_stop", lambda p: others.append(p["agent_type"]), matcher="nobody")
    await run_all(ctx)
    assert only_reviewer == ["reviewer"]
    assert only_general == ["General"]
    assert legacy_general == ["General"]
    assert others == []


@pytest.mark.asyncio
async def test_a_failing_start_hook_does_not_stop_the_subagent_and_shows_up_as_a_hook_event(tmp_path, dirs):
    work, home, proj, _ = dirs
    model = FakeModel(call("Agent", {"description": "a", "prompt": "p", "background": False}), text("child ok"), text("lead done"))
    ctx = agent_setup(tmp_path, model, load_agent_defs(work, home))
    ctx.services.hooks.add("subagent_start", lambda p: 1 / 0, name="boom")
    events = await run_all(ctx)
    ran = [e for e in events if isinstance(e, ev.HookRan) and e.event == "subagent_start"]
    assert len(ran) == 1 and "ZeroDivisionError" in ran[0].error
    assert "child ok" in tool_result(ctx)


@pytest.mark.asyncio
async def test_background_subagents_fire_both_hooks_and_a_failed_child_still_fires_stop(tmp_path, dirs):
    work, home, proj, _ = dirs
    (tmp_path / "a.txt").write_text("a", encoding="utf-8")
    write_agent(proj, "short", extra="maxTurns: 1\n")
    lead = FakeModel(call("Agent", {"description": "bg", "prompt": "p", "subagent_type": "short", "background": True}),
                     text("lead done"))
    sub = FakeModel(call("Read", {"file_path": str(tmp_path / "a.txt")}))       # 一輪就用完輪數：child 以 max_turns 結束
    ctx = agent_setup(tmp_path, Routed(lead, sub), load_agent_defs(work, home))
    seen = record_hooks(ctx)
    await run_all(ctx)
    rec = await wait_task(ctx.services.background_tasks, "task_1", timeout=5)
    assert rec.state == "failed"
    assert [e for e, _ in seen] == ["subagent_start", "subagent_stop"]
    assert seen[1][1]["agent_type"] == "short" and seen[1][1]["stop_reason"] == "max_turns"
    await ctx.services.background_tasks.shutdown()


@pytest.mark.asyncio
async def test_a_killed_background_subagent_gets_no_stop_hook(tmp_path, dirs):
    work, home, proj, _ = dirs
    gate = asyncio.Event()                                      # 子 agent 的第一個請求卡在這裡
    lead = FakeModel(call("Agent", {"description": "bg", "prompt": "p", "background": True}), text("lead done"))
    ctx = agent_setup(tmp_path, Routed(lead, FakeModel(text("never")), gate), load_agent_defs(work, home))
    seen = record_hooks(ctx)
    await run_all(ctx)
    for _ in range(100):
        if seen:
            break
        await asyncio.sleep(0.01)
    assert [e for e, _ in seen] == ["subagent_start"] and seen[0][1]["agent_type"] == "General"
    await ctx.services.background_tasks.shutdown()                # 取消子 agent
    assert [e for e, _ in seen] == ["subagent_start"]


# ---- /agents ------------------------------------------------------------------------

from penna.cli.commands import dispatch

from .helpers.commands import make_app, out, squash


@pytest.mark.asyncio
async def test_the_agents_command_lists_names_sources_descriptions_and_load_problems(tmp_path, dirs):
    work, home, proj, user = dirs
    write_agent(user, "scout", desc="finds files fast")
    write_agent(proj, "reviewer", desc="reviews diffs")
    write_agent(proj, "weird", extra="hooks: x\n")
    app, console = make_app(tmp_path)
    await dispatch("/agents", app)
    assert "沒有任何具名 agent" in out(console)                           # 沒載入任何東西
    app.agent.services.agent_defs = load_agent_defs(work, home)
    await dispatch("/agents", app)
    text = squash(out(console))
    for needle in ("具名agent（7個）", "Explore", "General", "Plan", "Worker", "內建",
                   "scout", "使用者", "findsfilesfast", "reviewer", "專案", "reviewsdiffs",
                   "載入問題", "hooks", "已忽略"):
        assert needle in text, needle
    assert "general-purpose" not in text


# ---- 啟動：build() 載入定義並遵守信任閘門 ---------------------------------------------

import io
import os
from pathlib import Path

from rich.console import Console

from penna.cli.app import build
from penna.cli.args import parse_args
from penna.context.config import LoadedEnv


@pytest.fixture
def launch_dirs(tmp_path, monkeypatch):
    home, work = tmp_path / "home", tmp_path / "repo"
    home.mkdir()
    work.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.delenv("PENNA_HOME", raising=False)
    for var in list(os.environ):
        if var.startswith(("AGENT_", "OPENAI_")):
            monkeypatch.delenv(var)
    monkeypatch.setattr("penna.cli.app.load_env", lambda: LoadedEnv([], set()))
    write_agent(home / ".penna", "mine", desc="user level")
    write_agent(work / ".penna", "theirs", desc="project level")
    return work


@pytest.mark.parametrize("restricted, names", [
    (False, ["Explore", "General", "mine", "Plan", "theirs", "Worker"]),
    (True, ["Explore", "General", "mine", "Plan", "Worker"]),
])
def test_build_loads_agents_and_an_untrusted_folder_keeps_its_project_agents_out(launch_dirs, restricted, names):
    args = parse_args(["--workdir", str(launch_dirs)])
    args.restricted = restricted
    console = Console(file=io.StringIO(), force_terminal=False, width=200)
    agent, _ = build(args, console)
    assert agent.services.agent_defs.names() == names
    assert agent.scope.tools.get("Agent").parameters["properties"]["subagent_type"]["enum"] == names
    assert ("尚未受信任" in console.file.getvalue()) is restricted


def test_project_agent_files_make_the_folder_ask_for_trust(tmp_path):
    from penna.permission.trust import scan_workspace_risks
    home, work = tmp_path / "home", tmp_path / "repo"
    home.mkdir(); (work / ".penna" / "agents").mkdir(parents=True)
    assert scan_workspace_risks(work, home=home, cwd=work).items == ()
    (work / ".penna" / "agents" / "reviewer.md").write_text("---\nname: reviewer\ndescription: x\n---\nbody\n", encoding="utf-8")
    items = scan_workspace_risks(work, home=home, cwd=work).items
    assert [(i.kind, "reviewer" in i.detail) for i in items] == [("agent", True)]
