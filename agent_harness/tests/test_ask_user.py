"""AskUser 工具：一次問 1 到 4 題，每題有短標題、帶說明的選項、可多選；回答以 JSON 回給模型。
核心（工具、事件、子 agent）、終端機文字路徑的回答者與網頁的 /answer。TTY 選單在 test_ask_form.py，網頁卡片在 test_ask_web_card.py。"""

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
from agent_harness.tools.ask_user import MAX_HEADER_CHARS, MAX_OPTIONS, MAX_QUESTIONS, NO_USER

from .fake import FakeModel, call, text
from .test_cov_cli_commands import drive, isolated_env  # noqa: F811
from .test_input_layer import make_console
from .test_web import lines, running  # noqa: F811

TIMEOUT_S = 10   # 沒有回答者時工具必須馬上回來；掛住就是 bug，不能讓測試跟著掛

YEAR = {"header": "年度", "question": "報表要用哪一年的資料？",
        "options": [{"label": "2023 年", "description": "去年的完整資料"},
                    {"label": "2024 年", "description": "今年到目前為止"}]}
FORMAT = {"header": "格式", "question": "要輸出哪些格式？", "multi_select": True,
          "options": [{"label": "Excel", "description": "可以再計算"}, {"label": "PDF", "description": "適合列印"},
                      {"label": "CSV", "description": "給其他系統匯入"}]}
NOTE = {"header": "備註", "question": "還有什麼要交代的？"}


def ask_call(*questions: dict, id_: str = "q1"):
    return call("AskUser", {"questions": list(questions or [YEAR])}, id_)


def answer(header: str, question: str, selected=(), text_: str | None = None, skipped: bool = False):
    return ev.QuestionAnswer(header=header, question=question, selected=list(selected), text=text_, skipped=skipped)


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


def tool_answers(model: FakeModel, request: int = 1, tool_call_id: str = "q1") -> list[dict]:
    return json.loads(tool_content(model, request, tool_call_id))["answers"]


def sent_tools(model: FakeModel, request: int = 0) -> set[str]:
    return {t["function"]["name"] for t in model.tools[request]}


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
    model = FakeModel(ask_call(YEAR, NOTE), text("我用 2024"))
    ctx, session = make(tmp_path, model)

    events = await run(ctx, session)

    result = next(e for e in events if isinstance(e, ev.ToolResult))
    assert "沒有使用者可以回答" in result.content and not result.is_error
    assert tool_content(model) == NO_USER
    assert events[-1].final_text == "我用 2024"
    asked = next(e for e in events if isinstance(e, ev.UserQuestion))
    assert (asked.tool_call_id, asked.agent) == ("q1", "lead")
    assert [(q.header, q.question, q.multi_select) for q in asked.questions] == [
        ("年度", "報表要用哪一年的資料？", False), ("備註", "還有什麼要交代的？", False)]
    assert [(o.label, o.description) for o in asked.questions[0].options] == [
        ("2023 年", "去年的完整資料"), ("2024 年", "今年到目前為止")]
    assert asked.questions[1].options == []
    assert recorded_events(session, "user_question") == [{
        "type": "user_question", "agent": "lead", "tool_call_id": "q1",
        "questions": [
            {"header": "年度", "question": "報表要用哪一年的資料？", "multi_select": False,
             "options": [{"label": "2023 年", "description": "去年的完整資料"},
                         {"label": "2024 年", "description": "今年到目前為止"}]},
            {"header": "備註", "question": "還有什麼要交代的？", "multi_select": False, "options": []}]}]


@pytest.mark.asyncio
async def test_print_mode_does_not_offer_the_tool_but_a_call_still_gets_the_fallback_result(tmp_path):
    """沒有回答者時（-p）AskUser 不在送給模型的工具清單裡；模型照樣呼叫它時，還是得到「沒有使用者可以回答」。"""
    model = FakeModel(ask_call(), text("好"))
    ctx, session = make(tmp_path, model)

    await run(ctx, session)

    assert "AskUser" not in sent_tools(model, 0) and "AskUser" not in sent_tools(model, 1)
    assert "Read" in sent_tools(model, 0)
    assert tool_content(model) == NO_USER


@pytest.mark.asyncio
async def test_an_interactive_session_offers_the_tool(tmp_path):
    async def reply(q):
        return [answer("年度", q.questions[0].question, ["2024 年"])]

    model = FakeModel(text("好"))
    ctx, session = make(tmp_path, model, ask_user=reply)

    await run(ctx, session)

    assert "AskUser" in sent_tools(model, 0)


def test_the_context_view_counts_only_the_tools_that_are_sent(tmp_path):
    """/context 估的工具大小要和真的送出去的一致：沒有回答者時不含 AskUser。"""
    from agent_harness.cli.views import context_parts

    ctx, session = make(tmp_path, FakeModel())
    without = {p.label: p.tokens for p in context_parts(ctx, session)}["系統工具"]

    async def reply(q):
        return None

    ctx.ask_user = reply
    with_asker = {p.label: p.tokens for p in context_parts(ctx, session)}["系統工具"]

    assert with_asker > without


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["plan", "dontAsk", "default"])
async def test_asking_the_user_needs_no_permission_in_any_mode(tmp_path, mode):
    model = FakeModel(ask_call(), text("好"))
    ctx, session = make(tmp_path, model, mode=mode)

    events = await run(ctx, session)

    assert not any(isinstance(e, ev.PermissionRequest) for e in events)
    assert tool_content(model) == NO_USER


# ---- 有回答者：回答是結構化的 JSON ---------------------------------------------------------

@pytest.mark.asyncio
async def test_the_answers_come_back_to_the_model_as_json_per_question(tmp_path):
    seen: list[ev.UserQuestion] = []

    async def reply(q: ev.UserQuestion):
        seen.append(q)
        return [answer("年度", "報表要用哪一年的資料？", ["2024 年"]),
                answer("格式", "要輸出哪些格式？", ["Excel", "CSV"], "還要一份摘要"),
                answer("備註", "還有什麼要交代的？", text_="金額用千元")]

    model = FakeModel(ask_call(YEAR, FORMAT, NOTE), text("好，用 2024 年"))
    ctx, session = make(tmp_path, model, ask_user=reply)

    events = await run(ctx, session)

    assert json.loads(tool_content(model)) == {"answers": [
        {"header": "年度", "question": "報表要用哪一年的資料？", "selected": ["2024 年"], "text": None, "skipped": False},
        {"header": "格式", "question": "要輸出哪些格式？", "selected": ["Excel", "CSV"], "text": "還要一份摘要",
         "skipped": False},
        {"header": "備註", "question": "還有什麼要交代的？", "selected": [], "text": "金額用千元", "skipped": False}]}
    assert [(q.header, q.multi_select) for q in seen[0].questions] == [("年度", False), ("格式", True), ("備註", False)]
    assert seen[0].agent == "lead" and seen[0].tool_call_id == "q1"
    assert any(isinstance(e, ev.UserQuestion) for e in events)   # 同一個問題也送給事件消費端
    assert events[-1].final_text == "好，用 2024 年"


@pytest.mark.asyncio
async def test_chinese_text_stays_readable_in_the_json(tmp_path):
    async def reply(q):
        return [answer("年度", "報表要用哪一年的資料？", ["2024 年"])]

    model = FakeModel(ask_call(), text("好"))
    ctx, session = make(tmp_path, model, ask_user=reply)

    await run(ctx, session)

    assert "2024 年" in tool_content(model) and "\\u" not in tool_content(model)


@pytest.mark.asyncio
async def test_a_skipped_question_is_marked_skipped_and_the_rest_still_count(tmp_path):
    async def reply(q):
        return [answer("年度", "報表要用哪一年的資料？", ["2023 年"]),
                answer("備註", "還有什麼要交代的？", skipped=True)]

    model = FakeModel(ask_call(YEAR, NOTE), text("好"))
    ctx, session = make(tmp_path, model, ask_user=reply)

    events = await run(ctx, session)

    assert tool_answers(model) == [
        {"header": "年度", "question": "報表要用哪一年的資料？", "selected": ["2023 年"], "text": None, "skipped": False},
        {"header": "備註", "question": "還有什麼要交代的？", "selected": [], "text": None, "skipped": True}]
    assert not next(e for e in events if isinstance(e, ev.ToolResult)).is_error


@pytest.mark.asyncio
@pytest.mark.parametrize("declined", [None, []], ids=["none", "empty-list"])
async def test_no_answer_at_all_skips_every_question(tmp_path, declined):
    async def reply(q):
        return declined

    model = FakeModel(ask_call(YEAR, NOTE), text("我自己決定"))
    ctx, session = make(tmp_path, model, ask_user=reply)

    events = await run(ctx, session)

    assert [(a["header"], a["selected"], a["text"], a["skipped"]) for a in tool_answers(model)] == [
        ("年度", [], None, True), ("備註", [], None, True)]
    assert not next(e for e in events if isinstance(e, ev.ToolResult)).is_error


@pytest.mark.asyncio
async def test_an_answer_that_names_no_choice_and_no_text_counts_as_skipped(tmp_path):
    """回答者回了空的回答（沒選、沒字、也沒標略過）：模型看到的是略過，不是一個空的回答。"""
    async def reply(q):
        return [answer("年度", "報表要用哪一年的資料？", text_="   ")]

    model = FakeModel(ask_call(), text("好"))
    ctx, session = make(tmp_path, model, ask_user=reply)

    await run(ctx, session)

    assert tool_answers(model)[0]["skipped"] is True and tool_answers(model)[0]["text"] is None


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

    async def reply(q):
        order.append("asked")
        return [answer("年度", "報表要用哪一年的資料？", ["2024 年"])]

    # 唯讀的呼叫在「下一個呼叫開始串流」時提早啟動：AskUser 排在 Glob 前面，它就是會被提早啟動的那個
    first_turn = ask_call() + call("Glob", {"pattern": "*.nothing"}, "g1", index=1)
    ctx, session = make(tmp_path, SlowToFinish(first_turn, text("完成")), ask_user=reply)

    await run(ctx, session)

    assert order.index("model finished") < order.index("asked")


@pytest.mark.asyncio
async def test_the_question_is_shown_before_the_answer_arrives(tmp_path):
    """題目要在使用者回答之前就送給消費端，否則網頁和終端機沒有東西可以回答。"""
    release = asyncio.Event()

    async def reply(q):
        await release.wait()
        return [answer("年度", "報表要用哪一年的資料？", ["2024 年"])]

    ctx, session = make(tmp_path, FakeModel(ask_call(), text("完成")), ask_user=reply)
    stream = query("x", ctx=ctx, session=session)
    seen: list[ev.Event] = []

    async def drive_stream():
        async for e in stream:
            seen.append(e)
            if isinstance(e, ev.UserQuestion):
                release.set()

    await asyncio.wait_for(drive_stream(), TIMEOUT_S)
    kinds = [type(e).__name__ for e in seen]
    assert kinds.index("UserQuestion") < kinds.index("ToolResult")


# ---- 在工具的邊界檢查輸入：錯誤訊息要讓模型看得懂、改得了 ------------------------------

def q_with(**changes) -> dict:
    return {**YEAR, **changes}


BAD_INPUTS = [
    ({}, "missing required argument(s): questions"),       # 執行器先擋下少了必填欄位的呼叫
    ({"questions": None}, "questions is required"),
    ({"questions": []}, "at least 1 question"),
    ({"questions": "年度"}, "questions must be a list"),
    ({"questions": [YEAR] * 5}, f"at most {MAX_QUESTIONS} questions"),
    ({"questions": ["報表要用哪一年？"]}, "questions[0] must be an object"),
    ({"question": "舊格式？", "options": ["a", "b"]}, "missing required argument(s): questions"),   # 舊的單題格式不再接受
    ({"questions": [q_with(header="")]}, "questions[0].header is required"),
    ({"questions": [q_with(header="這個標題真的太長了超過十二個字")]}, f"longer than {MAX_HEADER_CHARS}"),
    ({"questions": [q_with(header="甲"), q_with(header="甲")]}, "same header"),
    ({"questions": [q_with(question="   ")]}, "questions[0].question is required"),
    ({"questions": [q_with(options="a,b")]}, "questions[0].options must be a list"),
    ({"questions": [q_with(options=[{"label": str(i)} for i in range(MAX_OPTIONS + 1)])]},
     f"at most {MAX_OPTIONS} options"),
    ({"questions": [q_with(options=["2023", "2024"])]}, "questions[0].options[0] must be an object"),
    ({"questions": [q_with(options=[{"description": "沒有標籤"}])]}, "questions[0].options[0].label is required"),
    ({"questions": [q_with(options=[{"label": "  "}])]}, "questions[0].options[0].label is required"),
    ({"questions": [q_with(options=[{"label": "甲", "description": 5}])]}, "options[0].description must be text"),
    ({"questions": [q_with(options=[{"label": "甲"}, {"label": "甲"}])]}, "same label"),
    ({"questions": [q_with(options=[{"label": "Excel"}, {"label": "excel"}])]}, "same label"),   # 只差大小寫：打字選項時分不出來
    ({"questions": [q_with(multi_select="maybe")]}, "multi_select must be true or false"),
    ({"questions": [q_with(multi_select=True, options=[{"label": "甲"}])]}, "multi_select needs at least 2 options"),
    ({"questions": [q_with(multi_select=True, options=[])]}, "multi_select needs at least 2 options"),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("args, complaint", BAD_INPUTS)
async def test_bad_arguments_are_an_error_and_never_reach_the_user(tmp_path, args, complaint):
    asked: list = []

    async def reply(q):
        asked.append(q)
        return None

    model = FakeModel(call("AskUser", args), text("好"))
    ctx, session = make(tmp_path, model, ask_user=reply)

    events = await run(ctx, session)

    result = next(e for e in events if isinstance(e, ev.ToolResult))
    assert result.is_error and complaint in result.content
    assert asked == [] and not any(isinstance(e, ev.UserQuestion) for e in events)


@pytest.mark.asyncio
async def test_options_are_optional_and_the_limits_are_inclusive(tmp_path):
    seen: list[ev.UserQuestion] = []

    async def reply(q):
        seen.append(q)
        return None

    four = [{"label": f"選項{i}", "description": ""} for i in range(MAX_OPTIONS)]
    twelve = "十二個字的標題剛好到這裡"
    assert len(twelve) == MAX_HEADER_CHARS
    many = [{"header": f"題{i}", "question": f"第 {i} 題？"} for i in range(MAX_QUESTIONS)]
    model = FakeModel(ask_call(NOTE, id_="q1"),
                      ask_call({"header": twelve, "question": "選一個？", "options": four, "multi_select": True}, id_="q2"),
                      ask_call(*many, id_="q3"), text("好"))
    ctx, session = make(tmp_path, model, ask_user=reply)

    await run(ctx, session)

    assert [len(q.questions) for q in seen] == [1, 1, MAX_QUESTIONS]
    assert seen[0].questions[0].options == []
    assert [o.label for o in seen[1].questions[0].options] == [f"選項{i}" for i in range(MAX_OPTIONS)]
    assert seen[1].questions[0].multi_select is True and seen[1].questions[0].header == twelve


@pytest.mark.asyncio
async def test_the_model_may_write_multi_select_as_a_word_and_leave_out_descriptions(tmp_path):
    seen: list[ev.UserQuestion] = []

    async def reply(q):
        seen.append(q)
        return None

    loose = {"header": "格式", "question": "要哪些格式？", "multi_select": "true",
             "options": [{"label": "Excel"}, {"label": "PDF", "description": None}]}
    ctx, session = make(tmp_path, FakeModel(ask_call(loose), text("好")), ask_user=reply)

    await run(ctx, session)

    q = seen[0].questions[0]
    assert q.multi_select is True and [(o.label, o.description) for o in q.options] == [("Excel", ""), ("PDF", "")]


def test_the_model_is_told_when_to_use_the_tool():
    from agent_harness.tools import default_tools

    tool = default_tools().get("AskUser")
    desc = tool.description
    assert tool.auto_allow and not tool.read_only and tool.parameters["required"] == ["questions"]
    assert "only the user" in desc                                  # 只有使用者能決定的事
    assert "NOT" in desc and "plan" in desc and "permission" in desc   # 不是用來確認計畫或問權限
    assert "header" in desc and "skipped" in desc


def test_the_schema_stays_shallow_enough_for_small_models():
    from agent_harness.tools import default_tools

    params = default_tools().get("AskUser").parameters
    item = params["properties"]["questions"]["items"]
    option = item["properties"]["options"]["items"]
    assert params["properties"]["questions"]["type"] == "array"
    assert set(item["properties"]) == {"header", "question", "options", "multi_select"}
    assert item["required"] == ["header", "question"]
    assert set(option["properties"]) == {"label", "description"} and option["required"] == ["label"]
    assert len(json.dumps(params)) < 1800   # 小模型要填它：結構不能長成一大包


def test_the_call_and_the_result_get_one_readable_line():
    from agent_harness.tools import default_tools

    tool = default_tools().get("AskUser")
    args = {"questions": [YEAR, FORMAT]}
    result = json.dumps({"answers": [
        {"header": "年度", "question": "x", "selected": ["2024 年"], "text": None, "skipped": False},
        {"header": "格式", "question": "y", "selected": ["Excel", "PDF"], "text": "加摘要", "skipped": False},
        {"header": "備註", "question": "z", "selected": [], "text": None, "skipped": True}]}, ensure_ascii=False)

    assert tool.render_call(args) == "AskUser(年度 · 格式)"
    shown = tool.render_result(result)
    assert shown == "年度：2024 年；格式：Excel、PDF、加摘要；備註：略過" and "\n" not in shown
    assert tool.render_result(NO_USER).startswith("沒有使用者可以回答")   # 不是 JSON 的結果照一般方式顯示
    assert tool.render_call({}) == "AskUser()"


def test_the_terminal_shows_the_question_and_the_answer_as_short_lines():
    """終端機對話裡 AskUser 的呼叫與結果各一行，不貼整包 JSON（回答者已經把問答印在畫面上）。"""
    console, out = make_console()
    renderer = Renderer(console)
    result = json.dumps({"answers": [{"header": "年度", "question": "x", "selected": ["2024 年"], "text": None,
                                      "skipped": False}]}, ensure_ascii=False)

    renderer.handle(ev.ToolCall(id="q1", name="AskUser", args={"questions": [YEAR]}))
    renderer.handle(ev.ToolResult(tool_call_id="q1", name="AskUser", content=result))

    shown = out.getvalue()
    assert "AskUser(年度)" in shown and "年度：2024 年" in shown
    assert '"answers"' not in shown and '"selected"' not in shown


# ---- 子 agent、團隊成員與沒有人看的地方 ---------------------------------------------

def test_spawn_child_carries_the_callback_to_subagents(tmp_path):
    async def reply(q):
        return None

    ctx, _ = make(tmp_path, FakeModel(), ask_user=reply)

    assert ctx.spawn_child("helper").ask_user is reply
    assert ctx.for_workdir(tmp_path / "wt").ask_user is reply


@pytest.mark.asyncio
async def test_a_foreground_subagent_reaches_the_same_callback(tmp_path):
    seen: list[ev.UserQuestion] = []

    async def reply(q):
        seen.append(q)
        return [answer("顏色", "用什麼顏色？", ["藍"])]

    color = {"header": "顏色", "question": "用什麼顏色？",
             "options": [{"label": "藍", "description": "冷色"}, {"label": "紅", "description": "暖色"}]}
    lead = FakeModel(call("Agent", {"description": "選色", "prompt": "選一個顏色"}, "a1"), text("子 agent 說完了"))
    sub = FakeModel(ask_call(color, id_="sq"), text("使用者要藍色"))
    ctx, session = make(tmp_path, RoutedModel(lead, sub), ask_user=reply, subagents=True)

    events = await run(ctx, session)

    assert [(q.questions[0].question, q.agent) for q in seen] == [("用什麼顏色？", "sub1")]
    assert tool_answers(sub, 1, "sq")[0]["selected"] == ["藍"]
    assert "AskUser" in sent_tools(sub, 0)
    assert any(isinstance(e, ev.UserQuestion) and e.agent == "sub1" for e in events)   # 轉送上來，畫面看得到


@pytest.mark.asyncio
async def test_a_background_subagent_has_no_ask_tool_and_a_call_gets_the_fallback(tmp_path):
    """背景子 agent 的事件沒有人看（和權限詢問一樣不能問）：工具清單裡沒有 AskUser，照樣呼叫也問不到人。"""
    asked: list = []

    async def reply(q):
        asked.append(q)
        return None

    lead = FakeModel(call("Agent", {"description": "bg", "prompt": "查", "background": True}, "a1"), text("先做別的"))
    sub = FakeModel(ask_call(NOTE, id_="sq"), text("自己決定"))
    ctx, session = make(tmp_path, RoutedModel(lead, sub), ask_user=reply, subagents=True)

    await run(ctx, session)
    rec = await ctx.background_tasks.wait("task_1", timeout=TIMEOUT_S)

    assert rec.state == "completed" and asked == []
    assert "AskUser" not in sent_tools(sub, 0)
    assert tool_content(sub, 1, "sq") == NO_USER
    await ctx.background_tasks.shutdown()


def system_prompt(model: FakeModel, request: int = 0) -> str:
    return str(model.requests[request][0]["content"])


@pytest.mark.asyncio
async def test_a_foreground_subagent_that_can_ask_is_told_to_ask_only_what_the_user_alone_decides(tmp_path):
    async def reply(q):
        return None

    lead = FakeModel(call("Agent", {"description": "選色", "prompt": "選一個顏色"}, "a1"), text("好"))
    sub = FakeModel(text("選好了"))
    ctx, session = make(tmp_path, RoutedModel(lead, sub), ask_user=reply, subagents=True)

    await run(ctx, session)

    prompt = system_prompt(sub)
    assert "AskUser" in sent_tools(sub, 0)
    assert "AskUser" in prompt and "only the user" in prompt and "cannot ask the user" not in prompt
    assert "subagent launched by another agent" in prompt


@pytest.mark.asyncio
@pytest.mark.parametrize("background, asker", [(True, True), (False, False)], ids=["background", "no-user-print-mode"])
async def test_a_subagent_that_cannot_ask_is_told_to_report_the_blocker_and_the_options(tmp_path, background, asker):
    """背景子 agent，或整個 agent 沒有回答者（-p）時的前景子 agent：沒有 AskUser，提示要它停下來、
    在最後的回報裡寫出卡住的決定與選項，而不是猜一個繼續做。"""
    async def reply(q):
        return None

    lead = FakeModel(call("Agent", {"description": "查", "prompt": "查", "background": background}, "a1"), text("好"))
    sub = FakeModel(text("報告"))
    ctx, session = make(tmp_path, RoutedModel(lead, sub), ask_user=reply if asker else None, subagents=True)

    await run(ctx, session)
    if background:
        await ctx.background_tasks.wait("task_1", timeout=TIMEOUT_S)
        await ctx.background_tasks.shutdown()

    prompt = system_prompt(sub)
    assert "AskUser" not in sent_tools(sub, 0)
    assert "cannot ask the user" in prompt
    assert "blocker" in prompt and "options" in prompt and "final" in prompt
    assert "subagent launched by another agent" in prompt


@pytest.mark.asyncio
async def test_a_teammate_has_no_ask_tool_and_is_told_to_send_blockers_and_options_to_lead(tmp_path):
    """團隊成員自己跑、輸出不帶來源標示，沒有人會看到它的問題：不給 AskUser，卡住時改寄信給 lead。"""
    from .test_team import RoutedModel as TeamModel, make as make_team, until as team_until

    async def reply(q):
        raise AssertionError("成員不該問到使用者")

    mate = FakeModel(text("待命"))
    ctx, _, team = make_team(tmp_path, TeamModel(FakeModel(), w=mate))
    ctx.ask_user = reply
    m = team.spawn("w", "worker", "待命")
    await team_until(lambda: m.state == "idle")

    assert m.ctx.ask_user is None
    assert "AskUser" not in sent_tools(mate, 0) and "SendMessage" in sent_tools(mate, 0)
    prompt = system_prompt(mate)
    assert "cannot ask the user" in prompt and "blocker" in prompt and "options" in prompt
    assert 'SendMessage(to="lead"' in prompt
    await team.shutdown()


@pytest.mark.asyncio
async def test_the_agent_hook_judge_cannot_ask_the_user(tmp_path):
    asked: list = []

    async def reply(q):
        asked.append(q)
        return None

    model = FakeModel(ask_call(NOTE, id_="jq"), text("LGTM"))
    ctx, _ = make(tmp_path, model, ask_user=reply)
    install_hook_runners(ctx)

    assert await asyncio.wait_for(ctx.hooks.agent_runner("review", {}, 3), TIMEOUT_S) == "LGTM"

    assert asked == [] and tool_content(model, 1, "jq") == NO_USER
    assert "AskUser" not in sent_tools(model, 0)


# ---- 終端機的回答者（非 TTY 的文字路徑）----------------------------------------------

def terminal(lock: asyncio.Lock | None = None):
    """真正的 InputRouter（非 TTY 的文字路徑），輸入用 drive 送進來。"""
    console, out = make_console()
    router = InputRouter(console, force_fallback=True)
    router._loop = asyncio.get_running_loop()
    lock = asyncio.Lock() if lock is None else lock
    return router, out, console, make_user_asker(console, Renderer(console), router, lock)


def uq(*questions: dict, agent: str = "lead", id_: str = "q1") -> ev.UserQuestion:
    from agent_harness.tools.ask_user import parse_questions

    parsed = parse_questions({"questions": list(questions)})
    assert not isinstance(parsed, str), parsed
    return ev.UserQuestion(tool_call_id=id_, questions=parsed, agent=agent)


def brief(answers: list[ev.QuestionAnswer]) -> list[tuple]:
    return [(a.header, a.selected, a.text, a.skipped) for a in answers]


@pytest.mark.asyncio
async def test_terminal_choosing_an_option_by_number_or_text_returns_its_label():
    router, out, _, ask = terminal()
    q = uq(YEAR)

    assert brief(await drive(router, ask(q), "2")) == [("年度", ["2024 年"], None, False)]
    assert brief(await drive(router, ask(q), "2023 年")) == [("年度", ["2023 年"], None, False)]
    assert brief(await drive(router, ask(q), " 2024 年 ")) == [("年度", ["2024 年"], None, False)]
    shown = out.getvalue()
    assert "giga 想問你" in shown and "報表要用哪一年的資料？" in shown
    assert "2023 年" in shown and "去年的完整資料" in shown   # 選項與它的說明都看得到


@pytest.mark.asyncio
async def test_terminal_free_text_comes_back_as_typed_with_or_without_options():
    router, _, _, ask = terminal()

    assert brief(await drive(router, ask(uq(YEAR)), "  都不要，用前年的  ")) == [("年度", [], "都不要，用前年的", False)]
    assert brief(await drive(router, ask(uq(NOTE)), "  金額用千元 ")) == [("備註", [], "金額用千元", False)]
    assert brief(await drive(router, ask(uq(NOTE)), "3")) == [("備註", [], "3", False)]   # 沒有選項：數字只是文字


@pytest.mark.asyncio
async def test_terminal_a_number_outside_the_options_is_text_not_a_choice():
    router, _, _, ask = terminal()

    assert brief(await drive(router, ask(uq(YEAR)), "7")) == [("年度", [], "7", False)]


@pytest.mark.asyncio
@pytest.mark.parametrize("typed, expected", [
    ("1,3", ["Excel", "CSV"]), ("1 3", ["Excel", "CSV"]), ("3，1", ["CSV", "Excel"]),
    ("pdf", ["PDF"]), ("Excel、PDF", ["Excel", "PDF"]), ("2,2", ["PDF"]),
])
async def test_terminal_multi_select_takes_several_numbers_or_labels(typed, expected):
    router, out, _, ask = terminal()

    assert brief(await drive(router, ask(uq(FORMAT)), typed)) == [("格式", expected, None, False)]
    assert "可多選" in out.getvalue()


@pytest.mark.asyncio
async def test_terminal_multi_select_with_anything_else_is_free_text():
    router, _, _, ask = terminal()

    assert brief(await drive(router, ask(uq(FORMAT)), "1,3 再加一份摘要")) == [
        ("格式", [], "1,3 再加一份摘要", False)]


@pytest.mark.asyncio
async def test_terminal_asks_every_question_in_order_and_names_them():
    router, out, _, ask = terminal()

    answers = await drive(router, ask(uq(YEAR, FORMAT, NOTE)), "1", "2,3", "")

    assert brief(answers) == [("年度", ["2023 年"], None, False), ("格式", ["PDF", "CSV"], None, False),
                              ("備註", [], None, True)]
    shown = out.getvalue()
    assert "1/3" in shown and "3/3" in shown and "年度" in shown and "格式" in shown and "備註" in shown


@pytest.mark.asyncio
async def test_terminal_a_blank_answer_skips_that_question_only():
    router, _, _, ask = terminal()

    answers = await drive(router, ask(uq(YEAR, NOTE)), "   ", "好的")

    assert brief(answers) == [("年度", [], None, True), ("備註", [], "好的", False)]


@pytest.mark.asyncio
@pytest.mark.parametrize("options", [[YEAR], [NOTE]], ids=["with-options", "free-text"])
async def test_terminal_end_of_input_skips_the_questions_instead_of_raising(options):
    router, _, _, ask = terminal()   # 每個情況一個新的輸入層：非 TTY 的輸入結束之後輸入層會一直是結束

    answers = await drive(router, ask(uq(*options, FORMAT)), None)

    assert [a.skipped for a in answers] == [True, True] and all(a.selected == [] and a.text is None for a in answers)


@pytest.mark.asyncio
async def test_terminal_names_the_subagent_that_asks():
    router, out, _, ask = terminal()

    await drive(router, ask(uq({"header": "刪除", "question": "可以刪掉嗎？"}, agent="sub1")), "不行")

    assert "sub1 想問你" in out.getvalue() and "可以刪掉嗎？" in out.getvalue()


@pytest.mark.asyncio
async def test_terminal_does_not_echo_the_answers_again_because_the_result_line_carries_them():
    """選單收起後留在對話紀錄的是 AskUser 結果那一行（renderer 畫的）；回答者自己不再另外印一份。"""
    router, out, _, ask = terminal()

    answers = await drive(router, ask(uq(YEAR, NOTE)), "2", "")

    assert brief(answers) == [("年度", ["2024 年"], None, False), ("備註", [], None, True)]
    assert "✔" not in out.getvalue() and "⊘" not in out.getvalue()


@pytest.mark.asyncio
async def test_a_question_waits_for_a_permission_prompt_that_is_already_open():
    """確認與提問共用一把鎖：問題不會插進正在等使用者回答的確認提示中間。"""
    lock = asyncio.Lock()
    router, out, console, ask = terminal(lock)
    can_use_tool = make_permission_prompt(console, Renderer(console), router, lock)
    req = ev.PermissionRequest(tool_call_id="p1", tool="Bash", args={"command": "rm x"}, reason="需要確認")

    permission = asyncio.ensure_future(can_use_tool(req))
    asking = asyncio.ensure_future(ask(uq(NOTE)))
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
    assert brief(await asyncio.wait_for(asking, 10)) == [("備註", [], "先備份", False)]
    assert out.getvalue().index("允許？") < out.getvalue().index("想問你")


@pytest.mark.asyncio
async def test_the_permission_prompt_still_builds_its_own_lock_when_none_is_given():
    router, _, console, _ = terminal()
    can_use_tool = make_permission_prompt(console, Renderer(console), router)   # 舊的三個參數呼叫

    result = await drive(router, can_use_tool(ev.PermissionRequest(
        tool_call_id="p1", tool="Bash", args={"command": "ls"}, reason="x")), "n 不要")

    assert not result.allow and result.message == "不要"


# ---- 網頁的 /answer ------------------------------------------------------------------

async def ask_page(client: httpx.AsyncClient, *replies: dict) -> tuple[list[dict], list[httpx.Response]]:
    """像瀏覽器一樣送出 /ask；每遇到一個 user_question 或 permission_request，依序用 replies 的下一個回答它。"""
    events, sent, todo = [], [], list(replies)
    async with client.stream("POST", "/ask", content=json.dumps({"prompt": "問我"}).encode()) as r:
        assert r.status_code == 200
        async for e in lines(r):
            events.append(e)
            if e["type"] in ("user_question", "permission_request") and todo:
                body = {"id": e["tool_call_id"], **todo.pop(0)}
                sent.append(await client.post("/answer", content=json.dumps(body).encode()))
    return events, sent


def pick(*labels: str, text_: str | None = None) -> dict:
    return {"selected": list(labels), "text": text_, "skipped": False}


SKIP = {"selected": [], "text": None, "skipped": True}


@pytest.mark.asyncio
async def test_web_the_page_gets_the_questions_and_the_answers_reach_the_model(running):
    app, client = await running(ask_call(YEAR, FORMAT, NOTE), text("好，用 2024"))

    events, replies = await ask_page(client, {"answers": [pick("2024 年"), pick("Excel", "CSV", text_="加摘要"), SKIP]})

    asked = next(e for e in events if e["type"] == "user_question")
    assert (asked["tool_call_id"], asked["agent"]) == ("q1", "lead")
    assert [(q["header"], q["multi_select"], [o["label"] for o in q["options"]]) for q in asked["questions"]] == [
        ("年度", False, ["2023 年", "2024 年"]), ("格式", True, ["Excel", "PDF", "CSV"]), ("備註", False, [])]
    assert asked["questions"][0]["options"][0] == {"label": "2023 年", "description": "去年的完整資料"}
    assert [r.status_code for r in replies] == [200]
    assert [(a["header"], a["selected"], a["text"], a["skipped"]) for a in tool_answers(app.ctx.model)] == [
        ("年度", ["2024 年"], None, False), ("格式", ["Excel", "CSV"], "加摘要", False), ("備註", [], None, True)]
    assert events[-1]["type"] == "done" and events[-1]["final_text"] == "好，用 2024"
    assert not app.questions and not app.pending


@pytest.mark.asyncio
async def test_web_typed_text_is_trimmed_and_a_blank_one_is_no_text(running):
    app, client = await running(ask_call(YEAR, NOTE), text("好"))

    await ask_page(client, {"answers": [pick(text_="  前年的  "), {"selected": [], "text": "   ", "skipped": True}]})

    assert [(a["selected"], a["text"], a["skipped"]) for a in tool_answers(app.ctx.model)] == [
        ([], "前年的", False), ([], None, True)]


@pytest.mark.asyncio
async def test_web_an_unknown_or_already_answered_question_id_is_the_usual_404(running):
    app, client = await running(ask_call(NOTE), text("好"))

    assert (await client.post("/answer", content=b'{"id":"none","answers":[]}')).status_code == 404
    _, replies = await ask_page(client, {"answers": [pick(text_="一次")]})
    again = await client.post("/answer", content=json.dumps({"id": "q1", "answers": [pick(text_="兩次")]}).encode())

    assert [r.status_code for r in replies] == [200] and again.status_code == 404
    assert tool_answers(app.ctx.model)[0]["text"] == "一次"


WRONG_SHAPES = [
    ({"allow": True}, "answers"),                                    # 確認的格式
    ({"answer": "藍色"}, "answers"),                                  # 舊的單題格式
    ({}, "answers"),
    ({"answers": "藍色"}, "list"),
    ({"answers": []}, "2 answers"),                                  # 題數不對
    ({"answers": [pick("2024 年")]}, "2 answers"),
    ({"answers": [pick("2024 年"), "x"]}, "answers[1]"),
    ({"answers": [pick("2025 年"), SKIP]}, "2025 年"),                # 不是這題的選項
    ({"answers": [pick("2023 年", "2024 年"), SKIP]}, "one choice"),   # 單選題選了兩個
    ({"answers": [pick("2024 年", "2024 年"), SKIP]}, "one choice"),
    ({"answers": [{"selected": [], "text": "   ", "skipped": False}, SKIP]}, "answered or skipped"),   # 沒答也沒略過
    ({"answers": [{"selected": "2024 年", "text": None, "skipped": False}, SKIP]}, "selected"),
    ({"answers": [{"selected": [5], "text": None, "skipped": False}, SKIP]}, "selected"),
    ({"answers": [{"selected": [], "text": 5, "skipped": False}, SKIP]}, "text"),
    ({"answers": [{"selected": [], "text": "x", "skipped": "no"}, SKIP]}, "skipped"),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("body, complaint", WRONG_SHAPES)
async def test_web_a_reply_in_the_wrong_shape_does_not_answer_the_question(running, body, complaint):
    app, client = await running(ask_call(YEAR, NOTE), text("好"))
    seen: list = []

    async with client.stream("POST", "/ask", content=b'{"prompt":"x"}') as r:
        async for e in lines(r):
            if e["type"] != "user_question":
                continue
            bad = await client.post("/answer", content=json.dumps({"id": "q1", **body}).encode())
            seen.append((bad.status_code, bad.json().get("error", ""), "q1" in app.questions))   # 問題還在等
            final = await client.post("/answer", content=json.dumps(
                {"id": "q1", "answers": [pick("2024 年"), pick(text_="好")]}).encode())
            seen.append(final.status_code)

    assert seen[0][0] == 400 and complaint in seen[0][1] and seen[0][2] is True
    assert seen[1] == 200 and tool_answers(app.ctx.model)[0]["selected"] == ["2024 年"]


@pytest.mark.asyncio
async def test_web_questions_and_permission_prompts_are_answered_in_their_own_formats(running):
    app, client = await running(ask_call({"header": "檔案", "question": "要寫在哪個檔案？",
                                          "options": [{"label": "a.txt"}]}, id_="q1"),
                                call("Write", {"file_path": "a.txt", "content": "hi"}, "w1"), text("寫好了"))

    events, replies = await ask_page(client, {"answers": [pick("a.txt")]}, {"allow": True})

    assert [r.status_code for r in replies] == [200, 200]
    kinds = [e["type"] for e in events]
    assert kinds.index("user_question") < kinds.index("permission_request")
    assert (app.workdir / "a.txt").read_text(encoding="utf-8") == "hi"
    assert tool_answers(app.ctx.model, 1, "q1")[0]["selected"] == ["a.txt"]


@pytest.mark.asyncio
async def test_web_a_permission_shaped_answer_cannot_answer_a_question_and_the_reverse(running):
    """確認用 {allow}，提問用 {answers}：拿錯格式回答，不能同意工具也不能回答問題。"""
    app, client = await running(call("Write", {"file_path": "a.txt", "content": "hi"}, "w1"), text("好"))

    async with client.stream("POST", "/ask", content=b'{"prompt":"x"}') as r:
        async for e in lines(r):
            if e["type"] == "permission_request":
                wrong = await client.post("/answer", content=json.dumps(
                    {"id": "w1", "answers": [pick(text_="x")]}).encode())
                assert wrong.status_code == 200   # 確認只看 allow：沒有 allow 就是拒絕
                assert not (app.workdir / "a.txt").exists()


@pytest.mark.asyncio
async def test_web_nobody_answering_in_time_skips_every_question(running, monkeypatch):
    monkeypatch.setattr(web, "PERMISSION_TIMEOUT_S", 0.05)
    app, client = await running(ask_call(YEAR, NOTE), text("我自己決定"))

    events, _ = await ask_page(client)    # 不回答

    assert [a["skipped"] for a in tool_answers(app.ctx.model)] == [True, True]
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
    color = {"header": "顏色", "question": "用什麼顏色？", "options": [{"label": "藍"}, {"label": "紅"}]}
    lead = FakeModel(call("Agent", {"description": "選色", "prompt": "選一個顏色"}, "a1"), text("子 agent 說完了"))
    sub = FakeModel(ask_call(color, id_="sq"), text("好"))
    app.ctx.model = RoutedModel(lead, sub)
    app.ctx.enable_subagents()

    events, replies = await ask_page(client, {"answers": [pick("藍")]})

    asked = next(e for e in events if e["type"] == "user_question")
    assert (asked["agent"], asked["questions"][0]["question"], asked["tool_call_id"]) == ("sub1", "用什麼顏色？", "sq")
    assert [r.status_code for r in replies] == [200] and tool_answers(sub, 1, "sq")[0]["selected"] == ["藍"]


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
    model = CliModel(ask_call(YEAR), text("沒人回答，我用 2024"))
    cli_app, ctx = patch_build(monkeypatch, isolated_env, model)

    rc = await asyncio.wait_for(cli_app.amain(["-p", "問我", "--workdir", str(isolated_env), "--trust",
                                               "--output-format", "stream-json"]), TIMEOUT_S * 3)

    out = [json.loads(line) for line in capsys.readouterr().out.strip().splitlines()]
    assert rc == 0 and ctx.ask_user is None
    assert "AskUser" not in sent_tools(model, 0)                    # -p 不把它送給模型
    assert [o["label"] for o in next(e for e in out if e["type"] == "user_question")["questions"][0]["options"]] == [
        "2023 年", "2024 年"]
    assert "沒有使用者可以回答" in next(e for e in out if e["type"] == "tool_result")["content"]
    assert out[-1]["type"] == "done" and out[-1]["final_text"] == "沒人回答，我用 2024"


@pytest.mark.asyncio
async def test_interactive_terminal_asks_the_person_at_the_keyboard(isolated_env, monkeypatch, capsys):
    model = CliModel(ask_call(YEAR), text("好，用 2024"))
    cli_app, ctx = patch_build(monkeypatch, isolated_env, model)
    scripted = iter(["報表", "/exit"])
    asked: list[tuple[str, list[str]]] = []

    class ScriptedRouter(InputRouter):
        def start(self):
            self._started = True

        async def next_prompt(self):
            try:
                return next(scripted)
            except StopIteration:
                raise EOFError

        async def ask_questions(self, questions, *, who="giga"):
            asked.append((who, [q.header for q in questions]))
            return [answer(q.header, q.question, [q.options[1].label]) for q in questions]

    monkeypatch.setattr(cli_app, "InputRouter", ScriptedRouter)

    rc = await asyncio.wait_for(cli_app.amain(["--workdir", str(isolated_env), "--trust"]), TIMEOUT_S * 3)

    assert rc == 0 and ctx.ask_user is not None
    assert asked == [("giga", ["年度"])]
    assert tool_answers(model)[0]["selected"] == ["2024 年"]
    assert "AskUser" in sent_tools(model, 0)
