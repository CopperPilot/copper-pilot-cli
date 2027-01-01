"""File access that no symbolic link can redirect, and compare-and-swap writes."""

from __future__ import annotations

import asyncio
import hashlib
import os
from pathlib import Path

import pytest

from copper_pilot_cli import deepagents_tools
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
