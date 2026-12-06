"""Windows 安裝、更新、移除程式（packaging/penna_installer.py）：在暫存資料夾跑，不碰 PATH 與登錄。

- 安裝把 latest.json 列的檔案裝進資料夾，核對 SHA-256，記下版本與更新來源；
- 更新只在來源版本較新時換檔；任何一個檔案雜湊不符就一個都不換；
- 移除刪掉安裝資料夾裡的檔案；~/.penna 只有給了 purge 才刪；
- PATH 的增減不重複、不分大小寫、保留其他項目。
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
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
    assert inst.read_state(target) == {"version": "0.0.1", "source": str(rel)}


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
    assert inst.path_with(added.upper(), folder) == added.upper()           # Windows 路徑不分大小寫
    assert inst.path_without(added, folder) == start
