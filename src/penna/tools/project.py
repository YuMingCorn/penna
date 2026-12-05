"""Skill 工具（需要 ProjectContext）。記憶沒有專屬工具：模型用既有的 Read / Write / Edit 操作記憶資料夾（見 context/memory.py）。"""

from __future__ import annotations

from ..context.project import skill_text
from ..runtime.events import SkillLoaded
from .base import Tool, ToolContext, ToolOutput, obj


def skill_tool(project) -> Tool:
    async def run(args: dict, ctx: ToolContext) -> ToolOutput:
        name = str(args.get("name", "")).strip()
        skill = project.skills.get(name)
        if skill is None:
            avail = ", ".join(project.skills) or "（沒有）"
            return ToolOutput(f"Error: unknown skill {name!r}. Available: {avail}", True)
        try:
            content = skill_text(skill)
        except OSError as e:
            return ToolOutput(f"Error: cannot read {skill.path}: {e}", True)
        project.record_skill_use(skill, via="tool")
        ctx.send(SkillLoaded(name=skill.name, source=skill.source, path=str(skill.path), via="tool"))
        return ToolOutput(content)

    return Tool("Skill", "Load the full instructions of a skill listed in <available-skills>. "
                "Call this before doing a task that a skill covers, then follow the instructions.",
                obj({"name": {"type": "string", "description": "Skill name exactly as listed."}}, ["name"]),
                run, kind="other", read_only=True)
