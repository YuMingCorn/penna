"""Deterministic golden pin for memory extraction and consolidation behavior (#90)."""

from __future__ import annotations

import ast
import asyncio
import json
import os
from collections.abc import AsyncIterator, Mapping, Sequence
from pathlib import Path
from typing import Literal

from penna.context.memory import extract as extract_mod
from penna.context.memory.extract import (
    CONSOLIDATION_COOLDOWN_SECONDS,
    CONSOLIDATION_MIN_SESSIONS,
    MemoryCandidate,
    MemoryExtractor,
    apply_consolidation_ops,
    build_extraction_messages,
    consolidate_project_store,
    format_topic_markdown,
    merge_with_existing,
    parse_extraction_ops,
    sanitize_topic_filename,
    should_consolidate,
)
from penna.context.memory.store import (
    ConsolidationState,
    FileMemoryStore,
    MemoryHeader,
    file_sha256,
    write_memory_checked,
)
from penna.utils import events as ev

GOLDEN_PATH = Path(__file__).parent / "fixtures" / "golden" / "memory_extract.golden.json"
FIXED_TODAY = "2026-06-15"


class _FakeModel:
    """Minimal zero-tool streaming model stub for golden tests."""

    def __init__(
        self,
        reply: str = "",
        *,
        name: str = "golden-model",
        error: BaseException | None = None,
    ) -> None:
        self.name = name
        self._reply = reply
        self._error = error
        self.context_window = 32_768
        self.calls: list[tuple[list[dict[str, object]], list[object]]] = []

    async def stream(
        self,
        messages: Sequence[Mapping[str, object]],
        tools: Sequence[object],
        **_kwargs: object,
    ) -> AsyncIterator[ev.Event]:
        self.calls.append(([dict(m) for m in messages], list(tools)))
        if self._error is not None:
            raise self._error
        yield ev.TextDelta(text=self._reply)
        yield ev.StreamDone(finish_reason="stop")


def _make_store(root: Path) -> FileMemoryStore:
    root.mkdir(parents=True, exist_ok=True)
    return FileMemoryStore(root=root, scope="project", source="default")


def _write_topic(
    store: FileMemoryStore,
    filename: str,
    body: str,
    *,
    name: str,
    desc: str,
    kind: Literal["user", "feedback", "project", "reference"] = "project",
    today: str = FIXED_TODAY,
) -> Path:
    cand = MemoryCandidate(filename=filename, name=name, description=desc, kind=kind, body=body)
    text = format_topic_markdown(cand, today=today)
    write_memory_checked(store, filename, text, patch_index=True)
    return store.root / filename


def _build_snapshot(tmp_path: Path) -> dict[str, object]:
    """Compute the full deterministic golden snapshot."""
    # 1. Pure parsing & builders
    sanitize_inputs = [
        "auth_flow.md",
        "no_ext",
        "  Topic-1.2.md  ",
        "../escape.md",
        "sub/file.md",
        "sub\\file.md",
        "MEMORY.md",
        "memory.md",
        "con.md",
        "LPT1",
        "",
        "bad name!.md",
    ]
    sanitize_out = {raw: sanitize_topic_filename(raw) for raw in sanitize_inputs}

    cand = MemoryCandidate(
        filename="deploy_note.md",
        name="Deploy\nNote",
        description="Staging\r\nrelease rule",
        kind="feedback",
        body="**Why:** Keep canary healthy.\n**How to apply:** Wait 10 minutes.\n",
    )
    formatted_md = format_topic_markdown(cand, today=FIXED_TODAY)

    parse_cases: dict[str, str] = {
        "valid_json": json.dumps({
            "memories": [
                {
                    "scope": "project",
                    "filename": "api_url.md",
                    "name": "API URL",
                    "description": "Staging endpoint",
                    "type": "reference",
                    "body": "Use staging.example.invalid.",
                }
            ]
        }),
        "fenced_json": (
            "Here is what I found:\n```json\n"
            + json.dumps({
                "memories": [
                    {
                        "scope": "project",
                        "filename": "db_pool",
                        "name": "DB Pool",
                        "description": "Max 8 conns",
                        "type": "project",
                        "body": "Keep pool size at 8.",
                    }
                ]
            })
            + "\n```\n"
        ),
        "invalid_json": "not valid json {broken",
        "malformed_entries": json.dumps({
            "memories": [
                "not-a-dict",
                {"scope": "global", "filename": "skip_global.md", "name": "G", "description": "D", "type": "user", "body": "B"},
                {"scope": "project", "filename": "../bad.md", "name": "Bad", "description": "D", "type": "project", "body": "B"},
                {"scope": "project", "filename": "ok.md", "name": "OK", "description": "Valid", "type": "unknown", "body": "Body"},
                {"scope": "project", "filename": "ok.md", "name": "OK2", "description": "Valid2", "type": "project", "body": "Body2"},
                {"scope": "project", "filename": "OK.md", "name": "Dup", "description": "Duplicate", "type": "project", "body": "Dup"},
                {"scope": "project", "filename": "missing_body.md", "name": "NoBody", "description": "D", "type": "project", "body": "   "},
            ]
        }),
    }
    parse_out = {
        name: [c.to_dict() for c in parse_extraction_ops(payload)]
        for name, payload in parse_cases.items()
    }

    headers = [
        MemoryHeader(rel="auth.md", name="Auth", description="JWT rotation", type="project", mtime=0.0, scope="project"),
        MemoryHeader(rel="global_pref.md", name="Pref", description="Should be excluded", type="user", mtime=0.0, scope="global"),
    ]
    transcript = [
        {"role": "user", "content": "Remember that staging uses port 8443."},
        {"role": "assistant", "content": "Noted, staging uses port 8443."},
    ]
    extraction_messages = build_extraction_messages(transcript, headers, today=FIXED_TODAY)

    should_consolidate_out = {
        "too_few_topics": should_consolidate(1, 900, 1000, ConsolidationState(0.0, 10), 100_000.0),
        "first_run_low_sessions": should_consolidate(2, 100, 1000, ConsolidationState(0.0, CONSOLIDATION_MIN_SESSIONS - 1), 100_000.0),
        "first_run_enough_sessions": should_consolidate(2, 100, 1000, ConsolidationState(0.0, CONSOLIDATION_MIN_SESSIONS), 100_000.0),
        "first_run_index_budget": should_consolidate(2, 800, 1000, ConsolidationState(0.0, 1), 100_000.0),
        "repeat_cooldown_not_met": should_consolidate(3, 100, 1000, ConsolidationState(10_000.0, 6), 10_000.0 + CONSOLIDATION_COOLDOWN_SECONDS - 1.0),
        "repeat_cooldown_met": should_consolidate(3, 100, 1000, ConsolidationState(10_000.0, 6), 10_000.0 + CONSOLIDATION_COOLDOWN_SECONDS),
        "repeat_index_budget": should_consolidate(3, 800, 1000, ConsolidationState(10_000.0, 1), 10_050.0),
    }

    # 2. _apply_consolidation_ops (update + delete + orphan/dead-link hygiene)
    apply_store = _make_store(tmp_path / "apply_store")
    p_keep = _write_topic(apply_store, "keep.md", "Old keep body.", name="Keep", desc="Old keep")
    p_del = _write_topic(apply_store, "stale.md", "Old stale body.", name="Stale", desc="Old stale")
    p_conflict = _write_topic(apply_store, "conflict.md", "Original body.", name="Conflict", desc="Original")
    orphan_path = apply_store.root / "orphan.md"
    orphan_path.write_text(
        format_topic_markdown(
            MemoryCandidate(filename="orphan.md", name="Orphan", description="Unindexed note", kind="project", body="Orphan body."),
            today=FIXED_TODAY,
        ),
        encoding="utf-8",
    )
    index_path = apply_store.root / "MEMORY.md"
    index_path.write_text(index_path.read_text(encoding="utf-8") + "- [Dead](missing.md) — Dead link\n", encoding="utf-8")
    pre_hashes = {
        "keep.md": file_sha256(p_keep),
        "stale.md": file_sha256(p_del),
        "conflict.md": file_sha256(p_conflict),
    }
    # Mutate conflict.md after snapshot to trigger conflict detection.
    p_conflict.write_text("externally modified\n", encoding="utf-8")
    rel_by_lower = {k: k for k in pre_hashes}
    apply_res = apply_consolidation_ops(
        apply_store,
        {
            "updates": [
                {
                    "filename": "keep.md",
                    "name": "Keep Updated",
                    "description": "Merged keep",
                    "type": "project",
                    "body": "Updated keep body.",
                },
                {
                    "filename": "conflict.md",
                    "name": "Conflict Updated",
                    "description": "Should skip",
                    "type": "project",
                    "body": "Should not overwrite.",
                },
                {
                    "filename": "fresh.md",
                    "name": "Fresh",
                    "description": "New note",
                    "type": "reference",
                    "body": "Fresh body.",
                },
            ],
            "deletes": ["stale.md", "keep.md", "not_in_store.md"],
        },
        pre_hashes,
        rel_by_lower,
        FIXED_TODAY,
    )
    apply_index = index_path.read_text(encoding="utf-8")
    apply_out = {
        "updated": list(apply_res.updated),
        "deleted": list(apply_res.deleted),
        "skipped_conflicts": list(apply_res.skipped_conflicts),
        "skipped_unsafe": list(apply_res.skipped_unsafe),
        "stale_exists": p_del.exists(),
        "dead_link_present": "missing.md" in apply_index,
        "orphan_indexed": "orphan.md" in apply_index,
    }

    # 3. MemoryExtractor.extract (happy, invalid JSON, RuntimeError, TimeoutError)
    async def _run_async_cases() -> dict[str, object]:
        async def _extract_case(label: str, model: _FakeModel) -> dict[str, object]:
            st = _make_store(tmp_path / f"extract_{label}")
            ext = MemoryExtractor(enabled=True, turn_batch_turns=1)
            res = await ext.extract(
                messages=transcript,
                stores=[st],
                pool=None,
                boundary="session_end",
                model_override=model,
            )
            return {
                "watermark_before": res.watermark_before,
                "watermark_after": res.watermark_after,
                "written_project": list(res.written_project),
                "created_project": list(res.created_project),
                "updated_project": list(res.updated_project),
                "skipped_reason": res.skipped_reason,
                "has_notice": bool(res.notice),
                "model": res.model,
                "tools_passed": [len(tools) for _, tools in model.calls],
            }

        happy_reply = json.dumps({
            "memories": [
                {
                    "scope": "project",
                    "filename": "staging_port.md",
                    "name": "Staging Port",
                    "description": "Staging uses 8443",
                    "type": "project",
                    "body": "Always connect to staging on port 8443.",
                }
            ]
        })
        extract_out = {
            "happy": await _extract_case("happy", _FakeModel(happy_reply)),
            "invalid_json": await _extract_case("invalid_json", _FakeModel("not json")),
            "runtime_error": await _extract_case("runtime_error", _FakeModel(error=RuntimeError("boom"))),
            "timeout_error": await _extract_case("timeout_error", _FakeModel(error=TimeoutError("timed out"))),
        }

        # 4. _merge_with_existing TimeoutError fallback
        existing_md = format_topic_markdown(
            MemoryCandidate(
                filename="merge.md",
                name="Merge Note",
                description="Prior fact",
                kind="project",
                body="Existing fact A.",
            ),
            today=FIXED_TODAY,
        )
        new_cand = MemoryCandidate(
            filename="merge.md",
            name="Merge Note",
            description="Updated fact",
            kind="project",
            body="New fact B.",
        )
        merged = await merge_with_existing(
            _FakeModel(error=TimeoutError("merge timeout")),
            existing_md,
            new_cand,
            timeout_s=1.0,
        )
        merge_out = merged.to_dict()

        # 5. consolidate_project_store (RuntimeError -> model_error, happy update/delete)
        c_err_store = _make_store(tmp_path / "cons_err")
        _write_topic(c_err_store, "a.md", "Body A", name="A", desc="Desc A")
        _write_topic(c_err_store, "b.md", "Body B", name="B", desc="Desc B")
        c_err_res = await consolidate_project_store(
            c_err_store,
            model=_FakeModel(error=RuntimeError("endpoint down")),
            today=FIXED_TODAY,
        )

        c_ok_store = _make_store(tmp_path / "cons_ok")
        _write_topic(c_ok_store, "alpha.md", "Alpha old.", name="Alpha", desc="Alpha desc")
        _write_topic(c_ok_store, "beta.md", "Beta duplicate.", name="Beta", desc="Beta desc")
        c_ok_reply = json.dumps({
            "updates": [
                {
                    "filename": "alpha.md",
                    "name": "Alpha Merged",
                    "description": "Combined alpha and beta",
                    "type": "project",
                    "body": "Alpha merged with beta.",
                }
            ],
            "deletes": ["beta.md"],
        })
        c_ok_res = await consolidate_project_store(
            c_ok_store,
            model=_FakeModel(c_ok_reply),
            today=FIXED_TODAY,
        )
        cons_out = {
            "runtime_error": {
                "skipped_reason": c_err_res.skipped_reason,
                "updated": list(c_err_res.updated),
                "deleted": list(c_err_res.deleted),
                "model": c_err_res.model,
            },
            "happy": {
                "skipped_reason": c_ok_res.skipped_reason,
                "updated": list(c_ok_res.updated),
                "deleted": list(c_ok_res.deleted),
                "model": c_ok_res.model,
                "beta_exists": (c_ok_store.root / "beta.md").exists(),
            },
        }
        return {"extract": extract_out, "merge_timeout_fallback": merge_out, "consolidate": cons_out}

    async_out = asyncio.run(_run_async_cases())

    return {
        "sanitize_topic_filename": sanitize_out,
        "format_topic_markdown": formatted_md,
        "parse_extraction_ops": parse_out,
        "build_extraction_messages": extraction_messages,
        "should_consolidate": should_consolidate_out,
        "apply_consolidation_ops": apply_out,
        **async_out,
    }


def test_memory_extract_golden(tmp_path: Path) -> None:
    """Verify extraction and consolidation outputs match the committed golden fixture."""
    snapshot = _build_snapshot(tmp_path)
    if os.environ.get("PENNA_UPDATE_GOLDEN") == "1":
        GOLDEN_PATH.parent.mkdir(parents=True, exist_ok=True)
        GOLDEN_PATH.write_text(
            json.dumps(snapshot, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
    assert GOLDEN_PATH.is_file(), f"Missing golden fixture: {GOLDEN_PATH}"
    expected = json.loads(GOLDEN_PATH.read_text(encoding="utf-8"))
    assert snapshot == expected
    assert hasattr(extract_mod, "MemoryExtractor")


def test_parsing_module_has_no_asyncio_or_httpx_imports() -> None:
    """Confirm parsing.py stays pure with zero asyncio or httpx imports."""
    parsing_path = Path(__file__).resolve().parents[1] / "src" / "penna" / "context" / "memory" / "parsing.py"
    tree = ast.parse(parsing_path.read_text(encoding="utf-8"), filename=str(parsing_path))
    forbidden: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".", 1)[0]
                if root in {"asyncio", "httpx"}:
                    forbidden.append(alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module is not None:
            root = node.module.split(".", 1)[0]
            if root in {"asyncio", "httpx"}:
                forbidden.append(node.module)
    assert forbidden == []
