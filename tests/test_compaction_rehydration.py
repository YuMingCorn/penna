"""Real-filesystem + real git repo + real loopback HTTP tests for Post-Compaction File Rehydration.

Zero mocks: uses real files on disk, real git repositories, real PermissionEngine rules,
real OpenAIClient against a local ThreadingHTTPServer, and real Agent/Session instances.
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import zipfile
from pathlib import Path
from typing import Any

import pytest

from penna.context.compact import (
    RECOVERY_HEADER_END,
    SUMMARY_PROMPT,
    SUMMARY_SECTIONS,
    USER_MESSAGE_EXCLUSIONS,
    CompactionConfig,
    RehydratedFile,
    RehydrationResult,
    compute_rehydration_budget,
    estimate_tokens,
    extract_modified_files,
    extract_structured_state,
    extract_tail_file_paths,
    precompute_prompt,
    recovery_header,
    rehydrate_modified_files,
    render_rehydrated_files,
    summary_message,
)
from penna.context.precompute import (
    Sidecar,
    SidecarState,
    _typed_text,
    carry_forward,
    prefix_hash,
    text_hash,
)
from penna.context.session import Session
from penna.model.client import OpenAIModel
from penna.permission.engine import CheckScope, PermissionEngine
from penna.config.rules import parse_rule
from penna.runtime.core.compaction import Tokens, compact_context
from penna.utils import events as ev
from tests.agent_factory import make_agent
from tests.e2e.harness import API_KEY, MODEL, ScriptedModelServer, say


def _tool_round(call_id: str, name: str, args: dict[str, Any], result: str = "ok") -> list[dict[str, Any]]:
    return [
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": call_id,
                    "type": "function",
                    "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)},
                }
            ],
        },
        {"role": "tool", "tool_call_id": call_id, "content": result},
    ]


def _init_git_repo(repo: Path) -> None:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Penna Test",
        "GIT_AUTHOR_EMAIL": "test@penna.local",
        "GIT_COMMITTER_NAME": "Penna Test",
        "GIT_COMMITTER_EMAIL": "test@penna.local",
    }
    subprocess.run(["git", "init"], cwd=repo, env=env, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Penna Test"], cwd=repo, env=env, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@penna.local"], cwd=repo, env=env, check=True, capture_output=True)


def _git_commit_all(repo: Path, message: str) -> None:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Penna Test",
        "GIT_AUTHOR_EMAIL": "test@penna.local",
        "GIT_COMMITTER_NAME": "Penna Test",
        "GIT_COMMITTER_EMAIL": "test@penna.local",
    }
    subprocess.run(["git", "add", "-A"], cwd=repo, env=env, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", message], cwd=repo, env=env, check=True, capture_output=True)


def _real_client(server: ScriptedModelServer, *, window_tokens: int) -> OpenAIModel:
    client = OpenAIModel(base_url=server.base_url, api_key=API_KEY, model=MODEL)
    client.window_setting = window_tokens
    return client


# ==================================================================================================
# 1. PROMPT UPGRADE & SECTION 6 EXCLUSIONS
# ==================================================================================================


def test_prompts_require_final_state_and_forbid_edit_chronology() -> None:
    assert "current final state" in SUMMARY_PROMPT.lower()
    assert "edit-by-edit" in SUMMARY_PROMPT.lower()
    assert "never" in SUMMARY_PROMPT.lower() or "do not" in SUMMARY_PROMPT.lower()

    sec3 = SUMMARY_SECTIONS[2]
    assert sec3.number == 3
    assert "current final state" in sec3.guide.lower()
    assert "edit-by-edit" in sec3.guide.lower()
    assert "do not" in sec3.guide.lower()

    full_precompute = precompute_prompt()
    assert "current final state" in full_precompute.lower()
    assert "rehydrated-files" in USER_MESSAGE_EXCLUSIONS
    assert "rehydrated-files" in full_precompute


def test_rehydrated_files_never_leak_into_section_6_all_user_messages() -> None:
    rehydrated_block = render_rehydrated_files(
        RehydrationResult(
            files=(
                RehydratedFile(
                    path="src/engine.py",
                    mode="full",
                    line_count=2,
                    content="SECRET_SOURCE_SENTINEL = 42\ndef run(): return SECRET_SOURCE_SENTINEL",
                    tokens=25,
                ),
            ),
            total_tokens=25,
            skipped=(),
        )
    )
    hdr = recovery_header(
        summary="## 1. Primary Request and Intent\nFix engine",
        current_request="",
        structured_state="<structured-state>\nmodified_files:\n- src/engine.py\n</structured-state>",
        rehydrated=rehydrated_block,
    )
    assert hdr["content"].index("<rehydrated-files>") < hdr["content"].index(RECOVERY_HEADER_END)

    # Case A: merged recovery header + user follow-up after RECOVERY_HEADER_END
    merged_msg = {"role": "user", "content": f"{hdr['content']}\n\nPlease ship the fix now."}
    assert _typed_text(merged_msg) == "Please ship the fix now."
    assert "SECRET_SOURCE_SENTINEL" not in _typed_text(merged_msg)

    # Case B: standalone user message containing an injected <rehydrated-files> block
    standalone_msg = {"role": "user", "content": f"{rehydrated_block}\n\nActual user instruction."}
    assert _typed_text(standalone_msg) == "Actual user instruction."
    assert "SECRET_SOURCE_SENTINEL" not in _typed_text(standalone_msg)

    # Case C: carry_forward rebuilds section 6 when model omitted <all-user-messages>
    rebuilt_summary, rebuilt = carry_forward(
        "## 1. Primary Request and Intent\nFix\n\n## 7. Pending Tasks\nNone",
        previous=None,
        budget=4000,
        covered=[merged_msg, standalone_msg],
    )
    assert rebuilt is True
    assert "Please ship the fix now." in rebuilt_summary
    assert "Actual user instruction." in rebuilt_summary
    assert "SECRET_SOURCE_SENTINEL" not in rebuilt_summary
    assert "<rehydrated-files>" not in rebuilt_summary


# ==================================================================================================
# 2. PATH NORMALIZATION, RECENCY ORDER, MULTIEDIT & COMPACTION #2 CARRY-FORWARD
# ==================================================================================================


def test_extract_modified_files_normalizes_dedups_orders_recency_and_carries_forward(tmp_path: Path) -> None:
    msgs: list[dict[str, Any]] = [
        {"role": "user", "content": "edit files"},
        *_tool_round("c1", "Write", {"file_path": "src/a.py"}),
        *_tool_round("c2", "Edit", {"file_path": "./src/b.py"}),
        *_tool_round("c3", "MultiEdit", {"file_path": r"src\a.py"}),
        *_tool_round("c4", "DocumentWrite", {"file_path": "docs/spec.txt"}),
        *_tool_round("c5", "Edit", {"file_path": "src/broken.py"}, result="Error: old_string not found"),
    ]
    found = extract_modified_files(msgs, workdir=tmp_path)
    assert found == ["docs/spec.txt", "src/a.py", "src/b.py"]

    state_c1 = extract_structured_state(msgs, workdir=tmp_path)
    assert "modified_files:\n- docs/spec.txt\n- src/a.py\n- src/b.py\n" in state_c1

    # Compaction #2: prior header + new edits (including re-editing an older file)
    c1_header = recovery_header(
        summary="summary #1",
        current_request="",
        structured_state=state_c1,
    )
    c2_msgs: list[dict[str, Any]] = [
        c1_header,
        *_tool_round("c6", "Edit", {"file_path": "./src/b.py"}),
        *_tool_round("c7", "MultiEdit", {"file_path": "src/new_file.py"}),
    ]
    found_c2 = extract_modified_files(c2_msgs, workdir=tmp_path)
    assert found_c2 == ["src/new_file.py", "src/b.py", "docs/spec.txt", "src/a.py"]

    # Also works with sync summary_message (no RECOVERY_HEADER_END)
    c1_sync = summary_message(summary="sync #1", current_request="", structured_state=state_c1)
    c2_sync_msgs: list[dict[str, Any]] = [
        c1_sync,
        *_tool_round("c8", "Write", {"file_path": "src/final.py"}),
    ]
    assert extract_modified_files(c2_sync_msgs, workdir=tmp_path) == [
        "src/final.py",
        "docs/spec.txt",
        "src/a.py",
        "src/b.py",
    ]


# ==================================================================================================
# 3. SMALL FILES, TOP-5 ORDERING, FINAL DISK STATE, MINIFIED LINE CAP & TAIL DEDUP
# ==================================================================================================


def test_small_files_rehydrate_live_final_disk_state_and_top5_recency(tmp_path: Path) -> None:
    for i in range(1, 8):
        p = tmp_path / f"mod_{i}.py"
        p.write_text(f"VERSION = 'intermediate_{i}'\n", encoding="utf-8")
        # Overwrite with final state
        p.write_text(f"VERSION = 'final_{i}'\ndef fn_{i}() -> int:\n    return {i}\n", encoding="utf-8")

    # Passed in most-recently-modified-first order: mod_7 .. mod_1
    ordered_paths = [f"mod_{i}.py" for i in range(7, 0, -1)]
    res = rehydrate_modified_files(ordered_paths, tmp_path, budget_tokens=4000, max_files=5)

    assert [f.path for f in res.files] == ["mod_7.py", "mod_6.py", "mod_5.py", "mod_4.py", "mod_3.py"]
    assert all(f.mode == "full" for f in res.files)
    assert "final_7" in res.files[0].content
    assert "intermediate_7" not in res.files[0].content
    assert "mod_2.py" in res.skipped and "mod_1.py" in res.skipped
    assert res.total_tokens <= 4000


def test_minified_oversized_single_line_file_capped_within_budget(tmp_path: Path) -> None:
    minified = tmp_path / "bundle.min.json"
    minified.write_text('{"payload":"' + ("a" * 30_000) + '"}', encoding="utf-8")

    res = rehydrate_modified_files(["bundle.min.json"], tmp_path, budget_tokens=1200)
    assert len(res.files) == 1
    item = res.files[0]
    assert item.mode == "full"
    assert "[line cut:" in item.content
    assert item.tokens <= 1200
    assert res.total_tokens <= 1200


def test_tail_dedup_skips_files_in_exclude_paths_without_burning_top5_slots(tmp_path: Path) -> None:
    for name in ("a.py", "b.py", "c.py", "d.py", "e.py", "f.py"):
        (tmp_path / name).write_text(f"FILE = {name!r}\n", encoding="utf-8")

    tail = [
        {"role": "user", "content": "check a and write b"},
        *_tool_round("t1", "Read", {"file_path": "./a.py"}, result="     1\tFILE = 'a.py'\n"),
        *_tool_round("t2", "Edit", {"file_path": "b.py"}, result="ok"),
    ]
    exclude = extract_tail_file_paths(tail, workdir=tmp_path)
    assert exclude == {"a.py", "b.py"}

    res = rehydrate_modified_files(
        ["a.py", "b.py", "c.py", "d.py", "e.py", "f.py"],
        tmp_path,
        budget_tokens=4000,
        max_files=4,
        exclude_paths=exclude,
    )
    assert [f.path for f in res.files] == ["c.py", "d.py", "e.py", "f.py"]
    assert "a.py" in res.skipped and "b.py" in res.skipped


# ==================================================================================================
# 4. LARGE FILES: REAL GIT REPO OUTLINE + DIFF STAT + CONTEXT POINTER, AND NON-GIT FALLBACK
# ==================================================================================================


def test_large_file_in_real_git_repo_degrades_to_outline_diff_stat_and_pointer(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_git_repo(repo)

    big = repo / "src" / "service.py"
    big.parent.mkdir(parents=True)
    initial_lines = [f"def initial_fn_{i}(x: int) -> int:\n    return x + {i}\n" for i in range(1, 20)]
    big.write_text("\n".join(initial_lines), encoding="utf-8")
    _git_commit_all(repo, "initial commit")

    # Mutate file to be large (>300 lines) with classes and functions
    body_blocks = ["class CoreService:\n    def start(self) -> None:\n        pass\n"]
    for i in range(1, 45):
        body_blocks.append(
            f"def handler_{i}(payload: dict[str, object]) -> int:\n"
            + "".join(f"    step_{j} = {i + j}  # deterministic computation padding line\n" for j in range(1, 8))
            + f"    return {i}\n"
        )
    final_text = "\n".join(body_blocks)
    big.write_text(final_text, encoding="utf-8")
    expected_lines = len(final_text.splitlines())

    res = rehydrate_modified_files(["src/service.py"], repo, budget_tokens=1600)
    assert len(res.files) == 1
    item = res.files[0]
    assert item.path == "src/service.py"
    assert item.mode == "outline_pointer"
    assert item.line_count == expected_lines
    assert f"Lines: {expected_lines}" in item.content
    assert "class CoreService:" in item.content
    assert "def handler_1(" in item.content
    assert "Git diff stat:" in item.content
    assert "service.py" in item.content
    assert f'<context-pointer path="src/service.py" kind="file_read" lines="1-{expected_lines}"' in item.content
    assert f'bytes="{big.stat().st_size}"' in item.content
    assert item.tokens <= 1600


def test_large_file_outside_git_repo_works_cleanly_without_crashing(tmp_path: Path) -> None:
    work = tmp_path / "plain_dir"
    work.mkdir()
    doc = work / "guide.md"
    sections = [
        f"## Section {i}\n" + "\n".join(f"Paragraph line {j} with detailed architectural explanation." for j in range(12))
        for i in range(1, 25)
    ]
    doc.write_text("\n".join(sections), encoding="utf-8")

    res = rehydrate_modified_files(["guide.md"], work, budget_tokens=1000)
    assert len(res.files) == 1
    item = res.files[0]
    assert item.mode == "outline_pointer"
    assert "## Section 1" in item.content
    assert "Git diff stat:" not in item.content
    assert '<context-pointer path="guide.md" kind="file_read"' in item.content


# ==================================================================================================
# 5. HARD SECURITY & SAFETY EXCLUSIONS + SECRET REDACTION
# ==================================================================================================


def test_hard_security_exclusions_binary_missing_denied_and_redaction(tmp_path: Path) -> None:
    work = tmp_path / "workspace"
    outside = tmp_path / "outside"
    work.mkdir()
    outside.mkdir()

    # Create sensitive files inside workspace
    (work / ".env").write_text("DATABASE_URL=postgres://u:p@host/db\n", encoding="utf-8")
    (work / ".env.production").write_text("PROD_KEY=topsecret\n", encoding="utf-8")
    (work / ".penna").mkdir()
    (work / ".penna" / "settings.local.json").write_text('{"api_key":"sk-local-1234567890"}\n', encoding="utf-8")
    (work / "server.key").write_text("-----BEGIN PRIVATE KEY-----\nSECRET\n", encoding="utf-8")
    (work / "cert.pem").write_text("-----BEGIN CERTIFICATE-----\nCERT\n", encoding="utf-8")
    (work / "id_rsa").write_text("SSH PRIVATE KEY\n", encoding="utf-8")
    (work / "id_ed25519").write_text("SSH ED25519 KEY\n", encoding="utf-8")
    (work / "aws_credentials.json").write_text('{"secret":"xyz"}\n', encoding="utf-8")
    (work / "app_secret.yaml").write_text("token: abc\n", encoding="utf-8")

    # Outside file + path traversal + real link escaping workdir (NTFS junction on Windows, symlink on POSIX)
    outside_file = outside / "escape_secret.txt"
    outside_file.write_text("OUTSIDE_WORKSPACE_SECRET\n", encoding="utf-8")
    escape_candidates = ["../outside/escape_secret.txt", str(outside_file)]
    cleanup_dir: Path | None = None
    if os.name == "nt":
        junc_dir = work / "escape_dir"
        made = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(junc_dir), str(outside)],
            capture_output=True, text=True, encoding="utf-8", errors="replace", check=False,
        )
        assert made.returncode == 0, f"mklink /J failed: {made.stderr or made.stdout}"
        cleanup_dir = junc_dir
        escape_candidates.append("escape_dir/escape_secret.txt")
    else:
        symlink_path = work / "escape_link.py"
        symlink_path.symlink_to(outside_file)
        escape_candidates.append("escape_link.py")

    # Real binary .docx (zip package) and raw binary file
    docx_path = work / "report.docx"
    with zipfile.ZipFile(docx_path, "w") as zf:
        zf.writestr("[Content_Types].xml", "<Types/>")
    raw_bin = work / "blob.dat"
    raw_bin.write_bytes(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x01")

    # Directory & deleted/missing file
    (work / "subdir").mkdir()

    # Deny-listed file via real PermissionEngine
    (work / "restricted").mkdir()
    (work / "restricted" / "private.py").write_text("RESTRICTED_VALUE = 999\n", encoding="utf-8")
    engine = PermissionEngine(deny=[parse_rule("Read(restricted/**)")])
    deny_filter = engine.read_deny_filter(CheckScope("default", work))
    assert deny_filter is not None

    # Normal file containing secrets that must be redacted
    normal = work / "src" / "client.py"
    normal.parent.mkdir()
    normal.write_text(
        'API_KEY = "sk-live-secretvalue1234567890"\n'
        'CUSTOM_TOKEN = "my-super-literal-secret-999"\n'
        "def ping() -> str:\n    return 'pong'\n",
        encoding="utf-8",
    )

    candidates = [
        ".env",
        ".env.production",
        ".penna/settings.local.json",
        "server.key",
        "cert.pem",
        "id_rsa",
        "id_ed25519",
        "aws_credentials.json",
        "app_secret.yaml",
        *escape_candidates,
        "report.docx",
        "blob.dat",
        "subdir",
        "deleted_file.py",
        "restricted/private.py",
        "src/client.py",
    ]
    try:
        res = rehydrate_modified_files(
            candidates,
            work,
            budget_tokens=4000,
            max_files=5,
            deny_filter=deny_filter,
            known_secrets=("my-super-literal-secret-999",),
        )
    finally:
        if cleanup_dir is not None and (cleanup_dir.exists() or os.path.isjunction(cleanup_dir)):
            os.rmdir(cleanup_dir)

    assert [f.path for f in res.files] == ["src/client.py"]
    content = res.files[0].content
    assert "def ping() -> str:" in content
    assert "sk-live-secretvalue1234567890" not in content
    assert "my-super-literal-secret-999" not in content
    assert "***" in content
    assert "OUTSIDE_WORKSPACE_SECRET" not in content
    assert "RESTRICTED_VALUE" not in content


# ==================================================================================================
# 6. RUNTIME WIRING: BUDGET SAFETY, OVERFLOW, LLMSUMMARIZER, SIDECAR SWAP & COMPACTION #2
# ==================================================================================================


def test_adaptive_budget_and_overflow_disablement() -> None:
    assert compute_rehydration_budget(window=100_000, summarize_at=80_000, before_msgs=50_000, overflow=True) == 0
    assert compute_rehydration_budget(window=0, summarize_at=80_000, before_msgs=50_000, overflow=False) == 0
    assert compute_rehydration_budget(window=100_000, summarize_at=60_000, before_msgs=20_000, overflow=False) == 3_000
    assert compute_rehydration_budget(window=16_000, summarize_at=12_000, before_msgs=50_000, overflow=False) == 1_200


def test_runtime_llm_summarizer_rehydrates_live_disk_and_overflow_disables(tmp_path: Path) -> None:
    work = tmp_path / "work"
    work.mkdir()
    target = work / "src" / "calc.py"
    target.parent.mkdir()
    target.write_text("def compute(x: int) -> int:\n    return x * 42  # FINAL_DISK_STATE\n", encoding="utf-8")

    # Build a conversation large enough that compaction shrinks it well past COMPACT_MIN_REDUCTION_RATIO
    filler = "diagnostic log line " * 400
    initial_messages: list[dict[str, Any]] = [
        {"role": "user", "content": "Implement compute() in src/calc.py"},
        *_tool_round("c1", "Write", {"file_path": "src/calc.py", "content": "def compute(x): return x + 1"}, result=filler),
        *_tool_round("c2", "Bash", {"command": "pytest"}, result=filler),
        {"role": "assistant", "content": "Finished initial pass. " + filler},
        {"role": "user", "content": "Continue with verification."},
    ]

    async def _run() -> tuple[list[dict[str, Any]], dict[Path, float], list[dict[str, Any]]]:
        with ScriptedModelServer([say("SUMMARY_NORMAL"), say("SUMMARY_OVERFLOW")], context_window=32_000) as server:
            client = _real_client(server, window_tokens=32_000)
            cfg = CompactionConfig.for_window(32_000)
            agent = make_agent(work, client, compaction=cfg, session=Session.create(work, persist=False))
            agent.scope.session.messages = [dict(m) for m in initial_messages]
            mtimes_before = dict(agent.scope.read_mtimes)

            events_normal = [
                e async for e in compact_context(agent, Tokens(), "Continue with verification.", force_reason="manual")
            ]
            assert any(isinstance(e, ev.CompactionDone) and e.tokens_after < e.tokens_before for e in events_normal)
            after_normal = list(agent.scope.session.messages)
            mtimes_after = dict(agent.scope.read_mtimes)
            assert mtimes_after == mtimes_before

            # Now test overflow=True disables rehydration
            agent.scope.session.messages = [dict(m) for m in initial_messages]
            events_overflow = [
                e async for e in compact_context(agent, Tokens(), "Continue with verification.", force_reason="overflow")
            ]
            assert any(isinstance(e, ev.CompactionDone) and e.tokens_after < e.tokens_before for e in events_overflow)
            after_overflow = list(agent.scope.session.messages)
            await client.aclose()
            return after_normal, mtimes_after, after_overflow

    after_normal, _mtimes, after_overflow = asyncio.run(_run())
    normal_header = str(after_normal[0]["content"])
    assert "<rehydrated-files>" in normal_header
    assert "FINAL_DISK_STATE" in normal_header
    assert "src/calc.py" in normal_header

    overflow_header = str(after_overflow[0]["content"])
    assert "<rehydrated-files>" not in overflow_header


def test_runtime_budget_safety_trims_rehydration_before_touching_recent_tail(tmp_path: Path) -> None:
    work = tmp_path / "work"
    work.mkdir()
    # Create 5 medium files (~350 tokens each) so full rehydration (~1750 tokens) would push a moderately sized
    # conversation past COMPACT_MIN_REDUCTION_RATIO unless rehydration trims gracefully first!
    for i in range(1, 6):
        (work / f"f{i}.py").write_text(
            "\n".join(f"VALUE_{i}_{j} = 'payload_segment_{i}_{j}_abcdef'" for j in range(35)) + "\n",
            encoding="utf-8",
        )

    tail_marker = "KEEP_RECENT_TAIL_VERBATIM_" + ("z" * 1200)
    messages: list[dict[str, Any]] = [
        {"role": "user", "content": "update five modules"},
        *_tool_round("c1", "Write", {"file_path": "f1.py"}, result="written " + ("x" * 900)),
        *_tool_round("c2", "Write", {"file_path": "f2.py"}, result="written " + ("x" * 900)),
        *_tool_round("c3", "Write", {"file_path": "f3.py"}, result="written " + ("x" * 900)),
        *_tool_round("c4", "Write", {"file_path": "f4.py"}, result="written " + ("x" * 900)),
        *_tool_round("c5", "Write", {"file_path": "f5.py"}, result="written " + ("x" * 900)),
        {"role": "assistant", "content": "Done updating all five."},
        {"role": "user", "content": tail_marker},
    ]

    async def _run() -> tuple[list[dict[str, Any]], int, int]:
        with ScriptedModelServer([say("SHORT_SUMMARY")], context_window=64_000) as server:
            client = _real_client(server, window_tokens=64_000)
            cfg = CompactionConfig(clear_at=1000, summarize_at=50_000, keep_recent_turns=1)
            agent = make_agent(work, client, compaction=cfg, session=Session.create(work, persist=False))
            agent.scope.session.messages = [dict(m) for m in messages]
            before_tok = estimate_tokens(agent.scope.session.messages)
            events = [e async for e in compact_context(agent, Tokens(), tail_marker, force_reason="manual")]
            done = [e for e in events if isinstance(e, ev.CompactionDone)]
            assert len(done) == 1
            assert done[0].tokens_after < done[0].tokens_before
            after_msgs = list(agent.scope.session.messages)
            after_tok = estimate_tokens(after_msgs)
            await client.aclose()
            return after_msgs, before_tok, after_tok

    after_msgs, before_tok, after_tok = asyncio.run(_run())
    assert after_tok < before_tok
    full_text = "\n".join(str(m.get("content") or "") for m in after_msgs)
    # recent_tail must remain completely intact (not truncated by progressive_hard_truncate!)
    assert tail_marker in full_text


def test_runtime_sidecar_swap_rehydrates_live_disk_and_excludes_tail_mutations(tmp_path: Path) -> None:
    work = tmp_path / "work"
    work.mkdir()
    pre_file = work / "pre_snapshot.py"
    tail_file = work / "tail_mutated.py"
    pre_file.write_text("STATE = 'at_snapshot'\n", encoding="utf-8")
    tail_file.write_text("TAIL = 'v1'\n", encoding="utf-8")

    big_pad = "old tool output " * 350
    messages: list[dict[str, Any]] = [
        {"role": "user", "content": "Refactor pre_snapshot.py and tail_mutated.py"},
        *_tool_round("s1", "Write", {"file_path": "pre_snapshot.py"}, result=big_pad),
        *_tool_round("s2", "Write", {"file_path": "tail_mutated.py"}, result=big_pad),
        {"role": "assistant", "content": "Initial edits done."},
        # Snapshot ends at index 6; messages[6:] is the Kept Tail
        {"role": "user", "content": "Now update tail_mutated.py again."},
        *_tool_round("s3", "Edit", {"file_path": "tail_mutated.py"}, result="updated tail_mutated.py to v2"),
        {"role": "assistant", "content": "Updated tail_mutated.py."},
    ]
    snapshot = 6

    # Mutate pre_snapshot.py on disk AFTER snapshot was taken to prove _swap() reads LIVE disk state!
    pre_file.write_text("STATE = 'live_at_swap_time'\n", encoding="utf-8")
    tail_file.write_text("TAIL = 'v2_in_tail'\n", encoding="utf-8")

    async def _run() -> list[dict[str, Any]]:
        with ScriptedModelServer([], context_window=32_000) as server:
            client = _real_client(server, window_tokens=32_000)
            cfg = CompactionConfig.for_window(32_000, strategy="precompute")
            agent = make_agent(work, client, compaction=cfg, session=Session.create(work, persist=False))
            agent.scope.session.messages = [dict(m) for m in messages]
            view = agent.scope.session.model_messages()

            sidecar = Sidecar(
                snapshot=snapshot,
                prefix_hash=prefix_hash(view, snapshot),
                system_hash=text_hash(agent.system_prompt_without_mode()),
            )
            sidecar.ready(
                "## 1. Primary Request and Intent\nRefactor files\n\n"
                "## 6. All user messages\n<all-user-messages>\n<user-message>\nRefactor pre_snapshot.py and tail_mutated.py\n</user-message>\n</all-user-messages>"
            )
            assert sidecar.state is SidecarState.READY
            agent.sidecar = sidecar

            events = [e async for e in compact_context(agent, Tokens(), "Now update tail_mutated.py again.", force_reason="manual")]
            done = [e for e in events if isinstance(e, ev.CompactionDone) and e.kind == "swap"]
            assert len(done) == 1
            assert done[0].tokens_after < done[0].tokens_before
            swapped = list(agent.scope.session.messages)
            await client.aclose()
            return swapped

    swapped = asyncio.run(_run())
    header_text = str(swapped[0]["content"])
    assert "<rehydrated-files>" in header_text
    assert header_text.index("<rehydrated-files>") < header_text.index(RECOVERY_HEADER_END)
    # pre_snapshot.py must be rehydrated with LIVE disk state at swap time
    assert "live_at_swap_time" in header_text
    assert "at_snapshot" not in header_text
    # tail_mutated.py was modified in tail -> MUST NOT be rehydrated in header (zero causality inversion)
    assert '<rehydrated-file path="tail_mutated.py"' not in header_text

    # Verify Compaction #2 carry_forward on this swapped header NEVER leaks <rehydrated-files> into Section 6
    c2_summary, rebuilt = carry_forward(
        "## 1. Primary Request and Intent\nNext\n\n## 7. Pending Tasks\nNone",
        previous=None,
        budget=4000,
        covered=swapped,
    )
    assert rebuilt is True
    assert "live_at_swap_time" not in c2_summary
    assert "<rehydrated-files>" not in c2_summary
    assert "Now update tail_mutated.py again." in c2_summary


def test_runtime_compaction_round_two_preserves_multiedit_and_never_leaks_rehydrated(tmp_path: Path) -> None:
    work = tmp_path / "work"
    work.mkdir()
    f_c1 = work / "c1_file.py"
    f_c2 = work / "c2_file.py"
    f_c1.write_text("C1_MARKER = 'preserved_across_c2'\n", encoding="utf-8")
    f_c2.write_text("C2_MARKER = 'edited_via_multiedit'\n", encoding="utf-8")

    pad = "verbose log output " * 350
    round1_msgs: list[dict[str, Any]] = [
        {"role": "user", "content": "Round 1 user request"},
        *_tool_round("r1", "Write", {"file_path": "c1_file.py"}, result=pad),
        {"role": "assistant", "content": "Round 1 done. " + pad},
        {"role": "user", "content": "Start round 2"},
    ]

    async def _run() -> list[dict[str, Any]]:
        with ScriptedModelServer([say("SUMMARY_ROUND_1"), say("SUMMARY_ROUND_2")], context_window=32_000) as server:
            client = _real_client(server, window_tokens=32_000)
            cfg = CompactionConfig.for_window(32_000, strategy="precompute")
            agent = make_agent(work, client, compaction=cfg, session=Session.create(work, persist=False))
            agent.scope.session.messages = [dict(m) for m in round1_msgs]

            # Compaction #1 (falls back to LLMSummarizer(nine=True) since no sidecar)
            ev1 = [e async for e in compact_context(agent, Tokens(), "Start round 2", force_reason="manual")]
            assert any(isinstance(e, ev.CompactionDone) and e.tokens_after < e.tokens_before for e in ev1)
            assert "C1_MARKER" in str(agent.scope.session.messages[0]["content"])

            # Add Round 2 turns using MultiEdit on c2_file.py
            agent.scope.session.messages.extend([
                *_tool_round("r2", "MultiEdit", {"file_path": "c2_file.py"}, result=pad),
                {"role": "assistant", "content": "Round 2 done. " + pad},
                {"role": "user", "content": "Finish everything."},
            ])

            # Compaction #2
            ev2 = [e async for e in compact_context(agent, Tokens(), "Finish everything.", force_reason="manual")]
            assert any(isinstance(e, ev.CompactionDone) and e.tokens_after < e.tokens_before for e in ev2)
            final_msgs = list(agent.scope.session.messages)
            await client.aclose()
            return final_msgs

    final_msgs = asyncio.run(_run())
    header = str(final_msgs[0]["content"])
    # Both c2_file.py (MultiEdit) and c1_file.py (carried forward from Compaction #1) are present!
    assert "c2_file.py" in header
    assert "c1_file.py" in header
    assert "C2_MARKER" in header
    assert "C1_MARKER" in header
    # Section 6 <all-user-messages> must NOT contain rehydrated source code!
    start_s6 = header.find("<all-user-messages>")
    end_s6 = header.find("</all-user-messages>")
    assert start_s6 != -1 and end_s6 != -1
    section6 = header[start_s6:end_s6]
    assert "C1_MARKER" not in section6
    assert "C2_MARKER" not in section6
    assert "<rehydrated-files>" not in section6
