"""Programs we start end with us, whatever ends us, and with everything they started.

A command can outlive its shell (``server &``), and nothing in this process runs when it
is killed. So every tree is tracked outside the process as well:

- POSIX: each command has its own process group (``start_new_session``). A small ``/bin/sh``
  reads the groups from a pipe; when this process dies the pipe closes and it ends them.
  Commands that a local agent starts itself are in groups we never hear of: they are found
  by a mark in the environment, which the agent hands on to them.
- Windows: each program is put into a job object that ends its processes when the last
  handle closes, which the system does for a dead process.

A command that starts a session of its own (``setsid``) leaves its group and is not ours.
macOS hides the environment of its own programs, so one an agent started may be missed.
"""

from __future__ import annotations

import contextlib
import logging
import os
import signal
import subprocess
import sys
import threading
import uuid
from collections.abc import Callable

logger = logging.getLogger(__name__)

MARK = "COPPER_PILOT_CHAT"
# "[_]" so that no search finds its own command line.
_SWEEP = """
marked() {
  if [ -r /proc/self/environ ]; then
    grep -lsz "^COPPER_PILOT[_]CHAT=$1" /proc/[0-9]*/environ | cut -d/ -f3
  else
    ps -axEww -o pid=,command= | grep "COPPER_PILOT[_]CHAT=$1" | awk '{print $1}'
  fi
}
sweep() {
  for round in 1 2 3 4 5; do
    found=$(marked "$1"); [ -n "$found" ] || return
    for one in $found; do kill -s KILL "$one"; done
    sleep 0.1
  done
}
"""
# "+ N": group N runs. "~ N": its first process is gone, others are left. "- N": all gone.
# A group whose first process is gone but whose number names a process again is not ours
# any more: the number was given to somebody else. "m X" and "u X": mark X is (un)used.
_KEEPER = f"""{_SWEEP}
run= left= marks=
drop() {{ kept=; for one in $1; do [ "$one" = "$2" ] || kept="$kept $one"; done; }}
while read -r what g; do
  drop "$run" "$g"; run=$kept
  drop "$left" "$g"; left=$kept
  drop "$marks" "$g"; marks=$kept
  case $what in "+") run="$run $g";; "~") left="$left $g";; m) marks="$marks $g";; esac
done
for g in $run; do kill -s KILL -- "-$g"; done
for g in $left; do kill -0 "$g" || kill -s KILL -- "-$g"; done
for g in $marks; do sweep "$g"; done
"""


class _Keeper:
    """The shell that outlives this process for a moment (POSIX)."""

    def __init__(self) -> None:
        self._process: subprocess.Popen[bytes] | None = None
        self._lock = threading.Lock()

    def tell(self, what: str, group: int | str) -> None:
        with self._lock:
            try:
                if self._process is None:
                    if what not in "+m":
                        return
                    self._process = subprocess.Popen(  # noqa: S603 - a fixed script
                        ["/bin/sh", "-c", _KEEPER],
                        stdin=subprocess.PIPE,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        cwd="/",
                        start_new_session=True,
                    )
                assert self._process.stdin is not None
                self._process.stdin.write(f"{what} {group}\n".encode())
                self._process.stdin.flush()
            except OSError as exc:
                logger.warning("Commands are not tracked (%s)", type(exc).__name__)


_keeper = _Keeper()


class ProcessTree:
    """One started program and everything below it."""

    def __init__(self, pid: int, ended: Callable[[], bool] = lambda: False) -> None:
        self.pid = pid
        # Whether the program itself has ended; its number may be given to another then.
        self._ended = ended
        self._reported = False
        self._job: int | None = None
        if sys.platform == "win32":
            self._job = _job_for(pid)
        else:
            _keeper.tell("+", pid)

    def first_ended(self) -> bool:
        """Call when the program itself was waited for; whether others are left."""
        self._reported = True
        if not self.alive():
            self._forget()
            return False
        if sys.platform != "win32":
            _keeper.tell("~", self.pid)
        return True

    @property
    def first_gone(self) -> bool:
        return self._reported or self._ended()

    def alive(self) -> bool:
        if sys.platform == "win32":
            return self._job is not None and _job_active(self._job)
        if self.first_gone:
            try:
                os.kill(self.pid, 0)
            except ProcessLookupError:
                pass
            except OSError:
                return False
            else:
                return False  # the number belongs to somebody else now
        try:
            os.killpg(self.pid, 0)
        except OSError:
            return False
        return True

    def kill(self) -> None:
        """End whatever is left. The caller still waits for the program itself."""
        if sys.platform == "win32":
            if self._job is not None:
                _end_job(self._job)
        elif self.alive():
            with contextlib.suppress(OSError):
                os.killpg(self.pid, signal.SIGKILL)
        self._forget()

    def _forget(self) -> None:
        if sys.platform == "win32":
            if self._job is not None:
                _close(self._job)
                self._job = None
        else:
            _keeper.tell("-", self.pid)


class ProcessTrees:
    """The commands of one chat, so that none is left when it closes."""

    def __init__(self) -> None:
        self._trees: dict[int, ProcessTree] = {}
        self._mark = ""

    def environment(self) -> dict[str, str]:
        """What a local agent gets in its environment, so that its own commands are found."""
        if sys.platform == "win32":
            return {}  # the job object holds them
        if not self._mark:
            self._mark = uuid.uuid4().hex
            _keeper.tell("m", self._mark)
        return {MARK: self._mark}

    def add(self, pid: int, ended: Callable[[], bool] = lambda: False) -> ProcessTree:
        """Track ``pid``; ``ended`` tells whether it was waited for."""
        for known, tree in list(self._trees.items()):
            if tree.first_gone and not tree.alive():
                tree._forget()
                del self._trees[known]
        tree = self._trees[pid] = ProcessTree(pid, ended)
        return tree

    def ended(self, tree: ProcessTree) -> None:
        """The program of ``tree`` was waited for."""
        if not tree.first_ended():
            self._trees.pop(tree.pid, None)

    def kill_all(self) -> None:
        trees, self._trees = list(self._trees.values()), {}
        for tree in trees:
            tree.kill()
        if self._mark:
            _sweep(self._mark)
            _keeper.tell("u", self._mark)
            self._mark = ""


def _sweep(mark: str) -> None:
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        subprocess.run(  # noqa: S603 - a fixed script
            ["/bin/sh", "-c", f'{_SWEEP}\nsweep "$1"', "sh", mark],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=10,
            check=False,
        )


if sys.platform == "win32":
    import ctypes
    from ctypes import wintypes

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _kernel32.CreateJobObjectW.restype = wintypes.HANDLE
    _kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    _kernel32.OpenProcess.restype = wintypes.HANDLE
    _kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    _kernel32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    _kernel32.SetInformationJobObject.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
    ]
    _kernel32.QueryInformationJobObject.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.c_void_p,
    ]
    _PROCESS_SET_QUOTA_AND_TERMINATE = 0x0100 | 0x0001
    _BASIC_ACCOUNTING, _EXTENDED_LIMITS = 1, 9
    _KILL_ON_JOB_CLOSE = 0x2000

    class _Limits(ctypes.Structure):
        """JOBOBJECT_EXTENDED_LIMIT_INFORMATION."""

        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_int64),
            ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
            ("IoCounters", ctypes.c_uint64 * 6),
            ("MemoryLimits", ctypes.c_size_t * 4),
        ]

    class _Accounting(ctypes.Structure):
        """JOBOBJECT_BASIC_ACCOUNTING_INFORMATION."""

        _fields_ = [
            ("Times", ctypes.c_int64 * 4),
            ("TotalPageFaultCount", wintypes.DWORD),
            ("TotalProcesses", wintypes.DWORD),
            ("ActiveProcesses", wintypes.DWORD),
            ("TotalTerminatedProcesses", wintypes.DWORD),
        ]

    def _job_for(pid: int) -> int | None:
        """A job that holds ``pid`` and its later children; None when Windows refuses."""
        job = _kernel32.CreateJobObjectW(None, None)
        process = _kernel32.OpenProcess(_PROCESS_SET_QUOTA_AND_TERMINATE, False, pid)
        limits = _Limits()
        limits.LimitFlags = _KILL_ON_JOB_CLOSE
        held = (
            job
            and process
            and _kernel32.SetInformationJobObject(
                job, _EXTENDED_LIMITS, ctypes.byref(limits), ctypes.sizeof(limits)
            )
            and _kernel32.AssignProcessToJobObject(job, process)
        )
        if process:
            _kernel32.CloseHandle(process)
        if held:
            return job
        logger.warning("A command is not tracked (Windows error %s)", ctypes.get_last_error())
        if job:
            _kernel32.CloseHandle(job)
        return None

    def _job_active(job: int) -> bool:
        found = _Accounting()
        answered = _kernel32.QueryInformationJobObject(
            job, _BASIC_ACCOUNTING, ctypes.byref(found), ctypes.sizeof(found), None
        )
        return bool(answered) and found.ActiveProcesses > 0

    def _end_job(job: int) -> None:
        _kernel32.TerminateJobObject(job, 1)

    def _close(job: int) -> None:
        _kernel32.CloseHandle(job)


__all__ = ["ProcessTree", "ProcessTrees"]
