"""記憶回憶：標題清單、LLM 挑選、關鍵字退路、挑中記憶的全文渲染。"""

from __future__ import annotations

import json

import pytest

from penna.context.memory import (keyword_select, render_selected_memories, scan_headers,
                                  select_relevant_memories)

from .fake import FakeModel, text
from .memory_helpers import layout_at, write_md


@pytest.fixture
def memdir(tmp_path):
    """一個記憶資料夾：三個私有主題加團隊的一個。"""
    d = tmp_path / "mem"
    write_md(d / "user_prefers-zh.md", "回答一律用繁體中文。", name="prefers-zh", description="使用者偏好繁體中文",
             type="user")
    write_md(d / "feedback_testing.md", "這個專案用 `uv run pytest -q`。", name="How to run the tests",
             description="Run the tests with pytest", type="feedback")
    write_md(d / "project_db-schema.md", "orders 表有 user_id 外鍵。", name="db-schema",
             description="Database schema notes for orders", type="project")
    write_md(d / "team" / "reference_deploy.md", "先跑 `make deploy-staging`。", name="deploy-notes",
             description="How the team deploys to staging", type="reference")
    return layout_at(d, team=True)


class BoomModel:
    name = "boom"

    async def stream(self, messages, tools):
        raise RuntimeError("model down")
        yield  # pragma: no cover


def rels(headers):
    return [h.rel for h in headers]


@pytest.mark.asyncio
async def test_llm_selection_sends_a_catalog_of_headers_without_bodies(memdir):
    headers = scan_headers(memdir)
    by_rel = {h.rel: i for i, h in enumerate(headers)}
    deploy = by_rel["team/reference_deploy.md"]
    model = FakeModel(text('I pick these:\n```json\n["team/reference_deploy.md", ' + str(by_rel["feedback_testing.md"])
                           + "]\n```"))
    picked = await select_relevant_memories(headers, "怎麼部署到 staging？", model, max_selected=3)
    assert rels(picked.headers) == ["team/reference_deploy.md", "feedback_testing.md"] and picked.method == "model"
    system, user = model.requests[0]
    assert system["role"] == "system" and "JSON" in system["content"]
    catalog = [json.loads(line) for line in user["content"].split("<memories>\n")[1].split("\n</memories>")[0].splitlines()]
    assert sorted(c["slug"] for c in catalog) == sorted(rels(headers))
    assert catalog[deploy] == {"index": deploy, "scope": "project", "ownership": "team",
                               "slug": "team/reference_deploy.md",
                               "name": "deploy-notes", "description": "How the team deploys to staging",
                               "type": "reference"}
    assert "orders 表" not in user["content"] and "怎麼部署到 staging？" in user["content"]   # 目錄不含內文


@pytest.mark.asyncio
async def test_llm_selection_accepts_an_object_and_respects_an_empty_list(memdir):
    headers = scan_headers(memdir)
    picked = await select_relevant_memories(headers, "x", FakeModel(text('{"selected": [1]}')))
    assert rels(picked.headers) == [headers[1].rel]
    picked = await select_relevant_memories(headers, "database orders", FakeModel(text("[]")))
    assert picked.headers == [] and picked.method == "model"     # 模型明確說沒有相關的：不退回關鍵字


@pytest.mark.asyncio
@pytest.mark.parametrize("model", [None, BoomModel(), FakeModel(text("no idea, sorry")), FakeModel(text("[99]"))])
async def test_keyword_fallback_is_deterministic(memdir, model):
    headers = scan_headers(memdir)
    picked = await select_relevant_memories(headers, "Update database schema for orders", model)
    assert rels(picked.headers) == ["project_db-schema.md"] and picked.method == "keyword"   # 沒有模型、出錯、無效回覆都算關鍵字


@pytest.mark.asyncio
async def test_no_headers_or_no_room_means_no_selection_and_no_model_call(memdir):
    model = FakeModel()
    assert (await select_relevant_memories([], "x", model)).headers == []
    assert (await select_relevant_memories(scan_headers(memdir), "x", model, max_selected=0)).method == "none"
    assert model.requests == []


def test_keyword_select_weights_the_name_and_reads_cjk(memdir):
    headers = scan_headers(memdir)
    assert rels(keyword_select(headers, "請用繁體中文回答", 5)) == ["user_prefers-zh.md"]
    assert rels(keyword_select(headers, "run the tests", 5))[0] == "feedback_testing.md"
    assert keyword_select(headers, "!!!", 5) == [] and keyword_select(headers, "sql", 0) == []


def test_rendering_reads_the_body_now_and_drops_files_that_vanished_or_escape(memdir, tmp_path):
    headers = scan_headers(memdir)
    assert render_selected_memories([]) == ""
    block = render_selected_memories(headers, memdir)
    assert block.startswith("<selected-memories>") and block.endswith("</selected-memories>")
    assert "orders 表有 user_id 外鍵。" in block and 'ownership="team"' in block and "name: " not in block   # frontmatter 不進內文
    gone = headers[0]
    gone.path.unlink()
    assert render_selected_memories([gone], memdir) == ""     # 檔案在掃描之後被刪掉：略過，不丟錯
    other = layout_at(tmp_path / "elsewhere")
    assert render_selected_memories(headers[1:], other) == ""     # 路徑不在給定的資料夾裡：整段略過


@pytest.mark.asyncio
async def test_the_selector_asks_for_precision_and_sees_the_recent_tools(memdir):
    headers = scan_headers(memdir)
    model = FakeModel(text("[]"))
    picked = await select_relevant_memories(headers, "fix the grep call", model, recent_tools=["Grep", "Read", "Grep"])
    assert picked.headers == [] and picked.method == "model"
    system, user = model.requests[0]
    assert "would change what the assistant does" in system["content"] and "[] is a normal answer" in system["content"]
    assert "<recent-tools>" in system["content"]
    assert "<recent-tools>Grep, Read</recent-tools>" in user["content"]
    assert user["content"].index("</memories>") < user["content"].index("<recent-tools>") \
        < user["content"].index("<user-message>")


@pytest.mark.asyncio
async def test_no_recent_tools_leaves_the_line_out(memdir):
    model = FakeModel(text("[]"))
    await select_relevant_memories(scan_headers(memdir), "hello", model)
    assert "<recent-tools>" not in model.requests[0][1]["content"]


def test_recent_tool_names_come_from_the_latest_assistant_tool_calls():
    from penna.runtime.loop import _recent_tool_names

    def turn(*names):
        return {"role": "assistant", "content": "", "tool_calls": [
            {"id": n, "type": "function", "function": {"name": n, "arguments": "{}"}} for n in names]}

    msgs = [turn("Bash"), {"role": "tool", "content": "x"}, turn("Read", "Grep"), {"role": "user", "content": "q"},
            {"role": "assistant", "content": "done"}, turn("Grep")]
    assert _recent_tool_names(msgs) == ["Grep", "Read", "Bash"]
    assert _recent_tool_names(msgs, turns=1) == ["Grep"]
