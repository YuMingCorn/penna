"""Hooks：shell 指令（Claude Code 相容協定）與 Python 函式，接到迴圈的各個時點。"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from agent_harness.runtime import events as ev
from agent_harness.runtime.hooks import HookManager, HookOutcome, parse_outcome
from agent_harness.runtime.loop import AgentContext, PermissionResult, query, session_end, session_start
from agent_harness.permission.engine import PermissionEngine
from agent_harness.context.session import Session
from agent_harness.context.settings import load_settings
from agent_harness.tools.shell import current_shell

from .fake import FakeModel, call, text

PY = sys.executable


def make(tmp_path: Path, model, mode="default", allow=(), deny=()):
    ctx = AgentContext(workdir=tmp_path, model=model,
                       permissions=PermissionEngine.from_strings(tmp_path, mode, allow, (), deny))
    return ctx, Session.create(tmp_path)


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


# ---- 協定解析 ---------------------------------------------------------------

def test_parse_outcome_exit_codes_and_json():
    assert parse_outcome("PreToolUse", 2, "", "no rm").block
    assert parse_outcome("PreToolUse", 2, "", "no rm").reason == "no rm"
    e = parse_outcome("PreToolUse", 1, "", "boom")
    assert not e.block and e.error == "boom"
    assert parse_outcome("UserPromptSubmit", 0, "現在是 2026", "").additional_context == "現在是 2026"
    assert parse_outcome("PreToolUse", 0, "plain text", "").additional_context == ""
    j = parse_outcome("PreToolUse", 0, json.dumps({"hookSpecificOutput": {
        "hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": "唯讀時段"}}), "")
    assert j.permission_decision == "deny" and j.reason == "唯讀時段"
    j = parse_outcome("Stop", 0, json.dumps({"decision": "block", "reason": "測試還沒跑"}), "")
    assert j.block and j.reason == "測試還沒跑"
    j = parse_outcome("PostToolUse", 0, json.dumps({"continue": False, "stopReason": "夠了"}), "")
    assert j.stop and j.stop_reason == "夠了"


def test_matcher_and_settings_loading(tmp_path):
    (tmp_path / ".agent").mkdir()
    (tmp_path / ".agent/settings.json").write_text(json.dumps({"hooks": {
        "PreToolUse": [{"matcher": "Bash|Edit", "hooks": [{"type": "command", "command": "echo hi", "timeout": 5}]}],
        "Bogus": [],
        "Stop": [{"hooks": [{"type": "prompt"}]}],
    }}), encoding="utf-8")
    s = load_settings(tmp_path, home=tmp_path / "nohome")
    m = HookManager(workdir=tmp_path)
    m.load_settings(s.hooks)
    assert m.count() == 1 and m.specs[0].timeout == 5
    assert m.specs[0].matches("Bash") and m.specs[0].matches("Edit") and not m.specs[0].matches("Read")
    assert len(m.errors) == 2   # 不支援的事件 + 不支援的 hook 類型
    with pytest.raises(ValueError):
        m.add("NotAnEvent", lambda p: None)


@pytest.mark.asyncio
async def test_shell_hook_receives_payload_and_env(tmp_path):
    out = tmp_path / "seen.json"
    cmd = script(tmp_path, "h.py", f"import os\npayload['env'] = os.environ['GIGA_PROJECT_DIR']\n"
                                   f"open(r'{out}', 'w').write(json.dumps(payload))\n")
    m = HookManager(workdir=tmp_path)
    m.add_command("PreToolUse", cmd)
    res = await m.run("PreToolUse", {"session_id": "s1", "tool_name": "Bash", "tool_input": {"command": "ls"}})
    assert res.runs[0].exit_code == 0
    seen = json.loads(out.read_text(encoding="utf-8"))
    assert seen["hook_event_name"] == "PreToolUse" and seen["tool_input"] == {"command": "ls"}
    assert seen["cwd"] == str(tmp_path) and seen["env"] == str(tmp_path)


@pytest.mark.asyncio
async def test_shell_hook_timeout_is_non_blocking(tmp_path):
    m = HookManager(workdir=tmp_path)
    m.add_command("PostToolUse", script(tmp_path, "slow.py", "import time\ntime.sleep(5)\n"), timeout=1)
    res = await m.run("PostToolUse", {"tool_name": "Read"})
    assert not res.blocked and "逾時" in res.runs[0].outcome.error


# ---- 接到迴圈 ---------------------------------------------------------------

@pytest.mark.asyncio
async def test_pre_tool_use_exit2_blocks_and_tells_model(tmp_path):
    model = FakeModel(call("Bash", {"command": "rm -rf build"}), text("好，不刪"))
    ctx, s = make(tmp_path, model, mode="bypass")
    ctx.hooks.add_command("PreToolUse", script(tmp_path, "guard.py",
                          "sys.stderr.write('不准刪 build'); sys.exit(2)\n"), matcher="Bash")
    events = await collect(query("清掉 build", ctx=ctx, session=s))
    hr = of(events, ev.HookRan)[0]
    assert hr.blocked and hr.event == "PreToolUse"
    res = of(events, ev.ToolResult)[0]
    assert res.is_error and "不准刪 build" in res.content
    assert not (tmp_path / "build").exists()


@pytest.mark.asyncio
async def test_pre_tool_use_permission_decisions(tmp_path):
    model = FakeModel(call("Write", {"file_path": "a.txt", "content": "x"}, "c1"),
                      call("Read", {"file_path": "a.txt"}, "c2"), text("ok"))
    ctx, s = make(tmp_path, model, deny=["Read(secret.txt)"])

    def decide(payload):
        if payload["tool_name"] == "Write":
            return HookOutcome(permission_decision="allow", reason="寫 txt 沒問題")
        return HookOutcome(permission_decision="ask", reason="讀檔也想確認")

    ctx.hooks.add("PreToolUse", decide)
    asked = []

    async def answer(req):
        asked.append(req.tool)
        return PermissionResult(True)

    await collect(query("x", ctx=ctx, session=s, can_use_tool=answer))
    assert (tmp_path / "a.txt").read_text(encoding="utf-8") == "x"
    assert asked == ["Read"]     # Write 被 hook 放行，Read 被 hook 改成詢問


@pytest.mark.asyncio
async def test_hook_allow_cannot_override_deny_rule(tmp_path):
    (tmp_path / "secret.txt").write_text("s", encoding="utf-8")
    model = FakeModel(call("Read", {"file_path": "secret.txt"}), text("ok"))
    ctx, s = make(tmp_path, model, deny=["Read(secret.txt)"])
    ctx.hooks.add("PreToolUse", lambda p: HookOutcome(permission_decision="allow"))
    events = await collect(query("x", ctx=ctx, session=s))
    assert of(events, ev.ToolResult)[0].is_error


@pytest.mark.asyncio
async def test_post_tool_use_feedback_appended(tmp_path):
    (tmp_path / "a.py").write_text("x=1\n", encoding="utf-8")
    model = FakeModel(call("Read", {"file_path": "a.py"}), text("ok"))
    ctx, s = make(tmp_path, model)
    ctx.hooks.add_command("PostToolUse", script(tmp_path, "lint.py",
                          "print(json.dumps({'decision': 'block', 'reason': 'lint: 缺空白 ' + payload['tool_name']}))\n"))
    events = await collect(query("讀", ctx=ctx, session=s))
    content = of(events, ev.ToolResult)[0].content
    assert "x=1" in content and "<post-tool-use-hook>" in content and "lint: 缺空白 Read" in content
    assert "lint: 缺空白" in model.requests[1][-1]["content"]


@pytest.mark.asyncio
async def test_user_prompt_submit_context_and_block(tmp_path):
    model = FakeModel(text("ok"))
    ctx, s = make(tmp_path, model)
    ctx.hooks.add_command("UserPromptSubmit", script(tmp_path, "ctx.py", "print('目前分支：main')\n"))
    await collect(query("hi", ctx=ctx, session=s))
    assert "目前分支：main" in model.requests[0][-1]["content"]

    ctx2, s2 = make(tmp_path, FakeModel())
    ctx2.hooks.add("UserPromptSubmit",
                   lambda p: HookOutcome(block=True, reason="含密碼") if "password" in p["prompt"] else None)
    events = await collect(query("my password is 123", ctx=ctx2, session=s2))
    assert events[-1].stop_reason == "blocked" and not s2.messages


@pytest.mark.asyncio
async def test_stop_hook_makes_model_continue_with_cap(tmp_path):
    model = FakeModel(text("做完了"), text("真的做完了"), *[text("再一次") for _ in range(5)])
    ctx, s = make(tmp_path, model)
    seen_active = []

    def stop(payload):
        seen_active.append(payload["stop_hook_active"])
        return HookOutcome(block=True, reason="先跑測試") if len(seen_active) == 1 else None

    ctx.hooks.add("Stop", stop)
    events = await collect(query("x", ctx=ctx, session=s))
    assert events[-1].final_text == "真的做完了" and seen_active == [False, True]
    assert "先跑測試" in model.requests[1][-1]["content"]

    # 永遠阻擋的 Stop hook：最多讓模型多跑 max_stop_continuations 輪
    ctx2, s2 = make(tmp_path, FakeModel(*[text(f"r{i}") for i in range(10)]))
    ctx2.hooks.add("Stop", lambda p: HookOutcome(block=True, reason="again"))
    events = await collect(query("x", ctx=ctx2, session=s2))
    assert events[-1].turns == 1 + ctx2.max_stop_continuations
    # 擋到上限仍不放行：檢查沒過，不能記成完成
    assert events[-1].stop_reason == "stop_blocked"
    assert events[-1].terminal == ev.TerminalStopBlocked(reason="again")


@pytest.mark.asyncio
async def test_continue_false_stops_query(tmp_path):
    model = FakeModel(call("Glob", {"pattern": "*"}), text("never"))
    ctx, s = make(tmp_path, model)
    ctx.hooks.add("PostToolUse", lambda p: HookOutcome(stop=True, stop_reason="預算用完"))
    events = await collect(query("x", ctx=ctx, session=s))
    assert events[-1].stop_reason == "hook_stop" and len(model.requests) == 1


@pytest.mark.asyncio
async def test_notification_on_permission_request(tmp_path):
    model = FakeModel(call("Write", {"file_path": "a.txt", "content": "x"}), text("ok"))
    ctx, s = make(tmp_path, model)
    notes = []
    ctx.hooks.add("Notification", lambda p: notes.append(p["message"]))

    async def answer(req):
        return PermissionResult(False)

    await collect(query("x", ctx=ctx, session=s, can_use_tool=answer))
    assert notes == ["giga needs your permission to use Write"]


@pytest.mark.asyncio
async def test_session_start_context_goes_into_system_prompt(tmp_path):
    model = FakeModel(text("ok"))
    ctx, s = make(tmp_path, model)
    ends = []
    ctx.hooks.add("SessionStart", lambda p: f"source={p['source']}；今天要修 issue #12")
    ctx.hooks.add("SessionEnd", lambda p: ends.append(p["reason"]))
    events = await session_start(ctx, s, "resume")
    assert events[0].additional_context.startswith("source=resume")
    await collect(query("hi", ctx=ctx, session=s))
    assert "今天要修 issue #12" in model.requests[0][0]["content"]
    await session_end(ctx, s)
    assert ends == ["exit"]


@pytest.mark.asyncio
async def test_python_hook_exception_is_reported_not_raised(tmp_path):
    model = FakeModel(call("Glob", {"pattern": "*"}), text("ok"))
    ctx, s = make(tmp_path, model)

    def broken(payload):
        raise RuntimeError("壞掉")

    ctx.hooks.add("PreToolUse", broken)
    events = await collect(query("x", ctx=ctx, session=s))
    assert "壞掉" in of(events, ev.HookRan)[0].error and events[-1].stop_reason == "end_turn"
