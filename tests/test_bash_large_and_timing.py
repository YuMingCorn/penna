"""Unit 1：Bash 大量輸出不會卡住（輸出上限、進度回報、cmd 引號、背景工作），
以及單次工具呼叫的計時與 1m0s／1h0m0s 時間格式。"""

from __future__ import annotations

import asyncio
import io
import os
import re
import sys
import time
from dataclasses import replace
from pathlib import Path

import pytest
from hypothesis import HealthCheck, given, settings, strategies as st
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput
from rich.console import Console

import penna.tools.bash as bash_mod
import penna.tools.shell as shell_mod
from penna.cli.render import Renderer, card_text, fmt_s
from penna.cli.screen import FullScreen, fmt_elapsed
from penna.cli.tui_state import ToolCard
from penna.runtime import events as ev
from penna.runtime.executor import Forwarded
from penna.tools.base import ToolContext
from penna.tools.bash import JobManager, _bash
from penna.tools.shell import (
    CAPTURE_LIMIT,
    MAX_STREAM_BYTES,
    PROGRESS_INTERVAL_S,
    PROGRESS_STEP_BYTES,
    Shell,
    _HeadAndTail,
    collect,
    decode,
    spawn,
    spawn_tree,
)
from penna.utils.humanize import fmt_bytes, format_duration

from .helpers.cov_gaps_executor import _call, _drain, _make, _results_of, _tool
from .helpers.shell_terminate import alive

PROFILE = dict(deadline=None, derandomize=True, database=None,
               suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow])


def props(examples: int = 200):
    return settings(max_examples=examples, **PROFILE)


# ---------- 時間格式：活動列（fmt_elapsed）和卡片（fmt_s）共用 format_duration ----------

BOUNDARIES = [
    (-3.0, "0.0s"), (0, "0.0s"), (0.04, "0.0s"), (0.4, "0.4s"), (9.9, "9.9s"), (9.94, "9.9s"), (9.95, "10s"),
    (9.96, "10s"), (10, "10s"), (59, "59s"), (59.4, "59s"), (59.6, "1m0s"), (60, "1m0s"), (61, "1m1s"),
    (75, "1m15s"), (125, "2m5s"), (3599, "59m59s"), (3599.6, "1h0m0s"), (3600, "1h0m0s"), (3661, "1h1m1s"),
    (7325, "2h2m5s"),
]


@pytest.mark.parametrize(("sec", "shown"), BOUNDARIES)
def test_duration_boundaries_are_the_same_on_the_activity_row_and_on_cards(sec, shown):
    assert format_duration(sec) == shown
    assert fmt_elapsed(sec) == shown
    assert fmt_s(sec) == (shown if sec > 0 else "")


def test_the_activity_row_uses_the_shared_formatter_and_a_card_without_a_time_shows_nothing():
    assert fmt_elapsed is format_duration
    assert fmt_s(None) == fmt_s(0.0) == fmt_s(-1.0) == ""


DURATION = re.compile(r"\A(?:(\d+)h)?(?:(\d+)m)?(\d+(?:\.\d)?)s\Z")


def read_back(text: str) -> tuple[float, tuple[str | None, str | None, str]]:
    match = DURATION.match(text)
    assert match is not None, text
    hours, minutes, secs = match.groups()
    return int(hours or 0) * 3600 + int(minutes or 0) * 60 + float(secs), (hours, minutes, secs)


signed_seconds = st.floats(min_value=-100.0, max_value=1e7, allow_nan=False, allow_infinity=False)
plain_seconds = st.floats(min_value=0.0, max_value=1e7, allow_nan=False, allow_infinity=False)


@props(500)
@given(a=signed_seconds, b=signed_seconds)
def test_a_longer_time_never_reads_back_as_a_shorter_one(a, b):
    lo, hi = sorted((a, b))
    assert read_back(format_duration(lo))[0] <= read_back(format_duration(hi))[0]


@props(500)
@given(sec=plain_seconds)
def test_the_shown_time_reads_back_as_the_rounded_time_with_every_field_under_60(sec):
    text = format_duration(sec)
    back, (hours, minutes, secs) = read_back(text)
    if sec < 9.95:
        assert hours is None and minutes is None
        assert abs(back - sec) <= 0.05 + 1e-9
        return
    assert "." not in text and back == round(sec)
    assert int(secs) < 60 and (minutes is None or int(minutes) < 60)
    assert (hours is not None) == (back >= 3600)
    assert (minutes is not None) == (back >= 60)


@props(300)
@given(sec=st.one_of(st.none(), signed_seconds))
def test_a_card_shows_no_time_unless_it_is_positive_and_then_uses_the_shared_format(sec):
    assert fmt_s(sec) == (format_duration(sec) if sec is not None and sec > 0 else "")


# ---------- 位元組數：1024 進位，先四捨五入再決定單位 ----------

@pytest.mark.parametrize(("count", "shown"), [
    (-5, "0 B"), (0, "0 B"), (1, "1 B"), (1023, "1023 B"), (1024, "1.0 KB"), (1536, "1.5 KB"),
    (PROGRESS_STEP_BYTES, "256.0 KB"), (1024 * 1024 - 1, "1.0 MB"), (1024 * 1024, "1.0 MB"),
    (MAX_STREAM_BYTES, "15.3 MB"), (1024 ** 3, "1.0 GB"), (1024 ** 4, "1.0 TB"),
])
def test_byte_counts_step_by_1024_and_pick_the_unit_after_rounding(count, shown):
    assert fmt_bytes(count) == shown


UNIT_BYTES = {"B": 1, "KB": 1024, "MB": 1024 ** 2, "GB": 1024 ** 3, "TB": 1024 ** 4}


def bytes_back(text: str) -> float:
    number, unit = text.split(" ")
    return float(number) * UNIT_BYTES[unit]


@props(300)
@given(a=st.integers(-10, 1024 ** 5), b=st.integers(-10, 1024 ** 5))
def test_a_larger_byte_count_never_reads_back_as_a_smaller_one(a, b):
    lo, hi = sorted((a, b))
    assert bytes_back(fmt_bytes(lo)) <= bytes_back(fmt_bytes(hi))


# ---------- _HeadAndTail：留開頭與結尾，數清楚沒顯示的位元組，不切斷 UTF-8 字元 ----------

OMITTED = re.compile(rb"\A(.*)\n\n\.\.\. \[(\d+) bytes omitted\] \.\.\.\n\n(.*)\Z", re.S)
# 資料裡不放 "["，這樣結果裡唯一的 "[" 就是省略標記的那個
payloads = st.one_of(st.binary(max_size=200), st.text(max_size=80).map(lambda t: t.encode("utf-8"))).map(
    lambda data: data.replace(b"[", b"("))
cut_points = st.lists(st.integers(0, 320), max_size=8)


def fed(limit: int, data: bytes, cuts: list[int]) -> bytes:
    buf = _HeadAndTail(limit)
    start = 0
    for point in sorted({min(c, len(data)) for c in cuts}) + [len(data)]:
        buf.add(data[start:point])
        start = point
    return buf.value()


@props(500)
@given(data=payloads, limit=st.integers(1, 64), cuts=cut_points)
def test_head_and_tail_shows_a_prefix_and_a_suffix_and_counts_every_byte_left_out(data, limit, cuts):
    value = fed(limit, data, cuts)
    assert value == fed(limit, data, [])       # 怎麼分塊送進來，結果都一樣
    if len(data) <= limit:
        assert value == data
        return
    head_room = limit * 2 // 3
    tail_room = limit - head_room
    match = OMITTED.match(value)
    assert match is not None, value
    head, omitted, tail = match.group(1), int(match.group(2)), match.group(3)
    assert data.startswith(head) and data.endswith(tail)
    assert len(head) + omitted + len(tail) == len(data)
    assert head_room - 3 <= len(head) <= head_room     # 最多去掉結尾一個不完整字元的 3 個位元組
    assert tail_room - 3 <= len(tail) <= tail_room     # 最多去掉開頭 3 個接續位元組


@props(500)
@given(text=st.text(max_size=80), limit=st.integers(1, 64), cuts=cut_points)
def test_head_and_tail_never_cuts_a_utf8_character_in_half(text, limit, cuts):
    data = text.encode("utf-8")
    shown = fed(limit, data, cuts).decode("utf-8")      # 切到字元中間就會 UnicodeDecodeError
    if len(data) <= limit:
        assert shown == text


# ---------- collect：輸出上限與進度節流（假行程） ----------

class FedProcess:
    """stdout 已經餵好資料的假行程。returncode 是 None 表示還在跑：要等行程樹被結束才有結束碼。"""

    stdin = None
    stderr = None

    def __init__(self, data: bytes, returncode: int | None = 0) -> None:
        self.returncode = returncode
        self.stdout = asyncio.StreamReader(limit=len(data) + 1)
        self.stdout.feed_data(data)
        self.stdout.feed_eof()

    async def wait(self) -> int | None:
        return self.returncode


class FakeTree:
    """kill() 讓假行程結束，像真的行程樹被結束一樣。"""

    def __init__(self, proc: FedProcess) -> None:
        self.proc = proc
        self.kills = 0

    def kill(self) -> None:
        self.kills += 1
        if self.proc.returncode is None:
            self.proc.returncode = -9

    async def terminate(self, grace: float = 0.0) -> None:
        self.kill()


@pytest.mark.asyncio
async def test_the_cap_ends_a_process_that_would_never_exit_and_keeps_its_head_and_tail():
    data = b"H" * 10 + b"." * (MAX_STREAM_BYTES - 20) + b"T" * 10 + b"X" * 4_000_000
    proc = FedProcess(data, returncode=None)       # 沒人結束行程樹的話，它永遠不會結束
    tree = FakeTree(proc)
    async with asyncio.timeout(20):
        res = await collect(proc, tree, timeout=600)
    assert res.output_truncated and not res.timed_out
    assert res.total_bytes == MAX_STREAM_BYTES
    assert res.returncode == -9 and tree.kills >= 1
    assert res.stdout.startswith(b"H" * 10) and res.stdout.endswith(b"T" * 10)
    assert b"X" not in res.stdout and b"bytes omitted" in res.stdout
    assert len(res.stdout) < CAPTURE_LIMIT + 100


@pytest.mark.asyncio
@pytest.mark.parametrize(("size", "cap", "truncated"), [(1000, 1000, False), (1001, 1000, True), (5000, None, False)])
async def test_only_output_past_the_cap_counts_as_truncated(size, cap, truncated):
    proc = FedProcess(b"a" * size, returncode=None if truncated else 0)
    async with asyncio.timeout(10):
        res = await collect(proc, FakeTree(proc), timeout=30, max_bytes=cap)
    assert res.output_truncated is truncated
    assert res.total_bytes == (cap if truncated else size)
    assert res.stdout == b"a" * res.total_bytes


@pytest.mark.asyncio
async def test_progress_is_reported_once_per_step_and_not_more_often_than_the_interval(monkeypatch):
    monkeypatch.setattr(shell_mod, "PROGRESS_INTERVAL_S", 30.0)
    seen: list[int] = []
    proc = FedProcess(b"p" * 2_000_000)
    async with asyncio.timeout(10):
        res = await collect(proc, FakeTree(proc), timeout=30, on_progress=seen.append)
    assert res.total_bytes == 2_000_000 and not res.output_truncated
    assert len(seen) == 1 and PROGRESS_STEP_BYTES <= seen[0] < PROGRESS_STEP_BYTES + 65536

    small: list[int] = []
    proc = FedProcess(b"p" * (PROGRESS_STEP_BYTES - 1))
    async with asyncio.timeout(10):
        await collect(proc, FakeTree(proc), timeout=30, on_progress=small.append)
    assert small == []


# ---------- 真的子行程：不停輸出、慢慢輸出、逾時、cmd 引號、背景工作 ----------

FLOOD = "import sys\nchunk = b'y' * 65536\nwhile True:\n    sys.stdout.buffer.write(chunk)\n"
SLOW = ("import sys, time\n"
        "for _ in range(12):\n"
        "    sys.stdout.buffer.write(b'z' * 262144)\n"
        "    sys.stdout.buffer.flush()\n"
        "    time.sleep(0.2)\n")
SILENT = "import time\ntime.sleep(60)\n"
PARTIAL = "import time\nprint('partial line', flush=True)\ntime.sleep(60)\n"
HOLD_PIPE = ("import subprocess, sys\n"
             "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], stdout=sys.stdout)\n"
             "print(f'grandchild {p.pid}', flush=True)\n")


def pipes(cwd: Path, env: dict[str, str] | None = None) -> dict:
    return dict(cwd=str(cwd), stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
                stdin=asyncio.subprocess.DEVNULL, env=dict(os.environ) if env is None else env)


def run_python_instead_of_the_shell(monkeypatch, script: str) -> None:
    """Bash 工具改跑 Python 子行程：cmd／pwsh／bash 的引號規則不同，這樣測試在每個平台都一樣。"""
    async def python_spawn(command, cwd, *, env, **_):
        return await spawn_tree(sys.executable, "-c", script, **pipes(cwd, env))

    monkeypatch.setattr(bash_mod, "spawn", python_spawn)


@pytest.mark.asyncio
async def test_a_real_command_that_never_stops_printing_ends_at_the_cap_long_before_its_timeout(tmp_path):
    started = time.perf_counter()
    async with asyncio.timeout(60):
        proc, tree = await spawn_tree(sys.executable, "-c", FLOOD, **pipes(tmp_path))
        res = await collect(proc, tree, timeout=300)
    assert res.output_truncated and not res.timed_out
    assert res.total_bytes == MAX_STREAM_BYTES
    assert res.stdout.startswith(b"yyyy") and res.stdout.endswith(b"yyyy")
    assert b"bytes omitted" in res.stdout and len(res.stdout) < CAPTURE_LIMIT + 100
    assert time.perf_counter() - started < 30


def real_shell_reading(path: Path) -> tuple[Shell, str]:
    """用真的殼層讀檔：Windows 用 cmd 的 type（走 spawn_cmd_tree），其他平台用 /bin/sh 的 cat。"""
    if sys.platform == "win32":
        return Shell("cmd", os.environ.get("COMSPEC") or r"C:\Windows\System32\cmd.exe"), f'type "{path}"'
    return Shell("sh", "/bin/sh"), f"cat '{path}'"


@pytest.mark.asyncio
async def test_a_real_file_over_20_mb_read_through_the_shell_stops_at_the_cap_with_its_exact_head_and_tail(tmp_path):
    line = b"0123456789abcdef\n"
    big = tmp_path / "dir with spaces" / "big.log"
    big.parent.mkdir()
    data = b"FIRST LINE\n" + line * (21_000_000 // len(line)) + b"LAST LINE\n"
    big.write_bytes(data)
    shell, command = real_shell_reading(big)
    started = time.perf_counter()
    async with asyncio.timeout(60):
        proc, tree = await spawn(command, tmp_path, env=dict(os.environ), shell=shell)
        res = await collect(proc, tree, timeout=120)
    assert time.perf_counter() - started < 30
    assert res.output_truncated and not res.timed_out
    assert res.total_bytes == MAX_STREAM_BYTES
    match = OMITTED.match(res.stdout)
    assert match is not None, res.stdout[:200]
    head, omitted, tail = match.group(1), int(match.group(2)), match.group(3)
    read = data[:MAX_STREAM_BYTES]                  # 殼層在上限之前送出的就是檔案的前 MAX_STREAM_BYTES 個位元組
    assert head.startswith(b"FIRST LINE\n") and read.startswith(head) and read.endswith(tail)
    assert len(head) + omitted + len(tail) == MAX_STREAM_BYTES
    assert b"LAST LINE" not in res.stdout           # 到上限就停，沒有讀到檔尾


@pytest.mark.asyncio
async def test_bash_returns_the_head_and_tail_with_advice_when_the_output_is_cut(tmp_path, monkeypatch):
    run_python_instead_of_the_shell(monkeypatch, FLOOD)
    progress: list[tuple[str, float | None]] = []
    ctx = ToolContext(workdir=tmp_path, agent_name="lead", jobs=JobManager(),
                      on_progress=lambda message, percent: progress.append((message, percent)))
    started = time.perf_counter()
    async with asyncio.timeout(60):
        out = await _bash({"command": "yes", "timeout": 120}, ctx)
    assert time.perf_counter() - started < 30
    assert out.content.startswith(
        f"[Output truncated: the command printed more than {fmt_bytes(MAX_STREAM_BYTES)}, so it was stopped there.")
    for advice in ("head or tail", "rg with a pattern", "the Read tool with offset and limit"):
        assert advice in out.content
    assert "bytes omitted" in out.content and "yyyy" in out.content
    assert out.is_error is False and out.exit_code is None
    assert progress and all(message.startswith("已讀取 ") and percent is None for message, percent in progress)


@pytest.mark.asyncio
async def test_progress_from_a_slow_command_steps_by_at_least_256_kb_and_waits_the_interval(tmp_path):
    calls: list[tuple[float, int]] = []
    async with asyncio.timeout(60):
        proc, tree = await spawn_tree(sys.executable, "-c", SLOW, **pipes(tmp_path))
        res = await collect(proc, tree, timeout=60, on_progress=lambda n: calls.append((time.perf_counter(), n)))
    assert res.returncode == 0 and not res.output_truncated and res.total_bytes == 12 * 262144
    assert len(calls) >= 2 and calls[0][1] >= PROGRESS_STEP_BYTES
    for (t0, n0), (t1, n1) in zip(calls, calls[1:]):
        assert n1 - n0 >= PROGRESS_STEP_BYTES
        assert t1 - t0 >= PROGRESS_INTERVAL_S - 0.05


@pytest.mark.asyncio
async def test_bash_explains_a_timeout_that_printed_nothing(tmp_path, monkeypatch):
    run_python_instead_of_the_shell(monkeypatch, SILENT)
    ctx = ToolContext(workdir=tmp_path, agent_name="lead", jobs=JobManager())
    async with asyncio.timeout(30):
        out = await _bash({"command": "sleep 60", "timeout": 1}, ctx)
    assert out.is_error
    assert out.content.startswith("Error: command timed out after 1s and was killed.")
    assert "printed no output before the timeout" in out.content
    assert "run_in_background=true" in out.content


@pytest.mark.asyncio
async def test_bash_long_sleep_points_to_the_background_output_tool(tmp_path, monkeypatch):
    run_python_instead_of_the_shell(monkeypatch, PARTIAL)
    ctx = ToolContext(workdir=tmp_path, agent_name="lead", jobs=JobManager())
    async with asyncio.timeout(30):
        long = await _bash({"command": "sleep 45 && echo hi", "timeout": 1}, ctx)
        short = await _bash({"command": "sleep 5", "timeout": 1}, ctx)
    assert "`sleep 45` blocks this call" in long.content and "BashOutput(job_id=" in long.content
    assert "blocks this call" not in short.content


@pytest.mark.asyncio
async def test_bash_keeps_the_output_printed_before_a_timeout(tmp_path, monkeypatch):
    run_python_instead_of_the_shell(monkeypatch, PARTIAL)
    ctx = ToolContext(workdir=tmp_path, agent_name="lead", jobs=JobManager())
    async with asyncio.timeout(30):
        out = await _bash({"command": "slow", "timeout": 1}, ctx)
    assert out.is_error
    assert out.content.startswith("Error: command timed out after 1s and was killed. Output before the timeout:\n")
    assert "partial line" in out.content
    assert "run_in_background=true" in out.content and "BashOutput" in out.content   # every timeout carries the hint


@pytest.mark.skipif(sys.platform != "win32", reason="cmd.exe only exists on Windows")
@pytest.mark.asyncio
async def test_cmd_keeps_the_quotes_around_a_path_with_spaces(tmp_path):
    folder = tmp_path / "dir with spaces"
    folder.mkdir()
    (folder / "f.txt").write_bytes(b"hello from a spaced path\r\n")
    cmd = Shell("cmd", os.environ.get("COMSPEC") or r"C:\Windows\System32\cmd.exe")
    for command, expected in ((f'type "{folder / "f.txt"}"', "hello from a spaced path"),
                              (f'"{sys.executable}" -c "print(42)"', "42")):
        async with asyncio.timeout(30):
            proc, tree = await spawn(command, tmp_path, env=dict(os.environ), shell=cmd)
            res = await collect(proc, tree, timeout=20)
        assert (res.returncode, decode(res.stdout).strip()) == (0, expected), command


@pytest.mark.asyncio
async def test_a_background_job_ends_cleanly_when_a_grandchild_still_holds_its_output(tmp_path, monkeypatch):
    run_python_instead_of_the_shell(monkeypatch, HOLD_PIPE)
    manager = JobManager()
    try:
        job = await manager.start("hold the pipe", tmp_path, "lead", dict(os.environ))
        assert job.task is not None
        async with asyncio.timeout(20):
            await job.task
        assert job.done
        found = re.search(r"grandchild (\d+)", job.output)
        assert found is not None, job.output
        assert "were stopped" in job.output
        assert [n.job_id for n in manager.notices] == [job.id]
        pid = int(found.group(1))
        deadline = time.perf_counter() + 5
        while alive(pid) and time.perf_counter() < deadline:
            await asyncio.sleep(0.1)
        assert not alive(pid)
    finally:
        await manager.shutdown()


# ---------- 進度事件：ToolContext.report_progress 經 executor 變成 ToolProgress ----------

def test_report_progress_without_a_listener_does_nothing_and_with_one_passes_both_values(tmp_path):
    ToolContext(workdir=tmp_path, agent_name="lead", jobs=None).report_progress("ignored", 10.0)
    seen: list[tuple[str, float | None]] = []
    ctx = ToolContext(workdir=tmp_path, agent_name="lead", jobs=None,
                      on_progress=lambda message, percent: seen.append((message, percent)))
    ctx.report_progress("已讀取 1.0 MB")
    ctx.report_progress("一半", 50.0)
    assert seen == [("已讀取 1.0 MB", None), ("一半", 50.0)]


@pytest.mark.asyncio
async def test_report_progress_from_a_tool_arrives_as_tool_progress_before_the_result(tmp_path):
    async def run(args, ctx):
        ctx.report_progress("已讀取 256.0 KB")
        ctx.report_progress("一半", 50.0)
        return "done"

    executor = _make(tmp_path, _tool(run=run))
    async with asyncio.timeout(10):
        events = await _drain(executor, [_call(0)])
    forwarded = [e for e in events if isinstance(e, Forwarded) and isinstance(e.event, ev.ToolProgress)]
    assert [(f.event.tool_call_id, f.event.name, f.event.message, f.event.percent, f.event.agent)
            for f in forwarded] == [("c0", "Read", "已讀取 256.0 KB", None, "main"), ("c0", "Read", "一半", 50.0, "main")]
    result = _results_of(events)[0]
    assert result.content == "done"
    assert all(events.index(f) < events.index(result) for f in forwarded)


# ---------- 單次呼叫計時：活動列算正在跑的這個工具，卡片顯示自己花的時間 ----------

class FakeClock:
    def __init__(self, now: float) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


def activity_time(screen: FullScreen) -> str:
    text = "".join(t for _, t in screen._activity_fragments())
    found = re.findall(r"\(((?:\d+h)?(?:\d+m)?\d+(?:\.\d)?s)", text)
    assert len(found) == 1, text
    return found[0]


def head_line(console: Console, card: ToolCard) -> str:
    return card_text(console, card, False).plain.split("\n")[0]


def test_the_activity_row_times_the_running_call_not_the_whole_request():
    clock = FakeClock(100.0)
    console = Console(file=io.StringIO(), width=100)
    with create_pipe_input() as inp:
        screen = FullScreen(workdir=Path.cwd(), input=inp, output=DummyOutput(), clock=clock)
        screen.transcript.resize(100, 24)
        renderer = Renderer(console, ui_store=screen.ui.store, clock=clock)
        renderer.card_sink = lambda card_id, text: None
        renderer.begin_request()
        renderer.handle(ev.ToolCall(id="c1", name="Read", args={"file_path": "big.log"}))
        assert activity_time(screen) == "0.0s"
        clock.now = 105.2
        assert activity_time(screen) == "5.2s"
        renderer.handle(ev.ToolResult(tool_call_id="c1", name="Read", content="ok", duration_s=5.2))
        assert not screen.ui.store.get().tools
        assert activity_time(screen) == "5.2s"     # 沒有工具在跑：顯示整個請求的時間
        clock.now = 145.0
        assert activity_time(screen) == "45s"
        renderer.handle(ev.ToolCall(id="c2", name="Bash", args={"command": "sleep 9"}))
        assert activity_time(screen) == "0.0s"     # 這次呼叫自己的時間，不是請求已經跑了的 45s
        clock.now = 147.5
        assert activity_time(screen) == "2.5s"
        state = screen.ui.store.get()
    assert state.request_started == 100.0 and [t.started for t in state.tools] == [145.0]
    cards = {c.name: c for c in state.cards if isinstance(c, ToolCard)}
    assert cards["Read"].state == "success" and cards["Read"].duration_s == 5.2
    assert head_line(console, cards["Read"]).endswith(" (5.2s)")
    assert cards["Bash"].state == "running" and cards["Bash"].duration_s is None


def test_a_finished_card_shows_how_long_its_own_call_took():
    console = Console(file=io.StringIO(), width=100)
    running = ToolCard("tool1", "Bash", "lead", "make")
    done = replace(running, state="success", content="ok")
    assert head_line(console, replace(done, duration_s=5.2)).endswith(" (5.2s)")
    assert head_line(console, replace(done, duration_s=60.0)).endswith(" (1m0s)")
    assert head_line(console, replace(done, state="error", duration_s=3600.0)).endswith(" (1h0m0s)")
    assert head_line(console, replace(done, duration_s=0.0)) == head_line(console, done)
    assert head_line(console, replace(running, duration_s=5.0)) == head_line(console, running)
    canceled = replace(running, state="canceled")
    assert head_line(console, replace(canceled, duration_s=5.0)) == head_line(console, canceled)
