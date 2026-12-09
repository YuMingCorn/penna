"""Skill 熱載入：對話中途在磁碟上新增、修改、刪除 SKILL.md，不必重開就能用 /<skill>、/skills、補全與 Skill 工具。
home、workdir 都用 tmp_path，不碰真正的家目錄。"""
from __future__ import annotations

import shutil
from pathlib import Path

import pytest
from prompt_toolkit.document import Document

from penna.cli.commands import all_slash_commands, dispatch
from penna.cli.completion import make_completer
from penna.context.project import ProjectContext
from penna.tools.base import ToolContext
from penna.tools.project import skill_tool

from .helpers.commands import make_app, out

pytestmark = pytest.mark.asyncio


def _write_skill(work: Path, desc: str, body: str) -> Path:
    d = work / ".penna" / "skills" / "deploy-check"
    d.mkdir(parents=True, exist_ok=True)
    md = d / "SKILL.md"
    md.write_text(f"---\nname: deploy-check\ndescription: {desc}\n---\n\n{body}", encoding="utf-8")
    return md


@pytest.fixture
def app_and_dirs(tmp_path):
    home, work = (tmp_path / "home").resolve(), (tmp_path / "work").resolve()
    home.mkdir()
    work.mkdir()
    app, console = make_app(work)
    app.agent.use_project(ProjectContext.load(work, home))
    assert app.agent.services.project.skills == {}
    return app, console, work


async def test_new_then_edited_then_deleted_skill_works_without_restart(app_and_dirs):
    app, console, work = app_and_dirs
    md = _write_skill(work, "部署前檢查", "BODY-V1：先跑 smoke test")
    res = await dispatch("/deploy-check prod", app)
    assert "未知指令" not in out(console)
    assert "BODY-V1" in res.run_prompt and "prod" in res.run_prompt

    md.write_text("---\nname: deploy-check\ndescription: 部署前檢查第二版\n---\n\nBODY-V2：再看監控面板，內容變長",
                  encoding="utf-8")
    res = await dispatch("/deploy-check v2", app)
    assert "BODY-V2" in res.run_prompt and "BODY-V1" not in res.run_prompt and "v2" in res.run_prompt
    assert app.agent.services.project.skills["deploy-check"].description == "部署前檢查第二版"

    shutil.rmtree(md.parent)
    res = await dispatch("/deploy-check prod", app)
    assert not res.run_prompt
    assert "未知指令 /deploy-check" in out(console)


async def test_skills_list_and_completion_see_a_new_skill_immediately(app_and_dirs):
    app, console, work = app_and_dirs
    completer = make_completer(lambda: all_slash_commands(app.agent.services.project), work)

    def completions() -> list[str]:
        return [c.text for c in completer.get_completions(Document("/deploy"), None)]

    assert "/deploy-check" not in completions()
    _write_skill(work, "部署前檢查", "BODY")
    await dispatch("/skills", app)
    assert "deploy-check" in out(console)
    cmds = dict(all_slash_commands(app.agent.services.project))
    assert cmds["/deploy-check"] == "[skill] 部署前檢查"
    assert "/deploy-check" in completions()


async def test_skill_tool_loads_a_skill_created_after_the_tool(app_and_dirs):
    app, _, work = app_and_dirs
    tool = skill_tool(app.agent.services.project)
    _write_skill(work, "部署前檢查", "TOOL-BODY")
    ctx = ToolContext(workdir=work, agent_name="lead", jobs=None, agent=app.agent)
    result = await tool.run({"name": "deploy-check"}, ctx)
    assert not result.is_error, result
    assert "TOOL-BODY" in str(result.content)
    assert "deploy-check" in app.agent.services.project.skills
