"""Skill 與 Memory 工具（需要 ProjectContext）。

Memory 的檔案格式：一個主題一個 <name>.md，開頭是 frontmatter（name、description），
索引 MEMORY.md 每個主題一行：`- [name](name.md) — description`。
"""

from __future__ import annotations

import re
from pathlib import Path

from .base import Tool, ToolContext, ToolOutput, obj

SLUG_RX = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")


def skill_tool(project) -> Tool:
    async def run(args: dict, ctx: ToolContext) -> ToolOutput:
        name = str(args.get("name", "")).strip()
        skill = project.skills.get(name)
        if skill is None:
            avail = ", ".join(project.skills) or "（沒有）"
            return ToolOutput(f"Error: unknown skill {name!r}. Available: {avail}", True)
        try:
            body = skill.body()
        except OSError as e:
            return ToolOutput(f"Error: cannot read {skill.path}: {e}", True)
        return ToolOutput(f"Base directory for this skill: {skill.path.parent}\n"
                          f"(Paths in the skill are relative to that directory.)\n\n{body}")

    return Tool("Skill", "Load the full instructions of a skill listed in <available-skills>. "
                "Call this before doing a task that a skill covers, then follow the instructions.",
                obj({"name": {"type": "string", "description": "Skill name exactly as listed."}}, ["name"]),
                run, kind="other", read_only=True)


def _index_line(name: str, description: str) -> str:
    return f"- [{name}]({name}.md) — {description}"


def _update_index(d: Path, name: str, description: str | None) -> None:
    """description=None 表示刪除該行。"""
    idx = d / "MEMORY.md"
    lines = idx.read_text(encoding="utf-8-sig").splitlines() if idx.is_file() else ["# 記憶索引", ""]
    pat = re.compile(rf"^- \[{re.escape(name)}\]\({re.escape(name)}\.md\)")
    lines = [ln for ln in lines if not pat.match(ln)]
    if description is not None:
        lines.append(_index_line(name, description))
    idx.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")


def memory_tool(project) -> Tool:
    async def run(args: dict, ctx: ToolContext) -> ToolOutput:
        cmd = args.get("command")
        scope = args.get("scope") or "project"
        dirs = project.memory_dirs
        if scope not in dirs:
            return ToolOutput(f"Error: scope must be one of {', '.join(dirs)}", True)
        d = dirs[scope]
        name = str(args.get("name") or "").strip().removesuffix(".md")
        if cmd == "list":
            files = sorted(p.stem for p in d.glob("*.md") if p.name != "MEMORY.md") if d.is_dir() else []
            return ToolOutput("\n".join(files) if files else f"(no memories in {scope} scope)")
        if not SLUG_RX.match(name):
            return ToolOutput("Error: name must be a lowercase kebab-case slug, e.g. user-prefers-pytest", True)
        path = d / f"{name}.md"
        if cmd == "read":
            if not path.is_file():
                return ToolOutput(f"Error: no memory {name!r} in {scope} scope", True)
            return ToolOutput(path.read_text(encoding="utf-8-sig", errors="replace"))
        if cmd == "write":
            desc = " ".join(str(args.get("description") or "").split())
            content = str(args.get("content") or "").strip()
            if not desc or not content:
                return ToolOutput("Error: write needs a one-line description and content", True)
            d.mkdir(parents=True, exist_ok=True)
            existed = path.exists()
            path.write_text(f"---\nname: {name}\ndescription: {desc}\n---\n\n{content}\n", encoding="utf-8")
            _update_index(d, name, desc)
            return ToolOutput(f"{'Updated' if existed else 'Saved'} {scope} memory {name} ({path})")
        if cmd == "delete":
            if not path.is_file():
                return ToolOutput(f"Error: no memory {name!r} in {scope} scope", True)
            path.unlink()
            _update_index(d, name, None)
            return ToolOutput(f"Deleted {scope} memory {name}")
        return ToolOutput("Error: command must be list, read, write or delete", True)

    return Tool(
        "Memory",
        "Read and write persistent memories (facts worth keeping across conversations: user preferences, "
        "project decisions, environment details). One topic per memory; the index is shown in <memory>. "
        "scope 'project' is this repo, 'user' applies to all projects. Update an existing memory instead of "
        "creating a duplicate. Never store secrets.",
        obj({"command": {"type": "string", "enum": ["list", "read", "write", "delete"]},
             "scope": {"type": "string", "enum": ["project", "user"], "description": "Default: project."},
             "name": {"type": "string", "description": "kebab-case slug, e.g. user-prefers-pytest"},
             "description": {"type": "string", "description": "write: one-line summary for the index"},
             "content": {"type": "string", "description": "write: the memory body (markdown)"}},
            ["command"]),
        run, kind="other", read_only=False,
        read_only_fn=lambda a: a.get("command") in ("list", "read"))


def project_tools(project) -> list[Tool]:
    return [skill_tool(project), memory_tool(project)]
