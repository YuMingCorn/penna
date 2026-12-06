"""Windows 安裝、更新、移除程式（packaging/penna_installer.py）：在暫存資料夾跑，不碰 PATH 與登錄。

- 安裝把 latest.json 列的檔案裝進資料夾，核對 SHA-256，記下版本與更新來源；
- 更新只在來源版本較新時換檔；任何一個檔案雜湊不符就一個都不換；
- 移除只刪 penna 裝的檔案，資料夾沒有 install.json 就一個都不刪；~/.penna 只有給了 purge 才刪；
- 換檔換到一半失敗時，已換的檔案還原成舊版；看不懂的版本號直接報錯；
- PATH 的增減不重複、不分大小寫、保留其他項目。
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("penna_installer", ROOT / "packaging" / "penna_installer.py")
inst = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(inst)


def _release(folder: Path, version: str, files: dict[str, bytes], *, lie: str = "") -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    digests = {}
    for name, data in files.items():
        (folder / name).write_bytes(data)
        digests[name] = "0" * 64 if name == lie else hashlib.sha256(data).hexdigest()
    (folder / "latest.json").write_text(json.dumps({"version": version, "files": digests}), encoding="utf-8")
    return folder


def test_install_copies_the_listed_files_and_records_version_and_source(tmp_path):
    rel = _release(tmp_path / "r1", "0.0.1", {"penna.exe": b"v1", "update.exe": b"u"})
    target = tmp_path / "app"
    assert inst.install(rel, target, source=str(rel), registry=False) == "0.0.1"
    assert (target / "penna.exe").read_bytes() == b"v1" and (target / "update.exe").read_bytes() == b"u"
    assert inst.read_state(target) == {"version": "0.0.1", "source": str(rel), "files": ["penna.exe", "update.exe"]}


def test_update_replaces_files_only_when_the_source_is_newer(tmp_path):
    target = tmp_path / "app"
    inst.install(_release(tmp_path / "r1", "0.0.9", {"penna.exe": b"v9"}), target, source="", registry=False)
    same = _release(tmp_path / "r2", "0.0.9", {"penna.exe": b"other"})
    assert inst.update(target, str(same), registry=False) == "已是最新版 0.0.9"
    newer = _release(tmp_path / "r3", "0.0.10", {"penna.exe": b"v10"})        # 0.0.10 比 0.0.9 新
    assert inst.update(target, str(newer), check_only=True, registry=False) == "有新版：0.0.9 → 0.0.10"
    assert (target / "penna.exe").read_bytes() == b"v9"
    assert inst.update(target, str(newer), registry=False) == "已更新：0.0.9 → 0.0.10"
    assert (target / "penna.exe").read_bytes() == b"v10" and inst.read_state(target)["version"] == "0.0.10"


def test_a_bad_checksum_leaves_every_installed_file_unchanged(tmp_path):
    target = tmp_path / "app"
    inst.install(_release(tmp_path / "r1", "1.0.0", {"penna.exe": b"a", "update.exe": b"b"}), target,
                 source="", registry=False)
    bad = _release(tmp_path / "r2", "2.0.0", {"penna.exe": b"A", "update.exe": b"B"}, lie="update.exe")
    with pytest.raises(SystemExit, match="SHA-256"):
        inst.update(target, str(bad), registry=False)
    assert (target / "penna.exe").read_bytes() == b"a" and (target / "update.exe").read_bytes() == b"b"
    assert sorted(p.name for p in target.iterdir()) == ["install.json", "penna.exe", "update.exe"]


def test_uninstall_keeps_user_data_unless_purge_is_given(tmp_path):
    target, home = tmp_path / "app", tmp_path / ".penna"
    inst.install(_release(tmp_path / "r1", "1.0.0", {"penna.exe": b"a"}), target, source="", registry=False)
    (home / "projects").mkdir(parents=True)
    inst.uninstall(target, registry=False, purge=None)
    assert not target.exists() and home.is_dir()
    inst.install(_release(tmp_path / "r1", "1.0.0", {"penna.exe": b"a"}), target, source="", registry=False)
    inst.uninstall(target, registry=False, purge=home)
    assert not target.exists() and not home.exists()


def test_path_edits_are_idempotent_and_keep_other_entries(tmp_path):
    folder = tmp_path / "Programs" / "penna"
    start = r"C:\Windows;C:\Tools"
    added = inst.path_with(start, folder)
    assert added == start + ";" + str(folder)
    assert inst.path_with(added, folder) == added
    if sys.platform == "win32":
        assert inst.path_with(added.upper(), folder) == added.upper()       # Windows 路徑不分大小寫
    assert inst.path_without(added, folder) == start


def test_uninstall_deletes_only_what_penna_installed_and_refuses_other_folders(tmp_path):
    target = tmp_path / "app"
    inst.install(_release(tmp_path / "r1", "1.0.0", {"penna.exe": b"a"}), target, source="", registry=False)
    (target / "notes.txt").write_text("mine", encoding="utf-8")
    (target / "home" / "projects").mkdir(parents=True)                     # PENNA_HOME 放在安裝資料夾裡
    assert inst.uninstall(target, registry=False, purge=None) == []
    assert sorted(p.name for p in target.iterdir()) == ["home", "notes.txt"]
    with pytest.raises(SystemExit, match="install.json"):
        inst.uninstall(target, registry=False, purge=None)
    assert (target / "notes.txt").is_file()


def test_versions_must_be_plain_numbers():
    assert inst.version_key("0.0.10") > inst.version_key("0.0.9")
    with pytest.raises(SystemExit, match="版本號"):
        inst.version_key("1.0.1rc1")


def test_a_failed_swap_midway_restores_the_files_already_replaced(tmp_path, monkeypatch):
    target = tmp_path / "app"
    inst.install(_release(tmp_path / "r1", "1.0.0", {"penna.exe": b"a", "update.exe": b"b"}), target,
                 source="", registry=False)
    real, calls = inst.replace_file, []

    def flaky(new, dest):
        calls.append(dest.name)
        if dest.name == "update.exe":                                   # added.exe 與 penna.exe 已換好
            raise PermissionError("locked by antivirus")
        real(new, dest)

    monkeypatch.setattr(inst, "replace_file", flaky)
    newer = _release(tmp_path / "r2", "2.0.0", {"added.exe": b"N", "penna.exe": b"A", "update.exe": b"B"})
    with pytest.raises(SystemExit, match="已還原"):
        inst.update(target, str(newer), registry=False)
    assert (target / "penna.exe").read_bytes() == b"a" and (target / "update.exe").read_bytes() == b"b"
    assert not (target / "added.exe").exists()                         # 這次新加的檔也移走了
    assert inst.read_state(target)["version"] == "1.0.0"


def test_other_penna_on_path_finds_commands_skips_install_folder_handles_quotes_and_deduplicates(tmp_path):
    folder = tmp_path / "Programs" / "penna"
    folder.mkdir(parents=True)
    (folder / "penna.exe").write_bytes(b"installed")

    dir_a = tmp_path / "dir with space"
    dir_a.mkdir()
    (dir_a / "penna.exe").write_bytes(b"old-exe")
    (dir_a / "penna.cmd").write_bytes(b"old-cmd")

    dir_b = tmp_path / "other"
    dir_b.mkdir()
    (dir_b / "penna.cmd").write_bytes(b"other-cmd")

    empty_dir = tmp_path / "empty"
    empty_dir.mkdir()

    dup_a = str(dir_a).upper() if sys.platform == "win32" else str(dir_a)
    path_value = f' ; "{dir_a}" ; {folder} ; {dup_a} ; {empty_dir} ; {dir_b} '
    assert inst.other_penna_on_path(folder, path_value) == [
        dir_a / "penna.exe",
        dir_a / "penna.cmd",
        dir_b / "penna.cmd",
    ]


def test_path_with_before_inserts_or_promotes_folder_ahead_of_shadowing_entries(tmp_path):
    folder = tmp_path / "Programs" / "penna"
    shadow = tmp_path / ".local" / "bin"
    other = tmp_path / "Tools"

    inserted = inst.path_with(f"{other};{shadow}", folder, before=[shadow])
    assert inserted == f"{other};{folder};{shadow}"
    assert inst.path_with(inserted, folder, before=[shadow]) == inserted

    behind = f"{other};{shadow};{folder}"
    promoted = inst.path_with(behind, folder, before=[shadow])
    assert promoted == f"{other};{folder};{shadow}"
    assert inst.path_with(promoted, folder, before=[shadow]) == promoted

    earlier_shadow = tmp_path / "old"
    multi = f"{earlier_shadow};{other};{shadow};{folder}"
    assert inst.path_with(multi, folder, before=[shadow, earlier_shadow]) == (
        f"{folder};{earlier_shadow};{other};{shadow}"
    )


def test_shadowing_warning_reports_conflicting_paths_and_uv_uninstall_hint(tmp_path):
    folder = tmp_path / "Programs" / "penna"
    folder.mkdir(parents=True)
    (folder / "penna.exe").write_bytes(b"new")

    assert inst.shadowing_warning(folder, f"{folder};{tmp_path / 'empty'}") == ""

    uv_bin = tmp_path / "user" / ".local" / "bin"
    uv_bin.mkdir(parents=True)
    uv_exe = uv_bin / "penna.exe"
    uv_exe.write_bytes(b"old")
    warning = inst.shadowing_warning(folder, f"{uv_bin};{folder}")
    assert str(uv_exe) in warning
    assert "uv tool uninstall penna" in warning

    other_bin = tmp_path / "custom"
    other_bin.mkdir()
    other_cmd = other_bin / "penna.cmd"
    other_cmd.write_bytes(b"old")
    generic_warning = inst.shadowing_warning(folder, f"{other_bin};{folder}")
    assert str(other_cmd) in generic_warning
    assert "uv tool uninstall penna" not in generic_warning
