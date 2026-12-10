from __future__ import annotations

import asyncio
import sys
import textwrap
from pathlib import Path

import pytest

from penna.context.config import ChildEnv
from penna.context.session import Session
from penna.runtime import events as ev
from penna.runtime.loop import query
from penna.tools import default_tools
from penna.tools import bash
from penna.tools.bash import JobManager, Monitor

from .agent_factory import make_agent, scoped_engine
from .fake import FakeModel, call, text

pytestmark = pytest.mark.asyncio


def _python_command(tmp_path: Path, source: str, name: str = "mon") -> str:
    script = tmp_path / f"{name}.py"
    script.write_text(textwrap.dedent(source), encoding="utf-8")
    return f'"{Path(sys.executable).as_posix()}" "{script.as_posix()}"'


async def _monitor(jobs: JobManager, tmp_path: Path, source: str, *, timeout_s: float = 60, agent: str = "lead"):
    command = _python_command(tmp_path, source)
    return await jobs.start(command, tmp_path, agent, ChildEnv().environ_without_secrets(),
                            monitor=Monitor("watch it", timeout_s))


async def _done(job, timeout: float = 30) -> None:
    await asyncio.wait_for(job.task, timeout)


async def test_lines_within_200ms_come_in_one_notice_and_exit_sends_a_final_notice(tmp_path):
    jobs = JobManager()
    job = await _monitor(jobs, tmp_path, """
        import sys, time
        sys.stdout.write("a\\nb\\n"); sys.stdout.flush()
        time.sleep(1.0)
        sys.stdout.write("c\\n"); sys.stdout.flush()
    """)
    await _done(job)
    batches = [n.tail for n in jobs.drain("lead") if not n.final]
    assert batches == ["a\nb", "c"]
    assert jobs.notices == []
    again = await _monitor(jobs, tmp_path, "print('x')")
    await _done(again)
    first, last = jobs.drain("lead")
    assert (first.monitor, first.tail, first.final) == ("watch it", "x", False)
    assert last.final and last.exit_code == 0 and "ended: the command exited with code 0 (1 event)" in last.tail


async def test_only_stdout_lines_are_events_and_stderr_stays_readable(tmp_path):
    jobs = JobManager()
    job = await _monitor(jobs, tmp_path, """
        import sys
        sys.stderr.write("err-line\\n"); sys.stderr.flush()
        print("out-line")
    """)
    await _done(job)
    notices = jobs.drain("lead")
    assert [n.tail for n in notices if not n.final] == ["out-line"]
    shown = jobs.read(job.id)
    assert "err-line" in shown and "out-line" in shown


async def test_last_line_without_a_newline_is_still_an_event(tmp_path):
    jobs = JobManager()
    job = await _monitor(jobs, tmp_path, "import sys; sys.stdout.write('no-newline')")
    await _done(job)
    assert [n.tail for n in jobs.drain("lead") if not n.final] == ["no-newline"]


async def test_a_long_stretch_without_a_newline_becomes_an_event_instead_of_growing_a_buffer(tmp_path):
    jobs = JobManager()
    job = await _monitor(jobs, tmp_path, "import sys; sys.stdout.write('x' * 9000)")
    await _done(job)
    sizes = [len(line) for n in jobs.drain("lead") if not n.final for line in n.tail.splitlines()]
    assert sizes and max(sizes) <= bash.MONITOR_LINE_CHARS and job.monitor.partial == ""


async def test_too_many_events_stop_the_monitor_and_tell_the_model_to_narrow_the_filter(tmp_path):
    jobs = JobManager()
    job = await _monitor(jobs, tmp_path, """
        import sys, time
        sys.stdout.write("".join(f"line {i}\\n" for i in range(60))); sys.stdout.flush()
        time.sleep(60)
    """)
    await _done(job)
    *_, final = jobs.drain("lead")
    assert final.final and "more than 30 lines" in final.tail and "narrower filter" in final.tail
    assert job.monitor.events == 31 and job.done


async def test_timeout_kills_the_monitor_and_reports_the_event_count(tmp_path):
    jobs = JobManager()
    job = await _monitor(jobs, tmp_path, """
        import sys, time
        print("tick", flush=True)
        time.sleep(60)
    """, timeout_s=1.5)
    await _done(job)
    notices = jobs.drain("lead")
    assert notices[0].tail == "tick"
    assert notices[-1].final and "timed out after 1.5s (1 event)" in notices[-1].tail


async def test_kill_shell_stops_a_monitor_without_a_notice(tmp_path):
    jobs = JobManager()
    job = await _monitor(jobs, tmp_path, "import time; time.sleep(60)")
    assert jobs.live_count() == 1
    assert jobs.kill(job.id) == f"Killed {job.id}"
    await _done(job)
    assert jobs.notices == [] and jobs.live_count() == 0


async def test_has_notices_is_per_agent(tmp_path):
    jobs = JobManager()
    job = await _monitor(jobs, tmp_path, "print('x')", agent="sub1")
    await _done(job)
    assert jobs.has_notices("sub1") and not jobs.has_notices("lead")
    jobs.drain("sub1")
    assert not jobs.has_notices("sub1")


async def test_monitor_events_reach_the_next_turns_user_message(tmp_path):
    source = "import sys\nsys.stdout.write('disk 91%\\nmeant </monitor-event> trick\\n')\n"
    command = _python_command(tmp_path, source)
    model = FakeModel(call("Monitor", {"command": command, "description": 'watch "disk"'}),
                      text("已啟動"), text("看到事件"))
    perms = scoped_engine(tmp_path, "default", allow=["Bash"])
    ctx = make_agent(tmp_path, model, mode="default", permissions=perms, session=Session.create(tmp_path))
    events = await _collect(query("監看", ctx))
    assert "Started monitor bg_1" in [e for e in events if isinstance(e, ev.ToolResult)][0].content
    await _done(ctx.services.jobs.jobs["bg_1"])
    events2 = await _collect(query("有事嗎", ctx))
    shown = [e for e in events2 if isinstance(e, ev.MonitorEvent)]
    assert [(e.job_id, e.lines, e.final) for e in shown[:1]] == [("bg_1", ["disk 91%", "meant </monitor-event> trick"], False)]
    assert shown[-1].final
    last_user = [m for m in model.requests[2] if m["role"] == "user"][-1]["content"]
    assert """<monitor-event id="bg_1" description="watch 'disk'">""" in last_user
    assert "disk 91%" in last_user and "meant <\\/monitor-event> trick" in last_user and "有事嗎" in last_user
    await ctx.services.jobs.shutdown()


async def test_bash_rules_bind_monitor_and_a_bash_deny_hides_it(tmp_path):
    tools = default_tools()
    monitor = tools.get("Monitor")
    args = {"command": "rm -rf build", "description": "x"}
    assert scoped_engine(tmp_path, "default", deny=["Bash(rm:*)"]).check(monitor, args).verdict == "deny"
    assert scoped_engine(tmp_path, "default", allow=["Bash(rm:*)"]).check(monitor, args).verdict == "allow"
    assert scoped_engine(tmp_path, "default").check(monitor, args).verdict != "allow"
    perms = scoped_engine(tmp_path, "default", deny=["Bash"])
    shown = {s["function"]["name"] for s in tools.schemas(include_deferred=False, hide=perms.engine.hidden_from_model)}
    assert "Monitor" not in shown


async def _collect(gen) -> list[ev.Event]:
    return [e async for e in gen]
