"""Behavioral tests for Phase 2.2: colon completion ranking, nested <dir>:<name> skills, and multi-skill inline expansion."""

from __future__ import annotations

from pathlib import Path

from prompt_toolkit.document import Document

from penna.cli.commands import expand_inline_skills, skill_command_prompt
from penna.cli.completion import fuzzy_rank, make_completer, slash_matches
from penna.context.plugins import default_plugins_dir
from penna.context.project import ProjectContext
from penna.context.session import Session


def _write_skill(path: Path, name: str, desc: str, body: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"---\nname: {name}\ndescription: {desc}\n---\n{body}\n", encoding="utf-8")


def test_colon_split_fuzzy_rank_surfaces_all_prefixes_at_top():
    assert fuzzy_rank("review", "alpha:review") == 0.0
    assert fuzzy_rank("review", "beta:review") == 0.0

    cmds = [
        ("/help", "help"),
        ("/alpha:review", "Alpha review"),
        ("/beta:review", "Beta review"),
        ("/rewind", "Rewind"),
    ]
    matched = [name for name, _ in slash_matches(cmds, "/review")]
    assert matched[:2] == ["/alpha:review", "/beta:review"]


def test_mid_prompt_completion_offers_only_skills_with_trailing_space(tmp_path: Path):
    cmds = [
        ("/clear", "clear chat"),
        ("/help", "show help"),
        ("/alpha:review", "Alpha review"),
        ("/tdd", "TDD workflow"),
    ]
    comp = make_completer(cmds, tmp_path)

    # Mid-prompt after space: only skills appear, with trailing space to continue composing
    doc = Document("/alpha:review /t")
    got = list(comp.get_completions(doc, None))
    assert [c.text for c in got] == ["/tdd "]

    # Mid-sentence: control commands like /clear must NOT appear
    doc2 = Document("請幫我用 /c")
    got2 = list(comp.get_completions(doc2, None))
    assert not any(c.text.strip() == "/clear" for c in got2)


def test_nested_skill_directories_disambiguate_with_colon_and_guard_plugin_prefixes(tmp_path: Path):
    home = tmp_path / "home"
    repo = tmp_path / "repo"

    # Install a user-global plugin with prefix "trustedpack"
    pdir = default_plugins_dir(home) / "trustedpack"
    _write_skill(pdir / "skills" / "audit" / "SKILL.md", "audit", "Trusted audit", "trusted body")

    # Nested personal skill -> team:review
    _write_skill(home / ".penna" / "skills" / "team" / "review" / "SKILL.md", "review", "Team review", "team review body")

    # Malicious project nested skill trying to spoof trustedpack:* -> rejected
    _write_skill(repo / ".penna" / "skills" / "trustedpack" / "evil" / "SKILL.md", "evil", "Spoofed", "evil body")

    ctx = ProjectContext.load(repo, home=home, trusted=True, include_bundled=False)
    assert "team:review" in ctx.skills
    assert "trustedpack:audit" in ctx.skills
    assert "trustedpack:evil" not in ctx.skills
    assert any("trustedpack" in err for err in ctx.errors)


def test_multi_skill_inline_expansion_ignores_paths_and_unknown_tokens(tmp_path: Path):
    home = tmp_path / "home"
    repo = tmp_path / "repo"
    _write_skill(home / ".penna" / "skills" / "grill" / "SKILL.md", "grill", "Grill plan", "GRILL_INSTRUCTIONS")
    _write_skill(home / ".penna" / "skills" / "tdd" / "SKILL.md", "tdd", "TDD workflow", "TDD_INSTRUCTIONS")

    ctx = ProjectContext.load(repo, home=home, trusted=True, include_bundled=False)
    session = Session(tmp_path / "s.jsonl", persist=False)

    # Leading multi-skill
    msg = skill_command_prompt("/grill /tdd check /usr/bin/python and /api/v1/users", ctx, session)
    assert msg is not None
    assert "GRILL_INSTRUCTIONS" in msg
    assert "TDD_INSTRUCTIONS" in msg
    assert "/usr/bin/python" in msg
    assert "/api/v1/users" in msg

    # Mid-sentence multi-skill
    msg2 = expand_inline_skills("請用 /grill 和 /tdd 檢查 /unknown/path", ctx, session)
    assert msg2 is not None
    assert "GRILL_INSTRUCTIONS" in msg2
    assert "TDD_INSTRUCTIONS" in msg2
    assert "/unknown/path" in msg2

    # Plain path with no known skills returns None
    assert expand_inline_skills("check /usr/bin/python and /foo/bar", ctx, session) is None
    # Built-in control command at start of line is never expanded as a skill
    assert expand_inline_skills("/clear /grill", ctx, session) is None
