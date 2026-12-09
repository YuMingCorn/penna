"""/skills 與 /skills <名稱> 在家目錄不明時不能當掉：project.home=None、設了 PENNA_HOME、
Skill 沒有路徑、Path.home() 丟 RuntimeError。權限引擎遇到同樣情況也不能崩潰。"""
from __future__ import annotations

from pathlib import Path

import pytest

from penna.cli import commands as cli_commands
from penna.cli.commands import SKILL_PATH_MISSING, SKILL_PATH_UNKNOWN, _short, _skill_path, dispatch
from penna.context.project import ProjectContext, Skill, guard_root, safe_resolve, user_home
from penna.permission.engine import _user_config_dir_or_none

from .helpers.commands import make_app, out, squash

def _skill(root: Path, folder: str, body: str = "skill body line") -> Path:
    d = root / ".penna" / "skills" / folder
    d.mkdir(parents=True, exist_ok=True)
    md = d / "SKILL.md"
    md.write_text(f"---\nname: {folder}\ndescription: does {folder}\n---\n\n{body}\n", encoding="utf-8")
    return md


def _no_home(*_a, **_k):
    raise RuntimeError("Could not determine home directory.")


@pytest.fixture
def work(tmp_path):
    w = (tmp_path / "work").resolve()
    w.mkdir()
    return w


async def _app(work: Path, home: Path | None):
    app, console = make_app(work)
    app.agent.use_project(ProjectContext.load(work, home))
    return app, console


@pytest.mark.asyncio
async def test_skill_detail_with_project_home_none(work, monkeypatch, tmp_path):
    monkeypatch.setenv("PENNA_HOME", str(tmp_path / "penna-home"))
    _skill(work, "alpha")
    app, console = await _app(work, None)
    assert app.agent.services.project.home is None
    result = await dispatch("/skills alpha", app)
    text = squash(out(console))
    assert not getattr(result, "error", False)
    assert "Skill：alpha" in text and "skillbodyline" in text
    assert squash(str(Path(".penna") / "skills" / "alpha" / "SKILL.md")) in text   # 專案內：相對路徑


@pytest.mark.asyncio
async def test_skill_list_with_penna_home_set_and_personal_skill(work, monkeypatch, tmp_path):
    penna_home = (tmp_path / "ph").resolve()
    monkeypatch.setenv("PENNA_HOME", str(penna_home))
    d = penna_home / "skills" / "beta"
    d.mkdir(parents=True)
    (d / "SKILL.md").write_text("---\nname: beta\ndescription: personal beta\n---\n\nbeta body\n", encoding="utf-8")
    app, console = await _app(work, None)
    assert "beta" in app.agent.services.project.skills
    await dispatch("/skills", app)
    await dispatch("/skills beta", app)
    text = squash(out(console))
    assert "Skill：beta" in text and "betabody" in text


@pytest.mark.asyncio
async def test_skill_detail_when_path_home_raises(work, monkeypatch, tmp_path):
    monkeypatch.setenv("PENNA_HOME", str(tmp_path / "penna-home"))
    _skill(work, "gamma")
    app, console = await _app(work, None)
    monkeypatch.setattr(Path, "home", classmethod(_no_home))
    assert user_home() is None
    await dispatch("/skills", app)
    result = await dispatch("/skills gamma", app)
    assert not getattr(result, "error", False)
    assert "Skill：gamma" in squash(out(console))


@pytest.mark.asyncio
async def test_skill_detail_when_skill_path_is_none(work, monkeypatch, tmp_path):
    monkeypatch.setenv("PENNA_HOME", str(tmp_path / "penna-home"))
    _skill(work, "delta")
    app, console = await _app(work, None)
    project = app.agent.services.project
    project.skills["delta"] = Skill(name="delta", description="no path", path=None)  # type: ignore[arg-type]
    await dispatch("/skills", app)
    await dispatch("/skills delta", app)
    text = squash(out(console))
    assert "Skill：delta" in text and squash(SKILL_PATH_MISSING) in text


@pytest.mark.asyncio
async def test_skills_remove_with_unresolved_dest_matches_folder(work, monkeypatch, tmp_path):
    monkeypatch.setenv("PENNA_HOME", str(tmp_path / "penna-home"))
    _skill(work, "folder-name")
    app, console = await _app(work, None)
    result = await dispatch("/skills remove folder-name", app)
    assert not getattr(result, "error", False), out(console)
    assert not (work / ".penna" / "skills" / "folder-name").exists()


@pytest.mark.asyncio
async def test_skills_remove_with_path_none_falls_back_to_given_name(work, monkeypatch, tmp_path):
    monkeypatch.setenv("PENNA_HOME", str(tmp_path / "penna-home"))
    _skill(work, "eps")
    app, console = await _app(work, None)
    app.agent.services.project.skills["eps"] = Skill(name="eps", description="x", path=None)  # type: ignore[arg-type]
    result = await dispatch("/skills remove eps", app)
    assert not getattr(result, "error", False), out(console)
    assert not (work / ".penna" / "skills" / "eps").exists()


def test_skill_path_never_raises():
    class P:
        workdir = Path.cwd()
        home = None

    assert _skill_path(None, P()) == SKILL_PATH_UNKNOWN
    assert _skill_path("", P()) == SKILL_PATH_UNKNOWN
    assert _skill_path("   ", P()) == SKILL_PATH_UNKNOWN
    inside = Path.cwd() / "x" / "SKILL.md"
    assert _skill_path(inside, P()) == str(Path("x") / "SKILL.md")


def test_skill_path_shortens_home_with_tilde_when_project_home_none(tmp_path, monkeypatch):
    fake_home = (tmp_path / "h").resolve()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))

    class P:
        workdir = (tmp_path / "w").resolve()
        home = None

    target = fake_home / ".penna" / "skills" / "s" / "SKILL.md"
    assert _skill_path(target, P()) == str(Path("~") / ".penna" / "skills" / "s" / "SKILL.md")


def test_skill_path_and_short_when_path_home_raises(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", classmethod(_no_home))

    class P:
        workdir = (tmp_path / "w").resolve()
        home = None

    elsewhere = (tmp_path / "other" / "SKILL.md").resolve()
    assert _skill_path(elsewhere, P()) == str(elsewhere)
    assert _short(elsewhere, P.workdir)    # 不丟 RuntimeError


def test_project_load_resolves_home(tmp_path):
    work = (tmp_path / "w").resolve()
    work.mkdir()
    (tmp_path / "h").mkdir()
    relative_home = Path(tmp_path / "h" / ".." / "h")
    ctx = ProjectContext.load(work, relative_home)
    assert ctx.home == (tmp_path / "h").resolve()


def test_guard_root_and_permission_helpers_survive_missing_home(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", classmethod(_no_home))
    monkeypatch.delenv("PENNA_HOME", raising=False)
    assert guard_root(tmp_path) is not None
    assert _user_config_dir_or_none() is None
    assert safe_resolve(None) is None and safe_resolve("") is None


def test_permission_engine_checks_survive_missing_home(tmp_path, monkeypatch):
    from penna.permission.engine import READ_PROBE
    from penna.tools.base import Tool

    from .agent_factory import scoped_engine

    work = tmp_path.resolve()
    engine = scoped_engine(work, "acceptEdits", deny=["Read(~/secret/**)"])
    edit = Tool("Edit", "", {}, run=None, kind="edit", path_arg="file_path")
    monkeypatch.setattr(Path, "home", classmethod(_no_home))
    monkeypatch.delenv("PENNA_HOME", raising=False)
    assert engine.check(READ_PROBE, {"file_path": str(work / "a.txt")}) is not None
    assert engine.check(edit, {"file_path": str(work / "a.txt")}).verdict == "allow"
    assert engine.check(edit, {"file_path": str(work / ".git" / "config")}).verdict != "allow"


def test_module_exports_constants():
    assert cli_commands.SKILL_PATH_MISSING == "（找不到 skill 路徑）"
