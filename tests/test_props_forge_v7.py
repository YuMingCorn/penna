"""Forge v7 property-based tests for post-v0.9.0 commits (`421b3155..HEAD`).

Covers five generalized property groups:
- Group A (`62c2cbbd`, `2e38ee65`): ADR-0012 Slot-Action List (`RowStripState`,
  `render_inline_strip_row`, `OptionPicker`, `SliderPromptPanel`).
- Group B (`766a5414`, `65bbf6e7`): Frozen System Prefix KV-cache invariance across
  POSIX/Windows workdirs, dates, permission modes, skill/deferred-tool permutations,
  and remote SSH Bash tool wording.
- Group C (`196ba15e`, `2e38ee65`): Quote-aware permission & bash lexing, crash-freedom,
  genuinely opaque forms, and non-interactive denial reason preservation.
- Group D (`38504bfc`): Compressed tool schemas validity, required/property integrity,
  and bounded description/payload sizes.
- Group E (`89c4f64d`, `9c83e9b8`, `a1c66f46`): Benchmark grader invariants for
  `normalize_locomo_answer`, `locomo_token_f1`, `_prf`, and `_canonical_db_hash`.
"""

from __future__ import annotations

import asyncio
import json
import math
import string
import tempfile
from pathlib import Path
from types import SimpleNamespace

from hypothesis import HealthCheck, assume, given, settings
from hypothesis import strategies as st

from benchmarks.eval_memory_recall import _prf
from benchmarks.harness_tasks import locomo_token_f1, normalize_locomo_answer
from benchmarks.open_tasks import _canonical_db_hash
from penna.cli.panels.common import cwidth
from penna.cli.panels.widgets import (
    NARROW_STRIP_BADGE,
    ActionButton,
    ConfirmSpec,
    OptionPicker,
    RowStripState,
    SliderPromptPanel,
    enabled_action_ids,
    render_inline_strip_row,
    strip_is_narrow,
)
from penna.cli.slider import preset_slider
from penna.config.modes import MODES
from penna.config.rules import Rule
from penna.context.project import Skill, SkillSource, render_skills
from penna.context.prompt import static_system_blocks, system_reminder
from penna.permission.bash_lex import UnclosedQuote, inspect_heredocs, lex_shell
from penna.permission.bash_policy import bash_segments, is_read_only_bash
from penna.permission.engine import CheckScope, PermissionEngine, deny_ask_match_views
from penna.permission.read_filters import (
    build_local_read_deny_filter,
    build_remote_read_deny_filter,
    compile_read_deny_rules,
    glob_to_regex,
    relative_posix_str,
)
from penna.runtime.core.executor import StreamingToolExecutor, ToolCallState
from penna.task.store import TaskStore
from penna.tools import default_tools
from penna.tools.base import Tool, ToolOutput, ToolRegistry
from penna.tools.bash import bash_tools
from penna.tools.tasks import task_tools
from penna.utils import events as ev
from penna.utils.shell import Shell
from tests.agent_factory import make_agent

_PROPS = settings(
    max_examples=80,
    deadline=None,
    derandomize=True,
    database=None,
    suppress_health_check=[HealthCheck.too_slow],
)

_PROPS_IO = settings(
    max_examples=20,
    deadline=None,
    derandomize=True,
    database=None,
    suppress_health_check=[HealthCheck.too_slow],
)

_SKILL_SOURCES: tuple[SkillSource, ...] = (
    "project",
    "personal",
    "bundled",
    "agents_project",
    "agents_personal",
    "claude_project",
    "claude_personal",
    "gemini_project",
    "gemini_personal",
    "extra",
)

_VALID_JSON_TYPES = frozenset({"string", "integer", "number", "boolean", "array", "object", "null"})


def _frags_text(frags: list[tuple[str, str]]) -> str:
    return "".join(part for _, part in frags)


def _action_buttons_st() -> st.SearchStrategy[list[ActionButton]]:
    btn_id = st.text(alphabet=string.ascii_lowercase + string.digits + "_", min_size=1, max_size=8)
    label = st.text(alphabet=string.ascii_letters + " 刪改檢", min_size=1, max_size=6).filter(lambda s: s.strip() != "")
    return st.lists(
        st.tuples(btn_id, label, st.booleans(), st.booleans(), st.booleans()),
        min_size=1,
        max_size=5,
        unique_by=lambda item: item[0],
    ).map(
        lambda rows: [
            ActionButton(id=bid, label=lbl, enabled=en, primary=pri, warn=warn)
            for bid, lbl, en, pri, warn in rows
        ]
    )


def _expected_default_safe(buttons: list[ActionButton]) -> str | None:
    first_enabled: str | None = None
    for btn in buttons:
        if not btn.enabled:
            continue
        if first_enabled is None:
            first_enabled = btn.id
        if not btn.warn:
            return btn.id
    return first_enabled


def _dpad_event_st() -> st.SearchStrategy[tuple[str, int, bool]]:
    return st.tuples(
        st.sampled_from(["left", "right", "activate", "escape", "move_row", "enter_confirm"]),
        st.integers(min_value=0, max_value=4),
        st.booleans(),
    )


@_PROPS
@given(
    button_rows=st.lists(_action_buttons_st(), min_size=1, max_size=4),
    events=st.lists(_dpad_event_st(), min_size=1, max_size=30),
)
def test_row_strip_state_machine_focus_confirm_and_reset_invariants(
    button_rows: list[list[ActionButton]],
    events: list[tuple[str, int, bool]],
) -> None:
    strip = RowStripState()
    row_idx = 0

    def cur_buttons() -> list[ActionButton]:
        return button_rows[row_idx % len(button_rows)]

    def assert_valid_focus(buttons: list[ActionButton]) -> None:
        enabled = enabled_action_ids(buttons)
        resolved = strip.resolve(buttons)
        if not enabled:
            assert resolved is None
        else:
            assert resolved in enabled
        if strip.confirm is not None:
            assert strip.confirm_focus in ("confirm", "cancel")

    assert_valid_focus(cur_buttons())

    for kind, target_row, narrow in events:
        buttons = cur_buttons()
        if kind == "move_row":
            row_idx = target_row % len(button_rows)
            next_buttons = cur_buttons()
            strip.reset()
            assert strip.action_id is None
            assert strip.expanded is False
            assert strip.confirm is None
            assert strip.confirm_focus == "cancel"
            assert strip.resolve(next_buttons) == _expected_default_safe(next_buttons)
        elif kind == "left":
            before_confirm = strip.confirm_focus
            moved = strip.step(buttons, -1, narrow=narrow)
            if strip.confirm is not None:
                assert moved is True
                assert strip.confirm_focus != before_confirm
        elif kind == "right":
            before_confirm = strip.confirm_focus
            moved = strip.step(buttons, 1, narrow=narrow)
            if strip.confirm is not None:
                assert moved is True
                assert strip.confirm_focus != before_confirm
        elif kind == "enter_confirm":
            enabled = enabled_action_ids(buttons)
            if not enabled:
                continue
            target_id = strip.resolve(buttons) or enabled[0]
            strip.enter_confirm(ConfirmSpec(action_id=target_id, confirm_label="確認刪除", cancel_label="取消"))
            assert strip.confirm_focus == "cancel"
            action, chosen = strip.activate(buttons, narrow=narrow)
            assert action == "confirm_cancel"
            assert chosen == target_id
            assert strip.confirm is None
            assert strip.confirm_focus == "cancel"
        elif kind == "activate":
            was_confirm = strip.confirm
            was_confirm_focus = strip.confirm_focus
            was_narrow_collapsed = narrow and not strip.expanded and strip.confirm is None
            action, chosen = strip.activate(buttons, narrow=narrow)
            if was_confirm is not None:
                assert strip.confirm is None
                assert strip.confirm_focus == "cancel"
                expected = "confirm_ok" if was_confirm_focus == "confirm" else "confirm_cancel"
                assert action == expected
                assert chosen == was_confirm.action_id
            elif was_narrow_collapsed:
                if enabled_action_ids(buttons):
                    assert action == "expand"
                    assert strip.expanded is True
                    assert chosen is None
                    assert strip.action_id in enabled_action_ids(buttons)
                else:
                    assert action == "noop"
                    assert chosen is None
            else:
                enabled = enabled_action_ids(buttons)
                if enabled:
                    assert action == "action"
                    assert chosen in enabled
                else:
                    assert action == "noop"
                    assert chosen is None
        elif kind == "escape":
            if strip.confirm is not None:
                assert strip.escape() is True
                assert strip.confirm is None
                assert strip.confirm_focus == "cancel"
            elif strip.expanded:
                assert strip.escape() is True
                assert strip.expanded is False
                assert strip.action_id is None
            else:
                assert strip.escape() is False
        assert_valid_focus(cur_buttons())


@_PROPS
@given(
    buttons=_action_buttons_st(),
    label=st.text(alphabet=string.ascii_letters + " 檔案說明", min_size=1, max_size=24),
    width=st.integers(min_value=12, max_value=120),
    expanded=st.booleans(),
    confirm_mode=st.booleans(),
)
def test_render_inline_strip_row_preserves_action_identity_and_left_edge_order(
    buttons: list[ActionButton],
    label: str,
    width: int,
    expanded: bool,
    confirm_mode: bool,
) -> None:
    strip = RowStripState(expanded=expanded)
    if confirm_mode:
        strip.enter_confirm(ConfirmSpec(action_id=buttons[0].id, confirm_label="確認", cancel_label="取消"))
    lines = render_inline_strip_row([("", label)], buttons, strip, width, focused=True)
    assert len(lines) >= 1
    rendered_lines = [_frags_text(line) for line in lines]
    for line in rendered_lines:
        assert cwidth(line) <= width

    prefix = "❯ "
    joined = "\n".join(rendered_lines)
    narrow = strip_is_narrow(width, buttons, min_label_width=18, prefix_width=cwidth(prefix))
    if confirm_mode:
        assert strip.confirm_focus == "cancel"
        expected_labels = ["[確認]", "[取消]"]
        if not narrow and cwidth(prefix) + 18 + 1 + sum(cwidth(lbl) for lbl in expected_labels) + 1 <= width:
            assert rendered_lines[0].startswith(prefix + "[確認] [取消]")
        elif cwidth("  ↳ ") + max(cwidth(lbl) for lbl in expected_labels) <= width:
            for lbl in expected_labels:
                assert lbl in joined
    elif not narrow:
        first_token = f"[{buttons[0].label}]"
        assert rendered_lines[0].startswith(prefix + first_token)
        assert rendered_lines[0].index(first_token) < rendered_lines[0].index(f"[{buttons[-1].label}]") + 1
    elif not expanded:
        if cwidth(prefix) + cwidth(NARROW_STRIP_BADGE) < width:
            assert rendered_lines[0].startswith(prefix + NARROW_STRIP_BADGE)
    else:
        for btn in buttons:
            token = f"[{btn.label}]"
            if cwidth("  ↳ ") + cwidth(token) <= width:
                assert token in joined


@_PROPS
@given(
    labels=st.lists(st.text(alphabet=string.ascii_letters, min_size=1, max_size=6), min_size=1, max_size=8),
    start_idx=st.integers(min_value=-5, max_value=12),
    keys=st.lists(st.sampled_from(["left", "right", "up", "down", "a", "enter", "escape", "c-c"]), min_size=1, max_size=25),
)
def test_option_picker_and_slider_prompt_panel_dpad_bounds(
    labels: list[str],
    start_idx: int,
    keys: list[str],
) -> None:
    count = len(labels)
    idx = start_idx
    for key in keys:
        action, nxt = OptionPicker(tuple(labels), idx).step(key)
        assert 0 <= nxt < count
        if key == "left":
            assert action == "move"
            assert nxt == ((idx % count) - 1) % count
        elif key == "right":
            assert action == "move"
            assert nxt == ((idx % count) + 1) % count
        elif key == "enter":
            assert action == "confirm"
        elif key in ("escape", "c-c"):
            assert action == "cancel"
        else:
            assert action == "noop"
        idx = nxt

    spec = preset_slider(tuple((lbl, lbl) for lbl in labels), allow_custom=False)
    panel = SliderPromptPanel(title="Pick", spec=spec, index=start_idx)
    assert 0 <= panel.index < count
    for key in keys:
        if panel.closed:
            break
        prev = panel.index
        panel.handle(key)
        assert 0 <= panel.index < count
        if key == "left":
            assert panel.index == max(0, prev - 1)
        elif key == "right":
            assert panel.index == min(count - 1, prev + 1)
        elif key == "enter":
            assert panel.closed is True
            assert panel.confirmed is True
        elif key in ("escape", "c-c"):
            assert panel.closed is True
            assert panel.confirmed is False


_POSIX_PART = st.text(alphabet=string.ascii_lowercase + string.digits + "_- ", min_size=1, max_size=10).filter(
    lambda s: s.strip() != ""
)


def _abs_workdir_st() -> st.SearchStrategy[Path]:
    posix = st.lists(_POSIX_PART, min_size=2, max_size=4).map(lambda parts: Path("/" + "/".join(parts)))
    win_drive = st.sampled_from(["C", "D", "E"])
    windows = st.tuples(win_drive, st.lists(_POSIX_PART, min_size=2, max_size=4)).map(
        lambda item: Path(f"{item[0]}:\\" + "\\".join(item[1]))
    )
    return st.one_of(posix, windows)


@_PROPS
@given(
    wd_a=_abs_workdir_st(),
    wd_b=_abs_workdir_st(),
    git_a=st.booleans(),
    git_b=st.booleans(),
    lean=st.booleans(),
    remote_target=st.one_of(st.none(), st.just("ssh://dev@example.test:22/srv/app")),
)
def test_static_system_blocks_cross_workdir_byte_identical(
    wd_a: Path,
    wd_b: Path,
    git_a: bool,
    git_b: bool,
    lean: bool,
    remote_target: str | None,
) -> None:
    assume(str(wd_a) != str(wd_b))
    shell = Shell("bash", "bash")
    blocks_a = static_system_blocks(
        wd_a,
        extra="",
        shell=shell,
        language="English",
        lean=lean,
        remote_target=remote_target,
        remote_workdir=str(wd_a) if remote_target else None,
        remote_is_git_repo=git_a,
    )
    blocks_b = static_system_blocks(
        wd_b,
        extra="",
        shell=shell,
        language="English",
        lean=lean,
        remote_target=remote_target,
        remote_workdir=str(wd_b) if remote_target else None,
        remote_is_git_repo=git_b,
    )
    assert [(b.name, b.text) for b in blocks_a] == [(b.name, b.text) for b in blocks_b]
    joined = "\n".join(b.text for b in blocks_a)
    assert str(wd_a) not in joined
    assert str(wd_b) not in joined
    assert ".claude/ unless asked" in joined


@_PROPS
@given(
    wd=_abs_workdir_st(),
    mode_a=st.sampled_from(MODES),
    mode_b=st.sampled_from(MODES),
    year=st.integers(min_value=2024, max_value=2035),
    month=st.integers(min_value=1, max_value=12),
    day=st.integers(min_value=1, max_value=28),
    is_lead=st.booleans(),
    is_git=st.booleans(),
)
def test_static_prefix_excludes_volatile_fields_and_reminder_holds_them(
    wd: Path,
    mode_a: str,
    mode_b: str,
    year: int,
    month: int,
    day: int,
    is_lead: bool,
    is_git: bool,
) -> None:
    date_str = f"{year:04d}-{month:02d}-{day:02d}"
    shell = Shell("powershell", "pwsh")
    blocks_a = static_system_blocks(wd, shell=shell, language="English")
    blocks_b = static_system_blocks(wd, shell=shell, language="English")
    assert blocks_a == blocks_b
    joined = "\n".join(b.text for b in blocks_a)
    assert f"Current date: {date_str}" not in joined
    assert f"Permission mode: {mode_a}" not in joined
    assert f"Permission mode: {mode_b}" not in joined

    rem_a = system_reminder(mode_a, today=date_str, is_lead=is_lead, workdir=wd, is_git_repo=is_git)
    rem_b = system_reminder(mode_b, today=date_str, is_lead=is_lead, workdir=wd, is_git_repo=is_git)
    assert rem_a.startswith("<system-reminder>") and rem_a.endswith("</system-reminder>")
    assert f"Current date: {date_str}" in rem_a
    assert f"Permission mode: {mode_a}" in rem_a
    assert f"Working directory: {wd}" in rem_a
    assert f"Is git repo: {is_git}" in rem_a
    assert f"Permission mode: {mode_b}" in rem_b
    if mode_a != mode_b:
        assert rem_a != rem_b


@_PROPS
@given(
    skills_data=st.lists(
        st.tuples(
            st.text(alphabet=string.ascii_lowercase + "_-", min_size=1, max_size=12),
            st.text(alphabet=string.ascii_letters + " 0123456789", min_size=1, max_size=30),
            st.sampled_from(_SKILL_SOURCES),
        ),
        min_size=1,
        max_size=12,
        unique_by=lambda row: row[0].casefold(),
    ),
    perm_seed=st.randoms(),
    tool_names=st.lists(
        st.text(alphabet=string.ascii_letters + "_", min_size=1, max_size=12),
        min_size=1,
        max_size=12,
        unique_by=lambda name: name.casefold(),
    ),
    activate_flags=st.lists(st.booleans(), min_size=1, max_size=12),
)
def test_render_skills_and_deferred_catalog_permutation_invariant(
    skills_data: list[tuple[str, str, SkillSource]],
    perm_seed: object,
    tool_names: list[str],
    activate_flags: list[bool],
) -> None:
    import random

    rng = perm_seed if isinstance(perm_seed, random.Random) else random.Random(0)
    skills = [
        Skill(name=name, description=desc, path=Path(f"/skills/{name}/SKILL.md"), source=src)
        for name, desc, src in skills_data
    ]
    shuffled_skills = list(skills)
    rng.shuffle(shuffled_skills)
    dict_a = {s.name: s for s in skills}
    dict_b = {s.name: s for s in shuffled_skills}
    assert render_skills(dict_a, max_chars=2000) == render_skills(dict_b, max_chars=2000)

    async def noop_run(_args: dict[str, object], _ctx: object) -> ToolOutput:
        return ToolOutput("")

    tools = [
        Tool(name=nm, description=f"desc {nm}", parameters={"type": "object", "properties": {}}, run=noop_run, defer=True)
        for nm in tool_names
    ]
    shuffled_tools = list(tools)
    rng.shuffle(shuffled_tools)
    reg_a = ToolRegistry()
    reg_a.add(*tools)
    reg_b = ToolRegistry()
    reg_b.add(*shuffled_tools)
    before = reg_a.render_deferred_catalog()
    assert before == reg_b.render_deferred_catalog()
    for tool, flag in zip(tools, activate_flags, strict=False):
        if flag:
            reg_b.activate(tool.name)
    assert reg_b.render_deferred_catalog() == before


@_PROPS
@given(shell_label=st.text(alphabet=string.ascii_lowercase + "/_-", min_size=1, max_size=16))
def test_remote_bash_tool_description_preserves_ssh_wording(shell_label: str) -> None:
    bash = next(t for t in bash_tools(is_remote=True, shell_label=shell_label) if t.name == "Bash")
    assert "remote SSH workspace" in bash.description
    assert shell_label in bash.description


_OPAQUE_TOKENS = st.sampled_from(["eval", "exec", "sudo", ";", "|", "$(ls)", "$(whoami)", "`id`", "&&", "||"])


@_PROPS
@given(
    cmd_head=st.sampled_from(["echo", "printf", "grep", "python3_c"]),
    tokens=st.lists(_OPAQUE_TOKENS, min_size=1, max_size=6),
    extra_text=st.text(alphabet=string.ascii_letters + string.digits + " _-=", min_size=0, max_size=12),
)
def test_single_quoted_opaque_tokens_never_trigger_false_opaque_or_crash(
    cmd_head: str,
    tokens: list[str],
    extra_text: str,
) -> None:
    payload = " ".join([*tokens, extra_text]).strip()
    cmd = f"""python3 -c 'print("{payload}")'""" if cmd_head == "python3_c" else f"{cmd_head} '{payload}'"
    fragments: list[str] = []
    lex_shell(cmd, 0, fragments, False, is_unsafe_header=lambda _: False)
    assert len(fragments) == 1
    inspect_heredocs(cmd, is_unsafe_header=lambda _: False)

    views = deny_ask_match_views(cmd)
    assert views.opaque is False

    bash = default_tools().get("Bash")
    engine = PermissionEngine()
    scope = CheckScope(mode="bypassPermissions", workdir=Path("."))
    decision = engine.check(scope, bash, {"command": cmd})
    if "sudo" not in payload:
        assert decision.verdict == "allow"
    else:
        assert decision.verdict == "deny"
        assert decision.reason.strip() != ""


@_PROPS
@given(
    cmd=st.text(
        alphabet=string.ascii_letters + string.digits + " '\"\\;|&$()`{}<>\n\r#-",
        min_size=0,
        max_size=80,
    )
)
def test_bash_lex_and_policy_crash_freedom_on_arbitrary_commands(cmd: str) -> None:
    fragments: list[str] = []
    try:
        lex_shell(cmd, 0, fragments, False, is_unsafe_header=lambda _: False)
    except (UnclosedQuote, RecursionError):
        pass
    inspect_heredocs(cmd, is_unsafe_header=lambda _: False)
    views = deny_ask_match_views(cmd)
    assert isinstance(views.opaque, bool)
    assert isinstance(views.strings, tuple)
    segs = bash_segments(cmd)
    assert isinstance(segs, tuple)
    ro = is_read_only_bash(cmd)
    assert isinstance(ro, bool)

    bash = default_tools().get("Bash")
    decision = PermissionEngine().check(CheckScope(mode="default", workdir=Path(".")), bash, {"command": cmd})
    assert decision.verdict in ("allow", "ask", "deny")
    if decision.verdict in ("ask", "deny"):
        assert decision.reason.strip() != ""


@_PROPS
@given(
    inner=st.text(alphabet=string.ascii_lowercase + " 0123456789", min_size=1, max_size=16).filter(
        lambda s: s.strip() != ""
    ),
    form=st.sampled_from(["bash_c", "eval", "xargs", "subst_eval", "unclosed_dq"]),
)
def test_genuinely_opaque_shell_forms_stay_opaque_and_ask_under_bypass(inner: str, form: str) -> None:
    if form == "bash_c":
        cmd = f'bash -c "echo {inner}"'
    elif form == "eval":
        cmd = f'eval "echo {inner}"'
    elif form == "xargs":
        cmd = f"echo {inner} | xargs echo"
    elif form == "subst_eval":
        cmd = f'echo "$(eval {inner})"'
    else:
        cmd = f'python3 -c "print({inner})'

    views = deny_ask_match_views(cmd)
    assert views.opaque is True
    bash = default_tools().get("Bash")
    decision = PermissionEngine().check(CheckScope(mode="bypassPermissions", workdir=Path(".")), bash, {"command": cmd})
    assert decision.verdict == "ask"
    assert decision.reason.strip() != ""


@_PROPS_IO
@given(
    inner=st.text(alphabet=string.ascii_lowercase + " 0123456789", min_size=1, max_size=12).filter(
        lambda s: s.strip() != ""
    ),
    form=st.sampled_from(["bash_c", "eval", "unclosed_dq"]),
)
def test_non_interactive_denial_preserves_underlying_ask_reason(inner: str, form: str) -> None:
    if form == "bash_c":
        cmd = f'timeout 10 bash -c "echo {inner}"'
    elif form == "eval":
        cmd = f'eval "echo {inner}"'
    else:
        cmd = f'python3 -c "print({inner})'

    bash = default_tools().get("Bash")
    engine_check = PermissionEngine().check(
        CheckScope(mode="bypassPermissions", workdir=Path(".")),
        bash,
        {"command": cmd},
    )
    assert engine_check.verdict == "ask"
    assert engine_check.reason.strip() != ""

    with tempfile.TemporaryDirectory() as tmp:
        agent = make_agent(Path(tmp), SimpleNamespace(), tools=[bash], mode="bypassPermissions")
        executor = StreamingToolExecutor(agent.scope.tools, agent, agent.services.hooks, can_use_tool=None)
        call = ToolCallState(id="tc_opaque", name="Bash", raw_args=json.dumps({"command": cmd}), index=0)

        async def run() -> list[ev.Event]:
            return [item async for item in executor.finish([call])]

        events = asyncio.run(run())
        decisions = [e for e in events if isinstance(e, ev.PermissionDecision)]
        assert len(decisions) == 1
        decision = decisions[0]
        assert decision.verdict == "deny"
        assert decision.source == "non_interactive"
        assert "非互動模式，無法向使用者確認" in decision.reason
        assert engine_check.reason in decision.reason
        assert call.error is not None
        assert engine_check.reason in call.error


@_PROPS
@given(
    base_parts=st.lists(
        st.text(alphabet=string.ascii_lowercase + string.digits + "_-", min_size=1, max_size=8),
        min_size=1,
        max_size=3,
    ),
    rel_parts=st.lists(
        st.text(alphabet=string.ascii_lowercase + string.digits + "_-.", min_size=1, max_size=8).filter(
            lambda s: s not in (".", "..")
        ),
        min_size=1,
        max_size=3,
    ),
)
def test_read_filters_glob_and_deny_all_invariants(
    base_parts: list[str],
    rel_parts: list[str],
) -> None:
    base = "/" + "/".join(base_parts)
    rel = "/".join(rel_parts)
    target = f"{base}/{rel}"
    assert relative_posix_str(target, base) == rel
    assert relative_posix_str(base, base) == "."

    leaf = rel_parts[-1]
    assert glob_to_regex(f"**/{leaf}", case_insensitive=False).match(rel) is not None
    assert glob_to_regex(rel, case_insensitive=False).match(rel) is not None

    compiled_all = compile_read_deny_rules(
        [Rule("Read", None)],
        case_insensitive=False,
        has_home=True,
        allow_drive_prefix=False,
    )
    assert compiled_all.deny_all is True
    remote_deny = build_remote_read_deny_filter([Rule("Read", None)], base, "/home/user")
    assert remote_deny is not None and remote_deny(target) is True
    local_deny = build_local_read_deny_filter([Rule("Read", None)], Path("."))
    assert local_deny is not None and local_deny(Path("README.md")) is True

    pat_deny = build_remote_read_deny_filter([Rule("Read", leaf)], base, None)
    assert pat_deny is not None and pat_deny(target) is True
    assert pat_deny("bad\x00path") is True


def _assert_valid_property_schema(schema: object, path: str) -> None:
    assert isinstance(schema, dict), f"{path}: schema must be dict"
    if "type" in schema:
        t = schema["type"]
        if isinstance(t, str):
            assert t in _VALID_JSON_TYPES, f"{path}: invalid type {t!r}"
        elif isinstance(t, list):
            assert t and all(isinstance(x, str) and x in _VALID_JSON_TYPES for x in t), f"{path}: invalid type list"
        else:
            raise AssertionError(f"{path}: bad type value {t!r}")
        if t == "array" and "items" in schema:
            _assert_valid_property_schema(schema["items"], f"{path}.items")
        if t == "object" and "properties" in schema:
            props = schema["properties"]
            assert isinstance(props, dict)
            req = schema.get("required", [])
            assert isinstance(req, list)
            assert len(req) == len(set(req)), f"{path}: duplicate required keys"
            assert set(req).issubset(props.keys()), f"{path}: required not in properties"
            for k, v in props.items():
                _assert_valid_property_schema(v, f"{path}.{k}")
    else:
        combo_keys = [k for k in ("anyOf", "oneOf", "allOf") if k in schema]
        assert combo_keys, f"{path}: missing type or combinator"
        for ck in combo_keys:
            branches = schema[ck]
            assert isinstance(branches, list) and len(branches) >= 1, f"{path}.{ck}: empty combinator"
            for idx, branch in enumerate(branches):
                _assert_valid_property_schema(branch, f"{path}.{ck}[{idx}]")
    if "enum" in schema:
        assert isinstance(schema["enum"], list) and len(schema["enum"]) >= 1, f"{path}: empty enum"


def test_all_registered_tool_schemas_valid_and_bounded() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        reg_local = default_tools(is_remote=False)
        reg_local.add(*task_tools(TaskStore(Path(tmp) / "tasks")))
        reg_remote = default_tools(is_remote=True, remote_shell_label="bash")

        for label, schemas in (
            ("local_all", reg_local.schemas(include_deferred=True)),
            ("remote_all", reg_remote.schemas(include_deferred=True)),
        ):
            assert schemas, f"{label}: empty schemas"
            for entry in schemas:
                assert entry.get("type") == "function"
                fn = entry["function"]
                name = fn["name"]
                desc = fn["description"]
                params = fn["parameters"]
                assert isinstance(name, str) and name.strip() != ""
                assert isinstance(desc, str) and 1 <= len(desc) <= 600, f"{label}.{name}: desc len {len(desc)}"
                assert isinstance(params, dict) and params.get("type") == "object"
                props = params.get("properties", {})
                assert isinstance(props, dict)
                req = params.get("required", [])
                assert isinstance(req, list)
                assert len(req) == len(set(req)), f"{label}.{name}: duplicate required keys"
                assert set(req).issubset(props.keys()), f"{label}.{name}: required not in properties"
                for prop_name, prop_schema in props.items():
                    _assert_valid_property_schema(prop_schema, f"{label}.{name}.{prop_name}")

        default_reg = default_tools()
        active_schemas = default_reg.schemas(include_deferred=False)
        active_names = {s["function"]["name"] for s in active_schemas}
        assert "ToolSearch" not in active_names
        assert default_reg.render_deferred_catalog() == ""
        core_payload = json.dumps(active_schemas, ensure_ascii=False)
        assert len(core_payload) <= 13_000


@_PROPS
@given(text=st.text(alphabet=string.printable + "中文éàü", min_size=0, max_size=80))
def test_normalize_locomo_answer_idempotent_and_clean(text: str) -> None:
    norm = normalize_locomo_answer(text)
    assert normalize_locomo_answer(norm) == norm
    assert norm == norm.lower()
    assert norm == norm.strip()
    assert "  " not in norm
    for ch in string.punctuation:
        assert ch not in norm


_LOCOMO_VOCAB = st.sampled_from(["cat", "dog", "alpha", "beta", "2026", "red", "blue", "a", "the", "an", "foo", "bar"])


def _locomo_phrase_st() -> st.SearchStrategy[str]:
    tokens = st.lists(_LOCOMO_VOCAB, min_size=0, max_size=8)
    punct = st.sampled_from(["", ",", ".", "!", "?", "  "])
    return st.tuples(tokens, st.lists(punct, min_size=0, max_size=8)).map(
        lambda pair: " ".join(
            f"{tok}{pair[1][i] if i < len(pair[1]) else ''}" for i, tok in enumerate(pair[0])
        )
    )


@_PROPS
@given(
    a=st.one_of(
        _locomo_phrase_st(),
        st.text(alphabet=string.ascii_letters + string.digits + " ,.!?", min_size=0, max_size=40),
    ),
    b=st.one_of(
        _locomo_phrase_st(),
        st.text(alphabet=string.ascii_letters + string.digits + " ,.!?", min_size=0, max_size=40),
    ),
)
def test_locomo_token_f1_symmetry_bounds_and_identity(a: str, b: str) -> None:
    fab = locomo_token_f1(a, b)
    fba = locomo_token_f1(b, a)
    assert math.isclose(fab, fba, rel_tol=0.0, abs_tol=1e-12)
    assert 0.0 <= fab <= 1.0
    assert locomo_token_f1(a, a) == 1.0
    if normalize_locomo_answer(a):
        assert locomo_token_f1(a, "") == 0.0


@_PROPS
@given(
    tp=st.integers(min_value=0, max_value=500),
    fp=st.integers(min_value=0, max_value=500),
    fn=st.integers(min_value=0, max_value=500),
    delta=st.integers(min_value=1, max_value=50),
)
def test_prf_bounds_harmonic_mean_and_monotonicity(tp: int, fp: int, fn: int, delta: int) -> None:
    p, r, f1 = _prf(tp, fp, fn)
    assert 0.0 <= p <= 1.0
    assert 0.0 <= r <= 1.0
    assert 0.0 <= f1 <= 1.0
    if p + r > 0.0:
        assert math.isclose(f1, 2.0 * p * r / (p + r), rel_tol=0.0, abs_tol=1e-12)
    else:
        assert f1 == 0.0
    assert (f1 == 1.0) == (fp == 0 and fn == 0)

    p2, r2, _ = _prf(tp + delta, fp, fn)
    assert p2 >= p - 1e-12
    assert r2 >= r - 1e-12


_JSON_SCALAR = st.one_of(
    st.none(),
    st.booleans(),
    st.integers(min_value=-10_000, max_value=10_000),
    st.text(alphabet=string.ascii_letters + string.digits + " 中文", min_size=0, max_size=12),
)
_JSON_OBJ = st.recursive(
    _JSON_SCALAR,
    lambda children: st.one_of(
        st.lists(children, max_size=4),
        st.dictionaries(st.text(alphabet=string.ascii_lowercase, min_size=1, max_size=6), children, max_size=5),
    ),
    max_leaves=16,
)


def _permute_dicts(value: object, rng: object) -> object:
    import random

    assert isinstance(rng, random.Random)
    if isinstance(value, dict):
        keys = list(value.keys())
        rng.shuffle(keys)
        return {k: _permute_dicts(value[k], rng) for k in keys}
    if isinstance(value, list):
        return [_permute_dicts(item, rng) for item in value]
    return value


@_PROPS
@given(
    payload=st.dictionaries(
        st.text(alphabet=string.ascii_lowercase, min_size=1, max_size=6),
        _JSON_OBJ,
        min_size=1,
        max_size=6,
    ),
    rng=st.randoms(),
)
def test_canonical_db_hash_nested_dict_order_independence_and_sensitivity(
    payload: dict[str, object],
    rng: object,
) -> None:
    digest_a = _canonical_db_hash(payload)
    assert len(digest_a) == 64
    int(digest_a, 16)

    permuted = _permute_dicts(payload, rng)
    assert isinstance(permuted, dict)
    assert _canonical_db_hash(permuted) == digest_a

    mutated = dict(payload)
    mutated["__sentinel__"] = "changed"
    assert _canonical_db_hash(mutated) != digest_a
