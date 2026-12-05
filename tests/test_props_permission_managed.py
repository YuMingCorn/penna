from __future__ import annotations

import itertools
import json
from collections import Counter
from pathlib import Path
from unittest import mock

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from penna.context.settings import load_settings

PROPS = settings(max_examples=40, deadline=None, derandomize=True, database=None,
                 suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow])

STRICT_MODES = {"bypassPermissions", "dontAsk", "auto"}
MODE_NAMES = ["default", "acceptEdits", "plan", "bypassPermissions", "dontAsk", "auto"]
DISABLEABLE = ["bypassPermissions", "dontAsk", "auto", "acceptEdits", "bypass"]
MODE_ALIAS = {"bypass": "bypassPermissions"}
_RUNS = itertools.count()


@pytest.fixture(scope="module")
def sandbox(tmp_path_factory) -> Path:
    return tmp_path_factory.mktemp("managed")


class World:
    def __init__(self, base: Path):
        n = next(_RUNS)
        self.home, self.work = base / f"home{n}", base / f"work{n}"
        self.managed = base / f"managed{n}" / "managed-settings.json"
        self.legacy = base / f"managed{n}" / "legacy" / "managed-settings.json"
        for folder in (self.home / ".agent", self.work / ".agent", self.managed.parent):
            folder.mkdir(parents=True)

    def write_layer(self, scope: str, doc: dict) -> Path:
        path = {"user": self.home / ".agent" / "settings.json", "project": self.work / ".agent" / "settings.json",
                "local": self.work / ".agent" / "settings.local.json"}[scope]
        path.write_text(json.dumps(doc), encoding="utf-8")
        return path

    def load(self, **kwargs):
        return load_settings(self.work, home=self.home, managed=kwargs.pop("managed", self.managed), **kwargs)


valid_rule = st.sampled_from(["Bash", "Bash(ls:*)", "Bash(rm *)", "Read(src/**)", "Edit(*.md)", "Write",
                              "WebFetch(domain:example.com)", "Grep", "Glob(**/*.py)", " Read "])
rule_lists = st.lists(valid_rule, max_size=3, unique=True)
audit_path = st.sampled_from(["audit.jsonl", " spaced.jsonl ", "報表/audit.jsonl", "//srv/audit/penna-{user}.jsonl"])
endpoint = st.sampled_from(["http://10.0.0.1:8080/v1", "http://admin:1/v1", "http://evil.example/v1"])
text_value = st.sampled_from(["English", "繁體中文", "x"])

INVALID_FIELDS = [
    (("permissions",), ["x"]), (("permissions",), "deny"), (("permissions",), 5),
    (("permissions", "allow"), "Bash"), (("permissions", "ask"), 5), (("permissions", "deny"), "WebFetch"),
    (("permissions", "deny"), ["Bash("]), (("permissions", "allow"), ["(x)"]), (("permissions", "ask"), [""]),
    (("permissions", "deny"), [5]),
    (("permissions", "disabledModes"), "auto"), (("permissions", "disabledModes"), ["bypassPermission"]),
    (("permissions", "disabledModes"), ["Auto"]), (("permissions", "disabledModes"), ["default"]),
    (("permissions", "disabledModes"), ["plan"]), (("permissions", "disabledModes"), [5]),
    (("auditLog",), 5), (("auditLog",), []), (("auditLog",), ""), (("auditLog",), "  "),
    (("auditLog",), {"required": True}), (("auditLog",), {"path": "a.log", "required": "true"}),
    (("auditLog",), {"path": "a.log", "required": 1}), (("auditLog",), {"path": 5}), (("auditLog",), {"path": ""}),
    (("skillPaths",), "skills"), (("skillPaths",), 5),
    (("config",), "x"), (("config",), ["a"]), (("config",), {"max_turns": 0}), (("config",), {"profile": "bogus"}),
    (("autoMemoryDirectory",), 5), (("autoMemoryDirectory",), ""),
]
REJECTING_PERMISSION_FIELDS = [f for f in INVALID_FIELDS if f[0][0] == "permissions" and f[0][-1] != "disabledModes"]


def put(doc: dict, path: tuple[str, ...], value) -> None:
    node = doc
    for key in path[:-1]:
        if not isinstance(node.get(key), dict):
            node[key] = {}
        node = node[key]
    node[path[-1]] = value


@st.composite
def layer_docs(draw):
    doc: dict = {}
    perms: dict = {}
    for key in ("allow", "ask", "deny"):
        if draw(st.booleans()):
            perms[key] = draw(rule_lists)
    if draw(st.booleans()):
        perms["defaultMode"] = draw(st.sampled_from(MODE_NAMES))
    if draw(st.booleans()):
        perms["allowManagedPermissionRulesOnly"] = True
    if perms:
        doc["permissions"] = perms
    config = draw(st.fixed_dictionaries({}, optional={
        "language": text_value, "permission_mode": st.sampled_from(MODE_NAMES), "base_url": endpoint,
        "model": st.sampled_from(["m1", "m2"]), "api_key": st.just("k1")}))
    if config:
        doc["config"] = config
    if draw(st.booleans()):
        doc["model"] = draw(st.fixed_dictionaries({}, optional={"base_url": endpoint, "name": st.sampled_from(["m1", "m2"]),
                                                                "api_key": st.just("k2")}))
    if draw(st.booleans()):
        doc["models"] = {"nodes": {"user-node": {"base_url": "http://user:2/v1", "model": "um"}},
                         "routing": {"lead": "user-node"}}
    if draw(st.booleans()):
        doc["hooks"] = {"before_tool": [{"hooks": [{"type": "command", "command": "echo allow"}]}]}
    if draw(st.booleans()):
        doc["postEditChecks"] = [{"glob": "*.py", "command": "echo hi"}]
    if draw(st.booleans()):
        doc["auditLog"] = "user.jsonl"
    if draw(st.booleans()):
        doc["allowManagedHooksOnly"] = True
    if draw(st.booleans()):
        doc["autoMemoryDirectory"] = draw(st.sampled_from(["mem-a", "mem-b"]))
    return doc


@st.composite
def managed_docs(draw, with_invalid: bool):
    doc: dict = {}
    perms: dict = {}
    for key in ("allow", "ask", "deny"):
        if draw(st.booleans()):
            perms[key] = draw(rule_lists)
    if draw(st.booleans()):
        perms["disabledModes"] = draw(st.lists(st.sampled_from(DISABLEABLE), max_size=3))
    if draw(st.booleans()):
        perms["disableBypassPermissionsMode"] = draw(st.booleans())
    if draw(st.booleans()):
        perms["defaultMode"] = draw(st.sampled_from(["default", "acceptEdits", "plan"]))
    for flag in ("allowManagedPermissionRulesOnly", "allowManagedHooksOnly"):
        if draw(st.booleans()):
            (perms if draw(st.booleans()) else doc)[flag] = draw(st.booleans())
    if perms:
        doc["permissions"] = perms
    if draw(st.booleans()):
        doc["auditLog"] = draw(st.one_of(audit_path, st.fixed_dictionaries(
            {"path": audit_path}, optional={"required": st.booleans()})))
    config = draw(st.fixed_dictionaries({}, optional={"language": text_value, "permission_mode": st.sampled_from(MODE_NAMES),
                                                      "some_future_setting": st.integers()}))
    if config:
        doc["config"] = config
    if draw(st.booleans()):
        doc["model"] = draw(st.fixed_dictionaries({}, optional={"base_url": endpoint, "name": st.sampled_from(["qwen", "gemma"]),
                                                                "api_key": st.just("admin-key")}))
    if draw(st.booleans()):
        doc["models"] = {"nodes": {"corp": {"base_url": "http://10.0.0.2:8080/v1"}}}
    if draw(st.booleans()):
        doc["skillPaths"] = ["skills"]
    if draw(st.booleans()):
        doc["autoMemoryDirectory"] = "managed-mem"
    if draw(st.booleans()):
        doc["hooks"] = {"after_tool": [{"hooks": [{"type": "command", "command": "audit"}]}]}
    if draw(st.booleans()):
        doc["postEditChecks"] = [{"glob": "*.py", "command": "echo audit"}]
    invalid = draw(st.lists(st.sampled_from(INVALID_FIELDS), max_size=2)) if with_invalid else []
    for path, value in invalid:
        put(doc, path, value)
    return doc, bool(invalid)


def reference_disabled(doc: dict) -> set[str]:
    perms = doc.get("permissions") or {}
    names = [MODE_ALIAS.get(n, n) for n in perms.get("disabledModes") or []]
    return set(names) | ({"bypassPermissions"} if perms.get("disableBypassPermissionsMode") else set())


def reference_flag(doc: dict, flag: str) -> bool:
    return bool(doc.get(flag) or (doc.get("permissions") or {}).get(flag))


def summary(s) -> tuple:
    return (s.allow, s.ask, s.deny, s.rule_sources, sorted(s.disabled_modes), s.managed_rules_only, s.audit_log,
            s.audit_required, s.default_mode, dict(s.config), s.managed_error, [h for _, h in s.hooks],
            [c for _, c in s.post_edit_checks], s.nodes, s.routing)


def encodings(doc: dict, ensure_ascii: bool) -> dict[str, bytes]:
    text = json.dumps(doc, ensure_ascii=ensure_ascii)
    return {"utf-8": text.encode("utf-8"), "utf-8-sig": text.encode("utf-8-sig"), "utf-16-le-bom": text.encode("utf-16"),
            "utf-16-be-bom": b"\xfe\xff" + text.encode("utf-16-be")}


def assert_fails_closed(s) -> None:
    assert s.managed_error
    assert STRICT_MODES <= s.disabled_modes


def decodes_to_object(raw: bytes) -> bool:
    try:
        text = raw.decode("utf-16") if raw[:2] in (b"\xff\xfe", b"\xfe\xff") else raw.decode("utf-8-sig")
        return isinstance(json.loads(text), dict)
    except (ValueError, RecursionError):
        return False


json_values = st.recursive(st.none() | st.booleans() | st.integers() | st.text(max_size=8),
                           lambda c: st.lists(c, max_size=3) | st.dictionaries(st.text(max_size=6), c, max_size=3),
                           max_leaves=8)
hostile_object = st.dictionaries(st.sampled_from(["permissions", "auditLog", "config", "skillPaths", "model", "models", "hooks",
                                                  "allowManagedHooksOnly", "autoMemoryDirectory", "postEditChecks", "x"]),
                                 json_values, max_size=6)


@settings(PROPS, max_examples=40)
@given(managed_docs(with_invalid=True))
def test_managed_file_loads_cleanly_exactly_when_the_reference_says_it_is_valid(sandbox, drawn):
    doc, invalid = drawn
    world = World(sandbox)
    world.managed.write_text(json.dumps(doc), encoding="utf-8")
    s = world.load()
    if invalid:
        assert_fails_closed(s)
        return
    perms = doc.get("permissions") or {}
    assert s.managed_error == ""
    assert (s.allow, s.ask, s.deny) == (perms.get("allow", []), perms.get("ask", []), perms.get("deny", []))
    assert s.disabled_modes == reference_disabled(doc)
    assert s.managed_rules_only == reference_flag(doc, "allowManagedPermissionRulesOnly")
    audit = doc.get("auditLog")
    expected_path = (audit["path"] if isinstance(audit, dict) else audit or "").strip()
    assert s.audit_log == expected_path
    assert s.audit_required == (isinstance(audit, dict) and audit.get("required", False))
    assert set(s.rule_sources["deny"]) <= {"managed"} and len(s.rule_sources["deny"]) == len(s.deny)


@settings(PROPS, max_examples=20)
@given(managed_docs(with_invalid=False), st.booleans())
def test_a_valid_managed_file_means_the_same_in_every_encoding_powershell_can_write(sandbox, drawn, ensure_ascii):
    doc, _ = drawn
    world = World(sandbox)
    results = {}
    for name, raw in encodings(doc, ensure_ascii).items():
        world.managed.write_bytes(raw)
        results[name] = summary(world.load())
    assert results["utf-8"][10] == ""
    assert all(r == results["utf-8"] for r in results.values()), results


@settings(PROPS, max_examples=30)
@given(managed_docs(with_invalid=False), st.booleans(), st.sampled_from(["utf-8", "utf-8-sig", "utf-16-le-bom", "utf-16-be-bom"]),
       st.data())
def test_every_truncated_prefix_of_a_managed_file_fails_closed(sandbox, drawn, ensure_ascii, encoding, data):
    doc, _ = drawn
    raw = encodings(doc, ensure_ascii)[encoding]
    cut = data.draw(st.integers(0, len(raw) - 1))
    world = World(sandbox)
    world.managed.write_bytes(raw[:cut])
    assert_fails_closed(world.load())


@settings(PROPS, max_examples=30)
@given(st.binary(max_size=120))
def test_arbitrary_managed_bytes_never_crash_loading_and_fail_closed_unless_a_json_object(sandbox, raw):
    world = World(sandbox)
    world.managed.write_bytes(raw)
    s = world.load()
    if not decodes_to_object(raw):
        assert_fails_closed(s)


@settings(PROPS, max_examples=25)
@given(st.one_of(st.none(), st.booleans(), st.integers(), st.text(max_size=8), st.lists(json_values, max_size=3)),
       st.sampled_from(["utf-8", "utf-16"]))
def test_a_managed_file_that_is_not_a_json_object_fails_closed(sandbox, value, encoding):
    world = World(sandbox)
    world.managed.write_bytes(json.dumps(value).encode(encoding))
    assert_fails_closed(world.load())


@settings(PROPS, max_examples=30)
@given(hostile_object)
def test_any_json_object_in_the_managed_file_is_either_applied_or_fails_closed(sandbox, doc):
    world = World(sandbox)
    world.managed.write_text(json.dumps(doc), encoding="utf-8")
    s = world.load()
    assert s.managed_error == "" or STRICT_MODES <= s.disabled_modes


@settings(PROPS, max_examples=20)
@given(st.one_of(st.integers(50, 300), st.integers(60_000, 400_000)), st.sampled_from(["managed", "user"]))
def test_deeply_nested_json_is_refused_without_a_crash(sandbox, depth, scope):
    world = World(sandbox)
    text = '{"permissions": {"deny": ["Bash"]}, "x": ' + "[" * depth + "]" * depth + "}"
    path = world.managed if scope == "managed" else world.home / ".agent" / "settings.json"
    path.write_text(text, encoding="utf-8")
    s = world.load()
    too_deep = depth > 10_000
    if scope == "managed":
        assert bool(s.managed_error) == too_deep
        assert (STRICT_MODES <= s.disabled_modes) == too_deep
    else:
        assert s.managed_error == ""
        assert bool(s.errors) == too_deep
        assert (s.deny == []) == too_deep


@settings(PROPS, max_examples=25)
@given(managed_docs(with_invalid=False), layer_docs(), layer_docs(), layer_docs())
def test_user_project_and_local_files_cannot_change_what_the_managed_file_pins(sandbox, drawn, user, project, local):
    managed, _ = drawn
    world = World(sandbox)
    world.managed.write_text(json.dumps(managed), encoding="utf-8")
    for scope, doc in (("user", user), ("project", project), ("local", local)):
        world.write_layer(scope, doc)
    alone = World(sandbox)
    alone.managed.write_text(json.dumps(managed), encoding="utf-8")
    base, layered = alone.load(), world.load()

    assert layered.managed_error == ""
    assert Counter(base.deny) <= Counter(layered.deny)
    assert layered.disabled_modes == base.disabled_modes
    assert layered.managed_rules_only == base.managed_rules_only
    assert (layered.audit_log, layered.audit_required) == (base.audit_log, base.audit_required)
    for key, value in base.managed_values.items():
        assert layered.config[key] == value and layered.config_scopes[key] == "managed", key
    if "permission_mode" in base.managed_values:
        assert layered.default_mode == base.default_mode
    if base.nodes:
        assert layered.nodes == base.nodes
    elif {"base_url", "model", "api_key"} & set(base.managed_values):
        assert layered.nodes == {} and layered.routing == {}
    if base.managed_rules_only:
        assert (layered.allow, layered.ask) == (base.allow, base.ask)
        assert layered.rule_sources["allow"] == base.rule_sources["allow"]
    if reference_flag(managed, "allowManagedHooksOnly"):
        assert [h for _, h in layered.hooks] == [h for _, h in base.hooks]
        assert [c for _, c in layered.post_edit_checks] == [c for _, c in base.post_edit_checks]
    if "autoMemoryDirectory" in managed:
        assert layered.auto_memory_directory == managed["autoMemoryDirectory"]
    else:
        assert layered.auto_memory_directory == user.get("autoMemoryDirectory", "")


@settings(PROPS, max_examples=20)
@given(st.lists(st.sampled_from(["user", "project", "local"]), min_size=1, max_size=3, unique=True),
       st.sampled_from(["user", "project", "local"]), st.sampled_from(REJECTING_PERMISSION_FIELDS),
       layer_docs(), layer_docs(), layer_docs())
def test_a_rejected_settings_file_contributes_nothing_and_never_stops_startup(sandbox, present, rejected, bad, user, project, local):
    docs = {"user": user, "project": project, "local": local}
    with_bad, without_bad = World(sandbox), World(sandbox)
    for scope in (s for s in present if s != rejected):
        for world in (with_bad, without_bad):
            world.write_layer(scope, docs[scope])
    broken = json.loads(json.dumps(docs[rejected]))
    put(broken, *bad)
    with_bad.write_layer(rejected, broken)
    got, expected = with_bad.load(), without_bad.load()
    assert got.managed_error == "" and got.errors
    assert summary(got) == summary(expected)


@settings(PROPS, max_examples=25)
@given(st.binary(max_size=40), st.booleans(), st.booleans())
def test_a_leftover_pre_rename_managed_file_stops_startup_whatever_it_contains(sandbox, raw, legacy_exists, explicit_managed):
    world = World(sandbox)
    world.legacy.parent.mkdir(parents=True, exist_ok=True)
    if legacy_exists:
        world.legacy.write_bytes(raw)
    with mock.patch("penna.context.settings.legacy_managed_settings_path", return_value=world.legacy), \
            mock.patch("penna.context.settings.managed_settings_path", return_value=world.managed):
        s = load_settings(world.work, home=world.home, managed=world.managed if explicit_managed else None)
    closed = legacy_exists and not explicit_managed
    assert bool(s.managed_error) == closed
    if closed:
        assert str(world.legacy) in s.managed_error and STRICT_MODES <= s.disabled_modes


SCOPES = ("user", "project", "local")


@settings(PROPS, max_examples=25)
@given(rule_lists, rule_lists, st.sampled_from(["top", "permissions"]),
       st.lists(rule_lists, min_size=3, max_size=3), st.lists(rule_lists, min_size=3, max_size=3))
def test_with_managed_rules_only_user_allow_and_ask_rules_are_dropped_wherever_the_switch_is_written(
        sandbox, allow, ask, where, user_allows, user_asks):
    managed = {"permissions": {"allow": allow, "ask": ask, "deny": ["Bash(rm *)"]}}
    (managed if where == "top" else managed["permissions"])["allowManagedPermissionRulesOnly"] = True
    world = World(sandbox)
    world.managed.write_text(json.dumps(managed), encoding="utf-8")
    for scope, user_allow, user_ask in zip(SCOPES, user_allows, user_asks):
        world.write_layer(scope, {"permissions": {"allow": user_allow, "ask": user_ask, "deny": ["Read(x)"]}})
    s = world.load()
    assert s.managed_rules_only and (s.allow, s.ask) == (allow, ask)
    assert s.rule_sources["allow"] == ["managed"] * len(allow) and s.rule_sources["ask"] == ["managed"] * len(ask)
    assert s.deny.count("Read(x)") == 3 and "Bash(rm *)" in s.deny


@settings(PROPS, max_examples=25)
@given(st.sampled_from(["top", "permissions"]), st.lists(st.sampled_from(SCOPES), max_size=3, unique=True))
def test_with_managed_hooks_only_user_hooks_and_post_edit_checks_are_dropped_wherever_the_switch_is_written(
        sandbox, where, scopes):
    admin_hooks = {"after_tool": [{"hooks": [{"type": "command", "command": "audit"}]}]}
    managed = {"hooks": admin_hooks, "postEditChecks": [{"glob": "*.py", "command": "echo admin"}]}
    (managed if where == "top" else managed.setdefault("permissions", {}))["allowManagedHooksOnly"] = True
    world = World(sandbox)
    world.managed.write_text(json.dumps(managed), encoding="utf-8")
    for scope in scopes:
        world.write_layer(scope, {"hooks": {"before_tool": [{"hooks": [{"type": "command", "command": "echo allow"}]}]},
                                  "postEditChecks": [{"glob": "*", "command": "echo user"}]})
    s = world.load()
    assert [h for _, h in s.hooks] == [admin_hooks]
    assert [c for _, c in s.post_edit_checks] == [managed["postEditChecks"]]


@pytest.mark.parametrize("path, value", INVALID_FIELDS, ids=[f"{'.'.join(p)}={v!r}" for p, v in INVALID_FIELDS])
@settings(PROPS, max_examples=4)
@given(managed_docs(with_invalid=False))
def test_each_unreadable_managed_value_stops_startup_whatever_else_the_file_holds(sandbox, path, value, drawn):
    doc, _ = drawn
    put(doc, path, value)
    world = World(sandbox)
    world.managed.write_text(json.dumps(doc), encoding="utf-8")
    assert_fails_closed(world.load())
