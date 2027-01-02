"""Foreground-to-background shell execution, ported from the desktop harness.

The desktop client runs a shell command in the foreground for a bounded
window and then, instead of killing it, hands it to a background manager.
The hosted turn continues, and once the final frame arrives the client
reports every background process in a continuation turn. Processes still
running are awaited first. Processes that already exited while the model was
still working are delivered too, so their output is not dropped. This module
provides the same primitives for the CLI.
"""

from __future__ import annotations

import asyncio
import os
import signal
import subprocess
import sys
import sysconfig
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from copper_pilot_cli.process_trees import ProcessTree, ProcessTrees

DEFAULT_FOREGROUND_SECONDS = 25.0
MAX_SHELL_OUTPUT_CHARS = 5_000_000
OUTPUT_LIMIT_ERROR = "Command output exceeded limit (5MB). Result was truncated before this point."


class OutputBuffer:
    """Bounded accumulator for subprocess output."""

    def __init__(self, limit: int = MAX_SHELL_OUTPUT_CHARS) -> None:
        self.limit = limit
        self._parts: list[str] = []
        self._size = 0
        self.exceeded = False

    def append(self, chunk: bytes | str) -> bool:
        """Append a chunk; return False once the limit has been exceeded."""
        if self.exceeded:
            return False
        text = chunk.decode(errors="replace") if isinstance(chunk, bytes) else chunk
        available = self.limit - self._size
        if len(text) > available:
            if available > 0:
                self._parts.append(text[:available])
                self._size += available
            self.exceeded = True
            return False
        self._parts.append(text)
        self._size += len(text)
        return True

    def text(self) -> str:
        return "".join(self._parts).replace("\r\n", "\n").strip()


async def drain(stream: asyncio.StreamReader | None, buffer: OutputBuffer) -> None:
    """Copy a subprocess stream into the buffer until EOF or the limit."""
    if stream is None:
        return
    while True:
        chunk = await stream.read(65536)
        if not chunk:
            return
        if not buffer.append(chunk):
            return


async def kill_process_tree(process: asyncio.subprocess.Process) -> None:
    """Terminate a child and everything it spawned."""
    if process.returncode is not None:
        return
    if sys.platform == "win32":
        await asyncio.to_thread(
            subprocess.run,
            ["taskkill", "/F", "/T", "/PID", str(process.pid)],
            capture_output=True,
            check=False,
        )
    else:
        try:
            os.killpg(os.getpgid(process.pid), signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            try:
                process.kill()
            except ProcessLookupError:
                return
    try:
        await asyncio.wait_for(process.wait(), 5)
    except TimeoutError:
        return


async def _end(process: asyncio.subprocess.Process, tree: ProcessTree | None) -> None:
    """End a command; with a ``tree`` also what it left running after it ended itself."""
    await kill_process_tree(process)
    if tree is not None:
        tree.kill()


def tool_scripts_dirs() -> list[str]:
    """Console-script directories of the Python environment running the CLI.

    pipx, `uv tool` and plain virtualenv installs expose only `copper-pilot` on
    the user's PATH; command-line tools installed alongside it (for example
    `easyeda2kicad`) stay inside the environment's bin/Scripts folder.
    """
    found: list[str] = []
    for candidate in (sysconfig.get_path("scripts"), os.path.dirname(sys.executable)):
        if candidate and os.path.isdir(candidate) and candidate not in found:
            found.append(candidate)
    return found


def shell_environment(base: dict[str, str] | None = None) -> dict[str, str]:
    """Environment for agent shell commands: the user's, plus the CLI's scripts.

    The CLI's script folders are appended, not prepended, so the user's own
    `python`, `pip` and KiCad tools keep precedence and only commands missing
    from PATH resolve to the ones installed with the CLI.
    """
    env = dict(os.environ if base is None else base)
    key = next((name for name in env if name.upper() == "PATH"), "PATH")
    entries = [entry for entry in env.get(key, "").split(os.pathsep) if entry]
    known = {os.path.normcase(os.path.normpath(entry)) for entry in entries}
    for directory in tool_scripts_dirs():
        if os.path.normcase(os.path.normpath(directory)) not in known:
            entries.append(directory)
    env[key] = os.pathsep.join(entries)
    return env


async def spawn_shell(command: str, cwd: Path) -> asyncio.subprocess.Process:
    """Start a shell command detached into its own process group."""
    return await asyncio.create_subprocess_shell(
        command,
        cwd=str(cwd),
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        env=shell_environment(),
        start_new_session=sys.platform != "win32",
    )


@dataclass
class BackgroundTask:
    """One shell command that outlived its foreground window."""

    task_id: str
    command: str
    process: asyncio.subprocess.Process
    buffer: OutputBuffer
    description: str = ""
    tree: ProcessTree | None = None
    started_at: float = field(default_factory=time.monotonic)
    status: str = "running"
    exit_code: int | None = None
    done: asyncio.Event = field(default_factory=asyncio.Event)
    _reader: asyncio.Task[None] | None = None

    @property
    def pid(self) -> int:
        return self.process.pid

    @property
    def running(self) -> bool:
        return self.status == "running"

    def snapshot(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "command": self.command,
            "description": self.description,
            "pid": self.pid,
            "status": self.status,
            "exit_code": self.exit_code,
            "output": self.buffer.text(),
            "output_truncated": self.buffer.exceeded,
            "duration_s": round(time.monotonic() - self.started_at, 1),
        }


class BackgroundProcessManager:
    """Track background shell tasks for the current hosted turn."""

    def __init__(self, trees: ProcessTrees | None = None) -> None:
        self._tasks: dict[str, BackgroundTask] = {}
        # Set when no command may outlive its chat (``copper_acp``): all are tracked then,
        # with the programs it leaves running. Brokers of one chat share it.
        self.trees = trees
        # Called after every change of the list or of a task's state.
        self.on_change: Callable[[], None] | None = None

    def _changed(self) -> None:
        if self.on_change is not None:
            self.on_change()

    def register(
        self,
        command: str,
        process: asyncio.subprocess.Process,
        buffer: OutputBuffer,
        reader: asyncio.Task[None],
        *,
        description: str = "",
        tree: ProcessTree | None = None,
    ) -> BackgroundTask:
        task = BackgroundTask(
            task_id=uuid.uuid4().hex[:12],
            command=command,
            process=process,
            buffer=buffer,
            description=description,
            tree=tree,
        )
        task._reader = reader
        self._tasks[task.task_id] = task
        asyncio.create_task(self._watch(task))
        self._changed()
        return task

    async def _watch(self, task: BackgroundTask) -> None:
        try:
            code = await task.process.wait()
            if task._reader is not None:
                await task._reader
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - never let a watcher crash the loop
            code = task.process.returncode if task.process.returncode is not None else -1
        if task.status == "running":
            task.exit_code = code
            task.status = "killed" if code is not None and code < 0 else "completed"
            self._changed()
        task.done.set()

    def has_running(self) -> bool:
        return any(task.running for task in self._tasks.values())

    def processes(self) -> list[dict[str, Any]]:
        return [task.snapshot() for task in self._tasks.values()]

    async def wait_all(self) -> list[dict[str, Any]]:
        """Wait for every tracked task to finish and return their snapshots."""
        tasks = list(self._tasks.values())
        if tasks:
            await asyncio.gather(*(task.done.wait() for task in tasks))
        return [task.snapshot() for task in tasks]

    def drain(self) -> list[dict[str, Any]]:
        """Return and forget all finished tasks."""
        finished = [task for task in self._tasks.values() if not task.running]
        for task in finished:
            self._tasks.pop(task.task_id, None)
        if finished:
            self._changed()
        return [task.snapshot() for task in finished]

    async def kill_all(self) -> None:
        tasks = list(self._tasks.values())
        for task in tasks:
            if task.running:
                task.status = "killed"
                await _end(task.process, task.tree)
                task.exit_code = task.process.returncode
                task.done.set()
        self._tasks.clear()
        if tasks:
            self._changed()

    async def close(self) -> None:
        """End every command, and what commands left running."""
        await self.kill_all()
        if self.trees is not None:
            self.trees.kill_all()


_watchers: set[asyncio.Task[None]] = set()


def _report_end(
    process: asyncio.subprocess.Process, trees: ProcessTrees, tree: ProcessTree
) -> None:
    async def wait() -> None:
        # ``wait`` also waits for the output to close, which a program left behind can
        # hold open for long. The number of the process is free before that.
        over = asyncio.create_task(process.wait())
        try:
            while process.returncode is None:
                await asyncio.wait({over}, timeout=0.5)
        finally:
            over.cancel()
        trees.ended(tree)

    task = asyncio.create_task(wait())
    _watchers.add(task)
    task.add_done_callback(_watchers.discard)


async def run_shell(
    command: str,
    cwd: Path,
    *,
    manager: BackgroundProcessManager,
    foreground_seconds: float = DEFAULT_FOREGROUND_SECONDS,
    kill_on_timeout: bool = False,
    description: str = "",
    output_limit: int = MAX_SHELL_OUTPUT_CHARS,
) -> dict[str, Any]:
    """Run a shell command with the desktop client's foreground/background contract."""
    if not command.strip():
        return {"error": "command is required"}
    try:
        process = await spawn_shell(command, cwd)
    except OSError as exc:
        return {"error": f"Could not start command: {exc}"}
    tree: ProcessTree | None = None
    if manager.trees is not None:
        tree = manager.trees.add(process.pid, lambda: process.returncode is not None)
        _report_end(process, manager.trees, tree)
    buffer = OutputBuffer(output_limit)
    reader = asyncio.create_task(drain(process.stdout, buffer))
    try:
        await asyncio.wait_for(asyncio.shield(process.wait()), foreground_seconds)
    except TimeoutError:
        if buffer.exceeded:
            await _end(process, tree)
            await reader
            return {"error": OUTPUT_LIMIT_ERROR, "timed_out": False, "result": buffer.text()}
        if kill_on_timeout:
            await _end(process, tree)
            await reader
            return {"error": "Command timed out", "timed_out": True, "result": buffer.text()}
        task = manager.register(
            command, process, buffer, reader, description=description, tree=tree
        )
        initial = buffer.text()
        initial_output = f"\n{initial}" if initial else " (no output yet)"
        return {
            "result": (
                f"Command '{command}' is running in the background "
                f"(PID: {task.pid}, Task ID: {task.task_id}). Initial output:{initial_output}\n"
                "The client is monitoring this process in the background and will provide "
                "full output once complete."
            ),
            "background": True,
            "task_id": task.task_id,
            "pid": task.pid,
        }
    except asyncio.CancelledError:
        await _end(process, tree)
        reader.cancel()
        raise
    try:
        # Open while anything the command left running still has it.
        await reader
    except asyncio.CancelledError:
        if tree is not None:
            await _end(process, tree)
        raise
    output = buffer.text()
    if buffer.exceeded:
        await _end(process, tree)
        return {"error": OUTPUT_LIMIT_ERROR, "timed_out": False, "result": output}
    code = process.returncode if process.returncode is not None else -1
    text = output or "<no output>"
    if code != 0:
        text = f"{text.rstrip()}\n\nExit code: {code}"
    return {"result": text, "exit_code": code}


__all__ = [
    "DEFAULT_FOREGROUND_SECONDS",
    "MAX_SHELL_OUTPUT_CHARS",
    "BackgroundProcessManager",
    "BackgroundTask",
    "OutputBuffer",
    "kill_process_tree",
    "run_shell",
]
