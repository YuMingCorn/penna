# Penna

Penna is a general-purpose terminal agent that connects user sessions to local workspaces or **Remote Targets**, configured model endpoints, tools, skills, hooks, memory, and subagents.

## Language

### Model routing

**Model Node**:
A user-configured language model endpoint with its provider identity, connection target, and verified health status. A fresh start has zero **Model Nodes**.
_Avoid_: Default node, synthetic fallback endpoint

**Role Route**:
A binding that pins a runtime role such as lead, subagent, compaction, or memory to a **Model Node**, or leaves an auxiliary role unassigned for automatic **Model Tier** overflow dispatch.
_Avoid_: Model preset, hardwired route, classifier route

**Model Tier**:
A priority class (primary quality tier or overflow lightweight tier) assigned to a **Model Node** so auxiliary work uses primary capacity while free slots remain beyond the lead reservation and spills over to lightweight capacity under saturation.
_Avoid_: Hardcoded fallback model, role-specific pool, tier key

**Health Probe**:
A live network GET request to a **Model Node** that checks reachability and records actual latency in milliseconds or a failure reason.
_Avoid_: Stubbed health check, zero-millisecond OK

**Server Capabilities**:
The static limits and supported features declared by a **Model Node**'s backend or provider, such as context window ceiling, maximum concurrency slots, and supported **Decoding Parameters**.
_Avoid_: Engine config, persisted probe cache, runtime telemetry

**Decoding Parameters**:
The per-request generation controls configured on a **Model Node**, such as temperature, sampling cutoffs, penalties, output token limit, and reasoning effort.
_Avoid_: Global model config, server flags

**Observed State**:
The ephemeral runtime status reported by a **Model Node** during operation, including live reachability, probe latency, free concurrency slots, and parameters dynamically rejected by the endpoint.
_Avoid_: Static capabilities, persisted node config

**Effective Configuration**:
The reconciled runtime configuration actually applied to a **Model Node** request after clamping **Decoding Parameters** and resource overrides against **Server Capabilities** and **Observed State**, without mutating persisted user settings.
_Avoid_: Effective parameters, written-back probe config

### Execution and monitoring

**Task**:
A tracked unit of planned work with status, dependencies, and an owning agent inside a session. A lead agent may assign or hand off a **Task** to a **Subagent**.
_Avoid_: Background job, subagent handle

**Subagent**:
A child agent spawned by a parent agent with an isolated context window and tool loop. It runs as either a **Foreground Subagent** or a **Background Subagent**, optionally configured by a **Named Agent**.
_Avoid_: Shell job, helper thread

**Foreground Subagent**:
A **Subagent** explicitly opted into synchronous execution that pauses the parent's tool call until it finishes, with no mid-run promotion to background.
_Avoid_: Default subagent mode, synchronous shell job

**Background Subagent**:
A **Subagent** that runs outside the main conversation **Turn** while the user and lead continue working, submitting tool approvals to the **Permission Queue**, pausing into idle when finished or asking the lead a question, and resuming from its **Session Inbox** on lead **Follow-up** or **Steering**.
_Avoid_: Shell job, background job

**Named Agent**:
A reusable role definition for a **Subagent** that specifies its name, instructions, tool scope, model hint, and permission ceiling, provided as a built-in role, a user or project agent file, or a namespaced entry inside a **Plugin Pack**.
_Avoid_: Domain profile, runtime plugin

**Partial Handoff**:
A bounded wrap-up report or deterministic workspace-change summary returned by a **Subagent** when it stops before completing its assignment, replacing empty failure notices.
_Avoid_: Empty error stub, silent partial exit

**Background Shell Job**:
A detached shell process running outside the active turn and managed separately from a **Background Subagent**. Its live output can be attached to a **Monitor Stream**.
_Avoid_: Background task, subagent task, foreground command

**Background Activity**:
An observable non-foreground operation surfaced in the status bar, tracked live in the **Live Task Dock** for long-lived work (**Background Subagent** and **Background Shell Job**) with a 5-second post-teardown retention window and direct unmount with zero blank height-hold padding, and inspectable in the on-demand **History Inspector** alongside transient system work (**Memory Recall**, **Memory Extraction**, **Memory Consolidation**, precomputed context summaries, and auxiliary model calls) with its activity kind and assigned **Model Node**.
_Avoid_: Hidden job, silent worker, unnamed process

**Permission Queue**:
An ordered queue of pending tool approval requests from a **Background Subagent**. The main interface displays each request without blocking user input.
_Avoid_: Silent non-interactive denial

**Worktree Isolation**:
A dedicated git working tree and branch assigned to the lead agent, a **Subagent**, or a **Task** so isolated edits stay separated from the main workspace until merged. When unavailable, mutating **Background Subagents** serialize by default unless explicitly opted into shared-workspace execution.
_Avoid_: Shared dirty workspace, separate agent vs task worktree, nested worktree

**Monitor Stream**:
A live stdout event feed attached to a new command or an existing **Background Shell Job**. It sends new output lines as events into the active agent loop.
_Avoid_: Polling job output

**Deferred Tool**:
A registered tool whose schema stays out of the model's initial action space until loaded on demand through discovery search.
_Avoid_: Lazy plugin, hidden built-in

**Live LSP**:
An on-demand, pure-stdlib JSON-RPC 2.0 language-server manager that powers the deferred `LspQuery` tool and supplies warm post-edit error diagnostics after file edits, shutting down cleanly on exit.
_Avoid_: Persistent IDE daemon, static-only AST outline

**Plan Mode**:
A strict read-only permission mode that blocks state-mutating actions and restricts spawned **Subagents** to the same read-only boundary.
_Avoid_: Dry-run mode, advisory planning

**Lifecycle Hook**:
A deterministic interception point in the agent loop that runs outside the model to enforce checks, block completion, or inject feedback.
_Avoid_: Prompt reminder, soft guardrail

**Tiered Loop Guard**:
A three-layer, independently peelable loop-detection pipeline progressing from rule-based cycle matching, to state-level zero-progress tracking, to an advisory LLM semantic check dispatched via **Model Tier** (automatically skipped when it shares non-isolated local KV slots with the lead turn). All three layers start enabled by default and can be retired from the bottom up as model capability improves.
_Avoid_: Hardcoded single-layer breaker, deterministic-only loop guard

**Checkpoint**:
An immutable snapshot of workspace files captured before mutating work without altering git commit history.
_Avoid_: Git commit, stash, backup branch

**Rewind**:
A session rollback to an earlier user **Turn** that branches **Conversation History**, restores workspace files from a **Checkpoint**, or both, while saving an undo **Checkpoint** first.
_Avoid_: File-only undo, draft clear

**Turn**:
A complete user-initiated conversation cycle running from prompt submission through one or more **Steps** until the agent finishes and returns to idle or is interrupted.
_Avoid_: Agent run, prompt request, single model call

**Step**:
A single model inference and its complete, paired tool-call batch within an active **Turn**, always finishing its full tool batch without mid-batch skipping or abort.
_Avoid_: Inner turn, tool micro-step, mid-batch cut

**Turn Queue**:
The single ordered user-facing input queue for an active **Turn**, backed by the **Session Inbox** for conversational messages while delivering items via **Steering** or **Follow-up** without aborting in-flight **Steps**, and clearing undelivered items on interruption.
_Avoid_: Dual input queue, mid-turn abort

**Session Inbox**:
The durable, event-sourced log of undelivered messages with monotonic sequence and consumption offsets inside a **Session Bundle**, backing **Turn Queue** delivery via **Steering** and **Follow-up** as well as hub-and-spoke bidirectional messaging between the lead and **Subagents**, clearing unclaimed items on cancellation and never auto-running recovered items after a crash.
_Avoid_: In-memory prompt queue, ephemeral steer buffer

**Priority Mailbox**:
The priority-ordered dispatch view over an agent's **Session Inbox** and runtime signals that processes cancellation ahead of interactive user input, ahead of **Subagent** questions and **Steering**, and ahead of background completion or **Join Barrier** notices.
_Avoid_: Unordered event queue, FIFO-only background queue

**Join Barrier**:
A non-blocking synchronization point registered by the lead agent over a set of **Background Subagents** that releases the lead into idle, suppresses individual completion wakes without blocking urgent user input or **Subagent** questions, and wakes the lead once with a combined summary after every target settles.
_Avoid_: Blocking wait_all, synchronous subagent barrier, busy-wait poll

**Steering**:
The batch delivery of pending plain-text input from the **Turn Queue** at the next **Step** boundary within an active **Turn**, appending to **Conversation History** without rewriting earlier prefixes or interrupting the current **Step**, and downgrading to a **Follow-up** when it misses the final **Step** boundary.
_Avoid_: Mid-stream abort, mid-batch tool skip, prompt rewrite

**Follow-up**:
The FIFO, one-at-a-time launch of a new **Turn** from the **Turn Queue** after the active **Turn** finishes, handling items that missed **Steering**, standalone commands or attachments, and surfaces that deliver only at **Turn** boundaries.
_Avoid_: Separate follow-up queue, post-cancel auto-run

**Local Shell Escape**:
A user-owned shell command invoked directly from the prompt, running in the active local workspace or **Remote Target**, that bypasses **Plan Mode** and injects redacted, bounded output into the next turn's **Conversation History**.
_Avoid_: Model bash tool, unguarded shell bypass

**Remote Target**:
An SSH host and remote working directory that a Penna session targets for workspace operations while keeping the terminal interface, **Model Nodes**, and user state local.
_Avoid_: Remote node, SSH server, remote agent

### Terminal UI and scheduling

**Live Task Dock**:
The ephemeral bottom-most live panel below the status bar that tracks only queued, running, and recently finished long-lived **Background Activity** entries (**Background Subagent** and **Background Shell Job**), prioritizing active work ahead of a 5-second post-teardown retention window with direct unmount and zero blank height-hold padding.
_Avoid_: Persistent footer, fade-out tray, system-activity log

**Task List**:
The ephemeral live checklist anchored above the composer that displays active planned **Tasks** and auto-collapses after all non-cancelled tasks complete, separate from the **Live Task Dock** and `/tasks` full history view.
_Avoid_: Background task list, live dock, task history panel

**History Inspector**:
The on-demand modal viewer that surfaces completed, failed, cancelled, and active **Background Activity** entries (including transient system work) with decoupled detail views (rendering structured **Transcript Cards** for **Subagents** and plain output for **Background Shell Jobs**), separate from the **Live Task Dock** and planned **Tasks**.
_Avoid_: Live dock, nested detail modal, task plan viewer

**Transcript Card**:
A structured, collapsible output block rendered inside the main transcript or **History Inspector** to represent a discrete unit of agent execution (such as a tool invocation, reasoning trace, or **Subagent** run), distinct from full-screen modal panels.
_Avoid_: Output panel, modal card, raw log block

**Diagnostic Warning Sub-row**:
A standalone indented warning line emitted in the transcript stream for non-fatal runtime notices such as missing model judges or endpoint fallback, never mixed into dim status prose or appended to the single-line status bar.
_Avoid_: Inline status-bar error, dim transcript notice

**Resizable Slot Pool**:
A hot-reloadable concurrency quota pool that dynamically resizes active execution permits and immediately drains queued work when **Model Node** or slot settings change, while preserving lead reservations and **Worktree Isolation** locks.
_Avoid_: Static startup semaphore, stale slot snapshot

**Endpoint Request Scheduler**:
An endpoint-scoped hybrid task-lease scheduler unified inside the **Model Node** pool that coordinates competing lead, **Subagent**, and deferred idle workloads on shared-KV endpoints using priority tiers, synchronous lease handoff, turn-boundary soft yield, human-wait grace release, and prefix-affinity aging without engine-side slot pinning.
_Avoid_: Engine slot pinning, per-request HTTP semaphore, second parallel queue

**Blocked Reason**:
A structured scheduling state surfaced on queued **Background Activity** entries explaining why execution has not started, distinguishing concurrency slot exhaustion from shared-workspace serialization.
_Avoid_: Generic pending state, silent stall

**Single Coalesced Render Tick**:
A bounded fixed-cadence screen repaint cycle driven by dirty-flag signaling that batches concurrent stream and timer updates into one synchronized frame write instead of redrawing per token.
_Avoid_: Per-token redraw, unthrottled render loop

**Optimistic Clear**:
A perceptually instant viewport reset that immediately clears the screen and restores cached initial chrome while offloading session archival and history teardown asynchronously without cold-restarting runtime services.
_Avoid_: Synchronous clear, cold runtime re-init

**Completion Menu**:
The inline suggestion list anchored directly below the composer for `/` slash commands, **Skills**, and `@` file paths, separate from approval and question choice pickers.
_Avoid_: Combobox, floating autocomplete popup, inline choice picker

**Slot-Action List**:
A D-pad-only interactive list navigated strictly with arrow keys, `Enter`, and `Esc`, pairing an **Inline Action Strip** on each focused item with a **Creation Slot** whenever the collection supports adding items.
_Avoid_: Vim-hotkey list, bottom ActionBar list, modal CRUD dialog

**Creation Slot**:
A materialized placeholder row at the end of a **Slot-Action List** that transforms in place into an input control or entity form to append a new item and immediately spawns a fresh placeholder beneath it.
_Avoid_: Add hotkey, floating add button, draft placeholder item

**Inline Action Strip**:
The row-local set of visible action buttons rendered beside the focused item in a **Slot-Action List** (or expanded in place on narrow viewports), whose destructive buttons transform in place into a cancel-default confirmation pair.
_Avoid_: Bottom ActionBar, confirmation popup, hidden shortcut hint

**Web Surface**:
The local browser interface launched via `penna web` over `127.0.0.1` that provides multi-project, multi-session visual operation over the same `~/.penna/` state, **Model Nodes**, and **Permission Queue** as the terminal interface.
_Avoid_: Remote web daemon, separate web agent core

**Approval Bar**:
The composer-anchored control strip on the **Web Surface** that renders every pending tool permission and user question from the same source as sidebar attention badges, keeping approvals reachable even when originating from a **Background Subagent** or collapsed card.
_Avoid_: Inline-only approval button, hidden tool-card prompt

**Reconciliation Ledger**:
The client-side state authority on the **Web Surface** that merges historical session snapshots with live event streams so stale fetches never overwrite active turns or discard unsent user drafts.
_Avoid_: Naive response overwrite, client message cache, dual state store

### Context and reuse

**Settings Scope**:
The persistence boundary for user configuration and operational constants, separated into user-global defaults, repository-shared project settings, and machine-local personal overrides. Interactive settings panels expose only user and project scopes, while the local scope stays reserved for runtime-managed personal overrides such as remembered permission approvals.
_Avoid_: Local UI scope, config tier, workspace settings file

**Frozen System Prefix**:
The immutable static system prompt assembled once per session with deterministic **Skill** and **Deferred Tool** ordering so local inference engines retain prefix KV-cache hits across turns, calendar days, and permission mode switches.
_Avoid_: Dynamic system prompt, mutable prefix

**System Reminder**:
A late-bound status note appended to the active turn outside the **Frozen System Prefix** to deliver volatile runtime state such as the current calendar date and active permission mode without invalidating **Conversation History** cache.
_Avoid_: System tail block, per-turn system rewrite

**Skill**:
An on-demand procedural instruction package stored in a **Skill Source** or a **Plugin Pack** and loaded with optional arguments, sibling references, and bounded context budgets.
_Avoid_: Static prompt snippet, runtime plugin

**Skill Source**:
A ranked directory family that holds unprefixed on-demand **Skills**, ordered across Penna, Agents, Claude, Gemini, configured extra paths, and bundled defaults. Higher-ranked sources override lower-ranked sources with the same skill name, whereas namespaced **Skills** from a **Plugin Pack** stay isolated in their pack namespace.
_Avoid_: Flat skill folder

**Plugin Pack**:
A distribution bundle of **Skills**, **Named Agents**, and optional trust-gated **Lifecycle Hooks** or MCP tool servers installed from a **Plugin Marketplace** or repository under a mandatory pack namespace. Declarative assets load immediately, while executable hooks and tool servers stay inactive until explicitly approved by the user, and project-scoped packs require workspace trust.
_Avoid_: Auto-executing plugin, unguarded extension

**Plugin Marketplace**:
A curated catalog repository that indexes installable **Plugin Packs** and their sources for discovery, installation, and updates.
_Avoid_: App store, remote registry daemon

**Session Recap**:
A read-only summary of an active or resumed conversation. It lists the goal, completed work, decisions, and next steps.
_Avoid_: Transcript replay

**Conversation History**:
The ordered sequence of user, assistant, and tool messages belonging to a single session.
_Avoid_: Input history, prompt recall

**Session Bundle**:
The single per-session container that owns a session's **Conversation History**, **Artifacts**, **Subagent** logs, spilled tool outputs, attachments, and lock state as one atomic unit for archiving and deletion, separate from opt-in **Execution Trace** data.
_Avoid_: Flat session files, scattered session files

**Artifact**:
A versioned, human-facing deliverable (such as a **Plan Mode** plan, design report, specification, or static visual) owned by a **Session Bundle** with optional review status, distinct from workspace source files, raw tool spills behind a **Context Pointer**, and cross-session **Memory Store** notes until explicitly exported.
_Avoid_: Session spill, runtime file, workspace scratch file, hosted canvas

**Session Controller Lock**:
An active-owner lease bound to a **Session Bundle** that identifies which interface (terminal or **Web Surface**) holds interactive write control, defaulting secondary viewers to read-only until explicit takeover.
_Avoid_: Write-only file lock, silent dual-writer

**Execution Trace**:
An opt-in, lossless execution log stored per user workspace that captures full prompts, tool schemas, raw tool outputs, model calls, compaction boundaries, and **Subagent** links separately from the always-on session recovery log.
_Avoid_: Session WAL, debug log, training dataset

**Training Trajectory**:
A secret-redacted downstream projection exported from an **Execution Trace** into a standardized training format, either filtered linear SFT chat records or full multi-turn ATIF rollouts for RL and evaluation.
_Avoid_: Raw trace dump, chat transcript

**Context Pointer**:
A compact structured reference placed in **Conversation History** when a tool output or message span is truncated or compacted, pointing to its persisted full content on disk with span metadata and a brief preview for on-demand retrieval.
_Avoid_: Bare ellipsis, dead placeholder, lossy truncation notice

**Post-Compaction File Rehydration**:
The deterministic re-injection of current disk state for recently modified files immediately after **Conversation History** is compacted, falling back to a **Context Pointer** when a file exceeds budget.
_Avoid_: Chronological edit log, summary-only file state

**Anchored Incremental Compaction**:
A compaction pass that preserves the prior structured summary verbatim and merges only newly dropped conversation messages into it, preserving uncleared deltas and shrinking oversized payloads before dropping turns.
_Avoid_: Full lossy re-summarization, unbounded summary concatenation

**Cache-Safe Fork**:
A compaction summary request that keeps the active **Frozen System Prefix**, tool schemas, and **Conversation History** byte-identical and appends only a final summarization instruction so shared-KV inference engines reuse warm prefix cache during summary generation.
_Avoid_: Cold rewrite summary, stripped-prefix summary, sidecar cold anchor

**Clear-at-Ingest**:
Bounding large tool outputs when they first enter **Conversation History** by spilling full content behind a **Context Pointer** before they enter the cached prefix, keeping subsequent turns append-only.
_Avoid_: Mid-history rewrite, retrospective tool clearing, destructive truncation

**Pending Extraction WAL**:
A crash-safe, bounded on-disk write-ahead queue storing deferred **Memory Extraction** work recorded at compaction boundaries on shared-KV endpoints for incremental drainage during idle or session-end windows rather than eagerly on startup or mid-conversation.
_Avoid_: In-memory extraction queue, startup replay batch, pending memory inbox

**Input History**:
The user's cross-session record of submitted prompt lines recalled from the input box with arrow navigation or search, separate from **Conversation History**.
_Avoid_: Conversation history, session turns, last conversation history

**Memory Store**:
A single repository-scoped directory of persistent markdown topic notes, a lightweight index file, and a **Memory Hash Manifest**, shared across git worktrees of the same repository and separate from human-authored instructions. It is read-only to **Subagents**, untrusted workspaces, and single-shot print runs unless explicitly enabled.
_Avoid_: Auto memory, context cache, session log, user memory store

**Memory Hash Manifest**:
A store-local SHA-256 manifest that records expected digests for every topic file. Penna checks it before writes to catch conflicts and warn about external edits.
_Avoid_: Content cache

**Memory Recall**:
The harness-driven mechanism that surfaces relevant entries from a **Memory Store** into an active turn as historical hints requiring live verification, adapting automatically between model-assisted selection and deterministic local matching based on slot capacity without mutating the **Frozen System Prefix** or adding a model tool, and displaying a compact inline status when entries are selected.
_Avoid_: Memory tool, auto memory, memory summary, context dump

**Memory Extraction**:
An automated zero-tool **Background Activity** that distills durable repository facts from trusted interactive session transcripts into the repository's **Memory Store**, skipping slices where the lead agent already wrote memory or received tainted external tool output, pausing mid-conversation batches and deferring pre-compaction capture into the **Pending Extraction WAL** on shared-KV endpoints without an isolated memory **Role Route**, and surfacing a concise status only when entries change.
_Avoid_: Auto memory, pending memory inbox, unconstrained memory agent

**Memory Consolidation**:
A manual or threshold-gated zero-tool **Background Activity** over a **Memory Store** that uses deterministic disk-path, age, and index integrity checks to merge overlapping topic notes, resolve contradictions toward verified truth or newer decisions, and prune stale entries within index budget, surfacing a concise status only when entries change.
_Avoid_: Blind overwrite, live prompt rewrite, auto dream

### Verification and benchmarking

**Offline E2E Suite**:
The deterministic end-to-end verification suite that launches real agent processes against scripted local loopback servers, real filesystems, real git repositories, and real pseudo-terminals without mock tool or model stand-ins.
_Avoid_: Mocked integration test, fake-model E2E

**Live Harness Benchmark**:
A repeatable evaluation run against a real language model endpoint over public objective tasks spanning coding, data analysis, long documents, tool reliability, and security boundaries, graded strictly without speculation and scored on both task success and token efficiency.
_Avoid_: Vibe check, manual demo, base-model-only leaderboard

**Raw Model Baseline**:
A zero-tool, single-turn direct API evaluation against the same **Model Node** on self-contained tasks to establish unassisted model performance without harness tools or retry loops.
_Avoid_: Bare API test, unassisted chat, zero-shot check

**Minimal Tool Loop**:
A transparent, stripped-down reference tool-calling loop exposing only basic file read and shell execution without Penna's system prompt, compaction, loop guard, or context pointers, used to isolate harness engineering from bare tool access.
_Avoid_: Toy agent, mock harness, stripped Penna

**Peer Harness Comparison**:
A controlled head-to-head evaluation that pins the exact same language model endpoint, task sandboxes, timeouts, and objective grader across Penna and a peer coding harness to separate model limits from harness overhead.
_Avoid_: Anecdotal comparison, uncalibrated score chart

**Harness Lift**:
The measured change in objective task pass rate and resource cost when moving from a **Raw Model Baseline** or **Peer Harness Comparison** baseline to Penna under identical tasks, timeouts, and **Model Node** settings.
_Avoid_: Prompt boost, uncalibrated delta, harness gain
