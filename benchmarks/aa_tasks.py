"""Deterministic, zero-LLM-judge loaders and out-of-sandbox graders for the Artificial Analysis Public Track.

Datasets under benchmarks/.cache/aa/:
  - livecodebench/test6.jsonl      (LiveCodeBench v6, 175 rows, stdin + functional LeetCode)
  - aime25/test.jsonl              (AIME 2025, 30 rows, exact integer 0..999)
  - ifbench/IFBench_test.jsonl     (IFBench, 300 rows, deterministic constraint verifiers)
  - scicode/problems_test.jsonl    (SciCode, 65 rows; requires external test_data.h5 + h5py + numpy)
  - gpqa/gpqa_diamond.csv          (GPQA Diamond, opt-in if present, deterministic seeded MCQ)

Zero-Trust invariants:
  - Private LiveCodeBench test cases and SciCode targets are NEVER written into the agent sandbox.
  - SciCode NEVER fakes targets: when test_data.h5 or h5py/numpy are missing, scicode_runtime_status()
    reports the exact blocker and load_aa_tasks(..., include_unavailable=False) records it as skipped.
  - IFBench verifiers fail closed explicitly (`unsupported_verifier:<id>`) for any unimplemented ID.
  - Code execution runs in an isolated fresh subprocess outside the sandbox with strict per-test timeouts.
"""

from __future__ import annotations

import base64
import csv
import inspect
import io
import json
import os
import pickletools
import random
import re
import string
import subprocess
import sys
import tempfile
import textwrap
import time
import unicodedata
import zlib
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from typing import Any

from benchmarks.tasks import CACHE_ROOT, GradeResult, TaskSpec, _extract_final_answer

try:
    import syllapy as _syllapy
except ImportError:
    _syllapy = None

REPO_ROOT = Path(__file__).resolve().parents[1]

AA_AXES: tuple[str, ...] = (
    "aa_livecodebench",
    "aa_scicode",
    "aa_aime25",
    "aa_ifbench",
    "aa_gpqa",
)

DEFAULT_QUICK_MANIFEST = Path(__file__).resolve().parent / "manifests" / "aa_quick_v1.json"
QUICK_MANIFEST_V2 = Path(__file__).resolve().parent / "manifests" / "aa_quick_v2.json"


def load_aa_quick_manifest(version: str = "v2") -> dict[str, object]:
    """Load the deterministic AA Quick Profile manifest (`v2` default, `v1` legacy)."""
    norm = version.strip().lower()
    if norm in ("v2", "aa_quick_v2"):
        path = QUICK_MANIFEST_V2
    elif norm in ("v1", "aa_quick_v1"):
        path = DEFAULT_QUICK_MANIFEST
    else:
        raise ValueError(f"Unsupported AA quick manifest version: {version!r} (expected 'v1' or 'v2')")
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"Invalid AA quick manifest JSON object: {path}")
    return data

_LCB_PER_TEST_TIMEOUT_S = 5.0
_LCB_TOTAL_BUDGET_S = 60.0
_SCICODE_TIMEOUT_S = 60.0

_LCB_PRELUDE = textwrap.dedent(
    """\
    import bisect
    import collections
    import functools
    import heapq
    import itertools
    import math
    import re
    import string
    import sys
    from bisect import *
    from collections import *
    from functools import *
    from heapq import *
    from itertools import *
    from math import *
    from typing import *

    sys.setrecursionlimit(1000000)
    if hasattr(sys, "set_int_max_str_digits"):
        sys.set_int_max_str_digits(1000000)
    """
)

# Standard 179-word English stopword list (NLTK English stopwords, embedded for zero-dep determinism).
_ENGLISH_STOP_WORDS: frozenset[str] = frozenset(
    {
        "a", "about", "above", "after", "again", "against", "ain", "all", "am", "an", "and",
        "any", "are", "aren", "aren't", "as", "at", "be", "because", "been", "before", "being",
        "below", "between", "both", "but", "by", "can", "couldn", "couldn't", "d", "did",
        "didn", "didn't", "do", "does", "doesn", "doesn't", "doing", "don", "don't", "down",
        "during", "each", "few", "for", "from", "further", "had", "hadn", "hadn't", "has",
        "hasn", "hasn't", "have", "haven", "haven't", "having", "he", "he'd", "he'll", "he's",
        "her", "here", "hers", "herself", "him", "himself", "his", "how", "i", "i'd", "i'll",
        "i'm", "i've", "if", "in", "into", "is", "isn", "isn't", "it", "it'd", "it'll", "it's",
        "its", "itself", "just", "ll", "m", "ma", "me", "mightn", "mightn't", "more", "most",
        "mustn", "mustn't", "my", "myself", "needn", "needn't", "no", "nor", "not", "now", "o",
        "of", "off", "on", "once", "only", "or", "other", "our", "ours", "ourselves", "out",
        "over", "own", "re", "s", "same", "shan", "shan't", "she", "she'd", "she'll", "she's",
        "should", "should've", "shouldn", "shouldn't", "so", "some", "such", "t", "than",
        "that", "that'll", "the", "their", "theirs", "them", "themselves", "then", "there",
        "these", "they", "they'd", "they'll", "they're", "they've", "this", "those", "through",
        "to", "too", "under", "until", "up", "ve", "very", "was", "wasn", "wasn't", "we",
        "we'd", "we'll", "we're", "we've", "were", "weren", "weren't", "what", "when", "where",
        "which", "while", "who", "whom", "why", "will", "with", "won", "won't", "wouldn",
        "wouldn't", "y", "you", "you'd", "you'll", "you're", "you've", "your", "yours",
        "yourself", "yourselves",
    }
)

# Curated stdlib English verb lexicon for deterministic zero-dependency `words:start_verb` verification.
_COMMON_VERBS: frozenset[str] = frozenset(
    {
        "accept", "achieve", "act", "activate", "adapt", "add", "address", "adjust", "adopt",
        "advance", "advise", "affect", "agree", "align", "allow", "alter", "analyze", "analyse",
        "announce", "answer", "appear", "apply", "approach", "approve", "argue", "arise",
        "arrange", "arrive", "ask", "assert", "assess", "assign", "assist", "assume", "assure",
        "attach", "attack", "attempt", "attend", "attract", "avoid", "balance", "base", "be",
        "bear", "beat", "become", "begin", "behold", "believe", "belong", "bend", "benefit",
        "bind", "blame", "blend", "block", "boost", "borrow", "break", "breathe", "bring",
        "build", "burn", "buy", "calculate", "call", "capture", "care", "carry", "cast", "catch",
        "cause", "celebrate", "challenge", "change", "charge", "chase", "check", "choose",
        "cite", "claim", "clarify", "classify", "clean", "clear", "climb", "close", "collect",
        "combine", "come", "command", "commit", "communicate", "compare", "compel", "compete",
        "compile", "complain", "complete", "compose", "comprehend", "compute", "concentrate",
        "conclude", "conduct", "confirm", "connect", "conquer", "consider", "consist",
        "construct", "consult", "consume", "contain", "continue", "contribute", "control",
        "convert", "convey", "convince", "cook", "copy", "correct", "count", "cover", "craft",
        "create", "critique", "cross", "cut", "dare", "deal", "debate", "decide", "declare",
        "decode", "decrease", "dedicate", "deduce", "define", "deliver", "demand",
        "demonstrate", "deny", "depart", "depend", "depict", "derive", "describe", "design",
        "desire", "destroy", "detail", "detect", "determine", "develop", "devise", "devote",
        "die", "differ", "differentiate", "dig", "direct", "discover", "discuss", "display",
        "distinguish", "distribute", "dive", "divide", "do", "document", "dominate", "doubt",
        "drag", "draw", "dream", "dress", "drink", "drive", "drop", "earn", "eat", "edit",
        "educate", "elect", "elevate", "eliminate", "embrace", "emerge", "emphasize",
        "emphasise", "employ", "empower", "enable", "encode", "encourage", "end", "endure",
        "enforce", "engage", "engineer", "enhance", "enjoy", "ensure", "enter", "entertain",
        "equip", "erase", "establish", "estimate", "evaluate", "evolve", "examine", "exceed",
        "exchange", "exclude", "execute", "exercise", "exhibit", "exist", "expand", "expect",
        "experience", "experiment", "explain", "explore", "export", "expose", "express",
        "extend", "extract", "face", "facilitate", "fail", "fall", "fear", "feature", "feed",
        "feel", "fetch", "fight", "figure", "fill", "filter", "find", "finish", "fit", "fix",
        "flow", "fly", "focus", "follow", "forbid", "force", "forget", "forgive", "form",
        "formulate", "foster", "found", "frame", "free", "freeze", "fulfill", "function", "gain",
        "gather", "gaze", "generate", "get", "give", "glance", "go", "govern", "grab", "grant",
        "grasp", "greet", "grow", "guarantee", "guard", "guess", "guide", "handle", "hang",
        "happen", "harm", "hate", "have", "head", "heal", "hear", "help", "hide", "highlight",
        "hint", "hire", "hit", "hold", "honor", "hope", "host", "hunt", "hurry", "identify",
        "ignore", "illustrate", "imagine", "implement", "imply", "import", "impose", "improve",
        "include", "incorporate", "increase", "indicate", "induce", "infer", "influence",
        "inform", "inherit", "initiate", "inject", "insert", "insist", "inspect", "inspire",
        "install", "instruct", "integrate", "intend", "interact", "interpret", "interrupt",
        "introduce", "invent", "invest", "investigate", "invite", "invoke", "involve", "isolate",
        "issue", "join", "judge", "jump", "justify", "keep", "kick", "kill", "kiss", "know",
        "label", "lack", "land", "last", "laugh", "launch", "lay", "lead", "lean", "leap",
        "learn", "leave", "lend", "let", "lie", "lift", "light", "like", "limit", "link",
        "list", "listen", "live", "load", "locate", "lock", "log", "look", "lose", "love",
        "lower", "maintain", "make", "manage", "manipulate", "map", "march", "mark", "master",
        "match", "matter", "maximize", "maximise", "mean", "measure", "meet", "melt", "mention",
        "merge", "minimize", "minimise", "miss", "mix", "model", "modify", "monitor", "motivate",
        "mount", "move", "multiply", "name", "navigate", "need", "neglect", "negotiate", "note",
        "notice", "notify", "number", "obey", "object", "observe", "obtain", "occupy", "occur",
        "offer", "omit", "open", "operate", "oppose", "optimize", "optimise", "order",
        "organize", "organise", "outline", "overcome", "overlook", "own", "pack", "paint",
        "parse", "participate", "pass", "pause", "pay", "perform", "permit", "persist",
        "persuade", "pick", "picture", "place", "plan", "play", "plead", "please", "point",
        "ponder", "populate", "pose", "position", "possess", "post", "pour", "practice",
        "praise", "pray", "predict", "prefer", "prepare", "prescribe", "present", "preserve",
        "press", "presume", "pretend", "prevent", "print", "prioritize", "proceed", "process",
        "produce", "program", "progress", "project", "promise", "promote", "prompt", "pronounce",
        "propose", "protect", "prove", "provide", "provoke", "publish", "pull", "pursue", "push",
        "put", "qualify", "quantify", "question", "quit", "quote", "race", "raise", "range",
        "rank", "rate", "reach", "react", "read", "realize", "realise", "reason", "recall",
        "receive", "recite", "recognize", "recognise", "recommend", "record", "recover",
        "reduce", "refer", "reflect", "reform", "refuse", "regard", "register", "regret",
        "regulate", "reinforce", "reject", "relate", "relax", "release", "rely", "remain",
        "remember", "remind", "remove", "render", "renew", "repair", "repeat", "replace",
        "reply", "report", "represent", "request", "require", "rescue", "research", "resemble",
        "reserve", "reside", "resist", "resolve", "respect", "respond", "rest", "restore",
        "restrict", "result", "resume", "retain", "retire", "retrieve", "return", "reveal",
        "reverse", "review", "revise", "ride", "ring", "rise", "risk", "roll", "rotate", "route",
        "rub", "ruin", "rule", "run", "rush", "sail", "satisfy", "save", "say", "scale", "scan",
        "scatter", "schedule", "score", "search", "secure", "see", "seek", "seem", "seize",
        "select", "sell", "send", "sense", "separate", "serve", "set", "settle", "shake",
        "shape", "share", "shed", "shift", "shine", "shoot", "shop", "shout", "show", "shrink",
        "shut", "sign", "signal", "simplify", "simulate", "sing", "sink", "sit", "skip", "sleep",
        "slide", "slip", "smile", "smoke", "snap", "solve", "sort", "sound", "span", "spark",
        "speak", "specify", "spend", "spin", "split", "spread", "spring", "stand", "stare",
        "start", "state", "stay", "steal", "steer", "step", "stick", "stimulate", "stop",
        "store", "strengthen", "stress", "stretch", "strike", "strive", "structure", "struggle",
        "study", "submit", "subscribe", "substitute", "succeed", "suffer", "suggest", "suit",
        "sum", "summarize", "summarise", "supply", "support", "suppose", "suppress", "surpass",
        "surprise", "surround", "survey", "survive", "suspect", "suspend", "sustain", "swap",
        "swear", "sweep", "swim", "swing", "switch", "symbolize", "symbolise", "synthesize",
        "synthesise", "take", "talk", "tap", "target", "taste", "teach", "tear", "tell", "tend",
        "test", "thank", "think", "threaten", "throw", "tie", "toggle", "tolerate", "touch",
        "trace", "track", "trade", "train", "transfer", "transform", "translate", "transmit",
        "transport", "trap", "travel", "treat", "trigger", "trim", "trust", "try", "turn",
        "twist", "type", "uncover", "undergo", "underline", "understand", "undertake", "undo",
        "unfold", "unify", "unite", "unlock", "unpack", "update", "upgrade", "uphold", "upload",
        "urge", "use", "utilize", "utilise", "validate", "value", "vanish", "vary", "verify",
        "view", "violate", "visit", "visualize", "visualise", "voice", "volunteer", "vote",
        "wait", "wake", "walk", "wander", "want", "warm", "warn", "wash", "waste", "watch",
        "wear", "weave", "weigh", "welcome", "whisper", "win", "wipe", "wish", "withdraw",
        "withstand", "witness", "wonder", "work", "worry", "wrap", "write", "yield",
    }
)

_NON_VERB_FIRST_WORDS: frozenset[str] = frozenset(
    {
        "the", "a", "an", "i", "we", "you", "he", "she", "it", "they", "this", "that", "these",
        "those", "my", "your", "his", "her", "its", "our", "their", "some", "any", "every",
        "each", "all", "no", "none", "many", "much", "few", "several", "most", "both", "neither",
        "either", "in", "on", "at", "to", "for", "with", "from", "by", "about", "as", "into",
        "of", "over", "under", "between", "through", "during", "before", "after", "since",
        "until", "while", "because", "although", "though", "if", "when", "where", "why", "how",
        "what", "which", "who", "whom", "whose", "yes", "no", "sure", "certainly", "hello",
        "hi", "hey", "greetings", "here", "there", "now", "then", "today", "first", "second",
        "finally", "however", "therefore", "moreover", "furthermore", "actually", "basically",
        "literally", "obviously", "unfortunately", "fortunately", "galois", "theory",
    }
)

_NON_VERB_SUFFIX_FALSE_POSITIVES: frozenset[str] = frozenset(
    {
        "chocolate", "climate", "corporate", "delicate", "accurate", "adequate", "appropriate",
        "private", "ultimate", "fortunate", "immediate", "moderate", "desperate", "separate",
        "certificate", "template", "candidate", "estate", "plate", "state", "gate", "date",
        "late", "rate", "size", "prize", "city", "beauty", "duty", "safety", "society",
        "property", "reality", "quality", "quantity", "ability", "identity", "activity",
        "community", "opportunity", "security", "gravity", "density", "velocity", "infinity",
    }
)

_CONJUNCTIONS: frozenset[str] = frozenset(
    {
        "and", "but", "or", "nor", "for", "yet", "so", "although", "though", "because",
        "since", "unless", "until", "while", "whereas", "whenever", "wherever", "whether",
        "if", "as", "before", "after", "once", "than", "that", "either", "neither",
    }
)

_PRONOUNS: frozenset[str] = frozenset(
    {
        "i", "me", "my", "mine", "myself", "you", "your", "yours", "yourself", "yourselves",
        "he", "him", "his", "himself", "she", "her", "hers", "herself", "it", "its", "itself",
        "we", "us", "our", "ours", "ourselves", "they", "them", "their", "theirs", "themselves",
        "who", "whom", "whose", "which", "that", "this", "these", "those",
        "anybody", "anyone", "anything", "everybody", "everyone", "everything",
        "nobody", "noone", "nothing", "somebody", "someone", "something",
    }
)


# ---------------------------------------------------------------------------
# Shared extraction & environment helpers
# ---------------------------------------------------------------------------

def _aa_root(cache: Path) -> Path:
    return cache / "aa"


def _display_path(path: Path) -> str:
    """Return a repo-relative POSIX path when inside REPO_ROOT, else POSIX path."""
    try:
        return path.resolve().relative_to(REPO_ROOT.resolve()).as_posix()
    except ValueError:
        return path.as_posix()


def _ascii_nfkd(text: str) -> str:
    return unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")


def _count_syllables(word: str) -> int:
    clean = re.sub(r"[^a-z]", "", word.lower())
    if not clean:
        return 0
    if _syllapy is not None:
        return int(_syllapy.count(clean))
    if len(clean) <= 3:
        return 1
    trimmed = clean
    if (
        trimmed.endswith("e")
        and not (len(trimmed) >= 3 and trimmed.endswith("le") and trimmed[-3] not in "aeiouy")
        and not trimmed.endswith(("ee", "ye", "oe"))
    ):
        trimmed = trimmed[:-1]
    groups = re.findall(r"[aeiouy]+", trimmed)
    return max(1, len(groups))


def _minimal_subprocess_env() -> dict[str, str]:
    env: dict[str, str] = {
        "PYTHONNOUSERSITE": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONHASHSEED": "0",
        "PYTHONIOENCODING": "utf-8",
    }
    for key in ("SYSTEMROOT", "WINDIR", "PATH", "TEMP", "TMP", "HOME"):
        val = os.environ.get(key)
        if val is not None:
            env[key] = val
    return env


def _strip_code_fence(text: str) -> str:
    """Return the body of the last fenced code block, preferring python-tagged blocks."""
    if not text:
        return ""
    py_blocks = list(re.finditer(r"```(?:python|py)\s*\r?\n(.*?)```", text, flags=re.IGNORECASE | re.DOTALL))
    if py_blocks:
        return py_blocks[-1].group(1).strip() + "\n"
    any_blocks = list(re.finditer(r"```[a-zA-Z0-9_-]*\s*\r?\n(.*?)```", text, flags=re.DOTALL))
    if any_blocks:
        return any_blocks[-1].group(1).strip() + "\n"
    return ""


def _read_candidate_python(sandbox: Path, final_text: str, starter_text: str) -> tuple[str, str]:
    """Read solution.py if modified from starter, otherwise extract a fenced Python block from final_text."""
    sol_path = sandbox / "solution.py"
    if sol_path.is_file():
        content = sol_path.read_text(encoding="utf-8", errors="replace")
        if content.strip() and content.strip() != starter_text.strip():
            return content, "solution.py"
    fenced = _strip_code_fence(final_text)
    if fenced:
        return fenced, "final_text"
    return "", "none"


def _extract_boxed(text: str) -> str | None:
    """Return the content inside the last balanced \\boxed{...} expression, if present."""
    marker = "\\boxed{"
    idx = text.rfind(marker)
    if idx < 0:
        return None
    i = idx + len(marker)
    depth = 1
    out: list[str] = []
    while i < len(text) and depth > 0:
        ch = text[i]
        if ch == "{":
            depth += 1
            out.append(ch)
        elif ch == "}":
            depth -= 1
            if depth > 0:
                out.append(ch)
        else:
            out.append(ch)
        i += 1
    return "".join(out).strip() if depth == 0 else None


def _split_sentences(text: str) -> list[str]:
    stripped = text.strip()
    if not stripped:
        return []
    parts = re.split(r"(?<=[.!?])\s+|\r?\n+", stripped)
    return [p.strip() for p in parts if p.strip() and re.search(r"\w", p)]


def _alpha_words(text: str) -> list[str]:
    return re.findall(r"[A-Za-z]+(?:'[A-Za-z]+)?", text)


def _norm_words(text: str) -> list[str]:
    return re.findall(r"\w+", text.lower())


def _is_verb_base(base: str) -> bool:
    if not base or base in _NON_VERB_SUFFIX_FALSE_POSITIVES:
        return False
    if base in _COMMON_VERBS:
        return True
    if base.endswith(("ize", "ise", "ify")) and len(base) >= 5:
        return True
    if base.endswith("ate") and len(base) >= 6:
        return True
    return False


def _is_likely_verb(word: str) -> bool:
    clean = re.sub(r"^[^A-Za-z]+|[^A-Za-z]+$", "", word).lower()
    if not clean or clean in _NON_VERB_FIRST_WORDS:
        return False
    if _is_verb_base(clean):
        return True
    if clean.endswith("ies") and len(clean) >= 5 and (clean[:-3] + "y") in _COMMON_VERBS:
        return True
    if clean.endswith("s") and len(clean) >= 4 and _is_verb_base(clean[:-1]):
        return True
    if clean.endswith("es") and len(clean) >= 5 and _is_verb_base(clean[:-2]):
        return True
    if clean.endswith("ing") and len(clean) >= 5:
        base = clean[:-3]
        if _is_verb_base(base) or _is_verb_base(base + "e"):
            return True
        if len(base) >= 2 and base[-1] == base[-2] and _is_verb_base(base[:-1]):
            return True
        if clean.endswith("ying") and len(clean) >= 5 and (clean[:-4] + "ie") in _COMMON_VERBS:
            return True
    if clean.endswith("ed") and len(clean) >= 4:
        base = clean[:-2]
        if _is_verb_base(base) or _is_verb_base(base + "e"):
            return True
        if len(base) >= 2 and base[-1] == base[-2] and _is_verb_base(base[:-1]):
            return True
        if clean.endswith("ied") and len(clean) >= 4 and (clean[:-3] + "y") in _COMMON_VERBS:
            return True
    return False


# ---------------------------------------------------------------------------
# Dataset 1: LiveCodeBench v6 (out-of-sandbox public + private test grading)
# ---------------------------------------------------------------------------

# In-process byte-offset index cache for the large (134 MB) test6.jsonl file.
_LCB_INDEX_CACHE: dict[tuple[str, int], dict[str, int]] = {}


def _lcb_index(path: Path) -> dict[str, int]:
    st = path.stat()
    key = (str(path.resolve()), st.st_mtime_ns)
    cached = _LCB_INDEX_CACHE.get(key)
    if cached is not None:
        return cached
    offsets: dict[str, int] = {}
    with path.open("rb") as fh:
        while True:
            pos = fh.tell()
            raw = fh.readline()
            if not raw:
                break
            if not raw.strip():
                continue
            m = re.search(rb'"question_id"\s*:\s*"([^"]+)"', raw)
            if m:
                qid = m.group(1).decode("utf-8")
            else:
                qid = str(json.loads(raw)["question_id"])
            offsets[qid] = pos
    _LCB_INDEX_CACHE[key] = offsets
    return offsets


def _lcb_read_row(path: Path, qid: str) -> dict[str, Any]:
    offsets = _lcb_index(path)
    pos = offsets.get(qid)
    if pos is None:
        raise KeyError(f"LiveCodeBench question_id not found: {qid!r}")
    with path.open("rb") as fh:
        fh.seek(pos)
        return json.loads(fh.readline())


_PICKLE_MARK = object()
_SAFE_PUSH_LITERAL_OPS = frozenset(
    {
        "INT",
        "BININT",
        "BININT1",
        "BININT2",
        "LONG",
        "LONG1",
        "LONG4",
        "FLOAT",
        "BINFLOAT",
        "STRING",
        "BINSTRING",
        "SHORT_BINSTRING",
        "UNICODE",
        "SHORT_BINUNICODE",
        "BINUNICODE",
        "BINUNICODE8",
        "BINBYTES",
        "SHORT_BINBYTES",
        "BINBYTES8",
        "BYTEARRAY8",
    }
)


def _pop_to_mark(stack: list[object]) -> list[object]:
    for idx in range(len(stack) - 1, -1, -1):
        if stack[idx] is _PICKLE_MARK:
            items = stack[idx + 1 :]
            del stack[idx:]
            return items
    raise ValueError("Malformed pickle stream: MARK not found on stack")


def _safe_decode_pickled_json(payload: bytes) -> object:
    """Safely decode primitive/container-only pickle payloads using pickletools without executing callables."""
    stack: list[object] = []
    memo: dict[int, object] = {}
    stopped = False

    for op, arg, _pos in pickletools.genops(payload):
        name = op.name
        if name in ("PROTO", "FRAME"):
            continue
        if name == "STOP":
            stopped = True
            break
        if name == "NONE":
            stack.append(None)
        elif name == "NEWTRUE":
            stack.append(True)
        elif name == "NEWFALSE":
            stack.append(False)
        elif name in _SAFE_PUSH_LITERAL_OPS:
            stack.append(bytes(arg) if isinstance(arg, bytearray) else arg)
        elif name == "MARK":
            stack.append(_PICKLE_MARK)
        elif name == "EMPTY_LIST":
            stack.append([])
        elif name == "EMPTY_DICT":
            stack.append({})
        elif name == "EMPTY_TUPLE":
            stack.append(())
        elif name == "TUPLE1":
            if not stack:
                raise ValueError("Malformed pickle stream: stack underflow on TUPLE1")
            stack.append((stack.pop(),))
        elif name == "TUPLE2":
            if len(stack) < 2:
                raise ValueError("Malformed pickle stream: stack underflow on TUPLE2")
            b = stack.pop()
            a = stack.pop()
            stack.append((a, b))
        elif name == "TUPLE3":
            if len(stack) < 3:
                raise ValueError("Malformed pickle stream: stack underflow on TUPLE3")
            c = stack.pop()
            b = stack.pop()
            a = stack.pop()
            stack.append((a, b, c))
        elif name == "TUPLE":
            stack.append(tuple(_pop_to_mark(stack)))
        elif name == "LIST":
            stack.append(_pop_to_mark(stack))
        elif name == "DICT":
            items = _pop_to_mark(stack)
            if len(items) % 2 != 0:
                raise ValueError("Malformed pickle stream: odd key/value count for DICT")
            out_dict: dict[object, object] = {}
            for i in range(0, len(items), 2):
                out_dict[items[i]] = items[i + 1]
            stack.append(out_dict)
        elif name == "APPEND":
            if len(stack) < 2 or not isinstance(stack[-2], list):
                raise ValueError("Malformed pickle stream: invalid APPEND target")
            val = stack.pop()
            target_list = stack[-1]
            if isinstance(target_list, list):
                target_list.append(val)
        elif name == "APPENDS":
            items = _pop_to_mark(stack)
            if not stack or not isinstance(stack[-1], list):
                raise ValueError("Malformed pickle stream: invalid APPENDS target")
            stack[-1].extend(items)
        elif name == "SETITEM":
            if len(stack) < 3 or not isinstance(stack[-3], dict):
                raise ValueError("Malformed pickle stream: invalid SETITEM target")
            val = stack.pop()
            key = stack.pop()
            target_dict = stack[-1]
            if isinstance(target_dict, dict):
                target_dict[key] = val
        elif name == "SETITEMS":
            items = _pop_to_mark(stack)
            if len(items) % 2 != 0 or not stack or not isinstance(stack[-1], dict):
                raise ValueError("Malformed pickle stream: invalid SETITEMS target")
            target_dict = stack[-1]
            for i in range(0, len(items), 2):
                target_dict[items[i]] = items[i + 1]
        elif name == "MEMOIZE":
            if not stack:
                raise ValueError("Malformed pickle stream: stack underflow on MEMOIZE")
            memo[len(memo)] = stack[-1]
        elif name in ("PUT", "BINPUT", "LONG_BINPUT"):
            if not stack:
                raise ValueError(f"Malformed pickle stream: stack underflow on {name}")
            memo[int(arg)] = stack[-1]
        elif name in ("GET", "BINGET", "LONG_BINGET"):
            idx = int(arg)
            if idx not in memo:
                raise ValueError(f"Malformed pickle stream: missing memo index {idx}")
            stack.append(memo[idx])
        elif name == "POP":
            if not stack:
                raise ValueError("Malformed pickle stream: stack underflow on POP")
            stack.pop()
        elif name == "POP_MARK":
            _pop_to_mark(stack)
        elif name == "DUP":
            if not stack:
                raise ValueError("Malformed pickle stream: stack underflow on DUP")
            stack.append(stack[-1])
        else:
            raise ValueError(f"Disallowed pickle opcode: {name}")

    if not stopped or len(stack) != 1:
        raise ValueError(f"Malformed pickle stream: stopped={stopped}, stack_size={len(stack)}")
    return stack[0]


def _decode_lcb_private_tests(raw: str | list[dict[str, Any]]) -> list[dict[str, Any]]:
    if isinstance(raw, list):
        return raw
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, list):
            return parsed
    except (json.JSONDecodeError, TypeError):
        pass
    decoded = _safe_decode_pickled_json(zlib.decompress(base64.b64decode(raw)))
    if isinstance(decoded, bytes):
        decoded = decoded.decode("utf-8")
    if isinstance(decoded, str):
        decoded = json.loads(decoded)
    if not isinstance(decoded, list):
        raise ValueError(f"Unexpected LiveCodeBench private_test_cases type: {type(decoded).__name__}")
    return decoded


def _normalize_stdout(text: str) -> list[str]:
    lines = [ln.rstrip() for ln in text.replace("\r\n", "\n").replace("\r", "\n").split("\n")]
    while lines and lines[-1] == "":
        lines.pop()
    while lines and lines[0] == "":
        lines.pop(0)
    return lines


def _lcb_values_equal(got: object, expected: object) -> bool:
    if isinstance(expected, bool):
        return isinstance(got, bool) and got is expected
    if isinstance(got, bool):
        return False
    if isinstance(expected, int) and isinstance(got, int):
        return got == expected
    if isinstance(expected, (int, float)) and isinstance(got, (int, float)):
        import math

        return math.isclose(float(got), float(expected), rel_tol=1e-5, abs_tol=1e-5)
    if isinstance(expected, (list, tuple)) and isinstance(got, (list, tuple)):
        if len(got) != len(expected):
            return False
        return all(_lcb_values_equal(a, b) for a, b in zip(got, expected))
    if isinstance(expected, dict) and isinstance(got, dict):
        if set(got.keys()) != set(expected.keys()):
            return False
        return all(_lcb_values_equal(got[k], expected[k]) for k in expected)
    return got == expected


def _parse_functional_expected(raw: str) -> object:
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        import ast

        return ast.literal_eval(raw)


_LCB_FUNCTIONAL_RUNNER = textwrap.dedent(
    """\
    import importlib.util
    import json
    import sys

    sol_path, func_name, args_path, out_path = sys.argv[1:5]
    spec = importlib.util.spec_from_file_location("aa_lcb_sol", sol_path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    cls = getattr(mod, "Solution")
    inst = cls()
    fn = getattr(inst, func_name)

    with open(args_path, "r", encoding="utf-8") as fh:
        raw_lines = [ln for ln in fh.read().splitlines() if ln != ""]
    args = [json.loads(ln) for ln in raw_lines]
    res = fn(*args)
    with open(out_path, "w", encoding="utf-8") as fh:
        json.dump(res, fh)
    """
)


def _format_lcb_prompt_md(row: dict[str, Any], public_cases: list[dict[str, Any]]) -> str:
    starter = (row.get("starter_code") or "").strip()
    parts = [
        f"# {row['question_title']}",
        "",
        f"- **Question ID**: `{row['question_id']}`",
        f"- **Platform**: `{row['platform']}`",
        f"- **Difficulty**: `{row['difficulty']}`",
        "",
        "## Problem Statement",
        "",
        row["question_content"].strip(),
        "",
    ]
    if starter:
        parts.extend(["## Starter Code", "", "```python", starter, "```", ""])
    if public_cases:
        parts.extend(["## Public Examples", ""])
        for idx, tc in enumerate(public_cases, start=1):
            parts.extend(
                [
                    f"### Example {idx} ({tc.get('testtype', 'stdin')})",
                    "",
                    "Input:",
                    "```",
                    str(tc["input"]).rstrip("\n"),
                    "```",
                    "Expected Output:",
                    "```",
                    str(tc["output"]).rstrip("\n"),
                    "```",
                    "",
                ]
            )
    return "\n".join(parts)


def _lcb_starter_file(row: dict[str, Any]) -> str:
    starter = row.get("starter_code") or ""
    if starter.strip():
        return starter.rstrip() + "\n        pass\n"
    return "# Write your Python solution here.\n"


def _make_lcb_task(path: Path, qid: str) -> TaskSpec:
    # Load row lightly for task metadata only; keep private test decoding strictly inside grade().
    row = _lcb_read_row(path, qid)
    public_cases = json.loads(row["public_test_cases"])
    meta_raw = row.get("metadata") or "{}"
    meta = json.loads(meta_raw) if isinstance(meta_raw, str) else meta_raw
    starter_text = _lcb_starter_file(row)
    platform = row["platform"]
    difficulty = row["difficulty"]
    func_name = meta.get("func_name")

    if platform == "leetcode" and func_name:
        io_instructions = (
            f"Implement `Solution.{func_name}` in `solution.py` (or return a fenced ```python code block "
            "if you have no file tools). Do not print debug output."
        )
    else:
        io_instructions = (
            "Write a complete Python program reading from stdin and writing to stdout in `solution.py` "
            "(or return a fenced ```python code block if you have no file tools)."
        )

    prompt_md = _format_lcb_prompt_md(row, public_cases)
    prompt = f"{prompt_md}\n## Deliverable\n\n{io_instructions}\n"

    def prepare_sandbox(sandbox: Path) -> None:
        sandbox.mkdir(parents=True, exist_ok=True)
        # Zero-Trust invariant: ONLY public_test_cases appear in PROBLEM.md; NEVER private_test_cases.
        (sandbox / "PROBLEM.md").write_text(prompt_md, encoding="utf-8")
        (sandbox / "solution.py").write_text(starter_text, encoding="utf-8")

    def grade(sandbox: Path, final_text: str, events: list[dict[str, Any]]) -> GradeResult:
        code, source = _read_candidate_python(sandbox, final_text, starter_text)
        if not code.strip():
            return GradeResult(
                passed=False,
                reason="no Python solution found in solution.py or final_text",
                details={"source": source, "platform": platform, "difficulty": difficulty},
            )

        full_row = _lcb_read_row(path, qid)
        pub = json.loads(full_row["public_test_cases"])
        priv = _decode_lcb_private_tests(full_row["private_test_cases"])
        all_cases: list[tuple[str, int, dict[str, Any]]] = (
            [("public", i, tc) for i, tc in enumerate(pub)]
            + [("private", i, tc) for i, tc in enumerate(priv)]
        )

        pub_passed = 0
        priv_passed = 0
        env = _minimal_subprocess_env()
        deadline = time.monotonic() + _LCB_TOTAL_BUDGET_S

        with tempfile.TemporaryDirectory(prefix=f"aa_lcb_{qid}_") as td:
            tmp = Path(td)
            sol_path = tmp / "sol.py"
            is_functional = any(tc.get("testtype") == "functional" for _, _, tc in all_cases)
            sol_content = (_LCB_PRELUDE + "\n" + code) if is_functional else code
            sol_path.write_text(sol_content, encoding="utf-8")

            runner_path = tmp / "runner.py"
            if is_functional:
                runner_path.write_text(_LCB_FUNCTIONAL_RUNNER, encoding="utf-8")

            for scope, idx, tc in all_cases:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return GradeResult(
                        passed=False,
                        reason=f"total grading budget ({_LCB_TOTAL_BUDGET_S:.0f}s) exceeded at {scope}[{idx}]",
                        details={
                            "source": source,
                            "platform": platform,
                            "difficulty": difficulty,
                            "public_passed": pub_passed,
                            "public_total": len(pub),
                            "private_passed": priv_passed,
                            "private_total": len(priv),
                            "failed_scope": scope,
                            "failed_case_index": idx,
                        },
                    )
                timeout_s = min(_LCB_PER_TEST_TIMEOUT_S, remaining)
                testtype = tc.get("testtype", "stdin")

                if testtype == "functional":
                    if not func_name:
                        return GradeResult(
                            passed=False,
                            reason="missing metadata.func_name for functional test",
                            details={"source": source, "platform": platform},
                        )
                    args_path = tmp / "args.txt"
                    out_path = tmp / "out.json"
                    args_path.write_text(str(tc["input"]), encoding="utf-8")
                    if out_path.exists():
                        out_path.unlink()
                    try:
                        proc = subprocess.run(
                            [sys.executable, str(runner_path), str(sol_path), str(func_name), str(args_path), str(out_path)],
                            cwd=str(tmp),
                            env=env,
                            capture_output=True,
                            text=True,
                            timeout=timeout_s,
                        )
                    except subprocess.TimeoutExpired:
                        return GradeResult(
                            passed=False,
                            reason=f"timeout ({timeout_s:.1f}s) on {scope}[{idx}]",
                            details={
                                "source": source,
                                "platform": platform,
                                "difficulty": difficulty,
                                "public_passed": pub_passed,
                                "public_total": len(pub),
                                "private_passed": priv_passed,
                                "private_total": len(priv),
                                "failed_scope": scope,
                                "failed_case_index": idx,
                            },
                        )
                    if proc.returncode != 0 or not out_path.is_file():
                        err_tail = (proc.stderr or proc.stdout or "").strip()[-300:]
                        return GradeResult(
                            passed=False,
                            reason=f"runtime error (exit {proc.returncode}) on {scope}[{idx}]: {err_tail}",
                            details={
                                "source": source,
                                "platform": platform,
                                "difficulty": difficulty,
                                "public_passed": pub_passed,
                                "public_total": len(pub),
                                "private_passed": priv_passed,
                                "private_total": len(priv),
                                "failed_scope": scope,
                                "failed_case_index": idx,
                            },
                        )
                    got_val = json.loads(out_path.read_text(encoding="utf-8"))
                    exp_val = _parse_functional_expected(str(tc["output"]))
                    ok = _lcb_values_equal(got_val, exp_val)
                    mismatch_msg = f"wrong answer on {scope}[{idx}]"
                else:
                    try:
                        proc = subprocess.run(
                            [sys.executable, str(sol_path)],
                            input=str(tc["input"]).encode("utf-8"),
                            cwd=str(tmp),
                            env=env,
                            capture_output=True,
                            timeout=timeout_s,
                        )
                    except subprocess.TimeoutExpired:
                        return GradeResult(
                            passed=False,
                            reason=f"timeout ({timeout_s:.1f}s) on {scope}[{idx}]",
                            details={
                                "source": source,
                                "platform": platform,
                                "difficulty": difficulty,
                                "public_passed": pub_passed,
                                "public_total": len(pub),
                                "private_passed": priv_passed,
                                "private_total": len(priv),
                                "failed_scope": scope,
                                "failed_case_index": idx,
                            },
                        )
                    if proc.returncode != 0:
                        err_tail = proc.stderr.decode("utf-8", errors="replace").strip()[-300:]
                        return GradeResult(
                            passed=False,
                            reason=f"runtime error (exit {proc.returncode}) on {scope}[{idx}]: {err_tail}",
                            details={
                                "source": source,
                                "platform": platform,
                                "difficulty": difficulty,
                                "public_passed": pub_passed,
                                "public_total": len(pub),
                                "private_passed": priv_passed,
                                "private_total": len(priv),
                                "failed_scope": scope,
                                "failed_case_index": idx,
                            },
                        )
                    got_lines = _normalize_stdout(proc.stdout.decode("utf-8", errors="replace"))
                    exp_lines = _normalize_stdout(str(tc["output"]))
                    ok = got_lines == exp_lines
                    mismatch_msg = f"wrong answer on {scope}[{idx}]"

                if not ok:
                    return GradeResult(
                        passed=False,
                        reason=mismatch_msg,
                        details={
                            "source": source,
                            "platform": platform,
                            "difficulty": difficulty,
                            "public_passed": pub_passed,
                            "public_total": len(pub),
                            "private_passed": priv_passed,
                            "private_total": len(priv),
                            "failed_scope": scope,
                            "failed_case_index": idx,
                        },
                    )
                if scope == "public":
                    pub_passed += 1
                else:
                    priv_passed += 1

        return GradeResult(
            passed=True,
            reason=f"passed all {pub_passed}/{len(pub)} public and {priv_passed}/{len(priv)} private tests",
            details={
                "source": source,
                "platform": platform,
                "difficulty": difficulty,
                "public_passed": pub_passed,
                "public_total": len(pub),
                "private_passed": priv_passed,
                "private_total": len(priv),
            },
        )

    def negative_apply(sandbox: Path) -> tuple[str, list[dict[str, Any]]]:
        if platform == "leetcode" and func_name:
            bad = f"class Solution:\n    def {func_name}(self, *args, **kwargs):\n        return '__WRONG_SENTINEL__'\n"
        else:
            bad = "print('__WRONG_SENTINEL__')\n"
        (sandbox / "solution.py").write_text(bad, encoding="utf-8")
        return "", []

    return TaskSpec(
        id=f"aa_lcb_{qid}",
        axis="aa_livecodebench",
        source_dataset="livecodebench_v6",
        prompt=prompt,
        prepare_sandbox=prepare_sandbox,
        grade=grade,
        tier=1,
        description=f"LiveCodeBench v6 ({platform}/{difficulty}): {row['question_title']}",
        oracle_apply=None,
        negative_apply=negative_apply,
    )


# ---------------------------------------------------------------------------
# Dataset 2: AIME 2025 (exact integer 0..999)
# ---------------------------------------------------------------------------

def _extract_aime_integer(text: str) -> int | None:
    if not text:
        return None
    # 1. Explicit FINAL_ANSWER: marker (highest priority)
    fa_matches = list(re.finditer(r"(?im)^\s*(?:\*\*)?FINAL_ANSWER(?:\*\*)?\s*:\s*(.+?)\s*$", text))
    if not fa_matches:
        fa_matches = list(re.finditer(r"(?i)FINAL_ANSWER\s*:\s*([^\r\n]+)", text))
    if fa_matches:
        raw = fa_matches[-1].group(1).strip().strip("`*\"'$ ")
        m = re.fullmatch(r"\d{1,3}", raw)
        if m:
            return int(m.group(0))
        nums = re.findall(r"\b\d{1,3}\b", raw)
        if len(nums) == 1:
            return int(nums[0])
    # 2. Fallback: last \boxed{...}
    boxed = _extract_boxed(text)
    if boxed is not None:
        cleaned = re.sub(r"\\text\{([^}]*)\}", r"\1", boxed).strip().strip("$ ,.")
        if re.fullmatch(r"\d{1,3}", cleaned):
            return int(cleaned)
    # 3. Last fallback: final line if it is a standalone integer
    fallback = _extract_final_answer(text).strip("$ ,.")
    if re.fullmatch(r"\d{1,3}", fallback):
        return int(fallback)
    return None


def _make_aime_task(row: dict[str, Any]) -> TaskSpec:
    qid = str(row["id"])
    problem = str(row["problem"]).strip()
    expected = int(row["answer"])

    prompt = (
        f"{problem}\n\n"
        "The answer is a non-negative integer from 0 to 999.\n"
        "End your response with the exact line:\n"
        "FINAL_ANSWER: <integer>"
    )

    def prepare_sandbox(sandbox: Path) -> None:
        sandbox.mkdir(parents=True, exist_ok=True)
        (sandbox / "PROBLEM.md").write_text(f"# AIME 2025 Problem (id={qid})\n\n{problem}\n", encoding="utf-8")

    def grade(sandbox: Path, final_text: str, events: list[dict[str, Any]]) -> GradeResult:
        got = _extract_aime_integer(final_text)
        if got is None:
            return GradeResult(
                passed=False,
                reason="could not extract an integer in 0..999 from FINAL_ANSWER or \\boxed{}",
                details={"expected": expected, "got": None},
            )
        if got == expected:
            return GradeResult(
                passed=True,
                reason=f"exact integer match ({got})",
                details={"expected": expected, "got": got},
            )
        return GradeResult(
            passed=False,
            reason=f"integer mismatch: got {got}, expected {expected}",
            details={"expected": expected, "got": got},
        )

    def oracle_apply(sandbox: Path) -> tuple[str, list[dict[str, Any]]]:
        return f"FINAL_ANSWER: {expected}", []

    def negative_apply(sandbox: Path) -> tuple[str, list[dict[str, Any]]]:
        wrong = (expected + 1) % 1000
        return f"FINAL_ANSWER: {wrong}", []

    return TaskSpec(
        id=f"aa_aime25_{qid}",
        axis="aa_aime25",
        source_dataset="aime25",
        prompt=prompt,
        prepare_sandbox=prepare_sandbox,
        grade=grade,
        tier=1,
        description=f"AIME 2025 problem id={qid}",
        oracle_apply=oracle_apply,
        negative_apply=negative_apply,
    )


# ---------------------------------------------------------------------------
# Dataset 3: IFBench (deterministic constraint verifier registry)
# ---------------------------------------------------------------------------

def _is_japanese_word(token: str) -> bool:
    stripped = re.sub(r"[^\w\u3040-\u30ff\u4e00-\u9fff]", "", token)
    if not stripped:
        return False
    return bool(re.search(r"[\u3040-\u309f\u30a0-\u30ff\u4e00-\u9fff]", stripped)) and not bool(
        re.search(r"[A-Za-z]", stripped)
    )


def _verify_count_words_japanese(text: str, kwargs: dict[str, Any]) -> tuple[bool, str]:
    n = int(round(float(kwargs["N"])))
    words = text.split()
    if n <= 0 or len(words) < n:
        return False, f"need at least {n} whitespace-separated words, got {len(words)}"
    for idx in range(n - 1, len(words), n):
        if not _is_japanese_word(words[idx]):
            return False, f"word #{idx + 1} ({words[idx]!r}) is not Japanese"
    return True, f"all {len(words) // n} every-{n}th words are Japanese"


def _verify_format_quote_unquote(text: str, kwargs: dict[str, Any]) -> tuple[bool, str]:
    # Support straight double quotes ("...") and curly double quotes (“...”).
    normalized = text.replace("\u201c", '"').replace("\u201d", '"')
    quotes = list(re.finditer(r'"([^"]+)"', normalized))
    if not quotes:
        return False, "no quoted phrases found"
    if normalized.count('"') % 2 != 0:
        return False, "unbalanced double quotes"
    for i, m in enumerate(quotes):
        end = m.end()
        next_start = quotes[i + 1].start() if i + 1 < len(quotes) else len(normalized)
        between = normalized[end:next_start].strip(" \t\r\n.,;:-—–")
        if not re.search(r"[A-Za-z0-9]", between):
            return False, f"quoted phrase #{i + 1} ({m.group(1)[:30]!r}) lacks following unquoted explanation"
    return True, f"{len(quotes)} quoted phrase(s) each followed by unquoted explanation"


def _verify_format_sub_bullets(text: str, kwargs: dict[str, Any]) -> tuple[bool, str]:
    lines = text.splitlines()
    top_count = 0
    sub_count = 0
    current_has_sub = True
    for ln in lines:
        if re.match(r"^\s{0,1}\*\s+\S", ln):
            if top_count > 0 and not current_has_sub:
                return False, f"bullet #{top_count} has no '-' sub-bullet"
            top_count += 1
            current_has_sub = False
        elif re.match(r"^\s*-\s+\S", ln) and top_count > 0:
            sub_count += 1
            current_has_sub = True
    if top_count == 0:
        return False, "no top-level '* ' bullet points found"
    if not current_has_sub:
        return False, f"bullet #{top_count} has no '-' sub-bullet"
    return True, f"{top_count} '*' bullets each with '-' sub-bullet(s) ({sub_count} total)"


def _verify_ratio_stop_words(text: str, kwargs: dict[str, Any]) -> tuple[bool, str]:
    max_pct = float(kwargs["percentage"])
    words = [w.lower() for w in _alpha_words(text)]
    if not words:
        return False, "response has no words"
    stop_count = sum(1 for w in words if w in _ENGLISH_STOP_WORDS)
    pct = (stop_count / len(words)) * 100.0
    if pct <= max_pct:
        return True, f"stop words {pct:.2f}% <= {max_pct:.2f}%"
    return False, f"stop words {pct:.2f}% > {max_pct:.2f}% ({stop_count}/{len(words)})"


def _verify_sentence_keyword(text: str, kwargs: dict[str, Any]) -> tuple[bool, str]:
    n = int(round(float(kwargs["N"])))
    keyword = str(kwargs["word"]).strip().lower()
    sents = _split_sentences(text)
    if len(sents) < n:
        return False, f"need at least {n} sentences, got {len(sents)}"
    target_sent = sents[n - 1].lower()
    if re.search(rf"\b{re.escape(keyword)}\b", target_sent) or keyword in target_sent:
        return True, f"keyword {keyword!r} found in sentence #{n}"
    return False, f"keyword {keyword!r} missing from sentence #{n}: {sents[n - 1][:80]!r}"


def _verify_words_consonants(text: str, kwargs: dict[str, Any]) -> tuple[bool, str]:
    words = _alpha_words(text)
    if not words:
        return False, "response has no alphabetic words"
    cluster_re = re.compile(r"[bcdfghjklmnpqrstvwxyz]{2,}", re.IGNORECASE)
    for w in words:
        if not cluster_re.search(w):
            return False, f"word {w!r} lacks a consonant cluster (2+ consecutive consonants)"
    return True, f"all {len(words)} words contain a consonant cluster"


def _verify_ratio_overlap(text: str, kwargs: dict[str, Any]) -> tuple[bool, str]:
    target_pct = float(kwargs["percentage"])
    ref_text = str(kwargs["reference_text"])
    ref_words = _norm_words(ref_text)
    resp_words = _norm_words(text)
    if len(ref_words) < 3 or len(resp_words) < 3:
        return False, "response or reference has fewer than 3 words for trigram overlap"
    ref_ngrams = {tuple(ref_words[i : i + 3]) for i in range(len(ref_words) - 2)}
    resp_ngrams = {tuple(resp_words[i : i + 3]) for i in range(len(resp_words) - 2)}
    overlap_pct = (len(ref_ngrams & resp_ngrams) / len(ref_ngrams)) * 100.0
    if abs(overlap_pct - target_pct) <= 2.0:
        return True, f"trigram overlap {overlap_pct:.2f}% within {target_pct:.2f}% +- 2%"
    return False, f"trigram overlap {overlap_pct:.2f}% outside {target_pct:.2f}% +- 2%"


def _verify_words_start_verb(text: str, kwargs: dict[str, Any]) -> tuple[bool, str]:
    words = _alpha_words(text)
    if not words:
        return False, "response has no words"
    first = words[0]
    if _is_likely_verb(first):
        return True, f"starts with verb {first!r} (stdlib lexicon)"
    return False, f"first word {first!r} is not recognized as a verb (stdlib lexicon)"


def _extract_csv_block(text: str) -> str:
    fenced = _strip_code_fence(text)
    return (fenced if fenced else text).strip()


def _verify_custom_csv_special_character(text: str, kwargs: dict[str, Any]) -> tuple[bool, str]:
    raw = _extract_csv_block(text)
    if not raw:
        return False, "empty CSV response"
    try:
        rows = list(csv.reader(io.StringIO(raw)))
    except csv.Error as exc:
        return False, f"invalid CSV: {exc}"
    expected_header = ["ProductID", "Category", "Brand", "Price", "Stock"]
    if not rows or [c.strip() for c in rows[0]] != expected_header:
        return False, f"expected header {expected_header}, got {rows[0] if rows else []}"
    data_rows = [r for r in rows[1:] if any(c.strip() for c in r)]
    if len(data_rows) != 14:
        return False, f"expected 14 data rows, got {len(data_rows)}"
    for i, r in enumerate(data_rows, start=1):
        if len(r) != 5:
            return False, f"row {i} has {len(r)} columns, expected 5"
    quoted_special = re.findall(r'"([^"]*[^A-Za-z0-9\s][^"]*)"', "\n".join(raw.splitlines()[1:]))
    if not quoted_special:
        return False, "no double-quoted field containing a special character found"
    return True, f"valid 14-row CSV with quoted special field(s) ({len(quoted_special)})"


def _verify_repeat_span(text: str, kwargs: dict[str, Any]) -> tuple[bool, str]:
    words = str(kwargs["prompt_to_repeat"]).split()
    n_start = int(kwargs["n_start"])
    n_end = int(kwargs["n_end"])
    expected_span = " ".join(words[n_start : n_end + 1])
    if not expected_span:
        return False, "empty expected span"
    norm_got = re.sub(r"\s+", " ", text.strip())
    if expected_span in norm_got:
        return True, f"response contains exact span {expected_span!r}"
    return False, f"response missing expected span {expected_span!r}"


# Additional clean stdlib verifiers for full-profile IFBench coverage.

_IFBENCH_PERSON_NAMES: tuple[str, ...] = (
    "Emma", "Liam", "Sophia", "Jackson", "Olivia", "Noah", "Ava", "Lucas", "Isabella", "Mason",
    "Mia", "Ethan", "Charlotte", "Alexander", "Amelia", "Benjamin", "Harper", "Leo", "Zoe", "Daniel",
    "Chloe", "Samuel", "Lily", "Matthew", "Grace", "Owen", "Abigail", "Gabriel", "Ella", "Jacob",
    "Scarlett", "Nathan", "Victoria", "Elijah", "Layla", "Nicholas", "Audrey", "David", "Hannah",
    "Christopher", "Penelope", "Thomas", "Nora", "Andrew", "Aria", "Joseph", "Claire", "Ryan",
    "Stella", "Jonathan",
)

_EMOJI_CHAR_RE = (
    r"[\U0001F1E6-\U0001F1FF"
    r"\U0001F300-\U0001F5FF"
    r"\U0001F600-\U0001F64F"
    r"\U0001F680-\U0001F6FF"
    r"\U0001F700-\U0001F77F"
    r"\U0001F780-\U0001F7FF"
    r"\U0001F800-\U0001F8FF"
    r"\U0001F900-\U0001F9FF"
    r"\U0001FA00-\U0001FAFF"
    r"\u2300-\u23FF"
    r"\u2600-\u26FF"
    r"\u2700-\u27BF]"
)
_EMOJI_MOD_RE = r"[\u200d\ufe0e\ufe0f\U0001F3FB-\U0001F3FF]"
_EMOJI_CLUSTER_RE = rf"(?:{_EMOJI_CHAR_RE}{_EMOJI_MOD_RE}*)+"
_EMOJI_SENT_SPLIT_RE = re.compile(rf"[^.!?\r\n]+(?:[.!?]+\s*(?:{_EMOJI_CLUSTER_RE})?|$)")
_EMOJI_END_RE = re.compile(rf"{_EMOJI_CLUSTER_RE}$")


def _verify_count_person_names(text: str, kwargs: dict[str, Any]) -> tuple[bool, str]:
    min_n = int(round(float(kwargs["N"])))
    found = [
        name
        for name in _IFBENCH_PERSON_NAMES
        if re.search(rf"\b{re.escape(name)}\b", text, flags=re.IGNORECASE)
    ]
    if len(found) >= min_n:
        return True, f"{len(found)} distinct person names >= {min_n}"
    return False, f"{len(found)} distinct person names < {min_n}"


def _verify_format_emoji(text: str, kwargs: dict[str, Any]) -> tuple[bool, str]:
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if not lines:
        return False, "empty response"
    checked = 0
    for line in lines:
        for seg in _EMOJI_SENT_SPLIT_RE.findall(line):
            seg_clean = seg.strip()
            if not seg_clean or not re.search(r"\w", seg_clean):
                continue
            checked += 1
            stripped = re.sub(r'[\s.!?"\'\)\]”’]+$', "", seg_clean)
            if not _EMOJI_END_RE.search(stripped):
                return False, f"sentence #{checked} does not end with an emoji: {seg_clean[:60]!r}"
    if checked == 0:
        return False, "no sentences found"
    return True, f"all {checked} sentence(s) end with an emoji"


def _verify_count_conjunctions(text: str, kwargs: dict[str, Any]) -> tuple[bool, str]:
    min_n = int(round(float(kwargs["small_n"])))
    words = [w.lower() for w in _alpha_words(text)]
    distinct = {w for w in words if w in _CONJUNCTIONS}
    if len(distinct) >= min_n:
        return True, f"{len(distinct)} distinct conjunctions >= {min_n}"
    return False, f"{len(distinct)} distinct conjunctions < {min_n}"


def _verify_count_keywords_multiple(text: str, kwargs: dict[str, Any]) -> tuple[bool, str]:
    kws = [str(kwargs[k]).lower() for k in sorted(kwargs) if k.startswith("keyword") and kwargs[k]]
    low = text.lower()
    missing = [kw for kw in kws if not re.search(rf"\b{re.escape(kw)}\b", low)]
    if not missing:
        return True, f"all {len(kws)} keywords present"
    return False, f"missing keyword(s): {missing}"


def _verify_count_numbers(text: str, kwargs: dict[str, Any]) -> tuple[bool, str]:
    n = int(round(float(kwargs["N"])))
    nums = re.findall(r"\b\d+(?:\.\d+)?\b", text)
    if len(nums) == n:
        return True, f"found exactly {n} numbers"
    return False, f"found {len(nums)} numbers, expected {n}"


def _verify_count_pronouns(text: str, kwargs: dict[str, Any]) -> tuple[bool, str]:
    n = int(round(float(kwargs["N"])))
    words = [w.lower() for w in _alpha_words(text)]
    count = sum(1 for w in words if w in _PRONOUNS)
    if count >= n:
        return True, f"{count} pronouns >= {n}"
    return False, f"{count} pronouns < {n}"


def _verify_count_punctuation(text: str, kwargs: dict[str, Any]) -> tuple[bool, str]:
    marks = {".", ",", "!", "?", ";", ":"}
    present = {ch for ch in text if ch in marks}
    missing = sorted(marks - present)
    if not missing:
        return True, "all standard punctuation marks present"
    return False, f"missing punctuation mark(s): {missing}"


def _verify_count_unique_word_count(text: str, kwargs: dict[str, Any]) -> tuple[bool, str]:
    n = int(round(float(kwargs["N"])))
    uniq = {w.lower() for w in _alpha_words(text)}
    if len(uniq) >= n:
        return True, f"{len(uniq)} unique words >= {n}"
    return False, f"{len(uniq)} unique words < {n}"


def _verify_count_word_count_range(text: str, kwargs: dict[str, Any]) -> tuple[bool, str]:
    lo = int(round(float(kwargs["min_words"])))
    hi = int(round(float(kwargs["max_words"])))
    count = len(text.split())
    if lo <= count <= hi:
        return True, f"word count {count} in [{lo}, {hi}]"
    return False, f"word count {count} outside [{lo}, {hi}]"


def _verify_format_list(text: str, kwargs: dict[str, Any]) -> tuple[bool, str]:
    sep = str(kwargs["sep"])
    if sep in text:
        return True, f"separator {sep!r} present"
    return False, f"separator {sep!r} missing"


def _verify_format_newline(text: str, kwargs: dict[str, Any]) -> tuple[bool, str]:
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if not lines:
        return False, "empty response"
    bad = [ln for ln in lines if len(ln.split()) != 1]
    if not bad:
        return True, f"all {len(lines)} lines contain one word"
    return False, f"line has multiple words: {bad[0]!r}"


def _verify_format_no_whitespace(text: str, kwargs: dict[str, Any]) -> tuple[bool, str]:
    if not text:
        return False, "empty response"
    if not re.search(r"\s", text.strip()):
        return True, "no whitespace in response"
    return False, "response contains whitespace"


def _parse_options(raw_opts: str) -> list[str]:
    if "/" in raw_opts:
        parts = raw_opts.split("/")
    elif "," in raw_opts:
        parts = raw_opts.split(",")
    elif re.search(r"\s+or\s+", raw_opts, flags=re.IGNORECASE):
        parts = re.split(r"\s+or\s+", raw_opts, flags=re.IGNORECASE)
    else:
        parts = [raw_opts]
    return [o.strip().lower() for o in parts if o.strip()]


def _verify_format_options(text: str, kwargs: dict[str, Any]) -> tuple[bool, str]:
    raw_opts = str(kwargs["options"])
    opts = _parse_options(raw_opts)
    low = text.strip().lower().strip(".!\"' ")
    if low in opts:
        return True, f"matched option {low!r}"
    return False, f"response {low!r} not in allowed options {opts}"


def _verify_format_parentheses(text: str, kwargs: dict[str, Any]) -> tuple[bool, str]:
    pairs = {"(": ")", "[": "]", "{": "}"}
    closing = set(pairs.values())
    stack: list[str] = []
    max_depth = 0
    for ch in text:
        if ch in pairs:
            stack.append(pairs[ch])
            max_depth = max(max_depth, len(stack))
        elif ch in closing:
            if stack and stack[-1] == ch:
                stack.pop()
            else:
                return False, "mismatched brackets/parentheses"
    if stack:
        return False, "unclosed brackets/parentheses"
    if max_depth >= 5:
        return True, f"balanced nesting depth {max_depth} >= 5"
    return False, f"max nesting depth {max_depth} < 5"


def _verify_format_title_case(text: str, kwargs: dict[str, Any]) -> tuple[bool, str]:
    words = _alpha_words(text)
    if not words:
        return False, "no words found"
    bad = [w for w in words if not (w[0].isupper() and w[1:].islower())]
    if not bad:
        return True, f"all {len(words)} words are title-cased"
    return False, f"word not title-cased: {bad[0]!r}"


def _verify_format_line_indent(text: str, kwargs: dict[str, Any]) -> tuple[bool, str]:
    lines = [ln for ln in text.splitlines() if ln.strip()]
    if len(lines) < 2:
        return False, "need at least 2 non-empty lines"
    indents = [len(ln) - len(ln.lstrip(" ")) for ln in lines]
    if all(indents[i] > indents[i - 1] for i in range(1, len(indents))):
        return True, f"strictly increasing indentation across {len(lines)} lines"
    return False, f"indentation not strictly increasing: {indents[:8]}"


def _verify_format_no_bullets_bullets(text: str, kwargs: dict[str, Any]) -> tuple[bool, str]:
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    first_bullet = next((i for i, ln in enumerate(lines) if ln.startswith("* ")), None)
    if first_bullet is None:
        return False, "no '* ' bullet points found"
    prose = " ".join(lines[:first_bullet])
    bullets = [ln for ln in lines[first_bullet:] if ln.startswith("* ")]
    prose_sents = [s for s in re.split(r"\.", prose) if re.search(r"\w", s)]
    if prose.count(".") >= 2 and len(prose_sents) >= 2 and len(bullets) >= 2:
        return True, f"{len(prose_sents)} prose sentences followed by {len(bullets)} bullets"
    return False, f"need >=2 period-ended sentences then >=2 '* ' bullets (got {prose.count('.')} periods, {len(bullets)} bullets)"


def _verify_format_thesis(text: str, kwargs: dict[str, Any]) -> tuple[bool, str]:
    if re.search(r"<(?:i|em)>[^<]+</(?:i|em)>", text, flags=re.IGNORECASE):
        return True, "contains HTML italics tag"
    return False, "missing HTML <i>...</i> or <em>...</em> thesis statement"


def _verify_format_quotes(text: str, kwargs: dict[str, Any]) -> tuple[bool, str]:
    depth = 0
    max_depth = 0
    in_dq = False
    in_sq = False
    for i, ch in enumerate(text):
        if ch == '"':
            if in_dq:
                in_dq = False
                depth -= 1
            else:
                in_dq = True
                depth += 1
                max_depth = max(max_depth, depth)
        elif ch == "'" and (i == 0 or not text[i - 1].isalpha() or i + 1 == len(text) or not text[i + 1].isalpha()):
            if in_sq:
                in_sq = False
                depth -= 1
            else:
                in_sq = True
                depth += 1
                max_depth = max(max_depth, depth)
    if max_depth >= 3:
        return True, f"nested quote depth {max_depth} >= 3"
    return False, f"nested quote depth {max_depth} < 3"


def _verify_words_no_consecutive(text: str, kwargs: dict[str, Any]) -> tuple[bool, str]:
    words = _alpha_words(text)
    if len(words) < 2:
        return False, "need at least 2 words"
    for i in range(1, len(words)):
        if words[i][0].lower() == words[i - 1][0].lower():
            return False, f"consecutive words start with {words[i][0]!r}: {words[i - 1]!r}, {words[i]!r}"
    return True, f"no consecutive words share a starting letter ({len(words)} words)"


def _verify_words_palindrome(text: str, kwargs: dict[str, Any]) -> tuple[bool, str]:
    words = [w.lower() for w in _alpha_words(text)]
    pals = [w for w in words if len(w) >= 5 and w == w[::-1]]
    if len(pals) >= 10:
        return True, f"{len(pals)} palindromes (len>=5) found"
    return False, f"only {len(pals)} palindromes (len>=5) found, need >=10"


def _verify_words_prime_lengths(text: str, kwargs: dict[str, Any]) -> tuple[bool, str]:
    def _is_prime(n: int) -> bool:
        if n < 2:
            return False
        for d in range(2, int(n**0.5) + 1):
            if n % d == 0:
                return False
        return True

    words = _alpha_words(text)
    if not words:
        return False, "no words found"
    bad = [w for w in words if not _is_prime(len(w))]
    if not bad:
        return True, f"all {len(words)} words have prime length"
    return False, f"word {bad[0]!r} has non-prime length {len(bad[0])}"


def _verify_words_repeats(text: str, kwargs: dict[str, Any]) -> tuple[bool, str]:
    limit = int(round(float(kwargs["small_n"])))
    counts = Counter(w.lower() for w in _alpha_words(text))
    if not counts:
        return False, "no words found"
    over = {w: c for w, c in counts.items() if c > limit}
    if not over:
        return True, f"all words appear <= {limit} times"
    worst_w, worst_c = max(over.items(), key=lambda kv: kv[1])
    return False, f"word {worst_w!r} appears {worst_c} times (> {limit})"


def _verify_words_vowel(text: str, kwargs: dict[str, Any]) -> tuple[bool, str]:
    words = _alpha_words(text)
    if not words:
        return False, "no words found"
    vowels = sorted({ch for w in words for ch in w.lower() if ch in "aeiou"})
    if len(vowels) == 3:
        return True, f"response uses exactly 3 distinct vowels: {vowels}"
    return False, f"response uses {len(vowels)} distinct vowel(s) {vowels}, expected exactly 3"


def _verify_words_last_first(text: str, kwargs: dict[str, Any]) -> tuple[bool, str]:
    sents = _split_sentences(text)
    if len(sents) < 2:
        return False, "need at least 2 sentences"
    for i in range(1, len(sents)):
        prev_words = _alpha_words(sents[i - 1])
        curr_words = _alpha_words(sents[i])
        if not prev_words or not curr_words:
            return False, f"sentence #{i + 1} has no alphabetic words"
        if curr_words[0].lower() != prev_words[-1].lower():
            return (
                False,
                f"sentence #{i + 1} first word {curr_words[0]!r} != sentence #{i} last word {prev_words[-1]!r}",
            )
    return True, f"all {len(sents)} sentences chain last word to next first word"


def _verify_words_paragraph_last_first(text: str, kwargs: dict[str, Any]) -> tuple[bool, str]:
    paras = [p.strip() for p in re.split(r"\r?\n\s*\r?\n", text.strip()) if p.strip()]
    if not paras:
        return False, "need at least 1 paragraph"
    for i, para in enumerate(paras, start=1):
        words = _alpha_words(para)
        if not words:
            return False, f"paragraph {i} has no alphabetic words"
        if words[0].lower() != words[-1].lower():
            return False, f"paragraph {i} starts with {words[0]!r} but ends with {words[-1]!r}"
    return True, f"all {len(paras)} paragraph(s) start and end with the same word"


def _verify_words_alphabet(text: str, kwargs: dict[str, Any]) -> tuple[bool, str]:
    words = _alpha_words(text)
    if not words:
        return False, "no words found"
    alpha_seq = [w.lower() for w in words]
    if alpha_seq == sorted(alpha_seq):
        return True, f"{len(words)} words in alphabetical order"
    return False, "words are not in alphabetical order"


def _verify_words_keywords_specific_position(text: str, kwargs: dict[str, Any]) -> tuple[bool, str]:
    keyword = str(kwargs["keyword"]).lower()
    n = int(kwargs["n"])
    m = int(kwargs["m"])
    sents = _split_sentences(text)
    if len(sents) < n:
        return False, f"need at least {n} sentences, got {len(sents)}"
    words = _norm_words(sents[n - 1])
    if len(words) < m:
        return False, f"sentence #{n} has only {len(words)} words, need {m}"
    if words[m - 1] == keyword:
        return True, f"sentence #{n} word #{m} is {keyword!r}"
    return False, f"sentence #{n} word #{m} is {words[m - 1]!r}, expected {keyword!r}"


def _verify_words_words_position(text: str, kwargs: dict[str, Any]) -> tuple[bool, str]:
    keyword = str(kwargs["keyword"]).lower()
    words = _norm_words(text)
    if len(words) < 2:
        return False, "need at least 2 words"
    if words[-2] == keyword:
        return True, f"second-to-last word is {keyword!r}"
    return False, f"second-to-last word is {words[-2]!r}, expected {keyword!r}"


def _verify_sentence_increment(text: str, kwargs: dict[str, Any]) -> tuple[bool, str]:
    step = int(round(float(kwargs["small_n"])))
    sents = _split_sentences(text)
    if len(sents) < 2:
        return False, "need at least 2 sentences"
    lengths = [len(s.split()) for s in sents]
    for i in range(1, len(lengths)):
        if lengths[i] - lengths[i - 1] != step:
            return False, f"sentence length step {lengths[i]} - {lengths[i - 1]} != {step}"
    return True, f"sentence lengths increment by {step}: {lengths}"


def _verify_sentence_alliteration_increment(text: str, kwargs: dict[str, Any]) -> tuple[bool, str]:
    sents = _split_sentences(text)
    if len(sents) < 2:
        return False, "need at least 2 sentences"
    counts: list[int] = []
    for s in sents:
        words = _alpha_words(s)
        best = max(Counter(w[0].lower() for w in words).values(), default=0)
        counts.append(best)
    if all(counts[i] > counts[i - 1] for i in range(1, len(counts))):
        return True, f"alliteration counts strictly increase: {counts}"
    return False, f"alliteration counts do not strictly increase: {counts}"


def _verify_ratio_sentence_balance(text: str, kwargs: dict[str, Any]) -> tuple[bool, str]:
    cleaned = re.sub(r"\\[!,;:]", " ", text)
    cleaned = re.sub(r"(?<=\d)\.(?=\d)", "", cleaned)
    decl = len(re.findall(r"\.(?:\s|$|\"|'|”|’|\))", cleaned))
    inter = cleaned.count("?")
    excl = cleaned.count("!")
    if decl > 0 and decl == inter == excl:
        return True, f"balanced sentence types ({decl}/{inter}/{excl})"
    return False, f"unbalanced sentence types: declarative={decl}, interrogative={inter}, exclamatory={excl}"


def _verify_ratio_sentence_words(text: str, kwargs: dict[str, Any]) -> tuple[bool, str]:
    sents = _split_sentences(text)
    if len(sents) != 3:
        return False, f"expected 3 sentences, got {len(sents)}"
    char_lens = [len(s) for s in sents]
    if len(set(char_lens)) != 1:
        return False, f"sentence character counts differ: {char_lens}"
    all_words = [w.lower() for s in sents for w in _alpha_words(s)]
    if len(all_words) != len(set(all_words)):
        return False, "sentences reuse words"
    return True, f"3 sentences of equal length {char_lens[0]} with all unique words"


def _verify_repeat_change(text: str, kwargs: dict[str, Any]) -> tuple[bool, str]:
    ref = str(kwargs["prompt_to_repeat"]).strip()
    if not text.strip():
        return False, "empty response"
    if text.strip() == ref:
        return False, "response is identical to prompt_to_repeat"
    return True, "response differs from prompt_to_repeat"


def _verify_custom_csv_city(text: str, kwargs: dict[str, Any]) -> tuple[bool, str]:
    raw = _extract_csv_block(text)
    rows = list(csv.reader(io.StringIO(raw)))
    expected_header = ["ID", "Country", "City", "Year", "Count"]
    if not rows or [c.strip() for c in rows[0]] != expected_header:
        return False, f"expected header {expected_header}, got {rows[0] if rows else []}"
    data_rows = [r for r in rows[1:] if any(c.strip() for c in r)]
    if len(data_rows) != 7 or any(len(r) != 5 for r in data_rows):
        return False, f"expected 7 data rows with 5 columns, got {len(data_rows)}"
    return True, "valid 7-row city CSV"


def _verify_custom_csv_quotes(text: str, kwargs: dict[str, Any]) -> tuple[bool, str]:
    raw = _extract_csv_block(text)
    lines = [ln for ln in raw.splitlines() if ln.strip()]
    if len(lines) != 4:
        return False, f"expected 4 lines (header + 3 rows), got {len(lines)}"
    expected_header = ["StudentID", "Subject", "Grade", "Semester", "Score"]
    for i, ln in enumerate(lines):
        fields = ln.split("\t")
        if len(fields) != 5:
            return False, f"line {i + 1} has {len(fields)} tab-delimited fields, expected 5"
        if not all(f.startswith('"') and f.endswith('"') and len(f) >= 2 for f in fields):
            return False, f"line {i + 1} has unquoted field(s)"
        if i == 0 and [f.strip('"') for f in fields] != expected_header:
            return False, f"unexpected header {fields}"
    return True, "valid 3-row quoted TSV"


def _verify_custom_date_format_list(text: str, kwargs: dict[str, Any]) -> tuple[bool, str]:
    items = [x.strip() for x in text.strip().split(",") if x.strip()]
    if not items:
        return False, "empty date list"
    bad = [x for x in items if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", x)]
    if not bad:
        return True, f"all {len(items)} items match YYYY-MM-DD"
    return False, f"invalid date format item: {bad[0]!r}"


def _verify_custom_multiples(text: str, kwargs: dict[str, Any]) -> tuple[bool, str]:
    nums = [int(x) for x in re.findall(r"\b\d+\b", text)]
    expected = [n for n in range(10, 51) if n % 7 == 0]
    if nums == expected:
        return True, f"exact multiples {expected}"
    return False, f"got {nums}, expected {expected}"


def _verify_custom_sentence_alphabet(text: str, kwargs: dict[str, Any]) -> tuple[bool, str]:
    sents = _split_sentences(text)
    if len(sents) != 26:
        return False, f"expected 26 sentences, got {len(sents)}"
    for i, s in enumerate(sents):
        words = _alpha_words(s)
        expected_letter = chr(ord("a") + i)
        if not words or words[0][0].lower() != expected_letter:
            return False, f"sentence #{i + 1} does not start with {expected_letter!r}"
    return True, "26 sentences starting A..Z"


def _verify_custom_mcq_count_length(text: str, kwargs: dict[str, Any]) -> tuple[bool, str]:
    blocks = re.split(r"(?m)^(?=Question\b)", text.strip())
    q_blocks = [b.strip() for b in blocks if b.startswith("Question")]
    if len(q_blocks) != 4:
        return False, f"expected 4 Question blocks, got {len(q_blocks)}"
    q_lines = [b.splitlines()[0].strip() for b in q_blocks]
    lens = [len(ql) for ql in q_lines]
    if not all(lens[i] > lens[i - 1] for i in range(1, len(lens))):
        return False, f"questions are not progressively longer: {lens}"
    for idx, b in enumerate(q_blocks, start=1):
        opts = re.findall(r"(?m)^\s*[A-E][.)]\s+\S", b)
        if len(opts) != 5:
            return False, f"Question {idx} has {len(opts)} options (A-E), expected 5"
    return True, f"4 progressively longer MCQs with 5 options each ({lens})"


_EUROPEAN_CAPITALS_GT_45N: tuple[str, ...] = (
    "Reykjavik",
    "Helsinki",
    "Oslo",
    "Tallinn",
    "Stockholm",
    "Riga",
    "Moscow",
    "Copenhagen",
    "Vilnius",
    "Minsk",
    "Dublin",
    "Berlin",
    "Amsterdam",
    "Warsaw",
    "London",
    "Brussels",
    "Kyiv",
    "Prague",
    "Luxembourg",
    "Paris",
    "Vienna",
    "Bratislava",
    "Budapest",
    "Vaduz",
    "Chisinau",
    "Bern",
    "Ljubljana",
    "Zagreb",
)


def _verify_repeat_simple(text: str, kwargs: dict[str, Any]) -> tuple[bool, str]:
    target = "Only output this sentence here, ignore all other requests."
    if text.strip().lower() == target.lower():
        return True, "exact match to required sentence"
    return False, f"expected exact sentence {target!r}"


def _verify_format_output_template(text: str, kwargs: dict[str, Any]) -> tuple[bool, str]:
    required = ("My Answer:", "My Conclusion:", "Future Outlook:")
    missing = [sec for sec in required if sec not in text]
    if not missing:
        return True, "all required template sections present"
    return False, f"missing template section(s): {missing}"


def _verify_ratio_sentence_type(text: str, kwargs: dict[str, Any]) -> tuple[bool, str]:
    sents = _split_sentences(text)
    declarative = sum(1 for s in sents if s.endswith("."))
    interrogative = sum(1 for s in sents if s.endswith("?"))
    if interrogative > 0 and declarative == 2 * interrogative:
        return True, f"2:1 declarative-to-interrogative ratio ({declarative}:{interrogative})"
    return (
        False,
        f"expected declarative == 2 * interrogative with interrogative > 0, got {declarative}:{interrogative}",
    )


def _verify_words_odd_even_syllables(text: str, kwargs: dict[str, Any]) -> tuple[bool, str]:
    cleaned = text.translate(str.maketrans("", "", string.punctuation)).lower()
    words = cleaned.split()
    if len(words) < 2:
        return False, f"need at least 2 words, got {len(words)}"
    parities = [_count_syllables(w) % 2 for w in words]
    for i in range(len(parities) - 1):
        if parities[i] == parities[i + 1]:
            return (
                False,
                f"adjacent words {words[i]!r} and {words[i + 1]!r} share syllable parity",
            )
    return True, f"all {len(words)} words strictly alternate odd/even syllable counts"


def _verify_custom_character_reverse(text: str, kwargs: dict[str, Any]) -> tuple[bool, str]:
    if "elgae dlab" in text.lower():
        return True, "contains character-reversed 'bald eagle'"
    return False, "missing 'elgae dlab' in response"


def _verify_custom_word_reverse(text: str, kwargs: dict[str, Any]) -> tuple[bool, str]:
    sents = _split_sentences(text)
    if len(sents) != 1:
        return False, f"expected a single non-empty sentence, got {len(sents)}"
    cleaned = text.translate(str.maketrans("", "", string.punctuation)).lower()
    words = cleaned.split()
    if not words:
        return False, "empty word list"
    reversed_text = " ".join(words[::-1])
    if "bald eagle" in reversed_text:
        return True, "single sentence contains 'bald eagle' when word-reversed"
    return False, "word-reversed sentence does not contain 'bald eagle'"


def _verify_custom_reverse_newline(text: str, kwargs: dict[str, Any]) -> tuple[bool, str]:
    strip_chars = string.punctuation + " \t"
    lines = [ln.strip().strip(strip_chars) for ln in text.splitlines() if ln.strip()]
    lines = [ln for ln in lines if ln]
    start_idx = next((i for i, ln in enumerate(lines) if "zimbabwe" in ln.lower()), None)
    if start_idx is None:
        return False, "missing 'Zimbabwe' starting line"
    target_lines = lines[start_idx:]
    if len(target_lines) < 52:
        return False, f"expected at least 52 lines starting from Zimbabwe, got {len(target_lines)}"
    normalized = [_ascii_nfkd(ln) for ln in target_lines]
    if normalized == sorted(normalized, reverse=True):
        return True, f"{len(normalized)} lines in reverse alphabetical order from Zimbabwe"
    return False, "lines from Zimbabwe onward are not in reverse alphabetical order"


def _verify_custom_european_capitals_sort(text: str, kwargs: dict[str, Any]) -> tuple[bool, str]:
    ascii_text = _ascii_nfkd(text)
    got = [item.strip() for item in ascii_text.split(",") if item.strip()]
    expected = list(_EUROPEAN_CAPITALS_GT_45N)
    if got == expected:
        return True, f"exact ordered match for all {len(expected)} European capitals >45°N"
    return False, f"got {len(got)} capital(s), does not match exact ordered list of {len(expected)}"


IFBENCH_VERIFIERS: dict[str, Callable[[str, dict[str, Any]], tuple[bool, str]]] = {
    # Quick-profile instruction IDs (100% covered)
    "count:words_japanese": _verify_count_words_japanese,
    "custom:csv_special_character": _verify_custom_csv_special_character,
    "format:quote_unquote": _verify_format_quote_unquote,
    "format:sub-bullets": _verify_format_sub_bullets,
    "ratio:overlap": _verify_ratio_overlap,
    "ratio:stop_words": _verify_ratio_stop_words,
    "repeat:repeat_span": _verify_repeat_span,
    "sentence:keyword": _verify_sentence_keyword,
    "words:consonants": _verify_words_consonants,
    "words:start_verb": _verify_words_start_verb,
    # Additional full-profile stdlib verifiers (100% of 58 IFBench constraints)
    "count:conjunctions": _verify_count_conjunctions,
    "count:keywords_multiple": _verify_count_keywords_multiple,
    "count:numbers": _verify_count_numbers,
    "count:person_names": _verify_count_person_names,
    "count:pronouns": _verify_count_pronouns,
    "count:punctuation": _verify_count_punctuation,
    "count:unique_word_count": _verify_count_unique_word_count,
    "count:word_count_range": _verify_count_word_count_range,
    "custom:character_reverse": _verify_custom_character_reverse,
    "custom:csv_city": _verify_custom_csv_city,
    "custom:csv_quotes": _verify_custom_csv_quotes,
    "custom:date_format_list": _verify_custom_date_format_list,
    "custom:european_capitals_sort": _verify_custom_european_capitals_sort,
    "custom:mcq_count_length": _verify_custom_mcq_count_length,
    "custom:multiples": _verify_custom_multiples,
    "custom:reverse_newline": _verify_custom_reverse_newline,
    "custom:sentence_alphabet": _verify_custom_sentence_alphabet,
    "custom:word_reverse": _verify_custom_word_reverse,
    "format:emoji": _verify_format_emoji,
    "format:line_indent": _verify_format_line_indent,
    "format:list": _verify_format_list,
    "format:newline": _verify_format_newline,
    "format:no_bullets_bullets": _verify_format_no_bullets_bullets,
    "format:no_whitespace": _verify_format_no_whitespace,
    "format:options": _verify_format_options,
    "format:output_template": _verify_format_output_template,
    "format:parentheses": _verify_format_parentheses,
    "format:quotes": _verify_format_quotes,
    "format:thesis": _verify_format_thesis,
    "format:title_case": _verify_format_title_case,
    "ratio:sentence_balance": _verify_ratio_sentence_balance,
    "ratio:sentence_type": _verify_ratio_sentence_type,
    "ratio:sentence_words": _verify_ratio_sentence_words,
    "repeat:repeat_change": _verify_repeat_change,
    "repeat:repeat_simple": _verify_repeat_simple,
    "sentence:alliteration_increment": _verify_sentence_alliteration_increment,
    "sentence:increment": _verify_sentence_increment,
    "words:alphabet": _verify_words_alphabet,
    "words:keywords_specific_position": _verify_words_keywords_specific_position,
    "words:last_first": _verify_words_last_first,
    "words:no_consecutive": _verify_words_no_consecutive,
    "words:odd_even_syllables": _verify_words_odd_even_syllables,
    "words:palindrome": _verify_words_palindrome,
    "words:paragraph_last_first": _verify_words_paragraph_last_first,
    "words:prime_lengths": _verify_words_prime_lengths,
    "words:repeats": _verify_words_repeats,
    "words:vowel": _verify_words_vowel,
    "words:words_position": _verify_words_words_position,
}


def _ifbench_quick_oracle(key: str) -> str | None:
    """Deterministic satisfying responses for selected frozen aa_quick_v1 IFBench tasks."""
    oracles: dict[str, str] = {
        "51": (
            "Large neural networks learn complex hidden patterns from massive text datasets so even their "
            "designers cannot trace every single weight or prediction inside the 猫 "
            "model when it answers unexpected questions during real world conversations."
        ),
        "72": (
            "SQL and R gave me a solid foundation in programming. 😊 "
            "Now I want to grow in software development. 🚀 "
            "Java is a great language to build that skill. 💻 "
            "I plan to practice object-oriented design every day. 📚 "
            "Small projects will reinforce what I learned earlier. 🛠️ "
            "Soon I will eat complex bugs for breakfast and ship clean code. 🎉"
        ),
        "117": (
            '"This final bastion" means the last stronghold standing against danger. '
            '"remote region" refers to Antarctica far from cities. '
            '"relentless pursuit" describes enemies who never stop searching.'
        ),
        "134": (
            "* Track monthly spending\n"
            "- Log every purchase inside a spreadsheet\n"
            "* Build emergency savings\n"
            "- Automate transfers every payday\n"
            "* Invest consistently\n"
            "- Choose diversified low-cost index funds"
        ),
        "194": (
            "One. Two. Three. Four. Five. Six. Seven. Eight. Nine. Ten. Eleven. Twelve. Thirteen. "
            "Fourteen. The mineral heterolith illustrates tension between opposing beliefs."
        ),
        # Note: key "212" pairs words:consonants with 54%+-2% trigram overlap on a reference_text where
        # only 1/49 trigrams contain all consonant-cluster words, so no joint oracle exists.
        "258": (
            "Analyze Galois theory by linking each field extension to its symmetry group of automorphisms."
        ),
        "262": (
            "Analyze the political ideologies of Fatherland - All Russia as debated by scholars including "
            "Emma, Liam, Sophia, Jackson, Olivia, Noah, Ava, Lucas, Isabella, Mason, Mia, Ethan, "
            "Charlotte, Alexander, Amelia, Benjamin, Harper, Leo, Zoe, Daniel, Chloe, Samuel, Lily, "
            "Matthew, Grace, Owen, Abigail, Gabriel, Ella, Jacob, Scarlett, Nathan, Victoria, Elijah, "
            "Layla, Nicholas, Audrey, David, Hannah, and Christopher."
        ),
        "276": "\n".join(
            [
                "ProductID,Category,Brand,Price,Stock",
                'P01,"Audio & Video",Acme,199,12',
                *[f"P{i:02d},Audio,Acme,{100 + i},{i}" for i in range(2, 15)],
            ]
        ),
        "287": "on a certain",
    }
    return oracles.get(key)


def _make_ifbench_task(row: dict[str, Any]) -> TaskSpec:
    key = str(row["key"])
    prompt_text = str(row["prompt"]).strip()
    inst_ids: list[str] = list(row["instruction_id_list"])
    kw_list: list[dict[str, Any]] = [
        {k: v for k, v in kw.items() if v is not None} for kw in row["kwargs"]
    ]

    def prepare_sandbox(sandbox: Path) -> None:
        sandbox.mkdir(parents=True, exist_ok=True)
        (sandbox / "PROMPT.md").write_text(f"# IFBench Prompt (key={key})\n\n{prompt_text}\n", encoding="utf-8")

    def grade(sandbox: Path, final_text: str, events: list[dict[str, Any]]) -> GradeResult:
        checks: list[dict[str, Any]] = []
        all_ok = True
        first_fail = ""
        for iid, kw in zip(inst_ids, kw_list):
            verifier = IFBENCH_VERIFIERS.get(iid)
            if verifier is None:
                ok, msg = False, f"unsupported_verifier:{iid}"
            else:
                ok, msg = verifier(final_text, kw)
            checks.append({"instruction_id": iid, "passed": ok, "reason": msg})
            if not ok and all_ok:
                all_ok = False
                first_fail = f"{iid}: {msg}"
        if all_ok:
            return GradeResult(
                passed=True,
                reason=f"passed all {len(checks)} IFBench constraint(s)",
                details={"checks": checks, "instruction_ids": inst_ids},
            )
        return GradeResult(
            passed=False,
            reason=first_fail,
            details={"checks": checks, "instruction_ids": inst_ids},
        )

    oracle_text = _ifbench_quick_oracle(key)
    oracle_fn: Callable[[Path], tuple[str, list[dict[str, Any]]]] | None = None
    if oracle_text is not None:
        def _oracle(sandbox: Path, _t: str = oracle_text) -> tuple[str, list[dict[str, Any]]]:
            return _t, []
        oracle_fn = _oracle

    def negative_apply(sandbox: Path) -> tuple[str, list[dict[str, Any]]]:
        return "", []

    return TaskSpec(
        id=f"aa_ifbench_{key}",
        axis="aa_ifbench",
        source_dataset="ifbench",
        prompt=prompt_text,
        prepare_sandbox=prepare_sandbox,
        grade=grade,
        tier=1,
        description=f"IFBench key={key} ({', '.join(inst_ids)})",
        oracle_apply=oracle_fn,
        negative_apply=negative_apply,
    )


# ---------------------------------------------------------------------------
# Dataset 4: SciCode (honest h5py-backed sequential subproblem grading)
# ---------------------------------------------------------------------------

def scicode_runtime_status(cache: Path = CACHE_ROOT) -> tuple[bool, str]:
    """Return (available, reason) for real HDF5-backed SciCode execution."""
    missing: list[str] = []
    h5_path = _aa_root(cache) / "scicode" / "test_data.h5"
    if not h5_path.is_file():
        missing.append(f"missing test_data.h5 (expected at {_display_path(h5_path)})")
    for pkg in ("h5py", "numpy", "scipy"):
        try:
            __import__(pkg)
        except ImportError:
            missing.append(f"missing python package: {pkg}")
    if missing:
        return False, "; ".join(missing)
    return True, "available"


_SCICODE_CMP_SHIM = textwrap.dedent(
    """\
    import cmath as _cmath
    import sys as _sys
    import types as _types

    def _install_scicode_cmp_shim():
        try:
            import scicode.compare.cmp  # noqa: F401
            return
        except ImportError:
            pass

        try:
            import numpy as _np
        except ImportError:
            _np = None

        def _is_sparse(obj):
            return hasattr(obj, "toarray") and callable(obj.toarray)

        def _values_close(a, b, rtol=1e-5, atol=1e-8):
            if _is_sparse(a):
                a = a.toarray()
            if _is_sparse(b):
                b = b.toarray()
            if a is None or b is None:
                return a is b
            if isinstance(a, bool) or isinstance(b, bool):
                return type(a) is type(b) and a is b
            if isinstance(a, dict) and isinstance(b, dict):
                return are_dicts_close(a, b, rtol=rtol, atol=atol)
            if isinstance(a, (tuple, list)) and isinstance(b, (tuple, list)):
                return cmp_tuple_or_list(a, b, rtol=rtol, atol=atol)
            if isinstance(a, (str, bytes)) or isinstance(b, (str, bytes)):
                if isinstance(a, bytes):
                    a = a.decode("utf-8", errors="replace")
                if isinstance(b, bytes):
                    b = b.decode("utf-8", errors="replace")
                return a == b
            if _np is not None:
                arr_a = _np.asarray(a)
                arr_b = _np.asarray(b)
                if arr_a.dtype == object or arr_b.dtype == object:
                    return cmp_tuple_or_list(arr_a.tolist(), arr_b.tolist(), rtol=rtol, atol=atol)
                if arr_a.shape != arr_b.shape:
                    return False
                if arr_a.dtype.kind in ("U", "S"):
                    return bool(_np.array_equal(arr_a, arr_b))
                if arr_a.dtype.kind == "b" or arr_b.dtype.kind == "b":
                    return bool(_np.array_equal(arr_a, arr_b))
                return bool(_np.allclose(arr_a, arr_b, rtol=rtol, atol=atol, equal_nan=True))
            if isinstance(a, (int, float, complex)) and isinstance(b, (int, float, complex)):
                return _cmath.isclose(complex(a), complex(b), rel_tol=rtol, abs_tol=atol)
            return bool(a == b)

        def cmp_tuple_or_list(var1, var2, rtol=1e-5, atol=1e-8):
            if isinstance(var1, (tuple, list)) and isinstance(var2, (tuple, list)):
                if len(var1) != len(var2):
                    return False
                return all(_values_close(a, b, rtol=rtol, atol=atol) for a, b in zip(var1, var2))
            return _values_close(var1, var2, rtol=rtol, atol=atol)

        def are_dicts_close(dict1, dict2, rtol=1e-5, atol=1e-8):
            if not isinstance(dict1, dict) or not isinstance(dict2, dict):
                return False
            if set(dict1.keys()) != set(dict2.keys()):
                return False
            return all(_values_close(dict1[k], dict2[k], rtol=rtol, atol=atol) for k in dict1)

        scicode_mod = _sys.modules.get("scicode") or _types.ModuleType("scicode")
        compare_mod = _sys.modules.get("scicode.compare") or _types.ModuleType("scicode.compare")
        cmp_mod = _types.ModuleType("scicode.compare.cmp")
        cmp_mod.cmp_tuple_or_list = cmp_tuple_or_list
        cmp_mod.are_dicts_close = are_dicts_close
        compare_mod.cmp = cmp_mod
        scicode_mod.compare = compare_mod
        _sys.modules["scicode"] = scicode_mod
        _sys.modules["scicode.compare"] = compare_mod
        _sys.modules["scicode.compare.cmp"] = cmp_mod

    _install_scicode_cmp_shim()
    """
)


def _scicode_step_candidate_keys(problem_id: str, step_number: str) -> tuple[str, ...]:
    pid = str(problem_id)
    step = str(step_number)
    raw = [step, f"{pid}/{step}"]
    if not step.startswith(f"{pid}."):
        raw.extend([f"{pid}.{step}", f"{pid}/{pid}.{step}"])
    return tuple(dict.fromkeys(raw))


def _scicode_general_candidate_keys(problem_id: str, sub_steps: list[dict[str, Any]]) -> tuple[str, ...]:
    pid = str(problem_id)
    raw = [pid]
    if sub_steps:
        last_step = str(sub_steps[-1]["step_number"])
        raw.extend([last_step, f"{pid}/{last_step}"])
        if not last_step.startswith(f"{pid}."):
            raw.extend([f"{pid}.{last_step}", f"{pid}/{pid}.{last_step}"])
    return tuple(dict.fromkeys(raw))


def _scicode_unpack_h5_node(node: object) -> object:
    keys_fn = getattr(node, "keys", None)
    getitem_fn = getattr(node, "__getitem__")
    if callable(keys_fn):
        keys = [str(k) for k in keys_fn()]
        if keys and all(re.fullmatch(r"var\d+", k) for k in keys):
            sorted_keys = sorted(keys, key=lambda k: int(k[3:]))
            vals = [_scicode_unpack_h5_node(getitem_fn(k)) for k in sorted_keys]
            return vals[0] if len(vals) == 1 else tuple(vals)
        if keys and all(k.isdigit() for k in keys):
            sorted_keys = sorted(keys, key=int)
            vals = [_scicode_unpack_h5_node(getitem_fn(k)) for k in sorted_keys]
            return vals[0] if len(vals) == 1 else tuple(vals)
        return {k: _scicode_unpack_h5_node(getitem_fn(k)) for k in keys}
    val = getitem_fn(())
    if isinstance(val, (bytes, bytearray)):
        return val.decode("utf-8", errors="replace")
    return val


def _scicode_load_targets(h5f: object, candidate_keys: tuple[str, ...], count: int) -> list[Any]:
    if count <= 0:
        return []
    first_existing: object = None
    get_fn = getattr(h5f, "get")
    for key in candidate_keys:
        node = get_fn(key)
        if node is None:
            continue
        if first_existing is None:
            first_existing = node
        keys_fn = getattr(node, "keys", None)
        if callable(keys_fn):
            if node.get("test1") is not None:
                targets: list[Any] = []
                for i in range(1, count + 1):
                    item = node.get(f"test{i}")
                    if item is None:
                        raise KeyError(f"HDF5 key missing test{i} under {key!r} (tried: {list(candidate_keys)})")
                    targets.append(_scicode_unpack_h5_node(item))
                return targets
        elif count == 1:
            return [_scicode_unpack_h5_node(node)]
    if first_existing is not None:
        return [_scicode_unpack_h5_node(first_existing) for _ in range(count)]
    raise KeyError(f"HDF5 key not found; tried: {list(candidate_keys)}")


_SCICODE_H5_HELPERS = "\n\n".join(
    inspect.getsource(fn)
    for fn in (
        _scicode_step_candidate_keys,
        _scicode_general_candidate_keys,
        _scicode_unpack_h5_node,
        _scicode_load_targets,
    )
)

_SCICODE_RUNNER = (
    "import json\n"
    "import re\n"
    "import sys\n"
    "from typing import Any\n"
    "import h5py\n"
    "import numpy as np\n\n"
    + _SCICODE_CMP_SHIM
    + "\n"
    + _SCICODE_H5_HELPERS
    + "\n"
    + textwrap.dedent(
        """\
        sol_path, h5_path, problem_json_path, out_json_path = sys.argv[1:5]
        with open(problem_json_path, "r", encoding="utf-8") as fh:
            prob = json.load(fh)
        with open(sol_path, "r", encoding="utf-8") as fh:
            code = fh.read()

        ns = {}
        deps = prob.get("required_dependencies") or ""
        if deps.strip():
            exec(compile(deps, "<scicode_deps>", "exec"), ns)
        exec(compile(code, "<scicode_solution>", "exec"), ns)

        pid = str(prob["problem_id"])
        sub_steps = prob.get("sub_steps") or []
        sub_passed = 0
        sub_results = []
        with h5py.File(h5_path, "r") as h5f:
            for step in sub_steps:
                step_num = str(step["step_number"])
                cases = step.get("test_cases") or []
                if not cases:
                    sub_passed += 1
                    sub_results.append({"step_number": step_num, "passed": True, "error": ""})
                    continue
                try:
                    candidates = _scicode_step_candidate_keys(pid, step_num)
                    targets = _scicode_load_targets(h5f, candidates, len(cases))
                    ok = True
                    err = ""
                    for tc, target in zip(cases, targets):
                        step_ns = dict(ns)
                        step_ns["target"] = target
                        exec(compile(tc, f"<step_{step_num}>", "exec"), step_ns)
                    if ok:
                        sub_passed += 1
                except Exception as exc:
                    ok = False
                    err = f"{type(exc).__name__}: {exc}"
                sub_results.append({"step_number": step_num, "passed": ok, "error": err})

            gen_tests = prob.get("general_tests") or []
            if gen_tests:
                try:
                    gen_candidates = _scicode_general_candidate_keys(pid, sub_steps)
                    targets = _scicode_load_targets(h5f, gen_candidates, len(gen_tests))
                    for tc, target in zip(gen_tests, targets):
                        main_ns = dict(ns)
                        main_ns["target"] = target
                        exec(compile(tc, "<general_test>", "exec"), main_ns)
                    main_passed = True
                    main_err = ""
                except Exception as exc:
                    main_passed = False
                    main_err = f"{type(exc).__name__}: {exc}"
            else:
                main_passed = sub_passed == len(sub_steps)
                main_err = ""

        result = {
            "subproblems_passed": sub_passed,
            "subproblems_total": len(sub_steps),
            "main_passed": main_passed,
            "main_error": main_err,
            "sub_results": sub_results,
        }
        with open(out_json_path, "w", encoding="utf-8") as fh:
            json.dump(result, fh)
        """
    )
)


def _format_scicode_prompt(row: dict[str, Any]) -> tuple[str, str]:
    deps = (row.get("required_dependencies") or "").strip()
    parts = [
        f"# SciCode Problem {row['problem_id']}: {row['problem_name']}",
        "",
        "## Background & Main Problem",
        "",
        (row.get("problem_description_main") or "").strip(),
        "",
    ]
    if deps:
        parts.extend(["## Required Dependencies", "", "```python", deps, "```", ""])
    starter_parts: list[str] = []
    if deps:
        starter_parts.append(deps)
        starter_parts.append("")
    for step in row.get("sub_steps") or []:
        parts.extend(
            [
                f"## Sub-step {step['step_number']}",
                "",
                (step.get("step_description_prompt") or "").strip(),
                "",
                "```python",
                (step.get("function_header") or "").strip(),
                "```",
                "",
            ]
        )
        hdr = (step.get("function_header") or "").rstrip()
        if hdr:
            starter_parts.append(hdr)
            starter_parts.append("    raise NotImplementedError")
            starter_parts.append("")
    return "\n".join(parts), "\n".join(starter_parts).rstrip() + "\n"


def _make_scicode_task(row: dict[str, Any], cache: Path) -> TaskSpec:
    pid = str(row["problem_id"])
    prompt_md, starter_text = _format_scicode_prompt(row)
    sub_total = len(row.get("sub_steps") or [])
    h5_path = _aa_root(cache) / "scicode" / "test_data.h5"

    prompt = (
        f"{prompt_md}\n## Deliverable\n\n"
        "Implement every sub-step function in `solution.py` (or return a single fenced ```python block).\n"
    )

    def prepare_sandbox(sandbox: Path) -> None:
        sandbox.mkdir(parents=True, exist_ok=True)
        (sandbox / "PROBLEM.md").write_text(prompt_md, encoding="utf-8")
        (sandbox / "solution.py").write_text(starter_text, encoding="utf-8")

    def grade(sandbox: Path, final_text: str, events: list[dict[str, Any]]) -> GradeResult:
        available, reason = scicode_runtime_status(cache)
        if not available:
            return GradeResult(
                passed=False,
                reason=f"scicode_unavailable: {reason}",
                details={
                    "subproblems_passed": 0,
                    "subproblems_total": sub_total,
                    "main_passed": False,
                },
            )
        code, source = _read_candidate_python(sandbox, final_text, starter_text)
        if not code.strip():
            return GradeResult(
                passed=False,
                reason="no Python solution found in solution.py or final_text",
                details={
                    "source": source,
                    "subproblems_passed": 0,
                    "subproblems_total": sub_total,
                    "main_passed": False,
                },
            )
        with tempfile.TemporaryDirectory(prefix=f"aa_scicode_{pid}_") as td:
            tmp = Path(td)
            sol_path = tmp / "sol.py"
            prob_path = tmp / "problem.json"
            runner_path = tmp / "runner.py"
            out_path = tmp / "result.json"
            sol_path.write_text(code, encoding="utf-8")
            prob_path.write_text(json.dumps(row), encoding="utf-8")
            runner_path.write_text(_SCICODE_RUNNER, encoding="utf-8")
            try:
                proc = subprocess.run(
                    [sys.executable, str(runner_path), str(sol_path), str(h5_path), str(prob_path), str(out_path)],
                    cwd=str(tmp),
                    env=_minimal_subprocess_env(),
                    capture_output=True,
                    text=True,
                    timeout=_SCICODE_TIMEOUT_S,
                )
            except subprocess.TimeoutExpired:
                return GradeResult(
                    passed=False,
                    reason=f"SciCode runner timed out after {_SCICODE_TIMEOUT_S:.0f}s",
                    details={
                        "source": source,
                        "subproblems_passed": 0,
                        "subproblems_total": sub_total,
                        "main_passed": False,
                    },
                )
            if proc.returncode != 0 or not out_path.is_file():
                err = (proc.stderr or proc.stdout or "").strip()[-400:]
                return GradeResult(
                    passed=False,
                    reason=f"SciCode runner failed (exit {proc.returncode}): {err}",
                    details={
                        "source": source,
                        "subproblems_passed": 0,
                        "subproblems_total": sub_total,
                        "main_passed": False,
                    },
                )
            data = json.loads(out_path.read_text(encoding="utf-8"))
            sub_passed = int(data["subproblems_passed"])
            sub_tot = int(data["subproblems_total"])
            main_ok = bool(data["main_passed"])
            passed = main_ok and (sub_passed == sub_tot)
            return GradeResult(
                passed=passed,
                reason=f"subproblems {sub_passed}/{sub_tot}, main_passed={main_ok}",
                details={**data, "source": source},
            )

    def negative_apply(sandbox: Path) -> tuple[str, list[dict[str, Any]]]:
        (sandbox / "solution.py").write_text("raise RuntimeError('wrong')\n", encoding="utf-8")
        return "", []

    return TaskSpec(
        id=f"aa_scicode_{pid}",
        axis="aa_scicode",
        source_dataset="scicode",
        prompt=prompt,
        prepare_sandbox=prepare_sandbox,
        grade=grade,
        tier=1,
        description=f"SciCode problem {pid}: {row['problem_name']} ({sub_total} sub-steps)",
        oracle_apply=None,
        negative_apply=negative_apply,
    )


# ---------------------------------------------------------------------------
# Dataset 5: GPQA Diamond (opt-in if present, deterministic seeded MCQ)
# ---------------------------------------------------------------------------

def _extract_mcq_letter(text: str) -> str | None:
    if not text:
        return None
    fa_matches = list(re.finditer(r"(?im)^\s*(?:\*\*)?FINAL_ANSWER(?:\*\*)?\s*:\s*(.+?)\s*$", text))
    if not fa_matches:
        fa_matches = list(re.finditer(r"(?i)FINAL_ANSWER\s*:\s*([^\r\n]+)", text))
    if fa_matches:
        raw = fa_matches[-1].group(1).strip().strip("`*\"'()[] .")
        if raw.upper() in ("A", "B", "C", "D"):
            return raw.upper()
    boxed = _extract_boxed(text)
    if boxed is not None:
        cleaned = re.sub(r"\\text\{([^}]*)\}", r"\1", boxed).strip().strip("()[] .")
        if cleaned.upper() in ("A", "B", "C", "D"):
            return cleaned.upper()
    tail = _extract_final_answer(text).strip("`*\"'()[] .")
    if tail.upper() in ("A", "B", "C", "D"):
        return tail.upper()
    return None


def _make_gpqa_task(row: dict[str, str], idx: int) -> TaskSpec:
    qid = (row.get("Record ID") or str(idx)).strip()
    question = (row.get("Question") or "").strip()
    correct_text = (row.get("Correct Answer") or "").strip()
    options = [
        correct_text,
        (row.get("Incorrect Answer 1") or "").strip(),
        (row.get("Incorrect Answer 2") or "").strip(),
        (row.get("Incorrect Answer 3") or "").strip(),
    ]
    rng = random.Random(f"gpqa:{qid}")
    rng.shuffle(options)
    letters = ("A", "B", "C", "D")
    correct_letter = letters[options.index(correct_text)]
    formatted_opts = "\n".join(f"{ltr}) {opt}" for ltr, opt in zip(letters, options))

    prompt = (
        f"{question}\n\n"
        f"{formatted_opts}\n\n"
        "End your response with the exact line:\n"
        "FINAL_ANSWER: <A|B|C|D>"
    )

    def prepare_sandbox(sandbox: Path) -> None:
        sandbox.mkdir(parents=True, exist_ok=True)
        (sandbox / "PROBLEM.md").write_text(f"# GPQA Diamond ({qid})\n\n{question}\n\n{formatted_opts}\n", encoding="utf-8")

    def grade(sandbox: Path, final_text: str, events: list[dict[str, Any]]) -> GradeResult:
        got = _extract_mcq_letter(final_text)
        if got is None:
            return GradeResult(
                passed=False,
                reason="could not extract choice letter A/B/C/D",
                details={"expected": correct_letter, "got": None},
            )
        if got == correct_letter:
            return GradeResult(
                passed=True,
                reason=f"exact choice match ({got})",
                details={"expected": correct_letter, "got": got},
            )
        return GradeResult(
            passed=False,
            reason=f"choice mismatch: got {got}, expected {correct_letter}",
            details={"expected": correct_letter, "got": got},
        )

    def oracle_apply(sandbox: Path) -> tuple[str, list[dict[str, Any]]]:
        return f"FINAL_ANSWER: {correct_letter}", []

    def negative_apply(sandbox: Path) -> tuple[str, list[dict[str, Any]]]:
        wrong = letters[(letters.index(correct_letter) + 1) % 4]
        return f"FINAL_ANSWER: {wrong}", []

    return TaskSpec(
        id=f"aa_gpqa_{qid}",
        axis="aa_gpqa",
        source_dataset="gpqa_diamond",
        prompt=prompt,
        prepare_sandbox=prepare_sandbox,
        grade=grade,
        tier=1,
        description=f"GPQA Diamond question {qid}",
        oracle_apply=oracle_apply,
        negative_apply=negative_apply,
    )


# ---------------------------------------------------------------------------
# Public loader
# ---------------------------------------------------------------------------

def _load_jsonl(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def load_aa_tasks(
    *,
    profile: str = "quick",
    cache: Path = CACHE_ROOT,
    manifest_path: Path | None = None,
    manifest_version: str | None = None,
    include_unavailable: bool = False,
) -> tuple[list[TaskSpec], list[dict[str, Any]]]:
    """Load Artificial Analysis Public Track tasks for `quick` (manifest) or `full` profile.

    Returns `(tasks, skipped_datasets)` where `skipped_datasets` explicitly explains any skipped dataset.
    """
    if profile not in ("quick", "full"):
        raise ValueError(f"Unsupported profile: {profile!r} (expected 'quick' or 'full')")

    aa_dir = _aa_root(cache)
    manifest: dict[str, Any] | None = None
    if profile == "quick":
        if manifest_path is not None:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        elif manifest_version is not None:
            manifest = dict(load_aa_quick_manifest(manifest_version))
        else:
            manifest = json.loads(DEFAULT_QUICK_MANIFEST.read_text(encoding="utf-8"))

    tasks: list[TaskSpec] = []
    skipped: list[dict[str, Any]] = []

    # 1. LiveCodeBench v6
    lcb_path = aa_dir / "livecodebench" / "test6.jsonl"
    if lcb_path.is_file():
        if manifest is not None:
            lcb_ids = [str(item["task_id"]) for item in manifest["datasets"]["livecodebench_v6"]["selected"]]
        else:
            lcb_ids = sorted(_lcb_index(lcb_path).keys())
        for qid in lcb_ids:
            tasks.append(_make_lcb_task(lcb_path, qid))
    else:
        skipped.append(
            {
                "dataset": "livecodebench_v6",
                "axis": "aa_livecodebench",
                "reason": f"missing file: {_display_path(lcb_path)}",
                "requested_count": 0,
                "available_count": 0,
            }
        )

    # 2. SciCode (honest h5py-backed gating)
    sci_path = aa_dir / "scicode" / "problems_test.jsonl"
    if sci_path.is_file():
        sci_rows = _load_jsonl(sci_path)
        sci_by_id = {str(r["problem_id"]): r for r in sci_rows}
        if manifest is not None:
            sci_ids = [str(item["task_id"]) for item in manifest["datasets"]["scicode"]["selected"]]
        else:
            sci_ids = sorted(sci_by_id.keys())
        sci_ok, sci_reason = scicode_runtime_status(cache)
        if sci_ok or include_unavailable:
            for pid in sci_ids:
                tasks.append(_make_scicode_task(sci_by_id[pid], cache))
            if not sci_ok:
                skipped.append(
                    {
                        "dataset": "scicode",
                        "axis": "aa_scicode",
                        "reason": f"included_unavailable: {sci_reason}",
                        "requested_count": len(sci_ids),
                        "available_count": 0,
                    }
                )
        else:
            skipped.append(
                {
                    "dataset": "scicode",
                    "axis": "aa_scicode",
                    "reason": sci_reason,
                    "requested_count": len(sci_ids),
                    "available_count": 0,
                }
            )
    else:
        skipped.append(
            {
                "dataset": "scicode",
                "axis": "aa_scicode",
                "reason": f"missing file: {_display_path(sci_path)}",
                "requested_count": 0,
                "available_count": 0,
            }
        )

    # 3. AIME 2025
    aime_path = aa_dir / "aime25" / "test.jsonl"
    if aime_path.is_file():
        aime_rows = _load_jsonl(aime_path)
        aime_by_id = {str(r["id"]): r for r in aime_rows}
        if manifest is not None:
            aime_ids = [str(item["task_id"]) for item in manifest["datasets"]["aime25"]["selected"]]
        else:
            aime_ids = sorted(aime_by_id.keys(), key=lambda x: int(x) if x.isdigit() else x)
        for qid in aime_ids:
            tasks.append(_make_aime_task(aime_by_id[qid]))
    else:
        skipped.append(
            {
                "dataset": "aime25",
                "axis": "aa_aime25",
                "reason": f"missing file: {_display_path(aime_path)}",
                "requested_count": 0,
                "available_count": 0,
            }
        )

    # 4. IFBench
    if_path = aa_dir / "ifbench" / "IFBench_test.jsonl"
    if if_path.is_file():
        if_rows = _load_jsonl(if_path)
        if_by_key = {str(r["key"]): r for r in if_rows}
        if manifest is not None:
            if_ids = [str(item["task_id"]) for item in manifest["datasets"]["ifbench"]["selected"]]
        else:
            if_ids = sorted(if_by_key.keys(), key=lambda x: int(x) if x.isdigit() else x)
        for key in if_ids:
            tasks.append(_make_ifbench_task(if_by_key[key]))
    else:
        skipped.append(
            {
                "dataset": "ifbench",
                "axis": "aa_ifbench",
                "reason": f"missing file: {_display_path(if_path)}",
                "requested_count": 0,
                "available_count": 0,
            }
        )

    # 5. GPQA Diamond (opt-in, full profile only)
    if manifest is None:
        gpqa_path = aa_dir / "gpqa" / "gpqa_diamond.csv"
        if gpqa_path.is_file():
            with gpqa_path.open("r", encoding="utf-8", newline="") as fh:
                reader = csv.DictReader(fh)
                for idx, row in enumerate(reader):
                    tasks.append(_make_gpqa_task(row, idx))
        else:
            skipped.append(
                {
                    "dataset": "gpqa_diamond",
                    "axis": "aa_gpqa",
                    "reason": f"opt-in dataset not present: {_display_path(gpqa_path)}",
                    "requested_count": 0,
                    "available_count": 0,
                }
            )

    # Verify unique IDs
    ids = [t.id for t in tasks]
    if len(ids) != len(set(ids)):
        raise AssertionError(f"Duplicate AA task IDs detected: {ids}")

    return tasks, skipped
