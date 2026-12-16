from __future__ import annotations

from pathlib import Path

from penna.context.project import (
    BUNDLED_SKILL_SOURCE,
    PLUGIN_SKILL_SOURCE,
    Skill,
    bundled_skills_dir,
    discover_skills,
    render_skills,
)
from penna.context.prompt import static_system_blocks


def test_bundled_skill_creator_not_evicted_by_plugin_skills(tmp_path: Path) -> None:
    skills: dict[str, Skill] = {}
    for i in range(60):
        name = f"pack:skill-{i:02d}"
        skills[name] = Skill(
            name=name,
            description=f"Plugin skill number {i} with a long enough description to saturate the catalog budget quickly.",
            path=tmp_path / f"p{i}" / "SKILL.md",
            source=PLUGIN_SKILL_SOURCE,
        )
    skills["skill-creator"] = Skill(
        name="skill-creator",
        description="Create, trim, and trigger-eval Penna skills with three-tier progressive disclosure.",
        path=bundled_skills_dir() / "skill-creator" / "SKILL.md",
        source=BUNDLED_SKILL_SOURCE,
    )

    rendered = render_skills(skills, max_chars=1_200)
    assert "- skill-creator:" in rendered
    assert "more skills omitted by context budget" in rendered


def test_project_skill_still_shadows_bundled_skill_creator(tmp_path: Path) -> None:
    custom = tmp_path / ".penna" / "skills" / "skill-creator" / "SKILL.md"
    custom.parent.mkdir(parents=True)
    custom.write_text("---\nname: skill-creator\ndescription: Custom project override.\n---\nBody\n", encoding="utf-8")

    skills, errors = discover_skills(tmp_path, home=tmp_path / "home", include_bundled=True, include_plugins=False)
    assert not errors
    assert skills["skill-creator"].source == "project"
    assert skills["skill-creator"].description == "Custom project override."


def test_system_prompt_declares_penna_skill_directory_and_avoids_claude(tmp_path: Path) -> None:
    for lean in (False, True):
        blocks = static_system_blocks(tmp_path, lean=lean)
        prompt = "\n".join(b.text for b in blocks)
        assert ".penna/skills/<name>/SKILL.md" in prompt
        assert "~/.penna/skills/<name>/SKILL.md" in prompt
        assert ".claude/" in prompt


def test_bundled_skill_creator_rules_specify_penna_dir() -> None:
    md = bundled_skills_dir() / "skill-creator" / "SKILL.md"
    text = md.read_text(encoding="utf-8")
    assert len(text.splitlines()) <= 500
    assert ".penna/skills/<name>/SKILL.md" in text
    assert ".claude/" in text
