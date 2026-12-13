export const title = "Penna Streaming Tool Turn Lifecycle";

export const colors = {
  Stream: "blue",
  Finish: "purple",
  Run: "orange",
  Done: "teal",
  Stopped: "tan",
};

export const group = (v) => {
  if (v.phase === "streaming") return "Stream";
  if (v.phase === "finish_claim" || v.phase === "finish_resolve" || v.phase === "finish_settle" || v.phase === "finish_checkpoint") return "Finish";
  if (v.phase === "finish_batch") return "Run";
  if (v.phase === "committed") return "Done";
  return "Stopped";
};

export const state = (v) => {
  if (v.phase === "streaming") {
    const restarted = v.streamGen === 2 ? ", restarted" : "";
    const early = v.earlyTask[1] === "running"
      ? (v.earlyDec[1] === "allow_write" ? ", early write running"
        : v.earlyDec[1] !== "allow_ro" ? ", unapproved early tool running"
        : ", early read running")
      : v.earlyTask[1] === "done" ? ", early read done"
      : v.earlyPrep[1] === "running" ? ", early prep"
      : "";
    const old = v.abandonedRunning ? ", old task active" : "";
    const mutated = v.streamed[1] === "args_invalid" ? ", call 1 args invalid"
      : v.streamed[1] === "args_same_parsed" ? ", call 1 late delta (same args)"
      : "";
    return `Streaming${restarted}${early}${mutated}${old}`;
  }
  if (v.phase === "finish_claim") return "Claiming early launches";
  if (v.phase === "finish_resolve") return "Checking permissions";
  if (v.phase === "finish_settle") return "Settling unclaimed early tasks";
  if (v.phase === "finish_checkpoint") return "Taking checkpoint";
  if (v.phase === "finish_batch") {
    const writeActive = (v.fgTask[1] === "running" && v.callEffKind[1] === "write")
      || (v.fgTask[2] === "running" && v.callEffKind[2] === "write");
    const dup = v.execCount[1] > 1 || v.execCount[2] > 1;
    const conflict = writeActive && (v.abandonedRunning
      || v.earlyTask[1] === "running" || v.earlyTask[1] === "cancelling");
    if (conflict) return "Write running alongside background read";
    if (dup) return "Call running a second time";
    if (writeActive) return "Running write tool";
    return "Running tool batch";
  }
  if (v.phase === "committed") return "Turn committed";
  if (v.phase === "aborted_stream") return "Stream aborted";
  if (v.phase === "interrupted") return "Turn interrupted";
  return v.phase;
};

export const step = (action, from, to) => {
  switch (action) {
    case "StreamStartCall1":
      return to.callKind[1] === "write" ? "stream starts write call 1" : "stream starts read call 1";
    case "StreamStartCall2":
      return to.earlyPrep[1] === "running"
        ? "stream starts call 2 and early-launches call 1"
        : "stream starts call 2";
    case "StreamLateArgsDeltaCall1":
      return to.streamed[1] === "args_invalid"
        ? "late args delta makes call 1 invalid"
        : "late args delta keeps call 1 args equivalent";
    case "StreamRestart":
      return to.abandonedRunning
        ? "stream restarts while old early task is still running"
        : "stream restarts cleanly";
    case "StreamFinishWithCalls":
      return "stream finishes and commits assistant calls";
    case "StreamAbortOrError":
      return "stream aborts or errors";
    case "EarlyPrepareFinish":
      if (to.earlyTask[1] === "running") {
        if (to.earlyDec[1] === "allow_write") return "early prepare starts rewritten write tool";
        if (to.earlyDec[1] !== "allow_ro") return "early prepare starts unapproved tool";
        return "early prepare allows and starts read tool";
      }
      return "early prepare finishes without launching";
    case "EarlyTaskFinish":
      return "early read tool finishes";
    case "EarlyTaskUnwind":
      return "cancelled early tool unwinds";
    case "AbandonedTaskFinish":
      return "old restarted-stream task unwinds";
    case "FinishClaim":
      return "finish claims matching early launches";
    case "FinishResolveClaimed":
      return "finish resolves claimed call";
    case "FinishResolveFresh":
      return "finish prepares and resolves unclaimed call";
    case "FinishSettleUnclaimed":
      return "finish cancels and settles unclaimed early tasks";
    case "FinishCheckpoint":
      return to.checkpointTaken ? "checkpoint snapshot taken" : "checkpoint skipped (read-only)";
    case "FgStart":
      return "batch starts tool call";
    case "FgFinish":
      return "batch finishes tool call";
    case "CommitTurn":
      return "append tool results and finish turn";
    case "UserInterrupt":
      return "user interrupts turn and repairs session";
    case "Terminated":
      return "turn idle";
    default:
      return action;
  }
};
