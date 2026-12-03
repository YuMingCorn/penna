"""P0-1：唯讀判定不能被包裝指令或寫檔旗標繞過；2.1-10：SymbolOutline 與 RepoMap 不能跳過工作區外的詢問。

無法靜態確認唯讀的指令一律降級：default 模式詢問，plan 模式拒絕。
"""

import pytest

from agent_harness.permission.engine import PermissionEngine, is_read_only_bash
from agent_harness.tools import default_tools

T = default_tools()

BYPASSES = [
    "env rm -rf src",
    "env",
    "printenv",
    "printenv OPENAI_API_KEY",
    "find . -fprintf out.txt %p",
    "find . -fprint0 out.txt",
    "find . -fprint out.txt",
    "find . -fls out.txt",
    "rg --pre ./evil.sh foo",
    "rg --pre=./evil.sh foo",
    "rg --hostname-bin=./evil.sh foo",
    "uniq a.txt b.txt",
    "uniq -c a.txt b.txt",
    "tree -o out.txt",
    "tree -oout.txt",
    "Write-Output (Remove-Item .\\src -Recurse)",
    "Get-ChildItem @(Remove-Item x)",
    "ls (rm -rf src)",
    "sort --compress-program=./evil.sh a.txt",
    "date -s 2020-01-01",
    "date --set=2020-01-01",
    "hostname evil",
    "file -C -m magic",
    "less -o log.txt a.txt",
    "git grep -O./evil.sh foo",
    "git grep --open-files-in-pager=./evil.sh foo",
    "go env -w GOFLAGS=-x",
    # 單一 & 會把後面當成另一個指令；帶 fd 或 & 的重導向會寫檔
    "ls & rm -rf src",
    "dir & del x",
    "echo x 1> src/a.py",
    "echo x &> a.py",
    "cat nope 2> a.py",
    "ls |& tee x",
    # checker 找到的反例
    "less +!rm f",
    "git diff --ext-diff",
    "git log -p --ext-diff",
]

STILL_READ_ONLY = [
    "ls -la",
    "find . -name '*.py' -print",
    "rg -n 'def foo(' src",
    "grep -n \"call(x)\" a.py",
    "uniq a.txt",
    "uniq -c a.txt",
    "sort a.txt | uniq",
    "tree -L 2",
    "date +%Y",
    "hostname",
    "file a.py",
    "git grep -n foo",
    "go env GOPATH",
    "Write-Output 'a (b)'",
    "ls 2>&1",
    "ls 2>/dev/null",
    "dir 2>nul",
    "Get-ChildItem 2>$null",
    "grep -n '->' a.py",
    "git status && ls",
]


def _engine(tmp_path, mode):
    return PermissionEngine.from_strings(tmp_path, mode)


@pytest.mark.parametrize("cmd", BYPASSES)
def test_unconfirmable_commands_are_not_read_only(cmd):
    assert not is_read_only_bash(cmd), cmd


@pytest.mark.parametrize("cmd", BYPASSES)
def test_unconfirmable_commands_ask_in_default_and_deny_in_plan(tmp_path, cmd):
    bash = T.get("Bash")
    assert _engine(tmp_path, "default").check(bash, {"command": cmd}).verdict == "ask", cmd
    assert _engine(tmp_path, "plan").check(bash, {"command": cmd}).verdict == "deny", cmd


@pytest.mark.parametrize("cmd", STILL_READ_ONLY)
def test_ordinary_reads_stay_read_only(tmp_path, cmd):
    assert is_read_only_bash(cmd), cmd
    assert _engine(tmp_path, "plan").check(T.get("Bash"), {"command": cmd}).verdict == "allow", cmd


def test_env_wrapped_rm_never_runs_in_plan_mode(tmp_path):
    d = _engine(tmp_path, "plan").check(T.get("Bash"), {"command": "env rm -rf src"})
    assert d.verdict == "deny"


@pytest.mark.parametrize("tool,arg", [("SymbolOutline", "file_path"), ("RepoMap", "path")])
def test_symbol_tools_ask_outside_workspace(tmp_path, tool, arg):
    outside = tmp_path.parent / "elsewhere"
    e = _engine(tmp_path, "default")
    assert e.check(T.get(tool), {arg: str(outside)}).verdict == "ask"
    root = tmp_path.anchor   # 整顆磁碟（Windows 是 C:\，POSIX 是 /）
    assert e.check(T.get(tool), {arg: root if arg == "path" else root + "x.py"}).verdict == "ask"


@pytest.mark.parametrize("tool,arg", [("SymbolOutline", "file_path"), ("RepoMap", "path")])
def test_symbol_tools_still_allowed_inside_workspace(tmp_path, tool, arg):
    e = _engine(tmp_path, "default")
    assert e.check(T.get(tool), {arg: "src"}).verdict == "allow"
    assert _engine(tmp_path, "plan").check(T.get(tool), {arg: "src"}).verdict == "allow"


def test_repo_map_without_path_is_allowed(tmp_path):
    assert _engine(tmp_path, "default").check(T.get("RepoMap"), {}).verdict == "allow"


def test_env_wrapper_does_not_unlock_always_for_rm(tmp_path):
    """env 現在會詢問；「一律允許」不能建議 env rm:*，否則 rm 的保護就被繞過。"""
    e = _engine(tmp_path, "default")
    assert e.suggest_rules(T.get("Bash"), {"command": "env rm -rf src"}) == []
    assert e.suggest_rules(T.get("Bash"), {"command": "env FOO=1 -i rm x"}) == []
    assert [str(r) for r in e.suggest_rules(T.get("Bash"), {"command": "env NODE_ENV=test npm run build"})] \
        == ["Bash(env NODE_ENV=test npm run build:*)"]
    assert [str(r) for r in e.suggest_rules(T.get("Bash"), {"command": "env FOO=1"})] == ["Bash(env FOO=1)"]
    # 帶參數的選項（-u NAME、-C DIR）會讓「第一個不是選項的詞」看起來像指令：不能因此漏看 rm
    assert e.suggest_rules(T.get("Bash"), {"command": "env -u X rm -rf src"}) == []
    assert e.suggest_rules(T.get("Bash"), {"command": "env -C . rm x"}) == []
    # env 帶選項時只記住整段原文，不給前綴
    assert [str(r) for r in e.suggest_rules(T.get("Bash"), {"command": "env -u X npm run build"})] \
        == ["Bash(env -u X npm run build)"]
    assert [str(r) for r in e.suggest_rules(T.get("Bash"), {"command": "npm run build"})] == ["Bash(npm run build:*)"]


def test_nul_redirect_is_only_safe_on_windows(monkeypatch):
    """Windows 的 nul 是空裝置；POSIX 上 >nul 會建立一個叫 nul 的檔案。"""
    from agent_harness.permission import bash_policy
    monkeypatch.setattr(bash_policy, "IS_WINDOWS", False)
    assert not is_read_only_bash("ls >nul")
    assert is_read_only_bash("ls 2>/dev/null")
    monkeypatch.setattr(bash_policy, "IS_WINDOWS", True)
    assert is_read_only_bash("dir 2>nul")
