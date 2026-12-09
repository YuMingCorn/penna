"""Replay recorded compaction requests with different summary prompts and measure symbol retention.

A trace (src/penna/runtime/trace.py) keeps every summary call as requests/<seq>-compact.json: the full message list
(system prompt, the conversation, then the summary instruction as the last user message), the tool list and the reply.
This script reads those files, swaps the instruction for each candidate prompt and sends the same conversation prefix
and the same tool list to a LOCAL model, then counts how many of the identifiers in the conversation the new summary
still contains.

    uv run python scripts/replay_compaction.py TRACE...                       offline: units, identifier counts, baseline
    uv run python scripts/replay_compaction.py TRACE... --base-url http://HOST:PORT/v1 --out DIR [--model NAME]
                                                  [--prompts old,new] [--repeats 3] [--timeout 900] [--keep-extra]

TRACE is a trace folder (searched for requests/*-compact.json), one compact request file, or a .zip of traces.
There is no settings lookup: --base-url is required for a run, and only loopback, private-network and link-local
addresses are accepted (--allow-remote lifts that for a DNS name, never for a known cloud API host). The summary is
read through penna's own read_summary_reply, so a tool call, an empty reply and a cut reply count as failures.

Units. Shard requests of one compaction share the same conversation and differ only in the instruction. They are
replayed once, so "n" counts distinct conversations. The instruction is split off the last message at MARKERS (the
recorded instruction may be its own message or merged into a user message). A kept-tail note ("The newest N messages
stay ...") is rebuilt with kept_tail_note and sent to every prompt; those N messages are left out of the identifier
set. A /compact text ("Additional instructions:" in the old shape, "Focus:" in the current one) is dropped from every
prompt unless --keep-extra is given.

Identifiers (extract_identifiers). Every item is (kind, key); the key is lower-case with / as the separator.
  path      absolute or relative file or folder path (drive, ~/, ./, /, or a last segment with an extension) and bare
            file names with a known extension; git-bash /d/x is read as d:/x
  pathline  path:LINE (also path#LINE)
  symbol    backticked token without spaces (user and assistant text only), snake_case, CamelCase, dotted call
            a.b(, and the name after def / class / function
  error     Error / Exception / Warning class names, letter-digit codes such as E501 or TS2322, "exit code N" (N != 0)
  command   program (+ subcommand word) of each segment of a Bash command; cd, echo, ls, cat ... are skipped
Strata. user = typed user text (harness wrappers such as <skill>, <completion-gate-feedback>, <selected-memories> and
the recovery header of an earlier compaction are removed); assistant = assistant text; call = tool-call arguments
except bulky ones (content, new_string ...); result = tool results and the removed wrapper text (kinds path, pathline,
error only). The HEADLINE set is every identifier that occurs in user, assistant or call. Result-only identifiers
are scored separately because the prompts tell the model to drop what can be re-read.
Retention = share of identifiers found in the summary as a whole token (case-insensitive, / and \\ equal).
Headline counts each file name once (every spelling of a path is one item, kept when the name is in the summary);
the exact variant counts every spelling. tail = headline identifiers last seen in the newest quarter of
the summarised messages. Failed replies are excluded from the means and reported as ok/total.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import ipaddress
import json
import re
import statistics
import sys
import time
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit

from penna.context.compact import (estimate_text, join_instruction, kept_tail_note, read_summary_reply,
                                   summary_instruction)
from penna.context.config import mask_url_password

# First line of a recorded instruction: the old four-label and nine-section prompts, then the current six-section one.
MARKERS = ("Your context window is almost full, so this conversation will be compacted.", "## Context Compaction")
MARKER = MARKERS[0]

# SUMMARY_PROMPT of the synchronous strategy at commit 75a60a0 (src/penna/context/compact.py), word for word.
OLD_SUMMARY_PROMPT = """Your context window is almost full, so this conversation will be compacted.
Write a structured summary that lets you continue the work without the original messages. Use the user's language.
Include these four exact labeled sections:

active_goal:
- Quote the exact wording of the current user requests, key decisions, constraints, and preferences.

completed_actions_and_evidence:
- DO NOT RE-RUN/RE-READ UNLESS FILE CHANGED: list every file read (full paths, line numbers, key facts, symbols)
  and every command or search run (exact command/query, important results, conclusions, or errors).

modified_files:
- Full paths of all files created or modified and what changed in each (or "none").

active_tasks_and_blockers:
- Current state: what is done, what is in progress, open blockers, and immediate next steps.

Do not call tools. Output only the structured summary."""


def old_summary_instruction(extra: str = "", kept_note: str = "") -> str:
    """summary_instruction as it was at 75a60a0: the prompt, then the kept-tail note, then the user's instructions."""
    return (OLD_SUMMARY_PROMPT + (f"\n\n{kept_note}" if kept_note else "")
            + (f"\n\nAdditional instructions:\n{extra}" if extra else ""))


Builder = Callable[[str, str], str]   # (extra instructions, kept-tail note) -> the instruction text
PROMPTS: dict[str, Builder] = {"old": old_summary_instruction, "new": summary_instruction}


def file_prompt(path: str) -> Builder:
    """A candidate prompt kept in a text file: its text, then the kept-tail note, then the user's instructions."""
    text = Path(path).read_text(encoding="utf-8").rstrip()
    return lambda extra, note: (text + (f"\n\n{note}" if note else "")
                                + (f"\n\nAdditional instructions:\n{extra}" if extra else ""))


# ---- reading recorded requests ------------------------------------------------------------------------------------

def _text(content: Any) -> str:
    if isinstance(content, list):
        return "\n".join(str(p.get("text") or "") for p in content if isinstance(p, dict))
    return content if isinstance(content, str) else ""


def split_instruction(messages: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], str]:
    """(messages without the instruction, the instruction text). Raises ValueError when there is none."""
    if not messages or messages[-1].get("role") != "user":
        raise ValueError("the last message is not a user message")
    last = messages[-1]
    text = _text(last.get("content"))
    found = [i for i in (text.find(m) for m in MARKERS) if i >= 0]
    at = min(found) if found else -1
    if at < 0:
        raise ValueError("the last message holds no compaction instruction")
    before = text[:at].removesuffix("\n\n")
    return [*messages[:-1], *([{**last, "content": before}] if before.strip() else [])], text[at:]


@dataclass
class Recorded:
    source: str
    response: str
    error: str
    instruction: str
    finished: bool   # the trace holds server usage: a reply the guard cut (repetition_abort) or a failed call has none


@dataclass
class Unit:
    """One conversation to summarise. Recorded shards with the same conversation, tools, kept tail and extra text share it."""
    id: str
    system: dict[str, Any] | None
    conv: list[dict[str, Any]]
    tools: list[dict[str, Any]]
    kept: int
    extra: str
    recorded: list[Recorded] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def summarised(self) -> list[dict[str, Any]]:
        return self.conv[:len(self.conv) - self.kept] if self.kept else self.conv

    @property
    def kept_note(self) -> str:
        if self.kept:
            return kept_tail_note(self.conv[-self.kept], self.kept)
        return kept_tail_note(None, 0) if self.tools else ""   # the "call no tool" note belongs to requests that list tools

    def instruction(self, builder: Builder, keep_extra: bool = False) -> str:
        return builder(self.extra if keep_extra else "", self.kept_note)

    def request(self, builder: Builder, keep_extra: bool = False) -> list[dict[str, Any]]:
        head = [self.system] if self.system else []
        return join_instruction([*head, *self.conv], self.instruction(builder, keep_extra))


def parse_request(doc: dict[str, Any], source: str) -> tuple[Unit, Recorded]:
    head, instruction = split_instruction(doc["messages"])
    system = head[0] if head and head[0].get("role") == "system" else None
    conv = head[1:] if system else head
    kept_m = re.search(r"The newest (\d+) messages stay", instruction)
    kept = min(int(kept_m.group(1)), len(conv)) if kept_m else 0
    focus = re.search(r"\nFocus: (.*?)\n\n### ", instruction, re.S)
    extra = (focus.group(1) if focus else instruction.partition("\n\nAdditional instructions:\n")[2]).strip()
    key = json.dumps([conv, doc.get("tools") or [], kept, extra], ensure_ascii=False, sort_keys=True)
    unit = Unit(hashlib.sha256(key.encode("utf-8")).hexdigest()[:6], system, conv, doc.get("tools") or [], kept, extra)
    if kept and unit.kept_note not in instruction:
        unit.warnings.append("the rebuilt kept-tail note differs from the recorded one")
    return unit, Recorded(source, doc.get("response") or "", doc.get("error") or "", instruction, bool(doc.get("usage")))


def _compact_files(path: Path) -> list[tuple[str, bytes]]:
    if path.is_file() and path.suffix == ".zip":
        with zipfile.ZipFile(path) as z:
            return [(f"{path.name}!{n}", z.read(n)) for n in sorted(z.namelist()) if n.endswith("-compact.json")]
    if path.is_file():
        return [(str(path), path.read_bytes())]
    return [(str(p), p.read_bytes()) for p in sorted(path.rglob("*-compact.json"))]


def load_units(paths: list[Path]) -> list[Unit]:
    units: dict[str, Unit] = {}
    for path in paths:
        for source, raw in _compact_files(path):
            try:
                unit, rec = parse_request(json.loads(raw.decode("utf-8")), source)
            except (ValueError, KeyError, TypeError, RecursionError) as e:   # JSON and UTF-8 errors are ValueErrors
                print(f"skip {source}: {e}", file=sys.stderr)
                continue
            units.setdefault(unit.id, unit).recorded.append(rec)
    return list(units.values())


# ---- identifiers --------------------------------------------------------------------------------------------------

BULKY_ARGS = {"content", "new_string", "old_string", "new_str", "old_str", "text", "description", "prompt",
              "verification_evidence", "activeform", "diff", "patch"}
SHELL_TOOLS = {"bash", "shell", "run_command", "terminal", "powershell"}
TRIVIAL = {"cd", "echo", "ls", "cat", "head", "tail", "pwd", "sleep", "true", "false", "export", "set", "printf", "wc",
           "sort", "uniq", "test", "[", "[[", "dir", "type", "which", "where", "clear", "exit", "source", "for", "do",
           "done", "if", "then", "else", "elif", "fi", "while", "until", "case", "esac", "in"}
WRAPPERS = ("skill", "completion-gate-feedback", "stop-hook-feedback", "background-job-done", "background-task-done",
            "session-recovered", "loop-guard-warning", "repetition-warning", "selected-memories", "system-reminder")
_WRAP = re.compile(r"<(%s)\b[^>]*>.*?</\1>" % "|".join(WRAPPERS), re.S)
_HEADER = re.compile(r"\A<conversation-summary>.*?<end-of-recovery-header/>", re.S)
_EXT = "py|md|json|jsonl|toml|yaml|yml|txt|ts|tsx|js|jsx|rs|go|java|c|h|cpp|hpp|cs|sh|ps1|bat|html|css|csv|ini|cfg|lock|sql|rb|php"
_PATH = re.compile(r"(?<![\w.~@+\-:/\\])(?:[A-Za-z]:)?[\\/]?(?:[\w.~@+\-]+[\\/])+[\w.~@+\-]*")
_BARE = re.compile(rf"(?<![\w.\-/\\])[\w\-]+(?:\.[\w\-]+)*\.(?:{_EXT})(?![\w])")
_LINE = re.compile(r"(?::|#L)(\d+)")
_BACKTICK = re.compile(r"`([^`\n]{3,80})`")
_SNAKE = re.compile(r"(?<![\w.])[A-Za-z][A-Za-z0-9]*(?:_[A-Za-z0-9]+)+(?![\w])")
_CAMEL = re.compile(r"(?<![\w.])[A-Z][a-z0-9]+(?:[A-Z][a-z0-9]*)+(?![\w])")
_DOTTED = re.compile(r"(?<![\w.])[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)+(?=\()")
_DEFINED = re.compile(r"\b(?:def|class|function|fn)\s+([A-Za-z_]\w{2,})")
_ERROR_CLASS = re.compile(r"(?<![\w.])[A-Z][A-Za-z0-9]*(?:Error|Exception|Warning)(?![\w])")
_ERROR_CODE = re.compile(r"(?<![\w.\-])[A-Z]{1,5}\d{3,5}(?![\w])")
_NOT_CODE = re.compile(r"(?:SHA|ISO|HTTP|UTF|RFC|GPT|MD|IPV|AES|RSA|TLS|SSL|USB|PEP|CVE)\d|(?:A100|A800|V100|H100|H200|H800|B100|B200|GB200)$")   # not errors
_EXIT_CODE = re.compile(r"\bexit(?:ed)?(?: with)? code[: =]+(-?[1-9]\d*)", re.I)
_SPLIT = re.compile(r"&&|\|\||[;|\n]")
_QUOTED = re.compile(r"'[^']*'|\"[^\"]*\"")
_ENV = re.compile(r"\w+=\S*$")
_PROGRAM = re.compile(r"^[A-Za-z./~][\w.~:\\/+-]*$")
NOISE_PATHS = {"/dev/null"}
WRAP_WORDS = {"sudo", "time", "env", "nohup", "do", "then", "else", "elif", "if", "while", "until"}
SUBCOMMAND_TOOLS = {"git", "uv", "npm", "pnpm", "yarn", "pip", "pipx", "cargo", "go", "docker", "kubectl", "gh", "dotnet",
                    "poetry", "conda", "brew", "winget", "penna", "systemctl", "apt", "apt-get"}
STRATA = ("user", "assistant", "call", "result")
HEADLINE = ("user", "assistant", "call")
RESULT_KINDS = {"path", "pathline", "error"}


def norm_text(text: str) -> str:
    text = re.sub(r"\s+", " ", text.lower().replace("\\", "/"))
    return re.sub(r"(?<![^\s\"'`(\[{<=,*|>])/([a-z])/", r"\1:/", text)   # git-bash /d/x, only where a path starts


def norm_path(p: str) -> str:
    return re.sub(r"/{2,}", "/", norm_text(p).strip().rstrip(".,;)]}'\"/"))


def _is_path(p: str) -> bool:
    segs = [s for s in p.split("/") if s]
    if not segs:
        return False
    if re.match(r"^[a-z]:/", p):
        return len(segs) > 1
    ext = re.search(r"\.([a-z0-9]{1,5})$", segs[-1])
    if ext and re.search(r"[a-z]", ext.group(1)):
        return True
    return p.startswith(("./", "../", "~/", "/")) and len(segs) >= 2


@dataclass
class Ident:
    kind: str
    key: str
    sources: set[str] = field(default_factory=set)
    last: int = -1   # newest message index that holds it as a headline identifier


def _commands(cmd: str) -> list[str]:
    """Program (+ subcommand word) of each segment of a shell command; here-documents and quoted text are not commands."""
    keys = []
    for seg in _SPLIT.split(_QUOTED.sub("''", cmd.split("<<", 1)[0])):
        toks = seg.split()
        while toks and (_ENV.match(toks[0]) or toks[0] in WRAP_WORDS):
            toks.pop(0)
        if not toks or toks[0].lower() in TRIVIAL or not _PROGRAM.match(toks[0]) or not re.search(r"[A-Za-z]", toks[0]):
            continue
        sub = toks[1] if len(toks) > 1 and toks[0].lower() in SUBCOMMAND_TOOLS and re.match(r"^[A-Za-z][\w-]*$", toks[1]) else ""
        keys.append(norm_path(toks[0]) + (f" {sub.lower()}" if sub else ""))
    return keys


def _scan(text: str, kinds: set[str] | None, backticks: bool) -> list[tuple[str, str]]:
    """(kind, key) pairs of one text; kinds limits what is looked for (None = everything but command)."""
    want = lambda k: kinds is None or k in kinds
    out: list[tuple[str, str]] = []
    spans: list[tuple[int, int]] = []
    for m in _PATH.finditer(text):
        p = norm_path(m.group(0))
        if not _is_path(p) or p in NOISE_PATHS:
            continue
        spans.append(m.span())
        if want("path"):
            out.append(("path", p))
        line = _LINE.match(text, m.end())
        if line and want("pathline") and re.search(r"\.[a-z0-9]{1,5}$", p):
            out.append(("pathline", f"{p}:{line.group(1)}"))
    for m in _BARE.finditer(text):
        if any(s <= m.start() < e for s, e in spans):
            continue
        if want("path"):
            out.append(("path", m.group(0).lower()))
        line = _LINE.match(text, m.end())
        if line and want("pathline"):
            out.append(("pathline", f"{m.group(0).lower()}:{line.group(1)}"))
    outside = lambda m: not any(s <= m.start() < e for s, e in spans)
    if want("symbol"):
        for rx in (_SNAKE, _CAMEL, _DOTTED):
            out += [("symbol", m.group(0).lower()) for m in rx.finditer(text)
                    if outside(m) and not _ERROR_CLASS.fullmatch(m.group(0))]
        out += [("symbol", m.group(1).lower()) for m in _DEFINED.finditer(text)]
        if backticks:
            for m in _BACKTICK.finditer(text):
                tok = m.group(1).strip()
                if not re.search(r"[\s/\\]", tok) and not tok.isdigit() and not _BARE.fullmatch(re.sub(r":[\d,\-]+$", "", tok)):
                    out.append(("symbol", tok.lower()))
    if want("error"):
        out += [("error", m.group(0).lower()) for m in _ERROR_CLASS.finditer(text)]
        out += [("error", m.group(0).lower()) for m in _ERROR_CODE.finditer(text) if not _NOT_CODE.match(m.group(0))]
        out += [("error", f"exit code {m.group(1)}") for m in _EXIT_CODE.finditer(text)]
    return out


def split_user(text: str) -> tuple[str, str]:
    """(typed text, injected text): the harness wrappers and an earlier compaction's recovery header are injected."""
    if text.startswith("<conversation-summary>") and not _HEADER.match(text):
        return "", text
    injected = [m.group(0) for m in [*_HEADER.finditer(text), *_WRAP.finditer(text)]]
    typed = _WRAP.sub("", _HEADER.sub("", text))
    return typed.replace("<user-steering>", "").replace("</user-steering>", "").strip(), "\n".join(injected)


def _call_texts(call: dict[str, Any]) -> tuple[list[str], list[str]]:
    """(argument texts without the bulky ones, shell commands) of one tool call."""
    fn = call.get("function") or {}
    try:
        args = json.loads(fn.get("arguments") or "{}")
    except (ValueError, RecursionError):
        args = {}
    if not isinstance(args, dict):
        return [], []
    shell = str(fn.get("name", "")).lower() in SHELL_TOOLS
    run = ("command", "cmd") if shell else ()
    texts = [v for k, v in args.items() if isinstance(v, str) and k.lower() not in BULKY_ARGS and k not in run]
    return texts, [v for k, v in args.items() if k in run and isinstance(v, str)]


def extract_identifiers(messages: list[dict[str, Any]]) -> list[Ident]:
    found: dict[tuple[str, str], Ident] = {}

    def add(index: int, stratum: str, pairs: list[tuple[str, str]]) -> None:
        for kind, key in pairs:
            item = found.setdefault((kind, key), Ident(kind, key))
            item.sources.add(stratum)
            if stratum in HEADLINE:
                item.last = max(item.last, index)

    for i, m in enumerate(messages):
        role, text = m.get("role"), _text(m.get("content"))
        if role == "user":
            typed, injected = split_user(text)
            add(i, "user", _scan(typed, None, True))
            add(i, "result", _scan(injected, RESULT_KINDS, False))
        elif role == "assistant":
            add(i, "assistant", _scan(text, None, True))
            for call in m.get("tool_calls") or []:
                texts, commands = _call_texts(call)
                add(i, "call", [p for t in texts for p in _scan(t, None, False)])
                add(i, "call", [("command", k) for c in commands for k in _commands(c)]
                    + [p for c in commands for p in _scan(c, RESULT_KINDS, False)])   # a script's variable names are no symbols
        elif role == "tool":
            add(i, "result", _scan(text, RESULT_KINDS, False))
    return list(found.values())


# ---- retention ----------------------------------------------------------------------------------------------------

def _has(text: str, key: str) -> bool:
    return re.search(r"(?<![\w])" + re.escape(key) + r"(?![\w])", text) is not None


@dataclass
class Item:
    kind: str
    key: str
    hit: bool
    sources: set[str] = field(default_factory=set)
    last: int = -1


def _items(idents: list[Ident], text: str, collapse: bool) -> list[Item]:
    """What is counted. collapse: every spelling of one file name is one item (a summary that writes wiki/a.md for
    D:/x/wiki/a.md still keeps the file); otherwise each spelling counts."""
    out: dict[tuple[str, str], Item] = {}
    for x in idents:
        key = x.key.rsplit("/", 1)[-1] if collapse and x.kind == "path" else x.key
        item = out.setdefault((x.kind, key), Item(x.kind, key, _has(text, key)))
        item.sources |= x.sources
        item.last = max(item.last, x.last)
    return list(out.values())


def score(summary: str, idents: list[Ident], messages: int) -> dict[str, Any]:
    """Retention of idents in summary. Every count is [found, total]. headline counts file names once, exact counts
    every spelling of a path; tail, by_source, by_kind and result_only use the headline view."""
    text = norm_text(summary)
    tail_from = messages * 3 // 4
    view = _items(idents, text, True)
    head = [x for x in view if x.sources & set(HEADLINE)]

    def pair(items: list[Item]) -> list[int]:
        return [sum(x.hit for x in items), len(items)]

    return {
        "headline": pair(head),
        "exact": pair([x for x in _items([i for i in idents if i.sources & set(HEADLINE)], text, False)]),
        "tail": pair([x for x in head if x.last >= tail_from]),
        "result_only": pair([x for x in view if not x.sources & set(HEADLINE)]),
        "by_source": {s: pair([x for x in head if s in x.sources]) for s in HEADLINE},
        "by_kind": {k: pair([x for x in head if x.kind == k]) for k in sorted({x.kind for x in head})},
        "missed": [f"{x.kind}:{x.key}" for x in head if not x.hit],
    }


def pct(pair: list[int]) -> float | None:
    return None if not pair[1] else 100 * pair[0] / pair[1]


# ---- replay -------------------------------------------------------------------------------------------------------

MIN_IDS = 10   # a conversation with fewer headline identifiers is shown but not averaged: one item would swing the mean

REMOTE_DENY = ("anthropic.com", "openai.com", "googleapis.com", "azure.com", "amazonaws.com", "openrouter.ai",
               "mistral.ai", "cohere.com", "groq.com", "deepseek.com", "x.ai", "chatgpt.com", "together.ai", "together.xyz",
               "fireworks.ai", "perplexity.ai", "huggingface.co", "replicate.com", "moonshot.cn", "moonshot.ai",
               "aliyuncs.com", "volcengine.com", "bigmodel.cn", "siliconflow.cn")


def check_endpoint(base_url: str, allow_remote: bool = False) -> None:
    host = (urlsplit(base_url).hostname or "").lower().rstrip(".")
    if not host:
        raise ValueError(f"not a URL: {mask_url_password(base_url)!r}")
    if any(host == d or host.endswith("." + d) for d in REMOTE_DENY):
        raise ValueError(f"{host} is a cloud API; this tool replays on a local model only")
    if host == "localhost":
        return
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        if allow_remote:
            return
        raise ValueError(f"{host} is a DNS name; pass --allow-remote if it is your own local server") from None
    if str(ip) == "169.254.169.254":
        raise ValueError(f"{host} is a cloud metadata address")
    if not (ip.is_loopback or ip.is_private or ip.is_link_local):
        raise ValueError(f"{host} is a public address; this tool replays on a local model only")


@dataclass
class Reply:
    unit: str
    prompt: str
    repeat: int
    status: str   # ok | tool_call | empty | cut | timeout | error: ...
    summary: str
    seconds: float
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cached_tokens: int = 0
    instruction: str = ""
    score: dict[str, Any] = field(default_factory=dict)

    @property
    def tokens(self) -> int:
        return estimate_text(self.summary)


def _status(why: str) -> str:
    return ("tool_call" if "called a tool" in why else "empty" if "empty" in why else "cut" if "cut" in why else why)


async def replay_one(model: Any, unit: Unit, name: str, builder: Builder, repeat: int, timeout: float,
                     keep_extra: bool = False) -> Reply:
    usage: list[tuple[int, int, int]] = []
    request = unit.request(builder, keep_extra)
    instruction = unit.instruction(builder, keep_extra)
    t0 = time.perf_counter()
    summary, status = "", "ok"
    try:
        async with asyncio.timeout(timeout):
            text, why = await read_summary_reply(model, request, unit.tools,
                                                 on_usage=lambda p, c, k: usage.append((p, c, k)))
        summary, status = (text, "ok") if not why else ("", _status(why))
    except TimeoutError:
        status = "timeout"
    except asyncio.CancelledError:
        raise
    except Exception as e:   # a failed call is a row in the report, not the end of the run
        status = f"error: {type(e).__name__}: {e}"[:200]
    p, c, k = usage[-1] if usage else (0, 0, 0)
    return Reply(unit.id, name, repeat, status, summary, round(time.perf_counter() - t0, 1), p, c, k, instruction)


def score_reply(reply: Reply, unit: Unit) -> None:
    if reply.status == "ok":
        reply.score = score(reply.summary, extract_identifiers(unit.summarised), len(unit.summarised))


def baseline(unit: Unit) -> dict[str, Any]:
    """Retention of the finished recorded replies of one unit (its shard replies joined), a baseline for the recorded
    prompt. Cut replies are left out: a reply stopped by the repetition guard is a partial text."""
    text = "\n".join(r.response for r in unit.recorded if r.response and r.finished)
    return score(text, extract_identifiers(unit.summarised), len(unit.summarised)) if text else {}


def _mean(values: list[float]) -> float | None:
    return statistics.fmean(values) if values else None


def summarise(units: list[Unit], replies: list[Reply]) -> dict[str, Any]:
    """Per (unit, prompt) and per prompt aggregates; a unit counts once per prompt, repeats averaged."""
    rows: dict[tuple[str, str], dict[str, Any]] = {}
    for r in replies:
        row = rows.setdefault((r.unit, r.prompt), {"unit": r.unit, "prompt": r.prompt, "total": 0, "ok": 0, "scores": [],
                                                  "tokens": [], "seconds": []})
        row["total"] += 1
        if r.status == "ok" and r.score:
            row["ok"] += 1
            row["scores"].append(r.score)
            row["tokens"].append(r.tokens)
            row["seconds"].append(r.seconds)
    out_rows = []
    for row in rows.values():
        s = row.pop("scores")
        for key in ("headline", "exact", "tail"):
            vals = [v for v in (pct(x[key]) for x in s) if v is not None]
            row[key] = _mean(vals)
            row[key + "_sd"] = statistics.pstdev(vals) if len(vals) > 1 else None
        row["found_total"] = s[0]["headline"] if s else [0, 0]   # no ok reply: render shows "-"
        row["user"] = s[0]["by_source"]["user"] if s else [0, 0]
        row["result_only"] = _mean([v for v in (pct(x["result_only"]) for x in s) if v is not None])
        row["tokens"], row["seconds"] = _mean(row["tokens"]), _mean(row["seconds"])
        out_rows.append(row)
    big = {u.id for u in units if score("", extract_identifiers(u.summarised), len(u.summarised))["headline"][1] >= MIN_IDS}
    by_prompt = {}
    for name in dict.fromkeys(r.prompt for r in replies):
        mine = [r for r in out_rows if r["prompt"] == name and r["unit"] in big]   # failed replies still count in ok/total
        by_prompt[name] = {"units_with_replies": sum(1 for r in mine if r["ok"]), "units": len(mine),
                           "ok": sum(r["ok"] for r in mine), "total": sum(r["total"] for r in mine)}
        for key in ("headline", "exact", "tail", "result_only", "tokens"):
            by_prompt[name][key] = _mean([r[key] for r in mine if r[key] is not None])
    paired: dict[str, Any] = {}
    if {"old", "new"} <= set(by_prompt):   # new minus old on the conversations both prompts scored
        mean = {(r["unit"], r["prompt"]): r for r in out_rows if r["unit"] in big and r["ok"]}
        both = [u for u in dict.fromkeys(r["unit"] for r in out_rows) if (u, "old") in mean and (u, "new") in mean]
        paired = {"units": len(both), **{k: _mean([mean[(u, "new")][k] - mean[(u, "old")][k] for u in both
                                                   if mean[(u, "new")][k] is not None and mean[(u, "old")][k] is not None])
                                         for k in ("headline", "exact", "tail")}}
    return {"rows": out_rows, "by_prompt": by_prompt, "paired": paired, "baseline": {u.id: baseline(u) for u in units}}


# ---- report -------------------------------------------------------------------------------------------------------

def _f(v: float | None, digits: int = 1) -> str:
    return "-" if v is None else f"{v:.{digits}f}"


def _kn(pair: list[int]) -> str:
    return f"{pair[0]}/{pair[1]}"


def describe(units: list[Unit]) -> list[str]:
    lines = ["| unit | conv msgs | summarised | ~tokens | tools | kept tail | extra | recorded replies | headline ids | result-only ids | note |",
             "|---|---|---|---|---|---|---|---|---|---|---|"]
    for u in units:
        sc = score("", extract_identifiers(u.summarised), len(u.summarised))
        first = _text(u.conv[0].get("content")) if u.conv else ""
        notes = "; ".join(u.warnings) or ("starts with an earlier summary" if first.startswith("<conversation-summary>") else "")
        lines.append(f"| {u.id} | {len(u.conv)} | {len(u.summarised)} | {estimate_text(json.dumps(u.summarised, ensure_ascii=False))} | "
                     f"{len(u.tools)} | {u.kept} | {'yes' if u.extra else 'no'} | {len(u.recorded)} | {sc['headline'][1]} | "
                     f"{sc['result_only'][1]} | {notes} |")
    return lines


def render(units: list[Unit], replies: list[Reply], repeats: int) -> str:
    agg = summarise(units, replies)
    lines = ["## Units", "", *describe(units), "",
             "## Baseline: recorded replies (the recorded prompts, not the candidates; shard replies joined per unit)", "",
             "| unit | headline % (k/n) | exact % | tail % | finished replies (text length) | note |", "|---|---|---|---|---|---|"]
    for u in units:
        b = agg["baseline"][u.id]
        finished = [r for r in u.recorded if r.response and r.finished]
        done = f"{len(finished)}/{len(u.recorded)} ({sum(len(r.response) for r in finished)} chars)"
        lines.append(f"| {u.id} | " + (f"{_f(pct(b['headline']))} ({_kn(b['headline'])}) | {_f(pct(b['exact']))} | "
                                       f"{_f(pct(b['tail']))} |" if b else "- | - | - |") + f" {done} | |")
    if replies:
        lines += ["", f"## Replay ({repeats} repeat(s); mean over ok replies, ±sd across repeats)", "",
                  "| unit | prompt | ok/total | headline % (k/n) | exact % | tail % | user k/n | result-only % | ~summary tokens | s |",
                  "|---|---|---|---|---|---|---|---|---|---|"]
        for r in sorted(agg["rows"], key=lambda r: (r["unit"], r["prompt"])):
            sd = f" ±{r['headline_sd']:.1f}" if r["headline_sd"] is not None else ""
            counted = f"({_kn(r['found_total'])})" if r["ok"] else "(all replies failed)"
            lines.append(f"| {r['unit']} | {r['prompt']} | {r['ok']}/{r['total']} | {_f(r['headline'])}{sd} {counted} | "
                         f"{_f(r['exact'])} | {_f(r['tail'])} | {_kn(r['user'])} | {_f(r['result_only'])} | "
                         f"{_f(r['tokens'], 0)} | {_f(r['seconds'], 0)} |")
        lines += ["", f"## Per prompt (mean of the unit means; conversations with under {MIN_IDS} headline identifiers are not averaged)", "",
                  "| prompt | units | ok/total | headline % | exact % | tail % | result-only % | ~summary tokens |", "|---|---|---|---|---|---|---|---|"]
        for name, a in agg["by_prompt"].items():
            lines.append(f"| {name} | {a['units_with_replies']}/{a['units']} | {a['ok']}/{a['total']} | {_f(a['headline'])} | "
                         f"{_f(a['exact'])} | {_f(a['tail'])} | {_f(a['result_only'])} | {_f(a['tokens'], 0)} |")
        p = agg["paired"]
        if p:
            lines.append(f"\nnew minus old over {p['units']} conversation(s) both prompts scored: headline {_f(p['headline'])}, "
                         f"exact {_f(p['exact'])}, tail {_f(p['tail'])} percentage points")
    return "\n".join(lines) + "\n"


def write_raw(out: Path, r: Reply) -> None:
    (out / "raw").mkdir(parents=True, exist_ok=True)
    (out / "raw" / f"{r.unit}__{r.prompt}__r{r.repeat}.json").write_text(
        json.dumps({**r.__dict__, "tokens_estimate": r.tokens}, ensure_ascii=False, indent=1),
        encoding="utf-8", errors="replace")   # a model can emit a lone surrogate


def write_outputs(out: Path, units: list[Unit], replies: list[Reply], repeats: int) -> None:
    (out / "raw").mkdir(parents=True, exist_ok=True)
    for r in replies:
        write_raw(out, r)
    data = {"units": [{"id": u.id, "messages": len(u.conv), "kept": u.kept, "extra": u.extra, "warnings": u.warnings,
                       "sources": [r.source for r in u.recorded]} for u in units], **summarise(units, replies)}
    (out / "results.json").write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8", errors="replace")
    (out / "report.md").write_text(render(units, replies, repeats), encoding="utf-8", errors="replace")


def _build_model(args: argparse.Namespace, transport: Any = None) -> Any:
    from penna.model.client import OpenAIModel
    from penna.model.sampling import Sampling
    return OpenAIModel(base_url=args.base_url, api_key="local", model=args.model, temperature=args.temperature,
                       sampling=Sampling(max_tokens=args.max_tokens), timeout_s=args.timeout, transport=transport)


async def _reachable(base_url: str) -> str:
    """"" when the server answers GET <base_url>/models, else why not."""
    import httpx
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            r = await client.get(base_url.rstrip("/") + "/models")
        return "" if r.status_code < 500 else f"HTTP {r.status_code}"
    except (httpx.HTTPError, OSError) as e:
        return mask_url_password(f"{type(e).__name__}: {e}")


async def run(model: Any, units: list[Unit], builders: dict[str, Builder], repeats: int, timeout: float,
              keep_extra: bool, log: Callable[[str], None] = print,
              on_reply: Callable[[Reply], None] | None = None) -> list[Reply]:
    replies: list[Reply] = []
    for unit in units:   # one conversation at a time, so the server's prefix cache holds the shared prefix
        for repeat in range(1, repeats + 1):
            order = list(builders.items())
            for name, builder in (order[::-1] if repeat % 2 == 0 else order):   # alternate, so order does not favour a prompt
                reply = await replay_one(model, unit, name, builder, repeat, timeout, keep_extra)
                score_reply(reply, unit)
                replies.append(reply)
                if on_reply:
                    on_reply(reply)   # the raw reply is on disk before the next call starts
                log(f"{unit.id} {name} r{repeat}: {reply.status} {reply.seconds}s ~{reply.tokens} tokens"
                    + (f" headline {_kn(reply.score['headline'])}" if reply.score else ""))
    return replies


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("traces", nargs="+", type=Path, help="trace folder, compact request file or .zip")
    ap.add_argument("--base-url", help="OpenAI-compatible endpoint of the LOCAL model; without it nothing is sent")
    ap.add_argument("--model", default="", help="model name (default: whatever the server reports)")
    ap.add_argument("--prompts", default="old,new", help="comma list of old, new or file:PATH")
    ap.add_argument("--repeats", type=int, default=1)
    ap.add_argument("--timeout", type=float, default=900, help="seconds per call")
    ap.add_argument("--temperature", type=float, default=0.6)
    ap.add_argument("--max-tokens", type=int, default=65535, help="as in the recorded runs")
    ap.add_argument("--keep-extra", action="store_true", help="send the recorded /compact instructions to every prompt")
    ap.add_argument("--allow-remote", action="store_true", help="accept a DNS name as the local server")
    ap.add_argument("--only", default="", help="comma list of unit ids to replay")
    ap.add_argument("--out", type=Path, help="folder for raw replies, results.json and report.md (also written offline)")
    args = ap.parse_args(argv)
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8")   # type: ignore[attr-defined]  # the Windows console is cp950
    units = load_units(args.traces)
    if args.only:
        units = [u for u in units if u.id in args.only.split(",")]
    if not units:
        print("no compact requests found", file=sys.stderr)
        return 2
    if not args.base_url:
        print(render(units, [], 0))
        if args.out:
            write_outputs(args.out, units, [], 0)
        return 0
    try:
        check_endpoint(args.base_url, args.allow_remote)
        unknown = [p for p in args.prompts.split(",") if p not in PROMPTS and not p.startswith("file:")]
        if unknown:
            raise ValueError(f"unknown prompt {unknown[0]!r}; use {', '.join(PROMPTS)} or file:PATH")
        builders = {p: (file_prompt(p[5:]) if p.startswith("file:") else PROMPTS[p]) for p in args.prompts.split(",")}
    except (ValueError, OSError) as e:
        print(f"refused: {e}", file=sys.stderr)
        return 2
    why = asyncio.run(_reachable(args.base_url))
    if why:
        print(f"endpoint {mask_url_password(args.base_url)} is not reachable ({why}); nothing was sent", file=sys.stderr)
        return 3
    save = (lambda r: write_raw(args.out, r)) if args.out else None
    replies = asyncio.run(run(_build_model(args), units, builders, args.repeats, args.timeout, args.keep_extra, on_reply=save))
    print(render(units, replies, args.repeats))
    if args.out:
        write_outputs(args.out, units, replies, args.repeats)
    return 0


if __name__ == "__main__":
    sys.exit(main())
