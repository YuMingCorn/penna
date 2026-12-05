from __future__ import annotations

import asyncio

import pytest

from penna.tools.shell import CAPTURE_LIMIT, collect


class _Tree:
    def kill(self) -> None:
        pass


class _FedProcess:
    returncode = 0
    stdin = None
    stderr = None

    def __init__(self, data: bytes) -> None:
        self.stdout = asyncio.StreamReader(limit=len(data) + 1)
        self.stdout.feed_data(data)
        self.stdout.feed_eof()

    async def wait(self) -> int:
        return 0


async def _collected(data: bytes) -> bytes:
    return (await collect(_FedProcess(data), _Tree(), timeout=30)).stdout


@pytest.mark.asyncio
@pytest.mark.parametrize("character", ["é", "世", "😀"])
@pytest.mark.parametrize("prefix", [b"", b"a", b"ab", b"abc"])
async def test_a_cut_inside_a_multi_byte_character_leaves_output_that_still_decodes_as_utf8(character, prefix):
    unit = character.encode("utf-8")
    repeats = CAPTURE_LIMIT * 2 // len(unit)
    stdout = await _collected(prefix + unit * repeats)
    text = stdout.decode("utf-8")
    assert "bytes omitted" in text
    assert "�" not in text
    assert text.endswith(character)
    assert text.startswith(prefix.decode("ascii") + character)


@pytest.mark.asyncio
async def test_the_omitted_byte_count_covers_every_byte_that_is_not_shown():
    data = b"a" + "世".encode("utf-8") * 600_000
    stdout = await _collected(data)
    head, marker, tail = stdout.decode("utf-8").partition("\n\n... [")
    omitted = int(marker and tail.split(" bytes omitted", 1)[0])
    shown = len(head.encode("utf-8")) + len(tail.split("] ...\n\n", 1)[1].encode("utf-8"))
    assert omitted + shown == len(data)


@pytest.mark.asyncio
async def test_output_under_the_limit_is_returned_byte_for_byte():
    data = "世界 hello\n".encode("utf-8") * 1000
    assert await _collected(data) == data


@pytest.mark.asyncio
async def test_output_that_is_not_utf8_is_still_capped():
    stdout = await _collected(b"\xa4\xa4" * CAPTURE_LIMIT)
    assert len(stdout) < CAPTURE_LIMIT + 100
    assert b"bytes omitted" in stdout
