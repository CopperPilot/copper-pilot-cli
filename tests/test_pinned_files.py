"""File access that no symbolic link can redirect, and compare-and-swap writes."""

from __future__ import annotations

import asyncio
import errno
import hashlib
import os
import subprocess
import sys
import tracemalloc
from pathlib import Path

import pytest

from copper_pilot_cli import deepagents_tools, pinned_files
from copper_pilot_cli.copper_config import paths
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
strict = pause == "strict"
if pause in {"impatient", "strict"}:
    pinned_files._WRITE_LOCK_SECONDS = 0.3
write = pinned_files._write_all
def slowly(descriptor, data):
    if pause == "yes":
        print("writing", flush=True)
        sys.stdin.readline()
    write(descriptor, data)
pinned_files._write_all = slowly
request = ToolRequest(
    tool_call_id="1", tool_name="write_file", if_match=digest or None,
    arguments={"file_path": "board.kicad_pcb", "content": text},
)
print("started", flush=True)
async def yes(_request):
    return True
broker = LocalToolBroker(Path(root), mode=ApprovalMode.YOLO, strict=strict, approve=yes)
result = asyncio.run(broker.execute(request))
print(result.get("code") or result.get("error") or "written", flush=True)
"""


@pytest.mark.parametrize("patience", ["patient", "plain", "impatient", "strict"])
async def test_two_processes_with_the_same_if_match_write_once(root: Path, patience: str) -> None:
    """Then it compares, if it has anything to compare. After a while it gives up."""
    target = root / "board.kicad_pcb"
    target.write_bytes(b"base")

    async def writer(text: str, pause: str) -> asyncio.subprocess.Process:
        digest = "" if pause == "plain" else sha(b"base")
        return await asyncio.create_subprocess_exec(
            *(sys.executable, "-c", _WRITER, str(root), text, digest, pause),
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
        waits = patience in {"patient", "plain"}
        if waits:
            await asyncio.sleep(0.7)  # it has written by now if nothing holds it
            assert target.read_bytes() == b"base", "others can still read the file"
        else:
            assert "another CopperPilot process is still writing" in await answer
            assert target.read_bytes() == b"base"
        assert first.stdin is not None
        first.stdin.write(b"\n")
        assert await line(first) == "written"
        if waits:
            expected = "written" if patience == "plain" else deepagents_tools.FILE_CHANGED_CODE
            assert await answer == expected
        assert target.read_bytes() == (b"two" if patience == "plain" else b"one")
    finally:
        for process in (first, second):
            if process is not None:
                if process.returncode is None:
                    process.kill()
                await process.wait()
    assert not list((paths().state / "writing").iterdir())


@posix_only
@pytest.mark.parametrize("tool", ["write_file", "edit_file", "write_binary_file", "delete"])
@pytest.mark.parametrize("strict", [False, True])
async def test_the_lock_of_another_program_is_none_of_our_business(
    root: Path, tool: str, strict: bool
) -> None:
    import fcntl

    async def approve(_request: ApprovalRequest) -> bool:
        return True

    target = root / "a.txt"
    target.write_bytes(b"base")
    broker = LocalToolBroker(root, mode=ApprovalMode.YOLO, strict=strict, approve=approve)
    with target.open("rb") as theirs:
        fcntl.flock(theirs, fcntl.LOCK_SH)
        result = await asyncio.wait_for(broker.execute(change_request(tool)), 5)
    assert not result.get("error")
    assert tool == "delete" if not target.exists() else target.read_bytes() == b"AAAA"


def change_request(tool: str) -> ToolRequest:
    arguments = {
        "write_file": {"content": "AAAA"},
        "edit_file": {"old_string": "base", "new_string": "AAAA"},
        "write_binary_file": {"data": "QUFBQQ=="},
        "delete": {},
    }[tool]
    return ToolRequest(
        tool_call_id="1",
        tool_name=tool,
        arguments={"file_path": "a.txt", **arguments},
        if_match=None if tool == "delete" else sha(b"base"),
    )


@pytest.mark.parametrize("broken", ["lock", "pin"])
@pytest.mark.parametrize("tool", ["write_file", "edit_file", "write_binary_file", "delete"])
async def test_auto_writes_where_a_file_cannot_be_locked_or_pinned(
    root: Path, monkeypatch: pytest.MonkeyPatch, tool: str, broken: str
) -> None:
    """Network folders and the like: then it is written as it always was."""

    def fail(*_args: object, **_kwargs: object) -> None:
        raise OSError(errno.ENOLCK if broken == "lock" else errno.EACCES, "no")

    monkeypatch.setattr(pinned_files, "_open_directory" if broken == "pin" else "file_lock", fail)
    (root / "a.txt").write_bytes(b"base")
    broker = LocalToolBroker(root, mode=ApprovalMode.YOLO)
    result = await broker.execute(change_request(tool))
    assert not result.get("error")
    if tool == "delete":
        assert not (root / "a.txt").exists()
        return
    assert result["content_sha256"] == sha(b"AAAA")
    assert (root / "a.txt").read_bytes() == b"AAAA"


@pytest.mark.parametrize("strict", [False, True])
@pytest.mark.parametrize("cas", [False, True])
@pytest.mark.parametrize("tool", ["write_file", "edit_file", "write_binary_file", "delete"])
async def test_no_write_while_another_process_writes(
    root: Path, monkeypatch: pytest.MonkeyPatch, tool: str, cas: bool, strict: bool
) -> None:
    monkeypatch.setattr(pinned_files, "_WRITE_LOCK_SECONDS", 0.1)

    async def approve(_request: ApprovalRequest) -> bool:
        return True

    (root / "a.txt").write_bytes(b"base")
    broker = LocalToolBroker(root, mode=ApprovalMode.YOLO, strict=strict, approve=approve)
    request = change_request(tool)
    if not cas:
        request.if_match = None
    with pinned_files.writing(root / "a.txt"):
        result = await broker.execute(request)
    assert "another CopperPilot process is still writing" in result["error"]
    assert (root / "a.txt").read_bytes() == b"base"
    assert not (await broker.execute(request.model_copy(update={"tool_call_id": "2"}))).get("error")


@pytest.mark.parametrize("tool", ["write_file", "edit_file", "write_binary_file", "delete"])
async def test_strict_does_not_write_without_a_lock(
    root: Path, monkeypatch: pytest.MonkeyPatch, tool: str
) -> None:
    async def approve(_request: ApprovalRequest) -> bool:
        return True

    def full(*_args: object, **_kwargs: object) -> None:
        raise OSError(errno.ENOSPC, "full")

    monkeypatch.setattr(pinned_files, "file_lock", full)
    (root / "a.txt").write_bytes(b"base")
    broker = LocalToolBroker(root, mode=ApprovalMode.YOLO, strict=True, approve=approve)
    result = await broker.execute(change_request(tool))
    assert "could not be reserved for this write" in result["error"]
    assert (root / "a.txt").read_bytes() == b"base"


def test_the_locks_of_killed_processes_are_removed(root: Path) -> None:
    script = """
import os, sys
from pathlib import Path
from copper_pilot_cli.pinned_files import writing
with writing(Path(sys.argv[1])):
    os._exit(0)
"""
    for name in ("one", "two"):
        subprocess.run([sys.executable, "-c", script, str(root / name)], check=True)  # noqa: S603
    folder = paths().state / "writing"
    assert len(list(folder.iterdir())) == 1, "the second one removed the first one's"
    with pinned_files.writing(root / "three"), pinned_files.writing(root / "four"):
        assert len(list(folder.iterdir())) == 2, "locks in use stay"
    assert not list(folder.iterdir())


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
