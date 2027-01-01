"""A folder on the way to a file is swapped for a link while the file is used.

The swap is tried before every single line that runs, so no gap between a check and the
use of a path is left to luck.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from acp import RequestError
from deepagents.backends import filesystem

from copper_pilot_cli import approval_detail, copper_acp, guarded_backend, pinned_files
from copper_pilot_cli.agents import Provider
from copper_pilot_cli.agents.errors import AgentError
from copper_pilot_cli.agents.runtime import save_agent_plan, set_plan_status
from copper_pilot_cli.approval_detail import NotShowable, describe_action, is_still
from copper_pilot_cli.copper_protocol import ToolRequest
from copper_pilot_cli.copper_tools import (
    ApprovalMode,
    ApprovalRequest,
    LocalToolBroker,
    ToolRejected,
)
from copper_pilot_cli.guarded_backend import GuardedBackend
from copper_pilot_cli.pinned_files import Expected, WriteGuard, guarding

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="swaps folders in use")

WATCHED = {
    module.__file__ for module in (approval_detail, guarded_backend, pinned_files, filesystem)
}
BASE = b"overall_status: open\nbase\n"


class Scene:
    """``project/sub/deep`` with a file, and a twin of it outside the project."""

    def __init__(self, root: Path) -> None:
        self.root = root.resolve()
        self.project = self.root / "project"
        self.outside = self.root / "outside"
        self.swapped = False

    def reset(self) -> None:
        shutil.rmtree(self.project, ignore_errors=True)
        shutil.rmtree(self.outside, ignore_errors=True)
        self.swapped = False
        (self.project / "sub" / "deep").mkdir(parents=True)
        (self.project / "sub" / "deep" / "a.md").write_bytes(BASE)
        (self.outside / "deep").mkdir(parents=True)
        # Same content, so that comparing content alone cannot save the day.
        (self.outside / "deep" / "a.md").write_bytes(BASE)
        (self.outside / "deep" / "SECRET.md").write_bytes(b"base SECRET\n")
        (self.outside / "SECRET.md").write_bytes(b"base SECRET\n")

    def swap(self) -> None:
        (self.project / "sub").rename(self.project / "away")
        (self.project / "sub").symlink_to(self.outside)
        self.swapped = True

    def restore(self) -> None:
        (self.project / "sub").unlink()
        (self.project / "away").rename(self.project / "sub")

    def outside_now(self) -> dict[str, bytes | None]:
        return {
            str(path.relative_to(self.outside)): path.read_bytes() if path.is_file() else None
            for path in sorted(self.outside.rglob("*"))
        }


@pytest.fixture
def scene(tmp_path: Path) -> Scene:
    return Scene(tmp_path)


def at_every_line(
    scene: Scene,
    prepare: Callable[[], Callable[[], Any]],
    *,
    restore_after: int | None = None,
    step: int = 1,
) -> list[Any]:
    """Run the action once per line that it runs, with the swap just before that line."""
    results = []
    moment = 0
    while True:
        scene.reset()
        action = prepare()
        before = scene.outside_now()
        count = 0

        def trace(frame: Any, event: str, _arg: Any) -> Any:
            nonlocal count
            if frame.f_code.co_filename not in WATCHED:
                return None
            if event == "line":
                if count == moment:  # noqa: B023 - used inside this round only
                    scene.swap()
                elif restore_after and count == moment + restore_after:  # noqa: B023
                    scene.restore()
                count += 1
            return trace  # noqa: B023

        previous = sys.gettrace()
        sys.settrace(trace)
        try:
            result = action()
        except (OSError, NotShowable, ValueError) as exc:
            result = exc
        finally:
            sys.settrace(previous)
        assert scene.outside_now() == before, f"changed outside at line {moment}"
        assert "SECRET" not in repr(result), f"read outside at line {moment}"
        if not scene.swapped:
            assert not isinstance(result, Exception), result  # and it works undisturbed
            return results
        results.append(result)
        moment += step


def backend(scene: Scene) -> GuardedBackend:
    made = GuardedBackend(root_dir=scene.project, virtual_mode=True)
    made.pin_reads = True
    return made


def guarded(scene: Scene, tool: str, name: str) -> Callable[[], Any]:
    path = scene.project / "sub" / "deep" / name
    shown = f"/sub/deep/{name}"
    target = describe_action(
        scene.project, tool, {"file_path": str(path), "content": "x", "old_string": "base"}
    ).paths[0]
    files = backend(scene)

    def act() -> Any:
        guard = WriteGuard(
            path=path,
            expected=Expected(target.sha256),
            check=lambda parent: is_still(target, parent),
        )
        with guarding(guard):
            if tool == "delete":
                return files.delete(shown)
            if tool == "edit_file":
                return files.edit(shown, "base", "new")
            if tool == "write_binary_file":
                return files.upload_files([(shown, b"new")])
            return files.write(shown, "new")

    return act


@pytest.mark.parametrize("restore_after", [None, 3, 12])
@pytest.mark.parametrize(
    ("tool", "name"),
    [
        ("write_file", "a.md"),
        ("write_file", "new.md"),
        ("write_file", "more/folders/new.md"),
        ("edit_file", "a.md"),
        ("write_binary_file", "a.md"),
        ("write_binary_file", "new.bin"),
        ("delete", "a.md"),
        ("delete", ""),
    ],
)
def test_approved_changes_stay_in_the_project(
    scene: Scene, tool: str, name: str, restore_after: int | None
) -> None:
    results = at_every_line(scene, lambda: guarded(scene, tool, name), restore_after=restore_after)
    assert len(results) > 20


@pytest.mark.parametrize("restore_after", [None, 5])
@pytest.mark.parametrize(
    ("what", "ripgrep"),
    [("read", False), ("ls", False), ("glob", False)]
    + [(what, ripgrep) for what in ("grep", "grep_file", "context") for ripgrep in (True, False)],
)
def test_reads_stay_in_the_project(
    scene: Scene,
    monkeypatch: pytest.MonkeyPatch,
    what: str,
    ripgrep: bool,
    restore_after: int | None,
) -> None:
    if not ripgrep:
        monkeypatch.setattr(filesystem, "_resolve_ripgrep_path", lambda: None)
    elif shutil.which("rg") is None:
        pytest.skip("no ripgrep")

    def prepare() -> Callable[[], Any]:
        files = backend(scene)
        return {
            "read": lambda: files.read("/sub/deep/a.md"),
            "ls": lambda: files.ls("/sub/deep"),
            "glob": lambda: files.glob("*.md", "/sub/deep"),
            "grep": lambda: files.grep("base", "/sub/deep"),
            "grep_file": lambda: files.grep("base", "/sub/deep/a.md"),
            "context": lambda: files.grep("base", "/sub", context_lines=1),
        }[what]

    assert at_every_line(scene, prepare, restore_after=restore_after, step=9 if ripgrep else 1)


def test_the_picture_of_a_path_stays_in_the_project(scene: Scene) -> None:
    for name in ("a.md", ""):
        at_every_line(
            scene,
            lambda name=name: (
                lambda: approval_detail.path_state(
                    scene.project, scene.project / "sub" / "deep" / name, "read"
                )
            ),
        )


def test_pinned_reads_answer_like_ordinary_ones(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    (root / "a" / "b").mkdir(parents=True)
    (root / ".hidden").mkdir()
    for name in ("one.py", "a/two.py", "a/b/three.txt", ".hidden/four.py"):
        (root / name).write_text("import os\nneedle\nend\n", encoding="utf-8")
    (root / "a" / "link.py").symlink_to("two.py")
    (root / "a" / "out").symlink_to("/etc")
    (root / "a" / "loop").symlink_to("loop")
    plain, pinned = (GuardedBackend(root_dir=root, virtual_mode=True) for _ in range(2))
    pinned.pin_reads = True

    def outcome(read: Callable[[], Any]) -> Any:
        try:
            return read()
        except ValueError as exc:  # a path outside the project
            return str(exc)

    places = ("/", ".", "a", "/a/b", "/a/two.py", "/a/link.py", "/a/out", "/a/loop", "nothing")
    for place in places:
        read, expected = (outcome(lambda b=b: b.read(place)) for b in (pinned, plain))  # noqa: B023
        assert read == expected, place
        if place == "/a/out":
            assert "outside root directory" in read
            continue
        listed, expected = pinned.ls(place), plain.ls(place)
        assert listed.entries == expected.entries, place
        assert bool(listed.error) == bool(expected.error), place
        for pattern in ("*.py", "a/*.py", "**/*.txt", "../*"):
            assert pinned.glob(pattern, place) == plain.glob(pattern, place), (place, pattern)
        for options in ({}, {"glob": "*.py"}, {"context_lines": 1}, {"max_count": 1}):
            for engine in ("rg", None):
                with pytest.MonkeyPatch.context() as patch:
                    if engine is None:
                        patch.setattr(filesystem, "_resolve_ripgrep_path", lambda: None)
                    ours = pinned.grep("needle", place, **options)
                    theirs = plain.grep("needle", place, **options)
                if "max_count" not in options:
                    assert sorted(map(repr, ours.matches or [])) == sorted(
                        map(repr, theirs.matches or [])
                    ), (place, options)
                assert bool(ours.error) == bool(theirs.error), (place, options)
    assert pinned.glob("*.py") == plain.glob("*.py")
    assert not [
        name for name in os.listdir("/proc/self/fd") if str(root) in _link(f"/proc/self/fd/{name}")
    ]


def _link(path: str) -> str:
    try:
        return os.readlink(path)
    except OSError:
        return ""


@pytest.mark.parametrize("tool", ["write_file", "edit_file", "write_binary_file", "delete"])
@pytest.mark.parametrize("as_link", [True, False])
async def test_swap_while_the_user_is_asked(scene: Scene, tool: str, as_link: bool) -> None:
    scene.reset()

    async def approve(_request: ApprovalRequest) -> bool:
        if as_link:
            scene.swap()
        else:
            (scene.project / "sub").rename(scene.project / "away")
            (scene.project / "sub" / "deep").mkdir(parents=True)
            (scene.project / "sub" / "deep" / "a.md").write_bytes(b"something else")
        return True

    broker = LocalToolBroker(scene.project, mode=ApprovalMode.MANUAL, approve=approve, strict=True)
    before = scene.outside_now()
    arguments = {
        "write_file": {"content": "new"},
        "edit_file": {"old_string": "base", "new_string": "new"},
        "write_binary_file": {"data": "bmV3"},
        "delete": {},
    }[tool]
    with pytest.raises(ToolRejected, match="changed|moved"):
        await broker.execute(
            ToolRequest(
                tool_call_id="1",
                tool_name=tool,
                arguments={"file_path": "sub/deep/a.md", **arguments},
            )
        )
    assert scene.outside_now() == before
    assert (scene.project / "away" / "deep" / "a.md").read_bytes() == BASE
    if not as_link:
        kept = scene.project / "sub" / "deep" / "a.md"
        assert kept.read_bytes() == b"something else"


@pytest.mark.parametrize("kind", ["plan", "status", "attachment"])
def test_copperpilot_folder_swapped_around_its_check(
    scene: Scene, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    """Plans and images: the folder becomes a link right after any look at its path."""
    original = Path.resolve
    for moment in range(12):
        scene.reset()
        folder = scene.project / ".copperpilot"
        for top in (folder, scene.outside):
            for name in ("plans", "attachments"):
                (top / name).mkdir(parents=True)
            (top / "plans" / "p.plan.md").write_bytes(BASE)
        before = scene.outside_now()
        count = 0

        def resolve(path: Path, *args: Any, **kwargs: Any) -> Path:
            nonlocal count
            found = original(path, *args, **kwargs)
            if count == moment:  # noqa: B023 - used inside this round only
                folder.rename(scene.project / "away")  # noqa: B023
                folder.symlink_to(scene.outside)  # noqa: B023
            count += 1
            return found

        with monkeypatch.context() as patch:
            patch.setattr(Path, "resolve", resolve)
            try:
                if kind == "plan":
                    save_agent_plan(scene.project, "# A plan\n\ntext", Provider.CLAUDE)
                elif kind == "status":
                    set_plan_status(scene.project, ".copperpilot/plans/p.plan.md", "running")
                else:
                    copper_acp.save_attachments([(b"\x89PNG", "png")], scene.project)
            except (OSError, ValueError, RequestError, AgentError):
                pass
        assert scene.outside_now() == before, moment


def test_hash_helper_reads_an_open_file(scene: Scene) -> None:
    scene.reset()
    path = scene.project / "sub" / "deep" / "a.md"
    with (
        pinned_files.pinned_parent(path) as parent,
        pinned_files.opened(path, os.O_RDONLY, parent) as descriptor,
    ):
        assert pinned_files.sha256_of(descriptor) == hashlib.sha256(BASE).hexdigest()
