"""CopperPilot CLI entrypoint."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import importlib.metadata
import importlib.util
import json
import os
import shutil
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
from langchain_core.messages import HumanMessage
from rich.console import Console
from rich.prompt import Confirm

from copper_pilot_cli._version import __version__
from copper_pilot_cli.agents import AgentSelection, Provider
from copper_pilot_cli.chat_context import (
    COMPACTION_EVENT,
    CONTEXT_COMPACTED_KIND,
    compaction_notice,
)
from copper_pilot_cli.copper_account import forget_account
from copper_pilot_cli.copper_app import CopperPilotApp
from copper_pilot_cli.copper_auth import (
    AuthenticationError,
    DeviceLogin,
    clear_credential,
    cli_login_source,
    load_credential,
    validate_credential,
)
from copper_pilot_cli.copper_config import AGENT_USAGE_REPORTS_ENV, api_base_url
from copper_pilot_cli.copper_graph import (
    CAPACITY_WAIT_EVENT,
    PROVIDER_BUSY_PAUSED_MESSAGE,
    RESUME_EVENT,
    RETRY_EVENT,
    create_copper_graph,
    headless_resume_policy,
)
from copper_pilot_cli.copper_json import login_json, logout_json, status_json, usage_command
from copper_pilot_cli.copper_models import (
    BUNDLED_MODELS,
    is_model_fallback_event,
    load_chat_model_catalog,
    model_fallback_notice,
    model_selector_enabled,
    normalize_model_id,
)
from copper_pilot_cli.copper_preferences import (
    save_agent_selection,
    saved_agent_options,
    saved_approval_mode,
    shell_auto_allow_settings,
)
from copper_pilot_cli.copper_protocol import PROVIDER_BUSY_CODE, CopperEffort, CopperMode, EventKind
from copper_pilot_cli.copper_status_events import (
    SubagentStatus,
    normalize_subagent_status,
    subagent_progress_label,
)
from copper_pilot_cli.copper_tools import ApprovalMode, LocalToolBroker
from copper_pilot_cli.copper_update import check_for_update, notify_background_update
from copper_pilot_cli.copper_workspace import (
    canonical_workspace,
    discover_workspace,
    remember_workspace,
)
from copper_pilot_cli.diagnostics import configure_diagnostics
from copper_pilot_cli.hosted_text import (
    event_as_shown,
    event_for_json,
    event_marks,
    message_as_shown,
    panels,
    titles_of,
)
from copper_pilot_cli.langchain import CopperPilotAgent
from copper_pilot_cli.sessions import (
    NotEnoughSpaceError,
    SessionsBusyError,
    compact_database,
    db_file_size,
    delete_thread,
    exclusive_sessions,
    generate_thread_id,
    get_db_path,
    list_threads,
)
from copper_pilot_cli.system_trust import use_system_trust_store

console = Console()

ACP_INSTALL_HINT = (
    "the ACP server needs the optional dependency; install it with "
    'pip install "copper-pilot-cli[acp]"'
)


def load_acp_runner() -> Callable[..., None]:
    """Import the ACP entrypoint lazily so the base install stays SDK-free."""
    try:
        from copper_pilot_cli.copper_acp import run_acp
    except ModuleNotFoundError as exc:
        if exc.name and exc.name.split(".")[0] == "acp":
            raise ModuleNotFoundError(ACP_INSTALL_HINT, name=exc.name) from exc
        raise
    return run_acp


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(
        prog="copper-pilot",
        description="CopperPilot hosted agent in the terminal.",
        epilog="Subcommands: copper-pilot auth [login|logout|status]; "
        "copper-pilot threads list|delete; copper-pilot mcp; copper-pilot acp; "
        "copper-pilot validate [workspace] (read-only stage-gated review); "
        "copper-pilot update [--check] [--yes].",
    )
    result.add_argument(
        "workspace",
        nargs="?",
        default=".",
        help="Workspace directory (default: current directory)",
    )
    result.add_argument("-m", "--message", help="Message to send")
    result.add_argument(
        "-r",
        "--resume",
        nargs="?",
        const="recent",
        help=(
            "Resume a thread; omit the id to continue the most recent one. With -n and "
            "no --message, resume the thread's unfinished turn (after a crash, Ctrl-C or "
            "a dropped connection) instead of starting a new one"
        ),
    )
    result.add_argument(
        "-n",
        "--non-interactive",
        action="store_true",
        help="Run without the Textual UI (requires --message)",
    )
    result.add_argument(
        "--quiet",
        action="store_true",
        help="Hide status and reasoning lines in headless streaming output",
    )
    result.add_argument(
        "--no-stream",
        action="store_true",
        help="Print the final assistant message instead of streaming",
    )
    result.add_argument("--json", action="store_true", help="Emit JSON events")
    result.add_argument(
        "--mode",
        choices=[item.value for item in CopperMode],
        default="agent",
        help="Hosted chat mode (default: agent)",
    )
    result.add_argument(
        "--effort",
        choices=[item.value for item in CopperEffort],
        default=None,
        help="Hosted chat effort (default: balanced; intelligence requires a paid plan)",
    )
    if model_selector_enabled():
        result.add_argument(
            "--model",
            default=None,
            metavar="MODEL",
            help=(
                "Intelligence model id; implies --effort intelligence. Known ids: "
                + ", ".join(model.id for model in BUNDLED_MODELS)
            ),
        )
    result.add_argument(
        "--provider",
        choices=[item.value for item in Provider],
        default=None,
        help=(
            "Who runs the agent: copperpilot (default), claude (your installed Claude Code, "
            'needs pip install "copper-pilot-cli[claude]") or codex, opencode, antigravity, acp'
        ),
    )
    result.add_argument(
        "--agent-model",
        default=None,
        metavar="MODEL",
        help="Model of the local agent (default: the provider's default)",
    )
    result.add_argument(
        "--agent-effort",
        default=None,
        metavar="LEVEL",
        help="Reasoning effort of the local agent (low, medium, high, xhigh, max)",
    )
    result.add_argument(
        "--fast-mode",
        action="store_true",
        help="Claude Fast mode, for models that support it",
    )
    result.add_argument(
        "-y",
        "--auto-approve",
        action="store_true",
        help="Permit routine local writes; still prompt for unknown actions",
    )
    result.add_argument(
        "--yolo",
        action="store_true",
        help="Permit local side effects without prompting",
    )
    result.add_argument("--version", action="version", version=__version__)
    result.set_defaults(command=None)
    return result


def command_parser(command: str) -> argparse.ArgumentParser:
    descriptions = {
        "auth": "Device login for the hosted CopperPilot agent.",
        "usage": "Show your CopperPilot plan, usage limits and when they reset.",
        "threads": "List, delete or compact CopperPilot chat threads.",
        "mcp": (
            "Run a stdio MCP server with CopperPilot's design tools for Claude Code, "
            "Cursor, Codex or any MCP host (login included: copperpilot_login)."
        ),
        "acp": "Run a stdio ACP (Agent Client Protocol) server for editors such as Zed.",
        "update": "Check for or install the latest CopperPilot CLI release.",
    }
    if command == "validate":
        from copper_pilot_cli.validate.cli import build_parser

        return build_parser()
    epilogs = {
        "acp": (
            "ACP clients that append a login method's arguments to the agent command "
            "may run `copper-pilot acp auth login`; it behaves like `copper-pilot auth login`."
        ),
    }
    result = argparse.ArgumentParser(
        prog=f"copper-pilot {command}",
        description=descriptions.get(command, ""),
        epilog=epilogs.get(command),
    )
    result.set_defaults(workspace=".", message=None, command=command)
    if command == "mcp":
        result.add_argument(
            "action",
            nargs="?",
            choices=["install"],
            default=None,
            help=(
                "install: register the server with Claude Code (claude mcp add --scope "
                "user) and log in to CopperPilot; omit to serve MCP on stdio"
            ),
        )
        result.add_argument(
            "--scope",
            choices=["user", "project", "local"],
            default="user",
            help="install: Claude Code config scope (default: user, every project)",
        )
        result.add_argument(
            "--no-login",
            action="store_true",
            help="install: only register the server; log in later",
        )
        result.add_argument(
            "--conductor",
            action="store_true",
            help=(
                "Serve the older delegating tools (ask, plan, run, resume, validate, "
                "threads_list) that hand whole tasks to the hosted CopperPilot agent, "
                "instead of the design tools"
            ),
        )
        result.add_argument(
            "--tools-session",
            action="store_true",
            help=argparse.SUPPRESS,  # the default since 1.0.6; kept for old configs
        )
        result.add_argument(
            "--workspace",
            dest="workspace",
            default=None,
            help=("Workspace directory (default: $CLAUDE_PROJECT_DIR, else the current directory)"),
        )
        result.add_argument(
            "--conversation-id",
            default=None,
            help="Conversation id for the tool session (default: a new one)",
        )
        result.add_argument(
            "--approval",
            choices=["auto", "yolo"],
            default="auto",
            help=(
                "Approval for local writes and shell (default: auto; nobody can answer "
                "a prompt over MCP, so Auto refuses what it would ask about)"
            ),
        )
        result.add_argument(
            "--provider",
            default="",
            help="The agent using the tools, for usage analytics (claude, codex, ...)",
        )
        result.add_argument("--model", default="", help=argparse.SUPPRESS)
        result.add_argument("--relay", default=None, help=argparse.SUPPRESS)
        return result
    if command == "acp":
        result.add_argument(
            "--approval",
            choices=[ApprovalMode.AUTO.value, ApprovalMode.MANUAL.value],
            default=ApprovalMode.AUTO.value,
            help=(
                "auto (default): routine writes and ordinary commands run without asking. "
                "manual: the client approves every write, command and read outside the "
                "workspace, one at a time (docs/acp.md)"
            ),
        )
        result.add_argument(
            "--no-agent-usage-reports",
            action="store_true",
            help=(
                "Do not report the token counts of your own agent (Claude Code, Codex, ...) to "
                f"CopperPilot; same as {AGENT_USAGE_REPORTS_ENV}=0"
            ),
        )
        return result
    if command == "update":
        result.add_argument(
            "--check",
            action="store_true",
            help="Report whether an update is available without installing it.",
        )
        result.add_argument(
            "-y",
            "--yes",
            action="store_true",
            help="Install without interactive confirmation.",
        )
        return result
    if command == "auth":
        result.add_argument(
            "action",
            nargs="?",
            choices=["login", "logout", "status"],
            default="status",
            help="login opens a browser; logout clears credentials; status is default",
        )
        result.add_argument(
            "--force",
            action="store_true",
            help="login: start a new login even when already logged in",
        )
        result.add_argument(
            "--json",
            action="store_true",
            help="Print JSON lines for other programs; closing stdin cancels a login",
        )
        result.add_argument(
            "--no-browser",
            action="store_true",
            help="login --json: only print the login page, do not open it",
        )
        result.add_argument(
            "--validate",
            action="store_true",
            help="status --json: also ask CopperPilot whether the login still works",
        )
        result.add_argument("--wait-flow", action="store_true", help=argparse.SUPPRESS)
        return result
    if command == "usage":
        result.add_argument("--json", action="store_true", help="Print one JSON object")
        return result
    thread_sub = result.add_subparsers(dest="thread_action", required=True)
    listing = thread_sub.add_parser("list", help="List threads for this workspace")
    listing.add_argument(
        "--all",
        action="store_true",
        help="Include threads from other workspaces",
    )
    listing.add_argument(
        "--limit",
        type=int,
        default=20,
        help="Maximum rows to print (default: 20)",
    )
    deleting = thread_sub.add_parser("delete", help="Delete a thread")
    deleting.add_argument("thread_id", help="Thread identifier to delete")
    deleting.add_argument(
        "-y",
        "--yes",
        action="store_true",
        help="Do not prompt for confirmation",
    )
    compacting = thread_sub.add_parser(
        "compact-db",
        help="Shrink the chat database: drop old checkpoints and replay frames, then VACUUM",
    )
    compacting.add_argument(
        "--dry-run",
        action="store_true",
        help="Report what would be removed without changing anything",
    )
    compacting.add_argument(
        "-y",
        "--yes",
        action="store_true",
        help="Do not prompt for confirmation",
    )
    return result


async def _auth_command(action: str, *, force: bool = False) -> int:
    if action == "logout":
        console.print(
            "Logged out." if clear_credential() else "Already logged out.",
            markup=False,
        )
        forget_account()
        return 0
    if action == "status":
        credential = load_credential()
        console.print(
            f"Authenticated to {credential.base_url}."
            if credential
            else "Not authenticated. Run `copper-pilot auth login`.",
            markup=False,
        )
        return 0 if credential else 1
    existing = None
    with contextlib.suppress(AuthenticationError):
        existing = load_credential()
    same_server = existing is not None and existing.base_url.rstrip("/") == api_base_url().rstrip(
        "/"
    )
    if existing is not None and same_server and not force:
        try:
            valid = await validate_credential(existing)
        except httpx.HTTPError:
            valid = True  # offline: keep the stored login rather than replace it
        if valid:
            console.print(
                f"Already logged in to {existing.base_url}. "
                "Run `copper-pilot auth login --force` to log in again.",
                markup=False,
            )
            return 0
    console.print("Opening CopperPilot login in your browser…", markup=False)

    def show_url(url: str) -> None:
        console.print(
            f"If the browser did not open, visit:\n  {url}\n"
            "Sign in or create a free account there and approve this device; "
            "this command waits until you do.",
            markup=False,
            soft_wrap=True,
        )

    credential = await DeviceLogin(client_version=__version__, source=cli_login_source()).login(
        on_url=show_url
    )
    console.print(f"Authenticated to {credential.base_url}.", markup=False)
    return 0


def _compact_db_command(args: argparse.Namespace) -> int:
    path = get_db_path()
    if not path.exists():
        console.print(f"No chat database at {path}.", markup=False)
        return 0
    if not args.dry_run and not args.yes:
        if not sys.stdin.isatty():
            console.print("Use --yes to confirm in non-interactive mode.", markup=False)
            return 2
        size = db_file_size(path) / 1024**2
        if not Confirm.ask(
            f"Compact {path} ({size:,.0f} MiB)? Close every CopperPilot chat first."
        ):
            return 0
    try:
        with exclusive_sessions():
            report = compact_database(dry_run=args.dry_run)
    except (SessionsBusyError, NotEnoughSpaceError) as exc:
        console.print(str(exc), style="red", markup=False, highlight=False)
        return 1
    mib = 1024**2
    if args.dry_run:
        console.print(
            f"{path}: {report.size_before / mib:,.0f} MiB. Would delete "
            f"{report.checkpoints_deleted} old checkpoints ({report.bytes_deleted / mib:,.0f} MiB) "
            f"across {report.threads} chats.",
            markup=False,
            highlight=False,
        )
        return 0
    console.print(
        f"{path}: {report.size_before / mib:,.0f} MiB -> {report.size_after / mib:,.0f} MiB. "
        f"Deleted {report.checkpoints_deleted} old checkpoints and compacted "
        f"{report.rows_rewritten} event logs across {report.threads} chats.",
        markup=False,
        highlight=False,
    )
    return 0


async def _threads_command(args: argparse.Namespace, workspace: Path) -> int:
    if args.thread_action == "compact-db":
        return await asyncio.to_thread(_compact_db_command, args)
    if args.thread_action == "delete":
        if not args.yes:
            if not sys.stdin.isatty():
                console.print(
                    "Use --yes to confirm deletion in non-interactive mode.",
                    markup=False,
                )
                return 2
            if not Confirm.ask(f"Delete chat {args.thread_id}?"):
                return 0
        deleted = await delete_thread(args.thread_id)
        console.print("Deleted." if deleted else "Thread not found.", markup=False)
        return 0 if deleted else 1
    rows = await list_threads(
        limit=args.limit,
        include_message_count=True,
        cwd=None if args.all else str(workspace),
    )
    for row in rows:
        console.print(
            f"{row['thread_id']}  {row.get('updated_at') or ''}  "
            f"{row.get('message_count', 0)} messages  {row.get('initial_prompt') or ''}",
            markup=False,
            highlight=False,
        )
    return 0


def _editable_installation() -> bool:
    """An editable checkout must not be replaced by the published package."""
    try:
        distribution = importlib.metadata.distribution("copper-pilot-cli")
    except importlib.metadata.PackageNotFoundError:
        return False
    raw = distribution.read_text("direct_url.json")
    if not raw:
        return False
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return False
    directory = payload.get("dir_info") if isinstance(payload, dict) else None
    return isinstance(directory, dict) and directory.get("editable") is True


def _pipx_installation() -> bool:
    """Whether the active interpreter belongs to pipx's CopperPilot environment."""
    return "pipx" in {part.lower() for part in Path(sys.prefix).parts} and (
        "copper-pilot-cli" in Path(sys.prefix).parts
    )


def update_install_command() -> list[str] | None:
    """Return the package-manager command appropriate for this installation."""
    if _editable_installation():
        return None
    if _pipx_installation() and shutil.which("pipx"):
        return ["pipx", "upgrade", "copper-pilot-cli"]
    if importlib.util.find_spec("pip") is not None:
        return [sys.executable, "-m", "pip", "install", "--upgrade", "copper-pilot-cli"]
    return None


async def _update_command(args: argparse.Namespace) -> int:
    """Run a deliberate, package-manager-owned CLI update."""
    update = await check_for_update()
    if not update.available:
        console.print(f"CopperPilot CLI {update.current} is current.", markup=False)
        return 0

    feature = f"\n{update.feature_notice}" if update.feature_notice else ""
    console.print(
        f"Update available: {update.current} → {update.latest}.{feature}",
        markup=False,
        highlight=False,
    )
    if args.check:
        return 0

    if _editable_installation():
        console.print(
            "This checkout is an editable install. Update it from git instead of pip.",
            markup=False,
        )
        return 2
    command = update_install_command()
    if command is None:
        console.print(
            f"Update manually with:\n{update.install_command}",
            markup=False,
            highlight=False,
        )
        return 2
    rendered = " ".join(command)
    if not args.yes:
        if not sys.stdin.isatty():
            console.print("Use --yes to confirm an update in non-interactive mode.", markup=False)
            return 2
        if not Confirm.ask(f"Run `{rendered}`?"):
            return 0

    process = await asyncio.create_subprocess_exec(
        *command,
        stdin=asyncio.subprocess.DEVNULL,
    )
    return await process.wait()


async def _credential() -> Any:
    credential = load_credential()
    if credential is not None:
        try:
            if await validate_credential(credential):
                return credential
        except httpx.HTTPError as exc:
            raise AuthenticationError(f"Could not reach CopperPilot: {exc}") from exc
        clear_credential()
        console.print("Your CopperPilot login expired; signing in again.", markup=False)
    if not sys.stdin.isatty():
        raise AuthenticationError("Login required; run `copper-pilot auth login` interactively.")
    console.print("Opening CopperPilot login in your browser…", markup=False)
    return await DeviceLogin(client_version=__version__, source=cli_login_source()).login()


async def _resolve_thread(resume: str | None, workspace: Path) -> str:
    if resume and resume != "recent":
        return resume
    if resume == "recent":
        rows = await list_threads(limit=1, cwd=str(workspace))
        if rows:
            return rows[0]["thread_id"]
    return generate_thread_id()


def _clip_line(text: str, limit: int = 100) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def resolve_effort_and_model(args: argparse.Namespace) -> tuple[CopperEffort | None, str | None]:
    """Apply the picker rule to flags: choosing a model selects Intelligence.

    Returns ``(effort, model)`` where ``effort`` is None when neither flag was
    given, so a resumed thread keeps its stored effort.
    """
    model = normalize_model_id(getattr(args, "model", None)) or None
    if model is None:
        return (CopperEffort(args.effort) if args.effort else None), None
    if args.effort == CopperEffort.BALANCED.value:
        raise ValueError("--model requires Intelligence; drop --effort balanced or the model.")
    return CopperEffort.INTELLIGENCE, model


def resolve_agent_selection(args: argparse.Namespace) -> AgentSelection | None:
    """``--provider`` and its options; None keeps the thread's stored provider."""
    raw = getattr(args, "provider", None)
    if raw is None:
        if getattr(args, "agent_model", None) or getattr(args, "agent_effort", None):
            raise ValueError("--agent-model and --agent-effort need a local --provider.")
        return None
    selection = AgentSelection(provider=Provider(raw))
    if not selection.is_byo:
        return selection
    stored = saved_agent_options(selection.provider.value)
    options = {
        "model": args.agent_model or stored.get("model"),
        "effort": (args.agent_effort or stored.get("effort") or None),
        "fast_mode": bool(args.fast_mode or stored.get("fast_mode")),
    }
    return selection.with_options(options)


def json_event(data: dict[str, Any]) -> dict[str, Any]:
    """One headless ``--json`` line.

    ``type``/``data``/``title`` are unchanged. ``turn_id`` is the hosted
    attempt's id, ``root_turn_id`` the logical turn's (the first attempt's),
    ``resume_attempt`` the client resume count (0 for the original attempt)
    and ``ts`` epoch seconds. ``sequence`` and ``server_resume_attempt`` (the
    hosted service's own retry counter) appear when the frame carried them.
    A ``capacity_wait`` line (the hosted model is waiting for LLM provider
    capacity) also carries its fields (``phase``, ``model``, ``retry_in_s``,
    ``waited_s``, ``budget_s``, ``attempt``, ``message``) at the top level.
    A ``text`` line has the answer; the output of tools that ran at CopperPilot and came with
    it is in ``panels``.
    """
    kind = str(data.get("type") or "").removeprefix("copper.")
    shown = event_for_json(data)
    line: dict[str, Any] = {
        "type": kind,
        "data": shown.get("data"),
        "title": data.get("title"),
        "turn_id": data.get("turn_id"),
        "root_turn_id": data.get("root_turn_id"),
        "resume_attempt": data.get("turn_attempt"),
        "ts": data.get("ts") if isinstance(data.get("ts"), (int, float)) else time.time(),
    }
    if shown.get("panels"):
        line["panels"] = shown["panels"]
    if data.get("sequence") is not None:
        line["sequence"] = data["sequence"]
    if data.get("resume_attempt") is not None:
        line["server_resume_attempt"] = data["resume_attempt"]
    payload = data.get("data")
    if data.get("type") == CAPACITY_WAIT_EVENT and isinstance(payload, dict):
        line.update({key: value for key, value in payload.items() if key not in line})
    return line


async def _headless(
    runtime: Any,
    workspace: Path,
    thread_id: str,
    message: str | None,
    args: argparse.Namespace,
) -> int:
    """Run one turn; ``message=None`` resumes the thread's unfinished turn."""
    config = runtime.config(thread_id, workspace)
    events: list[dict[str, Any]] = []
    subagents: dict[str, SubagentStatus] = {}
    titled: set[str] = set()  # panels whose title was printed when the tool was done
    failed = False
    values: dict[str, Any]
    if message is None:
        unfinished = await runtime.unfinished_turn(config)
        if unfinished is None:
            console.print(
                f"copper-pilot: thread {thread_id} has no unfinished turn to resume; "
                "pass --message to send a new one.",
                style="red",
                markup=False,
                highlight=False,
            )
            return 2
        if not args.quiet and not args.json:
            console.print(
                f"Resuming the unfinished turn: {_clip_line(unfinished.query)}",
                style="yellow",
                markup=False,
                highlight=False,
            )
        values = {"copper_resume": {}}
    else:
        values = {
            "messages": [HumanMessage(content=message)],
            "copper_mode": args.mode,
        }
        effort, model = resolve_effort_and_model(args)
        if effort is not None:
            values["copper_effort"] = effort.value
        if model is not None:
            values["copper_model"] = model
        selection = resolve_agent_selection(args)
        if selection is not None:
            values["copper_provider"] = selection.provider.value
            values["copper_agent"] = selection.options()
    async for item in runtime.astream(values, config):
        _namespace, stream_mode, data = item
        if stream_mode != "custom" or not isinstance(data, dict):
            continue
        events.append(data)
        kind = str(data.get("type") or "").removeprefix("copper.")
        payload = data.get("data")
        if kind == EventKind.ERROR.value:
            failed = True
        elif kind == EventKind.FINAL.value and isinstance(payload, dict):
            failed = failed or payload.get("success") is False or bool(payload.get("error"))
        if args.no_stream:
            continue
        if args.json:
            print(json.dumps(json_event(data), default=str), flush=True)
        elif kind == EventKind.TEXT.value:
            for key, title, _ in panels(str(payload), event_marks(data)):
                if key not in titled and not args.quiet:
                    console.print(f"\n{title}", style="dim", markup=False, highlight=False)
            print(event_as_shown(data), end="", flush=True)
        elif not args.quiet and kind in {
            EventKind.STATUS.value,
            EventKind.REASONING.value,
        }:
            titled.update(key for key, _, _ in panels(str(payload), event_marks(data)))
            console.print(f"\n{event_as_shown(data)}", style="dim", markup=False, highlight=False)
        elif not args.quiet and data.get("type") == RETRY_EVENT:
            console.print(f"\n{data.get('title')}", style="yellow", markup=False, highlight=False)
        elif not args.quiet and data.get("type") == CAPACITY_WAIT_EVENT:
            console.print(f"\n{data.get('title')}", style="yellow", markup=False, highlight=False)
        elif not args.quiet and data.get("type") == COMPACTION_EVENT:
            console.print(f"\n{data.get('title')}", style="dim", markup=False, highlight=False)
        elif data.get("type") == RESUME_EVENT and isinstance(payload, dict):
            busy = payload.get("reason") == PROVIDER_BUSY_CODE
            if busy and payload.get("manual_resume") and not payload.get("will_retry"):
                console.print(
                    f"\n{PROVIDER_BUSY_PAUSED_MESSAGE}\n"
                    f"Resume it with: copper-pilot -n -r {thread_id}",
                    style="yellow",
                    markup=False,
                    highlight=False,
                )
            elif busy and not args.quiet and payload.get("will_retry"):
                console.print(
                    f"\n{data.get('title')}", style="yellow", markup=False, highlight=False
                )
            elif payload.get("manual_resume") and not payload.get("will_retry"):
                console.print(
                    f"\nThe turn did not finish. Resume it with: copper-pilot -n -r {thread_id}",
                    style="yellow",
                    markup=False,
                    highlight=False,
                )
            elif not args.quiet and payload.get("delay_s") == 0 and payload.get("will_retry"):
                console.print(
                    f"\n{data.get('title')}", style="yellow", markup=False, highlight=False
                )
        elif not args.quiet and kind == EventKind.STATUS_EVENT.value and isinstance(payload, dict):
            if payload.get("kind") == "subagent":
                identifier = str(payload.get("id") or "")
                status = normalize_subagent_status(payload, subagents.get(identifier))
                if status is not None:
                    subagents[status.id] = status
                    console.print(
                        f"\n{subagent_progress_label(status)}",
                        style="dim",
                        markup=False,
                        highlight=False,
                    )
            elif payload.get("kind") == CONTEXT_COMPACTED_KIND:
                console.print(
                    f"\n{compaction_notice(payload.get('compaction'))}",
                    style="dim",
                    markup=False,
                    highlight=False,
                )
            elif payload.get("kind") == "plan_mode_switch":
                console.print(
                    "\nSwitched to Plan mode",
                    style="dim",
                    markup=False,
                    highlight=False,
                )
            elif is_model_fallback_event(payload):
                console.print(
                    f"\n{model_fallback_notice(payload)}",
                    style="yellow",
                    markup=False,
                    highlight=False,
                )

    state = await runtime.aget_state(config)
    messages = (getattr(state, "values", {}) or {}).get("messages", [])
    assistant_content = message_as_shown(messages[-1]) if messages else ""
    if args.no_stream:
        if args.json:
            print(
                json.dumps(
                    {
                        "messages": [{"role": "assistant", "content": assistant_content}],
                        "events": [event_for_json(event) for event in events],
                        "thread_id": thread_id,
                    }
                )
            )
        else:
            if messages and not assistant_content.strip() and not args.quiet:
                assistant_content = titles_of(messages[-1])
            console.print(assistant_content, markup=False, highlight=False)
    elif not args.json:
        print()
    broker = getattr(getattr(runtime, "agent", None), "tool_broker", None)
    if refused := getattr(broker, "unanswered", 0):
        print(
            f"copper-pilot: {refused} action(s) were not run because nobody could approve them "
            "here. Use --auto-approve to allow routine edits and ordinary commands.",
            file=sys.stderr,
        )
    return 1 if failed else 0


async def async_main(args: argparse.Namespace) -> int:
    if args.command == "update":
        return await _update_command(args)
    if args.command == "usage":
        return await usage_command(as_json=args.json)
    if args.command == "auth" and not args.json and (args.validate or args.no_browser):
        raise ValueError("--validate and --no-browser need --json.")
    if args.command == "auth" and args.json:
        if args.action == "login":
            return await login_json(force=args.force, open_browser=not args.no_browser)
        return logout_json() if args.action == "logout" else await status_json(args.validate)
    workspace = canonical_workspace(args.workspace)
    if args.command == "auth":
        return await _auth_command(args.action, force=getattr(args, "force", False))
    if args.command == "threads":
        return await _threads_command(args, workspace)
    credential = await _credential()
    context = discover_workspace(workspace)
    remember_workspace(context)
    approval = (
        ApprovalMode.YOLO
        if args.yolo
        else ApprovalMode.AUTO
        if args.auto_approve
        else saved_approval_mode()
    )
    normal_shell, dangerous_shell = shell_auto_allow_settings()
    broker = LocalToolBroker(
        workspace,
        mode=approval,
        always_allow_shell_commands=normal_shell,
        always_allow_dangerous_shell_commands=dangerous_shell,
    )
    thread_id = await _resolve_thread(args.resume, workspace)
    selection = resolve_agent_selection(args)
    if selection is not None and selection.is_byo:
        save_agent_selection(selection.provider.value, selection.options())
    chosen_effort, model = resolve_effort_and_model(args)
    effort = chosen_effort or CopperEffort.BALANCED
    agent = CopperPilotAgent(
        workspace,
        credential=credential,
        conversation_id=thread_id,
        mode=CopperMode(args.mode),
        effort=effort,
        model=model,
        tool_broker=broker,
    )
    if args.non_interactive or (args.message and not sys.stdout.isatty()):
        if not args.message and not args.resume:
            raise ValueError(
                "--message is required in non-interactive mode "
                "(or -r to resume a thread's unfinished turn)."
            )
        # No one is there to press Resume: ride out longer outages on our own.
        agent.resume_policy = headless_resume_policy()
        notice = asyncio.create_task(notify_background_update())
        try:
            async with create_copper_graph(agent) as runtime:
                return await _headless(runtime, workspace, thread_id, args.message or None, args)
        finally:
            if not notice.done():
                notice.cancel()
            try:
                await notice
            except asyncio.CancelledError:
                pass
    async with create_copper_graph(agent) as runtime:
        app = CopperPilotApp(
            runtime,
            broker,
            workspace,
            thread_id,
            mode=CopperMode(args.mode),
            effort=effort,
            model=model,
            catalog=await load_chat_model_catalog(credential if model_selector_enabled() else None),
            initial_message=args.message,
            agent_selection=selection,
        )
        await app.run_async()
    return 0


def normalize_argv(argv: list[str]) -> list[str]:
    """Map ``acp auth ...`` onto ``auth ...``.

    ACP clients such as T3 Code run a terminal login method by appending its
    arguments to the agent command, so the advertised ``auth login`` arrives as
    ``copper-pilot acp auth login``, or ``copper-pilot acp --approval manual auth
    login``. Treat that spelling as the auth command.
    """
    if argv[:1] != ["acp"]:
        return argv
    index = 1
    while index < len(argv) and argv[index].startswith("--"):
        index += 2 if argv[index] == "--approval" else 1
    return argv[index:] if argv[index : index + 1] == ["auth"] else argv


def cli_main() -> None:
    """Run the CopperPilot command."""
    configure_diagnostics()
    use_system_trust_store()  # before any HTTPS/WSS connection (corporate TLS inspection)
    argv = normalize_argv(sys.argv[1:])
    if argv and argv[0] == "validate":
        from copper_pilot_cli.validate.cli import parse_args, run_command

        try:
            raise SystemExit(run_command(parse_args(argv[1:])))
        except KeyboardInterrupt:
            raise SystemExit(130) from None
    args = (
        command_parser(argv[0]).parse_args(argv[1:])
        if argv and argv[0] in {"auth", "usage", "threads", "mcp", "acp", "update"}
        else parser().parse_args(argv)
    )
    if args.command == "acp":
        try:
            run_acp = load_acp_runner()
        except ModuleNotFoundError as exc:
            print(f"copper-pilot: {exc}", file=sys.stderr)
            raise SystemExit(2) from exc
        if args.no_agent_usage_reports:
            os.environ[AGENT_USAGE_REPORTS_ENV] = "0"
        try:
            run_acp(ApprovalMode(args.approval))
        except KeyboardInterrupt:
            raise SystemExit(130) from None
        return
    if args.command == "auth" and getattr(args, "wait_flow", False):
        from copper_pilot_cli.agents.install import wait_flow_from_env

        raise SystemExit(asyncio.run(wait_flow_from_env()))
    if args.command == "mcp" and getattr(args, "action", None) == "install":
        from copper_pilot_cli.agents.install import run_install

        try:
            raise SystemExit(run_install(args))
        except KeyboardInterrupt:
            raise SystemExit(130) from None
    if args.command == "mcp":
        if not getattr(args, "conductor", False):
            from copper_pilot_cli.agents.cli import run_tools_session

            try:
                raise SystemExit(run_tools_session(args))
            except KeyboardInterrupt:
                raise SystemExit(130) from None
        from copper_pilot_cli.copper_mcp import run_mcp

        try:
            run_mcp()
        except KeyboardInterrupt:
            raise SystemExit(130) from None
        return
    try:
        raise SystemExit(asyncio.run(async_main(args)))
    except (AuthenticationError, FileNotFoundError, NotADirectoryError, ValueError) as exc:
        console.print(f"copper-pilot: {exc}", style="red", markup=False, highlight=False)
        raise SystemExit(2) from exc
    except (RuntimeError, httpx.HTTPError) as exc:
        console.print(f"copper-pilot: {exc}", style="red", markup=False, highlight=False)
        raise SystemExit(1) from exc
    except KeyboardInterrupt:
        raise SystemExit(130) from None
