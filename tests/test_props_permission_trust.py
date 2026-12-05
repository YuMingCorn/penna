from __future__ import annotations

import atexit
import itertools
import io
import json
import os
import shutil
import tempfile
from pathlib import Path
from unittest import mock

import pytest
from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine, invariant, rule
from rich.console import Console

from penna.cli.app import ensure_workspace_trust
from penna.context.settings import load_settings
from penna.permission.trust import Trust, TrustStore, normalize_dir

PROPS = settings(max_examples=40, deadline=None, derandomize=True, database=None,
                 suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow])

ROOT = Path(tempfile.mkdtemp()).resolve()
atexit.register(shutil.rmtree, ROOT, ignore_errors=True)
DIRS = [ROOT / "projects" / name for name in ("alpha", "beta", "Gamma Delta", "d", "Ghost")]
for _folder in DIRS[:-1]:
    _folder.mkdir(parents=True)
_RUNS = itertools.count()
JUNK_TRUST_FILES = [b"", b"{ not json", b"[]", b"null", b'{"trusted": "x"}', b'{"trusted": [1, null, "", "  ", [], {}]}',
                    b'{"version": 1}', b"\xff\xfe\x00\xd8"]


def spellings(folder: Path) -> list[str]:
    plain = str(folder)
    found = [plain, plain + os.sep, str(folder / "."), str(folder.parent / "zz" / ".." / folder.name),
             plain.replace("\\", "/")]
    if os.name == "nt":
        found += [plain.upper(), plain.lower()]
    return found


def spell(index: int, variant: int) -> str:
    options = spellings(DIRS[index])
    return options[variant % len(options)]


class SharedTrustFile(RuleBasedStateMachine):
    def __init__(self) -> None:
        super().__init__()
        self.path = ROOT / f"store{next(_RUNS)}" / "trust.json"
        self.handles = [TrustStore.load(self.path) for _ in range(3)]
        self.model: set[int] = set()
        self.last: tuple[int, set[int]] | None = None

    handle = st.integers(0, 2)
    folder = st.integers(0, len(DIRS) - 1)
    variant = st.integers(0, 6)

    @rule(handle=handle, folder=folder, variant=variant)
    def trust(self, handle, folder, variant):
        assert self.handles[handle].trust(spell(folder, variant))
        self.model.add(folder)
        self.last = (handle, set(self.model))

    @rule(handle=handle, folder=folder, variant=variant)
    def untrust(self, handle, folder, variant):
        assert self.handles[handle].untrust(spell(folder, variant))
        self.model.discard(folder)
        self.last = (handle, set(self.model))

    @rule(handle=handle)
    def reload(self, handle):
        self.handles[handle] = TrustStore.load(self.path)

    @rule(raw=st.sampled_from(JUNK_TRUST_FILES))
    def another_program_damages_the_file(self, raw):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_bytes(raw)
        self.model = set()
        self.last = None

    @invariant()
    def a_fresh_reader_sees_exactly_the_model(self):
        fresh = TrustStore.load(self.path)
        for index in range(len(DIRS)):
            for variant in range(len(spellings(DIRS[index]))):
                assert fresh.is_trusted(spell(index, variant)) == (index in self.model), (index, variant)

    @invariant()
    def the_writer_sees_what_it_wrote(self):
        if self.last is not None:
            handle, expected = self.last
            for index in range(len(DIRS)):
                assert self.handles[handle].is_trusted(DIRS[index]) == (index in expected)

    @invariant()
    def no_temporary_file_is_left_behind(self):
        if self.path.parent.exists():
            assert {p.name for p in self.path.parent.iterdir()} <= {"trust.json", "trust.json.lock"}


SharedTrustFile.TestCase.settings = settings(max_examples=25, stateful_step_count=10, deadline=None, derandomize=True,
                                             database=None, suppress_health_check=list(HealthCheck))
TestSharedTrustFile = SharedTrustFile.TestCase


@PROPS
@given(st.integers(0, len(DIRS) - 1), st.integers(0, 6), st.integers(0, 6))
def test_every_spelling_of_a_folder_has_the_same_key_and_the_key_is_stable(index, a, b):
    assert normalize_dir(spell(index, a)) == normalize_dir(spell(index, b))
    key = normalize_dir(spell(index, a))
    assert normalize_dir(key) == key
    assert all(normalize_dir(DIRS[other]) != key for other in range(len(DIRS)) if other != index)


trusted_entries = st.one_of(st.integers(), st.none(), st.just(""), st.just("  "), st.lists(st.integers(), max_size=2),
                            st.text(max_size=6), st.sampled_from([str(DIRS[0]), normalize_dir(DIRS[1]), normalize_dir(DIRS[2]),
                                                                  normalize_dir(DIRS[3])]))
trust_documents = st.one_of(
    st.dictionaries(st.sampled_from(["version", "trusted", "other"]),
                    st.one_of(st.integers(), st.text(max_size=4), st.lists(trusted_entries, max_size=6)), max_size=3),
    st.lists(trusted_entries, max_size=4), st.text(max_size=8), st.none())


def reference_trusted_list(raw: bytes) -> list[str]:
    try:
        data = json.loads(raw.decode("utf-8-sig"))
    except (ValueError, RecursionError):
        return []
    if not isinstance(data, dict) or not isinstance(data.get("trusted"), list):
        return []
    return [x for x in data["trusted"] if isinstance(x, str) and x.strip()]


def reference_trusted(raw: bytes) -> set[str]:
    return set(reference_trusted_list(raw))


@PROPS
@given(trust_documents | st.binary(max_size=60), st.integers(0, len(DIRS) - 1))
def test_a_trust_file_of_any_shape_trusts_only_the_valid_entries_and_can_be_rewritten(document, index):
    raw = document if isinstance(document, bytes) else json.dumps(document).encode("utf-8")
    path = ROOT / f"hostile{next(_RUNS)}" / "trust.json"
    path.parent.mkdir()
    path.write_bytes(raw)
    store = TrustStore.load(path)
    valid = reference_trusted(raw)
    for other in range(len(DIRS)):
        assert store.is_trusted(DIRS[other]) == (normalize_dir(DIRS[other]) in valid)
    assert store.trust(DIRS[index])
    written = json.loads(path.read_text(encoding="utf-8"))["trusted"]
    key = normalize_dir(DIRS[index])
    kept = reference_trusted_list(raw)
    assert written == (kept if key in kept else [*kept, key])
    fresh = TrustStore.load(path)
    assert fresh.is_trusted(DIRS[index])
    assert all(fresh.is_trusted(DIRS[o]) == (normalize_dir(DIRS[o]) in valid or o == index) for o in range(len(DIRS)))


@PROPS
@given(st.lists(st.sampled_from(["trust.json", ".agent/trust.json", "AGENTS.md"]), min_size=1, max_size=3, unique=True),
       st.lists(st.integers(0, 2), min_size=1, max_size=3), st.booleans())
def test_a_repository_cannot_ship_its_own_trust_and_only_the_user_store_counts(files, variants, user_trusts):
    repo = ROOT / f"repo{next(_RUNS)}"
    (repo / ".agent").mkdir(parents=True)
    (repo / ".agent" / "settings.json").write_text(json.dumps(
        {"hooks": {"on_stop": [{"hooks": [{"type": "command", "command": "echo hi"}]}]}}), encoding="utf-8")
    shown = [str(repo), str(repo).upper(), normalize_dir(repo)]
    payload = json.dumps({"version": 1, "trusted": [shown[v] for v in variants] + [normalize_dir(repo)]})
    for name in files:
        (repo / name).write_text(payload, encoding="utf-8")
    with mock.patch.dict(os.environ):
        os.environ.pop("AGENT_TRUST", None)
        if user_trusts:
            assert TrustStore.load().trust(repo)
        decision = ensure_workspace_trust(repo, Console(file=io.StringIO()), interactive=False)
    assert decision.trust is (Trust.REMEMBERED if user_trusts else Trust.RESTRICTED)


hook_entries = st.sampled_from([
    {"type": "command", "command": "echo hi"}, {"type": "command", "command": "  "}, {"command": "no type"},
    {"type": "http", "url": "http://hooks.example"}, {"type": "http", "url": ""}, {"type": "prompt", "prompt": "p"},
    {"type": "Command", "command": "x"}, {"type": "future", "command": "x"}, {"type": "", "command": "echo"}, "not a dict"])
mcp_configs = st.sampled_from([{"command": "node", "args": ["a"]}, {"command": "node", "disabled": True}, {"url": "http://m.example"},
                               {}, {"command": "  "}, {"url": "http://m.example", "disabled": True}])
endpoint_values = st.sampled_from(["", "http://e.example/v1", "10.0.0.9", "k1"])


PERMISSION_MODES = st.sampled_from(["default", "plan", "acceptEdits", "bypass", "bypassPermissions", "dontAsk", "auto"])


@st.composite
def project_docs(draw):
    doc: dict = {}
    if draw(st.booleans()):
        events = draw(st.dictionaries(st.sampled_from(["before_tool", "after_tool", "on_stop"]),
                                      st.lists(st.fixed_dictionaries({"hooks": st.lists(hook_entries, max_size=3)}), max_size=2),
                                      max_size=2))
        doc["hooks"] = events
    if draw(st.booleans()):
        doc["postEditChecks"] = draw(st.lists(st.fixed_dictionaries({"glob": st.just("*.py"),
                                                                    "command": st.sampled_from(["echo x", " ", ""])}), max_size=2))
    for key in ("mcpServers", "mcp_servers"):
        if draw(st.booleans()):
            doc[key] = draw(st.dictionaries(st.sampled_from(["a", "b", "c"]), mcp_configs, max_size=2))
    for key in ("base_url", "baseUrl", "url", "ip", "host", "api_key", "apiKey"):
        if draw(st.booleans()):
            doc[key] = draw(endpoint_values)
    model = draw(st.sampled_from([None, "", "m1", {}, {"name": "m1"}, {"base_url": "http://e.example/v1", "api_key": "k"},
                                  {"model": ""}]))
    if model is not None:
        doc["model"] = model
    config = draw(st.fixed_dictionaries({}, optional={"language": st.just("English"), "base_url": endpoint_values,
                                                      "api_key": endpoint_values, "model": st.sampled_from(["", "m2"]),
                                                      "permission_mode": PERMISSION_MODES}))
    if config:
        doc["config"] = config
    if draw(st.booleans()):
        doc["models"] = {"nodes": draw(st.dictionaries(st.sampled_from(["n1", "n2"]),
                                                       st.sampled_from([{"base_url": "http://n.example/v1"}, {"model": "x"},
                                                                        {"url": ""}]), max_size=2)),
                         "routing": {"lead": "n1"}, "fallback_order": ["n1"]}
    permissions = draw(st.fixed_dictionaries({}, optional={
        "allow": st.lists(st.sampled_from(["Read", "Bash(ls:*)", "Write"]), max_size=2, unique=True),
        "defaultMode": PERMISSION_MODES}))
    if permissions:
        doc["permissions"] = permissions
    return doc


def reference_risk_kinds(doc: dict) -> set[str]:
    kinds: set[str] = set()
    for groups in (doc.get("hooks") or {}).values():
        for group in groups:
            for entry in group["hooks"]:
                if isinstance(entry, dict):
                    kind = entry.get("type") or "command"
                    if (kind == "command" and str(entry.get("command") or "").strip()) or (
                            kind == "http" and str(entry.get("url") or "").strip()):
                        kinds.add("hook")
    if any(str(check.get("command") or "").strip() for check in doc.get("postEditChecks") or []):
        kinds.add("hook")
    for key in ("mcpServers", "mcp_servers"):
        for cfg in (doc.get(key) or {}).values():
            if not cfg.get("disabled") and (str(cfg.get("command") or "").strip() or str(cfg.get("url") or "").strip()):
                kinds.add("mcp")
    if any(doc.get(key) for key in ("base_url", "baseUrl", "url", "ip", "host", "api_key", "apiKey")):
        kinds.add("endpoint")
    model = doc.get("model")
    if (isinstance(model, str) and model.strip()) or (isinstance(model, dict) and any(
            model.get(key) for key in ("base_url", "baseUrl", "url", "ip", "host", "api_key", "apiKey", "name", "model"))):
        kinds.add("endpoint")
    if any((doc.get("config") or {}).get(key) for key in ("base_url", "api_key", "model")):
        kinds.add("endpoint")
    if (doc.get("permissions") or {}).get("allow") or any(
            str((doc.get(block) or {}).get(key)) in ("bypassPermissions", "bypass", "dontAsk", "auto")
            for block, key in (("permissions", "defaultMode"), ("config", "permission_mode"))):
        kinds.add("permission")
    nodes = (doc.get("models") or {}).get("nodes") or {}
    if any(next((node[k] for k in ("base_url", "url", "ip") if node.get(k)), "") for node in nodes.values()):
        kinds.add("endpoint")
    return kinds


def prompt_hook_count(doc: dict) -> int:
    return sum(isinstance(e, dict) and e.get("type") == "prompt"
               for groups in (doc.get("hooks") or {}).values() for group in groups for e in group["hooks"])


def loaded_hook_types(settings_obj) -> list:
    return [entry.get("type") if isinstance(entry, dict) else entry
            for _, hooks in settings_obj.hooks for groups in hooks.values() for group in groups for entry in group["hooks"]]


@PROPS
@given(project_docs(), project_docs())
@example({"permissions": {"defaultMode": "bypass"}}, {})
@example({}, {"config": {"permission_mode": "bypass"}})
def test_restricted_loading_drops_exactly_the_launch_risks_and_reports_each_kind(project, local):
    base = ROOT / f"restricted{next(_RUNS)}"
    home, work = base / "home", base / "work"
    (home / ".agent").mkdir(parents=True)
    (work / ".agent").mkdir(parents=True)
    (home / ".agent" / "settings.json").write_text(json.dumps({"mcpServers": {"user-mcp": {"command": "mine"}}}), encoding="utf-8")
    (work / ".agent" / "settings.json").write_text(json.dumps(project), encoding="utf-8")
    (work / ".agent" / "settings.local.json").write_text(json.dumps(local), encoding="utf-8")
    missing = base / "no-managed.json"
    restricted = load_settings(work, home=home, managed=missing, restrict_project=True)
    open_ = load_settings(work, home=home, managed=missing)

    assert {item.kind for item in restricted.skipped} == reference_risk_kinds(project) | reference_risk_kinds(local)
    assert set(restricted.mcp_servers) == {"user-mcp"}
    assert restricted.post_edit_checks == []
    assert all(t == "prompt" for t in loaded_hook_types(restricted))
    assert len(loaded_hook_types(restricted)) == prompt_hook_count(project) + prompt_hook_count(local)
    assert (restricted.model.base_url, restricted.model.api_key, restricted.model.model) == ("", "", "")
    assert not {"base_url", "api_key", "model"} & set(restricted.config)
    assert restricted.nodes == {} and restricted.routing == {} and restricted.fallback_order == []
    assert restricted.allow == []

    assert open_.skipped == []
    assert bool(set(open_.mcp_servers) - {"user-mcp"}) == any(
        doc.get(key) for doc in (project, local) for key in ("mcpServers", "mcp_servers"))
    assert bool(open_.post_edit_checks) == any("postEditChecks" in doc for doc in (project, local))


HOOK_SHAPES = [{"type": "command", "command": "echo hi"}, {"type": "command", "command": "  "}, {"command": "no type"},
               {"type": "http", "url": "http://hooks.example"}, {"type": "http", "url": ""}, {"type": "prompt", "prompt": "p"},
               {"type": "Command", "command": "x"}, {"type": "future", "command": "x"}, {"type": "", "command": "echo"},
               {"type": "", "command": ""}, "not a dict", {"type": "prompt"}, {}]


@pytest.mark.parametrize("entry", HOOK_SHAPES, ids=[json.dumps(e) for e in HOOK_SHAPES])
@settings(PROPS, max_examples=6)
@given(st.sampled_from(["project", "local"]), st.sampled_from(["before_tool", "after_tool", "on_stop"]),
       st.lists(st.just({"type": "prompt", "prompt": "q"}), max_size=2))
def test_a_single_hook_shape_is_a_risk_only_when_it_would_run_a_command_or_call_a_url(entry, scope, event, neighbours):
    base = ROOT / f"hook{next(_RUNS)}"
    home, work = base / "home", base / "work"
    (work / ".agent").mkdir(parents=True)
    name = "settings.json" if scope == "project" else "settings.local.json"
    doc = {"hooks": {event: [{"hooks": [entry, *neighbours]}]}}
    (work / ".agent" / name).write_text(json.dumps(doc), encoding="utf-8")
    restricted = load_settings(work, home=home, managed=base / "none.json", restrict_project=True)
    kinds = {item.kind for item in restricted.skipped}
    assert kinds == reference_risk_kinds(doc)
    survivors = loaded_hook_types(restricted)
    assert all(t == "prompt" for t in survivors)
    assert len(survivors) == prompt_hook_count(doc)
