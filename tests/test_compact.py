"""上下文壓縮、token 預算、重複失敗提醒、一律允許建議（全部用假模型）。"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from penna.runtime import events as ev
from penna.context.compact import (CLEARED, CompactionConfig, clear_old_tool_outputs, compute_compaction_thresholds,
                                   estimate_text, estimate_tokens, is_cleared, is_context_overflow)
from penna.runtime.loop import PermissionResult, query
from penna.runtime.compaction import compact_now
from penna.context.session import Session

from .fake import FakeModel, call, text
from .agent_factory import make_agent



def make(tmp_path: Path, model, **cfg):
    ctx = make_agent(tmp_path, model, compaction=CompactionConfig(**cfg), session=Session.create(tmp_path))
    return ctx, ctx.scope.session


async def collect(gen):
    return [e async for e in gen]


def of(events, cls):
    return [e for e in events if isinstance(e, cls)]


def test_estimate_counts_cjk_heavier():
    assert estimate_tokens([{"role": "user", "content": "中" * 400}]) > estimate_tokens(
        [{"role": "user", "content": "a" * 400}])


def test_estimate_counts_each_digit_as_a_token_and_leaves_prose_alone():
    digits = "3141592653" * 40
    assert estimate_text(digits) >= len(digits)
    prose = "The quick brown fox jumps over the lazy dog. " * 20
    assert estimate_text(prose) == len(prose) // 4
    assert estimate_text(prose + digits) >= estimate_text(prose) + len(digits)


def test_clear_keeps_recent_tool_outputs():
    msgs = [{"role": "tool", "tool_call_id": str(i), "content": "x" * 500} for i in range(5)]
    msgs.append({"role": "tool", "tool_call_id": "short", "content": "ok"})
    assert len(clear_old_tool_outputs(msgs, keep=2)) == 4
    assert [m["content"] == CLEARED for m in msgs] == [True, True, True, True, False, False]


def _round(*ids: str, size: int = 1000) -> list[dict]:
    """一輪：assistant 一次發出 ids 這些 Read 呼叫，後面接各自的結果（內容以 id 開頭，方便認）。"""
    calls = [{"id": i, "type": "function", "function": {"name": "Read", "arguments": "{}"}} for i in ids]
    return [{"role": "assistant", "content": None, "tool_calls": calls},
            *[{"role": "tool", "tool_call_id": i, "content": f"{i} " + "x" * size} for i in ids]]


def test_clear_never_hides_the_results_the_model_has_not_read_yet():
    """模型一次叫了 5 個工具：這 5 筆結果它還沒讀過，不能因為「只留最後 3 筆」就把前兩筆換成佔位字。"""
    unread = [f"c{i}" for i in range(5)]
    msgs = [{"role": "user", "content": "讀五個檔"}, *_round("old"), *_round(*unread)]
    assert clear_old_tool_outputs(msgs, keep=3) == ["old"]          # 已讀過的舊結果照舊清掉
    by_id = {m["tool_call_id"]: m["content"] for m in msgs if m["role"] == "tool"}
    assert is_cleared(by_id["old"])
    assert all(by_id[i].startswith(f"{i} xxx") for i in unread)


def test_overflow_clearing_still_clears_the_unread_batch():
    """溢位時（keep=0）內容本來就放不進上下文，未讀的一批也要清；這一點不變。"""
    unread = [f"c{i}" for i in range(5)]
    msgs = [{"role": "user", "content": "讀五個檔"}, *_round("old"), *_round(*unread)]
    assert clear_old_tool_outputs(msgs, keep=0) == ["old", *unread]


def test_overflow_detection():
    class E(Exception):
        status_code = 400
    assert is_context_overflow(E("This model's maximum context length is 131072 tokens"))
    assert is_context_overflow(E("the request exceeds the available context size, try increasing it"))
    assert not is_context_overflow(E("invalid tool schema"))


def test_thresholds_follow_small_windows():
    c = CompactionConfig.for_window(32_768)
    assert (c.clear_at, c.summarize_at) == compute_compaction_thresholds(32_768)
    c = CompactionConfig.for_window(250_000)
    assert (c.clear_at, c.summarize_at) == compute_compaction_thresholds(250_000)
    assert c.clear_at > 64_000 and c.summarize_at > 100_000


@pytest.mark.asyncio
async def test_clear_layer_replaces_old_tool_outputs(tmp_path):
    (tmp_path / "big.txt").write_text("y" * 3000, encoding="utf-8")
    (tmp_path / "big2.txt").write_text("y" * 3000, encoding="utf-8")   # 同一檔沒變的重讀會被去重，所以讀兩個檔
    model = FakeModel(call("Read", {"file_path": "big.txt"}, "c1"),
                      call("Read", {"file_path": "big2.txt"}, "c2"),
                      text("讀完了"))
    ctx, s = make(tmp_path, model, clear_at=10**9, summarize_at=10**9, keep_tool_results=1)
    base = estimate_tokens([{"role": "system", "content": ctx.system_prompt()}])
    ctx.reconfigure(compaction=CompactionConfig(clear_at=base + 1100, summarize_at=10**9, keep_tool_results=1))
    events = await collect(query("讀兩次", ctx))
    assert of(events, ev.CompactionStarted)[0].kind == "clear"
    done = of(events, ev.CompactionDone)[0]
    assert done.tokens_after < done.tokens_before
    last_req_tools = [m["content"] for m in model.requests[-1] if m["role"] == "tool"]
    assert is_cleared(last_req_tools[0]) and "yyy" in last_req_tools[1]
    assert events[-1].stop_reason == "end_turn"


@pytest.mark.asyncio
async def test_clear_layer_stays_quiet_when_there_is_nothing_left_to_clear(tmp_path):
    """門檻在清除層、但沒有工具輸出可清：不清任何東西就不報「壓縮」，免得長工作每輪多兩行雜訊。"""
    model = FakeModel(text("a"), text("b"))
    ctx, s = make(tmp_path, model, clear_at=10**9, summarize_at=10**9, keep_tool_results=1)
    ctx.reconfigure(compaction=CompactionConfig(clear_at=1, summarize_at=10**9, keep_tool_results=1))
    events = await collect(query("hi", ctx)) + await collect(query("again", ctx))
    assert not of(events, ev.CompactionStarted) and not of(events, ev.CompactionDone)
    assert events[-1].stop_reason == "end_turn"


@pytest.mark.asyncio
async def test_clear_layer_stays_quiet_when_old_outputs_are_already_cleared_or_short(tmp_path):
    model = FakeModel(text("done"))
    ctx, s = make(tmp_path, model, clear_at=10**9, summarize_at=10**9)
    tool_calls = [{"id": c, "type": "function", "function": {"name": "Read", "arguments": "{}"}}
                  for c in ("c1", "c2", "c3")]
    s.append({"role": "user", "content": "read three files"})
    s.append({"role": "assistant", "content": None, "tool_calls": tool_calls})
    old = [{"role": "tool", "tool_call_id": "c1", "content": "x" * 2000}]
    assert clear_old_tool_outputs(old, keep=0) == ["c1"]             # c1 已經換成佔位文字
    s.append(old[0])
    s.append({"role": "tool", "tool_call_id": "c2", "content": "short"})   # 200 字以內，本來就不清
    s.append({"role": "tool", "tool_call_id": "c3", "content": "z" * 2000})  # 最後一筆，保留
    s.append({"role": "assistant", "content": "read them"})
    ctx.reconfigure(compaction=CompactionConfig(clear_at=1, summarize_at=10**9, keep_tool_results=1))
    events = await collect(query("again", ctx))
    assert not of(events, ev.CompactionStarted) and not of(events, ev.CompactionDone)
    assert events[-1].stop_reason == "end_turn"
    assert "z" * 2000 in [m["content"] for m in model.requests[-1] if m["role"] == "tool"]


@pytest.mark.asyncio
async def test_summary_layer_and_resume_from_compact_record(tmp_path):
    # 兩輪工具呼叫：第一輪比尾段預算（4000 token）長，摘要取代它，尾段留下第二輪。
    # 只有一輪時尾段會整輪保留，摘要不會讓對話變短，會被保留原訊息的防護擋下
    (tmp_path / "big.txt").write_text("z" * 20_000, encoding="utf-8")
    (tmp_path / "small.txt").write_text("s" * 1200, encoding="utf-8")
    model = FakeModel(call("Read", {"file_path": "big.txt"}, "c1"),
                      call("Read", {"file_path": "small.txt"}, "c2"),
                      text("摘要：使用者要讀 big.txt，已讀完。"),   # 摘要用的那一次呼叫
                      text("繼續完成"))
    ctx, s = make(tmp_path, model, clear_at=10**9, summarize_at=10**9)
    base = estimate_tokens([{"role": "system", "content": ctx.system_prompt()}])
    ctx.reconfigure(compaction=CompactionConfig(clear_at=base + 5400, summarize_at=base + 5400))
    events = await collect(query("讀 big.txt", ctx))
    kinds = [e.kind for e in of(events, ev.CompactionStarted)]
    assert "summary" in kinds
    summary_req = model.requests[2]
    assert model.tools[2] == [] and summary_req[1]["content"] == "讀 big.txt"
    assert not any("small.txt" in str(m.get("tool_calls") or "") for m in summary_req)   # 第二輪在尾段，不送去摘要
    assert any("big.txt" in str(m.get("tool_calls") or "") for m in summary_req)          # 第一輪的讀檔呼叫送去摘要
    assert any(m["role"] == "tool" and "z" * 100 in str(m["content"]) for m in summary_req)   # 連同它的輸出
    final_req = model.requests[3]
    # 只有一則 user 訊息時，尾段改從工具呼叫的輪次切：最近一輪（Read 與它的結果）保留下來（P0-3）
    assert [m["role"] for m in final_req] == ["system", "user", "assistant", "tool"]
    assert "<conversation-summary>" in final_req[1]["content"] and "讀 big.txt" in final_req[1]["content"]
    assert events[-1].final_text == "繼續完成"
    # 載入存檔時從 compact 紀錄重新開始
    resumed = Session.load(tmp_path, s.id)
    assert resumed.messages[0]["content"].startswith("<conversation-summary>")
    assert [m["role"] for m in resumed.messages] == ["user", "assistant", "tool", "assistant"]


@pytest.mark.asyncio
async def test_overflow_error_forces_compaction_and_retries_once(tmp_path):
    class Overflow(Exception):
        status_code = 400

    class M(FakeModel):
        async def stream(self, messages, tools):
            self.requests.append(messages)
            self.tools.append(tools)
            if len(self.requests) in (1, 4):
                raise Overflow("maximum context length exceeded: too many tokens")
            for e in self.turns.pop(0):
                yield e

    model = M(text("摘要"), text("好了"))
    ctx, s = make(tmp_path, model)
    for i in range(8):   # long enough that a summary can shorten the conversation
        s.append({"role": "user", "content": f"old question {i} " + "x" * 800})
        s.append({"role": "assistant", "content": f"old answer {i} " + "y" * 800})
    events = await collect(query("hi", ctx))
    assert of(events, ev.CompactionStarted)[0].reason == "overflow"
    assert events[-1].final_text == "好了" and events[-1].stop_reason == "end_turn"
    # 第二次超長就不再重試，變成錯誤
    model.turns = [text("摘要2")]
    events = await collect(query("again", ctx))
    assert events[-1].stop_reason == "error"


@pytest.mark.asyncio
async def test_summary_failure_falls_back_to_current_request(tmp_path):
    class M(FakeModel):
        async def stream(self, messages, tools):
            self.requests.append(messages)
            if not tools:
                raise RuntimeError("summary too long")
            for e in self.turns.pop(0):
                yield e

    ctx, s = make(tmp_path, M(text("ok")))
    s.append({"role": "user", "content": "舊" * 2000})
    s.append({"role": "assistant", "content": "舊回答"})
    ctx.reconfigure(compaction=replace(ctx.config.compaction, clear_at=100, summarize_at=100))
    events = await collect(query("新問題", ctx))
    # threshold reason: the failed summary keeps every message, only a notice says so
    assert "摘要失敗，對話保持原樣" in of(events, ev.CompactionDone)[0].detail
    assert s.messages[0]["content"] == "舊" * 2000 and events[-1].final_text == "ok"


@pytest.mark.asyncio
async def test_manual_compact(tmp_path):
    ctx, s = make(tmp_path, FakeModel(text("手動摘要")))
    s.append({"role": "user", "content": "hello"})
    s.append({"role": "assistant", "content": "hi " + "x" * 8000})   # 對話要比摘要長，摘要才會取代它
    events = await collect(compact_now(ctx))
    assert of(events, ev.CompactionStarted)[0].reason == "manual"
    assert len(s.messages) == 1 and "手動摘要" in s.messages[0]["content"]


@pytest.mark.asyncio
@pytest.mark.parametrize("summarize_at", [100_000, 26_214], ids=["local-cap", "32k-window"])
async def test_a_big_unread_batch_still_reaches_the_main_model_as_previews_that_name_their_output_files(
        tmp_path, summarize_at):
    """壓縮時模型剛要讀的那一批結果（8 筆 × 30,000 字）超過保留尾段的預算：不能整批只送進摘要請求，
    也不能把一部分清成沒有內容的佔位字。主模型每一筆都要看得到：原文，或頭尾預覽加完整輸出的檔名。"""
    ctx, s = make(tmp_path, FakeModel(text("摘要")), summarize_at=summarize_at)
    ids = [f"c{n}" for n in range(8)]
    body = {i: f"HEAD{n} " + "z" * 30_000 + f" TAIL{n}" for n, i in enumerate(ids)}
    s.append({"role": "user", "content": "先整理 repo 的現況"})
    s.append({"role": "assistant", "content": "整理結果：" + "x" * 30_000})
    s.append({"role": "user", "content": "把這八個檔都讀一遍"})
    s.append(_round(*ids)[0])
    for i in ids:
        s.append({"role": "tool", "tool_call_id": i, "content": body[i]})
        s.trace.tool_output(i, "Read", body[i], agent=ctx.scope.name)    # 完整輸出落盤，路徑才查得到
    await collect(compact_now(ctx))
    seen = {m["tool_call_id"]: m["content"] for m in s.messages if m["role"] == "tool"}
    assert sorted(seen) == ids                                              # 八筆都留在主模型的訊息裡
    assert [c["id"] for m in s.messages for c in m.get("tool_calls") or []] == ids
    for n, i in enumerate(ids):
        got, out_file = seen[i], Path(s.trace.output_path(ctx.scope.name, i)).name
        assert got == body[i] or (f"HEAD{n} " in got and f" TAIL{n}" in got and out_file in got)
        assert not is_cleared(got)                                          # 是預覽，不是只剩路徑的佔位字


def _long_turn_with_unread_batch(s, ctx, ids: list[str], *, trailing: str | None) -> dict[str, str]:
    """10 輪較早的讀檔、再來是模型剛要讀的一批（ids，每筆 30,000 字），最後可接一則 user 訊息（插話或背景通知）。"""
    body = {i: f"HEAD{n} " + "z" * 30_000 + f" TAIL{n}" for n, i in enumerate(ids)}
    s.append({"role": "user", "content": "先整理 repo 的現況"})
    s.append({"role": "assistant", "content": "整理結果：" + "x" * 30_000})
    s.append({"role": "user", "content": "把這八個檔都讀一遍"})
    for r in range(10):
        call_msg, result = _round(f"o{r}", size=2_000)
        s.append({**call_msg, "content": "想一下 " + "y" * 2_000})      # 每輪的 assistant 也帶一段文字，早期各輪加起來才夠大
        s.append(result)
        s.trace.tool_output(f"o{r}", "Read", result["content"], agent=ctx.scope.name)
    s.append(_round(*ids)[0])
    for i in ids:
        s.append({"role": "tool", "tool_call_id": i, "content": body[i]})
        s.trace.tool_output(i, "Read", body[i], agent=ctx.scope.name)
    if trailing:
        s.append({"role": "user", "content": trailing})
    return body


@pytest.mark.asyncio
@pytest.mark.parametrize("summarize_at", [100_000, 26_214], ids=["local-cap", "32k-window"])
async def test_a_steering_message_after_the_unread_batch_does_not_hide_the_batch_from_the_main_model(
        tmp_path, summarize_at):
    """批次後面又進來一則 user 訊息（插話、背景工作完成通知）：它不能讓尾段從那則訊息才開始，
    把模型還沒讀的八筆結果整批推到只進摘要請求。八筆都要在主模型的訊息裡：原文，或頭尾預覽加完整輸出的檔名。"""
    ctx, s = make(tmp_path, FakeModel(text("摘要")), summarize_at=summarize_at)
    ids = [f"c{n}" for n in range(8)]
    body = _long_turn_with_unread_batch(s, ctx, ids, trailing="背景工作做完了")
    await collect(compact_now(ctx))
    seen = {m["tool_call_id"]: m["content"] for m in s.messages if m["role"] == "tool"}
    assert [i for i in ids if i in seen] == ids                             # 八筆都留在主模型的訊息裡
    assert [c["id"] for m in s.messages for c in m.get("tool_calls") or [] if c["id"] in ids] == ids
    for n, i in enumerate(ids):
        got, out_file = seen[i], Path(s.trace.output_path(ctx.scope.name, i)).name
        assert got == body[i] or (f"HEAD{n} " in got and f" TAIL{n}" in got and out_file in got)
        assert not is_cleared(got)
    assert "背景工作做完了" in s.messages[-1]["content"]                     # 插話本身也還在


@pytest.mark.asyncio
async def test_without_an_unread_batch_a_trailing_user_message_still_keeps_only_itself(tmp_path):
    """模型已經讀過那批結果（後面接著它的文字回覆）時沒有「還沒讀的一批」：尾段照舊只留最後那則 user 訊息，
    讀過的八筆結果只留在摘要裡。"""
    ctx, s = make(tmp_path, FakeModel(text("摘要")), summarize_at=26_214)
    ids = [f"c{n}" for n in range(8)]
    _long_turn_with_unread_batch(s, ctx, ids, trailing=None)
    s.append({"role": "assistant", "content": "八個檔都讀完了。"})
    s.append({"role": "user", "content": "接下來呢？"})
    await collect(compact_now(ctx))
    assert not [m for m in s.messages if m["role"] == "tool"]
    assert "接下來呢？" in s.messages[-1]["content"] and "摘要" in s.messages[0]["content"]


def test_a_round_too_big_for_the_budget_is_still_kept_whole_when_a_user_message_follows_it():
    """一輪（assistant 加它的工具結果）就超過預算：寧可超出預算，也不能丟掉還沒讀的那一輪只留後面的 user 訊息。"""
    from penna.context.compact import select_recent_tail
    msgs = [{"role": "user", "content": "讀兩個檔"}, {"role": "assistant", "content": "想很久 " + "y" * 40_000,
                                                   "tool_calls": _round("a", "b")[0]["tool_calls"]},
            {"role": "tool", "tool_call_id": "a", "content": "a 結果"}, {"role": "tool", "tool_call_id": "b", "content": "b 結果"},
            {"role": "user", "content": "背景工作做完了"}]
    tail = select_recent_tail(msgs, keep_turns=2, max_tokens=4_000)
    assert tail == msgs[1:]
    assert select_recent_tail(msgs[:1] + [{"role": "assistant", "content": "好"}, msgs[-1]], keep_turns=1,
                              max_tokens=10) == []                           # 沒有未讀的一批：放不進就是空


@pytest.mark.asyncio
async def test_summary_keeps_open_tasks(tmp_path):
    from penna.task.store import TaskStore
    ctx, s = make(tmp_path, FakeModel(text("摘要"), text("摘要2")))
    ctx.use_tasks(TaskStore.for_workdir(tmp_path, "default"), 0)
    ctx.services.tasks.create("修 add")
    s.append({"role": "user", "content": "hello " + "x" * 8000})   # 對話要比摘要長，摘要才會取代它
    await collect(compact_now(ctx))
    assert "<current-tasks>" in s.messages[0]["content"] and "#1 修 add" in s.messages[0]["content"]
    ctx.services.tasks.update("1", agent="lead", status="in_progress")
    ctx.services.tasks.update("1", status="completed")
    await collect(compact_now(ctx))
    assert "<current-tasks>" not in s.messages[0]["content"]       # 全部完成就不附


@pytest.mark.asyncio
async def test_token_budget_stops_query(tmp_path):
    turns = [call("Glob", {"pattern": "*"}, f"c{i}") + [ev.Usage(prompt_tokens=600, completion_tokens=10,
                                                                total_tokens=610)] for i in range(5)]
    ctx, s = make(tmp_path, FakeModel(*turns))
    ctx.reconfigure(token_budget=1000)
    events = await collect(query("x", ctx))
    assert events[-1].stop_reason == "token_budget" and events[-1].turns == 2


@pytest.mark.asyncio
async def test_the_same_failing_call_is_refused_after_three_failures(tmp_path):
    bad = {"file_path": "missing.txt", "old_string": "a", "new_string": "b"}
    model = FakeModel(*[call("Edit", bad, f"c{i}") for i in range(4)], text("放棄"))
    ctx, s = make(tmp_path, model)
    ctx.reconfigure(mode="acceptEdits")
    await collect(query("改檔", ctx))
    tool_msgs = [m["content"] for m in s.messages if m["role"] == "tool"]
    assert all("[circuit_open]" not in m for m in tool_msgs[:3])     # 前三次真的執行了（都失敗）
    assert tool_msgs[3].startswith("Error: [circuit_open] tool=Edit consecutive_failures=3")


@pytest.mark.asyncio
async def test_permission_request_carries_always_suggestion(tmp_path):
    model = FakeModel(call("Bash", {"command": "git commit -m x"}), text("ok"))
    ctx, s = make(tmp_path, model)
    ctx.services.permissions.local_settings = tmp_path / ".penna/settings.local.json"
    seen = []

    async def answer(req):
        seen.append(req)
        return PermissionResult(True, remember=True)

    await collect(query("commit", ctx, can_use_tool=answer))
    assert seen[0].suggestion == ["Bash(git commit:*)"] and seen[0].persist
    assert "git commit:*" in (tmp_path / ".penna/settings.local.json").read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_manual_compact_whose_summary_raises_keeps_all_messages(tmp_path):
    class M(FakeModel):
        async def stream(self, messages, tools):
            raise RuntimeError("summary down")
            yield  # pragma: no cover

    ctx, s = make(tmp_path, M())
    ctx.reconfigure(compaction=replace(ctx.config.compaction, clear_at=100, summarize_at=100))
    for i in range(6):
        s.append({"role": "user", "content": f"q{i} " + "舊" * 2000})
        s.append({"role": "assistant", "content": f"a{i} " + "舊" * 2000})
    before = [dict(m) for m in s.messages]
    from penna.runtime.compaction import compact_now
    events = [e async for e in compact_now(ctx)]
    assert s.messages == before
    assert "對話保持原樣" in of(events, ev.CompactionDone)[-1].detail
