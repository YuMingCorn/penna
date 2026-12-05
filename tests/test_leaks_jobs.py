from __future__ import annotations

import asyncio
import gc
import sys
import textwrap
import weakref
from pathlib import Path

import pytest

from penna.context.config import ChildEnv
from penna.tools import bash
from penna.tools.bash import JobManager


def _python_command(tmp_path: Path, source: str, name: str = "job") -> str:
    script = tmp_path / f"{name}.py"
    script.write_text(textwrap.dedent(source), encoding="utf-8")
    return f'"{Path(sys.executable).as_posix()}" "{script.as_posix()}"'


async def _start(jobs: JobManager, tmp_path: Path, command: str, agent: str = "lead", **kwargs):
    return await jobs.start(command, tmp_path, agent, ChildEnv().environ_without_secrets(), **kwargs)


async def _finished(job, timeout: float = 20) -> None:
    await asyncio.wait_for(job.task, timeout)


@pytest.mark.asyncio
async def test_finished_jobs_are_forgotten_beyond_the_kept_limit(tmp_path, monkeypatch):
    monkeypatch.setattr(bash, "FINISHED_JOBS_KEPT", 3)
    jobs = JobManager()
    command = _python_command(tmp_path, "print('hi')")
    started = []
    for _ in range(7):
        job = await _start(jobs, tmp_path, command)
        await _finished(job)
        started.append(job)
    oldest = weakref.ref(started[0])
    ids = [job.id for job in started]
    del job, started
    gc.collect()
    assert sorted(jobs.jobs) == sorted(ids[-3:])
    assert oldest() is None
    assert jobs.read(ids[0]).startswith("Error: no background job")
    assert "exited with code 0" in jobs.read(ids[-1])
    assert jobs.kill(ids[-1]) == f"{ids[-1]} already exited with code 0"


@pytest.mark.asyncio
async def test_running_jobs_are_never_forgotten(tmp_path, monkeypatch):
    monkeypatch.setattr(bash, "FINISHED_JOBS_KEPT", 1)
    jobs = JobManager()
    sleeper = await _start(jobs, tmp_path, _python_command(tmp_path, "import time\ntime.sleep(60)", "sleeper"))
    quick = _python_command(tmp_path, "print('hi')")
    try:
        for _ in range(4):
            await _finished(await _start(jobs, tmp_path, quick))
        assert sleeper.id in jobs.jobs and not sleeper.done
    finally:
        await jobs.shutdown()


@pytest.mark.asyncio
async def test_job_output_keeps_only_the_recent_tail(tmp_path, monkeypatch):
    monkeypatch.setattr(bash, "JOB_OUTPUT_LIMIT", 2_000)
    jobs = JobManager()
    command = _python_command(tmp_path, """
        import sys
        for i in range(400):
            sys.stdout.write(f"line {i:04d} " + "x" * 80 + "\\n")
        sys.stdout.write("THE END\\n")
    """)
    job = await _start(jobs, tmp_path, command)
    await _finished(job)
    assert len(job.output) <= 2 * 2_000
    text = jobs.read(job.id)
    assert "characters of earlier output were dropped" in text
    assert text.rstrip().endswith("THE END")
    assert "line 0000" not in text
    assert jobs.read(job.id).endswith("(no new output)")


def test_output_read_before_it_is_trimmed_is_not_reported_as_dropped(monkeypatch):
    monkeypatch.setattr(bash, "JOB_OUTPUT_LIMIT", 2_000)
    job = bash.Job(id="bg_1", command="x", agent="lead", proc=None, tree=None)
    job.append_output("a" * 3_000)
    job.read_pos = len(job.output)
    job.append_output("b" * 1_500)
    assert job.unseen_dropped == 0
    assert job.output[job.read_pos:] == "b" * 1_500


def test_output_trimmed_before_it_is_read_is_reported_as_dropped(monkeypatch):
    monkeypatch.setattr(bash, "JOB_OUTPUT_LIMIT", 2_000)
    job = bash.Job(id="bg_1", command="x", agent="lead", proc=None, tree=None)
    job.append_output("a" * 5_000)
    assert job.unseen_dropped == 3_000
    assert job.output == "a" * 2_000


@pytest.mark.asyncio
async def test_killing_a_finished_agents_jobs_leaves_no_undeliverable_notice(tmp_path):
    jobs = JobManager()
    job = await _start(jobs, tmp_path, _python_command(tmp_path, "import time\ntime.sleep(60)"), agent="sub1")
    assert jobs.kill_owned_by("sub1") == [job.id]
    await _finished(job)
    assert jobs.notices == []
    assert jobs.drain("sub1") == []


@pytest.mark.asyncio
async def test_finished_agents_undelivered_notices_are_dropped_and_others_are_kept(tmp_path):
    jobs = JobManager()
    command = _python_command(tmp_path, "print('done')")
    finished_by_itself = await _start(jobs, tmp_path, command, agent="sub1")
    lead_job = await _start(jobs, tmp_path, command, agent="lead")
    await _finished(finished_by_itself)
    await _finished(lead_job)
    assert jobs.kill_owned_by("sub1") == []
    assert [n.job_id for n in jobs.notices] == [lead_job.id]


@pytest.mark.asyncio
async def test_job_that_finishes_on_its_own_still_notifies_its_agent(tmp_path):
    jobs = JobManager()
    job = await _start(jobs, tmp_path, _python_command(tmp_path, "print('done')"), agent="sub1")
    await _finished(job)
    assert [n.job_id for n in jobs.drain("sub1")] == [job.id]


@pytest.mark.asyncio
async def test_failed_start_record_does_not_leave_the_process_running(tmp_path, monkeypatch):
    spawned = []
    real_spawn = bash.spawn

    async def recording_spawn(*args, **kwargs):
        proc, tree = await real_spawn(*args, **kwargs)
        spawned.append(proc)
        return proc, tree

    monkeypatch.setattr(bash, "spawn", recording_spawn)

    def unwritable_log(*args, **kwargs):
        raise OSError("disk full")

    jobs = JobManager()
    command = _python_command(tmp_path, "import time\ntime.sleep(60)")
    with pytest.raises(OSError):
        await _start(jobs, tmp_path, command, wal=unwritable_log)
    proc = spawned[0]
    await asyncio.wait_for(proc.wait(), 10)
    assert proc.returncode is not None
    assert jobs.jobs == {}
