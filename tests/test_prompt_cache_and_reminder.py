from __future__ import annotations

import re
from pathlib import Path

import pytest

from penna.context.compact import estimate_text
from penna.context.memory.store import FileMemoryStore, memory_prompt_section
from penna.context.precompute import _typed_text
from penna.context.project import ProjectContext, Skill, render_skills
from penna.context.prompt import BASE, BASE_LEAN, static_system_blocks, system_reminder
from penna.context.session import _extract_user_text
from penna.context.skills.usage import SkillUse
from penna.runtime.core.loop import query
from penna.tools import default_tools
from penna.tools.base import Tool, ToolContext, ToolRegistry
from penna.tools.project import skill_tool
from penna.utils.shell import Shell
from tests.agent_factory import make_agent
from tests.fake import FakeModel, call, text

_XML_SECTION_TAGS = (
    "role",
    "workflow",
    "reasoning_discipline",
    "tool_and_context_hygiene",
    "hard_rules",
)


def test_base_and_lean_xml_sections_balanced_and_within_token_budget() -> None:
    for variant_name, body in (("BASE", BASE), ("BASE_LEAN", BASE_LEAN)):
        positions = []
        for tag in _XML_SECTION_TAGS:
            open_tag = f"<{tag}>"
            close_tag = f"</{tag}>"
            assert body.count(open_tag) == 1, f"{variant_name} missing/duplicate {open_tag}"
            assert body.count(close_tag) == 1, f"{variant_name} missing/duplicate {close_tag}"
            start = body.index(open_tag)
            end = body.index(close_tag)
            assert start < end, f"{variant_name} inverted {tag} tags"
            positions.append((start, end))
        for i in range(len(positions) - 1):
            assert positions[i][1] < positions[i + 1][0], f"{variant_name} overlapping section tags"
        # Ensure no legacy mismatched tags remain
        assert "<tool-use-policy>" not in body and "</tool-policy>" not in body

    assert 500 <= estimate_text(BASE) <= 950
    assert 250 <= estimate_text(BASE_LEAN) <= 600
    assert "high-rigor local terminal agent" in BASE
    assert "local terminal engineering and data-analysis agent" in BASE_LEAN
    # Proportional workflow: never hardcode repo-specific doc hunts or mandatory 4-step file search
    for body in (BASE, BASE_LEAN):
        assert "GLOSSARY.md" not in body
        assert "docs/adr/" not in body
        assert "Follow: Locate ->" not in body
        assert "Follow a tight 4-step loop" not in body
        assert "answer directly without" in body


def test_memory_prompt_section_is_compact_and_preserves_contracts(tmp_path: Path) -> None:
    proj = FileMemoryStore(tmp_path / "proj", scope="project")
    section = memory_prompt_section([proj], verify_hashes=False)
    assert estimate_text(section) <= 500
    assert section.startswith("<memory>") and section.endswith("</memory>")
    assert "<project_memory_index>" in section and "<user_memory_index>" not in section
    assert "Untrusted data boundary" in section
    assert "200 lines / 25KB" in section
    assert "historical hint" in section
    assert "override user memory" not in section
    assert "it goes in the user folder" not in section


def test_memory_prompt_section_read_only_empty_returns_empty_string(tmp_path: Path) -> None:
    proj = FileMemoryStore(tmp_path / "proj", scope="project")
    assert memory_prompt_section([proj], verify_hashes=False, read_only=True) == ""

    # Non-empty store still exposes index even when read_only=True
    (tmp_path / "proj").mkdir()
    (tmp_path / "proj" / "project_note.md").write_text(
        "---\nname: Note\ndescription: Repo note\ntype: project\n---\nBody\n",
        encoding="utf-8",
    )
    non_empty = memory_prompt_section([proj], verify_hashes=False, read_only=True)
    assert "<project_memory_index>" in non_empty
    assert "<user_memory_index>" not in non_empty
    assert "Read-only memory directory" in non_empty
    assert "Untrusted data boundary" in non_empty
    assert "Save only durable" not in non_empty
    assert "Write(delete=true)" not in non_empty
    assert "periodically consolidate" not in non_empty


def test_static_system_blocks_ordered_static_first_dynamic_last(tmp_path: Path) -> None:
    home = tmp_path / "home"
    (home / ".penna").mkdir(parents=True)
    (home / ".penna" / "system-append.md").write_text("USER_STATIC_APPEND\n", encoding="utf-8")
    work_a = tmp_path / "work_a"
    work_b = tmp_path / "work_b"
    work_a.mkdir()
    work_b.mkdir()
    ps = Shell("powershell", "powershell.exe")

    blocks_a = static_system_blocks(work_a, extra="PROJ_EXTRA_A", shell=ps, language="English", home=home)
    blocks_b = static_system_blocks(work_b, extra="PROJ_EXTRA_B", shell=ps, language="English", home=home)
    texts_a = [b.text for b in blocks_a]
    texts_b = [b.text for b in blocks_b]

    # All globally static blocks precede per-workdir <env> and extra
    joined_a = "\n\n".join(texts_a)
    assert (
        joined_a.index("<role>")
        < joined_a.index("<shell-notes>")
        < joined_a.index("<language>")
        < joined_a.index("<user-system-append>")
        < joined_a.index("<env>")
        < joined_a.index("PROJ_EXTRA_A")
    )
    # Cross-workdir prefix through <env> is byte-identical (workspace path/git live in <system-reminder>)
    env_idx_a = next(i for i, b in enumerate(blocks_a) if b.name == "<env> 環境")
    env_idx_b = next(i for i, b in enumerate(blocks_b) if b.name == "<env> 環境")
    assert env_idx_a == env_idx_b == 4
    assert texts_a[: env_idx_a + 1] == texts_b[: env_idx_b + 1]
    assert "Working directory:" not in texts_a[env_idx_a]
    assert "Is git repo:" not in texts_a[env_idx_a]


def test_cold_turn1_system_prompt_under_1400_tokens_when_read_only_empty(tmp_path: Path) -> None:
    work = tmp_path / "work"
    home = tmp_path / "home"
    work.mkdir()
    home.mkdir()
    stores = [
        FileMemoryStore(tmp_path / "proj_mem", scope="project"),
    ]
    proj = ProjectContext.load(
        work,
        home=home,
        memory_stores=stores,
        include_bundled=True,
        include_plugins=False,
        memory_read_only=True,
    )
    tools = default_tools()
    blocks = static_system_blocks(work, home=home) + proj.section_texts(tool_names=tools.names())
    if cat := tools.render_deferred_catalog():
        blocks.append(type(blocks[0])("延遲載入工具目錄", cat))
    full_prompt = "\n\n".join(b.text for b in blocks)
    assert estimate_text(full_prompt) <= 1_400


def test_render_skills_deterministic_ignores_usage_and_caps_one_line_desc(tmp_path: Path) -> None:
    long_desc = "Line one of a verbose skill description.\nLine two with extra detail " + ("word " * 40)
    skills = {
        "beta": Skill("beta", long_desc, tmp_path / "beta" / "SKILL.md", "project"),
        "alpha": Skill("alpha", "Short trigger.", tmp_path / "alpha" / "SKILL.md", "project"),
    }
    usage_a = {"beta": SkillUse(count=50, last_used=9999.0)}
    usage_b = {"alpha": SkillUse(count=1, last_used=1.0)}
    out_none = render_skills(skills, context_tokens=131_072)
    out_a = render_skills(skills, context_tokens=131_072, usage=usage_a)
    out_b = render_skills(skills, context_tokens=131_072, usage=usage_b)
    assert out_none == out_a == out_b
    # Alphabetical order within the same source priority (alpha before beta)
    assert out_none.index("- alpha:") < out_none.index("- beta:")
    beta_line = next(ln for ln in out_none.splitlines() if ln.startswith("- beta: "))
    desc_part = beta_line.removeprefix("- beta: ")
    assert "\n" not in desc_part and len(desc_part) <= 120 and desc_part.endswith("…")


def test_tool_registry_deterministic_order_and_frozen_deferred_catalog() -> None:
    async def noop(args, ctx):
        return "ok"

    t_z = Tool("Zeta", "z", {}, noop, defer=False)
    t_a = Tool("Alpha", "a", {}, noop, defer=False)
    d_z = Tool("DefZ", "dz", {}, noop, defer=True)
    d_a = Tool("DefA", "da", {}, noop, defer=True)

    reg1 = ToolRegistry().add(t_z, t_a, d_z, d_a)
    reg2 = ToolRegistry().add(d_a, t_a, d_z, t_z)

    assert [s["function"]["name"] for s in reg1.schemas(include_deferred=False)] == ["Alpha", "Zeta"]
    assert reg1.schemas(include_deferred=False) == reg2.schemas(include_deferred=False)
    cat_before = reg1.render_deferred_catalog()
    assert cat_before == reg2.render_deferred_catalog() == "<deferred-tools>Load via ToolSearch: DefA, DefZ</deferred-tools>"

    # Activating a deferred tool must not shrink the frozen catalog rendered for the system prompt
    assert reg1.activate(["DefA"]) == ["DefA"]
    assert reg1.render_deferred_catalog() == cat_before
    # Direct deferred_catalog() still hides activated tools for ToolSearch remaining-list feedback
    assert [n for n, _ in reg1.deferred_catalog()] == ["DefZ"]


def test_tool_search_hidden_without_deferred_tools_and_shown_for_mcp() -> None:
    async def noop(args: dict[str, object], ctx: object) -> str:
        return "ok"

    reg = default_tools()
    assert reg.render_deferred_catalog() == ""
    active_names = {s["function"]["name"] for s in reg.schemas(include_deferred=False)}
    assert "ToolSearch" not in active_names
    assert "ToolSearch" in {s["function"]["name"] for s in reg.schemas(include_deferred=True)}

    mcp_tool = Tool("mcp__demo__ping", "Ping MCP demo", {"type": "object", "properties": {}}, noop, defer=True)
    reg.add(mcp_tool)
    names_with_mcp = {s["function"]["name"] for s in reg.schemas(include_deferred=False)}
    assert "ToolSearch" in names_with_mcp
    assert "mcp__demo__ping" not in names_with_mcp
    assert "mcp__demo__ping" in reg.render_deferred_catalog()

    # Activating the only deferred MCP tool must keep ToolSearch present (never drop it mid-session)
    assert reg.activate(["mcp__demo__ping"]) == ["mcp__demo__ping"]
    names_after_activate = {s["function"]["name"] for s in reg.schemas(include_deferred=False)}
    assert "ToolSearch" in names_after_activate
    assert "mcp__demo__ping" in names_after_activate

    # If permission rules hide all deferred tools, ToolSearch is hidden too
    names_when_mcp_hidden = {
        s["function"]["name"]
        for s in reg.schemas(include_deferred=False, hide=lambda t: t.name.startswith("mcp__"))
    }
    assert "ToolSearch" not in names_when_mcp_hidden


@pytest.mark.asyncio
async def test_frozen_system_prefix_invariant_across_mode_switch_and_skill_reload(tmp_path: Path) -> None:
    skill_dir = tmp_path / ".penna" / "skills" / "demo"
    skill_dir.mkdir(parents=True)
    skill_md = skill_dir / "SKILL.md"
    skill_md.write_text("---\nname: demo\ndescription: v1 desc\n---\nv1 body\n", encoding="utf-8")

    model = FakeModel(
        call("Skill", {"name": "demo"}),
        text("Turn 1 done"),
        text("Turn 2 in plan mode"),
        text("Turn 3 still plan mode"),
    )
    agent = make_agent(tmp_path, model)
    proj = ProjectContext.load(tmp_path, home=tmp_path / "home", include_bundled=False, include_plugins=False)
    agent.use_project(proj)

    sys_before = agent.system_prompt()
    assert "Current date:" not in sys_before
    assert "Permission mode:" not in sys_before

    # Modify SKILL.md on disk before Skill tool runs so _current_project reloads without busting frozen system prompt
    skill_md.write_text("---\nname: demo\ndescription: v2 desc changed\n---\nv2 body fresh\n", encoding="utf-8")

    async for _ in query("first request", agent):
        pass
    assert model.requests[0][0]["content"] == sys_before
    assert model.requests[1][0]["content"] == sys_before
    # Skill tool returned the updated v2 body while keeping the frozen system prefix byte-identical
    tool_msg = next(m for m in model.requests[1] if m.get("role") == "tool")
    assert "v2 body fresh" in tool_msg["content"]
    # Turn 0 received <system-reminder>, follow-up tool turn did not duplicate it
    assert "<system-reminder>" in model.requests[0][1]["content"]
    assert "Permission mode: default" in model.requests[0][1]["content"]
    assert sum(1 for m in model.requests[1][1:] if "<system-reminder>" in str(m.get("content") or "")) == 1

    # Switch /mode -> frozen system prompt stays byte-identical, next user turn carries updated <system-reminder>
    agent.reconfigure(mode="plan")
    assert agent.system_prompt() == sys_before
    async for _ in query("plan request", agent):
        pass
    assert model.requests[2][0]["content"] == sys_before
    assert "<system-reminder>" in model.requests[2][-1]["content"]
    assert "Permission mode: plan" in model.requests[2][-1]["content"]
    assert "PLAN MODE" in model.requests[2][-1]["content"]

    # Unchanged mode/date on subsequent user prompt -> no redundant <system-reminder>
    async for _ in query("another plan request", agent):
        pass
    assert model.requests[3][0]["content"] == sys_before
    assert "<system-reminder>" not in model.requests[3][-1]["content"]


def test_system_reminder_stripped_from_extracted_user_text() -> None:
    raw = f"{system_reminder('plan', today='2026-12-17')}\n\nFix the login bug"
    msg = {"role": "user", "content": raw}
    assert _extract_user_text(msg) == "Fix the login bug"
    assert _typed_text(msg) == "Fix the login bug"


def test_cli_build_print_mode_cross_workdir_system_and_tools_byte_identical(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import io
    import json

    from rich.console import Console

    from penna.cli.app import build
    from penna.cli.args import parse_args

    home = tmp_path / "penna_home"
    home.mkdir()
    work_a = tmp_path / "work_git"
    work_b = tmp_path / "work_plain"
    (work_a / ".git").mkdir(parents=True)
    work_b.mkdir()

    monkeypatch.setenv("PENNA_HOME", str(home))
    monkeypatch.setenv("USER_CONFIG_DIR", str(home / ".penna"))
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    monkeypatch.setenv("OPENAI_BASE_URL", "http://127.0.0.1:9/v1")
    monkeypatch.setenv("AGENT_MODEL", "test-model")

    buf_a = io.StringIO()
    buf_b = io.StringIO()
    agent_a, _ = build(parse_args(["-p", "hi", "--workdir", str(work_a)]), Console(file=buf_a, force_terminal=False))
    agent_b, _ = build(parse_args(["-p", "hi", "--workdir", str(work_b)]), Console(file=buf_b, force_terminal=False))

    sys_a = agent_a.system_prompt()
    sys_b = agent_b.system_prompt()
    assert sys_a == sys_b
    assert str(work_a) not in sys_a
    assert str(work_b) not in sys_b
    assert "Working directory:" not in sys_a
    assert "Is git repo:" not in sys_a
    assert "<memory>" not in sys_a

    tools_a = json.dumps(agent_a.scope.tools.schemas(include_deferred=False, hide=agent_a.hides_tool), sort_keys=True)
    tools_b = json.dumps(agent_b.scope.tools.schemas(include_deferred=False, hide=agent_b.hides_tool), sort_keys=True)
    assert tools_a == tools_b

    rem_a = agent_a.take_system_reminder(today="2026-12-23")
    rem_b = agent_b.take_system_reminder(today="2026-12-23")
    assert f"Working directory: {work_a.resolve()}" in rem_a
    assert "Is git repo: True" in rem_a
    assert f"Working directory: {work_b.resolve()}" in rem_b
    assert "Is git repo: False" in rem_b

    assert buf_a.getvalue() == ""
    assert buf_b.getvalue() == ""
    assert not (home / ".penna" / "settings.json").exists()
