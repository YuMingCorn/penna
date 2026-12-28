"""Zero-mock regression tests for CLI contracts, TUI exit handling, subcommand help, and plugin/plugins aliasing."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from tests.e2e.harness import ScriptedModelServer, say
from tests.terminal.driver import TerminalSession, require_backend
from tests.terminal.penna_app import penna_env


def _isolated_env(home: Path, *, unset_home: bool = False, penna_home_override: Path | None = None,
                  fallback_root: Path | None = None) -> dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.upper().startswith(("AGENT_", "PENNA_", "OPENAI_", "ANTHROPIC_", "GEMINI_", "NO_COLOR"))
        and k.upper() not in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY")
    }
    env.update(PYTHONUTF8="1", PYTHONIOENCODING="utf-8", AGENT_BROWSER="false")
    if unset_home:
        for key in ("HOME", "USERPROFILE", "HOMEDRIVE", "HOMEPATH", "PENNA_HOME",
                    "LOCALAPPDATA", "APPDATA", "XDG_CONFIG_HOME"):
            env.pop(key, None)
        if fallback_root is not None:
            fallback_root.mkdir(parents=True, exist_ok=True)
            env.update(LOCALAPPDATA=str(fallback_root), TMP=str(fallback_root), TEMP=str(fallback_root))
    else:
        home.mkdir(parents=True, exist_ok=True)
        ph = penna_home_override if penna_home_override is not None else (home / ".penna")
        env.update(HOME=str(home), USERPROFILE=str(home), PENNA_HOME=str(ph))
    return env


def _run_penna(
    args: list[str],
    *,
    cwd: Path,
    home: Path,
    unset_home: bool = False,
    penna_home_override: Path | None = None,
    fallback_root: Path | None = None,
    timeout: float = 20.0,
) -> subprocess.CompletedProcess[str]:
    cwd.mkdir(parents=True, exist_ok=True)
    return subprocess.run(
        [sys.executable, "-m", "penna", *args],
        cwd=cwd,
        env=_isolated_env(home, unset_home=unset_home, penna_home_override=penna_home_override,
                          fallback_root=fallback_root),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )


def _assert_no_traceback(proc: subprocess.CompletedProcess[str]) -> None:
    combined = proc.stdout + "\n" + proc.stderr
    assert "Traceback (most recent call last)" not in combined, combined
    assert "RuntimeError:" not in combined, combined


def _make_pack(root: Path, *, name: str) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / ".claude-plugin").mkdir(parents=True, exist_ok=True)
    (root / ".claude-plugin" / "plugin.json").write_text(
        json.dumps({"name": name, "version": "1.0.0", "description": "Test pack"}),
        encoding="utf-8",
    )
    skill_dir = root / "skills" / "hello"
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text(
        "---\nname: hello\ndescription: Hello skill\n---\nSay hello.\n",
        encoding="utf-8",
    )
    return root


# ---- 1. Dual plugin & plugins CLI + slash commands --------------------------------------------------------------

@pytest.mark.parametrize("cli_cmd", ["plugin", "plugins"])
@pytest.mark.parametrize("verb", ["add", "install"])
def test_cli_plugin_and_plugins_both_install_manage_and_remove(tmp_path: Path, cli_cmd: str, verb: str) -> None:
    work = tmp_path / "work"
    home = tmp_path / "home"
    pack_src = _make_pack(tmp_path / "pack_src", name="dualpack")

    add_proc = _run_penna([cli_cmd, verb, str(pack_src)], cwd=work, home=home)
    assert add_proc.returncode == 0, add_proc.stderr + add_proc.stdout
    assert (home / ".penna" / "plugins" / "dualpack" / "skills" / "hello" / "SKILL.md").is_file()

    list_proc = _run_penna([cli_cmd, "list"], cwd=work, home=home)
    assert list_proc.returncode == 0
    assert "dualpack" in list_proc.stdout

    dis_proc = _run_penna([cli_cmd, "disable", "dualpack"], cwd=work, home=home)
    assert dis_proc.returncode == 0, dis_proc.stderr
    settings = json.loads((home / ".penna" / "settings.json").read_text(encoding="utf-8"))
    assert "dualpack" in settings.get("disabledPlugins", [])

    en_proc = _run_penna([cli_cmd, "enable", "dualpack"], cwd=work, home=home)
    assert en_proc.returncode == 0, en_proc.stderr

    tr_proc = _run_penna([cli_cmd, "trust", "dualpack"], cwd=work, home=home)
    assert tr_proc.returncode == 0, tr_proc.stderr
    settings2 = json.loads((home / ".penna" / "settings.json").read_text(encoding="utf-8"))
    assert "dualpack" in settings2.get("approvedPluginExec", [])

    untr_proc = _run_penna([cli_cmd, "untrust", "dualpack"], cwd=work, home=home)
    assert untr_proc.returncode == 0, untr_proc.stderr

    rm_proc = _run_penna([cli_cmd, "remove", "dualpack"], cwd=work, home=home)
    assert rm_proc.returncode == 0, rm_proc.stderr
    assert not (home / ".penna" / "plugins" / "dualpack").exists()


@pytest.mark.parametrize("slash_cmd", ["/plugin", "/plugins"])
@pytest.mark.parametrize("verb", ["add", "install"])
def test_slash_plugin_and_plugins_both_install_enable_trust_and_remove(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, slash_cmd: str, verb: str
) -> None:
    from rich.console import Console

    from penna.cli.app import _attr, build
    from penna.cli.args import parse_args
    from penna.cli.commands import App, dispatch

    work = tmp_path / "work"
    home = tmp_path / "home"
    work.mkdir()
    home.mkdir()
    pack_src = _make_pack(tmp_path / "pack_src", name="slashpack")
    for k, v in _isolated_env(home).items():
        monkeypatch.setenv(k, v)

    ns = parse_args(["--workdir", str(work), "--trust"])
    ns.restricted = False
    console = Console(highlight=False, force_terminal=False)
    agent, cfg = build(ns, console)
    app = App(
        console=console,
        agent=agent,
        renderer=_attr("Renderer")(console, workdir=cfg.workdir),
        cfg=cfg,
    )

    async def _run() -> None:
        try:
            res_add = await dispatch(f'{slash_cmd} {verb} "{pack_src.as_posix()}"', app)
            assert not res_add.error
            assert (home / ".penna" / "plugins" / "slashpack" / "skills" / "hello" / "SKILL.md").is_file()

            res_dis = await dispatch(f"{slash_cmd} disable slashpack", app)
            assert not res_dis.error
            settings = json.loads((home / ".penna" / "settings.json").read_text(encoding="utf-8"))
            assert "slashpack" in settings.get("disabledPlugins", [])

            res_en = await dispatch(f"{slash_cmd} enable slashpack", app)
            assert not res_en.error

            res_trust = await dispatch(f"{slash_cmd} trust slashpack", app)
            assert not res_trust.error
            settings2 = json.loads((home / ".penna" / "settings.json").read_text(encoding="utf-8"))
            assert "slashpack" in settings2.get("approvedPluginExec", [])

            res_rm = await dispatch(f"{slash_cmd} remove slashpack", app)
            assert not res_rm.error
            assert not (home / ".penna" / "plugins" / "slashpack").exists()
        finally:
            await agent.services.aclose()

    asyncio.run(_run())


@pytest.mark.parametrize("cli_cmd", ["plugin", "plugins"])
@pytest.mark.parametrize("sub", ["trust", "untrust", "enable", "disable"])
def test_plugin_subcommand_rejects_invalid_prefix_cleanly(tmp_path: Path, cli_cmd: str, sub: str) -> None:
    work = tmp_path / "work"
    home = tmp_path / "home"
    proc = _run_penna([cli_cmd, sub, "../../evil"], cwd=work, home=home)
    assert proc.returncode == 1
    _assert_no_traceback(proc)
    settings_path = home / ".penna" / "settings.json"
    if settings_path.exists():
        assert "../../evil" not in settings_path.read_text(encoding="utf-8")


# ---- 2. Fullscreen --tui double Ctrl+C & startup Ctrl+C (real ConPTY/PTY) ----------------------------------------

@pytest.mark.parametrize("gap_s", [0.25, 0.6])
def test_tui_double_ctrl_c_idle_exits_130_without_executor_crash(tmp_path: Path, gap_s: float) -> None:
    require_backend()
    home = tmp_path / "home"
    work = tmp_path / "work"
    home.mkdir()
    work.mkdir()
    env = penna_env(home)
    argv = [sys.executable, "-m", "penna", "--tui", "--trust", "--workdir", str(work),
            "--base-url", "http://127.0.0.1:1/v1", "--model", "dummy"]
    with TerminalSession.start(argv, env, work, rows=30, cols=100) as term:
        term.wait_for("Welcome to penna", 20)
        time.sleep(0.3)
        term.send("\x03")
        time.sleep(gap_s)
        term.send("\x03")
        t0 = time.monotonic()
        rc = term.wait_exit(5.0)
        elapsed = time.monotonic() - t0
        assert rc == 130, f"Expected 130, got {rc}; raw={term.raw[-1000:]!r}"
        assert elapsed < 5.0
        assert "Traceback" not in term.raw, term.raw[-2000:]
        assert "Executor shutdown has been called" not in term.raw, term.raw[-2000:]


def test_tui_startup_ctrl_c_exits_130_without_executor_crash(tmp_path: Path) -> None:
    require_backend()
    home = tmp_path / "home"
    work = tmp_path / "work"
    home.mkdir()
    work.mkdir()
    env = penna_env(home)
    argv = [sys.executable, "-m", "penna", "--tui", "--trust", "--workdir", str(work)]
    with TerminalSession.start(argv, env, work, rows=30, cols=100) as term:
        term.wait_until(lambda: "\x1b[?1049h" in term.raw, 15, "alternate screen entered")
        term.send("\x03")
        time.sleep(0.15)
        try:
            term.send("\x03")
        except (EOFError, OSError):
            pass  # First Ctrl+C may already have exited cleanly with rc=130 during early startup
        rc = term.wait_exit(5.0)
        expected_rcs = (130, 0xC000013A) if sys.platform == "win32" else (130,)
        assert rc in expected_rcs, f"Expected {expected_rcs}, got {rc}; raw={term.raw[-1000:]!r}"
        assert "\x1b[?1049l" in term.raw, f"Terminal alternate screen was not restored; raw={term.raw[-1000:]!r}"
        assert "Traceback" not in term.raw, term.raw[-2000:]
        assert "Executor shutdown has been called" not in term.raw, term.raw[-2000:]


def test_early_startup_frame_restores_alt_screen_on_flush_interrupt(monkeypatch: pytest.MonkeyPatch) -> None:
    """If KeyboardInterrupt arrives mid-flush after writing alt-screen enter, leave sequence is still emitted."""
    import penna.cli.launch as launch_mod

    written: list[str] = []
    flushes = 0

    class _FakeStdout:
        def isatty(self) -> bool:
            return True

        def fileno(self) -> int:
            return 1

        def write(self, data: str) -> int:
            written.append(data)
            return len(data)

        def flush(self) -> None:
            nonlocal flushes
            flushes += 1
            if flushes == 1:
                raise KeyboardInterrupt

    monkeypatch.setattr(launch_mod.sys, "stdout", _FakeStdout())
    monkeypatch.setattr(launch_mod, "_stdout_supports_vt", lambda: True)
    monkeypatch.setattr(launch_mod.os, "get_terminal_size", lambda _fd=1: os.terminal_size((80, 24)))
    with pytest.raises(KeyboardInterrupt):
        launch_mod._emit_early_startup_frame()
    combined = "".join(written)
    assert "\x1b[?1049h" in combined
    assert "\x1b[?1049l" in combined


# ---- 3. Subcommand --help (zero disk writes, exit 0) + read-only config list -----------------------------------

@pytest.mark.parametrize(
    ("subcmd", "expected_token"),
    [
        (["config", "--help"], "config"),
        (["config", "-h"], "config"),
        (["skills", "--help"], "skills"),
        (["skills", "-h"], "skills"),
        (["plugin", "--help"], "plugin"),
        (["plugin", "-h"], "plugin"),
        (["plugins", "--help"], "plugins"),
        (["plugins", "-h"], "plugins"),
        (["setup", "--help"], "setup"),
        (["setup", "-h"], "setup"),
        (["trace", "--help"], "trace export"),
        (["trace", "-h"], "trace export"),
    ],
)
def test_subcommand_help_exits_zero_and_writes_no_settings(
    tmp_path: Path, subcmd: list[str], expected_token: str
) -> None:
    work = tmp_path / "work"
    home = tmp_path / "home"
    proc = _run_penna(subcmd, cwd=work, home=home)
    assert proc.returncode == 0, proc.stderr
    assert expected_token in proc.stdout
    assert not (home / ".penna" / "settings.json").exists()
    _assert_no_traceback(proc)


def test_config_list_does_not_mutate_schema_invalid_settings(tmp_path: Path) -> None:
    work = tmp_path / "work"
    home = tmp_path / "home"
    penna_dir = home / ".penna"
    penna_dir.mkdir(parents=True)
    raw = '{"permissions": "allow_all", "hooks": true}\n'
    settings_file = penna_dir / "settings.json"
    settings_file.write_text(raw, encoding="utf-8")

    proc = _run_penna(["config", "list"], cwd=work, home=home)
    assert proc.returncode == 0, proc.stderr
    assert settings_file.read_text(encoding="utf-8") == raw


# ---- 4. penna setup / --init + NoModelConfiguredError JSON contract + base_url validation ----------------------

def test_setup_with_base_url_and_model_produces_working_lead_node(tmp_path: Path) -> None:
    work = tmp_path / "work"
    home = tmp_path / "home"
    work.mkdir()
    with ScriptedModelServer([say("OK")]) as server:
        init_proc = _run_penna(
            ["setup", "--base-url", server.base_url, "--model", "setup-test-model"],
            cwd=work,
            home=home,
        )
        assert init_proc.returncode == 0, init_proc.stderr + init_proc.stdout
        run_proc = _run_penna(
            ["-p", "Reply OK", "--trust", "--output-format", "json"],
            cwd=work,
            home=home,
        )
        assert run_proc.returncode == 0, run_proc.stderr + run_proc.stdout
        payload = json.loads(run_proc.stdout.strip())
        assert payload["ok"] is True
        assert payload["result"] == "OK"
        assert len(server.requests) == 1


@pytest.mark.parametrize("fmt", ["json", "stream-json"])
def test_no_model_configured_emits_valid_json_error(tmp_path: Path, fmt: str) -> None:
    work = tmp_path / "work"
    home = tmp_path / "home"
    proc = _run_penna(["-p", "hi", "--trust", "--output-format", fmt], cwd=work, home=home)
    assert proc.returncode == 1
    _assert_no_traceback(proc)
    lines = [json.loads(line) for line in proc.stdout.strip().splitlines() if line.strip()]
    assert lines, f"Expected JSON error output, got stdout={proc.stdout!r}, stderr={proc.stderr!r}"
    if fmt == "json":
        assert lines[-1]["ok"] is False
        assert lines[-1]["error"]
    else:
        assert any(obj.get("type") == "error" and obj.get("message") for obj in lines)


@pytest.mark.parametrize("bad_url", ["file:///C:/Windows/win.ini", "not-a-url://??", "ftp://example.com/v1", "http://", ""])
def test_init_and_config_set_reject_invalid_base_url(tmp_path: Path, bad_url: str) -> None:
    work = tmp_path / "work"
    home_init = tmp_path / "home_init"
    init_proc = _run_penna(["--init", "--base-url", bad_url], cwd=work, home=home_init)
    assert init_proc.returncode == 1
    assert not (home_init / ".penna" / "settings.json").exists()
    _assert_no_traceback(init_proc)

    home_cfg = tmp_path / "home_cfg"
    (home_cfg / ".penna").mkdir(parents=True)
    cfg_file = home_cfg / ".penna" / "settings.json"
    cfg_file.write_text('{"model": {"base_url": "http://127.0.0.1:8080/v1"}}\n', encoding="utf-8")
    before = cfg_file.read_text(encoding="utf-8")
    cfg_proc = _run_penna(["config", "set", "base_url", bad_url, "--scope", "user"], cwd=work, home=home_cfg)
    assert cfg_proc.returncode == 1
    assert cfg_file.read_text(encoding="utf-8") == before
    _assert_no_traceback(cfg_proc)


# ---- 5. Missing HOME/USERPROFILE & unwritable/regular-file PENNA_HOME ------------------------------------------

@pytest.mark.parametrize(
    ("argv", "allowed_rcs"),
    [
        (["-p", "hi"], (1,)),
        (["-p", "hi", "--output-format", "json"], (1,)),
        (["setup"], (0, 1)),
        (["config", "list"], (0, 1)),
        (["plugin", "list"], (0, 1)),
        (["--workdir", "~/missing_home_sub", "-p", "hi", "--output-format", "json"], (1, 2)),
    ],
)
def test_missing_home_env_handles_startup_cleanly_without_traceback(
    tmp_path: Path, argv: list[str], allowed_rcs: tuple[int, ...]
) -> None:
    work = tmp_path / "work"
    fallback = tmp_path / "fallback_appdata"
    proc = _run_penna(argv, cwd=work, home=tmp_path / "unused", unset_home=True, fallback_root=fallback)
    assert proc.returncode in allowed_rcs, proc.stderr + proc.stdout
    _assert_no_traceback(proc)
    if "json" in argv:
        payload = json.loads(proc.stdout.strip())
        assert payload["ok"] is False
        assert payload["error"]


@pytest.mark.parametrize(
    "argv",
    [
        ["-p", "hi"],
        ["-p", "hi", "--output-format", "json"],
        ["setup"],
        ["config", "list"],
        ["plugin", "list"],
    ],
)
def test_regular_file_penna_home_exits_1_without_traceback(tmp_path: Path, argv: list[str]) -> None:
    work = tmp_path / "work"
    file_home = tmp_path / "penna_is_a_file"
    file_home.write_text("not a directory", encoding="utf-8")
    proc = _run_penna(argv, cwd=work, home=tmp_path / "unused", penna_home_override=file_home)
    assert proc.returncode == 1
    _assert_no_traceback(proc)
    if "json" in argv:
        payload = json.loads(proc.stdout.strip())
        assert payload["ok"] is False
        assert payload["error"]


# ---- 6. --workdir validation, conflicting flags, try_build JSON errors & 5KB --effort truncation ---------------

def test_workdir_rejects_nonexistent_and_regular_file_with_exit_2_and_json_envelope(tmp_path: Path) -> None:
    cwd = tmp_path / "cwd"
    home = tmp_path / "home"
    missing = tmp_path / "does_not_exist"
    reg_file = tmp_path / "regular.txt"
    reg_file.write_text("hello", encoding="utf-8")

    for bad in (missing, reg_file):
        p_text = _run_penna(["--workdir", str(bad), "-p", "hi"], cwd=cwd, home=home)
        assert p_text.returncode == 2
        _assert_no_traceback(p_text)

        p_json = _run_penna(["--workdir", str(bad), "-p", "hi", "--output-format", "json"], cwd=cwd, home=home)
        assert p_json.returncode == 2
        payload = json.loads(p_json.stdout.strip())
        assert payload["ok"] is False
        assert payload["error"]
    assert not (home / ".penna" / "projects").exists()


@pytest.mark.parametrize(
    "argv",
    [
        ["--continue", "--resume", "abc"],
        ["--tui", "--no-tui"],
        ["--no-tui", "--tui"],
        ["--init", "-p", "hi"],
        ["--init", "--continue"],
        ["--init", "--resume", "abc"],
        ["setup", "-p", "hi"],
    ],
)
def test_conflicting_cli_flags_exit_2(tmp_path: Path, argv: list[str]) -> None:
    proc = _run_penna(argv, cwd=tmp_path / "work", home=tmp_path / "home")
    assert proc.returncode == 2
    _assert_no_traceback(proc)


def test_try_build_error_and_huge_effort_echo_truncated_in_json_and_text_modes(tmp_path: Path) -> None:
    work = tmp_path / "work"
    home = tmp_path / "home"

    res_resume = _run_penna(
        ["-p", "hi", "--trust", "--resume", "nonexistent-session-id", "--output-format", "json"],
        cwd=work,
        home=home,
    )
    assert res_resume.returncode == 2
    _assert_no_traceback(res_resume)
    resume_json = json.loads(res_resume.stdout.strip())
    assert resume_json["ok"] is False
    assert resume_json["error"]

    huge_effort = "x" * 5000
    res_eff_json = _run_penna(
        ["-p", "hi", "--trust", "--effort", huge_effort, "--output-format", "json"],
        cwd=work,
        home=home,
    )
    assert res_eff_json.returncode == 2
    _assert_no_traceback(res_eff_json)
    eff_json = json.loads(res_eff_json.stdout.strip())
    assert eff_json["ok"] is False
    assert len(eff_json["error"]) < 300
    assert "x" * 100 not in eff_json["error"]

    res_eff_text = _run_penna(
        ["-p", "hi", "--trust", "--effort", huge_effort],
        cwd=work,
        home=home,
    )
    assert res_eff_text.returncode == 2
    _assert_no_traceback(res_eff_text)
    assert len(res_eff_text.stderr) < 300
    assert "x" * 100 not in res_eff_text.stderr


@pytest.mark.skipif(sys.platform != "win32", reason="Windows-only _Win32Handles teardown race")
def test_safe_win32_handles_ignores_queued_ready_after_remove_and_executor_shutdown() -> None:
    import ctypes

    from prompt_toolkit.input.win32 import _Win32Handles, create_win32_event

    from penna.cli.lifecycle import drain_default_executor
    from penna.cli.screen.fullscreen import install_safe_win32_handles

    class _FakeWin32Input:
        def __init__(self) -> None:
            self.win32_handles = _Win32Handles()

    inp = _FakeWin32Input()
    assert install_safe_win32_handles(inp) is True
    assert install_safe_win32_handles(inp) is False

    async def _scenario() -> tuple[list[int], list[str]]:
        loop = asyncio.get_running_loop()
        errors: list[str] = []
        loop.set_exception_handler(lambda _loop, ctx: errors.append(str(ctx.get("exception") or ctx.get("message"))))
        called: list[int] = []
        ev = create_win32_event()
        try:
            inp.win32_handles.add_win32_handle(ev, lambda: called.append(1))
            # Signal handle and hold the loop thread briefly so wait() queues ready() via call_soon_threadsafe.
            ctypes.windll.kernel32.SetEvent(ev)
            time.sleep(0.03)
            # Detach handle and shut down the default executor in the same turn, before ready() executes.
            inp.win32_handles.remove_win32_handle(ev)
            await drain_default_executor(loop, timeout_s=0.1)
            await asyncio.sleep(0)
        finally:
            ctypes.windll.kernel32.CloseHandle(ev)
        return called, errors

    called, errors = asyncio.run(_scenario())
    assert errors == [], errors
    assert called == []


@pytest.mark.skipif(sys.platform != "win32", reason="Windows-only _Win32Handles teardown race")
def test_safe_win32_handles_delivers_live_event_and_survives_shutdown_during_callback() -> None:
    import ctypes

    from prompt_toolkit.input.win32 import _Win32Handles, create_win32_event

    from penna.cli.lifecycle import drain_default_executor
    from penna.cli.screen.fullscreen import install_safe_win32_handles

    class _FakeWin32Input:
        def __init__(self) -> None:
            self.win32_handles = _Win32Handles()

    inp = _FakeWin32Input()
    assert install_safe_win32_handles(inp) is True

    async def _scenario() -> tuple[int, list[str]]:
        loop = asyncio.get_running_loop()
        errors: list[str] = []
        loop.set_exception_handler(lambda _loop, ctx: errors.append(str(ctx.get("exception") or ctx.get("message"))))
        got = asyncio.Event()
        count = 0
        ev = create_win32_event()

        def _on_ready() -> None:
            nonlocal count
            count += 1
            ctypes.windll.kernel32.ResetEvent(ev)
            got.set()

        try:
            inp.win32_handles.add_win32_handle(ev, _on_ready)
            ctypes.windll.kernel32.SetEvent(ev)
            await asyncio.wait_for(got.wait(), timeout=2.0)
            inp.win32_handles.remove_win32_handle(ev)
            await drain_default_executor(loop, timeout_s=0.1)
        finally:
            ctypes.windll.kernel32.CloseHandle(ev)
        return count, errors

    count, errors = asyncio.run(_scenario())
    assert errors == [], errors
    assert count >= 1


def test_launch_defers_sigint_during_asyncio_import_and_restores_handler(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import builtins
    import signal

    from penna.cli import launch
    from penna.cli.bootstrap import BootstrapState

    real_import = builtins.__import__
    prev_calls: list[int] = []
    interrupted_calls: list[bool] = []
    left_frame: list[bool] = []
    saw_deferred_handler: list[bool] = []

    def _prev_handler(signum: int, _frame: object) -> None:
        prev_calls.append(signum)

    def _fake_exit_interrupted(*, force: bool = False) -> None:
        interrupted_calls.append(force)
        raise SystemExit(130)

    def _import_with_sigint(
        name: str,
        globals_: dict[str, object] | None = None,
        locals_: dict[str, object] | None = None,
        fromlist: tuple[str, ...] = (),
        level: int = 0,
    ) -> object:
        if name == "asyncio":
            active = signal.getsignal(signal.SIGINT)
            saw_deferred_handler.append(active is not _prev_handler and callable(active))
            if callable(active):
                active(signal.SIGINT, None)
        return real_import(name, globals_, locals_, fromlist, level)

    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.setattr(launch, "wants_fullscreen", lambda _args: True)
    monkeypatch.setattr(launch, "_fast_is_trusted", lambda _wd: True)
    monkeypatch.setattr(launch, "_dotenv_may_set_agent_tui", lambda _wd, _r: False)
    monkeypatch.setattr(launch, "_emit_early_startup_frame", lambda: True)
    monkeypatch.setattr(launch, "_leave_early_startup_frame", lambda: left_frame.append(True))
    monkeypatch.setattr(launch, "setup_windows_console", lambda: None)
    monkeypatch.setattr(launch, "restore_windows_console", lambda: None)
    monkeypatch.setattr(launch, "_exit_interrupted", _fake_exit_interrupted)
    monkeypatch.setattr(builtins, "__import__", _import_with_sigint)

    old = signal.getsignal(signal.SIGINT)
    signal.signal(signal.SIGINT, _prev_handler)
    try:
        with pytest.raises(SystemExit) as exc_info:
            launch.main(["--tui", "--trust", "--workdir", str(work)], boot=BootstrapState.start())
        assert exc_info.value.code == 130
        assert saw_deferred_handler == [True]
        assert prev_calls == []
        assert interrupted_calls == [False]
        assert left_frame == [True]
        assert signal.getsignal(signal.SIGINT) is _prev_handler
    finally:
        signal.signal(signal.SIGINT, old)


def test_posix_pty_backend_wraps_argv_with_ctty_bootstrap() -> None:
    from tests.terminal.driver import _posix_ctty_argv

    argv = ["python3", "-m", "penna", "--tui"]
    wrapped = _posix_ctty_argv(argv)
    assert wrapped[:3] == [sys.executable, "-S", "-c"]
    assert "TIOCSCTTY" in wrapped[3]
    assert "os.execvp" in wrapped[3]
    assert wrapped[4:] == argv

    with pytest.raises(ValueError):
        _posix_ctty_argv([])


def test_terminal_session_delivers_sigint_on_cooked_ctrl_c(tmp_path: Path) -> None:
    require_backend()
    script = (
        "import signal, sys, time\n"
        "def _on_sigint(_signum, _frame):\n"
        "    print('GOT_SIGINT', flush=True)\n"
        "    raise SystemExit(130)\n"
        "signal.signal(signal.SIGINT, _on_sigint)\n"
        "print('READY', flush=True)\n"
        "time.sleep(10)\n"
    )
    argv = [sys.executable, "-u", "-c", script]
    with TerminalSession.start(argv, dict(os.environ), tmp_path, rows=24, cols=80) as term:
        term.wait_for("READY", 10.0)
        term.send("\x03")
        rc = term.wait_exit(5.0)
        assert "GOT_SIGINT" in term.raw, term.raw[-1000:]
        assert rc == 130, f"Expected 130, got {rc}; raw={term.raw[-1000:]!r}"


def test_run_fullscreen_handles_sigint_during_open_screen_and_restores_handler(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import argparse
    import signal
    from collections.abc import Callable

    from penna.cli import launch
    from penna.cli.bootstrap import BootstrapState, EarlyFrameHandoff

    prev_calls: list[int] = []
    events: list[str] = []

    def _prev_handler(signum: int, _frame: object) -> None:
        prev_calls.append(signum)

    class _FakeAfterRender:
        def add_handler(self, _handler: Callable[[object], None]) -> None:
            pass

    class _FakeApp:
        def __init__(self) -> None:
            self.after_render = _FakeAfterRender()

    class _FakeStore:
        def bind(self, _loop: asyncio.AbstractEventLoop) -> None:
            pass

    class _FakeUI:
        def __init__(self) -> None:
            self.store = _FakeStore()

    class _FakeScreen:
        def __init__(self) -> None:
            self.starting_up = False
            self.forced_exit_requested = False
            self.ui = _FakeUI()
            self.app = _FakeApp()
            self.on_force_exit: Callable[[], None] | None = None

        async def run(self) -> None:
            events.append("screen_run")

        def replay(self) -> None:
            events.append("replay")

        def close(self) -> None:
            events.append("close")

    def _open_screen_with_sigint(_workdir: Path, boot: BootstrapState | None = None) -> _FakeScreen:
        active = signal.getsignal(signal.SIGINT)
        assert active is not _prev_handler
        assert callable(active)
        active(signal.SIGINT, None)
        return _FakeScreen()

    work = tmp_path / "work"
    work.mkdir()
    handoff = EarlyFrameHandoff()
    monkeypatch.setattr(launch, "open_screen", _open_screen_with_sigint)
    monkeypatch.setattr(launch, "_leave_early_startup_frame", lambda: events.append("leave_early"))

    async def _scenario() -> int:
        rc = await launch.run_fullscreen(
            argparse.Namespace(ssh=None, trust=True, restricted=False),
            BootstrapState.start(),
            work,
            early_handoff=handoff,
        )
        # Ensure no stray cancellation was left queued on the caller task after returning 130.
        await asyncio.sleep(0)
        return rc

    old = signal.getsignal(signal.SIGINT)
    signal.signal(signal.SIGINT, _prev_handler)
    try:
        rc = asyncio.run(_scenario())
        assert rc == 130
        assert "screen_run" not in events
        assert "replay" not in events
        assert "leave_early" in events
        assert "close" in events
        assert handoff.handed_off is True
        assert prev_calls == []
        assert signal.getsignal(signal.SIGINT) is _prev_handler
    finally:
        signal.signal(signal.SIGINT, old)


def test_run_fullscreen_handles_sigint_during_async_startup_without_waiting_for_preloads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import argparse
    import signal
    import threading
    from collections.abc import Callable

    from penna.cli import launch
    from penna.cli.bootstrap import BootstrapState, EarlyFrameHandoff

    prev_calls: list[int] = []
    events: list[str] = []
    release_bg = threading.Event()
    preload_started = threading.Event()
    import_started = threading.Event()

    def _prev_handler(signum: int, _frame: object) -> None:
        prev_calls.append(signum)

    class _FakeAfterRender:
        def __init__(self) -> None:
            self._handlers: list[Callable[[object], None]] = []

        def add_handler(self, handler: Callable[[object], None]) -> None:
            self._handlers.append(handler)

        def fire(self) -> None:
            for handler in list(self._handlers):
                handler(self)

    class _FakeApp:
        def __init__(self) -> None:
            self.after_render = _FakeAfterRender()

    class _FakeStore:
        def bind(self, _loop: asyncio.AbstractEventLoop) -> None:
            pass

    class _FakeUI:
        def __init__(self) -> None:
            self.store = _FakeStore()

    class _FakeScreen:
        def __init__(self) -> None:
            self.starting_up = False
            self.forced_exit_requested = False
            self.ui = _FakeUI()
            self.app = _FakeApp()
            self.on_force_exit: Callable[[], None] | None = None
            self._stop = asyncio.Event()

        async def run(self) -> None:
            self.app.after_render.fire()
            await self._stop.wait()

        def restore_terminal_now(self, *, replay: bool = False) -> None:
            events.append(f"restore:{replay}")

        def replay(self) -> None:
            events.append("replay")

        def close(self) -> None:
            events.append("close")
            self._stop.set()

    def _slow_import_app() -> object:
        import_started.set()
        release_bg.wait(timeout=5.0)
        raise RuntimeError("should have aborted before app import completed")

    def _slow_preload(_name: str) -> None:
        preload_started.set()
        release_bg.wait(timeout=5.0)

    def _send_sigint_when_ready() -> None:
        import_started.wait(timeout=2.0)
        preload_started.wait(timeout=2.0)
        active = signal.getsignal(signal.SIGINT)
        if callable(active) and active is not _prev_handler:
            active(signal.SIGINT, None)

    work = tmp_path / "work"
    work.mkdir()
    handoff = EarlyFrameHandoff()
    monkeypatch.setattr(launch, "open_screen", lambda _wd, boot=None: _FakeScreen())
    monkeypatch.setattr(launch, "_import_app", _slow_import_app)
    monkeypatch.setattr(launch, "_preload_module", _slow_preload)
    monkeypatch.setattr(launch, "restore_windows_console", lambda: None)
    monkeypatch.setattr(launch, "flush_stdio", lambda: None)

    import penna.cli.lifecycle as lifecycle_mod

    monkeypatch.setattr(lifecycle_mod, "has_blocking_non_daemon_threads", lambda: False)

    old = signal.getsignal(signal.SIGINT)
    signal.signal(signal.SIGINT, _prev_handler)
    trigger = threading.Thread(target=_send_sigint_when_ready, daemon=True)
    trigger.start()

    async def _scenario() -> tuple[int, float]:
        t0 = time.monotonic()
        rc_local = await launch.run_fullscreen(
            argparse.Namespace(ssh=None, trust=True, restricted=False),
            BootstrapState.start(),
            work,
            early_handoff=handoff,
        )
        elapsed_local = time.monotonic() - t0
        # Unblock worker threads before asyncio.Runner.__exit__ joins the Python 3.11 default executor.
        release_bg.set()
        return rc_local, elapsed_local

    try:
        rc, elapsed = asyncio.run(_scenario())
        assert rc == 130
        assert elapsed < 2.0, f"Expected fast abort without waiting for preloads, took {elapsed:.2f}s"
        assert "restore:True" in events
        assert "close" in events
        assert prev_calls == []
        assert signal.getsignal(signal.SIGINT) is _prev_handler
    finally:
        release_bg.set()
        trigger.join(timeout=2.0)
        signal.signal(signal.SIGINT, old)
