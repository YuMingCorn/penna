# giga single-shot verification map

This directory is the maintained source for verifying what a user of `giga -p` can observe. Read this index before driving giga, then use the matching feature file as the recipe. The harness is `scripts/verify_giga.py`; see `../SKILL.md` for launch, doctor, evidence and cleanup.

## Baseline preconditions

- Python interpreter: `D:\Projects\agent_harness\.venv\Scripts\python.exe`. `python` on the child's `PATH` resolves to it.
- Source under test: the package folder named by `--giga-src` (default `D:\Projects\agent_harness\agent_harness`). Record the printed fingerprint and `git rev-parse HEAD` with every result.
- Every run uses a fresh temp git repo with one commit, an empty home folder (`USERPROFILE` and `HOME`) and an empty `GIGA_HOME`.
- Run `verify_giga.py doctor` first. Require `DOCTOR OK`: expected source, no `.env` file loaded, no personal skill, `skillPaths` skill, instruction file or managed settings file visible, git and pytest present, endpoint answering.
- Real model: a git-ignored config file `D:\Projects\agent_harness\eval*.local.json`. The current one is `eval.claude.local.json` (Anthropic OpenAI-compatible endpoint, model `claude-haiku-5-5`, prepaid credit). The earlier baseline used `gemini-flash-lite-latest`. Never print, copy or log the key. Real runs cost money: say how many you will launch before you start. When no config file exists, real-model recipes are unreachable; report them so.
- The product tree changes while others work. For results you keep, drive a frozen copy with `--giga-src` (see `../SKILL.md`, Launch).
- Never drive a repo or home folder that this harness did not create.

## Driving conventions

- Use `drive` for one prompt and `eval` for the seven-task eval. Use `--stub` or `--stub-script` to prove the harness without quota; a stub never proves model behaviour.
- Give every `drive` at least one expectation (`--expect`, `--expect-absent`, `--expect-perm`, `--expect-exit`). A drive with none always passes.
- Launch is always `python -m agent_harness -p <prompt> --trust --mode <mode> --workdir <repo>` with stdin closed. Do not drive interactive mode here.
- Prompts are English and never name a tool.
- Judge by final file state, git state or a pytest run the harness does itself. Never judge by stdout.
- Read process facts (tool calls, denials, compactions, tokens) from the copied session log, not from the rendered text.
- Do not retry a failed model run automatically. A retry is another launch.
- The harness removes temp repos, homes, the stub and the child process tree. Do not remove evidence.

## Proof and skip reporting

- Report the command, exit code, final file state and the session log path for each proof.
- Report numbers (turns, tokens, compactions, seconds) from `metrics.json`, and say whether the model was real or a stub.
- An `invalid` run (precondition not met, infrastructure error) is reported separately and is never a pass.
- Report an unreachable path with the attempted command and the unmet precondition. Do not report a skipped path as verified through another path.

## Feature entry contract

Each feature file starts with an H1 title and one paragraph. It then uses exactly four H2 sections in this order: `Sub-features`, `How to get to it (user POV)`, `Driving it with verify_giga`, `Gotchas`.

## Features

- [Single-shot run and exit codes](./single-shot-run.md) covers `giga -p`, its exit codes, JSON output, the office profile, and four coding tasks: single-file edit, cross-file refactor, fixing failing tests, finding code in an unfamiliar repo.
- [Permission modes and the hard-deny list](./permission-modes.md) covers non-interactive modes (including `auto` with its classifier), protected paths, denial of calls that would need a prompt, and the commands refused in every mode.
- [Compaction on long tasks](./compaction.md) covers the thresholds, the `clear` and `summary` layers, and the twelve-file batch task.
- [Project skills](./project-skills.md) covers skill discovery from `.agent/skills/`, the `Skill` tool, and personal skill isolation.
- [Session log as evidence](./session-log.md) covers the event types, the metrics, and their known gaps.
