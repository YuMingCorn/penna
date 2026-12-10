"""具名子 agent：定義檔的載入與優先順序、Agent 工具的 subagent_type 路由、subagent_start／subagent_stop hook。"""

from __future__ import annotations

import pytest

from penna.runtime.agent_defs import load_agent_defs


def write_agent(root, name, *, desc="does a job", body="You are a careful reviewer.", extra="", fname=None):
    folder = root / "agents"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{fname or name}.md"
    path.write_text(f"---\nname: {name}\ndescription: {desc}\n{extra}---\n{body}\n", encoding="utf-8")
    return path


@pytest.fixture
def dirs(tmp_path):
    work, home = tmp_path / "work", tmp_path / "home"
    (work / ".penna").mkdir(parents=True)
    (home / ".penna").mkdir(parents=True)
    return work, home, work / ".penna", home / ".penna"


# ---- 載入 --------------------------------------------------------------------------

def test_user_and_project_agents_load_and_the_project_one_wins_on_the_same_name(dirs):
    work, home, proj, user = dirs
    write_agent(user, "reviewer", desc="user reviewer", body="user body")
    write_agent(user, "scout", desc="user scout")
    write_agent(proj, "reviewer", desc="project reviewer", body="project body")
    defs = load_agent_defs(work, home)
    assert defs.names() == ["reviewer", "scout"] and not defs.errors
    assert (defs.agents["reviewer"].source, defs.agents["reviewer"].prompt) == ("project", "project body")
    assert defs.agents["scout"].source == "user"
    assert defs.get("REVIEWER") is defs.agents["reviewer"] and defs.get("nope") is None


def test_every_claude_code_field_is_read_and_tool_lists_accept_commas_yaml_lists_and_parentheses(dirs):
    work, home, proj, _ = dirs
    write_agent(proj, "a", extra="tools: Read, Grep, Bash(git status, git diff)\ndisallowedTools: Write\n"
                                  "model: fast\npermissionMode: plan\nmaxTurns: 7\n")
    write_agent(proj, "b", extra="tools:\n  - Read\n  - Glob\n")
    defs = load_agent_defs(work, home)
    a, b = defs.agents["a"], defs.agents["b"]
    assert not defs.errors
    assert a.tools == ("Read", "Grep", "Bash") and a.disallowed_tools == ("Write",)
    assert (a.model, a.permission_mode, a.max_turns) == ("fast", "plan", 7)
    assert b.tools == ("Read", "Glob") and (b.model, b.permission_mode, b.max_turns) == ("", "", None)


def test_unknown_fields_are_ignored_with_a_warning_but_the_agent_still_loads(dirs):
    work, home, proj, _ = dirs
    path = write_agent(proj, "a", extra="mcpServers:\n  x:\n    command: y\nhooks:\n  Stop: []\nskills: foo\n")
    defs = load_agent_defs(work, home)
    assert "a" in defs.agents
    [warning] = defs.errors
    assert str(path) in warning and all(f in warning for f in ("mcpServers", "hooks", "skills"))


def test_missing_name_or_description_bad_names_and_bad_values_are_reported(dirs):
    work, home, proj, _ = dirs
    folder = proj / "agents"
    folder.mkdir()
    (folder / "noname.md").write_text("---\ndescription: d\n---\nbody\n", encoding="utf-8")
    (folder / "nodesc.md").write_text("---\nname: nodesc\n---\nbody\n", encoding="utf-8")
    (folder / "nofront.md").write_text("just text\n", encoding="utf-8")
    write_agent(proj, "general", desc="reserved")
    write_agent(proj, "bad name!", desc="spaces", fname="badname")
    write_agent(proj, "ok", extra="permissionMode: godmode\nmaxTurns: lots\n")
    defs = load_agent_defs(work, home)
    assert defs.names() == ["ok"]                       # 其他的檔案整個略過
    assert (defs.agents["ok"].permission_mode, defs.agents["ok"].max_turns) == ("", None)
    text = "\n".join(defs.errors)
    for needle in ("noname.md", "nodesc.md", "nofront.md", "保留名稱", "badname.md", "permissionMode", "maxTurns"):
        assert needle in text, needle


def test_project_agents_are_skipped_in_an_untrusted_folder_but_user_agents_still_load(dirs):
    work, home, proj, user = dirs
    write_agent(user, "mine")
    write_agent(proj, "theirs")
    defs = load_agent_defs(work, home, trusted=False)
    assert defs.names() == ["mine"]
    assert len(defs.errors) == 1 and "尚未受信任" in defs.errors[0]
    assert load_agent_defs(work, home, trusted=True).names() == ["mine", "theirs"]


def test_a_workdir_that_is_the_home_folder_reads_the_agents_once(tmp_path):
    write_agent(tmp_path / ".penna", "solo")
    defs = load_agent_defs(tmp_path, tmp_path)
    assert defs.names() == ["solo"] and not defs.errors and defs.agents["solo"].source == "user"


def test_no_agents_folder_means_no_agents_and_no_errors(dirs):
    work, home, _, _ = dirs
    defs = load_agent_defs(work, home)
    assert not defs and not defs.errors and defs.listing() == ""
