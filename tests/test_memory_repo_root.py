"""專案以 git repo 根目錄為準，不是工作目錄：從 repo 的子資料夾啟動，看到的是 repo 根目錄的記憶資料夾；
git worktree（.git 是檔案）共用主 repo 的記憶；完全沒有 .git 時退回工作目錄。walk up 找第一個有 .git 的祖先，
純檔案系統判斷、不跑 git。"""

from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from penna.context.memory import resolve_stores
from penna.context.project import ProjectContext, guard_root
from penna.utils.gitroot import git_repo_root
from penna.tools import default_tools
from .agent_factory import scoped_engine
from .memory_helpers import write_md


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
    wt = _linked_worktree(main, main / ".penna" / "worktrees" / "task-7", relative=relative)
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
    wt = main / ".penna" / "worktrees" / "task-1"
    git("worktree", "add", "-q", "-b", "agent/task-1", str(wt))
    assert (wt / ".git").is_file()
    assert git_repo_root(wt) == main.resolve()


# ---- 記憶資料夾跟著 repo 根 --------------------------------------------------

def _dir(workdir: Path, tmp_path: Path) -> Path:
    return resolve_stores(workdir, config_dir=tmp_path / "cfg")[0].root


def test_the_memory_dir_is_one_per_repo_whatever_subfolder_penna_starts_in(tmp_path):
    root = _repo(tmp_path)
    sub = root / "service" / "api"
    sub.mkdir(parents=True)
    assert _dir(sub, tmp_path) == _dir(root, tmp_path)
    assert _dir(root, tmp_path).parent.parent == tmp_path / "cfg" / "projects"
    assert _dir(root, tmp_path).name == "memory" and not (root / ".penna").exists()      # 記憶不放在 repo 裡


def test_different_repos_get_different_memory_dirs(tmp_path):
    assert _dir(_repo(tmp_path, "a"), tmp_path) != _dir(_repo(tmp_path, "b"), tmp_path)


def test_a_git_file_worktree_shares_the_main_repo_memory(tmp_path):
    main, home = _repo(tmp_path, "main"), tmp_path / "home"
    write_md(resolve_stores(main, config_dir=tmp_path / "cfg")[0].root / "feedback_shared.md", name="shared",
             description="the project uses uv", type="feedback")
    wt = _linked_worktree(main, main / ".penna" / "worktrees" / "task-3", relative=True)
    assert _dir(wt, tmp_path) == _dir(main, tmp_path)
    sub = wt / "pkg"
    sub.mkdir()
    assert _dir(sub, tmp_path) == _dir(main, tmp_path)
    assert [h.rel for h in resolve_stores(sub, config_dir=tmp_path / "cfg")[0].headers()] == ["feedback_shared.md"]
    assert not (wt / ".penna" / "memory").exists()                           # worktree 自己沒有另一份


def test_without_git_the_workdir_names_the_memory_dir(tmp_path):
    work = tmp_path / "plain"
    work.mkdir()
    assert _dir(work, tmp_path) == _dir(work / ".", tmp_path)
    assert _dir(work, tmp_path) != _dir(tmp_path, tmp_path)


def test_project_context_loads_the_layout_of_the_repo_root_from_a_subfolder(tmp_path, monkeypatch):
    monkeypatch.setenv("PENNA_HOME", str(tmp_path / "cfg"))
    root, home = _repo(tmp_path), tmp_path / "home"
    sub = root / "service"
    sub.mkdir()
    write_md(resolve_stores(root)[0].root / "project_deploy.md", name="deploy", description="run make deploy", type="project")
    ctx = ProjectContext.load(sub, home)
    assert [h.rel for h in ctx.memories] == ["project_deploy.md"] and ctx.memory_stores[0].root == resolve_stores(root)[0].root


def test_guard_root_is_the_repo_root_except_at_the_workdir_or_the_home_folder(tmp_path):
    root = _repo(tmp_path)
    sub = root / "service"
    sub.mkdir()
    assert guard_root(sub, tmp_path / "home") == root.resolve()
    assert guard_root(root, tmp_path / "home") == root
    home = _repo(tmp_path, "home")      # 家目錄本身是 git repo（dotfiles）：不能整個家目錄都當受保護範圍
    work = home / "projects" / "app"
    work.mkdir(parents=True)
    assert guard_root(work, home) == work


# ---- 權限：repo 根目錄的 .penna/ 在工作資料夾之外 ---------------------------------

class _AllowingClassifier:
    async def classify(self, tool, args, context):
        return "allow", "looks fine"


def test_repo_root_penna_files_stay_protected_from_a_subfolder(tmp_path):
    """記憶改放 repo 根之後，從子資料夾啟動時根目錄的 .penna/ 落在工作資料夾外。它仍是 penna 會讀回來的設定與記憶，
    所以和在工作資料夾裡時一樣受保護（P5）：auto 模式不交給分類器、每次都問。根目錄的一般檔案照舊交給分類器。"""
    root = _repo(tmp_path)
    sub = root / "service"
    sub.mkdir()
    write = default_tools().get("Write")
    engine = scoped_engine(sub, "auto")
    engine.engine.classifier = _AllowingClassifier()

    def decide(rel: str):
        return asyncio.run(engine.check_async(write, {"file_path": str(root / rel), "content": "x"}))

    for rel in (".penna/memory/x.md", ".penna/memory/MEMORY.md", ".penna/settings.json", ".git/hooks/pre-commit"):
        assert decide(rel).verdict == "ask", rel
    assert decide("README.txt").verdict == "allow"
