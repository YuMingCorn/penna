from __future__ import annotations

import functools
import importlib.util
import sys
from collections.abc import Collection, Iterable
from pathlib import Path
from types import ModuleType

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "coupling_report.py"
PACKAGE_PREFIX = "penna."


@functools.cache
def coupling() -> ModuleType:
    spec = importlib.util.spec_from_file_location("coupling_report", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules.setdefault("coupling_report", module)
    spec.loader.exec_module(module)
    return module


@functools.cache
def penna_graph():
    return coupling().build_graph()


def short_key(key: Iterable[str]) -> tuple[str, ...]:
    return tuple(part.removeprefix(PACKAGE_PREFIX) for part in key)


def assert_ratchet(rule: str, violations: Iterable, allowed: Collection[tuple[str, ...]]) -> None:
    """Fails on a violation missing from `allowed`, and on an `allowed` entry that no longer violates."""
    found: dict[tuple[str, ...], list] = {}
    for violation in violations:
        found.setdefault(short_key(violation.key), []).append(violation)
    new = [v for key, group in found.items() if key not in allowed for v in group]
    stale = sorted(set(allowed) - found.keys())
    problems = []
    if new:
        problems.append(f"New '{rule}' violations (fix the import):\n"
                        + "\n".join(f"  {v.location}  {v.detail}" for v in new))
    if stale:
        problems.append(f"The '{rule}' allowlist has entries that no longer violate it; shrink the allowlist:\n"
                        + "\n".join(f"  {entry}" for entry in stale))
    assert not problems, "\n".join(problems)


def _imports_closing_new_cycle(graph, cluster: frozenset[str], expected: set[frozenset[str]]):
    c = coupling()
    runtime_imports = list(graph.imports_of_kind(c.RUNTIME))
    uncovered = [imp for imp in runtime_imports
                 if {imp.source, imp.target} <= cluster and not any({imp.source, imp.target} <= k for k in expected)]

    def leaves_only_known_cycles_without(pair: tuple[str, str]) -> bool:
        rest = [imp for imp in runtime_imports if (imp.source, imp.target) != pair]
        return all(any(found <= k for k in expected) for found in c.strongly_connected_components(c.adjacency(rest)))

    closing = [imp for imp in uncovered if leaves_only_known_cycles_without((imp.source, imp.target))]
    return uncovered, closing


def assert_known_module_cycles(graph, known: Collection[Collection[str]]) -> None:
    """Module cycles over top-level and deferred imports must be exactly the `known` clusters (module names without the package prefix)."""
    c = coupling()
    prefix = f"{graph.package}."
    expected = {frozenset(prefix + name for name in cluster) for cluster in known}
    actual = set(c.import_cycles(graph, c.RUNTIME))
    problems = []
    for cluster in sorted(actual - expected, key=sorted):
        uncovered, closing = _imports_closing_new_cycle(graph, cluster, expected)
        if not uncovered:
            problems.append(f"A known 'module-cycle' shrank to {sorted(cluster)}; shrink the allowlist")
        elif closing:
            problems.append("New 'module-cycle' violations; each import below alone closes a cycle that no known cycle covers:\n"
                            + "\n".join(f"  {imp.location}  {imp.source} imports {imp.target}" for imp in closing))
        else:
            problems.append("New 'module-cycle' violations; no single import closes the cycle, these lie on it:\n"
                            + "\n".join(f"  {imp.location}  {imp.source} imports {imp.target}" for imp in uncovered))
    for cluster in sorted(expected - actual, key=sorted):
        if not any(cluster & now for now in actual - expected):
            problems.append(f"The known 'module-cycle' {sorted(cluster)} is gone; shrink the allowlist")
    assert not problems, "\n".join(problems)
