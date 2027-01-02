"""An edit keeps the line ends of the file, and a write is the bytes that were sent."""

from __future__ import annotations

import base64
import random
import re
from pathlib import Path
from typing import Any

import pytest
from deepagents.backends.utils import perform_string_replacement

from copper_pilot_cli.copper_protocol import ToolRequest
from copper_pilot_cli.copper_tools import ApprovalMode, ApprovalRequest, LocalToolBroker
from copper_pilot_cli.deepagents_tools import file_sha256
from copper_pilot_cli.guarded_backend import _replace_text

BOARD = b'(kicad_sch\r\n  (symbol "R1"\r\n    (value "1k")\r\n  )\r\n)\r\n'


@pytest.fixture(params=["auto", "if_match", "strict"])
def change(request: pytest.FixtureRequest, tmp_path: Path) -> Any:
    """Runs one tool on ``board.kicad_sch`` and returns what is in the file then."""
    path = tmp_path / "board.kicad_sch"

    async def approve(_request: ApprovalRequest) -> bool:
        return True

    async def run(tool: str, before: bytes | None, **arguments: Any) -> bytes:
        if before is not None:
            path.write_bytes(before)
        strict = request.param == "strict"
        broker = LocalToolBroker(tmp_path, mode=ApprovalMode.YOLO, strict=strict, approve=approve)
        call = ToolRequest(
            tool_call_id="1",
            tool_name=tool,
            arguments={"file_path": path.name, **arguments},
            if_match=file_sha256(path) if request.param == "if_match" else None,
        )
        result = await broker.execute(call)
        assert not result.get("error"), result
        return path.read_bytes()

    return run


def edit(old: str, new: str, **more: Any) -> dict[str, Any]:
    return {"old_string": old, "new_string": new, **more}


@pytest.mark.parametrize("ends", ["\n", "\r\n"])
async def test_an_edit_changes_only_its_lines(change: Any, ends: str) -> None:
    old, new = ('"R1"\n    (value "1k")'.replace("\n", ends), '"R1"\n    (value "2k")')
    assert await change("edit_file", BOARD, **edit(old, new.replace("\n", ends))) == (
        BOARD.replace(b"1k", b"2k")
    )


@pytest.mark.parametrize(
    ("before", "old", "new", "after"),
    [
        # Lines are added and removed.
        ("a\r\nb\r\n", "b", "b\nc\nd", "a\r\nb\r\nc\r\nd\r\n"),
        ("a\r\nb", "b", "b\nc", "a\r\nb\r\nc"),
        ("a\r\nb\r\nc\r\n", "a\nb\n", "", "c\r\n"),
        # Mixed: what was not touched stays, also between two lines that change.
        ("a\r\nb\nc\r\nd\n", "c", "C", "a\r\nb\nC\r\nd\n"),
        ("a\r\nb\nc\r\nd\n", "a\nb\nc\nd", "A\nb\nc\nD", "A\r\nb\nc\r\nD\n"),
        ("a\r\nb\nc\r\nd\n", "a\nb\nc\n", "a\nx\ny\nb\nc\n", "a\r\nx\r\ny\r\nb\nc\r\nd\n"),
        ("a\nb\r\nc\n", "b", "b\nB", "a\nb\r\nB\r\nc\n"),
        ("a\rb\r\r\nc", "c", "d", "a\rb\r\r\nd"),
        # Files with LF, and new text with CRLF in them, as before.
        ("a\nb\n", "a\r\nb", "x\r\ny", "x\ny\n"),
        ("a", "a", "x\r\ny", "x\ny"),
    ],
)
async def test_line_ends_of_an_edit(
    change: Any, before: str, old: str, new: str, after: str
) -> None:
    assert await change("edit_file", before.encode(), **edit(old, new)) == after.encode()


async def test_every_replacement_has_the_line_ends_of_its_place(change: Any) -> None:
    before = b"pad\r\nend\r\nx\npad\nend\n\r\npad\r\nend"
    after = b"PAD\r\n1\r\nend\r\nx\nPAD\n1\nend\n\r\nPAD\r\n1\r\nend"
    changed = edit("pad\nend", "PAD\n1\nend", replace_all=True)
    assert await change("edit_file", before, **changed) == after


@pytest.mark.parametrize("before", [BOARD, None])
@pytest.mark.parametrize("sent", [BOARD, BOARD.replace(b"\r\n", b"\n"), b"a\r\nb\nc\r"])
async def test_a_write_is_what_was_sent(change: Any, before: bytes | None, sent: bytes) -> None:
    """The service puts back CRLF itself where a file had it."""
    assert await change("write_file", before, content=sent.decode()) == sent
    data = base64.b64encode(sent).decode()
    assert await change("write_binary_file", before, data=data) == sent


def test_random_edits_differ_from_deep_agents_only_in_line_ends() -> None:
    rng = random.Random(1)  # noqa: S311
    for _ in range(3_000):
        ends = rng.choice([["\r\n"], ["\r\n", "\n"], ["\r\n", "\n", "\r"]])
        content = "".join(rng.choice("ab") + rng.choice([*ends, ""]) for _ in range(12))
        flat = content.replace("\r\n", "\n").replace("\r", "\n")
        start = rng.randrange(len(flat))
        old = flat[start : start + rng.randint(1, 8)]
        new = "".join(rng.choice("ab\n") for _ in range(rng.randint(0, 6)))
        every = rng.random() < 0.5
        expected = perform_string_replacement(flat, old, new, every)
        found = _replace_text(content, old, new, every)
        if isinstance(expected, str):
            assert found == expected
            continue
        text, count = found
        assert (text.replace("\r\n", "\n").replace("\r", "\n"), count) == expected
        if ends == ["\r\n"] and "\n" in flat:
            assert text == expected[0].replace("\n", "\r\n")
        if count == 1 and flat.find(old) == start:  # the rest is untouched
            before = re.match(rf"(?:\r\n|[^\r]|\r){{{start}}}", content)
            assert before is not None and text.startswith(before[0])
