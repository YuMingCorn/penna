"""dontAsk 的拒絕要說清楚怎麼放行（2026-12-10 審查發現 7）。

無人值守的執行擋下 `npm test` 時，使用者以前只看到「需要確認，所以拒絕」；唯一的出路是 allow 規則，訊息卻沒寫是哪一條。
現在拒絕帶著 /allow 能放行它的規則（螢幕一行、模型的錯誤文字一句），並叫模型別重試。放不過的 ask（ask 規則、
看不出內容的 Bash 指令、受保護的檔案、hook 的 ask）不給規則：給了也沒有用。
"""

from __future__ import annotations

import io
import os

import pytest
from rich.console import Console

from penna.cli.render import Renderer
from penna.context.session import Session
from penna.permission.engine import CheckScope, PermissionEngine
from penna.runtime import events as ev
from penna.runtime.hooks import HookOutcome
from penna.runtime.loop import query
from penna.tools import default_tools

from .agent_factory import make_agent
from .fake import FakeModel, call, text


def _cases(tmp_path):
    return [
        ("Bash", {"command": "npm test"}),
        ("Bash", {"command": "make && ls"}),
        ("Write", {"file_path": "a.py", "content": ""}),
        ("WebFetch", {"url": "https://example.com/x"}),
        ("Read", {"file_path": str(tmp_path.parent / "elsewhere.txt")}),
    ]


@pytest.mark.parametrize("index", range(5))
def test_the_suggested_rule_really_lifts_the_denial(tmp_path, index):
    name, args = _cases(tmp_path)[index]
    tool, at = default_tools().get(name), CheckScope("dontAsk", tmp_path)
    denied = PermissionEngine.from_strings().check(at, tool, args)
    assert denied.verdict == "deny" and denied.asked and denied.rules, (name, args)
    allowed = PermissionEngine.from_strings(allow=list(denied.rules)).check(at, tool, args)
    assert allowed.verdict == "allow", (name, args, denied.rules)


def test_an_outside_read_suggests_its_folder_not_every_read(tmp_path):
    outside = tmp_path.parent / f"{tmp_path.name}-other"
    outside.mkdir()
    read, at = default_tools().get("Read"), CheckScope("dontAsk", tmp_path)
    denied = PermissionEngine.from_strings().check(at, read, {"file_path": str(outside / "a.txt")})
    assert len(denied.rules) == 1 and denied.rules[0].startswith("Read(/") and denied.rules[0].endswith("/**)"), denied.rules
    engine = PermissionEngine.from_strings(allow=list(denied.rules))
    assert engine.check(at, read, {"file_path": str(outside / "sub" / "b.txt")}).verdict == "allow"
    assert engine.check(at, read, {"file_path": str(tmp_path.parent / "elsewhere.txt")}).verdict == "deny"


@pytest.mark.skipif(os.name != "nt", reason="UNC paths exist only on Windows")
def test_a_unc_read_gets_no_hint_because_no_rule_could_lift_it(tmp_path):
    d = PermissionEngine.from_strings().check(
        CheckScope("dontAsk", tmp_path), default_tools().get("Read"), {"file_path": r"\\server\share\dir\x.txt"})
    assert d.verdict == "deny" and d.rules == ()
    engine = PermissionEngine.from_strings()
    assert engine.remember(CheckScope("default", tmp_path), default_tools().get("Read"),
                           {"file_path": r"\\server\share\dir\x.txt"}) == []


@pytest.mark.parametrize("name, args, rules", [
    ("Bash", {"command": "git push origin main"}, {"allow": ["Bash"], "ask": ["Bash(git push:*)"]}),   # ask 規則
    ("Bash", {"command": 'bash -c "echo hi"'}, {}),                                                      # 看不出內容
    ("Write", {"file_path": ".env", "content": ""}, {}),                                                 # 受保護的檔案
], ids=["ask-rule", "opaque-bash", "protected-file"])
def test_no_rule_is_suggested_when_an_allow_rule_could_not_lift_the_ask(tmp_path, name, args, rules):
    engine = PermissionEngine.from_strings(**rules)
    d = engine.check(CheckScope("dontAsk", tmp_path), default_tools().get(name), args)
    assert d.verdict == "deny" and d.asked and d.rules == ()


def test_a_deny_rule_or_plan_denial_is_not_marked_as_an_ask(tmp_path):
    engine = PermissionEngine.from_strings(deny=["Bash(git push:*)"])
    bash = default_tools().get("Bash")
    rule = engine.check(CheckScope("dontAsk", tmp_path), bash, {"command": "git push origin main"})
    plan = engine.check(CheckScope("plan", tmp_path), bash, {"command": "make"})
    assert (rule.source, rule.asked, rule.rules) == ("rule", False, ())
    assert (plan.source, plan.asked, plan.rules) == ("mode", False, ())


async def _run(tmp_path, model, hook=None):
    ctx = make_agent(tmp_path, model, mode="dontAsk", session=Session.create(tmp_path))
    if hook is not None:
        ctx.services.hooks.add("before_tool", hook)
    return [e async for e in query("go", ctx)]


@pytest.mark.asyncio
async def test_the_model_and_the_screen_are_told_how_to_permit_the_call(tmp_path):
    events = await _run(tmp_path, FakeModel(call("Bash", {"command": "npm test"}, "t1"), text("好")))
    result = next(e for e in events if isinstance(e, ev.ToolResult))
    assert result.is_error and "denied because the session is in dontAsk mode" in result.content
    assert "Do not retry it" in result.content and "/allow Bash(npm test:*)" in result.content
    decision = next(e for e in events if isinstance(e, ev.PermissionDecision))
    assert (decision.verdict, decision.source, decision.rules) == ("deny", "mode", ["Bash(npm test:*)"])

    buf = io.StringIO()
    Renderer(Console(file=buf, width=200, force_terminal=False)).handle(decision)
    shown = buf.getvalue()
    assert "已拒絕 Bash" in shown and "要放行：/allow Bash(npm test:*)" in shown


@pytest.mark.asyncio
async def test_a_denial_with_no_rule_to_suggest_still_tells_the_model_not_to_retry(tmp_path):
    events = await _run(tmp_path, FakeModel(call("Bash", {"command": 'bash -c "echo hi"'}, "t1"), text("好")))
    result = next(e for e in events if isinstance(e, ev.ToolResult))
    assert "Do not retry it" in result.content and "/allow" not in result.content
    buf = io.StringIO()
    Renderer(Console(file=buf, width=200, force_terminal=False)).handle(
        next(e for e in events if isinstance(e, ev.PermissionDecision)))
    assert "要放行" not in buf.getvalue()


@pytest.mark.asyncio
async def test_a_hook_ask_in_dont_ask_gets_no_rule_because_the_hook_would_still_ask(tmp_path):
    (tmp_path / "a.txt").write_text("x", encoding="utf-8")
    events = await _run(tmp_path, FakeModel(call("Read", {"file_path": "a.txt"}, "t1"), text("好")),
                        hook=lambda p: HookOutcome(permission_decision="ask", reason="想確認"))
    result = next(e for e in events if isinstance(e, ev.ToolResult))
    assert "想確認" in result.content and "Do not retry it" in result.content and "/allow" not in result.content
