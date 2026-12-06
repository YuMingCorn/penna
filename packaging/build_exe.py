"""打包 Windows 發行資料夾 dist/release/：

  penna-setup.exe   安裝程式（內含下面的檔案，可以單獨發給別人）
  penna.exe         penna 本體（單檔）
  update.exe        更新程式
  uninstall.exe     移除程式
  latest.json       版本與每個檔案的 SHA-256；update.exe 讀它判斷有沒有新版

把整個 dist/release/ 放到共用資料夾或網站，就是 update.exe 的更新來源。
在 repo 根目錄執行：uv run --with pyinstaller python packaging/build_exe.py
"""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import sys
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


def _pyinstaller(*args: str) -> None:
    cmd = [sys.executable, "-m", "PyInstaller", "--noconfirm", "--workpath", str(WORK), *args]
    if subprocess.run(cmd, cwd=ROOT).returncode != 0:
        raise SystemExit(f"PyInstaller 失敗：{' '.join(args)}")


def _tool(name: str, payload: Path | None = None) -> None:
    extra = ["--add-data", f"{payload};payload"] if payload else []
    _pyinstaller("--onefile", "--console", "--name", name, "--distpath", str(OUT), "--specpath", str(WORK),
                 *extra, str(HERE / "penna_installer.py"))


def main() -> None:
    version = _version()
    shutil.rmtree(OUT, ignore_errors=True)
    OUT.mkdir(parents=True)
    _pyinstaller("--distpath", str(OUT), str(HERE / "penna.spec"))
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
    print(f"penna {version}: {OUT}")
    for p in sorted(OUT.iterdir()):
        print(f"  {p.name:<16} {p.stat().st_size // 1024:>7} KB")


if __name__ == "__main__":
    main()
