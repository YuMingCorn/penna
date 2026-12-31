from __future__ import annotations

import io
import subprocess
from pathlib import Path

import pytest
from rich.console import Console

from penna.cli.app import (
    build,
    make_background_permission_handler,
    make_permission_prompt,
    make_user_asker,
)
from penna.cli.args import parse_args
from penna.cli.commands import App
from penna.cli.commands.registry import mode_changes
from penna.cli.commands.session_cmd import cmd_build
from penna.cli.interactive import wire_interactive_session
from penna.cli.lifecycle import RequestInterrupter
from penna.cli.render.tools import (
    TOOL_RENDER_SPECS,
    fmt_tool_args,
    semantic_summary_for,
)
from penna.cli.tui_state import Choice
from penna.context.artifacts import ArtifactStore, resolve_session_artifacts_dir
from penna.context.session import Session
from penna.permission.checkpoint import CheckpointManager
from penna.runtime.agent.agent import Agent
from penna.runtime.core.executor import NO_EARLY_LAUNCH
from penna.runtime.core.loop import query
from penna.runtime.subagent.policy import EXCLUDED_TOOLS
from penna.tools.base import ToolContext
from penna.tools.plan_mode import (
    PlanExitDecision,
    PlanExitRequest,
    plan_file_path,
    plan_mode_tools,
)
from penna.utils import events as ev
from penna.utils.project_paths import user_project_dir
from tests.agent_factory import make_agent, scoped_engine
from tests.fake import FakeModel, call, text


class _StubRouter:

    def __init__(self, answers: list[str | BaseException]) -> None:
        self._answers = list(answers)
        self.choice_calls: list[tuple[str, list[Choice], str | None, bool]] = []
        self.on_interrupt: object = None
        self.on_cycle_mode: object = None
        self.prompt_lock: object = None
        self.on_notice: object = None
        self.on_status_flush: object = None
        self.on_btw: object = None

    def start(self) -> None:
        pass

    def take_status(self) -> None:
        pass

    def drain_steer(self) -> list[str]:
        return []

    def return_steers(self, _items: list[str]) -> None:
        pass

    async def ask_choice(
        self,
        prompt: str,
        choices: list[Choice],
        *,
        default: str | None = None,
        allow_free_text: bool = False,
    ) -> str:
        self.choice_calls.append((prompt, list(choices), default, allow_free_text))
        if not self._answers:
            raise AssertionError("ask_choice called with no queued answer")
        nxt = self._answers.pop(0)
        if isinstance(nxt, BaseException):
            raise nxt
        return nxt


class _StubRenderer:
    def __init__(self) -> None:
        self.end_stream_calls = 0

    def end_stream(self) -> None:
        self.end_stream_calls += 1

    def note(self, *_args: object, **_kwargs: object) -> None:
        pass

    def print_status(self, *_args: object, **_kwargs: object) -> None:
        pass


class _StubScreen:
    def __init__(self) -> None:
        self.status_invalidations = 0
        self.get_last_assistant_text: object = None
        self.live_background_count: object = None

    def invalidate_status(self) -> None:
        self.status_invalidations += 1


def _init_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=repo, check=True, capture_output=True)
    (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)
    (repo / "app.py").write_text("x = 2\n", encoding="utf-8")


_WIRED_SESSIONS: list[Session] = []


@pytest.fixture(autouse=True)
def _close_wired_sessions():
    _WIRED_SESSIONS.clear()
    try:
        yield
    finally:
        for sess in reversed(_WIRED_SESSIONS):
            sess.close()


def _wire_session(
    workdir: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    answers: list[str | BaseException],
    mode: str = "default",
    extra_args: list[str] | None = None,
    screen: _StubScreen | None = None,
) -> tuple[Agent, App, _StubRouter, _StubRenderer, Console]:
    home = workdir.parent / ".test_penna_home"
    monkeypatch.setenv("PENNA_HOME", str(home))
    cli_args = ["--workdir", str(workdir), "--mode", mode, *(extra_args or [])]
    args = parse_args(cli_args)
    args.restricted = False
    console = Console(file=io.StringIO(), force_terminal=False, width=100)
    agent, cfg = build(args, console)
    _WIRED_SESSIONS.append(agent.scope.session)
    router = _StubRouter(answers)
    renderer = _StubRenderer()
    wire_fn: object = wire_interactive_session
    assert callable(wire_fn)
    wired = wire_fn(
        console,
        agent,
        cfg,
        renderer,
        router,
        RequestInterrupter(),
        screen=screen,
        make_permission_prompt_fn=make_permission_prompt,
        make_bg_handler_fn=make_background_permission_handler,
        make_user_asker_fn=make_user_asker,
        cycle_mode_fn=lambda _a, console=None: "",
    )
    app = wired[0]
    assert isinstance(app, App)
    return agent, app, router, renderer, console


@pytest.mark.asyncio
async def test_enter_plan_mode_saves_pre_plan_mode_is_noop_when_in_plan_and_preserves_frozen_prefix(
    tmp_path: Path,
) -> None:
    model = FakeModel(
        call("EnterPlanMode", {"reason": "Audit architecture before editing"}, id_="c1"),
        call("EnterPlanMode", {"reason": "Already planning"}, id_="c2"),
        text("Investigating read-only."),
    )
    agent = make_agent(tmp_path, model, mode="acceptEdits")
    agent.use_plan_mode()
    transitions: list[tuple[str, str]] = []

    def _on_mode_change(new_mode: str, source: str) -> None:
        old = agent.config.mode
        agent.reconfigure(mode=new_mode, **mode_changes(old, new_mode))
        transitions.append((new_mode, source))

    async def _never_called(_req: PlanExitRequest) -> PlanExitDecision:
        raise AssertionError("approve_plan_exit should not run on EnterPlanMode")

    agent.scope.on_mode_change = _on_mode_change
    agent.scope.approve_plan_exit = _never_called

    prompt_before = agent.system_prompt()
    frozen_before = agent._frozen_prompt
    assert frozen_before is not None

    events = [e async for e in query("Plan the refactor", agent)]
    results = [e for e in events if isinstance(e, ev.ToolResult)]
    assert len(results) == 2
    assert not results[0].is_error
    assert "Entered plan mode" in results[0].content
    assert "acceptEdits" in results[0].content
    assert not results[1].is_error
    assert "Already in plan mode" in results[1].content

    assert transitions == [("plan", "plan_enter")]
    assert agent.config.mode == "plan"
    assert agent.config.pre_plan_mode == "acceptEdits"
    assert agent._frozen_prompt is frozen_before
    assert agent.system_prompt() == prompt_before


@pytest.mark.asyncio
async def test_exit_plan_mode_validation_and_permission_engine_rules(tmp_path: Path) -> None:
    agent = make_agent(tmp_path, FakeModel(), mode="default")
    agent.use_plan_mode()
    approve_calls = 0

    async def _approve(_req: PlanExitRequest) -> PlanExitDecision:
        nonlocal approve_calls
        approve_calls += 1
        return PlanExitDecision(action="approve_restore")

    agent.scope.on_mode_change = lambda new_mode, _src: agent.reconfigure(
        mode=new_mode, **mode_changes(agent.config.mode, new_mode)
    )
    agent.scope.approve_plan_exit = _approve

    exit_tool = agent.scope.tools.tools["ExitPlanMode"]
    ctx = ToolContext(workdir=tmp_path, agent_name="lead", jobs=agent.services.jobs, agent=agent)

    out_outside = await exit_tool.run({"plan": "1. Do X"}, ctx)
    assert out_outside.is_error
    assert "while in plan mode" in out_outside.content
    assert approve_calls == 0

    agent.reconfigure(mode="plan", pre_plan_mode="default")
    _msgs, schemas = agent.main_request()
    schema_names = {s["function"]["name"] for s in schemas}
    assert "EnterPlanMode" in schema_names
    assert "ExitPlanMode" in schema_names

    out_empty = await exit_tool.run({"plan": "   \n  "}, ctx)
    assert out_empty.is_error
    assert "non-empty markdown" in out_empty.content
    assert approve_calls == 0

    eng_plan = scoped_engine(tmp_path, mode="plan")
    assert eng_plan.check(exit_tool, {"plan": "1. Step"}).verdict == "allow"

    eng_deny = scoped_engine(tmp_path, mode="plan", deny=["ExitPlanMode"])
    assert eng_deny.check(exit_tool, {"plan": "1. Step"}).verdict == "deny"
    agent.services.permissions = eng_deny.engine
    assert agent.hides_tool(exit_tool)

    eng_ask = scoped_engine(tmp_path, mode="plan", ask=["ExitPlanMode"])
    assert eng_ask.check(exit_tool, {"plan": "1. Step"}).verdict == "ask"

    eng_dont_ask = scoped_engine(tmp_path, mode="dontAsk")
    assert eng_dont_ask.check(exit_tool, {"plan": "1. Step"}).verdict == "deny"


@pytest.mark.asyncio
@pytest.mark.parametrize("start_mode", ["bypassPermissions", "auto"])
async def test_exit_plan_mode_never_auto_approves_in_bypass_or_auto_modes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    start_mode: str,
) -> None:
    agent_obj, _app, router, _renderer, _console = _wire_session(
        tmp_path,
        monkeypatch,
        answers=["reject"],
        mode=start_mode,
    )
    agent = agent_obj
    model = FakeModel(
        call("EnterPlanMode", {"reason": "Careful design"}, id_="c1"),
        call("ExitPlanMode", {"plan": "## Plan\n1. Inspect\n2. Change", "title": "Careful"}, id_="c2"),
        text("Staying in plan mode."),
    )
    agent.scope.model = model

    events = [e async for e in query("Design carefully", agent)]
    results = [e for e in events if isinstance(e, ev.ToolResult)]
    assert len(results) == 2
    assert len(router.choice_calls) == 1
    assert agent.config.mode == "plan"
    assert not (tmp_path / ".penna" / "plans").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("router_answer", "expected_feedback"),
    [
        ("reject", ""),
        ("Add rollback steps first", "Add rollback steps first"),
        (EOFError(), ""),
    ],
)
async def test_exit_plan_mode_strict_read_only_invariant_on_reject(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    router_answer: str | BaseException,
    expected_feedback: str,
) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    agent_obj, _app, router, _renderer, _console = _wire_session(
        repo,
        monkeypatch,
        answers=[router_answer],
        mode="default",
    )
    agent = agent_obj
    cp_mgr = CheckpointManager(repo)
    agent.services.checkpoints = cp_mgr
    model = FakeModel(
        call("EnterPlanMode", {}, id_="c1"),
        call("ExitPlanMode", {"plan": "1. Edit app.py", "title": "Edit Plan"}, id_="c2"),
        text("Understood, revising plan."),
    )
    agent.scope.model = model

    events = [e async for e in query("Propose a change", agent)]
    results = [e for e in events if isinstance(e, ev.ToolResult)]
    assert len(results) == 2
    exit_res = results[1]
    assert not exit_res.is_error
    assert "staying in plan mode" in exit_res.content.lower()
    if expected_feedback:
        assert expected_feedback in exit_res.content

    assert len(router.choice_calls) == 1
    assert agent.config.mode == "plan"
    assert not (repo / ".penna" / "plans").exists()
    assert not (repo.parent / ".test_penna_home" / "plans").exists()
    assert cp_mgr.list() == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("choice_value", "start_mode", "expected_mode"),
    [
        ("approve_restore", "default", "default"),
        ("approve_accept_edits", "default", "acceptEdits"),
    ],
)
async def test_exit_plan_mode_approval_creates_checkpoint_saves_plan_and_switches_mode(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    choice_value: str,
    start_mode: str,
    expected_mode: str,
) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    screen = _StubScreen()
    agent_obj, _app, router, renderer, _console = _wire_session(
        repo,
        monkeypatch,
        answers=[choice_value],
        mode=start_mode,
        screen=screen,
    )
    agent = agent_obj
    cp_mgr = CheckpointManager(repo)
    agent.services.checkpoints = cp_mgr
    model = FakeModel(
        call("EnterPlanMode", {"reason": "Need review"}, id_="c1"),
        call("ExitPlanMode", {"plan": "1. Update app.py\n2. Run tests", "title": "App Update"}, id_="c2"),
        text("Plan approved, starting implementation."),
    )
    agent.scope.model = model

    events = [e async for e in query("Plan and implement", agent)]
    results = [e for e in events if isinstance(e, ev.ToolResult)]
    assert len(results) == 2
    exit_res = results[1]
    assert not exit_res.is_error
    assert f"Switched permission mode to {expected_mode!r}" in exit_res.content
    assert "pre-build checkpoint #" in exit_res.content

    assert len(router.choice_calls) == 1
    assert renderer.end_stream_calls >= 1
    assert screen.status_invalidations >= 2
    assert agent.config.mode == expected_mode
    assert agent.config.pre_plan_mode is None

    store = ArtifactStore(resolve_session_artifacts_dir(agent.scope.session))
    loaded = store.read("plan")
    assert loaded.record.kind == "plan"
    assert loaded.record.format == "markdown"
    assert loaded.record.review_state == "approved"
    assert loaded.record.title == "App Update"
    assert loaded.path == agent.scope.session.layout.artifacts_dir / "plan.md"
    assert loaded.text.startswith("# App Update\n\n")
    assert "1. Update app.py" in loaded.text
    assert not plan_file_path(repo, agent.scope.session.id).exists()

    checkpoints = cp_mgr.list()
    assert len(checkpoints) == 1
    assert checkpoints[0].label == "pre-build"


def test_checkpoint_snapshot_handles_windows_long_paths_when_repo_longpaths_disabled(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    subprocess.run(["git", "config", "core.longpaths", "false"], cwd=repo, check=True, capture_output=True)
    deep_dir = repo / ("nested_segment_" * 6) / ("deeper_segment_" * 6)
    deep_dir.mkdir(parents=True)
    deep_file = deep_dir / ("session_record_" * 5 + ".jsonl")
    assert len(str(deep_file)) > 260
    deep_file.write_text('{"role":"user","content":"long"}\n', encoding="utf-8")

    cp_mgr = CheckpointManager(repo)
    cp = cp_mgr.snapshot("pre-build", turn=1)
    assert cp is not None, f"Checkpoint snapshot failed on >260-char path: {cp_mgr._last_error}"
    assert cp.label == "pre-build"


@pytest.mark.asyncio
async def test_exit_plan_mode_on_remote_target_writes_only_locally(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    local_dir = tmp_path / "local_ws"
    local_dir.mkdir()
    agent_obj, _app, router, _renderer, _console = _wire_session(
        local_dir,
        monkeypatch,
        answers=["approve_restore"],
        mode="default",
    )
    agent = agent_obj

    class _RemoteSentinel:
        canonical_uri = "ssh://edge@10.0.0.5/srv/app"
        cwd = "/srv/app"
        worker_info = None

        async def write_file(self, *_args: object, **_kwargs: object) -> None:
            raise AssertionError("Plan files must NEVER be written to the remote SSH target")

    agent.services.remote = _RemoteSentinel()
    cp_mgr = CheckpointManager(local_dir)
    agent.services.checkpoints = cp_mgr

    model = FakeModel(
        call("EnterPlanMode", {}, id_="c1"),
        call("ExitPlanMode", {"plan": "## Steps\n1. Patch remote service", "title": "Remote Fix"}, id_="c2"),
        text("Ready."),
    )
    agent.scope.model = model

    events = [e async for e in query("Plan remote fix", agent)]
    results = [e for e in events if isinstance(e, ev.ToolResult)]
    assert len(results) == 2
    assert not results[1].is_error
    assert len(router.choice_calls) == 1

    store = ArtifactStore(resolve_session_artifacts_dir(agent.scope.session))
    loaded = store.read("plan")
    assert loaded.record.kind == "plan"
    assert loaded.record.review_state == "approved"
    assert loaded.record.title == "Remote Fix"
    assert "Patch remote service" in loaded.text
    assert loaded.path.is_relative_to(agent.scope.session.layout.artifacts_dir)
    assert not (local_dir / ".penna" / "plans").exists()
    assert not (user_project_dir("ssh://edge@10.0.0.5/srv/app") / "plans").exists()
    assert cp_mgr.list() == []


@pytest.mark.asyncio
async def test_plan_mode_tools_hidden_and_inaccessible_in_subagent_headless_dontask_and_acp(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert "EnterPlanMode" in EXCLUDED_TOOLS
    assert "ExitPlanMode" in EXCLUDED_TOOLS

    agent_obj, _app, _router, _renderer, _console = _wire_session(
        tmp_path,
        monkeypatch,
        answers=[],
        mode="default",
    )
    lead = agent_obj
    child = lead.spawn_child("worker", exclude_tools=EXCLUDED_TOOLS)
    assert child.scope.on_mode_change is None
    assert child.scope.approve_plan_exit is None
    assert "EnterPlanMode" not in child.scope.tools.tools
    assert "ExitPlanMode" not in child.scope.tools.tools
    for tool in plan_mode_tools():
        assert child.hides_tool(tool)
        out = await tool.run(
            {"plan": "x"},
            ToolContext(workdir=tmp_path, agent_name="worker", jobs=child.services.jobs, agent=child),
        )
        assert out.is_error

    lead.reconfigure(mode="dontAsk")
    for tool in plan_mode_tools():
        assert lead.hides_tool(tool)

    for cli_argv in (
        ["-p", "hello", "--workdir", str(tmp_path)],
        ["--workdir", str(tmp_path)],
    ):
        args = parse_args(cli_argv)
        args.restricted = False
        non_interactive, _cfg = build(args, Console(file=io.StringIO()))
        _WIRED_SESSIONS.append(non_interactive.scope.session)
        assert non_interactive.scope.on_mode_change is None
        assert non_interactive.scope.approve_plan_exit is None
        assert "EnterPlanMode" not in non_interactive.scope.tools.tools
        assert "ExitPlanMode" not in non_interactive.scope.tools.tools
        for tool in plan_mode_tools():
            assert non_interactive.hides_tool(tool)


def test_no_early_launch_includes_enter_plan_mode() -> None:
    assert "EnterPlanMode" in NO_EARLY_LAUNCH


@pytest.mark.asyncio
async def test_cmd_build_uses_shared_checkpoint_and_plan_storage(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    agent_obj, app, _router, _renderer, _console = _wire_session(
        repo,
        monkeypatch,
        answers=[],
        mode="default",
    )
    agent = agent_obj
    cp_mgr = CheckpointManager(repo)
    agent.services.checkpoints = cp_mgr
    agent.reconfigure(mode="plan", pre_plan_mode="default")
    agent.scope.session.messages.append({"role": "assistant", "content": "## Plan\n1. Ship feature"})

    res = await cmd_build(app, "")
    assert agent.config.mode == "default"
    assert agent.config.pre_plan_mode is None
    assert "<approved-plan" in (res.run_prompt or "")
    assert "Ship feature" in (res.run_prompt or "")
    assert plan_file_path(repo, agent.scope.session.id).is_file()
    checkpoints = cp_mgr.list()
    assert len(checkpoints) == 1
    assert checkpoints[0].label == "pre-build"


def test_tool_render_specs_for_plan_mode_tools() -> None:
    assert "EnterPlanMode" in TOOL_RENDER_SPECS
    assert "ExitPlanMode" in TOOL_RENDER_SPECS
    assert fmt_tool_args("EnterPlanMode", {"reason": "Review database schema"}) == "Review database schema"
    assert fmt_tool_args("EnterPlanMode", {}) == "plan"
    assert fmt_tool_args("ExitPlanMode", {"title": "DB Migration", "plan": "1. Backup"}) == "DB Migration"
    assert fmt_tool_args("ExitPlanMode", {"plan": "# Migration Plan\n1. Backup\n2. Migrate"}) == (
        "Migration Plan (3 lines)"
    )
    summary = semantic_summary_for("ExitPlanMode", "Plan approved. Switched permission mode to 'default'.\nSaved.")
    assert summary == "Plan approved. Switched permission mode to 'default'."
