"""test_cli_interrupt.py 的子行程：跑真正的 cli.app.main()（含 asyncio.run），在受控的時間點送 SIGINT。

用法：python sigint_child.py <情境> <工作目錄>

為什麼要子行程：pytest 自己的行程裡沒有 asyncio 的 SIGINT 處理器，raise_signal 會直接中止 pytest。
子行程只換掉 build（假模型、假 session）、setup_windows_console、InputRouter、Team、session_start / session_end
的外殼；其餘全是真的程式碼。SIGINT 一律由事件觸發（模型串流走到某處、工具開始執行、輸入層被問到下一行），
不靠 sleep 或計時器。觀察結果以一行 `@@RESULT@@{json}` 印在 stdout 最後。
"""

from __future__ import annotations

import asyncio
import importlib.machinery
import json
import queue
import signal
import sys
import traceback
import types
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from agent_harness.cli import app as cli_app  # noqa: E402
from agent_harness.cli.input_layer import InputRouter  # noqa: E402
from agent_harness.context.config import Config  # noqa: E402
from agent_harness.context.project import ProjectContext  # noqa: E402
from agent_harness.context.session import Session  # noqa: E402
from agent_harness.permission.engine import PermissionEngine  # noqa: E402
from agent_harness.runtime import events as ev  # noqa: E402
from agent_harness.runtime.loop import AgentContext  # noqa: E402
from agent_harness.task.team import Team  # noqa: E402
from agent_harness.tools.base import Tool, obj  # noqa: E402

SAFETY = 8.0   # 修復若失效，卡住的地方最多等這麼久就放行，讓測試失敗而不是掛住

SCENARIOS: dict[str, dict] = {
    # A：同一次啟動連續三個請求各被中斷一次，第四個請求完成，之後正常結束
    "three_interrupts": {"lines": ["HANG one", "HANG two", "HANG three", "QUICK four"], "team": True},
    # A + 工具：第二個中斷落在工具呼叫中（HANG、TOOL、HANG、QUICK）
    "interrupt_in_tool": {"lines": ["HANG one", "TOOL two", "HANG three", "QUICK four"], "team": True},
    # 守門：第一個中斷就落在工具呼叫中
    "tool_first": {"lines": ["TOOL one", "QUICK two"], "team": True},
    # 同一個請求連送兩次 SIGINT
    "double_sigint": {"lines": ["HANG2 one", "QUICK two"], "team": True},
    # 閒置時按 Ctrl-C（fallback 輸入路徑）
    "idle_sigint": {"lines": ["QUICK one", "<IDLE_SIGINT>"], "team": True},
    "idle_double_sigint": {"lines": ["QUICK one", "<IDLE_SIGINT2>"], "team": True},
    # B：-p 模式
    "p_interrupted": {"argv": ["-p", "HANG one"]},
    "p_model_raises": {"argv": ["-p", "FAIL one"]},
    "p_escape": {"argv": ["-p", "KABOOM one"]},
    "p_startup_raises": {"argv": ["-p", "QUICK one"], "session_start": "raise"},
    # B：啟動階段
    "startup_raises": {"lines": ["QUICK one"], "startup": "raise", "team": True},
    "startup_interrupted": {"lines": ["QUICK one"], "startup": "sigint", "team": True},
    # C：prompt_toolkit 路徑（假的 prompt_toolkit 模組）：團隊信件叫醒 lead 時，閒置的主提示先被關掉，lead 才處理信件
    "ptk_mail_wake": {"ptk": True, "team": True, "mail": True, "after_mail": ["QUICK four", "/exit"]},
    # 收尾步驟自己丟例外：後面的步驟仍要跑完
    "team_shutdown_raises": {"lines": ["QUICK one"], "team": True, "cleanup_raise": "team_shutdown"},
    "session_end_raises": {"lines": ["QUICK one"], "team": True, "cleanup_raise": "session_end"},
    # C 的守門：prompt_toolkit 路徑閒置時按 Ctrl-C，什麼都不發生
    "ptk_idle_key_event": {"ptk": True, "preload": ["<KI>", "QUICK one", "/exit"]},
}

SCEN: dict = {}
OBS: dict = {"order": [], "requests": [], "bg": {}}
BG: dict = {"task": None, "count": 0, "cancelled": False}
STATE: dict = {"loop": None, "ctx": None, "session": None}
PTK_Q: "queue.Queue[str]" = queue.Queue()
PTK_OPEN = {"n": 0}   # 假的主提示現在開著幾個


def fire(n: int = 1) -> None:
    for _ in range(n):
        signal.raise_signal(signal.SIGINT)


async def hang() -> None:
    try:
        await asyncio.wait_for(asyncio.Event().wait(), SAFETY)
    except asyncio.TimeoutError:
        pass


async def heartbeat() -> None:
    try:
        while True:
            BG["count"] += 1
            await asyncio.sleep(0.005)
    except asyncio.CancelledError:
        BG["cancelled"] = True
        raise


def bg_state() -> dict:
    task = BG["task"]
    return {"alive": task is not None and not task.done(), "cancelled": BG["cancelled"], "count": BG["count"]}


def last_user_text(messages: list[dict]) -> str:
    for m in reversed(messages):
        if m.get("role") == "user":
            c = m.get("content")
            return c if isinstance(c, str) else " ".join(str(p.get("text", "")) for p in c or [])
    return ""


class ScriptedModel:
    name = "scripted"
    base_url = "http://127.0.0.1:1/v1"

    async def resolve_name(self):
        mode = SCEN.get("startup")
        if mode == "raise":
            raise RuntimeError("startup exploded")
        if mode == "sigint":
            fire(1)
            await hang()
        return "scripted"

    async def probe_context_window(self):
        return 64_000

    async def stream(self, messages, tools):
        text = last_user_text(messages)
        if messages[-1].get("role") == "tool":
            yield ev.TextDelta(text="tool-done")
            yield ev.Usage(prompt_tokens=10, completion_tokens=5, total_tokens=15)
            return
        if BG["task"] is None:
            BG["task"] = asyncio.get_running_loop().create_task(heartbeat())
        OBS["requests"].append({"prompt": text[:24], "bg": bg_state()})
        if text.startswith("FAIL"):
            raise RuntimeError("model exploded")
        if text.startswith("TOOL"):
            yield ev.ToolCallStart(index=0, id=f"call_{len(OBS['requests'])}", name="Slow")
            yield ev.ToolCallArgsDelta(index=0, text="{}")
            yield ev.Usage(prompt_tokens=10, completion_tokens=5, total_tokens=15)
            return
        if "Mail from teammates" in text:
            # 信件叫醒 lead：這時閒置的主提示必須已經關掉（不然它和請求執行中的輸入框會搶鍵盤）
            OBS["idle_prompt_open_during_mail_turn"] = PTK_OPEN["n"] > 0
            for item in SCEN.get("after_mail", []):
                PTK_Q.put(item)
            yield ev.TextDelta(text="MAIL-OK")
            yield ev.Usage(prompt_tokens=10, completion_tokens=5, total_tokens=15)
            return
        if text.startswith("HANG"):
            yield ev.TextDelta(text="partial ")
            fire(2 if text.startswith("HANG2") else 1)
            await hang()
            yield ev.TextDelta(text="FINISHED-NORMALLY")
            return
        yield ev.TextDelta(text="KABOOM" if text.startswith("KABOOM") else f"{text.split()[0]}-OK")
        yield ev.Usage(prompt_tokens=10, completion_tokens=5, total_tokens=15)


async def slow_run(args: dict, tctx) -> str:
    OBS["tool_started"] = True
    fire(1)
    await hang()
    return "slow-done"


def mark(name: str) -> None:
    OBS["order"].append(name)
    (Path(SCEN["workdir"]) / "markers").mkdir(exist_ok=True)
    (Path(SCEN["workdir"]) / "markers" / name).write_text("done", encoding="utf-8")


def build(args, console):
    workdir = Path(SCEN["workdir"])
    cfg = Config.from_env()
    cfg.workdir = workdir
    cfg.team = bool(SCEN.get("team"))
    cfg.browser = False
    cfg.context_tokens = 128_000
    ctx = AgentContext(workdir=workdir, model=ScriptedModel(),
                       permissions=PermissionEngine(workdir, mode="bypassPermissions"))
    ctx.use_project(ProjectContext.load(workdir))
    ctx.tools.add(Tool("Slow", "slow tool", obj({}), slow_run, kind="other"))
    ctx.hooks.add("SessionEnd", lambda payload: None, name="session-end-probe")
    original_aclose = ctx.aclose

    async def aclose() -> None:
        await original_aclose()
        mark("aclose")

    ctx.aclose = aclose
    session = Session.create(workdir)
    STATE["ctx"], STATE["session"] = ctx, session
    OBS["session_path"] = str(session.path)
    return ctx, session, cfg


class MarkTeam(Team):
    async def shutdown(self) -> None:
        await super().shutdown()
        if SCEN.get("cleanup_raise") == "team_shutdown":
            raise RuntimeError("team shutdown exploded")
        mark("team_shutdown")


class ScriptedRouter(InputRouter):
    """fallback 輸入路徑：照腳本給下一行。"""

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self._script = iter(SCEN.get("lines", []))

    def start(self) -> None:
        self._started = True

    async def next_prompt(self) -> str:
        try:
            item = next(self._script)
        except StopIteration:
            raise EOFError from None
        if item in ("<IDLE_SIGINT>", "<IDLE_SIGINT2>"):
            fire(2 if item.endswith("2>") else 1)
            await hang()
            raise EOFError
        return item


def install_fake_prompt_toolkit() -> None:
    """只提供 input_layer 會用到的三個名稱。PromptSession.prompt 在 executor 執行緒裡阻塞，等腳本給下一項。"""

    class Future:
        def __init__(self):
            self.finished = False

        def done(self):
            return self.finished

    class App:
        """InputRouter.close_idle_prompt 用到的部分：is_running、loop、future 與 exit（在 loop 上呼叫）。"""

        def __init__(self):
            self.is_running, self.loop, self.future = False, None, None

        def exit(self, result=None, exception=None):
            PTK_Q.put(exception if exception is not None else result)

    class PromptSession:
        def __init__(self, **kw):
            self.calls = 0
            self.app = App()
            self.default_buffer = types.SimpleNamespace(text="")

        def prompt(self, text="", **kw):
            self.calls += 1
            self.app.loop, self.app.future, self.app.is_running = STATE["loop"], Future(), True
            PTK_OPEN["n"] += 1
            try:
                if self.calls == 1 and SCEN.get("mail"):
                    # 輸入層第一次在提示上等待：此時 lead 收到一封信（事件觸發，不靠計時器）
                    STATE["loop"].call_soon_threadsafe(lambda: STATE["ctx"].team.send("bob", "lead", "ping"))
                item = PTK_Q.get(timeout=60)
                if isinstance(item, BaseException):
                    raise item
                if item == "<KI>":
                    raise KeyboardInterrupt
                return item
            finally:
                PTK_OPEN["n"] -= 1
                self.app.is_running = False
                self.app.future.finished = True

    class Completer:
        pass

    class Completion:
        def __init__(self, *a, **kw):
            pass

    class InMemoryHistory:
        pass

    def module(name: str, **attrs) -> types.ModuleType:
        m = types.ModuleType(name)
        m.__spec__ = importlib.machinery.ModuleSpec(name, None)
        for k, v in attrs.items():
            setattr(m, k, v)
        sys.modules[name] = m
        return m

    pkg = module("prompt_toolkit", PromptSession=PromptSession)
    pkg.__path__ = []
    module("prompt_toolkit.completion", Completer=Completer, Completion=Completion)
    module("prompt_toolkit.history", InMemoryHistory=InMemoryHistory)

    class FakeTTY:
        encoding = "utf-8"

        def isatty(self) -> bool:
            return True

        def reconfigure(self, **kw) -> None:
            pass

        def readline(self) -> str:
            return ""

    sys.stdin = FakeTTY()


def history_report(messages: list[dict]) -> dict:
    calls: list[str] = []
    answered: list[str] = []
    for m in messages:
        if m.get("role") == "assistant":
            calls += [tc["id"] for tc in m.get("tool_calls") or []]
        elif m.get("role") == "tool":
            answered.append(m.get("tool_call_id"))
    return {"calls": calls, "unanswered": [c for c in calls if c not in answered],
            "orphans": [a for a in answered if a not in calls]}


def apply_patches() -> None:
    cli_app.build = build
    cli_app.Team = MarkTeam
    cli_app.setup_windows_console = lambda: STATE.__setitem__("loop", asyncio.get_running_loop())
    if not SCEN.get("ptk"):
        cli_app.InputRouter = ScriptedRouter

    original_end = cli_app.session_end

    async def session_end(ctx, session, reason="exit"):
        OBS["bg"]["at_session_end"] = bg_state()
        if SCEN.get("cleanup_raise") == "session_end":
            raise RuntimeError("session end exploded")
        res = await original_end(ctx, session, reason)
        mark("session_end")
        return res

    cli_app.session_end = session_end

    original_start = cli_app.session_start

    async def session_start(ctx, session, source="startup"):
        if SCEN.get("session_start") == "raise":
            raise RuntimeError("session start exploded")
        return await original_start(ctx, session, source)

    cli_app.session_start = session_start

    class BoomRenderer(cli_app.Renderer):
        def handle(self, e):
            if isinstance(e, ev.TextDelta) and "KABOOM" in e.text:
                raise RuntimeError("renderer exploded")
            return super().handle(e)

    cli_app.Renderer = BoomRenderer


def main() -> None:
    name, workdir = sys.argv[1], sys.argv[2]
    SCEN.update(SCENARIOS[name])
    SCEN["workdir"] = workdir
    OBS["scenario"] = name
    OBS["sigint_initially_default"] = signal.getsignal(signal.SIGINT) is signal.default_int_handler
    if SCEN.get("ptk"):
        install_fake_prompt_toolkit()
        for item in SCEN.get("preload", []):
            PTK_Q.put(item)
    apply_patches()
    argv = ["--workdir", workdir, "--trust", *SCEN.get("argv", [])]
    try:
        cli_app.main(argv)
        code: int | str | None = 0
    except SystemExit as e:
        code = e.code
    except BaseException:  # noqa: BLE001  和直譯器一樣：印出 traceback，結束碼 1
        traceback.print_exc()
        code = 1
    OBS["exit_code"] = code
    OBS["sigint_restored_default"] = signal.getsignal(signal.SIGINT) is signal.default_int_handler
    OBS["bg"]["final"] = bg_state()
    OBS["markers"] = sorted(p.name for p in (Path(workdir) / "markers").glob("*")) if (Path(workdir) / "markers").exists() else []
    OBS["history"] = history_report(STATE["session"].messages) if STATE["session"] is not None else None
    sys.stdout.flush()
    print("\n@@RESULT@@" + json.dumps(OBS), flush=True)


if __name__ == "__main__":
    main()
