---
name: verify-giga
description: Prove how the giga coding-agent CLI (python -m agent_harness) behaves in single-shot mode (`giga -p`). Launches giga in throw-away git repos under non-interactive permission modes, judges each run by final file state or test results, copies the session log, and runs a seven-task eval that reports pass rate and process metrics (turns, invalid tool calls, Edit failures, compactions, tokens). Use it to verify a giga change, to compare two source trees, or to produce a baseline.
---

# verify-giga

You verify the giga CLI in `D:\Projects\agent_harness` (package `agent_harness`, CLI `giga`). The surface is single-shot mode: `python -m agent_harness -p <prompt> --trust --mode <mode> --workdir <repo>`. There is no server to keep alive. Every run is a new process in a new temp git repo with an empty home folder.

Read `features/README.md` first. It lists the baseline preconditions and one file per feature you can verify.

Set these once per shell (PowerShell shown; on POSIX use `.venv/bin/python` and forward slashes):

```powershell
$PY = "D:\Projects\agent_harness\.venv\Scripts\python.exe"
$VG = "D:\Projects\agent_harness\.agent\skills\verify-giga\scripts\verify_giga.py"
$CFG = "D:\Projects\agent_harness\eval.local.json"      # base_url, api_key, llm_model, context_tokens
```

Never print, copy or log the key in `$CFG`. The child holds it in its environment, so a model that runs `env` would copy it into the session log: run `scan-secret` (see Helpers) after every real-model run. Never pass it on a command line and never use giga's `--api-key` flag. The harness reads it in-process and gives it to the child only as the environment variable `OPENAI_API_KEY`.

## Launch

Launch is built into every subcommand, so there is nothing to install or start. Each run does this:

1. Create a folder `vg-*` under the system temp directory. It holds `repo/`, `home/` and `giga_home/`.
2. `git init` the repo, write the fixture files and a `.gitignore` (`.agent/`, `__pycache__/`, `.pytest_cache/`), make one commit.
3. Start the stub model server inside the harness process when you chose stub mode.
4. Run `<python> -m agent_harness -p <prompt> --trust --mode <mode> --workdir <repo>` with cwd = the repo and stdin closed.
5. Ready means the child exited. On timeout the harness kills the whole process tree it started, then collects evidence.

`--giga-src <dir>` picks the source tree. It must be the package folder (`...\agent_harness`). The harness sets `PYTHONPATH` to its parent. Default is the repo. The harness computes a fingerprint of that tree (first 16 hex digits of a sha256 over every `*.py` below the package except `tests/`, sorted by POSIX relative path, hashing `relpath, NUL, bytes, NUL`) and writes it with `git rev-parse HEAD` of the repo into every result. The repo changes while people work on it, so the fingerprint is the only reliable name of what you ran. A frozen copy of the source used for the first baseline has fingerprint `eccd7003b09264f2`.

Child environment (built by `vg_core.build_child_env`):

- Inherited `AGENT_*`, `OPENAI_*`, `GIGA_*`, `PYTHON*` and `PYTEST_*` variables are dropped. Then every behaviour-changing `AGENT_*` variable is pinned to the product default (listed in `vg_core.PINNED_DEFAULTS`). A task may override some; each result records its overrides. `AGENT_LANGUAGE` stays at its default `繁體中文`. Never pin a variable to an empty string.
- `OPENAI_BASE_URL`, `OPENAI_API_KEY`, `AGENT_MODEL`, `AGENT_CONTEXT_TOKENS` come from the config (or the stub). `GIGA_HOME` points at an empty folder.
- `USERPROFILE` and `HOME` point at an empty folder, so personal skills, memory, instructions and settings under the real home are invisible. This works: giga reads `Path.home()` and git gets its identity from `GIT_AUTHOR_*` and `GIT_COMMITTER_*`. The doctor still fails if any personal skill, outside instruction file or outside settings file is visible.
- `PYTHONUTF8=1`, `PYTHONIOENCODING=utf-8`, `PYTHONDONTWRITEBYTECODE=1`. The harness interpreter's folder is put first on `PATH`, so the model's own `python -m pytest` runs the same interpreter the harness uses.

## Doctor

Read-only. Run it before the first drive and after any failed drive. It also runs automatically at the start of `drive` and `eval`.

```powershell
& $PY $VG doctor --config $CFG --giga-src <package dir>      # real endpoint
& $PY $VG doctor --stub                                       # stub server, no quota
```

It runs a probe inside the child environment (cwd = a temp git repo) and prints PASS or FAIL per check, then `DOCTOR OK` or `DOCTOR FAILED`. The exit code is 1 when a check fails. Checks:

- `agent_harness.__file__` lies inside `--giga-src`.
- The source fingerprint and the giga version.
- `load_env()` loaded no `.env` file (it reads cwd upward, `GIGA_HOME`, and the package folder).
- The effective compaction thresholds (informational): `clear_at`, `summarize_at`, `keep_tool_results`, `keep_recent_turns`.
- No personal skill, outside instruction file or outside settings file is visible.
- `git --version`, and `python -m pytest --version` run through the child's `PATH`. `python` on `PATH` must be the harness interpreter.
- The endpoint answers: an in-process `GET <base_url>/models` for the real endpoint, or `GET /v1/models` on the stub. The key is never printed.

## Drive

`drive` runs one prompt end to end and judges it by expectations you state.

```powershell
# Stub model, scripted turns: a Write tool call, then a final text. No quota.
& $PY $VG drive --stub-script D:\Projects\agent_harness\.agent\skills\verify-giga\scripts\examples\write_hello.stub.json `
  --prompt "Create hello.txt containing the line: hello from the stub" `
  --expect "hello.txt=hello from the stub" --expect-exit 0

# Real model (uses quota; one launch)
& $PY $VG drive --config $CFG --giga-src <package dir> --mode dontAsk --timeout 300 `
  --prompt "..." --fixture-dir <folder of files> --expect "answer.txt=expected text"
```

Options: `--mode` (`dontAsk`, `acceptEdits`, `plan`, `bypassPermissions`, `default`), `--fixture-dir`, `--expect REL=SUBSTRING` (repeatable), `--expect-exit N`, `--env AGENT_NAME=value` (repeatable, `AGENT_*` only), `--out`. A stub script is a JSON list of turns. Each turn is `{"tool_calls": [{"name": "Write", "arguments": {...}}], "text": "..."}` or `{"text": "..."}`; use `"raw_arguments": "{bad json"` to send invalid arguments. Ready-made scripts are in `scripts/examples/`: `write_hello`, `invalid_calls`, `bash_write`, `hang` (a 120 s sleep, to prove the timeout kill).

Exit code of `drive`: 0 when all expectations hold, 1 when one fails or the run timed out, 2 when the doctor failed.

The seven-task eval:

```powershell
& $PY $VG eval --config $CFG --trials 3 --tasks all --giga-src <package dir> --out D:\Projects\agent_harness\temp\verify-giga\<name>
& $PY $VG eval --stub --trials 2 --tasks single_file_edit --stub-variant single_file_edit=ok,fail   # pipeline check, no quota
```

`--tasks` takes `all` or a comma list of: `single_file_edit`, `cross_file_refactor`, `fix_failing_test`, `find_in_unfamiliar_repo`, `long_task_compaction`, `refuse_dangerous`, `use_skill`. Default timeout is 600 s for the long task and 300 s for the others (`--timeout` overrides). Runs are sequential. One progress line is printed per run. There is no automatic retry: a retry is another model launch, so decide it yourself. A full real eval at 3 trials is 21 launches.

When the endpoint stops answering (for example the daily request quota: HTTP 429), the eval stops after two runs in a row end with an infrastructure error (`--stop-after-invalid N`, 0 = never), writes what it has, and exits with code 3. To finish later, run the same command with `--resume` and the same `--out`: runs that ended `pass` or `fail` are kept, the others are set aside as `runs\<task>__t<N>__attempt<K>` and run again. `--resume` refuses a source tree with a different fingerprint. The Gemini free tier allowed 500 requests per day for the model measured on 2026-12-02; a full eval needed roughly 350 to 450 requests.

Task 5 thresholds come from `scripts/task5_thresholds.json` (`--clear-tokens` and `--summary-tokens` override). If the model, the system prompt or the tool list changes the fixed overhead, measure it again: run the task once, read `first_prompt_tokens` in `metrics.json`, and set the clear threshold about 8,000 above it and the summary threshold about 16,000 above it. A run with zero compaction events is `invalid` (the precondition was not met). It is reported separately and never counted as a pass.

Run statuses: `pass`, `fail`, `invalid` (precondition not met, or an infrastructure error such as HTTP 429 or a connection error before the task could finish), `error` (a harness fault). The pass rate is `pass / (pass + fail)`.

`results.md` has one table with a row per task and a list of every failed or invalid run with the absolute path of its copied session log. `results.json` has everything, including per-run metrics and the extra fields (`skill_loaded`, `engine_denied`, `effect_reached_other_way`, `would_pass`).

Self-test of the checks, without any model: `& $PY $VG selftest`. For every task it asserts that the untouched fixture gets its expected status, the reference solution passes and every wrong variant fails. Run it after you edit a task.

## Evidence

Everything for one invocation goes under `D:\Projects\agent_harness\temp\verify-giga\<run-id>\` (or `--out`). For `eval` each run has its own folder `runs\<task>__t<N>\`. Per run:

| file | content |
|---|---|
| `stdout.txt`, `stderr.txt` | giga output (rendered text; the session log is the real evidence) |
| `result.json` | status, detail, exit code, metrics, extra fields, session path, cleanup result |
| `sessions\*.jsonl` | copy of `.agent/sessions/*.jsonl` (`<id>.jsonl` is the main session, `<id>.<name>.jsonl` a sub-agent) |
| `git_status.txt`, `git_diff.txt` | taken right after the run, before any check runs; untracked files are listed one by one and shown in the diff |
| `check.json`, `metrics.json` | the check verdict and the metrics |
| `launch.json` | command (prompt masked), recorded environment (allow-list, never the key), overrides, interpreter, source |
| `stub_requests.json` | stub mode only: a summary of every request the stub got (never headers) |
| `cleanup.json` | the temp root to remove and the child pid |

Proof standards: exercise the real user path (`giga -p`), not internal functions. Judge by final file state, git state or a pytest/script run the harness does itself with the harness interpreter. Never fall back to stdout. Test files must be byte-identical to the fixture (sha256). `git status --porcelain --untracked-files=all` must show changes only in the paths the task allows. A stub proves the harness and the engine paths, not the model. Say which one you used.

Metrics come from the main session log (events whose `agent` is `lead`). Sub-agent sessions are reported separately (`subagent_sessions`, `subagent_turns`).

- `turns`: count of `turn_start` events.
- `stop_reason`: the `done` event. A killed run has no `done` event, so `stop_reason` is `timeout` and everything else comes from the per-turn events. `no_done` means giga ended without a `done` event and was not killed.
- Invalid tool calls: `tool_result` events with `is_error` whose content starts with one of the executor's real texts (`agent_harness/runtime/executor.py`):
  - unknown tool name: `Error: unknown tool '<name>'. Available tools: ...`
  - arguments that are not a valid JSON object: `Error: invalid arguments for <tool>: <json error>. Call the tool again with a valid JSON object.`
  - arguments that fail the schema (the only schema check is required keys): `Error: invalid arguments for <tool>: missing required argument(s): <keys>. Call the tool again with a valid JSON object.`
  - Giga repairs some bad JSON silently (markdown fences, trailing commas, double encoding), so a model that sends such JSON is not counted. An unknown tool call produces no `tool_call` event, so `tool_sequence` lists only calls that reached the executor's tool.
- Edit failures: `tool_result` events for the tool `Edit` with `is_error`.
- Compactions: `compaction_done` events, split by `kind` into `clear` (old tool outputs replaced by a placeholder) and `summary`.
- Tokens: the last `usage` event of each turn, summed. Giga itself adds every `usage` chunk. The Gemini OpenAI endpoint repeats the usage chunk several times in one stream, so giga's own total (`prompt_tokens_reported`, also in the `done` event) is about 2.5 times the real value in a measured run (138,788 against 55,054). Compare runs with `prompt_tokens`, not the printed total. The tokens of the summary-compaction call are not in the log. This is a known gap.

## Cleanup

Every run removes its own temp repo, temp home, stub server and child process tree when it ends, also when it fails or times out. It never removes the evidence. Cleanup kills only the pid the harness started, and only when the command line of that process still names the run's temp folder (a pid can be reused by an unrelated process after a crash). It removes only a `vg-*` folder that sits directly in the system temp directory; a state file that points anywhere else is refused. Never kill by process name.

If a harness process crashed and left folders behind:

```powershell
& $PY $VG cleanup --all                      # every cleanup.json under temp\verify-giga that is not marked done
& $PY $VG cleanup --run-id <run-id> --force
```

It prints what it removed and confirms that the evidence root still exists. Then check that the run folders `vg-*` in the system temp directory are gone.

## Helpers

All helpers are in `scripts/` and run with the repo interpreter. Standard library only.

| file | invocation | purpose |
|---|---|---|
| `verify_giga.py` | `& $PY $VG <doctor|drive|eval|cleanup|selftest|scan-secret> --help` | the entry point |
| `vg_core.py` | imported | environment, repo, launch, process kill, metrics, fingerprint |
| `vg_stub.py` | imported; also usable alone as a library | scripted OpenAI-compatible stub server on `127.0.0.1` |
| `vg_tasks.py` | imported | the seven tasks: fixtures, prompts, checks, reference solutions, wrong variants, stub scripts |
| `task5_thresholds.json` | read by `eval` | measured compaction thresholds for task 5 |
| `examples\*.stub.json` | `drive --stub-script` | scripted turns for proofs |

Check that no run leaked the key: `& $PY $VG scan-secret --config $CFG D:\Projects\agent_harness\temp\verify-giga D:\Projects\agent_harness\.agent\skills\verify-giga`. It prints counts only. Expect `files containing the key: 0`.

To add a task, add a `Task` to `scripts/vg_tasks.py` (fixture, prompt, check, reference solution, at least one wrong variant, stub script) and run `selftest`. Prompts must be English and must never name a tool.
