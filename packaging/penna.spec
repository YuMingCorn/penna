# PyInstaller spec for the single-file penna executable.
# Build from the repository root, in an environment where penna and pyinstaller are installed:
#   pyinstaller packaging/penna.spec --noconfirm
import os

from PyInstaller.utils.hooks import collect_submodules

ROOT = os.path.dirname(SPECPATH)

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
    ],
    # penna imports some modules only when a command needs them; rich loads its Unicode tables by name.
    hiddenimports=collect_submodules("penna") + collect_submodules("rich"),
    excludes=["playwright", "pytest", "hypothesis", "mypy"],
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    name="penna",
    console=True,
    upx=False,
)
