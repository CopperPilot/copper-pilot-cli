"""Stdio Agent Client Protocol (ACP) server for editors such as Zed.

The server speaks JSON-RPC over stdin/stdout, so nothing in this module may
write to stdout. One ACP session is one CopperPilot thread: the ACP session id
is the checkpoint thread id, and the session ``cwd`` is the workspace.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import contextlib
import logging
import re
import time
import uuid
from collections.abc import AsyncGenerator, Awaitable, Callable, Coroutine, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

import httpx
import yaml
from acp import PROTOCOL_VERSION, Agent, Client, RequestError, run_agent
from acp.helpers import (
    plan_entry,
    start_tool_call,
    text_block,
    tool_content,
    update_agent_message_text,
    update_agent_thought_text,
    update_available_commands,
    update_current_mode,
    update_plan,
    update_tool_call,
    update_user_message_text,
)
from acp.meta import AGENT_METHODS
from acp.router import Route
from acp.schema import (
    AgentCapabilities,
    AuthenticateResponse,
    AvailableCommand,
    CloseSessionResponse,
    ConfigOptionUpdate,
    DeleteSessionRequest,
    DeleteSessionResponse,
    ElicitationFormSessionMode,
    ElicitationSchema,
    ElicitationStringPropertySchema,
    Implementation,
    InitializeResponse,
    ListSessionsResponse,
    LoadSessionResponse,
    NewSessionResponse,
    PermissionOption,
    PlanEntry,
    PlanEntryStatus,
    PromptCapabilities,
    PromptResponse,
    SessionCapabilities,
    SessionCloseCapabilities,
    SessionConfigOptionSelect,
    SessionConfigSelectOption,
    SessionDeleteCapabilities,
    SessionInfo,
    SessionListCapabilities,
    SessionMode,
    SessionModeState,
    SetSessionConfigOptionResponse,
    SetSessionModeResponse,
    TerminalAuthMethod,
    ToolCallLocation,
    ToolCallStatus,
    ToolCallUpdate,
    UnstructuredCommandInput,
    UsageUpdate,
)
from langchain_core.messages import HumanMessage
from websockets.exceptions import InvalidStatus

from copper_pilot_cli import acp_sessions
from copper_pilot_cli._version import __version__
from copper_pilot_cli.acp_events import (
    EVENTS_FEATURE,
    PlanRefused,
    accepted_plan,
    answer_preview,
    background_event,
    capacity_status,
    event_update,
    handoff_event,
    plan_event,
    read_plan,
    resume_status,
    retry_status,
    status,
)
from copper_pilot_cli.acp_providers import (
    PROVIDER_CONFIG_ID,
    PROVIDERS_FEATURE,
    PROVIDERS_LIST_METHOD,
    ProviderCatalog,
    ProviderInfo,
    UnknownChoice,
    agent_options,
    choose_effort,
    choose_model,
    describe,
    parse_provider,
    parse_providers,
    provider_option,
)
from copper_pilot_cli.acp_skills import (
    BUILTIN,
    SKILLS_FEATURE,
    SKILLS_LIST_METHOD,
    Skill,
    SkillCatalog,
    SkillList,
)
from copper_pilot_cli.agents import (
    PROVIDER_LABELS,
    AgentSelection,
    Provider,
    selection_from_state,
)
from copper_pilot_cli.agents.private_text import found_in, scrub, scrub_result_text
from copper_pilot_cli.agents.runtime import AgentSessions
from copper_pilot_cli.agents.session import PLAN_READY_KIND
from copper_pilot_cli.approval_detail import (
    APPROVAL_TIMEOUT_SECONDS,
    MAX_ARGUMENT_BYTES,
    MAX_COMMAND_BYTES,
    MAX_PATHS,
    ActionDetail,
    NotShowable,
    changed_since,
    describe_action,
)
from copper_pilot_cli.chat_context import (
    COMPACT_CONFIRM_SECONDS,
    COMPACTION_EVENT,
    CONTEXT_COMPACTED_KIND,
    CONTEXT_USAGE_KIND,
    USAGE_KEY,
    NothingToCompact,
    active_workers,
    active_workers_notice,
    auto_compact_threshold,
    compact_history,
    compaction_notice,
    context_limit,
    count_context,
    current_compaction,
    describe_context,
    parse_context_usage,
    stored_usage,
)
from copper_pilot_cli.copper_account import known_account, login_id, remember_account
from copper_pilot_cli.copper_api import (
    format_token_limits,
    is_usage_block,
    limits_reset_time,
    token_limits,
    usage_limit_message,
)
from copper_pilot_cli.copper_auth import AuthenticationError, DeviceCredential, load_credential
from copper_pilot_cli.copper_background import BackgroundProcessManager
from copper_pilot_cli.copper_config import agent_usage_reports
from copper_pilot_cli.copper_features import (
    encode_runtime_context,
    parse_plan,
    path_first_attachment,
)
from copper_pilot_cli.copper_graph import (
    CAPACITY_WAIT_EVENT,
    PROVIDER_BUSY_PAUSED_MESSAGE,
    RESUME_EVENT,
    RETRY_EVENT,
    create_copper_graph,
    headless_resume_policy,
    load_unfinished_turn,
    read_turn,
)
from copper_pilot_cli.copper_models import (
    AUTO_MODEL,
    ChatModelCatalog,
    cached_chat_model_catalog,
    is_model_fallback_event,
    load_chat_model_catalog,
    model_fallback_notice,
    model_selector_enabled,
    normalize_model_id,
    turn_model,
)
from copper_pilot_cli.copper_preferences import shell_auto_allow_settings
from copper_pilot_cli.copper_protocol import (
    CopperEffort,
    CopperMode,
    EventKind,
    PlanContext,
    ProtocolError,
    error_message,
    normalize_effort,
)
from copper_pilot_cli.copper_status_events import (
    HANDOFF_KIND,
    SubagentStatus,
    normalize_subagent_status,
)
from copper_pilot_cli.copper_tools import (
    ApprovalMode,
    ApprovalRequest,
    LocalToolBroker,
    ToolRejected,
    canonical_tool_name,
)
from copper_pilot_cli.copper_workspace import (
    canonical_workspace,
    discover_workspace,
    remember_workspace,
)
from copper_pilot_cli.hosted_text import (
    Mark,
    answer_of,
    as_marks,
    message_marks,
    message_panels,
    panels,
    status_lines,
)
from copper_pilot_cli.langchain import CopperPilotAgent
from copper_pilot_cli.pinned_files import create_file
from copper_pilot_cli.process_trees import ProcessTrees
from copper_pilot_cli.sessions import (
    ChatBusyError,
    ThreadInfo,
    chat_in_use,
    chat_lease,
    delete_thread,
    generate_thread_id,
    populate_thread_checkpoint_details,
)
from copper_pilot_cli.turn_journal import is_resume_request

logger = logging.getLogger(__name__)

_ACCOUNT_UNKNOWN = "CopperPilot could not be asked which account is signed in; try again."

LOGIN_METHOD_ID = "copper-pilot-login"
LOGIN_MESSAGE = "Login required; run `copper-pilot auth login` in a terminal."
QUESTION_MESSAGE = (
    "This clarification needs a free-text answer, which this ACP client cannot "
    "collect. Continue this thread in the CopperPilot TUI with `copper-pilot --resume`."
)
QUESTION_TIMEOUT_SECONDS = 100.0
QUESTION_TIMEOUT_MESSAGE = (
    "No answer arrived before the hosted two-minute tool limit. End this turn by asking "
    "the question in your reply so the user can answer in their next message."
)
MODE_CONFIG_ID = "mode"
EFFORT_CONFIG_ID = "effort"
MODEL_CONFIG_ID = "model"
EFFORT_COMMAND = "effort"
MODEL_COMMAND = "model"
USAGE_COMMAND = "usage"
COMPACT_COMMAND = "compact"
CONTEXT_COMMAND = "context"
COMPACTING_MESSAGE = "Compacting context…"
COMPACTED_NOTE = (
    "This chat was compacted earlier: the model sees a summary of the older "
    "messages plus the recent ones. The full transcript stays on this device."
)
# Live ``context_usage`` events become usage updates at most this often.
USAGE_UPDATE_INTERVAL_SECONDS = 2.0
RESUME_COMMAND = "resume"
UNFINISHED_TURN_MESSAGE = (
    "The turn stopped before it finished ({error}). Its progress is saved on this "
    "device; send “continue” (or /resume) to pick it up where it left off."
)
PROVIDER_BUSY_TURN_MESSAGE = (
    f"{PROVIDER_BUSY_PAUSED_MESSAGE} Send “continue” (or /resume) to pick it up."
)
# Failures a resume cannot fix by itself; they keep their own error reporting.
_ACCOUNT_FAILURES = frozenset({"usage_limit", "authentication"})
# JSON-RPC error code for a turn refused by a usage limit. There is no ACP
# standard; -32003 matches xAI's Grok ACP agent, which T3 Code already reads
# as a usage limit. ``data`` carries ``class``/``resetAt`` for any client.
USAGE_LIMIT_ERROR_CODE = -32003
OPTION_ALLOW = "allow"
OPTION_ALLOW_SESSION = "allow_session"
OPTION_REJECT = "reject"
OPTION_SKIP = "skip"
IMAGE_ONLY_QUERY = "Analyze the attached image."
ATTACHMENT_DIR = Path(".copperpilot") / "attachments"
_MAX_TOOL_OUTPUT_CHARS = 4_000
# ACP clients store raw_input/raw_output verbatim (T3 Code keeps each twice). Whole-file
# KiCad reads are 3-8 MB, and a few hundred of them made one client thread 3.7 GB and ran
# its backend out of memory. Strings longer than this are shortened in what the client
# sees; the tool and the server still get the full value.
_MAX_ACP_RAW_STRING_CHARS = 2_000
_MAX_AGENT_TITLE_CHARS = 500
_IMAGE_SUFFIX = re.compile(r"^[a-z0-9]{1,10}$")
_EFFORT_COMMAND = re.compile(r"^/effort(?:\s+(\S+))?\s*$", re.IGNORECASE)
_MODEL_COMMAND = re.compile(r"^/model(?:\s+(\S+))?\s*$", re.IGNORECASE)
_LIMITS_TIMEOUT_SECONDS = 5.0
# How long the process may take to end its sessions after stdin has closed.
_EXIT_TIMEOUT_SECONDS = 15.0
# How long session/close waits for a cancelled turn to end.
_CLOSE_TIMEOUT_SECONDS = 10.0
_USAGE_COMMAND = re.compile(r"^/usage\s*$", re.IGNORECASE)
_RESUME_COMMAND = re.compile(r"^/resume\s*$", re.IGNORECASE)
_COMPACT_COMMAND = re.compile(r"^/compact(?:\s+(.*\S))?\s*$", re.IGNORECASE | re.DOTALL)
_SLASH_COMMAND = re.compile(r"^\s*/([a-z0-9][a-z0-9-]*)(?:\s+(.*))?$", re.IGNORECASE | re.DOTALL)
_CONTEXT_COMMAND = re.compile(r"^/context\s*$", re.IGNORECASE)
_USER_REQUEST = re.compile(r"<user_request>\s*(.*?)\s*</user_request>", re.DOTALL)
_PLAN_ARTIFACT = re.compile(
    r"(?:^|[\\/])\.copperpilot[\\/]plans[\\/][^\\/]+\.plan\.md$", re.IGNORECASE
)
_PLAN_WRITERS = {"write_file", "edit_file"}
_PLAN_TODO_STATUSES: dict[str, PlanEntryStatus] = {
    "open": "pending",
    "running": "in_progress",
    "done": "completed",
}
_SUBAGENT_TOOL_STATUSES: dict[str, ToolCallStatus] = {
    "running": "in_progress",
    "success": "completed",
    "failed": "failed",
    "cancelled": "failed",
}

_MODE_LABELS: dict[CopperMode, tuple[str, str]] = {
    CopperMode.ASK: ("Ask", "Read-oriented electronics questions; no design changes."),
    CopperMode.PLAN: ("Plan", "Propose a design plan without applying it."),
    CopperMode.AGENT: ("Agent", "Apply schematic and PCB changes in the workspace."),
}
_EFFORT_LABELS: dict[CopperEffort, tuple[str, str]] = {
    CopperEffort.BALANCED: ("Balanced", "Default effort; always runs on the Balanced model."),
    CopperEffort.INTELLIGENCE: (
        "Intelligence",
        "Deep survey on the selected model; requires a paid plan.",
    ),
}
# Effort copy that names no model, used while the model selector is off.
_EFFORT_LABELS_WITHOUT_MODELS: dict[CopperEffort, tuple[str, str]] = {
    CopperEffort.BALANCED: ("Balanced", "Default effort."),
    CopperEffort.INTELLIGENCE: ("Intelligence", "Deep survey; requires a paid plan."),
}
_TOOL_KINDS: dict[str, str] = {
    "read_file": "read",
    "read_binary_file": "read",
    "ls": "search",
    "glob": "search",
    "grep": "search",
    "write_file": "edit",
    "write_binary_file": "edit",
    "edit_file": "edit",
    "delete": "delete",
    "execute": "execute",
    "ask_user_question": "other",
}
_PATH_KEYS = ("file_path", "path")

SessionUpdateFn = Callable[[str, Any], Awaitable[None]]


@dataclass
class AcpSession:
    """One ACP session bound to a CopperPilot thread."""

    session_id: str
    workspace: Path
    mode: CopperMode
    effort: CopperEffort
    broker: LocalToolBroker
    model: str | None = None
    turn: asyncio.Task[Any] | None = None
    runtime: Any = None
    cancelled: bool = False
    subagents: dict[str, SubagentStatus] = field(default_factory=dict)
    # The panels of this turn that the client has.
    panels: dict[str, tuple[str, str]] = field(default_factory=dict)
    tool_paths: dict[str, str] = field(default_factory=dict)
    last_usage: dict[str, Any] | None = None
    # CopperPilot tokens billed for this prompt (its hosted final usage reports, summed)
    billed: dict[str, int] | None = None
    commands_sent: list[str] = field(default_factory=list)
    failure: Any = None
    # Automatic resumes ran out; the journal is kept for a later "continue".
    unfinished: bool = False
    # The unfinished turn paused because the LLM provider stayed out of capacity.
    provider_busy: bool = False
    # Why automatic resumes stopped (the last resume event), for the prompt's _meta.
    unfinished_info: dict[str, Any] | None = None
    # Chat context protocol v1: the latest context size and when it was last
    # sent as a usage update (live updates are throttled).
    context_usage: dict[str, Any] | None = None
    usage_sent_at: float = 0.0
    # Design files the client named (relative to ``workspace``), and the account
    # the session was opened under (clients that opted in to ``sessions`` only).
    files: dict[str, str] = field(default_factory=dict)
    account: str | None = None
    # Who runs the chat, and (clients that opted in to ``providers``) the local agents
    # kept alive between its prompts, for the login they were started with.
    selection: AgentSelection = field(default_factory=AgentSelection)
    agents: AgentSessions | None = None
    agents_key: str | None = None
    # What the client can offer as skills, and the skill of a turn that may be resumed.
    skills: SkillCatalog | None = None
    skill: Skill | None = None
    # Events on their way to the client, sent from callbacks.
    sending: set[asyncio.Future[None]] = field(default_factory=set)
    # Whose todos the client shows now: ``todos`` or ``plan_file``; None when it shows none.
    todos_from: str | None = None
    # Which login that was: tells logins apart while the account is not known.
    login: str | None = None
    # A prompt is being prepared: claimed before the first await, so that a second
    # one cannot start meanwhile.
    reserved: bool = False
    # When /compact last warned about active subagent workers (monotonic).
    compact_warned_at: float | None = None

    @property
    def busy(self) -> bool:
        return self.reserved or (self.turn is not None and not self.turn.done())


def current_credential() -> DeviceCredential | None:
    """Return the stored credential, or None when missing or unreadable."""
    try:
        return load_credential()
    except AuthenticationError:
        return None


def mode_state(mode: CopperMode) -> SessionModeState:
    """Describe CopperPilot modes as ACP session modes."""
    return SessionModeState(
        current_mode_id=mode.value,
        available_modes=[
            SessionMode(id=item.value, name=name, description=description)
            for item, (name, description) in _MODE_LABELS.items()
        ],
    )


def config_options(
    mode: CopperMode,
    effort: CopperEffort,
    model: str | None = None,
    catalog: ChatModelCatalog | None = None,
) -> list[SessionConfigOptionSelect]:
    """Expose mode, effort, and model as ACP config selectors.

    The ``model`` option uses the ``model`` category, so clients such as T3
    Code feed it to their own model picker. Its current value is always the
    model the next turn will run on: the Balanced model while effort is
    Balanced, otherwise the selected Intelligence model. While the model
    selector is off only mode and effort are exposed.
    """
    source = catalog or cached_chat_model_catalog()
    show_models = model_selector_enabled()
    effort_labels = _EFFORT_LABELS if show_models else _EFFORT_LABELS_WITHOUT_MODELS
    options = [
        SessionConfigOptionSelect(
            id=MODE_CONFIG_ID,
            name="Mode",
            description="Hosted chat mode",
            category="mode",
            type="select",
            current_value=mode.value,
            options=[
                SessionConfigSelectOption(value=item.value, name=name, description=description)
                for item, (name, description) in _MODE_LABELS.items()
            ],
        ),
        SessionConfigOptionSelect(
            id=EFFORT_CONFIG_ID,
            name="Effort",
            description="Hosted chat effort",
            category="thought_level",
            type="select",
            current_value=effort.value,
            options=[
                SessionConfigSelectOption(value=item.value, name=name, description=description)
                for item, (name, description) in effort_labels.items()
            ],
        ),
    ]
    if not show_models:
        return options
    options.append(
        SessionConfigOptionSelect(
            id=MODEL_CONFIG_ID,
            name="Model",
            description="Intelligence model; choosing one selects Intelligence (paid plan)",
            category="model",
            type="select",
            current_value=(
                source.selection(model)
                if normalize_effort(effort) is CopperEffort.INTELLIGENCE
                else source.effective_model(effort, model)
            ),
            options=[
                SessionConfigSelectOption(
                    value=item.id, name=item.label, description=source.describe(item)
                )
                for item in source.picker_models
            ],
        )
    )
    return options


def tool_kind(tool_name: str) -> Any:
    """Map a hosted tool name onto an ACP tool kind."""
    return _TOOL_KINDS.get(canonical_tool_name(tool_name), "other")


def tool_title(tool_name: str, arguments: dict[str, Any]) -> str:
    canonical = canonical_tool_name(tool_name)
    if canonical == "execute":
        command = str(arguments.get("command") or "").strip()
        return f"$ {command}" if command else "Shell command"
    for key in _PATH_KEYS:
        value = arguments.get(key)
        if isinstance(value, str) and value:
            return f"{canonical} {value}"
    if canonical == "ask_user_question":
        return str(arguments.get("question") or arguments.get("prompt") or "Clarification")
    return canonical


def tool_locations(arguments: dict[str, Any]) -> list[ToolCallLocation] | None:
    for key in _PATH_KEYS:
        value = arguments.get(key)
        if isinstance(value, str) and value:
            return [ToolCallLocation(path=value)]
    return None


def first_text_block(blocks: list[Any]) -> str:
    """Return the first text block, which carries the user's own words.

    Clients append context in later blocks (T3 Code adds ``<runtime_info>`` and
    tool guidance), so only the first block can hold a slash command.
    """
    for block in blocks:
        text = getattr(block, "text", None)
        if isinstance(text, str) and text.strip():
            return text
    return ""


def prompt_text(blocks: list[Any]) -> str:
    """Join the text-bearing prompt blocks into one hosted query."""
    parts: list[str] = []
    for block in blocks:
        text = getattr(block, "text", None)
        if isinstance(text, str) and text:
            parts.append(text)
            continue
        resource = getattr(block, "resource", None)
        resource_text = getattr(resource, "text", None)
        if isinstance(resource_text, str) and resource_text:
            uri = getattr(resource, "uri", None) or "resource"
            parts.append(f"[{uri}]\n{resource_text}")
    return "\n\n".join(parts).strip()


def image_suffix(mime_type: Any) -> str:
    """Return a file suffix for an image MIME type, defaulting to ``png``."""
    subtype = str(mime_type or "").partition("/")[2].split(";")[0].split("+")[0].strip().lower()
    subtype = "jpg" if subtype == "jpeg" else subtype
    return subtype if _IMAGE_SUFFIX.match(subtype) else "png"


def prompt_images(blocks: list[Any]) -> list[tuple[bytes, str]]:
    """Decode the ``image`` prompt blocks into ``(bytes, suffix)`` pairs."""
    images: list[tuple[bytes, str]] = []
    for block in blocks:
        if getattr(block, "type", None) != "image":
            continue
        try:
            payload = base64.b64decode(str(getattr(block, "data", "") or ""), validate=True)
        except (binascii.Error, ValueError) as exc:
            raise RequestError.invalid_params(
                {"details": "An image block is not valid base64."}
            ) from exc
        if not payload:
            raise RequestError.invalid_params({"details": "An image block is empty."})
        images.append((payload, image_suffix(getattr(block, "mime_type", None))))
    return images


def save_attachments(images: list[tuple[bytes, str]], workspace: Path) -> list[dict[str, Any]]:
    """Write prompt images under the workspace and describe them path-first.

    The hosted agent reads attachments through its file tools, the same way the
    TUI passes pasted clipboard images, so no image bytes go over the socket.
    """
    if not images:
        return []
    root = workspace / ATTACHMENT_DIR
    # Resolved once: what is checked here is what is written to below.
    folder = root.resolve()
    if not folder.is_relative_to(workspace.resolve()):
        raise RequestError.invalid_params(
            {"details": f"{ATTACHMENT_DIR.as_posix()} links to a folder outside the workspace."}
        )
    attachments: list[dict[str, Any]] = []
    for payload, suffix in images:
        file = root / f"{uuid.uuid4()}.{suffix}"
        try:
            create_file(folder / file.name, payload)
        except OSError as exc:
            raise RequestError.invalid_params(
                {"details": f"The image could not be saved in {ATTACHMENT_DIR.as_posix()}."}
            ) from exc
        attachments.append(path_first_attachment(file, workspace))
    return attachments


def with_attachment_paths(message: str, attachments: list[dict[str, Any]]) -> str:
    """Name each saved image in the query so the agent reads the workspace copy.

    Clients such as T3 Code also mention their own copy, which lives outside the
    workspace where the hosted agent's file tools are rejected.
    """
    if not attachments:
        return message
    lines = "\n".join(f"- {item['path']}" for item in attachments)
    return f"{message}\n\nAttached images, saved in the workspace:\n{lines}"


def question_options(arguments: Any) -> tuple[str, list[str]] | None:
    """Return the prompt and choices for an option-style clarification."""
    if not isinstance(arguments, dict) or isinstance(arguments.get("questions"), list):
        return None
    prompt = str(arguments.get("question") or arguments.get("prompt") or "").strip()
    raw = arguments.get("options")
    options = (
        [str(option).strip() for option in raw if isinstance(option, str) and option.strip()]
        if isinstance(raw, list)
        else []
    )
    if not options:
        return None
    return prompt or "Clarification", options


def acp_raw(value: Any, limit: int = _MAX_ACP_RAW_STRING_CHARS) -> Any:
    """A client-sized copy of a tool's raw input or output.

    Long strings keep their start and say how much was cut.
    """
    if isinstance(value, str):
        if len(value) <= limit:
            return value
        return f"{value[:limit]}\n[{len(value) - limit} more characters not sent to the client]"
    if isinstance(value, dict):
        return {k: acp_raw(v, limit) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [acp_raw(v, limit) for v in value]
    return value


def _tool_result_payload(result: Any) -> tuple[str, bool, Any]:
    """Return (text, is_error, raw_output) for a hosted tool result."""
    if isinstance(result, dict):
        is_error = bool(result.get("error")) or (
            isinstance(result.get("exit_code"), int) and result["exit_code"] != 0
        )
        content = result.get("error") or result.get("result", result)
    else:
        is_error = False
        content = result
    text = content if isinstance(content, str) else repr(content)
    if len(text) > _MAX_TOOL_OUTPUT_CHARS:
        text = text[:_MAX_TOOL_OUTPUT_CHARS] + "\n[truncated]"
    return text, is_error, acp_raw(result)


def panel_update(identifier: str, title: str, output: str) -> Any:
    """The output of a tool that ran at CopperPilot: a finished tool call of its own."""
    if len(output) > _MAX_TOOL_OUTPUT_CHARS:
        output = output[:_MAX_TOOL_OUTPUT_CHARS]
        # The output is often one code block: what follows must not become part of it.
        fence = "\n```" if output.count("```") % 2 else ""
        output = f"{output}{fence}\n[truncated]"
    return start_tool_call(
        f"panel-{identifier}",
        title[:_MAX_AGENT_TITLE_CHARS],
        kind="other",
        status="completed",
        content=[tool_content(text_block(output))] if output else None,
    )


def available_commands() -> list[AvailableCommand]:
    """Slash commands the server answers locally, without a hosted turn."""
    commands = [
        AvailableCommand(
            name=EFFORT_COMMAND,
            description="Set hosted effort: balanced (default) or intelligence (paid plan).",
            input=UnstructuredCommandInput(hint="balanced | intelligence"),
        ),
    ]
    if model_selector_enabled():
        commands.append(
            AvailableCommand(
                name=MODEL_COMMAND,
                description=(
                    "Pick the Intelligence model by id (selects Intelligence); "
                    "`/model` alone lists the ids."
                ),
                input=UnstructuredCommandInput(hint="model id"),
            )
        )
    commands.append(
        AvailableCommand(
            name=USAGE_COMMAND,
            description="Show the CopperPilot usage window, weekly balance, and reset times.",
        )
    )
    commands.append(
        AvailableCommand(
            name=COMPACT_COMMAND,
            description=(
                "Summarize older messages to free context; the full transcript stays local."
            ),
            input=UnstructuredCommandInput(hint="optional focus"),
        )
    )
    commands.append(
        AvailableCommand(
            name=CONTEXT_COMMAND,
            description="Show how full the model context is and when it auto-compacts.",
        )
    )
    commands.append(
        AvailableCommand(
            name=RESUME_COMMAND,
            description="Resume the unfinished turn where it left off (also: “continue”).",
        )
    )
    return commands


def command_names() -> frozenset[str]:
    """The CLI's own slash commands. They win over a skill with the same name."""
    return frozenset(command.name for command in available_commands())


def skill_commands(found: SkillList) -> list[AvailableCommand]:
    """Skills as slash commands, told apart by ``_meta.copperpilot.skill``."""
    taken = command_names()
    return [
        AvailableCommand(
            name=skill.id,
            description=skill.description or skill.title,
            input=UnstructuredCommandInput(hint="what to do with it"),
            field_meta={META_KEY: {"skill": skill.id}},
        )
        for skill in found.skills
        if skill.id not in taken
    ]


# Everything CopperPilot adds to a standard message sits under ``_meta.copperpilot``.
# docs/acp.md is the contract; raise a feature's version only for incompatible changes.
META_KEY = "copperpilot"
CONTRACT_VERSION = 1
UNFINISHED_META_KEY = META_KEY


# Features a client turns on in ``clientCapabilities._meta.copperpilot``.
SESSIONS_FEATURE = "sessions"
# Everything a chat started ends with it. Always so in the strict profile.
COMMANDS_FEATURE = "commands"


def client_features(capabilities: Any) -> frozenset[str]:
    """The features this client opted in to, at a version this CLI speaks."""
    if isinstance(capabilities, dict):
        meta = capabilities.get("_meta") or capabilities.get("field_meta")
    else:
        meta = getattr(capabilities, "field_meta", None)
    wanted = meta.get(META_KEY) if isinstance(meta, dict) else None
    if not isinstance(wanted, dict):
        return frozenset()
    return frozenset(name for name, version in wanted.items() if version == 1)


def refused(code: str, details: str, *, busy: bool = False) -> RequestError:
    """An error a client can act on: ``data.code`` is listed in docs/acp.md."""
    make = RequestError.invalid_request if busy else RequestError.invalid_params
    return make({"code": code, "details": details})


def _cannot_run(info: ProviderInfo) -> RequestError:
    label = PROVIDER_LABELS[info.provider]
    return refused("provider_unavailable", f"{label} cannot run here: {info.unavailable}.")


def route_session_delete(conn: Any, agent: Any) -> bool:
    """Serve the standard ``session/delete``, which SDK 0.12 defines but does not route."""
    router = getattr(getattr(conn, "_conn", None), "_handler", None)
    if not hasattr(router, "add_route"):
        return False

    async def delete(params: Any) -> Any:
        request = DeleteSessionRequest.model_validate(params)
        return await agent.delete_session(request.session_id)

    router.add_route(Route(method=AGENT_METHODS["session_delete"], func=delete, kind="request"))
    return True


def approval_capability(strict: bool) -> dict[str, Any]:
    """``agentCapabilities._meta.copperpilot.approval``."""
    return {
        "version": 1,
        "profile": "manual" if strict else "auto",
        "sessionGrants": not strict,
        "maxCommandBytes": MAX_COMMAND_BYTES,
        "maxArgumentBytes": MAX_ARGUMENT_BYTES,
        "maxPaths": MAX_PATHS,
        "timeoutSeconds": int(APPROVAL_TIMEOUT_SECONDS),
    }


def permission_meta(
    request: ApprovalRequest,
    detail: ActionDetail,
    *,
    provider: Provider,
    clipped: bool,
    remaining: float,
) -> dict[str, Any]:
    """``_meta.copperpilot.permission`` of a strict ``session/request_permission``."""
    expires = datetime.now(UTC) + timedelta(seconds=remaining)
    return {
        "version": 1,
        "requestId": uuid.uuid4().hex,
        "provider": provider.value,
        "action": detail.action,
        "tool": detail.tool,
        "exact": detail.exact,
        "command": detail.command,
        "cwd": detail.cwd,
        "paths": [
            {
                "path": item.path,
                "requested": item.requested,
                "access": item.access,
                "inside": item.inside,
                "state": item.state,
                "sha256": item.sha256,
                "size": item.size,
            }
            for item in detail.paths
        ],
        "outsideWorkspace": request.outside_workspace,
        "argumentsSha256": detail.arguments_sha256,
        "argumentsBytes": detail.arguments_bytes,
        "rawInputClipped": clipped,
        "singleUse": True,
        "expiresAt": expires.isoformat(timespec="seconds").replace("+00:00", "Z"),
    }


def billed_usage(payload: Any) -> tuple[int, int] | None:
    """The CopperPilot tokens one hosted usage report charged: ``(input, output)``, else ``None``.

    The hosted final frame's ``tokens_input`` / ``tokens_output`` are already normalized
    CopperPilot tokens (real model spend, cache-aware, divided by CopperPilot's fixed input and
    output prices per million), and their sum is what the usage ledger settles for that turn.
    Reports without both counts (detail-only frames) charge nothing.
    """
    if not isinstance(payload, dict):
        return None
    tin, tout = payload.get("tokens_input"), payload.get("tokens_output")
    if not all(isinstance(v, int) and not isinstance(v, bool) and v >= 0 for v in (tin, tout)):
        return None
    return tin, tout


def with_billed_usage(meta: dict[str, Any] | None, session: Any) -> dict[str, Any] | None:
    """Add this prompt's billed CopperPilot tokens to its response ``_meta.copperpilot.usage``.

    Headless callers (rea-hardware) meter what a task cost from this: ``inputTokens`` and
    ``outputTokens`` are CopperPilot tokens, the units the usage ledger charges, so a dollar cost
    is model-independent.
    """
    billed = getattr(session, "billed", None)
    if not billed:
        return meta
    out = dict(meta or {})
    mark = dict(out.get(UNFINISHED_META_KEY) or {})
    mark["usage"] = {
        "unit": "copperpilot_tokens",
        "inputTokens": billed["input"],
        "outputTokens": billed["output"],
        "reports": billed["reports"],
    }
    out[UNFINISHED_META_KEY] = mark
    return out


def unfinished_turn_meta(session: Any, error: str) -> dict[str, Any]:
    """Machine-readable marker for a prompt that ended with its turn unfinished.

    A headless caller (rea-hardware, T3) must not mistake this end for a finished
    task: ``stopReason`` alone is ``max_turn_requests`` and the text is for people.
    Send ``resumeWith`` (``/resume``) as the next prompt to continue the turn from
    its journal.
    """
    info = dict(getattr(session, "unfinished_info", None) or {})
    return {
        UNFINISHED_META_KEY: {
            "unfinishedTurn": True,
            "resumable": True,
            "resumeWith": "/resume",
            "reason": "provider_busy"
            if getattr(session, "provider_busy", False)
            else info.get("reason"),
            "errorType": info.get("error_type"),
            "rootTurnId": info.get("root_turn_id"),
            "error": error[:500],
        }
    }


def resume_request(message: str) -> str | None:
    """``"explicit"`` for ``/resume``, ``"implicit"`` for "continue …", else ``None``."""
    text = user_request_text(message).strip()
    if _RESUME_COMMAND.match(text):
        return "explicit"
    return "implicit" if is_resume_request(text) else None


def user_request_text(message: str) -> str:
    """Unwrap the user's own text from a client instruction envelope.

    T3 Code may wrap a prompt as ``<t3_code_instructions>…</t3_code_instructions>``
    followed by ``<user_request>…</user_request>``.
    """
    match = _USER_REQUEST.search(message)
    return match.group(1) if match else message


def effort_command(message: str) -> tuple[bool, str | None]:
    """Return ``(is_effort_command, argument)`` for a prompt."""
    match = _EFFORT_COMMAND.match(user_request_text(message).strip())
    if match is None:
        return False, None
    return True, match.group(1)


def model_command(message: str) -> tuple[bool, str | None]:
    """Return ``(is_model_command, argument)`` for a prompt."""
    match = _MODEL_COMMAND.match(user_request_text(message).strip())
    if match is None:
        return False, None
    return True, match.group(1)


def usage_command(message: str) -> bool:
    """Return whether a prompt is the ``/usage`` command."""
    return _USAGE_COMMAND.match(user_request_text(message).strip()) is not None


def compact_command(message: str) -> tuple[bool, str | None]:
    """Return ``(is_compact_command, focus)`` for a prompt."""
    match = _COMPACT_COMMAND.match(user_request_text(message).strip())
    if match is None:
        return False, None
    return True, match.group(1)


def context_command(message: str) -> bool:
    """Return whether a prompt is the ``/context`` command."""
    return _CONTEXT_COMMAND.match(user_request_text(message).strip()) is not None


def context_usage_update(usage: Any, limit: int | None = None) -> UsageUpdate | None:
    """``usage_update{used: context_tokens, size: context_limit}``; ``None`` without a size."""
    parsed = parse_context_usage(usage)
    if parsed is None:
        return None
    size = parsed.get("context_limit") or limit
    if not size:
        return None
    return UsageUpdate(
        session_update="usage_update",
        used=parsed["context_tokens"],
        size=int(size),
        field_meta=parsed,
    )


def usage_update(payload: Any, limit: int | None = None) -> UsageUpdate | None:
    """Map hosted per-turn token counts onto an ACP usage update.

    Only for a hosted service without context usage (chat context protocol
    v1 sends ``context_usage`` instead, see ``context_usage_update``). The
    count is the prompt tokens a turn consumed; ``size`` is the model's
    window when the catalog knows it, else 0 (unknown), so clients such as
    T3 Code show the count alone. The raw counts ride along in ``_meta``.
    """
    if not isinstance(payload, dict):
        return None
    used = next(
        (payload[key] for key in ("tokens_input", "input_tokens") if key in payload),
        None,
    )
    if not isinstance(used, int) or isinstance(used, bool) or used < 0:
        return None
    return UsageUpdate(
        session_update="usage_update", used=used, size=limit or 0, field_meta=dict(payload)
    )


def is_plan_artifact(path: str) -> bool:
    """True for `.copperpilot/plans/<name>.plan.md` paths, relative or absolute."""
    return bool(_PLAN_ARTIFACT.search(path))


def plan_entries_from_todo_list(payload: dict[str, Any]) -> list[PlanEntry]:
    """Project a hosted ``todo_list`` status event onto ACP plan entries."""
    entries: list[PlanEntry] = []
    for item in payload.get("items") or []:
        if not isinstance(item, dict):
            continue
        content = str(item.get("content") or "").strip()
        if not content:
            continue
        status: PlanEntryStatus = "completed" if item.get("status") == "done" else "pending"
        entries.append(plan_entry(content, status=status))
    return entries


def plan_entries_from_plan(plan: PlanContext) -> list[PlanEntry]:
    """Project the todos of a plan artifact onto ACP plan entries."""
    return [
        plan_entry(todo.content, status=_PLAN_TODO_STATUSES.get(todo.status, "pending"))
        for todo in plan.todos
        if todo.content.strip()
    ]


def subagent_tool_update(status: SubagentStatus, *, started: bool) -> Any:
    """Render a hosted survey worker as an ACP tool call card.

    T3 Code and Zed render tool calls with a status and collapsible output,
    which matches the Electron client's subagent card better than thought text.
    """
    tool_status = _SUBAGENT_TOOL_STATUSES.get(status.status, "failed")
    body = status.error if status.status in {"failed", "cancelled"} else status.output
    content = [tool_content(text_block(body[:_MAX_TOOL_OUTPUT_CHARS]))] if body.strip() else None
    title = f"Survey: {status.task or 'Survey'}"
    tool_call_id = f"subagent:{status.id}"
    if not started:
        return start_tool_call(
            tool_call_id,
            title,
            kind="think",
            status=tool_status,
            content=content,
            raw_input={"task": status.task, "goal": status.goal},
        )
    return update_tool_call(tool_call_id, title=title, status=tool_status, content=content)


def elicitation_questions(arguments: Any) -> list[tuple[str, str]] | None:
    """Return ``(property id, prompt)`` rows for a free-text clarification."""
    if isinstance(arguments, dict):
        rows = arguments.get("questions")
        if isinstance(rows, list) and rows:
            questions = [
                (
                    f"q{index}",
                    str(row.get("question") or row.get("prompt") or "").strip()
                    or f"Question {index + 1}",
                )
                for index, row in enumerate(rows)
                if isinstance(row, dict)
            ]
            return questions or None
        prompt = str(arguments.get("question") or arguments.get("prompt") or "").strip()
    else:
        prompt = str(arguments or "").strip()
    return [("answer", prompt or "Clarification")]


def elicitation_schema(
    questions: list[tuple[str, str]], *, options: list[str] | None = None
) -> ElicitationSchema:
    """Build the ACP form schema for clarifying questions.

    ``options`` turns a single question into an enum so clients render choices.
    """
    single = len(questions) == 1
    return ElicitationSchema(
        properties={
            key: ElicitationStringPropertySchema(
                type="string",
                title="Answer" if single else f"Question {index + 1}",
                description=prompt,
                enum=list(options) if single and options else None,
            )
            for index, (key, prompt) in enumerate(questions)
        }
    )


def _supports_form_elicitation(capabilities: Any) -> bool:
    """Read ``clientCapabilities.elicitation.form`` from a model or a dict."""
    if isinstance(capabilities, dict):
        elicitation = capabilities.get("elicitation")
    else:
        elicitation = getattr(capabilities, "elicitation", None)
    if isinstance(elicitation, dict):
        return elicitation.get("form") is not None
    return getattr(elicitation, "form", None) is not None


class CopperAcpAgent:
    """ACP agent that proxies prompts to the hosted CopperPilot agent.

    Implements the subset of ``acp.Agent`` that CopperPilot supports. The SDK
    router answers ``method_not_found`` for the rest (fork, resume).
    """

    def __init__(
        self,
        *,
        approval: ApprovalMode = ApprovalMode.AUTO,
        default_mode: CopperMode = CopperMode.AGENT,
        default_effort: CopperEffort = CopperEffort.BALANCED,
    ) -> None:
        self.approval = approval
        # ``--approval manual``: the client decides on every action (docs/acp.md).
        self.strict = approval is ApprovalMode.MANUAL
        self.default_mode = default_mode
        self.default_effort = default_effort
        self.elicitation_form = False
        self.features: frozenset[str] = frozenset()
        self.can_delete = False
        self.providers = ProviderCatalog(strict=self.strict)
        self.sessions: dict[str, AcpSession] = {}
        self._conn: Client | None = None

    @property
    def catalog(self) -> ChatModelCatalog:
        """Server model catalog when loaded, else the bundled list."""
        return cached_chat_model_catalog()

    async def _config_options(self, session: AcpSession) -> list[SessionConfigOptionSelect]:
        options = config_options(session.mode, session.effort, session.model, self.catalog)
        if not self._opted_in(PROVIDERS_FEATURE):
            return options
        provider = session.selection.provider
        if provider is not Provider.COPPERPILOT:
            info = await self.providers.get(provider)
            options = [item for item in options if item.id == MODE_CONFIG_ID] + agent_options(
                session.selection, info, model_id=MODEL_CONFIG_ID, effort_id=EFFORT_CONFIG_ID
            )
        return [provider_option(provider), *options]

    async def _require_provider(self, saved: Any) -> None:
        """Refuse a saved chat whose agent cannot run here; nothing falls back silently."""
        try:
            provider = parse_provider(saved)
        except UnknownChoice as exc:
            raise refused(exc.code, str(exc)) from exc
        if provider is Provider.COPPERPILOT:
            return
        info = await self.providers.get(provider)
        # An agent that is only slow to answer must not keep the user from the chat.
        if info.unavailable is not None and info.answered:
            raise _cannot_run(info)

    async def _choose_agent(self, session: AcpSession, config_id: str, value: str) -> bool:
        """``provider``, ``model`` and ``effort`` for clients that opted in; False: not ours."""
        if config_id not in {PROVIDER_CONFIG_ID, MODEL_CONFIG_ID, EFFORT_CONFIG_ID}:
            return False
        if session.busy:
            raise refused("session_busy", "Wait for the turn to end, or stop it.", busy=True)
        selection = session.selection
        try:
            if config_id == PROVIDER_CONFIG_ID:
                provider = parse_provider(value)
                if provider is selection.provider:
                    return True
                info = await self.providers.get(provider)
                if info.unavailable is not None:
                    raise _cannot_run(info)
                chosen = AgentSelection(provider=provider)
            elif not selection.is_byo:
                return False
            else:
                info = await self.providers.get(selection.provider)
                choose = choose_model if config_id == MODEL_CONFIG_ID else choose_effort
                chosen = choose(selection, info, value)
        except UnknownChoice as exc:
            raise refused(exc.code, str(exc)) from exc
        if session.busy:
            # A prompt started while the agent was being looked up.
            raise refused("session_busy", "Wait for the turn to end, or stop it.", busy=True)
        session.selection = chosen
        return True

    async def _agents_for(self, session: AcpSession, credential: DeviceCredential) -> AgentSessions:
        """The session's local agents; a new login starts over."""
        if session.agents is not None and session.agents_key != credential.api_key:
            await session.agents.aclose()
            session.agents = None
        if session.agents is None:
            session.agents = AgentSessions(
                credential=lambda: credential,
                broker=lambda: session.broker,
                files=session.files,
                prose_handoff=True,
            )
            session.agents_key = credential.api_key
        return session.agents

    async def aclose(self) -> None:
        """Stdin has closed: end every session with its turn, commands and local agents.

        Without ``_commands_end`` only the local agents end here. Commands go on, as they
        always did.
        """
        sessions = list(self.sessions.values())
        end = self._end_session if self._commands_end else self._end_agents
        try:
            async with asyncio.timeout(_EXIT_TIMEOUT_SECONDS):
                await asyncio.gather(*(end(item) for item in sessions), return_exceptions=True)
        except TimeoutError:
            logger.warning("A session did not end in time; its commands are ended now")
        finally:
            for session in sessions:
                if session.broker.background.trees is not None:
                    session.broker.background.trees.kill_all()

    async def ext_method(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        if method == PROVIDERS_LIST_METHOD:
            try:
                only = parse_providers(params.get("providers"))
            except UnknownChoice as exc:
                raise refused(exc.code, str(exc)) from exc
            found = await self.providers.all(only=only, refresh=params.get("refresh") is True)
            return {"providers": [describe(item, strict=self.strict) for item in found]}
        if method == SKILLS_LIST_METHOD:
            session = self._session(str(params.get("sessionId") or ""))
            found = await self._skills_of(
                session, self._require_credential(), refresh=params.get("refresh") is True
            )
            taken = command_names()
            return {
                "skills": [skill.describe(taken) for skill in found.skills],
                "complete": found.complete,
                "diagnostics": list(found.diagnostics),
            }
        raise RequestError.method_not_found(f"_{method}")

    async def _skills_of(
        self, session: AcpSession, credential: DeviceCredential, *, refresh: bool = False
    ) -> SkillList:
        if session.skills is None:
            session.skills = SkillCatalog(session.workspace)
        return await session.skills.load(credential, refresh=refresh)

    async def _chosen_skill(
        self, session: AcpSession, credential: DeviceCredential, meta: Any, first_block: str
    ) -> tuple[Skill | None, str | None]:
        """The skill for this prompt, and what the user typed after its slash command."""
        wanted = meta.get("skill") if isinstance(meta, dict) else None
        typed: str | None = None
        if wanted is None:
            match = _SLASH_COMMAND.match(first_block)
            if match is None or not self._opted_in(SKILLS_FEATURE):
                return None, None
            wanted, typed = match[1].lower(), (match[2] or "").strip()
            if wanted in command_names():
                return None, None
        found = await self._skills_of(session, credential)
        skill = found.find(wanted) if isinstance(wanted, str) else None
        if skill is None:
            if typed is not None:
                return None, None  # Any other text that starts with a slash is a message.
            raise refused("unknown_skill", f"There is no skill {str(wanted)[:80]!r} here.")
        if session.mode is CopperMode.PLAN and not self._runs_local_agent(session):
            raise refused("skill_in_plan_mode", "CopperPilot does not use skills in Plan mode.")
        return skill, typed

    @staticmethod
    async def _accepted_plan(session: AcpSession, meta: Any) -> PlanContext | None:
        """The plan this prompt accepts, if its file is still the one the client showed."""
        wanted = meta.get("acceptPlan") if isinstance(meta, dict) else None
        if wanted is None:
            return None
        if meta.get("skill") is not None:
            raise RequestError.invalid_params(
                {"details": "Accept a plan or use a skill, not both."}
            )
        try:
            return await asyncio.to_thread(accepted_plan, wanted, session.workspace)
        except PlanRefused as exc:
            raise refused(exc.code, str(exc)) from exc

    async def _use_skill(
        self, agent: Any, session: AcpSession, credential: DeviceCredential, skill: Skill
    ) -> None:
        """Point one turn at ``skill``: the service by id, a local agent by a note."""
        agent.skill_note = skill.note
        agent.workflow = skill.id
        if skill.source == BUILTIN or self._runs_local_agent(session):
            return
        # The service forgets merged lists, and only such a list knows the project's skills.
        found = await self._skills_of(session, credential, refresh=True)
        if found.manifest_id is None or found.find(skill.id) is None:
            raise refused("skill_unavailable", f"The {skill.title} skill cannot be used now.")
        agent.skill_manifest_id = found.manifest_id

    def _set_model(self, session: AcpSession, value: str) -> ChatModelCatalog:
        """Apply a model choice; any model but the Balanced one selects Intelligence."""
        catalog = self.catalog
        model = catalog.get(value)
        if model is None:
            raise RequestError.invalid_params(
                {"details": f"Unknown model {value!r}. Known ids: {', '.join(catalog.picker_ids)}."}
            )
        session.model = model.id
        if session.effort is not CopperEffort.INTELLIGENCE and model.id != catalog.balanced_model:
            session.effort = CopperEffort.INTELLIGENCE
        return catalog

    # ------------------------------------------------------------------ wiring

    def on_connect(self, conn: Client) -> None:
        self._conn = conn
        self.can_delete = route_session_delete(conn, self)

    @property
    def conn(self) -> Client:
        if self._conn is None:
            raise RuntimeError("The ACP connection is not established yet.")
        return self._conn

    def _session(self, session_id: str) -> AcpSession:
        session = self.sessions.get(session_id)
        if session is None:
            raise RequestError.invalid_params({"details": f"Unknown session {session_id!r}."})
        return session

    def _require_credential(self) -> DeviceCredential:
        credential = current_credential()
        if credential is None:
            raise RequestError.auth_required({"details": LOGIN_MESSAGE})
        return credential

    def _workspace(self, cwd: str) -> Path:
        try:
            return canonical_workspace(cwd)
        except (FileNotFoundError, NotADirectoryError) as exc:
            raise RequestError.invalid_params({"details": str(exc)}) from exc

    def _new_broker(self, workspace: Path) -> LocalToolBroker:
        normal_shell, dangerous_shell = shell_auto_allow_settings()
        broker = LocalToolBroker(
            workspace,
            mode=self.approval,
            always_allow_shell_commands=normal_shell,
            always_allow_dangerous_shell_commands=dangerous_shell,
            strict=self.strict,
        )
        if self._commands_end:
            broker.background.trees = ProcessTrees()
            broker.agent_background = broker.background  # one list: both end together
        elif self._opted_in(EVENTS_FEATURE):
            broker.agent_background = BackgroundProcessManager()  # shown, not ended
        return broker

    @property
    def _commands_end(self) -> bool:
        """Whether nothing a chat started may outlive it."""
        return self.strict or self._opted_in(COMMANDS_FEATURE)

    def _register(
        self,
        session_id: str,
        workspace: Path,
        *,
        mode: CopperMode | None = None,
        effort: CopperEffort | None = None,
        model: str | None = None,
        files: dict[str, str] | None = None,
        account: str | None = None,
        selection: AgentSelection | None = None,
        login: str | None = None,
    ) -> AcpSession:
        remember_workspace(discover_workspace(workspace))
        session = AcpSession(
            session_id=session_id,
            workspace=workspace,
            mode=mode or self.default_mode,
            effort=effort or self.default_effort,
            model=normalize_model_id(model) or None,
            broker=self._new_broker(workspace),
            files=files or {},
            account=account,
            selection=selection or AgentSelection(),
            login=login,
        )
        session.broker.approve = self._approval_handler(session)
        session.broker.ask_user = self._question_handler(session)
        if self._opted_in(EVENTS_FEATURE):
            self._watch_background(session)
        self.sessions[session_id] = session
        return session

    # -------------------------------------------------------------- lifecycle

    async def initialize(
        self,
        protocol_version: int,
        client_capabilities: Any = None,
        client_info: Any = None,
        **kwargs: Any,
    ) -> InitializeResponse:
        del client_info, kwargs
        self.elicitation_form = _supports_form_elicitation(client_capabilities)
        self.features = client_features(client_capabilities)
        return InitializeResponse(
            protocol_version=min(protocol_version, PROTOCOL_VERSION),
            agent_capabilities=AgentCapabilities(
                load_session=True,
                prompt_capabilities=PromptCapabilities(image=True),
                session_capabilities=SessionCapabilities(
                    list=SessionListCapabilities(),
                    close=SessionCloseCapabilities(),
                    delete=SessionDeleteCapabilities() if self.can_delete else None,
                ),
                field_meta={
                    META_KEY: {
                        "contract": CONTRACT_VERSION,
                        "approval": approval_capability(self.strict),
                        "privacy": {"version": 1, "agentUsageReports": agent_usage_reports()},
                        SESSIONS_FEATURE: {"version": 1},
                        PROVIDERS_FEATURE: {"version": 1},
                        COMMANDS_FEATURE: {"version": 1},
                        SKILLS_FEATURE: {"version": 1},
                        EVENTS_FEATURE: {"version": 1},
                    }
                },
            ),
            auth_methods=[
                TerminalAuthMethod(
                    type="terminal",
                    id=LOGIN_METHOD_ID,
                    name="Log in to CopperPilot",
                    description=(
                        "Runs the device login (`copper-pilot auth login`), which opens a browser."
                    ),
                    args=["auth", "login"],
                )
            ],
            agent_info=Implementation(
                name="copper-pilot", title="CopperPilot", version=__version__
            ),
        )

    async def authenticate(self, method_id: str, **kwargs: Any) -> AuthenticateResponse | None:
        del kwargs
        if method_id != LOGIN_METHOD_ID:
            raise RequestError.invalid_params({"details": f"Unknown auth method {method_id!r}."})
        self._require_credential()
        return AuthenticateResponse()

    async def new_session(
        self,
        cwd: str,
        additional_directories: Any = None,
        mcp_servers: Any = None,
        **kwargs: Any,
    ) -> NewSessionResponse:
        del additional_directories, mcp_servers
        workspace = self._workspace(cwd)
        files = self._named_files(workspace, kwargs)
        credential = self._require_credential()
        account = await self._account(credential) if self._opted_in(SESSIONS_FEATURE) else None
        if model_selector_enabled():
            await load_chat_model_catalog(credential)
        session = self._register(
            generate_thread_id(),
            workspace,
            files=files,
            account=account,
            login=login_id(credential),
        )
        return NewSessionResponse(
            field_meta=self._session_meta(session, acp_sessions.VERIFIED if account else None),
            session_id=session.session_id,
            modes=mode_state(session.mode),
            config_options=await self._config_options(session),
        )

    async def load_session(
        self,
        cwd: str,
        session_id: str,
        mcp_servers: Any = None,
        additional_directories: Any = None,
        **kwargs: Any,
    ) -> LoadSessionResponse | None:
        del mcp_servers, additional_directories
        workspace = self._workspace(cwd)
        files = self._named_files(workspace, kwargs)
        credential = self._require_credential()
        account = owner = None
        own = self._opted_in(SESSIONS_FEATURE)
        if own:
            self._refuse_running(session_id)
            account = await self._account(credential)
        if model_selector_enabled():
            await load_chat_model_catalog(credential)
        agent = CopperPilotAgent(
            workspace,
            credential=credential,
            conversation_id=session_id,
            resume_policy=headless_resume_policy(),
        )
        # Held so that what is read belongs to the owner that was checked.
        async with self._leased(session_id) if own else contextlib.nullcontext():
            if own:
                owner = await self._check_owner(session_id, account, workspace=workspace)
            async with create_copper_graph(agent) as runtime:
                state = await runtime.aget_state(runtime.config(session_id, workspace))
        values = getattr(state, "values", None) or {}
        messages = values.get("messages") or []
        if not messages:
            raise RequestError.resource_not_found(session_id)
        if self._opted_in(PROVIDERS_FEATURE):
            await self._require_provider(values.get("copper_provider") or Provider.COPPERPILOT)
        mode = _coerce_mode(values.get("copper_mode"), self.default_mode)
        effort = normalize_effort(values.get("copper_effort") or self.default_effort)
        saved = getattr(state, "metadata", None) or {}
        previous = self.sessions.get(session_id)
        if previous is not None and previous.agents is not None:
            await previous.agents.aclose()
        session = self._register(
            session_id,
            workspace,
            mode=mode,
            effort=effort,
            model=values.get("copper_model"),
            files={**acp_sessions.saved_project_files(workspace, saved), **files},
            account=account,
            selection=selection_from_state(
                values.get("copper_provider"), values.get("copper_agent")
            ),
            login=login_id(credential),
        )
        if previous is not None and session.broker.agent_background is not None:
            # The chat still shows and ends them.
            session.broker.background = previous.broker.background
            session.broker.agent_background = previous.broker.agent_background
            if self._opted_in(EVENTS_FEATURE):
                self._watch_background(session)
        moves = values.get("copper_handoffs") if self._opted_in(EVENTS_FEATURE) else None
        for update in replay_updates(messages, moves or []):
            await self.conn.session_update(session_id=session_id, update=update)
        if current_compaction(values) is not None:
            await self._send_status(
                session,
                status("compacted", COMPACTED_NOTE),
                update_agent_message_text(f"\n\n*{COMPACTED_NOTE}*\n\n"),
            )
        await self._send_stored_usage(session, values)
        await self._announce_commands(session, credential)
        return LoadSessionResponse(
            field_meta=self._session_meta(
                session,
                owner,
                unfinished=acp_sessions.unfinished_view(
                    load_unfinished_turn(session_id, dict(values))
                ),
            ),
            modes=mode_state(session.mode),
            config_options=await self._config_options(session),
        )

    # --------------------------------------------------------------- saved chats

    def _opted_in(self, feature: str) -> bool:
        return feature in self.features

    async def _account(self, credential: DeviceCredential, *, needed: bool = False) -> str | None:
        """The signed-in account; asks CopperPilot once per login.

        None when CopperPilot could not be asked or named none; refused then if ``needed``.
        """
        account = known_account(credential)
        if account is not None:
            return account
        try:
            limits = await token_limits(credential, request_timeout=_LIMITS_TIMEOUT_SECONDS)
        except Exception as exc:  # noqa: BLE001 - offline: the account stays unknown
            logger.info("Account lookup failed (%s)", type(exc).__name__)
            if needed:
                raise refused("account_unknown", _ACCOUNT_UNKNOWN) from exc
            return None
        account = remember_account(credential, limits)
        if account is None and needed:
            raise refused("account_unknown", _ACCOUNT_UNKNOWN)
        return account

    @staticmethod
    def _named_files(workspace: Path, meta: dict[str, Any]) -> dict[str, str]:
        own = meta.get(META_KEY)
        try:
            return acp_sessions.parse_project_files(
                workspace, own.get("project") if isinstance(own, dict) else None
            )
        except acp_sessions.InvalidProjectPath as exc:
            raise refused("invalid_project_path", f"{exc}.") from exc

    async def _check_owner(
        self, session_id: str, account: str | None, *, workspace: Path | None = None
    ) -> str | None:
        """Refuse a chat of another account or folder; None when it is not saved."""
        chat = await acp_sessions.saved_chat(session_id)
        if chat is None:
            return None
        owner = acp_sessions.ownership(chat.metadata, account)
        if owner == acp_sessions.OTHER:
            if account is None:
                raise refused("account_unknown", _ACCOUNT_UNKNOWN)
            raise refused("not_owner", "This chat belongs to another CopperPilot account.")
        if workspace is not None and chat.cwd is not None and chat.cwd != str(workspace):
            raise refused("wrong_cwd", "This chat was made for another folder.")
        return owner

    def _session_meta(
        self, session: AcpSession, owner: str | None, *, unfinished: dict[str, Any] | None = None
    ) -> dict[str, Any] | None:
        """``_meta`` of ``session/new`` and ``session/load`` for clients that opted in."""
        if not self._opted_in(SESSIONS_FEATURE):
            return None
        context = discover_workspace(session.workspace, **session.files)
        return {
            META_KEY: {
                "approval": self.approval.value,
                "accountId": session.account,
                "owner": owner or acp_sessions.UNKNOWN,
                "project": {
                    "project": context.project_files[0] if context.project_files else None,
                    "schematic": context.schematic_path,
                    "pcb": context.pcb_path,
                },
                "unfinishedTurn": unfinished,
            }
        }

    async def list_sessions(
        self, cursor: str | None = None, cwd: str | None = None, **kwargs: Any
    ) -> ListSessionsResponse:
        """``session/list``: this account's chats, newest first."""
        del kwargs
        credential = self._require_credential()
        account = await self._account(credential)
        try:
            chats, following = await acp_sessions.chat_page(
                account=account,
                cwd=acp_sessions.saved_cwd(cwd) if cwd else None,
                cursor=cursor,
            )
        except acp_sessions.InvalidCursor as exc:
            raise RequestError.invalid_params({"details": str(exc)}) from exc
        rows = await populate_thread_checkpoint_details(
            [
                ThreadInfo(thread_id=chat.thread_id, agent_name=None, updated_at=chat.updated_at)
                for chat in chats
            ],
            include_message_count=False,
        )
        entries = []
        for chat, row in zip(chats, rows, strict=True):
            session = self.sessions.get(chat.thread_id)
            busy = self._runs(chat.thread_id)
            entries.append(
                SessionInfo(
                    session_id=chat.thread_id,
                    cwd=chat.cwd or "",
                    title=acp_sessions.chat_title(
                        user_request_text(row.get("initial_prompt") or "")
                    ),
                    updated_at=chat.updated_at,
                    field_meta={
                        META_KEY: {
                            "createdAt": chat.created_at,
                            "provider": chat.metadata.get(acp_sessions.PROVIDER_KEY),
                            "owner": acp_sessions.ownership(chat.metadata, account),
                            "project": {
                                name: chat.metadata.get(f"copper_{name}")
                                for name in ("project", "schematic", "pcb")
                            },
                            "loaded": session is not None,
                            "busy": busy,
                            "unfinishedTurn": None
                            if busy
                            else acp_sessions.journaled_turn(chat.thread_id),
                        }
                    },
                )
            )
        return ListSessionsResponse(sessions=entries, next_cursor=following)

    async def delete_session(self, session_id: str) -> DeleteSessionResponse:
        """``session/delete``: remove the chat and its unfinished turn from this device."""
        self._refuse_running(session_id)
        account = await self._account(self._require_credential())
        # Held until the chat is gone: no other process can start a turn in it.
        async with self._leased(session_id):
            deleted = await self._check_owner(session_id, account) is not None
            session = self.sessions.get(session_id)
            if session is not None:
                await self._end_session(session)
            if deleted:
                deleted = await delete_thread(session_id)
        return DeleteSessionResponse(field_meta={META_KEY: {"deleted": deleted}})

    def _runs(self, session_id: str) -> bool:
        session = self.sessions.get(session_id)
        return (session is not None and session.busy) or chat_in_use(session_id)

    def _refuse_running(self, session_id: str) -> None:
        if self._runs(session_id):
            raise refused("session_busy", "A turn is running in this chat.", busy=True)

    @staticmethod
    @contextlib.asynccontextmanager
    async def _leased(session_id: str) -> AsyncGenerator[None]:
        """Hold the chat against other turns and deletions, in other processes too."""
        async with contextlib.AsyncExitStack() as stack:
            try:
                await stack.enter_async_context(chat_lease(session_id))
            except ChatBusyError as exc:
                raise refused("session_busy", str(exc), busy=True) from exc
            yield

    async def close_session(self, session_id: str, **kwargs: Any) -> CloseSessionResponse:
        """``session/close``: stop everything the session runs; the saved chat stays."""
        del kwargs
        await self._end_session(self._session(session_id))
        return CloseSessionResponse()

    async def _end_session(self, session: AcpSession) -> None:
        turn = session.turn
        await self._stop_turn(session)
        if turn is not None:
            await asyncio.wait({turn}, timeout=_CLOSE_TIMEOUT_SECONDS)
        await session.broker.cancel_all()
        if session.agents is not None:
            await session.agents.aclose()  # politely first; what is left is ended below
        await session.broker.close()
        if session.broker.agent_background is not None:
            # What may outlive the chat is no longer the client's to follow.
            session.broker.agent_background.on_change = None
        self.sessions.pop(session.session_id, None)

    @staticmethod
    async def _end_agents(session: AcpSession) -> None:
        if session.agents is None:
            return
        if session.turn is not None:
            session.turn.cancel()
            await asyncio.wait({session.turn}, timeout=_CLOSE_TIMEOUT_SECONDS)
        await session.agents.aclose()

    async def set_session_mode(
        self, session_id: str, mode_id: str, **kwargs: Any
    ) -> SetSessionModeResponse | None:
        del kwargs
        session = self._session(session_id)
        session.mode = _parse_mode(mode_id)
        return SetSessionModeResponse()

    async def set_config_option(
        self, config_id: str, session_id: str, value: str | bool, **kwargs: Any
    ) -> SetSessionConfigOptionResponse | None:
        del kwargs
        session = self._session(session_id)
        if self._opted_in(PROVIDERS_FEATURE) and await self._choose_agent(
            session, config_id, str(value)
        ):
            return SetSessionConfigOptionResponse(
                config_options=await self._config_options(session)
            )
        if config_id == MODE_CONFIG_ID:
            session.mode = _parse_mode(str(value))
        elif config_id == EFFORT_CONFIG_ID:
            session.effort = _parse_effort(str(value))
        elif config_id == MODEL_CONFIG_ID and model_selector_enabled():
            self._set_model(session, str(value))
        else:
            raise RequestError.invalid_params({"details": f"Unknown config option {config_id!r}."})
        return SetSessionConfigOptionResponse(config_options=await self._config_options(session))

    async def cancel(self, session_id: str, **kwargs: Any) -> None:
        del kwargs
        session = self.sessions.get(session_id)
        if session is None:
            return
        await self._stop_turn(session)
        if session.broker.agent_background is not None:
            # Also with no turn running: the client shows or owns these commands, and this
            # is its way to stop them. For others an idle cancel stays without effect.
            await session.broker.background.kill_all()
            await session.broker.agent_background.kill_all()

    async def _stop_turn(self, session: AcpSession) -> None:
        if not session.busy:
            return
        session.cancelled = True
        if session.runtime is not None:
            try:
                await session.runtime.acancel()
            except Exception as exc:  # noqa: BLE001 - best effort hosted cancel
                logger.warning("Hosted cancellation failed (%s)", type(exc).__name__)
        await session.broker.cancel_all()
        if session.turn is not None:
            session.turn.cancel()

    # ------------------------------------------------------------------ prompt

    async def _answer_command(
        self, session: AcpSession, credential: DeviceCredential, first_block: str
    ) -> bool:
        """Answer a slash command of the CLI itself, which needs no turn."""
        if self._opted_in(PROVIDERS_FEATURE) and session.selection.is_byo:
            answer = await self._agent_command(session, first_block)
            if answer is not None:
                await self._say(session, answer)
                return True
        is_command, argument = effort_command(first_block)
        if is_command:
            await self._apply_effort_command(session, argument)
            return True
        is_command, argument = model_command(first_block)
        if is_command and model_selector_enabled():
            await self._apply_model_command(session, argument)
            return True
        if usage_command(first_block):
            await self._answer_usage_command(session, credential)
            return True
        is_command, focus = compact_command(first_block)
        if is_command:
            await self._compact_command(session, credential, focus)
            return True
        if context_command(first_block):
            await self._context_command(session, credential)
            return True
        return False

    async def prompt(self, session_id: str, prompt: list[Any], **kwargs: Any) -> PromptResponse:
        session = self._session(session_id)
        if session.busy:
            raise refused("session_busy", "A turn is already running.", busy=True)
        session.reserved = True
        session.cancelled = False
        # For other clients only what reads and writes the chat holds it (``runtime.holding``),
        # not ``/usage`` and the like.
        own = self._opted_in(SESSIONS_FEATURE)
        try:
            async with self._leased(session_id) if own else contextlib.nullcontext():
                return await self._prompt(session, prompt, **kwargs)
        except ChatBusyError as exc:
            raise refused("session_busy", str(exc), busy=True) from exc
        finally:
            session.reserved = False

    async def _claim(self, session: AcpSession, credential: DeviceCredential) -> None:
        """Make sure the signed-in account may use this session, and bind it to the account.

        Called with the chat held. The saved owner is read every time: another process may
        have continued the chat under another account since this one opened it.
        """
        if not self._opted_in(SESSIONS_FEATURE):
            return
        account = await self._account(credential, needed=True)
        if session.account is None:
            # Opened while CopperPilot could not be asked. Whoever signed in since then
            # must open the chat themselves.
            if session.login != login_id(credential):
                raise refused("not_owner", "Another CopperPilot login is used now.")
        elif account != session.account:
            raise refused("not_owner", "Another CopperPilot account is signed in now.")
        await self._check_owner(session.session_id, account)
        session.account = account

    async def _prompt(
        self, session: AcpSession, prompt: list[Any], **kwargs: Any
    ) -> PromptResponse:
        meta = kwargs.get(META_KEY)
        credential = self._require_credential()
        await self._claim(session, credential)
        message = prompt_text(prompt)
        images = prompt_images(prompt)
        first_block = first_text_block(prompt)
        plan = await self._accepted_plan(session, meta)
        skill, typed = (
            (None, None)
            if plan is not None
            else await self._chosen_skill(session, credential, meta, first_block)
        )
        if not message and not images and skill is None and plan is None:
            raise RequestError.invalid_params({"details": "The prompt has no text or images."})
        await self._announce_commands(session, credential)
        if plan is not None and not session.cancelled:
            message = message or f"Build the attached plan: {plan.name}"
            if session.mode is not CopperMode.AGENT:
                session.mode = CopperMode.AGENT
                await self.conn.session_update(
                    session_id=session.session_id, update=update_current_mode(session.mode.value)
                )
        elif plan is None and skill is None:
            if await self._answer_command(session, credential, first_block):
                return PromptResponse(stop_reason="end_turn")
        elif skill is not None and typed is not None:
            message = message.replace(first_block.strip(), typed or skill.request, 1)
        if session.cancelled:  # while the prompt was being prepared
            return PromptResponse(stop_reason="cancelled")
        attachments = save_attachments(images, session.workspace)
        session.subagents = {}
        session.panels = {}
        session.tool_paths = {}
        session.failure = None
        session.unfinished = False
        session.unfinished_info = None
        session.provider_busy = False
        session.billed = None
        empty = IMAGE_ONLY_QUERY if skill is None else skill.request
        query = with_attachment_paths(message or empty, attachments)
        session.turn = asyncio.create_task(
            self._run_turn(
                session,
                credential,
                query,
                attachments,
                resume=None
                if images or skill or plan or self._runs_local_agent(session)
                else resume_request(first_block),
                skill=skill,
                plan=plan,
            )
        )
        try:
            await session.turn
        except asyncio.CancelledError:
            if not session.cancelled:
                raise
        except (RequestError, ChatBusyError):
            raise  # Refused before it started, with its reason.
        except Exception as exc:
            if session.cancelled:
                # The hosted side may close the socket before our own task
                # cancellation lands; a cancelled turn is not an error.
                logger.info("Hosted turn ended after cancellation (%s)", type(exc).__name__)
            else:
                limited = await self._usage_limit_failure(exc, credential)
                if limited is None and session.unfinished:
                    # Automatic resumes ran out. End the prompt cleanly and say
                    # how to continue; the next "continue" resumes the journal.
                    text = (
                        PROVIDER_BUSY_TURN_MESSAGE
                        if session.provider_busy
                        else UNFINISHED_TURN_MESSAGE.format(error=str(exc).rstrip("."))
                    )
                    await self.conn.session_update(
                        session_id=session.session_id,
                        update=update_agent_message_text("\n\n" + text),
                    )
                    return PromptResponse(
                        stop_reason="max_turn_requests",
                        field_meta=with_billed_usage(
                            unfinished_turn_meta(session, str(exc)), session
                        ),
                    )
                raise (limited or self._map_turn_failure(exc)) from exc
        finally:
            session.turn = None
            session.runtime = None
            if session.sending:
                await asyncio.wait(set(session.sending))
        return PromptResponse(
            stop_reason="cancelled" if session.cancelled else "end_turn",
            field_meta=with_billed_usage(None, session),
        )

    @staticmethod
    async def _usage_limit_failure(
        exc: Exception, credential: DeviceCredential
    ) -> RequestError | None:
        """Explain a turn refused by a usage limit, including when it resets.

        The hosted error frame names the spent limit and its reset time. When
        it does not (a refused handshake, an older server) the token-limits
        endpoint fills them in; a bare 402 the account view does not confirm
        as blocked (the Intelligence plan gate) is left to the generic path.
        """
        if isinstance(exc, ProtocolError):
            status, reason = exc.status, exc.block_reason
            resets_at, can_purchase = exc.resets_at, exc.can_purchase_overage
            hosted, retryable = str(exc), exc.retryable
        elif isinstance(exc, InvalidStatus):
            status, reason, resets_at, can_purchase = exc.response.status_code, None, None, None
            hosted, retryable = "", None
        else:
            return None
        if status not in {402, 429} or (status == 429 and not reason):
            return None
        if resets_at is None and reason in {None, "window", "weekly"}:
            try:
                limits = await token_limits(credential, request_timeout=_LIMITS_TIMEOUT_SECONDS)
            except Exception as lookup:
                logger.info("Usage limits lookup failed (%s)", type(lookup).__name__)
            else:
                reason = reason or _optional_str(limits.get("block_reason"))
                resets_at = limits_reset_time({**limits, "block_reason": reason})
                if can_purchase is None and isinstance(limits.get("can_purchase_overage"), bool):
                    can_purchase = limits["can_purchase_overage"]
        if not is_usage_block(status, reason):
            return None
        message = usage_limit_message(
            block_reason=reason,
            resets_at=resets_at,
            can_purchase_overage=can_purchase,
            hosted_message=hosted,
        )
        logger.warning("Hosted turn refused by a usage limit (%s)", reason or status)
        return usage_limit_error(
            message,
            block_reason=reason,
            resets_at=resets_at,
            can_purchase_overage=can_purchase,
            retryable=bool(retryable),
        )

    @staticmethod
    def _map_turn_failure(exc: Exception) -> RequestError:
        if isinstance(exc, ProtocolError):
            logger.warning("Hosted turn failed: %s", exc)
            return _turn_error(str(exc), auth=exc.status in {401, 403})
        if isinstance(exc, InvalidStatus):
            # The websocket handshake itself was refused (for example a revoked key).
            status = exc.response.status_code
            logger.warning("Hosted transport refused the connection (HTTP %s)", status)
            message = f"The hosted service refused the connection (HTTP {status})."
            return _turn_error(message, auth=status in {401, 403})
        if isinstance(exc, (RuntimeError, OSError, httpx.HTTPError)):
            logger.warning("Hosted turn failed: %s", exc)
            return _turn_error(str(exc) or type(exc).__name__)
        logger.exception("Hosted turn failed with %s", type(exc).__name__)
        return _turn_error(f"{type(exc).__name__}: {exc}".strip(": "))

    async def _run_turn(
        self,
        session: AcpSession,
        credential: DeviceCredential,
        message: str,
        attachments: list[dict[str, Any]] | None = None,
        *,
        resume: str | None = None,
        skill: Skill | None = None,
        plan: PlanContext | None = None,
    ) -> None:
        agent = self._new_agent(
            session, credential, runtime_context=encode_runtime_context(attachments=attachments)
        )
        if plan is not None:
            agent.plan_context = plan
        # What the user chose is a new request, whatever the text with it says.
        agent.new_request = skill is not None or plan is not None
        failure: str | None = None
        chosen: dict[str, Any] = {}
        if self._opted_in(PROVIDERS_FEATURE):
            agent.agent_sessions = await self._agents_for(session, credential)
            chosen = {
                "copper_provider": session.selection.provider.value,
                "copper_agent": session.selection.options(),
            }
        async with create_copper_graph(agent) as runtime:
            session.runtime = runtime
            config = runtime.config(session.session_id, session.workspace)
            values: dict[str, Any] = {
                "messages": [HumanMessage(content=message)],
                "copper_mode": session.mode.value,
                "copper_effort": session.effort.value,
                "copper_model": session.model or "",
                **chosen,
            }
            if resume == "explicit" or (
                resume == "implicit" and await runtime.unfinished_turn(config) is not None
            ):
                # Continue the unfinished turn from its journal instead of
                # sending "continue" to the hosted agent as a new request. The
                # graph picks the reason: app_restart after a crash, else manual.
                values = {"copper_resume": {}, **chosen}
                skill = session.skill
            session.skill = skill
            if skill is not None:
                await self._use_skill(agent, session, credential, skill)

            async def show(event: dict[str, Any]) -> None:
                nonlocal failure
                failure = await self._emit(session, event) or failure

            await read_turn(runtime.astream(values, config), show)
            state = await runtime.aget_state(config)
        values = getattr(state, "values", None) or {}
        await self._send_stored_usage(session, values)
        new_mode = _coerce_mode(values.get("copper_mode"), session.mode)
        if new_mode is not session.mode:
            session.mode = new_mode
            await self.conn.session_update(
                session_id=session.session_id, update=update_current_mode(new_mode.value)
            )
        if failure and not session.cancelled:
            payload = session.failure
            if isinstance(payload, dict):
                raise ProtocolError(
                    failure,
                    code=str(payload["code"]) if payload.get("code") is not None else None,
                    status=payload.get("status")
                    if isinstance(payload.get("status"), int)
                    else None,
                    block_reason=payload.get("block_reason"),
                    can_purchase_overage=payload.get("can_purchase_overage"),
                    retryable=payload.get("retryable"),
                    resets_at=_optional_str(payload.get("resets_at")),
                )
            raise RuntimeError(failure)

    def _runs_local_agent(self, session: AcpSession) -> bool:
        return self._opted_in(PROVIDERS_FEATURE) and session.selection.is_byo

    async def _agent_command(self, session: AcpSession, text: str) -> str | None:
        """Commands that mean something else while a local agent runs the chat."""
        label = PROVIDER_LABELS[session.selection.provider]
        if compact_command(text)[0]:
            if session.agents is None:
                return f"{label} has not started in this chat yet, so there is nothing to compact."
            return await session.agents.compact(session.session_id)
        if resume_request(text) == "explicit":
            return "Only a CopperPilot turn can be resumed. Switch this chat to CopperPilot first."
        if effort_command(text)[0] or model_command(text)[0]:
            return f"This chat runs on {label}. Change its model and effort in the chat's options."
        return None

    async def _announce_commands(self, session: AcpSession, credential: DeviceCredential) -> None:
        """Advertise slash commands, and skills to clients that asked, when they change."""
        commands = available_commands()
        if self._opted_in(SKILLS_FEATURE):
            commands += skill_commands(await self._skills_of(session, credential))
        names = [command.name for command in commands]
        if session.commands_sent == names:
            return
        session.commands_sent = names
        await self.conn.session_update(
            session_id=session.session_id, update=update_available_commands(commands)
        )

    def _model_summary(self, session: AcpSession) -> str:
        catalog = self.catalog
        effective = catalog.effective_model(session.effort, session.model)
        return f"{catalog.label(effective)} (`{effective}`)"

    def _effort_summary(self, session: AcpSession) -> str:
        """Effort label, plus the model while the model selector is on."""
        label = _EFFORT_LABELS[session.effort][0]
        if not model_selector_enabled():
            return label
        return f"{label}; model {self._model_summary(session)}"

    async def _publish_config(self, session: AcpSession) -> None:
        await self.conn.session_update(
            session_id=session.session_id,
            update=ConfigOptionUpdate(
                session_update="config_option_update",
                config_options=await self._config_options(session),
            ),
        )

    async def _apply_effort_command(self, session: AcpSession, argument: str | None) -> None:
        """Answer ``/effort [balanced|intelligence]`` without a hosted turn."""
        session_id = session.session_id
        if argument is None:
            text = (
                f"Effort is {self._effort_summary(session)}. "
                "Use `/effort balanced` or `/effort intelligence`."
            )
        else:
            try:
                session.effort = CopperEffort(argument.lower())
            except ValueError:
                text = f"Unknown effort {argument!r}; use `balanced` or `intelligence`."
            else:
                await self._publish_config(session)
                text = f"Effort set to {self._effort_summary(session)}."
        await self.conn.session_update(
            session_id=session_id, update=update_agent_message_text(text)
        )

    async def _apply_model_command(self, session: AcpSession, argument: str | None) -> None:
        """Answer ``/model [id]`` without a hosted turn."""
        catalog = self.catalog
        listing = "\n".join(
            f"- `{item.id}` — {item.label}"
            + (" (Intelligence default)" if item.id == AUTO_MODEL else "")
            + (" (Balanced model)" if item.id == catalog.balanced_model else "")
            for item in catalog.picker_models
        )
        if argument is None:
            text = (
                f"Model is {self._model_summary(session)} on "
                f"{_EFFORT_LABELS[session.effort][0]}. Use `/model <id>` to pick an "
                f"Intelligence model (paid plan):\n{listing}"
            )
        else:
            was_intelligence = session.effort is CopperEffort.INTELLIGENCE
            try:
                self._set_model(session, argument)
            except RequestError:
                text = f"Unknown model {argument!r}. Known ids:\n{listing}"
            else:
                await self._publish_config(session)
                text = f"Model set to {self._model_summary(session)}."
                if session.effort is CopperEffort.INTELLIGENCE and not was_intelligence:
                    text += " Effort set to Intelligence (paid plan)."
                elif session.effort is not CopperEffort.INTELLIGENCE:
                    text += " Effort stays Balanced."
        await self.conn.session_update(
            session_id=session.session_id, update=update_agent_message_text(text)
        )

    async def _answer_usage_command(
        self, session: AcpSession, credential: DeviceCredential
    ) -> None:
        """Answer ``/usage`` from the token-limits endpoint without a hosted turn."""
        try:
            limits = await token_limits(credential, request_timeout=_LIMITS_TIMEOUT_SECONDS)
        except Exception as exc:
            logger.info("Usage limits lookup failed (%s)", type(exc).__name__)
            text = "Could not read CopperPilot usage limits right now; try again shortly."
        else:
            text = "\n".join(f"- {line}" for line in format_token_limits(limits).splitlines())
            reason = _optional_str(limits.get("block_reason"))
            if reason is not None:
                notice = usage_limit_message(
                    block_reason=reason,
                    resets_at=limits_reset_time(limits),
                    can_purchase_overage=bool(limits.get("can_purchase_overage")),
                    hosted_message=str(limits.get("public_message") or ""),
                )
                text = f"{notice}\n\n{text}"
        await self.conn.session_update(
            session_id=session.session_id, update=update_agent_message_text(text)
        )

    def _new_agent(self, session: AcpSession, credential: DeviceCredential, **options: Any) -> Any:
        agent = CopperPilotAgent(
            session.workspace,
            credential=credential,
            conversation_id=session.session_id,
            mode=session.mode,
            effort=session.effort,
            model=session.model,
            tool_broker=session.broker,
            resume_policy=headless_resume_policy(),
            **options,
        )
        if self._opted_in(SESSIONS_FEATURE):
            # ``prompt`` holds the chat and made sure of the account.
            agent.chat_held = True
            agent.account = session.account
        if session.files:
            agent.context = discover_workspace(agent.workspace, **session.files)
        agent.chat_metadata = {
            acp_sessions.PROVIDER_KEY: session.selection.provider.value,
            **acp_sessions.project_metadata(session.files),
        }
        return agent

    def _context_limit(self, session: AcpSession) -> int | None:
        usage = session.context_usage or {}
        return usage.get("context_limit") or self.catalog.context_window(
            session.effort, session.model
        )

    async def _send_context_usage(
        self, session: AcpSession, usage: Any, *, throttle: bool = False
    ) -> None:
        """Publish the context size as ``usage_update{used, size}``."""
        parsed = parse_context_usage(usage)
        if parsed is None:
            return
        session.context_usage = {**(session.context_usage or {}), **parsed}
        now = time.monotonic()
        if throttle and now - session.usage_sent_at < USAGE_UPDATE_INTERVAL_SECONDS:
            return
        update = context_usage_update(session.context_usage, self._context_limit(session))
        if update is None:
            return
        session.usage_sent_at = now
        await self.conn.session_update(session_id=session.session_id, update=update)

    async def _send_stored_usage(self, session: AcpSession, values: dict[str, Any]) -> None:
        usage = stored_usage(values)
        if usage is not None and usage != session.context_usage:
            await self._send_context_usage(session, usage)

    async def _say(self, session: AcpSession, text: str) -> None:
        await self.conn.session_update(
            session_id=session.session_id, update=update_agent_message_text(text)
        )

    async def _compact_command(
        self, session: AcpSession, credential: DeviceCredential, focus: str | None
    ) -> None:
        """Answer ``/compact [focus]`` without a hosted chat turn."""
        workers = active_workers(session.workspace)
        warned = session.compact_warned_at
        if workers and (warned is None or time.monotonic() - warned > COMPACT_CONFIRM_SECONDS):
            # A resume restarts these workers from the uncompacted context.
            session.compact_warned_at = time.monotonic()
            await self._say(session, active_workers_notice(workers))
            return
        session.compact_warned_at = None
        agent = self._new_agent(session, credential)
        async with create_copper_graph(agent) as runtime:
            config = runtime.config(session.session_id, session.workspace)
            async with runtime.holding(config):
                if await runtime.unfinished_turn(config) is not None:
                    await self._say(
                        session,
                        "This chat has an unfinished turn. Send “continue” (or /resume) to "
                        "finish it before compacting.",
                    )
                    return
                state = await runtime.aget_state(config)
                values = dict(getattr(state, "values", None) or {})
                await self._say(session, COMPACTING_MESSAGE + "\n\n")
                try:
                    result = await compact_history(
                        agent,
                        values,
                        trigger="manual",
                        model=turn_model(self.catalog, session.effort, session.model),
                        instructions=focus,
                        workspace=session.workspace,
                        policy=self.catalog.context_policy,
                    )
                except NothingToCompact as exc:
                    await self._say(session, str(exc))
                    return
                except Exception as exc:  # noqa: BLE001 - reported to the user, history unchanged
                    logger.warning("Compaction failed (%s): %s", type(exc).__name__, exc)
                    await self._say(session, f"Could not compact the context: {exc}")
                    return
                await runtime.aupdate_state(config, result.updates, as_node="copper_pilot")
        await self._say(session, compaction_notice(result.record))
        await self._send_context_usage(session, result.updates.get(USAGE_KEY))

    async def _context_command(self, session: AcpSession, credential: DeviceCredential) -> None:
        """Answer ``/context``: size, auto-compaction point, compaction and breakdown."""
        agent = self._new_agent(session, credential)
        breakdown: dict[str, Any] | None = None
        async with create_copper_graph(agent) as runtime:
            state = await runtime.aget_state(runtime.config(session.session_id, session.workspace))
            values = dict(getattr(state, "values", None) or {})
            usage = stored_usage(values)
            model = turn_model(self.catalog, session.effort, session.model)
            used = usage.get("context_tokens") if usage else None
            estimated = False
            if usage is None or (usage.get("model") and usage.get("model") != model):
                # No fresh measurement (new chat, or the model changed): count it.
                try:
                    counted = await count_context(
                        agent, values, model=model, workspace=session.workspace
                    )
                except Exception as exc:  # noqa: BLE001 - the stored numbers still answer
                    logger.info("Context count unavailable (%s)", type(exc).__name__)
                else:
                    used = parse_context_usage({"context_tokens": counted.get("estimated_tokens")})
                    used = used["context_tokens"] if used else None
                    estimated = used is not None
                    raw = counted.get("breakdown")
                    breakdown = raw if isinstance(raw, dict) else None
                    if isinstance(counted.get("context_limit"), int):
                        values.setdefault(
                            USAGE_KEY,
                            {
                                "context_tokens": used or 0,
                                "context_limit": counted["context_limit"],
                                "auto_compact_at": counted.get("auto_compact_at"),
                            },
                        )
        lines = describe_context(
            used=used,
            limit=context_limit(values, self.catalog, session.effort, session.model),
            auto_compact_at=auto_compact_threshold(
                values, self.catalog, session.effort, session.model
            ),
            record=current_compaction(values),
            breakdown=breakdown,
            estimated=estimated,
        )
        await self._say(session, "\n".join(f"- {line}" for line in lines))

    async def _emit_plan_artifact(self, session: AcpSession, path: str) -> None:
        """Publish a freshly written plan file: its todos, and for ``events`` all of it."""
        try:
            if self._opted_in(EVENTS_FEATURE):
                plan, digest = await asyncio.to_thread(read_plan, path, session.workspace)
            else:
                plan, digest = await self._plan_of_any_size(session, path), None
        except PlanRefused as exc:
            logger.debug("Plan artifact %s not published in full: %s", path, exc)
            plan, digest = await self._plan_of_any_size(session, path), None
        if plan is None:
            return
        entries = plan_entries_from_plan(plan)
        # Without todos it clears only what an earlier plan showed, not the agent's own list.
        if entries or session.todos_from == "plan_file":
            await self._send_todos(session, entries, "plan_file")
        if digest is not None:
            await self._send_event(session, plan_event(plan, digest))

    @staticmethod
    async def _plan_of_any_size(session: AcpSession, path: str) -> PlanContext | None:
        """For the todos alone, which are small whatever the plan is."""
        try:
            return await asyncio.to_thread(parse_plan, session.workspace / path, session.workspace)
        except (OSError, ValueError, yaml.YAMLError) as exc:
            logger.debug("Plan artifact %s not published (%s)", path, type(exc).__name__)
            return None

    async def _send_event(self, session: AcpSession, event: dict[str, Any]) -> None:
        await self.conn.session_update(session_id=session.session_id, update=event_update(event))

    async def _send_status(self, session: AcpSession, event: dict[str, Any], text: Any) -> None:
        """A status line: an event for clients that asked, else ``text`` in the chat."""
        update = event_update(event) if self._opted_in(EVENTS_FEATURE) else text
        await self.conn.session_update(session_id=session.session_id, update=update)

    async def _send_panels(self, session: AcpSession, text: str, marks: Sequence[Mark]) -> None:
        """New ones, and those that are not what the preview said."""
        for key, title, output in panels(text, marks):
            shown = (title, output[: _MAX_TOOL_OUTPUT_CHARS + 1])
            known = session.panels.get(key)
            if known == shown:
                continue
            session.panels[key] = shown
            update = panel_update(key, title, output)
            if known is not None:
                update = update_tool_call(update.tool_call_id, title=title, content=update.content)
            await self.conn.session_update(session_id=session.session_id, update=update)

    async def _send_todos(self, session: AcpSession, entries: list[PlanEntry], source: str) -> None:
        update = update_plan(entries)
        session.todos_from = source if entries else None
        if self._opted_in(EVENTS_FEATURE):
            update.field_meta = {META_KEY: {"source": source}}
        elif not entries:
            return
        await self.conn.session_update(session_id=session.session_id, update=update)

    def _watch_background(self, session: AcpSession) -> None:
        """Tell the client about every change of the commands that go on in the background."""
        own, agents = session.broker.background, session.broker.agent_background
        separate = agents if agents is not None and agents is not own else None

        async def send(event: dict[str, Any]) -> None:
            with contextlib.suppress(Exception):  # the client is gone
                await self._send_event(session, event)

        def changed() -> None:
            running = own.processes() + (separate.processes() if separate is not None else [])
            sending = asyncio.ensure_future(send(background_event(running)))
            session.sending.add(sending)
            sending.add_done_callback(session.sending.discard)
            if separate is not None:
                separate.drain()  # told once; the local agent asks for nothing later

        own.on_change = changed
        if separate is not None:
            separate.on_change = changed

    async def _emit(self, session: AcpSession, event: dict[str, Any]) -> str | None:
        """Translate one hosted event into ACP session updates; return an error."""
        kind = str(event.get("type") or "").removeprefix("copper.")
        payload = event.get("data")
        send = self.conn.session_update
        session_id = session.session_id
        if kind == EventKind.TEXT.value:
            text = str(payload or "")
            marks = as_marks(event.get("marks"), len(text))
            await self._send_panels(session, text, marks)
            text = answer_of(text, marks)
            if text:
                await send(session_id=session_id, update=update_agent_message_text(text))
        elif kind == EventKind.REASONING.value:
            if payload:
                await send(session_id=session_id, update=update_agent_thought_text(str(payload)))
        elif kind == EventKind.STATUS.value:
            text = str(payload or "")
            marks = as_marks(event.get("marks"), len(text))
            await self._send_panels(session, text, marks)
            waiting = event.get("title") == "waiting_for_heartbeat"
            rest = answer_of(text, marks)
            preview = bool(event.get("preview"))
            for line in [*status_lines(text, marks), *([] if preview else [rest])]:
                if line:
                    await self._send_status(
                        session,
                        status("reconnecting" if waiting else "working", line),
                        update_agent_thought_text(line),
                    )
            if preview and rest:
                await self._send_status(
                    session, answer_preview(rest), update_agent_thought_text(rest)
                )
        elif kind == EventKind.STATUS_EVENT.value and isinstance(payload, dict):
            if payload.get("kind") == CONTEXT_USAGE_KIND:
                await self._send_context_usage(session, payload, throttle=True)
            elif payload.get("kind") == CONTEXT_COMPACTED_KIND:
                compaction = payload.get("compaction")
                record = compaction if isinstance(compaction, dict) else None
                notice = compaction_notice(record)
                await self._send_status(
                    session,
                    status("compacted", notice),
                    update_agent_message_text(f"\n\n*{notice}*\n\n"),
                )
            elif payload.get("kind") == "subagent":
                identifier = str(payload.get("id") or "")
                previous = session.subagents.get(identifier)
                worker = normalize_subagent_status(payload, previous)
                if worker is not None:
                    session.subagents[worker.id] = worker
                    await send(
                        session_id=session_id,
                        update=subagent_tool_update(worker, started=previous is not None),
                    )
            elif payload.get("kind") == "todo_list":
                await self._send_todos(session, plan_entries_from_todo_list(payload), "todos")
            elif payload.get("kind") == "plan_mode_switch":
                title = "Switched to Plan mode"
                await self._send_status(
                    session, status("mode_changed", title), update_agent_thought_text(title)
                )
            elif payload.get("kind") == HANDOFF_KIND:
                if self._opted_in(EVENTS_FEATURE):
                    await self._send_event(session, handoff_event(payload))
            elif payload.get("kind") == PLAN_READY_KIND:
                if self._opted_in(EVENTS_FEATURE):
                    await self._emit_plan_artifact(session, str(payload.get("file_path") or ""))
            elif is_model_fallback_event(payload):
                # No ACP system-message type exists; surface the server copy in the
                # transcript so the user knows which model answered.
                notice = model_fallback_notice(payload, self.catalog)
                await self._send_status(
                    session,
                    status("model_changed", notice, model=payload.get("to_model")),
                    update_agent_message_text(f"\n\n*{notice}*\n\n"),
                )
        elif kind == EventKind.USAGE.value and isinstance(payload, dict):
            charged = billed_usage(payload)
            if charged is not None:
                b = session.billed or {"input": 0, "output": 0, "reports": 0}
                session.billed = {
                    "input": b["input"] + charged[0],
                    "output": b["output"] + charged[1],
                    "reports": b["reports"] + 1,
                }
            # Once the server reports context usage, billing counts are not a meter.
            update = (
                None
                if session.context_usage is not None
                else usage_update(payload, self._context_limit(session))
            )
            if update is not None and payload != session.last_usage:
                session.last_usage = dict(payload)
                await send(session_id=session_id, update=update)
        elif kind == EventKind.TOOL_REQUEST.value and isinstance(payload, dict):
            arguments = payload.get("arguments") or {}
            name = str(payload.get("tool_name") or "tool")
            tool_call_id = str(payload.get("tool_call_id") or "")
            locations = tool_locations(arguments)
            if locations and canonical_tool_name(name) in _PLAN_WRITERS:
                session.tool_paths[tool_call_id] = locations[0].path
            await send(
                session_id=session_id,
                update=start_tool_call(
                    tool_call_id,
                    tool_title(name, arguments),
                    kind=tool_kind(name),
                    status="in_progress",
                    locations=locations,
                    raw_input=acp_raw(arguments),
                ),
            )
        elif kind == EventKind.TOOL_RESULT.value and isinstance(payload, dict):
            text, is_error, raw = _tool_result_payload(payload.get("result"))
            tool_call_id = str(payload.get("tool_call_id") or "")
            await send(
                session_id=session_id,
                update=update_tool_call(
                    tool_call_id,
                    status="failed" if is_error else "completed",
                    content=[tool_content(text_block(text))] if text else None,
                    raw_output=raw,
                ),
            )
            path = session.tool_paths.pop(tool_call_id, None)
            if path and not is_error and is_plan_artifact(path):
                await self._emit_plan_artifact(session, path)
        elif kind == EventKind.ERROR.value:
            session.failure = payload
            return error_message(payload)
        elif event.get("type") == COMPACTION_EVENT and isinstance(payload, dict):
            stage = payload.get("stage")
            if stage == "started":
                await self._send_status(
                    session,
                    status("compacting", COMPACTING_MESSAGE),
                    update_agent_message_text(f"*{COMPACTING_MESSAGE}*\n\n"),
                )
            elif stage in {"completed", "failed"}:
                title = str(event.get("title") or compaction_notice(None))
                await self._send_status(
                    session,
                    status("compacted" if stage == "completed" else "compaction_failed", title),
                    update_agent_message_text(f"*{title}*\n\n"),
                )
                record = payload.get("record")
                if stage == "completed" and isinstance(record, dict):
                    post = record.get("post_tokens")
                    if isinstance(post, int):
                        await self._send_context_usage(session, {"context_tokens": post})
        elif event.get("type") == CAPACITY_WAIT_EVENT:
            # Progress, not an error: the hosted model is waiting for capacity.
            label = str(event.get("title") or "High demand — waiting to continue")
            await self._send_status(
                session,
                capacity_status(label, payload if isinstance(payload, dict) else {}),
                update_agent_thought_text(f"{label}\n"),
            )
        elif event.get("type") == RESUME_EVENT and isinstance(payload, dict):
            if not payload.get("will_retry"):
                session.unfinished = bool(payload.get("manual_resume")) and (
                    payload.get("error_type") not in _ACCOUNT_FAILURES
                )
                session.unfinished_info = dict(payload) if session.unfinished else None
                session.provider_busy = (
                    session.unfinished and payload.get("reason") == "provider_busy"
                )
                if session.unfinished and self._opted_in(EVENTS_FEATURE):
                    title = str(event.get("title") or "Turn unfinished")
                    await self._send_event(session, resume_status(title, payload))
            elif payload.get("reason") in {
                "server_restarting",
                "socket_rotation",
                "manual",
                "app_restart",
                "provider_busy",
            }:
                # Error-driven resumes already show their retry line.
                label = str(event.get("title") or "Resuming the turn")
                await self._send_status(
                    session,
                    resume_status(label, payload),
                    update_agent_thought_text(f"{label}\n"),
                )
        elif event.get("type") == RETRY_EVENT:
            data = payload if isinstance(payload, dict) else {}
            if data.get("stage") == "failed" and not data.get("will_retry"):
                # The final attempt's failure becomes the turn error; a thought
                # repeating it would show the raw hosted wording twice.
                return None
            label = str(event.get("title") or "Retrying the hosted turn")
            # Thought chunks are concatenated by clients; keep each retry line separate.
            await self._send_status(
                session, retry_status(label, data), update_agent_thought_text(f"{label}\n")
            )
        elif kind == EventKind.FINAL.value and isinstance(payload, dict):
            if payload.get("context_usage"):
                await self._send_context_usage(session, payload.get("context_usage"))
            if payload.get("success") is False or payload.get("error"):
                message = str(payload.get("error") or "hosted failure")
                # The hosted copy is generic; the turn id lets the service
                # owners find the server-side cause.
                turn_id = event.get("turn_id")
                return f"{message} (hosted turn {turn_id})" if turn_id else message
        return None

    # -------------------------------------------------------- broker handlers

    def _approval_handler(
        self, session: AcpSession
    ) -> Callable[[ApprovalRequest], Awaitable[bool]]:
        async def approve(request: ApprovalRequest) -> bool:
            if self.strict:
                return await self._approve_strict(session, request)
            title = str(scrub(tool_title(request.tool_name, request.arguments)))
            options = [
                PermissionOption(option_id=OPTION_ALLOW, name="Allow", kind="allow_once"),
                PermissionOption(
                    option_id=OPTION_ALLOW_SESSION,
                    name="Allow all for this session",
                    kind="allow_always",
                ),
                PermissionOption(option_id=OPTION_REJECT, name="Reject", kind="reject_once"),
            ]
            content = None
            scope = request.outside_workspace
            if scope:
                # Asked every time it reaches here; no session-wide allow.
                title = f"Outside the workspace: {title}"
                options = [option for option in options if option.kind != "allow_always"]
                content = [
                    tool_content(
                        text_block(
                            f"Outside the workspace: {scope}. This command reaches beyond "
                            "the project folder; allow it only if you expect that."
                        )
                    )
                ]
            response = await self.conn.request_permission(
                session_id=session.session_id,
                tool_call=ToolCallUpdate(
                    tool_call_id=request.tool_call_id,
                    title=title,
                    kind=tool_kind(request.tool_name),
                    status="pending",
                    content=content,
                    locations=tool_locations(request.arguments),
                    raw_input=acp_raw(scrub(request.arguments)),
                ),
                options=options,
            )
            choice = _selected_option(response)
            if choice == OPTION_ALLOW_SESSION and not scope:
                session.broker.mode = ApprovalMode.YOLO
                return True
            return choice == OPTION_ALLOW

        return approve

    async def _approve_strict(self, session: AcpSession, request: ApprovalRequest) -> bool:
        """Ask about one action, exactly as it will run; only an explicit Allow allows."""
        canonical = canonical_tool_name(request.tool_name)
        detail = request.detail
        if detail is None:
            # A local agent asks for itself: show what it says, marked as not exact.
            try:
                detail = await asyncio.to_thread(
                    describe_action, session.workspace, canonical, request.arguments, exact=False
                )
            except NotShowable as exc:
                logger.warning("Refused %s: %s", request.tool_name, exc)
                return False
            with contextlib.closing(detail):
                allowed = await self._approve_strict(session, replace(request, detail=detail))
                # The broker does this for its own actions, next to running them.
                return allowed and (
                    await asyncio.to_thread(changed_since, session.workspace, detail) is None
                )
        remaining = (
            APPROVAL_TIMEOUT_SECONDS
            if request.deadline is None
            else request.deadline - time.monotonic()
        )
        if remaining <= 0:
            return False
        # Commands are never shortened; file contents are, for display (the hash covers them).
        limit = (
            _MAX_ACP_RAW_STRING_CHARS if detail.action in {"write", "edit"} else MAX_ARGUMENT_BYTES
        )
        # CopperPilot's instructions are not shown to anyone. In a file's content that only
        # shortens the preview; a command and a path must be shown whole, so it is refused.
        if any(found_in(text) for text in [detail.command or "", *(p.path for p in detail.paths)]):
            logger.warning("Refused an action that would show CopperPilot's instructions")
            return False
        raw_input = acp_raw(scrub(detail.arguments), limit)
        title = detail.command and f"$ {detail.command}"
        if not detail.exact and not title:
            title = str(raw_input.get("title") or "")[:_MAX_AGENT_TITLE_CHARS]
        if not title:
            title = " ".join([canonical, *(item.path for item in detail.paths[:1])])
        if request.outside_workspace:
            title = f"Outside the workspace: {title}"
        try:
            response = await asyncio.wait_for(
                self.conn.request_permission(
                    session_id=session.session_id,
                    tool_call=ToolCallUpdate(
                        tool_call_id=request.tool_call_id,
                        title=title,
                        kind=tool_kind(canonical),
                        status="pending",
                        content=[tool_content(text_block(request.reason))],
                        locations=[ToolCallLocation(path=item.path) for item in detail.paths]
                        or None,
                        raw_input=raw_input,
                    ),
                    options=[
                        PermissionOption(option_id=OPTION_ALLOW, name="Allow", kind="allow_once"),
                        PermissionOption(
                            option_id=OPTION_REJECT, name="Reject", kind="reject_once"
                        ),
                    ],
                    **{
                        META_KEY: {
                            "permission": permission_meta(
                                request,
                                detail,
                                provider=session.selection.provider,
                                clipped=raw_input != detail.arguments,
                                remaining=remaining,
                            )
                        }
                    },
                ),
                remaining,
            )
        except TimeoutError:
            logger.warning("No answer to an approval in %.0fs; refusing it", remaining)
            return False
        return _selected_option(response) == OPTION_ALLOW

    async def _await_answer(self, request: Coroutine[Any, Any, Any]) -> Any | None:
        """Bound a question to the hosted tool-result window (two minutes).

        The hosted service drops the turn when a tool result takes longer, so an
        unanswered question is skipped first and the model is told to ask again
        in its reply.
        """
        try:
            return await asyncio.wait_for(request, QUESTION_TIMEOUT_SECONDS)
        except TimeoutError:
            logger.warning(
                "No answer within %.0fs; skipping the question", QUESTION_TIMEOUT_SECONDS
            )
            return None

    async def _ask_elicitation(self, session: AcpSession, arguments: Any) -> Any:
        """Collect an answer through ACP form elicitation, with or without options.

        Permission prompts are auto-answered by clients running in a hands-off
        mode (T3 Code full access picks the first option), so a form is the only
        way to make sure a human sees the question.
        """
        parsed = question_options(arguments)
        options: list[str] = []
        multi = False
        if parsed is not None:
            prompt, options = parsed
            questions: list[tuple[str, str]] | None = [("answer", prompt)]
        else:
            questions = elicitation_questions(arguments)
            multi = isinstance(arguments, dict) and isinstance(arguments.get("questions"), list)
        if questions is None:
            raise ToolRejected(QUESTION_MESSAGE)
        message = "CopperPilot needs a few answers to continue." if multi else questions[0][1]
        response = await self._await_answer(
            self.conn.create_elicitation(
                message,
                ElicitationFormSessionMode(
                    session_id=session.session_id,
                    requested_schema=elicitation_schema(questions, options=options),
                ),
            )
        )
        if response is None:
            return {"status": "skipped", "reason": QUESTION_TIMEOUT_MESSAGE}
        content = (
            getattr(response, "content", None)
            if getattr(response, "action", None) == "accept"
            else None
        )
        answers = content if isinstance(content, dict) else {}
        if multi:
            return {
                "answers": [
                    {"question": prompt, "answer": str(answers.get(key) or "").strip()}
                    for key, prompt in questions
                ]
            }
        answer = str(answers.get("answer") or "").strip()
        if not answer:
            return {"status": "skipped"}
        source = "option" if answer in options else "custom"
        return {"status": "answered", "answer": answer, "source": source}

    def _question_handler(self, session: AcpSession) -> Callable[[Any], Awaitable[Any]]:
        async def ask(arguments: Any) -> Any:
            if self.elicitation_form:
                return await self._ask_elicitation(session, arguments)
            parsed = question_options(arguments)
            if parsed is None:
                raise ToolRejected(QUESTION_MESSAGE)
            prompt, options = parsed
            response = await self._await_answer(
                self.conn.request_permission(
                    session_id=session.session_id,
                    tool_call=ToolCallUpdate(
                        tool_call_id=f"question-{uuid.uuid4().hex}",
                        title=prompt,
                        kind="other",
                        status="pending",
                        raw_input=acp_raw(arguments),
                    ),
                    options=[
                        *(
                            PermissionOption(
                                option_id=f"option:{index}", name=option, kind="allow_once"
                            )
                            for index, option in enumerate(options)
                        ),
                        PermissionOption(option_id=OPTION_SKIP, name="Skip", kind="reject_once"),
                    ],
                )
            )
            if response is None:
                return {"status": "skipped", "reason": QUESTION_TIMEOUT_MESSAGE}
            choice = _selected_option(response)
            if choice is None or not choice.startswith("option:"):
                return {"status": "skipped"}
            index = int(choice.partition(":")[2])
            if index >= len(options):
                return {"status": "skipped"}
            return {"status": "answered", "answer": options[index], "source": "option"}

        return ask


def _selected_option(response: Any) -> str | None:
    outcome = getattr(response, "outcome", None)
    if getattr(outcome, "outcome", None) != "selected":
        return None
    option_id = getattr(outcome, "option_id", None)
    return str(option_id) if option_id is not None else None


def _parse_mode(value: str) -> CopperMode:
    try:
        return CopperMode(value)
    except ValueError as exc:
        raise RequestError.invalid_params({"details": f"Unknown mode {value!r}."}) from exc


def _parse_effort(value: str) -> CopperEffort:
    try:
        return CopperEffort(value)
    except ValueError as exc:
        raise RequestError.invalid_params({"details": f"Unknown effort {value!r}."}) from exc


def _coerce_mode(value: Any, fallback: CopperMode) -> CopperMode:
    try:
        return CopperMode(str(value)) if value else fallback
    except ValueError:
        return fallback


def _optional_str(value: Any) -> str | None:
    return str(value) if value is not None and str(value).strip() else None


def usage_limit_error(
    message: str,
    *,
    block_reason: str | None,
    resets_at: str | None,
    can_purchase_overage: bool | None,
    retryable: bool,
) -> RequestError:
    """Build the JSON-RPC error for a turn refused by a usage limit.

    The message is complete on its own (clients such as T3 Code show only the
    message); ``data`` adds machine-readable fields for clients that render a
    usage-limit notice or schedule a retry at ``resetAt``.
    """
    data: dict[str, Any] = {
        "details": message,
        "class": "usage_limit",
        "blockReason": block_reason,
        "resetAt": resets_at,
        "canPurchaseOverage": can_purchase_overage,
        "retryable": retryable,
    }
    return RequestError(USAGE_LIMIT_ERROR_CODE, message, data)


def _turn_error(message: str, *, auth: bool = False) -> RequestError:
    """Build the JSON-RPC error for a failed turn.

    Clients such as T3 Code display only the error ``message``, so carry the
    hosted explanation there instead of the generic SDK wording.
    """
    code = -32000 if auth else -32603
    return RequestError(code, message, {"details": message})


def replay_updates(messages: list[Any], handoffs: list[dict[str, Any]] | None = None) -> list[Any]:
    """Project checkpointed messages into ACP history updates for session/load.

    ``handoffs`` are shown after the user message that started the turn they belong to.
    """
    updates: list[Any] = []
    shown: set[str] = set()  # a failed turn and the resumed one may have the same panel
    for message in messages:
        kind = getattr(message, "type", None)
        content = getattr(message, "content", "")
        text = content if isinstance(content, str) else repr(content)
        if kind == "human":
            if text:
                updates.append(update_user_message_text(text))
            here = getattr(message, "id", None)
            updates += [
                event_update(handoff_event(move))
                for move in handoffs or []
                if here is not None and move.get("message_id") == here
            ]
        elif kind == "ai":
            marks = message_marks(message)
            new = [panel for panel in message_panels(message) if panel[0] not in shown]
            shown.update(panel[0] for panel in new)
            updates += [panel_update(*panel) for panel in new]
            text = answer_of(text, marks)
            if text:
                updates.append(update_agent_message_text(text))
            for call in getattr(message, "tool_calls", None) or []:
                name = str(call.get("name") or "tool")
                arguments = scrub(call.get("args") or {})
                updates.append(
                    start_tool_call(
                        str(call.get("id") or ""),
                        tool_title(name, arguments),
                        kind=tool_kind(name),
                        status="completed",
                        locations=tool_locations(arguments),
                        raw_input=acp_raw(arguments),
                    )
                )
        elif kind == "tool":
            # Chats saved by an older version can hold CopperPilot's instructions.
            text = scrub_result_text(getattr(message, "name", None), text)
            status = getattr(message, "status", "success")
            updates.append(
                update_tool_call(
                    str(getattr(message, "tool_call_id", "") or ""),
                    status="failed" if status == "error" else "completed",
                    content=[tool_content(text_block(text[:_MAX_TOOL_OUTPUT_CHARS]))]
                    if text
                    else None,
                )
            )
    return updates


def run_acp(approval: ApprovalMode = ApprovalMode.AUTO) -> None:
    """Serve ACP over stdin/stdout. Do not write to stdout."""
    agent = CopperAcpAgent(approval=approval)

    async def serve() -> None:
        try:
            # "Unstable" only adds session/close here: fork and resume are not implemented.
            await run_agent(cast(Agent, agent), use_unstable_protocol=True)
        finally:
            await agent.aclose()

    asyncio.run(serve())
