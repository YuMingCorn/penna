---------------------------- MODULE TeamProtocol ----------------------------
EXTENDS FiniteSets, Integers, TLC

CONSTANTS Mates, Tasks, MaxMembers, t1, t2

VARIABLES
    mateState,        \* [Mates -> {"absent", "starting", "working", "idle", "stopped"}]
    mateMode,         \* [Mates -> {"none", "plan", "default"}]
    awaitingPlan,     \* [Mates -> BOOLEAN]  (Teammate.awaiting_plan)
    requiredPlan,     \* [Mates -> BOOLEAN]  (spawned with require_plan_approval=True)
    leadApprovedPlan, \* [Mates -> BOOLEAN]  (lead sent plan_approval_response approve=True)
    shutdownRequested,\* [Mates -> BOOLEAN]  (lead sent shutdown_request)
    shutdownApproved, \* [Mates -> BOOLEAN]  (Teammate.shutdown_approved)
    hasMail,          \* [Mates -> BOOLEAN]  (Mailbox(m)._items non-empty)
    claimedTask,      \* [Mates -> Tasks \cup {"none"}]
    taskStatus,       \* [Tasks -> {"pending", "in_progress", "completed"}]
    taskOwner         \* [Tasks -> Mates \cup {"none"}]

vars == <<mateState, mateMode, awaitingPlan, requiredPlan, leadApprovedPlan,
          shutdownRequested, shutdownApproved, hasMail, claimedTask, taskStatus, taskOwner>>

MateSymmetry == Permutations(Mates)

BlockedBy(t) == IF t = t2 THEN {t1} ELSE {}

OnlineMates == {m \in Mates : mateState[m] \in {"starting", "working", "idle"}}

Init ==
    /\ mateState         = [m \in Mates |-> "absent"]
    /\ mateMode          = [m \in Mates |-> "none"]
    /\ awaitingPlan      = [m \in Mates |-> FALSE]
    /\ requiredPlan      = [m \in Mates |-> FALSE]
    /\ leadApprovedPlan  = [m \in Mates |-> FALSE]
    /\ shutdownRequested = [m \in Mates |-> FALSE]
    /\ shutdownApproved  = [m \in Mates |-> FALSE]
    /\ hasMail           = [m \in Mates |-> FALSE]
    /\ claimedTask       = [m \in Mates |-> "none"]
    /\ taskStatus        = [t \in Tasks |-> "pending"]
    /\ taskOwner         = [t \in Tasks |-> "none"]

\* Team.spawn (agent_harness/task/team.py:177-206)
LeadSpawn(m, reqPlan) ==
    /\ mateState[m] = "absent"
    /\ Cardinality(OnlineMates) < MaxMembers
    /\ mateState'         = [mateState EXCEPT ![m] = "starting"]
    /\ mateMode'          = [mateMode EXCEPT ![m] = IF reqPlan THEN "plan" ELSE "default"]
    /\ awaitingPlan'      = [awaitingPlan EXCEPT ![m] = reqPlan]
    /\ requiredPlan'      = [requiredPlan EXCEPT ![m] = reqPlan]
    /\ leadApprovedPlan'  = [leadApprovedPlan EXCEPT ![m] = FALSE]
    /\ shutdownRequested' = [shutdownRequested EXCEPT ![m] = FALSE]
    /\ shutdownApproved'  = [shutdownApproved EXCEPT ![m] = FALSE]
    /\ claimedTask'       = [claimedTask EXCEPT ![m] = "none"]
    /\ UNCHANGED <<hasMail, taskStatus, taskOwner>>

\* Team._run -> _query entry (agent_harness/task/team.py:208-218)
MateStartInitialQuery(m) ==
    /\ mateState[m] = "starting"
    /\ mateState' = [mateState EXCEPT ![m] = "working"]
    /\ UNCHANGED <<mateMode, awaitingPlan, requiredPlan, leadApprovedPlan,
                   shutdownRequested, shutdownApproved, hasMail, claimedTask, taskStatus, taskOwner>>

\* Team._query exit (agent_harness/task/team.py:213)
MateFinishQuery(m) ==
    /\ mateState[m] = "working"
    /\ mateState'   = [mateState EXCEPT ![m] = "idle"]
    /\ claimedTask' = [claimedTask EXCEPT ![m] = "none"]
    /\ UNCHANGED <<mateMode, awaitingPlan, requiredPlan, leadApprovedPlan,
                   shutdownRequested, shutdownApproved, hasMail, taskStatus, taskOwner>>

\* Team._run mail wakeup (agent_harness/task/team.py:219-222)
MateDrainMail(m) ==
    /\ mateState[m] = "idle"
    /\ ~shutdownApproved[m]
    /\ hasMail[m]
    /\ hasMail'   = [hasMail EXCEPT ![m] = FALSE]
    /\ mateState' = [mateState EXCEPT ![m] = "working"]
    /\ UNCHANGED <<mateMode, awaitingPlan, requiredPlan, leadApprovedPlan,
                   shutdownRequested, shutdownApproved, claimedTask, taskStatus, taskOwner>>

\* Team._run -> _claim_next -> TaskStore.claim (team.py:225-229, 276-285; store.py:181-213, 223-227)
MateAutoClaim(m, t) ==
    /\ mateState[m] = "idle"
    /\ ~shutdownApproved[m]
    /\ ~hasMail[m]
    /\ ~awaitingPlan[m]
    /\ mateMode[m] # "plan"
    /\ taskStatus[t] = "pending"
    /\ taskOwner[t] = "none"
    /\ \A b \in BlockedBy(t) : taskStatus[b] = "completed"
    /\ taskStatus'  = [taskStatus EXCEPT ![t] = "in_progress"]
    /\ taskOwner'   = [taskOwner EXCEPT ![t] = m]
    /\ claimedTask' = [claimedTask EXCEPT ![m] = t]
    /\ mateState'   = [mateState EXCEPT ![m] = "working"]
    /\ UNCHANGED <<mateMode, awaitingPlan, requiredPlan, leadApprovedPlan,
                   shutdownRequested, shutdownApproved, hasMail>>

\* TaskStore.update(t, status="completed") (agent_harness/task/store.py:162-208)
MateCompleteTask(m, t) ==
    /\ mateState[m] = "working"
    /\ taskStatus[t] = "in_progress"
    /\ taskOwner[t] = m
    /\ taskStatus' = [taskStatus EXCEPT ![t] = "completed"]
    /\ UNCHANGED <<mateState, mateMode, awaitingPlan, requiredPlan, leadApprovedPlan,
                   shutdownRequested, shutdownApproved, hasMail, claimedTask, taskOwner>>

\* Team.send("lead", recip, kind="plan_approval_response", approve=approve)
\* Matches Team.send and Team._apply_protocol (agent_harness/task/team.py:152-172):
\*   - only lead may send plan_approval_response
\*   - awaiting_plan is cleared only when approve = TRUE
LeadSendPlanResponse(recip, approve) ==
    /\ recip \in Mates
    /\ mateState[recip] \in {"starting", "working", "idle"}
    /\ awaitingPlan[recip]
    /\ awaitingPlan' = IF approve
                       THEN [awaitingPlan EXCEPT ![recip] = FALSE]
                       ELSE awaitingPlan
    /\ mateMode' = IF approve
                   THEN [mateMode EXCEPT ![recip] = "default"]
                   ELSE mateMode
    /\ leadApprovedPlan' = IF approve
                           THEN [leadApprovedPlan EXCEPT ![recip] = TRUE]
                           ELSE leadApprovedPlan
    /\ hasMail' = [hasMail EXCEPT ![recip] = TRUE]
    /\ UNCHANGED <<mateState, requiredPlan, shutdownRequested, shutdownApproved, claimedTask,
                   taskStatus, taskOwner>>

\* Team.send("lead", m, kind="shutdown_request") (agent_harness/task/team.py:144-157)
LeadSendShutdownRequest(m) ==
    /\ mateState[m] = "idle"
    /\ ~shutdownApproved[m]
    /\ ~hasMail[m]
    /\ shutdownRequested' = [shutdownRequested EXCEPT ![m] = TRUE]
    /\ hasMail' = [hasMail EXCEPT ![m] = TRUE]
    /\ UNCHANGED <<mateState, mateMode, awaitingPlan, requiredPlan, leadApprovedPlan,
                   shutdownApproved, claimedTask, taskStatus, taskOwner>>

\* Team.send(m, "lead", kind="shutdown_response", approve=True) (agent_harness/task/team.py:161-162)
MateApproveShutdown(m) ==
    /\ mateState[m] = "working"
    /\ shutdownRequested[m]
    /\ ~shutdownApproved[m]
    /\ shutdownApproved' = [shutdownApproved EXCEPT ![m] = TRUE]
    /\ UNCHANGED <<mateState, mateMode, awaitingPlan, requiredPlan, leadApprovedPlan,
                   shutdownRequested, hasMail, claimedTask, taskStatus, taskOwner>>

\* Team._run exit when shutdown_approved is True (agent_harness/task/team.py:219, 235-236)
MateStopAfterShutdown(m) ==
    /\ mateState[m] = "idle"
    /\ shutdownApproved[m]
    /\ mateState' = [mateState EXCEPT ![m] = "stopped"]
    /\ UNCHANGED <<mateMode, awaitingPlan, requiredPlan, leadApprovedPlan,
                   shutdownRequested, shutdownApproved, hasMail, claimedTask, taskStatus, taskOwner>>

\* TaskStore.update(t, status="pending") (agent_harness/task/store.py:190-196)
\* Rejects reopening a completed task while any dependent task is in_progress.
LeadReopenTask(t) ==
    /\ taskStatus[t] = "completed"
    /\ \A d \in Tasks : (t \in BlockedBy(d)) => taskStatus[d] # "in_progress"
    /\ taskStatus' = [taskStatus EXCEPT ![t] = "pending"]
    /\ UNCHANGED <<mateState, mateMode, awaitingPlan, requiredPlan, leadApprovedPlan,
                   shutdownRequested, shutdownApproved, hasMail, claimedTask, taskOwner>>

\* Valid terminal state: all mates are absent or stopped.
Done ==
    /\ OnlineMates = {}
    /\ \E m \in Mates : mateState[m] = "stopped"
    /\ UNCHANGED vars

Next ==
    \/ \E m \in Mates, reqPlan \in BOOLEAN : LeadSpawn(m, reqPlan)
    \/ \E m \in Mates : MateStartInitialQuery(m)
    \/ \E m \in Mates : MateFinishQuery(m)
    \/ \E m \in Mates : MateDrainMail(m)
    \/ \E m \in Mates, t \in Tasks : MateAutoClaim(m, t)
    \/ \E m \in Mates, t \in Tasks : MateCompleteTask(m, t)
    \/ \E r \in Mates, a \in BOOLEAN : LeadSendPlanResponse(r, a)
    \/ \E m \in Mates : LeadSendShutdownRequest(m)
    \/ \E m \in Mates : MateApproveShutdown(m)
    \/ \E m \in Mates : MateStopAfterShutdown(m)
    \/ \E t \in Tasks : LeadReopenTask(t)
    \/ Done

Spec == Init /\ [][Next]_vars

\* ---- Invariants ----

OnlineLimit ==
    Cardinality(OnlineMates) <= MaxMembers

\* A teammate spawned with require_plan_approval=True stays in read-only plan mode
\* until lead sends plan_approval_response(approve=True).
PlanGateEnforced ==
    \A m \in Mates :
        (m \in OnlineMates /\ requiredPlan[m] /\ ~leadApprovedPlan[m])
            => mateMode[m] = "plan"

\* A teammate still in read-only plan mode never auto-claims a task.
NoClaimInPlanMode ==
    \A m \in Mates :
        (m \in OnlineMates /\ mateMode[m] = "plan")
            => claimedTask[m] = "none"

\* No task is in_progress while any of its blockedBy prerequisites is not completed.
DepsCompletedBeforeProgress ==
    \A t \in Tasks :
        taskStatus[t] = "in_progress"
            => (\A b \in BlockedBy(t) : taskStatus[b] = "completed")

\* Every in_progress task has an owner, and no two teammates hold the same task.
SingleTaskOwner ==
    /\ \A t \in Tasks : taskStatus[t] = "in_progress" => taskOwner[t] # "none"
    /\ \A m1, m2 \in Mates :
        (m1 # m2 /\ claimedTask[m1] # "none") => claimedTask[m1] # claimedTask[m2]

=============================================================================
