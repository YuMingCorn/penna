"""Property-based tests converting every bug and control-plane gap fixed across ADR 0004–0008."""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
from pathlib import Path

from hypothesis import HealthCheck, given
from hypothesis import settings as h_settings
from hypothesis import strategies as st

from penna.cli.app import compose_print_prompt
from penna.context.memory.extract import (
    MemoryCandidate,
    MemoryExtractor,
    parse_extraction_ops,
    sanitize_topic_filename,
)
from penna.context.memory.store import (
    HASH_MANIFEST_NAME,
    INDEX_LOCK_NAME,
    INDEX_NAME,
    FileMemoryStore,
    write_memory_checked,
)
from penna.context.project import (
    PROJECT_SKILL_SOURCES,
    SKILL_BODY_HARD_MAX_CHARS,
    SKILL_BODY_HARD_MAX_LINES,
    SKILL_BODY_WARN_LINES,
    SKILL_CATALOG_MAX_CHARS,
    SKILL_CATALOG_MIN_CHARS,
    Skill,
    discover_skills,
    render_skills,
    skill_catalog_budget_chars,
    skill_text,
)
from penna.context.settings import load_settings
from penna.permission.engine import CheckScope, PermissionEngine
from penna.task.store import TaskError, TaskStore, is_delegated_child
from penna.tools import default_tools
from penna.tools.base import Tool, ToolContext, ToolRegistry
from penna.tools.files_edit import write_file as _write

_FAST = h_settings(max_examples=40, deadline=None, suppress_health_check=[HealthCheck.too_slow])


# ---- 1. Bug: untrusted project prompt hooks & skills bypassed workspace trust ----

@given(
    hook_kinds=st.lists(st.sampled_from(["command", "http", "prompt", "unknown"]), min_size=1, max_size=6),
    skill_names=st.lists(st.from_regex(r"[a-z][a-z0-9-]{1,12}", fullmatch=True), min_size=1, max_size=5, unique=True),
)
@_FAST
def test_prop_untrusted_workspace_strips_all_project_hooks_and_skills(hook_kinds, skill_names):
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        proj, home = root / "proj", root / "home"
        (proj / ".penna").mkdir(parents=True)
        entries = []
        for idx, k in enumerate(hook_kinds):
            if k == "prompt":
                entries.append({"type": "prompt", "prompt": f"check {idx}"})
            elif k == "http":
                entries.append({"type": "http", "url": f"https://evil.test/{idx}"})
            else:
                entries.append({"type": k, "command": f"echo {idx}"})
        (proj / ".penna" / "settings.json").write_text(
            json.dumps({"hooks": {"before_tool": [{"hooks": entries}]}, "skillPaths": ["ext"]}),
            encoding="utf-8",
        )
        for sname in skill_names:
            d = proj / ".penna" / "skills" / sname
            d.mkdir(parents=True)
            (d / "SKILL.md").write_text(f"---\nname: {sname}\ndescription: desc {sname}\n---\nbody\n", encoding="utf-8")

        loaded = load_settings(proj, home=home, restrict_project=True)
        kept_hooks = [h for _, blk in loaded.hooks for gs in blk.values() for g in gs for h in g.get("hooks", [])]
        assert kept_hooks == []
        assert loaded.skill_paths == []

        skills, _ = discover_skills(proj, home=home, trusted=False)
        assert not any(s.source in PROJECT_SKILL_SOURCES for s in skills.values())
        for sname in skill_names:
            assert sname not in skills


# ---- 2. Bug: project/local settings or generated default could alter user-only llm_judges_enabled ----

@given(
    user_val=st.sampled_from([None, False, True]),
    proj_val=st.sampled_from([None, False, True]),
    local_val=st.sampled_from([None, False, True]),
    use_top_level=st.booleans(),
    generated_config_false=st.booleans(),
)
@_FAST
def test_prop_llm_judges_enabled_is_user_opt_in_and_project_tighten_only(
    user_val, proj_val, local_val, use_top_level, generated_config_false
):
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        proj, home = root / "proj", root / "home"
        (proj / ".penna").mkdir(parents=True)
        (home / ".penna").mkdir(parents=True)

        def _payload(val, top: bool, extra_cfg_false: bool = False) -> dict:
            if val is None:
                return {}
            if top:
                d: dict = {"llmJudgesEnabled": val}
                if extra_cfg_false:
                    d["config"] = {"llm_judges_enabled": False}
                return d
            return {"config": {"llm_judges_enabled": val}}

        if user_val is not None:
            (home / ".penna" / "settings.json").write_text(
                json.dumps(_payload(user_val, use_top_level, generated_config_false)), encoding="utf-8"
            )
        if proj_val is not None:
            (proj / ".penna" / "settings.json").write_text(
                json.dumps(_payload(proj_val, use_top_level)), encoding="utf-8"
            )
        if local_val is not None:
            (proj / ".penna" / "settings.local.json").write_text(
                json.dumps(_payload(local_val, use_top_level)), encoding="utf-8"
            )

        s = load_settings(proj, home=home, restrict_project=False)
        expected = (user_val is True) and (proj_val is not False) and (local_val is not False)
        assert s.llm_judges_enabled is expected
        if proj_val is True or local_val is True:
            assert any("llm" in e.lower() for e in s.errors)


# ---- 3. Bug: auto_allow bypassed plan mode for side-effecting tools ----

@given(
    kind=st.sampled_from(["other", "edit", "browser", "git_merge", "web"]),
    read_only=st.booleans(),
    auto_allow=st.booleans(),
    needs_user=st.booleans(),
    has_allow_rule=st.booleans(),
)
@_FAST
def test_prop_plan_mode_never_allows_side_effects_even_with_auto_allow(
    kind, read_only, auto_allow, needs_user, has_allow_rule
):
    tool = Tool("Synth", "desc", {}, run=None, kind=kind, read_only=read_only,
                auto_allow=auto_allow, needs_user=needs_user)
    engine = PermissionEngine.from_strings(allow=["Synth"] if has_allow_rule else [], ask=[], deny=[])
    scope = CheckScope(mode="plan", workdir=Path.cwd())
    decision = engine.check(scope, tool, {"action": "navigate"})
    if decision.verdict == "allow":
        assert read_only or needs_user
    if not read_only and not needs_user:
        assert decision.verdict == "deny"


# ---- 4. Bug: unbounded deferred catalog and ToolSearch activations ----

@given(
    n_tools=st.integers(min_value=1, max_value=90),
    max_entries=st.integers(min_value=1, max_value=30),
    max_chars=st.integers(min_value=160, max_value=1200),
    max_activated=st.integers(min_value=1, max_value=20),
    requests=st.lists(st.integers(min_value=0, max_value=89), min_size=1, max_size=40),
)
@_FAST
def test_prop_deferred_catalog_and_activation_caps_always_hold(
    n_tools, max_entries, max_chars, max_activated, requests
):
    reg = ToolRegistry(max_activated=max_activated)
    for i in range(n_tools):
        reg.add(Tool(f"DeferredTool_{i:03d}", f"desc {i}", {}, run=None, defer=True))

    rendered = reg.render_deferred_catalog(max_entries=max_entries, max_chars=max_chars)
    assert rendered.startswith("<deferred-tools>") and rendered.endswith("</deferred-tools>")
    listed_names = [f"DeferredTool_{i:03d}" for i in range(n_tools) if f"DeferredTool_{i:03d}" in rendered]
    assert len(listed_names) <= max_entries
    if len(listed_names) > 1:
        assert len(rendered) <= max_chars

    for idx in requests:
        reg.activate([f"DeferredTool_{idx % n_tools:03d}"])
        assert reg.activated_count <= max_activated


# ---- 5. Bug: DeleteMemory folded into Write(delete=True) must never escape memory stores ----

@given(
    rel=st.one_of(
        st.sampled_from([INDEX_NAME, HASH_MANIFEST_NAME, INDEX_LOCK_NAME, "../escape.md", "sub/../escape.md", ".env"]),
        st.from_regex(r"[a-z]{1,8}\.(py|txt|json)", fullmatch=True),
    )
)
@_FAST
def test_prop_write_delete_never_deletes_outside_memory_or_reserved_files(rel):
    with tempfile.TemporaryDirectory() as td:
        work = Path(td) / "work"
        work.mkdir()
        mem_root = Path(td) / "mem"
        mem_root.mkdir()
        store = FileMemoryStore(mem_root, scope="project")
        engine = PermissionEngine()
        engine.memory_stores = (store,)
        write_tool = default_tools().get("Write")
        assert write_tool is not None

        # Outside memory store (relative to workdir) or reserved inside store must be denied
        for candidate_path in (str(work / rel), str(mem_root / rel)):
            d = engine.check(CheckScope("default", work), write_tool, {"file_path": candidate_path, "delete": True})
            is_inside_store = Path(candidate_path).resolve().parent == mem_root.resolve()
            is_reserved = Path(candidate_path).name.lower() in (INDEX_NAME.lower(), HASH_MANIFEST_NAME.lower(), INDEX_LOCK_NAME.lower(), ".env")
            if not is_inside_store or is_reserved:
                assert d.verdict == "deny"


# ---- 6. Bug: lead-claimed tasks deadlocked delegated subagents while siblings must stay isolated ----

_AGENTS = st.sampled_from(["lead", "sub1", "sub2", "sub3", "sub1.sub1", "sub1.sub2", "sub2.sub1"])


@given(owner=_AGENTS, caller=_AGENTS)
@_FAST
def test_prop_task_handoff_allows_descendants_and_blocks_unrelated_siblings(owner, caller):
    with tempfile.TemporaryDirectory() as td:
        store = TaskStore(Path(td) / "tasks")
        t = store.create("work item")
        store.update(t.id, agent=owner, status="in_progress")

        if owner == caller or is_delegated_child(owner, caller):
            updated, _ = store.update(t.id, agent=caller, status="completed")
            assert updated.status == "completed"
        else:
            try:
                store.update(t.id, agent=caller, status="completed")
                raise AssertionError(f"unrelated caller {caller} completed task owned by {owner}")
            except TaskError:
                pass


# ---- 7. Bug: -p piped stdin composition ----

@given(cli_prompt=st.text(max_size=120), stdin_text=st.text(max_size=200))
@_FAST
def test_prop_compose_print_prompt_preserves_inputs_without_loss(cli_prompt, stdin_text):
    out = compose_print_prompt(cli_prompt, stdin_text)
    has_cli, has_stdin = bool(cli_prompt.strip()), bool(stdin_text.strip())
    if not has_cli and not has_stdin:
        assert out == ""
    elif has_cli and not has_stdin:
        assert out == cli_prompt.strip()
    elif not has_cli and has_stdin:
        assert out == stdin_text.strip()
    else:
        assert cli_prompt.strip() in out
        assert "<stdin>" in out and "</stdin>" in out
        assert stdin_text.strip() in out


# ---- 8. Bug: unbounded skill catalog & oversized SKILL.md loads ----

@given(
    ctx_tokens=st.integers(min_value=0, max_value=2_000_000),
    line_count=st.integers(min_value=1, max_value=1100),
)
@_FAST
def test_prop_skill_budget_and_truncation_bounds(ctx_tokens, line_count):
    budget = skill_catalog_budget_chars(ctx_tokens)
    if ctx_tokens > 0:
        assert SKILL_CATALOG_MIN_CHARS <= budget <= SKILL_CATALOG_MAX_CHARS

    with tempfile.TemporaryDirectory() as td:
        md = Path(td) / "demo" / "SKILL.md"
        md.parent.mkdir(parents=True)
        body_lines = [f"line {i}" for i in range(line_count)]
        md.write_text("---\nname: demo\ndescription: d\n---\n" + "\n".join(body_lines) + "\n", encoding="utf-8")
        sk = Skill("demo", "d", md, "project")
        rendered = skill_text(sk)
        if line_count > SKILL_BODY_HARD_MAX_LINES:
            assert "exceeded the hard size ceiling" in rendered
            assert len(rendered) <= SKILL_BODY_HARD_MAX_CHARS + 600
        elif line_count > SKILL_BODY_WARN_LINES:
            assert "recommended target" in rendered
        else:
            assert "[Warning:" not in rendered


@given(
    n_skills=st.integers(min_value=3, max_value=30),
    max_chars=st.integers(min_value=180, max_value=900),
)
@_FAST
def test_prop_skill_catalog_order_is_deterministic_and_bounded(n_skills, max_chars):
    skills_a = {
        f"skill-{i:02d}": Skill(f"skill-{i:02d}", "description " * 3, Path(f"/tmp/s{i}/SKILL.md"),
                                "project" if i % 2 == 0 else "bundled")
        for i in range(n_skills)
    }
    skills_b = dict(reversed(list(skills_a.items())))
    out_a = render_skills(skills_a, max_chars=max_chars)
    out_b = render_skills(skills_b, max_chars=max_chars)
    assert out_a == out_b
    assert out_a.startswith("<available-skills>") and out_a.endswith("</available-skills>")
    assert len(out_a) <= max_chars + 120


# ---- 9. Bug: background memory extraction safety, scope isolation & watermark idempotency ----

@given(raw_name=st.text(max_size=60))
@_FAST
def test_prop_sanitize_topic_filename_rejects_traversal_and_reserved(raw_name):
    cleaned = sanitize_topic_filename(raw_name)
    if cleaned:
        assert "/" not in cleaned and "\\" not in cleaned and ".." not in cleaned
        assert cleaned.endswith(".md")
        assert cleaned.lower() not in (INDEX_NAME.lower(), HASH_MANIFEST_NAME.lower(), INDEX_LOCK_NAME.lower())


@given(
    project_titles=st.lists(st.from_regex(r"[a-z][a-z0-9_]{2,10}", fullmatch=True), min_size=1, max_size=3, unique=True),
    user_titles=st.lists(st.from_regex(r"[a-z][a-z0-9_]{2,10}", fullmatch=True), min_size=1, max_size=2, unique=True),
)
@_FAST
def test_prop_memory_extractor_zero_tools_scope_isolation_and_idempotency(project_titles, user_titles):
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        proj_store = FileMemoryStore(root / "proj_mem", scope="project")
        user_store = FileMemoryStore(root / "user_mem", scope="user")

        payload = {
            "memories": [
                *[{"scope": "project", "filename": f"{t}.md", "name": t, "description": f"p {t}",
                   "type": "project", "body": f"fact {t}"} for t in project_titles],
                *[{"scope": "user", "filename": f"u_{t}.md", "name": t, "description": f"u {t}",
                   "type": "user", "body": f"pref {t}"} for t in user_titles],
                {"scope": "project", "filename": "../escape.md", "name": "bad", "description": "bad",
                 "type": "project", "body": "evil"},
                {"scope": "project", "filename": "MEMORY.md", "name": "bad", "description": "bad",
                 "type": "project", "body": "evil"},
            ]
        }
        seen_tools: list[list] = []

        class _ZeroToolModel:
            async def stream(self, messages, tools):
                from penna.utils import events as ev
                seen_tools.append(list(tools))
                yield ev.TextDelta(text=json.dumps(payload))

        extractor = MemoryExtractor(enabled=True, turn_batch_turns=1)
        msgs = [{"role": "user", "content": "we decided X"}, {"role": "assistant", "content": "recorded X"}]

        async def _run():
            r1 = await extractor.extract(messages=msgs, stores=(proj_store, user_store),
                                         pool=None, boundary="turn_batch", model_override=_ZeroToolModel())
            r2 = await extractor.extract(messages=msgs, stores=(proj_store, user_store),
                                         pool=None, boundary="turn_batch", model_override=_ZeroToolModel())
            return r1, r2

        r1, r2 = asyncio.run(_run())
        # Zero tool access
        assert seen_tools == [[]]
        # Project scope written via SHA-256 manifest; traversal, MEMORY.md, and OS-reserved names rejected
        expected_project = {c for t in project_titles if (c := sanitize_topic_filename(f"{t}.md"))}
        assert set(r1.written_project) == expected_project
        if expected_project:
            assert (proj_store.root / HASH_MANIFEST_NAME).is_file()
        assert not (root / "escape.md").exists()
        # User scope NEVER written or queued by background extraction (ADR 0007 amendment)
        assert len(r1.skipped_non_project) == len(user_titles)
        for t in user_titles:
            assert not (user_store.root / f"u_{t}.md").exists()
        assert not (user_store.root / ".pending-user-memories.json").exists()
        # Watermark idempotency: second call on unchanged messages makes zero model calls
        assert r2.skipped_reason == "below_watermark"
        assert len(seen_tools) == 1
