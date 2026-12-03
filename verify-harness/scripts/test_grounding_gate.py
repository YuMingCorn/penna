#!/usr/bin/env python3
"""Unit tests of the grounding gate in run_small_llm_audit.py, against the real agent_harness/cli/web.py.

Run: python verify-harness/scripts/test_grounding_gate.py   (standard library unittest; exit 0 = all pass)
"""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from prefilter import numbered, slice_lines  # noqa: E402
from run_small_llm_audit import ground, parse_json_object  # noqa: E402

WEB = HERE.parents[1] / "agent_harness" / "cli" / "web.py"
LINES = WEB.read_text(encoding="utf-8").splitlines()
REAL = "if self.running is not None and not self.running.done():"   # the /ask busy check in _ask


def line_of(text: str) -> int:
    hits = [i for i, ln in enumerate(LINES, 1) if text in ln]
    assert len(hits) >= 1, text
    return hits[0]


class GroundingGate(unittest.TestCase):
    def setUp(self):
        self.real_line = line_of(REAL)
        self.start, self.end = max(1, self.real_line - 60), min(len(LINES), self.real_line + 60)

    def g(self, quote, line=None, start=None, end=None):
        f = {"title": "t", "severity": "high", "line": line if line is not None else self.real_line,
             "exact_quote": quote, "trigger": "x", "impact": "y"}
        return ground(f, "cli/web.py", start or self.start, end or self.end, LINES)

    def test_accepts_real_quote(self):
        out, why = self.g(REAL)
        self.assertIsNotNone(out, why)
        self.assertEqual(out["line"], self.real_line)
        self.assertNotIn("cited_line", out)

    def test_rejects_forged_quote(self):
        out, why = self.g("if self.running and self.lock.locked(): await self.lock.acquire()")
        self.assertIsNone(out)
        self.assertEqual(why, "quote not found in the file")

    def test_rejects_slightly_altered_quote(self):
        out, why = self.g(REAL.replace("not None", "None"))
        self.assertIsNone(out)

    def test_tolerates_copied_line_number_and_spacing(self):
        out, why = self.g(f"{self.real_line}|    if self.running  is not None and not self.running.done():")
        self.assertIsNotNone(out, why)

    def test_corrects_wrong_line_number(self):
        out, why = self.g(REAL, line=self.real_line + 40)
        self.assertIsNotNone(out, why)
        self.assertEqual(out["line"], self.real_line)
        self.assertEqual(out["cited_line"], self.real_line + 40)

    def test_rejects_quote_outside_slice(self):
        out, why = self.g(REAL, start=1, end=self.real_line - 1)
        self.assertIsNone(out)
        self.assertEqual(why, "quote is in the file but outside the slice")

    def test_rejects_too_short_or_missing(self):
        self.assertIsNone(self.g("pass")[0])
        self.assertIsNone(self.g("   ")[0])
        self.assertIsNone(ground({"title": "t"}, "cli/web.py", 1, len(LINES), LINES)[0])

    def test_multi_line_quote(self):
        i = line_of("self.running = asyncio.ensure_future(run())")
        quote = "\n".join(LINES[i - 1:i + 1])
        out, why = self.g(quote, line=i)
        self.assertIsNotNone(out, why)
        self.assertEqual(out["line"], i)

    def test_rejects_short_fragment_of_a_line(self):
        out, why = self.g("self.running")          # 12 characters inside a 57-character line
        self.assertIsNone(out)
        self.assertEqual(why, "quote is only a short fragment of a line")

    def test_rejects_ambiguous_short_quote(self):
        lo, hi = 151, 330                           # web.py slice 151-330 holds this line three times
        self.assertGreater(sum("await writer.drain()" == ln.strip() for ln in LINES[lo - 1:hi]), 1)
        out, why = self.g("await writer.drain()", line=hi, start=lo, end=hi)
        self.assertIsNone(out)
        self.assertIn("cannot tell which one", why)

    def test_hostile_line_value_does_not_crash(self):
        f = json.loads(json.dumps({"severity": "high", "exact_quote": REAL})[:-1] + ', "line": Infinity}')
        out, why = ground(f, "cli/web.py", self.start, self.end, LINES)
        self.assertIsNotNone(out, why)
        self.assertEqual(out["line"], self.real_line)

    def test_unknown_severity_becomes_low(self):
        out, _ = ground({"severity": "catastrophic", "line": self.real_line, "exact_quote": REAL},
                        "cli/web.py", self.start, self.end, LINES)
        self.assertEqual(out["severity"], "low")
        self.assertEqual(out["severity_was"], "catastrophic")


class Prompts(unittest.TestCase):
    """Measured on claude-haiku-5-5 (2026-12-04): 256, 267, 277, 280 prompt tokens, 2.55-2.81 characters per
    token. 750 characters stays under 300 tokens even at 2.5 characters per token."""

    def test_prompt_files_stay_small_and_complete(self):
        files = sorted((HERE.parent / "prompts").glob("0*.md"))
        self.assertEqual(len(files), 4)
        for p in files:
            text = p.read_text(encoding="utf-8")
            self.assertLessEqual(len(text), 750, f"{p.name}: {len(text)} characters, re-measure its tokens")
            for must in ('{"findings": []}', "exact_quote", '"line"', "JSON only"):
                self.assertIn(must, text, f"{p.name} lost {must}")


class Helpers(unittest.TestCase):
    def test_slices_cover_every_line_with_overlap(self):
        ranges = slice_lines(LINES, 180, 30)
        self.assertEqual(ranges[0][0], 1)
        self.assertEqual(ranges[-1][1], len(LINES))
        for (a1, b1), (a2, b2) in zip(ranges, ranges[1:]):
            self.assertEqual(b1 - a2 + 1, 30)

    def test_numbered_keeps_real_line_numbers(self):
        text = numbered(LINES, 151, 160)
        first = text.splitlines()[0]
        self.assertTrue(first.startswith("151| "))
        self.assertEqual(first[5:], LINES[150])

    def test_parse_json_object_accepts_fenced_reply(self):
        self.assertEqual(parse_json_object('```json\n{"findings": []}\n```'), {"findings": []})
        self.assertEqual(parse_json_object('Here: {"findings": []} done'), {"findings": []})
        with self.assertRaises((ValueError, json.JSONDecodeError)):
            parse_json_object("[1, 2]")


if __name__ == "__main__":
    unittest.main(verbosity=2)
