"""Deep Agents' file backend with a check on the open file.

The broker decides on a write before Deep Agents does it, and a file can change or be
swapped for a link in between. ``guarding`` hands the decision down to the write: the
approved path is opened without following links and its content is compared on the open
file (``pinned_files``). Writes without a guard work as Deep Agents does them.

With ``pin_reads`` the reads that nobody is asked about (``read``, ``ls``, ``glob``,
``grep``) stay in the folder they started in: Deep Agents checks that a path is in the
workspace and then uses the path again, which may lead elsewhere by then.

Import this only when a tool runs: Deep Agents takes about 0.6 s to load.
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import re
import sys
from collections.abc import Callable, Generator
from contextvars import ContextVar
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any

from deepagents.backends import LocalShellBackend
from deepagents.backends.protocol import (
    DeleteResult,
    EditResult,
    FileUploadResponse,
    GlobResult,
    GrepResult,
    LsResult,
    ReadResult,
    WriteResult,
)
from deepagents.backends.utils import perform_string_replacement

from copper_pilot_cli import pinned_files
from copper_pilot_cli.pinned_files import (
    TargetBusy,
    TargetChanged,
    TargetMoved,
    WriteGuard,
    current_guard,
)

# Somebody else changed it. Anything else only means that it cannot be pinned.
_REFUSED = (TargetMoved, TargetChanged)


_LINE_END = re.compile(r"\r\n|\r|\n")


def _with_lf(text: str) -> str:
    return _LINE_END.sub("\n", text)


def _ends_of(new: str, old: str, ends: list[str], near: str) -> list[str]:
    """The line ends of ``new`` in place of ``old``, whose line ends were ``ends``."""
    count = new.count("\n")
    if len(set(ends)) < 2:
        return [ends[0] if ends else near] * count
    # A mixed file: lines that stay keep theirs, a changed line has that of the old one.
    found: list[str | None] = [None] * (count + 1)
    for _, start, stop, at, end in SequenceMatcher(
        None, old.split("\n"), new.split("\n")
    ).get_opcodes():
        for line, place in zip(range(start, min(stop, len(ends))), range(at, end), strict=False):
            found[place] = ends[line]
    last = ends[0]
    return [last := item or last for item in found[:count]]


def _replace_text(content: str, old: str, new: str, replace_all: bool) -> tuple[str, int] | str:  # noqa: FBT001
    """Deep Agents' replacement, which reads every line end as LF, without turning them into LF.

    Lines that are not replaced keep their line ends; new ones get that of the lines they
    replace or stand in. Returns the text and the count, or why nothing was replaced.
    """
    flat, old, new = _with_lf(content), _with_lf(old), _with_lf(new)
    result = perform_string_replacement(flat, old, new, replace_all)
    if isinstance(result, str) or flat == content:
        return result
    ends = _LINE_END.findall(content)
    kept: list[str] = []
    line = at = 0  # in ``ends`` and in ``flat``
    size = old.count("\n")
    while (start := flat.find(old, at)) >= 0:
        first = line + flat.count("\n", at, start)
        near = ends[min(first, len(ends) - 1)]
        kept += ends[line:first]
        kept += _ends_of(new, old, ends[first : first + size], near)
        line, at = first + size, start + len(old)
    parts: list[str] = []
    for text, end in zip(result[0].split("\n"), [*kept, *ends[line:], ""], strict=True):
        # An empty line between these two would be lost.
        joined = not text and end == "\n" and parts[-1:] == ["\r"]
        parts += [text] * bool(text) + ["\r\n" if joined else end]
    return "".join(parts), result[1]


def _no_link(path: str, flags: int) -> int:
    return os.open(path, (flags & ~os.O_CREAT) | getattr(os, "O_NOFOLLOW", 0))


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# Where an open folder has a name of its own. Elsewhere the path is checked afterwards.
_HAS_FD_NAMES = sys.platform == "linux" and os.path.isdir("/proc/self/fd")


@dataclass(slots=True)
class _Pins:
    """What one read resolved: open descriptors and what each path was."""

    # Reads of one file: pin its folder, since Deep Agents refuses a link as the file.
    by_folder: bool = False
    descriptors: list[int] = field(default_factory=list)
    seen: list[tuple[Path, os.stat_result | None]] = field(default_factory=list)


_PINS: ContextVar[_Pins | None] = ContextVar("read_pins", default=None)


def _identity(path: Path) -> os.stat_result | None:
    try:
        return os.lstat(path)
    except OSError:
        return None


@contextlib.contextmanager
def _pinning(*, by_folder: bool = False) -> Generator[None]:
    """Pin every path resolved inside; ``TargetMoved`` at the end if one leads elsewhere."""
    pins = _Pins(by_folder=by_folder)
    token = _PINS.set(pins)
    try:
        yield
        for path, before in pins.seen:
            now = _identity(path)
            if before is None and now is None:
                continue
            if (
                before is None
                or now is None
                or not os.path.samestat(before, now)
                or not pinned_files.still_canonical(path)
            ):
                raise TargetMoved(path)
    finally:
        _PINS.reset(token)
        for descriptor in pins.descriptors:
            os.close(descriptor)


class GuardedBackend(LocalShellBackend):
    """``LocalShellBackend`` whose writes honour the current ``WriteGuard``."""

    # Set for the strict profile; otherwise reads are exactly Deep Agents' own.
    pin_reads = False

    def _resolve_path(self, key: str) -> Path:
        path = super()._resolve_path(key)
        pins = _PINS.get()
        if pins is None:
            return path
        pins.seen.append((path, _identity(path)))
        if not _HAS_FD_NAMES:
            return path
        by_folder = pins.by_folder or not path.is_dir()
        descriptor = pinned_files.pin(path.parent if by_folder else path)
        if descriptor is None:
            # Not there: a path that cannot appear in the meantime.
            return Path(f"/proc/{os.getpid()}/fd/missing")
        pins.descriptors.append(descriptor)
        pinned = Path(f"/proc/{os.getpid()}/fd/{descriptor}")
        return pinned / path.name if by_folder else pinned

    def read(self, file_path: str, offset: int = 0, limit: int = 2000) -> ReadResult:
        if not self.pin_reads:
            return super().read(file_path, offset, limit)
        try:
            with _pinning(by_folder=True):
                return super().read(file_path, offset, limit)
        except OSError as exc:
            return ReadResult(error=f"Error reading file '{file_path}': {exc}")

    def ls(self, path: str) -> LsResult:
        if not self.pin_reads:
            return super().ls(path)
        try:
            with _pinning():
                return super().ls(path)
        except OSError as exc:
            return LsResult(error=f"Cannot list '{path}': {exc}", entries=None)

    def glob(self, pattern: str, path: str | None = None) -> GlobResult:
        if not self.pin_reads:
            return super().glob(pattern, path)
        try:
            with _pinning():
                # "." is the workspace too, but goes through ``_resolve_path``.
                return super().glob(pattern, "." if path in {None, "/"} else path)
        except OSError as exc:
            return GlobResult(error=f"Error globbing path '{path}': {exc}", matches=[])

    def grep(self, *args: Any, **kwargs: Any) -> GrepResult:
        if not self.pin_reads:
            return super().grep(*args, **kwargs)
        try:
            with _pinning():
                return super().grep(*args, **kwargs)
        except OSError as exc:
            return GrepResult(error=f"Error searching: {exc}", matches=[])

    def _read_grep_context(self, *args: Any, **kwargs: Any) -> tuple[dict[int, str], bool]:
        # One file at a time, so that many matches do not hold many descriptors.
        if _PINS.get() is None:
            return super()._read_grep_context(*args, **kwargs)
        try:
            with _pinning(by_folder=True):
                return super()._read_grep_context(*args, **kwargs)
        except OSError:
            return {}, False

    def _target(self, guard: WriteGuard, file_path: str) -> Path:
        return guard.path or self._resolve_path(file_path)

    def _record(self, guard: WriteGuard | None, file_path: str) -> None:
        if guard is not None:
            with (
                contextlib.suppress(OSError, RuntimeError, ValueError),
                self._resolve_path(file_path).open("rb") as handle,
            ):
                guard.digest = pinned_files.sha256_of(handle.fileno())

    @contextlib.contextmanager
    def _writing(self, file_path: str) -> Generator[str | None]:
        """One process at a time; yields why the file cannot be written now, if so."""
        guard = current_guard()
        approved = guard.path if guard is not None else None
        with contextlib.ExitStack() as stack:
            refused = None
            try:
                target = approved or self._resolve_path(file_path)
                stack.enter_context(pinned_files.writing(target, required=approved is not None))
            except TargetBusy as exc:
                refused = str(exc)
            except (OSError, RuntimeError, ValueError):
                pass  # not a path: the write itself says so
            yield refused

    def _replace(
        self, guard: WriteGuard, file_path: str, change: bytes | Callable[[bytes], bytes]
    ) -> str | None:
        """Run a guarded write; the error text when nothing was written.

        Raises:
            _Unguarded: The file cannot be pinned, and nobody approved this very write.
        """
        assert guard.expected is not None
        try:
            target = self._target(guard, file_path)
            guard.digest = _sha256(pinned_files.replace_file(target, guard.expected, change))
        except OSError as exc:
            if guard.path is None and not isinstance(exc, _REFUSED):
                raise _Unguarded from exc
            guard.failure = exc
            return str(exc)
        except (RuntimeError, ValueError) as exc:
            return str(exc)
        return None

    def write(self, file_path: str, content: str) -> WriteResult:
        with self._writing(file_path) as refused:
            if refused:
                return WriteResult(error=f"Error writing file '{file_path}': {refused}")
            return self._write(file_path, content)

    def _write(self, file_path: str, content: str) -> WriteResult:
        guard = current_guard()
        if guard is not None and guard.expected is not None:
            try:
                error = self._replace(guard, file_path, content.encode("utf-8"))
            except _Unguarded:
                guard.expected = None
                return self._write(file_path, content)
            if error is not None:
                return WriteResult(error=f"Error writing file '{file_path}': {error}")
            return WriteResult(path=file_path)
        with pinned_files.WRITE_LOCK:
            result = super().write(file_path, content)
            if not result.error:
                self._record(guard, file_path)
            return result

    def edit(
        self,
        file_path: str,
        old_string: str,
        new_string: str,
        replace_all: bool = False,  # noqa: FBT001, FBT002 - Deep Agents' signature
    ) -> EditResult:
        with self._writing(file_path) as refused:
            if refused:
                return EditResult(error=f"Error editing file '{file_path}': {refused}")
            return self._edit(file_path, old_string, new_string, replace_all)

    def _edit(
        self,
        file_path: str,
        old_string: str,
        new_string: str,
        replace_all: bool,  # noqa: FBT001
    ) -> EditResult:
        guard = current_guard()
        if guard is None or guard.expected is None:
            with pinned_files.WRITE_LOCK:
                result = self._edit_file(file_path, old_string, new_string, replace_all)
                if not result.error:
                    self._record(guard, file_path)
                return result
        if guard.expected.sha256 is None:
            return EditResult(error=f"Error: File '{file_path}' not found")
        occurrences = 0

        def change(old: bytes) -> bytes:
            nonlocal occurrences
            replaced = _replace_text(old.decode("utf-8"), old_string, new_string, replace_all)
            if isinstance(replaced, str):
                raise _NotReplaced(replaced)
            occurrences = int(replaced[1])
            return replaced[0].encode("utf-8")

        try:
            error = self._replace(guard, file_path, change)
        except _Unguarded:
            guard.expected = None
            return self._edit(file_path, old_string, new_string, replace_all)
        except _NotReplaced as exc:
            return EditResult(error=str(exc))
        if error is not None:
            return EditResult(error=f"Error editing file '{file_path}': {error}")
        return EditResult(path=file_path, occurrences=occurrences)

    def _edit_file(
        self,
        file_path: str,
        old_string: str,
        new_string: str,
        replace_all: bool,  # noqa: FBT001
    ) -> EditResult:
        """Deep Agents' ``edit``, except that the file keeps its line ends."""
        try:
            path = self._resolve_path(file_path)
            if not path.is_file():
                return EditResult(error=f"Error: File '{file_path}' not found")
            with open(path, "rb", opener=_no_link) as file:
                content = file.read().decode("utf-8")
            result = _replace_text(content, old_string, new_string, replace_all)
            if isinstance(result, str):
                return EditResult(error=result)
            data = result[0].encode("utf-8")
            with open(path, "wb", opener=_no_link) as file:
                file.write(data)
        except (OSError, RuntimeError, UnicodeError) as exc:
            return EditResult(error=f"Error editing file '{file_path}': {exc}")
        return EditResult(path=file_path, occurrences=int(result[1]))

    def delete(self, file_path: str) -> DeleteResult:
        with self._writing(file_path) as refused:
            if refused:
                return DeleteResult(error=f"Error deleting '{file_path}': {refused}")
            return self._delete(file_path)

    def _delete(self, file_path: str) -> DeleteResult:
        guard = current_guard()
        if guard is None or guard.check is None:
            with pinned_files.WRITE_LOCK:
                return super().delete(file_path)
        try:
            pinned_files.remove(
                self._target(guard, file_path),
                guard.check,
                guard.expected.folders if guard.expected is not None else None,
            )
        except FileNotFoundError:
            return DeleteResult(error=f"Error: '{file_path}' not found")
        except OSError as exc:
            guard.failure = exc
            return DeleteResult(error=f"Error deleting '{file_path}': {exc}")
        return DeleteResult(path=file_path)

    def upload_files(self, files: list[tuple[str, bytes]]) -> list[FileUploadResponse]:
        responses = []
        for file_path, content in files:
            with self._writing(file_path) as refused:
                responses += (
                    [FileUploadResponse(path=file_path, error=refused)]
                    if refused
                    else self._upload(file_path, content)
                )
        return responses

    def _upload(self, file_path: str, content: bytes) -> list[FileUploadResponse]:
        guard = current_guard()
        if guard is not None and guard.expected is not None:
            try:
                error = self._replace(guard, file_path, content)
            except _Unguarded:
                guard.expected = None
                return self._upload(file_path, content)
            return [FileUploadResponse(path=file_path, error="invalid_path" if error else None)]
        with pinned_files.WRITE_LOCK:
            responses = super().upload_files([(file_path, content)])
            if not responses[0].error:
                self._record(guard, file_path)
            return responses


class _Unguarded(Exception):
    """This file has to be written the way Deep Agents does."""


class _NotReplaced(Exception):
    """The text to replace is not there, or not only once."""


__all__ = ["GuardedBackend"]
