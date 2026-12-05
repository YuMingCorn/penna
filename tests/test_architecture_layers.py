"""Architecture lint for src/penna: layer boundaries and coupling ratchets (rules measured by scripts/coupling_report.py)."""

from __future__ import annotations

import re
from collections.abc import Collection
from pathlib import Path

from .coupling_helpers import assert_known_module_cycles, assert_ratchet, coupling, penna_graph

PKG = Path(__file__).resolve().parents[1] / "src" / "penna"

DOMAIN_SUBPKGS = ("runtime", "model", "context", "permission", "task", "tools", "cli")

# Subpackages that must never import the presentation layer (cli)
NO_UI_SUBPKGS = ("runtime", "model", "context", "permission", "task", "tools")

# Lower-level subpackages that must never import task orchestration or cli
LOWER_SUBPKGS = ("model", "context", "permission")

SUBPACKAGE_LAYERS_TOP_FIRST = (
    "__main__", "cli", "runtime", "tools", "task", "permission", "model", "context", "utils", "(root)")

UPWARD_IMPORT_EXCEPTIONS = frozenset({
    ("context.compact", "model.client"),
    ("context.compact", "runtime.events"),
    ("context.config", "permission.engine"),
    ("context.memory", "runtime.events"),
    ("context.prompt", "tools.shell"),
    ("context.session", "runtime.events"),
    ("context.session", "runtime.trace"),
    ("context.settings", "permission.engine"),
    ("context.settings", "permission.modes"),
    ("model.classifier", "runtime.events"),
    ("model.classifier", "runtime.trace"),
    ("model.classifier", "tools.base"),
    ("model.client", "runtime.events"),
    ("model.client", "runtime.limits"),
    ("model.pool", "runtime.events"),
    ("model.pool", "runtime.limits"),
    ("permission.engine", "tools.base"),
    ("permission.engine", "tools.web"),
    ("task.runner", "runtime.limits"),
    ("task.subagent", "runtime.agent"),
    ("task.subagent", "runtime.events"),
    ("task.subagent", "runtime.loop"),
    ("task.subagent", "tools.base"),
    ("tools.ask_user", "runtime.events"),
    ("tools.base", "runtime.agent"),
    ("tools.mcp", "runtime.limits"),
    ("tools.project", "runtime.events"),
    ("tools.tasks", "runtime.events"),
    ("tools.worktree", "runtime.events"),
})

RUNTIME_MODULE_CYCLES = (
    frozenset({"cli", "cli.app", "cli.launch"}),
    frozenset({"cli.input_layer", "cli.steering"}),
    frozenset({"context.config", "context.memory", "context.project", "context.settings", "permission.engine",
               "tools.base", "tools.web"}),
    frozenset({"runtime.agent", "runtime.loop", "task.subagent"}),
)

CYCLE_DODGING_DEFERRALS = frozenset({
    ("cli.launch", "cli.app"),
    ("cli.steering", "cli.input_layer"),
    ("context.config", "permission.engine"),
    ("context.project", "context.memory"),
})

_PRIVATE_NAMES_BY_MODULE_PAIR = {
    ("cli.admin", "context.settings"): {"_read_json"},
    ("cli.screen", "cli.keymap"): {"_unhandled_hook"},
    ("permission.engine", "permission.bash_policy"): {"_ASSIGNMENT", "_bash_spec_matches", "_command_name", "_looks_like_path"},
    ("runtime.loop", "runtime.executor"): {"_shown_path"},
    ("tools.document_write", "tools.base"): {"_async"},
    ("tools.document_write", "tools.spreadsheet"): {"_XML_ILLEGAL"},
    ("tools.files", "tools.base"): {"_async", "_rel"},
    ("tools.spreadsheet", "tools.base"): {"_async"},
    ("tools.spreadsheet", "tools.documents"): {"_col_name"},
    ("tools.spreadsheet_calc", "tools.base"): {"_async"},
    ("tools.spreadsheet_calc", "tools.documents"): {
        "_cell_parts", "_col_index", "_col_name", "_date_styles", "_local", "_number", "_rel_id", "_rels",
        "_serial_to_text", "_shared_strings", "_shared_text", "_xml"},
    ("tools.spreadsheet_update", "tools.base"): {"_async"},
    ("tools.spreadsheet_update", "tools.documents"): {
        "_col_index", "_col_name", "_date_styles", "_local", "_rel_id", "_rels", "_xml"},
    ("tools.spreadsheet_update", "tools.spreadsheet"): {
        "_DATE", "_EXACT_DIGITS", "_MAX_COLS", "_MAX_ROWS", "_XML_ILLEGAL", "_check_formula", "_date_serial"},
    ("tools.symbols", "tools.base"): {"_async", "_rel"},
}
PRIVATE_REACH_EXCEPTIONS = frozenset(
    (source, target, name) for (source, target), names in _PRIVATE_NAMES_BY_MODULE_PAIR.items() for name in names)


def _imports_between(sources: Collection[str], targets: Collection[str]) -> list[str]:
    subpackage_of = coupling().subpackage_of
    return [f"{imp.location}  {imp.source} imports {imp.target}" for imp in penna_graph().imports
            if subpackage_of(imp.source) in sources and subpackage_of(imp.target) in targets]


def test_all_seven_concept_subpackages_exist():
    for sp in DOMAIN_SUBPKGS:
        assert (PKG / sp / "__init__.py").is_file(), f"Missing subpackage {sp}"
    # No stray legacy flat domain modules left at package root
    root_py = {p.name for p in PKG.glob("*.py")}
    assert root_py == {"__init__.py", "__main__.py"}, f"Unexpected root .py files: {root_py}"


def test_domain_layers_never_import_cli():
    violations = _imports_between(NO_UI_SUBPKGS, {"cli"})
    assert not violations, "Layer violations:\n" + "\n".join(violations)


def test_lower_layers_never_import_task_or_ui():
    violations = _imports_between(LOWER_SUBPKGS, {"task", "cli"})
    assert not violations, "Layer violations:\n" + "\n".join(violations)


def test_every_internal_import_names_an_existing_module():
    dangling = [f"{imp.location}  {imp.source} imports {imp.target}" for imp in penna_graph().unresolved]
    assert not dangling, "Imports of penna modules that do not exist:\n" + "\n".join(dangling)


def test_every_subpackage_has_exactly_one_layer():
    actual = {coupling().subpackage_of(name) for name in penna_graph().modules}
    assert sorted(SUBPACKAGE_LAYERS_TOP_FIRST) == sorted(actual), (
        f"SUBPACKAGE_LAYERS_TOP_FIRST must list each subpackage once; actual subpackages: {sorted(actual)}")


def test_subpackage_imports_never_point_up_the_layer_order():
    violations = coupling().upward_import_violations(penna_graph(), SUBPACKAGE_LAYERS_TOP_FIRST)
    assert_ratchet("layer-order", violations, UPWARD_IMPORT_EXCEPTIONS)


def test_top_level_imports_never_form_a_module_cycle():
    assert_ratchet("import-time-cycle", coupling().module_cycle_violations(penna_graph()), allowed=frozenset())


def test_module_cycles_including_deferred_imports_are_exactly_the_known_clusters():
    assert_known_module_cycles(penna_graph(), RUNTIME_MODULE_CYCLES)


def test_no_module_reaches_into_another_modules_private_names():
    assert_ratchet("private-reach", coupling().private_reach_violations(penna_graph()), PRIVATE_REACH_EXCEPTIONS)


def test_no_deferred_import_dodges_a_module_cycle():
    assert_ratchet("cycle-dodging-deferral", coupling().cycle_dodging_deferrals(penna_graph()),
                   CYCLE_DODGING_DEFERRALS)


def test_no_module_writes_another_modules_globals():
    assert_ratchet("foreign-global-write", coupling().foreign_write_violations(penna_graph()), allowed=frozenset())


def test_no_module_global_is_written_from_two_modules():
    states = coupling().shared_state(penna_graph())
    assert not states, "Module globals written from more than one module:\n" + "\n".join(
        f"  {state.owner}.{state.name}: " + ", ".join(f"{w.location} ({w.writer} {w.how})" for w in state.writes)
        for state in states)


def test_no_disallowed_lint_or_type_suppressions_in_runtime_code():
    """Forbid E731, F401, and type: ignore suppressions in runtime code; fix types or code instead."""
    import io
    import tokenize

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
    """寫成跳脫序列（例如 "\x01"）才看得見；原始控制字元會在編輯時悄悄壞掉或變成別的字。"""
    bad = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
    offenders = [f"{py.relative_to(PKG)}:{n}" for py in sorted(PKG.rglob("*.py"))
                 for n, line in enumerate(py.read_text(encoding="utf-8").splitlines(), 1) if bad.search(line)]
    assert offenders == []
