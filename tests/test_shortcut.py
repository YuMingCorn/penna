"""penna web --shortcut：桌面捷徑用正確的資料夾開啟 penna web，啟動失敗時視窗停住。"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from penna.cli import shortcut
from penna.cli.shortcut import ShortcutError, create_shortcut, shortcut_command, shortcut_name

windows = pytest.mark.skipif(os.name != "nt", reason="桌面捷徑只支援 Windows")


def test_command_quotes_paths_and_pauses_on_failure(tmp_path):
    target, args = shortcut_command(Path(r"D:\共用 資料\月結"), python=r"C:\Program Files\penna\python.exe")
    assert target.lower().endswith(r"system32\cmd.exe")
    assert args == r'/c ""C:\Program Files\penna\python.exe" -m penna web --workdir "D:\共用 資料\月結" || pause"'
    with pytest.raises(ShortcutError, match="%"):
        shortcut_command(Path(r"D:\100%"))


def test_frozen_exe_runs_itself_without_dash_m(monkeypatch):
    """PyInstaller 打包的 penna.exe 就是 penna：捷徑直接執行它，不能加 -m penna。"""
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", r"C:\Program Files\penna\penna.exe")
    _, args = shortcut_command(Path(r"D:\月結"))
    assert args == r'/c ""C:\Program Files\penna\penna.exe" web --workdir "D:\月結" || pause"'


@pytest.mark.parametrize("folder, name", [
    (Path(r"D:\月結"), "penna（月結）.lnk"), (Path("D:/"), "penna（D）.lnk"),
])
def test_names_are_valid_file_names(folder, name):
    assert shortcut_name(folder) == name


@windows
def test_a_real_shortcut_opens_penna_web_on_the_folder(tmp_path):
    work = tmp_path / "共用 資料"
    work.mkdir()
    lnk = create_shortcut(work, folder=tmp_path)
    assert lnk == tmp_path / "penna（共用 資料）.lnk" and lnk.is_file()
    read = ("$s=(New-Object -ComObject WScript.Shell).CreateShortcut($env:LNK); [Console]::OutputEncoding=[Text.Encoding]::UTF8; "
            "$s.TargetPath; $s.Arguments; $s.WorkingDirectory")
    out = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", read], capture_output=True,
                         env=dict(os.environ, LNK=str(lnk)), stdin=subprocess.DEVNULL).stdout.decode("utf-8")
    target, args, cwd = out.strip().splitlines()
    assert target.lower().endswith("cmd.exe") and cwd == str(work)
    assert args == f'/c ""{sys.executable}" -m penna web --workdir "{work}" || pause"'


@windows
def test_powershell_failure_is_reported(tmp_path):
    def failing(cmd, **kw):
        return SimpleNamespace(returncode=1, stdout=b"", stderr="存取被拒。".encode("utf-8"))
    with pytest.raises(ShortcutError, match="存取被拒"):
        create_shortcut(tmp_path, run=failing)


def test_other_systems_are_told_it_is_windows_only(tmp_path, monkeypatch):
    monkeypatch.setattr(shortcut.os, "name", "posix")
    with pytest.raises(ShortcutError, match="Windows"):
        create_shortcut(tmp_path)


def test_cli_creates_the_shortcut_after_the_trust_check(tmp_path, monkeypatch, capsys):
    from penna.cli.app import main

    made = []
    monkeypatch.setattr("penna.cli.shortcut.create_shortcut", lambda w: made.append(w) or tmp_path / "x.lnk")
    monkeypatch.setenv("AGENT_TRUST", "1")
    with pytest.raises(SystemExit) as stop:
        main(["--web", "--shortcut", "--workdir", str(tmp_path)])
    assert stop.value.code == 0
    assert made == [tmp_path.resolve()] and "已在桌面建立捷徑" in capsys.readouterr().out
    from penna.permission.trust import TrustStore
    assert TrustStore.load().is_trusted(tmp_path)   # 從捷徑開啟時不會再問
    with pytest.raises(SystemExit, match="penna web"):
        main(["--shortcut", "--workdir", str(tmp_path)])


def test_a_drive_root_keeps_its_closing_quote():
    _, args = shortcut_command(Path("D:\\"), python=r"C:\py\python.exe")
    assert args == r'/c ""C:\py\python.exe" -m penna web --workdir "D:\." || pause"'


@windows
def test_same_named_folders_get_separate_shortcuts(tmp_path):
    a, b = tmp_path / "finance" / "Reports", tmp_path / "admin" / "Reports"
    a.mkdir(parents=True)
    b.mkdir(parents=True)
    first = create_shortcut(a, folder=tmp_path)
    again = create_shortcut(a, folder=tmp_path)
    second = create_shortcut(b, folder=tmp_path)
    assert first == again == tmp_path / "penna（Reports）.lnk"
    assert second == tmp_path / "penna（Reports - admin）.lnk"
    c = tmp_path / "other" / "admin" / "Reports"
    c.mkdir(parents=True)
    third = create_shortcut(c, folder=tmp_path)   # 上一層也同名：加上 (3)，不改掉 admin 的捷徑
    assert third == tmp_path / "penna（Reports - admin） (3).lnk"
    assert create_shortcut(b, folder=tmp_path) == second
