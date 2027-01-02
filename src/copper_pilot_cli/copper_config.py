"""CopperPilot CLI configuration and data paths."""

from __future__ import annotations

import contextlib
import logging
import os
import sys
import tempfile
import time
from collections.abc import Generator
from dataclasses import dataclass
from pathlib import Path
from typing import IO
from urllib.parse import urlparse

logger = logging.getLogger(__name__)

DEFAULT_API_URL = "https://copperpilot.ai"
APP_HOME_ENV = "COPPER_PILOT_CLI_HOME"
API_URL_ENV = "COPPER_PILOT_API_URL"
AGENT_USAGE_REPORTS_ENV = "COPPER_PILOT_AGENT_USAGE_REPORTS"
# "allow" or "refuse" the signed-in user's own ~/.copper-pilot; see `refuse_real_home`.
REAL_HOME_ENV = "COPPER_PILOT_REAL_HOME"
_COMMANDS = {"copper-pilot", "copper-pilot-cli"}


class RealHomeRefused(RuntimeError):
    """A test or a development script was about to use the user's own login and chats."""


def normalize_base_url(value: str | None) -> str:
    """Return a normalized HTTP(S) origin or an empty string."""
    raw = (value or "").strip()
    if not raw:
        return ""
    parsed = urlparse(raw)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return ""
    return f"{parsed.scheme}://{parsed.netloc}".rstrip("/")


def _account_home() -> Path | None:
    """The user's home folder as the system knows it, whatever HOME says."""
    if sys.platform == "win32":
        import ctypes

        buffer = ctypes.create_unicode_buffer(260)
        profile = 0x28  # CSIDL_PROFILE
        failed = ctypes.windll.shell32.SHGetFolderPathW(None, profile, None, 0, buffer)
        return None if failed else Path(buffer.value)
    import pwd

    try:
        return Path(pwd.getpwuid(os.getuid()).pw_dir)
    except KeyError:
        return None


def _is_real_home(home: Path) -> bool:
    account = _account_home()
    if account is None:
        return False
    real = account / ".copper-pilot"
    own = {real.resolve(), (real / ".state").resolve()}
    used = (home.resolve(), (home / ".state").resolve())
    return any(path == mine or mine in path.parents for path in used for mine in own)


def _started_as_command() -> bool:
    """Whether this process is the CLI itself, not a script that imports it."""
    main = sys.modules.get("__main__")
    spec = getattr(main, "__spec__", None)
    if spec is not None and spec.name == f"{__package__}.__main__":
        return True
    return Path(sys.argv[0] if sys.argv else "").name.removesuffix(".exe") in _COMMANDS


def refuse_real_home() -> bool:
    """Whether this process must stay out of the user's own ~/.copper-pilot.

    True in tests (and in processes they start), and in a script that imports the
    package from a source checkout. Such code once replaced a login and filled a chat
    database. `COPPER_PILOT_REAL_HOME` decides when it is set.
    """
    wanted = os.environ.get(REAL_HOME_ENV, "").strip().lower()
    if wanted:
        return wanted != "allow"
    if "pytest" in sys.modules or "PYTEST_CURRENT_TEST" in os.environ:
        return True
    checkout = Path(__file__).resolve().parents[2]
    return (checkout / "tests" / "conftest.py").is_file() and not _started_as_command()


if refuse_real_home():
    # A CLI started by this process must not do what this process may not.
    os.environ[REAL_HOME_ENV] = "refuse"


def app_home() -> Path:
    """Return the private per-user CopperPilot CLI home.

    Raises:
        RealHomeRefused: A test or a development script would use the user's own.
    """
    override = os.getenv(APP_HOME_ENV)
    home = Path(override).expanduser() if override else Path.home() / ".copper-pilot"
    if refuse_real_home() and _is_real_home(home):
        raise RealHomeRefused(
            f"Tests and development scripts must not use {home}, which holds your own login and "
            f"chats. Set {APP_HOME_ENV} to a temporary folder, or {REAL_HOME_ENV}=allow if you "
            "mean it."
        )
    return home


def agent_usage_reports() -> bool:
    """Whether a local agent's own token counts are reported for analytics (default: yes).

    They are never billed. Anything but an explicit yes turns the reports off.
    """
    value = os.environ.get(AGENT_USAGE_REPORTS_ENV, "").strip().lower()
    return value in {"", "1", "true", "yes", "on"}


def api_base_url() -> str:
    """Return the configured API URL, defaulting to production."""
    return normalize_base_url(os.getenv(API_URL_ENV)) or DEFAULT_API_URL


@dataclass(frozen=True, slots=True)
class AppPaths:
    """Resolved application paths."""

    home: Path
    state: Path
    auth: Path
    sessions: Path
    history: Path
    logs: Path
    recent_projects: Path


def paths() -> AppPaths:
    """Resolve application paths at call time for testability."""
    home = app_home()
    state = home / ".state"
    return AppPaths(
        home=home,
        state=state,
        auth=state / "auth.json",
        sessions=state / "sessions.db",
        history=state / "history.jsonl",
        logs=state / "logs",
        recent_projects=state / "recent-projects.json",
    )


def atomic_write_text(destination: Path, text: str, *, mode: int | None = None) -> None:
    """Replace ``destination`` via a temp file unique to this write.

    A shared temp name lets concurrent processes move or clobber each other's
    half-written file, so every write gets its own name in the same directory.
    """
    fd, name = tempfile.mkstemp(
        prefix=f".{destination.name}.", suffix=".tmp", dir=destination.parent
    )
    temporary = Path(name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        if mode is not None:
            temporary.chmod(mode)
        temporary.replace(destination)
    except BaseException:
        with contextlib.suppress(OSError):
            temporary.unlink()
        raise


class LockBusyError(RuntimeError):
    """Another process holds the lock."""


if sys.platform == "win32":
    import msvcrt

    def _try_lock(path: Path) -> IO[str] | None:
        handle = open(path, "a")  # noqa: SIM115 - open for as long as the lock is held
        try:
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        except PermissionError:
            handle.close()
            return None
        except BaseException:
            handle.close()
            raise
        return handle

    def _release(handle: IO[str], path: Path, *, remove: bool) -> None:
        with contextlib.suppress(OSError):
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        with contextlib.suppress(OSError):
            handle.close()
        if remove:
            with contextlib.suppress(OSError):  # somebody else has it open by now
                path.unlink()

else:
    import fcntl

    def _try_lock(path: Path) -> IO[str] | None:
        while True:
            handle = open(path, "a")  # noqa: SIM115 - open for as long as the lock is held
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                if os.path.samestat(os.fstat(handle.fileno()), path.stat()):
                    return handle
            except BlockingIOError:
                handle.close()
                return None
            except FileNotFoundError:
                pass
            except BaseException:
                handle.close()
                raise
            handle.close()  # the last holder removed this file; lock the new one

    def _release(handle: IO[str], path: Path, *, remove: bool) -> None:
        if remove:
            with contextlib.suppress(OSError):
                path.unlink()
        with contextlib.suppress(OSError):
            fcntl.flock(handle, fcntl.LOCK_UN)
        with contextlib.suppress(OSError):
            handle.close()


@contextlib.contextmanager
def file_lock(path: Path, *, seconds: float = 0.0, remove: bool = False) -> Generator[None]:
    """Hold an exclusive lock on ``path``; the system releases it if the process dies.

    Not reentrant. ``remove`` deletes the file afterwards, for locks that come in large
    numbers. What goes wrong while releasing is ignored: the work is done by then.

    Raises:
        LockBusyError: It is still taken after ``seconds``.
        OSError: There can be no lock here (a read-only or some network folders).
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + seconds
    while (handle := _try_lock(path)) is None:
        if time.monotonic() >= deadline:
            raise LockBusyError(str(path))
        time.sleep(0.02)
    try:
        yield
    finally:
        _release(handle, path, remove=remove)


def remove_unused_locks(folder: Path) -> None:
    """Delete the ``*.lock`` files nobody holds: a process that was killed leaves its own."""
    for path in folder.glob("*.lock"):
        with contextlib.suppress(OSError):
            if (handle := _try_lock(path)) is not None:
                _release(handle, path, remove=True)


# These writes take milliseconds; whoever holds the lock longer hangs.
_STATE_LOCK_SECONDS = 5.0


@contextlib.contextmanager
def state_lock(destination: Path) -> Generator[None]:
    """Serialize read-modify-write of a state file across processes, where that is possible.

    Without a lock the write still happens: signing in or out must not depend on it.
    """
    with contextlib.ExitStack() as stack:
        try:
            lock = destination.with_name(f".{destination.name}.lock")
            stack.enter_context(file_lock(lock, seconds=_STATE_LOCK_SECONDS))
        except (LockBusyError, OSError) as exc:
            logger.debug("Writing %s without a lock (%s)", destination.name, type(exc).__name__)
        yield
