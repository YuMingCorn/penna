from __future__ import annotations

import re
from pathlib import Path

import pytest

from penna.context.compact import estimate_text
from penna.context.memory import FileMemoryStore, memory_prompt_section
from penna.context.precompute import _typed_text
from penna.context.project import ProjectContext, Skill, render_skills
from penna.context.prompt import BASE, BASE_LEAN, system_reminder
from penna.context.session import _extract_user_text
from penna.context.skill_usage import SkillUse
from penna.runtime.loop import query
from penna.tools.base import Tool, ToolContext, ToolRegistry
from penna.tools.project import skill_tool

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

    assert 1_200 <= estimate_text(BASE) <= 2_500
    assert 300 <= estimate_text(BASE_LEAN) <= 700


def test_memory_prompt_section_is_compact_and_preserves_contracts(tmp_path: Path) -> None:
    proj = FileMemoryStore(tmp_path / "proj", scope="project")
    user = FileMemoryStore(tmp_path / "user", scope="user")
    section = memory_prompt_section([proj, user], verify_hashes=False)
    assert estimate_text(section) <= 500
    assert section.startswith("<memory>") and section.endswith("</memory>")
    assert "<project_memory_index>" in section and "<user_memory_index>" in section
    assert "Untrusted data boundary" in section
    assert "override user memory" in section
    assert "it goes in the user folder" in section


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
