from __future__ import annotations

import io
from pathlib import Path

from rich.console import Console
from rich.text import Text

from penna.cli.commands import COMMANDS, App, cmd_context
from penna.cli.render import Renderer
from penna.cli.views import (
    UNGROUPED_SKILL_LABEL,
    build_context_skill_rows,
    group_skills_by_prefix,
    skill_prefix,
)
from penna.config.defaults import (
    CONSTANTS,
    int_constant,
    set_constant_overrides,
    without_overrides,
)
from penna.context.project import ProjectContext, Skill
from penna.context.session import Session
from penna.task.store import TaskStore
from tests.agent_factory import make_agent, scoped_engine
from tests.fake import FakeModel
from tests.helpers.commands import Cfg, out, squash


def _skill(name: str, description: str = "") -> Skill:
    return Skill(name=name, description=description or f"Desc for {name}", path=Path(f"/fake/{name}/SKILL.md"))


def _row_texts(rows: list[list]) -> list[tuple[str, str]]:
    out_rows: list[tuple[str, str]] = []
    for left, right in rows:
        l_text = left.plain if isinstance(left, Text) else str(left)
        r_text = right.plain if isinstance(right, Text) else str(right)
        out_rows.append((l_text, r_text))
    return out_rows


def _write_skill_md(workdir: Path, name: str, description: str) -> None:
    if ":" in name:
        prefix, leaf = name.split(":", 1)
        skill_dir = workdir / ".penna" / "skills" / prefix / leaf
    else:
        skill_dir = workdir / ".penna" / "skills" / name
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: {description}\n---\nBody for {name}\n",
        encoding="utf-8",
    )


def _make_context_app(tmp_path: Path, skill_specs: list[tuple[str, str]]) -> tuple[App, Console]:
    workdir = tmp_path / "repo"
    home = tmp_path / "home"
    workdir.mkdir(parents=True, exist_ok=True)
    home.mkdir(parents=True, exist_ok=True)
    for name, desc in skill_specs:
        _write_skill_md(workdir, name, desc)

    model = FakeModel()
    perms = scoped_engine(workdir, "default")
    agent = make_agent(
        workdir,
        model,
        mode="default",
        permissions=perms,
        session=Session.create(workdir, persist=False),
    )
    project = ProjectContext.load(
        workdir,
        home=home,
        memory_stores=[],
        include_bundled=False,
        include_plugins=False,
    )
    agent.use_project(project)
    agent.use_tasks(TaskStore.for_workdir(workdir, "test"), 0)

    console = Console(force_terminal=False, width=140, file=io.StringIO())
    app = App(console=console, agent=agent, renderer=Renderer(console), cfg=Cfg())
    return app, console


def _sample_multi_prefix_skills() -> list[tuple[str, str]]:
    return [
        ("pstack:arena", "Run arena bakeoff"),
        ("pstack:babysit", "Watch PR checks"),
        ("pstack:interrogate", "Stress-test design"),
        ("pstack:poteto-agent", "Worker agent"),
        ("pstack:swarm", "Fan out edits"),
        ("pstack:unslop", "Tighten prose"),
        ("gdrive:copy", "Copy file"),
        ("gdrive:list", "List folder"),
        ("gdrive:read", "Read document"),
        ("gdrive:write", "Update document"),
        ("deploy-check", "Verify deployment"),
        ("triage", "Triage incoming bugs"),
    ]


def test_skill_prefix_and_group_ordering():
    assert skill_prefix("pstack:poteto-agent") == "pstack"
    assert skill_prefix("gdrive:read") == "gdrive"
    assert skill_prefix("a:b:c") == "a"
    assert skill_prefix("triage") == ""
    assert skill_prefix(":leading-colon") == ""

    skills = [
        _skill("zeta"),
        _skill("pstack:swarm"),
        _skill("alpha"),
        _skill("gdrive:write"),
        _skill("pstack:arena"),
        _skill("gdrive:copy"),
    ]
    groups = group_skills_by_prefix(skills)
    assert [(g.prefix, g.label) for g in groups] == [
        ("gdrive", "gdrive"),
        ("pstack", "pstack"),
        ("", UNGROUPED_SKILL_LABEL),
    ]
    assert [s.name for s in groups[0].skills] == ["gdrive:copy", "gdrive:write"]
    assert [s.name for s in groups[1].skills] == ["pstack:arena", "pstack:swarm"]
    assert [s.name for s in groups[2].skills] == ["alpha", "zeta"]


def test_build_context_skill_rows_compact_truncates_per_prefix():
    skills = [_skill(name, desc) for name, desc in _sample_multi_prefix_skills()]
    rows, hidden = build_context_skill_rows(skills, show_all=False, max_per_prefix=3)
    plain = _row_texts(rows)
    left_col = [left for left, _ in plain]

    assert hidden == 4
    assert left_col == [
        "▸ gdrive (4 skills)",
        "  gdrive:copy",
        "  gdrive:list",
        "  gdrive:read",
        "  ... +1 more",
        "▸ pstack (6 skills)",
        "  pstack:arena",
        "  pstack:babysit",
        "  pstack:interrogate",
        "  ... +3 more",
        f"▸ {UNGROUPED_SKILL_LABEL} (2 skills)",
        "  deploy-check",
        "  triage",
    ]
    assert "  gdrive:write" not in left_col
    assert "  pstack:poteto-agent" not in left_col
    assert "  pstack:swarm" not in left_col
    assert "  pstack:unslop" not in left_col


def test_build_context_skill_rows_show_all_expands_every_skill():
    skills = [_skill(name, desc) for name, desc in _sample_multi_prefix_skills()]
    rows, hidden = build_context_skill_rows(skills, show_all=True, max_per_prefix=3)
    left_col = [left for left, _ in _row_texts(rows)]

    assert hidden == 0
    assert not any("... +" in cell for cell in left_col)
    assert "▾ gdrive (4 skills)" in left_col
    assert "▾ pstack (6 skills)" in left_col
    assert f"▾ {UNGROUPED_SKILL_LABEL} (2 skills)" in left_col
    for name, _ in _sample_multi_prefix_skills():
        assert f"  {name}" in left_col


def test_build_context_skill_rows_small_lists_have_zero_truncation():
    small_multi = [
        _skill("gdrive:list"),
        _skill("gdrive:read"),
        _skill("pstack:arena"),
        _skill("pstack:swarm"),
        _skill("pstack:unslop"),
    ]
    rows, hidden = build_context_skill_rows(small_multi, show_all=False, max_per_prefix=3)
    left_col = [left for left, _ in _row_texts(rows)]
    assert hidden == 0
    assert not any("... +" in cell for cell in left_col)
    assert left_col == [
        "▸ gdrive (2 skills)",
        "  gdrive:list",
        "  gdrive:read",
        "▸ pstack (3 skills)",
        "  pstack:arena",
        "  pstack:swarm",
        "  pstack:unslop",
    ]

    small_unprefixed = [_skill("deploy-check"), _skill("triage")]
    flat_rows, flat_hidden = build_context_skill_rows(small_unprefixed, show_all=False, max_per_prefix=3)
    assert flat_hidden == 0
    assert [left for left, _ in _row_texts(flat_rows)] == ["deploy-check", "triage"]

    assert build_context_skill_rows([], show_all=False, max_per_prefix=3) == ([], 0)


def test_build_context_skill_rows_single_unprefixed_overflow_truncates_and_expands():
    skills = [_skill(f"local-{i}") for i in range(1, 6)]
    compact_rows, compact_hidden = build_context_skill_rows(skills, show_all=False, max_per_prefix=3)
    assert compact_hidden == 2
    assert [left for left, _ in _row_texts(compact_rows)] == [
        f"▸ {UNGROUPED_SKILL_LABEL} (5 skills)",
        "  local-1",
        "  local-2",
        "  local-3",
        "  ... +2 more",
    ]

    expanded_rows, expanded_hidden = build_context_skill_rows(skills, show_all=True, max_per_prefix=3)
    assert expanded_hidden == 0
    assert [left for left, _ in _row_texts(expanded_rows)] == [f"local-{i}" for i in range(1, 6)]


def test_skill_listing_max_per_prefix_constant_defaults_and_bounds():
    spec = CONSTANTS["SKILL_LISTING_MAX_PER_PREFIX"]
    assert spec.default == 3
    assert spec.minimum == 1
    assert spec.group == "tui"
    with without_overrides():
        assert int_constant("SKILL_LISTING_MAX_PER_PREFIX") == 3


def test_context_command_usage_omits_cli_flag_hint():
    ctx_cmd = next(c for c in COMMANDS if c.name == "/context")
    assert ctx_cmd.args == ""
    assert "--all" not in ctx_cmd.desc


def test_cmd_context_default_compact_vs_expanded_flags(tmp_path: Path):
    specs = _sample_multi_prefix_skills()

    app_compact, console_compact = _make_context_app(tmp_path / "compact", specs)
    cmd_context(app_compact, "")
    rendered_compact = out(console_compact)
    compact_sq = squash(rendered_compact)

    assert "▸ gdrive (4 skills)" in rendered_compact
    assert "▸ pstack (6 skills)" in rendered_compact
    assert f"▸ {UNGROUPED_SKILL_LABEL} (2 skills)" in rendered_compact
    assert "... +1 more" in rendered_compact
    assert "... +3 more" in rendered_compact
    assert "gdrive:copy" in rendered_compact
    assert "gdrive:read" in rendered_compact
    assert "gdrive:write" not in rendered_compact
    assert "pstack:arena" in rendered_compact
    assert "pstack:interrogate" in rendered_compact
    assert "pstack:poteto-agent" not in rendered_compact
    assert "pstack:unslop" not in rendered_compact
    assert "deploy-check" in rendered_compact
    assert "triage" in rendered_compact
    assert "…+4more" in compact_sq
    assert "--all" not in rendered_compact

    for flag in ("--all", "-a", "--verbose", "-v"):
        app_full, console_full = _make_context_app(tmp_path / f"full_{flag.strip('-')}", specs)
        cmd_context(app_full, flag)
        rendered_full = out(console_full)
        full_sq = squash(rendered_full)

        assert "... +" not in rendered_full
        assert "已摺疊" not in full_sq
        assert "▾ gdrive (4 skills)" in rendered_full
        assert "▾ pstack (6 skills)" in rendered_full
        assert f"▾ {UNGROUPED_SKILL_LABEL} (2 skills)" in rendered_full
        for name, _ in specs:
            assert name in rendered_full


def test_cmd_context_small_list_shows_no_fold_hint(tmp_path: Path):
    specs = [
        ("gdrive:list", "List folder"),
        ("gdrive:read", "Read document"),
        ("deploy-check", "Verify deployment"),
    ]
    app, console = _make_context_app(tmp_path, specs)
    cmd_context(app, "")
    rendered = out(console)

    assert "... +" not in rendered
    assert "已摺疊" not in squash(rendered)
    for name, _ in specs:
        assert name in rendered


def test_cmd_context_respects_constant_override(tmp_path: Path):
    specs = _sample_multi_prefix_skills()
    app, console = _make_context_app(tmp_path, specs)
    try:
        set_constant_overrides({"SKILL_LISTING_MAX_PER_PREFIX": 1})
        cmd_context(app, "")
    finally:
        set_constant_overrides({})

    rendered = out(console)
    assert "... +3 more" in rendered
    assert "... +5 more" in rendered
    assert "... +1 more" in rendered
    assert "…+9more" in squash(rendered)
    assert "--all" not in rendered
