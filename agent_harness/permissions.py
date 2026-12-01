"""權限治理：給每個工具呼叫 allow / ask / deny。

規則格式沿用 Claude Code（寫在 settings.json 的 permissions.allow / ask / deny）：
  Bash                     所有 Bash 指令
  Bash(npm run test:*)     前綴比對（:* 結尾）
  Bash(git status)         完整比對；可用 * 萬用字元
  Read(src/**)  Edit(*.md) 路徑 glob；Read 規則也套用到 Glob/Grep，Edit 規則套用到 Write/Edit
                           //abs 為絕對路徑、~/ 為家目錄、其他相對於工作目錄；不含 / 的樣式比對任意層的檔名
  WebFetch(domain:x.com)   網域（含子網域）
  其他工具名稱             整個工具

判定順序：deny 規則 → 硬拒絕清單 → 工具自帶放行 → plan 模式擋非唯讀 → ask 規則 → allow 規則（含本次對話記住的）
          → bypass 模式 → 各類工具預設。
Bash 複合指令（&& ; | ||）會拆段：deny/ask 任一段命中即生效，allow 需每一段都被允許。
"""

from __future__ import annotations

import fnmatch
import re
import shlex
from dataclasses import dataclass, field
from pathlib import Path, PurePath
from typing import Literal

from .tools.base import Tool
from .tools.web import url_host

Verdict = Literal["allow", "ask", "deny"]
NO_ALWAYS_KINDS = {"team", "git_merge"}   # 這些工具每次都要確認，不提供一律允許
MODES = ("default", "acceptEdits", "plan", "bypass")
MODE_ALIASES = {"bypassPermissions": "bypass", "dontAsk": "default"}

DENY_PATTERNS = [
    r"\bsudo\b", r"\brm\s+-[a-z]*r[a-z]*f?\s+/(\s|$)", r"\brm\s+-[a-z]*f[a-z]*r\s+/(\s|$)",
    r"\bmkfs(\.\w+)?\b", r"\bdd\s+if=", r">\s*/dev/sd", r"\bshutdown\b", r"\breboot\b",
    r":\(\)\s*\{\s*:\|:&\s*\};:",
]
READ_ONLY_COMMANDS = {
    "ls", "pwd", "cat", "head", "tail", "wc", "echo", "which", "whoami", "date",
    "file", "stat", "tree", "du", "df", "env", "printenv", "uname", "rg", "grep", "find",
    # 只讀內容／比對（不會寫檔）
    "less", "more", "sort", "uniq", "cut", "diff", "cmp", "nl", "basename", "dirname", "realpath",
    "readlink", "md5sum", "sha1sum", "sha256sum", "egrep", "fgrep", "ps", "hostname", "id", "type",
    # 切換目錄：本身不改任何東西；目的地是否在工作區內另外檢查
    "cd", "pushd", "popd",
}
# Windows（PowerShell / cmd）的唯讀指令，比對時不分大小寫
READ_ONLY_WINDOWS = {
    "dir", "type", "where", "get-childitem", "gci", "get-content", "gc", "get-location", "gl",
    "select-string", "sls", "get-item", "gi", "test-path", "resolve-path", "get-command", "gcm",
    "get-date", "write-output", "measure-object", "findstr",
    "set-location", "sl", "chdir", "more", "sort", "get-filehash", "get-process", "gps",
    "get-service", "get-itemproperty", "gp", "get-psdrive", "get-host", "get-alias",
    "select-object", "sort-object", "format-table", "ft", "format-list", "fl", "out-string",
}
# git 子指令：唯讀；branch / remote / tag / stash / config 只有在「列出」的寫法時才算唯讀
READ_ONLY_GIT = {"status", "diff", "log", "show", "rev-parse", "blame", "ls-files", "ls-tree",
                 "rev-list", "describe", "shortlog", "cat-file", "grep", "show-ref"}
READ_ONLY_GIT_LISTING = {
    "branch": {"-a", "-r", "-v", "-vv", "--list", "--all", "--remotes", "--show-current", "--merged", "--no-merged"},
    "remote": {"-v", "--verbose", "show", "get-url"},
    "tag": {"-l", "--list", "-n"},
    "stash": {"list", "show"},
}
# 套件管理器的查詢子指令
READ_ONLY_SUBCOMMANDS = {
    "pip": {"list", "show", "freeze"}, "pip3": {"list", "show", "freeze"},
    "npm": {"ls", "list", "view", "outdated"}, "pnpm": {"ls", "list", "outdated"},
    "yarn": {"list", "info"}, "cargo": {"tree", "metadata"}, "go": {"version", "env", "list"},
    "uv": {"--version"}, "conda": {"list", "info"},
}
# 這些指令不提供「一律允許」（每次都要問）
NEVER_ALWAYS = {"rm", "rmdir", "del", "erase", "rd", "remove-item", "ri", "shred", "unlink",
                "format", "diskpart", "mkfs", "dd", "chmod", "chown", "icacls", "takeown"}
SEGMENT_SPLIT = re.compile(r"\|\||&&|[;|\n]")
RULE_RX = re.compile(r"^\s*([A-Za-z_][\w.-]*)\s*(?:\((.*)\))?\s*$", re.S)


def normalize_mode(mode: str) -> str:
    mode = MODE_ALIASES.get(mode, mode)
    if mode not in MODES:
        raise ValueError(f"unknown permission mode {mode!r}; choose from {', '.join(MODES)}")
    return mode


@dataclass(frozen=True)
class Rule:
    tool: str
    spec: str | None = None

    def __str__(self) -> str:
        return self.tool if self.spec is None else f"{self.tool}({self.spec})"


def parse_rule(text: str) -> Rule:
    m = RULE_RX.match(text)
    if not m:
        raise ValueError(f"bad permission rule: {text!r}")
    spec = m.group(2)
    return Rule(m.group(1), spec.strip() if spec is not None and spec.strip() not in ("", "*") else None)


@dataclass
class Decision:
    verdict: Verdict
    reason: str = ""
    source: str = ""   # rule | hard_deny | mode | default | tool


def bash_segments(cmd: str) -> list[str]:
    return [s.strip() for s in SEGMENT_SPLIT.split(cmd) if s.strip()]


def split_words(segment: str) -> list[str]:
    """拆出指令的字詞。用 posix=False 保留 Windows 路徑的反斜線，再去掉外層引號。"""
    words = shlex.split(segment, posix=False)
    return [w[1:-1] if len(w) >= 2 and w[0] == w[-1] and w[0] in "\"'" else w for w in words]


def _head(words: list[str]) -> str:
    return words[0].lower().removesuffix(".exe") if words else ""


def _segment_read_only(words: list[str]) -> bool:
    head = _head(words)
    if not head or "/" in words[0] or "\\" in words[0]:
        return False                     # ./script、C:\x\tool.exe 這類路徑執行檔一律不算
    if len(words) == 2 and words[1] == "--version":
        return True                      # python --version、node --version …
    if head == "sort":
        return not any(w.lower() in ("-o", "/o") or w.startswith("--output") for w in words)
    if head in READ_ONLY_WINDOWS:
        return True
    if head == "git":
        if len(words) < 2:
            return False
        sub, rest = words[1], words[2:]
        if sub in READ_ONLY_GIT:
            return "--output" not in " ".join(rest)
        if sub in READ_ONLY_GIT_LISTING:
            ok = READ_ONLY_GIT_LISTING[sub]
            return all(w in ok for w in rest) and (sub != "stash" or bool(rest))
        return False
    if head in READ_ONLY_SUBCOMMANDS:
        return len(words) >= 2 and words[1] in READ_ONLY_SUBCOMMANDS[head]
    if head == "find":
        return not any(w in ("-delete", "-exec", "-execdir", "-ok", "-okdir", "-fprint", "-fls") for w in words)
    return head in READ_ONLY_COMMANDS


def is_read_only_bash(cmd: str) -> bool:
    """整串指令是否只讀（不管讀哪裡；讀工作區外由 bash_outside_paths 另外判斷）。"""
    # 轉向寫檔、命令替換、背景執行、PowerShell/bash 的 {...} 區塊都不算唯讀
    if re.search(r"(?<![0-9&])>|\$\(|`|&\s*$|\{", cmd):
        return False
    segments = bash_segments(cmd)
    if not segments:
        return False
    for seg in segments:
        try:
            words = split_words(seg)
        except ValueError:
            return False
        if not _segment_read_only(words):
            return False
    return True


def _looks_like_path(word: str) -> bool:
    return ("/" in word or "\\" in word or word.startswith((".", "~"))
            or bool(re.match(r"^[A-Za-z]:", word)))


def bash_outside_paths(cmd: str, workdir: Path) -> list[str]:
    """找出指令裡指到工作區之外的路徑參數（含 cd 的目的地）。含 $ / % 變數的路徑無法判斷，也算在外。"""
    workdir = Path(workdir).resolve()
    outside: list[str] = []
    base = workdir
    for seg in bash_segments(cmd):
        try:
            words = split_words(seg)
        except ValueError:
            return [seg]
        head = _head(words)
        for w in words[1:]:
            if w.startswith("-"):
                if "=" not in w:
                    continue
                w = w.split("=", 1)[1]
            if "$" in w or re.search(r"%\w+%", w):
                outside.append(w)
                continue
            if not _looks_like_path(w) and head not in ("cd", "pushd", "set-location", "sl", "chdir"):
                continue
            target = (base / Path(w).expanduser()).resolve()
            if not target.is_relative_to(workdir):
                outside.append(w)
            elif head in ("cd", "pushd", "set-location", "sl", "chdir"):
                base = target
        if head in ("cd", "pushd", "set-location", "sl", "chdir") and len(words) == 1:
            outside.append("~")          # 沒有參數的 cd 會回家目錄
    return outside


def _bash_spec_matches(spec: str, segment: str) -> bool:
    if spec.endswith(":*"):
        prefix = spec[:-2].rstrip()
        return segment == prefix or segment.startswith(prefix + " ")
    return fnmatch.fnmatchcase(segment, spec)


def _glob_to_regex(pattern: str) -> re.Pattern:
    out, i = "", 0
    while i < len(pattern):
        c = pattern[i]
        if pattern.startswith("**/", i):
            out += "(?:.*/)?"
            i += 3
        elif pattern.startswith("**", i):
            out += ".*"
            i += 2
        elif c == "*":
            out += "[^/]*"
            i += 1
        elif c == "?":
            out += "[^/]"
            i += 1
        else:
            out += re.escape(c)
            i += 1
    return re.compile(out + "$")


def _strip_anchor(path: PurePath) -> tuple[str, str]:
    """回傳 (磁碟機代號小寫, 去掉根之後的 posix 路徑)。Linux 的磁碟機代號是空字串。"""
    drive = path.drive.rstrip(":").lower()
    return drive, path.as_posix()[len(path.anchor.replace("\\", "/")):]


def path_spec_matches(spec: str, path: PurePath, workdir: Path) -> bool:
    if spec.startswith("//"):
        # 絕對路徑。Windows 上 //etc/** 對任何磁碟機的 \etc 都成立；
        # 要指定磁碟機可寫 //c/Users/** 或 //C:/Users/**
        pat = spec[2:]
        drive, rel = _strip_anchor(path)
        m = re.match(r"^([A-Za-z]):?/(.*)$", pat)
        if drive and m:
            if m.group(1).lower() != drive:
                return False
            pat = m.group(2)
    else:
        if spec.startswith("~/"):
            base, pat = Path.home(), spec[2:]
        else:
            base, pat = workdir, spec.lstrip("/").removeprefix("./")
            if "/" not in pat:
                pat = "**/" + pat
        try:
            rel = path.relative_to(base.resolve()).as_posix()
        except ValueError:
            return False
    rx = _glob_to_regex(pat)
    # 目錄樣式（例如 src/**）也要能命中目錄本身
    return bool(rx.match(rel) or rx.match(rel + "/"))


@dataclass
class PermissionEngine:
    workdir: Path
    mode: str = "default"
    allow: list[Rule] = field(default_factory=list)
    ask: list[Rule] = field(default_factory=list)
    deny: list[Rule] = field(default_factory=list)
    session_allow: list[Rule] = field(default_factory=list)
    # 設了就把「一律允許」的 Bash / WebFetch 規則寫進這個檔（通常是 <工作目錄>/.agent/settings.local.json）
    local_settings: Path | None = None

    @classmethod
    def from_strings(cls, workdir: Path, mode: str = "default", allow=(), ask=(), deny=()) -> "PermissionEngine":
        return cls(Path(workdir).resolve(), normalize_mode(mode),
                   [parse_rule(r) for r in allow], [parse_rule(r) for r in ask], [parse_rule(r) for r in deny])

    # ---- 規則比對 ------------------------------------------------------
    def _rule_applies(self, rule: Rule, tool: Tool) -> bool:
        if rule.tool == tool.name:
            return True
        return (rule.tool == "Read" and tool.kind == "read") or (rule.tool == "Edit" and tool.kind == "edit")

    def _match_call(self, rule: Rule, tool: Tool, args: dict, segment: str | None = None) -> bool:
        if not self._rule_applies(rule, tool):
            return False
        if rule.spec is None:
            return True
        if tool.kind == "bash":
            return segment is not None and _bash_spec_matches(rule.spec, segment)
        if tool.kind in ("read", "edit"):
            path = tool.target_path(args, self.workdir)
            return path is not None and path_spec_matches(rule.spec, path, self.workdir)
        if tool.kind in ("web", "browser") and rule.spec.startswith("domain:"):
            host, dom = self._host(tool, args), rule.spec[7:].lower()
            return bool(host) and (host == dom or host.endswith("." + dom))
        return False

    def _any(self, rules: list[Rule], tool: Tool, args: dict) -> Rule | None:
        if tool.kind == "bash":
            for seg in bash_segments(str(args.get("command", ""))) or [""]:
                for r in rules:
                    if self._match_call(r, tool, args, seg):
                        return r
            return None
        return next((r for r in rules if self._match_call(r, tool, args)), None)

    def _all_allowed(self, rules: list[Rule], tool: Tool, args: dict) -> Rule | None:
        if tool.kind != "bash":
            return self._any(rules, tool, args)
        segs = bash_segments(str(args.get("command", "")))
        if not segs:
            return None
        hit = None
        for seg in segs:
            hit = next((r for r in rules if self._match_call(r, tool, args, seg)), None)
            if hit is None:
                return None
        return hit

    @staticmethod
    def _host(tool: Tool, args: dict) -> str:
        if tool.kind == "browser" and tool.target_host is not None:
            return tool.target_host(args)
        return url_host(args)

    def _inside(self, tool: Tool, args: dict) -> bool:
        p = tool.target_path(args, self.workdir)
        return p is None or p.is_relative_to(self.workdir)

    def _is_read_only_call(self, tool: Tool, args: dict) -> bool:
        if tool.kind == "bash":
            return is_read_only_bash(str(args.get("command", "")))
        return tool.is_read_only(args)

    # ---- 判定 ----------------------------------------------------------
    def check(self, tool: Tool, args: dict) -> Decision:
        if r := self._any(self.deny, tool, args):
            return Decision("deny", f"命中 deny 規則 {r}", "rule")
        if tool.kind == "bash":
            cmd = str(args.get("command", ""))
            for pat in DENY_PATTERNS:
                if re.search(pat, cmd):
                    return Decision("deny", f"命中硬拒絕清單：{pat}", "hard_deny")
        if tool.auto_allow:
            return Decision("allow", "", "tool")
        plan_ok = self._is_read_only_call(tool, args) or (tool.kind == "browser" and args.get("action") == "navigate")
        if self.mode == "plan" and not plan_ok:
            return Decision("deny", "plan 模式只允許唯讀操作；請先提出計畫，等使用者切換模式", "mode")
        if r := self._any(self.ask, tool, args):
            return Decision("ask", f"命中 ask 規則 {r}", "rule")
        if r := self._all_allowed(self.allow + self.session_allow, tool, args):
            return Decision("allow", f"命中 allow 規則 {r}", "rule")
        if self.mode == "bypass":
            return Decision("allow", "bypass 模式", "mode")
        return self._default(tool, args)

    def _default(self, tool: Tool, args: dict) -> Decision:
        if tool.kind == "read":
            return Decision("allow", "", "default") if self._inside(tool, args) else \
                Decision("ask", "讀取工作區之外的路徑", "default")
        if tool.kind == "bash":
            cmd = str(args.get("command", ""))
            if not is_read_only_bash(cmd):
                return Decision("ask", "執行可能修改系統的指令", "default")
            outside = bash_outside_paths(cmd, self.workdir)
            if outside:
                return Decision("ask", f"讀取工作區之外的路徑：{', '.join(outside[:3])}", "default")
            return Decision("allow", "", "default")
        if tool.kind == "edit":
            if not self._inside(tool, args):
                return Decision("ask", "修改工作區之外的檔案", "default")
            if self.mode == "acceptEdits":
                return Decision("allow", "acceptEdits 模式", "mode")
            return Decision("ask", "修改檔案", "default")
        if tool.kind == "web":
            return Decision("ask", f"連線到 {url_host(args) or '外部網址'}", "default")
        if tool.kind == "browser":
            if tool.is_read_only(args):
                return Decision("allow", "", "default")
            return Decision("ask", f"瀏覽器 {args.get('action')} {self._host(tool, args) or ''}".rstrip(), "default")
        if tool.kind == "team":
            return Decision("ask", f"建立團隊成員 {args.get('name') or ''}".rstrip(), "default")
        if tool.kind == "git_merge":
            return Decision("ask", f"合併任務 #{str(args.get('taskId', '')).lstrip('#')} 的 worktree 到主目錄", "default")
        if tool.is_read_only(args):
            return Decision("allow", "", "default")
        return Decision("ask", f"工具 {tool.name} 沒有對應規則", "default")

    def suggest_rules(self, tool: Tool, args: dict) -> list[Rule]:
        """使用者選「一律允許」時要新增的規則。空清單 = 這個呼叫不提供一律允許（例如 rm）。"""
        if tool.kind == "bash":
            rules: list[Rule] = []
            for seg in bash_segments(str(args.get("command", ""))):
                try:
                    words = split_words(seg)
                except ValueError:
                    return []
                if not words:
                    continue
                if _head(words) in NEVER_ALWAYS or any(re.search(p, seg) for p in DENY_PATTERNS):
                    return []
                if _segment_read_only(words) and not bash_outside_paths(seg, self.workdir):
                    continue        # 這段本來就會自動放行
                if any(self._match_call(r, tool, args, seg) for r in self.allow + self.session_allow):
                    continue
                prefix = words[0]
                if len(words) > 1 and re.fullmatch(r"[A-Za-z][\w:.-]*", words[1]) and not _looks_like_path(words[1]):
                    prefix += " " + words[1]   # 例如 git commit、npm run
                rule = Rule(tool.name, f"{prefix}:*")
                if rule not in rules:
                    rules.append(rule)
            return rules
        if tool.kind in ("web", "browser") and self._host(tool, args):
            return [Rule(tool.name, f"domain:{self._host(tool, args)}")]
        if tool.kind == "edit":
            return [Rule("Edit")]
        if tool.kind in NO_ALWAYS_KINDS:
            return []          # 建立成員、合併 worktree：每次都要使用者確認，不提供一律允許
        return [Rule(tool.name)]

    def persists(self, tool: Tool) -> bool:
        """Bash 與 WebFetch 的一律允許寫進設定檔；修改檔案只在本次對話有效（不想永久變成 acceptEdits）。"""
        return self.local_settings is not None and tool.kind in ("bash", "web", "browser")

    def remember(self, tool: Tool, args: dict) -> list[Rule]:
        """使用者選「一律允許」：加入本次對話的規則，Bash / WebFetch 也寫進 local_settings。"""
        rules = self.suggest_rules(tool, args)
        if not rules and tool.kind in NO_ALWAYS_KINDS:
            return []
        if not rules:
            # 不提供一律允許的指令：只記住這一條完整指令，且只在本次對話
            rules = [Rule(tool.name, str(args.get("command", ""))) if tool.kind == "bash" else Rule(tool.name)]
            self.session_allow.extend(rules)
            return rules
        self.session_allow.extend(r for r in rules if r not in self.session_allow)
        if self.persists(tool):
            from .settings import add_local_allow
            add_local_allow(self.local_settings, [str(r) for r in rules])
        return rules
