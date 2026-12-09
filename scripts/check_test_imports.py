"""List (and fail on) imports of one ``test_*.py`` file from another test file.

Later batches delete whole ``tests/**/test_*.py`` files. A helper that lives in
a test file and is imported by another test file would turn such a deletion
into an ``ImportError`` for the importer. This script finds every such import
with the AST (not regex), so the helper can move to a non-test module first.

Run it from anywhere:

    uv run python scripts/check_test_imports.py            # exit 1 on any hit
    uv run python scripts/check_test_imports.py --names    # group hits by helper

It also reports string references such as ``importlib.import_module("tests.test_x")``
and ``pytest_plugins = ["tests.test_x"]``, which the import statement scan cannot see, and
imports of a ``tests`` module that does not exist (a relative import copied into a deeper
package breaks this way, and Python only notices when the import line runs).
"""

from __future__ import annotations

import argparse
import ast
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TESTS = ROOT / "tests"


def is_test_file(path: Path) -> bool:
    return path.suffix == ".py" and path.stem.startswith("test_")


def module_name(path: Path) -> str:
    """Dotted name of a file under the repo root, e.g. tests.terminal.driver."""
    rel = path.relative_to(ROOT).with_suffix("")
    parts = list(rel.parts)
    if parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts)


def module_to_file(dotted: str) -> Path | None:
    """Existing file for a dotted module name under the repo root, or None."""
    base = ROOT.joinpath(*dotted.split("."))
    for candidate in (base.with_suffix(".py"), base / "__init__.py"):
        if candidate.is_file():
            return candidate
    return None


def resolve_from(importer: Path, node: ast.ImportFrom) -> str | None:
    """Absolute dotted module that a ``from ... import`` statement names."""
    if node.level == 0:
        return node.module
    package = module_name(importer).split(".")
    if importer.name != "__init__.py":
        package = package[:-1]
    drop = node.level - 1
    if drop > len(package):
        return None
    base = package[: len(package) - drop]
    if node.module:
        base = base + node.module.split(".")
    return ".".join(base)


def hits_in(path: Path) -> list[tuple[int, Path, list[str], str]]:
    """(line, imported test file, imported names, kind) for each cross-import."""
    raw = path.read_bytes()
    tree = ast.parse(raw.decode("utf-8-sig"), filename=str(path))
    found: list[tuple[int, Path, list[str], str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            target = resolve_from(path, node)
            if target is None:
                continue
            file = module_to_file(target)
            if file is None and target.split(".")[0] == "tests" and not ROOT.joinpath(*target.split(".")).is_dir():
                found.append((node.lineno, ROOT.joinpath(*target.split(".")).with_suffix(".py"),
                              [a.name for a in node.names], "unresolved-import"))
            if file is not None and is_test_file(file):
                names = [a.name for a in node.names]
                found.append((node.lineno, file, names, "from-import"))
            # `from tests import test_x` / `from . import test_x`
            for alias in node.names:
                sub = module_to_file(f"{target}.{alias.name}")
                if sub is not None and is_test_file(sub):
                    found.append((node.lineno, sub, ["<module>"], "from-package-import"))
        elif isinstance(node, ast.Import):
            for alias in node.names:
                file = module_to_file(alias.name)
                if file is not None and is_test_file(file):
                    found.append((node.lineno, file, ["<module>"], "import"))
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            text = node.value
            if text.startswith("tests.") or text.startswith("tests/"):
                dotted = text.replace("/", ".").removesuffix(".py")
                file = module_to_file(dotted)
                if file is not None and is_test_file(file):
                    found.append((node.lineno, file, ["<module>"], "string-reference"))
    return found


def scan() -> list[tuple[Path, int, Path, list[str], str]]:
    rows: list[tuple[Path, int, Path, list[str], str]] = []
    for path in sorted(TESTS.rglob("*.py")):
        rel = path.relative_to(TESTS)
        if rel.parts[0] == "fixtures" or "__pycache__" in rel.parts:
            continue
        for line, file, names, kind in hits_in(path):
            if file == path:
                continue
            rows.append((path, line, file, names, kind))
    return rows


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--names", action="store_true", help="group hits by imported test file and name")
    args = parser.parse_args(argv)

    rows = scan()
    if args.names:
        grouped: dict[Path, dict[str, set[Path]]] = defaultdict(lambda: defaultdict(set))
        for importer, _line, file, names, _kind in rows:
            for name in names:
                grouped[file][name].add(importer)
        for file in sorted(grouped):
            print(file.relative_to(ROOT).as_posix())
            for name in sorted(grouped[file]):
                users = sorted(p.relative_to(ROOT).as_posix() for p in grouped[file][name])
                print(f"  {name}: {len(users)} importer(s)")
    else:
        for importer, line, file, names, kind in rows:
            where = importer.relative_to(ROOT).as_posix()
            target = file.relative_to(ROOT).as_posix()
            print(f"{where}:{line}: {kind} {target} -> {', '.join(names)}")
    unresolved = sum(1 for r in rows if r[4] == "unresolved-import")
    importers = len({r[0] for r in rows})
    print(f"{len(rows) - unresolved} import(s) of test_*.py files and {unresolved} unresolved tests import(s), "
          f"in {importers} importing file(s)")
    return 1 if rows else 0


if __name__ == "__main__":
    sys.exit(main())
