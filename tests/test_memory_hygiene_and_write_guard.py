"""Unit tests for Issue 01: memory prompt hygiene, non-blocking topic lint, and unread-overwrite guard."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from penna.context.compact import estimate_text
from penna.context.memory.store import (
    _HEADER_TOKENS_CACHE,
    _HEADERS_FILE_CACHE,
    HASH_MANIFEST_NAME,
    INDEX_NAME,
    TOPIC_DESCRIPTION_MAX_CHARS,
    TOPIC_MAX_BYTES,
    FileMemoryStore,
    contain_path,
    delete_memory,
    keyword_select,
    lint_memory_topic,
    memory_prompt_section,
    rehash_store,
    verify_memory_hashes,
    write_memory_checked,
)
from penna.context.project import ProjectContext
from penna.tools.base import ToolContext
from penna.tools.files.edit import edit_file, write_file
from penna.tools.files.read import read_file
from tests.agent_factory import make_agent
from tests.fake import FakeModel
from tests.fake import text as fake_text


def _make_store(root: Path) -> FileMemoryStore:
    root.mkdir(parents=True, exist_ok=True)
    return FileMemoryStore(root=root, scope="project", source="default")


def _tool_ctx(workdir: Path, store: FileMemoryStore) -> ToolContext:
    agent = make_agent(workdir, FakeModel(fake_text("ok")))
    agent.services.permissions.memory_stores = [store]
    proj = ProjectContext.load(workdir, memory_stores=[store])
    agent.use_project(proj)
    return ToolContext(
        workdir=workdir,
        agent_name="lead",
        jobs=agent.services.jobs,
        session=agent.scope.session,
        agent=agent,
        read_mtimes={},
    )


def _topic_md(
    *,
    name: str = "Topic",
    description: str = "When to read this topic",
    kind: str = "project",
    modified: str | None = None,
    body: str = "Concise note.",
) -> str:
    lines = ["---", f"name: {name}", f"description: {description}", f"type: {kind}"]
    if modified is not None:
        lines.append(f"modified: {modified}")
    lines.append("---")
    return "\n".join(lines) + f"\n\n{body}\n"


# ---------------------------------------------------------------------------
# 1. Prompt guidance hygiene
# ---------------------------------------------------------------------------


def test_memory_prompt_section_includes_hygiene_rules_within_budget(tmp_path: Path) -> None:
    store = _make_store(tmp_path / "mem")
    section = memory_prompt_section([store], verify_hashes=False)

    assert estimate_text(section) <= 500
    # Also stay well within the 500-token budget under long macOS-length temp paths
    long_root = (
        tmp_path
        / "private_var_folders_td_609dj45d7gl546wl1mn7dsbh0000gn_T_pytest_of_runner"
        / "popen_gw2_test_memory_prompt_section_long_path_budget"
        / "mem"
    )
    long_section = memory_prompt_section([_make_store(long_root)], verify_hashes=False)
    assert estimate_text(long_section) <= 500
    # Save bar: fresh session would otherwise have to ask the user again + exclusions preserved
    assert "fresh session would otherwise have to ask the user again" in section
    assert "git log" in section
    assert "transient task state" in section
    assert "unverified guesses" in section
    assert "`AGENTS.md`" in section
    # Frontmatter description guidance
    assert "when to read" in section
    assert "<= 80 chars" in section
    # Topic granularity guidance
    assert "one subject per document" in section
    assert "<= 4KB" in section
    assert "split when larger" in section
    # Read-before-overwrite hint
    assert "`Read` before overwriting existing memory files" in section

    # Read-only prompt continues to omit write instructions
    write_memory_checked(store, "note.md", _topic_md())
    ro = memory_prompt_section([store], verify_hashes=False, read_only=True)
    assert "fresh session would otherwise have to ask" not in ro
    assert "<= 4KB" not in ro


# ---------------------------------------------------------------------------
# 2. Non-blocking topic lint (pure helper + Write/Edit integration)
# ---------------------------------------------------------------------------


def test_lint_memory_topic_boundaries_multibyte_bom_and_plain_text() -> None:
    # Clean topic -> no warnings
    assert lint_memory_topic(_topic_md(description="Read before changing deploy scripts")) == []

    # Exact 80-char description and exact 4096-byte UTF-8 size -> no warnings
    desc_80 = "d" * TOPIC_DESCRIPTION_MAX_CHARS
    prefix = _topic_md(description=desc_80, modified="2026-12-28", body="")
    pad = TOPIC_MAX_BYTES - len(prefix.encode("utf-8"))
    assert pad > 0
    exact_topic = prefix + ("a" * pad)
    assert len(exact_topic.encode("utf-8")) == TOPIC_MAX_BYTES
    assert lint_memory_topic(exact_topic) == []

    # 81-char description -> description warning only
    desc_81 = "d" * (TOPIC_DESCRIPTION_MAX_CHARS + 1)
    w_desc = lint_memory_topic(_topic_md(description=desc_81))
    assert len(w_desc) == 1
    assert "81/80" in w_desc[0]
    assert "description" in w_desc[0].lower()

    # 4097 bytes (including multibyte CJK where len(str) < 4096) -> size warning only
    cjk_body = "測" * 1400  # 1400 chars, 4200 UTF-8 bytes
    cjk_topic = _topic_md(description="Read for CJK tests", body=cjk_body)
    assert len(cjk_topic) < TOPIC_MAX_BYTES
    assert len(cjk_topic.encode("utf-8")) > TOPIC_MAX_BYTES
    w_size = lint_memory_topic(cjk_topic)
    assert len(w_size) == 1
    assert f"/{TOPIC_MAX_BYTES} bytes" in w_size[0]

    # Both exceeded -> 2 warnings
    both_topic = _topic_md(description=desc_81, body=cjk_body)
    w_both = lint_memory_topic(both_topic)
    assert len(w_both) == 2

    # Leading UTF-8 BOM still parses frontmatter description accurately
    bom_topic = "\ufeff" + _topic_md(description=desc_81)
    w_bom = lint_memory_topic(bom_topic)
    assert len(w_bom) == 1 and "81/80" in w_bom[0]

    # Plain text without frontmatter does not raise and still checks byte size
    assert lint_memory_topic("short plain text") == []
    assert len(lint_memory_topic("x" * (TOPIC_MAX_BYTES + 1))) == 1


def test_write_and_edit_emit_non_blocking_topic_lint_and_skip_memory_index(tmp_path: Path) -> None:
    workdir = tmp_path / "repo"
    workdir.mkdir()
    store = _make_store(tmp_path / "mem")
    ctx = _tool_ctx(workdir, store)

    # Clean new topic -> no lint warning
    clean_path = store.root / "clean.md"
    res_clean = write_file({"file_path": str(clean_path), "content": _topic_md(description="Read before DB work")}, ctx)
    assert res_clean.startswith("Wrote ")
    assert "[memory-lint]" not in res_clean

    # New topic with >80 char description & >4KB body -> succeeds non-blockingly with 2 [memory-lint] lines
    noisy_path = store.root / "noisy.md"
    long_desc = "Read this whenever touching " + ("x" * 70)
    big_body = "detail " * 700
    res_noisy = write_file(
        {"file_path": str(noisy_path), "content": _topic_md(description=long_desc, body=big_body)},
        ctx,
    )
    assert res_noisy.startswith("Wrote ")
    assert noisy_path.is_file()
    lint_lines = [ln for ln in res_noisy.splitlines() if ln.startswith("[memory-lint]")]
    assert len(lint_lines) == 2
    assert any("description" in ln.lower() for ln in lint_lines)
    assert any(f"/{TOPIC_MAX_BYTES} bytes" in ln for ln in lint_lines)

    # Edit expanding a clean topic's description and body over thresholds -> succeeds with [memory-lint]
    edit_over = edit_file(
        {
            "file_path": str(clean_path),
            "old_string": "description: Read before DB work",
            "new_string": f"description: {long_desc}",
        },
        ctx,
    )
    assert edit_over.startswith("Edited ")
    assert "[memory-lint]" in edit_over and "description" in edit_over.lower()

    edit_big = edit_file(
        {
            "file_path": str(clean_path),
            "old_string": "Concise note.",
            "new_string": big_body,
        },
        ctx,
    )
    assert edit_big.startswith("Edited ")
    assert len([ln for ln in edit_big.splitlines() if ln.startswith("[memory-lint]")]) == 2

    # Edit bringing both back under thresholds -> zero lint warnings
    edit_fix1 = edit_file(
        {
            "file_path": str(clean_path),
            "old_string": f"description: {long_desc}",
            "new_string": "description: Read before DB work",
        },
        ctx,
    )
    assert edit_fix1.startswith("Edited ")
    edit_fix2 = edit_file(
        {
            "file_path": str(clean_path),
            "old_string": big_body,
            "new_string": "Concise note.",
        },
        ctx,
    )
    assert edit_fix2.startswith("Edited ")
    assert "[memory-lint]" not in edit_fix2

    # MEMORY.md over 4 KB (but under 200 lines / 25 KB and with valid links) must NOT trigger topic lint
    idx_path = store.root / INDEX_NAME
    idx_lines = [
        "# Project Memory",
        f"- [Clean](clean.md) — {'c' * 60}",
        f"- [Noisy](noisy.md) — {'n' * 60}",
    ]
    idx_lines.extend(f"- Note {i}: {'p' * 80}" for i in range(60))
    idx_content = "\n".join(idx_lines) + "\n"
    assert len(idx_content.encode("utf-8")) > TOPIC_MAX_BYTES
    res_idx = write_file({"file_path": str(idx_path), "content": idx_content}, ctx)
    assert res_idx.startswith("Wrote ")
    assert "[memory-lint]" not in res_idx

    edit_idx = edit_file(
        {
            "file_path": str(idx_path),
            "old_string": "# Project Memory",
            "new_string": "# Repo Memory",
        },
        ctx,
    )
    assert edit_idx.startswith("Edited ")
    assert "[memory-lint]" not in edit_idx


# ---------------------------------------------------------------------------
# 3. Unread-overwrite rejection on existing memory files
# ---------------------------------------------------------------------------


def test_write_rejects_unread_existing_topic_and_index_until_read(tmp_path: Path) -> None:
    workdir = tmp_path / "repo"
    workdir.mkdir()
    store = _make_store(tmp_path / "mem")

    # Pre-existing topic file and MEMORY.md from a prior session
    write_memory_checked(
        store,
        "deploy.md",
        _topic_md(name="Deploy", description="Read before deploy", body="Original deploy steps."),
    )
    index_path = store.root / INDEX_NAME
    index_path.write_text("# Memory\n- [Deploy](deploy.md) — Read before deploy\n", encoding="utf-8")

    ctx = _tool_ctx(workdir, store)
    topic_path = store.root / "deploy.md"

    # Unread Write to existing topic file -> hard-rejected, on-disk content untouched
    rej_topic = write_file(
        {
            "file_path": str(topic_path),
            "content": _topic_md(name="Deploy", description="Overwritten", body="Clobbered."),
        },
        ctx,
    )
    assert rej_topic.startswith("Error:")
    assert "already exists" in rej_topic and "Read" in rej_topic
    assert "Original deploy steps." in topic_path.read_text(encoding="utf-8")

    # Unread Write to existing MEMORY.md -> hard-rejected, on-disk content untouched
    rej_index = write_file(
        {"file_path": str(index_path), "content": "# Clobbered\n"},
        ctx,
    )
    assert rej_index.startswith("Error:")
    assert "already exists" in rej_index and "Read" in rej_index
    assert "- [Deploy](deploy.md)" in index_path.read_text(encoding="utf-8")

    # After Read on topic file -> Write succeeds
    read_topic = read_file({"file_path": str(topic_path)}, ctx)
    assert isinstance(read_topic, str) and "Original deploy steps." in read_topic
    ok_topic = write_file(
        {
            "file_path": str(topic_path),
            "content": _topic_md(name="Deploy", description="Read before deploy", body="Updated deploy steps."),
        },
        ctx,
    )
    assert ok_topic.startswith("Wrote ")
    assert "Updated deploy steps." in topic_path.read_text(encoding="utf-8")

    # After Read on MEMORY.md -> Write succeeds
    read_idx = read_file({"file_path": str(index_path)}, ctx)
    assert isinstance(read_idx, str) and "Deploy" in read_idx
    ok_idx = write_file(
        {
            "file_path": str(index_path),
            "content": "# Memory\n- [Deploy](deploy.md) — Updated deploy guide\n",
        },
        ctx,
    )
    assert ok_idx.startswith("Wrote ")
    assert "Updated deploy guide" in index_path.read_text(encoding="utf-8")

    # External edit after Read still triggers SHA-256 CAS conflict
    topic_path.write_text(
        _topic_md(name="Deploy", description="External", body="External change."),
        encoding="utf-8",
    )
    cas_conflict = write_file(
        {
            "file_path": str(topic_path),
            "content": _topic_md(name="Deploy", description="Stale", body="Stale write."),
        },
        ctx,
    )
    assert cas_conflict.startswith("Error:") and "SHA-256" in cas_conflict
    assert "External change." in topic_path.read_text(encoding="utf-8")


def test_write_allows_brand_new_memory_files_recreate_after_delete_and_normal_workspace_files(tmp_path: Path) -> None:
    workdir = tmp_path / "repo"
    workdir.mkdir()
    store = _make_store(tmp_path / "mem")
    ctx = _tool_ctx(workdir, store)

    # 1. Brand-new topic file and brand-new MEMORY.md succeed without prior Read
    new_topic = store.root / "fresh.md"
    res_new = write_file({"file_path": str(new_topic), "content": _topic_md(body="v1")}, ctx)
    assert res_new.startswith("Wrote ")

    new_index = store.root / INDEX_NAME
    res_idx = write_file({"file_path": str(new_index), "content": "- [Topic](fresh.md) — fresh\n"}, ctx)
    assert res_idx.startswith("Wrote ")

    # 2. Second Write in the SAME session to the just-created topic file succeeds (hash tracked on create)
    res_update = write_file({"file_path": str(new_topic), "content": _topic_md(body="v2")}, ctx)
    assert res_update.startswith("Wrote ")
    assert "v2" in new_topic.read_text(encoding="utf-8")

    # 3. Delete then re-create without Read succeeds
    res_del = write_file({"file_path": str(new_topic), "delete": True}, ctx)
    assert res_del.startswith("Deleted ")
    assert not new_topic.exists()
    res_recreate = write_file({"file_path": str(new_topic), "content": _topic_md(body="v3")}, ctx)
    assert res_recreate.startswith("Wrote ")
    assert "v3" in new_topic.read_text(encoding="utf-8")

    # 4. Existing reserved metadata file (.hashes.json) still returns the reserved-file error, not unread-overwrite
    hashes_path = store.root / HASH_MANIFEST_NAME
    assert hashes_path.is_file()
    rej_reserved = write_file({"file_path": str(hashes_path), "content": "{}"}, ctx)
    assert rej_reserved.startswith("Error:")
    assert "reserved metadata" in rej_reserved
    assert "please Read it before overwriting" not in rej_reserved

    # 5. Existing non-memory workspace file can still be overwritten without prior Read
    ws_file = workdir / "notes.txt"
    ws_file.write_text("old workspace content\n", encoding="utf-8")
    res_ws = write_file({"file_path": str(ws_file), "content": "new workspace content\n"}, ctx)
    assert res_ws.startswith("Wrote ")
    assert ws_file.read_text(encoding="utf-8") == "new workspace content\n"


@pytest.mark.parametrize(
    "bad_manifest",
    [
        "{corrupt-json",
        '{"version": 1, "files": "not-a-dict"}',
    ],
)
def test_corrupt_hash_manifest_preserved_and_reported(tmp_path: Path, bad_manifest: str) -> None:
    store = _make_store(tmp_path / "mem")
    write_memory_checked(store, "a.md", _topic_md(body="alpha"))
    manifest = store.root / HASH_MANIFEST_NAME
    manifest.write_text(bad_manifest, encoding="utf-8")

    report = verify_memory_hashes(store)
    assert report.manifest_corrupt is True
    assert not report.ok
    assert report.untracked == ("a.md",)
    assert manifest.read_text(encoding="utf-8") == bad_manifest

    section = memory_prompt_section([store])
    assert "## Integrity notice" in section
    assert HASH_MANIFEST_NAME in section
    assert "corrupt" in section

    write_memory_checked(store, "b.md", _topic_md(body="beta"))
    assert manifest.read_text(encoding="utf-8") == bad_manifest

    delete_memory(store, "b.md")
    assert manifest.read_text(encoding="utf-8") == bad_manifest

    rehashed = rehash_store(store)
    assert list(rehashed) == ["a.md"]
    clean_report = verify_memory_hashes(store)
    assert clean_report.ok is True
    assert clean_report.manifest_corrupt is False


def test_delete_memory_rechecks_reserved_file_inside_lock(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = _make_store(tmp_path / "mem")
    topic = store.root / "topic.md"
    index = store.root / INDEX_NAME
    topic.write_text(_topic_md(body="keep"), encoding="utf-8")
    index.write_text("- [Topic](topic.md) — keep\n", encoding="utf-8")

    calls = 0

    def _race_contain(raw: str, root: Path | str, root_real: str | None = None) -> Path:
        nonlocal calls
        resolved = contain_path(raw, root, root_real)
        if resolved == topic:
            calls += 1
            if calls == 2:
                return index
        return resolved

    monkeypatch.setattr("penna.context.memory.store.contain_path", _race_contain)
    with pytest.raises(ValueError, match=f"cannot delete {INDEX_NAME}"):
        delete_memory(store, "topic.md")

    assert calls == 2
    assert index.is_file()
    assert topic.is_file()


def test_headers_cache_invalidates_same_tick_same_size_overwrite_and_reuses_tokens(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = _make_store(tmp_path / "mem")
    topic = store.root / "same_tick.md"
    v1 = _topic_md(name="AlphaNode", description="Alpha initial token", body="body")
    v2 = _topic_md(name="BravoNode", description="Bravo initial token", body="body")
    assert len(v1.encode("utf-8")) == len(v2.encode("utf-8"))

    _HEADERS_FILE_CACHE.clear()
    _HEADER_TOKENS_CACHE.clear()
    topic.write_text(v1, encoding="utf-8")
    st1 = topic.stat()
    # Pin clock to st1.st_mtime_ns so CI scheduler stalls never push the test
    # outside _RACY_MTIME_WINDOW_NS while verifying same-tick overwrite invalidation.
    monkeypatch.setattr("penna.context.memory.store.time.time_ns", lambda: st1.st_mtime_ns)
    first = store.headers()
    assert [h.name for h in first] == ["AlphaNode"]
    assert [h.name for h in keyword_select(first, "alphanode", 5)] == ["AlphaNode"]

    # Overwrite with identical byte length and pinned mtime to simulate a coarse filesystem tick.
    topic.write_text(v2, encoding="utf-8")
    os.utime(topic, ns=(st1.st_atime_ns, st1.st_mtime_ns))

    second = store.headers()
    assert [h.name for h in second] == ["BravoNode"]
    assert [h.name for h in keyword_select(second, "bravonode", 5)] == ["BravoNode"]

    # Clearing only _HEADER_TOKENS_CACHE must still serve fresh headers and keyword recall.
    _HEADER_TOKENS_CACHE.clear()
    reloaded = store.headers()
    assert [h.name for h in reloaded] == ["BravoNode"]
    assert [h.name for h in keyword_select(reloaded, "bravonode", 5)] == ["BravoNode"]
