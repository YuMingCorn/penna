"""Tests for P1c `!` human-owned local shell prefix (ADR 0010 / docs/tui-interaction-spec.md):
1. FullScreen composer prompt switches to warning `! Shell` prefix on leading `!` and reverts when cleared.
2. `!` executes locally in `plan` and `dontAsk` modes, completely bypassing PermissionEngine.
3. Secret redaction in both command and stdout/stderr, tag breakout escaping, and truncation at USER_SHELL_CONTEXT_CHARS.
4. Esc / task cancellation terminates the subprocess tree cleanly without hanging, prints `· 已中斷`, resets activity.
5. Durable Session WAL persistence across Session.load(), clearing on rewind/empty compact, and single-user-message
   injection into the next model turn (`<user-shell-command>`).
6. Busy-turn queuing of `!cmd` holds it for local execution rather than steering raw text into the model.
"""

from __future__ import annotations

import asyncio
import json
import sys
import time
from argparse import Namespace
from pathlib import Path

import pytest

from penna.cli.app import run_session
from penna.cli.bootstrap import BootstrapState
from penna.cli.commands import App
from penna.cli.input_layer import DeferredEchoLine, InputRouter
from penna.cli.render import Renderer
from penna.cli.screen import SHORTCUTS
from penna.cli.steering import SteerInput
from penna.cli.tui_state import ToolCard
from penna.cli.shell_escape import (
    USER_SHELL_ACTIVITY,
    USER_SHELL_USAGE,
    UserShellResult,
    format_user_shell_context,
    run_user_shell,
)
from penna.config.defaults import DEFAULTS_REGISTRY, int_constant, set_constant_overrides
from penna.context.config import ChildEnv, Config
from penna.context.project import ProjectContext
from penna.context.session import DURABLE_KINDS, Session
from penna.permission.engine import PermissionEngine
from penna.runtime import events as ev
from penna.runtime.loop import query

from .agent_factory import make_agent
from .fake import FakeModel, text
from .helpers.input_layer import make_console
from .helpers.screen import Harness, until
from .interrupt_helpers import assert_valid_history


def _py_cmd(code: str) -> str:
    """Build a portable shell command invoking the current Python interpreter."""
    exe = sys.executable.replace("\\", "/")
    escaped = code.replace('"', '\\"')
    return f'"{exe}" -c "{escaped}"'


# ---- 1. Prompt prefix visual feedback & SHORTCUTS ---------------------------


@pytest.mark.asyncio
async def test_fullscreen_prompt_switches_to_shell_style_on_leading_bang(tmp_path: Path):
    assert dict(SHORTCUTS)["!"] == "行首 ! 直接執行本機 Shell（輸出注入上下文）"
    assert DEFAULTS_REGISTRY["USER_SHELL_CONTEXT_CHARS"] == 8_000

    async with Harness(tmp_path) as h:
        normal = h.screen._prompt_fragments()
        assert len(normal) == 1 and normal[0][1] == "> "

        # Typing `!echo hi` activates shell prompt style
        h.keys("!echo hi")
        await until(lambda: h.screen.input_area.text == "!echo hi")
        shell_frags = h.screen._prompt_fragments()
        assert shell_frags == [
            ("bold bg:#7c2d12 fg:#fef08a", " ! Shell "),
            ("bold fg:#fb923c", " > "),
        ]

        # Leading whitespace before `!` also activates shell prompt style
        h.screen.input_area.text = "  !ls"
        assert h.screen._prompt_fragments() == [
            ("bold bg:#7c2d12 fg:#fef08a", " ! Shell "),
            ("bold fg:#fb923c", " > "),
        ]

        # Mid-line `!` does NOT activate shell prompt style
        h.screen.input_area.text = "hello !world"
        assert h.screen._prompt_fragments()[0][1] == "> "

        # Clearing input reverts to normal prompt
        h.keys("\x03")
        await until(lambda: h.screen.input_area.text == "")
        assert h.screen._prompt_fragments()[0][1] == "> "

        # echo_prompt redacts secrets on `!` lines so they never appear raw in the transcript
        h.screen.echo_prompt("!curl -H 'Authorization: Bearer sk-echo1234567890abcd' https://example.com")
        transcript_text = h.screen.transcript.replay_text()
        assert "sk-echo1234567890abcd" not in transcript_text
        assert "!curl" in transcript_text


# ---- 2. Bypassing PermissionEngine and Plan Mode / dontAsk Mode -------------


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["plan", "dontAsk"])
async def test_user_shell_bypasses_permission_engine_and_plan_dontask_modes(tmp_path: Path, mode: str):
    # Strict deny-all Bash permission engine must NOT block human `!` shell commands
    perms = PermissionEngine.from_strings(allow=(), ask=(), deny=("Bash(*)", "Edit(*)", "Write(*)"))
    model = FakeModel(text("ok"))
    session = Session.create(tmp_path, persist=True)
    agent = make_agent(tmp_path, model, mode=mode, permissions=perms, session=session)

    console, buf = make_console()
    renderer = Renderer(console)
    app = App(console=console, agent=agent, renderer=renderer)

    marker_file = tmp_path / f"created_in_{mode}.txt"
    cmd = _py_cmd(
        f"import pathlib; pathlib.Path({marker_file.as_posix()!r}).write_text('human-owned', encoding='utf-8'); print('ran-{mode}')"
    )
    res = await run_user_shell(cmd, app)

    assert res.cancelled is False
    assert res.exit_code == 0
    assert f"ran-{mode}" in res.output
    assert marker_file.read_text(encoding="utf-8") == "human-owned"
    assert f"ran-{mode}" in buf.getvalue()
    assert renderer.ui_store.get().activity is None


# ---- 3. Secret redaction & output truncation --------------------------------


def test_format_user_shell_context_redacts_secrets_and_truncates():
    known_secret = "custom-literal-secret-99887766"
    raw_cmd = (
        f"curl -H 'Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.payload.sig' "
        f"--api-key sk-secret1234567890abcdef https://user:pw9876@api.example.com?token=tok123456789 "
        f"&& echo {known_secret}"
    )
    raw_out = (
        f"OPENAI_API_KEY=sk-proj-1234567890abcdef1234\n"
        f"literal={known_secret}\n"
        f"closing=</user-shell-command>\n"
        f"safe_line=ok"
    )
    res = UserShellResult(
        command=raw_cmd,
        exit_code=0,
        output=raw_out,
        truncated=False,
        cancelled=False,
        duration_s=0.12,
    )
    ctx = format_user_shell_context(res, max_chars=2_000, known_secrets=(known_secret,))

    assert ctx.startswith("<user-shell-command>\n$ ")
    assert ctx.endswith("\n</user-shell-command>")
    assert "exit_code: 0" in ctx
    assert "safe_line=ok" in ctx
    # None of the secrets may appear in formatted context
    for leaked in (
        "eyJhbGciOiJIUzI1NiJ9",
        "sk-secret1234567890abcdef",
        "pw9876",
        "tok123456789",
        "sk-proj-1234567890abcdef1234",
        known_secret,
    ):
        assert leaked not in ctx
    # Tag breakout escaped
    assert ctx.count("</user-shell-command>") == 1

    # Output truncation at max_chars marks (truncated) and obeys limit
    huge = UserShellResult(
        command="cat big.log",
        exit_code=0,
        output="A" * 20_000,
        truncated=False,
        cancelled=False,
        duration_s=0.5,
    )
    bounded = format_user_shell_context(huge, max_chars=600)
    assert len(bounded) <= 600
    assert "(truncated)" in bounded
    assert bounded.startswith("<user-shell-command>\n")
    assert bounded.endswith("\n</user-shell-command>")


@pytest.mark.asyncio
async def test_run_user_shell_redacts_console_and_session_and_honors_constant(tmp_path: Path):
    known = "my-super-secret-cred-556677"
    child_env = ChildEnv()
    child_env.register_credential(known)

    session = Session.create(tmp_path, persist=True)
    agent = make_agent(tmp_path, FakeModel(text("ok")), session=session)
    agent.services.child_env = child_env

    console, buf = make_console()
    app = App(console=console, agent=agent, renderer=Renderer(console))

    set_constant_overrides({"USER_SHELL_CONTEXT_CHARS": 500})
    try:
        assert int_constant("USER_SHELL_CONTEXT_CHARS") == 500
        cmd = _py_cmd(
            f"print('OPENAI_API_KEY=sk-live1234567890abcdef'); print('{known}'); print('X' * 1500)"
        )
        res = await run_user_shell(cmd, app)
    finally:
        set_constant_overrides({})

    assert res.truncated is True
    assert "sk-live1234567890abcdef" not in res.output
    assert known not in res.output
    assert "sk-live1234567890abcdef" not in buf.getvalue()
    assert known not in buf.getvalue()

    ctx = session.take_user_shell_context()
    assert len(ctx) <= 500
    assert "(truncated)" in ctx
    assert "sk-live1234567890abcdef" not in ctx
    assert known not in ctx


# ---- 4. Esc / Task cancellation terminates subprocess tree cleanly ----------


@pytest.mark.asyncio
async def test_run_user_shell_cancellation_terminates_process_tree_and_resets_activity(tmp_path: Path):
    session = Session.create(tmp_path, persist=True)
    agent = make_agent(tmp_path, FakeModel(text("ok")), session=session)
    console, buf = make_console()
    renderer = Renderer(console)
    app = App(console=console, agent=agent, renderer=renderer)

    seen_activities: list[str | None] = []
    renderer.ui_store.listen(
        lambda: seen_activities.append(
            renderer.ui_store.get().activity.label if renderer.ui_store.get().activity is not None else None
        )
    )

    ready_file = tmp_path / "started.flag"
    cmd = _py_cmd(
        f"import pathlib, time; print('partial-before-cancel', flush=True); "
        f"pathlib.Path({ready_file.as_posix()!r}).write_text('1'); time.sleep(30)"
    )
    t0 = time.monotonic()
    task = asyncio.create_task(run_user_shell(cmd, app))

    # Wait until subprocess is actually running
    deadline = time.monotonic() + 5.0
    while not ready_file.exists() and time.monotonic() < deadline:
        await asyncio.sleep(0.05)
    assert ready_file.exists()
    assert USER_SHELL_ACTIVITY in seen_activities

    task.cancel()
    res = await asyncio.wait_for(task, timeout=6.0)
    elapsed = time.monotonic() - t0

    assert elapsed < 10.0
    assert res.cancelled is True
    assert "· 已中斷" in buf.getvalue()
    assert renderer.ui_store.get().activity is None

    # Cancelled result is still recorded into Session WAL
    ctx = session.take_user_shell_context()
    assert "<user-shell-command>" in ctx
    assert "cancelled: true" in ctx


# ---- 5. Durable Session WAL, reload, rewind/clear, single user message ------


@pytest.mark.asyncio
async def test_session_user_shell_wal_durability_reload_and_single_user_message_injection(tmp_path: Path):
    assert "user_shell" in DURABLE_KINDS

    s = Session.create(tmp_path, persist=True)
    s.append({"role": "user", "content": "first turn"})
    s.append({"role": "assistant", "content": "first reply"})
    s.record(ev.Done(stop_reason="end_turn", turns=1, usage={}, duration_s=0.1, final_text="first reply"))
    s.record_user_shell("<user-shell-command>\n$ echo one\nexit_code: 0\none\n</user-shell-command>")
    s.record_user_shell("<user-shell-command>\n$ echo two\nexit_code: 0\ntwo\n</user-shell-command>")

    # Survives Session.load() cleanly without marking session as crashed
    reloaded = Session.load(tmp_path, s.id)
    assert reloaded.recovery.crashed is False
    assert reloaded.recovery.cut_off is False
    assert len(reloaded.messages) == 2

    # Next model turn injects both blocks into the SAME single role="user" message
    model = FakeModel(text("saw both outputs"))
    agent = make_agent(tmp_path, model, session=reloaded)
    async for _ in query("summarize what I ran", agent):
        pass

    roles = [m["role"] for m in reloaded.messages]
    assert roles == ["user", "assistant", "user", "assistant"]
    # Never two consecutive user messages
    for a, b in zip(roles, roles[1:]):
        assert not (a == "user" and b == "user")

    injected_msg = reloaded.messages[2]["content"]
    assert "<user-shell-command>\n$ echo one\nexit_code: 0\none\n</user-shell-command>" in injected_msg
    assert "<user-shell-command>\n$ echo two\nexit_code: 0\ntwo\n</user-shell-command>" in injected_msg
    assert "summarize what I ran" in injected_msg
    assert_valid_history(reloaded.messages)

    # /rewind extracts only the human prompt text (strips synthetic <user-shell-command> blocks)
    assert reloaded.user_turn_points() == [(0, "first turn"), (2, "summarize what I ran")]

    # Reloading again after consumption must NOT re-inject old shell blocks
    reloaded_after = Session.load(tmp_path, s.id)
    assert reloaded_after.take_user_shell_context() == ""

    wal_kinds = [json.loads(ln)["kind"] for ln in s.path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert "user_shell" in wal_kinds
    assert "user_shell_consumed" in wal_kinds

    # Rewind clears pending user_shell
    reloaded_after.record_user_shell("<user-shell-command>\n$ pwd\nexit_code: 0\n/\n</user-shell-command>")
    reloaded_after.rewind(2)
    assert reloaded_after.take_user_shell_context() == ""

    # Empty compact (/clear) clears pending user_shell
    reloaded_after.record_user_shell("<user-shell-command>\n$ pwd\nexit_code: 0\n/\n</user-shell-command>")
    reloaded_after.replace([])
    assert reloaded_after.take_user_shell_context() == ""


# ---- 6. Busy queuing & REPL integration -------------------------------------


def test_input_router_holds_bang_command_instead_of_steering_to_model(tmp_path: Path):
    router = InputRouter(None, workdir=tmp_path)
    router._deliver("follow up message")
    router._deliver(DeferredEchoLine("!git status"))
    router._deliver("/status")

    lines, commands = router.waiting()
    assert lines == ["follow up message"]
    assert commands == ["!git status", "/status"]

    steers = router.drain_steer()
    assert steers == ["follow up message"]
    held = router.take_held()
    assert held == ["!git status", "/status"]
    assert isinstance(held[0], DeferredEchoLine)


@pytest.mark.asyncio
async def test_repl_runs_bang_command_empty_usage_and_injects_into_next_turn(tmp_path: Path, monkeypatch):
    class SessionFakeModel(FakeModel):
        base_url = "http://127.0.0.1:8080/v1"

        async def resolve_name(self) -> str:
            return self.name

        async def probe_context_window(self) -> int:
            return 32_768

    session = Session.create(tmp_path, persist=True)
    model = SessionFakeModel(text("got shell output"))
    agent = make_agent(tmp_path, model, mode="plan", session=session)
    agent.use_project(ProjectContext.load(tmp_path))
    cfg = Config.from_env()
    cfg.workdir = tmp_path
    cfg.auto_memory = False
    console, buf = make_console()

    router = InputRouter(console, workdir=tmp_path, force_fallback=True)
    router.start = lambda: None  # type: ignore[method-assign]
    router._deliver("!")
    router._deliver("!" + _py_cmd("print('hello-from-repl-shell')"))
    router._deliver("what did my shell print?")
    router._deliver(None)

    monkeypatch.setattr("penna.cli.app.InputRouter", lambda *a, **kw: router, raising=False)
    args = Namespace(prompt=None, output_format="text")
    rc = await run_session(args, BootstrapState.start(), console, agent, cfg)

    assert rc == 0
    out = buf.getvalue()
    assert USER_SHELL_USAGE in out
    assert "hello-from-repl-shell" in out
    assert len(model.requests) == 1
    sent_user = model.requests[0][-1]
    assert sent_user["role"] == "user"
    assert "<user-shell-command>" in sent_user["content"]
    assert "hello-from-repl-shell" in sent_user["content"]
    assert "what did my shell print?" in sent_user["content"]


@pytest.mark.asyncio
async def test_repl_executes_held_bang_command_locally_after_busy_turn(tmp_path: Path, monkeypatch):
    router_ref: list[InputRouter] = []
    held_cmd = "!" + _py_cmd("print('ran-from-held-queue')")

    class BusyModel(FakeModel):
        base_url = "http://127.0.0.1:8080/v1"

        async def resolve_name(self) -> str:
            return self.name

        async def probe_context_window(self) -> int:
            return 32_768

        async def stream(self, messages, tools):
            if len(self.requests) == 0 and router_ref:
                # Queue a `!cmd` while the first request is in flight (followed by EOF)
                router_ref[0]._deliver(held_cmd)
                router_ref[0]._deliver(None)
            async for item in super().stream(messages, tools):
                yield item

    session = Session.create(tmp_path, persist=True)
    model = BusyModel(text("first answer"))
    agent = make_agent(tmp_path, model, mode="plan", session=session)
    agent.use_project(ProjectContext.load(tmp_path))
    cfg = Config.from_env()
    cfg.workdir = tmp_path
    cfg.auto_memory = False
    console, buf = make_console()

    router = InputRouter(console, workdir=tmp_path, force_fallback=True)
    router.start = lambda: None  # type: ignore[method-assign]
    router_ref.append(router)
    router._deliver("first prompt")

    monkeypatch.setattr("penna.cli.app.InputRouter", lambda *a, **kw: router, raising=False)
    args = Namespace(prompt=None, output_format="text")
    rc = await run_session(args, BootstrapState.start(), console, agent, cfg)

    assert rc == 0
    assert "ran-from-held-queue" in buf.getvalue()
    # Held `!cmd` was NOT sent as raw chat steer text to the model during the busy turn
    assert len(model.requests) == 1
    first_user = model.requests[0][-1]["content"]
    assert "ran-from-held-queue" not in first_user
    # Its output was recorded in Session WAL for the next turn
    pending_ctx = session.take_user_shell_context()
    assert "<user-shell-command>" in pending_ctx
    assert "ran-from-held-queue" in pending_ctx


@pytest.mark.asyncio
async def test_run_user_shell_oversized_output_spills_to_temp_file_and_registers_pager(tmp_path: Path):
    cmd = _py_cmd("for i in range(1, 451): print(f'shell-line-{i}')")

    # Card mode: ToolCard.spill_path exists with all 450 lines and renderer.last_spill points to it
    session = Session.create(tmp_path, persist=True)
    agent = make_agent(tmp_path, FakeModel(text("ok")), session=session)
    console, _ = make_console()
    renderer = Renderer(console)
    cards_seen: dict[str, object] = {}
    renderer.card_sink = lambda cid, txt: cards_seen.__setitem__(cid, txt)
    app = App(console=console, agent=agent, renderer=renderer)

    res = await run_user_shell(cmd, app)
    assert res.exit_code == 0

    stored = next(c for c in renderer.ui_store.get().cards if isinstance(c, ToolCard))
    assert stored.spill_path
    assert renderer.last_spill is not None
    spill_title, spill_path = renderer.last_spill
    assert spill_title.startswith("!")
    assert spill_path == stored.spill_path
    card_spill_file = Path(stored.spill_path)
    try:
        assert card_spill_file.is_file()
        lines = card_spill_file.read_text(encoding="utf-8").splitlines()
        assert len(lines) == 450
        assert lines[0] == "shell-line-1"
        assert lines[-1] == "shell-line-450"
    finally:
        card_spill_file.unlink(missing_ok=True)

    # Non-card console mode: spills to temp file, updates renderer.last_spill, and prints path + /pager hint
    console2, buf2 = make_console()
    renderer2 = Renderer(console2)
    app2 = App(console=console2, agent=agent, renderer=renderer2)
    res2 = await run_user_shell(cmd, app2)
    assert res2.exit_code == 0
    assert renderer2.last_spill is not None
    _, console_spill_path = renderer2.last_spill
    console_spill_file = Path(console_spill_path)
    try:
        assert console_spill_file.is_file()
        assert len(console_spill_file.read_text(encoding="utf-8").splitlines()) == 450
        out2 = buf2.getvalue()
        assert console_spill_path in out2
        assert "/pager" in out2
    finally:
        console_spill_file.unlink(missing_ok=True)


def test_steer_input_submit_bang_command_prints_held_command_notice(tmp_path: Path):
    console, buf = make_console()
    router = InputRouter(console, workdir=tmp_path, force_fallback=True)
    steer = SteerInput(router)

    steer._submit("!git status")
    out = buf.getvalue()
    assert "已排入指令（請求結束後執行）" in out
    assert "!git status" in out
    assert "已排隊（將於下個回合邊界注入）" not in out
    assert router.drain_steer() == []
    assert router.take_held() == ["!git status"]
