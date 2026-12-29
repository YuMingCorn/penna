"""Trace package exports for run recording and auxiliary model tracing."""

from __future__ import annotations

from penna.trace.recorder import (
    Trace,
    TracedAuxModel,
    judge_scope,
    spill_ephemeral_output,
    trace_stream,
    traced,
    traced_when_in_judge_scope,
)

__all__ = [
    "Trace",
    "TracedAuxModel",
    "judge_scope",
    "spill_ephemeral_output",
    "trace_stream",
    "traced",
    "traced_when_in_judge_scope",
]
