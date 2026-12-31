"""Tests preventing documentation, governance, and installer drift."""

from __future__ import annotations

import ast
import re
from pathlib import Path

import penna

REPO_ROOT = Path(__file__).resolve().parent.parent
COMMANDS_DIR = REPO_ROOT / "src" / "penna" / "cli" / "commands"
ARGS_PY = REPO_ROOT / "src" / "penna" / "cli" / "args.py"
COMMANDS_GUIDE = REPO_ROOT / "docs" / "guides" / "commands-and-tools.md"
README_EN = REPO_ROOT / "README.md"
README_ZH = REPO_ROOT / "README.zh-TW.md"

BENCH_README_EN = REPO_ROOT / "benchmarks" / "README.md"
BENCH_README_ZH = REPO_ROOT / "benchmarks" / "README.zh-TW.md"
HARBOR_README = REPO_ROOT / "benchmarks" / "harbor" / "README.md"
RUN_HARBOR_PY = REPO_ROOT / "benchmarks" / "harbor" / "run_harbor.py"

HARNESS_AUDIT_PY = REPO_ROOT / "scripts" / "harness_audit.py"
VERIFY_PY = REPO_ROOT / "scripts" / "verify.py"
SECURITY_MD = REPO_ROOT / "SECURITY.md"
ARCH_DOCS = (REPO_ROOT / "docs" / "ARCHITECTURE.md", REPO_ROOT / "docs" / "ARCHITECTURE.zh-TW.md")
DEV_DOCS = (REPO_ROOT / "docs" / "development.md", REPO_ROOT / "docs" / "development.zh-TW.md")

_INTERNAL_FLAGS: frozenset[str] = frozenset()
_HARBOR_INTERNAL_FLAGS: frozenset[str] = frozenset()
_MD_LINK_RX = re.compile(r"\[[^\]]*\]\(([^)#]+)(?:#[^)]*)?\)|href=\"([^\"#]+)(?:#[^\"]*)?\"")
_TOMBSTONE_SYMBOLS: tuple[str, ...] = ("PermissionClassifier", "CompactionManager")
_SRC_MODULE_PATH_RX = re.compile(r"`(src/penna/[A-Za-z0-9_./-]+\.py)`")
_HARDCODED_COUNT_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("Python file count", re.compile(r"\b\d+\s+(?:Python files\b|支 Python 檔案)")),
    ("line count", re.compile(r"\b\d[\d,]*\s+(?:lines\b|行)")),
    ("CSS partial count", re.compile(r"\b\d+\s+(?:CSS partials\b|個 CSS 模組)")),
    ("slash-command count", re.compile(r"\b\d+\s+(?:commands\b|個指令)")),
)
_CHECK_H_RX = re.compile(r"^check_h(\d+)_")
_H_RANGE_RX = re.compile(r"\bH(\d+)(?:\s*(?:-|–|through|至)\s*)H(\d+)\b")
_FORBIDDEN_LINK_PREFIXES: tuple[str, ...] = (
    "docs/codemap",
    "docs/adr",
    "docs/agents",
    "docs/research",
    "docs/learning",
    ".scratch",
    ".agents",
)
_FORBIDDEN_LINK_FILES: frozenset[str] = frozenset({"CODEMAP.md", "AGENTS.md"})
_FORBIDDEN_PROSE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("bare CODEMAP.md reference", re.compile(r"\bCODEMAP\.md\b")),
)


def _public_docs() -> list[Path]:
    docs: list[Path] = []
    docs.extend(sorted(REPO_ROOT.glob("README*.md")))
    if SECURITY_MD.is_file():
        docs.append(SECURITY_MD)
    docs.extend(sorted((REPO_ROOT / "docs").glob("*.md")))
    docs.extend(sorted((REPO_ROOT / "docs" / "guides").glob("*.md")))
    return docs


def _assert_h_range_matches(text: str, expected_max: int, label: str) -> None:
    matches = _H_RANGE_RX.findall(text)
    assert matches, f"Expected an H1..H{expected_max} range mention in {label}"
    bad = [
        f"H{start}..H{end}"
        for start, end in matches
        if int(start) != 1 or int(end) != expected_max
    ]
    assert not bad, f"Stale harness audit range in {label}: {bad} (expected H1..H{expected_max})"


def _registered_commands() -> list[str]:
    names: list[str] = []
    for path in sorted(COMMANDS_DIR.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for dec in node.decorator_list:
                if (
                    isinstance(dec, ast.Call)
                    and isinstance(dec.func, ast.Name)
                    and dec.func.id == "command"
                    and dec.args
                    and isinstance(dec.args[0], ast.Constant)
                    and isinstance(dec.args[0].value, str)
                ):
                    names.append(dec.args[0].value)
    return sorted(set(names))


def _top_level_long_flags() -> list[str]:
    text = ARGS_PY.read_text(encoding="utf-8")
    tree = ast.parse(text, filename=str(ARGS_PY))
    flags: set[str] = set()
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "add_argument"
        ):
            for arg in node.args:
                if isinstance(arg, ast.Constant) and isinstance(arg.value, str) and arg.value.startswith("--"):
                    flags.add(arg.value)
    return sorted(flags - _INTERNAL_FLAGS)


def _local_links(md_path: Path) -> list[str]:
    text = md_path.read_text(encoding="utf-8")
    links: list[str] = []
    for match in _MD_LINK_RX.finditer(text):
        target = (match.group(1) or match.group(2) or "").strip()
        if not target or target.startswith(("http://", "https://", "mailto:")):
            continue
        links.append(target)
    return links


def test_all_registered_commands_documented() -> None:
    guide_text = COMMANDS_GUIDE.read_text(encoding="utf-8")
    commands = _registered_commands()
    assert commands, "Expected registered @command decorators"
    missing = [cmd for cmd in commands if f"`{cmd}`" not in guide_text]
    assert not missing, f"Commands missing from {COMMANDS_GUIDE.name}: {missing}"


def test_all_top_level_flags_documented_in_readme() -> None:
    readme_text = README_EN.read_text(encoding="utf-8")
    flags = _top_level_long_flags()
    assert flags, "Expected top-level CLI flags in args.py"
    missing = [flag for flag in flags if f"`{flag}" not in readme_text]
    assert not missing, f"CLI flags missing from README.md: {missing}"


def test_readme_local_links_exist() -> None:
    broken: list[str] = []
    for readme in (README_EN, README_ZH):
        for target in _local_links(readme):
            resolved = (readme.parent / target).resolve()
            if not resolved.exists():
                broken.append(f"{readme.name}: {target}")
    assert not broken, f"Broken local links: {broken}"


def test_governance_files_and_changelog_version() -> None:
    license_path = REPO_ROOT / "LICENSE"
    changelog_path = REPO_ROOT / "CHANGELOG.md"
    assert license_path.is_file(), "LICENSE must exist in repo root"
    assert changelog_path.is_file(), "CHANGELOG.md must exist in repo root"
    changelog_text = changelog_path.read_text(encoding="utf-8")
    pattern = re.compile(rf"^#+\s+.*{re.escape(penna.__version__)}.*$", re.MULTILINE)
    assert pattern.search(changelog_text), (
        f"CHANGELOG.md must contain a heading matching version {penna.__version__}"
    )


def test_installer_scripts_reference_sha256sums() -> None:
    for script_name in ("install.sh", "install.ps1"):
        script_path = REPO_ROOT / script_name
        assert script_path.is_file(), f"{script_name} must exist in repo root"
        content = script_path.read_text(encoding="utf-8")
        assert "SHA256SUMS.txt" in content, f"{script_name} must reference SHA256SUMS.txt"


def test_benchmark_harbor_flags_documented() -> None:
    tree = ast.parse(RUN_HARBOR_PY.read_text(encoding="utf-8"), filename=str(RUN_HARBOR_PY))
    flags = sorted(
        {
            arg.value
            for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "add_argument"
            for arg in node.args
            if isinstance(arg, ast.Constant) and isinstance(arg.value, str) and arg.value.startswith("--")
        }
        - _HARBOR_INTERNAL_FLAGS
    )
    assert flags, "Expected CLI flags in benchmarks/harbor/run_harbor.py"
    readme_text = HARBOR_README.read_text(encoding="utf-8")
    missing = [flag for flag in flags if f"`{flag}" not in readme_text]
    assert not missing, f"Harbor CLI flags missing from {HARBOR_README.name}: {missing}"


def test_benchmark_peer_harnesses_documented() -> None:
    from benchmarks.adapters.peer_cli import LOCAL_PEER_HARNESSES

    assert LOCAL_PEER_HARNESSES
    for doc in (BENCH_README_EN, BENCH_README_ZH):
        text = doc.read_text(encoding="utf-8")
        missing = [peer for peer in LOCAL_PEER_HARNESSES if f"`{peer}`" not in text]
        assert not missing, f"Local peer harnesses missing from {doc.relative_to(REPO_ROOT)}: {missing}"


def test_benchmark_readme_local_links_exist() -> None:
    broken: list[str] = []
    for doc in (BENCH_README_EN, BENCH_README_ZH, HARBOR_README):
        for target in _local_links(doc):
            resolved = (doc.parent / target).resolve()
            if not resolved.exists():
                broken.append(f"{doc.relative_to(REPO_ROOT)}: {target}")
    assert not broken, f"Broken benchmark doc local links: {broken}"


def test_security_md_matches_current_minor() -> None:
    parts = penna.__version__.split(".")
    assert len(parts) >= 2, f"Unexpected version format: {penna.__version__!r}"
    minor = f"{parts[0]}.{parts[1]}"
    text = SECURITY_MD.read_text(encoding="utf-8")
    supported_row = re.compile(rf"^\|\s*`{re.escape(minor)}\.x`\s*\|\s*Yes\s*\|$", re.MULTILINE)
    unsupported_row = re.compile(rf"^\|\s*`<\s*{re.escape(minor)}\.0`\s*\|\s*No\s*\|$", re.MULTILINE)
    assert supported_row.search(text), f"SECURITY.md must mark `{minor}.x` as Yes"
    assert unsupported_row.search(text), f"SECURITY.md must mark `< {minor}.0` as No"


def test_architecture_and_public_docs_no_removed_symbols_or_hardcoded_counts() -> None:
    tombstones: list[str] = []
    missing_paths: list[str] = []
    for doc in _public_docs():
        rel = doc.relative_to(REPO_ROOT).as_posix()
        text = doc.read_text(encoding="utf-8")
        for sym in _TOMBSTONE_SYMBOLS:
            if sym in text:
                tombstones.append(f"{rel}: {sym}")
        for match in _SRC_MODULE_PATH_RX.finditer(text):
            mod_path = match.group(1)
            if not (REPO_ROOT / mod_path).is_file():
                missing_paths.append(f"{rel}: {mod_path}")
    assert not tombstones, f"Removed tombstone symbols found in public docs: {tombstones}"
    assert not missing_paths, f"Missing src/penna module paths in public docs: {missing_paths}"

    stale_counts: list[str] = []
    for arch_doc in ARCH_DOCS:
        rel = arch_doc.relative_to(REPO_ROOT).as_posix()
        text = arch_doc.read_text(encoding="utf-8")
        for label, rx in _HARDCODED_COUNT_PATTERNS:
            for match in rx.finditer(text):
                stale_counts.append(f"{rel} ({label}): {match.group(0)!r}")
    assert not stale_counts, f"Hardcoded counts must not appear in ARCHITECTURE docs: {stale_counts}"

    # Negative check: CJK count regexes must match when followed directly by CJK text (no \b trap).
    line_rx = dict(_HARDCODED_COUNT_PATTERNS)["line count"]
    cmd_rx = dict(_HARDCODED_COUNT_PATTERNS)["slash-command count"]
    assert line_rx.search("約 120,173 行程式碼") is not None
    assert cmd_rx.search("內建 32 個指令列表") is not None


def test_harness_audit_docstring_and_docs_match_registered_checks() -> None:
    source = HARNESS_AUDIT_PY.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(HARNESS_AUDIT_PY))
    ids = sorted(
        int(m.group(1))
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and (m := _CHECK_H_RX.match(node.name)) is not None
    )
    assert ids, "Expected check_h<N>_* functions in scripts/harness_audit.py"
    expected_max = max(ids)
    assert ids == list(range(1, expected_max + 1)), f"Non-contiguous harness audit IDs: {ids}"

    docstring = ast.get_docstring(tree)
    assert docstring, "scripts/harness_audit.py must have a module docstring"
    _assert_h_range_matches(docstring, expected_max, "scripts/harness_audit.py docstring")
    missing_bullets = [
        f"H{num}" for num in ids if re.search(rf"^\s*H{num}\s+\S+", docstring, re.MULTILINE) is None
    ]
    assert not missing_bullets, f"scripts/harness_audit.py docstring missing bullets for: {missing_bullets}"

    verify_text = VERIFY_PY.read_text(encoding="utf-8")
    _assert_h_range_matches(verify_text, expected_max, "scripts/verify.py")

    for doc in (*ARCH_DOCS, *DEV_DOCS):
        rel = doc.relative_to(REPO_ROOT).as_posix()
        _assert_h_range_matches(doc.read_text(encoding="utf-8"), expected_max, rel)


def test_public_docs_links_and_hygiene() -> None:
    broken: list[str] = []
    forbidden_links: list[str] = []
    forbidden_prose: list[str] = []
    repo_root_resolved = REPO_ROOT.resolve()

    for doc in _public_docs():
        rel = doc.relative_to(REPO_ROOT).as_posix()
        for target in _local_links(doc):
            resolved = (doc.parent / target).resolve()
            if not resolved.exists():
                broken.append(f"{rel}: {target}")
                continue
            try:
                norm_rel = resolved.relative_to(repo_root_resolved).as_posix()
            except ValueError:
                continue
            if norm_rel in _FORBIDDEN_LINK_FILES or any(
                norm_rel == prefix or norm_rel.startswith(f"{prefix}/")
                for prefix in _FORBIDDEN_LINK_PREFIXES
            ):
                forbidden_links.append(f"{rel}: {target} -> {norm_rel}")

        text = doc.read_text(encoding="utf-8")
        for label, rx in _FORBIDDEN_PROSE_PATTERNS:
            for match in rx.finditer(text):
                forbidden_prose.append(f"{rel} ({label}): {match.group(0)!r}")

    assert not broken, f"Broken local links in public docs: {broken}"
    assert not forbidden_links, f"Public docs must not link to local-only/gitignored paths: {forbidden_links}"
    assert not forbidden_prose, f"Forbidden prose references in public docs: {forbidden_prose}"
