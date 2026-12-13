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


def test_uninstall_keeps_user_data_unless_purge_is_given(tmp_path):
    target, home = tmp_path / "app", tmp_path / ".penna"
    inst.install(_release(tmp_path / "r1", "1.0.0", {"penna.exe": b"a"}), target, source="", registry=False)
    (home / "projects").mkdir(parents=True)
    inst.uninstall(target, registry=False, purge=None)
    assert not target.exists() and home.is_dir()
    inst.install(_release(tmp_path / "r1", "1.0.0", {"penna.exe": b"a"}), target, source="", registry=False)
    inst.uninstall(target, registry=False, purge=home)
    assert not target.exists() and not home.exists()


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


def test_an_uninstall_blocked_by_a_running_penna_can_be_run_again(tmp_path, monkeypatch):
    target = tmp_path / "app"
    inst.install(_release(tmp_path / "r1", "1.0.0", {"penna.exe": b"a"}), target, source="", registry=False)
    (target / "penna.exe.old").write_bytes(b"still running")
    real = Path.unlink

    def locked(path, *a, **k):
        if path.name == "penna.exe.old":
            raise PermissionError("in use")
        real(path, *a, **k)

    monkeypatch.setattr(Path, "unlink", locked)
    assert inst.uninstall(target, registry=False, purge=None) == ["penna.exe.old"]
    assert (target / "install.json").is_file()
    monkeypatch.setattr(Path, "unlink", real)                            # 使用者關掉 penna 後再跑一次
    assert inst.uninstall(target, registry=False, purge=None) == []
    assert not target.exists()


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


def test_reinstall_and_update_clean_up_unlocked_old_files(tmp_path):
    target = tmp_path / "app"
    r1 = _release(tmp_path / "r1", "1.0.0", {"penna.exe": b"v1", "update.exe": b"u1", "uninstall.exe": b"x1"})
    r2 = _release(tmp_path / "r2", "2.0.0", {"penna.exe": b"v2", "update.exe": b"u2", "uninstall.exe": b"x2"})
    inst.install(r1, target, source=str(r1), registry=False)
    inst.install(r1, target, source=str(r1), registry=False)
    assert sorted(p.name for p in target.iterdir()) == ["install.json", "penna.exe", "uninstall.exe", "update.exe"]
    inst.update(target, str(r2), registry=False)
    assert sorted(p.name for p in target.iterdir()) == ["install.json", "penna.exe", "uninstall.exe", "update.exe"]
    assert (target / "penna.exe").read_bytes() == b"v2"


def test_install_stages_all_hashes_before_replacing_and_rolls_back_on_error(tmp_path, monkeypatch):
    target = tmp_path / "app"
    r1 = _release(tmp_path / "r1", "1.0.0", {"penna.exe": b"v1", "update.exe": b"u1"})
    inst.install(r1, target, source=str(r1), registry=False)

    bad = _release(tmp_path / "bad", "2.0.0", {"penna.exe": b"v2", "update.exe": b"u2"}, lie="update.exe")
    with pytest.raises(SystemExit, match="SHA-256"):
        inst.install(bad, target, source=str(bad), registry=False)
    assert (target / "penna.exe").read_bytes() == b"v1"
    assert (target / "update.exe").read_bytes() == b"u1"
    assert inst.read_state(target)["version"] == "1.0.0"
    assert not list(target.glob("*.new")) and not list(target.glob("*.old"))

    r2 = _release(tmp_path / "r2", "2.0.0", {"penna.exe": b"v2", "update.exe": b"u2"})
    real = inst.replace_file

    def flaky(new, dest):
        if dest.name == "update.exe":
            raise PermissionError("locked")
        real(new, dest)

    monkeypatch.setattr(inst, "replace_file", flaky)
    with pytest.raises(SystemExit, match="已還原"):
        inst.install(r2, target, source=str(r2), registry=False)
    assert (target / "penna.exe").read_bytes() == b"v1"
    assert (target / "update.exe").read_bytes() == b"u1"
    assert inst.read_state(target)["version"] == "1.0.0"


def test_broadcast_environment_change_uses_pointer_sized_result_arg(monkeypatch):
    import ctypes
    import sys

    if sys.platform != "win32":
        pytest.skip("Windows-only API")

    captured = {}

    class FakeSendMessageTimeoutW:
        argtypes = None
        restype = None

        def __call__(self, *args):
            captured["argtypes"] = self.argtypes
            captured["restype"] = self.restype
            captured["args"] = args
            return 1

    fake_fn = FakeSendMessageTimeoutW()
    monkeypatch.setattr(ctypes.windll.user32, "SendMessageTimeoutW", fake_fn)
    inst._broadcast_environment_change()
    assert captured["argtypes"] is not None and len(captured["argtypes"]) == 7
    result_ptr = captured["args"][6]
    assert ctypes.sizeof(result_ptr._obj) == ctypes.sizeof(ctypes.c_void_p)


def test_penna_spec_bundles_all_package_skills_and_env_example():
    spec_text = (ROOT / "packaging" / "penna.spec").read_text(encoding="utf-8")
    assert ".env.example" in spec_text
    assert '"skills"' in spec_text or "'skills'" in spec_text
    bundled_skills = sorted(p.parent.name for p in (ROOT / "src" / "penna" / "skills").glob("*/SKILL.md"))
    assert bundled_skills == ["office-documents", "skill-creator"]



