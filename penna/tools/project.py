"""Skill 與 Memory 工具（需要 ProjectContext）。

Memory 的檔案格式：一個主題一個 <name>.md，開頭是 frontmatter（name、description，可另加 tags、always_load；
每次寫入還會記下 session（有的話）與 date，更新時換成最後一次寫入的值），
索引 MEMORY.md 每個主題一行：`- [name](name.md) — description`。
三層 scope：project（這個 repo）、user（所有專案）、team（與團隊共用，通常是 symlink 目錄）。
scan 回傳各記憶的 frontmatter 中繼資料（不含內文）。
"""

from __future__ import annotations

import json
import re
from datetime import date
from pathlib import Path

from ..context.memory import TRUE_WORDS, parse_tags, scan_memory_dirs
from ..context.project import parse_frontmatter, skill_text
from ..runtime.events import SkillLoaded
from .base import Tool, ToolContext, ToolOutput, obj

SLUG_RX = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
# read / delete 也接受 scan 列出的子資料夾 slug（例如 ops/runbook）；每段都符合 SLUG_RX，所以不會出現 ..
NESTED_SLUG_RX = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}(?:/[a-z0-9][a-z0-9-]{0,63}){0,7}$")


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


def _scan(dirs: dict[str, Path], label: str) -> ToolOutput:
    warnings: list[str] = []
    entries = scan_memory_dirs(dirs, warnings)
    if not entries and not warnings:
        return ToolOutput(f"(no memories in {label})")
    data: dict = {"memories": [{"scope": e.scope, "slug": e.slug, "name": e.name, "description": e.description,
                                "tags": list(e.tags), "always_load": e.always_load, "is_symlink": e.is_symlink,
                                "path": str(e.path)} for e in entries]}
    if warnings:
        data["warnings"] = warnings
    return ToolOutput(json.dumps(data, ensure_ascii=False, indent=2))


def _clean_tags(raw) -> tuple[str, ...] | None:
    """工具參數的 tags（清單或逗號分隔字串）；沒給時是 None。"""
    if raw is None:
        return None
    items = [str(x) for x in raw] if isinstance(raw, list) else list(parse_tags(str(raw)))
    out: list[str] = []
    for t in items:
        tag = " ".join(t.replace(",", " ").replace("[", " ").replace("]", " ").split())
        if tag and tag not in out:
            out.append(tag)
    return tuple(out)


def _truthy(raw) -> bool:
    return raw.strip().lower() in TRUE_WORDS if isinstance(raw, str) else bool(raw)


def _today() -> str:
    return date.today().isoformat()


def _guard_reason(args: dict) -> str | None:
    """使用者層級（所有專案共用）的寫入與刪除每次都問：權限引擎不提供「一律允許」，auto 分類器也不處理。"""
    if args.get("scope") == "user" and args.get("command") in ("write", "delete"):
        return f"{'寫入' if args['command'] == 'write' else '刪除'}使用者層級記憶（所有專案共用）"
    return None


def _frontmatter(path: Path, name: str, desc: str, args: dict, session_id: str = "") -> str:
    """更新既有記憶時保留原本的 tags 與 always_load（除非這次有明確給）。
    session 與 date 記這一次寫入的來源；更新時整個換成這次的值，沒有 session 就不寫那一行。"""
    try:
        old = parse_frontmatter(path.read_text(encoding="utf-8-sig", errors="replace")) if path.is_file() else {}
    except OSError:
        old = {}
    tags = _clean_tags(args.get("tags"))
    if tags is None:
        tags = parse_tags(old.get("tags", ""))
    always = args.get("always_load")
    if always is None:
        always = old.get("always_load", old.get("always-load", ""))
    lines = [f"name: {name}", f"description: {desc}"]
    if tags:
        lines.append(f"tags: [{', '.join(tags)}]")
    if _truthy(always):
        lines.append("always_load: true")
    if session_id:
        lines.append(f"session: {session_id}")
    lines.append(f"date: {_today()}")
    return "---\n" + "\n".join(lines) + "\n---\n"


def memory_tool(project) -> Tool:
    async def run(args: dict, ctx: ToolContext) -> ToolOutput:
        cmd = args.get("command")
        scope = args.get("scope") or "project"
        dirs = project.memory_dirs
        if scope not in dirs:
            return ToolOutput(f"Error: scope must be one of {', '.join(dirs)}", True)
        d = dirs[scope]
        if cmd == "scan":
            if args.get("scope"):
                return _scan({scope: d}, f"{scope} scope")
            return _scan(dirs, "any scope")
        name = str(args.get("name") or "").strip().removesuffix(".md")
        if cmd == "list":
            files = sorted(p.stem for p in d.glob("*.md") if p.name != "MEMORY.md") if d.is_dir() else []
            return ToolOutput("\n".join(files) if files else f"(no memories in {scope} scope)")
        if not (NESTED_SLUG_RX if cmd in ("read", "delete") else SLUG_RX).match(name):
            return ToolOutput("Error: name must be a lowercase kebab-case slug, e.g. user-prefers-pytest "
                              "(read and delete also accept folder/slug as listed by scan)", True)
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
            try:
                d.mkdir(parents=True, exist_ok=True)
                existed = path.exists()
                session_id = str(getattr(ctx.session, "id", "") or "")   # 團隊成員與子 agent 的 session 可能是 None
                path.write_text(_frontmatter(path, name, desc, args, session_id) + f"\n{content}\n", encoding="utf-8")
                _update_index(d, name, desc)
            except OSError as e:
                return ToolOutput(f"Error: cannot write {scope} memory in {d}: {e}", True)
            project.rescan_memories()
            return ToolOutput(f"{'Updated' if existed else 'Saved'} {scope} memory {name} ({path})")
        if cmd == "delete":
            if not path.is_file():
                return ToolOutput(f"Error: no memory {name!r} in {scope} scope", True)
            try:
                path.unlink()
                _update_index(d, name, None)
            except OSError as e:
                return ToolOutput(f"Error: cannot delete {scope} memory {name}: {e}", True)
            project.rescan_memories()
            return ToolOutput(f"Deleted {scope} memory {name}")
        return ToolOutput("Error: command must be list, read, write, delete or scan", True)

    return Tool(
        "Memory",
        "Read and write persistent memories (facts worth keeping across conversations: user preferences, "
        "project decisions, environment details). One topic per memory; the index is shown in <memory>. "
        "scope 'project' is this repo, 'user' applies to all projects, 'team' is shared with teammates "
        "(often a symlinked directory). 'scan' returns every memory's frontmatter (name, description, tags, "
        "always_load) without bodies. Update an existing memory instead of creating a duplicate; an update keeps "
        "its tags and always_load unless you pass new ones. Never store secrets.",
        obj({"command": {"type": "string", "enum": ["list", "read", "write", "delete", "scan"]},
             "scope": {"type": "string", "enum": ["project", "user", "team"],
                       "description": "Default: project. scan without scope covers all scopes."},
             "name": {"type": "string", "description": "kebab-case slug, e.g. user-prefers-pytest "
                                                       "(read/delete also accept folder/slug from scan)"},
             "description": {"type": "string", "description": "write: one-line summary for the index"},
             "content": {"type": "string", "description": "write: the memory body (markdown)"},
             "tags": {"type": "array", "items": {"type": "string"},
                      "description": "write: optional keywords used to pick relevant memories"},
             "always_load": {"type": "boolean",
                             "description": "write: true to include this memory in every conversation"}},
            ["command"]),
        run, kind="other", read_only=False,
        read_only_fn=lambda a: a.get("command") in ("list", "read", "scan"),
        guard_reason_fn=_guard_reason)


def project_tools(project) -> list[Tool]:
    return [skill_tool(project), memory_tool(project)]
