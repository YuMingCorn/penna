# Session log as evidence

Every run writes `.agent/sessions/<id>.jsonl` in the working directory. Each line is a message, a compaction snapshot, or an event (`{"kind": "event", "event": {...}}`). The log is the only reliable record of what the agent did, because the rendered stdout is localized text. The harness copies it into the evidence folder and computes its metrics from it.

## Sub-features

- `log-events` records non-streaming events with an `agent` field (`lead` for the main agent): `turn_start`, `usage`, `turn_end`, `tool_call`, `permission_decision`, `tool_result`, `compaction_started`, `compaction_done`, `hook_ran`, `error`, `done`, among others (for example `SkillLoaded`). Lines of kind `message` hold the conversation and lines of kind `compact` a snapshot taken at a summary compaction; loading starts again from the last snapshot.
- `log-subagent` writes a sub-agent's conversation to `<id>.<name>.jsonl` and forwards its events into the parent file with the sub-agent's name in `agent`.
- `log-metrics` is what the harness derives: turns, invalid tool calls, Edit failures, compactions, tokens, stop reason.

## How to get to it (user POV)

- Open `.agent/sessions/` in the project after a run.
- Resume a session with `--continue` or `--resume <id>` (not covered by the harness).

## Driving it with verify_giga

Preconditions:

- Any `drive` or `eval` run. The copy is under `<evidence>/sessions/` and the path is printed in `results.md` for failed runs.

- **Read the copy.** Run `drive --stub-script scripts/examples/write_hello.stub.json ...`, then read `sessions/<id>.jsonl`. Measured sequence: `turn_start`, `usage`, `turn_end`, `tool_call` (Write), `permission_decision` (allow, source `mode`), `tool_result`, `turn_start`, `usage`, `turn_end`, `done`.
- **Invalid tool calls.** Run `drive --stub-script scripts/examples/invalid_calls.stub.json --prompt "Exercise the error paths."`. Measured: `invalid_tool_calls_by_kind` is `unknown_tool` 1, `bad_json` 1, `schema` 1, and `edit_failures` 1. The matched texts are quoted in `../SKILL.md` (Evidence).
- **Killed run.** Run `drive --stub-script scripts/examples/hang.stub.json --timeout 12 ...`. Expect `stop_reason` `timeout` and turns and tokens from the per-turn events.
- **Metrics per run.** Read `metrics.json` in the run folder or the `metrics` object in `results.json`.

## Gotchas

- Main-session counts use only events whose `agent` is `lead`. Sub-agent events appear in the parent file too.
- A call to an unknown tool produces only an error `tool_result`. It has no `tool_call` event, so `tool_sequence` leaves it out. Calls with bad JSON or missing keys do have a `tool_call` event (arguments `{"_raw": ...}`): measured `tool_sequence` `["Write", "Write", "Edit"]` for `invalid_calls` on 2026-12-04.
- Giga adds every `usage` chunk to its totals, and some endpoints repeat the chunk. `prompt_tokens` in `metrics.json` is the sum of the last usage event of each turn. `prompt_tokens_reported` is the raw sum, equal to `done.usage`. Measured on the Gemini endpoint: 138,788 reported against 55,054 per-turn.
- The usage of summary-compaction calls and permission-classifier calls is not recorded. Total cost is therefore a lower bound.
- The `permission_decision` reason text is Chinese. Match on `source` (`hard_deny`, `non_interactive`, `mode`, `rule`, `classifier`), not on the text. `drive --expect-perm VERDICT:SOURCE` does that for you.
- The log is written as the run goes, so a killed run still has a usable log. A missing `done` event means the run did not finish.
