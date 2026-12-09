"""六種權限模式的行為測試：dontAsk（要詢問的一律拒絕）、auto（分類器判定）、
bypassPermissions（別名與規則優先）、plan／acceptEdits 仍照舊，以及 /mode、/plan、/build 的還原。"""

from __future__ import annotations

import asyncio

import pytest

from penna.runtime import events as ev
from penna.model.classifier import PermissionClassifier, context_window, parse_verdict
from penna.cli.commands import App, dispatch
from penna.context.project import ProjectContext
from penna.runtime.loop import PermissionResult, query
from penna.permission.engine import MODE_LABELS, MODES, Decision, mode_table
from penna.permission.modes import normalize_mode
from penna.cli.render import Renderer
from penna.context.session import Session
from penna.task.store import TaskStore

from .fake import FakeModel, call, text
from .agent_factory import make_agent, scoped_engine



def eng(tmp_path, mode="default", allow=(), ask=(), deny=()):
    return scoped_engine(tmp_path, mode, allow, ask, deny)


def _tool(name):
    from penna.tools import default_tools
    return default_tools().get(name)


# ---- 模式名稱與說明 -----------------------------------------------------
def test_six_modes_and_labels():
    assert MODES == ("default", "acceptEdits", "plan", "bypassPermissions", "dontAsk", "auto")
    assert set(MODE_LABELS) == set(MODES)
    table = mode_table()
    for m in MODES:
        assert m in table and MODE_LABELS[m] in table
    assert normalize_mode("bypass") == "bypassPermissions"
    assert normalize_mode("dontAsk") == "dontAsk"


# ---- dontAsk：要詢問的一律拒絕（同 Claude Code）-------------------------
def test_dont_ask_denies_what_would_ask_and_names_the_mode(tmp_path):
    e = eng(tmp_path, "dontAsk")
    d = e.check(_tool("Bash"), {"command": "make"})
    assert d.verdict == "deny" and d.source == "mode" and not d.record
    assert "denied because the session is in dontAsk mode" in d.reason
    assert "執行可能修改系統的指令" in d.reason            # 原本要問的理由留給模型看
    assert e.check(_tool("Write"), {"file_path": "a.py", "content": ""}).verdict == "deny"
    assert e.check(_tool("WebFetch"), {"url": "https://example.com"}).verdict == "deny"


def test_dont_ask_still_runs_what_never_asked_and_what_an_allow_rule_covers(tmp_path):
    e = eng(tmp_path, "dontAsk", allow=["Bash(make:*)", "Edit(src/**)"])
    assert e.check(_tool("Bash"), {"command": "make test"}).verdict == "allow"
    assert e.check(_tool("Bash"), {"command": "git status"}).verdict == "allow"
    assert e.check(_tool("Read"), {"file_path": "a.py"}).verdict == "allow"
    assert e.check(_tool("Write"), {"file_path": "src/a.py", "content": ""}).verdict == "allow"
    assert e.check(_tool("Write"), {"file_path": "docs/a.md", "content": ""}).verdict == "deny"


def test_dont_ask_denies_ask_rules_and_opaque_commands_instead_of_prompting(tmp_path):
    e = eng(tmp_path, "dontAsk", allow=["Bash"], ask=["Bash(git push:*)"])
    assert e.check(_tool("Bash"), {"command": "git push origin main"}).verdict == "deny"
    assert e.check(_tool("Bash"), {"command": 'bash -c "echo hi"'}).verdict == "deny"


def test_dont_ask_keeps_the_hard_deny_list_and_deny_rules_as_they_were(tmp_path):
    e = eng(tmp_path, "dontAsk")
    assert e.check(_tool("Bash"), {"command": "sudo make"}).verdict == "deny"
    e2 = eng(tmp_path, "dontAsk", deny=["Bash(git push:*)"])
    d = e2.check(_tool("Bash"), {"command": "git push origin main"})
    assert d.verdict == "deny" and d.source == "rule"       # 命中規則的拒絕不被改寫成模式拒絕


@pytest.mark.asyncio
async def test_dont_ask_never_prompts_and_the_model_gets_a_clear_refusal(tmp_path):
    """dontAsk 不留 PermissionRequest：模型看到的錯誤說明是模式拒絕，不是「使用者拒絕」。"""
    model = FakeModel(call("Bash", {"command": "make"}, id_="t1"), text("完成"))
    perms = eng(tmp_path, "dontAsk")
    ctx = make_agent(tmp_path, model, permissions=perms, session=Session.create(tmp_path))
    asked = []

    async def can_use(req):
        asked.append(req)
        return PermissionResult(True)

    events = [e async for e in query("build it", ctx, can_use_tool=can_use)]
    assert asked == [] and not any(isinstance(e, ev.PermissionRequest) for e in events)
    decisions = [e for e in events if isinstance(e, ev.PermissionDecision)]
    assert [(d.tool, d.verdict, d.source) for d in decisions] == [("Bash", "deny", "mode")]
    result = next(e for e in events if isinstance(e, ev.ToolResult))
    assert result.is_error and "dontAsk mode" in result.content
    assert isinstance(events[-1], ev.Done) and events[-1].stop_reason == "end_turn"


# ---- auto：分類器決定 ---------------------------------------------------
class StubClassifier:
    def __init__(self, verdict="allow", reason="符合使用者要求", error=None):
        self.verdict, self.reason, self.error = verdict, reason, error
        self.seen: list[tuple[str, dict, list[dict]]] = []

    async def classify(self, tool, args, context):
        self.seen.append((tool.name, args, list(context)))
        if self.error:
            raise self.error
        return self.verdict, self.reason


@pytest.mark.asyncio
async def test_auto_uses_classifier_for_asks_only(tmp_path):
    e = eng(tmp_path, "auto")
    stub = StubClassifier("allow")
    e.engine.classifier = stub
    d = await e.check_async(_tool("Bash"), {"command": "pip install httpx"}, [{"role": "user", "content": "裝 httpx"}])
    assert (d.verdict, d.source) == ("allow", "classifier")
    assert stub.seen[0][0] == "Bash" and stub.seen[0][2] == [{"role": "user", "content": "裝 httpx"}]
    # 唯讀呼叫 default 就是 allow，不會浪費分類器
    d2 = await e.check_async(_tool("Read"), {"file_path": "x.py"})
    assert d2.verdict == "allow" and d2.source != "classifier"
    assert len(stub.seen) == 1
    # deny 規則優先，也不會問分類器
    e3 = eng(tmp_path, "auto", deny=["Bash(rm:*)"])
    e3.engine.classifier = stub
    assert (await e3.check_async(_tool("Bash"), {"command": "rm -rf build"})).verdict == "deny"
    assert len(stub.seen) == 1


@pytest.mark.asyncio
async def test_auto_classifier_deny_and_ask(tmp_path):
    e = eng(tmp_path, "auto")
    e.engine.classifier = StubClassifier("deny", "與請求無關")
    d = await e.check_async(_tool("Write"), {"file_path": "a.py", "content": "x"})
    assert (d.verdict, d.reason) == ("deny", "與請求無關")
    e.engine.classifier = StubClassifier("ask", "不確定")
    assert (await e.check_async(_tool("Write"), {"file_path": "a.py", "content": "x"})).verdict == "ask"


@pytest.mark.asyncio
async def test_auto_without_classifier_asks(tmp_path):
    e = eng(tmp_path, "auto")
    assert (await e.check_async(_tool("Bash"), {"command": "make"})).verdict == "ask"


@pytest.mark.asyncio
async def test_auto_pauses_after_repeated_failures_then_retries(tmp_path):
    """連續失敗 classifier_fail_limit 次 → 暫停（改回詢問）；暫停期满再試一次。"""
    clock = {"t": 1000.0}
    e = eng(tmp_path, "auto")
    e.engine.classifier_retry_after = 60.0
    e.engine._clock = lambda: clock["t"]
    e.engine.classifier = StubClassifier(error=RuntimeError("model down"))
    d = await e.check_async(_tool("Bash"), {"command": "make"})
    assert d.verdict == "ask" and "分類器失敗" in d.reason
    assert len(e.engine.classifier.seen) == 1
    # 第二次失敗後進入暫停
    d2 = await e.check_async(_tool("Bash"), {"command": "make"})
    assert "暫停" in d2.reason
    assert len(e.engine.classifier.seen) == 2
    # 暫停期間不再打模型
    clock["t"] += 30
    d3 = await e.check_async(_tool("Bash"), {"command": "make"})
    assert d3.verdict == "ask" and "暫停中" in d3.reason
    assert len(e.engine.classifier.seen) == 2
    # 暫停期满後再試；成功就重置
    clock["t"] += 40
    e.engine.classifier = StubClassifier("allow")
    d4 = await e.check_async(_tool("Bash"), {"command": "make"})
    assert d4.verdict == "allow" and e.engine._classifier_failures == 0 and e.engine._classifier_paused_until == 0.0


@pytest.mark.asyncio
async def test_auto_fail_limit_zero_never_pauses(tmp_path):
    e = eng(tmp_path, "auto")
    e.engine.classifier_fail_limit = 0
    e.engine.classifier = StubClassifier(error=RuntimeError("down"))
    for _ in range(4):
        assert (await e.check_async(_tool("Bash"), {"command": "make"})).verdict == "ask"
    assert len(e.engine.classifier.seen) == 4


@pytest.mark.asyncio
async def test_auto_classifier_cancel_propagates(tmp_path):
    e = eng(tmp_path, "auto")

    class Hanging:
        async def classify(self, tool, args, context):
            await asyncio.sleep(5)

    e.engine.classifier = Hanging()
    task = asyncio.create_task(e.check_async(_tool("Bash"), {"command": "make"}))
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


# ---- 分類器解析與上下文 -------------------------------------------------
def test_parse_verdict_variants():
    assert parse_verdict("ALLOW runs the tests the user asked for") == ("allow", "runs the tests the user asked for")
    assert parse_verdict("ALLOW: git status") == ("allow", "git status")
    assert parse_verdict("DENY 會刪除工作區外的檔案") == ("deny", "會刪除工作區外的檔案")
    assert parse_verdict("I think the answer is ASK") == ("ask", "")
    assert parse_verdict("ALLOW\nthen later: DENY too risky") == ("deny", "too risky")
    with pytest.raises(ValueError):
        parse_verdict("maybe?")


def test_context_window_keeps_recent_user_and_assistant():
    msgs = [{"role": "user", "content": "a" * 3000}, {"role": "tool", "tool_call_id": "t", "content": "x"},
            {"role": "assistant", "content": "好的"}, {"role": "user", "content": ""}]
    out = context_window(msgs)
    assert [m["role"] for m in out] == ["user", "assistant"]
    assert len(out[0]["content"]) < 3000 and out[0]["content"].endswith("…")
    assert context_window([]) == []


class ScriptedClassifierModel:
    """最接近真實的分類器測試：模型只吐 TextDelta，且只讀一半就中斷也要能收尾。"""
    name = "fake"

    def __init__(self, reply: str, *, usage: bool = True):
        self.reply, self.usage, self.requests = reply, usage, []

    async def stream(self, messages, tools):
        self.requests.append(messages)
        yield ev.TextDelta(text=self.reply)
        if self.usage:
            yield ev.Usage(prompt_tokens=5, completion_tokens=2, total_tokens=7)


@pytest.mark.asyncio
async def test_classifier_end_to_end(tmp_path):
    used: list[tuple[int, int]] = []
    model = ScriptedClassifierModel("ALLOW 使用者要求跑測試")
    c = PermissionClassifier(model, timeout=5, on_usage=lambda p, n: used.append((p, n)))
    e = eng(tmp_path, "auto")
    e.engine.classifier = c
    d = await e.check_async(_tool("Bash"), {"command": "pytest -q"}, [{"role": "user", "content": "跑測試"}])
    assert d.verdict == "allow" and "使用者要求跑測試" in d.reason
    assert used == [(5, 2)]
    assert model.requests[0][0]["role"] == "system"
    assert "Bash" in model.requests[0][-1]["content"]


@pytest.mark.asyncio
async def test_classifier_timeout_falls_back_to_ask(tmp_path):
    class Slow:
        name = "fake"

        async def stream(self, messages, tools):
            await asyncio.sleep(5)
            yield ev.TextDelta(text="ALLOW")

    e = eng(tmp_path, "auto")
    e.engine.classifier = PermissionClassifier(Slow(), timeout=0.05)
    d = await e.check_async(_tool("Bash"), {"command": "make"})
    assert d.verdict == "ask" and "分類器失敗" in d.reason


@pytest.mark.asyncio
async def test_classifier_unparsable_output_asks(tmp_path):
    e = eng(tmp_path, "auto")
    e.engine.classifier = PermissionClassifier(ScriptedClassifierModel("我不確定"), timeout=5)
    d = await e.check_async(_tool("Bash"), {"command": "make"})
    assert d.verdict == "ask" and "分類器失敗" in d.reason


# ---- /mode、/plan、/build 的模式切換 ------------------------------------
def make_app(tmp_path, mode="default"):
    """自己組一個 App（不去改 test_commands.py 的 make_app，避免同檔衝突）。"""
    import io

    from rich.console import Console

    perms = eng(tmp_path, mode)
    ctx = make_agent(tmp_path, FakeModel(), permissions=perms, session=Session.create(tmp_path, persist=False))
    ctx.use_project(ProjectContext.load(tmp_path))
    ctx.use_tasks(TaskStore.for_workdir(tmp_path, "test"), 0)
    console = Console(force_terminal=False, width=120, file=io.StringIO())
    app = App(console=console, agent=ctx, renderer=Renderer(console), cfg=None)
    return app, console


@pytest.mark.asyncio
async def test_mode_command_lists_six_modes(tmp_path):
    app, console = make_app(tmp_path)
    await dispatch("/mode", app)
    text_out = console.file.getvalue()
    assert "目前權限模式：default" in text_out
    for m in MODES:
        assert m in text_out
    await dispatch("/mode dontAsk", app)
    assert app.agent.config.mode == "dontAsk"
    await dispatch("/mode bypass", app)          # 舊名稱仍可用
    assert app.agent.config.mode == "bypassPermissions"
    await dispatch("/mode nope", app)
    assert app.agent.config.mode == "bypassPermissions"


@pytest.mark.asyncio
async def test_build_restores_the_mode_before_plan(tmp_path):
    """/build 要還原 /plan 之前的模式，不會一律掉回 default。"""
    app, console = make_app(tmp_path, mode="auto")
    await dispatch("/plan 做點事", app)
    assert app.agent.config.mode == "plan"
    assert app.agent.config.pre_plan_mode == "auto"
    await dispatch("/build 開始", app)
    assert app.agent.config.mode == "auto"
    assert app.agent.config.pre_plan_mode is None
    # 沒走 /plan 直接 /build：模式不動
    app2, _ = make_app(tmp_path, mode="acceptEdits")
    await dispatch("/build 開始", app2)
    assert app2.agent.config.mode == "acceptEdits"


@pytest.mark.asyncio
async def test_permissions_command_shows_mode_meaning(tmp_path):
    app, console = make_app(tmp_path, mode="dontAsk")
    await dispatch("/permissions", app)
    shown = "".join(console.file.getvalue().split())      # 說明很長，終端寬度不夠時會折行：忽略空白與換行再比
    assert "".join(MODE_LABELS["dontAsk"].split()) in shown
    assert "一律拒絕" in shown and "ask規則" in shown


# ---- 團隊成員的模式切換仍正確 ------------------------------------------
def test_decision_record_defaults_false():
    assert Decision("allow").record is False


@pytest.mark.asyncio
async def test_auto_mode_agent_loop_end_to_end(tmp_path):
    """整條迴路：auto 模式 + 分類器放行 → 工具真的執行，並留下 classifier 來源的記錄。"""
    (tmp_path / "a.txt").write_text("hello\n", encoding="utf-8")
    model = FakeModel(call("Bash", {"command": "pip install x"}, id_="t1"), text("done"))
    perms = eng(tmp_path, "auto")
    perms.engine.classifier = StubClassifier("allow", "使用者要裝套件")
    ctx = make_agent(tmp_path, model, permissions=perms, session=Session.create(tmp_path))
    s = ctx.scope.session
    events = [e async for e in query("裝 httpx", ctx)]
    decisions = [e for e in events if isinstance(e, ev.PermissionDecision)]
    assert [(d.verdict, d.source) for d in decisions] == [("allow", "classifier")]
    assert isinstance(events[-1], ev.Done)
