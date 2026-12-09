"""Programmatic hard gates against overreach and under-finish, plus quantitative gate telemetry."""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Any

from ..config.defaults import float_constant, int_constant
from ..permission.bash_policy import (
    command_index,
    is_read_only_bash,
    known_test_command,
    split_words,
)
from ..task.store import Task, TaskStore

_VERIFY_HEADS = frozenset({
    "pytest", "py.test", "mypy", "ruff", "pyright", "basedpyright", "flake8", "pylint", "tox", "nox",
    "vitest", "jest", "mocha", "tsc", "eslint", "biome", "ctest", "rspec", "phpunit", "playwright",
})
_PYTHON_HEADS = frozenset({"python", "python3", "py"})
_PYTHON_VERIFY_MODULES = frozenset({"pytest", "unittest", "mypy", "ruff", "py_compile", "compileall", "doctest"})
_PYTHON_SCRIPT_HINTS = ("test", "verify", "check", "lint")
_JS_HEADS = frozenset({"npm", "pnpm", "yarn", "bun"})
_JS_VERIFY_SUBCOMMANDS = frozenset({"test", "t", "build", "lint", "typecheck", "check"})
_JS_SCRIPT_HINTS = ("test", "verify", "lint", "typecheck", "check", "build")
_JVM_HEADS = frozenset({"mvn", "mvnw", "gradle", "gradlew"})
# Runner prefixes that execute the command that follows them: (head, words consumed before the inner command).
_RUNNER_PREFIXES: tuple[tuple[tuple[str, ...], int], ...] = (
    (("uv", "run"), 2), (("poetry", "run"), 2), (("pdm", "run"), 2), (("hatch", "run"), 2),
    (("pipenv", "run"), 2), (("conda", "run"), 2), (("pnpm", "exec"), 2), (("yarn", "exec"), 2),
    (("bundle", "exec"), 2), (("npx",), 1), (("pnpx",), 1), (("bunx",), 1), (("uvx",), 1),
)
_MUTATING_HEADS = frozenset({"tee", "patch", "set-content", "out-file", "add-content", "sc"})
_QUOTED = re.compile(r"'[^']*'|\"(?:[^\"\\`]|[\\`].)*\"", re.S)
_SAFE_REDIRECT = re.compile(r"\d?>&\d|&?\d?>{1,2}\s*(?:/dev/null|\$null|nul)\b", re.I)
_SEGMENT_TOKEN = re.compile(r"'[^']*'|\"(?:[^\"\\`]|[\\`].)*\"|\|\||&&|[;|\n]", re.S)


_DOC_SUFFIXES = frozenset({".md", ".rst"})   # 不含 .txt：requirements.txt、CMakeLists.txt 會改變建置


def is_unverifiable_edit(path: str, *, memory_dir: Path | None = None, workdir: Path | None = None) -> bool:
    """True for files no test run can verify: documentation (*.md, *.rst) and anything under the memory folder."""
    norm = path.strip().replace("\\", "/")
    if Path(norm).suffix.lower() in _DOC_SUFFIXES:
        return True
    if memory_dir is None:
        return False
    target = Path(norm)
    if not target.is_absolute():
        if workdir is None:
            return False
        target = Path(workdir) / target
    resolved, root = os.path.normcase(os.path.abspath(target)), os.path.normcase(os.path.abspath(memory_dir))
    return resolved == root or resolved.startswith(root.rstrip(os.sep) + os.sep)


def _segments(command: str) -> list[str]:
    """Split a command on ;, |, ||, && and newlines, but not inside quotes (python -c 'import x; assert x')."""
    parts: list[str] = []
    start = 0
    for m in _SEGMENT_TOKEN.finditer(command):
        if m.group()[0] in "'\"":
            continue
        parts.append(command[start:m.start()])
        start = m.end()
    parts.append(command[start:])
    return [p.strip() for p in parts if p.strip()]


def _cmd_name(word: str) -> str:
    return re.split(r"[/\\]", word)[-1].lower().removesuffix(".exe")


def _unwrap_runners(words: list[str]) -> list[str]:
    """Strip runner prefixes (uv run, npx, timeout 60, ...) until the real command is at words[0]."""
    while words:
        head = _cmd_name(words[0])
        if head == "timeout":
            rest = words[1:]
            while rest and rest[0].startswith("-"):
                rest = rest[1:]
            words = rest[1:]   # drop the duration
            continue
        for lead, size in _RUNNER_PREFIXES:
            got = tuple(_cmd_name(w) if i == 0 else w.lower() for i, w in enumerate(words[:len(lead)]))
            if got == lead:
                rest = words[size:]
                while rest and rest[0].startswith("-"):   # runner options such as uv run --frozen
                    rest = rest[1:]
                words = rest
                break
        else:
            return words
    return words


def _segment_words(segment: str) -> list[str] | None:
    try:
        words = split_words(segment)
    except ValueError:
        return None
    idx = command_index(words)
    if idx < 0 or idx >= len(words):
        return None
    return words[idx:]


def _segment_verifies(inner: list[str]) -> bool:
    if not inner:
        return False
    if known_test_command(inner) > 0:
        return True
    head = _cmd_name(inner[0])
    args = [w.lower() for w in inner[1:]]
    sub = args[0] if args else ""
    if head in _VERIFY_HEADS:
        return True
    if head in _PYTHON_HEADS:
        if sub == "-m" and len(args) >= 2:
            return args[1] in _PYTHON_VERIFY_MODULES
        if sub == "-c" and len(inner) >= 3:
            return "assert" in inner[2]
        script = next((a for a in args if not a.startswith("-")), "")
        return script.endswith(".py") and any(h in script for h in _PYTHON_SCRIPT_HINTS)
    if head == "cargo":
        return sub in {"test", "check", "clippy", "build"}
    if head == "go":
        return sub in {"test", "vet", "build"}
    if head in _JS_HEADS:
        if sub in _JS_VERIFY_SUBCOMMANDS:
            return True
        return sub == "run" and len(inner) >= 3 and any(k in inner[2].lower() for k in _JS_SCRIPT_HINTS)
    if head == "dotnet":
        return sub in {"test", "build"}
    if head in _JVM_HEADS:
        return any(a in {"test", "check", "verify", "build"} for a in args)
    if head == "make":
        return any(a in {"test", "check", "verify", "lint", "build"} for a in args)
    return False


def is_verification_command(command: str) -> bool:
    """Return True when a shell command really runs tests, lint, type checks or a build.

    Read-only commands (ls, git status, echo) never count. The final segment must itself be a
    verification command, so pipelines or trailing commands (pytest | tail, pytest; echo done,
    pytest || true) cannot mask a failing exit code.
    """
    if not command or not command.strip():
        return False
    if is_read_only_bash(command):
        return False
    segments = _segments(command)
    if not segments:
        return False
    last_words = _segment_words(segments[-1])
    return bool(last_words and _segment_verifies(_unwrap_runners(last_words)))


def verification_near_miss(command: str) -> str | None:
    """Explain why a command that contains a test run did not count as verification, or None when it never tried.

    A pipeline or command chain is judged by its last segment (see is_verification_command), so
    `pytest -q 2>&1 | tail` never counts. The explanation tells the model to run the command without the pipe.
    """
    if not command.strip() or is_read_only_bash(command) or is_verification_command(command):
        return None
    segments = _segments(command)
    for segment in segments[:-1]:
        words = _segment_words(segment)
        if words and _segment_verifies(_unwrap_runners(words)):
            bare = re.sub(r"\s*\d?>&\d\s*$", "", segment).strip()
            return (f"`{command.strip()[:120]}` did not count as verification: a pipeline or command chain is judged by "
                    f"its last segment (`{segments[-1][:60]}`), because it can hide a failing test run. "
                    f"Run the test command alone, without a pipe, `;`, `||` or trailing commands, for example `{bare}`.")
    return None


def is_bash_file_mutation(command: str) -> bool:
    """Return True when a shell command writes files (output redirection, tee, sed -i, git apply, Set-Content)."""
    if not command or not command.strip() or is_read_only_bash(command) or is_verification_command(command):
        return False
    bare = _SAFE_REDIRECT.sub(" ", _QUOTED.sub(" ", command))
    if ">" in bare:
        return True
    for seg in _segments(command):
        words = _segment_words(seg)
        if not words:
            continue
        head = _cmd_name(words[0])
        if head in _MUTATING_HEADS:
            return True
        if head == "sed" and any(w.startswith(("-i", "--in-place")) for w in words[1:]):
            return True
        if head == "git" and len(words) >= 2 and words[1].lower() == "apply":
            return True
    return False


@dataclass(frozen=True)
class GateDecision:
    """Outcome of a single execution gate check."""

    allowed: bool
    gate: str
    reason: str = ""
    details: Mapping[str, Any] = MappingProxyType({})


@dataclass(frozen=True)
class VerificationRecord:
    """Recorded passing verification command executed during a session."""

    step: int
    tool_name: str
    command: str
    exit_code: int
    summary: str


@dataclass(frozen=True)
class GateMetrics:
    """Quantitative overreach and under-finish telemetry snapshot."""

    overreach_peak_wip: int
    max_concurrent_in_progress: int
    overreach_ratio: float
    overreach_rejects: int
    close_attempts: int
    underfinish_rejects: int
    underfinish_rate: float
    convergence_mode_triggered: bool
    modified_files: tuple[str, ...]
    unverified_files: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        """Serialize metrics into a JSON-safe dictionary."""
        return {
            "overreach_peak_wip": self.overreach_peak_wip,
            "max_concurrent_in_progress": self.max_concurrent_in_progress,
            "overreach_ratio": self.overreach_ratio,
            "overreach_rejects": self.overreach_rejects,
            "close_attempts": self.close_attempts,
            "underfinish_rejects": self.underfinish_rejects,
            "underfinish_rate": self.underfinish_rate,
            "convergence_mode_triggered": self.convergence_mode_triggered,
            "modified_files": list(self.modified_files),
            "unverified_files": list(self.unverified_files),
        }


class ExecutionGate:
    """Per-AgentScope stateful hard gate enforcing WIP limits, convergence mode, and post-edit verification."""

    def __init__(
        self,
        *,
        enabled: bool = True,
        max_concurrent_in_progress: int | None = None,
        max_unverified_tasks: int | None = None,
        convergence_turn_threshold: float | None = None,
        max_completion_gate_retries: int | None = None,
    ) -> None:
        if max_concurrent_in_progress is None:
            max_concurrent_in_progress = int_constant("MAX_CONCURRENT_IN_PROGRESS_TASKS")
        if max_unverified_tasks is None:
            max_unverified_tasks = int_constant("MAX_UNVERIFIED_TASKS")
        if convergence_turn_threshold is None:
            convergence_turn_threshold = float_constant("CONVERGENCE_TURN_THRESHOLD")
        if max_completion_gate_retries is None:
            max_completion_gate_retries = int_constant("MAX_COMPLETION_GATE_RETRIES")
        self.enabled = enabled
        self.max_concurrent_in_progress = max(1, max_concurrent_in_progress)
        self.max_unverified_tasks = max(1, max_unverified_tasks)
        self.convergence_turn_threshold = convergence_turn_threshold
        self.max_completion_gate_retries = max(0, max_completion_gate_retries)
        self._step = 0
        self.current_turn = 0
        self.max_turns = int_constant("DEFAULT_MAX_TURNS")
        self._modified_files: dict[str, int] = {}
        self._verifications: list[VerificationRecord] = []
        self._last_passing_verification_step = 0
        self.completion_gate_retries = 0
        self.overreach_peak_wip = 0
        self.overreach_rejects = 0
        self.close_attempts = 0
        self.underfinish_rejects = 0
        self.convergence_mode_triggered = False
        self._convergence_notified = False
        self._last_failed_verification: VerificationRecord | None = None
        self._near_miss: str | None = None

    def begin_request(self, max_turns: int) -> None:
        """Reset all per-request state so one user request never inherits another request's gate state."""
        self.current_turn = 0
        self.max_turns = max(1, max_turns)
        self.completion_gate_retries = 0
        self.overreach_peak_wip = 0
        self.overreach_rejects = 0
        self.close_attempts = 0
        self.underfinish_rejects = 0
        self.convergence_mode_triggered = False
        self._convergence_notified = False
        self._modified_files.clear()
        self._last_passing_verification_step = 0
        self._last_failed_verification = None
        self._near_miss = None

    def configure(
        self,
        *,
        enabled: bool,
        max_concurrent_in_progress: int,
        max_unverified_tasks: int,
        convergence_turn_threshold: float,
        max_completion_gate_retries: int,
    ) -> None:
        """Update gate settings in place (Agent.reconfigure keeps the live gate in sync with RunConfig)."""
        self.enabled = enabled
        self.max_concurrent_in_progress = max(1, max_concurrent_in_progress)
        self.max_unverified_tasks = max(1, max_unverified_tasks)
        self.convergence_turn_threshold = convergence_turn_threshold
        self.max_completion_gate_retries = max(0, max_completion_gate_retries)

    def update_turn(self, current_turn: int, max_turns: int) -> None:
        """Update current turn progress and latch convergence mode trigger telemetry."""
        self.current_turn = current_turn
        self.max_turns = max(1, max_turns)
        if self.in_convergence_mode:
            self.convergence_mode_triggered = True

    @property
    def in_convergence_mode(self) -> bool:
        """Return True when remaining turn fraction is at or below convergence_turn_threshold."""
        if not self.enabled or self.max_turns <= 0 or self.current_turn <= 0:
            return False
        remaining_ratio = max(0, self.max_turns - self.current_turn) / self.max_turns
        return remaining_ratio <= self.convergence_turn_threshold

    def record_file_edit(self, path: str, *, memory_dir: Path | None = None, workdir: Path | None = None) -> None:
        """Record a successful file modification at the next logical step.

        Documentation and memory files are not recorded: no test run can verify them, so they must not hold the
        turn open. `memory_dir` and `workdir` let a path be recognized as a memory file.
        """
        norm = path.strip().replace("\\", "/")
        if not norm or is_unverifiable_edit(norm, memory_dir=memory_dir, workdir=workdir):
            return
        self._step += 1
        self._modified_files[norm] = self._step

    def record_verification(self, tool_name: str, command: str, exit_code: int | None, summary: str = "") -> bool:
        """Record a verification run; only a real verification command with exit_code == 0 clears prior edits.

        Returns True when the run counted as a passing verification.
        """
        if tool_name != "e2e_verify" and not is_verification_command(command):
            return False
        self._step += 1
        self._near_miss = None
        if exit_code == 0:
            self._verifications.append(VerificationRecord(self._step, tool_name, command, 0, summary[:300]))
            self._last_passing_verification_step = self._step
            self._last_failed_verification = None
            return True
        if exit_code is not None:
            self._last_failed_verification = VerificationRecord(
                self._step, tool_name, command, exit_code, summary[:300])
        return False

    def note_unrecognized_bash(self, command: str) -> None:
        """Remember why a Bash command that ran tests did not count, so the turn-end feedback can say so."""
        why = verification_near_miss(command)
        if why is not None:
            self._near_miss = why

    def record_explicit_verification(self, summary: str, *, tool_name: str = "e2e_verify") -> None:
        """Record an explicit passing verification marker (no command to classify, so it always counts)."""
        self._step += 1
        self._verifications.append(VerificationRecord(self._step, tool_name, summary, 0, summary[:300]))
        self._last_passing_verification_step = self._step
        self._last_failed_verification = None

    def consume_convergence_notice(self) -> str | None:
        """Return the convergence-mode directive once per request when the remaining turns reach the threshold."""
        if not self.in_convergence_mode or self._convergence_notified:
            return None
        self._convergence_notified = True
        self.convergence_mode_triggered = True
        remaining = max(0, self.max_turns - self.current_turn)
        return (
            "<convergence-mode>\n"
            f"Turn {self.current_turn}/{self.max_turns}: {remaining} turn(s) remain, which is at or below the "
            f"{self.convergence_turn_threshold:.0%} convergence threshold. New tasks are blocked. "
            "Finish the active work, run a passing verification command after your latest edits, "
            "then conclude.\n"
            "</convergence-mode>"
        )

    def _failed_verification_note(self) -> str:
        failed = self._last_failed_verification
        if failed is None:
            return ""
        return f" Last verification `{failed.command}` failed with exit code {failed.exit_code}."

    def unverified_files(self) -> list[str]:
        """Return sorted paths modified after the latest passing verification run."""
        return sorted(p for p, step in self._modified_files.items() if step > self._last_passing_verification_step)

    def check_task_create(self, store: TaskStore, agent: str = "lead") -> GateDecision:
        """Validate whether a new task can be created under convergence mode and the unverified-task cap.

        The cap counts `agent`'s completed tasks that carry no verification evidence. Pending and in_progress
        tasks never count, so a plan with one task per step can be written in one go.
        """
        if not self.enabled:
            return GateDecision(True, "ok")
        if self.in_convergence_mode:
            self.overreach_rejects += 1
            return GateDecision(
                False,
                "convergence_mode",
                reason=(
                    f"Convergence Mode active (turn {self.current_turn}/{self.max_turns}, "
                    f"<= {self.convergence_turn_threshold:.0%} turns remaining): "
                    "cannot create new tasks; finish and verify existing work."
                ),
            )
        unverified = [t for t in store.list()
                      if t.status == "completed" and t.owner == agent and not t.verification_evidence.strip()]
        if len(unverified) >= self.max_unverified_tasks:
            self.overreach_rejects += 1
            ids = ", ".join(f"#{t.id}" for t in unverified)
            return GateDecision(
                False,
                "unverified_cap",
                reason=(
                    f"Cannot create new task: {len(unverified)} completed tasks have no verification evidence "
                    f"(limit {self.max_unverified_tasks}: {ids}). Add verification_evidence to them with TaskUpdate first."
                ),
                details=MappingProxyType({"unverified_tasks": tuple(t.id for t in unverified), "limit": self.max_unverified_tasks}),
            )
        return GateDecision(True, "ok")

    def check_task_update(
        self,
        store: TaskStore,
        task: Task,
        new_status: str | None,
        *,
        verification_evidence: str | None = None,
        agent: str = "lead",
    ) -> GateDecision:
        """Validate task status transitions against WIP limit, convergence mode, and verification evidence.

        The WIP limit counts only `agent`'s own live claims: another agent's tasks, and tasks whose claiming
        process has exited, do not use up this agent's slots.
        """
        if not self.enabled or new_status is None:
            return GateDecision(True, "ok")
        if new_status == "in_progress" and task.status != "in_progress":
            if self.in_convergence_mode:
                self.overreach_rejects += 1
                return GateDecision(
                    False,
                    "convergence_mode",
                    reason=(
                        f"Convergence Mode active (turn {self.current_turn}/{self.max_turns}, "
                        f"<= {self.convergence_turn_threshold:.0%} turns remaining): "
                        f"cannot start new in_progress task #{task.id}; finish and verify current work."
                    ),
                )
            active = [t for t in store.list() if t.id != task.id and store.holds_live_claim(t, agent)]
            attempted = len(active) + 1
            self.overreach_peak_wip = max(self.overreach_peak_wip, attempted)
            if len(active) >= self.max_concurrent_in_progress:
                self.overreach_rejects += 1
                active_desc = ", ".join(f"#{t.id} {t.subject}" for t in active)
                return GateDecision(
                    False,
                    "wip_limit",
                    reason=(
                        f"WIP limit reached ({self.max_concurrent_in_progress}): active in_progress tasks "
                        f"[{active_desc}]. Complete or pause an active task before starting #{task.id}."
                    ),
                    details=MappingProxyType({
                        "active_tasks": tuple(t.id for t in active),
                        "limit": self.max_concurrent_in_progress,
                    }),
                )
            return GateDecision(True, "ok")
        if new_status == "completed" and task.status != "completed":
            self.close_attempts += 1
            evidence = (verification_evidence if verification_evidence is not None else task.verification_evidence).strip()
            if not evidence:
                self.underfinish_rejects += 1
                return GateDecision(
                    False,
                    "verification_evidence",
                    reason=(
                        "Cannot mark task completed without non-empty verification_evidence. "
                        "Run verification and call TaskUpdate with verification_evidence, "
                        'e.g. {"taskId": "' + task.id + '", "status": "completed", '
                        '"verification_evidence": "pytest tests/... passed (exit 0)"}.'
                    ),
                )
            unverified = self.unverified_files()
            if unverified:
                self.underfinish_rejects += 1
                return GateDecision(
                    False,
                    "verification_evidence",
                    reason=(
                        f"Cannot mark task #{task.id} completed: modified files ({', '.join(unverified)}) "
                        "have no passing verification run (exit_code=0) after the latest edit. "
                        "Run tests/verification first." + self._failed_verification_note()
                        + (f" {self._near_miss}" if self._near_miss else "")
                    ),
                    details=MappingProxyType({"unverified_files": tuple(unverified)}),
                )
            return GateDecision(True, "ok")
        return GateDecision(True, "ok")

    def check_turn_end(self, store: TaskStore | None, agent: str = "lead") -> GateDecision:
        """Validate whether `agent` may finish the request cleanly without active tasks or unverified edits.

        Only tasks `agent` itself holds count: a subagent is not blocked by the lead's tasks, and a task whose
        claiming process has exited (an earlier crashed session) is not anyone's active work.
        """
        if not self.enabled:
            return GateDecision(True, "turn_end")
        active = [t for t in store.list() if store.holds_live_claim(t, agent)] if store is not None else []
        unverified = self.unverified_files()
        self.close_attempts += 1
        if not active and not unverified:
            return GateDecision(True, "turn_end")
        self.underfinish_rejects += 1
        parts: list[str] = []
        if active:
            parts.append("in_progress tasks remaining: "
                         + ", ".join(f"#{t.id} {t.subject} [{t.owner}]" for t in active))
        if unverified:
            parts.append("modified files without post-edit passing verification: " + ", ".join(unverified)
                         + self._failed_verification_note())
            if self._near_miss:
                parts.append(self._near_miss)
        return GateDecision(
            False,
            "turn_end",
            reason="; ".join(parts),
            details=MappingProxyType({
                "in_progress_tasks": tuple(t.id for t in active),
                "unverified_files": tuple(unverified),
            }),
        )

    def metrics(self) -> GateMetrics:
        """Compute current overreach and under-finish telemetry metrics."""
        unverified = tuple(self.unverified_files())
        modified = tuple(sorted(self._modified_files))
        overreach_ratio = round(self.overreach_peak_wip / max(1, self.max_concurrent_in_progress), 4)
        underfinish_rate = round(self.underfinish_rejects / self.close_attempts, 4) if self.close_attempts > 0 else 0.0
        return GateMetrics(
            overreach_peak_wip=self.overreach_peak_wip,
            max_concurrent_in_progress=self.max_concurrent_in_progress,
            overreach_ratio=overreach_ratio,
            overreach_rejects=self.overreach_rejects,
            close_attempts=self.close_attempts,
            underfinish_rejects=self.underfinish_rejects,
            underfinish_rate=underfinish_rate,
            convergence_mode_triggered=self.convergence_mode_triggered,
            modified_files=modified,
            unverified_files=unverified,
        )
