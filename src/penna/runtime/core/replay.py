"""Zero-cost deterministic harness replay and redacted pytest fixture projection for Execution Trace v2."""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path

from penna.runtime.core.loop_guard import LoopGuard, LoopGuardConfig
from penna.trace._redaction import (
    env_known_secrets,
    redact_text,
    redact_value,
    safe_trace_path,
)
from penna.trace.diagnostics import (
    ModelCallRecord,
    TraceRun,
    is_loop_guard_text,
    load_trace_json,
    load_trace_run,
    resolve_run_dir,
    safe_int,
    valid_sha,
)

_MUTATING_TOOLS = frozenset({
    "Write",
    "Edit",
    "MultiEdit",
    "NotebookEdit",
    "MergeWorktree",
})
_MAX_REPLAY_OUTPUT_BYTES = 512 * 1024
_IDENT_RE = re.compile(r"[^A-Za-z0-9_]+")


@dataclass(frozen=True)
class DivergenceRecord:
    turn_index: int
    agent: str
    seq: int
    kind: str
    recorded: str
    replayed: str
    detail: str
    tool_name: str = ""
    tool_call_id: str = ""

    def to_dict(self) -> dict[str, object]:
        return {str(k): v for k, v in asdict(self).items()}


@dataclass(frozen=True)
class ReplayTurnSummary:
    turn_index: int
    agent: str
    seq: int
    recorded_tool_calls: int
    replayed_intercepts: int
    replayed_breaks: int
    recorded_finish: str
    replayed_action: str
    divergences: int

    def to_dict(self) -> dict[str, object]:
        return {str(k): v for k, v in asdict(self).items()}


@dataclass(frozen=True)
class ReplayReport:
    run_id: str
    root: str
    strict: bool
    halted_early: bool
    total_turns: int
    replayed_turns: int
    total_tool_calls: int
    intercepted_calls: int
    recorded_stop_reason: str
    replayed_stop_reason: str
    divergences: tuple[DivergenceRecord, ...]
    turn_summaries: tuple[ReplayTurnSummary, ...]
    passed: bool

    def to_dict(self) -> dict[str, object]:
        return {str(k): v for k, v in asdict(self).items()}


_STOP_REASON_ALIASES = {
    "stop": "end_turn",
    "end_turn": "end_turn",
    "length": "max_tokens",
    "max_tokens": "max_tokens",
}


def _normalize_stop_reason(raw: str) -> str:
    cleaned = raw.strip()
    if not cleaned:
        return ""
    return _STOP_REASON_ALIASES.get(cleaned.lower(), cleaned)


def _parse_args_dict(raw: object) -> dict[str, object]:
    if isinstance(raw, dict):
        return {str(k): v for k, v in raw.items()}
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                return {str(k): v for k, v in parsed.items()}
        except (ValueError, RecursionError):
            return {}
    return {}


def _extract_tool_calls(resp_msg: Mapping[str, object]) -> list[tuple[str, str, dict[str, object]]]:
    raw_calls = resp_msg.get("tool_calls")
    if not isinstance(raw_calls, list):
        return []
    out: list[tuple[str, str, dict[str, object]]] = []
    for tc in raw_calls:
        if not isinstance(tc, dict):
            continue
        tc_id = str(tc.get("id") or "")
        raw_fn = tc.get("function")
        fn: Mapping[str, object] = raw_fn if isinstance(raw_fn, dict) else {}
        name = str(fn.get("name") if fn else tc.get("name") or "")
        raw_args = fn.get("arguments") if fn else tc.get("arguments")
        if name:
            out.append((tc_id, name, _parse_args_dict(raw_args)))
    return out


def _unanswered_tool_calls(messages: Sequence[Mapping[str, object]]) -> list[tuple[str, str]]:
    open_calls: list[tuple[str, str]] = []
    for msg in messages:
        role = msg.get("role")
        if role == "assistant":
            raw_tcs = msg.get("tool_calls")
            if isinstance(raw_tcs, list):
                for tc in raw_tcs:
                    if isinstance(tc, dict) and tc.get("id"):
                        raw_fn = tc.get("function")
                        fn: Mapping[str, object] = raw_fn if isinstance(raw_fn, dict) else {}
                        open_calls.append((str(tc["id"]), str(fn.get("name") or "")))
        elif role == "tool":
            tcid = str(msg.get("tool_call_id") or "")
            idx = next((i for i in reversed(range(len(open_calls))) if open_calls[i][0] == tcid), None)
            if idx is not None:
                del open_calls[idx]
    return open_calls


def _load_turn_messages(root: Path, message_shas: tuple[str, ...]) -> list[dict[str, object]]:
    messages: list[dict[str, object]] = []
    for raw_sha in message_shas:
        sha = valid_sha(raw_sha)
        if not sha:
            continue
        try:
            loaded = load_trace_json(root, f"messages/{sha}.json")
        except (OSError, ValueError, RecursionError):
            continue
        if isinstance(loaded, dict):
            messages.append({str(k): v for k, v in loaded.items()})
    return messages


def _load_tool_output_text(root: Path, result_row: Mapping[str, object] | None) -> str:
    if result_row is None:
        return ""
    output_path = str(result_row.get("output_path") or "")
    if output_path:
        candidate: Path | None = None
        if not Path(output_path).is_absolute():
            try:
                candidate = safe_trace_path(root, output_path)
            except ValueError:
                candidate = None
        if candidate is not None and candidate.is_file():
            try:
                if candidate.stat().st_size <= _MAX_REPLAY_OUTPUT_BYTES:
                    return candidate.read_text(encoding="utf-8", errors="replace")
            except OSError:
                pass
    return str(result_row.get("content") or "")


def _recorded_tool_results_map(events: Sequence[Mapping[str, object]]) -> dict[tuple[str, str], Mapping[str, object]]:
    out: dict[tuple[str, str], Mapping[str, object]] = {}
    for row in events:
        if row.get("type") != "tool_result":
            continue
        agent = str(row.get("agent") or "lead")
        tcid = str(row.get("tool_call_id") or "")
        if tcid:
            out[(agent, tcid)] = row
    return out


def _intervening_rows(
    events: Sequence[Mapping[str, object]],
    agent: str,
    prev_seq: int,
    curr_seq: int,
) -> list[Mapping[str, object]]:
    return [
        row for row in events
        if prev_seq < safe_int(row.get("seq")) < curr_seq
        and str(row.get("agent") or "lead") == agent
    ]


def _make_div(
    *,
    turn_index: int,
    agent: str,
    seq: int,
    kind: str,
    recorded: str,
    replayed: str,
    detail: str,
    tool_name: str = "",
    tool_call_id: str = "",
    redact: bool,
    secrets: tuple[str, ...],
) -> DivergenceRecord:
    return DivergenceRecord(
        turn_index=turn_index,
        agent=agent,
        seq=seq,
        kind=kind,
        recorded=redact_text(recorded, redact=redact, known_secrets=secrets),
        replayed=redact_text(replayed, redact=redact, known_secrets=secrets),
        detail=redact_text(detail, redact=redact, known_secrets=secrets),
        tool_name=tool_name,
        tool_call_id=tool_call_id,
    )


def _replay_agent_calls(
    root: Path,
    run: TraceRun,
    agent: str,
    calls: Sequence[ModelCallRecord],
    results_map: Mapping[tuple[str, str], Mapping[str, object]],
    *,
    strict: bool,
    effective_guards: Mapping[str, object],
    redact: bool,
    secrets: tuple[str, ...],
) -> tuple[list[DivergenceRecord], list[ReplayTurnSummary], int, int, str, bool]:
    guard = LoopGuard(LoopGuardConfig.from_guards(effective_guards))
    divergences: list[DivergenceRecord] = []
    summaries: list[ReplayTurnSummary] = []
    total_tool_calls = 0
    intercepted_calls = 0
    replayed_stop = ""
    halted_early = False
    prev_seq = 0

    for idx, call in enumerate(calls, start=1):
        turn_divs: list[DivergenceRecord] = []
        turn_intercepts = 0
        turn_breaks = 0
        replayed_action = "continue"

        intervening = _intervening_rows(run.events, agent, prev_seq, call.seq)
        prev_seq = call.seq

        for row in intervening:
            if row.get("type") == "compaction_done":
                brk = guard.record_compaction(
                    str(row.get("kind") or "summary"),
                    safe_int(row.get("tokens_before")),
                    safe_int(row.get("tokens_after")),
                )
                if brk is not None:
                    turn_divs.append(_make_div(
                        turn_index=idx, agent=agent, seq=safe_int(row.get("seq")),
                        kind="compaction_boundary", recorded="continued",
                        replayed="stop" if brk.should_stop else "steer",
                        detail=brk.notice, redact=redact, secrets=secrets,
                    ))
                    if brk.should_stop:
                        turn_breaks += 1
                        replayed_stop = "compaction_loop"
                        replayed_action = "stop"

        if call.message_shas:
            msgs = _load_turn_messages(root, call.message_shas)
            unanswered = _unanswered_tool_calls(msgs)
            if unanswered:
                missing_desc = ", ".join(f"{name}({tcid})" for tcid, name in unanswered[:5])
                turn_divs.append(_make_div(
                    turn_index=idx, agent=agent, seq=call.seq,
                    kind="tool_call_pairing", recorded="paired", replayed="unanswered",
                    detail=f"unanswered tool_calls before turn {idx}: {missing_desc}",
                    redact=redact, secrets=secrets,
                ))

        resp_sha = valid_sha(call.response_sha)
        resp_msg: dict[str, object] | None = None
        if resp_sha:
            try:
                loaded = load_trace_json(root, f"messages/{resp_sha}.json")
                if isinstance(loaded, dict):
                    resp_msg = {str(k): v for k, v in loaded.items()}
            except (OSError, ValueError, RecursionError):
                resp_msg = None
        if resp_msg is None:
            turn_divs.append(_make_div(
                turn_index=idx, agent=agent, seq=call.seq,
                kind="missing_artifact", recorded=call.response_sha, replayed="missing",
                detail=f"could not load messages/{call.response_sha}.json",
                redact=redact, secrets=secrets,
            ))
            summaries.append(ReplayTurnSummary(
                turn_index=idx, agent=agent, seq=call.seq, recorded_tool_calls=0,
                replayed_intercepts=turn_intercepts, replayed_breaks=turn_breaks,
                recorded_finish=call.finish, replayed_action="missing_artifact",
                divergences=len(turn_divs),
            ))
            divergences.extend(turn_divs)
            if strict:
                halted_early = True
                break
            continue

        tool_calls = _extract_tool_calls(resp_msg)
        total_tool_calls += len(tool_calls)
        for tcid, name, args in tool_calls:
            res_row = results_map.get((agent, tcid))
            rec_content = _load_tool_output_text(root, res_row)
            rec_is_error = bool(res_row.get("is_error", False)) if res_row else False
            rec_was_blocked = is_loop_guard_text(rec_content)

            intercept = guard.check_before_call(name, args)
            if intercept is not None:
                intercepted_calls += 1
                turn_intercepts += 1
                loop_brk = guard.record_intercept(intercept)
                if not rec_was_blocked:
                    turn_divs.append(_make_div(
                        turn_index=idx, agent=agent, seq=call.seq,
                        kind="loop_guard_intercept", recorded="executed",
                        replayed=f"intercepted({intercept.kind})",
                        detail=intercept.message, tool_name=name, tool_call_id=tcid,
                        redact=redact, secrets=secrets,
                    ))
                    replayed_action = "intercept"
                if loop_brk.should_stop:
                    turn_breaks += 1
                    replayed_stop = "doom_loop"
                    replayed_action = "stop"
                    turn_divs.append(_make_div(
                        turn_index=idx, agent=agent, seq=call.seq,
                        kind="loop_guard_break", recorded=call.finish or "continued",
                        replayed="doom_loop", detail=loop_brk.notice, tool_name=name,
                        tool_call_id=tcid, redact=redact, secrets=secrets,
                    ))
                    break
            else:
                guard.record_call(
                    name,
                    args,
                    rec_content,
                    is_error=rec_is_error,
                    mutates=name in _MUTATING_TOOLS,
                )

        if not replayed_stop and tool_calls:
            guard.on_turn_completed()
            state_brk = guard.consume_state_steer()
            if state_brk is not None:
                turn_intercepts += 1
                if state_brk.should_stop:
                    turn_breaks += 1
                    replayed_stop = "doom_loop"
                    replayed_action = "stop"
                else:
                    replayed_action = "state_steer"
                turn_divs.append(_make_div(
                    turn_index=idx, agent=agent, seq=call.seq,
                    kind="loop_guard_break" if state_brk.should_stop else "loop_guard_state_saturation",
                    recorded="continued", replayed=replayed_action,
                    detail=state_brk.notice, tool_name=state_brk.tool_name,
                    redact=redact, secrets=secrets,
                ))

        if not tool_calls and not replayed_stop:
            replayed_action = "finish"
            replayed_stop = _normalize_stop_reason(call.finish) or "end_turn"

        divergences.extend(turn_divs)
        summaries.append(ReplayTurnSummary(
            turn_index=idx,
            agent=agent,
            seq=call.seq,
            recorded_tool_calls=len(tool_calls),
            replayed_intercepts=turn_intercepts,
            replayed_breaks=turn_breaks,
            recorded_finish=call.finish,
            replayed_action=replayed_action,
            divergences=len(turn_divs),
        ))
        if (strict and turn_divs) or replayed_stop == "doom_loop" or replayed_stop == "compaction_loop":
            if strict and turn_divs:
                halted_early = True
            break

    return divergences, summaries, total_tool_calls, intercepted_calls, replayed_stop, halted_early


def replay_trace(
    run_dir: Path | str,
    *,
    strict: bool = False,
    guards: Mapping[str, object] | None = None,
    redact: bool = True,
    known_secrets: Iterable[str] | None = None,
) -> ReplayReport:
    """Deterministically replay a recorded trace against current harness logic with zero LLM calls."""
    root = resolve_run_dir(run_dir)
    secrets = tuple(known_secrets) if known_secrets is not None else (env_known_secrets() if redact else ())
    # Load raw events internally for faithful LoopGuard hashes, then redact every reported string.
    run = load_trace_run(root, redact=False)
    effective_guards: dict[str, object] = dict(run.guards)
    if guards:
        effective_guards.update(guards)

    results_map = _recorded_tool_results_map(run.events)
    turn_calls_by_agent: dict[str, list[ModelCallRecord]] = {}
    for mc in run.model_calls:
        if mc.role == "turn":
            turn_calls_by_agent.setdefault(mc.agent, []).append(mc)

    total_turns = sum(len(v) for v in turn_calls_by_agent.values())
    all_divs: list[DivergenceRecord] = []
    all_summaries: list[ReplayTurnSummary] = []
    total_tool_calls = 0
    intercepted_calls = 0
    halted_early = False
    lead_replayed_stop = ""

    for agent in run.agents:
        calls = turn_calls_by_agent.get(agent)
        if not calls:
            continue
        divs, sums, n_tc, n_int, rep_stop, halted = _replay_agent_calls(
            root, run, agent, calls, results_map,
            strict=strict, effective_guards=effective_guards,
            redact=redact, secrets=secrets,
        )
        all_divs.extend(divs)
        all_summaries.extend(sums)
        total_tool_calls += n_tc
        intercepted_calls += n_int
        if agent == "lead" or not lead_replayed_stop:
            lead_replayed_stop = rep_stop
        if halted:
            halted_early = True
            break

    rec_stop = _normalize_stop_reason(run.lead_stop_reason)
    if not halted_early and rec_stop and lead_replayed_stop and rec_stop != lead_replayed_stop:
        all_divs.append(_make_div(
            turn_index=len(all_summaries),
            agent="lead",
            seq=all_summaries[-1].seq if all_summaries else 0,
            kind="stop_reason_mismatch",
            recorded=rec_stop,
            replayed=lead_replayed_stop,
            detail=f"recorded stop_reason={rec_stop!r}, replayed stop_reason={lead_replayed_stop!r}",
            redact=redact,
            secrets=secrets,
        ))

    return ReplayReport(
        run_id=redact_text(run.run_id, redact=redact, known_secrets=secrets),
        root=str(root),
        strict=strict,
        halted_early=halted_early,
        total_turns=total_turns,
        replayed_turns=len(all_summaries),
        total_tool_calls=total_tool_calls,
        intercepted_calls=intercepted_calls,
        recorded_stop_reason=redact_text(rec_stop, redact=redact, known_secrets=secrets),
        replayed_stop_reason=redact_text(lead_replayed_stop, redact=redact, known_secrets=secrets),
        divergences=tuple(all_divs),
        turn_summaries=tuple(all_summaries),
        passed=not all_divs,
    )


@dataclass(frozen=True)
class _ScriptedCall:
    id: str
    name: str
    args: dict[str, object]


@dataclass(frozen=True)
class _ScriptedCallsTurn:
    calls: tuple[_ScriptedCall, ...]


@dataclass(frozen=True)
class _ScriptedTextTurn:
    text: str


_ScriptedTurn = _ScriptedCallsTurn | _ScriptedTextTurn


def _extract_lead_script(
    root: Path,
    run: TraceRun,
    *,
    redact: bool,
    secrets: tuple[str, ...],
) -> tuple[str, list[_ScriptedTurn], dict[str, list[tuple[str, bool, int | None]]]]:
    """Extract redacted lead prompt, scripted model turns, and per-tool canned outputs."""
    user_prompt = "Replayed task from execution trace"
    for row in run.events:
        if row.get("type") == "request" and str(row.get("agent") or "lead") == "lead" and row.get("prompt"):
            user_prompt = str(row["prompt"])
            break

    lead_calls = [m for m in run.model_calls if m.agent == "lead" and m.role == "turn"]
    scripted_turns: list[_ScriptedTurn] = []
    tool_outputs: dict[str, list[tuple[str, bool, int | None]]] = {}
    results_map = _recorded_tool_results_map(run.events)

    for mc in lead_calls:
        sha = valid_sha(mc.response_sha)
        if not sha:
            continue
        try:
            resp = load_trace_json(root, f"messages/{sha}.json")
        except (OSError, ValueError, RecursionError):
            continue
        if not isinstance(resp, dict):
            continue
        tcs = _extract_tool_calls(resp)
        if tcs:
            turn_calls: list[_ScriptedCall] = []
            for tcid, name, args in tcs:
                clean_args: dict[str, object] = redact_value(args, redact=redact, known_secrets=secrets)
                turn_calls.append(_ScriptedCall(id=tcid, name=name, args=clean_args))
                res_row = results_map.get(("lead", tcid))
                if res_row is not None:
                    out_text = redact_text(
                        _load_tool_output_text(root, res_row)[:2000],
                        redact=redact,
                        known_secrets=secrets,
                    )
                    is_err = bool(res_row.get("is_error", False))
                    ec_raw = res_row.get("exit_code")
                    ec = safe_int(ec_raw) if ec_raw is not None and not isinstance(ec_raw, bool) else None
                    tool_outputs.setdefault(name, []).append((out_text, is_err, ec))
            scripted_turns.append(_ScriptedCallsTurn(calls=tuple(turn_calls)))
        else:
            content = redact_text(str(resp.get("content") or ""), redact=redact, known_secrets=secrets)
            scripted_turns.append(_ScriptedTextTurn(text=content))

    clean_prompt = redact_text(user_prompt, redact=redact, known_secrets=secrets)
    return clean_prompt, scripted_turns, tool_outputs


def generate_pytest_fixture(
    run_dir: Path | str,
    out_path: Path | str,
    *,
    strict: bool = False,
    redact: bool = True,
    known_secrets: Iterable[str] | None = None,
) -> Path:
    """Project a recorded trace run into a standalone redacted pytest regression test file."""
    root = resolve_run_dir(run_dir)
    secrets = tuple(known_secrets) if known_secrets is not None else (env_known_secrets() if redact else ())
    run = load_trace_run(root, redact=False)
    report = replay_trace(root, strict=strict, redact=redact, known_secrets=secrets)
    prompt, turns, tool_outputs = _extract_lead_script(root, run, redact=redact, secrets=secrets)
    safe_name = _IDENT_RE.sub("_", run.run_id).strip("_").lower() or "trace_run"
    fn_name = f"test_replay_{safe_name}"

    lines: list[str] = [
        f'"""Auto-generated deterministic regression test from trace {redact_text(run.run_id, redact=redact, known_secrets=secrets)}."""',
        "",
        "from __future__ import annotations",
        "",
        "from pathlib import Path",
        "",
        "import pytest",
        "",
        "from penna.utils import events as ev",
        "from penna.runtime.core.loop import query",
        "from penna.tools.base import Tool, ToolOutput, obj",
        "from tests.agent_factory import make_agent",
        "from tests.fake import FakeModel, call, text",
        "",
        "",
        f"EXPECTED_RECORDED_STOP = {report.recorded_stop_reason!r}",
        f"EXPECTED_REPLAYED_STOP = {report.replayed_stop_reason!r}",
        f"EXPECTED_INTERCEPTED_CALLS = {report.intercepted_calls!r}",
        f"TOOL_OUTPUTS = {tool_outputs!r}",
        "",
        "",
        "def _make_stub_tool(name: str) -> Tool:",
        "    queue = list(TOOL_OUTPUTS.get(name, []))",
        "",
        "    async def _run(args, ctx):",
        "        if queue:",
        "            content, is_err, ec = queue.pop(0)",
        "            return ToolOutput(content, is_err, exit_code=ec)",
        '        return ToolOutput("", False)',
        "",
        '    return Tool(name, f"replayed stub for {name}", obj({}, []), _run, read_only=False, auto_allow=True)',
        "",
        "",
        "@pytest.mark.asyncio",
        f"async def {fn_name}(tmp_path: Path) -> None:",
        "    turns = [",
    ]
    for turn in turns:
        if isinstance(turn, _ScriptedCallsTurn):
            if len(turn.calls) == 1:
                c = turn.calls[0]
                lines.append(f"        call({c.name!r}, {c.args!r}, {c.id!r}),")
            else:
                parts = [
                    f"*call({c.name!r}, {c.args!r}, {c.id!r}, index={i})"
                    for i, c in enumerate(turn.calls)
                ]
                lines.append(f"        [{', '.join(parts)}],")
        else:
            lines.append(f"        text({turn.text!r}),")
    lines.extend([
        "    ]",
        "    model = FakeModel(*turns)",
        "    tools = [_make_stub_tool(name) for name in sorted(TOOL_OUTPUTS)]",
        '    agent = make_agent(tmp_path, model, mode="bypassPermissions", tools=tools)',
        f"    events = [e async for e in query({prompt!r}, agent)]",
        "    done = events[-1]",
        "    assert isinstance(done, ev.Done)",
        "    assert done.turns >= 1",
    ])
    if report.replayed_stop_reason:
        lines.append("    assert done.stop_reason in {EXPECTED_RECORDED_STOP, EXPECTED_REPLAYED_STOP}")
    lines.append("")

    dest = Path(out_path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text("\n".join(lines), encoding="utf-8", newline="\n")
    return dest
