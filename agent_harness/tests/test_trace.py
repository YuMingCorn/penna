"""trace 目錄：完整工具輸出、模型呼叫、事件都落盤，可以用 jq / rg 追查。"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from agent_harness.context.session import Session
from agent_harness.permission.engine import PermissionEngine
from agent_harness.runtime import events as ev
from agent_harness.runtime.loop import AgentContext, query
from agent_harness.runtime.trace import Trace, traces_dir
from agent_harness.tools.base import MAX_OUTPUT, Tool, ToolOutput, limit_output, obj

from .fake import FakeModel, call, text

BIG = "".join(f"line {i:05d}\n" for i in range(10_000))          # 110k 字，開頭與結尾都可辨認
TAIL_MARK = "FAILED tests/test_x.py::test_y - AssertionError"


def _big_tool() -> Tool:
    async def run(args, ctx):
        return ToolOutput(BIG + TAIL_MARK, True, exit_code=1)
    return Tool("Big", "prints a lot", obj({}), run, read_only=True, auto_allow=True)


def _ctx(tmp_path, model, *tools: Tool) -> tuple[AgentContext, Session]:
    ctx = AgentContext(workdir=tmp_path, model=model, permissions=PermissionEngine(tmp_path))
    ctx.tools.add(*tools)
    return ctx, Session.create(tmp_path)


def _rows(session: Session) -> list[dict]:
    path = session.trace.root / "events.jsonl"
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines()]


async def _run(gen) -> list:
    return [e async for e in gen]


def test_limit_output_keeps_head_and_tail_and_names_the_file():
    shown = limit_output(BIG + TAIL_MARK, 3000, ".agent/traces/r/outputs/000003-Big.txt")
    assert len(shown) < 3200
    assert shown.startswith("line 00000") and shown.endswith(TAIL_MARK)
    assert ".agent/traces/r/outputs/000003-Big.txt" in shown
    assert limit_output("short", 3000, "x") == "short"


@pytest.mark.asyncio
async def test_full_tool_output_is_saved_and_model_sees_head_tail_and_path(tmp_path):
    model = FakeModel(call("Big", {}), text("done"))
    ctx, s = _ctx(tmp_path, model, _big_tool())
    events = await _run(query("run it", ctx=ctx, session=s))

    result = next(e for e in events if isinstance(e, ev.ToolResult))
    assert result.exit_code == 1 and result.is_error and result.duration_s >= 0
    assert result.output_path.startswith(".agent/traces/") and result.output_path.endswith("-Big.txt")
    saved = (tmp_path / result.output_path).read_text(encoding="utf-8")
    assert saved == BIG + TAIL_MARK                                   # 完整、未截斷
    seen = model.requests[1][-1]["content"]                          # 第二輪模型看到的工具結果
    assert len(seen) <= MAX_OUTPUT + 200 and seen.endswith(TAIL_MARK) and result.output_path in seen


@pytest.mark.asyncio
async def test_trace_records_manifest_request_model_calls_prompts_and_events(tmp_path):
    model = FakeModel(call("Big", {}), text("done"))
    ctx, s = _ctx(tmp_path, model, _big_tool())
    await _run(query("run it", ctx=ctx, session=s))

    root = traces_dir(tmp_path / ".agent") / s.id
    manifest = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["schema"] == 1 and manifest["run_id"] == s.id and manifest["session_file"] == str(s.path)
    assert len(manifest["harness_source_sha"]) == 12
    assert (root.parent / ".gitignore").read_text(encoding="utf-8").splitlines()[-1] == "*"

    rows = _rows(s)
    assert [r["seq"] for r in rows] == list(range(1, len(rows) + 1))
    out_row = next(r for r in rows if r["type"] == "tool_output")
    assert out_row["file"] == f"outputs/{out_row['seq']:06d}-Big.txt" and out_row["chars"] == len(BIG + TAIL_MARK)
    types = [r["type"] for r in rows]
    assert types[0] == "process_start" and "request" in types and types[-1] == "done"
    req = next(r for r in rows if r["type"] == "request")
    assert req["prompt"] == "run it" and req["model"] == "fake" and req["permission_mode"] == "default"

    calls = [r for r in rows if r["type"] == "model_call"]
    assert [c["tool_calls"] for c in calls] == [1, 0] and all(c["role"] == "turn" for c in calls)
    prompt_file = root / "prompts" / f"{calls[0]['prompt_sha']}.txt"
    assert prompt_file.read_text(encoding="utf-8") == ctx.system_prompt()
    tools = json.loads((root / "tools" / f"{calls[0]['tools_sha']}.json").read_text(encoding="utf-8"))
    assert any(t["function"]["name"] == "Big" for t in tools)
    assert calls[1]["message_shas"][:len(calls[0]["message_shas"])] == calls[0]["message_shas"]   # 前綴共用同一批檔案

    tr = next(r for r in rows if r["type"] == "tool_result")
    assert tr["exit_code"] == 1 and tr["output_path"].endswith("-Big.txt")


@pytest.mark.asyncio
async def test_every_turn_request_can_be_rebuilt_from_the_trace_even_after_clearing(tmp_path):
    import copy

    from agent_harness.context.compact import CompactionConfig, is_cleared

    class Snapshotting(FakeModel):
        """記下模型收到的請求當下的樣子（壓縮會就地改舊訊息，留參照不準）。"""
        sent: list[list[dict]] = []

        def stream(self, messages, tools):
            self.sent.append(copy.deepcopy(messages))
            return super().stream(messages, tools)

    model = Snapshotting(call("Big", {}, "c1"), call("Big", {}, "c2"), call("Big", {}, "c3"), text("done"))
    model.sent = []
    ctx, s = _ctx(tmp_path, model, _big_tool())
    ctx.compaction = CompactionConfig(clear_at=1_000, summarize_at=10**9, keep_tool_results=1)
    events = await _run(query("run it", ctx=ctx, session=s))
    assert any(isinstance(e, ev.CompactionDone) for e in events)

    root = s.trace.root
    calls = [r for r in _rows(s) if r["type"] == "model_call" and r["role"] == "turn"]
    assert len(calls) == len(model.sent) == 4
    for c, sent in zip(calls, model.sent):
        system = (root / "prompts" / f"{c['prompt_sha']}.txt").read_text(encoding="utf-8")
        rebuilt = [{"role": "system", "content": system}] + [
            json.loads((root / "messages" / f"{sha}.json").read_text(encoding="utf-8")) for sha in c["message_shas"]]
        assert rebuilt == sent
    assert any(is_cleared(m.get("content")) for m in model.sent[-1])     # 最後一輪真的送了被清掉的版本
    assert any(r["type"] == "compaction_cleared" for r in _rows(s))


@pytest.mark.asyncio
async def test_cleared_tool_result_points_at_its_full_output_and_read_may_open_it(tmp_path):
    import re

    from agent_harness.context.compact import CompactionConfig, is_cleared
    from agent_harness.tools import default_tools

    model = FakeModel(call("Big", {}, "c1"), call("Big", {}, "c2"), call("Big", {}, "c3"), text("done"))
    ctx, s = _ctx(tmp_path, model, _big_tool())
    ctx.compaction = CompactionConfig(clear_at=1_000, summarize_at=10**9, keep_tool_results=1)
    await _run(query("run it", ctx=ctx, session=s))

    cleared = [m["content"] for m in model.requests[-1] if m.get("role") == "tool" and is_cleared(m["content"])]
    assert len(cleared) == 2
    read = default_tools().get("Read")
    for content in cleared:
        path = re.search(r"完整輸出存在 (\S+)，", content).group(1)
        assert not Path(path).is_absolute() and path.startswith(".agent/traces/")
        assert (tmp_path / path).read_text(encoding="utf-8") == BIG + TAIL_MARK       # 指向它自己的完整輸出
        assert PermissionEngine(tmp_path).check(read, {"file_path": path}).verdict == "allow"


def _seed_conversation(s: Session) -> None:
    """一個請求的長對話：之後的 user 訊息都是背景通知與 stop hook 回饋，不是新的請求。"""
    for m in ({"role": "user", "content": "ORIGINAL REQUEST: refactor the parser " + "x" * 300},
              {"role": "assistant", "content": "a1 " + "y" * 300},
              {"role": "user", "content": "<background-job-done>bg_1 exited 0</background-job-done>"},
              {"role": "assistant", "content": "a2"},
              {"role": "user", "content": "<stop-hook-feedback>\nkeep going\n</stop-hook-feedback>"},
              {"role": "assistant", "content": "a3 latest"}):
        s.append(m)


@pytest.mark.asyncio
@pytest.mark.parametrize("reply,marker", [("", "摘要失敗"), ("THE SUMMARY", "THE SUMMARY")])
async def test_summary_keeps_recent_tail_and_the_verbatim_request(tmp_path, reply, marker):
    from agent_harness.context.compact import CompactionConfig
    from agent_harness.runtime.loop import _compact, _Tokens

    ctx, s = _ctx(tmp_path, FakeModel(text(reply)))
    ctx.compaction = CompactionConfig(clear_at=10, summarize_at=20, keep_recent_turns=2)
    _seed_conversation(s)
    request = s.messages[0]["content"]
    await _run(_compact(ctx, s, _Tokens(), request))

    first = s.messages[0]["content"]
    assert marker in first
    assert f"<current-request>\n{request}\n</current-request>" in first     # 原文，不是摘要裡的轉述
    assert [m["content"] for m in s.messages[1:]] == ["a2", "<stop-hook-feedback>\nkeep going\n</stop-hook-feedback>",
                                                      "a3 latest"]                # 最近的尾段原樣保留
    assert "bg_1 exited 0" in first                                           # 尾段第一則併在標頭後面


@pytest.mark.asyncio
async def test_summary_does_not_repeat_a_request_that_is_still_in_the_tail(tmp_path):
    from agent_harness.context.compact import CompactionConfig
    from agent_harness.runtime.loop import _compact, _Tokens

    ctx, s = _ctx(tmp_path, FakeModel(text("S")))
    ctx.compaction = CompactionConfig(clear_at=10, summarize_at=20, keep_recent_turns=2)
    _seed_conversation(s)
    s.append({"role": "user", "content": "NEW REQUEST: add tests"})
    s.append({"role": "assistant", "content": "ok"})
    await _run(_compact(ctx, s, _Tokens(), "NEW REQUEST: add tests"))
    assert sum(str(m["content"]).count("NEW REQUEST: add tests") for m in s.messages) == 1


def test_output_lookup_never_points_at_another_calls_output(tmp_path):
    s = Session.create(tmp_path)
    t = s.trace
    lead = t.tool_output("call_0", "Bash", "lead out", agent="lead")
    sub = t.tool_output("call_0", "Bash", "sub out", agent="sub1")          # 父子都用 call_0
    assert (t.output_path("lead", "call_0"), t.output_path("sub1", "call_0")) == (str(lead), str(sub))
    t.tool_output("call_0", "Bash", "lead again", agent="lead")             # 同一個 agent 重用 id
    assert t.output_path("lead", "call_0") == ""                             # 寧可不給，也不給錯
    from agent_harness.runtime import trace as trace_mod
    trace_mod._OPEN.pop(t.root)
    again = Trace.for_session(Session(s.path))                               # 新行程：從 events.jsonl 接回對照表
    assert (again.output_path("lead", "call_0"), again.output_path("sub1", "call_0")) == ("", str(sub))


def test_clearing_never_makes_a_message_longer():
    from agent_harness.context.compact import clear_old_tool_outputs
    msgs = [{"role": "tool", "tool_call_id": "c1", "content": "x" * 250},
            {"role": "tool", "tool_call_id": "c2", "content": "y" * 250}]
    cleared = clear_old_tool_outputs(msgs, 0, lambda _id: "very/long/" * 40 + "out.txt")
    assert cleared == [] and [m["content"] for m in msgs] == ["x" * 250, "y" * 250]


def test_gitignore_problems_never_skip_resume_or_manifest(tmp_path, monkeypatch):
    s = Session.create(tmp_path)
    s.trace.record("note")                                                   # seq 1 process_start、2 note
    root = s.trace.root
    (root.parent / ".gitignore").unlink()
    (root / "manifest.json").unlink()
    real_write = Path.write_text

    def refuse_gitignore(self, *a, **kw):
        if self.name == ".gitignore":
            raise PermissionError("read-only")
        return real_write(self, *a, **kw)
    monkeypatch.setattr(Path, "write_text", refuse_gitignore)
    from agent_harness.runtime import trace as trace_mod
    trace_mod._OPEN.pop(root)
    again = Trace.for_session(Session(s.path))                               # seq 3 process_start
    assert (root / "manifest.json").is_file() and "PermissionError" in again.failed
    assert again.record("note") == 4                                         # 序號照樣接續，沒有從 1 重來
    monkeypatch.undo()

    mine = tmp_path / "other" / ".agent" / "traces" / ".gitignore"
    mine.parent.mkdir(parents=True)
    mine.write_text("mine\n", encoding="utf-8")
    Trace.for_session(Session.create(tmp_path / "other"))
    assert mine.read_text(encoding="utf-8") == "mine\n"                     # 使用者自己的檔案不覆寫


@pytest.mark.asyncio
async def test_manual_compact_writes_no_current_request_block(tmp_path):
    from agent_harness.context.compact import CompactionConfig
    from agent_harness.runtime.loop import _contains_text, compact_now

    ctx, s = _ctx(tmp_path, FakeModel(text("S")))
    ctx.compaction = CompactionConfig(keep_recent_turns=2)
    _seed_conversation(s)
    await _run(compact_now(ctx, s))
    assert "<current-request>" not in s.messages[0]["content"]
    assert not _contains_text([{"role": "user", "content": "see the prefix"}], "fix")      # 不是段落就不算
    assert _contains_text([{"role": "user", "content": "<notice>\n\nfix"}], "fix")


@pytest.mark.asyncio
async def test_session_without_persistence_has_no_trace(tmp_path):
    model = FakeModel(call("Big", {}), text("done"))
    ctx = AgentContext(workdir=tmp_path, model=model, permissions=PermissionEngine(tmp_path))
    ctx.tools.add(_big_tool())
    s = Session(tmp_path / "x.jsonl", persist=False)
    events = await _run(query("run it", ctx=ctx, session=s))
    result = next(e for e in events if isinstance(e, ev.ToolResult))
    assert s.trace is None and result.output_path == ""
    assert "the full output was not saved" in result.content and result.content.endswith(TAIL_MARK)
    assert not (tmp_path / ".agent").exists()


@pytest.mark.asyncio
async def test_subagent_events_are_written_once_into_the_parent_trace(tmp_path):
    model = FakeModel(call("Agent", {"description": "d", "prompt": "do it"}),   # lead 派子 agent
                      call("Big", {}, id_="c9"), text("child done"),           # 子 agent
                      text("lead done"))
    ctx, s = _ctx(tmp_path, model, _big_tool())
    ctx.enable_subagents()
    await _run(query("go", ctx=ctx, session=s))

    rows = _rows(s)
    child_results = [r for r in rows if r["type"] == "tool_result" and r["name"] == "Big"]
    assert len(child_results) == 1 and child_results[0]["agent"] != "lead"
    assert {r["agent"] for r in rows if r["type"] == "request"} == {"lead", child_results[0]["agent"]}
    runs = [p.name for p in (tmp_path / ".agent" / "traces").iterdir() if p.is_dir()]
    assert runs == [s.id]                                              # 子 agent 沒有自己的 trace 目錄


@pytest.mark.asyncio
async def test_cancelled_request_ends_with_done_in_the_trace(tmp_path):
    class Hanging:
        name = "hanging"

        async def stream(self, messages, tools):
            yield ev.TextDelta(text="partial")
            await asyncio.sleep(3600)

    ctx, s = _ctx(tmp_path, Hanging())
    seen = []

    async def consume():
        async for e in query("x", ctx=ctx, session=s):
            seen.append(e)

    task = asyncio.ensure_future(consume())
    while not seen or not isinstance(seen[-1], ev.TextDelta):
        await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    rows = _rows(s)
    call_row = next(r for r in rows if r["type"] == "model_call")
    assert call_row["error"].startswith("CancelledError")
    assert rows[-1]["type"] == "done" and rows[-1]["stop_reason"] == "interrupted"


@pytest.mark.asyncio
async def test_bash_timeout_keeps_output_printed_before_the_kill(tmp_path):
    import sys

    from agent_harness.tools.bash import JobManager, bash_tools
    from agent_harness.tools.base import ToolContext

    from .test_interrupt_io import shell_command
    script = tmp_path / "slow.py"
    script.write_text("import time\nprint('early-output', flush=True)\ntime.sleep(30)\n", encoding="utf-8")
    bash = next(t for t in bash_tools() if t.name == "Bash")
    out = await bash.run({"command": shell_command(sys.executable, str(script)), "timeout": 2},
                         ToolContext(workdir=tmp_path, agent_name="lead", jobs=JobManager()))
    assert out.is_error and "timed out after 2s" in out.content and "early-output" in out.content


@pytest.mark.asyncio
async def test_bash_exit_code_is_a_structured_field(tmp_path):
    import sys

    from agent_harness.tools.bash import JobManager, bash_tools
    from agent_harness.tools.base import ToolContext

    from .test_interrupt_io import shell_command
    script = tmp_path / "fail.py"
    script.write_text("import sys\nprint('boom')\nsys.exit(3)\n", encoding="utf-8")
    bash = next(t for t in bash_tools() if t.name == "Bash")
    tctx = ToolContext(workdir=tmp_path, agent_name="lead", jobs=JobManager())
    out = await bash.run({"command": shell_command(sys.executable, str(script))}, tctx)
    assert (out.is_error, out.exit_code) == (True, 3) and "boom" in out.content
    ok = await bash.run({"command": shell_command(sys.executable, "-c", "print(1)")}, tctx)
    assert (ok.is_error, ok.exit_code) == (False, 0)


def test_directory_walks_skip_transcripts_and_traces_unless_pointed_at(tmp_path):
    from agent_harness.tools.files import walk_files
    for rel in (".agent/traces/r/outputs/1-Bash.txt", ".agent/sessions/s.jsonl", ".agent/skills/x/SKILL.md",
                "src/traces/keep.txt"):
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text("x", encoding="utf-8")
    found = {Path(e.path).relative_to(tmp_path).as_posix() for e in walk_files(tmp_path, frozenset())}
    assert found == {".agent/skills/x/SKILL.md", "src/traces/keep.txt"}
    inside = {Path(e.path).name for e in walk_files(tmp_path / ".agent" / "traces", frozenset())}
    assert inside == {"1-Bash.txt"}


def test_lone_surrogates_are_kept_exactly_in_messages_and_outputs(tmp_path):
    s = Session.create(tmp_path)
    bad = "head\ud800tail"
    [sha] = s.trace.messages([{"role": "user", "content": bad}])
    saved = (s.trace.root / "messages" / f"{sha}.json").read_text(encoding="utf-8")   # 合法 UTF-8
    assert json.loads(saved) == {"role": "user", "content": bad}
    out = s.trace.tool_output("c1", "Read", "X" * 10 + bad + "END")
    assert out.read_bytes().decode("utf-8", errors="surrogatepass") == "X" * 10 + bad + "END"
    s.trace.record("note", text=bad)
    last = (s.trace.root / "events.jsonl").read_text(encoding="utf-8").splitlines()[-1]
    assert json.loads(last)["text"] == bad and s.trace.failed == ""


def test_resume_after_a_crash_mid_line_keeps_seq_increasing(tmp_path):
    s = Session.create(tmp_path)
    for n in range(3):
        s.trace.record("note", n=n)
    root = s.trace.root
    events = root / "events.jsonl"
    events.write_bytes(events.read_bytes()[:-15])                    # 最後一行寫到一半就當掉
    from agent_harness.runtime import trace as trace_mod
    trace_mod._OPEN.pop(root)
    again = Trace.for_session(Session(s.path))
    again.record("note", n=9)
    lines = events.read_text(encoding="utf-8").splitlines()
    seqs = []
    for x in lines:
        try:
            seqs.append(json.loads(x)["seq"])
        except ValueError:
            seqs.append(None)                                         # 殘缺的那一行
    # 原本 1–4（4 號殘缺）；接續的 process_start 與 note 各自獨立成行，拿到 5、6，沒有黏進殘缺那行
    assert seqs == [1, 2, 3, None, 5, 6]


def test_resumed_session_continues_sequence_numbers(tmp_path):
    s = Session.create(tmp_path)
    first = s.trace
    first.record("note", n=1)
    a = first.tool_output("c1", "Bash", "first output")              # 檔案也佔序號
    first.request_file("compact", {"x": 1})
    first.record("note", n=2)
    root = first.root
    from agent_harness.runtime import trace as trace_mod
    trace_mod._OPEN.pop(root)                                          # 模擬重開行程
    again = Trace.for_session(Session(s.path))
    b = again.tool_output("c1", "Bash", "second output")
    again.record("note", n=3)
    seqs = [json.loads(x)["seq"] for x in (root / "events.jsonl").read_text(encoding="utf-8").splitlines()]
    assert seqs == list(range(1, len(seqs) + 1))                      # 連續、不重複
    assert a != b and a.read_text(encoding="utf-8") == "first output"  # 接續後不會蓋掉舊的輸出檔
