"""penna 的 Windows 安裝、更新與移除程式。同一份程式依 EXE 檔名決定做什麼：

  penna-setup.exe   把 penna.exe、update.exe、uninstall.exe 裝進 %LOCALAPPDATA%\\Programs\\penna，
                    加進使用者 PATH，登記到 Windows「應用程式」清單
  update.exe        從更新來源讀 latest.json，有新版就下載、核對 SHA-256、換掉舊檔
  uninstall.exe     移除 PATH 與登記、刪掉安裝資料夾；~/.penna 只在你同意時刪

更新來源是一個資料夾或 http(s) 網址，裡面放 latest.json 與它列出的檔案（packaging/build_exe.py 產生）。
只用標準函式庫，因為 PyInstaller 要把它包成很小的 EXE。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import urllib.request
from pathlib import Path

APP = "penna"
MANIFEST = "latest.json"
STATE = "install.json"
OWNED = ("penna.exe", "update.exe", "uninstall.exe")       # install.json 沒記檔案清單時的預設
COMMAND_NAMES = ("penna.exe", "penna.cmd", "penna.bat")
UNINSTALL_KEY = r"Software\Microsoft\Windows\CurrentVersion\Uninstall\penna"


def default_dir() -> Path:
    base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    return Path(base) / "Programs" / APP


def version_key(text: str) -> tuple[int, ...]:
    """只接受 penna 用的純數字版本號（例如 0.0.235）。其他格式直接報錯，不猜大小。"""
    parts = str(text).strip().split(".")
    if not all(p.isdigit() for p in parts):
        raise SystemExit(f"看不懂的版本號 {text!r}：只接受像 0.0.235 這樣的數字")
    return tuple(int(p) for p in parts)


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


# ---- PATH 與 Windows 登記 --------------------------------------------------------------

def _same(a: str, b: str) -> bool:
    return (
        os.path.normcase(os.path.normpath(os.path.expandvars(a.strip().strip('"'))))
        == os.path.normcase(os.path.normpath(os.path.expandvars(b.strip().strip('"'))))
    )


def other_penna_on_path(folder: Path, path_value: str) -> list[Path]:
    found: list[Path] = []
    seen: set[str] = set()
    for raw in path_value.split(";"):
        entry = raw.strip().strip('"').strip()
        if not entry or _same(entry, str(folder)):
            continue
        directory = Path(os.path.expandvars(entry))
        for name in COMMAND_NAMES:
            candidate = directory / name
            if not candidate.is_file():
                continue
            key = os.path.normcase(os.path.normpath(str(candidate)))
            if key not in seen:
                seen.add(key)
                found.append(candidate)
    return found


def path_with(value: str, folder: Path, *, before: tuple[Path, ...] | list[Path] = ()) -> str:
    parts = [p for p in value.split(";") if p]
    targets = [str(b) for b in before if not _same(str(b), str(folder))]
    idx = next((i for i, p in enumerate(parts) if any(_same(p, b) for b in targets)), None)
    if idx is None:
        return value if any(_same(p, str(folder)) for p in parts) else ";".join([*parts, str(folder)])
    if any(_same(p, str(folder)) for p in parts[:idx]):
        return value
    parts = [p for p in parts if not _same(p, str(folder))]
    idx = next(i for i, p in enumerate(parts) if any(_same(p, b) for b in targets))
    parts.insert(idx, str(folder))
    return ";".join(parts)


def path_without(value: str, folder: Path) -> str:
    return ";".join(p for p in value.split(";") if p and not _same(p, str(folder)))


def _system_and_user_path() -> str:
    if sys.platform != "win32":
        return os.environ.get("PATH", "")
    import winreg
    entries: list[str] = []
    locations = (
        (winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment"),
        (winreg.HKEY_CURRENT_USER, "Environment"),
    )
    for root, subkey in locations:
        try:
            with winreg.OpenKey(root, subkey, 0, winreg.KEY_READ) as key:
                value, _ = winreg.QueryValueEx(key, "Path")
                if value:
                    entries.append(str(value))
        except OSError:
            pass
    return ";".join(entries)


def _in_local_bin(path: Path) -> bool:
    parts = tuple(part.lower() for part in path.parent.parts)
    return any(parts[i : i + 2] == (".local", "bin") for i in range(len(parts) - 1))


def shadowing_warning(folder: Path, path_value: str) -> str:
    others = other_penna_on_path(folder, path_value)
    if not others:
        return ""
    listed = "、".join(str(p) for p in others)
    if any(_in_local_bin(p) for p in others):
        hint = "如果這是之前用 uv 裝的版本，建議執行 uv tool uninstall penna 移除，避免執行到舊版 penna。"
    else:
        hint = "建議移除這些舊版檔案，避免執行到舊版 penna。"
    return f"注意：PATH 上還有其他 penna：{listed}。{hint}"


def _broadcast_environment_change() -> None:
    import ctypes
    from ctypes import wintypes

    HWND_BROADCAST, WM_SETTINGCHANGE, SMTO_ABORTIFHUNG = 0xFFFF, 0x1A, 0x2
    send_msg = ctypes.windll.user32.SendMessageTimeoutW
    send_msg.argtypes = [
        wintypes.HWND,
        wintypes.UINT,
        wintypes.WPARAM,
        wintypes.LPCWSTR,
        wintypes.UINT,
        wintypes.UINT,
        ctypes.POINTER(ctypes.c_size_t),
    ]
    send_msg.restype = ctypes.c_ssize_t
    result = ctypes.c_size_t()
    send_msg(HWND_BROADCAST, WM_SETTINGCHANGE, 0, "Environment", SMTO_ABORTIFHUNG, 5000, ctypes.byref(result))


def _edit_user_path(change) -> None:
    import winreg
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment", 0, winreg.KEY_READ | winreg.KEY_WRITE) as key:
        try:
            value, kind = winreg.QueryValueEx(key, "Path")
        except FileNotFoundError:
            value, kind = "", winreg.REG_EXPAND_SZ
        new = change(value)
        if new != value:
            winreg.SetValueEx(key, "Path", 0, kind, new)
            _broadcast_environment_change()


def register(folder: Path, version: str) -> None:
    import winreg
    _edit_user_path(lambda v: path_with(v, folder, before=[p.parent for p in other_penna_on_path(folder, v)]))
    size_kb = sum(p.stat().st_size for p in folder.glob("*.exe")) // 1024
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, UNINSTALL_KEY) as key:
        for name, value in (("DisplayName", APP), ("DisplayVersion", version), ("InstallLocation", str(folder)),
                            ("DisplayIcon", str(folder / "penna.exe")),
                            ("UninstallString", f'"{folder / "uninstall.exe"}"')):
            winreg.SetValueEx(key, name, 0, winreg.REG_SZ, value)
        for name, value in (("NoModify", 1), ("NoRepair", 1), ("EstimatedSize", size_kb)):
            winreg.SetValueEx(key, name, 0, winreg.REG_DWORD, value)


def unregister(folder: Path) -> None:
    import winreg
    _edit_user_path(lambda v: path_without(v, folder))
    try:
        winreg.DeleteKey(winreg.HKEY_CURRENT_USER, UNINSTALL_KEY)
    except FileNotFoundError:
        pass


# ---- 檔案 ------------------------------------------------------------------------------

def _clear_old(folder: Path) -> None:
    """刪掉上次留下的 .old（被換掉的舊檔）與 .new（沒下載完的檔）。"""
    for old in [*folder.glob("*.old"), *folder.glob("*.new")]:
        try:
            old.unlink()
        except OSError:
            pass                                  # 舊檔還在執行（例如 penna 開著）：下次再刪


def replace_file(new: Path, target: Path) -> None:
    """把 new 換成 target。執行中的 EXE 不能覆寫但可以改名，所以舊檔先改名成 .old。"""
    old = target.with_name(target.name + ".old")
    moved = target.exists()
    if moved:
        if old.exists():
            old.unlink()
        target.rename(old)
    try:
        new.replace(target)
    except OSError:
        if moved:
            old.rename(target)                   # 換不進去就把舊檔放回原位
        raise


def _restore(target: Path) -> None:
    """把已換成新版的 target 換回 .old。執行中的 EXE 不能刪，所以新檔先改名成 .new（下次執行時刪）。"""
    old = target.with_name(target.name + ".old")
    target.rename(target.with_name(target.name + ".new"))
    if old.exists():                             # 沒有 .old：這個檔是這次新加的，移走就好
        old.rename(target)


def read_state(folder: Path) -> dict:
    try:
        return json.loads((folder / STATE).read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return {}


def write_state(folder: Path, **fields: object) -> None:
    state = {**read_state(folder), **fields}
    tmp = folder / (STATE + ".new")
    tmp.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
    tmp.replace(folder / STATE)


def _swap_staged(staged: list[tuple[Path, Path]], *, previous_version: str, retry_hint: str) -> None:
    done: list[Path] = []
    try:
        for new, target in staged:
            replace_file(new, target)
            done.append(target)
    except OSError as e:
        for new, _ in staged:
            if new.exists():
                try:
                    new.unlink()
                except OSError:
                    pass
        stuck = []
        for target in reversed(done):
            try:
                _restore(target)
            except OSError:
                stuck.append(target.name)
        if stuck:
            raise SystemExit(f"換檔失敗（{e}），這些檔案沒能還原：{', '.join(stuck)}。{retry_hint}") from e
        restored = f"已還原成 {previous_version}" if previous_version else "已還原"
        raise SystemExit(f"換檔失敗（{e}），{restored}") from e


def install(payload: Path, folder: Path, *, source: str, registry: bool) -> str:
    manifest = json.loads((payload / MANIFEST).read_text(encoding="utf-8"))
    folder.mkdir(parents=True, exist_ok=True)
    _clear_old(folder)
    previous = read_state(folder).get("version", "")
    staged: list[tuple[Path, Path]] = []
    for name, digest in manifest["files"].items():
        new = folder / (name + ".new")
        shutil.copyfile(payload / name, new)
        if sha256(new) != digest:
            for path, _ in staged:
                path.unlink(missing_ok=True)
            new.unlink(missing_ok=True)
            raise SystemExit(f"{name} 的 SHA-256 不符，安裝檔可能損壞")
        staged.append((new, folder / name))
    _swap_staged(staged, previous_version=previous, retry_hint="請重新執行 penna-setup.exe")
    write_state(folder, version=manifest["version"], source=source, files=list(manifest["files"]))
    if registry:
        register(folder, manifest["version"])
    _clear_old(folder)
    return manifest["version"]


def _fetch(source: str, name: str, dest: Path) -> None:
    if source.startswith(("http://", "https://")):
        with urllib.request.urlopen(source.rstrip("/") + "/" + name, timeout=60) as r, dest.open("wb") as f:
            shutil.copyfileobj(r, f)
    else:
        shutil.copyfile(Path(source) / name, dest)


def update(folder: Path, source: str, *, check_only: bool = False, force: bool = False,
           registry: bool = True) -> str:
    """回傳說明這次結果的一句話。"""
    if not source:
        raise SystemExit("沒有更新來源：給 update.exe 一個資料夾或網址，或設定 PENNA_UPDATE_SOURCE")
    _clear_old(folder)
    tmp = folder / (MANIFEST + ".new")
    _fetch(source, MANIFEST, tmp)
    try:
        manifest = json.loads(tmp.read_text(encoding="utf-8"))
    finally:
        tmp.unlink()
    have, latest = read_state(folder).get("version", "0"), manifest["version"]
    if version_key(latest) <= version_key(have) and not force:
        return f"已是最新版 {have}"
    if check_only:
        return f"有新版：{have} → {latest}"
    staged: list[tuple[Path, Path]] = []
    for name, digest in manifest["files"].items():
        new = folder / (name + ".new")
        _fetch(source, name, new)
        if sha256(new) != digest:
            for path, _ in staged:
                path.unlink()
            new.unlink()
            raise SystemExit(f"{name} 的 SHA-256 不符，沒有換掉任何檔案")
        staged.append((new, folder / name))
    _swap_staged(staged, previous_version=have, retry_hint="重新執行 update.exe")
    files = sorted({*read_state(folder).get("files", OWNED), *manifest["files"]})
    write_state(folder, version=latest, source=source, files=files)
    if registry:
        register(folder, latest)
    _clear_old(folder)
    return f"已更新：{have} → {latest}"


def uninstall(folder: Path, *, registry: bool, purge: Path | None) -> list[str]:
    """只刪 penna 裝的檔案（install.json 記的清單、install.json、.old、.new），別的檔案不碰。
    回傳刪不掉的檔名。執行中的 uninstall.exe 自己不刪：交給 self_delete() 在行程結束後刪。"""
    if not (folder / STATE).is_file():
        raise SystemExit(f"{folder} 不是 penna 的安裝資料夾（沒有 {STATE}），沒有刪任何檔案")
    if registry:
        unregister(folder)
    me = Path(sys.executable).resolve() if getattr(sys, "frozen", False) else None
    names = [Path(str(n)).name for n in read_state(folder).get("files", OWNED)]   # 只看檔名，不出資料夾
    targets = [folder / n for n in names] + [*folder.glob("*.old"), *folder.glob("*.new")]
    left = []
    for path in dict.fromkeys(targets):
        if not path.is_file() or path.resolve() == me:
            continue
        try:
            path.unlink()
        except OSError:
            left.append(path.name)
    if not left:                                  # 有檔案刪不掉就留著 install.json，關掉 penna 後才能再跑一次
        try:
            (folder / STATE).unlink()
        except OSError:
            left.append(STATE)
    if purge is not None and purge.is_dir():
        shutil.rmtree(purge, ignore_errors=True)
    if folder.is_dir() and not any(folder.iterdir()):
        folder.rmdir()
    return left


def self_delete(folder: Path) -> None:
    """執行中的 uninstall.exe 刪不掉自己：交給 cmd 等這個行程結束後刪檔，資料夾空了也刪。"""
    me = Path(sys.executable).resolve()
    subprocess.Popen(f'cmd /c ping 127.0.0.1 -n 3 >nul & del /f /q "{me}" & rmdir "{folder}"',
                     creationflags=0x08000000 | 0x00000008, close_fds=True)   # CREATE_NO_WINDOW | DETACHED


# ---- 指令列 ----------------------------------------------------------------------------

def _owns_console() -> bool:
    """在檔案總管點兩下開的：主控台只有自己一個行程，結束前要停下來讓人看結果。"""
    if sys.platform != "win32":
        return False
    import ctypes
    return ctypes.windll.kernel32.GetConsoleProcessList((ctypes.c_ulong * 4)(), 4) <= 2


def _payload() -> Path:
    return Path(getattr(sys, "_MEIPASS", Path(__file__).parent)) / "payload"


def _penna_home() -> Path:
    return Path(os.environ.get("PENNA_HOME") or Path.home() / ".penna").expanduser()


_AFTER_EXIT: list = []                            # 行程結束前（「按 Enter 結束」之後）才做的事


def run(mode: str, argv: list[str]) -> int:
    here = Path(sys.executable if getattr(sys, "frozen", False) else __file__).resolve().parent
    p = argparse.ArgumentParser(prog=f"{mode}.exe")
    p.add_argument("--dir", type=Path, help="安裝資料夾（預設：%%LOCALAPPDATA%%\\Programs\\penna）")
    p.add_argument("--no-register", action="store_true", help="不改 PATH、不登記到 Windows（測試用）")
    if mode == "install":
        p.add_argument("--source", default=str(here), help="之後 update.exe 用的更新來源（預設：安裝檔所在資料夾）")
    elif mode == "update":
        p.add_argument("source", nargs="?", help="更新來源：資料夾或 http(s) 網址（預設：安裝時記下的來源）")
        p.add_argument("--check", action="store_true", help="只檢查有沒有新版")
        p.add_argument("--force", action="store_true", help="版本相同也重新下載")
    else:
        p.add_argument("--purge", action="store_true", help="一併刪除 ~/.penna（設定、對話存檔、trace、記憶）")
        p.add_argument("--yes", action="store_true", help="不詢問")
    a = p.parse_args(argv)
    folder = (a.dir or (here if mode != "install" else default_dir())).resolve()
    registry = sys.platform == "win32" and not a.no_register
    if mode == "install":
        version = install(_payload(), folder, source=a.source, registry=registry)
        print(f"penna {version} 已安裝到 {folder}")
        print("請開一個新的獨立終端機，或完全重開 VS Code / 編輯器後輸入 penna --version 確認。")
        print("若要在目前 PowerShell 立即生效，可執行：")
        print('  $env:Path = [Environment]::GetEnvironmentVariable("Path","Machine") + ";" + [Environment]::GetEnvironmentVariable("Path","User")')
    elif mode == "update":
        source = a.source or os.environ.get("PENNA_UPDATE_SOURCE") or read_state(folder).get("source", "")
        print(update(folder, source, check_only=a.check, force=a.force, registry=registry))
    else:
        if not (folder / STATE).is_file():
            raise SystemExit(f"{folder} 不是 penna 的安裝資料夾（沒有 {STATE}）。用 --dir 指定安裝資料夾")
        if not a.yes and input(f"移除 {folder} 裡的 penna？[y/N] ").strip().lower() != "y":
            print("已取消")
            return 1
        purge = None
        if a.purge or (not a.yes and input(f"也刪除 {_penna_home()}（設定、對話存檔、trace、記憶）？[y/N] ")
                       .strip().lower() == "y"):
            purge = _penna_home()
        left = uninstall(folder, registry=registry, purge=purge)
        if not left and getattr(sys, "frozen", False) and Path(sys.executable).resolve().parent == folder:
            _AFTER_EXIT.append(lambda: self_delete(folder))
        if left:
            print(f"這些檔案刪不掉（可能還在執行）：{', '.join(left)}。關掉 penna 後再執行一次")
        else:
            print("penna 已移除" + ("" if purge else f"；{_penna_home()} 保留"))
    if mode in ("install", "update"):
        warning = shadowing_warning(folder, _system_and_user_path() if registry else os.environ.get("PATH", ""))
        if warning:
            print(warning)
    return 0


def main() -> None:
    stem = Path(sys.executable if getattr(sys, "frozen", False) else sys.argv[0]).stem.lower()
    argv = sys.argv[1:]
    mode = {"penna-setup": "install", "update": "update", "uninstall": "uninstall"}.get(stem)
    if mode is None:                              # python penna_installer.py install|update|uninstall …
        mode, argv = (argv[0], argv[1:]) if argv else ("", [])
    if mode not in ("install", "update", "uninstall"):
        raise SystemExit("用法：penna_installer.py install|update|uninstall [選項]")
    if not sys.stdout.isatty():                   # 接到管線或檔案：寫 UTF-8（主控台本來就用 Unicode 輸出）
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    pause = _owns_console()
    try:
        code = run(mode, argv)
    except SystemExit as e:
        if isinstance(e.code, str):
            print(e.code)
        code = 1 if e.code else 0
    except Exception as e:  # noqa: BLE001 — 點兩下開的視窗要看得到錯誤再關
        print(f"失敗：{type(e).__name__}: {e}")
        code = 1
    if pause:
        input("按 Enter 結束")
    for step in _AFTER_EXIT:
        step()
    sys.exit(code)


if __name__ == "__main__":
    main()
