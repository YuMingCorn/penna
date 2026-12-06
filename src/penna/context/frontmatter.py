from __future__ import annotations

import re


def parse_simple_frontmatter(text: str) -> dict[str, str]:
    if not text.startswith("---"):
        return {}
    end = text.find("\n---", 3)
    if end == -1:
        return {}
    data: dict[str, str] = {}
    key, buf, block = None, [], False
    for line in text[3:end].splitlines():
        m = re.match(r"^([A-Za-z_][\w-]*)\s*:\s*(.*)$", line)
        if m and not line.startswith((" ", "\t")):
            if key:
                data[key] = " ".join(buf).strip()
            key, val = m.group(1), m.group(2).strip()
            block = val in (">", "|", ">-", "|-")
            buf = [] if block else [val.strip("\"'")]
        elif key and (block or line.startswith((" ", "\t", "- "))):
            buf.append(line.strip())
    if key:
        data[key] = " ".join(buf).strip()
    return data


def strip_frontmatter(text: str) -> str:
    if text.startswith("---"):
        end = text.find("\n---", 3)
        if end != -1:
            return text[end + 4:].lstrip("\n")
    return text
