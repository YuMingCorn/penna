------------------------- MODULE ToolTurnLifecycle -------------------------
(***************************************************************************
 * Formal model of Penna's streaming tool execution, early launch,
 * stream restart / abort, foreground batching, user interrupt, and
 * session tool-call / tool-result pairing.
 *
 * Covered source code (sync: uncommitted mid-turn steering changes after dfbb51a7b557b667763511ccf94e886b62425a41):
 *   - src/penna/runtime/loop.py:
 *       TurnRunner.stream_model_turn, TurnRunner._take,
 *       TurnRunner._steerable, TurnRunner._discard_for_steering,
 *       TurnRunner._discard_repetition, TurnRunner.execute_tool_batch,
 *       TurnRunner.interrupt, TurnRunner._close_pending, query
 *   - src/penna/runtime/executor.py:
 *       StreamingToolExecutor.maybe_launch, _prepare_early, _prepare,
 *       adopt_finished_early_results, cancel_nowait, cancel, _settle_unclaimed,
 *       _claim, finish, _finish, _run_call, _resolve, _checkpoint
 *   - src/penna/context/session.py:
 *       Session.repair, _unanswered
 *   - src/penna/model/client.py:
 *       OpenAIModel.stream (tool_calls SSE index/delta forwarding)
 *   - src/penna/model/pool.py:
 *       ModelPool._stream_chain (mid-stream ev.StreamRestart)
 *
 * Bounds:
 *   - One model turn with Calls = {1, 2} (Python call indices 0 and 1).
 *   - max_parallel = 2, lead agent with checkpoints enabled.
 *   - At most one StreamRestart (streamGen in {1, 2}).
 *   - At most one mid-turn steer per turn (both steering actions are terminal).
 *   - Distinct tool_call_ids per turn.
 ***************************************************************************)

EXTENDS Naturals, FiniteSets

Calls == {1, 2}

VARIABLES
    phase,              \* "streaming" | "finish_claim" | "finish_resolve" |
                        \* "finish_settle" | "finish_checkpoint" | "finish_batch" |
                        \* "committed" | "aborted_stream" | "interrupted" |
                        \* "steered_stream" | "steered_batch"
    streamGen,          \* 1 | 2  (incremented by StreamRestart)
    streamed,           \* [Calls -> {"none", "started", "args_same_parsed", "args_invalid"}]
    callKind,           \* [Calls -> {"read", "write"}]  initial tool kind
    prefixOk,           \* BOOLEAN: StreamingToolExecutor._prefix_ok
    execClosed,         \* BOOLEAN: StreamingToolExecutor._closed
    earlyPrep,          \* [Calls -> {"none", "running", "wait_prev", "done_true", "done_false"}]
    earlyDec,           \* [Calls -> {"unset", "allow_ro", "allow_write", "ask", "deny"}]
    earlyTask,          \* [Calls -> {"none", "running", "cancelling", "done", "cancelled"}]
    abandonedRunning,   \* BOOLEAN: unawaited early task from a prior StreamRestart executor
    claimed,            \* [Calls -> BOOLEAN]: matched by _claim(c) in _finish Loop 1
    resolveIdx,         \* 1..3: cursor in _finish Loop 2
    callAllowed,        \* [Calls -> {"unset", "allow", "deny"}]
    callEffKind,        \* [Calls -> {"read", "write"}]: kind after before_tool hook
    checkpointTaken,    \* BOOLEAN: cp_taken[0]
    fgTask,             \* [Calls -> {"none", "running", "done"}]
    execCount,          \* [Calls -> 0..2]: times _run_tool started for call i in current streamGen
    resultReady,        \* [Calls -> BOOLEAN]: c.result /= None
    assistantCommitted, \* BOOLEAN: session.append(assistant_msg) executed
    committedCalls,     \* SUBSET Calls: tool_calls in committed assistant message
    toolMsgCount        \* [Calls -> 0..2]: count of role="tool" messages appended per call

vars == <<
    phase, streamGen, streamed, callKind, prefixOk, execClosed,
    earlyPrep, earlyDec, earlyTask, abandonedRunning,
    claimed, resolveIdx, callAllowed, callEffKind,
    checkpointTaken, fgTask, execCount, resultReady,
    assistantCommitted, committedCalls, toolMsgCount
>>

\* Helpers -----------------------------------------------------------------

StreamedCalls == {i \in Calls : streamed[i] /= "none"}

IsParallelCall(i) ==
    callAllowed[i] = "allow" /\ callEffKind[i] = "read"

InSameParallelBatch ==
    committedCalls = {1, 2} /\ IsParallelCall(1) /\ IsParallelCall(2)

CanAdoptEarly(i) ==
    /\ ~resultReady[i]
    /\ earlyPrep[i] /= "none"
    /\ streamed[i] \in {"started", "args_same_parsed"} \* _claim(c) matches raw_args or validated args
    /\ callAllowed[i] /= "deny"       \* c.error is None
    /\ earlyTask[i] = "done"

ClaimMatches(i) ==
    earlyPrep[i] /= "none" /\ streamed[i] \in {"started", "args_same_parsed"}

\* An early task for call i is executing (running or unawaited cancelling)
EarlyActive(i) == earlyTask[i] \in {"running", "cancelling"}

\* Any write tool is currently executing in the foreground
WriteRunning(i) == fgTask[i] = "running" /\ callEffKind[i] = "write"

\* Another tool (foreground, unclaimed early, or abandoned from StreamRestart) is executing
OtherToolActive(i) ==
    \/ \E j \in Calls : j /= i /\ fgTask[j] = "running"
    \/ \E j \in Calls : EarlyActive(j) /\ ~(claimed[j] /\ fgTask[j] = "running")
    \/ abandonedRunning

\* Initial State -----------------------------------------------------------

Init ==
    /\ phase = "streaming"
    /\ streamGen = 1
    /\ streamed = [i \in Calls |-> "none"]
    /\ callKind = [i \in Calls |-> "read"]
    /\ prefixOk = TRUE
    /\ execClosed = FALSE
    /\ earlyPrep = [i \in Calls |-> "none"]
    /\ earlyDec = [i \in Calls |-> "unset"]
    /\ earlyTask = [i \in Calls |-> "none"]
    /\ abandonedRunning = FALSE
    /\ claimed = [i \in Calls |-> FALSE]
    /\ resolveIdx = 1
    /\ callAllowed = [i \in Calls |-> "unset"]
    /\ callEffKind = [i \in Calls |-> "read"]
    /\ checkpointTaken = FALSE
    /\ fgTask = [i \in Calls |-> "none"]
    /\ execCount = [i \in Calls |-> 0]
    /\ resultReady = [i \in Calls |-> FALSE]
    /\ assistantCommitted = FALSE
    /\ committedCalls = {}
    /\ toolMsgCount = [i \in Calls |-> 0]

\* Streaming Phase (loop.py: stream_model_turn, _take) ---------------------

\* Stream emits ToolCallStart(0) + initial valid args.
\* loop.py:695-703
StreamStartCall1 ==
    /\ phase = "streaming"
    /\ streamed[1] = "none"
    /\ \E k \in {"read", "write"} :
        /\ streamed' = [streamed EXCEPT ![1] = "started"]
        /\ callKind' = [callKind EXCEPT ![1] = k]
        /\ callEffKind' = [callEffKind EXCEPT ![1] = k]
    /\ UNCHANGED <<phase, streamGen, prefixOk, execClosed, earlyPrep, earlyDec,
                   earlyTask, abandonedRunning, claimed, resolveIdx, callAllowed,
                   checkpointTaken, fgTask, execCount, resultReady,
                   assistantCommitted, committedCalls, toolMsgCount>>

\* Stream emits ToolCallStart(1): first calls maybe_launch(0) on call 1,
\* then registers call 2.
\* loop.py:695-700, executor.py:261-279
StreamStartCall2 ==
    /\ phase = "streaming"
    /\ streamed[1] = "started"
    /\ streamed[2] = "none"
    /\ \E k \in {"read", "write"} :
        /\ streamed' = [streamed EXCEPT ![2] = "started"]
        /\ callKind' = [callKind EXCEPT ![2] = k]
        /\ callEffKind' = [callEffKind EXCEPT ![2] = k]
        /\ IF ~execClosed /\ prefixOk /\ callKind[1] = "read"
           THEN /\ earlyPrep' = [earlyPrep EXCEPT ![1] = "running"]
                /\ prefixOk' = prefixOk
           ELSE /\ earlyPrep' = earlyPrep
                /\ prefixOk' = FALSE
    /\ UNCHANGED <<phase, streamGen, execClosed, earlyDec, earlyTask,
                   abandonedRunning, claimed, resolveIdx, callAllowed,
                   checkpointTaken, fgTask, execCount, resultReady,
                   assistantCommitted, committedCalls, toolMsgCount>>

\* Late ToolCallArgsDelta(index=0) arrives after ToolCallStart(1) already
\* triggered maybe_launch(0). Because call 1 already passed _strict_args
\* (complete valid JSON object), appending a suffix can only either:
\*   - "args_same_parsed": repair_tool_json + validate_args produces the same
\*     validated args (trailing whitespace or salvaged suffix) -> _claim matches
\*   - "args_invalid": parse/validation fails -> _finish Loop 1 sets c.error
\*     so foreground never calls _run_tool a second time.
\* client.py:646-654, loop.py:729-731, executor.py:390-436
StreamLateArgsDeltaCall1 ==
    /\ phase = "streaming"
    /\ streamed[1] = "started"
    /\ streamed[2] = "started"
    /\ earlyPrep[1] /= "none"
    /\ \E outcome \in {"args_same_parsed", "args_invalid"} :
        streamed' = [streamed EXCEPT ![1] = outcome]
    /\ UNCHANGED <<phase, streamGen, callKind, prefixOk, execClosed, earlyPrep,
                   earlyDec, earlyTask, abandonedRunning, claimed, resolveIdx,
                   callAllowed, callEffKind, checkpointTaken, fgTask, execCount,
                   resultReady, assistantCommitted, committedCalls, toolMsgCount>>

\* ModelPool emits StreamRestart mid-stream: stream_model_turn awaits
\* turn.executor.cancel() (settling all old early prep/tasks) BEFORE _take
\* swaps to a fresh executor.
\* pool.py:838-845, loop.py:676-679, 737-745, executor.py:368-374
StreamRestart ==
    /\ phase = "streaming"
    /\ streamGen = 1
    /\ StreamedCalls /= {}
    /\ streamGen' = 2
    /\ abandonedRunning' = abandonedRunning
    /\ streamed' = [i \in Calls |-> "none"]
    /\ callKind' = [i \in Calls |-> "read"]
    /\ callEffKind' = [i \in Calls |-> "read"]
    /\ prefixOk' = TRUE
    /\ execClosed' = FALSE
    /\ earlyPrep' = [i \in Calls |-> "none"]
    /\ earlyDec' = [i \in Calls |-> "unset"]
    /\ earlyTask' = [i \in Calls |-> "none"]
    /\ execCount' = [i \in Calls |-> 0]
    /\ UNCHANGED <<phase, claimed, resolveIdx, callAllowed, checkpointTaken,
                   fgTask, resultReady, assistantCommitted, committedCalls,
                   toolMsgCount>>

\* Model stream finishes normally with at least one tool call:
\* appends assistant message and sets self.pending = ordered.
\* loop.py:664-676
StreamFinishWithCalls ==
    /\ phase = "streaming"
    /\ StreamedCalls /= {}
    /\ phase' = "finish_claim"
    /\ assistantCommitted' = TRUE
    /\ committedCalls' = StreamedCalls
    /\ UNCHANGED <<streamGen, streamed, callKind, prefixOk, execClosed,
                   earlyPrep, earlyDec, earlyTask, abandonedRunning, claimed,
                   resolveIdx, callAllowed, callEffKind, checkpointTaken,
                   fgTask, execCount, resultReady, toolMsgCount>>

\* Model stream raises an exception or hits REPETITION_ABORT:
\* awaits turn.executor.cancel() (waits for current executor's tasks to settle),
\* does not commit assistant tool_calls.
\* loop.py:655-663, 729-744, executor.py:331-337
StreamAbortOrError ==
    /\ phase = "streaming"
    /\ StreamedCalls /= {}
    /\ phase' = "aborted_stream"
    /\ execClosed' = TRUE
    /\ earlyPrep' = [i \in Calls |->
           IF earlyPrep[i] \in {"running", "wait_prev"} THEN "done_false" ELSE earlyPrep[i]]
    /\ earlyTask' = [i \in Calls |->
           IF earlyTask[i] \in {"running", "cancelling"} THEN "cancelled" ELSE earlyTask[i]]
    /\ UNCHANGED <<streamGen, streamed, callKind, prefixOk, earlyDec,
                   abandonedRunning, claimed, resolveIdx, callAllowed,
                   callEffKind, checkpointTaken, fgTask, execCount, resultReady,
                   assistantCommitted, committedCalls, toolMsgCount>>

\* Background Early-Launch Tasks (executor.py: _prepare_early, _run_tool) --

\* _prepare(p) finishes inside _prepare_early(p, prev).
\* executor.py:281-309
EarlyPrepareFinish(i) ==
    /\ phase \in {"streaming", "finish_claim", "finish_resolve", "finish_settle", "finish_checkpoint", "finish_batch"}
    /\ earlyPrep[i] = "running"
    /\ \E d \in {"allow_ro", "allow_write", "ask", "deny"} :
        /\ earlyDec' = [earlyDec EXCEPT ![i] = d]
        /\ IF d = "allow_ro" /\ ~execClosed
           THEN /\ earlyPrep' = [earlyPrep EXCEPT ![i] = "done_true"]
                /\ earlyTask' = [earlyTask EXCEPT ![i] = "running"]
                /\ execCount' = [execCount EXCEPT ![i] = @ + 1]
           ELSE /\ earlyPrep' = [earlyPrep EXCEPT ![i] = "done_false"]
                /\ earlyTask' = earlyTask
                /\ execCount' = execCount
    /\ UNCHANGED <<phase, streamGen, streamed, callKind, prefixOk, execClosed,
                   abandonedRunning, claimed, resolveIdx, callAllowed,
                   callEffKind, checkpointTaken, fgTask, resultReady,
                   assistantCommitted, committedCalls, toolMsgCount>>

\* Background early _run_tool finishes with ToolOutput.
EarlyTaskFinish(i) ==
    /\ earlyTask[i] = "running"
    /\ earlyTask' = [earlyTask EXCEPT ![i] = "done"]
    /\ UNCHANGED <<phase, streamGen, streamed, callKind, prefixOk, execClosed,
                   earlyPrep, earlyDec, abandonedRunning, claimed, resolveIdx,
                   callAllowed, callEffKind, checkpointTaken, fgTask, execCount,
                   resultReady, assistantCommitted, committedCalls, toolMsgCount>>

\* A task cancelled via cancel_nowait() finishes unwinding.
EarlyTaskUnwind(i) ==
    /\ earlyTask[i] = "cancelling"
    /\ \E endState \in {"cancelled", "done"} :
        earlyTask' = [earlyTask EXCEPT ![i] = endState]
    /\ UNCHANGED <<phase, streamGen, streamed, callKind, prefixOk, execClosed,
                   earlyPrep, earlyDec, abandonedRunning, claimed, resolveIdx,
                   callAllowed, callEffKind, checkpointTaken, fgTask, execCount,
                   resultReady, assistantCommitted, committedCalls, toolMsgCount>>

\* An unawaited early task from a previous StreamRestart finishes unwinding.
AbandonedTaskFinish ==
    /\ abandonedRunning
    /\ abandonedRunning' = FALSE
    /\ UNCHANGED <<phase, streamGen, streamed, callKind, prefixOk, execClosed,
                   earlyPrep, earlyDec, earlyTask, claimed, resolveIdx,
                   callAllowed, callEffKind, checkpointTaken, fgTask, execCount,
                   resultReady, assistantCommitted, committedCalls, toolMsgCount>>

\* Foreground _finish (executor.py:352-455) --------------------------------

\* Loop 1: parse/validate args and claim matching prepared early launches.
\* Invalid args set c.error (modeled as callAllowed[i] = "deny").
\* executor.py:415-436
FinishClaim ==
    /\ phase = "finish_claim"
    /\ claimed' = [i \in Calls |-> i \in committedCalls /\ ClaimMatches(i)]
    /\ callAllowed' = [i \in Calls |->
           IF i \in committedCalls /\ streamed[i] = "args_invalid"
           THEN "deny" ELSE callAllowed[i]]
    /\ phase' = "finish_resolve"
    /\ resolveIdx' = 1
    /\ UNCHANGED <<streamGen, streamed, callKind, prefixOk, execClosed,
                   earlyPrep, earlyDec, earlyTask, abandonedRunning,
                   callEffKind, checkpointTaken, fgTask, execCount,
                   resultReady, assistantCommitted, committedCalls, toolMsgCount>>

\* Loop 2 (step A): resolve a call that was claimed from early launch
\* (awaits p.prep, then runs _resolve).
\* executor.py:438-481
FinishResolveClaimed(i) ==
    /\ phase = "finish_resolve"
    /\ resolveIdx = i
    /\ i \in committedCalls
    /\ claimed[i]
    /\ earlyPrep[i] \in {"done_true", "done_false"}
    /\ \/ /\ earlyDec[i] = "allow_ro"
          /\ callAllowed' = [callAllowed EXCEPT ![i] = "allow"]
          /\ callEffKind' = [callEffKind EXCEPT ![i] = "read"]
       \/ /\ earlyDec[i] = "allow_write"
          /\ callAllowed' = [callAllowed EXCEPT ![i] = "allow"]
          /\ callEffKind' = [callEffKind EXCEPT ![i] = "write"]
       \/ /\ earlyDec[i] = "ask"
          /\ \E ans \in {"allow", "deny"} :
              /\ callAllowed' = [callAllowed EXCEPT ![i] = ans]
              /\ callEffKind' = [callEffKind EXCEPT ![i] = callKind[i]]
       \/ /\ earlyDec[i] = "deny"
          /\ callAllowed' = [callAllowed EXCEPT ![i] = "deny"]
          /\ callEffKind' = [callEffKind EXCEPT ![i] = callKind[i]]
    /\ resolveIdx' = i + 1
    /\ phase' = IF (i + 1) \notin committedCalls THEN "finish_settle" ELSE "finish_resolve"
    /\ UNCHANGED <<streamGen, streamed, callKind, prefixOk, execClosed,
                   earlyPrep, earlyDec, earlyTask, abandonedRunning, claimed,
                   checkpointTaken, fgTask, execCount, resultReady,
                   assistantCommitted, committedCalls, toolMsgCount>>

\* Loop 2 (step B): resolve a call not claimed from early launch
\* (skips if Loop 1 already set c.error; otherwise runs fresh _prepare + _resolve).
\* executor.py:438-481
FinishResolveFresh(i) ==
    /\ phase = "finish_resolve"
    /\ resolveIdx = i
    /\ i \in committedCalls
    /\ ~claimed[i]
    /\ IF streamed[i] = "args_invalid"
       THEN UNCHANGED <<callAllowed, callEffKind>>
       ELSE \E ans \in {"allow", "deny"} :
                \E eff \in (IF callKind[i] = "write" THEN {"write"} ELSE {"read", "write"}) :
                    /\ callAllowed' = [callAllowed EXCEPT ![i] = ans]
                    /\ callEffKind' = [callEffKind EXCEPT ![i] = eff]
    /\ resolveIdx' = i + 1
    /\ phase' = IF (i + 1) \notin committedCalls THEN "finish_settle" ELSE "finish_resolve"
    /\ UNCHANGED <<streamGen, streamed, callKind, prefixOk, execClosed,
                   earlyPrep, earlyDec, earlyTask, abandonedRunning, claimed,
                   checkpointTaken, fgTask, execCount, resultReady,
                   assistantCommitted, committedCalls, toolMsgCount>>

\* _settle_unclaimed(claimed): cancels and settles any unclaimed early prep/task
\* before _checkpoint(calls) and foreground batch execution.
\* executor.py:376-389, 483
FinishSettleUnclaimed ==
    /\ phase = "finish_settle"
    /\ earlyPrep' = [i \in Calls |->
           IF ~claimed[i] /\ earlyPrep[i] \in {"running", "wait_prev"}
           THEN "done_false" ELSE earlyPrep[i]]
    /\ earlyTask' = [i \in Calls |->
           IF ~claimed[i] /\ earlyTask[i] \in {"running", "cancelling"}
           THEN "cancelled" ELSE earlyTask[i]]
    /\ phase' = "finish_checkpoint"
    /\ UNCHANGED <<streamGen, streamed, callKind, prefixOk, execClosed,
                   earlyDec, abandonedRunning, claimed, resolveIdx,
                   callAllowed, callEffKind, checkpointTaken, fgTask,
                   execCount, resultReady, assistantCommitted,
                   committedCalls, toolMsgCount>>

\* _checkpoint(calls): takes a snapshot if any allowed call may mutate files.
\* executor.py:414, 500-512
FinishCheckpoint ==
    /\ phase = "finish_checkpoint"
    /\ checkpointTaken' = (checkpointTaken \/
           \E i \in committedCalls : callAllowed[i] = "allow" /\ callEffKind[i] = "write")
    /\ phase' = "finish_batch"
    /\ UNCHANGED <<streamGen, streamed, callKind, prefixOk, execClosed,
                   earlyPrep, earlyDec, earlyTask, abandonedRunning, claimed,
                   resolveIdx, callAllowed, callEffKind, fgTask, execCount,
                   resultReady, assistantCommitted, committedCalls, toolMsgCount>>

\* Loop 3: start foreground execution of call i in its batch.
\* Batch ordering: call 2 can start before call 1 finishes ONLY if both are
\* allowed read-only calls (same parallel batch).
\* executor.py:416-455
FgStart(i) ==
    /\ phase = "finish_batch"
    /\ i \in committedCalls
    /\ fgTask[i] = "none"
    /\ (i = 1 \/ InSameParallelBatch \/ fgTask[1] = "done")
    /\ IF callAllowed[i] = "deny"
       THEN \* _execute returns error ToolOutput immediately without _run_tool
            /\ fgTask' = [fgTask EXCEPT ![i] = "done"]
            /\ resultReady' = [resultReady EXCEPT ![i] = TRUE]
            /\ execCount' = execCount
       ELSE IF claimed[i] /\ earlyTask[i] /= "none"
            THEN \* _run_call awaits p.task (reuses early execution)
                 /\ fgTask' = [fgTask EXCEPT ![i] = "running"]
                 /\ resultReady' = resultReady
                 /\ execCount' = execCount
            ELSE \* _run_call starts fresh _execute -> _run_tool
                 /\ fgTask' = [fgTask EXCEPT ![i] = "running"]
                 /\ resultReady' = resultReady
                 /\ execCount' = [execCount EXCEPT ![i] = @ + 1]
    /\ UNCHANGED <<phase, streamGen, streamed, callKind, prefixOk, execClosed,
                   earlyPrep, earlyDec, earlyTask, abandonedRunning, claimed,
                   resolveIdx, callAllowed, callEffKind, checkpointTaken,
                   assistantCommitted, committedCalls, toolMsgCount>>

\* Loop 3: foreground execution of call i completes (sets c.result).
\* If reusing an early task, waits until earlyTask[i] = "done".
\* executor.py:451-455
FgFinish(i) ==
    /\ phase = "finish_batch"
    /\ fgTask[i] = "running"
    /\ (~(claimed[i] /\ earlyTask[i] /= "none") \/ earlyTask[i] = "done")
    /\ fgTask' = [fgTask EXCEPT ![i] = "done"]
    /\ resultReady' = [resultReady EXCEPT ![i] = TRUE]
    /\ UNCHANGED <<phase, streamGen, streamed, callKind, prefixOk, execClosed,
                   earlyPrep, earlyDec, earlyTask, abandonedRunning, claimed,
                   resolveIdx, callAllowed, callEffKind, checkpointTaken,
                   execCount, assistantCommitted, committedCalls, toolMsgCount>>

\* All batches finished: finish() exits (finally calls cancel_nowait()),
\* execute_tool_batch appends all tool messages and clears self.pending.
\* executor.py:345-350, loop.py:765-767
CommitTurn ==
    /\ phase = "finish_batch"
    /\ \A i \in committedCalls : fgTask[i] = "done" /\ resultReady[i]
    /\ phase' = "committed"
    /\ execClosed' = TRUE
    /\ earlyPrep' = [i \in Calls |->
           IF earlyPrep[i] \in {"running", "wait_prev"} THEN "done_false" ELSE earlyPrep[i]]
    /\ earlyTask' = [i \in Calls |->
           IF earlyTask[i] = "running" THEN "cancelling" ELSE earlyTask[i]]
    /\ toolMsgCount' = [i \in Calls |->
           IF i \in committedCalls THEN toolMsgCount[i] + 1 ELSE toolMsgCount[i]]
    /\ UNCHANGED <<streamGen, streamed, callKind, prefixOk, earlyDec,
                   abandonedRunning, claimed, resolveIdx, callAllowed,
                   callEffKind, checkpointTaken, fgTask, execCount, resultReady,
                   assistantCommitted, committedCalls>>

\* External User Interrupt (loop.py:781-799, 828-830; session.py:303-311) --

\* CancelledError hits at any active phase:
\*   1. adopt_finished_early_results(self.pending)
\*   2. cancel_nowait()
\*   3. append tool messages for calls with c.result /= None
\*   4. session.repair() appends Interrupted tool messages for unanswered calls
UserInterrupt ==
    /\ phase \in {"streaming", "finish_claim", "finish_resolve", "finish_settle", "finish_checkpoint", "finish_batch"}
    /\ phase' = "interrupted"
    /\ execClosed' = TRUE
    /\ earlyPrep' = [i \in Calls |->
           IF earlyPrep[i] \in {"running", "wait_prev"} THEN "done_false" ELSE earlyPrep[i]]
    /\ earlyTask' = [i \in Calls |->
           IF earlyTask[i] = "running" THEN "cancelling" ELSE earlyTask[i]]
    /\ fgTask' = [i \in Calls |-> IF fgTask[i] = "running" THEN "none" ELSE fgTask[i]]
    /\ resultReady' = [i \in Calls |->
           IF i \in committedCalls /\ CanAdoptEarly(i) THEN TRUE ELSE resultReady[i]]
    /\ toolMsgCount' = [i \in Calls |->
           IF assistantCommitted /\ i \in committedCalls
           THEN toolMsgCount[i] + 1   \* real result (if ready/adopted) OR session.repair()
           ELSE toolMsgCount[i]]
    /\ UNCHANGED <<streamGen, streamed, callKind, prefixOk, earlyDec,
                   abandonedRunning, claimed, resolveIdx, callAllowed,
                   callEffKind, checkpointTaken, execCount, assistantCommitted,
                   committedCalls>>

\* Mid-Turn Steering (Ctrl+Enter / Alt+S sets steer_signal) ----------------
\* One steer per modeled turn: both actions end the turn in a terminal phase,
\* and the injected steering starts the NEXT turn (outside this model).

\* Point A: steer_signal fires while the model stream is open.
\* _steerable closes the stream; _discard_for_steering awaits
\* turn.executor.cancel() (settles every early prep/task, including
\* thread-backed ones) and appends only a text assistant note: no
\* tool_calls are committed.
\* loop.py: TurnRunner._steerable, _discard_for_steering, stream_model_turn
SteerMidStream ==
    /\ phase = "streaming"
    /\ phase' = "steered_stream"
    /\ execClosed' = TRUE
    /\ earlyPrep' = [i \in Calls |->
           IF earlyPrep[i] \in {"running", "wait_prev"} THEN "done_false" ELSE earlyPrep[i]]
    /\ earlyTask' = [i \in Calls |->
           IF earlyTask[i] \in {"running", "cancelling"} THEN "cancelled" ELSE earlyTask[i]]
    /\ UNCHANGED <<streamGen, streamed, callKind, prefixOk, earlyDec,
                   abandonedRunning, claimed, resolveIdx, callAllowed,
                   callEffKind, checkpointTaken, fgTask, execCount, resultReady,
                   assistantCommitted, committedCalls, toolMsgCount>>

\* Point B: steer_signal fires before or during a foreground batch.
\* _drain_while stops waiting, cancels and settles the running batch;
\* adopt_finished_early_results keeps finished early results; cancel()
\* settles remaining early tasks and awaits tool threads. Calls with a
\* result keep it; every other committed call gets an error result
\* (STEER_SKIPPED if never started, STEER_STOPPED if cancelled mid-run,
\* STEER_FINISHED_UNSEEN if its thread ran to completion during cancel()).
\* execute_tool_batch appends one tool message per call. Steering lines that
\* were taken but never injected go back via TurnRunner.return_steers.
\* executor.py: _finish batch loop, _drain_while, cancel; loop.py: execute_tool_batch
SteerMidBatch ==
    /\ phase = "finish_batch"
    /\ phase' = "steered_batch"
    /\ execClosed' = TRUE
    /\ earlyPrep' = [i \in Calls |->
           IF earlyPrep[i] \in {"running", "wait_prev"} THEN "done_false" ELSE earlyPrep[i]]
    /\ earlyTask' = [i \in Calls |->
           IF earlyTask[i] \in {"running", "cancelling"} THEN "cancelled" ELSE earlyTask[i]]
    /\ fgTask' = [i \in Calls |-> IF fgTask[i] = "running" THEN "done" ELSE fgTask[i]]
    /\ resultReady' = [i \in Calls |->
           IF i \in committedCalls THEN TRUE ELSE resultReady[i]]  \* real or STEER_SKIPPED
    /\ toolMsgCount' = [i \in Calls |->
           IF i \in committedCalls THEN toolMsgCount[i] + 1 ELSE toolMsgCount[i]]
    /\ UNCHANGED <<streamGen, streamed, callKind, prefixOk, earlyDec,
                   abandonedRunning, claimed, resolveIdx, callAllowed,
                   callEffKind, checkpointTaken, execCount,
                   assistantCommitted, committedCalls>>

\* Terminal Stutter (keeps NoDeadlock meaningful for live phases) ----------

TerminalPhases == {"committed", "aborted_stream", "interrupted", "steered_stream", "steered_batch"}

Terminated ==
    /\ phase \in TerminalPhases
    /\ \A i \in Calls : ~EarlyActive(i)
    /\ ~abandonedRunning
    /\ UNCHANGED vars

\* Next-State Relation -----------------------------------------------------

Next ==
    \/ StreamStartCall1
    \/ StreamStartCall2
    \/ StreamLateArgsDeltaCall1
    \/ StreamRestart
    \/ StreamFinishWithCalls
    \/ StreamAbortOrError
    \/ \E i \in Calls : EarlyPrepareFinish(i)
    \/ \E i \in Calls : EarlyTaskFinish(i)
    \/ \E i \in Calls : EarlyTaskUnwind(i)
    \/ AbandonedTaskFinish
    \/ FinishClaim
    \/ \E i \in Calls : FinishResolveClaimed(i)
    \/ \E i \in Calls : FinishResolveFresh(i)
    \/ FinishSettleUnclaimed
    \/ FinishCheckpoint
    \/ \E i \in Calls : FgStart(i)
    \/ \E i \in Calls : FgFinish(i)
    \/ CommitTurn
    \/ UserInterrupt
    \/ SteerMidStream
    \/ SteerMidBatch
    \/ Terminated

Spec == Init /\ [][Next]_vars

\* Safety Invariants -------------------------------------------------------

\* 1. No tool ever starts executing without permission allow (and hook allow).
NoUnapprovedToolRun ==
    /\ \A i \in Calls : earlyTask[i] /= "none" => earlyDec[i] \in {"allow_ro", "allow_write"}
    /\ \A i \in Calls : fgTask[i] = "running" => callAllowed[i] = "allow"

\* 2. No write tool ever launches early during streaming.
NoEarlyWriteRun ==
    \A i \in Calls : earlyTask[i] /= "none" => (callKind[i] = "read" /\ earlyDec[i] = "allow_ro")

\* 3. While any write tool executes, no other tool (foreground, unclaimed early,
\*    or abandoned from a prior StreamRestart) is executing concurrently.
NoConcurrentWithWrite ==
    \A i \in Calls : WriteRunning(i) => ~OtherToolActive(i)

\* 4. No tool call in a committed turn executes _run_tool more than once.
NoDuplicateExecution ==
    \A i \in Calls : execCount[i] <= 1

\* 5. On a lead agent, no mutating tool starts before a checkpoint is taken.
CheckpointBeforeMutation ==
    \A i \in Calls : WriteRunning(i) => checkpointTaken

\* 6. At every terminal phase, every committed assistant tool_call has exactly
\*    one matching tool message, and uncommitted turns have zero tool messages.
SessionPairingExact ==
    phase \in TerminalPhases =>
        IF assistantCommitted
        THEN \A i \in Calls :
                 toolMsgCount[i] = IF i \in committedCalls THEN 1 ELSE 0
        ELSE \A i \in Calls : toolMsgCount[i] = 0

=============================================================================
