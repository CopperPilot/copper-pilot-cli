"""Deep Agents' file backend with a check on the open file.

The broker decides on a write before Deep Agents does it, and a file can change or be
swapped for a link in between. ``guarding`` hands the decision down to the write: the
approved path is opened without following links and its content is compared on the open
file (``pinned_files``). Writes without a guard work as Deep Agents does them.

Import this only when a tool runs: Deep Agents takes about 0.6 s to load.
"""

from __future__ import annotations

import contextlib
import hashlib
from collections.abc import Callable
from pathlib import Path

from deepagents.backends import LocalShellBackend
from deepagents.backends.protocol import (
    DeleteResult,
    EditResult,
    FileUploadResponse,
    WriteResult,
)
from deepagents.backends.utils import perform_string_replacement

from copper_pilot_cli import pinned_files
from copper_pilot_cli.pinned_files import WriteGuard, current_guard


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class GuardedBackend(LocalShellBackend):
    """``LocalShellBackend`` whose writes honour the current ``WriteGuard``."""

    def _target(self, guard: WriteGuard, file_path: str) -> Path:
        return guard.path or self._resolve_path(file_path)

    def _record(self, guard: WriteGuard | None, file_path: str) -> None:
        if guard is not None:
            with contextlib.suppress(OSError, RuntimeError, ValueError):
                guard.digest = _sha256(pinned_files.read_bytes(self._resolve_path(file_path)))

    def _replace(
        self, guard: WriteGuard, file_path: str, change: Callable[[bytes], bytes]
    ) -> str | None:
        """Run a guarded write; the error text when nothing was written."""
        assert guard.expected is not None
        try:
            target = self._target(guard, file_path)
            guard.digest = _sha256(pinned_files.replace_file(target, guard.expected, change))
        except OSError as exc:
            guard.failure = exc
            return str(exc)
        except (RuntimeError, ValueError) as exc:
            return str(exc)
        return None

    def write(self, file_path: str, content: str) -> WriteResult:
        guard = current_guard()
        if guard is not None and guard.expected is not None:
            error = self._replace(guard, file_path, lambda _old: content.encode("utf-8"))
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
        guard = current_guard()
        if guard is None or guard.expected is None:
            with pinned_files.WRITE_LOCK:
                result = super().edit(file_path, old_string, new_string, replace_all)
                if not result.error:
                    self._record(guard, file_path)
                return result
        if guard.expected.sha256 is None:
            return EditResult(error=f"Error: File '{file_path}' not found")
        occurrences = 0

        def lines(text: str) -> str:
            return text.replace("\r\n", "\n").replace("\r", "\n")

        def change(old: bytes) -> bytes:
            nonlocal occurrences
            # Line endings as Deep Agents treats them: everything becomes LF.
            replaced = perform_string_replacement(
                lines(old.decode("utf-8")), lines(old_string), lines(new_string), replace_all
            )
            if isinstance(replaced, str):
                raise _NotReplaced(replaced)
            occurrences = int(replaced[1])
            return replaced[0].encode("utf-8")

        try:
            error = self._replace(guard, file_path, change)
        except _NotReplaced as exc:
            return EditResult(error=str(exc))
        if error is not None:
            return EditResult(error=f"Error editing file '{file_path}': {error}")
        return EditResult(path=file_path, occurrences=occurrences)

    def delete(self, file_path: str) -> DeleteResult:
        guard = current_guard()
        if guard is None or guard.check is None:
            with pinned_files.WRITE_LOCK:
                return super().delete(file_path)
        try:
            pinned_files.remove(self._target(guard, file_path), guard.check)
        except FileNotFoundError:
            return DeleteResult(error=f"Error: '{file_path}' not found")
        except OSError as exc:
            guard.failure = exc
            return DeleteResult(error=f"Error deleting '{file_path}': {exc}")
        return DeleteResult(path=file_path)

    def upload_files(self, files: list[tuple[str, bytes]]) -> list[FileUploadResponse]:
        guard = current_guard()
        if guard is not None and guard.expected is not None and len(files) == 1:
            file_path, content = files[0]
            error = self._replace(guard, file_path, lambda _old: content)
            return [FileUploadResponse(path=file_path, error="invalid_path" if error else None)]
        with pinned_files.WRITE_LOCK:
            responses = super().upload_files(files)
            if len(files) == 1 and not responses[0].error:
                self._record(guard, files[0][0])
            return responses


class _NotReplaced(Exception):
    """The text to replace is not there, or not only once."""


__all__ = ["GuardedBackend"]
