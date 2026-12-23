"""Shared local model and sampling configuration for Penna benchmark CLIs.

Stores reusable endpoint, model, sampling, and concurrency defaults in a
git-ignored JSON file (`benchmarks/bench.local.json` by default) so users do
not have to repeat `--base-url`, `--model`, or sampling flags on every command.

Resolution precedence (highest to lowest):
1. Explicit CLI flag
2. `BENCH_*` environment variable (plus `OPENAI_API_KEY` fallback for `api_key`)
3. Saved JSON config file (`--config`, `BENCH_CONFIG`, or `benchmarks/bench.local.json`)
4. Built-in default
"""

from __future__ import annotations

import json
import math
import os
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

BENCH_ROOT = Path(__file__).resolve().parent
DEFAULT_CONFIG_PATH = BENCH_ROOT / "bench.local.json"
CONFIG_ENV_VAR = "BENCH_CONFIG"

ConfigScalar = str | int | float | None

ENV_VAR_MAP: dict[str, tuple[str, ...]] = {
    "base_url": ("BENCH_BASE_URL",),
    "model": ("BENCH_MODEL",),
    "api_key": ("BENCH_API_KEY", "OPENAI_API_KEY"),
    "temperature": ("BENCH_TEMPERATURE",),
    "top_p": ("BENCH_TOP_P",),
    "max_tokens": ("BENCH_MAX_TOKENS",),
    "seed": ("BENCH_SEED",),
    "timeout": ("BENCH_TIMEOUT",),
    "workers": ("BENCH_WORKERS",),
    "concurrency": ("BENCH_CONCURRENCY",),
}

VALID_CONFIG_KEYS: frozenset[str] = frozenset(ENV_VAR_MAP.keys())


@dataclass(frozen=True)
class BenchConfig:
    """Effective benchmark model, sampling, and execution defaults."""

    base_url: str = "http://127.0.0.1:8080/v1"
    model: str = "qwen4-35b-a3b-compact"
    api_key: str = "local"
    temperature: float | None = None
    top_p: float | None = None
    max_tokens: int | None = None
    seed: int | None = None
    timeout: float = 300.0
    workers: int = 1
    concurrency: int = 1


DEFAULTS = BenchConfig()


def resolve_config_path(
    explicit: str | Path | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> Path:
    """Resolve the active benchmark config path from CLI, env, or default."""
    if explicit is not None and str(explicit).strip():
        return Path(str(explicit).strip()).expanduser()
    env_map = os.environ if env is None else env
    env_path = env_map.get(CONFIG_ENV_VAR, "").strip()
    if env_path:
        return Path(env_path).expanduser()
    return DEFAULT_CONFIG_PATH


def _parse_str_field(name: str, raw: object, *, source: str) -> str:
    if not isinstance(raw, str):
        raise ValueError(f"{source}: '{name}' must be a string (got {type(raw).__name__})")
    value = raw.strip()
    if not value:
        raise ValueError(f"{source}: '{name}' must not be empty")
    return value


def _parse_float_field(
    name: str,
    raw: object,
    *,
    source: str,
    allow_none: bool,
    min_value: float | None = None,
    max_value: float | None = None,
    strictly_positive: bool = False,
) -> float | None:
    if raw is None:
        if allow_none:
            return None
        raise ValueError(f"{source}: '{name}' must be a number, not null")
    if isinstance(raw, bool):
        raise ValueError(f"{source}: '{name}' must be a number, not bool")
    if isinstance(raw, (int, float)):
        val = float(raw)
    elif isinstance(raw, str):
        text = raw.strip()
        if not text:
            if allow_none:
                return None
            raise ValueError(f"{source}: '{name}' must not be empty")
        try:
            val = float(text)
        except ValueError as err:
            raise ValueError(f"{source}: '{name}' must be a valid float (got {raw!r})") from err
    else:
        raise ValueError(f"{source}: '{name}' must be a number (got {type(raw).__name__})")

    if not math.isfinite(val):
        raise ValueError(f"{source}: '{name}' must be finite (got {val})")
    if strictly_positive and val <= 0.0:
        raise ValueError(f"{source}: '{name}' must be > 0 (got {val})")
    if min_value is not None and val < min_value:
        raise ValueError(f"{source}: '{name}' must be >= {min_value} (got {val})")
    if max_value is not None and val > max_value:
        raise ValueError(f"{source}: '{name}' must be <= {max_value} (got {val})")
    return val


def _parse_int_field(
    name: str,
    raw: object,
    *,
    source: str,
    allow_none: bool,
    min_value: int | None = None,
) -> int | None:
    if raw is None:
        if allow_none:
            return None
        raise ValueError(f"{source}: '{name}' must be an integer, not null")
    if isinstance(raw, bool):
        raise ValueError(f"{source}: '{name}' must be an integer, not bool")
    if isinstance(raw, int):
        val = raw
    elif isinstance(raw, str):
        text = raw.strip()
        if not text:
            if allow_none:
                return None
            raise ValueError(f"{source}: '{name}' must not be empty")
        try:
            val = int(text)
        except ValueError as err:
            raise ValueError(f"{source}: '{name}' must be a valid integer (got {raw!r})") from err
    else:
        raise ValueError(f"{source}: '{name}' must be an integer (got {type(raw).__name__})")

    if min_value is not None and val < min_value:
        raise ValueError(f"{source}: '{name}' must be >= {min_value} (got {val})")
    return val


def validate_field(name: str, raw: object, *, source: str) -> ConfigScalar:
    """Validate and coerce a single benchmark config field."""
    if name not in VALID_CONFIG_KEYS:
        raise ValueError(f"{source}: unknown config key {name!r}")
    if name in ("base_url", "model", "api_key"):
        return _parse_str_field(name, raw, source=source)
    if name == "temperature":
        return _parse_float_field(name, raw, source=source, allow_none=True, min_value=0.0)
    if name == "top_p":
        return _parse_float_field(name, raw, source=source, allow_none=True, min_value=0.0, max_value=1.0)
    if name == "max_tokens":
        return _parse_int_field(name, raw, source=source, allow_none=True, min_value=1)
    if name == "seed":
        return _parse_int_field(name, raw, source=source, allow_none=True)
    if name == "timeout":
        return _parse_float_field(name, raw, source=source, allow_none=False, strictly_positive=True)
    if name in ("workers", "concurrency"):
        return _parse_int_field(name, raw, source=source, allow_none=False, min_value=1)
    raise ValueError(f"{source}: unsupported config key {name!r}")


def load_config_file(path: Path, *, require_exists: bool = False) -> dict[str, ConfigScalar]:
    """Read and validate a saved benchmark JSON config file."""
    if not path.is_file():
        if require_exists:
            raise ValueError(f"Benchmark config file not found: {path}")
        return {}
    try:
        raw_text = path.read_text(encoding="utf-8")
        parsed: object = json.loads(raw_text)
    except (OSError, ValueError) as err:
        raise ValueError(f"Failed to read benchmark config {path}: {err}") from err

    if not isinstance(parsed, dict):
        raise ValueError(f"Benchmark config {path} must be a JSON object")

    cleaned: dict[str, ConfigScalar] = {}
    for key, val in parsed.items():
        if not isinstance(key, str):
            raise ValueError(f"Benchmark config {path} contains non-string key")
        cleaned[key] = validate_field(key, val, source=str(path))
    return cleaned


def load_effective_config(
    *,
    config_path: str | Path | None = None,
    env: Mapping[str, str] | None = None,
    require_explicit_exists: bool = False,
) -> tuple[BenchConfig, dict[str, str], Path]:
    """Load effective defaults by merging saved config file and `BENCH_*` env vars."""
    env_map = os.environ if env is None else env
    explicit_given = config_path is not None and str(config_path).strip() != ""
    path = resolve_config_path(config_path, env=env_map)
    file_data = load_config_file(path, require_exists=require_explicit_exists and explicit_given)

    base_url = DEFAULTS.base_url
    model = DEFAULTS.model
    api_key = DEFAULTS.api_key
    temperature: float | None = DEFAULTS.temperature
    top_p: float | None = DEFAULTS.top_p
    max_tokens: int | None = DEFAULTS.max_tokens
    seed: int | None = DEFAULTS.seed
    timeout = DEFAULTS.timeout
    workers = DEFAULTS.workers
    concurrency = DEFAULTS.concurrency

    sources: dict[str, str] = {key: "default" for key in ENV_VAR_MAP}

    def _apply(key: str, val: ConfigScalar, source_label: str) -> None:
        nonlocal base_url, model, api_key, temperature, top_p, max_tokens, seed, timeout, workers, concurrency
        if key == "base_url" and isinstance(val, str):
            base_url = val
        elif key == "model" and isinstance(val, str):
            model = val
        elif key == "api_key" and isinstance(val, str):
            api_key = val
        elif key == "temperature" and (val is None or isinstance(val, float)):
            temperature = val
        elif key == "top_p" and (val is None or isinstance(val, float)):
            top_p = val
        elif key == "max_tokens" and (val is None or isinstance(val, int)):
            max_tokens = val
        elif key == "seed" and (val is None or isinstance(val, int)):
            seed = val
        elif key == "timeout" and isinstance(val, float):
            timeout = val
        elif key == "workers" and isinstance(val, int):
            workers = val
        elif key == "concurrency" and isinstance(val, int):
            concurrency = val
        else:
            raise ValueError(f"{source_label}: invalid value type for '{key}'")
        sources[key] = source_label

    for key, val in file_data.items():
        _apply(key, val, "file")

    for key, env_names in ENV_VAR_MAP.items():
        for env_name in env_names:
            raw_env = env_map.get(env_name)
            if raw_env is None or not raw_env.strip():
                continue
            validated = validate_field(key, raw_env, source=f"env:{env_name}")
            _apply(key, validated, f"env:{env_name}")
            break

    cfg = BenchConfig(
        base_url=base_url,
        model=model,
        api_key=api_key,
        temperature=temperature,
        top_p=top_p,
        max_tokens=max_tokens,
        seed=seed,
        timeout=timeout,
        workers=workers,
        concurrency=concurrency,
    )
    return cfg, sources, path


def save_config_file(
    updates: Mapping[str, ConfigScalar],
    *,
    config_path: str | Path | None = None,
    env: Mapping[str, str] | None = None,
    merge: bool = True,
) -> Path:
    """Validate and atomically write benchmark settings to the local config file."""
    path = resolve_config_path(config_path, env=env)
    merged: dict[str, ConfigScalar] = load_config_file(path) if merge else {}
    for key, val in updates.items():
        validated = validate_field(key, val, source="cli")
        if validated is None:
            merged.pop(key, None)
        else:
            merged[key] = validated

    ordered = {key: merged[key] for key in ENV_VAR_MAP if key in merged}
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(ordered, indent=2, ensure_ascii=False) + "\n"

    fd, tmp_name = tempfile.mkstemp(prefix=".bench_cfg_", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
        if os.name != "nt":
            os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, path)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise
    return path


def clear_config_file(
    *,
    config_path: str | Path | None = None,
    env: Mapping[str, str] | None = None,
) -> tuple[Path, bool]:
    """Delete the saved benchmark config file if present."""
    path = resolve_config_path(config_path, env=env)
    if path.is_file():
        path.unlink()
        return path, True
    return path, False


def mask_secret(value: str) -> str:
    """Mask non-placeholder API keys before printing config tables."""
    stripped = value.strip()
    if stripped in ("", "local"):
        return stripped or "(empty)"
    if len(stripped) <= 6:
        return "***"
    return f"{stripped[:3]}...{stripped[-2:]}"


def format_config_table(
    cfg: BenchConfig,
    sources: Mapping[str, str],
    config_path: Path,
) -> str:
    """Format an aligned summary table of active benchmark parameters and their sources."""
    rows: list[tuple[str, str, str]] = [
        ("base_url", cfg.base_url, sources.get("base_url", "default")),
        ("model", cfg.model, sources.get("model", "default")),
        ("api_key", mask_secret(cfg.api_key), sources.get("api_key", "default")),
        ("temperature", "unset" if cfg.temperature is None else str(cfg.temperature), sources.get("temperature", "default")),
        ("top_p", "unset" if cfg.top_p is None else str(cfg.top_p), sources.get("top_p", "default")),
        ("max_tokens", "unset" if cfg.max_tokens is None else str(cfg.max_tokens), sources.get("max_tokens", "default")),
        ("seed", "unset" if cfg.seed is None else str(cfg.seed), sources.get("seed", "default")),
        ("timeout", f"{cfg.timeout:g}s", sources.get("timeout", "default")),
        ("workers", str(cfg.workers), sources.get("workers", "default")),
        ("concurrency", str(cfg.concurrency), sources.get("concurrency", "default")),
    ]
    status = "present" if config_path.is_file() else "not saved yet"
    lines = [
        f"Config file: {config_path} ({status})",
        f"{'KEY':<14} {'VALUE':<36} SOURCE",
        "-" * 68,
    ]
    for key, val, src in rows:
        lines.append(f"{key:<14} {val:<36} {src}")
    return "\n".join(lines)
