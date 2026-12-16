# Keep turn interaction inline with a single turn queue and unified rewind

Status: Implemented (extends ADR 0001 and ADR 0009; `/jobs` modal superseded by ADR 0018)
Date: 2026-12-11

Penna's interactive TUI accumulated conflicting interaction contracts as features landed. Approval prompts ask before showing a file diff or a full Bash command. Pending approvals from a **Background Subagent** steal keyboard focus while the user types a draft. Running turns split follow-up input across an `Enter` post-request queue and a `Ctrl+Enter` or `Alt+S` mid-turn steer queue, and `Ctrl+Enter` degrades in plain tmux and SSH sessions. Idle double `Esc` clears typed text, and `/rewind` restores workspace files without rewinding conversation history.

We adopt one inline turn contract for the main conversation and keep ADR 0009 modal panels for `/model`, `/config`, `/jobs`, and `PagerPanel`. Turn approvals must display a bounded diff or full command before prompting and must not steal focus from a non-empty composer. Running turns use one `Enter` queue that injects at the next turn boundary without aborting active tools, while `Esc` stops the turn immediately. Idle double `Esc` and `/rewind` share one inline **Rewind** flow across conversation history and **Checkpoint** snapshots. A leading `!` runs a user-owned local shell command that bypasses **Plan Mode** and injects redacted, bounded output into the session context.

## Considered options

- Flatten `/model`, `/config`, `/jobs`, and long output viewing into inline conversation widgets, or split the terminal into persistent multi-pane panels. We rejected flattening management views because large forms flood the transcript. We rejected persistent multi-pane layouts because 80-column terminals with CJK text leave too little width for readable diffs and prompts.
- Keep the two-queue split where `Enter` waits for the entire request and `Ctrl+Enter` or `Alt+S` aborts the active step to steer immediately. We rejected two queues because `Ctrl+Enter` fails in tmux and SSH without Kitty keyboard protocol, and users should not choose between three submission chords while the agent runs.
- Keep immediate inline approval popups for the **Permission Queue** with only a 0.5-second typeahead guard while preserving draft text. We rejected immediate popups because background work must not hijack keyboard focus mid-sentence.
- Route `!` local shell commands through the model permission engine and block them in **Plan Mode**, or skip context injection. We rejected blocking `!` in **Plan Mode** because the human already owns local shell access while **Plan Mode** constrains the model. We rejected skipping context injection because running a diagnostic command loses its value if the next model turn cannot see the redacted result.
- Limit idle double `Esc` to workspace **Checkpoint** restore so `src/penna/context/session.py` stays untouched. We rejected file-only rewind because leaving discarded tool turns in the conversation misleads the model after files roll back.

## Consequences

- `src/penna/cli/app.py` and `src/penna/cli/render.py` must compute and display a bounded diff for `Edit` and `Write` calls, and the full command for `Bash` calls, before prompting. Default focus moves to allow once behind the 0.5-second typeahead guard, and permanent allow never receives default focus.
- When the composer contains text, pending **Permission Queue** requests stay deferred behind a high-priority status indicator until the composer is empty or the user presses `Alt+A`.
- `src/penna/cli/input_layer.py`, `src/penna/runtime/loop.py`, and `src/penna/runtime/executor.py` retire `Ctrl+Enter`, `Alt+S`, and `Ctrl+X Ctrl+S`. Any `Enter` submission while running queues for soft injection at the next turn boundary after active tools finish, and runtime changes must pass the TLA+ tool-turn lifecycle check.
- `Esc` never clears typed text, and `Ctrl+A` returns to Readline start-of-line in `src/penna/cli/keymap.py`. `Ctrl+C` first clears a non-empty draft, then interrupts an active run, and requires an inline `y` confirmation before exiting if any **Background Subagent** or **Background Shell Job** is still alive.
- `src/penna/context/session.py` and `src/penna/permission/checkpoint.py` must support combined conversation branching and workspace **Checkpoint** restoration with an automatic undo **Checkpoint** while preserving tool-call and tool-result pairing across `/resume`.
- Proposed ADR 0018 (`docs/adr/0018-zero-jitter-status-bar-and-modal-activity-viewer.md`) supersedes the `/jobs` modal reference in this document with the fixed single-line status bar and on-demand `Ctrl+G` modal **Background Activity** viewer while keeping the inline turn contract intact.
- Detailed keybinding fallbacks for tmux and SSH, default folding limits, 80-column status bar drop order, and implementation phases live in `docs/tui-interaction-spec.md`.
