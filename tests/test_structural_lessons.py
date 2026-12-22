"""Structural AST lint and invariant tests encoding recurring CI bug classes."""

from __future__ import annotations

import ast
import functools
from pathlib import Path

from penna.cli.commands.settings_cmd import HIDDEN_CONFIG_UI_KEYS
from penna.config.specs import CONFIG_GROUP_MAP, CONFIG_GROUPS, CONFIG_SPECS
from penna.sandbox.sandbox import SandboxPolicy, build_bwrap_argv, build_wsl_argv
from penna.utils.redact import _TOKEN_PREFIXES, _secret_patterns, redact

_REPO_ROOT = Path(__file__).resolve().parent.parent
_SRC_ROOT = _REPO_ROOT / "src" / "penna"
_TESTS_ROOT = _REPO_ROOT / "tests"
_LIFECYCLE_FILE = _SRC_ROOT / "cli" / "lifecycle.py"
_WINDOWS_ONLY_MODULES = frozenset({"msvcrt", "winreg"})
_WINDOWS_ONLY_ATTRS = frozenset({("ctypes", "windll"), ("msvcrt", "get_osfhandle")})
_MAX_CONFIG_DESC_LEN = 60
_MAJOR_TOKEN_FAMILIES: tuple[tuple[str, str], ...] = (
    ("sk-", "0000000000000000"),
    ("sk_live_", "0000000000000000"),
    ("ghp_", "0000000000000000"),
    ("github_pat_", "0000000000000000"),
    ("xoxa-", "0000000000000000"),
    ("xoxb-", "0000000000000000"),
    ("xoxp-", "0000000000000000"),
    ("AKIA", "0123456789ABCDEF"),
)


@functools.cache
def _read_text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


@functools.cache
def _parse_file(path: Path) -> ast.Module:
    return ast.parse(_read_text(path), filename=str(path))


def _iter_py_files(root: Path) -> list[Path]:
    return sorted(p for p in root.rglob("*.py") if p.is_file())


def _rel(path: Path) -> str:
    return path.relative_to(_REPO_ROOT).as_posix()


def _is_slotted_dataclass(node: ast.ClassDef) -> bool:
    for deco in node.decorator_list:
        if not isinstance(deco, ast.Call):
            continue
        func = deco.func
        is_dc = (isinstance(func, ast.Name) and func.id == "dataclass") or (
            isinstance(func, ast.Attribute) and func.attr == "dataclass"
        )
        if not is_dc:
            continue
        for kw in deco.keywords:
            if kw.arg == "slots" and isinstance(kw.value, ast.Constant) and kw.value.value is True:
                return True
    return False


def _zero_arg_super_lines(node: ast.AST) -> list[int]:
    lines: list[int] = []
    stack: list[ast.AST] = list(ast.iter_child_nodes(node))
    while stack:
        cur = stack.pop()
        if isinstance(cur, ast.ClassDef):
            continue
        if (
            isinstance(cur, ast.Call)
            and isinstance(cur.func, ast.Name)
            and cur.func.id == "super"
            and not cur.args
            and not cur.keywords
        ):
            lines.append(cur.lineno)
        stack.extend(ast.iter_child_nodes(cur))
    return sorted(lines)


def test_no_slotted_dataclass_zero_arg_super_in_init_subclass() -> None:
    violations: list[str] = []
    for path in _iter_py_files(_SRC_ROOT):
        if "__init_subclass__" not in _read_text(path):
            continue
        tree = _parse_file(path)
        for node in ast.walk(tree):
            if not isinstance(node, ast.ClassDef) or not _is_slotted_dataclass(node):
                continue
            for item in node.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and item.name == "__init_subclass__":
                    for lineno in _zero_arg_super_lines(item):
                        violations.append(f"{_rel(path)}:{lineno} ({node.name}.__init_subclass__)")
    assert not violations, (
        "Slotted @dataclass __init_subclass__ must not use zero-arg super() "
        "(fails on Python 3.11/3.12):\n" + "\n".join(violations)
    )


def _is_attr_cmp(test: ast.expr, obj: str, attr: str, value: str) -> bool:
    if isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not):
        return _is_attr_cmp(test.operand, obj, attr, value)
    if isinstance(test, ast.BoolOp):
        return any(_is_attr_cmp(v, obj, attr, value) for v in test.values)
    if not isinstance(test, ast.Compare) or len(test.ops) != 1 or len(test.comparators) != 1:
        return False
    if not isinstance(test.ops[0], (ast.Eq, ast.NotEq)):
        return False
    left, right = test.left, test.comparators[0]
    for a, b in ((left, right), (right, left)):
        if (
            isinstance(a, ast.Attribute)
            and isinstance(a.value, ast.Name)
            and a.value.id == obj
            and a.attr == attr
            and isinstance(b, ast.Constant)
            and b.value == value
        ):
            return True
    return False


def _windows_only_usages_in_stmts(stmts: list[ast.stmt]) -> list[tuple[int, str]]:
    hits: list[tuple[int, str]] = []
    stack: list[ast.AST] = list(stmts)
    while stack:
        cur = stack.pop()
        if isinstance(cur, ast.If) and _is_attr_cmp(cur.test, "sys", "platform", "win32"):
            continue
        if isinstance(cur, ast.Import):
            for alias in cur.names:
                top = alias.name.split(".")[0]
                if top in _WINDOWS_ONLY_MODULES:
                    hits.append((cur.lineno, f"import {alias.name}"))
        elif isinstance(cur, ast.ImportFrom) and cur.module:
            top = cur.module.split(".")[0]
            if top in _WINDOWS_ONLY_MODULES:
                hits.append((cur.lineno, f"from {cur.module} import ..."))
        elif (
            isinstance(cur, ast.Attribute)
            and isinstance(cur.value, ast.Name)
            and (cur.value.id, cur.attr) in _WINDOWS_ONLY_ATTRS
        ):
            hits.append((cur.lineno, f"{cur.value.id}.{cur.attr}"))
        stack.extend(ast.iter_child_nodes(cur))
    return sorted(hits)


def test_no_os_name_nt_guarding_windows_only_stdlib() -> None:
    violations: list[str] = []
    for path in _iter_py_files(_SRC_ROOT):
        text = _read_text(path)
        if "name" not in text or "nt" not in text:
            continue
        tree = _parse_file(path)
        for node in ast.walk(tree):
            if not isinstance(node, ast.If) or not _is_attr_cmp(node.test, "os", "name", "nt"):
                continue
            for lineno, detail in _windows_only_usages_in_stmts([*node.body, *node.orelse]):
                violations.append(f"{_rel(path)}:{lineno} ({detail})")
    violations = sorted(set(violations))
    assert not violations, (
        "Use `sys.platform == \"win32\"` instead of `os.name == \"nt\"` when guarding "
        "Windows-only stdlib imports/attributes:\n" + "\n".join(violations)
    )


def test_no_direct_shutdown_default_executor_with_timeout_outside_lifecycle() -> None:
    violations: list[str] = []
    files = [*_iter_py_files(_SRC_ROOT), *_iter_py_files(_TESTS_ROOT)]
    for path in files:
        if path.resolve() == _LIFECYCLE_FILE.resolve():
            continue
        if "shutdown_default_executor" not in _read_text(path):
            continue
        tree = _parse_file(path)
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "shutdown_default_executor"
                and (node.args or any(kw.arg == "timeout" for kw in node.keywords))
            ):
                violations.append(f"{_rel(path)}:{node.lineno}")
    assert not violations, (
        "Do not call .shutdown_default_executor(timeout=...) outside src/penna/cli/lifecycle.py "
        "(use drain_default_executor for Python 3.11 compatibility):\n" + "\n".join(violations)
    )


def _is_path_stat_setattr(node: ast.Call) -> ast.expr | None:
    if not (isinstance(node.func, ast.Attribute) and node.func.attr == "setattr"):
        return None
    if len(node.args) < 3:
        return None
    target, attr_name, replacement = node.args[0], node.args[1], node.args[2]
    is_path = (isinstance(target, ast.Name) and target.id == "Path") or (
        isinstance(target, ast.Attribute)
        and isinstance(target.value, ast.Name)
        and target.value.id == "pathlib"
        and target.attr == "Path"
    )
    is_stat = isinstance(attr_name, ast.Constant) and attr_name.value in ("stat", "lstat")
    if is_path and is_stat:
        return replacement
    return None


def _resolve_calls_in_node(node: ast.AST) -> list[int]:
    return sorted(
        sub.lineno
        for sub in ast.walk(node)
        if isinstance(sub, ast.Call)
        and isinstance(sub.func, ast.Attribute)
        and sub.func.attr == "resolve"
    )


def _collect_recursive_stat_patches(
    node: ast.AST,
    scopes: list[dict[str, ast.FunctionDef | ast.AsyncFunctionDef]],
    rel_path: str,
    violations: list[str],
) -> None:
    local_funcs: dict[str, ast.FunctionDef | ast.AsyncFunctionDef] = {}
    body = getattr(node, "body", None)
    if isinstance(body, list):
        for stmt in body:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                local_funcs[stmt.name] = stmt
    scopes.append(local_funcs)
    try:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.Call):
                replacement = _is_path_stat_setattr(child)
                if replacement is not None:
                    target_fn: ast.AST | None = None
                    label = "<lambda>"
                    if isinstance(replacement, ast.Lambda):
                        target_fn = replacement.body
                    elif isinstance(replacement, ast.Name):
                        label = replacement.id
                        for scope in reversed(scopes):
                            if replacement.id in scope:
                                target_fn = scope[replacement.id]
                                break
                    if target_fn is not None:
                        for lineno in _resolve_calls_in_node(target_fn):
                            violations.append(f"{rel_path}:{lineno} ({label} calls .resolve())")
            _collect_recursive_stat_patches(child, scopes, rel_path, violations)
    finally:
        scopes.pop()


def test_no_recursive_path_resolve_inside_monkeypatched_path_stat() -> None:
    violations: list[str] = []
    for path in _iter_py_files(_TESTS_ROOT):
        text = _read_text(path)
        if "setattr" not in text or "stat" not in text:
            continue
        tree = _parse_file(path)
        _collect_recursive_stat_patches(tree, [], _rel(path), violations)
    violations = sorted(set(violations))
    assert not violations, (
        "Functions monkeypatched onto Path.stat/Path.lstat must not call .resolve() "
        "(use os.path.realpath(os.fspath(self))):\n" + "\n".join(violations)
    )


def test_redact_token_prefixes_all_match_compiled_secret_patterns() -> None:
    assert _TOKEN_PREFIXES
    patterns = _secret_patterns()
    assert patterns
    dummy_suffix = "0000000000000000"

    unmatched_prefixes: list[str] = []
    for prefix in _TOKEN_PREFIXES:
        sample = f"{prefix}{dummy_suffix}"
        matched_rx = any(rx.search(sample) for rx, _ in patterns)
        redacted = redact(f"value {sample}")
        if not matched_rx or dummy_suffix in redacted or "***" not in redacted:
            unmatched_prefixes.append(f"{prefix!r} (matched_rx={matched_rx}, redacted={redacted!r})")
    assert not unmatched_prefixes, (
        "Entries in _TOKEN_PREFIXES failed redaction:\n" + "\n".join(unmatched_prefixes)
    )

    unmatched_families: list[str] = []
    for prefix, suffix in _MAJOR_TOKEN_FAMILIES:
        sample = f"{prefix}{suffix}"
        redacted = redact(f"value {sample}")
        if suffix in redacted or "***" not in redacted:
            unmatched_families.append(f"{prefix!r} -> {redacted!r}")
    assert not unmatched_families, (
        "Major token families failed redaction:\n" + "\n".join(unmatched_families)
    )


def test_bwrap_and_wsl_sandbox_unshare_pid_when_new_session(tmp_path: Path) -> None:
    cases = [
        ("bwrap-isolated", build_bwrap_argv(SandboxPolicy(workspace_root=tmp_path), ["echo", "hi"], only_existing=False)),
        (
            "bwrap-network",
            build_bwrap_argv(SandboxPolicy(workspace_root=tmp_path, allow_network=True), ["echo", "hi"], only_existing=False),
        ),
        ("wsl-isolated", build_wsl_argv(SandboxPolicy(workspace_root=tmp_path), ["echo", "hi"], only_existing=False)),
        (
            "wsl-distro-network",
            build_wsl_argv(
                SandboxPolicy(workspace_root=tmp_path, allow_network=True, wsl_distro="Ubuntu"),
                ["echo", "hi"],
                only_existing=False,
            ),
        ),
    ]
    for label, cmd in cases:
        assert "--new-session" in cmd, f"{label}: expected --new-session in {cmd}"
        assert "--unshare-pid" in cmd, f"{label}: missing --unshare-pid alongside --new-session in {cmd}"
        assert "--die-with-parent" in cmd, f"{label}: missing --die-with-parent alongside --new-session in {cmd}"


def test_visible_config_specs_have_valid_groups_and_concise_descriptions() -> None:
    assert CONFIG_GROUPS
    for group in CONFIG_GROUPS:
        assert group.title.strip(), f"CONFIG_GROUPS entry {group.id!r} has empty title"
        assert group.description.strip(), f"CONFIG_GROUPS entry {group.id!r} has empty description"

    invalid_groups: list[str] = []
    invalid_descs: list[str] = []
    for key, spec in CONFIG_SPECS.items():
        if key not in HIDDEN_CONFIG_UI_KEYS and spec.group not in CONFIG_GROUP_MAP:
            invalid_groups.append(f"{key}: group={spec.group!r}")
        desc = spec.description
        if not desc.strip():
            invalid_descs.append(f"{key}: empty description")
        elif len(desc) > _MAX_CONFIG_DESC_LEN:
            invalid_descs.append(f"{key}: len={len(desc)} > {_MAX_CONFIG_DESC_LEN} ({desc!r})")
        elif "\u2014" in desc:
            invalid_descs.append(f"{key}: contains em-dash ({desc!r})")

    assert not invalid_groups, "Visible CONFIG_SPECS keys with invalid group:\n" + "\n".join(invalid_groups)
    assert not invalid_descs, "CONFIG_SPECS description violations:\n" + "\n".join(invalid_descs)
