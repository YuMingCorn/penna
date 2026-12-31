"""Isolated peer harness catalog, Harbor agent builders, and ephemeral uvx specs.

Provides clean environment isolation (disposable `$HOME`/`$XDG_CONFIG_HOME` and
stripped web-search API keys), Harbor YAML agent entries for built-in and custom
peer harnesses (`penna`, `mini-swe-agent`, `terminus-2`, `claude-code`, `codex`,
`opencode`, `aider`, `openhands`, `goose`, `pi`, `omp`), and zero-install `uvx`
launch specs for local ephemeral peer comparisons.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from benchmarks.core.ephemeral_env import build_uvx_cmd
from benchmarks.core.registry import PEER_SPECS

__all__ = [
    "BUILTIN_HARBOR_AGENTS",
    "LOCAL_PEER_HARNESSES",
    "STRIPPED_SEARCH_ENV_KEYS",
    "OmpHarborAgent",
    "PeerLaunchSpec",
    "PiHarborAgent",
    "build_ephemeral_peer_spec",
    "build_harbor_agent_entry",
    "build_isolated_peer_env",
    "build_local_peer_command",
]

LOCAL_PEER_HARNESSES: tuple[str, ...] = (
    "opencode",
    "codex",
    "claude-code",
    "mini-swe-agent",
    "aider",
)

BUILTIN_HARBOR_AGENTS: frozenset[str] = frozenset({
    "mini-swe-agent",
    "terminus-2",
    "claude-code",
    "codex",
    "opencode",
    "aider",
    "openhands",
    "goose",
})

STRIPPED_SEARCH_ENV_KEYS: frozenset[str] = frozenset({
    "TAVILY_API_KEY",
    "SERPAPI_API_KEY",
    "BRAVE_API_KEY",
    "EXA_API_KEY",
    "PERPLEXITY_API_KEY",
    "FIRECRAWL_API_KEY",
})

_EXTRA_WEB_DISABLE_KEYS: frozenset[str] = frozenset({
    "BRAVE_SEARCH_API_KEY",
    "SEARXNG_URL",
    "SEARXNG_BASE_URL",
    "PENNA_SEARCH_PROVIDER",
    "PENNA_SEARCH_BASE_URL",
    "PENNA_SEARCH_API_KEY",
    "PENNA_SEARCH_TIMEOUT",
})


@dataclass(frozen=True)
class PeerLaunchSpec:
    """Resolved launch specification for executing a peer benchmark harness."""

    name: str
    mode: Literal["harbor", "ephemeral_uvx", "local_runner"]
    command: tuple[str, ...]
    env_overrides: dict[str, str]
    harbor_agent_name: str | None
    notes: str


class PiHarborAgent:
    """Harbor custom agent descriptor stub for the Pi coding agent."""

    import_path = "benchmarks.adapters.peer_cli:PiHarborAgent"

    @staticmethod
    def name() -> str:
        return "pi"


class OmpHarborAgent:
    """Harbor custom agent descriptor stub for the Oh-My-Pi (OMP) coding agent."""

    import_path = "benchmarks.adapters.peer_cli:OmpHarborAgent"

    @staticmethod
    def name() -> str:
        return "omp"


def _normalize_provider_model(model: str) -> str:
    cleaned = model.strip()
    if not cleaned:
        raise ValueError("model must not be empty")
    if "/" in cleaned:
        return cleaned
    return f"openai/{cleaned}"


def build_isolated_peer_env(
    sandbox_home: Path,
    *,
    base_url: str,
    api_key: str,
    model: str,
    disable_web: bool = True,
) -> dict[str, str]:
    """Return a clean subprocess environment isolated inside `sandbox_home`."""
    resolved_home = sandbox_home.resolve()
    env = dict(os.environ)

    for key in STRIPPED_SEARCH_ENV_KEYS:
        env.pop(key, None)
    if disable_web:
        for key in _EXTRA_WEB_DISABLE_KEYS:
            env.pop(key, None)

    env["HOME"] = str(resolved_home)
    env["USERPROFILE"] = str(resolved_home)
    env["XDG_CONFIG_HOME"] = str(resolved_home / ".config")
    env["XDG_CACHE_HOME"] = str(resolved_home / ".cache")
    env["XDG_DATA_HOME"] = str(resolved_home / ".local" / "share")
    env["PENNA_HOME"] = str(resolved_home / ".penna")
    env["DO_NOT_TRACK"] = "1"
    env["PYTHONUTF8"] = "1"
    env["OPENAI_BASE_URL"] = base_url
    env["OPENAI_API_BASE"] = base_url
    env["OPENAI_API_KEY"] = api_key
    env["OPENAI_MODEL"] = model

    if disable_web:
        env["AGENT_BROWSER"] = "false"
        env["AGENT_SANDBOX_ALLOW_NETWORK"] = "0"
    return env


def build_harbor_agent_entry(
    peer_name: str,
    *,
    model: str,
    base_url: str,
    api_key: str,
    extra_kwargs: Mapping[str, object] | None = None,
) -> dict[str, object]:
    """Build a Harbor YAML `agents:` entry for Penna, built-in Harbor agents, or custom peers."""
    key = peer_name.strip().lower()
    if not key:
        raise ValueError("peer_name must not be empty")
    harbor_model = _normalize_provider_model(model)
    merged_extra: dict[str, object] = dict(extra_kwargs) if extra_kwargs else {}

    if key == "penna":
        kwargs: dict[str, object] = {
            "base_url": base_url,
            "api_key": api_key,
            "permission_mode": "bypassPermissions",
        }
        kwargs.update(merged_extra)
        return {
            "import_path": "benchmarks.harbor.penna_agent:PennaAgent",
            "model_name": harbor_model,
            "kwargs": kwargs,
        }

    if key == "pi":
        kwargs = {
            "base_url": base_url,
            "api_key": api_key,
        }
        kwargs.update(merged_extra)
        return {
            "import_path": "benchmarks.adapters.peer_cli:PiHarborAgent",
            "model_name": harbor_model,
            "kwargs": kwargs,
        }

    if key == "omp":
        kwargs = {
            "base_url": base_url,
            "api_key": api_key,
        }
        kwargs.update(merged_extra)
        return {
            "import_path": "benchmarks.adapters.peer_cli:OmpHarborAgent",
            "model_name": harbor_model,
            "kwargs": kwargs,
        }

    if key in BUILTIN_HARBOR_AGENTS:
        kwargs = {"api_base": base_url}
        if key in ("claude-code", "codex", "opencode", "goose") and api_key:
            kwargs["api_key"] = api_key
        kwargs.update(merged_extra)
        return {
            "name": key,
            "model_name": harbor_model,
            "kwargs": kwargs,
        }

    supported = sorted({"penna", "pi", "omp", *BUILTIN_HARBOR_AGENTS})
    raise ValueError(f"Unsupported Harbor peer agent {peer_name!r}; expected one of {supported}")


def _aider_cli_args(
    *,
    harbor_model: str,
    base_url: str,
    api_key: str,
    prompt: str,
) -> list[str]:
    """Return deterministic non-interactive CLI flags shared by local and uvx aider runs."""
    return [
        "--model",
        harbor_model,
        "--openai-api-base",
        base_url,
        "--openai-api-key",
        api_key,
        "--edit-format",
        "diff",
        "--yes-always",
        "--no-auto-commits",
        "--no-pretty",
        "--no-stream",
        "--no-check-update",
        "--no-show-model-warnings",
        "--no-show-release-notes",
        "--message",
        prompt,
    ]


def build_ephemeral_peer_spec(
    peer_name: str,
    *,
    prompt: str,
    workdir: Path,
    base_url: str,
    model: str,
    api_key: str,
) -> PeerLaunchSpec:
    """Build a zero-install `uvx` or local/Harbor launch spec for a peer harness."""
    key = peer_name.strip().lower()
    if not key:
        raise ValueError("peer_name must not be empty")
    harbor_model = _normalize_provider_model(model)
    raw_model = model.split("/", 1)[-1] if "/" in model else model

    base_env: dict[str, str] = {
        "OPENAI_BASE_URL": base_url,
        "OPENAI_API_BASE": base_url,
        "OPENAI_API_KEY": api_key,
        "DO_NOT_TRACK": "1",
        "PYTHONUTF8": "1",
    }

    if key == "mini-swe-agent":
        cmd = build_uvx_cmd(
            "mini",
            ["--model", harbor_model, "--task", prompt, "--yolo"],
            from_spec="mini-swe-agent",
        )
        env = dict(base_env)
        env["MSWEA_SILENT_STARTUP"] = "1"
        return PeerLaunchSpec(
            name="mini-swe-agent",
            mode="ephemeral_uvx",
            command=tuple(cmd),
            env_overrides=env,
            harbor_agent_name="mini-swe-agent",
            notes="Ephemeral uvx invocation of mini-swe-agent without mutating Penna's venv.",
        )

    if key == "aider":
        cmd = build_uvx_cmd(
            "aider",
            _aider_cli_args(
                harbor_model=harbor_model,
                base_url=base_url,
                api_key=api_key,
                prompt=prompt,
            ),
            from_spec="aider-chat",
        )
        env = dict(base_env)
        env["AIDER_ANALYTICS"] = "false"
        env["UV_PYTHON"] = "3.12"
        return PeerLaunchSpec(
            name="aider",
            mode="ephemeral_uvx",
            command=tuple(cmd),
            env_overrides=env,
            harbor_agent_name="aider",
            notes="Ephemeral uvx invocation of aider-chat without mutating Penna's venv.",
        )

    if key == "penna":
        cmd = [
            "penna",
            "--workdir",
            str(workdir),
            "--base-url",
            base_url,
            "--model",
            raw_model,
            "--api-key",
            api_key,
            "--mode",
            "bypassPermissions",
            "--trust",
            "--output-format",
            "stream-json",
            "-p",
            prompt,
        ]
        return PeerLaunchSpec(
            name="penna",
            mode="local_runner",
            command=tuple(cmd),
            env_overrides=base_env,
            harbor_agent_name="penna",
            notes="Local Penna CLI headless stream-json invocation.",
        )

    spec = PEER_SPECS.get(key)
    if spec is not None and spec.harbor_agent is not None:
        return PeerLaunchSpec(
            name=spec.name,
            mode="harbor",
            command=(),
            env_overrides=base_env,
            harbor_agent_name=spec.harbor_agent,
            notes=f"Run {spec.display_name} inside Harbor via build_harbor_agent_entry().",
        )

    raise ValueError(f"Unsupported peer harness {peer_name!r}")


def build_local_peer_command(
    peer_name: str,
    *,
    prompt: str,
    workdir: Path,
    base_url: str,
    model: str,
    api_key: str,
    sandbox_home: Path | None = None,
    disable_web: bool = True,
) -> tuple[list[str], dict[str, str]]:
    """Build an isolated local CLI command and environment for a supported peer harness."""
    key = peer_name.strip().lower()
    if not key:
        raise ValueError("peer_name must not be empty")
    harbor_model = _normalize_provider_model(model)
    raw_model = model.split("/", 1)[-1] if "/" in model else model
    effective_home = (sandbox_home if sandbox_home is not None else workdir / ".peer_home").resolve()
    env = build_isolated_peer_env(
        effective_home,
        base_url=base_url,
        api_key=api_key,
        model=raw_model,
        disable_web=disable_web,
    )

    if key == "opencode":
        cmd = [
            "opencode",
            "run",
            "--model",
            harbor_model,
            prompt,
        ]
        env["OPENCODE_CONFIG_DIR"] = str(effective_home / ".config" / "opencode")
        return cmd, env

    if key == "codex":
        cmd = [
            "codex",
            "exec",
            "--json",
            "--model",
            raw_model,
            "--skip-git-repo-check",
            "-C",
            str(workdir),
            prompt,
        ]
        env["CODEX_HOME"] = str(effective_home / ".codex")
        return cmd, env

    if key == "claude-code":
        cmd = [
            "claude",
            "-p",
            prompt,
            "--output-format",
            "stream-json",
            "--dangerously-skip-permissions",
            "--model",
            raw_model,
        ]
        env["ANTHROPIC_BASE_URL"] = base_url
        env["ANTHROPIC_API_KEY"] = api_key
        env["CLAUDE_CONFIG_DIR"] = str(effective_home / ".claude")
        return cmd, env

    if key == "mini-swe-agent":
        cmd = [
            "mini",
            "--model",
            harbor_model,
            "--task",
            prompt,
            "--yolo",
        ]
        env["MSWEA_SILENT_STARTUP"] = "1"
        return cmd, env

    if key == "aider":
        cmd = [
            "aider",
            *_aider_cli_args(
                harbor_model=harbor_model,
                base_url=base_url,
                api_key=api_key,
                prompt=prompt,
            ),
        ]
        env["AIDER_ANALYTICS"] = "false"
        return cmd, env

    supported = ", ".join(repr(name) for name in LOCAL_PEER_HARNESSES)
    raise ValueError(f"Unsupported local peer harness {peer_name!r}; expected one of {supported}")
