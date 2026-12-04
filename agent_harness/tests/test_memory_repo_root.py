"""專案記憶（project 與 team 兩層）以 git repo 根目錄為準，不是工作目錄：
從 repo 的子資料夾啟動，看到的是 repo 根目錄的記憶；git worktree（.git 是檔案）共用主 repo 的記憶；
完全沒有 .git 時退回工作目錄。walk up 找第一個有 .git 的祖先，純檔案系統判斷、不跑 git。"""

from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from agent_harness.context.memory import memory_dirs, scan_memories
from agent_harness.context.project import ProjectContext, git_repo_root
from agent_harness.permission.engine import PermissionEngine
from agent_harness.tools import ToolContext, default_tools
from agent_harness.tools.bash import JobManager
from agent_harness.tools.project import project_tools


def _memory(root: Path, slug: str, body: str = "body") -> Path:
    d = root / ".agent" / "memory"
    d.mkdir(parents=True, exist_ok=True)
    path = d / f"{slug}.md"
    path.write_text(f"---\nname: {slug}\ndescription: about {slug}\n---\n\n{body}\n", encoding="utf-8")
    with (d / "MEMORY.md").open("a", encoding="utf-8") as f:
        f.write(f"- [{slug}]({slug}.md) — about {slug}\n")
    return path


def _repo(tmp_path: Path, name: str = "repo") -> Path:
    root = tmp_path / name
    (root / ".git").mkdir(parents=True)
    return root


def _linked_worktree(main: Path, where: Path, *, relative: bool, name: str = "wt1") -> Path:
    """手工做出 git worktree 的目錄結構：<main>/.git/worktrees/<name>/{commondir,gitdir}，worktree 根目錄有 .git 檔案。"""
    admin = main / ".git" / "worktrees" / name
    admin.mkdir(parents=True)
    (admin / "commondir").write_text("../..\n", encoding="utf-8")
    where.mkdir(parents=True)
    (admin / "gitdir").write_text(f"{(where / '.git').as_posix()}\n", encoding="utf-8")
    target = Path(os.path.relpath(admin, where)).as_posix() if relative else admin.as_posix()
    (where / ".git").write_text(f"gitdir: {target}\n", encoding="utf-8")
    return where


# ---- 找 repo 根目錄 ---------------------------------------------------------

def test_git_directory_ancestor_is_the_root_from_any_subfolder(tmp_path):
    root = _repo(tmp_path)
    deep = root / "src" / "pkg" / "inner"
    deep.mkdir(parents=True)
    assert git_repo_root(root) == root.resolve()
    assert git_repo_root(deep) == root.resolve()


def test_no_git_anywhere_falls_back_to_the_workdir(tmp_path):
    work = tmp_path / "plain" / "sub"
    work.mkdir(parents=True)
    assert git_repo_root(work) == work.resolve()


def test_the_nearest_git_wins_for_nested_repos(tmp_path):
    outer = _repo(tmp_path, "outer")
    inner = outer / "vendor" / "lib"
    (inner / ".git").mkdir(parents=True)
    (inner / "src").mkdir()
    assert git_repo_root(inner) == inner.resolve() and git_repo_root(inner / "src") == inner.resolve()


@pytest.mark.parametrize("relative", [True, False])
def test_a_git_file_worktree_resolves_to_the_main_repo_root(tmp_path, relative):
    main = _repo(tmp_path, "main")
    wt = _linked_worktree(main, main / ".agent" / "worktrees" / "task-7", relative=relative)
    sub = wt / "src"
    sub.mkdir()
    assert git_repo_root(wt) == main.resolve()
    assert git_repo_root(sub) == main.resolve()


def test_a_worktree_outside_the_main_repo_folder_also_resolves_to_main(tmp_path):
    main = _repo(tmp_path, "main")
    wt = _linked_worktree(main, tmp_path / "elsewhere" / "feature", relative=False)
    assert git_repo_root(wt) == main.resolve()


def test_a_git_file_without_commondir_is_its_own_root_like_a_submodule(tmp_path):
    outer = _repo(tmp_path, "outer")
    sub = outer / "libs" / "sub"
    sub.mkdir(parents=True)
    modules = outer / ".git" / "modules" / "sub"
    modules.mkdir(parents=True)
    (sub / ".git").write_text("gitdir: ../../.git/modules/sub\n", encoding="utf-8")
    (sub / "x").mkdir()
    assert git_repo_root(sub) == sub.resolve() and git_repo_root(sub / "x") == sub.resolve()


def test_a_commondir_that_is_not_a_dot_git_folder_keeps_the_worktree_as_root(tmp_path):
    """主 repo 是 bare repo（沒有工作目錄可放記憶）：那個 worktree 自己就是根。"""
    bare = tmp_path / "project.git"
    admin = bare / "worktrees" / "w"
    admin.mkdir(parents=True)
    (admin / "commondir").write_text("../..\n", encoding="utf-8")
    wt = tmp_path / "checkout"
    wt.mkdir()
    (wt / ".git").write_text(f"gitdir: {admin.as_posix()}\n", encoding="utf-8")
    assert git_repo_root(wt) == wt.resolve()


@pytest.mark.parametrize("content", ["", "garbage", "gitdir: ", "gitdir: ../no/such/place\n", "\x00\x01"])
def test_an_unreadable_or_dangling_git_file_keeps_that_folder_as_root(tmp_path, content):
    wt = tmp_path / "broken"
    wt.mkdir()
    (wt / ".git").write_text(content, encoding="utf-8")
    assert git_repo_root(wt) == wt.resolve()


@pytest.mark.skipif(shutil.which("git") is None, reason="需要 git")
def test_a_real_git_worktree_shares_the_main_repo_root(tmp_path):
    main = tmp_path / "real"
    main.mkdir()

    def git(*args: str, cwd: Path = main) -> None:
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args], cwd=cwd, check=True,
                       capture_output=True, timeout=60)

    git("init", "-q")
    (main / "f.txt").write_text("x", encoding="utf-8")
    git("add", "f.txt")
    git("commit", "-q", "-m", "init")
    wt = main / ".agent" / "worktrees" / "task-1"
    git("worktree", "add", "-q", "-b", "agent/task-1", str(wt))
    assert (wt / ".git").is_file()
    assert git_repo_root(wt) == main.resolve()


# ---- 記憶目錄 ---------------------------------------------------------------

def test_memory_dirs_use_the_repo_root_for_project_and_team(tmp_path, monkeypatch):
    monkeypatch.delenv("AGENT_TEAM_MEMORY_DIR", raising=False)
    root, home = _repo(tmp_path), tmp_path / "home"
    sub = root / "service" / "api"
    sub.mkdir(parents=True)
    dirs = memory_dirs(sub, home)
    assert dirs["user"] == home / ".agent" / "memory"
    assert dirs["project"] == root.resolve() / ".agent" / "memory"
    assert dirs["team"] == root.resolve() / ".agent" / "team-memory"
    monkeypatch.setenv("AGENT_TEAM_MEMORY_DIR", str(tmp_path / "shared"))
    assert memory_dirs(sub, home)["team"] == tmp_path / "shared"      # 明確指定的團隊目錄照舊最優先
    assert memory_dirs(sub, home, team_dir=tmp_path / "explicit")["team"] == tmp_path / "explicit"


def test_without_git_memory_dirs_stay_under_the_workdir(tmp_path, monkeypatch):
    monkeypatch.delenv("AGENT_TEAM_MEMORY_DIR", raising=False)
    work = tmp_path / "plain"
    work.mkdir()
    dirs = memory_dirs(work, tmp_path / "home")
    assert dirs["project"] == work / ".agent" / "memory" and dirs["team"] == work / ".agent" / "team-memory"


def test_a_repo_at_the_home_folder_does_not_turn_project_memory_into_user_memory(tmp_path, monkeypatch):
    """家目錄本身是 git repo（dotfiles）時，專案層會和使用者層同一個資料夾：這時退回工作目錄。"""
    monkeypatch.delenv("AGENT_TEAM_MEMORY_DIR", raising=False)
    home = _repo(tmp_path, "home")
    work = home / "projects" / "app"
    work.mkdir(parents=True)
    dirs = memory_dirs(work, home)
    assert dirs["user"] == home / ".agent" / "memory"
    assert dirs["project"] == work.resolve() / ".agent" / "memory" and dirs["project"] != dirs["user"]


def test_a_session_started_in_a_subfolder_finds_memories_saved_at_the_repo_root(tmp_path):
    root, home = _repo(tmp_path), tmp_path / "home"
    _memory(root, "deploy", "run make deploy")
    sub = root / "service" / "api"
    sub.mkdir(parents=True)
    ctx = ProjectContext.load(sub, home)
    assert [(e.scope, e.slug) for e in ctx.memories] == [("project", "deploy")]
    assert [e.slug for e in scan_memories(sub, home)] == ["deploy"]
    index = ctx.prompt_sections()
    assert "[deploy](deploy.md)" in index and f'dir="{root.resolve() / ".agent" / "memory"}"' in index


def test_the_memory_tool_in_a_subfolder_writes_to_the_repo_root_and_the_root_session_sees_it(tmp_path):
    root, home = _repo(tmp_path), tmp_path / "home"
    sub = root / "service" / "api"
    sub.mkdir(parents=True)
    project = ProjectContext.load(sub, home)
    memory = next(t for t in project_tools(project) if t.name == "Memory")
    out = asyncio.run(memory.run({"command": "write", "name": "from-sub", "description": "saved in a subfolder",
                                  "content": "hello"}, ToolContext(sub, "lead", JobManager())))
    assert out.content.startswith("Saved project memory from-sub") and not out.is_error
    saved = root / ".agent" / "memory" / "from-sub.md"
    assert saved.is_file() and not (sub / ".agent").exists()
    assert [e.slug for e in ProjectContext.load(root, home).memories] == ["from-sub"]       # 在根目錄啟動也看得到
    read = asyncio.run(memory.run({"command": "read", "name": "from-sub"}, ToolContext(sub, "lead", JobManager())))
    assert "hello" in read.content


def test_a_git_file_worktree_shares_the_main_repo_memory(tmp_path):
    main, home = _repo(tmp_path, "main"), tmp_path / "home"
    _memory(main, "shared-fact", "the project uses uv")
    wt = _linked_worktree(main, main / ".agent" / "worktrees" / "task-3", relative=True)
    in_wt = ProjectContext.load(wt, home)
    assert [e.slug for e in in_wt.memories] == ["shared-fact"]
    assert in_wt.memory_dirs["project"] == main.resolve() / ".agent" / "memory"
    sub = wt / "pkg"
    sub.mkdir()
    assert [e.slug for e in ProjectContext.load(sub, home).memories] == ["shared-fact"]
    assert not (wt / ".agent" / "memory").exists()                           # worktree 自己沒有另一份


def test_without_git_the_workdir_memory_is_used_as_before(tmp_path):
    work, home = tmp_path / "plain", tmp_path / "home"
    _memory(work, "local-fact")
    assert [e.slug for e in ProjectContext.load(work, home).memories] == ["local-fact"]


def test_the_root_is_resolved_once_per_load_not_per_prompt(tmp_path, monkeypatch):
    import agent_harness.context.project as project_module

    root, home = _repo(tmp_path), tmp_path / "home"
    _memory(root, "deploy")
    ctx = ProjectContext.load(root, home)
    calls: list[Path] = []
    real = project_module.git_repo_root
    monkeypatch.setattr(project_module, "git_repo_root", lambda p: calls.append(p) or real(p))
    for _ in range(5):
        ctx.prompt_sections()
        _ = ctx.memory_dirs
    assert calls == []


# ---- 權限：根目錄的記憶在工作資料夾之外 -------------------------------------------

def test_permission_asks_for_direct_file_access_to_root_memory_from_a_subfolder(tmp_path):
    """Edit／Write／Read 直接碰 repo 根目錄的記憶檔，從子資料夾看是工作區之外：每種模式都問（acceptEdits 也是）。
    Memory 工具不看路徑（kind other）：讀取直接放行，寫入沒有規則就問。"""
    root = _repo(tmp_path)
    sub = root / "service"
    sub.mkdir()
    tools = default_tools()
    target = str(root / ".agent" / "memory" / "x.md")
    for mode in ("default", "acceptEdits"):
        engine = PermissionEngine(sub, mode=mode)
        write = engine.check(tools.get("Write"), {"file_path": target, "content": "x"})
        assert write.verdict == "ask" and write.reason == "修改工作區之外的檔案", mode
    read = PermissionEngine(sub, mode="default").check(tools.get("Read"), {"file_path": target})
    assert read.verdict == "ask" and read.reason == "讀取工作區之外的路徑"
    project = ProjectContext.load(sub, tmp_path / "home")
    memory = next(t for t in project_tools(project) if t.name == "Memory")
    engine = PermissionEngine(sub, mode="default")
    assert engine.check(memory, {"command": "read", "name": "x"}).verdict == "allow"
    assert engine.check(memory, {"command": "write", "name": "x", "description": "d", "content": "c"}).verdict == "ask"



class _AllowingClassifier:
    async def classify(self, tool, args, context):
        return "allow", "looks fine"


def test_repo_root_giga_files_stay_protected_from_a_subfolder(tmp_path):
    """記憶改放 repo 根之後，從子資料夾啟動時根目錄的 .agent/ 落在工作資料夾外。它仍是 giga 會讀回來的設定與記憶，
    所以和在工作資料夾裡時一樣受保護（P5）：auto 模式不交給分類器、每次都問。根目錄的一般檔案照舊交給分類器。"""
    root = _repo(tmp_path)
    sub = root / "service"
    sub.mkdir()
    write = default_tools().get("Write")
    engine = PermissionEngine(sub, mode="auto")
    engine.classifier = _AllowingClassifier()

    def decide(rel: str):
        return asyncio.run(engine.check_async(write, {"file_path": str(root / rel), "content": "x"}))

    for rel in (".agent/memory/x.md", ".agent/memory/MEMORY.md", ".agent/settings.json", ".git/hooks/pre-commit"):
        assert decide(rel).verdict == "ask", rel
    assert decide("README.txt").verdict == "allow"
