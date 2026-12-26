"""Harbor 0.30+ BaseInstalledAgent adapter for Penna.

Installs a locally-built Penna wheel inside each Harbor task container into an
isolated venv (`/opt/penna-venv`), optionally using an offline host wheelhouse,
applies fair benchmark isolation (`disable_web`, pinned `sampling_params`, and
Execution Trace v2 under `/logs/agent/penna-trace`), and parses telemetry via
`benchmarks.core.telemetry.parse_penna_stream_jsonl`.
"""

from __future__ import annotations

import base64
import json
import os
import shlex
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import TypeVar

from benchmarks.core.telemetry import PennaTelemetry, parse_penna_stream_jsonl

_F = TypeVar("_F", bound=Callable[..., object])

try:
    from harbor.agents.installed.base import (
        BaseInstalledAgent as _HarborBaseInstalledAgent,
    )
    from harbor.agents.installed.base import (
        with_prompt_template as _harbor_with_prompt_template,
    )
    from harbor.environments.base import BaseEnvironment as _HarborBaseEnvironment
    from harbor.models.agent.context import AgentContext as _HarborAgentContext
    from harbor.models.trial.paths import EnvironmentPaths as _HarborEnvironmentPaths

    BaseInstalledAgent = _HarborBaseInstalledAgent
    with_prompt_template = _harbor_with_prompt_template
    BaseEnvironment = _HarborBaseEnvironment
    AgentContext = _HarborAgentContext
    EnvironmentPaths = _HarborEnvironmentPaths
except ImportError:

    class _FallbackEnvironmentPaths:
        agent_dir: Path = Path("/logs/agent")

    class _FallbackAgentContext:
        n_input_tokens: int | None = None
        n_output_tokens: int | None = None
        n_cache_tokens: int | None = None
        metadata: dict[str, object] | None = None

        def __init__(self) -> None:
            self.n_input_tokens = None
            self.n_output_tokens = None
            self.n_cache_tokens = None
            self.metadata = None

    class _FallbackBaseEnvironment:
        async def upload_file(self, *, source_path: Path, target_path: str) -> None:
            raise NotImplementedError("harbor is required to execute container uploads")

    class _FallbackBaseInstalledAgent:
        def __init__(
            self,
            logs_dir: Path | str = Path("."),
            model_name: str | None = None,
            *_args: object,
            **_kwargs: object,
        ) -> None:
            self.logs_dir = Path(logs_dir)
            self.model_name = model_name

        async def ensure_system_dependencies(
            self,
            _environment: object,
            _deps: Sequence[str],
        ) -> None:
            raise NotImplementedError("harbor is required to install container dependencies")

        async def exec_as_root(
            self,
            _environment: object,
            *,
            command: str,
            env: Mapping[str, str] | None = None,
        ) -> object:
            raise NotImplementedError("harbor is required to execute container commands")

        async def exec_as_agent(
            self,
            _environment: object,
            *,
            command: str,
            env: Mapping[str, str] | None = None,
        ) -> object:
            raise NotImplementedError("harbor is required to execute container commands")

    def _fallback_with_prompt_template(fn: _F) -> _F:
        return fn

    BaseInstalledAgent = _FallbackBaseInstalledAgent
    with_prompt_template = _fallback_with_prompt_template
    BaseEnvironment = _FallbackBaseEnvironment
    AgentContext = _FallbackAgentContext
    EnvironmentPaths = _FallbackEnvironmentPaths

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_WHEEL_DIR = REPO_ROOT / "dist"
_WEB_DENY_TOOLS: tuple[str, ...] = ("WebFetch", "WebSearch", "Browser")
_SUPPORTED_SAMPLING_KEYS: tuple[str, ...] = (
    "temperature",
    "top_p",
    "max_tokens",
    "seed",
    "top_k",
    "min_p",
    "presence_penalty",
    "repetition_penalty",
    "effort",
)

__all__ = [
    "DEFAULT_WHEEL_DIR",
    "PennaAgent",
    "PennaTelemetry",
    "parse_penna_stream_jsonl",
]


def _find_latest_wheel(wheel_path: str | None = None) -> Path:
    if wheel_path:
        p = Path(wheel_path).expanduser().resolve()
        if not p.is_file():
            raise FileNotFoundError(f"Penna wheel not found: {p}")
        return p
    if DEFAULT_WHEEL_DIR.is_dir():
        wheels = sorted(
            DEFAULT_WHEEL_DIR.glob("penna-*.whl"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        if wheels:
            return wheels[0]
    raise FileNotFoundError(
        f"No penna-*.whl found in {DEFAULT_WHEEL_DIR}. "
        "Run `uv build --wheel` from the repo root first, or pass --ak wheel_path=..."
    )


def _coerce_sampling_params(raw: Mapping[str, object] | str | None) -> dict[str, object]:
    if raw is None:
        env_raw = os.environ.get("PENNA_SAMPLING_PARAMS", "").strip()
        if not env_raw:
            return {}
        raw = env_raw

    if isinstance(raw, str):
        cleaned = raw.strip()
        if not cleaned:
            return {}
        try:
            decoded = json.loads(cleaned)
        except ValueError as exc:
            raise ValueError(f"Invalid sampling_params JSON: {exc}") from exc
        if not isinstance(decoded, dict):
            raise ValueError("sampling_params JSON must decode to an object")
        source: Mapping[str, object] = {str(k): v for k, v in decoded.items()}
    else:
        source = raw

    filtered: dict[str, object] = {}
    for key in _SUPPORTED_SAMPLING_KEYS:
        if key in source and source[key] is not None:
            filtered[key] = source[key]
    return filtered


def _strip_harbor_provider_prefix(model_name: str) -> str:
    return model_name.split("/", 1)[-1] if "/" in model_name else model_name


def _coerce_bool(value: object, *, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        low = value.strip().lower()
        if low in ("1", "true", "yes", "on"):
            return True
        if low in ("0", "false", "no", "off"):
            return False
    return default


class PennaAgent(BaseInstalledAgent):
    """Harbor installed-agent adapter for the Penna coding harness."""

    _VENV_DIR = "/opt/penna-venv"
    _DATA_DIR = "/tmp/harbor-penna"
    _WHEELHOUSE_REMOTE_DIR = "/tmp/penna-wheelhouse"
    _OUTPUT_FILENAME = "penna.jsonl"
    _STDERR_FILENAME = "penna.stderr"
    _TRACE_DIRNAME = "penna-trace"

    def __init__(
        self,
        *args: object,
        wheel_path: str | None = None,
        base_url: str | None = None,
        api_key: str | None = None,
        permission_mode: str = "bypassPermissions",
        extra_args: str = "",
        sampling_params: Mapping[str, object] | str | None = None,
        disable_web: bool | str = True,
        enable_trace: bool | str = True,
        wheelhouse_dir: str | None = None,
        **kwargs: object,
    ) -> None:
        super().__init__(*args, **kwargs)
        self._wheel_path = wheel_path
        self._base_url = base_url
        self._api_key = api_key
        self._permission_mode = permission_mode
        self._extra_args = extra_args
        self._sampling_params = _coerce_sampling_params(sampling_params)
        self._disable_web = _coerce_bool(disable_web, default=True)
        self._enable_trace = _coerce_bool(enable_trace, default=True)
        resolved_wh = wheelhouse_dir if wheelhouse_dir is not None else os.environ.get("PENNA_WHEELHOUSE_DIR")
        self._wheelhouse_dir = str(resolved_wh).strip() if resolved_wh else None

    @staticmethod
    def name() -> str:
        return "penna"

    def _resolve_wheelhouse_dir(self) -> Path | None:
        if not self._wheelhouse_dir:
            return None
        candidate = Path(self._wheelhouse_dir).expanduser().resolve()
        if candidate.is_dir():
            return candidate
        return None

    def build_install_command(
        self,
        remote_wheel: str,
        *,
        use_wheelhouse: bool,
        remote_wheelhouse_dir: str | None = None,
    ) -> str:
        """Build the container shell command that installs Penna into its isolated venv."""
        wh_dir = remote_wheelhouse_dir or self._WHEELHOUSE_REMOTE_DIR
        if use_wheelhouse:
            pip_install = (
                f"{self._VENV_DIR}/bin/pip install --no-cache-dir --no-index "
                f"--find-links {shlex.quote(wh_dir)} {shlex.quote(remote_wheel)}"
            )
            return (
                "set -euo pipefail; "
                f"python3 -m venv {self._VENV_DIR} && "
                f"{pip_install} && "
                f"ln -sf {self._VENV_DIR}/bin/penna /usr/local/bin/penna && "
                "penna --version"
            )
        return (
            "set -euo pipefail; "
            f"python3 -m venv {self._VENV_DIR} && "
            f"{self._VENV_DIR}/bin/pip install --no-cache-dir --upgrade pip && "
            f"{self._VENV_DIR}/bin/pip install --no-cache-dir {shlex.quote(remote_wheel)} && "
            f"ln -sf {self._VENV_DIR}/bin/penna /usr/local/bin/penna && "
            "penna --version"
        )

    def build_settings_doc(self) -> dict[str, object]:
        """Build the isolated `$PENNA_HOME/settings.json` payload for the container."""
        settings_doc: dict[str, object] = {}
        config_block: dict[str, object] = {}

        if self._disable_web:
            settings_doc["permissions"] = {"deny": list(_WEB_DENY_TOOLS)}
            config_block["browser"] = False
            config_block["sandbox_allow_network"] = False

        for key, value in self._sampling_params.items():
            config_block[key] = value

        if self._enable_trace:
            config_block["trace_enabled"] = True
            config_block["trace_dir"] = "user"

        if config_block:
            settings_doc["config"] = config_block
        return settings_doc

    def build_run_env(self, *, base_url: str, api_key: str) -> dict[str, str]:
        """Build the container execution environment dict for Penna."""
        env: dict[str, str] = {
            "OPENAI_BASE_URL": base_url,
            "OPENAI_API_KEY": api_key,
            "PENNA_HOME": self._DATA_DIR,
            "PYTHONUTF8": "1",
            "AGENT_TUI": "0",
            "NO_PROXY": "127.0.0.1,localhost,host.docker.internal",
        }
        if self._disable_web:
            env["AGENT_BROWSER"] = "false"
            env["AGENT_SANDBOX_ALLOW_NETWORK"] = "0"
        for key, value in self._sampling_params.items():
            env[f"AGENT_{key.upper()}"] = str(value)
        return env

    def build_run_command(
        self,
        *,
        instruction: str,
        raw_model: str,
        base_url: str,
        api_key: str,
    ) -> str:
        """Build the headless container shell command including settings isolation and trace copy."""
        output_path = (EnvironmentPaths.agent_dir / self._OUTPUT_FILENAME).as_posix()
        stderr_path = (EnvironmentPaths.agent_dir / self._STDERR_FILENAME).as_posix()
        trace_dest = (EnvironmentPaths.agent_dir / self._TRACE_DIRNAME).as_posix()

        setup_steps: list[str] = [f"mkdir -p {shlex.quote(self._DATA_DIR)}"]
        settings_doc = self.build_settings_doc()
        if settings_doc:
            settings_bytes = (
                json.dumps(settings_doc, indent=2, ensure_ascii=False) + "\n"
            ).encode("utf-8")
            encoded = base64.b64encode(settings_bytes).decode("ascii")
            settings_path = f"{self._DATA_DIR}/settings.json"
            setup_steps.append(
                f"printf %s {shlex.quote(encoded)} | base64 -d > {shlex.quote(settings_path)}"
            )

        penna_parts: list[str] = [
            f"{self._VENV_DIR}/bin/penna",
            "--trust",
            "--base-url",
            shlex.quote(base_url),
            "--api-key",
            shlex.quote(api_key),
            "--model",
            shlex.quote(raw_model),
            "--mode",
            shlex.quote(self._permission_mode),
        ]
        effort = self._sampling_params.get("effort")
        if isinstance(effort, str) and effort.strip():
            penna_parts.extend(["--effort", shlex.quote(effort.strip())])
        if self._enable_trace:
            penna_parts.append("--trace")
        if self._extra_args.strip():
            penna_parts.append(self._extra_args.strip())
        penna_parts.extend(
            [
                "--output-format",
                "stream-json",
                "-p",
                shlex.quote(instruction),
                ">",
                shlex.quote(output_path),
                "2>",
                shlex.quote(stderr_path),
            ]
        )
        penna_cmd = " ".join(penna_parts)

        prefix = " && ".join(setup_steps)
        if not self._enable_trace:
            return f"{prefix} && {penna_cmd}"

        trace_copy = (
            f"mkdir -p {shlex.quote(trace_dest)}; "
            f"find {shlex.quote(self._DATA_DIR)}/projects -type d -name traces 2>/dev/null | "
            f"while IFS= read -r td; do cp -r \"$td\"/. {shlex.quote(trace_dest)}/ 2>/dev/null || true; done"
        )
        return (
            f"{prefix} && "
            f"( {penna_cmd}; penna_rc=$?; {trace_copy}; exit \"$penna_rc\" )"
        )

    async def install(self, environment: BaseEnvironment) -> None:
        await self.ensure_system_dependencies(
            environment,
            ("python3", "python_pip", "python_venv", "git", "coreutils"),
        )
        wheel = _find_latest_wheel(self._wheel_path)
        remote_dir = "/tmp/penna-dist"
        remote_wheel = f"{remote_dir}/{wheel.name}"
        await self.exec_as_root(environment, command=f"mkdir -p {shlex.quote(remote_dir)}")
        await environment.upload_file(source_path=wheel, target_path=remote_wheel)

        wheelhouse = self._resolve_wheelhouse_dir()
        use_wheelhouse = False
        if wheelhouse is not None:
            wheels = sorted(wheelhouse.glob("*.whl"))
            if wheels:
                use_wheelhouse = True
                await self.exec_as_root(
                    environment,
                    command=f"mkdir -p {shlex.quote(self._WHEELHOUSE_REMOTE_DIR)}",
                )
                upload_dir_fn = getattr(environment, "upload_dir", None)
                if callable(upload_dir_fn):
                    await upload_dir_fn(
                        source_dir=wheelhouse,
                        target_dir=self._WHEELHOUSE_REMOTE_DIR,
                    )
                else:
                    for whl in wheels:
                        await environment.upload_file(
                            source_path=whl,
                            target_path=f"{self._WHEELHOUSE_REMOTE_DIR}/{whl.name}",
                        )

        cmd = self.build_install_command(
            remote_wheel,
            use_wheelhouse=use_wheelhouse,
            remote_wheelhouse_dir=self._WHEELHOUSE_REMOTE_DIR,
        )
        await self.exec_as_root(environment, command=cmd)

    @with_prompt_template
    async def run(
        self,
        instruction: str,
        environment: BaseEnvironment,
        context: AgentContext,
    ) -> None:
        _ = context
        if not self.model_name:
            raise ValueError("PennaAgent requires --model (e.g. openai/qwen4-35b-a3b-compact).")

        raw_model = _strip_harbor_provider_prefix(self.model_name)
        base_url = (
            self._base_url
            or os.environ.get("PENNA_BASE_URL")
            or os.environ.get("OPENAI_BASE_URL")
            or "http://host.docker.internal:8080/v1"
        )
        api_key = (
            self._api_key
            or os.environ.get("PENNA_API_KEY")
            or os.environ.get("OPENAI_API_KEY")
            or "local"
        )

        env = self.build_run_env(base_url=base_url, api_key=api_key)
        cmd = self.build_run_command(
            instruction=instruction,
            raw_model=raw_model,
            base_url=base_url,
            api_key=api_key,
        )
        await self.exec_as_agent(environment, command=cmd, env=env)

    def populate_context_post_run(self, context: AgentContext) -> None:
        output_path = self.logs_dir / self._OUTPUT_FILENAME
        if not output_path.exists():
            return
        telemetry = parse_penna_stream_jsonl(output_path)
        saw_usage = (
            telemetry.prompt_tokens > 0
            or telemetry.completion_tokens > 0
            or telemetry.cached_tokens > 0
        )
        if saw_usage:
            context.n_input_tokens = telemetry.prompt_tokens
            context.n_output_tokens = telemetry.completion_tokens
            context.n_cache_tokens = telemetry.cached_tokens
        meta: dict[str, object] = dict(context.metadata or {})
        meta.update(
            {
                "first_turn_prompt_tokens": telemetry.turn1_prompt_tokens,
                "turn1_cached_tokens": telemetry.turn1_cached_tokens,
                "kv_cache_hit_pct": telemetry.kv_cache_hit_pct,
                "tool_calls": telemetry.tool_calls,
                "tool_errors": telemetry.tool_errors,
                "edit_attempts": telemetry.edit_attempts,
                "edit_failures": telemetry.edit_failures,
                "turns": telemetry.turns,
                "stop_reason": telemetry.stop_reason,
                "compaction_count": telemetry.compaction_count,
                "memories_selected": telemetry.memories_selected,
                "subagent_spawns": telemetry.subagent_spawns,
            }
        )
        context.metadata = meta
