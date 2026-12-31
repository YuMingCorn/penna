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
TAUTOLOGICAL_ASSERT_PREFILTER_RE = re.compile(
    r"\bassert\b[\s\\(]*(?:#[^\n]*\n[\s\\(]*)*True\b"
)
MYPY_ERROR_RE = re.compile(r"^([^:]+):(\d+):\s+error:")
REQUIRED_WAIVER_KEYS: frozenset[str] = frozenset({"rule", "target", "owner", "reason", "expires_at"})
_EMPTY_AST_MODULE = ast.Module(body=[], type_ignores=[])
_LAZY_MAP_SOURCE_MODS: frozenset[str] = frozenset(
    {"penna", "penna.cli.app", "penna.cli.commands", "penna.cli.launch"}
)

DEFAULT_COMPLEXITY_CAP: int = 25
DEFAULT_GIT_BASE_REF: str = "origin/master"
OVERSIZED_MODULE_LINE_CAP: int = 900
HIGH_FANOUT_MODULE_CAP: int = 15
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
    module_line_counts: dict[str, int] = field(default_factory=dict)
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
    cap = root.get("complexity_cap", DEFAULT_COMPLEXITY_CAP)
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


def _module_identity(py: Path, pkg_dir: Path) -> tuple[str, str, str, tuple[str, ...]]:
    rel = py.relative_to(pkg_dir)
    rel_posix = rel.as_posix()
    parts = ["penna", *rel.with_suffix("").parts]
    if parts[-1] == "__init__":
        parts = parts[:-1]
    mod_name = ".".join(parts)
    subpkg = "<root>" if len(rel.parts) == 1 else parts[1]
    pkg_parts = tuple(parts if py.name == "__init__.py" else parts[:-1])
    return rel_posix, mod_name, subpkg, pkg_parts


def parse_penna_modules(pkg_dir: Path) -> list[ParsedModule]:
    modules: list[ParsedModule] = []
    for py in sorted(pkg_dir.rglob("*.py")):
        rel_posix, mod_name, subpkg, pkg_parts = _module_identity(py, pkg_dir)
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


def _scan_lines_and_tokens(
    rel_posix: str,
    source: str,
    lines: list[str],
    metrics: ScanMetrics,
    *,
    check_comments: bool,
    check_packed: bool,
) -> None:
    need_comment_tokens = False
    if check_comments:
        if CONTROL_CHAR_RE.search(source):
            for line_no, line in enumerate(lines, 1):
                if CONTROL_CHAR_RE.search(line):
                    metrics.hard_violations.append(
                        Violation(
                            rule_id="layout.control_chars",
                            location=f"src/penna/{rel_posix}:{line_no}",
                            message="raw control character in Python source",
                            hint="Escape control characters (e.g. \\x1b) instead of embedding raw bytes.",
                        )
                    )
        low_src = source.lower()
        need_comment_tokens = "noqa" in low_src or "type: ignore" in low_src

    need_packed_tokens = check_packed and any(len(line) > MAX_CODE_LINE_LEN for line in lines)
    if not need_comment_tokens and not need_packed_tokens:
        return

    max_token_span: dict[int, int] = {}
    for tok in tokenize.generate_tokens(io.StringIO(source).readline):
        tok_type = tok.type
        if need_comment_tokens and tok_type == tokenize.COMMENT:
            comment = tok.string.strip()
            low = comment.lower()
            loc = f"src/penna/{rel_posix}:{tok.start[0]}"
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
                    _record_bucket(metrics, "noqa_unjustified", rel_posix, f"{loc} {comment}")
        if need_packed_tokens and tok_type in (tokenize.STRING, tokenize.COMMENT):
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

    if need_packed_tokens:
        for line_no, line in enumerate(lines, 1):
            if len(line) > MAX_CODE_LINE_LEN and len(line) - max_token_span.get(line_no, 0) > MAX_CODE_LINE_LEN:
                metrics.hard_violations.append(
                    Violation(
                        rule_id="quality.packed_lines",
                        location=f"src/penna/{rel_posix}:{line_no}",
                        message=f"code line length {len(line)} exceeds {MAX_CODE_LINE_LEN} chars (excluding string/comment lines)",
                        hint="Wrap the expression across multiple lines instead of packing code onto one line.",
                    )
                )


def _scan_comments_and_chars(mod: ParsedModule, metrics: ScanMetrics) -> None:
    _scan_lines_and_tokens(
        mod.rel_posix,
        mod.source,
        mod.source.splitlines(),
        metrics,
        check_comments=True,
        check_packed=False,
    )


def _scan_packed_lines(mod: ParsedModule, metrics: ScanMetrics) -> None:
    _scan_lines_and_tokens(
        mod.rel_posix,
        mod.source,
        mod.source.splitlines(),
        metrics,
        check_comments=False,
        check_packed=True,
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


def _scan_module_ast(
    rel_posix: str,
    mod_name: str,
    subpkg: str,
    pkg_parts: tuple[str, ...],
    source_non_empty: bool,
    tree: ast.Module,
    all_mods: set[str],
    raw_tgt_edges: dict[str, set[str]],
    metrics: ScanMetrics,
) -> None:
    if source_non_empty and not ast.get_docstring(tree):
        _record_bucket(metrics, "missing_module_docstrings", rel_posix, f"src/penna/{rel_posix}:1")

    if subpkg != "<root>":
        metrics.subpkg_graph.setdefault(subpkg, set())
    mod_edges = metrics.mod_graph.setdefault(mod_name, set())

    loc_prefix = f"src/penna/{rel_posix}:"
    is_lazy_barrel = rel_posix in LAZY_BARREL_MODULES
    check_os_env = rel_posix not in OS_ENVIRON_ALLOWED_FULL
    allow_os_setdefault = rel_posix in OS_ENVIRON_SETDEFAULT_ONLY
    check_cli_render = rel_posix.startswith("cli/render/")
    src_is_subpkg = subpkg != "<root>"
    allowed_env_nodes: set[int] = set()
    hard_violations = metrics.hard_violations
    subpkg_graph = metrics.subpkg_graph
    subpkg_details = metrics.subpkg_details
    complexity_cc = metrics.complexity_cc
    secret_search = HARDCODED_SECRET_RE.search
    pending_tgts: set[str] | None = None

    def is_render_forbidden(target: str) -> bool:
        return any(target == item or target.startswith(item + ".") for item in RENDER_FORBIDDEN_IMPORTS)

    def handle_import_from(node: ast.ImportFrom, in_runtime: bool, in_scope: bool) -> None:
        nonlocal pending_tgts
        loc = f"{loc_prefix}{node.lineno}"
        node_module = node.module
        node_level = node.level
        mod_split: list[str] | None = None
        rel_target_parts: list[str] | None = None

        if check_os_env and node_module == "os":
            for alias in node.names:
                if alias.name in ("environ", "getenv"):
                    hard_violations.append(
                        Violation(
                            rule_id="boundary.os_environ",
                            location=loc,
                            message=f"imports os.{alias.name} outside config boundary",
                            hint="Read environment values through penna.config.primitives helpers.",
                        )
                    )

        if check_cli_render:
            if node_level > 0:
                base = list(pkg_parts[: len(pkg_parts) - (node_level - 1)])
                mod_split = node_module.split(".") if node_module else []
                rel_target_parts = base + mod_split
                mod_target = ".".join(rel_target_parts)
            else:
                mod_target = node_module or ""
            if mod_target:
                candidates = [mod_target]
                for alias in node.names:
                    if alias.name != "*":
                        candidates.append(f"{mod_target}.{alias.name}")
                for tgt in candidates:
                    if is_render_forbidden(tgt):
                        hard_violations.append(
                            Violation(
                                rule_id="boundary.cli_render",
                                location=loc,
                                message=f"cli/render imports forbidden high-level module {tgt}",
                                hint="Pass structured view data or callbacks into cli/render instead of importing panels/app.",
                            )
                        )
                        break

        if in_runtime:
            if node_level > 0:
                if rel_target_parts is None:
                    base = list(pkg_parts[: len(pkg_parts) - (node_level - 1)])
                    mod_split = node_module.split(".") if node_module else []
                    rel_target_parts = base + mod_split
                target_parts = rel_target_parts
            elif node_module and (node_module == "penna" or node_module.startswith("penna.")):
                target_parts = node_module.split(".")
            else:
                target_parts = []
            if target_parts and target_parts[0] == "penna":
                if in_scope:
                    _record_bucket(metrics, "deferred_imports", rel_posix, loc)
                if len(target_parts) >= 2 and src_is_subpkg:
                    dst_sp = target_parts[1]
                    if dst_sp != subpkg and dst_sp not in ("__init__", "__main__"):
                        subpkg_graph[subpkg].add(dst_sp)
                        subpkg_details[(subpkg, dst_sp)].append(loc)
                tgt = ".".join(target_parts)
                names = [a.name for a in node.names if a.name != "*"]
                for dst_mod in _resolve_mod_targets(tgt, names, all_mods):
                    if dst_mod != mod_name:
                        mod_edges.add(dst_mod)
                if tgt in all_mods and tgt != mod_name:
                    if pending_tgts is None:
                        pending_tgts = set()
                    pending_tgts.add(tgt)

        if node_level > 0 or (
            node_module is not None and (node_module == "penna" or node_module.startswith("penna."))
        ):
            for alias in node.names:
                aname = alias.name
                if aname.startswith("_") and not aname.startswith("__"):
                    hard_violations.append(
                        Violation(
                            rule_id="boundary.private_imports",
                            location=loc,
                            message=f"imports private symbol {aname!r} from {node_module or '.'}",
                            hint="Promote the symbol to a public contract or move shared logic to a lower module.",
                        )
                    )
                elif (
                    alias.asname is not None
                    and alias.asname.startswith("_")
                    and not alias.asname.startswith("__")
                ):
                    hard_violations.append(
                        Violation(
                            rule_id="boundary.private_import_alias",
                            location=loc,
                            message=(
                                f"aliases internal export {aname!r} to private name {alias.asname!r} "
                                f"from {node_module or '.'}"
                            ),
                            hint="Import the symbol under its canonical public name (or a non-private module alias on collision).",
                        )
                    )

    def handle_import(node: ast.Import, in_runtime: bool, in_scope: bool) -> None:
        loc = f"{loc_prefix}{node.lineno}"
        if check_cli_render:
            for alias in node.names:
                if is_render_forbidden(alias.name):
                    hard_violations.append(
                        Violation(
                            rule_id="boundary.cli_render",
                            location=loc,
                            message=f"cli/render imports forbidden high-level module {alias.name}",
                            hint="Pass structured view data or callbacks into cli/render instead of importing panels/app.",
                        )
                    )
                    break

        for alias in node.names:
            aname = alias.name
            is_penna = aname == "penna" or aname.startswith("penna.")
            if not is_penna:
                continue
            if in_runtime:
                if in_scope:
                    _record_bucket(metrics, "deferred_imports", rel_posix, loc)
                parts = aname.split(".")
                if len(parts) >= 2 and src_is_subpkg:
                    dst_sp = parts[1]
                    if dst_sp != subpkg and dst_sp not in ("__init__", "__main__"):
                        subpkg_graph[subpkg].add(dst_sp)
                        subpkg_details[(subpkg, dst_sp)].append(loc)
                for dst_mod in _resolve_mod_targets(aname, [], all_mods):
                    if dst_mod != mod_name:
                        mod_edges.add(dst_mod)
            if (
                alias.asname is not None
                and alias.asname.startswith("_")
                and not alias.asname.startswith("__")
            ):
                hard_violations.append(
                    Violation(
                        rule_id="boundary.private_import_alias",
                        location=loc,
                        message=f"aliases internal module {aname!r} to private name {alias.asname!r}",
                        hint="Import the module under a canonical public alias without a leading underscore.",
                    )
                )

    def visit(
        node: ast.AST,
        cc_box: list[int] | None,
        prefix: str,
        in_runtime: bool,
        in_scope: bool,
    ) -> None:
        if isinstance(node, ast.Name):
            if node.id == "Any":
                _record_bucket(metrics, "any_usage", rel_posix, f"{loc_prefix}{node.lineno}")
            return
        if isinstance(node, ast.Constant):
            val = node.value
            if isinstance(val, str) and secret_search(val):
                hard_violations.append(
                    Violation(
                        rule_id="security.hardcoded_secret",
                        location=f"{loc_prefix}{node.lineno}",
                        message="string literal matches high-confidence secret pattern",
                        hint="Load secrets from environment variables via penna.config.primitives.",
                    )
                )
            return
        if isinstance(node, (ast.Load, ast.Store, ast.Del)):
            return
        if isinstance(node, ast.Attribute):
            attr = node.attr
            if attr == "Any":
                _record_bucket(metrics, "any_usage", rel_posix, f"{loc_prefix}{node.lineno}")
            if (
                check_os_env
                and attr in ("environ", "getenv")
                and isinstance(node.value, ast.Name)
                and node.value.id == "os"
                and (not allow_os_setdefault or id(node) not in allowed_env_nodes)
            ):
                hard_violations.append(
                    Violation(
                        rule_id="boundary.os_environ",
                        location=f"{loc_prefix}{node.lineno}",
                        message=f"accesses os.{attr} outside config boundary",
                        hint="Read environment values through penna.config.primitives helpers.",
                    )
                )
            visit(node.value, cc_box, prefix, False, in_scope)
            return
        if isinstance(node, ast.Call):
            loc = f"{loc_prefix}{node.lineno}"
            func = node.func
            if allow_os_setdefault and isinstance(func, ast.Attribute) and func.attr == "setdefault":
                fval = func.value
                if (
                    isinstance(fval, ast.Attribute)
                    and fval.attr == "environ"
                    and isinstance(fval.value, ast.Name)
                    and fval.value.id == "os"
                ):
                    allowed_env_nodes.add(id(fval))

            fn = _call_name(node)
            if fn in ("cast", "typing.cast"):
                _record_bucket(metrics, "cast_usage", rel_posix, loc)
            if fn == "__import__" or (
                fn in ("import_module", "importlib.import_module") and not is_lazy_barrel
            ):
                _record_bucket(metrics, "dynamic_imports", rel_posix, f"{loc} {fn}")
            if fn in ("globals", "locals"):
                _record_bucket(metrics, "globals_locals", rel_posix, f"{loc} {fn}")
            if fn in ("eval", "exec", "pickle.loads", "pickle.load"):
                hard_violations.append(
                    Violation(
                        rule_id="security.dangerous_calls",
                        location=loc,
                        message=f"forbidden dangerous call {fn!r}",
                        hint="Use safe structured parsers (json, ast.literal_eval) instead.",
                    )
                )
            if (
                isinstance(func, ast.Attribute)
                and func.attr == "execute"
                and node.args
                and _is_sql_dynamic_expr(node.args[0])
            ):
                hard_violations.append(
                    Violation(
                        rule_id="security.sql_injection",
                        location=loc,
                        message="dynamic string construction passed to .execute()",
                        hint="Use parameterized SQL queries instead of string formatting.",
                    )
                )
            for kw in node.keywords:
                kw_arg = kw.arg
                if kw_arg == "shell" and isinstance(kw.value, ast.Constant) and kw.value.value is True:
                    hard_violations.append(
                        Violation(
                            rule_id="security.shell_true",
                            location=loc,
                            message="forbidden shell=True subprocess call",
                            hint="Pass an explicit argv sequence without shell=True.",
                        )
                    )
                elif kw_arg == "verify" and isinstance(kw.value, ast.Constant) and kw.value.value is False:
                    hard_violations.append(
                        Violation(
                            rule_id="security.ssl_verify_false",
                            location=loc,
                            message="forbidden verify=False disabling TLS verification",
                            hint="Keep TLS certificate verification enabled.",
                        )
                    )
            if fn in ("getattr", "setattr", "hasattr", "delattr"):
                if (
                    len(node.args) >= 2
                    and isinstance(node.args[1], ast.Constant)
                    and isinstance(node.args[1].value, str)
                ):
                    attr_val = node.args[1].value
                    if attr_val.startswith("_") and not attr_val.startswith("__"):
                        key = f"{rel_posix}::{attr_val}"
                        _record_bucket(
                            metrics, "private_dyn_attr", key, f"{loc} {fn}(..., {attr_val!r})"
                        )
                elif not (fn == "getattr" and is_lazy_barrel):
                    _record_bucket(metrics, "dynamic_attr_key", rel_posix, f"{loc} {fn}")

            visit(func, cc_box, prefix, False, in_scope)
            for arg_expr in node.args:
                visit(arg_expr, cc_box, prefix, False, in_scope)
            for kw in node.keywords:
                visit(kw.value, cc_box, prefix, False, in_scope)
            return
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            loc = f"{loc_prefix}{node.lineno}"
            args = node.args
            for arg in (*args.posonlyargs, *args.args, *args.kwonlyargs):
                if _is_bare_any_annotation(arg.annotation):
                    hard_violations.append(
                        Violation(
                            rule_id="quality.bare_any",
                            location=f"{loc_prefix}{arg.lineno}",
                            message=f"parameter {arg.arg!r} of {node.name!r} uses explicit bare Any",
                            hint="Use a concrete type, Protocol, TypeVar, or object + isinstance narrowing.",
                        )
                    )
            if _is_bare_any_annotation(node.returns):
                hard_violations.append(
                    Violation(
                        rule_id="quality.bare_any",
                        location=loc,
                        message=f"return type of {node.name!r} uses explicit bare Any",
                        hint="Use a concrete type, Protocol, TypeVar, or object instead of bare Any.",
                    )
                )
            if node.name == "__getattribute__" or (node.name == "__getattr__" and not is_lazy_barrel):
                _record_bucket(metrics, "dunder_getattr", rel_posix, f"{loc} {node.name}")
            for default in (*args.defaults, *args.kw_defaults):
                if isinstance(default, (ast.List, ast.Dict, ast.Set)):
                    hard_violations.append(
                        Violation(
                            rule_id="quality.mutable_default",
                            location=loc,
                            message=f"function {node.name!r} uses mutable default argument",
                            hint="Default to None and allocate inside the function body.",
                        )
                    )
            for dec in node.decorator_list:
                visit(dec, None, prefix, False, in_scope)
            visit(args, None, prefix, False, in_scope)
            if node.returns is not None:
                visit(node.returns, None, prefix, False, in_scope)
            qname = f"{prefix}{node.name}"
            inner_prefix = f"{qname}."
            inner_cc = [1]
            for stmt in node.body:
                visit(stmt, inner_cc, inner_prefix, in_runtime, True)
            complexity_cc[f"{rel_posix}::{qname}"] = inner_cc[0]
            return
        if isinstance(node, ast.ClassDef):
            class_prefix = f"{prefix}{node.name}."
            for dec in node.decorator_list:
                visit(dec, None, prefix, False, in_scope)
            for base_expr in node.bases:
                visit(base_expr, None, prefix, False, in_scope)
            for kw in node.keywords:
                visit(kw.value, None, prefix, False, in_scope)
            for stmt in node.body:
                visit(stmt, None, class_prefix, in_runtime, True)
            return
        if isinstance(node, ast.If):
            if cc_box is not None:
                cc_box[0] += 1
            is_tc = isinstance(node.test, ast.Name) and node.test.id == "TYPE_CHECKING"
            visit(node.test, cc_box, prefix, False, in_scope)
            child_rt = False if is_tc else in_runtime
            for stmt in node.body:
                visit(stmt, cc_box, prefix, child_rt, in_scope)
            for stmt in node.orelse:
                visit(stmt, cc_box, prefix, child_rt, in_scope)
            return
        if isinstance(node, (ast.For, ast.AsyncFor)):
            if cc_box is not None:
                cc_box[0] += 1
            visit(node.target, cc_box, prefix, False, in_scope)
            visit(node.iter, cc_box, prefix, False, in_scope)
            for stmt in node.body:
                visit(stmt, cc_box, prefix, in_runtime, in_scope)
            for stmt in node.orelse:
                visit(stmt, cc_box, prefix, in_runtime, in_scope)
            return
        if isinstance(node, ast.While):
            if cc_box is not None:
                cc_box[0] += 1
            visit(node.test, cc_box, prefix, False, in_scope)
            for stmt in node.body:
                visit(stmt, cc_box, prefix, in_runtime, in_scope)
            for stmt in node.orelse:
                visit(stmt, cc_box, prefix, in_runtime, in_scope)
            return
        if isinstance(node, (ast.With, ast.AsyncWith)):
            for item in node.items:
                visit(item, cc_box, prefix, False, in_scope)
            for stmt in node.body:
                visit(stmt, cc_box, prefix, in_runtime, in_scope)
            return
        if isinstance(node, (ast.Try, ast.TryStar)):
            for stmt in node.body:
                visit(stmt, cc_box, prefix, in_runtime, in_scope)
            for handler in node.handlers:
                visit(handler, cc_box, prefix, in_runtime, in_scope)
            for stmt in node.orelse:
                visit(stmt, cc_box, prefix, in_runtime, in_scope)
            for stmt in node.finalbody:
                visit(stmt, cc_box, prefix, in_runtime, in_scope)
            return
        if isinstance(node, ast.ExceptHandler):
            if cc_box is not None:
                cc_box[0] += 1
            loc = f"{loc_prefix}{node.lineno}"
            if node.type is None:
                hard_violations.append(
                    Violation(
                        rule_id="quality.bare_except",
                        location=loc,
                        message="bare 'except:' swallows SystemExit and KeyboardInterrupt",
                        hint="Catch specific exception types that you explicitly handle.",
                    )
                )
            elif isinstance(node.type, ast.Name) and node.type.id in ("Exception", "BaseException"):
                _record_bucket(metrics, "broad_except", rel_posix, f"{loc} except {node.type.id}")
                if len(node.body) == 1 and isinstance(node.body[0], (ast.Pass, ast.Continue)):
                    _record_bucket(
                        metrics,
                        "silent_except_pass",
                        rel_posix,
                        f"{loc} except {node.type.id}: {type(node.body[0]).__name__.lower()}",
                    )
            if node.type is not None:
                visit(node.type, cc_box, prefix, False, in_scope)
            for stmt in node.body:
                visit(stmt, cc_box, prefix, in_runtime, in_scope)
            return
        if isinstance(node, ast.Match):
            if cc_box is not None:
                cc_box[0] += len(node.cases)
            visit(node.subject, cc_box, prefix, False, in_scope)
            for case in node.cases:
                visit(case.pattern, cc_box, prefix, False, in_scope)
                if case.guard is not None:
                    visit(case.guard, cc_box, prefix, False, in_scope)
                for stmt in case.body:
                    visit(stmt, cc_box, prefix, in_runtime, in_scope)
            return
        if isinstance(node, ast.ImportFrom):
            handle_import_from(node, in_runtime, in_scope)
            return
        if isinstance(node, ast.Import):
            handle_import(node, in_runtime, in_scope)
            return
        if isinstance(node, ast.AnnAssign):
            if _is_bare_any_annotation(node.annotation):
                target_label = ast.unparse(node.target)
                hard_violations.append(
                    Violation(
                        rule_id="quality.bare_any",
                        location=f"{loc_prefix}{node.lineno}",
                        message=f"annotated assignment {target_label!r} uses explicit bare Any",
                        hint="Use a concrete type, Protocol, or object instead of bare Any.",
                    )
                )
            visit(node.target, cc_box, prefix, False, in_scope)
            visit(node.annotation, cc_box, prefix, False, in_scope)
            if node.value is not None:
                visit(node.value, cc_box, prefix, False, in_scope)
            return
        if isinstance(node, ast.Assert):
            _record_bucket(metrics, "assert_in_src", rel_posix, f"{loc_prefix}{node.lineno}")
            visit(node.test, cc_box, prefix, False, in_scope)
            if node.msg is not None:
                visit(node.msg, cc_box, prefix, False, in_scope)
            return
        if isinstance(node, ast.BoolOp):
            if cc_box is not None:
                cc_box[0] += len(node.values) - 1
            for val_expr in node.values:
                visit(val_expr, cc_box, prefix, False, in_scope)
            return
        if isinstance(node, ast.IfExp):
            if cc_box is not None:
                cc_box[0] += 1
            visit(node.test, cc_box, prefix, False, in_scope)
            visit(node.body, cc_box, prefix, False, in_scope)
            visit(node.orelse, cc_box, prefix, False, in_scope)
            return
        if isinstance(node, ast.comprehension):
            if cc_box is not None:
                cc_box[0] += 1 + len(node.ifs)
            visit(node.target, cc_box, prefix, False, in_scope)
            visit(node.iter, cc_box, prefix, False, in_scope)
            for if_clause in node.ifs:
                visit(if_clause, cc_box, prefix, False, in_scope)
            return
        for field_val in node.__dict__.values():
            if isinstance(field_val, ast.AST):
                visit(field_val, cc_box, prefix, False, in_scope)
            elif isinstance(field_val, list):
                for item in field_val:
                    if isinstance(item, ast.AST):
                        visit(item, cc_box, prefix, False, in_scope)

    for stmt in tree.body:
        visit(stmt, None, "", True, False)

    if pending_tgts is not None:
        raw_tgt_edges[mod_name] = pending_tgts


def _extract_exported_symbols_from_tree(tree: ast.Module) -> set[str]:
    """Collect symbols statically defined, imported, or declared in __all__/_EXPORT_MAP/_LAZY_IMPORTS."""
    symbols: set[str] = set()
    for node in tree.body:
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


def _extract_exported_symbols(mod: ParsedModule) -> set[str]:
    return _extract_exported_symbols_from_tree(mod.tree)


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


def _collect_lazy_map_data(
    rel_posix: str,
    mod_name: str,
    source_non_empty: bool,
    tree: ast.Module,
) -> tuple[list[tuple[str, str, str | None]], list[Violation]]:
    """Extract lazy-import target references and structural errors from a single module AST."""
    targets: list[tuple[str, str, str | None]] = []
    errors: list[Violation] = []

    if mod_name == "penna":
        found = _find_top_assignment(tree, "_LAZY")
        if found and isinstance(found[1], ast.Dict):
            for k, v in zip(found[1].keys, found[1].values, strict=True):
                if (
                    isinstance(k, ast.Constant)
                    and isinstance(k.value, str)
                    and isinstance(v, ast.Constant)
                    and isinstance(v.value, str)
                ):
                    targets.append((f"src/penna/__init__.py:{v.lineno}", f"penna.{v.value}", k.value))
    elif mod_name == "penna.cli.app":
        found = _find_top_assignment(tree, "_LAZY_IMPORTS")
        if found and isinstance(found[1], ast.Dict):
            for v in found[1].values:
                if isinstance(v, ast.Tuple) and len(v.elts) == 2:
                    m_elt, a_elt = v.elts
                    if isinstance(m_elt, ast.Constant) and isinstance(m_elt.value, str):
                        attr = (
                            a_elt.value
                            if isinstance(a_elt, ast.Constant) and isinstance(a_elt.value, str)
                            else None
                        )
                        targets.append((f"src/penna/cli/app.py:{v.lineno}", m_elt.value, attr))
    elif mod_name == "penna.cli.commands":
        found = _find_top_assignment(tree, "_EXPORT_MAP")
        if found and isinstance(found[1], ast.Dict):
            for k, v in zip(found[1].keys, found[1].values, strict=True):
                if (
                    isinstance(k, ast.Constant)
                    and isinstance(k.value, str)
                    and isinstance(v, ast.Constant)
                    and isinstance(v.value, str)
                ):
                    targets.append(
                        (
                            f"src/penna/cli/commands/__init__.py:{v.lineno}",
                            f"penna.cli.commands.{v.value}",
                            k.value,
                        )
                    )
    elif mod_name == "penna.cli.launch":
        found = _find_top_assignment(tree, "_BACKGROUND_PRELOAD_MODULES")
        if found and isinstance(found[1], (ast.Tuple, ast.List)):
            for elt in found[1].elts:
                if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
                    targets.append((f"src/penna/cli/launch.py:{elt.lineno}", elt.value, None))

    if rel_posix in LAZY_BARREL_MODULES and source_non_empty:
        found = _find_top_assignment(tree, "_LAZY_IMPORTS")
        if found is None or not isinstance(found[1], ast.Dict):
            errors.append(
                Violation(
                    rule_id="magic.lazy_target_broken",
                    location=f"src/penna/{rel_posix}:1",
                    message=f"lazy barrel {mod_name} must define a static dict literal _LAZY_IMPORTS",
                    hint="Declare _LAZY_IMPORTS as a dict mapping export names to (module, attr) tuples.",
                )
            )
            return targets, errors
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
                    targets.append((f"src/penna/{rel_posix}:{v.lineno}", m_elt.value, a_elt.value))
                    continue
            errors.append(
                Violation(
                    rule_id="magic.lazy_target_broken",
                    location=f"src/penna/{rel_posix}:{k.lineno}",
                    message=f"lazy barrel entry {k.value!r} must map to a (module, attr) string tuple",
                    hint="Use a static ('penna.subpkg.mod', 'symbol') tuple.",
                )
            )
        all_found = _find_top_assignment(tree, "__all__")
        if all_found is not None and isinstance(all_found[1], (ast.List, ast.Tuple)):
            local_defs = {
                node.name
                for node in tree.body
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
            }
            for elt in all_found[1].elts:
                if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
                    if elt.value not in lazy_keys and elt.value not in local_defs:
                        errors.append(
                            Violation(
                                rule_id="magic.lazy_target_broken",
                                location=f"src/penna/{rel_posix}:{elt.lineno}",
                                message=f"__all__ symbol {elt.value!r} is missing from _LAZY_IMPORTS",
                                hint="Add the export to _LAZY_IMPORTS or remove it from __all__.",
                            )
                        )
    return targets, errors


def _verify_collected_lazy_maps(
    lazy_data_by_mod: dict[str, tuple[list[tuple[str, str, str | None]], list[Violation]]],
    all_mods: set[str],
    exported_by_mod: dict[str, set[str]],
    metrics: ScanMetrics,
) -> None:
    """Verify collected lazy import entries against discovered modules and exported symbol tables."""
    ordered_mods: list[str] = ["penna", "penna.cli.app", "penna.cli.commands", "penna.cli.launch"]
    for rel_posix in sorted(LAZY_BARREL_MODULES):
        parts = ["penna", *Path(rel_posix).with_suffix("").parts]
        if parts[-1] == "__init__":
            parts = parts[:-1]
        ordered_mods.append(".".join(parts))

    for mod_key in ordered_mods:
        entry = lazy_data_by_mod.get(mod_key)
        if entry is None:
            continue
        targets, errors = entry
        metrics.hard_violations.extend(errors)
        for src_loc, target_mod_name, sym_name in targets:
            if not target_mod_name.startswith("penna"):
                continue
            if target_mod_name not in all_mods:
                metrics.hard_violations.append(
                    Violation(
                        rule_id="magic.lazy_target_broken",
                        location=src_loc,
                        message=f"lazy import target module {target_mod_name!r} does not exist",
                        hint="Update the lazy map to point at the current module path.",
                    )
                )
                continue
            if sym_name is None:
                continue
            exported = exported_by_mod.get(target_mod_name, set())
            sub_mod_name = f"{target_mod_name}.{sym_name}"
            if sym_name not in exported and sub_mod_name not in all_mods:
                metrics.hard_violations.append(
                    Violation(
                        rule_id="magic.lazy_target_broken",
                        location=src_loc,
                        message=f"lazy import symbol {target_mod_name}.{sym_name} not found in target AST",
                        hint="Ensure the symbol exists in the target module or update the lazy table.",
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


def _extract_worker_source_entry(
    rel_posix: str, tree: ast.Module
) -> tuple[str, int | None, str | None]:
    found = _find_top_assignment(tree, "WORKER_SOURCE")
    if found is None:
        return (rel_posix, None, None)
    lineno, expr = found
    if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
        return (rel_posix, lineno, expr.value)
    return (rel_posix, lineno, None)


def _scan_worker_source_entry(
    entry: tuple[str, int | None, str | None] | None, metrics: ScanMetrics
) -> None:
    """Statically parse and security-check embedded WORKER_SOURCE in tools/remote/worker_src.py."""
    if entry is None:
        return
    rel_posix, lineno, worker_src = entry
    if lineno is None:
        metrics.hard_violations.append(
            Violation(
                rule_id="security.worker_source_syntax",
                location=f"src/penna/{rel_posix}:1",
                message="missing top-level WORKER_SOURCE assignment",
                hint="Assign WORKER_SOURCE to a static string literal containing the remote worker script.",
            )
        )
        return
    if worker_src is None:
        metrics.hard_violations.append(
            Violation(
                rule_id="security.worker_source_syntax",
                location=f"src/penna/{rel_posix}:{lineno}",
                message="WORKER_SOURCE must be a static string literal",
                hint="Use a plain triple-quoted string literal so guard.py can verify its AST.",
            )
        )
        return

    line_offset = lineno - 1
    virtual_name = f"src/penna/{rel_posix}::WORKER_SOURCE"
    try:
        tree = ast.parse(worker_src, filename=virtual_name)
        compile(tree, virtual_name, "exec")
    except SyntaxError as exc:
        err_line = line_offset + (exc.lineno or 1)
        metrics.hard_violations.append(
            Violation(
                rule_id="security.worker_source_syntax",
                location=f"src/penna/{rel_posix}:{err_line}",
                message=f"invalid Python syntax in WORKER_SOURCE: {exc.msg}",
                hint="Fix the syntax error inside WORKER_SOURCE.",
            )
        )
        return

    for node in ast.walk(tree):
        node_line = line_offset + (
            node.lineno if isinstance(node, (ast.stmt, ast.expr, ast.excepthandler)) else 1
        )
        loc = f"src/penna/{rel_posix}:{node_line}"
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
                location=f"src/penna/{rel_posix}:{line_offset + scope_line}",
                message=f"undefined name {var_name!r} referenced in WORKER_SOURCE scope {scope_name!r}",
                hint="Import or define the symbol inside WORKER_SOURCE (it runs standalone without penna).",
            )
        )


def _scan_worker_source(modules_by_name: dict[str, ParsedModule], metrics: ScanMetrics) -> None:
    worker_mod = modules_by_name.get("penna.tools.remote.worker_src")
    if worker_mod is None:
        return
    _scan_worker_source_entry(_extract_worker_source_entry(worker_mod.rel_posix, worker_mod.tree), metrics)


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
        if not TAUTOLOGICAL_ASSERT_PREFILTER_RE.search(src):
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


def scan_repo(root: Path, *, keep_trees: bool = True) -> tuple[list[ParsedModule], ScanMetrics]:
    """Scan src/penna/, web/src/, and tests/ in a single AST and token pass per module.

    When keep_trees is False, each module's source and AST are released immediately after
    scanning (ParsedModule.source is '' and ParsedModule.tree is a shared empty Module)
    so callers that only consume ScanMetrics and file counts avoid retaining all ASTs.
    """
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

    entries: list[tuple[Path, str, str, str, tuple[str, ...]]] = []
    for py in sorted(pkg_dir.rglob("*.py")):
        rel_posix, mod_name, subpkg, pkg_parts = _module_identity(py, pkg_dir)
        entries.append((py, rel_posix, mod_name, subpkg, pkg_parts))

    all_mods = {mod_name for _, _, mod_name, _, _ in entries}
    non_empty_mods: set[str] = set()
    raw_tgt_edges: dict[str, set[str]] = {}
    exported_by_mod: dict[str, set[str]] = {}
    lazy_data_by_mod: dict[str, tuple[list[tuple[str, str, str | None]], list[Violation]]] = {}
    worker_source_entry: tuple[str, int | None, str | None] | None = None
    modules: list[ParsedModule] = []

    for py, rel_posix, mod_name, subpkg, pkg_parts in entries:
        source = py.read_text(encoding="utf-8")
        lines = source.splitlines()
        source_non_empty = bool(source.strip())
        if source_non_empty:
            non_empty_mods.add(mod_name)

        _scan_lines_and_tokens(
            rel_posix, source, lines, metrics, check_comments=True, check_packed=True
        )
        tree = ast.parse(source, filename=str(py))
        _scan_module_ast(
            rel_posix,
            mod_name,
            subpkg,
            pkg_parts,
            source_non_empty,
            tree,
            all_mods,
            raw_tgt_edges,
            metrics,
        )
        exported_by_mod[mod_name] = _extract_exported_symbols_from_tree(tree)
        if mod_name in _LAZY_MAP_SOURCE_MODS or rel_posix in LAZY_BARREL_MODULES:
            lazy_data_by_mod[mod_name] = _collect_lazy_map_data(
                rel_posix, mod_name, source_non_empty, tree
            )
        if mod_name == "penna.tools.remote.worker_src":
            worker_source_entry = _extract_worker_source_entry(rel_posix, tree)

        line_count = len(lines)
        metrics.module_line_counts[rel_posix] = line_count
        if line_count > OVERSIZED_MODULE_LINE_CAP:
            metrics.buckets["oversized_modules"][rel_posix] = line_count
            metrics.bucket_locations["oversized_modules"][rel_posix].append(
                f"src/penna/{rel_posix}:1 ({line_count}L > {OVERSIZED_MODULE_LINE_CAP}L)"
            )

        if keep_trees:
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
        else:
            modules.append(
                ParsedModule(
                    path=py,
                    rel_posix=rel_posix,
                    mod_name=mod_name,
                    subpkg=subpkg,
                    pkg_parts=pkg_parts,
                    source="",
                    tree=_EMPTY_AST_MODULE,
                )
            )
        del tree, source, lines

    for src_mod, tgts in raw_tgt_edges.items():
        dst_edges = metrics.mod_graph[src_mod]
        for tgt in tgts:
            if tgt in non_empty_mods:
                dst_edges.add(tgt)

    for _, rel_posix, mod_name, _, _ in entries:
        fanout = len(metrics.mod_graph.get(mod_name, set()))
        if fanout > HIGH_FANOUT_MODULE_CAP:
            metrics.buckets["high_fanout_modules"][rel_posix] = fanout
            metrics.bucket_locations["high_fanout_modules"][rel_posix].append(
                f"src/penna/{rel_posix}:1 ({fanout} internal modules > {HIGH_FANOUT_MODULE_CAP})"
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

    _verify_collected_lazy_maps(lazy_data_by_mod, all_mods, exported_by_mod, metrics)
    _scan_worker_source_entry(worker_source_entry, metrics)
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


def _git_base_line_counts(root: Path, base_ref: str) -> tuple[dict[str, int] | None, str | None]:
    """Return per-file line counts for src/penna/**/*.py at merge-base(HEAD, base_ref).

    Returns (None, None) when root has no .git marker (non-git synthetic repos).
    Returns (None, error_message) when .git exists but base_ref cannot be resolved or read.
    """
    if not (root / ".git").exists():
        return None, None

    missing_ref_msg = (
        f"Unable to resolve git base ref {base_ref!r} via merge-base HEAD; "
        "fetch the base branch (e.g. 'git fetch origin master') or checkout with fetch-depth: 0."
    )
    try:
        mb = subprocess.run(
            ["git", "-C", str(root), "merge-base", "HEAD", base_ref],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
    except OSError as exc:
        return None, f"{missing_ref_msg} ({exc})"
    if mb.returncode != 0 or not mb.stdout.strip():
        return None, missing_ref_msg
    base_commit = mb.stdout.strip().splitlines()[0].strip()

    try:
        ls_proc = subprocess.run(
            ["git", "-C", str(root), "ls-tree", "-r", "-z", "--full-tree", base_commit, "--", "src/penna"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
    except OSError as exc:
        return None, f"Unable to run git ls-tree at {base_commit[:12]}: {exc}"
    if ls_proc.returncode != 0:
        return None, f"git ls-tree failed at {base_commit[:12]}: {ls_proc.stderr.strip()}"

    prefix = "src/penna/"
    blobs: list[tuple[str, str]] = []
    for entry in ls_proc.stdout.split("\0"):
        if not entry:
            continue
        meta, sep, repo_path = entry.partition("\t")
        if not sep or not repo_path.endswith(".py") or not repo_path.startswith(prefix):
            continue
        meta_parts = meta.split()
        if len(meta_parts) != 3 or meta_parts[1] != "blob":
            continue
        blobs.append((meta_parts[2], repo_path[len(prefix) :]))

    if not blobs:
        return {}, None

    batch_input = "".join(f"{sha}\n" for sha, _ in blobs).encode("ascii")
    try:
        cat_proc = subprocess.run(
            ["git", "-C", str(root), "cat-file", "--batch"],
            input=batch_input,
            capture_output=True,
            check=False,
        )
    except OSError as exc:
        return None, f"Unable to run git cat-file --batch at {base_commit[:12]}: {exc}"
    if cat_proc.returncode != 0:
        stderr_text = cat_proc.stderr.decode("utf-8", errors="replace").strip()
        return None, f"git cat-file --batch failed at {base_commit[:12]}: {stderr_text}"

    raw = cat_proc.stdout
    pos = 0
    counts: dict[str, int] = {}
    for expected_sha, rel_posix in blobs:
        nl = raw.find(b"\n", pos)
        if nl == -1:
            return None, f"Truncated git cat-file --batch header for {rel_posix} ({expected_sha[:12]})"
        header = raw[pos:nl].decode("utf-8", errors="replace")
        pos = nl + 1
        parts = header.split()
        if len(parts) != 3 or parts[1] != "blob":
            return None, f"Unexpected git cat-file --batch header {header!r} for {rel_posix}"
        try:
            size = int(parts[2])
        except ValueError:
            return None, f"Invalid blob size in git cat-file --batch header {header!r} for {rel_posix}"
        if pos + size > len(raw):
            return None, f"Truncated git cat-file --batch payload for {rel_posix} ({expected_sha[:12]})"
        blob_bytes = raw[pos : pos + size]
        pos += size
        if pos < len(raw) and raw[pos : pos + 1] == b"\n":
            pos += 1
        counts[rel_posix] = len(blob_bytes.decode("utf-8", errors="replace").splitlines())

    return counts, None


def evaluate_guard(
    root: Path,
    baseline: Baseline,
    *,
    with_mypy_cli: bool = False,
    strict_stale: bool = False,
    git_base_ref: str | None = DEFAULT_GIT_BASE_REF,
    preparsed: tuple[list[ParsedModule], ScanMetrics] | None = None,
) -> GuardReport:
    modules, metrics = preparsed if preparsed is not None else scan_repo(root, keep_trees=False)
    report = GuardReport(files_scanned=len(modules))
    report.violations.extend(metrics.hard_violations)
    _check_waivers(baseline.waivers, report)

    git_mode = False
    if git_base_ref and (root / ".git").exists():
        git_mode = True
        git_counts, git_error = _git_base_line_counts(root, git_base_ref)
        if git_error is not None:
            report.violations.append(
                Violation(
                    rule_id="ratchet.git_line_ceiling",
                    location="scripts/guard.py:1",
                    message=git_error,
                    hint="Ensure the base ref is available locally or pass --git-base-ref '' to disable git ceiling mode.",
                )
            )
        elif git_counts is not None:
            for rel_posix, actual_lines in sorted(metrics.module_line_counts.items()):
                if rel_posix in git_counts:
                    base_lines = git_counts[rel_posix]
                    ceiling = max(OVERSIZED_MODULE_LINE_CAP, base_lines)
                    origin = (
                        f"{git_base_ref} ({base_lines}L)"
                        if base_lines > OVERSIZED_MODULE_LINE_CAP
                        else f"new-file cap {OVERSIZED_MODULE_LINE_CAP}L"
                    )
                else:
                    ceiling = OVERSIZED_MODULE_LINE_CAP
                    origin = f"new-file cap {OVERSIZED_MODULE_LINE_CAP}L"
                if actual_lines > ceiling:
                    report.violations.append(
                        Violation(
                            rule_id="ratchet.git_line_ceiling",
                            location=f"src/penna/{rel_posix}:1",
                            message=f"module line count {actual_lines} > ceiling {ceiling} (source: {origin})",
                            hint=(
                                f"Split code into a cohesive sibling module so {rel_posix} "
                                f"stays at or below {ceiling} lines."
                            ),
                        )
                    )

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
        if git_mode and bucket_name == "oversized_modules":
            continue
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
    git_base_ref: str | None = DEFAULT_GIT_BASE_REF,
) -> Baseline:
    _, metrics = scan_repo(root, keep_trees=False)
    git_mode = bool(git_base_ref) and (root / ".git").exists()
    cap = existing.complexity_cap if existing is not None else DEFAULT_COMPLEXITY_CAP
    cc_over = {k: v for k, v in sorted(metrics.complexity_cc.items()) if v > cap}
    buckets: dict[str, dict[str, int]] = {}
    for name in RATCHET_BUCKETS:
        if git_mode and name == "oversized_modules":
            buckets[name] = {}
        else:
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
    git_base_ref: str | None = DEFAULT_GIT_BASE_REF,
) -> list[str]:
    existing = load_baseline(baseline_path)
    _, metrics = scan_repo(root, keep_trees=False)
    git_mode = bool(git_base_ref) and (root / ".git").exists()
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
        if git_mode and name == "oversized_modules":
            for key, old_cap in sorted(old_map.items()):
                changes.append(f"{name}[{key}]: {old_cap} -> removed (git line ceiling mode)")
            existing.buckets[name] = {}
            continue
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
    parser.add_argument(
        "--git-base-ref",
        default=DEFAULT_GIT_BASE_REF,
        help="Git base ref for per-file line ceilings (empty string disables git mode)",
    )
    parser.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON summary")
    args = parser.parse_args(argv)

    root: Path = args.root.resolve()
    baseline_path: Path = args.baseline.resolve()
    git_base_ref: str | None = args.git_base_ref or None

    if args.init_baseline:
        existing = load_baseline(baseline_path) if baseline_path.is_file() else None
        baseline = build_baseline_from_repo(
            root,
            existing=existing,
            with_mypy_cli=args.with_mypy_cli,
            git_base_ref=git_base_ref,
        )
        save_baseline(baseline_path, baseline)
        print(f"guard: wrote baseline to {baseline_path}")
        return 0

    if args.tighten:
        changes = tighten_baseline(
            root,
            baseline_path,
            with_mypy_cli=args.with_mypy_cli,
            git_base_ref=git_base_ref,
        )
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
        git_base_ref=git_base_ref,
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
