export const title = "Agent Harness Team Protocol & Task Coordination";

export const colors = {
  Idle: "blue",
  Active: "teal",
  PlanWait: "yellow",
  Done: "purple",
};

function mateLabel(v, m) {
  const st = v.mateState[m];
  if (st === "absent") return "absent";
  if (st === "stopped") return "stopped";
  const mode = v.mateMode[m] === "plan" ? "plan" : "default";
  const claim = v.claimedTask[m] !== "none" ? `(${v.claimedTask[m]})` : "";
  return `${st}/${mode}${claim}`;
}

export function state(v) {
  const t1 = v.taskStatus.t1;
  const t2 = v.taskStatus.t2;
  const out = {
    M1: mateLabel(v, "m1"),
    M2: mateLabel(v, "m2"),
  };
  if ("m3" in v.mateState) {
    out.M3 = mateLabel(v, "m3");
  }
  out.Tasks = `t1:${t1}, t2:${t2}`;
  return out;
}

export function group(v) {
  if (v.taskStatus.t1 === "completed" && v.taskStatus.t2 === "completed") {
    return "Done";
  }
  if (Object.values(v.awaitingPlan).some(Boolean)) {
    return "PlanWait";
  }
  if (Object.values(v.mateState).some((s) => s === "working")) {
    return "Active";
  }
  return "Idle";
}

export function step(action, from, to) {
  switch (action) {
    case "LeadSpawn":
      return "lead spawns teammate";
    case "MateStartInitialQuery":
      return "teammate starts initial turn";
    case "MateFinishQuery":
      return "teammate finishes turn";
    case "MateDrainMail":
      return "teammate wakes up for mail";
    case "MateAutoClaim":
      return "idle teammate auto-claims task";
    case "MateCompleteTask":
      return "teammate marks task completed";
    case "MateSendPlanRequest":
      return "teammate requests plan approval";
    case "LeadSendPlanResponse":
      if (from.mateMode.m1 !== to.mateMode.m1 || from.mateMode.m2 !== to.mateMode.m2) {
        return "lead approves plan and switches mode";
      }
      return "lead rejects plan";
    case "PeerSendPlanResponse":
      if (from.mateMode.m1 !== to.mateMode.m1 || from.mateMode.m2 !== to.mateMode.m2) {
        return "peer teammate approves plan and switches mode";
      }
      return "peer teammate rejects plan";
    case "LeadSendShutdownRequest":
      return "lead sends shutdown request";
    case "MateApproveShutdown":
      return "teammate approves shutdown";
    case "MateStopAfterShutdown":
      return "teammate stops after shutdown";
    case "LeadReopenTask":
      return "task reopened to pending";
    case "Done":
      return "all tasks done and team stopped";
    default:
      return action;
  }
}
