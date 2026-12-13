"""Lines removed from the system prompt and tool descriptions rely on these carriers reaching the model."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from penna.context.memory import INDEX_TRUNCATED, memory_prompt_section
from penna.context.project import ProjectContext
from penna.runtime import events as ev
from penna.runtime.loop import query
from penna.task.store import TaskStore
from penna.runtime.subagent import EXCLUDED_TOOLS
from penna.tools import default_tools

from .agent_factory import make_agent, scoped_engine
from .fake import FakeModel, call, text
from .memory_helpers import store_at
from penna.config.defaults import int_constant

INDEX_MAX_LINES = int_constant("MEMORY_INDEX_MAX_LINES")


pytestmark = pytest.mark.asyncio


async def no_answer(*_args, **_kwargs):
    return None


def coding_agent(work: Path, model=None, **kw):
    agent = make_agent(work, model or FakeModel(), registry=default_tools(), ask_user=no_answer, **kw)
    agent.use_tasks(TaskStore.for_workdir(work))
    agent.enable_subagents()
    return agent


def sent(agent) -> dict[str, dict]:
    return {s["function"]["name"]: s["function"]
            for s in agent.scope.tools.schemas(include_deferred=False, hide=agent.hides_tool)}


async def test_edit_and_bash_descriptions_carry_the_read_first_and_background_rules(tmp_path):
    tools = sent(coding_agent(tmp_path))
    assert "Read the file first." in tools["Edit"]["description"]
    assert "run_in_background=true for long-running commands" in tools["Bash"]["description"]
    assert tools["Bash"]["parameters"]["properties"]["run_in_background"]["type"] == "boolean"


async def test_office_tool_descriptions_carry_the_file_format_rules(tmp_path):
    reg = default_tools()
    reg.activate(["WriteSpreadsheet", "UpdateSpreadsheet", "WriteDocument"])
    tools = sent(make_agent(tmp_path, FakeModel(), registry=reg))
    assert "Excel (.xlsx), Word (.docx), PowerPoint (.pptx) or PDF" in tools["Read"]["description"]
    assert "column letters" in tools["Read"]["description"]
    update = tools["UpdateSpreadsheet"]["description"]
    assert "add a total row" in update and "never edit .xlsx files with scripts" in update
    assert "Formatting, formulas, charts" in update and "the source is never changed" in update
    write = tools["WriteSpreadsheet"]["description"]
    assert "JSON numbers" in write and '"YYYY-MM-DD"' in write
    assert "always do this for text copied from files, e-mails or web pages" in write
    assert "(memo, letter, report, meeting notes)" in tools["WriteDocument"]["description"]


async def test_office_guidelines_live_in_bundled_skill_rather_than_hardcoded_profile(tmp_path):
    from penna.context.project import discover_skills
    skills, _ = discover_skills(tmp_path, include_bundled=True)
    assert "office-documents" in skills
    assert "AggregateCells" in skills["office-documents"].body()


async def test_starting_a_background_command_says_the_model_will_be_notified(tmp_path):
    model = FakeModel(call("Bash", {"command": "echo carrier", "run_in_background": True}), text("ok"))
    agent = coding_agent(tmp_path, model, permissions=scoped_engine(tmp_path, allow=["Bash(echo:*)"]))
    events = [e async for e in query("x", agent)]
    started = next(e for e in events if isinstance(e, ev.ToolResult))
    assert not started.is_error and "You will be notified when it finishes" in started.content
    await asyncio.wait_for(agent.services.jobs.jobs["bg_1"].task, 30)
    await agent.services.jobs.shutdown()


async def test_the_skill_tool_is_sent_wherever_the_skill_list_is(tmp_path):
    home, work = tmp_path / "home", tmp_path / "work"
    skill = work / ".penna" / "skills" / "demo" / "SKILL.md"
    skill.parent.mkdir(parents=True)
    home.mkdir()
    skill.write_text("---\nname: demo\ndescription: demo skill\n---\n\nbody", encoding="utf-8")
    lead = coding_agent(work)
    lead.use_project(ProjectContext.load(work, home))
    child = lead.spawn_child("helper", exclude_tools=EXCLUDED_TOOLS)
    for agent in (lead, child):
        assert "<available-skills>\n- demo: demo skill\n</available-skills>" in agent.system_prompt()
        skill_fn = sent(agent)["Skill"]
        assert "Call this before doing a task that a skill covers" in skill_fn["description"]
        assert skill_fn["parameters"]["required"] == ["name"]


async def test_ask_user_schema_carries_the_question_shape(tmp_path):
    question = sent(coding_agent(tmp_path))["AskUser"]["parameters"]["properties"]["questions"]["items"]
    assert question["required"] == ["header", "question"]
    assert "at most 12 characters" in question["properties"]["header"]["description"]
    assert "several options can be picked" in question["properties"]["multi_select"]["description"]
    option = question["properties"]["options"]["items"]
    assert option["required"] == ["label"] and "One line" in option["properties"]["description"]["description"]


async def test_task_update_schema_names_every_field(tmp_path):
    params = sent(coding_agent(tmp_path))["TaskUpdate"]["parameters"]["properties"]
    assert params["status"]["enum"] == ["pending", "in_progress", "completed", "blocked", "cancelled",
                                        "needs_attention", "deleted"]
    assert {"owner", "subject", "description", "result", "addBlockedBy", "removeBlockedBy"} <= params.keys()


async def test_agent_background_parameter_says_the_report_arrives_later(tmp_path):
    background = sent(coding_agent(tmp_path))["Agent"]["parameters"]["properties"]["background"]
    assert background["type"] == "boolean" and "later turn" in background["description"]


async def test_a_cut_memory_index_tells_the_model_how_to_shorten_it(tmp_path):
    store = store_at(tmp_path / "memory")
    store.root.mkdir(parents=True)
    (store.root / "MEMORY.md").write_text("\n".join(f"- [m{i}](m{i}.md) — x" for i in range(INDEX_MAX_LINES + 1)),
                                          encoding="utf-8")
    section = memory_prompt_section([store])
    assert INDEX_TRUNCATED in section and "delete memory files" in INDEX_TRUNCATED


async def test_file_tools_appear_before_bash_in_default_tool_schemas():
    from penna.tools.files import file_tools

    names = [s["function"]["name"] for s in default_tools().schemas(include_deferred=False)]
    bash_idx = names.index("Bash")
    for tool_name in [t.name for t in file_tools()]:
        assert tool_name in names
        assert names.index(tool_name) < bash_idx
    for name in ("Read", "Glob", "Grep"):
        assert names.index(name) < bash_idx


async def test_bash_description_directs_file_exploration_to_dedicated_tools(tmp_path):
    desc = sent(coding_agent(tmp_path))["Bash"]["description"]
    assert "run_in_background=true for long-running commands" in desc
    assert "Do NOT use Bash" in desc
    for cmd in ("grep", "rg", "find", "cat", "head", "tail", "sed -n", "ls",
                "Select-String", "Get-ChildItem", "Get-Content"):
        assert cmd in desc
    for tool in ("Grep", "Glob", "Read"):
        assert tool in desc
    assert "parallel" in desc
    for allowed in ("git", "tests", "builds", "scripts", "pipelines"):
        assert allowed in desc


async def test_base_and_powershell_guidance_avoid_shell_file_exploration():
    from penna.context.prompt import BASE, shell_guidance
    from penna.tools.shell import Shell

    for phrase in ("Read", "Glob", "Grep", "instead of Bash", "parallel"):
        assert phrase in BASE

    for sh in (Shell("powershell", r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe"),
               Shell("powershell", "pwsh.exe")):
        guide = shell_guidance(sh)
        for forbidden in ("Get-ChildItem", "Get-Content", "Select-String"):
            assert forbidden not in guide
        for kept in ("Remove-Item -Recurse -Force", "New-Item -ItemType Directory -Force",
                     "Copy-Item / Move-Item", "$env:NAME", "heredocs"):
            assert kept in guide
