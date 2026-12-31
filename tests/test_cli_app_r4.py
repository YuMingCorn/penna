"""Deterministic and Hypothesis property tests for Round 4 CLI app modularization."""

from __future__ import annotations

import copy
import io
import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from hypothesis import given
from hypothesis import settings as hyp_settings
from hypothesis import strategies as st
from rich.console import Console
from rich.text import Text

from penna.cli import app as cli_app
from penna.cli.app_builder import ConfigOnlyAgent
from penna.cli.app_config import apply_slot_memory_policy, resolve_sandbox_config
from penna.cli.args import default_args, parse_args
from penna.cli.bootstrap import BootstrapState
from penna.context.config import Config, LoadedEnv
from penna.context.settings import Settings
from penna.model.pool import SlotMemoryPolicy
from penna.runtime.agent.config import RunConfig
from tests.agent_factory import make_agent
from tests.fake import FakeModel

_FORBIDDEN_STARTUP_MODULES = frozenset(
    {
        "httpx",
        "rich",
        "prompt_toolkit",
        "pypdf",
        "playwright",
        "asyncio",
        "dotenv",
        "penna.runtime",
        "penna.model",
        "penna.tools",
        "penna.context",
        "penna.permission",
        "penna.sandbox",
        "penna.trace",
        "penna.task",
    }
)


class _StubPool:
    def __init__(self, *, slots: int, known: bool) -> None:
        self._slots = slots
        self._known = known

    def total_available_slots(self) -> int:
        return self._slots

    def has_known_slots(self) -> bool:
        return self._known


class _CountingAgent:
    def __init__(self, config: RunConfig, pool: _StubPool) -> None:
        self.config = config
        self.services = SimpleNamespace(model_pool=pool)
        self.reconfigure_calls: list[dict[str, object]] = []

    def reconfigure(self, **changes: object) -> None:
        self.reconfigure_calls.append(dict(changes))
        recall = changes.get("memory_recall", self.config.memory_recall)
        select = changes.get("memory_select", self.config.memory_select)
        extraction = changes.get("memory_extraction", self.config.memory_extraction)
        self.config = RunConfig(
            mode=self.config.mode,
            memory_recall=recall if recall in ("auto", "index_only", "keyword", "llm") else None,
            memory_select=bool(select),
            memory_extraction=bool(extraction),
        )


@hyp_settings(max_examples=60, deadline=None)
@given(
    recall=st.sampled_from(["auto", "llm", "keyword", "index_only"]),
    initial_recall=st.sampled_from(["auto", "llm", "keyword", "index_only", None]),
    initial_select=st.booleans(),
    initial_extraction=st.booleans(),
    auto_memory=st.booleans(),
    cfg_extraction=st.booleans(),
    restrict_project=st.booleans(),
    allow_extraction=st.booleans(),
    force_warn=st.booleans(),
    slots=st.sampled_from([0, 1, 2, 4]),
    known=st.booleans(),
)
def test_apply_slot_memory_policy_is_idempotent(
    recall: str,
    initial_recall: str | None,
    initial_select: bool,
    initial_extraction: bool,
    auto_memory: bool,
    cfg_extraction: bool,
    restrict_project: bool,
    allow_extraction: bool,
    force_warn: bool,
    slots: int,
    known: bool,
) -> None:
    cfg = Config(
        base_url="http://127.0.0.1:8080/v1",
        api_key="",
        model="demo",
        temperature=0.0,
        mode="default",
        workdir=Path("."),
        context_tokens=8192,
        max_turns=10,
        max_concurrent_model_calls=None,
        memory_recall=recall,
        memory_select=recall != "index_only",
        auto_memory=auto_memory,
        memory_extraction=cfg_extraction,
        restrict_project=restrict_project,
    )
    agent = _CountingAgent(
        RunConfig(
            memory_recall=initial_recall if initial_recall in ("auto", "llm", "keyword", "index_only") else None,
            memory_select=initial_select,
            memory_extraction=initial_extraction,
        ),
        _StubPool(slots=slots, known=known),
    )

    first_warn = apply_slot_memory_policy(
        agent,  # type: ignore[arg-type]
        cfg,
        force_warn=force_warn,
        allow_memory_extraction=allow_extraction,
    )
    snapshot = (
        agent.config.memory_recall,
        agent.config.memory_select,
        agent.config.memory_extraction,
    )
    calls_after_first = len(agent.reconfigure_calls)

    second_warn = apply_slot_memory_policy(
        agent,  # type: ignore[arg-type]
        cfg,
        force_warn=force_warn,
        allow_memory_extraction=allow_extraction,
    )
    assert (
        agent.config.memory_recall,
        agent.config.memory_select,
        agent.config.memory_extraction,
    ) == snapshot
    assert len(agent.reconfigure_calls) == calls_after_first
    assert second_warn == first_warn


@hyp_settings(max_examples=60, deadline=None)
@given(
    backend=st.sampled_from(["auto", "none", "docker", "bwrap"]),
    allow_net=st.booleans(),
    domains=st.sampled_from(["", "pypi.org", "evil.example"]),
    docker_image=st.sampled_from(["alpine:latest", "evil/image:latest"]),
    wsl_distro=st.sampled_from(["", "Ubuntu", "EvilDistro"]),
    restrict_project=st.booleans(),
    user_backend=st.sampled_from(["auto", "docker"]),
    user_allow_net=st.booleans(),
    scopes=st.fixed_dictionaries(
        {
            "sandbox_backend": st.sampled_from(["default", "user", "project", "local"]),
            "sandbox_allow_network": st.sampled_from(["default", "user", "project", "local"]),
            "sandbox_allowed_domains": st.sampled_from(["default", "user", "project", "local"]),
            "sandbox_docker_image": st.sampled_from(["default", "user", "project", "local"]),
            "sandbox_wsl_distro": st.sampled_from(["default", "user", "project", "local"]),
        }
    ),
)
def test_resolve_sandbox_config_is_pure_and_enforces_trust_boundary(
    backend: str,
    allow_net: bool,
    domains: str,
    docker_image: str,
    wsl_distro: str,
    restrict_project: bool,
    user_backend: str,
    user_allow_net: bool,
    scopes: dict[str, str],
) -> None:
    cfg = Config(
        base_url="http://127.0.0.1:8080/v1",
        api_key="",
        model="demo",
        temperature=0.0,
        mode="default",
        workdir=Path("."),
        context_tokens=8192,
        max_turns=10,
        max_concurrent_model_calls=None,
        sandbox_backend=backend,
        sandbox_allow_network=allow_net,
        sandbox_allowed_domains=domains,
        sandbox_docker_image=docker_image,
        sandbox_wsl_distro=wsl_distro,
        restrict_project=restrict_project,
        source_inputs=None,
    )
    settings = Settings(
        layers={
            "user": {
                "sandbox_backend": user_backend,
                "sandbox_allow_network": user_allow_net,
            },
            "project": {
                "sandbox_backend": backend,
                "sandbox_allow_network": allow_net,
                "sandbox_allowed_domains": domains,
                "sandbox_docker_image": docker_image,
                "sandbox_wsl_distro": wsl_distro,
            },
        },
        config_scopes=dict(scopes),
    )
    cfg_before = copy.deepcopy(cfg)
    settings_before = copy.deepcopy(settings)

    first = resolve_sandbox_config(cfg, settings)
    second = resolve_sandbox_config(cfg, settings)

    assert first == second
    assert cfg == cfg_before
    assert settings == settings_before

    if not restrict_project:
        assert first == {
            "sandbox_backend": backend,
            "sandbox_allow_network": allow_net,
            "sandbox_allowed_domains": domains,
            "sandbox_docker_image": docker_image,
            "sandbox_wsl_distro": wsl_distro,
        }
    else:
        if scopes["sandbox_backend"] in ("project", "local"):
            assert first["sandbox_backend"] == user_backend
        if scopes["sandbox_allow_network"] in ("project", "local"):
            assert first["sandbox_allow_network"] is user_allow_net
        if scopes["sandbox_allowed_domains"] in ("project", "local"):
            assert first["sandbox_allowed_domains"] == ""
        if scopes["sandbox_docker_image"] in ("project", "local"):
            assert first["sandbox_docker_image"] == "alpine:latest"
        if scopes["sandbox_wsl_distro"] in ("project", "local"):
            assert first["sandbox_wsl_distro"] == ""


def test_startup_buffer_console_buffers_flushes_and_forwards_properties() -> None:
    buf_io = io.StringIO()
    base = Console(file=buf_io, force_terminal=False, color_system=None, width=88, highlight=False)
    buffered = cli_app._StartupBufferConsole(base)

    assert buffered.is_terminal == base.is_terminal
    assert buffered.width == 88
    assert buffered.encoding == base.encoding
    assert buffered.file is base.file
    assert buffered.stderr == base.stderr

    buffered.print(Text("line-one", style="dim"), soft_wrap=True)
    buffered.print("line-two", end="!\n")
    assert buf_io.getvalue() == ""

    buffered.flush()
    first_out = buf_io.getvalue()
    assert "line-one" in first_out
    assert "line-two!" in first_out

    # Second flush is a no-op (idempotent)
    buffered.flush()
    assert buf_io.getvalue() == first_out

    # Flushing to an explicit alternate target writes there
    alt_io = io.StringIO()
    alt = Console(file=alt_io, force_terminal=False, color_system=None, width=80, highlight=False)
    buffered.print("to-alt", soft_wrap=True)
    buffered.flush(alt)
    assert "to-alt" in alt_io.getvalue()
    assert "to-alt" not in buf_io.getvalue()


def test_import_cli_app_stays_within_startup_module_budget() -> None:
    code = (
        "import json, sys; "
        "import penna.cli.app; "
        "penna_mods = sorted(m for m in sys.modules if m == 'penna' or m.startswith('penna.')); "
        "print(json.dumps({'penna': penna_mods, 'total': len(sys.modules), 'all': list(sys.modules)}))"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    payload = json.loads(proc.stdout)
    penna_mods: list[str] = payload["penna"]
    all_mods = set(payload["all"])

    assert len(penna_mods) <= 10, penna_mods
    assert payload["total"] <= 119, payload["total"]
    for extracted in ("penna.cli.app_config", "penna.cli.app_workspace", "penna.cli.app_builder"):
        assert extracted not in penna_mods, f"{extracted} was eagerly imported"
    forbidden_loaded = sorted(
        f for f in _FORBIDDEN_STARTUP_MODULES if f in all_mods or any(m.startswith(f + ".") for m in all_mods)
    )
    assert forbidden_loaded == [], forbidden_loaded


def test_cli_app_monkeypatch_compatibility(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = tmp_path / "penna_home"
    home.mkdir()
    monkeypatch.setenv("PENNA_HOME", str(home))

    env_calls: list[int] = []
    settings_calls: list[tuple[Path, bool]] = []

    def fake_load_env() -> LoadedEnv:
        env_calls.append(1)
        return LoadedEnv(files=[], names={"PATCHED_ENV"})

    def fake_load_settings(workdir: Path, *, restrict_project: bool = False, **_kw: object) -> Settings:
        settings_calls.append((workdir, restrict_project))
        return Settings()

    monkeypatch.setattr(cli_app, "load_env", fake_load_env, raising=False)
    monkeypatch.setattr(cli_app, "load_settings", fake_load_settings, raising=False)

    args = default_args()
    args.workdir = str(tmp_path)
    args.restricted = False
    con = Console(file=io.StringIO(), force_terminal=False, color_system=None)
    result = cli_app._load_config_and_settings(args, con, resolve_node=False, sync_user=False)
    assert env_calls == [1]
    assert len(settings_calls) == 1
    assert "PATCHED_ENV" in result[4].dotenv_names

    plugin_calls: list[tuple[str, str, bool]] = []

    def fake_run_plugin(sub: str, rest: str, _console: Console, *, workdir: Path, trusted: bool) -> int:
        plugin_calls.append((sub, rest, trusted))
        return 7

    monkeypatch.setattr(cli_app, "run_plugin_subcommand", fake_run_plugin, raising=False)
    plugin_args = parse_args(["--workdir", str(tmp_path), "--trust", "plugin", "list"])
    rc = cli_app._try_plugin_subcommand(plugin_args, BootstrapState.start(), con)
    assert rc == 7
    assert plugin_calls == [("list", "", True)]

    policy_calls: list[int] = []

    def fake_eval_policy(*_a: object, **_kw: object) -> SlotMemoryPolicy:
        policy_calls.append(1)
        return SlotMemoryPolicy(
            total_slots=1,
            single_slot_limited=True,
            disabled_llm_recall=True,
            disabled_memory_extraction=False,
            warning="custom-warning",
        )

    monkeypatch.setattr(cli_app, "evaluate_slot_memory_policy", fake_eval_policy, raising=False)
    agent = make_agent(tmp_path, FakeModel())
    cfg = result[0]
    warn = cli_app._apply_slot_memory_policy(agent, cfg, force_warn=True)
    assert policy_calls == [1]
    assert warn == "custom-warning"

    setup_calls: list[int] = []
    monkeypatch.setattr(cli_app, "setup_windows_console", lambda: setup_calls.append(1))
    cli_app._APP_HOST.setup_console()
    assert setup_calls == [1]

    sentinel_router = type("SentinelRouter", (), {})
    sentinel_renderer = type("SentinelRenderer", (), {})
    monkeypatch.setattr(cli_app, "InputRouter", sentinel_router, raising=False)
    monkeypatch.setattr(cli_app, "Renderer", sentinel_renderer, raising=False)
    assert cli_app._APP_HOST.get_input_router_cls() is sentinel_router
    assert cli_app._APP_HOST.get_renderer_cls() is sentinel_renderer

    mode_calls: list[tuple[str, str]] = []

    def fake_mode_changes(cur: str, nxt: str) -> dict[str, object]:
        mode_calls.append((cur, nxt))
        return {"pre_plan_mode": None}

    monkeypatch.setattr(cli_app, "mode_changes", fake_mode_changes, raising=False)
    msg = cli_app.cycle_permission_mode(agent, console=con)
    assert mode_calls == [("default", "acceptEdits")]
    assert "acceptEdits" in msg

    build_calls: list[int] = []

    def fake_build(*_a: object, **_kw: object) -> tuple[object, Config]:
        build_calls.append(1)
        return agent, cfg

    monkeypatch.setattr(cli_app, "build", fake_build)
    built = cli_app.try_build(args, con)
    assert build_calls == [1]
    assert built == (agent, cfg)


def test_config_only_agent_reconfigure_updates_known_fields_only(tmp_path: Path) -> None:
    cfg = Config(
        base_url="http://127.0.0.1:8080/v1",
        api_key="",
        model="demo-model",
        temperature=0.0,
        mode="default",
        workdir=tmp_path,
        context_tokens=8192,
        max_turns=12,
        max_concurrent_model_calls=None,
    )
    stub = ConfigOnlyAgent(cfg, "default")
    stub.reconfigure(mode="plan", language="en", max_turns=25, unknown_key="ignored")
    assert stub.config.mode == "plan"
    assert stub.config.language == "en"
    assert stub.config.max_turns == 25
    assert not hasattr(stub.config, "unknown_key")

    # Wrong types are ignored safely
    stub.reconfigure(max_turns=True, mode=123)
    assert stub.config.max_turns == 25
    assert stub.config.mode == "plan"


@pytest.mark.asyncio
async def test_run_session_records_fatal_error_and_tears_down_on_exception(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorded: list[tuple[Exception, str, str, bool]] = []
    torn_down: list[bool] = []

    class _FakeTrace:
        def record_error(self, exc: Exception, *, component: str, operation: str, fatal: bool) -> None:
            recorded.append((exc, component, operation, fatal))

    fake_ctx = SimpleNamespace(
        interrupter=SimpleNamespace(quit_requested=False),
        state=SimpleNamespace(mode=None, exit_code=0),
        trace=_FakeTrace(),
    )

    class _FakeRunner:
        def init_session_run_state(self, *_a: object, **_kw: object) -> object:
            return fake_ctx

        async def run_session_body(self, *_a: object, **_kw: object) -> int:
            raise RuntimeError("boom-session")

        async def teardown_session_run(self, _ctx: object, *, screen: object = None) -> None:
            torn_down.append(True)

    monkeypatch.setattr(cli_app, "_sr", lambda: _FakeRunner())
    args = default_args()
    agent = make_agent(tmp_path, FakeModel())
    cfg = Config(
        base_url="http://127.0.0.1:8080/v1",
        api_key="",
        model="demo",
        temperature=0.0,
        mode="default",
        workdir=tmp_path,
        context_tokens=8192,
        max_turns=10,
        max_concurrent_model_calls=None,
    )
    con = Console(file=io.StringIO(), force_terminal=False, color_system=None)
    with pytest.raises(RuntimeError, match="boom-session"):
        await cli_app.run_session(args, BootstrapState.start(), con, agent, cfg)

    assert torn_down == [True]
    assert fake_ctx.state.exit_code == 1
    assert len(recorded) == 1
    assert isinstance(recorded[0][0], RuntimeError)
    assert recorded[0][1:] == ("cli", "run_session", True)
