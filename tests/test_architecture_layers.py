"""Standalone architecture checks for src/penna."""

from __future__ import annotations

import ast
import io
import re
import tokenize
from collections import defaultdict
from datetime import date
from pathlib import Path

PKG = Path(__file__).resolve().parents[1] / "src" / "penna"

DOMAIN_SUBPKGS = ("runtime", "model", "context", "permission", "task", "tools", "trace", "sandbox", "cli")


def test_all_concept_subpackages_exist():
    for sp in DOMAIN_SUBPKGS:
        assert (PKG / sp / "__init__.py").is_file(), f"Missing subpackage {sp}"
    root_py = {p.name for p in PKG.glob("*.py")}
    assert root_py == {"__init__.py", "__main__.py"}, f"Unexpected root .py files: {root_py}"


def test_no_disallowed_lint_or_type_suppressions_in_runtime_code():
    """Forbid E731, F401, and type: ignore suppressions in runtime code; fix types or code instead."""
    forbidden = ("noqa: e731", "noqa: f401", "type: ignore")
    offenders: list[str] = []
    for py in sorted(PKG.rglob("*.py")):
        src = py.read_text(encoding="utf-8")
        for tok in tokenize.generate_tokens(io.StringIO(src).readline):
            if tok.type == tokenize.COMMENT:
                low = tok.string.lower()
                if any(pat in low for pat in forbidden):
                    offenders.append(f"{py.relative_to(PKG)}:{tok.start[0]} {tok.string}")
    assert not offenders, "Disallowed suppressions found:\n" + "\n".join(offenders)


def test_no_raw_control_characters_in_python_sources():
    """Control characters must be escaped so edits do not corrupt source strings."""
    bad = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
    offenders = [f"{py.relative_to(PKG)}:{n}" for py in sorted(PKG.rglob("*.py"))
                 for n, line in enumerate(py.read_text(encoding="utf-8").splitlines(), 1) if bad.search(line)]
    assert offenders == []


def test_e2e_suite_forbids_mocks_and_fake_models():
    """ADR 0016: tests/e2e/test_*.py must exercise real processes/servers/tools with zero mocks."""
    e2e_dir = Path(__file__).resolve().parent / "e2e"
    forbidden = re.compile(r"\b(FakeModel|SimpleNamespace|MagicMock|AsyncMock|unittest\.mock|monkeypatch)\b")
    offenders: list[str] = []
    for py in sorted(e2e_dir.glob("test_*.py")):
        for n, line in enumerate(py.read_text(encoding="utf-8").splitlines(), 1):
            m = forbidden.search(line)
            if m:
                offenders.append(f"{py.name}:{n} forbidden token {m.group(0)!r}")
    assert not offenders, "ADR 0016 violation — mocks forbidden in tests/e2e/:\n" + "\n".join(offenders)


def _runtime_subpackage_edges() -> tuple[dict[str, set[str]], dict[tuple[str, str], list[str]]]:
    """Collect runtime subpackage imports (excluding TYPE_CHECKING blocks)."""
    graph: dict[str, set[str]] = defaultdict(set)
    details: dict[tuple[str, str], list[str]] = defaultdict(list)

    def walk_runtime(stmts: list[ast.stmt], src_sp: str, pkg_parts: list[str], rel_path: str) -> None:
        for node in stmts:
            if isinstance(node, ast.If) and isinstance(node.test, ast.Name) and node.test.id == "TYPE_CHECKING":
                continue
            if isinstance(node, ast.ImportFrom):
                if node.level > 0:
                    base = pkg_parts[: len(pkg_parts) - (node.level - 1)]
                    target_parts = base + (node.module.split(".") if node.module else [])
                elif node.module and (node.module == "penna" or node.module.startswith("penna.")):
                    target_parts = node.module.split(".")
                else:
                    continue
                if len(target_parts) >= 2 and target_parts[0] == "penna":
                    dst_sp = target_parts[1]
                    if dst_sp != src_sp and dst_sp not in ("__init__", "__main__"):
                        graph[src_sp].add(dst_sp)
                        details[(src_sp, dst_sp)].append(f"{rel_path}:{node.lineno}")
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.startswith("penna."):
                        dst_sp = alias.name.split(".")[1]
                        if dst_sp != src_sp:
                            graph[src_sp].add(dst_sp)
                            details[(src_sp, dst_sp)].append(f"{rel_path}:{node.lineno}")
            for field_name in ("body", "orelse", "finalbody"):
                children = getattr(node, field_name, None)
                if isinstance(children, list):
                    walk_runtime(children, src_sp, pkg_parts, rel_path)
            if isinstance(node, ast.Try):
                for handler in node.handlers:
                    walk_runtime(handler.body, src_sp, pkg_parts, rel_path)

    for py in sorted(PKG.rglob("*.py")):
        rel = py.relative_to(PKG)
        parts = ["penna", *rel.with_suffix("").parts]
        if parts[-1] == "__init__":
            parts = parts[:-1]
        if len(parts) <= 1:
            continue
        src_sp = parts[1]
        graph.setdefault(src_sp, set())
        pkg_parts = parts[:-1] if py.name != "__init__.py" else parts
        tree = ast.parse(py.read_text(encoding="utf-8"), filename=str(py))
        walk_runtime(tree.body, src_sp, pkg_parts, rel.as_posix())
    return graph, details


def test_subpackage_dependency_direction_guardrails():
    """S8 guardrail: enforce architectural layer boundaries and zero subpackage cycles."""
    graph, details = _runtime_subpackage_edges()

    assert graph["config"] == set(), f"config must have zero internal dependencies, got {graph['config']}"
    assert graph["utils"] <= {"config"}, f"utils may depend only on config, got {graph['utils']}"
    assert graph["task"] <= {"config", "utils"}, f"task may depend only on config/utils, got {graph['task']}"
    assert graph["model"] <= {"config", "utils"}, f"model may depend only on config/utils, got {graph['model']}"
    assert graph["context"] <= {"config", "model", "trace", "utils"}, f"context may depend only on config/model/trace/utils, got {graph['context']}"
    assert graph["trace"] <= {"config", "model", "utils"}, f"trace may depend only on config/model/utils, got {graph['trace']}"
    assert graph["sandbox"] <= {"config", "utils"}, f"sandbox may depend only on config/utils, got {graph['sandbox']}"

    # Tarjan SCC check: zero runtime subpackage cycles allowed.
    index = 0
    indices: dict[str, int] = {}
    lowlink: dict[str, int] = {}
    stack: list[str] = []
    on_stack: set[str] = set()
    sccs: list[list[str]] = []

    def strongconnect(v: str) -> None:
        nonlocal index
        indices[v] = lowlink[v] = index
        index += 1
        stack.append(v)
        on_stack.add(v)
        for w in sorted(graph.get(v, ())):
            if w not in indices:
                strongconnect(w)
                lowlink[v] = min(lowlink[v], lowlink[w])
            elif w in on_stack:
                lowlink[v] = min(lowlink[v], indices[w])
        if lowlink[v] == indices[v]:
            comp: list[str] = []
            while True:
                w = stack.pop()
                on_stack.remove(w)
                comp.append(w)
                if w == v:
                    break
            if len(comp) > 1:
                sccs.append(sorted(comp))

    for sp in sorted(graph):
        if sp not in indices:
            strongconnect(sp)
    assert sccs == [], f"Runtime subpackage cycles detected: {sccs}"

    forbidden_edges = [
        ("context", "cli"),
        ("model", "cli"),
        ("tools", "cli"),
        ("permission", "cli"),
        ("runtime", "cli"),
        ("trace", "cli"),
        ("trace", "runtime"),
        ("model", "runtime"),
        ("tools", "runtime"),
        ("task", "runtime"),
        ("context", "runtime"),
        ("context", "tools"),
        ("context", "permission"),
        ("sandbox", "cli"),
        ("sandbox", "runtime"),
    ]
    violations = [
        f"{src} -> {dst}: {details[(src, dst)]}"
        for src, dst in forbidden_edges
        if dst in graph.get(src, set())
    ]
    assert not violations, "Forbidden upward architecture edges detected:\n" + "\n".join(violations)


def test_no_cross_module_private_imports():
    """S5/S8 guardrail: forbid importing _private symbols across modules (use explicit public contracts)."""
    offenders: list[str] = []
    for py in sorted(PKG.rglob("*.py")):
        rel = py.relative_to(PKG).as_posix()
        tree = ast.parse(py.read_text(encoding="utf-8"), filename=str(py))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and (node.level > 0 or (node.module and node.module.startswith("penna"))):
                for alias in node.names:
                    if alias.name.startswith("_") and not alias.name.startswith("__"):
                        offenders.append(f"{rel}:{node.lineno} imports private {alias.name!r}")
    assert not offenders, "Cross-module private imports found:\n" + "\n".join(offenders)


def test_os_environ_confined_to_config_boundary():
    """S8 guardrail: forbid direct os.environ / os.getenv access outside the config boundary."""
    allowed_full = {"config/primitives.py", "config/sources.py", "context/config.py"}
    setdefault_only = {"utils/shell.py"}
    offenders: list[str] = []

    for py in sorted(PKG.rglob("*.py")):
        rel = py.relative_to(PKG).as_posix()
        if rel in allowed_full:
            continue
        tree = ast.parse(py.read_text(encoding="utf-8"), filename=str(py))
        allowed_env_nodes: set[int] = set()
        if rel in setdefault_only:
            for node in ast.walk(tree):
                if (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and node.func.attr == "setdefault"
                    and isinstance(node.func.value, ast.Attribute)
                    and isinstance(node.func.value.value, ast.Name)
                    and node.func.value.value.id == "os"
                    and node.func.value.attr == "environ"
                ):
                    allowed_env_nodes.add(id(node.func.value))

        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module == "os":
                for alias in node.names:
                    if alias.name in ("environ", "getenv"):
                        offenders.append(f"{rel}:{node.lineno} imports os.{alias.name}")
            elif (
                isinstance(node, ast.Attribute)
                and isinstance(node.value, ast.Name)
                and node.value.id == "os"
                and node.attr in ("environ", "getenv")
                and id(node) not in allowed_env_nodes
            ):
                offenders.append(f"{rel}:{node.lineno} accesses os.{node.attr}")

    assert not offenders, "Direct os.environ/os.getenv outside config boundary:\n" + "\n".join(offenders)


def test_no_module_level_runtime_cycles():
    """S8 guardrail: enforce zero module-level (file-level) runtime circular dependencies across src/penna."""
    py_files = sorted(PKG.rglob("*.py"))
    mod_to_path: dict[str, Path] = {}
    for py in py_files:
        rel = py.relative_to(PKG).with_suffix("")
        parts = ["penna", *rel.parts]
        if parts[-1] == "__init__":
            parts = parts[:-1]
        mod_to_path[".".join(parts)] = py

    all_mods = set(mod_to_path)
    graph: dict[str, set[str]] = {m: set() for m in all_mods}

    def resolve_targets(target: str, imported_names: list[str]) -> list[str]:
        found = [f"{target}.{name}" for name in imported_names if f"{target}.{name}" in all_mods]
        if not found:
            cur = target
            while cur and cur not in all_mods and "." in cur:
                cur = cur.rsplit(".", 1)[0]
            if cur in all_mods:
                found.append(cur)
        return found

    def walk_runtime(stmts: list[ast.stmt], src_mod: str, pkg_parts: list[str]) -> None:
        for node in stmts:
            if isinstance(node, ast.If) and isinstance(node.test, ast.Name) and node.test.id == "TYPE_CHECKING":
                continue
            if isinstance(node, ast.ImportFrom):
                if node.level > 0:
                    base = pkg_parts[: len(pkg_parts) - (node.level - 1)]
                    tgt = ".".join(base + (node.module.split(".") if node.module else []))
                elif node.module and (node.module == "penna" or node.module.startswith("penna.")):
                    tgt = node.module
                else:
                    tgt = None
                if tgt:
                    names = [a.name for a in node.names if a.name != "*"]
                    for dst in resolve_targets(tgt, names):
                        if dst != src_mod:
                            graph[src_mod].add(dst)
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == "penna" or alias.name.startswith("penna."):
                        for dst in resolve_targets(alias.name, []):
                            if dst != src_mod:
                                graph[src_mod].add(dst)
            for field_name in ("body", "orelse", "finalbody"):
                children = getattr(node, field_name, None)
                if isinstance(children, list):
                    walk_runtime(children, src_mod, pkg_parts)
            if isinstance(node, ast.Try):
                for handler in node.handlers:
                    walk_runtime(handler.body, src_mod, pkg_parts)

    for mod, py in mod_to_path.items():
        parts = mod.split(".")
        pkg_parts = parts if py.name == "__init__.py" else parts[:-1]
        tree = ast.parse(py.read_text(encoding="utf-8"), filename=str(py))
        walk_runtime(tree.body, mod, pkg_parts)

    index = 0
    indices: dict[str, int] = {}
    lowlink: dict[str, int] = {}
    stack: list[str] = []
    on_stack: set[str] = set()
    sccs: list[list[str]] = []

    def strongconnect(v: str) -> None:
        nonlocal index
        indices[v] = lowlink[v] = index
        index += 1
        stack.append(v)
        on_stack.add(v)
        for w in sorted(graph.get(v, ())):
            if w not in indices:
                strongconnect(w)
                lowlink[v] = min(lowlink[v], lowlink[w])
            elif w in on_stack:
                lowlink[v] = min(lowlink[v], indices[w])
        if lowlink[v] == indices[v]:
            comp: list[str] = []
            while True:
                w = stack.pop()
                on_stack.remove(w)
                comp.append(w)
                if w == v:
                    break
            if len(comp) > 1:
                sccs.append(sorted(comp))

    for mod in sorted(graph):
        if mod not in indices:
            strongconnect(mod)
    assert sccs == [], f"Runtime module-level cycles detected: {sccs}"


_COMPLEXITY_CAP = 40
# Frozen S8 ratchet ceiling (exclusive McCabe CC) for legacy functions > _COMPLEXITY_CAP.
# Shrink or delete entries as functions are refactored; never raise a ceiling or add new entries.
_LEGACY_COMPLEXITY_RATCHET: dict[str, int] = {
    "cli/keymap.py::kitty_key": 44,
    "cli/lifecycle.py::teardown_session": 43,
    "context/compact.py::fit_tool_results": 42,
    "context/compact.py::rehydrate_modified_files": 46,
    "context/memory/extract.py::MemoryExtractor.extract": 45,
    "context/memory/extract.py::consolidate_project_store": 51,
    "context/plugins/loader.py::_load_pack_skills": 42,
    "context/project.py::discover_skills": 41,
    "context/session.py::Session._apply": 41,
    "model/pool.py::ModelPool._stream_chain": 54,
    "permission/engine.py::PermissionEngine.suggest_rules": 44,
    "permission/engine.py::_scan_heredoc_line": 49,
}

# Expiring S8 waiver registry. Every temporary exception requires:
# {"rule": str, "target": str, "owner": str, "reason": str, "expires_at": "YYYY-MM-DD", ...}
_ARCH_WAIVERS: tuple[dict[str, str], ...] = ()
_REQUIRED_WAIVER_KEYS = frozenset({"rule", "target", "owner", "reason", "expires_at"})


def _exclusive_cc(func: ast.FunctionDef | ast.AsyncFunctionDef) -> int:
    cc = 1

    def walk_body(nodes: list[ast.AST]) -> None:
        nonlocal cc
        for node in nodes:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            if isinstance(node, (ast.If, ast.For, ast.AsyncFor, ast.While, ast.ExceptHandler, ast.IfExp)):
                cc += 1
            elif isinstance(node, ast.BoolOp):
                cc += len(node.values) - 1
            elif isinstance(node, ast.comprehension):
                cc += 1 + len(node.ifs)
            elif isinstance(node, ast.Match):
                cc += len(node.cases)
            walk_body(list(ast.iter_child_nodes(node)))

    walk_body(list(func.body))
    return cc


def test_complexity_ratchet_and_waiver_expiry():
    """S8 guardrail: block new functions > CC 40, forbid legacy regressions, and fail expired waivers."""
    today = date.today().isoformat()
    waiver_errors: list[str] = []
    for idx, waiver in enumerate(_ARCH_WAIVERS):
        missing = sorted(_REQUIRED_WAIVER_KEYS - set(waiver))
        if missing:
            waiver_errors.append(f"waiver[{idx}] missing keys {missing}")
            continue
        if waiver["expires_at"] < today:
            waiver_errors.append(
                f"expired waiver for {waiver['rule']} ({waiver['target']}): expired {waiver['expires_at']} (owner={waiver['owner']})"
            )
    assert not waiver_errors, "Architecture waiver violations:\n" + "\n".join(waiver_errors)

    measured: dict[str, int] = {}
    for py in sorted(PKG.rglob("*.py")):
        rel = py.relative_to(PKG).as_posix()
        tree = ast.parse(py.read_text(encoding="utf-8"), filename=str(py))

        def visit(node: ast.AST, prefix: str) -> None:
            for child in ast.iter_child_nodes(node):
                if isinstance(child, ast.ClassDef):
                    visit(child, f"{prefix}{child.name}.")
                elif isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    qname = f"{prefix}{child.name}"
                    measured[f"{rel}::{qname}"] = _exclusive_cc(child)
                    visit(child, f"{qname}.")
                else:
                    visit(child, prefix)

        visit(tree, "")

    regressions: list[str] = []
    for key, cc in sorted(measured.items()):
        ceiling = _LEGACY_COMPLEXITY_RATCHET.get(key, _COMPLEXITY_CAP)
        if cc > ceiling:
            kind = "legacy ratchet breach" if key in _LEGACY_COMPLEXITY_RATCHET else "new function over cap"
            regressions.append(f"{key}: CC={cc} > {ceiling} ({kind})")

    stale: list[str] = []
    for key, ceiling in sorted(_LEGACY_COMPLEXITY_RATCHET.items()):
        actual = measured.get(key)
        if actual is None:
            stale.append(f"{key}: removed/renamed — delete from _LEGACY_COMPLEXITY_RATCHET")
        elif actual <= _COMPLEXITY_CAP:
            stale.append(f"{key}: CC={actual} <= {_COMPLEXITY_CAP} — remove from _LEGACY_COMPLEXITY_RATCHET")

    assert not regressions, "S8 complexity ratchet violations:\n" + "\n".join(regressions)
    assert not stale, "S8 ratchet contains stale entries (shrink the ratchet!):\n" + "\n".join(stale)


# Frozen S8 allowlist for dynamic _private attribute access inside src/penna/runtime/.
# Format: (relative_file_under_runtime, attr_name).
_RUNTIME_PRIVATE_DYN_ATTR_ALLOWLIST: frozenset[tuple[str, str]] = frozenset({
    ("core/compaction.py", "_supports_occurrence"),  # callback capability flag read by context/compact.py
})


def test_no_private_dynamic_attr_probing_in_runtime():
    """S5/S8 guardrail: forbid getattr/setattr/hasattr probing of _private attributes in src/penna/runtime/."""
    rt_dir = PKG / "runtime"
    offenders: list[str] = []
    seen_allowlisted: set[tuple[str, str]] = set()
    for py in sorted(rt_dir.rglob("*.py")):
        rel = py.relative_to(rt_dir).as_posix()
        tree = ast.parse(py.read_text(encoding="utf-8"), filename=str(py))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id in ("getattr", "setattr", "hasattr")
                and len(node.args) >= 2
                and isinstance(node.args[1], ast.Constant)
                and isinstance(node.args[1].value, str)
            ):
                attr = node.args[1].value
                if attr.startswith("_") and not attr.startswith("__"):
                    key = (rel, attr)
                    if key in _RUNTIME_PRIVATE_DYN_ATTR_ALLOWLIST:
                        seen_allowlisted.add(key)
                    else:
                        offenders.append(f"runtime/{rel}:{node.lineno} {node.func.id}(..., {attr!r})")
    stale = sorted(_RUNTIME_PRIVATE_DYN_ATTR_ALLOWLIST - seen_allowlisted)
    assert not offenders, "Private dynamic attribute probing in src/penna/runtime/:\n" + "\n".join(offenders)
    assert not stale, f"Stale entries in _RUNTIME_PRIVATE_DYN_ATTR_ALLOWLIST: {stale}"


# Frozen S8 ratchet for deferred in-function penna.* imports in src/penna/runtime/.
# New runtime modules default to 0; shrink or remove entries as deferred imports are lifted.
_RUNTIME_DEFERRED_IMPORT_RATCHET: dict[str, int] = {}


def test_runtime_deferred_import_ratchet():
    """S2/S8 guardrail: prevent deferred in-function penna.* import sprawl in src/penna/runtime/."""
    rt_dir = PKG / "runtime"
    counts: dict[str, int] = {}

    def count_deferred(stmts: list[ast.stmt], in_scope: bool) -> int:
        total = 0
        for node in stmts:
            if isinstance(node, ast.If) and isinstance(node.test, ast.Name) and node.test.id == "TYPE_CHECKING":
                continue
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                total += count_deferred(node.body, True)
                continue
            if in_scope:
                if isinstance(node, ast.ImportFrom) and (
                    node.level > 0 or (node.module is not None and (node.module == "penna" or node.module.startswith("penna.")))
                ):
                    total += 1
                elif isinstance(node, ast.Import):
                    total += sum(1 for a in node.names if a.name == "penna" or a.name.startswith("penna."))
            for field_name in ("body", "orelse", "finalbody"):
                children = getattr(node, field_name, None)
                if isinstance(children, list):
                    total += count_deferred(children, in_scope)
            if isinstance(node, ast.Try):
                for handler in node.handlers:
                    total += count_deferred(handler.body, in_scope)
        return total

    for py in sorted(rt_dir.rglob("*.py")):
        rel = py.relative_to(rt_dir).as_posix()
        tree = ast.parse(py.read_text(encoding="utf-8"), filename=str(py))
        counts[rel] = count_deferred(tree.body, False)

    regressions: list[str] = []
    for fname, actual in sorted(counts.items()):
        ceiling = _RUNTIME_DEFERRED_IMPORT_RATCHET.get(fname, 0)
        if actual > ceiling:
            regressions.append(f"runtime/{fname}: {actual} deferred penna.* imports > ceiling {ceiling}")

    stale: list[str] = []
    for fname, ceiling in sorted(_RUNTIME_DEFERRED_IMPORT_RATCHET.items()):
        actual = counts.get(fname)
        if actual is None or actual < ceiling:
            stale.append(f"runtime/{fname}: actual={actual} < ceiling={ceiling} — shrink _RUNTIME_DEFERRED_IMPORT_RATCHET")

    assert not regressions, "S8 deferred-import ratchet violations:\n" + "\n".join(regressions)
    assert not stale, "S8 deferred-import ratchet has stale ceilings:\n" + "\n".join(stale)


# Frozen S8 ratchet for deferred in-function penna.* imports in src/penna/cli/commands/.
# All command modules default to 0; shrink or remove entries if any deferred import is ever added.
_CLI_COMMANDS_DEFERRED_IMPORT_RATCHET: dict[str, int] = {}


def test_cli_commands_deferred_import_ratchet():
    """S2/S8 guardrail: prevent deferred in-function penna.* import sprawl in src/penna/cli/commands/."""
    cmd_dir = PKG / "cli" / "commands"
    counts: dict[str, int] = {}

    def count_deferred(stmts: list[ast.stmt], in_scope: bool) -> int:
        total = 0
        for node in stmts:
            if isinstance(node, ast.If) and isinstance(node.test, ast.Name) and node.test.id == "TYPE_CHECKING":
                continue
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                total += count_deferred(node.body, True)
                continue
            if in_scope:
                if isinstance(node, ast.ImportFrom) and (
                    node.level > 0 or (node.module is not None and (node.module == "penna" or node.module.startswith("penna.")))
                ):
                    total += 1
                elif isinstance(node, ast.Import):
                    total += sum(1 for a in node.names if a.name == "penna" or a.name.startswith("penna."))
            for field_name in ("body", "orelse", "finalbody"):
                children = getattr(node, field_name, None)
                if isinstance(children, list):
                    total += count_deferred(children, in_scope)
            if isinstance(node, ast.Try):
                for handler in node.handlers:
                    total += count_deferred(handler.body, in_scope)
        return total

    for py in sorted(cmd_dir.glob("*.py")):
        tree = ast.parse(py.read_text(encoding="utf-8"), filename=str(py))
        counts[py.name] = count_deferred(tree.body, False)

    regressions: list[str] = []
    for fname, actual in sorted(counts.items()):
        ceiling = _CLI_COMMANDS_DEFERRED_IMPORT_RATCHET.get(fname, 0)
        if actual > ceiling:
            regressions.append(f"cli/commands/{fname}: {actual} deferred penna.* imports > ceiling {ceiling}")

    stale: list[str] = []
    for fname, ceiling in sorted(_CLI_COMMANDS_DEFERRED_IMPORT_RATCHET.items()):
        actual = counts.get(fname)
        if actual is None or actual < ceiling:
            stale.append(
                f"cli/commands/{fname}: actual={actual} < ceiling={ceiling} — shrink _CLI_COMMANDS_DEFERRED_IMPORT_RATCHET"
            )

    assert not regressions, "S8 deferred-import ratchet violations:\n" + "\n".join(regressions)
    assert not stale, "S8 deferred-import ratchet has stale ceilings:\n" + "\n".join(stale)


def _count_deferred_penna_imports(py: Path) -> int:
    tree = ast.parse(py.read_text(encoding="utf-8"), filename=str(py))

    def walk(stmts: list[ast.stmt], in_scope: bool) -> int:
        total = 0
        for node in stmts:
            if isinstance(node, ast.If) and isinstance(node.test, ast.Name) and node.test.id == "TYPE_CHECKING":
                continue
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                total += walk(node.body, True)
                continue
            if in_scope:
                if isinstance(node, ast.ImportFrom) and (
                    node.level > 0
                    or (node.module is not None and (node.module == "penna" or node.module.startswith("penna.")))
                ):
                    total += 1
                elif isinstance(node, ast.Import):
                    total += sum(1 for a in node.names if a.name == "penna" or a.name.startswith("penna."))
            for field_name in ("body", "orelse", "finalbody"):
                children = getattr(node, field_name, None)
                if isinstance(children, list):
                    total += walk(children, in_scope)
            if isinstance(node, ast.Try):
                for handler in node.handlers:
                    total += walk(handler.body, in_scope)
        return total

    return walk(tree.body, False)


def test_cli_render_zero_deferred_imports():
    """S2/S8 guardrail: keep src/penna/cli/render/ free of deferred in-function penna.* imports."""
    render_dir = PKG / "cli" / "render"
    offenders = [
        f"cli/render/{py.name}: {count} deferred penna.* imports"
        for py in sorted(render_dir.glob("*.py"))
        if (count := _count_deferred_penna_imports(py)) > 0
    ]
    assert not offenders, "S8 deferred-import violations in src/penna/cli/render/:\n" + "\n".join(offenders)


_RENDER_FORBIDDEN_IMPORTS: frozenset[str] = frozenset({
    "penna.cli.app",
    "penna.cli.interactive",
    "penna.cli.screen",
    "penna.cli.panels.panel",
    "penna.cli.panels.model",
    "penna.cli.panels.activity",
    "penna.cli.panels.plugins",
    "penna.cli.panels.memory",
})


def test_cli_render_boundary_confinement():
    """S8 guardrail: prevent src/penna/cli/render/ from importing high-level CLI or concrete panel modules."""
    render_dir = PKG / "cli" / "render"
    offenders: list[str] = []

    def is_forbidden(target: str) -> bool:
        return any(target == mod or target.startswith(mod + ".") for mod in _RENDER_FORBIDDEN_IMPORTS)

    for py in sorted(render_dir.glob("*.py")):
        pkg_parts = ["penna", "cli", "render"]
        tree = ast.parse(py.read_text(encoding="utf-8"), filename=str(py))
        for node in ast.walk(tree):
            targets: list[str] = []
            if isinstance(node, ast.ImportFrom):
                if node.level > 0:
                    base = pkg_parts[: len(pkg_parts) - (node.level - 1)]
                    mod = ".".join(base + (node.module.split(".") if node.module else []))
                else:
                    mod = node.module or ""
                if mod:
                    targets.append(mod)
                    for alias in node.names:
                        if alias.name != "*":
                            targets.append(f"{mod}.{alias.name}")
            elif isinstance(node, ast.Import):
                targets.extend(alias.name for alias in node.names)
            for tgt in targets:
                if is_forbidden(tgt):
                    offenders.append(f"cli/render/{py.name}:{node.lineno} imports {tgt}")
                    break

    assert not offenders, "S8 render boundary violations:\n" + "\n".join(offenders)


