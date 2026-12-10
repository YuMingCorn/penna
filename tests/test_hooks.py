"""HookDispatcher：十三個生命週期點（工具六個，加上 session_start／session_end／user_prompt_submit／subagent_start／subagent_stop／before_compact／after_compact）、設定檔載入、
合併規則、四種執行類型（command / http / prompt / python）、上限，以及接到 agent 迴圈的行為。"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import httpx
import pytest

from penna.context.session import Session
from penna.context.settings import load_settings
from penna.permission.engine import PermissionEngine
from penna.runtime import events as ev
from penna.runtime.hooks import (
    EXECUTORS,
    HOOK_EVENTS,
    HOOK_TYPES,
    MAX_HOOKS_PER_EVENT,
    PROMPT_HOOK_SYSTEM,
    CallFeedback,
    HookDispatcher,
    HookOrigin,
    HookOutcome,
    HookResults,
    HookRun,
    HookSpec,
    StopVerdict,
    ToolGate,
    ask_model,
    decision_outcome,
    hook_prompt,
    outcome_from_json,
    parse_outcome,
    render_template,
)
from penna.runtime.loop import PermissionResult, query
from penna.tools.shell import current_shell

from .fake import FakeModel, call, text
from .agent_factory import make_agent
from penna.config.defaults import int_constant

DEFAULT_TIMEOUT = int_constant("HOOK_DEFAULT_TIMEOUT_S")
PROMPT_TIMEOUT_CAP = int_constant("HOOK_PROMPT_TIMEOUT_CAP_S")
TIMEOUT_CAP = int_constant("HOOK_TIMEOUT_CAP_S")


PY = sys.executable

# 已移除的 27 個舊事件名稱（包含 Claude Code 的 PreToolUse / PostToolUse / PostToolUseFailure / Stop）
OLD_EVENT_NAMES = (
    "PreToolUse", "PostToolUse", "PostToolUseFailure", "PermissionRequest", "UserPromptSubmit", "Notification",
    "Stop", "SubagentStart", "SubagentStop", "PreCompact", "PostCompact", "SessionStart", "SessionEnd",
    "TaskCreated", "TaskCompleted", "TaskFailed", "ConfigChange", "WorktreeCreate", "WorktreeRemove",
    "InstructionsLoaded", "MemoryLoaded", "ModelRequest", "ModelResponse", "RepetitionDetected", "ToolProgress",
    "TurnEnd", "TeammateIdle",
)


def make(tmp_path: Path, model, mode="default", allow=(), deny=(), ask=()):
    ctx = make_agent(tmp_path, model, mode=mode, permissions=PermissionEngine.from_strings(allow, ask, deny), session=Session.create(tmp_path))
    return ctx, ctx.scope.session


async def collect(gen):
    return [e async for e in gen]


def of(events, cls):
    return [e for e in events if isinstance(e, cls)]


def script(tmp_path: Path, name: str, body: str) -> str:
    """寫一個 Python hook 腳本，回傳可在任何 shell 執行的指令。"""
    p = tmp_path / name
    # 子程序的 stdout/stderr 預設用系統編碼（GitHub 的 Windows 是 cp1252，中文會變成 \uXXXX）；hook 輸出約定是 UTF-8
    p.write_text("import json, sys\nsys.stdout.reconfigure(encoding='utf-8')\nsys.stderr.reconfigure(encoding='utf-8')\n"
                 "payload = json.load(sys.stdin)\n" + body, encoding="utf-8")
    cmd = f'"{PY}" "{p}"'
    # hook 指令在 Bash 工具同一個 shell 裡執行；PowerShell 要用 & 才會執行帶引號的路徑
    return "& " + cmd if current_shell().kind == "powershell" else cmd


def origin(tmp_path: Path, agent: str = "lead", depth: int = 0) -> HookOrigin:
    return HookOrigin(Session.create(tmp_path, persist=False), agent, depth)


def record(dispatcher: HookDispatcher, *events: str, matcher: str = "") -> dict[str, list[dict]]:
    """在每個指定的事件掛一個只記錄 payload 的 Python hook。"""
    seen: dict[str, list[dict]] = {e: [] for e in events}
    for e in events:
        dispatcher.add(e, lambda payload, e=e: seen[e].append(payload), matcher=matcher, name=f"rec-{e}")
    return seen


def python_hooks(dispatcher: HookDispatcher, event: str, *results) -> None:
    """依序掛上回傳固定結果的 Python hook（註冊順序＝合併順序）。"""
    for i, r in enumerate(results):
        dispatcher.add(event, lambda payload, r=r: r, name=f"{event}-{i}")


def assert_common_payload(p: dict, event: str, o: HookOrigin, workdir: Path) -> None:
    assert p["session_id"] == o.session.id and p["transcript_path"] == str(o.session.path)
    assert p["cwd"] == str(workdir) and p["hook_event_name"] == event
    assert p["agent_name"] == o.agent_name and p["depth"] == o.depth


OLD_SIX = ("before_tool", "after_tool", "after_edit", "on_stop", "on_error", "on_permission_denied")


# ---- 事件、類型與執行器登錄表 -------------------------------------------------------

def test_thirteen_events_three_configurable_types_and_four_executors():
    assert HOOK_EVENTS == ("before_tool", "after_tool", "after_edit", "on_stop", "on_error", "on_permission_denied",
                           "session_start", "session_end", "user_prompt_submit", "subagent_start", "subagent_stop",
                           "before_compact", "after_compact")
    assert HOOK_TYPES == ("command", "prompt", "http")          # agent 已移除；python 只給程式內部用
    assert set(EXECUTORS) == {"python", "command", "prompt", "http"}


# ---- 每個生命週期點與它的 payload ---------------------------------------------------

@pytest.mark.asyncio
async def test_before_tool_payload_and_only_that_event_fires(tmp_path):
    d = HookDispatcher(tmp_path)
    seen = record(d, *HOOK_EVENTS)
    o = HookOrigin(Session.create(tmp_path), "sub1", depth=2)
    gate, ran = await d.before_tool(o, "Bash", {"command": "ls"})
    assert {e: len(v) for e, v in seen.items() if len(v) or e in OLD_SIX} == {"before_tool": 1, "after_tool": 0, "after_edit": 0,
                                                    "on_stop": 0, "on_error": 0, "on_permission_denied": 0}
    [p] = seen["before_tool"]
    assert_common_payload(p, "before_tool", o, tmp_path)
    assert p["tool_name"] == "Bash" and p["tool_input"] == {"command": "ls"}
    assert gate == ToolGate()                                    # 沒有 hook 表態：不改權限判定
    assert [(r.event, r.agent, r.exit_code, r.error) for r in ran] == [("before_tool", "sub1", 0, "")]


@pytest.mark.asyncio
async def test_after_call_payloads_for_after_tool_after_edit_and_on_error(tmp_path):
    d = HookDispatcher(tmp_path)
    seen = record(d, *HOOK_EVENTS)
    o = HookOrigin(Session.create(tmp_path), "lead", depth=0)
    args = {"file_path": "a.py"}
    await d.after_call(o, tool_name="Write", tool_input=args, content="Wrote a.py", is_error=False, edited=True, turn=3)
    await d.after_call(o, tool_name="Write", tool_input=args, content="disk full", is_error=True, edited=True, turn=4)
    assert {e: len(v) for e, v in seen.items() if len(v) or e in OLD_SIX} == {"before_tool": 0, "after_tool": 2, "after_edit": 1,
                                                    "on_stop": 0, "on_error": 1, "on_permission_denied": 0}
    ok, failed = seen["after_tool"]
    assert_common_payload(ok, "after_tool", o, tmp_path)
    assert ok["tool_name"] == "Write" and ok["tool_input"] == args and ok["turn"] == 3
    assert ok["tool_response"] == {"content": "Wrote a.py", "is_error": False}
    assert failed["turn"] == 4 and failed["tool_response"] == {"content": "disk full", "is_error": True}
    [edit] = seen["after_edit"]
    assert_common_payload(edit, "after_edit", o, tmp_path)
    assert edit["tool_response"]["content"] == "Wrote a.py" and edit["turn"] == 3
    [err] = seen["on_error"]
    assert_common_payload(err, "on_error", o, tmp_path)
    assert err["source"] == "tool" and err["error"] == "disk full" and err["tool_name"] == "Write"
    assert err["tool_response"] == {"content": "disk full", "is_error": True}


@pytest.mark.asyncio
async def test_on_stop_payload_and_only_that_event_fires(tmp_path):
    d = HookDispatcher(tmp_path)
    seen = record(d, *HOOK_EVENTS)
    o = HookOrigin(Session.create(tmp_path), "sub1.sub2", depth=2)
    verdict, ran = await d.on_stop(o, stop_hook_active=True, final_text="做完了")
    assert [e for e, v in seen.items() if v] == ["on_stop"]
    [p] = seen["on_stop"]
    assert_common_payload(p, "on_stop", o, tmp_path)
    assert p["stop_hook_active"] is True and p["final_text"] == "做完了" and "tool_name" not in p
    assert verdict == StopVerdict("finish", "") and [(r.event, r.agent) for r in ran] == [("on_stop", "sub1.sub2")]


@pytest.mark.asyncio
async def test_on_model_error_fires_on_error_with_source_model_and_only_notifies(tmp_path):
    d = HookDispatcher(tmp_path)
    seen = record(d, *HOOK_EVENTS)
    d.add("on_error", lambda p: HookOutcome(block=True, reason="沒有人聽"), name="blocker")
    o = HookOrigin(Session.create(tmp_path), "lead", depth=0)
    ran = await d.on_model_error(o, "RuntimeError: model down")
    assert isinstance(ran, list) and [e for e, v in seen.items() if v] == ["on_error"]
    [p] = seen["on_error"]
    assert_common_payload(p, "on_error", o, tmp_path)
    assert p["source"] == "model" and p["error"] == "RuntimeError: model down" and p["tool_name"] == ""
    assert [(r.event, r.name) for r in ran] == [("on_error", "rec-on_error"), ("on_error", "blocker")]
    assert ran[1].blocked          # 只是被記下來：模型錯誤已經發生，hook 擋不了


# ---- settings 載入：事件名稱、類型、必填欄位 ------------------------------------------

def test_load_settings_accepts_five_events_and_three_types():
    d = HookDispatcher(Path("."))
    d.load_settings([("s.json", {
        "before_tool": [{"matcher": "Bash", "hooks": [
            {"type": "command", "command": "echo hi", "timeout": 5},
            {"type": "prompt", "prompt": "Is {{tool_name}}\n  safe?", "timeout": 30},
            {"type": "http", "url": "https://hooks.example/pre?token=secret", "headers": {"X-Team": "a"}},
            {"command": "echo untyped"},                         # 沒寫 type：command
        ]}],
        "after_tool": [{"hooks": [{"type": "command", "command": "echo after"}]}],
        "after_edit": [{"matcher": "Edit|Write", "hooks": [{"type": "command", "command": "echo fmt"}]}],
        "on_stop": [{"hooks": [{"type": "prompt", "prompt": "Done?"}]}],
        "on_error": [{"hooks": [{"type": "http", "url": "https://hooks.example/err"}]}],
    })])
    assert d.errors == [] and d.count() == 8 and [d.count(e) for e in OLD_SIX] == [4, 1, 1, 1, 1, 0]
    before = [s for s in d.specs if s.event == "before_tool"]
    assert [s.kind for s in before] == ["command", "prompt", "http", "command"]
    assert all(s.matcher == "Bash" and s.source == "s.json" for s in before)
    assert before[0].command == "echo hi" and before[0].timeout == 5 and before[1].timeout == 30
    assert before[2].timeout == DEFAULT_TIMEOUT and before[2].config["headers"] == {"X-Team": "a"}
    assert before[1].name == "prompt: Is {{tool_name}} safe?"     # 名稱把空白壓成一格
    assert before[2].name == "http: https://hooks.example/pre"    # 名稱不帶 query string
    assert [s.matcher for s in d.specs if s.event == "after_edit"] == ["Edit|Write"]


@pytest.mark.parametrize("name", OLD_EVENT_NAMES)
def test_every_old_event_name_is_rejected_by_settings_add_and_add_hook(tmp_path, name):
    d = HookDispatcher(tmp_path)
    d.load_settings([("s.json", {name: [{"hooks": [{"type": "command", "command": "echo"}]}]})])
    assert d.count() == 0 and len(d.errors) == 1
    assert repr(name) in d.errors[0] and all(e in d.errors[0] for e in HOOK_EVENTS)
    with pytest.raises(ValueError) as added:
        d.add(name, lambda p: None)
    with pytest.raises(ValueError) as configured:
        d.add_hook(name, {"type": "command", "command": "echo"})
    for exc in (added, configured):
        assert repr(name) in str(exc.value) and all(e in str(exc.value) for e in HOOK_EVENTS)
    assert d.count() == 0


BAD_ENTRIES = [
    ({"type": "agent", "prompt": "review it", "max_turns": 3}, "unknown hook type 'agent'; choose from command, prompt, http"),
    ({"type": "webhook", "url": "https://x"}, "unknown hook type 'webhook'; choose from command, prompt, http"),
    ({"type": "python", "command": "x"}, "unknown hook type 'python'; choose"),   # python 只給程式內部用，設定檔載不進來
    ({"type": "command"}, "需要 'command'"),
    ({"type": "prompt"}, "需要 'prompt'"),
    ({"type": "http"}, "需要 'url'"),
    ({"type": "http", "url": "https://x", "headers": ["bad"]}, "headers"),
    ({"type": "command", "command": "x", "timeout": -5}, "timeout"),
]


@pytest.mark.parametrize("entry, why", BAD_ENTRIES)
def test_bad_hook_entries_are_rejected_by_add_hook_and_recorded_by_load_settings(tmp_path, entry, why):
    d = HookDispatcher(tmp_path)
    with pytest.raises(ValueError, match=why):
        d.add_hook("on_stop", entry)
    d.load_settings([("s.json", {"on_stop": [{"hooks": [entry]}]})])
    assert d.count() == 0 and len(d.errors) == 1 and "s.json" in d.errors[0] and why in d.errors[0]


def test_malformed_settings_structures_are_reported_not_raised(tmp_path):
    d = HookDispatcher(tmp_path)
    d.load_settings([("a.json", ["not", "an", "object"]),
                     ("b.json", {"on_stop": [{"hooks": ["not-a-dict"]}]}),
                     ("c.json", {"on_stop": "nope", "after_tool": [{"hooks": [{"type": "command", "command": "ok"}]}]})])
    assert d.count() == 1 and d.specs[0].event == "after_tool"
    assert any("a.json" in e and "必須是物件" in e for e in d.errors)
    assert any("b.json" in e and "必須是物件" in e for e in d.errors)
    assert any("c.json" in e and "on_stop" in e and "必須是清單" in e for e in d.errors)
    assert len(d.errors) == 3


def test_settings_files_load_through_context_settings(tmp_path):
    (tmp_path / ".penna").mkdir()
    (tmp_path / ".penna/settings.json").write_text(json.dumps({"hooks": {
        "before_tool": [{"matcher": "Bash|Edit", "hooks": [{"type": "command", "command": "echo hi", "timeout": 5}]}],
        "Bogus": [],
        "on_stop": [{"hooks": [{"type": "prompt"}]}],
    }}), encoding="utf-8")
    s = load_settings(tmp_path, home=tmp_path / "nohome")
    d = HookDispatcher(workdir=tmp_path)
    d.load_settings(s.hooks)
    assert d.count() == 1 and d.specs[0].timeout == 5 and d.specs[0].event == "before_tool"
    assert len(d.errors) == 2          # 不支援的事件 + prompt hook 缺 prompt


# ---- matcher ----------------------------------------------------------------------

async def hits_for(tmp_path: Path, matcher: str, tools: list[str], event: str = "before_tool") -> list[str]:
    d = HookDispatcher(tmp_path)
    seen: list[str] = []
    d.add(event, lambda p: seen.append(p["tool_name"]), matcher=matcher)
    o = origin(tmp_path)
    for tool in tools:
        if event == "before_tool":
            await d.before_tool(o, tool, {})
        else:
            await d.after_call(o, tool_name=tool, tool_input={}, content="out", is_error=event == "on_error",
                               edited=event == "after_edit", turn=1)
    return seen


@pytest.mark.asyncio
async def test_matcher_is_a_regex_full_match_on_the_tool_name(tmp_path):
    tools = ["Bash", "Edit", "Read", "BashOutput", "Editor", "Glob"]
    assert await hits_for(tmp_path, "Bash|Edit", tools) == ["Bash", "Edit"]      # BashOutput／Editor 不算（完整比對）
    assert await hits_for(tmp_path, "Bash.*", tools) == ["Bash", "BashOutput"]
    assert await hits_for(tmp_path, "mcp__.*", ["mcp__git__log", "Bash"]) == ["mcp__git__log"]


@pytest.mark.asyncio
@pytest.mark.parametrize("event", ["after_tool", "after_edit", "on_error"])
async def test_matcher_applies_to_every_tool_event(tmp_path, event):
    assert await hits_for(tmp_path, "Bash", ["Bash", "Read", "Edit"], event) == ["Bash"]


@pytest.mark.asyncio
@pytest.mark.parametrize("matcher", ["", "*"])
async def test_empty_and_star_matchers_match_everything_including_model_errors(tmp_path, matcher):
    assert await hits_for(tmp_path, matcher, ["Bash", "Read", "mcp__x__y"]) == ["Bash", "Read", "mcp__x__y"]
    d = HookDispatcher(tmp_path)
    seen = record(d, "on_error", matcher=matcher)
    await d.on_model_error(origin(tmp_path), "boom")
    assert len(seen["on_error"]) == 1


@pytest.mark.asyncio
async def test_a_tool_matcher_does_not_match_model_errors(tmp_path):
    d = HookDispatcher(tmp_path)
    seen = record(d, "on_error", matcher="Bash")
    await d.on_model_error(origin(tmp_path), "boom")      # 模型錯誤沒有工具名稱
    assert seen["on_error"] == []


@pytest.mark.asyncio
async def test_on_stop_ignores_the_matcher(tmp_path):
    d = HookDispatcher(tmp_path)
    seen = record(d, "on_stop", matcher="Bash")
    await d.on_stop(origin(tmp_path), stop_hook_active=False, final_text="x")
    assert len(seen["on_stop"]) == 1


@pytest.mark.asyncio
async def test_an_invalid_regex_matcher_falls_back_to_the_exact_tool_name(tmp_path):
    assert await hits_for(tmp_path, "[", ["[", "Bash"]) == ["["]


# ---- 合併規則 ---------------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("decisions, expected", [
    (["allow"], "allow"), (["ask"], "ask"), (["deny"], "deny"),
    (["allow", "deny"], "deny"), (["deny", "allow"], "deny"),
    (["allow", "ask"], "ask"), (["ask", "allow"], "ask"),
    (["ask", "deny", "allow"], "deny"), ([], None),
])
async def test_permission_decisions_merge_deny_over_ask_over_allow(tmp_path, decisions, expected):
    d = HookDispatcher(tmp_path)
    python_hooks(d, "before_tool", *[HookOutcome(permission_decision=x, reason=f"why-{x}") for x in decisions])
    gate, _ = await d.before_tool(origin(tmp_path), "Bash", {})
    assert gate.verdict == expected and gate.blocked is False
    assert gate.reason == (f"why-{expected}" if expected else "")


@pytest.mark.asyncio
@pytest.mark.parametrize("others", [[], [HookOutcome(permission_decision="allow", reason="fine")],
                                    [HookOutcome(permission_decision="ask", reason="hmm")]])
async def test_a_blocking_hook_forces_the_verdict_to_deny(tmp_path, others):
    d = HookDispatcher(tmp_path)
    python_hooks(d, "before_tool", *others, HookOutcome(block=True, reason="不准"))
    gate, ran = await d.before_tool(origin(tmp_path), "Bash", {})
    assert gate.blocked and gate.verdict == "deny" and gate.reason == "不准"
    assert [r.blocked for r in ran][-1] is True


@pytest.mark.asyncio
async def test_updated_input_merges_in_registration_order(tmp_path):
    d = HookDispatcher(tmp_path)
    d.add("before_tool", lambda p: HookOutcome(updated_input={"command": "first", "a": 1}))
    d.add_hook("before_tool", {"type": "command", "command": script(
        tmp_path, "upd.py", "print(json.dumps({'hookSpecificOutput': {'updatedInput': {'command': 'second'}}}))\n")})
    d.add("before_tool", lambda p: None)
    d.add("before_tool", lambda p: HookOutcome(updated_input={"b": 2}))
    gate, ran = await d.before_tool(origin(tmp_path), "Bash", {"command": "orig"})
    assert ran[1].exit_code == 0
    assert gate.updated_input == {"command": "second", "a": 1, "b": 2}
    empty, _ = await HookDispatcher(tmp_path).before_tool(origin(tmp_path), "Bash", {})
    assert empty.updated_input is None


@pytest.mark.asyncio
async def test_hooks_of_one_event_run_concurrently_but_merge_in_registration_order(tmp_path):
    d = HookDispatcher(tmp_path)
    second_ran = asyncio.Event()

    async def first(payload):
        await asyncio.wait_for(second_ran.wait(), 3)       # 依序執行的話，這裡會等一個永遠不會開始的 hook
        return HookOutcome(additional_context="first", updated_input={"k": "1", "only-first": True})

    async def second(payload):
        second_ran.set()
        return HookOutcome(additional_context="second", updated_input={"k": "2"})

    d.add("before_tool", first)
    d.add("before_tool", second)
    gate, ran = await d.before_tool(origin(tmp_path), "Bash", {})
    assert [r.name for r in ran] == ["first", "second"]
    assert gate.context == "first\nsecond" and gate.updated_input == {"k": "2", "only-first": True}


@pytest.mark.asyncio
async def test_continue_false_becomes_stop_reason(tmp_path):
    d = HookDispatcher(tmp_path)
    gate, _ = await d.before_tool(origin(tmp_path), "Bash", {})
    assert gate.stop_reason is None
    python_hooks(d, "before_tool", None, HookOutcome(stop=True, stop_reason="halt"), HookOutcome(stop=True, stop_reason="later"))
    gate, _ = await d.before_tool(origin(tmp_path), "Bash", {})
    assert gate.stop_reason == "halt"                        # 第一個要求停止的 hook 的理由
    d2 = HookDispatcher(tmp_path)
    d2.add("after_edit", lambda p: HookOutcome(stop=True))    # continue:false 沒給理由：空字串，不是 None
    fb, _ = await d2.after_call(origin(tmp_path), tool_name="Write", tool_input={}, content="ok", is_error=False,
                                edited=True, turn=1)
    assert fb == CallFeedback(feedback="", stop_reason="")
    d2.add("after_tool", lambda p: HookOutcome(stop=True, stop_reason="from after_tool"))
    fb, _ = await d2.after_call(origin(tmp_path), tool_name="Write", tool_input={}, content="ok", is_error=False,
                                edited=True, turn=1)
    assert fb.stop_reason == "from after_tool"               # after_tool 先跑，先要求停止的贏


@pytest.mark.asyncio
async def test_before_tool_context_joins_in_registration_order(tmp_path):
    d = HookDispatcher(tmp_path)
    python_hooks(d, "before_tool", HookOutcome(additional_context="第一段"), None, HookOutcome(additional_context="第二段"))
    gate, _ = await d.before_tool(origin(tmp_path), "Bash", {})
    assert gate.context == "第一段\n第二段"


@pytest.mark.asyncio
async def test_after_call_feedback_runs_stage_by_stage_in_registration_order(tmp_path):
    d = HookDispatcher(tmp_path)
    python_hooks(d, "after_tool", HookOutcome(block=True, reason="R-tool"), "C-tool")
    python_hooks(d, "after_edit", "C-edit")
    python_hooks(d, "on_error", "C-error")
    o = origin(tmp_path)
    ok, _ = await d.after_call(o, tool_name="Write", tool_input={}, content="ok", is_error=False, edited=True, turn=1)
    assert ok.feedback == "R-tool\nC-tool\nC-edit"            # after_tool 的先，after_edit 接在後面
    failed, _ = await d.after_call(o, tool_name="Write", tool_input={}, content="boom", is_error=True, edited=True, turn=1)
    assert failed.feedback == "R-tool\nC-tool\nC-error"       # 失敗：沒有 after_edit，on_error 在最後
    read, _ = await d.after_call(o, tool_name="Read", tool_input={}, content="x", is_error=False, edited=False, turn=1)
    assert read.feedback == "R-tool\nC-tool"


@pytest.mark.asyncio
@pytest.mark.parametrize("edited, is_error, expected", [
    (False, False, ["after_tool"]),
    (True, False, ["after_tool", "after_edit"]),               # after_edit 只在改檔成功後
    (False, True, ["after_tool", "on_error"]),
    (True, True, ["after_tool", "on_error"]),                  # 改檔失敗：不跑 after_edit
])
async def test_after_call_runs_after_edit_only_for_successful_edits_and_on_error_only_for_errors(
        tmp_path, edited, is_error, expected):
    d = HookDispatcher(tmp_path)
    seen = record(d, "after_tool", "after_edit", "on_error")
    _, ran = await d.after_call(origin(tmp_path), tool_name="Write", tool_input={}, content="out",
                                is_error=is_error, edited=edited, turn=2)
    assert [r.event for r in ran] == expected
    assert [e for e, v in seen.items() if v] == expected
    assert all(p["source"] == "tool" for p in seen["on_error"])


# ---- on_stop ----------------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("replies, expected", [
    ([], StopVerdict("finish", "")),
    ([None], StopVerdict("finish", "")),
    ([{"decision": "block", "reason": "測試還沒跑"}], StopVerdict("continue", "測試還沒跑")),
    ([{"decision": "block"}], StopVerdict("continue", "")),
    ([{"continue": False, "stopReason": "夠了"}], StopVerdict("stop", "夠了")),
    ([{"decision": "block", "reason": "再做一次"}, {"continue": False, "stopReason": "夠了"}],
     StopVerdict("stop", "夠了")),                              # continue:false 贏過 block
    ([{"continue": False, "stopReason": "夠了"}, {"decision": "block", "reason": "再做一次"}],
     StopVerdict("stop", "夠了")),
    ([{"decision": "block", "reason": "A"}, {"decision": "block", "reason": "B"}], StopVerdict("continue", "A\nB")),
])
async def test_on_stop_verdict_finish_continue_or_stop(tmp_path, replies, expected):
    d = HookDispatcher(tmp_path)
    for r in replies:
        d.add("on_stop", lambda p, r=r: None if r is None else outcome_from_json("on_stop", r))
    verdict, _ = await d.on_stop(origin(tmp_path), stop_hook_active=False, final_text="done")
    assert verdict == expected


# ---- 上限 -------------------------------------------------------------------------

@pytest.mark.parametrize("config, expected", [
    ({"type": "command", "command": "x", "timeout": 9999}, TIMEOUT_CAP),
    ({"type": "http", "url": "https://x", "timeout": 9999}, TIMEOUT_CAP),
    ({"type": "prompt", "prompt": "p", "timeout": 9999}, PROMPT_TIMEOUT_CAP),
    ({"type": "prompt", "prompt": "p", "timeout": 30}, 30),
    ({"type": "command", "command": "x", "timeout": 5}, 5),
    ({"type": "command", "command": "x", "timeout": TIMEOUT_CAP}, TIMEOUT_CAP),
    ({"type": "command", "command": "x"}, DEFAULT_TIMEOUT),
    ({"type": "prompt", "prompt": "p"}, DEFAULT_TIMEOUT),
])
def test_timeouts_are_clamped_per_hook_type(tmp_path, config, expected):
    d = HookDispatcher(tmp_path)
    assert (TIMEOUT_CAP, PROMPT_TIMEOUT_CAP) == (600, 60)
    assert d.add_hook("after_tool", config).timeout == expected
    d.load_settings([("s.json", {"after_tool": [{"hooks": [config]}]})])
    assert d.errors == [] and d.specs[-1].timeout == expected


def test_python_hook_timeout_is_clamped_and_defaults(tmp_path):
    d = HookDispatcher(tmp_path)
    assert d.add("before_tool", lambda p: None, timeout=7).timeout == 7
    assert d.add("before_tool", lambda p: None, timeout=9999).timeout == TIMEOUT_CAP
    assert d.add("before_tool", lambda p: None).timeout == DEFAULT_TIMEOUT


def test_the_seventeenth_configured_hook_on_one_event_is_rejected(tmp_path):
    cmd = {"type": "command", "command": "echo"}
    d = HookDispatcher(tmp_path)
    for i in range(MAX_HOOKS_PER_EVENT):
        d.add_hook("before_tool", cmd)
    assert MAX_HOOKS_PER_EVENT == 16 and d.count("before_tool") == 16
    with pytest.raises(ValueError, match="16"):
        d.add_hook("before_tool", cmd)
    assert d.count("before_tool") == 16
    d.add_hook("after_tool", cmd)                                  # 上限是每個事件各自計算
    # 內部的 Python hook 不算進上限，也不會被擋
    for _ in range(3):
        d.add("before_tool", lambda p: None)
    assert d.count("before_tool") == 19
    # Python hook 先註冊也不佔名額：已有 5 個 Python hook，仍可再加滿 16 個設定檔 hook，第 17 個才被擋
    first = HookDispatcher(tmp_path)
    for _ in range(5):
        first.add("before_tool", lambda p: None)
    for _ in range(MAX_HOOKS_PER_EVENT):
        first.add_hook("before_tool", cmd)
    assert first.count("before_tool") == 21
    with pytest.raises(ValueError, match="16"):
        first.add_hook("before_tool", cmd)
    # 三種設定檔類型一起算
    mixed = HookDispatcher(tmp_path)
    for i in range(8):
        mixed.add_hook("on_stop", cmd)
        mixed.add_hook("on_stop", {"type": "prompt", "prompt": "p"})
    with pytest.raises(ValueError):
        mixed.add_hook("on_stop", {"type": "http", "url": "https://x"})


def test_load_settings_records_the_seventeenth_hook_as_an_error(tmp_path):
    d = HookDispatcher(tmp_path)
    hooks = [{"type": "command", "command": f"echo {i}"} for i in range(MAX_HOOKS_PER_EVENT + 1)]
    d.load_settings([("s.json", {"before_tool": [{"hooks": hooks[:9]}, {"hooks": hooks[9:]}]})])
    assert d.count("before_tool") == MAX_HOOKS_PER_EVENT
    assert len(d.errors) == 1 and "s.json" in d.errors[0] and "echo 16" in d.errors[0]
    d.add("before_tool", lambda p: None)                           # 設定檔的 hook 滿了，內部 hook 仍可加
    assert d.count("before_tool") == MAX_HOOKS_PER_EVENT + 1


# ---- 協定解析 ---------------------------------------------------------------------

def test_parse_outcome_exit_codes_and_json():
    assert parse_outcome("before_tool", 2, "", "no rm").block
    assert parse_outcome("before_tool", 2, "", "no rm").reason == "no rm"
    assert "exit code 2" in parse_outcome("before_tool", 2, "", "  ").reason      # 沒有 stderr：給預設理由
    e = parse_outcome("before_tool", 1, "", "boom")
    assert not e.block and e.error == "boom"
    assert parse_outcome("before_tool", 3, "", "").error == "exit code 3"
    plain = parse_outcome("before_tool", 0, "plain text", "")
    assert plain == HookOutcome()                                    # exit 0 的純文字沒有意義
    j = parse_outcome("before_tool", 0, json.dumps({"hookSpecificOutput": {
        "hookEventName": "before_tool", "permissionDecision": "deny", "permissionDecisionReason": "唯讀時段"}}), "")
    assert j.permission_decision == "deny" and j.reason == "唯讀時段"
    j = parse_outcome("on_stop", 0, json.dumps({"decision": "block", "reason": "測試還沒跑"}), "")
    assert j.block and j.reason == "測試還沒跑"
    j = parse_outcome("after_tool", 0, json.dumps({"continue": False, "stopReason": "夠了"}), "")
    assert j.stop and j.stop_reason == "夠了"
    j = parse_outcome("after_tool", 0, json.dumps({"hookSpecificOutput": {"additionalContext": "現在是 2026"}}), "")
    assert j.additional_context == "現在是 2026"
    assert parse_outcome("before_tool", 0, "{not json", "") == HookOutcome()


def test_decision_approve_only_means_allow_for_before_tool():
    assert outcome_from_json("before_tool", {"decision": "approve", "reason": "ok"}).permission_decision == "allow"
    assert outcome_from_json("after_tool", {"decision": "approve"}).permission_decision is None
    unknown = outcome_from_json("before_tool", {"hookSpecificOutput": {"permissionDecision": "maybe"}})
    assert unknown.permission_decision is None


def test_parse_updated_input_from_json():
    top = parse_outcome("before_tool", 0, json.dumps({"updatedInput": {"command": "ls -la"}}), "")
    assert top.updated_input == {"command": "ls -la"}
    both = parse_outcome("before_tool", 0, json.dumps({
        "updatedInput": {"command": "a", "timeout": 5},
        "hookSpecificOutput": {"hookEventName": "before_tool", "permissionDecision": "allow",
                               "updatedInput": {"command": "b"}}}), "")
    assert both.updated_input == {"command": "b", "timeout": 5} and both.permission_decision == "allow"
    assert parse_outcome("before_tool", 0, json.dumps({"updatedInput": "nope"}), "").updated_input is None
    assert parse_outcome("before_tool", 0, "{}", "").updated_input is None
    assert HookOutcome().updated_input is None and HookResults().updated_input is None


def test_hook_results_properties_merge_the_runs():
    def run(**outcome) -> HookRun:
        return HookRun(HookSpec("before_tool"), HookOutcome(**outcome), 0, 1)

    res = HookResults([run(updated_input={"a": 1}, additional_context="c1"),
                       run(block=True, reason="no", permission_decision="allow"),
                       run(permission_decision="ask", reason="hmm", updated_input={"a": 2, "b": 3}),
                       run(stop=True, stop_reason="halt", additional_context="c2")])
    assert res.updated_input == {"a": 2, "b": 3} and res.blocked and res.reason == "no"
    assert res.additional_context == "c1\nc2" and res.stop_reason == "halt"
    assert res.permission_decision == ("ask", "hmm")               # ask 贏過 allow
    assert res.feedback() == "c1\nno\nc2"                           # 擋下的理由與額外上下文，依註冊順序
    both = HookResults([run(block=True, reason="why", additional_context="ctx"), run(additional_context="later")])
    assert both.feedback() == "why\nctx\nlater"                     # 同一個 hook：理由在前，額外上下文在後
    quiet = HookResults([run(reason="not blocking, so not feedback", additional_context="ctx")])
    assert quiet.feedback() == "ctx"                                # 沒擋下的 hook，reason 不算回饋
    empty = HookResults()
    assert (empty.updated_input, empty.blocked, empty.stop_reason, empty.permission_decision, empty.feedback()) == \
           (None, False, None, None, "")


def test_decision_outcome_reads_prompt_replies():
    assert decision_outcome("before_tool", '{"ok": true}') == HookOutcome()
    no = decision_outcome("before_tool", '{"ok": false, "reason": "危險"}')
    assert no.block and no.reason == "危險"
    assert decision_outcome("on_stop", '{"ok": false}').reason == "on_stop hook 判定不通過"
    fenced = decision_outcome("before_tool", 'Verdict:\n```json\n{"ok": false, "reason": "r", "updatedInput": {"x": 1}}\n```')
    assert fenced.block and fenced.updated_input == {"x": 1}
    assert decision_outcome("before_tool", 'Sure! {"ok": false, "reason": "r"} Done.').block
    bad = decision_outcome("before_tool", "I think it is fine")
    assert not bad.block and "不是 JSON" in bad.error


def test_render_template_interpolates_payload_without_breaking_json_braces():
    payload = {"tool_name": "Bash", "tool_input": {"command": "rm -rf /", "opts": [1]}}
    out = render_template('Tool {{tool_name}} runs `{{ tool_input.command }}` {{tool_input.opts}} {{missing}} '
                          'reply {"ok": true}. Input: $ARGUMENTS', payload)
    assert out.startswith('Tool Bash runs `rm -rf /` [1] {{missing}} reply {"ok": true}. Input: {')
    assert json.loads(out.split("Input: ", 1)[1]) == payload


def test_hook_prompt_appends_the_payload_unless_the_template_has_arguments():
    payload = {"tool_name": "Bash"}
    appended = hook_prompt("Is {{tool_name}} safe?", payload)
    assert appended.startswith("Is Bash safe?") and appended.endswith('<hook-input>\n{"tool_name": "Bash"}\n</hook-input>')
    assert hook_prompt("Check $ARGUMENTS", payload) == 'Check {"tool_name": "Bash"}'


# ---- command hook -----------------------------------------------------------------

@pytest.mark.asyncio
async def test_command_hook_receives_payload_on_stdin_and_project_dir_in_env(tmp_path):
    out = tmp_path / "seen.json"
    cmd = script(tmp_path, "h.py", f"import os\npayload['env'] = os.environ['PENNA_PROJECT_DIR']\n"
                                   f"open(r'{out}', 'w').write(json.dumps(payload))\n")
    d = HookDispatcher(workdir=tmp_path)
    d.add_hook("before_tool", {"type": "command", "command": cmd})
    o = HookOrigin(Session.create(tmp_path), "lead", 0)
    _, ran = await d.before_tool(o, "Bash", {"command": "ls"})
    assert ran[0].exit_code == 0
    seen = json.loads(out.read_text(encoding="utf-8"))
    assert_common_payload(seen, "before_tool", o, tmp_path)
    assert seen["tool_name"] == "Bash" and seen["tool_input"] == {"command": "ls"} and seen["env"] == str(tmp_path)


COMMAND_CASES = [
    # (腳本內容, 判定, 是否擋下, 理由, exit code, 錯誤文字)
    ("print(json.dumps({'hookSpecificOutput': {'permissionDecision': 'deny', 'permissionDecisionReason': '唯讀時段'}}))\n",
     "deny", False, "唯讀時段", 0, ""),
    ("sys.stderr.write('不准刪 build'); sys.exit(2)\n", "deny", True, "不准刪 build", 2, ""),
    ("sys.stderr.write('boom'); sys.exit(1)\n", None, False, "", 1, "boom"),
    ("print('just text')\n", None, False, "", 0, ""),
    ("print(json.dumps({'decision': 'approve', 'reason': 'ok'}))\n", "allow", False, "ok", 0, ""),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("body, verdict, blocked, reason, code, error", COMMAND_CASES)
async def test_command_hook_exit_codes_and_stdout_json(tmp_path, body, verdict, blocked, reason, code, error):
    d = HookDispatcher(workdir=tmp_path)
    d.add_hook("before_tool", {"type": "command", "command": script(tmp_path, "h.py", body)})
    gate, ran = await d.before_tool(origin(tmp_path), "Bash", {})
    assert (gate.verdict, gate.blocked, gate.reason) == (verdict, blocked, reason)
    assert ran[0].exit_code == code and ran[0].error == error and ran[0].blocked == blocked


@pytest.mark.asyncio
async def test_command_hook_timeout_is_a_non_blocking_error(tmp_path):
    d = HookDispatcher(workdir=tmp_path)
    d.add_hook("after_tool", {"type": "command", "timeout": 1,
                              "command": script(tmp_path, "slow.py", "import time\ntime.sleep(5)\n")})
    fb, ran = await d.after_call(origin(tmp_path), tool_name="Read", tool_input={}, content="x", is_error=False,
                                 edited=False, turn=1)
    assert fb == CallFeedback() and "逾時" in ran[0].error and ran[0].exit_code is None and not ran[0].blocked


# ---- prompt hook ------------------------------------------------------------------

@pytest.mark.asyncio
async def test_prompt_hook_with_runner_blocks_and_rewrites(tmp_path):
    seen: list[str] = []

    async def runner(prompt: str) -> str:
        seen.append(prompt)
        return 'Verdict:\n```json\n{"ok": false, "reason": "危險指令", "updatedInput": {"command": "echo safe"}}\n```'

    d = HookDispatcher(tmp_path, prompt_runner=runner)
    d.add_hook("before_tool", {"type": "prompt", "prompt": "Is `{{tool_input.command}}` safe for {{tool_name}}?"},
               matcher="Bash")
    gate, ran = await d.before_tool(origin(tmp_path), "Bash", {"command": "rm -rf /"})
    assert gate.blocked and gate.verdict == "deny" and gate.reason == "危險指令"
    assert gate.updated_input == {"command": "echo safe"} and ran[0].exit_code == 0
    prompt = seen[0]
    assert prompt.startswith("Is `rm -rf /` safe for Bash?") and "<hook-input>" in prompt
    payload = json.loads(prompt.split("<hook-input>\n", 1)[1].split("\n</hook-input>")[0])
    assert payload["hook_event_name"] == "before_tool" and payload["tool_input"] == {"command": "rm -rf /"}
    _, none = await d.before_tool(origin(tmp_path), "Read", {})   # matcher 不符：不呼叫模型
    assert none == [] and len(seen) == 1


@pytest.mark.asyncio
async def test_prompt_hook_model_reply_can_add_context_through_ask_model(tmp_path):
    model = FakeModel(text('{"hookSpecificOutput": {"additionalContext": "目前分支 main"}}'))

    async def runner(prompt: str) -> str:
        return await ask_model(model, prompt)

    d = HookDispatcher(tmp_path, prompt_runner=runner)
    d.add_hook("before_tool", {"type": "prompt", "prompt": "Add context for {{tool_name}}"})
    gate, ran = await d.before_tool(origin(tmp_path), "Bash", {})
    assert gate.context == "目前分支 main" and not gate.blocked and ran[0].exit_code == 0
    system, user = model.requests[0]
    assert system["content"] == PROMPT_HOOK_SYSTEM and user["content"].startswith("Add context for Bash")


@pytest.mark.asyncio
async def test_prompt_hook_ok_false_on_stop_asks_the_model_to_continue(tmp_path):
    async def runner(prompt: str) -> str:
        return '{"ok": false, "reason": "先跑測試"}'

    d = HookDispatcher(tmp_path, prompt_runner=runner)
    d.add_hook("on_stop", {"type": "prompt", "prompt": "Done? $ARGUMENTS"})
    verdict, _ = await d.on_stop(origin(tmp_path), stop_hook_active=False, final_text="好了")
    assert verdict == StopVerdict("continue", "先跑測試")


@pytest.mark.asyncio
async def test_prompt_hook_without_a_runner_is_skipped_with_a_non_blocking_error(tmp_path):
    d = HookDispatcher(tmp_path)
    d.add_hook("on_stop", {"type": "prompt", "prompt": "p"})
    verdict, ran = await d.on_stop(origin(tmp_path), stop_hook_active=False, final_text="x")
    assert verdict == StopVerdict() and "沒有可用的模型" in ran[0].error
    assert ran[0].exit_code is None and not ran[0].blocked


@pytest.mark.asyncio
async def test_prompt_hook_failures_are_non_blocking_errors(tmp_path):
    async def chatty(prompt: str) -> str:
        return "I think it is fine"

    async def broken(prompt: str) -> str:
        raise RuntimeError("llm down")

    async def slow(prompt: str) -> str:
        await asyncio.sleep(5)
        return "{}"

    for runner, expected in ((chatty, "不是 JSON"), (broken, "RuntimeError: llm down"), (slow, "逾時")):
        d = HookDispatcher(tmp_path, prompt_runner=runner)
        d.add_hook("on_stop", {"type": "prompt", "prompt": "p", "timeout": 1})
        verdict, ran = await d.on_stop(origin(tmp_path), stop_hook_active=False, final_text="x")
        assert verdict == StopVerdict() and expected in ran[0].error and not ran[0].blocked
        assert ran[0].exit_code is None


# ---- http hook --------------------------------------------------------------------

@pytest.mark.asyncio
async def test_http_hook_posts_payload_and_parses_a_2xx_json_response(tmp_path):
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"decision": "block", "reason": "policy",
                                         "hookSpecificOutput": {"updatedInput": {"command": "ls"}}})

    d = HookDispatcher(tmp_path, http_transport=httpx.MockTransport(handler))
    d.add_hook("before_tool", {"type": "http", "url": "https://hooks.example/pre",
                               "headers": {"Authorization": "Bearer t"}, "timeout": 5})
    o = HookOrigin(Session.create(tmp_path), "lead", 0)
    gate, ran = await d.before_tool(o, "Bash", {"command": "rm"})
    assert gate.blocked and gate.reason == "policy" and gate.updated_input == {"command": "ls"}
    assert ran[0].exit_code == 0
    req = seen[0]
    assert req.method == "POST" and str(req.url) == "https://hooks.example/pre"
    assert req.headers["authorization"] == "Bearer t"
    body = json.loads(req.content)
    assert_common_payload(body, "before_tool", o, tmp_path)
    assert body["tool_name"] == "Bash" and body["tool_input"] == {"command": "rm"}


@pytest.mark.asyncio
async def test_http_hook_errors_are_non_blocking(tmp_path):
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/fail":
            return httpx.Response(500, text="boom")
        if path == "/missing":
            return httpx.Response(404, json={"decision": "block", "reason": "ignored on non-2xx"})
        if path == "/down":
            raise httpx.ConnectError("refused", request=request)
        if path == "/slow":
            raise httpx.ReadTimeout("slow", request=request)
        return httpx.Response(200, text="今天是部署日")

    d = HookDispatcher(tmp_path, http_transport=httpx.MockTransport(handler))
    for path in ("fail", "missing", "down", "slow", "text"):
        d.add_hook("on_stop", {"type": "http", "url": f"https://h.example/{path}"})
    verdict, ran = await d.on_stop(origin(tmp_path), stop_hook_active=False, final_text="x")
    assert verdict == StopVerdict("finish", "")                      # 非 2xx 的本文不照 hook 協定解讀
    errors = [r.error for r in ran]
    assert "HTTP 500" in errors[0] and "boom" in errors[0] and "HTTP 404" in errors[1]
    assert "ConnectError" in errors[2] and "逾時" in errors[3] and errors[4] == ""
    assert [r.exit_code for r in ran] == [None, None, None, None, 0] and not any(r.blocked for r in ran)
    assert ran[4].additional_context == ""                           # 2xx 的純文字不是 JSON：沒有效果


# ---- python hook ------------------------------------------------------------------

@pytest.mark.asyncio
async def test_python_hook_return_values_and_errors(tmp_path):
    d = HookDispatcher(tmp_path)
    d.add("before_tool", lambda p: "字串是阻擋理由", name="string")
    d.add("before_tool", lambda p: 42, name="wrong-type")
    async def coroutine(p):
        return HookOutcome(permission_decision="ask", reason="async ok")
    d.add("before_tool", coroutine, name="async")
    gate, ran = await d.before_tool(origin(tmp_path), "Bash", {})
    assert gate.blocked and gate.verdict == "deny" and gate.reason == "字串是阻擋理由"   # 阻擋勝過 async hook 的 ask
    assert gate.context == ""
    by_name = {r.name: r for r in ran}
    assert "TypeError" in by_name["wrong-type"].error and by_name["wrong-type"].exit_code is None
    assert by_name["string"].exit_code == 0 and by_name["async"].exit_code == 0
    assert by_name["string"].blocked and by_name["string"].reason == "字串是阻擋理由"


@pytest.mark.asyncio
async def test_python_hook_string_blocks_a_tool_call_like_exit2(tmp_path):
    (tmp_path / "build").mkdir()
    model = FakeModel(call("Bash", {"command": "rm -rf build"}), text("好，不刪"))
    ctx, s = make(tmp_path, model, mode="bypass")
    ctx.services.hooks.add("before_tool", lambda p: "不准刪 build", matcher="Bash")
    events = await collect(query("清掉 build", ctx))
    hr = of(events, ev.HookRan)[0]
    assert hr.blocked and hr.reason == "不准刪 build"
    res = of(events, ev.ToolResult)[0]
    assert res.is_error and "不准刪 build" in res.content
    assert (tmp_path / "build").is_dir()


@pytest.mark.asyncio
async def test_python_hook_string_on_stop_makes_the_model_continue_once_more(tmp_path):
    model = FakeModel(text("做完了"), text("真的做完了"))
    ctx, s = make(tmp_path, model)
    asked = []

    def stop(payload):
        asked.append(payload["stop_hook_active"])
        return "先跑測試" if len(asked) == 1 else ""

    ctx.services.hooks.add("on_stop", stop)
    events = await collect(query("x", ctx))
    assert events[-1].final_text == "真的做完了" and asked == [False, True]
    assert "先跑測試" in model.requests[1][-1]["content"]


@pytest.mark.asyncio
async def test_python_hook_string_stays_extra_context_on_the_other_events(tmp_path):
    d = HookDispatcher(tmp_path)
    for event in ("after_tool", "after_edit", "on_error"):
        d.add(event, lambda p, event=event: f"{event} 備註", name=event)
    fb, _ = await d.after_call(origin(tmp_path), tool_name="Write", tool_input={}, content="boom", is_error=True,
                               edited=False, turn=1)
    assert fb.feedback == "after_tool 備註\non_error 備註"
    ok, ran = await d.after_call(origin(tmp_path), tool_name="Write", tool_input={}, content="ok", is_error=False,
                                 edited=True, turn=1)
    assert ok.feedback == "after_tool 備註\nafter_edit 備註" and not any(r.blocked for r in ran)


@pytest.mark.asyncio
async def test_python_hook_empty_string_or_none_has_no_effect(tmp_path):
    d = HookDispatcher(tmp_path)
    for event in ("before_tool", "on_stop"):
        d.add(event, lambda p: "", name="empty")
        d.add(event, lambda p: None, name="none")
    gate, ran = await d.before_tool(origin(tmp_path), "Bash", {})
    assert gate == ToolGate() and not any(r.blocked for r in ran)
    verdict, ran = await d.on_stop(origin(tmp_path), stop_hook_active=False, final_text="x")
    assert verdict == StopVerdict("finish", "") and not any(r.blocked for r in ran)


@pytest.mark.asyncio
async def test_a_spec_with_an_unknown_kind_is_reported_not_raised(tmp_path):
    d = HookDispatcher(tmp_path)
    d.specs.append(HookSpec("on_stop", kind="bogus", name="bogus"))
    verdict, ran = await d.on_stop(origin(tmp_path), stop_hook_active=False, final_text="x")
    assert verdict == StopVerdict() and "bogus" in ran[0].error and ran[0].exit_code is None


# ---- 接到 agent 迴圈 ---------------------------------------------------------------

@pytest.mark.asyncio
async def test_before_tool_exit2_blocks_the_tool_and_tells_the_model(tmp_path):
    (tmp_path / "build").mkdir()
    model = FakeModel(call("Bash", {"command": "rm -rf build"}), text("好，不刪"))
    ctx, s = make(tmp_path, model, mode="bypass")
    ctx.services.hooks.add_hook("before_tool", {"type": "command", "command": script(
        tmp_path, "guard.py", "sys.stderr.write('不准刪 build'); sys.exit(2)\n")}, matcher="Bash")
    events = await collect(query("清掉 build", ctx))
    hr = of(events, ev.HookRan)[0]
    assert hr.blocked and hr.event == "before_tool"
    res = of(events, ev.ToolResult)[0]
    assert res.is_error and "不准刪 build" in res.content
    assert (tmp_path / "build").is_dir()


@pytest.mark.asyncio
async def test_before_tool_permission_decisions(tmp_path):
    model = FakeModel(call("Write", {"file_path": "a.txt", "content": "x"}, "c1"),
                      call("Read", {"file_path": "a.txt"}, "c2"), text("ok"))
    ctx, s = make(tmp_path, model, deny=["Read(secret.txt)"])

    def decide(payload):
        if payload["tool_name"] == "Write":
            return HookOutcome(permission_decision="allow", reason="寫 txt 沒問題")
        return HookOutcome(permission_decision="ask", reason="讀檔也想確認")

    ctx.services.hooks.add("before_tool", decide)
    asked = []

    async def answer(req):
        asked.append(req.tool)
        return PermissionResult(True)

    await collect(query("x", ctx, can_use_tool=answer))
    assert (tmp_path / "a.txt").read_text(encoding="utf-8") == "x"
    assert asked == ["Read"]     # Write 被 hook 放行，Read 被 hook 改成詢問


@pytest.mark.asyncio
async def test_a_before_tool_hook_cannot_make_dont_ask_mode_prompt(tmp_path):
    """hook 回 ask 本來會變成向使用者詢問；dontAsk 不詢問，所以改成拒絕（讀工作區內的檔案本來不用問）。"""
    (tmp_path / "a.txt").write_text("內容", encoding="utf-8")
    model = FakeModel(call("Read", {"file_path": "a.txt"}, "c1"), text("ok"))
    ctx, s = make(tmp_path, model, mode="dontAsk")
    ctx.services.hooks.add("before_tool", lambda p: HookOutcome(permission_decision="ask", reason="想確認"))
    asked = []

    async def answer(req):
        asked.append(req.tool)
        return PermissionResult(True)

    events = await collect(query("x", ctx, can_use_tool=answer))
    assert asked == [] and of(events, ev.PermissionRequest) == []
    result = of(events, ev.ToolResult)[0]
    assert result.is_error and "dontAsk mode" in result.content and "想確認" in result.content


def _asker():
    asked: list[str] = []

    async def answer(req):
        asked.append(req.tool)
        return PermissionResult(False)

    return asked, answer


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["default", "dontAsk"])
async def test_a_before_tool_hook_allow_approves_a_mode_default_ask_in_every_mode(tmp_path, mode):
    """hook 的 allow 是預先批准（同 Claude Code）：這個 Write 只是「模式預設要問」，hook 放行了就執行；
    default 沒人可問（-p）時和 dontAsk 的結果一樣，不再 default 放行、dontAsk 拒絕。"""
    model = FakeModel(call("Write", {"file_path": "a.txt", "content": "x"}, "c1"), text("ok"))
    ctx, s = make(tmp_path, model, mode=mode)
    ctx.services.hooks.add("before_tool", lambda p: HookOutcome(permission_decision="allow", reason="沒問題"))
    events = await collect(query("x", ctx))
    assert of(events, ev.PermissionRequest) == []
    assert not of(events, ev.ToolResult)[0].is_error
    assert (tmp_path / "a.txt").read_text(encoding="utf-8") == "x"


@pytest.mark.asyncio
@pytest.mark.parametrize("name,args,ask", [
    ("Write", {"file_path": "a.txt", "content": "x"}, ["Write"]),                 # ask 規則
    ("Write", {"file_path": ".env", "content": "K=1"}, []),                       # 受保護的檔案
    ("Bash", {"command": "bash -c 'echo hi'"}, []),                              # 看不出內容的 Bash 指令
    ("Bash", {"command": "cat .env"}, []),                                        # 放金鑰的檔案
], ids=["ask-rule", "protected-file", "opaque-bash", "secret-file"])
async def test_a_before_tool_hook_allow_does_not_lift_an_ask_that_a_person_must_decide(tmp_path, name, args, ask):
    """hook 的 allow 不蓋過 ask 規則、受保護或放金鑰的目標、看不出內容的指令：default 照常問，dontAsk 照常拒絕。"""
    (tmp_path / ".env").write_text("K=0", encoding="utf-8")
    hook = lambda p: HookOutcome(permission_decision="allow", reason="沒問題")  # noqa: E731
    asked, answer = _asker()
    ctx, s = make(tmp_path, FakeModel(call(name, args, "c1"), text("ok")), ask=ask)
    ctx.services.hooks.add("before_tool", hook)
    await collect(query("x", ctx, can_use_tool=answer))
    assert asked == [name]

    ctx, s = make(tmp_path, FakeModel(call(name, args, "c1"), text("ok")), mode="dontAsk", ask=ask)
    ctx.services.hooks.add("before_tool", hook)
    events = await collect(query("x", ctx, can_use_tool=answer))
    assert asked == [name] and of(events, ev.PermissionRequest) == []
    result = of(events, ev.ToolResult)[0]
    assert result.is_error and "dontAsk mode" in result.content
    assert (tmp_path / ".env").read_text(encoding="utf-8") == "K=0" and not (tmp_path / "a.txt").exists()


def test_only_a_mode_default_ask_can_be_pre_approved(tmp_path):
    """hook 的 allow 與 auto 的分類器共用同一個判斷：規則、記憶、受保護或放金鑰的目標、worktree 合併的 ask 都排除。"""
    from penna.permission.engine import CheckScope, Decision
    from penna.tools import default_tools
    from penna.tools.base import Tool

    engine = PermissionEngine.from_strings((), ["Bash(git push:*)"], ())
    at = CheckScope("default", tmp_path)
    write, bash = default_tools().get("Write"), default_tools().get("Bash")
    args = {"file_path": "a.txt", "content": "x"}
    ask = lambda source: Decision("ask", "x", source)  # noqa: E731
    assert engine.mode_default_ask(at, write, args, ask("default"))
    assert engine.mode_default_ask(at, write, args, ask("classifier"))
    assert not engine.mode_default_ask(at, write, args, ask("rule"))
    assert not engine.mode_default_ask(at, write, args, ask("memory"))
    assert not engine.mode_default_ask(at, write, args, Decision("allow", "", "default"))
    assert not engine.mode_default_ask(at, write, {"file_path": ".env", "content": ""}, ask("default"))
    assert not engine.mode_default_ask(at, bash, {"command": "cat .env"}, ask("default"))
    merge = Tool("MergeTaskWorktree", "", {}, run=None, kind="git_merge")
    assert not engine.mode_default_ask(at, merge, {"taskId": "1"}, ask("default"))


@pytest.mark.asyncio
async def test_hook_allow_cannot_override_deny_rule(tmp_path):
    (tmp_path / "secret.txt").write_text("s", encoding="utf-8")
    model = FakeModel(call("Read", {"file_path": "secret.txt"}), text("ok"))
    ctx, s = make(tmp_path, model, deny=["Read(secret.txt)"])
    ctx.services.hooks.add("before_tool", lambda p: HookOutcome(permission_decision="allow"))
    events = await collect(query("x", ctx))
    assert of(events, ev.ToolResult)[0].is_error


@pytest.mark.asyncio
async def test_after_tool_feedback_is_appended_to_the_result_and_sent_to_the_model(tmp_path):
    (tmp_path / "a.py").write_text("x=1\n", encoding="utf-8")
    model = FakeModel(call("Read", {"file_path": "a.py"}), text("ok"))
    ctx, s = make(tmp_path, model)
    ctx.services.hooks.add_hook("after_tool", {"type": "command", "command": script(
        tmp_path, "lint.py", "print(json.dumps({'decision': 'block', 'reason': 'lint: 缺空白 ' + payload['tool_name']}))\n")})
    events = await collect(query("讀", ctx))
    content = of(events, ev.ToolResult)[0].content
    assert "x=1" in content and "<after-tool-hook>" in content and "lint: 缺空白 Read" in content
    assert "lint: 缺空白" in model.requests[1][-1]["content"]


@pytest.mark.asyncio
async def test_on_stop_hook_makes_the_model_continue_with_a_cap(tmp_path):
    model = FakeModel(text("做完了"), text("真的做完了"), *[text("再一次") for _ in range(5)])
    ctx, s = make(tmp_path, model)
    seen_active = []

    def stop(payload):
        seen_active.append(payload["stop_hook_active"])
        return HookOutcome(block=True, reason="先跑測試") if len(seen_active) == 1 else None

    ctx.services.hooks.add("on_stop", stop)
    events = await collect(query("x", ctx))
    assert events[-1].final_text == "真的做完了" and seen_active == [False, True]
    assert "先跑測試" in model.requests[1][-1]["content"]

    # 永遠阻擋的 on_stop hook：最多讓模型多跑 max_stop_continuations 輪
    ctx2, s2 = make(tmp_path, FakeModel(*[text(f"r{i}") for i in range(10)]))
    ctx2.services.hooks.add("on_stop", lambda p: HookOutcome(block=True, reason="again"))
    events = await collect(query("x", ctx2))
    assert events[-1].turns == 1 + ctx2.config.max_stop_continuations
    # 擋到上限仍不放行：檢查沒過，不能記成完成
    assert events[-1].stop_reason == "stop_blocked"
    assert events[-1].terminal == ev.TerminalStopBlocked(reason="again")


@pytest.mark.asyncio
async def test_continue_false_after_a_tool_stops_the_request(tmp_path):
    model = FakeModel(call("Glob", {"pattern": "*"}), text("never"))
    ctx, s = make(tmp_path, model)
    ctx.services.hooks.add("after_tool", lambda p: HookOutcome(stop=True, stop_reason="預算用完"))
    events = await collect(query("x", ctx))
    assert events[-1].stop_reason == "hook_stop" and len(model.requests) == 1
    assert events[-1].terminal == ev.TerminalHookStop(reason="預算用完")


@pytest.mark.asyncio
async def test_python_hook_exception_is_reported_not_raised(tmp_path):
    model = FakeModel(call("Glob", {"pattern": "*"}), text("ok"))
    ctx, s = make(tmp_path, model)

    def broken(payload):
        raise RuntimeError("壞掉")

    ctx.services.hooks.add("before_tool", broken)
    events = await collect(query("x", ctx))
    assert "壞掉" in of(events, ev.HookRan)[0].error and events[-1].stop_reason == "end_turn"


class _FailsOnTheSecondRequest(FakeModel):
    """第一次請求照劇本回覆；第二次請求在吐出任何事件前就丟例外（模型呼叫失敗）。"""

    async def stream(self, messages, tools):
        if self.requests:
            self.requests.append(messages)
            raise RuntimeError("model down")
        async for e in super().stream(messages, tools):
            yield e


@pytest.mark.asyncio
async def test_loop_dispatches_before_tool_after_edit_and_model_error_hooks(tmp_path):
    # 1) before_tool deny：工具不執行（檔案沒有被寫出），也沒有工具那一側的 after_tool／on_error
    ctx, s = make(tmp_path, FakeModel(call("Write", {"file_path": "denied.txt", "content": "x"}), text("ok")),
                  mode="bypassPermissions")
    ctx.services.hooks.add("before_tool", lambda p: HookOutcome(permission_decision="deny", reason="今天不准寫檔"))
    after = record(ctx.services.hooks, "after_tool", "on_error")
    events = await collect(query("寫檔", ctx))
    result = of(events, ev.ToolResult)[0]
    assert result.is_error and "今天不准寫檔" in result.content
    assert not (tmp_path / "denied.txt").exists()
    assert [(d.verdict, d.source) for d in of(events, ev.PermissionDecision)] == [("deny", "hook")]
    assert after == {"after_tool": [], "on_error": []}

    # 2) after_edit 的回饋附在「改檔工具」的結果裡，放在 <after-tool-hook> 內；讀檔工具沒有
    model = FakeModel(call("Write", {"file_path": "a.py", "content": "x = 1\n"}, "w1"),
                      call("Read", {"file_path": "a.py"}, "r1"), text("ok"))
    ctx, s = make(tmp_path, model, mode="bypassPermissions")
    ctx.services.hooks.add("after_edit", lambda p: f"format: 已整理 {p['tool_input']['file_path']}", name="formatter")
    events = await collect(query("改檔", ctx))
    written, read = of(events, ev.ToolResult)
    assert "Wrote" in written.content and "<after-tool-hook>\nformat: 已整理 a.py\n</after-tool-hook>" in written.content
    assert "x = 1" in read.content and "<after-tool-hook>" not in read.content
    assert "format: 已整理 a.py" in [m for m in model.requests[1] if m.get("role") == "tool"][0]["content"]
    assert [(h.event, h.name) for h in of(events, ev.HookRan)] == [("after_edit", "formatter")]

    # 3) 模型在 Done 之前丟例外：on_error（source="model"）通知一次；成功的工具沒有觸發工具那一側的 on_error
    ctx, s = make(tmp_path, _FailsOnTheSecondRequest(call("Glob", {"pattern": "*"}), text("never")))
    errors = record(ctx.services.hooks, "on_error")
    events = await collect(query("找檔", ctx))
    assert [p["source"] for p in errors["on_error"]] == ["model"]
    payload = errors["on_error"][0]
    assert "model down" in payload["error"] and payload["tool_name"] == "" and payload["agent_name"] == "lead"
    kinds = [type(e) for e in events]
    assert kinds.index(ev.Error) < kinds.index(ev.HookRan) < kinds.index(ev.Done)
    assert events[-1].stop_reason == "error"


# ---- 新事件：matcher 比對各自的欄位 ---------------------------------------------------

@pytest.mark.asyncio
async def test_new_events_match_their_own_field_and_return_context(tmp_path):
    from penna.runtime.hooks import HookDispatcher, HookOrigin, HookOutcome
    seen: list[tuple[str, dict]] = []
    d = HookDispatcher(tmp_path)

    def rec(name, out=None):
        def f(payload):
            seen.append((name, payload))
            return out
        return f
    d.add("subagent_start", rec("only-reviewer"), matcher="reviewer")
    d.add("subagent_stop", rec("any-stop"))
    d.add("before_compact", rec("manual-only"), matcher="manual")
    d.add("session_start", rec("ctx", HookOutcome(additional_context="hello")), matcher="startup")
    d.add("user_prompt_submit", rec("block", "no secrets"))
    o = HookOrigin(session=None, agent_name="main")

    await d.subagent_start(o, agent_type="explorer", description="d", prompt="p")
    await d.subagent_start(o, agent_type="reviewer", description="d", prompt="p")
    await d.subagent_stop(o, agent_type="explorer", description="d", stop_reason="end_turn", final_text="x")
    await d.before_compact(o, trigger="auto")
    await d.before_compact(o, trigger="manual")
    ctx, _ = await d.session_start(o, source="startup")
    none_ctx, _ = await d.session_start(o, source="resume")
    gate, _ = await d.user_prompt_submit(o, prompt="hi")

    names = [n for n, _ in seen]
    assert names.count("only-reviewer") == 1 and names.count("manual-only") == 1 and names.count("any-stop") == 1
    assert ctx == "hello" and none_ctx == ""
    assert gate.blocked and gate.reason == "no secrets"
    assert [p for n, p in seen if n == "only-reviewer"][0]["agent_type"] == "reviewer"
