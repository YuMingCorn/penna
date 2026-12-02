---
name: verify-team-protocol
description: Formally verify multi-agent team protocol and shared task-store invariants (plan-approval gating, online member limit, task dependency ordering, single task ownership) with TLA+ and TLC. Use before finishing any change to agent_harness/task/team.py or agent_harness/task/store.py.
---

# Verify Team Protocol and Task Coordination

This skill checks five protocol safety properties across `agent_harness/task/team.py` and `agent_harness/task/store.py` using an exhaustive TLA+ model checked by TLC.

## Properties Checked

- `OnlineLimit`: At most `MaxMembers` teammates are online (`starting`, `working`, or `idle`) at once. Harm if broken: runaway concurrent agent sessions exhaust local model slots and resources.
- `PlanGateEnforced`: A teammate spawned with `require_plan_approval=True` stays in read-only `plan` mode until `lead` sends `plan_approval_response` with `approve=True`. Harm if broken: an unapproved teammate can edit files or run mutating commands.
- `NoClaimInPlanMode`: A teammate still in read-only `plan` mode never auto-claims a task from `TaskStore`. Harm if broken: a plan-restricted teammate claims and blocks work it cannot execute.
- `DepsCompletedBeforeProgress`: No task is `in_progress` while any task in its `blockedBy` list is not `completed`. Harm if broken: an agent starts work on downstream tasks before prerequisites finish.
- `SingleTaskOwner`: Every `in_progress` task has an owner, and two teammates never hold the same task at the same time. Harm if broken: two agents race on the same task and overwrite each other's changes.

## Coverage Record

Last verified sync commit: `143795c5ea7c38a0178cf52e42e7a3980367c7f2`

Covered files and functions:
- `agent_harness/task/team.py`:
  - `Team.spawn` -> `LeadSpawn`
  - `Team._run` and `Team._query` -> `MateStartInitialQuery`, `MateFinishQuery`, `MateDrainMail`, `MateStopAfterShutdown`
  - `Team._claim_next` -> `MateAutoClaim`
  - `Team.send` and `Team._apply_protocol` -> `LeadSendPlanResponse`, `LeadSendShutdownRequest`, `MateApproveShutdown`
- `agent_harness/task/store.py`:
  - `TaskStore.claim` and `TaskStore.available` -> `MateAutoClaim`
  - `TaskStore.update` -> `MateCompleteTask`, `LeadReopenTask`

Check whether a change touches covered code:

```powershell
git diff 143795c5ea7c38a0178cf52e42e7a3980367c7f2 -- agent_harness/task/team.py agent_harness/task/store.py
```

If that diff is non-empty, inspect every changed function above before running the check. Update `TeamProtocol.tla` first if the code's state transitions changed, and update the sync commit above only after you confirm that `TeamProtocol.tla` matches the code at the new commit.

## Model Files

- Spec: `.agent/skills/verify-team-protocol/TeamProtocol.tla`
- Config: `.agent/skills/verify-team-protocol/TeamProtocol.cfg`
- Plain-language view for `/statechart`: `.agent/skills/verify-team-protocol/TeamProtocol.view.mjs`

## How to Run

### 1. Ensure pinned TLC (`tla2tools.jar` v1.7.4) is available

Requires Java 11 or later on `PATH`. Download the pinned jar once into the local user cache (outside the repo):

```powershell
$jarDir = Join-Path $env:LOCALAPPDATA "tlaplus\v1.7.4"
New-Item -ItemType Directory -Force -Path $jarDir | Out-Null
$jar = Join-Path $jarDir "tla2tools.jar"
if (-not (Test-Path $jar)) {
    Invoke-WebRequest -Uri "https://github.com/tlaplus/tlaplus/releases/download/v1.7.4/tla2tools.jar" -OutFile $jar
}
```

### 2. Read every result with `/statechart`

Run `/statechart` against `.agent/skills/verify-team-protocol/TeamProtocol.tla` using `.agent/skills/verify-team-protocol/TeamProtocol.cfg` and `.agent/skills/verify-team-protocol/TeamProtocol.view.mjs`, with `TLA2TOOLS` pointing to `$env:LOCALAPPDATA\tlaplus\v1.7.4\tla2tools.jar` and output directed to a temporary directory outside the repo.

`/statechart` runs TLC, checks every invariant, prints the shortest counterexample path in plain words for each violation, and draws a state chart when all invariants pass.

For a quick standalone TLC check (stops at the first invariant violation):

```powershell
$jar = Join-Path $env:LOCALAPPDATA "tlaplus\v1.7.4\tla2tools.jar"
$meta = Join-Path $env:TEMP "tlc-team-protocol"
java -XX:+UseParallelGC -cp $jar tlc2.TLC -metadir $meta -config ".agent\skills\verify-team-protocol\TeamProtocol.cfg" ".agent\skills\verify-team-protocol\TeamProtocol.tla"
```

If standalone TLC writes `TeamProtocol_TTrace_*` files beside the spec, delete them before finishing.

## Baseline Status

All five invariants (`OnlineLimit`, `PlanGateEnforced`, `NoClaimInPlanMode`, `DepsCompletedBeforeProgress`, `SingleTaskOwner`) and `NoDeadlock` hold across all 9,421 reachable states after fixing the three defects found at commit `143795c5ea7c38a0178cf52e42e7a3980367c7f2`:

1. `Team.send` and `Team._apply_protocol` now restrict `plan_approval_response` to `sender == "lead"`.
2. `Team._apply_protocol` clears `awaiting_plan` only when `approve` is `True`, and `Team._run` also skips auto-claiming while `mode == "plan"`.
3. `TaskStore.update` rejects reopening a `completed` task while any dependent task is `in_progress`, and rejects adding incomplete blockers to an `in_progress` task.

Update `Last verified sync commit` in the Coverage Record after committing these changes.

## Reading Results: Real Bug vs Modeling Error

When an invariant fails:
1. Read the shortest counterexample path from `/statechart`.
2. Walk each step against the exact Python lines listed in the Coverage Record.
3. If every step in the path is legal in the current Python code, it is a real bug. Report the counterexample in the code's words (methods, fields, and states).
4. If a step in the path is impossible in the current Python code (for example, a missing precondition in `TeamProtocol.tla` that already exists in `team.py` or `store.py`), it is a modeling error. Fix `TeamProtocol.tla` to match the code and re-run `/statechart`.

## Updating the Verification After Intentional Changes

1. Update the affected action or invariant in `.agent/skills/verify-team-protocol/TeamProtocol.tla` (and `.agent/skills/verify-team-protocol/TeamProtocol.view.mjs` if new states or actions were added).
2. Confirm that any newly passing invariant still fails on a scratch broken variant (for example, with the new guard removed).
3. Run `/statechart` and verify that all expected invariants hold with no unchecked rules.
4. Update the `Last verified sync commit` in this file to the new commit hash only after confirming the model matches the code at that commit.

## Scope, Bounds, and Exclusions

- Verified bounds: 2 teammates (`Mates = {m1, m2}` with `SYMMETRY MateSymmetry`), `MaxMembers = 2`, 2 tasks (`Tasks = {t1, t2}` with `t2` blocked by `t1`), each teammate slot spawned at most once, lead in `default` mode.
- Note on `OnlineLimit`: Because the default config sets `Cardinality(Mates) = MaxMembers = 2` to keep the full state space under 35,000 states while still allowing two teammates to interact, `OnlineLimit` only becomes non-vacuous if you temporarily set `MaxMembers = 1` (or add `m3` to `Mates`) when editing `Team.spawn`.
- Assumptions: `TaskStore._locked()` serializes `claim` and `update` calls atomically; `Team.send` delivers to in-memory `Mailbox` atomically.
- Not covered: takeover of an `in_progress` task whose claiming process died (`TaskStore._claimer_is_gone`; the model has no process death and `MateAutoClaim` needs an unowned task), `TaskStore.update(..., add_blocked_by=...)` dynamic dependency edits, git worktree creation and merge conflicts in `agent_harness/task/worktree.py`, background subagent task state machine in `agent_harness/task/runner.py` (`BackgroundTaskRunner`), recursive `AgentTool` delegation in `agent_harness/task/subagent.py`, `TeammateIdle` notification hook side effects in `Team._query`, LLM prompt compliance, and `PermissionEngine` rule evaluation.
