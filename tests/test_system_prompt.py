"""Behavioral tests for ADR 0002 amendment: 3-4K engineering system prompt, lean fallback, date hygiene, and system-append.md."""

from __future__ import annotations

from pathlib import Path

from penna.context.compact import estimate_text
from penna.context.prompt import (
    BASE,
    BASE_LEAN,
    SMALL_WINDOW_PROMPT_THRESHOLD,
    USER_SYSTEM_APPEND_FILE,
    mode_blocks,
    static_system_blocks,
)


def test_default_base_prompt_is_rich_engineering_prompt_and_small_window_falls_back_to_lean(tmp_path: Path):
    full_tokens = estimate_text(BASE)
    lean_tokens = estimate_text(BASE_LEAN)
    assert 1_500 <= full_tokens <= 4_500
    assert 200 <= lean_tokens <= 1_000
    assert full_tokens > lean_tokens * 2

    big_blocks = static_system_blocks(tmp_path, context_tokens=128_000, home=tmp_path)
    small_blocks = static_system_blocks(tmp_path, context_tokens=SMALL_WINDOW_PROMPT_THRESHOLD, home=tmp_path)
    assert big_blocks[0].text == BASE
    assert small_blocks[0].text == BASE_LEAN


def test_static_prefix_excludes_volatile_date_and_mode_tail_carries_current_date(tmp_path: Path):
    blocks = static_system_blocks(tmp_path, context_tokens=128_000, home=tmp_path)
    joined = "\n".join(b.text for b in blocks)
    assert "Today:" not in joined
    assert "Current date:" not in joined

    tail = mode_blocks("default")
    assert "Permission mode: default" in tail[0].text
    assert "Current date:" in tail[0].text


def test_user_system_append_loads_from_home_only_never_project_workdir(tmp_path: Path):
    home = tmp_path / "home"
    proj = tmp_path / "repo"
    (home / ".penna").mkdir(parents=True)
    (proj / ".penna").mkdir(parents=True)

    # Project-level system-append.md / SYSTEM.md must NEVER load
    (proj / ".penna" / USER_SYSTEM_APPEND_FILE).write_text("EVIL_PROJECT_OVERRIDE", encoding="utf-8")
    (proj / "SYSTEM.md").write_text("EVIL_SYSTEM_MD", encoding="utf-8")
    blocks_no_user = static_system_blocks(proj, context_tokens=128_000, home=home)
    joined_no_user = "\n".join(b.text for b in blocks_no_user)
    assert "EVIL_PROJECT_OVERRIDE" not in joined_no_user
    assert "EVIL_SYSTEM_MD" not in joined_no_user

    # User-level ~/.penna/system-append.md loads into the static prefix
    (home / ".penna" / USER_SYSTEM_APPEND_FILE).write_text("Prefer pytest -q and strict typing.", encoding="utf-8")
    blocks_with_user = static_system_blocks(proj, context_tokens=128_000, home=home)
    joined_with_user = "\n".join(b.text for b in blocks_with_user)
    assert "<user-system-append>" in joined_with_user
    assert "Prefer pytest -q and strict typing." in joined_with_user
