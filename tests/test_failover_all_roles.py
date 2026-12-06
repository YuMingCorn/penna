"""每個角色的模型呼叫都經過 ModelPool.stream_with_fallback：主節點在串流中途斷線或回 503 時，
lead、子 agent、壓縮、分類器都切換到備援節點並完成工作；中途斷線時已收到的部分作廢（不進對話、不影響判定），
從作廢的回覆提前啟動的唯讀工具被取消；只有一個節點時退避重送兩次才放棄。用假節點，不連網、不真的睡。"""

from __future__ import annotations

import asyncio
import io
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
from rich.console import Console

from penna.cli.render import Renderer
from penna.context.compact import CompactionConfig, summarize
from penna.context.session import Session
from penna.model.classifier import PermissionClassifier
from penna.model.pool import ModelPool, RoleRouting
from penna.runtime import events as ev
from penna.runtime.loop import query
from penna.runtime.trace import traced
from penna.tools.base import Tool, ToolContext, obj

from .agent_factory import make_agent
from .fake import call, text
from .test_failover import pool_of

Decide = Callable[[str, list[dict[str, Any]]], list[ev.Event]]


class Http503(RuntimeError):
    status_code = 503


class FlakyNode:
    """假節點：前幾次呼叫依 failures 失敗（"drop"：先吐一段文字再斷線；"503"：還沒輸出就回 503），之後交給 decide。"""

    def __init__(self, name: str, decide: Decide, *failures: str) -> None:
        self.name, self.decide, self.failures, self.calls = name, decide, list(failures), 0

    async def stream(self, messages, tools, *, sampling=None):
        self.calls += 1
        failure = self.failures.pop(0) if self.failures else None
        if failure == "503":
            raise Http503("service unavailable")
        if failure == "drop":
            yield ev.TextDelta(text=f"DENY partial from {self.name} ")
            raise httpx.ConnectError("dropped mid-stream")
        for e in self.decide(self.name, messages):
            yield e


def first_user(messages: list[dict[str, Any]]) -> str:
    return next(str(m.get("content") or "") for m in messages if m.get("role") == "user")


def decide(node: str, messages: list[dict[str, Any]]) -> list[ev.Event]:
    prompt = first_user(messages)
    if "[sub]" in prompt:
        return text(f"sub answer from {node}")
    if "[lead-agent]" in prompt:
        if messages[-1].get("role") == "tool":
            return text("lead done")
        return call("Agent", {"description": "check", "prompt": "[sub] report back"}, "a1")
    if "Verdict:" in str(messages[-1].get("content")):
        return text("ALLOW reading is safe")
    return text(f"answer from {node}")


def nodes(primary_failure: str) -> tuple[FlakyNode, FlakyNode, FlakyNode]:
    return FlakyNode("a", decide, primary_failure), FlakyNode("b", decide), FlakyNode("c", decide)


async def run_query(agent, prompt: str) -> list[ev.Event]:
    return [e async for e in query(prompt, agent)]


FAILURES = ["drop", "503"]


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", FAILURES)
async def test_the_lead_finishes_on_the_fallback_node(tmp_path, failure):
    a, b, _ = nodes(failure)
    pool = pool_of(a, b, routing=RoleRouting(lead="a"), fallback=["b"])
    agent = make_agent(tmp_path, pool.for_role("lead"), model_pool=pool, memory_select=False)
    events = await run_query(agent, "hi")
    assert events[-1].stop_reason == "end_turn" and events[-1].final_text == "answer from b"
    assert agent.scope.session.messages[-1] == {"role": "assistant", "content": "answer from b"}   # 斷線前的字作廢
    assert any(isinstance(e, ev.StreamRestart) for e in events) is (failure == "drop")


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", FAILURES)
async def test_a_subagent_finishes_on_the_fallback_node(tmp_path, failure):
    a, b, c = nodes(failure)
    pool = pool_of(a, b, c, routing=RoleRouting(lead="c", subagent="a"), fallback=["b"])
    agent = make_agent(tmp_path, pool.for_role("lead"), model_pool=pool, memory_select=False, mode="bypassPermissions")
    agent.enable_subagents()
    events = await run_query(agent, "[lead-agent] delegate")
    [result] = [e for e in events if isinstance(e, ev.ToolResult) and e.name == "Agent"]
    assert "sub answer from b" in result.content and "partial" not in result.content
    assert events[-1].stop_reason == "end_turn" and (a.calls, b.calls) == (1, 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", FAILURES)
async def test_compaction_summarizes_on_the_fallback_node(tmp_path, failure):
    a, b, _ = nodes(failure)
    pool = pool_of(a, b, routing=RoleRouting(lead="b", compact="a"), fallback=["b"])
    summary = await summarize(pool.failover(pool.for_role("compact"), role="compact"), "sys",
                              [{"role": "user", "content": "long history"}])
    assert summary == "answer from b"                      # 中途斷線前收到的字不混進摘要
    assert a.calls == 1 and b.calls == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", FAILURES)
async def test_the_classifier_judges_on_the_fallback_node(tmp_path, failure):
    a, b, _ = nodes(failure)
    pool = pool_of(a, b, routing=RoleRouting(lead="b", classifier="a"), fallback=["b"])

    async def read(args: dict[str, Any], ctx: ToolContext) -> str:
        return ""

    classifier = PermissionClassifier(pool.for_role("classifier"), pool=pool)
    tool = Tool("Read", "read", obj({}), read, read_only=True)
    verdict, _ = await classifier.classify(tool, {"file_path": "a.txt"}, [])
    assert verdict == "allow"                              # 斷線前的 "DENY" 已作廢，不影響判定
    assert a.calls == 1 and b.calls == 1


@pytest.mark.asyncio
async def test_every_role_calls_the_model_through_stream_with_fallback(tmp_path, monkeypatch):
    seen: list[str] = []
    original = ModelPool.stream_with_fallback

    def spy(self, model, messages, tools, *, role, served=None, notify=None):
        seen.append(role)
        return original(self, model, messages, tools, role=role, served=served, notify=notify)

    monkeypatch.setattr(ModelPool, "stream_with_fallback", spy)
    a, b, c = nodes("none")
    pool = pool_of(a, b, c, routing=RoleRouting(lead="c", subagent="a", compact="b", classifier="b"))
    agent = make_agent(tmp_path, pool.for_role("lead"), model_pool=pool, memory_select=False, mode="bypassPermissions")
    agent.enable_subagents()
    await run_query(agent, "[lead-agent] delegate")
    await summarize(pool.failover(pool.for_role("compact"), role="compact"), "sys", [{"role": "user", "content": "x"}])

    async def read(args: dict[str, Any], ctx: ToolContext) -> str:
        return ""

    await PermissionClassifier(pool.for_role("classifier"), pool=pool).classify(
        Tool("Read", "read", obj({}), read, read_only=True), {}, [])
    assert {"lead", "subagent", "compact", "classifier"} <= set(seen)


@pytest.mark.asyncio
async def test_a_mid_stream_drop_cancels_read_only_tools_started_from_the_lost_reply(tmp_path):
    finished: list[str] = []

    async def probe(args: dict[str, Any], ctx: ToolContext) -> str:
        await asyncio.sleep(0.3)
        finished.append(args["q"])
        return "probe"

    class DropAfterCalls:
        name, calls = "a", 0

        async def stream(self, messages, tools, *, sampling=None):
            self.calls += 1
            for e in call("Probe", {"q": "x"}, "p1", 0) + call("Probe", {"q": "y"}, "p2", 1):   # 第二個開始時 p1 提前啟動
                yield e
            raise httpx.ConnectError("dropped mid-stream")

    a, b = DropAfterCalls(), FlakyNode("b", decide)
    pool = pool_of(a, b, routing=RoleRouting(lead="a"), fallback=["b"])
    tool = Tool("Probe", "probe", obj({"q": {"type": "string"}}, ["q"]), probe, read_only=True, auto_allow=True)
    agent = make_agent(tmp_path, pool.for_role("lead"), model_pool=pool, memory_select=False, tools=[tool])
    events = await run_query(agent, "hi")
    await asyncio.sleep(0.5)
    assert finished == [] and not any(isinstance(e, ev.ToolResult) for e in events)
    assert events[-1].final_text == "answer from b"
    assert not any("tool_calls" in m for m in agent.scope.session.messages)


@pytest.mark.asyncio
async def test_a_single_node_backs_off_and_retries_twice_before_the_request_fails(tmp_path):
    a = FlakyNode("a", decide, "503", "503", "503")
    pool = pool_of(a, routing=RoleRouting(lead="a"))
    agent = make_agent(tmp_path, pool.for_role("lead"), model_pool=pool, memory_select=False)
    events = await run_query(agent, "hi")
    assert events[-1].stop_reason == "error" and a.calls == 3 and pool.slept == [0.5, 1.0]


@pytest.mark.asyncio
async def test_a_single_node_that_recovers_on_the_retry_finishes_the_request(tmp_path):
    a = FlakyNode("a", decide, "drop")
    pool = pool_of(a, routing=RoleRouting(lead="a"))
    agent = make_agent(tmp_path, pool.for_role("lead"), model_pool=pool, memory_select=False)
    events = await run_query(agent, "hi")
    assert events[-1].final_text == "answer from a" and a.calls == 2 and pool.slept == [0.5]
    assert any(isinstance(e, ev.Notice) and "串流中途斷線" in e.text and "重送" in e.text for e in events)


class DropAfterReplyStart:
    """主節點：吐出一段文字和一個完整的工具呼叫之後斷線。"""
    name, calls = "a", 0

    async def stream(self, messages, tools, *, sampling=None):
        self.calls += 1
        for e in text("lost words ") + call("Glob", {"pattern": "*"}, "g1"):
            yield e
        raise httpx.ConnectError("dropped mid-stream")


def trace_rows(session: Session, kind: str) -> list[dict[str, Any]]:
    lines = (session.trace.root / "events.jsonl").read_text(encoding="utf-8").splitlines()
    return [r for r in map(json.loads, lines) if r["type"] == kind]


@pytest.mark.asyncio
async def test_the_trace_records_only_the_reply_that_was_kept(tmp_path):
    a, b = DropAfterReplyStart(), FlakyNode("b", decide)
    pool = pool_of(a, b, routing=RoleRouting(lead="a"), fallback=["b"])
    agent = make_agent(tmp_path, pool.for_role("lead"), model_pool=pool, memory_select=False,
                       session=Session.create(tmp_path))
    session = agent.scope.session
    await run_query(agent, "hi")
    [turn] = [r for r in trace_rows(session, "model_call") if r["role"] == "turn"]
    assert (turn["node"], turn["restarts"], turn["tool_calls"]) == ("b", 1, 0)   # 作廢回覆裡的 Glob 不算

    compact = traced(pool.failover(pool.for_role("lead"), role="compact"), session, "compact", "lead")
    a.calls = 0
    assert await summarize(compact, "sys", [{"role": "user", "content": "long history"}]) == "answer from b"
    [aux] = [r for r in trace_rows(session, "model_call") if r["role"] == "compact"]
    saved = json.loads((session.trace.root / aux["request_file"]).read_text(encoding="utf-8"))
    assert saved["response"] == "answer from b" and aux["restarts"] == 1   # 斷線前的 "lost words" 不在紀錄裡


def test_the_terminal_marks_the_lost_text_and_starts_the_retry_on_a_new_line():
    buf = io.StringIO()
    renderer = Renderer(Console(file=buf, width=100, force_terminal=False))
    notice = "lead：節點 a 串流中途斷線，0.5 秒後由節點 b 重送（第 1/2 次）"
    for e in (ev.TextDelta(text="half an ans"), ev.StreamRestart(attempt=1, node="b", reason="ConnectError: x"),
              ev.Notice(text=notice), ev.TextDelta(text="full answer"),
              ev.StreamRestart(agent="sub", attempt=1, node="b", reason="x")):   # 子 agent 的文字本來就不顯示
        renderer.handle(e)
    renderer.end_stream()
    assert buf.getvalue().splitlines() == ["half an ans", "· 上面這段回覆不完整，已作廢", f"· {notice}", "full answer"]


NODE_HARNESS = """
const log = {children: [], scrollTop: 0, scrollHeight: 0, appendChild(el) { this.children.push(el); }};
const document = {createElement: () => ({className: "", textContent: "",
  remove() { log.children.splice(log.children.indexOf(this), 1); }})};
let current = null;
function render(el) { el.pending = false; el.textContent = el.raw; }
function setTimeout(f) { f(); }
function target() { return ""; }
%s
%s
for (const e of %s) handle(e);
console.log(JSON.stringify(log.children.map(c => [c.className, c.textContent])));
"""


def test_the_web_page_removes_the_lost_text_and_shows_the_retry_in_a_new_message(tmp_path):
    """執行頁面真正的 add 與 handle（node 加最小的假 DOM）：作廢的半段回覆從畫面移除，重送的回覆另起一則。"""
    import shutil
    import subprocess

    from penna.cli.web_page import PAGE

    node = shutil.which("node")
    if node is None:
        pytest.skip("沒有 node，無法執行頁面的 JS")
    add = "function add(cls, text) {" + PAGE.split("function add(cls, text) {")[1].split("\n}\n")[0] + "\n}"
    handle = "function handle(e) {" + PAGE.split("function handle(e) {")[1].split("\nasync function ask(")[0]
    stream = [ev.TextDelta(text="half an ans"), ev.StreamRestart(attempt=1, node="b", reason="ConnectError: x"),
              ev.Notice(text="重送"), ev.TextDelta(text="full answer"),
              ev.Done(final_text="full answer", stop_reason="end_turn", turns=1)]
    script = tmp_path / "page_handle.js"
    script.write_text(NODE_HARNESS % (add, handle, json.dumps([e.to_dict() for e in stream], default=str)),
                      encoding="utf-8")
    run = subprocess.run([node, str(script)], capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert run.returncode == 0, run.stderr
    assert json.loads(run.stdout) == [["note", "重送"], ["msg md", "full answer"]]


def lead_reads_then_answers(node: str, messages: list[dict[str, Any]]) -> list[ev.Event]:
    """lead：先讀一個大檔（讓上下文超過摘要門檻），看到工具結果後回答。"""
    if messages[-1].get("role") == "tool":
        return text("lead done")
    return call("Read", {"file_path": "big.txt"}, "r1")


def compacting_agent(tmp_path, a, b):
    """舊對話約 5,000 token、大檔約 3,000 token：讀檔後才超過摘要門檻，最近一輪放得進尾段，舊對話由摘要取代。"""
    (tmp_path / "big.txt").write_text("z" * 12_000, encoding="utf-8")
    lead = FlakyNode("c", lead_reads_then_answers)
    pool = pool_of(a, b, lead, routing=RoleRouting(lead="c", compact="a"), fallback=["b"])
    agent = make_agent(tmp_path, pool.for_role("lead"), model_pool=pool, memory_select=False,
                       compaction=CompactionConfig(clear_at=6_000, summarize_at=8_000), session=Session.create(tmp_path))
    agent.scope.session.append({"role": "user", "content": "earlier request"})
    agent.scope.session.append({"role": "assistant", "content": "earlier answer " + "y" * 20_000})
    return agent, pool


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", FAILURES)
async def test_compaction_in_the_agent_loop_summarizes_on_the_fallback_node(tmp_path, failure):
    a, b, _ = nodes(failure)
    agent, _ = compacting_agent(tmp_path, a, b)
    events = await run_query(agent, "read big.txt")
    [done] = [e for e in events if isinstance(e, ev.CompactionDone) and e.kind == "summary"]
    header = agent.scope.session.messages[0]["content"]
    assert done.detail == "" and "<conversation-summary>" in header and "answer from b" in header
    assert "partial" not in header and (a.calls, b.calls) == (1, 1)              # 斷線前的字不混進摘要
    assert events[-1].final_text == "lead done"


@pytest.mark.asyncio
async def test_compaction_degrades_to_the_recent_turns_and_the_record_files_when_every_node_fails(tmp_path):
    a, b = FlakyNode("a", decide, "503", "503", "503"), FlakyNode("b", decide, "503", "503", "503")
    agent, pool = compacting_agent(tmp_path, a, b)
    events = await run_query(agent, "read big.txt")
    [done] = [e for e in events if isinstance(e, ev.CompactionDone) and e.kind == "summary"]
    session = agent.scope.session
    header = session.messages[0]["content"]
    assert done.detail.startswith("摘要失敗") and pool.slept == [0.5, 1.0] and a.calls + b.calls == 4
    assert "(摘要失敗" in header and Path(session.path).name in header             # 降級：附紀錄檔路徑
    assert [m["role"] for m in session.messages][-3:] == ["assistant", "tool", "assistant"]   # 最近一輪保留
    assert events[-1].final_text == "lead done"


def replies(reply: str) -> Decide:
    return lambda node, messages: text(reply)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", FAILURES)
async def test_memory_selection_in_the_agent_loop_picks_on_the_fallback_node(tmp_path, failure):
    from penna.context.memory import resolve_layout
    from penna.context.project import ProjectContext

    memory = resolve_layout(tmp_path).dir
    memory.mkdir(parents=True)
    (memory / "project_deploy.md").write_text("---\nname: deploy\ndescription: how to deploy the api server\n"
                                              "type: project\n---\n\nrun make deploy-staging\n", encoding="utf-8")
    (memory / "MEMORY.md").write_text("- [deploy](project_deploy.md) — how to deploy the api server\n", encoding="utf-8")
    a, b, lead = FlakyNode("a", replies("[0]"), failure), FlakyNode("b", replies("[0]")), FlakyNode("c", decide)
    pool = pool_of(a, b, lead, routing=RoleRouting(lead="c", classifier="a"), fallback=["b"])
    agent = make_agent(tmp_path, pool.for_role("lead"), model_pool=pool, memory_select=True)
    agent.use_project(ProjectContext.load(tmp_path, tmp_path / "home"))
    events = await run_query(agent, "how do I deploy the api server?")
    [selected] = [e for e in events if isinstance(e, ev.MemorySelected)]
    assert selected.method == "model" and (a.calls, b.calls) == (1, 1)    # 備援節點挑的，不是退回關鍵字評分


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", FAILURES)
async def test_a_prompt_hook_in_the_agent_loop_judges_on_the_fallback_node(tmp_path, failure):
    (tmp_path / "notes.txt").write_text("hello", encoding="utf-8")
    verdict = '{"ok": false, "reason": "backup node says no"}'
    a, b = FlakyNode("a", replies(verdict), failure), FlakyNode("b", replies(verdict))

    def lead_reads(node: str, messages: list[dict[str, Any]]) -> list[ev.Event]:
        return text("lead done") if messages[-1].get("role") == "tool" else call("Read", {"file_path": "notes.txt"}, "r1")

    pool = pool_of(a, b, FlakyNode("c", lead_reads), routing=RoleRouting(lead="c", classifier="a"), fallback=["b"])
    agent = make_agent(tmp_path, pool.for_role("lead"), model_pool=pool, memory_select=False)
    agent.services.hooks.load_settings([("s.json", {"before_tool": [{"matcher": "Read", "hooks": [
        {"type": "prompt", "prompt": "Is {{tool_name}} safe?"}]}]})])
    events = await run_query(agent, "read notes.txt")
    [result] = [e for e in events if isinstance(e, ev.ToolResult) and e.name == "Read"]
    assert result.is_error and "backup node says no" in result.content and "hello" not in result.content
    assert (a.calls, b.calls) == (1, 1)
