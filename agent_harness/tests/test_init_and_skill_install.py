"""roadmap C（/init、giga setup）與 A（giga skills add/remove、skillPaths）。"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from agent_harness.cli.app import parse_args
from agent_harness.cli.commands import dispatch, refresh_project
from agent_harness.context import skill_install
from agent_harness.context.config import Config
from agent_harness.context.project import ProjectContext
from agent_harness.context.settings import load_settings
from agent_harness.context.skill_install import SkillInstallError, install_skills, remove_skill

from .test_commands import make_app, out


def _skill_src(root: Path, folder: str, name: str | None = None, desc: str | None = "說明") -> Path:
    d = root / folder
    d.mkdir(parents=True, exist_ok=True)
    head = f"name: {name or folder}\n" + (f"description: {desc}\n" if desc else "")
    (d / "SKILL.md").write_text(f"---\n{head}---\n\n內文 {folder}", encoding="utf-8")
    (d / "notes.txt").write_text("附檔", encoding="utf-8")
    return d


@pytest.fixture
def dirs(tmp_path):
    home, work = (tmp_path / "home").resolve(), (tmp_path / "work").resolve()
    home.mkdir()
    work.mkdir()
    return home, work


def _app(home: Path, work: Path):
    app, console = make_app(work)
    app.cfg = Config.from_env()
    app.ctx.use_project(ProjectContext.load(work, home))
    return app, console


# --- C：giga setup 與 /init ----------------------------------------------------

def test_setup_is_the_new_name_and_init_stays_an_alias():
    assert parse_args(["setup"]).init is True
    assert parse_args(["--init"]).init is True
    assert parse_args([]).init is False


@pytest.mark.asyncio
async def test_init_creates_agents_md_when_missing(dirs):
    home, work = dirs
    app, console = _app(home, work)
    res = await dispatch("/init 用繁體中文", app)
    assert "create" in res.run_prompt and str(work / "AGENTS.md") in res.run_prompt
    assert str(app.cfg.instruction_max_chars) in res.run_prompt and "用繁體中文" in res.run_prompt
    assert "掃描專案後寫出" in out(console)


@pytest.mark.asyncio
async def test_init_asks_before_changing_an_existing_file(dirs):
    home, work = dirs
    (work / "AGENTS.md").write_text("# 舊的", encoding="utf-8")
    app, console = _app(home, work)
    res = await dispatch("/init", app)
    assert "numbered list" in res.run_prompt and "Do not edit the file in this turn" in res.run_prompt
    assert "你確認後才寫入" in out(console)


def test_refresh_project_reloads_only_after_a_source_changes(dirs):
    home, work = dirs
    app, _ = _app(home, work)
    assert refresh_project(app) is False
    (work / "AGENTS.md").write_text("# 規則\n用 uv", encoding="utf-8")
    assert refresh_project(app) is True
    assert any("用 uv" in f.text for f in app.ctx.project.instructions)
    assert refresh_project(app) is False


# --- A：安裝與移除 Skill ---------------------------------------------------------

def test_install_from_local_folder_copies_every_skill_without_git(dirs, tmp_path):
    src = tmp_path / "repo"
    _skill_src(src / "skills", "tdd")
    _skill_src(src / "skills", "domain", name="domain-modeling")
    (src / ".git").mkdir(parents=True)
    _skill_src(src / ".git", "hidden")
    dest = tmp_path / "dest"
    report = install_skills(str(src), dest)
    assert sorted(report.installed) == ["domain-modeling", "tdd"] and report.skipped == []
    assert (dest / "domain-modeling" / "notes.txt").read_text(encoding="utf-8") == "附檔"
    assert not (dest / "hidden").exists()


def test_install_only_named_skills_and_report_skips(tmp_path):
    src = tmp_path / "repo"
    _skill_src(src, "good")
    _skill_src(src, "nodesc", desc=None)
    _skill_src(src, "bad", name="../evil")
    _skill_src(src, "other")
    dest = tmp_path / "dest"
    report = install_skills(str(src), dest, only=["good", "nodesc", "bad", "ghost"])
    assert report.installed == ["good"]
    reasons = dict(report.skipped)
    assert "description" in reasons["nodesc"] and "名稱" in reasons["../evil"] and "沒有這個" in reasons["ghost"]
    assert not (dest / "other").exists()


def test_existing_skill_needs_force(tmp_path):
    src = tmp_path / "repo"
    _skill_src(src, "tdd")
    dest = tmp_path / "dest"
    install_skills(str(src), dest)
    (src / "tdd" / "SKILL.md").write_text("---\nname: tdd\ndescription: 新版\n---\n", encoding="utf-8")
    assert install_skills(str(src), dest).installed == []
    assert install_skills(str(src), dest, force=True).installed == ["tdd"]
    assert "新版" in (dest / "tdd" / "SKILL.md").read_text(encoding="utf-8")


def test_single_skill_folder_and_empty_source(tmp_path):
    one = _skill_src(tmp_path, "solo")
    assert install_skills(str(one), tmp_path / "dest").installed == ["solo"]
    (tmp_path / "empty").mkdir()
    with pytest.raises(SkillInstallError, match="沒有任何 SKILL.md"):
        install_skills(str(tmp_path / "empty"), tmp_path / "dest")


@pytest.mark.skipif(shutil.which("git") is None, reason="需要 git")
def test_install_from_git_url(tmp_path):
    src = tmp_path / "remote"
    _skill_src(src, "tdd")
    for cmd in (["init", "-q"], ["add", "."], ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "x"]):
        subprocess.run(["git", *cmd], cwd=src, check=True, capture_output=True)
    report = install_skills(src.as_uri(), tmp_path / "dest")
    assert report.installed == ["tdd"] and not (tmp_path / "dest" / "tdd" / ".git").exists()


def test_github_shorthand_and_clone_failure(tmp_path, monkeypatch):
    seen = []

    def fake_run(args, **kw):
        seen.append(args[-2])
        return subprocess.CompletedProcess(args, 128, "", "fatal: repository not found")

    monkeypatch.setattr(skill_install.subprocess, "run", fake_run)
    with pytest.raises(SkillInstallError, match="repository not found"):
        install_skills("mattpocock/skills", tmp_path / "dest")
    assert seen == ["https://github.com/mattpocock/skills"]


def test_remove_skill(tmp_path):
    _skill_src(tmp_path / "dest", "tdd")
    assert remove_skill("tdd", tmp_path / "dest") is True and not (tmp_path / "dest" / "tdd").exists()
    assert remove_skill("tdd", tmp_path / "dest") is False
    with pytest.raises(SkillInstallError):
        remove_skill("..", tmp_path / "dest")


@pytest.mark.asyncio
async def test_skills_add_and_remove_commands_reload_the_project(dirs, tmp_path):
    home, work = dirs
    src = tmp_path / "my repo"   # 路徑含空白：要用引號
    _skill_src(src, "tdd")
    app, console = _app(home, work)
    res = await dispatch(f'/skills add "{src}" --scope user', app)
    assert not res.error and "已安裝 tdd" in out(console)
    assert (home / ".agent" / "skills" / "tdd" / "SKILL.md").is_file()
    assert app.ctx.project.skills["tdd"].source == "personal"
    assert (await dispatch(f'/skills add "{src}" --scope user', app)).error   # 已存在、沒加 --force
    assert not (await dispatch(f'/skills add "{src}" --scope user --force', app)).error
    res = await dispatch("/skills remove tdd --scope user", app)
    assert not res.error and "tdd" not in app.ctx.project.skills
    assert (await dispatch("/skills remove tdd --scope user", app)).error
    assert (await dispatch("/skills add", app)).error
    assert (await dispatch(f'/skills add "{src}" --scope=local', app)).error
    assert (await dispatch(f"/skills add {tmp_path / 'missing-dir-xyz'}", app)).error


def test_skill_paths_setting_adds_lowest_priority_folders(dirs):
    home, work = dirs
    (work / ".agent").mkdir()
    (work / ".agent" / "settings.json").write_text(json.dumps({"skillPaths": ["vendor/skills", str(home / "x")]}),
                                                   encoding="utf-8")
    _skill_src(work / "vendor" / "skills", "shared")
    _skill_src(work / "vendor" / "skills", "mine", desc="外部版本")
    _skill_src(work / ".agent" / "skills", "mine", desc="專案版本")
    settings = load_settings(work, home=home)
    assert settings.skill_paths == [work / "vendor" / "skills", home / "x"]
    project = ProjectContext.load(work, home, skill_paths=settings.skill_paths)
    assert project.skills["shared"].source == "extra"
    assert project.skills["mine"].description == "專案版本" and project.skills["mine"].shadows.source == "extra"
    assert project.reloaded().skills.keys() == project.skills.keys()


def test_skill_paths_must_be_a_list(dirs):
    home, work = dirs
    (work / ".agent").mkdir()
    (work / ".agent" / "settings.json").write_text(json.dumps({"skillPaths": "vendor"}), encoding="utf-8")
    assert any("skillPaths" in e for e in load_settings(work, home=home).errors)


def test_force_reinstall_from_the_install_folder_keeps_the_skill(tmp_path):
    dest = tmp_path / "dest"
    installed = _skill_src(dest, "foo")
    report = install_skills(str(installed), dest, force=True)
    assert report.installed == [] and "已安裝的位置" in dict(report.skipped)["foo"]
    assert (installed / "SKILL.md").is_file()


def test_failed_copy_keeps_the_old_version(tmp_path, monkeypatch):
    src, dest = tmp_path / "repo", tmp_path / "dest"
    _skill_src(src, "tdd")
    install_skills(str(src), dest)

    def boom(*a, **kw):
        raise OSError("disk full")

    monkeypatch.setattr(skill_install.shutil, "copytree", boom)
    with pytest.raises(OSError):
        install_skills(str(src), dest, force=True)
    assert (dest / "tdd" / "SKILL.md").is_file()


def test_symlinks_and_staging_folders_are_not_installed_or_loaded(tmp_path):
    src, dest = tmp_path / "repo", tmp_path / "dest"
    skill = _skill_src(src, "tdd")
    secret = tmp_path / "secret.txt"
    secret.write_text("key", encoding="utf-8")
    try:
        (skill / "leak.txt").symlink_to(secret)
    except OSError:
        pytest.skip("這台機器不能建立 symlink")
    install_skills(str(src), dest)
    assert not (dest / "tdd" / "leak.txt").exists() and (dest / "tdd" / "notes.txt").is_file()


def test_leftover_staging_folder_is_not_a_skill(dirs):
    home, work = dirs
    _skill_src(work / ".agent" / "skills", ".tdd.installing", name="tdd")
    assert "tdd" not in ProjectContext.load(work, home).skills


def test_git_source_cannot_be_read_as_an_option(tmp_path, monkeypatch):
    seen = []

    def fake_run(args, **kw):
        seen.append(args)
        return subprocess.CompletedProcess(args, 128, "", "fatal")

    monkeypatch.setattr(skill_install.subprocess, "run", fake_run)
    with pytest.raises(SkillInstallError):
        install_skills("--upload-pack=touch x", tmp_path / "dest")
    assert seen[0][seen[0].index("--upload-pack=touch x") - 1] == "--"


def _link_dir(link: Path, target: Path) -> None:
    """Windows 用 junction（不需要系統管理員），其他系統用 symlink。"""
    import os

    if os.name == "nt":
        import _winapi

        _winapi.CreateJunction(str(target), str(link))
    else:
        link.symlink_to(target, target_is_directory=True)


def test_force_reinstall_over_read_only_files_and_leftovers(tmp_path):
    import os
    import stat

    src, dest = tmp_path / "repo", tmp_path / "dest"
    _skill_src(src, "tdd")
    install_skills(str(src), dest)
    ro = dest / "tdd" / "ro.txt"
    ro.write_text("x", encoding="utf-8")
    os.chmod(ro, stat.S_IREAD)
    (dest / ".tdd.installing").write_text("被別的程式留下的檔案", encoding="utf-8")
    (src / "tdd" / "SKILL.md").write_text("---\nname: tdd\ndescription: v2\n---\nv2", encoding="utf-8")
    for _ in range(2):   # 重試也要成功，不會卡在殘留物上
        assert install_skills(str(src), dest, force=True).installed == ["tdd"]
    assert "v2" in (dest / "tdd" / "SKILL.md").read_text(encoding="utf-8")
    assert sorted(p.name for p in dest.iterdir()) == ["tdd"]


def test_linked_skill_folder_is_replaced_or_removed_without_touching_its_target(tmp_path):
    src, dest, real = tmp_path / "repo", tmp_path / "dest", tmp_path / "real"
    _skill_src(src, "tdd")
    _skill_src(tmp_path, "real", name="tdd")
    dest.mkdir()
    _link_dir(dest / "tdd", real)
    assert install_skills(str(src), dest, force=True).installed == ["tdd"]
    assert (real / "SKILL.md").is_file() and not (dest / ".tdd.old").exists()

    (dest / "tdd").rename(dest / "copy")
    _link_dir(dest / "tdd", real)
    assert remove_skill("tdd", dest) is True
    assert not (dest / "tdd").exists() and (real / "SKILL.md").is_file()


def test_install_folder_inside_the_skill_is_refused(tmp_path):
    root = _skill_src(tmp_path, "proj", name="proj")
    report = install_skills(str(root), root / ".agent" / "skills")
    assert report.installed == [] and "裡面" in dict(report.skipped)["proj"]
