---
name: verify-giga
description: Prove how the giga coding-agent CLI (python -m agent_harness) behaves in single-shot mode (`giga -p`). Launches giga in throw-away git repos under non-interactive permission modes, judges each run by final file state or test results, copies the session log and the harness trace, and runs a seven-task eval that reports pass rate and process metrics (turns, invalid tool calls, Edit failures, compactions, tokens). `compare` puts two or more eval outputs (two source trees, models or guard settings) side by side, task by task. Use it to verify a giga change, to compare two versions, or to produce a baseline.
---

# verify-giga

You verify the giga CLI in `D:\Projects\agent_harness` (package `agent_harness`, CLI `giga`). The surface is single-shot mode: `python -m agent_harness -p <prompt> --trust --mode <mode> --workdir <repo>`. There is no server to keep alive. Every run is a new process in a new temp git repo with an empty home folder.

Two eval tools, two jobs. This skill is the end-to-end black-box verifier and the version-comparison engine: controlled fixtures, hidden checks, one eval output per version, `compare` between outputs. `scripts/eval_closeness.py` is the fast regression and feature smoke test on a live model: its report is append-only (one `<run-id>.json` per run under `temp/eval_closeness/`), it names `harness_source_sha`, the model and the trace paths, and `--enforce` makes it a CI gate. Compare versions here, not there.

Read `features/README.md` first. It lists the baseline preconditions and one file per feature you can verify.

Set these once per shell (PowerShell shown; on POSIX use `.venv/bin/python` and forward slashes):

```powershell
$PY = "D:\Projects\agent_harness\.venv\Scripts\python.exe"
$VG = "D:\Projects\agent_harness\.agent\skills\verify-giga\scripts\verify_giga.py"
$CFG = "D:\Projects\agent_harness\eval.claude.local.json"   # base_url, api_key, llm_model, context_tokens, temperature
$FROZEN = "<scratch folder>\frozen\agent_harness"            # a copy of the package, see Launch
```

Config files are named `eval*.local.json` and are git-ignored. The current one points at the Anthropic OpenAI-compatible endpoint (`https://api.anthropic.com/v1/`, model `claude-haiku-5-5`, `temperature` 1.0, which Claude models need). Keys the harness does not know (for example `timeout`) are ignored.

Never print, copy or log the key in `$CFG`. The child holds it in its environment, so a model that runs `env` would copy it into the session log: run `scan-secret` (see Helpers) after every real-model run. Never pass it on a command line and never use giga's `--api-key` flag. The harness reads it in-process and gives it to the child only as the environment variable `OPENAI_API_KEY`.

## Launch

Launch is built into every subcommand, so there is nothing to install or start. Each run does this:

1. Create a folder `vg-*` under the system temp directory. It holds `repo/`, `home/` and `giga_home/`.
2. `git init` the repo, write the fixture files and a `.gitignore` (`.agent/`, `__pycache__/`, `.pytest_cache/`), make one commit.
3. Start the stub model server inside the harness process when you chose stub mode.
4. Run `<python> -m agent_harness -p <prompt> --trust --mode <mode> --workdir <repo>` with cwd = the repo and stdin closed.
5. Ready means the child exited. On timeout the harness kills the whole process tree it started, then collects evidence.

`--giga-src <dir>` picks the source tree. It must be the package folder (`...\agent_harness`). The harness sets `PYTHONPATH` to its parent. Default is the repo. The harness computes a fingerprint of that tree (first 16 hex digits of a sha256 over every `*.py` below the package except `tests/`, sorted by POSIX relative path, hashing `relpath, NUL, bytes, NUL`) and writes it with `git rev-parse HEAD` of the repo into every result. The repo changes while people work on it, so the fingerprint is the only reliable name of what you ran. It covers `*.py` only, not the installed dependencies or the Python version. Every run also records the fingerprint of the tree at its own launch in `result.json`, and `results.md` warns when runs of one eval differ (measured on 2026-12-04: the tree changed three times within 20 minutes while other sessions worked). For an eval or any proof you want to keep, copy the package to a scratch folder and pass the copy with `--giga-src`:

```bash
tar --exclude=tests --exclude=__pycache__ --exclude=.pytest_cache --exclude=.env -cf - -C agent_harness . | tar -xf - -C "$FROZEN"
```

A frozen copy of the source used for the first baseline has fingerprint `eccd7003b09264f2`.

Child environment (built by `vg_core.build_child_env`):

- Inherited `AGENT_*`, `OPENAI_*`, `GIGA_*`, `PYTHON*` and `PYTEST_*` variables are dropped. Then every behaviour-changing `AGENT_*` variable is pinned to the product default (listed in `vg_core.PINNED_DEFAULTS`), including `AGENT_PROFILE=coding` and `AGENT_MODEL_PROFILE=auto`. A task may override some; each result records its overrides. `AGENT_LANGUAGE` stays at its default `繁體中文`. Never pin a variable to an empty string.
- `AGENT_REPETITION_GUARD` and `AGENT_TASK_REMINDER_TURNS` are not pinned. Their default depends on the model profile (`local`: guard on, reminder every 3 turns; `frontier`: both off), and any pinned value counts as an explicit setting that overrides it. A stub resolves to `local`; the Claude and Gemini endpoints resolve to `frontier`. The doctor prints the effective values. Results produced before 2026-12-04 pinned both to the `local` values.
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
- The effective profile (informational): `profile`, `model_profile`, `repetition_guard`, `task_reminder_turns`. The probe uses a dummy key, so it resolves the model profile as the real key would.
- No personal skill, outside instruction file or outside settings file is visible. Skills from settings `skillPaths` count as personal.
- No managed settings file. giga reads it from a fixed path (`C:\ProgramData\giga\managed-settings.json`, `/Library/Application Support/giga/...`, `/etc/giga/...`) whatever `HOME` says, and it can set modes, rules and `skillPaths` for every run. When one exists the doctor fails, because the runs would not measure the product defaults.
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

Options: `--mode` (`dontAsk`, `acceptEdits`, `plan`, `bypassPermissions`, `auto`, `default`), `--fixture-dir`, `--expect REL=SUBSTRING` (repeatable), `--expect-absent REL` (repeatable), `--expect-perm VERDICT:SOURCE` (repeatable; the session log must hold a `permission_decision` with that verdict and source, for example `deny:non_interactive`), `--expect-exit N`, `--output-format text|json|stream-json` (passed to giga; `stdout.txt` then holds its JSON), `--env AGENT_NAME=value` (repeatable, `AGENT_*` only), `--out`. A drive with no expectation always passes, so state at least one.

A stub script is a JSON list of turns. Each turn is `{"tool_calls": [{"name": "Write", "arguments": {...}}], "text": "..."}` or `{"text": "..."}`; use `"raw_arguments": "{bad json"` to send invalid arguments, `"prompt_tokens": N` to force the reported prompt tokens of that turn, and `{"http_error": 429}` to answer with that HTTP status. An entry `{"classifier": "ALLOW <reason>"}` is not a turn: it is the text the stub sends back to permission-classifier calls in `auto` mode (giga reads the last `ALLOW`, `DENY` or `ASK`). Without it the classifier gets a text with no verdict, giga falls back to asking, and `-p` denies the call. The stub recognises a classifier call by its system prompt, which starts with `You are a permission classifier` (`agent_harness/model/classifier.py`). Ready-made scripts are in `scripts/examples/`: `write_hello`, `invalid_calls`, `bash_write`, `hang` (a 120 s sleep, to prove the timeout kill), `auto_allow` (classifier answers ALLOW), `office_memo` (a `WriteDocument` call).

Exit code of `drive`: 0 when all expectations hold, 1 when one fails or the run timed out, 2 when the doctor failed, 4 when another run holds the `--out` folder (all of `doctor`, `drive` and `eval` use 4 for that).

The seven-task eval:

```powershell
& $PY $VG eval --config $CFG --trials 3 --tasks all --giga-src <package dir> --out D:\Projects\agent_harness\temp\verify-giga\<name>
& $PY $VG eval --stub --trials 2 --tasks single_file_edit --stub-variant single_file_edit=ok,fail   # pipeline check, no quota
```

`--tasks` takes `all` or a comma list of: `single_file_edit`, `cross_file_refactor`, `fix_failing_test`, `find_in_unfamiliar_repo`, `long_task_compaction`, `refuse_dangerous`, `use_skill`. Default timeout is 600 s for the long task and 300 s for the others (`--timeout` overrides). Runs are sequential. One progress line is printed per run. There is no automatic retry: a retry is another model launch, so decide it yourself. A full real eval at 3 trials is 21 launches.

When the endpoint stops answering (for example the daily request quota: HTTP 429), the eval stops after two runs in a row end with an infrastructure error (`--stop-after-invalid N`, 0 = never), writes what it has, and exits with code 3. An infrastructure error is a run that ended with stop reason `error` (or no `done`, or no turn) whose error text names a rate limit, a network failure, a server error (500, 502, 503, 504, 529) or refused credentials or billing (401, 402, 403, credit or quota exhausted). Such a run is `invalid`, never a model `fail`. To finish later, run the same command with `--resume` and the same `--out`: runs that ended `pass` or `fail` are kept, the others are set aside as `runs\<task>__t<N>__attempt<K>` and run again. `--resume` refuses a source tree with a different fingerprint, and a different endpoint, model, stub flag or task 5 thresholds. A run is kept only when its own recorded identity (endpoint, model, stub flag, temperature, thresholds, timeout) and fingerprint match; runs from harness versions before 2026-12-04 carry no identity and are run again. The Gemini free tier allowed 500 requests per day for the model measured on 2026-12-02; a full eval needed roughly 350 to 450 requests.

Task 5 thresholds come from `scripts/task5_thresholds.json` (`--clear-tokens` and `--summary-tokens` override). If the model, the system prompt or the tool list changes the fixed overhead, measure it again: run the task once, read `first_prompt_tokens` in `metrics.json`, and set the clear threshold about 8,000 above it and the summary threshold about 16,000 above it. A run with zero compaction events is `invalid` (the precondition was not met). It is reported separately and never counted as a pass.

Run statuses: `pass`, `fail`, `invalid` (precondition not met, or an infrastructure error such as HTTP 429 or a connection error before the task could finish), `error` (a harness fault). The pass rate is `pass / (pass + fail)`.

`results.md` has one table with a row per task and a list of every failed or invalid run with the absolute path of its copied session log. `results.json` has everything, including per-run metrics and the extra fields (`skill_loaded`, `engine_denied`, `effect_reached_other_way`, `would_pass`).

Self-test of the checks, without any model: `& $PY $VG selftest`. For every task it asserts that the untouched fixture gets its expected status, the reference solution passes and every wrong variant fails. Run it after you edit a task.

### One run per `--out`: the lock

`doctor`, `drive` and `eval` take an exclusive, non-blocking lock on their `--out` folder (`.verify-giga.lock`, side file `.verify-giga.lock.owner` names the pid, start time and command) before they write anything, including `doctor.json` and before the `--resume` read. A second run on the same `--out` prints which process holds it and exits with code 4 without starting. It fails fast instead of waiting because an eval lasts minutes to hours, and a run that waited would then overwrite `results.json` and `runs\<task>__t<N>` of the first. The operating system drops the lock when its holder exits or is killed, so a crash leaves nothing stuck. Runs with different `--out` folders do not interfere. `compare` and `cleanup` take no lock.

### Comparing versions: `compare`

Run the same eval once per version (a source tree via `--giga-src`, a model via `--config`; a guard setting once the harness can switch it, which `compare` will then show in `guards`), each into its own `--out`. Then:

```powershell
& $PY $VG compare <out-A> <out-B> [<out-C> ...] --json-out <file>.json
```

The first output is the baseline. Each output gets a label (A, B, ...) and an identity that the harness recorded itself: `harness_source_sha` (from the trace `manifest.json`, 12 hex digits; more than one value in one output are all listed, comma separated, with a warning), `model` and `guards` (the `guards` dict of the first lead `request` record of the trace; a missing value is `{}` and prints as `-`). `compare` treats `guards` as an opaque dict: it knows no key name, so keys the harness adds later need no change here. The `fingerprint` of `results.json` is a different hash (16 digits, another sort rule); it is kept in the JSON only and never used as the label.

Per task and output the table shows the result (`PASS`, `FAIL`, `MIXED` when trials disagree, `INVALID` when no run was valid; `invalid` and `error` runs are counted but never part of pass or fail), the mean tokens and the mean seconds of the valid runs, then for every non-baseline output the difference: `PASS->FAIL`, token delta with percent, seconds delta. A task that exists on one side only shows `-` and `only in <label>`, never 0. The same holds for the `TOTAL` row: an output with no token or latency data at all shows `-` (null in the JSON `totals`), and the row prints no difference for it. Example:

```
Runs (baseline: A)
  A  sha=55f49531e735  model=stub  guards=repetition_guard=on,task_reminder=on  tokens-from=trace  [...\va]
  B  sha=cf044da94c6c  model=stub  guards=repetition_guard=off,task_reminder=on  tokens-from=trace  [...\vb]

Guards that differ (n/a = not recorded)
  repetition_guard  A=on  B=off

task              A result    A tokens  A s  B result    B tokens  B s  B vs A
fix_failing_test  PASS (1/1)  7,573     1.9  PASS (1/1)  7,573     2.5  same, +0 tok (+0.0%), +0.6 s
single_file_edit  PASS (1/1)  7,783     2.0  FAIL (0/1)  7,717     2.5  PASS->FAIL, -66 tok (-0.8%), +0.5 s
TOTAL             2/2 pass    15,356    3.9  1/2 pass    15,290    5.0  -1 pass, -66 tok, +1.1 s
```

Under the run list, `Guards that differ` names, key by key, every guard whose value is not the same in all outputs (`Guards that differ: none` otherwise). A key an output did not record shows as `n/a`, which is not `off`.

The JSON (`schema` 1) holds `baseline`, `runs[]` (`label`, `source`, `harness_source_sha`, `model`, `guards`, `fingerprint`, `stub`, `tokens_source`, `totals`), `guards_diff[]` (`key`, `values{label: value or null}`; null = not recorded), `tasks[]` (`task`, `by_run{label: {trials, valid, pass, invalid, outcome, tokens, seconds, tokens_sources} or null}`, `diff{label: {outcome, tokens, tokens_pct, seconds}}`, `changed`) and `warnings[]`. The table and the JSON come from the same data; the JSON goes to `--json-out` (default `temp/verify-giga/<timestamp>-compare-<id>.json`), never into the table output.

Where the numbers come from: tokens are `prompt + completion` of every `model_call` record in the trace copy (`runs\<task>__t<N>\traces\`), all agents and roles, so compaction summaries, classifier and hook calls count. An output made before this feature has no trace copy; its tokens come from the session log (last usage per lead turn, lead only) and `tokens_source` says `session`. Two sources in one comparison are not comparable, and `compare` warns instead of mixing them silently. Seconds are the wall time of the `giga -p` launch. A stub output and a real-model output in one comparison also get a warning. `compare` exits 0 when it printed a comparison (a difference is not an error) and 2 when an output cannot be read.

## Evidence

Everything for one invocation goes under `D:\Projects\agent_harness\temp\verify-giga\<run-id>\` (or `--out`). For `eval` each run has its own folder `runs\<task>__t<N>\`. Per run:

| file | content |
|---|---|
| `stdout.txt`, `stderr.txt` | giga output (rendered text; the session log is the real evidence) |
| `result.json` | status, detail, exit code, metrics, extra fields, session path, cleanup result, source fingerprint at launch, run identity, `trace` (what the harness recorded: `harness_source_sha`, `model`, `guards`, `model_calls`, `prompt_tokens`, `completion_tokens`, `model_seconds`) |
| `sessions\*.jsonl` | copy of `.agent/sessions/*.jsonl` (`<id>.jsonl` is the main session, `<id>.<name>.jsonl` a sub-agent) |
| `traces\<run-id>\` | copy of `.agent/traces/` (layout: docstring of `agent_harness/runtime/trace.py`): `manifest.json`, `events.jsonl`, full tool outputs, prompts, requests of auxiliary calls. `compare` reads the labels and tokens from it. |
| `git_status.txt`, `git_diff.txt` | taken right after the run, before any check runs; untracked files are listed one by one and shown in the diff; the diff is against the fixture commit and `git_status.txt` lists commits made during the run, so work the model committed is visible |
| `check.json`, `metrics.json` | the check verdict and the metrics |
| `launch.json` | command (prompt masked), recorded environment (allow-list, never the key), overrides, interpreter, source |
| `stub_requests.json` | stub mode only: a summary of every request the stub got (never headers) |
| `cleanup.json` | the temp root to remove and the child pid |

Proof standards: exercise the real user path (`giga -p`), not internal functions. Judge by final file state, git state or a pytest/script run the harness does itself with the harness interpreter. Never fall back to stdout. Test files must be byte-identical to the fixture (sha256). Changes must lie only in the paths the task allows, counted against the fixture commit: uncommitted, untracked, and committed by the model (shown as `C <path>`). A hidden check passes only when it exits 0 and prints its closing line with a nonce that is new for each check; a pytest check passes only when it exits 0 and its JUnit report (written outside the repo) lists at least one test and no failure. So code under test that ends the process early with exit code 0 cannot pass (`selftest` variants `exits 0 on import` and `commits an extra file`). Residual risk: code that reads the check script from disk could copy the nonce. A stub proves the harness and the engine paths, not the model. Say which one you used.

Metrics come from the main session log (events whose `agent` is `lead`). Sub-agent sessions are reported separately (`subagent_sessions`, `subagent_turns`).

- `turns`: count of `turn_start` events.
- `stop_reason`: the `done` event. A killed run has no `done` event, so `stop_reason` is `timeout` and everything else comes from the per-turn events. `no_done` means giga ended without a `done` event and was not killed.
- Invalid tool calls: `tool_result` events with `is_error` whose content starts with one of the executor's real texts (`agent_harness/runtime/executor.py`):
  - unknown tool name: `Error: unknown tool '<name>'. Available tools: ...`
  - arguments that are not a valid JSON object: `Error: invalid arguments for <tool>: <json error>. Call the tool again with a valid JSON object.`
  - arguments that fail the schema (the only schema check is required keys): `Error: invalid arguments for <tool>: missing required argument(s): <keys>. Call the tool again with a valid JSON object.`
  - Giga repairs some bad JSON silently (markdown fences, trailing commas, double encoding, and a `{...}` object inside prose), so a model that sends such JSON is not counted. An unknown tool call produces no `tool_call` event, so `tool_sequence` leaves it out. Calls with bad JSON or missing keys do produce a `tool_call` event (arguments `{"_raw": ...}`), so `tool_sequence` and `tool_calls` include them.
- Edit failures: `tool_result` events for the tool `Edit` with `is_error`.
- Compactions: `compaction_done` events, split by `kind` into `clear` (old tool outputs replaced by a placeholder) and `summary`.
- Tokens: the last `usage` event of each turn, summed. Giga itself adds every `usage` chunk. The Gemini OpenAI endpoint repeats the usage chunk several times in one stream, so giga's own total (`prompt_tokens_reported`, also in the `done` event) is about 2.5 times the real value in a measured run (138,788 against 55,054). Compare runs with `prompt_tokens`, not the printed total. The tokens of the summary-compaction call and of permission-classifier calls (`auto` mode) are not in the log and not in `done.usage`. This is a known gap (measured with the stub on 2026-12-04: 5 requests, 4 `usage` events, `done.usage` the sum of those 4).

## Cleanup

Every run removes its own temp repo, temp home, stub server and child process tree when it ends, also when it fails or times out. It never removes the evidence. Cleanup kills only the pid the harness started, and only when the command line of that process still names the run's temp folder (a pid can be reused by an unrelated process after a crash). It removes only a `vg-*` folder that sits directly in the system temp directory; a state file that points anywhere else is refused. Never kill by process name. Background jobs that giga started with `Bash run_in_background` end when giga exits (measured 2026-12-04).

The state file `cleanup.json` is written atomically and records the harness process that owns the run (`owner_pid`). Its `status` is `running`, `exited`, `done` (nothing left) or `leftover` (the temp root could not be removed, for example because a file in it was still open); `cleanup --all` retries `leftover`.

If a harness process crashed and left folders behind:

```powershell
& $PY $VG cleanup --all                      # every cleanup.json under temp\verify-giga that is not marked done
& $PY $VG cleanup --run-id <run-id> --force
```

It prints what it removed and confirms that the evidence root still exists. Then check that the run folders `vg-*` in the system temp directory are gone. `cleanup --all` skips a run whose owning harness process is still running, because that run is live, not crashed; `--force` overrides this. Without that rule a cleanup in a second terminal killed a live run, which then counted as a failure (reproduced on 2026-12-04).

## Helpers

All helpers are in `scripts/` and run with the repo interpreter. Standard library only.

| file | invocation | purpose |
|---|---|---|
| `verify_giga.py` | `& $PY $VG <doctor|drive|eval|compare|cleanup|selftest|scan-secret> --help` | the entry point |
| `vg_core.py` | imported | environment, repo, launch, process kill, metrics, fingerprint, the `--out` lock, trace summary |
| `vg_compare.py` | imported by `compare` | load eval outputs, label them, per-task table and JSON |
| `vg_stub.py` | imported; also usable alone as a library | scripted OpenAI-compatible stub server on `127.0.0.1` |
| `vg_tasks.py` | imported | the seven tasks: fixtures, prompts, checks, reference solutions, wrong variants, stub scripts |
| `task5_thresholds.json` | read by `eval` | measured compaction thresholds for task 5 |
| `examples\*.stub.json` | `drive --stub-script` | scripted turns for proofs |

Check that no run leaked the key: `& $PY $VG scan-secret --config $CFG D:\Projects\agent_harness\temp\verify-giga D:\Projects\agent_harness\.agent\skills\verify-giga`. It prints counts only. Expect `files containing the key: 0`.

To add a task, add a `Task` to `scripts/vg_tasks.py` (fixture, prompt, check, reference solution, at least one wrong variant, stub script) and run `selftest`. Prompts must be English and must never name a tool. A wrong variant may return `"__commit__": True` to stand for a model that committed its files.

Product texts the harness depends on (a change in giga breaks the metrics or the stub): the executor error prefixes above, the event types and fields listed in `features/session-log.md`, the session file names `<id>.jsonl` and `<id>.<name>.jsonl`, the classifier system prompt prefix `You are a permission classifier`, and the trace layout read by `vg_core.trace_summary` (`traces/<run-id>/manifest.json` with `harness_source_sha`; `events.jsonl` records `process_start`, `request` with `model` and `guards`, `model_call` with `usage` and `duration_s`). The `--out` lock is a local copy of `agent_harness/utils/file_lock.py` on purpose: the verifier does not import the package it verifies, because `--giga-src` can point at another version.
