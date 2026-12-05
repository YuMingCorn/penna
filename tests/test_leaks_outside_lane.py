from __future__ import annotations

import asyncio
import gc
import sys
import textwrap
import warnings
from pathlib import Path

import pytest

from penna.tools.base import ToolContext
from penna.tools.bash import JobManager, _bash

MIB = 1024 * 1024


@pytest.mark.xfail(strict=True, reason="shell.collect keeps all of a foreground command's stdout in memory; "
                                       "src/penna/tools/shell.py is outside the leaks lane")
@pytest.mark.asyncio
async def test_foreground_bash_does_not_return_an_unbounded_amount_of_stdout(tmp_path: Path):
    script = tmp_path / "flood.py"
    script.write_text(textwrap.dedent(f"""
        import sys
        block = b"x" * 65536 + b"\\n"
        for _ in range({24 * MIB} // len(block) + 1):
            sys.stdout.buffer.write(block)
    """), encoding="utf-8")
    command = f'"{Path(sys.executable).as_posix()}" "{script.as_posix()}"'
    out = await _bash({"command": command, "timeout": 60}, ToolContext(workdir=tmp_path, agent_name="lead", jobs=JobManager()))
    assert len(out.content) <= 8 * MIB


class _SilentTree:
    def kill(self) -> None:
        pass


class _HungProcess:
    returncode = 0
    stdin = None
    stderr = None

    def __init__(self) -> None:
        self.stdout = asyncio.StreamReader()

    async def wait(self) -> int:
        return 0


@pytest.mark.xfail(strict=True, reason="shell.collect creates proc.wait() before it awaits the pipe reader, so a second "
                                       "cancel during cleanup leaves it never awaited; src/penna/tools/shell.py is outside "
                                       "the leaks lane")
@pytest.mark.asyncio
async def test_cancelling_twice_during_cleanup_leaves_no_coroutine_unawaited():
    from penna.tools.shell import collect

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        collecting = asyncio.create_task(collect(_HungProcess(), _SilentTree(), timeout=60))
        await asyncio.sleep(0.05)
        collecting.cancel()
        await asyncio.sleep(0.05)
        collecting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await collecting
        del collecting
        gc.collect()
    assert not [w for w in caught if "never awaited" in str(w.message)]
