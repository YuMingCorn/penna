"""專案上下文：專案說明檔（.agent/AGENTS.md / AGENTS.md / agent.md）、Skill、記憶。

都在系統提示裡出現，順序：專案說明檔 → 可用 Skill 清單 → 記憶。

專案說明檔
  讀取順序（後讀的優先）：~/.agent/AGENTS.md，
  再從檔案系統根目錄一路到工作目錄，每一層依序讀 .agent/AGENTS.md、AGENTS.md、agent.md。
  越深的目錄越晚讀；系統提示會告訴模型「衝突時以後面的為準」。
  支援 `@路徑` 匯入（相對於該檔所在目錄，可用 ~/；最多 5 層，不重複匯入；程式碼區塊內不展開）。
  總長度上限 AGENT_INSTRUCTION_MAX_CHARS（預設 12000）：超過時先截掉優先度最低（最早讀）的內容。

Skill
  搜尋 ~/.agent/skills 與 <工作目錄>/.agent/skills 底下的
  <名稱>/SKILL.md（frontmatter 需有 name、description；同名時後找到的覆蓋前面）。
  系統提示只放名稱與描述，全文由 Skill 工具載入。

記憶
  每個專案一個資料夾，在使用者設定資料夾底下（見 context/memory.py）：索引 MEMORY.md 加上一個主題一個 .md。
  系統提示放一段固定說明（資料夾路徑、四種類型、怎麼存）加索引內容（200 行與 25 KB 上限）；每次組系統提示都重讀索引，
  所以模型用 Write / Edit 改過之後下一輪就看得到。啟動時另外掃描各主題檔的前 30 行（標題），
  供依使用者輸入挑選相關記憶。
"""

from __future__ import annotations

import re
import sys
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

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
    """依優先度由低到高回傳存在的專案說明檔。"""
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
    """展開 @路徑 匯入。程式碼區塊（``` 圍住的）與行內程式碼不展開。"""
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
        # 行內程式碼 `...` 裡的 @ 不處理：先把行內程式碼換成佔位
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
    """拆成 (path, 內容) 並套用長度上限（超過時先截優先度最低的檔案）。回傳 (區塊, 整個被丟掉的檔案數)。
    `render_instructions` 就是把它們包進外框，所以輸出逐字相同。"""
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


@dataclass
class Skill:
    name: str
    description: str
    path: Path
    source: str = "project"          # "personal" 或 "project"：檔案是在哪一層找到的
    shadows: "Skill | None" = None   # 被這個 Skill 取代的同名 Skill（可串成鏈）
    platforms: tuple[str, ...] = ()       # frontmatter platforms（正規化後）；空的表示不限平台
    requires_tools: tuple[str, ...] = ()  # frontmatter requires-tools：需要的 penna 工具名稱

    def body(self) -> str:
        return strip_frontmatter(self.path.read_text(encoding="utf-8-sig", errors="replace"))


def parse_frontmatter(text: str) -> dict[str, str]:
    """只支援簡單的 YAML：key: value、引號、以 > 或 | 開頭的多行值、區塊清單（`- 項目`，縮排或不縮排都可）。"""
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
    """目前作業系統，用 frontmatter platforms 的名稱：windows、macos 或 linux。"""
    if sys.platform.startswith(("win", "cygwin")):
        return "windows"
    return "macos" if sys.platform == "darwin" else "linux"


def frontmatter_list(value: str) -> list[str]:
    """frontmatter 的清單值：`a, b`、`[a, b]`、`a b` 或 YAML 區塊清單（`- a`）都接受。"""
    items = []
    for token in re.split(r"[,\s]+", value or ""):
        token = token.strip("[]\"'")
        if token and token != "-":
            items.append(token)
    return items


def skill_unmet(skill: Skill, platform: str | None = None, tool_names: Iterable[str] | None = None) -> list[str]:
    """這個 Skill 在目前環境不符合的條件；空清單表示可以列入清單。tool_names 為 None 時不檢查工具。"""
    unmet = []
    if skill.platforms and (platform or current_platform()) not in skill.platforms:
        unmet.append("platforms: " + ", ".join(skill.platforms))
    if skill.requires_tools and tool_names is not None:
        have = {t.casefold() for t in tool_names}
        unmet += [f"requires-tools: {t}" for t in skill.requires_tools if t.casefold() not in have]
    return unmet


SKILL_SOURCES = ("personal", "project")   # 與 skill_dirs 同序：個人端在前，專案端同名時勝出
EXTRA_SKILL_SOURCE = "extra"              # settings 的 skillPaths：優先度最低，同名時由個人端與專案端勝出


def skill_dirs(workdir: Path, home: Path) -> list[Path]:
    return [home / ".agent" / "skills", workdir / ".agent" / "skills"]


def skill_roots(workdir: Path, home: Path, extra: Iterable[Path] = ()) -> list[tuple[Path, str]]:
    """(Skill 資料夾, 來源) 依優先度由低到高：skillPaths、個人、專案。"""
    return [*((Path(d), EXTRA_SKILL_SOURCE) for d in extra), *zip(skill_dirs(workdir, home), SKILL_SOURCES)]


def skill_files(directory: Path) -> list[Path]:
    """<名稱>/SKILL.md；略過以 . 開頭的資料夾（安裝中的暫存資料夾）。"""
    if not directory.is_dir():
        return []
    return sorted(md for md in directory.glob("*/SKILL.md") if not md.parent.name.startswith("."))


def discover_skills(workdir: Path, home: Path, extra: Iterable[Path] = ()) -> tuple[dict[str, Skill], list[str]]:
    skills: dict[str, Skill] = {}
    errors: list[str] = []
    for d, source in skill_roots(workdir, home, extra):
        for md in skill_files(d):
            try:
                meta = parse_frontmatter(md.read_text(encoding="utf-8-sig", errors="replace"))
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
    """Skill 全文加上所在目錄。Skill 工具與 /<名稱> 用同一份文字。讀檔失敗時丟 OSError。"""
    return (f"Base directory for this skill: {skill.path.parent}\n"
            f"(Paths in the skill are relative to that directory.)\n\n{skill.body()}")


def skill_command_message(skill: Skill, command: str, args: str) -> str:
    """使用者打 `/<名稱> 其他文字` 時送給模型的使用者訊息。內文放在使用者訊息裡，清工具輸出那層壓縮不會清掉它。"""
    lead = f"使用者用 {command} 載入了 skill「{skill.name}」。照著這個 skill 做"
    lead += "；skill 後面是使用者這次的輸入。" if args else "。"
    parts = [lead, "", f'<skill name="{skill.name}">', skill_text(skill), "</skill>"]
    if args:
        parts += ["", args]
    return "\n".join(parts)


def listed_skills(skills: dict[str, Skill], platform: str | None = None,
                  tool_names: Iterable[str] | None = None) -> list[Skill]:
    """會列入 Skill 清單的 Skill：frontmatter 的 platforms 與 requires-tools 都符合。"""
    names = None if tool_names is None else list(tool_names)
    return [s for s in skills.values() if not skill_unmet(s, platform, names)]


def render_skills(skills: dict[str, Skill], *, platform: str | None = None,
                  tool_names: Iterable[str] | None = None) -> str:
    listed = listed_skills(skills, platform, tool_names)
    if not listed:
        return ""
    lines = ["<available-skills>",
             "需要時用 Skill 工具載入全文（參數 name）；先載入再照著做，不要憑描述猜內容。"]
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
        gitdir = (here / raw).resolve(strict=True)    # raw 是絕對路徑時 here / raw 就是 raw
        common = (gitdir / (gitdir / "commondir").read_text(encoding="utf-8", errors="replace").strip()).resolve()
        return common.parent if common.name == ".git" and common.is_dir() else here
    except (OSError, ValueError):
        return here


def git_repo_root(workdir: Path | str) -> Path:
    """從工作目錄往上找第一個有 .git 的祖先，回傳 repo 的根目錄（已解析的絕對路徑）。
    .git 是資料夾：那個祖先就是根。.git 是檔案（git worktree，例如 penna 自己的 .agent/worktrees/task-<id>）：
    指回主 repo 的根，讓 worktree 共用主 repo 的專案記憶。哪裡都沒有 .git：回傳工作目錄。
    純檔案系統判斷、不執行 git。"""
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
    """權限引擎在工作資料夾之外另外保護 .agent/、.git 與專案說明檔的根：git repo 根（從子資料夾啟動時，
    repo 根的 .agent/ 與 AGENTS.md 也會被 penna 讀進來）。不在 repo 裡就是工作目錄；根剛好是家目錄（dotfiles repo）時
    整個家目錄都變成受保護範圍，所以也退回工作目錄。根就是工作目錄時原樣回傳傳入的路徑。"""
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
    memories: list["MemoryHeader"] = field(default_factory=list)   # 記憶資料夾裡各主題檔的標題（rescan_memories 更新）
    skill_paths: tuple[Path, ...] = ()
    stamp: tuple[tuple[str, int], ...] = ()
    memory_layout: "MemoryLayout | None" = None   # None = 沒有記憶（手動建立的 ProjectContext）；load 一定會填

    @classmethod
    def load(cls, workdir: Path, home: Path | None = None, max_instruction_chars: int = 12_000,
             skill_paths: Iterable[Path | str] = (), memory_layout: "MemoryLayout | None" = None) -> "ProjectContext":
        """memory_layout 沒給時用預設的解析（環境變數與預設資料夾；PENNA_DISABLE_AUTO_MEMORY 設了就關）。"""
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
        """用同樣的設定重新讀一次（說明檔、Skill、記憶標題）。"""
        return ProjectContext.load(self.workdir, self.home, self.max_instruction_chars, self.skill_paths,
                                   self.memory_layout)

    def source_stamp(self) -> tuple[tuple[str, int], ...]:
        """說明檔與 SKILL.md 的 (路徑, 修改時間)。只做 stat，不讀內容。"""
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
        """依名稱找 Skill：先找完全相同的名稱，再找忽略大小寫後唯一符合的那一個。"""
        if name in self.skills:
            return self.skills[name]
        folded = [s for n, s in self.skills.items() if n.casefold() == name.casefold()]
        return folded[0] if len(folded) == 1 else None

    def skill_usage_file(self, source: str) -> Path:
        from .skill_usage import usage_path

        return usage_path(self.workdir if source == "project" else self.home)

    def record_skill_use(self, skill: Skill, via: str = "tool") -> None:
        """記錄一次成功載入（寫進該 Skill 所屬那層的使用紀錄；寫入失敗不影響載入）。"""
        from .skill_usage import append_use

        append_use(self.skill_usage_file(skill.source), skill.name, via)

    def skill_usage(self, source: str) -> dict[str, "SkillUse"]:
        from .skill_usage import read_totals

        return read_totals(self.skill_usage_file(source))

    def rescan_memories(self) -> list["MemoryHeader"]:
        """重新掃描記憶資料夾的標題（每次最上層請求開始時呼叫：模型可能剛用 Write 存了新的）。
        沒有記憶設定（手動建立、沒有 layout）時維持原樣。"""
        from .memory import scan_headers

        if self.memory_layout is not None:
            self.memories = scan_headers(self.memory_layout)
        return self.memories

    def section_texts(self, tool_names: Iterable[str] | None = None) -> list[tuple[str, str]]:
        """專案上下文拆成 (區塊名稱, 文字)；用空行串起來就是系統提示裡的專案上下文
        （說明的檔案是一個整區塊，逐檔大小看 instruction_sizes）。"""
        out: list[tuple[str, str]] = []
        n = len(self.instructions)
        block = render_instructions(self.instructions, self.max_instruction_chars)
        if block:
            out.append((f"專案說明檔（{n} 個）", block))
        names = None if tool_names is None else list(tool_names)
        skills = render_skills(self.skills, tool_names=names)
        if skills:
            out.append((f"Skill 清單（{len(listed_skills(self.skills, tool_names=names))} 個）", skills))
        layout = self.memory_layout
        if layout is not None and layout.enabled:
            from .memory import load_index, memory_prompt_section

            out.append(("記憶", memory_prompt_section(layout, load_index(layout))))
        return out

    def instruction_sizes(self) -> list[tuple[str, str]]:
        """每個專案說明檔（已套用長度上限）的 (路徑, 文字)；被整檔丟掉的不在這裡。"""
        return [(p, t) for p, t in instruction_blocks(self.instructions, self.max_instruction_chars)[0] if t]
