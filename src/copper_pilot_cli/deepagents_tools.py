"""Hosted CopperPilot tool requests dispatched through Deep Agents native tools."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import copy
import hashlib
import json
import mimetypes
import re
import shlex
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any

from langchain_core.messages import ToolMessage

from copper_pilot_cli import kicad_probe
from copper_pilot_cli.approval_detail import (
    APPROVAL_TIMEOUT_SECONDS,
    ActionDetail,
    NotShowable,
    PathState,
    changed_since,
    describe_action,
    is_still,
)
from copper_pilot_cli.copper_background import (
    DEFAULT_FOREGROUND_SECONDS,
    BackgroundProcessManager,
    run_shell,
    shell_environment,
)
from copper_pilot_cli.copper_config import app_home
from copper_pilot_cli.copper_protocol import MAX_TOOL_RESULT_BYTES, ToolRequest
from copper_pilot_cli.pinned_files import (
    Expected,
    TargetBusy,
    TargetChanged,
    TargetMoved,
    WriteGuard,
    guarding,
    read_bytes,
    sha256_of,
)
from copper_pilot_cli.shell_scope import classify_outside_workspace

if TYPE_CHECKING:
    # Deep Agents pulls in anthropic and langchain agents (~0.6s). Load it on the first tool call.
    from deepagents.backends import LocalShellBackend
    from deepagents.middleware.filesystem import FilesystemMiddleware
    from langchain.tools import ToolRuntime
    from langchain_core.tools import BaseTool


# Server-internal reads want the whole file, raw (no status header, no
# 100-line window), as the desktop harness returns it. "server_internal_text"
# covers the server's other reads (netlists, DRC/ERC reports): through the
# Deep Agents read, a page over its character budget got a truncation notice
# ABOVE the "@@ lines" header, and servers that only looked at line 1 took
# that page for the whole file, so sync_schematic_to_pcb parsed a cut netlist.
RAW_KICAD_READ_PURPOSES = frozenset(
    {
        "kicad_workspace_schematic",
        "kicad_workspace_pcb",
        "kicad_workspace_symbol_library",
        "kicad_workspace_footprint",
        "server_internal_text",
    }
)
# Files outside the workspace the hosted agent may read (never write): KiCad
# symbol / footprint libraries and 3D models, e.g. the stock libraries.
EXTERNAL_KICAD_LIBRARY_SUFFIXES = frozenset({".kicad_sym", ".kicad_mod", ".step", ".stp", ".wrl"})
# Headroom under the frame limit for the frame envelope and JSON escaping.
_DIRECT_READ_MAX_BYTES = MAX_TOOL_RESULT_BYTES - 64 * 1024


class ApprovalMode(StrEnum):
    """Local side-effect approval mode."""

    MANUAL = "manual"
    AUTO = "auto"
    YOLO = "yolo"


class ToolRejected(RuntimeError):
    """The user or local policy rejected a tool."""


class _Stale(Exception):
    """A write whose ``if_match`` is not the file's content any more."""


@dataclass(frozen=True, slots=True)
class ApprovalRequest:
    """One hosted tool call awaiting local review."""

    tool_call_id: str
    tool_name: str
    arguments: dict[str, Any]
    reason: str
    canonical_name: str | None = None
    # Set when a shell command reaches outside the workspace. Front ends show
    # it and must not offer an "always allow" for the request.
    outside_workspace: str | None = None
    # Strict approval only: exactly what will run (see ``approval_detail``).
    detail: ActionDetail | None = None
    # Strict approval only: refuse when nobody answered by then (``time.monotonic``).
    deadline: float | None = None


ApprovalHandler = Callable[[ApprovalRequest], Awaitable[bool]]
QuestionHandler = Callable[[Any], Awaitable[Any]]
# Answers ``search_chat_history`` from the chat's local transcript.
HistorySearchHandler = Callable[[dict[str, Any]], Any]
SEARCH_CHAT_HISTORY_TOOL = "search_chat_history"

_ALIASES = {
    "read": "read_file",
    "write": "write_file",
    "edit": "edit_file",
    "delete_file": "delete",
    "bash": "execute",
}
_READ_TOOLS = {"ls", "read_file", "glob", "grep", "read_binary_file"}
_MUTATION_TOOLS = {"write_file", "edit_file", "delete", "write_binary_file"}
_SHELL_CONTROL_RE = re.compile(r"(?:\n|\r|&&|\|\||[;&|`<>]|\$\(|\$\{)")
_ROUTINE_WRITE_SUFFIXES = frozenset(
    {
        ".c",
        ".cc",
        ".cpp",
        ".css",
        ".go",
        ".h",
        ".hpp",
        ".html",
        ".ipynb",
        ".java",
        ".js",
        ".jsx",
        ".json",
        ".kt",
        ".md",
        ".mdx",
        ".php",
        ".proto",
        ".py",
        ".rb",
        ".rs",
        ".rst",
        ".scss",
        ".sql",
        ".swift",
        ".tex",
        ".toml",
        ".ts",
        ".tsx",
        ".txt",
        ".vue",
        ".xml",
        ".yaml",
        ".yml",
    }
)
# Design files (KiCad and Altium). Auto treats them as routine writes only for
# writes that come from the user's own agent: a ``copperpilot_subagent`` turn
# or a CopperPilot edit tool on the tool socket (the bridge). A plain hosted
# turn under Auto still asks.
KICAD_DESIGN_SUFFIXES = frozenset(
    {
        ".kicad_sch",
        ".kicad_pcb",
        ".kicad_sym",
        ".kicad_mod",
        ".kicad_pro",
        ".kicad_dru",
        ".schdoc",
        ".pcbdoc",
        ".schlib",
        ".pcblib",
        ".prjpcb",
    }
)
# Compare-and-swap writes (``cas_writes_v1``): the refusal code a write gets
# when the file changed since the read whose hash it carries.
FILE_CHANGED_CODE = "FILE_CHANGED"
_CAS_READ_TOOLS = frozenset({"read_file", "read_binary_file"})
_CAS_WRITE_TOOLS = frozenset({"write_file", "edit_file", "write_binary_file"})
_DEPENDENCY_FILES = frozenset(
    {
        "cargo.lock",
        "cargo.toml",
        "go.mod",
        "go.sum",
        "package-lock.json",
        "package.json",
        "pnpm-lock.yaml",
        "poetry.lock",
        "pyproject.toml",
        "requirements.txt",
        "uv.lock",
        "yarn.lock",
    }
)
# KiCad project files without a suffix (written by register_*_library).
KICAD_DESIGN_NAMES = frozenset({"sym-lib-table", "fp-lib-table"})
# CopperPilot work folders whose files are routine for tool-socket writes
# (``kicad_writes``); ``.copperpilot/skills`` holds code and is not one.
# ``design`` holds the server design pipeline's spec, plans and review reports.
_COPPERPILOT_WORK_DIRS = frozenset({"tmp", "scratch", "notes", "plans", "references", "design"})

_SENSITIVE_PARTS = frozenset(
    {
        ".agents",
        ".buildkite",
        ".circleci",
        ".claude",
        ".copperpilot",
        ".deepagents",
        ".devcontainer",
        ".git",
        ".github",
        ".husky",
        ".ssh",
        ".vscode",
        "cron.d",
        "hooks",
        "launchagents",
        "launchdaemons",
        "systemd",
    }
)
_SENSITIVE_NAMES = frozenset(
    {
        ".bash_profile",
        ".bashrc",
        ".env",
        ".mcp.json",
        ".pre-commit-config.yaml",
        ".profile",
        ".zshrc",
        "action.yaml",
        "action.yml",
        "agents.md",
        "authorized_keys",
        "claude.md",
        "codeowners",
        "compose.yaml",
        "compose.yml",
        "conftest.py",
        "docker-compose.yaml",
        "docker-compose.yml",
        "dockerfile",
        "noxfile.py",
        "setup.py",
        "sitecustomize.py",
        "sudoers",
        "tox.ini",
        "usercustomize.py",
    }
)
_SCRIPT_SUFFIXES = frozenset({".bash", ".bat", ".cmd", ".command", ".fish", ".ps1", ".sh", ".zsh"})
# CopperPilot's own output files: what its server tools save besides text the
# routine rules already cover. Each entry is a folder plus a file type, and
# ``_own_output_allowed`` is the only user. Not here on purpose:
# ``.copperpilot/fab/<site>/consent.json``, the user's agreement to the use of
# their fab account, which must never be written without asking.
_ALTIUM_DOCUMENT_SUFFIXES = frozenset({".schdoc", ".pcbdoc", ".schlib", ".pcblib"})
_IMAGE_SUFFIXES = frozenset({".gif", ".jpeg", ".jpg", ".png", ".webp"})
_FAB_FILE_ENDINGS = ("-gerbers.zip", "-bom.csv", "-cpl.csv", "-lioncircuits.csv")
_NEW_RULE_LOCK_KEYS = frozenset({"version", "board", "locked_at", "reason", "rules", "approved"})
_DANGEROUS_EXECUTABLES = frozenset(
    {"rm", "dd", "mv", "cp", "chmod", "chown", "format", "mkfs", "shred", "git"}
)


def canonical_tool_name(tool_name: str) -> str:
    """Map the hosted harness vocabulary to Deep Agents tool names."""

    return _ALIASES.get(tool_name, tool_name)


def _resolve_path(root: Path, raw: object) -> Path | None:
    if not isinstance(raw, str) or not raw:
        return None
    try:
        candidate = Path(raw).expanduser()
        if not candidate.is_absolute():
            candidate = root / candidate
        return candidate.resolve(strict=False)
    except (OSError, RuntimeError, ValueError):
        return None


def _is_within(root: Path, path: Path) -> bool:
    try:
        path.relative_to(root)
    except ValueError:
        return False
    return True


def _routine_write_allowed(
    root: Path,
    arguments: dict[str, Any],
    *,
    kicad_writes: bool = False,
    skill_writes: bool = False,
) -> bool:
    path = _resolve_path(root, arguments.get("file_path"))
    if path is None or not _is_within(root, path):
        return False
    relative_parts = tuple(part.lower() for part in path.relative_to(root).parts)
    if (
        skill_writes
        and len(relative_parts) > 2
        and relative_parts[:2] == (".copperpilot", "skills")
        and not any(part in _SENSITIVE_PARTS for part in relative_parts[2:])
    ):
        # CopperPilot's skill installers (autorouter, library search, fab
        # order) write their own code here; the host approved that tool call.
        return True
    if (
        kicad_writes
        and len(relative_parts) > 2
        and relative_parts[0] == ".copperpilot"
        and relative_parts[1] in _COPPERPILOT_WORK_DIRS
    ):
        # The playbook stages design edits under .copperpilot/tmp/staging and
        # keeps notes and plans there: CopperPilot's own work folders, not
        # its skills (code), are routine for tool-socket writes.
        relative_parts = relative_parts[2:]
    if any(part in _SENSITIVE_PARTS for part in relative_parts):
        return False
    if path.name.lower() in _SENSITIVE_NAMES | _DEPENDENCY_FILES:
        return False
    if kicad_writes and (
        path.suffix.lower() in KICAD_DESIGN_SUFFIXES or path.name.lower() in KICAD_DESIGN_NAMES
    ):
        return True
    return path.suffix.lower() in _ROUTINE_WRITE_SUFFIXES - _SCRIPT_SUFFIXES


def _new_rule_lock(path: Path, content: object) -> bool:
    """Whether this write creates a board's rule lock and records no user answer.

    A lock makes CopperPilot ask before it loosens the board's rules, so creating
    one only adds a check. The same file later stores what the user approved:
    replacing it, or creating it with answers in it, is never routine.
    """
    if not isinstance(content, str) or path.exists():
        return False
    try:
        lock = json.loads(content)
    except (ValueError, RecursionError):
        return False
    return (
        isinstance(lock, dict) and set(lock) <= _NEW_RULE_LOCK_KEYS and lock.get("approved") == []
    )


def _own_output_allowed(root: Path, tool_name: str, arguments: dict[str, Any]) -> bool:
    """Output files CopperPilot's own tools save, each by folder and file type."""
    path = _resolve_path(root, arguments.get("file_path"))
    if path is None or not _is_within(root, path):
        return False
    parts = tuple(part.lower() for part in path.relative_to(root).parts)
    # ":" would name an NTFS stream of another file (``run.bat:x-bom.csv``).
    if not parts or parts[-1].startswith(".") or any(":" in part for part in parts):
        return False
    binary = tool_name == "write_binary_file"
    suffix = path.suffix.lower()
    if parts[0] != ".copperpilot":
        if not binary or any(part in _SENSITIVE_PARTS for part in parts):
            return False
        # Altium documents are binary; their text writes are routine already.
        return suffix in _ALTIUM_DOCUMENT_SUFFIXES or (
            parts[-2:-1] == ("fab",) and parts[-1].endswith(_FAB_FILE_ENDINGS)
        )
    if len(parts) < 3 or any(part in _SENSITIVE_PARTS for part in parts[1:]):
        return False
    folder = parts[1]
    if folder == "stage" and parts[2] == "altium":
        if binary:
            return len(parts) > 4 and suffix in _ALTIUM_DOCUMENT_SUFFIXES | {".prjpcb"}
        return parts[3:] == ("manifest.json",)
    if folder == "checkpoints" and len(parts) == 3:
        return suffix == (".best" if binary else ".json")
    if folder == "part_checks" and len(parts) == 3:
        return not binary and suffix == ".json"
    if folder == "rule_locks" and len(parts) == 3:
        return not binary and suffix == ".json" and _new_rule_lock(path, arguments.get("content"))
    return (
        binary
        and suffix in _IMAGE_SUFFIXES
        and (folder == "generated" or folder in _COPPERPILOT_WORK_DIRS)
    )


def _routine_scratch_delete(root: Path, arguments: dict[str, Any]) -> bool:
    path = _resolve_path(root, arguments.get("file_path"))
    if path is None or not _is_within(root, path):
        return False
    parts = tuple(part.lower() for part in path.relative_to(root).parts)
    return len(parts) > 2 and parts[0] == ".copperpilot" and parts[1] in {"tmp", "scratch"}


def _read_only_git_allowed(command: object, root: Path) -> bool:
    if not isinstance(command, str) or not command.strip() or _SHELL_CONTROL_RE.search(command):
        return False
    try:
        parts = shlex.split(command)
    except ValueError:
        return False
    if len(parts) < 2 or parts[0] != "git":
        return False
    if parts[1] not in {"diff", "log", "ls-files", "rev-parse", "show", "status"}:
        return False
    for token in parts[2:]:
        candidate = token.split("=", 1)[-1] if "=" in token else token
        if not (
            candidate.startswith(("/", "~", "../", "..\\"))
            or "/../" in candidate
            or "\\..\\" in candidate
        ):
            continue
        path = _resolve_path(root, candidate)
        if path is None or not _is_within(root, path):
            return False
    return True


def dangerous_shell_command(command: object) -> bool:
    """Classify shell commands using the desktop client's conservative tier."""
    if not isinstance(command, str) or not command.strip():
        return False
    try:
        parts = shlex.split(command)
    except ValueError:
        return True
    if not parts:
        return False
    executable = Path(parts[0]).name.lower()
    return executable in _DANGEROUS_EXECUTABLES


def outside_workspace_reason(command: object, workspace: Path) -> str | None:
    """Why an agent shell command reaches outside ``workspace``, or None."""

    try:
        home = Path.home()
    except (KeyError, RuntimeError):
        return None
    return classify_outside_workspace(command, workspace, home, allowed=(app_home(),))


def outside_workspace_blocked(reason: str) -> str:
    """Tool error for an outside-the-workspace command nobody can approve."""

    return f"blocked: outside the workspace ({reason}); ask the user first"


def routine_action(
    tool_name: str,
    arguments: dict[str, Any],
    workspace: Path | None = None,
    *,
    kicad_writes: bool = False,
    skill_writes: bool = False,
) -> bool:
    """Pinned dcode deterministic Auto policy for locally supported tools.

    ``kicad_writes`` also counts KiCad design files and CopperPilot's own output
    files (``_own_output_allowed``) as routine writes (tool-socket and
    ``copperpilot_subagent`` brokers). ``skill_writes`` also counts files under
    ``.copperpilot/skills/`` (the standalone MCP server, whose host approves each
    CopperPilot tool call, including the skill installers).
    """

    root = (workspace or Path.cwd()).resolve()
    canonical = canonical_tool_name(tool_name)
    if canonical in _READ_TOOLS:
        return True
    if (
        kicad_writes
        and canonical in {"write_file", "write_binary_file"}
        and _own_output_allowed(root, canonical, arguments)
    ):
        return True
    if canonical in {"write_file", "edit_file"}:
        return _routine_write_allowed(
            root, arguments, kicad_writes=kicad_writes, skill_writes=skill_writes
        )
    if canonical == "delete" and kicad_writes:
        # Tool-socket tools (kicad_copy, staging cleanup) delete their own
        # scratch files; only CopperPilot's tmp and scratch folders qualify.
        return _routine_scratch_delete(root, arguments)
    if canonical == "execute":
        return _read_only_git_allowed(arguments.get("command"), root)
    return False


class LocalToolBroker:
    """Thin CopperPilot protocol adapter over Deep Agents filesystem tools."""

    def __init__(
        self,
        workspace: Path,
        *,
        mode: ApprovalMode = ApprovalMode.MANUAL,
        approve: ApprovalHandler | None = None,
        ask_user: QuestionHandler | None = None,
        always_allow_shell_commands: bool = True,
        always_allow_dangerous_shell_commands: bool = False,
        routine_kicad_writes: bool = False,
        routine_skill_writes: bool = False,
        cas_writes: bool = True,
        strict: bool = False,
    ) -> None:
        self.workspace = workspace.resolve()
        # Every write, command and read outside the workspace asks, whatever ``mode``
        # says, with an exact description that is checked again before it runs.
        self.strict = strict
        # See ``routine_action``: KiCad design writes from a delegated subagent turn.
        self.routine_kicad_writes = routine_kicad_writes
        # See ``routine_action``: skill installs (standalone MCP server only).
        self.routine_skill_writes = routine_skill_writes
        # ``cas_writes_v1``: reads return ``content_sha256``; writes honour ``if_match``.
        self.cas_writes = cas_writes
        self.mode = mode
        self.approve = approve or self._reject
        self.ask_user = ask_user or self._no_question_handler
        self.always_allow_shell_commands = always_allow_shell_commands
        self.always_allow_dangerous_shell_commands = always_allow_dangerous_shell_commands
        # Answers of this turn by ``_call_key``: a call sent again gets its first answer.
        self._results: dict[Any, Any] = {}
        self._inflight: dict[Any, asyncio.Task[Any]] = {}
        # Actions refused because nobody could answer the approval (headless, MCP).
        self.unanswered = 0
        # Batched tool calls run concurrently; prompts to the user must not.
        self._prompt_lock = asyncio.Lock()
        # Strict approval: a write runs before the next one is described, so a
        # batch of edits to one file does not invalidate its own approvals.
        self._strict_write_lock = asyncio.Lock()
        self.background = BackgroundProcessManager()
        # Where the background commands of the chat's local agent are kept, for a client that
        # wants to see or end them. None: the agent's broker keeps its own, as always.
        self.agent_background: BackgroundProcessManager | None = None
        self.foreground_seconds = DEFAULT_FOREGROUND_SECONDS
        self._middleware: FilesystemMiddleware[Any, Any] | None = None
        self._native_backend: LocalShellBackend | None = None
        self._native_tools: dict[str, BaseTool] | None = None
        # Set by the chat graph for the duration of a turn (chat context protocol v1).
        self.history_search: HistorySearchHandler | None = None

    @property
    def _tools(self) -> dict[str, BaseTool]:
        if self._native_tools is None:
            self._configure_native_tools()
        assert self._native_tools is not None
        return self._native_tools

    @property
    def _backend(self) -> LocalShellBackend:
        if self._native_backend is None:
            self._configure_native_tools()
        assert self._native_backend is not None
        return self._native_backend

    def _configure_native_tools(self) -> None:
        from deepagents.middleware.filesystem import FilesystemMiddleware

        from copper_pilot_cli.guarded_backend import GuardedBackend

        self._native_backend = GuardedBackend(
            root_dir=self.workspace,
            virtual_mode=True,
            timeout=120,
            max_output_bytes=5_000_000,
            inherit_env=True,
            env=shell_environment(),
        )
        self._native_backend.pin_reads = self.strict
        self._middleware = FilesystemMiddleware(
            backend=self._native_backend,
            tools="all",
            max_execute_timeout=3600,
            grep_max_count=1000,
        )
        self._native_tools = {tool.name: tool for tool in self._middleware.tools}

    def set_workspace(self, workspace: Path) -> None:
        """Rebind native tools to a newly selected workspace."""

        self.workspace = workspace.resolve()
        self._middleware = None
        self._native_backend = None
        self._native_tools = None

    def set_shell_auto_allow(self, *, normal: bool, dangerous: bool) -> None:
        self.always_allow_shell_commands = normal
        self.always_allow_dangerous_shell_commands = dangerous

    async def _reject(self, _request: ApprovalRequest) -> bool:
        return False

    @property
    def has_approver(self) -> bool:
        """False in headless and MCP runs, where nobody can answer a prompt."""

        return getattr(self.approve, "__func__", None) is not LocalToolBroker._reject

    async def _no_question_handler(self, _question: Any) -> Any:
        raise ToolRejected(
            "Interactive clarification is unavailable in headless and MCP runs. "
            "Continue this thread in the CopperPilot TUI to answer."
        )

    def begin_turn(self) -> None:
        """Scope idempotent tool-call results to one hosted turn."""

        if self._inflight:
            raise RuntimeError("Cannot begin a turn while a local tool is running.")
        self.forget_results()

    def forget_results(self) -> None:
        """Run every later call, also one that looks like an earlier turn's."""
        self._results.clear()

    async def cancel_all(self) -> None:
        """Cancel adapter-owned in-flight calls.

        Deep Agents owns operation execution; this adapter owns only awaiting tasks.
        """

        tasks = list(self._inflight.values())
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        await self.background.kill_all()

    async def close(self) -> None:
        """The chat is closed: nothing it started goes on."""
        await self.cancel_all()
        await self.background.close()

    async def execute(self, request: ToolRequest, *, replay: bool = True) -> Any:
        """Run one call, or return its answer when the same call is sent again.

        Another action under a used id is a call of its own, never the old answer.
        ``replay=False`` is for callers that send every call once.
        """
        if not replay:
            key: Any = object()
            task = asyncio.create_task(self._execute_once(request))
            self._inflight[key] = task
            try:
                return await task
            finally:
                self._inflight.pop(key, None)
        key = _call_key(request)
        if key in self._results:
            return self._results[key]
        if key in self._inflight:
            return await self._inflight[key]
        task = asyncio.create_task(self._execute_once(request))
        self._inflight[key] = task
        try:
            result = await task
            self._results[key] = result
            return result
        finally:
            self._inflight.pop(key, None)

    async def _authorized(
        self,
        request: ToolRequest,
        canonical_name: str,
        *,
        external: bool = False,
        target: str = "",
    ) -> None:
        if external:
            if self._is_external_kicad_library_read(request, canonical_name, target):
                return
            raise ToolRejected("Paths outside the workspace are not available.")
        if canonical_name == "execute":
            scope = outside_workspace_reason(request.arguments.get("command"), self.workspace)
            if scope is not None:
                if not self._auto_allows_dangerous_shell():
                    await self._authorize_outside_workspace(request, canonical_name, scope)
                return
        gated = canonical_name in _MUTATION_TOOLS or canonical_name == "execute"
        if not gated or self.mode is ApprovalMode.YOLO:
            return
        if self.mode is ApprovalMode.AUTO:
            if canonical_name == "execute":
                danger = dangerous_shell_command(request.arguments.get("command"))
                if danger and self.always_allow_dangerous_shell_commands:
                    return
                if not danger and self.always_allow_shell_commands:
                    return
            elif routine_action(
                canonical_name,
                request.arguments,
                self.workspace,
                kicad_writes=self.routine_kicad_writes,
                skill_writes=self.routine_skill_writes,
            ):
                return
        if not self.has_approver:
            # Say why: the agent must not take this for a missing program or file.
            self.unanswered += 1
            raise ToolRejected(
                f"{request.tool_name} was not run: it needs approval in {self.mode.value} mode "
                "and nobody can answer here."
            )
        async with self._prompt_lock:
            approved = await self.approve(
                ApprovalRequest(
                    tool_call_id=request.tool_call_id,
                    tool_name=request.tool_name,
                    arguments=request.arguments,
                    reason="Local side effect",
                    canonical_name=canonical_name,
                )
            )
        if not approved:
            raise ToolRejected(f"{request.tool_name} was rejected.")

    def _auto_allows_dangerous_shell(self) -> bool:
        """Whether dangerous shell commands run without asking in this mode."""

        if self.mode is ApprovalMode.YOLO:
            return True
        return self.mode is ApprovalMode.AUTO and self.always_allow_dangerous_shell_commands

    async def _authorize_outside_workspace(
        self,
        request: ToolRequest,
        canonical_name: str,
        scope: str,
    ) -> None:
        """Ask every time (no session-wide allow); refuse when nobody can answer.

        Only reached when dangerous shell commands are not auto-allowed: YOLO,
        or Auto with "always allow dangerous shell commands", runs them as-is.
        """

        if not self.has_approver:
            raise ToolRejected(outside_workspace_blocked(scope))
        async with self._prompt_lock:
            approved = await self.approve(
                ApprovalRequest(
                    tool_call_id=request.tool_call_id,
                    tool_name=request.tool_name,
                    arguments=request.arguments,
                    reason=f"Outside the workspace: {scope}",
                    canonical_name=canonical_name,
                    outside_workspace=scope,
                )
            )
        if not approved:
            raise ToolRejected(f"blocked: outside the workspace ({scope}); the user declined")

    def _strictly_gated(
        self, request: ToolRequest, canonical_name: str, external: bool, target: str
    ) -> bool:
        if external:
            # Other paths outside the workspace are refused by ``_authorized``.
            return self._is_external_kicad_library_read(request, canonical_name, target)
        return canonical_name in _MUTATION_TOOLS or canonical_name == "execute"

    async def _execute_strict(
        self, request: ToolRequest, canonical_name: str, external: bool, guard: WriteGuard
    ) -> Any:
        """Ask with the exact action, check that nothing moved, then run that action."""
        # What is shown is what runs: nobody else holds these arguments.
        request = request.model_copy(update={"arguments": copy.deepcopy(request.arguments)})
        # Counted from the arrival: time spent waiting for earlier writes is gone too.
        deadline = time.monotonic() + APPROVAL_TIMEOUT_SECONDS
        if canonical_name not in _MUTATION_TOOLS:
            return await self._ask_and_run(request, canonical_name, external, guard, deadline)
        async with self._strict_write_lock:
            return await self._ask_and_run(request, canonical_name, external, guard, deadline)

    async def _ask_and_run(
        self,
        request: ToolRequest,
        canonical_name: str,
        external: bool,
        guard: WriteGuard,
        deadline: float,
    ) -> Any:
        try:
            detail = await asyncio.to_thread(
                describe_action, self.workspace, canonical_name, request.arguments
            )
        except NotShowable as exc:
            raise ToolRejected(f"{request.tool_name} was refused: {exc}.") from exc
        # Its folders stay open from here until the action is done.
        with contextlib.closing(detail):
            await self._authorize_strict(request, canonical_name, detail, deadline)
            return await self._dispatch_strict(request, canonical_name, external, detail, guard)

    async def _authorize_strict(
        self, request: ToolRequest, canonical_name: str, detail: ActionDetail, deadline: float
    ) -> None:
        # A link may have moved since the call was sorted into inside and outside.
        for item in detail.paths:
            library = canonical_name in _READ_TOOLS and self._is_external_kicad_library_read(
                request, canonical_name, item.path
            )
            if not item.inside and not library:
                raise ToolRejected("Paths outside the workspace are not available.")
        expected = self._if_match(request) if canonical_name in _CAS_WRITE_TOOLS else None
        if expected is not None and detail.paths[0].sha256 != expected:
            raise _Stale
        scope = (
            outside_workspace_reason(detail.command, self.workspace)
            if canonical_name == "execute"
            else next((f"reads {item.path}" for item in detail.paths if not item.inside), None)
        )
        approved = await self.approve(
            ApprovalRequest(
                tool_call_id=request.tool_call_id,
                tool_name=request.tool_name,
                arguments=copy.deepcopy(request.arguments),
                reason=f"Outside the workspace: {scope}" if scope else "Local side effect",
                canonical_name=canonical_name,
                outside_workspace=scope,
                detail=detail,
                deadline=deadline,
            )
        )
        if not approved:
            raise ToolRejected(f"{request.tool_name} was rejected.")
        changed = await asyncio.to_thread(changed_since, self.workspace, detail)
        if changed is not None:
            raise ToolRejected(_changed_while_asking(changed))

    async def _dispatch_strict(
        self,
        request: ToolRequest,
        canonical_name: str,
        external: bool,
        detail: ActionDetail,
        guard: WriteGuard,
    ) -> Any:
        """Run the approved action on the approved target, whatever the path leads to now."""
        arguments, _now_external = self._normalize_arguments(request, canonical_name)
        arguments.pop("if_match", None)
        if canonical_name == "execute":
            return await self._dispatch(request, canonical_name, arguments, external, guard)
        target = detail.paths[0]
        guard.path = Path(target.path)
        arguments["file_path"] = (
            target.path if external else "/" + guard.path.relative_to(self.workspace).as_posix()
        )
        if canonical_name in _READ_TOOLS:
            return await self._read_approved(request, canonical_name, target, guard)
        if target.state not in {"file", "missing"} and canonical_name != "delete":
            return {"error": f"{target.path} is not a file."}
        guard.expected = Expected(target.sha256, target.folders)
        guard.check = lambda parent: is_still(target, parent)
        result = await self._dispatch(request, canonical_name, arguments, external, guard)
        if isinstance(guard.failure, (TargetMoved, TargetChanged)):
            raise ToolRejected(_changed_while_asking(target.path)) from guard.failure
        if isinstance(guard.failure, TargetBusy):
            return {"error": f"{guard.failure}, try again"}
        return result

    async def _read_approved(
        self, request: ToolRequest, canonical_name: str, target: PathState, guard: WriteGuard
    ) -> Any:
        """Read a file outside the project that the user allowed, and only that content."""
        if target.state == "missing":
            return {"error": f"Error: File '{target.path}' not found"}
        try:
            data = await asyncio.to_thread(read_bytes, Path(target.path))
        except OSError as exc:
            raise ToolRejected(_changed_while_asking(target.path)) from exc
        if hashlib.sha256(data).hexdigest() != target.sha256:
            raise ToolRejected(_changed_while_asking(target.path))
        return self._read_result(request, canonical_name, target.path, data, guard)

    def _virtual_path(self, raw: object) -> tuple[str, bool]:
        resolved = _resolve_path(self.workspace, raw)
        if resolved is None:
            raise ValueError("file_path must be a non-empty valid path.")
        external = not _is_within(self.workspace, resolved)
        if external:
            return str(resolved), True
        relative = resolved.relative_to(self.workspace)
        return "/" + PurePosixPath(relative).as_posix(), False

    def _normalize_arguments(
        self,
        request: ToolRequest,
        canonical_name: str,
    ) -> tuple[dict[str, Any], bool]:
        arguments = dict(request.arguments)
        external = False
        if canonical_name in {
            "read_file",
            "write_file",
            "edit_file",
            "delete",
            "read_binary_file",
            "write_binary_file",
        }:
            arguments["file_path"], external = self._virtual_path(arguments.get("file_path"))
        elif canonical_name == "ls":
            arguments["path"], external = self._virtual_path(arguments.get("path") or ".")
        elif canonical_name in {"glob", "grep"} and arguments.get("path") is not None:
            arguments["path"], external = self._virtual_path(arguments["path"])
        if canonical_name == "execute":
            timeout_ms = request.timeout_ms or arguments.pop("timeout_ms", None)
            if timeout_ms is not None and "timeout" not in arguments:
                arguments["timeout"] = max(1, (int(timeout_ms) + 999) // 1000)
        elif canonical_name == "read_file" and arguments.get("offset") is not None:
            # CopperPilot's desktop harness uses 1-indexed offsets; Deep Agents uses
            # zero-indexed offsets.
            arguments["offset"] = max(int(arguments["offset"]) - 1, 0)
        return arguments, external

    def _runtime(self, request: ToolRequest) -> ToolRuntime[Any, dict[str, Any]]:
        from langchain.tools import ToolRuntime

        return ToolRuntime(
            state={},
            context=None,
            config={},
            stream_writer=lambda _value: None,
            tool_call_id=request.tool_call_id,
            store=None,
            tools=list(self._tools.values()),
        )

    @staticmethod
    def _message_result(message: ToolMessage) -> dict[str, Any]:
        if message.status == "error":
            return {"error": str(message.content)}
        result: dict[str, Any] = {"result": message.content}
        artifact = message.artifact
        if isinstance(artifact, dict):
            for key in ("exit_code", "truncated"):
                if key in artifact:
                    result[key] = artifact[key]
        return result

    async def _execute_native(
        self,
        request: ToolRequest,
        canonical_name: str,
        arguments: dict[str, Any],
    ) -> dict[str, Any]:
        native_tool = self._tools.get(canonical_name)
        if native_tool is None:
            raise ValueError(f"Unsupported local tool: {request.tool_name}")
        payload = {
            "type": "tool_call",
            "id": request.tool_call_id,
            "name": canonical_name,
            "args": {**arguments, "runtime": self._runtime(request)},
        }
        message = await native_tool.ainvoke(payload)
        if not isinstance(message, ToolMessage):
            raise TypeError(f"{canonical_name} returned an invalid result.")
        return self._message_result(message)

    async def _execute_once(self, request: ToolRequest) -> Any:
        if request.tool_name == "ask_user_question":
            async with self._prompt_lock:
                return await self.ask_user(request.arguments)
        if request.tool_name == SEARCH_CHAT_HISTORY_TOOL:
            # Read-only and local: it searches this chat's own transcript.
            if self.history_search is None:
                raise ToolRejected("Chat history search is unavailable in this session.")
            return self.history_search(dict(request.arguments))

        canonical_name = canonical_tool_name(request.tool_name)
        arguments, external = self._normalize_arguments(request, canonical_name)
        try:
            return await self._run_local(request, canonical_name, arguments, external)
        except _Stale:
            shown = str(request.arguments.get("file_path") or arguments["file_path"])
            return {
                "error": f"{shown} changed since it was read; re-read and retry",
                "code": FILE_CHANGED_CODE,
            }

    async def _run_local(
        self,
        request: ToolRequest,
        canonical_name: str,
        arguments: dict[str, Any],
        external: bool,
    ) -> Any:
        if canonical_name == "execute":
            known = kicad_probe.remembered(arguments.get("command"), self.workspace)
            if known is not None:  # nothing runs, so nobody is asked
                return known
        guard = WriteGuard()
        arguments.pop("if_match", None)
        target = str(arguments.get("file_path") or "")
        if self.strict and self._strictly_gated(request, canonical_name, external, target):
            result = await self._execute_strict(request, canonical_name, external, guard)
        else:
            expected = self._if_match(request) if canonical_name in _CAS_WRITE_TOOLS else None
            # Nobody is asked about a write that is stale already. Files outside the
            # project are never looked at: the write is refused below.
            if expected is not None and not external:
                current = file_sha256(self._disk_path(arguments["file_path"], external))
                if current != expected:
                    raise _Stale
                guard.expected = Expected(expected)
            await self._authorized(request, canonical_name, external=external, target=target)
            result = await self._dispatch(request, canonical_name, arguments, external, guard)
            if isinstance(guard.failure, (TargetMoved, TargetChanged)):
                raise _Stale from guard.failure
        if (
            self.cas_writes
            and canonical_name in _CAS_READ_TOOLS | _CAS_WRITE_TOOLS
            and isinstance(result, dict)
            and not result.get("error")
            # Reads: the bytes read; writes: the bytes written (the next if_match).
            and guard.digest is not None
        ):
            result = {**result, "content_sha256": guard.digest}
        return result

    def _if_match(self, request: ToolRequest) -> str | None:
        """The content the caller last read, when it asks for compare-and-swap."""
        expected = request.if_match or request.arguments.get("if_match")
        if not self.cas_writes or not isinstance(expected, str) or not expected:
            return None
        return expected.strip().lower()

    async def _dispatch(
        self,
        request: ToolRequest,
        canonical_name: str,
        arguments: dict[str, Any],
        external: bool,
        guard: WriteGuard,
    ) -> Any:
        if canonical_name == "execute":
            return await self._execute_shell(arguments)
        if canonical_name == "read_binary_file" or (
            canonical_name == "read_file"
            and (external or request.arguments.get("purpose") in RAW_KICAD_READ_PURPOSES)
        ):
            path = self._disk_path(arguments["file_path"], external)
            shown = str(path) if canonical_name == "read_file" else arguments["file_path"]
            try:
                # Strict: never through a link that was put there after the check.
                data = await asyncio.to_thread(
                    lambda: read_bytes(path) if self.strict else path.read_bytes()
                )
            except FileNotFoundError:
                return {"error": f"Error: File '{shown}' not found"}
            except OSError as exc:
                return {"error": f"Error reading {shown}: {exc}"}
            return self._read_result(request, canonical_name, shown, data, guard)
        if canonical_name == "read_file":
            return await self._read_native(request, arguments, guard)
        with guarding(guard):
            if canonical_name == "write_binary_file":
                return await self._write_binary(arguments)
            return await self._execute_native(request, canonical_name, arguments)

    async def _read_native(
        self, request: ToolRequest, arguments: dict[str, Any], guard: WriteGuard
    ) -> dict[str, Any]:
        """Deep Agents' read, with a hash only when the file held still meanwhile."""
        path = self._disk_path(arguments["file_path"], False)
        before = file_sha256(path) if self.cas_writes else None
        result = await self._execute_native(request, "read_file", arguments)
        if before is not None and file_sha256(path) == before:
            guard.digest = before
        return result

    def _read_result(
        self,
        request: ToolRequest,
        canonical_name: str,
        shown: str,
        data: bytes,
        guard: WriteGuard,
    ) -> dict[str, Any]:
        guard.digest = hashlib.sha256(data).hexdigest()
        if canonical_name == "read_binary_file":
            return self._binary_result(shown, data)
        return self._text_window(
            data, offset=request.arguments.get("offset"), limit=request.arguments.get("limit")
        )

    async def _execute_shell(self, arguments: dict[str, Any]) -> dict[str, Any]:
        """Run a shell command with the desktop foreground-to-background contract.

        The hosted agent's ``timeout`` is the foreground window: a command that
        outlives it keeps running in the background unless the request asked
        for ``kill_on_timeout`` or ``background: false``.
        """
        command = arguments.get("command")
        if not isinstance(command, str) or not command.strip():
            return {"error": "execute: command is required"}
        timeout = arguments.get("timeout")
        foreground = self.foreground_seconds
        if isinstance(timeout, (int, float)) and timeout > 0:
            foreground = float(timeout)
        kill_on_timeout = (
            arguments.get("kill_on_timeout") is True or arguments.get("background") is False
        )
        result = await run_shell(
            command,
            self.workspace,
            manager=self.background,
            foreground_seconds=foreground,
            kill_on_timeout=kill_on_timeout,
            description=str(arguments.get("description") or ""),
        )
        await asyncio.to_thread(kicad_probe.remember, command, self.workspace, result)
        return result

    @staticmethod
    def _is_external_kicad_library_read(
        request: ToolRequest, canonical_name: str, target: str
    ) -> bool:
        """Only flagged, read-only requests for KiCad library files leave the workspace.

        ``target`` is the canonical path that will be read. Its name decides:
        ``part.kicad_sym`` may be a link to anything.
        """
        if canonical_name not in {"read_file", "read_binary_file"}:
            return False
        if request.arguments.get("external") is not True:
            return False
        raw = str(request.arguments.get("file_path"))
        suffixes = {PurePosixPath(raw).suffix.lower(), Path(target).suffix.lower()}
        return suffixes <= EXTERNAL_KICAD_LIBRARY_SUFFIXES

    def _disk_path(self, file_path: str, external: bool) -> Path:
        """Map a normalized path (absolute when external, else "/rel") to disk."""
        if external:
            return Path(file_path)
        return self.workspace / file_path.lstrip("/")

    @staticmethod
    def _text_window(data: bytes, *, offset: Any = None, limit: Any = None) -> dict[str, Any]:
        """Raw text for internal KiCad reads, whole or one frame-sized page.

        A first read that fits one frame returns the whole file with no
        header, like the desktop harness. Anything bigger, and any request
        with offset/limit (1-indexed, from the server's pager), returns
        lines under an "@@ lines a-b of N | next offset b @@" header; the
        server asks again from line b + 1. External stock libraries
        (Connector_Generic.kicad_sym is 6.7 MB) take this path too, which the
        Deep Agents read cannot (it only sees the workspace).
        """
        text = data.decode("utf-8", errors="replace")
        paged = offset is not None or limit is not None
        if not paged and len(json.dumps(text)) <= _DIRECT_READ_MAX_BYTES:
            return {"result": text}
        lines = text.split("\n")
        start = max(int(offset or 1), 1)
        stop = len(lines)
        if limit is not None:
            stop = min(stop, start - 1 + max(int(limit), 1))
        budget = _DIRECT_READ_MAX_BYTES - 256
        shown: list[str] = []
        used = 0
        for line in lines[start - 1 : stop]:
            cost = len(json.dumps(line))
            if shown and used + cost > budget:
                break
            shown.append(line)
            used += cost
        end = start + len(shown) - 1
        span = f"lines {start}-{end} of {len(lines)}"
        if end < len(lines):
            span += f" | next offset {end}"
        return {"result": f"@@ {span} @@\n" + "\n".join(shown)}

    @staticmethod
    def _binary_result(file_path: str, data: bytes) -> dict[str, Any]:
        # The file's bytes: the native read is a text window (2000 lines by
        # default), which silently cut text files and mangled unknown binaries.
        if (len(data) + 2) // 3 * 4 > _DIRECT_READ_MAX_BYTES:
            return {
                "error": f"{file_path} is too large to send ({len(data)} bytes; "
                f"limit is about {_DIRECT_READ_MAX_BYTES * 3 // 4} bytes)."
            }
        mime_type = mimetypes.guess_type(file_path)[0] or "application/octet-stream"
        return {
            "result": f"data:{mime_type};base64,{base64.b64encode(data).decode()}",
            "encoding": "base64",
            "mime_type": mime_type,
            "byte_length": len(data),
        }

    async def _write_binary(self, arguments: dict[str, Any]) -> dict[str, Any]:
        assert self._backend is not None
        encoding = str(arguments.get("encoding") or "base64")
        if encoding != "base64":
            return {"error": f"write_binary_file: unsupported encoding '{encoding}'"}
        encoded = str(arguments.get("data") or arguments.get("content") or "")
        if not encoded:
            return {"error": "write_binary_file: data is required (base64 string)"}
        try:
            content = base64.b64decode("".join(encoded.split()), validate=True)
        except ValueError as exc:
            return {"error": f"write_binary_file: invalid base64 payload: {exc}"}
        responses = await self._backend.aupload_files([(arguments["file_path"], content)])
        response = responses[0]
        if response.error:
            return {"error": str(response.error)}
        mime_type = (
            str(arguments.get("mime_type") or "")
            or mimetypes.guess_type(arguments["file_path"])[0]
            or "application/octet-stream"
        )
        return {
            "result": f"Updated file {response.path}",
            "encoding": "base64",
            "mime_type": mime_type,
            "byte_length": len(content),
        }


def file_sha256(path: Path) -> str | None:
    """Hex sha256 of a file's bytes, or None when it cannot be read."""
    try:
        with path.open("rb") as handle:
            return sha256_of(handle.fileno())
    except OSError:
        return None


def _call_key(request: ToolRequest) -> tuple[str, str]:
    """A call's id with a digest of all it asks for."""
    body = json.dumps(
        [request.tool_name, request.arguments, request.if_match, request.timeout_ms],
        sort_keys=True,
        default=str,
    )
    return request.tool_call_id, hashlib.sha256(body.encode("utf-8", "replace")).hexdigest()


def _changed_while_asking(path: str) -> str:
    return (
        f"{path} changed while the approval was open, so nothing was done. Read it again and retry."
    )


def normalized_tool_names(names: Sequence[str]) -> list[str]:
    """Return canonical names while preserving request order."""

    return [canonical_tool_name(name) for name in names]


__all__ = [
    "FILE_CHANGED_CODE",
    "KICAD_DESIGN_SUFFIXES",
    "ApprovalMode",
    "ApprovalRequest",
    "LocalToolBroker",
    "ToolRejected",
    "canonical_tool_name",
    "classify_outside_workspace",
    "dangerous_shell_command",
    "file_sha256",
    "normalized_tool_names",
    "outside_workspace_blocked",
    "outside_workspace_reason",
    "routine_action",
]
