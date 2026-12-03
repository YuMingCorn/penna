from pathlib import Path

import pytest

from agent_harness.permission.engine import PermissionEngine, parse_rule
from agent_harness.context.settings import load_settings
from agent_harness.tools import default_tools

T = default_tools()


def eng(tmp_path, mode="default", **kw):
    return PermissionEngine.from_strings(tmp_path, mode, kw.get("allow", ()), kw.get("ask", ()), kw.get("deny", ()))


def v(e, tool, **args):
    return e.check(T.get(tool), args).verdict


def test_parse_rule():
    assert str(parse_rule("Bash(npm run test:*)")) == "Bash(npm run test:*)"
    assert parse_rule("Bash").spec is None and parse_rule("Bash(*)").spec is None


def test_defaults(tmp_path):
    e = eng(tmp_path)
    assert v(e, "Read", file_path="x.py") == "allow"
    assert v(e, "Read", file_path="/etc/passwd") == "ask"
    assert v(e, "Bash", command="git status && ls") == "allow"
    assert v(e, "Bash", command="pip install x") == "ask"
    assert v(e, "Bash", command="ls > out.txt") == "ask"
    assert v(e, "Edit", file_path="a.py", old_string="a", new_string="b") == "ask"
    assert v(e, "WebFetch", url="https://example.com") == "ask"
    assert v(e, "Bash", command="sudo ls") == "deny"


def test_modes(tmp_path):
    assert v(eng(tmp_path, "acceptEdits"), "Write", file_path="a.py", content="") == "allow"
    assert v(eng(tmp_path, "acceptEdits"), "Write", file_path="/tmp/zz.py", content="") == "ask"
    assert v(eng(tmp_path, "plan"), "Write", file_path="a.py", content="") == "deny"
    assert v(eng(tmp_path, "plan"), "Bash", command="git log") == "allow"
    assert v(eng(tmp_path, "plan"), "Bash", command="make") == "deny"
    assert v(eng(tmp_path, "bypass"), "Bash", command="make") == "allow"
    assert v(eng(tmp_path, "bypass"), "Bash", command="sudo make") == "deny"
    assert eng(tmp_path, "bypassPermissions").mode == "bypassPermissions"
    assert eng(tmp_path, "bypass").mode == "bypassPermissions"   # 舊名稱仍是別名
    assert eng(tmp_path, "dontAsk").mode == "dontAsk"
    assert eng(tmp_path, "auto").mode == "auto"
    with pytest.raises(ValueError):
        eng(tmp_path, "yolo")


def test_bash_rules(tmp_path):
    e = eng(tmp_path, allow=["Bash(npm run test:*)", "Bash(make)"], deny=["Bash(git push:*)"])
    assert v(e, "Bash", command="npm run test -- -k x") == "allow"
    assert v(e, "Bash", command="npm run testing") == "ask"
    assert v(e, "Bash", command="make") == "allow"
    assert v(e, "Bash", command="make && rm -rf build") == "ask"   # 每段都要被允許
    assert v(e, "Bash", command="ls && git push origin main") == "deny"
    assert v(eng(tmp_path, "bypass", deny=["Bash(git push:*)"]), "Bash", command="git push") == "deny"


def test_path_rules(tmp_path):
    e = eng(tmp_path, allow=["Edit(src/**)"], deny=["Read(*.env)", "Read(//etc/**)"])
    assert v(e, "Edit", file_path="src/a/b.py", old_string="a", new_string="b") == "allow"
    assert v(e, "Write", file_path="src/new.py", content="") == "allow"   # Edit 規則套到 Write
    assert v(e, "Write", file_path="docs/new.md", content="") == "ask"
    assert v(e, "Read", file_path="config/.env") == "deny"
    assert v(e, "Grep", pattern="x", path="/etc") == "deny"               # Read 規則套到 Grep


def test_ask_rule_beats_allow(tmp_path):
    e = eng(tmp_path, allow=["Bash"], ask=["Bash(rm:*)"])
    assert v(e, "Bash", command="make") == "allow"
    assert v(e, "Bash", command="rm a") == "ask"


def test_webfetch_domain(tmp_path):
    e = eng(tmp_path, allow=["WebFetch(domain:python.org)"])
    assert v(e, "WebFetch", url="https://docs.python.org/3/") == "allow"
    assert v(e, "WebFetch", url="https://evilpython.org/") == "ask"


def test_auto_allow_tools(tmp_path):
    assert v(eng(tmp_path), "BashOutput", job_id="bg_1") == "allow"
    assert v(eng(tmp_path, deny=["KillShell"]), "KillShell", job_id="bg_1") == "deny"


def test_settings_merge(tmp_path):
    home = tmp_path / "home"
    (home / ".agent").mkdir(parents=True)
    (home / ".agent/settings.json").write_text('{"permissions": {"allow": ["Bash(make)"]}}', encoding="utf-8")
    wd = tmp_path / "proj"
    (wd / ".agent").mkdir(parents=True)
    (wd / ".agent/settings.json").write_text('{"permissions": {"deny": ["Read(*.env)"], "defaultMode": "plan"}}', encoding="utf-8")
    (wd / ".agent/settings.local.json").write_text("{broken", encoding="utf-8")
    s = load_settings(wd, home)
    assert s.allow == ["Bash(make)"] and s.deny == ["Read(*.env)"] and s.default_mode == "plan"
    assert len(s.errors) == 1


# ---- 第 2 輪：Windows 路徑、唯讀白名單擴充、一律允許存檔 -------------------

from pathlib import PurePosixPath, PureWindowsPath

from agent_harness.permission.engine import bash_outside_paths, is_read_only_bash, path_spec_matches
from agent_harness.context.settings import add_local_allow


def test_abs_path_rule_is_drive_agnostic_on_windows(tmp_path):
    # pytest 的 tmp 在 C:，giga 在 D: 啟動時，//etc/** 仍要對 C:\etc 成立
    assert path_spec_matches("//etc/**", PureWindowsPath(r"C:\etc"), tmp_path)
    assert path_spec_matches("//etc/**", PureWindowsPath(r"D:\etc\hosts"), tmp_path)
    assert path_spec_matches("//c/Users/**", PureWindowsPath(r"C:\Users\me\x.txt"), tmp_path)
    assert path_spec_matches("//C:/Users/**", PureWindowsPath(r"C:\Users\me"), tmp_path)
    assert not path_spec_matches("//c/Users/**", PureWindowsPath(r"D:\Users\me"), tmp_path)
    assert path_spec_matches("//etc/**", PurePosixPath("/etc/passwd"), tmp_path)
    assert not path_spec_matches("//etc/**", PurePosixPath("/home/etc"), tmp_path)


def test_read_only_whitelist_additions():
    for cmd in ["cd src && ls", "git ls-files", "git rev-list HEAD", "python --version",
                "pip list", "npm ls", "git branch -a", "git remote -v", "sort a.txt | uniq",
                "Get-Process", "Set-Location src; Get-ChildItem", "git stash list", "diff a b"]:
        assert is_read_only_bash(cmd), cmd
    for cmd in ["git branch -D main", "git remote add o url", "git tag v1", "git stash",
                "./build.sh --version", "pip install x", "sort -o out.txt a", "npm version patch",
                "Get-ChildItem | Where-Object { Remove-Item $_ }", "find . -delete"]:
        assert not is_read_only_bash(cmd), cmd


def test_reads_outside_workspace_ask(tmp_path):
    e = eng(tmp_path)
    assert v(e, "Bash", command="cat README.md") == "allow"
    assert v(e, "Bash", command="cat /etc/passwd") == "ask"
    assert v(e, "Bash", command="cat ~/.ssh/id_rsa") == "ask"
    assert v(e, "Bash", command="cat $HOME/.bashrc") == "ask"
    assert v(e, "Bash", command="cd .. && ls") == "ask"
    assert v(e, "Bash", command="cd") == "ask"
    assert v(e, "Bash", command="cd src && cat ../README.md") == "allow"
    assert v(e, "Bash", command="grep -r foo .") == "allow"
    assert bash_outside_paths("cat ../x", tmp_path) == ["../x"]
    # plan 模式只看唯讀，不因讀工作區外而拒絕
    assert v(eng(tmp_path, "plan"), "Bash", command="cat /etc/hosts") == "ask"


def test_always_suggests_prefix_rules(tmp_path):
    e = eng(tmp_path)
    sug = lambda cmd: [str(r) for r in e.suggest_rules(T.get("Bash"), {"command": cmd})]  # noqa: E731
    assert sug("git commit -m 'x'") == ["Bash(git commit:*)"]
    assert sug("npm run test -- -k a") == ["Bash(npm run test:*)"]     # 前綴寫到第一個選項前
    assert sug("python tests/x.py") == ["Bash(python tests/x.py:*)"]   # 加上第一個路徑：python x.py 不涵蓋 python -c
    assert sug("pytest tests/test_a.py") == ["Bash(pytest:*)"]   # 測試指令的一般用法：整個測試指令（決定 1）
    assert sug("ls && make build") == ["Bash(make build:*)"]       # 唯讀段不用規則
    assert sug("rm -rf build") == []
    assert sug("make && Remove-Item x") == []
    assert sug("del x.txt") == []
    assert [str(r) for r in e.suggest_rules(T.get("WebFetch"), {"url": "https://docs.python.org/3"})] == \
        ["WebFetch(domain:docs.python.org)"]


def test_always_persists_to_local_settings(tmp_path):
    from agent_harness.context.settings import load_settings, local_settings_path
    e = eng(tmp_path)
    e.local_settings = local_settings_path(tmp_path)
    assert v(e, "Bash", command="git commit -m a") == "ask"
    e.remember(T.get("Bash"), {"command": "git commit -m a"})
    assert v(e, "Bash", command="git commit -m other") == "allow"
    e.remember(T.get("Edit"), {"file_path": "a.py", "old_string": "a", "new_string": "b"})
    s = load_settings(tmp_path, home=tmp_path / "nohome")
    assert s.allow == ["Bash(git commit:*)"]          # Edit 只在本次對話有效，不寫檔
    # 重開：新的引擎從設定檔讀到規則
    e2 = eng(tmp_path, allow=s.allow)
    assert v(e2, "Bash", command="git commit --amend") == "allow"
    # rm 選 always 只記這一條、不寫檔
    e.remember(T.get("Bash"), {"command": "rm a.txt"})
    assert load_settings(tmp_path, home=tmp_path / "nohome").allow == ["Bash(git commit:*)"]
    assert v(e, "Bash", command="rm a.txt") == "allow" and v(e, "Bash", command="rm b.txt") == "ask"


def test_add_local_allow_keeps_other_keys_and_refuses_broken(tmp_path):
    p = tmp_path / ".agent/settings.local.json"
    p.parent.mkdir()
    p.write_text('{"hooks": {"x": 1}, "permissions": {"allow": ["Bash(make)"]}}', encoding="utf-8")
    assert add_local_allow(p, ["Bash(make)", "Bash(git add:*)"])
    import json
    data = json.loads(p.read_text(encoding="utf-8"))
    assert data["hooks"] == {"x": 1} and data["permissions"]["allow"] == ["Bash(make)", "Bash(git add:*)"]
    p.write_text("{broken", encoding="utf-8")
    assert not add_local_allow(p, ["Bash(x)"]) and p.read_text(encoding="utf-8") == "{broken"


def test_settings_with_utf8_bom(tmp_path):
    # PowerShell 5.1 的 Out-File -Encoding utf8 會寫 BOM
    (tmp_path / ".agent").mkdir()
    (tmp_path / ".agent/settings.json").write_bytes(b"\xef\xbb\xbf" + b'{"permissions": {"allow": ["Bash(make)"]}}')
    assert load_settings(tmp_path, home=tmp_path / "nohome").allow == ["Bash(make)"]
    assert add_local_allow(tmp_path / ".agent/settings.json", ["Bash(x)"])



def test_always_allowing_an_edit_covers_only_the_workspace(tmp_path):
    """「一律允許」修改檔案：只涵蓋工作資料夾。沒有範圍的 Edit 規則會讓工作資料夾外的檔案也不再詢問。"""
    e = eng(tmp_path)
    inside = {"file_path": "a.txt", "content": "x"}
    outside = {"file_path": str(tmp_path.parent / "elsewhere" / "x.txt"), "content": "x"}
    other_outside = {"file_path": str(tmp_path.parent / "other.txt"), "content": "x"}
    assert [str(r) for r in e.suggest_rules(T.get("Write"), inside)] == ["Edit(./**)"]
    assert e.suggest_rules(T.get("Write"), outside) == []          # 工作資料夾外：不提供一律允許
    e.remember(T.get("Write"), inside)
    assert v(e, "Write", file_path="sub/b.txt", content="x") == "allow"
    assert v(e, "Write", **outside) == "ask"
    assert e.remember(T.get("Write"), outside) == []                 # 硬要記也不記：每次都問
    assert v(e, "Write", **outside) == "ask" and v(e, "Write", **other_outside) == "ask"



@pytest.mark.parametrize("name", [".agent/settings.local.json", ".git/hooks/pre-commit", ".env", ".env.local",
                                  "AGENTS.md", "sub/AGENTS.md", "agent.md", "sub/.git/hooks/pre-commit",
                                  "sub/.agent/settings.local.json", "AGENTS.md:x", ".GIT/hooks/x",
                                  "AGENTS.md.", ".env ", ".git./hooks/x", ".git", "sub/.git"])
def test_always_allow_does_not_cover_giga_settings_git_or_env(tmp_path, name):
    """「一律允許」按鈕不涵蓋會改變 giga 行為或之後會執行的檔案：每次都問。設定檔裡管理者寫的 allow 規則仍有效。"""
    e = eng(tmp_path)
    e.remember(T.get("Write"), {"file_path": "a.txt", "content": "x"})
    assert v(e, "Write", file_path="report.txt", content="x") == "allow"
    assert v(e, "Write", file_path=name, content="x") == "ask"
    assert v(eng(tmp_path, allow=["Edit(./**)"]), "Write", file_path=name, content="x") == "allow"


def test_a_single_file_rule_is_not_made_from_a_glob_name(tmp_path):
    """工作資料夾外的檔名有 * ? [ ]：當成萬用字元會放行別的檔案，所以不記。"""
    e = eng(tmp_path)
    outside = tmp_path.parent / "out"
    assert e.remember(T.get("Write"), {"file_path": str(outside / "a*.txt"), "content": "x"}) == []
    assert v(e, "Write", file_path=str(outside / "abc.txt"), content="x") == "ask"


def test_no_always_when_the_source_workbook_is_outside(tmp_path):
    """來源檔在工作資料夾外：一律允許 Edit 也不會讓下一次不問，所以不提供。"""
    e = eng(tmp_path)
    args = {"source": str(tmp_path.parent / "x.xlsx"), "file_path": "out.xlsx", "cells": []}
    assert e.suggest_rules(T.get("UpdateSpreadsheet"), args) == []
    assert [str(r) for r in e.suggest_rules(T.get("UpdateSpreadsheet"), {**args, "source": "in.xlsx"})] == ["Edit(./**)"]



def test_protected_files_get_no_always_and_ask_in_accept_edits(tmp_path):
    e = eng(tmp_path)
    assert e.suggest_rules(T.get("Write"), {"file_path": ".git/hooks/pre-commit", "content": "x"}) == []
    accept = eng(tmp_path, mode="acceptEdits")
    assert v(accept, "Write", file_path="report.txt", content="x") == "allow"
    assert v(accept, "Write", file_path=".git/hooks/pre-commit", content="x") == "ask"
    assert v(accept, "Write", file_path="AGENTS.md", content="x") == "ask"



@pytest.mark.parametrize("name, protected", [
    (".agent/settings.local.json", True), (".agent/trust.json", True), (".agent/AGENTS.md", True),
    (".agent/skills/x/SKILL.md", True), ("sub/.agent/settings.json", True),
    (".agent/worktrees/task-1/src/app.py", False),   # worktree 任務的修改：一般檔案
    (".agent/worktrees/task-1/.git", True),           # worktree 的 gitlink
    (".agent/memory/notes.md", True), (".agent/team-memory/x.md", True),   # 會被載入提示
    (".agent/sessions/s.jsonl", True), (".agent/mailboxes/a.jsonl", True), (".agent/new-folder/x", True),
    (".agent/plans/s1.md", False),
])
def test_dot_agent_is_protected_except_worktrees_and_plans(tmp_path, name, protected):
    accept = eng(tmp_path, mode="acceptEdits")
    assert v(accept, "Write", file_path=name, content="x") == ("ask" if protected else "allow")



class _AllowAll:
    async def classify(self, tool, args, context):
        return "allow", "looks fine"


@pytest.mark.asyncio
async def test_auto_mode_never_hands_protected_files_to_the_classifier(tmp_path):
    """分類器是模型，會被提示注入說服：.git/hooks、AGENTS.md 這類檔案一定問使用者。"""
    e = eng(tmp_path, mode="auto")
    e.classifier = _AllowAll()
    ordinary = await e.check_async(T.get("Write"), {"file_path": "report.txt", "content": "x"})
    assert ordinary.verdict == "allow"
    for name in (".git/hooks/pre-commit", "AGENTS.md", ".agent/settings.json"):
        d = await e.check_async(T.get("Write"), {"file_path": name, "content": "x"})
        assert d.verdict == "ask" and d.reason == "修改 giga 設定、git 或 .env 這類檔案"
