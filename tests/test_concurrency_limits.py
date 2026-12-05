"""Phase 4 的硬上限：併發炸彈與熔斷壓力測試（全部走真的 query() 與執行器）。

- 單輪 50 個唯讀呼叫：同時在跑的工具與 before_tool hook 都不超過 max_parallel_tools（8）。
- 巢狀子 agent：四個子 agent 各自再派生一個不會卡住；一個 agent 同時最多四個前景子 agent；
  一次請求最多十六個子 agent（含巢狀）；背景子 agent 與背景 Bash 超過上限時回傳明確的錯誤。
- 永不返回的工具被通用時間上限取消；排隊等名額的時間不算進時間上限；工具自己丟的 TimeoutError 不算逾時。
- 同參數的呼叫連續失敗三次後，第四次不執行（串流中提早啟動的路徑也一樣）；成功一次就歸零。
- 子 agent 用完共用的 token 帳本時，子 agent 與上層都以 token_budget 結束。
- 工具被時間上限取消時，Bash 的整棵行程樹會被結束（孫行程也不會留下）。
"""

from __future__ import annotations

import asyncio
import sys
from collections.abc import Awaitable, Callable
from typing import Any

import pytest

from penna.runtime import events as ev
from penna.runtime.loop import query
from penna.tools.base import Tool, ToolContext, obj
from penna.tools.bash import JobLimitError, JobManager
from penna.tools.shell import collect, spawn_tree

from .agent_factory import make_agent
from .fake import FakeModel, call, text

Decide = Callable[[list[dict[str, Any]]], Awaitable[list[ev.Event]]]


class Brain:
    """依收到的對話決定回覆的假模型：lead 與所有子 agent 共用同一個，所以並行的子 agent 不會搶腳本。"""
    name = "brain"

    def __init__(self, decide: Decide):
        self.decide = decide

    async def stream(self, messages, tools):
        for e in await self.decide(messages):
            yield e


def first_user(messages: list[dict[str, Any]]) -> str:
    return next(str(m.get("content") or "") for m in messages if m.get("role") == "user")


def answered(messages: list[dict[str, Any]]) -> bool:
    return messages[-1].get("role") == "tool"


def calls(name: str, args_list: list[dict[str, Any]]) -> list[ev.Event]:
    out: list[ev.Event] = []
    for i, args in enumerate(args_list):
        out += call(name, args, f"{name.lower()}{i}", index=i)
    return out


class Peak:
    def __init__(self) -> None:
        self.now = self.peak = self.total = 0

    async def hold(self, seconds: float) -> None:
        self.now += 1
        self.total += 1
        self.peak = max(self.peak, self.now)
        try:
            await asyncio.sleep(seconds)
        finally:
            self.now -= 1


def probe_tool(peak: Peak, seconds: float = 0.02) -> Tool:
    async def run(args: dict[str, Any], ctx: ToolContext) -> str:
        await peak.hold(seconds)
        return f"probe {args.get('i')}"

    return Tool("Probe", "probe", obj({"i": {"type": "integer"}}, ["i"]), run, read_only=True, auto_allow=True)


async def run_all(agent, prompt: str = "go") -> list[ev.Event]:
    return [e async for e in query(prompt, agent)]


def results(events: list[ev.Event], name: str | None = None) -> list[ev.ToolResult]:
    return [e for e in events if isinstance(e, ev.ToolResult) and (name is None or e.name == name)]


# ---- 單輪 50 個唯讀呼叫 -------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_fifty_read_only_calls_run_at_most_eight_at_a_time_including_their_hooks(tmp_path):
    tools, hooks = Peak(), Peak()
    model = FakeModel(calls("Probe", [{"i": i} for i in range(50)]), text("done"))
    agent = make_agent(tmp_path, model, tools=[probe_tool(tools)])

    async def slow_hook(payload: dict[str, Any]) -> None:
        await hooks.hold(0.005)

    agent.services.hooks.add("before_tool", slow_hook)
    events = await run_all(agent)
    assert len(results(events, "Probe")) == 50 and not any(r.is_error for r in results(events))
    assert tools.total == 50 and tools.peak == 8
    assert 1 <= hooks.peak <= 8 and hooks.total == 50
    assert events[-1].stop_reason == "end_turn"


@pytest.mark.asyncio
async def test_the_tool_limit_holds_when_an_early_started_call_is_not_reused(tmp_path):
    # 每個呼叫的參數在下一個呼叫開始後又多了一個空白：串流中提早啟動的那一次（參數不同）不會被 finish 認領，
    # 它還在跑的同時 finish 又執行一次。兩邊加起來同時在跑的工具仍然不超過上限
    peak = Peak()
    events: list[ev.Event] = []
    for i in range(10):
        events += [ev.ToolCallStart(index=i, id=f"p{i}", name="Probe"), ev.ToolCallArgsDelta(index=i, text=f'{{"i": {i}}}')]
        if i:
            events.append(ev.ToolCallArgsDelta(index=i - 1, text=" "))
    agent = make_agent(tmp_path, FakeModel(events, text("done")), tools=[probe_tool(peak, seconds=0.1)])
    await run_all(agent)
    assert agent.scope.usage.telemetry["tools_started_early"] == 8
    assert peak.total == 18 and peak.peak == 8      # 8 次提早啟動（沒被認領）＋ 10 次正式執行


@pytest.mark.asyncio
async def test_the_tool_limit_follows_the_agent_setting(tmp_path):
    peak = Peak()
    agent = make_agent(tmp_path, FakeModel(calls("Probe", [{"i": i} for i in range(10)]), text("done")),
                       tools=[probe_tool(peak)])
    agent.reconfigure(max_parallel_tools=3)
    await run_all(agent)
    assert peak.peak == 3 and peak.total == 10


# ---- 子 agent -----------------------------------------------------------------------------------

def subagent_brain(fan_out: dict[str, int], leaf: Peak | None = None, leaf_seconds: float = 0.0,
                   background: bool = False) -> Brain:
    """prompt 是「spawn N <標記>」時派生 N 個子 agent（提示是 fan_out 裡的下一層），否則（葉子）回答。"""
    async def decide(messages: list[dict[str, Any]]) -> list[ev.Event]:
        prompt = first_user(messages)
        if answered(messages):
            return text("done")
        for marker, n in fan_out.items():
            if f"[{marker}]" in prompt:
                child = {"lead": "mid", "mid": "leaf"}.get(marker, "leaf")
                return calls("Agent", [{"description": f"{marker}{i}", "prompt": f"[{child}] task {i}",
                                        "background": background} for i in range(n)])
        if leaf is not None:
            await leaf.hold(leaf_seconds)
        return text(f"leaf answer for {prompt[-12:]}")
    return Brain(decide)


@pytest.mark.asyncio
async def test_four_subagents_that_each_spawn_a_child_all_finish(tmp_path):
    agent = make_agent(tmp_path, subagent_brain({"lead": 4, "mid": 1}))
    agent.enable_subagents()
    events = await asyncio.wait_for(run_all(agent, "[lead] start"), 20)   # 用每個 agent 自己的名額：不會互等
    lead_results = [r for r in results(events, "Agent") if r.agent == "lead"]
    assert len(lead_results) == 4 and not any(r.is_error for r in lead_results)
    assert agent.scope.run.subagents_started == 8
    assert events[-1].stop_reason == "end_turn"


@pytest.mark.asyncio
async def test_a_parent_runs_at_most_four_foreground_subagents_at_once(tmp_path):
    leaves = Peak()
    agent = make_agent(tmp_path, subagent_brain({"lead": 6}, leaf=leaves, leaf_seconds=0.05))
    agent.enable_subagents()
    events = await run_all(agent, "[lead] start")
    assert leaves.peak == 4 and leaves.total == 6
    assert len(results(events, "Agent")) == 6 and not any(r.is_error for r in results(events, "Agent"))


@pytest.mark.asyncio
async def test_one_request_starts_at_most_sixteen_subagents_across_the_tree(tmp_path):
    agent = make_agent(tmp_path, subagent_brain({"lead": 6, "mid": 3}))
    agent.enable_subagents()
    events = await run_all(agent, "[lead] start")
    assert agent.scope.run.subagents_started == 16                # 6 個中層 + 10 個葉子；其餘 8 個被拒絕
    refused = [r for r in results(events, "Agent") if r.is_error and "max_total_subagents 16" in r.content]
    assert len(refused) == 6 * 3 - 10
    assert events[-1].stop_reason == "end_turn"


@pytest.mark.asyncio
async def test_the_subagent_count_starts_over_with_each_request(tmp_path):
    agent = make_agent(tmp_path, subagent_brain({"lead": 2}))
    agent.enable_subagents()
    agent.reconfigure(max_total_subagents=2)
    await run_all(agent, "[lead] first")
    second = await run_all(agent, "[lead] second")
    assert not any(r.is_error for r in results(second, "Agent"))


@pytest.mark.asyncio
async def test_background_subagents_over_the_cap_are_refused_with_an_error(tmp_path):
    release = asyncio.Event()

    async def decide(messages: list[dict[str, Any]]) -> list[ev.Event]:
        if "[lead]" in first_user(messages):
            if answered(messages):
                return text("launched")
            return calls("Agent", [{"description": f"bg{i}", "prompt": f"[bg] {i}", "background": True}
                                   for i in range(3)])
        await release.wait()   # 背景子 agent 一直跑到測試放行
        return text("bg done")

    agent = make_agent(tmp_path, Brain(decide))
    agent.enable_subagents()
    agent.reconfigure(max_background_tasks=2)
    try:
        events = await run_all(agent, "[lead] start")
        outcomes = results(events, "Agent")
        assert [r.is_error for r in outcomes] == [False, False, True]
        assert "max_background_tasks 2" in outcomes[2].content
        assert agent.services.background_tasks.live_count() == 2
        assert agent.scope.run.subagents_started == 2               # 被拒絕的不佔總數
    finally:
        release.set()
        await agent.services.aclose()


@pytest.mark.asyncio
async def test_background_jobs_over_the_cap_are_refused_even_when_started_together(tmp_path):
    jobs = JobManager()
    sleeper = tmp_path / "sleep.py"
    sleeper.write_text("import time\ntime.sleep(30)\n", encoding="utf-8")
    command = f'"{sys.executable}" "{sleeper}"'
    try:
        started = await asyncio.gather(*(jobs.start(command, tmp_path, "lead", {}, limit=2) for _ in range(3)),
                                       return_exceptions=True)
        assert sum(isinstance(s, JobLimitError) for s in started) == 1   # 同時啟動也只有兩個通過
        assert jobs.live_count() == 2
        with pytest.raises(JobLimitError, match="limit 2"):
            await jobs.start(command, tmp_path, "lead", {}, limit=2)
    finally:
        await jobs.shutdown()


@pytest.mark.asyncio
async def test_a_subagents_background_jobs_are_stopped_when_it_finishes(tmp_path):
    sleeper = tmp_path / "sleep.py"
    sleeper.write_text("import time\ntime.sleep(30)\n", encoding="utf-8")

    async def decide(messages: list[dict[str, Any]]) -> list[ev.Event]:
        prompt = first_user(messages)
        if answered(messages):
            return text("done")
        if "[lead]" in prompt:
            return call("Agent", {"description": "bg job", "prompt": "[sub] start a server"})
        return call("Bash", {"command": f'"{sys.executable}" "{sleeper}"', "run_in_background": True})

    agent = make_agent(tmp_path, Brain(decide), mode="bypassPermissions")
    agent.enable_subagents()
    try:
        events = await run_all(agent, "[lead] start")
        report = results(events, "Agent")[0].content
        assert "stopped when it finished" in report
        await asyncio.sleep(0.5)
        assert agent.services.jobs.live_count() == 0
    finally:
        await agent.services.aclose()


# ---- 通用時間上限 ---------------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_a_tool_that_never_returns_is_cancelled_at_the_time_limit(tmp_path):
    cancelled = asyncio.Event()

    async def hang(args: dict[str, Any], ctx: ToolContext) -> str:
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()
        return "unreachable"

    tool = Tool("Hang", "never returns", obj({}), hang, read_only=True, auto_allow=True)
    agent = make_agent(tmp_path, FakeModel(call("Hang", {}), text("gave up")), tools=[tool])
    agent.reconfigure(tool_timeout_s=0.2)
    events = await asyncio.wait_for(run_all(agent), 10)
    [result] = results(events, "Hang")
    assert result.is_error and "did not finish within its time limit of 0.2s" in result.content
    assert cancelled.is_set() and events[-1].stop_reason == "end_turn"


@pytest.mark.asyncio
async def test_a_tool_can_declare_its_own_time_limit(tmp_path):
    async def slow(args: dict[str, Any], ctx: ToolContext) -> str:
        await asyncio.sleep(5)
        return "late"

    tool = Tool("Slow", "slow", obj({}), slow, read_only=True, auto_allow=True, timeout_s=0.1)
    agent = make_agent(tmp_path, FakeModel(call("Slow", {}), text("ok")), tools=[tool])
    events = await asyncio.wait_for(run_all(agent), 10)
    assert "time limit of 0.1s" in results(events, "Slow")[0].content


def test_a_tool_cannot_declare_an_unbounded_time_limit():
    async def run(args: dict[str, Any], ctx: ToolContext) -> str:
        return ""

    for bad in (0, -1, 3601, float("inf")):
        with pytest.raises(ValueError, match="timeout_s"):
            Tool("Bad", "bad", obj({}), run, timeout_s=bad)


@pytest.mark.asyncio
async def test_waiting_for_a_slot_does_not_count_toward_the_time_limit(tmp_path):
    peak = Peak()
    agent = make_agent(tmp_path, FakeModel(calls("Probe", [{"i": i} for i in range(3)]), text("ok")),
                       tools=[probe_tool(peak, seconds=0.15)])
    agent.reconfigure(max_parallel_tools=1, tool_timeout_s=0.3)   # 三個排隊各 0.15 秒，總共 0.45 秒 > 0.3 秒
    events = await run_all(agent)
    assert not any(r.is_error for r in results(events, "Probe")) and peak.peak == 1


@pytest.mark.asyncio
async def test_a_tools_own_timeout_error_is_reported_as_its_error_not_the_time_limit(tmp_path):
    async def flaky(args: dict[str, Any], ctx: ToolContext) -> str:
        raise TimeoutError("upstream API timed out")

    tool = Tool("Flaky", "flaky", obj({}), flaky, read_only=True, auto_allow=True)
    agent = make_agent(tmp_path, FakeModel(call("Flaky", {}), text("ok")), tools=[tool])
    [result] = results(await run_all(agent), "Flaky")
    assert result.content == "Error: TimeoutError: upstream API timed out"


@pytest.mark.asyncio
async def test_a_shell_command_cut_off_by_the_time_limit_takes_its_whole_process_tree_with_it(tmp_path):
    marker = tmp_path / "grandchild-survived.txt"
    child = tmp_path / "child.py"
    child.write_text(f"import time\ntime.sleep(2)\nopen({str(marker)!r}, 'w').write('alive')\n", encoding="utf-8")
    parent = tmp_path / "parent.py"
    parent.write_text(f"import subprocess, sys, time\nsubprocess.Popen([sys.executable, {str(child)!r}])\n"
                      "time.sleep(30)\n", encoding="utf-8")

    async def shell(args: dict[str, Any], ctx: ToolContext) -> str:   # 和 Bash 一樣：spawn 整棵樹，邊跑邊收
        proc, tree = await spawn_tree(sys.executable, str(parent), cwd=str(tmp_path), stdout=asyncio.subprocess.PIPE,
                                      stderr=asyncio.subprocess.STDOUT, stdin=asyncio.subprocess.DEVNULL)
        res = await collect(proc, tree, 60)
        return f"exit {res.returncode}"

    tool = Tool("Shell", "runs a shell tree", obj({}), shell, kind="other", read_only=False, auto_allow=True,
                timeout_s=0.8)
    agent = make_agent(tmp_path, FakeModel(call("Shell", {}), text("ok")), tools=[tool], mode="bypassPermissions")
    [result] = results(await asyncio.wait_for(run_all(agent), 20), "Shell")
    assert result.is_error and "time limit of 0.8s" in result.content
    await asyncio.sleep(2.5)
    assert not marker.exists(), "孫行程在執行器的時間上限取消工具之後還活著"


@pytest.mark.asyncio
async def test_cancelling_the_request_stops_a_running_subagents_background_jobs(tmp_path):
    sleeper = tmp_path / "sleep.py"
    sleeper.write_text("import time\ntime.sleep(30)\n", encoding="utf-8")
    hanging = asyncio.Event()

    async def hang(args: dict[str, Any], ctx: ToolContext) -> str:
        hanging.set()
        await asyncio.Event().wait()
        return "unreachable"

    async def decide(messages: list[dict[str, Any]]) -> list[ev.Event]:
        prompt = first_user(messages)
        if "[lead]" in prompt:
            return call("Agent", {"description": "server", "prompt": "[sub] start a server, then wait"})
        if answered(messages):
            return call("Hang", {}, "h1")   # 背景工作已經開始：子 agent 卡在這裡，直到請求被取消
        return call("Bash", {"command": f'"{sys.executable}" "{sleeper}"', "run_in_background": True})

    hang_tool = Tool("Hang", "never returns", obj({}), hang, read_only=True, auto_allow=True)
    agent = make_agent(tmp_path, Brain(decide), tools=[hang_tool], mode="bypassPermissions")
    agent.enable_subagents()
    try:
        task = asyncio.create_task(run_all(agent, "[lead] start"))
        await asyncio.wait_for(hanging.wait(), 20)
        assert agent.services.jobs.live_count() == 1
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await asyncio.sleep(0.5)
        assert agent.services.jobs.live_count() == 0
    finally:
        await agent.services.aclose()


# ---- 同參數熔斷 ---------------------------------------------------------------------------------

def failing_tool(runs: list[dict[str, Any]], fail: Callable[[dict[str, Any]], bool]) -> Tool:
    async def run(args: dict[str, Any], ctx: ToolContext) -> str:
        runs.append(args)
        return "Error: still broken" if fail(args) else "fixed"

    return Tool("Probe", "probe", obj({"i": {"type": "integer"}}, ["i"]), run, read_only=True, auto_allow=True)


@pytest.mark.asyncio
async def test_the_fourth_identical_failing_call_is_refused_even_on_the_early_start_path(tmp_path):
    # 每一輪兩個呼叫：第二個開始串流時，第一個（{"i": 1}）在串流中就提早啟動
    runs: list[dict[str, Any]] = []
    turns = [call("Probe", {"i": 1}, f"a{n}", index=0) + call("Probe", {"i": 10 + n}, f"b{n}", index=1)
             for n in range(4)] + [text("stop")]
    agent = make_agent(tmp_path, FakeModel(*turns), tools=[failing_tool(runs, lambda a: a["i"] == 1)])
    outcomes = results(await run_all(agent), "Probe")
    assert agent.scope.usage.telemetry["tools_started_early"] == 3  # 前三輪的 {"i": 1} 都是提早啟動的
    assert runs.count({"i": 1}) == 3 and len(runs) == 7             # 第四輪的 {"i": 1} 沒有執行，{"i": 13} 有
    assert outcomes[6].content.startswith("Error: [circuit_open] tool=Probe consecutive_failures=3")
    assert outcomes[7].content == "fixed"


@pytest.mark.asyncio
async def test_a_success_resets_the_failure_count_and_refusals_do_not_add_to_it(tmp_path):
    runs: list[dict[str, Any]] = []
    attempts = iter([True, True, False, True, True, True, True])   # 失敗、失敗、成功、失敗×3、（拒絕）

    tool = failing_tool(runs, lambda a: next(attempts))
    turns = [call("Probe", {"i": 1}, f"p{n}") for n in range(8)] + [text("stop")]
    agent = make_agent(tmp_path, FakeModel(*turns), tools=[tool])
    outcomes = results(await run_all(agent), "Probe")
    refused = [n for n, r in enumerate(outcomes) if "[circuit_open]" in r.content]
    assert len(runs) == 6 and refused == [6, 7]                    # 拒絕不算失敗：第八次仍是 3 次連續失敗


@pytest.mark.asyncio
async def test_a_successful_state_changing_call_lets_the_same_failing_call_run_again(tmp_path):
    runs: list[dict[str, Any]] = []
    fixed = False

    async def check(args: dict[str, Any], ctx: ToolContext) -> str:   # 像跑同一條測試指令：程式改好之前都失敗
        runs.append(args)
        return "passed" if fixed else "Error: 1 failed"

    async def edit(args: dict[str, Any], ctx: ToolContext) -> str:
        nonlocal fixed
        fixed = bool(args["fix"])
        return "edited"

    async def look(args: dict[str, Any], ctx: ToolContext) -> str:
        return "seen"

    tools = [Tool("Check", "check", obj({}), check, kind="other", read_only=False, auto_allow=True),
             Tool("Edit2", "edit", obj({"fix": {"type": "boolean"}}, ["fix"]), edit, kind="other", read_only=False,
                  auto_allow=True),
             Tool("Look", "look", obj({}), look, read_only=True, auto_allow=True)]
    script = [call("Check", {}, f"c{n}") for n in range(3)]                    # 失敗×3
    script += [call("Look", {}, "l1"), call("Check", {}, "c3")]                 # 唯讀的成功不清計數：拒絕
    script += [call("Edit2", {"fix": True}, "e1"), call("Check", {}, "c4")]     # 改了檔案：同一個呼叫可以再跑
    agent = make_agent(tmp_path, FakeModel(*script, text("done")), tools=tools, mode="bypassPermissions")
    outcomes = results(await run_all(agent), "Check")
    assert [o.content for o in outcomes][3].startswith("Error: [circuit_open]")
    assert outcomes[4].content == "passed" and len(runs) == 4


@pytest.mark.asyncio
async def test_the_breaker_uses_the_agent_setting(tmp_path):
    runs: list[dict[str, Any]] = []
    turns = [call("Probe", {"i": 1}, f"p{n}") for n in range(2)] + [text("stop")]
    agent = make_agent(tmp_path, FakeModel(*turns), tools=[failing_tool(runs, lambda a: True)])
    agent.reconfigure(repeat_failure_limit=1)
    outcomes = results(await run_all(agent), "Probe")
    assert len(runs) == 1 and "consecutive_failures=1" in outcomes[1].content


# ---- 共用 token 帳本 ------------------------------------------------------------------------------

def usage(n: int) -> list[ev.Event]:
    return [ev.Usage(prompt_tokens=n, completion_tokens=0, total_tokens=n)]


@pytest.mark.asyncio
async def test_a_subagent_that_uses_up_the_shared_budget_stops_the_whole_tree(tmp_path):
    async def decide(messages: list[dict[str, Any]]) -> list[ev.Event]:
        if "[lead]" in first_user(messages):
            if answered(messages):
                return text("lead keeps going") + usage(10)
            return call("Agent", {"description": "spender", "prompt": "[sub] spend"}) + usage(100)
        return call("Probe", {"i": len(messages)}, "s") + usage(400)   # 子 agent 每一輪用掉 400

    agent = make_agent(tmp_path, Brain(decide), tools=[probe_tool(Peak(), 0)], token_budget=1000)
    agent.enable_subagents()
    events = await run_all(agent, "[lead] go")
    sub_done = [e for e in events if isinstance(e, ev.Done) and e.agent != "lead"]
    assert [d.stop_reason for d in sub_done] == ["token_budget"]
    assert sub_done[0].terminal == ev.TerminalTokenBudget(used_tokens=1300, budget_tokens=1000)
    lead_done = events[-1]
    assert lead_done.agent == "lead" and lead_done.stop_reason == "token_budget"
    assert agent.scope.run.ledger.used == 1300


@pytest.mark.asyncio
async def test_each_request_gets_a_fresh_budget(tmp_path):
    model = FakeModel(text("a") + usage(900), text("b") + usage(900))
    agent = make_agent(tmp_path, model, token_budget=1000)
    first = await run_all(agent)
    second = await run_all(agent)
    assert first[-1].stop_reason == second[-1].stop_reason == "end_turn"
    assert agent.scope.run.ledger.used == 900


def test_the_default_budget_follows_the_model_window_and_is_never_unlimited():
    from penna.runtime.agent import FALLBACK_TOKEN_BUDGET, RunConfig, resolve_token_budget

    assert resolve_token_budget(RunConfig(), 32_000) == 3_200_000
    assert resolve_token_budget(RunConfig(), 0) == FALLBACK_TOKEN_BUDGET
    assert resolve_token_budget(RunConfig(token_budget=5_000), 32_000) == 5_000
    for bad in ({"token_budget": 0}, {"max_parallel_tools": 0}, {"max_total_subagents": 0},
                {"tool_timeout_s": 0}, {"tool_timeout_s": 7200}, {"repeat_failure_limit": 0}):
        with pytest.raises(ValueError):
            RunConfig(**bad)

