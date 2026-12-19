"""Permission rule dataclass and parser (zero internal dependencies)."""

from __future__ import annotations

import re
from dataclasses import dataclass, field

RULE_RX = re.compile(r"^\s*([A-Za-z_][\w.-]*)\s*(?:\((.*)\))?\s*$", re.S)


@dataclass(frozen=True)
class Rule:
    tool: str
    spec: str | None = None
    source: str = field(default="", compare=False)

    def __str__(self) -> str:
        return self.tool if self.spec is None else f"{self.tool}({self.spec})"

    def with_source_label(self) -> str:
        return f"{self}（來自 {self.source}）" if self.source else str(self)


def parse_rule(text: str, source: str = "") -> Rule:
    m = RULE_RX.match(text)
    if not m:
        raise ValueError(f"bad permission rule: {text!r}")
    spec = m.group(2)
    return Rule(m.group(1), spec.strip() if spec is not None and spec.strip() not in ("", "*") else None, source)
