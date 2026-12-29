"""Skill tool for finding, validating, and loading project skills on demand."""

from __future__ import annotations

from typing import Any

from penna.context.project import ProjectContext, listed_skills, skill_text, skill_unmet
from penna.tools.base import Tool, ToolContext, ToolOutput, obj
from penna.utils.events import SkillLoaded


def _current_project(project: ProjectContext, ctx: ToolContext) -> ProjectContext:
    """agent 目前用的專案；沒有 agent 時用建立工具時的那個。說明檔或 SKILL.md 有變就重新載入：
    對話中途（甚至同一輪）新增或修改的 Skill 馬上找得到，但不刷新已凍結的系統提示詞以保住 KV cache。"""
    agent = getattr(ctx, "agent", None)
    live_obj = getattr(getattr(agent, "services", None), "project", None)
    live: ProjectContext = live_obj if isinstance(live_obj, ProjectContext) else project
    if not live.is_stale():
        return live
    fresh = live.reloaded()
    services = getattr(agent, "services", None)
    if services is not None:
        services.project = fresh
        perms = getattr(services, "permissions", None)
        if perms is not None:
            perms.memory_stores = fresh.memory_stores
    return fresh


def _tool_names(ctx: ToolContext) -> list[str] | None:
    """agent 目前可用的工具名稱；拿不到時回 None（skill_unmet 就不檢查 requires-tools）。"""
    names = getattr(getattr(getattr(getattr(ctx, "agent", None), "scope", None), "tools", None), "names", None)
    return list(names()) if callable(names) else None


def skill_tool(project: ProjectContext) -> Tool:
    import difflib

    async def run(args: dict[str, Any], ctx: ToolContext) -> ToolOutput:
        name = str(args.get("name", "")).strip()
        cleaned = name.removeprefix("/")
        live = _current_project(project, ctx)        # 先確認專案沒有過期
        skill = live.find_skill(cleaned)   # 同 /<skill>：可帶開頭的 /，大小寫不同或唯一短名稱相符也算
        tools = _tool_names(ctx)
        if skill is None:
            ambiguous = live.ambiguous_skills(cleaned)
            if ambiguous:
                return ToolOutput(
                    f"Error: ambiguous skill {name!r}. Specify one of: {', '.join(ambiguous)}",
                    True,
                )
            all_names = [s.name for s in listed_skills(live.skills, tool_names=tools)]
            if not all_names:
                return ToolOutput(f"Error: unknown skill {name!r}. No skills are available.", True)
            key = cleaned.casefold()
            substr = [n for n in all_names if key and key in n.casefold()]
            close = difflib.get_close_matches(cleaned, all_names, n=6, cutoff=0.4)
            suggestions: list[str] = []
            for cand in [*substr, *close]:
                if cand not in suggestions:
                    suggestions.append(cand)
                if len(suggestions) >= 6:
                    break
            hint = f" Did you mean: {', '.join(suggestions)}?" if suggestions else ""
            return ToolOutput(
                f"Error: unknown skill {name!r}.{hint} Use /skills to list all {len(all_names)} skills.",
                True,
            )
        unmet = skill_unmet(skill, tool_names=tools)
        if unmet:
            return ToolOutput(f"Error: skill {skill.name!r} cannot be loaded on this machine because its requirements "
                              f"are not met ({'; '.join(unmet)}). Do the task without it, or tell the user.", True)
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
