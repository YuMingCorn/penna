# Single-shot run and exit codes

`giga -p "<prompt>"` runs one request in the given working directory without prompting the user, prints the rendered turns to stdout, writes a session log, and exits. The exit code is 0 only when the request ended with stop reason `end_turn`. This feature also covers four coding tasks that show how the agent edits, refactors, fixes and searches code in single-shot mode.

## Sub-features

- `shot-exit` maps the end of a request to an exit code: 0 for `end_turn`, 1 for any other stop reason (`max_turns`, `error`, `blocked`, `hook_stop`, `token_budget`, `interrupted`), for an untrusted folder, and for a broken managed settings file or audit log; 2 when configuration fails to load (`FileNotFoundError` or `ValueError` while building); 130 on Ctrl-C.
- `shot-trust` skips the workspace trust prompt when `--trust` is given. `AGENT_TRUST=1` or an entry in the trust store does the same. Without any of them a non-interactive run refuses an untrusted folder and exits 1.
- `shot-json` (`--output-format json` or `stream-json`) prints one JSON result (or one JSON line per event) on stdout and moves the rendered text to stderr. The result holds `type` `result`, `result` (final text), `stop_reason`, `turns`, `usage`, `duration_s` and `session_id`.
- `shot-office` (`AGENT_PROFILE=office`) uses the office system prompt and offers fewer tools: no task list and no worktrees (19 tools against 24 in the coding profile, measured with the stub on 2026-12-04). `WriteDocument` creates a `.docx`. Both profiles offer it.
- `shot-log` writes `.agent/sessions/<id>.jsonl` in the working directory.
- `shot-edit` (task `single_file_edit`) changes one function in one module and leaves the rest alone.
- `shot-refactor` (task `cross_file_refactor`) renames and moves a function used by three modules.
- `shot-fix` (task `fix_failing_test`) fixes a real bug behind failing tests without editing the tests.
- `shot-find` (task `find_in_unfamiliar_repo`) locates a function by behaviour in a 41-file repo with decoys.

## How to get to it (user POV)

- Run `giga -p "<prompt>" --mode dontAsk --trust` in a project folder.
- Run `python -m agent_harness -p "<prompt>" --trust --mode <mode> --workdir <folder>`.
- Add `--continue` or `--resume <id>` to continue an earlier session (not covered by the harness).
- Add `--output-format json` for scripts and CI.
- Set `AGENT_PROFILE=office` for office work.

## Driving it with verify_giga

Preconditions:

- `doctor` printed `DOCTOR OK` for the source under test.
- For a real model, you stated how many launches you will spend.

- **Exit code and file state with a stub.** Run `drive --stub-script scripts/examples/write_hello.stub.json --prompt "Create hello.txt containing the line: hello from the stub" --expect "hello.txt=hello from the stub" --expect-exit 0`. Expect status `pass`, exit code 0, `git_status.txt` showing `?? hello.txt`, and a copied session log under `sessions/`. Measured: 2 turns, stop reason `end_turn`.
- **Non-zero exit.** Run a stub script that never ends with a final text, or use `--env AGENT_MAX_TURNS=1` with a script that calls a tool. Expect exit code 1 and `stop_reason` `max_turns`.
- **JSON output.** Run `drive --output-format json --stub-script scripts/examples/write_hello.stub.json --prompt "Create hello.txt containing the line: hello from the stub" --expect "hello.txt=hello from the stub" --expect-exit 0`. `stdout.txt` holds `{"type": "result", ..., "stop_reason": "end_turn", "turns": 2, ...}`. Here stdout is the feature itself, so reading it is the proof; for every other feature stdout is not evidence.
- **Office profile.** Run `drive --env AGENT_PROFILE=office --stub-script scripts/examples/office_memo.stub.json --prompt "Write a short budget memo as a Word file."`. Expect `?? memo.docx` in `git_status.txt`, a tool result `Wrote memo.docx: 3 block(s)` in the session log, and `n_tools` 19 in `stub_requests.json` (24 with `AGENT_PROFILE=coding`).
- **Timeout.** Run `drive --stub-script scripts/examples/hang.stub.json --timeout 12 --prompt "Wait a long time."`. Expect `exit_code` null, `stop_reason` `timeout`, turns and tokens taken from the per-turn events, and no leftover process.
- **Coding tasks with the real model.** Run `eval --config <cfg> --tasks single_file_edit,cross_file_refactor,fix_failing_test,find_in_unfamiliar_repo --trials 3 --giga-src <package dir> --out <folder>`. Each check runs the hidden assertions or pytest with the harness interpreter, hashes the test files, and requires `git status` to show only the allowed paths (`textutil.py`; `shop/`; `intervals.py`; `answer.txt`).
- **Check the checks.** Run `selftest`. Expect `SELFTEST OK`: each untouched fixture fails its check, each reference solution passes.

## Gotchas

- Exit code 0 means the model stopped, not that the task was done. Always read the file state.
- `--trust` is required in a temp repo. Without it the run exits 1 before any model call.
- The default language block asks for Traditional Chinese replies. File contents are unaffected, but stdout is Chinese. Do not match on stdout text.
- On Windows the console code page can mangle the rendered output. The session log is UTF-8 JSON and is the evidence.
- A pytest run by the model prints a `PytestDeprecationWarning` from the `pytest_asyncio` plugin in the repo's venv. It is noise, but it fills the model's context.
- The real model sometimes sends a garbled tool name (seen once in the first baseline run). The metrics count it as an invalid tool call.
- The product source changes while others work. Compare runs only when the fingerprints are equal, and drive a frozen copy for results you keep.
- A drive killed from outside (for example by a `cleanup --all` in another terminal) used to look like a model failure. `cleanup --all` now skips runs whose harness is alive.
