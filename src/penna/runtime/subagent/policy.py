"""Subagent permission narrowing, spawn request parsing, and handoff report formatting."""

from __future__ import annotations

import json
import re
import tempfile
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Protocol, runtime_checkable

from penna.config.defaults import int_constant
from penna.config.modes import normalize_mode
from penna.model.pricing import format_cost_usd
from penna.permission.engine import MODE_ORDER
from penna.runtime.agent.defs import AgentDef, AgentDefs, resolve_agent_type
from penna.runtime.subagent.slots import (
    bg_limit_error,
    effective_max_background_tasks,
)
from penna.task.store import TERMINAL_STATUSES, Task, TaskError
from penna.tools.base import ToolOutput
from penna.trace.recorder import spill_ephemeral_output
from penna.utils import events as ev

if TYPE_CHECKING:
    from penna.runtime.agent.agent import Agent
    from penna.runtime.agent.config import AgentScope


@runtime_checkable
class _SpillableSession(Protocol):
    id: str
    ephemeral_bytes: int
    ephemeral_root: Path | None
    ephemeral_seq: int
    ephemeral_outputs: dict[tuple[str, str], list[str]]


class _ChildSessionLike(Protocol):
    @property
    def messages(self) -> Sequence[Mapping[str, object]]: ...

    @property
    def path(self) -> Path | str | None: ...

EXCLUDED_TOOLS: frozenset[str] = frozenset({
    "Agent",
    "MergeWorktree",
    "EnterPlanMode",
    "ExitPlanMode",
    "EnterWorktree",
    "ExitWorktree",
    "WriteArtifact",
})
TRUE_STRINGS: frozenset[str] = frozenset({"1", "true", "yes", "on"})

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

PARENT_MODE_WINS = frozenset({"bypassPermissions", "acceptEdits", "auto", "plan"})

_CONTROL_TAG_RE = re.compile(
    r"<(/?(?:system-reminder|task-reminder|after-tool-hook|user-steering|background-task-done"
    r"|assigned-task|lead-message|subagent-question|barrier-resolved|subagent-escalation"
    r"|user-prompt-submit-hook|user-shell-command)\b[^>]*)>",
    re.IGNORECASE,
)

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


def child_permission_mode(parent_mode: str, requested: object) -> tuple[str | None, str]:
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


def child_mode(parent_mode: str, args: Mapping[str, object], adef: AgentDef | None) -> tuple[str | None, str]:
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


def truthy(value: object) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in TRUE_STRINGS
    return bool(value)


def child_excluded_tools(parent: Agent) -> set[str]:
    if parent.scope.depth + 1 < parent.config.max_depth:
        return set(EXCLUDED_TOOLS - {"Agent"})
    return set(EXCLUDED_TOOLS)


def append_note(note: str, extra: str) -> str:
    return f"{note}; {extra}" if note else extra


def with_handover(note: str, handed: list[str]) -> str:
    if not handed:
        return note
    return append_note(note, f"background task(s) {', '.join(handed)} launched by this subagent were handed over to you; "
                             "their reports arrive at the start of a later turn")


def with_stopped_jobs(note: str, stopped: list[str]) -> str:
    if not stopped:
        return note
    return append_note(note, f"background job(s) {', '.join(stopped)} started by this subagent were stopped when it finished")


def escape_subagent_control_tags(text: str) -> str:
    """Neutralize internal control tags in subagent output before injecting into parent context."""
    if not text or "<" not in text:
        return text
    return _CONTROL_TAG_RE.sub(r"&lt;\1>", text)


def _message_text(content: object) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(str(p.get("text") or "") for p in content if isinstance(p, dict))
    return ""


def _is_tool_error_text(text: str) -> bool:
    low = text.lstrip().lower()
    return any(low.startswith(prefix) for prefix in _TOOL_ERROR_PREFIXES)


def _extract_tool_paths(tool_name: str, args: Mapping[str, object]) -> list[str]:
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


def _compact_arg_hint(args: Mapping[str, object]) -> str:
    for key in ("file_path", "path", "pattern", "command", "query", "task_id", "url"):
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            one = " ".join(val.split())
            return one[:60] + ("…" if len(one) > 60 else "")
    return ""


def _parse_tool_call_entry(tc: object) -> tuple[str, str, dict[str, object]] | None:
    if not isinstance(tc, Mapping):
        return None
    tc_id = str(tc.get("id") or "")
    fn = tc.get("function") or {}
    if not isinstance(fn, Mapping):
        return None
    tname = str(fn.get("name") or "")
    raw_args = fn.get("arguments")
    parsed: dict[str, object] = {}
    if isinstance(raw_args, Mapping):
        parsed = {str(k): v for k, v in raw_args.items()}
    elif isinstance(raw_args, str) and raw_args.strip():
        try:
            loaded = json.loads(raw_args)
            if isinstance(loaded, dict):
                parsed = {str(k): v for k, v in loaded.items()}
        except ValueError:
            parsed = {}
    if not tc_id:
        return None
    return tc_id, tname, parsed


def _record_assistant_message(
    msg: Mapping[str, object],
    calls_by_id: dict[str, tuple[str, dict[str, object]]],
    last_assistant: str,
) -> str:
    text = _message_text(msg.get("content")).strip()
    if text and text not in _SYNTHETIC_ASSISTANT_NOTES:
        last_assistant = text
    raw_tcs = msg.get("tool_calls")
    if isinstance(raw_tcs, Sequence) and not isinstance(raw_tcs, (str, bytes)):
        for tc in raw_tcs:
            entry = _parse_tool_call_entry(tc)
            if entry is not None:
                tc_id, tname, parsed = entry
                calls_by_id[tc_id] = (tname, parsed)
    return last_assistant


def _record_tool_message(
    msg: Mapping[str, object],
    calls_by_id: Mapping[str, tuple[str, dict[str, object]]],
    modified_files: list[str],
    modified_seen: set[str],
    outcomes: list[str],
) -> None:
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


def build_partial_handoff(
    messages: Sequence[Mapping[str, object]],
    *,
    stop_reason: str,
    turns: int,
    transcript_path: Path | str | None = None,
) -> str:
    """Synthesize a zero-LLM deterministic Partial Handoff from a child session's messages."""
    calls_by_id: dict[str, tuple[str, dict[str, object]]] = {}
    modified_files: list[str] = []
    modified_seen: set[str] = set()
    outcomes: list[str] = []
    last_assistant = ""

    for msg in messages:
        role = msg.get("role")
        if role == "assistant":
            last_assistant = _record_assistant_message(msg, calls_by_id, last_assistant)
        elif role == "tool":
            _record_tool_message(msg, calls_by_id, modified_files, modified_seen, outcomes)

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
    full_output_path: Path | None

    def __new__(
        cls,
        text: str,
        *,
        stop_reason: str = "end_turn",
        failed: bool = False,
        full_output_path: Path | None = None,
    ) -> SubagentReport:
        instance = super().__new__(cls, text)
        instance.stop_reason = stop_reason
        instance.failed = failed
        instance.full_output_path = full_output_path
        return instance


def _write_temp_spill(name: str, text: str) -> Path | None:
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", name)[:40] or "subagent"
    root = Path(tempfile.gettempdir()) / "penna-artifacts" / "subagent-spills"
    path = root / f"{safe}-{uuid.uuid4().hex[:12]}.txt"
    try:
        root.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", errors="surrogatepass")
    except OSError:
        return None
    return path


def spill_subagent_output(session: _SpillableSession | None, name: str, text: str) -> Path | None:
    """Persist oversized subagent output to session spills (or temp fallback) for Context Pointer access."""
    if session is not None:
        spilled = spill_ephemeral_output(session, "", f"subagent-{name}", text, record_lookup=False)
        if spilled is not None:
            return spilled
    return _write_temp_spill(name, text)


def format_report_header(name: str, stop: str, turns: int, m: Mapping[str, object] | None = None) -> str:
    if m is None:
        return f"[subagent {name} finished: {stop}, {turns} turns]"
    cost = float(m["cost_usd"]) if isinstance(m["cost_usd"], (int, float)) else 0.0
    dur = float(m["duration_s"]) if isinstance(m["duration_s"], (int, float)) else 0.0
    return (
        f"[subagent {name} finished: {stop}, {turns} turns, {m['tool_calls']} tools, "
        f"{m['prompt_tokens']} in / {m['completion_tokens']} out tokens, {format_cost_usd(cost)}, "
        f"{dur:.1f}s]"
    )


def format_subagent_report_with_spill(
    name: str,
    done: ev.Done | None,
    note: str,
    *,
    metrics: Mapping[str, object] | None = None,
    child_session: _ChildSessionLike | None = None,
    full_output_path: Path | None = None,
    spill_session: _SpillableSession | None = None,
) -> tuple[str, str, int, str, Path | None]:
    final = (done.final_text if done else "").strip()
    stop = done.stop_reason if done else "error"
    turns = done.turns if done else 0
    term_msg = ""
    if done is not None and done.terminal is not None:
        term = done.terminal
        if isinstance(term, ev.TerminalError):
            term_msg = term.message.strip()
        elif isinstance(term, (ev.TerminalHookStop, ev.TerminalStopBlocked)):
            term_msg = term.reason.strip()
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
        if term_msg and term_msg not in body:
            body = f"Error: {term_msg}\n{body}"
    else:
        body = final or (f"Error: {term_msg}" if term_msg else "(no final report)")
    body = escape_subagent_control_tags(body)
    result_limit = int_constant("SUBAGENT_RESULT_LIMIT")
    saved_path: Path | None = None
    if len(body) > result_limit:
        saved_path = full_output_path
        if saved_path is None:
            target_sess = spill_session if spill_session is not None else (
                child_session if isinstance(child_session, _SpillableSession) else None
            )
            saved_path = spill_subagent_output(target_sess, name, body)
        if saved_path is not None:
            body = (
                f"{body[:result_limit]}"
                f"\n…(truncated; full output saved to: {saved_path} — use Read with offset/limit to inspect)"
            )
        else:
            body = body[:result_limit] + "\n…(truncated)"
    header = format_report_header(name, stop, turns, metrics)
    if note:
        header += f"\n[note: {note}]"
    preview_text = escape_subagent_control_tags(final) if (stop in ("end_turn", "max_turns") and final) else body
    return f"{header}\n{body}", stop, turns, preview_text, saved_path


def format_subagent_report(
    name: str,
    done: ev.Done | None,
    note: str,
    *,
    metrics: Mapping[str, object] | None = None,
    child_session: _ChildSessionLike | None = None,
    full_output_path: Path | None = None,
) -> tuple[str, str, int, str]:
    text, stop, turns, preview_text, _ = format_subagent_report_with_spill(
        name, done, note, metrics=metrics, child_session=child_session, full_output_path=full_output_path
    )
    return text, stop, turns, preview_text


def next_subagent_id(parent: Agent) -> str:
    """Allocate a monotonic, collision-free subagent ID backed by parent.session and existing .sub*.jsonl files."""
    session = parent.scope.session
    scope_name = parent.scope.name
    prefix = f"{scope_name}." if scope_name != "lead" else ""
    counters: dict[str, int] = session.subagent_counters

    if prefix not in counters:
        max_n = 0
        layout = getattr(session, "layout", None)
        if layout is not None and layout.is_bundle:
            file_rx = re.compile(rf"^{re.escape(prefix)}sub(\d+)\.jsonl$")
            scan_dir: Path | None = layout.subagents_dir
        else:
            file_rx = re.compile(rf"^{re.escape(session.id)}\.{re.escape(prefix)}sub(\d+)\.jsonl$")
            scan_dir = getattr(session.path, "parent", None)
        if scan_dir is not None and scan_dir.is_dir():
            try:
                for p in scan_dir.iterdir():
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
    counters: dict[str, int] = session.subagent_counters
    if prefix not in counters:
        return
    if name == f"{prefix}sub{counters[prefix]}" and counters[prefix] > 0:
        counters[prefix] -= 1


def format_assigned_task(task: Task, *, read_only: bool) -> str:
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


@dataclass(frozen=True)
class SubagentSpawnPlan:
    desc: str
    prompt: str
    adef: AgentDef | None
    dropped_tools: frozenset[str]
    mode: str
    note: str
    iso_mode: str
    worktree_disallowed: bool
    background: bool
    bg_concurrency: int
    bg_limit: int
    bound_task: Task | None


def _resolve_isolation_mode(args: Mapping[str, object], mode: str, adef: AgentDef | None) -> tuple[str, bool] | ToolOutput:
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
        iso_mode = "worktree" if truthy(raw_wt) else "none"
    else:
        iso_mode = "auto"
    worktree_disallowed = mode == "plan" or (adef is not None and not adef.allow_worktree)
    if iso_mode == "worktree" and worktree_disallowed:
        return ToolOutput("Error: isolation='worktree' is not allowed in plan mode (read-only boundary)", True)
    return iso_mode, worktree_disallowed


def _check_budget_available(scope: AgentScope) -> ToolOutput | None:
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
    return None


def resolve_bound_task(parent: Agent, args: Mapping[str, object], mode: str) -> Task | None | ToolOutput:
    spawn_task_id = str(args.get("task_id") or "").strip().lstrip("#")
    if not spawn_task_id:
        return None
    if parent.services.tasks is None:
        return ToolOutput("Error: task_id was provided, but task tracking is not enabled", True)
    try:
        bound_task = parent.services.tasks.get(spawn_task_id)
    except TaskError as e:
        return ToolOutput(f"Error: {e}", True)
    if mode != "plan":
        if bound_task.status in TERMINAL_STATUSES:
            return ToolOutput(f"Error: task #{bound_task.id} is already {bound_task.status}", True)
        if (bound_task.status == "in_progress" and bound_task.owner and bound_task.owner != parent.scope.name
                and parent.services.tasks.holds_live_claim(bound_task, bound_task.owner)):
            return ToolOutput(f"Error: task #{bound_task.id} is already claimed by {bound_task.owner}", True)
    return bound_task


def parse_spawn_request(
    parent: Agent,
    active_defs: AgentDefs,
    args: Mapping[str, object],
) -> SubagentSpawnPlan | ToolOutput:
    desc = str(args.get("description") or "subtask").strip()[:60]
    prompt = str(args.get("prompt") or "").strip()
    if not prompt:
        return ToolOutput("Error: prompt is required", True)
    scope = parent.scope
    if scope.depth >= parent.config.max_depth:
        return ToolOutput(
            f"Error: subagent depth limit reached (this agent is at depth {scope.depth}, "
            f"max_depth {parent.config.max_depth}); do this task yourself",
            True,
        )
    try:
        adef, dropped_tools, def_note = resolve_agent_type(
            active_defs, args.get("subagent_type"), parent.scope.tools.names(),
        )
    except ValueError as e:
        return ToolOutput(f"Error: {e}", True)
    mode, note = child_mode(parent.config.mode, args, adef)
    if mode is None:
        return ToolOutput(f"Error: {note}", True)
    if def_note:
        note = append_note(note, def_note)
    iso = _resolve_isolation_mode(args, mode, adef)
    if isinstance(iso, ToolOutput):
        return iso
    iso_mode, worktree_disallowed = iso
    budget_err = _check_budget_available(scope)
    if budget_err is not None:
        return budget_err
    raw_bg = args.get("background")
    background = (
        bool(parent.config.default_subagent_background) or bool(adef is not None and adef.default_background)
        if raw_bg is None
        else truthy(raw_bg)
    )
    runner, cfg, pool = parent.services.background_tasks, parent.config, parent.services.model_pool
    bg_concurrency = effective_max_background_tasks(
        pool, cfg.max_background_tasks, explicit=bool(cfg.max_background_tasks_explicit),
    )
    bg_limit = bg_concurrency if cfg.max_background_tasks_explicit else max(cfg.max_background_tasks, bg_concurrency)
    if background and not runner.has_room(bg_limit):
        return bg_limit_error(runner.live_count(), bg_limit)
    bound_task = resolve_bound_task(parent, args, mode)
    if isinstance(bound_task, ToolOutput):
        return bound_task
    return SubagentSpawnPlan(
        desc=desc, prompt=prompt, adef=adef, dropped_tools=frozenset(dropped_tools),
        mode=mode, note=note, iso_mode=iso_mode, worktree_disallowed=worktree_disallowed,
        background=background, bg_concurrency=bg_concurrency, bg_limit=bg_limit, bound_task=bound_task,
    )
