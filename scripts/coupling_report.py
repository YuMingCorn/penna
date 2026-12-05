"""Import-coupling report for src/penna, computed from the AST alone (stdlib only).

    python scripts/coupling_report.py [--json] [--top N]

Imports come in three kinds that are never mixed:
  top_level      runs when the module is imported
  deferred       sits inside a function body
  type_checking  sits under `if TYPE_CHECKING:`

A deferred import is cycle-dodging when promoting it to top level would close an import-time cycle between
two modules, that is, its target already reaches its module through top-level imports. Between subpackages
that already cycle at import time, deferred imports are listed apart: promoting one adds no new cycle.
Rules built on these definitions are enforced by tests/test_architecture_layers.py.
"""

from __future__ import annotations

import argparse
import ast
import json
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from functools import cached_property
from enum import Enum
from pathlib import Path
from typing import Callable, Iterable, Iterator, Mapping, Sequence

ROOT = Path(__file__).resolve().parents[1]
PKG = ROOT / "src" / "penna"
ROOT_SUBPACKAGE = "(root)"

MUTATING_METHODS = frozenset({
    "append", "extend", "insert", "remove", "pop", "popitem", "clear", "update", "setdefault", "add", "discard",
    "sort", "reverse", "appendleft", "popleft", "extendleft", "rotate", "difference_update",
    "intersection_update", "symmetric_difference_update"})
MUTABLE_CONSTRUCTORS = frozenset({"list", "dict", "set", "defaultdict", "deque", "OrderedDict", "Counter", "bytearray"})
DYNAMIC_IMPORT_CALLS = frozenset({"import_module", "__import__"})


class ImportKind(str, Enum):
    TOP_LEVEL = "top_level"
    DEFERRED = "deferred"
    TYPE_CHECKING = "type_checking"


IMPORT_TIME = frozenset({ImportKind.TOP_LEVEL})
RUNTIME = frozenset({ImportKind.TOP_LEVEL, ImportKind.DEFERRED})
EVERYTHING = frozenset(ImportKind)


class _Located:
    path: str
    line: int

    @property
    def location(self) -> str:
        return f"{self.path}:{self.line}"


@dataclass(frozen=True)
class Import(_Located):
    source: str
    target: str
    path: str
    line: int
    kind: ImportKind
    names: tuple[str, ...]


@dataclass(frozen=True)
class DynamicImport:
    source: str
    path: str
    line: int
    expression: str


@dataclass(frozen=True)
class Binding:
    """A local name bound by an import: a whole module (attr is None) or one name from a module."""

    module: str
    attr: str | None


@dataclass
class Module:
    name: str
    path: str
    is_package: bool
    tree: ast.Module = field(repr=False)

    @property
    def subpackage(self) -> str:
        return subpackage_of(self.name)

    @property
    def package(self) -> str:
        return self.name if self.is_package else self.name.rpartition(".")[0]


@dataclass
class Graph:
    package: str
    modules: dict[str, Module]
    imports: list[Import]
    unresolved: list[Import]
    dynamic_imports: list[DynamicImport]
    bindings: dict[str, dict[str, Binding]]
    module_variables: dict[str, dict[str, ast.expr | None]]

    def imports_of_kind(self, kinds: frozenset[ImportKind]) -> Iterator[Import]:
        return (imp for imp in self.imports if imp.kind in kinds)

    @cached_property
    def usage(self) -> tuple[list[PrivateReach], list[GlobalWrite]]:
        private: list[PrivateReach] = []
        writes: list[GlobalWrite] = []
        for module in self.modules.values():
            scanner = _UsageScanner(self, module)
            scanner.scan()
            private.extend(scanner.private)
            writes.extend(scanner.writes)
        return private, writes


@dataclass(frozen=True)
class Violation(_Located):
    rule: str
    key: tuple[str, ...]
    path: str
    line: int
    detail: str


@dataclass(frozen=True)
class GlobalWrite(_Located):
    writer: str
    owner: str
    name: str
    path: str
    line: int
    how: str


def subpackage_of(module_name: str) -> str:
    parts = module_name.split(".")
    return parts[1] if len(parts) > 1 else ROOT_SUBPACKAGE


def is_private(name: str) -> bool:
    return name.startswith("_") and not (name.startswith("__") and name.endswith("__"))


def dotted_name(node: ast.AST) -> str | None:
    parts: list[str] = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
        return ".".join(reversed(parts))
    return None


def _is_type_checking_test(test: ast.expr) -> bool:
    return (isinstance(test, ast.Name) and test.id == "TYPE_CHECKING") or (
        isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING")


def load_modules(package_dir: Path, display_root: Path) -> dict[str, Module]:
    modules: dict[str, Module] = {}
    for py in sorted(package_dir.rglob("*.py")):
        parts = list(py.relative_to(package_dir).with_suffix("").parts)
        is_package = parts[-1] == "__init__"
        if is_package:
            parts.pop()
        name = ".".join([package_dir.name, *parts])
        try:
            display = py.relative_to(display_root).as_posix()
        except ValueError:
            display = py.as_posix()
        modules[name] = Module(name, display, is_package, ast.parse(py.read_text(encoding="utf-8")))
    return modules


class _ImportCollector(ast.NodeVisitor):
    def __init__(self, module: Module, known: Mapping[str, Module], root_name: str):
        self.module = module
        self.known = known
        self.root_name = root_name
        self.imports: list[Import] = []
        self.unresolved: list[Import] = []
        self.dynamic: list[DynamicImport] = []
        self.bindings: dict[str, Binding] = {}
        self._function_depth = 0
        self._type_checking_depth = 0

    def _kind(self) -> ImportKind:
        if self._type_checking_depth:
            return ImportKind.TYPE_CHECKING
        return ImportKind.DEFERRED if self._function_depth else ImportKind.TOP_LEVEL

    def visit_If(self, node: ast.If) -> None:
        if not _is_type_checking_test(node.test):
            self.generic_visit(node)
            return
        self._type_checking_depth += 1
        for child in node.body:
            self.visit(child)
        self._type_checking_depth -= 1
        for child in node.orelse:
            self.visit(child)

    def _visit_function(self, node: ast.AST) -> None:
        self._function_depth += 1
        self.generic_visit(node)
        self._function_depth -= 1

    visit_FunctionDef = visit_AsyncFunctionDef = _visit_function

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            if alias.name in self.known:
                self._record(alias.name, node, ())
                if alias.asname:
                    self.bindings[alias.asname] = Binding(alias.name, None)
            elif self._is_internal(alias.name):
                self._record_unresolved(alias.name, node)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        module = self._absolute_module(node)
        if module is None:
            return
        if module not in self.known:
            self._record_unresolved(module, node)
            return
        by_target: dict[str, list[str]] = defaultdict(list)
        for alias in node.names:
            submodule = f"{module}.{alias.name}"
            local = alias.asname or alias.name
            if submodule in self.known:
                by_target[submodule].append(alias.name)
                self.bindings[local] = Binding(submodule, None)
            else:
                by_target[module].append(alias.name)
                self.bindings[local] = Binding(module, alias.name)
        for target, names in by_target.items():
            self._record(target, node, tuple(names))

    def visit_Call(self, node: ast.Call) -> None:
        callee = (dotted_name(node.func) or "").rpartition(".")[2]
        if callee in DYNAMIC_IMPORT_CALLS:
            self.dynamic.append(DynamicImport(self.module.name, self.module.path, node.lineno, ast.unparse(node)))
        self.generic_visit(node)

    def _absolute_module(self, node: ast.ImportFrom) -> str | None:
        if node.level == 0:
            name = node.module or ""
            return name if self._is_internal(name) else None
        anchor = self.module.package.split(".")
        anchor = anchor[:len(anchor) - (node.level - 1)]
        return ".".join([*anchor, *([node.module] if node.module else [])])

    def _is_internal(self, name: str) -> bool:
        return name == self.root_name or name.startswith(f"{self.root_name}.")

    def _record(self, target: str, node: ast.stmt, names: tuple[str, ...]) -> None:
        if target != self.module.name:
            self.imports.append(Import(self.module.name, target, self.module.path, node.lineno, self._kind(), names))

    def _record_unresolved(self, target: str, node: ast.stmt) -> None:
        self.unresolved.append(Import(self.module.name, target, self.module.path, node.lineno, self._kind(), ()))


def _module_variables(tree: ast.Module) -> dict[str, ast.expr | None]:
    variables: dict[str, ast.expr | None] = {}

    def collect(body: list[ast.stmt]) -> None:
        for node in body:
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name):
                        variables[target.id] = node.value
            elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
                variables[node.target.id] = node.value
            elif isinstance(node, (ast.If, ast.Try)):
                for block in (node.body, node.orelse, *(h.body for h in getattr(node, "handlers", [])),
                              getattr(node, "finalbody", [])):
                    collect(block)

    collect(tree.body)
    return variables


def build_graph(package_dir: Path = PKG, display_root: Path = ROOT) -> Graph:
    modules = load_modules(package_dir, display_root)
    imports: list[Import] = []
    unresolved: list[Import] = []
    dynamic: list[DynamicImport] = []
    bindings: dict[str, dict[str, Binding]] = {}
    for module in modules.values():
        collector = _ImportCollector(module, modules, package_dir.name)
        collector.visit(module.tree)
        imports.extend(collector.imports)
        unresolved.extend(collector.unresolved)
        dynamic.extend(collector.dynamic)
        bindings[module.name] = collector.bindings
    variables = {name: _module_variables(module.tree) for name, module in modules.items()}
    return Graph(package_dir.name, modules, imports, unresolved, dynamic, bindings, variables)


def adjacency(imports: Iterable[Import], key: Callable[[str], str] = lambda name: name) -> dict[str, set[str]]:
    adj: dict[str, set[str]] = defaultdict(set)
    for imp in imports:
        source, target = key(imp.source), key(imp.target)
        if source != target:
            adj[source].add(target)
    return adj


def strongly_connected_components(adj: Mapping[str, Iterable[str]]) -> list[frozenset[str]]:
    """Components with more than one node, via Tarjan's algorithm."""
    index: dict[str, int] = {}
    low: dict[str, int] = {}
    stack: list[str] = []
    on_stack: set[str] = set()
    found: list[frozenset[str]] = []

    def visit(node: str) -> None:
        index[node] = low[node] = len(index)
        stack.append(node)
        on_stack.add(node)
        for nxt in adj.get(node, ()):
            if nxt not in index:
                visit(nxt)
                low[node] = min(low[node], low[nxt])
            elif nxt in on_stack:
                low[node] = min(low[node], index[nxt])
        if low[node] == index[node]:
            members: set[str] = set()
            while True:
                member = stack.pop()
                on_stack.discard(member)
                members.add(member)
                if member == node:
                    break
            if len(members) > 1:
                found.append(frozenset(members))

    for node in sorted({*adj, *(n for targets in adj.values() for n in targets)}):
        if node not in index:
            visit(node)
    return sorted(found, key=lambda comp: sorted(comp))


def shortest_path(adj: Mapping[str, Iterable[str]], start: str, goal: str) -> list[str] | None:
    parents: dict[str, str | None] = {start: None}
    queue = [start]
    for node in queue:
        for nxt in sorted(adj.get(node, ())):
            if nxt not in parents:
                parents[nxt] = node
                queue.append(nxt)
    if goal not in parents or start == goal:
        return None
    path = [goal]
    while path[-1] != start:
        path.append(parents[path[-1]])
    return path[::-1]


def import_cycles(graph: Graph, kinds: frozenset[ImportKind]) -> list[frozenset[str]]:
    return strongly_connected_components(adjacency(graph.imports_of_kind(kinds)))


def subpackage_cycles(graph: Graph, kinds: frozenset[ImportKind]) -> list[frozenset[str]]:
    return strongly_connected_components(adjacency(graph.imports_of_kind(kinds), subpackage_of))


def _edges_inside_cycles(graph: Graph, kinds: frozenset[ImportKind]) -> Iterator[Import]:
    member_of = {member: comp for comp in import_cycles(graph, kinds) for member in comp}
    for imp in graph.imports_of_kind(kinds):
        if imp.source in member_of and member_of[imp.source] is member_of.get(imp.target):
            yield imp


def module_cycle_violations(graph: Graph) -> list[Violation]:
    return [Violation("import-time-cycle", (imp.source, imp.target), imp.path, imp.line,
                      f"top-level import of {imp.target} lies on an import-time cycle")
            for imp in _edges_inside_cycles(graph, IMPORT_TIME)]


def upward_import_violations(graph: Graph, layers: Sequence[str]) -> list[Violation]:
    """Imports from a subpackage to one that sits above it in `layers` (listed top first), any import kind."""
    rank = {name: index for index, name in enumerate(layers)}
    unplaced = sorted({subpackage_of(name) for name in graph.modules} - rank.keys())
    if unplaced:
        raise ValueError(f"subpackages missing from the layer order: {unplaced}")
    found: list[Violation] = []
    for imp in graph.imports:
        source_sp, target_sp = subpackage_of(imp.source), subpackage_of(imp.target)
        if rank[target_sp] < rank[source_sp]:
            found.append(Violation("layer-order", (imp.source, imp.target), imp.path, imp.line,
                                   f"{source_sp} sits below {target_sp} in the layer order "
                                   f"but imports {imp.target} ({imp.kind.value})"))
    return found


def cycle_dodging_deferrals(graph: Graph) -> list[Violation]:
    by_module = adjacency(graph.imports_of_kind(IMPORT_TIME))
    found: list[Violation] = []
    for imp in graph.imports_of_kind(frozenset({ImportKind.DEFERRED})):
        chain = shortest_path(by_module, imp.target, imp.source)
        if chain:
            found.append(Violation("cycle-dodging-deferral", (imp.source, imp.target), imp.path, imp.line,
                                   f"deferred import of {imp.target} avoids a module cycle: "
                                   f"{' -> '.join([imp.source, *chain])} would close at import time"))
    return found


def deferrals_inside_subpackage_cycle(graph: Graph) -> list[Import]:
    components = subpackage_cycles(graph, IMPORT_TIME)
    return [imp for imp in graph.imports_of_kind(frozenset({ImportKind.DEFERRED}))
            if any({subpackage_of(imp.source), subpackage_of(imp.target)} <= comp for comp in components)
            and subpackage_of(imp.source) != subpackage_of(imp.target)]


@dataclass(frozen=True)
class PrivateReach(_Located):
    source: str
    target: str
    name: str
    via: str
    path: str
    line: int


@dataclass
class _Scope:
    local: set[str]
    declared_global: set[str]
    imported: set[str]


class _UsageScanner:
    """Finds private-name reaches and writes to another module's globals, one module at a time."""

    def __init__(self, graph: Graph, module: Module):
        self.graph = graph
        self.module = module
        self.bindings = graph.bindings[module.name]
        self.private: list[PrivateReach] = []
        self.writes: list[GlobalWrite] = []

    def scan(self) -> None:
        self._walk(self.module.tree.body, scopes=[])
        for imp in self.graph.imports:
            if imp.source == self.module.name:
                for name in filter(is_private, imp.names):
                    self.private.append(PrivateReach(imp.source, imp.target, name, "import", imp.path, imp.line))

    def _walk(self, body: Iterable[ast.AST], scopes: list[_Scope]) -> None:
        for node in body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                outer = [*node.decorator_list, *node.args.defaults, *(d for d in node.args.kw_defaults if d)]
                self._walk(outer, scopes)
                self._walk(node.body, [*scopes, _function_scope(node)])
                continue
            self._inspect(node, scopes)
            self._walk(ast.iter_child_nodes(node), scopes)

    def _inspect(self, node: ast.AST, scopes: list[_Scope]) -> None:
        if isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Load) and is_private(node.attr):
            target = self._module_of(node.value)
            if target and target != self.module.name:
                self.private.append(PrivateReach(self.module.name, target, node.attr, "attribute",
                                                 self.module.path, node.lineno))
        for target_node in _assignment_targets(node):
            self._record_write_through_target(target_node, node.lineno, scopes)
        if isinstance(node, ast.Call):
            self._record_call(node, scopes)

    def _module_of(self, expr: ast.AST) -> str | None:
        dotted = dotted_name(expr)
        if dotted is None:
            return None
        head, _, rest = dotted.partition(".")
        binding = self.bindings.get(head)
        if binding and binding.attr is None:
            dotted = f"{binding.module}.{rest}" if rest else binding.module
        return dotted if dotted in self.graph.modules else None

    def _global_of(self, expr: ast.AST, scopes: list[_Scope]) -> tuple[str, str] | None:
        if isinstance(expr, ast.Name):
            return self._global_named(expr.id, scopes)
        if isinstance(expr, ast.Attribute):
            owner = self._module_of(expr.value)
            return (owner, expr.attr) if owner else None
        return None

    def _global_named(self, name: str, scopes: list[_Scope]) -> tuple[str, str] | None:
        if any(name in scope.local for scope in scopes):
            return None
        imported_here = any(name in scope.imported for scope in scopes)
        if not imported_here and name in self.graph.module_variables[self.module.name]:
            return self.module.name, name
        binding = self.bindings.get(name)
        if binding and binding.attr and binding.attr in self.graph.module_variables.get(binding.module, {}):
            return binding.module, binding.attr
        return None

    def _record_write_through_target(self, target: ast.AST, line: int,
                                     scopes: list[_Scope]) -> None:
        if isinstance(target, ast.Name):
            if any(target.id in scope.declared_global for scope in scopes):
                self._write(self.module.name, target.id, line, "rebind")
        elif isinstance(target, ast.Attribute):
            owner = self._module_of(target.value)
            if owner:
                self._write(owner, target.attr, line, "rebind")
            elif (ref := self._global_of(target.value, scopes)):
                self._write(*ref, line, "attribute-store")
        elif isinstance(target, ast.Subscript) and (ref := self._global_of(target.value, scopes)):
            self._write(*ref, line, "item-store")

    def _record_call(self, node: ast.Call, scopes: list[_Scope]) -> None:
        func = node.func
        if isinstance(func, ast.Attribute) and func.attr in MUTATING_METHODS:
            if ref := self._global_of(func.value, scopes):
                self._write(*ref, node.lineno, f"{func.attr}()")
        elif isinstance(func, ast.Name) and func.id == "setattr" and len(node.args) >= 2:
            owner = self._module_of(node.args[0])
            name = node.args[1].value if isinstance(node.args[1], ast.Constant) else "?"
            if owner:
                self._write(owner, str(name), node.lineno, "setattr()")

    def _write(self, owner: str, name: str, line: int, how: str) -> None:
        self.writes.append(GlobalWrite(self.module.name, owner, name, self.module.path, line, how))


def _function_scope(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> _Scope:
    args = fn.args
    local = {a.arg for a in (*args.posonlyargs, *args.args, *args.kwonlyargs, args.vararg, args.kwarg) if a}
    declared: set[str] = set()
    imported: set[str] = set()
    stack = list(fn.body)
    while stack:
        node = stack.pop()
        if isinstance(node, ast.Global):
            declared.update(node.names)
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            local.add(node.id)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            imported.update((a.asname or a.name).split(".")[0] for a in node.names)
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
            stack.extend(ast.iter_child_nodes(node))
    return _Scope(local - declared - imported, declared, imported)


def _flatten_targets(target: ast.AST) -> Iterator[ast.AST]:
    if isinstance(target, (ast.Tuple, ast.List)):
        for element in target.elts:
            yield from _flatten_targets(element)
    elif isinstance(target, ast.Starred):
        yield from _flatten_targets(target.value)
    else:
        yield target


def _assignment_targets(node: ast.AST) -> Iterator[ast.AST]:
    if isinstance(node, ast.Assign):
        raw: list[ast.AST] = list(node.targets)
    elif isinstance(node, ast.AugAssign):
        raw = [node.target]
    elif isinstance(node, ast.AnnAssign) and node.value is not None:
        raw = [node.target]
    elif isinstance(node, ast.Delete):
        raw = list(node.targets)
    elif isinstance(node, (ast.For, ast.AsyncFor)):
        raw = [node.target]
    else:
        return
    for target in raw:
        yield from _flatten_targets(target)


def private_reach_violations(graph: Graph) -> list[Violation]:
    private, _ = graph.usage
    return [Violation("private-reach", (r.source, r.target, r.name), r.path, r.line,
                      f"{r.via} of {r.target}.{r.name}: a _private name belongs to its own module")
            for r in private if r.source != r.target]


def foreign_write_violations(graph: Graph) -> list[Violation]:
    _, writes = graph.usage
    return [Violation("foreign-global-write", (w.writer, w.owner, w.name), w.path, w.line,
                      f"{w.how} on {w.owner}.{w.name}: a module's globals are written only by that module")
            for w in writes if w.writer != w.owner]


def _is_mutable_value(value: ast.expr | None) -> bool:
    if isinstance(value, (ast.List, ast.Dict, ast.Set, ast.ListComp, ast.DictComp, ast.SetComp)):
        return True
    if isinstance(value, ast.Call):
        callee = (dotted_name(value.func) or "").rpartition(".")[2]
        return callee in MUTABLE_CONSTRUCTORS or (callee[:1].isupper() and not callee.isupper())
    return False


@dataclass(frozen=True)
class SharedState:
    owner: str
    name: str
    writers: tuple[str, ...]
    writes: tuple[GlobalWrite, ...]


def shared_state(graph: Graph) -> list[SharedState]:
    _, writes = graph.usage
    by_state: dict[tuple[str, str], list[GlobalWrite]] = defaultdict(list)
    for write in writes:
        if write.name in graph.module_variables.get(write.owner, {}):
            by_state[(write.owner, write.name)].append(write)
    states = []
    for (owner, name), group in sorted(by_state.items()):
        writers = tuple(sorted({w.writer for w in group}))
        rebound = any(w.how == "rebind" for w in group)
        if len(writers) > 1 and (rebound or _is_mutable_value(graph.module_variables[owner][name])):
            states.append(SharedState(owner, name, writers, tuple(group)))
    return states


@dataclass(frozen=True)
class ModuleMetrics:
    name: str
    fan_in: int
    fan_out: int
    top_level: int
    deferred: int
    type_checking: int

    @property
    def instability(self) -> float:
        total = self.fan_in + self.fan_out
        return self.fan_out / total if total else 0.0


def _coupling_metrics(graph: Graph, key: Callable[[str], str], names: Iterable[str]) -> list[ModuleMetrics]:
    adj = adjacency(graph.imports, key)
    importers: dict[str, set[str]] = defaultdict(set)
    for source, targets in adj.items():
        for target in targets:
            importers[target].add(source)
    counts = Counter((key(imp.source), imp.kind) for imp in graph.imports if key(imp.source) != key(imp.target))
    return [ModuleMetrics(name, len(importers[name]), len(adj.get(name, ())), counts[(name, ImportKind.TOP_LEVEL)],
                          counts[(name, ImportKind.DEFERRED)], counts[(name, ImportKind.TYPE_CHECKING)])
            for name in sorted(set(names))]


def module_metrics(graph: Graph) -> list[ModuleMetrics]:
    return _coupling_metrics(graph, lambda name: name, graph.modules)


def subpackage_metrics(graph: Graph) -> list[ModuleMetrics]:
    return _coupling_metrics(graph, subpackage_of, (subpackage_of(name) for name in graph.modules))


def subpackage_matrix(graph: Graph) -> dict[str, dict[str, dict[str, int]]]:
    matrix: dict[str, dict[str, dict[str, int]]] = {}
    for imp in graph.imports:
        source, target = subpackage_of(imp.source), subpackage_of(imp.target)
        if source != target:
            cell = matrix.setdefault(source, {}).setdefault(target, {})
            cell[imp.kind.value] = cell.get(imp.kind.value, 0) + 1
    return matrix


def _violation_rows(violations: Iterable[Violation]) -> list[dict[str, object]]:
    return [{"rule": v.rule, "key": list(v.key), "location": v.location, "detail": v.detail} for v in violations]


def build_report(graph: Graph) -> dict[str, object]:
    private, writes = graph.usage
    return {
        "summary": {
            "modules": len(graph.modules),
            "imports": {kind.value: sum(1 for i in graph.imports if i.kind is kind) for kind in ImportKind},
            "dynamic_imports": len(graph.dynamic_imports),
            "unresolved_imports": len(graph.unresolved),
        },
        "subpackage_matrix": subpackage_matrix(graph),
        "cycles": {
            view: {"subpackage": [sorted(c) for c in subpackage_cycles(graph, kinds)],
                   "module": [sorted(c) for c in import_cycles(graph, kinds)]}
            for view, kinds in (("import_time", IMPORT_TIME), ("runtime", RUNTIME), ("with_type_checking", EVERYTHING))
        },
        "cycle_dodging_deferrals": _violation_rows(cycle_dodging_deferrals(graph)),
        "deferrals_inside_subpackage_cycle": [
            {"location": i.location, "source": i.source, "target": i.target}
            for i in deferrals_inside_subpackage_cycle(graph)],
        "module_metrics": [vars(m) | {"instability": round(m.instability, 3)} for m in module_metrics(graph)],
        "subpackage_metrics": [vars(m) | {"instability": round(m.instability, 3)} for m in subpackage_metrics(graph)],
        "private_reaches": [vars(r) | {"location": r.location} for r in private if r.source != r.target],
        "foreign_global_writes": [vars(w) | {"location": w.location} for w in writes if w.writer != w.owner],
        "shared_state": [{"owner": s.owner, "name": s.name, "writers": list(s.writers),
                          "writes": [f"{w.location} {w.writer} {w.how}" for w in s.writes]} for s in shared_state(graph)],
        "dynamic_imports": [vars(d) for d in graph.dynamic_imports],
        "unresolved_imports": [{"source": i.source, "target": i.target, "location": i.location} for i in graph.unresolved],
    }


def _table(headers: list[str], rows: list[list[str]]) -> str:
    widths = [max(len(cell) for cell in column) for column in zip(headers, *rows)]
    lines = ["  ".join(cell.ljust(width) for cell, width in zip(row, widths)).rstrip() for row in (headers, *rows)]
    return "\n".join([lines[0], "  ".join("-" * width for width in widths), *lines[1:]])


def _short(name: str) -> str:
    return name.removeprefix("penna.")


def render_report(report: dict[str, object], top: int) -> str:
    out: list[str] = []
    summary = report["summary"]
    counts = summary["imports"]
    out.append(f"modules {summary['modules']}   imports: top-level {counts['top_level']}, deferred {counts['deferred']}, "
               f"type-checking {counts['type_checking']}   dynamic {summary['dynamic_imports']}   "
               f"unresolved {summary['unresolved_imports']}")

    matrix = report["subpackage_matrix"]
    names = sorted({*matrix, *(t for row in matrix.values() for t in row)})
    cells = []
    for source in names:
        row = [source]
        for target in names:
            cell = matrix.get(source, {}).get(target, {})
            row.append("/".join(str(cell.get(k, 0)) for k in ("top_level", "deferred", "type_checking")) if cell else ".")
        cells.append(row)
    out.append("\nSubpackage dependency matrix (row imports column; top-level/deferred/type-checking import counts)")
    out.append(_table(["from \\ to", *names], cells))

    out.append("\nCycles (strongly connected components)")
    for view, label in (("import_time", "top-level imports only (real import-time cycles)"),
                        ("runtime", "top-level + deferred (cycles that exist at run time)"),
                        ("with_type_checking", "all imports incl. TYPE_CHECKING")):
        cycles = report["cycles"][view]
        out.append(f"  {label}")
        out.append(f"    subpackage cycles: {len(cycles['subpackage'])}")
        out.extend(f"      {' <-> '.join(_short(m) for m in comp)}" for comp in cycles["subpackage"])
        out.append(f"    module cycles: {len(cycles['module'])}")
        out.extend(f"      {len(comp)} modules: {', '.join(_short(m) for m in comp)}" for comp in cycles["module"])

    dodges = report["cycle_dodging_deferrals"]
    out.append(f"\nDeferred imports that dodge a module cycle: {len(dodges)}")
    out.extend(f"  {d['location']}  {d['detail']}" for d in dodges)

    inside = report["deferrals_inside_subpackage_cycle"]
    out.append(f"\nDeferred imports between subpackages that already cycle at import time "
               f"(promoting one adds no subpackage cycle): {len(inside)}")
    out.extend(f"  {d['location']}  {_short(d['source'])} -> {_short(d['target'])}" for d in inside)

    out.append(f"\nPer-subpackage coupling (fan-in/out count other subpackages; instability = out / (in + out))")
    out.append(_table(["subpackage", "fan-in", "fan-out", "instability", "top/def/tc imports out"],
                      [[m["name"], str(m["fan_in"]), str(m["fan_out"]), f"{m['instability']:.2f}",
                        f"{m['top_level']}/{m['deferred']}/{m['type_checking']}"] for m in report["subpackage_metrics"]]))

    metrics = report["module_metrics"]
    out.append(f"\nPer-module coupling, worst {top} by fan-out (distinct modules imported)")
    worst = sorted(metrics, key=lambda m: (-m["fan_out"], -m["fan_in"], m["name"]))[:top]
    out.append(_table(["module", "fan-in", "fan-out", "instability", "top/def/tc imports"],
                      [[_short(m["name"]), str(m["fan_in"]), str(m["fan_out"]), f"{m['instability']:.2f}",
                        f"{m['top_level']}/{m['deferred']}/{m['type_checking']}"] for m in worst]))
    out.append(f"\nPer-module coupling, worst {top} by fan-in (distinct importers)")
    busiest = sorted(metrics, key=lambda m: (-m["fan_in"], -m["fan_out"], m["name"]))[:top]
    out.append(_table(["module", "fan-in", "fan-out", "instability"],
                      [[_short(m["name"]), str(m["fan_in"]), str(m["fan_out"]), f"{m['instability']:.2f}"] for m in busiest]))

    private = report["private_reaches"]
    out.append(f"\nImports of another module's _private names: {len(private)}")
    out.extend(f"  {r['location']}  {_short(r['source'])} -> {_short(r['target'])}.{r['name']} ({r['via']})" for r in private)

    foreign = report["foreign_global_writes"]
    out.append(f"\nWrites to another module's globals (monkeypatching or mutation): {len(foreign)}")
    out.extend(f"  {w['location']}  {_short(w['writer'])} -> {_short(w['owner'])}.{w['name']} ({w['how']})" for w in foreign)

    shared = report["shared_state"]
    out.append(f"\nShared mutable module-level state written from more than one module: {len(shared)}")
    for state in shared:
        out.append(f"  {_short(state['owner'])}.{state['name']}  writers: {', '.join(_short(w) for w in state['writers'])}")
        out.extend(f"    {w}" for w in state["writes"])

    dynamic = report["dynamic_imports"]
    out.append(f"\nDynamic imports the graph cannot resolve: {len(dynamic)}")
    out.extend(f"  {d['path']}:{d['line']}  {d['expression']}" for d in dynamic)

    unresolved = report["unresolved_imports"]
    out.append(f"\nImports of penna modules that do not exist: {len(unresolved)}")
    out.extend(f"  {i['location']}  {i['source']} -> {i['target']}" for i in unresolved)
    return "\n".join(out)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Import-coupling report for src/penna")
    parser.add_argument("--json", action="store_true", help="print the full report as JSON")
    parser.add_argument("--top", type=int, default=12, help="rows in the per-module tables (default 12)")
    parser.add_argument("--package", type=Path, default=PKG, help="package directory to analyse (default src/penna)")
    args = parser.parse_args(argv)
    report = build_report(build_graph(args.package.resolve(), ROOT))
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    print(json.dumps(report, indent=2) if args.json else render_report(report, args.top))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
