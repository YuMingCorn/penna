"""Deterministic tests for Round 4 Slice 3 (`penna.cli.steering`) typing, proxy, perf, and lifecycle."""

from __future__ import annotations

import asyncio
import io
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

import pytest
from prompt_toolkit import PromptSession
from prompt_toolkit.document import Document
from prompt_toolkit.input import Input
from prompt_toolkit.input.defaults import create_pipe_input
from prompt_toolkit.input.typeahead import store_typeahead
from prompt_toolkit.key_binding import KeyPress
from prompt_toolkit.keys import Keys
from prompt_toolkit.output import DummyOutput, Output
from rich.console import Console
from rich.text import Text

from penna.cli.steering import (
    _INTERRUPT,
    _YIELD_KEEP_DRAFT,
    HINT,
    AboveInputWriter,
    InputGuard,
    SteerInput,
)


class _MinimalStream:
    """Minimal _WritableStream without optional TextIO attributes."""

    def __init__(self) -> None:
        self.written: list[str] = []

    def write(self, data: str, /) -> int:
        self.written.append(data)
        return len(data)


class _RichProxyStream:
    """Full stream double exposing standard TextIO proxy attributes."""

    def __init__(self) -> None:
        self.written: list[str] = []
        self.encoding = "cp950"
        self.errors = "replace"
        self.name = "<fake-tty>"
        self.closed = False
        self.buffer = io.BytesIO()

    def write(self, data: str, /) -> int:
        self.written.append(data)
        return len(data)

    def isatty(self) -> bool:
        return True

    def fileno(self) -> int:
        return 7


class _FakeQueue:
    def __init__(self, size: int = 0) -> None:
        self._size = size

    def qsize(self) -> int:
        return self._size


@dataclass
class _FakeRouter:
    """Minimal router satisfying `_SteerRouterProto` without mocks."""

    console: Console | None = None
    workdir: Path = field(default_factory=Path.cwd)
    read_denied: Callable[[], Callable[[Path], bool] | None] | None = None
    is_interactive_tty: bool = True
    screen: object | None = None
    eof: bool = False
    prompts: _FakeQueue = field(default_factory=_FakeQueue)
    prompt_lock: asyncio.Lock | None = None
    on_interrupt: Callable[[], object] | None = None
    on_cycle_mode: Callable[[], str] | None = None
    on_notice: Callable[[str], None] | None = None
    on_status_flush: Callable[[], None] | None = None
    _started: bool = True
    _loop: asyncio.AbstractEventLoop | None = None
    _pt_input: Input | None = None
    _pt_output: Output | None = None
    _commands: list[tuple[str, str]] = field(default_factory=list)
    delivered: list[str | None] = field(default_factory=list)

    def _deliver(self, line: str | None) -> None:
        self.delivered.append(line)


def _configure_prompt_async(
    monkeypatch: pytest.MonkeyPatch,
    session: PromptSession[str],
    *,
    result: str | None = None,
    error: BaseException | None = None,
    end_doc: Document | None = None,
) -> None:
    async def _fake_prompt_async(
        message: object = None,
        *,
        default: str | Document = "",
        pre_run: Callable[[], None] | None = None,
        handle_sigint: bool = True,
        set_exception_handler: bool = True,
    ) -> str:
        if end_doc is not None:
            session.default_buffer.document = end_doc
        elif isinstance(default, Document):
            session.default_buffer.document = default
        if pre_run is not None:
            pre_run()
        if error is not None:
            raise error
        return result or ""

    monkeypatch.setattr(session, "prompt_async", _fake_prompt_async)


# ---------------------------------------------------------------------------
# AboveInputWriter: chunk buffering, flush, close, and O(N) behavior
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_above_input_writer_buffers_partial_chunks_until_newline_or_close() -> None:
    loop = asyncio.get_running_loop()
    emitted: list[str] = []
    real = _MinimalStream()
    writer = AboveInputWriter(loop, emitted.append, real, gap_s=0.0)

    assert writer.write("") == 0
    assert writer.write("hel") == 3
    assert writer.write("lo ") == 3
    writer.flush()  # Half-line must NOT be flushed into prompt area
    await writer.drain()
    assert emitted == []

    assert writer.write("world\nnext-line\ntail") == len("world\nnext-line\ntail")
    await writer.drain()
    assert emitted == ["hello world\nnext-line\n"]

    await writer.close()
    assert emitted == ["hello world\nnext-line\n", "tail"]

    # Post-close writes go directly to underlying stream.
    assert writer.write("after-close") == len("after-close")
    assert real.written == ["after-close"]


@pytest.mark.asyncio
async def test_above_input_writer_handles_many_small_partial_chunks_without_quadratic_copy() -> None:
    loop = asyncio.get_running_loop()
    emitted: list[str] = []
    writer = AboveInputWriter(loop, emitted.append, _MinimalStream(), gap_s=0.0)

    count = 10_000
    for _ in range(count):
        writer.write("a")
    assert emitted == []

    writer.write("\n")
    await writer.drain()
    assert emitted == ["a" * count + "\n"]

    await writer.close()


@pytest.mark.asyncio
async def test_above_input_writer_writelines_and_closed_loop_fallback() -> None:
    loop = asyncio.get_running_loop()
    emitted: list[str] = []
    writer = AboveInputWriter(loop, emitted.append, _MinimalStream(), gap_s=0.0)

    writer.writelines(["one", "-two\n", "three"])
    await writer.drain()
    assert emitted == ["one-two\n"]
    await writer.close()
    assert emitted == ["one-two\n", "three"]

    # Closed event loop triggers synchronous fallback on RuntimeError.
    closed_loop = asyncio.new_event_loop()
    closed_loop.close()
    sync_emitted: list[str] = []
    sync_writer = AboveInputWriter(closed_loop, sync_emitted.append, _MinimalStream(), gap_s=0.0)
    sync_writer.write("fallback\n")
    assert sync_emitted == ["fallback\n"]


# ---------------------------------------------------------------------------
# AboveInputWriter: explicit stream proxy properties (no __getattr__)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_above_input_writer_explicit_stream_proxy_properties() -> None:
    loop = asyncio.get_running_loop()
    rich_real = _RichProxyStream()
    writer = AboveInputWriter(loop, lambda _t: None, rich_real, gap_s=0.0)

    assert writer.encoding == "cp950"
    assert writer.errors == "replace"
    assert writer.name == "<fake-tty>"
    assert writer.closed is False
    assert writer.isatty() is True
    assert writer.fileno() == 7
    assert writer.buffer is rich_real.buffer
    assert writer.writable() is True
    assert writer.readable() is False
    assert writer.seekable() is False

    # No dynamic __getattr__ fallback for arbitrary attributes.
    assert not hasattr(writer, "arbitrary_unknown_attr")

    await writer.close()
    assert writer.closed is True


@pytest.mark.asyncio
async def test_above_input_writer_proxy_fallbacks_on_minimal_stream() -> None:
    loop = asyncio.get_running_loop()
    minimal = _MinimalStream()
    writer = AboveInputWriter(loop, lambda _t: None, minimal, gap_s=0.0)

    assert writer.encoding == "utf-8"
    assert writer.errors is None
    assert writer.name == ""
    assert writer.closed is False
    assert writer.isatty() is False
    assert writer.writable() is True
    assert writer.readable() is False
    assert writer.seekable() is False

    with pytest.raises(io.UnsupportedOperation):
        writer.fileno()
    with pytest.raises(AttributeError):
        _ = writer.buffer

    await writer.close()
    assert writer.closed is True


@pytest.mark.asyncio
async def test_above_input_writer_emit_narrow_exception_handling(monkeypatch: pytest.MonkeyPatch) -> None:
    loop = asyncio.get_running_loop()
    emitted: list[str] = []
    writer = AboveInputWriter(loop, emitted.append, _MinimalStream(), gap_s=0.0)

    class _RunningApp:
        is_running = True

        def __init__(self, app_loop: asyncio.AbstractEventLoop) -> None:
            self.loop = app_loop

    import prompt_toolkit.application as pt_app

    monkeypatch.setattr(pt_app, "get_app_or_none", lambda: _RunningApp(loop))

    # 1. RuntimeError before write_it runs -> fallback emits once.
    async def _fail_before(fn: Callable[[], None], *, in_executor: bool = False) -> None:
        raise RuntimeError("terminal closing")

    monkeypatch.setattr(pt_app, "run_in_terminal", _fail_before)
    await writer._emit("before\n")
    assert emitted == ["before\n"]

    # 2. OSError AFTER write_it ran -> must NOT double-emit.
    async def _fail_after(fn: Callable[[], None], *, in_executor: bool = False) -> None:
        fn()
        raise OSError("flush broken pipe")

    monkeypatch.setattr(pt_app, "run_in_terminal", _fail_after)
    await writer._emit("after\n")
    assert emitted == ["before\n", "after\n"]

    # 3. Unrelated exception (KeyError) is NOT swallowed.
    async def _fail_unexpected(fn: Callable[[], None], *, in_executor: bool = False) -> None:
        raise KeyError("unexpected")

    monkeypatch.setattr(pt_app, "run_in_terminal", _fail_unexpected)
    with pytest.raises(KeyError):
        await writer._emit("boom\n")


# ---------------------------------------------------------------------------
# SteerInput._read_one typed results & narrow exception paths
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_read_one_typed_variants_and_narrow_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    router = _FakeRouter()
    steer = SteerInput(router)
    steer._idle = asyncio.Event()

    with create_pipe_input() as pipe_in:
        session: PromptSession[str] = PromptSession(input=pipe_in, output=DummyOutput())
        steer._session = session

        # Normal line clears draft and returns ("line", text).
        steer.set_carry("old")
        _configure_prompt_async(
            monkeypatch, session, result="hello steer", end_doc=Document("hello steer")
        )
        assert await steer._read_one() == ("line", "hello steer")
        assert steer.draft_text == ""

        # EOFError returns ("eof", None).
        _configure_prompt_async(monkeypatch, session, error=EOFError())
        assert await steer._read_one() == ("eof", None)

        # _INTERRUPT returns ("interrupt", None) and preserves draft.
        _configure_prompt_async(
            monkeypatch, session, result=_INTERRUPT, end_doc=Document("keep me", 4)
        )
        assert await steer._read_one() == ("interrupt", None)
        assert steer.draft_text == "keep me"

        # Narrow runtime/IO/value errors return ("error", exc).
        for exc in (OSError("io"), RuntimeError("rt"), ValueError("val")):
            _configure_prompt_async(monkeypatch, session, error=exc)
            kind, payload = await steer._read_one()
            assert kind == "error"
            assert payload is exc

        # Unexpected exception types (e.g. TypeError) propagate rather than getting swallowed.
        _configure_prompt_async(monkeypatch, session, error=TypeError("bug"))
        with pytest.raises(TypeError, match="bug"):
            await steer._read_one()


@pytest.mark.asyncio
async def test_read_one_yield_folds_printable_typeahead_only(monkeypatch: pytest.MonkeyPatch) -> None:
    router = _FakeRouter()
    steer = SteerInput(router)
    steer._idle = asyncio.Event()

    with create_pipe_input() as pipe_in:
        store_typeahead(
            pipe_in,
            [KeyPress("x", "x"), KeyPress(Keys.ControlM, "\r"), KeyPress(Keys.Escape, "\x1b"), KeyPress("y", "y")],
        )
        session: PromptSession[str] = PromptSession(input=pipe_in, output=DummyOutput())
        _configure_prompt_async(
            monkeypatch, session, result=_YIELD_KEEP_DRAFT, end_doc=Document("abc", 3)
        )
        steer._session = session
        res = await steer._read_one()
        assert res == ("yield", None)
        assert steer.draft_text == "abcxy"


@pytest.mark.asyncio
async def test_fold_typeahead_ignores_narrow_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    import prompt_toolkit.input.typeahead as ta

    router = _FakeRouter()
    steer = SteerInput(router)
    steer.set_carry("base")

    with create_pipe_input() as pipe_in:
        session: PromptSession[str] = PromptSession(input=pipe_in, output=DummyOutput())
        for err in (AttributeError("missing"), OSError("closed"), RuntimeError("dead")):
            def _raise(_inp: object, exc: Exception = err) -> list[KeyPress]:
                raise exc

            monkeypatch.setattr(ta, "get_typeahead", _raise)
            steer._fold_typeahead(session)
            assert steer.draft_text == "base"


# ---------------------------------------------------------------------------
# InputGuard, draft restoration, toolbar, and SteerInput lifecycle
# ---------------------------------------------------------------------------


def test_input_guard_deterministic_clock() -> None:
    now = [10.0]
    guard = InputGuard(guard_s=0.5, clock=lambda: now[0])

    # Inside window: swallowed printable char, non-printable ignored.
    now[0] = 10.2
    assert guard.accept("a") is False
    assert guard.accept("\x1b") is False
    assert guard.swallowed == ["a"]

    # Still within 0.5s of last swallowed input (10.2 + 0.5 = 10.7).
    now[0] = 10.6
    assert guard.accept("b") is False
    assert guard.swallowed == ["a", "b"]

    # After 0.5s quiet period -> accepted.
    now[0] = 11.2
    assert guard.accept("c") is True
    assert guard.swallowed == ["a", "b"]

    # Re-arming resets quiet window.
    guard.arm()
    now[0] = 11.3
    assert guard.accept("d") is False
    assert guard.swallowed == ["a", "b", "d"]


def test_restore_draft_or_notice_and_toolbar_without_console() -> None:
    notices: list[str] = []
    router = _FakeRouter(console=None, on_notice=notices.append)
    steer = SteerInput(router)

    # Empty draft gets last drained item restored and plural notice emitted.
    steer.restore_draft_or_notice(["first", "second"])
    assert steer.take_carry() == "second"
    assert len(notices) == 1
    assert "2" in notices[0]

    # Non-empty draft is preserved while still emitting notice.
    steer.set_carry("my draft")
    steer.restore_draft_or_notice(["dropped"])
    assert steer.draft_text == "my draft"
    assert len(notices) == 2

    # Toolbar works with console=None and with Rich Text status bar.
    assert steer._toolbar() == [("fg:#888888", HINT)]
    steer.active = True
    assert steer.take_status(Text("running 1/2", style="cyan")) is True
    tuples = steer._toolbar()
    rendered = "".join(text for _style, text in tuples)
    assert "running 1/2" in rendered
    assert HINT in rendered


@pytest.mark.asyncio
async def test_scope_handles_narrow_init_errors_without_modifying_stdio(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    notices: list[str] = []
    router = _FakeRouter(
        console=Console(file=io.StringIO(), force_terminal=False),
        _loop=asyncio.get_running_loop(),
        _pt_output=DummyOutput(),
        on_notice=notices.append,
    )
    steer = SteerInput(router)

    def _boom() -> PromptSession[str]:
        raise OSError("no tty available")

    monkeypatch.setattr(steer, "_build_session", _boom)
    orig_out, orig_err = sys.stdout, sys.stderr
    entered = False
    async with steer.scope():
        entered = True
        assert steer.active is False
        assert sys.stdout is orig_out
        assert sys.stderr is orig_err
    assert entered is True
    assert notices and "no tty available" in notices[0]


@pytest.mark.asyncio
async def test_scope_lifecycle_restores_stdio_and_handles_status_and_leftover(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    notices: list[str] = []
    flushed = [0]
    interrupted = [0]
    console = Console(file=io.StringIO(), force_terminal=False)
    queue = _FakeQueue(size=2)
    router = _FakeRouter(
        console=console,
        prompts=queue,
        _loop=asyncio.get_running_loop(),
        _pt_output=DummyOutput(),
        on_notice=notices.append,
        on_status_flush=lambda: flushed.__setitem__(0, flushed[0] + 1),
        on_interrupt=lambda: interrupted.__setitem__(0, interrupted[0] + 1),
    )
    steer = SteerInput(router, gap_s=0.0)
    emitted: list[str] = []
    steer.direct = emitted.append

    done = asyncio.Event()
    steps = iter(
        [
            ("line", "check status"),
            ("interrupt", None),
            ("eof", None),
        ]
    )

    async def _fake_read_one() -> tuple[str, object]:
        item = next(steps)
        if item[0] == "eof":
            done.set()
        return item

    with create_pipe_input() as pipe_in:
        session: PromptSession[str] = PromptSession(input=pipe_in, output=DummyOutput())
        monkeypatch.setattr(steer, "_build_session", lambda: session)
        monkeypatch.setattr(steer, "_read_one", _fake_read_one)

        orig_out, orig_err = sys.stdout, sys.stderr
        async with steer.scope():
            assert steer.active is True
            assert isinstance(sys.stdout, AboveInputWriter)
            assert sys.stderr is sys.stdout
            assert steer.take_status(Text("active")) is True
            sys.stdout.write("stdout-line\n")
            await asyncio.wait_for(done.wait(), timeout=2.0)

    assert steer.active is False
    assert sys.stdout is orig_out
    assert sys.stderr is orig_err
    assert "stdout-line\n" in "".join(emitted)
    assert router.delivered == ["check status", None]
    assert interrupted[0] == 1
    assert flushed[0] == 1


@pytest.mark.asyncio
async def test_scope_leftover_notice_and_mark_interrupted_suppression(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    notices: list[str] = []
    router = _FakeRouter(
        console=Console(file=io.StringIO(), force_terminal=False),
        prompts=_FakeQueue(size=3),
        _loop=asyncio.get_running_loop(),
        _pt_output=DummyOutput(),
        on_notice=notices.append,
    )
    steer = SteerInput(router, gap_s=0.0)
    steer.direct = lambda _t: None

    async def _error_read() -> tuple[str, Exception]:
        return "error", RuntimeError("stream closed")

    with create_pipe_input() as pipe_in:
        session: PromptSession[str] = PromptSession(input=pipe_in, output=DummyOutput())
        monkeypatch.setattr(steer, "_build_session", lambda: session)
        monkeypatch.setattr(steer, "_read_one", _error_read)

        # Without mark_interrupted -> leftover notice IS emitted.
        async with steer.scope():
            await asyncio.sleep(0)
        assert any("3" in n for n in notices)

        # With mark_interrupted -> leftover notice is suppressed.
        notices.clear()
        async with steer.scope():
            steer.mark_interrupted()
            await asyncio.sleep(0)
        assert not any("3" in n for n in notices)


@pytest.mark.asyncio
async def test_suspended_restores_swallowed_keys_into_existing_draft() -> None:
    now = [1.0]
    router = _FakeRouter()
    steer = SteerInput(router, guard_s=1.0, clock=lambda: now[0])
    steer.active = True
    steer._idle = asyncio.Event()
    steer._idle.set()
    steer.set_carry("hello ")

    async with steer.suspended() as guard:
        assert guard is not None
        now[0] = 1.2
        assert guard.accept("w") is False
        assert guard.accept("!") is False

    assert steer.draft_text == "hello w!"
    assert steer._owners == 0
