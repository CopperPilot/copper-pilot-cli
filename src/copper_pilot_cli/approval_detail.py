"""What a strict approval shows, and the check that it still holds afterwards.

In the strict profile (``copper-pilot acp --approval manual``) the client decides
on every action, so a request must say exactly what will run: canonical paths, the
whole command, and the state of each target. Anything too big to show in full is
refused instead of shortened. ``changed_since`` compares the targets again right
before the action runs, so an answer never applies to something else.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import stat
import sys
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from copper_pilot_cli.pinned_files import (
    Chain,
    HeldFolders,
    folders_above,
    opened,
    pinned_parent,
    sha256_of,
)

MAX_COMMAND_BYTES = 64 * 1024
MAX_ARGUMENT_BYTES = 256 * 1024
MAX_PATHS = 200
MAX_DIRECTORY_ENTRIES = 20_000
# The hosted service waits ten minutes for a tool result; refuse before that, so
# that an action never runs after its turn is gone.
APPROVAL_TIMEOUT_SECONDS = 540.0

_ACTIONS = {
    "write_file": "write",
    "write_binary_file": "write",
    "edit_file": "edit",
    "delete": "delete",
    "execute": "execute",
    "read_file": "read",
    "read_binary_file": "read",
}
# The file content in a write; every other argument must fit ``MAX_ARGUMENT_BYTES``.
_CONTENT_ARGUMENTS = frozenset({"content", "data", "old_string", "new_string"})
_ACCESS = {"write": "write", "edit": "write", "delete": "delete", "read": "read"}


class NotShowable(ValueError):
    """The action cannot be shown to the user in full, so it must not run."""


@dataclass(frozen=True, slots=True)
class PathState:
    """One target of an action, as it was when the user was asked."""

    path: str
    requested: str
    access: str
    inside: bool
    state: str  # file, directory, missing or other
    sha256: str | None = None
    size: int | None = None
    # Directories only: names, sizes and times of everything below.
    tree: str | None = None
    # Not shown: the folders on the way to it. Another one under the same name makes it
    # another target.
    folders: Chain = ()


@dataclass(frozen=True, slots=True)
class ActionDetail:
    """One action, complete enough to decide on."""

    action: str
    tool: str
    cwd: str
    arguments: dict[str, Any]
    arguments_sha256: str
    arguments_bytes: int
    paths: tuple[PathState, ...] = ()
    command: str | None = None
    # False when another agent described its own action and nothing here can check it.
    exact: bool = True
    # Not shown: ``cwd`` and the folders above it.
    home: Chain = ()
    # All these folders, open until ``close``.
    held: HeldFolders | None = field(default=None, repr=False, compare=False)

    def close(self) -> None:
        if self.held is not None:
            self.held.close()


def resolve_target(workspace: Path, raw: str) -> Path:
    """The canonical absolute path ``raw`` names, with symbolic links followed."""
    candidate = Path(raw).expanduser()
    if not candidate.is_absolute():
        candidate = workspace / candidate
    return candidate.resolve(strict=False)


def _tree_fingerprint(root: Path, parent: int | None) -> str:
    """Of everything below ``root``; through the open folder ``parent`` if there is one."""
    digest = hashlib.sha256()
    entries = 0
    top = str(root) if parent is None else root.name
    if sys.platform == "win32" or parent is None:
        walk = ((current, dirs, files, None) for current, dirs, files in os.walk(top))
    else:
        walk = os.fwalk(top, dir_fd=parent)
    for current, dirs, files, folder in walk:
        dirs.sort()
        for name in sorted([*dirs, *files]):
            entries += 1
            if entries > MAX_DIRECTORY_ENTRIES:
                raise NotShowable(
                    f"{root} holds more than {MAX_DIRECTORY_ENTRIES:,} files; "
                    "delete smaller folders one at a time"
                )
            path = os.path.join(current, name)
            try:
                info = (
                    os.lstat(path)
                    if folder is None
                    else os.stat(name, dir_fd=folder, follow_symlinks=False)
                )
            except OSError:
                continue
            record = (os.path.relpath(path, top), info.st_mode, info.st_size, info.st_mtime_ns)
            digest.update(repr(record).encode("utf-8", "surrogatepass"))
    return digest.hexdigest()


def path_state(workspace: Path, raw: str, access: str) -> PathState:
    """Read the current state of one target."""
    try:
        path = resolve_target(workspace, raw)
    except (OSError, RuntimeError, ValueError) as exc:
        raise NotShowable(f"the path {raw!r} cannot be resolved") from exc
    try:
        found = PathState(
            path=str(path),
            requested=raw,
            access=access,
            inside=path.is_relative_to(workspace),
            state="missing",
            folders=folders_above(path),
        )
        try:
            with pinned_parent(path, within=found.folders) as parent:
                return _look(found, parent)
        except (FileNotFoundError, NotADirectoryError):
            return found
    except OSError as exc:
        raise NotShowable(f"{path} cannot be read") from exc


def _look(target: PathState, parent: int | None) -> PathState:
    """``target`` as it is now in the open folder ``parent`` (by its path on Windows)."""
    path = Path(target.path)
    target = replace(target, state="missing", sha256=None, size=None, tree=None)
    where = path if parent is None or path == path.parent else path.name
    try:
        info = os.stat(where, dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:
        return target
    if stat.S_ISDIR(info.st_mode):
        return replace(target, state="directory", tree=_tree_fingerprint(path, parent))
    if not stat.S_ISREG(info.st_mode):
        return replace(target, state="other")
    with opened(path, os.O_RDONLY, parent) as descriptor:
        return replace(target, state="file", sha256=sha256_of(descriptor), size=info.st_size)


def is_still(target: PathState, parent: int | None) -> bool:
    """Whether the open folder ``parent`` still holds what ``target`` showed."""
    try:
        return _look(target, parent) == target
    except (NotShowable, OSError):
        return False


def _encoded(arguments: dict[str, Any]) -> bytes:
    return json.dumps(
        arguments, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str
    ).encode("utf-8", "surrogatepass")


def describe_action(
    workspace: Path,
    tool: str,
    arguments: dict[str, Any],
    *,
    targets: Sequence[str] | None = None,
    exact: bool = True,
) -> ActionDetail:
    """Describe ``tool`` with ``arguments``; raises ``NotShowable`` when it does not fit.

    ``targets`` are the raw paths the action touches; by default the tool's own
    ``file_path``.
    """
    workspace = workspace.resolve()
    action = _ACTIONS.get(tool, "other")
    frozen = copy.deepcopy(arguments)
    encoded = _encoded(frozen)
    command: str | None = None
    if action == "execute":
        raw_command = frozen.get("command")
        if not isinstance(raw_command, str) or not raw_command.strip():
            raise NotShowable("it has no command")
        command = raw_command
        size = len(command.encode("utf-8", "surrogatepass"))
        if size > MAX_COMMAND_BYTES:
            raise NotShowable(
                f"the command is {size:,} bytes, over the limit of {MAX_COMMAND_BYTES:,} that can "
                "be shown for approval; write it to a script in the project and run that"
            )
    # A write's file content may be longer: it is shown shortened, with its hash.
    shown = (
        {key: value for key, value in frozen.items() if key not in _CONTENT_ARGUMENTS}
        if action in {"write", "edit"}
        else frozen
    )
    shown_bytes = len(encoded) if shown == frozen else len(_encoded(shown))
    if shown_bytes > MAX_ARGUMENT_BYTES:
        raise NotShowable(
            f"its arguments are {shown_bytes:,} bytes, over the limit of "
            f"{MAX_ARGUMENT_BYTES:,} that can be shown for approval"
        )
    if targets is None:
        raw = frozen.get("file_path")
        targets = [raw] if action in _ACCESS and isinstance(raw, str) and raw else []
        if action in _ACCESS and not targets:
            raise NotShowable("it names no file")
    if len(targets) > MAX_PATHS:
        raise NotShowable(
            f"it touches {len(targets)} files, over the limit of {MAX_PATHS} that can be shown "
            "for approval; split it up"
        )
    access = _ACCESS.get(action, "write")
    states = tuple(path_state(workspace, raw, access) for raw in targets)
    try:
        home = folders_above(workspace / "_")
        held = HeldFolders([home, *(item.folders for item in states)])
    except OSError as exc:
        raise NotShowable(f"its folders cannot be held open ({exc.strerror or exc})") from exc
    return ActionDetail(
        action=action,
        tool=tool,
        cwd=str(workspace),
        arguments=frozen,
        arguments_sha256=hashlib.sha256(encoded).hexdigest(),
        arguments_bytes=len(encoded),
        paths=states,
        command=command,
        exact=exact,
        home=home,
        held=held,
    )


def changed_since(workspace: Path, detail: ActionDetail) -> str | None:
    """The first target that is no longer what ``detail`` showed, or None."""
    home = Path(detail.cwd)
    try:
        same = str(workspace.resolve()) == detail.cwd and folders_above(home / "_") == detail.home
    except OSError:
        same = False
    if not same:
        return detail.cwd
    for before in detail.paths:
        try:
            now = path_state(Path(detail.cwd), before.requested, before.access)
        except NotShowable:
            return before.path
        if now != before:
            return before.path
    return None


__all__ = [
    "APPROVAL_TIMEOUT_SECONDS",
    "MAX_ARGUMENT_BYTES",
    "MAX_COMMAND_BYTES",
    "MAX_PATHS",
    "ActionDetail",
    "NotShowable",
    "PathState",
    "changed_since",
    "describe_action",
    "is_still",
    "path_state",
    "resolve_target",
]
