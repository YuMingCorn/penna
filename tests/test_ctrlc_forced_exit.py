"""Wave 3 verification: universal Ctrl+C responsiveness across all TUI/CLI states
and <= 1.5s forced-exit guarantee (terminal restore, WAL fsync, ProcessTree kill, os._exit(130)).
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import textwrap
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from prompt_toolkit.data_structures import Size
from prompt_toolkit.history import InMemoryHistory
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.input.vt100_parser import Vt100Parser
from prompt_toolkit.keys import Keys
from prompt_toolkit.output.color_depth import ColorDepth
from prompt_toolkit.output.vt100 import Vt100_Output

from penna.cli import app as cli_app
from penna.cli import launch
from penna.cli.bootstrap import BootstrapState
from penna.cli.keymap import KITTY_KEYS_OFF, KITTY_KEYS_ON, install_vt_parser_guard, kitty_key
from penna.cli.screen import CANCEL_ESCALATE_NOTICE, SHUTDOWN_NOTICE, FullScreen
from penna.cli.term import BSU, ESU
from penna.cli.tui_state import Focus
from penna.context.config import Config
from penna.context.project import ProjectContext
from penna.context.session import Session
from penna.runtime import events as ev

from .agent_factory import make_agent
from .helpers.screen import Harness, until
from .helpers.screen_term import ALT_OFF, ALT_ON, CURSOR_SHOW, Terminal, assert_restored
from .helpers.shell_terminate import alive


# ---- 1. VT decoding: Kitty uppercase Ctrl+C & xterm modifyOtherKeys --------


@pytest.mark.parametrize("seq", [
    "\x1b[99;5u",      # Kitty lowercase Ctrl+C
    "\x1b[67;5u",      # Kitty uppercase Ctrl+C
    "\x1b[67;69u",     # Kitty uppercase Ctrl+C with CapsLock bit (64)
])
def test_kitty_key_decodes_ctrl_c_variants(seq: str):
    assert kitty_key(seq) is Keys.ControlC


def test_kitty_key_does_not_map_ctrl_shift_c_to_ctrl_c():
    # Ctrl+Shift+C (mods=5+1=6) must not collide with Ctrl+C
    assert kitty_key("\x1b[67;6u") is Keys.Ignore


@pytest.mark.parametrize("seq", [
    "\x1b[99;5u",
    "\x1b[67;5u",
    "\x1b[27;5;99~",
    "\x1b[27;5;67~",
])
def test_vt100_parser_decodes_kitty_and_modify_other_keys_ctrl_c(seq: str):
    assert install_vt_parser_guard() is True
    seen: list[object] = []
    parser = Vt100Parser(lambda kp: seen.append(kp.key))
    parser.feed(seq)
    parser.flush()
    assert seen == [Keys.ControlC]


# ---- 2. Screen state tests -------------------------------------------------


@pytest.mark.asyncio
async def test_confirming_stop_ctrl_c_and_ctrl_d_cancel_without_leaking(tmp_path: Path):
    delivered: list[str | None] = []
    interrupted: list[int] = []
    forced: list[int] = []
    stopped: list[str] = []

    row = SimpleNamespace(name="sub1", title="sub1", status="running", stoppable=True, description="", activity="")

    async with Harness(tmp_path) as h:
        h.screen.on_submit = delivered.append
        h.screen.on_interrupt = lambda: interrupted.append(1) or True
        h.screen.on_force_exit = lambda: forced.append(1)
        h.screen.agents_fn = lambda: [row]
        h.screen.agent_stop = lambda name: stopped.append(name) or True

        # Enter bottom panel -> press x to enter confirming_stop -> cancel with Ctrl+C (Kitty uppercase)
        h.keys("\x1b[B")
        await until(lambda: h.screen._agent_sel == "sub1")
        h.keys("x")
        await until(lambda: h.screen._agent_confirm_stop == "sub1")

        h.keys("\x1b[67;5u")
        await until(lambda: h.screen._agent_confirm_stop is None)
        assert h.screen.notice == "已取消中止"
        assert stopped == []
        assert interrupted == []
        assert forced == []
        assert delivered == []
        assert h.screen._armed is None

        # Re-enter confirming_stop -> cancel with Ctrl+D
        h.keys("x")
        await until(lambda: h.screen._agent_confirm_stop == "sub1")
        h.keys("\x04")
        await until(lambda: h.screen._agent_confirm_stop is None)
        assert h.screen.notice == "已取消中止"
        assert stopped == []
        assert interrupted == []
        assert forced == []
        assert delivered == []
        assert h.screen._armed is None


@pytest.mark.asyncio
async def test_confirming_exit_second_ctrl_c_forces_exit_and_other_keys_cancel(tmp_path: Path):
    delivered: list[str | None] = []
    forced: list[int] = []
    now = 200.0

    async with Harness(tmp_path, clock=lambda: now) as h:
        h.screen.on_submit = delivered.append
        h.screen.on_force_exit = lambda: forced.append(1)
        h.screen.live_background_count = lambda: 3

        # 1st + 2nd Ctrl+C -> confirming_exit with updated §8.1 notice
        h.keys("\x03")
        await until(lambda: "再按一次 Ctrl-C 離開" in h.screen.notice)
        now += 0.1
        h.keys("\x03")
        await until(lambda: h.screen._confirm_exit_count == 3)
        assert h.screen.notice == "尚有 3 個背景工作執行中，按 y 或 Ctrl+C 強制中止並離開，其他鍵返回"
        assert delivered == []
        assert forced == []

        # Pressing Ctrl+D returns to composer without exiting
        h.keys("\x04")
        await until(lambda: h.screen._confirm_exit_count is None)
        assert h.screen.notice == "已取消離開"
        assert delivered == []
        assert forced == []

        # Re-enter confirming_exit, then press Ctrl+C (xterm modifyOtherKeys) -> forces exit!
        now += 0.2
        h.keys("\x03")
        await until(lambda: "再按一次 Ctrl-C 離開" in h.screen.notice)
        now += 0.1
        h.keys("\x03")
        await until(lambda: h.screen._confirm_exit_count == 3)

        h.keys("\x1b[27;5;99~")
        await until(lambda: forced == [1])
        assert h.screen.forced_exit_requested is True
        assert h.screen._confirm_exit_count is None
        assert delivered == [None]


@pytest.mark.asyncio
async def test_ctrl_r_search_ctrl_c_cancels_search_and_preserves_draft(tmp_path: Path):
    delivered: list[str | None] = []
    forced: list[int] = []
    hist = InMemoryHistory()
    hist.append_string("previous command alpha")

    async with Harness(tmp_path) as h:
        h.screen.set_history(hist)
        h.screen.on_submit = delivered.append
        h.screen.on_force_exit = lambda: forced.append(1)

        h.keys("keep my draft")
        await until(lambda: h.screen.input_area.text == "keep my draft")

        # Enter reverse search with Ctrl+R and type query
        h.keys("\x12alpha")
        await until(lambda: h.screen.focus() == Focus.SEARCH)

        # Ctrl+C cancels search without clearing draft or exiting
        h.keys("\x03")
        await until(lambda: h.screen.focus() == Focus.COMPOSER)
        assert h.screen.input_area.text == "keep my draft"
        assert delivered == []
        assert forced == []
        assert h.screen._armed is None


@pytest.mark.asyncio
async def test_cancel_hang_escalation_at_half_second_and_clean_reset(tmp_path: Path):
    now = 500.0
    running = True
    interrupts: list[float] = []
    forced: list[float] = []

    async with Harness(tmp_path, clock=lambda: now) as h:
        h.screen.is_idle = lambda: not running
        h.screen.on_interrupt = lambda: interrupts.append(now) or True
        h.screen.on_force_exit = lambda: forced.append(now)

        # t=500.0: 1st Ctrl+C interrupts running request
        h.keys("\x03")
        await until(lambda: len(interrupts) == 1)
        assert h.screen.notice == "已中斷這次請求"
        assert forced == []

        # t=500.3 (< 0.5s): 2nd Ctrl+C does NOT escalate yet
        now = 500.3
        h.keys("\x03")
        await until(lambda: len(interrupts) == 2)
        assert h.screen.notice == "已中斷這次請求"
        assert forced == []

        # Request finishes cleanly -> reset_cancel_state() clears escalation tracking
        running = False
        h.screen.reset_cancel_state()

        # New request starts at t=502.0 -> 1st Ctrl+C interrupts fresh (no stale escalation)
        running = True
        now = 502.0
        h.keys("\x03")
        await until(lambda: len(interrupts) == 3)
        assert h.screen.notice == "已中斷這次請求"
        assert forced == []

        # t=502.5 (>= 0.5s): request still stuck cancelling -> escalates with notice
        now = 502.5
        h.keys("\x03")
        await until(lambda: h.screen.notice == CANCEL_ESCALATE_NOTICE)
        assert forced == []

        # t=502.6: next Ctrl+C triggers forced exit immediately
        now = 502.6
        h.keys("\x03")
        await until(lambda: len(forced) == 1)
        assert h.screen.forced_exit_requested is True


@pytest.mark.asyncio
async def test_normal_shutdown_ctrl_c_escalates_immediately_to_forced_exit(tmp_path: Path):
    forced: list[int] = []
    async with Harness(tmp_path) as h:
        h.screen.on_force_exit = lambda: forced.append(1)
        h.screen.begin_shutdown()
        assert h.screen.notice == SHUTDOWN_NOTICE

        h.keys("\x03")
        await until(lambda: forced == [1])
        assert h.screen.forced_exit_requested is True


@pytest.mark.asyncio
async def test_restore_terminal_now_is_idempotent_with_kitty_and_sync(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setenv("PENNA_KITTY_KEYS", "1")
    monkeypatch.setenv("PENNA_SYNC_OUTPUT", "1")

    term = Terminal()
    output = Vt100_Output(
        term, lambda: Size(rows=24, columns=80), term="xterm-256color",
        default_color_depth=ColorDepth.DEPTH_24_BIT, enable_cpr=False,
    )
    with create_pipe_input() as inp:
        screen = FullScreen(workdir=tmp_path, input=inp, output=output, mouse=True, guard_s=0)
        task = asyncio.create_task(screen.run())
        await until(lambda: screen.app.renderer.last_rendered_screen is not None and screen._kitty_on)
        screen.write("transcript line one\n")
        await until(lambda: screen.app.render_counter >= 2)

        # Call restore_terminal_now twice (simulating forced exit + finally cleanup)
        screen.restore_terminal_now(replay=True)
        writes_after_first = len(term.writes)
        screen.restore_terminal_now(replay=True)
        assert len(term.writes) == writes_after_first  # strictly idempotent: no duplicate codes or replay

        screen.close()
        await task

    assert_restored(term, sync=True)
    data = term.data
    assert data.rfind(KITTY_KEYS_OFF) < data.rfind(ALT_OFF), "Kitty keyboard pop must precede leaving alt-screen"
    assert data.count("transcript line one") >= 1
    # Replayed transcript appears only once after leaving alt-screen
    after_alt = data[data.rfind(ALT_OFF):]
    assert after_alt.count("transcript line one") == 1


# ---- 3. App / Launch startup & shutdown contract tests ---------------------


@pytest.mark.asyncio
async def test_live_background_count_excludes_transient_system_activities(tmp_path: Path):
    class _DummyModel:
        name = "dummy"
        base_url = "http://127.0.0.1:1/v1"

        async def resolve_name(self):
            return "dummy"

        async def probe_context_window(self):
            return 64_000

    agent = make_agent(tmp_path, _DummyModel(), session=Session.create(tmp_path, persist=False))
    # Transient system activities in agent_registry must NOT count toward exit confirmation
    for kind in ("summary", "memory", "classifier", "recall", "hook"):
        agent.services.agent_registry.start(f"{kind}-1", title=kind, background=True)
    assert cli_app.live_background_count(agent) == 0

    # A real Background Subagent DOES count
    async def sleeper():
        await asyncio.sleep(60)

    rec = await agent.services.background_tasks.submit("worker", sleeper)
    try:
        assert cli_app.live_background_count(agent) == 1
    finally:
        agent.services.background_tasks.kill(rec.id)
        await agent.services.background_tasks.shutdown()
    assert cli_app.live_background_count(agent) == 0


@pytest.mark.asyncio
async def test_startup_probe_and_mcp_cancel_immediately_on_ctrl_c_with_code_130(tmp_path: Path, monkeypatch):
    hard_exits: list[int] = []
    monkeypatch.setattr(cli_app, "_hard_exit", lambda code: hard_exits.append(code))

    probe_started = asyncio.Event()

    class _HangingProbeModel:
        name = "hanging"
        base_url = "http://127.0.0.1:1/v1"

        async def resolve_name(self):
            probe_started.set()
            await asyncio.sleep(30)
            return "hanging"

        async def probe_context_window(self):
            await asyncio.sleep(30)
            return 64_000

    cfg = Config.from_env()
    cfg.workdir = tmp_path
    cfg.browser = False
    cfg.context_tokens = 64_000
    agent = make_agent(tmp_path, _HangingProbeModel(), session=Session.create(tmp_path, persist=False))
    agent.use_project(ProjectContext.load(tmp_path))
    args = SimpleNamespace(prompt=None, output_format="text", allow_memory_write=False)

    with create_pipe_input() as inp:
        term = Terminal()
        out = Vt100_Output(term, lambda: Size(rows=24, columns=80), term="xterm-256color", enable_cpr=False)
        screen = FullScreen(workdir=tmp_path, input=inp, output=out, guard_s=0)
        screen_task = asyncio.create_task(screen.run())
        await until(lambda: screen.app.renderer.last_rendered_screen is not None)

        t0 = time.perf_counter()
        session_task = asyncio.create_task(
            cli_app.run_session(args, BootstrapState.start(), screen.console, agent, cfg, screen=screen)
        )
        await asyncio.wait_for(probe_started.wait(), timeout=5.0)
        inp.send_text("\x03")
        rc = await asyncio.wait_for(session_task, timeout=2.0)
        elapsed = time.perf_counter() - t0
        await asyncio.wait_for(screen_task, timeout=2.0)

    assert rc == 130
    assert elapsed < 1.5


@pytest.mark.asyncio
async def test_normal_exit_escalates_to_forced_ctrl_c_during_slow_end_session(tmp_path: Path, monkeypatch):
    hard_exits: list[int] = []
    monkeypatch.setattr(cli_app, "_hard_exit", lambda code: hard_exits.append(code))

    end_started = asyncio.Event()
    end_cancelled = False

    class _FastModel:
        name = "fast"
        base_url = "http://127.0.0.1:1/v1"

        async def resolve_name(self):
            return "fast"

        async def probe_context_window(self):
            return 64_000

    cfg = Config.from_env()
    cfg.workdir = tmp_path
    cfg.browser = False
    cfg.context_tokens = 64_000
    agent = make_agent(tmp_path, _FastModel(), session=Session.create(tmp_path, persist=False))
    agent.use_project(ProjectContext.load(tmp_path))

    async def slow_end_session(reason: str):
        nonlocal end_cancelled
        end_started.set()
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            end_cancelled = True
            raise
        return []

    agent.end_session = slow_end_session
    args = SimpleNamespace(prompt=None, output_format="text", allow_memory_write=False)

    with create_pipe_input() as inp:
        term = Terminal()
        out = Vt100_Output(term, lambda: Size(rows=24, columns=80), term="xterm-256color", enable_cpr=False)
        screen = FullScreen(workdir=tmp_path, input=inp, output=out, guard_s=0)
        screen_task = asyncio.create_task(screen.run())
        await until(lambda: screen.app.renderer.last_rendered_screen is not None)

        session_task = asyncio.create_task(
            cli_app.run_session(args, BootstrapState.start(), screen.console, agent, cfg, screen=screen)
        )
        await until(lambda: not screen.starting_up and screen.on_submit is not None)

        # Trigger normal /exit -> enters slow end_session with SHUTDOWN_NOTICE
        inp.send_text("/exit\r")
        await asyncio.wait_for(end_started.wait(), timeout=5.0)
        assert screen.notice == SHUTDOWN_NOTICE

        # Press Ctrl+C during normal shutdown -> immediately cancels end_session & exits 130
        t0 = time.perf_counter()
        inp.send_text("\x03")
        rc = await asyncio.wait_for(session_task, timeout=2.0)
        elapsed = time.perf_counter() - t0
        await asyncio.wait_for(screen_task, timeout=2.0)

    assert rc == 130
    assert end_cancelled is True
    assert elapsed < 1.5


@pytest.mark.asyncio
async def test_launch_run_fullscreen_aborts_blocked_try_build_on_ctrl_c(tmp_path: Path, monkeypatch):
    hard_exits: list[int] = []
    monkeypatch.setattr(launch, "_hard_exit", lambda code: hard_exits.append(code))

    build_entered = asyncio.Event()
    release_build = __import__("threading").Event()

    def slow_try_build(args, console):
        build_entered.set()
        release_build.wait(timeout=3.0)
        return None

    fake_app = SimpleNamespace(try_build=slow_try_build)
    monkeypatch.setattr(launch, "_import_app", lambda: fake_app)

    with create_pipe_input() as inp:
        term = Terminal()
        out = Vt100_Output(term, lambda: Size(rows=24, columns=80), term="xterm-256color", enable_cpr=False)
        monkeypatch.setattr(
            launch, "open_screen",
            lambda workdir, boot=None: FullScreen(workdir=workdir, input=inp, output=out, guard_s=0, boot=boot),
        )
        args = SimpleNamespace(workdir=str(tmp_path))
        task = asyncio.create_task(launch.run_fullscreen(args, BootstrapState.start(), tmp_path))
        await asyncio.wait_for(build_entered.wait(), timeout=5.0)

        t0 = time.perf_counter()
        inp.send_text("\x03")
        rc = await asyncio.wait_for(task, timeout=2.0)
        elapsed = time.perf_counter() - t0
        release_build.set()

    assert rc == 130
    assert elapsed < 1.5
    assert hard_exits == [130]


# ---- 4. Real Windows subprocess <= 1.5s forced-exit proof ------------------


def test_real_subprocess_forced_exit_within_1_5s_kills_tree_restores_term_and_keeps_wal(tmp_path: Path):
    """End-to-end subprocess test executing REAL os._exit(130) with:
    - 10s-blocked non-daemon ThreadPoolExecutor worker + blocked asyncio.to_thread worker
    - real spawn_tree Win32 Job Object child + grandchild processes
    - real append-only JSONL WAL Session
    - real FullScreen Vt100_Output (Kitty keys + SyncOutput)
    Verifies: exit code 130, elapsed <= 1.5s, zero surviving child/grandchild PIDs,
    terminal restore sequence emitted, and intact JSONL WAL reloadable by Session.load().
    """
    workdir = tmp_path / "work"
    workdir.mkdir()
    term_log = tmp_path / "term_output.bin"
    info_file = tmp_path / "info.json"
    trigger_time_file = tmp_path / "trigger_t0.txt"
    repo_root = Path(__file__).resolve().parents[1]

    script = tmp_path / "forced_exit_child.py"
    script.write_text(
        textwrap.dedent(f"""\
        from __future__ import annotations

        import asyncio
        import concurrent.futures
        import json
        import os
        import sys
        import time
        from pathlib import Path
        from types import SimpleNamespace

        sys.path.insert(0, r"{repo_root / 'src'}")
        sys.path.insert(0, r"{repo_root}")

        from prompt_toolkit.data_structures import Size
        from prompt_toolkit.input import create_pipe_input
        from prompt_toolkit.output.color_depth import ColorDepth
        from prompt_toolkit.output.vt100 import Vt100_Output

        from penna.cli import app as cli_app
        from penna.cli.bootstrap import BootstrapState
        from penna.cli.screen import FullScreen
        from penna.context.config import Config
        from penna.context.project import ProjectContext
        from penna.context.session import Session
        from penna.tools.bash import Job
        from penna.tools.shell import spawn_tree
        from tests.agent_factory import make_agent

        WORKDIR = Path(r"{workdir}")
        TERM_LOG = Path(r"{term_log}")
        INFO_FILE = Path(r"{info_file}")
        TRIGGER_FILE = Path(r"{trigger_time_file}")


        class FileTerminal:
            encoding = "utf-8"

            def __init__(self, path: Path) -> None:
                self._fh = path.open("wb")

            def write(self, s: str) -> int:
                data = s.encode("utf-8", errors="replace")
                self._fh.write(data)
                return len(s)

            def flush(self) -> None:
                self._fh.flush()
                try:
                    os.fsync(self._fh.fileno())
                except OSError:
                    pass

            def isatty(self) -> bool:
                return True


        class FastModel:
            name = "test-model"
            base_url = "http://127.0.0.1:1/v1"

            async def resolve_name(self):
                return "test-model"

            async def probe_context_window(self):
                return 64_000


        async def main() -> int:
            os.environ["PENNA_KITTY_KEYS"] = "1"
            os.environ["PENNA_SYNC_OUTPUT"] = "1"
            os.environ.pop("NO_COLOR", None)

            # 1. Start a 10s-blocked non-daemon ThreadPoolExecutor worker AND a blocked asyncio.to_thread worker
            pool = concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix="blocked-worker")
            pool.submit(time.sleep, 10.0)
            asyncio.create_task(asyncio.to_thread(time.sleep, 10.0))

            # 2. Spawn real Win32 Job Object child + grandchild tree
            grand_code = (
                f"import os, time, pathlib; "
                f"pathlib.Path(r'{{WORKDIR / 'grand.pid'}}').write_text(str(os.getpid())); "
                f"time.sleep(30)"
            )
            parent_code = (
                f"import os, subprocess, sys, time, pathlib; "
                f"subprocess.Popen([sys.executable, '-c', {{grand_code!r}}]); "
                f"pathlib.Path(r'{{WORKDIR / 'child.pid'}}').write_text(str(os.getpid())); "
                f"time.sleep(30)"
            )
            proc, tree = await spawn_tree(
                sys.executable, "-c", parent_code,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT, stdin=asyncio.subprocess.DEVNULL,
            )
            for _ in range(200):
                if (WORKDIR / "child.pid").exists() and (WORKDIR / "grand.pid").exists():
                    break
                await asyncio.sleep(0.02)
            child_pid = int((WORKDIR / "child.pid").read_text(encoding="utf-8"))
            grand_pid = int((WORKDIR / "grand.pid").read_text(encoding="utf-8"))

            # 3. Create real append-only JSONL WAL session with messages
            session = Session.create(WORKDIR, persist=True)
            session.append({{"role": "user", "content": "hello wal"}})
            session.append({{"role": "assistant", "content": "world wal"}})

            cfg = Config.from_env()
            cfg.workdir = WORKDIR
            cfg.browser = False
            cfg.context_tokens = 64_000
            agent = make_agent(WORKDIR, FastModel(), session=session)
            agent.use_project(ProjectContext.load(WORKDIR))
            job = Job(id="bg_1", command="sleep 30", agent="lead", proc=proc, tree=tree)
            agent.services.jobs.jobs[job.id] = job

            # 4. Make end_session sleep 10s (FORCED_CTRL_C must skip it completely!)
            async def slow_end_session(reason: str):
                await asyncio.sleep(10.0)
                return []

            agent.end_session = slow_end_session

            INFO_FILE.write_text(json.dumps({{
                "session_id": session.id,
                "session_path": str(session.path),
                "child_pid": child_pid,
                "grand_pid": grand_pid,
            }}), encoding="utf-8")

            term = FileTerminal(TERM_LOG)
            output = Vt100_Output(
                term, lambda: Size(rows=24, columns=80), term="xterm-256color",
                default_color_depth=ColorDepth.DEPTH_24_BIT, enable_cpr=False,
            )
            with create_pipe_input() as inp:
                screen = FullScreen(workdir=WORKDIR, input=inp, output=output, mouse=True, guard_s=0)
                screen_task = asyncio.create_task(screen.run())
                while screen.app.renderer.last_rendered_screen is None or not screen._kitty_on:
                    await asyncio.sleep(0.01)
                screen.write("hello-forced-exit-transcript\\n")
                await asyncio.sleep(0.05)

                args = SimpleNamespace(prompt=None, output_format="text", allow_memory_write=False)

                async def drive_ctrl_c() -> None:
                    while screen.starting_up or screen.live_background_count is None:
                        await asyncio.sleep(0.01)
                    await asyncio.sleep(0.05)
                    # 1st + 2nd Kitty uppercase Ctrl+C -> confirming_exit (live job = 1)
                    inp.send_text("\\x1b[67;5u")
                    while "再按一次" not in screen.notice:
                        await asyncio.sleep(0.01)
                    inp.send_text("\\x1b[67;5u")
                    while screen._confirm_exit_count != 1:
                        await asyncio.sleep(0.01)
                    # Record wall-clock timestamp right when user triggers final forced-exit Ctrl+C
                    TRIGGER_FILE.write_text(repr(time.perf_counter()), encoding="utf-8")
                    inp.send_text("\\x1b[67;5u")

                driver = asyncio.create_task(drive_ctrl_c())
                rc = await cli_app.run_session(args, BootstrapState.start(), screen.console, agent, cfg, screen=screen)
                await driver
                await screen_task
                return rc


        if __name__ == "__main__":
            sys.exit(asyncio.run(main()))
        """),
        encoding="utf-8",
    )

    env = {**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}
    proc = subprocess.Popen(
        [sys.executable, str(script)],
        cwd=str(workdir),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        # Wait for the trigger timestamp file to appear, then measure exit latency from that moment
        deadline = time.perf_counter() + 15.0
        while not trigger_time_file.exists() and proc.poll() is None and time.perf_counter() < deadline:
            time.sleep(0.01)
        t_trigger = time.perf_counter()
        rc = proc.wait(timeout=10.0)
        elapsed_from_trigger = time.perf_counter() - t_trigger
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5.0)

    stderr = (proc.stderr.read() if proc.stderr else b"").decode("utf-8", "replace")
    assert rc == 130, f"expected exit code 130, got {rc}; stderr={stderr[-1500:]}"
    assert elapsed_from_trigger <= 1.5, f"forced exit took {elapsed_from_trigger:.3f}s (> 1.5s)"

    info = json.loads(info_file.read_text(encoding="utf-8"))
    child_pid, grand_pid = info["child_pid"], info["grand_pid"]
    # Give OS a tiny moment to reap terminated handles, then verify ZERO survivors
    for _ in range(20):
        if not alive(child_pid) and not alive(grand_pid):
            break
        time.sleep(0.02)
    assert not alive(child_pid), f"child PID {child_pid} survived forced exit"
    assert not alive(grand_pid), f"grandchild PID {grand_pid} survived forced exit"

    # Verify terminal restore sequences emitted cleanly before os._exit(130)
    term_data = term_log.read_bytes().decode("utf-8", errors="replace")
    assert 0 <= term_data.rfind(ALT_ON) < term_data.rfind(ALT_OFF), "alt-screen was not left"
    assert 0 <= term_data.rfind(KITTY_KEYS_ON) < term_data.rfind(KITTY_KEYS_OFF), "Kitty keys not popped"
    assert term_data.rfind(KITTY_KEYS_OFF) < term_data.rfind(ALT_OFF), "Kitty pop must precede alt-screen leave"
    assert CURSOR_SHOW in term_data[term_data.rfind(ALT_OFF) - 200:], "cursor not restored"
    assert 0 <= term_data.rfind(BSU) < term_data.rfind(ESU), "SyncOutput ESU not emitted"
    assert "hello-forced-exit-transcript" in term_data[term_data.rfind(ALT_OFF):], "transcript not replayed"

    # Verify append-only JSONL WAL is intact and reloadable via Session.load()
    reloaded = Session.load(workdir, info["session_id"])
    assert not reloaded.recovery.warnings
    contents = [(m.get("role"), m.get("content")) for m in reloaded.messages]
    assert ("user", "hello wal") in contents
    assert ("assistant", "world wal") in contents
