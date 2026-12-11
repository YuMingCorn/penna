# Penna

Penna is a local terminal coding and office agent that connects user sessions to configured model endpoints, tools, skills, memory, and background subagents.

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

**Background Subagent**:
A child agent that runs outside the main conversation turn while the user continues typing. It submits approval requests to the **Permission Queue** and delivers its result when finished.
_Avoid_: Blocking subagent

**Permission Queue**:
An ordered queue of pending tool approval requests from a **Background Subagent**. The main interface displays each request without blocking user input.
_Avoid_: Silent non-interactive denial

**Worktree Isolation**:
A dedicated git working tree assigned to a **Background Subagent**. It keeps concurrent file edits separate from the main workspace and other subagents.
_Avoid_: Shared dirty workspace

**Monitor Stream**:
A live stdout event feed attached to a new command or an existing background shell job. It sends new output lines as events into the active agent loop.
_Avoid_: Polling job output

### Context and reuse

**Skill Source**:
A ranked directory family that holds on-demand Skills, ordered across Penna, Agents, Claude, Gemini, and configured extra paths. Higher-ranked sources override lower-ranked sources with the same skill name.
_Avoid_: Flat skill folder

**Session Recap**:
A read-only summary of an active or resumed conversation. It lists the goal, completed work, decisions, and next steps.
_Avoid_: Transcript replay

**Memory Store**:
A scoped directory of persistent markdown topic notes, an index file, and a **Memory Hash Manifest**. Penna keeps one store per project and one user store shared across all projects.
_Avoid_: Context cache, session log

**Memory Hash Manifest**:
A store-local SHA-256 manifest that records expected digests for every topic file. Penna checks it before writes to catch conflicts and warn about external edits.
_Avoid_: Content cache
