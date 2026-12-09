"""A slash command that waits on the model (/compact, /recap) is interrupted by Esc in the full-screen TUI,
the same way a prompt is: the prompt comes back, the conversation is unchanged, the next line runs."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from penna.cli import app as cli_app
from penna.runtime import events as ev

from .helpers.screen_launch import Launch, fake_agent, work  # noqa: F401  (work is a fixture)

ESC = "\x1b"
EXIT_KEYS = "\x04\x04"


class HangingModel:
    """Answers normal prompts; the request of the slash command (it carries HANGSLASH) sends Esc and then waits."""

    name = "local-qwen"
    base_url = "http://127.0.0.1:8080/v1"

    def __init__(self) -> None:
        self.run: Launch | SimpleNamespace | None = None
        self.before_hang = None            # an async function that sends Esc some other way than the TUI's pipe
        self.slash_calls = 0
        self.cancelled = False

    async def resolve_name(self):
        return "local-qwen"

    async def probe_context_window(self):
        return 64_000

    async def stream(self, messages, tools):
        if any("HANGSLASH" in str(m.get("content")) for m in messages):
            self.slash_calls += 1
            yield ev.TextDelta(text="partial ")
            if self.before_hang is not None:
                await self.before_hang()
            else:
                self.run.inp.send_text(ESC)
            try:
                await asyncio.wait_for(asyncio.Event().wait(), 5)       # only a cancel (or this timeout) ends the wait
            except asyncio.CancelledError:
                self.cancelled = True
                if self.before_hang is None:
                    self.run.inp.send_text("after\r" + EXIT_KEYS)
                raise
            except TimeoutError:
                if self.before_hang is None:
                    self.run.inp.send_text(EXIT_KEYS)
            return
        last = next(m for m in reversed(messages) if m.get("role") == "user")
        yield ev.TextDelta(text=f"reply to {last['content']}")
        yield ev.Usage(prompt_tokens=10, completion_tokens=5, total_tokens=15)


@pytest.mark.parametrize("command", ["/compact HANGSLASH", "/recap HANGSLASH"])
def test_esc_interrupts_a_slash_command_that_waits_on_the_model(work, monkeypatch, command):  # noqa: F811
    model = HangingModel()
    agent, cfg = fake_agent(work, model)
    monkeypatch.setattr(cli_app, "build", lambda args, console: (agent, cfg))
    run = model.run = Launch(monkeypatch, work, argv=["--tui"])
    run.go("hello\r" + command + "\r")

    assert model.slash_calls == 1, "the slash command never reached the model"
    assert model.cancelled, "Esc did not cancel the running slash command"
    assert run.code == 0
    assert "· 已中斷" in run.text
    assert "reply to after" in run.text, "the prompt after the interrupted command did not run"
    assert [m["content"] for m in agent.scope.session.messages if m["role"] == "user"] == ["hello", "after"]
    assert run.screen.ui.store.get().activity is None, "the activity line stayed after the interrupt"


# ---- without the full-screen TUI: the steering line under the output reads Esc while a slash command runs ----------

@pytest.mark.asyncio
async def test_esc_in_the_steering_line_interrupts_a_slash_command_and_an_instant_command_still_runs(work, monkeypatch):  # noqa: F811
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output import DummyOutput

    from penna.cli.input_layer import InputRouter

    from .helpers.steer_input import FakeTTY

    model = HangingModel()
    agent, cfg = fake_agent(work, model)
    monkeypatch.setattr(cli_app, "build", lambda args, console: (agent, cfg))
    monkeypatch.setattr(cli_app, "setup_windows_console", lambda: None)
    script = iter(["hello", "/compact HANGSLASH", "/help", "after"])
    seen: dict = {}

    with create_pipe_input() as pipe:
        class Router(InputRouter):
            def __init__(self, console, **kw):
                super().__init__(console, stdin=FakeTTY(), pt_input=pipe, pt_output=DummyOutput(), **kw)
                seen["router"] = self

            def start(self):
                self._started = True
                self._loop = asyncio.get_running_loop()

            async def next_prompt(self):
                try:
                    return next(script)
                except StopIteration:
                    raise EOFError from None

        model.run = SimpleNamespace(inp=pipe)            # the model sends Esc into the pipe once the steering line is live

        async def esc_when_live():
            for _ in range(500):                                  # 5 s at most: a slash command that never opens the line fails the test
                if seen["router"].steer_live:
                    break
                await asyncio.sleep(0.01)
            pipe.send_text(ESC)

        model.before_hang = esc_when_live
        monkeypatch.setattr(cli_app, "InputRouter", Router)
        rc = await asyncio.wait_for(cli_app.amain(["--workdir", str(work), "--trust"]), 30)

    assert rc == 0
    assert model.slash_calls == 1 and model.cancelled, "Esc in the steering line did not cancel the slash command"
    assert [m["content"] for m in agent.scope.session.messages if m["role"] == "user"] == ["hello", "after"]


@pytest.mark.asyncio
async def test_a_picker_opened_by_a_slash_command_inside_the_steering_scope_takes_the_first_key(work, monkeypatch):  # noqa: F811
    """/mode without an argument asks with a picker. It runs inside router.steering() now, like a permission prompt
    during a request: the typing line steps aside (suspended) and the picker gets the key that is pressed after the guard."""
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output import DummyOutput

    from penna.cli.input_layer import InputRouter

    from .helpers.steer_input import FakeTTY, NeverSession

    agent, cfg = fake_agent(work)
    monkeypatch.setattr(cli_app, "build", lambda args, console: (agent, cfg))
    monkeypatch.setattr(cli_app, "setup_windows_console", lambda: None)
    script = iter(["/mode", "/exit"])
    seen: dict = {}

    with create_pipe_input() as pipe:
        class Router(InputRouter):
            def __init__(self, console, **kw):
                super().__init__(console, stdin=FakeTTY(), pt_input=pipe, pt_output=DummyOutput(), **kw)
                seen["router"] = self
                self._tty_session = NeverSession()                # the main prompt is never read here: next_prompt is scripted
                self._steer.guard_s = 0.2

            def start(self):
                self._started = True
                self._loop = asyncio.get_running_loop()

            async def next_prompt(self):
                try:
                    return next(script)
                except StopIteration:
                    raise EOFError from None

        async def answer_the_picker():
            while "router" not in seen:                           # run_session builds the router after startup
                await asyncio.sleep(0.01)
            router = seen["router"]
            for _ in range(500):
                if router._active_guard is not None:             # the picker is open and the typing line stepped aside
                    break
                await asyncio.sleep(0.01)
            await asyncio.sleep(0.4)                              # longer than the guard: this key is a real answer
            pipe.send_text("2\r")

        monkeypatch.setattr(cli_app, "InputRouter", Router)
        asker = asyncio.create_task(answer_the_picker())
        try:
            rc = await asyncio.wait_for(cli_app.amain(["--workdir", str(work), "--trust"]), 15)
        finally:
            if not asker.done():
                asker.cancel()
            pipe.send_text("\x03")                               # frees a picker thread that is still waiting, so the process can exit

    assert rc == 0
    assert agent.config.mode == "acceptEdits"        # the second entry of the picker (MODES[1])
