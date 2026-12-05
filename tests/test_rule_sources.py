"""權限規則記得自己來自哪一層（managed、user、project、local、session）：/permissions 顯示來源，
被 deny 規則擋下時訊息指出是哪一層的規則；來源不參與規則的相等與去重。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from penna.context.session import Session
from penna.context.settings import load_settings
from penna.permission.engine import RULE_SOURCES, CheckScope, PermissionEngine, Rule, parse_rule
from penna.runtime import events as ev
from penna.runtime.loop import query
from penna.tools.base import Tool, obj

from .agent_factory import make_agent
from .fake import FakeModel, call, text
from .test_commands import make_app, out, run


def write_settings(path: Path, permissions: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"permissions": permissions}), encoding="utf-8")


@pytest.fixture
def layers(tmp_path, monkeypatch):
    """四層設定檔：回傳 (工作目錄, home, 寫管理員設定的函式)。"""
    home, work = tmp_path / "home", tmp_path / "repo"
    managed = tmp_path / "ProgramData" / "penna" / "managed-settings.json"
    monkeypatch.setattr("penna.context.settings.managed_settings_path", lambda: managed)
    write_settings(home / ".agent/settings.json", {"allow": ["Read(docs/**)"], "deny": ["Bash(curl *)"]})
    write_settings(work / ".agent/settings.json", {"allow": ["Bash(make)"], "ask": ["Write"], "deny": ["Edit(secrets/**)"]})
    write_settings(work / ".agent/settings.local.json", {"allow": ["Bash(git status)"]})
    return work, home, lambda perms: write_settings(managed, perms)


def engine_from(work: Path, home: Path) -> PermissionEngine:
    s = load_settings(work, home=home)
    return PermissionEngine.from_strings(s.allow, s.ask, s.deny, s.rule_sources)


def sources(rules: list[Rule]) -> dict[str, str]:
    return {str(r): r.source for r in rules}


def test_the_source_is_not_part_of_what_makes_two_rules_the_same():
    assert Rule("Bash", "ls") == Rule("Bash", "ls", "managed") == parse_rule("Bash(ls)", "user")
    assert len({Rule("Bash", "ls"), Rule("Bash", "ls", "local"), Rule("Bash", "ls", "session")}) == 1
    assert Rule("Bash", "ls", "user") != Rule("Bash", "pwd", "user")
    assert str(Rule("Bash", "ls", "managed")) == "Bash(ls)"
    assert Rule("Bash").source == "" and Rule("Bash", "ls", "project").labeled() == "Bash(ls)（來自 project）"
    assert Rule("Bash", "ls").labeled() == "Bash(ls)"
    assert set(RULE_SOURCES) == {"managed", "user", "project", "local", "cli", "session"}


def test_every_rule_from_the_settings_files_knows_its_layer(layers):
    work, home, managed = layers
    managed({"deny": ["WebFetch"], "allow": ["Read"]})
    eng = engine_from(work, home)
    assert sources(eng.allow) == {"Read(docs/**)": "user", "Bash(make)": "project", "Bash(git status)": "local",
                                  "Read": "managed"}
    assert sources(eng.ask) == {"Write": "project"}
    assert sources(eng.deny) == {"Bash(curl *)": "user", "Edit(secrets/**)": "project", "WebFetch": "managed"}


def test_when_only_managed_allow_and_ask_rules_count_their_sources_follow(layers):
    work, home, managed = layers
    managed({"allow": ["Read"], "ask": ["Bash(rm *)"], "allowManagedPermissionRulesOnly": True})
    s = load_settings(work, home=home)
    assert s.allow == ["Read"] and s.ask == ["Bash(rm *)"]
    assert s.rule_sources["allow"] == ["managed"] and s.rule_sources["ask"] == ["managed"]
    assert s.rule_sources["deny"] == ["user", "project"]   # deny 仍是各層合併
    eng = PermissionEngine.from_strings(s.allow, s.ask, s.deny, s.rule_sources)
    assert sources(eng.allow) == {"Read": "managed"}


def test_source_lists_stay_aligned_with_the_rule_lists(layers):
    work, home, managed = layers
    managed({"deny": ["WebFetch"], "ask": ["Edit"]})
    s = load_settings(work, home=home)
    for kind in ("allow", "ask", "deny"):
        assert len(s.rule_sources[kind]) == len(getattr(s, kind)), kind


def test_a_deny_by_rule_names_the_layer_the_rule_came_from(layers, tmp_path):
    work, home, managed = layers
    managed({"deny": ["Bash(rm *)"]})
    eng = engine_from(work, home)
    bash = Tool("Bash", "", obj({"command": {"type": "string"}}), run=None, kind="bash")
    at = CheckScope("default", work)
    d = eng.check(at, bash, {"command": "rm -rf build"})
    assert d.verdict == "deny" and d.source == "rule" and d.reason == "命中 deny 規則 Bash(rm *)（來自 managed）"
    d = eng.check(at, bash, {"command": "curl http://x"})
    assert d.reason == "命中 deny 規則 Bash(curl *)（來自 user）"


def test_a_rule_without_a_recorded_source_keeps_the_old_message(tmp_path):
    eng = PermissionEngine.from_strings(deny=["Bash(rm *)"])
    bash = Tool("Bash", "", obj({"command": {"type": "string"}}), run=None, kind="bash")
    d = eng.check(CheckScope("default", tmp_path), bash, {"command": "rm x"})
    assert d.reason == "命中 deny 規則 Bash(rm *)"


@pytest.mark.asyncio
async def test_the_model_sees_which_layer_denied_the_call(layers):
    work, home, managed = layers
    managed({"deny": ["Bash(rm *)"]})
    model = FakeModel(call("Bash", {"command": "rm -rf build"}), text("ok"))
    agent = make_agent(work, model, session=Session.create(work), permissions=engine_from(work, home))
    events = [e async for e in query("clean", agent)]
    result = next(e for e in events if isinstance(e, ev.ToolResult))
    assert result.is_error and result.content == "Permission denied: 命中 deny 規則 Bash(rm *)（來自 managed）"


@pytest.mark.asyncio
async def test_slash_allow_and_deny_make_session_rules_and_permissions_lists_every_source(layers, tmp_path):
    work, home, managed = layers
    app, console = make_app(tmp_path)
    app.agent.services.permissions = engine_from(work, home)
    await run(app, "/allow Bash(git log *)")
    await run(app, "/deny Bash(rm *)")
    p = app.agent.services.permissions
    assert p.session_allow[-1].source == "session" and p.deny[-1].source == "session"
    await run(app, "/permissions")
    shown = out(console)
    for label in ("Read(docs/**)（來自 user）", "Bash(make)（來自 project）", "Bash(git status)（來自 local）",
                  "Bash(git log *)（來自 session）", "Write（來自 project）", "Bash(rm *)（來自 session）",
                  "Bash(curl *)（來自 user）"):
        assert label in " ".join(shown.split()), label


def test_a_rule_remembered_from_a_user_answer_is_a_session_rule(tmp_path):
    eng = PermissionEngine()
    at = CheckScope("default", tmp_path)
    bash = Tool("Bash", "", obj({"command": {"type": "string"}}), run=None, kind="bash")
    remembered = eng.remember(at, bash, {"command": "git status"})
    assert remembered and all(r.source == "session" for r in remembered)
    assert all(r.source == "session" for r in eng.session_allow)
    note = Tool("Note", "", obj({}), run=None, kind="other")
    first = eng.remember(at, note, {})
    eng.session_allow.append(Rule("Other", None, "user"))
    again = eng.remember(at, note, {})
    assert first == again == [Rule("Note")] and first[0].source == "session"
    assert eng.session_allow.count(Rule("Note")) == 1   # 去重照舊：來源不參與比較
