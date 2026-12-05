"""AskUser：模型一次向使用者問 1 到 4 題只有使用者能決定的事，等答案再繼續。

資料形狀：
- 輸入 {questions: [{header, question, options: [{label, description}], multi_select}]}：1 到 4 題、每題 0 到 4 個選項，
  header 最多 12 個字（畫面上的分頁標籤）。結構盡量淺，因為小的本地模型要自己填。
- 回答 {answers: [{header, question, selected: [label], text: str|null, skipped: bool}]}，每題一筆、順序與問題相同；
  略過的題目 skipped=true、selected 是空的、text 是 null。

問題以 UserQuestion 事件送出（進對話存檔、trace、stream-json 與網頁），答案由 AgentScope.ask_user 回呼取得：
終端機與網頁各自提供。沒有回呼（-p 單次執行、背景子 agent）時這個工具不送給模型；
模型照樣呼叫它時立刻回傳「沒有使用者可以回答」，不會卡住。
問使用者不需要權限（deny 規則仍有效）；不是唯讀工具，所以執行器不會在串流中提早平行啟動它。
"""

from __future__ import annotations

import json

from ..runtime import events as ev
from .base import MAX_TOOL_TIMEOUT, Tool, ToolContext, ToolOutput, obj

MAX_QUESTIONS = 4
MAX_OPTIONS = 4
MAX_HEADER_CHARS = 12
NO_USER = ("沒有使用者可以回答這個問題（non-interactive run: no user is available to answer). "
           "Continue with your best judgment and state the assumption you made in your final reply.")
SKIPPED_TEXT = "略過"
DESCRIPTION = (
    "Ask the user 1-4 questions in one call. Use it only for a decision that only the user can make (a preference, "
    "a missing fact, a choice between real alternatives) when the files and tools cannot settle it. It is NOT for "
    "confirming your plan, asking \"shall I proceed?\", or asking permission for a tool call: permission prompts "
    "already exist, so just act. Each question needs a short header (at most 12 characters, shown as a tab label) "
    "and the question text. Give 2-4 options when there are clear alternatives, each with a short label and a "
    "one-line description, and put your recommended option first. Set multi_select=true when several options can "
    "apply. The user can always type their own answer, so do not add an \"Other\" option. The result is JSON "
    "{\"answers\": [{header, question, selected, text, skipped}]}: selected holds the chosen labels, text holds "
    "what the user typed, and skipped=true means the user did not answer that question: decide yourself and say "
    "which assumption you made in your final reply.")


def _text(value) -> str:
    return value.strip() if isinstance(value, str) else ""


def _parse_options(item: dict, where: str) -> list[ev.QuestionOption] | str:
    raw = item.get("options")
    if raw is None:
        return []
    if not isinstance(raw, list):
        return f"{where}.options must be a list of {{label, description}} objects"
    if len(raw) > MAX_OPTIONS:
        return f"{where}.options has {len(raw)} options; at most {MAX_OPTIONS} options are allowed"
    options: list[ev.QuestionOption] = []
    for j, o in enumerate(raw):
        spot = f"{where}.options[{j}]"
        if not isinstance(o, dict):
            return f'{spot} must be an object like {{"label": "...", "description": "..."}}, not a bare value'
        label = _text(o.get("label"))
        if not label:
            return f"{spot}.label is required (a short choice text)"
        description = o.get("description")
        if description is not None and not isinstance(description, str):
            return f"{spot}.description must be text (one line saying what the option means)"
        if any(label.casefold() == x.label.casefold() for x in options):   # 終端機打字選項時不分大小寫，所以只差大小寫也算重複
            return f"{where} has two options with the same label {label!r}; make each label different"
        options.append(ev.QuestionOption(label=label, description=_text(description)))
    return options


def parse_questions(args) -> list[ev.Question] | str:
    """驗證 AskUser 的輸入：回傳題目清單，或錯誤訊息（字串，寫給模型看：哪個欄位有什麼問題、要怎麼改）。"""
    raw = args.get("questions") if isinstance(args, dict) else None
    if raw is None:
        return ("questions is required: a list of 1-4 questions, each "
                '{"header": "...", "question": "...", "options": [{"label": "...", "description": "..."}]}')
    if not isinstance(raw, list):
        return "questions must be a list of question objects"
    if not raw:
        return "questions needs at least 1 question"
    if len(raw) > MAX_QUESTIONS:
        return f"at most {MAX_QUESTIONS} questions are allowed (got {len(raw)}); ask the rest in a later call"
    questions: list[ev.Question] = []
    for i, item in enumerate(raw):
        where = f"questions[{i}]"
        if not isinstance(item, dict):
            return f'{where} must be an object like {{"header": "...", "question": "..."}}'
        header = _text(item.get("header"))
        if not header:
            return f"{where}.header is required (a short label, at most {MAX_HEADER_CHARS} characters)"
        if len(header) > MAX_HEADER_CHARS:
            return (f"{where}.header is longer than {MAX_HEADER_CHARS} characters (got {len(header)}): {header!r}; "
                    "shorten it")
        if any(header == q.header for q in questions):
            return f"two questions have the same header {header!r}; give each question its own header"
        question = _text(item.get("question"))
        if not question:
            return f"{where}.question is required"
        options = _parse_options(item, where)
        if isinstance(options, str):
            return options
        multi = item.get("multi_select", False)
        if isinstance(multi, str) and multi.strip().lower() in ("true", "false"):   # 小模型常把布林值寫成字串
            multi = multi.strip().lower() == "true"
        if multi is None:
            multi = False
        if not isinstance(multi, bool):
            return f"{where}.multi_select must be true or false"
        if multi and len(options) < 2:
            return f"{where}.multi_select needs at least 2 options (got {len(options)})"
        questions.append(ev.Question(header=header, question=question, options=options, multi_select=multi))
    return questions


def answers_from_payload(questions: list[ev.Question], raw) -> list[ev.QuestionAnswer] | str:
    """網頁送回來的 answers（沒有信任過的 JSON）轉成每題一筆的 QuestionAnswer，或回傳錯誤訊息。
    每一題不是略過就是有答案（選了選項或打了字）；選的必須是這一題的選項，單選題最多一個。"""
    if not isinstance(raw, list):
        return "answers must be a list with one entry per question"
    if len(raw) != len(questions):
        return f"expected {len(questions)} answers (one per question), got {len(raw)}"
    out: list[ev.QuestionAnswer] = []
    for i, (q, item) in enumerate(zip(questions, raw)):
        where = f"answers[{i}]"
        if not isinstance(item, dict):
            return f"{where} must be an object {{selected, text, skipped}}"
        skipped = item.get("skipped", False)
        if not isinstance(skipped, bool):
            return f"{where}.skipped must be true or false"
        if skipped:
            out.append(ev.QuestionAnswer(header=q.header, question=q.question, skipped=True))
            continue
        selected, typed = item.get("selected", []), item.get("text")
        if not isinstance(selected, list) or not all(isinstance(s, str) for s in selected):
            return f"{where}.selected must be a list of option labels"
        if typed is not None and not isinstance(typed, str):
            return f"{where}.text must be text or null"
        known = [o.label for o in q.options]
        for s in selected:
            if s not in known:
                return f"{where}.selected has {s!r}, which is not one of this question's options"
        if len(set(selected)) != len(selected) or (not q.multi_select and len(selected) > 1):
            return f"{where} may pick only one choice" if not q.multi_select else f"{where} picks the same option twice"
        typed = (typed or "").strip() or None
        if not selected and typed is None:
            return f"{where} must be answered or skipped"
        out.append(ev.QuestionAnswer(header=q.header, question=q.question, selected=selected, text=typed))
    return out


def final_answers(questions: list[ev.Question], given) -> list[ev.QuestionAnswer]:
    """回答者交回來的答案整理成每題一筆：沒有回答（None 或比題數少）和沒選也沒打字的，都算略過。"""
    given = list(given or [])
    out: list[ev.QuestionAnswer] = []
    for i, q in enumerate(questions):
        a = given[i] if i < len(given) else None
        typed = ((a.text or "").strip() or None) if a is not None else None
        if a is None or a.skipped or not (a.selected or typed):
            out.append(ev.QuestionAnswer(header=q.header, question=q.question, skipped=True))
        else:
            out.append(ev.QuestionAnswer(header=q.header, question=q.question, selected=list(a.selected), text=typed))
    return out


def answers_json(answers: list[ev.QuestionAnswer]) -> str:
    return json.dumps({"answers": [{"header": a.header, "question": a.question, "selected": a.selected,
                                    "text": a.text, "skipped": a.skipped} for a in answers]}, ensure_ascii=False)


def answer_text(a: ev.QuestionAnswer) -> str:
    """一題的回答寫成一小段字：選的 label 與自己打的字用「、」接起來，略過就是「略過」。"""
    parts = [*a.selected, *([a.text] if a.text else [])]
    return "、".join(parts) if parts and not a.skipped else SKIPPED_TEXT


def call_headers(args) -> str:
    """呼叫摘要裡的題目標題：「年度 · 格式」。參數不是預期的形狀時回傳空字串。"""
    items = args.get("questions") if isinstance(args, dict) else None
    headers = [_text(q.get("header")) for q in items if isinstance(q, dict)] if isinstance(items, list) else []
    return " · ".join(h for h in headers if h)


def result_summary(output: "str | ToolOutput") -> str | None:
    """結果寫成一行：「年度：2024 年；格式：Excel、PDF」。不是回答的 JSON（沒有使用者、參數有誤）回傳 None。"""
    if isinstance(output, ToolOutput) and output.is_error:
        return None
    try:
        data = json.loads(output.content if isinstance(output, ToolOutput) else str(output))
        rows = data["answers"]
        return "；".join(f"{r['header']}：{answer_text(ev.QuestionAnswer(**r))}" for r in rows) or None
    except (ValueError, KeyError, TypeError):
        return None


async def _run(args: dict, ctx: ToolContext) -> ToolOutput:
    questions = parse_questions(args)
    if isinstance(questions, str):
        return ToolOutput(f"Error: {questions}", True)
    event = ev.UserQuestion(tool_call_id=ctx.tool_call_id, questions=questions)
    ctx.send(event)
    ask = ctx.agent.scope.ask_user if ctx.agent is not None else None
    if ask is None:
        return ToolOutput(NO_USER)
    return ToolOutput(answers_json(final_answers(questions, await ask(event))))


def ask_user_tools() -> list[Tool]:
    option = obj({"label": {"type": "string", "description": "Short choice text (1-5 words)"},
                  "description": {"type": "string", "description": "One line on what choosing it means"}}, ["label"])
    question = obj({
        "header": {"type": "string", "description": f"Tab label, at most {MAX_HEADER_CHARS} characters"},
        "question": {"type": "string", "description": "The full question"},
        "options": {"type": "array", "items": option,
                    "description": f"0-{MAX_OPTIONS} choices; leave out for a free-text question"},
        "multi_select": {"type": "boolean", "description": "true if several options can be picked"},
    }, ["header", "question"])
    return [Tool(
        "AskUser", DESCRIPTION,
        obj({"questions": {"type": "array", "items": question,
                           "description": f"1-{MAX_QUESTIONS} questions, asked together"}}, ["questions"]),
        _run, kind="other", read_only=False, auto_allow=True, needs_user=True,
        timeout_s=MAX_TOOL_TIMEOUT,   # 等人回答：給最長的時間，但不是無限
        render_call_fn=lambda args: f"AskUser({call_headers(args)})", render_result_fn=result_summary)]
