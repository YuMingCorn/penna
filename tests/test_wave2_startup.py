"""Behavioral and import-isolation tests for Wave 2 cold startup and SCC changes."""

from __future__ import annotations

import ast
import json
import subprocess
import sys
from pathlib import Path

import pytest

from penna.cli import acp, trace_cli
from penna.cli.theme import DEFAULT_THEME, startup_theme

REPO_ROOT = Path(__file__).resolve().parents[1]


def _run_probe(code: str) -> dict[str, object]:
    proc = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(proc.stdout)  # type: ignore[no-any-return]


@pytest.mark.parametrize(
    ("env_val", "saved", "expected"),
    [
        (None, "", DEFAULT_THEME),
        (None, "sunset", "sunset"),
        (None, "FOREST", "forest"),
        (None, "unknown", DEFAULT_THEME),
        ("", "sunset", "sunset"),
        ("   ", "sunset", "sunset"),
        ("sakura", "sunset", "sakura"),
        ("SAKURA", "sunset", "sakura"),
        ("bogus", "sunset", "sunset"),
        ("bogus", "also_bogus", DEFAULT_THEME),
    ],
)
def test_startup_theme_precedence_and_fallback(
    monkeypatch: pytest.MonkeyPatch,
    env_val: str | None,
    saved: str,
    expected: str,
) -> None:
    if env_val is None:
        monkeypatch.delenv("PENNA_THEME", raising=False)
    else:
        monkeypatch.setenv("PENNA_THEME", env_val)
    assert startup_theme(saved).name == expected


def test_import_theme_skips_context_config_and_sources() -> None:
    data = _run_probe(
        "import json, sys; "
        "import penna.cli.theme; "
        "bad = sorted(m for m in sys.modules if m in ('penna.context', 'penna.context.config', 'penna.config.sources')); "
        "print(json.dumps({'bad': bad}))"
    )
    assert data["bad"] == []


@pytest.mark.parametrize("args", [[], ["-h"], ["--help"]])
def test_penna_trace_help_parity_and_isolation(args: list[str]) -> None:
    code = (
        "import io, json, sys; "
        "buf = io.StringIO(); "
        "sys.stdout = buf; "
        "rc = 0\n"
        "try:\n"
        f"    from penna.cli import main; main(['trace', *{args!r}])\n"
        "except SystemExit as e:\n"
        "    rc = e.code\n"
        "bad = sorted(m for m in sys.modules if ("
        "m == 'penna.cli.trace_cli' or m == 'rich' or m.startswith(('penna.model', 'penna.tools', 'penna.runtime'))"
        "))\n"
        "sys.__stdout__.write(json.dumps({'rc': rc, 'out': buf.getvalue(), 'bad': bad}))\n"
    )
    data = _run_probe(code)
    assert data["rc"] == 0
    assert data["out"] == trace_cli._usage_text()
    assert data["bad"] == []


@pytest.mark.parametrize("args", [["-h"], ["--help"]])
def test_penna_acp_help_parity_and_isolation(args: list[str]) -> None:
    code = (
        "import io, json, sys; "
        "buf = io.StringIO(); "
        "sys.stdout = buf; "
        "rc = 0\n"
        "try:\n"
        f"    from penna.cli import main; main(['acp', *{args!r}])\n"
        "except SystemExit as e:\n"
        "    rc = e.code\n"
        "bad = sorted(m for m in sys.modules if ("
        "m == 'penna.cli.acp' or m in ('rich', 'httpx') or m.startswith(('penna.model', 'penna.tools', 'penna.runtime'))"
        "))\n"
        "sys.__stdout__.write(json.dumps({'rc': rc, 'out': buf.getvalue(), 'bad': bad}))\n"
    )
    data = _run_probe(code)
    assert data["rc"] == 0
    assert data["out"] == acp._build_acp_parser().format_help()
    assert data["bad"] == []


def test_launch_has_no_direct_import_from_penna_cli_package() -> None:
    src = (REPO_ROOT / "src" / "penna" / "cli" / "launch.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    back_edges = [
        (node.lineno, ast.unparse(node))
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.module == "penna.cli"
    ]
    assert back_edges == []


def test_launch_serializes_command_import_before_try_build() -> None:
    src = (REPO_ROOT / "src" / "penna" / "cli" / "launch.py").read_text(encoding="utf-8")
    assert "screen.set_commands(await asyncio.to_thread(_load_commands_list))" in src
    cmd_pos = src.index("_load_commands_list")
    build_pos = src.index("app.try_build")
    assert cmd_pos < build_pos


def test_model_barrel_is_lazy_and_exports_resolve() -> None:
    data = _run_probe(
        "import json, sys; "
        "import penna.model.dialect; "
        "bad = sorted(m for m in sys.modules if m in ('penna.model.structured', 'penna.model.repetition', 'asyncio')); "
        "import penna.model as pm; "
        "cls = pm.RepetitionConfig; "
        "from penna.model.repetition import RepetitionConfig; "
        "missing = False\n"
        "try:\n    getattr(pm, 'NoSuchSymbol')\nexcept AttributeError:\n    missing = True\n"
        "print(json.dumps({'bad': bad, 'same': cls is RepetitionConfig, 'missing': missing}))"
    )
    assert data["bad"] == []
    assert data["same"] is True
    assert data["missing"] is True


def test_runtime_agent_barrel_is_lazy_and_exports_resolve() -> None:
    data = _run_probe(
        "import json, sys; "
        "import penna.runtime.agent.defs; "
        "bad = sorted(m for m in sys.modules if m in ('penna.runtime.agent.agent', 'penna.runtime.agent.wiring', "
        "'penna.runtime.core.loop', 'penna.runtime.core.executor') "
        "or m.startswith('penna.runtime.subagent')); "
        "import penna.runtime.agent as ra; "
        "rc = ra.RunConfig; "
        "from penna.runtime.agent.config import RunConfig; "
        "missing = False\n"
        "try:\n    getattr(ra, 'NoSuchSymbol')\nexcept AttributeError:\n    missing = True\n"
        "print(json.dumps({'bad': bad, 'same': rc is RunConfig, 'missing': missing}))"
    )
    assert data["bad"] == []
    assert data["same"] is True
    assert data["missing"] is True


def test_tools_files_barrel_is_lazy_and_completion_skips_heavy_imports() -> None:
    data = _run_probe(
        "import json, sys; "
        "import penna.cli.completion; "
        "bad = sorted(m for m in sys.modules if m in ("
        "'penna.tools.files.edit', 'penna.tools.files.read', 'penna.context.memory.store', 'httpx'"
        ")); "
        "import penna.tools.files as tf; "
        "fn = tf.file_tools; "
        "from penna.tools.files.toolset import file_tools; "
        "missing = False\n"
        "try:\n    getattr(tf, 'NoSuchSymbol')\nexcept AttributeError:\n    missing = True\n"
        "print(json.dumps({'bad': bad, 'same': fn is file_tools, 'missing': missing}))"
    )
    assert data["bad"] == []
    assert data["same"] is True
    assert data["missing"] is True


def test_trace_open_defers_source_sha_and_read_from_filters_rows(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from penna.context.session import Session
    from penna.trace import recorder

    called: list[str] = []

    def _boom_sha() -> str:
        called.append("called")
        return "deadbeef0000"

    monkeypatch.setattr(recorder, "_SOURCE_SHA", "")
    monkeypatch.setattr(recorder, "_SOURCE_SHA_STARTED", False)
    monkeypatch.setattr(recorder, "_schedule_source_sha", lambda: None)
    monkeypatch.setattr(recorder, "_source_sha", _boom_sha)

    traces_root = tmp_path / "traces"
    session = Session.create(tmp_path, traces_root=traces_root, trace_enabled=True)
    trace = recorder.Trace.for_session(session)
    assert trace is not None
    try:
        assert called == []
        manifest = json.loads((trace.root / "manifest.json").read_text(encoding="utf-8"))
        assert manifest["harness_source_sha"] == ""
    finally:
        trace.close(timeout=2.0)

    events_path = trace.root / "events.jsonl"
    lines = [
        json.dumps({"seq": 1, "ts": 1.0, "type": "notice", "text": "skip-me"}),
        json.dumps(
            {
                "seq": 2,
                "ts": 1.1,
                "type": "tool_output",
                "agent": "lead",
                "tool_call_id": "call_1",
                "file": "outputs/000002-Read.txt",
            }
        ),
        json.dumps({"seq": 5, "ts": 1.2, "type": "done", "stop_reason": "end_turn"}),
        '{"seq": 6, "type": "truncated',
    ]
    events_path.write_text("\n".join(lines), encoding="utf-8")

    # Selective read parses only tool_output rows while advancing seq past partial trailing line.
    real_loads = recorder.json.loads
    parsed_inputs: list[bytes | str] = []

    def _tracking_loads(raw: bytes | str, *args: object, **kwargs: object) -> object:
        parsed_inputs.append(raw)
        return real_loads(raw, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(recorder.json, "loads", _tracking_loads)
    read_to = recorder._read_from(events_path, row_types=frozenset({"tool_output"}))
    assert read_to.seq == 6  # top valid seq 5 + partial trailing line (1)
    assert len(read_to.rows) == 1
    assert read_to.rows[0]["tool_call_id"] == "call_1"
    # Only the tool_output line and the partial trailing line should have triggered json.loads
    assert len(parsed_inputs) == 2

    parsed_inputs.clear()
    read_seq = recorder._read_from(events_path, row_types=frozenset())
    assert read_seq.seq == 5
    assert read_seq.rows == []
    # Only the truncated trailing line (now newline-terminated from prior read) should trigger json.loads.
    assert len(parsed_inputs) == 1

    # When every line is complete and newline-terminated, row_types=frozenset() skips json.loads entirely.
    clean_events = tmp_path / "clean_events.jsonl"
    clean_events.write_text("\n".join(lines[:-1]) + "\n", encoding="utf-8")
    parsed_inputs.clear()
    read_clean = recorder._read_from(clean_events, row_types=frozenset())
    assert read_clean.seq == 5
    assert read_clean.rows == []
    assert parsed_inputs == []


def test_discover_plugins_loads_exec_approved_pack_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from penna.context.plugins import discovery, loader

    home = tmp_path / "home"
    pack_dir = home / ".penna" / "plugins" / "folder-alias"
    (pack_dir / ".claude-plugin").mkdir(parents=True)
    (pack_dir / ".claude-plugin" / "plugin.json").write_text(
        json.dumps({"name": "real-pack", "version": "1.0.0"}),
        encoding="utf-8",
    )
    (pack_dir / "hooks").mkdir()
    (pack_dir / "hooks" / "hooks.json").write_text(
        json.dumps({"hooks": {"PreToolUse": []}}),
        encoding="utf-8",
    )
    (pack_dir / ".mcp.json").write_text(
        json.dumps({"mcpServers": {"demo": {"command": "echo"}}}),
        encoding="utf-8",
    )

    calls: list[tuple[Path, Path | None, bool]] = []
    real_load = loader.load_plugin_pack

    def _spy_load(*args: object, **kwargs: object) -> object:
        pack_root = args[0]
        assert isinstance(pack_root, Path)
        res_root = kwargs.get("resolved_root")
        calls.append((pack_root, res_root if isinstance(res_root, Path) else None, kwargs.get("exec_approved_fn") is not None))
        return real_load(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(discovery, "load_plugin_pack", _spy_load)

    # Approving folder name instead of manifest prefix must NOT approve exec surfaces.
    res_unapproved = discovery.discover_plugins(home=home, approved_plugin_exec={"folder-alias"})
    assert len(calls) == 1
    assert calls[0][1] is not None
    assert calls[0][2] is True
    assert len(res_unapproved.packs) == 1
    assert res_unapproved.packs[0].prefix == "real-pack"
    assert res_unapproved.packs[0].hooks_approved is False
    assert res_unapproved.packs[0].mcp_approved is False

    # Approving manifest prefix MUST approve in a single load_plugin_pack call.
    calls.clear()
    res_approved = discovery.discover_plugins(home=home, approved_plugin_exec={"real-pack"})
    assert len(calls) == 1
    assert calls[0][1] is not None
    assert len(res_approved.packs) == 1
    assert res_approved.packs[0].hooks_approved is True
    assert res_approved.packs[0].mcp_approved is True


def test_app_load_config_and_settings_reuses_supplied_loaded_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from penna.cli import app
    from penna.cli.args import default_args
    from penna.context.config import LoadedEnv

    fake_env = LoadedEnv(files=[], names={"DEMO_KEY"}, project_dotenv_names=frozenset())
    load_calls: list[int] = []

    def _forbid_load_env() -> LoadedEnv:
        load_calls.append(1)
        raise AssertionError("load_env should not be called when loaded_env is supplied")

    monkeypatch.setattr(app, "load_env", _forbid_load_env, raising=False)
    monkeypatch.setenv("PENNA_HOME", str(tmp_path / "penna_home"))

    args = default_args()
    args.workdir = str(tmp_path)
    args.restricted = False
    console = app.RichConsole(highlight=False, record=True)
    result = app._load_config_and_settings(args, console, resolve_node=False, sync_user=False, loaded_env=fake_env)
    assert load_calls == []
    assert result[3] is fake_env
    assert "DEMO_KEY" in result[4].dotenv_names

    launch_src = (REPO_ROOT / "src" / "penna" / "cli" / "launch.py").read_text(encoding="utf-8")
    assert "loaded_env=loaded_env" in launch_src
