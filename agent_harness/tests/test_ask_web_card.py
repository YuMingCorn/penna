"""giga web 的提問卡片：在 node 裡用假 DOM 真的執行頁面的 script（沒有 node 就略過），按「點選項、打字、下一題、送出」，
檢查卡片的版面（題目標籤、編號與說明、核取方塊、自己輸入）和送回 /answer 的內容。"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from agent_harness.cli.web_page import PAGE

FIXTURE = Path(__file__).parent / "fixtures" / "web_card_dom.js"

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="沒有 node，略過頁面 script 的執行測試")

YEAR = {"header": "年度", "question": "報表要用哪一年的資料？", "multi_select": False,
        "options": [{"label": "2023 年", "description": "去年的完整資料"},
                    {"label": "2024 年", "description": "今年到目前為止"}]}
FORMAT = {"header": "格式", "question": "要輸出哪些格式？", "multi_select": True,
          "options": [{"label": "Excel", "description": "可以再計算"}, {"label": "PDF", "description": "適合列印"},
                      {"label": "CSV", "description": "給其他系統匯入"}]}
NOTE = {"header": "備註", "question": "還有什麼要交代的？", "multi_select": False, "options": []}


def event(*questions: dict, agent: str = "lead") -> dict:
    return {"type": "user_question", "agent": agent, "tool_call_id": "q1", "questions": list(questions)}


def drive(tmp_path: Path, body: str) -> dict:
    """跑頁面 script，再執行 body（async 函式的內容，可用 h 操作卡片）；回傳 body return 的物件。"""
    script = PAGE.split('<script nonce="__NONCE__">')[1].split("</script>")[0].replace("__MAX_MB__", "50")
    (tmp_path / "page.js").write_text(script, encoding="utf-8")
    runner = tmp_path / "run.js"
    runner.write_text(
        f"const {{load}} = require({json.dumps(str(FIXTURE))});\n"
        f"const h = load({json.dumps(str(tmp_path / 'page.js'))});\n"
        f"(async () => {{ const out = await (async () => {{\n{body}\n}})(); console.log(JSON.stringify(out)); }})()"
        ".catch((e) => { console.error(e.stack || String(e)); process.exit(1); });\n", encoding="utf-8")
    done = subprocess.run([shutil.which("node"), str(runner)], capture_output=True, text=True, timeout=60, encoding="utf-8")
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


def answers_sent(out: dict) -> list:
    posts = [f for f in out["fetches"] if f["url"] == "/answer"]
    assert len(posts) == 1, posts
    assert posts[0]["body"]["id"] == "q1"
    return posts[0]["body"]["answers"]


def test_one_single_choice_question_has_no_tabs_and_a_click_answers_it(tmp_path):
    out = drive(tmp_path, f"""
        h.handle({json.dumps(event(YEAR))});
        const before = h.summary();
        h.choose("2024 年"); await h.settle();
        return {{before, after: h.summary(), fetches: h.fetches}};""")

    before = out["before"]
    assert before["chips"] == []                                           # 只有一題單選：沒有題目標籤和送出這一步
    assert [o[0] for o in before["options"]] == ["1. 2023 年去年的完整資料", "2. 2024 年今年到目前為止", ""]   # 最後一列是「自己輸入」
    assert all(o[1] == "radio" and o[2] is False for o in before["options"])
    assert "報表要用哪一年的資料？" in before["text"] and "giga 想問你" in before["text"]
    assert before["typed"] == ""
    assert answers_sent(out) == [{"selected": ["2024 年"], "text": None, "skipped": False}]
    assert "✔ 年度：2024 年" in out["after"]["text"]


def test_descriptions_sit_under_their_labels_in_a_dimmed_line(tmp_path):
    """說明是標籤下面的另一個元素（class d，淡色）：不是和標籤擠在同一段字裡。"""
    out = drive(tmp_path, f"""
        h.handle({json.dumps(event(YEAR))});
        const rows = h.card().querySelectorAll("label");
        return rows.slice(0, 2).map((r) => r.children.map((c) => [c.tagName, c.className, c.textContent]));""")

    assert out[0][1:] == [["SPAN", "", "1. 2023 年"], ["SPAN", "d", "去年的完整資料"]]


def test_typing_your_own_answer_replaces_the_choice_and_enter_sends_it(tmp_path):
    out = drive(tmp_path, f"""
        h.handle({json.dumps(event(YEAR))});
        h.type("前年的");
        const typed = h.summary();
        h.key("Enter"); await h.settle();
        return {{typed, fetches: h.fetches}};""")

    assert out["typed"]["typed"] == "前年的"
    assert [o[2] for o in out["typed"]["options"]] == [False, False, True]   # 選項都沒選，「自己輸入」那一列勾起來
    assert answers_sent(out) == [{"selected": [], "text": "前年的", "skipped": False}]


def test_picking_after_typing_clears_the_typed_text_for_a_single_choice(tmp_path):
    out = drive(tmp_path, f"""
        h.handle({json.dumps(event(YEAR, NOTE))});
        h.type("前年的"); h.choose("2023 年"); await h.settle();
        h.click("年度");
        return h.summary();""")

    assert out["typed"] == "" and [o[2] for o in out["options"]] == [True, False, False]


def test_three_questions_walk_through_tabs_a_review_step_and_one_submit(tmp_path):
    out = drive(tmp_path, f"""
        h.handle({json.dumps(event(YEAR, FORMAT, NOTE))});
        const start = h.summary();
        h.choose("2024 年");                       // 單選：選了就到下一題
        const second = h.summary();
        h.choose("Excel"); h.choose("CSV"); h.type("加摘要");   // 多選：核取方塊加上自己輸入
        const picked = h.summary();
        h.click("下一題");
        h.key("Escape");                           // Esc 略過這一題，到最後的送出步驟
        const review = h.summary();
        h.click("送出回答"); await h.settle();
        return {{start, second, picked, review, after: h.summary(), fetches: h.fetches}};""")

    assert out["start"]["chips"] == ["☐ 年度", "☐ 格式", "☐ 備註", "✔ 送出"]
    assert "要輸出哪些格式？（可多選）" in out["second"]["text"] and out["second"]["chips"][0] == "✔ 年度"
    assert [o[1] for o in out["second"]["options"]] == ["checkbox"] * 4        # 多選用核取方塊（含自己輸入那一列）
    assert out["picked"]["chips"][1] == "✔ 格式" and out["picked"]["typed"] == "加摘要"
    assert [o[2] for o in out["picked"]["options"]] == [True, False, True, True]   # 最後一個是打了字的「自己輸入」
    review = out["review"]
    assert review["chips"] == ["✔ 年度", "✔ 格式", "⊘ 備註", "✔ 送出"]
    assert "確認你的回答" in review["text"] and "→ 2024 年" in review["text"]
    assert "→ Excel、CSV、加摘要" in review["text"] and "→ （略過）" in review["text"]
    assert answers_sent(out) == [
        {"selected": ["2024 年"], "text": None, "skipped": False},
        {"selected": ["Excel", "CSV"], "text": "加摘要", "skipped": False},
        {"selected": [], "text": None, "skipped": True}]
    assert "✔ 年度：2024 年" in out["after"]["text"] and "⊘ 備註：略過" in out["after"]["text"]
    assert out["after"]["buttons"] == []                                         # 送出後卡片換成摘要，不能再按


def test_a_question_left_untouched_is_skipped_on_submit(tmp_path):
    out = drive(tmp_path, f"""
        h.handle({json.dumps(event(YEAR, NOTE))});
        h.click("送出");                           // 直接跳到送出步驟
        const review = h.summary();
        h.click("送出回答"); await h.settle();
        return {{review, fetches: h.fetches}};""")

    assert "→ （略過）" in out["review"]["text"] and out["review"]["chips"][2] == "✔ 送出"   # 送出分頁一直帶打勾（和 Claude Code 一樣），沒答的題目照樣略過
    assert answers_sent(out) == [{"selected": [], "text": None, "skipped": True}] * 2


def test_cancel_on_the_review_step_skips_every_question(tmp_path):
    out = drive(tmp_path, f"""
        h.handle({json.dumps(event(YEAR, FORMAT))});
        h.choose("2024 年"); h.click("送出"); h.click("取消");
        await h.settle();
        return {{fetches: h.fetches}};""")

    assert answers_sent(out) == [{"selected": [], "text": None, "skipped": True}] * 2


def test_a_single_multi_select_question_still_has_tabs_and_a_submit_step(tmp_path):
    out = drive(tmp_path, f"""
        h.handle({json.dumps(event(FORMAT))});
        h.choose("PDF");
        const chips = h.summary().chips;
        h.click("檢查回答"); h.click("送出回答"); await h.settle();
        return {{chips, fetches: h.fetches}};""")

    assert out["chips"] == ["✔ 格式", "✔ 送出"]
    assert answers_sent(out) == [{"selected": ["PDF"], "text": None, "skipped": False}]


def test_escape_on_the_only_question_skips_it_and_sends(tmp_path):
    out = drive(tmp_path, f"""
        h.handle({json.dumps(event(YEAR))});
        h.key("Escape", h.card()); await h.settle();
        return {{fetches: h.fetches}};""")

    assert answers_sent(out) == [{"selected": [], "text": None, "skipped": True}]


def test_a_free_text_question_sends_what_was_typed(tmp_path):
    out = drive(tmp_path, f"""
        h.handle({json.dumps(event(NOTE))});
        const before = h.summary();
        h.type("金額用千元"); h.key("Enter"); await h.settle();
        return {{before, fetches: h.fetches}};""")

    assert out["before"]["options"] == [["", "radio", False]]   # 只有「自己輸入」那一列
    assert answers_sent(out) == [{"selected": [], "text": "金額用千元", "skipped": False}]


def test_a_failed_send_keeps_the_card_so_the_answer_can_be_sent_again(tmp_path):
    out = drive(tmp_path, f"""
        h.handle({json.dumps(event(YEAR))});
        h.config.answerFails = true;
        h.choose("2024 年"); await h.settle();
        const failed = h.summary();
        h.config.answerFails = false;
        h.click("送出回答"); await h.settle();
        return {{failed, after: h.summary(), fetches: h.fetches}};""")

    assert "沒有送出" in out["failed"]["text"] and out["failed"]["disabled"] is False
    posts = [f for f in out["fetches"] if f["url"] == "/answer"]
    assert len(posts) == 2 and posts[0]["body"] == posts[1]["body"]
    assert "✔ 年度：2024 年" in out["after"]["text"]


def test_a_subagents_question_names_the_subagent(tmp_path):
    out = drive(tmp_path, f"""
        h.handle({json.dumps(event(YEAR, agent="sub1"))});
        return h.summary().text;""")

    assert out.startswith("sub1 想問你")


def test_an_expired_question_says_so_after_sending(tmp_path):
    out = drive(tmp_path, f"""
        h.handle({json.dumps(event(YEAR))});
        h.config.answerOk = false;
        h.choose("2024 年"); await h.settle();
        return h.summary().text;""")

    assert "這個提問已失效" in out
