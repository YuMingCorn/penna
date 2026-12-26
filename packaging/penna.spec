# PyInstaller spec for the standalone penna executable bundle.
# Build from the repository root, in an environment where penna and pyinstaller are installed:
#   pyinstaller packaging/penna.spec --noconfirm
# Set PENNA_PYINSTALLER_ONEFILE=1 to build a legacy single-file executable (used by packaging/build_exe.py).
import os

from PyInstaller.utils.hooks import collect_submodules

ROOT = os.path.dirname(SPECPATH)
ONEFILE = os.environ.get("PENNA_PYINSTALLER_ONEFILE", "") == "1"

a = Analysis(
    [os.path.join(SPECPATH, "penna_entry.py")],
    pathex=[os.path.join(ROOT, "src")],
    # context/config.py reads .env.example and context/project.py reads bundled skills when present.
    datas=[
        (os.path.join(ROOT, "src", "penna", ".env.example"), "penna"),
        *(
            [(os.path.join(ROOT, "src", "penna", "skills"), os.path.join("penna", "skills"))]
            if os.path.isdir(os.path.join(ROOT, "src", "penna", "skills"))
            else []
        ),
        *(
            [(os.path.join(ROOT, "src", "penna", "web", "static"), os.path.join("penna", "web", "static"))]
            if os.path.isdir(os.path.join(ROOT, "src", "penna", "web", "static"))
            else []
        ),
    ],
    # penna imports some modules only when a command needs them; rich loads its Unicode tables by name.
    hiddenimports=(
        collect_submodules("penna")
        + collect_submodules("rich")
        + collect_submodules("starlette")
        + collect_submodules("uvicorn")
        + collect_submodules("websockets")
    ),
    excludes=["playwright", "pytest", "hypothesis", "mypy"],
)
pyz = PYZ(a.pure)

if ONEFILE:
    exe = EXE(
        pyz,
        a.scripts,
        a.binaries,
        a.datas,
        name="penna",
        console=True,
        upx=False,
    )
else:
    exe = EXE(
        pyz,
        a.scripts,
        [],
        exclude_binaries=True,
        name="penna",
        console=True,
        upx=False,
    )
    coll = COLLECT(
        exe,
        a.binaries,
        a.datas,
        strip=False,
        upx=False,
        name="penna",
    )
