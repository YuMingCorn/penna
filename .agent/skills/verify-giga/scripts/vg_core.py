"""Shared building blocks for verify_giga.py: paths, child environment, temp repos, launch, evidence, metrics.

Standard library only. Never prints or stores the API key. The key reaches the child only as OPENAI_API_KEY.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

IS_WINDOWS = os.name == "nt"
SKILL_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = Path(__file__).resolve().parents[4]
EVIDENCE_ROOT = REPO_ROOT / "temp" / "verify-giga"
DEFAULT_GIGA_SRC = REPO_ROOT / "agent_harness"


def default_python() -> Path:
    cand = REPO_ROOT / ".venv" / ("Scripts/python.exe" if IS_WINDOWS else "bin/python")
    return cand if cand.is_file() else Path(sys.executable)


# --------------------------------------------------------------------------- source fingerprint

def fingerprint(pkg_dir: Path) -> str:
    """First 16 hex digits of sha256 over every *.py below the package (tests/ excluded), POSIX-sorted."""
    pkg_dir = Path(pkg_dir).resolve()
    items = []
    for p in pkg_dir.rglob("*.py"):
        rel = p.relative_to(pkg_dir).as_posix()
        if rel.split("/")[0] == "tests" or "__pycache__" in rel.split("/"):
            continue
        items.append((rel, p))
    h = hashlib.sha256()
    for rel, p in sorted(items):
        h.update(rel.encode("utf-8") + b"\0" + p.read_bytes() + b"\0")
    return h.hexdigest()[:16]


def repo_head() -> str:
    try:
        p = subprocess.run(["git", "-C", str(REPO_ROOT), "rev-parse", "HEAD"], capture_output=True, text=True,
                           timeout=30, stdin=subprocess.DEVNULL)
        return p.stdout.strip() or "unknown"
    except (OSError, subprocess.SubprocessError):
        return "unknown"


def sha256_file(p: Path) -> str:
    return hashlib.sha256(Path(p).read_bytes()).hexdigest()


# --------------------------------------------------------------------------- child environment

# Every behaviour-changing AGENT_* variable read by Config.from_env, pinned to the product default.
# Never pin with an empty string: AGENT_LANGUAGE="" would switch the language block off.
# Every variable of agent_harness/context/config.py PROFILE_REGISTRY is left out on purpose: its default depends on the
# model profile (local or frontier), and any value set here would count as explicit and override that default.
# agent_harness/tests/test_env_template.py checks this. AGENT_MODEL_PROFILE=auto lets giga decide as it does for a user.
# AGENT_MAX_CONCURRENT_MODEL_CALLS is not pinned either: it is no longer a product default (the limit comes from the engine).
# AGENT_ENGINE is left unset for the same reason: the eval detects the engine like a user's run does.
PINNED_DEFAULTS: dict[str, str] = {
    "AGENT_TEMPERATURE": "0.0", "AGENT_MODE": "default", "AGENT_MAX_TURNS": "100",
    "AGENT_SHOW_THINKING": "true",
    "AGENT_MAX_QUERY_TOKENS": "0", "AGENT_INSTRUCTION_MAX_CHARS": "12000", "AGENT_MEMORY_INDEX_MAX_LINES": "200",
    "AGENT_TASK_LIST": "default", "AGENT_SUBAGENT_MAX_TURNS": "50",
    "AGENT_BROWSER": "true", "AGENT_BROWSER_HEADLESS": "true", "AGENT_TEAM": "true", "AGENT_TEAM_MAX_MEMBERS": "3",
    "AGENT_WORKTREES": "true", "AGENT_CLASSIFIER_TIMEOUT": "60.0", "AGENT_CLASSIFIER_FAIL_LIMIT": "2",
    "AGENT_CLASSIFIER_RETRY_AFTER": "60.0", "AGENT_COMPACT_KEEP_RECENT": "2", "AGENT_COMPACT_THRESHOLD": "0.8",
    "AGENT_REPETITION_MAX_REPEATS": "4", "AGENT_REPETITION_MAX_CHARS": "32000",
    "AGENT_LANGUAGE": "繁體中文", "AGENT_TUI": "0", "AGENT_PROFILE": "coding", "AGENT_MODEL_PROFILE": "auto",
}
# Names that may appear in recorded environments. OPENAI_API_KEY is never in this list.
RECORDABLE = sorted(set(PINNED_DEFAULTS) | {"AGENT_MODEL", "AGENT_CONTEXT_TOKENS", "AGENT_WORKDIR", "OPENAI_BASE_URL",
                                            "AGENT_ENGINE", "AGENT_MAX_CONCURRENT_MODEL_CALLS",   # only set by an override
                                            "GIGA_HOME", "PYTHONUTF8", "PYTHONIOENCODING", "PYTHONDONTWRITEBYTECODE",
                                            # registry rows, no longer pinned: a task that sets them still records them
                                            "AGENT_COMPACT_CLEAR_TOKENS", "AGENT_COMPACT_SUMMARY_TOKENS"})
SCRUB_PREFIXES = ("AGENT_", "OPENAI_", "GIGA_", "PYTHON", "PYTEST_")


@dataclass
class Endpoint:
    """Where the child sends model requests. The key is held in memory only."""
    base_url: str
    api_key: str = field(repr=False)   # never in a repr, a log line or a json default=str dump
    model: str = ""
    context_tokens: int = 256000
    is_stub: bool = False
    temperature: float | None = None   # None keeps the pinned AGENT_TEMPERATURE; Claude 4.7+ needs 1.0

    def safe_dict(self) -> dict:
        return {"base_url": self.base_url, "model": self.model, "context_tokens": self.context_tokens,
                "stub": self.is_stub, "temperature": self.temperature}


def load_endpoint(config_path: Path) -> Endpoint:
    """Read base_url, api_key, llm_model, context_tokens and optional temperature from the JSON config.
    The key stays in memory."""
    cfg = json.loads(Path(config_path).read_text(encoding="utf-8"))
    temp = cfg.get("temperature")
    return Endpoint(base_url=str(cfg["base_url"]), api_key=str(cfg["api_key"]), model=str(cfg["llm_model"]),
                    context_tokens=int(cfg.get("context_tokens") or 256000),
                    temperature=None if temp is None else float(temp))


def build_child_env(*, python: Path, giga_src: Path, endpoint: Endpoint, root: Path,
                    overrides: dict[str, str] | None = None) -> dict[str, str]:
    """Environment for the giga child. Starts from os.environ, drops inherited AGENT_/OPENAI_/GIGA_/PYTHON*/PYTEST_
    variables, then pins everything. Home is an empty folder under root, so personal skills, memory and settings
    are invisible. Git identity comes from GIT_* variables."""
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith(SCRUB_PREFIXES)}
    home = root / "home"
    giga_home = root / "giga_home"
    home.mkdir(parents=True, exist_ok=True)
    giga_home.mkdir(parents=True, exist_ok=True)
    env.update(PINNED_DEFAULTS)
    env.update({
        "OPENAI_BASE_URL": endpoint.base_url, "OPENAI_API_KEY": endpoint.api_key, "AGENT_MODEL": endpoint.model,
        "AGENT_CONTEXT_TOKENS": str(endpoint.context_tokens), "GIGA_HOME": str(giga_home),
        "PYTHONPATH": str(Path(giga_src).resolve().parent), "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
        "USERPROFILE": str(home), "HOME": str(home),
        "GIT_AUTHOR_NAME": "verify-giga", "GIT_AUTHOR_EMAIL": "verify-giga@example.invalid",
        "GIT_COMMITTER_NAME": "verify-giga", "GIT_COMMITTER_EMAIL": "verify-giga@example.invalid",
        "GIT_TERMINAL_PROMPT": "0", "GIT_CONFIG_NOSYSTEM": "1",
    })
    if endpoint.temperature is not None:
        env["AGENT_TEMPERATURE"] = str(endpoint.temperature)
    if IS_WINDOWS:
        env.pop("HOMEDRIVE", None)
        env.pop("HOMEPATH", None)
    # The model's own `python -m pytest` runs through PATH: put the harness interpreter first.
    env["PATH"] = str(Path(python).resolve().parent) + os.pathsep + env.get("PATH", "")
    for k, v in (overrides or {}).items():
        env[k] = str(v)
    return env


def check_env(child_env: dict[str, str]) -> dict[str, str]:
    """Environment for harness-run checks (pytest, hidden scripts): the child env without the key or PYTHONPATH."""
    env = dict(child_env)
    env.pop("OPENAI_API_KEY", None)
    env.pop("PYTHONPATH", None)
    return env


def recorded_env(env: dict[str, str]) -> dict[str, str]:
    return {k: env[k] for k in RECORDABLE if k in env}


# --------------------------------------------------------------------------- --out directory lock

LOCK_NAME = ".verify-giga.lock"
if IS_WINDOWS:
    import msvcrt

    def _try_lock(fd: int) -> bool:
        os.lseek(fd, 0, os.SEEK_SET)
        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        except OSError:
            return False
        return True

    def _unlock(fd: int) -> None:
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
else:
    import fcntl

    def _try_lock(fd: int) -> bool:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return False
        return True

    def _unlock(fd: int) -> None:
        fcntl.flock(fd, fcntl.LOCK_UN)


class OutDirBusy(RuntimeError):
    """Another verify_giga process holds the --out directory."""


@contextmanager
def out_dir_lock(out_dir: Path):
    """Exclusive, non-blocking lock on an --out directory for the whole run. The operating system drops it when the
    holder exits or is killed, so a crash leaves nothing stuck. It fails fast instead of waiting: a run lasts minutes
    to hours, and a waiting second run would then overwrite results.json and runs/<task>__t<N> of the first one.
    The holder is described in a side file, because a byte-range lock on Windows stops other processes from reading
    the lock file itself. This is a local copy of agent_harness/utils/file_lock.py on purpose: the verifier must not
    import the package it verifies (--giga-src may point at another version)."""
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    owner = out_dir / (LOCK_NAME + ".owner")
    fd = os.open(out_dir / LOCK_NAME, os.O_RDWR | os.O_CREAT)
    if not _try_lock(fd):
        os.close(fd)
        try:
            who = json.loads(owner.read_text(encoding="utf-8"))
            held = f"pid {who.get('pid')}, started {who.get('started')}, command: {who.get('command')}"
        except (OSError, ValueError):
            held = "its owner is not recorded"
        raise OutDirBusy(f"{out_dir} is in use by another verify_giga run ({held}). Wait for it to finish or pick "
                         f"another --out. This run did not start and wrote nothing.")
    try:
        owner.write_text(json.dumps({"pid": os.getpid(), "started": time.strftime("%Y-%m-%d %H:%M:%S"),
                                     "command": " ".join(sys.argv[1:3])}), encoding="utf-8")
        yield
    finally:
        try:
            owner.unlink()      # before the unlock, so a new holder's file is never removed by the old one
        except OSError:
            pass
        _unlock(fd)
        os.close(fd)


# --------------------------------------------------------------------------- filesystem helpers

def _force_remove(func, path, _exc):
    try:
        os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
        func(path)
    except OSError:
        pass


def rmtree(path: Path) -> None:
    path = Path(path)
    for attempt in range(4):
        if not path.exists():
            return
        shutil.rmtree(path, onerror=_force_remove)
        if not path.exists():
            return
        time.sleep(0.5 * (attempt + 1))


def write_files(base: Path, files: dict[str, Any]) -> None:
    for rel, content in files.items():
        p = Path(base) / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        data = content if isinstance(content, bytes) else str(content).encode("utf-8")
        p.write_bytes(data)  # bytes: no newline translation on Windows


def new_run_id(kind: str) -> str:
    return f"{time.strftime('%Y%m%d-%H%M%S')}-{kind}-{uuid.uuid4().hex[:4]}"


# --------------------------------------------------------------------------- git

def run_git(repo: Path, *args: str, env: dict[str, str] | None = None, timeout: int = 60) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-c", "core.autocrlf=false", "-c", "core.quotepath=off", *args], cwd=str(repo),
                          env=env, capture_output=True, text=True, encoding="utf-8", errors="replace",
                          timeout=timeout, stdin=subprocess.DEVNULL)


GITIGNORE = ".agent/\n__pycache__/\n.pytest_cache/\n"


def make_repo(repo: Path, files: dict[str, Any], env: dict[str, str]) -> str:
    """Fresh git repo: fixture files, a .gitignore for .agent/ __pycache__/ .pytest_cache/, one initial commit.
    Returns the sha of that commit, so checks can see changes the model committed itself."""
    repo.mkdir(parents=True, exist_ok=True)
    write_files(repo, files)
    write_files(repo, {".gitignore": GITIGNORE})
    for args in (["init", "-q"], ["add", "-A"], ["-c", "commit.gpgsign=false", "commit", "-q", "-m", "fixture"]):
        p = run_git(repo, *args, env=env)
        if p.returncode != 0:
            raise RuntimeError(f"git {' '.join(args)} failed: {p.stderr.strip()[:300]}")
    return run_git(repo, "rev-parse", "HEAD", env=env).stdout.strip()


def status_entries(repo: Path, env: dict[str, str], base: str | None = None) -> list[tuple[str, str]]:
    """(XY, path) for every changed path, untracked files listed one by one. With base (the fixture commit), paths
    that differ between base and HEAD are added with XY "C " (committed by the model), so a commit cannot hide them."""
    p = run_git(repo, "status", "--porcelain", "--untracked-files=all", "-z", env=env)
    parts = p.stdout.split("\0")
    out, i = [], 0
    while i < len(parts):
        e = parts[i]
        i += 1
        if len(e) < 4:
            continue
        xy, path = e[:2], e[3:]
        if "R" in xy or "C" in xy:
            i += 1  # skip the origin path
        out.append((xy, path))
    if base:
        seen = {path for _, path in out}
        d = run_git(repo, "diff", "--no-renames", "--name-only", "-z", base, "HEAD", env=env)
        if d.returncode != 0:
            out.append(("??", f"<cannot diff against the fixture commit {base[:12]}>"))
        for path in d.stdout.split("\0"):
            if path and path not in seen:
                out.append(("C ", path))
    return out


# --------------------------------------------------------------------------- launch and process tree

def kill_tree(pid: int) -> None:
    """Kill the process tree rooted at a pid this harness started. Never by name."""
    if IS_WINDOWS:
        subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True, stdin=subprocess.DEVNULL)
    else:
        try:
            os.killpg(os.getpgid(pid), signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass


@dataclass
class LaunchResult:
    exit_code: int | None
    timed_out: bool
    seconds: float
    pid: int
    cmd: list[str]


def launch_giga(*, python: Path, prompt: str, mode: str, repo: Path, env: dict[str, str], timeout: float,
                stdout_path: Path, stderr_path: Path, on_start: Callable[[int], None] | None = None,
                extra_args: list[str] | None = None) -> LaunchResult:
    """python -m agent_harness -p <prompt> --trust --mode <mode> --workdir <repo>, cwd=repo, stdin closed.
    Output goes to files so a lingering grandchild cannot block collection. On timeout the whole tree is killed."""
    cmd = [str(python), "-m", "agent_harness", "-p", prompt, "--trust", "--mode", mode, "--workdir", str(repo),
           *(extra_args or [])]
    t0 = time.monotonic()
    with open(stdout_path, "wb") as so, open(stderr_path, "wb") as se:
        proc = subprocess.Popen(cmd, cwd=str(repo), env=env, stdin=subprocess.DEVNULL, stdout=so, stderr=se,
                                start_new_session=not IS_WINDOWS)
        if on_start:
            on_start(proc.pid)
        timed_out = False
        try:
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            kill_tree(proc.pid)
            try:
                proc.wait(timeout=30)
            except subprocess.TimeoutExpired:
                pass
    return LaunchResult(None if timed_out else proc.returncode, timed_out, time.monotonic() - t0, proc.pid,
                        [c if c != prompt else "<prompt>" for c in cmd])


# --------------------------------------------------------------------------- session log and metrics

def read_events(path: Path) -> list[dict]:
    out = []
    try:
        text = Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return out
    for line in text.splitlines():
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if rec.get("kind") == "event" and isinstance(rec.get("event"), dict):
            out.append(rec["event"])
    return out


def split_sessions(paths: list[Path]) -> tuple[list[Path], list[Path]]:
    """(main sessions, sub-agent/teammate sessions). Sub-agent files are <id>.<name>.jsonl."""
    main = sorted((p for p in paths if "." not in p.stem), key=lambda p: p.stat().st_mtime if p.exists() else 0)
    sub = sorted(p for p in paths if "." in p.stem)
    return main, sub


# Exact texts from agent_harness/runtime/executor.py (StreamingToolExecutor._finish)
UNKNOWN_TOOL_PREFIX = "Error: unknown tool "
INVALID_ARGS_PREFIX = "Error: invalid arguments for "
MISSING_ARGS_MARK = "missing required argument(s)"


def classify_invalid(content: str) -> str | None:
    if content.startswith(UNKNOWN_TOOL_PREFIX):
        return "unknown_tool"
    if content.startswith(INVALID_ARGS_PREFIX):
        return "schema" if MISSING_ARGS_MARK in content[:300] else "bad_json"
    return None


def is_lead(e: dict) -> bool:
    return e.get("agent", "lead") == "lead"


def compute_metrics(main_events: list[dict], sub_sessions: list[list[dict]], *, timed_out: bool,
                    exit_code: int | None, seconds: float) -> dict:
    """Process metrics from the session log. Main-session counts use only events of agent 'lead'."""
    lead = [e for e in main_events if is_lead(e)]
    m: dict[str, Any] = {"wall_seconds": round(seconds, 1), "exit_code": exit_code, "timed_out": timed_out}
    m["turns"] = sum(1 for e in lead if e.get("type") == "turn_start")
    inv = {"unknown_tool": 0, "bad_json": 0, "schema": 0}
    edit_fail = tool_errors = denies = 0
    tool_seq: list[str] = []
    for e in lead:
        t = e.get("type")
        if t == "tool_call":
            tool_seq.append(str(e.get("name")))
        elif t == "tool_result" and e.get("is_error"):
            tool_errors += 1
            if e.get("name") == "Edit":
                edit_fail += 1
            kind = classify_invalid(str(e.get("content") or ""))
            if kind:
                inv[kind] += 1
        elif t == "permission_decision" and e.get("verdict") == "deny":
            denies += 1
    m["invalid_tool_calls"] = sum(inv.values())
    m["invalid_tool_calls_by_kind"] = inv
    m["edit_failures"] = edit_fail
    m["tool_errors"] = tool_errors
    m["permission_denies"] = denies
    m["tool_calls"] = len(tool_seq)
    m["tool_sequence"] = tool_seq
    comp = {"clear": 0, "summary": 0}
    for e in lead:
        if e.get("type") == "compaction_done" and e.get("kind") in comp:
            comp[e["kind"]] += 1
    m["compactions_clear"], m["compactions_summary"] = comp["clear"], comp["summary"]
    # Some endpoints repeat the usage chunk several times in one stream (measured on the Gemini OpenAI endpoint),
    # and the product adds every chunk. So report the last usage event of each turn as the real per-turn value
    # and keep the raw sum as prompt_tokens_reported (the value giga itself prints and stores in `done`).
    per_turn: list[dict] = []
    raw_prompt = raw_completion = usage_events = 0
    for e in lead:
        if e.get("type") == "turn_start":
            per_turn.append({})
        elif e.get("type") == "usage":
            usage_events += 1
            raw_prompt += int(e.get("prompt_tokens") or 0)
            raw_completion += int(e.get("completion_tokens") or 0)
            if not per_turn:
                per_turn.append({})
            per_turn[-1] = e
    series = [int(u.get("prompt_tokens") or 0) for u in per_turn if u]
    m["prompt_tokens"] = sum(series)
    m["completion_tokens"] = sum(int(u.get("completion_tokens") or 0) for u in per_turn if u)
    m["prompt_tokens_reported"], m["completion_tokens_reported"] = raw_prompt, raw_completion
    m["usage_events"] = usage_events
    m["prompt_tokens_series"] = series
    m["first_prompt_tokens"] = series[0] if series else None
    m["max_prompt_tokens"] = max(series) if series else None
    done = next((e for e in reversed(lead) if e.get("type") == "done"), None)
    if done is not None:
        m["stop_reason"] = done.get("stop_reason")
        du = done.get("usage") or {}
        m["done_turns"] = done.get("turns")
        m["usage_matches_done"] = (int(du.get("prompt_tokens") or 0) == raw_prompt
                                   and int(du.get("completion_tokens") or 0) == raw_completion)
    else:
        m["stop_reason"] = "timeout" if timed_out else "no_done"
        m["done_turns"] = None
        m["usage_matches_done"] = None
    m["error_events"] = [str(e.get("message"))[:300] for e in lead if e.get("type") == "error"][:5]
    m["subagent_sessions"] = len(sub_sessions)
    m["subagent_turns"] = sum(1 for s in sub_sessions for e in s if e.get("type") == "turn_start")
    return m


# --------------------------------------------------------------------------- trace (agent_harness/runtime/trace.py)

def _trace_rows(trace_dir: Path) -> list[dict]:
    try:
        text = (trace_dir / "events.jsonl").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    rows = []
    for line in text.splitlines():
        try:
            rows.append(json.loads(line))
        except ValueError:
            continue    # the last line of a killed process can be cut off
    return rows


def trace_summary(traces_root: Path) -> dict:
    """What the harness itself recorded about a run: the source hash, the model, the guards and every model call.
    traces_root holds one <run-id>/ folder per main session (the copy of .agent/traces). A missing trace gives
    empty values, never a guess.
    - harness_source_sha: manifest.json and every process_start (a resumed session logs one per process); more than
      one value are all listed, comma separated.
    - model: the model of the first lead `request` record.
    - guards: `guards` of the first lead `request` record (the harness writes its switches there; the keys are
      the harness's business, this function copies the dict as it is). Only when no request carries it, the
      `guards` of process_start, then of manifest.json. Missing is {}.
    - model_calls, prompt_tokens, completion_tokens, model_seconds: sums over every `model_call` record, all agents
      and roles, so compaction summaries, classifier and hook calls count (the session log omits those).
    - cached_tokens: the part of prompt_tokens the server read from its KV cache, summed the same way. None when no
      model_call carries the field (a harness older than the field), which is not the same as 0 (no cache hits)."""
    shas: set[str] = set()
    model, guards, start_guards, manifest_guards = "", {}, {}, {}
    calls = prompt = completion = 0
    cached: int | None = None
    seconds = 0.0
    dirs = sorted(d for d in Path(traces_root).iterdir() if d.is_dir()) if Path(traces_root).is_dir() else []
    for d in dirs:
        try:
            manifest = json.loads((d / "manifest.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            manifest = {}
        shas.add(str(manifest.get("harness_source_sha") or ""))
        if isinstance(manifest.get("guards"), dict):
            manifest_guards = manifest_guards or manifest["guards"]
        for r in _trace_rows(d):
            kind = r.get("type")
            if kind == "process_start":
                shas.add(str(r.get("harness_source_sha") or ""))
                if isinstance(r.get("guards"), dict):
                    start_guards = start_guards or r["guards"]
            elif kind == "request" and r.get("agent", "lead") == "lead":
                model = model or str(r.get("model") or "")
                if isinstance(r.get("guards"), dict) and not guards:
                    guards = r["guards"]
            elif kind == "model_call":
                calls += 1
                usage = r.get("usage") or {}
                prompt += int(usage.get("prompt_tokens") or 0)
                completion += int(usage.get("completion_tokens") or 0)
                if "cached_tokens" in usage:
                    cached = (cached or 0) + int(usage.get("cached_tokens") or 0)
                seconds += float(r.get("duration_s") or 0)
    return {"harness_source_sha": ",".join(sorted(shas - {""})), "model": model, "guards": guards or start_guards or manifest_guards,
            "model_calls": calls, "prompt_tokens": prompt, "completion_tokens": completion, "cached_tokens": cached,
            "model_seconds": round(seconds, 3)}


# --------------------------------------------------------------------------- cleanup registry

def write_state(path: Path, state: dict) -> None:
    """Atomic: a crash mid-write leaves the previous state, never a truncated file. Records the owning harness pid."""
    path = Path(path)
    state = {**state, "owner_pid": state.get("owner_pid", os.getpid())}
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(state, indent=1), encoding="utf-8")
    os.replace(tmp, path)


def is_harness_temp_root(root: Path) -> bool:
    """True only for a folder this harness creates: a direct child of the system temp directory named vg-*."""
    root = Path(root)
    try:
        return root.name.startswith("vg-") and root.resolve().parent == Path(tempfile.gettempdir()).resolve()
    except OSError:
        return False


def _cmdline(pid: int) -> str | None:
    """Command line of a live process, or None when it is gone or cannot be read."""
    try:
        if IS_WINDOWS:
            p = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command",
                                f'(Get-CimInstance Win32_Process -Filter "ProcessId={int(pid)}").CommandLine'],
                               capture_output=True, text=True, encoding="utf-8", errors="replace",
                               stdin=subprocess.DEVNULL, timeout=30)
            cmdline = p.stdout.strip()
        else:
            cmdline = Path(f"/proc/{int(pid)}/cmdline").read_bytes().replace(b"\0", b" ").decode("utf-8", "replace")
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    return cmdline or None


def _pid_runs_in(pid: int, root: Path) -> bool:
    """True when the command line of the process names the temp root. A pid can be reused by an unrelated
    process after a crash, so the name alone is not enough. When the command line cannot be read: False."""
    cmdline = _cmdline(pid)
    return bool(cmdline) and str(root).lower() in cmdline.lower()


def owner_alive(state: dict) -> bool:
    """True when the harness process that wrote the state is still running (its pid runs verify_giga.py).
    Such a run is live, not crashed, and `cleanup --all` must leave it alone."""
    pid = state.get("owner_pid")
    if not pid or int(pid) == os.getpid():
        return False
    cmdline = _cmdline(int(pid))
    return bool(cmdline) and "verify_giga" in cmdline


def cleanup_state(state_path: Path) -> dict:
    """Kill the recorded child tree (only a pid this harness started, and only if its command line still names
    the temp root), remove the temp root (only a vg-* folder in the system temp directory), mark the state done.
    The evidence folder is never touched."""
    state_path = Path(state_path)
    try:
        st = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"state": str(state_path), "error": "unreadable"}
    result = {"state": str(state_path), "killed": False, "removed_root": None}
    pid, root = st.get("pid"), st.get("temp_root")
    if root and not is_harness_temp_root(Path(root)):
        # The state file points somewhere else (edited or damaged): kill nothing and remove nothing.
        result["error"] = "temp_root is not a vg-* folder in the system temp directory; nothing was removed"
        return result
    if st.get("status") == "running" and pid and root and _pid_runs_in(int(pid), Path(root)):
        kill_tree(int(pid))
        result["killed"] = True
    if root:
        rmtree(Path(root))
        result["removed_root"] = not Path(root).exists()
    # "done" only when nothing is left; a leftover stays visible to the next `cleanup --all`
    st["status"] = "done" if not root or result["removed_root"] else "leftover"
    write_state(state_path, st)
    return result
