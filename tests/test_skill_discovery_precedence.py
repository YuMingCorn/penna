"""Multi-source Skill discovery precedence (.penna > .agents > .claude > .gemini > skillPaths)
and coding system prompt rule preferring direct Bash execution over temporary script files."""

from __future__ import annotations

from pathlib import Path

import pytest

from penna.context.project import ProjectContext, SkillSource, render_skills, skill_dirs
from penna.context.prompt import BASE, OFFICE

from .prompt_helpers import build_system_prompt


def _write_skill(root: Path, folder: str, desc: str, body: str = "body", name: str | None = None) -> Path:
    d = root / folder
    d.mkdir(parents=True, exist_ok=True)
    md = d / "SKILL.md"
    md.write_text(f"---\nname: {name or folder}\ndescription: {desc}\n---\n\n{body}\n", encoding="utf-8")
    return md


def _shadow_chain(skill) -> list[tuple[SkillSource, Path]]:
    chain: list[tuple[SkillSource, Path]] = []
    cur = skill
    while cur is not None:
        chain.append((cur.source, cur.path))
        cur = cur.shadows
    return chain


@pytest.fixture
def dirs(tmp_path):
    home = (tmp_path / "home").resolve()
    work = (tmp_path / "work").resolve()
    extra = (tmp_path / "extra-skills").resolve()
    home.mkdir()
    work.mkdir()
    extra.mkdir()
    return home, work, extra


def _all_roots_highest_first(home: Path, work: Path, extra: Path) -> list[tuple[SkillSource, Path]]:
    return [
        ("project", work / ".penna" / "skills"),
        ("personal", home / ".penna" / "skills"),
        ("agents_project", work / ".agents" / "skills"),
        ("agents_personal", home / ".agents" / "skills"),
        ("claude_project", work / ".claude" / "skills"),
        ("claude_personal", home / ".claude" / "skills"),
        ("gemini_project", work / ".gemini" / "skills"),
        ("gemini_personal", home / ".gemini" / "skills"),
        ("extra", extra),
    ]


def test_full_nine_source_precedence_and_shadow_chain(dirs):
    home, work, extra = dirs
    ordered = _all_roots_highest_first(home, work, extra)
    created: list[tuple[SkillSource, Path]] = []
    for src, root in ordered:
        md = _write_skill(root, "deploy", desc=f"desc from {src}", body=f"body from {src}")
        created.append((src, md))

    # Starting with all 9 present, peel off the highest-priority source one by one to verify every rank.
    for idx in range(len(created)):
        project = ProjectContext.load(work, home, skill_paths=[extra])
        winner = project.skills["deploy"]
        expected_src, expected_path = created[idx]
        assert winner.source == expected_src
        assert winner.path == expected_path
        assert winner.description == f"desc from {expected_src}"
        assert winner.body().strip() == f"body from {expected_src}"
        assert _shadow_chain(winner) == created[idx:]
        expected_path.unlink()


def test_distinct_skills_across_all_nine_sources_are_all_discovered_and_labeled(dirs):
    home, work, extra = dirs
    ordered = _all_roots_highest_first(home, work, extra)
    for src, root in ordered:
        _write_skill(root, f"sk-{src}", desc=f"skill in {src}")

    project = ProjectContext.load(work, home, skill_paths=[extra])
    assert set(project.skills) == {f"sk-{src}" for src, _ in ordered}
    for src, _ in ordered:
        sk = project.skills[f"sk-{src}"]
        assert sk.source == src
        assert sk.shadows is None
    rendered = render_skills(project.skills)
    for src, _ in ordered:
        assert f"- sk-{src}: skill in {src}" in rendered


def test_penna_home_env_redirects_personal_penna_while_discovering_external_personal_skills(tmp_path, monkeypatch):
    fake_home = (tmp_path / "userhome").resolve()
    custom_penna = (tmp_path / "custom-penna").resolve()
    work = (tmp_path / "work").resolve()
    fake_home.mkdir()
    custom_penna.mkdir()
    work.mkdir()

    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))
    monkeypatch.setenv("PENNA_HOME", str(custom_penna))

    penna_md = _write_skill(custom_penna / "skills", "shared", desc="from PENNA_HOME")
    claude_md = _write_skill(fake_home / ".claude" / "skills", "shared", desc="from ~/.claude")
    _write_skill(fake_home / ".agents" / "skills", "agents-only", desc="from ~/.agents")
    _write_skill(fake_home / ".gemini" / "skills", "gemini-only", desc="from ~/.gemini")

    project = ProjectContext.load(work)
    assert project.skills["shared"].source == "personal"
    assert project.skills["shared"].path == penna_md
    assert _shadow_chain(project.skills["shared"]) == [
        ("personal", penna_md),
        ("claude_personal", claude_md),
    ]
    assert project.skills["agents-only"].source == "agents_personal"
    assert project.skills["gemini-only"].source == "gemini_personal"


def test_skill_dirs_remains_penna_user_and_project_dirs_only(dirs):
    home, work, _ = dirs
    assert skill_dirs(work, home) == [home / ".penna" / "skills", work / ".penna" / "skills"]


def test_duplicate_root_in_skill_paths_or_home_workdir_does_not_self_shadow(dirs):
    home, work, _ = dirs
    _write_skill(home / ".claude" / "skills", "lint", desc="claude personal lint")
    project = ProjectContext.load(work, home, skill_paths=[home / ".claude" / "skills"])
    assert project.skills["lint"].source == "claude_personal"
    assert project.skills["lint"].shadows is None

    # Running directly inside home dir should not duplicate personal and project roots.
    _write_skill(home / ".penna" / "skills", "home-penna", desc="in home .penna")
    _write_skill(home / ".agents" / "skills", "home-agents", desc="in home .agents")
    at_home = ProjectContext.load(home, home)
    assert at_home.skills["home-penna"].shadows is None
    assert at_home.skills["home-agents"].shadows is None


@pytest.mark.parametrize("scope, dotdir", [
    ("work", ".agents"),
    ("home", ".agents"),
    ("work", ".claude"),
    ("home", ".claude"),
    ("work", ".gemini"),
    ("home", ".gemini"),
])
def test_source_stamp_invalidates_on_changes_in_any_external_skill_root(dirs, scope, dotdir):
    home, work, _ = dirs
    base = work if scope == "work" else home
    project = ProjectContext.load(work, home)
    assert project.is_stale() is False

    md = _write_skill(base / dotdir / "skills", "watch", desc="v1")
    assert project.is_stale() is True
    project = project.reloaded()
    assert project.is_stale() is False
    assert project.skills["watch"].description == "v1"

    md.write_text("---\nname: watch\ndescription: v2 longer description\n---\n\nbody v2\n", encoding="utf-8")
    assert project.is_stale() is True
    project = project.reloaded()
    assert project.is_stale() is False
    assert project.skills["watch"].description == "v2 longer description"

    md.unlink()
    assert project.is_stale() is True
    project = project.reloaded()
    assert "watch" not in project.skills


def test_external_project_skill_usage_records_without_creating_project_penna_dir(dirs):
    home, work, _ = dirs
    _write_skill(work / ".claude" / "skills", "review", desc="code review")
    project = ProjectContext.load(work, home)
    sk = project.skills["review"]
    assert sk.source == "claude_project"
    project.record_skill_use(sk, via="tool")
    assert project.skill_usage("claude_project")["review"].count == 1
    assert not (work / ".penna").exists()


def test_coding_prompt_prefers_direct_bash_over_temp_script_files(tmp_path):
    prompt = build_system_prompt(tmp_path, "default", profile="coding")
    assert prompt.startswith(BASE)
    assert "execute them directly with Bash" in BASE
    assert ".sh" in BASE and ".ps1" in BASE
    assert "unless the user asks for a script file" in BASE
    assert "execute them directly with Bash" in prompt

    office_prompt = build_system_prompt(tmp_path, "default", profile="office")
    assert office_prompt.startswith(OFFICE)
