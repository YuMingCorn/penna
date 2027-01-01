"""Shell command segmentation, read-only classification, and outside-workspace path checks.

Security boundary (ADR 0002):
This module provides deterministic lexical inspection over shell command strings, not an
OS-level process or filesystem sandbox. Probabilistic LLM-assisted layers
(prompt hooks and compaction summaries) carry no security-isolation
guarantee and must never weaken deterministic permission rules.
"""

from __future__ import annotations

import fnmatch
import re
import shlex
import sys
from collections.abc import Callable, Sequence
from collections.abc import Set as AbstractSet
from functools import lru_cache
from pathlib import Path

from penna.permission.bash_ast import parse_and_check_read_only
from penna.utils.remote import normalize_remote_posix, remote_is_relative_to
from penna.utils.shell import current_shell

IS_WINDOWS = sys.platform == "win32"
_CACHED_TEXT_MAX_CHARS = 4096


DENY_PATTERNS = [
    r"\bsudo\b", r"\brm\s+-[a-z]*r[a-z]*f?\s+/(\s|$)", r"\brm\s+-[a-z]*f[a-z]*r\s+/(\s|$)",
    r"\bmkfs(\.\w+)?\b", r"\bdd\s+if=", r">\s*/dev/sd", r"\bshutdown\b", r"\breboot\b",
    r":\(\)\s*\{\s*:\|:&\s*\};:",
]
COMPILED_DENY_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = tuple(
    (pat, re.compile(pat)) for pat in DENY_PATTERNS
)
_DENY_ANY_RE = re.compile("|".join(f"(?:{pat})" for pat in DENY_PATTERNS))


def match_deny_pattern(text: str) -> str | None:
    """Return the first matching raw pattern string from DENY_PATTERNS, or None."""
    if _DENY_ANY_RE.search(text) is None:
        return None
    for pat, rx in COMPILED_DENY_PATTERNS:
        if rx.search(text):
            return pat
    return None
# env、printenv 不在清單內：env 會執行後面的指令（env rm -rf src），printenv 會印出金鑰。
READ_ONLY_COMMANDS = {
    "ls", "pwd", "cat", "head", "tail", "wc", "echo", "which", "whoami", "date",
    "file", "stat", "tree", "du", "df", "uname", "rg", "grep", "find",
    "less", "more", "sort", "uniq", "cut", "diff", "cmp", "nl", "basename", "dirname", "realpath",
    "readlink", "md5sum", "sha1sum", "sha256sum", "egrep", "fgrep", "ps", "hostname", "id", "type",
    "cd", "pushd", "popd",
}
READ_ONLY_WINDOWS = {
    "dir", "type", "where", "get-childitem", "gci", "get-content", "gc", "get-location", "gl",
    "select-string", "sls", "get-item", "gi", "test-path", "resolve-path", "get-command", "gcm",
    "get-date", "write-output", "measure-object", "findstr",
    "set-location", "sl", "chdir", "more", "sort", "get-filehash", "get-process", "gps",
    "get-service", "get-itemproperty", "gp", "get-psdrive", "get-host", "get-alias",
    "select-object", "select", "sort-object", "format-table", "ft", "format-list", "fl", "out-string",
    "group-object", "get-member", "get-unique", "where-object",
}
READ_ONLY_GIT = {
    "status", "diff", "log", "show", "rev-parse", "describe", "shortlog",
    "blame", "annotate", "ls-files", "ls-tree", "cat-file", "rev-list",
    "merge-base", "name-rev", "grep", "diff-tree", "diff-index", "diff-files",
    "for-each-ref", "show-ref", "check-ignore", "check-attr", "count-objects",
    "var", "version",
}
_SAFE_GIT_GLOBAL_FLAGS = frozenset({
    "--no-pager", "-P", "--bare", "--no-optional-locks",
    "--literal-pathspecs", "--glob-pathspecs", "--noglob-pathspecs", "--icase-pathspecs",
})
_GIT_CONFIG_ALLOWED_FLAGS = frozenset({
    "--get", "--get-all", "--get-regexp",
    "--local", "--global", "--system", "--worktree",
    "--name-only", "--show-origin", "--show-scope", "--null", "-z",
})
_GIT_CONFIG_QUERY_FLAGS = frozenset({"--get", "--get-all", "--get-regexp"})
_GIT_SYMBOLIC_REF_FLAGS = frozenset({"-q", "--quiet", "--short", "--no-recurse", "--recurse"})
_GIT_HELP_UNSAFE_FLAGS = ("-w", "--web", "-m", "--man", "-i", "--info")
READ_ONLY_GIT_LISTING = {
    "branch": {"-a", "-r", "-v", "-vv", "--list", "--all", "--remotes", "--show-current", "--merged", "--no-merged"},
    "remote": {"-v", "--verbose", "show", "get-url"},
    "tag": {"-l", "--list", "-n"},
    "stash": {"list", "show"},
}
READ_ONLY_SUBCOMMANDS = {
    "pip": {"list", "show", "freeze"}, "pip3": {"list", "show", "freeze"},
    "npm": {"ls", "list", "view", "outdated"}, "pnpm": {"ls", "list", "outdated"},
    "yarn": {"list", "info"}, "cargo": {"tree", "metadata"}, "go": {"version", "env", "list"},
    "uv": {"--version"}, "conda": {"list", "info"},
}
# 唯讀指令裡會寫檔或執行其他程式的選項。指令帶了這些選項，就無法確認唯讀，一律當成非唯讀
# （default 模式詢問、plan 模式拒絕）。比對方式見 _has_option。
UNSAFE_OPTIONS = {
    "find": ("-delete", "-exec", "-ok", "-fprint", "-fls"),   # find 的動作是單一破折號的長名稱
    "rg": ("--pre", "--hostname-bin"),
    "sort": ("-o", "--output", "--compress-program"),
    "tree": ("-o",),
    "date": ("-s", "--set"),
    "file": ("-C", "--compile"),
    "less": ("-o", "-O", "--log-file", "--LOG-FILE", "+"),   # +!cmd 會執行 shell 指令
}
SUBCOMMAND_UNSAFE_OPTIONS = {
    ("git", "grep"): ("-O", "--open-files-in-pager"),
    ("go", "env"): ("-w", "-u"),
}
# 運算元（不以 - 開頭的參數）超過上限就會寫入或改設定：uniq IN OUT 寫 OUT，hostname NAME 改主機名稱。
# 帶參數的選項（uniq -f 1）的參數也算運算元，所以這裡只會多問，不會少問。
MAX_OPERANDS = {"uniq": 1, "hostname": 0}
NEVER_ALWAYS = {
    "rm", "rmdir", "del", "erase", "rd", "remove-item", "ri", "shred", "unlink",
    "format", "diskpart", "mkfs", "dd", "chmod", "chown", "icacls", "takeown",
}
# 會把後面的參數當成指令執行的程式：包裝指令與 shell。它們的前綴規則（timeout:*、bash:*）等於放行任何指令，
# 所以「一律允許」只記整段原文；後面每個詞（含 -c 字串裡的詞）都檢查是否為 NEVER_ALWAYS。
RUNS_OTHER_COMMANDS = {
    "env", "timeout", "xargs", "nohup", "nice", "ionice", "time", "command", "exec", "builtin", "stdbuf",
    "watch", "setsid", "flock", "parallel", "chroot", "sudo", "doas", "su", "runas", "start",
    "start-process", "saps", "invoke-expression", "iex", "invoke-command", "icm", "eval", "source", "ssh",
    "bash", "sh", "zsh", "dash", "ksh", "fish", "busybox", "cmd", "powershell", "pwsh", "wsl",
    "npx", "pnpx", "bunx", "uvx", "pipx",
}
# 同一類，但是是子指令：uv run X、docker exec C X 會執行 X。前綴規則 uv run:* 等於放行任何指令
# （名稱可以寫成 r""m、${X}、r*，也可以是不在 NEVER_ALWAYS 裡的 mv、git clean），所以同樣只記整段原文。
RUNS_OTHER_SUBCOMMANDS = {
    ("uv", "run"), ("poetry", "run"), ("pipenv", "run"), ("conda", "run"), ("pdm", "run"), ("hatch", "run"),
    ("npm", "exec"), ("npm", "x"), ("pnpm", "exec"), ("pnpm", "dlx"), ("yarn", "exec"), ("yarn", "dlx"),
    ("bun", "x"), ("docker", "exec"), ("docker", "run"), ("podman", "exec"), ("podman", "run"),
    ("kubectl", "exec"), ("kubectl", "run"),
    # 執行一支程式或套件（選項常寫在檔名前：deno run -A x.ts）：前綴 deno run:* 等於放行任何程式
    ("deno", "run"), ("nix", "run"), ("nix", "shell"), ("go", "run"), ("cargo", "run"), ("dotnet", "run"),
    ("gradle", "run"), ("bundle", "exec"), ("docker-compose", "run"), ("docker-compose", "exec"),
    ("docker", "compose", "run"), ("docker", "compose", "exec"), ("mise", "exec"), ("mise", "x"), ("direnv", "exec"),
    ("uv", "tool", "run"), ("nix", "develop"), ("pixi", "run"), ("pixi", "exec"), ("mamba", "run"),
    ("micromamba", "run"),
}
# 破壞性的指令與子指令：「一律允許」只記整段原文（使用者 2026-12-04 的決定 2(b)）。前綴會放行之後加上的選項：
# git push origin main:* 放行 --force，git clean -n 記成 git clean:* 會放行 -fdx，git reset:* 放行 --hard，
# rsync src/ dst/:* 放行 --delete。只影響「一律允許」提供的規則；使用者自己寫的前綴規則照常比對。
EXACT_ONLY = {
    ("git", "clean"), ("git", "rm"), ("git", "reset"), ("git", "push"), ("git", "branch"),
    ("terraform", "apply"), ("rsync",),
}
_ASSIGNMENT = re.compile(r"[A-Za-z_]\w*=")


def _relative_inside(word: str) -> bool:
    """工作資料夾內的相對路徑（或 pytest 的 tests/a.py::test_x[1]）：不是絕對路徑、~、磁碟機，沒有變數，
    沒有 .. 這一層，也沒有以點開頭的萬用字元（.* 會展開出 ..）。@檔案 不算：pytest 會從那個檔案讀進更多選項。"""
    parts = re.split(r"[/\\]", word.split("::")[0])
    return not (re.match(r"[/\\~@]|[A-Za-z]:", word) or re.search(r"[$%`]", word) or ".." in parts
                or any(p.startswith(".") and re.search(r"[*?\[]", p) for p in parts))


def _go_package(word: str) -> bool:
    """go test 的套件只放行 ./x 寫法：github.com/x/y 會下載並執行網路上的模組。"""
    return (word == "." or word.startswith(("./", ".\\"))) and _relative_inside(word)


def _script_arg(word: str) -> bool:
    """位置參數（pytest 的路徑、npm test -- 之後交給專案測試腳本的詞）：詞本身與 = 後面的值都要在工作資料夾內，
    擋 npm test -- --config=/etc/x 與 pytest -- --rootdir=/。"""
    return all(_relative_inside(part) for part in word.split("=", 1) if part)


# 決定 1：測試指令給整個指令的前綴（pytest:*、go test:*、npm test:*），少問幾次。測試碼本身由專案決定（窄前綴也一樣），
# 但有些選項會刪資料或執行別的程式：pytest --basetemp=DIR 先清空 DIR、-p 載入任意模組、-c／--rootdir 換設定；
# go test -exec PROG 用 PROG 執行測試、-toolexec 換掉編譯工具。所以比對時只放行這裡列出的選項與相對路徑。
# 每一項：(不帶值的選項, 帶值的選項, 單字元選項可以合寫的字元, 位置參數的檢查)。go 的選項寫 - 或 -- 都可以。
_PYTEST = (
    {"-q", "-v", "-vv", "-vvv", "-x", "-s", "-l", "--lf", "--last-failed", "--ff", "--failed-first", "--nf",
     "--new-first", "--sw", "--stepwise", "--co", "--collect-only", "--no-header", "--no-summary", "--showlocals",
     "--exitfirst", "--quiet", "--verbose", "--cache-clear", "--disable-warnings", "--strict-markers", "--runxfail",
     "--doctest-modules", "--setup-show", "--full-trace"},
    {"-k", "-m", "-n", "-r", "--maxfail", "--durations", "--tb", "--color", "--capture", "--count"},
    "qvxsl", _script_arg)
_GO_TEST = (
    {"-v", "-race", "-short", "-cover", "-failfast", "-benchmem", "-json"},
    {"-run", "-count", "-timeout", "-bench", "-benchtime", "-p", "-parallel", "-tags", "-skip", "-shuffle", "-cpu",
     "-covermode"},
    "", _go_package)
# npm test 自己的選項只放行不換資料夾、不換 shell 的幾個：--prefix、-w 會跑另一個 package.json 的測試腳本
_NPM_TEST: tuple[set[str], set[str], str, Callable[[str], bool]] = ({"--silent", "-s", "--if-present", "--quiet", "-q"}, set(), "", _script_arg)
TEST_COMMANDS = {
    ("pytest",): _PYTEST, ("py.test",): _PYTEST, ("python", "-m", "pytest"): _PYTEST,
    ("python3", "-m", "pytest"): _PYTEST, ("py", "-m", "pytest"): _PYTEST, ("go", "test"): _GO_TEST,
    ("npm", "test"): _NPM_TEST, ("npm", "t"): _NPM_TEST,   # npm t 是 npm test 的別名
}


def known_test_command(words: Sequence[str]) -> int:
    """words（從指令名稱開始）以 TEST_COMMANDS 的測試指令開頭時，回傳指令本身占幾個詞（pytest 1、python -m pytest 3）。"""
    for lead in TEST_COMMANDS:
        got = tuple(_command_name(w) if i == 0 else w.lower() for i, w in enumerate(words[:len(lead)]))
        if got == lead:
            return len(lead)
    return 0


def plain_test_args(command: Sequence[str], args: Sequence[str]) -> bool:
    """測試指令 command 後面的 args 是不是只有 TEST_COMMANDS 列出的選項與相對路徑。"""
    flags, valued, cluster, positional = TEST_COMMANDS[tuple(
        _command_name(w) if i == 0 else w.lower() for i, w in enumerate(command))]
    go = positional is _go_package
    it, only_positional = iter(args), False
    for w in it:
        if only_positional or not w.startswith("-") or w == "-":
            if not positional(w):
                return False
        elif w == "--":
            only_positional = True
        else:
            opt, eq, _ = w.partition("=")
            opt = "-" + opt.lstrip("-") if go else opt
            if opt in valued:
                if not eq:
                    value = next(it, None)
                    if value is None or value.startswith("-"):   # -k --basetemp=src：值像選項時不放行
                        return False
            elif eq or not (opt in flags or (cluster and (   # pytest 的短選項：-vx 合寫，-rA、-n4 值黏在後面
                    re.fullmatch(f"-[{cluster}]+", opt) or any(len(v) == 2 and opt.startswith(v) for v in valued)))):
                return False
    return True
SEGMENT_SPLIT = re.compile(r"\|\||&&|[;|\n\r]")


@lru_cache(maxsize=256)
def _bash_segments_cached(cmd: str) -> tuple[str, ...]:
    return tuple(s.strip() for s in SEGMENT_SPLIT.split(cmd) if s.strip())


def bash_segments(cmd: str) -> tuple[str, ...]:
    if len(cmd) <= _CACHED_TEXT_MAX_CHARS:
        return _bash_segments_cached(cmd)
    return tuple(s.strip() for s in SEGMENT_SPLIT.split(cmd) if s.strip())


@lru_cache(maxsize=256)
def _split_words_cached(segment: str) -> tuple[str, ...]:
    words = shlex.split(segment, posix=False)
    return tuple(w[1:-1] if len(w) >= 2 and w[0] == w[-1] and w[0] in "\"'" else w for w in words)


def split_words(segment: str) -> tuple[str, ...]:
    """Split shell words; posix=False preserves Windows backslashes before stripping outer quotes."""
    if len(segment) <= _CACHED_TEXT_MAX_CHARS:
        return _split_words_cached(segment)
    words = shlex.split(segment, posix=False)
    return tuple(w[1:-1] if len(w) >= 2 and w[0] == w[-1] and w[0] in "\"'" else w for w in words)


def _head(words: Sequence[str]) -> str:
    return words[0].lower().removesuffix(".exe") if words else ""


def command_index(words: Sequence[str]) -> int:
    """真正執行的指令在 words 的哪個位置：跳過開頭的 NAME=值（FOO=1 rm x），以及 env 與它的 NAME=值。
    env 帶選項（-u NAME 這類會吃掉下一個詞）時看不出哪個詞才是指令，回 -1。沒有指令時回 len(words)。"""
    i = 0
    while i < len(words) and _ASSIGNMENT.match(words[i]):
        i += 1
    if _head(words[i:]) != "env":
        return i
    i += 1
    while i < len(words) and _ASSIGNMENT.match(words[i]):
        i += 1
    return -1 if i < len(words) and words[i].startswith("-") else i


def command_heads(words: Sequence[str]) -> list[str]:
    """這一段可能執行的指令名稱。開頭的 NAME=值 不是指令；RUNS_OTHER_COMMANDS 會執行後面的參數，
    看不出哪個詞才是指令（env -u NAME rm x、bash -c 'rm x'），所以後面每個詞、以及字串裡的每個詞都算。"""
    i = 0
    while i < len(words) - 1 and _ASSIGNMENT.match(words[i]):
        i += 1
    if not words:
        return [""]
    heads = [_command_name(words[0]), _command_name(words[i])]   # 用檔名比：/bin/rm、rm.exe 都是 rm
    if " " in words[i].strip():   # 引號包住的 "rm -rf src"：整個詞與它的第一個詞都比（"C:\Program Files\...\rm.exe" 要比整個詞）
        heads.append(_command_name(words[i].split()[0]))
    if runs_other_commands(words[i:]):
        heads += [_command_name(t) for w in words[i + 1:] for t in re.split(r"[\s;&|()`'\"]+", w)
                  if t and not t.startswith("-") and not _ASSIGNMENT.match(t)]
    return heads


def runs_never_always(segment: str, words: Sequence[str]) -> bool:
    """這一段會不會執行 rm 這類永遠不給「一律允許」的指令。$( )、`、( )、單獨的 & 裡的指令不在開頭，
    command_heads 看不到（ls & rm x、$(rm x)），所以有這類語法時，段落裡每個詞都比對。"""
    if any(h in NEVER_ALWAYS for h in command_heads(words)):
        return True
    return _hides_effects(segment) and any(
        _command_name(t) in NEVER_ALWAYS for t in re.split(r"[\s;&|()`'\"<>$]+", segment) if t)


def runs_other_commands(words: Sequence[str]) -> bool:
    """words（從指令名稱開始）會不會把後面的參數當成指令執行：timeout、bash -c、uv run、docker exec 這類。"""
    if not words:
        return False
    name = _command_name(words[0])
    lead = (name, *(w.lower() for w in words[1:3]))
    if name in RUNS_OTHER_COMMANDS or any(lead[:len(sub)] == sub for sub in RUNS_OTHER_SUBCOMMANDS):
        return True
    # 子指令前面夾了選項（docker compose -f a.yml run、docker -H h exec）：看不出是哪個子指令，當成會執行
    k = 1
    while k < len(words) and not words[k].startswith("-"):
        k += 1
    plain = (name, *(w.lower() for w in words[1:k]))
    return k < len(words) and any(len(sub) > len(plain) and sub[:len(plain)] == plain for sub in RUNS_OTHER_SUBCOMMANDS)


def exact_only(words: Sequence[str]) -> bool:
    """words（從指令名稱開始）是不是 EXACT_ONLY 裡的指令：/usr/bin/git PUSH、rsync.exe 也算。"""
    lead = (_command_name(words[0]), *(w.lower() for w in words[1:2])) if words else ()
    return any(lead[:len(e)] == e for e in EXACT_ONLY)


def exact_rule_spec(text: str) -> str:
    """把一段指令原文寫成只比對它自己的規則：* ? [ 會被當成萬用字元（rm *.txt 會放行 rm -rf src/x.txt），所以要跳脫。"""
    return re.sub(r"[*?[]", lambda m: f"[{m.group()}]", text)


_SHORT_CLUSTER = re.compile(r"-[A-Za-z]+")


def _has_option(args: Sequence[str], options: tuple[str, ...]) -> bool:
    """args 裡有沒有 options 之一。以前綴比對，所以 -oFILE、--pre=x、-fprint0 都算；
    兩個字元的短選項（-o）也比對合併寫法（tree -ao、date -us）。"""
    for w in args:
        for opt in options:
            if w.startswith(opt):
                return True
            if (len(opt) == 2 and opt[0] == "-" and _SHORT_CLUSTER.fullmatch(w)
                    and opt[1] in w[1:]):
                return True
    return False


def _git_remote_read_only(rest: Sequence[str]) -> bool:
    if not rest:
        return True
    if rest[0] in ("-v", "--verbose"):
        return all(w in ("-v", "--verbose") for w in rest)
    if rest[0] == "show":
        tail = rest[1:]
        flags = [w for w in tail if w.startswith("-")]
        names = [w for w in tail if not w.startswith("-")]
        # Require -n so `git remote show` stays offline and cannot trigger credential.helper / core.sshCommand.
        return "-n" in flags and all(w == "-n" for w in flags) and len(names) == 1
    if rest[0] == "get-url":
        tail = rest[1:]
        flags = [w for w in tail if w.startswith("-")]
        names = [w for w in tail if not w.startswith("-")]
        return all(w in ("--push", "--all") for w in flags) and len(names) == 1
    return False


def _has_git_write_or_exec_option(args: Sequence[str]) -> bool:
    for w in args:
        if w == "-o" or (w.startswith("-o") and not w.startswith("--")):
            return True
        if w.startswith(("--output", "--ext-diff", "--textconv")):
            return True
    return False


def _git_tag_read_only(rest: Sequence[str]) -> bool:
    if not rest:
        return True
    if "-l" in rest or "--list" in rest:
        ok = READ_ONLY_GIT_LISTING["tag"]
        return all(w in ok or not w.startswith("-") for w in rest)
    if "-v" in rest or "--verify" in rest:
        return any(not w.startswith("-") for w in rest) and all(
            w in ("-v", "--verify") or not w.startswith("-") for w in rest
        )
    return False


def _git_config_read_only(rest: Sequence[str]) -> bool:
    query_count = sum(1 for w in rest if w in _GIT_CONFIG_QUERY_FLAGS)
    positional = [w for w in rest if not w.startswith("-")]
    return (
        query_count == 1
        and 1 <= len(positional) <= 2
        and all(w in _GIT_CONFIG_ALLOWED_FLAGS or not w.startswith("-") for w in rest)
    )


def _git_read_only(words: Sequence[str]) -> bool:
    i = 1
    while i < len(words):
        w = words[i]
        if w in _SAFE_GIT_GLOBAL_FLAGS:
            i += 1
        elif w == "-C" and i + 1 < len(words) and words[i + 1]:
            i += 2
        else:
            break
    if i >= len(words):
        return False
    sub, rest = words[i], words[i + 1:]
    if sub == "--version" and not rest:
        return True
    if _has_option(rest, SUBCOMMAND_UNSAFE_OPTIONS.get(("git", sub), ())):
        return False
    if _has_git_write_or_exec_option(rest):
        return False
    if sub in READ_ONLY_GIT:
        return True
    if sub == "help":
        return not _has_option(rest, _GIT_HELP_UNSAFE_FLAGS) and all(
            w in ("-a", "--all", "-g", "--guides", "-c", "--config") or not w.startswith("-")
            for w in rest
        )
    if sub == "worktree":
        return bool(rest) and rest[0] == "list" and all(
            w in ("--porcelain", "-v", "--verbose", "-z") for w in rest[1:]
        )
    if sub == "branch":
        ok = READ_ONLY_GIT_LISTING["branch"]
        has_list = "--list" in rest
        return all(w in ok or (has_list and not w.startswith("-")) for w in rest)
    if sub == "tag":
        return _git_tag_read_only(rest)
    if sub == "remote":
        return _git_remote_read_only(rest)
    if sub == "stash":
        return bool(rest) and rest[0] in ("list", "show")
    if sub == "symbolic-ref":
        positional = [w for w in rest if not w.startswith("-")]
        return len(positional) == 1 and all(w in _GIT_SYMBOLIC_REF_FLAGS or not w.startswith("-") for w in rest)
    if sub == "config":
        return _git_config_read_only(rest)
    return False


def _segment_read_only(words: Sequence[str]) -> bool:
    head = _head(words)
    if not head or "/" in words[0] or "\\" in words[0]:
        return False
    if len(words) == 2 and words[1] == "--version":
        return head not in NEVER_ALWAYS and head not in RUNS_OTHER_COMMANDS and head not in (".", "tee")
    args = words[1:]
    if head == "sort" and any(w.lower() in ("/o", "/output") for w in args):   # Windows 的 sort /O 檔名
        return False
    if _has_option(args, UNSAFE_OPTIONS.get(head, ())):   # 要在 Windows 白名單之前：sort、more 兩邊都有
        return False
    if len(words) >= 2 and _has_option(words[2:], SUBCOMMAND_UNSAFE_OPTIONS.get((head, words[1]), ())):
        return False
    if head in READ_ONLY_WINDOWS:
        return True
    if head == "git":
        return _git_read_only(words)
    if head in READ_ONLY_SUBCOMMANDS:
        return len(words) >= 2 and words[1] in READ_ONLY_SUBCOMMANDS[head]
    if head in MAX_OPERANDS and sum(not w.startswith("-") for w in args) > MAX_OPERANDS[head]:
        return False
    return head in READ_ONLY_COMMANDS


# 只丟掉輸出或合併 fd 的重導向。nul 只在 Windows 是空裝置：POSIX 上 >nul 會建立一個叫 nul 的檔案。
_SAFE_REDIRECT_ANY = re.compile(r"\d?>&\d|\d?>\s*(?:/dev/null|\$null)(?![\w./\\:-])", re.I)
_SAFE_REDIRECT_WINDOWS = re.compile(r"\d?>&\d|\d?>\s*(?:/dev/null|\$null|nul)(?![\w./\\:-])", re.I)


def _safe_redirect(is_windows: bool | None = None) -> re.Pattern[str]:
    win = IS_WINDOWS if is_windows is None else is_windows
    return _SAFE_REDIRECT_WINDOWS if win else _SAFE_REDIRECT_ANY


_QUOTED = re.compile(r"'[^']*'|\"(?:[^\"\\`]|[\\`].)*\"", re.S)
_DOUBLE_QUOTED = re.compile(r"\"(?:[^\"\\`]|[\\`].)*\"", re.S)
_SUBSHELL_OR_BACKTICK = re.compile(r"\$\(|`|\$'")
_ESCAPED_DOUBLE_QUOTE = re.compile(r'(?<!\\)(?:\\\\)*\\"')
_OPT_VALUE_SEP = re.compile(r"[=:]")
INPUT_REDIRECT_PREFIX = re.compile(r"^\d*<+")
_PATH_SEP = re.compile(r"[/\\]")
_DRIVE_PREFIX = re.compile(r"^[A-Za-z]:")
_WIN_DRIVE_ABS = re.compile(r"^[A-Za-z]:[\\/]")
_WIN_ENV_VAR = re.compile(r"%\w+%")


def _unquoted(cmd: str) -> str:
    """去掉引號內的文字。引號內的括號只是字面文字（grep "foo("）；沒有成對的引號保持原樣。"""
    return _QUOTED.sub(" ", cmd)


def _hides_effects(cmd: str, is_windows: bool | None = None) -> bool:
    """有沒有看不出會做什麼的語法：$( )、`、$'（POSIX ANSI-C 引號）；雙引號內的 \\"（PowerShell 不視為跳脫）；
    引號外的 (：子殼層 (rm x)、PowerShell 子運算式、@(...)；丟掉輸出與合併 fd 之外的 >（會寫檔，含 2> a.py、&> a.py）；
    && 之外的 &（ls & rm x、|&、結尾的 &：在背景或另一段執行別的指令）。"""
    if _SUBSHELL_OR_BACKTICK.search(cmd):
        return True
    if any(m.group(0).startswith('"') and _ESCAPED_DOUBLE_QUOTE.search(m.group(0)) for m in _QUOTED.finditer(cmd)):
        return True
    bare = _unquoted(cmd)
    if "(" in bare:
        return True
    rest = _safe_redirect(is_windows).sub(" ", bare).replace("&&", " ")
    return ">" in rest or "&" in rest


def _command_name(word: str) -> str:
    """指令的檔名：/bin/rm、C:\\Windows\\cmd.exe、\\rm、RM.EXE 都還原成 rm、cmd。"""
    return _PATH_SEP.split(word)[-1].lower().removesuffix(".exe")


def prefix_rule_covers(spec: str, segment: str, *, is_windows: bool | None = None) -> bool:
    """允許規則 spec 能不能自動放行 segment。前綴規則（xxx:*）只寫了開頭，後面的部分使用者沒看過，所以：
    - 有看不出效果的語法（_hides_effects）不放行；
    - 前綴之後有引號外的 NAME=值 不放行：make build SHELL=rm 會換掉執行 recipe 的 shell；
    - 前綴本身會執行其他指令時（使用者自己寫的 uv run:*、ssh host:*；「一律允許」不會給這種前綴），
      前綴之後的任何詞（含引號裡的詞）是 rm 這類指令（比對檔名）就不放行。這只擋得住明寫的名稱，
      擋不住 r""m、${X} 這類寫法，所以「一律允許」對這類指令只記整段原文；
    - 開頭是純唯讀工具時只放行唯讀的用法：find:* 不涵蓋 find -delete，sort:* 不涵蓋 sort -o。
    - 前綴包含整個測試指令（pytest:*、pytest tests/a.py:*、go test:*）時，前綴之後只放行 TEST_COMMANDS 列出的選項與
      相對路徑：pytest:* 不涵蓋 pytest --basetemp=src，go test:* 不涵蓋 go test -exec rm。
    其他前綴（git commit:*、npm run:*）之後的詞是參數，不是指令：commit 訊息或腳本名稱裡的 rm、format 照常放行。
    整段原文的規則只比對到同一段文字，照常放行。只用在允許規則；ask、deny 規則照原本比對。"""
    if not spec.endswith(":*"):
        return True
    if _hides_effects(segment, is_windows):
        return False
    try:
        words, prefix = split_words(segment), split_words(spec[:-2])
        raw = shlex.split(segment, posix=False)   # 保留引號：引號裡的 a=b 是資料，不是變數設定
    except ValueError:
        return False
    if any(_ASSIGNMENT.match(w) for w in raw[len(prefix):]):
        return False
    start = command_index(prefix)
    if (start < 0 or runs_other_commands(prefix[start:])) and any(
            _command_name(t) in NEVER_ALWAYS
            for w in words[len(prefix):] for t in re.split(r"[\s;&|()`'\"]+", w) if t):
        return False
    cs = command_index(words)
    k = known_test_command(words[cs:]) if cs >= 0 else 0
    if k and len(prefix) >= cs + k and not plain_test_args(words[cs:cs + k], words[len(prefix):]):
        return False
    head = _head(words)
    if head in READ_ONLY_COMMANDS or head in READ_ONLY_WINDOWS:
        return _segment_read_only(words)
    return True


@lru_cache(maxsize=256)
def _is_read_only_bash_cached(cmd: str, is_windows: bool, shell_kind: str) -> bool:
    return _is_read_only_bash_uncached(cmd, is_windows, shell_kind)


def _is_read_only_bash_uncached(cmd: str, is_windows: bool, shell_kind: str = "") -> bool:
    effective_shell = shell_kind or (current_shell().kind if is_windows else "bash")
    return parse_and_check_read_only(
        cmd,
        is_windows=is_windows,
        shell_kind=effective_shell,
        check_segment=_segment_read_only,
    )


def is_read_only_bash(cmd: str, *, is_windows: bool | None = None) -> bool:
    """Return whether every segment in cmd is read-only (outside-workspace paths are checked separately)."""
    win = IS_WINDOWS if is_windows is None else is_windows
    shell_kind = current_shell().kind if win else "bash"
    if len(cmd) <= _CACHED_TEXT_MAX_CHARS:
        return _is_read_only_bash_cached(cmd, win, shell_kind)
    return _is_read_only_bash_uncached(cmd, win, shell_kind)


def _looks_like_path(word: str) -> bool:
    return ("/" in word or "\\" in word or word.startswith((".", "~"))
            or bool(_DRIVE_PREFIX.match(word)))


def _shell_path(word: str) -> Path | None:
    """照 shell 的方式展開 ~：~root/.ssh 是 root 的家目錄（算工作目錄外）。
    Path.expanduser 找不到這個使用者時丟 RuntimeError；Git Bash 可能認得它，所以回傳 None，當成工作目錄外（先詢問）。"""
    try:
        return Path(word).expanduser()
    except RuntimeError:
        return None


_GIT_BASH_DRIVE = re.compile(r"/(?:cygdrive/)?([A-Za-z])(?:/(.*))?", re.S)


def git_bash_path(word: str) -> str:
    """Git Bash 把 /d/x 與 /cygdrive/d/x 當成 D:\\x。轉成 D:/x；不是這種寫法的詞原樣傳回。"""
    drive = _GIT_BASH_DRIVE.fullmatch(word)
    return word if drive is None else f"{drive[1].upper()}:/{drive[2] or ''}"


def _git_bash_active() -> bool:
    return IS_WINDOWS and current_shell().kind == "bash"


def shell_drive_path(word: str) -> str:
    """word 在 shell 眼裡的路徑。只有 Windows 的 Git Bash 認 /d/x；PowerShell 與 cmd 裡 /d/x 是目前磁碟機上的 \\d\\x，
    轉了會讓工作區外的路徑看起來在裡面。"""
    return git_bash_path(word) if _git_bash_active() else word


_CD_COMMANDS = frozenset({"cd", "pushd", "set-location", "sl", "chdir"})


def _is_quoted_token(tok: str) -> bool:
    return tok.startswith(('"', "'", "$'"))


def _unwrap_segment_tokens(seg: str) -> tuple[list[str], int, int]:
    """Split a command segment and unwrap leading/trailing unquoted group delimiters `(`, `{`, `)`, `}`."""
    raw = shlex.split(seg, posix=False)
    opens = 0
    while raw and not _is_quoted_token(raw[0]):
        tok = raw[0]
        while tok and (tok[0] == "(" or (tok[0] == "{" and not tok.startswith("{}"))):
            if tok[0] == "(":
                opens += 1
            tok = tok[1:]
        if not tok:
            raw.pop(0)
        else:
            raw[0] = tok
            break
    closes = 0
    while raw and not _is_quoted_token(raw[-1]):
        tok = raw[-1]
        while tok and (tok[-1] == ")" or (tok[-1] == "}" and not tok.endswith("{}"))):
            if tok[-1] == ")":
                closes += 1
            tok = tok[:-1]
        if not tok:
            raw.pop()
        else:
            raw[-1] = tok
            break
    cmd_idx = 0
    while cmd_idx < len(raw) and _ASSIGNMENT.match(raw[cmd_idx]):
        cmd_idx += 1
    return [_unquote(t) for t in raw[cmd_idx:]], opens, closes


def _classify_outside_arg(w: str, *, is_cd: bool, safe_redirect: re.Pattern[str]) -> tuple[str, str, bool]:
    """Classify one command argument for outside-workspace path checks."""
    if safe_redirect.fullmatch(w):
        return "skip", "", False
    if is_cd and w == "-":
        return "outside", w, False
    was_opt = False
    is_path_opt = False
    was_redirect = False
    if w.startswith("-"):
        sep = _OPT_VALUE_SEP.search(w)
        if sep is None:
            return "skip", "", False
        was_opt = True
        is_path_opt = w[:sep.start()].lower() in _PATH_OPTIONS
        w = _unquote(w[sep.end():])
    else:
        stripped = INPUT_REDIRECT_PREFIX.sub("", w)
        if stripped != w:
            was_redirect = True
            w = _unquote(stripped)
    if not w:
        return "skip", "", False
    if "$" in w or _WIN_ENV_VAR.search(w):
        return "outside", w, False
    tracks_cd = is_cd and not was_redirect and (not was_opt or is_path_opt)
    if not _looks_like_path(w) and not tracks_cd:
        return "skip", "", False
    return "path", w, tracks_cd


def bash_outside_paths(cmd: str, workdir: Path, *, resolve: Callable[[Path], Path] = Path.resolve) -> list[str]:
    """Return path arguments (including cd targets and variable paths) pointing outside workdir."""
    wd = workdir if isinstance(workdir, Path) else Path(workdir)
    resolved_workdir = resolve(wd)
    outside: list[str] = []
    base = resolved_workdir
    base_stack: list[Path] = []
    safe_redirect = _safe_redirect()
    for seg in bash_segments(cmd):
        try:
            words, opens, closes = _unwrap_segment_tokens(seg)
        except ValueError:
            return [seg]
        for _ in range(opens):
            base_stack.append(base)
        head = _head(words)
        is_cd = head in _CD_COMMANDS
        for raw_arg in words[1:]:
            kind, w, tracks_cd = _classify_outside_arg(raw_arg, is_cd=is_cd, safe_redirect=safe_redirect)
            if kind == "skip":
                continue
            if kind == "outside":
                outside.append(w)
                continue
            if not IS_WINDOWS and _WIN_DRIVE_ABS.match(w):
                outside.append(w)
                continue
            shell_path = _shell_path(shell_drive_path(w))
            if shell_path is None:
                outside.append(w)
                continue
            target = resolve(base / shell_path)
            if not target.is_relative_to(resolved_workdir):
                outside.append(w)
            elif tracks_cd:
                base = target
        if is_cd and len(words) == 1:
            outside.append("~")
        for _ in range(closes):
            if base_stack:
                base = base_stack.pop()
    return outside


def bash_outside_posix_paths(cmd: str, workdir: str, *, home: str | None = None) -> list[str]:
    """Return path arguments (including cd targets and variable paths) pointing outside a remote POSIX workdir."""
    resolved_workdir = normalize_remote_posix(workdir, ".")
    outside: list[str] = []
    base = resolved_workdir
    base_stack: list[str] = []
    safe_redirect = _safe_redirect(is_windows=False)
    for seg in bash_segments(cmd):
        try:
            words, opens, closes = _unwrap_segment_tokens(seg)
        except ValueError:
            return [seg]
        for _ in range(opens):
            base_stack.append(base)
        head = _head(words)
        is_cd = head in _CD_COMMANDS
        for raw_arg in words[1:]:
            kind, w, tracks_cd = _classify_outside_arg(raw_arg, is_cd=is_cd, safe_redirect=safe_redirect)
            if kind == "skip":
                continue
            if kind == "outside":
                outside.append(w)
                continue
            if _WIN_DRIVE_ABS.match(w) or (w.startswith("~") and w != "~" and not w.startswith("~/")):
                outside.append(w)
                continue
            try:
                target = normalize_remote_posix(base, w, home=home)
            except ValueError:
                outside.append(w)
                continue
            if not remote_is_relative_to(target, resolved_workdir):
                outside.append(w)
            elif tracks_cd:
                base = target
        if is_cd and len(words) == 1:
            if home is None:
                outside.append("~")
            else:
                try:
                    home_norm = normalize_remote_posix(resolved_workdir, "~", home=home)
                except ValueError:
                    outside.append("~")
                else:
                    if not remote_is_relative_to(home_norm, resolved_workdir):
                        outside.append("~")
                    else:
                        base = home_norm
        for _ in range(closes):
            if base_stack:
                base = base_stack.pop()
    return outside


def _bash_spec_matches(spec: str, segment: str) -> bool:
    if spec.endswith(":*"):
        prefix = spec[:-2].rstrip()
        return segment == prefix or segment.startswith(prefix + " ")
    return fnmatch.fnmatchcase(segment, spec)


# ---- 檔案指令的運算元（Q17：Read 與 Edit 的 deny 規則也約束 Bash）-----------------------------------
# 只看指令文字，盡力而為，不是安全邊界：萬用字元、$VAR、cd 之後的相對路徑、直譯器自己開的檔案看不到。
# 寧可漏掉也不要誤擋：運算元分不清是檔案還是選項值的指令不列。
FILE_READERS = {
    "cat", "tac", "head", "tail", "less", "more", "nl", "wc", "od", "xxd", "strings", "base64", "cksum",
    "md5sum", "sha1sum", "sha256sum", "sha512sum", "diff", "cmp", "file", "type", "get-content", "gc", "sort", "cut",
}
PATTERN_READERS = {"grep", "egrep", "fgrep", "rg", "sed", "awk", "gawk", "select-string", "sls"}   # 第一個運算元是樣式或程式
FILE_WRITERS = {
    "tee", "rm", "touch", "truncate", "set-content", "sc", "add-content", "ac", "out-file", "clear-content",
    "remove-item", "ri", "del", "erase", "new-item", "ni",
}
FILE_COPIERS = {"cp", "copy", "copy-item"}          # 最後一個運算元是目的地，其餘是來源
FILE_MOVERS = {"mv", "move", "move-item", "mi"}     # 來源會被移走，所以來源也算寫入
# 吃掉下一個詞的選項（運算元不是檔案）
_VALUE_OPTIONS = {
    "head": {"-n", "-c"}, "tail": {"-n", "-c", "-s"}, "sort": {"-k", "-t", "-S", "-T"},
    "cut": {"-d", "-f", "-c", "-b"}, "touch": {"-d", "-t", "-r"}, "truncate": {"-s", "-r"},
    "xxd": {"-l", "-s", "-c", "-g"}, "base64": {"-w", "--wrap"}, "od": {"-N", "-j", "-A", "-t", "-w"},
    "strings": {"-n"},
    "grep": {"-A", "-B", "-C", "-m", "-d", "-D", "--include", "--exclude", "--exclude-dir", "--max-count"},
    "rg": {"-A", "-B", "-C", "-m", "-g", "--glob", "-t", "-T", "--type", "-M", "-j", "-d", "--max-depth"},
    "sed": {"-l"}, "awk": {"-F", "-v"},
}
_VALUE_OPTIONS["egrep"] = _VALUE_OPTIONS["fgrep"] = _VALUE_OPTIONS["grep"]
_VALUE_OPTIONS["gawk"] = _VALUE_OPTIONS["awk"]
_PATTERN_OPTIONS = {"-e", "--regexp", "-f", "--file", "--expression", "-pattern"}    # 有給這些選項，所有運算元都是檔案；選項的值是樣式或樣式檔
_PATTERN_OPTIONS_WITH_VALUE = ("--regexp=", "--file=", "--expression=")
_PATH_OPTIONS = {"-path", "-literalpath", "-filepath", "-pspath", "-destination"}   # PowerShell：下一個詞是路徑
_REDIRECT = re.compile(r"(?:(?<!\w)\d+|&)?(>>|>\||<<<|<<|>&|<&|>|<)")
_SED_IN_PLACE = re.compile(r"-[A-Za-z]*i|--in-place(?:=|$)")


_ANSI_C_ESCAPE = re.compile(r"\\(?:x([0-9A-Fa-f]{1,2})|u([0-9A-Fa-f]{1,4})|U([0-9A-Fa-f]{1,8})|([0-7]{1,3})|(.))", re.S)
_ANSI_C_SIMPLE = {"a": "\a", "b": "\b", "e": "\x1b", "E": "\x1b", "f": "\f", "n": "\n", "r": "\r", "t": "\t",
                  "v": "\v", "\\": "\\", "'": "'", '"': '"', "?": "?"}


def _ansi_c(match: re.Match[str]) -> str:
    hex2, hex4, hex8, octal, other = match.groups()
    try:
        if octal:
            return chr(int(octal, 8) & 0xFF)
        if hex2 or hex4 or hex8:
            return chr(int(hex2 or hex4 or hex8, 16))
    except ValueError:                  # 超出 Unicode 範圍：原樣留著
        return match.group()
    return _ANSI_C_SIMPLE.get(other, match.group())


def _unquote(word: str) -> str:
    """去掉整個詞外面的引號。$'…' 是 ANSI-C 引號：$'.env' 與 $'\\x2eenv' 都是 .env，跳脫序列要還原。"""
    if len(word) >= 3 and word.startswith("$'") and word.endswith("'"):
        return _ANSI_C_ESCAPE.sub(_ansi_c, word[2:-1])
    return word[1:-1] if len(word) >= 2 and word[0] == word[-1] and word[0] in "\"'" else word


def _discarded(target: str, is_windows: bool | None = None) -> bool:
    """丟掉輸出的重新導向目標（>/dev/null、>$null、Windows 的 >nul）不是檔案。"""
    win = IS_WINDOWS if is_windows is None else is_windows
    low = target.lower()
    return low.startswith(("/dev/", "&")) or low == "$null" or (win and low == "nul")


def _file_operands(args: list[str], value_options: AbstractSet[str] = frozenset()) -> list[str]:
    """args 裡的檔案運算元：跳過選項與選項的值；-- 之後都是檔案；PowerShell 的 -Path 之類的值是檔案。"""
    out: list[str] = []
    i, only_files = 0, False
    while i < len(args):
        word = args[i]
        if only_files:
            out.append(word)
        elif word == "--":
            only_files = True
        elif word.lower() in _PATH_OPTIONS:
            if i + 1 < len(args):
                out.append(args[i + 1])
            i += 1
        elif (sep := _OPT_VALUE_SEP.search(word)) and word[:sep.start()].lower() in _PATH_OPTIONS:
            value = _unquote(word[sep.end():])
            if value:
                out.append(value)
        elif word.startswith("-") and len(word) > 1:
            if word in value_options:
                i += 1
        else:
            out.append(word)
        i += 1
    return out


def _take_option(args: list[str], short: str, long: str, takes_value: str) -> tuple[list[str], list[str]]:
    """args 裡帶值的選項：-s VALUE、-sVALUE、和別的短選項合寫的 -rs VALUE、--long=VALUE、--long VALUE。
    takes_value 是這個指令所有會吃參數的短選項字母（合寫時，第一個吃參數的字母把後面的字都當成它的值）。
    回傳 (這個選項的值, 拿掉這個選項與它的值之後的 args)。"""
    values: list[str] = []
    rest: list[str] = []
    words = iter(args)
    for word in words:
        if word == "--":
            rest.append(word)
            rest.extend(words)
            break
        found, value = False, ""
        if word.startswith("--"):
            name, eq, value = word[2:].partition("=")
            found, needs_next = name == long, not eq
        elif word.startswith("-") and len(word) > 1:
            needs_next = False
            for at, letter in enumerate(word[1:], 2):
                if letter in takes_value:
                    found, value = letter == short, word[at:]
                    needs_next = not value
                    break
        if not found:
            rest.append(word)
            continue
        if needs_next:
            value = next(words, "")
        if value:
            values.append(value)
    return values, rest


def _pattern_reader_targets(head: str, args: list[str]) -> tuple[list[str], list[str]]:
    args = ["-pattern" if w.lower() == "-pattern" else w for w in args]    # PowerShell 的選項不分大小寫
    reads: list[str] = []
    if any(w in _PATTERN_OPTIONS or w.startswith(_PATTERN_OPTIONS_WITH_VALUE) for w in args):
        operands = _file_operands(args, _VALUE_OPTIONS.get(head, set()) | _PATTERN_OPTIONS)
        reads += [args[i + 1] for i, w in enumerate(args[:-1]) if w in ("-f", "--file")]   # 樣式檔或程式檔也是讀
        reads += [w.partition("=")[2] for w in args if w.startswith("--file=")]
    else:
        operands = _file_operands(args, _VALUE_OPTIONS.get(head, set()))[1:]     # 第一個運算元是樣式或程式
    reads += operands
    in_place = head == "sed" and any(_SED_IN_PLACE.match(w) for w in args)
    return reads, (operands if in_place else [])


@lru_cache(maxsize=256)
def _split_redirects_cached(token: str) -> tuple[str, ...]:
    match = _REDIRECT.search(token)
    if token[:1] in "\"'" or match is None or any(c in token[:match.start()] for c in "\"'"):
        return (token,)
    pieces = tuple(p for p in (token[:match.start()], match.group(0)) if p)
    rest = token[match.end():]
    return pieces + (_split_redirects_cached(rest) if rest else ())


def _split_redirects_uncached(token: str) -> tuple[str, ...]:
    match = _REDIRECT.search(token)
    if token[:1] in "\"'" or match is None or any(c in token[:match.start()] for c in "\"'"):
        return (token,)
    pieces = tuple(p for p in (token[:match.start()], match.group(0)) if p)
    rest = token[match.end():]
    return pieces + (_split_redirects_uncached(rest) if rest else ())


def _split_redirects(token: str) -> list[str]:
    """把詞裡的重新導向運算子拆成獨立的詞（echo x>f、2>f）。引號開頭的詞或運算子前面有引號的詞是字串，不拆。"""
    if len(token) <= _CACHED_TEXT_MAX_CHARS:
        return list(_split_redirects_cached(token))
    return list(_split_redirects_uncached(token))


@lru_cache(maxsize=256)
def _file_targets_cached(view: str, redirects: bool, is_windows: bool) -> tuple[tuple[str, ...], tuple[str, ...]]:
    return _file_targets_uncached(view, redirects, is_windows)


def _extract_redirects(tokens: list[str], redirects: bool, is_windows: bool) -> tuple[list[str], list[str], list[str]]:
    reads, writes, words = list[str](), list[str](), list[str]()
    i = 0
    while i < len(tokens):
        match = _REDIRECT.fullmatch(tokens[i])
        if match is None:
            words.append(_unquote(tokens[i]))
        else:
            op, target = match.group(1), (_unquote(tokens[i + 1]) if i + 1 < len(tokens) else "")
            if op not in ("<<", "<<<", ">&", "<&") and redirects and target and not _discarded(target, is_windows):
                (reads if op == "<" else writes).append(target)
            i += 1
        i += 1
    return words, reads, writes


def _command_file_targets(head: str, args: list[str]) -> tuple[list[str], list[str]]:
    if head in FILE_READERS:
        outputs, args = _take_option(args, "o", "output", "kotST") if head == "sort" else ([], args)
        return _file_operands(args, _VALUE_OPTIONS.get(head, set())), outputs
    if head in PATTERN_READERS:
        return _pattern_reader_targets(head, args)
    if head in FILE_WRITERS:
        return [], _file_operands(args, _VALUE_OPTIONS.get(head, set()))
    if head in FILE_COPIERS | FILE_MOVERS:
        into, args = _take_option(args, "t", "target-directory", "tS") if head in ("cp", "mv") else ([], args)
        operands = _file_operands(args)
        sources, destination = (operands, into) if into else (operands[:-1], operands[-1:])
        return sources, destination + (sources if head in FILE_MOVERS else [])
    return [], []


def _file_targets_uncached(view: str, redirects: bool, is_windows: bool) -> tuple[tuple[str, ...], tuple[str, ...]]:
    try:
        split_fn = _split_redirects_cached if len(view) <= _CACHED_TEXT_MAX_CHARS else _split_redirects_uncached
        tokens = [piece for t in shlex.split(view, posix=False) for piece in split_fn(t)]   # 保留引號：'>x' 是字串
    except ValueError:
        return (), ()
    words, reads, writes = _extract_redirects(tokens, redirects, is_windows)
    while words and _ASSIGNMENT.match(words[0]):
        del words[0]
    if not words:
        return tuple(reads), tuple(writes)
    more_reads, more_writes = _command_file_targets(_command_name(words[0]), words[1:])
    return tuple(reads + more_reads), tuple(p for p in writes + more_writes if not _discarded(p, is_windows))


def _file_targets_tuple(
    view: str,
    redirects: bool = True,
    *,
    is_windows: bool | None = None,
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    win = IS_WINDOWS if is_windows is None else is_windows
    if len(view) <= _CACHED_TEXT_MAX_CHARS:
        return _file_targets_cached(view, redirects, win)
    return _file_targets_uncached(view, redirects, win)


def file_targets(
    view: str,
    redirects: bool = True,
    *,
    is_windows: bool | None = None,
) -> tuple[list[str], list[str]]:
    """一段指令會讀哪些檔案、寫哪些檔案：重新導向目標（> >> < 與 2> &>），加上認得的檔案指令的運算元。
    view 是管線、&&、; 已拆開的一段。redirects=False 時重新導向只跳過、不算：deny_ask_match_views 為包在 timeout、env 裡
    的指令補的那幾段已經去掉引號（echo 'x > f' 會變成 echo x > f），看不出 > 是不是字串；原樣的段落才看重新導向。"""
    reads, writes = _file_targets_tuple(view, redirects, is_windows=is_windows)
    return list(reads), list(writes)


ASSIGNMENT_RE = _ASSIGNMENT
bash_spec_matches = _bash_spec_matches
command_name = _command_name
file_targets_tuple = _file_targets_tuple
looks_like_path = _looks_like_path
