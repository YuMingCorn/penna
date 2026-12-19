"""Standalone architecture checks for src/penna."""

from __future__ import annotations

import ast
import io
import re
import tokenize
from collections import defaultdict
from pathlib import Path

PKG = Path(__file__).resolve().parents[1] / "src" / "penna"

DOMAIN_SUBPKGS = ("runtime", "model", "context", "permission", "task", "tools", "cli")


def test_all_seven_concept_subpackages_exist():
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
    assert graph["context"] <= {"config", "model", "utils"}, f"context may depend only on config/model/utils, got {graph['context']}"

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
        ("model", "runtime"),
        ("tools", "runtime"),
        ("task", "runtime"),
        ("context", "runtime"),
        ("context", "tools"),
        ("context", "permission"),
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
                if rel.startswith("cli/commands/") and node.level == 1:
                    continue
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

