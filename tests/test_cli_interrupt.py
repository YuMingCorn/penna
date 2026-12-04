"""Ctrl-C in the penna CLI: interrupt only the current request, any number of times, and always finish cleanup.

Every test starts a child process (sigint_child.py) that runs the real `main()` and `asyncio.run`, because
inside pytest there is no asyncio SIGINT handler and a raised SIGINT would abort pytest itself. The child
sends each SIGINT from an event (the model stream reached a point, a tool started, the input layer was asked
for the next line). Tests only assert what a user can observe: output lines, exit code, marker files and the
session file.

Tests marked "regression guard" pass on the code from before the fix; they protect behaviour that must not change.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

import pytest

CHILD = Path(__file__).with_name("sigint_child.py")
INTERRUPTED = "已中斷"
RESULT_PREFIX = "@@RESULT@@"
CHILD_TIMEOUT = 90


@dataclass
class Run:
    code: int
    stdout: str
    stderr: str
    obs: dict
    workdir: Path

    def session_lines(self) -> list[dict]:
        path = Path(self.obs["session_path"])
        if not path.exists():
            return []
        return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x.strip()]

    def session_end_logged(self) -> bool:
        return any(r.get("kind") == "event" and r["event"].get("type") == "hook_ran"
                   and r["event"].get("event") == "SessionEnd" for r in self.session_lines())

    def session_history(self) -> dict:
        """Tool calls and tool results as stored in the session file (what a resumed session would load)."""
        calls, answered = [], []
        for r in self.session_lines():
            m = r.get("message") or {}
            if r.get("kind") == "message" and m.get("role") == "assistant":
                calls += [tc["id"] for tc in m.get("tool_calls") or []]
            elif r.get("kind") == "message" and m.get("role") == "tool":
                answered.append(m["tool_call_id"])
        return {"calls": calls, "unanswered": [c for c in calls if c not in answered],
                "orphans": [a for a in answered if a not in calls]}

    @property
    def interrupts(self) -> int:
        return self.stdout.count(INTERRUPTED)


@pytest.fixture(scope="module")
def run_child(tmp_path_factory):
    cache: dict[str, Run] = {}

    def run(scenario: str) -> Run:
        if scenario not in cache:
            workdir = tmp_path_factory.mktemp(scenario)
            env = {**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8", "NO_COLOR": "1"}
            try:
                proc = subprocess.run([sys.executable, str(CHILD), scenario, str(workdir)], input=b"",
                                      capture_output=True, timeout=CHILD_TIMEOUT, env=env, cwd=str(workdir))
            except subprocess.TimeoutExpired as e:
                pytest.fail(f"child {scenario} hung for {CHILD_TIMEOUT}s\nstdout tail: "
                            f"{(e.stdout or b'').decode('utf-8', 'replace')[-1500:]}")
            stdout = proc.stdout.decode("utf-8", "replace")
            stderr = proc.stderr.decode("utf-8", "replace")
            lines = [x for x in stdout.splitlines() if x.startswith(RESULT_PREFIX)]
            if not lines:
                pytest.fail(f"child {scenario} printed no result (exit {proc.returncode})\n"
                            f"stdout tail: {stdout[-1500:]}\nstderr tail: {stderr[-1500:]}")
            obs = json.loads(lines[-1][len(RESULT_PREFIX):])
            cache[scenario] = Run(obs["exit_code"], stdout, stderr, obs, workdir)
        return cache[scenario]

    return run


def assert_cleanup_complete(r: Run, *, team: bool) -> None:
    """team.shutdown (when a team exists), SessionEnd and ctx.aclose all ran to the end, in this order."""
    expected = (["team_shutdown"] if team else []) + ["session_end", "aclose"]
    assert r.obs["order"] == expected, f"cleanup steps finished: {r.obs['order']}, expected {expected}"
    assert r.session_end_logged(), "SessionEnd hook run is missing from the session file"


def assert_no_traceback(r: Run) -> None:
    assert "Traceback" not in r.stderr, r.stderr[-2000:]


def test_harness_premise_sigint_starts_as_default_handler(run_child):
    # The child must start in the state a real launch has, or the other tests prove nothing.
    r = run_child("three_interrupts")
    assert r.obs["sigint_initially_default"] is True


# ---- A: three interrupted requests in one launch ----------------------------------------------------------------

def test_three_interrupted_requests_then_the_repl_still_answers(run_child):
    r = run_child("three_interrupts")
    assert r.interrupts == 3, r.stdout[-1500:]
    assert "FINISHED-NORMALLY" not in r.stdout
    assert "QUICK-OK" in r.stdout, "the fourth request did not complete"
    assert r.code == 0, f"exit code {r.code}\n{r.stderr[-1500:]}"
    assert_no_traceback(r)


def test_interrupts_do_not_cancel_background_tasks(run_child):
    r = run_child("three_interrupts")
    reqs = r.obs["requests"]
    assert len(reqs) == 4, reqs
    for i, req in enumerate(reqs):
        assert req["bg"]["alive"] and not req["bg"]["cancelled"], f"background task dead at request {i + 1}: {reqs}"
    at_end = r.obs["bg"].get("at_session_end")
    assert at_end and at_end["alive"] and not at_end["cancelled"], f"background task dead at exit: {r.obs['bg']}"
    assert at_end["count"] > reqs[0]["bg"]["count"], "background task stopped making progress"


def test_exit_after_three_interrupts_runs_full_cleanup(run_child):
    r = run_child("three_interrupts")
    assert_cleanup_complete(r, team=True)
    assert r.obs["sigint_restored_default"], "SIGINT handler was not restored to the default"


# ---- A with tool calls ------------------------------------------------------------------------------------------

def test_second_interrupt_in_a_tool_call_leaves_a_valid_history(run_child):
    r = run_child("interrupt_in_tool")
    assert r.obs.get("tool_started")
    assert r.interrupts == 3, r.stdout[-1500:]
    assert "QUICK-OK" in r.stdout
    assert r.code == 0, f"exit code {r.code}\n{r.stderr[-1500:]}"
    for where in (r.obs["history"], r.session_history()):
        assert where["calls"], "the tool call never reached the history"
        assert where["unanswered"] == [] and where["orphans"] == [], where
    assert_cleanup_complete(r, team=True)


def test_regression_guard_first_interrupt_in_a_tool_call_leaves_a_valid_history(run_child):
    r = run_child("tool_first")
    assert r.obs.get("tool_started")
    assert r.interrupts == 1 and "QUICK-OK" in r.stdout
    for where in (r.obs["history"], r.session_history()):
        assert where["calls"] and where["unanswered"] == [] and where["orphans"] == [], where
    assert r.code == 0
    assert_cleanup_complete(r, team=True)


def test_two_sigints_on_the_same_request_interrupt_only_that_request(run_child):
    r = run_child("double_sigint")
    assert r.interrupts == 1, r.stdout[-1500:]
    assert "QUICK-OK" in r.stdout, "the REPL did not survive two SIGINTs on one request"
    assert r.code == 0, f"exit code {r.code}\n{r.stderr[-1500:]}"
    assert_no_traceback(r)
    assert_cleanup_complete(r, team=True)
    req = r.obs["requests"]
    assert all(x["bg"]["alive"] and not x["bg"]["cancelled"] for x in req), req


# ---- idle Ctrl-C ---------------------------------------------------------------------------------------------------

def test_regression_guard_idle_sigint_exits_130_after_full_cleanup_without_a_traceback(run_child):
    r = run_child("idle_sigint")
    assert "QUICK-OK" in r.stdout
    assert r.code == 130, f"exit code {r.code}\n{r.stderr[-1500:]}"
    assert r.stderr.strip() == "", r.stderr[-1500:]
    assert r.interrupts == 0
    assert_cleanup_complete(r, team=True)


def test_two_sigints_at_idle_still_finish_cleanup(run_child):
    # The second SIGINT arrives while the CLI is already quitting; it must not abort the cleanup.
    r = run_child("idle_double_sigint")
    assert r.code == 130, f"exit code {r.code}; stderr: {r.stderr[-1500:]}"
    assert r.stderr.strip() == "", r.stderr[-1500:]
    assert_cleanup_complete(r, team=True)


# ---- B: -p mode and startup ------------------------------------------------------------------------------------

def test_p_mode_interrupted_runs_cleanup(run_child):
    r = run_child("p_interrupted")
    assert r.code == 130, f"exit code {r.code}\n{r.stderr[-1500:]}"
    assert_cleanup_complete(r, team=False)


def test_regression_guard_p_mode_model_error_runs_cleanup(run_child):
    r = run_child("p_model_raises")
    assert r.code == 1
    assert_cleanup_complete(r, team=False)


def test_p_mode_unexpected_exception_runs_cleanup(run_child):
    r = run_child("p_escape")
    assert r.code == 1
    assert "renderer exploded" in r.stderr
    assert_cleanup_complete(r, team=False)


def test_p_mode_session_start_failure_runs_cleanup(run_child):
    r = run_child("p_startup_raises")
    assert r.code == 1
    assert "session start exploded" in r.stderr
    assert_cleanup_complete(r, team=False)


def test_startup_failure_runs_cleanup(run_child):
    r = run_child("startup_raises")
    assert r.code == 1
    assert "startup exploded" in r.stderr
    assert_cleanup_complete(r, team=False)


def test_startup_interrupted_runs_cleanup(run_child):
    r = run_child("startup_interrupted")
    assert r.code == 130, f"exit code {r.code}\n{r.stderr[-1500:]}"
    assert_cleanup_complete(r, team=False)


# ---- C: the prompt_toolkit key-event path ----------------------------------------------------------------------

def test_team_mail_closes_the_idle_prompt_before_the_lead_turn(run_child):
    # Team mail wakes the lead while the idle prompt waits on its executor thread. The prompt is closed first,
    # so no prompt is left reading the keyboard beside the steering line while the lead handles the mail.
    # (Ctrl-C during a request now comes from the steering line: tests/test_steer_input.py.)
    r = run_child("ptk_mail_wake")
    assert "收到團隊成員的信" in r.stdout, "scenario did not reach the lead wake-up request"
    assert r.obs["idle_prompt_open_during_mail_turn"] is False, "the idle prompt was still open during the mail turn"
    assert "MAIL-OK" in r.stdout and "QUICK-OK" in r.stdout, "the REPL did not continue after the mail turn"
    assert r.interrupts == 0
    assert r.code == 0, f"exit code {r.code}\n{r.stderr[-1500:]}"
    assert_cleanup_complete(r, team=True)


def test_regression_guard_prompt_toolkit_idle_ctrl_c_does_nothing(run_child):
    r = run_child("ptk_idle_key_event")
    assert r.interrupts == 0
    assert "QUICK-OK" in r.stdout
    assert r.code == 0, f"exit code {r.code}\n{r.stderr[-1500:]}"
    assert_cleanup_complete(r, team=False)


# ---- a cleanup step that fails itself must not skip the later steps -----------------------------------------------

def test_team_shutdown_failure_does_not_skip_session_end_and_aclose(run_child):
    r = run_child("team_shutdown_raises")
    assert r.obs["order"] == ["session_end", "aclose"], f"cleanup steps finished: {r.obs['order']}"
    assert r.session_end_logged(), "SessionEnd hook run is missing from the session file"
    assert "team shutdown exploded" in r.stderr, "the failure itself must still be reported"
    assert r.code == 1


def test_session_end_failure_does_not_skip_aclose(run_child):
    r = run_child("session_end_raises")
    assert r.obs["order"] == ["team_shutdown", "aclose"], f"cleanup steps finished: {r.obs['order']}"
    assert "session end exploded" in r.stderr, "the failure itself must still be reported"
    assert r.code == 1
