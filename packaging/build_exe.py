"""打包 Windows 發行資料夾 dist/release/：

  penna-setup.exe   安裝程式（內含下面的檔案，可以單獨發給別人）
  penna.exe         penna 本體（單檔）
  update.exe        更新程式
  uninstall.exe     移除程式
  latest.json       版本與每個檔案的 SHA-256；update.exe 讀它判斷有沒有新版

把整個 dist/release/ 放到共用資料夾或網站，就是 update.exe 的更新來源。
在 repo 根目錄執行：uv run --python 3.12 --no-project --with pyinstaller --with . python packaging/build_exe.py
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HERE = ROOT / "packaging"
OUT = ROOT / "dist" / "release"
WORK = ROOT / "build" / "pyinstaller"


def _version() -> str:
    for line in (ROOT / "src" / "penna" / "__init__.py").read_text(encoding="utf-8").splitlines():
        if line.startswith("__version__"):
            return line.split("=", 1)[1].strip().strip("\"'")
    raise SystemExit("找不到 __version__")


def _pyinstaller(*args: str, env_extra: dict[str, str] | None = None) -> None:
    cmd = [sys.executable, "-m", "PyInstaller", "--noconfirm", "--workpath", str(WORK), *args]
    env = {**os.environ, **env_extra} if env_extra else None
    if subprocess.run(cmd, cwd=ROOT, env=env, check=False).returncode != 0:
        raise SystemExit(f"PyInstaller 失敗：{' '.join(args)}")


def _tool(name: str, payload: Path | None = None) -> None:
    extra = ["--add-data", f"{payload};payload"] if payload else []
    _pyinstaller("--onefile", "--console", "--name", name, "--distpath", str(OUT), "--specpath", str(WORK),
                 *extra, str(HERE / "penna_installer.py"))


def _run_checked(cmd: list[str], *, cwd: Path, env: dict[str, str] | None = None) -> str:
    proc = subprocess.run(cmd, cwd=cwd, env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", check=False)
    if proc.returncode != 0:
        raise SystemExit(f"驗證指令失敗（exit {proc.returncode}）：{' '.join(cmd)}\n{proc.stdout}\n{proc.stderr}")
    return proc.stdout


def _verify_release(version: str, manifest: dict[str, object]) -> None:
    expected_names = {"latest.json", "penna-setup.exe", "penna.exe", "uninstall.exe", "update.exe"}
    actual_names = {p.name for p in OUT.iterdir()}
    if actual_names != expected_names:
        raise SystemExit(f"dist/release 檔案清單異常：實際 {sorted(actual_names)}，預期 {sorted(expected_names)}")

    files = manifest["files"]
    assert isinstance(files, dict)
    bundled_skills = sorted(p.parent.name for p in (ROOT / "src" / "penna" / "skills").glob("*/SKILL.md"))

    with tempfile.TemporaryDirectory(prefix="penna-release-verify-") as raw_tmp:
        tmp = Path(raw_tmp)
        smoke_home = tmp / "home"
        smoke_cwd = tmp / "work"
        smoke_cwd.mkdir()
        env = {**os.environ, "PENNA_HOME": str(smoke_home)}

        ver_out = _run_checked([str(OUT / "penna.exe"), "--version"], cwd=smoke_cwd, env=env).strip()
        if ver_out != f"penna {version}":
            raise SystemExit(f"penna.exe --version 異常：實際 {ver_out!r}，預期 {f'penna {version}'!r}")

        _run_checked([str(OUT / "penna.exe"), "setup"], cwd=smoke_cwd, env=env)
        for req in (".env", "settings.json"):
            if not (smoke_home / req).is_file() or (smoke_home / req).stat().st_size == 0:
                raise SystemExit(f"penna.exe setup 未建立有效的 {req}")

        for skill_name in bundled_skills:
            skill_out = _run_checked([str(OUT / "penna.exe"), "skills", skill_name], cwd=smoke_cwd, env=env)
            if "找不到 Skill" in skill_out:
                raise SystemExit(f"penna.exe 缺少內建 Skill：{skill_name}\n{skill_out}")

        install_dir = tmp / "installed"
        for _ in range(2):
            _run_checked(
                [str(OUT / "penna-setup.exe"), "--dir", str(install_dir), "--no-register"],
                cwd=smoke_cwd,
                env=env,
            )

        installed_names = sorted(p.name for p in install_dir.iterdir())
        if installed_names != ["install.json", "penna.exe", "uninstall.exe", "update.exe"]:
            raise SystemExit(f"重複安裝後目錄不乾淨：{installed_names}")

        for name, expected_hash in files.items():
            actual_hash = hashlib.sha256((install_dir / name).read_bytes()).hexdigest()
            if actual_hash != expected_hash:
                raise SystemExit(f"安裝後的 {name} SHA-256 不符：{actual_hash} != {expected_hash}")

        check_out = _run_checked([str(install_dir / "update.exe"), "--check"], cwd=smoke_cwd, env=env).strip()
        if f"已是最新版 {version}" not in check_out:
            raise SystemExit(f"update.exe --check 異常：{check_out!r}")

    if {p.name for p in OUT.iterdir()} != expected_names:
        raise SystemExit(f"驗證後 dist/release 產生多餘檔案：{sorted(p.name for p in OUT.iterdir())}")


def main() -> None:
    version = _version()
    shutil.rmtree(OUT, ignore_errors=True)
    OUT.mkdir(parents=True)
    _pyinstaller("--distpath", str(OUT), str(HERE / "penna.spec"), env_extra={"PENNA_PYINSTALLER_ONEFILE": "1"})
    _tool("update")
    _tool("uninstall")
    files = ("penna.exe", "update.exe", "uninstall.exe")
    manifest = {"version": version,
                "files": {n: hashlib.sha256((OUT / n).read_bytes()).hexdigest() for n in files}}
    (OUT / "latest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    payload = WORK / "payload"
    shutil.rmtree(payload, ignore_errors=True)
    payload.mkdir(parents=True)
    for n in (*files, "latest.json"):
        shutil.copyfile(OUT / n, payload / n)
    _tool("penna-setup", payload)
    _verify_release(version, manifest)
    print(f"penna {version}: {OUT} (verified)")
    for p in sorted(OUT.iterdir()):
        print(f"  {p.name:<16} {p.stat().st_size // 1024:>7} KB")


if __name__ == "__main__":
    main()
