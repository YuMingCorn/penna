"""Phase 2 Task 7：分隔線右端的歷史計數，與唯讀的 /recap。"""

from __future__ import annotations

import asyncio
import copy
import io
from pathlib import Path

import pytest
from rich.console import Console

from penna.cli.commands import COMMANDS, dispatch, print_help
from penna.cli.history import PennaHistory
from penna.context.recap import (RECAP_TITLE, SECTIONS, build_recap, gather, local_recap, pick_models, recap_request,
                                 transcript)
from penna.context.session import Session
from penna.runtime import events as ev
from penna.task.store import TaskStore

from .helpers.node_config import make_app, out
from .helpers.screen import Harness, rule_text, until

PAGE_UP = "\x1b[5~"


# ---- PennaHistory.count / limit ----

def test_history_count_and_limit(tmp_path):
    h = PennaHistory(tmp_path / "history.jsonl", size=3)
    assert (h.count, h.limit) == (0, 3)
    assert h.record("a") and h.count == 1
    assert not h.record("a") and h.count == 1                   # 連續重複不算
    assert not h.record("/config set api_key=sk-123") and h.count == 1   # 祕密不記
    h.record("b"), h.record("c"), h.record("d")
    assert h.count == 3                                          # 上限 3
    again = PennaHistory(tmp_path / "history.jsonl", size=100)
    assert again.count == 4 and again.limit == 100               # 從檔案讀回來（檔案裡有 4 筆）
    assert PennaHistory(None).count == 0


# ---- 分隔線 ----

@pytest.mark.asyncio
async def test_rule_shows_history_count_and_updates_after_each_submit(tmp_path):
    async with Harness(tmp_path) as h:
        assert "history" not in rule_text(h.screen)                # InMemoryHistory 沒有計數
        h.screen.set_history(PennaHistory(tmp_path / "history.jsonl", size=100))
        assert rule_text(h.screen).strip() == "0/100 history"
        h.keys("第一句\r")
        assert await asyncio.wait_for(h.router.next_prompt(), 5) == "第一句"
        await until(lambda: "1/100 history" in rule_text(h.screen))
        h.keys("第二句\r")
        await asyncio.wait_for(h.router.next_prompt(), 5)
        await until(lambda: "2/100 history" in rule_text(h.screen))


@pytest.mark.asyncio
async def test_scrolled_rule_merges_position_and_history_count(tmp_path):
    async with Harness(tmp_path) as h:
        hist = PennaHistory(tmp_path / "history.jsonl", size=100)
        for i in range(12):
            hist.record(f"line {i}")
        h.screen.set_history(hist)
        for i in range(200):
            h.screen.console.print(f"out {i}")
        h.keys(PAGE_UP)
        await until(lambda: not h.screen.transcript.at_bottom())
        rule = rule_text(h.screen)
        assert "↑ 第" in rule and rule.rstrip().endswith("· 12/100 history")
        assert "Ctrl+End 回到底部" in rule


def test_narrow_scrolled_rule_drops_the_history_count_first(tmp_path):
    from prompt_toolkit.data_structures import Size
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output import DummyOutput
    from prompt_toolkit.utils import get_cwidth

    from penna.cli.screen import FullScreen
    from penna.cli.tui_state import unseen

    class Narrow(DummyOutput):
        def get_size(self) -> Size:
            return Size(rows=24, columns=40)

    with create_pipe_input() as inp:
        screen = FullScreen(workdir=tmp_path, input=inp, output=Narrow(), guard_s=0)
        screen.set_history(PennaHistory(tmp_path / "h.jsonl", size=100))
        assert rule_text(screen).strip() == "0/100 history"
        for i in range(5000):
            screen.console.print(f"line {i}")
        screen.transcript.scroll_to_top()
        screen.ui.store.update(unseen(True))
        row = rule_text(screen)
        assert get_cwidth(row) <= 40 and "有新輸出" in row and "history" not in row
        screen.transcript.resize(70, 24)
        row = rule_text(screen)
        assert get_cwidth(row) <= 70 and "↑ 第 1 / 5,000 行" in row and "0/100 history" in row


# ---- recap：本機部分 ----

def _call(cid: str, name: str, args: str) -> dict:
    return {"id": cid, "type": "function", "function": {"name": name, "arguments": args}}


MESSAGES = [
    {"role": "user", "content": "幫我把 parser 改成支援 TOML"},
    {"role": "assistant", "content": "先看看 parser。", "tool_calls": [_call("1", "Read", '{"file_path": "src/parser.py"}')]},
    {"role": "tool", "tool_call_id": "1", "content": "def parse(): ..."},
    {"role": "assistant", "content": "", "tool_calls": [
        _call("2", "Edit", '{"file_path": "src/parser.py", "old_string": "a", "new_string": "b"}'),
        _call("3", "Write", '{"file_path": "tests/test_toml.py", "content": "x"}')]},
    {"role": "tool", "tool_call_id": "2", "content": "ok"},
    {"role": "tool", "tool_call_id": "3", "content": "ok"},
    {"role": "assistant", "content": "已改用 tomllib，測試寫好了。"},
    {"role": "user", "content": "TOML 的錯誤訊息要中文"},
]


def _tasks(tmp_path: Path) -> TaskStore:
    store = TaskStore(tmp_path / "tasks")
    done = store.create("改 parser")
    store.update(done.id, status="completed")
    store.create("錯誤訊息改中文")
    t = store.create("補文件")
    store.update(t.id, status="in_progress")
    return store


def test_gather_extracts_goal_files_tools_and_open_tasks(tmp_path):
    before = copy.deepcopy(MESSAGES)
    facts = gather(MESSAGES, _tasks(tmp_path).list(), focus="toml")
    assert MESSAGES == before
    assert facts.goal == "幫我把 parser 改成支援 TOML" and facts.latest == "TOML 的錯誤訊息要中文"
    assert facts.files == ("src/parser.py", "tests/test_toml.py")
    assert dict(facts.tool_counts) == {"Read": 1, "Edit": 1, "Write": 1}
    assert [t.split("（")[0] for t in facts.open_tasks] == ["#3 補文件", "#2 錯誤訊息改中文"]   # 進行中的排前面
    assert facts.next_task.startswith("#3 補文件")
    assert facts.focus_hits and all("toml" in h.lower() for h in facts.focus_hits)


def test_local_recap_has_every_section_and_the_focus():
    text = local_recap(gather(MESSAGES, (), focus="錯誤訊息"), focus="錯誤訊息")
    for s in SECTIONS:
        assert f"## {s}" in text
    assert "src/parser.py" in text and "重點：錯誤訊息" in text and "Edit ×1" in text
    empty = local_recap(gather([{"role": "user", "content": "hi"}]))
    assert "- 無" in empty


def test_transcript_keeps_the_first_request_and_the_newest_messages():
    many = [{"role": "user", "content": "最初的目標"}] + [
        {"role": "assistant", "content": f"步驟 {i} " + "x" * 200} for i in range(400)]
    text = transcript(many, budget=5000)
    assert text.startswith("USER: 最初的目標") and "步驟 399" in text and "步驟 0 " not in text
    assert "earlier messages left out" in text and len(text) <= 5200


def test_recap_request_is_new_text_and_carries_the_focus():
    req = recap_request(MESSAGES, gather(MESSAGES), focus="錯誤訊息")
    assert [m["role"] for m in req] == ["system", "user"]
    assert all(m is not req_m for m in MESSAGES for req_m in req)
    assert "錯誤訊息" in req[1]["content"] and "src/parser.py" in req[1]["content"]
    assert "tool_calls" not in req[1]


class FakeModel:
    def __init__(self, name: str, reply: str | Exception = "## 目標與主題\n- TOML") -> None:
        self.name, self.reply, self.requests = name, reply, []

    async def stream(self, messages, tools):
        self.requests.append((messages, tools))
        if isinstance(self.reply, Exception):
            raise self.reply
        yield ev.TextDelta(text=self.reply)


def test_pick_models_prefers_a_fast_node_then_the_current_model():
    from types import SimpleNamespace as NS

    cur, fast = FakeModel("cur"), FakeModel("fast")
    pool = NS(configs={"default": NS(tier="primary"), "quick": NS(tier="fast")}, models={"default": cur, "quick": fast})
    assert pick_models(pool, cur) == [fast, cur]
    assert pick_models(NS(configs={"default": NS(tier="primary")}, models={"default": cur}), cur) == [cur]
    assert pick_models(NS(configs={"default": NS(tier="fast")}, models={"default": cur}), cur) == [cur]


@pytest.mark.asyncio
async def test_build_recap_falls_back_to_the_next_model_and_then_to_local():
    bad, good = FakeModel("bad", RuntimeError("timeout")), FakeModel("good", "## 目標與主題\n- 模型寫的")
    r = await build_recap(MESSAGES, (), [bad, good], ev.stream_text)
    assert r.text.endswith("模型寫的") and r.source == "good" and not r.fallback_reason
    r = await build_recap(MESSAGES, (), [bad, FakeModel("empty", "  ")], ev.stream_text)
    assert "## 下一步" in r.text and r.source == "" and "空白" in r.fallback_reason


# ---- /recap 指令 ----

def _app_with_wal(tmp_path: Path):
    app = make_app(tmp_path)
    session = Session.create(tmp_path, persist=True)
    for m in MESSAGES:
        session.append(copy.deepcopy(m))
    app.agent.scope.session = session
    app.agent.services.tasks = _tasks(tmp_path)
    return app, session


@pytest.mark.asyncio
async def test_recap_is_registered_in_help_menu_and_completion():
    assert any(c.name == "/recap" and c.args == "[重點]" for c in COMMANDS)
    console = Console(file=io.StringIO(), width=200, force_terminal=False)
    print_help(console)
    assert "/recap" in console.file.getvalue()
    from penna.cli.completion import make_completer
    from prompt_toolkit.completion import CompleteEvent
    from prompt_toolkit.document import Document

    comp = make_completer([(c.name, c.desc) for c in COMMANDS], Path("."), lambda: None)
    names = [c.text for c in comp.get_completions(Document("/rec"), CompleteEvent())]
    assert any(n.lstrip("/").startswith("recap") or n == "/recap" for n in names), names


@pytest.mark.asyncio
async def test_recap_on_an_empty_conversation_says_so(tmp_path):
    app = make_app(tmp_path)
    await dispatch("/recap", app)
    assert "還沒有對話可以摘要" in out(app) and RECAP_TITLE not in out(app)


@pytest.mark.asyncio
async def test_recap_uses_the_model_and_changes_nothing(tmp_path):
    app, session = _app_with_wal(tmp_path)
    model = FakeModel("lead", "## 目標與主題\n- 讓 parser 支援 TOML\n## 下一步\n- 錯誤訊息改中文")
    app.agent.scope.model = model
    before_msgs = copy.deepcopy(session.messages)
    before_wal = session.path.read_bytes()
    before_tasks = [(t.id, t.status, t.updatedAt) for t in app.agent.services.tasks.list()]
    await dispatch("/recap 錯誤訊息", app)
    o = out(app)
    assert RECAP_TITLE in o and "讓 parser 支援 TOML" in o and "重點：錯誤訊息" in o and "本機" not in o
    sent = model.requests[0][0][1]["content"]
    assert "錯誤訊息" in sent and "#3 補文件" in sent and model.requests[0][1] == []
    assert session.messages == before_msgs and session.path.read_bytes() == before_wal
    assert [(t.id, t.status, t.updatedAt) for t in app.agent.services.tasks.list()] == before_tasks


@pytest.mark.asyncio
async def test_recap_falls_back_to_a_local_summary_when_the_model_fails(tmp_path):
    app, session = _app_with_wal(tmp_path)
    app.agent.scope.model = FakeModel("lead", ConnectionError("連不上"))
    before_wal = session.path.read_bytes()
    await dispatch("/recap", app)
    o = out(app)
    assert RECAP_TITLE in o and "src/parser.py" in o and "#3 補文件" in o
    assert "模型摘要失敗" in o and "連不上" in o and "本機整理的摘要" in o
    assert session.path.read_bytes() == before_wal
