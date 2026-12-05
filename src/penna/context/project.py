from __future__ import annotations

import re
import sys
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Literal, NamedTuple

if TYPE_CHECKING:
    from .memory import MemoryHeader, MemoryLayout
    from .skill_usage import SkillUse

INSTRUCTION_NAMES = (".agent/AGENTS.md", "AGENTS.md", "agent.md")
IMPORT_RX = re.compile(r"(?<![\w`])@((?:~/|\.{1,2}/|/)?[\w./\\-]+\.\w+)")
MAX_IMPORT_DEPTH = 5


@dataclass
class InstructionFile:
    path: Path
    text: str


def instruction_paths(workdir: Path, home: Path) -> list[Path]:
    candidates = [home / ".agent" / "AGENTS.md"]
    workdir = workdir.resolve()
    for d in [*reversed(workdir.parents), workdir]:
        candidates += [d / name for name in INSTRUCTION_NAMES]
    seen, out = set(), []
    for p in candidates:
        try:
            if not p.is_file():
                continue
            key = p.resolve()
        except OSError:
            continue
        if key not in seen:
            seen.add(key)
            out.append(p)
    return out


def expand_imports(text: str, base: Path, home: Path, seen: set[Path], depth: int = 0) -> str:
    if depth >= MAX_IMPORT_DEPTH:
        return text
    out, in_fence = [], False
    for line in text.splitlines():
        if line.lstrip().startswith("```"):
            in_fence = not in_fence
            out.append(line)
            continue
        if in_fence:
            out.append(line)
            continue
        spans: list[str] = []

        def mask(m: re.Match[str]) -> str:
            spans.append(m.group(0))
            return f"\0{len(spans) - 1}\0"

        masked = re.sub(r"`[^`]*`", mask, line)

        def repl(m: re.Match[str]) -> str:
            raw = m.group(1)
            target = (home / raw[2:]) if raw.startswith("~/") else (base / raw)
            try:
                target = target.resolve()
                if target in seen or not target.is_file():
                    return m.group(0)
                seen.add(target)
                body = target.read_text(encoding="utf-8-sig", errors="replace")
            except OSError:
                return m.group(0)
            inner = expand_imports(body, target.parent, home, seen, depth + 1)
            return f"\n<!-- imported from {target} -->\n{inner}\n<!-- end import -->\n"

        masked = IMPORT_RX.sub(repl, masked)
        out.append(re.sub(r"\0(\d+)\0", lambda m: spans[int(m.group(1))], masked))
    return "\n".join(out)


def load_instructions(workdir: Path, home: Path) -> list[InstructionFile]:
    files = []
    for p in instruction_paths(workdir, home):
        try:
            text = p.read_text(encoding="utf-8-sig", errors="replace")
        except OSError:
            continue
        text = expand_imports(text, p.parent, home, {p.resolve()})
        if text.strip():
            files.append(InstructionFile(p, text.strip()))
    return files


def instruction_blocks(files: list[InstructionFile], max_chars: int) -> tuple[list[tuple[str, str]], int]:
    blocks = [[str(f.path), f.text] for f in files]
    total = sum(len(t) for _, t in blocks)
    dropped = 0
    i = 0
    while total > max_chars and i < len(blocks):
        over = total - max_chars
        text = blocks[i][1]
        if len(text) <= over:
            total -= len(text)
            blocks[i][1] = ""
            dropped += 1
        else:
            blocks[i][1] = "…（前段因長度上限省略）\n" + text[over + 20:]
            total = sum(len(t) for _, t in blocks)
        i += 1
    return [(path, text) for path, text in blocks], dropped


def render_instructions(files: list[InstructionFile], max_chars: int) -> str:
    if not files:
        return ""
    blocks, dropped = instruction_blocks(files, max_chars)
    parts = ["<project-instructions>",
             "以下是專案說明檔，依優先度由低到高排列；彼此衝突時以後面的為準"
             "（同層以 agent.md 優先於 AGENTS.md，較深的目錄優先於上層）。"]
    for path, text in blocks:
        if text:
            parts.append(f'<file path="{path}">\n{text}\n</file>')
    if dropped:
        parts.append(f"（另有 {dropped} 個優先度較低的說明檔因長度上限 {max_chars} 字元未載入）")
    parts.append("</project-instructions>")
    return "\n".join(parts)


class Block(NamedTuple):
    name: str
    text: str


SkillSource = Literal["personal", "project", "extra"]


@dataclass
class Skill:
    name: str
    description: str
    path: Path
    source: SkillSource = "project"
    shadows: "Skill | None" = None
    platforms: tuple[str, ...] = ()
    requires_tools: tuple[str, ...] = ()

    def body(self) -> str:
        return strip_frontmatter(self.path.read_text(encoding="utf-8-sig", errors="replace"))


def parse_simple_frontmatter(text: str) -> dict[str, str]:
    if not text.startswith("---"):
        return {}
    end = text.find("\n---", 3)
    if end == -1:
        return {}
    data: dict[str, str] = {}
    key, buf, block = None, [], False
    for line in text[3:end].splitlines():
        m = re.match(r"^([A-Za-z_][\w-]*)\s*:\s*(.*)$", line)
        if m and not line.startswith((" ", "\t")):
            if key:
                data[key] = " ".join(buf).strip()
            key, val = m.group(1), m.group(2).strip()
            block = val in (">", "|", ">-", "|-")
            buf = [] if block else [val.strip("\"'")]
        elif key and (block or line.startswith((" ", "\t", "- "))):
            buf.append(line.strip())
    if key:
        data[key] = " ".join(buf).strip()
    return data


def strip_frontmatter(text: str) -> str:
    if text.startswith("---"):
        end = text.find("\n---", 3)
        if end != -1:
            return text[end + 4:].lstrip("\n")
    return text


PLATFORM_ALIASES = {
    "windows": ("windows",), "win": ("windows",), "win32": ("windows",), "win64": ("windows",),
    "macos": ("macos",), "mac": ("macos",), "darwin": ("macos",), "osx": ("macos",),
    "linux": ("linux",), "posix": ("linux", "macos"), "unix": ("linux", "macos"),
}


def current_platform() -> str:
    if sys.platform.startswith(("win", "cygwin")):
        return "windows"
    return "macos" if sys.platform == "darwin" else "linux"


def frontmatter_list(value: str) -> list[str]:
    items = []
    for token in re.split(r"[,\s]+", value or ""):
        token = token.strip("[]\"'")
        if token and token != "-":
            items.append(token)
    return items


def skill_unmet(skill: Skill, platform: str | None = None, tool_names: Iterable[str] | None = None) -> list[str]:
    unmet = []
    if skill.platforms and (platform or current_platform()) not in skill.platforms:
        unmet.append("platforms: " + ", ".join(skill.platforms))
    if skill.requires_tools and tool_names is not None:
        have = {t.casefold() for t in tool_names}
        unmet += [f"requires-tools: {t}" for t in skill.requires_tools if t.casefold() not in have]
    return unmet


SKILL_SOURCES: tuple[SkillSource, ...] = ("personal", "project")
EXTRA_SKILL_SOURCE: SkillSource = "extra"


def skill_dirs(workdir: Path, home: Path) -> list[Path]:
    return [home / ".agent" / "skills", workdir / ".agent" / "skills"]


def skill_roots(workdir: Path, home: Path, extra: Iterable[Path] = ()) -> list[tuple[Path, SkillSource]]:
    return [*((Path(d), EXTRA_SKILL_SOURCE) for d in extra), *zip(skill_dirs(workdir, home), SKILL_SOURCES)]


def skill_files(directory: Path) -> list[Path]:
    if not directory.is_dir():
        return []
    return sorted(md for md in directory.glob("*/SKILL.md") if not md.parent.name.startswith("."))


def discover_skills(workdir: Path, home: Path, extra: Iterable[Path] = ()) -> tuple[dict[str, Skill], list[str]]:
    skills: dict[str, Skill] = {}
    errors: list[str] = []
    for d, source in skill_roots(workdir, home, extra):
        for md in skill_files(d):
            try:
                meta = parse_simple_frontmatter(md.read_text(encoding="utf-8-sig", errors="replace"))
            except OSError as e:
                errors.append(f"{md}: {e}")
                continue
            name, desc = meta.get("name") or md.parent.name, meta.get("description", "")
            if not desc:
                errors.append(f"{md}: frontmatter 缺少 description，已略過")
                continue
            platforms: list[str] = []
            for raw in frontmatter_list(meta.get("platforms", "")):
                known = PLATFORM_ALIASES.get(raw.lower())
                if known is None:
                    errors.append(f"{md}: frontmatter platforms 有無法辨識的值 {raw!r}"
                                  "（可用 windows、macos、linux、posix）")
                    known = (f"unknown:{raw}",)
                platforms += [x for x in known if x not in platforms]
            tools = frontmatter_list(meta.get("requires-tools") or meta.get("requires_tools", ""))
            skills[name] = Skill(name, desc, md, source, skills.get(name), tuple(platforms), tuple(tools))
    return skills, errors


def skill_text(skill: Skill) -> str:
    return (f"Base directory for this skill: {skill.path.parent}\n"
            f"(Paths in the skill are relative to that directory.)\n\n{skill.body()}")


def skill_command_message(skill: Skill, command: str, args: str) -> str:
    lead = f"使用者用 {command} 載入了 skill「{skill.name}」。照著這個 skill 做"
    lead += "；skill 後面是使用者這次的輸入。" if args else "。"
    parts = [lead, "", f'<skill name="{skill.name}">', skill_text(skill), "</skill>"]
    if args:
        parts += ["", args]
    return "\n".join(parts)


def listed_skills(skills: dict[str, Skill], platform: str | None = None,
                  tool_names: Iterable[str] | None = None) -> list[Skill]:
    names = None if tool_names is None else list(tool_names)
    return [s for s in skills.values() if not skill_unmet(s, platform, names)]


def render_skills(skills: dict[str, Skill], *, platform: str | None = None,
                  tool_names: Iterable[str] | None = None) -> str:
    listed = listed_skills(skills, platform, tool_names)
    if not listed:
        return ""
    lines = ["<available-skills>"]
    lines += [f"- {s.name}: {s.description}" for s in listed]
    lines.append("</available-skills>")
    return "\n".join(lines)


def _main_repo_root(dotgit: Path) -> Path:
    """.git 是檔案（git worktree 或 submodule）：照 gitdir 與 commondir 找到主 repo 的根。
    worktree 的 gitdir 是 <主>/.git/worktrees/<名>，裡面的 commondir 指回 <主>/.git，根就是它的上一層。
    沒有 commondir（submodule、--separate-git-dir）、commondir 不是名叫 .git 的資料夾（bare repo）、
    或檔案讀不到、看不懂：這個資料夾自己就是根。"""
    here = dotgit.parent
    try:
        first = (dotgit.read_text(encoding="utf-8", errors="replace").strip().splitlines() or [""])[0]
        raw = first.removeprefix("gitdir:").strip() if first.startswith("gitdir:") else ""
        if not raw:
            return here
        gitdir = (here / raw).resolve(strict=True)
        common = (gitdir / (gitdir / "commondir").read_text(encoding="utf-8", errors="replace").strip()).resolve()
        return common.parent if common.name == ".git" and common.is_dir() else here
    except (OSError, ValueError):
        return here


def git_repo_root(workdir: Path | str) -> Path:
    start = Path(workdir).resolve()
    for d in (start, *start.parents):
        dotgit = d / ".git"
        try:
            if dotgit.is_dir():
                return d
            if dotgit.is_file():
                return _main_repo_root(dotgit)
        except OSError:
            continue
    return start


def guard_root(workdir: Path | str, home: Path | str | None = None) -> Path:
    here = Path(workdir).resolve()
    root = git_repo_root(here)
    home_dir = Path(home) if home is not None else Path.home()
    try:
        at_home = root == home_dir.resolve()
    except OSError:
        at_home = False
    return Path(workdir) if root == here or at_home else root


@dataclass
class ProjectContext:
    workdir: Path
    home: Path = field(default_factory=Path.home)
    max_instruction_chars: int = 12_000
    instructions: list[InstructionFile] = field(default_factory=list)
    skills: dict[str, Skill] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)
    memories: list["MemoryHeader"] = field(default_factory=list)
    skill_paths: tuple[Path, ...] = ()
    stamp: tuple[tuple[str, int], ...] = ()
    memory_layout: "MemoryLayout | None" = None

    @classmethod
    def load(cls, workdir: Path, home: Path | None = None, max_instruction_chars: int = 12_000,
             skill_paths: Iterable[Path | str] = (), memory_layout: "MemoryLayout | None" = None) -> "ProjectContext":
        from .memory import is_auto_memory_enabled, resolve_layout, scan_headers

        workdir, home = Path(workdir).resolve(), Path(home or Path.home())
        extra = tuple(Path(p).expanduser() for p in skill_paths)
        skills, errors = discover_skills(workdir, home, extra)
        layout = memory_layout or resolve_layout(workdir, enabled=is_auto_memory_enabled())
        ctx = cls(workdir, home, max_instruction_chars, load_instructions(workdir, home), skills, errors,
                  scan_headers(layout), extra, memory_layout=layout)
        ctx.stamp = ctx.source_stamp()
        return ctx

    def reloaded(self) -> "ProjectContext":
        return ProjectContext.load(self.workdir, self.home, self.max_instruction_chars, self.skill_paths,
                                   self.memory_layout)

    def source_stamp(self) -> tuple[tuple[str, int], ...]:
        files = [*instruction_paths(self.workdir, self.home),
                 *(md for d, _ in skill_roots(self.workdir, self.home, self.skill_paths) for md in skill_files(d))]
        out = []
        for p in files:
            try:
                out.append((str(p), p.stat().st_mtime_ns))
            except OSError:
                continue
        return tuple(out)

    def is_stale(self) -> bool:
        return self.source_stamp() != self.stamp

    def find_skill(self, name: str) -> Skill | None:
        if name in self.skills:
            return self.skills[name]
        folded = [s for n, s in self.skills.items() if n.casefold() == name.casefold()]
        return folded[0] if len(folded) == 1 else None

    def skill_usage_file(self, source: str) -> Path:
        from .skill_usage import usage_path

        return usage_path(self.workdir if source == "project" else self.home)

    def record_skill_use(self, skill: Skill, via: str = "tool") -> None:
        from .skill_usage import append_use

        append_use(self.skill_usage_file(skill.source), skill.name, via)

    def skill_usage(self, source: str) -> dict[str, "SkillUse"]:
        from .skill_usage import read_totals

        return read_totals(self.skill_usage_file(source))

    def rescan_memories(self) -> list["MemoryHeader"]:
        from .memory import scan_headers

        if self.memory_layout is not None:
            self.memories = scan_headers(self.memory_layout)
        return self.memories

    def section_texts(self, tool_names: Iterable[str] | None = None) -> list[Block]:
        out: list[Block] = []
        n = len(self.instructions)
        block = render_instructions(self.instructions, self.max_instruction_chars)
        if block:
            out.append(Block(f"專案說明檔（{n} 個）", block))
        names = None if tool_names is None else list(tool_names)
        skills = render_skills(self.skills, tool_names=names)
        if skills:
            out.append(Block(f"Skill 清單（{len(listed_skills(self.skills, tool_names=names))} 個）", skills))
        layout = self.memory_layout
        if layout is not None and layout.enabled:
            from .memory import load_index, memory_prompt_section, sync_index

            sync_index(layout)
            out.append(Block("記憶", memory_prompt_section(layout, load_index(layout))))
        return out

    def instruction_sizes(self) -> list[tuple[str, str]]:
        return [(p, t) for p, t in instruction_blocks(self.instructions, self.max_instruction_chars)[0] if t]
