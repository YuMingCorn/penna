from __future__ import annotations

import os
import re
import sys
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Literal, NamedTuple

from ..utils.gitroot import git_repo_root
from .config import PROJECT_DIR_NAME, penna_home, project_dir
from .frontmatter import parse_simple_frontmatter, strip_frontmatter
from .memory import FileMemoryStore, MemoryHeader, memory_prompt_section, merge_headers, resolve_stores, sync_index

if TYPE_CHECKING:
    from .skill_usage import SkillUse

INSTRUCTION_NAMES = (f"{PROJECT_DIR_NAME}/AGENTS.md", "AGENTS.md", "agent.md")
IMPORT_RX = re.compile(r"(?<![\w`])@((?:~/|\.{1,2}/|/)?[\w./\\-]+\.\w+)")
MAX_IMPORT_DEPTH = 5


@dataclass
class InstructionFile:
    path: Path
    text: str


def instruction_paths(workdir: Path, home: Path | None = None) -> list[Path]:
    candidates = [penna_home(home) / "AGENTS.md"]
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


def expand_imports(text: str, base: Path, home: Path | None, seen: set[Path], depth: int = 0) -> str:
    """展開 @路徑 匯入。home 為 None 時，@~/ 用 Path.home()；找不到家目錄就保留原文不展開。"""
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
            try:
                if raw.startswith("~/"):
                    target = (home if home is not None else Path.home()) / raw[2:]
                else:
                    target = base / raw
                target = target.resolve()
                if target in seen or not target.is_file():
                    return m.group(0)
                seen.add(target)
                body = target.read_text(encoding="utf-8-sig", errors="replace")
            except (OSError, RuntimeError):     # RuntimeError：Path.home() 找不到家目錄
                return m.group(0)
            inner = expand_imports(body, target.parent, home, seen, depth + 1)
            return f"\n<!-- imported from {target} -->\n{inner}\n<!-- end import -->\n"

        masked = IMPORT_RX.sub(repl, masked)
        out.append(re.sub(r"\0(\d+)\0", lambda m: spans[int(m.group(1))], masked))
    return "\n".join(out)


def load_instructions(workdir: Path, home: Path | None = None) -> list[InstructionFile]:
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


SkillSource = Literal[
    "personal",
    "project",
    "agents_personal",
    "agents_project",
    "claude_personal",
    "claude_project",
    "gemini_personal",
    "gemini_project",
    "extra",
]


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
EXTERNAL_SKILL_FAMILIES: tuple[tuple[str, SkillSource, SkillSource], ...] = (
    (".gemini", "gemini_personal", "gemini_project"),
    (".claude", "claude_personal", "claude_project"),
    (".agents", "agents_personal", "agents_project"),
)


def skill_dirs(workdir: Path, home: Path | None = None) -> list[Path]:
    return [penna_home(home) / "skills", project_dir(workdir) / "skills"]


def skill_roots(workdir: Path, home: Path | None = None, extra: Iterable[Path] = ()) -> list[tuple[Path, SkillSource]]:
    """依優先度由低到高回傳要掃描的 Skill 根目錄（discover_skills 後蓋前）。
    優先度（高到低）：.penna（專案 > 個人）> .agents（專案 > 個人）> .claude（專案 > 個人）
    > .gemini（專案 > 個人）> skillPaths。同一個實際目錄出現多次時保留優先度較高的來源。"""
    personal_home = Path(home) if home is not None else user_home()
    work = Path(workdir)
    candidates: list[tuple[Path, SkillSource]] = [(Path(d), EXTRA_SKILL_SOURCE) for d in extra]
    for dotdir, personal_src, project_src in EXTERNAL_SKILL_FAMILIES:
        if personal_home is not None:
            candidates.append((personal_home / dotdir / "skills", personal_src))
        candidates.append((work / dotdir / "skills", project_src))
    candidates.extend(zip(skill_dirs(work, home), SKILL_SOURCES))

    seen: set[str] = set()
    high_to_low: list[tuple[Path, SkillSource]] = []
    for root, source in reversed(candidates):
        resolved = safe_resolve(root)
        key = os.path.normcase(str(resolved if resolved is not None else root))
        if key in seen:
            continue
        seen.add(key)
        high_to_low.append((root, source))
    high_to_low.reverse()
    return high_to_low


def skill_files(directory: Path) -> list[Path]:
    if not directory.is_dir():
        return []
    return sorted(md for md in directory.glob("*/SKILL.md") if not md.parent.name.startswith("."))


def discover_skills(workdir: Path, home: Path | None = None, extra: Iterable[Path] = ()) -> tuple[dict[str, Skill], list[str]]:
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


def skill_command_message(skill: Skill, command: str, args: str, unmet: Sequence[str] = ()) -> str:
    """unmet 是 skill_unmet 的結果：有不符的條件時多一行提醒，模型才知道哪些步驟這次做不到。"""
    lead = f"使用者用 {command} 載入了 skill「{skill.name}」。照著這個 skill 做"
    lead += "；skill 後面是使用者這次的輸入。" if args else "。"
    parts = [lead]
    if unmet:
        parts.append("注意：這個 skill 有條件目前不符（" + "；".join(unmet) + "）。缺少的工具這次不能用；"
                     "做不到的步驟要跟使用者說明。")
    parts += ["", f'<skill name="{skill.name}">', skill_text(skill), "</skill>"]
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


def user_home() -> Path | None:
    """Path.home()；找不到家目錄（RuntimeError，舊版 Python 是 KeyError）時回 None，不讓呼叫端崩潰。"""
    try:
        return Path.home()
    except (RuntimeError, KeyError, OSError):
        return None


def safe_resolve(path: Path | str | None) -> Path | None:
    """path.resolve()；path 是 None、空字串或 resolve 失敗（OSError、RuntimeError：符號連結迴圈）時回 None。"""
    if path is None or (isinstance(path, str) and not path.strip()):
        return None
    try:
        return Path(path).resolve()
    except (OSError, RuntimeError, TypeError, ValueError):
        return None


def guard_root(workdir: Path | str, home: Path | str | None = None) -> Path:
    here = Path(workdir).resolve()
    root = git_repo_root(here)
    home_dir = safe_resolve(home if home is not None else user_home())
    at_home = home_dir is not None and root == home_dir
    return Path(workdir) if root == here or at_home else root


@dataclass
class ProjectContext:
    workdir: Path
    home: Path | None = None    # 使用者的家目錄；None 時用 PENNA_HOME 或 ~/.penna（測試才會給）
    max_instruction_chars: int = 12_000
    instructions: list[InstructionFile] = field(default_factory=list)
    skills: dict[str, Skill] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)
    memories: list["MemoryHeader"] = field(default_factory=list)
    skill_paths: tuple[Path, ...] = ()
    stamp: tuple[tuple[str, ...], tuple[tuple[str, int, int], ...]] = ((), ())
    memory_stores: Sequence[FileMemoryStore] = ()      # 空的＝記憶關閉

    @classmethod
    def load(cls, workdir: Path, home: Path | None = None, max_instruction_chars: int = 12_000,
             skill_paths: Iterable[Path | str] = (), memory_stores: Sequence[FileMemoryStore] | None = None) -> "ProjectContext":
        workdir, home = Path(workdir).resolve(), ((safe_resolve(home) or Path(home)) if home is not None else None)
        extra = tuple(Path(p).expanduser() for p in skill_paths)
        skills, errors = discover_skills(workdir, home, extra)
        stores = resolve_stores(workdir) if memory_stores is None else memory_stores     # 沒給就用預設位置；給 [] 是關閉
        ctx = cls(workdir, home, max_instruction_chars, load_instructions(workdir, home), skills, errors,
                  merge_headers(stores), extra, memory_stores=stores)
        ctx.stamp = ctx.source_stamp()
        return ctx

    def reloaded(self, skill_paths: Iterable[Path | str] | None = None) -> "ProjectContext":
        """重新讀一次；skill_paths 有給就換成新的額外 Skill 位置（設定檔的 skillPaths 改了）。"""
        paths = self.skill_paths if skill_paths is None else skill_paths
        return ProjectContext.load(self.workdir, self.home, self.max_instruction_chars, paths, self.memory_stores)

    def source_stamp(self, skill_paths: Iterable[Path | str] | None = None
                     ) -> tuple[tuple[str, ...], tuple[tuple[str, int, int], ...]]:
        """額外 Skill 位置的清單，加上每個說明檔與 SKILL.md 的（路徑, mtime_ns, 大小）。
        新增或刪除 Skill 時檔案清單會變；大小也要比，因為 Windows 上很快的連續寫入可能留下相同的 mtime。"""
        extra = self.skill_paths if skill_paths is None else tuple(Path(p).expanduser() for p in skill_paths)
        files = [*instruction_paths(self.workdir, self.home),
                 *(md for d, _ in skill_roots(self.workdir, self.home, extra) for md in skill_files(d))]
        out = []
        for p in files:
            try:
                st = p.stat()
            except OSError:
                continue
            out.append((str(p), st.st_mtime_ns, st.st_size))
        return tuple(str(root) for root in extra), tuple(out)

    def is_stale(self, skill_paths: Iterable[Path | str] | None = None) -> bool:
        """skill_paths 有給時，也比對設定檔裡目前的額外 Skill 位置。"""
        return self.source_stamp(skill_paths) != self.stamp

    def find_skill(self, name: str) -> Skill | None:
        if name in self.skills:
            return self.skills[name]
        folded = [s for n, s in self.skills.items() if n.casefold() == name.casefold()]
        return folded[0] if len(folded) == 1 else None

    def skill_usage_file(self, source: str) -> Path:
        from .skill_usage import usage_path

        return usage_path(project_dir(self.workdir) if source == "project" else penna_home(self.home))

    def record_skill_use(self, skill: Skill, via: str = "tool") -> None:
        from .skill_usage import append_use

        append_use(self.skill_usage_file(skill.source), skill.name, via)

    def skill_usage(self, source: str) -> dict[str, "SkillUse"]:
        from .skill_usage import read_totals

        return read_totals(self.skill_usage_file(source))

    def rescan_memories(self) -> list["MemoryHeader"]:
        self.memories = merge_headers(self.memory_stores)
        return self.memories

    def memory_stamp(self) -> tuple[tuple[str, int, int], ...]:
        """每個記憶 store 內主題檔的（路徑, mtime_ns, 大小）快照，供 /context 與 /memory 檢查即時變動。"""
        out: list[tuple[str, int, int]] = []
        for store in self.memory_stores:
            root = getattr(store, "root", None)
            if root is None or not root.is_dir():
                continue
            for h in store.headers():
                p = root / h.rel
                try:
                    st = p.stat()
                except OSError:
                    continue
                out.append((str(p), st.st_mtime_ns, st.st_size))
        return tuple(out)

    def memory_counts_by_scope(self) -> dict[str, int]:
        """即時掃描各記憶 store 的主題數（不經 merge_headers 跨層去重或合併截斷），並同步 self.memories。"""
        counts: dict[str, int] = {store.scope: len(store.headers()) for store in self.memory_stores}
        self.memories = merge_headers(self.memory_stores)
        return counts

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
        if self.memory_stores:
            for store in self.memory_stores:
                sync_index(store)
            out.append(Block("記憶", memory_prompt_section(self.memory_stores)))
        return out

    def instruction_sizes(self) -> list[tuple[str, str]]:
        return [(p, t) for p, t in instruction_blocks(self.instructions, self.max_instruction_chars)[0] if t]
