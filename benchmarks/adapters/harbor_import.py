"""Importer converting Harbor job directories and MeteringProxy logs into Penna RunMetrics."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from benchmarks.core.failure_tags import classify_failure
from benchmarks.core.telemetry import estimate_cost_usd, parse_penna_stream_jsonl

__all__ = [
    "INFRA_NOISE_THRESHOLD",
    "HarborImportResult",
    "import_harbor_job",
]

INFRA_NOISE_THRESHOLD = 0.01

_INFRA_FAILURE_MARKERS: tuple[str, ...] = (
    "oomkilled",
    "out of memory",
    "cannot allocate memory",
    "memory limit exceeded",
    "exit code 137",
    "exit status 137",
    "container crash",
    "container died",
    "container exited unexpectedly",
    "containererror",
    "dockerexception",
    "docker error",
    "docker daemon",
    "failed to start container",
    "environment setup",
    "environment_setup",
    "environmentsetuperror",
    "env setup failed",
    "failed to build image",
    "image pull",
    "pull access denied",
    "builderror",
    "no space left on device",
)

_INFRA_WORD_RX = re.compile(r"\boom\b")

_DATASET_AXIS_MAP: dict[str, str] = {
    "terminal-bench-science": "terminal_bench_science",
    "swebench-pro": "swebench_pro",
    "swebench-live": "swebench_live",
    "swebench-lite": "swebench_lite",
    "swebench-verified": "swebench_verified",
    "aider-polyglot": "aider_polyglot_6lang",
    "tau2-bench": "tau2_bench",
}


@dataclass(frozen=True)
class HarborImportResult:
    """Normalized benchmark records and run metadata imported from a Harbor job directory."""

    run_meta: dict[str, object]
    records: list[dict[str, object]]
    trials_imported: int
    warnings: tuple[str, ...]
    infra_failure_count: int = 0
    infra_failure_rate: float = 0.0
    infra_noise_warning: str = ""


def _is_infra_failure(
    record: Mapping[str, object],
    trial_doc: Mapping[str, object],
) -> bool:
    """Detect OOM, container-crash, and environment-setup failures on a failed trial."""
    if bool(record.get("passed")):
        return False
    if _as_int(record.get("rc")) == 137:
        return True
    parts: list[str] = [
        str(record.get("grade_reason") or ""),
        str(record.get("stderr_tail") or ""),
    ]
    exc_raw = trial_doc.get("exception_info")
    if isinstance(exc_raw, Mapping):
        parts.append(str(exc_raw.get("exception_type") or exc_raw.get("type") or ""))
        parts.append(str(exc_raw.get("exception_message") or exc_raw.get("message") or ""))
    elif exc_raw:
        parts.append(str(exc_raw))
    haystack = " ".join(parts).lower()
    if not haystack.strip():
        return False
    if _INFRA_WORD_RX.search(haystack):
        return True
    return any(marker in haystack for marker in _INFRA_FAILURE_MARKERS)


def _as_int(value: object, default: int = 0) -> int:
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, str):
        try:
            return int(value.strip())
        except ValueError:
            return default
    return default


def _as_float(value: object, default: float = 0.0) -> float:
    if isinstance(value, bool):
        return default
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value.strip())
        except ValueError:
            return default
    return default


def _as_mapping(value: object) -> Mapping[str, object]:
    if isinstance(value, Mapping):
        return {str(k): v for k, v in value.items()}
    return {}


def _compute_kv_cache_hit_pct(prompt_tokens: int, cached_tokens: int) -> float:
    if cached_tokens <= 0:
        return 0.0
    denom = prompt_tokens if prompt_tokens >= cached_tokens else (prompt_tokens + cached_tokens)
    if denom <= 0:
        return 0.0
    return round(100.0 * cached_tokens / denom, 2)


def _parse_iso_elapsed(started_at: object, finished_at: object) -> float:
    if not isinstance(started_at, str) or not isinstance(finished_at, str):
        return 0.0
    s_raw = started_at.strip()
    f_raw = finished_at.strip()
    if not s_raw or not f_raw:
        return 0.0
    try:
        t0 = datetime.fromisoformat(s_raw.replace("Z", "+00:00"))
        t1 = datetime.fromisoformat(f_raw.replace("Z", "+00:00"))
        delta = (t1 - t0).total_seconds()
        return round(max(0.0, delta), 3)
    except ValueError:
        return 0.0


def _strip_quotes(raw: str) -> str:
    text = raw.strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in ('"', "'"):
        return text[1:-1]
    return text


def _parse_simple_config_yaml(path: Path) -> dict[str, object]:
    """Extract top-level metadata from a Harbor config.yaml without external YAML libraries."""
    if not path.is_file():
        return {}
    raw = path.read_text(encoding="utf-8", errors="replace")
    meta: dict[str, object] = {}
    section = ""
    for line in raw.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(line) - len(line.lstrip(" "))
        if indent == 0:
            if ":" not in stripped:
                continue
            key, val = stripped.split(":", 1)
            key = key.strip()
            val = val.strip()
            if not val:
                section = key
            else:
                section = ""
                if key == "n_attempts":
                    meta["n_attempts"] = _as_int(val, 1)
                elif key in ("job_name", "jobs_dir"):
                    meta[key] = _strip_quotes(val)
        elif section == "datasets":
            clean = stripped.lstrip("- ").strip()
            if clean.startswith("name:") and "dataset_name" not in meta:
                meta["dataset_name"] = _strip_quotes(clean.split(":", 1)[1])
            elif clean.startswith("version:") and "dataset_version" not in meta:
                meta["dataset_version"] = _strip_quotes(clean.split(":", 1)[1])
        elif section == "agents":
            clean = stripped.lstrip("- ").strip()
            if clean.startswith("model_name:") and "model" not in meta:
                meta["model"] = _strip_quotes(clean.split(":", 1)[1])
    return meta


def _infer_axis(dataset_name: str, dataset_version: str) -> str:
    clean = dataset_name.strip().lower()
    if clean == "terminal-bench":
        ver = dataset_version.strip().lower()
        if ver.startswith("4"):
            return "terminal_bench_4_1"
        if ver.startswith("2"):
            return "terminal_bench_2"
        return "terminal_bench"
    if clean in _DATASET_AXIS_MAP:
        return _DATASET_AXIS_MAP[clean]
    slug = re.sub(r"[^a-z0-9]+", "_", clean).strip("_")
    return slug or "harbor"


def _read_json_object(path: Path) -> dict[str, object] | None:
    if not path.is_file():
        return None
    try:
        parsed = json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except ValueError:
        return None
    if isinstance(parsed, dict):
        return {str(k): v for k, v in parsed.items()}
    return None


def _parse_reward_value(raw: object) -> tuple[bool, float] | None:
    if isinstance(raw, bool):
        return raw, (1.0 if raw else 0.0)
    if isinstance(raw, (int, float)):
        fval = float(raw)
        return (fval >= 1.0), fval
    if isinstance(raw, str):
        cleaned = raw.strip().lower()
        if cleaned in ("true", "pass", "passed"):
            return True, 1.0
        if cleaned in ("false", "fail", "failed"):
            return False, 0.0
        try:
            fval = float(cleaned)
            return (fval >= 1.0), fval
        except ValueError:
            return None
    return None


def _extract_reward(
    trial_doc: Mapping[str, object],
    trial_dir: Path,
) -> tuple[bool, str, float | None]:
    verifier = _as_mapping(trial_doc.get("verifier_result"))
    rewards_map = _as_mapping(verifier.get("rewards"))
    candidates: list[object] = []
    if "reward" in rewards_map:
        candidates.append(rewards_map["reward"])
    if "reward" in verifier:
        candidates.append(verifier["reward"])
    if rewards_map:
        for val in rewards_map.values():
            candidates.append(val)

    for candidate in candidates:
        parsed = _parse_reward_value(candidate)
        if parsed is not None:
            passed, score = parsed
            return passed, f"harbor_reward={score:g}", score

    reward_txt = trial_dir / "verifier" / "reward.txt"
    if reward_txt.is_file():
        text = reward_txt.read_text(encoding="utf-8", errors="replace").strip()
        parsed = _parse_reward_value(text)
        if parsed is not None:
            passed, score = parsed
            return passed, f"reward.txt={score:g}", score

    return False, "missing_verifier_reward", None


def _extract_atif_fallback(trial_dir: Path) -> dict[str, object]:
    """Extract fallback token, turn, and tool stats from ATIF agent/trajectory.json."""
    traj_path = trial_dir / "agent" / "trajectory.json"
    doc = _read_json_object(traj_path)
    if doc is None:
        return {}

    final_metrics = _as_mapping(doc.get("final_metrics"))
    prompt_tokens = _as_int(
        final_metrics.get("total_prompt_tokens", final_metrics.get("prompt_tokens"))
    )
    cached_tokens = _as_int(
        final_metrics.get("total_cached_tokens", final_metrics.get("cached_tokens"))
    )
    completion_tokens = _as_int(
        final_metrics.get("total_completion_tokens", final_metrics.get("completion_tokens"))
    )

    turns = 0
    tool_calls = 0
    tool_errors = 0
    final_text = ""
    turn1_prompt = 0
    turn1_cached = 0
    step_prompt = 0
    step_cached = 0
    step_completion = 0

    raw_steps = doc.get("steps")
    if isinstance(raw_steps, list):
        for step_obj in raw_steps:
            step = _as_mapping(step_obj)
            source = str(step.get("source") or "").strip().lower()
            if source == "agent":
                turns += 1
                msg = str(step.get("message") or "").strip()
                if msg:
                    final_text = msg
            raw_tcs = step.get("tool_calls")
            if isinstance(raw_tcs, list):
                tool_calls += len(raw_tcs)
            obs = _as_mapping(step.get("observation"))
            obs_results = obs.get("results")
            if isinstance(obs_results, list):
                for res_obj in obs_results:
                    res = _as_mapping(res_obj)
                    if bool(res.get("is_error")) or res.get("ok") is False:
                        tool_errors += 1
            metrics = _as_mapping(step.get("metrics"))
            if metrics:
                p = _as_int(metrics.get("prompt_tokens"))
                c = _as_int(metrics.get("cached_tokens"))
                o = _as_int(metrics.get("completion_tokens"))
                if turn1_prompt == 0 and p > 0:
                    turn1_prompt = p
                    turn1_cached = c
                step_prompt += p
                step_cached += c
                step_completion += o

    if prompt_tokens == 0 and step_prompt > 0:
        prompt_tokens = step_prompt
    if cached_tokens == 0 and step_cached > 0:
        cached_tokens = step_cached
    if completion_tokens == 0 and step_completion > 0:
        completion_tokens = step_completion

    return {
        "prompt_tokens": prompt_tokens,
        "cached_tokens": cached_tokens,
        "completion_tokens": completion_tokens,
        "turn1_prompt_tokens": turn1_prompt,
        "turn1_cached_tokens": turn1_cached,
        "turns": turns,
        "tool_calls": tool_calls,
        "tool_errors": tool_errors,
        "final_text": final_text,
    }


def _load_proxy_log(proxy_log_path: Path | None, warnings: list[str]) -> list[dict[str, object]]:
    if proxy_log_path is None:
        return []
    if not proxy_log_path.is_file():
        warnings.append(f"MeteringProxy log not found: {proxy_log_path}")
        return []
    entries: list[dict[str, object]] = []
    for line_no, line in enumerate(
        proxy_log_path.read_text(encoding="utf-8", errors="replace").splitlines(),
        start=1,
    ):
        stripped = line.strip()
        if not stripped:
            continue
        try:
            parsed = json.loads(stripped)
        except ValueError:
            warnings.append(f"Skipped malformed proxy JSONL line {line_no}")
            continue
        if isinstance(parsed, dict):
            entries.append({str(k): v for k, v in parsed.items()})
    return entries


def _aggregate_proxy_entries(entries: Sequence[Mapping[str, object]]) -> dict[str, object]:
    prompt_tokens = sum(_as_int(e.get("prompt_tokens")) for e in entries)
    cached_tokens = sum(_as_int(e.get("cached_tokens")) for e in entries)
    completion_tokens = sum(_as_int(e.get("completion_tokens")) for e in entries)
    retries = sum(1 for e in entries if bool(e.get("is_retry")))
    ttfts = [
        _as_float(e.get("ttft_ms"))
        for e in entries
        if isinstance(e.get("ttft_ms"), (int, float)) and not isinstance(e.get("ttft_ms"), bool)
    ]
    mean_ttft = round(sum(ttfts) / len(ttfts), 3) if ttfts else None
    first_prompt = 0
    first_cached = 0
    for e in entries:
        p = _as_int(e.get("prompt_tokens"))
        if p > 0:
            first_prompt = p
            first_cached = _as_int(e.get("cached_tokens"))
            break
    return {
        "requests": len(entries),
        "retries": retries,
        "prompt_tokens": prompt_tokens,
        "cached_tokens": cached_tokens,
        "completion_tokens": completion_tokens,
        "turn1_prompt_tokens": first_prompt,
        "turn1_cached_tokens": first_cached,
        "mean_ttft_ms": mean_ttft,
    }


def _reconcile_proxy_logs(
    records: list[dict[str, object]],
    trial_names: Sequence[str],
    proxy_entries: Sequence[Mapping[str, object]],
    *,
    job_name: str,
    warnings: list[str],
) -> bool:
    if not proxy_entries or not records:
        return False

    by_tag: dict[str, list[Mapping[str, object]]] = {}
    for entry in proxy_entries:
        tag = str(entry.get("tag") or "").strip()
        by_tag.setdefault(tag, []).append(entry)

    matched_any = False
    unmatched_indices: list[int] = []

    for idx, rec in enumerate(records):
        trial_name = trial_names[idx]
        harness = str(rec.get("harness") or "")
        task_id = str(rec.get("task_id") or "")
        candidate_tags = [
            trial_name,
            f"{harness}:{task_id}",
            f"{harness}__{task_id}",
            task_id,
        ]
        matched_entries: list[Mapping[str, object]] | None = None
        for tag in candidate_tags:
            if tag and tag in by_tag:
                matched_entries = by_tag[tag]
                break
        if matched_entries is not None:
            _apply_proxy_stats(rec, _aggregate_proxy_entries(matched_entries))
            matched_any = True
        else:
            unmatched_indices.append(idx)

    if unmatched_indices and not matched_any:
        fallback_entries = by_tag.get(job_name) or by_tag.get("") or list(proxy_entries)
        if len(records) == 1:
            _apply_proxy_stats(records[0], _aggregate_proxy_entries(fallback_entries))
            matched_any = True
        elif len(fallback_entries) == len(records):
            for idx, entry in enumerate(fallback_entries):
                _apply_proxy_stats(records[idx], _aggregate_proxy_entries([entry]))
            matched_any = True
        else:
            warnings.append(
                f"Could not uniquely match {len(proxy_entries)} proxy log entries to "
                f"{len(records)} Harbor trials by tag or order."
            )
    return matched_any


def _apply_proxy_stats(rec: dict[str, object], stats: Mapping[str, object]) -> None:
    p_tok = _as_int(stats.get("prompt_tokens"))
    c_tok = _as_int(stats.get("cached_tokens"))
    o_tok = _as_int(stats.get("completion_tokens"))

    if p_tok > 0:
        rec["prompt_tokens"] = p_tok
    if c_tok > 0:
        rec["cached_tokens"] = c_tok
    if o_tok > 0:
        rec["completion_tokens"] = o_tok
    if _as_int(rec.get("turn1_prompt_tokens")) == 0 and _as_int(stats.get("turn1_prompt_tokens")) > 0:
        rec["turn1_prompt_tokens"] = _as_int(stats.get("turn1_prompt_tokens"))
        rec["turn1_cached_tokens"] = _as_int(stats.get("turn1_cached_tokens"))

    rec["kv_cache_hit_pct"] = _compute_kv_cache_hit_pct(
        _as_int(rec.get("prompt_tokens")),
        _as_int(rec.get("cached_tokens")),
    )

    details = dict(_as_mapping(rec.get("grade_details")))
    details["proxy_requests"] = _as_int(stats.get("requests"))
    details["proxy_retries"] = _as_int(stats.get("retries"))
    if stats.get("mean_ttft_ms") is not None:
        details["proxy_mean_ttft_ms"] = stats["mean_ttft_ms"]
    rec["grade_details"] = details


def _discover_trial_dirs(resolved_job: Path) -> list[Path]:
    trial_dirs: list[Path] = []
    for child in sorted(resolved_job.iterdir(), key=lambda p: p.name):
        if not child.is_dir():
            continue
        if (child / "result.json").is_file() or (child / "verifier" / "reward.txt").is_file():
            trial_dirs.append(child)
    return trial_dirs


def _read_stderr_tail(path: Path, max_chars: int = 1200) -> str:
    if not path.is_file():
        return ""
    text = path.read_text(encoding="utf-8", errors="replace").strip()
    if len(text) > max_chars:
        return text[-max_chars:]
    return text


def import_harbor_job(
    job_dir: Path,
    *,
    proxy_log_path: Path | None = None,
    model_override: str = "",
) -> HarborImportResult:
    """Import a Harbor job directory into canonical Penna RunMetrics records and run_meta."""
    resolved = job_dir.resolve()
    if not resolved.is_dir():
        raise FileNotFoundError(f"Harbor job directory not found: {job_dir}")

    warnings: list[str] = []
    cfg_meta = _parse_simple_config_yaml(resolved / "config.yaml")
    top_result = _read_json_object(resolved / "result.json") or {}

    job_name = str(
        top_result.get("job_name")
        or cfg_meta.get("job_name")
        or resolved.name
    )
    dataset_name = str(cfg_meta.get("dataset_name") or "").strip()
    dataset_version = str(cfg_meta.get("dataset_version") or "").strip()
    top_model = str(cfg_meta.get("model") or "").strip()

    trial_dirs = _discover_trial_dirs(resolved)
    if not trial_dirs:
        warnings.append(f"No trial subdirectories found under {resolved}")

    records: list[dict[str, object]] = []
    trial_names: list[str] = []
    trial_edit_failures: list[int] = []
    trial_infra_flags: list[bool] = []
    trial_counter: dict[tuple[str, str], int] = {}
    observed_models: list[str] = []

    for trial_dir in trial_dirs:
        trial_doc = _read_json_object(trial_dir / "result.json") or {}
        trial_name = str(trial_doc.get("trial_name") or trial_dir.name)
        trial_names.append(trial_name)

        raw_task = str(trial_doc.get("task_name") or "").strip()
        if not raw_task:
            raw_task = trial_dir.name.split("__", 1)[0]

        agent_info = _as_mapping(trial_doc.get("agent_info"))
        harness = str(agent_info.get("name") or "").strip() or "unknown"

        model_info = _as_mapping(agent_info.get("model_info"))
        trial_cfg = _as_mapping(trial_doc.get("config"))
        trial_agent_cfg = _as_mapping(trial_cfg.get("agent"))
        trial_model = (
            model_override.strip()
            or str(model_info.get("name") or "").strip()
            or str(trial_agent_cfg.get("model_name") or "").strip()
            or top_model
        )
        if trial_model and trial_model not in observed_models:
            observed_models.append(trial_model)

        agent_result = _as_mapping(trial_doc.get("agent_result"))
        agent_meta = _as_mapping(agent_result.get("metadata"))

        prompt_tokens = _as_int(agent_result.get("n_input_tokens"))
        completion_tokens = _as_int(agent_result.get("n_output_tokens"))
        cached_tokens = _as_int(agent_result.get("n_cache_tokens"))
        turn1_prompt_tokens = _as_int(
            agent_meta.get("first_turn_prompt_tokens", agent_meta.get("turn1_prompt_tokens"))
        )
        turn1_cached_tokens = _as_int(agent_meta.get("turn1_cached_tokens"))
        tool_calls = _as_int(agent_meta.get("tool_calls"))
        tool_errors = _as_int(agent_meta.get("tool_errors"))
        turns = _as_int(agent_meta.get("turns"))
        stop_reason = str(agent_meta.get("stop_reason") or "").strip()
        loop_aborted = bool(agent_meta.get("loop_aborted"))
        compaction_count = _as_int(agent_meta.get("compaction_count"))
        memories_selected = _as_int(agent_meta.get("memories_selected"))
        subagent_spawns = _as_int(agent_meta.get("subagent_spawns"))
        worktrees_created = _as_int(agent_meta.get("worktrees_created"))
        edit_failures = _as_int(agent_meta.get("edit_failures"))
        final_text = str(agent_meta.get("final_text") or "")

        raw_err_samples = agent_meta.get("tool_error_samples")
        tool_error_samples: list[str] = (
            [str(item) for item in raw_err_samples]
            if isinstance(raw_err_samples, list)
            else []
        )

        penna_jsonl = trial_dir / "agent" / "penna.jsonl"
        raw_events_path = ""
        if penna_jsonl.is_file():
            raw_events_path = penna_jsonl.relative_to(resolved).as_posix()
            if prompt_tokens == 0 and turns == 0 and tool_calls == 0:
                tel = parse_penna_stream_jsonl(penna_jsonl)
                prompt_tokens = tel.prompt_tokens
                cached_tokens = tel.cached_tokens
                completion_tokens = tel.completion_tokens
                turn1_prompt_tokens = tel.turn1_prompt_tokens
                turn1_cached_tokens = tel.turn1_cached_tokens
                tool_calls = tel.tool_calls
                tool_errors = tel.tool_errors
                turns = tel.turns
                stop_reason = stop_reason or tel.stop_reason
                loop_aborted = loop_aborted or tel.loop_aborted
                compaction_count = max(compaction_count, tel.compaction_count)
                memories_selected = max(memories_selected, tel.memories_selected)
                subagent_spawns = max(subagent_spawns, tel.subagent_spawns)
                worktrees_created = max(worktrees_created, tel.worktrees_created)
                edit_failures = max(edit_failures, tel.edit_failures)
                if not tool_error_samples and tel.tool_error_samples:
                    tool_error_samples = list(tel.tool_error_samples)
                if not final_text:
                    final_text = tel.final_text

        atif = _extract_atif_fallback(trial_dir)
        if atif:
            if not raw_events_path:
                raw_events_path = (trial_dir / "agent" / "trajectory.json").relative_to(resolved).as_posix()
            if prompt_tokens == 0:
                prompt_tokens = _as_int(atif.get("prompt_tokens"))
            if cached_tokens == 0:
                cached_tokens = _as_int(atif.get("cached_tokens"))
            if completion_tokens == 0:
                completion_tokens = _as_int(atif.get("completion_tokens"))
            if turn1_prompt_tokens == 0:
                turn1_prompt_tokens = _as_int(atif.get("turn1_prompt_tokens"))
                turn1_cached_tokens = _as_int(atif.get("turn1_cached_tokens"))
            if turns == 0:
                turns = _as_int(atif.get("turns"))
            if tool_calls == 0:
                tool_calls = _as_int(atif.get("tool_calls"))
            if tool_errors == 0:
                tool_errors = _as_int(atif.get("tool_errors"))
            if not final_text:
                final_text = str(atif.get("final_text") or "")

        passed, grade_reason, reward_score = _extract_reward(trial_doc, trial_dir)
        grade_details: dict[str, object] = {"trial_name": trial_name}
        if reward_score is not None:
            grade_details["reward"] = reward_score
        if edit_failures > 0:
            grade_details["edit_failures"] = edit_failures

        rc = 0
        timed_out = False
        exc_raw = trial_doc.get("exception_info")
        if exc_raw:
            passed = False
            rc = 1
            if isinstance(exc_raw, Mapping):
                exc_type = str(exc_raw.get("exception_type") or exc_raw.get("type") or "Exception")
                exc_msg = str(exc_raw.get("exception_message") or exc_raw.get("message") or "")
                grade_reason = f"{exc_type}: {exc_msg}".strip(": ")
                grade_details["exception_type"] = exc_type
            else:
                grade_reason = str(exc_raw)
            if "timeout" in grade_reason.lower():
                timed_out = True
                stop_reason = stop_reason or "timeout"
            else:
                stop_reason = stop_reason or "error"

        elapsed_s = _parse_iso_elapsed(trial_doc.get("started_at"), trial_doc.get("finished_at"))
        if elapsed_s == 0.0:
            elapsed_s = round(_as_float(trial_doc.get("elapsed_s")), 3)

        trace_dir = trial_dir / "agent" / "penna-trace"
        trace_dir_path = trace_dir.relative_to(resolved).as_posix() if trace_dir.is_dir() else ""
        stderr_tail = _read_stderr_tail(trial_dir / "agent" / "penna.stderr")

        pair_key = (harness, raw_task)
        explicit_idx = trial_doc.get("trial_idx")
        if isinstance(explicit_idx, int) and not isinstance(explicit_idx, bool) and explicit_idx >= 0:
            trial_idx = explicit_idx
            trial_counter[pair_key] = max(trial_counter.get(pair_key, 0), trial_idx + 1)
        else:
            trial_idx = trial_counter.get(pair_key, 0)
            trial_counter[pair_key] = trial_idx + 1

        trial_dataset = dataset_name or str(trial_doc.get("dataset_name") or "harbor")
        source_dataset = (
            f"{trial_dataset}@{dataset_version}" if dataset_version else trial_dataset
        )
        axis = _infer_axis(trial_dataset, dataset_version)

        kv_cache_hit_pct = (
            round(_as_float(agent_meta.get("kv_cache_hit_pct")), 2)
            if agent_meta.get("kv_cache_hit_pct") is not None
            else _compute_kv_cache_hit_pct(prompt_tokens, cached_tokens)
        )

        record: dict[str, object] = {
            "harness": harness,
            "task_id": raw_task,
            "axis": axis,
            "source_dataset": source_dataset,
            "passed": passed,
            "grade_reason": grade_reason,
            "grade_details": grade_details,
            "elapsed_s": elapsed_s,
            "rc": rc,
            "timed_out": timed_out,
            "stop_reason": stop_reason,
            "loop_aborted": loop_aborted,
            "turns": turns,
            "prompt_tokens": prompt_tokens,
            "cached_tokens": cached_tokens,
            "completion_tokens": completion_tokens,
            "kv_cache_hit_pct": kv_cache_hit_pct,
            "turn1_prompt_tokens": turn1_prompt_tokens,
            "turn1_cached_tokens": turn1_cached_tokens,
            "tool_calls": tool_calls,
            "tool_errors": tool_errors,
            "tool_error_samples": tool_error_samples,
            "compaction_count": compaction_count,
            "memories_selected": memories_selected,
            "subagent_spawns": subagent_spawns,
            "worktrees_created": worktrees_created,
            "trial_idx": trial_idx,
            "cost_usd": None,
            "failure_category": None,
            "raw_events_path": raw_events_path,
            "deliverable_path": "",
            "trace_dir_path": trace_dir_path,
            "stderr_tail": stderr_tail,
            "final_text": final_text,
        }
        records.append(record)
        trial_edit_failures.append(edit_failures)
        trial_infra_flags.append(_is_infra_failure(record, trial_doc))

    proxy_entries = _load_proxy_log(proxy_log_path, warnings)
    proxy_reconciled = _reconcile_proxy_logs(
        records,
        trial_names,
        proxy_entries,
        job_name=job_name,
        warnings=warnings,
    )

    resolved_model = model_override.strip() or (observed_models[0] if observed_models else top_model)
    pricing_model = resolved_model.split("/", 1)[-1] if "/" in resolved_model else resolved_model

    for rec, rec_edit_failures in zip(records, trial_edit_failures):
        cost = (
            estimate_cost_usd(
                pricing_model,
                prompt_tokens=_as_int(rec.get("prompt_tokens")),
                cached_tokens=_as_int(rec.get("cached_tokens")),
                completion_tokens=_as_int(rec.get("completion_tokens")),
            )
            if pricing_model
            else None
        )
        rec["cost_usd"] = cost
        classification = classify_failure(rec, edit_failures=rec_edit_failures)
        rec["failure_category"] = classification.category if classification is not None else None

    harnesses = sorted({str(r["harness"]) for r in records})
    axes = sorted({str(r["axis"]) for r in records})
    max_attempts = max(
        _as_int(cfg_meta.get("n_attempts"), 1),
        max((_as_int(r.get("trial_idx")) + 1 for r in records), default=1),
    )

    infra_failure_count = sum(1 for flag in trial_infra_flags if flag)
    infra_failure_rate = round(infra_failure_count / len(records), 4) if records else 0.0
    infra_noise_warning = ""
    if infra_failure_rate > INFRA_NOISE_THRESHOLD:
        infra_noise_warning = (
            f"Infrastructure failure rate {infra_failure_rate * 100:.2f}% "
            f"({infra_failure_count}/{len(records)} trials) exceeds "
            f"{INFRA_NOISE_THRESHOLD * 100:.2f}% threshold; results may reflect "
            "OOM, container crash, or environment setup noise."
        )
        warnings.append(infra_noise_warning)

    run_meta: dict[str, object] = {
        "source": "harbor",
        "job_name": job_name,
        "job_dir": str(resolved),
        "dataset": dataset_name or "harbor",
        "dataset_version": dataset_version,
        "model": resolved_model,
        "harnesses": harnesses,
        "axes": axes,
        "trials_imported": len(records),
        "n_attempts": max_attempts,
        "proxy_reconciled": proxy_reconciled,
        "infra_failure_count": infra_failure_count,
        "infra_failure_rate": infra_failure_rate,
        "infra_noise_warning": infra_noise_warning,
        "imported_at_utc": datetime.now(timezone.utc).isoformat(),
    }

    return HarborImportResult(
        run_meta=run_meta,
        records=records,
        trials_imported=len(records),
        warnings=tuple(warnings),
        infra_failure_count=infra_failure_count,
        infra_failure_rate=infra_failure_rate,
        infra_noise_warning=infra_noise_warning,
    )
