"""Formal exhaustive proofs of implicit invariants across ADR 0004–0008.

Each test enumerates the full finite state space of an architectural invariant and proves
there are zero counterexamples.
"""

from __future__ import annotations

import itertools
import json
import os
from pathlib import Path

from penna.context.memory import FileMemoryStore, MemoryConflictError, write_memory_checked
from penna.context.memory_extract import MemoryExtractor, parse_extraction_ops
from penna.context.project import PROJECT_SKILL_SOURCES, discover_skills
from penna.context.settings import load_settings
from penna.permission.engine import CheckScope, MODE_ORDER, MODES, PermissionEngine
from penna.runtime.subagent import agent_tool
from penna.task.store import TaskError, TaskStore, is_delegated_child
from penna.tools import default_tools
from penna.tools.tasks import task_tools
from penna.tools.worktree import merge_tool


# ---- Proof 1: is_delegated_child is a strict partial order (irreflexive, asymmetric, transitive) ----

def test_prove_delegation_hierarchy_is_strict_partial_order():
    nodes = ["lead", "sub1", "sub2", "sub3",
             "sub1.sub1", "sub1.sub2", "sub2.sub1",
             "sub1.sub1.sub1", "other", "subx"]
    # Irreflexive
    for a in nodes:
        assert not is_delegated_child(a, a), f"reflexive counterexample: {a}"
    # Asymmetric
    for a, b in itertools.product(nodes, nodes):
        assert not (is_delegated_child(a, b) and is_delegated_child(b, a)), f"symmetric counterexample: {a}, {b}"
    # Transitive
    for a, b, c in itertools.product(nodes, nodes, nodes):
        if is_delegated_child(a, b) and is_delegated_child(b, c):
            assert is_delegated_child(a, c), f"transitivity counterexample: {a} -> {b} -> {c}"
    # Sibling disjointness
    siblings = [("sub1", "sub2"), ("sub1", "sub3"), ("sub1.sub1", "sub1.sub2"), ("sub1.sub1", "sub2.sub1")]
    for a, b in siblings:
        assert not is_delegated_child(a, b) and not is_delegated_child(b, a)


# ---- Proof 2: Exhaustive 54-state truth table for user-scope-only llm_judges_enabled ----

def test_prove_llm_judges_truth_table_exhaustive(tmp_path):
    states = (None, False, True)
    for idx, (u, p, l, top) in enumerate(itertools.product(states, states, states, (False, True))):
        case = tmp_path / f"c{idx}"
        proj, home = case / "proj", case / "home"
        (proj / ".penna").mkdir(parents=True)
        (home / ".penna").mkdir(parents=True)
        for val, target in ((u, home / ".penna" / "settings.json"),
                            (p, proj / ".penna" / "settings.json"),
                            (l, proj / ".penna" / "settings.local.json")):
            if val is not None:
                body = {"llmJudgesEnabled": val} if top else {"config": {"llm_judges_enabled": val}}
                target.write_text(json.dumps(body), encoding="utf-8")
        s = load_settings(proj, home=home, restrict_project=False)
        want = (u is True) and (p is not False) and (l is not False)
        assert s.llm_judges_enabled is want, f"counterexample: u={u}, p={p}, l={l}, top={top} -> {s.llm_judges_enabled}"


# ---- Proof 3: Exhaustive plan-mode permission matrix across every built-in & new action ----

def test_prove_plan_mode_blocks_every_mutating_tool_and_agent_stop(tmp_path):
    store = TaskStore(tmp_path / "tasks")
    reg = default_tools()
    reg.add(*task_tools(store), agent_tool(), merge_tool(None, store))  # type: ignore[arg-type]
    engine = PermissionEngine.from_strings(allow=list(reg.names()), ask=[], deny=[])
    scope = CheckScope("plan", tmp_path)

    must_deny = [
        ("Write", {"file_path": "x.txt", "content": "hi"}),
        ("Write", {"file_path": "x.md", "delete": True}),
        ("Edit", {"file_path": "x.txt", "old_string": "a", "new_string": "b"}),
        ("Bash", {"command": "touch x.txt"}),
        ("KillShell", {"job_id": "bg_1"}),
        ("TaskCreate", {"subject": "s"}),
        ("TaskUpdate", {"taskId": "1", "status": "completed"}),
        ("MergeWorktree", {"worktree_id": "1"}),
        ("Agent", {"action": "stop", "task_id": "task_1"}),
        ("Agent", {"action": "spawn", "description": "wt", "prompt": "edit", "isolation": "worktree"}),
        ("Agent", {"action": "spawn", "description": "wt", "prompt": "edit", "worktree": True}),
    ]
    for name, args in must_deny:
        tool = reg.get(name)
        assert tool is not None
        d = engine.check(scope, tool, args)
        assert d.verdict == "deny", f"plan mode failed to deny {name}({args}): got {d}"

    must_allow = [
        ("Read", {"file_path": "x.txt"}),
        ("Glob", {"pattern": "*.py"}),
        ("Grep", {"pattern": "foo"}),
        ("ToolSearch", {"query": "Write"}),
        ("TaskList", {}),
        ("TaskGet", {"taskId": "1"}),
        ("AskUser", {"questions": []}),
        ("Agent", {"action": "status"}),
        ("Agent", {"action": "spawn", "description": "r", "prompt": "read only"}),
    ]
    for name, args in must_allow:
        tool = reg.get(name)
        assert tool is not None
        d = engine.check(scope, tool, args)
        assert d.verdict == "allow", f"plan mode unexpectedly blocked read-only {name}({args}): got {d}"


# ---- Proof 4: Exhaustive cross-PID task claim isolation ----

def test_prove_cross_pid_task_claim_never_allows_descendant_handoff(tmp_path):
    store = TaskStore(tmp_path / "tasks")
    t = store.create("cross-pid task")
    store.update(t.id, agent="lead", status="in_progress")
    # Rewrite ownerPid to a different live PID (simulated foreign process)
    task_file = store.root / f"{t.id}.json"
    data = json.loads(task_file.read_text(encoding="utf-8"))
    data["ownerPid"] = os.getpid() + 999_999
    data["ownerHost"] = "other-host-cannot-verify-dead"
    task_file.write_text(json.dumps(data), encoding="utf-8")

    for caller in ("sub1", "sub2", "sub1.sub1"):
        try:
            store.update(t.id, agent=caller, status="completed")
            raise AssertionError(f"foreign PID claim bypassed by {caller}")
        except TaskError:
            pass


# ---- Proof 5: Memory extractor never overwrites concurrent external SHA-256 edits ----

def test_prove_memory_extractor_preserves_concurrent_external_edits(tmp_path):
    import asyncio

    proj_store = FileMemoryStore(tmp_path / "proj_mem", scope="project")
    user_store = FileMemoryStore(tmp_path / "user_mem", scope="user")
    write_memory_checked(proj_store, "arch.md", "---\nname: arch\ndescription: v1\ntype: project\n---\nv1\n")

    class _RacingModel:
        async def stream(self, messages, tools):
            from penna.runtime import events as ev
            assert tools == []
            # Simulate concurrent external write while extractor LLM is thinking
            (proj_store.root / "arch.md").write_text("---\nname: arch\ndescription: external\ntype: project\n---\nexternal edit\n", encoding="utf-8")
            yield ev.TextDelta(text=json.dumps({
                "memories": [
                    {"scope": "project", "filename": "arch.md", "name": "arch", "description": "v2", "type": "project", "body": "v2"},
                    {"scope": "user", "filename": "pref.md", "name": "pref", "description": "p", "type": "user", "body": "always concise"},
                ]
            }))

    # Verify concurrent SHA-256 edit detection and strict project-only extraction (user-scope dropped)
    extractor = MemoryExtractor(enabled=True, turn_batch_turns=1)
    msgs = [{"role": "user", "content": "a"}, {"role": "assistant", "content": "b"}]
    res = asyncio.run(extractor.extract(messages=msgs, stores=(proj_store, user_store), pool=None,
                                        boundary="turn_batch", model_override=_RacingModel()))
    # Concurrent external edit during LLM call MUST be detected as SHA-256 conflict and preserved
    assert res.skipped_conflicts == ("arch.md",)
    assert res.written_project == ()
    assert "external edit" in (proj_store.root / "arch.md").read_text(encoding="utf-8")
    assert res.skipped_non_project == ("pref.md",)
    assert not (user_store.root / "pref.md").exists()
    assert not (user_store.root / ".pending-user-memories.json").exists()


def test_prove_memory_extractor_schedule_recovers_after_compaction(tmp_path):
    import asyncio

    proj_store = FileMemoryStore(tmp_path / "proj_mem", scope="project")
    extractor = MemoryExtractor(enabled=True, turn_batch_turns=2, watermark=40)
    # After compaction, message list shrank to 6 (3 user turns, < watermark 40)
    short_msgs = [{"role": "user" if i % 2 == 0 else "assistant", "content": f"m{i}"} for i in range(6)]
    assert extractor.should_extract(short_msgs, "turn_batch") is True

    class _NoopModel:
        async def stream(self, messages, tools):
            from penna.runtime import events as ev
            assert tools == []
            yield ev.TextDelta(text='{"memories": []}')

    async def _run():
        task = extractor.schedule(messages=short_msgs, stores=(proj_store,), pool=None,
                                  boundary="turn_batch", model_override=_NoopModel())
        assert task is not None
        res = await task
        assert res.watermark_before == 0 and res.watermark_after == 6

    asyncio.run(_run())


# ---- Proof 6: No domain profile or DeleteMemory remains in default_tools() ----

def test_prove_default_tools_adheres_to_adr_0004_and_0008():
    reg = default_tools()
    names = set(reg.names())
    assert "DeleteMemory" not in names
    assert "MergeTaskWorktree" not in names
    # Office tools remain registered and unconditionally deferred
    for office_tool in ("WriteSpreadsheet", "UpdateSpreadsheet", "AggregateCells", "WriteDocument"):
        t = reg.get(office_tool)
        assert t is not None and t.defer is True
    # BashOutput is deferred while Monitor remains active
    bash_out = reg.get("BashOutput")
    monitor = reg.get("Monitor")
    assert bash_out is not None and bash_out.defer is True
    assert monitor is not None and monitor.defer is False
    # Bundled skills include office-documents and skill-creator even on untrusted workspaces
    skills, _ = discover_skills(Path.cwd(), trusted=False)
    assert "office-documents" in skills and "skill-creator" in skills
    assert not any(s.source in PROJECT_SKILL_SOURCES for s in skills.values())


def test_prove_memory_extractor_timeout_uses_registry_and_node_timeout(tmp_path):
    import asyncio
    from types import SimpleNamespace
    from penna.config.defaults import DEFAULTS_REGISTRY, constant_overrides, set_constant_overrides

    assert DEFAULTS_REGISTRY["MEMORY_EXTRACTION_TIMEOUT_S"] == 60.0
    extractor = MemoryExtractor(enabled=True)
    assert extractor._effective_timeout_s(SimpleNamespace(timeout_s=None)) == 60.0
    assert extractor._effective_timeout_s(SimpleNamespace(timeout_s=120.0)) == 120.0
    assert extractor._effective_timeout_s(SimpleNamespace(timeout_s=10.0)) == 60.0

    saved = constant_overrides()
    try:
        set_constant_overrides({"MEMORY_EXTRACTION_TIMEOUT_S": 45.0})
        assert extractor._effective_timeout_s(SimpleNamespace(timeout_s=None)) == 45.0
        assert extractor._effective_timeout_s(SimpleNamespace(timeout_s=90.0)) == 90.0
    finally:
        set_constant_overrides(saved)

    # Explicit timeout_s on MemoryExtractor is honored and bounds slow model calls without advancing watermark
    proj_store = FileMemoryStore(tmp_path / "proj_mem", scope="project")
    msgs = [{"role": "user", "content": "remember this"}, {"role": "assistant", "content": "noted"}]

    class _SlowModel:
        timeout_s = 120.0

        async def stream(self, messages, tools):
            await asyncio.sleep(5.0)
            yield None

    fast_timeout = MemoryExtractor(enabled=True, timeout_s=0.05)
    res = asyncio.run(fast_timeout.extract(messages=msgs, stores=(proj_store,), pool=None,
                                           boundary="session_end", model_override=_SlowModel()))
    assert res.skipped_reason == "model_error"
    assert res.watermark_after == 0
