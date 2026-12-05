"""scripts/coupling_report.py on small throwaway packages: every detector fires on a real violation and stays quiet otherwise."""

from __future__ import annotations

import json
import textwrap
from pathlib import Path

import pytest

from .coupling_helpers import assert_known_module_cycles, assert_ratchet, coupling


def build(tmp_path: Path, files: dict[str, str]):
    root = tmp_path / "pkg"
    for relative, source in {"__init__.py": "", **files}.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(textwrap.dedent(source), encoding="utf-8")
        init = path.parent / "__init__.py"
        if not init.exists():
            init.write_text("", encoding="utf-8")
    return coupling().build_graph(root, tmp_path)


def edges(graph) -> set[tuple[str, str, str]]:
    return {(i.source, i.target, i.kind.value) for i in graph.imports}


def test_import_kinds_are_told_apart(tmp_path):
    graph = build(tmp_path, {
        "a.py": "",
        "b.py": "",
        "c.py": "",
        "d.py": "",
        "e.py": "",
        "main.py": """
            from typing import TYPE_CHECKING
            from . import a
            try:
                from . import e
            except ImportError:
                e = None
            if TYPE_CHECKING:
                from . import b
            else:
                from . import d

            class Holder:
                from . import c

            def late():
                def nested():
                    from . import a as again
                from . import e as late_e
            """,
    })
    assert edges(graph) == {
        ("pkg.main", "pkg.a", "top_level"),
        ("pkg.main", "pkg.e", "top_level"),
        ("pkg.main", "pkg.b", "type_checking"),
        ("pkg.main", "pkg.d", "top_level"),
        ("pkg.main", "pkg.c", "top_level"),
        ("pkg.main", "pkg.a", "deferred"),
        ("pkg.main", "pkg.e", "deferred"),
    }


def test_from_import_of_a_submodule_and_of_a_name_resolve_to_different_targets(tmp_path):
    graph = build(tmp_path, {
        "__init__.py": "VERSION = 1\n",
        "leaf.py": "",
        "user.py": "from . import leaf\nfrom . import VERSION\nfrom .leaf import thing\nimport pkg.leaf\n",
        "sub/__init__.py": "from .inner import x\nfrom .. import leaf\n",
        "sub/inner.py": "from ..leaf import y\nfrom ... import nothing_above\n",
    })
    assert edges(graph) >= {
        ("pkg.user", "pkg.leaf", "top_level"),
        ("pkg.user", "pkg", "top_level"),
        ("pkg.sub", "pkg.sub.inner", "top_level"),
        ("pkg.sub", "pkg.leaf", "top_level"),
        ("pkg.sub.inner", "pkg.leaf", "top_level"),
    }
    assert sum(1 for i in graph.imports if (i.source, i.target) == ("pkg.user", "pkg.leaf")) == 3


def test_import_of_a_missing_internal_module_is_unresolved(tmp_path):
    graph = build(tmp_path, {"a.py": "from .ghost import x\nimport pkg.phantom\nimport os\n"})
    assert [(i.source, i.target) for i in graph.unresolved] == [("pkg.a", "pkg.ghost"), ("pkg.a", "pkg.phantom")]
    assert graph.imports == []


def test_dynamic_imports_are_listed_not_followed(tmp_path):
    graph = build(tmp_path, {"a.py": "from importlib import import_module\ndef f(n):\n    return import_module(n)\n"})
    assert [(d.source, d.line) for d in graph.dynamic_imports] == [("pkg.a", 3)]


def test_a_deferred_import_back_to_an_importer_is_a_cycle_only_when_deferred_imports_count(tmp_path):
    graph = build(tmp_path, {
        "a.py": "from . import b\n",
        "b.py": "def f():\n    from . import a\n",
        "c.py": "from . import d\n",
        "d.py": "from . import c\n",
    })
    c = coupling()
    assert c.import_cycles(graph, c.IMPORT_TIME) == [frozenset({"pkg.c", "pkg.d"})]
    assert c.import_cycles(graph, c.RUNTIME) == [frozenset({"pkg.a", "pkg.b"}), frozenset({"pkg.c", "pkg.d"})]


def test_a_deferred_import_is_cycle_dodging_only_when_the_target_reaches_the_importer(tmp_path):
    graph = build(tmp_path, {
        "a.py": "from . import b\n",
        "b.py": "from . import c\n",
        "c.py": "def f():\n    from . import a\n",
        "lazy.py": "def f():\n    from . import leaf\n",
        "leaf.py": "",
    })
    dodges = coupling().cycle_dodging_deferrals(graph)
    assert [(v.key, v.line) for v in dodges] == [(("pkg.c", "pkg.a"), 2)]
    assert "pkg.c -> pkg.a -> pkg.b -> pkg.c" in dodges[0].detail


def test_top_level_cycle_violations_name_every_import_on_the_cycle(tmp_path):
    graph = build(tmp_path, {"a.py": "from . import b\n", "b.py": "from . import a\n", "c.py": "from . import a\n"})
    violations = coupling().module_cycle_violations(graph)
    assert sorted((v.key, v.location) for v in violations) == [
        (("pkg.a", "pkg.b"), "pkg/a.py:1"), (("pkg.b", "pkg.a"), "pkg/b.py:1")]


def test_imports_pointing_up_the_layer_order_are_violations(tmp_path):
    graph = build(tmp_path, {
        "high/__init__.py": "",
        "high/top.py": "from ..low import base\n",
        "low/__init__.py": "",
        "low/base.py": "def f():\n    from ..high import top\n",
    })
    violations = coupling().upward_import_violations(graph, ("high", "low", "(root)"))
    assert [(v.key, v.location) for v in violations] == [(("pkg.low.base", "pkg.high.top"), "pkg/low/base.py:2")]
    with pytest.raises(ValueError, match="missing from the layer order"):
        coupling().upward_import_violations(graph, ("high", "(root)"))


def test_private_names_imported_or_read_across_modules_are_found(tmp_path):
    graph = build(tmp_path, {
        "a.py": "_hidden = 1\n__all__ = []\npublic = 2\nprint(_hidden)\n",
        "b.py": """
            from . import a as module
            from .a import _hidden, public, __all__
            import pkg.a
            print(module._secret, pkg.a._deep, module.public, module.__doc__)
            """,
    })
    found = sorted((v.key, v.line) for v in coupling().private_reach_violations(graph))
    assert found == [(("pkg.b", "pkg.a", "_deep"), 5), (("pkg.b", "pkg.a", "_hidden"), 3),
                     (("pkg.b", "pkg.a", "_secret"), 5)]


def test_writes_to_another_modules_globals_are_found_in_every_form(tmp_path):
    graph = build(tmp_path, {
        "a.py": "COUNT = 0\nREG = {}\nITEMS = []\nflag = False\n\ndef helper():\n    pass\n",
        "b.py": """
            from . import a
            from .a import REG

            a.flag = True
            a.COUNT += 1
            a.helper = lambda: None
            a.REG["k"] = 1
            a.ITEMS.append(1)
            setattr(a, "COUNT", 5)
            REG["m"] = 2
            del REG["m"]

            def later():
                from .a import ITEMS
                ITEMS.extend([2])
            """,
    })
    writes = {(w.owner, w.name, w.how, w.line) for w in graph.usage[1] if w.writer == "pkg.b"}
    assert writes == {
        ("pkg.a", "flag", "rebind", 5), ("pkg.a", "COUNT", "rebind", 6), ("pkg.a", "helper", "rebind", 7),
        ("pkg.a", "REG", "item-store", 8), ("pkg.a", "ITEMS", "append()", 9), ("pkg.a", "COUNT", "setattr()", 10),
        ("pkg.a", "REG", "item-store", 11), ("pkg.a", "REG", "item-store", 12), ("pkg.a", "ITEMS", "extend()", 16)}
    assert {v.key[0] for v in coupling().foreign_write_violations(graph)} == {"pkg.b"}


def test_a_modules_own_state_and_local_names_are_not_foreign_writes(tmp_path):
    graph = build(tmp_path, {
        "a.py": "REG = {}\nITEMS = []\n\ndef own(REG):\n    REG['x'] = 1\n\ndef mine():\n    ITEMS.append(1)\n",
        "b.py": "from .a import REG\n\ndef shadow(REG):\n    REG['x'] = 1\n\ndef local():\n    REG = {}\n    REG['y'] = 1\n",
    })
    assert coupling().foreign_write_violations(graph) == []


def test_state_written_from_two_modules_is_shared_but_owner_only_state_is_not(tmp_path):
    graph = build(tmp_path, {
        "a.py": """
            COUNT = 0
            CACHE = {}
            PRIVATE = []

            def bump():
                global COUNT
                COUNT += 1
                CACHE["a"] = 1
                PRIVATE.append(1)
            """,
        "b.py": "from . import a\n\ndef reset():\n    a.COUNT = 0\n    a.CACHE.clear()\n",
    })
    shared = {(s.owner, s.name): s.writers for s in coupling().shared_state(graph)}
    assert shared == {("pkg.a", "COUNT"): ("pkg.a", "pkg.b"), ("pkg.a", "CACHE"): ("pkg.a", "pkg.b")}


def test_instability_is_fan_out_over_fan_in_plus_fan_out(tmp_path):
    graph = build(tmp_path, {"a.py": "from . import b, c\n", "b.py": "from . import c\n", "c.py": ""})
    metrics = {m.name: (m.fan_in, m.fan_out, m.instability) for m in coupling().module_metrics(graph)}
    assert metrics["pkg.a"] == (0, 2, 1.0)
    assert metrics["pkg.b"] == (1, 1, 0.5)
    assert metrics["pkg.c"] == (2, 0, 0.0)


def test_deferred_imports_between_subpackages_that_already_cycle_are_listed_apart(tmp_path):
    graph = build(tmp_path, {
        "x/a.py": "from ..y import b\n",
        "y/b.py": "from ..x import a\n",
        "x/c.py": "def f():\n    from ..y import b\n",
        "z/d.py": "def f():\n    from ..x import a\n",
    })
    listed = [(i.source, i.target) for i in coupling().deferrals_inside_subpackage_cycle(graph)]
    assert listed == [("pkg.x.c", "pkg.y.b")]


def test_the_command_line_prints_every_section_and_valid_json(tmp_path, capsys):
    root = tmp_path / "pkg"
    build(tmp_path, {"a.py": "from . import b\n", "b.py": "def f():\n    from . import a\n"})
    assert coupling().main(["--package", str(root)]) == 0
    text = capsys.readouterr().out
    for heading in ("Subpackage dependency matrix", "Cycles", "dodge a module cycle", "Per-subpackage coupling",
                    "Per-module coupling, worst", "_private names", "another module's globals", "Shared mutable",
                    "Dynamic imports", "do not exist"):
        assert heading in text
    assert coupling().main(["--package", str(root), "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["summary"]["modules"] == 3
    assert [d["key"] for d in report["cycle_dodging_deferrals"]] == [["pkg.b", "pkg.a"]]


def test_ratchet_fails_naming_the_rule_and_the_offending_import():
    forced = [coupling().Violation("sample-rule", ("pkg.a", "pkg.b"), "pkg/a.py", 2, "something coupled")]
    with pytest.raises(AssertionError) as caught:
        assert_ratchet("sample-rule", forced, allowed=frozenset())
    assert "sample-rule" in str(caught.value) and "pkg/a.py:2" in str(caught.value)


def test_ratchet_asks_to_shrink_the_allowlist_when_an_entry_stops_violating():
    present = [coupling().Violation("sample-rule", ("penna.a", "penna.b"), "src/penna/a.py", 1, "coupled")]
    assert_ratchet("sample-rule", present, allowed={("a", "b")})
    with pytest.raises(AssertionError) as caught:
        assert_ratchet("sample-rule", present, allowed={("a", "b"), ("c", "d")})
    assert "shrink the allowlist" in str(caught.value) and "('c', 'd')" in str(caught.value)


CYCLE_PACKAGE = {"a.py": "from . import b\n", "b.py": "def f():\n    from . import c\n", "c.py": "from . import a\n",
                 "solo.py": ""}


def test_known_module_cycles_pass_when_they_match_exactly(tmp_path):
    assert_known_module_cycles(build(tmp_path, CYCLE_PACKAGE), [{"a", "b", "c"}])


def test_a_new_module_cycle_is_reported_with_the_imports_on_it(tmp_path):
    with pytest.raises(AssertionError) as caught:
        assert_known_module_cycles(build(tmp_path, CYCLE_PACKAGE), [])
    message = str(caught.value)
    assert "module-cycle" in message and "pkg/b.py:2" in message and "pkg/a.py:1" in message


def test_a_known_module_cycle_that_no_longer_exists_must_be_removed(tmp_path):
    with pytest.raises(AssertionError, match=r"is gone; shrink the allowlist"):
        assert_known_module_cycles(build(tmp_path, CYCLE_PACKAGE), [{"a", "b", "c"}, {"solo", "ghost"}])


def test_a_known_module_cycle_that_shrank_must_be_shrunk(tmp_path):
    graph = build(tmp_path, {"a.py": "from . import b\n", "b.py": "from . import a\n", "c.py": ""})
    with pytest.raises(AssertionError, match=r"shrank to .*shrink the allowlist"):
        assert_known_module_cycles(graph, [{"a", "b", "c"}])


def test_a_cycle_closed_by_one_import_names_only_that_import(tmp_path):
    graph = build(tmp_path, {
        "events.py": "def f():\n    from . import loop\n",
        "loop.py": "from . import events, hooks\n",
        "hooks.py": "from . import events\n",
    })
    with pytest.raises(AssertionError) as caught:
        assert_known_module_cycles(graph, [])
    message = str(caught.value)
    assert "pkg/events.py:2  pkg.events imports pkg.loop" in message
    assert "pkg/loop.py" not in message and "pkg/hooks.py" not in message


def test_a_known_module_cycle_that_grew_names_only_the_new_imports(tmp_path):
    graph = build(tmp_path, {**CYCLE_PACKAGE, "c.py": "from . import a, d\n", "d.py": "from . import c\n"})
    with pytest.raises(AssertionError) as caught:
        assert_known_module_cycles(graph, [{"a", "b", "c"}])
    message = str(caught.value)
    assert "pkg/c.py:1  pkg.c imports pkg.d" in message and "pkg/d.py:1  pkg.d imports pkg.c" in message
    assert "is gone" not in message and "pkg.a imports pkg.b" not in message
