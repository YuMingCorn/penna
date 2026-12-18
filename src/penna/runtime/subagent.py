from __future__ import annotations

import asyncio
import json
import re
import time
import uuid
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any, Awaitable, Callable, cast

from ..runtime import events as ev
from ..runtime.agent_registry import DONE, FAILED, QUEUED, RUNNING, STOPPED
from .agent_defs import (GENERAL, AgentDef, AgentDefs, announce_start, announce_stop, default_agent_defs,
                         definition_model_hint, resolve_agent_type)
from ..model.pool import NoModelConfiguredError
from ..permission.engine import MODE_ORDER
from ..permission.modes import MODES, never_asks, normalize_mode
from ..task.runner import TaskLimitError
from ..task.store import TERMINAL_STATUSES, Task, TaskError
from ..task.worktree import Worktree, WorktreeError, WorktreeManager
from ..config.defaults import float_constant, int_constant
from ..tools.base import Tool, ToolContext, ToolOutput, obj
from ..utils.pricing import estimate_cost_usd, format_cost_usd
from .executor import PermissionResult
from .limits import settle

if TYPE_CHECKING:
    from ..model.client import ModelClient
    from ..runtime.agent import Agent

EXCLUDED_TOOLS = {"Agent", "MergeWorktree"}
TRUE_STRINGS = {"1", "true", "yes", "on"}

SUBAGENT_PROMPT = """You are a subagent launched by another agent to handle one focused task.
- You have your own fresh context: the parent agent's conversation is NOT visible to you; everything you need is in the task below.
- Work autonomously with the tools you have. {ask_note}
- When finished, reply with a concise final report: what you did, what you found, file paths and key results. That report is the only thing the parent agent will see."""

ASK_NOTE = ("You can ask the user with AskUser, but only for a decision only the user can make (a missing requirement "
            "or a choice between real alternatives); your name is shown with the question. Never use it to confirm "
            "your plan or to ask permission. Decide everything else yourself.")
NO_ASK_NOTE = ("You cannot ask the user questions: AskUser is not available to you. If you are blocked on a decision "
               "only the user can make, stop and report the blocker and the options in your final result instead of "
               "guessing; the parent agent will ask the user.")


Forward = Callable[[Any], Awaitable[None]]
CanUseTool = Callable[[ev.PermissionRequest], Awaitable[PermissionResult]]


PARENT_MODE_WINS = frozenset({"bypassPermissions", "acceptEdits", "auto", "plan"})


def child_permission_mode(parent_mode: str, requested: Any) -> tuple[str | None, str]:
    """決定子 agent 的權限模式，回傳 (模式, 說明)。
    沒指定時沿用父 agent；不認得的模式回傳 (None, 錯誤訊息)。這裡比 Claude Code 嚴：Claude Code 的子 agent 用自己定義裡
    寫的模式，只擋 bypassPermissions；penna 的模式是模型呼叫時自己挑的，所以父 agent 在 PARENT_MODE_WINS 裡的模式時，
    子 agent 一律用父 agent 的模式；其他父模式下，比父 agent 寬鬆的要求收斂成父 agent 的模式並附說明。
    plan 與 dontAsk 限制的東西不同，排不出高低：dontAsk 父 agent 底下的 plan 子 agent 照 plan 的規則判定，
    但「從不詢問」另外由 RunConfig.deny_asks 帶下去，本來要問的呼叫直接拒絕。"""
    raw = str(requested or "").strip()
    if not raw:
        return parent_mode, ""
    try:
        mode = normalize_mode(raw)
    except ValueError as e:
        return None, str(e)
    if parent_mode in PARENT_MODE_WINS and mode != parent_mode:
        return parent_mode, (f"the parent runs in {parent_mode!r}, so the subagent does too; "
                             f"permission_mode {mode!r} is ignored")
    if parent_mode in MODE_ORDER and MODE_ORDER.index(mode) < MODE_ORDER.index(parent_mode):
        return parent_mode, (f"permission_mode {mode!r} is more permissive than the parent's {parent_mode!r}; "
                             f"using {parent_mode!r}")
    return mode, ""


def _child_mode(parent_mode: str, args: dict[str, Any], adef: AgentDef | None) -> tuple[str | None, str]:
    """呼叫的 permission_mode 與定義檔的 permissionMode 都先經 child_permission_mode；兩者都有時取較嚴格的。"""
    if adef is not None and adef.strict_read_only:
        raw = str(args.get("permission_mode") or "").strip()
        if raw:
            try:
                req_mode = normalize_mode(raw)
            except ValueError as e:
                return None, str(e)
            if req_mode != "plan":
                return "plan", (f"{adef.name} is strictly read-only and always runs in 'plan' mode; "
                                f"permission_mode {req_mode!r} is ignored")
        return "plan", ""
    mode, note = child_permission_mode(parent_mode, args.get("permission_mode"))
    if mode is None or adef is None or not adef.permission_mode:
        return mode, note
    file_mode, file_note = child_permission_mode(parent_mode, adef.permission_mode)
    if not str(args.get("permission_mode") or "").strip():
        return file_mode, file_note

    def strictness(m: str) -> int:
        return MODE_ORDER.index(m) if m in MODE_ORDER else -1

    return (file_mode, file_note) if file_mode is not None and strictness(file_mode) > strictness(mode) else (mode, note)


def _truthy(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in TRUE_STRINGS
    return bool(value)


def child_excluded_tools(parent: Agent) -> set[str]:
    if parent.scope.depth + 1 < parent.config.max_depth:
        return EXCLUDED_TOOLS - {"Agent"}
    return set(EXCLUDED_TOOLS)


def _progress_reporter(tctx: ToolContext) -> Callable[[Any], None]:
    """把子 agent 的 TurnStart／ToolCall／Usage 轉成父工具卡上的 ToolProgress，例如「輪次 2 · 執行 Read · 1.2k tokens」。"""
    turn, tool, tokens = 0, "", 0

    def on(e: Any) -> None:
        nonlocal turn, tool, tokens
        if isinstance(e, ev.TurnStart):
            turn, tool = e.turn, ""
        elif isinstance(e, ev.ToolCall):
            tool = e.name
        elif isinstance(e, ev.Usage):
            tokens += e.total_tokens
        else:
            return
        parts = [f"輪次 {turn}"] + ([f"執行 {tool}"] if tool else []) + [f"{tokens / 1000:.1f}k tokens" if tokens >= 1000 else f"{tokens} tokens"]
        tctx.send(ev.ToolProgress(tool_call_id=tctx.tool_call_id, name="Agent", message=" · ".join(parts)))

    return on


async def _drive(child: Agent, prompt: str, can_use_tool: Any, forward: Forward | None,
                 progress: Callable[[Any], None] | None = None) -> ev.Done | None:
    from ..runtime.loop import query

    done: ev.Done | None = None
    async for e in query(prompt, child, can_use_tool=can_use_tool):
        if forward is not None:
            await forward(e)
        if progress is not None:
            progress(e)
        if isinstance(e, ev.Done):
            done = e
    return done


def _append_note(note: str, extra: str) -> str:
    return f"{note}; {extra}" if note else extra


def _with_handover(note: str, handed: list[str]) -> str:
    if not handed:
        return note
    return _append_note(note, f"background task(s) {', '.join(handed)} launched by this subagent were handed over to you; "
                              "their reports arrive at the start of a later turn")


def _with_stopped_jobs(note: str, stopped: list[str]) -> str:
    if not stopped:
        return note
    return _append_note(note, f"background job(s) {', '.join(stopped)} started by this subagent were stopped when it finished")


def _metrics(child: Agent, model: str, started: float) -> dict[str, Any]:
    snap = child.scope.usage.totals()
    prompt_t, comp_t, cached_t = snap["prompt_tokens"], snap["completion_tokens"], snap["cached_tokens"]
    return {"tool_calls": snap["tool_calls"], "prompt_tokens": prompt_t, "completion_tokens": comp_t,
            "cached_tokens": cached_t, "cost_usd": estimate_cost_usd(model, prompt_t, comp_t, cached_t),
            "duration_s": round(time.perf_counter() - started, 3), "model": model}


def _resolved_model_name(child: Agent, child_model: Any, fallback: str = "") -> str:
    for candidate in (child.scope.model, child_model):
        name = str(getattr(candidate, "name", "") or "").strip()
        if name:
            return name
    return fallback


_CONTROL_TAG_RE = re.compile(
    r"<(/?(?:system-reminder|task-reminder|after-tool-hook)\b[^>]*)>",
    re.IGNORECASE,
)


def escape_subagent_control_tags(text: str) -> str:
    """Neutralize internal control tags in subagent output before injecting into parent context."""
    if not text:
        return text
    return _CONTROL_TAG_RE.sub(r"&lt;\1>", text)


_FILE_MUTATION_TOOLS = frozenset({"Write", "Edit", "MultiEdit"})
_TOOL_ERROR_PREFIXES = (
    "error:", "error ", "denied", "permission denied", "blocked",
    "interrupted:", "process crashed", "拒絕", "錯誤", "權限被拒",
)
_SYNTHETIC_ASSISTANT_NOTES = frozenset({
    "Interrupted: the user stopped this answer before it finished. Do not continue it unless the user asks.",
    "Error: this answer stopped on an error before it finished. Do not continue it unless the user asks.",
    "Wrap-up turn produced no text.",
})


def _message_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(str(p.get("text") or "") for p in content if isinstance(p, dict))
    return ""


def _is_tool_error_text(text: str) -> bool:
    low = text.lstrip().lower()
    return any(low.startswith(prefix) for prefix in _TOOL_ERROR_PREFIXES)


def _extract_tool_paths(tool_name: str, args: Mapping[str, Any]) -> list[str]:
    paths: list[str] = []
    fp = args.get("file_path")
    if isinstance(fp, str) and fp.strip():
        paths.append(fp.strip())
    if tool_name == "MultiEdit":
        edits = args.get("edits")
        if isinstance(edits, list):
            for item in edits:
                if isinstance(item, Mapping):
                    efp = item.get("file_path")
                    if isinstance(efp, str) and efp.strip():
                        paths.append(efp.strip())
    return paths


def _compact_arg_hint(args: Mapping[str, Any]) -> str:
    for key in ("file_path", "path", "pattern", "command", "query", "task_id", "url"):
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            one = " ".join(val.split())
            return one[:60] + ("…" if len(one) > 60 else "")
    return ""


def build_partial_handoff(
    messages: Sequence[Mapping[str, Any]],
    *,
    stop_reason: str,
    turns: int,
    transcript_path: Path | str | None = None,
) -> str:
    """Synthesize a zero-LLM deterministic Partial Handoff from a child session's messages."""
    calls_by_id: dict[str, tuple[str, dict[str, Any]]] = {}
    modified_files: list[str] = []
    modified_seen: set[str] = set()
    outcomes: list[str] = []
    last_assistant = ""

    for msg in messages:
        role = msg.get("role")
        if role == "assistant":
            text = _message_text(msg.get("content")).strip()
            if text and text not in _SYNTHETIC_ASSISTANT_NOTES:
                last_assistant = text
            for tc in msg.get("tool_calls") or ():
                if not isinstance(tc, Mapping):
                    continue
                tc_id = str(tc.get("id") or "")
                fn = tc.get("function") or {}
                if not isinstance(fn, Mapping):
                    continue
                tname = str(fn.get("name") or "")
                raw_args = fn.get("arguments")
                parsed: dict[str, Any] = {}
                if isinstance(raw_args, Mapping):
                    parsed = dict(raw_args)
                elif isinstance(raw_args, str) and raw_args.strip():
                    try:
                        loaded = json.loads(raw_args)
                        if isinstance(loaded, dict):
                            parsed = loaded
                    except ValueError:
                        parsed = {}
                if tc_id:
                    calls_by_id[tc_id] = (tname, parsed)
        elif role == "tool":
            tc_id = str(msg.get("tool_call_id") or "")
            tname, parsed = calls_by_id.get(tc_id, ("tool", {}))
            content = _message_text(msg.get("content")).strip()
            is_err = _is_tool_error_text(content)
            if tname in _FILE_MUTATION_TOOLS and not is_err:
                for path_s in _extract_tool_paths(tname, parsed):
                    if path_s not in modified_seen:
                        modified_seen.add(path_s)
                        modified_files.append(path_s)
            first_line = next((ln.strip() for ln in content.splitlines() if ln.strip()), "(no output)")
            if len(first_line) > 140:
                first_line = first_line[:139] + "…"
            hint = _compact_arg_hint(parsed)
            call_label = f"{tname}({hint})" if hint else tname
            outcomes.append(f"- {call_label}: {first_line}")

    lines: list[str] = [f"[Partial Handoff: stopped on {stop_reason} after {turns} turns]"]
    if modified_files:
        lines.append("Modified files:")
        lines.extend(f"- {p}" for p in modified_files)
    else:
        lines.append("Modified files: none")
    if outcomes:
        lines.append("Recent tool outcomes (last 3):")
        lines.extend(outcomes[-3:])
    if last_assistant:
        snippet = last_assistant if len(last_assistant) <= 500 else last_assistant[:499] + "…"
        lines.append("Last assistant note:")
        lines.append(snippet)
    if transcript_path is not None and str(transcript_path):
        lines.append(f"Transcript: {transcript_path}")
    return "\n".join(lines)


class SubagentReport(str):
    """Structured background subagent report preserving failure state without RuntimeError wrapping."""

    stop_reason: str
    failed: bool

    def __new__(cls, text: str, *, stop_reason: str = "end_turn", failed: bool = False) -> SubagentReport:
        instance = super().__new__(cls, text)
        instance.stop_reason = stop_reason
        instance.failed = failed
        return instance


def _header(name: str, stop: str, turns: int, m: Mapping[str, Any] | None = None) -> str:
    if m is None:
        return f"[subagent {name} finished: {stop}, {turns} turns]"
    return (
        f"[subagent {name} finished: {stop}, {turns} turns, {m['tool_calls']} tools, "
        f"{m['prompt_tokens']} in / {m['completion_tokens']} out tokens, {format_cost_usd(m['cost_usd'])}, "
        f"{m['duration_s']:.1f}s]"
    )


def _report(
    name: str,
    done: ev.Done | None,
    note: str,
    *,
    metrics: Mapping[str, Any] | None = None,
    child_session: Any = None,
) -> tuple[str, str, int, str]:
    final = (done.final_text if done else "").strip()
    stop = done.stop_reason if done else "error"
    turns = done.turns if done else 0
    unrecoverable = stop in ("token_budget", "doom_loop", "error")
    if stop == "end_turn":
        body = final or "(empty report)"
    elif stop == "max_turns" and final:
        body = final
    elif child_session is not None and (unrecoverable or not final):
        body = build_partial_handoff(
            getattr(child_session, "messages", ()),
            stop_reason=stop,
            turns=turns,
            transcript_path=getattr(child_session, "path", None),
        )
    else:
        body = final or "(no final report)"
    body = escape_subagent_control_tags(body)
    result_limit = int_constant("SUBAGENT_RESULT_LIMIT")
    if len(body) > result_limit:
        body = body[:result_limit] + "\n…(truncated)"
    header = _header(name, stop, turns, metrics)
    if note:
        header += f"\n[note: {note}]"
    preview_text = escape_subagent_control_tags(final) if (stop in ("end_turn", "max_turns") and final) else body
    return f"{header}\n{body}", stop, turns, preview_text


def effective_max_background_tasks(pool: Any, configured_limit: int, *, explicit: bool = False) -> int:
    """Compute effective background subagent cap from healthy tier1/tier2 endpoint slots clamped to [2, 8]."""
    limit = max(1, int(configured_limit))
    if explicit:
        return limit
    models = getattr(pool, "models", None)
    if not isinstance(models, Mapping) or not models:
        return min(4, limit)
    configs = getattr(pool, "configs", {}) or {}
    lead_ep = pool._lead_endpoint() if callable(getattr(pool, "_lead_endpoint", None)) else None
    node_usable = getattr(pool, "_node_usable", None)

    seen_eps: set[int] = set()
    total_bg_slots = 0
    any_known_slots = False
    for node_name, model in models.items():
        cfg = configs.get(node_name)
        tier = str(getattr(cfg, "tier", "tier1") or "tier1")
        if tier not in ("tier1", "tier2"):
            continue
        if callable(node_usable):
            if not node_usable(node_name):
                continue
        else:
            last_probe = getattr(model, "last_probe", None)
            if last_probe is not None and not getattr(last_probe, "healthy", True):
                continue
        base = getattr(model, "base", model)
        ep = getattr(base, "endpoint", None)
        if ep is None:
            continue
        ep_id = id(ep)
        if ep_id in seen_eps:
            continue
        seen_eps.add(ep_id)
        slot_source = getattr(ep, "slot_source", None)
        if not callable(slot_source):
            continue
        slots, _ = slot_source()
        if bool(getattr(ep, "has_known_slots", False)):
            any_known_slots = True
        lead_reserve = 1 if (lead_ep is not None and ep is lead_ep) else 0
        total_bg_slots += max(0, int(slots) - lead_reserve)

    if not any_known_slots:
        return min(4, limit)
    return max(2, min(8, total_bg_slots))


def _bg_limit_error(live: int, limit: int) -> ToolOutput:
    return ToolOutput(
        f"Error: {live} background tasks are already active or queued "
        f"(max_background_tasks {limit}); wait for one to finish (its report arrives automatically "
        "on a later turn) or stop one with Agent(action='stop'). "
        "Do not retry with background=false to bypass the background limit.",
        True,
    )


def next_subagent_id(parent: Agent) -> str:
    """Allocate a monotonic, collision-free subagent ID backed by parent.session and existing .sub*.jsonl files."""
    session = parent.scope.session
    scope_name = parent.scope.name
    prefix = f"{scope_name}." if scope_name != "lead" else ""
    counters: dict[str, int] | None = getattr(session, "_subagent_counters", None)
    if counters is None:
        counters = {}
        setattr(session, "_subagent_counters", counters)

    if prefix not in counters:
        max_n = 0
        file_rx = re.compile(rf"^{re.escape(session.id)}\.{re.escape(prefix)}sub(\d+)\.jsonl$")
        parent_dir = getattr(session.path, "parent", None)
        if parent_dir is not None and parent_dir.is_dir():
            try:
                for p in parent_dir.iterdir():
                    m = file_rx.match(p.name)
                    if m is not None:
                        max_n = max(max_n, int(m.group(1)))
            except OSError:
                pass
        name_rx = re.compile(rf"^{re.escape(prefix)}sub(\d+)$")
        for row in parent.services.agent_registry.snapshot(pause_eviction=True):
            m = name_rx.match(str(row.name))
            if m is not None:
                max_n = max(max_n, int(m.group(1)))
        for rec in parent.services.background_tasks.list_records():
            m = name_rx.match(str(rec.agent_name or ""))
            if m is not None:
                max_n = max(max_n, int(m.group(1)))
        counters[prefix] = max_n

    counters[prefix] += 1
    return f"{prefix}sub{counters[prefix]}"


def release_subagent_id(parent: Agent, name: str) -> None:
    """Release an unused subagent ID when pre-launch setup fails before the child starts."""
    session = parent.scope.session
    scope_name = parent.scope.name
    prefix = f"{scope_name}." if scope_name != "lead" else ""
    counters: dict[str, int] | None = getattr(session, "_subagent_counters", None)
    if counters is None or prefix not in counters:
        return
    if name == f"{prefix}sub{counters[prefix]}" and counters[prefix] > 0:
        counters[prefix] -= 1


def _bg_tool_context(parent: Agent, tool_call_id: str) -> ToolContext:
    """Decoupled ToolContext for background subagents so finished turns never leak events into a closed EventQueue."""
    scope, services = parent.scope, parent.services

    def emit(event: Any) -> None:
        event.agent = scope.name
        scope.session.record(event)
        services.emit_background_event(event)

    return ToolContext(
        workdir=scope.workdir,
        agent_name=scope.name,
        jobs=services.jobs,
        emit=emit,
        agent=parent,
        session=scope.session,
        child_env=services.child_env,
        max_background_jobs=parent.config.max_background_jobs,
        tool_call_id=tool_call_id,
        tool_name="Agent",
    )


def _make_bg_can_use_tool(parent: Agent, agent_name: str) -> CanUseTool:
    """Route ask-gated background tool calls through BackgroundPermissionQueue when an interactive UI is attached."""
    perm_queue = parent.services.permission_queue

    async def bg_can_use_tool(req: ev.PermissionRequest) -> PermissionResult:
        decision = await perm_queue.request(
            agent_name=agent_name,
            tool_name=req.tool,
            args=req.args,
            reason=req.reason,
            tool_call_id=req.tool_call_id,
            suggestion=req.suggestion,
            persist=req.persist,
            source=req.source,
        )
        if decision is None:
            return PermissionResult(False, "非互動模式，無法向使用者確認", source="non_interactive")
        return PermissionResult(decision.allow, decision.message, decision.remember, source="user")

    return bg_can_use_tool


async def _finalize_worktree(wt_mgr: WorktreeManager | None, wt: Worktree | None, wt_id: str,
                             emitter: ToolContext) -> str:
    """Clean up an isolated subagent worktree when unchanged, or keep and report its path/branch for review."""
    if wt_mgr is None or wt is None:
        return ""
    try:
        dirty = await asyncio.to_thread(wt_mgr.dirty, wt_id)
        ahead = await asyncio.to_thread(wt_mgr.commits_ahead, wt_id)
        if not dirty and ahead == 0:
            if await asyncio.to_thread(wt_mgr.remove, wt_id):
                emitter.send(ev.WorktreeRemoved(task_id=wt_id, path=str(wt.path), branch=wt.branch, merged=False))
            return f"worktree {wt.path} (branch {wt.branch}) had no changes and was removed"
        return (f"worktree kept for review/merge: path={wt.workdir}, branch={wt.branch} "
                f"(commits_ahead={ahead}, uncommitted={len(dirty)})")
    except WorktreeError as e:
        return f"worktree {wt.workdir} (branch {wt.branch}) cleanup note: {e}"


def _subagent_status(parent: Agent, target: str) -> ToolOutput:
    runner = parent.services.background_tasks
    registry = parent.services.agent_registry
    rows = {r.name: r for r in registry.snapshot(time.monotonic()) if r.name != "main" and r.kind == "agent"}
    if target:
        rec = runner.find(target)
        row = rows.get(rec.agent_name if rec is not None else target)
        if rec is None and row is None:
            return ToolOutput(f"Error: unknown subagent {target!r}. Call Agent(action='status') to list subagents.", True)
        parts: list[str] = []
        if rec is not None:
            eff_state = "failed" if getattr(rec.result, "failed", False) else rec.state
            disp_state = "queued" if (row is not None and row.status == QUEUED and not rec.done) else eff_state
            wt_part = f", worktree_id={rec.worktree_id}, branch={rec.worktree_branch}" if rec.worktree_id else ""
            parts.append(f"{rec.id} ({rec.agent_name or rec.name}): state={disp_state}, mode={rec.permission_mode or 'default'}{wt_part}")
            if rec.error:
                parts.append(f"error: {rec.error[:300]}")
            elif rec.result:
                parts.append(f"result preview: {str(rec.result).splitlines()[0][:200]}")
        if row is not None:
            reason_note = f", blocked_reason={row.blocked_reason}" if (row.status == QUEUED and row.blocked_reason) else ""
            parts.append(f"activity: {row.activity or row.status}{reason_note}, elapsed={row.elapsed_s:.1f}s, "
                         f"tokens={row.prompt_tokens}/{row.completion_tokens}")
        return ToolOutput("\n".join(parts))
    records = runner.list_records()
    if not records and not rows:
        return ToolOutput("No subagents recorded in this session.")
    lines: list[str] = []
    seen_names: set[str] = set()
    for rec in records:
        seen_names.add(rec.agent_name)
        row = rows.get(rec.agent_name)
        eff_state = "failed" if getattr(rec.result, "failed", False) else rec.state
        disp_state = "queued" if (row is not None and row.status == QUEUED and not rec.done) else eff_state
        act = f", activity={row.activity}" if row is not None and row.activity else ""
        reason_part = f", blocked_reason={row.blocked_reason}" if (row is not None and row.status == QUEUED and row.blocked_reason) else ""
        wt_part = f", worktree={rec.worktree_id} ({rec.worktree_branch})" if rec.worktree_id else ""
        lines.append(f"- {rec.id} [{rec.agent_name or rec.name}]: {disp_state}{act}{reason_part}{wt_part}")
    for name, row in rows.items():
        if name not in seen_names:
            lines.append(f"- {name}: {row.status} ({'background' if row.background else 'foreground'}, {row.elapsed_s:.1f}s)")
    return ToolOutput("\n".join(lines))


def _subagent_stop(parent: Agent, target: str) -> ToolOutput:
    if not target:
        return ToolOutput("Error: task_id is required when action='stop' (e.g. task_id='task_1').", True)
    if target.startswith("bg_"):
        return ToolOutput(f"Error: {target} is a Background Shell Job, not a Background Subagent. Use KillShell(job_id='{target}').", True)
    runner = parent.services.background_tasks
    rec = runner.find(target)
    if rec is not None:
        if rec.done:
            return ToolOutput(f"Subagent {rec.id} ({rec.agent_name or rec.name}) already finished with state={rec.state}.")
        stopped = runner.kill(rec.id)
        if stopped:
            return ToolOutput(f"Stopped subagent {rec.id} ({rec.agent_name or rec.name}).")
        return ToolOutput(f"Error: could not stop subagent {rec.id}.", True)
    snap = {r.name: r for r in parent.services.agent_registry.snapshot(time.monotonic()) if r.kind == "agent"}
    if target in snap and parent.services.agent_registry.stop(target):
        return ToolOutput(f"Stopped subagent {target}.")
    return ToolOutput(f"Error: no running subagent matches {target!r}. Call Agent(action='status') to list active subagents.", True)


def _format_assigned_task(task: Task, *, read_only: bool) -> str:
    lines = [f'<assigned-task id="{task.id}">', f"subject: {task.subject}", f"status: {task.status}"]
    if task.description.strip():
        lines.append(f"description:\n{task.description.strip()}")
    if task.verification_criteria.strip():
        lines.append(f"verification_criteria:\n{task.verification_criteria.strip()}")
    if task.blockedBy:
        lines.append(f"blockedBy: {', '.join(f'#{b}' for b in task.blockedBy)}")
    if not read_only:
        lines.append(
            f'Use TaskUpdate(taskId="{task.id}", status="completed", ...) when finished, '
            "or update its status/result if blocked."
        )
    lines.append("</assigned-task>")
    return "\n".join(lines)


def agent_tool(max_turns: int = 50, defs: AgentDefs | None = None) -> Tool:
    active_defs = default_agent_defs() if defs is None else defs

    async def run(args: dict[str, Any], tctx: ToolContext) -> ToolOutput:
        parent = tctx.agent
        if parent is None:
            return ToolOutput("Error: Agent tool needs an agent context", True)
        action = str(args.get("action") or "spawn").strip().lower()
        if action not in ("spawn", "status", "stop"):
            return ToolOutput(f"Error: unsupported Agent action {action!r}; use 'spawn', 'status', or 'stop'", True)
        if action == "status":
            target = str(args.get("task_id") or args.get("agent_id") or args.get("name") or "").strip()
            return _subagent_status(parent, target)
        if action == "stop":
            target = str(args.get("task_id") or args.get("agent_id") or args.get("name") or "").strip()
            return _subagent_stop(parent, target)
        desc = str(args.get("description") or "subtask").strip()[:60]
        prompt = str(args.get("prompt") or "").strip()
        if not prompt:
            return ToolOutput("Error: prompt is required", True)
        scope = parent.scope
        if scope.depth >= parent.config.max_depth:
            return ToolOutput(f"Error: subagent depth limit reached (this agent is at depth {scope.depth}, "
                              f"max_depth {parent.config.max_depth}); do this task yourself", True)
        try:
            adef, dropped_tools, def_note = resolve_agent_type(active_defs, args.get("subagent_type"), parent.scope.tools.names())
        except ValueError as e:
            return ToolOutput(f"Error: {e}", True)
        mode, note = _child_mode(parent.config.mode, args, adef)
        if mode is None:
            return ToolOutput(f"Error: {note}", True)
        if def_note:
            note = _append_note(note, def_note)
        raw_iso = str(args.get("isolation") or "").strip().lower()
        if raw_iso and raw_iso not in ("auto", "worktree", "none", "shared"):
            return ToolOutput(
                f"Error: unsupported isolation mode {raw_iso!r}; use 'auto', 'worktree', 'none', or 'shared'",
                True,
            )
        raw_wt = args.get("worktree")
        if raw_iso:
            iso_mode = raw_iso
        elif raw_wt is not None:
            iso_mode = "worktree" if _truthy(raw_wt) else "none"
        else:
            iso_mode = "auto"
        worktree_disallowed = mode == "plan" or (adef is not None and not adef.allow_worktree)
        if iso_mode == "worktree" and worktree_disallowed:
            return ToolOutput("Error: isolation='worktree' is not allowed in plan mode (read-only boundary)", True)
        if scope.run.ledger.exhausted:
            return ToolOutput(
                f"Error: token budget exhausted ({scope.run.ledger.used}/{scope.run.ledger.budget} tokens); "
                "cannot spawn new subagents — finish with current results",
                True,
            )
        if scope.run.hard_outer_budget and scope.run.outer_ledger is not None and scope.run.outer_ledger.exhausted:
            return ToolOutput(
                f"Error: hard token budget exhausted ({scope.run.outer_ledger.used}/{scope.run.outer_ledger.budget} tokens); "
                "cannot spawn new subagents",
                True,
            )
        raw_bg = args.get("background")
        background = bool(parent.config.default_subagent_background) if raw_bg is None else _truthy(raw_bg)
        runner, cfg = parent.services.background_tasks, parent.config
        pool = parent.services.model_pool
        bg_concurrency = effective_max_background_tasks(
            pool,
            cfg.max_background_tasks,
            explicit=bool(cfg.max_background_tasks_explicit),
        )
        bg_limit = bg_concurrency if cfg.max_background_tasks_explicit else max(cfg.max_background_tasks, bg_concurrency)
        if background and not runner.has_room(bg_limit):
            return _bg_limit_error(runner.live_count(), bg_limit)
        spawn_task_id = str(args.get("task_id") or "").strip().lstrip("#")
        bound_task: Task | None = None
        if spawn_task_id:
            if parent.services.tasks is None:
                return ToolOutput("Error: task_id was provided, but task tracking is not enabled", True)
            try:
                bound_task = parent.services.tasks.get(spawn_task_id)
            except TaskError as e:
                return ToolOutput(f"Error: {e}", True)
            if mode != "plan":
                if bound_task.status in TERMINAL_STATUSES:
                    return ToolOutput(f"Error: task #{bound_task.id} is already {bound_task.status}", True)
                if (bound_task.status == "in_progress" and bound_task.owner and bound_task.owner != scope.name
                        and parent.services.tasks.holds_live_claim(bound_task, bound_task.owner)):
                    return ToolOutput(f"Error: task #{bound_task.id} is already claimed by {bound_task.owner}", True)
        if not scope.run.claim_subagent():   # 檢查與記帳之間沒有 await：同一批並行的 Agent 呼叫也不會超過
            return ToolOutput(f"Error: this request already started {scope.run.total_subagents_started} subagents "
                              f"(max_total_subagents {cfg.max_total_subagents}); do the remaining work yourself", True)
        agent_type = adef.name if adef is not None else GENERAL
        title = agent_type   # 畫面與 hook 都用 agent 類型（同 Claude Code）；name 只當內部 ID

        node_hint = str(args.get("node") or args.get("tier") or "").strip()
        if adef is not None and not node_hint:      # 呼叫明確給的 node 優先於定義檔的 model
            node_hint, model_note = definition_model_hint(pool, adef)
            note = _append_note(note, model_note) if model_note else note
        preferred_tiers = adef.preferred_tiers if adef is not None else ("tier1", "tier2")
        reservation: Any = None
        try:
            if hasattr(pool, "dispatch_auxiliary"):
                decision = await pool.dispatch_auxiliary(
                    "subagent",
                    explicit=node_hint,
                    deferrable=False,
                    background=background,
                )
                assert decision is not None
                child_model: ModelClient = decision.model
                reservation = decision.reservation
            elif hasattr(pool, "for_subagent"):
                child_model = pool.for_subagent(
                    explicit=node_hint,
                    preferred_tiers=preferred_tiers,
                    background=background,
                )
            else:
                child_model = pool.for_tier(node_hint) if node_hint else pool.for_role("subagent")
        except NoModelConfiguredError as e:
            scope.run.release_subagent()
            return ToolOutput(f"Error: {e}", True)

        def _release_reservation() -> None:
            if reservation is not None:
                reservation.release()

        if background and not runner.has_room(bg_limit):
            _release_reservation()
            scope.run.release_subagent()
            return _bg_limit_error(runner.live_count(), bg_limit)

        name = next_subagent_id(parent)

        wt_mgr: WorktreeManager | None = None
        wt: Worktree | None = None
        wt_id = ""
        wt_prefix = name.replace(".", "-")
        if iso_mode == "worktree":
            wt_mgr = parent.services.worktrees or WorktreeManager(scope.workdir)
            wt_id = f"{wt_prefix}-{uuid.uuid4().hex[:8]}"
            try:
                wt = await asyncio.to_thread(wt_mgr.ensure, wt_id)
            except WorktreeError as e:
                _release_reservation()
                scope.run.release_subagent()
                release_subagent_id(parent, name)
                return ToolOutput(f"Error: {e}", True)
            if wt.created:
                tctx.send(ev.WorktreeCreated(task_id=wt_id, path=str(wt.path), branch=wt.branch))
        elif iso_mode == "auto" and not worktree_disallowed and parent.services.worktrees is not None:
            candidate = parent.services.worktrees
            if await asyncio.to_thread(candidate.is_git):
                try:
                    dirty_main = await asyncio.to_thread(candidate.main_dirty)
                except WorktreeError:
                    dirty_main = []
                if dirty_main:
                    sample = ", ".join(dirty_main[:5])
                    note = _append_note(
                        note,
                        f"main working tree has uncommitted changes ({sample}); skipped auto worktree isolation "
                        "so the subagent sees current edits (commit first or pass isolation='worktree' to branch from HEAD)",
                    )
                else:
                    wt_mgr = candidate
                    wt_id = f"{wt_prefix}-{uuid.uuid4().hex[:8]}"
                    try:
                        wt = await asyncio.to_thread(wt_mgr.ensure, wt_id)
                    except WorktreeError as e:
                        note = _append_note(note, f"auto worktree isolation skipped: {e}")
                        wt_mgr = None
                        wt_id = ""
                    else:
                        if wt.created:
                            tctx.send(ev.WorktreeCreated(task_id=wt_id, path=str(wt.path), branch=wt.branch))

        if background and not runner.has_room(bg_limit):
            _release_reservation()
            scope.run.release_subagent()
            release_subagent_id(parent, name)
            await _finalize_worktree(wt_mgr, wt, wt_id, tctx)
            return _bg_limit_error(runner.live_count(), bg_limit)

        handed_task_id = ""
        if bound_task is not None:
            if mode != "plan":
                assert parent.services.tasks is not None
                try:
                    bound_task, _ = parent.services.tasks.update(
                        bound_task.id,
                        agent=name,
                        status="in_progress",
                        owner=name,
                    )
                except TaskError as e:
                    _release_reservation()
                    scope.run.release_subagent()
                    release_subagent_id(parent, name)
                    await _finalize_worktree(wt_mgr, wt, wt_id, tctx)
                    return ToolOutput(f"Error: {e}", True)
                handed_task_id = bound_task.id
            else:
                note = _append_note(
                    note,
                    f"task #{bound_task.id} context injected read-only in plan mode (ownership unchanged)",
                )
        effective_prompt = (
            f"{_format_assigned_task(bound_task, read_only=(mode == 'plan'))}\n\n{prompt}"
            if bound_task is not None
            else prompt
        )

        def _release_task_on_exit() -> None:
            if not handed_task_id or parent.services.tasks is None:
                return
            try:
                cur = parent.services.tasks.get(handed_task_id)
                if cur.status == "in_progress" and cur.owner == name:
                    parent.services.tasks.update(handed_task_id, agent=name, owner=scope.name)
            except TaskError:
                pass

        lead_ep = getattr(getattr(parent.lead_model, "base", parent.lead_model), "endpoint", None)
        child_ep = getattr(getattr(child_model, "base", child_model), "endpoint", None)
        shared_with_lead = lead_ep is not None and child_ep is not None and lead_ep is child_ep

        def _endpoint_sem_busy(ep: Any, *, is_bg: bool) -> bool:
            if ep is None:
                return False
            sub_sem = getattr(ep, "subagent_semaphore", None)
            bg_sem = getattr(ep, "background_subagent_semaphore", None)
            if sub_sem is not None:
                if sub_sem.free <= 0:
                    return True
                if shared_with_lead and is_bg and bg_sem is not None and bg_sem.free <= 0:
                    return True
                return False
            free_fn = getattr(ep, "free_subagent_slots", None)
            if callable(free_fn):
                return int(free_fn(shared_with_lead=shared_with_lead, background=is_bg)) <= 0
            return False

        async def _drive_with_endpoint_slot(
            child_agent: Agent,
            child_prompt: str,
            can_use_tool: Any,
            forward: Forward | None,
            progress: Callable[[Any], None] | None,
            *,
            is_background: bool,
            on_waiting: Callable[[], None] | None = None,
            on_acquired: Callable[[], None] | None = None,
        ) -> ev.Done | None:
            # A nested foreground child spawned by a foreground subagent on the same endpoint inherits
            # its suspended parent's slot rather than re-acquiring a second slot (prevents depth>=concurrency deadlock).
            if not is_background and parent.scope.depth > 0 and shared_with_lead:
                if on_acquired is not None:
                    on_acquired()
                return await _drive(child_agent, child_prompt, can_use_tool, forward, progress)
            if reservation is not None:
                if on_waiting is not None and _endpoint_sem_busy(reservation.endpoint, is_bg=is_background):
                    on_waiting()
                async with reservation.hold(shared_with_lead=shared_with_lead, background=is_background):
                    if on_acquired is not None:
                        on_acquired()
                    return await _drive(child_agent, child_prompt, can_use_tool, forward, progress)
            slot_fn = getattr(child_ep, "subagent_slot", None)
            if callable(slot_fn):
                if on_waiting is not None and _endpoint_sem_busy(child_ep, is_bg=is_background):
                    on_waiting()
                async with slot_fn(shared_with_lead=shared_with_lead, background=is_background):
                    if on_acquired is not None:
                        on_acquired()
                    return await _drive(child_agent, child_prompt, can_use_tool, forward, progress)
            if on_acquired is not None:
                on_acquired()
            return await _drive(child_agent, child_prompt, can_use_tool, forward, progress)

        excluded = child_excluded_tools(parent) | dropped_tools
        # 從不詢問的子 agent（dontAsk，或 dontAsk 父 agent 底下的）問不到人：不給 AskUser，提示也不說能問
        can_ask = (not background and scope.ask_user is not None and "AskUser" not in excluded
                   and not never_asks(mode, parent.check_scope().never_asks))
        extra = SUBAGENT_PROMPT.format(ask_note=ASK_NOTE if can_ask else NO_ASK_NOTE)
        if wt is not None:
            extra += (f"\n- You are running in an isolated git worktree at {wt.workdir} (branch {wt.branch}). "
                      "Commit any changes you want preserved on this branch before finishing.")
        child = parent.spawn_child(
            name,
            model=child_model,
            exclude_tools=excluded,
            mode=mode,
            max_turns=min(adef.max_turns, max_turns) if adef is not None and adef.max_turns else max_turns,
            system_prompt_extra=(adef.prompt_block() + extra) if adef is not None else extra,
            can_ask=can_ask,
            workdir=wt.workdir if wt is not None else None,
            include_skills=adef.include_skills if adef is not None else True,
            include_memory=adef.include_memory if adef is not None else True,
            inherit_static_prefix=adef.inherit_static_prefix if adef is not None else True,
        )

        is_read_only = (mode == "plan") or (adef is not None and adef.strict_read_only)
        needs_shared_write_lock = background and (not is_read_only) and (wt is None) and (iso_mode != "shared")

        jobs = parent.services.jobs
        wal = scope.session
        model_name = str(getattr(child_model, "name", "") or "")
        started = time.perf_counter()
        registry = parent.services.agent_registry
        registry.attach_main(scope.usage.root(), model=str(getattr(scope.model, "name", "") or ""))
        bg_tctx = _bg_tool_context(parent, tctx.tool_call_id)
        bg_can_use_tool = _make_bg_can_use_tool(parent, name)
        turns_seen = 0
        finished_emitted = False

        def emit_finished(
            emitter: ToolContext,
            *,
            stop_reason: str,
            turns: int,
            result_preview: str,
            is_bg: bool,
            stopped_jobs: Sequence[str],
            metrics: Mapping[str, Any],
        ) -> None:
            nonlocal finished_emitted
            if finished_emitted:
                return
            finished_emitted = True
            emitter.send(ev.SubagentFinished(
                name=name,
                title=title,
                stop_reason=stop_reason,
                turns=turns,
                result_preview=result_preview,
                description=desc,
                background=is_bg,
                stopped_jobs=list(stopped_jobs),
                **metrics,
            ))

        def observe(e: Any) -> None:
            nonlocal turns_seen
            if isinstance(e, ev.TurnStart):
                turns_seen = max(turns_seen, e.turn + 1)
            resolved_now = _resolved_model_name(child, child_model, "")
            if resolved_now:
                registry.set_model(name, resolved_now)
            registry.observe(name, e)

        if background:
            write_lock = parent.services.shared_workspace_lock(child.scope.workdir) if needs_shared_write_lock else None
            bg_slots = parent.services.bg_subagent_slots(bg_concurrency)

            async def job() -> str:
                state = "failed"
                done = None
                acquired_write_lock = False
                acquired_bg_slot = False
                finished_in_registry = False

                def _finish_registry() -> None:
                    nonlocal finished_in_registry
                    if not finished_in_registry:
                        finished_in_registry = True
                        registry.finish(name, DONE if state == "completed" else STOPPED if state == "killed" else FAILED)

                try:
                    try:
                        if write_lock is not None:
                            if write_lock.locked():
                                registry.set_status(
                                    name,
                                    QUEUED,
                                    activity="queued (shared workspace)",
                                    blocked_reason="waiting_shared_workspace",
                                )
                            await write_lock.acquire()
                            acquired_write_lock = True
                        if bg_slots.active >= bg_slots.limit:
                            registry.set_status(
                                name,
                                QUEUED,
                                activity="queued (slot limit)",
                                blocked_reason="waiting_slot",
                            )
                        await bg_slots.acquire()
                        acquired_bg_slot = True
                        await announce_start(parent, bg_tctx, agent_type, desc, prompt)
                        done = await _drive_with_endpoint_slot(
                            child,
                            effective_prompt,
                            bg_can_use_tool,
                            None,
                            observe,
                            is_background=True,
                            on_waiting=lambda: registry.set_status(
                                name,
                                QUEUED,
                                activity="queued (slot limit)",
                                blocked_reason="waiting_slot",
                            ),
                            on_acquired=lambda: registry.set_status(
                                name,
                                RUNNING,
                                activity="思考中",
                                blocked_reason="",
                            ),
                        )
                        state = "completed" if done is not None and done.stop_reason == "end_turn" else "failed"
                    except asyncio.CancelledError:
                        state = "killed"
                        raise
                    finally:
                        if acquired_bg_slot:
                            bg_slots.release()
                        if acquired_write_lock and write_lock is not None:
                            write_lock.release()
                        _release_reservation()
                        _release_task_on_exit()
                        final_model = _resolved_model_name(child, child_model, model_name)
                        if final_model:
                            registry.set_model(name, final_model)
                        m = _metrics(child, final_model, started)
                        wal_stop = "killed" if state == "killed" else (done.stop_reason if done is not None else state)
                        wal.log("subagent_finished", name=name, stop_reason=wal_stop, background=True, **m)
                        handed = runner.reassign(child.scope.task_owner, rec.owner)
                        stopped = jobs.kill_owned_by(child.scope.name)
                        if state == "killed":
                            _finish_registry()
                            emit_finished(
                                bg_tctx,
                                stop_reason="killed",
                                turns=turns_seen,
                                result_preview="",
                                is_bg=True,
                                stopped_jobs=stopped,
                                metrics=m,
                            )
                    if wt_mgr is not None and wt is not None:
                        registry.set_status(name, RUNNING, activity="清理工作樹…", blocked_reason="")
                    wt_note = await _finalize_worktree(wt_mgr, wt, wt_id, bg_tctx)
                finally:
                    _finish_registry()
                final_note = _with_stopped_jobs(_with_handover(note, handed), stopped)
                if wt_note:
                    final_note = _append_note(final_note, wt_note)
                text, stop, turns, final = _report(
                    name, done, final_note, metrics=m, child_session=child.scope.session
                )
                registry.note(name, f"■ 結束（{stop}）：{final[:300]}")
                emit_finished(
                    bg_tctx,
                    stop_reason=stop,
                    turns=turns,
                    result_preview=final[:200],
                    is_bg=True,
                    stopped_jobs=stopped,
                    metrics=m,
                )
                await announce_stop(parent, bg_tctx, agent_type, desc, stop, final)
                return SubagentReport(text, stop_reason=stop, failed=(stop != "end_turn"))

            queued_reason = ""
            entry = registry.start(name, title=title, description=desc, model=model_name, background=True, usage=child.scope.usage)
            if write_lock is not None and write_lock.locked():
                queued_reason = "shared_workspace"
                registry.set_status(
                    name,
                    QUEUED,
                    activity="queued (shared workspace)",
                    blocked_reason="waiting_shared_workspace",
                )
            elif (
                bg_slots.active >= bg_slots.limit
                or runner.live_count() >= bg_concurrency
                or _endpoint_sem_busy(child_ep, is_bg=True)
            ):
                queued_reason = "slot_limit"
                registry.set_status(
                    name,
                    QUEUED,
                    activity="queued (slot limit)",
                    blocked_reason="waiting_slot",
                )
            try:
                rec = await runner.submit(
                    f"Agent {name}: {desc}", job, description=prompt[:500], depth=child.scope.depth,
                    permission_mode=mode, owner=scope.task_owner, limit=bg_limit, wal=wal.log,
                    agent_name=name, worktree_id=wt_id if wt is not None else "",
                    worktree_branch=wt.branch if wt is not None else "")
            except TaskLimitError:
                _release_reservation()
                scope.run.release_subagent()
                _release_task_on_exit()
                registry.finish(name, FAILED)
                registry.clear(name)
                await _finalize_worktree(wt_mgr, wt, wt_id, tctx)
                return _bg_limit_error(runner.live_count(), bg_limit)
            def _stop_bg() -> bool:
                _release_reservation()
                return runner.kill(rec.id)

            entry.stop = _stop_bg
            # 任務在開始前就被停掉時 job() 的 finally 不會跑：由登記表在下一次刷新時照任務狀態收尾
            def _ended() -> str | None:
                if not rec.done:
                    return None
                _release_reservation()
                if rec.state == "killed":
                    final_model = _resolved_model_name(child, child_model, model_name)
                    m_kill = _metrics(child, final_model, started)
                    emit_finished(
                        bg_tctx,
                        stop_reason="killed",
                        turns=turns_seen,
                        result_preview="",
                        is_bg=True,
                        stopped_jobs=(),
                        metrics=m_kill,
                    )
                    return STOPPED
                return FAILED

            entry.ended = _ended
            wal.log("subagent_started", name=name, tool_call_id=tctx.tool_call_id, mode=mode, background=True,
                    session=child.scope.session.id)
            tctx.send(ev.SubagentSpawned(name=name, title=title, description=f"{desc} (background {rec.id})",
                                            model=model_name, background=True, label=desc,
                                            tool_call_id=tctx.tool_call_id))
            wt_info = f", worktree={wt.workdir}, branch={wt.branch}" if wt is not None else ""
            cur_row_status = entry.status
            state_label = "queued" if (cur_row_status == QUEUED and not rec.done) else rec.state
            lines = [f"[subagent {name} started in background: task_id={rec.id}, state={state_label}{wt_info}]"]
            if cur_row_status == QUEUED and not rec.done:
                if queued_reason == "slot_limit":
                    lines.append(
                        f"[note: queued (slot limit) — waiting for an active background slot ({bg_concurrency} concurrent max)]"
                    )
                else:
                    lines.append("[note: queued (shared workspace) — waiting for active shared-workspace writer to finish]")
            if note:
                lines.append(f"[note: {note}]")
            if rec.state == "killed":
                _release_reservation()
                _release_task_on_exit()
                final_model = _resolved_model_name(child, child_model, model_name)
                m_kill = _metrics(child, final_model, started)
                registry.finish(name, STOPPED)
                emit_finished(
                    bg_tctx,
                    stop_reason="killed",
                    turns=turns_seen,
                    result_preview="",
                    is_bg=True,
                    stopped_jobs=(),
                    metrics=m_kill,
                )
                lines.append(rec.error)
                return ToolOutput("\n".join(lines), True)
            lines.append("Its final report will be delivered to you at the start of a later turn when it finishes. "
                         "Ask-gated tools wait in the permission queue when interactive, or are denied in non-interactive mode.")
            return ToolOutput("\n".join(lines))

        in_background = False
        individually_stopped = False
        promoted_rec: list[Any] = []
        promote_event = asyncio.Event()

        async def dynamic_can_use_tool(req: ev.PermissionRequest) -> PermissionResult:
            if in_background:
                return await bg_can_use_tool(req)
            if tctx.can_use_tool is None:
                return PermissionResult(False, "非互動模式，無法向使用者確認", source="non_interactive")
            return cast(PermissionResult, await tctx.can_use_tool(req))

        async def dynamic_forward(e: Any) -> None:
            if not in_background:
                await tctx.forward(e)

        report = _progress_reporter(tctx)

        def dynamic_on_event(e: Any) -> None:
            if not in_background:
                report(e)
            observe(e)

        try:
            async with scope.subagent_slots:
                tctx.send(ev.SubagentSpawned(name=name, title=title, description=desc, model=model_name, label=desc,
                                             tool_call_id=tctx.tool_call_id))
                wal.log("subagent_started", name=name, tool_call_id=tctx.tool_call_id, mode=mode, background=False,
                        session=child.scope.session.id)
                entry = registry.start(name, title=title, description=desc, model=model_name, usage=child.scope.usage)
                await announce_start(parent, tctx, agent_type, desc, prompt)
                child_task = asyncio.create_task(
                    _drive_with_endpoint_slot(
                        child, effective_prompt, dynamic_can_use_tool, dynamic_forward, dynamic_on_event,
                        is_background=False,
                        on_waiting=lambda: registry.set_status(
                            name,
                            QUEUED,
                            activity="queued (slot limit)",
                            blocked_reason="waiting_slot",
                        ),
                        on_acquired=lambda: registry.set_status(
                            name,
                            RUNNING,
                            activity="思考中",
                            blocked_reason="",
                        ),
                    )
                )

                def stop_child() -> bool:
                    nonlocal individually_stopped
                    if child_task.done() or in_background:
                        return False
                    individually_stopped = True
                    child_task.cancel()
                    return True

                entry.stop = stop_child

                def promote_to_bg() -> str | None:
                    nonlocal in_background
                    if child_task.done() or in_background:
                        return None
                    if not runner.has_room(bg_limit):
                        return None

                    async def promoted_job() -> str:
                        state = "failed"
                        done_bg: ev.Done | None = None
                        finished_in_registry = False

                        def _finish_promoted() -> None:
                            nonlocal finished_in_registry
                            if not finished_in_registry:
                                finished_in_registry = True
                                registry.finish(name, DONE if state == "completed" else STOPPED if state == "killed" else FAILED)

                        try:
                            try:
                                done_bg = await child_task
                                state = "completed" if done_bg is not None and done_bg.stop_reason == "end_turn" else "failed"
                            except asyncio.CancelledError:
                                state = "killed"
                                if not child_task.done():
                                    child_task.cancel()
                                    await settle([child_task])
                                raise
                            finally:
                                _release_task_on_exit()
                                final_model = _resolved_model_name(child, child_model, model_name)
                                if final_model:
                                    registry.set_model(name, final_model)
                                m_bg = _metrics(child, final_model, started)
                                wal_stop = "killed" if state == "killed" else (done_bg.stop_reason if done_bg is not None else state)
                                wal.log("subagent_finished", name=name, stop_reason=wal_stop, background=True, **m_bg)
                                handed_bg = runner.reassign(child.scope.task_owner, rec.owner)
                                stopped_bg = jobs.kill_owned_by(child.scope.name)
                                if state == "killed":
                                    _finish_promoted()
                                    emit_finished(
                                        bg_tctx,
                                        stop_reason="killed",
                                        turns=turns_seen,
                                        result_preview="",
                                        is_bg=True,
                                        stopped_jobs=stopped_bg,
                                        metrics=m_bg,
                                    )
                            if wt_mgr is not None and wt is not None:
                                registry.set_status(name, RUNNING, activity="清理工作樹…", blocked_reason="")
                            wt_note_bg = await _finalize_worktree(wt_mgr, wt, wt_id, bg_tctx)
                        finally:
                            _finish_promoted()
                        full_note_bg = _with_stopped_jobs(_with_handover(note, handed_bg), stopped_bg)
                        if wt_note_bg:
                            full_note_bg = _append_note(full_note_bg, wt_note_bg)
                        text_bg, stop_bg, turns_bg, final_bg = _report(
                            name, done_bg, full_note_bg, metrics=m_bg, child_session=child.scope.session
                        )
                        registry.note(name, f"■ 結束（{stop_bg}）：{final_bg[:300]}")
                        emit_finished(
                            bg_tctx,
                            stop_reason=stop_bg,
                            turns=turns_bg,
                            result_preview=final_bg[:200],
                            is_bg=True,
                            stopped_jobs=stopped_bg,
                            metrics=m_bg,
                        )
                        await announce_stop(parent, bg_tctx, agent_type, desc, stop_bg, final_bg)
                        return SubagentReport(text_bg, stop_reason=stop_bg, failed=(stop_bg != "end_turn"))

                    in_background = True
                    prev_ask_user = child.scope.ask_user
                    child.scope.ask_user = None
                    try:
                        rec = runner.submit_nowait(
                            f"Agent {name}: {desc}", promoted_job, description=prompt[:500], depth=child.scope.depth,
                            permission_mode=mode, owner=scope.task_owner, limit=bg_limit, wal=wal.log,
                            agent_name=name, worktree_id=wt_id if wt is not None else "",
                            worktree_branch=wt.branch if wt is not None else "")
                    except TaskLimitError:
                        in_background = False
                        child.scope.ask_user = prev_ask_user
                        return None
                    entry.background = True
                    entry.stop = lambda: runner.kill(rec.id)
                    entry.ended = lambda: (None if not rec.done else STOPPED if rec.state == "killed" else FAILED)
                    tctx.send(ev.SubagentBackgrounded(name=name, tool_call_id=tctx.tool_call_id))
                    promoted_rec.append(rec)
                    promote_event.set()
                    return rec.id

                parent.services.register_foreground_subagent(name, promote_to_bg)
                done = None
                status = FAILED
                promote_waiter = asyncio.create_task(promote_event.wait())
                fg_finished_in_registry = False

                def _finish_fg_registry() -> None:
                    nonlocal fg_finished_in_registry
                    if not fg_finished_in_registry:
                        fg_finished_in_registry = True
                        registry.finish(name, status)

                try:
                    await asyncio.wait({child_task, promote_waiter}, return_when=asyncio.FIRST_COMPLETED)
                    if promoted_rec:
                        rec = promoted_rec[0]
                        wt_msg = f" (worktree={wt.workdir}, branch={wt.branch})" if wt is not None else ""
                        return ToolOutput(
                            f"Subagent moved to background as task {rec.id}{wt_msg}. "
                            "Its final report will be delivered to you at the start of a later turn when it finishes."
                        )
                    try:
                        done = child_task.result()
                        status = DONE if done is not None and done.stop_reason == "end_turn" else FAILED
                    except asyncio.CancelledError:
                        status = STOPPED
                        if not individually_stopped:
                            raise
                except asyncio.CancelledError:
                    status = STOPPED
                    if not child_task.done():
                        child_task.cancel()
                        await settle([child_task])
                    raise
                finally:
                    parent.services.unregister_foreground_subagent(name)
                    if not promote_waiter.done():
                        promote_waiter.cancel()
                        await asyncio.gather(promote_waiter, return_exceptions=True)
                    if not promoted_rec:
                        _release_reservation()
                        _release_task_on_exit()
                        final_model = _resolved_model_name(child, child_model, model_name)
                        if final_model:
                            registry.set_model(name, final_model)
                        m = _metrics(child, final_model, started)
                        stop_for_wal = "stopped" if individually_stopped else (done.stop_reason if done else "killed")
                        wal.log("subagent_finished", name=name, stop_reason=stop_for_wal, background=False, **m)
                        handed = runner.reassign(child.scope.task_owner, scope.task_owner)
                        stopped = jobs.kill_owned_by(child.scope.name)
                        if status == STOPPED and not individually_stopped:
                            _finish_fg_registry()
                            emit_finished(
                                tctx,
                                stop_reason="killed",
                                turns=turns_seen,
                                result_preview="",
                                is_bg=False,
                                stopped_jobs=stopped,
                                metrics=m,
                            )
        except BaseException:
            if not promoted_rec:
                _release_reservation()
                _release_task_on_exit()
                registry.finish(name, status if "status" in locals() else FAILED)
            raise
        try:
            if wt_mgr is not None and wt is not None:
                registry.set_status(name, RUNNING, activity="清理工作樹…", blocked_reason="")
            wt_note = await _finalize_worktree(wt_mgr, wt, wt_id, tctx)
        finally:
            registry.finish(name, status)
        final_note = _with_stopped_jobs(_with_handover(note, handed), stopped)
        if wt_note:
            final_note = _append_note(final_note, wt_note)
        if individually_stopped:
            header = _header(name, "stopped", turns_seen, m)
            if final_note:
                header += f"\n[note: {final_note}]"
            text, stop, turns, final = f"{header}\n(stopped by user)", "stopped", turns_seen, ""
        else:
            text, stop, turns, final = _report(
                name, done, final_note, metrics=m, child_session=child.scope.session
            )
        registry.note(name, f"■ 結束（{stop}）：{final[:300]}")
        emit_finished(
            tctx,
            stop_reason=stop,
            turns=turns,
            result_preview=final[:200],
            is_bg=False,
            stopped_jobs=stopped,
            metrics=m,
        )
        await announce_stop(parent, tctx, agent_type, desc, stop, final)
        return ToolOutput(text, stop != "end_turn")

    def _normalize_agent_args(raw: dict[str, Any]) -> dict[str, Any]:
        val = raw.get("subagent_type")
        if isinstance(val, str) and active_defs:
            stripped = val.strip()
            if stripped:
                adef = active_defs.get(stripped)
                if adef is not None and adef.name != val:
                    return {**raw, "subagent_type": adef.name}
        return raw

    named = {"subagent_type": {"type": "string", "enum": active_defs.names(),
                               "description": "Optional named agent to run; its definition sets the system prompt, tools, "
                                              "model and permission mode"}} if active_defs else {}
    named_note = ("\n\nNamed agents (set subagent_type to run one; without it you get a general subagent):\n"
                  + active_defs.listing()) if active_defs else ""
    return Tool(
        "Agent",
        "Spawn, inspect, or stop subagents (action='spawn' default, 'status', or 'stop'). "
        "Runs in background by default (background=false waits in foreground); isolation='auto' uses a git worktree on clean repos, warns on dirty repos, and skips non-git dirs or plan mode. "
        "Use action='status' or action='stop' with task_id instead of KillShell." + named_note,
        obj({"action": {"type": "string", "enum": ["spawn", "status", "stop"],
                        "description": "spawn (default), status, or stop"},
             "task_id": {"type": "string",
                         "description": "On spawn: optional TaskStore task_id to inject task context and hand off ownership; on status/stop: subagent task_id or name"},
             "description": {"type": "string", "description": "3-6 word summary (for spawn)"},
             "prompt": {"type": "string", "description": "Self-contained task prompt (for spawn)"},
             "node": {"type": "string", "description": "Optional model node name or tier"},
             "permission_mode": {"type": "string", "enum": list(MODES),
                                 "description": "Optional stricter permission mode for this subagent"},
             "background": {"type": "boolean",
                            "description": "Run in background and report on a later turn (default true; false waits in foreground)"},
             "isolation": {"type": "string", "enum": ["auto", "worktree", "none", "shared"],
                           "description": "Worktree isolation: auto (default; uses git worktree when clean, else serializes shared-workspace writers), worktree, none (serializes shared-workspace writers), or shared (opt-in concurrent shared-workspace writes)"},
             "worktree": {"type": "boolean",
                          "description": "Shortcut for isolation='worktree' (true) or 'none' (false)"},
             **named},
            []),
        run, kind="other", read_only=True, auto_allow=True, max_output_constant="SUBAGENT_RESULT_LIMIT",
        timeout_s=float_constant("MAX_TOOL_TIMEOUT"),
        normalize_args=_normalize_agent_args,
        read_only_fn=lambda args: (
            str(args.get("action") or "spawn").strip().lower() != "stop"
            and str(args.get("isolation") or "").strip().lower() != "worktree"
            and not _truthy(args.get("worktree"))
        ),
        parallel_safe_fn=lambda args: str(args.get("action") or "spawn").strip().lower() != "stop",
        changes_files_fn=lambda args, mode: (
            str(args.get("action") or "spawn").strip().lower() == "spawn"
            and _child_mode(mode, args, active_defs.get(args.get("subagent_type")) if active_defs else None)[0] != "plan"
        ))
