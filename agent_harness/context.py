"""專案上下文：專案說明檔（CLAUDE.md / AGENTS.md / agent.md）、Skill、記憶索引。

都在系統提示裡出現，順序：專案說明檔 → 可用 Skill 清單 → 記憶索引。

專案說明檔
  讀取順序（後讀的優先）：~/.claude/CLAUDE.md、~/.agent/AGENTS.md，
  再從檔案系統根目錄一路到工作目錄，每一層依序讀 CLAUDE.md、.claude/CLAUDE.md、AGENTS.md、agent.md。
  同一層 AGENTS.md / agent.md 晚於 CLAUDE.md，越深的目錄越晚；系統提示會告訴模型「衝突時以後面的為準」。
  支援 `@路徑` 匯入（相對於該檔所在目錄，可用 ~/；最多 5 層，不重複匯入；程式碼區塊內不展開）。
  總長度上限 AGENT_INSTRUCTION_MAX_CHARS（預設 12000）：超過時先截掉優先度最低（最早讀）的內容。

Skill
  搜尋 ~/.claude/skills、~/.agent/skills、<工作目錄>/.claude/skills、<工作目錄>/.agent/skills 底下的
  <名稱>/SKILL.md（frontmatter 需有 name、description；同名時後找到的覆蓋前面）。
  系統提示只放名稱與描述，全文由 Skill 工具載入。

記憶
  使用者層 ~/.agent/memory/ 與專案層 <工作目錄>/.agent/memory/，一個主題一個 .md，加上索引 MEMORY.md。
  兩份索引合計最多 AGENT_MEMORY_INDEX_MAX_LINES（預設 200）行放進系統提示；每次組系統提示都重讀，
  所以 Memory 工具寫入後下一輪就看得到。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

INSTRUCTION_NAMES = ("CLAUDE.md", ".claude/CLAUDE.md", "AGENTS.md", "agent.md")
IMPORT_RX = re.compile(r"(?<![\w`])@((?:~/|\.{1,2}/|/)?[\w./\\-]+\.\w+)")
MAX_IMPORT_DEPTH = 5


# ---- 專案說明檔 ------------------------------------------------------------

@dataclass
class InstructionFile:
    path: Path
    text: str


def instruction_paths(workdir: Path, home: Path) -> list[Path]:
    """依優先度由低到高回傳存在的專案說明檔。"""
    candidates = [home / ".claude" / "CLAUDE.md", home / ".agent" / "AGENTS.md"]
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
        masked = re.sub(r"`[^`]*`", lambda m: spans.append(m.group(0)) or f"\0{len(spans) - 1}\0", line)

        def repl(m: re.Match) -> str:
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
    blocks = [[f.path, f.text] for f in files]
    total = sum(len(t) for _, t in blocks)
    dropped = 0
    # 超過預算：從優先度最低（最前面）的檔案開始截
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
    return [(str(path), text) for path, text in blocks], dropped


def render_instructions(files: list[InstructionFile], max_chars: int) -> str:
    if not files:
        return ""
    blocks, dropped = instruction_blocks(files, max_chars)
    parts = ["<project-instructions>",
             "以下是專案說明檔，依優先度由低到高排列；彼此衝突時以後面的為準"
             "（AGENTS.md / agent.md 優先於同層的 CLAUDE.md，較深的目錄優先於上層）。"]
    for path, text in blocks:
        if text:
            parts.append(f'<file path="{path}">\n{text}\n</file>')
    if dropped:
        parts.append(f"（另有 {dropped} 個優先度較低的說明檔因長度上限 {max_chars} 字元未載入）")
    parts.append("</project-instructions>")
    return "\n".join(parts)


# ---- Skill --------------------------------------------------------------

@dataclass
class Skill:
    name: str
    description: str
    path: Path          # SKILL.md

    def body(self) -> str:
        return strip_frontmatter(self.path.read_text(encoding="utf-8-sig", errors="replace"))


def parse_frontmatter(text: str) -> dict[str, str]:
    """只支援簡單的 YAML：key: value、引號、以 > 或 | 開頭的多行值。"""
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
        elif key and (block or line.startswith((" ", "\t"))):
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


def skill_dirs(workdir: Path, home: Path) -> list[Path]:
    return [home / ".claude" / "skills", home / ".agent" / "skills",
            workdir / ".claude" / "skills", workdir / ".agent" / "skills"]


def discover_skills(workdir: Path, home: Path) -> tuple[dict[str, Skill], list[str]]:
    skills: dict[str, Skill] = {}
    errors: list[str] = []
    for d in skill_dirs(workdir, home):
        if not d.is_dir():
            continue
        for md in sorted(d.glob("*/SKILL.md")):
            try:
                meta = parse_frontmatter(md.read_text(encoding="utf-8-sig", errors="replace"))
            except OSError as e:
                errors.append(f"{md}: {e}")
                continue
            name, desc = meta.get("name") or md.parent.name, meta.get("description", "")
            if not desc:
                errors.append(f"{md}: frontmatter 缺少 description，已略過")
                continue
            skills[name] = Skill(name, desc, md)
    return skills, errors


def render_skills(skills: dict[str, Skill]) -> str:
    if not skills:
        return ""
    lines = ["<available-skills>",
             "需要時用 Skill 工具載入全文（參數 name）；先載入再照著做，不要憑描述猜內容。"]
    lines += [f"- {s.name}: {s.description}" for s in skills.values()]
    lines.append("</available-skills>")
    return "\n".join(lines)


# ---- 記憶 ----------------------------------------------------------------

def memory_dirs(workdir: Path, home: Path) -> dict[str, Path]:
    return {"user": home / ".agent" / "memory", "project": workdir / ".agent" / "memory"}


def render_memory_index(dirs: dict[str, Path], max_lines: int) -> str:
    sections, used = [], 0
    for scope, d in dirs.items():
        idx = d / "MEMORY.md"
        if not idx.is_file():
            continue
        lines = [ln for ln in idx.read_text(encoding="utf-8-sig", errors="replace").splitlines() if ln.strip()]
        room = max_lines - used
        if room <= 0:
            break
        shown = lines[:room]
        used += len(shown)
        more = f"\n（還有 {len(lines) - len(shown)} 行未顯示，用 Memory 工具 list 查看）" if len(lines) > len(shown) else ""
        sections.append(f'<memory-index scope="{scope}" dir="{d}">\n' + "\n".join(shown) + more + "\n</memory-index>")
    if not sections:
        return ""
    return ("<memory>\n以下是記憶索引（每個主題一個檔案）。需要內文時用 Memory 工具 read；"
            "學到值得跨對話保存的事實（使用者偏好、專案決策、環境資訊）時用 Memory 工具 write。\n"
            + "\n".join(sections) + "\n</memory>")


# ---- 組合 ----------------------------------------------------------------

@dataclass
class ProjectContext:
    workdir: Path
    home: Path = field(default_factory=Path.home)
    max_instruction_chars: int = 12_000
    max_memory_index_lines: int = 200
    instructions: list[InstructionFile] = field(default_factory=list)
    skills: dict[str, Skill] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)

    @classmethod
    def load(cls, workdir: Path, home: Path | None = None, max_instruction_chars: int = 12_000,
             max_memory_index_lines: int = 200) -> "ProjectContext":
        workdir, home = Path(workdir).resolve(), Path(home or Path.home())
        skills, errors = discover_skills(workdir, home)
        return cls(workdir, home, max_instruction_chars, max_memory_index_lines,
                   load_instructions(workdir, home), skills, errors)

    @property
    def memory_dirs(self) -> dict[str, Path]:
        return memory_dirs(self.workdir, self.home)

    def section_texts(self) -> list[tuple[str, str]]:
        """專案上下文拆成 (區塊名稱, 文字)。用這個估 token；`prompt_sections()` 就是把它們
        用空行串起來，所以兩者輸出逐字相同（說明的檔案是一個整區塊，逐檔大小看 instruction_sizes）。"""
        out: list[tuple[str, str]] = []
        n = len(self.instructions)
        block = render_instructions(self.instructions, self.max_instruction_chars)
        if block:
            out.append((f"專案說明檔（{n} 個）", block))
        skills = render_skills(self.skills)
        if skills:
            out.append((f"Skill 清單（{len(self.skills)} 個）", skills))
        memory = render_memory_index(self.memory_dirs, self.max_memory_index_lines)
        if memory:
            out.append(("記憶索引", memory))
        return out

    def instruction_sizes(self) -> list[tuple[str, str]]:
        """每個專案說明檔（已套用長度上限）的 (路徑, 文字)；被整檔丟掉的不在這裡。"""
        return [(p, t) for p, t in instruction_blocks(self.instructions, self.max_instruction_chars)[0] if t]

    def prompt_sections(self) -> str:
        return "\n\n".join(text for _, text in self.section_texts())
