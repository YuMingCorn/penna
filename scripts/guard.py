"""Single-pass AST architecture, dynamic-dispatch, and code-quality guardrail for penna.

Usage:
    python scripts/guard.py [--with-mypy-cli] [--strict-stale] [--json]
    python scripts/guard.py --init-baseline [--with-mypy-cli]
    python scripts/guard.py --tighten [--with-mypy-cli]
"""

from __future__ import annotations

import argparse
import ast
import builtins
import io
import json
import re
import subprocess
import symtable
import sys
import tokenize
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_BASELINE_PATH = REPO_ROOT / "scripts" / "arch_baseline.json"

DOMAIN_SUBPKGS: tuple[str, ...] = (
    "runtime",
    "model",
    "context",
    "permission",
    "task",
    "tools",
    "trace",
    "sandbox",
    "web",
    "cli",
)
ALL_SUBPKGS: tuple[str, ...] = ("config", "utils", *DOMAIN_SUBPKGS)

SUBPACKAGE_ALLOWLIST: dict[str, frozenset[str]] = {
    "config": frozenset(),
    "utils": frozenset({"config"}),
    "sandbox": frozenset({"config", "utils"}),
    "task": frozenset({"config", "utils"}),
    "model": frozenset({"config", "utils"}),
    "trace": frozenset({"config", "model", "utils"}),
    "context": frozenset({"config", "model", "trace", "utils"}),
    "tools": frozenset({"config", "context", "sandbox", "task", "utils"}),
    "permission": frozenset({"config", "context", "model", "sandbox", "tools", "utils"}),
    "runtime": frozenset(
        {"config", "context", "model", "permission", "sandbox", "task", "tools", "trace", "utils"}
    ),
    "web": frozenset(
        {
            "config",
            "context",
            "model",
            "permission",
            "runtime",
            "sandbox",
            "task",
            "tools",
            "trace",
            "utils",
        }
    ),
    "cli": frozenset(
        {
            "config",
            "context",
            "model",
            "permission",
            "runtime",
            "sandbox",
            "task",
            "tools",
            "trace",
            "utils",
            "web",
        }
    ),
}

OS_ENVIRON_ALLOWED_FULL: frozenset[str] = frozenset(
    {"config/primitives.py", "config/sources.py", "context/config.py"}
)
OS_ENVIRON_SETDEFAULT_ONLY: frozenset[str] = frozenset({"utils/shell.py"})

RENDER_FORBIDDEN_IMPORTS: frozenset[str] = frozenset(
    {
        "penna.cli.app",
        "penna.cli.interactive",
        "penna.cli.screen",
        "penna.cli.panels.panel",
        "penna.cli.panels.model",
        "penna.cli.panels.activity",
        "penna.cli.panels.plugins",
        "penna.cli.panels.memory",
    }
)

STRICT_ZERO_DEFERRED_PREFIXES: tuple[str, ...] = ("runtime/", "cli/commands/", "cli/render/")

# Static lazy-export package barrels whose _LAZY_IMPORTS tables are verified in _check_static_lazy_maps.
LAZY_BARREL_MODULES: frozenset[str] = frozenset(
    {
        "model/__init__.py",
        "runtime/agent/__init__.py",
        "tools/files/__init__.py",
    }
)

CONTROL_CHAR_RE = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
E2E_FORBIDDEN_MOCK_RE = re.compile(
    r"\b(FakeModel|SimpleNamespace|MagicMock|AsyncMock|unittest\.mock|monkeypatch)\b"
)
NOQA_CODE_RE = re.compile(r"#\s*noqa(?:\s*:\s*([A-Z0-9,\s]+))?(.*)$", re.IGNORECASE)
NOQA_REASON_RE = re.compile(r"(?:#|\(|--|-\s+|\s+reason\s*:|\s+\S{3,})", re.IGNORECASE)
HARDCODED_SECRET_RE = re.compile(
    r"(?:sk-[A-Za-z0-9]{20,}|ghp_[A-Za-z0-9]{30,}|AKIA[0-9A-Z]{16}|-----BEGIN [A-Z ]*PRIVATE KEY-----)"
)
SQL_VERB_RE = re.compile(r"\b(?:SELECT|INSERT|UPDATE|DELETE|DROP|ALTER)\b", re.IGNORECASE)
MYPY_ERROR_RE = re.compile(r"^([^:]+):(\d+):\s+error:")
REQUIRED_WAIVER_KEYS: frozenset[str] = frozenset({"rule", "target", "owner", "reason", "expires_at"})

OVERSIZED_MODULE_LINE_CAP: int = 1500
HIGH_FANOUT_MODULE_CAP: int = 20
WEB_OVERSIZED_FILE_LINE_CAP: int = 800
MAX_CODE_LINE_LEN: int = 200

RATCHET_BUCKETS: tuple[str, ...] = (
    "deferred_imports",
    "dynamic_imports",
    "dunder_getattr",
    "globals_locals",
    "private_dyn_attr",
    "dynamic_attr_key",
    "any_usage",
    "cast_usage",
    "noqa_unjustified",
    "broad_except",
    "silent_except_pass",
    "assert_in_src",
    "missing_module_docstrings",
    "oversized_modules",
    "high_fanout_modules",
    "web_oversized_files",
)

STRICT_STALE_BUCKETS: frozenset[str] = frozenset({"complexity_cc", "private_dyn_attr"})


@dataclass(frozen=True)
class Violation:
    rule_id: str
    location: str
    message: str
    hint: str


@dataclass(frozen=True)
class ParsedModule:
    path: Path
    rel_posix: str
    mod_name: str
    subpkg: str
    pkg_parts: tuple[str, ...]
    source: str
    tree: ast.Module


@dataclass
class ScanMetrics:
    subpkg_graph: dict[str, set[str]] = field(default_factory=lambda: defaultdict(set))
    subpkg_details: dict[tuple[str, str], list[str]] = field(default_factory=lambda: defaultdict(list))
    mod_graph: dict[str, set[str]] = field(default_factory=dict)
    complexity_cc: dict[str, int] = field(default_factory=dict)
    buckets: dict[str, dict[str, int]] = field(
        default_factory=lambda: {bucket: defaultdict(int) for bucket in RATCHET_BUCKETS}
    )
    bucket_locations: dict[str, dict[str, list[str]]] = field(
        default_factory=lambda: {bucket: defaultdict(list) for bucket in RATCHET_BUCKETS}
    )
    hard_violations: list[Violation] = field(default_factory=list)


@dataclass
class GuardReport:
    violations: list[Violation] = field(default_factory=list)
    stale_ceilings: list[str] = field(default_factory=list)
    files_scanned: int = 0

    @property
    def ok(self) -> bool:
        return not self.violations


def _json_dict(raw: object, context: str) -> dict[str, object]:
    if not isinstance(raw, dict):
        raise ValueError(f"{context}: expected JSON object")
    out: dict[str, object] = {}
    for k, v in raw.items():
        if not isinstance(k, str):
            raise ValueError(f"{context}: non-string key {k!r}")
        out[k] = v
    return out


def _int_map(raw: object, context: str) -> dict[str, int]:
    obj = _json_dict(raw, context)
    out: dict[str, int] = {}
    for k, v in obj.items():
        if isinstance(v, bool) or not isinstance(v, int):
            raise ValueError(f"{context}.{k}: expected int, got {type(v).__name__}")
        out[k] = v
    return out


def _waiver_list(raw: object, context: str) -> list[dict[str, str]]:
    if not isinstance(raw, list):
        raise ValueError(f"{context}: expected JSON list")
    out: list[dict[str, str]] = []
    for idx, item in enumerate(raw):
        obj = _json_dict(item, f"{context}[{idx}]")
        entry: dict[str, str] = {}
        for k, v in obj.items():
            if not isinstance(v, str):
                raise ValueError(f"{context}[{idx}].{k}: expected string")
            entry[k] = v
        out.append(entry)
    return out


@dataclass
class Baseline:
    schema_version: int
    complexity_cap: int
    complexity_cc: dict[str, int]
    waivers: list[dict[str, str]]
    buckets: dict[str, dict[str, int]]
    mypy_cli_errors: dict[str, int]
    startup_budgets: dict[str, object]

    def to_json_dict(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "schema_version": self.schema_version,
            "complexity_cap": self.complexity_cap,
            "complexity_cc": dict(sorted(self.complexity_cc.items())),
            "waivers": self.waivers,
        }
        for name in RATCHET_BUCKETS:
            payload[name] = dict(sorted(self.buckets.get(name, {}).items()))
        payload["mypy_cli_errors"] = dict(sorted(self.mypy_cli_errors.items()))
        payload["startup_budgets"] = self.startup_budgets
        return payload


def load_baseline(path: Path) -> Baseline:
    with path.open("r", encoding="utf-8") as fh:
        raw: object = json.load(fh)
    root = _json_dict(raw, str(path))
    version = root.get("schema_version", 1)
    if isinstance(version, bool) or not isinstance(version, int):
        raise ValueError(f"{path}: schema_version must be an int")
    cap = root.get("complexity_cap", 40)
    if isinstance(cap, bool) or not isinstance(cap, int):
        raise ValueError(f"{path}: complexity_cap must be an int")
    buckets: dict[str, dict[str, int]] = {}
    for name in RATCHET_BUCKETS:
        buckets[name] = _int_map(root.get(name, {}), f"{path}.{name}")
    startup_raw = root.get("startup_budgets", {})
    startup_budgets = _json_dict(startup_raw, f"{path}.startup_budgets")
    return Baseline(
        schema_version=version,
        complexity_cap=cap,
        complexity_cc=_int_map(root.get("complexity_cc", {}), f"{path}.complexity_cc"),
        waivers=_waiver_list(root.get("waivers", []), f"{path}.waivers"),
        buckets=buckets,
        mypy_cli_errors=_int_map(root.get("mypy_cli_errors", {}), f"{path}.mypy_cli_errors"),
        startup_budgets=startup_budgets,
    )


def save_baseline(path: Path, baseline: Baseline) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(baseline.to_json_dict(), indent=2, ensure_ascii=False) + "\n"
    with path.open("w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)


def parse_penna_modules(pkg_dir: Path) -> list[ParsedModule]:
    modules: list[ParsedModule] = []
    for py in sorted(pkg_dir.rglob("*.py")):
        rel = py.relative_to(pkg_dir)
        rel_posix = rel.as_posix()
        parts = ["penna", *rel.with_suffix("").parts]
        if parts[-1] == "__init__":
            parts = parts[:-1]
        mod_name = ".".join(parts)
        subpkg = "<root>" if len(rel.parts) == 1 else parts[1]
        pkg_parts = tuple(parts if py.name == "__init__.py" else parts[:-1])
        source = py.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(py))
        modules.append(
            ParsedModule(
                path=py,
                rel_posix=rel_posix,
                mod_name=mod_name,
                subpkg=subpkg,
                pkg_parts=pkg_parts,
                source=source,
                tree=tree,
            )
        )
    return modules


def _exclusive_cc(func: ast.FunctionDef | ast.AsyncFunctionDef) -> int:
    cc = 1

    def walk_body(nodes: list[ast.AST]) -> None:
        nonlocal cc
        for node in nodes:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            if isinstance(
                node, (ast.If, ast.For, ast.AsyncFor, ast.While, ast.ExceptHandler, ast.IfExp)
            ):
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


def _tarjan_sccs(graph: dict[str, set[str]]) -> list[list[str]]:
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

    for node in sorted(graph):
        if node not in indices:
            strongconnect(node)
    return sccs


def _resolve_mod_targets(target: str, imported_names: list[str], all_mods: set[str]) -> list[str]:
    found = [f"{target}.{name}" for name in imported_names if f"{target}.{name}" in all_mods]
    if not found:
        cur = target
        while cur and cur not in all_mods and "." in cur:
            cur = cur.rsplit(".", 1)[0]
        if cur in all_mods:
            found.append(cur)
    return found


def _record_bucket(metrics: ScanMetrics, bucket: str, key: str, location: str) -> None:
    metrics.buckets[bucket][key] += 1
    metrics.bucket_locations[bucket][key].append(location)


def _scan_comments_and_chars(mod: ParsedModule, metrics: ScanMetrics) -> None:
    for line_no, line in enumerate(mod.source.splitlines(), 1):
        if CONTROL_CHAR_RE.search(line):
            metrics.hard_violations.append(
                Violation(
                    rule_id="layout.control_chars",
                    location=f"src/penna/{mod.rel_posix}:{line_no}",
                    message="raw control character in Python source",
                    hint="Escape control characters (e.g. \\x1b) instead of embedding raw bytes.",
                )
            )
    low_src = mod.source.lower()
    if "noqa" not in low_src and "type: ignore" not in low_src:
        return
    for tok in tokenize.generate_tokens(io.StringIO(mod.source).readline):
        if tok.type != tokenize.COMMENT:
            continue
        comment = tok.string.strip()
        low = comment.lower()
        loc = f"src/penna/{mod.rel_posix}:{tok.start[0]}"
        if "type: ignore" in low:
            metrics.hard_violations.append(
                Violation(
                    rule_id="quality.forbidden_suppressions",
                    location=loc,
                    message=f"disallowed suppression {comment!r}",
                    hint="Fix the underlying type annotation instead of suppressing with type: ignore.",
                )
            )
        if "noqa: e731" in low or "noqa: f401" in low:
            metrics.hard_violations.append(
                Violation(
                    rule_id="quality.forbidden_suppressions",
                    location=loc,
                    message=f"disallowed suppression {comment!r}",
                    hint="Replace lambda assignment or unused import instead of suppressing.",
                )
            )
        m = NOQA_CODE_RE.search(comment)
        if m:
            codes = (m.group(1) or "").strip()
            trailing = (m.group(2) or "").strip()
            if not codes:
                metrics.hard_violations.append(
                    Violation(
                        rule_id="quality.bare_noqa",
                        location=loc,
                        message=f"bare '# noqa' without error code: {comment!r}",
                        hint="Specify an explicit error code and a reason note, or fix the warning.",
                    )
                )
            elif not NOQA_REASON_RE.search(trailing):
                _record_bucket(metrics, "noqa_unjustified", mod.rel_posix, f"{loc} {comment}")


def _scan_packed_lines(mod: ParsedModule, metrics: ScanMetrics) -> None:
    lines = mod.source.splitlines()
    max_token_span: dict[int, int] = {}
    for tok in tokenize.generate_tokens(io.StringIO(mod.source).readline):
        if tok.type not in (tokenize.STRING, tokenize.COMMENT):
            continue
        start_line, start_col = tok.start
        end_line, end_col = tok.end
        if start_line == end_line:
            span = end_col - start_col
            if span > max_token_span.get(start_line, 0):
                max_token_span[start_line] = span
        else:
            for ln in range(start_line, end_line + 1):
                if ln == start_line:
                    span = len(lines[ln - 1]) - start_col
                elif ln == end_line:
                    span = end_col
                else:
                    span = len(lines[ln - 1])
                if span > max_token_span.get(ln, 0):
                    max_token_span[ln] = span
    for line_no, line in enumerate(lines, 1):
        effective_len = len(line) - max_token_span.get(line_no, 0)
        if effective_len > MAX_CODE_LINE_LEN:
            metrics.hard_violations.append(
                Violation(
                    rule_id="quality.packed_lines",
                    location=f"src/penna/{mod.rel_posix}:{line_no}",
                    message=f"code line length {len(line)} exceeds {MAX_CODE_LINE_LEN} chars (excluding string/comment lines)",
                    hint="Wrap the expression across multiple lines instead of packing code onto one line.",
                )
            )


def _scan_module_docstring(mod: ParsedModule, metrics: ScanMetrics) -> None:
    if not mod.source.strip() or ast.get_docstring(mod.tree):
        return
    _record_bucket(metrics, "missing_module_docstrings", mod.rel_posix, f"src/penna/{mod.rel_posix}:1")


def _scan_os_environ(mod: ParsedModule, metrics: ScanMetrics) -> None:
    if mod.rel_posix in OS_ENVIRON_ALLOWED_FULL:
        return
    allowed_env_nodes: set[int] = set()
    if mod.rel_posix in OS_ENVIRON_SETDEFAULT_ONLY:
        for node in ast.walk(mod.tree):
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

    for node in ast.walk(mod.tree):
        if isinstance(node, ast.ImportFrom) and node.module == "os":
            for alias in node.names:
                if alias.name in ("environ", "getenv"):
                    metrics.hard_violations.append(
                        Violation(
                            rule_id="boundary.os_environ",
                            location=f"src/penna/{mod.rel_posix}:{node.lineno}",
                            message=f"imports os.{alias.name} outside config boundary",
                            hint="Read environment values through penna.config.primitives helpers.",
                        )
                    )
        elif (
            isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Name)
            and node.value.id == "os"
            and node.attr in ("environ", "getenv")
            and id(node) not in allowed_env_nodes
        ):
            metrics.hard_violations.append(
                Violation(
                    rule_id="boundary.os_environ",
                    location=f"src/penna/{mod.rel_posix}:{node.lineno}",
                    message=f"accesses os.{node.attr} outside config boundary",
                    hint="Read environment values through penna.config.primitives helpers.",
                )
            )


def _scan_cli_render_boundary(mod: ParsedModule, metrics: ScanMetrics) -> None:
    if not mod.rel_posix.startswith("cli/render/"):
        return

    def is_forbidden(target: str) -> bool:
        return any(target == item or target.startswith(item + ".") for item in RENDER_FORBIDDEN_IMPORTS)

    for node in ast.walk(mod.tree):
        if not isinstance(node, (ast.ImportFrom, ast.Import)):
            continue
        targets: list[str] = []
        if isinstance(node, ast.ImportFrom):
            if node.level > 0:
                base = list(mod.pkg_parts[: len(mod.pkg_parts) - (node.level - 1)])
                mod_target = ".".join(base + (node.module.split(".") if node.module else []))
            else:
                mod_target = node.module or ""
            if mod_target:
                targets.append(mod_target)
                for alias in node.names:
                    if alias.name != "*":
                        targets.append(f"{mod_target}.{alias.name}")
        else:
            targets.extend(alias.name for alias in node.names)
        for tgt in targets:
            if is_forbidden(tgt):
                metrics.hard_violations.append(
                    Violation(
                        rule_id="boundary.cli_render",
                        location=f"src/penna/{mod.rel_posix}:{node.lineno}",
                        message=f"cli/render imports forbidden high-level module {tgt}",
                        hint="Pass structured view data or callbacks into cli/render instead of importing panels/app.",
                    )
                )
                break


def _scan_imports_and_deferred(
    mod: ParsedModule, all_mods: set[str], non_empty_mods: set[str], metrics: ScanMetrics
) -> None:
    if mod.subpkg != "<root>":
        metrics.subpkg_graph.setdefault(mod.subpkg, set())
    metrics.mod_graph.setdefault(mod.mod_name, set())

    def walk_runtime(stmts: list[ast.stmt], in_scope: bool) -> None:
        for node in stmts:
            if (
                isinstance(node, ast.If)
                and isinstance(node.test, ast.Name)
                and node.test.id == "TYPE_CHECKING"
            ):
                continue
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                walk_runtime(node.body, True)
                continue
            if isinstance(node, ast.ImportFrom):
                if node.level > 0:
                    base = list(mod.pkg_parts[: len(mod.pkg_parts) - (node.level - 1)])
                    target_parts = base + (node.module.split(".") if node.module else [])
                elif node.module and (node.module == "penna" or node.module.startswith("penna.")):
                    target_parts = node.module.split(".")
                else:
                    target_parts = []
                if target_parts and target_parts[0] == "penna":
                    loc = f"src/penna/{mod.rel_posix}:{node.lineno}"
                    if in_scope:
                        _record_bucket(metrics, "deferred_imports", mod.rel_posix, loc)
                    if len(target_parts) >= 2 and mod.subpkg != "<root>":
                        dst_sp = target_parts[1]
                        if dst_sp != mod.subpkg and dst_sp not in ("__init__", "__main__"):
                            metrics.subpkg_graph[mod.subpkg].add(dst_sp)
                            metrics.subpkg_details[(mod.subpkg, dst_sp)].append(loc)
                    tgt = ".".join(target_parts)
                    names = [a.name for a in node.names if a.name != "*"]
                    for dst_mod in _resolve_mod_targets(tgt, names, all_mods):
                        if dst_mod != mod.mod_name:
                            metrics.mod_graph[mod.mod_name].add(dst_mod)
                    if tgt in non_empty_mods and tgt != mod.mod_name:
                        metrics.mod_graph[mod.mod_name].add(tgt)
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == "penna" or alias.name.startswith("penna."):
                        loc = f"src/penna/{mod.rel_posix}:{node.lineno}"
                        if in_scope:
                            _record_bucket(metrics, "deferred_imports", mod.rel_posix, loc)
                        parts = alias.name.split(".")
                        if len(parts) >= 2 and mod.subpkg != "<root>":
                            dst_sp = parts[1]
                            if dst_sp != mod.subpkg and dst_sp not in ("__init__", "__main__"):
                                metrics.subpkg_graph[mod.subpkg].add(dst_sp)
                                metrics.subpkg_details[(mod.subpkg, dst_sp)].append(loc)
                        for dst_mod in _resolve_mod_targets(alias.name, [], all_mods):
                            if dst_mod != mod.mod_name:
                                metrics.mod_graph[mod.mod_name].add(dst_mod)
            for field_name in ("body", "orelse", "finalbody"):
                children = getattr(node, field_name, None)
                if isinstance(children, list):
                    walk_runtime(children, in_scope)
            if isinstance(node, (ast.Try, ast.TryStar)):
                for handler in node.handlers:
                    walk_runtime(handler.body, in_scope)
            if isinstance(node, ast.Match):
                for case in node.cases:
                    walk_runtime(case.body, in_scope)

    walk_runtime(mod.tree.body, False)

    for node in ast.walk(mod.tree):
        if isinstance(node, ast.ImportFrom) and (
            node.level > 0
            or (node.module is not None and (node.module == "penna" or node.module.startswith("penna.")))
        ):
            for alias in node.names:
                if alias.name.startswith("_") and not alias.name.startswith("__"):
                    metrics.hard_violations.append(
                        Violation(
                            rule_id="boundary.private_imports",
                            location=f"src/penna/{mod.rel_posix}:{node.lineno}",
                            message=f"imports private symbol {alias.name!r} from {node.module or '.'}",
                            hint="Promote the symbol to a public contract or move shared logic to a lower module.",
                        )
                    )
                elif (
                    alias.asname is not None
                    and alias.asname.startswith("_")
                    and not alias.asname.startswith("__")
                ):
                    metrics.hard_violations.append(
                        Violation(
                            rule_id="boundary.private_import_alias",
                            location=f"src/penna/{mod.rel_posix}:{node.lineno}",
                            message=(
                                f"aliases internal export {alias.name!r} to private name {alias.asname!r} "
                                f"from {node.module or '.'}"
                            ),
                            hint="Import the symbol under its canonical public name (or a non-private module alias on collision).",
                        )
                    )
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if (
                    (alias.name == "penna" or alias.name.startswith("penna."))
                    and alias.asname is not None
                    and alias.asname.startswith("_")
                    and not alias.asname.startswith("__")
                ):
                    metrics.hard_violations.append(
                        Violation(
                            rule_id="boundary.private_import_alias",
                            location=f"src/penna/{mod.rel_posix}:{node.lineno}",
                            message=f"aliases internal module {alias.name!r} to private name {alias.asname!r}",
                            hint="Import the module under a canonical public alias without a leading underscore.",
                        )
                    )


def _call_name(call: ast.Call) -> str:
    if isinstance(call.func, ast.Name):
        return call.func.id
    if isinstance(call.func, ast.Attribute):
        if isinstance(call.func.value, ast.Name):
            return f"{call.func.value.id}.{call.func.attr}"
        return call.func.attr
    return ""


def _is_sql_dynamic_expr(expr: ast.expr) -> bool:
    if isinstance(expr, ast.JoinedStr):
        text = "".join(
            part.value for part in expr.values if isinstance(part, ast.Constant) and isinstance(part.value, str)
        )
        return bool(SQL_VERB_RE.search(text))
    if isinstance(expr, ast.BinOp) and isinstance(expr.op, (ast.Add, ast.Mod)):
        if isinstance(expr.left, ast.Constant) and isinstance(expr.left.value, str):
            return bool(SQL_VERB_RE.search(expr.left.value))
    if isinstance(expr, ast.Call) and isinstance(expr.func, ast.Attribute) and expr.func.attr == "format":
        if isinstance(expr.func.value, ast.Constant) and isinstance(expr.func.value.value, str):
            return bool(SQL_VERB_RE.search(expr.func.value.value))
    return False


_BARE_ANY_WRAPPERS = frozenset({"Optional", "Union", "Annotated", "Final", "ClassVar"})


def _is_bare_any_annotation(expr: ast.expr | None) -> bool:
    """Return True when an annotation is bare Any (including Optional/Union/Final/ClassVar/Annotated wrappers)."""
    if expr is None:
        return False
    if isinstance(expr, ast.Name) and expr.id == "Any":
        return True
    if isinstance(expr, ast.Attribute) and expr.attr == "Any":
        return True
    if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
        try:
            parsed = ast.parse(expr.value, mode="eval").body
        except SyntaxError:
            return False
        return _is_bare_any_annotation(parsed)
    if isinstance(expr, ast.BinOp) and isinstance(expr.op, ast.BitOr):
        return _is_bare_any_annotation(expr.left) or _is_bare_any_annotation(expr.right)
    if isinstance(expr, ast.Subscript):
        base = expr.value
        base_name = (
            base.id
            if isinstance(base, ast.Name)
            else (base.attr if isinstance(base, ast.Attribute) else "")
        )
        if base_name in _BARE_ANY_WRAPPERS:
            sl = expr.slice
            if isinstance(sl, ast.Tuple):
                if base_name == "Annotated":
                    return bool(sl.elts) and _is_bare_any_annotation(sl.elts[0])
                return any(_is_bare_any_annotation(elt) for elt in sl.elts)
            return _is_bare_any_annotation(sl)
    return False


def _scan_ast_quality_and_magic(mod: ParsedModule, metrics: ScanMetrics) -> None:
    is_lazy_barrel = mod.rel_posix in LAZY_BARREL_MODULES

    def visit_complexity(node: ast.AST, prefix: str) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.ClassDef):
                visit_complexity(child, f"{prefix}{child.name}.")
            elif isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                qname = f"{prefix}{child.name}"
                metrics.complexity_cc[f"{mod.rel_posix}::{qname}"] = _exclusive_cc(child)
                visit_complexity(child, f"{qname}.")
            else:
                visit_complexity(child, prefix)

    visit_complexity(mod.tree, "")

    for node in ast.walk(mod.tree):
        lineno = node.lineno if isinstance(node, (ast.stmt, ast.expr, ast.excepthandler)) else 1
        loc = f"src/penna/{mod.rel_posix}:{lineno}"

        if isinstance(node, ast.Name) and node.id == "Any":
            _record_bucket(metrics, "any_usage", mod.rel_posix, loc)
        elif isinstance(node, ast.Attribute) and node.attr == "Any":
            _record_bucket(metrics, "any_usage", mod.rel_posix, loc)

        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            if HARDCODED_SECRET_RE.search(node.value):
                metrics.hard_violations.append(
                    Violation(
                        rule_id="security.hardcoded_secret",
                        location=loc,
                        message="string literal matches high-confidence secret pattern",
                        hint="Load secrets from environment variables via penna.config.primitives.",
                    )
                )

        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for arg in (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs):
                if _is_bare_any_annotation(arg.annotation):
                    metrics.hard_violations.append(
                        Violation(
                            rule_id="quality.bare_any",
                            location=f"src/penna/{mod.rel_posix}:{arg.lineno}",
                            message=f"parameter {arg.arg!r} of {node.name!r} uses explicit bare Any",
                            hint="Use a concrete type, Protocol, TypeVar, or object + isinstance narrowing.",
                        )
                    )
            if _is_bare_any_annotation(node.returns):
                metrics.hard_violations.append(
                    Violation(
                        rule_id="quality.bare_any",
                        location=loc,
                        message=f"return type of {node.name!r} uses explicit bare Any",
                        hint="Use a concrete type, Protocol, TypeVar, or object instead of bare Any.",
                    )
                )
            if node.name == "__getattribute__" or (node.name == "__getattr__" and not is_lazy_barrel):
                _record_bucket(metrics, "dunder_getattr", mod.rel_posix, f"{loc} {node.name}")
            for default in list(node.args.defaults) + [
                d for d in node.args.kw_defaults if d is not None
            ]:
                if isinstance(default, (ast.List, ast.Dict, ast.Set)):
                    metrics.hard_violations.append(
                        Violation(
                            rule_id="quality.mutable_default",
                            location=loc,
                            message=f"function {node.name!r} uses mutable default argument",
                            hint="Default to None and allocate inside the function body.",
                        )
                    )

        if isinstance(node, ast.AnnAssign) and _is_bare_any_annotation(node.annotation):
            target_label = ast.unparse(node.target)
            metrics.hard_violations.append(
                Violation(
                    rule_id="quality.bare_any",
                    location=loc,
                    message=f"annotated assignment {target_label!r} uses explicit bare Any",
                    hint="Use a concrete type, Protocol, or object instead of bare Any.",
                )
            )

        if isinstance(node, ast.Assert):
            _record_bucket(metrics, "assert_in_src", mod.rel_posix, loc)

        if isinstance(node, ast.ExceptHandler):
            if node.type is None:
                metrics.hard_violations.append(
                    Violation(
                        rule_id="quality.bare_except",
                        location=loc,
                        message="bare 'except:' swallows SystemExit and KeyboardInterrupt",
                        hint="Catch specific exception types that you explicitly handle.",
                    )
                )
            elif isinstance(node.type, ast.Name) and node.type.id in ("Exception", "BaseException"):
                _record_bucket(
                    metrics, "broad_except", mod.rel_posix, f"{loc} except {node.type.id}"
                )
                if len(node.body) == 1 and isinstance(node.body[0], (ast.Pass, ast.Continue)):
                    _record_bucket(
                        metrics,
                        "silent_except_pass",
                        mod.rel_posix,
                        f"{loc} except {node.type.id}: {type(node.body[0]).__name__.lower()}",
                    )

        if isinstance(node, ast.Call):
            fn = _call_name(node)
            if fn in ("cast", "typing.cast"):
                _record_bucket(metrics, "cast_usage", mod.rel_posix, loc)
            if fn == "__import__" or (
                fn in ("import_module", "importlib.import_module") and not is_lazy_barrel
            ):
                _record_bucket(metrics, "dynamic_imports", mod.rel_posix, f"{loc} {fn}")
            if fn in ("globals", "locals"):
                _record_bucket(metrics, "globals_locals", mod.rel_posix, f"{loc} {fn}")
            if fn in ("eval", "exec", "pickle.loads", "pickle.load"):
                metrics.hard_violations.append(
                    Violation(
                        rule_id="security.dangerous_calls",
                        location=loc,
                        message=f"forbidden dangerous call {fn!r}",
                        hint="Use safe structured parsers (json, ast.literal_eval) instead.",
                    )
                )
            if (
                isinstance(node.func, ast.Attribute)
                and node.func.attr == "execute"
                and node.args
                and _is_sql_dynamic_expr(node.args[0])
            ):
                metrics.hard_violations.append(
                    Violation(
                        rule_id="security.sql_injection",
                        location=loc,
                        message="dynamic string construction passed to .execute()",
                        hint="Use parameterized SQL queries instead of string formatting.",
                    )
                )
            for kw in node.keywords:
                if kw.arg == "shell" and isinstance(kw.value, ast.Constant) and kw.value.value is True:
                    metrics.hard_violations.append(
                        Violation(
                            rule_id="security.shell_true",
                            location=loc,
                            message="forbidden shell=True subprocess call",
                            hint="Pass an explicit argv sequence without shell=True.",
                        )
                    )
                if kw.arg == "verify" and isinstance(kw.value, ast.Constant) and kw.value.value is False:
                    metrics.hard_violations.append(
                        Violation(
                            rule_id="security.ssl_verify_false",
                            location=loc,
                            message="forbidden verify=False disabling TLS verification",
                            hint="Keep TLS certificate verification enabled.",
                        )
                    )
            if fn in ("getattr", "setattr", "hasattr", "delattr"):
                is_const = (
                    len(node.args) >= 2
                    and isinstance(node.args[1], ast.Constant)
                    and isinstance(node.args[1].value, str)
                )
                if is_const:
                    attr_node = node.args[1]
                    if isinstance(attr_node, ast.Constant) and isinstance(attr_node.value, str):
                        attr = attr_node.value
                        if attr.startswith("_") and not attr.startswith("__"):
                            key = f"{mod.rel_posix}::{attr}"
                            _record_bucket(
                                metrics, "private_dyn_attr", key, f"{loc} {fn}(..., {attr!r})"
                            )
                else:
                    if not (fn == "getattr" and is_lazy_barrel):
                        _record_bucket(metrics, "dynamic_attr_key", mod.rel_posix, f"{loc} {fn}")


def _extract_exported_symbols(mod: ParsedModule) -> set[str]:
    """Collect symbols statically defined, imported, or declared in __all__/_EXPORT_MAP/_LAZY_IMPORTS."""
    symbols: set[str] = set()
    for node in mod.tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            symbols.add(node.name)
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    symbols.add(target.id)
                    if target.id == "__all__" and isinstance(node.value, (ast.List, ast.Tuple)):
                        for elt in node.value.elts:
                            if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
                                symbols.add(elt.value)
                    if target.id in ("_EXPORT_MAP", "_LAZY_IMPORTS", "_LAZY") and isinstance(
                        node.value, ast.Dict
                    ):
                        for k in node.value.keys:
                            if isinstance(k, ast.Constant) and isinstance(k.value, str):
                                symbols.add(k.value)
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            symbols.add(node.target.id)
            if node.target.id in ("_EXPORT_MAP", "_LAZY_IMPORTS", "_LAZY") and isinstance(
                node.value, ast.Dict
            ):
                for k in node.value.keys:
                    if isinstance(k, ast.Constant) and isinstance(k.value, str):
                        symbols.add(k.value)
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.name != "*":
                    symbols.add(alias.asname or alias.name)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                symbols.add(alias.asname or alias.name.split(".")[0])
        elif isinstance(node, ast.If):
            for sub in node.body:
                if isinstance(sub, ast.ImportFrom):
                    for alias in sub.names:
                        if alias.name != "*":
                            symbols.add(alias.asname or alias.name)
    return symbols


def _find_top_assignment(tree: ast.Module, name: str) -> tuple[int, ast.expr] | None:
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == name:
                    return (node.lineno, node.value)
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            if node.target.id == name and node.value is not None:
                return (node.lineno, node.value)
    return None


def _check_static_lazy_maps(modules_by_name: dict[str, ParsedModule], metrics: ScanMetrics) -> None:
    """Verify declared string-based lazy import maps resolve to real modules and symbols."""
    exported_cache: dict[str, set[str]] = {}

    def verify_target(src_loc: str, mod_name: str, sym_name: str | None) -> None:
        if not mod_name.startswith("penna"):
            return
        target_mod = modules_by_name.get(mod_name)
        if target_mod is None:
            metrics.hard_violations.append(
                Violation(
                    rule_id="magic.lazy_target_broken",
                    location=src_loc,
                    message=f"lazy import target module {mod_name!r} does not exist",
                    hint="Update the lazy map to point at the current module path.",
                )
            )
            return
        if sym_name is None:
            return
        if mod_name not in exported_cache:
            exported_cache[mod_name] = _extract_exported_symbols(target_mod)
        sub_mod_name = f"{mod_name}.{sym_name}"
        if sym_name not in exported_cache[mod_name] and sub_mod_name not in modules_by_name:
            metrics.hard_violations.append(
                Violation(
                    rule_id="magic.lazy_target_broken",
                    location=src_loc,
                    message=f"lazy import symbol {mod_name}.{sym_name} not found in target AST",
                    hint="Ensure the symbol exists in the target module or update the lazy table.",
                )
            )

    root_mod = modules_by_name.get("penna")
    if root_mod is not None:
        found = _find_top_assignment(root_mod.tree, "_LAZY")
        if found and isinstance(found[1], ast.Dict):
            for k, v in zip(found[1].keys, found[1].values, strict=True):
                if isinstance(k, ast.Constant) and isinstance(k.value, str) and isinstance(v, ast.Constant) and isinstance(v.value, str):
                    verify_target(f"src/penna/__init__.py:{v.lineno}", f"penna.{v.value}", k.value)

    app_mod = modules_by_name.get("penna.cli.app")
    if app_mod is not None:
        found = _find_top_assignment(app_mod.tree, "_LAZY_IMPORTS")
        if found and isinstance(found[1], ast.Dict):
            for v in found[1].values:
                if isinstance(v, ast.Tuple) and len(v.elts) == 2:
                    m_elt, a_elt = v.elts
                    if isinstance(m_elt, ast.Constant) and isinstance(m_elt.value, str):
                        attr = a_elt.value if isinstance(a_elt, ast.Constant) and isinstance(a_elt.value, str) else None
                        verify_target(f"src/penna/cli/app.py:{v.lineno}", m_elt.value, attr)

    cmd_mod = modules_by_name.get("penna.cli.commands")
    if cmd_mod is not None:
        found = _find_top_assignment(cmd_mod.tree, "_EXPORT_MAP")
        if found and isinstance(found[1], ast.Dict):
            for k, v in zip(found[1].keys, found[1].values, strict=True):
                if isinstance(k, ast.Constant) and isinstance(k.value, str) and isinstance(v, ast.Constant) and isinstance(v.value, str):
                    verify_target(
                        f"src/penna/cli/commands/__init__.py:{v.lineno}",
                        f"penna.cli.commands.{v.value}",
                        k.value,
                    )

    launch_mod = modules_by_name.get("penna.cli.launch")
    if launch_mod is not None:
        found = _find_top_assignment(launch_mod.tree, "_BACKGROUND_PRELOAD_MODULES")
        if found and isinstance(found[1], (ast.Tuple, ast.List)):
            for elt in found[1].elts:
                if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
                    verify_target(f"src/penna/cli/launch.py:{elt.lineno}", elt.value, None)

    for rel_posix in sorted(LAZY_BARREL_MODULES):
        parts = ["penna", *Path(rel_posix).with_suffix("").parts]
        if parts[-1] == "__init__":
            parts = parts[:-1]
        barrel_name = ".".join(parts)
        barrel_mod = modules_by_name.get(barrel_name)
        if barrel_mod is None or not barrel_mod.source.strip():
            continue
        found = _find_top_assignment(barrel_mod.tree, "_LAZY_IMPORTS")
        if found is None or not isinstance(found[1], ast.Dict):
            metrics.hard_violations.append(
                Violation(
                    rule_id="magic.lazy_target_broken",
                    location=f"src/penna/{rel_posix}:1",
                    message=f"lazy barrel {barrel_name} must define a static dict literal _LAZY_IMPORTS",
                    hint="Declare _LAZY_IMPORTS as a dict mapping export names to (module, attr) tuples.",
                )
            )
            continue
        lazy_keys: set[str] = set()
        for k, v in zip(found[1].keys, found[1].values, strict=True):
            if not (isinstance(k, ast.Constant) and isinstance(k.value, str)):
                continue
            lazy_keys.add(k.value)
            if isinstance(v, ast.Tuple) and len(v.elts) == 2:
                m_elt, a_elt = v.elts
                if (
                    isinstance(m_elt, ast.Constant)
                    and isinstance(m_elt.value, str)
                    and isinstance(a_elt, ast.Constant)
                    and isinstance(a_elt.value, str)
                ):
                    verify_target(f"src/penna/{rel_posix}:{v.lineno}", m_elt.value, a_elt.value)
                    continue
            metrics.hard_violations.append(
                Violation(
                    rule_id="magic.lazy_target_broken",
                    location=f"src/penna/{rel_posix}:{k.lineno}",
                    message=f"lazy barrel entry {k.value!r} must map to a (module, attr) string tuple",
                    hint="Use a static ('penna.subpkg.mod', 'symbol') tuple.",
                )
            )
        all_found = _find_top_assignment(barrel_mod.tree, "__all__")
        if all_found is not None and isinstance(all_found[1], (ast.List, ast.Tuple)):
            local_defs = {
                node.name
                for node in barrel_mod.tree.body
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
            }
            for elt in all_found[1].elts:
                if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
                    if elt.value not in lazy_keys and elt.value not in local_defs:
                        metrics.hard_violations.append(
                            Violation(
                                rule_id="magic.lazy_target_broken",
                                location=f"src/penna/{rel_posix}:{elt.lineno}",
                                message=f"__all__ symbol {elt.value!r} is missing from _LAZY_IMPORTS",
                                hint="Add the export to _LAZY_IMPORTS or remove it from __all__.",
                            )
                        )


def _find_undefined_names(source: str, filename: str) -> list[tuple[int, str, str]]:
    """Return (lineno, scope_name, var_name) for unresolved global/top-level names."""
    table = symtable.symtable(source, filename, "exec")
    known_builtins = frozenset(dir(builtins)) | frozenset(
        {"__name__", "__file__", "__doc__", "__package__", "__spec__", "__builtins__"}
    )
    mod_defs: set[str] = set()

    def collect_mod_defs(tbl: symtable.SymbolTable, is_root: bool) -> None:
        for sym in tbl.get_symbols():
            if is_root and (sym.is_assigned() or sym.is_imported() or sym.is_namespace()):
                mod_defs.add(sym.get_name())
            elif not is_root and sym.is_declared_global() and sym.is_assigned():
                mod_defs.add(sym.get_name())
        for child in tbl.get_children():
            collect_mod_defs(child, False)

    collect_mod_defs(table, True)
    # Also respect any `import *` fallback at module scope? Wait: worker_src is pure stdlib,
    # flag unresolved references strictly so undefined names cannot hide behind wildcards.
    undefined: list[tuple[int, str, str]] = []

    def check_scope(tbl: symtable.SymbolTable, is_root: bool) -> None:
        for sym in tbl.get_symbols():
            name = sym.get_name()
            if not sym.is_referenced() or name in known_builtins or name in mod_defs:
                continue
            if is_root or (sym.is_global() and not sym.is_free()):
                undefined.append((tbl.get_lineno(), tbl.get_name(), name))
        for child in tbl.get_children():
            check_scope(child, False)

    check_scope(table, True)
    return undefined


def _scan_worker_source(modules_by_name: dict[str, ParsedModule], metrics: ScanMetrics) -> None:
    """Statically parse and security-check embedded WORKER_SOURCE in tools/remote/worker_src.py."""
    worker_mod = modules_by_name.get("penna.tools.remote.worker_src")
    if worker_mod is None:
        return
    found = _find_top_assignment(worker_mod.tree, "WORKER_SOURCE")
    if found is None:
        metrics.hard_violations.append(
            Violation(
                rule_id="security.worker_source_syntax",
                location=f"src/penna/{worker_mod.rel_posix}:1",
                message="missing top-level WORKER_SOURCE assignment",
                hint="Assign WORKER_SOURCE to a static string literal containing the remote worker script.",
            )
        )
        return
    lineno, expr = found
    if not (isinstance(expr, ast.Constant) and isinstance(expr.value, str)):
        metrics.hard_violations.append(
            Violation(
                rule_id="security.worker_source_syntax",
                location=f"src/penna/{worker_mod.rel_posix}:{lineno}",
                message="WORKER_SOURCE must be a static string literal",
                hint="Use a plain triple-quoted string literal so guard.py can verify its AST.",
            )
        )
        return

    worker_src = expr.value
    line_offset = lineno - 1
    virtual_name = f"src/penna/{worker_mod.rel_posix}::WORKER_SOURCE"
    try:
        tree = ast.parse(worker_src, filename=virtual_name)
        compile(tree, virtual_name, "exec")
    except SyntaxError as exc:
        err_line = line_offset + (exc.lineno or 1)
        metrics.hard_violations.append(
            Violation(
                rule_id="security.worker_source_syntax",
                location=f"src/penna/{worker_mod.rel_posix}:{err_line}",
                message=f"invalid Python syntax in WORKER_SOURCE: {exc.msg}",
                hint="Fix the syntax error inside WORKER_SOURCE.",
            )
        )
        return

    for node in ast.walk(tree):
        node_line = line_offset + (
            node.lineno if isinstance(node, (ast.stmt, ast.expr, ast.excepthandler)) else 1
        )
        loc = f"src/penna/{worker_mod.rel_posix}:{node_line}"
        if isinstance(node, ast.ExceptHandler) and node.type is None:
            metrics.hard_violations.append(
                Violation(
                    rule_id="quality.bare_except",
                    location=loc,
                    message="bare 'except:' inside WORKER_SOURCE swallows SystemExit and KeyboardInterrupt",
                    hint="Catch specific exception types inside WORKER_SOURCE.",
                )
            )
        if isinstance(node, ast.Call):
            fn = _call_name(node)
            if fn in ("eval", "exec", "pickle.loads", "pickle.load"):
                metrics.hard_violations.append(
                    Violation(
                        rule_id="security.dangerous_calls",
                        location=loc,
                        message=f"forbidden dangerous call {fn!r} inside WORKER_SOURCE",
                        hint="Use safe structured parsers instead of dynamic code execution or pickle.",
                    )
                )
            for kw in node.keywords:
                if kw.arg == "shell" and isinstance(kw.value, ast.Constant) and kw.value.value is True:
                    metrics.hard_violations.append(
                        Violation(
                            rule_id="security.shell_true",
                            location=loc,
                            message="forbidden shell=True subprocess call inside WORKER_SOURCE",
                            hint="Pass an explicit argv sequence without shell=True.",
                        )
                    )

    for scope_line, scope_name, var_name in _find_undefined_names(worker_src, virtual_name):
        metrics.hard_violations.append(
            Violation(
                rule_id="security.worker_source_undefined_name",
                location=f"src/penna/{worker_mod.rel_posix}:{line_offset + scope_line}",
                message=f"undefined name {var_name!r} referenced in WORKER_SOURCE scope {scope_name!r}",
                hint="Import or define the symbol inside WORKER_SOURCE (it runs standalone without penna).",
            )
        )


def _scan_web_oversized_files(root: Path, metrics: ScanMetrics) -> None:
    web_src = root / "web" / "src"
    if not web_src.is_dir():
        return
    for path in sorted(web_src.rglob("*")):
        if not path.is_file() or path.suffix not in (".ts", ".tsx"):
            continue
        rel_posix = path.relative_to(web_src).as_posix()
        if "__tests__" in Path(rel_posix).parts or rel_posix.endswith((".test.ts", ".test.tsx")):
            continue
        line_count = len(path.read_text(encoding="utf-8").splitlines())
        if line_count > WEB_OVERSIZED_FILE_LINE_CAP:
            metrics.buckets["web_oversized_files"][rel_posix] = line_count
            metrics.bucket_locations["web_oversized_files"][rel_posix].append(
                f"web/src/{rel_posix}:1 ({line_count}L > {WEB_OVERSIZED_FILE_LINE_CAP}L)"
            )


def _scan_tests_integrity(tests_dir: Path, metrics: ScanMetrics) -> None:
    if not tests_dir.is_dir():
        return
    for folder_name in ("e2e", "terminal"):
        sub = tests_dir / folder_name
        if not sub.is_dir():
            continue
        for py in sorted(sub.glob("test_*.py")):
            rel = py.relative_to(tests_dir.parent).as_posix()
            for line_no, line in enumerate(py.read_text(encoding="utf-8").splitlines(), 1):
                m = E2E_FORBIDDEN_MOCK_RE.search(line)
                if m:
                    metrics.hard_violations.append(
                        Violation(
                            rule_id=f"tests.{folder_name}_no_mocks",
                            location=f"{rel}:{line_no}",
                            message=f"forbidden mock token {m.group(0)!r} in {folder_name} suite",
                            hint="Exercise real subprocesses, loopback servers, and files in e2e/terminal tests.",
                        )
                    )

    for py in sorted(tests_dir.rglob("test_*.py")):
        src = py.read_text(encoding="utf-8")
        if "assert" not in src or "True" not in src:
            continue
        rel = py.relative_to(tests_dir.parent).as_posix()
        tree = ast.parse(src, filename=str(py))
        for node in ast.walk(tree):
            if isinstance(node, ast.Assert):
                if isinstance(node.test, ast.Constant) and node.test.value is True:
                    metrics.hard_violations.append(
                        Violation(
                            rule_id="tests.tautological_assert",
                            location=f"{rel}:{node.lineno}",
                            message="tautological 'assert True' detected in test",
                            hint="Assert an observable return value, state change, or exception type.",
                        )
                    )


def scan_repo(root: Path) -> tuple[list[ParsedModule], ScanMetrics]:
    pkg_dir = root / "src" / "penna"
    metrics = ScanMetrics()

    for sp in DOMAIN_SUBPKGS:
        if not (pkg_dir / sp / "__init__.py").is_file():
            metrics.hard_violations.append(
                Violation(
                    rule_id="layout.subpackages",
                    location=f"src/penna/{sp}/__init__.py",
                    message=f"missing required domain subpackage {sp!r}",
                    hint="Restore the subpackage __init__.py or update DOMAIN_SUBPKGS.",
                )
            )
    root_py = {p.name for p in pkg_dir.glob("*.py")}
    if root_py != {"__init__.py", "__main__.py"}:
        metrics.hard_violations.append(
            Violation(
                rule_id="layout.root_files",
                location="src/penna/",
                message=f"unexpected root .py files: {sorted(root_py)}",
                hint="Place modules inside one of the 11 domain/foundation subpackages.",
            )
        )

    modules = parse_penna_modules(pkg_dir)
    modules_by_name = {m.mod_name: m for m in modules}
    all_mods = set(modules_by_name)
    non_empty_mods = {m.mod_name for m in modules if m.source.strip()}

    for mod in modules:
        _scan_comments_and_chars(mod, metrics)
        _scan_packed_lines(mod, metrics)
        _scan_module_docstring(mod, metrics)
        _scan_os_environ(mod, metrics)
        _scan_cli_render_boundary(mod, metrics)
        _scan_imports_and_deferred(mod, all_mods, non_empty_mods, metrics)
        _scan_ast_quality_and_magic(mod, metrics)
        line_count = len(mod.source.splitlines())
        if line_count > OVERSIZED_MODULE_LINE_CAP:
            metrics.buckets["oversized_modules"][mod.rel_posix] = line_count
            metrics.bucket_locations["oversized_modules"][mod.rel_posix].append(
                f"src/penna/{mod.rel_posix}:1 ({line_count}L > {OVERSIZED_MODULE_LINE_CAP}L)"
            )

    for mod in modules:
        fanout = len(metrics.mod_graph.get(mod.mod_name, set()))
        if fanout > HIGH_FANOUT_MODULE_CAP:
            metrics.buckets["high_fanout_modules"][mod.rel_posix] = fanout
            metrics.bucket_locations["high_fanout_modules"][mod.rel_posix].append(
                f"src/penna/{mod.rel_posix}:1 ({fanout} internal modules > {HIGH_FANOUT_MODULE_CAP})"
            )

    # Subpackage allowlist & cycle checks
    for src_sp, allowed in SUBPACKAGE_ALLOWLIST.items():
        actual = metrics.subpkg_graph.get(src_sp, set())
        disallowed = sorted(actual - allowed)
        for dst_sp in disallowed:
            locs = metrics.subpkg_details.get((src_sp, dst_sp), [])
            sample = ", ".join(locs[:5])
            metrics.hard_violations.append(
                Violation(
                    rule_id="boundary.subpackage_allowlist",
                    location=sample or f"src/penna/{src_sp}/",
                    message=f"forbidden subpackage edge {src_sp} -> {dst_sp} (allowed: {sorted(allowed)})",
                    hint=f"Invert the dependency via a Protocol/callback or move shared code below {src_sp}.",
                )
            )

    for cycle in _tarjan_sccs(metrics.subpkg_graph):
        metrics.hard_violations.append(
            Violation(
                rule_id="boundary.subpackage_cycle",
                location="src/penna/",
                message=f"runtime subpackage cycle detected: {' <-> '.join(cycle)}",
                hint="Break the cycle by moving shared contracts to a lower layer or using TYPE_CHECKING.",
            )
        )

    for cycle in _tarjan_sccs(metrics.mod_graph):
        metrics.hard_violations.append(
            Violation(
                rule_id="boundary.module_cycle",
                location="src/penna/",
                message=f"runtime module-level cycle detected: {' <-> '.join(cycle)}",
                hint="Break the file-level cycle by extracting shared types or moving imports under TYPE_CHECKING.",
            )
        )

    _check_static_lazy_maps(modules_by_name, metrics)
    _scan_worker_source(modules_by_name, metrics)
    _scan_web_oversized_files(root, metrics)
    _scan_tests_integrity(root / "tests", metrics)
    return modules, metrics


def measure_mypy_cli_errors(root: Path) -> dict[str, int]:
    proc = subprocess.run(
        [sys.executable, "-m", "mypy", "--strict", "--no-error-summary", "src/penna/cli"],
        cwd=str(root),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if proc.returncode not in (0, 1):
        raise RuntimeError(f"mypy cli check crashed (rc={proc.returncode}): {proc.stderr.strip()}")
    counts: dict[str, int] = defaultdict(int)
    for line in proc.stdout.splitlines():
        m = MYPY_ERROR_RE.match(line)
        if m:
            norm = m.group(1).replace("\\", "/")
            if norm.startswith("src/penna/"):
                norm = norm[len("src/penna/") :]
            counts[norm] += 1
    return dict(sorted(counts.items()))


def _check_waivers(waivers: list[dict[str, str]], report: GuardReport) -> None:
    today = date.today().isoformat()
    for idx, waiver in enumerate(waivers):
        missing = sorted(REQUIRED_WAIVER_KEYS - set(waiver))
        if missing:
            report.violations.append(
                Violation(
                    rule_id="ratchet.waiver_invalid",
                    location=f"scripts/arch_baseline.json#waivers[{idx}]",
                    message=f"waiver missing keys {missing}",
                    hint="Provide rule, target, owner, reason, and expires_at (YYYY-MM-DD).",
                )
            )
            continue
        if waiver["expires_at"] < today:
            report.violations.append(
                Violation(
                    rule_id="ratchet.waiver_expired",
                    location=f"scripts/arch_baseline.json#waivers[{idx}]",
                    message=(
                        f"expired waiver for {waiver['rule']} ({waiver['target']}): "
                        f"expired {waiver['expires_at']} (owner={waiver['owner']})"
                    ),
                    hint="Fix the underlying issue and remove the expired waiver.",
                )
            )


def evaluate_guard(
    root: Path,
    baseline: Baseline,
    *,
    with_mypy_cli: bool = False,
    strict_stale: bool = False,
    preparsed: tuple[list[ParsedModule], ScanMetrics] | None = None,
) -> GuardReport:
    modules, metrics = preparsed if preparsed is not None else scan_repo(root)
    report = GuardReport(files_scanned=len(modules))
    report.violations.extend(metrics.hard_violations)
    _check_waivers(baseline.waivers, report)

    # 1. Complexity CC ratchet
    for key, cc in sorted(metrics.complexity_cc.items()):
        ceiling = baseline.complexity_cc.get(key, baseline.complexity_cap)
        if cc > ceiling:
            kind = "legacy ratchet breach" if key in baseline.complexity_cc else "new function over cap"
            report.violations.append(
                Violation(
                    rule_id="ratchet.complexity_cc",
                    location=f"src/penna/{key}",
                    message=f"McCabe CC={cc} > ceiling {ceiling} ({kind})",
                    hint="Split complex branches into smaller pure helper functions.",
                )
            )
    for key, ceiling in sorted(baseline.complexity_cc.items()):
        actual = metrics.complexity_cc.get(key)
        if actual is None or actual <= baseline.complexity_cap:
            msg = (
                f"complexity_cc[{key}]: actual={actual}, ceiling={ceiling} "
                "(run 'python scripts/guard.py --tighten')"
            )
            report.stale_ceilings.append(msg)
            report.violations.append(
                Violation(
                    rule_id="ratchet.stale_ceiling",
                    location=f"scripts/arch_baseline.json#complexity_cc.{key}",
                    message=msg,
                    hint="Run 'python scripts/guard.py --tighten' to shrink the baseline.",
                )
            )

    # 2. All per-file/per-key ratchet buckets
    for bucket_name in RATCHET_BUCKETS:
        measured = metrics.buckets[bucket_name]
        ceilings = baseline.buckets.get(bucket_name, {})
        locs_map = metrics.bucket_locations[bucket_name]

        for key, actual in sorted(measured.items()):
            ceiling = ceilings.get(key, 0)
            if bucket_name == "deferred_imports" and key.startswith(STRICT_ZERO_DEFERRED_PREFIXES):
                ceiling = 0
            if actual > ceiling:
                samples = ", ".join(locs_map.get(key, [])[:4])
                report.violations.append(
                    Violation(
                        rule_id=f"ratchet.{bucket_name}",
                        location=samples or f"src/penna/{key}",
                        message=f"{bucket_name}[{key}]: actual={actual} > ceiling={ceiling}",
                        hint=f"Eliminate the newly introduced {bucket_name} violation(s); baseline ceilings never increase.",
                    )
                )

        for key, ceiling in sorted(ceilings.items()):
            actual = measured.get(key, 0)
            if actual < ceiling:
                msg = f"{bucket_name}[{key}]: actual={actual} < ceiling={ceiling}"
                report.stale_ceilings.append(msg)
                if strict_stale or bucket_name in STRICT_STALE_BUCKETS:
                    report.violations.append(
                        Violation(
                            rule_id="ratchet.stale_ceiling",
                            location=f"scripts/arch_baseline.json#{bucket_name}.{key}",
                            message=msg,
                            hint="Run 'python scripts/guard.py --tighten' to lock in the improvement.",
                        )
                    )

    # 3. Optional CLI mypy ratchet
    if with_mypy_cli:
        cli_counts = measure_mypy_cli_errors(root)
        for rel, actual in sorted(cli_counts.items()):
            ceiling = baseline.mypy_cli_errors.get(rel, 0)
            if actual > ceiling:
                report.violations.append(
                    Violation(
                        rule_id="ratchet.mypy_cli_errors",
                        location=f"src/penna/{rel}",
                        message=f"mypy --strict errors={actual} > ceiling={ceiling}",
                        hint=f"Run 'uv run mypy --strict src/penna/{rel}' and fix the new type errors.",
                    )
                )
        for rel, ceiling in sorted(baseline.mypy_cli_errors.items()):
            actual = cli_counts.get(rel, 0)
            if actual < ceiling:
                msg = f"mypy_cli_errors[{rel}]: actual={actual} < ceiling={ceiling}"
                report.stale_ceilings.append(msg)
                if strict_stale:
                    report.violations.append(
                        Violation(
                            rule_id="ratchet.stale_ceiling",
                            location=f"scripts/arch_baseline.json#mypy_cli_errors.{rel}",
                            message=msg,
                            hint="Run 'python scripts/guard.py --tighten --with-mypy-cli' to shrink the ceiling.",
                        )
                    )

    return report


def build_baseline_from_repo(
    root: Path,
    *,
    existing: Baseline | None = None,
    with_mypy_cli: bool = True,
) -> Baseline:
    _, metrics = scan_repo(root)
    cap = existing.complexity_cap if existing is not None else 40
    cc_over = {k: v for k, v in sorted(metrics.complexity_cc.items()) if v > cap}
    buckets: dict[str, dict[str, int]] = {}
    for name in RATCHET_BUCKETS:
        buckets[name] = {k: v for k, v in sorted(metrics.buckets[name].items()) if v > 0}
    mypy_cli = (
        measure_mypy_cli_errors(root)
        if with_mypy_cli
        else (dict(existing.mypy_cli_errors) if existing is not None else {})
    )
    return Baseline(
        schema_version=1,
        complexity_cap=cap,
        complexity_cc=cc_over,
        waivers=list(existing.waivers) if existing is not None else [],
        buckets=buckets,
        mypy_cli_errors=mypy_cli,
        startup_budgets=dict(existing.startup_budgets) if existing is not None else {},
    )


def tighten_baseline(
    root: Path,
    baseline_path: Path,
    *,
    with_mypy_cli: bool = False,
) -> list[str]:
    existing = load_baseline(baseline_path)
    _, metrics = scan_repo(root)
    changes: list[str] = []

    new_cc: dict[str, int] = {}
    for key, old_cap in sorted(existing.complexity_cc.items()):
        actual = metrics.complexity_cc.get(key)
        if actual is None or actual <= existing.complexity_cap:
            changes.append(f"complexity_cc[{key}]: {old_cap} -> removed (actual={actual})")
        elif actual < old_cap:
            new_cc[key] = actual
            changes.append(f"complexity_cc[{key}]: {old_cap} -> {actual}")
        else:
            new_cc[key] = old_cap
    existing.complexity_cc = new_cc

    for name in RATCHET_BUCKETS:
        old_map = existing.buckets.get(name, {})
        measured = metrics.buckets[name]
        new_map: dict[str, int] = {}
        for key, old_cap in sorted(old_map.items()):
            actual = measured.get(key, 0)
            if actual == 0:
                changes.append(f"{name}[{key}]: {old_cap} -> 0 (removed)")
            elif actual < old_cap:
                new_map[key] = actual
                changes.append(f"{name}[{key}]: {old_cap} -> {actual}")
            else:
                new_map[key] = old_cap
        existing.buckets[name] = new_map

    if with_mypy_cli:
        cli_counts = measure_mypy_cli_errors(root)
        new_cli: dict[str, int] = {}
        for rel, old_cap in sorted(existing.mypy_cli_errors.items()):
            actual = cli_counts.get(rel, 0)
            if actual == 0:
                changes.append(f"mypy_cli_errors[{rel}]: {old_cap} -> 0 (removed)")
            elif actual < old_cap:
                new_cli[rel] = actual
                changes.append(f"mypy_cli_errors[{rel}]: {old_cap} -> {actual}")
            else:
                new_cli[rel] = old_cap
        existing.mypy_cli_errors = new_cli

    if changes:
        save_baseline(baseline_path, existing)
    return changes


def _format_report(report: GuardReport) -> str:
    lines: list[str] = []
    if report.ok:
        lines.append(f"guard: OK ({report.files_scanned} files scanned, 0 violations)")
    else:
        lines.append(
            f"guard: FAILED ({len(report.violations)} violation(s) across {report.files_scanned} files)"
        )
        for v in report.violations:
            lines.append(f"  [{v.rule_id}] {v.location}")
            lines.append(f"    problem: {v.message}")
            lines.append(f"    fix:     {v.hint}")
    if report.stale_ceilings:
        lines.append(
            f"guard: {len(report.stale_ceilings)} baseline ceiling(s) can be tightened via --tighten:"
        )
        for item in report.stale_ceilings[:15]:
            lines.append(f"  - {item}")
        if len(report.stale_ceilings) > 15:
            lines.append(f"  ... (+{len(report.stale_ceilings) - 15} more)")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Single-pass AST guardrail for penna.")
    parser.add_argument("--root", type=Path, default=REPO_ROOT, help="Repository root path")
    parser.add_argument("--baseline", type=Path, default=DEFAULT_BASELINE_PATH, help="Baseline JSON path")
    parser.add_argument("--with-mypy-cli", action="store_true", help="Include per-file mypy --strict ratchet on cli/")
    parser.add_argument("--strict-stale", action="store_true", help="Fail if any baseline ceiling is stale")
    parser.add_argument("--init-baseline", action="store_true", help="Freeze current measurements into baseline JSON")
    parser.add_argument("--tighten", action="store_true", help="Monotonically tighten baseline ceilings downward")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON summary")
    args = parser.parse_args(argv)

    root: Path = args.root.resolve()
    baseline_path: Path = args.baseline.resolve()

    if args.init_baseline:
        existing = load_baseline(baseline_path) if baseline_path.is_file() else None
        baseline = build_baseline_from_repo(root, existing=existing, with_mypy_cli=args.with_mypy_cli)
        save_baseline(baseline_path, baseline)
        print(f"guard: wrote baseline to {baseline_path}")
        return 0

    if args.tighten:
        changes = tighten_baseline(root, baseline_path, with_mypy_cli=args.with_mypy_cli)
        if changes:
            print(f"guard: tightened {len(changes)} baseline entries:")
            for c in changes:
                print(f"  - {c}")
        else:
            print("guard: baseline is already tight.")
        return 0

    baseline = load_baseline(baseline_path)
    report = evaluate_guard(
        root,
        baseline,
        with_mypy_cli=args.with_mypy_cli,
        strict_stale=args.strict_stale,
    )
    if args.as_json:
        payload = {
            "ok": report.ok,
            "files_scanned": report.files_scanned,
            "violations": [
                {
                    "rule_id": v.rule_id,
                    "location": v.location,
                    "message": v.message,
                    "hint": v.hint,
                }
                for v in report.violations
            ],
            "stale_ceilings": report.stale_ceilings,
        }
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    else:
        print(_format_report(report))
    return 0 if report.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
