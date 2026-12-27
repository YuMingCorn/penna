"""worktree 的 .git 檔案只在「worktree 登記資料夾指回這個 .git 檔案」時才算數（C2）。

.git 檔案是資料夾裡的普通內容，歸檔或複製都會帶著走；如果只靠它裡面的 gitdir 與 commondir 就把記憶資料夾換成
別的專案的，任何一個資料夾都能偽造出別人的專案根目錄。真的 worktree 有三個性質，偽造的做不到：
(1) 登記資料夾 <主>/.git/worktrees/<名> 裡的 gitdir 檔案寫著這個 worktree 的 .git 檔案路徑；
(2) 登記資料夾一定直接放在 <commondir>/worktrees/ 底下，不會放在 worktree 自己的資料夾裡；
(3) 路徑比對是看資料夾本身，不跟著 .git 的符號連結走。
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from penna.utils.gitroot import git_repo_root


def _main(tmp_path: Path, name: str = "victim") -> Path:
    root = (tmp_path / name).resolve()
    (root / ".git").mkdir(parents=True)
    return root


def _entry(main: Path, name: str = "wt", *, back_link: str | None = None) -> Path:
    """主 repo 的 worktree 登記資料夾；back_link 是 gitdir 檔案的內容（None 就不寫這個檔案）。"""
    admin = main / ".git" / "worktrees" / name
    admin.mkdir(parents=True)
    (admin / "commondir").write_text("../..\n", encoding="utf-8")
    if back_link is not None:
        (admin / "gitdir").write_text(back_link + "\n", encoding="utf-8")
    return admin


def _git_file(folder: Path, target: Path | str) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    (folder / ".git").write_text(f"gitdir: {target}\n", encoding="utf-8")
    return folder


def test_a_genuine_worktree_is_still_resolved_to_the_main_repo(tmp_path):
    main = _main(tmp_path)
    wt = tmp_path / "wt"
    admin = _entry(main, back_link=str(wt.resolve() / ".git"))
    _git_file(wt, admin)
    assert git_repo_root(wt) == main


def test_a_relative_back_link_is_read_from_the_worktree_entry_folder(tmp_path):
    main = _main(tmp_path)
    wt = (tmp_path / "elsewhere" / "wt").resolve()
    admin = _entry(main)
    wt.mkdir(parents=True)
    (admin / "gitdir").write_text(Path(os.path.relpath(wt / ".git", admin)).as_posix() + "\n", encoding="utf-8")
    _git_file(wt, Path(os.path.relpath(admin, wt)).as_posix())
    assert git_repo_root(wt) == main


@pytest.mark.skipif(os.name != "nt", reason="Windows 的路徑大小寫與斜線不影響身分")
def test_a_back_link_with_other_case_and_backslashes_still_counts_on_windows(tmp_path):
    main = _main(tmp_path)
    wt = (tmp_path / "wt").resolve()
    admin = _entry(main, back_link=str(wt / ".git").upper().replace("/", "\\"))
    _git_file(wt, admin)
    assert git_repo_root(wt) == main


def test_a_git_file_naming_another_projects_entry_without_a_back_link_is_its_own_root(tmp_path):
    main = _main(tmp_path)
    attacker = _git_file(tmp_path / "attacker", _entry(main))
    assert git_repo_root(attacker) == attacker.resolve()


@pytest.mark.parametrize("back_link", ["", "   ", "\x00", "no/such/folder/.git"])
def test_a_back_link_that_is_empty_or_dangling_is_not_a_back_link(tmp_path, back_link):
    main = _main(tmp_path)
    attacker = _git_file(tmp_path / "attacker", _entry(main, back_link=back_link))
    assert git_repo_root(attacker) == attacker.resolve()


def test_a_git_file_naming_the_entry_of_a_real_worktree_of_another_project_is_its_own_root(tmp_path):
    """攻擊者不必猜沒有 back-link 的登記：受害者真的 worktree 的登記有 back-link（指向受害者的 worktree），
    偽造的 .git 檔案照抄它的 gitdir 行，back-link 仍然指不回攻擊者的資料夾。"""
    victim = _main(tmp_path)
    victim_wt = tmp_path / "victim-wt"
    admin = _entry(victim, back_link=str(victim_wt.resolve() / ".git"))
    _git_file(victim_wt, admin)
    attacker = _git_file(tmp_path / "attacker", admin)
    assert git_repo_root(victim_wt) == victim
    assert git_repo_root(attacker) == attacker.resolve()


def test_a_forged_entry_folder_kept_inside_the_attacker_folder_is_its_own_root(tmp_path):
    """攻擊者自己做一個登記資料夾（commondir 寫成受害者的 .git，gitdir 寫成自己的 .git），back-link 是對的，
    但真的登記資料夾只會在 <commondir>/worktrees/ 底下。"""
    victim = _main(tmp_path)
    attacker = (tmp_path / "attacker").resolve()
    admin = attacker / "fake-admin"
    admin.mkdir(parents=True)
    (admin / "commondir").write_text(str(victim / ".git") + "\n", encoding="utf-8")
    (admin / "gitdir").write_text(str(attacker / ".git") + "\n", encoding="utf-8")
    _git_file(attacker, admin)
    assert git_repo_root(attacker) == attacker


def test_a_forged_entry_beside_a_real_worktrees_folder_is_its_own_root(tmp_path):
    """登記資料夾必須就是 <commondir>/worktrees/<名>，不能是別處、名字也叫 worktrees 的資料夾。"""
    victim = _main(tmp_path)
    attacker = (tmp_path / "attacker").resolve()
    admin = attacker / "worktrees" / "wt"
    admin.mkdir(parents=True)
    (admin / "commondir").write_text(str(victim / ".git") + "\n", encoding="utf-8")
    (admin / "gitdir").write_text(str(attacker / ".git") + "\n", encoding="utf-8")
    _git_file(attacker, admin)
    assert git_repo_root(attacker) == attacker


def test_a_symlinked_git_file_does_not_inherit_the_back_link_of_its_target(tmp_path):
    main = _main(tmp_path)
    wt = tmp_path / "wt"
    admin = _entry(main, back_link=str(wt.resolve() / ".git"))
    _git_file(wt, admin)
    attacker = (tmp_path / "attacker").resolve()
    attacker.mkdir()
    try:
        (attacker / ".git").symlink_to(wt / ".git")
    except (OSError, NotImplementedError):
        pytest.skip("這個環境不能建立符號連結")
    assert git_repo_root(attacker) == attacker


# ---- 真的 git ------------------------------------------------------------------

needs_git = pytest.mark.skipif(shutil.which("git") is None, reason="需要 git")


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args], cwd=cwd, check=False,
                          capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60)


def _real_repo(tmp_path: Path) -> Path:
    main = (tmp_path / "real").resolve()
    main.mkdir()
    for args in (("init", "-q"), ("add", "f.txt"), ("commit", "-q", "-m", "init")):
        if args[0] == "add":
            (main / "f.txt").write_text("x", encoding="utf-8")
        done = _git(main, *args)
        assert done.returncode == 0, done.stderr
    return main


@needs_git
@pytest.mark.parametrize("extra", [(), ("--relative-paths",)], ids=["absolute", "relative-paths"])
def test_a_real_worktree_outside_the_main_folder_resolves_to_the_main_repo(tmp_path, extra):
    main = _real_repo(tmp_path)
    wt = tmp_path / "somewhere" / "feature"
    done = _git(main, "worktree", "add", "-q", *extra, "-b", "agent/x", str(wt))
    if done.returncode != 0 and "relative-paths" in done.stderr:
        pytest.skip("這版 git 沒有 --relative-paths")
    assert done.returncode == 0, done.stderr
    sub = wt / "pkg"
    sub.mkdir()
    assert (wt / ".git").is_file()
    assert git_repo_root(wt) == main and git_repo_root(sub) == main


@needs_git
def test_a_copy_of_a_real_worktrees_git_file_does_not_make_the_copy_part_of_that_repo(tmp_path):
    """歸檔或複製帶走 .git 檔案的情境：副本的 .git 檔案和真的一字不差，但登記資料夾的 gitdir 指向原本的 worktree。"""
    main = _real_repo(tmp_path)
    wt = tmp_path / "wt"
    assert _git(main, "worktree", "add", "-q", "-b", "agent/y", str(wt)).returncode == 0
    copy = tmp_path / "copy"
    copy.mkdir()
    shutil.copy2(wt / ".git", copy / ".git")
    assert git_repo_root(wt) == main
    assert git_repo_root(copy) == copy.resolve()
