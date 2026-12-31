"""CLI --init onboarding and single-shot -p print mode execution pipeline."""

from __future__ import annotations

import argparse
import json
import os
import select
import stat
import sys
import time
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Protocol, TextIO

from rich.console import Console
from rich.text import Text

from penna.cli.args import validate_base_url
from penna.cli.commands import (
    ALIASES,
    HANDLERS,
    expand_inline_skills,
    skill_command_prompt,
)
from penna.cli.interactive import run_once, warn_trace_failure
from penna.cli.render import JsonOutput, diagnostic_warning
from penna.cli.views import single_slot_notice, window_warnings
from penna.config.primitives import mask_url_password, user_config_dir
from penna.context.config import init_user_env, user_dotenv_file
from penna.context.session import session_turn_lock
from penna.context.settings import save_local_node, save_setting
from penna.context.user_file import sync_user_file
from penna.model.json_repair import repair_tool_json
from penna.model.structured import extract_structured_json, load_output_schema
from penna.permission.trust import TrustStore
from penna.utils import events as ev
from penna.utils.redact import redact

if TYPE_CHECKING:
    from penna.cli.render import Renderer
    from penna.context.config import Config
    from penna.model.structured import OutputSchema
    from penna.runtime.agent.agent import Agent

PRINT_STDIN_MAX_CHARS = 1_000_000


class InitHost(Protocol):
    """Host callback surface required by run_init."""

    def print_errors(self, console: Console, errors: Sequence[str], label: str = "設定檔讀取失敗") -> None: ...


class PrintModeHost(Protocol):
    """Host callback surface required by run_print_mode."""

    def apply_slot_memory_policy(
        self,
        agent: Agent,
        cfg: Config,
        *,
        force_warn: bool = False,
        allow_memory_extraction: bool = True,
    ) -> str | None: ...


def _validate_init_flags(args: argparse.Namespace, console: Console) -> tuple[bool, str]:
    for flag, value in (("--base-url", args.base_url), ("--model", args.model)):
        if value and (mask_url_password(value) != value or redact(value) != value):
            console.print(
                Text(f"{flag} 的值含密碼或金鑰，不能寫進 settings.json（金鑰只放 .env 或環境變數）", style="red")
            )
            return False, ""
    normalized_base_url = ""
    if getattr(args, "base_url", None) is not None:
        try:
            normalized_base_url = validate_base_url(str(args.base_url))
        except ValueError as err:
            console.print(Text(str(err), style="red"), soft_wrap=True)
            return False, ""
    return True, normalized_base_url


def _load_existing_default_node(settings_path: Path) -> dict[str, object] | None:
    try:
        raw_settings: object = json.loads(settings_path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    if not isinstance(raw_settings, dict):
        return None
    models = raw_settings.get("models")
    if not isinstance(models, dict):
        return None
    nodes = models.get("nodes")
    if not isinstance(nodes, dict):
        return None
    default_entry = nodes.get("default")
    return dict(default_entry) if isinstance(default_entry, dict) else None


def run_init(args: argparse.Namespace, console: Console, *, host: InitHost) -> int:
    """Initialize ~/.penna/settings.json and ~/.penna/.env from CLI flags without touching existing .env files."""
    ok, normalized_base_url = _validate_init_flags(args, console)
    if not ok:
        return 1
    try:
        folder = user_config_dir()
        env_path, env_created = init_user_env(args.api_key or "")
        report = sync_user_file(folder, user_dotenv_file())
        host.print_errors(console, report.errors, "使用者設定檔")
        if report.errors:
            return 1
        settings_path = Path(report.path)
        given = {
            key: value
            for key, value in (("base_url", normalized_base_url), ("model", (args.model or "").strip()))
            if value
        }
        written = [
            key
            for key, value in given.items()
            if save_setting(key, value, "user", Path.cwd(), path=settings_path)
        ]
        if failed := [key for key in given if key not in written]:
            console.print(
                Text(f"{'、'.join(failed)} 沒有寫進 {report.path}（檔案寫入失敗）", style="red"), soft_wrap=True
            )
            return 1
        existing_default = _load_existing_default_node(settings_path)
        if "base_url" in given or ("model" in given and existing_default is not None):
            node_dict: dict[str, object] = dict(existing_default) if existing_default is not None else {"tier": "tier1"}
            node_dict.setdefault("tier", "tier1")
            if "base_url" in given:
                node_dict["base_url"] = given["base_url"]
            if "model" in given:
                node_dict["model"] = given["model"]
            if not save_local_node(settings_path, "default", node_dict):
                console.print(
                    Text(f"default 模型節點沒有寫進 {report.path}（檔案寫入失敗）", style="red"), soft_wrap=True
                )
                return 1
    except (ValueError, RuntimeError, OSError) as err:
        console.print(Text(f"初始化失敗：{err}", style="red"), soft_wrap=True)
        return 1
    status_label = "已建立" if report.created else "已更新" if report.changed else "已存在，沒有變動"
    suffix = "（每個設定與常數都寫出內建預設值）" if report.created else ""
    console.print(f"{status_label}：{report.path}{suffix}", soft_wrap=True)
    console.print(f"{'已建立（只放金鑰）' if env_created else '已存在，未覆寫'}：{env_path}", soft_wrap=True)
    if args.api_key and not env_created:
        console.print(
            Text(f"{env_path} 已存在，--api-key 沒有寫入；請自己在裡面加上 OPENAI_API_KEY=…", style="yellow"),
            soft_wrap=True,
        )
    if written:
        pairs = "、".join(f"{key} = {given[key]}" for key in written)
        console.print(f"已寫入 {pairs}（你的選擇，升級時不會被預設值取代）", soft_wrap=True)
    console.print(
        "用文字編輯器打開 settings.json 調整設定（端點位址用 model.base_url），金鑰放在 .env 的 OPENAI_API_KEY；"
        "之後執行 penna。",
        soft_wrap=True,
    )
    return 0


def compose_print_prompt(cli_prompt: str, stdin_text: str) -> str:
    """Combine -p prompt text with piped stdin content for Unix pipe composability (ADR 0001)."""
    head = (cli_prompt or "").strip()
    piped = (stdin_text or "").strip()
    if head and piped:
        return f"{head}\n\n<stdin>\n{stdin_text.rstrip()}\n</stdin>"
    if piped:
        return piped
    return head


def _win32_pipe_has_data(fd: int, wait_s: float) -> bool:
    if sys.platform != "win32":
        return True
    import ctypes
    import msvcrt

    handle = msvcrt.get_osfhandle(fd)
    avail = ctypes.c_ulong(0)
    windll = getattr(ctypes, "windll", None)
    if windll is None:
        return True
    kernel32 = windll.kernel32
    deadline = time.monotonic() + max(0.0, wait_s)
    while True:
        ok = kernel32.PeekNamedPipe(ctypes.c_void_p(handle), None, 0, None, ctypes.byref(avail), None)
        if avail.value > 0:
            return True
        if not ok:
            return bool(kernel32.GetLastError() != 109)
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.01)


def _stdin_pipe_has_data(stream: TextIO, wait_s: float = 0.05) -> bool:
    """Return True if a non-TTY stdin stream has immediate data or is a regular/in-memory stream."""
    try:
        fd = stream.fileno()
        mode = os.fstat(fd).st_mode
    except (OSError, ValueError, AttributeError):
        return True
    if stat.S_ISREG(mode):
        return True
    if sys.platform == "win32":
        if not stat.S_ISFIFO(mode):
            return True
        try:
            return _win32_pipe_has_data(fd, wait_s)
        except (OSError, ValueError, AttributeError):
            return True
    try:
        ready, _, _ = select.select([fd], [], [], max(0.0, wait_s))
        return bool(ready)
    except (OSError, ValueError):
        return True


def read_piped_stdin(max_chars: int = PRINT_STDIN_MAX_CHARS, *, has_cli_prompt: bool = False) -> str:
    """Read bounded piped stdin content for -p print mode without hanging on empty pipes."""
    stream = sys.stdin
    if stream is None:
        return ""
    try:
        if stream.isatty():
            return ""
        if has_cli_prompt and not _stdin_pipe_has_data(stream):
            return ""
        return stream.read(max_chars)
    except (OSError, ValueError):
        return ""


def _load_cli_output_schema(
    args: argparse.Namespace,
    console: Console,
    out: Renderer | JsonOutput,
    *,
    json_out: bool,
) -> tuple[OutputSchema | None, int | None]:
    raw_path = getattr(args, "output_schema", None)
    if not raw_path:
        return None, None
    try:
        schema = load_output_schema(raw_path)
    except (OSError, ValueError) as exc:
        msg = f"無法載入 --output-schema：{exc}"
        if json_out and isinstance(out, JsonOutput):
            out.emit_error(msg, stop_reason="invalid_input")
        else:
            console.print(Text(msg, style="red"), soft_wrap=True)
        return None, 2
    if isinstance(out, JsonOutput):
        out.defer_done = True
    return schema, None


def _finalize_cli_output_schema(
    schema: OutputSchema | None,
    done: ev.Done | None,
    console: Console,
    out: Renderer | JsonOutput,
    *,
    json_out: bool,
) -> int:
    if schema is None:
        return 0 if done and done.stop_reason == "end_turn" else 1
    if not done or done.stop_reason != "end_turn":
        if isinstance(out, JsonOutput):
            out.flush_done()
        return 1
    try:
        parsed = extract_structured_json(done.final_text)
    except ValueError as exc:
        try:
            parsed = repair_tool_json(done.final_text)
        except ValueError:
            msg = f"模型輸出不是有效的 JSON：{exc}"
            if json_out and isinstance(out, JsonOutput):
                out.emit_error(msg, stop_reason="schema_validation_failed")
            else:
                console.print(Text(msg, style="red"), soft_wrap=True)
            return 1
    errors = schema.validate(parsed)
    if errors:
        msg = "模型輸出不符合 JSON Schema：" + "; ".join(errors[:5])
        if json_out and isinstance(out, JsonOutput):
            out.emit_error(msg, stop_reason="schema_validation_failed")
        else:
            console.print(Text(msg, style="red"), soft_wrap=True)
        return 1
    if isinstance(out, JsonOutput):
        out.set_structured_output(parsed)
        out.flush_done()
    return 0


def _emit_print_mode_slot_warnings(
    agent: Agent,
    cfg: Config,
    console: Console,
    *,
    host: PrintModeHost,
) -> None:
    for note in window_warnings(agent):
        console.print(diagnostic_warning(note, console=console), soft_wrap=True)
    if (slot_note := single_slot_notice(agent)) is not None:
        console.print(Text(slot_note, style="dim"))
    slot_mem_warn = host.apply_slot_memory_policy(
        agent,
        cfg,
        force_warn=True,
        allow_memory_extraction=False,
    )
    if slot_mem_warn is not None:
        console.print(diagnostic_warning(slot_mem_warn, console=console), soft_wrap=True)


def _expand_print_prompt_skills(
    prompt: str,
    agent: Agent,
    console: Console,
    out: Renderer | JsonOutput,
    *,
    json_out: bool,
) -> tuple[str, bool, int | None]:
    if "/" not in prompt:
        return prompt, False, None
    proj = agent.services.project
    if proj is not None and proj.is_stale():
        agent.use_project(proj.reloaded())

    def _notify(msg: str) -> None:
        console.print(Text(msg, style="yellow"), soft_wrap=True)

    try:
        replaced = (
            skill_command_prompt(
                prompt,
                agent.services.project,
                agent.scope.session,
                tool_names=agent.scope.tools.names(),
                notify=_notify,
            )
            if prompt.lstrip().startswith("/")
            else None
        )
        if not replaced:
            replaced = expand_inline_skills(
                prompt,
                agent.services.project,
                agent.scope.session,
                tool_names=agent.scope.tools.names(),
                notify=_notify,
            )
    except OSError as err:
        msg = f"無法讀取 skill：{err}"
        if json_out and isinstance(out, JsonOutput):
            out.emit_error(msg)
        else:
            console.print(Text(msg, style="red"))
        return prompt, False, 1
    if replaced:
        return replaced, True, None
    return prompt, False, None


async def run_print_mode(
    args: argparse.Namespace,
    console: Console,
    agent: Agent,
    cfg: Config,
    out: Renderer | JsonOutput,
    *,
    json_out: bool,
    host: PrintModeHost,
) -> int:
    """Execute single-shot -p print mode including skill expansion, schema validation, and cleanup notices."""
    output_schema, schema_rc = _load_cli_output_schema(args, console, out, json_out=json_out)
    if schema_rc is not None:
        return schema_rc

    _emit_print_mode_slot_warnings(agent, cfg, console, host=host)

    for ran in await agent.begin_session("resume" if agent.scope.session.messages else "startup"):
        out.handle(ran)

    is_remote = getattr(agent.services, "remote", None) is not None
    explicitly_trusted = (
        False
        if is_remote
        else (bool(getattr(args, "trust", False)) or TrustStore.load().is_trusted(cfg.workdir))
    )
    allow_print_mem_write = (
        not is_remote
        and bool(getattr(args, "allow_memory_write", False))
        and explicitly_trusted
        and not cfg.restrict_project
    )
    agent.reconfigure(
        memory_extraction=False,
        memory_read_only=not allow_print_mem_write,
    )
    if agent.services.mcp is not None and agent.services.mcp.configs:
        await agent.services.mcp.start_all(agent.scope.tools)
    raw_cli_prompt = str(args.prompt or "")
    piped_stdin = read_piped_stdin(has_cli_prompt=bool(raw_cli_prompt.strip()))
    prompt = compose_print_prompt(raw_cli_prompt, piped_stdin)
    if not prompt:
        msg = "-p 需要提供提示文字或從標準輸入管線傳入內容。"
        if json_out and isinstance(out, JsonOutput):
            out.emit_error(msg, stop_reason="invalid_input")
        else:
            console.print(Text(msg, style="red"))
        return 2
    prompt, expanded_skill, skill_rc = _expand_print_prompt_skills(
        prompt,
        agent,
        console,
        out,
        json_out=json_out,
    )
    if skill_rc is not None:
        return skill_rc
    if not expanded_skill and (head := prompt.split(None, 1)[0] if prompt.strip() else "").startswith("/"):
        if ALIASES.get(head.lower(), head.lower()) in HANDLERS:
            msg = f"-p 不支援內建指令 {head}；請在互動模式使用，或把它寫成一般的問題。"
            if json_out and isinstance(out, JsonOutput):
                out.emit_error(msg, stop_reason="invalid_input")
            else:
                console.print(Text(msg, style="red"))
            return 2
    if (args.cont or args.resume) and agent.scope.session.persist:
        with session_turn_lock(agent.scope.session.path):
            agent.scope.session.reload_from_disk()
            done = await run_once(prompt, agent, out, None, output_schema=output_schema)
    else:
        done = await run_once(prompt, agent, out, None, output_schema=output_schema)
    if running_jobs := [j for j in agent.services.jobs.jobs.values() if not j.done]:
        out.handle(
            ev.Notice(
                text=(
                    f"{len(running_jobs)} background job(s) and monitor(s) were still running and are "
                    "stopped now: " + ", ".join(f"{j.id} ({j.command[:60]})" for j in running_jobs)
                )
            )
        )
    if running_subs := [r for r in agent.services.background_tasks.list_records() if not r.done]:
        for rec in running_subs:
            agent.services.background_tasks.kill(rec.id)
        out.handle(
            ev.Notice(
                text=(
                    f"{len(running_subs)} detached background subagent(s) were still running in -p mode "
                    "and were cancelled on exit: "
                    + ", ".join(f"{rec.id} ({rec.agent_name or rec.name})" for rec in running_subs)
                )
            )
        )
    warn_trace_failure(agent.scope.session, console)
    return _finalize_cli_output_schema(output_schema, done, console, out, json_out=json_out)
