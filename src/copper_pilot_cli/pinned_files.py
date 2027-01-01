"""File access that cannot be redirected by a symbolic link.

A path is checked first and used later. In between, another program can put a link in
its place, or in the place of one of its folders. These helpers take a *canonical*
path (``Path.resolve()``), which has no links in it, and refuse to follow any: a link
found now was put there after the check.

- Linux and other POSIX systems: every folder is opened from the root down without
  following links, and the file is opened relative to the last one.
- macOS: ``O_NOFOLLOW_ANY`` does the same in one call.
- Windows: the file is opened first and its path is resolved again while it is open.
  An open file keeps its folders from being renamed, so the answer stays true.
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import shutil
import stat
import sys
import threading
import time
from collections.abc import Callable, Generator
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path

# One writer at a time in this process, so that "compare, then write" is one step for
# every broker. Other CopperPilot processes are held off by a lock on the open file, and
# other programs are caught by comparing on the open file.
WRITE_LOCK = threading.RLock()
# A write takes milliseconds; whoever holds the file longer hangs.
_FILE_LOCK_SECONDS = 10.0

_WINDOWS = os.name == "nt"
_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_NOFOLLOW_ANY = getattr(os, "O_NOFOLLOW_ANY", 0)
# O_PATH also opens folders that may be entered but not listed.
_DIRECTORY = getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_PATH", 0) | _NOFOLLOW
_BINARY = getattr(os, "O_BINARY", 0)
# Never wait for the other end of a pipe.
_NONBLOCK = getattr(os, "O_NONBLOCK", 0)
_CHUNK = 1024 * 1024


class TargetMoved(OSError):
    """The path no longer leads where it did when it was checked."""

    def __init__(self, path: Path | str) -> None:
        super().__init__(f"{path} was replaced or now goes through a link; nothing was done")


class TargetBusy(OSError):
    """Another CopperPilot process holds the file."""

    def __init__(self, path: Path | str) -> None:
        super().__init__(f"{path} is being written by another CopperPilot process")


class TargetChanged(OSError):
    """The file is not the one the caller expected."""

    def __init__(self, path: Path | str) -> None:
        super().__init__(f"{path} changed since it was read; nothing was done")


@dataclass(frozen=True, slots=True)
class Folder:
    """The deepest folder that exists on the way to a target, and which one it is."""

    path: str
    device: int
    inode: int


@dataclass(frozen=True, slots=True)
class Expected:
    """What a file must still be when it is opened for writing."""

    sha256: str | None  # None: there is no file yet
    # Where it was when somebody decided on the write; None: wherever the path leads.
    folder: Folder | None = None


@dataclass(slots=True)
class WriteGuard:
    """What one write may touch, and how it went."""

    # The canonical target that was approved; None: resolve the path again, and where the
    # file cannot be pinned or locked, write like Deep Agents does.
    path: Path | None = None
    expected: Expected | None = None
    # Deletes: whether the target is still what was approved, looked at through the
    # pinned folder (None on Windows).
    check: Callable[[int | None], bool] | None = None
    # Set by the backend: why nothing was done, and the sha256 of what was written.
    failure: OSError | None = None
    digest: str | None = None


_GUARD: ContextVar[WriteGuard | None] = ContextVar("write_guard", default=None)


@contextlib.contextmanager
def guarding(guard: WriteGuard) -> Generator[WriteGuard]:
    token = _GUARD.set(guard)
    try:
        yield guard
    finally:
        _GUARD.reset(token)


def current_guard() -> WriteGuard | None:
    return _GUARD.get()


def still_canonical(path: Path) -> bool:
    try:
        return os.path.normcase(os.path.realpath(path)) == os.path.normcase(path)
    except OSError:
        return False


def _open_directory(path: Path) -> int:
    """A descriptor of ``path`` without following any link (POSIX)."""
    if _NOFOLLOW_ANY:
        return os.open(path, (_DIRECTORY & ~_NOFOLLOW) | _NOFOLLOW_ANY)
    parts = path.parts
    current = os.open(parts[0], _DIRECTORY & ~_NOFOLLOW)
    for part in parts[1:]:
        try:
            following = os.open(part, _DIRECTORY, dir_fd=current)
        finally:
            os.close(current)
        current = following
    return current


def nearest_folder(path: Path, parent: int | None = None) -> Folder:
    """The deepest existing folder above ``path``; ``parent`` is its open folder, if any."""
    folder = path.parent
    if parent is not None:
        info = os.fstat(parent)
        return Folder(str(folder), info.st_dev, info.st_ino)
    while True:
        try:
            info = os.lstat(folder)
        except FileNotFoundError:
            folder = folder.parent
            continue
        return Folder(str(folder), info.st_dev, info.st_ino)


@contextlib.contextmanager
def pinned_parent(
    path: Path, *, create: bool = False, within: Folder | None = None
) -> Generator[int | None]:
    """The folder of ``path``, pinned; None on Windows, where there are no descriptors.

    ``within``: what ``nearest_folder`` said before; nothing is created anywhere else.
    """
    if not path.is_absolute():
        raise ValueError("a canonical absolute path is needed")
    folder = path.parent
    missing: list[str] = []
    if _WINDOWS:
        if create:
            existing = folder
            while not os.path.lexists(existing):
                existing = existing.parent
            if not still_canonical(existing) or within not in {None, nearest_folder(path)}:
                raise TargetMoved(folder)
            folder.mkdir(parents=True, exist_ok=True)
        if folder.exists() and not still_canonical(folder):
            raise TargetMoved(folder)
        if not create and within not in {None, nearest_folder(path)}:
            raise TargetMoved(folder)
        yield None
        return
    while True:
        try:
            descriptor = _open_directory(folder)
            break
        except FileNotFoundError:
            if not create:
                raise
            missing.append(folder.name)
            folder = folder.parent
        except OSError as exc:
            # A link gives ELOOP or ENOTDIR; say what it means.
            if not still_canonical(folder):
                raise TargetMoved(folder) from exc
            raise
    try:
        if within not in {None, nearest_folder(folder / "_", descriptor)}:
            raise TargetMoved(folder)
        if missing:
            _confirm(folder / missing[-1], descriptor)
        for name in reversed(missing):
            with contextlib.suppress(FileExistsError):
                os.mkdir(name, dir_fd=descriptor)
            try:
                following = os.open(name, _DIRECTORY, dir_fd=descriptor)
            except OSError as exc:  # somebody put a link there just now
                raise TargetMoved(path) from exc
            os.close(descriptor)
            descriptor = following
        yield descriptor
    finally:
        os.close(descriptor)


def _confirm(path: Path, parent: int | None, descriptor: int | None = None) -> None:
    """Raise when the pinned folder, or the open file in it, is not at ``path`` any more.

    A folder can be renamed while it is open. Call this last before changing anything.
    """
    if parent is None:
        if not still_canonical(path.parent):
            raise TargetMoved(path)
        return
    try:
        now = _open_directory(path.parent)
        try:
            same = os.path.samestat(os.fstat(now), os.fstat(parent))
        finally:
            os.close(now)
        if same and descriptor is not None:
            named = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
            same = os.path.samestat(named, os.fstat(descriptor))
    except OSError as exc:
        raise TargetMoved(path) from exc
    if not same:
        raise TargetMoved(path)


@contextlib.contextmanager
def opened(path: Path, flags: int, parent: int | None) -> Generator[int]:
    """Open the last part of ``path``; it must be a regular file and no link."""
    if parent is not None:
        descriptor = os.open(path.name, flags | _NOFOLLOW | _NONBLOCK, 0o644, dir_fd=parent)
    else:
        descriptor = os.open(path, flags | _BINARY, 0o644)
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise TargetMoved(path)
        if parent is None and not still_canonical(path):
            raise TargetMoved(path)
        yield descriptor
    finally:
        os.close(descriptor)


def _read_all(descriptor: int) -> bytes:
    os.lseek(descriptor, 0, os.SEEK_SET)
    with open(descriptor, "rb", buffering=0, closefd=False) as handle:
        return handle.readall()


@contextlib.contextmanager
def _locked(descriptor: int, path: Path) -> Generator[None]:
    """Hold an open file against the writes of other CopperPilot processes.

    The lock is on the file itself, so that nothing is left in the project, and other
    programs do not notice it. Without one (some network folders) the write goes on: the
    comparison on the open file still catches all but the same instant.
    """
    deadline = time.monotonic() + _FILE_LOCK_SECONDS
    held = False
    while not held:
        try:
            _lock_now(descriptor)
            held = True
        except _TAKEN as exc:
            if time.monotonic() >= deadline:
                raise TargetBusy(path) from exc
            time.sleep(0.01)
        except OSError:
            break
    try:
        yield
    finally:
        if held:
            with contextlib.suppress(OSError):
                _unlock(descriptor)


if sys.platform == "win32":
    import msvcrt

    # Locks on Windows stop every other program from reading what is locked, so take a
    # byte that no design file reaches.
    _LOCK_BYTE = 0x7FFF_FFF0
    _TAKEN: type[OSError] = PermissionError

    def _lock_now(descriptor: int) -> None:
        os.lseek(descriptor, _LOCK_BYTE, os.SEEK_SET)
        msvcrt.locking(descriptor, msvcrt.LK_NBLCK, 1)

    def _unlock(descriptor: int) -> None:
        os.lseek(descriptor, _LOCK_BYTE, os.SEEK_SET)
        msvcrt.locking(descriptor, msvcrt.LK_UNLCK, 1)

else:
    import fcntl

    _TAKEN: type[OSError] = BlockingIOError

    def _lock_now(descriptor: int) -> None:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def _unlock(descriptor: int) -> None:
        fcntl.flock(descriptor, fcntl.LOCK_UN)


def _write_all(descriptor: int, data: bytes) -> None:
    os.lseek(descriptor, 0, os.SEEK_SET)
    view = memoryview(data)
    while view:
        view = view[os.write(descriptor, view) :]
    os.ftruncate(descriptor, len(data))


def _raise_for_link(path: Path, exc: OSError) -> None:
    """Turn the system's error for a link into ``TargetMoved``."""
    if isinstance(exc, (TargetMoved, TargetChanged)):
        return
    if os.path.islink(path):
        raise TargetMoved(path) from exc


def pin(path: Path) -> int | None:
    """Keep the canonical file or folder ``path`` open, only to name it (Linux).

    None when there is nothing. Raises ``TargetMoved`` when a link is in the way.
    """
    try:
        with pinned_parent(path) as parent:
            flags = getattr(os, "O_PATH", 0) | _NOFOLLOW
            if path == path.parent:
                return os.open(path, flags)
            descriptor = os.open(path.name, flags, dir_fd=parent)
    except (FileNotFoundError, NotADirectoryError):
        return None
    if stat.S_ISLNK(os.fstat(descriptor).st_mode):
        os.close(descriptor)
        raise TargetMoved(path)
    return descriptor


def sha256_of(descriptor: int) -> str:
    """Of an open file, without holding all of it."""
    digest = hashlib.sha256()
    os.lseek(descriptor, 0, os.SEEK_SET)
    for chunk in iter(lambda: os.read(descriptor, _CHUNK), b""):
        digest.update(chunk)
    return digest.hexdigest()


def read_bytes(path: Path) -> bytes:
    """The bytes of the regular file at the canonical ``path``."""
    try:
        with pinned_parent(path) as parent, opened(path, os.O_RDONLY, parent) as descriptor:
            data = _read_all(descriptor)
            _confirm(path, parent)
            return data
    except OSError as exc:
        _raise_for_link(path, exc)
        raise


def as_text(data: bytes) -> str:
    """UTF-8 text with every line ending as ``\\n``, like ``Path.read_text``."""
    return data.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")


def create_file(path: Path, data: bytes, within: Folder | None = None) -> None:
    """Write a new file; ``FileExistsError`` when anything is there, a link included."""
    with WRITE_LOCK, pinned_parent(path, create=True, within=within) as parent:
        _confirm(path, parent)
        with opened(path, os.O_RDWR | os.O_CREAT | os.O_EXCL, parent) as descriptor:
            try:
                _confirm(path, parent, descriptor)
            except TargetMoved:
                if parent is not None:
                    with contextlib.suppress(OSError):
                        os.unlink(path.name, dir_fd=parent)
                raise
            _write_all(descriptor, data)


def replace_file(path: Path, expected: Expected, change: bytes | Callable[[bytes], bytes]) -> bytes:
    """Write if the file is still as ``expected``; returns what was written.

    ``change`` is the new content, or makes it from the old. The comparison and the write
    use one open file, so nothing can come in between.
    """
    try:
        with WRITE_LOCK:
            if expected.sha256 is None:
                data = change if isinstance(change, bytes) else change(b"")
                try:
                    create_file(path, data, expected.folder)
                except FileExistsError as exc:
                    raise TargetChanged(path) from exc
                return data
            with (
                pinned_parent(path, within=expected.folder) as parent,
                opened(path, os.O_RDWR, parent) as descriptor,
                _locked(descriptor, path),
            ):
                # Only an edit needs the old content in memory.
                before = b"" if isinstance(change, bytes) else _read_all(descriptor)
                now = hashlib.sha256(before).hexdigest() if before else sha256_of(descriptor)
                if now != expected.sha256:
                    raise TargetChanged(path)
                data = change if isinstance(change, bytes) else change(before)
                _confirm(path, parent, descriptor)
                _write_all(descriptor, data)
                return data
    except FileNotFoundError as exc:
        raise TargetChanged(path) from exc
    except OSError as exc:
        _raise_for_link(path, exc)
        raise


def remove(
    path: Path,
    check: Callable[[int | None], bool] | None = None,
    within: Folder | None = None,
) -> None:
    """Delete a file or a whole folder.

    ``check`` gets the pinned folder and must look at the target through it: the path may
    lead to another folder at that moment.
    """
    try:
        with WRITE_LOCK, pinned_parent(path, within=within) as parent:
            where = path if parent is None else path.name
            before = os.stat(where, dir_fd=parent, follow_symlinks=False)
            if stat.S_ISLNK(before.st_mode):
                raise TargetMoved(path)
            if check is not None and not check(parent):
                raise TargetChanged(path)
            _confirm(path, parent)
            now = os.stat(where, dir_fd=parent, follow_symlinks=False)
            if not os.path.samestat(before, now):
                raise TargetMoved(path)
            if stat.S_ISDIR(now.st_mode):
                # rmtree itself never follows links below this folder.
                shutil.rmtree(where, dir_fd=parent)
            else:
                os.unlink(where, dir_fd=parent)
    except OSError as exc:
        _raise_for_link(path, exc)
        raise


__all__ = [
    "WRITE_LOCK",
    "Expected",
    "Folder",
    "TargetBusy",
    "TargetChanged",
    "TargetMoved",
    "WriteGuard",
    "create_file",
    "current_guard",
    "guarding",
    "nearest_folder",
    "opened",
    "pin",
    "pinned_parent",
    "read_bytes",
    "remove",
    "replace_file",
    "sha256_of",
    "still_canonical",
]
