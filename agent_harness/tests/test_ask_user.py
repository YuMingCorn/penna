"""AskUser 工具：模型問使用者問題。核心（工具、事件、子 agent）、終端機的回答者與網頁的 /answer。"""

from __future__ import annotations

import asyncio
import json
import shutil
import subprocess

import httpx
import pytest

from agent_harness.cli import web
from agent_harness.cli.app import make_permission_prompt, make_user_asker
from agent_harness.cli.input_layer import InputRouter
from agent_harness.cli.render import Renderer
from agent_harness.cli.web_page import PAGE
from agent_harness.context.session import Session
from agent_harness.permission.engine import PermissionEngine
from agent_harness.runtime import events as ev
from agent_harness.runtime.loop import AgentContext, install_hook_runners, query
from agent_harness.tools.ask_user import MAX_OPTIONS, NO_ANSWER, NO_USER

from .fake import FakeModel, call, text
from .test_cov_cli_commands import drive, isolated_env  # noqa: F811
from .test_input_layer import make_console
from .test_web import lines, running  # noqa: F811

TIMEOUT_S = 10   # 沒有回答者時工具必須馬上回來；掛住就是 bug，不能讓測試跟著掛


def ask_call(question: str = "報表要用哪一年的資料？", options: list | None = None, id_: str = "q1"):
    args: dict = {"question": question}
    if options is not None:
        args["options"] = options
    return call("AskUser", args, id_)


def make(tmp_path, model, *, ask_user=None, mode: str = "default", subagents: bool = False):
    ctx = AgentContext(workdir=tmp_path, model=model, permissions=PermissionEngine(tmp_path, mode=mode))
    ctx.ask_user = ask_user
    if subagents:
        ctx.enable_subagents()
    return ctx, Session.create(tmp_path)


async def run(ctx, session, prompt: str = "請問使用者") -> list[ev.Event]:
    async def collect():
        return [e async for e in query(prompt, ctx=ctx, session=session)]
    return await asyncio.wait_for(collect(), TIMEOUT_S)


def tool_content(model: FakeModel, request: int = 1, tool_call_id: str = "q1") -> str:
    """模型在第 request 次請求裡看到的、某個工具呼叫的結果。"""
    return next(m["content"] for m in model.requests[request] if m.get("tool_call_id") == tool_call_id)


def recorded_events(session: Session, type_: str) -> list[dict]:
    rows = [json.loads(line) for line in session.path.read_text(encoding="utf-8").splitlines()]
    return [r["event"] for r in rows if r.get("kind") == "event" and r["event"]["type"] == type_]


class RoutedModel:
    """子 agent 的請求（系統提示裡有 subagent 那句）走 sub，其他走 lead。"""
    name = "routed"

    def __init__(self, lead: FakeModel, sub: FakeModel):
        self.lead, self.sub = lead, sub

    async def stream(self, messages, tools):
        is_sub = "subagent launched by another agent" in str(messages[0]["content"])
        async for e in (self.sub if is_sub else self.lead).stream(messages, tools):
            yield e


# ---- 沒有人可以回答（-p 單次執行）----------------------------------------------------

@pytest.mark.asyncio
async def test_without_a_callback_the_tool_returns_at_once_and_the_question_is_recorded(tmp_path):
    model = FakeModel(ask_call("用哪個版本？", ["v1", "v2"]), text("我用 v2"))
    ctx, session = make(tmp_path, model)

    events = await run(ctx, session)

    result = next(e for e in events if isinstance(e, ev.ToolResult))
    assert "沒有使用者可以回答" in result.content and not result.is_error
    assert tool_content(model) == NO_USER
    assert events[-1].final_text == "我用 v2"
    asked = next(e for e in events if isinstance(e, ev.UserQuestion))
    assert (asked.tool_call_id, asked.question, asked.options, asked.agent) == ("q1", "用哪個版本？", ["v1", "v2"], "lead")
    assert recorded_events(session, "user_question") == [
        {"type": "user_question", "agent": "lead", "tool_call_id": "q1", "question": "用哪個版本？",
         "options": ["v1", "v2"]}]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["plan", "dontAsk", "default"])
async def test_asking_the_user_needs_no_permission_in_any_mode(tmp_path, mode):
    model = FakeModel(ask_call(), text("好"))
    ctx, session = make(tmp_path, model, mode=mode)

    events = await run(ctx, session)

    assert not any(isinstance(e, ev.PermissionRequest) for e in events)
    assert tool_content(model) == NO_USER


# ---- 有回答者 --------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_the_answer_is_the_tool_result_the_model_sees_next(tmp_path):
    seen: list[ev.UserQuestion] = []

    async def answer(q: ev.UserQuestion) -> str | None:
        seen.append(q)
        return "2024 年"

    model = FakeModel(ask_call("報表要用哪一年？", ["2023 年", "2024 年"]), text("好，用 2024 年"))
    ctx, session = make(tmp_path, model, ask_user=answer)

    events = await run(ctx, session)

    assert tool_content(model) == "2024 年"
    assert [(q.tool_call_id, q.question, q.options, q.agent) for q in seen] == [
        ("q1", "報表要用哪一年？", ["2023 年", "2024 年"], "lead")]
    assert any(isinstance(e, ev.UserQuestion) for e in events)   # 同一個問題也送給事件消費端
    assert events[-1].final_text == "好，用 2024 年"


@pytest.mark.asyncio
async def test_the_question_waits_until_the_model_has_finished_its_reply(tmp_path):
    """唯讀工具會在串流中提早啟動；問使用者不行：同一輪的其他呼叫還沒處理完，也不該在模型說到一半時跳出問題。"""
    order: list[str] = []

    class SlowToFinish(FakeModel):
        async def stream(self, messages, tools):
            async for e in super().stream(messages, tools):
                yield e
            for _ in range(30):   # 呼叫的參數已經完整：給提早啟動的機會（會提早啟動的話，這段時間內就會問）
                await asyncio.sleep(0.01)
            order.append("model finished")

    async def answer(q):
        order.append("asked")
        return "好"

    # 唯讀的呼叫在「下一個呼叫開始串流」時提早啟動：AskUser 排在 Glob 前面，它就是會被提早啟動的那個
    first_turn = ask_call() + call("Glob", {"pattern": "*.nothing"}, "g1", index=1)
    ctx, session = make(tmp_path, SlowToFinish(first_turn, text("完成")), ask_user=answer)

    await run(ctx, session)

    assert order.index("model finished") < order.index("asked")


@pytest.mark.asyncio
@pytest.mark.parametrize("declined", [None, "", "   "])
async def test_no_answer_tells_the_model_the_user_declined(tmp_path, declined):
    async def answer(q):
        return declined

    model = FakeModel(ask_call(), text("我自己決定"))
    ctx, session = make(tmp_path, model, ask_user=answer)

    events = await run(ctx, session)

    assert tool_content(model) == NO_ANSWER
    assert not next(e for e in events if isinstance(e, ev.ToolResult)).is_error


@pytest.mark.asyncio
async def test_the_question_is_shown_before_the_answer_arrives(tmp_path):
    """題目要在使用者回答之前就送給消費端，否則網頁和終端機沒有東西可以回答。"""
    release = asyncio.Event()

    async def answer(q):
        await release.wait()
        return "好"

    ctx, session = make(tmp_path, FakeModel(ask_call(), text("完成")), ask_user=answer)
    stream = query("x", ctx=ctx, session=session)
    seen: list[ev.Event] = []

    async def drive():
        async for e in stream:
            seen.append(e)
            if isinstance(e, ev.UserQuestion):
                release.set()

    await asyncio.wait_for(drive(), TIMEOUT_S)
    kinds = [type(e).__name__ for e in seen]
    assert kinds.index("UserQuestion") < kinds.index("ToolResult")


@pytest.mark.asyncio
@pytest.mark.parametrize("args, complaint", [
    ({"question": "   "}, "question is required"),
    ({"question": "選哪個？", "options": ["a", "b", "c", "d", "e"]}, f"at most {MAX_OPTIONS}"),
    ({"question": "選哪個？", "options": "a,b"}, "list of strings"),
    ({"question": "選哪個？", "options": ["a", 2]}, "non-empty string"),
    ({"question": "選哪個？", "options": ["a", "  "]}, "non-empty string"),
])
async def test_bad_arguments_are_an_error_and_never_reach_the_user(tmp_path, args, complaint):
    asked: list = []

    async def answer(q):
        asked.append(q)
        return "x"

    model = FakeModel(call("AskUser", args), text("好"))
    ctx, session = make(tmp_path, model, ask_user=answer)

    events = await run(ctx, session)

    result = next(e for e in events if isinstance(e, ev.ToolResult))
    assert result.is_error and complaint in result.content
    assert asked == [] and not any(isinstance(e, ev.UserQuestion) for e in events)


@pytest.mark.asyncio
async def test_options_may_be_left_out_and_up_to_four_pass_through(tmp_path):
    seen: list[ev.UserQuestion] = []

    async def answer(q):
        seen.append(q)
        return "ok"

    four = ["甲", "乙", "丙", "丁"]
    model = FakeModel(ask_call("自由回答？", None, "q1"), ask_call("選一個？", four, "q2"), text("好"))
    ctx, session = make(tmp_path, model, ask_user=answer)

    await run(ctx, session)

    assert [(q.question, q.options) for q in seen] == [("自由回答？", []), ("選一個？", four)]


def test_the_model_is_told_when_to_use_the_tool():
    from agent_harness.tools import default_tools

    tool = default_tools().get("AskUser")
    assert tool.auto_allow and not tool.read_only and tool.parameters["required"] == ["question"]
    assert "genuinely the user's" in tool.description and "never" in tool.description and "permission" in tool.description


# ---- 子 agent、團隊成員與沒有人看的地方 ---------------------------------------------

def test_spawn_child_carries_the_callback_to_subagents_and_teammates(tmp_path):
    async def answer(q):
        return "x"

    ctx, _ = make(tmp_path, FakeModel(), ask_user=answer)

    assert ctx.spawn_child("helper").ask_user is answer
    assert ctx.spawn_child("mate", exclude_tools={"Agent"}).ask_user is answer
    assert ctx.for_workdir(tmp_path / "wt").ask_user is answer


@pytest.mark.asyncio
async def test_a_foreground_subagent_reaches_the_same_callback(tmp_path):
    seen: list[ev.UserQuestion] = []

    async def answer(q):
        seen.append(q)
        return "用藍色"

    lead = FakeModel(call("Agent", {"description": "選色", "prompt": "選一個顏色"}, "a1"), text("子 agent 說完了"))
    sub = FakeModel(ask_call("用什麼顏色？", ["藍", "紅"], "sq"), text("使用者要藍色"))
    ctx, session = make(tmp_path, RoutedModel(lead, sub), ask_user=answer, subagents=True)

    events = await run(ctx, session)

    assert [(q.question, q.options, q.agent) for q in seen] == [("用什麼顏色？", ["藍", "紅"], "sub1")]
    assert tool_content(sub, 1, "sq") == "用藍色"
    assert any(isinstance(e, ev.UserQuestion) and e.agent == "sub1" for e in events)   # 轉送上來，畫面看得到


@pytest.mark.asyncio
async def test_a_background_subagent_cannot_ask_the_user(tmp_path):
    """背景子 agent 的事件沒有人看（和權限詢問一樣不能問）：不能讓網頁卡在沒人看得到的問題上。"""
    asked: list = []

    async def answer(q):
        asked.append(q)
        return "x"

    lead = FakeModel(call("Agent", {"description": "bg", "prompt": "查", "background": True}, "a1"), text("先做別的"))
    sub = FakeModel(ask_call("要不要？", None, "sq"), text("自己決定"))
    ctx, session = make(tmp_path, RoutedModel(lead, sub), ask_user=answer, subagents=True)

    await run(ctx, session)
    rec = await ctx.background_tasks.wait("task_1", timeout=TIMEOUT_S)

    assert rec.state == "completed" and asked == []
    assert tool_content(sub, 1, "sq") == NO_USER
    await ctx.background_tasks.shutdown()


@pytest.mark.asyncio
async def test_the_agent_hook_judge_cannot_ask_the_user(tmp_path):
    asked: list = []

    async def answer(q):
        asked.append(q)
        return "x"

    model = FakeModel(ask_call("要放行嗎？", None, "jq"), text("LGTM"))
    ctx, _ = make(tmp_path, model, ask_user=answer)
    install_hook_runners(ctx)

    assert await asyncio.wait_for(ctx.hooks.agent_runner("review", {}, 3), TIMEOUT_S) == "LGTM"

    assert asked == [] and tool_content(model, 1, "jq") == NO_USER


# ---- 終端機的回答者 -------------------------------------------------------------------

def terminal(lock: asyncio.Lock | None = None):
    """真正的 InputRouter（非 TTY 的文字選單路徑），輸入用 drive 送進來。"""
    console, out = make_console()
    router = InputRouter(console, force_fallback=True)
    router._loop = asyncio.get_running_loop()
    lock = asyncio.Lock() if lock is None else lock
    return router, out, console, make_user_asker(console, Renderer(console), router, lock)


def question(text_: str = "要用哪個？", options: list[str] | None = None, agent: str = "lead") -> ev.UserQuestion:
    return ev.UserQuestion(tool_call_id="q1", question=text_, options=options or [], agent=agent)


@pytest.mark.asyncio
async def test_terminal_choosing_an_option_by_number_or_text_returns_the_option_text():
    router, out, _, ask = terminal()
    q = question("要用哪個？", ["先用 A 方案", "先用 B 方案"])

    assert await drive(router, ask(q), "2") == "先用 B 方案"
    assert await drive(router, ask(q), "先用 a 方案") == "先用 A 方案"   # 打出選項文字（不分大小寫）也算選了它
    shown = out.getvalue()
    assert "giga 想問你：要用哪個？" in shown and "先用 A 方案" in shown and "先用 B 方案" in shown


@pytest.mark.asyncio
async def test_terminal_free_text_comes_back_as_typed_with_or_without_options():
    router, _, _, ask = terminal()

    assert await drive(router, ask(question(options=["甲", "乙"])), "  都不要，用 C 方案  ") == "都不要，用 C 方案"
    assert await drive(router, ask(question()), "  用 2024 年的資料 ") == "用 2024 年的資料"


@pytest.mark.asyncio
@pytest.mark.parametrize("options", [[], ["甲", "乙"]])
@pytest.mark.parametrize("typed", [None, "   "], ids=["end-of-input", "blank"])
async def test_terminal_end_of_input_or_a_blank_answer_is_no_answer(options, typed):
    router, _, _, ask = terminal()   # 每個情況一個新的輸入層：EOF 之後輸入層會一直是 EOF

    assert await drive(router, ask(question(options=options)), typed) is None


@pytest.mark.asyncio
async def test_terminal_names_the_subagent_that_asks():
    router, out, _, ask = terminal()

    await drive(router, ask(question("可以刪掉嗎？", agent="sub1")), "不行")

    assert "sub1 想問你：可以刪掉嗎？" in out.getvalue()


@pytest.mark.asyncio
async def test_a_question_waits_for_a_permission_prompt_that_is_already_open():
    """確認與提問共用一把鎖：問題不會插進正在等使用者回答的確認提示中間。"""
    lock = asyncio.Lock()
    router, out, console, ask = terminal(lock)
    can_use_tool = make_permission_prompt(console, Renderer(console), router, lock)
    req = ev.PermissionRequest(tool_call_id="p1", tool="Bash", args={"command": "rm x"}, reason="需要確認")

    permission = asyncio.ensure_future(can_use_tool(req))
    asking = asyncio.ensure_future(ask(question("接下來怎麼做？")))
    for _ in range(50):                       # 讓兩邊都有機會跑；問題必須還在排隊
        await asyncio.sleep(0)
    assert "想問你" not in out.getvalue() and not asking.done()

    router._deliver("y")                      # 回答確認
    assert (await asyncio.wait_for(permission, 10)).allow
    for _ in range(500):
        if router._waiters:
            break
        await asyncio.sleep(0)
    router._deliver("先備份")
    assert await asyncio.wait_for(asking, 10) == "先備份"
    assert out.getvalue().index("允許？") < out.getvalue().index("想問你")


@pytest.mark.asyncio
async def test_the_permission_prompt_still_builds_its_own_lock_when_none_is_given():
    router, _, console, _ = terminal()
    can_use_tool = make_permission_prompt(console, Renderer(console), router)   # 舊的三個參數呼叫

    result = await drive(router, can_use_tool(ev.PermissionRequest(
        tool_call_id="p1", tool="Bash", args={"command": "ls"}, reason="x")), "n 不要")

    assert not result.allow and result.message == "不要"


# ---- 網頁的 /answer ------------------------------------------------------------------

async def ask_page(client: httpx.AsyncClient, *answers: dict) -> tuple[list[dict], list[httpx.Response]]:
    """像瀏覽器一樣送出 /ask；每遇到一個 user_question 或 permission_request，依序用 answers 的下一個回答它。"""
    events, replies, todo = [], [], list(answers)
    async with client.stream("POST", "/ask", content=json.dumps({"prompt": "問我"}).encode()) as r:
        assert r.status_code == 200
        async for e in lines(r):
            events.append(e)
            if e["type"] in ("user_question", "permission_request") and todo:
                body = {"id": e["tool_call_id"], **todo.pop(0)}
                replies.append(await client.post("/answer", content=json.dumps(body).encode()))
    return events, replies


@pytest.mark.asyncio
async def test_web_the_page_gets_the_question_and_the_typed_answer_reaches_the_model(running):
    app, client = await running(ask_call("報表要用哪一年？", ["2023 年", "2024 年"]), text("好，用 2024"))

    events, replies = await ask_page(client, {"answer": "  2024 年  "})

    asked = next(e for e in events if e["type"] == "user_question")
    assert (asked["question"], asked["options"], asked["tool_call_id"], asked["agent"]) == (
        "報表要用哪一年？", ["2023 年", "2024 年"], "q1", "lead")
    assert [r.status_code for r in replies] == [200]
    assert tool_content(app.ctx.model) == "2024 年"
    assert events[-1]["type"] == "done" and events[-1]["final_text"] == "好，用 2024"
    assert not app.questions and not app.pending


@pytest.mark.asyncio
async def test_web_an_unknown_or_already_answered_question_id_is_the_usual_404(running):
    app, client = await running(ask_call(), text("好"))

    assert (await client.post("/answer", content=b'{"id":"none","answer":"x"}')).status_code == 404
    _, replies = await ask_page(client, {"answer": "一次"})
    again = await client.post("/answer", content=json.dumps({"id": "q1", "answer": "兩次"}).encode())

    assert [r.status_code for r in replies] == [200] and again.status_code == 404
    assert tool_content(app.ctx.model) == "一次"


@pytest.mark.asyncio
async def test_web_a_reply_in_the_wrong_shape_does_not_answer_the_question(running):
    app, client = await running(ask_call(), text("好"))
    sent: list[int] = []

    async with client.stream("POST", "/ask", content=b'{"prompt":"x"}') as r:
        async for e in lines(r):
            if e["type"] != "user_question":
                continue
            for body in ({"allow": True}, {"answer": "   "}, {"answer": 5}, {}):   # 確認的格式、空白、非文字
                reply = await client.post("/answer", content=json.dumps({"id": "q1", **body}).encode())
                sent.append(reply.status_code)
            assert "q1" in app.questions                # 問題還在等
            final = await client.post("/answer", content=json.dumps({"id": "q1", "answer": "藍色"}).encode())
            sent.append(final.status_code)

    assert sent == [400, 400, 400, 400, 200] and tool_content(app.ctx.model) == "藍色"


@pytest.mark.asyncio
async def test_web_questions_and_permission_prompts_are_answered_in_their_own_formats(running):
    app, client = await running(ask_call("要寫在哪個檔案？", ["a.txt"], "q1"),
                                call("Write", {"file_path": "a.txt", "content": "hi"}, "w1"), text("寫好了"))

    events, replies = await ask_page(client, {"answer": "a.txt"}, {"allow": True})

    assert [r.status_code for r in replies] == [200, 200]
    kinds = [e["type"] for e in events]
    assert kinds.index("user_question") < kinds.index("permission_request")
    assert (app.workdir / "a.txt").read_text(encoding="utf-8") == "hi"
    assert tool_content(app.ctx.model, 1, "q1") == "a.txt"


@pytest.mark.asyncio
async def test_web_nobody_answering_in_time_counts_as_no_answer(running, monkeypatch):
    monkeypatch.setattr(web, "PERMISSION_TIMEOUT_S", 0.05)
    app, client = await running(ask_call(), text("我自己決定"))

    events, _ = await ask_page(client)    # 不回答

    assert tool_content(app.ctx.model) == NO_ANSWER
    assert events[-1]["final_text"] == "我自己決定" and not app.questions


@pytest.mark.asyncio
async def test_web_stop_while_a_question_waits_ends_the_run(running):
    app, client = await running(ask_call(), text("不會走到這裡"))

    async with client.stream("POST", "/ask", content=b'{"prompt":"x"}') as r:
        async for e in lines(r):
            if e["type"] == "user_question":
                assert (await client.post("/stop")).json() == {"stopped": True}

    assert app.running.done() and not app.questions
    assert len(app.ctx.model.requests) == 1       # 沒有人回答，模型不會繼續


@pytest.mark.asyncio
async def test_web_a_subagents_question_reaches_the_page(running):
    app, client = await running()
    lead = FakeModel(call("Agent", {"description": "選色", "prompt": "選一個顏色"}, "a1"), text("子 agent 說完了"))
    sub = FakeModel(ask_call("用什麼顏色？", ["藍", "紅"], "sq"), text("好"))
    app.ctx.model = RoutedModel(lead, sub)
    app.ctx.enable_subagents()

    events, replies = await ask_page(client, {"answer": "藍"})

    asked = next(e for e in events if e["type"] == "user_question")
    assert (asked["agent"], asked["question"], asked["tool_call_id"]) == ("sub1", "用什麼顏色？", "sq")
    assert [r.status_code for r in replies] == [200] and tool_content(sub, 1, "sq") == "藍"


def test_web_page_script_is_valid_and_shows_questions_from_every_agent(tmp_path):
    """沒有測試會真的執行頁面的 JS：至少檢查整段 script 語法正確（壞了整頁都不能用），
    而且 user_question 和 permission_request 一樣不被「只顯示 lead 的事件」那一行擋掉。"""
    assert 'e.type !== "permission_request" && e.type !== "user_question"' in PAGE
    assert 'case "user_question"' in PAGE and "/answer" in PAGE
    node = shutil.which("node")
    if node is None:
        pytest.skip("沒有 node，略過 JS 語法檢查")
    script = PAGE.split('<script nonce="__NONCE__">')[1].split("</script>")[0].replace("__MAX_MB__", "50")
    path = tmp_path / "page.js"
    path.write_text(script, encoding="utf-8")
    check = subprocess.run([node, "--check", str(path)], capture_output=True, text=True, timeout=60)
    assert check.returncode == 0, check.stderr


# ---- giga 的兩個進入點：-p 沒有人可以回答，互動模式問得到人 ----------------------------------

class CliModel(FakeModel):
    base_url = "http://127.0.0.1:8080/v1"

    async def resolve_name(self):
        return "fake"

    async def probe_context_window(self):
        return 64_000


def patch_build(monkeypatch, work, model):
    """amain 用假模型：其餘照真的流程（信任閘門、輸出格式、互動迴圈）。"""
    from agent_harness.cli import app as cli_app
    from agent_harness.context.config import Config
    from agent_harness.context.project import ProjectContext

    cfg = Config.from_env()
    cfg.workdir, cfg.team, cfg.browser, cfg.context_tokens = work, False, False, 128_000
    ctx = AgentContext(workdir=work, model=model, permissions=PermissionEngine(work, mode="default"))
    ctx.use_project(ProjectContext.load(work))
    monkeypatch.setattr(cli_app, "build", lambda args, console: (ctx, Session.create(work, persist=False), cfg))
    monkeypatch.setattr(cli_app, "setup_windows_console", lambda: None)
    return cli_app, ctx


@pytest.mark.asyncio
async def test_single_shot_print_mode_never_waits_for_an_answer(isolated_env, monkeypatch, capsys):
    model = CliModel(ask_call("要用哪一年？", ["2023", "2024"]), text("沒人回答，我用 2024"))
    cli_app, ctx = patch_build(monkeypatch, isolated_env, model)

    rc = await asyncio.wait_for(cli_app.amain(["-p", "問我", "--workdir", str(isolated_env), "--trust",
                                               "--output-format", "stream-json"]), TIMEOUT_S * 3)

    out = [json.loads(line) for line in capsys.readouterr().out.strip().splitlines()]
    assert rc == 0 and ctx.ask_user is None
    assert next(e for e in out if e["type"] == "user_question")["options"] == ["2023", "2024"]
    assert "沒有使用者可以回答" in next(e for e in out if e["type"] == "tool_result")["content"]
    assert out[-1]["type"] == "done" and out[-1]["final_text"] == "沒人回答，我用 2024"


@pytest.mark.asyncio
async def test_interactive_terminal_asks_the_person_at_the_keyboard(isolated_env, monkeypatch, capsys):
    model = CliModel(ask_call("要用哪一年？", ["2023", "2024"]), text("好，用 2024"))
    cli_app, ctx = patch_build(monkeypatch, isolated_env, model)
    scripted = iter(["報表", "/exit"])
    asked: list[tuple[str, list[str], bool]] = []

    class ScriptedRouter(InputRouter):
        def start(self):
            self._started = True

        async def next_prompt(self):
            try:
                return next(scripted)
            except StopIteration:
                raise EOFError

        async def ask_choice(self, prompt, choices, *, default=None, allow_free_text=False):
            asked.append((prompt, [c.resolved_value() for c in choices], allow_free_text))
            return "2024" if "你的回答" in prompt else "n"   # 確認提示一律拒絕：問錯地方時測試失敗，而不是無限重問

    monkeypatch.setattr(cli_app, "InputRouter", ScriptedRouter)

    rc = await asyncio.wait_for(cli_app.amain(["--workdir", str(isolated_env), "--trust"]), TIMEOUT_S * 3)

    assert rc == 0 and ctx.ask_user is not None
    assert [(options, free) for _, options, free in asked] == [(["2023", "2024"], True)]
    assert tool_content(model) == "2024"
    assert "giga 想問你：要用哪一年？" in capsys.readouterr().out
