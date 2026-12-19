"""Harbor 0.30+ BaseInstalledAgent adapter for Penna.

Installs a locally-built Penna wheel inside each Harbor task container into an
isolated venv (/opt/penna-venv) and executes Penna headlessly with:
    penna -p <instruction> --output-format stream-json --mode bypassPermissions --trust

Telemetry (`usage`, `tool_call`, `tool_result`, `turn_end`, `done`) is parsed
from `penna.jsonl` into Harbor's `AgentContext` so `harbor view jobs` reports
exact token counts, KV cache hits, and first-turn prompt tax.
"""

from __future__ import annotations

import json
import os
import shlex
from pathlib import Path
from typing import Any

from harbor.agents.installed.base import BaseInstalledAgent, with_prompt_template
from harbor.environments.base import BaseEnvironment
from harbor.models.agent.context import AgentContext
from harbor.models.trial.paths import EnvironmentPaths

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_WHEEL_DIR = REPO_ROOT / "dist"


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


def parse_penna_stream_jsonl(raw_text: str) -> dict[str, Any]:
    """Extract Harbor token metrics and FrontierHarness diagnostics from penna.jsonl."""
    prompt_tokens = 0
    cached_tokens = 0
    completion_tokens = 0
    first_turn_prompt_tokens: int | None = None
    tool_calls = 0
    tool_errors = 0
    turns = 0
    stop_reason = ""
    saw_usage = False

    for line in raw_text.splitlines():
        line = line.strip()
        if not line or not line.startswith("{"):
            continue
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(ev, dict):
            continue

        etype = ev.get("type")
        if etype == "usage":
            pt = ev.get("prompt_tokens")
            ct = ev.get("cached_tokens")
            ot = ev.get("completion_tokens")
            if isinstance(pt, int):
                prompt_tokens += pt
                if first_turn_prompt_tokens is None and pt > 0:
                    first_turn_prompt_tokens = pt
                saw_usage = True
            if isinstance(ct, int):
                cached_tokens += ct
            if isinstance(ot, int):
                completion_tokens += ot
        elif etype in ("tool_call", "tool_call_start"):
            tool_calls += 1
        elif etype == "tool_result":
            if ev.get("is_error"):
                tool_errors += 1
        elif etype == "turn_end":
            turns += 1
            sr = ev.get("stop_reason")
            if isinstance(sr, str) and sr:
                stop_reason = sr
        elif etype == "done":
            sr = ev.get("stop_reason")
            if isinstance(sr, str) and sr:
                stop_reason = sr
            t = ev.get("turns")
            if isinstance(t, int) and t > turns:
                turns = t

    kv_cache_hit_pct = (
        round(100.0 * cached_tokens / prompt_tokens, 2)
        if prompt_tokens > 0 and cached_tokens > 0
        else 0.0
    )
    return {
        "saw_usage": saw_usage,
        "prompt_tokens": prompt_tokens,
        "cached_tokens": cached_tokens,
        "completion_tokens": completion_tokens,
        "first_turn_prompt_tokens": first_turn_prompt_tokens or 0,
        "kv_cache_hit_pct": kv_cache_hit_pct,
        "tool_calls": tool_calls,
        "tool_errors": tool_errors,
        "turns": turns,
        "stop_reason": stop_reason,
    }


class PennaAgent(BaseInstalledAgent):
    """Harbor installed-agent adapter for the Penna coding harness."""

    _VENV_DIR = "/opt/penna-venv"
    _DATA_DIR = "/tmp/harbor-penna"
    _OUTPUT_FILENAME = "penna.jsonl"
    _STDERR_FILENAME = "penna.stderr"

    def __init__(
        self,
        *args: Any,
        wheel_path: str | None = None,
        base_url: str | None = None,
        api_key: str | None = None,
        permission_mode: str = "bypassPermissions",
        extra_args: str = "",
        **kwargs: Any,
    ) -> None:
        super().__init__(*args, **kwargs)
        self._wheel_path = wheel_path
        self._base_url = base_url
        self._api_key = api_key
        self._permission_mode = permission_mode
        self._extra_args = extra_args

    @staticmethod
    def name() -> str:
        return "penna"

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
        await self.exec_as_root(
            environment,
            command=(
                "set -euo pipefail; "
                f"python3 -m venv {self._VENV_DIR} && "
                f"{self._VENV_DIR}/bin/pip install --no-cache-dir --upgrade pip && "
                f"{self._VENV_DIR}/bin/pip install --no-cache-dir {shlex.quote(remote_wheel)} && "
                f"ln -sf {self._VENV_DIR}/bin/penna /usr/local/bin/penna && "
                "penna --version"
            ),
        )

    @with_prompt_template
    async def run(
        self,
        instruction: str,
        environment: BaseEnvironment,
        context: AgentContext,
    ) -> None:
        if not self.model_name:
            raise ValueError("PennaAgent requires --model (e.g. openai/qwen4-35b-a3b-compact).")

        # Strip Harbor's provider prefix (`openai/foo` -> `foo`) for Penna's --model flag.
        raw_model = self.model_name.split("/", 1)[-1] if "/" in self.model_name else self.model_name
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

        env = {
            "OPENAI_BASE_URL": base_url,
            "OPENAI_API_KEY": api_key,
            "PENNA_HOME": self._DATA_DIR,
            "AGENT_BROWSER": "false",
            "PYTHONUTF8": "1",
            "NO_PROXY": "127.0.0.1,localhost,host.docker.internal",
        }

        output_path = (EnvironmentPaths.agent_dir / self._OUTPUT_FILENAME).as_posix()
        stderr_path = (EnvironmentPaths.agent_dir / self._STDERR_FILENAME).as_posix()
        extra = f" {self._extra_args.strip()}" if self._extra_args.strip() else ""

        cmd = (
            f"mkdir -p {shlex.quote(self._DATA_DIR)} && "
            f"{self._VENV_DIR}/bin/penna"
            f" --trust"
            f" --base-url {shlex.quote(base_url)}"
            f" --api-key {shlex.quote(api_key)}"
            f" --model {shlex.quote(raw_model)}"
            f" --mode {shlex.quote(self._permission_mode)}"
            f"{extra}"
            f" --output-format stream-json"
            f" -p {shlex.quote(instruction)}"
            f" > {shlex.quote(output_path)}"
            f" 2> {shlex.quote(stderr_path)}"
        )
        await self.exec_as_agent(environment, command=cmd, env=env)

    def populate_context_post_run(self, context: AgentContext) -> None:
        output_path = self.logs_dir / self._OUTPUT_FILENAME
        if not output_path.exists():
            return
        stats = parse_penna_stream_jsonl(output_path.read_text(encoding="utf-8", errors="replace"))
        if stats["saw_usage"]:
            context.n_input_tokens = stats["prompt_tokens"]
            context.n_output_tokens = stats["completion_tokens"]
            context.n_cache_tokens = stats["cached_tokens"]
        meta = dict(context.metadata or {})
        meta.update(
            {
                "first_turn_prompt_tokens": stats["first_turn_prompt_tokens"],
                "kv_cache_hit_pct": stats["kv_cache_hit_pct"],
                "tool_calls": stats["tool_calls"],
                "tool_errors": stats["tool_errors"],
                "turns": stats["turns"],
                "stop_reason": stats["stop_reason"],
            }
        )
        context.metadata = meta
