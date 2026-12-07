from __future__ import annotations

from typing import Any

from ..context.project import skill_text
from ..runtime.events import SkillLoaded
from .base import Tool, ToolContext, ToolOutput, obj


def _current_project(project: Any, ctx: ToolContext) -> Any:
    """agent 目前用的專案；沒有 agent 時用建立工具時的那個。說明檔或 SKILL.md 有變就重新載入並換到 agent 上：
    對話中途（甚至同一輪）新增或修改的 Skill 馬上找得到，系統提示詞的 Skill 清單也跟著更新。"""
    agent = getattr(ctx, "agent", None)
    live = getattr(getattr(agent, "services", None), "project", None) or project
    if not live.is_stale():
        return live
    fresh = live.reloaded()
    use_project = getattr(agent, "use_project", None)
    if use_project is not None:
        use_project(fresh)
    return fresh


def _load_skill(project: Any, ctx: ToolContext, name: str) -> tuple[Any, Any]:
    """先確認專案沒有過期，再用名稱找 Skill。回傳（找的那個專案, Skill 或 None）。"""
    live = _current_project(project, ctx)
    return live, live.skills.get(name)


def skill_tool(project) -> Tool:
    async def run(args: dict, ctx: ToolContext) -> ToolOutput:
        name = str(args.get("name", "")).strip()
        live, skill = _load_skill(project, ctx, name)
        if skill is None:
            avail = ", ".join(live.skills) or "（沒有）"
            return ToolOutput(f"Error: unknown skill {name!r}. Available: {avail}", True)
        try:
            content = skill_text(skill)
        except OSError as e:
            return ToolOutput(f"Error: cannot read {skill.path}: {e}", True)
        live.record_skill_use(skill, via="tool")
        ctx.send(SkillLoaded(name=skill.name, source=skill.source, path=str(skill.path), via="tool"))
        return ToolOutput(content)

    return Tool("Skill", "Load the full instructions of a skill listed in <available-skills>. "
                "Call this before doing a task that a skill covers, then follow the instructions.",
                obj({"name": {"type": "string", "description": "Skill name exactly as listed."}}, ["name"]),
                run, kind="other", read_only=True)
