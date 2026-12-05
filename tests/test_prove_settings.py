from __future__ import annotations

import itertools
import json
from pathlib import Path

import pytest

from penna.context.settings import load_settings, settings_files
from penna.permission.engine import CheckScope, PermissionEngine
from penna.tools import default_tools

FILE_SCOPES = ("user", "project", "local")
RULE_KINDS = ("allow", "ask", "deny")
STRENGTH = {"deny": 0, "ask": 1, "allow": 2}
FRAGMENTS = (
    {},
    {"permissions": {"allow": ["Bash(ls:*)"], "deny": ["Read(a.txt)"], "defaultMode": "plan"}, "model": {"name": "m1"}},
    {"permissions": {"allow": ["Edit(*.md)"], "ask": ["Bash(rm:*)"], "defaultMode": "acceptEdits"},
     "model": {"name": "m2"}},
    {"permissions": {"deny": ["WebFetch"], "ask": ["Edit(*.md)"]}},
)
MANAGED_FRAGMENTS = (
    {},
    FRAGMENTS[2],
    FRAGMENTS[3],
    {**FRAGMENTS[1], "permissions": {**FRAGMENTS[1]["permissions"], "allowManagedPermissionRulesOnly": True}},
)
SHARED_RULE = "Bash(ls:*)"
BASH = default_tools().get("Bash")


class Layout:
    def __init__(self, root: Path) -> None:
        self.home, self.work, self.managed = root / "home", root / "work", root / "managed.json"
        self.paths = dict(zip(FILE_SCOPES, settings_files(self.work, self.home)))

    def write(self, fragments: dict[str, dict]) -> None:
        for scope, path in {**self.paths, "managed": self.managed}.items():
            fragment = fragments.get(scope)
            if fragment:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(json.dumps(fragment), encoding="utf-8")
            else:
                path.unlink(missing_ok=True)

    def load(self):
        self.work.mkdir(parents=True, exist_ok=True)
        return load_settings(self.work, home=self.home, managed=self.managed)


def reference_merge(fragments: dict[str, dict]) -> dict:
    lists = {kind: [] for kind in RULE_KINDS}
    sources = {kind: [] for kind in RULE_KINDS}
    managed_lists = {kind: [] for kind in RULE_KINDS}
    default_mode, model = None, None
    for scope in (*FILE_SCOPES, "managed"):
        fragment = fragments.get(scope) or {}
        perms = fragment.get("permissions", {})
        for kind in RULE_KINDS:
            rules = perms.get(kind, [])
            lists[kind] += rules
            sources[kind] += [scope] * len(rules)
            if scope == "managed":
                managed_lists[kind] = list(rules)
        default_mode = perms.get("defaultMode", default_mode)
        model = (fragment.get("model") or {}).get("name", model)
    managed_only = bool((fragments.get("managed") or {}).get("permissions", {}).get("allowManagedPermissionRulesOnly"))
    if managed_only:
        for kind in ("allow", "ask"):
            lists[kind] = managed_lists[kind]
            sources[kind] = ["managed"] * len(managed_lists[kind])
    return {"lists": lists, "sources": sources, "default_mode": default_mode, "model": model,
            "managed_only": managed_only}


PROJECT_FRAGMENTS = (FRAGMENTS[0], FRAGMENTS[1], FRAGMENTS[3])
LOCAL_FRAGMENTS = (FRAGMENTS[0], FRAGMENTS[2], FRAGMENTS[3])


def all_layer_choices():
    for user, project, local, managed in itertools.product(FRAGMENTS, PROJECT_FRAGMENTS, LOCAL_FRAGMENTS,
                                                           MANAGED_FRAGMENTS):
        yield {"user": user, "project": project, "local": local, "managed": managed}


def test_loaded_settings_equal_the_reference_merge_and_keep_every_deny_rule_for_every_layer_combination(tmp_path):
    layout = Layout(tmp_path)
    mismatches = []
    for fragments in all_layer_choices():
        layout.write(fragments)
        loaded = layout.load()
        expected = reference_merge(fragments)
        actual = {"lists": {k: getattr(loaded, k) for k in RULE_KINDS},
                  "sources": {k: loaded.rule_sources[k] for k in RULE_KINDS}, "default_mode": loaded.default_mode,
                  "model": loaded.model.model or None, "managed_only": loaded.managed_rules_only}
        every_deny_rule = {rule for f in fragments.values() for rule in f.get("permissions", {}).get("deny", [])}
        if actual != expected or loaded.errors or set(loaded.deny) != every_deny_rule:
            mismatches.append((fragments, expected, actual, loaded.errors))
    assert mismatches == []


def verdict_for_two_layers(tmp_path: Path, first: str, first_kind: str, second: str, second_kind: str) -> str:
    layout = Layout(tmp_path)
    layout.write({first: {"permissions": {first_kind: [SHARED_RULE]}},
                  second: {"permissions": {second_kind: [SHARED_RULE]}}})
    loaded = layout.load()
    engine = PermissionEngine.from_strings(loaded.allow, loaded.ask, loaded.deny, loaded.rule_sources)
    return engine.check(CheckScope("default", layout.work), BASH, {"command": "ls -l"}).verdict


@pytest.mark.parametrize("first, second", list(itertools.permutations(FILE_SCOPES, 2)))
def test_the_strongest_rule_kind_wins_whichever_settings_layer_it_comes_from(first, second, tmp_path):
    for first_kind, second_kind in itertools.product(RULE_KINDS, repeat=2):
        strongest = min((first_kind, second_kind), key=STRENGTH.get)
        got = verdict_for_two_layers(tmp_path, first, first_kind, second, second_kind)
        assert got == strongest, (first_kind, second_kind, got)


@pytest.mark.parametrize("bad_scope", FILE_SCOPES)
def test_a_layer_with_an_invalid_rule_contributes_no_rules_and_does_not_disturb_the_others(bad_scope, tmp_path):
    layout = Layout(tmp_path)
    fragments = {scope: {"permissions": {"allow": [f"Read({scope}/**)"]}} for scope in FILE_SCOPES}
    fragments[bad_scope] = {"permissions": {"allow": ["Read(ok/**)", "Bash("], "deny": ["WebFetch"]}}
    layout.write(fragments)
    loaded = layout.load()
    assert loaded.errors
    assert loaded.allow == [f"Read({s}/**)" for s in FILE_SCOPES if s != bad_scope]
    assert loaded.deny == []
