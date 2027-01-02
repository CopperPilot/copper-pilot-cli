"""What the two commands that look for KiCad said, for the life of this process.

CopperPilot sends ``which kicad-cli`` and ``kicad-cli --version`` before every ERC, netlist
and export. They arrive like any other command, so each was a question to the user. Now
the first answer is kept and given again without running anything, until the program is
another file or a command with it fails. Only these exact commands count, and only for a
program outside the project: one in the project can be changed by the agent. Nothing is kept
either while PATH has a relative folder, which is another one in every project.
"""

from __future__ import annotations

import os
import re
import shutil
from pathlib import Path
from typing import Any

_LOOKUP = re.compile(r"(?:which|where) kicad-cli(?:\.exe)?")
# A plain name or an absolute path, quoted or not; nothing the shell would expand.
_VERSION = re.compile(r"""(?P<quote>["']?)(?P<program>[\w./:\\ ()+-]+)(?P=quote) --version""")
_NAMES = {"kicad-cli", "kicad-cli.exe"}

_Identity = tuple[str, str | None, int, int, int, int]
_answers: dict[str, tuple[_Identity, dict[str, Any]]] = {}


def _program(command: str, output: str) -> Path | None:
    """The file that ``command`` is about; None when it is not one of the two."""
    if _LOOKUP.fullmatch(command):
        named = output.strip().splitlines()[:1]
    elif (found := _VERSION.fullmatch(command)) is not None:
        named = [found["program"]]
        if not found["quote"] and " " in named[0]:
            return None
        if named[0] in _NAMES:
            named = [shutil.which(named[0]) or ""]
    else:
        return None
    path = Path(named[0]) if named else Path()
    return path if path.is_absolute() and re.split(r"[\\/]", str(path))[-1] in _NAMES else None


def _depends_on_the_folder(workspace: Path) -> bool:
    """Whether the name ``kicad-cli`` may mean something else in another folder."""
    entries = os.environ.get("PATH", "").split(os.pathsep)
    if os.name == "nt":  # skips empty entries, and looks in the current folder before PATH
        entries = [entry for entry in entries if entry]
        if shutil.which("kicad-cli", path=str(workspace)):
            return True
    return not all(Path(entry.strip('"')).is_absolute() for entry in entries)


def _identity(path: Path, workspace: Path) -> _Identity | None:
    try:
        real = path.resolve(strict=True)
        info = real.stat()
    except (OSError, RuntimeError):
        return None
    if not real.is_file() or any(item.is_relative_to(workspace) for item in (path, real)):
        return None
    if _depends_on_the_folder(workspace):
        return None
    # Another program may come first in PATH by now.
    first = shutil.which("kicad-cli")
    return str(path), first, info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def remembered(command: Any, workspace: Path) -> dict[str, Any] | None:
    """The earlier answer to ``command``, if it still holds."""
    if not isinstance(command, str) or (known := _answers.get(command.strip())) is None:
        return None
    identity, result = known
    if _identity(Path(identity[0]), workspace) != identity:
        del _answers[command.strip()]
        return None
    return dict(result)


def remember(command: Any, workspace: Path, result: Any) -> None:
    """Note the answer of a command that ran, or forget all after a failure."""
    if not isinstance(command, str) or "kicad-cli" not in command or not isinstance(result, dict):
        return
    if result.get("error") or result.get("exit_code") not in {0, None}:
        _answers.clear()
        return
    text = result.get("result")
    if result.get("exit_code") != 0 or not isinstance(text, str) or not text.strip():
        return
    command = command.strip()
    path = _program(command, text)
    identity = _identity(path, workspace) if path is not None else None
    if identity is not None:
        _answers[command] = (identity, dict(result))


__all__ = ["remember", "remembered"]
