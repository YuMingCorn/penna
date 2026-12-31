"""Trace export to SFT chat JSONL and Harbor ATIF v2.0 training datasets.

把 trace 轉成訓練資料，支援兩種輸出格式：

- sft（預設）：OpenAI Chat JSONL，每次主對話的模型呼叫一行 {"messages", "tools", "meta"}。
  TRL、Axolotl、LLaMA-Factory 可直接讀；預設跳過出錯的呼叫（include_errors=False）。
- atif：Harbor ATIF v2.0 NDJSON，每條 trajectory（(run_id, agent)）一行，
  保留完整步驟、推理內容、工具呼叫與結果、compaction/rewind 邊界、subagent 父子連結、
  可選的 TITO token IDs/logprobs 與 verifier_signal；預設保留失敗與重試（include_errors=True）。

預設啟用機密遮罩（redact=True，使用 redact_secrets 並納入環境變數中的已知金鑰）；
傳入 --no-redact 或 redact=False 可輸出未遮罩的內容。
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import Literal

from penna.trace._redaction import (
    env_known_secrets,
    redact_value,
    safe_trace_path,
    valid_sha,
)
from penna.trace.diagnostics import load_trace_json, safe_int

ExportFormat = Literal["sft", "atif"]
_EXPORT_FORMATS = ("sft", "atif")
_TITO_KEYS = ("prompt_token_ids", "completion_token_ids", "logprobs")


def _subdir_ready(
    root_resolved: Path,
    subdir: str,
    cache: dict[str, bool] | None,
    *,
    _root_resolved: bool = False,
) -> bool:
    if cache is None:
        return True
    ready = cache.get(subdir)
    if ready is None:
        try:
            ready = safe_trace_path(root_resolved, subdir, _root_resolved=_root_resolved).is_dir()
        except (OSError, ValueError):
            ready = False
        cache[subdir] = ready
    return ready


def _read_manifest_and_events(root: Path, *, _root_resolved: bool = False) -> tuple[dict[str, object], list[dict[str, object]]]:
    root_resolved = root if _root_resolved else root.resolve()
    manifest: dict[str, object] = {}
    if (root_resolved / "manifest.json").is_file():
        try:
            loaded_manifest = load_trace_json(root_resolved, "manifest.json", _root_resolved=True)
            if isinstance(loaded_manifest, dict):
                manifest = loaded_manifest
        except (OSError, ValueError, RecursionError):
            manifest = {}
    try:
        raw_events = safe_trace_path(root_resolved, "events.jsonl", _root_resolved=True).read_bytes()
    except (OSError, ValueError):
        return manifest, []
    rows: list[dict[str, object]] = []
    for line in raw_events.split(b"\n"):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except (ValueError, RecursionError):
            continue                                    # 行程當掉時寫一半的那行
        if isinstance(row, dict):
            rows.append(row)
    return manifest, rows


def _parse_tool_arguments(raw: object) -> object:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                return parsed
        except (ValueError, RecursionError):
            pass
        return raw
    return raw


def _extract_tito(row: dict[str, object]) -> dict[str, object]:
    tito: dict[str, object] = {}
    nested = row.get("tito")
    if isinstance(nested, dict):
        for k in _TITO_KEYS:
            if k in nested and nested[k] is not None:
                tito[k] = nested[k]
    for k in _TITO_KEYS:
        if k not in tito and k in row and row[k] is not None:
            tito[k] = row[k]
    return tito


def _format_tool_calls(raw_calls: object) -> list[dict[str, object]]:
    if not isinstance(raw_calls, list):
        return []
    out: list[dict[str, object]] = []
    for tc in raw_calls:
        if not isinstance(tc, dict):
            continue
        raw_fn = tc.get("function")
        fn: dict[str, object] = raw_fn if isinstance(raw_fn, dict) else {}
        name = fn.get("name") if fn else tc.get("name", "")
        raw_args = fn.get("arguments") if fn else tc.get("arguments", "")
        out.append({
            "id": str(tc.get("id") or ""),
            "name": str(name or ""),
            "arguments": _parse_tool_arguments(raw_args),
        })
    return out


def run_dirs(path: Path | str) -> list[Path]:
    """path 是一個 run 目錄（有 events.jsonl）就是它自己，否則是它底下所有的 run 目錄。"""
    p = Path(path)
    if (p / "events.jsonl").is_file():
        return [p]
    if not p.is_dir():
        return []
    return sorted(child for child in p.iterdir() if child.is_dir() and (child / "events.jsonl").is_file())


def samples(
    root: Path,
    *,
    agents: str = "lead",
    include_errors: bool = False,
    redact: bool = True,
    known_secrets: Iterable[str] | None = None,
) -> Iterator[dict[str, object]]:
    """一個 run 目錄裡的 SFT 訓練樣本。agents：lead（只要主 agent）或 all（子 agent 也要）。"""
    root_resolved = root.resolve()
    secrets = tuple(known_secrets) if known_secrets is not None else (env_known_secrets() if redact else ())
    manifest, rows = _read_manifest_and_events(root_resolved, _root_resolved=True)
    subdir_cache: dict[str, bool] = {}
    for row in rows:
        if row.get("type") != "model_call" or row.get("role") != "turn":
            continue
        if agents == "lead" and row.get("agent") != "lead":
            continue
        failed = bool(row.get("error"))
        if not isinstance(row.get("response_sha"), str) or (failed and not include_errors):
            continue
        msg_shas = row.get("message_shas")
        if not isinstance(msg_shas, list):
            continue
        if not (
            _subdir_ready(root_resolved, "prompts", subdir_cache, _root_resolved=True)
            and _subdir_ready(root_resolved, "messages", subdir_cache, _root_resolved=True)
            and _subdir_ready(root_resolved, "tools", subdir_cache, _root_resolved=True)
        ):
            continue
        try:
            prompt_sha = valid_sha(row.get("prompt_sha"))
            valid_msg_shas = [valid_sha(sha) for sha in msg_shas]
            response_sha = valid_sha(row.get("response_sha"))
            tools_sha = valid_sha(row.get("tools_sha"))
            system = safe_trace_path(root_resolved, f"prompts/{prompt_sha}.txt", _root_resolved=True).read_text(
                encoding="utf-8", errors="surrogatepass"
            )
            messages: list[dict[str, object]] = [{"role": "system", "content": system}] if system else []
            for sha in valid_msg_shas:
                msg = load_trace_json(root_resolved, f"messages/{sha}.json", _root_resolved=True)
                if not isinstance(msg, dict):
                    raise ValueError("trace message must be a JSON object")
                messages.append({k: v for k, v in msg.items() if not k.startswith("_")})
            resp_msg = load_trace_json(root_resolved, f"messages/{response_sha}.json", _root_resolved=True)
            if not isinstance(resp_msg, dict):
                raise ValueError("trace response must be a JSON object")
            messages.append(resp_msg)
            tools = load_trace_json(root_resolved, f"tools/{tools_sha}.json", _root_resolved=True)
        except (OSError, ValueError, KeyError, TypeError, RecursionError):
            continue
        meta: dict[str, object] = {
            "run_id": str(manifest.get("run_id") or root.name),
            "seq": row.get("seq"),
            "agent": row.get("agent"),
            "model": row.get("model"),
            "node": row.get("node", ""),
            "finish": row.get("finish"),
            "usage": row.get("usage") or {},
            "restarts": row.get("restarts", 0),
            "error": row.get("error") or "",
            "sampling": row.get("sampling") or {},
            "harness_version": manifest.get("harness_version", ""),
        }
        sample: dict[str, object] = {"messages": messages, "tools": tools, "meta": meta}
        yield redact_value(sample, redact=redact, known_secrets=secrets)


def _compaction_boundary_step(row: dict[str, object], rtype: str, ts: object) -> dict[str, object]:
    boundary: dict[str, object] = {
        "kind": row.get("kind") or rtype,
        "seq": row.get("seq"),
    }
    for key in ("tokens_before", "tokens_after", "tool_call_ids", "detail"):
        if key in row and row[key] is not None:
            boundary[key] = row[key]
    return {
        "timestamp": ts,
        "source": "system",
        "message": str(row.get("detail") or f"Compaction ({boundary['kind']})"),
        "compaction_boundary": boundary,
    }


def _rewind_boundary_step(row: dict[str, object], ts: object) -> dict[str, object]:
    rewind: dict[str, object] = {
        "checkpoint_id": row.get("checkpoint_id"),
        "label": row.get("label", ""),
        "tree_sha": row.get("tree_sha", ""),
        "turn": row.get("turn"),
        "seq": row.get("seq"),
    }
    return {
        "timestamp": ts,
        "source": "system",
        "message": f"Workspace rewound to checkpoint #{rewind['checkpoint_id']} ({rewind['label']})",
        "rewind_boundary": rewind,
    }


def _append_tool_result(
    row: dict[str, object],
    ts: object,
    steps: list[dict[str, object]],
    call_id_to_step: dict[str, dict[str, object]],
    last_agent_step: dict[str, object] | None,
) -> None:
    tc_id = str(row.get("tool_call_id") or "")
    obs_entry: dict[str, object] = {
        "tool_call_id": tc_id,
        "name": str(row.get("name") or ""),
        "content": row.get("content", ""),
        "is_error": bool(row.get("is_error", False)),
        "exit_code": row.get("exit_code"),
    }
    if row.get("duration_s") is not None:
        obs_entry["duration_s"] = row.get("duration_s")
    if row.get("output_path"):
        obs_entry["output_path"] = row.get("output_path")
    target = call_id_to_step.get(tc_id) or last_agent_step
    if target is not None:
        raw_obs = target.get("observation")
        obs: dict[str, object]
        if isinstance(raw_obs, dict):
            obs = raw_obs
        else:
            obs = {"results": []}
            target["observation"] = obs
        raw_results = obs.get("results")
        results: list[object]
        if isinstance(raw_results, list):
            results = raw_results
        else:
            results = []
            obs["results"] = results
        results.append(obs_entry)
    else:
        steps.append({
            "timestamp": ts,
            "source": "system",
            "message": "",
            "observation": {"results": [obs_entry]},
        })


def _load_system_prompt_step(
    root_resolved: Path,
    raw_prompt_sha: object,
    ts: object,
    *,
    subdir_cache: dict[str, bool] | None = None,
    _root_resolved: bool = False,
) -> dict[str, object] | None:
    if not isinstance(raw_prompt_sha, str):
        return None
    if not _subdir_ready(root_resolved, "prompts", subdir_cache, _root_resolved=_root_resolved):
        return None
    try:
        prompt_sha = valid_sha(raw_prompt_sha)
        system_text = safe_trace_path(root_resolved, f"prompts/{prompt_sha}.txt", _root_resolved=_root_resolved).read_text(
            encoding="utf-8", errors="surrogatepass"
        )
    except (OSError, ValueError):
        return None
    if not system_text:
        return None
    return {
        "timestamp": ts,
        "source": "system",
        "message": system_text,
    }


def _load_tools_payload(
    root_resolved: Path,
    raw_tools_sha: object,
    *,
    subdir_cache: dict[str, bool] | None = None,
    _root_resolved: bool = False,
) -> object:
    if not isinstance(raw_tools_sha, str):
        return None
    if not _subdir_ready(root_resolved, "tools", subdir_cache, _root_resolved=_root_resolved):
        return None
    try:
        tools_sha = valid_sha(raw_tools_sha)
        return load_trace_json(root_resolved, f"tools/{tools_sha}.json", _root_resolved=_root_resolved)
    except (OSError, ValueError, RecursionError):
        return None


def _append_new_user_steps(
    root_resolved: Path,
    raw_msg_shas: object,
    prev_msg_shas: list[str],
    ts: object,
    steps: list[dict[str, object]],
    *,
    subdir_cache: dict[str, bool] | None = None,
    _root_resolved: bool = False,
) -> list[str]:
    if not isinstance(raw_msg_shas, list):
        return prev_msg_shas
    valid_shas: list[str] = []
    for s in raw_msg_shas:
        try:
            valid_shas.append(valid_sha(s))
        except ValueError:
            return prev_msg_shas
    if not valid_shas:
        return prev_msg_shas
    if not _subdir_ready(root_resolved, "messages", subdir_cache, _root_resolved=_root_resolved):
        return valid_shas
    shared = 0
    limit = min(len(prev_msg_shas), len(valid_shas))
    while shared < limit and prev_msg_shas[shared].lower() == valid_shas[shared].lower():
        shared += 1
    for sha in valid_shas[shared:]:
        try:
            msg = load_trace_json(root_resolved, f"messages/{sha}.json", _root_resolved=_root_resolved)
        except (OSError, ValueError, RecursionError):
            continue
        if not isinstance(msg, dict) or msg.get("role") != "user":
            continue
        content = msg.get("content")
        steps.append({
            "timestamp": ts,
            "source": "user",
            "message": "" if content is None else content,
        })
    return valid_shas


def _load_response_message(
    root_resolved: Path,
    raw_resp_sha: object,
    *,
    failed: bool,
    subdir_cache: dict[str, bool] | None = None,
    _root_resolved: bool = False,
) -> dict[str, object] | None:
    if isinstance(raw_resp_sha, str):
        try:
            resp_sha = valid_sha(raw_resp_sha)
        except ValueError:
            return {} if failed else None
        if not _subdir_ready(root_resolved, "messages", subdir_cache, _root_resolved=_root_resolved):
            return {}
        try:
            loaded_resp = load_trace_json(root_resolved, f"messages/{resp_sha}.json", _root_resolved=_root_resolved)
            if isinstance(loaded_resp, dict):
                return loaded_resp
        except (OSError, ValueError, RecursionError):
            return {}
        return {}
    if not failed:
        return None
    return {}


def _build_agent_step(
    row: dict[str, object],
    resp_msg: dict[str, object],
    ts: object,
    *,
    failed: bool,
    call_id_to_step: dict[str, dict[str, object]],
) -> dict[str, object]:
    raw_usage = row.get("usage")
    usage: dict[str, object] = raw_usage if isinstance(raw_usage, dict) else {}
    metrics: dict[str, object] = {
        "prompt_tokens": safe_int(usage.get("prompt_tokens")),
        "completion_tokens": safe_int(usage.get("completion_tokens")),
        "cached_tokens": safe_int(usage.get("cached_tokens")),
        "finish_reason": str(row.get("finish") or row.get("finish_reason") or ""),
        "sampling": row.get("sampling") if isinstance(row.get("sampling"), dict) else {},
    }
    tito = _extract_tito(row)
    if tito:
        metrics.update(tito)

    resp_content = resp_msg.get("content")
    step: dict[str, object] = {
        "timestamp": ts,
        "source": "agent",
        "message": "" if resp_content is None else resp_content,
        "metrics": metrics,
    }
    reasoning = resp_msg.get("reasoning_content")
    if reasoning:
        step["reasoning_content"] = reasoning
    formatted_calls = _format_tool_calls(resp_msg.get("tool_calls"))
    if formatted_calls:
        step["tool_calls"] = formatted_calls
        for fc in formatted_calls:
            fc_id = fc.get("id")
            if isinstance(fc_id, str) and fc_id:
                call_id_to_step[fc_id] = step
    if row.get("restarts"):
        step["restarts"] = row["restarts"]
    if failed:
        step["error"] = row.get("error", "")
    return step


def _build_agent_trajectory(
    root_resolved: Path,
    manifest: dict[str, object],
    run_id: str,
    agent_name: str,
    rows: list[dict[str, object]],
    *,
    spawn_parent: tuple[str, str] | None,
    verifier_signal: dict[str, object] | None,
    include_errors: bool,
    subdir_cache: dict[str, bool] | None = None,
    _root_resolved: bool = False,
) -> dict[str, object] | None:
    steps: list[dict[str, object]] = []
    call_id_to_step: dict[str, dict[str, object]] = {}
    last_agent_step: dict[str, object] | None = None
    prev_msg_shas: list[str] = []
    emitted_system_prompt = False
    primary_model = ""
    parent_agent: str | None = spawn_parent[0] if spawn_parent else None
    parent_tool_call_id: str | None = spawn_parent[1] if spawn_parent and spawn_parent[1] else None
    tools_payload: object = None

    for row in rows:
        rtype = row.get("type")
        ts = row.get("ts")
        if row.get("parent_agent") and not parent_agent:
            parent_agent = str(row["parent_agent"])
        if row.get("parent_tool_call_id") and not parent_tool_call_id:
            parent_tool_call_id = str(row["parent_tool_call_id"])

        if rtype in ("compaction_done", "compaction_cleared", "compaction_boundary"):
            steps.append(_compaction_boundary_step(row, str(rtype), ts))
            continue

        if rtype == "workspace_rewound":
            steps.append(_rewind_boundary_step(row, ts))
            continue

        if rtype == "tool_result":
            _append_tool_result(row, ts, steps, call_id_to_step, last_agent_step)
            continue

        if rtype != "model_call" or row.get("role") != "turn":
            continue

        failed = bool(row.get("error"))
        if failed and not include_errors:
            continue

        if not primary_model and row.get("model"):
            primary_model = str(row["model"])

        if not emitted_system_prompt:
            prompt_step = _load_system_prompt_step(
                root_resolved, row.get("prompt_sha"), ts,
                subdir_cache=subdir_cache, _root_resolved=_root_resolved,
            )
            if prompt_step is not None:
                steps.append(prompt_step)
                emitted_system_prompt = True

        if tools_payload is None:
            tools_payload = _load_tools_payload(
                root_resolved, row.get("tools_sha"),
                subdir_cache=subdir_cache, _root_resolved=_root_resolved,
            )

        prev_msg_shas = _append_new_user_steps(
            root_resolved, row.get("message_shas"), prev_msg_shas, ts, steps,
            subdir_cache=subdir_cache, _root_resolved=_root_resolved,
        )

        resp_msg = _load_response_message(
            root_resolved, row.get("response_sha"), failed=failed,
            subdir_cache=subdir_cache, _root_resolved=_root_resolved,
        )
        if resp_msg is None:
            continue

        step = _build_agent_step(row, resp_msg, ts, failed=failed, call_id_to_step=call_id_to_step)
        steps.append(step)
        last_agent_step = step

    if not steps:
        return None

    for idx, step in enumerate(steps, 1):
        step["step_id"] = idx

    traj: dict[str, object] = {
        "schema_version": "ATIF-v2.0",
        "session_id": run_id,
        "trajectory_id": f"{run_id}:{agent_name}",
        "agent": {
            "name": agent_name,
            "version": str(manifest.get("harness_version") or ""),
            "model_name": primary_model,
            "parent_agent": parent_agent,
            "parent_tool_call_id": parent_tool_call_id,
        },
        "steps": steps,
    }
    if tools_payload is not None:
        traj["tools"] = tools_payload
    if verifier_signal is not None:
        traj["verifier_signal"] = verifier_signal
    return traj


def trajectories(
    root: Path,
    *,
    agents: str = "lead",
    include_errors: bool = True,
    redact: bool = True,
    known_secrets: Iterable[str] | None = None,
) -> Iterator[dict[str, object]]:
    """一個 run 目錄裡的 Harbor ATIF v2.0 trajectories。預設保留失敗步驟與重試（include_errors=True）。"""
    root_resolved = root.resolve()
    secrets = tuple(known_secrets) if known_secrets is not None else (env_known_secrets() if redact else ())
    manifest, rows = _read_manifest_and_events(root_resolved, _root_resolved=True)
    if not rows:
        return
    subdir_cache: dict[str, bool] = {}

    run_id = str(manifest.get("run_id") or root.name)
    by_agent: dict[str, list[dict[str, object]]] = {}
    agent_order: list[str] = []
    spawn_links: dict[str, tuple[str, str]] = {}
    global_verifier: dict[str, object] | None = None
    agent_verifiers: dict[str, dict[str, object]] = {}

    for row in rows:
        rtype = row.get("type")
        if rtype == "subagent_spawned":
            child = str(row.get("name") or "")
            if child:
                spawn_links[child] = (
                    str(row.get("parent_agent") or row.get("agent") or "lead"),
                    str(row.get("parent_tool_call_id") or row.get("tool_call_id") or ""),
                )
        if rtype == "verifier_signal":
            sig = {k: v for k, v in row.items() if k not in ("type", "seq")}
            sig_agent = row.get("agent")
            if isinstance(sig_agent, str) and sig_agent:
                agent_verifiers[sig_agent] = sig
            else:
                global_verifier = sig
            continue
        row_agent = row.get("agent")
        if not isinstance(row_agent, str) or not row_agent:
            continue
        if row_agent not in by_agent:
            by_agent[row_agent] = []
            agent_order.append(row_agent)
        by_agent[row_agent].append(row)

    selected = ["lead"] if agents == "lead" else agent_order
    for agent_name in selected:
        agent_rows = by_agent.get(agent_name)
        if not agent_rows:
            continue
        verifier_signal = agent_verifiers.get(agent_name) if agent_name in agent_verifiers else global_verifier
        traj = _build_agent_trajectory(
            root_resolved,
            manifest,
            run_id,
            agent_name,
            agent_rows,
            spawn_parent=spawn_links.get(agent_name),
            verifier_signal=verifier_signal,
            include_errors=include_errors,
            subdir_cache=subdir_cache,
            _root_resolved=True,
        )
        if traj is not None:
            yield redact_value(traj, redact=redact, known_secrets=secrets)


def export_trace(
    trace_path: Path | str,
    out_path: Path | str,
    *,
    fmt: ExportFormat = "sft",
    agents: str = "lead",
    include_errors: bool | None = None,
    redact: bool = True,
) -> int:
    """把 trace_path（單一 run 目錄，或含多個 <run-id> 子目錄的 traces 目錄）匯出成 JSONL/NDJSON。"""
    if fmt not in _EXPORT_FORMATS:
        raise ValueError(f"unsupported trace export format: {fmt!r} (expected one of {', '.join(_EXPORT_FORMATS)})")
    effective_include_errors = (fmt == "atif") if include_errors is None else include_errors
    secrets = env_known_secrets() if redact else ()
    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    n = 0
    with out.open("w", encoding="utf-8", errors="surrogatepass", newline="\n") as f:
        for root in run_dirs(trace_path):
            stream = (
                trajectories(root, agents=agents, include_errors=effective_include_errors, redact=redact, known_secrets=secrets)
                if fmt == "atif"
                else samples(root, agents=agents, include_errors=effective_include_errors, redact=redact, known_secrets=secrets)
            )
            for item in stream:
                f.write(json.dumps(item, ensure_ascii=False) + "\n")
                n += 1
    return n


def export_sft(
    trace_path: Path | str,
    out_path: Path | str,
    *,
    agents: str = "lead",
    include_errors: bool = False,
    redact: bool = True,
) -> int:
    return export_trace(trace_path, out_path, fmt="sft", agents=agents, include_errors=include_errors, redact=redact)


def export_atif(
    trace_path: Path | str,
    out_path: Path | str,
    *,
    agents: str = "lead",
    include_errors: bool = True,
    redact: bool = True,
) -> int:
    return export_trace(trace_path, out_path, fmt="atif", agents=agents, include_errors=include_errors, redact=redact)


def export(
    path: Path | str,
    out: Path | str,
    *,
    fmt: ExportFormat = "sft",
    agents: str = "lead",
    include_errors: bool | None = None,
    redact: bool = True,
) -> int:
    """把 path（一個 run 目錄，或裝著多個 run 的 traces 目錄）匯出成 out（JSONL）；回傳寫了幾筆。"""
    return export_trace(path, out, fmt=fmt, agents=agents, include_errors=include_errors, redact=redact)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="penna trace export",
        description="把 trace 轉成訓練用 JSONL / NDJSON（sft：OpenAI Chat；atif：Harbor ATIF v2.0）",
    )
    p.add_argument("path", help="一個 run 目錄，或 traces 目錄（匯出底下所有 run）")
    p.add_argument("-o", "--output", required=True, help="輸出的 .jsonl 檔")
    p.add_argument("--format", choices=_EXPORT_FORMATS, default="sft", help="輸出格式：sft（預設）或 atif")
    p.add_argument("--agents", choices=("lead", "all"), default="lead", help="lead：只要主 agent；all：子 agent 也要")
    p.add_argument("--include-errors", action="store_true", help="sft 模式下連出錯的呼叫也匯出（atif 預設已保留）")
    p.add_argument("--no-redact", action="store_true", help="停用預設的機密遮罩")
    return p


def main(argv: list[str]) -> int:
    a = build_parser().parse_args(argv)
    try:
        if not run_dirs(Path(a.path)):
            print(f"找不到 trace：{a.path}（要有 events.jsonl 的目錄，或它的上一層）")
            return 1
        n = export_trace(
            Path(a.path),
            Path(a.output),
            fmt=getattr(a, "format", "sft"),
            agents=a.agents,
            include_errors=True if a.include_errors else None,
            redact=not getattr(a, "no_redact", False),
        )
    except (OSError, ValueError) as exc:
        print(f"無法匯出 trace 到 {a.output}：{exc}", file=sys.stderr)
        return 1
    print(f"已匯出 {n} 筆到 {a.output}")
    return 0
