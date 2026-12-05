"""Skill frontmatter 的 platforms（適用平台）與 requires-tools（所需的 penna 工具）：條件不符就不列入 Skill 清單。
沒有這兩個欄位的 Skill，清單文字逐字不變。home、workdir 都用 tmp_path。"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

from penna.cli.commands import dispatch
from penna.context.project import ProjectContext, render_skills

from .interrupt_helpers import gated_tool
from .test_commands import make_app

pytestmark = pytest.mark.asyncio

OTHER = {"windows": "macos, linux", "macos": "windows, linux", "linux": "windows, macos"}


def current_platform() -> str:
    if sys.platform.startswith(("win", "cygwin")):
        return "windows"
    return "macos" if sys.platform == "darwin" else "linux"


def _skill(root: Path, folder: str, desc: str, extra: str = "", body: str = "內文", name: str | None = None) -> Path:
    d = root / ".agent" / "skills" / folder
    d.mkdir(parents=True, exist_ok=True)
    md = d / "SKILL.md"
    md.write_text(f"---\nname: {name or folder}\ndescription: {desc}\n{extra}---\n\n{body}", encoding="utf-8")
    return md


@pytest.fixture
def dirs(tmp_path):
    home, work = (tmp_path / "home").resolve(), (tmp_path / "work").resolve()
    home.mkdir()
    work.mkdir()
    return home, work


def _app_for(home: Path, work: Path):
    app, console = make_app(work)
    app.agent.use_project(ProjectContext.load(work, home))
    return app, console


def _listed(prompt: str) -> set[str]:
    start = prompt.find("<available-skills>")
    if start < 0:
        return set()
    block = prompt[start:prompt.index("</available-skills>", start)]
    return {ln[2:].split(":", 1)[0] for ln in block.splitlines() if ln.startswith("- ")}


async def test_skill_for_another_platform_is_left_out_of_the_index(dirs):
    home, work = dirs
    here = current_platform()
    _skill(work, "plain", "沒有條件")
    _skill(work, "here", "本平台可用", f"platforms: {here}\n")
    _skill(work, "elsewhere", "只給其他平台", f"platforms: {OTHER[here]}\n")
    app, _ = _app_for(home, work)
    assert _listed(app.agent.system_prompt()) == {"plain", "here"}
    labels = dict(app.agent.services.project.section_texts())
    assert "Skill 清單（2 個）" in labels


@pytest.mark.parametrize("value", ["[Windows, LINUX]", "win32 linux", "'windows'", "\n  - windows\n  - linux",
                                   "\n- windows\n- linux"])
async def test_platform_list_forms_and_aliases(dirs, value):
    home, work = dirs
    _skill(work, "w", "列表寫法", f"platforms: {value}\n")
    project = ProjectContext.load(work, home)
    assert _listed(render_skills(project.skills, platform="windows")) == {"w"}
    assert _listed(render_skills(project.skills, platform="macos")) == set()


async def test_posix_matches_linux_and_macos_but_not_windows(dirs):
    home, work = dirs
    _skill(work, "p", "POSIX 才能用", "platforms: posix\n")
    project = ProjectContext.load(work, home)
    assert _listed(render_skills(project.skills, platform="linux")) == {"p"}
    assert _listed(render_skills(project.skills, platform="macos")) == {"p"}
    assert _listed(render_skills(project.skills, platform="windows")) == set()


async def test_unknown_platform_name_is_reported_and_the_skill_is_not_listed(dirs):
    home, work = dirs
    _skill(work, "odd", "平台名稱打錯", "platforms: windoze\n")
    project = ProjectContext.load(work, home)
    assert any("windoze" in e for e in project.errors)
    assert _listed(render_skills(project.skills, platform="windows")) == set()


async def test_skill_needing_a_tool_appears_once_the_tool_is_registered(dirs):
    home, work = dirs
    _skill(work, "browse", "要用瀏覽器", "requires-tools: [Browser]\n")
    _skill(work, "shell", "要用 Bash", "requires-tools: bash\n")   # 工具名稱不分大小寫
    app, _ = _app_for(home, work)
    assert "Bash" in app.agent.scope.tools.names()
    assert _listed(app.agent.system_prompt()) == {"shell"}
    app.agent.scope.tools.add(gated_tool("Browser"))   # 例如 MCP 伺服器之後才啟動
    assert _listed(app.agent.system_prompt()) == {"browse", "shell"}


async def test_unindented_block_list_of_required_tools(dirs):
    home, work = dirs
    _skill(work, "x", "不縮排的區塊清單", "requires-tools:\n- Bash\n- NoSuchTool\nlicense: MIT\n")
    project = ProjectContext.load(work, home)
    assert project.skills["x"].requires_tools == ("Bash", "NoSuchTool")
    app, _ = _app_for(home, work)
    assert _listed(app.agent.system_prompt()) == set()


async def test_underscore_spelling_of_requires_tools_is_accepted(dirs):
    home, work = dirs
    _skill(work, "x", "底線寫法", "requires_tools: NoSuchTool\n")
    app, _ = _app_for(home, work)
    assert _listed(app.agent.system_prompt()) == set()


async def test_project_still_overrides_personal_even_when_the_project_skill_is_not_listed(dirs):
    home, work = dirs
    here = current_platform()
    _skill(home, "deploy", "個人版，任何平台")
    _skill(work, "deploy", "專案版，只給其他平台", f"platforms: {OTHER[here]}\n")
    app, _ = _app_for(home, work)
    assert app.agent.services.project.skills["deploy"].source == "project"
    assert _listed(app.agent.system_prompt()) == set()


async def test_user_can_still_load_an_unlisted_skill_by_name(dirs):
    home, work = dirs
    here = current_platform()
    _skill(work, "deploy", "只給其他平台", f"platforms: {OTHER[here]}\n", body="DEPLOY-BODY")
    app, _ = _app_for(home, work)
    res = await dispatch("/deploy", app)
    assert "DEPLOY-BODY" in res.run_prompt


async def test_index_without_the_new_keys_is_unchanged(dirs):
    home, work = dirs
    _skill(work, "a", "甲")
    _skill(work, "b", "乙", "platforms: windows, macos, linux\nrequires-tools: Read\n")
    project = ProjectContext.load(work, home)
    expected = ("<available-skills>\n"
                "需要時用 Skill 工具載入全文（參數 name）；先載入再照著做，不要憑描述猜內容。\n"
                "- a: 甲\n- b: 乙\n"
                "</available-skills>")
    assert render_skills(project.skills) == expected
    assert render_skills(project.skills, platform="linux", tool_names=["Read", "Bash"]) == expected
