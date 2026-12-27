/** Docked approval and ask_user question bar rendered above the chat composer. */

import React, { useEffect, useRef, useState } from "react";
import { AlertTriangle, HelpCircle } from "lucide-react";
import type { PendingApproval, PendingQuestion } from "../../types";
import { VirtualizedBlock } from "../VirtualizedBlock";
import { isImeComposing } from "./ComposerMenus";

export interface ApprovalBarProps {
  approvals: PendingApproval[];
  questions: PendingQuestion[];
  modalOpen: boolean;
  onDecideApproval: (
    requestId: string,
    action: "allow_once" | "allow_always" | "deny",
    note?: string
  ) => Promise<void>;
  onAnswerQuestion: (
    requestId: string,
    answers: { selected: string[]; text?: string; skipped?: boolean }[]
  ) => Promise<void>;
}

export const ApprovalBar: React.FC<ApprovalBarProps> = React.memo(
  ({ approvals, questions, modalOpen, onDecideApproval, onAnswerQuestion }) => {
    const [note, setNote] = useState("");
    const [busy, setBusy] = useState(false);
    const [questionSelections, setQuestionSelections] = useState<Record<number, string[]>>({});
    const [questionTexts, setQuestionTexts] = useState<Record<number, string>>({});

    const activeApproval = approvals[0];
    const activeQuestion = !activeApproval ? questions[0] : undefined;

    const decideRef = useRef<(action: "allow_once" | "allow_always" | "deny") => Promise<void>>(
      async () => {}
    );

    decideRef.current = async (action: "allow_once" | "allow_always" | "deny") => {
      if (!activeApproval) return;
      setBusy(true);
      try {
        await onDecideApproval(activeApproval.requestId, action, note);
      } finally {
        setBusy(false);
      }
    };

    useEffect(() => {
      setNote("");
      setQuestionSelections({});
      setQuestionTexts({});
    }, [activeApproval?.requestId, activeQuestion?.requestId]);

    useEffect(() => {
      if (!activeApproval || modalOpen || busy) return;
      const onKeyDown = (e: KeyboardEvent) => {
        if (e.isComposing || e.keyCode === 229) return;
        if (e.ctrlKey || e.metaKey || e.altKey) return;
        const target = document.activeElement;
        if (
          target &&
          (target.tagName === "INPUT" ||
            target.tagName === "TEXTAREA" ||
            target.tagName === "SELECT" ||
            (target instanceof HTMLElement && target.isContentEditable))
        ) {
          return;
        }
        const key = e.key.toLowerCase();
        if (key === "n") {
          e.preventDefault();
          void decideRef.current("deny");
        } else if (key === "y" && !activeApproval.destructive) {
          e.preventDefault();
          void decideRef.current("allow_once");
        } else if (
          key === "a" &&
          activeApproval.allowAlwaysEligible &&
          !activeApproval.destructive
        ) {
          e.preventDefault();
          void decideRef.current("allow_always");
        }
      };
      window.addEventListener("keydown", onKeyDown);
      return () => window.removeEventListener("keydown", onKeyDown);
    }, [activeApproval, modalOpen, busy]);

    if (!activeApproval && !activeQuestion) return null;

    if (activeApproval) {
      const argsJson = JSON.stringify(activeApproval.args, null, 2);
      const decide = (action: "allow_once" | "allow_always" | "deny") => decideRef.current(action);
      return (
        <div className={`approval-dock${activeApproval.destructive ? " destructive" : ""}`}>
          <div className="approval-head">
            <div className="approval-head-left">
              {activeApproval.destructive ? (
                <span className="tag tag-danger">
                  <AlertTriangle size={11} /> DESTRUCTIVE
                </span>
              ) : (
                <span className="tag tag-warn">APPROVAL REQUIRED</span>
              )}
              <span className="approval-tool">
                <code>{activeApproval.tool}</code>
              </span>
              {activeApproval.agentName && activeApproval.agentName !== "lead" && (
                <span className="tag">{activeApproval.agentName}</span>
              )}
            </div>
            {approvals.length > 1 && <span className="tag tag-warn">+{approvals.length - 1}</span>}
          </div>
          {activeApproval.reason && <div className="approval-reason">{activeApproval.reason}</div>}
          <VirtualizedBlock text={argsJson} language="json" maxHeight={140} title="args" />
          <div className="approval-actions">
            <button
              type="button"
              className="btn-term primary"
              disabled={busy}
              onClick={() => void decide("allow_once")}
            >
              允許這次
              {!activeApproval.destructive && <span className="kbd">Y</span>}
            </button>
            {activeApproval.allowAlwaysEligible && !activeApproval.destructive && (
              <button
                type="button"
                className="btn-term"
                disabled={busy}
                onClick={() => void decide("allow_always")}
              >
                永遠允許此規則
                <span className="kbd">A</span>
              </button>
            )}
            <button
              type="button"
              className="btn-term danger"
              disabled={busy}
              onClick={() => void decide("deny")}
            >
              拒絕
              <span className="kbd">N</span>
            </button>
            <input
              className="input"
              style={{ flex: 1, minWidth: 160 }}
              value={note}
              onChange={(e) => setNote(e.target.value)}
              onKeyDown={(e) => {
                if (isImeComposing(e) || busy) return;
                if (e.key === "Enter" && !e.shiftKey) {
                  e.preventDefault();
                  if (activeApproval.destructive) {
                    if (note.trim()) void decide("deny");
                    return;
                  }
                  void decide("allow_once");
                }
              }}
              placeholder="選填拒絕理由或補充說明…"
            />
          </div>
        </div>
      );
    }

    if (activeQuestion) {
      const submitAnswers = async () => {
        setBusy(true);
        try {
          const answers = activeQuestion.questions.map((_q, idx) => ({
            selected: questionSelections[idx] ?? [],
            text: questionTexts[idx] ?? "",
            skipped: false,
          }));
          await onAnswerQuestion(activeQuestion.requestId, answers);
        } finally {
          setBusy(false);
        }
      };

      return (
        <div className="approval-dock">
          <div className="approval-head">
            <div className="approval-head-left">
              <span className="tag tag-accent">
                <HelpCircle size={11} /> QUESTION
              </span>
              <span className="approval-tool">Agent 詢問需要你的決定</span>
            </div>
            {questions.length > 1 && <span className="tag tag-accent">+{questions.length - 1}</span>}
          </div>
          <div className="question-stack">
            {activeQuestion.questions.map((q, qIdx) => {
              const selected = questionSelections[qIdx] ?? [];
              const toggleOpt = (label: string) => {
                setQuestionSelections((prev) => {
                  const cur = prev[qIdx] ?? [];
                  if (q.multiSelect) {
                    return {
                      ...prev,
                      [qIdx]: cur.includes(label) ? cur.filter((x) => x !== label) : [...cur, label],
                    };
                  }
                  return { ...prev, [qIdx]: [label] };
                });
              };
              return (
                <div key={qIdx} className="question-card">
                  <div className="question-title">
                    [{q.header}] {q.question}
                  </div>
                  {q.options.length > 0 && (
                    <div style={{ display: "flex", flexWrap: "wrap", gap: 6, marginBottom: 8 }}>
                      {q.options.map((opt) => {
                        const active = selected.includes(opt.label);
                        return (
                          <button
                            key={opt.label}
                            type="button"
                            className={`btn-term${active ? " primary" : ""}`}
                            onClick={() => toggleOpt(opt.label)}
                            title={opt.description}
                          >
                            {opt.label}
                          </button>
                        );
                      })}
                    </div>
                  )}
                  <input
                    className="input"
                    style={{ width: "100%" }}
                    value={questionTexts[qIdx] ?? ""}
                    onChange={(e) =>
                      setQuestionTexts((prev) => ({ ...prev, [qIdx]: e.target.value }))
                    }
                    onKeyDown={(e) => {
                      if (isImeComposing(e) || busy) return;
                      if (e.key === "Enter" && !e.shiftKey) {
                        e.preventDefault();
                        void submitAnswers();
                      }
                    }}
                    placeholder="可自行補充或輸入文字回答…"
                  />
                </div>
              );
            })}
          </div>
          <div className="approval-actions">
            <button
              type="button"
              className="btn-term primary"
              disabled={busy}
              onClick={() => void submitAnswers()}
            >
              送出回答
            </button>
          </div>
        </div>
      );
    }

    return null;
  }
);
