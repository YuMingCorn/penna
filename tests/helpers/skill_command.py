"""Helpers moved out of tests/test_skill_command.py so other test files can import them
without depending on that file (a deleted test file must not break an importer)."""

from __future__ import annotations

from pathlib import Path

from penna.cli.app import amain
from penna.context.session import Session, sessions_dir

from tests.helpers.cov_cli_commands import _sse, _start_stub


BODY = "BODY-MARK：每次發版都要在 RELEASES.md 寫一行"


def _skill(layer_root: Path, folder: str, desc: str, body: str, name: str | None = None) -> Path:
    d = layer_root / ".penna" / "skills" / folder
    d.mkdir(parents=True, exist_ok=True)
    md = d / "SKILL.md"
    md.write_text(f"---\nname: {name or folder}\ndescription: {desc}\n---\n\n{body}", encoding="utf-8")
    return md


async def _single_shot(work: Path, prompt: str) -> tuple[int, Session]:
    routes = {("GET", "/v1/models"): (200, {"data": [{"id": "m"}]}),
              ("POST", "/v1/chat/completions"): (200, _sse("好"))}
    server, url, _hits = await _start_stub(routes)
    try:
        code = await amain(["-p", prompt, "--workdir", str(work), "--base-url", url, "--model", "m", "--trust"])
    finally:
        server.close()
        await server.wait_closed()
    files = sorted(sessions_dir(work).glob("*.jsonl"))
    assert len(files) == 1
    return code, Session.load(work, files[0].stem)
