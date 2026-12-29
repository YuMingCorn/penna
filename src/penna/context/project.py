"""Project instruction loading, skill discovery, and ProjectContext management."""

from __future__ import annotations

import os
import re
import sys
from collections.abc import Collection, Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path, PurePath
from typing import TYPE_CHECKING, Literal, NamedTuple

from penna.config.primitives import PROJECT_DIR_NAME, penna_home, project_dir
from penna.context.frontmatter import parse_simple_frontmatter, strip_frontmatter
from penna.context.memory.store import (
    FileMemoryStore,
    MemoryHeader,
    is_safe_memory_root,
    memory_prompt_section,
    merge_headers,
    resolve_stores,
)
from penna.context.plugins import (
    PluginDiscoveryResult,
    discover_plugins,
    plugin_stamp_paths,
    resolve_contained,
)
from penna.utils.gitroot import git_repo_root, project_scan_roots, project_trust_root

if TYPE_CHECKING:
    from penna.context.skills.usage import SkillUse

INSTRUCTION_NAMES = (f"{PROJECT_DIR_NAME}/AGENTS.md", "AGENTS.md", "agent.md")
IMPORT_RX = re.compile(r"(?<![\w`])@((?:~/|\.{1,2}/|/)?[\w./\\-]+\.\w+)")
MAX_IMPORT_DEPTH = 5


@dataclass
class InstructionFile:
    path: PurePath | str
    text: str


def _user_instruction_paths(home: Path | None = None) -> list[Path]:
    p = penna_home(home) / "AGENTS.md"
    try:
        return [p] if p.is_file() else []
    except OSError:
        return []


def _load_user_instructions(home: Path | None = None) -> list[InstructionFile]:
    files: list[InstructionFile] = []
    for p in _user_instruction_paths(home):
        try:
            text = p.read_text(encoding="utf-8-sig", errors="replace")
        except OSError:
            continue
        text = expand_imports(text, p.parent, home, {p.resolve()})
        if text.strip():
            files.append(InstructionFile(p, text.strip()))
    return files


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

        def mask(m: re.Match[str], _spans: list[str] = spans) -> str:
            _spans.append(m.group(0))
            return f"\0{len(_spans) - 1}\0"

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

        def unmask(m: re.Match[str], _spans: list[str] = spans) -> str:
            return _spans[int(m.group(1))]

        masked = IMPORT_RX.sub(repl, masked)
        out.append(re.sub(r"\0(\d+)\0", unmask, masked))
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
    "plugin",
    "bundled",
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


EXTRA_SKILL_SOURCE: SkillSource = "extra"
EXTERNAL_SKILL_FAMILIES: tuple[tuple[str, SkillSource, SkillSource], ...] = (
    (".gemini", "gemini_personal", "gemini_project"),
    (".claude", "claude_personal", "claude_project"),
    (".agents", "agents_personal", "agents_project"),
)
PROJECT_SKILL_SOURCES: frozenset[SkillSource] = frozenset({"project", "agents_project", "claude_project", "gemini_project"})


PLUGIN_SKILL_SOURCE: SkillSource = "plugin"
BUNDLED_SKILL_SOURCE: SkillSource = "bundled"


def bundled_skills_dir() -> Path:
    return Path(__file__).resolve().parent.parent / "skills"


def skill_dirs(workdir: Path, home: Path | None = None) -> list[Path]:
    return [penna_home(home) / "skills", project_dir(workdir) / "skills"]


def skill_roots(workdir: Path, home: Path | None = None, extra: Iterable[Path] = (),
                *, trusted: bool = True, include_bundled: bool | None = None) -> list[tuple[Path, SkillSource]]:
    """依優先度由低到高回傳要掃描的 Skill 根目錄（discover_skills 後蓋前）。
    優先度（高到低）：.penna（專案 > 個人）> .agents（專案 > 個人）> .claude（專案 > 個人）
    > .gemini（專案 > 個人）> skillPaths > bundled。同一個實際目錄出現多次時保留優先度較高的來源。
    trusted=False 時跳過所有專案層來源，避免未受信任的儲存庫注入 Skill 指示。
    include_bundled 為 None 時，只有真實環境（home=None）自動載入內建 Skill，隔離測試傳入自訂 home 時不混入。"""
    personal_home = Path(home) if home is not None else user_home()
    work = Path(workdir)
    scan_roots = project_scan_roots(work, home=home) if trusted else ()
    load_bundled = (home is None) if include_bundled is None else bool(include_bundled)
    candidates: list[tuple[Path, SkillSource]] = []
    if load_bundled:
        candidates.append((bundled_skills_dir(), BUNDLED_SKILL_SOURCE))
    candidates.extend((Path(d), EXTRA_SKILL_SOURCE) for d in extra)
    for dotdir, personal_src, project_src in EXTERNAL_SKILL_FAMILIES:
        if personal_home is not None:
            candidates.append((personal_home / dotdir / "skills", personal_src))
        if trusted:
            for sr in scan_roots:
                candidates.append((sr / dotdir / "skills", project_src))
    candidates.append((penna_home(home) / "skills", "personal"))
    if trusted:
        for sr in scan_roots:
            candidates.append((project_dir(sr) / "skills", "project"))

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
    try:
        resolved_root = directory.resolve(strict=True)
    except (OSError, RuntimeError, ValueError):
        return []
    found: list[Path] = []
    seen: set[Path] = set()
    for pattern in ("*/SKILL.md", "*/*/SKILL.md"):
        for md in sorted(directory.glob(pattern)):
            rel = md.relative_to(directory)
            if any(part.startswith(".") for part in rel.parts[:-1]):
                continue
            resolved = resolve_contained(resolved_root, md)
            if resolved is None or not resolved.is_file():
                continue
            if md not in seen:
                seen.add(md)
                found.append(md)
    return found


def contained_agent_files(directory: Path) -> list[Path]:
    if not directory.is_dir():
        return []
    try:
        resolved_root = directory.resolve(strict=True)
    except (OSError, RuntimeError, ValueError):
        return []
    found: list[Path] = []
    for md in sorted(directory.glob("*.md")):
        if md.name.startswith("."):
            continue
        resolved = resolve_contained(resolved_root, md)
        if resolved is not None and resolved.is_file():
            found.append(md)
    return found


def _agent_stamp_paths(workdir: Path, home: Path | None = None, *, trusted: bool = True) -> list[Path]:
    dirs = [penna_home(home) / "agents"]
    if trusted:
        dirs.extend(project_dir(sr) / "agents" for sr in project_scan_roots(workdir, home=home))
    seen: set[str] = set()
    out: list[Path] = []
    for folder in dirs:
        resolved = safe_resolve(folder)
        key = os.path.normcase(str(resolved if resolved is not None else folder))
        if key in seen:
            continue
        seen.add(key)
        out.extend(contained_agent_files(folder))
    return out


def _warn_untrusted_project_skills(workdir: Path, home: Path | None, errors: list[str]) -> None:
    personal_home = Path(home) if home is not None else user_home()
    personal_roots: set[str] = set()
    personal_candidates = [penna_home(home) / "skills"]
    if personal_home is not None:
        personal_candidates.extend(personal_home / dotdir / "skills" for dotdir, _, _ in EXTERNAL_SKILL_FAMILIES)
    for pdir in personal_candidates:
        resolved_p = safe_resolve(pdir)
        personal_roots.add(os.path.normcase(str(resolved_p if resolved_p is not None else pdir)))
    seen_skipped: set[str] = set()
    for sr in project_scan_roots(workdir, home=home):
        cand_dirs = [project_dir(sr) / "skills", *(sr / dotdir / "skills" for dotdir, _, _ in EXTERNAL_SKILL_FAMILIES)]
        for folder in cand_dirs:
            resolved_f = safe_resolve(folder)
            key = os.path.normcase(str(resolved_f if resolved_f is not None else folder))
            if key in personal_roots or key in seen_skipped:
                continue
            seen_skipped.add(key)
            if skipped := skill_files(folder):
                errors.append(
                    f"{folder}: 專案尚未受信任，{len(skipped)} 個專案 Skill 已略過"
                    "（信任這個資料夾後才會載入，見 /trust）"
                )


def _load_skill_from_md(
    md: Path,
    root_dir: Path,
    source: SkillSource,
    *,
    is_project_source: bool,
    plugin_prefixes_folded: set[str],
    existing: dict[str, Skill],
    errors: list[str],
) -> Skill | None:
    try:
        meta = parse_simple_frontmatter(md.read_text(encoding="utf-8-sig", errors="replace"))
    except OSError as e:
        errors.append(f"{md}: {e}")
        return None
    rel_parts = md.relative_to(root_dir).parts[:-1]
    leaf_name = (meta.get("name") or md.parent.name).strip()
    if len(rel_parts) >= 2:
        group = rel_parts[0]
        if is_project_source and group.casefold() in plugin_prefixes_folded:
            errors.append(f"{md}: 專案巢狀 Skill 前綴 {group!r} 與已安裝外掛衝突，已略過")
            return None
        name = f"{group}:{leaf_name}" if ":" not in leaf_name else leaf_name
    else:
        name = leaf_name
    if is_project_source and ":" in name:
        prefix_part = name.split(":", 1)[0].strip()
        if prefix_part.casefold() in plugin_prefixes_folded:
            errors.append(f"{md}: 專案 Skill 名稱 {name!r} 不可冒用已安裝外掛前綴 {prefix_part!r}，已略過")
            return None
    desc = meta.get("description", "")
    if not desc:
        errors.append(f"{md}: frontmatter 缺少 description，已略過")
        return None
    platforms: list[str] = []
    for raw in frontmatter_list(meta.get("platforms", "")):
        known = PLATFORM_ALIASES.get(raw.lower())
        if known is None:
            errors.append(f"{md}: frontmatter platforms 有無法辨識的值 {raw!r}"
                          "（可用 windows、macos、linux、posix）")
            known = (f"unknown:{raw}",)
        platforms += [x for x in known if x not in platforms]
    tools = frontmatter_list(meta.get("requires-tools") or meta.get("requires_tools", ""))
    return Skill(name, desc, md, source, existing.get(name), tuple(platforms), tuple(tools))


def discover_skills(workdir: Path, home: Path | None = None, extra: Iterable[Path] = (),
                    *, trusted: bool = True, include_bundled: bool | None = None,
                    plugin_paths: Iterable[Path | str] = (),
                    disabled_plugins: Collection[str] = (),
                    include_plugins: bool = True,
                    plugin_discovery: PluginDiscoveryResult | None = None) -> tuple[dict[str, Skill], list[str]]:
    skills: dict[str, Skill] = {}
    errors: list[str] = []
    trust_root = project_trust_root(workdir, home=home)
    discovery = (
        plugin_discovery
        if (include_plugins and plugin_discovery is not None)
        else (discover_plugins(home=home, plugin_paths=tuple(plugin_paths), disabled_plugins=disabled_plugins,
                               workdir=trust_root, trusted=trusted)
              if include_plugins else None)
    )
    plugin_prefixes_folded = {p.prefix.casefold() for p in discovery.packs} if discovery is not None else set()

    if not trusted:
        _warn_untrusted_project_skills(workdir, home, errors)

    for d, source in skill_roots(workdir, home, extra, trusted=trusted, include_bundled=include_bundled):
        is_project_source = source.endswith("_project") or source == "project"
        for md in skill_files(d):
            skill = _load_skill_from_md(
                md,
                d,
                source,
                is_project_source=is_project_source,
                plugin_prefixes_folded=plugin_prefixes_folded,
                existing=skills,
                errors=errors,
            )
            if skill is not None:
                skills[skill.name] = skill
    if include_plugins and discovery is not None:
        for asset in discovery.skills.values():
            if asset.qualified_name not in skills:
                skills[asset.qualified_name] = Skill(
                    asset.qualified_name,
                    asset.description,
                    asset.path,
                    PLUGIN_SKILL_SOURCE,
                    None,
                    asset.platforms,
                    asset.requires_tools,
                )
    return skills, errors


SKILL_CATALOG_WINDOW_FRACTION = 0.02
SKILL_CATALOG_CHARS_PER_TOKEN = 4
SKILL_CATALOG_MIN_CHARS = 1_000
SKILL_CATALOG_MAX_CHARS = 6_000
SKILL_CATALOG_DEFAULT_CHARS = 4_000
SKILL_DESC_MAX_CHARS = 120
SKILL_BODY_WARN_LINES = 500
SKILL_BODY_HARD_MAX_LINES = 800
SKILL_BODY_HARD_MAX_CHARS = 32_000

_SKILL_SOURCE_PRIORITY: dict[SkillSource, int] = {
    "project": 0,
    "personal": 1,
    "bundled": 2,
    "agents_project": 3,
    "agents_personal": 4,
    "claude_project": 5,
    "claude_personal": 6,
    "gemini_project": 7,
    "gemini_personal": 8,
    "extra": 9,
    "plugin": 10,
}


def skill_catalog_budget_chars(context_tokens: int = 0) -> int:
    """Deterministic character budget for `<available-skills>`, scaled at 2% of context window (ADR 0002)."""
    if context_tokens <= 0:
        return SKILL_CATALOG_DEFAULT_CHARS
    scaled = int(context_tokens * SKILL_CATALOG_WINDOW_FRACTION * SKILL_CATALOG_CHARS_PER_TOKEN)
    return max(SKILL_CATALOG_MIN_CHARS, min(SKILL_CATALOG_MAX_CHARS, scaled))


def skill_text(skill: Skill, *, warn_lines: int = SKILL_BODY_WARN_LINES,
               max_lines: int = SKILL_BODY_HARD_MAX_LINES,
               max_chars: int = SKILL_BODY_HARD_MAX_CHARS) -> str:
    body = skill.body()
    lines = body.splitlines()
    line_count = len(lines)
    notice = ""
    if line_count > max_lines or len(body) > max_chars:
        trimmed = "\n".join(lines[:max_lines])
        if len(trimmed) > max_chars:
            trimmed = trimmed[:max_chars]
        omitted_lines = max(0, line_count - len(trimmed.splitlines()))
        omitted_chars = max(0, len(body) - len(trimmed))
        notice = (
            f"[Warning: SKILL.md for '{skill.name}' exceeded the hard size ceiling "
            f"({line_count} lines, {len(body)} chars; limit {max_lines} lines / {max_chars} chars) "
            f"and was truncated ({omitted_lines} lines / {omitted_chars} chars omitted). "
            "Keep SKILL.md under 500 lines and move detailed material into sibling "
            "references/, scripts/, and assets/ folders under three-tier progressive disclosure.]\n\n"
        )
        body = trimmed
    elif line_count > warn_lines:
        notice = (
            f"[Warning: SKILL.md for '{skill.name}' is {line_count} lines (recommended target <= {warn_lines} lines). "
            "Move extended references, scripts, or templates into sibling references/, scripts/, and assets/ folders.]\n\n"
        )
    return (f"Base directory for this skill: {skill.path.parent}\n"
            f"(Paths in the skill are relative to that directory.)\n\n{notice}{body}")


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


def _compact_skill_desc(description: str, max_chars: int = SKILL_DESC_MAX_CHARS) -> str:
    one_line = " ".join(description.split())
    if max_chars > 0 and len(one_line) > max_chars:
        return one_line[:max(1, max_chars - 1)].rstrip() + "…"
    return one_line


def render_skills(skills: dict[str, Skill], *, platform: str | None = None,
                  tool_names: Iterable[str] | None = None,
                  context_tokens: int = 0,
                  max_chars: int | None = None,
                  usage: dict[str, "SkillUse"] | None = None) -> str:
    del usage   # kept for signature compatibility; ordering stays strictly deterministic for KV-cache reuse
    listed = listed_skills(skills, platform, tool_names)
    if not listed:
        return ""
    budget = skill_catalog_budget_chars(context_tokens) if max_chars is None else max(128, int(max_chars))

    def _rank(s: Skill) -> tuple[int, str]:
        return (_SKILL_SOURCE_PRIORITY.get(s.source, 99), s.name.casefold())

    ordered = sorted(listed, key=_rank)
    header = "<available-skills>"
    footer = "</available-skills>"
    body_budget = max(0, budget - len(header) - len(footer) - 2)
    chosen: list[str] = []
    used = 0
    for idx, s in enumerate(ordered):
        entry = f"- {s.name}: {_compact_skill_desc(s.description)}"
        rem_after = len(ordered) - (idx + 1)
        note = (f"\n- ... (+{rem_after} more skills omitted by context budget; "
                "invoke by exact name with Skill or /<name>)") if rem_after > 0 else ""
        extra = (1 if chosen else 0) + len(entry)
        if chosen and used + extra + len(note) > body_budget:
            break
        if not chosen and len(entry) > body_budget:
            entry = entry[:max(24, body_budget - len(note) - 1)] + "…"
            chosen.append(entry)
            used = len(entry)
            break
        chosen.append(entry)
        used += extra
    omitted = len(ordered) - len(chosen)
    if omitted > 0:
        chosen.append(f"- ... (+{omitted} more skills omitted by context budget; "
                      "invoke by exact name with Skill or /<name>)")
    return "\n".join([header, *chosen, footer])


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
    trusted: bool = True
    include_bundled: bool | None = None
    plugin_paths: tuple[Path, ...] = ()
    disabled_plugins: tuple[str, ...] = ()
    approved_plugin_exec: tuple[str, ...] = ()
    include_plugins: bool = True
    plugin_discovery: PluginDiscoveryResult | None = None
    memory_read_only: bool = False
    remote_workdir: str | None = None
    remote_instructions: tuple[InstructionFile, ...] = ()

    @classmethod
    def load(cls, workdir: Path, home: Path | None = None, max_instruction_chars: int = 12_000,
             skill_paths: Iterable[Path | str] = (), memory_stores: Sequence[FileMemoryStore] | None = None,
             *, trusted: bool = True, include_bundled: bool | None = None,
             plugin_paths: Iterable[Path | str] = (),
             disabled_plugins: Collection[str] = (),
             approved_plugin_exec: Collection[str] = (),
             include_plugins: bool = True,
             memory_read_only: bool = False,
             remote_workdir: str | None = None,
             remote_instructions: Sequence[InstructionFile] = ()) -> "ProjectContext":
        home = (safe_resolve(home) or Path(home)) if home is not None else None
        extra = tuple(Path(p).expanduser() for p in skill_paths)
        p_paths = tuple(Path(p).expanduser() for p in plugin_paths)
        disabled = tuple(sorted({str(d).strip() for d in disabled_plugins if str(d).strip()}, key=str.casefold))
        approved = tuple(sorted({str(a).strip() for a in approved_plugin_exec if str(a).strip()}, key=str.casefold))
        if remote_workdir is not None:
            safe_anchor = penna_home(home)
            discovery = (
                discover_plugins(
                    home=home,
                    plugin_paths=p_paths,
                    disabled_plugins=disabled,
                    workdir=None,
                    trusted=False,
                    approved_plugin_exec=approved,
                )
                if include_plugins else None
            )
            skills, errors = discover_skills(
                safe_anchor, home, extra, trusted=False, include_bundled=include_bundled,
                plugin_paths=p_paths, disabled_plugins=disabled,
                include_plugins=include_plugins, plugin_discovery=discovery,
            )
            remote_inst = tuple(remote_instructions)
            instructions = [*_load_user_instructions(home), *remote_inst]
            ctx = cls(
                Path(workdir), home, max_instruction_chars, instructions, skills, errors,
                [], extra, memory_stores=(), trusted=False, include_bundled=include_bundled,
                plugin_paths=p_paths, disabled_plugins=disabled, approved_plugin_exec=approved,
                include_plugins=include_plugins, plugin_discovery=discovery, memory_read_only=True,
                remote_workdir=remote_workdir, remote_instructions=remote_inst,
            )
            ctx.stamp = ctx.source_stamp()
            return ctx
        workdir = Path(workdir).resolve()
        trust_root = project_trust_root(workdir, home=home)
        discovery = (
            discover_plugins(
                home=home,
                plugin_paths=p_paths,
                disabled_plugins=disabled,
                workdir=trust_root,
                trusted=trusted,
                approved_plugin_exec=approved,
            )
            if include_plugins else None
        )
        skills, errors = discover_skills(
            workdir, home, extra, trusted=trusted, include_bundled=include_bundled,
            plugin_paths=p_paths, disabled_plugins=disabled,
            include_plugins=include_plugins, plugin_discovery=discovery,
        )
        stores = resolve_stores(workdir) if memory_stores is None else memory_stores     # 沒給就用預設位置；給 [] 是關閉
        safe_stores = tuple(s for s in stores if is_safe_memory_root(s, workdir))
        ctx = cls(workdir, home, max_instruction_chars, load_instructions(workdir, home), skills, errors,
                  merge_headers(safe_stores), extra, memory_stores=stores, trusted=trusted, include_bundled=include_bundled,
                  plugin_paths=p_paths, disabled_plugins=disabled, approved_plugin_exec=approved,
                  include_plugins=include_plugins, plugin_discovery=discovery, memory_read_only=memory_read_only)
        ctx.stamp = ctx.source_stamp()
        return ctx

    def reloaded(self, skill_paths: Iterable[Path | str] | None = None,
                 *, plugin_paths: Iterable[Path | str] | None = None,
                 disabled_plugins: Collection[str] | None = None,
                 approved_plugin_exec: Collection[str] | None = None,
                 trusted: bool | None = None,
                 memory_read_only: bool | None = None) -> "ProjectContext":
        """重新讀一次；skill_paths 有給就換成新的額外 Skill 位置（設定檔的 skillPaths 改了）。"""
        paths = self.skill_paths if skill_paths is None else skill_paths
        p_paths = self.plugin_paths if plugin_paths is None else plugin_paths
        disabled = self.disabled_plugins if disabled_plugins is None else disabled_plugins
        approved = self.approved_plugin_exec if approved_plugin_exec is None else approved_plugin_exec
        is_trusted = self.trusted if trusted is None else bool(trusted)
        is_mem_ro = self.memory_read_only if memory_read_only is None else bool(memory_read_only)
        return ProjectContext.load(self.workdir, self.home, self.max_instruction_chars, paths, self.memory_stores,
                                   trusted=is_trusted, include_bundled=self.include_bundled,
                                   plugin_paths=p_paths, disabled_plugins=disabled,
                                   approved_plugin_exec=approved,
                                   include_plugins=self.include_plugins,
                                   memory_read_only=is_mem_ro,
                                   remote_workdir=self.remote_workdir,
                                   remote_instructions=self.remote_instructions)

    def source_stamp(self, skill_paths: Iterable[Path | str] | None = None,
                     *, plugin_paths: Iterable[Path | str] | None = None
                     ) -> tuple[tuple[str, ...], tuple[tuple[str, int, int], ...]]:
        """額外 Skill 位置的清單，加上每個說明檔、SKILL.md 與 agent 定義檔的（路徑, mtime_ns, 大小）。
        新增或刪除檔案時清單會變；大小也要比，因為 Windows 上很快的連續寫入可能留下相同的 mtime。"""
        extra = self.skill_paths if skill_paths is None else tuple(Path(p).expanduser() for p in skill_paths)
        p_paths = self.plugin_paths if plugin_paths is None else tuple(Path(p).expanduser() for p in plugin_paths)
        if self.remote_workdir is not None:
            safe_anchor = penna_home(self.home)
            files = [*_user_instruction_paths(self.home),
                     *(md for d, _ in skill_roots(safe_anchor, self.home, extra, trusted=False,
                                                  include_bundled=self.include_bundled) for md in skill_files(d)),
                     *_agent_stamp_paths(safe_anchor, self.home, trusted=False)]
            if self.include_plugins:
                files.extend(plugin_stamp_paths(home=self.home, plugin_paths=p_paths,
                                                workdir=None, trusted=False))
        else:
            files = [*instruction_paths(self.workdir, self.home),
                     *(md for d, _ in skill_roots(self.workdir, self.home, extra, trusted=self.trusted,
                                                  include_bundled=self.include_bundled) for md in skill_files(d)),
                     *_agent_stamp_paths(self.workdir, self.home, trusted=self.trusted)]
            if self.include_plugins:
                files.extend(plugin_stamp_paths(home=self.home, plugin_paths=p_paths,
                                                workdir=project_trust_root(self.workdir, home=self.home),
                                                trusted=self.trusted))
        out = []
        for p in files:
            try:
                st = p.stat()
            except OSError:
                continue
            out.append((str(p), st.st_mtime_ns, st.st_size))
        return tuple(str(root) for root in (*extra, *p_paths)), tuple(out)

    def is_stale(
        self,
        skill_paths: Iterable[Path | str] | None = None,
        *,
        plugin_paths: Iterable[Path | str] | None = None,
        disabled_plugins: Collection[str] | None = None,
    ) -> bool:
        """skill_paths / plugin_paths / disabled_plugins 有給時，一併比對設定檔裡的變動。"""
        if disabled_plugins is not None:
            wanted = tuple(sorted({str(d).strip() for d in disabled_plugins if str(d).strip()}, key=str.casefold))
            if wanted != self.disabled_plugins:
                return True
        return self.source_stamp(skill_paths, plugin_paths=plugin_paths) != self.stamp

    def find_skill(self, name: str) -> Skill | None:
        if name in self.skills:
            return self.skills[name]
        key = name.casefold()
        folded = [s for n, s in self.skills.items() if n.casefold() == key]
        if len(folded) == 1:
            return folded[0]
        if ":" not in name:
            suffix = [s for n, s in self.skills.items() if n.rsplit(":", 1)[-1].casefold() == key]
            if len(suffix) == 1:
                return suffix[0]
        return None

    def ambiguous_skills(self, name: str) -> list[str]:
        if ":" in name or not name:
            return []
        key = name.casefold()
        matches = sorted(n for n in self.skills if n.rsplit(":", 1)[-1].casefold() == key)
        return matches if len(matches) > 1 else []

    def verified_skill_read_roots(self) -> tuple[Path, ...]:
        """Canonical directories of discovered, validated skills safe for read-only access."""
        unique: dict[str, Path] = {}
        for skill in self.skills.values():
            if not self.trusted and skill.source in PROJECT_SKILL_SOURCES:
                continue
            resolved = safe_resolve(skill.path.parent)
            if resolved is None:
                continue
            unique.setdefault(os.path.normcase(str(resolved)), resolved)
        return tuple(sorted(unique.values(), key=lambda p: os.path.normcase(str(p))))

    def skill_usage_file(self, source: str) -> Path:
        from penna.context.skills.usage import usage_path

        use_project = source == "project" and self.remote_workdir is None
        return usage_path(project_dir(self.workdir) if use_project else penna_home(self.home))

    def record_skill_use(self, skill: Skill, via: str = "tool") -> None:
        from penna.context.skills.usage import append_use

        append_use(self.skill_usage_file(skill.source), skill.name, via)

    def skill_usage(self, source: str) -> dict[str, "SkillUse"]:
        from penna.context.skills.usage import read_totals

        return read_totals(self.skill_usage_file(source))

    def rescan_memories(self) -> list["MemoryHeader"]:
        safe_stores = tuple(s for s in self.memory_stores if is_safe_memory_root(s, self.workdir))
        self.memories = merge_headers(safe_stores)
        return self.memories

    def memory_counts_by_scope(self) -> dict[str, int]:
        """即時掃描各記憶 store 的主題數（不經 merge_headers 跨層去重或合併截斷），並同步 self.memories。"""
        safe_stores = tuple(s for s in self.memory_stores if is_safe_memory_root(s, self.workdir))
        counts: dict[str, int] = {store.scope: len(store.headers()) for store in safe_stores}
        self.memories = merge_headers(safe_stores)
        return counts

    def section_texts(self, tool_names: Iterable[str] | None = None,
                      *, context_tokens: int = 0,
                      include_skills: bool = True,
                      include_memory: bool = True,
                      memory_read_only: bool | None = None) -> list[Block]:
        out: list[Block] = []
        n = len(self.instructions)
        block = render_instructions(self.instructions, self.max_instruction_chars)
        if block:
            out.append(Block(f"專案說明檔（{n} 個）", block))
        if include_skills:
            names = None if tool_names is None else list(tool_names)
            skills = render_skills(self.skills, tool_names=names, context_tokens=context_tokens)
            if skills:
                out.append(Block(f"Skill 清單（{len(listed_skills(self.skills, tool_names=names))} 個）", skills))
        if include_memory and self.memory_stores:
            # Strictly read-only snapshot at startup: never auto-create or mutate MEMORY.md on disk.
            safe_stores = tuple(s for s in self.memory_stores if is_safe_memory_root(s, self.workdir))
            if safe_stores:
                effective_ro = self.memory_read_only if memory_read_only is None else bool(memory_read_only)
                mem_section = memory_prompt_section(safe_stores, verify_hashes=True, read_only=effective_ro)
                if mem_section:
                    out.append(Block("記憶", mem_section))
        return out

    def instruction_sizes(self) -> list[tuple[str, str]]:
        return [(p, t) for p, t in instruction_blocks(self.instructions, self.max_instruction_chars)[0] if t]
