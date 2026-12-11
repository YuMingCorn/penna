"""Wave 3 CLI & FullScreen TUI integration tests:
- Empty ModelPool startup, welcome banner, non-blocking /model hint, slash commands unblocked
- Unified single-panel /model wiring (ModelManagerPanel + atomic ModelDraftChanges + delete last/default)
- Live ModelRetry progress rendering in Renderer & FullScreen
- FullScreen F2 native select mode toggle, F3 copy last response, /copy [last|code]
- Background subagent promotion (F4 / Ctrl+B), permission queue handler, and background event sink
- /jobs & /monitor live panel and non-interactive table
- /skills multi-source labels (.penna, .agents, .claude, .gemini)
- /resume picker active count & cleared marker, 4-turn replay, transcript clear, /recap hint
- /memory list/show/delete/verify/rehash (SHA-256) & live per-scope /context counts
"""

from __future__ import annotations

import asyncio
import io
import json
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from rich.console import Console

from penna.cli import app as cli_app
from penna.cli import banner as cli_banner
from penna.cli import clipboard as cli_clipboard
from penna.cli.args import parse_args
from penna.cli.commands import App, RECAP_RESUME_HINT, dispatch, last_assistant_text
from penna.cli.jobs_panel import JobsPanel
from penna.cli.model_manager import ModelDraftChanges, ModelManagerPanel
from penna.cli.render import Renderer
from penna.cli.screen import FullScreen
from penna.config.sources import SourceInputs
from penna.context.config import Config, LoadedEnv, resolve_config_settings
from penna.context.memory import FileMemoryStore, verify_memory_hashes, write_memory_checked
from penna.context.project import ProjectContext
from penna.context.session import Session
from penna.model.pool import ModelNodeConfig, ModelPool, RoleRouting
from penna.runtime import events as ev
from penna.runtime.agent import Agent, BackgroundPermissionDecision, RuntimeServices

from .fake import FakeModel, text
from .helpers.screen import Harness, until


def _plain_console() -> tuple[Console, io.StringIO]:
    buf = io.StringIO()
    return Console(file=buf, force_terminal=False, color_system=None, width=160, highlight=False), buf


def _make_empty_app(tmp_path: Path, *, home: Path | None = None, input_layer: Any = None) -> tuple[App, io.StringIO]:
    console, buf = _plain_console()
    work = tmp_path / "work"
    work.mkdir(exist_ok=True)
    home_dir = home if home is not None else tmp_path / "home"
    home_dir.mkdir(exist_ok=True)
    pool = ModelPool()
    services = RuntimeServices.minimal(work, model=None, model_pool=pool)
    session = Session.create(work, persist=False)
    agent = Agent.create(work, None, session, services=services)
    proj_store = FileMemoryStore(home_dir / "proj-mem", "project", "default")
    user_store = FileMemoryStore(home_dir / "user-mem", "user", "default")
    agent.use_project(ProjectContext.load(work, home=home_dir, memory_stores=[proj_store, user_store]))
    cfg = Config.from_resolved(resolve_config_settings(SourceInputs()))
    cfg.workdir = work
    cfg.base_url = ""
    cfg.model = ""
    app = App(console=console, agent=agent, renderer=Renderer(console), cfg=cfg, input_layer=input_layer)
    return app, buf


# ---- 1. Empty ModelPool Startup & Non-Blocking /model Hint --------------------------------------------


def test_build_succeeds_with_empty_pool_and_banner_shows_unconfigured_hint(tmp_path: Path, monkeypatch):
    home = tmp_path / "home"
    work = tmp_path / "repo"
    home.mkdir()
    work.mkdir()
    monkeypatch.setenv("PENNA_HOME", str(home / ".penna"))
    for var in ("OPENAI_BASE_URL", "OPENAI_API_KEY", "AGENT_MODEL", "AGENT_PROVIDER", "AGENT_CLASSIFIER_MODEL"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr("penna.cli.app.load_env", lambda: LoadedEnv([], set()))

    console, buf = _plain_console()
    agent, cfg = cli_app.build(parse_args(["--workdir", str(work)]), console)
    assert agent.services.model_pool.is_configured is False
    assert agent.scope.model is None
    assert agent.lead_model is None
    assert agent.services.permissions.classifier is None

    cli_banner.print_welcome(
        console,
        version="0.0.0-test",
        model="",
        base_url="",
        context_tokens=0,
        workdir=str(work),
        mode=agent.config.mode,
        session_id=agent.scope.session.id,
        shell="pwsh",
        model_configured=False,
    )
    rendered = buf.getvalue()
    assert cli_banner.UNCONFIGURED_MODEL_LABEL in rendered
    assert "127.0.0.1:8080" not in rendered


@pytest.mark.asyncio
async def test_empty_pool_allows_slash_commands_and_gives_non_blocking_hint_on_chat(tmp_path: Path):
    app, buf = _make_empty_app(tmp_path)
    for cmd in ("/help", "/status", "/context", "/model list", "/model probe", "/skills", "/memory", "/jobs", "/config list"):
        res = await dispatch(cmd, app)
        assert not res.error, f"{cmd} unexpectedly errored: {buf.getvalue()}"

    res_route = await dispatch("/model route lead nope", app)
    assert res_route.error is True
    res_use = await dispatch("/model use anything", app)
    assert res_use.error is True

    buf.truncate(0)
    buf.seek(0)
    done = await cli_app.run_once("hello there", app.agent, app.renderer, None)
    assert done is None
    assert "/model" in buf.getvalue()
    assert app.agent.scope.session.messages == []


@pytest.mark.asyncio
async def test_run_session_repl_starts_with_empty_pool_and_handles_chat_and_slash_commands(tmp_path: Path, monkeypatch):
    from penna.cli.bootstrap import BootstrapState

    home = tmp_path / "home"
    work = tmp_path / "repo"
    home.mkdir()
    work.mkdir()
    monkeypatch.setenv("PENNA_HOME", str(home / ".penna"))
    for var in ("OPENAI_BASE_URL", "OPENAI_API_KEY", "AGENT_MODEL", "AGENT_PROVIDER", "AGENT_CLASSIFIER_MODEL"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr("penna.cli.app.load_env", lambda: LoadedEnv([], set()))

    console, buf = _plain_console()
    args = parse_args(["--workdir", str(work)])
    agent, cfg = cli_app.build(args, console)

    queued_lines = iter(["/status", "hello without model", "/exit"])

    class FakeRouter:
        is_interactive_tty = False
        fallback_notice = ""
        eof = False
        on_interrupt = None
        on_cycle_mode = None
        prompt_lock = None
        on_notice = None
        on_status_flush = None
        steer_signal = None

        def __init__(self, *a, **kw):
            pass

        def start(self):
            pass

        def close(self):
            pass

        def take_status(self, _bar):
            return False

        def has_draft(self):
            return False

        def drain_steer(self):
            return []

        def return_steers(self, _lines):
            pass

        def take_held(self):
            return []

        def steering(self):
            class _Ctx:
                async def __aenter__(self):
                    return self

                async def __aexit__(self, *exc):
                    return False

            return _Ctx()

        async def next_prompt(self):
            try:
                return next(queued_lines)
            except StopIteration:
                raise EOFError

    monkeypatch.setattr("penna.cli.app.InputRouter", FakeRouter)
    rc = await cli_app.run_session(args, BootstrapState.start(), console, agent, cfg)
    assert rc == 0
    rendered = buf.getvalue()
    assert cli_banner.UNCONFIGURED_MODEL_LABEL in rendered
    assert cli_app.NO_MODEL_HINT in rendered
    assert agent.scope.session.messages == []
    assert agent.services.permission_queue.has_handler is False


# ---- 2. Unified Single-Panel /model Wiring & Deleting Last / Default Node -----------------------------


@pytest.mark.asyncio
async def test_unified_model_panel_opens_once_preserves_config_and_applies_draft_atomically(tmp_path: Path, monkeypatch):
    home = tmp_path / "home"
    monkeypatch.setenv("PENNA_HOME", str(home / ".penna"))
    app, buf = _make_empty_app(tmp_path, home=home)

    # Start with a 'default' node having custom engine & timeout_s to verify inline Edit preserves full ModelNodeConfig
    pool = app.agent.services.model_pool
    pool.add_node(ModelNodeConfig(name="default", base_url="http://127.0.0.1:8000/v1", model="orig-m",
                                  engine="vllm", timeout_s=95.0, tier="primary"))
    pool.routing.set("lead", "default")
    app.agent.scope.model = pool.for_role("lead")

    open_calls: list[ModelManagerPanel] = []

    async def fake_open_panel(panel: ModelManagerPanel) -> bool:
        open_calls.append(panel)
        # Verify NodeRow.config carried the full ModelNodeConfig (engine + timeout_s)
        row = next(r for r in panel.snap.nodes if r.name == "default")
        assert isinstance(row.config, ModelNodeConfig)
        assert row.config.engine == "vllm" and row.config.timeout_s == 95.0

        # Inline edit 'default' model, add 'fast-gpu', route subagent -> fast-gpu, then Ctrl+S once
        panel.open_edit_form("default")
        assert panel.form is not None
        panel.form.draft.model = "edited-m"
        assert panel.form.submit() is True
        panel.handle("enter")  # finish_form already triggers on handle; call _finish_form via handle if still in form
        if panel.subview == "form":
            panel.form.done = True
            panel.handle("enter")

        panel.open_add_form()
        assert panel.form is not None
        panel.form.draft.name = "fast-gpu"
        panel.form.draft.base_url = "http://127.0.0.1:11434/v1"
        panel.form.draft.model = "qwen-fast"
        panel.form.draft.tier = "fast"
        assert panel.form.submit() is True
        if panel.subview == "form":
            panel.handle("enter")

        panel.move_to("role", "subagent")
        panel.handle("enter")  # 進入選取模式
        panel.handle("right")  # "" -> default
        panel.handle("right")  # default -> fast-gpu
        panel.handle("enter")  # 確認並退出選取模式
        panel.handle("c-s")
        return True

    app.input_layer = SimpleNamespace(is_interactive_tty=True, open_panel=fake_open_panel)
    await dispatch("/model", app)

    assert len(open_calls) == 1, "ModelManagerPanel must open ONCE (no close-reopen loop)"
    assert isinstance(open_calls[0].result, ModelDraftChanges)
    assert set(pool.configs) == {"default", "fast-gpu"}
    assert pool.configs["default"].model == "edited-m"
    assert pool.configs["default"].engine == "vllm" and pool.configs["default"].timeout_s == 95.0
    assert pool.routing.subagent == "fast-gpu"
    assert app.agent.scope.model is pool.for_role("lead")

    # Now delete BOTH nodes inside one panel open -> pool becomes unconfigured and agent.scope.model becomes None
    async def delete_all_panel(panel: ModelManagerPanel) -> bool:
        for target in ("default", "fast-gpu"):
            panel.move_to("node", target)
            panel.insert("d")
            panel.insert("y")
        panel.handle("c-s")
        return True

    app.input_layer = SimpleNamespace(is_interactive_tty=True, open_panel=delete_all_panel)
    await dispatch("/model", app)

    assert pool.is_configured is False
    assert pool.configs == {}
    assert app.agent.scope.model is None
    assert app.agent.lead_model is None


@pytest.mark.asyncio
async def test_cli_model_remove_allows_deleting_default_and_last_node(tmp_path: Path, monkeypatch):
    home = tmp_path / "home"
    monkeypatch.setenv("PENNA_HOME", str(home / ".penna"))
    app, buf = _make_empty_app(tmp_path, home=home)
    await dispatch("/model add default http://127.0.0.1:8000/v1 m1 primary", app)
    assert app.agent.services.model_pool.is_configured is True
    assert app.agent.scope.model is not None

    res = await dispatch("/model remove default", app)
    assert not res.error
    assert app.agent.services.model_pool.is_configured is False
    assert app.agent.scope.model is None
    assert "已移除節點 default" in buf.getvalue()


# ---- 3. Live ModelRetry Progress Display --------------------------------------------------------------


@pytest.mark.asyncio
async def test_model_retry_renders_attempt_delay_node_reason_and_esc_cancel_in_renderer_and_screen(tmp_path: Path):
    console, buf = _plain_console()
    renderer = Renderer(console)
    retry_ev = ev.ModelRetry(attempt=2, max_attempts=5, delay_s=1.5, reason="connection refused", node="local", role="lead")
    renderer.handle(retry_ev)

    out = buf.getvalue()
    assert "第 2/5 次" in out
    assert "1.5s" in out
    assert "local" in out
    assert "connection refused" in out
    assert "按 Esc 取消" in out

    # FullScreen activity bar shows the same retry info and "按 Esc 取消"
    async with Harness(tmp_path) as h:
        fs_renderer = Renderer(h.screen.console, ui_store=h.screen.ui.store)
        fs_renderer.card_sink = h.screen.put_card
        fs_renderer.begin_request()
        fs_renderer.handle(retry_ev)
        frags = h.screen._activity_fragments()
        line = "".join(t for _, t in frags)
        assert "第 2/5 次" in line
        assert "1.5s" in line
        assert "local" in line
        assert "按 Esc 取消" in line


# ---- 4. FullScreen F2 Select Mode Toggle, F3 Copy Last & /copy Command --------------------------------


@pytest.mark.asyncio
async def test_fullscreen_f2_select_mode_and_f3_copy_last_and_slash_copy(tmp_path: Path, monkeypatch):
    copied: list[tuple[str, Any]] = []

    def fake_copy_text(text: str, *, stream: Any = None) -> tuple[bool, str]:
        copied.append((text, stream))
        return True, "fake-clip"

    monkeypatch.setattr(cli_clipboard, "copy_text", fake_copy_text)

    # Test /copy and /copy code
    app, buf = _make_empty_app(tmp_path)
    app.agent.scope.session.append({"role": "user", "content": "show snippet"})
    app.agent.scope.session.append({
        "role": "assistant",
        "content": "Here is code:\n```python\nprint('hello')\n```\nDone.",
    })
    res = await dispatch("/copy", app)
    assert not res.error
    assert copied[-1][0].startswith("Here is code:")
    res_code = await dispatch("/copy code", app)
    assert not res_code.error
    assert copied[-1][0] == "print('hello')"

    # Test FullScreen F2 select mode toggle & F3 copy last response
    mouse_calls: list[str] = []
    async with Harness(tmp_path) as h:
        orig_disable = h.screen.app.output.disable_mouse_support
        orig_enable = h.screen.app.output.enable_mouse_support
        monkeypatch.setattr(h.screen.app.output, "disable_mouse_support",
                            lambda: (mouse_calls.append("disable"), orig_disable())[1])
        monkeypatch.setattr(h.screen.app.output, "enable_mouse_support",
                            lambda: (mouse_calls.append("enable"), orig_enable())[1])
        h.screen.get_last_assistant_text = lambda: last_assistant_text(app.agent.scope.session.messages)

        # Press F2 -> disable mouse tracking & show [選取模式 F2] in status bar
        h.keys("\x1bOQ")
        await until(lambda: h.screen.select_mode is True)
        assert "disable" in mouse_calls
        assert h.screen.app.mouse_support() is False
        status_text = "".join(t for _, t in h.screen._status_fragments())
        assert "[選取模式 F2]" in status_text

        # Press F2 again -> re-enable mouse tracking & remove badge
        h.keys("\x1bOQ")
        await until(lambda: h.screen.select_mode is False)
        assert "enable" in mouse_calls
        assert h.screen.app.mouse_support() is True
        status_text2 = "".join(t for _, t in h.screen._status_fragments())
        assert "[選取模式 F2]" not in status_text2

        # Press F3 -> copy latest assistant reply with screen.app.output as stream
        copied.clear()
        h.keys("\x1bOR")
        await until(lambda: bool(copied))
        assert copied[0][0].startswith("Here is code:")
        assert copied[0][1] is h.screen.app.output
        assert "已複製最後一則助理回覆" in h.screen.notice


# ---- 5. Background Subagent Controls, Permission Queue UI & Background Event Sink ---------------------


@pytest.mark.asyncio
async def test_fullscreen_f4_and_ctrl_b_promote_foreground_subagents(tmp_path: Path):
    promoted_calls: list[int] = []
    async with Harness(tmp_path) as h:
        h.screen.is_idle = lambda: False  # simulate running request
        h.screen.on_background_agent = lambda: (promoted_calls.append(1), ["task_7"])[1]

        # F4 works even when input has text
        h.screen.input_area.text = "draft text"
        h.keys("\x1bOS")
        await until(lambda: len(promoted_calls) == 1)
        assert "task_7" in h.screen.notice

        # Ctrl+B when input has text does NOT trigger background promotion (preserves Emacs backward-char)
        h.screen.input_area.buffer.cursor_position = len(h.screen.input_area.text)
        h.keys("\x02")
        await asyncio.sleep(0.05)
        assert len(promoted_calls) == 1
        assert h.screen.input_area.buffer.cursor_position == len(h.screen.input_area.text) - 1

        # Ctrl+B on empty input while running triggers background promotion
        h.screen.input_area.text = ""
        h.keys("\x02")
        await until(lambda: len(promoted_calls) == 2)
        assert "task_7" in h.screen.notice


@pytest.mark.asyncio
async def test_background_permission_queue_handler_and_event_sink(tmp_path: Path):
    console, buf = _plain_console()
    renderer = Renderer(console)
    asked: list[str] = []
    interrupted: list[int] = []

    class FakeRouter:
        eof = False
        on_interrupt = staticmethod(lambda: interrupted.append(1))

        async def ask_choice(self, prompt, choices, *, default=None, allow_free_text=False):
            asked.append(prompt)
            return "y"

    lock = asyncio.Lock()
    bg_prompt = cli_app.make_permission_prompt(console, renderer, FakeRouter(), lock, interrupt_on_cancel=False)
    handler = cli_app.make_background_permission_handler(bg_prompt)

    services = RuntimeServices.minimal(tmp_path, model=FakeModel(text("ok")))
    services.permission_queue.set_handler(handler)
    decision = await services.permission_queue.request("worker-1", "Bash", {"command": "pytest"}, "needs approval")
    assert decision == BackgroundPermissionDecision(allow=True, message="", remember=False)
    assert len(asked) == 1 and not interrupted

    # Esc (EOFError) on background permission prompt denies without interrupting foreground request
    class CancelRouter(FakeRouter):
        async def ask_choice(self, prompt, choices, *, default=None, allow_free_text=False):
            raise EOFError

    bg_cancel = cli_app.make_permission_prompt(console, renderer, CancelRouter(), lock, interrupt_on_cancel=False)
    services.permission_queue.set_handler(cli_app.make_background_permission_handler(bg_cancel))
    denied = await services.permission_queue.request("worker-2", "Write", {"file_path": "x.txt"}, "needs approval")
    assert denied is not None and denied.allow is False
    assert not interrupted

    # Background event sink renders live SubagentFinished & WorktreeRemoved events
    services.set_background_event_sink(renderer.handle)
    services.emit_background_event(ev.SubagentFinished(
        name="bg-1", stop_reason="end_turn", turns=2, result_preview="all green", background=True,
    ))
    services.emit_background_event(ev.WorktreeRemoved(task_id="4", path=str(tmp_path), branch="penna/task-4", merged=True))
    rendered = buf.getvalue()
    assert "bg-1" in rendered and "all green" in rendered
    assert "#4" in rendered and "已合併並刪除" in rendered


# ---- 6. /jobs Command & Attached Monitor Detach -------------------------------------------------------


@pytest.mark.asyncio
async def test_jobs_command_table_interactive_panel_detach_and_monitor_alias_removed(tmp_path: Path):
    app, buf = _make_empty_app(tmp_path)
    # Non-interactive empty
    await dispatch("/jobs", app)
    assert "沒有背景作業" in buf.getvalue()

    # /monitor 別名已移除，/jobs 是唯一入口
    buf.truncate(0)
    buf.seek(0)
    await dispatch("/monitor", app)
    assert "未知指令 /monitor" in buf.getvalue()

    # Fake a running attached monitor job in JobManager
    killed: list[str] = []

    class FakeTree:
        def kill(self) -> None:
            killed.append("bg_1")

    from penna.tools.bash import Job, Monitor
    fake_proc = SimpleNamespace(returncode=None)
    job = Job(
        id="bg_1",
        command="tail -f app.log",
        agent="lead",
        proc=fake_proc,  # type: ignore[arg-type]
        tree=FakeTree(),  # type: ignore[arg-type]
        output="line 1\nERROR boom\n",
        done=False,
        monitor=Monitor(description="watch errors", timeout_s=60.0, events=2, attached=True),
        started_at=time.time() - 5.0,
    )
    app.agent.services.jobs.jobs["bg_1"] = job

    buf.truncate(0)
    buf.seek(0)
    await dispatch("/jobs", app)
    table_out = buf.getvalue()
    assert "背景作業與監控" in table_out
    assert "bg_1" in table_out and "Monitor" in table_out and "ERROR boom" in table_out

    # Interactive mode opens JobsPanel: u detaches attached monitor without killing process, then x+y kills job
    opened_panels: list[JobsPanel] = []

    async def fake_open(panel: JobsPanel) -> bool:
        opened_panels.append(panel)
        assert len(panel.jobs) == 1
        assert panel.jobs[0].job_id == "bg_1" and panel.jobs[0].kind == "monitor" and panel.jobs[0].attached is True
        assert "ERROR boom" in panel.jobs[0].output
        panel.insert("u")
        assert job.monitor is None
        assert killed == []
        assert panel.jobs[0].kind == "shell" and panel.jobs[0].running is True
        panel.insert("x")
        panel.insert("y")
        return True

    app.input_layer = SimpleNamespace(is_interactive_tty=True, open_panel=fake_open)
    await dispatch("/jobs", app)
    assert len(opened_panels) == 1
    assert killed == ["bg_1"]


# ---- 7. /skills Multi-Source Labels -------------------------------------------------------------------


@pytest.mark.asyncio
async def test_skills_lists_all_external_source_labels_and_empty_state_mentions_all_dirs(tmp_path: Path):
    home = tmp_path / "home"
    work = tmp_path / "work"
    home.mkdir()
    work.mkdir()
    app, buf = _make_empty_app(tmp_path, home=home)

    # Empty state lists .penna, .agents, .claude, .gemini
    await dispatch("/skills", app)
    empty_out = buf.getvalue()
    for folder in (".penna", ".agents", ".claude", ".gemini"):
        assert folder in empty_out

    # Populate skills across all 4 families (project + personal)
    def add_skill(root: Path, name: str, desc: str) -> None:
        d = root / name
        d.mkdir(parents=True, exist_ok=True)
        (d / "SKILL.md").write_text(f"---\nname: {name}\ndescription: {desc}\n---\nbody\n", encoding="utf-8")

    add_skill(work / ".penna" / "skills", "s-penna-p", "penna proj")
    add_skill(home / ".penna" / "skills", "s-penna-u", "penna user")
    add_skill(work / ".agents" / "skills", "s-agents-p", "agents proj")
    add_skill(home / ".agents" / "skills", "s-agents-u", "agents user")
    add_skill(work / ".claude" / "skills", "s-claude-p", "claude proj")
    add_skill(home / ".claude" / "skills", "s-claude-u", "claude user")
    add_skill(work / ".gemini" / "skills", "s-gemini-p", "gemini proj")
    add_skill(home / ".gemini" / "skills", "s-gemini-u", "gemini user")

    app.agent.use_project(ProjectContext.load(work, home=home, memory_stores=()))
    buf.truncate(0)
    buf.seek(0)
    await dispatch("/skills", app)
    out = buf.getvalue()
    for label in ("專案端", "個人端", "專案 (.agents)", "個人 (.agents)",
                  "專案 (.claude)", "個人 (.claude)", "專案 (.gemini)", "個人 (.gemini)"):
        assert label in out, f"missing label {label!r} in:\n{out}"


# ---- 8. /resume Picker, Recent Turn Replay & /recap Hint ----------------------------------------------


@pytest.mark.asyncio
async def test_resume_picker_shows_active_counts_cleared_marker_and_replays_recent_turns_with_recap_hint(
    tmp_path: Path, monkeypatch
):
    home = tmp_path / "home"
    monkeypatch.setenv("PENNA_HOME", str(home / ".penna"))
    app, buf = _make_empty_app(tmp_path, home=home)
    work = app.agent.scope.workdir

    # Session 1: 6 turns (12 messages) -> picker shows 12 則訊息 & topic snippet; resume replays last 4 turns
    s1 = Session.create(work, persist=True)
    for i in range(1, 7):
        s1.append({"role": "user", "content": f"user turn {i} topic"})
        s1.append({"role": "assistant", "content": f"assistant reply {i}"})

    # Session 2: had messages then /clear (replace([])) -> picker shows 0 則訊息（已清空）
    s2 = Session.create(work, persist=True)
    s2.append({"role": "user", "content": "old message before clear"})
    s2.replace([])

    seen_choices: list[Any] = []
    cleared_screen: list[int] = []

    class PickerLayer:
        is_interactive_tty = True
        screen = SimpleNamespace(clear_transcript=lambda: cleared_screen.append(1))

        async def ask_choice(self, prompt, choices, **kw):
            seen_choices.extend(choices)
            return s1.id

    app.input_layer = PickerLayer()
    await dispatch("/resume", app)

    by_id = {c.value: c.description for c in seen_choices}
    assert "12 則訊息" in by_id[s1.id] and "user turn 1 topic" in by_id[s1.id]
    assert "0 則訊息（已清空）" in by_id[s2.id]

    assert cleared_screen == [1], "Resuming a non-empty session should clear fullscreen transcript first"
    out = buf.getvalue()
    # Last 4 turns (turns 3..6) are replayed, turn 1 & 2 omitted
    assert "user turn 1 topic" not in out
    assert "user turn 3 topic" in out and "assistant reply 6" in out
    assert RECAP_RESUME_HINT in out


# ---- 9. /memory Command (SHA-256 verify/rehash) & Live /context Per-Scope Counts ----------------------


@pytest.mark.asyncio
async def test_memory_command_lifecycle_and_live_context_per_scope_counts(tmp_path: Path):
    home = tmp_path / "home"
    app, buf = _make_empty_app(tmp_path, home=home)
    proj_store, user_store = app.agent.services.project.memory_stores

    # Initial /context shows 0 for both scopes
    await dispatch("/context", app)
    assert buf.getvalue().count("0 個主題") == 2

    # Write memories mid-session, INCLUDING a same-named file in both scopes to prove no undercounting!
    write_memory_checked(
        proj_store, "prefs.md",
        "---\nname: Project Prefs\ndescription: project-level preference\ntype: project\n---\nUse pytest.\n",
    )
    write_memory_checked(
        proj_store, "deploy.md",
        "---\nname: Deploy Steps\ndescription: staging deploy notes\ntype: reference\n---\nRun make deploy.\n",
    )
    write_memory_checked(
        user_store, "prefs.md",
        "---\nname: User Prefs\ndescription: global user preference\ntype: user\n---\nReply concisely.\n",
    )

    # /context immediately shows 2 project topics & 1 user topic (even though 'prefs.md' overlaps across scopes!)
    buf.truncate(0)
    buf.seek(0)
    await dispatch("/context", app)
    ctx_out = buf.getvalue()
    assert "2 個主題" in ctx_out and "1 個主題" in ctx_out

    # /memory list shows both stores with SHA-256 相符
    buf.truncate(0)
    buf.seek(0)
    await dispatch("/memory", app)
    list_out = buf.getvalue()
    assert "Project Prefs" in list_out and "User Prefs" in list_out and "相符" in list_out

    # /memory show prints body and SHA-256 digest
    buf.truncate(0)
    buf.seek(0)
    await dispatch("/memory show deploy.md", app)
    show_out = buf.getvalue()
    assert "Run make deploy." in show_out and "SHA-256" in show_out

    # Tamper externally -> /memory verify detects modified; /memory rehash accepts it
    (proj_store.root / "deploy.md").write_text(
        "---\nname: Deploy Steps\ndescription: tampered\ntype: reference\n---\nExternal edit.\n",
        encoding="utf-8",
    )
    buf.truncate(0)
    buf.seek(0)
    await dispatch("/memory verify", app)
    verify_out = buf.getvalue()
    assert "deploy.md" in verify_out and "外部修改" in verify_out

    buf.truncate(0)
    buf.seek(0)
    await dispatch("/memory rehash", app)
    assert verify_memory_hashes(proj_store).ok is True

    buf.truncate(0)
    buf.seek(0)
    await dispatch("/memory verify", app)
    assert "全部相符" in buf.getvalue()

    # Ambiguous delete across both scopes prompts for --scope; --scope user deletes only user copy
    res_ambig = await dispatch("/memory delete prefs.md", app)
    assert res_ambig.error is True
    res_del = await dispatch("/memory delete prefs.md --scope user", app)
    assert not res_del.error
    assert not (user_store.root / "prefs.md").exists()
    assert (proj_store.root / "prefs.md").exists()

    # /context immediately reflects deletion (user back to 0, project still 2)
    buf.truncate(0)
    buf.seek(0)
    await dispatch("/context", app)
    ctx_after = buf.getvalue()
    assert "2 個主題" in ctx_after and "0 個主題" in ctx_after
