# Compaction on long tasks

When the estimated context reaches a threshold, giga shrinks it. The first layer (`clear`) replaces older tool outputs (only those longer than 200 characters) by a one-line placeholder, which names the file that holds the full output when one was saved, and keeps the most recent three. The second layer (`summary`) asks the model to summarize the conversation and continues from the summary plus the last `AGENT_COMPACT_KEEP_RECENT` (default 2) turns kept word for word. A long task shows whether the agent keeps correct facts after old tool outputs are cleared.

## Sub-features

- `compact-clear` fires when the context reaches `AGENT_COMPACT_CLEAR_TOKENS` (default 64,000, never above half of the window). It writes `compaction_started` and `compaction_done` events with `kind` `clear` and a detail naming how many outputs were cleared.
- `compact-summary` fires at `AGENT_COMPACT_SUMMARY_TOKENS` (default 100,000, never above 80 percent of the window, lowered further by `AGENT_COMPACT_THRESHOLD`, default 0.8, but never below the clear threshold). It runs after the clear layer if the context is still above it, and directly, without a clear, when the context is already above it. A server context-overflow error forces it too (`compaction_started` `reason` `overflow`; otherwise `threshold` or `manual`).
- `compact-task` (task `long_task_compaction`) processes twelve 6,000-character files one at a time and sums their amounts.

## How to get to it (user POV)

- A long conversation or a task that reads many files crosses the threshold on its own.
- Lower the thresholds with `AGENT_COMPACT_CLEAR_TOKENS` and `AGENT_COMPACT_SUMMARY_TOKENS`, or run `/compact` in interactive mode (not covered).

## Driving it with verify_giga

Preconditions:

- `doctor` printed `DOCTOR OK` and shows the default thresholds.
- `scripts/task5_thresholds.json` holds the measured thresholds, per model under `by_model`, with the top-level values as the fallback (also used by the stub). `eval` picks the entry for the config's `llm_model`; `--clear-tokens` and `--summary-tokens` override.
  - Top level (`gemini-flash-lite-latest`, source `eccd7003b09264f2`): fixed overhead 3,205 prompt tokens, clear 11,200, summary 19,200.
  - `claude-haiku-5-5` (source `6dbb51772bd4f820`, 2026-12-04): fixed overhead 7,875, clear 15,900, summary 23,900. With the Gemini values, `clear` fired 33 times in 38 turns; with these, 9 times in 27 turns, `pass`, no `summary`.
- The Anthropic endpoint sends one usage chunk per stream, so `prompt_tokens` equals `prompt_tokens_reported` there (`usage_matches_done` true in all 8 real runs of 2026-12-04).
- Re-measure when the model, system prompt or tool list changes: run the task once with the defaults, read `first_prompt_tokens` and `max_prompt_tokens` in `metrics.json`, and set clear about 8,000 above the first value and summary about 16,000 above it. An 8,000 threshold sat at the fixed overhead in an earlier measurement, so `clear` fired on nearly every turn.

- **Real model.** Run `eval --config <cfg> --tasks long_task_compaction --trials 3 --giga-src <package dir>`. The check needs every `out/part_NN.txt` to hold exactly two lines (code, amount), `out/total.txt` to hold only the sum, the data files unchanged, and changes only under `out/`.
- **Precondition.** A run with zero compaction events is `invalid`, with the detail `precondition not met`. It is listed separately and never counted as a pass.
- **Harness proof with a stub.** Run `eval --stub --tasks long_task_compaction --trials 1`. The stub reports prompt tokens that grow with the request size, so the same thresholds fire `clear`. Measured again on 2026-12-04: `pass`, 4 `clear` events in 26 turns.
- **Summary layer with a stub.** Write a stub script of three `Write` turns and a final text, where the second turn sets `"prompt_tokens": 9000`, and run `drive --stub-script <script> --env AGENT_COMPACT_CLEAR_TOKENS=4000 --env AGENT_COMPACT_SUMMARY_TOKENS=6000 --expect "c.txt=gamma"` (the third file). Measured 2026-12-04: one `compaction_started` and one `compaction_done` with `kind` `summary`, `tokens_before` 9,082, `tokens_after` 650, no `clear`; the next request starts with `<conversation-summary>`.
- **Measured with the real model (one run).** 27 turns, 3 `clear` events at turns 11, 17 and 22 (context 12,726 to 6,064; 12,037 to 7,067; 11,213 to 6,223 tokens), no `summary`. Per-file outputs were correct. The total was wrong (4195, expected 4360): after the clears the model summed amounts it could no longer see. That is a valid `fail`.

## Gotchas

- With one file per turn and the clear layer active, `summary` rarely fires. Zero `summary` events is a valid result. Do not chase it.
- The first pilot, with the plain prompt, was `invalid`. The model wrote one script that handled all twelve files, so the context never grew (peak 5,736 tokens). The current prompt forbids a program or loop over several files. A model that ignores that again gives an `invalid` run, not a pass.
- giga adds every `usage` chunk, and some endpoints repeat it in one stream. Use `prompt_tokens` from `metrics.json` (last usage of each turn), not the totals giga prints.
- The context estimate (about 4 characters per token for ASCII) is higher than the server's count. Expect `tokens_before` above the configured threshold.
- The tokens spent by the summary call itself are not in the session log nor in `done.usage` (confirmed with the stub on 2026-12-04).
- A summary call that fails drops the earlier conversation but keeps the recent turns, and records a Chinese detail on the `compaction_done` event (`摘要失敗，已捨棄較早的對話...`). Read the detail.
- The thresholds in `scripts/task5_thresholds.json` were measured on Gemini. Re-measure them before trusting a `long_task_compaction` result on another model (see Preconditions).
- The context estimate counts about 4 ASCII characters per token and about 1 token per non-ASCII character, and takes the larger of that estimate and the last server count plus the newer messages.
