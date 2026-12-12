# Penna

Penna is a general-purpose local terminal agent that connects user sessions to configured model endpoints, tools, skills, hooks, memory, and background subagents.

## Language

### Model routing

**Model Node**:
A user-configured language model endpoint with its provider identity, connection target, and verified health status. A fresh start has zero **Model Nodes**.
_Avoid_: Default node, synthetic fallback endpoint

**Role Route**:
A binding that assigns an agent role such as lead, subagent, classifier, or compact to a **Model Node**. A role stays unassigned until a user binds a node.
_Avoid_: Model preset, hardwired route

**Health Probe**:
A live network GET request to a **Model Node** that checks reachability and records actual latency in milliseconds or a failure reason.
_Avoid_: Stubbed health check, zero-millisecond OK

### Execution and monitoring

**Task**:
A tracked unit of planned work with status, dependencies, and an owning agent inside a session. A lead agent may assign or hand off a **Task** to a **Background Subagent**.
_Avoid_: Background job, subagent handle

**Background Subagent**:
A child agent that runs outside the main conversation turn while the user continues typing. It submits approval requests to the **Permission Queue** and delivers its result when finished.
_Avoid_: Blocking subagent, shell job

**Background Shell Job**:
A detached shell process running outside the active turn and managed separately from a **Background Subagent**. Its live output can be attached to a **Monitor Stream**.
_Avoid_: Background task, subagent task, foreground command

**Permission Queue**:
An ordered queue of pending tool approval requests from a **Background Subagent**. The main interface displays each request without blocking user input.
_Avoid_: Silent non-interactive denial

**Worktree Isolation**:
A dedicated git working tree and branch assigned to a **Background Subagent** or **Task** so concurrent file edits stay isolated from the main workspace until merged.
_Avoid_: Shared dirty workspace, separate agent vs task worktree

**Monitor Stream**:
A live stdout event feed attached to a new command or an existing **Background Shell Job**. It sends new output lines as events into the active agent loop.
_Avoid_: Polling job output

**Deferred Tool**:
A registered tool whose schema stays out of the model's initial action space until loaded on demand through discovery search.
_Avoid_: Lazy plugin, hidden built-in

**Plan Mode**:
A strict read-only permission mode that blocks state-mutating actions and restricts spawned **Background Subagents** to the same read-only boundary.
_Avoid_: Dry-run mode, advisory planning

**Lifecycle Hook**:
A deterministic interception point in the agent loop that runs outside the model to enforce checks, block completion, or inject feedback.
_Avoid_: Prompt reminder, soft guardrail

**Checkpoint**:
An immutable snapshot of workspace files captured before mutating work without altering git commit history.
_Avoid_: Git commit, stash, backup branch

**Rewind**:
A session rollback to an earlier user turn that branches **Conversation History**, restores workspace files from a **Checkpoint**, or both, while saving an undo **Checkpoint** first.
_Avoid_: File-only undo, draft clear

### Context and reuse

**Skill**:
An on-demand procedural instruction package stored in a **Skill Source** and loaded with optional arguments, sibling references, and bounded context budgets.
_Avoid_: Static prompt snippet, runtime plugin

**Skill Source**:
A ranked directory family that holds on-demand **Skills**, ordered across Penna, Agents, Claude, Gemini, and configured extra paths. Higher-ranked sources override lower-ranked sources with the same skill name.
_Avoid_: Flat skill folder

**Meta-Skill**:
An on-demand skill stored in a **Skill Source** that drafts, evaluates, trims, and tunes trigger descriptions for other skills using progressive disclosure without adding new runtime tools.
_Avoid_: Tool generator, built-in skill wizard

**Session Recap**:
A read-only summary of an active or resumed conversation. It lists the goal, completed work, decisions, and next steps.
_Avoid_: Transcript replay

**Conversation History**:
The ordered sequence of user, assistant, and tool messages belonging to a single session.
_Avoid_: Input history, prompt recall

**Input History**:
The user's cross-session record of submitted prompt lines recalled from the input box with arrow navigation or search, separate from **Conversation History**.
_Avoid_: Conversation history, session turns, last conversation history

**Memory Store**:
A scoped directory of persistent markdown topic notes, an index file, and a **Memory Hash Manifest**. Penna keeps one store per project and one user store shared across all projects.
_Avoid_: Context cache, session log

**Memory Hash Manifest**:
A store-local SHA-256 manifest that records expected digests for every topic file. Penna checks it before writes to catch conflicts and warn about external edits.
_Avoid_: Content cache

**Memory Extraction**:
An automated background distillation pass that captures durable facts and preferences from session transcripts into a **Memory Store** without running tools.
_Avoid_: Manual note copy, unconstrained memory agent
