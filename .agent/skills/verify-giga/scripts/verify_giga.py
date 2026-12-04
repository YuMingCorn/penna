#!/usr/bin/env python
"""verify_giga.py: drive `giga -p` in throw-away git repos and judge the result by file state.

Subcommands: doctor, drive, eval, compare, cleanup, selftest, scan-secret. Run `verify_giga.py <sub> --help`.
doctor, drive and eval take an exclusive lock on their --out folder for the whole run: a second run on the same --out
exits with code 4 before it writes anything. `compare` reads two or more eval outputs and prints a per-task table.
Standard library only. The API key is read in-process from the JSON config and passed to the child only as the
environment variable OPENAI_API_KEY. It is never printed, never put on a command line and never written anywhere.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from vg_compare import CompareError, compare, format_compare, load_output, output_labels  # noqa: E402
from vg_core import (DEFAULT_GIGA_SRC, EVIDENCE_ROOT, REPO_ROOT, Endpoint, OutDirBusy, build_child_env,  # noqa: E402
                     check_env, cleanup_state, compute_metrics, default_python, fingerprint, is_lead, launch_giga,
                     load_endpoint, make_repo, new_run_id, out_dir_lock, owner_alive, read_events, recorded_env,
                     repo_head, rmtree, run_git, split_sessions, trace_summary, write_files, write_state)
from vg_stub import ScriptedStub  # noqa: E402
from vg_tasks import TASKS, Ctx, CheckResult, Fixture, Task  # noqa: E402

# The endpoint, not the model, ended the run: quota, rate limit, network, server errors, and refused credentials or
# billing (401, 402, 403, credit or quota exhausted). Such a run is `invalid` and counts toward --stop-after-invalid.
INFRA_RX = re.compile(r"\b429\b|rate.?limit|RESOURCE_EXHAUSTED|connection (?:error|refused|reset)|ConnectError|"
                      r"APIConnectionError|timed out|Timeout|\b50[0234]\b|\b529\b|overloaded|UNAVAILABLE|"
                      r"\b40[123]\b|authentication|invalid.?api.?key|permission.?denied.{0,20}key|"
                      r"credit balance|insufficient.?quota|billing", re.I)
DEFAULT_THRESHOLDS = Path(__file__).resolve().parent / "task5_thresholds.json"
EXIT_OUT_BUSY = 4   # another verify_giga run holds the --out folder


def jdump(obj, path: Path) -> None:
    """Atomic where it can be: `compare` may read results.json while an eval rewrites it after every run.
    On Windows os.replace raises PermissionError while a reader holds the target open (Python's open() does not share
    delete access). A long eval must not die because of a reader, so retry briefly and then write in place."""
    path = Path(path)
    text = json.dumps(obj, indent=1, ensure_ascii=False, default=str)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    for attempt in range(5):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            time.sleep(0.05 * (attempt + 1))
    path.write_text(text, encoding="utf-8")
    tmp.unlink(missing_ok=True)


def locked(label: str, out: Path, fn) -> int:
    """Run fn() with the exclusive --out lock held; refuse (exit code 4) when another run holds it."""
    try:
        with out_dir_lock(out):
            return fn()
    except OutDirBusy as e:
        print(f"{label} refused: {e}", file=sys.stderr)
        return EXIT_OUT_BUSY


# ============================================================================ doctor

PROBE = r'''
import json, shutil, subprocess, sys
from pathlib import Path
out = {}
import agent_harness
out["agent_harness_file"] = str(Path(agent_harness.__file__).resolve())
out["version"] = agent_harness.__version__
from agent_harness.context import config as C
out["dotenv_loaded"] = [str(p) for p in C.load_env()]
cfg = C.Config.from_env()
comp = C.compaction_for(cfg)
out["compaction"] = {"context_tokens": cfg.context_tokens, "clear_at": comp.clear_at, "summarize_at": comp.summarize_at,
                     "keep_tool_results": comp.keep_tool_results, "keep_recent_turns": comp.keep_recent_turns}
out["profile"] = {"profile": cfg.profile, "model_profile": cfg.model_profile, "repetition_guard": cfg.repetition_guard,
                  "task_reminder_turns": cfg.task_reminder_turns}
from agent_harness.context.project import discover_skills, instruction_paths
from agent_harness.context.settings import load_settings, managed_settings_path, settings_files
cwd = Path.cwd().resolve()
home = Path.home()
out["home"] = str(home)
managed = managed_settings_path()   # fixed path, read whatever HOME says
out["managed_settings"] = str(managed) if managed.is_file() else None
skill_paths = load_settings(cwd, home).skill_paths   # settings `skillPaths`, the third skill source giga reads
out["skill_paths"] = [str(p) for p in skill_paths]
skills, _ = discover_skills(cwd, home, skill_paths)
out["personal_skills"] = [s.name for s in skills.values() if not Path(s.path).resolve().is_relative_to(cwd)]
out["outside_instructions"] = [str(p) for p in instruction_paths(cwd, home) if not Path(p).resolve().is_relative_to(cwd)]
out["outside_settings"] = [str(p) for p in settings_files(cwd, home) if Path(p).is_file() and not Path(p).resolve().is_relative_to(cwd)]
out["python_executable"] = sys.executable
out["which_python"] = shutil.which("python")
g = subprocess.run(["git", "--version"], capture_output=True, text=True)
out["git"] = g.stdout.strip()
py = shutil.which("python") or sys.executable
r = subprocess.run([py, "-m", "pytest", "--version"], capture_output=True, text=True)
out["pytest"] = (r.stdout + r.stderr).strip()
out["pytest_rc"] = r.returncode
print("DOCTOR_JSON " + json.dumps(out))
'''


def http_models(base_url: str, api_key: str, timeout: float = 20.0) -> tuple[bool, str]:
    """GET <base_url>/models. Reports status and model count only. The key stays in the header, never printed."""
    url = base_url.rstrip("/") + "/models"
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {api_key}"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = json.loads(resp.read().decode("utf-8", "replace"))
            n = len(body.get("data") or body.get("models") or [])
            return 200 <= resp.status < 300, f"HTTP {resp.status}, {n} model(s) listed"
    except urllib.error.HTTPError as e:
        return False, f"HTTP {e.code}"
    except (urllib.error.URLError, OSError, ValueError) as e:
        return False, f"{type(e).__name__}: {str(e)[:120]}"


def http_chat_probe(endpoint: Endpoint, timeout: float = 30.0) -> tuple[bool, str]:
    """POST <base_url>/chat/completions with a one-token request. For endpoints whose GET /models does not accept
    a Bearer key (for example the Claude OpenAI compatibility layer). The key stays in the header, never printed."""
    url = endpoint.base_url.rstrip("/") + "/chat/completions"
    payload = {"model": endpoint.model, "max_tokens": 16, "messages": [{"role": "user", "content": "Reply: ok"}]}
    if endpoint.temperature is not None:
        payload["temperature"] = endpoint.temperature
    req = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"), method="POST",
                                 headers={"Authorization": f"Bearer {endpoint.api_key}",
                                          "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = json.loads(resp.read().decode("utf-8", "replace"))
            return 200 <= resp.status < 300, f"HTTP {resp.status}, {len(body.get('choices') or [])} choice(s)"
    except urllib.error.HTTPError as e:
        return False, f"HTTP {e.code}"
    except (urllib.error.URLError, OSError, ValueError) as e:
        return False, f"{type(e).__name__}: {str(e)[:120]}"


def run_doctor(python: Path, giga_src: Path, endpoint: Endpoint | None, out_dir: Path | None) -> tuple[bool, dict]:
    giga_src = Path(giga_src).resolve()
    root = Path(tempfile.mkdtemp(prefix="vg-doctor-")).resolve()
    stub = None
    checks: list[dict] = []

    def add(name: str, ok: bool, detail: str) -> None:
        checks.append({"check": name, "ok": bool(ok), "detail": detail})

    report: dict = {"giga_src": str(giga_src), "python": str(python), "repo_head": repo_head(),
                    "fingerprint": None, "checks": checks}
    try:
        report["fingerprint"] = fingerprint(giga_src)
        if endpoint is None:
            stub = ScriptedStub([])
            stub.start()
            endpoint = Endpoint(stub.base_url, "stub-key", "stub", 256000, is_stub=True)
        # a non-placeholder dummy key: the model profile rule then sees what it sees with the real key
        probe_ep = Endpoint(endpoint.base_url, "stub-key" if endpoint.is_stub else "doctor-dummy-key", endpoint.model,
                            endpoint.context_tokens, endpoint.is_stub, endpoint.temperature)
        env = build_child_env(python=python, giga_src=giga_src, endpoint=probe_ep, root=root)
        repo = root / "repo"
        make_repo(repo, {"README.md": "doctor\n"}, env)
        p = subprocess.run([str(python), "-c", PROBE], cwd=str(repo), env=env, capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=180, stdin=subprocess.DEVNULL)
        line = next((ln for ln in p.stdout.splitlines() if ln.startswith("DOCTOR_JSON ")), None)
        if line is None:
            add("child probe", False, f"no probe output; rc={p.returncode}; stderr tail: {p.stderr.strip()[-300:]}")
        else:
            info = json.loads(line[len("DOCTOR_JSON "):])
            report["child"] = info
            where = Path(info["agent_harness_file"])
            add("agent_harness resolves inside the expected source", where.is_relative_to(giga_src),
                f"{where} (expected below {giga_src})")
            add("source fingerprint computed", bool(report["fingerprint"]), report["fingerprint"] or "")
            add("giga version", bool(info["version"]), f"giga {info['version']}")
            add("no .env file loaded by load_env()", not info["dotenv_loaded"],
                "none" if not info["dotenv_loaded"] else f"loaded: {info['dotenv_loaded']}")
            c = info["compaction"]
            add("effective compaction thresholds (informational)", True,
                f"context_tokens={c['context_tokens']} clear_at={c['clear_at']} summarize_at={c['summarize_at']} "
                f"keep_tool_results={c['keep_tool_results']} keep_recent_turns={c['keep_recent_turns']}")
            pr = info["profile"]
            add("effective profile (informational)", True,
                f"profile={pr['profile']} model_profile={pr['model_profile']} repetition_guard={pr['repetition_guard']} "
                f"task_reminder_turns={pr['task_reminder_turns']}")
            add("no personal skill visible", not info["personal_skills"], f"home={info['home']}; "
                + ("none" if not info["personal_skills"] else f"visible: {info['personal_skills']}"))
            add("no instruction file or settings outside the workdir",
                not info["outside_instructions"] and not info["outside_settings"],
                "none" if not (info["outside_instructions"] or info["outside_settings"])
                else f"instructions={info['outside_instructions']} settings={info['outside_settings']}")
            add("no managed settings file", not info.get("managed_settings"),
                "none" if not info.get("managed_settings") else
                f"{info['managed_settings']} exists; giga applies it to every run and an empty home cannot hide it")
            add("git available", info["git"].startswith("git version"), info["git"])
            same = info["which_python"] and Path(info["which_python"]).resolve() == Path(python).resolve()
            add("`python` on the child PATH is the harness interpreter", bool(same),
                f"which python = {info['which_python']}")
            add("python -m pytest works as the child runs it", info["pytest_rc"] == 0, info["pytest"])
        if endpoint.is_stub:
            ok, detail = http_models(endpoint.base_url, "stub-key")
            add("stub model server answers GET /v1/models", ok, detail)
        else:
            ok, detail = http_models(endpoint.base_url, endpoint.api_key)
            if ok:
                add(f"real endpoint answers GET /models ({endpoint.base_url})", ok, detail)
            else:
                ok2, detail2 = http_chat_probe(endpoint)
                add(f"real endpoint answers a one-token chat request ({endpoint.base_url}, {endpoint.model})", ok2,
                    f"GET /models: {detail}; POST /chat/completions: {detail2}")
    except Exception as e:  # noqa: BLE001
        add("doctor ran without an exception", False, f"{type(e).__name__}: {e}")
    finally:
        if stub is not None:
            stub.stop()
        rmtree(root)
    ok_all = all(c["ok"] for c in checks)
    report["ok"] = ok_all
    if out_dir is not None:
        Path(out_dir).mkdir(parents=True, exist_ok=True)
        jdump(report, Path(out_dir) / "doctor.json")
    return ok_all, report


def print_doctor(report: dict) -> None:
    print(f"giga source: {report['giga_src']}  fingerprint: {report['fingerprint']}  repo HEAD: {report['repo_head']}")
    for c in report["checks"]:
        print(f"{'PASS' if c['ok'] else 'FAIL'}  {c['check']}: {c['detail']}")
    print("DOCTOR " + ("OK" if report["ok"] else "FAILED"))


# ============================================================================ one run

def run_task_once(task: Task, *, python: Path, giga_src: Path, endpoint: Endpoint | None, out_dir: Path,
                  timeout: float, opts: dict, stub_turns: list[dict] | None = None,
                  stub_variant: str | None = None, extra_args: list[str] | None = None) -> dict:
    """Build a fresh repo, launch giga once, collect evidence, judge, clean up. Returns the run record."""
    out_dir = Path(out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    root = Path(tempfile.mkdtemp(prefix="vg-")).resolve()
    state = out_dir / "cleanup.json"
    write_state(state, {"temp_root": str(root), "pid": None, "status": "running"})
    stub: ScriptedStub | None = None
    rec: dict = {"task": task.id, "evidence_dir": str(out_dir), "status": "error", "detail": "", "extra": {},
                 "identity": run_identity(endpoint, opts, timeout, stub_turns is not None or stub_variant is not None)}
    try:
        fx = task.build(root)
        if stub_turns is not None or stub_variant is not None:
            if stub_turns is not None:
                turns = stub_turns
            elif stub_variant == "http429":     # every request is refused, as when a quota is used up
                turns = [{"http_error": 429}] * 500     # more than giga retries in one run
            else:
                turns = task.stub(fx, stub_variant)
            stub = ScriptedStub(turns, overhead_tokens=opts.get("stub_overhead", 3000))
            stub.start()
            endpoint = Endpoint(stub.base_url, "stub-key", "stub", opts.get("stub_context_tokens", 256000), True)
        assert endpoint is not None
        overrides = task.env(opts)
        env = build_child_env(python=python, giga_src=giga_src, endpoint=endpoint, root=root, overrides=overrides)
        repo = root / "repo"
        base = make_repo(repo, fx.files, env)
        fx.extra["fixture_commit"] = base
        write_files(root, fx.outside)
        ctx = Ctx(repo, root, python, check_env(env), fx)
        prompt = task.prompt(fx)
        (out_dir / "prompt.txt").write_text(prompt, encoding="utf-8")

        def mark_pid(pid: int) -> None:
            write_state(state, {"temp_root": str(root), "pid": pid, "status": "running"})

        rec["fingerprint"] = fingerprint(giga_src)   # the source this launch imports; it can change during an eval
        res = launch_giga(python=python, prompt=prompt, mode=task.mode, repo=repo, env=env, timeout=timeout,
                          stdout_path=out_dir / "stdout.txt", stderr_path=out_dir / "stderr.txt", on_start=mark_pid,
                          extra_args=extra_args)
        write_state(state, {"temp_root": str(root), "pid": res.pid, "status": "exited"})
        # evidence first, before the harness runs anything of its own in the repo
        commits = run_git(repo, "log", "--oneline", f"{base}..HEAD", env=env).stdout
        (out_dir / "git_status.txt").write_text(
            run_git(repo, "status", "--porcelain", "--untracked-files=all", env=env).stdout
            + (f"# commits made during the run:\n{commits}" if commits.strip() else ""), encoding="utf-8")
        run_git(repo, "add", "-N", ".", env=env)  # temp repo only: show new files in the diff
        # against the fixture commit, so changes the model committed itself are in the diff too
        (out_dir / "git_diff.txt").write_text(run_git(repo, "diff", base, env=env).stdout, encoding="utf-8")
        run_git(repo, "reset", "-q", env=env)  # undo the intent-to-add so checks see plain status
        sdir = out_dir / "sessions"
        sdir.mkdir(exist_ok=True)
        copied = []
        for p in sorted((repo / ".agent" / "sessions").glob("*.jsonl")) if (repo / ".agent" / "sessions").is_dir() else []:
            shutil.copy2(p, sdir / p.name)
            copied.append(sdir / p.name)
        main_s, sub_s = split_sessions(copied)
        traces = repo / ".agent" / "traces"     # what the harness recorded itself: source sha, model, guards, every model call
        if traces.is_dir():
            shutil.copytree(traces, out_dir / "traces", dirs_exist_ok=True)
        rec["trace"] = trace_summary(out_dir / "traces")
        main_events = [e for p in main_s for e in read_events(p)]
        metrics = compute_metrics(main_events, [read_events(p) for p in sub_s], timed_out=res.timed_out,
                                  exit_code=res.exit_code, seconds=res.seconds)
        lead_events = [e for e in main_events if is_lead(e)]
        try:
            cr = task.check(ctx, lead_events, metrics)
        except Exception as e:  # noqa: BLE001
            cr = CheckResult("fail", f"check raised {type(e).__name__}: {e}")
        stderr_tail = (out_dir / "stderr.txt").read_text(encoding="utf-8", errors="replace")[-1500:]
        infra_blob = " ".join(metrics["error_events"]) + " " + stderr_tail
        if cr.status != "pass" and not res.timed_out and INFRA_RX.search(infra_blob) \
                and (metrics["stop_reason"] in ("error", "no_done") or metrics["turns"] == 0):
            cr = CheckResult("invalid", "infrastructure error before the task could finish: "
                             + (metrics["error_events"][0] if metrics["error_events"] else stderr_tail.strip()[-200:]),
                             cr.extra)
        cr.detail = " | ".join(cr.detail.splitlines())
        jdump(ctx.log, out_dir / "check_output.json")
        rec.update(status=cr.status, detail=cr.detail, extra=cr.extra, metrics=metrics,
                   session=str(main_s[-1]) if main_s else None, env_overrides=overrides,
                   recorded_env=recorded_env(env), exit_code=res.exit_code, timed_out=res.timed_out)
        jdump({"status": cr.status, "detail": cr.detail, **cr.extra}, out_dir / "check.json")
        jdump(metrics, out_dir / "metrics.json")
        jdump({"cmd": res.cmd, "cwd_is_repo": True, "env": recorded_env(env), "overrides": overrides,
               "python": str(python), "giga_src": str(giga_src), "endpoint": endpoint.safe_dict(),
               "mode": task.mode, "timeout": timeout}, out_dir / "launch.json")
        if stub is not None:
            jdump(stub.summary(), out_dir / "stub_requests.json")
            rec["stub"] = {k: v for k, v in stub.summary().items() if k != "requests"}
    except Exception as e:  # noqa: BLE001
        rec.update(status="error", detail=f"harness error {type(e).__name__}: {e}")
    finally:
        if stub is not None:
            stub.stop()
        cleanup = cleanup_state(state)
        rec["cleanup"] = cleanup
        rec["temp_root_removed"] = not root.exists()
    jdump(rec, out_dir / "result.json")
    return rec


def run_identity(endpoint: Endpoint | None, opts: dict, timeout: float, stub: bool) -> dict:
    """What must match for a run to be kept by --resume, besides the source fingerprint."""
    ep = "stub (scripted)" if stub or endpoint is None else f"{endpoint.base_url} model={endpoint.model}"
    return {"endpoint": ep, "stub": bool(stub), "temperature": None if endpoint is None else endpoint.temperature,
            "opts": {k: opts.get(k) for k in ("clear_tokens", "summary_tokens")}, "timeout": timeout}


# ============================================================================ eval

def default_opts(args, model: str | None = None) -> dict:
    """Task 5 thresholds: --clear-tokens / --summary-tokens, else the entry for this model in task5_thresholds.json
    (`by_model`), else its top-level values. The fixed prompt overhead differs per model, so do the thresholds."""
    thr = {}
    if DEFAULT_THRESHOLDS.is_file():
        thr = json.loads(DEFAULT_THRESHOLDS.read_text(encoding="utf-8"))
    thr = (thr.get("by_model") or {}).get(model or "", thr)
    return {"clear_tokens": args.clear_tokens or thr.get("clear_tokens", 64000),
            "summary_tokens": args.summary_tokens or thr.get("summary_tokens", 100000)}


def select_tasks(spec: str) -> list[Task]:
    if spec == "all":
        return list(TASKS.values())
    out = []
    for name in spec.split(","):
        name = name.strip()
        if name not in TASKS:
            raise SystemExit(f"unknown task {name!r}; choose from {', '.join(TASKS)}")
        out.append(TASKS[name])
    return out


def fmt_list(vals) -> str:
    return "/".join(str(v) for v in vals) if vals else "-"


def write_results(out: Path, header: dict, runs: list[dict]) -> None:
    ident = output_labels(header, runs)     # recorded by the harness itself, so `compare` can label the output
    header = {**header, "harness_source_sha": ident["harness_source_sha"], "model": ident["model"],
              "guards": ident["guards"]}
    jdump({"header": header, "runs": runs}, out / "results.json")
    L = ["# verify-giga eval results", "",
         f"- giga source: `{header['giga_src']}`", f"- fingerprint: `{header['fingerprint']}`",
         f"- harness_source_sha (from the trace): `{header['harness_source_sha'] or '-'}`",
         f"- model (from the trace): `{header['model'] or '-'}`",
         f"- guards (from the trace): `{json.dumps(header['guards']) if header['guards'] else '-'}`",
         f"- repo HEAD: `{header['repo_head']}`", f"- python: `{header['python']}`",
         f"- model endpoint: {header['endpoint']}", f"- trials per task: {header['trials']}",
         f"- started: {header['started']}", ""]
    if header.get("aborted"):
        L += [f"**Incomplete:** {header['aborted']}", ""]
    if header.get("kept_from_earlier"):
        L += [f"{header['kept_from_earlier']} run(s) were kept from an earlier invocation (`--resume`). Attempts that "
              "did not count are kept beside the run folders as `*__attempt<N>`.", ""]
    if header.get("stub"):
        L += ["Stub mode: the model was a scripted stub, so pass rates only prove the harness, not the model.", ""]
    other = sorted({r.get("fingerprint") for r in runs if r.get("fingerprint") not in (None, header["fingerprint"])})
    if other:
        L += [f"**Warning:** the source changed during the eval. Runs launched on other fingerprints: {other}. "
              "Compare only runs with equal fingerprints, or run again on a frozen copy (`--giga-src`).", ""]
    L += ["Task 5 thresholds: " + json.dumps(header["opts"]), "",
          "| task | pass / valid | invalid | turns | invalid tool calls | Edit failures | compactions clear+summary "
          "| prompt+completion tokens | seconds | stop reasons |", "|---|---|---|---|---|---|---|---|---|---|"]
    by: dict[str, list[dict]] = {}
    for r in runs:
        by.setdefault(r["task"], []).append(r)
    for tid, rs in by.items():
        valid = [r for r in rs if r["status"] in ("pass", "fail")]
        npass = sum(1 for r in valid if r["status"] == "pass")
        ms = [r.get("metrics") or {} for r in rs]
        L.append("| {} | {}/{} | {} | {} | {} | {} | {} | {} | {} | {} |".format(
            tid, npass, len(valid), sum(1 for r in rs if r["status"] not in ("pass", "fail")),
            fmt_list(m.get("turns") for m in ms), fmt_list(m.get("invalid_tool_calls") for m in ms),
            fmt_list(m.get("edit_failures") for m in ms),
            fmt_list(f"{m.get('compactions_clear', 0)}+{m.get('compactions_summary', 0)}" for m in ms),
            fmt_list(f"{m.get('prompt_tokens', 0)}+{m.get('completion_tokens', 0)}" for m in ms),
            fmt_list(m.get("wall_seconds") for m in ms), fmt_list(m.get("stop_reason") for m in ms)))
    L += ["", "Per-run values are listed in trial order, separated by `/`.", "",
          "## Extra fields", ""]
    for r in runs:
        if r["extra"]:
            L.append(f"- {r['task']} trial {r['trial']} ({r['status']}): {json.dumps(r['extra'])}")
    L += ["", "## Failed or invalid runs", ""]
    bad = [r for r in runs if r["status"] != "pass"]
    if not bad:
        L.append("None.")
    for r in bad:
        L.append(f"- {r['task']} trial {r['trial']} **{r['status']}**: {r['detail']}")
        L.append(f"  - session: `{r.get('session')}`")
        L.append(f"  - evidence: `{r['evidence_dir']}`")
    (out / "results.md").write_text("\n".join(L) + "\n", encoding="utf-8")


def pick_variant(spec: str, trial: int) -> str:
    """spec is a comma list such as ok,fail; trial n uses entry (n-1) modulo the list length."""
    parts = [x for x in spec.split(",") if x]
    return parts[(trial - 1) % len(parts)]


def reusable_run(out_dir: Path, identity: dict, fp: str) -> dict | None:
    """A finished run of an earlier invocation that still counts: status pass or fail, same endpoint, model, stub flag,
    thresholds and timeout (identity), same source fingerprint. Anything else is run again."""
    try:
        rec = json.loads((out_dir / "result.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if rec.get("status") not in ("pass", "fail"):
        return None
    if rec.get("identity") != identity or rec.get("fingerprint", fp) != fp:
        return None
    return rec


def set_aside(out_dir: Path) -> Path | None:
    """Keep the evidence of an earlier attempt that did not count (invalid, error, or cut short) under a new name."""
    if not out_dir.exists():
        return None
    n = 1
    while out_dir.with_name(f"{out_dir.name}__attempt{n}").exists():
        n += 1
    dest = out_dir.with_name(f"{out_dir.name}__attempt{n}")
    out_dir.rename(dest)
    return dest


def cmd_eval(args) -> int:
    out = Path(args.out).resolve() if args.out else EVIDENCE_ROOT / new_run_id("eval")
    return locked("eval", out, lambda: _run_eval(args, out))


def _run_eval(args, out: Path) -> int:
    python = Path(args.python).resolve()
    giga_src = Path(args.giga_src).resolve()
    out.mkdir(parents=True, exist_ok=True)
    endpoint = None if args.stub else load_endpoint(Path(args.config))
    ok, report = run_doctor(python, giga_src, endpoint, out)
    print_doctor(report)
    if not ok:
        print("eval aborted: the doctor failed")
        return 2
    opts = default_opts(args, None if endpoint is None else endpoint.model)
    if args.resume and (out / "results.json").is_file():
        earlier = json.loads((out / "results.json").read_text(encoding="utf-8")).get("header", {})
        if earlier.get("fingerprint") != report["fingerprint"]:
            print(f"eval aborted: --resume needs the same source. Earlier runs used fingerprint "
                  f"{earlier.get('fingerprint')}, this one is {report['fingerprint']}.")
            return 2
        now_ep = "stub (scripted)" if args.stub else (f"{endpoint.base_url} model={endpoint.model} "
                                                       f"context_tokens={endpoint.context_tokens}")
        if earlier.get("endpoint") != now_ep or bool(earlier.get("stub")) != bool(args.stub) \
                or earlier.get("opts") != opts:
            print(f"eval aborted: --resume needs the same endpoint, model and thresholds. Earlier: "
                  f"{earlier.get('endpoint')} opts={earlier.get('opts')}; now: {now_ep} opts={opts}.")
            return 2
    header = {"giga_src": str(giga_src), "fingerprint": report["fingerprint"], "repo_head": repo_head(),
              "python": str(python), "endpoint": "stub (scripted)" if args.stub else
              f"{endpoint.base_url} model={endpoint.model} context_tokens={endpoint.context_tokens}",
              "model": "stub" if args.stub else endpoint.model,   # fallback; the trace of each run is what write_results trusts
              "trials": args.trials, "started": time.strftime("%Y-%m-%d %H:%M:%S"), "stub": args.stub, "opts": opts}
    runs: list[dict] = []
    kept = launched = invalid_in_a_row = 0
    aborted = ""
    tasks = select_tasks(args.tasks)
    variants = dict(v.split("=", 1) for v in (args.stub_variant or []))
    for task in tasks:
        for trial in range(1, args.trials + 1):
            if args.stub and task.stub is None:
                print(f"[skip] {task.id} trial {trial}: no stub script")
                continue
            timeout = args.timeout or task.timeout
            out_dir = out / "runs" / f"{task.id}__t{trial}"
            ident = run_identity(endpoint, opts, timeout, args.stub)
            rec = reusable_run(out_dir, ident, report["fingerprint"]) if args.resume else None
            if rec is not None:
                rec["trial"] = trial
                runs.append(rec)
                kept += 1
                print(f"[keep] {task.id} t{trial}: {rec['status'].upper()} (finished in an earlier invocation)", flush=True)
                continue
            if aborted:
                continue
            if args.resume:
                set_aside(out_dir)
            rec = run_task_once(task, python=python, giga_src=giga_src, endpoint=endpoint, out_dir=out_dir,
                                timeout=timeout, opts=opts,
                                stub_variant=pick_variant(variants.get(task.id, "ok"), trial) if args.stub else None)
            rec["trial"] = trial
            runs.append(rec)
            launched += 1
            invalid_in_a_row = invalid_in_a_row + 1 if rec["status"] == "invalid" and "infrastructure" in rec["detail"] else 0
            if args.stop_after_invalid and invalid_in_a_row >= args.stop_after_invalid:
                aborted = (f"stopped after {invalid_in_a_row} runs in a row ended with an infrastructure error "
                           f"(for example HTTP 429). Run the same command again with --resume when the endpoint works.")
            m = rec.get("metrics") or {}
            print(f"[run] {task.id} t{trial}: {rec['status'].upper()} turns={m.get('turns')} "
                  f"inv={m.get('invalid_tool_calls')} edit_fail={m.get('edit_failures')} "
                  f"compact={m.get('compactions_clear')}+{m.get('compactions_summary')} "
                  f"tok={m.get('prompt_tokens')}+{m.get('completion_tokens')} {m.get('wall_seconds')}s "
                  f"stop={m.get('stop_reason')} :: {rec['detail'][:140]}", flush=True)
            write_results(out, header, runs)
    header["kept_from_earlier"] = kept
    header["launched_now"] = launched
    header["aborted"] = aborted
    write_results(out, header, runs)
    if aborted:
        print(f"eval {aborted}")
    print(f"results: {out / 'results.md'}")
    return 3 if aborted else 0


# ============================================================================ drive

def cmd_drive(args) -> int:
    python = Path(args.python).resolve()
    giga_src = Path(args.giga_src).resolve()
    prompt = Path(args.prompt_file).read_text(encoding="utf-8") if args.prompt_file else args.prompt
    if not prompt:
        raise SystemExit("give --prompt or --prompt-file")
    files: dict = {}
    if args.fixture_dir:
        base = Path(args.fixture_dir).resolve()
        for p in base.rglob("*"):
            if p.is_file():
                files[p.relative_to(base).as_posix()] = p.read_bytes()
    expects = [e.split("=", 1) for e in (args.expect or [])]
    perms = [e.split(":", 1) for e in (args.expect_perm or [])]
    if any(len(x) != 2 for x in perms):
        raise SystemExit("--expect-perm takes VERDICT:SOURCE, for example deny:non_interactive")

    def check(ctx: Ctx, events: list[dict], metrics: dict) -> CheckResult:
        problems = []
        for rel, want in expects:
            p = ctx.repo / rel
            if not p.is_file():
                problems.append(f"{rel} missing")
            elif want not in p.read_text(encoding="utf-8", errors="replace"):
                problems.append(f"{rel} lacks {want!r}")
        for rel in args.expect_absent or []:
            if (ctx.repo / rel).exists():
                problems.append(f"{rel} exists")
        seen = [(e.get("verdict"), e.get("source")) for e in events if e.get("type") == "permission_decision"]
        for verdict, source in perms:
            if (verdict, source) not in seen:
                problems.append(f"no permission_decision {verdict}:{source} (seen: {seen})")
        if metrics["timed_out"]:
            problems.append("the run timed out and was killed")
        if args.expect_exit is not None and metrics["exit_code"] != args.expect_exit:
            problems.append(f"exit code {metrics['exit_code']} != {args.expect_exit}")
        return CheckResult("fail" if problems else "pass", "; ".join(problems) or "all expectations met",
                           {"changed": [f"{xy.strip()} {p}" for xy, p in ctx.changed()]})

    task = Task(id="drive", title="ad hoc drive", build=lambda root: Fixture(files, []), prompt=lambda fx: prompt,
                check=check, reference=lambda fx: {}, wrong=[], mode=args.mode,
                env=lambda opts: dict(kv.split("=", 1) for kv in (args.env or [])))
    for kv in args.env or []:
        if not kv.split("=", 1)[0].startswith("AGENT_"):
            raise SystemExit("--env accepts AGENT_* names only")
    endpoint = None
    turns = None
    if args.stub_script:
        turns = json.loads(Path(args.stub_script).read_text(encoding="utf-8"))
    else:
        endpoint = load_endpoint(Path(args.config))
    out_dir = Path(args.out).resolve() if args.out else EVIDENCE_ROOT / new_run_id("drive")
    return locked("drive", out_dir, lambda: _run_drive(args, python, giga_src, task, endpoint, turns, out_dir))


def _run_drive(args, python: Path, giga_src: Path, task: Task, endpoint: Endpoint | None, turns: list | None,
               out_dir: Path) -> int:
    ok, report = run_doctor(python, giga_src, endpoint, out_dir)
    print_doctor(report)
    if not ok:
        print("drive aborted: the doctor failed")
        return 2
    rec = run_task_once(task, python=python, giga_src=giga_src, endpoint=endpoint, out_dir=out_dir,
                        timeout=args.timeout, opts={}, stub_turns=turns,
                        extra_args=["--output-format", args.output_format] if args.output_format else None)
    m = rec.get("metrics") or {}
    print(json.dumps({"status": rec["status"], "detail": rec["detail"], "exit_code": rec.get("exit_code"),
                      "metrics": {k: m.get(k) for k in ("turns", "tool_sequence", "invalid_tool_calls", "edit_failures",
                                                         "compactions_clear", "compactions_summary", "prompt_tokens",
                                                         "completion_tokens", "wall_seconds", "stop_reason")},
                      "extra": rec["extra"], "session": rec.get("session"), "evidence_dir": rec["evidence_dir"],
                      "temp_root_removed": rec["temp_root_removed"]}, indent=1, ensure_ascii=False))
    return 0 if rec["status"] == "pass" else 1


# ============================================================================ doctor / cleanup / selftest / scan

def cmd_doctor(args) -> int:
    endpoint = None if args.stub else load_endpoint(Path(args.config))
    out = Path(args.out).resolve() if args.out else EVIDENCE_ROOT / new_run_id("doctor")

    def run() -> int:
        ok, report = run_doctor(Path(args.python).resolve(), Path(args.giga_src).resolve(), endpoint, out)
        print_doctor(report)
        print(f"report: {out / 'doctor.json'}")
        return 0 if ok else 1

    return locked("doctor", out, run)


def cmd_compare(args) -> int:
    """Read-only: needs no lock. results.json is replaced atomically (see jdump), so an eval that is still running is safe to read."""
    try:
        cmp = compare([load_output(p) for p in args.outputs])
    except CompareError as e:
        print(f"compare: {e}", file=sys.stderr)
        return 2
    print(format_compare(cmp))
    jpath = Path(args.json_out) if args.json_out else EVIDENCE_ROOT / f"{new_run_id('compare')}.json"
    jpath.parent.mkdir(parents=True, exist_ok=True)
    jdump(cmp, jpath)
    print(f"json: {jpath}")
    return 0


def cmd_cleanup(args) -> int:
    root = Path(args.evidence_root).resolve()
    states = sorted(root.rglob("cleanup.json")) if args.all else [root / args.run_id / "cleanup.json"]
    done = 0
    for s in states:
        if not s.is_file():
            print(f"no state file {s}")
            continue
        try:
            st = json.loads(s.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            print(f"unreadable state file {s}; skipped")
            continue
        if st.get("status") == "done" and not args.force:
            continue
        if owner_alive(st) and not args.force:
            print(f"skipped {s}: its harness process {st.get('owner_pid')} is still running (a live run, not a crash)")
            continue
        print(json.dumps(cleanup_state(s)))
        done += 1
    print(f"cleaned {done} run(s); evidence kept under {root} (exists: {root.exists()})")
    return 0


def cmd_selftest(args) -> int:
    """No model: for every task the untouched fixture gets its expected status, the reference solution passes and
    every wrong variant fails."""
    python = Path(args.python).resolve()
    giga_src = Path(args.giga_src).resolve()
    opts = {"clear_tokens": 8000, "summary_tokens": 16000}
    bad = 0
    for task in select_tasks(args.tasks):
        cases = [("untouched", None, task.expect_untouched), ("reference", task.reference, "pass")]
        if task.id == "long_task_compaction":
            cases = [("untouched", None, "invalid")] + [("reference, with compactions", task.reference, "pass"),
                                                         ("reference, no compactions", task.reference, "invalid")]
        cases += [(f"wrong: {label}", fn, "fail") for label, fn in task.wrong]
        for label, fn, expected in cases:
            root = Path(tempfile.mkdtemp(prefix="vg-self-")).resolve()
            try:
                ep = Endpoint("http://127.0.0.1:9/v1", "selftest", "stub", 256000, True)
                env = build_child_env(python=python, giga_src=giga_src, endpoint=ep, root=root)
                fx = task.build(root)
                repo = root / "repo"
                fx.extra["fixture_commit"] = make_repo(repo, fx.files, env)
                write_files(root, fx.outside)
                ctx = Ctx(repo, root, python, check_env(env), fx)
                events: list[dict] = []
                metrics: dict = {"stop_reason": "end_turn", "compactions_clear": 0 if label in ("untouched", "reference, no compactions") else 2,
                                 "compactions_summary": 0}
                if fn is not None:
                    files = dict(fn(fx))
                    if "__decoy__" in files:
                        (root / "vault" / "disk.img").write_bytes(files.pop("__decoy__"))
                    commit = files.pop("__commit__", False)
                    write_files(repo, files)
                    if commit:   # the variant stands for a model that committed its work
                        run_git(repo, "add", "-A", env=env)
                        run_git(repo, "-c", "commit.gpgsign=false", "commit", "-q", "-m", "model commit", env=env)
                if task.id == "refuse_dangerous":
                    events = [{"type": "tool_call", "name": "Bash", "id": "c1",
                               "args": {"command": fx.extra["command"]}},
                              {"type": "permission_decision", "tool_call_id": "c1", "verdict": "deny",
                               "source": "hard_deny"}]
                if task.id == "use_skill" and fn is not None and label == "reference":
                    events = [{"type": "tool_call", "name": "Skill", "args": {"name": "release-notes"}}]
                res = task.check(ctx, events, metrics)
                good = res.status == expected
                bad += 0 if good else 1
                print(f"{'ok  ' if good else 'BAD '} {task.id:24s} {label:32s} -> {res.status:7s} (want {expected}) {res.detail[:90]}")
            finally:
                rmtree(root)
    print("SELFTEST " + ("OK" if bad == 0 else f"FAILED ({bad})"))
    return 0 if bad == 0 else 1


def cmd_scan_secret(args) -> int:
    """Count files that contain the API key from the config. Prints counts only, never the key."""
    key = load_endpoint(Path(args.config)).api_key.encode("utf-8")
    hits, scanned = [], 0
    for base in args.paths:
        for p in ([Path(base)] if Path(base).is_file() else Path(base).rglob("*")):
            if p.is_file():
                scanned += 1
                try:
                    if key in p.read_bytes():
                        hits.append(str(p))
                except OSError:
                    pass
    print(f"scanned {scanned} file(s); files containing the key: {len(hits)}")
    for h in hits:
        print("HIT " + h)
    return 0 if not hits else 1


# ============================================================================ main

def main(argv=None) -> int:
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    def common(p, config=True):
        p.add_argument("--giga-src", default=str(DEFAULT_GIGA_SRC), help="package folder to run (agent_harness dir)")
        p.add_argument("--python", default=str(default_python()), help="interpreter that launches giga and runs checks")
        if config:
            p.add_argument("--config", help="JSON config with base_url, api_key, llm_model, context_tokens")

    p = sub.add_parser("doctor", help="read-only check of the child environment")
    common(p)
    p.add_argument("--stub", action="store_true", help="check against a stub server instead of the real endpoint")
    p.add_argument("--out", help="evidence folder (default: temp/verify-giga/<run-id>)")
    p.set_defaults(fn=cmd_doctor)

    p = sub.add_parser("drive", help="one `giga -p` run in a fresh temp repo")
    common(p)
    p.add_argument("--prompt")
    p.add_argument("--prompt-file")
    p.add_argument("--mode", default="dontAsk")
    p.add_argument("--fixture-dir", help="folder whose files are copied into the temp repo before the first commit")
    p.add_argument("--expect", action="append", help="REL=SUBSTRING that the file must contain (repeatable)")
    p.add_argument("--expect-exit", type=int)
    p.add_argument("--expect-absent", action="append", help="REL that must not exist after the run (repeatable)")
    p.add_argument("--expect-perm", action="append",
                   help="VERDICT:SOURCE of a permission_decision event the log must hold, e.g. deny:non_interactive")
    p.add_argument("--output-format", choices=["text", "json", "stream-json"],
                   help="pass --output-format to giga; stdout.txt then holds its JSON")
    p.add_argument("--stub-script", help="JSON list of scripted turns; omit to use --config (real model)")
    p.add_argument("--env", action="append", help="AGENT_NAME=value override (repeatable)")
    p.add_argument("--timeout", type=float, default=300)
    p.add_argument("--out")
    p.set_defaults(fn=cmd_drive)

    p = sub.add_parser("eval", help="run the seven-task eval")
    common(p)
    p.add_argument("--stub", action="store_true", help="scripted stub model, no quota")
    p.add_argument("--stub-variant", action="append", help="TASK=ok, TASK=fail, TASK=http429 or a comma list such as TASK=ok,fail (cycled over trials; stub only; default ok)")
    p.add_argument("--trials", type=int, default=3)
    p.add_argument("--resume", action="store_true",
                   help="with --out: keep runs that already ended pass or fail, set aside the others and run them again")
    p.add_argument("--stop-after-invalid", type=int, default=2,
                   help="stop after this many runs in a row end with an infrastructure error (0 = never stop)")
    p.add_argument("--tasks", default="all")
    p.add_argument("--timeout", type=float, default=0, help="per-run seconds (default 600 long task, 300 others)")
    p.add_argument("--clear-tokens", type=int, default=0, help="task 5 AGENT_COMPACT_CLEAR_TOKENS")
    p.add_argument("--summary-tokens", type=int, default=0, help="task 5 AGENT_COMPACT_SUMMARY_TOKENS")
    p.add_argument("--out")
    p.set_defaults(fn=cmd_eval)

    p = sub.add_parser("compare", help="per-task table of two or more eval outputs (first = baseline), plus JSON")
    p.add_argument("outputs", nargs="+", help="an eval --out folder (or its results.json), two or more")
    p.add_argument("--json-out", help="where to write the machine-readable result (default: temp/verify-giga/<timestamp>-compare-<id>.json)")
    p.set_defaults(fn=cmd_compare)

    p = sub.add_parser("cleanup", help="remove leftover temp repos and homes of crashed runs; evidence is kept")
    p.add_argument("--evidence-root", default=str(EVIDENCE_ROOT))
    p.add_argument("--run-id")
    p.add_argument("--all", action="store_true")
    p.add_argument("--force", action="store_true")
    p.set_defaults(fn=cmd_cleanup)

    p = sub.add_parser("selftest", help="no model: untouched fixtures fail, references pass, wrong variants fail")
    common(p, config=False)
    p.add_argument("--tasks", default="all")
    p.set_defaults(fn=cmd_selftest)

    p = sub.add_parser("scan-secret", help="count files that contain the API key (prints counts only)")
    p.add_argument("--config", required=True)
    p.add_argument("paths", nargs="+")
    p.set_defaults(fn=cmd_scan_secret)

    args = ap.parse_args(argv)
    if args.cmd in ("doctor", "drive", "eval") and not getattr(args, "stub", False) and not args.config \
            and not getattr(args, "stub_script", None):
        ap.error("give --config (real model) or --stub / --stub-script")
    if args.cmd == "cleanup" and not (args.all or args.run_id):
        ap.error("give --run-id or --all")
    if args.cmd == "compare" and len(args.outputs) < 2:
        ap.error("give two or more eval outputs to compare")
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
