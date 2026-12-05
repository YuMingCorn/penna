"""記憶治理：scope=user（所有專案共用）的 Memory 寫入與刪除每次都問，「一律允許」與 auto 分類器都不涵蓋；
Memory 工具寫出的每個檔案，frontmatter 都記下這次寫入的 session id 與日期。"""

from __future__ import annotations

from datetime import date
from types import SimpleNamespace

import pytest

from penna.context.project import ProjectContext, parse_frontmatter
from penna.permission.engine import Rule
from penna.tools import project as memory_module
from penna.tools.base import ToolContext
from penna.tools.project import memory_tool
from .agent_factory import scoped_engine

USER_WRITE = {"command": "write", "scope": "user", "name": "pref", "description": "d", "content": "c"}
USER_DELETE = {"command": "delete", "scope": "user", "name": "pref"}
PROJECT_WRITE = {**USER_WRITE, "scope": "project"}
PROJECT_DELETE = {**USER_DELETE, "scope": "project"}


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.delenv("AGENT_TEAM_MEMORY_DIR", raising=False)
    home, repo = tmp_path / "home", tmp_path / "repo"
    repo.mkdir()
    return SimpleNamespace(home=home, repo=repo, tool=memory_tool(ProjectContext.load(repo, home)))


def eng(env, mode="default", allow=(), ask=(), deny=()):
    return scoped_engine(env.repo, mode, allow, ask, deny)


class _AllowEverything:
    def __init__(self):
        self.calls = 0

    async def classify(self, tool, args, context):
        self.calls += 1
        return "allow", "stub"


# ---- 1. 詢問 -----------------------------------------------------------------

@pytest.mark.parametrize("args", [USER_WRITE, USER_DELETE], ids=["write", "delete"])
def test_user_scope_write_and_delete_ask_in_accept_edits_without_any_rule(env, args):
    assert eng(env, "acceptEdits").check(env.tool, args).verdict == "ask"


@pytest.mark.parametrize("args,verb", [(USER_WRITE, "寫入"), (USER_DELETE, "刪除")], ids=["write", "delete"])
def test_the_ask_reason_names_user_level_memory(env, args, verb):
    d = eng(env).check(env.tool, args)
    assert d.verdict == "ask" and verb in d.reason and "使用者層級記憶" in d.reason


@pytest.mark.parametrize("mode", ["default", "acceptEdits", "auto"])
def test_a_session_allow_rule_covers_project_scope_but_never_user_scope(env, mode):
    e = eng(env, mode)
    e.engine.session_allow.append(Rule("Memory"))
    assert e.check(env.tool, PROJECT_WRITE).verdict == "allow"      # 對照：同一條規則在 project 層照樣放行
    assert e.check(env.tool, PROJECT_DELETE).verdict == "allow"
    assert e.check(env.tool, {**PROJECT_WRITE, "scope": None}).verdict == "allow"   # 沒給 scope 就是 project
    assert e.check(env.tool, USER_WRITE).verdict == "ask"
    assert e.check(env.tool, USER_DELETE).verdict == "ask"


def test_reading_user_scope_memory_is_not_guarded(env):
    for e in (eng(env), eng(env, "acceptEdits")):
        for command in ("list", "read", "scan"):
            assert e.check(env.tool, {"command": command, "scope": "user", "name": "pref"}).verdict == "allow"


def test_deny_and_ask_rules_still_win_and_a_settings_allow_rule_works_like_for_protected_edits(env):
    assert eng(env, deny=["Memory"], allow=["Memory"]).check(env.tool, USER_WRITE).verdict == "deny"
    assert eng(env, ask=["Memory"]).check(env.tool, PROJECT_WRITE).verdict == "ask"
    assert eng(env, allow=["Memory"]).check(env.tool, USER_WRITE).verdict == "allow"   # 使用者自己寫在設定檔的規則
    assert eng(env).check(env.tool, PROJECT_WRITE).verdict == "ask"                    # 沒有規則時 project 層照舊會問


@pytest.mark.asyncio
async def test_auto_mode_classifier_never_sees_user_scope_memory_writes(env):
    e = eng(env, "auto")
    e.engine.classifier = stub = _AllowEverything()
    assert (await e.check_async(env.tool, USER_WRITE, [])).verdict == "ask"
    assert (await e.check_async(env.tool, USER_DELETE, [])).verdict == "ask"
    assert stub.calls == 0
    d = await e.check_async(env.tool, PROJECT_WRITE, [])   # 對照：project 層照舊交給分類器
    assert (d.verdict, d.source) == ("allow", "classifier") and stub.calls == 1


def test_bypass_and_dont_ask_keep_their_behavior_like_for_protected_edits(env):
    assert eng(env, "bypass").check(env.tool, USER_WRITE).verdict == "allow"
    d = eng(env, "dontAsk").check(env.tool, USER_WRITE)
    assert d.verdict == "allow" and d.record and "使用者層級記憶" in d.reason
    assert eng(env, "bypass", deny=["Memory"]).check(env.tool, USER_WRITE).verdict == "deny"


# ---- 2. 「一律允許」按鈕 ---------------------------------------------------------

def test_the_always_allow_button_is_offered_for_project_scope_only(env):
    e = eng(env)
    assert e.suggest_rules(env.tool, PROJECT_WRITE) == [Rule("Memory")]
    assert e.suggest_rules(env.tool, USER_WRITE) == []
    assert e.suggest_rules(env.tool, USER_DELETE) == []


def test_remember_stores_a_rule_for_project_scope_but_not_for_user_scope(env):
    e = eng(env)
    assert e.remember(env.tool, USER_WRITE) == [] and e.engine.session_allow == []
    assert e.remember(env.tool, USER_DELETE) == [] and e.engine.session_allow == []
    assert e.remember(env.tool, PROJECT_WRITE) == [Rule("Memory")] and e.engine.session_allow == [Rule("Memory")]
    assert e.check(env.tool, USER_WRITE).verdict == "ask"


# ---- 3. 來源：session id 與日期 -----------------------------------------------------

def read_meta(env, scope: str, name: str = "pref") -> tuple[dict[str, str], str]:
    dirs = {"user": env.home / ".agent/memory", "project": env.repo / ".agent/memory",
            "team": env.repo / ".agent/team-memory"}
    text = (dirs[scope] / f"{name}.md").read_text(encoding="utf-8")
    return parse_frontmatter(text), text


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", ["project", "user", "team"])
async def test_every_scope_records_session_id_and_the_date_of_the_write(env, scope):
    before = date.today().isoformat()
    out = await env.tool.run({**USER_WRITE, "scope": scope},
                             ToolContext(env.repo, "lead", None, session=SimpleNamespace(id="s-123")))
    after = date.today().isoformat()
    assert not out.is_error
    meta, text = read_meta(env, scope)
    assert meta["session"] == "s-123" and meta["date"] in {before, after}
    assert meta["name"] == "pref" and meta["description"] == "d"
    assert "\nsession: s-123\n" in text


@pytest.mark.asyncio
async def test_a_write_without_a_session_has_a_date_and_no_session_line(env):
    out = await env.tool.run(PROJECT_WRITE, ToolContext(env.repo, "lead", None))   # 團隊成員或子 agent 的 session 可能是 None
    assert not out.is_error
    meta, text = read_meta(env, "project")
    assert "session" not in meta and "session:" not in text
    assert meta["date"] == date.today().isoformat()


@pytest.mark.asyncio
async def test_an_update_rewrites_session_and_date_and_keeps_tags_and_always_load(env, monkeypatch):
    today = ["2031-04-05"]
    monkeypatch.setattr(memory_module, "_today", lambda: today[0])
    first = ToolContext(env.repo, "lead", None, session=SimpleNamespace(id="s-1"))
    await env.tool.run({**PROJECT_WRITE, "tags": ["ci"], "always_load": True}, first)
    assert read_meta(env, "project")[0]["date"] == "2031-04-05"

    today[0] = "2031-05-06"
    await env.tool.run({**PROJECT_WRITE, "content": "c2"},
                       ToolContext(env.repo, "lead", None, session=SimpleNamespace(id="s-2")))
    meta, text = read_meta(env, "project")
    assert (meta["session"], meta["date"]) == ("s-2", "2031-05-06")
    assert text.count("session:") == 1 and text.count("date:") == 1
    assert meta["tags"] == "[ci]" and meta["always_load"] == "true"   # 沒給 tags 與 always_load：沿用舊值

    await env.tool.run({**PROJECT_WRITE, "content": "c3"}, ToolContext(env.repo, "lead", None))
    meta, _ = read_meta(env, "project")
    assert "session" not in meta and meta["date"] == "2031-05-06"   # 這次沒有 session：不留上一次的 session


@pytest.mark.asyncio
async def test_scan_and_loading_tolerate_the_provenance_keys(env):
    project = ProjectContext.load(env.repo, env.home)
    tool = memory_tool(project)
    await tool.run({**PROJECT_WRITE, "tags": ["ci"], "always_load": True},
                   ToolContext(env.repo, "lead", None, session=SimpleNamespace(id="s-9")))
    meta, _ = read_meta(env, "project")
    assert meta["session"] == "s-9" and "date" in meta   # 檔案真的帶著新欄位，下面的掃描與載入才算數
    entry = next(e for e in project.memories if e.slug == "pref")
    assert (entry.name, entry.description, entry.tags, entry.always_load, entry.body) == \
        ("pref", "d", ("ci",), True, "c")
    scanned = (await tool.run({"command": "scan", "scope": "project"}, ToolContext(env.repo, "lead", None))).content
    assert '"slug": "pref"' in scanned and '"name": "pref"' in scanned
