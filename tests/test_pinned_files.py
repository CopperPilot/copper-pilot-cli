"""File access that no symbolic link can redirect, and compare-and-swap writes."""

from __future__ import annotations

import asyncio
import errno
import hashlib
import os
import sys
import tracemalloc
from pathlib import Path

import pytest

from copper_pilot_cli import deepagents_tools, pinned_files
from copper_pilot_cli.copper_protocol import ToolRequest
from copper_pilot_cli.copper_tools import ApprovalMode, ApprovalRequest, LocalToolBroker
from copper_pilot_cli.pinned_files import (
    Expected,
    TargetChanged,
    TargetMoved,
    create_file,
    read_bytes,
    remove,
    replace_file,
)

posix_only = pytest.mark.skipif(os.name == "nt", reason="needs symbolic links")


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@pytest.fixture
def root(tmp_path: Path) -> Path:
    return tmp_path.resolve()


def test_create_replace_remove(root: Path) -> None:
    path = root / "a" / "b" / "c.txt"
    create_file(path, b"one")
    with pytest.raises(FileExistsError):
        create_file(path, b"two")
    with pytest.raises(TargetChanged):
        replace_file(path, Expected(sha(b"other")), lambda _old: b"two")
    with pytest.raises(TargetChanged):
        replace_file(path, Expected(None), lambda _old: b"two")
    assert read_bytes(path) == b"one"
    assert replace_file(path, Expected(sha(b"one")), lambda old: old[:1]) == b"o"
    assert path.read_bytes() == b"o"
    replace_file(root / "new.txt", Expected(None), lambda _old: b"new")
    with pytest.raises(TargetChanged):
        remove(root / "a", lambda _folder: False)
    remove(root / "a")
    remove(root / "new.txt")
    assert list(root.iterdir()) == []
    with pytest.raises(FileNotFoundError):
        read_bytes(path)
    with pytest.raises(TargetChanged):
        replace_file(path, Expected(sha(b"o")), lambda old: old)


@posix_only
def test_links_are_refused(root: Path) -> None:
    (root / "real").mkdir()
    (root / "real" / "a.txt").write_bytes(b"x")
    (root / "folder").symlink_to(root / "real")
    (root / "real" / "link.txt").symlink_to("a.txt")
    (root / "real" / "dangling.txt").symlink_to(root / "elsewhere.txt")
    for path in (root / "folder" / "a.txt", root / "real" / "link.txt"):
        with pytest.raises(TargetMoved):
            read_bytes(path)
        with pytest.raises(TargetMoved):
            replace_file(path, Expected(sha(b"x")), lambda _old: b"y")
        with pytest.raises(TargetMoved):
            remove(path)
    with pytest.raises(TargetMoved):
        create_file(root / "folder" / "new" / "b.txt", b"x")
    with pytest.raises(FileExistsError):
        create_file(root / "real" / "dangling.txt", b"x")
    assert not (root / "elsewhere.txt").exists()
    assert (root / "real" / "a.txt").read_bytes() == b"x"


@posix_only
def test_a_pipe_is_not_waited_for(root: Path) -> None:
    os.mkfifo(root / "pipe")
    with pytest.raises(TargetMoved):
        read_bytes(root / "pipe")


@pytest.mark.parametrize("separate", [False, True])
@pytest.mark.parametrize("tool", ["write_file", "edit_file", "write_binary_file"])
async def test_only_one_of_two_writes_with_the_same_if_match_wins(
    root: Path, tool: str, separate: bool
) -> None:
    target = root / "notes.md"
    target.write_bytes(b"base")
    both_asked = asyncio.Barrier(2)

    async def approve(_request: ApprovalRequest) -> bool:
        return True

    async def authorized(self: LocalToolBroker, *_args: object, **_kwargs: object) -> None:
        await both_asked.wait()  # both are past every check made before the write

    brokers = [
        LocalToolBroker(root, mode=ApprovalMode.MANUAL, approve=approve)
        for _ in range(2 if separate else 1)
    ]

    def request(text: str) -> ToolRequest:
        arguments = {
            "write_file": {"content": text},
            "edit_file": {"old_string": "base", "new_string": text},
            "write_binary_file": {"data": {"AAAA": "QUFBQQ==", "BBBB": "QkJCQg=="}[text]},
        }[tool]
        return ToolRequest(
            tool_call_id=text,
            tool_name=tool,
            arguments={"file_path": "notes.md", **arguments},
            if_match=sha(b"base"),
        )

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(LocalToolBroker, "_authorized", authorized)
        results = await asyncio.gather(
            brokers[0].execute(request("AAAA")), brokers[-1].execute(request("BBBB"))
        )
    refused = [item for item in results if item.get("error")]
    written = [item for item in results if not item.get("error")]
    assert [item["code"] for item in refused] == [deepagents_tools.FILE_CHANGED_CODE]
    assert [item["content_sha256"] for item in written] == [sha(target.read_bytes())]


async def test_outside_file_is_not_read_for_if_match(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The answer must not tell whether a file outside the project has some content."""
    workspace = root / "board"
    workspace.mkdir()
    secret = root / "secret.txt"
    secret.write_bytes(b"private")
    read: list[Path] = []
    monkeypatch.setattr(
        deepagents_tools, "file_sha256", lambda path: read.append(path) or sha(b"private")
    )
    for strict in (False, True):
        broker = LocalToolBroker(workspace, mode=ApprovalMode.YOLO, strict=strict)
        for digest in (sha(b"private"), "0" * 64):
            with pytest.raises(deepagents_tools.ToolRejected, match="outside the workspace"):
                await broker.execute(
                    ToolRequest(
                        tool_call_id=digest,
                        tool_name="write_file",
                        arguments={"file_path": str(secret), "content": "x"},
                        if_match=digest,
                    )
                )
    assert read == []
    assert secret.read_bytes() == b"private"


async def test_guarded_edit_matches_the_ordinary_edit(root: Path) -> None:
    """Same result and messages with and without ``if_match``."""
    broker = LocalToolBroker(root, mode=ApprovalMode.YOLO)
    content = b"one\r\ntwo two\r\nlast"
    for old, new, replace_all in (
        ("one\r\n", "ONE\n", False),
        ("two", "2", False),
        ("two", "2", True),
        ("missing", "x", False),
        ("last\n", "x", False),
    ):
        outcomes = []
        for if_match in (None, sha(content)):
            (root / "a.txt").write_bytes(content)
            result = await broker.execute(
                ToolRequest(
                    tool_call_id="e",
                    tool_name="edit_file",
                    arguments={
                        "file_path": "a.txt",
                        "old_string": old,
                        "new_string": new,
                        "replace_all": replace_all,
                    },
                    if_match=if_match,
                ),
                replay=False,
            )
            outcomes.append((result, (root / "a.txt").read_bytes()))
        assert outcomes[0] == outcomes[1]


_WRITER = """
import asyncio, sys
from pathlib import Path
from copper_pilot_cli import pinned_files
from copper_pilot_cli.copper_protocol import ToolRequest
from copper_pilot_cli.copper_tools import ApprovalMode, LocalToolBroker
root, text, digest, pause = sys.argv[1:]
if pause == "impatient":
    pinned_files._FILE_LOCK_SECONDS = 0.3
write = pinned_files._write_all
def slowly(descriptor, data):
    if pause == "yes":
        print("writing", flush=True)
        sys.stdin.readline()
    write(descriptor, data)
pinned_files._write_all = slowly
request = ToolRequest(
    tool_call_id="1", tool_name="write_file", if_match=digest,
    arguments={"file_path": "board.kicad_pcb", "content": text},
)
print("started", flush=True)
broker = LocalToolBroker(Path(root), mode=ApprovalMode.YOLO)
result = asyncio.run(broker.execute(request))
print(result.get("code") or result.get("error") or "written", flush=True)
"""


@pytest.mark.parametrize("patience", ["patient", "impatient"])
async def test_two_processes_with_the_same_if_match_write_once(root: Path, patience: str) -> None:
    """The second one compares only after the first has written, or gives up; it never writes."""
    target = root / "board.kicad_pcb"
    target.write_bytes(b"base")

    async def writer(text: str, pause: str) -> asyncio.subprocess.Process:
        return await asyncio.create_subprocess_exec(
            *(sys.executable, "-c", _WRITER, str(root), text, sha(b"base"), pause),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
        )

    async def line(process: asyncio.subprocess.Process) -> str:
        assert process.stdout is not None
        return (await asyncio.wait_for(process.stdout.readline(), 30)).decode().strip()

    first = await writer("one", "yes")
    second = None
    try:
        assert [await line(first), await line(first)] == ["started", "writing"]
        second = await writer("two", patience)
        assert await line(second) == "started"
        answer = asyncio.create_task(line(second))
        await asyncio.sleep(0.7)  # it has compared by now if nothing holds it
        assert target.read_bytes() == b"base", "others can still read the file"
        if patience == "impatient":
            assert "is being written by another CopperPilot process" in await answer
        assert first.stdin is not None
        first.stdin.write(b"\n")
        assert await line(first) == "written"
        if patience == "patient":
            assert await answer == deepagents_tools.FILE_CHANGED_CODE
        assert target.read_bytes() == b"one"
    finally:
        for process in (first, second):
            if process is not None:
                if process.returncode is None:
                    process.kill()
                await process.wait()
    assert target.read_bytes() == b"one"


@pytest.mark.parametrize("broken", ["lock", "pin", "held"])
@pytest.mark.parametrize("tool", ["write_file", "edit_file", "write_binary_file"])
async def test_auto_writes_where_a_file_cannot_be_locked_or_pinned(
    root: Path, monkeypatch: pytest.MonkeyPatch, tool: str, broken: str
) -> None:
    """Network folders and the like: then it is written as it always was.

    Not when another CopperPilot process is writing it: that would undo its work.
    """

    def fail(*_args: object, **_kwargs: object) -> None:
        raise {
            "lock": OSError(errno.ENOLCK, "no locks"),
            "held": pinned_files.TargetBusy("x"),
            "pin": PermissionError(errno.EACCES, "no"),
        }[broken]

    hook = {"lock": "_lock_now", "held": "_locked", "pin": "_open_directory"}[broken]
    monkeypatch.setattr(pinned_files, hook, fail)
    (root / "a.txt").write_bytes(b"base")
    arguments = {
        "write_file": {"content": "AAAA"},
        "edit_file": {"old_string": "base", "new_string": "AAAA"},
        "write_binary_file": {"data": "QUFBQQ=="},
    }[tool]
    broker = LocalToolBroker(root, mode=ApprovalMode.YOLO)
    result = await broker.execute(
        ToolRequest(
            tool_call_id="1",
            tool_name=tool,
            arguments={"file_path": "a.txt", **arguments},
            if_match=sha(b"base"),
        )
    )
    if broken == "held":
        assert "another CopperPilot process; nothing was done" in result["error"]
        assert (root / "a.txt").read_bytes() == b"base"
        return
    assert not result.get("error") and result["content_sha256"] == sha(b"AAAA")
    assert (root / "a.txt").read_bytes() == b"AAAA"


@pytest.mark.parametrize("act", ["hash", "write"])
def test_a_big_board_is_hashed_in_pieces(root: Path, act: str) -> None:
    file = root / "large.kicad_pcb"
    with file.open("wb") as handle:
        handle.truncate(12 * 1024**2)
    digest = deepagents_tools.file_sha256(file)
    tracemalloc.start()
    try:
        if act == "hash":
            assert deepagents_tools.file_sha256(file) == digest
        else:
            replace_file(file, Expected(digest), b"new")
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert peak < 4 * 1024**2
